"""Error codes, exit codes and the error envelope.

Every non-zero exit of the CLI is one :class:`CliError`. Its :meth:`CliError.envelope` is the
document of ``schemas/cli/error.json``: only sanitized, capped text, and sibling-supplied fields
(``lower_*``, ``escalated_by``, ``hook``, ``retry``, ``decision_ids``) are copied only when they
fit their grammar; a field that does not is dropped, never echoed.

:func:`to_cli_error` maps any exception to a CliError. Modules that own an exception type
register a mapper with :func:`register_mapper` (for example the state store maps its
``store_*`` errors); an exception nobody maps becomes ``internal`` and its text is never shown.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any, Final

from . import gateway
from .config import ConfigError
from .sanitize import ELLIPSIS, GRAMMARS, LowerContractMismatch, is_valid_id, sanitize_text
from .store import RefAmbiguous, StoreCorrupt, StoreError, StoreInputError

# code -> exit code (interface.md, Exit codes).
EXIT_BY_CODE: Final[Mapping[str, int]] = {
    "usage": 2,
    "config_invalid": 2,
    "not_found": 10,
    "ambiguous": 21,
    "vetoed": 11,
    "escalated": 13,
    "confirmation_required": 13,
    "refused": 20,
    "failed": 12,
    "tool_missing": 12,
    "tool_too_old": 12,
    "state_unsafe": 12,
    "internal": 1,
}

# schemas/defs.json error_reason (a test compares them).
REFUSAL_REASONS: Final = frozenset(
    {
        "not_drafted", "not_editable", "not_escalated", "round_active", "round_busy",
        "round_limit", "stale_head", "retargeted", "revision_changed", "item_closed",
        "needs_new_draft", "not_rerunnable", "not_rejectable", "stale_base", "plan_changed",
        "auto_approve_disabled", "auto_approve_reanchored", "not_open", "self_approval",
        "drafts_present", "pending_review_exists", "not_resolvable", "too_large",
        "unknown_host", "live", "lower_refused",
        "lease_held", "lease_lost", "cas_lost", "not_posted", "base_ref_unsupported",
    }
)  # fmt: skip
REASONS: Final = REFUSAL_REASONS | frozenset(
    {
        "approve_conflicts_event", "invalid_draft", "usage", "tool_missing", "tool_too_old",
        "state_unsafe", "all_hosts_failed", "lower_contract_mismatch", "lower_failed",
        "human_required", "confirmation_required", "store_missing", "store_corrupt",
        "store_outdated", "migration_failed", "store_busy", "store_read_only",
        "store_disk_full", "store_io", "symlink", "not_owner", "writable_by_others",
        "not_a_directory", "not_a_file", "newer_schema", "inaccessible",
        "lease_row_invalid", "hardlinked", "log_busy", "log_io", "log_disk_full",
        "invalid_record", "record_too_large",
    }
)  # fmt: skip

LOWER_TOOLS: Final = frozenset({"forgectl", "review-run", "pr-comment", "gatectl", "jobsctl"})
_ESCALATED_BY: Final = frozenset({"pr-comment", "forgectl", "review-run"})
_RETRY: Final = frozenset({"same_command", "new_key", "none"})
_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")

MESSAGE_MAX: Final = 512
_HOOK_MAX: Final = 128
_DETAIL_STRING_MAX: Final = 512
_DETAIL_LIMITS: Final = {
    "key": 256,
    "path": 4096,
    "install": 256,
    "tool": 64,
    "required": 32,
    "found": 32,
}
_MAX_SAFE_INT: Final = 2**53
# schemas/defs.json round_state and sha (a test compares the states).
ROUND_STATES: Final = frozenset(
    {
        "queued", "running", "escalated", "drafted", "stale", "posting", "posted", "failed",
        "rejected", "closed",
    }
)  # fmt: skip
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_DETAIL_STRING_KEYS: Final = ("key", "required", "install", "tool", "path")
_DETAIL_LIST_MAX: Final = 50
_DETAIL_DEPTH: Final = 3
_MAX_DECISION_IDS: Final = 16


def safe_line(text: object, maxlen: int) -> str:
    """One printable line of at most ``maxlen`` characters (marks and ellipsis included)."""
    raw = text if isinstance(text, str) else str(text)
    if maxlen <= 0:
        return ""
    pieces: list[str] = []
    used = 0
    for ch in raw:
        piece = sanitize_text(ch, limit=None)
        if used + len(piece) > maxlen:  # too long: keep maxlen - 1 characters and an ellipsis
            while used > maxlen - 1:
                used -= len(pieces.pop())
            return "".join(pieces) + ELLIPSIS
        pieces.append(piece)
        used += len(piece)
    return "".join(pieces)


def _finite_number(value: object) -> bool:
    """A JSON number that is safe to print: not a bool, finite, and not absurdly large."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -_MAX_SAFE_INT <= value <= _MAX_SAFE_INT
    return isinstance(value, float) and math.isfinite(value)


def _clean(value: Any, depth: int, maxlen: int = _DETAIL_STRING_MAX) -> Any:
    if isinstance(value, str):
        return safe_line(value, maxlen)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if _finite_number(value) else None
    if depth >= _DETAIL_DEPTH:
        return None
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            name = safe_line(k, 64)
            out[name] = _clean(v, depth + 1, _DETAIL_LIMITS.get(k, maxlen))
        return out
    if isinstance(value, (list, tuple)):
        return [_clean(v, depth + 1, maxlen) for v in list(value)[:_DETAIL_LIST_MAX]]
    return None


def _clean_details(details: Any) -> dict[str, Any]:
    """Sanitize ``details`` and keep the schema-defined keys only when they fit their grammar."""
    cleaned = _clean(details, 0)
    if not isinstance(cleaned, dict):
        return {}
    for key in _DETAIL_STRING_KEYS:
        if key in cleaned and not isinstance(cleaned[key], str):
            del cleaned[key]
    if "found" in cleaned and not (cleaned["found"] is None or isinstance(cleaned["found"], str)):
        del cleaned["found"]
    if "head_sha" in cleaned and not (
        isinstance(cleaned["head_sha"], str) and _SHA_RE.fullmatch(cleaned["head_sha"])
    ):
        del cleaned["head_sha"]
    if "state" in cleaned and cleaned["state"] not in ROUND_STATES:
        del cleaned["state"]
    if "hosts" in cleaned:
        hosts = cleaned["hosts"]
        if isinstance(hosts, list):
            cleaned["hosts"] = [
                {"host": h["host"], "code": h["code"]}
                for h in hosts
                if isinstance(h, dict)
                and isinstance(h.get("host"), str)
                and GRAMMARS["host"].fullmatch(h["host"])
                and isinstance(h.get("code"), str)
                and _CODE_RE.fullmatch(h["code"])
            ]
        else:
            del cleaned["hosts"]
    return cleaned


class CliError(Exception):
    """A reportable failure with its envelope code and exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        retry_after: float | None = None,
        lower_tool: str | None = None,
        lower_code: str | None = None,
        lower_reason: str | None = None,
        escalated_by: str | None = None,
        hook: str | None = None,
        landed: bool | None = None,
        retry: str | None = None,
        decision_ids: list[str] | None = None,
    ) -> None:
        if code not in EXIT_BY_CODE:
            raise ValueError(f"unknown error code {code!r}")
        if reason is not None and reason not in REASONS:
            raise ValueError(f"unknown error reason {reason!r}")
        if code == "refused" and reason not in REFUSAL_REASONS:
            raise ValueError("a refused error needs a refusal reason")
        self.code = code
        self.message = safe_line(message, MESSAGE_MAX)
        self.reason = reason
        self.details = _clean_details(details) if details else {}
        self._lower = {
            "retry_after": retry_after,
            "lower_tool": lower_tool,
            "lower_code": lower_code,
            "lower_reason": lower_reason,
            "escalated_by": escalated_by,
            "hook": hook,
            "landed": landed,
            "retry": retry,
            "decision_ids": decision_ids,
        }
        super().__init__(f"{code}: {self.message}")

    @property
    def exit_code(self) -> int:
        return EXIT_BY_CODE[self.code]

    def envelope(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.reason is not None:
            body["reason"] = self.reason
        if self.details:
            body["details"] = _clean_details(self.details)
        body.update(self._sibling_fields())
        return {"error": body}

    def _sibling_fields(self) -> dict[str, Any]:
        f = self._lower
        out: dict[str, Any] = {}
        retry_after = f["retry_after"]
        if _finite_number(retry_after) and retry_after >= 0:
            out["retry_after"] = retry_after
        if f["lower_tool"] in LOWER_TOOLS:
            out["lower_tool"] = f["lower_tool"]
        for key in ("lower_code", "lower_reason"):
            value = f[key]
            if isinstance(value, str) and _CODE_RE.fullmatch(value):
                out[key] = value
        if f["escalated_by"] in _ESCALATED_BY:
            out["escalated_by"] = f["escalated_by"]
        if isinstance(f["hook"], str):
            out["hook"] = safe_line(f["hook"], _HOOK_MAX)
        if isinstance(f["landed"], bool):
            out["landed"] = f["landed"]
        if f["retry"] in _RETRY:
            out["retry"] = f["retry"]
        ids = f["decision_ids"]
        if isinstance(ids, list):
            good = [i for i in ids if is_valid_id("decision_id", i)]
            if good:
                out["decision_ids"] = good[:_MAX_DECISION_IDS]
        return out


def usage_error(message: str, *, reason: str = "usage", **details: Any) -> CliError:
    return CliError("usage", message, reason=reason, details=details or None)


# --- exception mapping -----------------------------------------------------------------

Mapper = Callable[[Any], CliError]
_MAPPERS: list[tuple[type[BaseException], Mapper]] = []


def register_mapper(exc_type: type[BaseException], mapper: Mapper) -> None:
    """Map ``exc_type`` (and subclasses) to a CliError. Later registrations are tried first."""
    _MAPPERS.insert(0, (exc_type, mapper))


def _config_error(exc: ConfigError) -> CliError:
    return CliError(
        "config_invalid", str(exc) or "invalid config", reason=None, details=exc.details()
    )


def _lower_contract(exc: LowerContractMismatch) -> CliError:
    return CliError(
        exc.code,
        str(exc),
        reason=exc.reason,
        lower_tool=exc.lower_tool,
        details={"field": exc.field},
    )


_STORE_MESSAGES: Final = {
    "store_missing": "no state store found",
    "store_corrupt": "the state store is damaged or is not a review-watch database",
    "store_outdated": "the state store is older than this review-watch; run poll to migrate it",
    "migration_failed": "a state store migration failed and was rolled back",
    "store_busy": "the state store is busy",
    "store_read_only": "the state store is read-only",
    "store_disk_full": "no space left for the state store",
    "store_io": "the state store could not be read or written",
    "symlink": "a state path is a symbolic link",
    "not_owner": "a state path is not owned by you",
    "writable_by_others": "a state path is writable by others",
    "not_a_directory": "a state path is not a directory",
    "not_a_file": "a state path is not a file",
    "newer_schema": "the state store was written by a newer review-watch",
    "inaccessible": "a state path cannot be accessed",
    "hardlinked": "a state file has several hard links",
    "log_busy": "the log lock is busy",
    "log_io": "a log file could not be read or written",
    "log_disk_full": "no space left for the log files",
    "invalid_record": "a log or audit record is not valid",
    "record_too_large": "a log or audit record is over the size cap",
    "lease_held": "a lease is held by another holder",
    "lease_lost": "the lease was lost",
    "cas_lost": "the round changed since it was read",
    "round_busy": "the round is busy",
    "lease_row_invalid": "a lease row in the state store is malformed",
    "invalid_draft": "the draft revision is over the allowed bounds",
    "usage": "invalid input",
}
_STORE_CODE_MESSAGES: Final = {
    "not_found": "not found",
    "ambiguous": "the id prefix matches more than one item",
    "usage": "invalid input",
    "failed": "the state store failed",
    "state_unsafe": "the state store location is unsafe",
}


def _store_message(code: str, reason: str | None) -> str:
    """A fixed message per reason: the store's own text can carry OS and SQLite text."""
    if reason in _STORE_MESSAGES:
        return _STORE_MESSAGES[reason]
    return _STORE_CODE_MESSAGES.get(code, "the state store failed")


def _store_error(exc: StoreError) -> CliError:
    """The store carries its envelope ``code``, ``reason`` and ``details``; the finer reasons it
    keeps for logs (``not_a_database`` and the like) are reported as ``store_corrupt``."""
    if exc.code == "internal" or exc.code not in EXIT_BY_CODE:
        return internal_error(exc)
    reason: str | None = exc.reason if exc.reason in REASONS else None
    if reason is None and isinstance(exc, StoreCorrupt):
        reason = "store_corrupt"
    if reason is None and isinstance(exc, StoreInputError):
        reason = "usage"
    if exc.code == "refused" and reason not in REFUSAL_REASONS:
        reason = "round_busy"  # a refusal without a refusal reason is still exit 20
    details = dict(exc.details)
    if isinstance(exc, RefAmbiguous):
        details["candidates"] = exc.candidates
    message = _store_message(exc.code, reason)
    return CliError(exc.code, message, reason=reason, details=details or None)


register_mapper(StoreError, _store_error)
register_mapper(ConfigError, _config_error)
register_mapper(LowerContractMismatch, _lower_contract)


def fallback_error() -> CliError:
    """The fixed envelope used when the real one cannot be built or printed."""
    return CliError("internal", "internal error")


def internal_error(exc: BaseException) -> CliError:
    """The safe envelope for an unmapped exception: its type name only, never its text."""
    name = safe_line(type(exc).__name__, 64)
    return CliError("internal", f"internal error ({name})", details={"type": name})


def to_cli_error(exc: BaseException) -> CliError:
    if isinstance(exc, CliError):
        return exc
    for exc_type, mapper in list(_MAPPERS):
        if isinstance(exc, exc_type):
            try:
                return mapper(exc)
            except Exception as mapper_failure:  # a broken mapper must not hide the failure
                return internal_error(mapper_failure)
    return internal_error(exc)


# --- gateway outcomes ------------------------------------------------------------------

_OUTCOME_TEXT: Final = {
    gateway.Outcome.TIMEOUT: "timed out",
    gateway.Outcome.CANCELLED: "canceled",
    gateway.Outcome.OUTPUT_TOO_LARGE: "printed more output than allowed",
    gateway.Outcome.SPAWN_FAILED: "could not be started",
}


def from_gateway_result(tool: str, result: gateway.Result) -> CliError | None:
    """The error for a call that did not run to an exit, or None when the child exited.

    A child's own exit code is the caller's to interpret (each sibling has its own table).
    """
    outcome = result.outcome
    if outcome is gateway.Outcome.EXITED:
        return None
    name = safe_line(tool, 64)
    if outcome is gateway.Outcome.NOT_FOUND:
        return CliError(
            "tool_missing",
            f"{name} is not installed or not on PATH",
            reason="tool_missing",
            details={"tool": name},
        )
    return CliError(
        "failed",
        f"{name} {_OUTCOME_TEXT[outcome]}",
        reason="lower_failed",
        details={"tool": name},
        lower_tool=tool,
        lower_code=outcome.value,
    )
