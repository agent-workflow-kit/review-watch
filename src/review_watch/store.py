"""The state store: ``state.db`` (SQLite), its additive migrations and the helpers around it.

What lives here (issue #7): every table of the data model, the migration runner, the state
directory and file safety checks, private temp files, revisions with their bounds, the per-item
event log and the hook outbox, and item/round reference resolution (prefix matching).

What does not (later issues): leases and compare-and-set transitions (#8) build on
:meth:`Store.transaction` and :attr:`Store.conn`; item and round state logic (#15, #21) writes
its rows through the same connection.

Rules this module keeps:

* Migrations only add (``CREATE`` / ``ALTER TABLE ... ADD COLUMN``); each runs in one
  ``BEGIN IMMEDIATE`` transaction with its ledger row, so a failure leaves nothing behind.
  A store with a newer version than the code knows is refused (``state_unsafe``), never
  downgraded.
* Every SQL statement is a string constant; external text only ever travels as a bound
  parameter.
* The state directory, ``tmp/`` and ``state.db`` are checked (not a symlink, owned by the user,
  not group or other writable) and files are created ``0600`` with ``O_EXCL|O_NOFOLLOW``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Final
from urllib.parse import quote

from .sanitize import is_valid_id

STATE_DIR_NAME: Final = "review-watch"
DB_NAME: Final = "state.db"
TMP_DIR_NAME: Final = "tmp"

MAX_REVISIONS_PER_ROUND: Final = 50
MAX_REVISION_BYTES: Final = 8 * 1024 * 1024
MAX_EVENT_BYTES: Final = 64 * 1024
MAX_LIST_LIMIT: Final = 10_000
DEFAULT_EVENT_LIMIT: Final = 200
DEFAULT_BUSY_TIMEOUT_MS: Final = 5_000

REVISION_KINDS: Final = frozenset({"draft", "edit", "reanchor"})
OUTBOX_HOOKS: Final = frozenset({"post-draft", "post-attention", "post-post"})

_SQLITE_MAGIC: Final = b"SQLite format 3\x00"
_ACTOR_RE: Final = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
_TS_RE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_EVENT_KIND_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_REF_PREFIX_RE: Final = re.compile(r"[a-z2-7]{4,8}")
_ROUND_N_RE: Final = re.compile(r"[1-9][0-9]{0,8}")
_NAME_PART_RE: Final = re.compile(r"[A-Za-z0-9._-]{0,64}")
_MAX_REF_LENGTH: Final = 300
_MAX_JSON_DEPTH: Final = 20
_TMP_NAME_ATTEMPTS: Final = 10


# --- errors -----------------------------------------------------------------------------


class StoreError(Exception):
    """Base of every store failure; carries the exit code and error-envelope fields."""

    exit_code: int = 1
    code: str = "internal"
    reason: str = "store_error"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class StateUnsafe(StoreError):
    """The state directory or a file in it is unsafe, or the store is newer (exit 12)."""

    exit_code = 12
    code = "state_unsafe"


class StoreCorrupt(StoreError):
    """The database is damaged, partial or not ours (exit 12)."""

    exit_code = 12
    code = "failed"
    reason = "store_corrupt"


class StoreMigrationError(StoreError):
    """A migration failed; it was rolled back completely (exit 12)."""

    exit_code = 12
    code = "failed"
    reason = "migration_failed"


class StoreOutdated(StoreError):
    """A read-only open found a store older than the code; a writing command migrates it."""

    exit_code = 12
    code = "failed"
    reason = "store_outdated"


class StoreMissing(StoreError):
    """A read-only open found no store (exit 10)."""

    exit_code = 10
    code = "not_found"
    reason = "store_missing"


class StoreReadOnly(StoreError):
    """A write was attempted on a read-only store."""

    exit_code = 12
    code = "failed"
    reason = "store_read_only"


class StoreBusy(StoreError):
    """Another process holds the write lock past the busy timeout."""

    exit_code = 12
    code = "failed"
    reason = "store_busy"


class StoreInputError(StoreError, ValueError):
    """A caller passed a malformed value (never reaches SQL)."""

    exit_code = 2
    code = "usage"
    reason = "invalid_input"


class BadRef(StoreInputError):
    """An item or round reference is malformed or too short (exit 2)."""

    reason = "bad_ref"


class RefNotFound(StoreError):
    """An item, round or revision does not exist (exit 10)."""

    exit_code = 10
    code = "not_found"
    reason = "not_found"


class RefAmbiguous(StoreError):
    """A reference prefix matches several items (exit 21)."""

    exit_code = 21
    code = "ambiguous"
    reason = "ambiguous"

    def __init__(self, message: str, *, candidates: list[str]) -> None:
        super().__init__(message)
        self.candidates = candidates


class RevisionLimit(StoreError):
    """A round already holds the maximum number of revisions."""

    exit_code = 2
    code = "invalid_draft"
    reason = "revision_limit"


class RevisionTooLarge(StoreError):
    """A revision is larger than the per-revision bound."""

    exit_code = 2
    code = "invalid_draft"
    reason = "revision_too_large"


# --- time -------------------------------------------------------------------------------


def format_utc(moment: datetime) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SS.ffffffZ``, the one stored timestamp format."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_now() -> str:
    return format_utc(datetime.now(UTC))


def _check_ts(value: str) -> str:
    if not isinstance(value, str) or _TS_RE.fullmatch(value) is None:
        raise StoreInputError("timestamp must be UTC YYYY-MM-DDTHH:MM:SS.ffffffZ")
    return value


# --- migrations -------------------------------------------------------------------------


@dataclass(frozen=True)
class Migration:
    """One forward step: static statements, the last one setting ``PRAGMA user_version``."""

    version: int
    name: str
    statements: tuple[str, ...]


_V1: Final = Migration(
    1,
    "initial schema",
    (
        """CREATE TABLE schema_migrations (
            version INTEGER PRIMARY KEY CHECK (version >= 1),
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )""",
        """CREATE TABLE items (
            id TEXT PRIMARY KEY CHECK (
                length(id) = 11 AND substr(id, 1, 3) = 'rw-'
                AND substr(id, 4) NOT GLOB '*[^a-z2-7]*'
            ),
            pr_id TEXT NOT NULL,
            pr TEXT NOT NULL,
            repo TEXT NOT NULL,
            reviewer TEXT NOT NULL,
            instance TEXT,
            state TEXT NOT NULL,
            skip_reason TEXT,
            request_state TEXT,
            requested_at TEXT,
            not_found_count INTEGER NOT NULL DEFAULT 0,
            unreachable INTEGER NOT NULL DEFAULT 0 CHECK (unreachable IN (0, 1)),
            vetoed_head TEXT,
            hook_decision_ids TEXT,
            last_checked_at TEXT,
            first_seen_at TEXT,
            last_seen_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK ((state = 'skipped') = (skip_reason IS NOT NULL))
        )""",
        """CREATE UNIQUE INDEX items_key ON items (pr_id, reviewer, instance)
            WHERE instance IS NOT NULL""",
        "CREATE INDEX items_pair ON items (pr_id, reviewer)",
        "CREATE INDEX items_state ON items (state)",
        """CREATE TABLE prs (
            pr_id TEXT PRIMARY KEY,
            listed_head TEXT,
            draft INTEGER CHECK (draft IN (0, 1)),
            last_listed_at TEXT,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE rounds (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES items (id) ON DELETE CASCADE,
            n INTEGER NOT NULL CHECK (n BETWEEN 1 AND 999999999),
            state TEXT NOT NULL,
            queue_reason TEXT,
            reason TEXT,
            rev INTEGER NOT NULL DEFAULT 0,
            trigger TEXT,
            head_sha TEXT,
            base_sha TEXT,
            tier INTEGER,
            tier_reasons TEXT,
            phase TEXT,
            run_id TEXT,
            run_ids TEXT,
            job_id TEXT,
            attempt INTEGER NOT NULL DEFAULT 0,
            not_before TEXT,
            launch_override TEXT,
            limit_exempt INTEGER NOT NULL DEFAULT 0 CHECK (limit_exempt IN (0, 1)),
            escalations INTEGER NOT NULL DEFAULT 0,
            escalation_kind TEXT,
            last_failure TEXT,
            session_launched INTEGER NOT NULL DEFAULT 0 CHECK (session_launched IN (0, 1)),
            gate_records TEXT,
            flags TEXT,
            revision INTEGER,
            edited INTEGER NOT NULL DEFAULT 0 CHECK (edited IN (0, 1)),
            reanchored INTEGER NOT NULL DEFAULT 0 CHECK (reanchored IN (0, 1)),
            stale_reason TEXT,
            closed_reason TEXT,
            failure TEXT,
            post_intent TEXT,
            post_error TEXT,
            post_result TEXT,
            post_unconfirmed INTEGER NOT NULL DEFAULT 0 CHECK (post_unconfirmed IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            drafted_at TEXT,
            posted_at TEXT,
            UNIQUE (item_id, n),
            CHECK (id = item_id || '#' || n)
        )""",
        """CREATE UNIQUE INDEX rounds_one_active ON rounds (item_id)
            WHERE state NOT IN ('posted', 'failed', 'rejected', 'closed')""",
        "CREATE INDEX rounds_state ON rounds (state)",
        """CREATE TABLE revisions (
            round_id TEXT NOT NULL REFERENCES rounds (id) ON DELETE CASCADE,
            n INTEGER NOT NULL CHECK (n >= 1),
            kind TEXT NOT NULL,
            author TEXT,
            sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
            size INTEGER NOT NULL CHECK (size >= 0),
            blob BLOB,
            created_at TEXT NOT NULL,
            PRIMARY KEY (round_id, n),
            CHECK (blob IS NULL OR length(blob) = size)
        )""",
        """CREATE TABLE runs (
            round_id TEXT NOT NULL REFERENCES rounds (id) ON DELETE CASCADE,
            run_id TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            state TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (round_id, run_id)
        )""",
        """CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            item_id TEXT NOT NULL REFERENCES items (id) ON DELETE CASCADE,
            round_id TEXT REFERENCES rounds (id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            data TEXT NOT NULL,
            hook TEXT,
            object_id TEXT,
            seq INTEGER,
            event_id TEXT,
            delivered_at TEXT,
            CHECK ((hook IS NULL) = (event_id IS NULL)),
            CHECK ((hook IS NULL) = (seq IS NULL)),
            CHECK ((hook IS NULL) = (object_id IS NULL))
        )""",
        "CREATE INDEX events_item ON events (item_id, id)",
        "CREATE UNIQUE INDEX events_event_id ON events (event_id) WHERE event_id IS NOT NULL",
        """CREATE UNIQUE INDEX events_outbox_seq ON events (object_id, hook, seq)
            WHERE hook IS NOT NULL""",
        """CREATE TABLE leases (
            name TEXT PRIMARY KEY,
            holder_pid INTEGER NOT NULL,
            holder_start TEXT NOT NULL,
            token TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            renewed_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        """CREATE TABLE hosts (
            host TEXT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            last_alert_at TEXT,
            updated_at TEXT NOT NULL
        )""",
        "PRAGMA user_version = 1",
    ),
)

# Append-only: never edit or reorder a released migration; add the next number.
MIGRATIONS: tuple[Migration, ...] = (_V1,)


def latest_version() -> int:
    return MIGRATIONS[-1].version


# --- SQL constants (every statement the module runs is one of these or a migration) -------

_PRAGMA_FK_ON: Final = "PRAGMA foreign_keys = ON"
_PRAGMA_TRUSTED_OFF: Final = "PRAGMA trusted_schema = OFF"
_PRAGMA_WAL: Final = "PRAGMA journal_mode = WAL"
_PRAGMA_VERSION: Final = "PRAGMA user_version"
_PRAGMA_INTEGRITY: Final = "PRAGMA integrity_check"
_PRAGMA_FK_CHECK: Final = "PRAGMA foreign_key_check"
_BEGIN: Final = "BEGIN IMMEDIATE"
_COMMIT: Final = "COMMIT"
_ROLLBACK: Final = "ROLLBACK"
_USER_TABLES: Final = (
    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
)
_TABLE_COLUMNS: Final = "SELECT name FROM pragma_table_info(?)"
_LEDGER_ROWS: Final = "SELECT version FROM schema_migrations ORDER BY version"
_LEDGER_INSERT: Final = "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)"
_ITEM_EXISTS: Final = "SELECT 1 FROM items WHERE id = ?"
_ROUND_OF_ITEM: Final = "SELECT 1 FROM rounds WHERE id = ? AND item_id = ?"
_ROUND_EXISTS: Final = "SELECT 1 FROM rounds WHERE id = ?"
_REV_STATS: Final = "SELECT count(*), coalesce(max(n), 0) FROM revisions WHERE round_id = ?"
_REV_INSERT: Final = (
    "INSERT INTO revisions (round_id, n, kind, author, sha256, size, blob, created_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
_REV_LIST: Final = (
    "SELECT n, kind, author, sha256, size, created_at FROM revisions WHERE round_id = ? ORDER BY n"
)
_REV_GET: Final = "SELECT blob, sha256, size FROM revisions WHERE round_id = ? AND n = ?"
_EVENT_INSERT: Final = (
    "INSERT INTO events (ts, item_id, round_id, kind, data) VALUES (?, ?, ?, ?, ?)"
)
_EVENT_LIST_ITEM: Final = (
    "SELECT id, ts, item_id, round_id, kind, data FROM events"
    " WHERE item_id = ? AND hook IS NULL ORDER BY id LIMIT ?"
)
_EVENT_LIST_ROUND: Final = (
    "SELECT id, ts, item_id, round_id, kind, data FROM events"
    " WHERE item_id = ? AND round_id = ? AND hook IS NULL ORDER BY id LIMIT ?"
)
_OUTBOX_SEQ: Final = "SELECT coalesce(max(seq), 0) FROM events WHERE object_id = ? AND hook = ?"
_OUTBOX_INSERT: Final = (
    "INSERT INTO events (ts, item_id, round_id, kind, data, hook, object_id, seq, event_id)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_OUTBOX_PENDING: Final = (
    "SELECT event_id, hook, item_id, round_id, data, ts FROM events"
    " WHERE hook IS NOT NULL AND delivered_at IS NULL ORDER BY id LIMIT ?"
)
_OUTBOX_DELIVER: Final = (
    "UPDATE events SET delivered_at = ? WHERE event_id = ? AND delivered_at IS NULL"
)
_ITEM_BY_PREFIX: Final = "SELECT id FROM items WHERE substr(id, 4, ?) = ? ORDER BY id LIMIT 21"


# --- directory and file safety ------------------------------------------------------------


def state_dir(environ: Mapping[str, str] | None = None) -> Path:
    """``$XDG_STATE_HOME/review-watch`` (absolute values only), else ``~/.local/state/...``."""
    env = os.environ if environ is None else environ
    base = env.get("XDG_STATE_HOME", "")
    if base and os.path.isabs(base):
        return Path(base) / STATE_DIR_NAME
    home = env.get("HOME") or str(Path.home())
    return Path(home) / ".local" / "state" / STATE_DIR_NAME


def _unsafe(path: Path, what: str, reason: str) -> StateUnsafe:
    return StateUnsafe(f"{path} is unsafe: {what}", reason=reason)


def check_private_dir(path: Path) -> None:
    """Raise :class:`StateUnsafe` unless ``path`` is a real directory we own and only we write."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise _unsafe(path, "it is a symlink", "symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise _unsafe(path, "it is not a directory", "not_a_directory")
    if info.st_uid != os.geteuid():
        raise _unsafe(path, "it is not owned by the current user", "not_owner")
    if info.st_mode & 0o022:
        raise _unsafe(path, "it is writable by group or others", "writable_by_others")


def prepare_state_dir(root: Path) -> Path:
    """Create the state directory (mode 0700) when missing, then check it."""
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        pass
    check_private_dir(root)
    return root


def _check_db_file(path: Path, *, tighten: bool) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise _unsafe(path, "it is a symlink", "symlink")
    if not stat.S_ISREG(info.st_mode):
        raise _unsafe(path, "it is not a regular file", "not_a_file")
    if info.st_uid != os.geteuid():
        raise _unsafe(path, "it is not owned by the current user", "not_owner")
    if tighten and info.st_mode & 0o077:
        os.chmod(path, 0o600)


def _check_name_part(value: str, what: str) -> str:
    if not isinstance(value, str) or _NAME_PART_RE.fullmatch(value) is None or value in {".", ".."}:
        raise StoreInputError(f"{what} must be up to 64 characters of A-Za-z0-9._-")
    return value


def create_private_file(root: Path, *, prefix: str = "", suffix: str = "") -> tuple[int, Path]:
    """Create a new file in ``<root>/tmp`` (0700) with mode 0600; return its open fd and path.

    ``O_CREAT|O_EXCL|O_NOFOLLOW``: an existing file or a planted symlink is never reused or
    followed, a new random name is tried instead. The caller closes the fd.
    """
    _check_name_part(prefix, "prefix")
    _check_name_part(suffix, "suffix")
    root = prepare_state_dir(Path(root))
    tmp = root / TMP_DIR_NAME
    try:
        os.mkdir(tmp, 0o700)
    except FileExistsError:
        pass
    check_private_dir(tmp)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    for _ in range(_TMP_NAME_ATTEMPTS):
        path = tmp / f"{prefix}{secrets.token_hex(8)}{suffix}"
        try:
            return os.open(path, flags, 0o600), path
        except FileExistsError:
            continue
    raise StoreError(f"could not create a unique file in {tmp}", reason="tmp_name_collision")


# --- value validation ---------------------------------------------------------------------


def _need_id(kind: str, value: object, what: str) -> str:
    if not is_valid_id(kind, value):
        raise StoreInputError(f"invalid {what}")
    assert isinstance(value, str)
    return value


def _check_json(value: object, depth: int = 0) -> None:
    if depth > _MAX_JSON_DEPTH:
        raise StoreInputError("event data is nested too deeply")
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise StoreInputError("event data holds a non-finite number")
        return
    if isinstance(value, list):
        for entry in value:
            _check_json(entry, depth + 1)
        return
    if isinstance(value, dict):
        for key, entry in value.items():
            if not isinstance(key, str):
                raise StoreInputError("event data keys must be strings")
            _check_json(entry, depth + 1)
        return
    raise StoreInputError(f"event data holds a {type(value).__name__}, which is not JSON")


def _encode_data(data: object) -> str:
    if not isinstance(data, dict):
        raise StoreInputError("event data must be a JSON object")
    _check_json(data)
    encoded = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    if len(encoded) > MAX_EVENT_BYTES:
        raise StoreInputError(f"event data is over {MAX_EVENT_BYTES} bytes")
    return encoded


def _check_limit(limit: object) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
        raise StoreInputError(f"limit must be an integer from 1 to {MAX_LIST_LIMIT}")
    return limit


# --- results ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Revision:
    n: int
    kind: str
    author: str | None
    sha256: str
    size: int
    created_at: str


@dataclass(frozen=True)
class Event:
    id: int
    ts: str
    item_id: str
    round_id: str | None
    kind: str
    data: dict[str, Any]


@dataclass(frozen=True)
class OutboxEvent:
    event_id: str
    hook: str
    item_id: str
    round_id: str | None
    payload: dict[str, Any]
    created_at: str


# --- the store ----------------------------------------------------------------------------


def _map_operational(error: sqlite3.OperationalError) -> StoreError | None:
    text = str(error).lower()
    if "locked" in text or "busy" in text:
        return StoreBusy(f"state.db is busy: {error}")
    if "readonly" in text:
        return StoreReadOnly(f"state.db is read-only: {error}")
    return None


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute(_USER_TABLES).fetchone() is not None


def _reference_schema(version: int) -> dict[str, set[str]]:
    """Tables and columns a store at ``version`` must have, built from the migrations."""
    ref = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for migration in MIGRATIONS:
            if migration.version > version:
                break
            for statement in migration.statements:
                ref.execute(statement)
        tables = [r[0] for r in ref.execute(_USER_TABLES)]
        return {t: {r[0] for r in ref.execute(_TABLE_COLUMNS, (t,))} for t in tables}
    finally:
        ref.close()


def _verify_schema(conn: sqlite3.Connection, version: int) -> None:
    expected = _reference_schema(version)
    actual_tables = {r[0] for r in conn.execute(_USER_TABLES)}
    for table in sorted(expected):
        if table not in actual_tables:
            raise StoreCorrupt(
                f"state.db claims schema version {version} but table {table!r} is missing",
                reason="schema_mismatch",
            )
        have = {r[0] for r in conn.execute(_TABLE_COLUMNS, (table,))}
        for column in sorted(expected[table] - have):
            raise StoreCorrupt(
                f"state.db table {table!r} is missing column {column!r}",
                reason="schema_mismatch",
            )
    ledger = [r[0] for r in conn.execute(_LEDGER_ROWS)]
    if ledger != list(range(1, version + 1)):
        raise StoreCorrupt(
            f"state.db migration ledger is {ledger}, expected versions 1..{version}",
            reason="schema_mismatch",
        )


def _newer(path: Path, found: int) -> StateUnsafe:
    return StateUnsafe(
        f"{path} has schema version {found}, newer than this review-watch understands "
        f"({latest_version()}); upgrade review-watch. A store is never downgraded.",
        reason="newer_schema",
    )


class Store:
    """An open ``state.db``. Use :meth:`open`; close with :meth:`close` or ``with``."""

    def __init__(
        self,
        root: Path,
        conn: sqlite3.Connection,
        *,
        readonly: bool,
        clock: Callable[[], str],
    ) -> None:
        self.root = root
        self.readonly = readonly
        self._conn: sqlite3.Connection | None = conn
        self._clock = clock

    # -- opening ---------------------------------------------------------------------------

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str] | None = None,
        *,
        readonly: bool = False,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> Store:
        """Open (creating and migrating when writable) the store under ``root``.

        A read-only open creates nothing and never migrates: a missing store is
        :class:`StoreMissing`, an older one :class:`StoreOutdated`.
        """
        root_path = Path(os.path.abspath(root)) if root is not None else state_dir()
        db_path = root_path / DB_NAME
        if readonly:
            try:
                check_private_dir(root_path)
            except FileNotFoundError:
                raise StoreMissing(f"no state directory at {root_path}") from None
            try:
                _check_db_file(db_path, tighten=False)
            except FileNotFoundError:
                raise StoreMissing(f"no state.db in {root_path}") from None
        else:
            prepare_state_dir(root_path)
            try:
                fd = os.open(
                    db_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
                os.close(fd)
            except FileExistsError:
                pass
            _check_db_file(db_path, tighten=True)
        cls._check_header(db_path)
        conn = cls._connect(db_path, readonly=readonly, busy_timeout_ms=busy_timeout_ms)
        try:
            cls._prepare(conn, db_path, readonly=readonly, clock=clock or utc_now)
        except BaseException:
            conn.close()
            raise
        return cls(root_path, conn, readonly=readonly, clock=clock or utc_now)

    @staticmethod
    def _check_header(db_path: Path) -> None:
        with open(db_path, "rb") as handle:
            head = handle.read(len(_SQLITE_MAGIC))
        if head and head != _SQLITE_MAGIC:
            raise StoreCorrupt(
                f"{db_path} is not a SQLite database (bad header); it was left untouched",
                reason="not_a_database",
            )

    @staticmethod
    def _connect(db_path: Path, *, readonly: bool, busy_timeout_ms: int) -> sqlite3.Connection:
        mode = "ro" if readonly else "rw"
        uri = f"file:{quote(str(db_path), safe='/')}?mode={mode}"
        try:
            return sqlite3.connect(
                uri, uri=True, isolation_level=None, timeout=busy_timeout_ms / 1000
            )
        except sqlite3.Error as error:
            raise StoreCorrupt(f"cannot open {db_path}: {error}", reason="open_failed") from error

    @classmethod
    def _prepare(
        cls, conn: sqlite3.Connection, db_path: Path, *, readonly: bool, clock: Callable[[], str]
    ) -> None:
        try:
            conn.execute(_PRAGMA_FK_ON)
            conn.execute(_PRAGMA_TRUSTED_OFF)
            version = conn.execute(_PRAGMA_VERSION).fetchone()[0]
            if version < 0:
                raise StoreCorrupt(
                    f"{db_path} has a negative schema version ({version})", reason="bad_version"
                )
            if version > latest_version():
                raise _newer(db_path, version)
            if not readonly:
                cls._enable_wal(conn)
            if version < latest_version():
                if readonly:
                    raise StoreOutdated(
                        f"{db_path} is at schema version {version}, this review-watch needs "
                        f"{latest_version()}; run a command that writes (such as poll) to migrate"
                    )
                version = cls._migrate(conn, db_path, clock)
            _verify_schema(conn, version)
        except sqlite3.OperationalError as error:
            mapped = _map_operational(error)
            if mapped is not None:
                raise mapped from error
            raise StoreCorrupt(f"{db_path}: {error}", reason="corrupt") from error
        except sqlite3.DatabaseError as error:
            raise StoreCorrupt(f"{db_path} is damaged: {error}", reason="not_a_database") from error

    @staticmethod
    def _enable_wal(conn: sqlite3.Connection) -> None:
        for attempt in range(5):
            try:
                mode = conn.execute(_PRAGMA_WAL).fetchone()[0]
            except sqlite3.OperationalError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
                continue
            if str(mode).lower() != "wal":
                raise StoreCorrupt(
                    f"state.db would not enter WAL mode (got {mode!r})", reason="no_wal"
                )
            return

    @staticmethod
    def _migrate(conn: sqlite3.Connection, db_path: Path, clock: Callable[[], str]) -> int:
        """Apply every missing migration under one write lock; all or nothing per migration."""
        conn.execute(_BEGIN)
        try:
            version = conn.execute(_PRAGMA_VERSION).fetchone()[0]  # re-read under the lock
            if version > latest_version():
                raise _newer(db_path, version)
            if version == 0 and _has_user_tables(conn):
                raise StoreCorrupt(
                    f"{db_path} has tables but no review-watch schema version; "
                    "it is not a review-watch store (nothing was changed)",
                    reason="unrecognized_database",
                )
            for migration in MIGRATIONS:
                if migration.version <= version:
                    continue
                try:
                    for statement in migration.statements:
                        conn.execute(statement)
                    reached = conn.execute(_PRAGMA_VERSION).fetchone()[0]
                    if reached != migration.version:
                        raise StoreMigrationError(
                            f"migration {migration.version} ({migration.name}) left schema "
                            f"version {reached}, expected {migration.version}"
                        )
                    conn.execute(_LEDGER_INSERT, (migration.version, migration.name, clock()))
                except sqlite3.OperationalError as error:
                    mapped = _map_operational(error)
                    if mapped is not None:
                        raise mapped from error
                    raise StoreMigrationError(
                        f"migration {migration.version} ({migration.name}) failed: {error}"
                    ) from error
                except sqlite3.Error as error:
                    raise StoreMigrationError(
                        f"migration {migration.version} ({migration.name}) failed: {error}"
                    ) from error
                version = migration.version
            conn.execute(_COMMIT)
            return version
        except BaseException:
            if conn.in_transaction:
                conn.execute(_ROLLBACK)
            raise

    # -- connection ------------------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreError("the store is closed", reason="closed")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Store:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def schema_version(self) -> int:
        return self.conn.execute(_PRAGMA_VERSION).fetchone()[0]

    def integrity_check(self) -> list[str]:
        """SQLite's integrity and foreign-key checks; an empty list means healthy."""
        problems = [str(r[0]) for r in self.conn.execute(_PRAGMA_INTEGRITY) if r[0] != "ok"]
        for table, rowid, parent, _fk in self.conn.execute(_PRAGMA_FK_CHECK):
            problems.append(f"foreign key violation: {table} row {rowid} references {parent}")
        return problems

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One write transaction (``BEGIN IMMEDIATE``); joins an open one instead of nesting.

        Commits on success, rolls back on any exception. A lock held past the busy timeout is
        :class:`StoreBusy`; a write on a read-only store is :class:`StoreReadOnly`.
        """
        conn = self.conn
        if conn.in_transaction:
            yield
            return
        try:
            conn.execute(_BEGIN)
        except sqlite3.OperationalError as error:
            mapped = _map_operational(error)
            if mapped is not None:
                raise mapped from error
            raise
        try:
            yield
            conn.execute(_COMMIT)
        except BaseException as error:
            if conn.in_transaction:
                conn.execute(_ROLLBACK)
            if isinstance(error, sqlite3.OperationalError):
                mapped = _map_operational(error)
                if mapped is not None:
                    raise mapped from error
            raise

    def _now(self) -> str:
        return self._clock()

    # -- references ------------------------------------------------------------------------

    def resolve_item_ref(self, ref: str) -> str:
        """Full item id for a full id or a unique prefix (``rw-`` optional, 4+ characters)."""
        if not isinstance(ref, str) or len(ref) > _MAX_REF_LENGTH:
            raise BadRef("item reference must be an item id or a prefix of at least 4 characters")
        rest = ref[3:] if ref.startswith("rw-") else ref
        if _REF_PREFIX_RE.fullmatch(rest) is None:
            raise BadRef(
                "item reference must be 4 to 8 characters of a-z and 2-7, after an optional rw-"
            )
        rows = [r[0] for r in self.conn.execute(_ITEM_BY_PREFIX, (len(rest), rest))]
        if not rows:
            raise RefNotFound(f"no item matches {ref!r}")
        if len(rows) > 1:
            raise RefAmbiguous(
                f"{len(rows)} items match {ref!r}; use more characters", candidates=rows[:20]
            )
        return rows[0]

    def resolve_round_ref(self, ref: str) -> str:
        """Full round id for ``<item id or prefix>#<n>``; the round must exist."""
        if not isinstance(ref, str) or len(ref) > _MAX_REF_LENGTH:
            raise BadRef("round reference must look like <item id>#<n>")
        parts = ref.split("#")
        if len(parts) != 2 or _ROUND_N_RE.fullmatch(parts[1]) is None:
            raise BadRef("round reference must look like <item id>#<n>, n from 1 to 999999999")
        round_id = f"{self.resolve_item_ref(parts[0])}#{parts[1]}"
        if self.conn.execute(_ROUND_EXISTS, (round_id,)).fetchone() is None:
            raise RefNotFound(f"no round {round_id}")
        return round_id

    # -- revisions -------------------------------------------------------------------------

    def add_revision(
        self,
        round_id: str,
        kind: str,
        data: bytes,
        *,
        author: str | None = None,
        created_at: str | None = None,
    ) -> Revision:
        """Store the next revision of a round.

        Revision 1 is the ``draft``; later ones are ``edit`` or ``reanchor`` with a human actor.
        At most 50 revisions per round and 8 MiB per revision; the bounds are checked under the
        write lock, so concurrent writers cannot overshoot.
        """
        if not isinstance(data, bytes):
            raise TypeError(f"revision data must be bytes, got {type(data).__name__}")
        _need_id("round_id", round_id, "round id")
        if kind not in REVISION_KINDS:
            raise StoreInputError(f"revision kind must be one of {sorted(REVISION_KINDS)}")
        if kind == "draft":
            if author is not None:
                raise StoreInputError("a draft revision has no author")
        elif not isinstance(author, str) or _ACTOR_RE.fullmatch(author) is None:
            raise StoreInputError("an edit or reanchor revision needs an actor like human:name")
        stamp = _check_ts(created_at) if created_at is not None else self._now()
        if len(data) > MAX_REVISION_BYTES:
            raise RevisionTooLarge(
                f"a revision is at most {MAX_REVISION_BYTES} bytes, got {len(data)}"
            )
        digest = hashlib.sha256(data).hexdigest()
        with self.transaction():
            if self.conn.execute(_ROUND_EXISTS, (round_id,)).fetchone() is None:
                raise RefNotFound(f"no round {round_id}")
            count, highest = self.conn.execute(_REV_STATS, (round_id,)).fetchone()
            if count >= MAX_REVISIONS_PER_ROUND:
                raise RevisionLimit(
                    f"round {round_id} already has {MAX_REVISIONS_PER_ROUND} revisions"
                )
            number = highest + 1
            if (number == 1) != (kind == "draft"):
                raise StoreInputError("revision 1 must be the draft, and only revision 1")
            self.conn.execute(
                _REV_INSERT, (round_id, number, kind, author, digest, len(data), data, stamp)
            )
        return Revision(number, kind, author, digest, len(data), stamp)

    def list_revisions(self, round_id: str) -> list[Revision]:
        _need_id("round_id", round_id, "round id")
        return [Revision(*row) for row in self.conn.execute(_REV_LIST, (round_id,))]

    def get_revision(self, round_id: str, n: int) -> bytes:
        """The stored bytes of revision ``n``, verified against its hash and size."""
        _need_id("round_id", round_id, "round id")
        if type(n) is not int or n < 1:
            raise StoreInputError("revision number must be a positive integer")
        row = self.conn.execute(_REV_GET, (round_id, n)).fetchone()
        if row is None:
            raise RefNotFound(f"no revision {n} of round {round_id}")
        blob, digest, size = row
        if blob is None:
            raise RefNotFound(f"revision {n} of round {round_id} was pruned")
        if len(blob) != size or hashlib.sha256(blob).hexdigest() != digest:
            raise StoreCorrupt(
                f"revision {n} of round {round_id} does not match its stored hash",
                reason="revision_hash_mismatch",
            )
        return bytes(blob)

    # -- events and the outbox -------------------------------------------------------------

    def _check_event_target(self, item_id: str, round_id: str | None) -> None:
        _need_id("item_id", item_id, "item id")
        if round_id is not None:
            _need_id("round_id", round_id, "round id")
            if not round_id.startswith(f"{item_id}#"):
                raise StoreInputError("the round does not belong to the item")

    def _require_rows(self, item_id: str, round_id: str | None) -> None:
        if self.conn.execute(_ITEM_EXISTS, (item_id,)).fetchone() is None:
            raise RefNotFound(f"no item {item_id}")
        if round_id is not None:
            if self.conn.execute(_ROUND_OF_ITEM, (round_id, item_id)).fetchone() is None:
                raise RefNotFound(f"no round {round_id}")

    def append_event(
        self,
        item_id: str,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        round_id: str | None = None,
        ts: str | None = None,
    ) -> int:
        """Append a log event of an item (and optionally one of its rounds); returns its id."""
        self._check_event_target(item_id, round_id)
        if not isinstance(kind, str) or _EVENT_KIND_RE.fullmatch(kind) is None:
            raise StoreInputError("event kind must be lowercase letters, digits and underscores")
        encoded = _encode_data({} if data is None else data)
        stamp = _check_ts(ts) if ts is not None else self._now()
        with self.transaction():
            self._require_rows(item_id, round_id)
            cursor = self.conn.execute(_EVENT_INSERT, (stamp, item_id, round_id, kind, encoded))
            return int(cursor.lastrowid or 0)

    def list_events(
        self,
        item_id: str,
        *,
        round_n: int | None = None,
        limit: int = DEFAULT_EVENT_LIMIT,
    ) -> list[Event]:
        """Log events of an item, oldest first (outbox rows are not log events)."""
        _need_id("item_id", item_id, "item id")
        _check_limit(limit)
        if round_n is None:
            rows = self.conn.execute(_EVENT_LIST_ITEM, (item_id, limit))
        else:
            if type(round_n) is not int or not 1 <= round_n <= 999_999_999:
                raise StoreInputError("round number must be from 1 to 999999999")
            rows = self.conn.execute(_EVENT_LIST_ROUND, (item_id, f"{item_id}#{round_n}", limit))
        return [Event(r[0], r[1], r[2], r[3], r[4], json.loads(r[5])) for r in rows]

    def enqueue_outbox(
        self,
        item_id: str,
        hook: str,
        payload: Mapping[str, Any] | None = None,
        *,
        round_id: str | None = None,
        ts: str | None = None,
    ) -> str:
        """Queue a hook delivery; returns its ``event_id`` (``<object id>-<hook>-<n>``).

        ``n`` counts per (object, hook), where the object is the round when given, else the
        item. Joins the caller's transaction, so the row commits with the state change.
        """
        self._check_event_target(item_id, round_id)
        if hook not in OUTBOX_HOOKS:
            raise StoreInputError(f"hook must be one of {sorted(OUTBOX_HOOKS)}")
        encoded = _encode_data({} if payload is None else payload)
        stamp = _check_ts(ts) if ts is not None else self._now()
        object_id = round_id if round_id is not None else item_id
        with self.transaction():
            self._require_rows(item_id, round_id)
            seq = self.conn.execute(_OUTBOX_SEQ, (object_id, hook)).fetchone()[0] + 1
            event_id = f"{object_id}-{hook}-{seq}"
            self.conn.execute(
                _OUTBOX_INSERT,
                (stamp, item_id, round_id, hook, encoded, hook, object_id, seq, event_id),
            )
        return event_id

    def pending_outbox(self, limit: int = 100) -> list[OutboxEvent]:
        """Undelivered outbox rows, oldest first."""
        _check_limit(limit)
        rows = self.conn.execute(_OUTBOX_PENDING, (limit,))
        return [OutboxEvent(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5]) for r in rows]

    def mark_outbox_delivered(self, event_id: str, *, ts: str | None = None) -> bool:
        """Mark one outbox row delivered; False when unknown or already delivered."""
        if not isinstance(event_id, str):
            raise StoreInputError("event_id must be a string")
        stamp = _check_ts(ts) if ts is not None else self._now()
        with self.transaction():
            return self.conn.execute(_OUTBOX_DELIVER, (stamp, event_id)).rowcount > 0
