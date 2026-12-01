"""``approve``: a human approves an already posted review (issue #43, design D-26).

What lives here, in order:

* **The base-ref grammar** (:func:`base_ref_supported`): the one host-derived ref that reaches
  argv (``--expected-base=<ref>``), only when it matches a strict ASCII grammar.
* **pr-comment's answer** (:func:`approve_success`, :func:`approve_args`): the exit-0 document of
  ``pr-comment approve`` read strictly against the pinned ``schemas/cli/approve.json``, and the
  argv, built from validated values only. The error side is ``post.parse_reply`` and
  ``post.classify`` (the same envelope, lost-answer and first-call rules as a post).
* **The record** (:class:`Record`): the round's approval, one row of ``approvals``. The round
  itself is never changed.
* **The attempt** (:class:`Approver`): one write call. It takes the round's lease, stores
  ``approving`` (with ``attempts`` and ``call_started_at``) by a compare-and-set *before* the
  child is spawned, writes the audit pair, runs the call under the lease's heartbeat and commits
  the result by the table of the interface (Approval record).
* **The command** (:func:`approve_command`).

Rules kept here (each has a test):

* Human only, and only for the item's latest round, ``posted``, a ``comment`` review that was not
  posted together with its approval and is not approved yet.
* The approval is pinned to the head and base the review was posted on; a moved head or base
  refuses, never re-anchors. The base ref is the only host text in argv, and only under the grammar.
* No draft text, no host text and no ``--decision-id`` in argv or env; the plan shown to the
  human is bound by ``--expect-plan``.
* The same crash, timeout and lost-answer rules as a post: the record is stored before the call,
  nothing starts within 630 s of the previous call, only the attempt's first call can end
  ``not_approved``, an uncertain record can only become ``approved``. ``poll`` never retries.
* Fail closed: an answer that is not exactly what pr-comment documents leaves the record
  ``approving`` and uncertain.
* No gate call, no gate outcome, no hook: a human approval changes nothing but the record.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from . import audit, discover, gateway, log, post
from .command import CommandResult, Context
from .errors import CliError
from .launch import ensure_jobs_dir
from .leases import CasLost, LeaseHeld, LeaseLost, Leases, round_lease_name
from .post import Poster, Reply, Verdict, Who
from .readcmds import HEAD_VERIFIED_FALSE
from .rounds import RoundBusy
from .sanitize import is_valid_id, sanitize_text
from .store import RefNotFound, Store, StoreCorrupt, StoreError

# --- the base-ref grammar ----------------------------------------------------------------------

# A subset of forgectl's branch grammar: pr-comment accepts every ref that passes it (it refuses a
# lone ``refs`` and the ``refs/`` prefix, which this subset leaves out too). ASCII only, no leading
# dash, bounded; matched with fullmatch (``$`` would accept a trailing newline).
_BASE_REF: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}")
_SHA40: Final = re.compile(r"[0-9a-f]{40}")
_SHA64: Final = re.compile(r"[0-9a-f]{64}")
_ACTOR: Final = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
# pr-comment's pinned ``defs.json`` ``id`` (forgectl's opaque comment, review and thread ids).
_ID: Final = re.compile(
    r"gh:(?:ic|rc|rt|r):[A-Za-z0-9_=-]{1,100}|gl:d:[0-9a-f]{40}|gl:n:[1-9][0-9]{0,18}"
)
_DEDUPE_KEY: Final = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_ROLE: Final = re.compile(r"body|inline:[A-Za-z0-9._-]{1,64}")
_DOC_KEYS: Final = frozenset(
    {
        "pr", "action", "dry_run", "event", "dedupe_key", "head_sha", "base_ref",
        "mentions_neutralized", "plan_sha256", "ids", "thread_ids", "review_id", "already_posted",
        "follow_up_done", "neutralized_lines", "markers_removed", "warnings", "head_verified",
        "plan",
    }
)  # fmt: skip
_PLAN_KEYS: Final = frozenset(
    {"plan_sha256", "bodies", "inline_comments", "commands", "follow_ups"}
)
_WARNING: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MENTION: Final = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
STATES: Final = ("approving", "approved", "not_approved")
_ERROR_KEYS: Final = frozenset({"exit_code", "code", "reason", "landed", "retry", "at"})
_RESULT_KEYS: Final = frozenset(
    {"review_id", "ids", "already_posted", "head_verified", "plan_sha256", "warnings"}
)


def base_ref_supported(ref: object) -> bool:
    """True when ``ref`` may be passed as ``--expected-base=<ref>``: 1 to 255 ASCII characters
    from ``A-Za-z0-9._/-``, the first alphanumeric, with no ``..``, ``//`` or ``@{``, no segment
    that starts with ``.`` or ends with ``.lock``, and no trailing ``/`` or ``.``."""
    if not isinstance(ref, str) or _BASE_REF.fullmatch(ref) is None:
        return False
    if ref == "refs" or ref.startswith("refs/"):
        return False
    if ".." in ref or "//" in ref or "@{" in ref or ref.endswith(("/", ".")):
        return False
    return not any(seg.startswith(".") or seg.endswith(".lock") for seg in ref.split("/"))


# --- pr-comment approve: argv and answer ---------------------------------------------------------


def approve_args(
    pr: str,
    *,
    actor: str,
    head: str,
    base: str,
    plan: str | None = None,
    override: str | None = None,
) -> list[str]:
    """The argv of the dry run (``plan`` None) or the approval, exactly as the interface table
    spells it. Every value is validated here, so no caller can slip an option, a path or host text
    into it; the base ref is the one host-derived value and passes only as ``--expected-base=``."""
    if not (log.PR_RE.fullmatch(pr) and _ACTOR.fullmatch(actor) and _SHA40.fullmatch(head)):
        raise ValueError("bad pr, actor or head")
    if not base_ref_supported(base):
        raise ValueError("bad base ref")
    if plan is not None and not _SHA64.fullmatch(plan):
        raise ValueError("bad plan hash")
    if override is not None and override not in post.OVERRIDE_SCOPES:
        raise ValueError("bad override scope")
    args = ["approve", pr, "--expected-head", head, f"--expected-base={base}", "--actor", actor]
    if plan is None:
        args.append("--dry-run")
    else:
        if override is not None:
            args.append(f"--override-escalation={override}")
        args += ["--yes", "--expect-plan", plan]
    args.append("--json")
    return args


def _is_ids(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= 1000
        and all(isinstance(i, str) and _ID.fullmatch(i) for i in value)
    )


def _unique(value: list[Any]) -> bool:
    return len(set(value)) == len(value)


def _plan_body(body: object) -> bool:
    return (
        isinstance(body, dict)
        and set(body) == {"role", "text", "bytes"}
        and isinstance(body["role"], str)
        and _ROLE.fullmatch(body["role"]) is not None
        and isinstance(body["text"], str)
        and type(body["bytes"]) is int
        and body["bytes"] >= 0
    )


def approve_success(
    doc: object, *, dry: bool, plan: str | None, pr: str, head: str, base: str
) -> Mapping[str, Any] | None:
    """The exit-0 document of ``pr-comment approve`` if it is exactly the pinned shape and is for
    this PR, head, base and (a write) plan; else None (a malformed answer, which fails closed).
    Exactly the 19 keys of the pinned schema, each of its value rules, no more."""
    if not isinstance(doc, dict) or set(doc) != _DOC_KEYS or doc["dry_run"] is not dry:
        return None
    if doc.get("action") != "approve" or doc.get("event") != "approve":
        return None
    shown = doc.get("pr")
    if not isinstance(shown, str) or shown.lower() != pr.lower():
        return None
    if doc.get("head_sha") != head or doc.get("base_ref") != base:
        return None
    sha = doc.get("plan_sha256")
    if not isinstance(sha, str) or _SHA64.fullmatch(sha) is None:
        return None
    if plan is not None and sha != plan:
        return None
    key = doc.get("dedupe_key")
    if not isinstance(key, str) or _DEDUPE_KEY.fullmatch(key) is None:
        return None
    warnings, ids, threads = doc.get("warnings"), doc.get("ids"), doc.get("thread_ids")
    mentions = doc.get("mentions_neutralized")
    if not (
        isinstance(warnings, list)
        and all(isinstance(w, str) and _WARNING.fullmatch(w) for w in warnings)
        and _is_ids(ids)
        and _is_ids(threads)
        and isinstance(mentions, list)
        and len(mentions) <= 100
        and all(isinstance(m, str) and _MENTION.fullmatch(m) and len(m) <= 128 for m in mentions)
        and _unique(mentions)
    ):
        return None
    for key in ("neutralized_lines", "markers_removed"):
        count = doc.get(key)
        if type(count) is not int or count < 0:
            return None
    review_id = doc.get("review_id")
    if review_id is not None and not is_valid_id("review_id", review_id):
        return None
    verified, posted, follow = doc.get("head_verified"), doc.get("already_posted"), doc.get(
        "follow_up_done"
    )  # fmt: skip
    if verified is not None and type(verified) is not bool:
        return None
    if dry:
        body = doc.get("plan")
        if (
            not isinstance(body, dict)
            or body.get("plan_sha256") != sha
            or not isinstance(body.get("bodies"), list)
            or not body["bodies"]
            or set(body) != _PLAN_KEYS
            or not all(_plan_body(b) for b in body["bodies"])
            or not all(isinstance(body[k], list) for k in _PLAN_KEYS - {"plan_sha256", "bodies"})
        ):
            return None
        if ids or threads or review_id is not None or follow is not None or verified is not None:
            return None
        return doc if posted is None or posted is True else None
    if doc.get("plan") is not None or type(posted) is not bool or type(follow) is not bool:
        return None
    return doc


# --- the record --------------------------------------------------------------------------------

_RECORD: Final = (
    "SELECT round_id, item_id, state, rev, uncertain, attempts, call_started_at, actor, head_sha,"
    " base_ref, plan_sha256, error, result, started_at, approved_at FROM approvals"
    " WHERE round_id = ?"
)


def _json_object(raw: object, keys: frozenset[str], what: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        doc = json.loads(str(raw))
    except (ValueError, RecursionError):
        raise StoreCorrupt(f"the stored approval {what} is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != keys:
        raise StoreCorrupt(f"the stored approval {what} is not an {what}")
    return doc


@dataclass(frozen=True)
class Record:
    """The round's approval (``defs.json#approval``, plus the identity and ``base_ref``, which is
    host text and never leaves the store)."""

    round_id: str
    item_id: str
    state: str
    rev: int
    uncertain: bool
    attempts: int
    call_started_at: str
    actor: str
    head_sha: str
    base_ref: str
    plan_sha256: str
    error: dict[str, Any] | None
    result: dict[str, Any] | None
    started_at: str
    approved_at: str | None

    @classmethod
    def load(cls, store: Store, round_id: str) -> Record | None:
        """The stored record, or None; anything off-schema is ``store_corrupt`` (never guessed)."""
        found = store.conn.execute(_RECORD, (round_id,)).fetchone()
        if found is None:
            return None
        (rid, item, state, rev, uncertain, attempts, called, actor, head, base, plan, error,
         result, started, approved) = found  # fmt: skip
        ok = (
            state in STATES
            and type(rev) is int
            and uncertain in (0, 1)
            and type(attempts) is int
            and attempts >= 1
            and post._ts(called) is not None  # pyright: ignore[reportPrivateUsage]
            and post._ts(started) is not None  # pyright: ignore[reportPrivateUsage]
            and isinstance(actor, str)
            and _ACTOR.fullmatch(actor) is not None
            and isinstance(head, str)
            and _SHA40.fullmatch(head) is not None
            and isinstance(base, str)
            and isinstance(plan, str)
            and _SHA64.fullmatch(plan) is not None
            and (approved is None or post._ts(approved) is not None)  # pyright: ignore[reportPrivateUsage]
        )
        if not ok:
            raise StoreCorrupt("the stored approval is not an approval")
        return cls(
            round_id=rid,
            item_id=item,
            state=state,
            rev=rev,
            uncertain=bool(uncertain),
            attempts=attempts,
            call_started_at=called,
            actor=actor,
            head_sha=head,
            base_ref=base,
            plan_sha256=plan,
            error=_json_object(error, _ERROR_KEYS, "error"),
            result=_json_object(result, _RESULT_KEYS, "result"),
            started_at=started,
            approved_at=approved,
        )

    def columns(self, **changes: str | int | None) -> dict[str, str | int | None]:
        """Every settable column as stored, with ``changes`` applied: what a compare-and-set
        write carries (``error`` and ``result`` as JSON text)."""
        out: dict[str, str | int | None] = {
            "state": self.state,
            "uncertain": int(self.uncertain),
            "attempts": self.attempts,
            "call_started_at": self.call_started_at,
            "actor": self.actor,
            "head_sha": self.head_sha,
            "base_ref": self.base_ref,
            "plan_sha256": self.plan_sha256,
            "error": None if self.error is None else json.dumps(self.error),
            "result": None if self.result is None else json.dumps(self.result),
            "started_at": self.started_at,
            "approved_at": self.approved_at,
        }
        unknown = set(changes) - set(out)
        if unknown:
            raise ValueError(f"not an approvals column: {sorted(unknown)}")
        out.update(changes)
        return out

    def wait_left(self, now: str) -> float:
        """Seconds until a new write may start (0 when it may), from ``call_started_at``."""
        started, current = post._ts(self.call_started_at), post._ts(now)  # pyright: ignore[reportPrivateUsage]
        if started is None or current is None:
            return float(post.WRITE_WAIT_SECONDS)  # a damaged stamp waits the full time
        return max(0.0, (started - current).total_seconds() + post.WRITE_WAIT_SECONDS)


# --- what the command reads before any call ----------------------------------------------------

_ROUND_EXTRA: Final = "SELECT post_result, post_unconfirmed FROM rounds WHERE id = ?"
_LATEST_N: Final = "SELECT max(n) FROM rounds WHERE item_id = ?"


@dataclass(frozen=True)
class Facts:
    """The store's side of the preconditions (interface: Preconditions 1 to 4)."""

    row: post.Row
    record: Record | None
    posted_review_id: str | None
    posted_by_automatic: bool
    approved_with_review: bool

    @property
    def already(self) -> bool:
        return self.approved_with_review or (
            self.record is not None and self.record.state == "approved"
        )


def _not_posted(message: str, state: str, cause: str | None = None) -> CliError:
    details: dict[str, Any] = {"state": state}
    if cause is not None:
        details["cause"] = cause
    return post.refuse("not_posted", message, **details)


def inspect(store: Store, round_id: str) -> Facts:
    """Preconditions 1 to 4 from the store. Raises the refusal that applies (nothing is written)."""
    row = post.Row.load(store, round_id)
    if row.item_state == "closed":
        raise post.refuse("item_closed", "the item is closed", state=row.state)
    latest = store.conn.execute(_LATEST_N, (row.item_id,)).fetchone()[0]
    extra = store.conn.execute(_ROUND_EXTRA, (round_id,)).fetchone()
    if row.item_state != "posted" or row.n != latest or row.state != "posted" or extra[1]:
        raise _not_posted(
            f"only the latest posted round of a posted item can be approved (this one is "
            f"{row.state})",
            row.state,
        )
    if row.post_intent is None:
        raise _not_posted("the posted revision is unavailable", row.state, "revision_unavailable")
    intent = row.intent()
    try:
        data = store.get_revision(round_id, intent.revision)
        if hashlib.sha256(data).hexdigest() != intent.revision_sha256:
            raise StoreCorrupt("the posted revision does not match the intent")
        event = json.loads(data.decode("utf-8")).get("event")
    except (RefNotFound, StoreCorrupt, ValueError, AttributeError, RecursionError):
        raise _not_posted(
            "the posted revision is unavailable", row.state, "revision_unavailable"
        ) from None
    if event == "request_changes":
        raise CliError(
            "usage",
            "the posted review asked for changes: review-watch never approves on top of it",
            reason="approve_conflicts_event",
        )
    if event != "comment":
        raise _not_posted("the posted revision is unavailable", row.state, "revision_unavailable")
    result = _json_or_none(extra[0])
    review_id = result.get("review_id") if isinstance(result, dict) else None
    return Facts(
        row=row,
        record=Record.load(store, round_id),
        posted_review_id=review_id if is_valid_id("review_id", review_id) else None,
        posted_by_automatic=intent.automatic,
        approved_with_review=intent.approve,
    )


def _json_or_none(raw: object) -> Any:
    try:
        return None if raw is None else json.loads(str(raw))
    except (ValueError, RecursionError):
        return None


# --- the attempt --------------------------------------------------------------------------------


class AlreadyApproved(Exception):
    """Under the lease the approval turned out to be done already (a second process finished it)."""

    def __init__(self, facts: Facts) -> None:
        super().__init__("already approved")
        self.facts = facts


@dataclass(frozen=True)
class ApprovalPlan:
    """One write: what the caller decided (and showed a human), and what the record must still
    be when the write starts."""

    round_id: str
    actor: str
    decision_ids: tuple[str, ...]
    plan_sha256: str
    head_sha: str
    base_ref: str
    expect_rev: int | None  # the record's rev as read, None when there was none
    posted_review_id: str | None = None  # for the audit record only


@dataclass(frozen=True)
class Done:
    """The end of an attempt: ``kind`` is ``approved``, ``not_approved`` or ``uncertain``."""

    kind: str
    reply: Reply
    record: Record
    warnings: tuple[str, ...] = ()


def _event_data(
    row: post.Row, before: str | None, after: str, reason: str, uncertain: bool
) -> dict:
    return {
        "item": row.item_id,
        "round": row.id,
        "pr": row.pr,
        "from": before,
        "to": after,
        "reason": reason,
        "uncertain": uncertain,
    }


class Approver:
    """Every write of an approval: one :meth:`attempt` per ``pr-comment approve`` write call."""

    def __init__(self, poster: Poster) -> None:
        self.poster = poster
        self.store = poster.store
        self.leases = poster.leases
        self.loaded = poster.loaded
        self.writer = poster.writer

    # -- calls ------------------------------------------------------------------------------

    def dry_run(self, row: post.Row, *, actor: str, head: str, base: str) -> Reply:
        """``pr-comment approve --dry-run`` for the plan (no state change, no lease)."""
        ensure_jobs_dir(self.poster.jobs)
        args = approve_args(row.pr, actor=actor, head=head, base=base)
        result = gateway.pr_comment(self.poster.cmd, args, cwd=self.poster.jobs)
        return post.parse_reply(
            result,
            dry=True,
            success=lambda doc: approve_success(
                doc, dry=True, plan=None, pr=row.pr, head=head, base=base
            ),
        )

    def mark_uncertain(self, round_id: str) -> bool:
        """An ``approving`` record found without a live holder is uncertain (its call may have
        landed): store the flag before anything else. False when the lease is held."""
        try:
            lease = self.leases.acquire(round_lease_name(round_id))
        except LeaseHeld:
            return False
        try:
            with self.store.transaction():
                rec = Record.load(self.store, round_id)
                if rec is None or rec.state != "approving" or rec.uncertain:
                    return True
                row = post.Row.load(self.store, round_id)
                self.leases.commit_approval(
                    round_id, expected_rev=rec.rev, values=rec.columns(uncertain=1), lease=lease
                )
                self._log(row, "approving", "approving", "uncertain", True)
            return True
        except CasLost:
            return False
        finally:
            self.leases.release(lease)

    def attempt(self, plan: ApprovalPlan, who: Who) -> Done:
        """One write call, from the compare-and-set that stores ``approving`` to the commit of
        its result. Raises :class:`RoundBusy` (20 ``round_busy``) for a held lease, a lost
        compare-and-set or a write that is too soon, and :class:`AlreadyApproved` when it is done
        meanwhile."""
        held = self.poster.hold(plan.round_id, state="posted")
        try:
            return self._attempt(plan, who, held)
        finally:
            held.close()

    def _attempt(self, plan: ApprovalPlan, who: Who, held: Any) -> Done:
        rec = self._start(plan, held)
        first = rec.attempts == 1
        attempt: audit.Attempt | None = None
        try:
            row = post.Row.load(self.store, plan.round_id)
            attempt = self.writer.attempt(
                action="approve",
                actor=plan.actor,
                target=row.pr,
                decision_id=list(plan.decision_ids) or None,
                inputs=self._audit_inputs(row, plan, who),
            )
            self.leases.ensure_held(held.lease)  # the last look before the child is spawned
            args = approve_args(
                row.pr, actor=plan.actor, head=plan.head_sha, base=plan.base_ref,
                plan=plan.plan_sha256, override=who.override,
            )  # fmt: skip
        except BaseException as error:
            self._abandon(plan, held, first, attempt, error)
            raise
        try:
            result = gateway.pr_comment(
                self.poster.cmd, args, cwd=self.poster.jobs, cancel=held.cancel, graceful=True
            )
        except BaseException:
            with contextlib.suppress(Exception):
                attempt.finish({"status": "failed", "exit_code": None})
            raise
        reply = post.parse_reply(
            result,
            dry=False,
            plan=plan.plan_sha256,
            success=lambda doc: approve_success(
                doc, dry=False, plan=plan.plan_sha256, pr=row.pr, head=plan.head_sha,
                base=plan.base_ref,
            ),
        )  # fmt: skip
        notes: list[str] = []
        try:
            attempt.finish(Poster._audit_result(reply))  # pyright: ignore[reportPrivateUsage]
        except (log.LogError, OSError):
            notes.append("audit_outcome_not_written")  # the call happened: carry on
        verdict = post.classify(reply, first_call=first)
        if held.cancel.is_set() or result.outcome is gateway.Outcome.CANCELLED:
            raise LeaseLost("the lease was lost during the call; its result is discarded")
        done = self._commit(plan, held, row, rec, reply, verdict)
        return Done(done.kind, done.reply, done.record, (*done.warnings, *notes))

    # -- the compare-and-set that stores the call --------------------------------------------

    def _start(self, plan: ApprovalPlan, held: Any) -> Record:
        store = self.store
        try:
            with store.transaction():
                facts = inspect(store, plan.round_id)  # the preconditions again, under the lease
                if facts.already:
                    raise AlreadyApproved(facts)
                row, rec = facts.row, facts.record
                if (row.head_sha, row.base_ref) != (plan.head_sha, plan.base_ref):
                    raise RoundBusy("the round's anchor changed", details={"state": "posted"})
                if (None if rec is None else rec.rev) != plan.expect_rev:
                    raise RoundBusy("the approval changed since it was read",
                                    details={"state": "posted"})  # fmt: skip
                now = store.now()
                common: dict[str, str | int | None] = {
                    "state": "approving",
                    "call_started_at": now,
                    "actor": plan.actor,
                    "plan_sha256": plan.plan_sha256,
                    "error": None,
                }
                if rec is None or rec.state == "not_approved":
                    values = {
                        **common, "uncertain": 0, "attempts": 1, "head_sha": plan.head_sha,
                        "base_ref": plan.base_ref, "result": None, "started_at": now,
                        "approved_at": None,
                    }  # fmt: skip
                    before = None if rec is None else rec.state
                else:
                    wait = rec.wait_left(now)
                    if wait > 0:
                        raise RoundBusy(
                            "the previous write may still be running",
                            details={"state": "posted", "wait_s": int(wait) + 1},
                        )
                    values = rec.columns(**common, uncertain=1, attempts=rec.attempts + 1)
                    before = rec.state
                self.leases.commit_approval(
                    plan.round_id, expected_rev=plan.expect_rev, values=values, lease=held.lease
                )
                self._log(row, before, "approving", "call_started", bool(values["uncertain"]))
                found = Record.load(store, plan.round_id)
                assert found is not None
                return found
        except CasLost as error:
            raise RoundBusy(
                "the round changed since it was read", details={"state": "posted"}
            ) from error

    def _log(
        self, row: post.Row, before: str | None, after: str, reason: str, uncertain: bool
    ) -> None:
        self.store.append_event(
            row.item_id, "approval_state", _event_data(row, before, after, reason, uncertain),
            round_id=row.id,
        )  # fmt: skip

    # -- audit ------------------------------------------------------------------------------

    def _audit_inputs(self, row: post.Row, plan: ApprovalPlan, who: Who) -> dict[str, Any]:
        inputs: dict[str, Any] = {
            "round": row.id,
            "head_sha": plan.head_sha,
            "plan_sha256": plan.plan_sha256,
            "config_sha256": self.loaded.sha256,
            "actor_source": who.actor_source,
            "stdin_tty": who.stdin_tty,
        }
        if who.override is not None:
            inputs["override_escalation"] = who.override
        if plan.posted_review_id is not None:
            inputs["posted_review_id"] = plan.posted_review_id
        return inputs

    # -- the commit of a result -------------------------------------------------------------

    def _commit(
        self, plan: ApprovalPlan, held: Any, row: post.Row, rec: Record, reply: Reply,
        verdict: Verdict,
    ) -> Done:  # fmt: skip
        store = self.store
        try:
            with store.transaction():
                cur = Record.load(store, plan.round_id)
                if cur is None or cur.rev != rec.rev or cur.state != "approving":
                    raise RoundBusy(
                        "the approval changed while the call ran", details={"state": "posted"}
                    )
                now = store.now()
                notes: tuple[str, ...] = ()
                if verdict.kind == "posted":
                    result = _result_doc(reply, verdict, plan.plan_sha256)
                    values: dict[str, str | int | None] = {
                        "state": "approved", "approved_at": now, "error": None,
                        "result": json.dumps(result),
                    }  # fmt: skip
                    reason = "landed"
                    notes = tuple(result["warnings"])
                elif verdict.kind == "back":
                    values = {
                        "state": "not_approved", "uncertain": 0, "result": None,
                        "error": json.dumps(post.post_error_doc(reply, now)),
                    }  # fmt: skip
                    reason = "refused"
                else:
                    # A call review-watch itself ended (timeout, output cap) may leave a write
                    # that lands later: the 630 s wait counts from the end of the call then.
                    killed = reply.outcome in (
                        gateway.Outcome.TIMEOUT, gateway.Outcome.OUTPUT_TOO_LARGE,
                    )  # fmt: skip
                    values = {
                        "uncertain": 1,
                        "error": json.dumps(post.post_error_doc(reply, now)),
                    }
                    if killed:
                        values["call_started_at"] = now
                    reason = "uncertain"
                self.leases.commit_approval(
                    plan.round_id,
                    expected_rev=cur.rev,
                    values=cur.columns(**values),
                    lease=held.lease,
                )
                after = str(values.get("state", "approving"))
                self._log(
                    row, "approving", after, reason,
                    bool(values.get("uncertain", cur.uncertain)),
                )  # fmt: skip
                found = Record.load(store, plan.round_id)
                assert found is not None
        except CasLost as error:
            raise RoundBusy(
                "the approval changed while the call ran", details={"state": "posted"}
            ) from error
        kind = {"posted": "approved", "back": "not_approved"}.get(verdict.kind, "uncertain")
        return Done(kind, reply, found, notes)

    def _abandon(
        self,
        plan: ApprovalPlan,
        held: Any,
        first: bool,
        attempt: audit.Attempt | None,
        error: BaseException,
    ) -> None:
        """The child was never spawned (a failure after the record was stored and before the
        call): the audit attempt, if one was opened, is finished as failed. A first attempt then
        goes to ``not_approved`` (nothing landed); a later one keeps its record and the wait. A
        lost lease writes nothing (the round is not ours any more)."""
        if attempt is not None:
            with contextlib.suppress(Exception):
                attempt.finish({"status": "failed", "exit_code": None})
        if not first or isinstance(error, LeaseLost):
            return
        with contextlib.suppress(StoreError):
            with self.store.transaction():
                cur = Record.load(self.store, plan.round_id)
                if cur is None or cur.state != "approving":
                    return
                row = post.Row.load(self.store, plan.round_id)
                reply = Reply(gateway.Outcome.NOT_FOUND, None)
                self.leases.commit_approval(
                    plan.round_id,
                    expected_rev=cur.rev,
                    values=cur.columns(
                        state="not_approved",
                        uncertain=0,
                        error=json.dumps(post.post_error_doc(reply, self.store.now())),
                    ),
                    lease=held.lease,
                )  # fmt: skip
                self._log(row, "approving", "not_approved", "refused", False)


def _result_doc(reply: Reply, verdict: Verdict, plan: str) -> dict[str, Any]:
    doc = reply.doc or {}
    warnings = [verdict.warning] if verdict.warning else list(doc.get("warnings", []))
    return {
        "review_id": doc.get("review_id"),
        "ids": list(doc.get("ids", [])),
        "already_posted": doc.get("already_posted"),
        "head_verified": doc.get("head_verified"),
        "plan_sha256": plan,
        "warnings": list(dict.fromkeys(warnings)),
    }


# --- the plan view ---------------------------------------------------------------------------


def _s(value: object) -> str:
    """Any value as one sanitized, untruncated string."""
    return sanitize_text(value if isinstance(value, str) else json.dumps(value), limit=None)


def _counts(meta: object) -> tuple[str, str]:
    """The stored verdict and severity counts as sanitized text (``unknown`` when not stored)."""
    verdict = meta.get("verdict") if isinstance(meta, dict) else None
    counts = meta.get("severity_counts") if isinstance(meta, dict) else None
    shown = (
        ", ".join(f"{_s(k)} {_s(v)}" for k, v in counts.items())
        if isinstance(counts, dict)
        else "unknown"
    )
    return (_s(verdict) if verdict is not None else "unknown"), shown


def plan_lines(
    doc: Mapping[str, Any],
    facts: Facts,
    *,
    actor: str,
    round_meta: object,
    drafted_head: str | None,
) -> list[str]:
    """The plan of a dry run as printable lines: what review-watch knows, then every string
    pr-comment will post in full and never truncated, sanitized, each with its byte count."""
    row = facts.row
    verdict, severity = _counts(round_meta)
    lines = [
        "approve: yes",
        f"{_s(row.pr)}  round {_s(row.id)}  actor: {_s(actor)}",
        f"head: {_s(row.head_sha)}  base: {_s(row.base_ref)}",
        f"posted review: {_s(facts.posted_review_id) if facts.posted_review_id else 'none'}"
        f"  posted_by: {'automatic' if facts.posted_by_automatic else 'human'}"
        + ("  (no human read the review before it landed)" if facts.posted_by_automatic else ""),
        f"edited: {'yes' if row.edited else 'no'}  reanchored: "
        + (f"yes (drafted at {_s(drafted_head)})" if row.reanchored else "no"),
        f"verdict: {verdict}  severity counts: {severity}",
        f"plan_sha256: {_s(doc.get('plan_sha256'))}",
    ]
    raw_plan = doc.get("plan")
    plan: Mapping[str, Any] = raw_plan if isinstance(raw_plan, dict) else {}
    bodies = plan.get("bodies")
    for body in bodies if isinstance(bodies, list) else []:
        if not isinstance(body, dict):
            continue
        lines.append(f"--- {_s(body.get('role'))} ({_s(body.get('bytes'))} bytes)")
        lines += ["  | " + _s(part) for part in str(body.get("text", "")).split("\n")]
    warns = doc.get("warnings")
    if isinstance(warns, list) and warns:
        lines.append("warnings: " + ", ".join(_s(w) for w in warns))
    return lines


# --- the command -----------------------------------------------------------------------------


def _live(ctx: Context, row: post.Row, head: str, base: str) -> None:
    """Precondition 5: one fresh ``forgectl show``. The PR must be readable and open, at the head
    and base the review was posted on. Records nothing (the round is terminal)."""
    read = discover.fetch_pr_read(ctx.config.settings.forgectl_cmd, row.pr, row.pr_id)
    if isinstance(read, discover.HostFailure):
        raise CliError(
            "failed",
            f"forgectl could not read the pull request ({read.code})",
            reason="lower_failed",
            lower_tool="forgectl",
            lower_code=read.code if _CODE.fullmatch(read.code) else None,
            retry_after=read.retry_after,
        )
    if read.state != "open":
        raise post.refuse("item_closed", f"the pull request is {read.state}", pr_state=read.state)
    if read.head_sha is None or read.base_ref is None:
        raise CliError(
            "failed",
            "forgectl reported no usable head or base for the pull request",
            reason="lower_contract_mismatch",
            lower_tool="forgectl",
        )
    if read.head_sha != head:
        raise post.refuse(
            "stale_head",
            "the head moved since the review was posted: a new head needs a new round (rerun)",
            state="posted", head_sha=read.head_sha,
        )  # fmt: skip
    if read.base_ref != base:
        raise post.refuse(
            "retargeted", "the base branch changed since the review was posted", state="posted"
        )


def _result(
    row: post.Row, record: Record | None, *, changed: bool, with_review: bool
) -> CommandResult:
    approval = None if with_review else (None if record is None else approval_doc(record))
    data = {
        "round": row.id,
        "approval": approval,
        "changed": changed,
        "approved_with_review": with_review,
    }
    if with_review:
        line = f"{row.id}: already approved (posted with its approval)"
    elif changed:
        line = f"{row.id}: approved"
        review_id = None if record is None or record.result is None else record.result["review_id"]
        if review_id:
            line += f" (review {_s(review_id)})"
        if record is not None and record.result is not None and record.result["already_posted"]:
            line += " - already approved on the host"
    else:
        line = f"{row.id}: already approved"
    lines = [line]
    if record is not None and record.result is not None:
        lines += [f"warning: {_s(w)}" for w in record.result["warnings"]]
        if record.result["head_verified"] is False:
            lines.append(HEAD_VERIFIED_FALSE)
    return CommandResult(data, lines)


def approval_doc(record: Record) -> dict[str, Any]:
    """The documented ``approval`` object of a record (no identity, no ``base_ref``)."""
    return {
        "state": record.state,
        "uncertain": record.uncertain,
        "attempts": record.attempts,
        "call_started_at": record.call_started_at,
        "actor": record.actor,
        "head_sha": record.head_sha,
        "plan_sha256": record.plan_sha256,
        "error": record.error,
        "result": record.result,
        "started_at": record.started_at,
        "approved_at": record.approved_at,
    }


def approve_command(ctx: Context) -> CommandResult:
    args = ctx.args
    post.check_override(ctx)
    with Store.open() as store:
        round_id = post.resolve_round(store, args.id)
        if not ctx.actor.startswith("human:"):
            raise CliError(
                "confirmation_required",
                "approve is human-only: run it on a terminal or pass --actor human:<name>",
                reason="human_required",
            )
        facts = inspect(store, round_id)
        row = facts.row
        if facts.already:
            return _result(row, facts.record, changed=False, with_review=facts.approved_with_review)
        head, base = row.head_sha, row.base_ref
        if head is None or _SHA40.fullmatch(head) is None:
            raise _not_posted("the round has no usable head", row.state, "head_unavailable")
        if base is None or not base_ref_supported(base):
            raise post.refuse(
                "base_ref_unsupported",
                "the base branch name is outside the characters review-watch passes to "
                "pr-comment; approve it with pr-comment directly",
                state=row.state,
            )  # fmt: skip
        poster = Poster(store, Leases(store), ctx.config)
        approver = Approver(poster)
        rec = facts.record
        if rec is not None and rec.state == "approving":
            held = poster.leases.inspect(round_lease_name(round_id))
            wait = rec.wait_left(store.now())
            busy = RoundBusy(
                "the round is being worked on or its last write may still be running",
                details={"state": "posted", "wait_s": int(wait) + 1 if wait > 0 else 0},
            )
            if held is not None and held.held:
                raise busy
            # Without a holder the call may have landed: store that before the wait can refuse.
            if not approver.mark_uncertain(round_id):
                raise RoundBusy("the round is being worked on", details={"state": "posted"})
            if wait > 0:
                raise busy
            rec = Record.load(store, round_id)
        _live(ctx, row, head, base)
        reply = approver.dry_run(row, actor=ctx.actor, head=head, base=base)
        if reply.doc is None:
            raise post.reply_error(reply, state=row.state)
        doc = reply.doc
        sha = str(doc["plan_sha256"])
        if args.expect_plan is not None and args.expect_plan != sha:
            raise post.refuse(
                "plan_changed", "the plan is not the one that was expected", plan_sha256=sha
            )
        lines = plan_lines(
            doc, facts, actor=ctx.actor, round_meta=_round_meta(store, round_id),
            drafted_head=_drafted_head(store, round_id),
        )  # fmt: skip
        if args.dry_run:
            return CommandResult(
                {
                    "dry_run": True,
                    "round": row.id,
                    "head_sha": head,
                    "plan": doc["plan"],
                    "plan_sha256": sha,
                },
                lines,
            )
        post.confirm(
            ctx, store.root, lines, always=False, prompt="Approve? [y/N] ",
            nothing="nothing was approved",
        )  # fmt: skip
        plan = ApprovalPlan(
            round_id=round_id, actor=ctx.actor, decision_ids=ctx.decision_ids, plan_sha256=sha,
            head_sha=head, base_ref=base, expect_rev=None if rec is None else rec.rev,
            posted_review_id=facts.posted_review_id,
        )  # fmt: skip
        try:
            done = approver.attempt(plan, post.who_of(ctx))
        except AlreadyApproved as already:
            return _result(
                row, already.facts.record, changed=False,
                with_review=already.facts.approved_with_review,
            )  # fmt: skip
        if done.kind != "approved":
            raise post.reply_error(done.reply, state=row.state)
        result = _result(row, done.record, changed=True, with_review=False)
        extra = [f"warning: {_s(w)}" for w in done.warnings if w not in result.lines]
        return CommandResult(result.data, [*result.lines, *extra])


def _round_meta(store: Store, round_id: str) -> object:
    found = store.conn.execute("SELECT meta FROM rounds WHERE id = ?", (round_id,)).fetchone()
    return _json_or_none(found[0]) if found is not None else None


def _drafted_head(store: Store, round_id: str) -> str | None:
    """The head the findings were drafted at (the first revision's anchor), for the plan view."""
    try:
        anchor = json.loads(store.get_revision(round_id, 1).decode("utf-8")).get("anchor")
    except (RefNotFound, StoreError, ValueError, AttributeError, RecursionError):
        return None
    head = anchor.get("head_sha") if isinstance(anchor, dict) else None
    return head if isinstance(head, str) and _SHA40.fullmatch(head) else None
