"""Worker process for the item transition race test (run as a script, never collected).

Usage: ``items_race_worker.py <state root> <go file> <out file> <item id> <rev>``. Waits (bounded)
for the go file, tries ``open -> closed`` against the given ``rev`` and writes the outcome
(``won`` or ``cas_lost``) to the out file.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from review_watch.items import ItemCasLost, Items
from review_watch.store import Store


def main() -> None:
    root, go, out, item_id, rev = sys.argv[1:6]
    store = Store.open(root, busy_timeout_ms=30_000)
    book = Items(store)
    deadline = time.monotonic() + 30
    while not Path(go).exists():
        if time.monotonic() > deadline:
            raise SystemExit("no go file")
        time.sleep(0.005)
    try:
        book.transition(item_id, "closed", "pr_closed", expect_state="open", expect_rev=int(rev))
        outcome = "won"
    except ItemCasLost:
        outcome = "cas_lost"
    Path(out).write_text(json.dumps({"outcome": outcome}))


main()
