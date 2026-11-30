"""The real gatectl, as review-watch uses it (comments of the gatectl fake PR and PR #103).

A private gatectl home, rule-only and script-only policies (no model session). Shadow versus
enforced, the decision ids, outcomes and the automatic drop to shadow, the deadline, signals, the
state database lock and the missing-database refusal. `set ... enforced` needs a human, so it
runs on a pseudo-terminal.
"""

from __future__ import annotations

import json
import re
import signal
import sqlite3
import time
from typing import Any

import pytest

from tests.live.gate_setup import RULE_POLICY, set_state, write_gatectl_config
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
REPO = "git.example.test/sandbox/review-watch-live"
DECISION_ID = re.compile(r"gd-[a-z2-7]{12}")
SLOW = {
    "state": "shadow",
    "input": {"require": ["repo", "head_sha"]},
    "checks": [{"name": "slow", "type": "script", "argv": ["/bin/sleep", "30"], "timeout": "60s"}],
}
HUMAN = ["--actor", "human:live"]


def payload(tier: int = 1) -> bytes:
    return json.dumps({"repo": REPO, "head_sha": "a" * 40, "risk_tier": tier}).encode()


def check(world: LiveWorld, policy: str, tier: int = 1, *extra: str, timeout: float = 120.0) -> Any:
    out = world.tool(
        "gatectl",
        "check",
        policy,
        "--repo",
        REPO,
        "--input",
        "-",
        *extra,
        stdin=payload(tier),
        timeout=timeout,
    )
    return out


def state_dir(world: LiveWorld) -> Any:
    return world.xdg_state / "gatectl"


@pytest.fixture
def gate(tool_world: LiveWorld) -> LiveWorld:
    if "gatectl" not in tool_world.settings.tools:
        pytest.skip("tools.gatectl is not in the live settings")
    write_gatectl_config(tool_world, {"live-gate": RULE_POLICY, "slow": SLOW})
    valid = tool_world.tool("gatectl", "validate")
    assert valid.code == 0, f"the generated gatectl config is invalid: {valid.describe()}"
    return tool_world


def test_shadow_never_blocks_and_enforced_denies_with_the_documented_exits(gate: LiveWorld) -> None:
    """Shadow always exits 0 with a decision id; enforced exits 11 on deny and prints one stderr
    line; decision ids match `gd-[a-z2-7]{12}` and are not reused; a fractional `--timeout` is
    a usage error (exit 2)."""
    ids = []
    for tier in (1, 3):
        out = check(gate, "live-gate", tier)
        assert out.code == 0, out.describe()
        doc = parse_json(out)
        assert doc["shadow"] is True and doc["enforced"] is False
        assert DECISION_ID.fullmatch(doc["decision_id"])
        ids.append(doc["decision_id"])
    assert parse_json(check(gate, "live-gate", 3))["decision"] == "deny"
    set_state(gate, "live-gate", "enforced", REPO)
    allow = check(gate, "live-gate", 1)
    assert allow.code == 0 and parse_json(allow)["enforced"] is True
    deny = check(gate, "live-gate", 3)
    assert deny.code == 11, deny.describe()
    lines = [x for x in deny.err.splitlines() if x.startswith("gatectl:")]
    assert len(lines) == 1 and "deny live-gate" in lines[0], deny.err
    ids += [parse_json(allow)["decision_id"], parse_json(deny)["decision_id"]]
    assert len(set(ids)) == len(ids)
    bad = check(gate, "live-gate", 1, "--timeout", "1.5")
    assert bad.code == 2, bad.describe()
    assert len([x for x in bad.err.splitlines() if x.startswith("gatectl:")]) == 1


def test_outcomes_are_idempotent_and_a_disagree_drops_the_gate_to_shadow(gate: LiveWorld) -> None:
    """Outcome filing: a repeat is `changed: false`; an automatic `agree` never counts; a
    `disagree` on an enforced allow drops the scope to shadow; an unknown id is 10 and a prefix
    that is too short (`gd-`) is a usage error, 2. (An ambiguous prefix, 21, needs two ids that
    share six characters and is not produced here.)"""
    set_state(gate, "live-gate", "enforced", REPO)
    first = parse_json(check(gate, "live-gate"))
    second = parse_json(check(gate, "live-gate"))
    filed = gate.tool("gatectl", "outcome", first["decision_id"], "agree", *HUMAN, "--json")
    assert filed.code == 0 and parse_json(filed)["changed"] is True, filed.describe()
    repeat = gate.tool("gatectl", "outcome", first["decision_id"], "agree", *HUMAN, "--json")
    assert repeat.code == 0 and parse_json(repeat)["changed"] is False, repeat.describe()
    auto = gate.tool(
        "gatectl",
        "outcome",
        second["decision_id"],
        "agree",
        "--actor",
        "auto:review-watch",
        "--json",
    )
    assert auto.code == 0, auto.describe()
    shown = parse_json(gate.tool("gatectl", "show", second["decision_id"], "--json"))
    assert shown["effective_outcome"] == "pending", "an automatic agree must never count"
    assert gate.tool("gatectl", "outcome", "gd-aaaaaaaaaaaa", "agree", *HUMAN, "--json").code == 10
    assert gate.tool("gatectl", "outcome", "gd-", "agree", *HUMAN, "--json").code == 2
    miss = gate.tool(
        "gatectl",
        "outcome",
        second["decision_id"],
        "disagree",
        "--actor",
        "auto:review-watch",
        "--signal",
        "revert",
        "--json",
    )
    assert miss.code == 0 and parse_json(miss).get("miss"), miss.describe()
    after = check(gate, "live-gate")
    assert after.code == 0, after.describe()
    doc = parse_json(after)
    assert doc["enforced"] is False and doc["shadow"] is True, "the disagree must drop to shadow"


def test_a_usage_error_before_reading_stdin_is_a_clean_exit(gate: LiveWorld) -> None:
    """A gatectl that exits before reading stdin must not hang the writer (the EPIPE path)."""
    out = gate.tool(
        "gatectl",
        "check",
        "live-gate",
        "--timeout",
        "nope",
        "--input",
        "-",
        stdin=b"x" * (1 << 20),
        timeout=60,
    )
    assert out.code == 2 and not out.timed_out, out.describe()


@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)]
)
def test_signals_exit_128_plus_n_with_no_json_and_record_nothing(
    gate: LiveWorld, sig: signal.Signals, code: int
) -> None:
    child = gate.runner.start(
        [str(gate.settings.tool("gatectl")), "check", "slow", "--repo", REPO, "--input", "-"],
        env=gate.env(), cwd=gate.work, stdin=payload(),
    )  # fmt: skip
    child.write_stdin()
    time.sleep(2.0)
    child.signal_child(sig)
    out = child.finish(30)
    assert out.code == code and out.out == "", out.describe()
    listing = gate.tool("gatectl", "decisions", "--policy", "slow", "--json")
    assert listing.code == 0 and not parse_json(listing).get("decisions", []), listing.describe()


def test_a_deadline_answers_escalate_timeout_within_the_budget(gate: LiveWorld) -> None:
    """`--timeout 3` over a 30 s script: escalate/timeout in about 3 s plus the record reserve;
    exit 0 in shadow and 13 when enforced. review-watch waits `gate.timeout` plus 30 s."""
    started = time.monotonic()
    shadow = check(gate, "slow", 1, "--timeout", "3")
    elapsed = time.monotonic() - started
    assert shadow.code == 0, shadow.describe()
    doc = parse_json(shadow)
    assert doc["decision"] == "escalate" and doc["reason"] == "timeout", doc
    assert elapsed < 3 + 2 + 10, f"the deadline took {elapsed:.1f}s"
    set_state(gate, "slow", "enforced", REPO)
    assert check(gate, "slow", 1, "--timeout", "3").code == 13


def test_a_locked_state_db_is_a_shadow_failure_and_an_enforced_exit_1(gate: LiveWorld) -> None:
    """The write lock held elsewhere: exit 0 with `error` in shadow, exit 1 when enforced."""
    assert check(gate, "live-gate").code == 0
    db = state_dir(gate) / "state.db"
    lock = sqlite3.connect(str(db), timeout=0.1, isolation_level=None)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        shadow = check(gate, "live-gate")
        assert shadow.code == 0, shadow.describe()
        doc = parse_json(shadow)
        assert doc.get("error") and "decision_id" not in doc
    finally:
        lock.close()
    set_state(gate, "live-gate", "enforced", REPO)
    lock = sqlite3.connect(str(db), timeout=0.1, isolation_level=None)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        assert check(gate, "live-gate").code == 1
    finally:
        lock.close()


def test_a_missing_state_db_with_an_audit_history_refuses_to_start_over(gate: LiveWorld) -> None:
    assert check(gate, "live-gate").code == 0
    (state_dir(gate) / "state.db").unlink()
    for sidecar in ("state.db-wal", "state.db-shm"):
        path = state_dir(gate) / sidecar
        if path.exists():
            path.unlink()
    out = check(gate, "live-gate")
    assert out.code == 1, out.describe()
    assert "state_db_missing" in out.out + out.err


def test_an_invalid_sibling_policy_adds_the_config_problem_warning(gate: LiveWorld) -> None:
    """PR #103 / the fake's note: `config_problem` blocks `acts` while any policy is invalid."""
    write_gatectl_config(
        gate, {"live-gate": RULE_POLICY, "broken": {"state": "shadow", "checks": "not-a-list"}}
    )
    out = check(gate, "live-gate")
    assert out.code == 0, out.describe()
    assert "config_problem" in parse_json(out)["warnings"]


def test_concurrent_checks_share_one_state_db(gate: LiveWorld) -> None:
    children = [
        gate.runner.start(
            [str(gate.settings.tool("gatectl")), "check", "live-gate", "--repo", REPO,
             "--input", "-"],
            env=gate.env(), cwd=gate.work, stdin=payload(),
        )
        for _ in range(4)
    ]  # fmt: skip
    for child in children:
        child.write_stdin()
    results = [child.finish(60) for child in children]
    assert [r.code for r in results] == [0, 0, 0, 0], [r.describe() for r in results]
    ids = {parse_json(r)["decision_id"] for r in results}
    assert len(ids) == 4
    stats = gate.tool("gatectl", "stats", "--policy", "live-gate", "--json")
    assert stats.code == 0, stats.describe()
