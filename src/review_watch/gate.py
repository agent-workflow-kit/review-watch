"""Gate calls, the declared input, gate records and the poll cycle's gate step (issue #33).

Interface: Automatic actions (steps 1 to 3) and Fact binding. For every ``drafted`` round of a repo
with an automatic action enabled that has no final gate record for a policy, the step:

1. binds facts (``bind.bind_facts``: four fresh forgectl reads at the draft's anchor head) and runs
   the hard rules; a failing rule stores ``auto_blocked_by`` and the bound tier and stops: **no gate
   call** for a blocked round;
2. calls the post gate once (``gatectl check``, declared fields only on stdin);
3. when the post gate allowed (``enforced`` or ``shadow``, with a decision id), binds again and, if
   the approve hard rules pass, calls the approve gate.

Nothing here posts or approves (``TODO(#34)``: the automatic post, the second binding before the
dry run and the ``drafted -> posting`` compare-and-set; ``TODO(#31)``: accept). :func:`acts` is the
one test a later step uses to read a record: only ``enforced``, ``allow``, with a ``decision_id``
and no warning and no error acts.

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
from .discover import CycleHealth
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

_DRAFTED: Final = (
    "SELECT r.id FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.state = 'drafted'"
    " ORDER BY r.drafted_at, r.id"
)
_LOAD: Final = (
    "SELECT r.id, r.item_id, r.n, r.rev, r.state, r.head_sha, r.base_ref, r.tier, r.tier_reasons,"
    " r.meta, r.gate_records, r.edited, r.reanchored, i.pr, i.pr_id, i.repo"
    " FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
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


def acts(record: Mapping[str, Any] | None) -> bool:
    """The only gate answer that lets an automatic action go on: ``enforced``, ``allow``, a
    ``decision_id`` and no warning and no error (Gate results). Everything else leaves the draft
    for a human."""
    return (
        isinstance(record, Mapping)
        and record.get("enforced") is True
        and record.get("state") == "enforced"
        and record.get("decision") == "allow"
        and isinstance(record.get("decision_id"), str)
        and not record.get("warnings")
        and record.get("error") is None
    )


def _final(record: Mapping[str, Any] | None) -> bool:
    """A record that carries an answer: the gate is never called again for it."""
    return isinstance(record, Mapping) and record.get("error") is None


def _exhausted(record: Mapping[str, Any] | None) -> bool:
    return (
        isinstance(record, Mapping)
        and record.get("error") is not None
        and int(record.get("attempts", 0)) >= MAX_CALLS
    )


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


def parse_check(result: gateway.Result, policy: str) -> Reply:
    """Classify one ``gatectl check`` result. Strict: a document that does not fit the pinned
    contract, or whose parts contradict each other or the exit code, is a ``gate_error``."""
    if result.outcome is not gateway.Outcome.EXITED or result.returncode is None:
        return Reply(None, None)
    code = result.returncode
    if code not in (0, 11, 13):
        return Reply(None, code)
    try:
        doc = discover.load_json(result.stdout, "stdout")
        return Reply(_check_doc(doc, policy, code), code)
    except (LowerContractMismatch, ValueError, TypeError, RecursionError):
        return Reply(None, code)


def _check_doc(doc: object, policy: str, code: int) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ValueError("not an object")
    if not (_is_int(doc.get("schema_version")) and doc["schema_version"] == 1):
        raise ValueError("schema_version")
    if doc.get("policy") != policy:
        raise ValueError("policy")
    state, reason = doc.get("state"), doc.get("reason")
    shadow, enforced, decision = doc.get("shadow"), doc.get("enforced"), doc.get("decision")
    if state not in _STATES or type(shadow) is not bool or type(enforced) is not bool:
        raise ValueError("state")
    if decision is not None and decision not in _DECISION_EXIT:
        raise ValueError("decision")
    if doc.get("error") is not None:
        raise ValueError("a shadow failure: no decision was recorded")
    warnings = doc.get("warnings")
    if (
        not isinstance(warnings, list)
        or len(warnings) > 8
        or not all(isinstance(w, str) and w in _WARNINGS for w in warnings)
        or len(set(warnings)) != len(warnings)
    ):
        raise ValueError("warnings")
    ident = doc.get("decision_id")
    if ident is not None and not (isinstance(ident, str) and _DECISION_ID.fullmatch(ident)):
        raise ValueError("decision_id")
    stored_state: str = state
    if reason == "not_applicable":
        # not applicable: the policy does not apply; allow, never enforced, never an id
        if (state == "off" or shadow or enforced or decision != "allow" or ident is not None
                or code != 0):  # fmt: skip
            raise ValueError("not_applicable")
        stored_state = "not_applicable"
    elif state == "off":
        if shadow or enforced or decision is not None or ident is not None or code != 0:
            raise ValueError("off")
    else:
        if decision is None or shadow != (state == "shadow") or enforced != (state == "enforced"):
            raise ValueError("coherence")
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


def _token(value: object, what: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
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
        "repo": _token(repo, "repo"),
        "object_type": "pr",
        "object_id": _token(pr, "object_id"),
        "action": action,
        "head_sha": _token(head_sha, "head_sha"),
        "base_ref": _token(base_ref, "base_ref"),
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
        approve_rec = row.records.get("approve_gate")
        need_post = not _final(post_rec) and not _exhausted(post_rec)
        need_approve = (
            approve_policy is not None
            and _eligible_for_approve(post_rec)
            and not _final(approve_rec)
            and not _exhausted(approve_rec)
        )
        if not (need_post or need_approve):
            report.skipped += 1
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
            self._locked(held, row, repo, post_policy, approve_policy, report)
        finally:
            held.close()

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
        found = self.store.conn.execute(_REVISION_ONE, (row.id,)).fetchone()
        if found is None or found[0] is None:
            return None
        try:
            doc = json.loads(bytes(found[0]).decode("utf-8"))
        except (ValueError, RecursionError):
            return None
        event = doc.get("event") if isinstance(doc, dict) else None
        return event if isinstance(event, str) and event in EVENTS else None

    def _round_repo(self, row: _Row) -> str | None:
        """The item's repo when the round was created: a rename since then shows in the events."""
        made = self.store.conn.execute(_CREATION, (row.id,)).fetchone()
        if made is None:
            return None  # cannot tell: repo_changed
        renamed = self.store.conn.execute(_RENAME_AFTER, (row.item_id, made[0])).fetchone()
        if renamed is None:
            return row.repo
        try:
            data = json.loads(renamed[0])
        except ValueError:
            return None
        previous = data.get("previous_repo") if isinstance(data, dict) else None
        return previous if isinstance(previous, str) else None

    def _hard(
        self, held: _Held, row: _Row, repo: RepoSettings, action: Action
    ) -> tuple[Bound, HardRuleResult]:
        s = self.loaded.settings
        cfg = HardRuleConfig.from_settings(
            repo, s.tiers.trusted_authors, s.auto_approve.trusted_author_ids, authors=s.authors
        )
        bound = bind_facts(
            s.forgectl_cmd, self._round_facts(row), health=self.health, cancel=held.cancel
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
        need_post = not _final(post_rec) and not _exhausted(post_rec)
        bound, hr = self._hard(held, row, repo, "post")
        codes = list(hr.codes)
        input_doc: dict[str, Any] | None = None
        if not hr.blocked:
            try:
                input_doc = self._input(row, hr, bound.facts, "review")
            except GateInputInvalid:
                codes.append("facts_unbound")
        if hr.blocked or input_doc is None:
            self._commit(held, row, lambda r: _blocked(r, codes, hr))
            report.blocked += 1
            return
        if need_post:
            row = self._call(held, row, post_policy, "post_gate", input_doc, hr, report)
            post_rec = row.records.get("post_gate")
        else:
            self._commit(held, row, lambda r: _blocked(r, codes, hr))
            row = self._load(row.id) or row
        approve_rec = row.records.get("approve_gate")
        if (
            approve_policy is None
            or not _eligible_for_approve(post_rec)
            or _final(approve_rec)
            or _exhausted(approve_rec)
        ):
            return
        # The approve gate: facts bound again (the post call took time), the approve hard rules.
        bound2, hr_post = self._hard(held, row, repo, "post")
        hr_appr = self._again(repo, "approve", bound2)
        if hr_post.blocked or hr_appr.blocked:
            self._commit(held, row, lambda r: _blocked(r, list(hr_post.codes), hr_post))
            report.blocked += 1
            return
        try:
            doc = self._input(row, hr_appr, bound2.facts, "approve")
        except GateInputInvalid:
            report.blocked += 1
            return
        self._call(held, row, approve_policy, "approve_gate", doc, hr_appr, report)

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
        report: GateReport,
    ) -> _Row:
        previous = row.records.get(slot)
        attempts = (int(previous.get("attempts", 0)) if isinstance(previous, dict) else 0) + 1
        # Write ahead: the call is counted before it is made, so a crash cannot make it free.
        row = self._commit(
            held, row,
            lambda r: _set_record(r, slot, _error_record(policy, attempts, self.store.now()), hr),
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
            reply = parse_check(result, policy)
        duration = int((self.clock() - started) * 1000)
        report.called += 1
        at = self.store.now()
        if reply.record is None:
            report.errors += 1
            final = _error_record(policy, attempts, at)
        else:
            final = {**reply.record, "attempts": attempts, "checked_at": at}
        row = self._commit(held, row, lambda r: _set_record(r, slot, final, hr))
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


def _eligible_for_approve(post_rec: object) -> bool:
    """The post gate allowed, in ``enforced`` or ``shadow`` (a shadow gate builds a track record)
    and recorded a decision. ``off`` and ``not_applicable`` are not an allow."""
    return (
        isinstance(post_rec, Mapping)
        and post_rec.get("error") is None
        and post_rec.get("decision") == "allow"
        and post_rec.get("state") in ("enforced", "shadow")
        and isinstance(post_rec.get("decision_id"), str)
    )


def _gate_codes(records: Mapping[str, Any]) -> set[str]:
    post = records.get("post_gate")
    out: set[str] = set()
    if isinstance(post, Mapping):
        if post.get("warnings"):
            out.add("gate_warning")
        if post.get("error") is not None:
            out.add("gate_error")
    return out


def _apply_tier(records: dict[str, Any], hr: HardRuleResult) -> None:
    records["_tier"] = (hr.tier.tier, tuple(hr.tier.reasons))


def _blocked(records: dict[str, Any], codes: Sequence[str], hr: HardRuleResult) -> None:
    records["auto_blocked_by"] = list(canonical_codes({*codes, *_gate_codes(records)}))
    _apply_tier(records, hr)


def _set_record(
    records: dict[str, Any], slot: str, rec: dict[str, Any], hr: HardRuleResult
) -> None:
    records[slot] = rec
    records["auto_blocked_by"] = list(canonical_codes({*hr.codes, *_gate_codes(records)}))
    _apply_tier(records, hr)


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


def status_stats(loaded: LoadedConfig, repos: Sequence[str]) -> str | list[dict[str, Any]]:
    """``status.gatectl``: ``not_configured`` when no policy is enabled for any repo (or gatectl is
    missing), else one entry per enabled (policy, repo) with its ``gatectl stats`` record."""
    pairs: list[tuple[str, str]] = []
    for repo in sorted(set(repos)):
        eff = loaded.for_repo(repo)
        for part in (eff.auto_post, eff.auto_approve):
            if part.enabled and (part.policy, repo) not in pairs:
                pairs.append((part.policy, repo))
    if not pairs:
        return "not_configured"
    out: list[dict[str, Any]] = []
    for policy, repo in pairs[:_STATS_PAIR_CAP]:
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


__all__ = [
    "ACTOR",
    "GateInputInvalid",
    "GateReport",
    "GateStep",
    "MAX_CALLS",
    "Reply",
    "acts",
    "build_input",
    "check_args",
    "parse_check",
    "status_stats",
    "timeout_seconds",
]
