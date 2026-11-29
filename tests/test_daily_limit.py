"""The daily limit (#25): counting at first launch, the hold, the day, the attention."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import dailylimit as dl
from review_watch.store import format_utc
from tests.faketools import Toolbox
from tests.launch_harness import Env, make_env


def mk(tmp_path: Path, tools: Toolbox, per_day: int | None = 2, zone: str | None = None) -> Env:
    extra = (
        "max_concurrent: 10\n"
        + f"limits:\n  rounds_per_day: {'null' if per_day is None else per_day}\n"
    )
    if zone:
        extra += f"  timezone: {zone}\n"
    return make_env(tmp_path, tools, extra=extra)


def limit_of(e: Env, now: datetime | None = None) -> dl.DailyLimit:
    clock = (lambda: now) if now is not None else None
    return dl.DailyLimit.from_config(e.db, e.book, e.loaded, clock=clock)


def mark_running(e: Env, rid: str, *, ts: str | None = None) -> None:
    """The round's launch transition (the event the count reads), as the launcher writes it."""
    row = e.book.get(rid)
    e.book.transition(
        rid, "running", "launched", expect_state="queued", expect_rev=row.rev,
        updates={"attempt": row.attempt + 1, "run_id": None},
    )  # fmt: skip
    if ts is not None:
        e.db.conn.execute(
            "UPDATE events SET ts = ? WHERE round_id = ? AND kind = 'round_state'"
            " AND id = (SELECT max(id) FROM events WHERE round_id = ?)",
            (ts, rid, rid),
        )


def retry(e: Env, rid: str) -> None:
    row = e.book.get(rid)
    e.book.transition(
        rid, "queued", "retry", expect_state="running", expect_rev=row.rev,
        updates={"queue_reason": "retry_wait"},
    )  # fmt: skip


def reason(e: Env, rid: str) -> Any:
    return e.row(rid)["queue_reason"]


NOW = datetime(2026, 10, 2, 15, 0, tzinfo=UTC)


def test_counts_a_round_once_at_its_first_launch(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools)
    _, rid = e.new_round()
    lim = limit_of(e)
    assert lim.started_today() == 0
    mark_running(e, rid)
    assert lim.started_today() == 1
    retry(e, rid)
    mark_running(e, rid)  # a retry is not a new count
    assert lim.started_today() == 1


def test_a_resume_relaunch_does_not_count_or_wait(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, rid = e.new_round()
    mark_running(e, rid)
    row = e.book.get(rid)
    e.book.transition(
        rid, "escalated", "pre_run_escalated", expect_state="running", expect_rev=row.rev,
        updates={"escalation_kind": "pre_run"},
    )  # fmt: skip
    row = e.book.get(rid)
    e.book.transition(
        rid, "queued", "resumed_pre_run", expect_state="escalated", expect_rev=row.rev,
        updates={"queue_reason": "waiting_slot"},
    )  # fmt: skip
    lim = limit_of(e)
    assert lim.started_today() == 1
    assert lim.admit(e.book.get(rid)) is None  # at the limit, yet a resume passes


def test_a_retry_is_never_held_at_the_limit(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, rid = e.new_round()
    mark_running(e, rid)
    retry(e, rid)
    assert limit_of(e).admit(e.book.get(rid)) is None


def test_exempt_round_neither_counts_nor_waits(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, first = e.new_round(1)
    _, forced = e.new_round(2)
    e.db.conn.execute("UPDATE rounds SET limit_exempt = 1 WHERE id = ?", (forced,))
    lim = limit_of(e)
    assert lim.admit(e.book.get(forced)) is None
    mark_running(e, forced)
    assert lim.started_today() == 0
    assert lim.admit(e.book.get(first)) is None  # the exempt one used no slot
    mark_running(e, first)
    assert lim.started_today() == 1
    _, third = e.new_round(3)
    assert lim.admit(e.book.get(third)) == "daily_limit"
    e.db.conn.execute("UPDATE rounds SET limit_exempt = 1 WHERE id = ?", (third,))
    assert lim.admit(e.book.get(third)) is None  # at the limit, exempt still goes


def test_a_hold_records_daily_limit_and_nothing_is_started(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, a = e.new_round(1)
    _, b = e.new_round(2)
    report = e.launcher.launch_queued()
    assert report.started == 1
    assert e.row(a)["state"] == "running"
    assert e.row(b)["state"] == "queued" and reason(e, b) == "daily_limit"
    assert len(e.runs_of(e.rr, "run")) == 1
    assert e.launcher.launch(b).detail == "daily_limit"
    assert len(e.runs_of(e.rr, "run")) == 1


def test_oldest_waits_longest_goes_first_when_room_returns(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    ids = [e.new_round(n)[1] for n in (1, 2, 3)]
    e.launcher.launch_queued()
    assert [e.row(r)["state"] for r in ids] == ["running", "queued", "queued"]
    e.db.conn.execute("UPDATE events SET ts = '2000-01-01T00:00:00.000000Z'")  # yesterday's
    e.launcher.launch_queued()
    assert [e.row(r)["state"] for r in ids] == ["running", "running", "queued"]


def test_no_limit_when_off(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=None)
    ids = [e.new_round(n)[1] for n in (1, 2, 3)]
    assert e.launcher.launch_queued().started == 3
    assert limit_of(e).settle().waiting == 0
    assert all(e.row(r)["state"] == "running" for r in ids)


def test_two_launchers_count_a_round_once(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=5)
    _, rid = e.new_round()
    other = e.make_launcher()
    assert e.launcher.launch(rid).status == "started"
    assert other.launch(rid).status == "skipped"  # already running
    assert limit_of(e).started_today() == 1


# --- the day ----------------------------------------------------------------------------------


def test_day_rolls_over_at_local_midnight_not_utc(tmp_path: Path, fake_tools: Toolbox) -> None:
    zone = "America/New_York"  # UTC-4 in early October
    e = mk(tmp_path, fake_tools, per_day=1, zone=zone)
    _, a = e.new_round(1)
    _, b = e.new_round(2)
    mark_running(e, a, ts="2026-10-03T03:30:00.000000Z")  # 23:30 local on the 2nd
    just_before = datetime(2026, 10, 3, 3, 59, tzinfo=UTC)  # 23:59 local on the 2nd
    just_after = datetime(2026, 10, 3, 4, 1, tzinfo=UTC)  # 00:01 local on the 3rd
    assert limit_of(e, just_before).admit(e.book.get(b)) == "daily_limit"
    assert limit_of(e, just_after).admit(e.book.get(b)) is None
    assert limit_of(e, just_after).started_today() == 0


def test_dst_change_day_starts_at_its_own_midnight() -> None:
    # 2026-03-08 is the US spring-forward day: midnight is still UTC-5.
    epoch = datetime(2026, 3, 8, 20, 0, tzinfo=UTC).timestamp()
    assert dl.day_start(epoch, "America/New_York") == "2026-03-08T05:00:00.000000Z"


def test_unusable_zone_fails_closed(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=5)
    _, rid = e.new_round()
    lim = dl.DailyLimit(e.db, e.book, rounds_per_day=5, timezone="Nope/Zone")
    with pytest.raises(ValueError):
        dl.day_start(0, "Nope/Zone", strict=True)
    assert lim.admit(e.book.get(rid)) == "daily_limit"


def test_a_clock_that_steps_back_never_admits_more(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1, zone="UTC")
    _, a = e.new_round(1)
    _, b = e.new_round(2)
    mark_running(e, a, ts="2026-10-02T14:00:00.000000Z")
    for now in (NOW, NOW - timedelta(hours=2), NOW - timedelta(hours=14, minutes=30)):
        assert limit_of(e, now).admit(e.book.get(b)) == "daily_limit"
    # and across midnight backwards the earlier day's count includes the later stamp
    yesterday = NOW - timedelta(days=1)
    assert limit_of(e, yesterday).admit(e.book.get(b)) == "daily_limit"


# --- settle and the attention -------------------------------------------------------------------


def attentions(e: Env) -> list[Any]:
    return [x for x in e.db.pending_outbox(100) if x.hook == "post-attention"]


def test_settle_marks_waiting_rounds_and_restores_them(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, a = e.new_round(1)
    _, b = e.new_round(2)
    _, c = e.new_round(3)
    mark_running(e, a)
    lim = limit_of(e)
    done = lim.settle()
    assert (done.started, done.waiting, done.changed) == (1, 2, 2)
    assert reason(e, b) == reason(e, c) == "daily_limit"
    assert lim.settle().changed == 0  # idempotent
    raised = dl.DailyLimit(e.db, e.book, rounds_per_day=5)
    assert raised.settle().waiting == 0
    assert reason(e, b) == reason(e, c) == "waiting_slot"


def test_settle_leaves_the_higher_precedence_reasons_alone(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, a = e.new_round(1)
    _, held = e.new_round(2)
    _, failed = e.new_round(3)
    mark_running(e, a)
    e.db.conn.execute("UPDATE rounds SET queue_reason = 'held' WHERE id = ?", (held,))
    e.db.conn.execute("UPDATE rounds SET queue_reason = 'submit_failed' WHERE id = ?", (failed,))
    assert limit_of(e).settle().waiting == 0
    assert (reason(e, held), reason(e, failed)) == ("held", "submit_failed")


def test_attention_fires_once_per_local_day_with_the_backlog(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = mk(tmp_path, fake_tools, per_day=1, zone="UTC")
    item_a, a = e.new_round(1)
    item_b, _ = e.new_round(2)
    e.new_round(3)
    mark_running(e, a)
    lim = limit_of(e, NOW)
    assert lim.settle().attention is not None
    assert lim.settle().attention is None
    (event,) = attentions(e)
    assert event.payload["reason"] == "daily_limit"
    assert event.payload["details"]["waiting"] == 2
    assert event.payload["object_type"] == "item" and event.payload["object_id"] == item_b
    assert item_a != item_b
    # the same day, another hold: nothing more
    assert limit_of(e, NOW + timedelta(hours=3)).settle().attention is None
    # next local day: yesterday's count is gone, a new fill fires again
    next_day = NOW + timedelta(days=1)
    mark_running(
        e,
        e.row(
            e.db.conn.execute(
                "SELECT id FROM rounds WHERE state = 'queued' ORDER BY created_at LIMIT 1"
            ).fetchone()[0]
        )["id"],
        ts=format_utc(next_day),
    )
    assert limit_of(e, next_day).settle().attention is not None
    assert len(attentions(e)) == 2


def test_the_launcher_hold_queues_the_attention_once(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    for n in (1, 2, 3):
        e.new_round(n)
    e.launcher.launch_queued()
    e.launcher.launch_queued()
    (event,) = attentions(e)
    assert event.payload["details"]["waiting"] == 2  # both waiting rounds, not just the first


def test_a_crash_rolls_back_the_marker_with_the_event(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, a = e.new_round(1)
    e.new_round(2)
    mark_running(e, a)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("crash after the outbox row")

    monkeypatch.setattr(dl, "put_json", boom)
    with pytest.raises(RuntimeError):
        limit_of(e).settle()
    assert attentions(e) == []  # the outbox row went with the transaction
    monkeypatch.undo()
    assert limit_of(e).settle().attention is not None
    assert len(attentions(e)) == 1


# --- status shares the counter -------------------------------------------------------------


def test_views_counter_is_the_limits_counter(tmp_path: Path, fake_tools: Toolbox) -> None:
    from review_watch import views

    e = mk(tmp_path, fake_tools)
    _, a = e.new_round(1)
    mark_running(e, a)
    since = views.day_start(datetime.now(UTC).timestamp(), None)
    assert views.rounds_started_today(e.db.conn, since) == limit_of(e).started_today() == 1


# --- round 1 review: events decide, a resume is exempt, bad rows are skipped ---------------------


def fail_first_launch(e: Env, rid: str) -> None:
    """A first launch that failed before any ``running`` event (retryable failure)."""
    e.db.conn.execute(
        "UPDATE rounds SET attempt = 1, queue_reason = 'retry_wait' WHERE id = ?", (rid,)
    )


def test_a_retry_wait_round_that_never_ran_is_a_counted_first_launch(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = mk(tmp_path, fake_tools, per_day=2)
    ids = [e.new_round(n)[1] for n in range(1, 6)]
    for rid in ids:
        fail_first_launch(e, rid)
    lim = limit_of(e)
    assert lim.admit(e.book.get(ids[0])) is None
    mark_running(e, ids[0])
    mark_running(e, ids[1])
    for rid in ids[2:]:
        assert lim.admit(e.book.get(rid)) == "daily_limit"
        assert reason(e, rid) == "retry_wait"  # the hold never overwrites the retry wait
    (event,) = attentions(e)  # the held retry_wait backlog still queues the day's attention
    assert event.payload["details"]["waiting"] == 3
    assert lim.admit(e.book.get(ids[2])) == "daily_limit"
    assert len(attentions(e)) == 1  # once per local day


def test_a_resumed_pre_run_escalation_is_neither_counted_nor_held(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    from review_watch import views

    e = mk(tmp_path, fake_tools, per_day=1)
    _, a = e.new_round(1)
    _, b = e.new_round(2)
    mark_running(e, a)
    row = e.book.get(b)
    e.book.transition(
        b, "escalated", "pre_run_escalated", expect_state="queued", expect_rev=row.rev,
        updates={"escalation_kind": "pre_run"},
    )  # fmt: skip
    row = e.book.get(b)
    e.book.transition(
        b, "queued", "resumed_pre_run", expect_state="escalated", expect_rev=row.rev,
        updates={"queue_reason": "waiting_slot"},
    )  # fmt: skip
    e.db.conn.execute('UPDATE rounds SET launch_override = \'{"actor": "h"}\' WHERE id = ?', (b,))
    lim = limit_of(e)
    assert lim.admit(e.book.get(b)) is None  # at the limit, yet the resume passes
    mark_running(e, b)
    e.db.conn.execute("UPDATE rounds SET launch_override = NULL WHERE id = ?", (b,))
    assert lim.started_today() == 1  # the resumed first run is not counted
    since = views.day_start(datetime.now(UTC).timestamp(), None)
    assert views.rounds_started_today(e.db.conn, since) == 1


def test_a_malformed_event_row_is_skipped(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    item, a = e.new_round(1)
    _, b = e.new_round(2)
    e.db.conn.execute(
        "INSERT INTO events (ts, item_id, round_id, kind, level, data)"
        " VALUES (?, ?, ?, 'round_state', 'info', 'not json')",
        (format_utc(datetime.now(UTC)), item, a),
    )
    e.db.conn.execute(
        "INSERT INTO events (ts, item_id, round_id, kind, level, data)"
        " VALUES (?, ?, ?, 'round_state', 'info', '{\"from\": \"escalated\", \"to\": ')",
        (format_utc(datetime.now(UTC)), item, a),
    )
    mark_running(e, a)
    lim = limit_of(e)
    assert lim.started_today() == 1
    assert lim.admit(e.book.get(b)) == "daily_limit"


def test_a_held_round_at_the_limit_is_not_switched_or_announced(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = mk(tmp_path, fake_tools, per_day=1)
    _, a = e.new_round(1)
    _, held = e.new_round(2)
    mark_running(e, a)
    e.db.conn.execute("UPDATE rounds SET queue_reason = 'held' WHERE id = ?", (held,))
    assert limit_of(e).admit(e.book.get(held)) == "daily_limit"
    assert reason(e, held) == "held"
    assert attentions(e) == []
