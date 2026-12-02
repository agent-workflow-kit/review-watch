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
* Every refusal (newer, foreign, damaged or mismatching store) is decided before the file is
  written: no ``journal_mode`` change, no migration, no mode change on a refused store.
* Outbox rows are only ever removed by the whole-item cascade (issue #35), never one by one,
  which keeps the per-(object, hook) counter and so every ``event_id`` unique for good.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import struct
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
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
HOST_OUTBOX_HOOKS: Final = frozenset({"post-attention"})
LOG_LEVELS: Final = frozenset({"debug", "info", "warn", "error"})
MAX_BUSY_TIMEOUT_MS: Final = 3_600_000

_SQLITE_MAGIC: Final = b"SQLite format 3\x00"
_HUMAN_ACTOR_RE: Final = re.compile(r"human:[A-Za-z0-9._@-]{1,64}")
_TS_RE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_EVENT_KIND_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_REF_PREFIX_RE: Final = re.compile(r"[a-z2-7]{4,8}")
_ROUND_N_RE: Final = re.compile(r"[1-9][0-9]{0,8}")
_NAME_PART_RE: Final = re.compile(r"[A-Za-z0-9._-]{0,64}")
_MAX_REF_LENGTH: Final = 300
_MAX_INT: Final = 2**31 - 1  # every integer handed to SQLite is bounded well below int64
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_HEADER_SIZE: Final = 100
_VERSION_OFFSET: Final = 60
_MAX_JSON_DEPTH: Final = 20
_TMP_NAME_ATTEMPTS: Final = 10


# --- errors -----------------------------------------------------------------------------


class StoreError(Exception):
    """Base of every store failure; carries the exit code and error-envelope fields."""

    exit_code: int = 1
    code: str = "internal"
    reason: str = "store_error"

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if reason is not None:
            self.reason = reason
        self.details: dict[str, Any] = details or {}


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

    def __init__(
        self,
        message: str,
        *,
        schema_version: int | None = None,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, reason=reason, details=details)
        # Kept off ``details`` so the envelope the read commands print does not change.
        self.schema_version = schema_version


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


class StoreIOError(StoreError):
    """The operating system or SQLite could not read or write the store (exit 12).

    ``store_disk_full`` for a full disk or quota, ``store_io`` for any other I/O failure.
    """

    exit_code = 12
    code = "failed"
    reason = "store_io"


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
    """A round already holds the maximum number of revisions (exit 2 ``usage`` ``invalid_draft``).

    ``invalid_draft`` is the documented reason; ``details["cause"]`` says which bound.
    """

    exit_code = 2
    code = "usage"
    reason = "invalid_draft"

    def __init__(self, message: str) -> None:
        super().__init__(f"revision_limit: {message}", details={"cause": "revision_limit"})


class RevisionTooLarge(StoreError):
    """A revision is larger than the per-revision bound (exit 2 ``usage`` ``invalid_draft``)."""

    exit_code = 2
    code = "usage"
    reason = "invalid_draft"

    def __init__(self, message: str) -> None:
        super().__init__(f"revision_too_large: {message}", details={"cause": "revision_too_large"})


# --- time -------------------------------------------------------------------------------


def format_utc(moment: datetime) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SS.ffffffZ``, the one stored timestamp format."""
    moment = moment.astimezone(UTC)
    # strftime("%Y") does not zero-pad years below 1000 on glibc; a short year would sort wrong
    return f"{moment.year:04d}" + moment.strftime("-%m-%dT%H:%M:%S.%fZ")


def utc_now() -> str:
    return format_utc(datetime.now(UTC))


def check_ts(value: object) -> str:
    if isinstance(value, str) and _TS_RE.fullmatch(value) is not None:
        try:
            datetime.strptime(value, _TS_FORMAT)
        except ValueError:
            pass
        else:
            return value
    raise StoreInputError("timestamp must be a real UTC moment, YYYY-MM-DDTHH:MM:SS.ffffffZ")


# --- migrations -------------------------------------------------------------------------


@dataclass(frozen=True)
class Migration:
    """One forward step: static statements, the last one setting ``PRAGMA user_version``."""

    version: int
    name: str
    statements: tuple[str, ...]


# Column mapping between the stored rounds and the documented round object (interface.md,
# Result objects): ``item`` is ``item_id``; ``post`` is ``post_result``; ``post_gate``,
# ``approve_gate`` and ``auto_blocked_by`` are kept together in ``gate_records`` (JSON);
# ``failure`` and ``last_failure`` are JSON; ``meta`` is the JSON of ``meta.review_run``.
# ``base_ref`` is the documented base (the pr-comment ``anchor.base_ref``); ``base_sha`` is an
# extra the schema keeps for a pinned base commit and is not part of the round object.
_V1: Final = Migration(
    1,
    "initial schema",
    (
        """CREATE TABLE schema_migrations (
            version INTEGER PRIMARY KEY CHECK (typeof(version) = 'integer' AND version >= 1),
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
            not_found_count INTEGER NOT NULL DEFAULT 0
                CHECK (typeof(not_found_count) = 'integer' AND not_found_count >= 0),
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
            n INTEGER NOT NULL
                CHECK (typeof(n) = 'integer' AND n BETWEEN 1 AND 999999999),
            state TEXT NOT NULL,
            queue_reason TEXT,
            reason TEXT,
            rev INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rev) = 'integer' AND rev >= 0),
            trigger TEXT,
            head_sha TEXT,
            base_sha TEXT,
            base_ref TEXT,
            tier INTEGER
                CHECK (tier IS NULL OR (typeof(tier) = 'integer' AND tier BETWEEN 0 AND 3)),
            tier_reasons TEXT,
            phase TEXT,
            run_id TEXT,
            run_ids TEXT,
            job_id TEXT,
            attempt INTEGER NOT NULL DEFAULT 0
                CHECK (typeof(attempt) = 'integer' AND attempt >= 0),
            draft_id TEXT,
            meta TEXT,
            hook_decision_ids TEXT,
            not_before TEXT,
            launch_override TEXT,
            limit_exempt INTEGER NOT NULL DEFAULT 0 CHECK (limit_exempt IN (0, 1)),
            escalations INTEGER NOT NULL DEFAULT 0
                CHECK (typeof(escalations) = 'integer' AND escalations >= 0),
            escalation_kind TEXT,
            escalated_since TEXT,
            last_failure TEXT,
            session_launched INTEGER NOT NULL DEFAULT 0 CHECK (session_launched IN (0, 1)),
            gate_records TEXT,
            flags TEXT,
            revision INTEGER
                CHECK (revision IS NULL OR (typeof(revision) = 'integer' AND revision >= 1)),
            edited INTEGER NOT NULL DEFAULT 0 CHECK (edited IN (0, 1)),
            reanchored INTEGER NOT NULL DEFAULT 0 CHECK (reanchored IN (0, 1)),
            stale_reason TEXT,
            stale_head_sha TEXT,
            stale_since TEXT,
            reject_reason TEXT,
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
            n INTEGER NOT NULL CHECK (typeof(n) = 'integer' AND n >= 1),
            kind TEXT NOT NULL,
            author TEXT,
            sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
            size INTEGER NOT NULL CHECK (typeof(size) = 'integer' AND size >= 0),
            blob BLOB,
            created_at TEXT NOT NULL,
            PRIMARY KEY (round_id, n),
            CHECK (blob IS NULL OR length(blob) = size)
        )""",
        """CREATE TABLE runs (
            round_id TEXT NOT NULL REFERENCES rounds (id) ON DELETE CASCADE,
            run_id TEXT NOT NULL,
            attempt INTEGER NOT NULL CHECK (typeof(attempt) = 'integer' AND attempt >= 0),
            state TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (round_id, run_id)
        )""",
        """CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            item_id TEXT REFERENCES items (id) ON DELETE CASCADE,
            round_id TEXT REFERENCES rounds (id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            data TEXT NOT NULL,
            hook TEXT,
            object_id TEXT,
            seq INTEGER CHECK (seq IS NULL OR (typeof(seq) = 'integer' AND seq >= 1)),
            event_id TEXT,
            delivered_at TEXT,
            CHECK (item_id IS NOT NULL OR (hook IS NOT NULL AND round_id IS NULL)),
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
            holder_pid INTEGER NOT NULL CHECK (typeof(holder_pid) = 'integer' AND holder_pid >= 0),
            holder_start TEXT NOT NULL,
            token TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            renewed_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        """CREATE TABLE hosts (
            host TEXT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0
                CHECK (typeof(consecutive_failures) = 'integer' AND consecutive_failures >= 0),
            last_error TEXT,
            last_alert_at TEXT,
            updated_at TEXT NOT NULL
        )""",
        "PRAGMA user_version = 1",
    ),
)

# Issue #15 (items): a compare-and-set revision per item, the snapshot bookkeeping snapshot
# selection reads (``last_snapshot_at`` is wall-clock epoch seconds, like ``prs.last_failed_at``),
# the request state's observation time (the GitLab re-request rule), the listed ``updated_at`` of
# a pull request (selection compares it as an instant) and ``meta`` (one-row facts such as the
# trust fingerprint of the skip rules).
_V2: Final = Migration(
    2,
    "items: revision, snapshot bookkeeping, listed updated_at, meta",
    (
        "ALTER TABLE items ADD COLUMN rev INTEGER NOT NULL DEFAULT 0"
        " CHECK (typeof(rev) = 'integer' AND rev >= 0)",
        "ALTER TABLE items ADD COLUMN last_snapshot_at REAL",
        "ALTER TABLE items ADD COLUMN posted_since_snapshot INTEGER NOT NULL DEFAULT 0"
        " CHECK (posted_since_snapshot IN (0, 1))",
        "ALTER TABLE items ADD COLUMN needs_snapshot INTEGER NOT NULL DEFAULT 0"
        " CHECK (needs_snapshot IN (0, 1))",
        "ALTER TABLE items ADD COLUMN request_seen_at TEXT",
        "ALTER TABLE prs ADD COLUMN listed_updated_at TEXT",
        "ALTER TABLE prs ADD COLUMN last_failed_at REAL",
        """CREATE TABLE meta (
            key TEXT PRIMARY KEY CHECK (length(key) BETWEEN 1 AND 64),
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "PRAGMA user_version = 2",
    ),
)

# Issue #43 (approve, D-26): one approval record per round, in its own table so that the terminal
# ``posted`` round (which the compare-and-set writer refuses to change on purpose) is never
# touched. ``rev`` is the record's own compare-and-set counter; ``uncertain`` and ``attempts``
# follow the post intent's rules. ``error`` and ``result`` are JSON text (checked on read).
_V3: Final = Migration(
    3,
    "approvals: one approval record per posted round",
    (
        """CREATE TABLE approvals (
            round_id TEXT PRIMARY KEY REFERENCES rounds (id) ON DELETE CASCADE,
            item_id TEXT NOT NULL REFERENCES items (id) ON DELETE CASCADE,
            state TEXT NOT NULL CHECK (state IN ('approving', 'approved', 'not_approved')),
            rev INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rev) = 'integer' AND rev >= 0),
            uncertain INTEGER NOT NULL DEFAULT 0 CHECK (uncertain IN (0, 1)),
            attempts INTEGER NOT NULL CHECK (typeof(attempts) = 'integer' AND attempts >= 1),
            call_started_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            head_sha TEXT NOT NULL CHECK (length(head_sha) = 40),
            base_ref TEXT NOT NULL,
            plan_sha256 TEXT NOT NULL CHECK (length(plan_sha256) = 64),
            error TEXT,
            result TEXT,
            started_at TEXT NOT NULL,
            approved_at TEXT,
            updated_at TEXT NOT NULL,
            CHECK ((state = 'approved') = (approved_at IS NOT NULL)),
            CHECK (state <> 'not_approved' OR uncertain = 0)
        )""",
        "CREATE INDEX approvals_item ON approvals (item_id)",
        "PRAGMA user_version = 3",
    ),
)

# Issue #44 (revert detector, D-27): one watch row per pull request. ``pr_id`` is the identity
# (the host-global id; a PR has one row however many items it has); ``item_id`` is the PR's newest
# item and goes to NULL when that item is pruned (``prune`` deletes the row with the last item of
# the ``pr_id``). No title, ref name or diff text is ever stored: ``repo`` and ``pr`` are the
# store's own identifiers, the rest are enums, shas, stamps and error codes. ``rev`` is the row's
# compare-and-set counter.
_V4: Final = Migration(
    4,
    "revert_watches: one revert watch per pull request",
    (
        """CREATE TABLE revert_watches (
            pr_id TEXT PRIMARY KEY,
            item_id TEXT REFERENCES items (id) ON DELETE SET NULL,
            repo TEXT NOT NULL,
            pr TEXT NOT NULL,
            state TEXT NOT NULL CHECK (
                state IN ('watching', 'found', 'filed', 'expired', 'ineligible')
            ),
            reason TEXT CHECK (
                reason IS NULL OR reason IN
                    ('merged', 'not_merged', 'no_decision', 'revert_found', 'revert_gone',
                     'filed', 'expired')
            ),
            merged_at TEXT,
            merged_head_sha TEXT CHECK (merged_head_sha IS NULL OR length(merged_head_sha) = 40),
            merge_commit_sha TEXT CHECK (
                merge_commit_sha IS NULL OR length(merge_commit_sha) = 40
            ),
            revert_pr TEXT,
            revert_merge_commit_sha TEXT CHECK (
                revert_merge_commit_sha IS NULL OR length(revert_merge_commit_sha) = 40
            ),
            found_at TEXT,
            checks INTEGER NOT NULL DEFAULT 0 CHECK (typeof(checks) = 'integer' AND checks >= 0),
            next_check_at TEXT,
            last_error TEXT,
            rev INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rev) = 'integer' AND rev >= 0),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK (
                state <> 'found' OR (
                    revert_pr IS NOT NULL AND revert_merge_commit_sha IS NOT NULL
                    AND found_at IS NOT NULL
                )
            )
        )""",
        "CREATE INDEX revert_watches_due ON revert_watches (state, next_check_at)",
        "PRAGMA user_version = 4",
    ),
)

# Append-only: never edit or reorder a released migration; add the next number.
MIGRATIONS: tuple[Migration, ...] = (_V1, _V2, _V3, _V4)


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
_USER_INDEXES: Final = (
    "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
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
    "INSERT INTO events (ts, item_id, round_id, kind, level, data) VALUES (?, ?, ?, ?, ?, ?)"
)
# The newest N rows, returned oldest first.
_EVENT_LIST_ITEM: Final = (
    "SELECT id, ts, item_id, round_id, kind, level, data FROM ("
    "SELECT id, ts, item_id, round_id, kind, level, data FROM events"
    " WHERE item_id = ? AND hook IS NULL ORDER BY id DESC LIMIT ?) ORDER BY id"
)
_EVENT_LIST_ROUND: Final = (
    "SELECT id, ts, item_id, round_id, kind, level, data FROM ("
    "SELECT id, ts, item_id, round_id, kind, level, data FROM events"
    " WHERE item_id = ? AND round_id = ? AND hook IS NULL ORDER BY id DESC LIMIT ?)"
    " ORDER BY id"
)
# The counter is max(seq) + 1: safe because outbox rows are never deleted one by one (only by
# the whole-item cascade, issue #35), so a delivered row's number is never handed out again.
_OUTBOX_SEQ: Final = "SELECT coalesce(max(seq), 0) FROM events WHERE object_id = ? AND hook = ?"
_OUTBOX_INSERT: Final = (
    "INSERT INTO events (ts, item_id, round_id, kind, data, hook, object_id, seq, event_id)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_OUTBOX_PENDING: Final = (
    "SELECT event_id, hook, item_id, round_id, object_id, data, ts, id FROM events"
    " WHERE hook IS NOT NULL AND delivered_at IS NULL AND id > ? ORDER BY id LIMIT ?"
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


def map_oserror(error: OSError, path: Path) -> StoreError:
    """A documented store error for an operating-system failure on ``path``."""
    if isinstance(error, (NotADirectoryError, FileExistsError)):
        return _unsafe(path, "a path component is not a directory", "not_a_directory")
    if error.errno == errno.ELOOP:
        return _unsafe(path, "it is a symlink", "symlink")
    if isinstance(error, PermissionError):
        return _unsafe(path, "the current user may not access it", "inaccessible")
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return StoreIOError(f"no space left for {path}: {error.strerror}", reason="store_disk_full")
    return StoreIOError(f"cannot use {path}: {error.strerror or error}")


def check_private_dir(path: Path) -> None:
    """Raise :class:`StateUnsafe` unless ``path`` is a real directory we own and only we write.

    A missing ``path`` raises :class:`FileNotFoundError` (callers decide what that means).
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise map_oserror(error, path) from error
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
    try:
        root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.mkdir(root, 0o700)
        except FileExistsError:
            pass
    except OSError as error:
        raise map_oserror(error, root) from error
    try:
        check_private_dir(root)
    except FileNotFoundError as error:
        raise map_oserror(error, root) from error
    return root


def _check_db_file(path: Path, *, tighten: bool) -> None:
    """Check ``state.db``; a writable open tightens loose modes, a read-only one refuses them."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise map_oserror(error, path) from error
    if stat.S_ISLNK(info.st_mode):
        raise _unsafe(path, "it is a symlink", "symlink")
    if not stat.S_ISREG(info.st_mode):
        raise _unsafe(path, "it is not a regular file", "not_a_file")
    if info.st_uid != os.geteuid():
        raise _unsafe(path, "it is not owned by the current user", "not_owner")
    if tighten:
        if stat.S_IMODE(info.st_mode) != 0o600:
            try:
                os.chmod(path, 0o600)
            except OSError as error:
                raise map_oserror(error, path) from error
    elif info.st_mode & 0o022:
        raise _unsafe(path, "it is writable by group or others", "writable_by_others")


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
    except OSError as error:
        raise map_oserror(error, tmp) from error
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


def _check_busy_timeout(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_BUSY_TIMEOUT_MS:
        raise StoreInputError(f"busy_timeout_ms must be an integer from 0 to {MAX_BUSY_TIMEOUT_MS}")
    return value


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
    level: str
    data: dict[str, Any]


@dataclass(frozen=True)
class OutboxEvent:
    event_id: str
    hook: str
    item_id: str | None  # None for a host-scoped event
    round_id: str | None
    object_id: str  # the round, item or host the event_id counts under
    payload: dict[str, Any]
    created_at: str
    seq: int = 0  # the table's row order; pass it as ``after`` to read the next page


# Event ids queued by this context while a ``capture_outbox`` block is open (per-invocation
# ``--hook`` delivery: only the rows a command queued itself may reach its flag hooks).
_OUTBOX_SINK: ContextVar[list[str] | None] = ContextVar("rw_outbox_sink", default=None)


@contextmanager
def capture_outbox() -> Iterator[list[str]]:
    """Collect the ``event_id`` of every outbox row this context queues inside the block."""
    sink: list[str] = []
    token = _OUTBOX_SINK.set(sink)
    try:
        yield sink
    finally:
        _OUTBOX_SINK.reset(token)


# --- the store ----------------------------------------------------------------------------


def _map_operational(error: sqlite3.OperationalError) -> StoreError | None:
    """A documented store error for a SQLite failure that is not damage; None when unknown."""
    text = str(error).lower()
    if "locked" in text or "busy" in text:
        return StoreBusy(f"state.db is busy: {error}")
    if "readonly" in text:
        return StoreReadOnly(f"state.db is read-only: {error}")
    if "disk is full" in text or "database or disk is full" in text:
        return StoreIOError(f"state.db cannot grow: {error}", reason="store_disk_full")
    if "disk i/o" in text or "unable to open" in text:
        return StoreIOError(f"state.db could not be read or written: {error}")
    return None


def _wrap_operational(error: sqlite3.OperationalError) -> StoreError:
    return _map_operational(error) or StoreIOError(f"state.db operation failed: {error}")


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute(_USER_TABLES).fetchone() is not None


def _has_wal_content(db_path: Path) -> bool:
    """True when a non-empty ``-wal`` sits next to ``db_path`` (it may hold committed pages)."""
    try:
        return os.stat(f"{db_path}-wal").st_size > 0
    except OSError:
        return False


def _reference_schema(version: int) -> tuple[dict[str, set[str]], set[str]]:
    """Tables with columns, and index names, a store at ``version`` must have."""
    ref = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for migration in MIGRATIONS:
            if migration.version > version:
                break
            for statement in migration.statements:
                ref.execute(statement)
        tables = [r[0] for r in ref.execute(_USER_TABLES)]
        columns = {t: {r[0] for r in ref.execute(_TABLE_COLUMNS, (t,))} for t in tables}
        return columns, {r[0] for r in ref.execute(_USER_INDEXES)}
    finally:
        ref.close()


def _verify_schema(conn: sqlite3.Connection, version: int) -> None:
    expected, expected_indexes = _reference_schema(version)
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
    have_indexes = {r[0] for r in conn.execute(_USER_INDEXES)}
    for index in sorted(expected_indexes - have_indexes):
        raise StoreCorrupt(f"state.db is missing index {index!r}", reason="schema_mismatch")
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
        existing: bool = False,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> Store:
        """Open (creating and migrating when writable) the store under ``root``.

        A read-only open never creates, migrates or changes a mode: a missing store is
        :class:`StoreMissing`, an older one :class:`StoreOutdated`, and a group or other
        writable ``state.db`` is refused. Refusals are decided from the file header before
        SQLite touches the file. Opening a live WAL store read-only may still create the
        ``-shm`` and ``-wal`` sidecars (SQLite needs them to read a WAL database).

        A writable open decides every refusal (newer, foreign, damaged, mismatching) before it
        switches the file to WAL or migrates it, so a refused store is left byte for byte as
        it was found.

        ``existing=True`` (``nudge``, #41) is the write-capable open that never creates or
        migrates: it checks and refuses exactly as a read-only open does (a missing or empty
        store is :class:`StoreMissing`, an older one :class:`StoreOutdated`, a loose mode is
        refused, never tightened) and then connects for writing, without switching the journal
        mode.
        """
        if readonly and existing:
            raise StoreInputError("readonly and existing cannot be combined")
        if root is not None and (not isinstance(root, (str, os.PathLike)) or not str(root)):
            raise StoreInputError("root must be a non-empty path or None")
        _check_busy_timeout(busy_timeout_ms)
        root_path = Path(os.path.abspath(root)) if root is not None else state_dir()
        db_path = root_path / DB_NAME
        now = clock or utc_now
        no_create = readonly or existing
        try:
            if no_create:
                try:
                    check_private_dir(root_path)
                except FileNotFoundError:
                    raise StoreMissing(f"no state directory at {root_path}") from None
                try:
                    _check_db_file(db_path, tighten=False)
                except FileNotFoundError:
                    raise StoreMissing(f"no state.db in {root_path}") from None
                if existing and not os.access(db_path, os.W_OK):
                    # SQLite would create read-only -wal/-shm sidecars next to it.
                    raise StoreReadOnly(f"state.db is read-only: {db_path} is not writable")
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
            cls._check_header(db_path, readonly=no_create)
        except OSError as error:
            raise map_oserror(error, db_path) from error
        conn = cls._connect(db_path, readonly=readonly, busy_timeout_ms=busy_timeout_ms)
        try:
            cls._prepare(conn, db_path, readonly=no_create, clock=now, migrate=not no_create)
        except BaseException:
            conn.close()
            raise
        return cls(root_path, conn, readonly=readonly, clock=now)

    @staticmethod
    def _check_header(db_path: Path, *, readonly: bool) -> None:
        """Refuse a file that is not ours from its raw 100-byte header, without SQLite.

        Bad magic, a short file, a negative or newer ``user_version`` are refused for every open;
        a read-only open treats an empty file as a missing store and refuses version 0 (never a
        store of ours) unless a
        non-empty ``-wal`` may still hold the first migration. OSError propagates to the caller.
        """
        fd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            head = os.read(fd, _HEADER_SIZE)
        finally:
            os.close(fd)
        if not head:
            if readonly:
                # A first-time writer creates the file before its migration commits.
                raise StoreMissing(f"{db_path} is empty; no store has been initialised yet")
            return
        if len(head) < _HEADER_SIZE or head[: len(_SQLITE_MAGIC)] != _SQLITE_MAGIC:
            raise StoreCorrupt(
                f"{db_path} is not a SQLite database (bad header); it was left untouched",
                reason="not_a_database",
            )
        (version,) = struct.unpack(">i", head[_VERSION_OFFSET : _VERSION_OFFSET + 4])
        if version < 0:
            raise StoreCorrupt(
                f"{db_path} has a negative schema version ({version})", reason="bad_version"
            )
        if version > latest_version():
            raise _newer(db_path, version)
        if version == 0 and readonly and not _has_wal_content(db_path):
            raise StoreCorrupt(
                f"{db_path} has no review-watch schema version; "
                "it is not a review-watch store (nothing was changed)",
                reason="unrecognized_database",
            )

    @staticmethod
    def _connect(db_path: Path, *, readonly: bool, busy_timeout_ms: int) -> sqlite3.Connection:
        mode = "ro" if readonly else "rw"
        uri = f"file:{quote(str(db_path), safe='/')}?mode={mode}"
        try:
            return sqlite3.connect(
                uri, uri=True, isolation_level=None, timeout=busy_timeout_ms / 1000
            )
        except sqlite3.OperationalError as error:
            mapped = _map_operational(error)
            if mapped is not None:
                raise mapped from error
            raise StoreCorrupt(f"cannot open {db_path}: {error}", reason="open_failed") from error
        except sqlite3.Error as error:
            raise StoreCorrupt(f"cannot open {db_path}: {error}", reason="open_failed") from error

    @staticmethod
    def _inspect(conn: sqlite3.Connection, db_path: Path, *, readonly: bool) -> int:
        """Read the version, table presence and schema in one snapshot; refuse before any write.

        One deferred read transaction keeps a first-open migration committed by another process
        from landing between the reads (which would look like a foreign database).
        """
        conn.execute("BEGIN")
        try:
            version = conn.execute(_PRAGMA_VERSION).fetchone()[0]
            if version < 0:
                raise StoreCorrupt(
                    f"{db_path} has a negative schema version ({version})", reason="bad_version"
                )
            if version > latest_version():
                raise _newer(db_path, version)
            if version == 0 and (readonly or _has_user_tables(conn)):
                raise StoreCorrupt(
                    f"{db_path} has tables but no review-watch schema version; "
                    "it is not a review-watch store (nothing was changed)"
                    if not readonly
                    else f"{db_path} has no review-watch schema version; "
                    "it is not a review-watch store (nothing was changed)",
                    reason="unrecognized_database",
                )
            if version > 0:
                _verify_schema(conn, version)
            return int(version)
        finally:
            conn.execute(_ROLLBACK)

    @classmethod
    def _prepare(
        cls,
        conn: sqlite3.Connection,
        db_path: Path,
        *,
        readonly: bool,
        clock: Callable[[], str],
        migrate: bool,
    ) -> None:
        try:
            conn.execute(_PRAGMA_FK_ON)
            conn.execute(_PRAGMA_TRUSTED_OFF)
            version = cls._inspect(conn, db_path, readonly=readonly)
            if version < latest_version() and readonly:
                raise StoreOutdated(
                    f"{db_path} is at schema version {version}, this review-watch needs "
                    f"{latest_version()}; run a command that writes (such as poll) to migrate",
                    schema_version=version,
                )
            if migrate:
                cls._enable_wal(conn)
                if version < latest_version():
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
                    conn.execute(
                        _LEDGER_INSERT, (migration.version, migration.name, check_ts(clock()))
                    )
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
            raise _wrap_operational(error) from error
        try:
            yield
            conn.execute(_COMMIT)
        except BaseException as error:
            if conn.in_transaction:
                conn.execute(_ROLLBACK)
            if isinstance(error, sqlite3.OperationalError):
                raise _wrap_operational(error) from error
            raise

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """One deferred read transaction: every read inside sees the same committed state, so a
        concurrent writer cannot split a multi-read view (``list``, ``show``, ``status``).
        Joins an open transaction; never writes, always ends with a rollback."""
        conn = self.conn
        if conn.in_transaction:
            yield
            return
        try:
            conn.execute("BEGIN")
        except sqlite3.OperationalError as error:
            raise _wrap_operational(error) from error
        try:
            yield
        finally:
            if conn.in_transaction:
                conn.execute(_ROLLBACK)

    def _now(self) -> str:
        return check_ts(self._clock())

    def now(self) -> str:
        """The store's clock as a stored timestamp (writers of item rows use it)."""
        return self._now()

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
        elif not isinstance(author, str) or _HUMAN_ACTOR_RE.fullmatch(author) is None:
            raise StoreInputError("an edit or reanchor revision needs a human actor (human:name)")
        stamp = check_ts(created_at) if created_at is not None else self._now()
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
        if type(n) is not int or not 1 <= n <= _MAX_INT:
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
        data: dict[str, Any] | None = None,
        *,
        round_id: str | None = None,
        level: str = "info",
        ts: str | None = None,
    ) -> int:
        """Append a log event of an item (and optionally one of its rounds); returns its id.

        ``level`` is one of the ``log.jsonl`` levels (``debug``, ``info``, ``warn``, ``error``).
        """
        self._check_event_target(item_id, round_id)
        if not isinstance(kind, str) or _EVENT_KIND_RE.fullmatch(kind) is None:
            raise StoreInputError("event kind must be lowercase letters, digits and underscores")
        if not isinstance(level, str) or level not in LOG_LEVELS:
            raise StoreInputError(f"event level must be one of {sorted(LOG_LEVELS)}")
        encoded = _encode_data({} if data is None else data)
        stamp = check_ts(ts) if ts is not None else self._now()
        with self.transaction():
            self._require_rows(item_id, round_id)
            cursor = self.conn.execute(
                _EVENT_INSERT, (stamp, item_id, round_id, kind, level, encoded)
            )
            return int(cursor.lastrowid or 0)

    def list_events(
        self,
        item_id: str,
        *,
        round_n: int | None = None,
        limit: int = DEFAULT_EVENT_LIMIT,
    ) -> list[Event]:
        """The newest ``limit`` log events of an item, oldest first (outbox rows are not events)."""
        _need_id("item_id", item_id, "item id")
        _check_limit(limit)
        if round_n is None:
            rows = self.conn.execute(_EVENT_LIST_ITEM, (item_id, limit))
        else:
            if type(round_n) is not int or not 1 <= round_n <= 999_999_999:
                raise StoreInputError("round number must be from 1 to 999999999")
            rows = self.conn.execute(_EVENT_LIST_ROUND, (item_id, f"{item_id}#{round_n}", limit))
        return [Event(r[0], r[1], r[2], r[3], r[4], r[5], json.loads(r[6])) for r in rows]

    def enqueue_outbox(
        self,
        item_id: str | None,
        hook: str,
        payload: dict[str, Any] | None = None,
        *,
        round_id: str | None = None,
        host: str | None = None,
        ts: str | None = None,
    ) -> str:
        """Queue a hook delivery; returns its ``event_id`` (``<object id>-<hook>-<n>``).

        The object is the round when given, else the item, else the ``host`` (host-scoped
        ``post-attention`` such as ``poll_failed``; pass ``item_id=None`` then). ``n`` counts per
        (object, hook). Joins the caller's transaction, so the row commits with the state change.

        Outbox rows are only removed by the whole-item cascade (issue #35), never one by one, so
        ``max(seq) + 1`` never reissues an ``event_id`` that was already delivered.
        """
        if host is not None:
            self._check_host_target(item_id, round_id, host, hook)
            object_id = host
        else:
            if item_id is None:
                raise StoreInputError("an outbox event needs an item or a host")
            self._check_event_target(item_id, round_id)
            object_id = round_id if round_id is not None else item_id
        if hook not in OUTBOX_HOOKS:
            raise StoreInputError(f"hook must be one of {sorted(OUTBOX_HOOKS)}")
        encoded = _encode_data({} if payload is None else payload)
        stamp = check_ts(ts) if ts is not None else self._now()
        with self.transaction():
            if item_id is not None:
                self._require_rows(item_id, round_id)
            seq = self.conn.execute(_OUTBOX_SEQ, (object_id, hook)).fetchone()[0] + 1
            event_id = f"{object_id}-{hook}-{seq}"
            self.conn.execute(
                _OUTBOX_INSERT,
                (stamp, item_id, round_id, hook, encoded, hook, object_id, seq, event_id),
            )
        sink = _OUTBOX_SINK.get()
        if sink is not None:
            sink.append(event_id)
        return event_id

    @staticmethod
    def _check_host_target(
        item_id: str | None, round_id: str | None, host: object, hook: str
    ) -> None:
        if item_id is not None or round_id is not None:
            raise StoreInputError("a host event has no item or round")
        if hook not in HOST_OUTBOX_HOOKS:
            raise StoreInputError(f"only {sorted(HOST_OUTBOX_HOOKS)} can be host-scoped")
        # A host that reads like an item id would make its event ids ambiguous.
        if not is_valid_id("host", host) or is_valid_id("item_id", host):
            raise StoreInputError("invalid host")

    def pending_outbox(self, limit: int = 100, *, after: int = 0) -> list[OutboxEvent]:
        """Undelivered outbox rows, oldest first; ``after`` is the ``seq`` of the last row seen."""
        _check_limit(limit)
        rows = self.conn.execute(_OUTBOX_PENDING, (after, limit))
        return [
            OutboxEvent(r[0], r[1], r[2], r[3], r[4], json.loads(r[5]), r[6], r[7]) for r in rows
        ]

    def mark_outbox_delivered(self, event_id: str, *, ts: str | None = None) -> bool:
        """Mark one outbox row delivered; False when unknown or already delivered."""
        if not isinstance(event_id, str):
            raise StoreInputError("event_id must be a string")
        stamp = check_ts(ts) if ts is not None else self._now()
        with self.transaction():
            return self.conn.execute(_OUTBOX_DELIVER, (stamp, event_id)).rowcount > 0


# --- revert watches (migration 4, issue #44) ---------------------------------------------

REVERT_WATCH_COLUMNS: Final = (
    "item_id", "repo", "pr", "state", "reason", "merged_at", "merged_head_sha",
    "merge_commit_sha", "revert_pr", "revert_merge_commit_sha", "found_at", "checks",
    "next_check_at", "last_error",
)  # fmt: skip
_WATCH_SELECT: Final = (
    "SELECT pr_id, " + ", ".join(REVERT_WATCH_COLUMNS) + ", rev, created_at, updated_at"
    " FROM revert_watches WHERE pr_id = ?"
)
_WATCH_INSERT: Final = (
    "INSERT INTO revert_watches (pr_id, " + ", ".join(REVERT_WATCH_COLUMNS) + ", rev,"
    " created_at, updated_at) VALUES (?, "
    + ", ".join("?" * len(REVERT_WATCH_COLUMNS))
    + ", 0, ?, ?)"
)
_WATCH_UPDATE: Final = (
    "UPDATE revert_watches SET "
    + ", ".join(f"{c} = ?" for c in REVERT_WATCH_COLUMNS)
    + ", rev = rev + 1, updated_at = ? WHERE pr_id = ? AND rev = ?"
)
_UNIQUE_VIOLATIONS: Final = frozenset({1555, 2067})  # PRIMARYKEY, UNIQUE


def get_revert_watch(conn: sqlite3.Connection, pr_id: str) -> dict[str, Any] | None:
    """The watch row of a pull request (``pr_id``, the columns, ``rev``, ``created_at``,
    ``updated_at``), or None when it has none."""
    row = conn.execute(_WATCH_SELECT, (pr_id,)).fetchone()
    if row is None:
        return None
    names = ("pr_id", *REVERT_WATCH_COLUMNS, "rev", "created_at", "updated_at")
    return dict(zip(names, row, strict=True))


def put_revert_watch(
    store: Store, pr_id: str, values: Mapping[str, str | int | None], *, expected_rev: int | None
) -> bool:
    """Insert (``expected_rev`` None) or update the watch iff its ``rev`` is still as read.
    ``values`` names every column of :data:`REVERT_WATCH_COLUMNS`. True when the write landed;
    False when another writer got there first (a lost compare-and-set). A value the table's
    ``CHECK`` or type rules refuse is a :class:`StoreInputError`."""
    if not isinstance(values, Mapping) or set(values) != set(REVERT_WATCH_COLUMNS):
        raise StoreInputError("values must name every revert watch column")
    for column, value in values.items():
        if value is not None and type(value) not in (str, int):
            raise StoreInputError(f"value for {column} must be a str, an int or None")
    if not isinstance(pr_id, str) or not pr_id or len(pr_id) > 256:
        raise StoreInputError("pr_id is not valid")
    row = [values[c] for c in REVERT_WATCH_COLUMNS]
    with store.transaction():
        stamp = store.now()
        try:
            if expected_rev is None:
                store.conn.execute(_WATCH_INSERT, [pr_id, *row, stamp, stamp])
                return True
            cur = store.conn.execute(_WATCH_UPDATE, [*row, stamp, pr_id, expected_rev])
            return cur.rowcount == 1
        except sqlite3.IntegrityError as error:
            if getattr(error, "sqlite_errorcode", 0) in _UNIQUE_VIOLATIONS:
                return False
            raise StoreInputError(f"write violates a revert watch constraint: {error}") from error
        except (sqlite3.DataError, OverflowError) as error:
            raise StoreInputError(f"write value out of range: {error}") from error
