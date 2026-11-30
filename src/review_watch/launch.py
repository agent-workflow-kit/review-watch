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

Failures are classified by :func:`classify_no_run` (finalize, #23, builds the same verdicts
for a job's exit): ``escalate`` (exit 13 with a ``pre-run`` hook), ``failed`` (exit 11, 12, 20,
2, 10),
``retry`` (retryable exit 12, a launch lost), ``blocked`` (the launch never started: stays
``queued``, ``submit_failed``, ``poll.recheck_interval`` later). An environmental failure
(a read that fails, a spawn that fails, a tool that is missing) never fails a round.

Launches go to the log through the round's ``round_state`` events (the transition causes
``launched``, ``run_adopted``, ``pre_run_escalated``, ``launch_failed``) and ``warning`` events.
They write no ``audit.jsonl`` pair: the interface keeps ``poll`` and state changes in the log only
(``schemas/audit.json`` has no launch action).

The ``post-attention`` outbox rows of a failed, escalated or blocked launch are queued in the
transaction of the transition (or of the once-per-code marker), never after it returns.

Seams: ``admit`` (#25 daily limit: return a queue reason to hold a round),
``LaunchResult.check_closure`` (#24: ``not_open``), ``LaunchReport.started`` and the ``deadline``
of ``launch_queued`` (#28: the poll report's ``started`` counter and the cycle's deadline).

Leases: the round lease is held for the whole launch; the ``launch-slot`` lease is held from the
capacity check to the commit (up to the 30-minute ``review-run run --no-wait`` call, inline), is
never waited for (a launch that finds it held reports ``busy``) and is checked again just before
the commit, so a launch that lost it writes nothing (the run it started is found by its labels).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from . import discover, gateway
from .config import LoadedConfig, RepoSettings, parse_duration
from .dailylimit import DailyLimit
from .hooks import enqueue_attention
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
from .rounds import Attention, IllegalRoundTransition, RoundChange, RoundRow, Rounds
from .sanitize import is_valid_id
from .store import Store, StoreError, check_private_dir, format_utc, map_oserror

__all__ = [
    "BLOCKING_CODES",
    "CANCEL_PENDING_KEY",
    "FAILURE_REASONS",
    "LaunchReport",
    "LaunchResult",
    "LaunchSettings",
    "Launcher",
    "RunLookupError",
    "Verdict",
    "classify_no_run",
    "ensure_jobs_dir",
    "select_run",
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
_CANCEL_META: Final = "launch_cancel_pending"  # {round id: job id} whose cancel did not land
CANCEL_PENDING_KEY: Final = _CANCEL_META
# A cancel recorded in _CANCEL_META is settled by _decide (the next launch of the round) or, when
# the round is closed first, by staleness.Closer (closure cancels every job id left in it).
# Deferral details that mean a tool is unavailable or answered unusably (a timeout, a failed
# lookup, a refused or unspawnable call): they repeat for every later round, so the cycle ends.
# Every other deferral is this round's own data and the next round is tried.
_TOOL_LEVEL_DETAILS: Final = frozenset({
    "gateway_refused", "spawn_failed", "run_lookup_failed", "run_lookup_truncated",
    "previous_lookup_failed", "capacity_unreadable", "job_lookup_failed", "job_add_failed",
    "version_timeout",
})  # fmt: skip
_MAX_HOOK_IDS: Final = 16  # decision ids kept on a round (the same cap as the CLI's)
_OVERRIDE_ACTOR_RE: Final = re.compile(r"human:[A-Za-z0-9._@-]{1,64}")
# jobsctl ``add`` exits that mean the job was never stored (or, for 20, refused): the round fails
# with an existing failure reason. Exit 1 (busy, internal), timeouts and anything else are
# transient: the key is asked for and the next cycle tries again.
_ADD_EXIT_REASON: Final = {
    2: "launch_usage", 10: "launch_usage", 11: "pre_run_vetoed", 13: "lower_refused",
    20: "lower_refused",
}  # fmt: skip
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
    pr_comment_cmd: tuple[str, ...] = ("pr-comment",)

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
            pr_comment_cmd=tuple(s.pr_comment_cmd),
        )


def ensure_jobs_dir(path: Path) -> None:
    """Create ``<state dir>/jobs`` (mode 0700) when missing and check it is ours and private.
    The full poll cycle calls this at its start."""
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
    run_id: str | None = None
    job_id: str | None = None
    # review-run said ``not_open``: the poll cycle re-reads the PR (staleness.apply_pr_read /
    # Items.record_pr_read) for this round's item instead of waiting for its next interval.
    check_closure: bool = False


@dataclass(frozen=True)
class LaunchReport:
    results: tuple[LaunchResult, ...] = field(default_factory=tuple)

    @property
    def started(self) -> int:
        """Rounds that moved to ``running`` (the poll report's ``started``)."""
        return sum(1 for r in self.results if r.status in ("started", "adopted"))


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
    raw_reason = error.get("reason")
    reason = raw_reason if isinstance(raw_reason, str) else None  # a list or dict is no reason
    lower = _lower_reason(error.get("lower_code"))
    if returncode == 13:
        if error.get("hook") != "pre-run":
            return None
        ids = error.get("decision_ids", [])
        kept: tuple[str, ...] = ()  # the escalation stands even when its ids are malformed
        if (
            isinstance(ids, list)
            and len(ids) <= _MAX_DECISION_IDS
            and all(is_valid_id("decision_id", i) for i in ids)
        ):
            kept = tuple(str(i) for i in ids)
        return Verdict("escalate", None, 13, decision_ids=kept)
    if returncode == 11:
        return Verdict("failed", "pre_run_vetoed", 11)
    if returncode == 12:
        if reason in ENVELOPE_BLOCKS:
            return Verdict("blocked", str(reason), 12)
        details = error.get("details")
        if isinstance(details, Mapping) and details.get("retryable") is True:
            why = reason if reason in FAILURE_REASONS else "lower_failed"
            return Verdict("retry", why, 12, lower, _retry_after(details))
        why = reason if reason in FAILURE_REASONS else None
        return Verdict("failed", why or "lower_contract_mismatch", 12, lower)
    if returncode == 20:
        why = reason if reason in FAILURE_REASONS else None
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


class RunLookupError(Exception):
    """``review-run list`` for a round's labels could not be read as a decision: ``detail`` is
    the cause (``run_lookup_failed``, ``run_lookup_invalid``, ``run_state_unknown``,
    ``run_lookup_truncated``); nothing may be decided from it."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def select_run(
    doc: Mapping[str, Any] | None, mine: str, number: str, run_ids: Sequence[str]
) -> str | None:
    """The round's run in a ``review-run list --label <mine> --label <number> --json`` answer:
    the newest run carrying both labels that is not a failed run already in ``run_ids`` and not
    one review-watch itself canceled (the round moved on). ``None`` when there is none; raises
    :class:`RunLookupError` for an unreadable, off-contract or cut-off answer (shared by launch
    and finalize, so both pick the same run)."""
    runs = doc.get("runs") if doc is not None else None
    if not isinstance(runs, list):
        raise RunLookupError("run_lookup_failed")
    best: tuple[str, str] | None = None
    for r in runs:
        if not isinstance(r, dict) or not is_valid_id("run_id", r.get("run_id")):
            raise RunLookupError("run_lookup_invalid")
        labels = r.get("labels")
        if not isinstance(labels, list) or mine not in labels or number not in labels:
            raise RunLookupError("run_lookup_invalid")
        state = r.get("state")
        if not isinstance(state, str) or state not in RUN_STATES:  # untrusted: may be a list
            raise RunLookupError("run_state_unknown")
        if state == "failed" and r["run_id"] in run_ids:
            continue
        if state == "failed" and r.get("reason") == "canceled" and r.get("cancel_requested_at"):
            continue  # one this launch canceled itself (the round moved on): never adopted
        stamp = r.get("created_at")
        key = (stamp if isinstance(stamp, str) else "", r["run_id"])
        if best is None or key > best:
            best = key
    if best is None and doc is not None and doc.get("truncated") is True:
        raise RunLookupError("run_lookup_truncated")
    return best[1] if best is not None else None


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
        self.fence: Lease | None = None  # the launch-slot lease, checked at the commit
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
        # The daily limit by default; a caller's own ``admit`` replaces it (tests, #28 wiring).
        self._admit = (
            admit if admit is not None else DailyLimit.from_config(store, rounds, loaded).admit
        )
        self._interval = heartbeat_interval
        self._probed: dict[str, bool] = {}  # tool -> its ``--version`` was supported (per cycle)

    # -- public ----------------------------------------------------------------------------

    def launch_queued(
        self,
        *,
        deadline: float | None = None,
        should_stop: Callable[[], bool] | None = None,
        only: Collection[str] | None = None,
    ) -> LaunchReport:
        """Launch every due queued round, oldest first, until capacity, a block, a tool-level
        deferral, ``deadline`` (``time.monotonic`` seconds) or ``should_stop`` (checked before
        each round: the poll cycle's lost lease or cancel) stops it. ``only`` limits the rounds
        (``poll --repo``). Never raises for one round's trouble: a damaged round is deferred and
        the next one is tried."""
        results: list[LaunchResult] = []
        for (round_id,) in self.store.conn.execute(_QUEUED_SQL).fetchall():
            if only is not None and round_id not in only:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                break
            if should_stop is not None and should_stop():
                break
            try:
                result = self.launch(round_id)
            except (StoreError, gateway.GatewayRefusal) as error:
                result = LaunchResult(round_id, "deferred", "round_error")
                self._warn_round(round_id, "launch_deferred", type(error).__name__)
            if result.status != "skipped":
                results.append(result)
            if (
                result.status == "blocked"
                or result.detail in ("jobsctl_full", "launch_slot_busy")
                or self._tool_level_deferral(result)
            ):
                break  # no further launch this cycle
        return LaunchReport(tuple(results))

    @staticmethod
    def _tool_level_deferral(result: LaunchResult) -> bool:
        """A deferral that a tool or its answer caused would repeat for every later round (each
        waiting out a timeout); one that only this round's own data caused would not."""
        return result.status == "deferred" and result.detail in _TOOL_LEVEL_DETAILS

    def launch(self, round_id: str) -> LaunchResult:
        """Launch one round if it is queued, not held and due; see :class:`LaunchResult`."""
        try:
            row = self._load(round_id)
        except _Stop as stop:  # a damaged column: nothing is decided
            self._warn_round(round_id, "launch_deferred", stop.detail)
            return LaunchResult(round_id, stop.status, stop.detail)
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
            held.fence = slot.lease
            return self._launch_held(round_id, held)
        except _LeaseGone:
            return LaunchResult(round_id, "lease_lost")
        except LeaseLost:
            return LaunchResult(round_id, "lease_lost")
        except _Stop as stop:  # outside _launch_held's own handler (a damaged read)
            self._warn_round(round_id, "launch_deferred", stop.detail)
            return LaunchResult(round_id, stop.status, stop.detail)
        except (CasLost, LeaseHeld, ItemCasLost):
            return LaunchResult(round_id, "busy", "cas_lost")
        except IllegalRoundTransition:  # e.g. the round was held meanwhile
            return LaunchResult(round_id, "busy", "transition_refused")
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
        # ``queue_reason`` is recomputed each cycle by the poll cycle (Rounds.release_wait and
        # DailyLimit.settle); here only the stored one and ``not_before`` decide.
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
        self._preflight(held, use_jobs, repo.auto_post.enabled or repo.auto_approve.enabled)
        found = self._find_run(held, row, item)
        if found is not None:
            return self._commit_launch(held, row, item, "run_adopted", run_id=found)
        if use_jobs:
            self._settle_pending_cancel(held, row)
            job = self._job_by_key(held, row)
            if job is not None:
                return self._commit_launch(held, row, item, "launched", job_id=job, adopted=True)
        if self._admit is not None:  # the daily limit (exempt, retried and resumed rounds pass)
            hold = self._admit(self.rounds.get(row.id))
            if hold is not None:
                raise _Waiting(hold)
        self._capacity(held, row, repo, use_jobs)
        previous = self._previous(held, row, item) if self.settings.previous else None
        args = self._run_args(row, item, repo, previous)
        if use_jobs:
            return self._submit_job(held, row, item, repo, args)
        return self._start_inline(held, row, item, repo, args)

    # -- tools -----------------------------------------------------------------------------

    def _uses_jobsctl(self) -> bool:
        mode = self.settings.use_jobsctl
        if mode == "auto":
            return shutil.which(self.settings.jobsctl_cmd[0]) is not None
        return mode is True

    def _preflight(self, held: _Held, use_jobs: bool, automatic: bool) -> None:
        names = [self.settings.review_run_cmd[0]]
        if use_jobs:
            names.append(self.settings.jobsctl_cmd[0])
        if automatic:
            names.append(self.settings.pr_comment_cmd[0])
        for name in names:
            if shutil.which(name) is None:
                raise _Blocked("tool_missing", hold=False)
        # review-run always; pr-comment only when an automatic action may call it for this repo
        # (interface: poll step 2). ``--version`` only: nothing is changed by the probe.
        self._probe(held, "review-run", self.settings.review_run_cmd, gateway.review_run)
        if automatic:
            self._probe(held, "pr-comment", self.settings.pr_comment_cmd, gateway.pr_comment)

    def _probe(
        self,
        held: _Held,
        tool: str,
        cmd: tuple[str, ...],
        call: Callable[..., gateway.Result],
    ) -> None:
        """Check ``<tool> --version`` once per launcher (a cycle), the failure too: a tool that is
        gone, fails, prints something else than ``<tool> X.Y.Z`` or is another minor than the
        pinned one blocks every launch of the cycle (``tool_missing`` / ``tool_too_old``, never
        a guess). A lost answer (timeout, spawn failure, cancel) decides nothing and is not
        remembered."""
        if tool not in self._probed:
            res = self._call(
                held,
                lambda: call(cmd, ["--version"], cwd=self.settings.jobs_dir, cancel=held.cancel),
            )
            if res.outcome is gateway.Outcome.TIMEOUT:
                raise _Undecided("version_timeout")
            ok = (
                res.outcome is gateway.Outcome.EXITED
                and res.returncode == 0
                and (text := discover.parse_version(tool, res.stdout)) is not None
                and discover.supported_version(tool, text)
            )
            self._probed[tool] = ok
        if not self._probed[tool]:
            raise _Blocked("tool_too_old", hold=False)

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
        ``run_ids`` (:func:`select_run`). A lookup that fails, is cut off without a match or shows
        an unknown state decides nothing (:class:`_Undecided`): never a guess."""
        mine, number = self._labels(row)
        res = self._rr(held, ["list", "--label", mine, "--label", number, "--json"])
        doc = _json_doc(res.stdout) if res.ok else None
        try:
            return select_run(doc, mine, number, row.run_ids)
        except RunLookupError as error:
            raise _Undecided(error.detail) from error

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
            if not isinstance(who, str) or _OVERRIDE_ACTOR_RE.fullmatch(who) is None:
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

    @staticmethod
    def _withdrawn(job: Mapping[str, Any]) -> bool:
        """A job this launch cannot own: canceled before it ran (by this tool, for
        ``pass_env_undefined``) or failed ``missing_env`` at its start. Neither holds the key
        any more, so the launch is submitted again (and is blocked again when the variable is
        still undefined)."""
        return (job["status"] == "canceled" and job.get("reason") == "canceled") or (
            job["status"] == "failed" and job.get("reason") == "missing_env"
        )

    def _find_job(self, held: _Held, row: _Row) -> dict[str, Any] | None:
        """The job with this launch's key, or None when there is none."""
        key = self._key(row)
        res = self._jc(held, ["show", "--unique-key", key, "--no-output", "--json"])
        if res.returncode == 10:
            return None
        doc = _json_doc(res.stdout) if res.ok else None
        if doc is None:
            raise _Undecided("job_lookup_failed")
        return self._job_doc(doc, key)

    def _job_by_key(self, held: _Held, row: _Row) -> str | None:
        """This launch's own job (by its key), or None. A withdrawn job (:meth:`_withdrawn`) is
        not this launch's. The job record does not say whether its ``--pass-env`` names were
        defined, so a job found here with names declared is adopted as it stands: if a name was
        undefined it fails ``missing_env`` at its start (a launch lost, #23) and the next launch
        is blocked by ``add``'s own warning (Residual risks)."""
        job = self._find_job(held, row)
        if job is None or self._withdrawn(job):
            return None
        return str(job["id"])

    def _add_verdict(self, res: gateway.Result) -> Verdict | None:
        """The failed round for an ``add`` that exited with a permanent refusal, else None."""
        if res.outcome is not gateway.Outcome.EXITED or res.returncode is None:
            return None
        reason = _ADD_EXIT_REASON.get(res.returncode)
        if reason is None:
            return None
        doc = _json_doc(res.stdout)
        error = doc.get("error") if doc is not None else None
        code = error.get("code") if isinstance(error, dict) else None
        return Verdict("failed", reason, res.returncode, _lower_reason(code))

    def _submit_job(
        self, held: _Held, row: _Row, item: ItemRow, repo: RepoSettings, run_args: list[str]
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
        if res is not None and not res.ok:
            verdict = self._add_verdict(res)
            if verdict is not None:
                if verdict.exit_code == 20:  # refused: a job may hold the key (duplicate_key)
                    found = self._job_by_key(held, row)
                    if found is not None:
                        return self._commit_launch(
                            held, row, item, "launched", job_id=found, adopted=True
                        )
                return self._apply(held, row, item, repo, verdict)
        doc = _json_doc(res.stdout) if res is not None and res.ok else None
        if doc is None or not isinstance(doc.get("job"), dict):
            # The answer is lost or unusable: the job may exist. Ask by key; never add twice.
            job = self._find_job(held, row)
            if job is not None and job["status"] == "failed" and job.get("reason") == "missing_env":
                raise _Blocked("pass_env_undefined", hold=True)
            if job is None or self._withdrawn(job):
                raise _Undecided("job_add_failed")
            return self._commit_launch(
                held, row, item, "launched", job_id=str(job["id"]), adopted=True
            )
        job = self._job_doc(doc["job"], key)
        created = doc.get("created") is True
        warnings = doc.get("warnings")
        codes = (
            {w.get("code") for w in warnings if isinstance(w, dict)}
            if isinstance(warnings, list)
            else set()
        )
        if created and job["status"] == "failed" and job.get("reason") == "missing_env":
            # the pass that ``add`` triggered already started and failed it: nothing to cancel
            raise _Blocked("pass_env_undefined", hold=True)
        if created and "pass_env_undefined" in codes:
            if not self._cancel_settled(held, str(job["id"])):
                self._set_pending_cancel(row.id, str(job["id"]))
            raise _Blocked("pass_env_undefined", hold=True)
        return self._commit_launch(
            held, row, item, "launched", job_id=str(job["id"]), adopted=not created, created=created
        )

    def _cancel_settled(self, held: _Held, job_id: str) -> bool:
        """``jobsctl cancel`` landed (0), or the job is gone (10). Exit 20 is a refusal, ``live``
        for a running job: it is settled only when ``show`` finds the job withdrawn (canceled, or
        failed ``missing_env``). A busy jobsctl, a timeout or an unreadable answer is not
        settled."""
        try:
            res = self._jc(held, ["cancel", job_id, "--json", "--actor", ACTOR])
            if res.ok or res.returncode == 10:
                return True
            if res.returncode != 20:
                return False
            shown = self._jc(held, ["show", job_id, "--no-output", "--json"])
        except _Undecided:
            return False
        if shown.returncode == 10:
            return True
        doc = _json_doc(shown.stdout) if shown.ok else None
        return doc is not None and isinstance(doc.get("status"), str) and self._withdrawn(doc)

    def _set_pending_cancel(self, round_id: str, job_id: str | None) -> None:
        with self.store.transaction():
            pending = get_json(self.store.conn, _CANCEL_META)
            pending = pending if isinstance(pending, dict) else {}
            if job_id is None:
                pending.pop(round_id, None)
            else:
                pending[round_id] = job_id
            put_json(self.store.conn, _CANCEL_META, pending, self.store.now())

    def _settle_pending_cancel(self, held: _Held, row: _Row) -> None:
        """A job this tool withdrew (``pass_env_undefined``) whose cancel did not land is
        canceled before anything else: the round stays blocked until it is, so the live job is
        never adopted as the launch."""
        pending = get_json(self.store.conn, _CANCEL_META)
        job_id = pending.get(row.id) if isinstance(pending, dict) else None
        if not isinstance(job_id, str):
            return
        if not self._cancel_settled(held, job_id):
            raise _Blocked("pass_env_undefined", hold=True)
        self._set_pending_cancel(row.id, None)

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
                and isinstance(doc.get("state"), str)  # untrusted: a list or dict is unhashable
                and doc["state"] in RUN_STATES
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
            before = self.rounds.get(row.id).hook_decision_ids  # a pre-round hook's ids stay
            merged = list(dict.fromkeys([*before, *v.decision_ids]))[:_MAX_HOOK_IDS]
            updates = {
                **base,
                "escalation_kind": "pre_run",
                "hook_decision_ids": json.dumps(merged),
            }
            note = Attention("escalated", "round", row.id, {"kind": "pre_run"})
            change = self._transition(
                held, row, "escalated", "pre_run_escalated", updates, attention=note
            )
            return LaunchResult(row.id, "escalated", change=change)
        if v.kind == "retry":  # the launches are used up: the failure is final
            v = replace(v, kind="failed")
        updates = {**base, "failure": _failure_json(v)}
        # The ``post-attention`` is queued in the transition's own transaction.
        note = Attention(
            "failed", "round", row.id, {"failure_reason": str(v.reason), "retryable": False}
        )
        change = self._transition(held, row, "failed", "launch_failed", updates, attention=note)
        return LaunchResult(
            row.id, "failed", v.reason, change=change, check_closure=v.check_closure
        )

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
        with self.store.transaction():
            self._in_place(held, row, item, updates, "launch_blocked", code)
            fired = get_json(self.store.conn, _BLOCKED_META)
            fired = fired if isinstance(fired, dict) else {}
            if code not in fired:
                fired[code] = self.store.now()
                put_json(self.store.conn, _BLOCKED_META, fired, self.store.now())
                # Queued with the once-per-code marker: both commit or neither does.
                enqueue_attention(
                    self.store, Attention("submit_failed", "round", row.id, {"code": code})
                )
        return LaunchResult(row.id, "blocked", code)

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
        *,
        attention: Attention | None = None,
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
                    if attention is not None:
                        enqueue_attention(self.store, attention)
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
            if held.fence is not None:  # the slot is still ours (a lost one: recovered by key)
                self.leases.ensure_held(held.fence)
            change = self._transition(held, row, "running", cause, updates)
        except (LeaseLost, _LeaseGone):
            raise  # what was created is found again by its labels or key
        except Exception:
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

    def _warn_round(self, round_id: str, code: str, key: str | None) -> None:
        """A warning for a round that could not be read as a whole (best effort)."""
        try:
            base = self.rounds.get(round_id)
            item = self.rounds.items.get(base.item_id)
            data: dict[str, Any] = {"code": code, "round": round_id, "pr": item.pr}
            if key is not None:
                data["key"] = key
            self.store.append_event(item.id, "warning", data, round_id=round_id, level="warn")
        except StoreError:
            pass

    def _warn(self, row: _Row, item: ItemRow, code: str, key: str | None) -> None:
        data: dict[str, Any] = {"code": code, "round": row.id, "pr": item.pr}
        if key is not None:
            data["key"] = key
        self.store.append_event(item.id, "warning", data, round_id=row.id, level="warn")
