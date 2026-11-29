"""Worker process for the launch race and signal tests (run as a script, never collected).

Usage: ``launch_worker.py <state root> <config> <go file> <out file>``. Waits (bounded) for the
go file, then launches every queued round and writes one JSON line: the pid and one status per
round. SIGTERM unwinds as the CLI's does, so the gateway kills its call's process group.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from review_watch import cli
from review_watch import launch as lc
from review_watch.config import load_config
from review_watch.leases import Leases
from review_watch.rounds import Rounds
from review_watch.store import Store


def main() -> None:
    root, config, go, out = sys.argv[1:5]
    loaded = load_config(config)
    store = Store.open(root, busy_timeout_ms=30_000)
    leases = Leases(store)
    settings = lc.LaunchSettings.from_config(loaded, Path(root))
    launcher = lc.Launcher(store, leases, Rounds(store, leases), settings, loaded)
    deadline = time.monotonic() + 30
    while not Path(go).exists():
        if time.monotonic() > deadline:
            raise SystemExit("no go file")
        time.sleep(0.005)
    with cli._signals_unwind():  # pyright: ignore[reportPrivateUsage]
        report = launcher.launch_queued()
    Path(out).write_text(
        json.dumps(
            {"pid": __import__("os").getpid(), "statuses": [r.status for r in report.results]}
        )
        + "\n"
    )


main()
