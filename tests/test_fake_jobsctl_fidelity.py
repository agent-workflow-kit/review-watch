"""The fake jobsctl against jobsctl v0.36.2's behavior, item by item (review round 1)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_jobsctl as fj
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid
from tests.test_fake_jobsctl import HUMAN, doc, jc

JID = "jb-abcd2345"


def raw(*args: str, stdin: str | None = "") -> gateway.Result:
    return gateway.run(["jobsctl", *args], timeout=30, stdin=stdin)


@pytest.fixture
def tool(fake_tools: Toolbox) -> FakeTool:
    return fj.install(fake_tools, fj.world())


def add(*extra: str, argv: tuple[str, ...] = ("x",)) -> dict[str, Any]:
    result = jc("add", "--queue", "reviews", "--json", *extra, "--", *argv)
    assert result.returncode == 0, result.stderr
    out = doc(result)
    assert_valid(out, "jobsctl", "cli/add")
    return out["job"]  # type: ignore[no-any-return]


# --- J1: the command is found past --config's value; other commands take -- ---------------------


def test_the_command_is_found_past_the_config_value(tool: FakeTool, tmp_path: Path) -> None:
    cfg = tmp_path / "jobsctl.yaml"
    cfg.write_text("{}\n", encoding="utf-8")
    result = raw("--config", str(cfg), "add", "--json", "--", "echo", "--queue", "x")
    assert result.returncode == 0, result.stderr
    assert doc(result)["job"]["argv"] == ["echo", "--queue", "x"]
    assert tool.calls[0].extra["job_argv"] == ["echo", "--queue", "x"]
    assert raw("--config", str(cfg), "--json", "add", "--", "y").returncode == 0


def test_a_command_other_than_add_takes_a_double_dash_like_argparse(
    fake_tools: Toolbox,
) -> None:
    fj.install(fake_tools, fj.scenario("job_queued"))
    shown = raw("show", "--json", "--", fj.JOB)
    assert shown.returncode == 0 and doc(shown)["id"] == fj.JOB
    stray = raw("show", "--", fj.JOB, "--json")  # after -- everything is positional
    assert stray.returncode == 2
    assert "unrecognized argument: --json" in stray.stderr  # a declared option is named


# --- J2: JOBSCTL_ names are reserved ---


@pytest.mark.parametrize("flag,value", [("--env", "JOBSCTL_X=1"), ("--pass-env", "JOBSCTL_X")])
def test_a_jobsctl_prefixed_variable_is_refused(tool: FakeTool, flag: str, value: str) -> None:
    result = raw("--json", "add", flag, value, "--", "x")
    assert (result.returncode, doc(result)["error"]["code"]) == (2, "usage")
    assert doc(result)["error"]["message"] == (
        f"argument {flag}: invalid variable name: JOBSCTL_ is reserved"
    )
    assert (
        raw("--json", "add", flag, value.replace("JOBSCTL_", "JOBSCTL"), "--", "x").returncode == 0
    )


# --- J3: rank follows pinned, priority, position, id ---


def test_rank_orders_pinned_then_priority_then_position_then_id(tool: FakeTool) -> None:
    a = add()  # position 1
    b = add("--priority", "5")
    c = add("--pin")
    d = add("--top")  # head of the position order
    e = add()
    ranks = {j["id"]: doc(jc("show", j["id"], "--json"))["rank"] for j in (a, b, c, d, e)}
    assert ranks == {c["id"]: 1, b["id"]: 2, d["id"]: 3, a["id"]: 4, e["id"]: 5}
    assert a["rank"] == 1  # the add output was computed when the job was added
    assert c["rank"] == 1 and c["pinned"] is True  # pinned goes ahead of a and b at once


def test_rank_counts_only_the_queue_and_only_queued_jobs(fake_tools: Toolbox) -> None:
    fj.install(
        fake_tools,
        fj.world([
            fj.job("jb-aaaaaa23", status="running"),
            fj.job("jb-aaaaaa24", status="queued", queue="other"),
        ]),
    )  # fmt: skip
    assert add()["rank"] == 1
    assert doc(jc("show", "jb-aaaaaa24", "--json"))["rank"] == 1
    assert doc(jc("show", "jb-aaaaaa23", "--json"))["rank"] is None


# --- J4: blocked_by of a queued job ---


@pytest.mark.parametrize(
    "world,expected",
    [
        ({}, None),
        ({"queues": {"reviews": {"cap": 0}}}, "queue_paused"),
        ({"global_cap": 0}, "global_paused"),
        ({"env_file": "unavailable"}, "env_file_unavailable"),
        ({"env_file": "available", "env_defined": ["GH_TOKEN"]}, None),
        ({"queues": {"reviews": {"cap": 0}}, "global_cap": 0}, "queue_paused"),
        ({"env_file": "unavailable", "global_cap": 0}, "env_file_unavailable"),
    ],
)
def test_blocked_by_is_the_first_reason_that_applies(
    fake_tools: Toolbox, world: dict[str, Any], expected: str | None
) -> None:
    job = fj.job(fj.JOB, status="queued", pass_env=["GH_TOKEN"])
    fj.install(fake_tools, {**fj.world([job]), **world})
    out = doc(jc("show", fj.JOB, "--json"))
    assert_valid(out, "jobsctl", "cli/show")
    assert out["blocked_by"] == expected


def test_not_before_blocks_until_it_passes_and_comes_first(fake_tools: Toolbox) -> None:
    later = fj.job(fj.JOB, status="queued", not_before="2026-10-02T12:00:05.000Z")
    past = fj.job("jb-aaaaaa23", status="queued", not_before="2026-10-02T11:59:59.000Z")
    fj.install(fake_tools, {**fj.world([later, past], global_cap=0)})
    assert doc(jc("show", fj.JOB, "--json"))["blocked_by"] == "not_before"
    assert doc(jc("show", "jb-aaaaaa23", "--json"))["blocked_by"] == "global_paused"


def test_a_job_that_is_not_queued_is_never_blocked(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, {**fj.world([fj.job(fj.JOB, status="running")], global_cap=0)})
    assert doc(jc("show", fj.JOB, "--json"))["blocked_by"] is None


# --- J5: signals ---


def _wait_for_hang(tool: FakeTool) -> None:
    """Wait (bounded) for the fake to report it is parked with its signal handlers installed."""
    marker = tool.state_dir / "hang.ready"
    deadline = time.monotonic() + 10
    while not marker.exists():
        assert time.monotonic() < deadline, "the fake never parked"
        time.sleep(0.02)


def _signal_capacity(fake_tools: Toolbox, sig: int, *flags: str) -> tuple[int, bytes, bytes]:
    tool = fj.install(
        fake_tools,
        {**fj.world(faults=[fj.fault(command="capacity", hang=True)]), "max_hang_seconds": 30},
    )
    proc = subprocess.Popen(
        ["jobsctl", "capacity", *flags],
        env=dict(os.environ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _wait_for_hang(tool)
        proc.send_signal(sig)  # the exact child this test started
        out, err = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode, out, err


def test_sigint_prints_the_interrupted_envelope_and_exits_130(fake_tools: Toolbox) -> None:
    code, out, _ = _signal_capacity(fake_tools, signal.SIGINT, "--json")
    assert code == 130
    assert json.loads(out) == {"error": {"code": "interrupted", "message": "interrupted"}}


def test_sigint_in_human_mode_says_so_on_stderr(fake_tools: Toolbox) -> None:
    code, out, err = _signal_capacity(fake_tools, signal.SIGINT)
    assert (code, out, err) == (130, b"", b"jobsctl: error: interrupted\n")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_sigterm_and_sighup_end_the_process_by_their_default_disposition(
    fake_tools: Toolbox, sig: int
) -> None:
    code, out, err = _signal_capacity(fake_tools, sig, "--json")
    assert (code, out, err) == (-sig, b"", b"")


# --- J6: human output ---


def test_capacity_prints_one_line_per_queue_and_the_global_line(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("capacity_global_tighter"))
    out = jc("capacity")
    assert out.stdout == (
        "reviews: cap=5 running=1 queued=0 free=4 effective_free=1\n"
        "global: cap=2 running=1 queued=0 free=1\n"
    )
    assert jc("capacity", "--quiet").stdout == ""


def test_cancel_prints_the_real_words(fake_tools: Toolbox) -> None:
    fj.install(
        fake_tools,
        fj.world([fj.job("jb-aaaaaa22", status="queued"), fj.job("jb-aaaaaa23", status="done")]),
    )
    assert jc("cancel", "jb-aaaaaa22", "--dry-run").stdout == "would jb-aaaaaa22: canceled\n"
    assert jc("cancel", "jb-aaaaaa22", "--quiet").stdout == ""
    assert jc("cancel", "jb-aaaaaa22").stdout == "jb-aaaaaa22: already canceled\n"
    assert jc("cancel", "jb-aaaaaa23").stdout == "jb-aaaaaa23: already done\n"
    assert jc("cancel", "jb-aaaaaa23", "--dry-run").stdout == "would jb-aaaaaa23: already done\n"


def test_cancel_says_canceled_when_it_changed_something(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="held")]))
    assert jc("cancel", "jb-aaaaaa22").stdout == "jb-aaaaaa22: canceled\n"


def test_resolve_prints_resolved_or_already(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("held_exit_13"))
    assert jc("resolve", fj.JOB, "--dry-run").stdout == f"would {fj.JOB}: resolved\n"
    assert jc("resolve", fj.JOB, "--quiet").stdout == ""
    assert jc("resolve", fj.JOB).stdout == f"{fj.JOB}: already done\n"
    assert jc("resolve", fj.JOB, "--dry-run").stdout == f"would {fj.JOB}: already done\n"


def test_resolve_prints_resolved_when_it_changed_the_job(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("held_exit_13"))
    assert jc("resolve", fj.JOB).stdout == f"{fj.JOB}: resolved\n"


# --- J7: show's output ---


def test_show_output_is_null_unless_the_scenario_supplies_it(fake_tools: Toolbox) -> None:
    printed = {"tail": "x\n", "bytes_seen": 2, "truncated": False,
               "updated_at": "2026-03-10T09:00:00.000Z"}  # fmt: skip
    fj.install(
        fake_tools,
        fj.world(
            [fj.job("jb-aaaaaa22", status="running"), fj.job("jb-aaaaaa23", status="running")],
            outputs={"jb-aaaaaa23": printed},
        ),
    )
    assert doc(jc("show", "jb-aaaaaa22", "--json"))["output"] is None
    shown = doc(jc("show", "jb-aaaaaa23", "--json"))
    assert shown["output"] == printed
    assert_valid(shown, "jobsctl", "cli/show")
    assert doc(jc("show", "jb-aaaaaa23", "--json", "--no-output"))["output"] is None


# --- J8: refusal details ---


def test_live_has_no_details_and_not_held_only_the_status(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="running")]))
    live = doc(jc("cancel", "jb-aaaaaa22", "--json"))["error"]
    assert (live["reason"], "details" in live) == ("live", False)
    assert live["message"] == "jb-aaaaaa22 is running; cancel --force stops it"
    held = doc(jc("resolve", "jb-aaaaaa22", "--json"))["error"]
    assert held["details"] == {"status": "running"}
    assert held["message"] == "jb-aaaaaa22 is running, not held"


# --- J9: message wording ---


def stderr_of(*args: str) -> str:
    result = raw(*args)
    assert result.returncode == 2, (args, result.returncode)
    return result.stderr.strip()


def test_an_unknown_option_is_named_only_when_some_command_declares_it(tool: FakeTool) -> None:
    assert stderr_of("add", "--top2", "--", "x") == (
        "jobsctl: error: unrecognized argument at position 2"
    )
    assert stderr_of("capacity", "--force") == "jobsctl: error: unrecognized argument: --force"
    assert stderr_of("capacity", "stray", "stray", "x") == (
        "jobsctl: error: unrecognized argument at position 2 or 3"
    )
    assert "secret-token" not in stderr_of("capacity", "secret-token")


def test_the_required_argument_texts(tool: FakeTool) -> None:
    assert stderr_of("resolve") == "jobsctl: error: the following arguments are required: id"
    assert stderr_of("show") == "jobsctl: error: show needs exactly one of <id> and --unique-key"
    assert stderr_of("cron") == (
        "jobsctl: error: the following arguments are required: <install|uninstall>"
    )
    assert (
        stderr_of("capacity", "--queue")
        == "jobsctl: error: argument --queue: expected one argument"
    )
    assert stderr_of("add") == "jobsctl: error: add needs a command: put its argv after --"


def test_value_messages_state_the_rule_and_never_quote_the_input(tool: FakeTool) -> None:
    cases = {
        (
            "add",
            "--priority",
            "x",
            "--",
            "z",
        ): "argument --priority: invalid priority: not an integer",
        ("add", "--priority", "2000", "--", "z"): (
            "argument --priority: invalid priority: must be -1000 to 1000"
        ),
        ("add", "--label", "nokey", "--", "z"): (
            "argument --label: invalid label: expected key=value"
        ),
        ("add", "--label", "UP=v", "--", "z"): (
            "argument --label: invalid label key: use [a-z0-9][a-z0-9_.-]{0,63}"
        ),
        (
            "add",
            "--env",
            "NOEQ",
            "--",
            "z",
        ): "argument --env: invalid --env entry: expected NAME=value",
        ("add", "--cwd", "rel", "--", "z"): "argument --cwd: --cwd must be an absolute path",
        (
            "add",
            "--timeout",
            "0s",
            "--",
            "z",
        ): "argument --timeout: invalid duration: a duration is "
        "<integer><unit> with unit s, m, h or d, the integer at least 1 without leading zeros "
        "(e.g. 30s, 10m)",
        ("resolve", "jb-abc"): (
            "argument id: invalid job id: a job id is jb- plus 8 characters of a-z2-7, or a "
            "prefix of at least 4 characters"
        ),
        ("resolve", JID, "--as", "queued"): (
            "argument --as: invalid choice (choose from 'done', 'failed', 'canceled')"
        ),
        ("add", "--actor", "robot:x", "--", "z"): (
            "argument --actor: actor must look like human:<name> or auto:<name> "
            "(name: 1 to 64 of A-Za-z0-9._@-)"
        ),
    }
    for argv, message in cases.items():
        assert stderr_of(*argv) == f"jobsctl: error: {message}", argv


def test_an_unknown_command_lists_the_choices(tool: FakeTool) -> None:
    text = stderr_of("nosuchcommand")
    assert text.startswith("jobsctl: error: unknown command: choose from add, list, show, wait")
    assert "nosuchcommand" not in text and "_shim" not in text


def test_not_found_and_ambiguous_quote_the_prefix_as_jobsctl_does(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22"), fj.job("jb-aaaaaa23")]))
    missing = jc("show", "bbbb", "--json")
    assert doc(missing)["error"]["message"] == "no job matches 'jb-bbbb'"
    many = jc("show", "aaaa", "--json")
    assert doc(many)["error"]["message"] == "'jb-aaaa' matches 2 jobs"
    attempt = jc("show", "aaaaaa22", "--attempt", "5", "--json")
    assert doc(attempt)["error"]["message"] == "job jb-aaaaaa22 has no attempt 5"


def test_the_actor_auto_jobsctl_is_reserved_but_not_its_lookalikes(tool: FakeTool) -> None:
    assert raw("--json", "add", "--actor", "auto:jobsctl", "--", "x").returncode == 2
    assert raw("--json", "add", "--actor", "auto:jobsctl2", "--", "x").returncode == 0


# --- J10: option values that look like options ---


@pytest.mark.parametrize(
    "value,accepted",
    [("-x", False), ("--x", False), ("-1a", False), ("-", True), ("-5", True), ("-a b", True)],
)
def test_an_option_value_starting_with_a_dash(tool: FakeTool, value: str, accepted: bool) -> None:
    result = raw("--json", "add", "--unique-key", value, "--", "x")
    if accepted:  # the unique key grammar decides then, not the dash
        assert "expected one argument" not in result.stderr
    else:
        assert (result.returncode, doc(result)["error"]["code"]) == (2, "usage")
        assert "expected one argument" in doc(result)["error"]["message"]


def test_a_negative_number_is_a_value(tool: FakeTool) -> None:
    assert add("--priority", "-5")["priority"] == -5
    assert raw("--json", "add", "--priority=-5", "--", "x").returncode == 0


# --- J11: pass_env_undefined wording ---


@pytest.mark.parametrize(
    "world,message",
    [
        ({}, "--pass-env GH_TOKEN: no env_file is configured"),
        ({"env_file": "unavailable"}, "--pass-env GH_TOKEN: env_file is unavailable"),
        (
            {"env_file": "available", "env_defined": ["OTHER"]},
            "--pass-env GH_TOKEN: it is not defined in env_file",
        ),
    ],
)
def test_the_pass_env_undefined_message_says_why(
    fake_tools: Toolbox, world: dict[str, Any], message: str
) -> None:
    fj.install(fake_tools, {**fj.world(), **world})
    out = doc(jc("add", "--pass-env", "GH_TOKEN", "--json", "--", "x"))
    assert [w["message"] for w in out["warnings"]] == [message]
    err = jc("add", "--pass-env", "GH_TOKEN", "--", "x").stderr
    assert f"jobsctl: warning: {message}\n" in err


def test_a_defined_name_has_no_warning(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(env_defined=["GH_TOKEN"]))
    assert doc(jc("add", "--pass-env", "GH_TOKEN", "--json", "--", "x"))["warnings"] == []


# --- J12: cancel --force of a running job ---


def test_cancel_force_of_a_running_job_is_loud_after_the_human_gate(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="running")]))
    plain = jc("cancel", "jb-aaaaaa22", "--json")
    assert (plain.returncode, doc(plain)["error"]["reason"]) == (20, "live")
    gate = jc("cancel", "jb-aaaaaa22", "--force", "--json", "--actor", "auto:x")
    assert (gate.returncode, doc(gate)["error"]["code"]) == (13, "needs_human")
    assert doc(gate)["error"]["message"] == (
        "cancel --force needs a human: run it from a terminal or pass --actor human:<user>"
    )
    human = jc("cancel", "jb-aaaaaa22", "--force", "--json", *HUMAN)
    assert (human.returncode, human.stdout) == (99, "")
    assert "fake jobsctl: not modeled" in human.stderr


# --- J13: the default cwd ---


def test_pwd_is_the_default_cwd_only_when_it_names_the_current_directory(
    tool: FakeTool, tmp_path: Path
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    other = tmp_path / "other"
    other.mkdir()

    def cwd_for(pwd: str) -> str:
        done = subprocess.run(
            ["jobsctl", "add", "--json", "--", "x"],
            cwd=real,
            env={**os.environ, "PWD": pwd},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(done.stdout)["job"]["cwd"]  # type: ignore[no-any-return]

    assert cwd_for(str(link)) == str(link)  # a symlink to the current directory: kept
    assert cwd_for(str(other)) == str(real)  # another directory: the resolved path
    assert cwd_for(str(tmp_path / "gone")) == str(real)  # a stale one
    assert cwd_for("relative") == str(real)


# --- J16: the sibling's parser table (tests/test_cli_surface.py at v0.36.2), modeled commands ---


# argv rows copied from the sibling's VALID table; each must parse (never exit 2 or fail inside the
# fake). A row may end anywhere after the parse: not found (10), not modeled (99), created (0).
VALID: list[list[str]] = [
    ["add", "--env=A=x y", "--", "x"],
    ["add", "--cwd=/a b", "--", "x"],
    [
        "add",
        "--queue",
        "q1",
        "--unique-key",
        "k:1",
        "--priority",
        "-5",
        "--top",
        "--pin",
        "--cwd",
        "/a/b/../c",
        "--env",
        "A=b=c",
        "--env",
        "B=",
        "--pass-env",
        "TOKEN",
        "--label",
        "k=v=w",
        "--label",
        "x=",
        "--timeout",
        "10m",
        "--max-retries",
        "100",
        "--kill-grace",
        "2h",
        "--no-start",
        "--wait",
        "--wait-timeout",
        "30s",
        "--actor",
        "human:me",
        "--decision-id",
        "d1",
        "--decision-id",
        "d2",
        "--yes",
        "--",
        "echo",
        "--json",
        "-x",
    ],
    ["add", "--timeout", "none", "--", "true"],
    ["--json", "add", "--", "true"],
    ["add", "--json", "--", "true"],
    ["add", "--", "--dry-run"],
    ["show", JID, "--attempt", "2", "--no-output"],
    ["show", "--unique-key", "K"],
    ["show", "abcd"],
    ["show", "jb-abcd"],
    ["resolve", JID],
    ["resolve", JID, "--as", "failed", "--note-file", "-"],
    ["cancel", JID, "--force", "--wait-timeout", "0"],
    ["cancel", "--queue", "q", "--label", "a=b", "--all"],
    ["cancel", "--unique-key", "k", "--force"],
    ["capacity", "--queue", "q"],
    ["capacity"],
]

INVALID: list[list[str]] = [
    ["add", "--queue", "Bad Queue", "--", "x"],
    ["add", "--queue", "-x", "--", "x"],
    ["add", "--queue", "a" * 65, "--", "x"],
    ["add", "--priority", "1001", "--", "x"],
    ["add", "--priority", "x", "--", "x"],
    ["add", "--cwd", "relative", "--", "x"],
    ["add", "--cwd", "", "--", "x"],
    ["add", "--env", "NOEQUALS", "--", "x"],
    ["add", "--env", "JOBSCTL_X=1", "--", "x"],
    ["add", "--env", "1A=1", "--", "x"],
    ["add", "--pass-env", "JOBSCTL_X", "--", "x"],
    ["add", "--pass-env", "A-B", "--", "x"],
    ["add", "--label", "nokey", "--", "x"],
    ["add", "--label", "UP=v", "--", "x"],
    ["add", "--label", "k=sp ace", "--", "x"],
    ["add", "--timeout", "0s", "--", "x"],
    ["add", "--timeout", "1w", "--", "x"],
    ["add", "--timeout", "-1m", "--", "x"],
    ["add", "--timeout", "", "--", "x"],
    ["add", "--kill-grace", "none", "--", "x"],
    ["add", "--max-retries", "101", "--", "x"],
    ["add", "--max-retries", "-1", "--", "x"],
    ["add", "--unique-key", "", "--", "x"],
    ["add", "--unique-key", "a b", "--", "x"],
    ["add", "--wait-timeout", "0s", "--wait", "--", "x"],
    ["add", "--actor", "bad", "--", "x"],
    ["add", "--actor", "human:", "--", "x"],
    ["add", "--actor", "robot:x", "--", "x"],
    ["add", "--decision-id", "bad id", "--", "x"],
    ["add", "--bogus", "--", "x"],
    ["add", "stray", "--", "x"],
    ["add", "--prio", "1", "--", "x"],  # abbreviations are not accepted
    ["show", "jb-abc"],
    ["show", "abc"],
    ["show", "jb-ABCD"],
    ["show", "jb-abcd1"],
    ["show", "jb-abcdefghi"],
    ["show", JID, "--attempt", "0"],
    ["resolve", JID, "--as", "queued"],
    ["list", "--status", "bogus"],
    ["list", "--limit", "0"],
    ["list", "--limit", "x"],
    ["nosuchcommand"],
    ["--config"],
]


@pytest.mark.parametrize("argv", VALID, ids=[" ".join(a[:3]) for a in VALID])
def test_valid_invocations_parse(tool: FakeTool, argv: list[str]) -> None:
    result = raw(*argv)
    assert result.returncode != 2, result.stderr
    assert "harness error" not in result.stderr, result.stderr


@pytest.mark.parametrize("argv", INVALID, ids=[" ".join(a[:4]) for a in INVALID])
def test_invalid_invocations_are_usage_errors(tool: FakeTool, argv: list[str]) -> None:
    result = raw("--json", *argv)
    assert result.returncode == 2, result.stdout
    assert doc(result)["error"]["code"] == "usage"


def test_double_dash_for_add_keeps_everything_after_verbatim(tool: FakeTool) -> None:
    out = doc(raw("--json", "add", "--", "sh", "-c", "echo hi", "--", "--queue", "x"))
    assert out["job"]["argv"] == ["sh", "-c", "echo hi", "--", "--queue", "x"]
    assert out["job"]["queue"] == "default"


def test_add_without_double_dash_is_refused_for_its_empty_argv(tool: FakeTool) -> None:
    assert raw("--json", "add", "--queue", "q").returncode == 2
