"""Behavior of the fake pr-comment: argv grammar, draft check, review dry run and post, faults.

Each test runs the fake through the real gateway (a real subprocess). Every document it prints is
validated against the pinned schemas.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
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


def test_version_fault_validates_and_fires(fake_tools: Toolbox) -> None:
    fault = fp.fault(command="--version", mode="version", error=fp.error("internal"))
    fp.install(fake_tools, fp.world(faults=[fault]))
    result = sp("--version")
    assert result.returncode != 0 and "internal" in result.stderr + result.stdout


def test_help_mode_fault_validates(fake_tools: Toolbox) -> None:
    # the fake records help calls with mode "help"; a fault selecting that mode is a valid scenario
    tool = fp.install(
        fake_tools, fp.world(faults=[fp.fault(mode="help", error=fp.error("internal"))])
    )
    result = sp("--help")
    assert result.returncode == 0
    assert tool.calls[0].extra["mode"] == "help"


USAGE = "usage"
INVALID_PR = "invalid_pr"


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("review",), USAGE),
        (("review", fp.GH_PR), USAGE),  # no --draft-file
        (("review", fp.GH_PR, "--draft-file"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--expected-base", "main"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--bogus"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "extra"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--dry-run=1"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--actor", "robot"), USAGE),
        (
            (
                "review",
                fp.GH_PR,
                "--draft-file",
                "d.json",
                "--actor",
                "human:a",
                "--actor",
                "auto:b",
            ),
            USAGE,
        ),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--decision-id", "-x"), USAGE),  # needs =
        (("review", fp.GH_PR, "--draft-file", "d.json", "--expect-plan", "abc"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--expected-head", "abc"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--rev", "x"), USAGE),  # no abbreviations
        (("review", "-x", "--draft-file", "d.json"), INVALID_PR),
        (("--", "review", fp.GH_PR, "--draft-file", "d.json"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--override-escalation=nope"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--override-escalation=forgectl"), USAGE),
        (("review", fp.GH_PR, "--draft-file", "d.json", "--allow-mention", "bob"), USAGE),
    ],
)
def test_usage_errors_exit_2_with_the_envelope(
    tool: FakeTool, args: Sequence[str], code: str
) -> None:
    result = sp("--json", *args)
    assert result.returncode == 2, result.stderr
    got = doc(result)
    assert got["error"]["code"] == code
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
    ("argv", "code"),
    [
        (["review", fp.GH_PR, "--draft-file", "d", "--json=1"], USAGE),
        (["review", "-", "--draft-file", "d"], INVALID_PR),
        (["review", "--draft-file", "d", "--json"], USAGE),  # no PR
        (
            [
                "review",
                fp.GH_PR,
                "--draft-file",
                "d",
                "--decision-id",
                "x/",
                "--decision-id",
                "a b",
            ],
            USAGE,
        ),
        (["draft", "check"], USAGE),
        (["draft", "new"], USAGE),
        (["draft", "bogus"], USAGE),
        (["export", "--since", "7"], USAGE),
        (["comment", fp.GH_PR, "--body-file", "b", "--expected-base", "main"], USAGE),
        (["resolve", fp.GH_PR, "--thread", "gh:ic:X"], USAGE),
        (["reply", fp.GH_PR, "--body-file", "-", "--to", "nonsense"], USAGE),
        (["review", fp.GH_PR, "--draft-file", "d", "--hook", "post-merge=true"], USAGE),
        (["review", fp.GH_PR, "--draft-file", "d", "--reanchor-to", "ab"], USAGE),
        (["review", fp.GH_PR, "--draft-file", "d", "--dedupe-key", "bad key"], USAGE),
        (["review", fp.GH_PR, "--draft-file", "d", "--expect-plan", "A" * 64], USAGE),
        ([*(["review"] * 1), fp.GH_PR, "--draft-file", "d", *(["--yes"] * 1100)], USAGE),
    ],
)
def test_more_refused_command_lines(tool: FakeTool, argv: list[str], code: str) -> None:
    got = sp(*argv, "--json")
    assert got.returncode == 2, (got.stdout, got.stderr)
    assert doc(got)["error"]["code"] == code
    assert tool.calls[-1].extra.get("command") is None  # nothing was run


# `--` (argparse, allow_abbrev=False): the real parser was read at v0.39.1 and a replica of its
# structure (subparsers, a required option, a positional) was run on Python 3.12 and 3.13, which
# agree on every case below. A `--` that does not touch a positional is an unrecognized argument.
@pytest.mark.parametrize(
    ("argv", "code", "message"),
    [
        (("review", fp.GH_PR, "--draft-file", "d", "--"), USAGE, "unrecognized arguments"),
        (("review", fp.GH_PR, "--draft-file", "d", "--", "extra"), USAGE, "unrecognized"),
        (("comment", fp.GH_PR, "--body-file", "b", "--"), USAGE, "unrecognized arguments"),
        (("export", "--"), USAGE, "unrecognized arguments"),
        (("validate", "--"), USAGE, "unrecognized arguments"),
        (("review", "--draft-file", "d", "--", "-x"), INVALID_PR, "invalid PR"),
        (
            ("review", "--", "-x", "--draft-file", "d"),
            USAGE,
            "arguments are required: --draft-file",
        ),
        (("--", "review", fp.GH_PR, "--draft-file", "d"), USAGE, "not allowed before the command"),
        (("draft", "--", "check", "x"), USAGE, "not allowed before the command"),
        # the pre-check scans the global value flags only, as the real _VALUE_FLAGS does
        (
            ("--dedupe-key", "--", "review", fp.GH_PR, "--draft-file", "d"),
            USAGE,
            "not allowed before the command",
        ),
        (("--dedupe-key", "review", "-", "--draft-file", "d"), INVALID_PR, "invalid PR"),
    ],
)
def test_dash_dash_handling(tool: FakeTool, argv: Sequence[str], code: str, message: str) -> None:
    got = sp("--json", *argv)
    assert got.returncode == 2, (got.stdout, got.stderr)
    err = doc(got)["error"]
    assert err["code"] == code
    assert message in err["message"]
    assert_valid(doc(got), "pr-comment", "cli/error")


def test_a_dash_dash_that_touches_a_positional_is_accepted(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    before = sp("review", "--draft-file", str(path), "--dry-run", "--actor", fp.ACTOR, "--json",
                "--", fp.GH_PR)  # fmt: skip
    assert before.returncode == 0, before.stdout + before.stderr
    check = sp("draft", "check", "--json", str(path), "--")
    assert check.returncode == 0, check.stdout + check.stderr


def test_a_negative_number_like_token_is_the_positional(tool: FakeTool, tmp_path: Path) -> None:
    """argparse takes ``-1`` as the path of ``draft check`` (the parser has no such option)."""
    got = sp("draft", "check", "-1", "--json")
    assert got.returncode == 2
    assert doc(got)["errors"] == [
        {"pointer": "", "message": "draft file cannot be opened", "kind": None}
    ]
    assert tool.calls[-1].extra["command"] == "draft check"


@pytest.mark.parametrize("extra", [["--json"], []])
@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_prints_usage_on_stdout_and_exits_0(
    tool: FakeTool, flag: str, extra: list[str]
) -> None:
    got = sp(flag, *extra)
    assert (got.returncode, got.stderr) == (0, "")
    assert got.stdout.startswith("usage: pr-comment")
    sub = sp("review", flag, *extra)
    assert (sub.returncode, sub.stderr) == (0, "")
    assert sub.stdout.startswith("usage: pr-comment")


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


# --- the limits of the grammars (grammars.py and cli.py at v0.39.1) ---------------------------


def dry(path: Path, *extra: str, actor: str = fp.ACTOR) -> subprocess.CompletedProcess[str]:
    return sp("review", fp.GH_PR, "--draft-file", str(path), "--dry-run", "--actor", actor,
              "--json", *extra)  # fmt: skip


def test_the_argv_token_cap_is_1024(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    base = [
        "review",
        fp.GH_PR,
        "--draft-file",
        str(path),
        "--dry-run",
        "--actor",
        fp.ACTOR,
        "--json",
    ]
    padding = ["--yes"] * (1024 - len(base))
    assert sp(*base, *padding).returncode == 0
    over = sp(*base, *padding, "--yes")
    assert over.returncode == 2
    assert doc(over)["error"]["code"] == "usage"
    assert "too many arguments" in doc(over)["error"]["message"]


def test_at_most_32_decision_ids(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    ids = [f"--decision-id=d{i}" for i in range(33)]
    assert dry(path, *ids[:32]).returncode == 0
    over = dry(path, *ids)
    assert over.returncode == 2
    err = doc(over)["error"]
    assert (err["code"], err["message"]) == ("usage", "at most 32 --decision-id values")


@pytest.mark.parametrize(
    ("flag", "ok", "too_long"),
    [
        ("--dedupe-key", "k" * 128, "k" * 129),
        ("--decision-id", "d" * 128, "d" * 129),
        ("--actor", "auto:" + "a" * 64, "auto:" + "a" * 65),
    ],
)
def test_a_value_of_the_longest_length_is_accepted_and_one_more_is_refused(
    tool: FakeTool, tmp_path: Path, flag: str, ok: str, too_long: str
) -> None:
    path = draft_path(tmp_path)
    if flag == "--actor":
        assert dry(path, actor=ok).returncode == 0
        refused = dry(path, actor=too_long)
    else:
        assert dry(path, f"{flag}={ok}").returncode == 0
        refused = dry(path, f"{flag}={too_long}")
    assert refused.returncode == 2
    assert doc(refused)["error"]["code"] == "usage"


# --- state files and the record ---------------------------------------------------------------


def test_the_state_files_are_private_to_the_user(tool: FakeTool, tmp_path: Path) -> None:
    path = draft_path(tmp_path)
    old = os.umask(0o022)  # the fake inherits the umask of its caller
    try:
        plan = doc(run(*fp.review_args(path)))["plan_sha256"]
        assert run(*fp.review_args(path, plan=plan)).returncode == 0
    finally:
        os.umask(old)
    files = sorted(p.name for p in tool.state_dir.iterdir())
    assert "state.json" in files and "state.json.tmp" not in files
    for name in ("state.json", "state.lock", "calls.jsonl"):
        assert stat.S_IMODE((tool.state_dir / name).stat().st_mode) == 0o600, name


def wait_for(predicate: Any, what: str) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def test_a_caller_holding_stdin_open_does_not_keep_the_call_unrecorded(
    tool: FakeTool,
) -> None:
    """The call is recorded (with its argv) before stdin is read; the text is added at EOF."""
    text = json.dumps(fp.draft())
    child = subprocess.Popen(
        [
            "pr-comment",
            "review",
            fp.GH_PR,
            "--draft-file",
            "-",
            "--dry-run",
            "--actor",
            fp.ACTOR,
            "--json",
        ],  # fmt: skip
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for(lambda: len(tool.calls) == 1, "the call to be recorded")
        assert tool.calls[0].stdin is None and tool.calls[0].extra["mode"] == "dry_run"
        out, _ = child.communicate(text, timeout=20)
    finally:
        if child.poll() is None:
            child.kill()  # a child this test started, by its own handle
            child.wait()
    assert child.returncode == 0, out
    (call,) = tool.calls
    assert call.stdin == text and call.extra["command"] == "review"


def test_a_stdin_nobody_closes_is_a_harness_error_not_a_hang(fake_tools: Toolbox) -> None:
    """The shared stdin deadline (``max_hang_seconds``): an open pipe that is never written to or
    closed ends the fake with exit 99 and a harness-error line, after the call was recorded."""
    tool = fp.install(fake_tools, {**fp.scenario("github_open"), "max_hang_seconds": 1})
    child = subprocess.Popen(
        ["pr-comment", "draft", "check", "-", "--json"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        child.wait(timeout=30)  # stdin is left open until the fake gives up
        assert child.stderr is not None
        err = child.stderr.read()
    finally:
        if child.poll() is None:
            child.kill()  # a child this test started, by its own handle
            child.wait()
    assert child.returncode == 99, err
    assert "harness error" in err and "max_hang_seconds" in err
    assert len(tool.calls) == 1


def _load_fake_module() -> Any:
    import importlib.util

    path = Path(__file__).parent / "fakebin" / "fake_pr_comment.py"
    spec = importlib.util.spec_from_file_location("fake_pr_comment_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("code", "forbidden"),
    [
        (0x00, True),
        (0x08, True),
        (0x09, False),
        (0x0A, False),
        (0x0B, True),
        (0x1F, True),
        (0x20, False),
        (0x7E, False),
        (0x7F, True),
        (0x9F, True),
        (0xA0, False),
        (0xD800, True),
        (0xDFFF, True),
        (0xE000, False),
    ],
)
def test_fake_forbidden_character_boundaries(code: int, forbidden: bool) -> None:
    module = _load_fake_module()
    assert module.has_forbidden("a" + chr(code) + "b") is forbidden
