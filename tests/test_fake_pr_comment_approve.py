"""The fake pr-comment's ``approve``: faithful to the pinned contract (#43).

Each test runs the fake through the real gateway (a real subprocess); every document it prints is
validated against the pinned ``cli/approve`` and ``cli/error`` schemas, and the goldens of the
pinned tag are reproduced from an equivalent scenario.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_pr_comment as fp
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import PINNED, assert_valid

A40 = "a" * 40
PR = fp.GH_PR
GOLDEN = PINNED / "pr-comment" / "golden"


def golden(name: str) -> Any:
    return json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))


def run(*args: str) -> gateway.Result:
    return gateway.pr_comment(["pr-comment"], list(args))


def sp(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["pr-comment", *args], capture_output=True, text=True, check=False,
        stdin=subprocess.DEVNULL,
    )  # fmt: skip


def doc(result: Any) -> Any:
    return json.loads(result.stdout)


@pytest.fixture
def tool(fake_tools: Toolbox) -> FakeTool:
    return fp.install(fake_tools, fp.world([fp.pr_state(PR, head_sha=A40)]))


def stable(value: Any) -> Any:
    """The scrub pr-comment's own golden test applies."""
    if isinstance(value, dict):
        return {k: ("<plan>" if k == "plan_sha256" else stable(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


# --- the goldens ----------------------------------


def test_the_result_and_the_dry_run_reproduce_the_goldens(tool: FakeTool) -> None:
    dry = run(*fp.approve_args(head=A40))
    assert dry.returncode == 0, dry.stdout + dry.stderr
    preview = doc(dry)
    assert_valid(preview, "pr-comment", "cli/approve")
    assert preview["dry_run"] is True and preview["plan"]["plan_sha256"] == preview["plan_sha256"]
    post = run(*fp.approve_args(head=A40, plan=preview["plan_sha256"]))
    assert post.returncode == 0, post.stdout + post.stderr
    result = doc(post)
    assert_valid(result, "pr-comment", "cli/approve")
    assert result["plan"] is None and result["plan_sha256"] == preview["plan_sha256"]
    for got in (preview, result):
        assert got["dedupe_key"].startswith("prc:approve:")
        assert re.fullmatch(r"prc:approve:[0-9a-f]{20}", got["dedupe_key"])
    assert stable({**result, "dedupe_key": "<key>"}) == golden("approve-result")
    assert stable({**preview, "plan": None, "dedupe_key": "<key>"}) == golden("approve-dry-run")


def test_the_dedupe_key_is_the_documented_hash(tool: FakeTool) -> None:
    pr_id = fp.pr_state(PR, head_sha=A40)["pr_id"]
    raw = json.dumps([pr_id, "approve", A40, "main", ""], ensure_ascii=False, separators=(",", ":"))
    expected = "prc:approve:" + hashlib.sha256(raw.encode()).hexdigest()[:20]
    assert doc(run(*fp.approve_args(head=A40)))["dedupe_key"] == expected


def test_the_body_is_the_attribution_line_and_the_marker(tool: FakeTool) -> None:
    got = doc(run(*fp.approve_args(head=A40)))
    (body,) = got["plan"]["bodies"]
    assert body["role"] == "body" and got["plan"]["inline_comments"] == []
    assert body["text"] == (
        f"Drafted with AI assistance · posted by `{fp.HUMAN[6:]}` after review · {A40[:12]}"
        "\n\n<!-- pr-comment:v1 -->"
    )
    assert body["bytes"] == len(body["text"].encode())
    cmd = got["plan"]["commands"][0]
    assert cmd[:3] == ["forgectl", "approve", PR] and "--expected-base=main" in cmd


def test_a_second_approval_is_already_posted_and_the_head_is_verified(tool: FakeTool) -> None:
    sha = doc(run(*fp.approve_args(head=A40)))["plan_sha256"]
    first = doc(run(*fp.approve_args(head=A40, plan=sha)))
    again = doc(run(*fp.approve_args(head=A40, plan=sha)))
    assert_valid(again, "pr-comment", "cli/approve")
    assert first["already_posted"] is False and again["already_posted"] is True
    assert again["ids"] == first["ids"] and again["review_id"] == first["review_id"]
    assert again["head_verified"] is True
    hint = doc(run(*fp.approve_args(head=A40)))
    assert hint["already_posted"] is True  # the dry run's hint


# --- the order and the refusals ----------------------------------


def test_both_pins_are_required_outside_an_interactive_run(tool: FakeTool) -> None:
    for argv in (
        ["approve", PR, "--expected-head", A40, "--actor", fp.HUMAN, "--dry-run", "--json"],
        ["approve", PR, "--expected-base=main", "--actor", fp.HUMAN, "--dry-run", "--json"],
        ["approve", PR, "--actor", fp.HUMAN, "--dry-run", "--json"],
    ):
        got = run(*argv)
        assert got.returncode == 2 and doc(got)["error"]["code"] == "usage"
        assert_valid(doc(got), "pr-comment", "cli/error")


def test_a_moved_head_or_base_is_refused_with_the_documented_reasons(tool: FakeTool) -> None:
    got = run(*fp.approve_args(head=fp.HEAD2))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "stale_head"
    assert doc(got)["error"]["details"]["head_sha"] == A40
    got = run(*fp.approve_args(head=A40, base="release"))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "stale_base"
    assert_valid(doc(got), "pr-comment", "cli/error")


@pytest.mark.parametrize("state", ["closed", "merged"])
def test_a_pull_request_that_is_not_open_is_refused_not_open(
    fake_tools: Toolbox, state: str
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(PR, head_sha=A40, state=state)]))
    got = run(*fp.approve_args(head=A40))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "not_open"


def test_a_wrong_plan_is_refused_plan_changed(tool: FakeTool) -> None:
    got = run(*fp.approve_args(head=A40, plan="0" * 64))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "plan_changed"
    assert doc(got)["error"]["details"]["plan_sha256"]


def test_without_yes_a_non_interactive_run_needs_confirmation(tool: FakeTool) -> None:
    argv = [a for a in fp.approve_args(head=A40, plan="0" * 64) if a != "--yes"]
    argv.remove("--expect-plan")
    argv.remove("0" * 64)
    got = run(*argv)
    assert got.returncode == 13 and doc(got)["error"]["code"] == "confirmation_required"


def test_self_approval_and_gitlab_drafts_are_refused_by_the_pre_check(
    fake_tools: Toolbox,
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(PR, head_sha=A40, author_is_me=True)]))
    got = run(*fp.approve_args(head=A40))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "self_approval"
    gl = fp.GL_PR
    fp.install(fake_tools, fp.world([fp.pr_state(gl, head_sha=A40, drafts=2)]))
    got = run(*fp.approve_args(pr=gl, head=A40))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "drafts_present"


def test_an_automatic_actor_needs_the_opt_in_and_a_decision_id(tool: FakeTool) -> None:
    got = run(*fp.approve_args(head=A40, actor="auto:review-watch"))
    assert got.returncode == 20 and doc(got)["error"]["reason"] == "auto_approve_disabled"


def test_a_gitlab_partial_approval_is_completed_by_a_rerun(fake_tools: Toolbox) -> None:
    gl = fp.GL_PR
    fp.install(fake_tools, fp.world([fp.pr_state(gl, head_sha=A40, state_step_fails=True)]))
    sha = doc(run(*fp.approve_args(pr=gl, head=A40)))["plan_sha256"]
    first = run(*fp.approve_args(pr=gl, head=A40, plan=sha))
    assert first.returncode == 12
    error = doc(first)["error"]
    assert (error["code"], error["landed"], error["retry"]) == (
        "outcome_partial", True, "same_command",
    )  # fmt: skip
    assert_valid(doc(first), "pr-comment", "cli/error")
    fp.install(fake_tools, fp.world([fp.pr_state(gl, head_sha=A40)]))
    done = run(*fp.approve_args(pr=gl, head=A40, plan=sha))
    assert done.returncode == 0
    got = doc(done)
    assert_valid(got, "pr-comment", "cli/approve")
    assert got["already_posted"] is True and got["follow_up_done"] is True
    assert got["review_id"] is None and got["thread_ids"] == []


@pytest.mark.parametrize(
    "code",
    ["approved_stale_head", "outcome_unknown", "rate_limited", "host_rejected", "vetoed"],
)
def test_faults_answer_with_the_pinned_envelope(fake_tools: Toolbox, code: str) -> None:
    extra = {"hook": "pre-post", "hook_stderr": "no"} if code == "vetoed" else {}
    fp.install(
        fake_tools,
        fp.world(
            [fp.pr_state(PR, head_sha=A40)],
            faults=[fp.fault(command="approve", mode="write", error=fp.error(code, **extra))],
        ),
    )
    sha = doc(run(*fp.approve_args(head=A40)))["plan_sha256"]
    got = run(*fp.approve_args(head=A40, plan=sha))
    assert got.returncode in (11, 12)
    assert_valid(doc(got), "pr-comment", "cli/error")
    assert doc(got)["error"]["code"] == code


def test_the_fault_selectors_know_the_approve_command_and_its_dry_run_mode(
    fake_tools: Toolbox,
) -> None:
    fp.install(
        fake_tools,
        fp.world(
            [fp.pr_state(PR, head_sha=A40)],
            faults=[fp.fault(command="approve", mode="dry_run", error=fp.error("rate_limited"))],
        ),
    )
    got = run(*fp.approve_args(head=A40))
    assert got.returncode == 12 and doc(got)["error"]["code"] == "rate_limited"
    # the review command is not affected by an approve fault
    review = run("review", PR, "--draft-file", "/nonexistent", "--dry-run", "--json")
    assert review.returncode == 2


# --- the surface ----------------------------------


def test_the_synopsis_flags_are_accepted(tool: FakeTool, tmp_path: Path) -> None:
    body = tmp_path / "body.txt"
    body.write_text("Looks good @amy.\n", encoding="utf-8")
    got = run(
        *fp.approve_args(head=A40)[:-1],
        "--body-file", str(body), "--dedupe-key", "prc:custom:1", "--decision-id=d-1",
        "--json",
    )  # fmt: skip
    assert got.returncode == 0, got.stdout + got.stderr
    parsed = doc(got)
    assert_valid(parsed, "pr-comment", "cli/approve")
    assert parsed["dedupe_key"] == "prc:custom:1" and parsed["mentions_neutralized"] == ["amy"]
    assert "Looks good" in parsed["plan"]["bodies"][0]["text"]


@pytest.mark.parametrize(
    "argv",
    [
        ["approve", PR, "--expected-base", "-x", "--expected-head", A40],
        ["approve", PR, "--expected-base=a b", "--expected-head", A40],
        ["approve", PR, "--expected-base=a..b", "--expected-head", A40],
        ["approve", PR, "--expected-base=main", "--expected-head", "abc"],
        ["approve", PR, "--expected-base=main", "--expected-head", A40, "--bogus"],
        ["approve", PR, "--expected-base=main", "--expected-base=other", "--expected-head", A40],
        ["approve", "-x", "--expected-base=main", "--expected-head", A40],
    ],
)
def test_malformed_approve_lines_exit_2(tool: FakeTool, argv: list[str]) -> None:
    got = sp(*argv, "--json")
    assert got.returncode == 2, got.stdout
    assert_valid(json.loads(got.stdout), "pr-comment", "cli/error")


def test_the_calls_are_recorded_with_their_mode(tool: FakeTool) -> None:
    sha = doc(run(*fp.approve_args(head=A40)))["plan_sha256"]
    run(*fp.approve_args(head=A40, plan=sha))
    assert [(c.extra["command"], c.extra["mode"]) for c in tool.calls] == [
        ("approve", "dry_run"), ("approve", "write"),
    ]  # fmt: skip
