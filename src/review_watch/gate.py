"""Gate calls, the declared input, gate records and the poll cycle's gate step (issue #33).

Interface: Automatic actions (steps 1 to 3) and Fact binding. For every ``drafted`` round of a repo
with an automatic action enabled that has no final gate record for a policy, the step:

1. binds facts (``bind.bind_facts``: four fresh forgectl reads at the draft's anchor head) and runs
   the hard rules; a failing rule stores ``auto_blocked_by`` and the bound tier and stops: **no gate
   call** for a blocked round;
2. calls the post gate once (``gatectl check``, declared fields only on stdin);
3. when the post gate allowed (``enforced`` or ``shadow``, with a decision id), binds again and, if
   the approve hard rules pass, calls the approve gate.

Nothing here posts or approves: the automatic post that follows a gate call is
``autopost.AutoStep`` (issue #34), which hooks in through :meth:`GateStep._after_gate`.
:func:`acts` reads a record: only ``enforced``, ``allow``, with a ``decision_id`` and no warning
and no error acts. It is necessary but not sufficient: ``autopost`` re-runs the hard rules at post
time on a fresh binding, requires an empty ``auto_blocked_by``, the same head and an unedited
draft.

Safety, in the order a crash can bite:

* A record is written *before* each call, with ``attempts`` already counted and ``error:
  gate_error``; the call's answer replaces it. A crash between the call and the answer leaves that
  record, so the next cycle sees an error with attempts spent: at most three calls in all per round
  and policy, never an unbounded loop. A final record (any answer) is never overwritten and the
  gate is never called again, so a crash between the record and the ``posting`` compare-and-set
  leaves the draft for the human with exactly one gate call.
* Every write is a compare-and-set on the round's state and ``rev`` under the round's lease (a
  fenced lease: a holder that lost it writes nothing). After a call, a lost compare-and-set is
  retried only while the round is still ``drafted`` at the same head, unedited and not
  re-anchored; otherwise the answer is dropped.
* Gate output is hostile text: stdout is parsed as strict JSON, checked field by field (shape,
  enums, coherence between state, shadow, enforced, decision and the exit code), and never stored
  verbatim; stderr is ignored. Anything unexpected is ``gate_error``.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from . import discover, gateway
from .bind import Bound, RoundFacts, bind_facts
from .config import LoadedConfig, RepoSettings, Settings, parse_duration
from .discover import CycleHealth, Identity
from .errors import CliError
from .hardrules import (
    Action,
    HardRuleConfig,
    HardRuleResult,
    canonical_codes,
    check_hard_rules,
)
from .leases import CasLost, Heartbeat, Lease, LeaseHeld, LeaseLost, Leases, round_lease_name
from .sanitize import LowerContractMismatch
from .store import Store, StoreError

ACTOR: Final = "auto:review-watch"
MAX_CALLS: Final = 3  # a gate_error allows three calls in all per round and policy
HEARTBEAT_SECONDS: Final = 10.0
EVENTS: Final = ("comment", "request_changes", "approve")
_RISKS: Final = ("low", "medium", "high")
_STATES: Final = ("enforced", "shadow", "off")
_WARNINGS: Final = frozenset(
    {"definition_changed", "repo_mismatch", "repo_invalid", "config_problem", "output_truncated"}
)
_DECISION_EXIT: Final = {"allow": 0, "deny": 11, "escalate": 13}
# gatectl's own decision id grammar (stricter than the one review-watch accepts from hooks)
_DECISION_ID: Final = re.compile(r"gd-[a-z2-7]{12}")
_ASSOC: Final = re.compile(r"[A-Za-z0-9_]{1,64}")
_SEVERITY: Final = ("blocker", "major", "minor", "nit", "info", "unspecified")
_STATS_PAIR_CAP: Final = 20
_STATS_BUDGET_SECONDS: Final = 30.0
# schemas/defs.json: repo_id, pr, sha, base_ref (maxLength 255)
_REPO_ID: Final = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)+"
)
_PR_ID: Final = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}"
)
_HEAD_SHA: Final = re.compile(r"[0-9a-f]{40}")
_BASE_REF_MAX: Final = 255
# gatectl's check result (its pinned cli/check.json)
_CHECK_KEYS: Final = frozenset(
    {"schema_version", "decision_id", "policy", "scope", "state", "shadow", "enforced",
     "decision", "reason", "fingerprint", "input_sha256", "checks", "warnings", "error"}
)  # fmt: skip
_CHECK_REQUIRED: Final = _CHECK_KEYS - {"decision_id", "input_sha256"}
_CHECK_REASONS: Final = frozenset(
    {"all_passed", "check_denied", "check_escalated", "input_invalid", "timeout",
     "budget_exhausted", "busy", "tool_missing", "agent_unreported", "artifact_invalid",
     "low_confidence", "sandbox_unavailable", "check_error", "not_applicable"}
)  # fmt: skip
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_FINGERPRINT: Final = re.compile(r"sha256:[0-9a-f]{64}")
# The memory of a blocked binding, kept in ``gate_records`` next to the gate records: the anchor
# head, the wall-clock time of the binding and the round's last ``round_state`` event id (any
# transition, such as stale and back, voids it).
BACKOFF_KEY: Final = "bind_backoff"
# The tier the post gate was called with (an int), written in the same compare-and-set as the post
# record and never by the approve call or a block: the automatic post compares the facts it binds
# later against this, not against the stored round ``tier`` (which the approve gate may raise).
GATE_TIER_KEY: Final = "post_gate_tier"
_UNPINNED_TIER_CODES: Final = frozenset({"head_moved_since_draft", "facts_unbound"})

_DRAFTED: Final = (
    "SELECT r.id FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.state = 'drafted'"
    " ORDER BY r.drafted_at, r.id"
)
_LOAD: Final = (
    "SELECT r.id, r.item_id, r.n, r.rev, r.state, r.head_sha, r.base_ref, r.tier, r.tier_reasons,"
    " r.meta, r.gate_records, r.edited, r.reanchored, i.pr, i.pr_id, i.repo"
    " FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
)
_STATE_MARK: Final = (
    "SELECT COALESCE(MAX(id), 0) FROM events WHERE round_id = ? AND kind = 'round_state'"
)
_REVISION_ONE: Final = "SELECT blob FROM revisions WHERE round_id = ? AND n = 1"
_CREATION: Final = (
    "SELECT id FROM events WHERE round_id = ? AND kind = 'round_state' ORDER BY id LIMIT 1"
)
_RENAME_AFTER: Final = (
    "SELECT data FROM events WHERE item_id = ? AND kind = 'item_renamed' AND id > ?"
    " ORDER BY id LIMIT 1"
)


class GateInputInvalid(ValueError):
    """A declared field is missing or unusable: the round is ``facts_unbound``, nothing is sent."""


# --- records ----------------------------------------------------------------------------------


def acts(record: Mapping[str, Any] | None, policy: str) -> bool:
    """The gate answer that lets an automatic action go on: ``enforced``, ``allow``, a
    ``decision_id`` and no warning and no error (Gate results), given by the policy now
    configured. Necessary but not sufficient: the post step (``autopost``) also re-runs the hard
    rules at post time, requires an empty ``auto_blocked_by``, the same head and an unedited
    draft."""
    return (
        isinstance(record, Mapping)
        and record.get("policy") == policy
        and record.get("enforced") is True
        and record.get("state") == "enforced"
        and record.get("decision") == "allow"
        and isinstance(record.get("decision_id"), str)
        and not record.get("warnings")
        and record.get("error") is None
    )


def _current(record: object, policy: str) -> Mapping[str, Any] | None:
    """The stored record when it is the answer of the policy configured now; a record of another
    policy (a rename, a changed ``auto_post.policy``) counts as absent."""
    if isinstance(record, Mapping) and record.get("policy") == policy:
        return record
    return None


def _final(record: Mapping[str, Any] | None, policy: str) -> bool:
    """A record that carries an answer: the gate is never called again for it."""
    current = _current(record, policy)
    return current is not None and current.get("error") is None


def _attempts(record: Mapping[str, Any]) -> int | None:
    """The stored call count; None for anything but a non-negative int (corrupt data)."""
    value = record.get("attempts", 0)
    return value if _is_int(value) and value >= 0 else None


def _exhausted(record: Mapping[str, Any] | None, policy: str) -> bool:
    """An error record that spent its calls. A corrupt count counts as spent (fail closed)."""
    current = _current(record, policy)
    if current is None or current.get("error") is None:
        return False
    attempts = _attempts(current)
    return attempts is None or attempts >= MAX_CALLS


def _error_record(policy: str, attempts: int, at: str) -> dict[str, Any]:
    return {
        "policy": policy, "decision_id": None, "decision": None, "enforced": False,
        "state": None, "warnings": [], "error": "gate_error", "attempts": attempts,
        "outcome": None, "checked_at": at,
    }  # fmt: skip


@dataclass(frozen=True)
class Reply:
    """What one ``gatectl check`` call came to: ``record`` is the answer's fields (without
    ``attempts`` and ``checked_at``) or None for a ``gate_error``; ``exit_code`` None when the
    process did not exit normally."""

    record: dict[str, Any] | None
    exit_code: int | None
    duration_ms: int = 0


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_check(result: gateway.Result, policy: str, repo: str) -> Reply:
    """Classify one ``gatectl check`` result. Strict: a document that does not fit the pinned
    contract, or whose parts contradict each other or the exit code, is a ``gate_error``."""
    if result.outcome is not gateway.Outcome.EXITED or result.returncode is None:
        return Reply(None, None)
    code = result.returncode
    if code not in (0, 11, 13):
        return Reply(None, code)
    try:
        doc = discover.load_json(result.stdout, "stdout")
        return Reply(_check_doc(doc, policy, repo, code), code)
    except (LowerContractMismatch, ValueError, TypeError, RecursionError):
        return Reply(None, code)


def _check_doc(doc: object, policy: str, repo: str, code: int) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ValueError("not an object")
    if not _CHECK_REQUIRED <= set(doc) or not set(doc) <= _CHECK_KEYS:
        raise ValueError("keys")
    if not (_is_int(doc["schema_version"]) and doc["schema_version"] == 1):
        raise ValueError("schema_version")
    if doc["policy"] != policy:
        raise ValueError("policy")
    if doc["scope"] != repo:  # the call names the repo, so gatectl answers for exactly it
        raise ValueError("scope")
    fingerprint = doc["fingerprint"]
    if not (isinstance(fingerprint, str) and _FINGERPRINT.fullmatch(fingerprint)):
        raise ValueError("fingerprint")
    if not isinstance(doc["checks"], list):
        raise ValueError("checks")
    state, reason = doc["state"], doc["reason"]
    shadow, enforced, decision = doc["shadow"], doc["enforced"], doc["decision"]
    if state not in _STATES or type(shadow) is not bool or type(enforced) is not bool:
        raise ValueError("state")
    if decision is not None and decision not in _DECISION_EXIT:
        raise ValueError("decision")
    if reason is not None and reason not in _CHECK_REASONS:
        raise ValueError("reason")
    if (decision is None) != (reason is None):
        raise ValueError("reason is null only when the decision is")
    if doc["error"] is not None:
        raise ValueError("a shadow failure: no decision was recorded")
    warnings = doc["warnings"]
    if (
        not isinstance(warnings, list)
        or len(warnings) > 8
        or not all(isinstance(w, str) and w in _WARNINGS for w in warnings)
        or len(set(warnings)) != len(warnings)
    ):
        raise ValueError("warnings")
    # decision_id and input_sha256 are present together (a recorded decision) or not at all
    if ("decision_id" in doc) != ("input_sha256" in doc):
        raise ValueError("decision_id and input_sha256 go together")
    ident = doc.get("decision_id")
    if ident is not None and not (isinstance(ident, str) and _DECISION_ID.fullmatch(ident)):
        raise ValueError("decision_id")
    digest = doc.get("input_sha256")
    if "input_sha256" in doc and not (isinstance(digest, str) and _SHA256.fullmatch(digest)):
        raise ValueError("input_sha256")
    if "decision_id" in doc and ident is None:
        raise ValueError("decision_id")
    stored_state: str = state
    if reason == "not_applicable":
        # not applicable: the policy does not apply; allow, never enforced, never an id; the
        # state is the scope's own (shadow or enforced), never off
        if (state == "off" or shadow or enforced or decision != "allow" or ident is not None
                or code != 0 or doc["checks"]):  # fmt: skip
            raise ValueError("not_applicable")
        stored_state = "not_applicable"
    elif state == "off":
        if (shadow or enforced or decision is not None or ident is not None or code != 0
                or doc["checks"]):  # fmt: skip
            raise ValueError("off")
    else:
        if decision is None or shadow != (state == "shadow") or enforced != (state == "enforced"):
            raise ValueError("coherence")
        if decision == "allow" and reason != "all_passed":
            raise ValueError("an allow is all_passed")
        if enforced:
            if _DECISION_EXIT[decision] != code:
                raise ValueError("exit code")
        elif code != 0:
            raise ValueError("a shadow answer exits 0")
    return {
        "policy": policy, "decision_id": ident, "decision": decision, "enforced": enforced,
        "state": stored_state, "warnings": sorted(warnings), "error": None, "outcome": None,
    }  # fmt: skip


# --- the declared input ------------------------------------------------------------------------


def _token(
    value: object, what: str, grammar: re.Pattern[str] | None = None, limit: int = 255
) -> str:
    """A string field that fits the schema: non-empty, at most ``limit`` characters and, when the
    schema gives one, its grammar."""
    if not isinstance(value, str) or not value or len(value) > limit:
        raise GateInputInvalid(what)
    if grammar is not None and grammar.fullmatch(value) is None:
        raise GateInputInvalid(what)
    return value


def build_input(
    *,
    action: str,
    repo: str,
    pr: str,
    round_n: int,
    head_sha: str,
    base_ref: str,
    tier: int,
    tier_reasons: Sequence[str],
    event: str | None,
    edited: bool,
    meta: Mapping[str, object] | None,
    tier_facts: Any,
) -> dict[str, Any]:
    """The declared fields (``schemas/gate-input.json``) and nothing else: identifiers, enums,
    counts and one short token. ``GateInputInvalid`` for anything missing or unusable."""
    if action not in ("review", "approve"):
        raise GateInputInvalid("action")
    if event not in EVENTS:
        raise GateInputInvalid("event")
    if not isinstance(meta, Mapping):
        raise GateInputInvalid("meta")
    counts = meta.get("severity_counts")
    if not isinstance(counts, Mapping) or set(counts) != set(_SEVERITY):
        raise GateInputInvalid("severity_counts")
    if not all(_is_int(counts[k]) and counts[k] >= 0 for k in _SEVERITY):
        raise GateInputInvalid("severity_counts")
    coverage = meta.get("coverage")
    cov = coverage.get("status") if isinstance(coverage, Mapping) else None
    if cov not in ("full", "partial"):
        raise GateInputInvalid("coverage_status")
    verdict = meta.get("verdict")
    if verdict not in ("approve", "comment", "request_changes"):
        raise GateInputInvalid("verdict")
    assoc = tier_facts.author_association
    if assoc is not None and not (isinstance(assoc, str) and _ASSOC.fullmatch(assoc)):
        raise GateInputInvalid("author_association")  # also the MISSING sentinel
    for name in ("additions", "deletions", "changed_files"):
        value = getattr(tier_facts, name)
        if value is not None and not (_is_int(value) and value >= 0):
            raise GateInputInvalid(name)
    if tier_facts.ci_state not in ("passing", "failing", "pending", "none"):
        raise GateInputInvalid("ci_state")
    if not (_is_int(tier) and 0 <= tier <= 3):
        raise GateInputInvalid("risk_tier")
    return {
        "repo": _token(repo, "repo", _REPO_ID),
        "object_type": "pr",
        "object_id": _token(pr, "object_id", _PR_ID),
        "action": action,
        "head_sha": _token(head_sha, "head_sha", _HEAD_SHA),
        "base_ref": _token(base_ref, "base_ref", limit=_BASE_REF_MAX),
        "risk_tier": tier,
        "tier_reasons": list(tier_reasons),
        "event": event,
        "verdict": verdict,
        "severity_counts": {k: counts[k] for k in _SEVERITY},
        "coverage_status": cov,
        "additions": tier_facts.additions,
        "deletions": tier_facts.deletions,
        "changed_files": tier_facts.changed_files,
        "author_association": assoc,
        "ci_state": tier_facts.ci_state,
        "round": round_n,
        "edited": edited,
    }


def timeout_seconds(settings: Settings) -> int:
    """``gate.timeout`` in whole seconds, rounded up (gatectl's ``--timeout`` takes a number)."""
    return max(1, math.ceil(parse_duration(settings.gate.timeout)))


def check_args(policy: str, repo: str, seconds: int) -> list[str]:
    return [
        "check", policy, "--repo", repo, "--input", "-", "--timeout", str(seconds),
        "--actor", ACTOR, "--json",
    ]  # fmt: skip


# --- a held round ------------------------------------------------------------------------------


class _Abandon(Exception):
    """The round moved under us; nothing more is written for it this cycle."""


@dataclass
class _Held:
    lease: Lease
    beat: Heartbeat
    leases: Leases
    cancel: threading.Event

    def close(self) -> None:
        self.beat.stop()
        self.leases.release(self.lease)


@dataclass
class _Row:
    id: str
    item_id: str
    n: int
    rev: int
    state: str
    head_sha: str | None
    base_ref: str | None
    tier: int | None
    tier_reasons: tuple[str, ...]
    meta: Mapping[str, object] | None
    records: dict[str, Any]
    edited: bool
    reanchored: bool
    pr: str
    pr_id: str
    repo: str


@dataclass
class GateReport:
    called: int = 0
    blocked: int = 0
    errors: int = 0
    skipped: int = 0
    deferred: dict[str, int] = field(default_factory=dict)
    # Rounds whose post gate was called (and answered or failed) in this cycle, in order: the
    # only rounds the automatic post considers (a crash after the answer is never retried).
    gated: list[str] = field(default_factory=list)
    # What the automatic step did per round this cycle: ``{outcome: count}`` (autopost).
    auto: dict[str, int] = field(default_factory=dict)

    def defer(self, why: str) -> None:
        self.deferred[why] = self.deferred.get(why, 0) + 1


@dataclass
class GateStep:
    """Everything the step needs; build one per cycle."""

    store: Store
    leases: Leases
    loaded: LoadedConfig
    health: CycleHealth
    cancel: threading.Event
    guard: Callable[[], None]
    on_error: Callable[[str | None, str | None, str, str], None]
    interval: float | None = None
    clock: Callable[[], float] = time.monotonic
    # Seconds a blocked round is left unbound after a binding that blocked it (0: no backoff),
    # on the wall clock ``epoch`` because the memory is stored and outlives the process.
    backoff: float = 0.0
    epoch: Callable[[], float] = time.time
    # ``whoami`` answers by host, read once per step (a step is one cycle) and never stored after
    # a failure. Only this step's bindings use it; the post-time binding reads afresh.
    identities: dict[str, Identity] = field(default_factory=dict, init=False, repr=False)

    # -- the cycle's entry --------------------------------------------------------------------

    def run(self, *, only: set[str] | None = None) -> GateReport:
        report = GateReport()
        for (round_id,) in self.store.conn.execute(_DRAFTED).fetchall():
            if only is not None and round_id not in only:
                continue
            if self.cancel.is_set():
                self.guard()
                break
            if self.health.expired():
                report.defer("deadline")
                break
            self.guard()
            try:
                self._one(round_id, report)
                self._after_gate(round_id, report)
            except CliError as error:  # forgectl or gatectl vanished: the rest would fail alike
                self.on_error(None, None, error.code, error.message)
                report.defer("tool_error")
                break
            except (_Abandon, CasLost, LeaseHeld):
                report.defer("busy")
            except LeaseLost:
                raise
            except StoreError:
                report.defer("store_error")
                self.on_error(None, None, "store_error", "the store failed on a gate step")
        return report

    def _after_gate(self, round_id: str, report: GateReport) -> None:
        """Called right after a round's gate step, with its lease released. Nothing here: the
        automatic post (``autopost.AutoStep``) overrides it."""

    # -- one round ----------------------------------------------------------------------------

    def _load(self, round_id: str) -> _Row | None:
        found = self.store.conn.execute(_LOAD, (round_id,)).fetchone()
        if found is None or found[4] != "drafted":
            return None
        meta = _json_obj(found[9])
        records = _json_obj(found[10]) or {}
        reasons = _json_obj_or_list(found[8])
        return _Row(
            id=found[0], item_id=found[1], n=found[2], rev=found[3], state=found[4],
            head_sha=found[5], base_ref=found[6], tier=found[7],
            tier_reasons=tuple(x for x in reasons if isinstance(x, str)), meta=meta,
            records=dict(records), edited=bool(found[11]), reanchored=bool(found[12]),
            pr=found[13], pr_id=found[14], repo=found[15],
        )  # fmt: skip

    def _one(self, round_id: str, report: GateReport) -> None:
        row = self._load(round_id)
        if row is None:
            return
        repo = self.loaded.for_repo(row.repo)
        post_policy = repo.auto_post.policy if repo.auto_post.enabled else None
        approve_policy = repo.auto_approve.policy if repo.auto_approve.enabled else None
        if post_policy is None or row.reanchored or row.edited:
            # Disabled: nothing to do. An edited or re-anchored round is never gated and never
            # acts; the two flags are never cleared, so the code is known without a read.
            if post_policy is not None:
                code = "edited" if row.edited else "reanchored"
                self._store_blocked_quick(row, [code], report)
            return
        post_rec = row.records.get("post_gate")
        need_post = not _final(post_rec, post_policy) and not _exhausted(post_rec, post_policy)
        need_approve = _approve_due(row.records, post_policy, approve_policy)
        if not (need_post or need_approve):
            report.skipped += 1
            return
        if self._backed_off(row):
            report.defer("bind_backoff")
            return
        host = row.pr.partition("/")[0]
        if self.health.skipped(host):
            report.defer("host_paused")
            return
        try:
            lease = self.leases.acquire(round_lease_name(round_id))
        except LeaseHeld:
            report.defer("lease_held")
            return
        held = self._hold(lease)
        try:
            row = self._load(round_id)
            if row is None:
                return
            if self._backed_off(row):  # another poller bound it while we waited for the lease
                report.defer("bind_backoff")
                return
            self._locked(held, row, repo, post_policy, approve_policy, report)
        finally:
            held.close()

    def _mark(self, round_id: str) -> int:
        found = self.store.conn.execute(_STATE_MARK, (round_id,)).fetchone()
        return int(found[0]) if found is not None else 0

    def _backed_off(self, row: _Row) -> bool:
        """True only for a well-formed memory of a binding made at this anchor head, after the
        round's last transition, less than ``backoff`` seconds ago. Anything else (no memory, a
        damaged one, a clock that went backwards) means the round is due."""
        if self.backoff <= 0:
            return False
        rec = row.records.get(BACKOFF_KEY)
        if not isinstance(rec, dict) or row.head_sha is None:
            return False
        at, mark = rec.get("at"), rec.get("mark")
        if (
            rec.get("head_sha") != row.head_sha
            or isinstance(at, bool)
            or not isinstance(at, int | float)
            or isinstance(mark, bool)
            or mark != self._mark(row.id)
        ):
            return False
        try:
            age = self.epoch() - at
        except OverflowError:  # an integer beyond float range: damaged, so due
            return False
        return math.isfinite(age) and 0 <= age < self.backoff

    def _hold(self, lease: Lease) -> _Held:
        root = self.store.root
        leases = self.leases
        ttl = leases.ttl

        def open_leases() -> Leases:
            return Leases(Store.open(root), clock=leases.clock, platform=leases.platform, ttl=ttl)

        cancel = threading.Event()
        beat = Heartbeat(
            open_leases, lease, interval=self.interval or min(HEARTBEAT_SECONDS, ttl / 2),
            on_lost=lambda _error: cancel.set(), clock=leases.clock, close_when_done=True,
        )  # fmt: skip
        beat.start()
        return _Held(lease, beat, leases, cancel)

    def _round_facts(self, row: _Row) -> RoundFacts:
        meta = row.meta
        risk = meta.get("risk") if isinstance(meta, Mapping) else None
        return RoundFacts(
            pr=row.pr, pr_id=row.pr_id, repo=row.repo, round_repo=self._round_repo(row),
            anchor_head_sha=row.head_sha, anchor_base_ref=row.base_ref, event=self._event(row),
            edited=row.edited, reanchored=row.reanchored, meta=meta,
            model_risk=risk if isinstance(risk, str) and risk in _RISKS else None,
        )  # fmt: skip

    def _event(self, row: _Row) -> str | None:
        return read_event(self.store, row.id)

    def _round_repo(self, row: _Row) -> str | None:
        return read_round_repo(self.store, row.id, row.item_id, row.repo)

    def _hard(
        self, held: _Held, row: _Row, repo: RepoSettings, action: Action
    ) -> tuple[Bound, HardRuleResult]:
        s = self.loaded.settings
        cfg = HardRuleConfig.from_settings(
            repo, s.tiers.trusted_authors, s.auto_approve.trusted_author_ids, authors=s.authors
        )
        bound = bind_facts(
            s.forgectl_cmd,
            self._round_facts(row),
            health=self.health,
            cancel=held.cancel,
            identities=self.identities,
        )
        if held.cancel.is_set():
            raise _Abandon("cancelled")
        self.guard()
        return bound, check_hard_rules(bound.facts, cfg, action)

    def _locked(
        self,
        held: _Held,
        row: _Row,
        repo: RepoSettings,
        post_policy: str,
        approve_policy: str | None,
        report: GateReport,
    ) -> None:
        post_rec = row.records.get("post_gate")
        need_post = not _final(post_rec, post_policy) and not _exhausted(post_rec, post_policy)
        # The mark and the time are taken before the reads: a transition during the binding is
        # newer than the mark and voids the memory (fail closed).
        mark, at = self._mark(row.id), self.epoch()
        bound, hr = self._hard(held, row, repo, "post")
        codes = list(hr.codes)
        memory = self._memory(row, bound, mark, at)
        input_doc: dict[str, Any] | None = None
        if not hr.blocked:
            try:
                input_doc = self._input(row, hr, bound.facts, "review")
            except GateInputInvalid:
                codes.append("facts_unbound")
        if hr.blocked or input_doc is None:
            self._commit(held, row, lambda r: _blocked(r, codes, hr, post_policy, memory))
            report.blocked += 1
            return
        if need_post:
            row = self._call(
                held, row, post_policy, "post_gate", input_doc, hr, post_policy, report
            )
            fresh = False  # the call took time: the approve rules need a new binding
        else:
            # The binding above is this cycle's, with nothing between: the approve rules read it
            # now, so a round blocked only at them is stored once, with its backoff memory.
            if self._again(repo, "approve", bound).blocked and _approve_due(
                row.records, post_policy, approve_policy
            ):
                self._commit(held, row, lambda r: _blocked(r, codes, hr, post_policy, memory))
                report.blocked += 1
                return
            self._commit(held, row, lambda r: _blocked(r, codes, hr, post_policy))
            row = self._load(row.id) or row
            fresh = True
        if not _approve_due(row.records, post_policy, approve_policy):
            return
        assert approve_policy is not None
        # The approve gate: the approve hard rules on facts bound after the post call. The mark
        # and the time are taken before this binding's reads, as for the first one.
        if fresh:
            bound2, hr_post, memory2 = bound, hr, memory
        else:
            mark2, at2 = self._mark(row.id), self.epoch()
            bound2, hr_post = self._hard(held, row, repo, "post")
            memory2 = self._memory(row, bound2, mark2, at2)
        hr_appr = self._again(repo, "approve", bound2)
        if hr_post.blocked or hr_appr.blocked:
            self._commit(
                held, row,
                lambda r: _blocked(r, list(hr_post.codes), hr_post, post_policy, memory2),
            )  # fmt: skip
            report.blocked += 1
            return
        try:
            doc = self._input(row, hr_appr, bound2.facts, "approve")
        except GateInputInvalid:
            unbound = [*hr_post.codes, "facts_unbound"]
            self._commit(held, row, lambda r: _blocked(r, unbound, hr_post, post_policy, memory2))
            report.blocked += 1
            return
        self._call(held, row, approve_policy, "approve_gate", doc, hr_appr, post_policy, report)

    def _memory(self, row: _Row, bound: Bound, mark: int, at: float) -> dict[str, Any] | None:
        """The backoff memory of one binding: none without a backoff, without an anchor head or
        after a failed read (a host in trouble is retried at the next cycle)."""
        if self.backoff > 0 and row.head_sha is not None and bound.failed_reads == 0:
            return {"head_sha": row.head_sha, "at": at, "mark": mark}
        return None

    def _record_block(
        self, held: _Held, row: _Row, codes: Sequence[str], hr: HardRuleResult, post_policy: str
    ) -> _Row:
        """Store ``auto_blocked_by`` (and the bound tier, unless the binding is not the draft's
        own) in one compare-and-set under the lease."""
        return self._commit(held, row, lambda r: _blocked(r, list(codes), hr, post_policy))

    def _again(self, repo: RepoSettings, action: Action, bound: Bound) -> HardRuleResult:
        s = self.loaded.settings
        cfg = HardRuleConfig.from_settings(
            repo, s.tiers.trusted_authors, s.auto_approve.trusted_author_ids, authors=s.authors
        )
        return check_hard_rules(bound.facts, cfg, action)

    def _input(self, row: _Row, hr: HardRuleResult, facts: Any, action: str) -> dict[str, Any]:
        if row.head_sha is None or row.base_ref is None:
            raise GateInputInvalid("anchor")
        return build_input(
            action=action, repo=row.repo, pr=row.pr, round_n=row.n, head_sha=row.head_sha,
            base_ref=row.base_ref, tier=hr.tier.tier, tier_reasons=hr.tier.reasons,
            event=facts.event, edited=row.edited, meta=row.meta, tier_facts=facts.tier,
        )  # fmt: skip

    # -- the call ------------------------------------------------------------------------------

    def _call(
        self,
        held: _Held,
        row: _Row,
        policy: str,
        slot: str,
        input_doc: dict[str, Any],
        hr: HardRuleResult,
        post_policy: str,
        report: GateReport,
    ) -> _Row:
        # A record of another policy is absent: the count restarts. A corrupt count never gets
        # here (the round is exhausted), but fail closed all the same.
        previous = _current(row.records.get(slot), policy)
        spent = _attempts(previous) if previous is not None else 0
        attempts = (MAX_CALLS if spent is None else spent) + 1
        # Write ahead: the call is counted before it is made, so a crash cannot make it free.
        row = self._commit(
            held, row,
            lambda r: _set_record(
                r, slot, _error_record(policy, attempts, self.store.now()), hr, post_policy
            ),
        )  # fmt: skip
        s = self.loaded.settings
        seconds = timeout_seconds(s)
        started = self.clock()
        self.guard()
        try:
            result = gateway.gatectl(
                s.gatectl_cmd, check_args(policy, row.repo, seconds),
                gate_timeout=float(seconds), stdin=json.dumps(input_doc, ensure_ascii=True),
                cancel=held.cancel,
            )  # fmt: skip
        except gateway.GatewayRefusal:
            result = gateway.Result((), gateway.Outcome.SPAWN_FAILED, None)
        if result.outcome is gateway.Outcome.CANCELLED or held.cancel.is_set():
            raise _Abandon("cancelled")
        if result.outcome is gateway.Outcome.NOT_FOUND:
            reply = Reply(None, None)
        else:
            reply = parse_check(result, policy, row.repo)
        duration = int((self.clock() - started) * 1000)
        report.called += 1
        if slot == "post_gate":
            report.gated.append(row.id)
        at = self.store.now()
        if reply.record is None:
            report.errors += 1
            final = _error_record(policy, attempts, at)
        else:
            final = {**reply.record, "attempts": attempts, "checked_at": at}
        row = self._commit(held, row, lambda r: _set_record(r, slot, final, hr, post_policy))
        self._log(row, final, reply, duration)
        return row

    def _log(self, row: _Row, rec: Mapping[str, Any], reply: Reply, duration_ms: int) -> None:
        data: dict[str, Any] = {
            "round": row.id, "policy": rec["policy"], "decision": rec["decision"],
            "enforced": rec["enforced"] if rec["error"] is None else None,
            "exit_code": reply.exit_code, "error": rec["error"], "duration_ms": duration_ms,
        }  # fmt: skip
        if rec["decision_id"] is not None:
            data["decision_id"] = rec["decision_id"]
        try:
            self.store.append_event(
                row.item_id, "gate_call", data, round_id=row.id,
                level="warn" if rec["error"] else "info",
            )  # fmt: skip
        except StoreError:
            pass  # the record is stored; the log line is best effort

    # -- writes --------------------------------------------------------------------------------

    def _store_blocked_quick(self, row: _Row, codes: list[str], report: GateReport) -> None:
        if row.records.get("auto_blocked_by") == codes:
            return
        lease = self.leases.acquire(round_lease_name(row.id))
        held = self._hold(lease)
        try:
            fresh = self._load(row.id)
            if fresh is not None:
                self._commit(held, fresh, lambda r: r.__setitem__("auto_blocked_by", codes))
                report.blocked += 1
        finally:
            held.close()

    def _commit(
        self,
        held: _Held,
        row: _Row,
        mutate: Callable[[dict[str, Any]], Any],
    ) -> _Row:
        """Apply ``mutate`` to the stored records in one compare-and-set under the lease. A lost
        compare-and-set is retried (once) only when the round is still the same draft: drafted,
        same head, unedited, not re-anchored."""
        current = row
        for attempt in (1, 2):
            records = dict(current.records)
            mutate(records)
            bound = records.pop("_tier", None)
            same_tier = bound is None or (
                current.tier == bound[0] and current.tier_reasons == tuple(bound[1])
            )
            if records == current.records and same_tier:
                return current  # nothing changes: no write, no new rev
            updates: dict[str, str | int | None] = {"gate_records": json.dumps(records)}
            if bound is not None:
                updates["tier"] = bound[0]
                updates["tier_reasons"] = json.dumps(list(bound[1]))
            try:
                self.leases.commit_round(
                    current.id, expected_rev=current.rev, expected_state="drafted",
                    updates=updates, lease=held.lease,
                )  # fmt: skip
            except CasLost:
                fresh = self._load(current.id)
                if (
                    attempt == 2
                    or fresh is None
                    or fresh.head_sha != row.head_sha
                    or fresh.edited
                    or fresh.reanchored
                ):
                    raise _Abandon("the round moved") from None
                current = fresh
                continue
            fresh = self._load(current.id)
            if fresh is None:
                raise _Abandon("the round moved")
            return fresh
        raise _Abandon("the round moved")  # pragma: no cover


# --- pure helpers --------------------------------------------------------------------------------


def read_event(store: Store, round_id: str) -> str | None:
    """The ``event`` of revision 1 (review-run's draft); None when it is missing or unknown."""
    found = store.conn.execute(_REVISION_ONE, (round_id,)).fetchone()
    if found is None or found[0] is None:
        return None
    try:
        doc = json.loads(bytes(found[0]).decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    event = doc.get("event") if isinstance(doc, dict) else None
    return event if isinstance(event, str) and event in EVENTS else None


def read_round_repo(store: Store, round_id: str, item_id: str, repo: str) -> str | None:
    """The item's repo when the round was created: a rename since then shows in the events."""
    made = store.conn.execute(_CREATION, (round_id,)).fetchone()
    if made is None:
        return None  # cannot tell: repo_changed
    renamed = store.conn.execute(_RENAME_AFTER, (item_id, made[0])).fetchone()
    if renamed is None:
        return repo
    try:
        data = json.loads(renamed[0])
    except ValueError:
        return None
    previous = data.get("previous_repo") if isinstance(data, dict) else None
    return previous if isinstance(previous, str) else None


def _eligible_for_approve(post_rec: object, post_policy: str) -> bool:
    """The post gate allowed, in ``enforced`` or ``shadow`` (a shadow gate builds a track record)
    and recorded a decision. ``off`` and ``not_applicable`` are not an allow."""
    current = _current(post_rec, post_policy)
    return (
        current is not None
        and current.get("error") is None
        and current.get("decision") == "allow"
        and current.get("state") in ("enforced", "shadow")
        and isinstance(current.get("decision_id"), str)
    )


def _approve_due(records: Mapping[str, Any], post_policy: str, approve_policy: str | None) -> bool:
    """The approve gate may still be called: the post gate allowed, no final record, calls left."""
    approve_rec = records.get("approve_gate")
    return (
        approve_policy is not None
        and _eligible_for_approve(records.get("post_gate"), post_policy)
        and not _final(approve_rec, approve_policy)
        and not _exhausted(approve_rec, approve_policy)
    )


def _gate_codes(records: Mapping[str, Any], post_policy: str) -> set[str]:
    post = _current(records.get("post_gate"), post_policy)
    out: set[str] = set()
    if post is not None:
        if post.get("warnings"):
            out.add("gate_warning")
        if post.get("error") is not None:
            out.add("gate_error")
    return out


def _apply_tier(records: dict[str, Any], hr: HardRuleResult, codes: Sequence[str]) -> None:
    """Store the bound tier, unless the binding is not the draft's own (a moved head or unbound
    facts): that tier describes something else and must not replace the draft's."""
    if _UNPINNED_TIER_CODES & set(codes):
        return
    records["_tier"] = (hr.tier.tier, tuple(hr.tier.reasons))


def _blocked(
    records: dict[str, Any],
    codes: Sequence[str],
    hr: HardRuleResult,
    post_policy: str,
    memory: dict[str, Any] | None = None,
) -> None:
    records.pop(BACKOFF_KEY, None)
    if memory is not None:
        records[BACKOFF_KEY] = memory
    final = canonical_codes({*codes, *_gate_codes(records, post_policy)})
    records["auto_blocked_by"] = list(final)
    _apply_tier(records, hr, final)


def _set_record(
    records: dict[str, Any],
    slot: str,
    rec: dict[str, Any],
    hr: HardRuleResult,
    post_policy: str,
) -> None:
    records[slot] = rec
    records.pop(BACKOFF_KEY, None)
    if slot == "post_gate":
        records[GATE_TIER_KEY] = hr.tier.tier
    final = canonical_codes({*hr.codes, *_gate_codes(records, post_policy)})
    records["auto_blocked_by"] = list(final)
    _apply_tier(records, hr, final)


def _json_obj(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _json_obj_or_list(raw: object) -> list[Any]:
    if not isinstance(raw, str):
        return []
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    return value if isinstance(value, list) else []


# --- status --------------------------------------------------------------------------------------


def status_stats(
    loaded: LoadedConfig,
    repos: Sequence[str],
    *,
    budget: float = _STATS_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> str | list[dict[str, Any]]:
    """``status.gatectl``: ``not_configured`` when no policy is enabled for any repo (or gatectl is
    missing), else one entry per enabled (policy, repo) with its ``gatectl stats`` record. At most
    20 pairs are read and no new read starts after ``budget`` seconds in all; a pair that could not
    be read (failed, unreadable, no current record, not reached) has no entry, so an empty array
    means no stats are available."""
    pairs: list[tuple[str, str]] = []
    for repo in sorted(set(repos)):
        eff = loaded.for_repo(repo)
        for part in (eff.auto_post, eff.auto_approve):
            if part.enabled and (part.policy, repo) not in pairs:
                pairs.append((part.policy, repo))
    if not pairs:
        return "not_configured"
    out: list[dict[str, Any]] = []
    started = clock()
    for policy, repo in pairs[:_STATS_PAIR_CAP]:
        if clock() - started >= budget:
            break
        try:
            res = gateway.gatectl(
                loaded.settings.gatectl_cmd,
                ["stats", "--policy", policy, "--repo", repo, "--json"],
            )
        except gateway.GatewayRefusal:
            continue
        if res.outcome is gateway.Outcome.NOT_FOUND:
            return "not_configured"
        if not res.ok:
            continue
        try:
            doc = discover.load_json(res.stdout, "stdout")
        except (LowerContractMismatch, ValueError):
            continue
        records = doc.get("records") if isinstance(doc, dict) else None
        if not isinstance(records, list):
            continue
        for rec in records:
            if (
                isinstance(rec, dict)
                and rec.get("policy") == policy
                and rec.get("repo") == repo
                and rec.get("current") is True
            ):
                out.append({"policy": policy, "repo": repo, "stats": rec})
                break
    return out


Abandon = _Abandon  # the round moved under the step: the autopost step drops its work too

__all__ = [
    "ACTOR",
    "Abandon",
    "GATE_TIER_KEY",
    "GateInputInvalid",
    "GateReport",
    "GateStep",
    "MAX_CALLS",
    "Reply",
    "acts",
    "build_input",
    "check_args",
    "parse_check",
    "read_event",
    "read_round_repo",
    "status_stats",
    "timeout_seconds",
]
