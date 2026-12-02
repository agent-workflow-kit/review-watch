"""``poll --if-nudged`` and the early-poll bookkeeping of every full cycle (#41, D-28): the not-due
fast path, the stamp, the post-lease re-check, the consumption and the log record, through the real
CLI, the real gateway and the fakes."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import finalize, launch, poll, pollstate
from review_watch import store as st
from review_watch.config import load_config
from review_watch.leases import Leases
from review_watch.log import read_log
from review_watch.store import Store
from tests import fakes_forgectl as ff
from tests.faketools import Toolbox
from tests.schema_helpers import assert_valid
from tests.test_poll_cycle import GH, World
from tests.test_store import extra_migration

TS = "2026-10-02T09:00:00.000000Z"


@pytest.fixture
def world(tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]) -> World:
    return World(tmp_path, fake_tools, capsys)


def nudge(times: int = 1, at: int | None = None) -> None:
    with Store.open() as store:
        for i in range(times):
            pollstate.record_nudge(store, (at or int(time.time())) + i, TS)


def meta(key: str) -> Any:
    with Store.open() as store:
        found = store.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if found is None else json.loads(found[0])


def put_meta(key: str, doc: Any) -> None:
    with Store.open() as store:
        pollstate.put_json(store.conn, key, doc, TS)


def set_stamp(seconds_ago: float) -> None:
    put_meta("poll_full_started", time.time() - seconds_ago)


def row_count() -> int | None:
    doc = meta("poll_nudge")
    return None if doc is None else int(doc["count"])


def meta_dump() -> list[tuple[str, str]]:
    with Store.open() as store:
        return [tuple(r) for r in store.conn.execute("SELECT key, value FROM meta ORDER BY key")]


def lease_rows() -> int:
    """Leases held right now (a released row stays, with holder_pid 0)."""
    with Store.open() as store:
        return int(
            store.conn.execute("SELECT count(*) FROM leases WHERE holder_pid != 0").fetchone()[0]
        )


def lease_table() -> list[tuple[Any, ...]]:
    with Store.open() as store:
        return [tuple(r) for r in store.conn.execute("SELECT * FROM leases ORDER BY name")]


def if_nudged(world: World, *extra: str, code: int = 0) -> dict[str, Any]:
    return world.poll("--if-nudged", *extra, code=code)


def forge_reads(world: World) -> int:
    return len([c for c in world.forge.calls if c.extra.get("command") != "--version"])


def cycle_records() -> list[dict[str, Any]]:
    return [r for r in read_log().records if r["event"] == "poll_cycle"]


# --- not due: nothing is done ------------------------------------------------------------------


def test_no_request_is_not_due_and_does_nothing(world: World) -> None:
    world.poll("--no-start")  # the store exists
    before = meta_dump()
    leases_before = lease_table()
    calls = len(world.forge.calls)
    report = if_nudged(world)
    assert report["not_due"] == "not_requested" and report["nudge_consumed"] is False
    assert report["already_running"] is False and report["started_at"] == report["finished_at"]
    assert (report["hosts"], report["discovered"], report["errors"]) == ([], 0, [])
    assert len(world.forge.calls) == calls  # no gateway call
    assert lease_table() == leases_before  # no lease was taken (a taken one raises its fence)
    assert meta_dump() == before


def test_a_not_due_run_writes_no_log_record(world: World) -> None:
    world.poll("--no-start")
    count = len(read_log().records)
    if_nudged(world)
    nudge()
    set_stamp(5)
    if_nudged(world)
    assert len(read_log().records) == count


def test_a_missing_store_is_not_requested_silently_and_creates_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = world.rw("poll", "--if-nudged", "--quiet")
    assert (code, out, err) == (0, "", "")
    state = Path(__import__("os").environ["XDG_STATE_HOME"]) / "review-watch"
    assert not state.exists()
    report = if_nudged(world)
    assert report["not_due"] == "not_requested" and not state.exists()
    assert world.forge.calls == []


def test_an_empty_state_db_is_not_requested(world: World) -> None:
    state = Path(__import__("os").environ["XDG_STATE_HOME"]) / "review-watch"
    state.mkdir(mode=0o700, parents=True)
    (state / "state.db").touch(mode=0o600)
    assert if_nudged(world)["not_due"] == "not_requested"
    assert (state / "state.db").stat().st_size == 0


def test_an_older_store_is_not_requested_and_is_not_migrated(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll("--no-start")
    new = extra_migration("CREATE TABLE extra (a TEXT)")
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, new))
    code, out, err = world.rw("poll", "--if-nudged", "--quiet")
    assert (code, out, err) == (0, "", "")
    assert if_nudged(world)["not_due"] == "not_requested"
    db = Path(__import__("os").environ["XDG_STATE_HOME"]) / "review-watch" / "state.db"
    con = sqlite3.connect(db)
    assert con.execute("PRAGMA user_version").fetchone()[0] == new.version - 1
    con.close()


def test_a_corrupt_store_is_exit_12_not_silent(world: World) -> None:
    world.poll("--no-start")
    db = Path(__import__("os").environ["XDG_STATE_HOME"]) / "review-watch" / "state.db"
    db.write_bytes(b"this is not a database" * 20)
    code, doc = world.rw.json("poll", "--if-nudged")
    assert code == 12 and doc["error"]["reason"] == "store_corrupt"


def test_an_unsafe_store_is_exit_12_not_silent(world: World) -> None:
    world.poll("--no-start")
    db = Path(__import__("os").environ["XDG_STATE_HOME"]) / "review-watch" / "state.db"
    db.chmod(0o666)
    code, doc = world.rw.json("poll", "--if-nudged")
    assert code == 12 and doc["error"]["reason"] == "writable_by_others"


def test_a_busy_store_is_exit_12_not_silent(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.poll("--no-start")

    def busy(*args: Any, **kwargs: Any) -> Store:
        raise st.StoreBusy("the store is busy")

    monkeypatch.setattr(Store, "open", classmethod(lambda cls, *a, **k: busy()))
    code, doc = world.rw.json("poll", "--if-nudged")
    assert code == 12 and doc["error"]["reason"] == "store_busy"


@pytest.mark.parametrize("seconds_ago", [0, 30, 119])
def test_a_recent_full_cycle_holds_the_gap(world: World, seconds_ago: int) -> None:
    world.poll("--no-start")
    nudge()
    set_stamp(seconds_ago)
    before = meta_dump()
    leases_before = lease_table()
    report = if_nudged(world)
    assert report["not_due"] == "gap"
    assert meta_dump() == before and row_count() == 1  # the request stays
    assert lease_table() == leases_before


def test_a_stamp_in_the_future_or_unreadable_is_the_gap(world: World) -> None:
    world.poll("--no-start")
    nudge()
    put_meta("poll_full_started", time.time() + 3600)
    assert if_nudged(world)["not_due"] == "gap"
    for bad in ("junk", [1], None, -5, True):
        put_meta("poll_full_started", bad)
        assert if_nudged(world)["not_due"] == "gap", bad
    assert row_count() == 1


def test_every_host_paused_is_not_due(world: World) -> None:
    world.poll("--no-start")
    nudge()
    put_meta("host_pause", {GH: time.time() + 600})
    assert if_nudged(world)["not_due"] == "hosts_paused"
    assert row_count() == 1


def test_a_custom_gap_is_read_from_the_config(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    w = World(tmp_path, fake_tools, capsys, extra="poll:\n  nudge_gap: 10m\n")
    w.poll("--no-start")
    nudge()
    set_stamp(300)  # 5 minutes: past the default gap, inside 10 minutes
    assert if_nudged(w)["not_due"] == "gap"
    set_stamp(601)
    assert if_nudged(w)["not_due"] is None


def test_the_not_due_human_line_and_quiet(world: World) -> None:
    world.poll("--no-start")
    code, out, _ = world.rw("poll", "--if-nudged")
    assert (code, out) == (0, "not due: not_requested\n")
    code, out, _ = world.rw("poll", "--if-nudged", "--quiet")
    assert (code, out) == (0, "")


def test_if_nudged_cannot_be_combined_with_no_start_or_repo(world: World) -> None:
    for extra in (["--no-start"], ["--repo", f"{GH}/acme/widgets"]):
        code, doc = world.rw.json("poll", "--if-nudged", *extra)
        assert code == 2 and doc["error"]["code"] == "usage", extra
    assert world.forge.calls == []


def test_a_not_due_run_fires_no_hook(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    w = World(tmp_path, fake_tools, capsys)
    w.poll("--no-start")
    marker = tmp_path / "fired"
    code, _, _ = w.rw("poll", "--if-nudged", "--hook", f"post-draft=touch {marker}")
    assert code == 0 and not marker.exists()


def test_the_not_due_report_validates(world: World) -> None:
    world.poll("--no-start")
    assert_valid(if_nudged(world), "cli/poll")


# --- due: a full cycle ---------------------------------------------------------------------------


def test_a_due_run_is_a_full_cycle_that_consumes_the_request_and_stamps(world: World) -> None:
    world.poll("--no-start")
    nudge()
    report = if_nudged(world)
    assert report["not_due"] is None and report["nudge_consumed"] is True
    assert report["started"] == 1
    assert meta("poll_nudge") is None
    assert abs(meta("poll_full_started") - time.time()) < 60
    (record,) = cycle_records()[-1:]
    assert record["nudge_consumed"] is True
    assert lease_rows() == 0
    assert if_nudged(world)["not_due"] == "not_requested"


def test_an_absent_stamp_is_due(world: World) -> None:
    nudge()  # no store yet: record_nudge creates one
    assert meta("poll_full_started") is None
    assert if_nudged(world)["nudge_consumed"] is True


def test_a_stamp_older_than_the_gap_is_due(world: World) -> None:
    world.poll("--no-start")
    nudge()
    set_stamp(121)
    assert if_nudged(world)["nudge_consumed"] is True


def test_one_of_two_hosts_paused_is_due(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    w = World(tmp_path, fake_tools, capsys)
    w.poll("--no-start")
    nudge()
    put_meta("host_pause", {"gitlab.com": time.time() + 600})
    assert if_nudged(w)["not_due"] is None


def test_a_burst_before_the_cycle_costs_one_cycle(world: World) -> None:
    world.poll("--no-start")
    nudge(times=25)
    assert row_count() == 25
    before = forge_reads(world)
    assert if_nudged(world)["nudge_consumed"] is True
    one_cycle = forge_reads(world) - before
    assert one_cycle > 0
    set_stamp(500)
    assert if_nudged(world)["not_due"] == "not_requested"
    assert forge_reads(world) - before == one_cycle


def test_a_nudge_made_during_a_cycle_survives_and_earns_exactly_one_more(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll("--no-start")
    nudge()
    real = finalize.Finalizer.finalize_active

    def nudged_midway(self: Any, **kwargs: Any) -> Any:
        nudge()
        return real(self, **kwargs)

    monkeypatch.setattr(finalize.Finalizer, "finalize_active", nudged_midway)
    first = if_nudged(world)
    monkeypatch.setattr(finalize.Finalizer, "finalize_active", real)
    assert first["nudge_consumed"] is False  # the text changed during the cycle
    assert row_count() == 2
    assert if_nudged(world)["not_due"] == "gap"  # the gap runs from the start of that cycle
    set_stamp(130)  # the next minute tick after the gap, with no wait
    second = if_nudged(world)
    assert second["nudge_consumed"] is True and second["not_due"] is None
    assert meta("poll_nudge") is None
    assert if_nudged(world)["not_due"] == "not_requested"


def test_a_plain_poll_consumes_the_request_and_stamps(world: World) -> None:
    world.poll("--no-start")
    nudge()
    report = world.poll()
    assert report["nudge_consumed"] is True and meta("poll_nudge") is None
    assert abs(meta("poll_full_started") - time.time()) < 60


def test_a_plain_poll_ignores_the_gap_and_does_not_recheck(world: World) -> None:
    world.poll("--no-start")
    nudge()
    set_stamp(1)
    report = world.poll()
    assert report["not_due"] is None and report["nudge_consumed"] is True


def test_a_plain_poll_with_a_damaged_row_deletes_nothing(world: World) -> None:
    world.poll("--no-start")
    with Store.open() as store:
        store.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('poll_nudge', 'junk', ?)", (TS,)
        )
    assert world.poll()["nudge_consumed"] is False
    with Store.open() as store:
        raw = store.conn.execute("SELECT value FROM meta WHERE key = 'poll_nudge'").fetchone()
    assert raw == ("junk",)


def test_no_start_and_repo_neither_stamp_nor_consume_nor_reset_the_gap(world: World) -> None:
    world.poll("--no-start")
    nudge()
    set_stamp(500)
    stamp = meta("poll_full_started")
    for extra in (["--no-start"], ["--repo", f"{GH}/acme/widgets"]):
        report = world.poll(*extra)
        assert report["nudge_consumed"] is False and report["not_due"] is None
        assert meta("poll_full_started") == stamp and row_count() == 1, extra
    assert if_nudged(world)["nudge_consumed"] is True  # the gap was never reset


def test_a_cycle_where_every_host_failed_keeps_the_request(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    w = World(tmp_path, fake_tools, capsys)
    w.poll("--no-start")
    nudge()
    w.forge.set_scenario(ff.world({GH: ff.host(error=ff.error("auth_required", "no token"))}, []))
    code, doc = w.rw.json("poll", "--if-nudged")
    assert code == 12 and doc["error"]["reason"] == "all_hosts_failed"
    assert row_count() == 1
    assert meta("poll_full_started") is not None  # the cycle started: it holds the gap
    assert if_nudged(w)["not_due"] == "gap"


def test_a_deadline_hit_before_any_complete_listing_keeps_the_request(world: World) -> None:
    world.poll("--no-start")
    nudge()
    loaded = load_config(str(world.config))
    ticks = iter([0.0])
    clocks = poll.Clocks(monotonic=lambda: next(ticks, 1_000_000.0))
    with Store.open() as store:
        report, _ = poll.run_poll(
            loaded.settings, store, clocks=clocks, no_start=False, loaded=loaded, if_nudged=True
        )
    assert report["deadline_hit"] is True and report["not_due"] is None
    assert report["nudge_consumed"] is False and row_count() == 1


def test_a_deadline_hit_after_a_complete_listing_consumes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    world.poll("--no-start")
    world.poll()  # first start
    nudge()
    expired = threading.Event()
    real = finalize.Finalizer.finalize_active

    def then_expire(self: Any, **kwargs: Any) -> Any:
        got = real(self, **kwargs)
        expired.set()
        return got

    monkeypatch.setattr(finalize.Finalizer, "finalize_active", then_expire)
    loaded = load_config(str(world.config))
    clocks = poll.Clocks(monotonic=lambda: 1_000_000.0 if expired.is_set() else 0.0)
    set_stamp(500)
    with Store.open() as store:
        report, _ = poll.run_poll(
            loaded.settings, store, clocks=clocks, no_start=False, loaded=loaded, if_nudged=True
        )
    assert report["deadline_hit"] is True and report["nudge_consumed"] is True


# --- crashes, lost leases and early ends ----------------------------------------------------------


def test_a_crashed_cycle_keeps_the_request_and_holds_the_gap(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll("--no-start")
    nudge()

    def crash(self: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    real = launch.Launcher.launch_queued
    monkeypatch.setattr(launch.Launcher, "launch_queued", crash)
    loaded = load_config(str(world.config))
    with Store.open() as store, pytest.raises(KeyboardInterrupt):
        poll.run_poll(loaded.settings, store, no_start=False, loaded=loaded, if_nudged=True)
    monkeypatch.setattr(launch.Launcher, "launch_queued", real)
    assert row_count() == 1 and meta("poll_full_started") is not None
    assert lease_rows() == 0
    assert if_nudged(world)["not_due"] == "gap"  # retried after the gap
    set_stamp(130)
    assert if_nudged(world)["nudge_consumed"] is True


def test_an_early_end_after_the_stamp_still_holds_the_gap(world: World) -> None:
    world.poll("--no-start")
    nudge()
    jobs = Path(__import__("os").environ["XDG_STATE_HOME"]) / "review-watch" / "jobs"
    jobs.mkdir()
    jobs.chmod(0o775)
    code, doc = world.rw.json("poll", "--if-nudged")
    assert code == 12 and doc["error"]["code"] == "state_unsafe"
    assert row_count() == 1  # nothing consumed
    assert abs(meta("poll_full_started") - time.time()) < 60  # but stamped
    assert if_nudged(world)["not_due"] == "gap"


def test_a_lost_lease_deletes_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.poll("--no-start")
    nudge()
    real = poll.Starter.run

    def steal_then_run(self: Any, wants: Any) -> Any:
        with Store.open() as other:
            other.conn.execute("DELETE FROM leases WHERE name = 'poll'")
            Leases(other).acquire("poll")
        return real(self, wants)

    monkeypatch.setattr(poll.Starter, "run", steal_then_run)
    code, _ = world.rw.json("poll", "--if-nudged")
    assert code == 20
    assert row_count() == 1


def test_a_failed_stamp_write_is_exit_12_with_no_stamp_and_releases_the_lease(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll("--no-start")
    nudge()

    def busy(*args: Any, **kwargs: Any) -> Any:
        raise st.StoreBusy("the store is busy")

    monkeypatch.setattr(pollstate, "stamp_full_start", busy)
    calls = len(world.forge.calls)
    code, doc = world.rw.json("poll", "--if-nudged")
    assert code == 12 and doc["error"]["reason"] == "store_busy"
    assert meta("poll_full_started") is None and row_count() == 1
    assert lease_rows() == 0
    assert len(world.forge.calls) == calls  # no host call


def test_no_longer_due_after_the_lease_writes_nothing_and_releases_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll("--no-start")
    nudge()
    stamp_of_the_other_cycle = time.time() - 3
    real = Leases.acquire

    def another_cycle_ran(self: Leases, name: str) -> Any:
        put_meta("poll_full_started", stamp_of_the_other_cycle)  # between the check and the lease
        return real(self, name)

    monkeypatch.setattr(Leases, "acquire", another_cycle_ran)
    records = len(read_log().records)
    calls = len(world.forge.calls)
    report = if_nudged(world)
    assert report["not_due"] == "gap" and report["nudge_consumed"] is False
    assert report["started_at"] == report["finished_at"] and report["already_running"] is False
    assert meta("poll_full_started") == stamp_of_the_other_cycle  # unchanged
    assert row_count() == 1
    assert lease_rows() == 0
    assert len(read_log().records) == records  # no log record
    assert len(world.forge.calls) == calls


def test_the_request_consumed_by_another_cycle_after_the_check_is_not_due(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll("--no-start")
    nudge()
    real = Leases.acquire

    def consumed(self: Leases, name: str) -> Any:
        with Store.open() as other:
            other.conn.execute("DELETE FROM meta WHERE key = 'poll_nudge'")
        return real(self, name)

    monkeypatch.setattr(Leases, "acquire", consumed)
    assert if_nudged(world)["not_due"] == "not_requested"
    assert meta("poll_full_started") is None


def test_a_running_cycle_is_already_running_with_no_record_and_keeps_the_request(
    world: World,
) -> None:
    world.poll("--no-start")
    nudge()
    records = len(cycle_records())
    with Store.open() as store:
        held = Leases(store).acquire("poll")
        report = if_nudged(world)
        Leases(store).release(held)
    assert report["already_running"] is True and report["not_due"] is None
    assert report["nudge_consumed"] is False and row_count() == 1
    assert len(cycle_records()) == records
    assert world.calls(world.rr, "run") == []


def test_a_plain_poll_that_meets_a_running_cycle_keeps_its_record(world: World) -> None:
    world.poll("--no-start")
    records = len(cycle_records())
    with Store.open() as store:
        held = Leases(store).acquire("poll")
        report = world.poll()
        Leases(store).release(held)
    assert report["already_running"] is True
    assert len(cycle_records()) == records + 1  # 0.x behavior


# --- the cycle is unchanged -----------------------------------------------------------------------


def test_the_daily_limit_still_holds_a_round_in_a_nudged_cycle(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    prs = [ff.snapshot("github.com/acme/widgets#7"), ff.snapshot("github.com/acme/widgets#8")]
    w = World(tmp_path, fake_tools, capsys, extra="limits:\n  rounds_per_day: 1\n", prs=prs)
    w.poll("--no-start")
    nudge()
    report = if_nudged(w)
    assert (report["started"], report["queued"]) == (1, 1)
    states = sorted((r["state"], r["queue_reason"]) for r in w.rounds())
    assert states == [("queued", "daily_limit"), ("running", None)]


def test_the_cycle_record_of_a_plain_poll_carries_nudge_consumed_false(world: World) -> None:
    world.poll()
    assert cycle_records()[-1]["nudge_consumed"] is False
    assert_valid(cycle_records()[-1], "log")
