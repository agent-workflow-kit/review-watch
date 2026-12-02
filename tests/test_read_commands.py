"""``list``, ``show`` and ``status`` against stored rows (the round writer is #21's)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import types
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from review_watch import pollstate, readcmds, views
from review_watch.store import Store
from tests.pollharness import Cli, add_item, add_round, write_config
from tests.schema_helpers import assert_valid


@pytest.fixture
def config(tmp_path: Path) -> Path:
    return write_config(tmp_path / "config.yaml", ["github.com"])


@pytest.fixture
def rw(capsys: pytest.CaptureFixture[str], config: Path) -> Cli:
    return Cli(capsys, config)


def stamp(n: int) -> str:
    return f"2026-10-02T09:{n:02d}:00.000000Z"


@pytest.fixture
def seeded() -> dict[str, str]:
    """One item per interesting state, newest change last."""
    ids: dict[str, str] = {}
    with Store.open() as store:
        c = store.conn
        spec = [
            ("drafted", 1, "open", "drafted"),
            ("escalated", 2, "open", "escalated"),
            ("posting", 3, "open", "posting"),
            ("stale", 4, "open", "stale"),
            ("failed", 5, "open", "failed"),
            ("running", 6, "open", "running"),
            ("queued", 7, "open", "queued"),
            ("open", 8, "open", None),
            ("posted", 9, "posted", "posted"),
            ("rejected", 10, "rejected", "rejected"),
            ("closed", 11, "closed", "closed"),
        ]
        for name, n, state, rstate in spec:
            ids[name] = add_item(c, n, state=state, updated_at=stamp(n))
            if rstate:
                extra: dict[str, Any] = {}
                if rstate == "queued":
                    extra["queue_reason"] = "waiting_slot"
                add_round(c, ids[name], 1, state=rstate, updated_at=stamp(n), **extra)
        ids["skipped"] = add_item(c, 12, state="skipped", skip_reason="draft")
    return ids


def listed(rw: Cli, *argv: str) -> list[dict[str, Any]]:
    code, doc = rw.json("list", *argv)
    assert code == 0, doc
    assert_valid(doc, "cli/list")
    return doc["items"]  # type: ignore[no-any-return]


# --- a missing or foreign store, never a write -----------------------------------------------


@pytest.mark.parametrize("argv", [["list"], ["status"], ["show", "rw-aaaaaaaa"]])
def test_a_missing_store_is_exit_10_and_nothing_is_created(
    rw: Cli, argv: list[str], isolated_home: Path
) -> None:
    code, out, _ = rw(*argv, "--json")
    assert code == 10
    doc = json.loads(out)
    assert_valid(doc, "cli/error")
    assert doc["error"]["reason"] == "store_missing"
    assert not (isolated_home / ".local/state/review-watch").exists()


@pytest.mark.parametrize("argv", [["list", "--all"], ["status"], ["show", "rw-aaaaaaab"]])
def test_read_commands_never_write(
    rw: Cli, seeded: dict[str, str], argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Store) -> None:
        raise AssertionError("a read command opened a write transaction")

    monkeypatch.setattr(Store, "transaction", refuse)
    code, _, _ = rw(*argv, "--json")
    assert code == 0


# --- one consistent view ---------------------------------------------------------------------


def test_a_read_snapshot_hides_a_concurrent_commit_until_it_ends() -> None:
    with Store.open() as store:
        add_item(store.conn, 1)
    with Store.open(readonly=True) as reader:
        with reader.read_snapshot():
            assert reader.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
            with Store.open() as writer:
                add_item(writer.conn, 2)
            assert reader.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        assert not reader.conn.in_transaction
        assert reader.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 2


def test_list_reads_one_snapshot_while_a_writer_commits(
    rw: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open() as store:
        iid = add_item(store.conn, 1)
        add_round(store.conn, iid, 1, state="drafted")
    real = views.item_by_id

    def racing(conn: Any, item_id: str) -> Any:
        with Store.open() as writer:  # commits between the item query and the round query
            writer.conn.execute("UPDATE rounds SET state = 'posted' WHERE item_id = ?", (item_id,))
        return real(conn, item_id)

    monkeypatch.setattr(views, "item_by_id", racing)
    items = listed(rw, "--state", "drafted")
    assert [i["latest_round"]["state"] for i in items] == ["drafted"]


@pytest.mark.parametrize("argv", [["list"], ["status"], ["show", "rw-aaaaaaab"]])
def test_every_read_command_reads_inside_one_snapshot(
    rw: Cli, seeded: dict[str, str], argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entered: list[bool] = []
    real = Store.read_snapshot

    def spy(self: Store) -> Any:
        entered.append(True)
        return real(self)

    monkeypatch.setattr(Store, "read_snapshot", spy)
    assert rw(*argv, "--json")[0] == 0
    assert entered == [True]


# --- list ------------------------------------------------------------------------------------


def test_list_order_is_the_documented_one(rw: Cli, seeded: dict[str, str]) -> None:
    order = [i["id"] for i in listed(rw)]
    expected = [
        "drafted", "escalated", "posting", "stale", "failed", "running", "queued", "open",
        "posted", "rejected", "closed",
    ]  # fmt: skip
    assert order == [seeded[k] for k in expected]


def test_skipped_items_need_all_or_the_state(rw: Cli, seeded: dict[str, str]) -> None:
    assert seeded["skipped"] not in [i["id"] for i in listed(rw)]
    assert listed(rw, "--all")[-1]["id"] == seeded["skipped"]
    assert [i["id"] for i in listed(rw, "--state", "skipped")] == [seeded["skipped"]]


def test_state_matches_the_item_or_the_latest_round(rw: Cli, seeded: dict[str, str]) -> None:
    both = listed(rw, "--state", "drafted", "--state", "posted")
    assert [i["id"] for i in both] == [seeded["drafted"], seeded["posted"]]
    # `open` is an item state: the eight items that are open
    assert len(listed(rw, "--state", "open")) == 8
    with_round_state = listed(rw, "--state", "failed")
    assert [i["id"] for i in with_round_state] == [seeded["failed"]]


def test_an_unknown_state_is_exit_2(rw: Cli, seeded: dict[str, str]) -> None:
    code, out, _ = rw("list", "--state", "nonsense", "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "usage"


def test_limit_truncates_and_says_so(rw: Cli, seeded: dict[str, str]) -> None:
    code, doc = rw.json("list", "--limit", "3")
    assert code == 0 and doc["truncated"] is True and len(doc["items"]) == 3
    code, doc = rw.json("list", "--limit", "11")
    assert doc["truncated"] is False


def test_same_change_time_is_ordered_by_item_id(rw: Cli) -> None:
    with Store.open() as store:
        for n in (3, 1, 2):
            iid = add_item(store.conn, n)
            add_round(store.conn, iid, 1)
    ids = [i["id"] for i in listed(rw)]
    assert ids == sorted(ids)


def test_repo_and_pr_filters_match_exactly(rw: Cli, seeded: dict[str, str]) -> None:
    assert len(listed(rw, "--repo", "github.com/acme/widgets")) == 11
    assert listed(rw, "--repo", "github.com/acme/other") == []
    only = listed(rw, "--pr", "github.com/acme/widgets#1")
    assert [i["id"] for i in only] == [seeded["drafted"]]
    code, out, _ = rw("list", "--pr", "nonsense", "--json")
    assert code == 2


def test_list_items_carry_their_latest_round(rw: Cli, seeded: dict[str, str]) -> None:
    with Store.open() as store:
        add_round(store.conn, seeded["failed"], 2, state="drafted", updated_at=stamp(40))
    items = {i["id"]: i for i in listed(rw)}
    item = items[seeded["failed"]]
    assert item["rounds"] == 2 and item["latest_round"]["n"] == 2
    assert items[seeded["open"]]["latest_round"] is None


def test_list_human_output_is_sanitized(rw: Cli, seeded: dict[str, str]) -> None:
    code, out, _ = rw("list", "--all")
    assert code == 0 and out.count("\n") == 12
    assert "skipped:draft" in out and "no round" in out


def test_list_empty_store_prints_nothing_found(rw: Cli) -> None:
    with Store.open():
        pass
    assert listed(rw) == []


# --- show ------------------------------------------------------------------------------------


def shown(rw: Cli, *argv: str) -> dict[str, Any]:
    code, doc = rw.json("show", *argv)
    assert code == 0, doc
    assert_valid(doc, "cli/show")
    return doc  # type: ignore[no-any-return]


def test_show_an_item_prints_its_latest_round(rw: Cli, seeded: dict[str, str]) -> None:
    doc = shown(rw, seeded["drafted"])
    assert doc["item"]["id"] == seeded["drafted"]
    assert doc["round"]["id"] == f"{seeded['drafted']}#1"
    assert doc["finalize"] == "skipped"
    assert doc["next_actions"] == ["accept", "edit", "reject"]


def test_show_accepts_prefixes_and_round_ids(rw: Cli, seeded: dict[str, str]) -> None:
    iid = seeded["drafted"]
    assert shown(rw, iid[3:])["item"]["id"] == iid
    assert shown(rw, f"{iid}#1")["round"]["n"] == 1


def test_show_an_item_without_a_round(rw: Cli, seeded: dict[str, str]) -> None:
    doc = shown(rw, seeded["open"])
    assert doc["round"] is None and doc["finalize"] is None and doc["revisions"] == []
    assert doc["next_actions"] == ["reject", "rerun"]


@pytest.mark.parametrize(
    ("name", "actions"),
    [
        ("drafted", ["accept", "edit", "reject"]),
        ("stale", ["accept_reanchor", "edit", "reject"]),
        ("posting", ["accept", "reject"]),
        ("escalated", ["resume", "reject"]),
        ("queued", ["reject"]),
        ("running", ["reject"]),
        ("failed", ["reject", "rerun"]),
        ("posted", ["reject", "rerun"]),
        ("rejected", ["rerun"]),
        ("closed", []),
    ],
)
def test_next_actions_follow_the_human_action_table(
    rw: Cli, seeded: dict[str, str], name: str, actions: list[str]
) -> None:
    assert shown(rw, seeded[name])["next_actions"] == actions


def test_a_retargeted_round_cannot_be_reanchored(rw: Cli, seeded: dict[str, str]) -> None:
    with Store.open() as store:
        store.conn.execute(
            "UPDATE rounds SET stale_reason = 'retargeted' WHERE item_id = ?", (seeded["stale"],)
        )
    assert shown(rw, seeded["stale"])["next_actions"] == ["edit", "reject"]


def test_a_permanent_skip_has_no_actions(rw: Cli) -> None:
    with Store.open() as store:
        iid = add_item(store.conn, 1, state="skipped", skip_reason="own_pr")
    assert shown(rw, iid)["next_actions"] == []


def test_at_the_round_cap_rerun_needs_force(rw: Cli) -> None:
    with Store.open() as store:
        iid = add_item(store.conn, 1)
        for n in (1, 2, 3):
            add_round(store.conn, iid, n, state="failed", session_launched=1)
    assert shown(rw, iid)["next_actions"] == ["reject", "rerun_force"]


def test_show_round_selects_an_earlier_round(rw: Cli) -> None:
    with Store.open() as store:
        iid = add_item(store.conn, 1)
        add_round(store.conn, iid, 1, state="failed")
        add_round(store.conn, iid, 2, state="drafted")
    code, doc = rw.json("show", iid, "--round", "1")
    assert code == 0 and doc["round"]["n"] == 1 and doc["next_actions"] == []
    code, out, _ = rw("show", iid, "--round", "5", "--json")
    assert code == 10


def test_a_round_id_with_round_is_exit_2(rw: Cli, seeded: dict[str, str]) -> None:
    code, out, _ = rw("show", f"{seeded['drafted']}#1", "--round", "1", "--json")
    assert code == 2


def test_show_id_errors(rw: Cli, seeded: dict[str, str]) -> None:
    assert rw("show", "rw-zzzzzzzz", "--json")[0] == 10
    assert rw("show", "no", "--json")[0] == 2
    assert rw("show", "rw-zzzz#1", "--json")[0] == 10
    code, out, _ = rw("show", "aaaa", "--json")  # many items share the prefix
    assert code == 21
    assert_valid(json.loads(out), "cli/error")


def test_show_has_revisions_and_hooks(rw: Cli, seeded: dict[str, str]) -> None:
    rid = f"{seeded['drafted']}#1"
    with Store.open() as store:
        store.add_revision(rid, "draft", b'{"draft_id":"x"}')
        store.add_revision(rid, "edit", b'{"draft_id":"y"}', author="human:me")
        store.append_event(
            seeded["drafted"],
            "hook_result",
            {"hook": "post-draft", "exit_code": 0, "duration_ms": 5, "timed_out": False,
             "decision_ids": []},
            round_id=rid,
        )  # fmt: skip
    doc = shown(rw, seeded["drafted"])
    assert [r["n"] for r in doc["revisions"]] == [1, 2]
    assert doc["revisions"][1]["author"] == "human:me"
    assert [h["hook"] for h in doc["hooks"]] == ["post-draft"]


def test_show_draft_prints_the_latest_revision_without_an_envelope(
    rw: Cli, seeded: dict[str, str]
) -> None:
    rid = f"{seeded['drafted']}#1"
    draft = {
        "draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "pr": "github.com/acme/widgets#1",
        "anchor": {},
        "note": "café ‮",
    }
    with Store.open() as store:
        store.add_revision(rid, "draft", json.dumps(draft).encode())
        store.add_revision(rid, "edit", json.dumps({**draft, "note": "second"}).encode(),
                           author="human:me")  # fmt: skip
        store.conn.execute("UPDATE rounds SET revision = 2 WHERE id = ?", (rid,))
    code, doc = rw.json("show", seeded["drafted"], "--draft")
    assert code == 0 and doc["note"] == "second"
    assert_valid(doc, "cli/show-draft")
    store_doc = {**draft}
    with Store.open() as store:
        store.add_revision(rid, "edit", json.dumps(store_doc).encode(), author="human:me")
        store.conn.execute("UPDATE rounds SET revision = 3 WHERE id = ?", (rid,))
    _, out, _ = rw("show", seeded["drafted"], "--draft", "--json")
    assert out.isascii() and "\\u202e" in out
    _, human, _ = rw("show", seeded["drafted"], "--draft")
    assert human.isascii()


def test_show_draft_of_a_round_without_a_draft_is_exit_10(rw: Cli, seeded: dict[str, str]) -> None:
    assert rw("show", seeded["queued"], "--draft", "--json")[0] == 10
    assert rw("show", seeded["open"], "--draft", "--json")[0] == 10


def test_show_prints_untrusted_text_through_the_sanitizer(rw: Cli, seeded: dict[str, str]) -> None:
    with Store.open() as store:
        store.conn.execute(
            "UPDATE rounds SET base_ref = ?, reject_reason = ? WHERE item_id = ?",
            ("main\x1b[2J‮", "bad\x07", seeded["drafted"]),
        )
    code, out, err = rw("show", seeded["drafted"])
    assert code == 0
    assert "\x1b" not in out and "‮" not in out and "\x07" not in out
    assert "<U+001B>" in out and "<U+202E>" in out
    code, doc = rw.json("show", seeded["drafted"])  # JSON carries it verbatim
    assert doc["round"]["base_ref"] == "main\x1b[2J‮"


def test_a_damaged_json_column_is_store_corrupt(rw: Cli, seeded: dict[str, str]) -> None:
    with Store.open() as store:
        store.conn.execute("UPDATE rounds SET run_ids = 'not json' WHERE item_id = ?",
                           (seeded["drafted"],))  # fmt: skip
    code, out, _ = rw("show", seeded["drafted"], "--json")
    assert code == 12 and json.loads(out)["error"]["reason"] == "store_corrupt"


# --- status ----------------------------------------------------------------------------------


def status(rw: Cli) -> dict[str, Any]:
    code, doc = rw.json("status")
    assert code == 0, doc
    assert_valid(doc, "cli/status")
    return doc  # type: ignore[no-any-return]


def test_status_counts_per_state_reason_and_waiting(rw: Cli, seeded: dict[str, str]) -> None:
    doc = status(rw)
    assert doc["items"]["open"] == 8 and doc["items"]["skipped"] == 1
    assert doc["rounds"]["drafted"] == 1 and doc["rounds"]["queued"] == 1
    assert doc["skipped"]["draft"] == 1 and doc["skipped"]["own_pr"] == 0
    assert doc["waiting"] == {
        "waiting_slot": 1, "daily_limit": 0, "held": 0, "submit_failed": 0, "retry_wait": 0,
    }  # fmt: skip
    assert doc["gatectl"] == "not_configured"
    assert doc["last_poll"] is None and doc["out_of_scope"] == 0
    assert doc["unmatched_repo_keys"] == []


def test_status_counts_every_known_skip_reason(rw: Cli) -> None:
    with Store.open() as store:
        add_item(store.conn, 1, state="skipped", skip_reason="hook_veto")
        add_item(store.conn, 2, state="skipped", skip_reason="hook_veto")
        add_item(store.conn, 3, state="skipped", skip_reason="author_rule")
    got = status(rw)["skipped"]
    assert (got["hook_veto"], got["author_rule"]) == (2, 1)


def test_an_unknown_skip_reason_is_not_counted_and_status_stays_schema_valid(rw: Cli) -> None:
    with Store.open() as store:
        iid = add_item(store.conn, 1, state="skipped", skip_reason="from_the_future")
        add_item(store.conn, 2, state="skipped", skip_reason="draft")
    doc = status(rw)  # validates against schemas/cli/status.json
    assert "from_the_future" not in doc["skipped"]
    assert doc["skipped"]["draft"] == 1
    assert sum(doc["skipped"].values()) == 1
    # list and show print the stored value unchanged (outside the schema's enum, so unvalidated)
    _, doc = rw.json("list", "--state", "skipped")
    assert [i["skip_reason"] for i in doc["items"]] == ["from_the_future", "draft"]
    _, doc = rw.json("show", iid)
    assert doc["item"]["skip_reason"] == "from_the_future"


def test_today_counts_the_first_start_of_each_round(
    rw: Cli, seeded: dict[str, str], tmp_path: Path
) -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime())
    with Store.open() as store:
        for key in ("running", "drafted", "failed"):
            rid = f"{seeded[key]}#1"
            for _ in range(2):  # a retry starts the same round again: counted once
                store.conn.execute(
                    "INSERT INTO events (ts, item_id, round_id, kind, level, data)"
                    " VALUES (?, ?, ?, 'round_state', 'info', ?)",
                    (now, seeded[key], rid, json.dumps({"from": "queued", "to": "running"})),
                )
        store.conn.execute("UPDATE rounds SET limit_exempt = 1 WHERE item_id = ?",
                           (seeded["failed"],))  # fmt: skip
        old = "2020-01-01T00:00:00.000000Z"
        store.conn.execute(
            "INSERT INTO events (ts, item_id, round_id, kind, level, data)"
            " VALUES (?, ?, ?, 'round_state', 'info', ?)",
            (old, seeded["queued"], f"{seeded['queued']}#1", json.dumps({"to": "running"})),
        )
    doc = status(rw)
    assert doc["today"] == {"rounds_started": 2, "limit": 50}


def test_status_reads_the_limit_from_the_config(
    rw: Cli, seeded: dict[str, str], config: Path
) -> None:
    config.write_text(
        "hosts:\n  - github.com\nlimits:\n  rounds_per_day: null\n  timezone: Pacific/Auckland\n",
        encoding="utf-8",
    )
    assert status(rw)["today"]["limit"] is None


def seed_poll(store: Store, **over: Any) -> None:
    doc = {
        "started_at": "2026-10-02T09:00:00.000000Z",
        "finished_at": "2026-10-02T09:00:05.000000Z",
        "hosts": [
            {"host": "github.com", "complete": False, "error": None, "snapshots_deferred": 4},
            {"host": "gitlab.com", "complete": None, "error": "rate_limited",
             "snapshots_deferred": 0},
        ],
        "out_of_scope": 7,
        "undecided": {"identity_unknown": 2},
    }  # fmt: skip
    doc.update(over)
    pollstate.put_json(store.conn, pollstate.META_LAST_POLL, doc, store.now())
    store.conn.execute(
        "INSERT INTO hosts (host, consecutive_failures, updated_at) VALUES ('gitlab.com', 3, ?)",
        (store.now(),),
    )


def test_status_reports_the_last_poll(rw: Cli) -> None:
    with Store.open() as store:
        seed_poll(store)
    doc = status(rw)
    assert doc["out_of_scope"] == 7
    assert doc["last_poll"]["hosts"] == [
        {"host": "github.com", "complete": False, "error": None, "consecutive_failures": 0,
         "snapshots_deferred": 4},
        {"host": "gitlab.com", "complete": None, "error": "rate_limited",
         "consecutive_failures": 3, "snapshots_deferred": 0},
    ]  # fmt: skip
    _, human, _ = rw("status")
    assert "undecided (identity_unknown): 2" in human and "incomplete" in human


def test_status_nudge_is_not_pending_without_a_row(rw: Cli) -> None:
    with Store.open():
        pass
    doc = status(rw)
    assert doc["nudge"] == {"pending": False, "pending_since": None, "requests": None}
    _, human, _ = rw("status")
    assert "early poll: none pending" in human


def test_status_nudge_reports_the_pending_request(rw: Cli) -> None:
    with Store.open() as store:
        for at in (1_790_000_000, 1_790_000_060, 1_790_000_090):
            pollstate.record_nudge(store, at, store.now())
    doc = status(rw)
    assert doc["nudge"] == {
        "pending": True,
        "pending_since": "2026-09-21T14:13:20.000000Z",
        "requests": 3,
    }
    _, human, _ = rw("status")
    assert "early poll: 3 request(s) pending since 2026-09-21T14:13:20.000000Z" in human


def test_status_nudge_with_a_damaged_row_is_not_pending(rw: Cli) -> None:
    with Store.open() as store:
        store.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('poll_nudge', 'junk', ?)",
            (store.now(),),
        )
    assert status(rw)["nudge"] == {"pending": False, "pending_since": None, "requests": None}


def test_a_damaged_last_poll_document_is_dropped(rw: Cli) -> None:
    with Store.open() as store:
        pollstate.put_json(store.conn, pollstate.META_LAST_POLL, {"started_at": 5}, store.now())
    assert status(rw)["last_poll"] is None
    with Store.open() as store:
        store.conn.execute("UPDATE meta SET value = 'not json' WHERE key = 'last_poll'")
    assert status(rw)["last_poll"] is None


def test_damaged_undecided_counts_are_dropped(rw: Cli) -> None:
    bad = {"negative_one": -3, "a_bool": True, "a_float": 1.5, "a_string": "4", "fine_one": 2}
    with Store.open() as store:
        seed_poll(store, undecided=bad)
    _, human, _ = rw("status")
    lines = [line for line in human.splitlines() if line.startswith("undecided")]
    assert lines == ["undecided (fine_one): 2"]


def test_unmatched_repo_keys(rw: Cli, config: Path) -> None:
    config.write_text(
        "hosts:\n  - github.com\n  - gitlab.com\nrepos:\n  github.com/acme/seen: {}\n"
        "  github.com/acme/typo: {}\n  gitlab.com/g/p: {}\n  other.example/a/b: {}\n",
        encoding="utf-8",
    )
    now = time.time()
    with Store.open() as store:
        seen = {"repos": {"github.com/acme/seen": now}, "complete_hosts": {"github.com": now}}
        pollstate.put_json(store.conn, pollstate.META_SEEN, seen, store.now())
    # gitlab never listed completely: its key proves nothing; an unconfigured host never matches
    assert status(rw)["unmatched_repo_keys"] == ["github.com/acme/typo", "other.example/a/b"]


def test_a_seen_repo_older_than_30_days_no_longer_matches(rw: Cli, config: Path) -> None:
    config.write_text(
        "hosts:\n  - github.com\nrepos:\n  github.com/acme/old: {}\n", encoding="utf-8"
    )
    now = time.time()
    with Store.open() as store:
        seen = {
            "repos": {"github.com/acme/old": now - 31 * 86400},
            "complete_hosts": {"github.com": now},
        }
        pollstate.put_json(store.conn, pollstate.META_SEEN, seen, store.now())
    assert status(rw)["unmatched_repo_keys"] == ["github.com/acme/old"]


def test_status_human_output(rw: Cli, seeded: dict[str, str]) -> None:
    code, out, err = rw("status")
    assert code == 0 and err == ""
    assert "gatectl: not_configured" in out and "last poll: never" in out


# --- the local day of status.today -----------------------------------------------------------


def epoch(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


@pytest.fixture
def machine_zone() -> Iterator[None]:
    """Run with a machine zone the test chooses; the zone is restored afterwards."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = old
        time.tzset()


@pytest.mark.parametrize(
    ("now", "midnight"),
    [
        ("2026-03-08T22:00:00", "2026-03-08T05:00:00.000000Z"),  # the day the clocks go forward
        ("2026-03-08T03:00:00", "2026-03-07T05:00:00.000000Z"),  # still before that day's midnight
        ("2026-11-01T18:00:00", "2026-11-01T04:00:00.000000Z"),  # the day the clocks go back
        ("2026-11-02T10:00:00", "2026-11-02T05:00:00.000000Z"),
    ],
)
@pytest.mark.usefixtures("machine_zone")
def test_the_day_starts_at_local_midnight_on_dst_change_days_without_a_zone(
    now: str, midnight: str
) -> None:
    assert views.day_start(epoch(now), None) == midnight


@pytest.mark.parametrize(
    ("now", "midnight"),
    [
        ("2026-03-08T22:00:00", "2026-03-08T05:00:00.000000Z"),
        ("2026-11-01T18:00:00", "2026-11-01T04:00:00.000000Z"),
    ],
)
def test_the_day_starts_at_local_midnight_on_dst_change_days_with_a_zone(
    now: str, midnight: str
) -> None:
    assert views.day_start(epoch(now), "America/New_York") == midnight


@pytest.mark.usefixtures("machine_zone")
def test_an_unknown_limits_timezone_falls_back_to_the_machine_zone_across_a_dst_change() -> None:
    assert (
        views.day_start(epoch("2026-03-08T22:00:00"), "Nope/Zone") == "2026-03-08T05:00:00.000000Z"
    )


@pytest.mark.parametrize(
    ("zone", "now", "midnight"),
    [
        ("America/New_York", "2027-01-15T15:00:00", "2027-01-15T05:00:00"),  # west of UTC
        ("Pacific/Auckland", "2027-01-15T15:00:00", "2027-01-15T11:00:00"),  # east of UTC
    ],
)
def test_today_counts_from_local_midnight_not_utc_midnight(
    rw: Cli,
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    zone: str,
    now: str,
    midnight: str,
) -> None:
    config.write_text(f"hosts:\n  - github.com\nlimits:\n  timezone: {zone}\n", encoding="utf-8")
    monkeypatch.setattr(readcmds, "time", types.SimpleNamespace(time=lambda: epoch(now)))
    mid = datetime.fromisoformat(midnight).replace(tzinfo=UTC)
    with Store.open() as store:
        for n, delta in ((1, -1), (2, 0), (3, 1)):  # 1 s before, at and 1 s after local midnight
            iid = add_item(store.conn, n)
            rid = add_round(store.conn, iid, 1, state="running")
            stamp = (mid.timestamp() + delta).__int__()
            ts = datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
            store.conn.execute(
                "INSERT INTO events (ts, item_id, round_id, kind, level, data)"
                " VALUES (?, ?, ?, 'round_state', 'info', ?)",
                (ts, iid, rid, json.dumps({"from": "queued", "to": "running"})),
            )
    assert status(rw)["today"]["rounds_started"] == 2


# --- show prints every documented field (human output) ---------------------------------------


def test_show_human_prints_tier_reasons_gates_stale_head_and_hooks(
    rw: Cli, seeded: dict[str, str]
) -> None:
    gate = {
        "policy": "default", "decision_id": None, "decision": "approve", "enforced": False,
        "state": "shadow", "warnings": [], "error": None, "attempts": 1, "outcome": None,
        "checked_at": stamp(5),
    }  # fmt: skip
    gates = {"post_gate": gate, "approve_gate": {**gate, "state": "off", "decision": None}}
    iid = seeded["stale"]
    with Store.open() as store:
        store.conn.execute(
            "UPDATE rounds SET tier_reasons = ?, gate_records = ?, stale_head_sha = ?,"
            " stale_since = ? WHERE item_id = ?",
            (
                json.dumps(["sensitive_path", "lines_high"]),
                json.dumps(gates),
                "b" * 40,
                stamp(7),
                iid,
            ),
        )
        for name, code in (("post-draft", 0), ("bad\x1b[2Jhook", 3)):
            store.append_event(
                iid,
                "hook_result",
                {"hook": name, "exit_code": code, "duration_ms": 12, "timed_out": code == 3,
                 "decision_ids": []},
                round_id=f"{iid}#1",
            )  # fmt: skip
    code, out, _ = rw("show", iid)
    assert code == 0
    assert "  tier reasons: sensitive_path, lines_high" in out
    assert f"  stale head: {'b' * 40}  since: {stamp(7)}" in out
    assert "  post gate: default, shadow, decision approve" in out
    assert "  approve gate: default, off, decision none" in out
    assert "  hook post-draft: exit 0, 12 ms" in out
    assert "exit 3, timed out, 12 ms" in out
    assert "\x1b" not in out and "<U+001B>" in out


def test_show_human_bounds_the_hook_lines(rw: Cli, seeded: dict[str, str]) -> None:
    iid = seeded["drafted"]
    with Store.open() as store:
        for n in range(30):
            store.append_event(
                iid, "hook_result",
                {"hook": f"h{n}", "exit_code": 0, "duration_ms": 1, "timed_out": False,
                 "decision_ids": []},
                round_id=f"{iid}#1",
            )  # fmt: skip
    _, out, _ = rw("show", iid)
    assert out.count("  hook h") == 20 and "... and 10 more hooks" in out


def test_show_human_caps_a_huge_untrusted_field(rw: Cli, seeded: dict[str, str]) -> None:
    with Store.open() as store:
        store.conn.execute(
            "UPDATE rounds SET base_ref = ?, reject_reason = ? WHERE item_id = ?",
            ("b" * 100000, "r" * 100000, seeded["rejected"]),
        )
    _, out, _ = rw("show", seeded["rejected"])
    assert len(out) < 2000 and out.count("…") == 2
    _, doc = rw.json("show", seeded["rejected"])
    assert len(doc["round"]["base_ref"]) == 100000  # JSON carries it verbatim


# --- read-only all the way down --------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "target"),
    [(["list"], "list_items"), (["show", "rw-aaaaaaab"], "item_by_id"), (["status"], "counts")],
)
def test_the_read_commands_connection_rejects_a_raw_write(
    rw: Cli, seeded: dict[str, str], argv: list[str], target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = getattr(views, target)
    rejected: list[str] = []

    def probe(conn: sqlite3.Connection, *args: Any) -> Any:
        for sql in (
            "INSERT INTO meta (key, value, updated_at) VALUES ('x', '1', '2026')",
            "UPDATE items SET state = 'closed'",
        ):
            try:
                conn.execute(sql)
            except sqlite3.OperationalError as error:
                rejected.append(str(error))
        return real(conn, *args)

    monkeypatch.setattr(views, target, probe)
    assert rw(*argv, "--json")[0] == 0
    assert rejected and all("readonly" in r for r in rejected)
