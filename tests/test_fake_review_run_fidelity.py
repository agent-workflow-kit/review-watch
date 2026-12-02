"""The fake review-run against review-run v0.33.6's behavior, item by item (review round 1)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid, load
from tests.test_fake_review_run import PR, doc, launch, raw, rr


@pytest.fixture
def tool(fake_tools: Toolbox) -> FakeTool:
    return fr.install(fake_tools, fr.world())


INSTALL = "uv tool install git+https://github.com/agent-workflow-kit/"


def blocking_scenario(**extra: Any) -> dict[str, Any]:
    return {**fr.world(), "max_hang_seconds": 30, **extra}


def eventually(check: Callable[[], bool], what: str, seconds: float = 8.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError(f"never happened: {what}")


def start(*argv: str, stdin: Any = None) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["review-run", *argv],
        env=dict(os.environ),
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def finish(proc: subprocess.Popen[bytes], sig: int) -> tuple[int, bytes]:
    try:
        proc.send_signal(sig)  # the exact child this test started
        out, _ = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode, out


# --- R1: the blocked-launch envelopes have the real shapes -----------------------------------


@pytest.mark.parametrize(
    "name,tool,lower,details_keys",
    [
        ("blocked_tool_missing", "agent-spawn", None, {"install"}),
        ("blocked_tool_too_old", "agent-spawn", None, {"found", "minimum", "install"}),
        ("blocked_no_tmux", "termctl", "failed", None),
        ("blocked_schema_newer", None, None, None),
        ("blocked_state_unsafe", None, None, None),
        ("blocked_plugin_changed", None, None, None),
    ],
)
def test_blocked_launch_envelopes_have_the_real_shapes(
    fake_tools: Toolbox,
    name: str,
    tool: str | None,
    lower: str | None,
    details_keys: set[str] | None,
) -> None:
    fr.install(fake_tools, fr.scenario(name))
    error = json.loads(launch().stdout)["error"]
    assert_valid({"error": error}, "review-run", "cli/error")
    assert error.get("tool") == tool and error.get("lower_code") == lower
    if details_keys is None:
        assert "details" not in error
    else:
        assert set(error["details"]) == details_keys
        assert error["details"]["install"] == f"{INSTALL}agent-spawn"
    assert "tool" not in (error.get("details") or {})  # the tool is a top-level field


# --- R2: resume resolves the run before it reads the answer -----------------------------------


def test_resume_of_an_unknown_run_is_not_found_before_the_prompt_file_is_read(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))
    gone = str(tmp_path / "nope")
    result = rr("resume", "zzzzzzzz", "--prompt-file", gone, "--no-wait", "--json")
    assert (result.returncode, doc(result)["error"]["code"]) == (10, "not_found")
    known = rr("resume", "aaaaaaae", "--prompt-file", gone, "--no-wait", "--json")
    assert known.returncode == 2  # the run exists: now the answer is read


def test_a_malformed_run_ref_is_a_usage_error_before_the_prompt_file(tool: FakeTool) -> None:
    result = rr("resume", "AB", "--prompt-file", "/nonexistent", "--no-wait", "--json")
    assert result.returncode == 2
    assert doc(result)["error"]["message"] == "not a run id or run id prefix"  # not the file


# --- R3, R9: a signal during a blocking run or resume ----------------------------------------


@pytest.mark.parametrize(
    "sig,code",
    [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 130)],
)
def test_launcher_killed_during_a_blocking_run_leaves_the_run_found_canceled(
    fake_tools: Toolbox, sig: int, code: int
) -> None:
    fr.install(fake_tools, blocking_scenario())
    proc = start("run", PR, "--json")
    eventually(lambda: len(doc(rr("list", "--json"))["runs"]) == 1, "the run exists")
    assert finish(proc, sig) == (code, b"")  # run prints nothing when a signal ends it
    (run,) = doc(rr("list", "--json"))["runs"]
    assert_valid(run, "review-run", "cli/run")
    assert (run["state"], run["reason"], run["exit_code"]) == ("failed", "canceled", 143)
    assert run["cancel_requested_at"] is not None


@pytest.mark.parametrize("sig,code", [(signal.SIGTERM, 143), (signal.SIGHUP, 130)])
def test_a_signal_during_a_blocking_resume_cancels_the_run_and_resume_wait_ends_the_same_way(
    fake_tools: Toolbox, tmp_path: Path, sig: int, code: int
) -> None:
    fr.install(fake_tools, blocking_scenario(runs=[fr.run("rr-aaaaaaae", state="escalated")]))
    answer = tmp_path / "a.txt"
    answer.write_text("go", encoding="utf-8")
    proc = start("resume", "aaaaaaae", "--prompt-file", str(answer), "--json")
    eventually(lambda: doc(rr("show", "aaaaaaae", "--json"))["state"] == "running", "resumed")
    assert finish(proc, sig) == (code, b"")
    shown = doc(rr("show", "aaaaaaae", "--json"))
    assert (shown["state"], shown["reason"]) == ("failed", "canceled")


def test_sighup_ends_an_unguarded_command_with_129_and_sigterm_with_143(
    fake_tools: Toolbox,
) -> None:
    tool = fr.install(
        fake_tools,
        blocking_scenario(faults=[fr.fault(command="list", hang=True)]),
    )
    marker = tool.state_dir / "hang.ready"
    for sig, code in ((signal.SIGHUP, 129), (signal.SIGTERM, 143), (signal.SIGINT, 130)):
        marker.unlink(missing_ok=True)
        proc = start("list", "--json")
        eventually(marker.exists, "the fake parked", seconds=10)
        assert finish(proc, sig) == (code, b"")


# --- R4: cancel's action follows the run's state, phase and agent -----------------------------


def cancel(ref: str, *extra: str) -> dict[str, Any]:
    result = rr("cancel", ref, "--json", *extra)
    assert result.returncode == 0, result.stderr
    out = doc(result)
    assert_valid(out, "review-run", "cli/cancel")
    return out  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    "seed,action",
    [
        (fr.run("rr-bbbbbbbb", state="running", phase="session"), "stop"),
        (fr.run("rr-bbbbbbbb", state="running", phase="session", agent=False), "signal_launcher"),
        (fr.run("rr-bbbbbbbb", state="running", phase="prefetch"), "signal_runner"),
        (fr.run("rr-bbbbbbbb", state="running", phase="code_run"), "signal_runner"),
        (fr.run("rr-bbbbbbbb", state="escalated"), "none"),  # a parked agent is torn down
        (fr.run("rr-bbbbbbbb", state="escalated", reason="blocked"), "none"),
    ],
)
def test_cancel_chooses_its_action_from_state_phase_and_agent(
    fake_tools: Toolbox, seed: dict[str, Any], action: str
) -> None:
    fr.install(fake_tools, fr.world([seed]))
    dry = cancel("bbbbbbbb", "--dry-run")
    assert (dry["action"], dry["changed"], dry["dry_run"]) == (action, False, True)
    out = cancel("bbbbbbbb")
    assert (out["action"], out["changed"]) == (action, True)
    assert (out["run"]["state"], out["run"]["reason"]) == ("failed", "canceled")


def test_cancel_of_a_run_in_finalize_changes_nothing(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-bbbbbbbb", phase="finalize")]))
    out = cancel("bbbbbbbb")
    assert (out["action"], out["changed"], out["run"]["state"]) == ("none", False, "running")


def test_cancel_pending_leaves_the_row_running_with_the_request_recorded(
    fake_tools: Toolbox,
) -> None:
    fr.install(
        fake_tools,
        fr.world(
            [fr.run("rr-bbbbbbbb", phase="prefetch")],
            faults=[fr.fault(command="cancel", cancel_pending=True)],
        ),
    )
    out = cancel("bbbbbbbb")
    assert (out["changed"], out["action"]) == (False, "signal_runner")
    assert out["run"]["state"] == "running" and out["run"]["cancel_requested_at"]
    assert doc(rr("show", "bbbbbbbb", "--json"))["cancel_requested_at"]  # kept


def test_a_cancel_request_on_a_running_run_bumps_updated_at(fake_tools: Toolbox) -> None:
    fr.install(
        fake_tools,
        fr.world(
            [fr.run("rr-bbbbbbbb", phase="prefetch")],
            faults=[fr.fault(command="cancel", cancel_pending=True)],
        ),
    )
    before = doc(rr("show", "bbbbbbbb", "--json"))["updated_at"]
    out = cancel("bbbbbbbb")
    assert out["run"]["updated_at"] > before
    assert doc(rr("show", "bbbbbbbb", "--json"))["updated_at"] == out["run"]["updated_at"]


def test_resume_bumps_updated_at(fake_tools: Toolbox, tmp_path: Path) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))
    before = doc(rr("show", "aaaaaaae", "--json"))["updated_at"]
    answer = tmp_path / "a.txt"
    answer.write_text("go", encoding="utf-8")
    resumed = rr("resume", "aaaaaaae", "--prompt-file", str(answer), "--no-wait", "--json")
    assert resumed.returncode == 0
    assert doc(rr("show", "aaaaaaae", "--json"))["updated_at"] > before


def test_list_read_only_is_not_modeled(tool: FakeTool) -> None:
    result = raw("--json", "list", "--read-only")
    assert result.returncode == 99 and "not modeled" in result.stderr


# --- R5: --config is validated by run, list and export only -------------------------------------


@pytest.mark.parametrize("args", [["list"], ["export"], ["run", PR, "--no-wait"]])
def test_a_missing_config_is_config_invalid_for_run_list_and_export(
    tool: FakeTool, tmp_path: Path, args: list[str]
) -> None:
    result = raw("--json", "--config", str(tmp_path / "no.yaml"), *args)
    assert (result.returncode, doc(result)["error"]["code"]) == (2, "config_invalid")


def test_run_loads_the_config_before_it_checks_the_pr_shape(tool: FakeTool, tmp_path: Path) -> None:
    result = raw("--json", "--config", str(tmp_path / "no.yaml"), "run", "no-hash")
    assert doc(result)["error"]["code"] == "config_invalid"
    assert doc(raw("--json", "run", "no-hash"))["error"]["code"] == "usage"


def test_show_resume_and_cancel_do_not_fail_on_a_missing_config(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))
    cfg = ["--config", str(tmp_path / "no.yaml")]
    assert rr("show", "aaaaaaae", "--json", *cfg).returncode == 0
    assert rr("cancel", "aaaaaaae", "--json", "--dry-run", *cfg).returncode == 0
    answer = tmp_path / "a.txt"
    answer.write_text("go", encoding="utf-8")
    resumed = rr("resume", "aaaaaaae", "--prompt-file", str(answer), "--no-wait", "--json", *cfg)
    assert resumed.returncode == 0


# --- R6: an option value that looks like an option is refused as argparse does ---------------


@pytest.mark.parametrize(
    "value,accepted",
    [
        ("-x", False), ("--x", False), ("-x=1", False), ("-1a", False),
        ("-", True), ("-5", True), ("-5.5", True), ("-.5", True), ("-a b", True), ("a-b", True),
    ],
)  # fmt: skip
def test_an_option_value_starting_with_a_dash(tool: FakeTool, value: str, accepted: bool) -> None:
    result = raw("--json", "list", "--pr", value)
    if accepted:
        assert result.returncode == 0, result.stderr
    else:
        assert (result.returncode, doc(result)["error"]["code"]) == (2, "usage")
        assert "expected one argument" in result.stderr


def test_an_inline_value_may_start_with_a_dash(tool: FakeTool) -> None:
    assert raw("--json", "list", "--pr=-x").returncode == 0


# --- R7: durations and --since ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,ok",
    [
        ("05s", True), ("0005ms", True), ("36500d", True), ("1d", True),
        ("0", False), ("0s", False), ("00m", False), ("36501d", False),
        ("1000000000000000s", False), ("5", False), ("1w", False), ("", False), ("-1s", False),
    ],
)  # fmt: skip
def test_the_timeout_grammar(tool: FakeTool, text: str, ok: bool) -> None:
    result = raw("--json", "run", PR, "--no-wait", "--timeout", text)
    assert (result.returncode == 0) is ok, (text, result.stderr)


@pytest.mark.parametrize(
    "text,ok",
    [
        ("0", True), ("05s", True), ("36500d", True), ("36501d", False), ("5", False),
        ("2026-01-01T00:00:00Z", True), ("2026-01-01T00:00:00.123456789Z", True),
        ("2026-01-01T00:00:00.1+02:00", True),
        ("2026-01-01t00:00:00Z", False), ("2026-01-01T00:00:00z", False),
        ("2026-01-01T00:00:00.1234567890Z", False), ("2026-01-01T00:00:00.Z", False),
        ("2026-13-01T00:00:00Z", False), ("2026-01-01", False),
    ],
)  # fmt: skip
def test_the_since_grammar(tool: FakeTool, text: str, ok: bool) -> None:
    result = raw("--json", "list", "--since", text)
    assert (result.returncode == 0) is ok, (text, result.stderr)


# --- R8: skill, PR host and labels ---------------------------------------------------------------


@pytest.mark.parametrize(
    "skill,ok",
    [("p:s", True), ("review-run:review-pr", True), ("bare", True), ("-x", False),
     (":s", False), ("a b", False), ("a/b", False), ("x" * 129, False), ("x" * 128, True)],
)  # fmt: skip
def test_the_skill_follows_the_pinned_pattern(tool: FakeTool, skill: str, ok: bool) -> None:
    result = raw("--json", "run", PR, "--no-wait", "--skill", skill)
    assert (result.returncode == 0) is ok, (skill, result.stderr)


def test_a_pr_host_is_lower_cased_whichever_way_it_was_given(tool: FakeTool) -> None:
    pattern = load("review-run", "defs")["$defs"]["pr"]["pattern"]
    import re

    for arg in ("GitHub.COM/acme/widgets#7", "https://GITHUB.com/acme/widgets/pull/7"):
        obj = doc(launch(pr=arg))
        assert obj["pr"] == "github.com/acme/widgets#7" and obj["repo"] == "github.com/acme/widgets"
        assert re.fullmatch(pattern, obj["pr"])


def test_a_pr_that_cannot_be_canonical_is_refused_not_stored(tool: FakeTool) -> None:
    result = raw("--json", "run", "bad_host/o/r#7", "--no-wait")
    assert (result.returncode, doc(result)["error"]["code"]) == (2, "usage")
    assert doc(raw("--json", "list"))["runs"] == []


def test_duplicate_labels_are_kept_verbatim_as_the_pinned_multiset_says(tool: FakeTool) -> None:
    obj = doc(rr("run", PR, "--json", "--no-wait", "--label", "a=1", "--label", "a=1"))
    assert obj["labels"] == ["a=1", "a=1"]


# --- R10: the answer ----------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["\x00", "\x00\x00 \n", "​", "­‮", "\x07\x1b", "﻿"])
def test_control_and_format_characters_alone_are_an_empty_answer(
    fake_tools: Toolbox, tmp_path: Path, text: str
) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))
    f = tmp_path / "a.txt"
    f.write_text(text, encoding="utf-8")
    result = rr("resume", "aaaaaaae", "--prompt-file", str(f), "--no-wait", "--json")
    assert result.returncode == 2
    error = doc(result)["error"]
    assert error["message"] == "the answer is empty" and "details" not in error


def test_an_answer_above_the_limit_names_the_limit(fake_tools: Toolbox, tmp_path: Path) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))
    f = tmp_path / "big.txt"
    f.write_text("x" * (64 * 1024 + 1), encoding="utf-8")
    error = doc(rr("resume", "aaaaaaae", "--prompt-file", str(f), "--no-wait", "--json"))["error"]
    assert error["message"] == "the answer is above limits.max_answer_bytes"
    assert error["details"] == {"max": 65536}
    f.write_text("x" * (64 * 1024), encoding="utf-8")
    assert rr("resume", "aaaaaaae", "--prompt-file", str(f), "--no-wait", "--json").returncode == 0


# --- R11: list --label --------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["", "k" * 331, "a" * 330 + "b"])
def test_a_bad_list_label_filter_is_a_usage_error(tool: FakeTool, label: str) -> None:
    result = raw("--json", "list", "--label", label)
    ok = len(label) <= 330 and label != ""
    assert (result.returncode == 0) is ok, result.stderr
    if not ok:
        assert result.returncode == 2


def test_a_list_label_filter_up_to_330_characters_is_accepted(tool: FakeTool) -> None:
    assert raw("--json", "list", "--label", "k" * 330).returncode == 0


# --- R12: cron ----------------------------------------------------------------------------------


def test_cron_needs_install_or_uninstall(tool: FakeTool) -> None:
    for action in ("bogus", "Install", ""):
        result = raw("--json", "cron", action)
        assert (result.returncode, doc(result)["error"]["code"]) == (2, "usage")
    for action in ("install", "uninstall"):
        assert raw("cron", action).returncode == 99  # modeled as loud, not as a crontab write


# --- R13: a show whose refresh failed ------------------------------------------------------------


def test_a_failed_refresh_shows_the_stored_row_and_says_so_on_stderr(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.scenario("refresh_failed"))
    (found,) = doc(rr("list", "--json"))["runs"]
    result = rr("show", found["run_id"], "--json")
    assert result.returncode == 0 and doc(result) == found
    assert "review-run: not refreshed (failed)" in result.stderr
    quiet = rr("show", found["run_id"], "--json", "--no-refresh")
    assert quiet.returncode == 0 and "not refreshed" not in quiet.stderr
    draft = rr("show", found["run_id"], "--no-refresh")
    assert draft.returncode == 0


# --- R15: --help --------------------------------------------------------------------------------


@pytest.mark.parametrize("args", [["--help"], ["-h"], ["run", "--help"], ["list", "-h"]])
def test_help_prints_a_short_help_and_exits_0(tool: FakeTool, args: list[str]) -> None:
    result = raw(*args)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: review-run")
    assert result.stderr == ""


def test_a_long_option_with_an_inline_value_containing_a_space_parses(tool: FakeTool) -> None:
    result = raw("--json", "--config=/tmp/a b", "list")
    assert doc(result)["error"]["code"] == "config_invalid"  # parsed; the file is missing
