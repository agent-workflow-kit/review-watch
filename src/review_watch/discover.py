"""Host listing, snapshots, scope, identity, skip rules and item matching.

This module holds what #12 owns: the forgectl client for ``--version``, ``whoami`` and
``prs --review-requested-from me``, the per-host identity, the scope rules and the cycle's host
health. It reads and writes no state: a failed host or an incomplete listing is returned as data,
so the caller changes nothing for it.

Everything forgectl prints is untrusted and decides which pull requests review-watch acts on.
The parsers therefore trust no field: a shape or grammar violation raises
:class:`~review_watch.sanitize.LowerContractMismatch` (exit 12 ``lower_contract_mismatch``);
what a host legitimately reports (an error code, ``complete: false``) is returned as a
:class:`HostFailure` or a flag. The scope is the configuration's alone: forgectl is asked about
one configured host at a time and anything it says about another host is ignored or refused.

Snapshot selection, the budget and the deadline live in :mod:`review_watch.snapshots`; this
module owns the typed ``forgectl snapshot`` read (:func:`fetch_snapshot`).

Not built here: the skip rules (``skiprules.py``), item matching and transitions (``items.py``)
and the poll command and its report (``poll.py``).
"""

from __future__ import annotations

import enum
import json
import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from . import gateway, tiers
from .config import Settings
from .errors import CliError, from_gateway_result, safe_line
from .pathmatch import Glob, InvalidPath, compile_repo_id
from .sanitize import GRAMMARS, MAX_REPO_ID_CHARS, LowerContractMismatch, validate_id

TOOL: Final = "forgectl"
# The forgectl release the pinned schemas and the fake are taken from. Any patch of its major and
# minor is accepted (the patch releases share the schemas); another minor is tool_too_old (the
# rule stays same-minor per tool: each 0.x minor can change schemas, so a new minor is adopted by
# moving the pin after its schema diff is read).
FORGECTL_PINNED: Final = (0, 57, 0)
# The siblings the launch and post steps call, same rule (the preflight of the launch step).
REVIEW_RUN_PINNED: Final = (0, 33, 6)
PR_COMMENT_PINNED: Final = (0, 39, 1)
PINNED: Final = {
    "forgectl": FORGECTL_PINNED,
    "review-run": REVIEW_RUN_PINNED,
    "pr-comment": PR_COMMENT_PINNED,
}
LISTING_LIMIT: Final = 1000
MESSAGE_MAX: Final = 256  # poll_error.message
TIMEOUTS_TO_SKIP: Final = 2
MAX_RETRY_AFTER: Final = 86400.0
_MAX_LOGIN_CHARS: Final = 256
_MAX_ME_CHARS: Final = 1024
_ERROR_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
CONTRACT_MISMATCH: Final = "lower_contract_mismatch"
# Codes review-watch itself produces for a host (from the gateway's outcome, or its own contract
# check). forgectl's pinned enum has none of them, so a forgectl reply that carries one is off
# contract and is remapped: it can never spoof a cancellation, feed the timeout counter or look
# like review-watch's own failure. ``partial_results`` is also a real forgectl code and stays.
_RESERVED_CODES: Final = frozenset(
    {
        "cancelled", "timeout", "output_too_large", "spawn_failed", "lower_failed",
        CONTRACT_MISMATCH,
    }
)  # fmt: skip

# tests/schemas/forgectl/defs.json error_code (a test compares them).
FORGECTL_ERROR_CODES: Final = frozenset(
    {
        "internal", "usage", "config_invalid", "invalid_pr", "body_too_large", "method_required",
        "not_found", "vetoed", "auth_required", "permission_denied", "rate_limited",
        "upstream_error", "network_error", "tool_missing", "host_rejected", "outcome_unknown",
        "outcome_partial", "merge_unverified", "invalid_position", "quick_action_ran",
        "approved_stale_head", "wrong_host_response", "audit_unavailable", "audit_failed",
        "partial_results", "unsupported_host_version", "confirmation_required", "escalated",
        "refused",
    }
)  # fmt: skip

_VERSION_NUMBERS: Final = r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\n?"
_VERSION_RES: Final = {
    name: re.compile(re.escape(name) + " " + _VERSION_NUMBERS) for name in PINNED
}
_HOST_RE: Final = GRAMMARS["host"]
_REPO_ID_RE: Final = GRAMMARS["repo_id"]
# The dot-segment exclusion ends at "/" or "#" (as defs.json pr does), not "$".
_PR_RE: Final = re.compile(
    _HOST_RE.pattern + r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}"
)
# Local on purpose: a looser, different grammar from sanitize's account_id (a bare forgectl
# account id, not <host>:<id>); it fails closed.
_ACCOUNT_ID_RE: Final = re.compile(r"[A-Za-z0-9:/_=-]{1,128}")
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TS_RE: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)
_BACKENDS: Final = frozenset({"github", "gitlab"})
_LOWER: Final = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_lower(text: str) -> str:
    """ASCII case folding only (no Unicode folding), the one fold used to compare references."""
    return text.translate(_LOWER)


# --- strict reading of forgectl's output ------------------------------------------------------


def _mismatch(field_name: str, kind: str, value: object) -> LowerContractMismatch:
    return LowerContractMismatch(TOOL, field_name, kind, value)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_constant(name: str) -> Any:
    raise ValueError(f"constant {name}")


def load_json(text: str, what: str) -> Any:
    """Parse ``text`` or raise a contract mismatch: no duplicate keys, NaN or Infinity, no
    absurd nesting."""
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise _mismatch(what, "json", "<unparseable>") from None


def _obj(value: object, what: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise _mismatch(what, "object", value)
    return value


def _list(value: object, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise _mismatch(what, "array", value)
    return value


def _need(doc: Mapping[str, Any], key: str, what: str) -> Any:
    if key not in doc:
        raise _mismatch(f"{what}.{key}", "missing", None)
    return doc[key]


def _bool_or_none(value: object, what: str) -> bool | None:
    if value is not None and not isinstance(value, bool):
        raise _mismatch(what, "boolean", value)
    return value


def _bool(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise _mismatch(what, "boolean", value)
    return value


def _account_id(value: object, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _ACCOUNT_ID_RE.fullmatch(value) is None:
        raise _mismatch(what, "account_id", value)
    return value


def _text(value: object, what: str, limit: int) -> str | None:
    """Untrusted display text (a login, ``me``): null or a non-empty string of at most ``limit``
    characters, returned raw. Only a non-string or an empty or huge one is off-contract; what is
    printed or stored goes through :func:`_display`."""
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise _mismatch(what, "login", value)
    return value


def _display(text: str) -> str:
    """One printable line, capped: the form in which a login is kept."""
    return safe_line(text, _MAX_LOGIN_CHARS)


def _host(value: object, what: str) -> str:
    if not isinstance(value, str) or not _valid_host(value):
        raise _mismatch(what, "host", value)
    return value


def _valid_host(value: str) -> bool:
    return len(value) <= 261 and _HOST_RE.fullmatch(value) is not None


def _error_code(value: object, what: str) -> str:
    """A forgectl error code. One of the known codes, or a newer one with the code shape (kept
    as the host's failure code); anything else is off-contract."""
    if not isinstance(value, str) or _ERROR_CODE_RE.fullmatch(value) is None:
        raise _mismatch(what, "error_code", value)
    return value


# --- results ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class HostFailure:
    """A host that could not be read this cycle (a poll ``errors[]`` entry). Nothing is inferred
    from it and no item of the host changes."""

    host: str
    code: str
    message: str
    key: str | None = None  # details.key, for config_invalid
    retry_after: float | None = None
    cancelled: bool = False  # set only from the gateway's CANCELLED outcome, never from a code


@dataclass(frozen=True)
class Identity:
    """The account forgectl acts as on one host (``whoami``): the review account."""

    host: str
    backend: str
    login: str  # untrusted display text
    account_id: str  # the reviewer key part: opaque, compared exactly

    @property
    def key(self) -> str:
        """``<host>/<account id>``: the account id is only unique within its host. A host never
        contains ``/``, so the first ``/`` splits the key unambiguously."""
        return f"{self.host}/{self.account_id}"

    def is_me(self, account_id: object) -> bool:
        """Exact comparison of two account ids of this host (never by login or with folding)."""
        return isinstance(account_id, str) and account_id == self.account_id


@dataclass(frozen=True)
class Candidate:
    """One listed review request, with only the fields later stages read. No title or body is
    kept (interface: Untrusted text)."""

    pr: str
    pr_id: str
    repo: str
    number: int
    draft: bool
    updated_at: str
    head_sha: str
    head_is_fork: bool | None
    author_id: str | None
    author_login: str | None  # untrusted display text
    author_is_bot: bool | None


@dataclass(frozen=True)
class HostListing:
    host: str
    identity: Identity
    candidates: tuple[Candidate, ...]  # in scope and, with a repo filter, matching it
    complete: bool  # false: nothing may be inferred from an absence
    listed: int  # everything forgectl returned for the host
    out_of_scope: int  # counted over the whole listing, not recorded
    repo_filtered: int  # in scope but not the --repo value
    repo_filter: str | None
    seen_repos: frozenset[str]  # every listed repo id, scope and filter aside


# --- cycle health -----------------------------------------------------------------------------


class CycleHealth:
    """One cycle's host health and clock: two timeouts or a ``rate_limited`` skip a host for the
    rest of the cycle; ``deadline`` is an absolute value of ``clock`` (the snapshots stop at it)."""

    def __init__(
        self,
        *,
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.deadline = deadline
        self._clock = clock
        self._timeouts: dict[str, int] = {}
        self._blocked: dict[str, str] = {}
        self._retry_after: dict[str, float | None] = {}

    def expired(self) -> bool:
        return self.deadline is not None and self._clock() >= self.deadline

    def skipped(self, host: str) -> bool:
        return host in self._blocked

    def blocked_code(self, host: str) -> str | None:
        return self._blocked.get(host)

    def blocked_retry_after(self, host: str) -> float | None:
        return self._retry_after.get(host)

    def note_failure(self, host: str, code: str, retry_after: float | None = None) -> None:
        if code == "rate_limited":
            self._blocked[host] = code
            self._retry_after[host] = retry_after
        elif code == "timeout":
            count = self._timeouts.get(host, 0) + 1
            self._timeouts[host] = count
            if count >= TIMEOUTS_TO_SKIP:
                self._blocked[host] = code


# --- calling forgectl -------------------------------------------------------------------------


def _retry_after(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0 <= value <= MAX_RETRY_AFTER:
        return None
    return float(value)


def _failure(
    host: str,
    code: str,
    message: object,
    health: CycleHealth,
    *,
    key: str | None = None,
    retry_after: float | None = None,
    cancelled: bool = False,
) -> HostFailure:
    health.note_failure(host, code, retry_after)
    text = message if isinstance(message, str) and message else f"forgectl: {code}"
    return HostFailure(host, code, safe_line(text, MESSAGE_MAX), key, retry_after, cancelled)


def _forgectl_failure(
    host: str,
    code: str,
    message: object,
    health: CycleHealth,
    *,
    retry_after: float | None = None,
) -> HostFailure:
    """A failure forgectl reported. A code review-watch reserves for itself is not believed:
    the host fails as a contract mismatch (this host only)."""
    if code in _RESERVED_CODES:
        return _failure(
            host, CONTRACT_MISMATCH, f"forgectl reported the reserved code {code}", health
        )
    return _failure(host, code, message, health, retry_after=retry_after)


@dataclass(frozen=True)
class _Reply:
    doc: Mapping[str, Any] | None
    failure: HostFailure | None
    partial: bool = False  # exit 12 with a document (some host failed)


def _call(
    cmd: Sequence[str],
    args: Sequence[str],
    host: str,
    health: CycleHealth,
    cancel: threading.Event | None,
    timeout: float | None = None,
) -> _Reply:
    blocked = health.blocked_code(host)
    if blocked is not None:
        return _Reply(
            None,
            _failure(
                host,
                blocked,
                "host skipped for the rest of the cycle",
                health,
                retry_after=health.blocked_retry_after(host),
            ),
        )
    result = gateway.forgectl(cmd, args, cancel=cancel, timeout=timeout)
    err = from_gateway_result(TOOL, result)
    if err is not None:
        if result.outcome is gateway.Outcome.NOT_FOUND:
            raise err  # no forgectl at all: nothing can run (exit 12 tool_missing)
        return _Reply(
            None,
            _failure(
                host,
                result.outcome.value,
                f"forgectl {result.outcome.value}",
                health,
                cancelled=result.outcome is gateway.Outcome.CANCELLED,
            ),
        )
    if result.returncode == 0:
        return _Reply(_obj(load_json(result.stdout, "stdout"), "stdout"), None)
    return _nonzero(result, host, health)


def _nonzero(result: gateway.Result, host: str, health: CycleHealth) -> _Reply:
    unreadable = _failure(host, "lower_failed", f"forgectl exited {result.returncode}", health)
    try:
        doc = json.loads(
            result.stdout, object_pairs_hook=_no_duplicates, parse_constant=_no_constant
        )
    except (ValueError, RecursionError):
        return _Reply(None, unreadable)
    if not isinstance(doc, dict):
        return _Reply(None, unreadable)
    if result.returncode == 12 and "error" not in doc and ("items" in doc or "hosts" in doc):
        return _Reply(doc, None, partial=True)
    envelope = doc.get("error")
    if not isinstance(envelope, dict) or "code" not in envelope:
        return _Reply(None, unreadable)
    code = _error_code(envelope["code"], "error.code")
    return _Reply(
        None,
        _forgectl_failure(
            host,
            code,
            envelope.get("message"),
            health,
            retry_after=_retry_after(envelope.get("retry_after")),
        ),
    )


def _doc_errors(
    doc: Mapping[str, Any], host: str, partial: bool, health: CycleHealth
) -> HostFailure | None:
    """A failure when the document reports one (for this host or at all): its items are never
    used then."""
    errors = _list(_need(doc, "errors", "document"), "errors")
    ours: HostFailure | None = None
    for entry in errors:
        item = _obj(entry, "errors[]")
        entry_host = _host(_need(item, "host", "errors[]"), "errors[].host")
        code = _error_code(_need(item, "code", "errors[]"), "errors[].code")
        if entry_host == host and ours is None:
            ours = _forgectl_failure(host, code, item.get("message"), health)
    if ours is not None:
        return ours
    if errors or partial:
        return _failure(host, "partial_results", "forgectl reported partial results", health)
    return None


class VersionKind(enum.Enum):
    """What one ``<tool> --version`` call came to (the shared classifier of the poll preflight,
    the launch probe and ``validate``). Each caller maps the kinds as its own contract says."""

    OK = "ok"  # exited 0 with exactly ``<tool> <major>.<minor>.<patch>``, the pinned major.minor
    MISSING = "missing"  # the program was not found
    SPAWN_FAILED = "spawn_failed"  # it could not be started, or the call was cancelled
    NONZERO = "nonzero"  # it exited with a non-zero status
    UNPARSEABLE = "unparseable"  # it exited 0 with any other output
    OVER_CAP = "over_cap"  # it printed more than the call's output cap
    WRONG_VERSION = "wrong_version"  # a parseable version with another major or minor
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class VersionCheck:
    kind: VersionKind
    version: str | None = None  # the parsed ``X.Y.Z``: set for ``OK`` and ``WRONG_VERSION``


def classify_version(tool: str, result: gateway.Result) -> VersionCheck:
    """The one reading of a ``--version`` call's result (no I/O, never raises on output)."""
    outcome = result.outcome
    if outcome is gateway.Outcome.NOT_FOUND:
        return VersionCheck(VersionKind.MISSING)
    if outcome is gateway.Outcome.TIMEOUT:
        return VersionCheck(VersionKind.TIMEOUT)
    if outcome is gateway.Outcome.OUTPUT_TOO_LARGE:
        return VersionCheck(VersionKind.OVER_CAP)
    if outcome is not gateway.Outcome.EXITED:
        return VersionCheck(VersionKind.SPAWN_FAILED)
    if result.returncode != 0:
        return VersionCheck(VersionKind.NONZERO)
    text = parse_version(tool, result.stdout)
    if text is None:
        return VersionCheck(VersionKind.UNPARSEABLE)
    if not supported_version(tool, text):
        return VersionCheck(VersionKind.WRONG_VERSION, text)
    return VersionCheck(VersionKind.OK, text)


def check_forgectl(cmd: Sequence[str], *, cancel: threading.Event | None = None) -> str:
    """The installed forgectl version, or ``tool_missing`` / ``tool_too_old`` (exit 12)."""
    result = gateway.forgectl(cmd, ["--version"], cancel=cancel)
    check = classify_version(TOOL, result)
    if check.kind is VersionKind.OK:
        assert check.version is not None
        return check.version
    if check.kind is VersionKind.NONZERO:
        raise CliError(
            "failed",
            f"forgectl --version exited {result.returncode}",
            reason="lower_failed",
            details={"tool": TOOL},
            lower_tool=TOOL,
        )
    if check.kind is VersionKind.UNPARSEABLE:
        raise _mismatch("version", "version", result.stdout.strip())
    if check.kind is VersionKind.WRONG_VERSION:
        assert check.version is not None
        raise too_old(TOOL, check.version)
    err = from_gateway_result(TOOL, result)  # missing, spawn failure, cancel, timeout, over cap
    assert err is not None
    raise err


def parse_version(tool: str, stdout: str) -> str | None:
    """``<major>.<minor>.<patch>`` from ``<tool> <major>.<minor>.<patch>[\\n]``, else None (any
    other shape, an overlong or non-canonical number, extra text, a second line)."""
    match = _VERSION_RES[tool].fullmatch(stdout)
    return None if match is None else ".".join(match.groups())


def supported_version(tool: str, text: str) -> bool:
    """Whether ``text`` (from :func:`parse_version`) has the pinned major and minor of ``tool``;
    any patch of it passes (the interface's pinned sibling versions)."""
    found = tuple(int(part) for part in text.split("."))
    return found[:2] == PINNED[tool][:2]


def too_old(tool: str, text: str) -> CliError:
    line = f"{PINNED[tool][0]}.{PINNED[tool][1]}.x"
    return CliError(
        "tool_too_old",
        f"{tool} {text} is not supported; this release needs {tool} {line}",
        reason="tool_too_old",
        details={
            "tool": tool,
            "required": line,
            "found": text,
            "install": f"install {tool} {line}",
        },
    )


# --- identity ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class WhoamiEntry:
    """The checked fields of one ``whoami`` host entry (raw: nothing is judged yet).

    ``login`` and ``me`` are untrusted display text; ``token_source`` is forgectl's enum value
    or None (absent or unknown; poll never reads it)."""

    host: str
    backend: str
    login: str | None
    account_id: str | None
    me: str | None
    me_matches_login: bool | None
    token_source: str | None


_TOKEN_SOURCES: Final = frozenset({"token_env", "token_command", "stored_login", "none"})


def read_whoami(
    cmd: Sequence[str],
    host: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
    timeout: float | None = None,
) -> WhoamiEntry | HostFailure:
    """``forgectl --json whoami --host <host>``, the entry for ``host`` field-checked as
    :func:`resolve_identity` does (it is built on this) but not yet judged usable.

    A forgectl error or a reply that breaks the contract is a :class:`HostFailure` (code
    ``lower_contract_mismatch`` for the contract). ``timeout`` (seconds, at most the forgectl
    read timeout) bounds the call.
    """
    if not _valid_host(host):
        raise ValueError(f"not a valid host: {host!r}")
    health = health or CycleHealth()
    try:
        return _read_whoami(cmd, host, health, cancel, timeout)
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


def _read_whoami(
    cmd: Sequence[str],
    host: str,
    health: CycleHealth,
    cancel: threading.Event | None,
    timeout: float | None,
) -> WhoamiEntry | HostFailure:
    reply = _call(cmd, ["--json", "whoami", "--host", host], host, health, cancel, timeout)
    if reply.failure is not None:
        return reply.failure
    assert reply.doc is not None
    failure = _doc_errors(reply.doc, host, reply.partial, health)
    if failure is not None:
        return failure
    ours = [
        e for e in _list(_need(reply.doc, "hosts", "whoami"), "hosts") if _is_host_entry(e, host)
    ]
    if len(ours) != 1:
        raise _mismatch("hosts", "host entry", f"{len(ours)} entries for the asked host")
    entry = ours[0]
    backend = _need(entry, "backend", "hosts[]")
    if not isinstance(backend, str) or backend not in _BACKENDS:
        raise _mismatch("hosts[].backend", "backend", backend)
    login = _text(_need(entry, "login", "hosts[]"), "hosts[].login", _MAX_ME_CHARS)
    account_id = _account_id(_need(entry, "id", "hosts[]"), "hosts[].id")
    me = _text(_need(entry, "me", "hosts[]"), "hosts[].me", _MAX_ME_CHARS)
    matches = _bool_or_none(_need(entry, "me_matches_login", "hosts[]"), "hosts[].me_matches_login")
    source = entry.get("token_source")
    return WhoamiEntry(
        host, backend, login, account_id, me, matches,
        source if isinstance(source, str) and source in _TOKEN_SOURCES else None,
    )  # fmt: skip


def resolve_identity(
    cmd: Sequence[str],
    host: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> Identity | HostFailure:
    """``forgectl whoami --host <host>``: the account the listing and the posts act as.

    A host-level problem (an error, no identity, ``me`` pinned to another login, a reply that
    breaks the contract) is a :class:`HostFailure`; a contract mismatch is code
    ``lower_contract_mismatch`` for this host only. Only the entry for ``host`` is read: entries
    for other hosts are ignored, never validated and never added to any scope.
    """
    health = health or CycleHealth()
    entry = read_whoami(cmd, host, health=health, cancel=cancel)
    if isinstance(entry, HostFailure):
        return entry
    return identity_of(entry, health)


def identity_failure(entry: WhoamiEntry) -> tuple[str, str, str | None] | None:
    """Why ``entry`` is no usable identity: ``(code, message, key)``, or None when it is one.

    The one place that decides it: no login or id is ``auth_required``; ``me`` null, flagged as
    not matching or another login than the authenticated one is ``config_invalid``."""
    if entry.login is None or entry.account_id is None:
        return ("auth_required", "forgectl has no account for this host", None)
    if (
        entry.me_matches_login is False
        or entry.me is None
        or ascii_lower(entry.me) != ascii_lower(entry.login)
    ):
        return (
            "config_invalid",
            "forgectl's me is not the authenticated login, so the account id would describe "
            "another account",
            "forgectl me",
        )
    return None


def identity_of(entry: WhoamiEntry, health: CycleHealth) -> Identity | HostFailure:
    bad = identity_failure(entry)
    if bad is not None:
        code, message, key = bad
        return _failure(entry.host, code, message, health, key=key)
    assert entry.login is not None and entry.account_id is not None
    return Identity(entry.host, entry.backend, _display(entry.login), entry.account_id)


def _is_host_entry(entry: object, host: str) -> bool:
    """Only an object whose ``host`` is the asked one is ours; anything else is not read."""
    return isinstance(entry, dict) and entry.get("host") == host


# --- scope ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    """The repo-id globs of ``include`` and ``exclude`` (exclude wins, ASCII case folded)."""

    include: tuple[Glob, ...]
    exclude: tuple[Glob, ...]

    @classmethod
    def from_globs(cls, include: Iterable[str], exclude: Iterable[str]) -> Scope:
        return cls(
            tuple(compile_repo_id(p) for p in include), tuple(compile_repo_id(p) for p in exclude)
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> Scope:
        return cls.from_globs(settings.include, settings.exclude)

    def contains(self, repo: str) -> bool:
        try:
            if any(g.matches(repo) for g in self.exclude):
                return False
            return any(g.matches(repo) for g in self.include)
        except InvalidPath:
            return False  # fails closed: an unmatchable id is out of scope


def check_repo_filter(value: str) -> str:
    """Validate ``poll --repo``: a canonical repo id (exit 2 ``usage`` otherwise)."""
    if (
        not isinstance(value, str)
        or len(value) > MAX_REPO_ID_CHARS
        or _REPO_ID_RE.fullmatch(value) is None
    ):
        raise CliError("usage", "--repo takes a repo id: host/<project path>")
    return value


# --- listing ----------------------------------------------------------------------------------


def _timestamp(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 64 or _TS_RE.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value.replace("t", "T").replace("z", "Z"))
    except ValueError:
        return False
    return True


def _candidate(item: object, host: str) -> Candidate:
    doc = _obj(item, "items[]")
    repo = _need(doc, "repo", "items[]")
    if (
        not isinstance(repo, str)
        or len(repo) > MAX_REPO_ID_CHARS
        or not _REPO_ID_RE.fullmatch(repo)
    ):
        raise _mismatch("items[].repo", "repo", repo)
    if repo.split("/", 1)[0] != host:
        raise _mismatch("items[].repo", "host", repo)  # another host than the one asked
    number = _need(doc, "number", "items[]")
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 9999999999:
        raise _mismatch("items[].number", "number", number)
    pr = _need(doc, "pr", "items[]")
    if not isinstance(pr, str) or _PR_RE.fullmatch(pr) is None or pr != f"{repo}#{number}":
        raise _mismatch("items[].pr", "pr", pr)
    pr_id = validate_id("pr_id", _need(doc, "pr_id", "items[]"), lower_tool=TOOL, field="pr_id")
    state = _need(doc, "state", "items[]")
    if state != "open":
        raise _mismatch("items[].state", "state", state)
    draft = _bool(_need(doc, "draft", "items[]"), "items[].draft")
    updated_at = _need(doc, "updated_at", "items[]")
    if not _timestamp(updated_at):
        raise _mismatch("items[].updated_at", "timestamp", updated_at)
    head = _obj(_need(doc, "head", "items[]"), "items[].head")
    sha = _need(head, "sha", "head")
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise _mismatch("items[].head.sha", "sha", sha)
    is_fork = _bool_or_none(_need(head, "is_fork", "head"), "items[].head.is_fork")
    author = _obj(_need(doc, "author", "items[]"), "items[].author")
    author_login = _text(_need(author, "login", "author"), "items[].author.login", _MAX_ME_CHARS)
    return Candidate(
        pr=pr,
        pr_id=pr_id,
        repo=repo,
        number=number,
        draft=draft,
        updated_at=updated_at,
        head_sha=sha,
        head_is_fork=is_fork,
        author_id=_account_id(_need(author, "id", "author"), "items[].author.id"),
        author_login=None if author_login is None else _display(author_login),
        author_is_bot=_bool_or_none(_need(author, "is_bot", "author"), "items[].author.is_bot"),
    )


def list_requests(
    cmd: Sequence[str],
    identity: Identity,
    scope: Scope,
    *,
    repo: str | None = None,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> HostListing | HostFailure:
    """``forgectl prs --review-requested-from me --state open --limit 1000`` for one host.

    ``repo`` (``poll --repo``) filters the listing after it is fetched and after the scope, so it
    can narrow but never widen what a cycle looks at. A host that reports any error yields a
    :class:`HostFailure` and none of its items; so does a reply that breaks the contract (code
    ``lower_contract_mismatch``, for this host only).
    """
    host = identity.host
    health = health or CycleHealth()
    if repo is not None:
        check_repo_filter(repo)
    try:
        return _list_requests(cmd, identity, scope, repo, health, cancel)
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


def _list_requests(
    cmd: Sequence[str],
    identity: Identity,
    scope: Scope,
    repo: str | None,
    health: CycleHealth,
    cancel: threading.Event | None,
) -> HostListing | HostFailure:
    host = identity.host
    args = [
        "--json", "prs", "--host", host, "--review-requested-from", "me",
        "--state", "open", "--limit", str(LISTING_LIMIT),
    ]  # fmt: skip
    reply = _call(cmd, args, host, health, cancel)
    if reply.failure is not None:
        return reply.failure
    assert reply.doc is not None
    doc = reply.doc
    failure = _doc_errors(doc, host, reply.partial, health)
    if failure is not None:
        return failure
    complete = _bool(_need(doc, "complete", "prs"), "complete")
    queried = _list(_need(doc, "hosts_queried", "prs"), "hosts_queried")
    if queried != [host]:
        raise _mismatch("hosts_queried", "hosts", queried[:3])
    items = _list(_need(doc, "items", "prs"), "items")
    if len(items) > LISTING_LIMIT:
        raise _mismatch("items", "count", f"{len(items)} items for --limit {LISTING_LIMIT}")
    wanted = None if repo is None else ascii_lower(repo)
    seen_ids: set[str] = set()
    seen_prs: set[str] = set()
    seen_repos: set[str] = set()
    kept: list[Candidate] = []
    out_of_scope = repo_filtered = 0
    for raw in items:
        cand = _candidate(raw, host)
        folded_pr = ascii_lower(cand.pr)
        if cand.pr_id in seen_ids or folded_pr in seen_prs:
            raise _mismatch("items[]", "duplicate", cand.pr)
        seen_ids.add(cand.pr_id)
        seen_prs.add(folded_pr)
        seen_repos.add(cand.repo)
        if not scope.contains(cand.repo):
            out_of_scope += 1
        elif wanted is not None and ascii_lower(cand.repo) != wanted:
            repo_filtered += 1
        else:
            kept.append(cand)
    return HostListing(
        host=host,
        identity=identity,
        candidates=tuple(kept),
        complete=complete,
        listed=len(items),
        out_of_scope=out_of_scope,
        repo_filtered=repo_filtered,
        repo_filter=repo,
        seen_repos=frozenset(seen_repos),
    )


# --- snapshots --------------------------------------------------------------------------------

_SNAPSHOT_STATES: Final = frozenset({"open", "closed", "merged"})
_INCOMPLETE_PARTS: Final = frozenset({"review_requests", "reviews", "threads", "ci"})


@dataclass(frozen=True)
class Snapshot:
    """One ``forgectl snapshot`` of a candidate, bound to it: same ``pr_id`` and number, on the
    candidate's host. ``pr`` and ``repo`` are the snapshot's own and may differ from the
    candidate's (a rename: the caller logs it); they are checked for the grammar and for
    ``pr == repo#number``.

    ``doc`` is the whole document (untrusted; the fields poll consumes are type-checked, no
    duplicate keys) for the skip rules and item matching. Read it as the
    PR's current state only when :attr:`Taken.current`: ``head_sha`` is the head the snapshot
    saw, which may differ from the listing's, and a lagging replica may show an older state.
    """

    pr: str
    pr_id: str
    repo: str
    number: int
    state: str  # open, closed or merged
    draft: bool
    updated_at: str
    head_sha: str
    complete: bool
    incomplete: tuple[str, ...]  # parts forgectl could not read completely
    doc: Mapping[str, Any]


_REQUEST_STATES: Final = frozenset({"outstanding", "reviewed"})
_REVIEWER_KINDS: Final = frozenset({"user", "team"})
_CI_STATES: Final = frozenset({"passing", "failing", "pending", "none"})


def _opt_text(value: object, what: str) -> None:
    if value is not None and not isinstance(value, str):
        raise _mismatch(what, "string", value)


def _count_or_none(value: object, what: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _mismatch(what, "count", value)


def _check_consumed(doc: Mapping[str, Any]) -> None:
    """Light type checks of the fields ``poll`` reads (the pinned schema, not a dependency): a
    wrong type is this pull request's contract mismatch, never a crash or a silent coercion
    later. Values are not interpreted here."""
    author = _obj(_need(doc, "author", "snapshot"), "author")
    _opt_text(_need(author, "login", "author"), "author.login")
    _account_id(_need(author, "id", "author"), "author.id")
    _bool_or_none(_need(author, "is_bot", "author"), "author.is_bot")
    labels = _list(_need(doc, "labels", "snapshot"), "labels")
    if not all(isinstance(x, str) for x in labels):
        raise _mismatch("labels", "strings", labels[:4])
    _opt_text(_need(doc, "author_association", "snapshot"), "author_association")
    head = _obj(_need(doc, "head", "snapshot"), "head")
    _bool_or_none(_need(head, "is_fork", "head"), "head.is_fork")
    blockers = _list(_need(doc, "blocked_by", "snapshot"), "blocked_by")
    for blocker in blockers:
        if not isinstance(_need(_obj(blocker, "blocked_by[]"), "code", "blocked_by[]"), str):
            raise _mismatch("blocked_by[].code", "string", blocker)
    for key in ("additions", "deletions", "changed_files"):
        _count_or_none(_need(doc, key, "snapshot"), key)
    for review in _list(_need(doc, "reviews", "snapshot"), "reviews"):
        _obj(review, "reviews[]")
    ci = _obj(_need(doc, "ci", "snapshot"), "ci")
    ci_state = _need(ci, "state", "ci")
    if not isinstance(ci_state, str) or ci_state not in _CI_STATES:
        raise _mismatch("ci.state", "state", ci_state)
    _bool(_need(ci, "for_current_head", "ci"), "ci.for_current_head")
    _bool(_need(ci, "complete", "ci"), "ci.complete")
    _list(_need(ci, "checks", "ci"), "ci.checks")
    for entry in _list(_need(doc, "review_requests", "snapshot"), "review_requests"):
        req = _obj(entry, "review_requests[]")
        who = _obj(_need(req, "reviewer", "review_requests[]"), "review_requests[].reviewer")
        if not isinstance(_need(who, "login", "reviewer"), str):
            raise _mismatch("review_requests[].reviewer.login", "string", who["login"])
        _account_id(_need(who, "id", "reviewer"), "review_requests[].reviewer.id")
        kind = _need(who, "kind", "reviewer")
        if not isinstance(kind, str) or kind not in _REVIEWER_KINDS:
            raise _mismatch("review_requests[].reviewer.kind", "kind", kind)
        state = _need(req, "state", "review_requests[]")
        if not isinstance(state, str) or state not in _REQUEST_STATES:
            raise _mismatch("review_requests[].state", "state", state)
        _bool_or_none(_need(req, "code_owner", "review_requests[]"), "review_requests[].code_owner")
        _opt_text(_need(req, "instance", "review_requests[]"), "review_requests[].instance")
        _opt_text(_need(req, "requested_at", "review_requests[]"), "review_requests[].requested_at")


def fetch_snapshot(
    cmd: Sequence[str],
    candidate: Candidate,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> Snapshot | HostFailure:
    """``forgectl snapshot <pr> --json`` for one listed candidate.

    A failure (an error, a timeout, a reply that breaks the contract or is about another pull
    request) is a :class:`HostFailure` for this one read; the caller decides whether it also ends
    the host's snapshots. ``tool_missing`` raises.
    """
    host = candidate.repo.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        return _fetch_snapshot(cmd, candidate, host, health, cancel)
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


def _fetch_snapshot(
    cmd: Sequence[str],
    cand: Candidate,
    host: str,
    health: CycleHealth,
    cancel: threading.Event | None,
) -> Snapshot | HostFailure:
    if len(cand.pr) > MAX_REPO_ID_CHARS + 16 or _PR_RE.fullmatch(cand.pr) is None:
        # Never passed to forgectl (a leading dash would be an option): this PR's failure only.
        return _failure(host, "invalid_pr", "not a valid pull request reference", health)
    reply = _call(cmd, ["--json", "snapshot", cand.pr], host, health, cancel)
    if reply.failure is not None:
        return reply.failure
    assert reply.doc is not None
    if reply.partial:
        return _failure(host, "partial_results", "forgectl reported partial results", health)
    doc = reply.doc
    pr_id = validate_id("pr_id", _need(doc, "pr_id", "snapshot"), lower_tool=TOOL, field="pr_id")
    if pr_id != cand.pr_id:
        raise _mismatch("pr_id", "binding", pr_id)  # a snapshot of another pull request
    number = _need(doc, "number", "snapshot")
    if isinstance(number, bool) or not isinstance(number, int) or number != cand.number:
        raise _mismatch("number", "binding", number)
    # The binding is the pr_id and the number on the candidate's host; the repo path may have been
    # renamed since the listing, so ``repo`` and ``pr`` are checked for their own consistency.
    repo = _need(doc, "repo", "snapshot")
    if (
        not isinstance(repo, str)
        or len(repo) > MAX_REPO_ID_CHARS
        or _REPO_ID_RE.fullmatch(repo) is None
    ):
        raise _mismatch("repo", "repo", repo)
    if ascii_lower(repo.split("/", 1)[0]) != ascii_lower(host):
        raise _mismatch("repo", "binding", repo)
    pr = _need(doc, "pr", "snapshot")
    if not isinstance(pr, str) or _PR_RE.fullmatch(pr) is None or pr != f"{repo}#{number}":
        raise _mismatch("pr", "pr", pr)
    state = _need(doc, "state", "snapshot")
    if not isinstance(state, str) or state not in _SNAPSHOT_STATES:
        raise _mismatch("state", "state", state)
    draft = _bool(_need(doc, "draft", "snapshot"), "draft")
    updated_at = _need(doc, "updated_at", "snapshot")
    if not _timestamp(updated_at):
        raise _mismatch("updated_at", "timestamp", updated_at)
    head = _obj(_need(doc, "head", "snapshot"), "head")
    sha = _need(head, "sha", "head")
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise _mismatch("head.sha", "sha", sha)
    complete = _bool(_need(doc, "complete", "snapshot"), "complete")
    raw_incomplete = _list(_need(doc, "incomplete", "snapshot"), "incomplete")
    incomplete = tuple(str(x) for x in raw_incomplete if isinstance(x, str))
    if (
        len(incomplete) != len(raw_incomplete)
        or len(set(incomplete)) != len(incomplete)
        or not set(incomplete) <= _INCOMPLETE_PARTS
        or complete == bool(incomplete)
    ):
        raise _mismatch("incomplete", "parts", raw_incomplete[:4])
    _check_consumed(doc)
    return Snapshot(
        pr=pr, pr_id=pr_id, repo=repo, number=cand.number, state=state, draft=draft,
        updated_at=updated_at, head_sha=sha, complete=complete, incomplete=incomplete, doc=doc,
    )  # fmt: skip


@dataclass(frozen=True)
class PrRead:
    """One ``forgectl show`` of a pull request, bound to the item it was asked for: the same
    ``pr_id``, a state of ``open``, ``closed`` or ``merged``. Only what the item closure reads
    is kept (no title, no body)."""

    pr: str
    pr_id: str
    state: str
    # What staleness compares (issue #24). None when the reply did not carry a usable value:
    # an unknown fact never marks a round stale, restores one or closes anything.
    head_sha: str | None = None
    base_ref: str | None = None
    # Fact binding (gate, #33) also reads these two; None when absent or not a boolean.
    base_is_default: bool | None = None
    head_is_fork: bool | None = None


def _bool_at(doc: Mapping[str, Any], key: str, leaf: str) -> bool | None:
    node = doc.get(key)
    value = node.get(leaf) if isinstance(node, dict) else None
    return value if isinstance(value, bool) else None


def _read_head(doc: Mapping[str, Any]) -> str | None:
    head = doc.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    return sha if isinstance(sha, str) and _SHA_RE.fullmatch(sha) else None


def _read_base(doc: Mapping[str, Any]) -> str | None:
    base = doc.get("base")
    ref = base.get("ref") if isinstance(base, dict) else None
    if isinstance(ref, str) and 0 < len(ref) <= 256 and "\x00" not in ref:
        return ref
    return None


def fetch_pr_read(
    cmd: Sequence[str],
    pr: str,
    pr_id: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> PrRead | HostFailure:
    """``forgectl show <pr> --json`` for a stored item's pull request (item closure).

    A failure (an error, a timeout, a reply that breaks the contract or names another
    ``pr_id``) is a :class:`HostFailure` for this one read; nothing is inferred from it.
    ``tool_missing`` raises.
    """
    host = pr.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        if len(pr) > MAX_REPO_ID_CHARS + 16 or _PR_RE.fullmatch(pr) is None:
            return _failure(host, "invalid_pr", "not a valid pull request reference", health)
        reply = _call(cmd, ["--json", "show", pr], host, health, cancel)
        if reply.failure is not None:
            return reply.failure
        assert reply.doc is not None
        if reply.partial:
            return _failure(host, "partial_results", "forgectl reported partial results", health)
        doc = reply.doc
        got_id = validate_id("pr_id", _need(doc, "pr_id", "show"), lower_tool=TOOL, field="pr_id")
        if got_id != pr_id:
            raise _mismatch("pr_id", "binding", got_id)
        state = _need(doc, "state", "show")
        if not isinstance(state, str) or state not in _SNAPSHOT_STATES:
            raise _mismatch("state", "state", state)
        return PrRead(
            pr=pr,
            pr_id=got_id,
            state=state,
            head_sha=_read_head(doc),
            base_ref=_read_base(doc),
            base_is_default=_bool_at(doc, "base", "is_default"),
            head_is_fork=_bool_at(doc, "head", "is_fork"),
        )
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


MAX_FILES_LISTED: Final = 100_000


@dataclass(frozen=True)
class FilesRead:
    """One ``forgectl files`` reply, bound to the pull request it was asked for. The paths are
    untrusted text; they are only matched (``tiers``) and never printed."""

    pr: str
    head_sha: str
    files: tuple[tiers.FileFact, ...]
    files_complete: bool
    changed_files: int | None


def _file_fact(entry: object) -> tiers.FileFact:
    item = _obj(entry, "files[]")
    path = _need(item, "path", "files[]")
    previous = _need(item, "previous_path", "files[]")
    status = _need(item, "status", "files[]")
    if not isinstance(path, str) or not path:
        raise _mismatch("files[].path", "string", path)
    if previous is not None and not isinstance(previous, str):
        raise _mismatch("files[].previous_path", "string", previous)
    if not isinstance(status, str):
        raise _mismatch("files[].status", "string", status)
    counts: list[int | None] = []
    for key in ("additions", "deletions"):
        value = _need(item, key, "files[]")
        _count_or_none(value, f"files[].{key}")
        counts.append(value)
    return tiers.FileFact(path, previous, status, counts[0], counts[1])


def fetch_files(
    cmd: Sequence[str],
    pr: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> FilesRead | HostFailure:
    """``forgectl files <pr> --json`` (the creation tier reads it once). A failure of any kind
    is a :class:`HostFailure` for this read; the caller fails closed (tier 3). ``tool_missing``
    raises."""
    host = pr.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        if len(pr) > MAX_REPO_ID_CHARS + 16 or _PR_RE.fullmatch(pr) is None:
            return _failure(host, "invalid_pr", "not a valid pull request reference", health)
        reply = _call(cmd, ["--json", "files", pr], host, health, cancel)
        if reply.failure is not None:
            return reply.failure
        assert reply.doc is not None
        if reply.partial:
            return _failure(host, "partial_results", "forgectl reported partial results", health)
        doc = reply.doc
        if _need(doc, "pr", "files") != pr:
            raise _mismatch("pr", "binding", _need(doc, "pr", "files"))
        sha = _need(doc, "head_sha", "files")
        if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
            raise _mismatch("head_sha", "sha", sha)
        entries = _list(_need(doc, "files", "files"), "files")
        if len(entries) > MAX_FILES_LISTED:
            raise _mismatch("files", "count", len(entries))
        complete = _bool(_need(doc, "files_complete", "files"), "files_complete")
        changed = _need(doc, "changed_files", "files")
        _count_or_none(changed, "changed_files")
        return FilesRead(pr, sha, tuple(_file_fact(e) for e in entries), complete, changed)
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


# --- the revert detector's reads (issue #44) --------------------------------------------------

MAX_TITLE_CHARS: Final = 4096
_REVERT_STATES: Final = frozenset({"open", "closed", "merged"})
_COMPARE_STATUSES: Final = frozenset({"ahead", "behind", "diverged", "identical", "unavailable"})


_ARITHMETIC_MARGIN_DAYS: Final = 1000  # far more than revert.window plus revert.settle


def parse_instant(value: object) -> datetime | None:
    """A forgectl RFC 3339 time with an offset as an aware moment, else None."""
    if not _timestamp(value):
        return None
    assert isinstance(value, str)
    try:
        moment = datetime.fromisoformat(value.replace("t", "T").replace("z", "Z"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    # at the calendar's edge the detector's arithmetic overflows: no evidence
    if not _has_arithmetic_margin(moment):
        return None
    return moment


def _has_arithmetic_margin(moment: datetime) -> bool:
    """True when ``moment`` can move by the margin both ways without leaving the calendar."""
    try:
        utc = moment.astimezone(UTC)
        margin = timedelta(days=_ARITHMETIC_MARGIN_DAYS)
        # Evaluated only for the OverflowError they raise at the calendar's edge.
        _ = utc + margin
        _ = utc - margin
    except (OverflowError, ValueError):
        return False
    return True


@dataclass(frozen=True)
class MergedRead:
    """One ``forgectl show`` of a pull request for the revert detector, bound to the pull request
    it was asked for. ``title`` is untrusted text kept in memory for one comparison: it is not in
    the repr and nothing here stores, logs or prints it. ``merged_at``, ``merged_head_sha`` and
    ``merge_commit_sha`` are set only for a merged pull request (and then always)."""

    pr: str
    pr_id: str
    repo_id: str
    state: str
    base_ref: str | None
    title: str | None = field(default=None, repr=False)
    merged_at: datetime | None = None
    merged_head_sha: str | None = None
    merge_commit_sha: str | None = None


def _sha40(value: object, what: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise _mismatch(what, "sha", value)
    return value


def fetch_merged_read(
    cmd: Sequence[str],
    pr: str,
    pr_id: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> MergedRead | HostFailure:
    """``forgectl show <pr> --json`` for the revert detector: state, ``repo_id``, ``base.ref``,
    ``title`` and, for a merged pull request, ``merged_at``, ``merged_head_sha`` and
    ``merge_commit_sha`` (each required then). A failure or any off-contract value is a
    :class:`HostFailure` for this one read; nothing is inferred from it."""
    host = pr.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        if len(pr) > MAX_REPO_ID_CHARS + 16 or _PR_RE.fullmatch(pr) is None:
            return _failure(host, "invalid_pr", "not a valid pull request reference", health)
        reply = _call(cmd, ["--json", "show", pr], host, health, cancel)
        if reply.failure is not None:
            return reply.failure
        assert reply.doc is not None
        if reply.partial:
            return _failure(host, "partial_results", "forgectl reported partial results", health)
        doc = reply.doc
        if _need(doc, "pr", "show") != pr:
            raise _mismatch("pr", "binding", "<other>")
        got_id = validate_id("pr_id", _need(doc, "pr_id", "show"), lower_tool=TOOL, field="pr_id")
        if got_id != pr_id:
            raise _mismatch("pr_id", "binding", got_id)
        repo_id = _need(doc, "repo_id", "show")
        if not isinstance(repo_id, str) or not 1 <= len(repo_id) <= 256 or "\x00" in repo_id:
            raise _mismatch("repo_id", "repo_id", "<invalid>")
        state = _need(doc, "state", "show")
        if not isinstance(state, str) or state not in _REVERT_STATES:
            raise _mismatch("state", "state", state)
        title = _need(doc, "title", "show")
        if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
            raise _mismatch("title", "title", "<invalid>")
        merged_at = merged_head = merge_commit = None
        if state == "merged":
            merged_at = parse_instant(_need(doc, "merged_at", "show"))
            if merged_at is None:
                raise _mismatch("merged_at", "timestamp", "<invalid>")
            merged_head = _sha40(_need(doc, "merged_head_sha", "show"), "merged_head_sha")
            merge_commit = _sha40(_need(doc, "merge_commit_sha", "show"), "merge_commit_sha")
        return MergedRead(
            pr=pr, pr_id=got_id, repo_id=repo_id, state=state, base_ref=_read_base(doc),
            title=title, merged_at=merged_at, merged_head_sha=merged_head,
            merge_commit_sha=merge_commit,
        )  # fmt: skip
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


@dataclass(frozen=True)
class MergedItem:
    """One entry of a merged listing: the reference, ids and the untrusted title (never printed)."""

    pr: str
    pr_id: str
    repo_id: str
    updated_at: datetime
    title: str = field(repr=False)


@dataclass(frozen=True)
class MergedListing:
    """``forgectl prs --repo <id> --state merged --updated-since <t> --limit 1000``. ``complete`` is
    false when the host cut the list: an absence in it then means nothing."""

    repo: str
    complete: bool
    items: tuple[MergedItem, ...]


def list_merged(
    cmd: Sequence[str],
    repo: str,
    since: datetime,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> MergedListing | HostFailure:
    """The merged pull requests of one repository updated since ``since``. A host error, a cut
    that carries errors, a duplicate or an item that breaks the contract is a
    :class:`HostFailure` (no item is used then)."""
    host = repo.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        if len(repo) > MAX_REPO_ID_CHARS or _REPO_ID_RE.fullmatch(repo) is None:
            return _failure(host, "invalid_repo", "not a valid repository id", health)
        stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        args = [
            "--json", "prs", "--repo", repo, "--state", "merged", "--updated-since", stamp,
            "--limit", str(LISTING_LIMIT),
        ]  # fmt: skip
        reply = _call(cmd, args, host, health, cancel)
        if reply.failure is not None:
            return reply.failure
        assert reply.doc is not None
        doc = reply.doc
        failure = _doc_errors(doc, host, reply.partial, health)
        if failure is not None:
            return failure
        complete = _bool(_need(doc, "complete", "prs"), "complete")
        queried = _list(_need(doc, "hosts_queried", "prs"), "hosts_queried")
        if queried != [host]:
            raise _mismatch("hosts_queried", "hosts", queried[:3])
        raw_items = _list(_need(doc, "items", "prs"), "items")
        if len(raw_items) > LISTING_LIMIT:
            raise _mismatch("items", "count", f"{len(raw_items)} items")
        items: list[MergedItem] = []
        seen_ids: set[str] = set()
        for raw in raw_items:
            entry = _obj(raw, "items[]")
            item_repo = _need(entry, "repo", "items[]")
            if not isinstance(item_repo, str) or ascii_lower(item_repo) != ascii_lower(repo):
                raise _mismatch("items[].repo", "repo", "<other>")
            number = _need(entry, "number", "items[]")
            if (
                isinstance(number, bool)
                or not isinstance(number, int)
                or not 1 <= number <= 9999999999
            ):
                raise _mismatch("items[].number", "number", number)
            pr = _need(entry, "pr", "items[]")
            if (
                not isinstance(pr, str)
                or _PR_RE.fullmatch(pr) is None
                or pr != f"{item_repo}#{number}"
            ):
                raise _mismatch("items[].pr", "pr", "<invalid>")
            pr_id = validate_id(
                "pr_id", _need(entry, "pr_id", "items[]"), lower_tool=TOOL, field="pr_id"
            )
            if pr_id in seen_ids:
                raise _mismatch("items[]", "duplicate", "<pr_id>")
            seen_ids.add(pr_id)
            if _need(entry, "state", "items[]") != "merged":
                raise _mismatch("items[].state", "state", "<other>")
            repo_id = _need(entry, "repo_id", "items[]")
            if not isinstance(repo_id, str) or not 1 <= len(repo_id) <= 256 or "\x00" in repo_id:
                raise _mismatch("items[].repo_id", "repo_id", "<invalid>")
            title = _need(entry, "title", "items[]")
            if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
                raise _mismatch("items[].title", "title", "<invalid>")
            updated = parse_instant(_need(entry, "updated_at", "items[]"))
            if updated is None:
                raise _mismatch("items[].updated_at", "timestamp", "<invalid>")
            items.append(MergedItem(pr, pr_id, repo_id, updated, title))
        return MergedListing(repo, complete, tuple(items))
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


def fetch_compare(
    cmd: Sequence[str],
    pr: str,
    from_sha: str,
    to_sha: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> str | HostFailure:
    """``forgectl compare --no-diff <pr> --from <sha> --to <sha>``: the ``status`` (``ahead``,
    ``behind``, ``diverged``, ``identical`` or ``unavailable``). The answer must repeat both shas
    and the pull request and carry no ``diff`` key (``--no-diff``)."""
    host = pr.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        if len(pr) > MAX_REPO_ID_CHARS + 16 or _PR_RE.fullmatch(pr) is None:
            return _failure(host, "invalid_pr", "not a valid pull request reference", health)
        _sha40(from_sha, "from_sha")
        _sha40(to_sha, "to_sha")
        args = ["--json", "compare", "--no-diff", pr, "--from", from_sha, "--to", to_sha]
        reply = _call(cmd, args, host, health, cancel)
        if reply.failure is not None:
            return reply.failure
        assert reply.doc is not None
        if reply.partial:
            return _failure(host, "partial_results", "forgectl reported partial results", health)
        doc = reply.doc
        if _need(doc, "pr", "compare") != pr:
            raise _mismatch("pr", "binding", "<other>")
        if (
            _need(doc, "from_sha", "compare") != from_sha
            or _need(doc, "to_sha", "compare") != to_sha
        ):
            raise _mismatch("sha", "binding", "<other>")
        if "diff" in doc:
            raise _mismatch("diff", "unexpected", "<present>")
        status = _need(doc, "status", "compare")
        if not isinstance(status, str) or status not in _COMPARE_STATUSES:
            raise _mismatch("status", "status", status)
        return status
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


@dataclass(frozen=True)
class DiffRead:
    """One ``forgectl diff`` answer: the unified diff text (untrusted, kept in memory for one
    comparison, never in the repr) bound to the head sha it was taken at."""

    pr: str
    head_sha: str
    text: str = field(repr=False)


def fetch_diff(
    cmd: Sequence[str],
    pr: str,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> DiffRead | HostFailure:
    """``forgectl diff <pr> --json``. A refusal (``too_large``) or any off-contract answer is a
    :class:`HostFailure`."""
    host = pr.split("/", 1)[0]
    health = health or CycleHealth()
    try:
        if len(pr) > MAX_REPO_ID_CHARS + 16 or _PR_RE.fullmatch(pr) is None:
            return _failure(host, "invalid_pr", "not a valid pull request reference", health)
        reply = _call(cmd, ["--json", "diff", pr], host, health, cancel)
        if reply.failure is not None:
            return reply.failure
        assert reply.doc is not None
        if reply.partial:
            return _failure(host, "partial_results", "forgectl reported partial results", health)
        doc = reply.doc
        if _need(doc, "pr", "diff") != pr:
            raise _mismatch("pr", "binding", "<other>")
        head = _sha40(_need(doc, "head_sha", "diff"), "head_sha")
        for key in ("base_sha", "merge_base_sha"):
            value = _need(doc, key, "diff")
            if value is not None:
                _sha40(value, key)
        text = _need(doc, "diff", "diff")
        if not isinstance(text, str):
            raise _mismatch("diff", "string", "<invalid>")
        return DiffRead(pr, head, text)
    except LowerContractMismatch as exc:
        return _failure(host, CONTRACT_MISMATCH, str(exc), health)


# --- the cycle's discovery --------------------------------------------------------------------


@dataclass(frozen=True)
class Discovery:
    hosts: tuple[str, ...]  # the configured hosts, in order
    listings: tuple[HostListing, ...] = ()
    failures: tuple[HostFailure, ...] = ()
    unvisited: tuple[str, ...] = ()  # hosts the deadline reached before they were read
    deadline_hit: bool = False
    cancelled: bool = False  # the cancel event stopped the cycle; the rest is in ``unvisited``

    @property
    def all_failed(self) -> bool:
        """Every configured host failed (``all_hosts_failed``, exit 12, is the caller's)."""
        return bool(self.failures) and not self.listings and not self.unvisited


def discover(
    cmd: Sequence[str],
    hosts: Sequence[str],
    scope: Scope,
    *,
    repo: str | None = None,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> Discovery:
    """Identity and listing for each configured host, in order, each host on its own.

    Only ``hosts`` are asked about. A failing host (a contract mismatch in its reply included)
    is reported and the others continue; only ``tool_missing`` raises. A cancelled call is not a
    host failure: the loop stops and the host and the rest are ``unvisited``. Writes nothing.
    """
    configured = tuple(hosts)
    for h in configured:
        if not _valid_host(h):
            raise ValueError(f"not a valid host: {h!r}")
    if len(set(configured)) != len(configured):
        raise ValueError("duplicate host in the configured hosts")
    if repo is not None:
        check_repo_filter(repo)
    health = health or CycleHealth()
    listings: list[HostListing] = []
    failures: list[HostFailure] = []
    unvisited: list[str] = []
    cancelled = deadline_hit = False
    for index, host in enumerate(configured):
        if health.expired():
            deadline_hit = True
            unvisited.append(host)
            continue
        who = resolve_identity(cmd, host, health=health, cancel=cancel)
        if isinstance(who, HostFailure):
            if who.cancelled:
                cancelled = True
                unvisited.extend(configured[index:])
                break
            failures.append(who)
            continue
        if health.expired():
            deadline_hit = True
            unvisited.append(host)
            continue
        got = list_requests(cmd, who, scope, repo=repo, health=health, cancel=cancel)
        if isinstance(got, HostFailure):
            if got.cancelled:
                cancelled = True
                unvisited.extend(configured[index:])
                break
            failures.append(got)
        else:
            listings.append(got)
    return Discovery(
        hosts=configured,
        listings=tuple(listings),
        failures=tuple(failures),
        unvisited=tuple(unvisited),
        deadline_hit=deadline_hit,
        cancelled=cancelled,
    )


def unmatched_repo_keys(keys: Iterable[str], discovery: Discovery) -> list[str]:
    """Config ``repos`` keys that no listed request matches (exact ids), for ``status``.

    A key of a host that failed, was not reached or listed incompletely is left out: an absence
    there proves nothing. A key of a host that is not configured never matches and is reported.
    """
    complete = {x.host: x for x in discovery.listings if x.complete}
    unknown = set(discovery.hosts)
    out: list[str] = []
    for key in keys:
        host = key.split("/", 1)[0]
        if host not in unknown:
            out.append(key)
        elif host in complete and key not in complete[host].seen_repos:
            out.append(key)
    return sorted(out)
