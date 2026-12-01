"""Real posting through real pr-comment and forgectl on the sandbox PR (comments of PR #101, #103).

The draft comes from the repo's fake review-run (see tests/live/seeded.py), so nothing here spends
on a model. Every PR is closed by a finalizer.
"""

from __future__ import annotations

import json
import signal
import time
from typing import Any

import pytest

from review_watch.store import Store
from tests.live.hostview import approved_by_me, my_posts, review_count
from tests.live.ptyrun import PtySession
from tests.live.seeded import seed_drafted_round
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
HUMAN = ["--actor", "human:live"]


def reset_to_drafted(world: LiveWorld, round_id: str, item_id: str) -> None:
    """Put a posted round back to `drafted`, as a crash before the result was stored would."""
    with Store.open(world.state_dir) as store:
        store.conn.execute(
            "UPDATE rounds SET state = 'drafted', post_intent = NULL, post_result = NULL, "
            "posted_at = NULL WHERE id = ?",
            (round_id,),
        )
        store.conn.execute("UPDATE items SET state = 'open' WHERE id = ?", (item_id,))


def audit(world: LiveWorld) -> list[dict[str, Any]]:
    path = world.state_dir / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def plan_of(world: LiveWorld, round_id: str, *extra: str) -> str:
    out, doc = world.rw_json("accept", round_id, "--dry-run", *extra, *HUMAN)
    assert out.code == 0, out.describe()
    return str(doc["plan_sha256"])


def test_dry_run_then_expect_plan_posts_exactly_the_plan_and_a_rerun_is_already_posted(
    world: LiveWorld,
) -> None:
    """PR #101 and the design's table: `--dry-run` then `--expect-plan` posts the previewed plan;
    a rerun of the same post is `already_posted` and writes nothing new; the audit holds one
    attempted/outcome pair per write attempt."""
    seeded = seed_drafted_round(world, world.factory())
    sha = plan_of(world, seeded.round_id)
    out, doc = world.rw_json("accept", seeded.round_id, "--yes", "--expect-plan", sha, *HUMAN)
    assert out.code == 0, out.describe()
    assert doc["post"]["plan_sha256"] == sha and doc["post"]["already_posted"] is False
    assert len(my_posts(world, seeded.pr)) >= 1
    before = len(my_posts(world, seeded.pr))

    reset_to_drafted(world, seeded.round_id, seeded.item)
    again_out, again = world.rw_json("accept", seeded.round_id, "--yes", *HUMAN)
    assert again_out.code == 0, again_out.describe()
    assert again["post"]["already_posted"] is True
    assert len(my_posts(world, seeded.pr)) == before

    records = [r for r in audit(world) if r["action"] == "accept"]
    for attempt in {r["attempt_id"] for r in records}:
        phases = sorted(r["phase"] for r in records if r["attempt_id"] == attempt)
        assert phases == ["attempted", "outcome"], phases


def test_accept_with_approve_posts_and_approves(world: LiveWorld) -> None:
    """PR #101: `accept --approve` on a `comment` draft, on both hosts."""
    seeded = seed_drafted_round(world, world.factory())
    out, doc = world.rw_json("accept", seeded.round_id, "--yes", "--approve", *HUMAN)
    assert out.code == 0, out.describe()
    assert approved_by_me(world, seeded.pr)


def test_approve_approves_a_posted_review_at_its_head_and_a_rerun_is_a_no_op(
    world: LiveWorld,
) -> None:
    """#43: `accept` posts a `comment` review, then `approve --dry-run`, `approve --yes
    --expect-plan` approves the same head on the real host (both hosts), and a rerun of `approve`
    is `changed: false` with no new write. No gate outcome is filed."""
    seeded = seed_drafted_round(world, world.factory())
    out, _ = world.rw_json("accept", seeded.round_id, "--yes", *HUMAN)
    assert out.code == 0, out.describe()
    assert not approved_by_me(world, seeded.pr)
    out, dry = world.rw_json("approve", seeded.round_id, "--dry-run", *HUMAN)
    assert out.code == 0, out.describe()
    assert not approved_by_me(world, seeded.pr), "a dry run changes nothing on the host"
    out, doc = world.rw_json(
        "approve", seeded.round_id, "--yes", "--expect-plan", dry["plan_sha256"], *HUMAN
    )
    assert out.code == 0, out.describe()
    assert doc["changed"] is True and doc["approval"]["state"] == "approved"
    assert approved_by_me(world, seeded.pr)
    again_out, again = world.rw_json("approve", seeded.round_id, "--yes", *HUMAN)
    assert again_out.code == 0 and again["changed"] is False, again_out.describe()
    pairs = [r for r in audit(world) if r["action"] == "approve"]
    assert sorted(r["phase"] for r in pairs) == ["attempted", "outcome"]
    assert not [r for r in audit(world) if r["action"] == "gate_outcome"]


def test_accept_without_yes_and_without_a_tty_exits_13_and_records_nothing(
    world: LiveWorld,
) -> None:
    """PR #101: no TTY and no `--yes` is `confirmation_required`; the round stays drafted."""
    seeded = seed_drafted_round(world, world.factory())
    out, doc = world.rw_json("accept", seeded.round_id, *HUMAN)
    assert out.code == 13, out.describe()
    assert doc["error"]["code"] == "confirmation_required"
    assert my_posts(world, seeded.pr) == []
    shown = parse_json(world.rw("show", seeded.round_id, "--no-refresh", "--json"))
    assert shown["round"]["state"] == "drafted"


def test_a_failing_pager_falls_back_to_printing_the_plan_on_a_tty(world: LiveWorld) -> None:
    """PR #101: on a TTY the plan goes through $PAGER; a pager that exits non-zero prints it."""
    seeded = seed_drafted_round(world, world.factory())
    session = PtySession(
        world.rw_argv("accept", seeded.round_id), world.env(extra={"PAGER": "false"}), world.work,
        cleanup=world.cleanup,
    )  # fmt: skip
    assert session.wait_for("Post?", 60), session.read(1)
    shown = session.read(0.5)
    assert "A review." in shown, "the plan must print every posted string in full"
    session.send("n\r")
    result = session.finish(30)
    assert result.code == 13, (result.code, result.output[-400:])
    assert my_posts(world, seeded.pr) == []


def test_a_terminated_accept_then_a_rerun_posts_exactly_once(world: LiveWorld) -> None:
    """PR #101: SIGTERM while the write is in flight is forwarded to pr-comment, and the recovery
    (`accept` again) leaves exactly one post on the host, never a duplicate or an orphan."""
    seeded = seed_drafted_round(world, world.factory())
    sha = plan_of(world, seeded.round_id)
    child = world.runner.start(
        world.rw_argv("accept", seeded.round_id, "--yes", "--expect-plan", sha, *HUMAN, "--json"),
        env=world.env(), cwd=world.work,
    )  # fmt: skip
    time.sleep(1.5)
    child.signal_child(signal.SIGTERM)
    first = child.finish(60)
    assert not first.timed_out, first.describe()
    assert first.code in (0, 143, 12, 13), first.describe()
    again = world.rw("accept", seeded.round_id, "--yes", *HUMAN, "--json")
    assert again.code in (0, 20), again.describe()
    time.sleep(3)
    assert review_count(world, seeded.pr) == 1, "exactly one review must exist on the host"


def test_a_stale_head_is_refused_on_the_real_host(world: LiveWorld) -> None:
    """PR #101: a push after the draft is `stale_head` (exit 20) on the real host."""
    factory = world.factory()
    seeded = seed_drafted_round(world, factory)
    factory.push(seeded.pr, f"live/extra-{int(time.time())}.txt", "more\n")
    out, doc = world.rw_json("accept", seeded.round_id, "--yes", *HUMAN)
    assert out.code == 20, out.describe()
    assert doc["error"]["reason"] in ("stale_head", "retargeted")
    assert my_posts(world, seeded.pr) == []
