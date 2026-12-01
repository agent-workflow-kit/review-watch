"""The ``revert_watches`` table (migration 4), its loader and compare-and-set writer, and its
deletion by ``prune`` (#44)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import store as st
from review_watch.store import (
    REVERT_WATCH_COLUMNS,
    Store,
    StoreInputError,
    get_revert_watch,
    put_revert_watch,
)
from tests.pollharness import Cli, write_config
from tests.test_prune import count, old_item, result_of, run
from tests.test_store import ITEM, NOW, ROUND1, add_item, add_round

SHA = "a" * 40
SHA2 = "b" * 40


@pytest.fixture
def rw(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Cli:
    return Cli(capsys, write_config(tmp_path / "config.yaml", ["github.com"]))


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "state" / "review-watch") as store:
        add_item(store, state="closed")
        add_round(store, state="closed")
        yield store


def values(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict.fromkeys(REVERT_WATCH_COLUMNS)
    base.update(
        item_id=ITEM, repo="github.com/acme/widgets", pr="github.com/acme/widgets#7",
        state="watching", checks=0,
    )  # fmt: skip
    base.update(kw)
    return base


# --- the migration -------------------------------------------------------------------------------


def test_migration_4_adds_the_table_and_keeps_every_row(tmp_path: Path) -> None:
    root = tmp_path / "state" / "review-watch"
    with Store.open(root) as store:
        add_item(store, state="closed")
        add_round(store, state="closed")
        store.conn.execute(
            "INSERT INTO approvals (round_id, item_id, state, attempts, call_started_at, actor,"
            " head_sha, base_ref, plan_sha256, started_at, approved_at, updated_at)"
            " VALUES (?, ?, 'approved', 1, ?, 'human:me', ?, 'main', ?,"
            " ?, ?, ?)",
            (ROUND1, ITEM, NOW, SHA, "c" * 64, NOW, NOW, NOW),
        )
    assert st.latest_version() >= 4
    con = sqlite3.connect(root / "state.db")  # a store at version 3 with data in it
    con.execute("DROP TABLE revert_watches")
    con.execute("DELETE FROM schema_migrations WHERE version = 4")
    con.execute("PRAGMA user_version = 3")
    con.commit()
    con.close()
    with Store.open(root) as store:
        assert store.schema_version() == st.latest_version()
        for table, rows in (("items", 1), ("rounds", 1), ("approvals", 1), ("revert_watches", 0)):
            assert store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == rows
        ledger = [r[0] for r in store.conn.execute("SELECT version FROM schema_migrations")]
        assert ledger == list(range(1, st.latest_version() + 1))


def test_the_migration_is_additive_only() -> None:
    migration = next(m for m in st.MIGRATIONS if m.version == 4)
    for statement in migration.statements:
        assert statement.lstrip().upper().startswith(("CREATE ", "PRAGMA"))


def test_an_older_review_watch_refuses_the_migrated_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state" / "review-watch"
    with Store.open(root):
        pass
    monkeypatch.setattr(st, "MIGRATIONS", st.MIGRATIONS[:3])
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    assert info.value.reason == "newer_schema"


# --- the writer ---------------------------------------------------------------------------------


def test_insert_load_and_compare_and_set(db: Store) -> None:
    assert get_revert_watch(db.conn, "PR_7") is None
    assert put_revert_watch(db, "PR_7", values(), expected_rev=None)
    row = get_revert_watch(db.conn, "PR_7")
    assert row is not None and row["rev"] == 0 and row["state"] == "watching"
    assert not put_revert_watch(db, "PR_7", values(), expected_rev=None)  # a second insert loses
    assert put_revert_watch(db, "PR_7", values(checks=1), expected_rev=0)
    assert not put_revert_watch(db, "PR_7", values(checks=2), expected_rev=0)  # stale revision
    row = get_revert_watch(db.conn, "PR_7")
    assert row is not None and row["rev"] == 1 and row["checks"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"state": "done"},
        {"reason": "because"},
        {"merged_head_sha": "abc"},
        {"merge_commit_sha": "abc"},
        {"revert_merge_commit_sha": "abc"},
        {"checks": -1},
        {"checks": "many"},
        {"state": "found"},  # a found row needs its revert and its time
        {"state": "found", "revert_pr": "github.com/a/b#2", "found_at": NOW},
    ],
)
def test_a_check_violation_is_a_store_input_error(db: Store, bad: dict[str, Any]) -> None:
    with pytest.raises(StoreInputError):
        put_revert_watch(db, "PR_7", values(**bad), expected_rev=None)
    assert db.conn.execute("SELECT count(*) FROM revert_watches").fetchone()[0] == 0


def test_a_found_row_with_everything_is_accepted(db: Store) -> None:
    ok = values(
        state="found", revert_pr="github.com/acme/widgets#9", revert_merge_commit_sha=SHA2,
        found_at=NOW, merged_head_sha=SHA, merge_commit_sha=SHA,
    )  # fmt: skip
    assert put_revert_watch(db, "PR_7", ok, expected_rev=None)


def test_a_write_must_name_every_column_and_only_plain_values(db: Store) -> None:
    partial = values()
    del partial["checks"]
    with pytest.raises(StoreInputError):
        put_revert_watch(db, "PR_7", partial, expected_rev=None)
    with pytest.raises(StoreInputError):
        put_revert_watch(db, "PR_7", values(repo=["x"]), expected_rev=None)
    with pytest.raises(StoreInputError):
        put_revert_watch(db, "", values(), expected_rev=None)
    with pytest.raises(StoreInputError):
        put_revert_watch(db, "PR_7", values(checks=2**70), expected_rev=None)


def test_the_item_reference_is_cleared_when_the_item_goes(db: Store) -> None:
    put_revert_watch(db, "PR_7", values(), expected_rev=None)
    db.conn.execute("DELETE FROM items WHERE id = ?", (ITEM,))
    row = get_revert_watch(db.conn, "PR_7")
    assert row is not None and row["item_id"] is None


# --- prune ---------------------------------------------------------------------------------------


def _watch(pr_id: str, item: str) -> None:
    with Store.open() as store:
        put_revert_watch(store, pr_id, values(item_id=item), expected_rev=None)


def test_prune_of_the_last_item_removes_the_watch(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
    _watch("PR_1", iid)
    assert count("SELECT count(*) FROM revert_watches") == 1
    assert result_of(run(rw), iid) == ("deleted", None)
    assert count("SELECT count(*) FROM revert_watches") == 0


def test_prune_of_one_of_two_items_keeps_the_watch(rw: Cli) -> None:
    with Store.open() as store:
        old = old_item(store.conn, 1, "closed", "closed", pr_id="PR_X")
        fresh = add_item_fresh(store.conn)
    _watch("PR_X", fresh)
    assert result_of(run(rw), old) == ("deleted", None)
    assert count("SELECT count(*) FROM revert_watches") == 1
    assert count("SELECT count(*) FROM items WHERE pr_id = 'PR_X'") == 1


def add_item_fresh(conn: sqlite3.Connection) -> str:
    from tests.pollharness import add_item as raw_add_item

    stamp = "2999-01-01T00:00:00.000000Z"
    return raw_add_item(
        conn, 2, state="open", pr_id="PR_X", updated_at=stamp, created_at=stamp,
        pr="github.com/acme/widgets#2",
    )  # fmt: skip
