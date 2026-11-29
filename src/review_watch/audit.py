"""``audit.jsonl``: one ``attempted`` / ``outcome`` record pair per external action.

What lives here (issue #9): :class:`AuditWriter` and :class:`Attempt` (the pair), the validation
of every field against the audit schema's grammars, and the bounded reader.

Rules this module keeps:

* ``phase`` is the discriminator; ``attempted`` carries ``result: null``; both records share
  ``attempt_id`` and every other identifying field. ``attempted`` is on disk (``fsync``-ed)
  before :meth:`AuditWriter.attempt` returns, so the external call it announces can only follow
  it. An attempt that never finishes stays an open half on purpose: a lost result.
* Each append is one ``write`` on an ``O_APPEND`` descriptor, ``fsync``-ed, and does not take
  ``log.lock``: a long ``prune`` of ``log.jsonl`` never delays an audit record, and nothing here
  can rewrite, truncate or prune the file (it is never pruned; awkit reads its last 64 MiB).
* Every free-text field is sanitized; a value outside its grammar is refused, never logged raw.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from review_watch import log as _log
from review_watch.sanitize import is_valid_id
from review_watch.store import prepare_state_dir, utc_now

AUDIT_FILE: Final = "audit.jsonl"
MAX_READ_BYTES: Final = _log.MAX_READ_BYTES
MAX_AUDIT_RECORD_BYTES: Final = 16 * 1024

ACTIONS: Final = ("accept", "auto_post", "reject", "rerun", "resume", "gate_outcome")
STATUSES: Final = ("ok", "failed", "refused", "vetoed", "escalated", "noop")
INPUT_FIELDS: Final = (
    "head_sha", "draft_id", "draft_sha256", "config_sha256", "plan_sha256", "round",
    "override_escalation", "intent_decision_ids", "actor_source", "stdin_tty",
)  # fmt: skip
RESULT_FIELDS: Final = (
    "status", "exit_code", "reason", "review_id", "already_posted", "plan_sha256",
    "run_canceled", "job_resolved", "outcome", "lower_code", "lower_reason",
)  # fmt: skip
REASONS: Final = frozenset(
    [
        "all_hosts_failed",
        "approve_conflicts_event",
        "auto_approve_disabled",
        "auto_approve_reanchored",
        "confirmation_required",
        "drafts_present",
        "human_required",
        "invalid_draft",
        "item_closed",
        "live",
        "lower_contract_mismatch",
        "lower_failed",
        "lower_refused",
        "needs_new_draft",
        "not_drafted",
        "not_editable",
        "not_escalated",
        "not_open",
        "not_rejectable",
        "not_rerunnable",
        "not_resolvable",
        "pending_review_exists",
        "plan_changed",
        "retargeted",
        "revision_changed",
        "round_active",
        "round_busy",
        "round_limit",
        "self_approval",
        "stale_base",
        "stale_head",
        "state_unsafe",
        "too_large",
        "tool_missing",
        "tool_too_old",
        "unknown_host",
        "usage",
    ]
)
OUTCOMES: Final = frozenset(["agree", "disagree"])
ATTEMPT_ID_RE: Final = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
ACTOR_RE: Final = re.compile(r"^(human|auto):[A-Za-z0-9._@-]{1,64}$")
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")
_DRAFT_RE: Final = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ACTOR_SOURCES: Final = ("flag", "tty", "default")

AuditError = _log.LogError
ReadResult = _log.ReadResult


def new_attempt_id() -> str:
    """A fresh ``attempt_id`` (32 hex characters)."""
    return secrets.token_hex(16)


def _fail(what: str) -> _log.LogRecordInvalid:
    return _log.LogRecordInvalid(what)


def _need(value: object, pattern: re.Pattern[str], what: str) -> str:
    if not isinstance(value, str) or len(value) > 300 or pattern.fullmatch(value) is None:
        raise _fail(f"{what} is not valid")
    return value


def _check_inputs(inputs: object) -> dict[str, Any]:
    if not isinstance(inputs, Mapping):
        raise _fail("inputs must be an object")
    unknown = set(inputs) - set(INPUT_FIELDS)
    if unknown:
        raise _fail(f"inputs has no field {sorted(map(str, unknown))[0][:60]!r}")
    out: dict[str, Any] = {}
    for name, value in inputs.items():
        if name == "head_sha":
            out[name] = _need(value, _SHA_RE, name)
        elif name in ("draft_sha256", "config_sha256", "plan_sha256"):
            out[name] = _need(value, _SHA256_RE, name)
        elif name == "draft_id":
            out[name] = _need(value, _DRAFT_RE, name)
        elif name == "round":
            if not is_valid_id("round_id", value):
                raise _fail("round is not a round id")
            out[name] = value
        elif name == "override_escalation":
            if not isinstance(value, (str, bool)) or (isinstance(value, str) and len(value) > 64):
                raise _fail("override_escalation must be a short string or a boolean")
            out[name] = _log.clean_value(value)
        elif name == "intent_decision_ids":
            _log.check_id_fields({"decision_ids": value})
            out[name] = list(value)
        elif name == "actor_source":
            if value not in _ACTOR_SOURCES:
                raise _fail("actor_source is not flag, tty or default")
            out[name] = value
        else:  # stdin_tty
            if not isinstance(value, bool):
                raise _fail("stdin_tty must be a boolean")
            out[name] = value
    return out


def _check_decision_id(value: object) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            raise _fail("decision_id must not be an empty list")
        _log.check_id_fields({"decision_ids": value})
        return list(value)
    if not is_valid_id("decision_id", value):
        raise _fail("decision_id is not a decision id")
    return value


def _check_result(result: object) -> dict[str, Any]:
    if not isinstance(result, Mapping):
        raise _fail("result must be an object")
    unknown = set(result) - set(RESULT_FIELDS)
    if unknown:
        raise _fail(f"result has no field {sorted(map(str, unknown))[0][:60]!r}")
    if result.get("status") not in STATUSES:
        raise _fail("result.status is not a known status")
    out: dict[str, Any] = {}
    for name, value in result.items():
        if name in ("lower_code", "lower_reason") and value is not None:
            out[name] = _need(value, _CODE_RE, name)
        elif name == "exit_code":
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise _fail("exit_code must be an integer or null")
            out[name] = _log.clean_value(value)
        elif name == "already_posted":
            if value is not None and not isinstance(value, bool):
                raise _fail("already_posted must be a boolean or null")
            out[name] = value
        elif name in ("run_canceled", "job_resolved"):
            if not isinstance(value, bool):
                raise _fail(f"{name} must be a boolean")
            out[name] = value
        elif name == "plan_sha256":
            out[name] = None if value is None else _need(value, _SHA256_RE, name)
        elif name == "review_id":
            if value is not None and not is_valid_id("review_id", value):
                raise _fail("review_id is not a review id")  # host-controlled: never logged raw
            out[name] = value
        elif name in ("reason", "outcome"):
            allowed = REASONS if name == "reason" else OUTCOMES
            if value is not None and value not in allowed:
                raise _fail(f"{name} is not a known value")
            out[name] = value
        else:  # status
            out[name] = value
    return out


class Attempt:
    """The open half of a pair; :meth:`finish` writes the other half exactly once."""

    def __init__(self, writer: AuditWriter, base: dict[str, Any], attempted_ts: str) -> None:
        self._writer = writer
        self._base = base
        self._ts = attempted_ts
        self._done = False
        self.attempt_id: str = base["attempt_id"]

    def finish(self, result: Mapping[str, Any]) -> dict[str, Any]:
        """Append the ``outcome`` record. An invalid result raises and leaves the pair open."""
        if self._done:
            raise AuditError("this attempt already has an outcome", reason="attempt_finished")
        clean = _check_result(result)
        record = self._writer._append(  # pyright: ignore[reportPrivateUsage]
            {**self._base, "phase": "outcome", "result": clean}, not_before=self._ts
        )
        self._done = True
        return record


class AuditWriter:
    """Appends validated record pairs to ``<root>/audit.jsonl``."""

    def __init__(
        self, root: Path | str | None = None, *, clock: Callable[[], str] = utc_now
    ) -> None:
        self._root = None if root is None else Path(root)
        self._clock = clock

    def attempt(
        self,
        *,
        action: str,
        actor: str,
        target: str,
        decision_id: object,
        inputs: Mapping[str, Any],
        attempt_id: str | None = None,
    ) -> Attempt:
        """Write the ``attempted`` record (durably) and return its open pair."""
        if action not in ACTIONS:
            raise _fail("action is not a known audit action")
        ident = (
            new_attempt_id()
            if attempt_id is None
            else _need(attempt_id, ATTEMPT_ID_RE, "attempt_id")
        )
        base: dict[str, Any] = {
            "attempt_id": ident,
            "actor": _need(actor, ACTOR_RE, "actor"),
            "decision_id": _check_decision_id(decision_id),
            "target": _log.check_pr(target),
            "action": action,
            "inputs": _check_inputs(inputs),
        }
        record = self._append({**base, "phase": "attempted", "result": None}, not_before=None)
        return Attempt(self, base, record["ts"])

    def _append(self, body: dict[str, Any], *, not_before: str | None) -> dict[str, Any]:
        stamp = _log.check_ts(self._clock())
        if not_before is not None and stamp < not_before:
            stamp = not_before
        record = {"ts": stamp, **body}
        line = _log.encode_record(record, max_bytes=MAX_AUDIT_RECORD_BYTES)
        base = prepare_state_dir(_log._root(self._root))  # pyright: ignore[reportPrivateUsage]
        _log.append_bytes(base, AUDIT_FILE, line, locked=False, durable=True)
        return record


def read_audit(
    root: Path | str | None = None, *, max_bytes: int = MAX_READ_BYTES
) -> _log.ReadResult:
    """The audit records in the last ``max_bytes`` (default 64 MiB), oldest first."""
    return _log.read_jsonl(root, AUDIT_FILE, max_bytes=max_bytes)
