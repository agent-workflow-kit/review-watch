"""The fake-tool convention: private PATH dir, recorded calls, scenarios, guards stay on.

These tests use the fake forgectl as the sample tool; the convention is what later fakes
(review-run, jobsctl, pr-comment, gatectl) reuse.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from review_watch import gateway
from review_watch.gateway import Outcome
from tests import fakes_forgectl as ff
from tests.faketools import FakeTool, Toolbox


@pytest.fixture
def forgectl(fake_tools: Toolbox) -> FakeTool:
    return ff.install(fake_tools, ff.world())


def test_install_makes_the_tool_resolvable_on_a_private_path(
    fake_tools: Toolbox, forgectl: FakeTool, tmp_path: Path
) -> None:
    path_dirs = os.environ["PATH"].split(os.pathsep)
    assert path_dirs == [str(fake_tools.bin_dir)]
    assert (fake_tools.bin_dir / "forgectl").is_file()
    assert os.access(fake_tools.bin_dir / "forgectl", os.X_OK)
    assert fake_tools.bin_dir.is_relative_to(tmp_path.parent)


def test_path_can_keep_the_system_path_behind_the_fakes(
    fake_tools_with_system_path: Toolbox,
) -> None:
    parts = os.environ["PATH"].split(os.pathsep)
    assert parts[0] == str(fake_tools_with_system_path.bin_dir)
    assert len(parts) > 1


def test_the_real_gateway_runs_the_fake_as_a_subprocess(forgectl: FakeTool) -> None:
    result = gateway.forgectl(["forgectl"], ["--version"])
    assert result.outcome is Outcome.EXITED
    assert result.returncode == 0
    assert result.stdout == f"forgectl {ff.VERSION}\n"


def test_every_call_is_recorded_with_argv_env_cwd_and_pid(
    forgectl: FakeTool, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    gateway.forgectl(["forgectl"], ["--version"], cwd=work)
    gateway.forgectl(["forgectl"], ["whoami", "--json"], cwd=work)
    first, second = forgectl.calls
    assert first.argv == ("forgectl", "--version")
    assert second.argv == ("forgectl", "whoami", "--json")
    assert [c.seq for c in forgectl.calls] == [1, 2]
    assert second.cwd == str(work)
    assert second.pid > 0
    assert second.stdin is None
    assert second.env["HOME"] == os.environ["HOME"]
    assert second.env["XDG_CONFIG_HOME"] == os.environ["XDG_CONFIG_HOME"]
    # only a fixed, non-secret subset of the environment is recorded
    assert "SSH_AUTH_SOCK" not in second.env
    assert all(not name.endswith("TOKEN") for name in second.env)


def test_recorded_env_never_holds_a_credential_even_if_set(
    forgectl: FakeTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghp_secret")
    monkeypatch.setenv("FORGECTL_TOKEN", "secret-2")
    gateway.forgectl(["forgectl"], ["--version"])
    (call,) = forgectl.calls
    assert "GH_TOKEN" not in call.env
    assert "secret" not in repr(call.env)


def test_a_non_utf8_argument_round_trips_through_the_record(forgectl: FakeTool) -> None:
    bad = os.fsdecode(b"x\xff#1")
    gateway.forgectl(["forgectl"], ["show", "--json", bad])
    (call,) = forgectl.calls
    assert call.argv[-1] == bad


def test_removing_the_tool_makes_the_gateway_report_not_found(
    fake_tools: Toolbox, forgectl: FakeTool
) -> None:
    fake_tools.remove("forgectl")
    result = gateway.forgectl(["forgectl"], ["--version"])
    assert result.outcome is Outcome.NOT_FOUND


def test_without_an_install_nothing_named_forgectl_is_found(fake_tools: Toolbox) -> None:
    assert gateway.forgectl(["forgectl"], ["--version"]).outcome is Outcome.NOT_FOUND


def test_the_scenario_can_be_replaced_between_calls(forgectl: FakeTool) -> None:
    first = gateway.forgectl(["forgectl"], ["--version"])
    forgectl.set_scenario(ff.world(version="0.57.0"))
    second = gateway.forgectl(["forgectl"], ["--version"])
    assert first.stdout == f"forgectl {ff.VERSION}\n"
    assert second.stdout == "forgectl 0.57.0\n"
    assert len(forgectl.calls) == 2


@pytest.mark.parametrize(
    "name",
    ["crontab", "tmux", "ssh-add", "launchctl", "/crontab", "Tmux", "CRONTAB", "tmux.exe"],
)
def test_a_fake_cannot_be_installed_under_a_state_changing_name(
    fake_tools: Toolbox, name: str
) -> None:
    with pytest.raises(ValueError):
        fake_tools.install(name, ff.FAKE_SCRIPT, {})


@pytest.mark.parametrize("name", ["", "a/b", "..", ".", "a b", "-x", "a\0b", "Forgectl", "a.b"])
def test_install_rejects_bad_names(fake_tools: Toolbox, name: str) -> None:
    with pytest.raises(ValueError):
        fake_tools.install(name, ff.FAKE_SCRIPT, {})


def test_the_exec_guard_still_refuses_state_changing_tools_with_fakes_on_path(
    forgectl: FakeTool,
) -> None:
    with pytest.raises(AssertionError, match="crontab"):
        subprocess.run(["crontab", "-l"], check=False)
    with pytest.raises(AssertionError, match="tmux"):
        subprocess.run(["sh", "-c", "tmux ls"], check=False)


def test_the_gateway_still_refuses_state_changing_tools_with_fakes_on_path(
    forgectl: FakeTool,
) -> None:
    with pytest.raises(gateway.GatewayRefusal):
        gateway.run(["crontab", "-l"], timeout=5)
    with pytest.raises(gateway.GatewayRefusal):
        gateway.run(["tmux", "ls"], timeout=5)
    assert forgectl.calls == []


def test_a_fake_writes_nothing_outside_its_state_dir(forgectl: FakeTool, tmp_path: Path) -> None:
    work = tmp_path / "empty-cwd"
    work.mkdir()
    gateway.forgectl(["forgectl"], ["whoami", "--json"], cwd=work)
    assert list(work.iterdir()) == []
    assert not any(Path(os.environ["HOME"]).rglob("*forgectl*"))


def test_two_toolboxes_in_different_tests_do_not_share_a_directory(
    fake_tools: Toolbox,
) -> None:
    assert fake_tools.bin_dir.exists()
    assert fake_tools.bin_dir.parent.name.startswith("faketools")


def _spawn(forgectl: FakeTool, *args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["forgectl", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )  # fmt: skip


def _wait_for_call(forgectl: FakeTool, count: int = 1) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if len(forgectl.calls) >= count:
            return
        time.sleep(0.02)
    raise AssertionError("the fake never started")


@pytest.mark.parametrize(
    ("sig", "expected"),
    [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)],
)
def test_a_signalled_read_exits_128_plus_n_with_no_output(
    fake_tools: Toolbox, sig: signal.Signals, expected: int
) -> None:
    tool = ff.install(fake_tools, ff.world(faults=[ff.fault(command="whoami", hang=True)]))
    proc = _spawn(tool, "whoami", "--json")
    try:
        _wait_for_call(tool)
        time.sleep(0.2)  # the handlers are installed before the call is recorded
        os.kill(proc.pid, sig)
        out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=15)
    assert proc.returncode == expected
    assert out == b""
    assert err == b""


def test_the_gateway_timeout_kills_a_hung_fake(fake_tools: Toolbox) -> None:
    tool = ff.install(fake_tools, ff.world(faults=[ff.fault(command="whoami", hang=True)]))
    result = gateway.run(["forgectl", "whoami", "--json"], timeout=1)
    assert result.outcome is Outcome.TIMEOUT
    assert len(tool.calls) == 1


@pytest.mark.parametrize(
    "name", ["sh", "bash", "zsh", "dash", "env", "python", "python3", "python-real"]
)
def test_a_fake_cannot_shadow_a_shell_env_or_interpreter(fake_tools: Toolbox, name: str) -> None:
    with pytest.raises(ValueError, match="never use it"):
        fake_tools.install(name, ff.FAKE_SCRIPT, {})
    assert not (fake_tools.bin_dir / name).exists()


@pytest.mark.parametrize("program", ["Tmux", "CRONTAB", "/usr/bin/Ssh-Add"])
def test_the_exec_guard_refuses_case_variants_of_state_changing_tools(
    forgectl: FakeTool, program: str
) -> None:
    with pytest.raises(AssertionError, match=program.rsplit("/", 1)[-1].lower()):
        subprocess.run([program, "ls"], check=False)
    with pytest.raises(AssertionError, match="launchctl"):
        subprocess.run(["sh", "-c", "LaunchCtl list"], check=False)
    assert forgectl.calls == []


# --- concurrency, timing, scenario keys ---------------------------------------------------


def test_concurrent_calls_get_unique_contiguous_numbers_and_one_nth_hit(
    fake_tools: Toolbox,
) -> None:
    fault = ff.fault(command="whoami", nth=1, error=ff.error("upstream_error"))
    tool = ff.install(fake_tools, ff.world(faults=[fault]))
    count = 12
    procs = [
        subprocess.Popen(
            ["forgectl", "--json", "whoami"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )  # fmt: skip
        for _ in range(count)
    ]
    codes = []
    for proc in procs:
        proc.communicate(timeout=60)
        codes.append(proc.returncode)
    assert sorted(c.seq for c in tool.calls) == list(range(1, count + 1))
    assert sorted(codes) == [0] * (count - 1) + [12]  # exactly one call was the first


def test_a_sleep_fault_delays_the_answer_then_answers_normally(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world(faults=[ff.fault(command="whoami", sleep=0.6)]))
    started = time.monotonic()
    result = gateway.forgectl(["forgectl"], ["--json", "whoami"])
    elapsed = time.monotonic() - started
    assert result.returncode == 0
    assert 0.5 <= elapsed < 20


def test_a_hang_ends_by_itself_after_the_scenarios_max_hang_seconds(fake_tools: Toolbox) -> None:
    scenario = ff.world(faults=[ff.fault(command="whoami", hang=True)])
    scenario["max_hang_seconds"] = 0.4
    ff.install(fake_tools, scenario)
    started = time.monotonic()
    result = gateway.forgectl(["forgectl"], ["--json", "whoami"])
    assert result.returncode == 124
    assert result.stdout == "" and result.stderr == ""
    assert 0.3 <= time.monotonic() - started < 20


def test_record_env_adds_named_variables_but_never_secrets(
    fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEW_WATCH_PROBE", "seen")
    monkeypatch.setenv("REVIEW_WATCH_API_TOKEN", "secret")
    monkeypatch.setenv("REVIEW_WATCH_OTHER", "unlisted")
    scenario = ff.world()
    scenario["record_env"] = ["REVIEW_WATCH_PROBE", "REVIEW_WATCH_API_TOKEN"]
    tool = ff.install(fake_tools, scenario)
    gateway.forgectl(["forgectl"], ["--json", "whoami"])
    (call,) = tool.calls
    assert call.env["REVIEW_WATCH_PROBE"] == "seen"
    assert "REVIEW_WATCH_API_TOKEN" not in call.env
    assert "REVIEW_WATCH_OTHER" not in call.env


@pytest.mark.parametrize(
    "kwargs",
    [
        {"nth": 0}, {"nth": -1}, {"nth": []}, {"nth": [1, 0]}, {"nth": True}, {"nth": "1"},
        {"host": ""}, {"pr": ""}, {"command": ""},
    ],
)  # fmt: skip
def test_ff_fault_rejects_selectors_that_would_never_or_always_match(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        ff.fault(error=ff.error("upstream_error"), **kwargs)  # type: ignore[arg-type]


def test_ff_fault_keeps_every_selector_it_is_given() -> None:
    got = ff.fault(command="show", host="github.com", pr="github.com/a/b#1", nth=[1, 3], hang=True)
    assert got == {
        "when": {"command": "show", "host": "github.com", "pr": "github.com/a/b#1", "nth": [1, 3]},
        "hang": True,
    }
    assert ff.fault(hang=True) == {"when": {}, "hang": True}
