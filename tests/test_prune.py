"""``prune`` and ``export`` (#35): retention, protections, the log rewrite, tmp/ and the output."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import prune as prune_mod
from review_watch.audit import AuditWriter
from review_watch.audit import check_record as check_audit_record
from review_watch.export import check_log_record, parse_since
from review_watch.hooks import outbox_meta_key
from review_watch.leases import Leases
from review_watch.log import LogWriter, read_log
from review_watch.store import Store, format_utc, state_dir
from tests.faketools import Toolbox
from tests.pollharness import Cli, add_item, add_round, write_config
from tests.schema_helpers import assert_valid
from tests.test_poll_cycle import World

NOW = datetime.now(UTC)


def ago(days: float) -> str:
    return format_utc(NOW - timedelta(days=days))


OLD = ago(400)


@pytest.fixture
def rw(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Cli:
    return Cli(capsys, write_config(tmp_path / "config.yaml", ["github.com"]))


def run(rw: Cli, *argv: str) -> dict[str, Any]:
    Store.open().close()  # a real prune never creates the store
    code, doc = rw.json("prune", *argv)
    assert code == 0, doc
    assert_valid(doc, "cli/prune")
    return doc  # type: ignore[no-any-return]


def old_item(conn: sqlite3.Connection, n: int, state: str, rstate: str | None, **kw: Any) -> str:
    stamp = kw.pop("stamp", OLD)
    iid = add_item(conn, n, state=state, updated_at=stamp, **kw)
    if rstate:
        add_round(conn, iid, 1, state=rstate, updated_at=stamp)
    return iid


def result_of(doc: dict[str, Any], iid: str) -> tuple[str, str | None] | None:
    for r in doc["results"]:
        if r["item"] == iid:
            return r["result"], r["reason"]
    return None


def count(sql: str, *args: Any) -> int:
    with Store.open() as store:
        return int(store.conn.execute(sql, args).fetchone()[0])


def set_cursor(store: Store, value: int) -> None:
    store.conn.execute(
        "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
        ("log_event_cursor", json.dumps(value), OLD),
    )


def event(store: Store, iid: str, ts: str, rid: str | None = None, kind: str = "item_state") -> int:
    return store.append_event(iid, kind, {"item": iid}, round_id=rid, ts=ts)


def outbox(
    conn: sqlite3.Connection, iid: str, seq: int, delivered: str | None, eid: str | None = None
) -> str:
    eid = eid or f"ev-{iid}-{seq}"
    conn.execute(
        "INSERT INTO events (ts, item_id, kind, data, hook, object_id, seq, event_id, delivered_at)"
        " VALUES (?, ?, 'x', '{}', 'post-attention', ?, ?, ?, ?)",
        (OLD, iid, iid, seq, eid, delivered),
    )
    return eid


# --- acceptance: an item of an open PR survives -------------------------------------------


def test_rejected_item_of_open_pr_survives_prune_older_than_zero(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "rejected", "rejected")
        store.add_revision(f"{iid}#1", "draft", b'{"a": 1}')
        store.add_revision(f"{iid}#1", "edit", b'{"a": 2}', author="human:me")
        opened = old_item(store.conn, 2, "open", "drafted")
        store.add_revision(f"{opened}#1", "draft", b"{}")
    doc = run(rw, "--older-than", "0")
    assert result_of(doc, iid) == ("trimmed", None)
    assert result_of(doc, opened) is None
    assert "older_than_clamped" in doc["warnings"]
    assert count("SELECT count(*) FROM items WHERE id = ?", iid) == 1
    assert count("SELECT count(*) FROM rounds WHERE item_id = ?", iid) == 1
    # blobs gone, the hash records stay; the open item's draft is untouched
    assert (
        count("SELECT count(*) FROM revisions WHERE round_id = ? AND blob IS NULL", iid + "#1") == 2
    )
    assert (
        count(
            "SELECT count(*) FROM revisions WHERE round_id = ? AND blob IS NOT NULL", opened + "#1"
        )
        == 1
    )
    again = run(rw, "--older-than", "0")
    assert result_of(again, iid) is None  # idempotent


def test_polls_after_prune_start_no_new_round_for_the_rejected_item(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World(tmp_path, fake_tools, capsys)
    world.poll()
    world.finish_run()
    world.poll()
    (rnd,) = world.rounds()
    with Store.open() as store:
        store.conn.execute(
            "UPDATE rounds SET state = 'rejected', updated_at = ? WHERE id = ?", (OLD, rnd["id"])
        )
        store.conn.execute(
            "UPDATE items SET state = 'rejected', updated_at = ? WHERE id = ?",
            (OLD, rnd["item_id"]),
        )
    code, doc = world.rw.json("prune", "--older-than", "0")
    assert code == 0, doc
    assert result_of(doc, rnd["item_id"]) in (("trimmed", None), None)
    world.poll()
    world.poll()
    (after,) = world.rounds()
    assert after["id"] == rnd["id"]
    assert world.row("SELECT state FROM items WHERE id = ?", rnd["item_id"])[0] == "rejected"


def test_posted_and_skipped_items_are_trimmed_not_deleted(rw: Cli) -> None:
    with Store.open() as store:
        posted = old_item(store.conn, 1, "posted", "posted")
        store.add_revision(f"{posted}#1", "draft", b"{}")
        skipped = old_item(store.conn, 2, "skipped", None, skip_reason="bot")
    doc = run(rw)
    assert result_of(doc, posted) == ("trimmed", None)
    assert result_of(doc, skipped) is None
    assert count("SELECT count(*) FROM items") == 2


# --- closed items ------------------------------------------------------------------------


def test_old_closed_item_is_deleted_with_its_children(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
        store.add_revision(f"{iid}#1", "draft", b"{}")
        eid = event(store, iid, OLD, f"{iid}#1")
        outbox(store.conn, iid, 1, OLD)
        set_cursor(store, eid)
        store.conn.execute("INSERT INTO prs (pr_id, updated_at) VALUES ('PR_1', ?)", (OLD,))
        store.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES (?, '{}', ?)", (f"veto:{iid}", OLD)
        )
        other = old_item(store.conn, 2, "open", "drafted")
    doc = run(rw)
    assert result_of(doc, iid) == ("deleted", None)
    assert count("SELECT count(*) FROM items WHERE id = ?", iid) == 0
    assert count("SELECT count(*) FROM rounds WHERE item_id = ?", iid) == 0
    assert count("SELECT count(*) FROM revisions WHERE round_id LIKE ?", iid + "%") == 0
    assert count("SELECT count(*) FROM events WHERE item_id = ?", iid) == 0
    assert count("SELECT count(*) FROM prs WHERE pr_id = 'PR_1'") == 0
    assert count("SELECT count(*) FROM meta WHERE key = ?", f"veto:{iid}") == 0
    assert count("SELECT count(*) FROM items WHERE id = ?", other) == 1
    # the cursor row other steps need survives
    assert count("SELECT count(*) FROM meta WHERE key = 'log_event_cursor'") == 1


def test_recent_closed_item_survives_and_clamp_warns(rw: Cli) -> None:
    with Store.open() as store:
        recent = old_item(store.conn, 1, "closed", "closed", stamp=ago(1))
        mid = old_item(store.conn, 2, "closed", "closed", stamp=ago(10))
    doc = run(rw, "--older-than", "0")
    assert result_of(doc, recent) is None
    assert result_of(doc, mid) == ("deleted", None)
    assert doc["warnings"] == ["older_than_clamped"]
    assert doc["older_than"] == "0"


def test_item_last_change_is_the_later_of_item_and_round(rw: Cli) -> None:
    with Store.open() as store:
        iid = add_item(store.conn, 1, state="closed", updated_at=OLD)
        add_round(store.conn, iid, 1, state="closed", updated_at=ago(1))
    assert result_of(run(rw), iid) is None


def test_dry_run_changes_nothing(rw: Cli, tmp_path: Path) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
        kept = old_item(store.conn, 2, "rejected", "rejected")
        store.add_revision(f"{kept}#1", "draft", b"{}")
    LogWriter().write(
        "item_state", item=iid, pr="github.com/a/b#1", to="closed", reason="x", **{"from": "open"}
    )
    audit_before = state_dir() / "audit.jsonl"
    (state_dir() / "tmp").mkdir(mode=0o700, exist_ok=True)
    old_file = state_dir() / "tmp" / "stale.txt"
    old_file.write_text("x")
    os.utime(old_file, (1, 1))
    before = (state_dir() / "log.jsonl").read_bytes()
    doc = run(rw, "--dry-run")
    assert doc["dry_run"] is True
    assert result_of(doc, iid) == ("would_delete", None)
    assert result_of(doc, kept) == ("would_trim", None)
    assert count("SELECT count(*) FROM items") == 2
    assert count("SELECT count(*) FROM revisions WHERE blob IS NOT NULL") == 1
    assert old_file.exists()
    assert (state_dir() / "log.jsonl").read_bytes() == before
    assert not audit_before.exists()


# --- blockers ----------------------------------------------------------------------------


def one_closed(rw: Cli, setup: Any) -> tuple[str, dict[str, Any]]:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
        setup(store, iid)
    return iid, run(rw)


def test_undelivered_outbox_blocks_deletion(rw: Cli) -> None:
    iid, doc = one_closed(rw, lambda s, i: outbox(s.conn, i, 1, None))
    assert result_of(doc, iid) == ("skipped", "undelivered_events")
    assert count("SELECT count(*) FROM items") == 1


def test_undelivered_outbox_of_a_round_object_blocks_deletion(rw: Cli) -> None:
    def setup(s: Store, i: str) -> None:
        s.conn.execute(
            "INSERT INTO events (ts, kind, data, hook, object_id, seq, event_id)"
            " VALUES (?, 'x', '{}', 'post-draft', ?, 1, 'ev-r')",
            (OLD, i + "#1"),
        )

    iid, doc = one_closed(rw, setup)
    assert result_of(doc, iid) == ("skipped", "undelivered_events")


def test_unsynced_events_block_deletion(rw: Cli) -> None:
    def setup(s: Store, i: str) -> None:
        set_cursor(s, event(s, i, OLD) - 1)

    iid, doc = one_closed(rw, setup)
    assert result_of(doc, iid) == ("skipped", "log_not_synced")


def test_missing_cursor_blocks_deletion_of_an_item_with_events(rw: Cli) -> None:
    iid, doc = one_closed(rw, lambda s, i: event(s, i, OLD))
    assert result_of(doc, iid) == ("skipped", "log_not_synced")


@pytest.mark.parametrize("key", ["closure_cancel_pending", "launch_cancel_pending"])
def test_pending_cancel_blocks_deletion(rw: Cli, key: str) -> None:
    def setup(s: Store, i: str) -> None:
        s.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
            (key, json.dumps({i + "#1": "x"}), OLD),
        )

    iid, doc = one_closed(rw, setup)
    assert result_of(doc, iid) == ("skipped", "cancel_pending")


def test_damaged_cancel_list_blocks_every_deletion(rw: Cli) -> None:
    def setup(s: Store, i: str) -> None:
        s.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('launch_cancel_pending', '[1', ?)",
            (OLD,),
        )

    iid, doc = one_closed(rw, setup)
    assert result_of(doc, iid) == ("skipped", "meta_damaged")


def test_round_in_flight_blocks_deletion(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "running")
    assert result_of(run(rw), iid) == ("skipped", "round_in_flight")


def test_live_poll_lease_blocks_deletion(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
        lease = Leases(store).acquire("poll")
        doc = None
        try:
            doc = run(rw)
        finally:
            Leases(store).release(lease)
    assert doc is not None
    assert result_of(doc, iid) == ("skipped", "poll_running")


def test_live_round_lease_blocks_deletion(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
        lease = Leases(store).acquire(f"round:{iid}#1")
        try:
            doc = run(rw)
        finally:
            Leases(store).release(lease)
    assert result_of(doc, iid) == ("skipped", "round_leased")


# --- events and meta ---------------------------------------------------------------------


def test_events_keep_outbox_rows_the_newest_row_and_uncopied_rows(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "rejected", "rejected")
        a = event(store, iid, ago(300))
        b = event(store, iid, ago(299))
        newest = event(store, iid, ago(298))
        recent = event(store, iid, ago(1))
        outbox(store.conn, iid, 1, OLD)
        live = old_item(store.conn, 2, "open", "drafted")
        o = event(store, live, ago(300))
        set_cursor(store, newest)
    run(rw)
    left = {
        r[0]
        for r in sqlite3.connect(state_dir() / "state.db").execute(
            "SELECT id FROM events WHERE hook IS NULL"
        )
    }
    assert a not in left and b not in left and newest not in left
    assert {recent, o} <= left  # the newest row, an uncopied row and a live item's rows stay
    assert count("SELECT count(*) FROM events WHERE hook IS NOT NULL") == 1


def test_events_not_pruned_without_a_cursor(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "rejected", "rejected")
        event(store, iid, ago(300))
        event(store, iid, ago(299))
    run(rw)
    assert count("SELECT count(*) FROM events") == 2


def test_events_younger_than_two_days_survive_a_zero_override(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "rejected", "rejected")
        first = event(store, iid, ago(1.5))
        event(store, iid, ago(1))
        set_cursor(store, first + 1)
    doc = run(rw, "--older-than", "0")
    assert "older_than_clamped" in doc["warnings"]
    assert count("SELECT count(*) FROM events") == 2


def test_orphan_ob_and_veto_rows_are_removed(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "open", "drafted")
        eid = outbox(store.conn, iid, 1, None)
        put = "INSERT INTO meta (key, value, updated_at) VALUES (?, '{}', ?)"
        store.conn.execute(put, (outbox_meta_key(eid), OLD))
        store.conn.execute(put, (outbox_meta_key("gone-event"), OLD))
        store.conn.execute(put, (f"veto:{iid}", OLD))
        store.conn.execute(put, ("veto:rw-aaaaaaaa", OLD))
    run(rw)
    keys = {r[0] for r in sqlite3.connect(state_dir() / "state.db").execute("SELECT key FROM meta")}
    assert outbox_meta_key(eid) in keys and f"veto:{iid}" in keys
    assert outbox_meta_key("gone-event") not in keys and "veto:rw-aaaaaaaa" not in keys


# --- log.jsonl and audit.jsonl -----------------------------------------------------------


def write_raw(lines: list[str]) -> None:
    path = state_dir() / "log.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(("".join(line + "\n" for line in lines)).encode())
    path.chmod(0o600)


def rec(ts: str, item: str | None = None, **kw: Any) -> str:
    if item is None:
        body = {
            "ts": ts,
            "level": "info",
            "event": "poll_cycle",
            "started_at": ts,
            "finished_at": ts,
            "already_running": False,
        }
    else:
        body = {
            "ts": ts,
            "level": "info",
            "event": "item_state",
            "item": item,
            "pr": "github.com/a/b#1",
            "from": "open",
            "to": "closed",
            "reason": "x",
        }
    body.update(kw)
    return json.dumps(body)


def test_log_records_of_terminal_items_drop_open_ones_stay(rw: Cli) -> None:
    with Store.open() as store:
        done = old_item(store.conn, 1, "rejected", "rejected")
        live = old_item(store.conn, 2, "open", "drafted")
    gone = "rw-zzzzzzzz"
    round_rec = json.dumps(
        {
            "ts": OLD,
            "level": "info",
            "event": "round_state",
            "round": f"{done}#1",
            "from": "queued",
            "to": "running",
            "reason": "x",
        }
    )
    lines = [
        rec(OLD, done),
        rec(OLD, live),
        rec(OLD, gone),
        rec(OLD),
        round_rec,
        rec(ago(1), done),
        "garbage",
        '{"level": "info"}',
        rec("not-a-time", done),
        json.dumps({"ts": OLD, "item": 5}),
    ]
    write_raw(lines)
    run(rw)
    kept = (state_dir() / "log.jsonl").read_text().splitlines()
    assert kept == [lines[1], lines[5], lines[6], lines[7], lines[8], lines[9]]


def test_log_clamp_keeps_records_under_two_days(rw: Cli) -> None:
    with Store.open() as store:
        done = old_item(store.conn, 1, "rejected", "rejected")
    write_raw([rec(ago(1.5), done), rec(ago(3), done)])
    doc = run(rw, "--older-than", "0")
    assert "older_than_clamped" in doc["warnings"]
    assert len((state_dir() / "log.jsonl").read_text().splitlines()) == 1


def test_config_retention_log_below_two_days_is_clamped(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    cfg = write_config(tmp_path / "c.yaml", ["github.com"], "retention: {log: 1h}\n")
    with Store.open() as store:
        done = old_item(store.conn, 1, "rejected", "rejected")
    write_raw([rec(ago(1), done)])
    code, doc = Cli(capsys, cfg).json("prune")
    assert code == 0
    assert doc["warnings"] == ["retention_log_clamped"]
    assert len((state_dir() / "log.jsonl").read_text().splitlines()) == 1


def test_prune_leaves_audit_untouched(rw: Cli) -> None:
    audit = AuditWriter()
    pair = audit.attempt(
        action="reject", actor="human:me", target="github.com/a/b#1", decision_id=None, inputs={}
    )
    pair.finish({"status": "ok"})
    path = state_dir() / "audit.jsonl"
    os.utime(path, (1, 1))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stat = path.stat()
    run(rw, "--older-than", "0")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert path.stat().st_ino == stat.st_ino and path.stat().st_mtime == stat.st_mtime


def test_concurrent_appends_during_prune_lose_nothing(rw: Cli) -> None:
    with Store.open() as store:
        done = old_item(store.conn, 1, "rejected", "rejected")
    write_raw([rec(OLD, done) for _ in range(3000)])
    writer = LogWriter(lock_timeout=30)
    stop = threading.Event()
    written: list[str] = []

    def append() -> None:
        n = 0
        while not stop.is_set() and n < 400:
            writer.write("warning", code="c" + str(n))
            written.append("c" + str(n))
            n += 1

    thread = threading.Thread(target=append)
    thread.start()
    try:
        for _ in range(3):
            run(rw)
    finally:
        stop.set()
        thread.join(30)
    codes = [r.get("code") for r in read_log().records if r.get("event") == "warning"]
    assert codes == written
    assert not any(r.get("item") == done for r in read_log().records)


def test_droppable_is_total_on_hostile_records() -> None:
    live = {"rw-aaaaaaaa"}
    for hostile in (
        None,
        5,
        [],
        "x",
        {"ts": None},
        {"ts": OLD, "item": ["x"]},
        {"ts": OLD, "round": "rw-aaaaaaaa#1x"},
        {"ts": OLD, "item": "rw-aaaaaaaa"},
    ):
        assert not prune_mod.droppable(hostile, ago(10), live)


# --- tmp/ --------------------------------------------------------------------------------


def test_tmp_files_old_or_of_a_quiet_item_are_removed(rw: Cli, tmp_path: Path) -> None:
    with Store.open() as store:
        quiet = old_item(store.conn, 1, "rejected", "rejected", stamp=ago(1))
        live = old_item(store.conn, 2, "open", "drafted", stamp=ago(1))
    tmp = state_dir() / "tmp"
    tmp.mkdir(mode=0o700, exist_ok=True)
    names = {
        "old.txt": 1.0,
        f"edit-{quiet}-1.json": None,
        f"edit-{live}-1.json": None,
        "fresh.txt": None,
        f"edit-{quiet}-{live}.json": None,
    }
    for name, mtime in names.items():
        (tmp / name).write_text("x")
        if mtime:
            os.utime(tmp / name, (mtime, mtime))
    target = tmp_path / "victim"
    target.write_text("keep")
    os.symlink(target, tmp / "link")
    os.utime(tmp / "link", (1, 1), follow_symlinks=False)
    (tmp / "dir").mkdir()
    run(rw)
    left = {p.name for p in tmp.iterdir()}
    assert left == {f"edit-{live}-1.json", "fresh.txt", f"edit-{quiet}-{live}.json", "link", "dir"}
    assert target.read_text() == "keep"


def test_symlinked_tmp_is_refused(rw: Cli, tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    (real / "old.txt").write_text("x")
    os.utime(real / "old.txt", (1, 1))
    Store.open().close()
    os.symlink(real, state_dir() / "tmp")
    code, _ = rw.json("prune")
    assert code == 12
    assert (real / "old.txt").exists()


# --- usage -------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "5", "-1d", "1.5d", "99999999999d", "1w", "d"])
def test_bad_older_than_is_usage(rw: Cli, bad: str) -> None:
    code, doc = rw.json("prune", "--older-than", bad)
    assert code == 2
    assert_valid(doc, "cli/error")


def test_human_output_lists_results(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
    code, out, _ = rw("prune", "--dry-run")
    assert code == 0
    assert f"would_delete {iid}" in out


# --- export ------------------------------------------------------------------------------


def make_audit(n: int = 2) -> None:
    audit = AuditWriter()
    for i in range(n):
        pair = audit.attempt(
            action="reject",
            actor="human:me",
            target=f"github.com/a/b#{i + 1}",
            decision_id=["d1"],
            inputs={"round": f"rw-aaaaaaaa#{i + 1}"},
        )
        pair.finish({"status": "ok", "exit_code": 0})


def test_export_audit_lines_and_array_are_valid(rw: Cli) -> None:
    make_audit()
    code, out, _ = rw("export")
    assert code == 0
    lines = out.splitlines()
    assert len(lines) == 4
    for line in lines:
        assert_valid(json.loads(line), "cli/export")
    code, doc = rw.json("export")
    assert code == 0 and len(doc) == 4
    assert_valid(doc, "cli/export")


def test_export_log_and_drops_invalid_lines(rw: Cli) -> None:
    good = rec(ago(1), "rw-aaaaaaaa")
    extra = json.loads(good)
    extra["secret"] = "token"
    write_raw(
        [
            good,
            json.dumps(extra),
            "garbage",
            json.dumps({"ts": OLD, "level": "info", "event": "nope"}),
            json.dumps({**json.loads(good), "reason": "bad\x1b[31m text"}),
        ]
    )
    code, doc = rw.json("export", "--log")
    assert code == 0
    assert doc == [json.loads(good)]
    assert_valid(doc, "cli/export")


def test_export_audit_rejects_tampered_records(rw: Cli) -> None:
    make_audit(1)
    path = state_dir() / "audit.jsonl"
    first = json.loads(path.read_text().splitlines()[0])
    bad = [
        {**first, "extra": 1},
        {**first, "actor": "root"},
        {**first, "inputs": {"evil": 1}},
        {**first, "result": {"status": "ok"}},
    ]
    with path.open("a") as handle:
        for b in bad:
            handle.write(json.dumps(b) + "\n")
    code, doc = rw.json("export")
    assert code == 0 and len(doc) == 2
    for b in bad:
        assert check_audit_record(b) is None
    assert check_log_record("x") is None


def test_export_since_duration_and_rfc3339(rw: Cli) -> None:
    write_raw([rec(ago(10), "rw-aaaaaaaa"), rec(ago(1), "rw-aaaaaaaa")])
    assert len(rw.json("export", "--log", "--since", "5d")[1]) == 1
    cut = format_utc(NOW - timedelta(days=5)).replace("Z", "+00:00")
    assert len(rw.json("export", "--log", "--since", cut)[1]) == 1
    assert len(rw.json("export", "--log", "--since", "1000d")[1]) == 2
    assert len(rw.json("export", "--log", "--since", "2999-01-01T00:00:00Z")[1]) == 0


@pytest.mark.parametrize(
    "bad",
    ["yesterday", "2026-13-01T00:00:00Z", "2026-01-01", "", "1w", "2026-01-01T00:00:00+25:00"],
)
def test_export_bad_since_is_usage(rw: Cli, bad: str) -> None:
    code, _ = rw.json("export", "--since", bad)
    assert code == 2


def test_parse_since_offsets() -> None:
    assert parse_since("2026-01-01T02:00:00+02:00", NOW) == "2026-01-01T00:00:00.000000Z"
    assert parse_since("2026-01-01T00:00:00.5Z", NOW) == "2026-01-01T00:00:00.500000Z"


def test_export_empty_is_an_empty_array(rw: Cli) -> None:
    code, doc = rw.json("export")
    assert code == 0 and doc == []


def test_export_refuses_a_symlinked_file(rw: Cli, tmp_path: Path) -> None:
    Store.open().close()
    target = tmp_path / "t"
    target.write_text("{}\n")
    os.symlink(target, state_dir() / "audit.jsonl")
    code, _ = rw.json("export")
    assert code != 0


def test_export_does_not_write(rw: Cli) -> None:
    make_audit(1)
    before = sorted(p.name for p in state_dir().iterdir())
    rw("export")
    assert sorted(p.name for p in state_dir().iterdir()) == before


# --- review round 1 ----------------------------------------------------------------------


def young_world() -> tuple[str, str]:
    """A young closed item (with an event and a log record) and a young rejected one."""
    with Store.open() as store:
        closed = old_item(store.conn, 1, "closed", "closed", stamp=ago(5))
        rejected = old_item(store.conn, 2, "rejected", "rejected", stamp=ago(5))
        store.add_revision(f"{rejected}#1", "draft", b"{}")
        event(store, closed, ago(5))
        last = event(store, closed, ago(4))
        set_cursor(store, last)
    write_raw([rec(ago(5), closed)])
    return closed, rejected


def assert_young_world_intact(closed: str, rejected: str) -> None:
    assert count("SELECT count(*) FROM items") == 2
    assert count("SELECT count(*) FROM events") == 2
    assert count("SELECT count(*) FROM revisions WHERE blob IS NOT NULL") == 1
    assert len((state_dir() / "log.jsonl").read_text().splitlines()) == 1


def test_format_utc_zero_pads_early_years() -> None:
    assert format_utc(datetime(931, 10, 1, tzinfo=UTC)).startswith("0931-10-01")


def test_huge_older_than_prunes_nothing(rw: Cli) -> None:
    closed, rejected = young_world()
    doc = run(rw, "--older-than", "400000d")
    assert doc["results"] == []
    assert_young_world_intact(closed, rejected)


@pytest.mark.parametrize("key", ["closed", "log"])
def test_huge_retention_from_config_prunes_nothing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, key: str
) -> None:
    cfg = write_config(tmp_path / "c.yaml", ["github.com"], f"retention: {{{key}: 400000d}}\n")
    closed, rejected = young_world()
    code, doc = Cli(capsys, cfg).json("prune")
    assert code == 0 and doc["results"] == []
    assert_young_world_intact(closed, rejected)


def test_export_since_huge_duration_includes_everything(rw: Cli) -> None:
    write_raw([rec(ago(10), "rw-aaaaaaaa"), rec(ago(1), "rw-aaaaaaaa")])
    assert len(rw.json("export", "--log", "--since", "400000d")[1]) == 2
    assert parse_since("400000d", NOW) < "1000"
    assert parse_since("999999999d", NOW) == "0001-01-01T00:00:00.000000Z"
    assert parse_since("0500-01-01T00:00:00Z", NOW) == "0500-01-01T00:00:00.000000Z"


def test_symlinked_tmp_leaves_everything_intact(rw: Cli, tmp_path: Path) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "closed", "closed")
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    os.symlink(real, state_dir() / "tmp")
    code, _ = rw.json("prune")
    assert code == 12
    assert count("SELECT count(*) FROM items WHERE id = ?", iid) == 1


def test_stale_events_keep_round_state_predecessors_of_a_young_launch(rw: Cli) -> None:
    from review_watch.dailylimit import rounds_started_today

    with Store.open() as store:
        iid = old_item(store.conn, 1, "posted", "posted", stamp=ago(0.3))
        rid = f"{iid}#1"
        for days, frm, to in (
            (2.6, None, "queued"),
            (2.5, "queued", "running"),
            (2.4, "running", "queued"),
            (0.5, "queued", "running"),
            (0.4, "running", "drafted"),
            (0.3, "drafted", "posted"),
        ):
            store.append_event(
                iid, "round_state", {"from": frm, "to": to}, round_id=rid, ts=ago(days)
            )
        set_cursor(store, 10_000)
        before = rounds_started_today(store.conn, ago(1))
    assert before == 0  # the later running row is not a first launch
    run(rw, "--older-than", "2d")
    with Store.open() as store:
        assert rounds_started_today(store.conn, ago(1)) == before
    assert count("SELECT count(*) FROM events WHERE kind = 'round_state'") == 6


def test_round_not_created_after_the_last_round_state_is_kept(rw: Cli) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "rejected", "rejected", stamp=ago(5))
        older_refusal = store.append_event(iid, "round_not_created", {}, ts=ago(10))
        store.append_event(iid, "round_state", {"to": "rejected"}, round_id=f"{iid}#1", ts=ago(9))
        newer = store.append_event(iid, "round_not_created", {}, ts=ago(8))
        store.append_event(iid, "item_state", {}, ts=ago(3))
        set_cursor(store, 10_000)
    run(rw, "--older-than", "2d")
    left = {
        r[0] for r in sqlite3.connect(state_dir() / "state.db").execute("SELECT id FROM events")
    }
    assert newer in left
    assert older_refusal not in left


def test_outbox_backoff_row_survives_while_its_event_exists(rw: Cli, tmp_path: Path) -> None:
    from review_watch import hooks
    from tests import test_hooks as th

    with Store.open() as db:
        ids = th.seed_drafts(db)
        hooks_failing = th.failing_run
        mp = pytest.MonkeyPatch()
        try:
            mp.setattr(hooks, "run_hook", hooks_failing)
            report = th.deliverer(db, Leases(db), th.hook_set(th.spec("true"))).run()
        finally:
            mp.undo()
        assert report.failed == 1
        key = hooks.outbox_meta_key(ids[0])
        assert hooks.OUTBOX_META_PREFIX == "ob:" and key.startswith(hooks.OUTBOX_META_PREFIX)
    run(rw, "--older-than", "0")
    assert count("SELECT count(*) FROM meta WHERE key = ?", key) == 1
    with Store.open() as db:
        db.conn.execute("DELETE FROM events WHERE event_id = ?", (ids[0],))
    run(rw, "--older-than", "0")
    assert count("SELECT count(*) FROM meta WHERE key = ?", key) == 0


def test_export_round_trips_every_action_input_and_result_key(rw: Cli) -> None:
    from review_watch import audit

    sample: dict[str, Any] = {
        "head_sha": "a" * 40,
        "draft_id": "0" * 26,
        "draft_sha256": "b" * 64,
        "config_sha256": "c" * 64,
        "plan_sha256": "d" * 64,
        "round": "rw-aaaaaaaa#1",
        "override_escalation": True,
        "intent_decision_ids": ["d1"],
        "actor_source": "flag",
        "stdin_tty": False,
        "posted_review_id": "gh:r:R_1",
        "signal": "revert",
        "revert_pr": "github.com/a/b#2",
        "revert_merge_commit_sha": "e" * 40,
    }
    assert set(sample) == set(audit.INPUT_SPECS)
    results: dict[str, Any] = {
        "exit_code": 0,
        "reason": sorted(audit.REASONS)[0],
        "review_id": "rv-1",
        "already_posted": False,
        "plan_sha256": "d" * 64,
        "run_canceled": True,
        "job_resolved": False,
        "outcome": "agree",
        "lower_code": "some_code",
        "lower_reason": "some_reason",
    }
    assert set(results) | {"status"} == set(audit.RESULT_SPECS)
    writer = AuditWriter()
    for action in audit.ACTIONS:
        for status in audit.STATUSES:
            pair = writer.attempt(
                action=action,
                actor="auto:x",
                target="github.com/a/b#1",
                decision_id="d1",
                inputs=sample,
            )
            pair.finish({"status": status, **results})
    code, doc = rw.json("export")
    assert code == 0
    assert len(doc) == 2 * len(audit.ACTIONS) * len(audit.STATUSES)
    for record in doc:
        assert audit.check_record(record) == record


def test_tmp_name_rule_matches_a_whole_id_token_only(rw: Cli) -> None:
    with Store.open() as store:
        quiet = old_item(store.conn, 1, "rejected", "rejected", stamp=ago(1))
    tmp = state_dir() / "tmp"
    tmp.mkdir(mode=0o700, exist_ok=True)
    names = [f"edit-{quiet}#1-ab.json", f"x{quiet}.json", f"{quiet}z.json", f"{quiet}b.json"]
    for name in names:
        (tmp / name).write_text("x")
    run(rw)
    assert {p.name for p in tmp.iterdir()} == set(names[1:])


def test_log_records_naming_no_item_are_dropped_when_old(rw: Cli) -> None:
    write_raw([rec(OLD), rec(ago(1))])
    run(rw)
    assert len((state_dir() / "log.jsonl").read_text().splitlines()) == 1


def test_log_rewrite_discards_blank_and_torn_lines(rw: Cli) -> None:
    keep = rec(ago(1))
    write_raw([keep, ""])
    with (state_dir() / "log.jsonl").open("ab") as handle:
        handle.write(b'{"torn tail')
    run(rw)
    assert (state_dir() / "log.jsonl").read_text().splitlines() == [keep]


def test_item_reopened_before_the_log_lock_keeps_its_records(
    rw: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open() as store:
        iid = old_item(store.conn, 1, "rejected", "rejected")
    write_raw([rec(OLD, iid)])
    real = prune_mod.log_lock

    def reopen_then_lock(root: Path) -> Any:
        with Store.open() as other:
            other.conn.execute("UPDATE items SET state = 'open' WHERE id = ?", (iid,))
        return real(root)

    monkeypatch.setattr(prune_mod, "log_lock", reopen_then_lock)
    run(rw)
    assert len((state_dir() / "log.jsonl").read_text().splitlines()) == 1


def test_real_prune_on_a_missing_store_creates_nothing(rw: Cli) -> None:
    assert not state_dir().exists() or not (state_dir() / "state.db").exists()
    code, doc = rw.json("prune")
    assert code == 10 and doc["error"]["reason"] == "store_missing"
    assert not (state_dir() / "state.db").exists()


def test_schema_pins_warning_codes_and_skip_reasons() -> None:
    schema = json.loads((Path(__file__).parent.parent / "schemas/cli/prune.json").read_text())
    warnings = set(schema["properties"]["warnings"]["items"]["enum"])
    assert warnings == {"older_than_clamped", "retention_log_clamped", "retention_closed_clamped"}
    reasons = set(
        schema["properties"]["results"]["items"]["properties"]["reason"]["oneOf"][0]["enum"]
    )
    source = Path(prune_mod.__file__).read_text()
    for reason in reasons:
        assert f'"{reason}"' in source
    assert reasons == {
        "round_in_flight",
        "poll_running",
        "round_leased",
        "meta_damaged",
        "cancel_pending",
        "undelivered_events",
        "log_not_synced",
    }
