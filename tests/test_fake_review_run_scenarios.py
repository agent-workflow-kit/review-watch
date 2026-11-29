"""The named scenarios of the fake review-run (``tests/fakes_review_run.py``): every row of the
run-outcomes table of interface.md is reachable, and each prints what that row observes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Outcome, Result
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid

PR = fr.PR


def launch() -> Result:
    return gateway.review_run(
        ["review-run"],
        ["run", PR, "--json", "--mode", "headless", "--no-wait", "--label", "rw-item=it-1",
         "--label", "rw-round=1", "--actor", "auto:review-watch"],
    )  # fmt: skip


def listing() -> list[dict[str, Any]]:
    got = gateway.review_run(
        ["review-run"],
        ["list", "--label", "rw-item=it-1", "--label", "rw-round=1", "--json"],
    )
    assert got.returncode == 0
    return json.loads(got.stdout)["runs"]  # type: ignore[no-any-return]


@pytest.fixture
def scenario_tool(request: pytest.FixtureRequest, fake_tools: Toolbox) -> FakeTool:
    return fr.install(fake_tools, fr.scenario(request.param))


def test_an_unknown_scenario_name_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown scenario 'nope'"):
        fr.scenario("nope")


# (scenario, exit code of the launch, error code or run state, reason)
ENVELOPES = [
    ("pre_run_escalated", 13, "escalated", None),
    ("pre_run_vetoed", 11, "vetoed", None),
    ("blocked_tool_missing", 12, "failed", "tool_missing"),
    ("blocked_tool_too_old", 12, "failed", "tool_too_old"),
    ("blocked_no_tmux", 12, "failed", "no_tmux"),
    ("blocked_schema_newer", 12, "failed", "schema_newer"),
    ("blocked_state_unsafe", 12, "failed", "state_unsafe"),
    ("blocked_plugin_changed", 12, "failed", "plugin_changed"),
    ("envelope_retryable", 12, "failed", "lower_failed"),
    ("envelope_not_retryable", 12, "failed", "lower_failed"),
    ("refused_not_open", 20, "refused", "not_open"),
    ("usage", 2, "usage", None),
    ("not_found", 10, "not_found", None),
]


@pytest.mark.parametrize("name,exit_code,code,reason", ENVELOPES)
def test_a_launch_with_no_run_prints_the_envelope(
    fake_tools: Toolbox, name: str, exit_code: int, code: str, reason: str | None
) -> None:
    tool = fr.install(fake_tools, fr.scenario(name))
    result = launch()
    assert result.returncode == exit_code
    out = json.loads(result.stdout)
    assert_valid(out, "review-run", "cli/error")
    assert out["error"]["code"] == code and out["error"].get("reason") == reason
    assert listing() == []  # no run exists: the table's "no run" rows
    assert tool.calls[0].argv[1] == "run"


def test_the_two_exit_13_shapes_are_told_apart_by_json(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.scenario("pre_run_escalated"))
    envelope = json.loads(launch().stdout)
    assert envelope["error"]["code"] == "escalated" and envelope["error"]["hook"] == "pre-run"
    assert envelope["error"]["decision_ids"] == ["d1"]
    assert "state" not in envelope
    fr.install(fake_tools, fr.scenario("run_escalated_session"))
    (run,) = listing()
    assert (run["state"], run["exit_code"]) == ("escalated", 13) and "error" not in run


def test_a_retryable_envelope_carries_retry_after(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.scenario("envelope_retryable"))
    error = json.loads(launch().stdout)["error"]
    assert error["details"] == {"retryable": True, "retry_after": 30}
    assert (error["tool"], error["lower_code"]) == ("forgectl", "rate_limited")
    fr.install(fake_tools, fr.scenario("envelope_not_retryable"))
    assert "details" not in json.loads(launch().stdout)["error"]


@pytest.mark.parametrize(
    "name,state,reason,retryable",
    [
        ("run_exists_running", "running", None, None),
        ("run_done", "done", None, None),
        ("run_escalated_session", "escalated", "needs_input", None),
        ("run_failed_retryable", "failed", "stale_head", True),
        ("run_failed_rate_limited", "failed", "prefetch_failed", True),
        ("run_failed_not_retryable", "failed", "too_large", False),
        ("run_failed_canceled", "failed", "canceled", False),
    ],
)
def test_the_rounds_run_is_found_by_its_labels(
    fake_tools: Toolbox, name: str, state: str, reason: str | None, retryable: bool | None
) -> None:
    fr.install(fake_tools, fr.scenario(name))
    (found,) = listing()
    assert_valid(found, "review-run", "cli/run")
    assert (found["state"], found["reason"]) == (state, reason)
    shown = json.loads(
        gateway.review_run(["review-run"], ["show", found["run_id"], "--json"]).stdout
    )
    assert shown == found
    if retryable is not None:
        assert shown["failure"]["retryable"] is retryable
    if name == "run_failed_rate_limited":
        assert shown["failure"]["retry_after_s"] == 30


def test_a_launch_that_succeeds_returns_a_running_run_that_is_then_found(
    fake_tools: Toolbox,
) -> None:
    fr.install(fake_tools, fr.scenario("launch_ok"))
    out = json.loads(launch().stdout)
    assert [r["run_id"] for r in listing()] == [out["run_id"]]


def test_launch_lost_rows(fake_tools: Toolbox) -> None:
    killed = fr.install(fake_tools, fr.scenario("launch_killed"))
    result = launch()
    assert (result.returncode, result.stdout) == (143, "")
    assert listing() == [] and len(killed.calls) == 2
    fr.install(fake_tools, {**fr.scenario("launch_hangs"), "max_hang_seconds": 30})
    hung = gateway.run(["review-run", "run", PR, "--json", "--no-wait"], timeout=1)
    assert hung.outcome is Outcome.TIMEOUT


def test_a_run_that_exists_after_a_timed_out_launch_is_adopted(fake_tools: Toolbox) -> None:
    """A launch whose result was lost (the call timed out) but whose run exists: the run is
    found by its labels, which is the table's first row."""
    tool = fr.install(fake_tools, {**fr.scenario("launch_hangs"), "max_hang_seconds": 30})
    assert gateway.run(["review-run", "run", PR, "--json", "--no-wait"], timeout=1).outcome is (
        Outcome.TIMEOUT
    )
    tool.set_scenario(fr.world([fr.run(labels=fr.ITEM_LABELS)]))
    assert len(listing()) == 1


def test_the_prints_environment_scenario_exposes_the_environment(fake_tools: Toolbox) -> None:
    tool = fr.install(fake_tools, fr.scenario("prints_environment"))
    result = launch()
    assert result.returncode == 0 and "fake review-run: env " in result.stderr
    assert "HOME" in tool.calls[0].extra["env_all"]


def test_blocked_launches_name_the_install_for_missing_tools(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.scenario("blocked_tool_missing"))
    error = json.loads(launch().stdout)["error"]
    assert error["tool"] == "agent-spawn" and error["details"]["install"].startswith("uv tool ")


def test_every_named_scenario_is_documented_in_the_module_table() -> None:
    assert set(fr.SCENARIOS) >= {
        "launch_ok", "pre_run_escalated", "pre_run_vetoed", "launch_killed", "launch_hangs",
        "prints_environment",
    }  # fmt: skip
