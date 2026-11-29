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

import re
from collections.abc import Callable, Mapping
from typing import Any, Final

from . import gateway
from .config import ConfigError
from .sanitize import LowerContractMismatch, is_valid_id, sanitize_text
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
    }
)  # fmt: skip

LOWER_TOOLS: Final = frozenset({"forgectl", "review-run", "pr-comment", "gatectl", "jobsctl"})
_ESCALATED_BY: Final = frozenset({"pr-comment", "forgectl", "review-run"})
_RETRY: Final = frozenset({"same_command", "new_key", "none"})
_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")

MESSAGE_MAX: Final = 512
_HOOK_MAX: Final = 128
_DETAIL_STRING_MAX: Final = 512
_DETAIL_LIMITS: Final = {"key": 256, "path": 4096, "install": 256, "tool": 64}
_DETAIL_LIST_MAX: Final = 50
_DETAIL_DEPTH: Final = 3
_MAX_DECISION_IDS: Final = 16


def safe_line(text: object, maxlen: int) -> str:
    """One printable line of at most ``maxlen`` characters (marks and ellipsis included)."""
    raw = text if isinstance(text, str) else str(text)
    limit = min(len(raw), maxlen)
    out = sanitize_text(raw, limit=limit)
    while len(out) > maxlen and limit > 0:
        limit = limit // 2
        out = sanitize_text(raw, limit=limit)
    return out[:maxlen]


def _clean(value: Any, depth: int, maxlen: int = _DETAIL_STRING_MAX) -> Any:
    if isinstance(value, str):
        return safe_line(value, maxlen)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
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
        self.details = _clean(details, 0) if details else {}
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
            body["details"] = _clean(self.details, 0)
        body.update(self._sibling_fields())
        return {"error": body}

    def _sibling_fields(self) -> dict[str, Any]:
        f = self._lower
        out: dict[str, Any] = {}
        retry_after = f["retry_after"]
        if (
            isinstance(retry_after, (int, float))
            and not isinstance(retry_after, bool)
            and retry_after >= 0
        ):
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
    details = dict(exc.details)
    if isinstance(exc, RefAmbiguous):
        details["candidates"] = exc.candidates
    return CliError(exc.code, str(exc), reason=reason, details=details or None)


register_mapper(StoreError, _store_error)
register_mapper(ConfigError, _config_error)
register_mapper(LowerContractMismatch, _lower_contract)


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
