"""What poll remembers between cycles: pauses, the seen repos and host counters."""

from __future__ import annotations

import json

from review_watch import pollstate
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
