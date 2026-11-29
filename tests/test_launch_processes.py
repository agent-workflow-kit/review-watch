"""Launch across real processes (#22): a race for one round, and SIGTERM during a launch."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.launch_harness import Env, make_env

WORKER = Path(__file__).parent / "launch_worker.py"


def spawn(e: Env, name: str, go: Path) -> tuple[subprocess.Popen[bytes], Path]:
    out = e.root.parent / f"{name}.json"
    proc = subprocess.Popen(
        [sys.executable, "-I", str(WORKER), str(e.root), str(e.config), str(go), str(out)],
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    return proc, out


def test_two_pollers_racing_launch_one_round_exactly_once(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    rids = [e.new_round(n)[1] for n in (1, 2, 3)]
    e.db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    go = tmp_path / "go"
    procs = [spawn(e, f"w{i}", go) for i in range(3)]
    go.write_text("go")
    for proc, _ in procs:
        assert proc.wait(timeout=120) == 0
    pids = {json.loads(out.read_text())["pid"] for _, out in procs}
    assert len(pids) == 3  # three distinct processes raced
    runs = [c for c in e.rr.calls if c.extra.get("command") == "run"]
    # launches are serialized (nothing waits): a racer that finds the slot busy gives up for
    # this cycle, so one or two rounds start, never more than max_concurrent, never one twice
    labelled = [a for c in runs for a in c.argv if a.startswith("rw-item=")]
    assert 1 <= len(runs) <= 2 and len(set(labelled)) == len(labelled)
    assert len({c.pid for c in runs}) == len(runs)  # the fake's own PIDs: one process per run
    running = [r for r in rids if e.row(r)["state"] == "running"]
    assert len(running) == len(runs)
    # the next cycle fills the free slot and no more
    e.launcher.launch_queued()
    assert len([c for c in e.rr.calls if c.extra.get("command") == "run"]) == 2
    assert sorted(e.row(r)["state"] for r in rids) == ["queued", "running", "running"]


def test_sigterm_during_a_launch_leaves_no_lease_and_no_run(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario("launch_hangs"))
    _, rid = e.new_round()
    go = tmp_path / "go"
    proc, _ = spawn(e, "t", go)
    go.write_text("go")
    deadline = time.monotonic() + 60
    while not [c for c in e.rr.calls if c.extra.get("command") == "run"]:
        assert time.monotonic() < deadline and proc.poll() is None
        time.sleep(0.05)
    os.kill(proc.pid, signal.SIGTERM)
    assert proc.wait(timeout=60) != 0
    row = e.row(rid)
    assert row["state"] == "queued" and row["attempt"] == 0
    lease = e.db.conn.execute("SELECT token FROM leases WHERE name LIKE 'round:%'").fetchone()
    assert lease is None or lease[0].endswith(".released")
    # the killed call is gone and the next launch makes exactly one run
    e.rr.set_scenario(fr.world())
    assert e.launcher.launch(rid).status == "started"
