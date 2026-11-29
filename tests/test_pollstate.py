"""What poll remembers between cycles: pauses, the seen repos and host counters."""

from __future__ import annotations

import json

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
