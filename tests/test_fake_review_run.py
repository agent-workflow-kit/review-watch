"""The fake review-run: argument grammar, run bookkeeping, outcome mapping, faults and signals.

Everything runs the fake through the real gateway (a real subprocess on a private PATH)."""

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
from review_watch.gateway import Outcome, Result
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid, problems

PR = fr.PR
LABELS = ("--label", "rw-item=it-1", "--label", "rw-round=1")


def rr(*args: str, stdin: str | None = None) -> Result:
    """The fake through the real gateway: a read, or a launch (``run`` needs ``--no-wait``)."""
    return gateway.review_run(["review-run"], list(args), stdin=stdin)


def raw(*args: str, timeout: float = 30, stdin: str | None = None) -> Result:
    return gateway.run(["review-run", *args], timeout=timeout, stdin=stdin)


def doc(result: Result) -> Any:
    return json.loads(result.stdout)


@pytest.fixture
def tool(fake_tools: Toolbox) -> FakeTool:
    return fr.install(fake_tools, fr.world())


def launch(*extra: str, pr: str = PR) -> Result:
    return rr("run", pr, "--json", "--mode", "headless", "--no-wait", *LABELS, *extra)


# --- version and the grammar --------------------------------------------------------------


def test_version(tool: FakeTool) -> None:
    assert raw("--version").stdout == f"review-run {fr.VERSION}\n"


@pytest.mark.parametrize(
    "args",
    [
        ["run"],  # no pr
        ["run", "no-hash", "--no-wait"],
        ["run", "-x#1"],
        ["run", "h/o/r#0"],
        ["run", "h/o/r#1", "--mode", "fast"],
        ["run", "h/o/r#1", "--timeout", "0"],
        ["run", "h/o/r#1", "--timeout", "soon"],
        ["run", "h/o/r#1", "--actor", "me"],
        ["run", "h/o/r#1", "--decision-id", "bad id"],
        ["run", "h/o/r#1", "--hook", "nocommand"],
        ["run", "h/o/r#1", "--nope"],
        ["run", "h/o/r#1", "--no-wait=1"],
        ["run", "h/o/r#1", "h/o/r#2"],
        ["run", "h/o/r#1", "--label", "Bad=1"],
        ["run", "h/o/r#1", "--label", "nokey"],
        ["run", "h/o/r#1", "--override-escalation"],  # no human actor and no TTY
        ["run", "h/o/r#1", "--override-escalation", "--actor", "auto:x"],
        ["resume", "rr-aaaaaaaa"],  # --prompt-file is required
        ["show"],
        ["list", "--state", "bogus"],
        ["list", "--limit", "0"],
        ["list", "--since", "yesterday"],
        ["bogus"],
        [],
    ],
)
def test_usage_errors_exit_2_with_the_envelope_and_no_run(tool: FakeTool, args: list[str]) -> None:
    result = raw("--json", *args)
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "usage"
    assert result.stderr.startswith("review-run: usage: ")
    assert problems(doc(result), "review-run", "cli/error") == []
    assert raw("--json", "list").stdout and doc(raw("--json", "list"))["runs"] == []


def test_a_usage_error_message_never_echoes_the_input(tool: FakeTool) -> None:
    result = raw("--json", "run", "h/o/r#1", "--label", "secret-token-value")
    assert "secret-token-value" not in result.stdout
    assert doc(result)["error"]["message"] == "a label is not key=value in the label grammar"


def test_reserved_and_too_many_labels_carry_their_reason(tool: FakeTool) -> None:
    reserved = raw("--json", "run", "h/o/r#1", "--label", "owner=me")
    assert (reserved.returncode, doc(reserved)["error"]["reason"]) == (2, "label_reserved")
    many = [x for i in range(61) for x in ("--label", f"k{i}=v")]
    result = raw("--json", "run", "h/o/r#1", *many)
    assert doc(result)["error"]["reason"] == "too_many_labels"
    assert doc(result)["error"]["details"] == {"max": 60}


def test_global_flags_are_accepted_before_and_after_the_command(tool: FakeTool) -> None:
    assert raw("--json", "list").stdout == raw("list", "--json").stdout
    assert raw("--quiet", "--verbose", "list", "--json").returncode == 0


def test_a_missing_config_file_is_config_invalid(tool: FakeTool, tmp_path: Path) -> None:
    result = raw("--json", "--config", str(tmp_path / "nope.yaml"), "list")
    assert (result.returncode, doc(result)["error"]["code"]) == (2, "config_invalid")


@pytest.mark.parametrize(
    "args",
    [["wait", "rr-aaaaaaaa"], ["reconcile"], ["prune", "--older-than", "1d"], ["cron", "install"],
     ["export"], ["export", "--log"], ["run", "h/o/r#1", "--dry-run"]],
)  # fmt: skip
def test_an_unmodeled_command_is_loud_and_not_a_review_run_exit_code(
    tool: FakeTool, args: list[str]
) -> None:
    result = raw(*args)
    assert result.returncode == 99
    assert "fake review-run: not modeled" in result.stderr
    assert result.stdout == ""


def test_help_is_unmodeled(tool: FakeTool) -> None:
    assert raw("--help").returncode == 99


# --- run --no-wait --------------------------------------------------------------------------


def test_run_no_wait_prints_the_new_running_run_and_exits_0(tool: FakeTool) -> None:
    result = launch()
    assert result.returncode == 0
    obj = doc(result)
    assert_valid(obj, "review-run", "cli/run")
    assert (obj["state"], obj["phase"], obj["exit_code"]) == ("running", "session", None)
    assert obj["labels"] == ["rw-item=it-1", "rw-round=1"]
    assert obj["pr"] == PR and obj["repo"] == "github.com/acme/widgets"
    assert obj["agent_id"] and obj["csession_id"]
    assert [c.extra["command"] for c in tool.calls] == ["run"]


def test_run_no_wait_without_json_prints_the_run_id(tool: FakeTool) -> None:
    result = rr("run", PR, "--no-wait")
    assert result.returncode == 0
    assert result.stdout == f"{doc(rr('list', '--json'))['runs'][0]['run_id']}\n"


def test_run_ids_are_distinct_and_never_reuse_a_seeded_id(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world([fr.run(fr._FAKE.run_id_for(1))]))
    first, second = doc(launch())["run_id"], doc(launch())["run_id"]
    assert len({first, second, fr._FAKE.run_id_for(1)}) == 3


def test_a_url_argument_is_canonicalized(tool: FakeTool) -> None:
    obj = doc(launch(pr="https://github.com/acme/widgets/pull/7"))
    assert obj["pr"] == "github.com/acme/widgets#7"
    gl = doc(launch(pr="https://gitlab.com/grp/sub/proj/-/merge_requests/3"))
    assert gl["pr"] == "gitlab.com/grp/sub/proj#3"
    assert tool.calls[0].extra["pr"] == "github.com/acme/widgets#7"


def test_skill_mode_and_previous_are_stored(fake_tools: Toolbox) -> None:
    done = fr.run("rr-bbbbbbbb", state="done")
    fr.install(fake_tools, fr.world([done]))
    obj = doc(rr("run", PR, "--json", "--no-wait", "--skill", "p:s", "--mode", "interactive",
                 "--previous", "bbbbbbbb", "--actor", "auto:review-watch"))  # fmt: skip
    assert (obj["skill"], obj["mode"], obj["previous_run"]) == ("p:s", "interactive", "rr-bbbbbbbb")


def test_previous_unknown_not_done_and_other_pr(fake_tools: Toolbox) -> None:
    fr.install(
        fake_tools,
        fr.world([fr.run("rr-bbbbbbbb", state="done"), fr.run("rr-cccccccc"),
                  fr.run("rr-dddddddd", state="done", pr="github.com/o/r#9")]),
    )  # fmt: skip
    unknown = rr("run", PR, "--json", "--no-wait", "--previous", "rr-zzzzzzzz")
    assert (unknown.returncode, doc(unknown)["error"]["code"]) == (10, "not_found")
    running = rr("run", PR, "--json", "--no-wait", "--previous", "rr-cccccccc")
    assert (running.returncode, doc(running)["error"]["reason"]) == (2, "previous_not_done")
    assert doc(running)["error"]["details"] == {"state": "running"}
    other = rr("run", PR, "--json", "--no-wait", "--previous", "rr-dddddddd")
    assert (other.returncode, doc(other)["error"]["reason"]) == (2, "previous_mismatch")
    assert len(doc(rr("list", "--json"))["runs"]) == 3  # nothing was created


def test_override_escalation_needs_a_human_actor(tool: FakeTool) -> None:
    ok = rr("run", PR, "--json", "--no-wait", "--override-escalation", "--actor", "human:jake")
    assert ok.returncode == 0


def test_run_without_no_wait_blocks_after_creating_the_run(fake_tools: Toolbox) -> None:
    tool = fr.install(fake_tools, {**fr.world(), "max_hang_seconds": 30})
    started = time.monotonic()
    result = raw("run", PR, "--json", timeout=1)
    assert result.outcome is Outcome.TIMEOUT
    assert time.monotonic() - started < 10
    assert len(doc(rr("list", "--json"))["runs"]) == 1  # the review exists, as in review-run
    assert [c.argv[1] for c in tool.calls] == ["run", "list"]


def test_a_blocked_fake_does_not_hold_the_state_lock(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, {**fr.world(), "max_hang_seconds": 30})
    proc = subprocess.Popen(
        ["review-run", "run", PR, "--json"],
        env=dict(os.environ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        assert rr("list", "--json").returncode == 0  # would hang if the lock were held
    finally:
        os.killpg(proc.pid, signal.SIGKILL)  # the exact group this test started
        proc.wait()


def test_the_launch_environment_is_recorded_and_printed(
    fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tool = fr.install(fake_tools, fr.world(print_env=True))
    monkeypatch.setenv("REVIEW_WATCH_PASSED", "yes")
    monkeypatch.setenv("SECRET_THING", "hunter2")
    monkeypatch.setenv("NOT_PASSED", "no")
    result = gateway.review_run(
        ["review-run"],
        ["run", PR, "--json", "--no-wait"],
        launch=gateway.Launch(cwd=tmp_path, pass_env=["REVIEW_WATCH_PASSED", "SECRET_THING"]),
    )
    assert result.returncode == 0
    env = tool.calls[0].extra["env_all"]
    assert env["REVIEW_WATCH_PASSED"] == "yes"
    assert env["SECRET_THING"] == "<redacted>"  # the secret value is never written down
    assert "NOT_PASSED" not in env
    assert set(env) <= set(gateway.LAUNCH_ENV_NAMES) | {
        "REVIEW_WATCH_PASSED",
        "SECRET_THING",
        "PWD",
    }  # PWD: the sh shim
    assert "hunter2" not in result.stderr
    assert "env" in result.stderr and "REVIEW_WATCH_PASSED" in result.stderr
    assert tool.calls[0].cwd == str(tmp_path)


# --- list and show --------------------------------------------------------------------------


@pytest.fixture
def runs(fake_tools: Toolbox) -> FakeTool:
    seeds = [
        fr.run("rr-aaaaaaab", created_at="2026-01-01T12:00:01.000Z", labels=["rw-item=a", "k=1"]),
        fr.run("rr-aaaaaaac", created_at="2026-01-01T12:00:02.000Z", state="done",
               labels=["rw-item=b"], pr="gitlab.com/g/p#4"),
        fr.run("rr-aaaaaaad", created_at="2026-01-01T12:00:02.000Z", state="failed",
               reason="timeout", labels=["rw-item=a", "rw-round=2"], head_sha="b" * 40),
    ]  # fmt: skip
    return fr.install(fake_tools, fr.world(seeds))


def ids(*args: str) -> list[str]:
    result = rr("list", "--json", *args)
    assert result.returncode == 0, result.stderr
    assert_valid(doc(result), "review-run", "cli/list")
    return [r["run_id"][3:] for r in doc(result)["runs"]]


def test_list_is_newest_first_then_run_id(runs: FakeTool) -> None:
    assert ids() == ["aaaaaaac", "aaaaaaad", "aaaaaaab"]


def test_list_filters(runs: FakeTool) -> None:
    assert ids("--state", "done") == ["aaaaaaac"]
    assert ids("--state", "done", "--state", "failed") == ["aaaaaaac", "aaaaaaad"]
    assert ids("--pr", "gitlab.com/g/p#4") == ["aaaaaaac"]
    assert ids("--repo", "gitlab.com/g/p") == ["aaaaaaac"]
    assert ids("--head", "b" * 40) == ["aaaaaaad"]
    assert ids("--head", fr.SHA) == ["aaaaaaac", "aaaaaaab"]  # the anchor head counts too
    assert ids("--label", "rw-item=a") == ["aaaaaaad", "aaaaaaab"]
    assert ids("--label", "rw-item") == ["aaaaaaac", "aaaaaaad", "aaaaaaab"]
    assert ids("--label", "rw-item=a", "--label", "rw-round=2") == ["aaaaaaad"]
    assert ids("--label", "rw-item=a", "--label", "rw-round") == ["aaaaaaad"]
    assert ids("--label", "rw-item=zzz") == []
    assert ids("--since", "2026-01-01T12:00:02Z") == ["aaaaaaac", "aaaaaaad"]


def test_list_limit_sets_truncated(runs: FakeTool) -> None:
    got = doc(rr("list", "--json", "--limit", "2"))
    assert len(got["runs"]) == 2 and got["truncated"] is True
    assert doc(rr("list", "--json", "--limit", "3"))["truncated"] is False


def test_list_human_output_is_one_line_per_run(runs: FakeTool) -> None:
    lines = rr("list").stdout.splitlines()
    assert len(lines) == 3 and lines[0].startswith("rr-aaaaaaac  done")


def test_list_does_not_change_runs_and_finds_the_run_run_created(tool: FakeTool) -> None:
    created = doc(launch())
    found = doc(rr("list", "--json", "--label", "rw-item=it-1", "--label", "rw-round=1"))
    assert [r["run_id"] for r in found["runs"]] == [created["run_id"]]


def test_show_prefixes(runs: FakeTool) -> None:
    assert doc(rr("show", "aaaaaaac", "--json"))["run_id"] == "rr-aaaaaaac"
    assert doc(rr("show", "rr-aaaaaaac", "--json"))["run_id"] == "rr-aaaaaaac"
    ambiguous = rr("show", "aaaa", "--json")
    assert (ambiguous.returncode, doc(ambiguous)["error"]["code"]) == (21, "ambiguous")
    assert doc(ambiguous)["error"]["details"]["matches"] == [f"rr-aaaaaaa{c}" for c in "bcd"]
    assert rr("show", "zzzzzzzz", "--json").returncode == 10
    assert rr("show", "aaa", "--json").returncode == 2  # too short
    assert rr("show", "AAAAAAAA", "--json").returncode == 2  # not base32 lower case


def test_show_exits_0_whatever_the_runs_outcome(runs: FakeTool) -> None:
    failed = rr("show", "aaaaaaad", "--json")
    assert failed.returncode == 0 and doc(failed)["exit_code"] == 16


def test_show_no_refresh_is_accepted_and_the_overlay_is_a_later_state(runs: FakeTool) -> None:
    assert doc(rr("show", "aaaaaaab", "--json", "--no-refresh"))["state"] == "running"
    current = json.loads((runs.state_dir / "scenario.json").read_text())
    done = fr.run(state="done", run_id="rr-aaaaaaab")
    runs.set_scenario({**current, "overlay": {"rr-aaaaaaab": done}})
    assert doc(rr("show", "aaaaaaab", "--json"))["state"] == "done"


def test_show_draft_prints_the_stored_draft_as_it_is(runs: FakeTool) -> None:
    result = rr("show", "aaaaaaac", "--draft")
    assert result.returncode == 0
    assert json.loads(result.stdout)["meta"]["review_run"]["run_id"] == "rr-aaaaaaac"
    assert "printing the stored draft as stored" in result.stderr
    assert rr("show", "aaaaaaac", "--draft", "--json").stdout == result.stdout  # no envelope


def test_show_draft_of_a_run_without_one_is_not_found(runs: FakeTool) -> None:
    result = rr("show", "aaaaaaab", "--draft", "--json")
    assert (result.returncode, doc(result)["error"]["code"]) == (10, "not_found")
    assert doc(result)["error"]["details"] == {"run_id": "rr-aaaaaaab"}


def test_show_draft_can_be_a_raw_string(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world([fr.run(state="done")], drafts={"rr-aaaaaaaa": "{broken"}))
    assert rr("show", "aaaaaaaa", "--draft").stdout == "{broken"


# --- cancel ----------------------------------------------------------------------------------


def test_cancel_ends_a_live_run_as_canceled_143(tool: FakeTool) -> None:
    created = doc(launch())
    result = rr("cancel", created["run_id"], "--json", "--actor", "auto:review-watch")
    assert result.returncode == 0
    out = doc(result)
    assert_valid(out, "review-run", "cli/cancel")
    assert (out["changed"], out["action"], out["dry_run"]) == (True, "stop", False)
    assert (out["run"]["state"], out["run"]["reason"], out["run"]["exit_code"]) == (
        "failed", "canceled", 143,
    )  # fmt: skip
    assert doc(rr("show", created["run_id"], "--json"))["reason"] == "canceled"


def test_cancel_of_a_terminal_run_changes_nothing(runs: FakeTool) -> None:
    out = doc(rr("cancel", "aaaaaaac", "--json"))
    assert (out["changed"], out["action"], out["run"]["state"]) == (False, "none", "done")


def test_cancel_dry_run_changes_nothing(runs: FakeTool) -> None:
    out = doc(rr("cancel", "aaaaaaab", "--json", "--dry-run"))
    assert (out["changed"], out["dry_run"], out["run"]["state"]) == (False, True, "running")
    assert doc(rr("show", "aaaaaaab", "--json"))["state"] == "running"


def test_cancel_of_an_unknown_run_is_not_found(runs: FakeTool) -> None:
    assert rr("cancel", "zzzzzzzz", "--json").returncode == 10


# --- resume ----------------------------------------------------------------------------------


@pytest.fixture
def escalated(fake_tools: Toolbox) -> FakeTool:
    return fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))


def test_resume_records_the_answer_and_returns_the_run_running(
    escalated: FakeTool, tmp_path: Path
) -> None:
    answer = tmp_path / "answer.txt"
    answer.write_text("use the second option\n", encoding="utf-8")
    result = rr("resume", "aaaaaaae", "--prompt-file", str(answer), "--no-wait", "--json",
                "--actor", "human:jake")  # fmt: skip
    assert result.returncode == 0
    out = doc(result)
    assert_valid(out, "review-run", "cli/resume")
    assert (out["state"], out["phase"]) == ("running", "session")
    call = escalated.calls[0]
    assert call.extra["prompt"] == "use the second option\n"
    assert call.extra["prompt_file"] == str(answer)
    assert doc(rr("show", "aaaaaaae", "--json"))["state"] == "running"


def test_resume_reads_and_records_stdin(escalated: FakeTool) -> None:
    result = rr("resume", "aaaaaaae", "--prompt-file", "-", "--no-wait", "--json",
                stdin="answer on stdin")  # fmt: skip
    assert result.returncode == 0
    assert escalated.calls[0].stdin == "answer on stdin"


@pytest.mark.parametrize("text", ["", "  \n\t"])
def test_a_blank_answer_is_a_usage_error_before_anything_changes(
    escalated: FakeTool, tmp_path: Path, text: str
) -> None:
    f = tmp_path / "a.txt"
    f.write_text(text, encoding="utf-8")
    result = rr("resume", "aaaaaaae", "--prompt-file", str(f), "--no-wait", "--json")
    assert result.returncode == 2
    assert doc(rr("show", "aaaaaaae", "--json"))["state"] == "escalated"


def test_a_missing_or_oversized_answer_is_a_usage_error(
    escalated: FakeTool, tmp_path: Path
) -> None:
    missing = rr("resume", "aaaaaaae", "--prompt-file", str(tmp_path / "no"), "--no-wait", "--json")
    assert missing.returncode == 2
    big = tmp_path / "big.txt"
    big.write_text("x" * (64 * 1024 + 1), encoding="utf-8")
    assert (
        rr("resume", "aaaaaaae", "--prompt-file", str(big), "--no-wait", "--json").returncode == 2
    )


def test_resume_of_a_run_that_is_not_escalated_is_refused(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="done")]))
    f = tmp_path / "a.txt"
    f.write_text("answer", encoding="utf-8")
    result = rr("resume", "aaaaaaae", "--prompt-file", str(f), "--no-wait", "--json")
    assert (result.returncode, doc(result)["error"]["reason"]) == (20, "not_escalated")
    assert doc(result)["error"]["details"] == {"state": "done"}


def test_resume_without_no_wait_would_block(escalated: FakeTool, tmp_path: Path) -> None:
    escalated.set_scenario({**json.loads((escalated.state_dir / "scenario.json").read_text()),
                            "max_hang_seconds": 30})  # fmt: skip
    f = tmp_path / "a.txt"
    f.write_text("answer", encoding="utf-8")
    result = raw("resume", "aaaaaaae", "--prompt-file", str(f), "--json", timeout=1)
    assert result.outcome is Outcome.TIMEOUT


def test_a_resume_fault_can_end_the_run_failed(fake_tools: Toolbox, tmp_path: Path) -> None:
    fr.install(
        fake_tools,
        fr.world(
            [fr.run("rr-aaaaaaae", state="escalated")],
            faults=[
                fr.fault(command="resume", run={"state": "failed", "reason": "agent_gone"})
            ],  # fmt: skip
        ),
    )
    f = tmp_path / "a.txt"
    f.write_text("answer", encoding="utf-8")
    result = rr("resume", "aaaaaaae", "--prompt-file", str(f), "--no-wait", "--json")
    assert (result.returncode, doc(result)["reason"]) == (12, "agent_gone")


# --- faults ----------------------------------------------------------------------------------


def test_an_error_fault_prints_the_envelope_with_its_exit(fake_tools: Toolbox) -> None:
    tool = fr.install(
        fake_tools,
        fr.world(faults=[fr.fault(command="run", error=fr.error("refused", reason="not_open"))]),
    )
    result = launch()
    assert (result.returncode, doc(result)["error"]["reason"]) == (20, "not_open")
    assert "review-run: refused:" in result.stderr
    assert doc(rr("list", "--json"))["runs"] == []  # no run exists after a refusal
    assert tool.calls[0].extra["pr"] == PR  # the call was recorded


def test_a_fault_can_target_a_pr_and_a_call_number(fake_tools: Toolbox) -> None:
    fr.install(
        fake_tools,
        fr.world(
            faults=[
                fr.fault(command="run", pr="github.com/o/r#2", nth=2, error=fr.error("internal"))
            ]
        ),  # fmt: skip
    )
    assert launch(pr="github.com/o/r#2").returncode == 0
    assert launch(pr="github.com/o/r#3").returncode == 0
    assert launch(pr="github.com/o/r#2").returncode == 1  # the second call for that pr
    assert launch(pr="github.com/o/r#2").returncode == 0


def test_a_fault_can_target_one_run(fake_tools: Toolbox) -> None:
    fr.install(
        fake_tools,
        fr.world(
            [fr.run("rr-aaaaaaab"), fr.run("rr-aaaaaaac")],
            faults=[fr.fault(command="show", run_id="rr-aaaaaaac", error=fr.error("internal"))],
        ),  # fmt: skip
    )
    assert rr("show", "aaaaaaab", "--json").returncode == 0
    assert rr("show", "aaaaaaac", "--json").returncode == 1


def test_a_raw_fault_is_delivered_verbatim(fake_tools: Toolbox) -> None:
    raw_answer = {"stdout": "not json", "stderr": "x", "exit": 7}
    fr.install(fake_tools, fr.world([fr.run()],
               faults=[fr.fault(command="show", raw=raw_answer)]))  # fmt: skip
    result = rr("show", "aaaaaaaa", "--json")
    assert (result.returncode, result.stdout, result.stderr) == (7, "not json", "x")


def test_version_honors_faults(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world(faults=[fr.fault(command="--version",
               raw={"stdout": "review-run 0.1.0\n"})]))  # fmt: skip
    assert raw("--version").stdout == "review-run 0.1.0\n"


def test_a_sleep_fault_delays_the_answer(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world(faults=[fr.fault(command="list", sleep=0.3)]))
    started = time.monotonic()
    assert rr("list", "--json").returncode == 0
    assert time.monotonic() - started >= 0.3


def test_a_hang_fault_ends_at_the_call_timeout_and_the_group_dies(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, {**fr.world(faults=[fr.fault(command="list", hang=True)]),
                            "max_hang_seconds": 30})  # fmt: skip
    started = time.monotonic()
    result = raw("list", "--json", timeout=1)
    assert result.outcome is Outcome.TIMEOUT
    assert time.monotonic() - started < 10


def test_a_signal_ends_the_process_as_the_real_tool_does(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, {**fr.world(faults=[fr.fault(command="list", hang=True)]),
                            "max_hang_seconds": 30})  # fmt: skip
    proc = subprocess.Popen(
        ["review-run", "list", "--json"],
        env=dict(os.environ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)  # the exact child this test started
        out, _ = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert (proc.returncode, out) == (143, b"")


def _write_scenario(tool: FakeTool, text: str) -> None:
    (tool.state_dir / "scenario.json").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "scenario",
    [
        '{"faults": [{"when": {"nth": 0.5}}]}',
        '{"faults": [{"when": {"colour": "red"}}]}',
        '{"faults": [{"when": {}, "sleep": "x"}]}',
        '{"faults": [{"when": {}, "error": {"code": "nope"}}]}',
        '{"faults": [{"when": {}, "error": {"code": "usage", "extra": 1}}]}',
        '{"faults": [{"when": {}, "run": 1}]}',
        '{"faults": [{"when": {}, "error": {"code": "refused"}}]}',
        '{"faults": "x"}',
        '{"runs": [{"run_id": "bad"}]}',
        '{"drafts": []}',
        '{"max_hang_seconds": "x"}',
        "[1]",
        "not json",
    ],
)
def test_a_bad_scenario_is_a_harness_error_with_exit_99(tool: FakeTool, scenario: str) -> None:
    _write_scenario(tool, scenario)
    result = raw("list", "--json")
    assert result.returncode == 99
    assert "fake review-run: harness error" in result.stderr


def test_the_fake_cannot_be_installed_under_a_state_changing_name(fake_tools: Toolbox) -> None:
    with pytest.raises(ValueError):
        fake_tools.install("Review-Run", fr.FAKE_SCRIPT, {})
    with pytest.raises(ValueError):
        fake_tools.install("tmux", fr.FAKE_SCRIPT, {})


def test_calls_are_recorded_with_command_and_env(tool: FakeTool) -> None:
    launch()
    rr("list", "--json")
    first, second = tool.calls
    assert first.argv[:3] == ("review-run", "run", PR)
    assert (first.extra["command"], second.extra["command"]) == ("run", "list")
    assert first.extra["labels"] == ["rw-item=it-1", "rw-round=1"]
    assert "HOME" in first.env


def test_the_shim_runs_the_fake_isolated(tool: FakeTool) -> None:
    shim = tool.state_dir.parent.parent / "bin" / "review-run"
    assert " -I " in shim.read_text(encoding="utf-8")


def test_state_is_kept_in_the_state_dir_and_a_failed_call_changes_nothing(tool: FakeTool) -> None:
    scenario_before = (tool.state_dir / "scenario.json").read_text(encoding="utf-8")
    launch()
    saved = json.loads((tool.state_dir / "state.json").read_text(encoding="utf-8"))
    assert len(saved["created"]) == 1
    # a call that fails after allocating an id (the previous run is of another PR) saves nothing
    rr(
        "run",
        "github.com/o/r#9",
        "--json",
        "--no-wait",
        "--previous",
        saved["created"][0]["run_id"],
    )
    assert json.loads((tool.state_dir / "state.json").read_text(encoding="utf-8")) == saved
    assert (tool.state_dir / "scenario.json").read_text(encoding="utf-8") == scenario_before
