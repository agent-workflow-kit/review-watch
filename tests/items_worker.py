"""Worker process for the concurrent item tests (run as a script, never collected).

Usage: ``items_worker.py <state root> <go file> <out file> <prs>``. Waits (bounded) for the go
file, applies the same snapshots of ``prs`` pull requests as every sibling worker, then writes
``{"ok": true}`` to the out file.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from items_fixtures import candidate, config, doc, identity, request, taken  # noqa: E402

from review_watch.items import Items  # noqa: E402
from review_watch.store import Store  # noqa: E402


def main() -> None:
    root, go, out, count = sys.argv[1:5]
    store = Store.open(root, busy_timeout_ms=30_000)
    book = Items(store)
    deadline = time.monotonic() + 30
    while not Path(go).exists():
        if time.monotonic() > deadline:
            raise SystemExit("no go file")
        time.sleep(0.005)
    who, cfg = identity(), config()
    for n in range(1, int(count) + 1):
        inst = None if n == 1 else "i1"
        t = taken(doc(requests=[request(inst)]), candidate(n=n))
        for _ in range(5):
            book.apply_snapshot(t, who, cfg)
    Path(out).write_text(json.dumps({"ok": True}))


main()
