"""Harness safety and test strength of the fake review-run and jobsctl (review round 1: H1 to H7,
M1, M2, M4, M5). Every fake runs through the real gateway on a private PATH."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.pinned_schemas import assert_valid, load

SECRETS = {
    name: f"hunter2-{name.lower()}"
    for name in (
        "PASSPHRASE",
        "AUTH_HEADER",
        "SSH_AUTH_SOCK",
        "DATABASE_URL",
        "MY_COOKIE",
        "SESSION_ID",
        "PRIVATE_THING",
        "TLS_CERT",
        "SENTRY_DSN",
        "GH_TOKEN",
        "AWS_SECRET",
        "API_KEY",
        "DB_PASSWORD",
        "MY_CREDENTIAL",
    )
}


# --- H1: one redaction list, shared ---


def test_the_fakes_share_one_mark_tuple_with_fakecommon() -> None:
    common = fr._FAKE.fakecommon
    assert common is fj._FAKE.fakecommon
    assert set(common.SECRET_MARKS) >= {
        "TOKEN", "SECRET", "PASSWORD", "KEY", "CREDENTIAL", "PASS", "AUTH", "COOKIE", "SESSION",
        "PRIVATE", "CERT", "DSN", "URL", "SOCK",
    }  # fmt: skip
    for module in (fr._FAKE, fj._FAKE):
        assert not hasattr(module, "_SECRET_MARKS")  # no copy to drift


def test_a_secret_looking_name_is_redacted_where_the_fake_prints_its_environment(
    fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = fr.install(fake_tools, fr.world(print_env=True))
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    result = gateway.review_run(
        ["review-run"],
        ["run", fr.PR, "--json", "--no-wait"],
        launch=gateway.Launch(cwd=Path.cwd(), pass_env=list(SECRETS)),
    )
    assert result.returncode == 0
    env = tool.calls[0].extra["env_all"]
    for name, value in SECRETS.items():
        assert env[name] == "<redacted>", name
        assert value not in result.stderr
    assert env["HOME"] != "<redacted>"


def test_a_secret_looking_name_is_never_recorded_even_when_asked_for(
    fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    names = [*SECRETS, "REVIEW_WATCH_OK"]
    monkeypatch.setenv("REVIEW_WATCH_OK", "fine")
    for fake, scenario, argv in (
        (fr, fr.world(), ["list", "--json"]),
        (fj, fj.world(), ["capacity", "--json"]),
    ):
        tool = fake.install(fake_tools, {**scenario, "record_env": names})
        env = {**os.environ}
        done = subprocess.run([tool.name, *argv], env=env, capture_output=True, timeout=30)
        assert done.returncode == 0
        recorded = tool.calls[-1].env
        assert recorded.get("REVIEW_WATCH_OK") == "fine"
        assert not set(SECRETS) & set(recorded)


# --- H2: stdin reads end at max_hang_seconds ---


def _open_pipe(argv: list[str]) -> tuple[int, str]:
    proc = subprocess.Popen(
        argv,
        env=dict(os.environ),
        stdin=subprocess.PIPE,  # opened, never written, never closed
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        started = time.monotonic()
        proc.wait(timeout=15)
        assert time.monotonic() - started < 12
        assert proc.stderr is not None
        return proc.returncode, proc.stderr.read().decode()
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)  # the exact group this test started


def test_review_run_reading_an_open_pipe_ends_as_a_harness_error(fake_tools: Toolbox) -> None:
    fr.install(
        fake_tools,
        fr.world([fr.run("rr-aaaaaaae", state="escalated")]) | {"max_hang_seconds": 1},
    )
    code, err = _open_pipe(
        ["review-run", "resume", "aaaaaaae", "--prompt-file", "-", "--no-wait", "--json"]
    )
    assert code == 99
    assert "fake review-run: harness error" in err and "max_hang_seconds" in err


def test_jobsctl_reading_an_open_pipe_ends_as_a_harness_error(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("held_exit_13") | {"max_hang_seconds": 1})
    code, err = _open_pipe(["jobsctl", "resolve", fj.JOB, "--note-file", "-", "--json"])
    assert code == 99
    assert "fake jobsctl: harness error" in err and "max_hang_seconds" in err


# --- H3: unknown scenario and fault keys are refused ---


@pytest.mark.parametrize(
    "scenario",
    [{"colour": 1}, {"faults": [{"when": {}, "explode": True}]}, {"faults": [{"nope": 1}]}],
)
@pytest.mark.parametrize("which", ["review-run", "jobsctl"])
def test_an_unknown_key_is_a_harness_error_in_both_fakes(
    fake_tools: Toolbox, which: str, scenario: dict[str, Any]
) -> None:
    fake = fr if which == "review-run" else fj
    fake.install(fake_tools, scenario)
    result = gateway.run([which, "--version"], timeout=30)
    assert result.returncode == 99
    assert f"fake {which}: harness error" in result.stderr and "unknown" in result.stderr


def test_world_refuses_an_unknown_key_too() -> None:
    with pytest.raises(ValueError, match="unknown keys"):
        fr.world(faults=[{"when": {}, "explode": True}])
    with pytest.raises(ValueError, match="unknown keys"):
        fj.world(faults=[{"when": {}, "explode": True}])
    with pytest.raises(ValueError, match="unknown"):
        fr.world(faults=[{"when": {"colour": "red"}}])


# --- H4: stdin is recorded when the answer is refused ---


@pytest.mark.parametrize("text", ["  \n", "x" * (64 * 1024 + 1)])
def test_review_run_records_the_stdin_of_a_refused_answer(fake_tools: Toolbox, text: str) -> None:
    tool = fr.install(fake_tools, fr.world([fr.run("rr-aaaaaaae", state="escalated")]))
    result = gateway.review_run(
        ["review-run"],
        ["resume", "aaaaaaae", "--prompt-file", "-", "--no-wait", "--json"],
        stdin=text,
    )
    assert result.returncode == 2
    assert [c.stdin for c in tool.calls] == [text]


@pytest.mark.parametrize("text", ["x" * 4097])
def test_jobsctl_records_the_stdin_of_a_refused_note(fake_tools: Toolbox, text: str) -> None:
    tool = fj.install(fake_tools, fj.scenario("held_exit_13"))
    result = gateway.jobsctl(
        ["jobsctl"], ["resolve", fj.JOB, "--note-file", "-", "--json"], stdin=text
    )
    assert result.returncode == 2
    assert [c.stdin for c in tool.calls] == [text]


# --- H5, H6: the state file ---


def test_the_state_file_is_private_and_a_read_leaves_it_alone(fake_tools: Toolbox) -> None:
    tool = fr.install(fake_tools, fr.world())
    gateway.review_run(["review-run"], ["run", fr.PR, "--json", "--no-wait"])
    path = tool.state_dir / "state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (tool.state_dir / "state.json.tmp").exists()
    before = path.stat()
    for _ in range(3):
        assert gateway.review_run(["review-run"], ["list", "--json"]).returncode == 0
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_jobsctl_read_leaves_the_state_alone_and_a_write_is_private(
    fake_tools: Toolbox,
) -> None:
    tool = fj.install(fake_tools, fj.world())
    gateway.jobsctl(["jobsctl"], ["add", "--json", "--", "x"])
    path = tool.state_dir / "state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.stat()
    assert gateway.jobsctl(["jobsctl"], ["capacity", "--json"]).returncode == 0
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    for name in ("calls.jsonl", "calls.lock", "state.lock"):
        assert stat.S_IMODE((tool.state_dir / name).stat().st_mode) == 0o600


# --- H7: names a fake may not take ---


@pytest.mark.parametrize(
    "name", ["sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "busybox", "env", "python3"]
)
def test_a_fake_cannot_take_the_name_of_a_shell_env_or_interpreter(
    fake_tools: Toolbox, name: str
) -> None:
    with pytest.raises(ValueError):
        fake_tools.install(name, fr.FAKE_SCRIPT, {})


# --- M1: every error code maps to the pinned exit code ---

REVIEW_RUN_EXIT = {
    "usage": 2, "config_invalid": 2, "not_found": 10, "ambiguous": 21, "vetoed": 11,
    "escalated": 13, "refused": 20, "failed": 12, "unavailable": 23, "internal": 1,
}  # fmt: skip
JOBSCTL_EXIT = {
    "usage": 2, "config_invalid": 2, "tui_missing": 2, "not_found": 10, "unknown_queue": 10,
    "cancel_pending": 12, "version_skew": 12, "interrupted": 130, "vetoed": 11,
    "needs_human": 13, "refused": 20, "ambiguous": 21, "busy": 1, "internal": 1,
}  # fmt: skip


def test_the_fakes_error_exit_tables_are_the_pinned_ones() -> None:
    assert fr._FAKE.ERROR_EXIT == REVIEW_RUN_EXIT
    assert fj.ERROR_EXIT == JOBSCTL_EXIT
    for tool, table in (("review-run", REVIEW_RUN_EXIT), ("jobsctl", JOBSCTL_EXIT)):
        assert set(table) == set(load(tool, "defs")["$defs"]["error_code"]["enum"])


def _error_fault(code: str, tool: str) -> dict[str, Any]:
    if tool == "jobsctl":
        extra: dict[str, Any] = {}
        if code == "refused":
            extra["reason"] = "live"
        if code == "ambiguous":
            extra["candidates"] = ["jb-aaaaaa22", "jb-aaaaaa23"]
        if code == "vetoed":
            extra["details"] = {"hook_id": "pre-add:0"}
        if code == "cancel_pending":
            extra["details"] = {"job_id": "jb-aaaaaa22"}
        return fj.error(code, **extra)
    extra = {}
    if code == "refused":
        extra["reason"] = "not_open"
    if code == "unavailable":
        extra["reason"] = "store_absent"
    if code in ("vetoed", "escalated"):
        extra["hook"] = "pre-run"
    return fr.error(code, **extra)


@pytest.mark.parametrize("code,exit_code", sorted(REVIEW_RUN_EXIT.items()))
def test_a_review_run_error_exits_with_its_codes_exit(
    fake_tools: Toolbox, code: str, exit_code: int
) -> None:
    fr.install(
        fake_tools, fr.world(faults=[fr.fault(command="list", error=_error_fault(code, "rr"))])
    )
    result = gateway.review_run(["review-run"], ["list", "--json"])
    assert result.returncode == exit_code
    assert json.loads(result.stdout)["error"]["code"] == code
    assert_valid(json.loads(result.stdout), "review-run", "cli/error")


@pytest.mark.parametrize("code,exit_code", sorted(JOBSCTL_EXIT.items()))
def test_a_jobsctl_error_exits_with_its_codes_exit(
    fake_tools: Toolbox, code: str, exit_code: int
) -> None:
    spec = _error_fault(code, "jobsctl")
    fj.install(fake_tools, fj.world(faults=[fj.fault(command="capacity", error=spec)]))
    result = gateway.jobsctl(["jobsctl"], ["capacity", "--json"])
    assert result.returncode == exit_code
    assert json.loads(result.stdout)["error"]["code"] == code
    assert_valid(json.loads(result.stdout), "jobsctl", "cli/error")


# --- M2: the global cap counts queued jobs ---


def test_the_global_cap_counts_the_queued_jobs_it_will_start(fake_tools: Toolbox) -> None:
    fj.install(
        fake_tools,
        fj.world(
            [fj.job("jb-aaaaaa23", status="running"), fj.job("jb-aaaaaa24", status="queued")],
            queues={"reviews": {"cap": 5}},
            global_cap=2,
        ),
    )
    out = json.loads(gateway.jobsctl(["jobsctl"], ["capacity", "--json"]).stdout)
    assert out["global"] == {"cap": 2, "running": 1, "queued": 1, "free": 0}
    (row,) = out["queues"]
    assert (row["running"], row["queued"], row["free"], row["effective_free"]) == (1, 1, 3, 0)
    assert_valid(out, "jobsctl", "cli/capacity")


def test_a_queued_job_that_is_not_ready_does_not_count_against_the_global_cap(
    fake_tools: Toolbox,
) -> None:
    waiting = fj.job("jb-aaaaaa24", status="queued", not_before="2026-10-02T13:00:00.000Z")
    fj.install(
        fake_tools,
        fj.world([fj.job("jb-aaaaaa23", status="running"), waiting], global_cap=2),
    )
    out = json.loads(gateway.jobsctl(["jobsctl"], ["capacity", "--json"]).stdout)
    assert out["global"]["queued"] == 0 and out["global"]["free"] == 1


# --- M4: an escalation or veto by a lower tool has hook null ---


@pytest.mark.parametrize("code,exit_code", [("vetoed", 11), ("escalated", 13)])
def test_a_veto_or_escalation_without_a_hook_has_hook_null_and_validates(
    fake_tools: Toolbox, code: str, exit_code: int
) -> None:
    fr.install(
        fake_tools,
        fr.world(faults=[fr.fault(command="list", error=fr.error(code, tool="agent-spawn"))]),
    )
    result = gateway.review_run(["review-run"], ["list", "--json"])
    assert result.returncode == exit_code
    error = json.loads(result.stdout)["error"]
    assert error["hook"] is None and error["tool"] == "agent-spawn"
    assert_valid(json.loads(result.stdout), "review-run", "cli/error")


# --- M5: world(version=) ---


@pytest.mark.parametrize("which", ["review-run", "jobsctl"])
def test_world_version_is_what_version_prints(fake_tools: Toolbox, which: str) -> None:
    fake = fr if which == "review-run" else fj
    fake.install(fake_tools, fake.world(version="9.8.7"))
    assert gateway.run([which, "--version"], timeout=30).stdout == f"{which} 9.8.7\n"
    fake.install(fake_tools, fake.world())
    assert gateway.run([which, "--version"], timeout=30).stdout == f"{which} {fake.VERSION}\n"
