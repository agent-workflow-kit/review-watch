"""Detection on the real hosts (comments of PR #11 CF-2, #79, #92): request instances, a closed
PR, and the item for a real review request. Read-only against the host apart from the PRs the test
opens and closes itself; no model session.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import quote

import pytest

from tests.live.seeded import list_items, poll_until_item
from tests.live.util import eventually
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live


def test_a_review_request_becomes_one_open_item_and_a_push_is_not_a_new_instance(
    world: LiveWorld, record_property: Callable[[str, object], None]
) -> None:
    """CF-2: a real request makes one item (repo id as forgectl names it); a push adds none;
    on GitLab the request is first finished (approved), then re-requested: its state is
    `outstanding` again and no item is added. On GitHub the re-request outcome (a new instance,
    or the same item) is printed and recorded on every run; the assertion is the conservative
    one: the original item stays and at most one more appears."""
    assert world.sandbox is not None
    sb = world.sandbox
    world.write_configs()
    factory = world.factory()
    pr = factory.open_pr()
    item = poll_until_item(world, pr, start=False)
    assert item["state"] == "open" and item["repo"] == sb.repo_id and item["latest_round"] is None

    factory.push(pr, "live/second.txt", "more\n")
    assert world.rw("poll", "--no-start", "--json").code == 0
    assert [i["id"] for i in list_items(world, pr)] == [item["id"]], (
        "a push must not be a new instance"
    )

    if sb.backend == "gitlab":
        # Finish the request first (the reviewer approves), so the re-request has a state to undo.
        world.forge().call(
            "POST", f"projects/{quote(sb.repo, safe='')}/merge_requests/{pr.number}/approve"
        )

        def states() -> set[str]:
            snap = parse_json(world.tool("forgectl", "snapshot", pr.ref, "--json"))
            return {r["state"] for r in snap["review_requests"]}

        eventually(lambda: "outstanding" not in states(), "the finished request is not outstanding")
        factory.rerequest(pr)
        eventually(lambda: "outstanding" in states(), "the re-request is outstanding again")
        assert world.rw("poll", "--no-start", "--json").code == 0
        assert [i["id"] for i in list_items(world, pr)] == [item["id"]], (
            "GitLab re-request keeps one item"
        )
        return
    factory.rerequest(pr)
    assert world.rw("poll", "--no-start", "--json").code == 0
    items = list_items(world, pr)
    seen = [(i["id"], i["instance"]) for i in items]
    outcome = "new_instance" if len(items) > 1 else "same_item"
    record_property("github_rerequest_outcome", outcome)
    print(f"github re-request outcome: {outcome}: {seen}")  # noqa: T201 - the run's record
    # What is safe on either outcome: the original item is never lost or duplicated by a request,
    # and a new instance (if the host gives one) is at most one more item.
    assert item["id"] in [i["id"] for i in items] and len(items) <= 2, seen


def test_closing_the_pr_closes_the_item_and_starts_nothing(world: LiveWorld) -> None:
    """PR #79, #92: the closure read (`forgectl show`) for a PR that is no longer listed closes
    the item, and no round is created or launched for it."""
    world.write_configs()
    factory = world.factory()
    pr = factory.open_pr()
    item = poll_until_item(world, pr, start=False)
    factory.close(pr)

    def closed() -> bool:
        assert world.rw("poll", "--json", timeout=900).code == 0
        found = list_items(world, pr)
        return bool(found) and found[0]["state"] == "closed"

    eventually(closed, f"item {item['id']} is closed")
    final = list_items(world, pr)[0]
    assert final["latest_round"] is None, "a closed PR must never get a round"
