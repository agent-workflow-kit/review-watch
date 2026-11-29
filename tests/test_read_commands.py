"""``list``, ``show`` and ``status`` against stored rows (the round writer is #21's)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import pollstate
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


# --- a missing or foreign store, never a write ---------------------------------------------------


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
    # `open` is an item state: the seven items that are open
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


def test_status_counts_every_skip_reason_including_a_newer_one(rw: Cli) -> None:
    with Store.open() as store:
        add_item(store.conn, 1, state="skipped", skip_reason="hook_veto")
        add_item(store.conn, 2, state="skipped", skip_reason="hook_veto")
        add_item(store.conn, 3, state="skipped", skip_reason="author_rule")
    got = status(rw)["skipped"]
    assert (got["hook_veto"], got["author_rule"]) == (2, 1)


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


def test_a_damaged_last_poll_document_is_dropped(rw: Cli) -> None:
    with Store.open() as store:
        pollstate.put_json(store.conn, pollstate.META_LAST_POLL, {"started_at": 5}, store.now())
    assert status(rw)["last_poll"] is None
    with Store.open() as store:
        store.conn.execute("UPDATE meta SET value = 'not json' WHERE key = 'last_poll'")
    assert status(rw)["last_poll"] is None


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
