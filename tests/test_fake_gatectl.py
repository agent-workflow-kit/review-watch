"""The fake gatectl's own behavior: what it records, how it fails, what it refuses."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_gatectl as fg
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid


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


def test_a_timeout_with_a_unit_is_a_usage_error(fake_tools: Toolbox) -> None:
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


# --- review round 1: the real contract ---------------------------------------------------------

POST = "review-post"
REPO = "github.com/o/r"


def raw_check(
    stdin: str | bytes = "{}", *args: str, policy: str = POST, timeout: float = 30
) -> gateway.Result:
    argv = ["gatectl", "check", policy, "--repo", REPO, "--input", "-", *args]
    return gateway.run(argv, timeout=timeout, stdin=stdin)


def recorded(tool: FakeTool) -> dict[str, Any]:
    path = tool.state_dir / "state.json"
    if not path.exists():
        return {}
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")).get("decisions", {})
    return doc


UNUSABLE = [
    "not json", "[1]", "", '{"a":1,"a":2}', '{"a":NaN}', "null", '"text"',
    '{"a":' + "[" * 100_000,
]  # fmt: skip


@pytest.mark.parametrize("stdin", UNUSABLE)
def test_an_unusable_input_escalates_as_input_invalid_and_is_recorded(
    fake_tools: Toolbox, stdin: str
) -> None:
    tool = fg.install(fake_tools, fg.scenario("enforced_allow"))
    result = raw_check(stdin)
    assert result.returncode == 13
    doc = json.loads(result.stdout)
    assert_valid(doc, "gatectl", "cli/check")
    assert (doc["decision"], doc["reason"], doc["checks"]) == ("escalate", "input_invalid", [])
    assert doc["input_sha256"] == hashlib.sha256(stdin.encode()).hexdigest()
    assert recorded(tool)[doc["decision_id"]]["decision"] == "escalate"


def test_an_input_over_one_mebibyte_is_unusable_not_a_usage_error(fake_tools: Toolbox) -> None:
    tool = fg.install(fake_tools, fg.scenario("enforced_allow"))
    big = '{"a":"' + "x" * (1 << 20) + '"}'
    result = raw_check(big)
    doc = json.loads(result.stdout)
    assert result.returncode == 13 and (doc["decision"], doc["reason"]) == (
        "escalate", "input_invalid",
    )  # fmt: skip
    assert doc["decision_id"] in recorded(tool)


def test_an_unusable_input_exits_0_in_shadow_and_off_records_nothing(fake_tools: Toolbox) -> None:
    tool = fg.install(fake_tools, fg.scenario("shadow_allow"))
    shadow = raw_check("nope")
    assert shadow.returncode == 0
    assert json.loads(shadow.stdout)["decision"] == "escalate" and len(recorded(tool)) == 1
    tool.set_scenario(fg.scenario("off"))
    answer = raw_check("nope")
    doc = json.loads(answer.stdout)
    assert answer.returncode == 0 and doc["state"] == "off" and "decision_id" not in doc
    assert len(recorded(tool)) == 1  # the shadow decision only


def test_a_shadow_failure_exits_0_with_an_error_and_records_nothing(fake_tools: Toolbox) -> None:
    tool = fg.install(fake_tools, fg.world({POST: fg.policy("shadow", error=True)}))
    result = raw_check()
    doc = json.loads(result.stdout)
    assert result.returncode == 0 and doc["error"]["code"] == "internal"
    assert "decision_id" not in doc and doc["decision"] == "allow"
    assert "shadow_failure" in result.stderr and recorded(tool) == {}


def test_an_enforced_failure_exits_1_with_the_error_envelope_and_records_nothing(
    fake_tools: Toolbox,
) -> None:
    tool = fg.install(fake_tools, fg.world({POST: fg.policy("enforced", error=True)}))
    result = raw_check()
    assert result.returncode == 1 and recorded(tool) == {}
    assert_valid(json.loads(result.stdout), "gatectl", "cli/error")
    assert json.loads(result.stdout)["error"]["code"] == "internal"


@pytest.mark.parametrize("state", ["off", "not_applicable"])
def test_an_error_flag_where_gatectl_records_nothing_is_a_harness_error(
    fake_tools: Toolbox, state: str
) -> None:
    fg.install(fake_tools, fg.world({POST: fg.policy(state, None, error=True)}))
    result = gateway.run(["gatectl", "--version"], timeout=30)
    assert result.returncode == 99 and "harness error" in result.stderr


def test_an_unknown_policy_is_a_usage_error_with_the_unknown_policy_kind(
    fake_tools: Toolbox,
) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    result = raw_check(policy="nope")
    error = json.loads(result.stdout)["error"]
    assert result.returncode == 2
    assert (error["code"], error["details"]) == ("usage", {"kind": "unknown_policy"})
    assert_valid(json.loads(result.stdout), "gatectl", "cli/error")


@pytest.mark.parametrize(
    ("signal_label", "code"),
    [("human", 0), ("auto", 0), ("deploy-fail", 0), ("a" + "b" * 31, 0), ("Bad", 2),
     ("1x", 2), ("a" * 33, 2), ("", 2), ("a b", 2)],
)  # fmt: skip
def test_the_outcome_signal_takes_gatectls_grammar(
    fake_tools: Toolbox, signal_label: str, code: int
) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    ident = json.loads(raw_check().stdout)["decision_id"]
    out = gateway.gatectl(
        ["gatectl"], ["outcome", ident, "agree", "--actor", "human:ann", "--signal", signal_label]
    )
    assert out.returncode == code


@pytest.mark.parametrize("text", ["5", ".5", "5.", "1e2", "86400", "60.0", "0.001"])
def test_a_timeout_in_gatectls_grammar_is_accepted(fake_tools: Toolbox, text: str) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    assert raw_check("{}", "--timeout", text).returncode == 0


@pytest.mark.parametrize(
    "text",
    ["0", "0.0", "-1", "+5", "60s", "86401", "nan", "inf", "0x10", " 5", "5 ", "1_0", "", "1e999",
     "\u0661\u0662", "5,5", "1e"],
)  # fmt: skip
def test_a_timeout_outside_the_grammar_or_range_exits_2(fake_tools: Toolbox, text: str) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    result = raw_check("{}", "--timeout", text)
    assert result.returncode == 2 and json.loads(result.stdout)["error"]["code"] == "usage"


def test_dry_run_is_a_harness_error_and_records_no_decision(fake_tools: Toolbox) -> None:
    tool = fg.install(fake_tools, fg.scenario("enforced_allow"))
    result = raw_check("{}", "--dry-run")
    assert result.returncode == 99 and "harness error" in result.stderr
    assert recorded(tool) == {}


def test_input_sha256_is_the_canonical_hash_with_characters_kept(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow"))
    text = '{ "b": "caf\u00e9 \u2603", "a": [1, 2.50] }'
    canonical = json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)  # fmt: skip
    got = json.loads(raw_check(text).stdout)["input_sha256"]
    assert got == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("policy", [fg.policy("off", None), fg.policy("not_applicable")])
def test_a_landing_fault_records_nothing_where_gatectl_records_nothing(
    fake_tools: Toolbox, policy: dict[str, Any]
) -> None:
    spec = {"code": "internal", "message": "boom"}
    tool = fg.install(
        fake_tools,
        fg.world({POST: policy}, faults=[fg.fault(command="check", error=spec, lands=True)]),
    )
    assert raw_check().returncode == 1 and recorded(tool) == {}


def test_a_landing_fault_on_an_unknown_policy_records_nothing(fake_tools: Toolbox) -> None:
    spec = {"code": "internal", "message": "boom"}
    tool = fg.install(
        fake_tools,
        fg.world({POST: fg.policy()}, faults=[fg.fault(policy="nope", error=spec, lands=True)]),
    )
    assert raw_check(policy="nope").returncode == 1 and recorded(tool) == {}


# --- the fake's own runtime: hang, stdin deadline, locks and state ----------------------------


def start_check(stdin: Any = subprocess.PIPE) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["gatectl", "check", POST, "--repo", REPO, "--input", "-"], env=dict(os.environ),
        stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )  # fmt: skip


def wait_for(path: Path, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.02)


def hanging(fake_tools: Toolbox) -> FakeTool:
    scenario = fg.world(
        {POST: fg.policy()}, faults=[fg.fault(command="check", nth=1, hang=True)]
    ) | {"max_hang_seconds": 30}
    return fg.install(fake_tools, scenario)


def test_a_hang_parks_with_a_readiness_marker_and_a_signal_ends_it(fake_tools: Toolbox) -> None:
    tool = hanging(fake_tools)
    proc = start_check()
    try:
        assert proc.stdin is not None
        proc.stdin.write(b"{}")
        proc.stdin.close()
        wait_for(tool.state_dir / "hang.ready")
        assert int((tool.state_dir / "hang.ready").read_text()) == proc.pid  # the shim execs
        proc.send_signal(signal.SIGTERM)  # the exact child this test started
        proc.wait(timeout=10)
        assert proc.stdout is not None
        out = proc.stdout.read()
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)  # the group this test started
    assert (proc.returncode, out) == (143, b"")


def test_no_lock_is_held_across_a_hang(fake_tools: Toolbox) -> None:
    tool = hanging(fake_tools)
    proc = start_check()
    try:
        assert proc.stdin is not None
        proc.stdin.write(b"{}")
        proc.stdin.close()
        wait_for(tool.state_dir / "hang.ready")
        second = raw_check(timeout=20)  # records, takes the state lock and answers meanwhile
        assert second.returncode == 0 and "decision_id" in json.loads(second.stdout)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert [c.seq for c in tool.calls] == [1, 2]


def test_a_stdin_that_never_closes_ends_as_a_harness_error(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.scenario("enforced_allow") | {"max_hang_seconds": 1})
    proc = start_check()  # stdin stays open and unwritten
    try:
        started = time.monotonic()
        proc.wait(timeout=15)
        assert time.monotonic() - started < 12
        assert proc.stderr is not None
        err = proc.stderr.read().decode()
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert proc.returncode == 99 and "harness error" in err and "max_hang_seconds" in err


def test_the_fakes_state_survives_a_scenario_change(fake_tools: Toolbox) -> None:
    tool = fg.install(fake_tools, fg.scenario("enforced_allow"))
    ident = json.loads(raw_check().stdout)["decision_id"]
    tool.set_scenario(fg.world({"other": fg.policy()}))  # the test's file changes, not the state
    out = gateway.gatectl(["gatectl"], ["outcome", ident, "agree", "--actor", "human:ann"])
    assert out.returncode == 0 and json.loads(out.stdout)["decision_id"] == ident
