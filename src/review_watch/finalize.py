"""Finalize: read a round's run, apply the run-outcomes table, store drafts (issue #23).

One idempotent step per ``running`` or ``escalated`` round (interface: Finalize, Run outcomes),
run under the round's own lease with a heartbeat whose loss cancels the call in flight:
:meth:`Finalizer.finalize` for one round, :meth:`Finalizer.finalize_active` for every one.

What a step does, in order:

1. **Find the run**: the stored run id, else the round's labels through ``review-run list``
   (:func:`~review_watch.launch.select_run`, the same pick launch uses: the newest run that is not
   a failed run already in ``run_ids``). A lookup that fails or is cut off decides nothing.
2. **Read it** with plain ``review-run show <run> --json`` (it refreshes) and check it is the
   round's run (id, pr, labels, a known state); an off-contract object fails the round
   (``lower_contract_mismatch``), an unreadable answer or a failing tool decides nothing.
3. **Follow it**: ``running`` records the run id, phase and ``session_launched`` in place;
   ``escalated`` makes the round ``escalated`` (one ``post-attention`` per episode); ``failed``
   retries (``running -> queued``, never through ``failed``) while launches are below
   ``max_attempts`` and the failure is retryable, else the round fails with the run's failure;
   ``done`` reads the draft (``review-run show --draft``), checks it against the run (draft id,
   pr, anchor head, ``meta.review_run``), validates it with ``pr-comment draft check -`` and
   stores it as revision 1, in the same transaction as the ``drafted`` transition and the
   ``post-draft`` outbox row.
4. **No run**: with jobsctl the job decides (the table's rows: held with ``exit_13`` escalates,
   exit 11 vetoes, any other end is a lost launch, a live job changes nothing); without one the
   launch left nothing to observe.
5. A **held job** is resolved (``jobsctl resolve``) *before* the round leaves ``running`` or
   ``escalated``; ``not_held`` and a job that is gone are success. A resolve that fails leaves the
   round where it is, so the next step retries it.

Safety rules:

* Everything a sibling prints is untrusted. Ids, shas, states and enums are validated against
  their grammars before they are stored; the draft is stored as bytes, never interpreted beyond
  the checks above; ``meta.review_run`` is checked field by field and stored only when it passes
  (a draft that fails any check is ``draft_invalid``). Nothing from a run is put in argv, env or
  a hook payload.
* An environmental failure (a tool missing, a call that times out, an unreadable answer) never
  fails a round: the step is ``deferred`` and the next ``poll`` repeats it. Only a fact the tools
  stated (a failed run, a vetoed launch, an invalid draft, a lost launch) ends or retries one.
* Every state change is a compare-and-set on ``state`` and ``rev`` under the lease, together with
  its log event and outbox rows in one transaction, so a crash between the observation and the
  record loses nothing and a second poller never writes a second ``post-draft``.
* An escalated round whose run goes on (answered through ``agent-spawn resume``) first returns to
  ``running`` (cause ``resumed``) in the same transaction, because the transition table has no
  direct ``escalated -> drafted`` edge.

Seams: round closure and its cancels (#24) call :meth:`Finalizer.resolve_job` for a held job;
the daily limit (#25) is a launch matter; ``poll`` (#28) calls :meth:`Finalizer.finalize_active`
and counts ``FinalizeReport.finalized``; ``show`` and ``accept`` call :meth:`Finalizer.finalize`.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from . import gateway, hooks
from .config import LoadedConfig
from .items import ItemCasLost, ItemRow
from .launch import (
    ACTOR,
    RUN_STATES,
    RunLookupError,
    Verdict,
    _json_doc,  # pyright: ignore[reportPrivateUsage]
    _lower_reason,  # pyright: ignore[reportPrivateUsage]
    select_run,
)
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
from .rounds import Attention, IllegalRoundTransition, RoundChange, Rounds
from .sanitize import is_safe_char, is_valid_id
from .store import MAX_REVISION_BYTES, Store, StoreError, format_utc

__all__ = [
    "DraftInvalid",
    "FinalizeReport",
    "FinalizeResult",
    "FinalizeSettings",
    "Finalizer",
    "check_draft",
    "check_meta",
]

PHASES: Final = frozenset({"prefetch", "code_run", "session", "finalize"})
JOB_STATUSES: Final = frozenset(
    {"queued", "starting", "running", "held", "done", "failed", "canceled"}
)
_JOB_ENDED: Final = frozenset({"done", "failed", "canceled"})
_MAX_RETRY_AFTER: Final = 86400
_MAX_META_BYTES: Final = 64 * 1024
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_DRAFT_ID_RE: Final = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_AGENT_RE: Final = re.compile(r"ag-[a-z2-7]{8}")
_FILE_RE: Final = re.compile(r"f[0-9]{4}")
_SKIP_REASONS: Final = frozenset({"size_cap", "file_cap", "truncated", "not_reviewed"})
_MAX_SKIPPED: Final = 9999
_MAX_COUNT: Final = 10**9
# review-run's pinned run schema (defs.json failed_reason): a run object may carry no other.
RUN_FAILURE_REASONS: Final = frozenset(
    {
        "prefetch_failed", "stale_head", "too_large", "launch_failed", "canceled", "session_failed",
        "unreported", "killed", "timeout", "lost", "runner_lost", "agent_gone", "expired",
        "implicit_done", "artifact_missing", "artifact_mismatch", "skill_missing",
        "artifact_invalid", "internal",
    }
)  # fmt: skip
_SKILL_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_MODES: Final = frozenset({"headless", "interactive"})
_RISKS: Final = frozenset({"low", "medium", "high"})
_COVERAGE: Final = frozenset({"full", "partial"})
_SANDBOX: Final = frozenset({"required", "preferred", "off"})
_VERDICTS: Final = frozenset({"approve", "comment", "request_changes"})
_SEVERITIES: Final = ("blocker", "major", "minor", "nit", "info", "unspecified")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"

_MAX_BASE_REF: Final = 256  # the round store's own bound
_ROW_SQL: Final = (
    "SELECT escalation_kind, run_id, run_ids, job_id, phase, session_launched, hook_decision_ids,"
    " escalated_since FROM rounds WHERE id = ?"
)
_ACTIVE_SQL: Final = (
    "SELECT id FROM rounds WHERE state IN ('running', 'escalated') ORDER BY created_at, id"
)


# --- settings and results ---------------------------------------------------------------------


@dataclass(frozen=True)
class FinalizeSettings:
    """What a finalize step reads from the config: the tool commands and the jobs directory."""

    review_run_cmd: tuple[str, ...]
    jobsctl_cmd: tuple[str, ...]
    pr_comment_cmd: tuple[str, ...]
    jobs_dir: Path

    @classmethod
    def from_config(cls, loaded: LoadedConfig, root: Path) -> FinalizeSettings:
        s = loaded.settings
        return cls(
            review_run_cmd=tuple(s.review_run_cmd),
            jobsctl_cmd=tuple(s.jobsctl_cmd),
            pr_comment_cmd=tuple(s.pr_comment_cmd),
            jobs_dir=Path(root) / "jobs",
        )


@dataclass(frozen=True)
class FinalizeResult:
    """What one step did. ``status``:

    ``finalized`` (the round changed state: ``outcome`` says how: ``drafted``, ``escalated``,
    ``failed``, ``retry``, ``resumed``), ``noted`` (still in its state, facts recorded),
    ``unchanged`` (nothing to do: the run or job is still going, an escalation already
    recorded), ``skipped`` (not ``running``/``escalated``, or a ``pre_run`` escalation with no
    job), ``deferred`` (an environmental failure decided nothing; ``detail`` says which),
    ``busy`` (the lease is held or a compare-and-set was lost twice) and ``lease_lost``.
    """

    round_id: str
    status: str
    outcome: str | None = None
    detail: str | None = None
    change: RoundChange | None = None
    run_id: str | None = None
    event_ids: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return self.status == "finalized"


@dataclass(frozen=True)
class FinalizeReport:
    results: tuple[FinalizeResult, ...] = field(default_factory=tuple)

    @property
    def finalized(self) -> int:
        """Rounds that changed state (the poll report's ``finalized``)."""
        return sum(1 for r in self.results if r.changed)


# --- pure checks ------------------------------------------------------------------------------


class DraftInvalid(Exception):
    """A draft (or its ``meta``) that fails a check; the round ends ``failed``/``draft_invalid``.
    ``detail`` is a fixed cause, never text from the draft."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise ValueError("NaN or Infinity")


def _is_int(value: object, low: int = 0) -> bool:
    return type(value) is int and value >= low


def _in(value: object, allowed: frozenset[str]) -> bool:
    """Membership of an untrusted value: a list or dict is not hashable and is never a member."""
    return isinstance(value, str) and value in allowed


def _need(ok: bool, detail: str) -> None:
    if not ok:
        raise DraftInvalid(detail)


def _skip_entry_ok(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and set(entry) == {"file", "reason"}
        and isinstance(entry["file"], str)
        and _FILE_RE.fullmatch(entry["file"]) is not None
        and _in(entry["reason"], _SKIP_REASONS)
    )


def check_meta(meta: object, run_id: str) -> dict[str, Any]:
    """``meta.review_run`` of a draft: the fields the later decisions read, checked for type,
    enum and bound (review-run's pinned ``meta.review_run`` schema lists the rest). Returns it
    when it passes; anything else is :class:`DraftInvalid` (fail closed)."""
    _need(isinstance(meta, dict), "meta_invalid")
    assert isinstance(meta, dict)
    try:
        size = len(json.dumps(meta, ensure_ascii=True, separators=(",", ":")))
    except (TypeError, ValueError, RecursionError) as error:
        raise DraftInvalid("meta_invalid") from error
    _need(size <= _MAX_META_BYTES, "meta_too_large")
    required = {
        "version", "run_id", "skill", "skill_version", "skill_checked", "mode", "session",
        "verdict", "risk", "risk_reasons", "summary", "severity_counts", "coverage", "pr",
        "code_run", "head_at_end", "head_moved", "normalized", "previous_run",
    }  # fmt: skip
    _need(set(meta) == required, "meta_fields")
    _need(meta["version"] == 1 and type(meta["version"]) is int, "meta_version")
    _need(meta["run_id"] == run_id, "meta_run_id")
    _need(
        isinstance(meta["skill"], str) and _SKILL_RE.fullmatch(meta["skill"]) is not None, "skill"
    )
    _need(meta["skill_version"] is None or isinstance(meta["skill_version"], str), "skill_version")
    _need(type(meta["skill_checked"]) is bool, "skill_checked")
    _need(_in(meta["mode"], _MODES), "mode")
    _need(_in(meta["verdict"], _VERDICTS), "verdict")
    _need(_in(meta["risk"], _RISKS), "risk")
    reasons = meta["risk_reasons"]
    _need(
        isinstance(reasons, list)
        and len(reasons) <= 10
        and all(isinstance(r, str) for r in reasons),
        "risk_reasons",
    )
    _need(isinstance(meta["summary"], str), "summary")
    counts = meta["severity_counts"]
    _need(
        isinstance(counts, dict)
        and set(counts) == set(_SEVERITIES)
        and all(_is_int(v) and v <= _MAX_COUNT for v in counts.values()),
        "severity_counts",
    )
    cov = meta["coverage"]
    _need(isinstance(cov, dict) and _in(cov.get("status"), _COVERAGE), "coverage")
    assert isinstance(cov, dict)
    skipped = cov.get("skipped")
    _need(
        isinstance(skipped, list)
        and len(skipped) <= _MAX_SKIPPED
        and all(_skip_entry_ok(x) for x in skipped),
        "coverage_skipped",
    )
    session = meta["session"]
    _need(
        isinstance(session, dict)
        and _in(session.get("sandbox"), _SANDBOX)
        and type(session.get("tools_checked")) is bool
        and _is_int(session.get("tools_unexpected")),
        "session",
    )
    _need(isinstance(meta["pr"], dict), "pr_facts")
    code_run = meta["code_run"]
    _need(isinstance(code_run, dict) and isinstance(code_run.get("status"), str), "code_run")
    head_end = meta["head_at_end"]
    _need(
        head_end is None or (isinstance(head_end, str) and _SHA_RE.fullmatch(head_end) is not None),
        "head_at_end",
    )
    _need(meta["head_moved"] is None or type(meta["head_moved"]) is bool, "head_moved")
    _need(isinstance(meta["normalized"], list) and len(meta["normalized"]) <= 201, "normalized")
    prev = meta["previous_run"]
    _need(prev is None or is_valid_id("run_id", prev), "previous_run")
    return meta


def check_draft(
    data: bytes, run: Mapping[str, Any], pr: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The stored draft ``data`` against the run object that produced it: valid UTF-8 JSON
    without duplicate keys, the run's ``draft_id``, the item's ``pr`` and the run's anchor head,
    and a valid ``meta`` holding exactly ``review_run``. Returns ``(draft, meta.review_run)``.
    ``pr-comment draft check -`` (the schema and the text rules) is the caller's next step."""
    _need(len(data) <= MAX_REVISION_BYTES, "draft_too_large")
    try:
        text = data.decode("utf-8")
        doc = json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise DraftInvalid("draft_unparseable") from error
    _need(isinstance(doc, dict), "draft_not_object")
    draft_id = run.get("draft_id")
    _need(
        isinstance(draft_id, str) and _DRAFT_ID_RE.fullmatch(draft_id) is not None, "run_draft_id"
    )
    _need(doc.get("draft_id") == draft_id, "draft_id_mismatch")
    _need(run.get("pr") == pr and doc.get("pr") == pr, "pr_mismatch")
    anchor = run.get("anchor")
    head = anchor.get("head_sha") if isinstance(anchor, dict) else None
    _need(isinstance(head, str) and _SHA_RE.fullmatch(head) is not None, "run_anchor")
    draft_anchor = doc.get("anchor")
    _need(
        isinstance(draft_anchor, dict) and draft_anchor.get("head_sha") == head, "anchor_mismatch"
    )
    wrapper = doc.get("meta")
    _need(isinstance(wrapper, dict) and set(wrapper) == {"review_run"}, "meta_missing")
    assert isinstance(wrapper, dict)
    return doc, check_meta(wrapper["review_run"], str(run["run_id"]))


def _failure(
    reason: str,
    *,
    retryable: bool = False,
    retry_after_s: int | None = None,
    exit_code: int | None = None,
    lower_reason: str | None = None,
) -> str:
    return json.dumps(
        {
            "reason": reason,
            "retryable": retryable,
            "retry_after_s": retry_after_s,
            "exit_code": exit_code,
            "lower_reason": lower_reason,
        },
        sort_keys=True,
    )


def _later(stamp: object, since: str | None) -> bool:
    """Is the run's ``escalated_at`` after the round's recorded ``escalated_since``?"""
    if not isinstance(stamp, str) or since is None:
        return False
    try:
        # A stamp without an offset is read as UTC, so comparing it with an aware one never raises.
        a, b = (datetime.fromisoformat(v) for v in (stamp, since))
        a = a if a.tzinfo else a.replace(tzinfo=UTC)
        b = b if b.tzinfo else b.replace(tzinfo=UTC)
        return a > b
    except (ValueError, TypeError):
        return False


def _retry_after(value: object) -> int | None:
    if type(value) is not int or value < 0:
        return None
    return min(value, _MAX_RETRY_AFTER)


# --- control flow -----------------------------------------------------------------------------


class _Defer(Exception):
    """An environmental failure: nothing was decided, the next cycle repeats the step."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _TooLarge(Exception):
    """A read the round depends on printed more than the output cap: fail closed."""


class _LeaseGone(Exception):
    """The lease was lost (or the call cancelled for it): write nothing more."""


class _Held:
    def __init__(self, lease: Lease, beat: Heartbeat, leases: Leases, cancel: threading.Event):
        self.lease = lease
        self.beat = beat
        self.cancel = cancel
        self._leases = leases

    def close(self) -> None:
        self.beat.stop()  # before release: a stopped heartbeat never reports a loss
        self._leases.release(self.lease)


@dataclass(frozen=True)
class _Row:
    id: str
    item_id: str
    n: int
    state: str
    rev: int
    attempt: int
    escalation_kind: str | None
    run_id: str | None
    run_ids: tuple[str, ...]
    job_id: str | None
    phase: str | None
    session_launched: bool
    hook_decision_ids: tuple[str, ...]
    escalated_since: str | None


def _usable_base_ref(value: object) -> bool:
    """The draft's ``anchor.base_ref`` as the round stores it (see ``rounds``): a short printable
    string. Anything else is not written, so staleness never compares against a damaged base."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= _MAX_BASE_REF
        and all(is_safe_char(c) for c in value)
    )


def _strings(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    try:
        value = json.loads(str(raw))
    except ValueError as error:
        raise _Defer("column_damaged") from error
    if not isinstance(value, list):
        raise _Defer("column_damaged")
    return tuple(v for v in value if isinstance(v, str))


# --- the finalizer ----------------------------------------------------------------------------


class Finalizer:
    """Finalizes running and escalated rounds. One per command; cheap."""

    def __init__(
        self,
        store: Store,
        leases: Leases,
        rounds: Rounds,
        settings: FinalizeSettings,
        loaded: LoadedConfig,
        *,
        heartbeat_interval: float | None = None,
    ) -> None:
        self.store = store
        self.leases = leases
        self.rounds = rounds
        self.settings = settings
        self.loaded = loaded
        self._interval = heartbeat_interval

    # -- public ----------------------------------------------------------------------------

    def finalize_active(
        self,
        *,
        deadline: float | None = None,
        should_stop: Callable[[], bool] | None = None,
        only: Collection[str] | None = None,
    ) -> FinalizeReport:
        """One step for every ``running`` or ``escalated`` round, oldest first, until
        ``deadline`` (``time.monotonic`` seconds) or ``should_stop`` (checked before each round:
        the poll cycle's lost lease or cancel). ``only`` limits the rounds (``poll --repo``).
        One round's trouble never stops the others."""
        results: list[FinalizeResult] = []
        for (round_id,) in self.store.conn.execute(_ACTIVE_SQL).fetchall():
            if only is not None and round_id not in only:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                break
            if should_stop is not None and should_stop():
                break
            try:
                result = self.finalize(round_id)
            except Exception:  # one round's surprise (a hostile value) never wedges the others
                self._warn_round(round_id, "internal_error")
                result = FinalizeResult(round_id, "deferred", detail="internal_error")
            if result.status != "skipped":
                results.append(result)
        return FinalizeReport(tuple(results))

    def finalize(self, round_id: str) -> FinalizeResult:
        """One idempotent step for one round; never raises for the round's or a tool's trouble."""
        try:
            row = self._load(round_id)
            why = self._skip(row)
            if why is not None:
                return FinalizeResult(round_id, "skipped", detail=why)
            try:
                lease = self.leases.acquire(round_lease_name(round_id))
            except LeaseHeld:
                return FinalizeResult(round_id, "busy", detail="lease_held")
        except _Defer as defer:
            self._warn_round(round_id, defer.detail)
            return FinalizeResult(round_id, "deferred", detail=defer.detail)
        held = self._hold(lease)
        try:
            return self._step_with_reread(held, round_id)
        except (_LeaseGone, LeaseLost):
            return FinalizeResult(round_id, "lease_lost")
        except _Defer as defer:
            self._warn_round(round_id, defer.detail)
            return FinalizeResult(round_id, "deferred", detail=defer.detail)
        except (gateway.GatewayRefusal, StoreError) as error:
            if isinstance(error, (CasLost, LeaseHeld, ItemCasLost)):
                return FinalizeResult(round_id, "busy", detail="cas_lost")
            self._warn_round(round_id, "finalize_error")
            return FinalizeResult(round_id, "deferred", detail=type(error).__name__)
        finally:
            held.close()

    def resolve_job(
        self,
        job_id: str,
        as_: str,
        *,
        cancel: threading.Event | None = None,
        actor: str = ACTOR,
    ) -> bool:
        """``jobsctl resolve <job> --as <as_>`` for a held job (a round that ends: closure,
        reject; #24 and the human actions). True when the job is resolved, already was, is no
        longer held because it ended, or is gone; False when jobsctl could not say (retry later)
        or the job is no longer held but still alive (released by hand: ``queued``, ``starting``,
        ``running``). ``actor`` is who resolves it (the human for a human action). The caller holds
        the round's lease and has checked it."""
        if as_ not in ("done", "failed", "canceled") or not is_valid_id("job_id", job_id):
            return False
        try:
            res = gateway.jobsctl(
                self.settings.jobsctl_cmd,
                ["resolve", job_id, "--as", as_, "--json", "--actor", actor],
                cwd=self.settings.jobs_dir,
                cancel=cancel,
            )
        except gateway.GatewayRefusal:
            return False
        if res.outcome is not gateway.Outcome.EXITED:
            return False
        if res.returncode == 0 or res.returncode == 10:
            return True
        if res.returncode == 20:
            doc = _json_doc(res.stdout)
            error = doc.get("error") if doc is not None else None
            if not isinstance(error, dict) or error.get("reason") != "not_held":
                return False
            details = error.get("details")
            status = details.get("status") if isinstance(details, dict) else None
            return status in ("done", "failed", "canceled")
        return False

    # -- the step --------------------------------------------------------------------------

    def _step_with_reread(self, held: _Held, round_id: str) -> FinalizeResult:
        """A lost compare-and-set re-reads the round once and decides again; a second loss is
        ``busy`` (interface: Transitions)."""
        for attempt in range(2):
            row = self._load(round_id)  # fresh, under the lease
            why = self._skip(row)
            if why is not None:
                return FinalizeResult(round_id, "skipped", detail=why)
            try:
                return self._step(held, row)
            except (CasLost, ItemCasLost, IllegalRoundTransition):
                if attempt == 1:
                    return FinalizeResult(round_id, "busy", detail="cas_lost")
        return FinalizeResult(round_id, "busy", detail="cas_lost")  # pragma: no cover

    @staticmethod
    def _skip(row: _Row) -> str | None:
        if row.state not in ("running", "escalated"):
            return "not_active"
        if row.state == "escalated" and row.escalation_kind == "pre_run" and row.job_id is None:
            return "pre_run_no_job"  # only resume or reject ends it
        return None

    def _step(self, held: _Held, row: _Row) -> FinalizeResult:
        item = self.rounds.items.get(row.item_id)
        repo = self.loaded.for_repo(item.repo)
        try:
            run_id = row.run_id or self._find_run(held, row)
            if run_id is not None:
                run = self._read_run(held, row, item, run_id)
                if isinstance(run, str):  # "gone"
                    return self._no_run(held, row, item, repo.max_attempts, run_id)
                if run is None:
                    return self._contract_mismatch(held, row, item, run_id)
                return self._follow(held, row, item, repo.max_attempts, run)
            return self._no_run(held, row, item, repo.max_attempts, None)
        except _TooLarge:  # more output than the cap is not environmental: it will recur
            return self._contract_mismatch(held, row, item, row.run_id or "")

    # -- tools -----------------------------------------------------------------------------

    def _call(self, held: _Held, call: Callable[[], gateway.Result]) -> gateway.Result:
        try:
            res = call()
        except gateway.GatewayRefusal as error:
            raise _Defer("gateway_refused") from error
        if held.cancel.is_set() or res.outcome is gateway.Outcome.CANCELLED:
            raise _LeaseGone
        if res.outcome is gateway.Outcome.NOT_FOUND:
            raise _Defer("tool_missing")
        if res.outcome is gateway.Outcome.SPAWN_FAILED:
            raise _Defer("spawn_failed")
        return res

    def _rr(self, held: _Held, args: Sequence[str]) -> gateway.Result:
        return self._call(
            held,
            lambda: gateway.review_run(
                self.settings.review_run_cmd, args, cwd=self.settings.jobs_dir, cancel=held.cancel
            ),
        )

    def _jc(self, held: _Held, args: Sequence[str]) -> gateway.Result:
        return self._call(
            held,
            lambda: gateway.jobsctl(
                self.settings.jobsctl_cmd, args, cwd=self.settings.jobs_dir, cancel=held.cancel
            ),
        )

    # -- reads -----------------------------------------------------------------------------

    def _load(self, round_id: str) -> _Row:
        base = self.rounds.get(round_id)  # validates the id, raises RefNotFound
        found = self.store.conn.execute(_ROW_SQL, (round_id,)).fetchone()
        assert found is not None
        return _Row(
            id=base.id,
            item_id=base.item_id,
            n=base.n,
            state=base.state,
            rev=base.rev,
            attempt=base.attempt,
            escalation_kind=found[0],
            run_id=found[1],
            run_ids=_strings(found[2]),
            job_id=found[3],
            phase=found[4],
            session_launched=bool(found[5]),
            hook_decision_ids=_strings(found[6]),
            escalated_since=found[7],
        )

    def _find_run(self, held: _Held, row: _Row) -> str | None:
        mine, number = f"rw-item={row.item_id}", f"rw-round={row.n}"
        res = self._rr(held, ["list", "--label", mine, "--label", number, "--json"])
        if res.outcome is gateway.Outcome.OUTPUT_TOO_LARGE:
            raise _TooLarge
        doc = _json_doc(res.stdout) if res.ok else None
        try:
            return select_run(doc, mine, number, row.run_ids)
        except RunLookupError as error:
            raise _Defer(error.detail) from error

    def _read_run(
        self, held: _Held, row: _Row, item: ItemRow, run_id: str
    ) -> dict[str, Any] | str | None:
        """The run object (checked to be this round's), ``"gone"`` (review-run no longer has it),
        or None when the answer is a run object that is not this round's or is off contract.
        An unreadable answer or a failing call is :class:`_Defer`."""
        res = self._rr(held, ["show", run_id, "--json"])
        if res.outcome is gateway.Outcome.OUTPUT_TOO_LARGE:
            raise _TooLarge
        doc = _json_doc(res.stdout) if res.outcome is gateway.Outcome.EXITED else None
        if res.returncode == 10:
            error = doc.get("error") if doc is not None else None
            if isinstance(error, dict) and error.get("code") == "not_found":
                return "gone"
            raise _Defer("run_read_failed")
        if not res.ok or doc is None or "error" in doc:
            raise _Defer("run_read_failed")
        if not _in(doc.get("state"), RUN_STATES):
            raise _Defer("run_state_unknown")
        labels = doc.get("labels")
        if (
            doc.get("run_id") != run_id
            or doc.get("pr") != item.pr
            or not isinstance(labels, list)
            or f"rw-item={row.item_id}" not in labels
            or f"rw-round={row.n}" not in labels
        ):
            return None
        return doc

    def _read_job(self, held: _Held, job_id: str) -> dict[str, Any] | None:
        """The job (status checked), or None when it is gone (exit 10)."""
        res = self._jc(held, ["show", job_id, "--no-output", "--json"])
        if res.outcome is gateway.Outcome.OUTPUT_TOO_LARGE:
            raise _TooLarge
        if res.returncode == 10:
            return None
        doc = _json_doc(res.stdout) if res.ok else None
        if doc is None or doc.get("id") != job_id or not _in(doc.get("status"), JOB_STATUSES):
            raise _Defer("job_read_failed")
        return doc

    def _resolve(self, held: _Held, row: _Row, as_: str) -> bool:
        """Resolve the round's held job before the round leaves its state; True when a job was
        resolved now (a ``job_resolved`` record). A failure to resolve is :class:`_Defer`: the
        round stays and the next step retries."""
        if row.job_id is None:
            return False
        self.leases.ensure_held(held.lease)  # a write child: the lease must still be ours
        res = self._jc(held, ["resolve", row.job_id, "--as", as_, "--json", "--actor", ACTOR])
        if res.returncode == 10:
            return False
        if res.ok:
            doc = _json_doc(res.stdout)
            return doc is not None and doc.get("changed") is True
        if res.returncode == 20:
            doc = _json_doc(res.stdout)
            error = doc.get("error") if doc is not None else None
            if isinstance(error, dict) and error.get("reason") == "not_held":
                return False
        raise _Defer("job_resolve_failed")

    # -- following a run -------------------------------------------------------------------

    def _follow(
        self, held: _Held, row: _Row, item: ItemRow, max_attempts: int, run: dict[str, Any]
    ) -> FinalizeResult:
        state = run["state"]
        run_id = str(run["run_id"])
        agent = run.get("agent_id")
        session = row.session_launched or (
            isinstance(agent, str) and _AGENT_RE.fullmatch(agent) is not None
        )
        ids = row.run_ids if run_id in row.run_ids else (*row.run_ids, run_id)
        base: dict[str, str | int | None] = {
            "run_id": run_id,
            "run_ids": json.dumps(list(ids)),
            "session_launched": 1 if session else 0,
        }
        steps: list[tuple[str, str | None]] = []
        if row.run_id is None:
            steps.append(("run_found", run_id))
        if state == "running":
            phase = run.get("phase")
            base["phase"] = phase if _in(phase, PHASES) else None
            return self._on_running(held, row, base, steps)
        base["phase"] = None
        if state == "escalated":
            return self._on_escalated(held, row, run, run_id, base, steps)
        if state == "failed":
            return self._on_failed(held, row, item, max_attempts, run, base, steps)
        return self._on_done(held, row, item, run, base, steps)

    def _changed(self, row: _Row, base: Mapping[str, str | int | None]) -> bool:
        return (
            base["run_id"] != row.run_id
            or base["run_ids"] != json.dumps(list(row.run_ids))
            or base["session_launched"] != (1 if row.session_launched else 0)
            or base.get("phase", row.phase) != row.phase
        )

    def _on_running(
        self,
        held: _Held,
        row: _Row,
        base: dict[str, str | int | None],
        steps: list[tuple[str, str | None]],
    ) -> FinalizeResult:
        run_id = str(base["run_id"])
        if row.state == "escalated":  # answered elsewhere: the round follows its run again
            change = self._commit(held, row, "running", "resumed", base, steps, run_id=run_id)
            return FinalizeResult(row.id, "finalized", "resumed", change=change, run_id=run_id)
        if not self._changed(row, base):
            return FinalizeResult(row.id, "unchanged", run_id=run_id)
        self._note(held, row, base, steps)
        return FinalizeResult(row.id, "noted", run_id=run_id)

    def _on_escalated(
        self,
        held: _Held,
        row: _Row,
        run: Mapping[str, Any],
        run_id: str,
        base: dict[str, str | int | None],
        steps: list[tuple[str, str | None]],
    ) -> FinalizeResult:
        # One episode, one event: nothing fires twice. A run that escalated again after the
        # round's recorded episode (the answer and the new escalation fell between two polls)
        # is a new episode: back through ``running`` and escalated again.
        if row.state == "escalated" and not _later(run.get("escalated_at"), row.escalated_since):
            if not self._changed(row, base):
                return FinalizeResult(row.id, "unchanged", run_id=run_id)
            self._note(held, row, base, steps, state="escalated")
            return FinalizeResult(row.id, "noted", run_id=run_id)
        updates = {**base, "escalation_kind": "session"}
        note = Attention("escalated", "round", row.id, {"kind": "session"})
        steps.append(("escalated", run_id))
        change = self._commit(
            held, row, "escalated", "run_escalated", updates, steps, run_id=run_id, attention=note
        )
        return FinalizeResult(row.id, "finalized", "escalated", change=change, run_id=run_id)

    def _on_failed(
        self,
        held: _Held,
        row: _Row,
        item: ItemRow,
        max_attempts: int,
        run: dict[str, Any],
        base: dict[str, str | int | None],
        steps: list[tuple[str, str | None]],
    ) -> FinalizeResult:
        run_id = str(base["run_id"])
        failure = run.get("failure") if isinstance(run.get("failure"), dict) else {}
        assert isinstance(failure, dict)
        reason = run.get("reason")
        if not _in(reason, RUN_FAILURE_REASONS):
            reason = "lower_contract_mismatch"
            failure = {}
        exit_code = run.get("exit_code")
        retryable = failure.get("retryable") is True
        after = _retry_after(failure.get("retry_after_s"))
        obj = _failure(
            str(reason),
            retryable=retryable,
            retry_after_s=after,
            exit_code=exit_code if type(exit_code) is int else None,
            lower_reason=_lower_reason(failure.get("lower_reason")),
        )
        resolve_as = "canceled" if reason == "canceled" else "failed"
        if retryable and row.attempt < max_attempts:
            if self._resolve(held, row, resolve_as):
                steps.append(("job_resolved", run_id))
            due = None if not after else format_utc(self._now() + timedelta(seconds=after))
            updates = {**base, "queue_reason": "retry_wait", "not_before": due, "last_failure": obj}
            steps.append(("retry", run_id))
            change = self._commit(held, row, "queued", "retry", updates, steps, run_id=run_id)
            return FinalizeResult(row.id, "finalized", "retry", change=change, run_id=run_id)
        if retryable:  # the launches are used up: this failure is final (Run outcomes)
            obj = _failure(
                str(reason), retryable=False, retry_after_s=after,
                exit_code=exit_code if type(exit_code) is int else None,
                lower_reason=_lower_reason(failure.get("lower_reason")),
            )  # fmt: skip
        return self._fail(
            held, row, obj, str(reason), False, base, steps, resolve_as=resolve_as,
        )  # fmt: skip

    def _fail(
        self,
        held: _Held,
        row: _Row,
        failure: str,
        reason: str,
        retryable: bool,
        base: Mapping[str, str | int | None],
        steps: list[tuple[str, str | None]],
        *,
        resolve_as: str | None = "failed",
    ) -> FinalizeResult:
        run_id = base.get("run_id")
        run_id = run_id if isinstance(run_id, str) else None
        if resolve_as is not None and self._resolve(held, row, resolve_as):
            steps.append(("job_resolved", run_id))
        steps.append(("failed", run_id))
        note = Attention(
            "failed", "round", row.id, {"failure_reason": reason, "retryable": retryable}
        )
        cause = "run_failed" if row.state == "running" else "run_ended"
        change = self._commit(
            held, row, "failed", cause, {**base, "failure": failure}, steps, run_id=run_id,
            attention=note,
        )  # fmt: skip
        return FinalizeResult(
            row.id, "finalized", "failed", detail=reason, change=change, run_id=run_id
        )

    def _contract_mismatch(
        self, held: _Held, row: _Row, item: ItemRow, run_id: str
    ) -> FinalizeResult:
        """``review-run show`` printed a run that is not this round's (another pr or labels, a
        different id): the round fails, nothing is read from it."""
        base: dict[str, str | int | None] = {"phase": None}
        return self._fail(
            held, row, _failure("lower_contract_mismatch"), "lower_contract_mismatch", False,
            base, [], resolve_as="failed",
        )  # fmt: skip

    # -- done: the draft -------------------------------------------------------------------

    def _on_done(
        self,
        held: _Held,
        row: _Row,
        item: ItemRow,
        run: dict[str, Any],
        base: dict[str, str | int | None],
        steps: list[tuple[str, str | None]],
    ) -> FinalizeResult:
        run_id = str(base["run_id"])
        try:
            data, doc, meta = self._read_draft(held, run, item)
        except DraftInvalid:
            return self._fail(
                held, row, _failure("draft_invalid", exit_code=None), "draft_invalid", False,
                base, steps, resolve_as="failed",
            )  # fmt: skip
        if self._resolve(held, row, "done"):
            steps.append(("job_resolved", run_id))
        anchor = doc["anchor"]
        updates: dict[str, str | int | None] = {
            **base,
            "draft_id": str(doc["draft_id"]),
            "revision": 1,
            "head_sha": str(anchor["head_sha"]),
            "meta": json.dumps(meta, ensure_ascii=True, sort_keys=True),
        }
        base_ref = anchor.get("base_ref")
        if _usable_base_ref(base_ref):  # unknown stays as the round has it: never invented
            updates["base_ref"] = base_ref
        steps.append(("drafted", run_id))
        change = self._commit(
            held, row, "drafted", "draft_stored", updates, steps, run_id=run_id, draft=(data, meta)
        )
        return FinalizeResult(row.id, "finalized", "drafted", change=change, run_id=run_id)

    def _read_draft(
        self, held: _Held, run: dict[str, Any], item: ItemRow
    ) -> tuple[bytes, dict[str, Any], dict[str, Any]]:
        run_id = str(run["run_id"])
        res = self._rr(held, ["show", run_id, "--draft"])
        if res.outcome is gateway.Outcome.OUTPUT_TOO_LARGE:
            raise DraftInvalid("draft_too_large")
        if res.returncode == 10:
            raise DraftInvalid("draft_missing")
        if not res.ok:
            raise _Defer("draft_read_failed")
        try:
            data = res.stdout.encode("utf-8")
        except UnicodeEncodeError as error:
            raise DraftInvalid("draft_unparseable") from error
        doc, meta = check_draft(data, run, item.pr)
        self._check_with_pr_comment(held, data, str(doc["draft_id"]))
        return data, doc, meta

    def _check_with_pr_comment(self, held: _Held, data: bytes, draft_id: str) -> None:
        res = self._call(
            held,
            lambda: gateway.pr_comment(
                self.settings.pr_comment_cmd,
                ["draft", "check", "-", "--json"],
                stdin=data,
                cwd=self.settings.jobs_dir,
                cancel=held.cancel,
            ),
        )
        verdict = _json_doc(res.stdout) if res.returncode in (0, 2) else None
        if res.returncode == 2 and verdict is not None and verdict.get("valid") is False:
            raise DraftInvalid("draft_check_failed")
        if (
            res.returncode == 0
            and verdict is not None
            and verdict.get("valid") is True
            and verdict.get("draft_id") == draft_id
        ):
            return
        raise _Defer("draft_check_unavailable")  # never store what was not checked

    # -- no run ----------------------------------------------------------------------------

    def _no_run(
        self, held: _Held, row: _Row, item: ItemRow, max_attempts: int, gone: str | None
    ) -> FinalizeResult:
        """Run outcomes with no run: the job decides (only a jobsctl launch has anything to
        observe; an inline launch is committed with its run)."""
        if row.job_id is None:
            if gone is None:
                raise _Defer("no_run_no_job")  # nothing to observe: never guess
            verdict = Verdict("retry", "no_run", None)
        else:
            job = self._read_job(held, row.job_id)
            if job is None:
                verdict = Verdict("retry", "no_run", None)
            else:
                status = job["status"]
                if status == "held":
                    if job.get("hold_reason") == "exit_13":
                        verdict = Verdict("escalate", None, 13)
                    else:
                        return FinalizeResult(row.id, "unchanged", detail="job_held")
                elif status in _JOB_ENDED:
                    code = _exit_code(job)
                    verdict = (
                        Verdict("failed", "pre_run_vetoed", 11)
                        if code == 11
                        else Verdict("retry", "no_run", code)
                    )
                else:
                    return FinalizeResult(row.id, "unchanged", detail="job_live")
        steps: list[tuple[str, str | None]] = [("run_missing", gone)]
        if verdict.kind == "escalate":
            if row.state == "escalated":
                return FinalizeResult(row.id, "unchanged", detail="already_escalated")
            note = Attention("escalated", "round", row.id, {"kind": "pre_run"})
            steps.append(("escalated", None))
            change = self._commit(
                held, row, "escalated", "pre_run_escalated",
                {"escalation_kind": "pre_run", "phase": None}, steps, attention=note,
            )  # fmt: skip
            return FinalizeResult(row.id, "finalized", "escalated", change=change)
        if verdict.kind == "retry" and row.state == "running" and row.attempt < max_attempts:
            steps.append(("retry", None))
            updates: dict[str, str | int | None] = {
                "queue_reason": "retry_wait",
                "not_before": None,
                "last_failure": _failure("no_run", retryable=True, exit_code=verdict.exit_code),
                "phase": None,
            }
            change = self._commit(held, row, "queued", "retry", updates, steps)
            return FinalizeResult(row.id, "finalized", "retry", change=change)
        reason = str(verdict.reason)
        failure = _failure(reason, exit_code=verdict.exit_code)
        return self._fail(
            held, row, failure, reason, False, {"phase": None}, steps, resolve_as=None
        )

    # -- committing ------------------------------------------------------------------------

    def _now(self) -> datetime:
        return datetime.strptime(self.store.now(), _TS_FORMAT).replace(tzinfo=UTC)

    def _commit(
        self,
        held: _Held,
        row: _Row,
        to: str,
        cause: str,
        updates: Mapping[str, str | int | None],
        steps: Sequence[tuple[str, str | None]],
        *,
        run_id: str | None = None,
        attention: Attention | None = None,
        draft: tuple[bytes, dict[str, Any]] | None = None,
    ) -> RoundChange:
        """One transaction: the transition (from ``escalated``, first back to ``running``), the
        revision, the outbox rows and the ``finalize`` records. A failure anywhere rolls all of
        it back, and a lost lease or compare-and-set writes nothing."""
        event_ids: list[str] = []
        with self.store.transaction():
            expect_state, expect_rev = row.state, row.rev
            if row.state == "escalated" and to in ("drafted", "queued", "escalated"):
                hop = self.rounds.transition(
                    row.id, "running", "resumed", expect_state="escalated",
                    expect_rev=expect_rev, updates={}, lease=held.lease,
                )  # fmt: skip
                expect_state, expect_rev = "running", hop.rev
            if draft is not None:
                self.store.add_revision(row.id, "draft", draft[0])
            change = self.rounds.transition(
                row.id, to, cause, expect_state=expect_state, expect_rev=expect_rev,
                updates=dict(updates), lease=held.lease,
            )  # fmt: skip
            for step, rid in steps:
                data: dict[str, Any] = {"round": row.id, "step": step, "attempt": row.attempt}
                if rid is not None:
                    data["run_id"] = rid
                self.store.append_event(row.item_id, "finalize", data, round_id=row.id)
            if draft is not None:
                item = self.rounds.items.get(row.item_id)
                fresh = self.rounds.get(row.id)
                meta = draft[1]
                event_ids.append(
                    hooks.enqueue_post_draft(
                        self.store,
                        item,
                        fresh,
                        draft_id=str(updates["draft_id"]),
                        verdict=meta["verdict"],
                        severity_counts=meta["severity_counts"],
                        coverage_status=meta["coverage"]["status"],
                    )  # fmt: skip
                )
            if attention is not None:
                event_ids.append(hooks.enqueue_attention(self.store, attention))
        return change

    def _note(
        self,
        held: _Held,
        row: _Row,
        updates: Mapping[str, str | int | None],
        steps: Sequence[tuple[str, str | None]],
        *,
        state: str | None = None,
    ) -> None:
        """Record facts of the run on a round that stays in its state (no ``round_state``)."""
        with self.store.transaction():
            self.leases.commit_round(
                row.id,
                expected_rev=row.rev,
                expected_state=state or row.state,
                updates=dict(updates),
                lease=held.lease,
            )
            for step, rid in steps:
                data: dict[str, Any] = {"round": row.id, "step": step, "attempt": row.attempt}
                if rid is not None:
                    data["run_id"] = rid
                self.store.append_event(row.item_id, "finalize", data, round_id=row.id)

    # -- lease and log ---------------------------------------------------------------------

    def _hold(self, lease: Lease) -> _Held:
        root = self.store.root
        leases = self.leases
        ttl = leases.ttl

        def open_leases() -> Leases:
            return Leases(Store.open(root), clock=leases.clock, platform=leases.platform, ttl=ttl)

        cancel = threading.Event()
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

    def _warn_round(self, round_id: str, code: str) -> None:
        """A ``finalize_deferred`` warning (best effort): the step decided nothing."""
        try:
            base = self.rounds.get(round_id)
            item = self.rounds.items.get(base.item_id)
            if self._repeats(round_id, code):
                return  # the same deferral again: one warning until something else happens
            self.store.append_event(
                item.id,
                "warning",
                {"code": "finalize_deferred", "key": code, "round": round_id, "pr": item.pr},
                round_id=round_id,
                level="warn",
            )
        except StoreError:
            pass

    def _repeats(self, round_id: str, code: str) -> bool:
        """Is the round's newest log event already this deferral (same key)?"""
        last = self.store.conn.execute(
            "SELECT kind, data FROM events WHERE round_id = ? AND hook IS NULL"
            " ORDER BY id DESC LIMIT 1",
            (round_id,),
        ).fetchone()
        if last is None or last[0] != "warning":
            return False
        try:
            data = json.loads(last[1])
        except ValueError:
            return False
        return (
            isinstance(data, dict)
            and data.get("code") == "finalize_deferred"
            and data.get("key") == code
        )


def _exit_code(job: Mapping[str, Any]) -> int | None:
    rec = job.get("exit")
    if isinstance(rec, dict) and rec.get("kind") == "exited" and type(rec.get("code")) is int:
        return int(rec["code"])
    return None
