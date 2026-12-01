"""``accept``: the plan, the post intent and its recovery, re-anchoring and the pr-comment calls
(issue #31).

What lives here, in order:

* **pr-comment's answer** (:func:`parse_reply`, :func:`classify`, :func:`reply_error`): one
  ``pr-comment review`` call read strictly (an unknown shape, code or exit is *malformed*, which
  fails closed) and the one table of the interface (Post intent and recovery) as a pure function.
* **The intent** (:class:`Intent`): what a ``posting`` round stores before the call.
* **The attempt** (:class:`Poster`): everything that writes to a host. One attempt takes the
  round's lease, stores the intent (and ``attempts`` / ``call_started_at``) by a compare-and-set
  *before* the child is spawned, writes the audit pair, re-checks the lease, runs the call under a
  heartbeat whose loss kills the call's process group, and commits the result by the table.
* **The command** (:func:`accept_command`) and **the poll step** (:func:`poll_posting`).

Rules kept here (each has a test):

* The draft's text travels in a private file only (``--draft-file``); the argv and the
  environment hold ids, shas and flags. The file holds the stored revision's bytes, verified
  against the stored sha256 before and after writing.
* Exactly-once: a write starts only under the round's lease, after the intent is stored, and
  never less than 630 s after the previous write's start. Recovery re-runs the same command: the
  dedupe key (a function of the draft id) makes a landed review ``already_posted``.
* Fail closed: an answer that is not exactly what pr-comment documents leaves the round
  ``posting`` and uncertain, never ``posted`` and never back to ``drafted``.
* A human acts with ``human:<name>`` and no decision ids when completing an intent; an automatic
  retry keeps the intent's actor and ids and re-checks the gate records and the facts first.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shlex
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from . import audit, discover, gateway, hooks, log, outcomes, views
from .command import CommandResult, Context
from .config import LoadedConfig
from .errors import REFUSAL_REASONS, CliError, safe_line, usage_error
from .items import Items
from .launch import ensure_jobs_dir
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
from .readcmds import _finalize as finalize_round  # pyright: ignore[reportPrivateUsage]
from .rounds import Attention, IllegalRoundTransition, RoundBusy, Rounds
from .sanitize import is_valid_id, sanitize_text
from .store import (
    MAX_REVISION_BYTES,
    RefNotFound,
    Store,
    StoreCorrupt,
    StoreError,
    create_private_file,
)

WRITE_WAIT_SECONDS: Final = 630  # the call's 600 s timeout plus 30 s of margin
OVERRIDE_SCOPES: Final = ("pr-comment", "forgectl")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_SHA40: Final = re.compile(r"[0-9a-f]{40}")
_SHA64: Final = re.compile(r"[0-9a-f]{64}")
_ACTOR: Final = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
_FINDING_ID: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")
_WORD: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DRAFT_ID: Final = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_MAX_DECISION_IDS: Final = 16

# pr-comment's ``error.code`` per exit (docs: Exit codes of pr-comment v0.39.1). A pair that is
# not here is malformed. A test compares the union with ``defs.json#pr_comment_error_code``.
_CODES_BY_EXIT: Final[Mapping[int, frozenset[str]]] = {
    1: frozenset({"internal"}),
    2: frozenset(
        {
            "usage", "config_invalid", "invalid_pr", "invalid_draft", "invalid_text",
            "unsupported_draft_version", "draft_pr_mismatch", "approve_conflicts_event",
            "body_too_large",
        }
    ),
    10: frozenset({"not_found"}),
    11: frozenset({"vetoed"}),
    12: frozenset(
        {
            "tool_missing", "lower_contract_mismatch", "audit_unavailable", "audit_failed",
            "state_unsafe", "invalid_position", "outcome_unknown", "outcome_partial",
            "quick_action_ran", "approved_stale_head", "auth_required", "permission_denied",
            "rate_limited", "upstream_error", "network_error", "host_rejected",
            "unsupported_host_version", "wrong_host_response",
        }
    ),
    13: frozenset({"confirmation_required", "escalated"}),
    20: frozenset({"refused"}),
}  # fmt: skip
ERROR_CODES: Final = frozenset().union(*_CODES_BY_EXIT.values())
_RETRIES: Final = frozenset({"same_command", "new_key", "none"})
_WARNING: Final = re.compile(r"[a-z][a-z0-9_]*")  # the pinned review.json item pattern, no bound
_NOT_SENT: Final = frozenset({(False, "same_command")})
# The ``(landed, retry)`` pairs an exit 12 may carry per code (docs: Error envelope, the table of
# pr-comment v0.39.1). A pair the contract forbids is a malformed answer. The ``audit_failed`` and
# ``lower_contract_mismatch`` rows hold every pair of the table's "the write's own values".
_AFTER_WRITE: Final = frozenset(
    {(True, "none"), (False, "same_command"), (None, "same_command"), (False, "none"),
     (None, "none")}
)  # fmt: skip
PAIRS_BY_CODE: Final[Mapping[str, frozenset[tuple[bool | None, str]]]] = {
    **dict.fromkeys(
        (
            "tool_missing", "audit_unavailable", "state_unsafe", "invalid_position",
            "auth_required", "permission_denied", "rate_limited", "upstream_error",
            "network_error", "unsupported_host_version", "wrong_host_response",
        ),
        _NOT_SENT,
    ),
    "host_rejected": frozenset({(False, "same_command"), (False, "none")}),
    "lower_contract_mismatch": _AFTER_WRITE,
    "audit_failed": _AFTER_WRITE,
    "outcome_unknown": frozenset({(None, "same_command")}),
    "outcome_partial": frozenset(
        {(True, "same_command"), (False, "same_command"), (False, "new_key")}
    ),
    "quick_action_ran": frozenset({(True, "none")}),
    "approved_stale_head": frozenset({(True, "none")}),
}  # fmt: skip
# The warnings a ``post_failed`` attention can name (hooks.ATTENTION ``details.code``).
WARNING_CODES: Final = frozenset({"quick_action_ran", "approved_stale_head", "audit_failed"})


# --- pr-comment's answer ----------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    """One ``pr-comment review`` call, read strictly.

    ``started`` is false only when the program never ran (not found, spawn failure): nothing can
    have landed. ``doc`` is a validated success document (exit 0); ``code`` and the fields after
    it are a validated error envelope. ``malformed`` is an answer that does not follow the
    documented shapes (including a killed or timed-out call, whose answer is lost): the call
    may have landed, and nothing is known.
    """

    outcome: gateway.Outcome
    exit_code: int | None
    doc: Mapping[str, Any] | None = None
    code: str | None = None
    reason: str | None = None
    message: str | None = None
    landed: bool | None = None
    retry: str | None = None
    retry_after: float | None = None
    head_sha: str | None = None  # details.head_sha of a stale_head
    hook: str | None = None
    escalated_by: str | None = None
    decision_ids: tuple[str, ...] = ()
    malformed: bool = False

    @property
    def started(self) -> bool:
        return self.outcome not in (gateway.Outcome.NOT_FOUND, gateway.Outcome.SPAWN_FAILED)

    @property
    def ok(self) -> bool:
        return self.doc is not None


def _load_json(text: str) -> Any:
    def refuse(name: str) -> Any:
        raise ValueError(name)

    def finite(text: str) -> float:
        value = float(text)  # 1e999 is infinity: a malformed answer, as NaN and Infinity are
        if not math.isfinite(value):
            raise ValueError(text)
        return value

    try:
        return json.loads(text, parse_constant=refuse, parse_float=finite)
    except (ValueError, RecursionError):
        return None


def _is_int(value: object) -> bool:
    return type(value) is int


def _success_doc(doc: object, *, dry: bool, plan: str | None) -> Mapping[str, Any] | None:
    """The exit-0 document if it has the documented shape, else None."""
    if not isinstance(doc, dict) or doc.get("dry_run") is not dry:
        return None
    sha = doc.get("plan_sha256")
    if not isinstance(sha, str) or _SHA64.fullmatch(sha) is None:
        return None
    if plan is not None and sha != plan:
        return None
    if dry:
        body = doc.get("plan")
        if (
            not isinstance(body, dict)
            or body.get("plan_sha256") != sha
            or not isinstance(body.get("bodies"), list)
            or not all(
                isinstance(b, dict) and isinstance(b.get("text"), str) for b in body["bodies"]
            )
        ):
            return None
        return doc
    review_id = doc.get("review_id")
    if review_id is not None and not is_valid_id("review_id", review_id):
        return None
    inline, moved, warnings = doc.get("posted_inline"), doc.get("moved"), doc.get("warnings")
    if not (
        isinstance(inline, list)
        and all(isinstance(i, str) and _FINDING_ID.fullmatch(i) for i in inline)
        and isinstance(moved, list)
        and all(
            isinstance(m, dict)
            and isinstance(m.get("id"), str)
            and _FINDING_ID.fullmatch(m["id"])
            and isinstance(m.get("reason"), str)
            and _WORD.fullmatch(m["reason"])
            for m in moved
        )
        and isinstance(warnings, list)
        and all(isinstance(w, str) and _WARNING.fullmatch(w) for w in warnings)
        and (doc.get("already_posted") is None or type(doc["already_posted"]) is bool)
    ):
        return None
    return doc


def parse_reply(
    result: gateway.Result,
    *,
    dry: bool,
    plan: str | None = None,
    success: Callable[[object], Mapping[str, Any] | None] | None = None,
) -> Reply:
    """Read one call. ``plan`` (a write) is the plan hash the call was bound to: an answer for
    another plan is malformed. ``success`` reads the exit-0 document of another command (default:
    ``review``'s; ``approve`` passes its own, pinned to ``schemas/cli/approve.json``); everything
    else (the lost-answer rules, the error envelope and its pairs) is shared."""
    if result.outcome is not gateway.Outcome.EXITED:
        lost = result.outcome in (
            gateway.Outcome.TIMEOUT,
            gateway.Outcome.CANCELLED,
            gateway.Outcome.OUTPUT_TOO_LARGE,
        )
        return Reply(result.outcome, None, malformed=lost)  # the child ran: its answer is lost
    code = result.returncode
    if code == 0:
        loaded = _load_json(result.stdout)
        doc = _success_doc(loaded, dry=dry, plan=plan) if success is None else success(loaded)
        if doc is None:
            return Reply(result.outcome, 0, malformed=True)
        return Reply(result.outcome, 0, doc=doc)
    if code not in _CODES_BY_EXIT:
        return Reply(result.outcome, code, malformed=True)
    return _error_reply(result, code)


def _error_reply(result: gateway.Result, exit_code: int) -> Reply:
    bad = Reply(result.outcome, exit_code, malformed=True)
    envelope = _load_json(result.stdout)
    err = envelope.get("error") if isinstance(envelope, dict) else None
    if not isinstance(err, dict):
        return bad
    code, message, reason = err.get("code"), err.get("message"), err.get("reason")
    if not isinstance(code, str) or code not in _CODES_BY_EXIT[exit_code]:
        return bad
    if not isinstance(message, str):
        return bad
    if reason is not None and not (isinstance(reason, str) and _WORD.fullmatch(reason)):
        return bad
    landed, retry = err.get("landed"), err.get("retry")
    if not (landed is None or type(landed) is bool):
        return bad
    if retry is not None and not (isinstance(retry, str) and retry in _RETRIES):
        return bad
    if exit_code == 12 and ("landed" not in err or "retry" not in err or retry is None):
        return bad  # exit 12 always carries both (docs: Error envelope)
    if exit_code != 12 and (landed is not None or retry is not None):
        return bad
    if exit_code == 12 and (landed, retry) not in PAIRS_BY_CODE[code]:
        return bad  # a pair the pinned table forbids is not an answer to act on
    if exit_code == 20 and (reason is None or reason not in REFUSAL_REASONS):
        return bad
    details = err.get("details")
    head = details.get("head_sha") if isinstance(details, dict) else None
    ids = err.get("decision_ids")
    hook = err.get("hook")
    escalated_by = err.get("escalated_by")
    retry_after = err.get("retry_after")
    if isinstance(retry_after, int) and not isinstance(retry_after, bool):
        try:
            retry_after = float(retry_after)
        except OverflowError:
            return bad
    return Reply(
        result.outcome,
        exit_code,
        code=code,
        reason=reason,
        message=message,
        landed=landed,
        retry=retry,
        retry_after=retry_after if isinstance(retry_after, float) else None,
        head_sha=head if isinstance(head, str) and _SHA40.fullmatch(head) else None,
        hook=hook if isinstance(hook, str) else None,
        escalated_by=escalated_by if escalated_by in ("pr-comment", "forgectl") else None,
        decision_ids=tuple(i for i in ids if is_valid_id("decision_id", i))
        if isinstance(ids, list)
        else (),
    )


@dataclass(frozen=True)
class Verdict:
    """What a write's answer does to the round (interface: the table of Post intent and
    recovery). ``kind``: ``posted``, ``back`` (to ``drafted``, or ``stale`` with ``stale``) or
    ``stays`` (``posting``, uncertain)."""

    kind: str
    warning: str | None = None
    stale: str | None = None
    closure_check: bool = False


def classify(reply: Reply, *, first_call: bool) -> Verdict:
    """The table. ``first_call``: the intent's first call (``attempts`` is 1) and the process
    that made it saw the answer itself; any other answer can only end the round ``posted``."""
    if reply.ok:
        return Verdict("posted")
    if not reply.started:
        # pr-comment never ran: nothing of this call can have landed.
        return Verdict("back") if first_call else Verdict("stays")
    if reply.malformed or reply.code is None:
        return Verdict("stays")
    if reply.exit_code == 12 and reply.landed is True and reply.retry == "none":
        return Verdict("posted", warning=reply.code)
    closure = reply.exit_code == 10 or reply.reason == "not_open"
    if first_call and (
        reply.exit_code in (2, 20)
        or (reply.exit_code == 12 and reply.landed is False and reply.retry == "same_command")
    ):
        stale = {"stale_head": "stale_head", "stale_base": "retargeted"}.get(reply.reason or "")
        return Verdict("back", stale=stale, closure_check=closure)
    return Verdict("stays", closure_check=closure)


def post_error_doc(reply: Reply, now: str) -> dict[str, Any]:
    """The stored ``post_error`` of a failed call (``defs.json#post_error``)."""
    if reply.code is None:
        # No usable answer (killed, timed out, off-contract, never started).
        code = "tool_missing" if not reply.started else "outcome_unknown"
        return {
            "exit_code": reply.exit_code,
            "code": code,
            "reason": None,
            "landed": False if not reply.started else None,
            "retry": "same_command" if not reply.started else None,
            "at": now,
        }
    return {
        "exit_code": reply.exit_code,
        "code": reply.code,
        "reason": reply.reason,
        "landed": reply.landed,
        "retry": reply.retry,
        "at": now,
    }


def reply_error(reply: Reply, *, state: str | None = None) -> CliError:
    """The CLI error of a pr-comment call that did not post: every exit passes through with its
    fields (docs: Error envelope)."""
    details = {"state": state} if state is not None else {}
    if reply.head_sha is not None:
        details["head_sha"] = reply.head_sha
    if reply.code is None:
        if not reply.started:
            return CliError(
                "tool_missing",
                "pr-comment is not installed or not on PATH",
                reason="tool_missing",
                details={"tool": "pr-comment", **details},
            )
        if reply.malformed and reply.exit_code is not None:
            return CliError(
                "failed",
                "pr-comment's answer does not follow its contract; the outcome is unknown",
                reason="lower_contract_mismatch",
                lower_tool="pr-comment",
                details=details,
            )
        return CliError(
            "failed",
            f"pr-comment {reply.outcome.value}; the outcome is unknown",
            reason="lower_failed",
            lower_tool="pr-comment",
            lower_code=reply.outcome.value,
            details=details,
        )
    common: dict[str, Any] = {
        "lower_tool": "pr-comment",
        "lower_code": reply.code,
        "lower_reason": reply.reason,
        "details": details or None,
    }
    text = f"pr-comment: {reply.code}" + (f" ({reply.reason})" if reply.reason else "")
    if reply.message:
        text = f"{text}: {safe_line(reply.message, 300)}"
    exit_code = reply.exit_code
    if exit_code == 20:
        return CliError("refused", text, reason=reply.reason, **common)
    if exit_code == 2:
        why = reply.code if reply.code in ("approve_conflicts_event", "invalid_draft") else "usage"
        return CliError("usage", text, reason=why, **common)
    if exit_code == 10:
        return CliError("not_found", text, **common)
    if exit_code == 11:
        return CliError("vetoed", text, hook=reply.hook, decision_ids=list(reply.decision_ids),
                        **common)  # fmt: skip
    if exit_code == 13:
        if reply.code == "escalated":
            return CliError("escalated", text, escalated_by=reply.escalated_by, hook=reply.hook,
                            **common)  # fmt: skip
        return CliError("confirmation_required", text, reason="confirmation_required", **common)
    if exit_code == 1:
        return CliError("internal", text, **common)
    return CliError(
        "failed",
        text,
        reason="lower_contract_mismatch" if reply.code == "lower_contract_mismatch"
        else "lower_failed",
        landed=reply.landed,
        retry=reply.retry,
        retry_after=reply.retry_after,
        **common,
    )  # fmt: skip


# --- the intent -------------------------------------------------------------------------------


def _ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, _TS_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


@dataclass(frozen=True)
class Intent:
    """A ``posting`` round's ``post_intent`` (``defs.json#post_intent``)."""

    revision: int
    revision_sha256: str
    approve: bool
    reanchor_to: str | None
    actor: str
    decision_ids: tuple[str, ...]
    plan_sha256: str | None
    automatic: bool
    uncertain: bool
    attempts: int
    call_started_at: str
    started_at: str

    KEYS = frozenset(
        {
            "revision", "revision_sha256", "approve", "reanchor_to", "actor", "decision_ids",
            "plan_sha256", "automatic", "uncertain", "attempts", "call_started_at", "started_at",
        }
    )  # fmt: skip

    @classmethod
    def parse(cls, raw: object) -> Intent:
        """The stored intent; anything off-schema is ``store_corrupt`` (never guessed)."""
        try:
            doc = json.loads(str(raw)) if raw is not None else None
        except (ValueError, RecursionError):
            doc = None
        if not isinstance(doc, dict) or set(doc) != cls.KEYS:
            raise StoreCorrupt("the stored post intent is not a post intent")
        ids = doc["decision_ids"]
        ok = (
            _is_int(doc["revision"]) and doc["revision"] >= 1
            and isinstance(doc["revision_sha256"], str) and _SHA64.fullmatch(doc["revision_sha256"])
            and type(doc["approve"]) is bool and type(doc["automatic"]) is bool
            and type(doc["uncertain"]) is bool
            and (doc["reanchor_to"] is None or (isinstance(doc["reanchor_to"], str)
                                                and _SHA40.fullmatch(doc["reanchor_to"])))
            and isinstance(doc["actor"], str) and _ACTOR.fullmatch(doc["actor"])
            and isinstance(ids, list) and len(ids) <= _MAX_DECISION_IDS
            and all(is_valid_id("decision_id", i) for i in ids)
            and (doc["plan_sha256"] is None or (isinstance(doc["plan_sha256"], str)
                                                and _SHA64.fullmatch(doc["plan_sha256"])))
            and _is_int(doc["attempts"]) and doc["attempts"] >= 1
            and _ts(doc["call_started_at"]) is not None and _ts(doc["started_at"]) is not None
        )  # fmt: skip
        if not ok:
            raise StoreCorrupt("the stored post intent is not a post intent")
        return cls(
            revision=doc["revision"],
            revision_sha256=doc["revision_sha256"],
            approve=doc["approve"],
            reanchor_to=doc["reanchor_to"],
            actor=doc["actor"],
            decision_ids=tuple(ids),
            plan_sha256=doc["plan_sha256"],
            automatic=doc["automatic"],
            uncertain=doc["uncertain"],
            attempts=doc["attempts"],
            call_started_at=doc["call_started_at"],
            started_at=doc["started_at"],
        )

    def doc(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "revision_sha256": self.revision_sha256,
            "approve": self.approve,
            "reanchor_to": self.reanchor_to,
            "actor": self.actor,
            "decision_ids": list(self.decision_ids),
            "plan_sha256": self.plan_sha256,
            "automatic": self.automatic,
            "uncertain": self.uncertain,
            "attempts": self.attempts,
            "call_started_at": self.call_started_at,
            "started_at": self.started_at,
        }

    def text(self) -> str:
        return json.dumps(self.doc(), separators=(",", ":"))

    def wait_left(self, now: str) -> float:
        """Seconds until a new write may start (0 when it may), from ``call_started_at``."""
        started, current = _ts(self.call_started_at), _ts(now)
        if started is None or current is None:
            return float(WRITE_WAIT_SECONDS)  # a damaged stamp waits the full time
        return max(0.0, (started + timedelta(seconds=WRITE_WAIT_SECONDS) - current).total_seconds())


# --- the round as the commands read it --------------------------------------------------------

_ROW: Final = (
    "SELECT r.id, r.item_id, r.n, r.state, r.rev, r.head_sha, r.base_ref, r.revision, r.edited,"
    " r.reanchored, r.stale_reason, r.stale_head_sha, r.draft_id, r.tier, r.post_intent,"
    " r.post_error, r.gate_records, i.pr, i.pr_id, i.repo, i.state FROM rounds r"
    " JOIN items i ON i.id = r.item_id WHERE r.id = ?"
)


@dataclass(frozen=True)
class Row:
    id: str
    item_id: str
    n: int
    state: str
    rev: int
    head_sha: str | None
    base_ref: str | None
    revision: int | None
    edited: bool
    reanchored: bool
    stale_reason: str | None
    stale_head_sha: str | None
    draft_id: str | None
    tier: int | None
    post_intent: str | None
    post_error: str | None
    gate_records: str | None
    pr: str
    pr_id: str
    repo: str
    item_state: str

    @classmethod
    def load(cls, store: Store, round_id: str) -> Row:
        found = store.conn.execute(_ROW, (round_id,)).fetchone()
        if found is None:
            raise RefNotFound(f"no round {round_id}")
        values = list(found)
        values[8], values[9] = bool(values[8]), bool(values[9])
        return cls(*values)

    def intent(self) -> Intent:
        return Intent.parse(self.post_intent)

    def error(self) -> dict[str, Any] | None:
        if self.post_error is None:
            return None
        try:
            doc = json.loads(self.post_error)
        except (ValueError, RecursionError):
            raise StoreCorrupt("the stored post error is not JSON") from None
        if not isinstance(doc, dict):
            raise StoreCorrupt("the stored post error is not an object")
        return doc


@dataclass(frozen=True)
class Revisions:
    n: int
    sha256: str
    data: bytes


def _latest_revision(store: Store, round_id: str, n: int | None = None) -> Revisions:
    revs = store.list_revisions(round_id)
    if not revs:
        raise CliError("refused", "the round has no draft", reason="not_drafted")
    chosen = revs[-1] if n is None else next((r for r in revs if r.n == n), None)
    if chosen is None:
        raise RefNotFound(f"no revision {n} of round {round_id}")
    return Revisions(chosen.n, chosen.sha256, store.get_revision(round_id, chosen.n))


def latest_revision(store: Store, round_id: str, n: int | None = None) -> Revisions:
    """The stored revision ``n`` (the latest by default) with its bytes and sha256."""
    return _latest_revision(store, round_id, n)


@contextlib.contextmanager
def _draft_file(root: Path, data: bytes, sha256: str) -> Iterator[Path]:
    """A private file holding exactly the stored revision (checked before and after writing);
    removed afterwards. The draft's text is never in argv or env."""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise StoreCorrupt("the revision does not match its stored hash")
    fd, path = create_private_file(root, prefix="post-", suffix=".json")
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        if hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
            raise StoreCorrupt("the revision file does not hold the stored bytes")
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


# --- argv -------------------------------------------------------------------------------------


def review_args(
    pr: str,
    draft_file: Path,
    *,
    actor: str,
    expected_head: str,
    approve: bool = False,
    reanchor_to: str | None = None,
    decision_ids: Sequence[str] = (),
    plan: str | None = None,
    override: str | None = None,
) -> list[str]:
    """The argv of the dry run (``plan`` None) or the post, exactly as the interface spells it
    (Post intent and recovery). Values are validated here, so no caller can slip an option or a
    path into it; ``--decision-id`` is only ever ``--decision-id=<id>``."""
    if not (_ACTOR.fullmatch(actor) and _SHA40.fullmatch(expected_head)):
        raise ValueError("bad actor or head")
    if reanchor_to is not None and not _SHA40.fullmatch(reanchor_to):
        raise ValueError("bad re-anchor target")
    if plan is not None and not _SHA64.fullmatch(plan):
        raise ValueError("bad plan hash")
    if len(decision_ids) > _MAX_DECISION_IDS or not all(
        is_valid_id("decision_id", i) for i in decision_ids
    ):
        raise ValueError("bad decision ids")
    if override is not None and override not in OVERRIDE_SCOPES:
        raise ValueError("bad override scope")
    if not draft_file.is_absolute():
        raise ValueError("the draft file must be absolute")
    args = ["review", pr, "--draft-file", str(draft_file)]
    if plan is None:
        args.append("--dry-run")
    if reanchor_to is not None:
        args += ["--reanchor-to", reanchor_to]
    if approve:
        args.append("--approve")
    args += ["--actor", actor, *(f"--decision-id={d}" for d in decision_ids)]
    args += ["--expected-head", expected_head]
    if plan is not None:
        args += ["--yes", "--expect-plan", plan]
        if override is not None:
            args.append(f"--override-escalation={override}")
    args.append("--json")
    return args


# --- the plan view ----------------------------------------------------------------------------


def _s(value: object) -> str:
    """Any value as one sanitized, untruncated string."""
    return sanitize_text(value if isinstance(value, str) else json.dumps(value), limit=None)


def _unanchored_id(entry: Mapping[str, Any]) -> object:
    """The finding id of a ``reanchored_draft.unanchored`` entry: ``{finding: {id}, head_sha,
    reason}`` (a damaged entry has no id: None)."""
    finding = entry.get("finding")
    return finding.get("id") if isinstance(finding, dict) else None


def plan_lines(
    doc: Mapping[str, Any], *, round_id: str, approve: bool, origin: str, actor: str, head: str,
    reanchor_to: str | None,
) -> list[str]:  # fmt: skip
    """The plan of a dry run as printable lines: every string that will be posted in full and
    never truncated, sanitized (control and bidirectional characters are visible marks), each
    with its byte count (interface: Untrusted text). The first line states ``approve`` and the
    ``origin``."""
    raw_plan = doc.get("plan")
    plan: Mapping[str, Any] = raw_plan if isinstance(raw_plan, dict) else {}
    lines = [
        f"approve: {'yes' if approve else 'no'}  origin: "
        f"{'automatic intent' if origin == 'automatic_intent' else 'human'}",
        f"round {round_id}  {_s(doc.get('pr'))}  event: {_s(doc.get('event'))}  actor: {_s(actor)}",
        f"head: {_s(head)}" + (f"  re-anchored to: {_s(reanchor_to)}" if reanchor_to else ""),
        f"plan_sha256: {_s(doc.get('plan_sha256'))}",
    ]
    comments, bodies = plan.get("inline_comments"), plan.get("bodies")
    inline = {
        str(c.get("role")): c
        for c in (comments if isinstance(comments, list) else [])
        if isinstance(c, dict)
    }
    for body in bodies if isinstance(bodies, list) else []:
        if not isinstance(body, dict):
            continue
        role = str(body.get("role"))
        where = ""
        spot = inline.get(role)
        if spot is not None:
            where = f"  at {_s(spot.get('path'))}:{_s(spot.get('line'))} ({_s(spot.get('side'))})"
        lines.append(f"--- {_s(role)} ({_s(body.get('bytes'))} bytes){where}")
        lines += ["  | " + _s(part) for part in str(body.get("text", "")).split("\n")]
    for key, label in (
        ("moved", "moved findings"),
        ("suggestions_degraded", "suggestions degraded"),
    ):
        items = doc.get(key)
        if isinstance(items, list) and items:
            lines.append(
                f"{label}: "
                + ", ".join(
                    f"{_s(i.get('id'))} ({_s(i.get('reason'))})"
                    for i in items
                    if isinstance(i, dict)
                )
            )
    anchored = doc.get("reanchored_draft")
    if isinstance(anchored, dict) and isinstance(anchored.get("unanchored"), list):
        unanchored = anchored["unanchored"]
        if unanchored:
            lines.append(
                "unanchored findings: "
                + ", ".join(
                    f"{_s(_unanchored_id(u))} ({_s(u.get('reason'))})"
                    for u in unanchored
                    if isinstance(u, dict)
                )
            )
    mentions = doc.get("mentions_neutralized")
    lines.append(
        f"neutralized: {_s(doc.get('neutralized_lines', 0))} line(s), "
        f"{_s(doc.get('markers_removed', 0))} marker(s), "
        f"{len(mentions) if isinstance(mentions, list) else 0} mention(s)"
        + (f" ({', '.join(_s(m) for m in mentions)})" if isinstance(mentions, list) and mentions
           else "")
    )  # fmt: skip
    warns = doc.get("warnings")
    if isinstance(warns, list) and warns:
        lines.append("warnings: " + ", ".join(_s(w) for w in warns))
    return lines


# --- the attempt ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Who:
    """How the caller acts, for the audit record."""

    actor_source: str  # flag | tty | default
    stdin_tty: bool
    override: str | None = None


@dataclass(frozen=True)
class Plan:
    """One write: what the caller decided (and showed a human), and what the round must still be
    when the write starts."""

    round_id: str
    mode: str  # new | resume | retry
    approve: bool
    reanchor_to: str | None
    actor: str
    decision_ids: tuple[str, ...]
    automatic: bool
    plan_sha256: str
    expected_head: str
    expect_state: str
    expect_revision: int  # the revision the plan was computed on (new) or the intent's (resume)
    expect_revision_sha256: str
    expect_head_sha: str | None
    expect_base_ref: str | None
    # A drafted round whose head moved and which is re-anchored: marked stale in the same
    # compare-and-set that enters ``posting``.
    mark_stale: str | None = None
    intent_decision_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Done:
    """The end of an attempt. ``verdict``/``reply`` say what happened; ``post`` is the stored
    result of a ``posted`` round, ``warnings`` housekeeping that failed after the call."""

    verdict: Verdict
    reply: Reply
    post: dict[str, Any] | None = None
    reanchored: bool = False
    warnings: tuple[str, ...] = ()


class _Held:
    def __init__(self, lease: Lease, beat: Heartbeat, leases: Leases, cancel: threading.Event):
        self.lease, self.beat, self.cancel, self._leases = lease, beat, cancel, leases

    def close(self) -> None:
        self.beat.stop()  # before release: a stopped heartbeat never reports a loss
        self._leases.release(self.lease)


class Poster:
    """Every write of a post: one :meth:`attempt` per ``pr-comment review`` write call."""

    def __init__(
        self,
        store: Store,
        leases: Leases,
        loaded: LoadedConfig,
        *,
        writer: audit.AuditWriter | None = None,
        heartbeat_interval: float | None = None,
    ) -> None:
        self.store = store
        self.leases = leases
        self.loaded = loaded
        self.items = Items(store)
        self.rounds = Rounds(store, leases, self.items)
        self.writer = writer or audit.AuditWriter(store.root)
        self._interval = heartbeat_interval
        self.cmd = tuple(loaded.settings.pr_comment_cmd)
        self.jobs = store.root / "jobs"

    # -- calls ------------------------------------------------------------------------------

    def dry_run(
        self,
        row: Row,
        rev: Revisions,
        *,
        actor: str,
        expected_head: str,
        approve: bool,
        reanchor_to: str | None,
        decision_ids: Sequence[str],
    ) -> Reply:
        """``pr-comment review --dry-run`` for a plan (no state change, no lease)."""
        ensure_jobs_dir(self.jobs)
        with _draft_file(self.store.root, rev.data, rev.sha256) as path:
            args = review_args(
                row.pr,
                path,
                actor=actor,
                expected_head=expected_head,
                approve=approve,
                reanchor_to=reanchor_to,
                decision_ids=decision_ids,
            )
            result = gateway.pr_comment(self.cmd, args, cwd=self.jobs)
        return parse_reply(result, dry=True)

    def _hold(self, round_id: str) -> _Held:
        return self.hold(round_id, state="posting")

    def hold(self, round_id: str, *, state: str) -> _Held:
        """The round's lease with its heartbeat (never waited for: ``round_busy`` when held).
        ``state`` is only what the refusal reports (``posting`` for a post, ``posted`` for an
        approval)."""
        try:
            lease = self.leases.acquire(round_lease_name(round_id))
        except LeaseHeld as error:
            raise RoundBusy("the round is being worked on", details={"state": state}) from error
        root, leases = self.store.root, self.leases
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

    def attempt(self, plan: Plan, who: Who, outer_cancel: threading.Event | None = None) -> Done:
        """One write call, from the compare-and-set that stores its intent to the commit of its
        result. Raises :class:`RoundBusy` (20 ``round_busy``) for a held lease, a lost
        compare-and-set or a write that is too soon; ``revision_changed`` or ``stale_head`` when
        the round is no longer what the caller saw."""
        held = self._hold(plan.round_id)
        done = threading.Event()
        if outer_cancel is not None:  # the caller's cancel (a lost poll lease) kills the write too

            def relay() -> None:
                while not done.is_set():
                    if outer_cancel.wait(0.05):
                        held.cancel.set()
                        return

            threading.Thread(target=relay, name="post-cancel", daemon=True).start()
        try:
            return self._attempt(plan, who, held)
        finally:
            done.set()
            held.close()

    def _attempt(self, plan: Plan, who: Who, held: _Held) -> Done:
        store = self.store
        intent = self._start(plan, held)
        first = intent.attempts == 1
        # Everything from here to the spawn can fail without the child having run: the intent is
        # stored, so every such failure goes through ``_abandon`` (never a stranded ``posting``).
        stack = contextlib.ExitStack()
        attempt: audit.Attempt | None = None
        try:
            rev = _latest_revision(store, plan.round_id, intent.revision)
            if rev.sha256 != intent.revision_sha256:
                raise CliError("refused", "the revision changed", reason="revision_changed")
            row = Row.load(store, plan.round_id)
            attempt = self.writer.attempt(
                action="auto_post" if plan.automatic else "accept",
                actor=plan.actor,
                target=row.pr,
                decision_id=list(plan.decision_ids) or None,
                inputs=self._audit_inputs(row, plan, who, rev),
            )
            self.leases.ensure_held(held.lease)  # the last look before the child is spawned
            path = stack.enter_context(_draft_file(store.root, rev.data, rev.sha256))
            args = review_args(
                row.pr, path, actor=plan.actor, expected_head=plan.expected_head,
                approve=plan.approve, reanchor_to=plan.reanchor_to,
                decision_ids=plan.decision_ids, plan=plan.plan_sha256, override=who.override,
            )  # fmt: skip
        except BaseException as error:
            stack.close()
            self._abandon(plan, held, first, attempt, error)
            raise
        with stack:
            try:
                result = gateway.pr_comment(
                    self.cmd, args, cwd=self.jobs, cancel=held.cancel, graceful=True
                )
            except BaseException:
                with contextlib.suppress(Exception):
                    attempt.finish({"status": "failed", "exit_code": None})
                raise
        reply = parse_reply(result, dry=False, plan=plan.plan_sha256)
        warnings: list[str] = []
        try:
            attempt.finish(self._audit_result(reply))
        except (log.LogError, OSError):
            warnings.append("audit_outcome_not_written")  # the call happened: carry on
        verdict = classify(reply, first_call=first)
        if held.cancel.is_set() or result.outcome is gateway.Outcome.CANCELLED:
            raise LeaseLost("the lease was lost during the call; its result is discarded")
        done = self._commit(plan, held, row, intent, reply, verdict)
        return replace(done, warnings=(*done.warnings, *warnings))

    # -- the compare-and-set that stores the intent ------------------------------------------

    def _start(self, plan: Plan, held: _Held) -> Intent:
        store = self.store
        try:
            with store.transaction():
                row = Row.load(store, plan.round_id)
                self._expect(row, plan)
                now = store.now()
                if plan.mode == "new":
                    intent = Intent(
                        revision=plan.expect_revision,
                        revision_sha256=plan.expect_revision_sha256,
                        approve=plan.approve,
                        reanchor_to=plan.reanchor_to,
                        actor=plan.actor,
                        decision_ids=plan.decision_ids,
                        plan_sha256=plan.plan_sha256,
                        automatic=plan.automatic,
                        uncertain=False,
                        attempts=1,
                        call_started_at=now,
                        started_at=now,
                    )
                    if plan.mark_stale is not None:
                        # transient: the same compare-and-set chain ends in ``posting``, so the
                        # ``stale`` attention is only sent if the round really ends stale
                        self._mark_stale(
                            row, plan.mark_stale, held.lease, plan.reanchor_to, notify=False
                        )
                        row = Row.load(store, plan.round_id)
                    cause = "post_started" if row.state == "drafted" else "reanchored"
                    self.rounds.transition(
                        plan.round_id, "posting", cause, expect_state=row.state,
                        expect_rev=row.rev,
                        updates={"post_intent": intent.text(), "post_error": None},
                        lease=held.lease,
                    )  # fmt: skip
                    return intent
                old = row.intent()
                wait = old.wait_left(now)
                if wait > 0:
                    raise RoundBusy(
                        "the previous write may still be running",
                        details={"state": "posting", "wait_s": int(wait) + 1},
                    )
                if old.revision != plan.expect_revision or (
                    old.revision_sha256 != plan.expect_revision_sha256
                ):
                    raise CliError("refused", "the revision changed", reason="revision_changed")
                intent = replace(
                    old,
                    reanchor_to=plan.reanchor_to,
                    actor=plan.actor,
                    decision_ids=plan.decision_ids,
                    plan_sha256=plan.plan_sha256,
                    automatic=plan.automatic,
                    uncertain=True,
                    attempts=old.attempts + 1,
                    call_started_at=now,
                )
                self.leases.commit_round(
                    plan.round_id, expected_rev=row.rev, expected_state="posting",
                    updates={"post_intent": intent.text(), "post_error": None}, lease=held.lease,
                )  # fmt: skip
                return intent
        except (CasLost, IllegalRoundTransition) as error:
            raise RoundBusy(
                "the round changed since it was read", details={"state": _state(store, plan)}
            ) from error

    def _expect(self, row: Row, plan: Plan) -> None:
        """The round must still be what the caller decided on (state, revision, anchor)."""
        if row.state != plan.expect_state:
            raise RoundBusy(f"the round is {row.state} now", details={"state": row.state})
        if plan.mode == "new":
            if row.revision != plan.expect_revision:
                raise CliError(
                    "refused",
                    "the draft changed since the plan was made; run accept again",
                    reason="revision_changed",
                    details={"revision": row.revision},
                )
            if (row.head_sha, row.base_ref) != (plan.expect_head_sha, plan.expect_base_ref):
                raise RoundBusy("the round's anchor changed", details={"state": row.state})

    def _mark_stale(
        self, row: Row, reason: str, lease: Lease, head: str | None = None, *, notify: bool = True
    ) -> None:
        cause = "head_moved" if reason == "stale_head" else "base_moved"
        self.rounds.transition(
            row.id, "stale", cause, expect_state="drafted", expect_rev=row.rev,
            updates={"stale_reason": reason, "stale_head_sha": head}, lease=lease,
        )  # fmt: skip
        if notify:
            enqueue_stale_once(self.store, row.id, reason)

    def mark_stale(self, row: Row, reason: str, head: str | None) -> None:
        """A drafted round whose live head or base moved becomes ``stale`` (best effort: a held
        lease or a lost compare-and-set leaves it to the poll's staleness step)."""
        try:
            lease = self.leases.acquire(round_lease_name(row.id))
        except LeaseHeld:
            return
        try:
            with contextlib.suppress(CasLost, IllegalRoundTransition, StoreError):
                self._mark_stale(Row.load(self.store, row.id), reason, lease, head)
        finally:
            self.leases.release(lease)

    def mark_uncertain(self, round_id: str) -> bool:
        """A ``posting`` round found without a live holder is uncertain (its call may have
        landed): store the flag before anything else. False when the lease is held."""
        try:
            lease = self.leases.acquire(round_lease_name(round_id))
        except LeaseHeld:
            return False
        try:
            with self.store.transaction():
                row = Row.load(self.store, round_id)
                if row.state != "posting":
                    return True
                intent = row.intent()
                if not intent.uncertain:
                    self.leases.commit_round(
                        round_id, expected_rev=row.rev, expected_state="posting",
                        updates={"post_intent": replace(intent, uncertain=True).text()},
                        lease=lease,
                    )  # fmt: skip
            return True
        except CasLost:
            return False
        finally:
            self.leases.release(lease)

    def _abandon(
        self,
        plan: Plan,
        held: _Held,
        first: bool,
        attempt: audit.Attempt | None,
        error: BaseException,
    ) -> None:
        """The child was never spawned (a failure after the intent was stored and before the
        call): the audit attempt, if one was opened, is finished as failed. A first attempt then
        goes back (nothing landed); a later one keeps its intent and the wait. A lost lease writes
        no state (the round is not ours any more)."""
        if attempt is not None:
            with contextlib.suppress(Exception):
                attempt.finish({"status": "failed", "exit_code": None})
        if not first or isinstance(error, LeaseLost):
            return
        with contextlib.suppress(StoreError):
            row = Row.load(self.store, plan.round_id)
            if row.state == "posting":
                to, cause = (
                    ("stale", "post_refused_stale")
                    if plan.mark_stale or (plan.expect_state == "stale")
                    else ("drafted", "post_refused")
                )
                updates: dict[str, str | int | None] = {}
                if to == "stale":
                    updates["stale_reason"] = "stale_head"
                self.rounds.transition(
                    row.id, to, cause, expect_state="posting", expect_rev=row.rev,
                    updates=updates, lease=held.lease,
                )  # fmt: skip
                if to == "stale":  # the round really is stale now (the start did not notify)
                    with contextlib.suppress(StoreError):
                        enqueue_stale_once(self.store, row.id, "stale_head")

    # -- audit ------------------------------------------------------------------------------

    def _audit_inputs(self, row: Row, plan: Plan, who: Who, rev: Revisions) -> dict[str, Any]:
        inputs: dict[str, Any] = {
            "head_sha": plan.expected_head,
            "draft_sha256": rev.sha256,
            "config_sha256": self.loaded.sha256,
            "plan_sha256": plan.plan_sha256,
            "round": row.id,
            "actor_source": who.actor_source,
            "stdin_tty": who.stdin_tty,
        }
        if row.draft_id is not None and _DRAFT_ID.fullmatch(row.draft_id):
            inputs["draft_id"] = row.draft_id
        if who.override is not None:
            inputs["override_escalation"] = who.override
        if plan.intent_decision_ids:
            inputs["intent_decision_ids"] = list(plan.intent_decision_ids)
        return inputs

    @staticmethod
    def _audit_result(reply: Reply) -> dict[str, Any]:
        if reply.ok:
            doc = reply.doc or {}
            return {
                "status": "ok",
                "exit_code": 0,
                "review_id": doc.get("review_id"),
                "already_posted": doc.get("already_posted"),
                "plan_sha256": doc.get("plan_sha256"),
            }
        status = "failed"
        if reply.exit_code == 20:
            status = "refused"
        elif reply.exit_code == 11:
            status = "vetoed"
        elif reply.code == "escalated":
            status = "escalated"
        elif reply.exit_code == 12 and reply.landed is True and reply.retry == "none":
            status = "ok"
        out: dict[str, Any] = {"status": status, "exit_code": reply.exit_code}
        if reply.code is not None:
            out["lower_code"] = reply.code
            out["lower_reason"] = reply.reason
            out["reason"] = reply.reason
        return out

    # -- the commit of a result -------------------------------------------------------------

    def _commit(
        self, plan: Plan, held: _Held, row: Row, intent: Intent, reply: Reply, verdict: Verdict
    ) -> Done:
        store = self.store
        post: dict[str, Any] | None = None
        reanchored = False
        notes: list[str] = []
        try:
            with store.transaction():
                cur = Row.load(store, plan.round_id)
                now = store.now()
                if verdict.kind == "posted":
                    post, reanchored, notes = self._posted(plan, held, cur, intent, reply, verdict)
                elif verdict.kind == "back":
                    self._back(plan, held, cur, intent, reply, verdict, now)
                else:
                    # A call review-watch itself ended (timeout, output cap) may leave a write
                    # that lands later: the 630 s wait counts from the end of the call then.
                    # (Only if this commit holds the lease: a lost lease stores nothing.)
                    killed = reply.outcome in (
                        gateway.Outcome.TIMEOUT, gateway.Outcome.OUTPUT_TOO_LARGE,
                    )  # fmt: skip
                    kept = replace(
                        intent, uncertain=True,
                        call_started_at=now if killed else intent.call_started_at,
                    )  # fmt: skip
                    self.leases.commit_round(
                        cur.id, expected_rev=cur.rev, expected_state="posting",
                        updates={
                            "post_intent": kept.text(),
                            "post_error": json.dumps(post_error_doc(reply, now)),
                        },
                        lease=held.lease,
                    )  # fmt: skip
                    if intent.automatic:
                        self._best_effort(lambda: enqueue_post_failed_once(store, cur.id, None))
        except (CasLost, IllegalRoundTransition) as error:
            raise RoundBusy(
                "the round changed while the call ran", details={"state": _state(store, plan)}
            ) from error
        if verdict.closure_check:
            self._closure_check(row)
        return Done(verdict, reply, post, reanchored, tuple(notes))

    def _posted(
        self, plan: Plan, held: _Held, cur: Row, intent: Intent, reply: Reply, verdict: Verdict
    ) -> tuple[dict[str, Any], bool, list[str]]:
        doc = reply.doc or {}
        warnings = [verdict.warning] if verdict.warning else list(doc.get("warnings", []))
        result: dict[str, Any] = {
            "review_id": doc.get("review_id"),
            "posted_inline": list(doc.get("posted_inline", [])),
            "moved": [dict(m) for m in doc.get("moved", [])],
            "already_posted": doc.get("already_posted"),
            "plan_sha256": intent.plan_sha256 or plan.plan_sha256,
            "warnings": warnings,
        }
        updates: dict[str, str | int | None] = {
            "post_result": json.dumps(result),
            "post_error": None,
        }
        notes: list[str] = []
        reanchored = intent.reanchor_to is not None
        if reanchored:
            updates["reanchored"] = 1
            updates["head_sha"] = intent.reanchor_to
            number = self._store_reanchor(plan, cur, intent, doc, notes)
            if number is not None:
                updates["revision"] = number
        change = self.rounds.transition(
            cur.id, "posted", "post_landed", expect_state="posting", expect_rev=cur.rev,
            updates=updates, lease=held.lease,
        )  # fmt: skip
        del change
        item = self.items.get(cur.item_id)
        rnd = self.rounds.get(cur.id)
        # The invocation's ``--hook`` entries reach this row through ``hooks.with_flag_hooks``.
        # The post landed: a hook that cannot be queued must never undo its bookkeeping.
        queued = self._best_effort(
            lambda: hooks.enqueue_post_post(
                self.store, item, rnd, actor=intent.actor, decision_ids=intent.decision_ids,
                review_id=result["review_id"], automatic=intent.automatic,
                reanchored=reanchored, edited=cur.edited,
            )
        )  # fmt: skip
        if not queued:
            notes.append("post_hook_not_queued")
        if verdict.warning is not None and intent.automatic:
            code = verdict.warning if verdict.warning in WARNING_CODES else None
            self._best_effort(lambda: enqueue_post_failed_once(self.store, cur.id, code))
        return result, reanchored, notes

    def _best_effort(self, step: Callable[[], object]) -> bool:
        """Run one outbox write inside the open transaction; on failure undo only that write."""
        conn = self.store.conn
        conn.execute("SAVEPOINT post_extra")
        try:
            step()
            return True
        except StoreError:
            conn.execute("ROLLBACK TO post_extra")
            return False
        finally:
            conn.execute("RELEASE post_extra")

    def _store_reanchor(
        self, plan: Plan, cur: Row, intent: Intent, doc: Mapping[str, Any], notes: list[str]
    ) -> int | None:
        """The result's ``reanchored_draft`` as a revision of kind ``reanchor``, when it is what
        it must be (same draft, same pr, same ``meta`` as revision 1, anchored at the target).
        A damaged or too large one is skipped: the post already landed."""
        anchored = doc.get("reanchored_draft")
        if not isinstance(anchored, dict) or not _ACTOR.fullmatch(intent.actor):
            return None
        if not intent.actor.startswith("human:"):
            return None
        try:
            first = json.loads(self.store.get_revision(cur.id, 1))
            base = json.loads(self.store.get_revision(cur.id, intent.revision))
            same = (
                anchored.get("draft_id") == base.get("draft_id")
                and anchored.get("pr") == base.get("pr")
                and _canon(anchored.get("meta")) == _canon(first.get("meta"))
                and isinstance(anchored.get("anchor"), dict)
                and anchored["anchor"].get("head_sha") == intent.reanchor_to
            )
            if not same:
                notes.append("reanchored_draft_not_stored")
                return None
            data = (_canon(anchored, indent=2) + "\n").encode("ascii")
            if len(data) > MAX_REVISION_BYTES:
                notes.append("reanchored_draft_not_stored")
                return None
            return self.store.add_revision(cur.id, "reanchor", data, author=intent.actor).n
        except (StoreError, ValueError, AttributeError, TypeError):
            notes.append("reanchored_draft_not_stored")
            return None

    def _back(
        self, plan: Plan, held: _Held, cur: Row, intent: Intent, reply: Reply, verdict: Verdict,
        now: str,
    ) -> None:  # fmt: skip
        updates: dict[str, str | int | None] = {
            "post_error": json.dumps(post_error_doc(reply, now))
        }
        if verdict.stale is not None:
            updates["stale_reason"] = verdict.stale
            updates["stale_head_sha"] = reply.head_sha
            self.rounds.transition(
                cur.id, "stale", "post_refused_stale", expect_state="posting",
                expect_rev=cur.rev, updates=updates, lease=held.lease,
            )  # fmt: skip
            enqueue_stale_once(self.store, cur.id, verdict.stale)
        else:
            self.rounds.transition(
                cur.id, "drafted", "post_refused", expect_state="posting", expect_rev=cur.rev,
                updates=updates, lease=held.lease,
            )  # fmt: skip
        if intent.automatic:
            self._best_effort(lambda: enqueue_post_failed_once(self.store, cur.id, None))

    def _closure_check(self, row: Row) -> None:
        """After exit 10 or ``not_open``: one live read, closing the item when its PR is gone."""
        with contextlib.suppress(CliError, StoreError):
            read = discover.fetch_pr_read(self.loaded.settings.forgectl_cmd, row.pr, row.pr_id)
            if isinstance(read, discover.PrRead):
                self.items.record_pr_read(row.pr_id, read.state)


def _canon(value: object, *, indent: int | None = None) -> str:
    from .sanitize import dumps_ascii

    return dumps_ascii(value, sort_keys=indent is None, separators=(",", ":") if indent is None
                       else None, indent=indent)  # fmt: skip


def _state(store: Store, plan: Plan) -> str:
    with contextlib.suppress(StoreError):
        return Row.load(store, plan.round_id).state
    return "unknown"


# --- attentions -------------------------------------------------------------------------------

_ATTENTION_SENT: Final = (
    "SELECT 1 FROM events WHERE hook = 'post-attention' AND round_id = ?"
    " AND json_extract(data, '$.reason') = ? LIMIT 1"
)


def enqueue_stale_once(store: Store, round_id: str, stale_reason: str) -> None:
    """``post-attention`` ``stale``, once per round (as the poll's staleness step does)."""
    with store.transaction():
        if store.conn.execute(_ATTENTION_SENT, (round_id, "stale")).fetchone() is None:
            hooks.enqueue_attention(
                store, Attention("stale", "round", round_id, {"stale_reason": stale_reason})
            )


def enqueue_post_failed_once(store: Store, round_id: str, code: str | None) -> None:
    """``post-attention`` ``post_failed``, once per round; ``code`` only for a landed warning."""
    with store.transaction():
        if store.conn.execute(_ATTENTION_SENT, (round_id, "post_failed")).fetchone() is None:
            details: dict[str, Any] = {} if code is None else {"code": code}
            hooks.enqueue_attention(store, Attention("post_failed", "round", round_id, details))


# --- the command ------------------------------------------------------------------------------


def _resolve(store: Store, ref: str) -> str:
    if "#" in ref:
        return store.resolve_round_ref(ref)
    item_id = store.resolve_item_ref(ref)
    found = store.conn.execute(
        "SELECT id FROM rounds WHERE item_id = ? ORDER BY n DESC LIMIT 1", (item_id,)
    ).fetchone()
    if found is None:
        raise CliError("not_found", f"item {item_id} has no round")
    return str(found[0])


def _refuse(reason: str, message: str, **details: Any) -> CliError:
    if reason not in REFUSAL_REASONS:
        raise ValueError(reason)
    return CliError("refused", message, reason=reason, details=details or None)


def _stdin_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _who(ctx: Context) -> Who:
    source = ctx.actor_source
    if source == "default" and ctx.actor.startswith("human:"):
        source = "tty"
    override = ctx.args.override_escalation
    return Who(source if source in ("flag", "tty", "default") else "default", ctx.stdin_tty,
               override)  # fmt: skip


def _check_override(ctx: Context) -> None:
    scope = ctx.args.override_escalation
    if scope is not None and scope not in OVERRIDE_SCOPES:
        raise usage_error(
            f"--override-escalation takes one of {', '.join(OVERRIDE_SCOPES)}", reason="usage"
        )


def _live(store: Store, ctx: Context, row: Row) -> discover.PrRead:
    """A fresh ``forgectl show``: the PR must be readable and open, with a usable head."""
    read = discover.fetch_pr_read(ctx.config.settings.forgectl_cmd, row.pr, row.pr_id)
    if isinstance(read, discover.HostFailure):
        raise CliError(
            "failed",
            f"forgectl could not read the pull request ({read.code})",
            reason="lower_failed",
            lower_tool="forgectl",
            lower_code=read.code if _WORD.fullmatch(read.code) else None,
            retry_after=read.retry_after,
        )
    if read.state != "open":
        Items(store).record_pr_read(row.pr_id, read.state)
        raise _refuse("not_open", f"the pull request is {read.state}", pr_state=read.state)
    if read.head_sha is None:
        raise CliError(
            "failed",
            "forgectl reported no usable head for the pull request",
            reason="lower_contract_mismatch",
            lower_tool="forgectl",
        )
    return read


def _ask(ctx: Context, prompt: str) -> bool:
    ctx.out.raw_stderr(prompt)
    try:
        answer = sys.stdin.readline()
    except (OSError, ValueError):
        return False
    return answer.strip().lower() in ("y", "yes")


def _show(ctx: Context, root: Path, lines: Sequence[str]) -> None:
    """The plan to the human before the question: through ``$PAGER`` on a terminal, else as plain
    lines (stdout, or stderr with ``--json``). ``lines`` are already sanitized."""
    text = "\n".join(lines) + "\n"
    if not ctx.json and not ctx.quiet and _stdout_tty(ctx) and _page(root, text):
        return
    if ctx.json:
        ctx.out.raw_stderr(text)
    else:
        ctx.out.raw_stdout(text)


def _stdout_tty(ctx: Context) -> bool:
    try:
        return bool(ctx.out.stdout is not None and ctx.out.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _page(root: Path, text: str) -> bool:
    try:
        words = shlex.split(os.environ.get("PAGER", "") or "less")
    except ValueError:
        return False
    if not words:
        return False
    try:
        fd, path = create_private_file(root, prefix="plan-", suffix=".txt")
    except (StoreError, OSError):
        return False
    try:
        # UTF-8 is safe here: the sanitizer leaves no control, bidirectional or invisible
        # character (idempotent on the already sanitized plan), and a lone surrogate is marked.
        safe = sanitize_text(text, limit=None, multiline=True)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(safe)
        result = gateway.editor(words, path)
        # Only a pager that ran and exited 0 showed the plan; anything else falls back to print.
        return result.outcome is gateway.Outcome.EXITED and result.returncode == 0
    except (gateway.GatewayRefusal, OSError, UnicodeError):
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _confirm(
    ctx: Context,
    root: Path,
    lines: Sequence[str],
    *,
    always: bool,
    prompt: str = "Post? [y/N] ",
    nothing: str = "nothing was posted",
) -> None:
    """Ask once on a terminal. Without a terminal, or without ``--yes`` when not ``always``,
    exit 13. ``always`` ignores ``--yes`` (completing an approve intent). ``prompt`` and
    ``nothing`` are the question and what a refusal says did not happen (``approve`` asks
    ``Approve? [y/N]``)."""
    if not always and ctx.args.yes:
        # ``--yes`` skips only the question: the plan is still printed (never paged), so a
        # transcript shows what was posted. ``--json`` and ``--quiet`` print nothing here.
        if not ctx.json and not ctx.quiet:
            ctx.out.raw_stderr("\n".join(lines) + "\n")
        return
    if not ctx.stdin_tty:
        raise CliError(
            "confirmation_required",
            "confirmation is needed: run on a terminal"
            + ("" if always else ", or pass --yes (with --expect-plan <sha256> to bind the plan)"),
            reason="confirmation_required",
        )
    _show(ctx, root, lines)
    if not _ask(ctx, prompt):
        raise CliError(
            "confirmation_required", f"not confirmed; {nothing}",
            reason="confirmation_required",
        )  # fmt: skip


def _dry_doc(reply: Reply) -> Mapping[str, Any]:
    if reply.doc is None:
        raise reply_error(reply)
    return reply.doc


def accept_command(ctx: Context) -> CommandResult:
    args = ctx.args
    _check_override(ctx)
    with Store.open() as store:
        round_id = _resolve(store, args.id)
        if not ctx.actor.startswith("human:"):
            raise CliError(
                "confirmation_required",
                "accept is human-only: run it on a terminal or pass --actor human:<name>",
                reason="human_required",
            )
        row = Row.load(store, round_id)
        if row.state in ("running", "escalated"):
            finalize_round(ctx, round_id)
            row = Row.load(store, round_id)
        poster = Poster(store, Leases(store), ctx.config)
        if row.state == "posting":
            return _complete(ctx, store, poster, row)
        if row.state not in ("drafted", "stale"):
            raise _refuse("not_drafted", f"a {row.state} round cannot be accepted", state=row.state)
        return _post_fresh(ctx, store, poster, row)


def _post_fresh(ctx: Context, store: Store, poster: Poster, row: Row) -> CommandResult:
    args = ctx.args
    if row.state == "stale":
        if row.stale_reason == "retargeted":
            raise _refuse(
                "retargeted", "the base branch changed: a new draft is needed (rerun)",
                state="stale",
            )  # fmt: skip
        if not args.reanchor:
            raise _refuse(
                "stale_head", "the head moved since the draft: use --reanchor, or rerun",
                state="stale", head_sha=row.stale_head_sha,
            )  # fmt: skip
    live = _live(store, ctx, row)
    assert live.head_sha is not None
    moved_head = live.head_sha != row.head_sha
    if live.base_ref is not None and row.base_ref is not None and live.base_ref != row.base_ref:
        if row.state == "drafted":
            poster.mark_stale(row, "retargeted", live.head_sha)
        raise _refuse(
            "retargeted", "the base branch changed: a new draft is needed (rerun)", state="stale"
        )
    if moved_head and not args.reanchor:
        if row.state == "drafted":
            poster.mark_stale(row, "stale_head", live.head_sha)
        raise _refuse(
            "stale_head", "the head moved since the draft: use --reanchor, or rerun",
            state="stale", head_sha=live.head_sha,
        )  # fmt: skip
    reanchor_to = live.head_sha if moved_head else None
    rev = _latest_revision(store, row.id)
    approve = bool(args.approve)
    reply = poster.dry_run(
        row, rev, actor=ctx.actor, expected_head=live.head_sha, approve=approve,
        reanchor_to=reanchor_to, decision_ids=ctx.decision_ids,
    )  # fmt: skip
    doc = _dry_doc(reply)
    sha = str(doc["plan_sha256"])
    if args.expect_plan is not None and args.expect_plan != sha:
        raise _refuse("plan_changed", "the plan is not the one that was expected", plan_sha256=sha)
    lines = plan_lines(
        doc, round_id=row.id, approve=approve, origin="human", actor=ctx.actor,
        head=live.head_sha, reanchor_to=reanchor_to,
    )  # fmt: skip
    if args.dry_run:
        return CommandResult(
            {
                "dry_run": True,
                "round": row.id,
                "approve": approve,
                "origin": "human",
                "plan": doc["plan"],
                "plan_sha256": sha,
            },
            lines,
        )
    _confirm(ctx, store.root, lines, always=False)
    plan = Plan(
        round_id=row.id, mode="new", approve=approve, reanchor_to=reanchor_to, actor=ctx.actor,
        decision_ids=ctx.decision_ids, automatic=False, plan_sha256=sha,
        expected_head=live.head_sha, expect_state=row.state, expect_revision=rev.n,
        expect_revision_sha256=rev.sha256, expect_head_sha=row.head_sha,
        expect_base_ref=row.base_ref,
        mark_stale="stale_head" if moved_head and row.state == "drafted" else None,
    )  # fmt: skip
    return _result(ctx, store, row, poster.attempt(plan, _who(ctx)), file_outcomes=True)


def _complete(ctx: Context, store: Store, poster: Poster, row: Row) -> CommandResult:
    """``accept`` on a ``posting`` round: finish the interrupted post from its intent (docs:
    Post intent and recovery, step 2). The head check does not apply; this replaces it."""
    args = ctx.args
    if args.approve or args.reanchor:
        raise usage_error(
            "--approve and --reanchor do not apply to a posting round: accept finishes the "
            "interrupted post as it was started"
        )
    error = row.error()
    if error is not None and error.get("retry") == "new_key":
        raise _refuse(
            "needs_new_draft", "this post cannot be completed with the same key: rerun for a "
            "new draft", state="posting",
        )  # fmt: skip
    intent = row.intent()
    held = poster.leases.inspect(round_lease_name(row.id))
    wait = intent.wait_left(store.now())
    if (held is not None and held.held) or wait > 0:
        raise RoundBusy(
            "the round is being worked on or its last write may still be running",
            details={"state": "posting", "wait_s": int(wait) + 1 if wait > 0 else 0},
        )
    if not poster.mark_uncertain(row.id):
        raise RoundBusy("the round is being worked on", details={"state": "posting"})
    live = _live(store, ctx, row)
    assert live.head_sha is not None
    if live.base_ref is not None and row.base_ref is not None and live.base_ref != row.base_ref:
        raise _refuse(
            "retargeted", "the base branch changed: reject this round and rerun", state="posting"
        )
    pinned = intent.reanchor_to or row.head_sha
    moved = live.head_sha != pinned
    if moved and intent.approve:
        # An approval's key includes the head: a retry would approve a head no one reviewed.
        raise _refuse(
            "stale_head", "the head moved: reject this round and rerun", state="posting",
            head_sha=live.head_sha,
        )  # fmt: skip
    reanchor_to = live.head_sha if moved else intent.reanchor_to
    if reanchor_to is not None and reanchor_to == row.head_sha:
        reanchor_to = None
    rev = _latest_revision(store, row.id, intent.revision)
    if rev.sha256 != intent.revision_sha256:
        raise CliError(
            "refused", "the stored revision no longer matches the intent", reason="revision_changed"
        )
    reply = poster.dry_run(
        row, rev, actor=ctx.actor, expected_head=live.head_sha, approve=intent.approve,
        reanchor_to=reanchor_to, decision_ids=(),
    )  # fmt: skip
    doc = _dry_doc(reply)
    sha = str(doc["plan_sha256"])
    if args.expect_plan is not None and args.expect_plan != sha:
        raise _refuse("plan_changed", "the plan is not the one that was expected", plan_sha256=sha)
    origin = "automatic_intent" if intent.automatic else "human"
    lines = plan_lines(
        doc, round_id=row.id, approve=intent.approve, origin=origin, actor=ctx.actor,
        head=live.head_sha, reanchor_to=reanchor_to,
    )  # fmt: skip
    if args.dry_run:
        return CommandResult(
            {
                "dry_run": True,
                "round": row.id,
                "approve": intent.approve,
                "origin": origin,
                "plan": doc["plan"],
                "plan_sha256": sha,
            },
            lines,
        )
    _confirm(ctx, store.root, lines, always=intent.approve)
    plan = Plan(
        round_id=row.id, mode="resume", approve=intent.approve, reanchor_to=reanchor_to,
        actor=ctx.actor, decision_ids=(), automatic=False, plan_sha256=sha,
        expected_head=live.head_sha, expect_state="posting", expect_revision=intent.revision,
        expect_revision_sha256=intent.revision_sha256, expect_head_sha=row.head_sha,
        expect_base_ref=row.base_ref, intent_decision_ids=intent.decision_ids,
    )  # fmt: skip
    return _result(ctx, store, row, poster.attempt(plan, _who(ctx)))


def _result(
    ctx: Context, store: Store, row: Row, done: Done, *, file_outcomes: bool = False
) -> CommandResult:
    """``file_outcomes``: a human's fresh ``accept`` files the gate outcomes (Gate outcomes); the
    completion of an interrupted post files none (the human did not decide the draft's post)."""
    who = _who(ctx)
    if done.verdict.kind != "posted":
        state = Row.load(store, row.id).state
        raise reply_error(done.reply, state=state)
    filed: list[dict[str, Any]] = []
    if file_outcomes and not done.reanchored and not row.reanchored:
        # after the post: the human action already happened, so a tool's trouble only logs
        filed = [
            f.doc()
            for f in outcomes.file_outcomes(
                store, ctx.config, row.id, actor=ctx.actor, action="accept", edited=row.edited,
                approve=bool(ctx.args.approve),
                actor_source=who.actor_source, stdin_tty=who.stdin_tty,
            )
        ]  # fmt: skip
    obj = views.round_by_n(store.conn, row.item_id, row.n)
    data = {
        "round": obj,
        "post": done.post,
        "automatic": False,
        "reanchored": done.reanchored,
        "outcomes": filed,
    }
    post = done.post or {}
    lines = [
        f"{row.id}: posted"
        + (f" (review {_s(post.get('review_id'))})" if post.get("review_id") else "")
        + (" - already posted" if post.get("already_posted") else "")
    ]
    lines += [f"warning: {_s(w)}" for w in post.get("warnings", [])]
    lines += [f"warning: {_s(w)}" for w in done.warnings]
    return CommandResult(data, lines)


# --- the poll step ----------------------------------------------------------------------------


class PostingFailed(StoreError):
    """At least one ``posting`` round could not be processed (the cycle records one
    ``errors[]`` entry; the other rounds were still handled)."""


Recheck = Callable[[Row, Intent], bool]
_POSTING_ROUNDS: Final = (
    "SELECT r.id FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.state = 'posting'"
    " ORDER BY r.created_at, r.id"
)


def fail_closed_recheck(row: Row, intent: Intent) -> bool:
    """The default recheck of ``poll_posting``: nothing is retried unseen. ``poll`` passes
    ``autopost.make_recheck`` (fact binding at the intent's head and the hard rules)."""
    return False


def retry_blocked(
    loaded: LoadedConfig, row: Row, intent: Intent, now: str, recheck: Recheck | None
) -> str | None:
    """Why an automatic ``posting`` round is not retried (None: it is). Every condition of
    Post intent and recovery, step 1; anything unreadable blocks."""
    if not intent.automatic:
        return "human_intent"
    error = row.error()
    if error is None or error.get("retry") != "same_command":
        return "no_stored_result"
    settings = loaded.for_repo(row.repo)
    if intent.attempts >= settings.max_attempts:
        return "attempts_used"
    if intent.plan_sha256 is None:
        return "no_plan"
    if row.tier is None or row.tier >= 3:
        return "tier"
    if not settings.auto_post.enabled or (intent.approve and not settings.auto_approve.enabled):
        return "disabled"
    try:
        gates = json.loads(row.gate_records) if row.gate_records else {}
    except (ValueError, RecursionError):
        return "gate_records"
    wanted = ["post_gate", *(["approve_gate"] if intent.approve else [])]
    for name in wanted:
        gate = gates.get(name) if isinstance(gates, dict) else None
        if not (
            isinstance(gate, dict)
            and gate.get("enforced") is True
            and gate.get("decision") == "allow"
        ):
            return "gate"
    if intent.wait_left(now) > 0:
        return "wait"
    if recheck is None or not recheck(row, intent):
        return "facts"
    return None


def poll_posting(
    loaded: LoadedConfig,
    store: Store,
    leases: Leases,
    *,
    repo: str | None,
    guard: Callable[[], None],
    cancel: threading.Event,
    recheck: Recheck | None = fail_closed_recheck,
    writer: audit.AuditWriter | None = None,
) -> dict[str, str]:
    """Poll's step 9: every ``posting`` round without a live holder is marked uncertain, retried
    when it is automatic and everything still holds, and otherwise left for a human with one
    ``post_failed`` attention per round. Returns ``{round id: outcome}`` (``busy``, ``posted``,
    ``retried``, ``waiting``)."""
    poster = Poster(store, leases, loaded, writer=writer)
    out: dict[str, str] = {}
    failed = False
    for (round_id,) in store.conn.execute(_POSTING_ROUNDS).fetchall():
        guard()
        if cancel.is_set():
            break
        try:
            out[round_id] = _poll_round(loaded, store, poster, round_id, repo, cancel, recheck)
        except (StoreError, CliError):
            out[round_id] = "error"  # one damaged or refused round never stops the others
            failed = True
    if failed:
        raise PostingFailed("a posting round could not be processed", details={"rounds": out})
    return out


def _poll_round(
    loaded: LoadedConfig,
    store: Store,
    poster: Poster,
    round_id: str,
    repo: str | None,
    cancel: threading.Event,
    recheck: Recheck | None,
) -> str:
    row = Row.load(store, round_id)
    if row.state != "posting" or (repo is not None and row.repo != repo):
        return "skipped"
    if not poster.mark_uncertain(round_id):
        return "busy"  # a live holder: its owner finishes it
    row = Row.load(store, round_id)
    if row.state != "posting":
        return "moved"
    intent = row.intent()
    outcome = "waiting"
    why = retry_blocked(loaded, row, intent, store.now(), recheck)
    if why is None:
        assert intent.plan_sha256 is not None
        plan = Plan(
            round_id=round_id, mode="retry", approve=intent.approve,
            reanchor_to=intent.reanchor_to, actor=intent.actor, decision_ids=intent.decision_ids,
            automatic=True, plan_sha256=intent.plan_sha256,
            expected_head=intent.reanchor_to or row.head_sha or "", expect_state="posting",
            expect_revision=intent.revision, expect_revision_sha256=intent.revision_sha256,
            expect_head_sha=row.head_sha, expect_base_ref=row.base_ref,
        )  # fmt: skip
        try:
            done = poster.attempt(plan, Who("default", _stdin_tty()), cancel)
        except RoundBusy:
            return "busy"
        outcome = "posted" if done.verdict.kind == "posted" else "retried"
    if Row.load(store, round_id).state == "posting":
        enqueue_post_failed_once(store, round_id, None)
    return outcome


# --- shared with ``approval`` (the second write command): the same helpers, public names ---------

resolve_round = _resolve
refuse = _refuse
who_of = _who
check_override = _check_override
confirm = _confirm
