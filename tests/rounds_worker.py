"""Worker process for the concurrent round tests (run as a script, never collected).

Usage: ``rounds_worker.py <state root> <go file> <out file> <max_rounds> <item id>...``. Waits
(bounded) for the go file, then tries to create the first round of every listed item (an open
item with no round, read just now) and writes one JSON line: the pid and one outcome per item.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from review_watch import rounds as rz
from review_watch.leases import Leases
from review_watch.store import Store

SHA = "a" * 40


def main() -> None:
    root, go, out, cap = sys.argv[1:5]
    ids = sys.argv[5:]
    store = Store.open(root, busy_timeout_ms=30_000)
    book = rz.Rounds(store, Leases(store))
    deadline = time.monotonic() + 30
    while not Path(go).exists():
        if time.monotonic() > deadline:
            raise SystemExit("no go file")
        time.sleep(0.005)
    outcomes: list[str] = []
    for item_id in ids:
        item = book.items.get(item_id)
        try:
            result = book.create(
                item_id,
                "first_sight",
                expect_item_state=item.state,
                expect_item_rev=item.rev,
                head_sha=SHA,
                base_ref="main",
                tier=1,
                tier_reasons=("lines_medium",),
                max_rounds=int(cap),
            )
        except rz.RoundBusy:
            outcomes.append("busy")
        else:
            outcomes.append(type(result).__name__)
    Path(out).write_text(json.dumps({"pid": os.getpid(), "outcomes": outcomes}))


main()
