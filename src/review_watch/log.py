"""``log.jsonl``: the public event log, plus the append, lock and read machinery ``audit`` shares.

What lives here (issue #9): the validated, sanitized, size-capped record writer for
``log.jsonl``; ``log.lock`` and :func:`log_lock`, the only way to take it (``prune`` rewrites the
log through :meth:`LockedLog.rewrite`, never by reimplementing the lock); the bounded, torn-line
tolerant reader; and :class:`Spec`, the small table-driven validator that mirrors the field
grammars of ``schemas/`` (``jsonschema`` is a development dependency only, so the tables live in
code and tests compare them with the schemas).

Rules this module keeps:

* A record is built from known fields only. Every field is checked against its :class:`Spec`
  (enum, pattern, integer range, nullability, array length); a value outside it raises
  :class:`LogRecordInvalid` and writes nothing. Pattern and enum fields are refused, never
  sanitized; free text is sanitized (``sanitize_text``) and its length checked afterwards.
  The whole line is capped at ``MAX_RECORD_BYTES`` and ASCII-escaped; nothing is ever truncated
  to fit.
* Every ``log.jsonl`` append takes an exclusive ``flock`` on ``log.lock`` (opened by path,
  ``O_NOFOLLOW``, identity re-checked after the lock is won, so a replaced lock file never gives
  two holders), opens ``log.jsonl`` by path, and writes the line with one ``write`` on an
  ``O_APPEND`` descriptor. The wait is bounded and ends in :class:`LogBusy`. ``flock`` dies with
  its holder, so there is no stale lock. The lock is per open file description: it is not
  re-entrant, not even inside one process (a writer called while its own process holds the lock
  waits until :class:`LogBusy`).
* ``ts`` is taken under the lock and never goes back: it is clamped up to the last record's
  ``ts``, but only when that ``ts`` is no later than the clock plus 24 hours. A last ``ts``
  further ahead (a clock that was once wrong, or a hostile line) is not trusted: the real clock
  is used, so one bad line cannot freeze every later record.
* A torn last line (a crash mid-write) is never extended: the next append starts a new line, and
  readers skip lines that are not a JSON object (deeply nested lines and ``NaN``/``Infinity``
  constants count as garbage).
* A write that fails (disk full, I/O error) raises a typed error and rolls the file back to its
  size before the write; nothing is lost silently.
* ``log.jsonl`` appends are not ``fsync``-ed (a lost tail after a power cut is acceptable for a
  diagnostic log); ``audit.jsonl`` is (see ``audit``).
* Files are opened ``O_NOFOLLOW | O_NONBLOCK`` and checked to be regular files, so a FIFO put in
  place of a state file is refused instead of blocking.
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, Final

from review_watch import store as _store
from review_watch.sanitize import (
    check_host_limits,
    check_pr_limits,
    dumps_ascii,
    sanitize_text,
)
from review_watch.store import (
    StateUnsafe,
    StoreError,
    StoreInputError,
    check_private_dir,
    create_private_file,
    prepare_state_dir,
    state_dir,
    utc_now,
)

LOG_FILE: Final = "log.jsonl"
LOCK_FILE: Final = "log.lock"
MAX_READ_BYTES: Final = 64 * 1024 * 1024  # awkit reads the last 64 MiB of each file
MAX_RECORD_BYTES: Final = 64 * 1024  # one encoded line, newline included
LOCK_TIMEOUT_S: Final = 10.0
STRING_LIMIT: Final = 256  # input characters per free-text string, before marking
MAX_INT: Final = 2**53
MAX_FUTURE_PREVIOUS: Final = timedelta(hours=24)  # a last ts further ahead is not trusted
LEVELS: Final = ("debug", "info", "warn", "error")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_MAX_PATTERN_INPUT: Final = 400  # no regex runs over a longer string
_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK

# --- errors -----------------------------------------------------------------------------


class LogError(StoreError):
    """Base of every log or audit failure that is not the caller's mistake (exit 12)."""

    exit_code = 12
    code = "failed"
    reason = "log_error"


class LogBusy(LogError):
    """``log.lock`` was held past the bounded wait."""

    reason = "log_busy"


class LogIOError(LogError):
    """The operating system refused a write or read; ``log_disk_full`` for a full disk or quota."""

    reason = "log_io"


class LogInternalError(StoreError):
    """A programmer error (an API used wrongly); exit 1 ``internal``, never a state failure."""

    exit_code = 1
    code = "internal"
    reason = "log_internal"


class LogRecordInvalid(StoreInputError):
    """A record, field or argument is not allowed; nothing was written."""

    reason = "invalid_record"


class LogRecordTooLarge(LogRecordInvalid):
    """The encoded record exceeds ``MAX_RECORD_BYTES``; it is refused, never truncated."""

    reason = "record_too_large"


def _io_error(error: OSError, path: Path) -> StoreError:
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return LogIOError(f"no space left for {path}: {error.strerror}", reason="log_disk_full")
    if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EPERM, errno.EISDIR):
        return _store.map_oserror(error, path)
    return LogIOError(f"cannot use {path}: {error.strerror or error}")


# --- field specs (the code's copy of the schemas' grammars) -------------------------------------


@dataclass(frozen=True, eq=False)
class Spec:
    """One field's grammar. :meth:`check` returns the value to store or raises
    :class:`LogRecordInvalid` (the message never repeats the value). :meth:`schema` is the
    normalized JSON-schema fragment the spec stands for; tests compare it with ``schemas/``.
    """

    kind: str  # enum, pattern, ts, int, bool, str, str_or_bool, array, object
    nullable: bool = False
    values: tuple[Any, ...] = ()
    pattern: re.Pattern[str] | None = None
    in_schema: bool = True  # False: the code is stricter than the schema's pattern
    minimum: int | None = None
    max_length: int | None = None
    max_items: int | None = None
    item: Spec | None = None
    fields: Mapping[str, Spec] = field(default_factory=lambda: {})
    # Extra schema keywords (a pattern's limits in an ``allOf``) and the code check they stand for.
    extra: Mapping[str, Any] = field(default_factory=lambda: {})
    limits: Callable[[str], None] | None = None

    def optional(self) -> Spec:
        return Spec(**{**self.__dict__, "nullable": True})

    def check(self, value: object, name: str = "value") -> Any:
        if value is None:
            if self.nullable:
                return None
            raise LogRecordInvalid(f"{name} must not be null")
        return getattr(self, f"_check_{self.kind}")(value, name)

    # -- checks, one per kind

    def _check_enum(self, value: object, name: str) -> Any:
        for allowed in self.values:
            if type(value) is type(allowed) and value == allowed:
                return value
        raise LogRecordInvalid(f"{name} is not an allowed value")

    def _check_pattern(self, value: object, name: str) -> str:
        limit = self.max_length or _MAX_PATTERN_INPUT
        if (
            not isinstance(value, str)
            or len(value) > limit
            or self.pattern is None
            or self.pattern.fullmatch(value) is None
        ):
            raise LogRecordInvalid(f"{name} is not valid")
        if self.limits is not None:
            try:
                self.limits(value)
            except ValueError:
                raise LogRecordInvalid(f"{name} is not valid") from None
        return value

    def _check_ts(self, value: object, name: str) -> str:
        if not isinstance(value, str):
            raise LogRecordInvalid(f"{name} is not a timestamp")
        return check_ts(value)

    def _check_int(self, value: object, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise LogRecordInvalid(f"{name} must be an integer")
        if abs(value) >= MAX_INT or (self.minimum is not None and value < self.minimum):
            raise LogRecordInvalid(f"{name} is out of range")
        return int(value)

    def _check_bool(self, value: object, name: str) -> bool:
        if not isinstance(value, bool):
            raise LogRecordInvalid(f"{name} must be a boolean")
        return value

    def _check_str(self, value: object, name: str) -> str:
        if not isinstance(value, str):
            raise LogRecordInvalid(f"{name} must be a string")
        text = sanitize_text(value, limit=STRING_LIMIT)
        if self.max_length is not None and len(text) > self.max_length:
            raise LogRecordInvalid(f"{name} is too long")
        return text

    def _check_str_or_bool(self, value: object, name: str) -> str | bool:
        if isinstance(value, bool):
            return value
        return self._check_str(value, name)

    def _check_array(self, value: object, name: str) -> list[Any]:
        if not isinstance(value, (list, tuple)):
            raise LogRecordInvalid(f"{name} must be a list")
        if self.max_items is not None and len(value) > self.max_items:
            raise LogRecordInvalid(f"{name} has too many items")
        assert self.item is not None
        return [self.item.check(entry, f"{name} item") for entry in value]

    def _check_object(self, value: object, name: str) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise LogRecordInvalid(f"{name} must be an object")
        for key in value:
            if not isinstance(key, str) or key not in self.fields:
                raise LogRecordInvalid(f"{name} has a field the schema does not allow")
        out: dict[str, Any] = {}
        for key, spec in self.fields.items():
            if key not in value:
                raise LogRecordInvalid(f"{name} needs {key}")
            out[key] = spec.check(value[key], f"{name}.{key}")
        return out

    def schema(self) -> dict[str, Any]:
        out: dict[str, Any]
        if self.kind == "enum":
            out = {"enum": list(self.values)}
        elif self.kind in ("pattern", "ts"):
            out = {"type": "string"}
            if self.in_schema and self.pattern is not None:
                out["pattern"] = self.pattern.pattern
            if self.max_length is not None:
                out["maxLength"] = self.max_length
            out.update(self.extra)
        elif self.kind == "int":
            out = {"type": "integer"}
            if self.minimum is not None:
                out["minimum"] = self.minimum
        elif self.kind == "bool":
            out = {"type": "boolean"}
        elif self.kind == "str":
            out = {"type": "string", "maxLength": self.max_length}
        elif self.kind == "str_or_bool":
            out = {"type": ["boolean", "string"], "maxLength": self.max_length}
        elif self.kind == "array":
            assert self.item is not None
            out = {"type": "array", "items": self.item.schema()}
            if self.max_items is not None:
                out["maxItems"] = self.max_items
        else:
            out = {
                "type": "object",
                "properties": {k: v.schema() for k, v in self.fields.items()},
                "required": sorted(self.fields),
                "additionalProperties": False,
            }
        if self.nullable:
            out["nullable"] = True
        return out


def enum_spec(*values: Any, nullable: bool = False) -> Spec:
    return Spec("enum", nullable, values=values)


def pattern_spec(
    pattern: str,
    *,
    nullable: bool = False,
    max_length: int | None = None,
    in_schema: bool = True,
    extra: Mapping[str, Any] | None = None,
    limits: Callable[[str], None] | None = None,
) -> Spec:
    return Spec(
        "pattern",
        nullable,
        pattern=re.compile(pattern),
        max_length=max_length,
        in_schema=in_schema,
        extra=extra or {},
        limits=limits,
    )


def uint_spec(*, nullable: bool = False) -> Spec:
    return Spec("int", nullable, minimum=0)


def int_spec(*, nullable: bool = False) -> Spec:
    return Spec("int", nullable)


def bool_spec(*, nullable: bool = False) -> Spec:
    return Spec("bool", nullable)


def array_spec(item: Spec, *, max_items: int | None = None) -> Spec:
    return Spec("array", item=item, max_items=max_items)


# Copies of schemas/defs.json (tests compare them); matched with fullmatch only.
_HOST: Final = (
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
)
PR_RE: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}(?![\s\S])"
)
CODE_PATTERN: Final = r"^[a-z][a-z0-9_]{0,63}$"

TS_SPEC: Final = Spec(
    "ts",
    pattern=re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$"),
)
LOCATION_PATTERN: Final = (
    r"^(?:unknown|[A-Za-z0-9_.-]{1,128}:[0-9]{1,7} in [A-Za-z0-9_<>.-]{1,128})(?![\s\S])"
)
ITEM_SPEC: Final = pattern_spec(r"^rw-[a-z2-7]{8}$")
ROUND_SPEC: Final = pattern_spec(r"^rw-[a-z2-7]{8}#[1-9][0-9]{0,8}$")
RUN_SPEC: Final = pattern_spec(r"^rr-[a-z2-7]{8}$")
_PORT_LIMIT: Final = (
    r"0*(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])"
)
# The limits the grammar cannot carry (schemas/defs.json host and repo_id allOf): a host name of
# at most 253 characters, a port of 1 to 65535, a repo id of at most 512 characters.
HOST_SPEC: Final = pattern_spec(
    "^" + _HOST + r"(?![\s\S])",
    extra={"allOf": [{"pattern": r"^[^:]{1,253}(?::" + _PORT_LIMIT + r")?(?![\s\S])"}]},
    limits=check_host_limits,
)
REPO_SPEC: Final = pattern_spec(
    "^" + _HOST + r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)+(?![\s\S])",
    max_length=512,
    extra={"allOf": [{"pattern": r"^[^:/]{1,253}(?::" + _PORT_LIMIT + r")?/"}]},
    limits=lambda value: check_host_limits(value.split("/", 1)[0]),
)
PR_SPEC: Final = Spec(
    "pattern",
    pattern=PR_RE,
    max_length=523,
    extra={
        "allOf": [
            {"pattern": r"^[^:/]{1,253}(?::" + _PORT_LIMIT + r")?/"},
            {"pattern": r"^[^#]{1,512}#"},
        ]
    },
    limits=check_pr_limits,
)
DECISION_ID_SPEC: Final = pattern_spec(r"^[A-Za-z0-9._:@/-]{1,128}$")
DECISION_IDS_SPEC: Final = array_spec(DECISION_ID_SPEC, max_items=16)
POLICY_SPEC: Final = pattern_spec(r"^[a-z0-9][a-z0-9_-]{0,63}$")
FAILURE_CODE_SPEC: Final = pattern_spec(CODE_PATTERN)
REASON_SPEC: Final = pattern_spec(CODE_PATTERN)
ITEM_STATES: Final = ("open", "skipped", "posted", "rejected", "closed")
REVERT_STATES: Final = ("watching", "found", "filed", "expired", "ineligible")
REVERT_REASONS: Final = (
    "merged", "not_merged", "no_decision", "revert_found", "revert_gone", "filed", "expired",
)  # fmt: skip
ROUND_STATES: Final = (
    "queued", "running", "escalated", "drafted", "stale", "posting", "posted", "failed",
    "rejected", "closed",
)  # fmt: skip

_POLL_HOST: Final = Spec(
    "object",
    fields={
        "host": HOST_SPEC,
        "listed": uint_spec(),
        "complete": bool_spec(nullable=True),
        "snapshots": uint_spec(),
        "snapshots_deferred": uint_spec(),
        "error": FAILURE_CODE_SPEC.optional(),
    },
)

EVENT_SPECS: Final[Mapping[str, Mapping[str, Spec]]] = {
    "poll_cycle": {
        "started_at": TS_SPEC,
        "finished_at": TS_SPEC,
        "discovered": uint_spec(),
        "new_items": uint_spec(),
        "skipped": uint_spec(),
        "out_of_scope": uint_spec(),
        "finalized": uint_spec(),
        "stale": uint_spec(),
        "closed": uint_spec(),
        "started": uint_spec(),
        "queued": uint_spec(),
        "already_running": bool_spec(),
        "deadline_hit": bool_spec(),
        "nudge_consumed": bool_spec(),
        "hosts": array_spec(_POLL_HOST),
        "errors": uint_spec(),
        "forgectl_version": Spec("str", max_length=32),
    },
    "item_state": {
        "item": ITEM_SPEC,
        "pr": PR_SPEC,
        "from": enum_spec(*ITEM_STATES, nullable=True),
        "to": enum_spec(*ITEM_STATES),
        "reason": REASON_SPEC,
    },
    "round_state": {
        "round": ROUND_SPEC,
        "from": enum_spec(*ROUND_STATES, nullable=True),
        "to": enum_spec(*ROUND_STATES),
        "reason": REASON_SPEC,
        "tier": enum_spec(0, 1, 2, 3),
    },
    "round_not_created": {
        "item": ITEM_SPEC,
        "pr": PR_SPEC,
        "reason": enum_spec("round_limit", "hook_veto", "author_rule"),
        "decision_ids": DECISION_IDS_SPEC,
    },
    "gate_call": {
        "round": ROUND_SPEC,
        "policy": POLICY_SPEC,
        "decision_id": DECISION_ID_SPEC.optional(),
        "decision": enum_spec("allow", "deny", "escalate", nullable=True),
        "enforced": bool_spec(nullable=True),
        "exit_code": int_spec(nullable=True),
        "error": enum_spec("gate_error", nullable=True),
        "duration_ms": uint_spec(),
    },
    "hook_result": {
        "hook": enum_spec("pre-round", "post-draft", "post-attention", "post-post"),
        "round": ROUND_SPEC.optional(),
        "exit_code": int_spec(nullable=True),
        "duration_ms": uint_spec(),
        "timed_out": bool_spec(),
        "async": bool_spec(),
        "vetoed": bool_spec(),
        "decision_ids": DECISION_IDS_SPEC,
    },
    "finalize": {
        "round": ROUND_SPEC,
        "step": enum_spec(
            "run_found",
            "run_missing",
            "drafted",
            "escalated",
            "failed",
            "retry",
            "job_resolved",
            "run_canceled",
        ),  # fmt: skip
        "run_id": RUN_SPEC.optional(),
        "attempt": uint_spec(),
    },
    "host_failed": {
        "host": HOST_SPEC,
        "code": FAILURE_CODE_SPEC,
        "consecutive_failures": uint_spec(),
    },
    "gate_outcome": {
        "round": ROUND_SPEC,
        "decision_id": DECISION_ID_SPEC,
        "outcome": enum_spec("agree", "disagree"),
        "changed": bool_spec(nullable=True),
        "error": FAILURE_CODE_SPEC.optional(),
        "signal": enum_spec("human", "revert"),
        "revert_pr": PR_SPEC,
    },
    "revert_watch": {
        "item": ITEM_SPEC,
        "pr": PR_SPEC,
        "from": enum_spec(*REVERT_STATES, nullable=True),
        "to": enum_spec(*REVERT_STATES),
        "reason": enum_spec(*REVERT_REASONS),
        "revert_pr": PR_SPEC,
        "checks": uint_spec(),
    },
    "item_renamed": {
        "item": ITEM_SPEC,
        "pr": PR_SPEC,
        "repo": REPO_SPEC,
        "previous_repo": REPO_SPEC,
    },
    "approval_state": {
        "item": ITEM_SPEC,
        "round": ROUND_SPEC,
        "pr": PR_SPEC,
        "from": enum_spec("approving", "not_approved", nullable=True),
        "to": enum_spec("approving", "approved", "not_approved"),
        "reason": enum_spec("call_started", "landed", "refused", "uncertain"),
        "uncertain": bool_spec(),
    },
    "warning": {
        "code": REASON_SPEC,
        # The schema only caps the key at 256 characters; the writer also refuses anything that
        # is not an identifier, so no free text ever lands in a key.
        "key": pattern_spec(r"[A-Za-z0-9._:-]{1,256}", max_length=256, in_schema=False),
        "round": ROUND_SPEC,
        "pr": PR_SPEC,
    },
    "internal_error": {
        # ``file:line in function`` of the innermost frame, or ``unknown``; never a message.
        "location": pattern_spec(LOCATION_PATTERN, max_length=270),
    },
}

# Fields of each event besides ts, level and event (tests compare these with schemas/log.json).
EVENT_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    event: tuple(specs) for event, specs in EVENT_SPECS.items()
}
EVENT_REQUIRED: Final[Mapping[str, tuple[str, ...]]] = {
    "poll_cycle": ("started_at", "finished_at", "already_running"),
    "item_state": ("item", "pr", "from", "to", "reason"),
    "round_state": ("round", "from", "to", "reason"),
    "round_not_created": ("item", "pr", "reason"),
    "gate_call": ("round", "policy", "exit_code"),
    "hook_result": ("hook", "exit_code", "timed_out"),
    "finalize": ("round", "step"),
    "host_failed": ("host", "code"),
    "gate_outcome": ("round", "decision_id", "outcome"),
    "revert_watch": ("item", "pr", "from", "to", "reason", "checks"),
    "item_renamed": ("item", "pr", "repo"),
    "approval_state": ("item", "round", "pr", "from", "to", "reason", "uncertain"),
    "warning": ("code",),
    "internal_error": ("location",),
}


def check_pr(value: object) -> str:
    return PR_SPEC.check(value, "pr")


def check_ts(value: object) -> str:
    try:
        return _store.check_ts(value)
    except StoreInputError as error:
        raise LogRecordInvalid(str(error)) from error


def encode_record(record: Mapping[str, Any], *, max_bytes: int = MAX_RECORD_BYTES) -> bytes:
    """One ASCII JSON line with its newline; :class:`LogRecordTooLarge` over ``max_bytes``."""
    line = dumps_ascii(record, separators=(",", ":")).encode("ascii") + b"\n"
    if len(line) > max_bytes:
        raise LogRecordTooLarge(f"record is {len(line)} bytes; the limit is {max_bytes}")
    return line


def check_timeout(timeout: object) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise LogRecordInvalid("timeout must be a finite number of seconds, zero or more")
    return float(timeout)


# --- opening files safely ------------------------------------------------------------------


def resolve_root(root: Path | str | None) -> Path:
    """``root`` as a path; ``None`` is the state directory."""
    return state_dir() if root is None else Path(root)


def _check_info(info: os.stat_result, path: Path) -> None:
    """The writer's rule for a log file, from a ``stat`` result (an open descriptor's or an
    ``lstat``'s): a regular file, ours, with one link."""
    if not stat.S_ISREG(info.st_mode):
        raise StateUnsafe(f"{path} is unsafe: it is not a regular file", reason="not_a_file")
    if info.st_uid != os.geteuid():
        raise StateUnsafe(
            f"{path} is unsafe: it is not owned by the current user", reason="not_owner"
        )
    if info.st_nlink != 1:
        raise StateUnsafe(f"{path} is unsafe: it has several hard links", reason="hardlinked")


def _check_fd(fd: int, path: Path, *, tighten: bool) -> os.stat_result:
    info = os.fstat(fd)
    _check_info(info, path)
    if tighten and stat.S_IMODE(info.st_mode) != 0o600:
        os.fchmod(fd, 0o600)
    return info


def check_state_files(root: Path | str | None, files: Iterable[str]) -> bool:
    """Judge the state directory and its files without opening or creating anything.

    The directory, ``tmp/`` and ``jobs/`` follow the private-directory rule; each of ``files``
    present follows the log writer's descriptor rule as an ``lstat`` (a symlink is refused, never
    followed). A loose mode is not a failure (the writer tightens it; this never does). Returns
    False when the state directory does not exist, True otherwise; raises the same
    :class:`StateUnsafe` (or I/O error) the writers would.
    """
    base = resolve_root(root)
    try:
        check_private_dir(base)
    except FileNotFoundError:
        return False
    for sub in ("tmp", "jobs"):
        try:
            check_private_dir(base / sub)
        except FileNotFoundError:
            continue
    for name in files:
        path = base / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise _io_error(error, path) from error
        if stat.S_ISLNK(info.st_mode):
            raise StateUnsafe(f"{path} is unsafe: it is a symlink", reason="symlink")
        _check_info(info, path)
    return True


def open_state_file(root: Path, name: str, *, append: bool) -> int:
    """Open (creating, mode 0600) ``<root>/<name>``; no symlink is followed; owner and type checked.

    The caller closes the descriptor. ``append`` adds ``O_APPEND``.
    """
    path = root / name
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if append:
        flags |= os.O_APPEND
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        raise _io_error(error, path) from error
    try:
        _check_fd(fd, path, tighten=True)
    except OSError as error:
        os.close(fd)
        raise _io_error(error, path) from error
    except BaseException:
        os.close(fd)
        raise
    return fd


def _same_file(fd: int, path: Path) -> bool:
    try:
        now = os.lstat(path)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (now.st_dev, now.st_ino) == (held.st_dev, held.st_ino)


# --- the lock --------------------------------------------------------------------------------


def _acquire(root: Path, timeout: float) -> int:
    deadline = time.monotonic() + timeout
    delay = 0.002
    path = root / LOCK_FILE
    while True:
        fd = open_state_file(root, LOCK_FILE, append=False)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LogBusy(
                            f"{path} is held by another process (waited {timeout:g} s)"
                        ) from None
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 2, 0.05)
                except OSError as error:
                    raise _io_error(error, path) from error
            if _same_file(fd, path):
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)  # the lock file was replaced while we waited: lock the live one instead
        if time.monotonic() >= deadline:
            raise LogBusy(f"{path} kept changing (waited {timeout:g} s)")


@dataclass(frozen=True)
class RewriteResult:
    read: int  # complete lines handed to the transform
    written: int  # lines it returned


class LockedLog:
    """A held ``log.lock``; valid only inside :func:`log_lock`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / LOG_FILE
        self._open = True

    def mark_released(self) -> None:
        """Called by :func:`log_lock` when the lock is released; later calls are refused."""
        self._open = False

    def _check(self) -> None:
        if not self._open:
            raise LogInternalError("the log lock is no longer held", reason="lock_not_held")

    def append(self, line: bytes) -> None:
        """Append one encoded line (already ending in a newline) to ``log.jsonl``."""
        self._check()
        append_bytes(self.root, LOG_FILE, line, locked=True, durable=False)

    def rewrite(self, transform: Callable[[Iterator[bytes]], Iterable[bytes]]) -> RewriteResult:
        """Replace ``log.jsonl`` with ``transform(lines)``, atomically, while the lock is held.

        ``lines`` yields each complete stored line without its newline (blank lines, an
        unterminated torn tail and lines over ``MAX_RECORD_BYTES`` are dropped); the transform
        returns the lines to keep, also without newlines. The result goes to a private temp file
        in ``tmp/``, is ``fsync``-ed, then renamed over ``log.jsonl`` (mode 0600), so a failure
        or crash leaves the old log. A missing log stays missing. Writers open the log by path
        only after taking the lock, so none keeps the replaced file.
        """
        self._check()
        counts = [0, 0]
        tmp_path: Path | None = None
        try:
            with ExitStack() as stack:
                try:
                    source = os.open(self.path, _READ_FLAGS)
                except FileNotFoundError:
                    return RewriteResult(0, 0)
                src = stack.enter_context(os.fdopen(source, "rb"))
                _check_fd(src.fileno(), self.path, tighten=False)
                tmp_fd, tmp_path = create_private_file(self.root, prefix="log-", suffix=".tmp")
                dst = stack.enter_context(os.fdopen(tmp_fd, "wb"))

                def counted() -> Iterator[bytes]:
                    for line in _complete_lines(src):
                        counts[0] += 1
                        yield line

                for out in transform(counted()):
                    if b"\n" in out:
                        raise LogRecordInvalid("a kept line must not contain a newline")
                    dst.write(out + b"\n")
                    counts[1] += 1
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(tmp_path, self.path)
            _fsync_dir(self.root)
        except BaseException as error:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass
            if isinstance(error, OSError):
                raise _io_error(error, self.path) from error
            raise
        return RewriteResult(counts[0], counts[1])


def _complete_lines(handle: IO[bytes]) -> Iterator[bytes]:
    while True:
        raw = handle.readline(MAX_RECORD_BYTES + 1)
        if not raw:
            return
        if not raw.endswith(b"\n"):
            if len(raw) <= MAX_RECORD_BYTES:
                return  # torn tail
            while raw and not raw.endswith(b"\n"):  # an oversize line: skip to its end
                raw = handle.readline(MAX_RECORD_BYTES)
            continue
        if len(raw) > MAX_RECORD_BYTES:
            continue
        body = raw[:-1]
        if body and not body.isspace():
            yield body


def _fsync_dir(root: Path) -> None:
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as error:
        raise _io_error(error, root) from error
    try:
        os.fsync(fd)
    except OSError as error:
        raise _io_error(error, root) from error
    finally:
        os.close(fd)


@contextmanager
def log_lock(
    root: Path | str | None = None, *, timeout: float = LOCK_TIMEOUT_S
) -> Iterator[LockedLog]:
    """Hold ``log.lock`` exclusively; :class:`LogBusy` once ``timeout`` seconds have passed.

    ``timeout=0`` tries once. The state directory is created and checked first.
    """
    wait = check_timeout(timeout)
    base = prepare_state_dir(resolve_root(root))
    fd = _acquire(base, wait)
    locked = LockedLog(base)
    try:
        yield locked
    finally:
        locked.mark_released()
        os.close(fd)  # closing the descriptor releases the flock


# --- appending ------------------------------------------------------------------------------


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "write made no progress")
        view = view[written:]


def append_bytes(
    root: Path,
    name: str,
    line: bytes,
    *,
    locked: bool,
    durable: bool,
) -> None:
    """Append ``line`` to ``<root>/<name>`` as one ``write`` on an ``O_APPEND`` descriptor.

    ``locked``: the caller holds ``log.lock``, so a failed write is rolled back by truncating
    to the size before it. Not locked (``audit.jsonl``): a failed partial write is closed with a
    newline instead, because other appenders may have written after it. A last line without a
    newline (a torn write) is closed first, so the new record starts on its own line.
    ``durable`` fsyncs the file (and the directory when the file was created).
    """
    path = root / name
    existed = path.exists() or path.is_symlink()
    fd = open_state_file(root, name, append=True)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line
        try:
            _write_all(fd, line)
        except OSError as error:
            _recover(fd, size, locked)
            raise _io_error(error, path) from error
        if durable:
            try:
                os.fsync(fd)
                if not existed:
                    _fsync_dir(root)
            except OSError as error:
                raise _io_error(error, path) from error
    finally:
        os.close(fd)


def _recover(fd: int, size: int, locked: bool) -> None:
    """Undo a failed write as far as possible; never raises."""
    try:
        if locked:
            os.ftruncate(fd, size)
        else:
            end = os.fstat(fd).st_size
            if end > size and os.pread(fd, 1, end - 1) != b"\n":
                os.write(fd, b"\n")
    except OSError:
        pass


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_line(raw: bytes | bytearray | str) -> Any:
    """The JSON value of one stored line, or ``None`` for anything that is not valid JSON.

    ``NaN`` and ``Infinity`` are not JSON; a line nested deeply enough to exhaust the parser's
    recursion is garbage like any other.
    """
    try:
        text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8")
        return json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None


def _last_ts(fd: int, size: int) -> str | None:
    window = min(size, MAX_RECORD_BYTES + 1024)
    if window == 0:
        return None
    data = os.pread(fd, window, size - window)
    for raw in reversed(data.split(b"\n")):
        value = parse_line(raw)
        if isinstance(value, dict) and isinstance(value.get("ts"), str):
            try:
                return check_ts(value["ts"])
            except LogRecordInvalid:
                continue
    return None


def clamp_ts(stamp: str, previous: str | None) -> str:
    """``stamp``, raised to ``previous`` when ``previous`` is later but plausible.

    A ``previous`` more than 24 hours ahead of ``stamp`` is not trusted (it would freeze every
    later record at a wrong time), so ``stamp`` is used as it is.
    """
    if previous is None or stamp >= previous:
        return stamp
    try:
        limit = (datetime.strptime(stamp, _TS_FORMAT) + MAX_FUTURE_PREVIOUS).strftime(_TS_FORMAT)
    except OverflowError:
        return previous
    return stamp if previous > limit else previous


class LogWriter:
    """Appends validated records to ``<root>/log.jsonl``."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        clock: Callable[[], str] = utc_now,
        lock_timeout: float = LOCK_TIMEOUT_S,
    ) -> None:
        self._root = None if root is None else Path(root)
        self._clock = clock
        self._timeout = check_timeout(lock_timeout)

    def write(self, event: str, level: str = "info", **fields: Any) -> dict[str, Any]:
        """Append one record; returns it. ``ts`` is taken under the lock and never goes back."""
        if not isinstance(event, str) or event not in EVENT_SPECS:
            raise LogRecordInvalid("unknown log event")
        if not isinstance(level, str) or level not in LEVELS:
            raise LogRecordInvalid("level must be debug, info, warn or error")
        specs = EVENT_SPECS[event]
        unknown = set(fields) - set(specs)
        if unknown:
            raise LogRecordInvalid(f"{event} has no field {sorted(unknown)[0][:60]!r}")
        missing = [name for name in EVENT_REQUIRED[event] if name not in fields]
        if missing:
            raise LogRecordInvalid(f"{event} needs {missing[0]}")
        body = {name: specs[name].check(value, name) for name, value in fields.items()}
        with log_lock(self._root, timeout=self._timeout) as locked:
            record = self._build(locked, event, level, body)
            locked.append(encode_record(record))
        return record

    def _build(
        self, locked: LockedLog, event: str, level: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        stamp = clamp_ts(check_ts(self._clock()), self._previous_ts(locked))
        record: dict[str, Any] = {"ts": stamp, "level": level, "event": event}
        record.update(body)
        encode_record(record)  # refuse before touching the file
        return record

    @staticmethod
    def _previous_ts(locked: LockedLog) -> str | None:
        try:
            fd = os.open(locked.path, _READ_FLAGS)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise _io_error(error, locked.path) from error
        try:
            _check_fd(fd, locked.path, tighten=False)
            return _last_ts(fd, os.fstat(fd).st_size)
        except OSError as error:
            raise _io_error(error, locked.path) from error
        finally:
            os.close(fd)


# --- reading --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadResult:
    records: list[dict[str, Any]]
    skipped: int  # non-blank lines that were not a JSON object (torn, garbage, oversize)
    truncated: bool  # older data than the byte bound exists and was not read


def read_jsonl(
    root: Path | str | None, name: str, *, max_bytes: int = MAX_READ_BYTES
) -> ReadResult:
    """The JSON-object lines in the last ``max_bytes`` of ``<root>/<name>``, oldest first.

    A line cut by the bound, a torn line, garbage and non-objects are skipped (the cut line is
    not counted). A missing file or directory reads as empty. The tail is read into one buffer
    and lines over ``MAX_RECORD_BYTES`` are skipped without being copied.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise LogRecordInvalid("max_bytes must be a positive integer")
    base = resolve_root(root)
    try:
        check_private_dir(base)
    except FileNotFoundError:
        return ReadResult([], 0, False)
    path = base / name
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return ReadResult([], 0, False)
    except OSError as error:
        raise _io_error(error, path) from error
    try:
        info = _check_fd(fd, path, tighten=False)
        start = max(0, info.st_size - max_bytes)
        want = info.st_size - start
        buffer = bytearray(want)
        view = memoryview(buffer)
        got = 0
        while got < want:
            count = os.preadv(fd, [view[got : min(want, got + (1 << 24))]], start + got)
            if count <= 0:
                break
            got += count
        del view
        data = buffer if got == want else buffer[:got]
        cut = start > 0 and os.pread(fd, 1, start - 1) != b"\n"
    except OSError as error:
        raise _io_error(error, path) from error
    finally:
        os.close(fd)
    records: list[dict[str, Any]] = []
    skipped = 0
    end_of_data = len(data)
    pos = 0
    if cut:  # the first line was cut by the bound: not counted
        newline = data.find(b"\n")
        pos = end_of_data if newline < 0 else newline + 1
    while pos < end_of_data:
        newline = data.find(b"\n", pos)
        end = end_of_data if newline < 0 else newline
        begin, pos = pos, end + 1
        # The cap counts the newline, as _complete_lines does for the rewrite path.
        if end - begin + (1 if newline >= 0 else 0) > MAX_RECORD_BYTES:
            skipped += 1
            continue
        raw = data[begin:end]
        if not raw or raw.isspace():
            continue
        value = parse_line(raw)
        if isinstance(value, dict):
            records.append(value)
        else:
            skipped += 1
    return ReadResult(records, skipped, start > 0)


def read_log(root: Path | str | None = None, *, max_bytes: int = MAX_READ_BYTES) -> ReadResult:
    return read_jsonl(root, LOG_FILE, max_bytes=max_bytes)
