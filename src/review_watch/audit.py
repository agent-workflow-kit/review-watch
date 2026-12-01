"""``audit.jsonl``: one ``attempted`` / ``outcome`` record pair per external action.

What lives here (issue #9): :class:`AuditWriter` and :class:`Attempt` (the pair), the validation
of every field against the audit schema's grammars (:class:`~review_watch.log.Spec` tables that
tests compare with ``schemas/audit.json``), and the bounded reader.

Rules this module keeps:

* ``phase`` is the discriminator; ``attempted`` carries ``result: null``; both records share
  ``attempt_id`` and every other identifying field. ``attempted`` is on disk (``fsync``-ed)
  before :meth:`AuditWriter.attempt` returns, so the external call it announces can only follow
  it. An attempt that never finishes stays an open half on purpose: a lost result.
* Strict before the action, total after it. :meth:`AuditWriter.attempt` refuses any field
  outside its grammar (nothing is written, the action must not run). :meth:`Attempt.finish`
  runs after the external action happened, so it never raises a validation error: each result
  field is checked on its own and a bad one is coerced (an invalid ``status`` becomes
  ``failed``; an invalid nullable field becomes ``null``; an invalid non-nullable or unknown
  field is dropped). The schema has no place to flag a coercion, so none is recorded. Only a
  real write failure (disk full, I/O error) raises, and the attempt stays open for a retry.
* ``attempted`` is refused when its line plus ``OUTCOME_RESERVE_BYTES`` would exceed the audit
  line cap, so the outcome of an accepted attempt always fits.
* Each append is one ``write`` on an ``O_APPEND`` descriptor, ``fsync``-ed, and does not take
  ``log.lock``: a long ``prune`` of ``log.jsonl`` never delays an audit record, and nothing here
  can rewrite, truncate or prune the file (it is never pruned; awkit reads its last 64 MiB).
* ``ts`` is the clock's, never clamped to the file's last line (awkit pairs records by
  ``attempt_id``, not by file order); an outcome's ``ts`` is clamped to its own attempt's.
* Every free-text field is sanitized; a value outside its grammar is refused, never logged raw.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from review_watch import log as _log
from review_watch.log import (
    Spec,
    bool_spec,
    enum_spec,
    int_spec,
    pattern_spec,
)
from review_watch.store import prepare_state_dir, utc_now

AUDIT_FILE: Final = "audit.jsonl"
MAX_READ_BYTES: Final = _log.MAX_READ_BYTES
MAX_AUDIT_RECORD_BYTES: Final = 16 * 1024
# Room kept free in an ``attempted`` line for its outcome (the largest ``result`` the schema
# allows is well under 1 KiB).
OUTCOME_RESERVE_BYTES: Final = 2048

ACTIONS: Final = ("accept", "auto_post", "reject", "rerun", "resume", "gate_outcome", "approve")
STATUSES: Final = ("ok", "failed", "refused", "vetoed", "escalated", "noop")
REASONS: Final = frozenset(
    [
        "all_hosts_failed",
        "approve_conflicts_event",
        "auto_approve_disabled",
        "auto_approve_reanchored",
        "confirmation_required",
        "drafts_present",
        "human_required",
        "inaccessible",
        "invalid_draft",
        "item_closed",
        "live",
        "lower_contract_mismatch",
        "lower_failed",
        "lower_refused",
        "migration_failed",
        "needs_new_draft",
        "newer_schema",
        "base_ref_unsupported",
        "not_posted",
        "not_a_directory",
        "not_a_file",
        "not_drafted",
        "not_editable",
        "not_escalated",
        "not_open",
        "not_owner",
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
        "store_busy",
        "store_corrupt",
        "store_disk_full",
        "store_io",
        "store_missing",
        "store_outdated",
        "store_read_only",
        "symlink",
        "too_large",
        "tool_missing",
        "tool_too_old",
        "unknown_host",
        "usage",
        "writable_by_others",
        "cas_lost",
        "hardlinked",
        "invalid_record",
        "lease_held",
        "lease_lost",
        "lease_row_invalid",
        "log_busy",
        "log_disk_full",
        "log_io",
        "record_too_large",
    ]
)
OUTCOMES: Final = frozenset(["agree", "disagree"])

# Copies of schemas/defs.json and audit.json (tests compare them with the schemas).
_SHA256: Final = r"^[0-9a-f]{64}$"
ATTEMPT_ID_SPEC: Final = pattern_spec(r"^[A-Za-z0-9._-]{8,64}$")
ACTOR_SPEC: Final = pattern_spec(r"^(human|auto):[A-Za-z0-9._@-]{1,64}$")
ACTION_SPEC: Final = enum_spec(*ACTIONS)
DECISION_ID_SPEC: Final = _log.DECISION_ID_SPEC
DECISION_IDS_SPEC: Final = _log.DECISION_IDS_SPEC

INPUT_SPECS: Final[Mapping[str, Spec]] = {
    "head_sha": pattern_spec(r"^[0-9a-f]{40}$"),
    "draft_id": pattern_spec(r"^[0-9A-HJKMNP-TV-Z]{26}$"),
    "draft_sha256": pattern_spec(_SHA256),
    "config_sha256": pattern_spec(_SHA256),
    "plan_sha256": pattern_spec(_SHA256),
    "round": _log.ROUND_SPEC,
    "override_escalation": Spec("str_or_bool", max_length=64),
    "intent_decision_ids": DECISION_IDS_SPEC,
    "actor_source": enum_spec("flag", "tty", "default"),
    "stdin_tty": bool_spec(),
    "posted_review_id": pattern_spec(
        r"^[A-Za-z0-9._:@/=+#][A-Za-z0-9._:@/=+#-]{0,127}$", max_length=128
    ),
    "signal": enum_spec("human", "revert"),
    "revert_pr": _log.PR_SPEC,
    "revert_merge_commit_sha": pattern_spec(r"^[0-9a-f]{40}$"),
}
RESULT_SPECS: Final[Mapping[str, Spec]] = {
    "status": enum_spec(*STATUSES),
    "exit_code": int_spec(nullable=True),
    "reason": enum_spec(*sorted(REASONS), nullable=True),
    "review_id": pattern_spec(
        r"^[A-Za-z0-9._:@/=+#][A-Za-z0-9._:@/=+#-]{0,127}$", nullable=True, max_length=128
    ),
    "already_posted": bool_spec(nullable=True),
    "plan_sha256": pattern_spec(_SHA256, nullable=True),
    "run_canceled": bool_spec(),
    "job_resolved": bool_spec(),
    "outcome": enum_spec(*sorted(OUTCOMES), nullable=True),
    "lower_code": pattern_spec(_log.CODE_PATTERN, nullable=True),
    "lower_reason": pattern_spec(_log.CODE_PATTERN, nullable=True),
}
INPUT_FIELDS: Final = tuple(INPUT_SPECS)
RESULT_FIELDS: Final = tuple(RESULT_SPECS)

_RECORD_KEYS: Final = frozenset(
    ("ts", "phase", "attempt_id", "actor", "decision_id", "target", "action", "inputs", "result")
)
_CONSTRUCTOR_KEY: Final = object()

AuditError = _log.LogError
ReadResult = _log.ReadResult


def new_attempt_id() -> str:
    """A fresh ``attempt_id`` (32 hex characters)."""
    return secrets.token_hex(16)


def _check_inputs(inputs: object) -> dict[str, Any]:
    if not isinstance(inputs, Mapping):
        raise _log.LogRecordInvalid("inputs must be an object")
    out: dict[str, Any] = {}
    for name, value in inputs.items():
        if not isinstance(name, str) or name not in INPUT_SPECS:
            raise _log.LogRecordInvalid("inputs has a field the schema does not allow")
        out[name] = INPUT_SPECS[name].check(value, f"inputs.{name}")
    return out


def _check_decision_id(value: object) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            raise _log.LogRecordInvalid("decision_id must not be an empty list")
        return DECISION_IDS_SPEC.check(value, "decision_id")
    return DECISION_ID_SPEC.check(value, "decision_id")


def check_record(raw: object) -> dict[str, Any] | None:
    """A stored audit line rebuilt from its checked fields, or None when it is not a valid
    record (wrong keys, phase/result mismatch, or any field failing its spec)."""
    if not isinstance(raw, dict) or set(raw) != _RECORD_KEYS:
        return None
    try:
        phase = raw["phase"]
        if phase not in ("attempted", "outcome"):
            return None
        result = raw["result"]
        checked_result: dict[str, Any] | None = None
        if phase == "attempted":
            if result is not None:
                return None
        else:
            if not isinstance(result, dict) or "status" not in result:
                return None
            if set(result) - set(RESULT_SPECS):
                return None
            checked_result = {k: RESULT_SPECS[k].check(v, k) for k, v in result.items()}
        return {
            "ts": _log.check_ts(raw["ts"]),
            "phase": phase,
            "attempt_id": ATTEMPT_ID_SPEC.check(raw["attempt_id"], "attempt_id"),
            "actor": ACTOR_SPEC.check(raw["actor"], "actor"),
            "decision_id": _check_decision_id(raw["decision_id"]),
            "target": _log.PR_SPEC.check(raw["target"], "target"),
            "action": ACTION_SPEC.check(raw["action"], "action"),
            "inputs": _check_inputs(raw["inputs"]),
            "result": checked_result,
        }
    except _log.LogRecordInvalid:
        return None


def coerce_result(result: object) -> dict[str, Any]:
    """``result`` as an outcome ``result`` that always validates; never raises.

    ``status`` outside its enum (or missing) becomes ``failed``. Every other field is checked on
    its own: a bad nullable field becomes ``null``, a bad non-nullable field and an unknown field
    are dropped. Values are never repeated in any message (there is none).
    """
    source: Mapping[Any, Any] = result if isinstance(result, Mapping) else {}
    out: dict[str, Any] = {}
    try:
        out["status"] = RESULT_SPECS["status"].check(source.get("status"), "status")
    except _log.LogRecordInvalid:
        out["status"] = "failed"
    for name, spec in RESULT_SPECS.items():
        if name == "status" or name not in source:
            continue
        try:
            out[name] = spec.check(source[name], name)
        except _log.LogRecordInvalid:
            if spec.nullable:
                out[name] = None
    return out


class Attempt:
    """The open half of a pair; :meth:`finish` writes the other half exactly once.

    Built only by :meth:`AuditWriter.attempt`.
    """

    def __init__(
        self,
        key: object,
        base: dict[str, Any],
        attempted_ts: str,
        append: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        if key is not _CONSTRUCTOR_KEY:
            raise TypeError("an Attempt is created by AuditWriter.attempt()")
        self._base = base
        self._ts = attempted_ts
        self._append = append
        self._done = False
        self.attempt_id: str = base["attempt_id"]

    def finish(self, result: object) -> dict[str, Any]:
        """Append the ``outcome`` record; call it after the external action ran.

        It never raises a validation error (see the module docstring); a write failure raises
        and leaves the attempt open.
        """
        if self._done:
            raise _log.LogInternalError(
                "this attempt already has an outcome", reason="attempt_finished"
            )
        record = self._append({**self._base, "phase": "outcome", "result": coerce_result(result)})
        self._done = True
        return record


class AuditWriter:
    """Appends validated record pairs to ``<root>/audit.jsonl``."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        clock: Callable[[], str] = utc_now,
        id_factory: Callable[[], str] = new_attempt_id,
    ) -> None:
        self._root = None if root is None else Path(root)
        self._clock = clock
        self._new_id = id_factory

    def attempt(
        self,
        *,
        action: str,
        actor: str,
        target: str,
        decision_id: object,
        inputs: Mapping[str, Any],
    ) -> Attempt:
        """Write the ``attempted`` record (durably) and return its open pair.

        Strict: any invalid argument raises :class:`~review_watch.log.LogRecordInvalid` and
        writes nothing, so the external action it announces must not run.
        """
        base: dict[str, Any] = {
            "attempt_id": ATTEMPT_ID_SPEC.check(self._new_id(), "attempt_id"),
            "actor": ACTOR_SPEC.check(actor, "actor"),
            "decision_id": _check_decision_id(decision_id),
            "target": _log.check_pr(target),
            "action": ACTION_SPEC.check(action, "action"),
            "inputs": _check_inputs(inputs),
        }
        record = self._append(
            {**base, "phase": "attempted", "result": None},
            not_before=None,
            reserve=OUTCOME_RESERVE_BYTES,
        )
        stamp: str = record["ts"]
        return Attempt(
            _CONSTRUCTOR_KEY,
            base,
            stamp,
            lambda body: self._append(body, not_before=stamp, reserve=0),
        )

    def _append(
        self, body: dict[str, Any], *, not_before: str | None, reserve: int
    ) -> dict[str, Any]:
        try:
            stamp = _log.check_ts(self._clock())
        except _log.LogRecordInvalid:
            if not_before is None:
                raise
            stamp = not_before  # an outcome never fails on the clock
        if not_before is not None and stamp < not_before:
            stamp = not_before
        record = {"ts": stamp, **body}
        if check_record(record) is None:  # the reader's own validator: write only what it accepts
            raise _log.LogRecordInvalid("the audit record does not validate")
        line = _log.encode_record(record, max_bytes=MAX_AUDIT_RECORD_BYTES - reserve)
        base = prepare_state_dir(_log.resolve_root(self._root))
        _log.append_bytes(base, AUDIT_FILE, line, locked=False, durable=True)
        return record


def read_audit(
    root: Path | str | None = None, *, max_bytes: int = MAX_READ_BYTES
) -> _log.ReadResult:
    """The audit records in the last ``max_bytes`` (default 64 MiB), oldest first."""
    return _log.read_jsonl(root, AUDIT_FILE, max_bytes=max_bytes)
