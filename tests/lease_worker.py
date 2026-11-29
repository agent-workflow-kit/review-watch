"""Worker process for the multi-process lease tests (run as a script, never collected).

Usage: ``lease_worker.py <mode> <state root> <go file> <out file> [args...]``. Every mode waits
(bounded) for the go file so the workers start their contended step together, then prints one
JSON line to the out file.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from review_watch import leases as lz
from review_watch.store import Store

GO_WAIT_SECONDS = 30.0


def wait_for_go(go: Path) -> None:
    deadline = time.monotonic() + GO_WAIT_SECONDS
    while not go.exists():
        if time.monotonic() > deadline:
            raise SystemExit("no go file")
        time.sleep(0.005)


def main() -> None:
    mode, root, go, out = sys.argv[1:5]
    extra = sys.argv[5:]
    store = Store.open(root, busy_timeout_ms=20_000)
    leases = lz.Leases(store)
    result: dict[str, object] = {"pid": os.getpid()}
    wait_for_go(Path(go))
    if mode == "acquire":
        try:
            lease = leases.acquire(extra[0])
        except lz.LeaseHeld:
            result["won"] = False
        else:
            result.update(won=True, fence=lease.fence)
            # Hold the lease (and stay alive) until the parent has read every result.
            Path(out).with_suffix(".won").write_text("1")
            Path(out).write_text(json.dumps(result))
            deadline = time.monotonic() + 60
            while not Path(extra[1]).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            return
    elif mode == "hold":
        lease = leases.acquire(extra[0])
        result.update(won=True, fence=lease.fence)
        Path(out).write_text(json.dumps(result))
        time.sleep(60)  # the parent kills this exact process
        return
    elif mode == "increment":
        round_id, count = extra[0], int(extra[1])
        done = lost = 0
        while done < count:
            row = store.conn.execute(
                "SELECT rev, state, attempt FROM rounds WHERE id = ?", (round_id,)
            ).fetchone()
            try:
                leases.commit_round(
                    round_id,
                    expected_rev=row[0],
                    expected_state=row[1],
                    updates={"attempt": row[2] + 1},
                )
            except lz.CasLost:
                lost += 1
                continue
            done += 1
        result.update(done=done, lost=lost)
    Path(out).write_text(json.dumps(result))


if __name__ == "__main__":
    main()
