"""State store: schema, additive migrations, safety checks, revisions, events and references."""

from __future__ import annotations

import ast
import errno
import hashlib
import os
import re
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType

import pytest

from review_watch import store as st
from review_watch.store import Store

ITEM = "rw-abcdefgh"
ITEM2 = "rw-abcdzzzz"
ITEM3 = "rw-mnopqrst"
ROUND1 = f"{ITEM}#1"
NOW = "2026-01-02T03:04:05.000006Z"

TABLES = {"items", "prs", "rounds", "revisions", "runs", "events", "leases", "hosts"}


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "review-watch"


@pytest.fixture
def db(root: Path):
    with Store.open(root) as store:
        yield store


def add_item(store: Store, item_id: str = ITEM, *, state: str = "open") -> None:
    skip = "bot_author" if state == "skipped" else None
    store.conn.execute(
        "INSERT INTO items (id, pr_id, pr, repo, reviewer, instance, state, skip_reason,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
        (item_id, f"pr-{item_id}", "h.example/g/p#1", "h.example/g/p", "u1", state, skip, NOW, NOW),
    )


def add_round(store: Store, item_id: str = ITEM, n: int = 1, state: str = "queued") -> str:
    round_id = f"{item_id}#{n}"
    store.conn.execute(
        "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (round_id, item_id, n, state, NOW, NOW),
    )
    return round_id


# --- layout and creation ---------------------------------------------------------------


def test_state_dir_uses_xdg_state_home(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path / "x"), "HOME": str(tmp_path / "h")}
    assert st.state_dir(env) == tmp_path / "x" / "review-watch"


def test_state_dir_falls_back_to_home(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "h")}
    assert st.state_dir(env) == tmp_path / "h" / ".local" / "state" / "review-watch"


def test_state_dir_ignores_relative_xdg(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": "relative/dir", "HOME": str(tmp_path / "h")}
    assert st.state_dir(env) == tmp_path / "h" / ".local" / "state" / "review-watch"


def test_default_root_is_under_private_xdg(isolated_home: Path) -> None:
    with Store.open() as store:
        assert store.root == isolated_home / ".local/state/review-watch"


def test_open_creates_private_dir_db_and_every_table(root: Path) -> None:
    with Store.open(root) as store:
        names = {
            r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert TABLES <= names
        assert store.schema_version() == st.latest_version() >= 1
        assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert mode(root) == 0o700
    assert mode(root / "state.db") == 0o600


def test_wal_sidecars_are_private(root: Path) -> None:
    with Store.open(root) as store:
        add_item(store)
        for name in ("state.db-wal", "state.db-shm"):
            assert mode(root / name) & 0o077 == 0


def test_reopen_is_idempotent(root: Path) -> None:
    with Store.open(root) as store:
        add_item(store)
    with Store.open(root) as store:
        assert store.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        rows = store.conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        assert [r[0] for r in rows] == list(range(1, st.latest_version() + 1))


def test_zero_length_database_is_migrated(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").touch(mode=0o600)
    with Store.open(root) as store:
        assert store.schema_version() == st.latest_version()


def test_umask_cannot_loosen_modes(root: Path) -> None:
    old = os.umask(0)
    try:
        with Store.open(root) as store:
            add_item(store)
    finally:
        os.umask(old)
    assert mode(root) == 0o700
    assert mode(root / "state.db") == 0o600


def test_existing_db_with_loose_mode_is_tightened(root: Path) -> None:
    with Store.open(root):
        pass
    (root / "state.db").chmod(0o644)
    with Store.open(root):
        pass
    assert mode(root / "state.db") == 0o600


# --- state directory safety ------------------------------------------------------------


def unsafe(reason: str) -> Callable[[pytest.ExceptionInfo[st.StateUnsafe]], None]:
    def check(info: pytest.ExceptionInfo[st.StateUnsafe]) -> None:
        err = info.value
        assert (err.exit_code, err.code, err.reason) == (12, "state_unsafe", reason)
        assert str(err)

    return check


def test_symlinked_root_is_state_unsafe(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(link)
    unsafe("symlink")(info)
    assert not (real / "state.db").exists()


def test_group_writable_root_is_state_unsafe(root: Path) -> None:
    root.mkdir(parents=True)
    root.chmod(0o770)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("writable_by_others")(info)


def test_other_writable_root_is_state_unsafe(root: Path) -> None:
    root.mkdir(parents=True)
    root.chmod(0o702)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("writable_by_others")(info)


def test_root_that_is_a_file_is_state_unsafe(root: Path) -> None:
    root.parent.mkdir(parents=True)
    root.write_text("x")
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("not_a_directory")(info)


def test_root_owned_by_someone_else_is_state_unsafe(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root.mkdir(parents=True, mode=0o700)
    other_uid = os.geteuid() + 1
    monkeypatch.setattr(st.os, "geteuid", lambda: other_uid)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("not_owner")(info)


def test_db_symlink_is_state_unsafe(root: Path, tmp_path: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    target = tmp_path / "elsewhere.db"
    target.write_bytes(b"")
    (root / "state.db").symlink_to(target)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("symlink")(info)
    assert target.read_bytes() == b""


def test_db_that_is_a_directory_is_state_unsafe(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").mkdir()
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("not_a_file")(info)


def test_readonly_open_also_checks_the_root(root: Path) -> None:
    with Store.open(root):
        pass
    root.chmod(0o770)
    with pytest.raises(st.StateUnsafe):
        Store.open(root, readonly=True)


# --- newer, older, corrupted and partial databases ------------------------------------


def set_user_version(path: Path, value: int) -> None:
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA user_version = {value}")
    con.commit()
    con.close()


def test_newer_store_is_state_unsafe_and_never_downgraded(root: Path) -> None:
    with Store.open(root):
        pass
    newer = st.latest_version() + 1
    set_user_version(root / "state.db", newer)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("newer_schema")(info)
    assert "newer" in str(info.value) and "upgrade" in str(info.value).lower()
    with pytest.raises(st.StateUnsafe):
        Store.open(root, readonly=True)
    con = sqlite3.connect(root / "state.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == newer
    con.close()


def test_negative_user_version_is_corrupt(root: Path) -> None:
    with Store.open(root):
        pass
    set_user_version(root / "state.db", -1)
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert info.value.reason == "bad_version"


def test_garbage_file_is_corrupt_and_untouched(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").write_bytes(b"this is not a database at all, just text\n" * 10)
    before = (root / "state.db").read_bytes()
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert (info.value.exit_code, info.value.reason) == (12, "not_a_database")
    assert (root / "state.db").read_bytes() == before


def test_short_garbage_file_is_corrupt(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").write_bytes(b"SQLite")
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert info.value.reason == "not_a_database"


def test_foreign_database_is_not_adopted(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    con = sqlite3.connect(root / "state.db")
    con.execute("CREATE TABLE other (x)")
    con.commit()
    con.close()
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert info.value.reason == "unrecognized_database"
    con = sqlite3.connect(root / "state.db")
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()
    assert names == {"other"}


def test_missing_table_is_named(root: Path) -> None:
    with Store.open(root) as store:
        store.conn.execute("DROP TABLE hosts")
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert info.value.reason == "schema_mismatch"
    assert "hosts" in str(info.value)


def test_missing_column_is_named(root: Path) -> None:
    with Store.open(root) as store:
        store.conn.execute("ALTER TABLE hosts DROP COLUMN last_error")
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert "hosts" in str(info.value) and "last_error" in str(info.value)


def test_missing_ledger_row_is_corrupt(root: Path) -> None:
    with Store.open(root) as store:
        store.conn.execute("DELETE FROM schema_migrations WHERE version = 1")
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert info.value.reason == "schema_mismatch"
    assert "ledger" in str(info.value)


def test_integrity_check_is_clean_then_reports_orphans(root: Path) -> None:
    with Store.open(root) as store:
        assert store.integrity_check() == []
        add_item(store)
        store.conn.execute("PRAGMA foreign_keys = OFF")
        store.conn.execute(
            "INSERT INTO runs (round_id, run_id, attempt, state, created_at, updated_at)"
            " VALUES ('rw-aaaaaaaa#1', 'rr-aaaaaaaa', 1, 'running', ?, ?)",
            (NOW, NOW),
        )
        problems = store.integrity_check()
    assert problems and any("runs" in p for p in problems)


# --- migrations ------------------------------------------------------------------------

_FORBIDDEN = re.compile(r"\b(DROP|RENAME|DELETE|TRUNCATE|REPLACE\s+INTO|UPDATE)\b", re.I)


def test_migrations_are_numbered_contiguously_and_additive() -> None:
    versions = [m.version for m in st.MIGRATIONS]
    assert versions == list(range(1, len(versions) + 1))
    for migration in st.MIGRATIONS:
        for statement in migration.statements:
            assert not _FORBIDDEN.search(re.sub(r"ON DELETE \w+", "", statement, flags=re.I)), (
                statement
            )
            assert statement.lstrip().upper().startswith(("CREATE ", "ALTER TABLE", "PRAGMA"))
            if statement.lstrip().upper().startswith("ALTER TABLE"):
                assert " ADD COLUMN " in statement.upper()


def extra_migration(*statements: str) -> st.Migration:
    version = len(st.MIGRATIONS) + 1
    return st.Migration(version, "extra", (*statements, f"PRAGMA user_version = {version}"))


def test_later_additive_migration_applies_to_an_existing_store(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(root) as store:
        add_item(store)
    new = extra_migration("ALTER TABLE items ADD COLUMN note TEXT", "CREATE TABLE extra (a TEXT)")
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, new))
    with Store.open(root) as store:
        assert store.schema_version() == new.version
        assert store.conn.execute("SELECT count(*), max(note) FROM items").fetchone() == (1, None)
        assert store.conn.execute("SELECT count(*) FROM extra").fetchone()[0] == 0
    with Store.open(root) as store:  # idempotent
        assert store.schema_version() == new.version
        rows = store.conn.execute("SELECT count(*) FROM schema_migrations").fetchone()
        assert rows[0] == new.version


def test_failed_migration_rolls_back_completely(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(root):
        pass
    bad = extra_migration("CREATE TABLE half (a TEXT)", "CREATE TABLE half (a TEXT)")
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, bad))
    with pytest.raises(st.StoreMigrationError) as info:
        Store.open(root)
    assert (info.value.exit_code, info.value.reason) == (12, "migration_failed")
    assert str(bad.version) in str(info.value) and "half" in str(info.value)
    monkeypatch.undo()
    with Store.open(root) as store:
        assert store.schema_version() == st.latest_version()
        names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
        assert "half" not in names


def test_migration_that_forgets_the_version_is_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(root):
        pass
    bad = st.Migration(len(st.MIGRATIONS) + 1, "forgot", ("CREATE TABLE forgot (a TEXT)",))
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, bad))
    with pytest.raises(st.StoreMigrationError):
        Store.open(root)
    monkeypatch.undo()
    with Store.open(root) as store:
        names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
        assert "forgot" not in names


def test_readonly_open_of_an_older_store_is_refused_not_migrated(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(root):
        pass
    new = extra_migration("CREATE TABLE extra (a TEXT)")
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, new))
    with pytest.raises(st.StoreOutdated) as info:
        Store.open(root, readonly=True)
    assert (info.value.exit_code, info.value.reason) == (12, "store_outdated")
    con = sqlite3.connect(root / "state.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == new.version - 1
    con.close()


# --- read-only opens -------------------------------------------------------------------


def test_readonly_open_of_missing_store_creates_nothing(root: Path) -> None:
    with pytest.raises(st.StoreMissing) as info:
        Store.open(root, readonly=True)
    assert info.value.exit_code == 10
    assert not root.exists()


def test_readonly_reads_but_cannot_write(root: Path) -> None:
    with Store.open(root) as writer:
        add_item(writer)
        with Store.open(root, readonly=True) as reader:
            assert reader.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
            with pytest.raises(st.StoreReadOnly):
                reader.append_event(ITEM, "item_state", {"to": "open"})
            with pytest.raises(sqlite3.OperationalError):
                reader.conn.execute("DELETE FROM items")


# --- constraints and foreign keys ------------------------------------------------------


def test_round_needs_an_item(db: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        add_round(db, ITEM)


def test_round_id_must_match_item_and_number(db: Store) -> None:
    add_item(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at)"
            " VALUES ('rw-abcdefgh#2', ?, 1, 'queued', ?, ?)",
            (ITEM, NOW, NOW),
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at)"
            " VALUES ('rw-abcdefgh#0', ?, 0, 'queued', ?, ?)",
            (ITEM, NOW, NOW),
        )


def test_item_id_grammar_is_a_constraint(db: Store) -> None:
    for bad in ("rw-ABCDEFGH", "rw-abcdefg1", "rw-abcdefg", "xx-abcdefgh", "rw-abcdefgh0"):
        with pytest.raises(sqlite3.IntegrityError):
            add_item(db, bad)


TERMINAL_STATES = ["posted", "failed", "rejected", "closed"]
ACTIVE_STATES = ["queued", "running", "escalated", "drafted", "stale", "posting"]


@pytest.mark.parametrize("terminal", TERMINAL_STATES)
def test_a_terminal_round_does_not_block_the_next_round(db: Store, terminal: str) -> None:
    add_item(db)
    add_round(db, n=1, state=terminal)
    add_round(db, n=2, state="queued")


@pytest.mark.parametrize("active", ACTIVE_STATES)
def test_a_non_terminal_round_blocks_a_second_one(db: Store, active: str) -> None:
    add_item(db)
    add_round(db, n=1, state=active)
    with pytest.raises(sqlite3.IntegrityError):
        add_round(db, n=2, state="queued")


def test_closing_the_active_round_frees_the_slot(db: Store) -> None:
    add_item(db)
    add_round(db, n=1, state="posted")
    add_round(db, n=2, state="drafted")
    with pytest.raises(sqlite3.IntegrityError):
        add_round(db, n=3, state="queued")
    db.conn.execute("UPDATE rounds SET state = 'closed' WHERE n = 2")
    add_round(db, n=3, state="queued")


def test_skip_reason_exactly_when_skipped(db: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO items (id, pr_id, pr, repo, reviewer, state, skip_reason, created_at,"
            " updated_at) VALUES (?, 'p', 'x#1', 'h/r', 'u', 'open', 'bot_author', ?, ?)",
            (ITEM, NOW, NOW),
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO items (id, pr_id, pr, repo, reviewer, state, created_at, updated_at)"
            " VALUES (?, 'p', 'x#1', 'h/r', 'u', 'skipped', ?, ?)",
            (ITEM, NOW, NOW),
        )
    add_item(db, ITEM, state="skipped")


def test_item_key_unique_for_non_null_instance_only(db: Store) -> None:
    def insert(item_id: str, instance: str | None) -> None:
        db.conn.execute(
            "INSERT INTO items (id, pr_id, pr, repo, reviewer, instance, state, created_at,"
            " updated_at) VALUES (?, 'p1', 'x#1', 'h/r', 'u1', ?, 'open', ?, ?)",
            (item_id, instance, NOW, NOW),
        )

    insert(ITEM, "i1")
    insert(ITEM2, "i2")
    with pytest.raises(sqlite3.IntegrityError):
        insert(ITEM3, "i1")
    insert(ITEM3, None)
    insert("rw-ccccccca", None)  # several null-instance items of one pair are allowed


def test_deleting_an_item_cascades(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.add_revision(rid, "draft", b"{}")
    db.append_event(ITEM, "item_state", {"to": "open"}, round_id=rid)
    db.conn.execute(
        "INSERT INTO runs VALUES (?, 'rr-aaaaaaaa', 1, 'running', ?, ?)", (rid, NOW, NOW)
    )
    db.conn.execute("DELETE FROM items WHERE id = ?", (ITEM,))
    for table in ("rounds", "revisions", "runs", "events"):
        assert db.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


# --- revisions -------------------------------------------------------------------------


def test_revisions_number_from_one_and_keep_hash_and_size(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    first = db.add_revision(rid, "draft", b'{"a": 1}', created_at=NOW)
    second = db.add_revision(rid, "edit", b'{"a": 2}', author="human:alice")
    third = db.add_revision(rid, "reanchor", b'{"a": 3}', author="human:alice")
    assert (first.n, second.n, third.n) == (1, 2, 3)
    assert first.sha256 == hashlib.sha256(b'{"a": 1}').hexdigest()
    assert first.size == 8 and first.author is None and first.created_at == NOW
    assert db.get_revision(rid, 2) == b'{"a": 2}'
    assert [r.n for r in db.list_revisions(rid)] == [1, 2, 3]
    assert db.list_revisions(rid)[1].author == "human:alice"


def test_first_revision_must_be_the_draft_and_only_it(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    with pytest.raises(st.StoreInputError):
        db.add_revision(rid, "edit", b"{}", author="human:a")
    db.add_revision(rid, "draft", b"{}")
    with pytest.raises(st.StoreInputError):
        db.add_revision(rid, "draft", b"{}")


@pytest.mark.parametrize(
    ("kind", "author"),
    [
        ("edit", None),
        ("reanchor", None),
        ("edit", "alice"),
        ("edit", "human:"),
        ("edit", "human:a b"),
        ("edit", "human:" + "a" * 65),
        ("edit", "robot:x"),
        ("edit", "auto:review-watch"),
        ("reanchor", "auto:review-watch"),
        ("edit", "human:x\n"),
        ("bogus", "human:x"),
        ("draft", "human:x"),
    ],
)
def test_revision_kind_and_author_are_validated(db: Store, kind: str, author: str | None) -> None:
    add_item(db)
    rid = add_round(db)
    db.add_revision(rid, "draft", b"{}")
    with pytest.raises(st.StoreInputError):
        db.add_revision(rid, kind, b"{}", author=author)
    assert len(db.list_revisions(rid)) == 1


def test_revision_data_must_be_bytes(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    with pytest.raises(TypeError):
        db.add_revision(rid, "draft", "text")  # type: ignore[arg-type]


def test_revision_of_unknown_round_or_bad_id(db: Store) -> None:
    with pytest.raises(st.RefNotFound):
        db.add_revision(ROUND1, "draft", b"{}")
    for bad in ("rw-abcdefgh#0", "rw-abcdefgh#01", "'; DROP TABLE items;--", "", "rw-abcdefgh"):
        with pytest.raises(st.StoreInputError):
            db.add_revision(bad, "draft", b"{}")


def test_fifty_revisions_per_round_are_enforced(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.add_revision(rid, "draft", b"{}")
    for _ in range(49):
        db.add_revision(rid, "edit", b"{}", author="human:a")
    with pytest.raises(st.RevisionLimit) as info:
        db.add_revision(rid, "edit", b"{}", author="human:a")
    assert (info.value.exit_code, info.value.code) == (2, "usage")
    assert info.value.reason == "invalid_draft"
    assert info.value.details == {"cause": "revision_limit"}
    assert "revision_limit" in str(info.value)
    assert len(db.list_revisions(rid)) == 50


def test_the_revision_limit_is_per_round(db: Store) -> None:
    add_item(db)
    first = add_round(db, n=1, state="posted")
    second = add_round(db, n=2)
    db.add_revision(first, "draft", b"{}")
    for _ in range(49):
        db.add_revision(first, "edit", b"{}", author="human:a")
    db.add_revision(second, "draft", b"{}")
    assert [r.n for r in db.list_revisions(second)] == [1]


def test_eight_mib_per_revision_is_enforced(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    limit = 8 * 1024 * 1024
    assert st.MAX_REVISION_BYTES == limit
    ok = db.add_revision(rid, "draft", b"x" * limit)
    assert ok.size == limit
    with pytest.raises(st.RevisionTooLarge) as info:
        db.add_revision(rid, "edit", b"x" * (limit + 1), author="human:a")
    assert (info.value.exit_code, info.value.code) == (2, "usage")
    assert info.value.reason == "invalid_draft"
    assert info.value.details == {"cause": "revision_too_large"}
    assert "revision_too_large" in str(info.value)
    assert len(db.list_revisions(rid)) == 1


def test_tampered_blob_is_detected(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.add_revision(rid, "draft", b'{"a": 1}')
    db.conn.execute("UPDATE revisions SET blob = ? WHERE n = 1", (b'{"a": 9}',))
    with pytest.raises(st.StoreCorrupt):
        db.get_revision(rid, 1)


def test_pruned_revision_blob_reads_as_missing(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.add_revision(rid, "draft", b"{}")
    db.conn.execute("UPDATE revisions SET blob = NULL")
    with pytest.raises(st.RefNotFound):
        db.get_revision(rid, 1)
    with pytest.raises(st.RefNotFound):
        db.get_revision(rid, 2)


def test_failed_revision_leaves_nothing_behind(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    with pytest.raises(st.StoreInputError):
        db.add_revision(rid, "edit", b"{}", author="human:a")
    assert db.list_revisions(rid) == []
    assert not db.conn.in_transaction


# --- events ----------------------------------------------------------------------------

HOSTILE_IDS = [
    "",
    "rw-ABCDEFGH",
    "rw-abcdefg1",
    "rw-abcdefgh ",
    "rw-abcdefgh\n",
    "'; DROP TABLE items;--",
    "rw-abcdefgh#1",
    "rw-" + "a" * 5000,
    "\udc80",
    "ｒｗ-abcdefgh",
]


@pytest.mark.parametrize("bad", HOSTILE_IDS)
def test_event_item_id_is_validated(db: Store, bad: str) -> None:
    with pytest.raises(st.StoreInputError):
        db.append_event(bad, "item_state", {})
    assert db.conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


@pytest.mark.parametrize(
    "bad", ["rw-abcdefgh#0", "rw-abcdefgh#01", "rw-abcdefgh#1000000000", "x#1", "rw-abcdefgh#"]
)
def test_event_round_id_is_validated(db: Store, bad: str) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "item_state", {}, round_id=bad)


def test_event_round_must_belong_to_the_item(db: Store) -> None:
    add_item(db)
    add_item(db, ITEM2)
    add_round(db, ITEM2)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "round_state", {}, round_id=f"{ITEM2}#1")


def test_event_for_unknown_item_or_round_is_not_found(db: Store) -> None:
    with pytest.raises(st.RefNotFound):
        db.append_event(ITEM, "item_state", {})
    add_item(db)
    with pytest.raises(st.RefNotFound):
        db.append_event(ITEM, "round_state", {}, round_id=ROUND1)


@pytest.mark.parametrize("kind", ["", "Item", "item state", "x" * 65, "item-state", "a\n", "1a"])
def test_event_kind_is_validated(db: Store, kind: str) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, kind, {})


@pytest.mark.parametrize("data", [[1], "x", 3, {1: "x"}, {"a": {1, 2}}, {"a": float("nan")}])
def test_event_data_must_be_a_json_object(db: Store, data: object) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "warning", data)  # type: ignore[arg-type]


def test_event_data_is_size_capped(db: Store) -> None:
    add_item(db)
    db.append_event(ITEM, "warning", {"a": "x" * 1000})
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "warning", {"a": "x" * st.MAX_EVENT_BYTES})


def test_hostile_event_text_is_stored_inertly(db: Store) -> None:
    add_item(db)
    payload = {
        "inj": "'); DROP TABLE items;--",
        "uni": "é‮\u0000\x1b[31m日本",
        "lone": "\udc80",
    }
    db.append_event(ITEM, "warning", payload)
    (event,) = db.list_events(ITEM)
    assert event.data == payload
    assert db.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    raw = db.conn.execute("SELECT data FROM events").fetchone()[0]
    assert raw.isascii()


def test_events_list_oldest_first_with_round_filter(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.append_event(ITEM, "item_state", {"n": 1}, ts="2026-01-01T00:00:00.000000Z")
    db.append_event(ITEM, "round_state", {"n": 2}, round_id=rid)
    db.append_event(ITEM, "gate_call", {"n": 3}, round_id=rid)
    assert [e.data["n"] for e in db.list_events(ITEM)] == [1, 2, 3]
    assert [e.data["n"] for e in db.list_events(ITEM, limit=2)] == [2, 3]
    assert [e.data["n"] for e in db.list_events(ITEM, round_n=1)] == [2, 3]
    assert db.list_events(ITEM, round_n=2) == []
    first = db.list_events(ITEM)[0]
    assert (first.item_id, first.round_id, first.kind) == (ITEM, None, "item_state")
    assert first.ts == "2026-01-01T00:00:00.000000Z"


@pytest.mark.parametrize("limit", [0, -1, True, "5", 2.5, 10_001, None])
def test_event_limit_is_validated(db: Store, limit: object) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.list_events(ITEM, limit=limit)  # type: ignore[arg-type]


def test_event_timestamp_must_be_utc_microseconds(db: Store) -> None:
    add_item(db)
    for bad in (
        "2026-01-01",
        "2026-01-01T00:00:00Z",
        "yesterday",
        "2026-01-01T00:00:00.000000+00:00",
    ):
        with pytest.raises(st.StoreInputError):
            db.append_event(ITEM, "warning", {}, ts=bad)


def test_default_timestamp_comes_from_the_clock(root: Path) -> None:
    with Store.open(root, clock=lambda: NOW) as store:
        add_item(store)
        store.append_event(ITEM, "warning", {})
        assert store.list_events(ITEM)[0].ts == NOW


# --- outbox ----------------------------------------------------------------------------


def test_outbox_event_ids_count_per_object_and_hook(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    a = db.enqueue_outbox(ITEM, "post-draft", {"k": 1}, round_id=rid)
    b = db.enqueue_outbox(ITEM, "post-draft", {"k": 2}, round_id=rid)
    c = db.enqueue_outbox(ITEM, "post-post", {"k": 3}, round_id=rid)
    d = db.enqueue_outbox(ITEM, "post-attention", {"k": 4})
    e = db.enqueue_outbox(ITEM, "post-attention", {"k": 5})
    assert (a, b, c) == (f"{rid}-post-draft-1", f"{rid}-post-draft-2", f"{rid}-post-post-1")
    assert (d, e) == (f"{ITEM}-post-attention-1", f"{ITEM}-post-attention-2")


def test_outbox_rows_are_not_listed_as_log_events(db: Store) -> None:
    add_item(db)
    db.enqueue_outbox(ITEM, "post-attention", {})
    assert db.list_events(ITEM) == []


def test_outbox_pending_and_delivery(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    e1 = db.enqueue_outbox(ITEM, "post-draft", {"k": 1}, round_id=rid)
    e2 = db.enqueue_outbox(ITEM, "post-attention", {"k": 2})
    assert [p.event_id for p in db.pending_outbox()] == [e1, e2]
    pending = db.pending_outbox()[0]
    assert (pending.hook, pending.item_id, pending.round_id) == ("post-draft", ITEM, rid)
    assert pending.payload == {"k": 1}
    assert db.mark_outbox_delivered(e1, ts=NOW) is True
    assert db.mark_outbox_delivered(e1, ts=NOW) is False
    assert [p.event_id for p in db.pending_outbox()] == [e2]
    assert db.mark_outbox_delivered("rw-abcdefgh-post-draft-99") is False


def test_outbox_joins_the_callers_transaction(db: Store) -> None:
    add_item(db)
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.enqueue_outbox(ITEM, "post-attention", {})
            raise RuntimeError("boom")
    assert db.pending_outbox() == []
    assert db.enqueue_outbox(ITEM, "post-attention", {}) == f"{ITEM}-post-attention-1"


@pytest.mark.parametrize("hook", ["pre-round", "post", "", "post-draft; DROP", "POST-DRAFT"])
def test_outbox_hook_name_is_validated(db: Store, hook: str) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.enqueue_outbox(ITEM, hook, {})


def test_outbox_requires_existing_item_and_round(db: Store) -> None:
    with pytest.raises(st.RefNotFound):
        db.enqueue_outbox(ITEM, "post-attention", {})
    add_item(db)
    with pytest.raises(st.RefNotFound):
        db.enqueue_outbox(ITEM, "post-draft", {}, round_id=ROUND1)


# --- transactions ----------------------------------------------------------------------


def test_transaction_commits_and_rolls_back(db: Store) -> None:
    with db.transaction():
        add_item(db)
    assert db.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    with pytest.raises(RuntimeError):
        with db.transaction():
            add_item(db, ITEM2)
            raise RuntimeError("boom")
    assert db.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    assert not db.conn.in_transaction


def test_nested_transaction_joins_the_outer_one(db: Store) -> None:
    with pytest.raises(RuntimeError):
        with db.transaction():
            add_item(db)
            with db.transaction():
                add_item(db, ITEM2)
            raise RuntimeError("boom")
    assert db.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0


def test_closed_store_refuses_use(root: Path) -> None:
    store = Store.open(root)
    store.close()
    store.close()  # idempotent
    with pytest.raises(st.StoreError):
        store.schema_version()


# --- item and round references ---------------------------------------------------------


@pytest.fixture
def refs(db: Store) -> Store:
    add_item(db, "rw-abcdefgh")
    add_item(db, "rw-abcdzzzz")
    add_item(db, "rw-mnopqrst")
    add_round(db, "rw-abcdefgh", 1, "posted")
    add_round(db, "rw-abcdefgh", 2, "queued")
    add_round(db, "rw-mnopqrst", 1, "queued")
    return db


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("rw-abcdefgh", "rw-abcdefgh"),
        ("abcdefgh", "rw-abcdefgh"),
        ("rw-abcde", "rw-abcdefgh"),
        ("abcdz", "rw-abcdzzzz"),
        ("rw-mnop", "rw-mnopqrst"),
        ("mnop", "rw-mnopqrst"),
    ],
)
def test_item_prefix_resolves(refs: Store, ref: str, expected: str) -> None:
    assert refs.resolve_item_ref(ref) == expected


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "rw-",
        "rw-abc",
        "abc",
        "a",
        "RW-abcdefgh",
        "rw-ABCDEFGH",
        "rw-abcd%",
        "rw-abc_",
        "rw-ab*d",
    ]
    + ["rw-abc1", "rw-abcdefghi", "rw-abcdefgh#1", "rw-abcd ", "rw-abcd\n", "x" * 5000]
    + ["'; DROP TABLE items;--", "\udc80abc", "ｒｗ-abcd", "rw-abcd\x00", "-abcd", "rw--bcd"],
)
def test_malformed_item_refs_are_usage_errors(refs: Store, ref: str) -> None:
    with pytest.raises(st.BadRef) as info:
        refs.resolve_item_ref(ref)
    assert info.value.exit_code == 2 and info.value.code == "usage"


def test_non_string_item_ref_is_a_usage_error(refs: Store) -> None:
    for bad in (None, 5, b"rw-abcdefgh", ["rw-abcd"]):
        with pytest.raises(st.BadRef):
            refs.resolve_item_ref(bad)  # type: ignore[arg-type]


def test_ambiguous_item_prefix_exits_21_and_lists_candidates(refs: Store) -> None:
    with pytest.raises(st.RefAmbiguous) as info:
        refs.resolve_item_ref("rw-abcd")
    err = info.value
    assert (err.exit_code, err.code) == (21, "ambiguous")
    assert err.candidates == ["rw-abcdefgh", "rw-abcdzzzz"]


def test_unknown_item_prefix_exits_10(refs: Store) -> None:
    with pytest.raises(st.RefNotFound) as info:
        refs.resolve_item_ref("rw-zzzz")
    assert (info.value.exit_code, info.value.code) == (10, "not_found")


def test_full_id_wins_over_longer_prefix_matches(refs: Store) -> None:
    add_item(refs, "rw-abcdefga")
    assert refs.resolve_item_ref("rw-abcdefgh") == "rw-abcdefgh"
    with pytest.raises(st.RefAmbiguous):
        refs.resolve_item_ref("rw-abcdefg")


def test_ref_resolution_does_not_see_other_tables(refs: Store) -> None:
    refs.conn.execute("DELETE FROM items WHERE id = 'rw-abcdzzzz'")
    assert refs.resolve_item_ref("rw-abcd") == "rw-abcdefgh"


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("rw-abcdefgh#1", "rw-abcdefgh#1"),
        ("abcdefgh#2", "rw-abcdefgh#2"),
        ("rw-abcde#2", "rw-abcdefgh#2"),
        ("mnop#1", "rw-mnopqrst#1"),
    ],
)
def test_round_prefix_resolves(refs: Store, ref: str, expected: str) -> None:
    assert refs.resolve_round_ref(ref) == expected


@pytest.mark.parametrize(
    "ref",
    ["rw-abcdefgh", "rw-abcdefgh#", "rw-abcdefgh#0", "rw-abcdefgh#01", "rw-abcdefgh#-1"]
    + ["rw-abcdefgh#1000000000", "rw-abcdefgh#1#2", "rw-abcdefgh# 1", "rw-abcdefgh#1\n"]
    + ["rw-abcdefgh#１", "rw-abc#1", "#1", "rw-abcdefgh#1 ", "rw-abcdefgh#" + "9" * 5000, ""],
)
def test_malformed_round_refs_are_usage_errors(refs: Store, ref: str) -> None:
    with pytest.raises(st.BadRef):
        refs.resolve_round_ref(ref)


def test_round_ref_errors_for_unknown_and_ambiguous(refs: Store) -> None:
    with pytest.raises(st.RefNotFound):
        refs.resolve_round_ref("rw-abcdefgh#3")
    with pytest.raises(st.RefNotFound):
        refs.resolve_round_ref("rw-abcdzzzz#1")
    with pytest.raises(st.RefNotFound):
        refs.resolve_round_ref("rw-zzzz#1")
    with pytest.raises(st.RefAmbiguous):
        refs.resolve_round_ref("rw-abcd#1")


def test_round_number_upper_bound_is_accepted_syntactically(refs: Store) -> None:
    add_round(refs, "rw-abcdzzzz", 999999999, "posted")
    assert refs.resolve_round_ref("rw-abcdz#999999999") == "rw-abcdzzzz#999999999"


# --- private temp files ----------------------------------------------------------------


def test_private_file_is_created_0600_in_a_0700_tmp_dir(root: Path) -> None:
    with Store.open(root):
        pass
    fd, path = st.create_private_file(root, prefix="edit-", suffix=".json")
    try:
        os.write(fd, b"hello")
    finally:
        os.close(fd)
    assert path.parent == root / "tmp" and path.name.startswith("edit-")
    assert path.name.endswith(".json")
    assert mode(path) == 0o600 and mode(root / "tmp") == 0o700
    assert path.read_bytes() == b"hello"


def test_private_file_mode_survives_any_umask(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    old = os.umask(0)
    try:
        fd, path = st.create_private_file(root)
        os.close(fd)
    finally:
        os.umask(old)
    assert mode(path) == 0o600 and mode(root / "tmp") == 0o700


def test_private_file_names_are_unique(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    paths = set()
    for _ in range(20):
        fd, path = st.create_private_file(root)
        os.close(fd)
        paths.add(path)
    assert len(paths) == 20


def test_private_file_never_follows_a_planted_symlink(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root.mkdir(parents=True, mode=0o700)
    tmpdir = root / "tmp"
    tmpdir.mkdir(mode=0o700)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    (tmpdir / "x-fixed").symlink_to(victim)
    names = iter(["fixed", "fixed", "other"])
    monkeypatch.setattr(st.secrets, "token_hex", lambda n: next(names))
    fd, path = st.create_private_file(root, prefix="x-")
    os.write(fd, b"new")
    os.close(fd)
    assert victim.read_text() == "precious"
    assert path.name == "x-other"


def test_private_file_never_reuses_an_existing_file(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "tmp").mkdir(mode=0o700)
    (root / "tmp" / "x-fixed").write_text("mine")
    names = iter(["fixed", "next"])
    monkeypatch.setattr(st.secrets, "token_hex", lambda n: next(names))
    fd, path = st.create_private_file(root, prefix="x-")
    os.close(fd)
    assert (root / "tmp" / "x-fixed").read_text() == "mine"
    assert path.name == "x-next"


def test_private_file_gives_up_after_repeated_collisions(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "tmp").mkdir(mode=0o700)
    (root / "tmp" / "fixed").write_text("mine")
    monkeypatch.setattr(st.secrets, "token_hex", lambda n: "fixed")
    with pytest.raises(st.StoreError):
        st.create_private_file(root)


@pytest.mark.parametrize("bad", ["a/b", "..", "../x", "a\x00", "a b", "é", "a\n", "x" * 65])
def test_private_file_prefix_and_suffix_are_validated(root: Path, bad: str) -> None:
    root.mkdir(parents=True, mode=0o700)
    with pytest.raises(st.StoreInputError):
        st.create_private_file(root, prefix=bad)
    with pytest.raises(st.StoreInputError):
        st.create_private_file(root, suffix=bad)


def test_symlinked_tmp_dir_is_state_unsafe(root: Path, tmp_path: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    real = tmp_path / "real-tmp"
    real.mkdir(mode=0o700)
    (root / "tmp").symlink_to(real)
    with pytest.raises(st.StateUnsafe) as info:
        st.create_private_file(root)
    unsafe("symlink")(info)
    assert list(real.iterdir()) == []


def test_loose_tmp_dir_is_state_unsafe(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "tmp").mkdir()
    (root / "tmp").chmod(0o770)
    with pytest.raises(st.StateUnsafe) as info:
        st.create_private_file(root)
    unsafe("writable_by_others")(info)


def test_unsafe_root_blocks_private_files(root: Path) -> None:
    root.mkdir(parents=True)
    root.chmod(0o777)
    with pytest.raises(st.StateUnsafe):
        st.create_private_file(root)


# --- source-level guards ---------------------------------------------------------------


def test_every_sql_statement_is_a_constant() -> None:
    """No SQL is built from variables: every execute() takes a string constant."""
    source = Path(st.__file__).read_text()
    tree = ast.parse(source)
    seen = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"execute", "executemany"}:
                seen += 1
                first = node.args[0]
                is_const = isinstance(first, ast.Constant) and isinstance(first.value, str)
                is_name = isinstance(first, ast.Name) and first.id.isupper()
                is_stmt = isinstance(first, ast.Name) and first.id == "statement"
                assert is_const or is_name or is_stmt, ast.get_source_segment(source, node)
    assert seen > 10


def test_store_does_not_use_forbidden_modules() -> None:
    tree = ast.parse(Path(st.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Attribute) and node.attr in {"system", "popen"}:
            assert not (isinstance(node.value, ast.Name) and node.value.id == "os"), node.attr
    assert not imported & {"subprocess", "pty", "multiprocessing"}


# --- round 1 review fixes -------------------------------------------------------------------


def snapshot(root: Path) -> dict[str, str]:
    """Every file under ``root`` (sidecars included) with its content hash, plus the listing."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        if p.is_file()
        else "dir"
        for p in sorted(root.rglob("*"))
    }


def make_foreign(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    con = sqlite3.connect(root / "state.db")
    con.execute("CREATE TABLE other (x)")
    con.commit()
    con.close()


def make_garbage(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").write_bytes(b"not sqlite at all " * 20)


def make_newer(root: Path) -> None:
    with Store.open(root):
        pass
    set_user_version(root / "state.db", st.latest_version() + 1)


def make_missing_table(root: Path) -> None:
    with Store.open(root) as store:
        store.conn.execute("DROP TABLE hosts")


def make_missing_index(root: Path) -> None:
    with Store.open(root) as store:
        store.conn.execute("DROP INDEX rounds_one_active")


def make_negative(root: Path) -> None:
    with Store.open(root):
        pass
    set_user_version(root / "state.db", -1)


REFUSED = [
    make_foreign,
    make_garbage,
    make_newer,
    make_missing_table,
    make_missing_index,
    make_negative,
]


@pytest.mark.parametrize("build", REFUSED)
def test_refused_writable_open_changes_nothing(root: Path, build: Callable[[Path], None]) -> None:
    build(root)
    before = snapshot(root)
    with pytest.raises(st.StoreError):
        Store.open(root)
    assert snapshot(root) == before


@pytest.mark.parametrize("build", [make_foreign, make_garbage, make_newer, make_negative])
def test_refused_readonly_open_changes_nothing(root: Path, build: Callable[[Path], None]) -> None:
    build(root)
    before = snapshot(root)
    with pytest.raises(st.StoreError):
        Store.open(root, readonly=True)
    assert snapshot(root) == before


def test_foreign_database_keeps_its_rollback_journal_mode(root: Path) -> None:
    make_foreign(root)
    with pytest.raises(st.StoreCorrupt):
        Store.open(root)
    head = (root / "state.db").read_bytes()[:100]
    assert head[18:20] == b"\x01\x01"  # still rollback mode, not WAL


def test_truncated_database_is_refused_readonly_untouched(root: Path) -> None:
    with Store.open(root):
        pass
    path = root / "state.db"
    path.write_bytes(path.read_bytes()[:50])
    before = snapshot(root)
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root, readonly=True)
    assert info.value.reason == "not_a_database"
    assert snapshot(root) == before


def test_readonly_open_of_empty_is_missing_and_foreign_v0_is_unrecognized(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").touch(mode=0o600)
    with pytest.raises(st.StoreMissing) as info:
        Store.open(root, readonly=True)
    assert (info.value.exit_code, info.value.reason) == (10, "store_missing")
    (root / "state.db").unlink()
    make_foreign_in_place = sqlite3.connect(root / "state.db")
    make_foreign_in_place.execute("CREATE TABLE other (x)")
    make_foreign_in_place.commit()
    make_foreign_in_place.close()
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root, readonly=True)
    assert info.value.reason == "unrecognized_database"


def test_newer_version_is_decided_before_the_migration_lock_is_taken(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(root):
        pass
    newer = st.latest_version() + 2  # newer than the patched-in extra migration
    original = Store._enable_wal

    def bump(conn: sqlite3.Connection) -> None:
        original(conn)
        other = sqlite3.connect(root / "state.db")
        other.execute(f"PRAGMA user_version = {newer}")
        other.commit()
        other.close()

    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, extra_migration("CREATE TABLE x (a)")))
    monkeypatch.setattr(Store, "_enable_wal", staticmethod(bump))
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root)
    unsafe("newer_schema")(info)
    con = sqlite3.connect(root / "state.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == newer
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()
    assert "x" not in names


def test_missing_index_is_a_schema_mismatch(root: Path) -> None:
    make_missing_index(root)
    with pytest.raises(st.StoreCorrupt) as info:
        Store.open(root)
    assert info.value.reason == "schema_mismatch"
    assert "rounds_one_active" in str(info.value)


def test_readonly_refuses_a_group_or_other_writable_db(root: Path) -> None:
    with Store.open(root):
        pass
    for loose in (0o660, 0o602):
        (root / "state.db").chmod(loose)
        with pytest.raises(st.StateUnsafe) as info:
            Store.open(root, readonly=True)
        unsafe("writable_by_others")(info)
        assert mode(root / "state.db") == loose  # a read-only open never changes modes
    (root / "state.db").chmod(0o640)
    with Store.open(root, readonly=True):
        pass


@pytest.mark.parametrize("readonly", [False, True])
def test_db_owned_by_someone_else_is_state_unsafe(
    root: Path, monkeypatch: pytest.MonkeyPatch, readonly: bool
) -> None:
    with Store.open(root):
        pass
    other_uid = os.geteuid() + 1
    monkeypatch.setattr(st, "check_private_dir", lambda path: None)
    monkeypatch.setattr(st.os, "geteuid", lambda: other_uid)
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(root, readonly=readonly)
    unsafe("not_owner")(info)


def test_nofollow_is_used_for_every_file_the_store_creates_or_reads(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open
    seen: list[tuple[str, int]] = []

    def spy(path: object, flags: int, *args: object, **kwargs: object) -> int:
        seen.append((str(path), flags))
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(st.os, "open", spy)
    with Store.open(root):
        pass
    fd, _ = st.create_private_file(root)
    os.close(fd)
    with Store.open(root, readonly=True):
        pass
    db_opens = [f for p, f in seen if p.endswith("state.db")]
    tmp_opens = [f for p, f in seen if "/tmp/" in p]
    assert len(db_opens) >= 3 and tmp_opens
    for flags in db_opens + tmp_opens:
        assert flags & os.O_NOFOLLOW
    created = [f for p, f in seen if p.endswith("state.db") and f & os.O_CREAT]
    assert created and all(f & os.O_EXCL for f in created)


# --- operating-system errors ------------------------------------------------------------------

needs_user = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")


def test_parent_that_is_a_regular_file_is_state_unsafe(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    with pytest.raises(st.StateUnsafe) as info:
        Store.open(blocker / "review-watch")
    unsafe("not_a_directory")(info)
    with pytest.raises(st.StateUnsafe):
        Store.open(blocker / "a" / "b")


def test_prepare_state_dir_maps_a_file_in_the_way(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("x")
    with pytest.raises(st.StateUnsafe):
        st.prepare_state_dir(tmp_path / "f" / "review-watch")


@needs_user
def test_unreadable_root_is_a_clean_error(root: Path) -> None:
    with Store.open(root):
        pass
    root.chmod(0o000)
    try:
        for readonly in (False, True):
            with pytest.raises(st.StoreError) as info:
                Store.open(root, readonly=readonly)
            assert info.value.exit_code == 12
    finally:
        root.chmod(0o700)


@needs_user
def test_mode_000_db_is_tightened_by_a_writable_open(root: Path) -> None:
    with Store.open(root):
        pass
    (root / "state.db").chmod(0o000)
    with Store.open(root) as store:
        assert store.schema_version() == st.latest_version()
    assert mode(root / "state.db") == 0o600


@needs_user
def test_mode_000_db_is_refused_cleanly_by_a_readonly_open(root: Path) -> None:
    with Store.open(root):
        pass
    (root / "state.db").chmod(0o000)
    with pytest.raises(st.StoreError) as info:
        Store.open(root, readonly=True)
    assert info.value.exit_code == 12
    assert mode(root / "state.db") == 0


@pytest.mark.parametrize(
    ("number", "reason"),
    [(errno.ENOSPC, "store_disk_full"), (errno.EROFS, "store_io"), (errno.EIO, "store_io")],
)
def test_io_errors_while_creating_the_db_are_mapped(
    root: Path, monkeypatch: pytest.MonkeyPatch, number: int, reason: str
) -> None:
    real_open = os.open

    def failing(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if str(path).endswith("state.db"):
            raise OSError(number, os.strerror(number))
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(st.os, "open", failing)
    with pytest.raises(st.StoreError) as info:
        Store.open(root)
    assert (info.value.exit_code, info.value.code, info.value.reason) == (12, "failed", reason)
    assert info.value.reason != "store_corrupt"


@pytest.mark.parametrize(
    ("text", "cls", "reason"),
    [
        ("database or disk is full", st.StoreIOError, "store_disk_full"),
        ("disk I/O error", st.StoreIOError, "store_io"),
        ("unable to open database file", st.StoreIOError, "store_io"),
        ("database is locked", st.StoreBusy, "store_busy"),
        ("attempt to write a readonly database", st.StoreReadOnly, "store_read_only"),
    ],
)
def test_operational_errors_are_mapped(text: str, cls: type, reason: str) -> None:
    mapped = st._map_operational(sqlite3.OperationalError(text))
    assert isinstance(mapped, cls)
    assert isinstance(mapped, st.StoreError)
    assert mapped.reason == reason != "store_corrupt"
    assert st._map_operational(sqlite3.OperationalError("no such table: x")) is None


class _FailingConn:
    in_transaction = False

    def __init__(self, error: Exception, *, fail_on: str) -> None:
        self.error = error
        self.fail_on = fail_on

    def execute(self, sql: str, *args: object) -> object:
        if sql.startswith(self.fail_on):
            self.in_transaction = sql.startswith("BEGIN") is False and self.in_transaction
            raise self.error
        if sql.startswith("BEGIN"):
            self.in_transaction = True
        if sql in {"COMMIT", "ROLLBACK"}:
            self.in_transaction = False
        return None


@pytest.mark.parametrize("fail_on", ["BEGIN", "COMMIT"])
def test_transaction_wraps_every_operational_error(db: Store, fail_on: str) -> None:
    db._conn = _FailingConn(sqlite3.OperationalError("database or disk is full"), fail_on=fail_on)  # type: ignore[assignment]
    with pytest.raises(st.StoreIOError) as info:
        with db.transaction():
            pass
    assert info.value.reason == "store_disk_full"
    db._conn = _FailingConn(sqlite3.OperationalError("weird failure"), fail_on=fail_on)  # type: ignore[assignment]
    with pytest.raises(st.StoreIOError) as info:
        with db.transaction():
            pass
    assert info.value.reason == "store_io"
    db._conn = None


# --- host-scoped outbox events and levels ---------------------------------------------------

HOST = "gitlab.example.com"


def test_outbox_accepts_a_host_object(db: Store) -> None:
    first = db.enqueue_outbox(None, "post-attention", {"reason": "poll_failed"}, host=HOST)
    second = db.enqueue_outbox(None, "post-attention", {"reason": "poll_failed"}, host=HOST)
    other = db.enqueue_outbox(None, "post-attention", {}, host="h2.example:8443")
    assert (first, second) == (f"{HOST}-post-attention-1", f"{HOST}-post-attention-2")
    assert other == "h2.example:8443-post-attention-1"
    pending = db.pending_outbox()
    assert [p.event_id for p in pending] == [first, second, other]
    assert (pending[0].item_id, pending[0].round_id, pending[0].object_id) == (None, None, HOST)
    assert pending[0].payload == {"reason": "poll_failed"}
    assert db.mark_outbox_delivered(first) is True
    assert [p.event_id for p in db.pending_outbox()] == [second, other]


def test_host_events_never_appear_as_item_log_events(db: Store) -> None:
    add_item(db)
    db.enqueue_outbox(None, "post-attention", {}, host=HOST)
    assert db.list_events(ITEM) == []


def test_events_item_id_is_nullable_only_for_host_outbox_rows(db: Store) -> None:
    info = {r[1]: r for r in db.conn.execute("PRAGMA table_info(events)")}
    assert info["item_id"][3] == 0  # not NOT NULL
    with pytest.raises(sqlite3.IntegrityError):  # a log event still needs an item
        db.conn.execute(
            "INSERT INTO events (ts, item_id, kind, data) VALUES (?, NULL, 'warning', '{}')",
            (NOW,),
        )


@pytest.mark.parametrize(
    "host", ["", "Gitlab.Example", "a b", "gh/x", "host:99999999", "rw-abcdefgh", None, 5]
)
def test_outbox_host_grammar_is_enforced(db: Store, host: object) -> None:
    with pytest.raises(st.StoreInputError):
        db.enqueue_outbox(None, "post-attention", {}, host=host)  # type: ignore[arg-type]


def test_outbox_host_target_rules(db: Store) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):  # a host with an item
        db.enqueue_outbox(ITEM, "post-attention", {}, host=HOST)
    with pytest.raises(st.StoreInputError):  # neither
        db.enqueue_outbox(None, "post-attention", {})
    with pytest.raises(st.StoreInputError):  # only attention is host-scoped
        db.enqueue_outbox(None, "post-draft", {}, host=HOST)
    with pytest.raises(st.StoreInputError):  # a round needs its item
        db.enqueue_outbox(None, "post-draft", {}, round_id=ROUND1)


def test_host_event_ids_fit_the_hook_schema_pattern(db: Store) -> None:
    import json as jsonlib

    schema = jsonlib.loads(
        (Path(__file__).parent.parent / "schemas/hooks/post-attention.json").read_text()
    )
    pattern = re.compile(schema["properties"]["event_id"]["pattern"])
    event_id = db.enqueue_outbox(None, "post-attention", {}, host=HOST)
    assert pattern.fullmatch(event_id)


def test_event_level_defaults_to_info_and_is_listed(db: Store) -> None:
    add_item(db)
    db.append_event(ITEM, "warning", {"a": 1})
    db.append_event(ITEM, "warning", {"a": 2}, level="warn")
    db.append_event(ITEM, "host_failed", {"a": 3}, level="error")
    db.append_event(ITEM, "poll_cycle", {"a": 4}, level="debug")
    assert [e.level for e in db.list_events(ITEM)] == ["info", "warn", "error", "debug"]
    col = {r[1]: r for r in db.conn.execute("PRAGMA table_info(events)")}["level"]
    assert col[3] == 1 and col[4] == "'info'"


@pytest.mark.parametrize("level", ["", "INFO", "warning", "fatal", None, 3])
def test_event_level_is_validated(db: Store, level: object) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "warning", {}, level=level)  # type: ignore[arg-type]


def test_list_events_returns_the_newest_n_oldest_first(db: Store) -> None:
    add_item(db)
    for i in range(12):
        db.append_event(ITEM, "warning", {"i": i})
    assert [e.data["i"] for e in db.list_events(ITEM, limit=5)] == [7, 8, 9, 10, 11]
    assert [e.data["i"] for e in db.list_events(ITEM, limit=100)] == list(range(12))
    rid = add_round(db)
    for i in range(12, 15):
        db.append_event(ITEM, "round_state", {"i": i}, round_id=rid)
    assert [e.data["i"] for e in db.list_events(ITEM, round_n=1, limit=2)] == [13, 14]


# --- round columns ----------------------------------------------------------------------------

DOCUMENTED_ROUND_COLUMNS = {
    "id", "item_id", "n", "state", "queue_reason", "head_sha", "base_ref", "tier",
    "tier_reasons", "run_id", "run_ids", "phase", "attempt", "session_launched", "job_id",
    "draft_id", "revision", "edited", "reanchored", "stale_reason", "stale_head_sha",
    "stale_since", "escalated_since", "escalation_kind", "escalations", "launch_override",
    "limit_exempt", "not_before", "last_failure", "failure", "meta", "post_intent",
    "post_error", "post_unconfirmed", "hook_decision_ids", "reject_reason", "closed_reason",
    "created_at", "updated_at", "drafted_at", "posted_at", "rev", "trigger", "gate_records",
    "post_result",
}  # fmt: skip


def test_rounds_has_every_documented_field_as_a_column(db: Store) -> None:
    have = {r[1] for r in db.conn.execute("PRAGMA table_info(rounds)")}
    assert DOCUMENTED_ROUND_COLUMNS <= have


def test_new_round_columns_are_nullable_and_round_trip(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.conn.execute(
        "UPDATE rounds SET meta = ?, draft_id = 'd1', stale_head_sha = 'abc', stale_since = ?,"
        " escalated_since = ?, reject_reason = 'nope', base_ref = 'main', hook_decision_ids = '[]'"
        " WHERE id = ?",
        ('{"verdict": "approve"}', NOW, NOW, rid),
    )
    row = db.conn.execute(
        "SELECT meta, draft_id, stale_head_sha, stale_since, escalated_since, reject_reason,"
        " base_ref FROM rounds WHERE id = ?",
        (rid,),
    ).fetchone()
    assert row == ('{"verdict": "approve"}', "d1", "abc", NOW, NOW, "nope", "main")


# --- timestamps, integers, API holes ------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "2026-13-45T99:99:99.000000Z",
        "2026-02-30T00:00:00.000000Z",
        "2026-01-01T24:00:00.000000Z",
        "2026-01-01T00:00:60.000000Z",
        "2026-00-01T00:00:00.000000Z",
    ],
)
def test_timestamps_must_be_real_moments(db: Store, bad: str) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "warning", {}, ts=bad)
    with pytest.raises(st.StoreInputError):
        db.enqueue_outbox(ITEM, "post-attention", {}, ts=bad)
    with pytest.raises(st.StoreInputError):
        db.mark_outbox_delivered("x-post-draft-1", ts=bad)
    rid = add_round(db)
    with pytest.raises(st.StoreInputError):
        db.add_revision(rid, "draft", b"{}", created_at=bad)


def test_injected_clock_output_is_validated(root: Path) -> None:
    with pytest.raises(st.StoreInputError):
        Store.open(root, clock=lambda: "2026-13-45T99:99:99.000000Z")
    root2 = root.parent / "second"
    with Store.open(root2, clock=lambda: NOW) as store:
        add_item(store)
        store._clock = lambda: "yesterday"
        with pytest.raises(st.StoreInputError):
            store.append_event(ITEM, "warning", {})


def test_get_revision_bounds_the_number(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    for bad in (2**70, 2**63, 2**31, 0, -1, True, "1", 1.0):
        with pytest.raises(st.StoreInputError):
            db.get_revision(rid, bad)  # type: ignore[arg-type]
    with pytest.raises(st.RefNotFound):
        db.get_revision(rid, 51)


@pytest.mark.parametrize("bad", ["abc", 1.5, -5])
@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("rounds", "rev"),
        ("rounds", "attempt"),
        ("rounds", "escalations"),
        ("items", "not_found_count"),
        ("hosts", "consecutive_failures"),
        ("runs", "attempt"),
        ("leases", "holder_pid"),
    ],
)
def test_counters_must_be_non_negative_integers(
    db: Store, table: str, column: str, bad: object
) -> None:
    add_item(db)
    rid = add_round(db)
    db.conn.execute("INSERT INTO hosts (host, updated_at) VALUES ('h.example', ?)", (NOW,))
    db.conn.execute(
        "INSERT INTO runs VALUES (?, 'rr-aaaaaaaa', 1, 'running', ?, ?)", (rid, NOW, NOW)
    )
    db.conn.execute("INSERT INTO leases VALUES ('poll', 1, 's', 't', ?, ?, ?)", (NOW, NOW, NOW))
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(f"UPDATE {table} SET {column} = ?", (bad,))
    db.conn.execute(f"UPDATE {table} SET {column} = 3")


@pytest.mark.parametrize("bad", ["abc", 1.5, -5, 0, 1000000000])
def test_round_number_and_tier_are_constrained_integers(db: Store, bad: object) -> None:
    add_item(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at)"
            " VALUES (?, ?, ?, 'queued', ?, ?)",
            (f"{ITEM}#{bad}", ITEM, bad, NOW, NOW),
        )
    rid = add_round(db)
    for value in ("abc", 1.5, -5, 4):
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute("UPDATE rounds SET tier = ? WHERE id = ?", (value, rid))
    db.conn.execute("UPDATE rounds SET tier = 3 WHERE id = ?", (rid,))


def test_outbox_seq_and_revision_numbers_are_constrained(db: Store) -> None:
    add_item(db)
    rid = add_round(db)
    db.add_revision(rid, "draft", b"{}")
    for bad in ("abc", 1.5, -5):
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute("UPDATE revisions SET size = ?", (bad,))
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute(
                "INSERT INTO events (ts, item_id, kind, data, hook, object_id, seq, event_id)"
                " VALUES (?, ?, 'post-draft', '{}', 'post-draft', ?, ?, 'e1')",
                (NOW, ITEM, ITEM, bad),
            )


def test_data_must_be_a_real_dict_not_any_mapping(db: Store) -> None:
    add_item(db)
    with pytest.raises(st.StoreInputError):
        db.append_event(ITEM, "warning", MappingProxyType({"a": 1}))  # type: ignore[arg-type]
    with pytest.raises(st.StoreInputError):
        db.enqueue_outbox(ITEM, "post-attention", MappingProxyType({"a": 1}))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["", b"", 5, []])
def test_empty_or_odd_roots_are_rejected(bad: object) -> None:
    with pytest.raises(st.StoreInputError):
        Store.open(bad)  # type: ignore[arg-type]


def test_a_missing_root_argument_still_uses_the_default(isolated_home: Path) -> None:
    with Store.open(None) as store:
        assert store.root == isolated_home / ".local/state/review-watch"


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), -1, 10**12, None, "5", True, 2.5, 3_600_001]
)
def test_busy_timeout_is_a_bounded_int(root: Path, bad: object) -> None:
    with pytest.raises(st.StoreInputError):
        Store.open(root, busy_timeout_ms=bad)  # type: ignore[arg-type]
    assert not root.exists()


def test_busy_timeout_zero_and_max_are_accepted(root: Path) -> None:
    with Store.open(root, busy_timeout_ms=0):
        pass
    with Store.open(root, busy_timeout_ms=3_600_000):
        pass


# --- real concurrency ------------------------------------------------------------------

_WORKER = """
import sys
from review_watch.store import Store
root, role = sys.argv[1], sys.argv[2]
count = int(sys.argv[3]) if len(sys.argv) > 3 else 0
item = "rw-abcdefgh"
if role == "open":
    with Store.open(root) as s:
        print(s.schema_version())
elif role == "events":
    with Store.open(root) as s:
        for i in range(count):
            s.append_event(item, "warning", {"i": i})
elif role == "outbox":
    with Store.open(root) as s:
        for i in range(count):
            print(s.enqueue_outbox(item, "post-attention", {"i": i}))
elif role == "revisions":
    from review_watch.store import RevisionLimit
    refused = 0
    with Store.open(root) as s:
        for i in range(count):
            try:
                s.add_revision("rw-abcdefgh#1", "edit", b"{}", author="human:w")
            except RevisionLimit:
                refused += 1
    print(refused)
"""


def run_workers(root: Path, role: str, count: int, procs: int) -> list[str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": os.environ["HOME"],
        "LC_ALL": "C",
        "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
    }
    children = [
        subprocess.Popen(
            [sys.executable, "-I", "-c", _WORKER, str(root), role, str(count)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
        )
        for _ in range(procs)
    ]
    outputs: list[str] = []
    try:
        for child in children:
            out, err = child.communicate(timeout=120)
            assert child.returncode == 0, f"worker exited {child.returncode}; stderr:\n{err}"
            outputs.append(out)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()  # only the exact children this test started
                child.wait()
    return outputs


def test_migration_committed_between_the_reads_is_not_foreign(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root.mkdir(parents=True, mode=0o700)
    seed = sqlite3.connect(root / "state.db")
    seed.execute("PRAGMA journal_mode=wal")  # readers do not block the other process's commit
    seed.close()
    original = st._has_user_tables
    fired = []

    def other_process_migrates(conn: sqlite3.Connection) -> bool:
        if not fired:
            fired.append(True)
            Store.open(root).close()
        return original(conn)

    monkeypatch.setattr(st, "_has_user_tables", other_process_migrates)
    with Store.open(root) as store:
        assert store.integrity_check() == []
    assert fired


def test_concurrent_first_opens_migrate_once(root: Path) -> None:
    outputs = run_workers(root, "open", 0, 6)
    assert all(o.strip() == str(st.latest_version()) for o in outputs)
    with Store.open(root) as store:
        rows = store.conn.execute("SELECT version FROM schema_migrations ORDER BY 1").fetchall()
        assert [r[0] for r in rows] == list(range(1, st.latest_version() + 1))
        assert store.integrity_check() == []


def test_concurrent_event_writers_lose_nothing(root: Path) -> None:
    with Store.open(root) as store:
        add_item(store)
    run_workers(root, "events", 25, 4)
    with Store.open(root) as store:
        events = store.list_events(ITEM, limit=st.MAX_LIST_LIMIT)
        assert len(events) == 100
        assert sorted(e.data["i"] for e in events) == sorted(list(range(25)) * 4)


def test_concurrent_outbox_counters_are_unique_and_gapless(root: Path) -> None:
    with Store.open(root) as store:
        add_item(store)
    outputs = run_workers(root, "outbox", 10, 4)
    ids = [line for o in outputs for line in o.split()]
    assert sorted(ids) == sorted(f"{ITEM}-post-attention-{n}" for n in range(1, 41))


def test_concurrent_revision_limit_holds_across_processes(root: Path) -> None:
    with Store.open(root) as store:
        add_item(store)
        rid = add_round(store)
        store.add_revision(rid, "draft", b"{}")
    outputs = run_workers(root, "revisions", 30, 2)
    assert sum(int(o) for o in outputs) == 60 - 49
    with Store.open(root) as store:
        assert [r.n for r in store.list_revisions(ROUND1)] == list(range(1, 51))


def test_reader_sees_committed_rows_while_a_writer_holds_the_lock(root: Path) -> None:
    with Store.open(root) as writer:
        add_item(writer)
        with Store.open(root, readonly=True) as reader:
            with writer.transaction():
                add_item(writer, ITEM2)
                assert reader.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 1
            assert reader.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 2


def test_a_second_writer_gets_a_precise_busy_error(root: Path) -> None:
    with Store.open(root, busy_timeout_ms=50) as one, Store.open(root, busy_timeout_ms=50) as two:
        add_item(one)
        with one.transaction():
            add_item(one, ITEM2)
            with pytest.raises(st.StoreBusy) as info:
                with two.transaction():
                    pass
        assert info.value.reason == "store_busy"
        assert not two.conn.in_transaction


# --- the write-capable open that never creates or migrates (nudge, #41) ------------------


def test_existing_open_of_a_missing_state_dir_is_store_missing_and_creates_nothing(
    root: Path,
) -> None:
    with pytest.raises(st.StoreMissing) as info:
        Store.open(root, existing=True)
    assert (info.value.exit_code, info.value.reason) == (10, "store_missing")
    assert not root.exists()


def test_existing_open_of_a_missing_db_file_creates_no_file(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    with pytest.raises(st.StoreMissing):
        Store.open(root, existing=True)
    assert list(root.iterdir()) == []


def test_existing_open_of_an_empty_db_file_is_store_missing_and_leaves_it_empty(
    root: Path,
) -> None:
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").touch(mode=0o600)
    with pytest.raises(st.StoreMissing):
        Store.open(root, existing=True)
    assert (root / "state.db").stat().st_size == 0


def test_existing_open_of_an_older_store_is_store_outdated_and_not_migrated(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(root):
        pass
    new = extra_migration("CREATE TABLE extra (a TEXT)")
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, new))
    with pytest.raises(st.StoreOutdated) as info:
        Store.open(root, existing=True)
    assert (info.value.exit_code, info.value.reason) == (12, "store_outdated")
    con = sqlite3.connect(root / "state.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == new.version - 1
    con.close()


def test_existing_open_of_a_current_store_can_write(root: Path) -> None:
    with Store.open(root):
        pass
    with Store.open(root, existing=True) as store:
        assert store.readonly is False
        with store.transaction():
            store.conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('k', 'v', ?)", (NOW,)
            )
    with Store.open(root, readonly=True) as reader:
        assert reader.conn.execute("SELECT value FROM meta WHERE key = 'k'").fetchone() == ("v",)


@pytest.mark.parametrize("build", [make_foreign, make_garbage, make_newer, make_negative])
def test_refused_existing_open_changes_nothing(root: Path, build: Callable[[Path], None]) -> None:
    build(root)
    before = snapshot(root)
    with pytest.raises(st.StoreError):
        Store.open(root, existing=True)
    assert snapshot(root) == before


def test_existing_open_refuses_a_group_writable_db_without_tightening_it(root: Path) -> None:
    with Store.open(root):
        pass
    (root / "state.db").chmod(0o660)
    with pytest.raises(st.StateUnsafe):
        Store.open(root, existing=True)
    assert mode(root / "state.db") == 0o660


@needs_user
def test_existing_open_refuses_an_unwritable_db_and_creates_no_sidecar(root: Path) -> None:
    with Store.open(root):
        pass
    db = root / "state.db"
    for sidecar in ("state.db-wal", "state.db-shm"):
        (root / sidecar).unlink(missing_ok=True)
    db.chmod(0o400)
    try:
        with pytest.raises(st.StoreReadOnly) as info:
            Store.open(root, existing=True)
        assert (info.value.exit_code, info.value.reason) == (12, "store_read_only")
        assert not (root / "state.db-wal").exists() and not (root / "state.db-shm").exists()
    finally:
        db.chmod(0o600)
    with Store.open(root, existing=True) as store:
        assert store.readonly is False


def test_existing_and_readonly_together_is_an_input_error(root: Path) -> None:
    with pytest.raises(st.StoreInputError):
        Store.open(root, readonly=True, existing=True)
