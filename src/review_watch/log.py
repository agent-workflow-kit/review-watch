"""``log.jsonl``: the public event log, plus the append, lock and read machinery ``audit`` shares.

What lives here (issue #9): the validated, sanitized, size-capped record writer for
``log.jsonl``; ``log.lock`` and :func:`log_lock`, the only way to take it (``prune`` rewrites the
log through :meth:`LockedLog.rewrite`, never by reimplementing the lock); the bounded, torn-line
tolerant reader.

Rules this module keeps:

* A record is built from known fields only, every string sanitized (``sanitize_text``), every
  identifier checked against its grammar, the whole line capped at ``MAX_RECORD_BYTES`` and
  ASCII-escaped. A bad record raises :class:`LogRecordInvalid` and writes nothing; nothing is
  ever truncated to fit.
* Every ``log.jsonl`` append takes an exclusive ``flock`` on ``log.lock`` (opened by path,
  ``O_NOFOLLOW``, identity re-checked after the lock is won, so a replaced lock file never gives
  two holders), opens ``log.jsonl`` by path, and writes the line with one ``write`` on an
  ``O_APPEND`` descriptor. The wait is bounded and ends in :class:`LogBusy`. ``flock`` dies with
  its holder, so there is no stale lock. The lock is per open file description: it is not
  re-entrant, not even inside one process.
* A torn last line (a crash mid-write) is never extended: the next append starts a new line, and
  readers skip lines that are not a JSON object.
* A write that fails (disk full, I/O error) raises a typed error and rolls the file back to its
  size before the write; nothing is lost silently.
* ``log.jsonl`` appends are not ``fsync``-ed (a lost tail after a power cut is acceptable for a
  diagnostic log); ``audit.jsonl`` is (see ``audit``).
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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Final

from review_watch.sanitize import dumps_ascii, is_valid_id, sanitize_text
from review_watch.store import (
    StateUnsafe,
    StoreError,
    StoreInputError,
    _check_ts,  # pyright: ignore[reportPrivateUsage]
    _map_oserror,  # pyright: ignore[reportPrivateUsage]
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
STRING_LIMIT: Final = 256  # input characters per string, before marking
MAX_ITEMS: Final = 256
MAX_DEPTH: Final = 3
MAX_INT: Final = 2**53
LEVELS: Final = ("debug", "info", "warn", "error")

# Copies of schemas/defs.json (tests compare them); matched with fullmatch only.
PR_RE: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}$"
)
_KEY_RE: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MAX_PR_LENGTH: Final = 400

# Fields of each event besides ts, level and event (tests compare these with schemas/log.json).
EVENT_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    "poll_cycle": (
        "started_at", "finished_at", "discovered", "new_items", "skipped", "out_of_scope",
        "finalized", "stale", "closed", "started", "queued", "already_running", "deadline_hit",
        "hosts", "errors", "forgectl_version",
    ),
    "item_state": ("item", "pr", "from", "to", "reason"),
    "round_state": ("round", "from", "to", "reason", "tier"),
    "round_not_created": ("item", "pr", "reason"),
    "gate_call": (
        "round", "policy", "decision_id", "decision", "enforced", "exit_code", "error",
        "duration_ms",
    ),
    "hook_result": (
        "hook", "round", "exit_code", "duration_ms", "timed_out", "async", "vetoed",
        "decision_ids",
    ),
    "finalize": ("round", "step", "run_id", "attempt"),
    "host_failed": ("host", "code", "consecutive_failures"),
    "gate_outcome": ("round", "decision_id", "outcome", "changed", "error"),
    "item_renamed": ("item", "pr", "repo", "previous_repo"),
    "warning": ("code", "key", "round", "pr"),
}  # fmt: skip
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
    "item_renamed": ("item", "pr", "repo"),
    "warning": ("code",),
}

# Fields holding an identifier of a known grammar (checked before anything is written).
_ID_GRAMMARS: Final[Mapping[str, str]] = {
    "item": "item_id",
    "round": "round_id",
    "run_id": "run_id",
    "host": "host",
    "decision_id": "decision_id",
}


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
        return _map_oserror(error, path)
    return LogIOError(f"cannot use {path}: {error.strerror or error}")


# --- building records -----------------------------------------------------------------------


def clean_value(value: object, depth: int = 0) -> Any:
    """``value`` as plain JSON: strings sanitized and capped, containers bounded, else refused."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if abs(value) >= MAX_INT:
            raise LogRecordInvalid("integer out of range")
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise LogRecordInvalid("number is not finite")
        return value
    if isinstance(value, str):
        return sanitize_text(value, limit=STRING_LIMIT)
    if depth >= MAX_DEPTH and isinstance(value, (list, tuple, dict)):
        raise LogRecordInvalid("value is nested too deeply")
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_ITEMS:
            raise LogRecordInvalid("list is too long")
        return [clean_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > MAX_ITEMS:
            raise LogRecordInvalid("object has too many keys")
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
                raise LogRecordInvalid("object key is not a plain name")
            out[key] = clean_value(item, depth + 1)
        return out
    raise LogRecordInvalid(f"unsupported value of type {type(value).__name__}")


def check_pr(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > _MAX_PR_LENGTH
        or PR_RE.fullmatch(value) is None
    ):
        raise LogRecordInvalid("pr is not a canonical host/project#N")
    return value


def check_id_fields(fields: Mapping[str, Any]) -> None:
    """Refuse an identifier field that does not match its grammar (``None`` is left to the schema)."""
    for name, value in fields.items():
        if value is None:
            continue
        if name in _ID_GRAMMARS:
            kind = _ID_GRAMMARS[name]
            if not is_valid_id(kind, value):
                raise LogRecordInvalid(f"{name} is not a valid {kind}")
        elif name == "pr":
            check_pr(value)
        elif name == "decision_ids":
            if not isinstance(value, (list, tuple)) or not all(
                is_valid_id("decision_id", v) for v in value
            ):
                raise LogRecordInvalid("decision_ids is not a list of decision ids")


def check_ts(value: object) -> str:
    try:
        return _check_ts(value)  # type: ignore[arg-type]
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


def _root(root: Path | str | None) -> Path:
    return state_dir() if root is None else Path(root)


def _check_fd(fd: int, path: Path, *, tighten: bool) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise StateUnsafe(f"{path} is unsafe: it is not a regular file", reason="not_a_file")
    if info.st_uid != os.geteuid():
        raise StateUnsafe(f"{path} is unsafe: it is not owned by the current user", reason="not_owner")
    if info.st_nlink != 1:
        raise StateUnsafe(f"{path} is unsafe: it has several hard links", reason="hardlinked")
    if tighten and stat.S_IMODE(info.st_mode) != 0o600:
        os.fchmod(fd, 0o600)
    return info


def open_state_file(root: Path, name: str, *, append: bool) -> int:
    """Open (creating, mode 0600) ``<root>/<name>``; never follows a symlink; owner and type checked.

    The caller closes the descriptor. ``append`` adds ``O_APPEND``.
    """
    path = root / name
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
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

    def _check(self) -> None:
        if not self._open:
            raise LogError("the log lock is no longer held", reason="lock_not_held")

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
        try:
            source = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return RewriteResult(0, 0)
        except OSError as error:
            raise _io_error(error, self.path) from error
        counts = [0, 0]
        tmp_fd, tmp_path = create_private_file(self.root, prefix="log-", suffix=".tmp")
        try:
            with os.fdopen(source, "rb") as src, os.fdopen(tmp_fd, "wb") as dst:
                _check_fd(src.fileno(), self.path, tighten=False)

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
        if body.strip():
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
    base = prepare_state_dir(_root(root))
    fd = _acquire(base, wait)
    locked = LockedLog(base)
    try:
        yield locked
    finally:
        locked._open = False  # pyright: ignore[reportPrivateUsage]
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


def _last_ts(fd: int, size: int) -> str | None:
    window = min(size, MAX_RECORD_BYTES + 1024)
    if window == 0:
        return None
    data = os.pread(fd, window, size - window)
    for raw in reversed(data.split(b"\n")):
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("ts"), str):
            try:
                return _check_ts(value["ts"])
            except StoreInputError:
                continue
    return None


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
        if event not in EVENT_FIELDS:
            raise LogRecordInvalid(f"unknown log event {event!r}"[:100])
        if level not in LEVELS:
            raise LogRecordInvalid("level must be debug, info, warn or error")
        unknown = set(fields) - set(EVENT_FIELDS[event])
        if unknown:
            raise LogRecordInvalid(f"{event} has no field {sorted(unknown)[0][:60]!r}")
        missing = [name for name in EVENT_REQUIRED[event] if name not in fields]
        if missing:
            raise LogRecordInvalid(f"{event} needs {missing[0]}")
        check_id_fields(fields)
        body = {name: clean_value(value) for name, value in fields.items()}
        with log_lock(self._root, timeout=self._timeout) as locked:
            record = self._build(locked, event, level, body)
            locked.append(encode_record(record))
        return record

    def _build(
        self, locked: LockedLog, event: str, level: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        stamp = check_ts(self._clock())
        previous = self._previous_ts(locked)
        if previous is not None and stamp < previous:
            stamp = previous  # a clock step back must not reorder the file
        record: dict[str, Any] = {"ts": stamp, "level": level, "event": event}
        record.update(body)
        encode_record(record)  # refuse before touching the file
        return record

    @staticmethod
    def _previous_ts(locked: LockedLog) -> str | None:
        try:
            fd = os.open(locked.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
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
    not counted). A missing file or directory reads as empty.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise LogRecordInvalid("max_bytes must be a positive integer")
    base = _root(root)
    try:
        check_private_dir(base)
    except FileNotFoundError:
        return ReadResult([], 0, False)
    path = base / name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return ReadResult([], 0, False)
    except OSError as error:
        raise _io_error(error, path) from error
    try:
        info = _check_fd(fd, path, tighten=False)
        start = max(0, info.st_size - max_bytes)
        data = b""
        while len(data) < info.st_size - start:
            chunk = os.pread(fd, min(1 << 20, info.st_size - start - len(data)), start + len(data))
            if not chunk:
                break
            data += chunk
        cut = start > 0 and os.pread(fd, 1, start - 1) != b"\n"
    except OSError as error:
        raise _io_error(error, path) from error
    finally:
        os.close(fd)
    parts = data.split(b"\n")
    if cut:
        parts = parts[1:]
    records: list[dict[str, Any]] = []
    skipped = 0
    for raw in parts:
        if not raw.strip():
            continue
        try:
            value = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_RECORD_BYTES else None
        except ValueError:
            value = None
        if isinstance(value, dict):
            records.append(value)
        else:
            skipped += 1
    return ReadResult(records, skipped, start > 0)


def read_log(root: Path | str | None = None, *, max_bytes: int = MAX_READ_BYTES) -> ReadResult:
    return read_jsonl(root, LOG_FILE, max_bytes=max_bytes)
