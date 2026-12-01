"""The ``approvals`` table (migration 3) and its compare-and-set writer (#43)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import leases as lz
from review_watch import store as st
from review_watch.store import RefNotFound, Store, StoreInputError
from tests.pollharness import Cli, write_config
from tests.test_prune import count, old_item, result_of, run
from tests.test_store import ITEM, NOW, ROUND1, add_item, add_round

HEAD = "a" * 40
PLAN = "b" * 64


@pytest.fixture
def rw(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Cli:
    return Cli(capsys, write_config(tmp_path / "config.yaml", ["github.com"]))


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "state" / "review-watch") as store:
        add_item(store, state="posted")
        add_round(store, state="posted")
        yield store


def new_values(**kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "error": None,
        "result": None,
        "approved_at": None,
        "state": "approving",
        "uncertain": 0,
        "attempts": 1,
        "call_started_at": NOW,
        "actor": "human:me",
        "head_sha": HEAD,
        "base_ref": "main",
        "plan_sha256": PLAN,
        "started_at": NOW,
    }
    values.update(kw)
    return values


def held(db: Store) -> tuple[lz.Leases, lz.Lease]:
    leases = lz.Leases(db)
    return leases, leases.acquire(lz.round_lease_name(ROUND1))


def row(db: Store) -> dict[str, Any]:
    cur = db.conn.execute("SELECT * FROM approvals WHERE round_id = ?", (ROUND1,))
    found = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], found, strict=True))


# --- the migration ---------------------------------------------------------------------------


def test_migration_3_adds_the_table_and_keeps_every_row(tmp_path: Path) -> None:
    root = tmp_path / "state" / "review-watch"
    with Store.open(root) as store:
        add_item(store, state="posted")
        add_round(store, state="posted")
    assert st.latest_version() >= 3
    # a store at version 2: the table and its index are gone, the ledger and version say 2
    con = sqlite3.connect(root / "state.db")
    con.execute("DROP TABLE revert_watches")  # a later migration's table goes with it
    con.execute("DROP TABLE approvals")
    con.execute("DELETE FROM schema_migrations WHERE version >= 3")
    con.execute("PRAGMA user_version = 2")
    con.commit()
    con.close()
    with Store.open(root) as store:
        assert store.schema_version() == st.latest_version()
        assert store.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        assert store.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 1
        assert store.conn.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
        ledger = [r[0] for r in store.conn.execute("SELECT version FROM schema_migrations")]
        assert ledger == list(range(1, st.latest_version() + 1))


def test_the_migration_is_additive_only() -> None:
    migration = next(m for m in st.MIGRATIONS if m.version == 3)
    for statement in migration.statements:
        assert statement.lstrip().upper().startswith(("CREATE ", "PRAGMA"))


def test_an_older_review_watch_refuses_the_migrated_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state" / "review-watch"
    with Store.open(root):
        pass
    monkeypatch.setattr(st, "MIGRATIONS", st.MIGRATIONS[:2])
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    assert info.value.reason == "newer_schema"


# --- constraints -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"state": "done"},
        {"uncertain": 2},
        {"attempts": 0},
        {"head_sha": "abc"},
        {"plan_sha256": "abc"},
        {"state": "approved", "approved_at": None},
        {"state": "approving", "approved_at": NOW},
        {"state": "not_approved", "uncertain": 1},
    ],
)
def test_a_check_violation_is_a_store_input_error(db: Store, bad: dict[str, Any]) -> None:
    leases, lease = held(db)
    with pytest.raises(StoreInputError):
        leases.commit_approval(ROUND1, expected_rev=None, values=new_values(**bad), lease=lease)
    assert db.conn.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


def test_the_table_cascades_with_its_round_and_its_item(db: Store) -> None:
    leases, lease = held(db)
    leases.commit_approval(ROUND1, expected_rev=None, values=new_values(), lease=lease)
    db.conn.execute("DELETE FROM items WHERE id = ?", (ITEM,))
    assert db.conn.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


# --- the compare-and-set writer ------------------------------------------------------------------


def test_insert_then_update_bumps_the_record_rev_and_never_the_round(db: Store) -> None:
    leases, lease = held(db)
    before = db.conn.execute("SELECT state, rev, updated_at FROM rounds").fetchone()
    assert leases.commit_approval(ROUND1, expected_rev=None, values=new_values(), lease=lease) == 0
    assert row(db)["rev"] == 0 and row(db)["item_id"] == ITEM
    assert (
        leases.commit_approval(
            ROUND1,
            expected_rev=0,
            values=new_values(state="approved", approved_at=NOW),
            lease=lease,
        )
        == 1
    )
    assert row(db)["state"] == "approved" and row(db)["rev"] == 1
    assert db.conn.execute("SELECT state, rev, updated_at FROM rounds").fetchone() == before


def test_a_second_insert_and_a_stale_update_lose_the_compare_and_set(db: Store) -> None:
    leases, lease = held(db)
    leases.commit_approval(ROUND1, expected_rev=None, values=new_values(), lease=lease)
    with pytest.raises(lz.CasLost):
        leases.commit_approval(ROUND1, expected_rev=None, values=new_values(), lease=lease)
    with pytest.raises(lz.CasLost):
        leases.commit_approval(ROUND1, expected_rev=5, values=new_values(uncertain=1), lease=lease)
    assert row(db)["rev"] == 0 and row(db)["uncertain"] == 0


def test_a_holder_that_lost_its_lease_writes_nothing(db: Store) -> None:
    leases, lease = held(db)
    leases.release(lease)
    with pytest.raises(lz.LeaseLost):
        leases.commit_approval(ROUND1, expected_rev=None, values=new_values(), lease=lease)
    assert db.conn.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


def test_only_a_posted_round_can_be_approved(db: Store) -> None:
    db.conn.execute("UPDATE rounds SET state = 'rejected' WHERE id = ?", (ROUND1,))
    leases, lease = held(db)
    with pytest.raises(lz.CasLost):
        leases.commit_approval(ROUND1, expected_rev=None, values=new_values(), lease=lease)
    with pytest.raises(RefNotFound):
        leases.commit_approval(f"{ITEM}#9", expected_rev=None, values=new_values(), lease=lease)


@pytest.mark.parametrize(
    "values",
    [{}, {"state": "approving"}, {**new_values(), "rev": 9}, {**new_values(), "actor": b"x"}],
)
def test_the_writer_refuses_a_partial_or_foreign_column_set(
    db: Store, values: dict[str, Any]
) -> None:
    leases, lease = held(db)
    with pytest.raises(StoreInputError):
        leases.commit_approval(ROUND1, expected_rev=None, values=values, lease=lease)


def test_the_writer_refuses_bad_arguments(db: Store) -> None:
    leases, lease = held(db)
    with pytest.raises(StoreInputError):
        leases.commit_approval("not a round", expected_rev=None, values=new_values(), lease=lease)
    with pytest.raises(StoreInputError):
        leases.commit_approval(ROUND1, expected_rev=-1, values=new_values(), lease=lease)
    with pytest.raises(StoreInputError):
        leases.commit_approval(
            ROUND1, expected_rev=None, values=new_values(actor="x\ud800"), lease=lease
        )
    with pytest.raises(StoreInputError):
        leases.commit_approval(
            ROUND1, expected_rev=None, values=new_values(attempts=2**70), lease=lease
        )


# --- prune ---------------------------------------------------------------------------------------


def _closed_with_approval(rw: Any) -> str:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
        round_id = f"{iid}#1"
        store.conn.execute("UPDATE rounds SET state = 'posted' WHERE id = ?", (round_id,))
        leases = lz.Leases(store)
        lease = leases.acquire(lz.round_lease_name(round_id))
        leases.commit_approval(round_id, expected_rev=None, values=new_values(), lease=lease)
        leases.release(lease)
        store.conn.execute("UPDATE rounds SET state = 'closed' WHERE id = ?", (round_id,))
    return iid


def test_prune_of_a_closed_item_removes_its_approval_rows(rw: Any) -> None:
    iid = _closed_with_approval(rw)
    assert count("SELECT count(*) FROM approvals") == 1
    assert result_of(run(rw), iid) == ("deleted", None)
    assert count("SELECT count(*) FROM approvals") == 0


def test_prune_skips_an_item_whose_round_lease_is_held(rw: Any) -> None:
    iid = _closed_with_approval(rw)
    with Store.open() as store:
        lease = lz.Leases(store).acquire(lz.round_lease_name(f"{iid}#1"))
        found = result_of(run(rw), iid)
        lz.Leases(store).release(lease)
    assert found == ("skipped", "round_leased")
    assert count("SELECT count(*) FROM approvals") == 1
