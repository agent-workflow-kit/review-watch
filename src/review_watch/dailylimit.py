"""The daily limit: ``limits.rounds_per_day`` (issue #25; interface: Daily limit).

The limit is a flood bound, checked only when a round is about to be submitted. A round counts
once, at its **first launch**: the first ``round_state`` event of the round whose target is
``running`` (``queued -> running``, cause ``launched`` or ``run_adopted``). A retry
(``running -> queued -> running``) and a resume (``escalated -> running``, or ``escalated ->
queued -> running``) are later launches of a round that already ran, so they neither count nor
wait. A round with ``limit_exempt`` (a ``rerun --force``) neither counts nor waits.

**Counting is derived, not stored.** The count is the number of rounds whose first ``running``
event is stamped at or after the start of the current local day (``limits.timezone``, else the
machine's zone). That event is written by the launch's own transition, in its transaction, so a
round is counted exactly once however many pollers race or however often a launch is retried or
adopted, and a crash between the launch and the count cannot exist.

Failing closed: a clock that steps back (or forward and back) can only *raise* the count, since
event stamps never move back (the writer takes the later of the clock and the item's newest
stamp); an unusable zone or day computation holds the round rather than admitting it.

The count reads the event log: ``prune`` never deletes an item, event or log record younger than
2 days (``prune.MIN_EVENT_AGE``), clamping ``retention.log``, ``retention.closed`` and
``--older-than`` with a warning, and never deleting a ``round_state`` row of a round that still has
a younger one (a first ``running`` row must not be replaced by a later one), so pruning cannot
change the count.

Seams: :meth:`DailyLimit.admit` is the ``admit`` callable of
:class:`~review_watch.launch.Launcher` (called under the ``launch-slot`` lease, so two launches
never read the same count); :meth:`DailyLimit.settle` is for the poll cycle (#28), which calls it
before it launches so every waiting round shows ``daily_limit`` and the day's ``post-attention``
carries the whole backlog.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import LoadedConfig
from .hooks import enqueue_attention
from .leases import CasLost
from .pollstate import get_json, put_json
from .rounds import Attention, RoundRow, Rounds
from .store import Store, format_utc

__all__ = [
    "ATTENTION_META",
    "DailyLimit",
    "Settled",
    "day_start",
    "local_day",
    "rounds_started_today",
]

DAILY_LIMIT: Final = "daily_limit"
WAITING_SLOT: Final = "waiting_slot"
ATTENTION_META: Final = "daily_limit:attention"  # meta key: the local day the attention fired
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"


# --- the day ----------------------------------------------------------------------------------


def _zone(timezone: str | None) -> ZoneInfo | None:
    return ZoneInfo(timezone) if timezone is not None else None


def local_day(moment: datetime, timezone: str | None, *, strict: bool = False) -> date:
    """The local calendar day of ``moment`` (aware) in ``timezone``, else the machine's zone.

    An unknown zone is :class:`ValueError` when ``strict``, else the machine's zone."""
    try:
        zone = _zone(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        if strict:
            raise ValueError(f"unusable time zone {timezone!r}") from error
        zone = None
    return moment.astimezone(zone).date() if zone is not None else moment.astimezone().date()


def day_start(epoch: float, timezone: str | None, *, strict: bool = False) -> str:
    """The stored stamp of this local day's midnight (``limits.timezone``, else the machine's).

    The zone is applied to a naive local midnight, so a day on which the clocks change still
    starts at its own midnight, not at the current offset's. An unknown zone is
    :class:`ValueError` when ``strict``, else the machine's zone (display callers)."""
    moment = datetime.fromtimestamp(epoch, UTC)
    try:
        zone = _zone(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        if strict:
            raise ValueError(f"unusable time zone {timezone!r}") from error
        zone = None
    if zone is not None:
        local = moment.astimezone(zone)
        return format_utc(datetime.combine(local.date(), time.min, tzinfo=zone).astimezone(UTC))
    local_date = moment.astimezone().date()
    return format_utc(datetime.combine(local_date, time.min).astimezone().astimezone(UTC))


# --- the count --------------------------------------------------------------------------------

# ``CASE WHEN json_valid`` keeps one malformed ``events.data`` row from aborting a pass. The
# candidates are cut by ``ts`` first; the per-candidate checks then look only at that round.
_FIRST_RUNNING: Final = """
SELECT e.round_id FROM events e
WHERE e.hook IS NULL AND e.kind = 'round_state' AND e.round_id IS NOT NULL
  AND e.ts >= ?
  AND CASE WHEN json_valid(e.data) THEN json_extract(e.data, '$.to') END = 'running'
  AND NOT EXISTS (SELECT 1 FROM events x
                  WHERE x.round_id = e.round_id AND x.id < e.id AND x.hook IS NULL
                    AND x.kind = 'round_state'
                    AND CASE WHEN json_valid(x.data) THEN json_extract(x.data, '$.to') END
                        = 'running')
  AND NOT EXISTS (SELECT 1 FROM events x
                  WHERE x.round_id = e.round_id AND x.id < e.id AND x.hook IS NULL
                    AND x.kind = 'round_state'
                    AND CASE WHEN json_valid(x.data) THEN json_extract(x.data, '$.from') END
                        = 'escalated'
                    AND CASE WHEN json_valid(x.data) THEN json_extract(x.data, '$.to') END
                        = 'queued')
  AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.id = e.round_id AND r.limit_exempt = 1)
"""
_EVER_RAN: Final = """
SELECT 1 FROM events WHERE hook IS NULL AND kind = 'round_state' AND round_id = ?
  AND CASE WHEN json_valid(data) THEN json_extract(data, '$.to') END = 'running' LIMIT 1
"""


def rounds_started_today(conn: sqlite3.Connection, since: str) -> int:
    """Rounds whose first launch is stamped at or after ``since``, ``limit_exempt`` rounds
    excluded (the one counter ``status`` and the limit share)."""
    return int(conn.execute(f"SELECT count(*) FROM ({_FIRST_RUNNING})", (since,)).fetchone()[0])


# --- the limit --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settled:
    """What one :meth:`DailyLimit.settle` did."""

    started: int  # rounds counted today
    waiting: int  # queued rounds now showing ``daily_limit``
    changed: int  # rounds whose ``queue_reason`` it changed
    attention: str | None  # the event id of today's ``post-attention`` when it queued one


class DailyLimit:
    """The daily limit of one state store."""

    def __init__(
        self,
        store: Store,
        rounds: Rounds,
        *,
        rounds_per_day: int | None,
        timezone: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if rounds_per_day is not None and (type(rounds_per_day) is not int or rounds_per_day < 1):
            raise ValueError("rounds_per_day must be a positive integer or None")
        self.store = store
        self.rounds = rounds
        self.limit = rounds_per_day
        self.timezone = timezone
        self._clock = clock

    @classmethod
    def from_config(
        cls,
        store: Store,
        rounds: Rounds,
        loaded: LoadedConfig,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> DailyLimit:
        limits = loaded.settings.limits
        return cls(
            store, rounds, rounds_per_day=limits.rounds_per_day, timezone=limits.timezone,
            clock=clock,
        )  # fmt: skip

    # -- reads -----------------------------------------------------------------------------

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock().astimezone(UTC)
        return datetime.strptime(self.store.now(), _TS_FORMAT).replace(tzinfo=UTC)

    def started_today(self) -> int:
        """Rounds counted on the current local day. :class:`ValueError` for an unusable zone."""
        since = day_start(self._now().timestamp(), self.timezone, strict=True)
        return rounds_started_today(self.store.conn, since)

    def _counts(self, row: RoundRow) -> bool:
        """True when launching ``row`` would be a counted first launch.

        Decided by events, not ``attempt``: a retry of a launch that never reached ``running``
        is still the round's first counted launch. A resumed ``pre_run`` escalation carries a
        ``launch_override`` and is a resume, not a first launch."""
        if row.limit_exempt:
            return False
        override = self.store.conn.execute(
            "SELECT launch_override IS NOT NULL FROM rounds WHERE id = ?", (row.id,)
        ).fetchone()
        if override is not None and override[0]:
            return False
        return self.store.conn.execute(_EVER_RAN, (row.id,)).fetchone() is None

    def _at_limit(self) -> bool:
        if self.limit is None:
            return False
        try:
            return self.started_today() >= self.limit
        except ValueError:
            return True  # fail closed: a day that cannot be computed admits nothing

    # -- the launcher's seam ---------------------------------------------------------------

    def admit(self, row: RoundRow) -> str | None:
        """``'daily_limit'`` when ``row`` must wait for the limit, else None.

        Only a counted first launch waits; an exempt round, a retry and a resume never do. A
        hold is recorded (``queue_reason``, today's ``post-attention``) before it is returned.
        Call under the ``launch-slot`` lease."""
        if self.limit is None or not self._counts(row):
            return None
        if not self._at_limit():
            return None
        with self.store.transaction():
            self._show(
                row.id
            )  # a ``retry_wait`` round keeps its reason but still queues the day's attention
            self._attend()
        return DAILY_LIMIT

    # -- the poll cycle's seam -------------------------------------------------------------

    def settle(self) -> Settled:
        """Recompute ``queue_reason`` of every queued round that is waiting for a slot or the
        limit and, when any waits, queue the day's one ``post-attention``.

        Only ``waiting_slot`` and ``daily_limit`` are switched; ``held``, ``submit_failed`` and
        ``retry_wait`` (which precede ``daily_limit``) are never touched."""
        with self.store.transaction():
            at_limit = self._at_limit()
            changed = 0
            for round_id in self._switchable():
                row = self.rounds.get(round_id)
                target = DAILY_LIMIT if at_limit and self._counts(row) else WAITING_SLOT
                if row.queue_reason != target and self._switch(row, target):
                    changed += 1
            waiting = self._waiting()
            event = self._attend() if waiting else None
            try:
                started = self.started_today()
            except ValueError:
                started = 0
        return Settled(started, waiting, changed, event)

    # -- writes ----------------------------------------------------------------------------

    def _switchable(self) -> list[str]:
        return [
            r[0]
            for r in self.store.conn.execute(
                "SELECT id FROM rounds WHERE state = 'queued'"
                " AND queue_reason IN ('waiting_slot', 'daily_limit') ORDER BY created_at, id"
            )
        ]

    def _waiting(self) -> int:
        return int(
            self.store.conn.execute(
                "SELECT count(*) FROM rounds"
                " WHERE state = 'queued' AND queue_reason = 'daily_limit'"
            ).fetchone()[0]
        )

    def _retry_waiting(self) -> list[str]:
        """Queued ``retry_wait`` rounds: never switched, but held when they never ran."""
        return [
            r[0]
            for r in self.store.conn.execute(
                "SELECT id FROM rounds WHERE state = 'queued' AND queue_reason = 'retry_wait'"
                " ORDER BY created_at, id"
            )
        ]

    def _would_wait(self) -> int:
        """Queued rounds waiting on a slot or the limit that the limit would hold (the backlog
        at the moment the day's attention first fires, before a ``settle`` has switched them).
        A never-ran ``retry_wait`` round counts; a ``held`` round does not."""
        ids = self._switchable() + self._retry_waiting()
        return sum(1 for round_id in ids if self._counts(self.rounds.get(round_id)))

    def _switch(self, row: RoundRow, reason: str) -> bool:
        try:
            return self.rounds.set_queue_reason(row.id, reason, expect_rev=row.rev) is not None
        except CasLost:
            return False  # moved meanwhile: the next cycle decides

    def _show(self, round_id: str) -> None:
        row = self.rounds.get(round_id)
        if row.queue_reason == WAITING_SLOT:
            self._switch(row, DAILY_LIMIT)

    def _attend(self) -> str | None:
        """Queue today's ``post-attention`` unless it already fired this local day. The marker
        and the outbox row are written in one transaction, so a crash loses or repeats neither."""
        conn = self.store.conn
        try:
            today = local_day(self._now(), self.timezone, strict=True).isoformat()
        except ValueError:
            return None
        marker = get_json(conn, ATTENTION_META)
        if isinstance(marker, dict) and marker.get("day") == today:
            return None
        candidates = conn.execute(
            "SELECT id, item_id, queue_reason FROM rounds WHERE state = 'queued'"
            " AND queue_reason IN ('daily_limit', 'retry_wait') ORDER BY created_at, id"
        ).fetchall()
        first = next(
            (c for c in candidates if c[2] == DAILY_LIMIT or self._counts(self.rounds.get(c[0]))),
            None,
        )
        if first is None:
            return None
        details: dict[str, Any] = {"waiting": self._would_wait()}
        event = enqueue_attention(self.store, Attention(DAILY_LIMIT, "item", first[1], details))
        put_json(conn, ATTENTION_META, {"day": today}, self.store.now())
        return event
