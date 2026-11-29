"""Leases with a heartbeat and the compare-and-set commit (issue #8)."""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from review_watch import gateway
from review_watch import leases as lz
from review_watch.store import RefNotFound, Store, StoreBusy, StoreCorrupt, StoreInputError
from tests.test_store import ROUND1, add_item, add_round

WORKER = Path(__file__).parent / "lease_worker.py"
T0 = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.now = T0
        self.mono = 1000.0

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.mono += seconds

    def step_wall(self, seconds: float) -> None:
        """A wall-clock jump (NTP, resume) that the monotonic clock does not see."""
        self.now += timedelta(seconds=seconds)

    def clock(self) -> lz.Clock:
        return lz.Clock(wall=self.wall, monotonic=self.monotonic)


class FakePlatform:
    """Identity of 'this process' plus a table of which (pid, start) pairs are alive."""

    def __init__(self, pid: int = 4242, start: str = "linux:boot:100") -> None:
        self.pid = pid
        self.start = start
        self.alive: set[tuple[int, str]] = {(pid, start)}

    def identity(self) -> lz.Identity:
        return lz.Identity(pid=self.pid, start=self.start)

    def is_alive(self, pid: int, start: str) -> bool:
        return (pid, start) in self.alive


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "review-watch"


@pytest.fixture
def db(root: Path):
    with Store.open(root) as store:
        yield store


@pytest.fixture
def fc() -> FakeClock:
    return FakeClock()


@pytest.fixture
def plat() -> FakePlatform:
    return FakePlatform()


@pytest.fixture
def leases(db: Store, fc: FakeClock, plat: FakePlatform) -> lz.Leases:
    return lz.Leases(db, clock=fc.clock(), platform=plat)


def other(db_root: Path, fc: FakeClock, plat: FakePlatform, *, pid: int = 5151) -> lz.Leases:
    """A second process: own connection, own identity, same clocks."""
    p = FakePlatform(pid=pid, start="linux:boot:200")
    p.alive = plat.alive | {(pid, "linux:boot:200")}
    plat.alive.add((pid, "linux:boot:200"))
    return lz.Leases(Store.open(db_root), clock=fc.clock(), platform=p)


def _one(store: Store, sql: str, args: tuple[object, ...]) -> dict[str, object]:
    cur = store.conn.execute(sql, args)
    names = [d[0] for d in cur.description]
    return dict(zip(names, cur.fetchone(), strict=True))


def row(store: Store, name: str):
    return _one(store, "SELECT * FROM leases WHERE name = ?", (name,))


# --- constants and errors --------------------------------------------------------------


def test_defaults_follow_the_design() -> None:
    assert lz.LEASE_TTL_SECONDS == 300.0
    assert lz.HEARTBEAT_SECONDS == 60.0


def test_error_mapping_is_distinct_from_store_busy() -> None:
    for cls, reason in (
        (lz.LeaseHeld, "lease_held"),
        (lz.LeaseLost, "lease_lost"),
        (lz.CasLost, "cas_lost"),
    ):
        assert cls.exit_code == 20
        assert cls.code == "refused"
        assert cls.reason == reason
        assert reason != StoreBusy.reason


# --- acquire ---------------------------------------------------------------------------


def test_acquire_fresh_records_owner_and_expiry(leases, db, fc) -> None:
    lease = leases.acquire("poll")
    assert lease.fence == 1
    r = row(db, "poll")
    assert r["holder_pid"] == 4242
    assert r["holder_start"] == "linux:boot:100"
    assert r["token"] == lease.token
    assert r["acquired_at"] == "2026-03-04T05:06:07.000000Z"
    assert r["expires_at"] == "2026-03-04T05:11:07.000000Z"


def test_second_acquire_is_refused_not_waited(leases, db, fc, plat, root) -> None:
    leases.acquire("poll")
    second = other(root, fc, plat)
    started = time.monotonic()
    with pytest.raises(lz.LeaseHeld) as info:
        second.acquire("poll")
    assert time.monotonic() - started < 2
    assert info.value.details["holder_pid"] == 4242
    assert info.value.details["expires_at"] == "2026-03-04T05:11:07.000000Z"


def test_reacquire_by_the_same_process_is_refused(leases) -> None:
    leases.acquire("poll")
    with pytest.raises(lz.LeaseHeld):
        leases.acquire("poll")


def test_distinct_names_do_not_interfere(leases) -> None:
    a = leases.acquire("poll")
    b = leases.acquire(lz.round_lease_name(ROUND1))
    assert (a.fence, b.fence) == (1, 1)


def test_expired_lease_is_taken_over_even_if_holder_looks_alive(leases, db, fc, plat, root) -> None:
    old = leases.acquire("poll")
    fc.advance(301)
    thief = other(root, fc, plat)
    new = thief.acquire("poll")
    assert new.fence == old.fence + 1
    with pytest.raises(lz.LeaseLost):
        leases.renew(old)


def test_lease_not_expired_at_the_boundary_minus_a_tick(leases, fc, plat, root) -> None:
    leases.acquire("poll")
    fc.advance(299.9)
    with pytest.raises(lz.LeaseHeld):
        other(root, fc, plat).acquire("poll")


def test_dead_holder_is_taken_over_before_expiry(leases, fc, plat, root) -> None:
    old = leases.acquire("poll")
    plat.alive.discard((4242, "linux:boot:100"))
    new = other(root, fc, plat).acquire("poll")
    assert new.fence == old.fence + 1


def test_pid_reuse_is_a_dead_holder(leases, fc, plat, root) -> None:
    leases.acquire("poll")
    # Same pid now belongs to a different process (different start time).
    plat.alive.discard((4242, "linux:boot:100"))
    plat.alive.add((4242, "linux:boot:999"))
    other(root, fc, plat).acquire("poll")


def test_unverifiable_holder_start_is_alive_until_expiry(leases, db, fc, plat, root) -> None:
    plat.start = lz.UNVERIFIED_START
    plat.alive = {(4242, lz.UNVERIFIED_START)}
    leases.acquire("poll")
    with pytest.raises(lz.LeaseHeld):
        other(root, fc, plat).acquire("poll")
    fc.advance(301)
    other(root, fc, plat).acquire("poll")


def test_future_dated_lease_is_valid_for_at_most_one_ttl(leases, db, fc, plat, root) -> None:
    leases.acquire("poll")
    far = "2036-01-01T00:00:00.000000Z"
    db.conn.execute("UPDATE leases SET renewed_at = ?, expires_at = ?", (far, far))
    with pytest.raises(lz.LeaseHeld):
        other(root, fc, plat).acquire("poll")
    fc.advance(301)
    other(root, fc, plat).acquire("poll")


def test_wall_clock_jump_back_does_not_extend_a_lease_beyond_one_ttl(
    leases, fc, plat, root
) -> None:
    leases.acquire("poll")
    fc.step_wall(-86400)  # clock steps back a day; the stored lease now looks from the future
    with pytest.raises(lz.LeaseHeld):
        other(root, fc, plat).acquire("poll")
    fc.advance(301)
    other(root, fc, plat).acquire("poll")


def test_release_then_acquire_is_immediate_and_fence_keeps_growing(leases) -> None:
    fences = []
    for _ in range(3):
        lease = leases.acquire("poll")
        fences.append(lease.fence)
        assert leases.release(lease) is True
    assert fences == [1, 2, 3]


def test_released_lease_cannot_be_renewed_or_released_again(leases) -> None:
    lease = leases.acquire("poll")
    assert leases.release(lease)
    with pytest.raises(lz.LeaseLost):
        leases.renew(lease)
    assert leases.release(lease) is False


def test_release_of_a_stolen_lease_does_not_free_the_thief(leases, fc, plat, root, db) -> None:
    old = leases.acquire("poll")
    fc.advance(301)
    thief = other(root, fc, plat)
    new = thief.acquire("poll")
    assert leases.release(old) is False
    assert row(db, "poll")["token"] == new.token
    thief.renew(new)


@pytest.mark.parametrize("bad", ["", " ", "a b", "a\nb", "a" * 201, "é", "x;DROP", "'"])
def test_bad_lease_names_are_rejected(leases, bad) -> None:
    with pytest.raises(StoreInputError):
        leases.acquire(bad)


def test_round_lease_name_is_prefixed_and_validated() -> None:
    assert lz.round_lease_name(ROUND1) == f"round:{ROUND1}"
    with pytest.raises(StoreInputError):
        lz.round_lease_name("bad id")


def test_bad_ttl_is_rejected(db, fc, plat) -> None:
    for ttl in (0, -1, float("nan"), float("inf"), True):
        with pytest.raises(StoreInputError):
            lz.Leases(db, clock=fc.clock(), platform=plat, ttl=ttl)  # type: ignore[arg-type]


def test_malformed_stored_row_fails_loudly(leases, db) -> None:
    leases.acquire("poll")
    db.conn.execute("UPDATE leases SET expires_at = 'garbage'")
    with pytest.raises(StoreCorrupt):
        leases.acquire("poll")
    db.conn.execute("UPDATE leases SET expires_at = '2026-03-04T05:11:07.000000Z', token = 'x'")
    with pytest.raises(StoreCorrupt):
        leases.acquire("poll")


def test_inspect_reports_holder_without_changing_it(leases, db) -> None:
    assert leases.inspect("poll") is None
    lease = leases.acquire("poll")
    info = leases.inspect("poll")
    assert info is not None
    assert (info.held, info.fence, info.holder_pid) == (True, 1, 4242)
    leases.release(lease)
    info = leases.inspect("poll")
    assert info is not None and info.held is False and info.fence == 1


# --- renew and ensure_held -------------------------------------------------------------


def test_renew_extends_expiry(leases, db, fc) -> None:
    lease = leases.acquire("poll")
    fc.advance(60)
    leases.renew(lease)
    assert row(db, "poll")["expires_at"] == "2026-03-04T05:12:07.000000Z"
    assert row(db, "poll")["renewed_at"] == "2026-03-04T05:07:07.000000Z"


def test_renew_after_expiry_succeeds_if_nobody_took_it(leases, fc) -> None:
    lease = leases.acquire("poll")
    fc.advance(1000)
    leases.renew(lease)


def test_renew_after_takeover_fails_loudly_and_changes_nothing(leases, db, fc, plat, root) -> None:
    old = leases.acquire("poll")
    plat.alive.discard((4242, "linux:boot:100"))
    new = other(root, fc, plat).acquire("poll")
    before = tuple(row(db, "poll").values())
    with pytest.raises(lz.LeaseLost):
        leases.renew(old)
    assert tuple(row(db, "poll").values()) == before
    assert row(db, "poll")["token"] == new.token


def test_ensure_held_self_fences_on_local_monotonic_age(leases, fc) -> None:
    lease = leases.acquire("poll")
    fc.advance(299)
    leases.ensure_held(lease)
    fc.advance(2)
    with pytest.raises(lz.LeaseLost):
        leases.ensure_held(lease)


def test_ensure_held_ignores_wall_clock_jumps(leases, fc) -> None:
    lease = leases.acquire("poll")
    fc.step_wall(10_000)  # the wall clock says expired; the process has only run 0 s
    leases.ensure_held(lease)


def test_renew_resets_local_age(leases, fc) -> None:
    lease = leases.acquire("poll")
    fc.advance(250)
    leases.renew(lease)
    fc.advance(250)
    leases.ensure_held(lease)


def test_local_age_is_taken_before_the_database_call(db, plat) -> None:
    """The monotonic stamp is sampled before the transaction, so never later than persisted."""

    class InTransaction(FakeClock):
        def wall(self) -> datetime:
            self.mono += 5  # the wall clock is read inside the transaction: time passes there
            return self.now

    s = InTransaction()
    lz_ = lz.Leases(db, clock=s.clock(), platform=plat)
    before = s.mono
    lease = lz_.acquire("poll")
    assert lease.local_renewed == before
    assert lease.local_renewed < s.monotonic()
    before = s.mono
    lz_.renew(lease)
    assert lease.local_renewed == before
    assert lease.local_renewed < s.monotonic()


def test_ensure_held_detects_takeover_in_the_database(leases, fc, plat, root) -> None:
    old = leases.acquire("poll")
    fc.advance(301)
    other(root, fc, plat).acquire("poll")
    fc.advance(-0)  # local age is also stale here; make it fresh to isolate the token check
    old.local_renewed = fc.monotonic()
    with pytest.raises(lz.LeaseLost):
        leases.ensure_held(old)


# --- store busy is not a lease problem -------------------------------------------------


def test_lock_held_elsewhere_is_store_busy_not_lease_held(root, fc, plat) -> None:
    with Store.open(root, busy_timeout_ms=20) as a, Store.open(root, busy_timeout_ms=20) as b:
        a.conn.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(StoreBusy):
                lz.Leases(b, clock=fc.clock(), platform=plat).acquire("poll")
        finally:
            a.conn.execute("ROLLBACK")


# --- compare-and-set -------------------------------------------------------------------


@pytest.fixture
def rnd(db: Store) -> str:
    add_item(db)
    return add_round(db)


def round_row(db: Store, round_id: str = ROUND1):
    return _one(db, "SELECT * FROM rounds WHERE id = ?", (round_id,))


def test_commit_applies_updates_and_bumps_rev(leases, db, rnd, fc) -> None:
    new_rev = leases.commit_round(
        rnd, expected_rev=0, expected_state="queued", updates={"state": "running", "phase": "p"}
    )
    r = round_row(db)
    assert new_rev == 1 and r["rev"] == 1
    assert (r["state"], r["phase"]) == ("running", "p")
    assert r["updated_at"] == "2026-03-04T05:06:07.000000Z"


def test_commit_with_stale_rev_loses_and_changes_nothing(leases, db, rnd) -> None:
    leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates={"phase": "a"})
    before = tuple(round_row(db).values())
    with pytest.raises(lz.CasLost) as info:
        leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates={"phase": "b"})
    assert tuple(round_row(db).values()) == before
    assert info.value.details["round_id"] == rnd
    assert info.value.details["state"] == "queued"
    assert info.value.details["rev"] == 1


def test_commit_with_wrong_state_loses(leases, db, rnd) -> None:
    with pytest.raises(lz.CasLost):
        leases.commit_round(rnd, expected_rev=0, expected_state="running", updates={"phase": "b"})
    assert round_row(db)["rev"] == 0


@pytest.mark.parametrize("terminal", ["posted", "failed", "rejected", "closed"])
def test_terminal_rounds_are_immutable(leases, db, terminal) -> None:
    add_item(db)
    rid = add_round(db, state=terminal)
    with pytest.raises(lz.CasLost) as info:
        leases.commit_round(rid, expected_rev=0, expected_state=terminal, updates={"phase": "x"})
    assert info.value.details["terminal"] is True
    assert round_row(db, rid)["phase"] is None


def test_commit_to_missing_round_is_not_found(leases) -> None:
    with pytest.raises(RefNotFound):
        leases.commit_round(
            "rw-zzzzzzzz#1", expected_rev=0, expected_state="queued", updates={"phase": "x"}
        )


@pytest.mark.parametrize(
    "updates",
    [
        {},
        {"rev": 99},
        {"id": "other"},
        {"item_id": "rw-x"},
        {"n": 7},
        {"created_at": "2020-01-01T00:00:00.000000Z"},
        {"updated_at": "2020-01-01T00:00:00.000000Z"},
        {"nope": 1},
        {"phase = 'x', rev": 1},
        {"phase": ["list"]},
        {"phase": 1.5},
        {1: "x"},
    ],
)
def test_bad_updates_are_rejected_before_any_write(leases, db, rnd, updates) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates=updates)
    assert round_row(db)["rev"] == 0


@pytest.mark.parametrize("rev", [-1, True, 1.0, "0", None])
def test_bad_expected_rev_is_rejected(leases, rnd, rev) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(rnd, expected_rev=rev, expected_state="queued", updates={"phase": "x"})


def test_constraint_violation_rolls_back_and_keeps_rev(leases, db, rnd) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates={"tier": 9})
    assert round_row(db)["rev"] == 0 and round_row(db)["tier"] is None


def test_injection_shaped_values_are_data(leases, db, rnd) -> None:
    evil = "x'; DROP TABLE rounds; --"
    leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates={"phase": evil})
    assert round_row(db)["phase"] == evil


def test_commit_with_lease_requires_it_to_be_held(leases, db, rnd, fc, plat, root) -> None:
    old = leases.acquire(lz.round_lease_name(rnd))
    fc.advance(301)
    other(root, fc, plat).acquire(lz.round_lease_name(rnd))
    old.local_renewed = fc.monotonic()
    with pytest.raises(lz.LeaseLost):
        leases.commit_round(
            rnd, expected_rev=0, expected_state="queued", updates={"phase": "x"}, lease=old
        )
    assert round_row(db)["rev"] == 0


def test_commit_with_lease_self_fences_on_local_age(leases, db, rnd, fc) -> None:
    lease = leases.acquire(lz.round_lease_name(rnd))
    fc.advance(400)
    with pytest.raises(lz.LeaseLost):
        leases.commit_round(
            rnd, expected_rev=0, expected_state="queued", updates={"phase": "x"}, lease=lease
        )
    assert round_row(db)["rev"] == 0


def test_commit_with_held_lease_succeeds(leases, db, rnd) -> None:
    lease = leases.acquire(lz.round_lease_name(rnd))
    leases.commit_round(
        rnd, expected_rev=0, expected_state="queued", updates={"phase": "x"}, lease=lease
    )
    assert round_row(db)["phase"] == "x"


def test_lease_loss_wins_over_cas_loss(leases, db, rnd, fc) -> None:
    lease = leases.acquire(lz.round_lease_name(rnd))
    leases.release(lease)
    with pytest.raises(lz.LeaseLost):
        leases.commit_round(
            rnd, expected_rev=5, expected_state="x", updates={"phase": "x"}, lease=lease
        )


def test_commit_inside_a_caller_transaction_joins_it(leases, db, rnd) -> None:
    with pytest.raises(RuntimeError):
        with db.transaction():
            leases.commit_round(
                rnd, expected_rev=0, expected_state="queued", updates={"phase": "x"}
            )
            raise RuntimeError("caller aborts")
    assert round_row(db)["rev"] == 0


# --- heartbeat -------------------------------------------------------------------------


def test_beat_renews_and_reports_ok(leases, db, fc) -> None:
    lease = leases.acquire("poll")
    hb = lz.Heartbeat(lambda: leases, lease, interval=0.01)
    fc.advance(60)
    assert hb.beat() is True
    assert row(db, "poll")["renewed_at"] == "2026-03-04T05:07:07.000000Z"


def test_beat_after_takeover_marks_lost_and_calls_back(leases, fc, plat, root) -> None:
    old = leases.acquire("poll")
    fc.advance(301)
    other(root, fc, plat).acquire("poll")
    seen: list[lz.LeaseLost] = []
    hb = lz.Heartbeat(lambda: leases, old, interval=0.01, on_lost=seen.append)
    assert hb.beat() is False
    assert hb.lost.is_set() and len(seen) == 1
    assert isinstance(hb.error, lz.LeaseLost)


def test_beat_store_busy_is_transient_until_local_age_runs_out(db, fc, plat, root) -> None:
    leases = lz.Leases(db, clock=fc.clock(), platform=plat)
    lease = leases.acquire("poll")

    class Busy:
        def renew(self, lease):  # type: ignore[no-untyped-def]
            raise StoreBusy("locked")

    hb = lz.Heartbeat(lambda: Busy(), lease, interval=0.01, clock=fc.clock())  # type: ignore[arg-type,return-value]
    fc.advance(60)
    assert hb.beat() is True and not hb.lost.is_set()
    fc.advance(250)
    assert hb.beat() is False and hb.lost.is_set()
    assert isinstance(hb.error, lz.LeaseLost)


def test_heartbeat_thread_keeps_lease_and_stops_on_loss(root) -> None:
    store = Store.open(root)
    real = lz.Leases(store)
    lease = real.acquire("poll")
    lost_event = threading.Event()
    hb = lz.Heartbeat(
        lambda: lz.Leases(Store.open(root)), lease, interval=0.02,
        on_lost=lambda e: lost_event.set(), close_when_done=True,
    )  # fmt: skip
    hb.start()
    try:
        seen = {str(row(store, "poll")["renewed_at"])}
        deadline = time.monotonic() + 5
        while len(seen) < 4 and time.monotonic() < deadline:  # the first stamp plus 3 renewals
            seen.add(str(row(store, "poll")["renewed_at"]))
            time.sleep(0.005)
        assert len(seen) >= 4, "the heartbeat did not renew three times within 5 s"
        assert not hb.lost.is_set()
        store.conn.execute("UPDATE leases SET token = '9.stolen'")
        assert lost_event.wait(5)
    finally:
        hb.stop()
    assert isinstance(hb.error, lz.LeaseLost)
    store.close()


def test_heartbeat_stop_is_idempotent_and_bounded(root) -> None:
    store = Store.open(root)
    real = lz.Leases(store)
    lease = real.acquire("poll")
    hb = lz.Heartbeat(lambda: lz.Leases(Store.open(root)), lease, interval=30)
    hb.start()
    started = time.monotonic()
    hb.stop()
    hb.stop()
    assert time.monotonic() - started < 5
    store.close()


# --- real platform ---------------------------------------------------------------------


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_system_platform_identity_and_liveness_for_this_process() -> None:
    p = lz.SystemPlatform()
    me = p.identity()
    assert me.pid == os.getpid()
    assert me.start.startswith("linux:")
    assert p.is_alive(me.pid, me.start)
    assert not p.is_alive(me.pid, me.start + "0")  # pid reuse: start time differs
    assert not p.is_alive(0, me.start)
    assert not p.is_alive(-5, me.start)


def test_system_platform_unverified_start_falls_back_to_pid_check() -> None:
    p = lz.SystemPlatform()
    assert p.is_alive(os.getpid(), lz.UNVERIFIED_START)


# --- real processes --------------------------------------------------------------------


def clean_env() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "HOME": os.environ["HOME"],
        "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
    }


def spawn(mode: str, root: Path, go: Path, out: Path, *extra: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-I", str(WORKER), mode, str(root), str(go), str(out), *extra],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=clean_env(),
    )


def reap(procs: list[subprocess.Popen[bytes]]) -> None:
    """Kill and reap exactly the handles this test started."""
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
    for proc in procs:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            pass


def wait_file(path: Path, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.01)


def test_many_processes_steal_one_expired_lease_exactly_one_wins(root, tmp_path: Path) -> None:
    with Store.open(root) as store:
        leases = lz.Leases(store, ttl=300)
        leases.acquire("poll")
        # Make it expired; the holder (this test process) is alive, only the expiry frees it.
        store.conn.execute(
            "UPDATE leases SET renewed_at = '2020-01-01T00:00:00.000000Z',"
            " expires_at = '2020-01-01T00:05:00.000000Z'"
        )
    go, finish = tmp_path / "go", tmp_path / "finish"
    outs = [tmp_path / f"out{i}.json" for i in range(6)]
    procs = [spawn("acquire", root, go, o, "poll", str(finish)) for o in outs]
    try:
        go.write_text("1")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if sum(p.poll() is not None for p in procs) >= 5 and any(o.exists() for o in outs):
                break
            time.sleep(0.02)
        results = [json.loads(o.read_text()) for o in outs if o.exists()]
        winners = [r for r in results if r["won"]]
        finish.write_text("1")
        for p in procs:
            p.wait(timeout=30)
        assert len(results) == 6
        assert len(winners) == 1
        assert winners[0]["fence"] == 2
        assert all(p.returncode == 0 for p in procs)
    finally:
        reap(procs)


def test_lease_of_a_killed_process_is_recovered_without_waiting_for_expiry(
    root, tmp_path: Path
) -> None:
    go, out = tmp_path / "go", tmp_path / "out.json"
    go.write_text("1")
    proc = spawn("hold", root, go, out, "poll")
    try:
        wait_file(out)
        with Store.open(root) as store:
            leases = lz.Leases(store)
            with pytest.raises(lz.LeaseHeld):
                leases.acquire("poll")
            os.kill(proc.pid, signal.SIGKILL)  # the exact handle we started
            # Unreaped (zombie) holders count as dead too.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    new = leases.acquire("poll")
                except lz.LeaseHeld:
                    time.sleep(0.02)
                else:
                    break
            else:
                pytest.fail("lease of a dead holder was never recovered")
            assert new.fence == 2
    finally:
        reap([proc])


def test_concurrent_cas_increments_lose_no_update(root, tmp_path: Path) -> None:
    with Store.open(root) as store:
        add_item(store)
        rid = add_round(store)
    go = tmp_path / "go"
    outs = [tmp_path / f"inc{i}.json" for i in range(4)]
    procs = [spawn("increment", root, go, o, rid, "15") for o in outs]
    try:
        go.write_text("1")
        for p in procs:
            assert p.wait(timeout=120) == 0
        with Store.open(root) as store:
            r = _one(store, "SELECT rev, attempt FROM rounds WHERE id = ?", (rid,))
        assert r["attempt"] == 60
        assert r["rev"] == 60
        assert sum(json.loads(o.read_text())["done"] for o in outs) == 60
    finally:
        reap(procs)


# --- acceptance: a long blocking call and a lost lease ---------------------------------


def test_lease_survives_a_twenty_minute_blocking_call_with_a_beat_every_minute(
    leases, fc, plat, root
) -> None:
    """AC1 (simulated clock): nobody takes the lease while the heartbeat renews it."""
    lease = leases.acquire(lz.round_lease_name(ROUND1))
    hb = lz.Heartbeat(lambda: leases, lease, interval=60, clock=fc.clock())
    rival = other(root, fc, plat)
    for _ in range(20):
        fc.advance(60)
        assert hb.beat() is True
        with pytest.raises(lz.LeaseHeld):
            rival.acquire(lz.round_lease_name(ROUND1))
        info = leases.inspect(lz.round_lease_name(ROUND1))
        assert info is not None and info.held
    leases.ensure_held(lease)
    assert not hb.lost.is_set()


def _pid_gone(pid: int) -> bool:
    """No such process, or only a zombie awaiting its reaper."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return True
    return text.rpartition(")")[2].split()[0] in ("Z", "X")


_CHILD = (
    "import os, subprocess, sys, time\n"
    "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(f'{os.getpid()} {g.pid}')\n"
    "time.sleep(120)\n"
)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_lost_heartbeat_cancels_the_real_child_and_the_stale_holder_writes_nothing(
    root, tmp_path: Path
) -> None:
    """AC3: the cancel event is the heartbeat's lost; the group dies; nothing commits."""
    store = Store.open(root)
    add_item(store)
    rid = add_round(store)
    real = lz.Leases(store)
    lease = real.acquire(lz.round_lease_name(rid))
    before = tuple(round_row(store, rid).values())
    hb = lz.Heartbeat(
        lambda: lz.Leases(Store.open(root)), lease, interval=0.02, close_when_done=True
    )
    pids = tmp_path / "pids"
    results: list[gateway.Result] = []
    caller = threading.Thread(
        target=lambda: results.append(
            gateway.run([sys.executable, "-c", _CHILD, str(pids)], timeout=60, cancel=hb.lost)
        )
    )
    hb.start()
    caller.start()
    try:
        wait_file(pids)
        child, grandchild = (int(x) for x in pids.read_text().split())
        assert hb.lost.wait(0.2) is False  # the lease is renewed while the child runs
        store.conn.execute("UPDATE leases SET token = '9.taken' WHERE name = ?", (lease.name,))
        assert hb.lost.wait(10)
        caller.join(timeout=20)
        assert not caller.is_alive()
        assert results[0].outcome is gateway.Outcome.CANCELLED
        deadline = time.monotonic() + 10
        while not (_pid_gone(child) and _pid_gone(grandchild)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _pid_gone(child) and _pid_gone(grandchild)
        with pytest.raises(lz.LeaseLost):
            real.commit_round(
                rid, expected_rev=0, expected_state="queued", updates={"phase": "x"}, lease=lease
            )
        assert tuple(round_row(store, rid).values()) == before
    finally:
        hb.stop()
        for pid in (locals().get("child"), locals().get("grandchild")):
            if pid and not _pid_gone(pid):  # pragma: no cover
                os.kill(pid, signal.SIGKILL)  # exact pids this test started
        store.close()


# --- two writers behind a barrier --------------------------------------------------------


def test_two_writers_from_the_same_rev_exactly_one_wins(root) -> None:
    with Store.open(root) as store:
        add_item(store)
        rid = add_round(store)
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def writer(phase: str) -> None:
        with Store.open(root) as s:
            lz_ = lz.Leases(s)
            barrier.wait(timeout=10)
            try:
                outcomes.append(
                    lz_.commit_round(
                        rid, expected_rev=0, expected_state="queued", updates={"phase": phase}
                    )
                )
            except lz.CasLost as error:
                outcomes.append(error)

    threads = [threading.Thread(target=writer, args=(p,)) for p in ("a", "b")]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)
    wins = [o for o in outcomes if o == 1 and not isinstance(o, Exception)]
    losses = [o for o in outcomes if isinstance(o, lz.CasLost)]
    assert len(wins) == 1 and len(losses) == 1
    assert losses[0].details["rev"] == 1
    with Store.open(root) as store:
        assert round_row(store, rid)["rev"] == 1


# --- SQL construction guard and column validation ---------------------------------------


def test_every_execute_in_leases_takes_a_constant_or_one_named_exception() -> None:
    """No SQL text is built from input: ``execute`` gets a literal or an UPPER_CASE constant.

    The one exception is ``sql`` in ``commit_round``, whose column names are validated against
    ``PRAGMA table_info(rounds)`` by ``_checked_updates`` and double-quoted.
    """
    source = Path(lz.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    found = 0
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("execute", "executemany", "executescript")
            ):
                continue
            found += 1
            assert node.args, f"execute() in {func.name} line {node.lineno} has no arguments"
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                continue
            if isinstance(first, ast.Name) and first.id.lstrip("_").isupper():
                continue
            assert (
                isinstance(first, ast.Name) and first.id == "sql" and func.name == "commit_round"
            ), f"execute() in {func.name} line {node.lineno} is not a constant"
            assigned = [
                n.value
                for n in ast.walk(func)
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "sql" for t in n.targets)
            ]
            assert assigned and all(
                isinstance(v, (ast.JoinedStr, ast.Constant)) for v in assigned
            ), "commit_round's sql must be built by an f-string or constant"
    assert found > 0


@pytest.mark.parametrize(
    "column", ["nope", "rev", "updated_at", 'ph"ase', "pha se", "REV", "Phase", "phase;", ""]
)
def test_unknown_protected_or_odd_columns_are_refused_before_any_statement(
    leases, db, rnd, column
) -> None:
    statements: list[str] = []
    db.conn.set_trace_callback(statements.append)
    try:
        with pytest.raises(StoreInputError):
            leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates={column: "x"})
    finally:
        db.conn.set_trace_callback(None)
    assert not any(s.lstrip().upper().startswith("UPDATE") for s in statements)
    assert round_row(db)["rev"] == 0


# --- a damaged leases row ---------------------------------------------------------------


def test_huge_holder_pid_in_a_row_is_a_corrupt_row(leases, db) -> None:
    leases.acquire("poll")
    db.conn.execute("UPDATE leases SET holder_pid = ?", (2**40,))
    with pytest.raises(StoreCorrupt) as info:
        leases.acquire("poll")
    assert info.value.reason == "lease_row_invalid"
    with pytest.raises(StoreCorrupt):
        leases.inspect("poll")


def test_system_platform_never_raises_for_an_out_of_range_pid() -> None:
    assert lz.SystemPlatform().is_alive(2**40, "linux:x:1") is False


# --- out-of-range inputs ------------------------------------------------------------------


@pytest.mark.parametrize(
    "updates",
    [
        {"attempt": 2**63},
        {"attempt": -(2**63) - 1},
        {"phase": "\ud800"},
        {"phase": "ok\udfff"},
    ],
)
def test_out_of_range_values_are_input_errors_and_change_nothing(leases, db, rnd, updates) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(rnd, expected_rev=0, expected_state="queued", updates=updates)
    assert round_row(db)["rev"] == 0


def test_signed_64_bit_extremes_are_accepted(leases, db, rnd) -> None:
    leases.commit_round(
        rnd, expected_rev=0, expected_state="queued", updates={"attempt": 2**63 - 1}
    )
    assert round_row(db)["attempt"] == 2**63 - 1


@pytest.mark.parametrize("rev", [2**63, 2**64])
def test_huge_expected_rev_is_an_input_error(leases, rnd, rev) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(rnd, expected_rev=rev, expected_state="queued", updates={"phase": "x"})


def test_unencodable_expected_state_is_an_input_error(leases, rnd) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(rnd, expected_rev=0, expected_state="\ud800", updates={"phase": "x"})


def test_ttl_is_capped(db, fc, plat) -> None:
    lz.Leases(db, clock=fc.clock(), platform=plat, ttl=86400)
    with pytest.raises(StoreInputError):
        lz.Leases(db, clock=fc.clock(), platform=plat, ttl=86401)


def test_round_ids_follow_the_shared_grammar() -> None:
    for bad in ("rw-abcdefgh#0", "rw-abcdefgh#01", "rw-abcdefgh", "round 1", "x#1"):
        with pytest.raises(StoreInputError):
            lz.round_lease_name(bad)


def test_commit_round_checks_the_round_id_grammar(leases) -> None:
    with pytest.raises(StoreInputError):
        leases.commit_round(
            "rw-abcdefgh#01", expected_rev=0, expected_state="queued", updates={"phase": "x"}
        )


# --- default clock ------------------------------------------------------------------------


def test_default_monotonic_clock_is_callable_and_never_goes_back() -> None:
    first = lz.SYSTEM_CLOCK.monotonic()
    second = lz.SYSTEM_CLOCK.monotonic()
    assert isinstance(first, float) and second >= first
    if sys.platform.startswith("linux"):  # counts suspend, unlike time.monotonic
        assert abs(second - time.clock_gettime(time.CLOCK_BOOTTIME)) < 5


# --- heartbeat parameters and failure containment ---------------------------------------


@pytest.mark.parametrize(
    "interval", [float("nan"), float("inf"), 299, 151, 300, 301, 86401, 0, -1, True]
)
def test_heartbeat_interval_must_be_finite_and_at_most_half_the_ttl(leases, interval) -> None:
    lease = leases.acquire("poll")
    with pytest.raises(StoreInputError):
        lz.Heartbeat(lambda: leases, lease, interval=interval)  # type: ignore[arg-type]


def test_heartbeat_interval_of_half_the_ttl_is_accepted(leases) -> None:
    lease = leases.acquire("poll")
    assert lz.Heartbeat(lambda: leases, lease, interval=150).interval == 150.0


def test_any_exception_in_the_heartbeat_loop_is_a_loss(leases) -> None:
    lease = leases.acquire("poll")
    seen: list[lz.LeaseLost] = []
    hb = lz.Heartbeat(lambda: leases, lease, interval=0.01, on_lost=seen.append)

    class Broken:
        def wait(self, timeout: float) -> bool:
            raise RuntimeError("wait broke")

        def set(self) -> None:
            pass

        def is_set(self) -> bool:
            return False

    hb._stop = Broken()  # type: ignore[assignment]
    hb._run()
    assert hb.lost.is_set() and len(seen) == 1
    assert isinstance(hb.error, lz.LeaseLost)


def test_a_beat_after_stop_does_not_cancel_a_finished_call(leases, db) -> None:
    lease = leases.acquire("poll")
    called: list[lz.LeaseLost] = []
    hb = lz.Heartbeat(lambda: leases, lease, interval=0.01, on_lost=called.append)
    leases.release(lease)  # released first ...
    hb.stop()  # ... then stopped: a beat racing the two must stay silent
    assert hb.beat() is False
    assert not hb.lost.is_set() and called == [] and hb.error is None


def test_on_lost_exceptions_are_contained_and_recorded(leases, fc, plat, root) -> None:
    old = leases.acquire("poll")
    fc.advance(301)
    other(root, fc, plat).acquire("poll")

    def boom(error: lz.LeaseLost) -> None:
        raise ValueError("callback broke")

    hb = lz.Heartbeat(lambda: leases, old, interval=0.01, on_lost=boom)
    assert hb.beat() is False
    assert hb.lost.is_set()
    assert isinstance(hb.callback_error, ValueError)
