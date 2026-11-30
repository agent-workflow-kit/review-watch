"""`prune` against a real poll (comment of PR #95). The macOS half (`tmp/` ownership and
`O_NOFOLLOW`) is a #38 checklist item."""

from __future__ import annotations

import json
import time

import pytest

from tests.live.seeded import poll_until_item, seed_drafted_round
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
HUMAN = ["--actor", "human:live"]


def test_prune_during_a_real_poll_loses_no_log_record(world: LiveWorld) -> None:
    """The log rewrite and the poll's appends share `log.lock`: run `prune` three times while a
    real poll talks to the host; every line stays valid JSON and the poll's cycle record exists."""
    world.write_configs()
    pr = world.factory().open_pr()
    poll_until_item(world, pr, start=False)
    started = time.time()
    poll = world.start_rw("poll", "--no-start", "--json")
    prunes = []
    for _ in range(3):
        prunes.append(world.rw("prune", "--older-than", "365d", "--json", timeout=300))
        time.sleep(0.3)
    result = poll.finish(900)
    assert result.code == 0, result.describe()
    assert [p.code for p in prunes] == [0, 0, 0], [p.describe() for p in prunes]
    lines = (world.state_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()
    records = [json.loads(x) for x in lines if x.strip()]
    cycles = [r for r in records if r.get("event") == "poll_cycle"]
    assert cycles, "the poll's own record must survive the rewrites"
    assert max(c["ts"] for c in cycles) >= time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(started))


def test_a_live_round_still_accepts_after_prune(world: LiveWorld) -> None:
    """PR #95: revision trimming touches terminal rounds only; the live round's plan still builds.
    (The sibling-round variant needs a second drafted round and stays a manual check.)"""
    seeded = seed_drafted_round(world, world.factory())
    pruned = world.rw("prune", "--older-than", "0", "--json", timeout=300)
    assert pruned.code == 0, pruned.describe()
    out = world.rw("accept", seeded.round_id, "--dry-run", *HUMAN, "--json")
    assert out.code == 0 and parse_json(out)["plan_sha256"], out.describe()
