"""Behavior of the fake pr-comment: argv grammar, draft check, review dry run and post, faults.

Each test runs the fake through the real gateway (a real subprocess). Every document it prints is
validated against the pinned schemas.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Result
from tests import fakes_pr_comment as fp
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid, problems


def run(*args: str, stdin: str | bytes | None = None) -> Result:
    return gateway.pr_comment(["pr-comment"], list(args), stdin=stdin)


def sp(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Any argv shape (the gateway's typed call only runs `review` and `draft check`)."""
    return subprocess.run(
        ["pr-comment", *args], capture_output=True, text=True, input=stdin, check=False,
        stdin=None if stdin is not None else subprocess.DEVNULL,
    )  # fmt: skip


def doc(result: Result | subprocess.CompletedProcess[str]) -> Any:
    return json.loads(result.stdout)


@pytest.fixture
def tool(fake_tools: Toolbox) -> FakeTool:
    return fp.install(fake_tools, fp.scenario("github_open"))


def draft_path(tmp_path: Path, **kw: Any) -> Path:
    return fp.write_draft(tmp_path / "draft.json", fp.draft(**kw))


# --- version and grammar ---------------------------------------------------------------------


def test_version(tool: FakeTool) -> None:
    result = sp("--version")
    assert (result.returncode, result.stdout) == (0, f"pr-comment {fp.VERSION}\n")


@pytest.mark.parametrize(
    "args",
    [
        ("review",),
        ("review", fp.GH_PR),  # no --draft-file
        ("review", fp.GH_PR, "--draft-file"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--expected-base", "main"),  # no such flag
        ("review", fp.GH_PR, "--draft-file", "d.json", "--bogus"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "extra"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--dry-run=1"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--actor", "robot"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--actor", "human:a", "--actor", "auto:b"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--decision-id", "-x"),  # needs =
        ("review", fp.GH_PR, "--draft-file", "d.json", "--expect-plan", "abc"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--expected-head", "abc"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--rev", "x"),  # no abbreviations
        ("review", "-x", "--draft-file", "d.json"),
        ("--", "review", fp.GH_PR, "--draft-file", "d.json"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--override-escalation=nope"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--override-escalation=forgectl"),
        ("review", fp.GH_PR, "--draft-file", "d.json", "--allow-mention", "bob"),
    ],
)
def test_usage_errors_exit_2_with_the_envelope(tool: FakeTool, args: Sequence[str]) -> None:
    result = sp("--json", *args)
    assert result.returncode == 2, result.stderr
    got = doc(result)
    assert got["error"]["code"] in ("usage", "invalid_pr")
    assert_valid(got, "pr-comment", "cli/error")


def test_an_unmodeled_command_is_a_harness_exit_not_a_pr_comment_code(tool: FakeTool) -> None:
    result = sp("comment", fp.GH_PR, "--body-file", "-", stdin="x")
    assert result.returncode == 99
    assert "not modeled" in result.stderr


# --- draft check -----------------------------------------------------------------------------


def test_draft_check_of_a_valid_draft_on_stdin_records_the_stdin(tool: FakeTool) -> None:
    text = json.dumps(fp.draft())
    result = run("draft", "check", "-", "--json", stdin=text)
    assert result.returncode == 0, result.stderr
    assert_valid(doc(result), "pr-comment", "cli/draft-check")
    assert doc(result) == {
        "valid": True, "schema_version": 1, "draft_id": fp.DRAFT_ID, "findings": 1, "errors": []
    }  # fmt: skip
    (call,) = tool.calls
    assert call.stdin == text


def test_draft_check_of_an_invalid_draft_exits_2_with_the_result(
    tool: FakeTool, tmp_path: Path
) -> None:
    bad = fp.draft(findings=[fp.finding("f1", line=0)])
    result = run("draft", "check", str(fp.write_draft(tmp_path / "d.json", bad)), "--json")
    assert result.returncode == 2
    assert_valid(doc(result), "pr-comment", "cli/draft-check")
    assert doc(result)["errors"] == [
        {"pointer": "/findings/0/line", "message": "must be an integer of at least 1, or null",
         "kind": None}
    ]  # fmt: skip


# --- review dry run and post -----------------------------------------------------------------


def test_a_dry_run_prints_the_plan_and_posts_nothing(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    dry = run(*fp.review_args(path))
    assert dry.returncode == 0, dry.stdout + dry.stderr
    got = doc(dry)
    assert_valid(got, "pr-comment", "cli/review")
    assert got["dry_run"] is True and got["plan"]["plan_sha256"] == got["plan_sha256"]
    # nothing landed: the post is not a duplicate
    post = run(*fp.review_args(path, plan=got["plan_sha256"]))
    assert post.returncode == 0, post.stdout + post.stderr
    posted = doc(post)
    assert_valid(posted, "pr-comment", "cli/review")
    assert posted["already_posted"] is False and posted["plan_sha256"] == got["plan_sha256"]
    again = doc(run(*fp.review_args(path, plan=got["plan_sha256"])))
    assert again["already_posted"] is True
