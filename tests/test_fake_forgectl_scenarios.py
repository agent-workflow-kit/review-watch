"""The named scenarios of the fake forgectl (``tests/fakes_forgectl.py``): the shapes the poller
and the skip rules must handle. Each one is validated against the pinned schemas and asserted on
the field that tells it from the ordinary case."""

from __future__ import annotations

import json
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_forgectl as ff
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid

GH_PR = "github.com/acme/widgets#7"
GL_PR = "gitlab.com/grp/sub/proj#3"


def run_json(*args: str) -> Any:
    result = gateway.forgectl(["forgectl"], list(args))
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture
def scenario_tool(request: pytest.FixtureRequest, fake_tools: Toolbox) -> FakeTool:
    """The fake installed with the scenario named by the test's indirect parameter."""
    return ff.install(fake_tools, ff.scenario(request.param))


def snap(pr: str) -> dict[str, Any]:
    got = run_json("--json", "snapshot", pr)
    assert_valid(got, "forgectl", "cli/snapshot")
    assert_valid(run_json("--json", "show", pr), "forgectl", "cli/show")
    return got  # type: ignore[no-any-return]


def listing(host: str, *args: str) -> dict[str, Any]:
    got = run_json("--json", "prs", "--host", host, *args)
    assert_valid(got, "forgectl", "cli/prs")
    return got  # type: ignore[no-any-return]


@pytest.mark.parametrize("name", sorted(ff.SCENARIOS))
def test_every_named_scenario_is_schema_valid(fake_tools: Toolbox, name: str) -> None:
    world = ff.scenario(name)
    ff.install(fake_tools, world)
    for doc in world["prs"]:
        snap(doc["pr"])
    for host_name in world["hosts"]:
        listing(host_name, "--review-requested-from", "me", "--state", "all")


def test_an_unknown_scenario_name_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown scenario 'nope'"):
        ff.scenario("nope")


@pytest.mark.parametrize("scenario_tool", ["team_and_direct"], indirect=True)
def test_a_team_request_next_to_a_direct_one(scenario_tool: FakeTool) -> None:
    requests = snap(GH_PR)["review_requests"]
    assert [(r["reviewer"]["kind"], r["reviewer"]["login"]) for r in requests] == [
        ("team", "platform"),
        ("user", ff.ME),
    ]
    assert [i["pr"] for i in listing("github.com", "--review-requested-from", "me")["items"]] == [
        GH_PR
    ]
    # a team is not a request of a person: asking for it by name lists nothing
    assert listing("github.com", "--review-requested-from", "platform")["items"] == []


@pytest.mark.parametrize("scenario_tool", ["null_instance"], indirect=True)
def test_a_request_with_a_null_instance(scenario_tool: FakeTool) -> None:
    (request,) = snap(GH_PR)["review_requests"]
    assert request["instance"] is None
    assert request["requested_at"] is not None


@pytest.mark.parametrize("scenario_tool", ["null_is_bot"], indirect=True)
def test_an_author_whose_bot_flag_is_unknown(scenario_tool: FakeTool) -> None:
    assert snap(GH_PR)["author"]["is_bot"] is None
    (item,) = listing("github.com", "--review-requested-from", "me")["items"]
    assert item["author"]["is_bot"] is None


@pytest.mark.parametrize("scenario_tool", ["null_requested_at"], indirect=True)
def test_a_request_with_a_null_requested_at(scenario_tool: FakeTool) -> None:
    (request,) = snap(GH_PR)["review_requests"]
    assert request["requested_at"] is None
    assert request["instance"] is not None


@pytest.mark.parametrize("scenario_tool", ["draft"], indirect=True)
def test_a_draft_made_ready_between_calls(scenario_tool: FakeTool) -> None:
    assert snap(GH_PR)["draft"] is True
    assert [
        i["draft"] for i in listing("github.com", "--review-requested-from", "me")["items"]
    ] == [True]
    scenario_tool.set_scenario(ff.scenario("draft_ready"))
    assert snap(GH_PR)["draft"] is False
    after = listing("github.com", "--review-requested-from", "me", "--no-draft")["items"]
    assert [(i["pr"], i["draft"]) for i in after] == [(GH_PR, False)]
    assert listing("github.com", "--review-requested-from", "me", "--draft")["items"] == []
    assert len(scenario_tool.calls) == 7  # snap = snapshot + show


@pytest.mark.parametrize("scenario_tool", ["already_reviewed_github"], indirect=True)
def test_already_reviewed_on_github_is_a_null_requested_at_and_a_review_of_mine(
    scenario_tool: FakeTool,
) -> None:
    got = snap(GH_PR)
    (request,) = got["review_requests"]
    assert request["requested_at"] is None and request["state"] == "outstanding"
    assert [r["author"]["login"] for r in got["reviews"]] == [ff.ME]
    assert [r["login"] for r in got["latest_by_reviewer"]] == [ff.ME]


@pytest.mark.parametrize("scenario_tool", ["already_reviewed_gitlab"], indirect=True)
def test_already_reviewed_on_gitlab_is_the_request_state(scenario_tool: FakeTool) -> None:
    got = snap(GL_PR)
    (request,) = got["review_requests"]
    assert request["state"] == "reviewed"
    assert got["reviews"] == []  # GitLab has no review objects
    assert [i["pr"] for i in listing("gitlab.com", "--review-requested-from", "me")["items"]] == [
        GL_PR
    ]


@pytest.mark.parametrize("scenario_tool", ["gitlab_finished_requests"], indirect=True)
def test_gitlab_lists_finished_requests_next_to_outstanding_ones(
    scenario_tool: FakeTool,
) -> None:
    items = listing("gitlab.com", "--review-requested-from", "me")["items"]
    assert sorted(i["pr"] for i in items) == [
        "gitlab.com/grp/sub/proj#3",
        "gitlab.com/grp/sub/proj#4",
    ]
    states = {
        pr: snap(pr)["review_requests"][0]["state"]
        for pr in ("gitlab.com/grp/sub/proj#3", "gitlab.com/grp/sub/proj#4")
    }
    assert states == {
        "gitlab.com/grp/sub/proj#3": "reviewed",
        "gitlab.com/grp/sub/proj#4": "outstanding",
    }
