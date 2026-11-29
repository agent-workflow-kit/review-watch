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


@pytest.mark.parametrize("name", ["crontab", "tmux", "ssh-add", "launchctl", "/crontab"])
def test_a_fake_cannot_be_installed_under_a_state_changing_name(
    fake_tools: Toolbox, name: str
) -> None:
    with pytest.raises(ValueError):
        fake_tools.install(name, ff.FAKE_SCRIPT, {})


@pytest.mark.parametrize("name", ["", "a/b", "..", ".", "a b", "-x", "a\0b"])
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
