"""Detection on the real hosts (comments of PR #11 CF-2, #79, #92): request instances, a closed
PR, and the item for a real review request. Read-only against the host apart from the PRs the test
opens and closes itself; no model session.
"""

from __future__ import annotations

import pytest

from tests.live.seeded import list_items, poll_until_item
from tests.live.util import eventually
from tests.live.world import LiveWorld

pytestmark = pytest.mark.live


def test_a_review_request_becomes_one_open_item_and_a_push_is_not_a_new_instance(
    world: LiveWorld,
) -> None:
    """CF-2: a real request makes one item (repo id as forgectl names it); a push adds none;
    on GitLab a re-request of the same reviewer set adds none either. On GitHub the re-request
    behavior (a new instance, or a null or unchanged one) is recorded in the failure message."""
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

    factory.rerequest(pr)
    assert world.rw("poll", "--no-start", "--json").code == 0
    items = list_items(world, pr)
    if sb.backend == "gitlab":
        assert [i["id"] for i in items] == [item["id"]], "GitLab re-request keeps one item"
    else:
        assert items and item["id"] in [i["id"] for i in items], [
            (i["id"], i["instance"]) for i in items
        ]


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
