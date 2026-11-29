"""The fake gatectl's own behavior: what it records, how it fails, what it refuses."""

from __future__ import annotations

import json
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_gatectl as fg
from tests.faketools import Toolbox


def check(*extra: str, stdin: str = '{"a":1}', policy: str = "review-post") -> gateway.Result:
    args = ["check", policy, "--repo", "github.com/o/r", "--input", "-", "--timeout", "60", *extra]
    return gateway.gatectl(["gatectl"], args, gate_timeout=60.0, stdin=stdin)


def test_check_records_stdin_and_argv_and_returns_a_fresh_id_each_time(fake_tools: Toolbox) -> None:
    tool = fg.install(fake_tools, fg.scenario("enforced_allow"))
    first = json.loads(check("--actor", "auto:review-watch", "--json").stdout)
    second = json.loads(check().stdout)
    assert first["decision_id"] != second["decision_id"]
    call = tool.calls[0]
    assert call.stdin == '{"a":1}'
    assert call.extra["policy"] == "review-post" and call.extra["timeout"] == 60
    assert "--actor" in call.argv and "auto:review-watch" in call.argv


@pytest.mark.parametrize(
    ("name", "code"),
    [("enforced_deny", 11), ("enforced_escalate", 13), ("enforced_allow", 0), ("shadow_allow", 0)],
)
def test_exit_codes_follow_gatectl(fake_tools: Toolbox, name: str, code: int) -> None:
    fg.install(fake_tools, fg.scenario(name))
    assert check().returncode == code


def test_a_timeout_that_is_not_whole_seconds_is_a_usage_error(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    result = gateway.run(
        ["gatectl", "check", "review-post", "--input", "-", "--timeout", "60s"],
        timeout=30,
        stdin="{}",
    )
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "usage"


def test_an_unknown_policy_and_an_unknown_id_are_refused(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    assert check(policy="nope").returncode == 2
    out = gateway.gatectl(["gatectl"], ["outcome", "gd-aaaaaaaaaaaa", "agree", "--json"])
    assert out.returncode == 10


def test_outcome_finds_the_decision_check_recorded(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    ident = json.loads(check().stdout)["decision_id"]
    args = ["outcome", ident, "disagree", "--actor", "human:ann", "--json"]
    doc = json.loads(gateway.gatectl(["gatectl"], args).stdout)
    assert doc["miss"] == "unsafe" and doc["effective_outcome"] == "disagree" and doc["changed"]
    again = json.loads(gateway.gatectl(["gatectl"], args).stdout)
    assert again["miss"] is None and again["changed"] is False


def test_an_automatic_agree_never_counts(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    ident = json.loads(check().stdout)["decision_id"]
    args = ["outcome", ident, "agree", "--actor", "auto:x", "--json"]
    assert json.loads(gateway.gatectl(["gatectl"], args).stdout)["effective_outcome"] == "pending"


def test_a_fault_that_lands_records_the_decision_before_failing(fake_tools: Toolbox) -> None:
    spec = {"code": "internal", "message": "boom"}
    fg.install(
        fake_tools,
        fg.world(
            {"review-post": fg.policy()},
            faults=[fg.fault(command="check", nth=1, error=spec, lands=True)],
        ),
    )
    assert check().returncode == 1
    second = json.loads(check().stdout)
    assert second["decision_id"] == "gd-aaaaaaaaaaac"  # the lost call used the first id


@pytest.mark.parametrize(
    "scenario",
    [
        {"policies": {"p": {"state": "bogus"}}},
        {"policies": {"p": {"extra": 1}}},
        {"faults": [{"when": {"nth": 0}}]},
        {"faults": [{"when": {"colour": "red"}}]},
        {"faults": [{"sleep": 9999}]},
        {"faults": [{"error": {"code": "nope"}}]},
        {"faults": [{"error": {"code": "internal"}, "hang": True}]},
    ],
)
def test_a_bad_scenario_is_a_harness_error(fake_tools: Toolbox, scenario: dict[str, Any]) -> None:
    fg.install(fake_tools, scenario)
    result = gateway.run(["gatectl", "--version"], timeout=30)
    assert result.returncode == 99 and "harness error" in result.stderr


def test_an_unmodeled_command_exits_99(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    result = gateway.run(["gatectl", "set", "p", "off"], timeout=30)
    assert result.returncode == 99
