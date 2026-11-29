"""Behavior of the fake pr-comment: argv grammar, draft check, review dry run and post, faults.

Each test runs the fake through the real gateway (a real subprocess). Every document it prints is
validated against the pinned schemas.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Result
from tests import fakes_pr_comment as fp
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid


def run(*args: str, stdin: str | bytes | None = None) -> Result:
    return gateway.pr_comment(["pr-comment"], list(args), stdin=stdin)


def sp(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Any argv shape (the gateway's typed call only runs `review` and `draft check`)."""
    return subprocess.run(
        ["pr-comment", *args],
        capture_output=True,
        text=True,
        input=stdin,
        check=False,
        stdin=None if stdin is not None else subprocess.DEVNULL,
    )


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
        "valid": True,
        "schema_version": 1,
        "draft_id": fp.DRAFT_ID,
        "findings": 1,
        "errors": [],
    }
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
        {
            "pointer": "/findings/0/line",
            "message": "must be an integer of at least 1, or null",
            "kind": None,
        }
    ]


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


def test_every_flag_the_synopsis_accepts_is_accepted(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    got = sp(
        "--json", "--verbose", "--config", str(tmp_path / "c.yaml"), "review", fp.GH_PR,
        "--draft-file", str(path), "--dry-run", "--reanchor-to", fp.HEAD.upper(),
        "--expected-head", fp.HEAD, "--dedupe-key", "k:1", "--actor", fp.ACTOR,
        "--decision-id", "a", "--decision-id=-b", "--hook", "pre-post=true",
        "--yes",
    )  # fmt: skip
    assert got.returncode == 0, got.stdout + got.stderr
    assert doc(got)["dedupe_key"] == "k:1"


def test_a_human_may_pass_the_human_only_flags(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    got = sp(
        "review", fp.GH_PR, "--draft-file", str(path), "--dry-run", "--actor", fp.HUMAN,
        "--override-escalation=pr-comment", "--override-escalation", "forgectl", "--json",
    )  # fmt: skip
    assert got.returncode == 0, got.stdout + got.stderr
    assert "--override-escalation" in doc(got)["plan"]["commands"][0]


def test_global_flags_are_accepted_before_and_after_the_command(
    tool: FakeTool, tmp_path: Path
) -> None:
    text = json.dumps(fp.draft())
    for argv in (
        ("--json", "draft", "check", "-"),
        ("draft", "--json", "check", "-"),
        ("draft", "check", "--json", "-"),
        ("draft", "check", "-", "--json"),
    ):
        got = sp(*argv, stdin=text)
        assert got.returncode == 0, argv
        assert doc(got)["valid"] is True


def test_a_scalar_flag_given_twice_with_the_same_value_is_accepted(
    tool: FakeTool, tmp_path: Path
) -> None:
    path = draft_path(tmp_path)
    got = sp("review", fp.GH_PR, "--draft-file", str(path), "--dry-run", "--json",
             "--actor", fp.ACTOR, "--actor", fp.ACTOR)  # fmt: skip
    assert got.returncode == 0, got.stdout


@pytest.mark.parametrize(
    "argv",
    [
        ["review", fp.GH_PR, "--draft-file", "d", "--json=1"],
        ["review", "-", "--draft-file", "d"],
        ["review", "--draft-file", "d", "--json"],  # no PR
        ["review", fp.GH_PR, "--draft-file", "d", "--decision-id", "x/", "--decision-id", "a b"],
        ["draft", "check"],
        ["draft", "new"],
        ["draft", "bogus"],
        ["export", "--since", "7"],
        ["comment", fp.GH_PR, "--body-file", "b", "--expected-base", "main"],
        ["resolve", fp.GH_PR, "--thread", "gh:ic:X"],
        ["reply", fp.GH_PR, "--body-file", "-", "--to", "nonsense"],
        ["review", fp.GH_PR, "--draft-file", "d", "--hook", "post-merge=true"],
        ["review", fp.GH_PR, "--draft-file", "d", "--reanchor-to", "ab"],
        ["review", fp.GH_PR, "--draft-file", "d", "--dedupe-key", "bad key"],
        ["review", fp.GH_PR, "--draft-file", "d", "--expect-plan", "A" * 64],
        [*(["review"] * 1), fp.GH_PR, "--draft-file", "d", *(["--yes"] * 1100)],
    ],
)
def test_more_refused_command_lines(tool: FakeTool, argv: list[str]) -> None:
    got = sp(*argv, "--json")
    assert got.returncode == 2, (got.stdout, got.stderr)
    assert doc(got)["error"]["code"] in ("usage", "invalid_pr")
    assert tool.calls[-1].extra.get("command") is None  # nothing was run


def test_help_is_not_modeled(tool: FakeTool) -> None:
    assert sp("--help").returncode == 99


def test_a_draft_that_cannot_be_read_is_invalid_draft(tool: FakeTool, tmp_path: Path) -> None:
    got = run(*fp.review_args(tmp_path / "missing.json"))
    assert got.returncode == 2
    assert doc(got)["error"]["code"] == "invalid_draft"
    assert doc(got)["error"]["details"]["errors"][0]["message"] == "draft file cannot be opened"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("\ufeff{}", "draft starts with a byte order mark"),
        ('{"a": 1, "a": 2}', "draft has an object with a duplicate key"),
        ('{"a": NaN}', "draft holds NaN or infinity, which JSON cannot represent"),
        ("{", "draft is not valid JSON"),
    ],
)
def test_draft_check_names_what_is_wrong_with_the_json(
    tool: FakeTool, tmp_path: Path, raw: str, message: str
) -> None:
    got = run("draft", "check", str(write(tmp_path, raw)), "--json")
    assert got.returncode == 2
    assert doc(got)["errors"] == [{"pointer": "", "message": message, "kind": None}]
    assert_valid(doc(got), "pr-comment", "cli/draft-check")


def write(tmp_path: Path, raw: str) -> Path:
    path = tmp_path / "raw.json"
    path.write_bytes(raw.encode("utf-8"))
    return path


def test_an_unsupported_schema_version_is_named(tool: FakeTool, tmp_path: Path) -> None:
    path = fp.write_draft(tmp_path / "d.json", fp.draft(schema_version=2))
    got = run(*fp.review_args(path))
    assert got.returncode == 2
    err = doc(got)["error"]
    assert (err["code"], err["details"]) == ("unsupported_draft_version", {"supported": [1]})
    check = run("draft", "check", str(path), "--json")
    assert doc(check)["errors"][0]["message"] == "is not a supported version"


def test_a_text_problem_is_invalid_text_with_the_pointer(tool: FakeTool, tmp_path: Path) -> None:
    path = fp.write_draft(tmp_path / "d.json", fp.draft(body="x\x01y"))
    got = run(*fp.review_args(path))
    err = doc(got)["error"]
    assert got.returncode == 2
    assert (err["code"], err["details"]) == (
        "invalid_text", {"pointer": "/body", "kind": "control_character"}
    )  # fmt: skip
    fenced = fp.write_draft(tmp_path / "f.json", fp.draft(body="```suggestion\nx\n```"))
    assert doc(run(*fp.review_args(fenced)))["error"]["details"]["kind"] == "suggestion_fence"


def test_the_human_output_of_an_error_is_one_line_and_verbose_adds_the_code(
    tool: FakeTool, tmp_path: Path
) -> None:
    got = sp("review", fp.GH_PR, "--draft-file", str(tmp_path / "x"), "--verbose")
    assert got.stdout == ""
    assert got.stderr.splitlines()[0].startswith("pr-comment: ")
    assert "code=invalid_draft" in got.stderr
    quiet = sp("review", fp.GH_PR, "--draft-file", str(tmp_path / "x"), "--quiet", "--verbose")
    assert "code=" not in quiet.stderr and quiet.stderr.count("\n") == 1
