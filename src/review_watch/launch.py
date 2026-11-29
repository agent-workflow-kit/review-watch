"""Launch: submit a queued round's review through jobsctl or start it inline (issue #22).

A *launch* is one submission of a round (interface: Launch, Run outcomes): a jobsctl job added
or an inline ``review-run run --no-wait`` call. :class:`Launcher` owns it; :meth:`Launcher.launch`
starts one round and :meth:`Launcher.launch_queued` starts every due queued round, oldest first,
as far as capacity allows. ``poll`` (#28) calls the second one at the end of its cycle.

The one rule everything bends to: **a round is never launched twice**. For that:

* The round's ``round:<id>`` lease is held for the whole launch and kept alive by a heartbeat
  whose loss callback cancels the call in flight. The round is re-read *under* the lease, so a
  second poller that waited for a first one sees a ``running`` round and does nothing.
* Before any submission the round's run is looked up by its labels (``rw-item``, ``rw-round``)
  and adopted when it exists (``run_adopted``): this recovers a launch whose answer was lost to a
  timeout, a crash or a lost lease. A lookup that fails launches nothing (fail closed).
* With jobsctl the key is ``review:<round id>:<attempt + 1>``: ``attempt`` is only raised in the
  transition that leaves ``queued``, so a crash after ``add`` finds that launch's own job again
  (``show --unique-key``) and never an earlier attempt's. A job this tool itself withdrew
  (canceled for ``pass_env_undefined``) is not adopted.
* An answer that cannot be told apart from "a run may exist" (timeout, signal, unparseable
  output, an off-contract envelope) is resolved by the same label lookup before the launch is
  judged lost.

Failures are classified by :func:`classify_no_run` (also for #23, which reads a job's exit code the
same way): ``escalate`` (exit 13 with a ``pre-run`` hook), ``failed`` (exit 11, 12, 20, 2, 10),
``retry`` (retryable exit 12, a launch lost), ``blocked`` (the launch never started: stays
``queued``, ``submit_failed``, ``poll.recheck_interval`` later). An environmental failure
(a read that fails, a spawn that fails, a tool that is missing) never fails a round.

Launches go to the log through the round's ``round_state`` events (the transition causes
``launched``, ``run_adopted``, ``pre_run_escalated``, ``launch_failed``) and ``warning`` events.
They write no ``audit.jsonl`` pair: the interface keeps ``poll`` and state changes in the log only
(``schemas/audit.json`` has no launch action).

Seams: ``admit`` (#25 daily limit: return a queue reason to hold a round), the returned
:class:`~review_watch.rounds.Attention` records (#26 enqueues them), ``LaunchResult.check_closure``
(#24: ``not_open``), ``LaunchReport.started`` (#28: the poll report's ``started`` counter) and
:func:`classify_no_run` (#23).
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from . import gateway
from .config import LoadedConfig, RepoSettings, parse_duration
from .items import ItemCasLost, ItemRow
from .leases import (
    HEARTBEAT_SECONDS,
    CasLost,
    Heartbeat,
    Lease,
    LeaseHeld,
    LeaseLost,
    Leases,
    round_lease_name,
)
from .pollstate import get_json, put_json
from .rounds import Attention, RoundChange, RoundRow, Rounds
from .sanitize import is_valid_id
from .store import Store, check_private_dir, format_utc, map_oserror

__all__ = [
    "BLOCKING_CODES",
    "FAILURE_REASONS",
    "LaunchReport",
    "LaunchResult",
    "LaunchSettings",
    "Launcher",
    "Verdict",
    "classify_no_run",
    "ensure_jobs_dir",
]

ACTOR: Final = "auto:review-watch"
SLOT_LEASE: Final = "launch-slot"  # held while a launch checks capacity and starts
# review-run's no-run failures that block a launch instead of failing it (Run outcomes), and
# jobsctl's pass_env_undefined; also the ``details.code`` of the ``submit_failed`` attention.
ENVELOPE_BLOCKS: Final = frozenset(
    {"tool_missing", "tool_too_old", "no_tmux", "schema_newer", "state_unsafe", "plugin_changed"}
)
BLOCKING_CODES: Final = ENVELOPE_BLOCKS | {"pass_env_undefined"}
# schemas/defs.json failure_reason (a test compares).
FAILURE_REASONS: Final = frozenset(
    {
        "prefetch_failed", "stale_head", "too_large", "launch_failed", "canceled", "session_failed",
        "unreported", "killed", "timeout", "lost", "runner_lost", "agent_gone", "expired",
        "implicit_done", "artifact_missing", "artifact_mismatch", "skill_missing",
        "artifact_invalid", "internal", "no_run", "draft_invalid", "pre_run_vetoed",
        "launch_usage", "tool_missing", "tool_too_old", "no_tmux", "state_unsafe", "schema_newer",
        "plugin_changed", "lower_failed", "not_open", "unknown_host", "lower_refused",
        "lower_contract_mismatch",
    }
)  # fmt: skip
RUN_STATES: Final = frozenset({"running", "done", "escalated", "failed"})
_EXIT_OF_CODE: Final = {
    "usage": 2, "config_invalid": 2, "not_found": 10, "vetoed": 11, "failed": 12,
    "escalated": 13, "refused": 20,
}  # fmt: skip
_MAX_RETRY_AFTER: Final = 86400
_MAX_DECISION_IDS: Final = 32
_BLOCKED_META: Final = "launch_blocked"
_LOWER_REASON_RE_OK: Final = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"

_ROW_SQL: Final = (
    "SELECT id, item_id, n, state, queue_reason, rev, attempt, run_id, run_ids, job_id,"
    " not_before, launch_override FROM rounds WHERE id = ?"
)
_QUEUED_SQL: Final = (
    "SELECT id FROM rounds WHERE state = 'queued' AND coalesce(queue_reason, '') != 'held'"
    " ORDER BY created_at, id"
)
_RUNNING_SQL: Final = "SELECT count(*) FROM rounds WHERE state = 'running'"


# --- settings ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchSettings:
    """What a launch reads from the config (``jobs``, ``review``, ``poll``, the tool commands)."""

    review_run_cmd: tuple[str, ...]
    jobsctl_cmd: tuple[str, ...]
    use_jobsctl: bool | str  # True, False or "auto"
    queue: str
    pass_env: tuple[str, ...]
    previous: bool
    recheck_seconds: float
    jobs_dir: Path

    @classmethod
    def from_config(cls, loaded: LoadedConfig, root: Path) -> LaunchSettings:
        s = loaded.settings
        return cls(
            review_run_cmd=tuple(s.review_run_cmd),
            jobsctl_cmd=tuple(s.jobsctl_cmd),
            use_jobsctl=s.jobs.use_jobsctl,
            queue=s.jobs.queue,
            pass_env=tuple(s.jobs.pass_env),
            previous=s.review.previous,
            recheck_seconds=parse_duration(s.poll.recheck_interval),
            jobs_dir=Path(root) / "jobs",
        )


def ensure_jobs_dir(path: Path) -> None:
    """Create ``<state dir>/jobs`` (mode 0700) when missing and check it is ours and private."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as error:
        raise map_oserror(error, path) from error
    check_private_dir(path)


# --- results ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchResult:
    """What one :meth:`Launcher.launch` did. ``status``:

    ``started`` (a job was added or an inline run returned), ``adopted`` (a run or job found for
    the round was adopted), ``escalated`` (a ``pre-run`` hook escalated, no run), ``failed``,
    ``retry_wait`` (back to ``queued`` for a later launch), ``blocked`` (see ``detail``, the
    blocking code), ``waiting`` (no capacity or an ``admit`` hold: ``detail`` says which),
    ``skipped`` (not queued, held, not due), ``deferred`` (a read or call failed: nothing was
    decided, the next cycle retries), ``busy`` (the lease is held or a compare-and-set was lost),
    ``lease_lost`` (the lease was lost: nothing more was written).
    """

    round_id: str
    status: str
    detail: str | None = None
    change: RoundChange | None = None
    attention: tuple[Attention, ...] = ()
    run_id: str | None = None
    job_id: str | None = None
    check_closure: bool = False  # review-run said ``not_open``: the closure check is #24's


@dataclass(frozen=True)
class LaunchReport:
    results: tuple[LaunchResult, ...] = field(default_factory=tuple)

    @property
    def started(self) -> int:
        """Rounds that moved to ``running`` (the poll report's ``started``)."""
        return sum(1 for r in self.results if r.status in ("started", "adopted"))

    @property
    def attention(self) -> tuple[Attention, ...]:
        return tuple(a for r in self.results for a in r.attention)


# --- classification (pure) --------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """How a launch that produced no run ended (Run outcomes).

    ``kind``: ``escalate``, ``failed``, ``retry`` (while launches are below ``max_attempts``,
    else ``failed`` with the same reason), ``blocked`` (``reason`` is the blocking code).
    """

    kind: str
    reason: str | None
    exit_code: int | None
    lower_reason: str | None = None
    retry_after_s: int | None = None
    decision_ids: tuple[str, ...] = ()
    check_closure: bool = False


def _lower_reason(value: object) -> str | None:
    if (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and value[0].isalpha()
        and value[0].islower()
        and all(c in _LOWER_REASON_RE_OK for c in value)
    ):
        return value
    return None


def _retry_after(details: object) -> int | None:
    if not isinstance(details, Mapping):
        return None
    raw = details.get("retry_after")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if raw != raw or not 0 <= raw <= _MAX_RETRY_AFTER:  # NaN or out of range
        return None
    return int(raw)


def classify_no_run(returncode: int, error: object) -> Verdict | None:
    """The verdict for ``review-run run`` that exited ``returncode`` printing the envelope
    ``error`` (the object under ``error``), or None when the pair is off contract (the caller
    then treats the launch as lost or a contract mismatch). The exit code must be the one the
    envelope's ``code`` maps to."""
    if not isinstance(error, Mapping) or isinstance(returncode, bool):
        return None
    code = error.get("code")
    if not isinstance(code, str) or _EXIT_OF_CODE.get(code) != returncode:
        return None
    reason = error.get("reason")
    lower = _lower_reason(error.get("lower_code"))
    if returncode == 13:
        ids = error.get("decision_ids", [])
        if error.get("hook") != "pre-run" or not isinstance(ids, list):
            return None
        if len(ids) > _MAX_DECISION_IDS or not all(is_valid_id("decision_id", i) for i in ids):
            return None
        return Verdict("escalate", None, 13, decision_ids=tuple(ids))
    if returncode == 11:
        return Verdict("failed", "pre_run_vetoed", 11)
    if returncode == 12:
        if reason in ENVELOPE_BLOCKS:
            return Verdict("blocked", str(reason), 12)
        details = error.get("details")
        if isinstance(details, Mapping) and details.get("retryable") is True:
            why = (
                reason if isinstance(reason, str) and reason in FAILURE_REASONS else "lower_failed"
            )
            return Verdict("retry", why, 12, lower, _retry_after(details))
        why = reason if isinstance(reason, str) and reason in FAILURE_REASONS else None
        return Verdict("failed", why or "lower_contract_mismatch", 12, lower)
    if returncode == 20:
        why = reason if isinstance(reason, str) and reason in FAILURE_REASONS else None
        return Verdict(
            "failed", why or "lower_contract_mismatch", 20, lower, check_closure=why == "not_open"
        )
    if returncode in (2, 10):
        return Verdict("failed", "launch_usage", returncode)
    return None


def _failure_json(v: Verdict) -> str:
    return json.dumps(
        {
            "reason": v.reason,
            "retryable": v.kind == "retry",
            "retry_after_s": v.retry_after_s,
            "exit_code": v.exit_code,
            "lower_reason": v.lower_reason,
        },
        sort_keys=True,
    )


def _json_doc(text: str) -> dict[str, Any] | None:
    if not text.strip():
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


# --- internal control flow --------------------------------------------------------------------


class _Stop(Exception):
    """A launch ends here with ``result``."""

    def __init__(self, status: str, detail: str | None = None) -> None:
        super().__init__(status, detail)
        self.status = status
        self.detail = detail


class _Undecided(_Stop):
    """A read or call failed and nothing was decided: nothing is launched, nothing changes."""

    def __init__(self, detail: str) -> None:
        super().__init__("deferred", detail)


class _LeaseGone(_Stop):
    """The lease was lost (or the call cancelled for it): write nothing more."""

    def __init__(self) -> None:
        super().__init__("lease_lost")


class _Waiting(_Stop):
    def __init__(self, detail: str) -> None:
        super().__init__("waiting", detail)


class _Blocked(_Stop):
    def __init__(self, code: str, hold: bool) -> None:
        super().__init__("blocked", code)
        self.hold = hold


@dataclass(frozen=True)
class _Row:
    id: str
    item_id: str
    n: int
    state: str
    queue_reason: str | None
    rev: int
    attempt: int
    run_id: str | None
    run_ids: tuple[str, ...]
    job_id: str | None
    not_before: str | None
    launch_override: Mapping[str, Any] | None


def _load_json(raw: object, what: str, round_id: str) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(str(raw))
    except ValueError as error:
        raise _Undecided(f"{what}_damaged") from error


class _Held:
    """The round lease with its heartbeat; ``cancel`` is set when the lease is lost."""

    def __init__(self, lease: Lease, beat: Heartbeat, leases: Leases, cancel: threading.Event):
        self.lease = lease
        self.beat = beat
        self.cancel = cancel
        self._leases = leases

    def close(self) -> None:
        self.beat.stop()  # before release: a stopped heartbeat never reports a loss
        self._leases.release(self.lease)


# --- the launcher -----------------------------------------------------------------------------


class Launcher:
    """Starts queued rounds. One per command; cheap."""

    def __init__(
        self,
        store: Store,
        leases: Leases,
        rounds: Rounds,
        settings: LaunchSettings,
        loaded: LoadedConfig,
        *,
        admit: Callable[[RoundRow], str | None] | None = None,
        heartbeat_interval: float | None = None,
    ) -> None:
        self.store = store
        self.leases = leases
        self.rounds = rounds
        self.settings = settings
        self.loaded = loaded
        self._admit = admit
        self._interval = heartbeat_interval

    # -- public ----------------------------------------------------------------------------

    def launch_queued(self, *, deadline: float | None = None) -> LaunchReport:
        """Launch every due queued round, oldest first, until capacity, a block or ``deadline``
        (``time.monotonic`` seconds) stops it. Never raises for one round's trouble."""
        results: list[LaunchResult] = []
        for (round_id,) in self.store.conn.execute(_QUEUED_SQL).fetchall():
            if deadline is not None and time.monotonic() >= deadline:
                break
            result = self.launch(round_id)
            if result.status != "skipped":
                results.append(result)
            if result.status == "blocked" or result.detail in ("jobsctl_full", "launch_slot_busy"):
                break  # no further launch this cycle
        return LaunchReport(tuple(results))

    def launch(self, round_id: str, *, deadline: float | None = None) -> LaunchResult:
        """Launch one round if it is queued, not held and due; see :class:`LaunchResult`."""
        row = self._load(round_id)
        why = self._ineligible(row)
        if why is not None:
            return LaunchResult(round_id, "skipped", why)
        try:
            lease = self.leases.acquire(round_lease_name(round_id))
        except LeaseHeld:
            return LaunchResult(round_id, "busy", "lease_held")
        held = self._hold(lease)
        slot: _Held | None = None
        try:
            # One launch at a time across processes: the capacity check and the launch it
            # allows must not interleave with another process's (nothing waits for a lease).
            try:
                slot = self._hold(self.leases.acquire(SLOT_LEASE), held.cancel)
            except LeaseHeld:
                return LaunchResult(round_id, "busy", "launch_slot_busy")
            return self._launch_held(round_id, held)
        except _LeaseGone:
            return LaunchResult(round_id, "lease_lost")
        except LeaseLost:
            return LaunchResult(round_id, "lease_lost")
        except (CasLost, LeaseHeld, ItemCasLost):
            return LaunchResult(round_id, "busy", "cas_lost")
        finally:
            if slot is not None:
                slot.close()
            held.close()

    # -- lease -----------------------------------------------------------------------------

    def _hold(self, lease: Lease, cancel: threading.Event | None = None) -> _Held:
        root = self.store.root
        ttl = self.leases.ttl
        leases = self.leases

        def open_leases() -> Leases:
            return Leases(Store.open(root), clock=leases.clock, platform=leases.platform, ttl=ttl)

        cancel = cancel or threading.Event()
        beat = Heartbeat(
            open_leases,
            lease,
            interval=self._interval or min(HEARTBEAT_SECONDS, ttl / 2),
            on_lost=lambda _error: cancel.set(),
            clock=leases.clock,
            close_when_done=True,
        )
        beat.start()
        return _Held(lease, beat, leases, cancel)

    # -- reads -----------------------------------------------------------------------------

    def _load(self, round_id: str) -> _Row:
        base = self.rounds.get(round_id)  # validates the id, raises RefNotFound
        found = self.store.conn.execute(_ROW_SQL, (round_id,)).fetchone()
        assert found is not None
        raw_ids = _load_json(found[8], "run_ids", round_id)
        ids = tuple(raw_ids) if isinstance(raw_ids, list) else ()
        override = _load_json(found[11], "launch_override", round_id)
        return _Row(
            id=base.id, item_id=base.item_id, n=base.n, state=base.state,
            queue_reason=base.queue_reason, rev=base.rev, attempt=base.attempt,
            run_id=found[7], run_ids=tuple(i for i in ids if isinstance(i, str)),
            job_id=found[9], not_before=found[10],
            launch_override=override if isinstance(override, dict) else None,
        )  # fmt: skip

    def _now(self) -> datetime:
        return datetime.strptime(self.store.now(), _TS_FORMAT).replace(tzinfo=UTC)

    def _ineligible(self, row: _Row) -> str | None:
        if row.state != "queued":
            return "not_queued"
        if row.queue_reason == "held":
            return "held"
        if row.not_before is not None:
            try:
                due = datetime.strptime(row.not_before, _TS_FORMAT).replace(tzinfo=UTC)
            except ValueError:
                return None  # a damaged stamp never blocks a launch for good
            if due > self._now():
                return "not_due"
        return None

    # -- the launch ------------------------------------------------------------------------

    def _launch_held(self, round_id: str, held: _Held) -> LaunchResult:
        row = self._load(round_id)  # fresh, under the lease
        why = self._ineligible(row)
        if why is not None:
            return LaunchResult(round_id, "skipped", why)
        item = self.rounds.items.get(row.item_id)
        repo = self.loaded.for_repo(item.repo)
        try:
            return self._decide(held, row, item, repo)
        except _Blocked as block:
            return self._block(held, row, item, block)
        except _Stop as stop:
            if isinstance(stop, _LeaseGone):
                raise
            if isinstance(stop, _Undecided):
                self._warn(row, item, "launch_deferred", stop.detail)
            return LaunchResult(round_id, stop.status, stop.detail)

    def _decide(self, held: _Held, row: _Row, item: ItemRow, repo: RepoSettings) -> LaunchResult:
        use_jobs = self._uses_jobsctl()
        self._preflight(use_jobs)
        found = self._find_run(held, row, item)
        if found is not None:
            return self._commit_launch(held, row, item, "run_adopted", run_id=found)
        if use_jobs:
            job = self._job_by_key(held, row)
            if job is not None:
                return self._commit_launch(held, row, item, "launched", job_id=job, adopted=True)
        if self._admit is not None:
            hold = self._admit(self.rounds.get(row.id))
            if hold is not None:
                raise _Waiting(hold)
        self._capacity(held, row, repo, use_jobs)
        previous = self._previous(held, row, item) if self.settings.previous else None
        args = self._run_args(row, item, repo, previous)
        if use_jobs:
            return self._submit_job(held, row, item, args)
        return self._start_inline(held, row, item, repo, args)

    # -- tools -----------------------------------------------------------------------------

    def _uses_jobsctl(self) -> bool:
        mode = self.settings.use_jobsctl
        if mode == "auto":
            return shutil.which(self.settings.jobsctl_cmd[0]) is not None
        return mode is True

    def _preflight(self, use_jobs: bool) -> None:
        names = [self.settings.review_run_cmd[0]]
        if use_jobs:
            names.append(self.settings.jobsctl_cmd[0])
        for name in names:
            if shutil.which(name) is None:
                raise _Blocked("tool_missing", hold=False)

    def _absolute(self, cmd: Sequence[str]) -> list[str]:
        first = cmd[0]
        found = os.path.abspath(first) if "/" in first else shutil.which(first)
        if found is None:
            raise _Blocked("tool_missing", hold=False)
        return [found, *cmd[1:]]

    def _call(self, held: _Held, call: Callable[[], gateway.Result]) -> gateway.Result:
        try:
            res = call()
        except gateway.GatewayRefusal as error:
            raise _Undecided("gateway_refused") from error
        if held.cancel.is_set() or res.outcome is gateway.Outcome.CANCELLED:
            raise _LeaseGone
        if res.outcome is gateway.Outcome.NOT_FOUND:
            raise _Blocked("tool_missing", hold=False)
        if res.outcome is gateway.Outcome.SPAWN_FAILED:
            raise _Undecided("spawn_failed")
        return res

    def _rr(self, held: _Held, args: Sequence[str]) -> gateway.Result:
        cmd = self.settings.review_run_cmd
        return self._call(
            held,
            lambda: gateway.review_run(cmd, args, cwd=self.settings.jobs_dir, cancel=held.cancel),
        )

    def _jc(self, held: _Held, args: Sequence[str]) -> gateway.Result:
        cmd = self.settings.jobsctl_cmd
        return self._call(
            held,
            lambda: gateway.jobsctl(cmd, args, cwd=self.settings.jobs_dir, cancel=held.cancel),
        )

    # -- runs ------------------------------------------------------------------------------

    def _labels(self, row: _Row) -> tuple[str, str]:
        return (f"rw-item={row.item_id}", f"rw-round={row.n}")

    def _find_run(self, held: _Held, row: _Row, item: ItemRow) -> str | None:
        """The round's run: the newest run with its labels that is not a failed run already in
        ``run_ids``. A lookup that fails, is cut off without a match or shows an unknown state
        decides nothing (:class:`_Undecided`): never a guess."""
        mine, number = self._labels(row)
        res = self._rr(held, ["list", "--label", mine, "--label", number, "--json"])
        doc = _json_doc(res.stdout) if res.ok else None
        runs = doc.get("runs") if doc is not None else None
        if not isinstance(runs, list):
            raise _Undecided("run_lookup_failed")
        best: tuple[str, str] | None = None
        for r in runs:
            if not isinstance(r, dict) or not is_valid_id("run_id", r.get("run_id")):
                raise _Undecided("run_lookup_invalid")
            labels = r.get("labels")
            if not isinstance(labels, list) or mine not in labels or number not in labels:
                raise _Undecided("run_lookup_invalid")
            state = r.get("state")
            if state not in RUN_STATES:
                raise _Undecided("run_state_unknown")
            if state == "failed" and r["run_id"] in row.run_ids:
                continue
            stamp = r.get("created_at")
            key = (stamp if isinstance(stamp, str) else "", r["run_id"])
            if best is None or key > best:
                best = key
        if best is None and doc is not None and doc.get("truncated") is True:
            raise _Undecided("run_lookup_truncated")
        return best[1] if best is not None else None

    def _previous(self, held: _Held, row: _Row, item: ItemRow) -> str | None:
        res = self._rr(
            held, ["list", "--pr", item.pr, "--state", "done", "--label", "rw-round", "--json"]
        )
        doc = _json_doc(res.stdout) if res.ok else None
        runs = doc.get("runs") if doc is not None else None
        if not isinstance(runs, list):
            raise _Undecided("previous_lookup_failed")
        newest = None
        for r in runs:
            if isinstance(r, dict) and is_valid_id("run_id", r.get("run_id")):
                key = (str(r.get("created_at") or ""), r["run_id"])
                if newest is None or key > newest:
                    newest = key
        if newest is None:
            return None
        shown = self._rr(held, ["show", newest[1], "--no-refresh", "--json"])
        if shown.ok:
            return newest[1]
        if shown.returncode == 10:
            self._warn(row, item, "previous_unavailable", None)
            return None
        raise _Undecided("previous_lookup_failed")

    def _run_args(
        self, row: _Row, item: ItemRow, repo: RepoSettings, previous: str | None
    ) -> list[str]:
        mine, number = self._labels(row)
        args = [item.pr, "--json", "--mode", "headless"]
        if repo.review_skill:
            args += ["--skill", repo.review_skill]
        args += ["--label", mine, "--label", number]
        if previous:
            args += ["--previous", previous]
        actor = ACTOR
        if row.launch_override is not None:
            who = row.launch_override.get("actor")
            if not isinstance(who, str) or not who.startswith("human:") or len(who) > 80:
                raise _Undecided("launch_override_damaged")
            args += ["--override-escalation"]
            actor = who
        return [*args, "--actor", actor]

    # -- capacity --------------------------------------------------------------------------

    def _capacity(self, held: _Held, row: _Row, repo: RepoSettings, use_jobs: bool) -> None:
        running = int(self.store.conn.execute(_RUNNING_SQL).fetchone()[0])
        free = repo.max_concurrent - running
        if free <= 0:
            raise _Waiting("max_concurrent")
        if not use_jobs:
            return
        res = self._jc(held, ["capacity", "--queue", self.settings.queue, "--json"])
        doc = _json_doc(res.stdout) if res.ok else None
        queues = doc.get("queues") if doc is not None else None
        mine = None
        if isinstance(queues, list):
            mine = next(
                (
                    q
                    for q in queues
                    if isinstance(q, dict) and q.get("queue") == self.settings.queue
                ),
                None,
            )
        if mine is None or "effective_free" not in mine:
            raise _Undecided("capacity_unreadable")
        eff = mine["effective_free"]
        if eff is None:
            return
        if isinstance(eff, bool) or not isinstance(eff, int) or eff < 0:
            raise _Undecided("capacity_unreadable")
        if eff < 1:
            raise _Waiting("jobsctl_full")

    # -- jobsctl ---------------------------------------------------------------------------

    @staticmethod
    def _key(row: _Row) -> str:
        return f"review:{row.id}:{row.attempt + 1}"

    def _job_doc(self, doc: object, key: str) -> dict[str, Any]:
        if (
            not isinstance(doc, dict)
            or not is_valid_id("job_id", doc.get("id"))
            or doc.get("unique_key") != key
            or not isinstance(doc.get("status"), str)
        ):
            raise _Undecided("job_invalid")
        return doc

    def _job_by_key(self, held: _Held, row: _Row) -> str | None:
        """This launch's own job (by its key), or None. A job this tool withdrew (canceled
        before it ran) is not this launch's: it is submitted again."""
        key = self._key(row)
        res = self._jc(held, ["show", "--unique-key", key, "--no-output", "--json"])
        if res.returncode == 10:
            return None
        doc = _json_doc(res.stdout) if res.ok else None
        if doc is None:
            raise _Undecided("job_lookup_failed")
        job = self._job_doc(doc, key)
        if job["status"] == "canceled" and job.get("reason") == "canceled":
            return None
        return str(job["id"])

    def _submit_job(
        self, held: _Held, row: _Row, item: ItemRow, run_args: list[str]
    ) -> LaunchResult:
        s = self.settings
        key = self._key(row)
        absolute = self._absolute(s.review_run_cmd)
        args = [
            "add", "--queue", s.queue, "--unique-key", key,
            "--label", "owner=review-watch", "--label", f"rw-item={row.item_id}",
            "--label", f"rw-round={row.n}", "--label", f"pr={item.pr}",
            "--max-retries", "0", "--kill-grace", "125s", "--cwd", str(s.jobs_dir), "--json",
            "--actor", ACTOR,
        ]  # fmt: skip
        for name in s.pass_env:
            args += ["--pass-env", name]
        args += ["--", *absolute, "run", *run_args]
        try:
            res = self._jc(held, args)
        except _Undecided:
            res = None
        doc = _json_doc(res.stdout) if res is not None and res.ok else None
        if doc is None or not isinstance(doc.get("job"), dict):
            # The answer is lost or unusable: the job may exist. Ask by key; never add twice.
            job_id = self._job_by_key(held, row)
            if job_id is None:
                raise _Undecided("job_add_failed")
            return self._commit_launch(held, row, item, "launched", job_id=job_id, adopted=True)
        job = self._job_doc(doc["job"], key)
        created = doc.get("created") is True
        warnings = doc.get("warnings")
        codes = (
            {w.get("code") for w in warnings if isinstance(w, dict)}
            if isinstance(warnings, list)
            else set()
        )
        if created and "pass_env_undefined" in codes:
            self._cancel_job(held, str(job["id"]))
            raise _Blocked("pass_env_undefined", hold=True)
        return self._commit_launch(
            held, row, item, "launched", job_id=str(job["id"]), adopted=not created, created=created
        )

    def _cancel_job(self, held: _Held, job_id: str) -> None:
        try:
            self._jc(held, ["cancel", job_id, "--json", "--actor", ACTOR])
        except _Undecided:
            pass  # recovered by key next time (a live job is adopted)

    # -- inline ----------------------------------------------------------------------------

    def _start_inline(
        self, held: _Held, row: _Row, item: ItemRow, repo: RepoSettings, run_args: list[str]
    ) -> LaunchResult:
        s = self.settings
        launch = gateway.Launch(cwd=s.jobs_dir, pass_env=s.pass_env)
        args = ["run", *run_args, "--no-wait"]
        res = self._call(
            held,
            lambda: gateway.review_run(s.review_run_cmd, args, launch=launch, cancel=held.cancel),
        )
        run_id, verdict, mismatch = self._classify(res, row)
        if run_id is not None:
            return self._commit_launch(held, row, item, "launched", run_id=run_id, created=True)
        if verdict is None:
            # Possibly a run exists: look it up before judging the launch lost.
            found = self._find_run(held, row, item)
            if found is not None:
                return self._commit_launch(held, row, item, "run_adopted", run_id=found)
            rc = res.returncode if res.outcome is gateway.Outcome.EXITED else None
            if mismatch:
                verdict = Verdict("failed", "lower_contract_mismatch", rc)
            else:
                verdict = Verdict("retry", "no_run", rc)
        return self._apply(held, row, item, repo, verdict)

    def _classify(self, res: gateway.Result, row: _Row) -> tuple[str | None, Verdict | None, bool]:
        """(run id, verdict, off contract): a run printed, a no-run verdict, or neither."""
        if res.outcome is not gateway.Outcome.EXITED or res.returncode is None:
            return None, None, False
        rc = res.returncode
        doc = _json_doc(res.stdout)
        off = rc == 0
        if doc is not None and "run_id" in doc:
            mine, number = self._labels(row)
            labels = doc.get("labels")
            if (
                is_valid_id("run_id", doc.get("run_id"))
                and doc.get("state") in RUN_STATES
                and isinstance(labels, list)
                and mine in labels
                and number in labels
            ):
                return str(doc["run_id"]), None, False
            return None, None, True
        if doc is not None and "error" in doc:
            return None, classify_no_run(rc, doc["error"]), off
        return None, None, off

    # -- applying a verdict ----------------------------------------------------------------

    def _apply(
        self, held: _Held, row: _Row, item: ItemRow, repo: RepoSettings, v: Verdict
    ) -> LaunchResult:
        after = row.attempt + 1
        if v.kind == "blocked":
            assert v.reason is not None
            raise _Blocked(v.reason, hold=True)
        if v.kind == "retry" and after < repo.max_attempts:
            return self._retry_wait(held, row, item, v)
        base: dict[str, str | int | None] = {"attempt": after, "not_before": None}
        if v.kind == "escalate":
            updates = {
                **base,
                "escalation_kind": "pre_run",
                "hook_decision_ids": json.dumps(list(v.decision_ids)),
            }
            change = self._transition(held, row, "escalated", "pre_run_escalated", updates)
            note = Attention("escalated", "round", row.id, {"kind": "pre_run"})
            return LaunchResult(row.id, "escalated", change=change, attention=(note,))
        updates = {**base, "failure": _failure_json(v)}
        change = self._transition(held, row, "failed", "launch_failed", updates)
        note = Attention(
            "failed",
            "round",
            row.id,
            {"failure_reason": str(v.reason), "retryable": v.kind == "retry"},
        )
        return LaunchResult(
            row.id, "failed", v.reason, change=change, attention=(note,),
            check_closure=v.check_closure,
        )  # fmt: skip

    def _retry_wait(self, held: _Held, row: _Row, item: ItemRow, v: Verdict) -> LaunchResult:
        wait = v.retry_after_s
        due = None if not wait else format_utc(self._now() + timedelta(seconds=wait))
        updates: dict[str, str | int | None] = {
            "queue_reason": "retry_wait",
            "attempt": row.attempt + 1,
            "not_before": due,
            "last_failure": _failure_json(v),
        }
        self._in_place(held, row, item, updates, "launch_retry_wait", str(v.reason))
        return LaunchResult(row.id, "retry_wait", v.reason)

    def _block(self, held: _Held, row: _Row, item: ItemRow, block: _Blocked) -> LaunchResult:
        code = block.detail
        assert code is not None
        due = (
            format_utc(self._now() + timedelta(seconds=self.settings.recheck_seconds))
            if block.hold
            else None
        )
        updates = {"queue_reason": "submit_failed", "not_before": due}
        attention: tuple[Attention, ...] = ()
        with self.store.transaction():
            self._in_place(held, row, item, updates, "launch_blocked", code)
            fired = get_json(self.store.conn, _BLOCKED_META)
            fired = fired if isinstance(fired, dict) else {}
            if code not in fired:
                fired[code] = self.store.now()
                put_json(self.store.conn, _BLOCKED_META, fired, self.store.now())
                attention = (Attention("submit_failed", "round", row.id, {"code": code}),)
        return LaunchResult(row.id, "blocked", code, attention=attention)

    def _in_place(
        self,
        held: _Held,
        row: _Row,
        item: ItemRow,
        updates: Mapping[str, str | int | None],
        code: str,
        key: str,
    ) -> None:
        """Change columns of the still-``queued`` round (no state change), with a warning."""
        with self.store.transaction():
            self.leases.commit_round(
                row.id,
                expected_rev=row.rev,
                expected_state="queued",
                updates=updates,
                lease=held.lease,
            )
            self._warn(row, item, code, key)

    # -- committing ------------------------------------------------------------------------

    def _transition(
        self,
        held: _Held,
        row: _Row,
        to: str,
        cause: str,
        updates: Mapping[str, str | int | None],
    ) -> RoundChange:
        """``queued -> to`` under the lease; a lost compare-and-set re-reads once (a head
        refresh may have raised ``rev``) and goes on only while the round is still queued."""
        current = row
        for _ in range(2):
            try:
                with self.store.transaction():
                    change = self.rounds.transition(
                        row.id, to, cause, expect_state="queued", expect_rev=current.rev,
                        updates=dict(updates), lease=held.lease,
                    )  # fmt: skip
                    if to == "running":
                        self._reset_blocked()
                    return change
            except CasLost:
                current = self._load(row.id)
                if current.state != "queued" or current.queue_reason == "held":
                    raise
        raise CasLost(f"round {row.id} keeps changing", details={"round_id": row.id})

    def _reset_blocked(self) -> None:
        fired = get_json(self.store.conn, _BLOCKED_META)
        if fired:
            put_json(self.store.conn, _BLOCKED_META, {}, self.store.now())

    def _commit_launch(
        self,
        held: _Held,
        row: _Row,
        item: ItemRow,
        cause: str,
        *,
        run_id: str | None = None,
        job_id: str | None = None,
        adopted: bool = False,
        created: bool = False,
    ) -> LaunchResult:
        updates: dict[str, str | int | None] = {
            "attempt": row.attempt + 1,
            "not_before": None,
            "run_id": run_id,
            "job_id": job_id,
        }
        if run_id is not None:
            updates["run_ids"] = json.dumps([*row.run_ids, run_id])
            updates["launch_override"] = None  # a run of the round exists now
        try:
            change = self._transition(held, row, "running", cause, updates)
        except CasLost:
            if created:
                self._cancel_created(held, run_id, job_id)
            raise
        status = "adopted" if cause == "run_adopted" or adopted else "started"
        return LaunchResult(row.id, status, change=change, run_id=run_id, job_id=job_id)

    def _cancel_created(self, held: _Held, run_id: str | None, job_id: str | None) -> None:
        """The round moved on (rejected, closed) while this launch created something: never
        leave it unowned. Best effort; the lease is still ours."""
        try:
            if job_id is not None:
                self._jc(held, ["cancel", job_id, "--json", "--actor", ACTOR])
            if run_id is not None:
                self._rr(held, ["cancel", run_id, "--actor", ACTOR])
        except _Stop:
            pass

    # -- log -------------------------------------------------------------------------------

    def _warn(self, row: _Row, item: ItemRow, code: str, key: str | None) -> None:
        data: dict[str, Any] = {"code": code, "round": row.id, "pr": item.pr}
        if key is not None:
            data["key"] = key
        self.store.append_event(item.id, "warning", data, round_id=row.id, level="warn")
