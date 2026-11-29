"""Copy the per-item event mirror into ``log.jsonl`` (issue #28).

Every writer (items, rounds, launch, finalize, closure) appends its records to the ``events``
table in the transaction that changes the state; ``log.jsonl`` is the public export of those
records. The poll cycle is the one place that copies them, so a record is never lost to a crash
between a state change and a log write, and a command that only reads (``show``) never writes
the log.

* A cursor in ``meta`` (``log_event_cursor``, an event id) says how far the copy got. It is
  advanced after each record, so a crash repeats at most the record in flight (at-least-once).
* The first cycle on a store with no cursor starts at the newest event: older records were
  logged by the earlier code or never were, and copying them would repeat them.
* ``hook_result`` events are skipped: the hook runner writes those to the log itself (the
  ``events`` copy is for ``logs``). Outbox rows (``hook`` not null) are not events.
* A record the log refuses (a shape the schema does not allow) is dropped and counted: the
  cycle never fails because of one bad row, and nothing is truncated or repaired. A failure of
  the log itself (busy, I/O) stops the copy; the cursor stays and the next cycle resumes.
* A mirrored record's ``ts`` is the time it was copied, not the time the event happened (the
  log writer stamps it); the event's own time is in ``state.db`` and in ``logs``.
* Everything a record carries goes through :class:`~review_watch.log.LogWriter`, which refuses
  patterns and sanitizes free text, so no tool output reaches the log unchecked.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final

from . import pollstate
from .log import LogError, LogRecordInvalid, LogWriter
from .store import Store, StoreError

META_CURSOR: Final = "log_event_cursor"
BATCH: Final = 500
SKIPPED_KINDS: Final = frozenset({"hook_result"})

_MAX_ID: Final = "SELECT coalesce(max(id), 0) FROM events"
_NEXT: Final = (
    "SELECT id, kind, level, data FROM events WHERE id > ? AND hook IS NULL ORDER BY id LIMIT ?"
)


@dataclass(frozen=True)
class CopyReport:
    copied: int = 0
    dropped: int = 0  # refused by the log's validation
    stopped: bool = False  # the log itself failed; the next cycle resumes
    code: str | None = None  # why it stopped: ``store_error`` or ``internal_error`` (the log)


def _cursor(store: Store) -> int | None:
    value = pollstate.get_json(store.conn, META_CURSOR)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _put(store: Store, value: int) -> None:
    """Move the cursor forward, never back (a replaced poller must not make a copy replay)."""
    with store.transaction():
        current = _cursor(store)
        if current is None or value > current:
            pollstate.put_json(store.conn, META_CURSOR, value, store.now())


def start_cursor(store: Store) -> int:
    """The cursor, created at the newest event id when the store has none."""
    current = _cursor(store)
    if current is not None:
        return current
    newest = int(store.conn.execute(_MAX_ID).fetchone()[0])
    _put(store, newest)
    return newest


def copy_events(store: Store, writer: LogWriter) -> CopyReport:
    """Append every event after the cursor to ``log.jsonl``, oldest first."""
    cursor = start_cursor(store)
    copied = dropped = 0
    while True:
        try:
            rows = store.conn.execute(_NEXT, (cursor, BATCH)).fetchall()
        except StoreError:
            return CopyReport(copied, dropped, True, "store_error")
        if not rows:
            return CopyReport(copied, dropped)
        for event_id, kind, level, raw in rows:
            if kind not in SKIPPED_KINDS:
                try:
                    fields = json.loads(raw)
                    if not isinstance(fields, dict):
                        raise LogRecordInvalid("event data is not an object")
                    writer.write(kind, level, **fields)
                    copied += 1
                except (ValueError, TypeError, RecursionError, LogRecordInvalid):
                    dropped += 1
                except LogError:
                    return CopyReport(copied, dropped, True, "internal_error")
            cursor = event_id
            try:
                _put(store, cursor)
            except StoreError:
                return CopyReport(copied, dropped, True, "store_error")


__all__ = ["CopyReport", "copy_events", "start_cursor"]
