"""The real round trip with real model sessions (comments of PR #83, #85, #92, #101, #102).

Billed: each test reserves budget before it starts a session and cancels what it started. The
first test runs on every configured host (the acceptance criterion); the second on one host.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from tests.live.hostview import my_posts
from tests.live.seeded import list_items, poll_until_item
from tests.live.test_live_posting import HUMAN, plan_of, reset_to_drafted
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
POLLS = 40
POLL_WAIT = 30.0
ONE_AT_A_TIME = {"max_attempts": 1, "max_concurrent": 1}  # a billed poll starts one session, once
TERMINAL_BAD = ("failed", "escalated", "stale", "rejected", "closed")


def poll_until_round(world: LiveWorld, pr: Any, wanted: tuple[str, ...]) -> dict[str, Any]:
    """Poll (each poll finalizes a finished run) until the latest round is in ``wanted``."""
    for _ in range(POLLS):
        world.budget.check_time()
        out = world.rw("poll", "--json", timeout=1500)
        assert out.code == 0, out.describe()
        latest = list_items(world, pr)[0]["latest_round"]
        if latest and latest["state"] in wanted:
            return dict(latest)
        assert not latest or latest["state"] not in TERMINAL_BAD, f"the round ended {latest}"
        time.sleep(POLL_WAIT)
    raise AssertionError(f"the round never reached {wanted} in {POLLS} polls")


def test_a_real_review_is_drafted_validated_and_posted(world: LiveWorld) -> None:
    """The whole path on each host: request, launch (restricted launch environment), a real
    headless review, `show` finalizing it, the draft checked by the real `pr-comment draft check`,
    accept with the dry-run plan, one post on the host, and the same post rerun as
    `already_posted`."""
    for name in ("review_run", "pr_comment"):
        if name not in world.settings.tools:
            pytest.skip(f"tools.{name} is not in the live settings")
    assert world.sandbox is not None
    sb = world.sandbox
    canonical = "GH_TOKEN" if sb.backend == "github" else "GITLAB_TOKEN"
    world.write_configs(pass_env=[canonical], extra_rw=ONE_AT_A_TIME)
    pr = world.factory().open_pr()
    world.refuse_other_review_requests(pr.ref)
    with world.billed_scope(f"real review on {sb.key}", undo=world.cancel_runs("--pr", pr.ref)):
        item = poll_until_item(world, pr, start=True)
        latest = poll_until_round(world, pr, ("drafted",))
    world.cleanup.add(
        f"reject {item['id']}",
        lambda: world.rw("reject", item["id"], "--yes", "--actor", "human:live", timeout=300).code,
    )
    out, draft = world.rw_json("show", latest["id"], "--draft", "--actor", "human:live")
    assert out.code == 0 and draft["draft_id"], out.describe()
    checked = world.tool("pr_comment", "draft", "check", "-", "--json", stdin=out.out.encode())
    assert checked.code == 0, f"pr-comment rejects a real review-run draft: {checked.describe()}"

    sha = plan_of(world, latest["id"])
    posted_out, posted = world.rw_json(
        "accept", latest["id"], "--yes", "--expect-plan", sha, *HUMAN
    )
    assert posted_out.code == 0, posted_out.describe()
    count = len(my_posts(world, pr))
    assert count >= 1
    reset_to_drafted(world, latest["id"], item["id"])
    again_out, again = world.rw_json("accept", latest["id"], "--yes", *HUMAN)
    assert again_out.code == 0 and again["post"]["already_posted"] is True, again_out.describe()
    assert len(my_posts(world, pr)) == count


def test_reject_cancels_a_live_run(single_world: LiveWorld) -> None:
    """PR #102 (billed): `reject` of a round with a live run cancels the run through the Closer;
    the run ends and the item is rejected."""
    world = single_world
    if "review_run" not in world.settings.tools:
        pytest.skip("tools.review_run is not in the live settings")
    assert world.sandbox is not None
    sb = world.sandbox
    canonical = "GH_TOKEN" if sb.backend == "github" else "GITLAB_TOKEN"
    world.write_configs(pass_env=[canonical], extra_rw=ONE_AT_A_TIME)
    pr = world.factory().open_pr()
    world.refuse_other_review_requests(pr.ref)
    with world.billed_scope("reject of a live run", undo=world.cancel_runs("--pr", pr.ref)):
        item = poll_until_item(world, pr, start=True)
        running = poll_until_round(world, pr, ("running",))
        run_id = running["run_id"]
        assert run_id, running
        out, doc = world.rw_json("reject", item["id"], "--yes", "--actor", "human:live")
        assert out.code == 0, out.describe()
        shown: dict[str, Any] = {}
        for _ in range(12):
            shown = parse_json(world.tool("review_run", "show", run_id, "--json", timeout=300))
            if shown["state"] in ("failed", "done"):
                break
            world.rw("poll", "--json", timeout=1500)  # the settlement retries a pending cancel
            time.sleep(10)
            world.budget.check_time()
    assert shown["state"] == "failed", shown
    assert list_items(world, pr)[0]["state"] == "rejected"
