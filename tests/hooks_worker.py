"""Worker process for the outbox race tests (run as a script, never collected).

Usage: ``hooks_worker.py <state root> <go file> <out file> <hook command> [noclaim]``. Waits
(bounded) for the go file, runs one delivery pass with one ``post-draft`` hook and writes one
JSON line with the report. ``noclaim`` replaces the claim with a no-op: the mutation that the
race test must see fail (two deliveries of one row).
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from review_watch import hooks
from review_watch.leases import Lease, Leases
from review_watch.store import Store


class _NoClaim(hooks.OutboxDeliverer):
    def _claim(self) -> Lease | None:
        return Lease("outbox", "0.fake", 0, 300.0, 0, "fake")

    def _unclaim(self, lease: Lease) -> None:
        return None

    def _keep_alive(self, lease: Lease) -> None:
        return None

    def _still_ours(self, lease: Lease) -> bool:
        return True


def main() -> None:
    root, go, out, command = sys.argv[1:5]
    mutated = len(sys.argv) > 5 and sys.argv[5] == "noclaim"
    store = Store.open(root, busy_timeout_ms=30_000)
    spec = hooks.HookSpec("post-draft", command, 30.0)
    hook_set = hooks.HookSet({"post-draft": (spec,)})
    cls = _NoClaim if mutated else hooks.OutboxDeliverer
    deliverer = cls(store, Leases(store), hook_set)
    deadline = time.monotonic() + 30
    while not Path(go).exists():
        if time.monotonic() > deadline:
            raise SystemExit("no go file")
        time.sleep(0.005)
    report = deliverer.run()
    Path(out).write_text(json.dumps(asdict(report)))


main()
