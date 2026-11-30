"""Automatic post and approve (issue #34; interface: Automatic actions, steps 4 and 5).

This is the code that posts to a real pull request without a human, so every path fails closed:
anything it cannot prove leaves the draft ``drafted`` for the human, and nothing here retries a
gate or a post on its own.

What runs, per ``drafted`` round, right after the gate step called the post gate **in this
cycle** (:class:`AutoStep`, through ``GateStep._after_gate``; a round whose gate record was
written in an earlier cycle is never posted from here, so a crash between the gate answer and the
``drafted -> posting`` compare-and-set leaves a draft for the human and no second attempt):

1. the post gate record must :func:`~review_watch.gate.acts` (enforced, clean allow of the policy
   configured now), ``auto_blocked_by`` must be empty and the round unedited, not re-anchored and
   still at revision 1; a gate record says nothing about the edit state or the head, so none of
   it is trusted beyond that;
2. a **fresh** fact binding (:func:`~review_watch.bind.bind_facts`: four forgectl reads at the
   draft's anchor head) and the hard rules for ``post``: a failure stores ``auto_blocked_by`` and
   stops. The stored tier is not trusted either: the fresh tier may not be above the one the gate
   saw (``facts_unbound`` otherwise);
3. ``approve`` is added only when the approve gate record also acts **and** the approve hard rules
   pass on the same fresh binding; otherwise the review is posted without it;
4. one ``pr-comment review --dry-run`` with the final flags (``--decision-id`` only for gates
   that act, post first; a shadow gate's id never reaches argv), then the write through
   :class:`~review_watch.post.Poster`, whose compare-and-set stores the intent and moves
   ``drafted -> posting`` under the round's lease. The Poster is not forked: the audit pair per
   call, the 630 s wait, the exactly-once rules and the result table are the ones accept uses.

:func:`make_recheck` is the recheck of ``poll``'s retry of an interrupted automatic post (the
``posting`` step): a fresh binding to the intent's pinned head and the hard rules for the intent's
flags, the gate records and decision ids unchanged.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from . import gate, gateway, post
from .audit import AuditWriter
from .bind import RoundFacts, bind_facts
from .config import LoadedConfig, RepoSettings
from .discover import CycleHealth, parse_version, supported_version
from .errors import CliError
from .hardrules import HardRuleConfig, HardRuleResult, check_hard_rules
from .leases import CasLost, LeaseHeld, LeaseLost, round_lease_name
from .rounds import RoundBusy
from .store import Store, StoreError

_RISKS: Final = ("low", "medium", "high")
_KEY: Final = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_FACTS: Final = (
    "SELECT r.head_sha, r.base_ref, r.meta, r.edited, r.reanchored, i.pr, i.pr_id, i.repo,"
    " r.item_id FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
)


def round_facts(store: Store, round_id: str) -> RoundFacts | None:
    """What the store says about the round, for :func:`bind_facts` (None: no such round)."""
    found = store.conn.execute(_FACTS, (round_id,)).fetchone()
    if found is None:
        return None
    meta = _obj(found[2])
    risk = meta.get("risk") if meta is not None else None
    return RoundFacts(
        pr=found[5], pr_id=found[6], repo=found[7],
        round_repo=gate.read_round_repo(store, round_id, found[8], found[7]),
        anchor_head_sha=found[0], anchor_base_ref=found[1], event=gate.read_event(store, round_id),
        edited=bool(found[3]), reanchored=bool(found[4]), meta=meta,
        model_risk=risk if isinstance(risk, str) and risk in _RISKS else None,
    )  # fmt: skip


def _obj(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def hard_rule_config(loaded: LoadedConfig, repo: RepoSettings) -> HardRuleConfig:
    s = loaded.settings
    return HardRuleConfig.from_settings(
        repo, s.tiers.trusted_authors, s.auto_approve.trusted_author_ids, authors=s.authors
    )


def actor_for(policy: str) -> str:
    """The actor of an automatic post: ``auto:<post policy>`` (docs: Automatic actions)."""
    return f"auto:{policy}"


def _gate_tier(records: Mapping[str, Any]) -> int | None:
    """The tier the post gate was called with (``gate.GATE_TIER_KEY``); None when it is missing
    or not a small integer (fail closed)."""
    tier = records.get(gate.GATE_TIER_KEY)
    if isinstance(tier, bool) or not isinstance(tier, int) or not 0 <= tier <= 3:
        return None
    return tier


def decision_ids(
    post_rec: Mapping[str, Any], approve_rec: Mapping[str, Any] | None, approve: bool
) -> tuple[str, ...]:
    """The ids that go to pr-comment: only gates that act reach here; post first, approve second
    and only when ``--approve`` is added."""
    ids = [str(post_rec["decision_id"])]
    if approve and approve_rec is not None:
        ids.append(str(approve_rec["decision_id"]))
    return tuple(ids)


# --- the recheck of the poll retry --------------------------------------------------------------


def make_recheck(
    store: Store,
    loaded: LoadedConfig,
    health: CycleHealth,
    cancel: threading.Event | None = None,
) -> post.Recheck:
    """The recheck ``poll`` runs before it retries an automatic ``posting`` round (interface:
    Post intent and recovery, step 1). True only when everything still holds on a fresh binding;
    any doubt, error or missing tool is False (the round stays ``posting`` for a human)."""

    def recheck(row: post.Row, intent: post.Intent) -> bool:
        try:
            return _recheck(store, loaded, health, cancel, row, intent)
        except (CliError, StoreError, gateway.GatewayRefusal, OSError, ValueError, TypeError):
            return False
        except Exception:  # fail closed on anything unforeseen; a retry is never worth a crash
            return False

    return recheck


def _recheck(
    store: Store,
    loaded: LoadedConfig,
    health: CycleHealth,
    cancel: threading.Event | None,
    row: post.Row,
    intent: post.Intent,
) -> bool:
    # a human intent, a re-anchored or edited round and anything but revision 1 never retries
    if not intent.automatic or intent.reanchor_to is not None or intent.revision != 1:
        return False
    if row.edited or row.reanchored or row.revision != 1:
        return False
    if row.head_sha is None or row.base_ref is None or (row.tier is not None and row.tier >= 3):
        return False
    if health.expired() or health.skipped(row.pr.partition("/")[0]):
        return False
    if cancel is not None and cancel.is_set():
        return False
    repo = loaded.for_repo(row.repo)
    if not repo.auto_post.enabled or (intent.approve and not repo.auto_approve.enabled):
        return False
    records = _obj(row.gate_records)
    if records is None:
        return False
    gate_tier = _gate_tier(records)
    if gate_tier is None or gate_tier >= 3:
        return False
    post_rec = records.get("post_gate")
    if not gate.acts(post_rec, repo.auto_post.policy) or not isinstance(post_rec, dict):
        return False
    approve_rec: Mapping[str, Any] | None = None
    if intent.approve:
        approve_rec = records.get("approve_gate")
        if not gate.acts(approve_rec, repo.auto_approve.policy):
            return False
    if intent.actor != actor_for(repo.auto_post.policy):
        return False
    if intent.decision_ids != decision_ids(post_rec, approve_rec, intent.approve):
        return False
    facts = round_facts(store, row.id)
    if facts is None or facts.anchor_head_sha != row.head_sha:
        return False
    bound = bind_facts(loaded.settings.forgectl_cmd, facts, health=health, cancel=cancel)
    result = check_hard_rules(
        bound.facts, hard_rule_config(loaded, repo), "approve" if intent.approve else "post"
    )
    # the facts are the draft's own (head, base, CI, files) and the tier is no higher than the
    # one the post gate was called with (not the stored round tier, which the approve gate raises)
    return not result.blocked and result.tier.tier <= gate_tier


def _reply_key(reply: post.Reply) -> str:
    """The ``warning`` key of a failed dry run: pr-comment's exit code and error code (a member
    of its documented vocabulary), nothing else."""
    if reply.exit_code is None:
        return "lost"
    if reply.malformed or reply.code is None:
        return "malformed" if reply.malformed else f"exit_{reply.exit_code}"
    return f"exit_{reply.exit_code}:{reply.code}"


# --- the step -----------------------------------------------------------------------------------


@dataclass
class AutoStep(gate.GateStep):
    """The gate step plus the automatic post: build one per cycle (``poll``)."""

    writer: AuditWriter | None = None
    post_interval: float | None = None  # the Poster's heartbeat interval (tests)
    _pc_ok: bool | None = field(default=None, init=False, repr=False)  # the cycle's probe

    def _after_gate(self, round_id: str, report: gate.GateReport) -> None:
        if round_id not in report.gated:
            return  # the post gate was not called in this cycle: no second attempt, ever
        try:
            outcome = self._auto(round_id)
        except LeaseLost:
            raise
        except (gate.Abandon, CasLost, LeaseHeld, RoundBusy):
            outcome = "busy"
        except CliError as error:
            if error.code == "refused":  # the draft or the anchor changed under us
                outcome = "moved"
            else:
                outcome = "tool_error"
                self.on_error(None, None, error.code, error.message)
                self._warn(round_id, "auto_post_tool_error", error.code)
        except StoreError:
            outcome = "store_error"
            self.on_error(None, None, "store_error", "the store failed on an automatic post")
        except OSError:  # a full disk, an audit or draft file: this round only, the rest go on
            outcome = "tool_error"
            self._warn(round_id, "auto_post_tool_error", "io_error")
        report.auto[outcome] = report.auto.get(outcome, 0) + 1

    def _warn(self, round_id: str, code: str, key: str) -> None:
        """One ``warn`` log event (the ``warning`` event: a code and a key, never raw text) for an
        automatic post that failed in a way the human cannot see otherwise. Best effort."""
        try:
            found = self.store.conn.execute(
                "SELECT r.item_id, i.pr FROM rounds r JOIN items i ON i.id = r.item_id"
                " WHERE r.id = ?",
                (round_id,),
            ).fetchone()
            if found is None:
                return
            data = {"code": code, "key": key if _KEY.fullmatch(key) else "unknown",
                    "round": round_id, "pr": found[1]}  # fmt: skip
            self.store.append_event(found[0], "warning", data, round_id=round_id, level="warn")
        except (StoreError, OSError):
            pass

    def _pr_comment_usable(self) -> bool:
        """``pr-comment --version`` once per cycle, the failure too (the launch step probes the
        same tool later and reports it). A missing, failing, unreadable, lost or unsupported
        answer is False: no automatic post, no state change."""
        if self._pc_ok is None:
            cmd = tuple(self.loaded.settings.pr_comment_cmd)
            try:
                res = gateway.pr_comment(
                    cmd, ["--version"], cwd=self.store.root / "jobs", cancel=self.cancel
                )
            except (gateway.GatewayRefusal, OSError):
                return False  # decided nothing: not remembered
            if res.outcome in (gateway.Outcome.TIMEOUT, gateway.Outcome.CANCELLED):
                return False  # a lost answer decides nothing: not remembered
            text = (
                parse_version("pr-comment", res.stdout)
                if res.outcome is gateway.Outcome.EXITED and res.returncode == 0
                else None
            )
            self._pc_ok = text is not None and supported_version("pr-comment", text)
        return self._pc_ok

    def _auto(self, round_id: str) -> str:
        row = self._load(round_id)
        if row is None:
            return "moved"
        repo = self.loaded.for_repo(row.repo)
        if not repo.auto_post.enabled:
            return "disabled"
        post_policy = repo.auto_post.policy
        approve_policy = repo.auto_approve.policy if repo.auto_approve.enabled else None
        post_rec = row.records.get("post_gate")
        # A gate record is necessary, never sufficient: it is not bound to the edit state or the
        # head, and its tier and ``auto_blocked_by`` are only what the last binding left.
        if not gate.acts(post_rec, post_policy) or not isinstance(post_rec, dict):
            return "not_allowed"
        if row.edited or row.reanchored:
            return "not_pristine"
        gate_tier = _gate_tier(row.records)
        if row.records.get("auto_blocked_by") != [] or gate_tier is None:
            return "blocked"
        prow = post.Row.load(self.store, round_id)
        if prow.state != "drafted" or prow.revision != 1 or row.head_sha is None:
            return "not_pristine"
        stop = self._stop(row.pr, row.repo)
        if stop is not None:
            return stop

        if not self._pr_comment_usable():
            return "tool_unavailable"  # the launch step reports a missing or too old tool

        # step 4: the second binding, immediately before the dry run
        facts = round_facts(self.store, round_id)
        if facts is None:
            return "moved"
        cfg = hard_rule_config(self.loaded, repo)
        bound = bind_facts(
            self.loaded.settings.forgectl_cmd, facts, health=self.health, cancel=self.cancel
        )
        self.guard()
        if self.cancel.is_set():
            return "cancelled"
        hr = check_hard_rules(bound.facts, cfg, "post")
        codes = list(hr.codes)
        if not hr.blocked and hr.tier.tier > gate_tier:
            codes.append("facts_unbound")  # the gate decided on a lower tier than the facts now
        if codes:
            self._block(round_id, codes, hr, post_policy)
            return "blocked"
        approve_rec = row.records.get("approve_gate")
        approve = (
            approve_policy is not None
            and gate.acts(approve_rec, approve_policy)
            and isinstance(approve_rec, dict)
            and not check_hard_rules(bound.facts, cfg, "approve").blocked
        )
        ids = decision_ids(
            post_rec, approve_rec if isinstance(approve_rec, dict) else None, approve
        )

        poster = post.Poster(
            self.store, self.leases, self.loaded, writer=self.writer,
            heartbeat_interval=self.post_interval,
        )  # fmt: skip
        rev = post.latest_revision(self.store, round_id, 1)
        actor = actor_for(post_policy)
        try:
            reply = poster.dry_run(
                prow, rev, actor=actor, expected_head=row.head_sha, approve=approve,
                reanchor_to=None, decision_ids=ids,
            )  # fmt: skip
        except (gateway.GatewayRefusal, OSError):
            self._warn(round_id, "auto_post_dry_run_failed", "unavailable")
            return "dry_run_failed"
        self.guard()
        if reply.doc is None:
            # a refusal, a failure or a lost answer: the human decides; a missing tool is silent
            if reply.outcome is not gateway.Outcome.NOT_FOUND:
                self._warn(round_id, "auto_post_dry_run_failed", _reply_key(reply))
            return "dry_run_failed"
        stop = self._stop(row.pr, row.repo)
        if stop is not None:
            return stop
        plan = post.Plan(
            round_id=round_id, mode="new", approve=approve, reanchor_to=None, actor=actor,
            decision_ids=ids, automatic=True, plan_sha256=str(reply.doc["plan_sha256"]),
            expected_head=row.head_sha, expect_state="drafted", expect_revision=rev.n,
            expect_revision_sha256=rev.sha256, expect_head_sha=row.head_sha,
            expect_base_ref=row.base_ref,
        )  # fmt: skip
        done = poster.attempt(plan, post.Who("default", False), self.cancel)
        return {"posted": "posted", "back": "refused"}.get(done.verdict.kind, "posting")

    def _stop(self, pr: str, repo_id: str) -> str | None:
        """Cycle-level reasons to leave the draft for the human (no state is written)."""
        self.guard()
        if self.cancel.is_set():
            return "cancelled"
        if self.health.expired():
            return "deadline"
        if self.health.skipped(pr.partition("/")[0]):
            return "host_paused"
        if not self.loaded.for_repo(repo_id).auto_post.enabled:
            return "disabled"
        return None

    def _block(self, round_id: str, codes: list[str], hr: HardRuleResult, post_policy: str) -> None:
        """Store the codes of a failed second check (the gate record stays; nothing posts)."""
        lease = self.leases.acquire(round_lease_name(round_id))
        held = self._hold(lease)
        try:
            fresh = self._load(round_id)
            if fresh is not None:
                self._record_block(held, fresh, codes, hr, post_policy)
        finally:
            held.close()


__all__ = [
    "AutoStep",
    "actor_for",
    "decision_ids",
    "hard_rule_config",
    "make_recheck",
    "round_facts",
]
