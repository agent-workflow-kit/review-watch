"""What poll remembers between cycles: pauses, the seen repos and host counters."""

from __future__ import annotations

import json

import pytest

from review_watch import discover, pollstate
from review_watch.store import Store


def test_damaged_or_expired_pauses_are_dropped() -> None:
    with Store.open() as store:
        doc = {
            "github.com": 2000.0,  # future
            "gitlab.com": 10.0,  # past
            "bad host!": 2000.0,
            "x.example": "soon",
            "y.example": True,
            "z.example": float("inf"),
        }
        store.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('host_pause', ?, ?)",
            (json.dumps(doc), store.now()),
        )
        assert pollstate.load_pauses(store.conn, 1000.0) == {"github.com": 2000.0}
        store.conn.execute("UPDATE meta SET value = '[1]' WHERE key = 'host_pause'")
        assert pollstate.load_pauses(store.conn, 1000.0) == {}
        store.conn.execute("UPDATE meta SET value = 'garbage' WHERE key = 'host_pause'")
        assert pollstate.load_pauses(store.conn, 1000.0) == {}


def test_host_counters_count_up_and_reset() -> None:
    with Store.open() as store:
        c = store.conn
        for failed in (True, True, True):
            pollstate.record_host(c, "h.example", failed=failed, error="x", ts=store.now())
        assert pollstate.consecutive_failures(c) == {"h.example": 3}
        pollstate.record_host(c, "h.example", failed=False, error=None, ts=store.now())
        assert pollstate.consecutive_failures(c) == {"h.example": 0}


def test_seen_entries_expire_after_30_days_and_junk_is_dropped() -> None:
    day = 86400.0
    old = {
        "repos": {"h.example/a/b": 100.0, "h.example/a/c": 100.0 - 40 * day, "nope": 100.0},
        "complete_hosts": {"h.example": 100.0 - 40 * day, "BAD": 1.0},
    }
    merged = pollstate.merge_seen(old, {"h.example/a/d": 100.0}, {"h.example": 100.0}, 100.0)
    assert sorted(merged["repos"]) == ["h.example/a/b", "h.example/a/d"]
    assert merged["complete_hosts"] == {"h.example": 100.0}
    assert pollstate.merge_seen("junk", {}, {}, 1.0) == {"repos": {}, "complete_hosts": {}}


def test_unmatched_keys_follow_the_discovery_rules() -> None:
    now = 1000.0
    seen = {"repos": {"a.example/x/y": now}, "complete_hosts": {"a.example": now}}
    keys = ["a.example/x/y", "a.example/x/typo", "b.example/p/q", "c.example/p/q"]
    got = pollstate.unmatched_repo_keys(keys, ["a.example", "b.example"], seen, now)
    # b.example was never listed completely; c.example is not configured
    assert got == ["a.example/x/typo", "c.example/p/q"]
    assert pollstate.unmatched_repo_keys(keys[:2], ["a.example"], None, now) == []


def test_a_pause_further_away_than_a_retry_after_can_be_is_damaged() -> None:
    now = 1000.0
    cap = discover.MAX_RETRY_AFTER
    with Store.open() as store:
        doc = {
            "kept.example": now + cap,  # the longest pause a host can earn
            "far.example": now + cap + 1,  # a clock that stepped back, or a damaged value
            "huge.example": now + 1e11,
        }
        store.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('host_pause', ?, ?)",
            (json.dumps(doc), store.now()),
        )
        assert pollstate.load_pauses(store.conn, now) == {"kept.example": now + cap}


def test_a_future_seen_stamp_does_not_defeat_the_window() -> None:
    now = 100.0
    slack = pollstate.SEEN_FUTURE_SLACK_SECONDS
    old = {
        "repos": {"h.example/a/b": now + slack, "h.example/a/c": now + slack + 1.0},
        "complete_hosts": {"h.example": now + 1e9},
    }
    merged = pollstate.merge_seen(old, {}, {}, now)
    assert merged["repos"] == {"h.example/a/b": now + slack}  # within the clock-skew slack
    assert merged["complete_hosts"] == {}


def test_a_future_seen_stamp_does_not_hide_an_unmatched_key() -> None:
    now = 1000.0
    far = now + 1e9
    keys = ["a.example/x/typo"]
    seen = {"repos": {"a.example/x/typo": far}, "complete_hosts": {"a.example": now}}
    assert pollstate.unmatched_repo_keys(keys, ["a.example"], seen, now) == keys
    # a complete-listing stamp from the future proves nothing either: nothing is reported
    seen = {"repos": {}, "complete_hosts": {"a.example": far}}
    assert pollstate.unmatched_repo_keys(keys, ["a.example"], seen, now) == []


def test_a_stored_document_never_goes_back_in_time() -> None:
    with Store.open() as store:
        pollstate.put_json(store.conn, "x", {"v": 1}, "2026-10-02T09:00:05.000000Z")
        pollstate.put_json(store.conn, "x", {"v": 2}, "2026-10-02T09:00:01.000000Z")
        value, at = store.conn.execute(
            "SELECT value, updated_at FROM meta WHERE key='x'"
        ).fetchone()
        assert json.loads(value) == {"v": 2}  # the value is the latest write
        assert at == "2026-10-02T09:00:05.000000Z"  # the stamp is the latest time


# --- the early-poll request and the full-cycle stamp (#41) -------------------------------

TS = "2026-01-02T03:04:05.000000Z"
HOSTS = ["a.example", "b.example"]


def _raw(store: Store, key: str) -> str | None:
    found = store.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if found is None else str(found[0])


def _put_raw(store: Store, key: str, value: str) -> None:
    store.conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value, TS),
    )


def test_first_nudge_makes_the_row_and_the_stored_text_is_compact_and_sorted() -> None:
    with Store.open() as store:
        row = pollstate.record_nudge(store, 1000, TS)
        assert row == pollstate.NudgeRow(since=1000, last=1000, count=1, seq=1)
        assert _raw(store, "poll_nudge") == '{"count":1,"last":1000,"seq":1,"since":1000}'


def test_nudges_coalesce_keep_since_and_move_last_count_and_seq() -> None:
    with Store.open() as store:
        pollstate.record_nudge(store, 1000, TS)
        pollstate.record_nudge(store, 1005, TS)
        row = pollstate.record_nudge(store, 1009, TS)
        assert row == pollstate.NudgeRow(since=1000, last=1009, count=3, seq=3)
        loaded = pollstate.load_nudge(store.conn)
        assert loaded is not None and loaded.row == row


def test_count_saturates_but_seq_keeps_growing_so_a_capped_row_still_changes() -> None:
    with Store.open() as store:
        _put_raw(store, "poll_nudge", '{"count":1000000,"last":5,"seq":77,"since":1}')
        before = _raw(store, "poll_nudge")
        row = pollstate.record_nudge(store, 6, TS)
        assert row.count == pollstate.NUDGE_COUNT_CAP and row.seq == 78
        assert _raw(store, "poll_nudge") != before


@pytest.mark.parametrize(
    "damaged",
    [
        "garbage",
        "[1,2]",
        "null",
        '{"since":1,"last":2,"count":3}',  # a key missing
        '{"since":1,"last":2,"count":3,"seq":4,"x":5}',  # an extra key
        '{"since":"1","last":2,"count":3,"seq":4}',
        '{"since":1,"last":2,"count":true,"seq":4}',
        '{"since":1,"last":2,"count":1.5,"seq":4}',
        '{"since":1,"last":2,"count":0,"seq":4}',
        '{"since":1,"last":2,"count":1000001,"seq":4}',
        '{"since":1,"last":2,"count":3,"seq":0}',
        '{"since":-1,"last":2,"count":3,"seq":4}',
        '{"since":1,"last":253402300800,"count":3,"seq":4}',
        '{"since":1,"last":2,"count":3,"seq":4,"extra":',
    ],
)
def test_a_damaged_row_reads_as_absent_and_the_next_nudge_replaces_it(damaged: str) -> None:
    with Store.open() as store:
        _put_raw(store, "poll_nudge", damaged)
        assert pollstate.load_nudge(store.conn) is None
        row = pollstate.record_nudge(store, 500, TS)
        assert row == pollstate.NudgeRow(since=500, last=500, count=1, seq=1)


def test_consume_deletes_only_the_exact_text_that_was_read() -> None:
    with Store.open() as store:
        pollstate.record_nudge(store, 1000, TS)
        read = pollstate.load_nudge(store.conn)
        assert read is not None
        pollstate.record_nudge(store, 1001, TS)  # a nudge made after the read
        assert pollstate.consume_nudge(store.conn, read.text) is False
        assert pollstate.load_nudge(store.conn) is not None
        again = pollstate.load_nudge(store.conn)
        assert again is not None
        assert pollstate.consume_nudge(store.conn, again.text) is True
        assert pollstate.load_nudge(store.conn) is None
        assert pollstate.consume_nudge(store.conn, again.text) is False


def test_a_capped_row_that_changed_after_the_read_is_not_consumed() -> None:
    # the count is capped, so seq and last are what tell the two texts apart
    with Store.open() as store:
        _put_raw(store, "poll_nudge", '{"count":1000000,"last":5,"seq":9,"since":1}')
        read = pollstate.load_nudge(store.conn)
        assert read is not None
        pollstate.record_nudge(store, 6, TS)
        assert pollstate.consume_nudge(store.conn, read.text) is False


def _due(**kw: object) -> str | None:
    args: dict[str, object] = {
        "now": 10_000.0,
        "gap": 120.0,
        "requested": True,
        "stamp": pollstate.Stamp(present=False, value=None),
        "pauses": {},
        "hosts": HOSTS,
    }
    args.update(kw)
    return pollstate.nudge_due(**args)  # type: ignore[arg-type]


def test_due_with_a_request_and_no_stamp() -> None:
    assert _due() is None


def test_not_requested_is_first() -> None:
    assert _due(requested=False) == "not_requested"
    assert _due(requested=False, stamp=pollstate.Stamp(True, 9999.0)) == "not_requested"


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        (pollstate.Stamp(True, 9900.0), "gap"),  # 100 s ago, gap 120 s
        (pollstate.Stamp(True, 9881.0), "gap"),
        (pollstate.Stamp(True, 9880.0), None),  # exactly the gap
        (pollstate.Stamp(True, 1.0), None),
        (pollstate.Stamp(True, 10_000.5), "gap"),  # in the future
        (pollstate.Stamp(True, None), "gap"),  # present and unreadable
    ],
)
def test_the_gap_check(stamp: pollstate.Stamp, expected: str | None) -> None:
    assert _due(stamp=stamp) == expected


def test_gap_is_checked_before_hosts_paused() -> None:
    paused = {"a.example": 10_500.0, "b.example": 10_500.0}
    assert _due(stamp=pollstate.Stamp(True, 9950.0), pauses=paused) == "gap"


def test_every_host_paused_is_not_due_but_one_of_two_is_due() -> None:
    both = {"a.example": 10_500.0, "b.example": 10_900.0}
    assert _due(pauses=both) == "hosts_paused"
    assert _due(pauses={"a.example": 10_500.0}) is None
    assert _due(pauses={"a.example": 10_000.0, "b.example": 10_500.0}) is None  # ended


def test_a_pause_of_an_unconfigured_host_does_not_count() -> None:
    assert _due(pauses={"x.example": 10_500.0, "a.example": 10_500.0}) is None


def test_load_stamp_reads_absent_present_and_unreadable() -> None:
    with Store.open() as store:
        assert pollstate.load_stamp(store.conn) == pollstate.Stamp(False, None)
        _put_raw(store, "poll_full_started", "1234.5")
        assert pollstate.load_stamp(store.conn) == pollstate.Stamp(True, 1234.5)
        for bad in ("garbage", '"x"', "true", "[1]", "null", "-3", "1e999"):
            _put_raw(store, "poll_full_started", bad)
            assert pollstate.load_stamp(store.conn) == pollstate.Stamp(True, None), bad


def _guard_ok() -> None:
    return None


def test_stamp_for_a_plain_poll_always_writes_and_returns_the_row_text_read() -> None:
    with Store.open() as store:
        pollstate.record_nudge(store, 100, TS)
        text = _raw(store, "poll_nudge")
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5000.0, ts=TS, recheck=None)
        assert got == pollstate.Stamped(not_due=None, nudge_text=text)
        assert pollstate.load_stamp(store.conn) == pollstate.Stamp(True, 5000.0)


def test_stamp_with_no_row_or_a_damaged_row_has_nothing_to_consume() -> None:
    with Store.open() as store:
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5000.0, ts=TS, recheck=None)
        assert got.nudge_text is None
        _put_raw(store, "poll_nudge", "garbage")
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5001.0, ts=TS, recheck=None)
        assert got.nudge_text is None
        assert _raw(store, "poll_nudge") == "garbage"  # a damaged row is not deleted


def test_recheck_writes_nothing_when_no_longer_due() -> None:
    check = pollstate.Recheck(gap=120.0, hosts=HOSTS)
    with Store.open() as store:
        pollstate.record_nudge(store, 100, TS)
        _put_raw(store, "poll_full_started", "4950")  # another cycle started 50 s ago
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5000.0, ts=TS, recheck=check)
        assert got == pollstate.Stamped(not_due="gap", nudge_text=None)
        assert _raw(store, "poll_full_started") == "4950"  # unchanged
        # the request vanished (another cycle consumed it)
        store.conn.execute("DELETE FROM meta WHERE key = 'poll_nudge'")
        _put_raw(store, "poll_full_started", "10")
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5000.0, ts=TS, recheck=check)
        assert got.not_due == "not_requested" and _raw(store, "poll_full_started") == "10"


def test_recheck_sees_hosts_paused() -> None:
    check = pollstate.Recheck(gap=120.0, hosts=["a.example"])
    with Store.open() as store:
        pollstate.record_nudge(store, 100, TS)
        pollstate.put_json(store.conn, "host_pause", {"a.example": 5100.0}, TS)
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5000.0, ts=TS, recheck=check)
        assert got.not_due == "hosts_paused"


def test_recheck_passes_and_stamps_when_still_due() -> None:
    check = pollstate.Recheck(gap=120.0, hosts=HOSTS)
    with Store.open() as store:
        pollstate.record_nudge(store, 100, TS)
        got = pollstate.stamp_full_start(store, guard=_guard_ok, epoch=5000.0, ts=TS, recheck=check)
        assert got.not_due is None and got.nudge_text == _raw(store, "poll_nudge")
        assert pollstate.load_stamp(store.conn) == pollstate.Stamp(True, 5000.0)


def test_a_failing_guard_writes_no_stamp() -> None:
    class Lost(Exception):
        pass

    def lost() -> None:
        raise Lost

    with Store.open() as store:
        pollstate.record_nudge(store, 100, TS)
        with pytest.raises(Lost):
            pollstate.stamp_full_start(store, guard=lost, epoch=5000.0, ts=TS, recheck=None)
        assert _raw(store, "poll_full_started") is None
