"""``prune``: forget old state, never an item of an open PR (issue #35; interface: ``prune``).

What it does, in this order (each step is its own transaction, so a failure leaves a consistent
store and a rerun finishes the job):

1. **Items.** A ``closed`` item (PR merged or closed) whose last change is older than the closed
   retention is deleted with its rounds, revisions, runs and events (foreign-key cascade). An
   item that is not ``closed`` is never deleted, so the request key, the round count for
   ``max_rounds`` and a rejection survive. A ``posted``, ``rejected`` or ``skipped`` item older
   than the retention keeps its rows and loses only the draft blobs of its terminal rounds (the
   revision rows stay, so revision 1's hash record, ``n``, ``kind`` and ``size`` survive).
2. **Events.** Rows of the per-item mirror older than ``retention.log`` that belong to a terminal
   item, are already copied to ``log.jsonl`` (id at or below the ``logsync`` cursor) and are not
   the item's newest row (event stamps never move back; the newest row anchors them). Outbox
   rows (``hook`` not null) are never deleted one by one: a delivered row removed alone would
   let the next ``seq`` reissue its ``event_id``; only the whole-item cascade removes them.
3. **Meta.** ``ob:*`` backoff rows whose outbox event is gone and ``veto:*`` rows of items that
   no longer exist.
4. **Log.** Records of ``log.jsonl`` older than ``retention.log`` whose item is terminal or
   deleted (and records that name no item) are dropped through
   :meth:`~review_watch.log.LockedLog.rewrite` under the log lock, so a concurrent append is
   never lost. ``audit.jsonl`` is never opened for writing here.
5. **tmp/.** Regular files older than 24 hours, or whose name holds the whole id of a terminal
   item as a token (forward-looking: the edit command names no file after an item yet).
   ``tmp/`` is checked and opened before anything is deleted, so an unsafe one changes nothing.
   The steps commit independently; after a failure (for instance ``log_busy``) a rerun is safe.

A deletion is refused (a ``skipped`` result with a reason code) while anything may still need the
item: a round that is not terminal (``round_in_flight``), a live ``poll`` or round lease
(``poll_running``, ``round_leased``), a pending cancel of a job or run of one of its rounds
(``cancel_pending``, ``meta_damaged`` when the list is unreadable), an undelivered outbox row
(``undelivered_events``) or an event the log copy has not reached (``log_not_synced``). Every
decision is re-read inside the transaction that applies it.

**The daily limit counts from events**, so nothing younger than ``MIN_EVENT_AGE`` (2 days, more
than any local day) is ever deleted by items, events or the log, whatever ``--older-than`` or
``retention.log`` say; a smaller value is clamped and a warning (``older_than_clamped``,
``retention_log_clamped``, ``retention_closed_clamped``) says so. Revision trimming touches no
event and is not clamped.

Unknown facts keep the data: an unknown item state counts as live, a log record with an
unreadable ``ts`` or malformed item field is kept, a damaged cursor stops event deletion. The
log rewrite itself discards blank, torn-tail and over-long lines.
"""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from .command import CommandResult, Context
from .config import parse_duration
from .errors import CliError, usage_error
from .hooks import OUTBOX_META_PREFIX, outbox_meta_key
from .items import CLOSURE_PENDING_KEY, VETO_KEY_PREFIX
from .launch import CANCEL_PENDING_KEY
from .leases import Leases
from .log import LogRecordInvalid, check_ts, log_lock, parse_line, read_log
from .logsync import META_CURSOR
from .poll import LEASE_NAME as POLL_LEASE
from .pollstate import get_json
from .store import (
    DB_NAME,
    TMP_DIR_NAME,
    Store,
    StoreError,
    StoreMissing,
    check_private_dir,
    format_utc,
    state_dir,
)

MIN_EVENT_AGE: Final = timedelta(days=2)
TMP_MAX_AGE: Final = timedelta(hours=24)
EVENT_BATCH: Final = 1000

_TERMINAL_ROUNDS: Final = "('posted', 'failed', 'rejected', 'closed')"
_QUIET_ITEM_STATES: Final = "('closed', 'posted', 'rejected', 'skipped')"
_TRIM_STATES: Final = frozenset({"posted", "rejected", "skipped"})
_NEVER: Final = "0000-00-00T00:00:00.000000Z"  # sorts before every stored timestamp
_ITEM_RE: Final = re.compile(r"(?<![A-Za-z0-9])rw-[a-z2-7]{8}(?![A-Za-z0-9])")
_RECORD_ID_RE: Final = re.compile(r"(rw-[a-z2-7]{8})(?:#[1-9][0-9]{0,8})?")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"

_ITEMS: Final = """
SELECT i.id, i.state, i.updated_at,
       coalesce((SELECT max(r.updated_at) FROM rounds r WHERE r.item_id = i.id), '')
FROM items i ORDER BY i.id
"""
_ITEM_ONE: Final = """
SELECT i.state, i.updated_at, i.pr_id,
       coalesce((SELECT max(r.updated_at) FROM rounds r WHERE r.item_id = i.id), '')
FROM items i WHERE i.id = ?
"""
_ROUNDS: Final = "SELECT id, state FROM rounds WHERE item_id = ?"
_UNDELIVERED: Final = """
SELECT 1 FROM events WHERE hook IS NOT NULL AND delivered_at IS NULL
  AND (item_id = :item OR object_id = :item OR substr(object_id, 1, 12) = :prefix) LIMIT 1
"""
_UNCOPIED: Final = "SELECT 1 FROM events WHERE item_id = ? AND hook IS NULL AND id > ? LIMIT 1"
_HAS_EVENTS: Final = "SELECT 1 FROM events WHERE item_id = ? AND hook IS NULL LIMIT 1"
_TRIMMABLE: Final = f"""
SELECT count(*) FROM revisions v JOIN rounds r ON r.id = v.round_id
WHERE r.item_id = ? AND r.state IN {_TERMINAL_ROUNDS} AND v.blob IS NOT NULL
"""
_TRIM: Final = f"""
UPDATE revisions SET blob = NULL WHERE blob IS NOT NULL
  AND round_id IN (SELECT id FROM rounds WHERE item_id = ? AND state IN {_TERMINAL_ROUNDS})
"""
_STALE_EVENTS: Final = f"""
SELECT e.id FROM events e JOIN items i ON i.id = e.item_id
WHERE e.hook IS NULL AND e.ts < :cutoff AND e.id <= :cursor
  AND i.state IN {_QUIET_ITEM_STATES}
  AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id
                  AND r.state NOT IN {_TERMINAL_ROUNDS})
  AND e.id < (SELECT max(x.id) FROM events x WHERE x.item_id = e.item_id AND x.hook IS NULL)
  AND NOT (e.kind = 'round_state' AND e.round_id IS NOT NULL
           AND EXISTS (SELECT 1 FROM events y WHERE y.round_id = e.round_id AND y.hook IS NULL
                       AND y.kind = 'round_state' AND y.ts >= :cutoff))
  AND NOT (e.kind = 'round_not_created'
           AND e.id > coalesce((SELECT max(z.id) FROM events z WHERE z.item_id = e.item_id
                                AND z.hook IS NULL AND z.kind = 'round_state'), 0))
ORDER BY e.id LIMIT :limit
"""
_LIVE_ITEMS: Final = f"""
SELECT i.id FROM items i
WHERE i.state NOT IN {_QUIET_ITEM_STATES}
   OR EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id AND r.state NOT IN {_TERMINAL_ROUNDS})
"""
_QUIET_ITEMS: Final = f"""
SELECT i.id FROM items i
WHERE NOT (i.state NOT IN {_QUIET_ITEM_STATES}
   OR EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id AND r.state NOT IN {_TERMINAL_ROUNDS}))
"""


@dataclass
class Report:
    results: list[dict[str, Any]] = field(default_factory=list)
    warnings: set[str] = field(default_factory=set)
    events: int = 0
    meta_rows: int = 0
    log_records: int = 0
    tmp_files: int = 0


@dataclass(frozen=True)
class Cutoffs:
    delete: str  # a closed item changed before this is deletable
    trim: str  # a quiet item changed before this loses its draft blobs
    log: str  # events and log records older than this may go
    now: datetime


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp, _TS_FORMAT).replace(tzinfo=UTC)


def _before(now: datetime, age: timedelta) -> str:
    """The stamp ``age`` before ``now``; before year 1 nothing is old enough (:data:`_NEVER`).
    ``format_utc`` zero-pads the year, so an early year sorts before every real stamp."""
    try:
        return format_utc(now - age)
    except (OverflowError, ValueError):
        return _NEVER


def _age(text: str) -> timedelta:
    try:
        return timedelta(seconds=parse_duration(text))
    except (ValueError, OverflowError) as error:
        raise usage_error(f"--older-than: {error}") from error


def make_cutoffs(
    now: datetime, closed: str, log: str, older_than: str | None
) -> tuple[Cutoffs, set[str]]:
    """The three cutoffs and the clamp warnings. ``older_than`` replaces both retentions."""
    warnings: set[str] = set()
    closed_age = _age(older_than if older_than is not None else closed)
    log_age = _age(older_than if older_than is not None else log)
    delete_age, event_age = closed_age, log_age
    if closed_age < MIN_EVENT_AGE:
        delete_age = MIN_EVENT_AGE
        warnings.add("older_than_clamped" if older_than is not None else "retention_closed_clamped")
    if log_age < MIN_EVENT_AGE:
        event_age = MIN_EVENT_AGE
        warnings.add("older_than_clamped" if older_than is not None else "retention_log_clamped")
    return Cutoffs(
        delete=_before(now, delete_age),
        trim=_before(now, closed_age),
        log=_before(now, event_age),
        now=now,
    ), warnings


# --- items ------------------------------------------------------------------------------


def _pending_rounds(conn: sqlite3.Connection) -> set[str] | None:
    """Round ids named by a pending cancel, or None when a list is damaged (fail closed)."""
    found: set[str] = set()
    for key in (CLOSURE_PENDING_KEY, CANCEL_PENDING_KEY):
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            continue
        try:
            doc = json.loads(row[0])
        except (ValueError, TypeError, RecursionError):
            return None
        if not isinstance(doc, dict):
            return None
        found.update(k for k in doc if isinstance(k, str))
    return found


def _live(leases: Leases, name: str) -> bool | None:
    """Is the lease held? None when it cannot be read (the caller refuses)."""
    try:
        info = leases.inspect(name)
    except StoreError:
        return None
    return info is not None and info.held


def _judge(
    conn: sqlite3.Connection, leases: Leases, item_id: str, cut: Cutoffs
) -> tuple[str, str | None] | None:
    """What to do with one item: ``("delete"|"trim", None)``, ``("skipped", reason)`` or None.

    Called inside the transaction that applies the decision (or a read snapshot for a dry run),
    so what it reads is what the write sees."""
    row = conn.execute(_ITEM_ONE, (item_id,)).fetchone()
    if row is None:
        return None
    state, updated, _pr_id, rounds_changed = row
    last = max(str(updated), str(rounds_changed))
    rounds = conn.execute(_ROUNDS, (item_id,)).fetchall()
    if state == "closed" and last < cut.delete:
        return _delete_blocker(conn, leases, item_id, rounds)
    if state in _TRIM_STATES and last < cut.trim:
        if not conn.execute(_TRIMMABLE, (item_id,)).fetchone()[0]:
            return None
        for round_id, _state in rounds:
            if _live(leases, f"round:{round_id}") is not False:
                return "skipped", "round_leased"
        return "trim", None
    return None


def _delete_blocker(
    conn: sqlite3.Connection, leases: Leases, item_id: str, rounds: list[Any]
) -> tuple[str, str | None]:
    if any(state not in ("posted", "failed", "rejected", "closed") for _id, state in rounds):
        return "skipped", "round_in_flight"
    if _live(leases, POLL_LEASE) is not False:
        return "skipped", "poll_running"
    for round_id, _state in rounds:
        if _live(leases, f"round:{round_id}") is not False:
            return "skipped", "round_leased"
    pending = _pending_rounds(conn)
    if pending is None:
        return "skipped", "meta_damaged"
    if any(round_id in pending for round_id, _state in rounds):
        return "skipped", "cancel_pending"
    if conn.execute(_UNDELIVERED, {"item": item_id, "prefix": item_id + "#"}).fetchone():
        return "skipped", "undelivered_events"
    cursor = _cursor(conn)
    if conn.execute(_HAS_EVENTS, (item_id,)).fetchone() and (
        cursor is None or conn.execute(_UNCOPIED, (item_id, cursor)).fetchone()
    ):
        return "skipped", "log_not_synced"
    return "delete", None


def _cursor(conn: sqlite3.Connection) -> int | None:
    value = get_json(conn, META_CURSOR)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _apply(conn: sqlite3.Connection, item_id: str, action: str) -> None:
    if action == "trim":
        conn.execute(_TRIM, (item_id,))
        return
    pr_id = conn.execute("SELECT pr_id FROM items WHERE id = ?", (item_id,)).fetchone()[0]
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))  # cascades rounds, events, ...
    conn.execute("DELETE FROM meta WHERE key = ?", (VETO_KEY_PREFIX + item_id,))
    conn.execute(
        "DELETE FROM prs WHERE pr_id = ? AND NOT EXISTS (SELECT 1 FROM items WHERE pr_id = ?)",
        (pr_id, pr_id),
    )
    conn.execute(  # a revert watch (migration 4) ends with the last item of its pull request
        "DELETE FROM revert_watches WHERE pr_id = ?"
        " AND NOT EXISTS (SELECT 1 FROM items WHERE pr_id = ?)",
        (pr_id, pr_id),
    )


def _prune_items(store: Store, cut: Cutoffs, dry_run: bool, report: Report) -> None:
    conn = store.conn
    leases = Leases(store)
    with store.read_snapshot():
        rows = conn.execute(_ITEMS).fetchall()
    candidates = [
        item_id
        for item_id, state, updated, changed in rows
        if max(str(updated), str(changed)) < (cut.delete if state == "closed" else cut.trim)
        and (state == "closed" or state in _TRIM_STATES)
    ]
    for item_id in candidates:
        scope = store.read_snapshot() if dry_run else store.transaction()
        with scope:
            verdict = _judge(conn, leases, item_id, cut)
            if verdict is None:
                continue
            action, reason = verdict
            if action == "skipped":
                report.results.append({"item": item_id, "result": "skipped", "reason": reason})
                continue
            if not dry_run:
                _apply(conn, item_id, action)
        done = {"delete": "deleted", "trim": "trimmed"}[action]
        name = f"would_{action}" if dry_run else done
        report.results.append({"item": item_id, "result": name, "reason": None})


# --- events and meta --------------------------------------------------------------------


def _prune_events(store: Store, cut: Cutoffs, dry_run: bool, report: Report) -> None:
    conn = store.conn
    if dry_run:
        with store.read_snapshot():
            cursor = _cursor(conn)
            if cursor is not None:
                report.events = len(
                    conn.execute(
                        _STALE_EVENTS, {"cutoff": cut.log, "cursor": cursor, "limit": -1}
                    ).fetchall()
                )
        return
    while True:
        with store.transaction():
            cursor = _cursor(conn)  # re-read: a copy may be mid-flight, never trust a stale one
            if cursor is None:
                return
            ids = [
                r[0]
                for r in conn.execute(
                    _STALE_EVENTS, {"cutoff": cut.log, "cursor": cursor, "limit": EVENT_BATCH}
                )
            ]
            if not ids:
                return
            conn.executemany("DELETE FROM events WHERE id = ?", [(i,) for i in ids])
            report.events += len(ids)


def _orphan_meta(conn: sqlite3.Connection) -> list[str]:
    live = {
        outbox_meta_key(eid)
        for (eid,) in conn.execute("SELECT event_id FROM events WHERE event_id IS NOT NULL")
    }
    orphans = [
        key
        for (key,) in conn.execute(
            "SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
            (len(OUTBOX_META_PREFIX), OUTBOX_META_PREFIX),
        )
        if key not in live
    ]
    orphans += [
        key
        for (key,) in conn.execute(
            "SELECT key FROM meta WHERE substr(key, 1, ?) = ?"
            " AND substr(key, ?) NOT IN (SELECT id FROM items)",
            (len(VETO_KEY_PREFIX), VETO_KEY_PREFIX, len(VETO_KEY_PREFIX) + 1),
        )
    ]
    return orphans


def _prune_meta(store: Store, dry_run: bool, report: Report) -> None:
    conn = store.conn
    with store.read_snapshot() if dry_run else store.transaction():
        orphans = _orphan_meta(conn)
        report.meta_rows = len(orphans)
        if not dry_run:
            conn.executemany("DELETE FROM meta WHERE key = ?", [(k,) for k in orphans])


# --- log.jsonl --------------------------------------------------------------------------


def _record_items(record: dict[str, Any]) -> set[str] | None:
    """The item ids a log record names (none for a record about no item); None when a field is
    malformed (the record is kept)."""
    found: set[str] = set()
    for name in ("item", "round"):
        if name not in record:
            continue
        value = record[name]
        if not isinstance(value, str):
            return None
        match = _RECORD_ID_RE.fullmatch(value)
        if match is None:
            return None
        found.add(match.group(1))
    return found


def droppable(record: Any, cutoff: str, live: set[str]) -> bool:
    """May this stored log line go? Only a valid record older than ``cutoff`` that names no live
    item. Anything else (garbage, an unreadable stamp, a malformed item field) is kept."""
    if not isinstance(record, dict):
        return False
    try:
        stamp = check_ts(record.get("ts"))
    except LogRecordInvalid:
        return False
    if stamp >= cutoff:
        return False
    items = _record_items(record)
    return items is not None and not (items & live)


def _live_items(store: Store) -> set[str]:
    with store.read_snapshot():
        return {r[0] for r in store.conn.execute(_LIVE_ITEMS)}


def _prune_log(store: Store, root: Path, cut: Cutoffs, dry_run: bool, report: Report) -> None:
    if dry_run:
        live = _live_items(store)
        read = read_log(root)
        report.log_records = sum(1 for r in read.records if droppable(r, cut.log, live))
        return
    dropped = 0

    def keep(lines: Iterator[bytes]) -> Iterator[bytes]:
        nonlocal dropped
        for raw in lines:
            if droppable(parse_line(raw), cut.log, live):
                dropped += 1
            else:
                yield raw

    with log_lock(root) as locked:
        live = _live_items(store)  # read inside the lock: an item reopened meanwhile stays live
        locked.rewrite(keep)
    report.log_records = dropped


# --- tmp/ -------------------------------------------------------------------------------


def _open_tmp(root: Path) -> int | None:
    """An fd on a safe ``tmp/`` (None when there is none); fails ``state_unsafe`` otherwise."""
    tmp = root / TMP_DIR_NAME
    try:
        check_private_dir(tmp)
        return os.open(tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise CliError(
                "state_unsafe", "tmp/ cannot be opened safely", reason="symlink"
            ) from error
        raise


def _prune_tmp(fd: int, quiet: set[str], cut: Cutoffs, dry_run: bool, report: Report) -> None:
    old = cut.now.timestamp() - TMP_MAX_AGE.total_seconds()
    for name in os.listdir(fd):
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            continue  # never follow or remove a link, a directory or a stranger's file
        ids = {m.group(0) for m in _ITEM_RE.finditer(name)}
        if not (info.st_mtime < old or (ids and ids <= quiet)):
            continue
        if not dry_run:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                continue
        report.tmp_files += 1


# --- the command ------------------------------------------------------------------------


def run(
    store: Store,
    root: Path,
    cutoffs: Cutoffs,
    *,
    dry_run: bool,
    report: Report,
) -> Report:
    tmp_fd = _open_tmp(root)  # before any deletion: an unsafe tmp/ changes nothing
    try:
        _prune_items(store, cutoffs, dry_run, report)
        _prune_events(store, cutoffs, dry_run, report)
        _prune_meta(store, dry_run, report)
        _prune_log(store, root, cutoffs, dry_run, report)
        if tmp_fd is not None:
            with store.read_snapshot():
                quiet = {r[0] for r in store.conn.execute(_QUIET_ITEMS)}
            _prune_tmp(tmp_fd, quiet, cutoffs, dry_run, report)
    finally:
        if tmp_fd is not None:
            os.close(tmp_fd)
    return report


def prune_command(ctx: Context) -> CommandResult:
    args = ctx.args
    retention = ctx.config.settings.retention
    older_than = args.older_than
    dry_run = bool(args.dry_run)
    make_cutoffs(datetime.now(UTC), retention.closed, retention.log, older_than)  # usage first
    if not dry_run and not os.path.lexists(state_dir() / DB_NAME):
        raise StoreMissing(f"no state.db in {state_dir()}")  # a real run never creates a store
    store_cm = Store.open(readonly=True) if dry_run else Store.open()
    with store_cm as store:
        now = _parse(store.now())
        cutoffs, warnings = make_cutoffs(now, retention.closed, retention.log, older_than)
        report = Report(warnings=warnings)
        run(store, store.root, cutoffs, dry_run=dry_run, report=report)
    shown = older_than if older_than is not None else retention.closed
    data = {
        "older_than": shown,
        "results": report.results,
        "warnings": sorted(report.warnings),
        "dry_run": dry_run,
    }
    return CommandResult(data, _lines(report, dry_run))


def _lines(report: Report, dry_run: bool) -> list[str]:
    lines = [
        f"{r['result']} {r['item']}" + (f" ({r['reason']})" if r["reason"] else "")
        for r in report.results
    ]
    verb = "would remove" if dry_run else "removed"
    lines.append(f"{verb} {report.events} event row(s), {report.meta_rows} meta row(s)")
    lines.append(f"{verb} {report.log_records} log record(s), {report.tmp_files} tmp file(s)")
    lines.extend(f"warning: {w}" for w in sorted(report.warnings))
    return lines


__all__ = ["MIN_EVENT_AGE", "Cutoffs", "Report", "droppable", "make_cutoffs", "prune_command"]
