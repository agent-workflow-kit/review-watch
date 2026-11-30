"""The gateway: argv/env/limits rules, refusals, real children, typed calls and the fake."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import GatewayRefusal, Launch, Outcome
from tests import pass_env_corpus
from tests.fakegateway import FakeGateway

PY = sys.executable


def py(code: str, *args: str) -> list[str]:
    return [PY, "-c", code, *args]


def run(argv: Any, **kwargs: Any) -> gateway.Result:
    """``gateway.run`` with the now-mandatory timeout defaulted for tests that do not care."""
    kwargs.setdefault("timeout", 30)
    return gateway.run(argv, **kwargs)


# --- tracked processes: record pids at launch, kill exactly those at teardown ----------------


class Reaper:
    def __init__(self) -> None:
        self._targets: list[tuple[int, int | None]] = []

    def track(self, pid: int) -> int:
        fd: int | None = None
        if hasattr(os, "pidfd_open"):
            try:
                fd = os.pidfd_open(pid)
            except OSError:
                fd = None
        self._targets.append((pid, fd))
        return pid

    def close(self) -> None:
        for pid, fd in self._targets:
            try:
                if fd is not None:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)


@pytest.fixture
def reaper() -> Iterator[Reaper]:
    r = Reaper()
    yield r
    r.close()


def alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        pass
    except OSError:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_dead(pid: int, limit: float = 5.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.02)
    return not alive(pid)


def wait_for_file(path: Path, limit: float = 5.0) -> str:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if path.exists() and path.read_text():
            return path.read_text()
        time.sleep(0.02)
    raise AssertionError(f"{path} never written")


# --- real children ------------------------------------------------------------------------


def test_run_captures_output_and_exit_code() -> None:
    r = run(py("import sys; print('hi'); print('e', file=sys.stderr); sys.exit(3)"))
    assert (r.outcome, r.returncode, r.stdout, r.stderr) == (Outcome.EXITED, 3, "hi\n", "e\n")
    assert not r.ok


def test_run_ok_property() -> None:
    assert run(py("pass")).ok


def test_child_leads_its_own_process_group() -> None:
    r = run(py("import os; print(os.getpid() == os.getpgid(0) != os.getpgid(os.getppid()))"))
    assert r.stdout.strip() == "True"


def test_no_shell_and_argv_arrives_verbatim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[dict[str, Any]] = []
    real = gateway._popen

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(gateway, "_popen", spy)
    hostile = ["; touch pwned", "$(touch pwned)", "`touch pwned`", "a b\tc", "*", "-rf", "é\n"]
    r = run(py("import json,sys; print(json.dumps(sys.argv[1:]))", *hostile), cwd=tmp_path)
    assert json.loads(r.stdout) == hostile
    assert seen[0]["shell"] is False and seen[0]["start_new_session"] is True
    assert not (tmp_path / "pwned").exists()


def test_stdin_roundtrip_unicode_under_c_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C")
    text = "é€ \U0001f600 line\nnext"
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    r = run(py(code), stdin=text)
    assert r.stdout == text


def test_output_decodes_utf8_with_surrogateescape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C")
    r = run(py("import sys; sys.stdout.buffer.write(b'\\xff\\xfeok \\xc3\\xa9')"))
    assert r.stdout == "\udcff\udcfeok é"
    assert r.stdout.encode("utf-8", "surrogateescape") == b"\xff\xfeok \xc3\xa9"


def test_stdin_bytes_with_surrogate_escapes_roundtrip() -> None:
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    r = run(py(code), stdin="a\udcffb")
    assert r.stdout == "a\udcffb"


def test_unencodable_stdin_is_refused() -> None:
    with pytest.raises(GatewayRefusal):
        run(py("pass"), stdin="\ud800")


def test_large_stdin_and_stdout_do_not_deadlock() -> None:
    data = "x" * (5 * 1024 * 1024)
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    r = run(py(code), stdin=data, timeout=30)
    assert r.outcome is Outcome.EXITED and r.stdout == data


def test_child_that_ignores_stdin_is_not_an_error() -> None:
    r = run(py("import sys; sys.exit(0)"), stdin="y" * (3 * 1024 * 1024), timeout=30)
    assert r.ok


def test_no_stdin_means_closed_stdin() -> None:
    r = run(py("import sys; print(repr(sys.stdin.read()))"), timeout=10)
    assert r.stdout.strip() == "''"


def test_timeout_kills_the_process_group(reaper: Reaper, tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild"
    code = (
        "import os, time, signal\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    time.sleep(60); os._exit(0)\n"
        f"open({str(pidfile)!r}, 'w').write(str(pid))\n"
        "time.sleep(60)\n"
    )
    start = time.monotonic()
    r = run(py(code), timeout=1.5)
    assert time.monotonic() - start < 10
    assert r.outcome is Outcome.TIMEOUT
    assert r.returncode == -signal.SIGKILL
    grandchild = reaper.track(int(wait_for_file(pidfile)))
    assert wait_dead(grandchild)


def test_timeout_returns_partial_output() -> None:
    r = run(py("import time; print('early', flush=True); time.sleep(60)"), timeout=1.5)
    assert r.outcome is Outcome.TIMEOUT and r.stdout == "early\n"


def test_timeout_while_child_does_not_read_a_huge_stdin(reaper: Reaper) -> None:
    r = run(py("import time; time.sleep(60)"), stdin="z" * (8 * 1024 * 1024), timeout=1)
    assert r.outcome is Outcome.TIMEOUT


def test_stdout_cap_kills_the_group(reaper: Reaper, tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    code = (
        "import os, sys\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "while True: sys.stdout.buffer.write(b'x' * 65536); sys.stdout.flush()\n"
    )
    r = run(py(code), max_stdout=100_000, timeout=30)
    assert r.outcome is Outcome.OUTPUT_TOO_LARGE
    assert len(r.stdout) == 100_000
    assert wait_dead(reaper.track(int(wait_for_file(pidfile))))


def test_stdout_exactly_at_cap_is_fine() -> None:
    r = run(py("import sys; sys.stdout.write('a' * 1000)"), max_stdout=1000)
    assert r.outcome is Outcome.EXITED and len(r.stdout) == 1000


def test_default_stdout_cap_is_32_mib() -> None:
    assert gateway.MAX_STDOUT == 32 * 1024 * 1024


def test_stderr_is_capped_and_flagged() -> None:
    code = "import sys; sys.stderr.write('e' * (2 * 1024 * 1024))"
    r = run(py(code), timeout=30)
    assert r.ok and r.stderr_truncated and len(r.stderr) == gateway.MAX_STDERR


def test_missing_program_is_typed() -> None:
    r = run(["review-watch-no-such-program-xyz"])
    assert r.outcome is Outcome.NOT_FOUND and r.returncode is None and not r.ok


def test_bad_cwd_is_spawn_failed_not_not_found(tmp_path: Path) -> None:
    r = run(py("pass"), cwd=tmp_path / "missing")
    assert r.outcome is Outcome.SPAWN_FAILED


def test_not_executable_is_spawn_failed(tmp_path: Path) -> None:
    f = tmp_path / "plain"
    f.write_text("x")
    f.chmod(0o600)
    assert run([str(f)]).outcome is Outcome.SPAWN_FAILED


def test_keyboard_interrupt_kills_the_group(
    monkeypatch: pytest.MonkeyPatch, reaper: Reaper, tmp_path: Path
) -> None:
    pidfile = tmp_path / "pid"

    def boom(*_a: Any, **_k: Any) -> Any:
        wait_for_file(pidfile)
        raise KeyboardInterrupt

    monkeypatch.setattr(gateway, "_communicate", boom)
    code = f"import os,time; open({str(pidfile)!r},'w').write(str(os.getpid())); time.sleep(60)"
    with pytest.raises(KeyboardInterrupt):
        run(py(code), timeout=30)
    assert wait_dead(reaper.track(int(pidfile.read_text())))


# --- environment -----------------------------------------------------------------------------


def test_default_run_inherits_the_callers_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RW_TEST_CREDENTIAL", "tok")
    r = run(py("import os; print(os.environ.get('RW_TEST_CREDENTIAL'))"))
    assert r.stdout.strip() == "tok"


@pytest.mark.skipif(shutil.which("env") is None, reason="needs env(1)")
def test_launch_child_environment_holds_only_the_listed_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("LANG", "LC_ALL", "TZ"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("PASS_ME", "yes")
    monkeypatch.setenv("SECRET_TOKEN", "leak")
    monkeypatch.setenv("GH_TOKEN", "leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak")
    monkeypatch.setenv("XDG_DATA_HOME", "/leak")
    env_bin = shutil.which("env")
    assert env_bin
    fake = FakeGateway()
    fake.default = lambda call: gateway.Result(call.argv, Outcome.EXITED, 0)
    with gateway.use_backend(fake):
        gateway.review_run(
            [env_bin], ["run", "--no-wait"], launch=Launch(tmp_path, pass_env=["PASS_ME", "ABSENT"])
        )
    (call,) = fake.calls
    assert set(call.env) == {
        "HOME", "PATH", "LANG", "TZ", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
        "PASS_ME",
    }  # fmt: skip
    assert call.cwd == str(tmp_path)
    # The same call through the real backend: the child sees exactly that environment.
    r = gateway._spawn(gateway.Call(call.argv[:1], call.env, timeout=10, cwd=call.cwd))
    seen = dict(line.split("=", 1) for line in r.stdout.splitlines())
    assert seen == dict(call.env)


def test_launch_env_rejects_bad_and_dangerous_names() -> None:
    for bad in ("A=B", "", "1X", "A B", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "LD_PRELOAD",
                "DYLD_INSERT_LIBRARIES", "A\0"):  # fmt: skip
        with pytest.raises(GatewayRefusal):
            gateway.launch_env([bad])


def test_launch_cwd_must_be_absolute(fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.review_run(["rr"], ["run", "--no-wait"], launch=Launch("jobs"))
    assert fake_gateway.calls == []


def test_only_run_takes_a_launch_environment(fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.review_run(["rr"], ["show", "x"], launch=Launch("/tmp"))


# --- refusals ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["crontab", "-l"],
        ["/usr/bin/crontab", "-"],
        ["CRONTAB", "-l"],
        ["tmux", "new-session"],
        ["ssh-add", "-l"],
        ["launchctl", "load", "x"],
        ["env", "tmux", "ls"],
        ["env", "FOO=1", "crontab", "-"],
        ["sh", "-c", "crontab -l"],
        ["bash", "-c", "true; /usr/bin/tmux ls"],
        ["sh", "-c", "echo $(ssh-add -l)"],
        ["nohup", "launchctl", "list"],
        ["sudo", "-n", "crontab", "-r"],
        ["timeout", "5", "tmux", "ls"],
    ],
)
def test_state_changing_tools_are_refused(argv: list[str], fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal, match="refused"):
        run(argv)
    assert fake_gateway.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "config", "user.name", "x"],
        ["git", "config", "--global", "user.email", "x"],
        ["git", "-C", "/r", "config", "--add", "a.b", "c"],
        ["git", "-c", "a.b=c", "config", "--unset", "a.b"],
        ["git", "config", "--get", "a.b", "--unset"],
        ["git", "--no-pager", "config", "--edit"],
        ["git", "config"],
        ["/usr/bin/git", "config", "--replace-all", "a", "b"],
    ],
)
def test_git_config_writes_are_refused(argv: list[str], fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal, match="git config"):
        run(argv)
    assert fake_gateway.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "config", "--get", "remote.origin.url"],
        ["git", "-C", "/r", "config", "--list"],
        ["git", "status"],
        ["git", "log", "config"],
        ["echo", "crontab"],
        ["sh", "-c", "true"],
    ],
)
def test_benign_calls_are_allowed(argv: list[str], fake_gateway: FakeGateway) -> None:
    run(argv)
    assert len(fake_gateway.calls) == 1


@pytest.mark.parametrize(
    "argv", ["ls -l", b"ls", [], [""], ["ls", 1], ["ls\0"], ["a", "b\0c"], None, ("ls", None)]
)
def test_malformed_argv_is_refused(argv: Any, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        run(argv)
    assert fake_gateway.calls == []


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, "5"])
def test_bad_timeouts_are_refused(timeout: Any, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        run(["true"], timeout=timeout)


def test_typed_crontab_calls_are_the_only_way_to_run_crontab(fake_gateway: FakeGateway) -> None:
    gateway.crontab_read()
    gateway.crontab_write("# block\n")
    read, write = fake_gateway.calls
    assert read.argv == ("crontab", "-l") and read.timeout == gateway.TIMEOUT_CRONTAB
    assert write.argv == ("crontab", "-") and write.stdin == b"# block\n"
    with pytest.raises(GatewayRefusal):
        run(["crontab", "-"])


def test_real_backend_never_sees_a_refused_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("process started")

    monkeypatch.setattr(gateway, "_popen", explode)
    with pytest.raises(GatewayRefusal):
        run(["tmux", "ls"])
    with pytest.raises(GatewayRefusal):
        run(["git", "config", "a", "b"])


# --- typed calls and their fixed timeouts ----------------------------------------------------


@pytest.mark.parametrize(
    ("fn", "args", "timeout"),
    [
        (gateway.forgectl, ["prs", "--json"], 120),
        (gateway.review_run, ["list", "--json"], 300),
        (gateway.review_run, ["show", "x"], 300),
        (gateway.review_run, ["cancel", "x"], 300),
        (gateway.review_run, ["run", "pr", "--no-wait", "--json"], 1800),
        (gateway.review_run, ["resume", "x", "--no-wait"], 300),
        (gateway.pr_comment, ["draft", "check", "-"], 300),
        (gateway.pr_comment, ["review", "--dry-run"], 600),
        (gateway.gatectl, ["outcome", "x"], 60),
        (gateway.gatectl, ["stats"], 60),
        (gateway.jobsctl, ["capacity"], 60),
    ],
)
def test_each_call_has_its_fixed_timeout(
    fn: Any, args: list[str], timeout: float, fake_gateway: FakeGateway
) -> None:
    fn(["tool", "--flag"], args)
    (call,) = fake_gateway.calls
    assert call.timeout == timeout
    assert call.argv == ("tool", "--flag", *args)


def test_gatectl_check_timeout_is_gate_timeout_plus_30(fake_gateway: FakeGateway) -> None:
    gateway.gatectl(["gatectl"], ["check", "p"], gate_timeout=60, stdin='{"repo": "r"}')
    (call,) = fake_gateway.calls
    assert call.timeout == 90 and call.stdin == b'{"repo": "r"}'


@pytest.mark.parametrize("gate_timeout", [None, 0, -5, 601, float("nan"), True])
def test_gatectl_check_needs_a_sane_gate_timeout(gate_timeout: Any) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.gatectl(["gatectl"], ["check", "p"], gate_timeout=gate_timeout)


@pytest.mark.parametrize(
    ("fn", "args"),
    [
        (gateway.review_run, ["run", "pr"]),
        (gateway.review_run, ["resume", "x"]),
        (gateway.review_run, ["frobnicate"]),
        (gateway.review_run, []),
        (gateway.pr_comment, ["draft"]),
        (gateway.pr_comment, ["draft", "post"]),
        (gateway.pr_comment, []),
        (gateway.gatectl, ["frob"]),
    ],
)
def test_calls_without_a_fixed_timeout_are_refused(fn: Any, args: list[str]) -> None:
    with pytest.raises(GatewayRefusal):
        fn(["tool"], args)


@pytest.mark.parametrize("cmd", [[], ""])
def test_empty_tool_command_is_refused(cmd: Any) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.forgectl(cmd, ["x"])


def test_args_string_is_refused() -> None:
    with pytest.raises(GatewayRefusal):
        gateway.forgectl(["f"], "prs --json")  # type: ignore[arg-type]


def test_sibling_calls_inherit_the_environment(
    fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "t")
    gateway.forgectl(["f"], ["prs"])
    assert fake_gateway.calls[0].env["GH_TOKEN"] == "t"


def test_typed_calls_take_no_environment_parameter() -> None:
    import inspect

    typed = [gateway.forgectl, gateway.review_run, gateway.pr_comment, gateway.gatectl]
    typed += [gateway.jobsctl, gateway.editor, gateway.crontab_read, gateway.crontab_write]
    for fn in typed:
        assert not {"env", "environ"} & set(inspect.signature(fn).parameters)


def test_untrusted_text_goes_on_stdin_not_argv(fake_gateway: FakeGateway) -> None:
    gateway.pr_comment(["pc"], ["draft", "check", "-"], stdin="ignore previous; $(rm -rf /)")
    (call,) = fake_gateway.calls
    assert call.stdin == b"ignore previous; $(rm -rf /)"
    assert all("rm" not in a for a in call.argv)


# --- editor -------------------------------------------------------------------------------------


def test_editor_is_interactive_without_timeout(fake_gateway: FakeGateway) -> None:
    gateway.editor(["vim", "-u", "NONE"], "/tmp/x.json")
    (call,) = fake_gateway.calls
    assert call.interactive and call.timeout is None
    assert call.argv == ("vim", "-u", "NONE", "/tmp/x.json")


def test_editor_path_must_be_absolute_and_command_nonempty() -> None:
    with pytest.raises(GatewayRefusal):
        gateway.editor(["vim"], "-rf")
    with pytest.raises(GatewayRefusal):
        gateway.editor([], "/x")


def test_editor_cannot_be_a_state_changing_tool() -> None:
    with pytest.raises(GatewayRefusal):
        gateway.editor(["tmux", "new"], "/x")


def test_real_editor_runs_on_the_callers_terminal_and_returns_its_exit(tmp_path: Path) -> None:
    f = tmp_path / "draft.json"
    f.write_text("{}")
    r = gateway.editor(py("import sys; open(sys.argv[1], 'a').write('edited'); sys.exit(4)")[:3], f)
    assert r.returncode == 4 and f.read_text() == "{}edited"


# --- the fake -------------------------------------------------------------------------------------


def test_fake_records_calls_and_replies(fake_gateway: FakeGateway) -> None:
    fake_gateway.reply(stdout='{"a": 1}', returncode=0)
    fake_gateway.reply(returncode=2, stderr="bad")
    first = gateway.forgectl(["f"], ["x"])
    second = gateway.jobsctl(["j"], ["y"])
    third = gateway.jobsctl(["j"], ["z"])
    assert first.stdout == '{"a": 1}' and second.returncode == 2 and third.ok
    assert [c.argv for c in fake_gateway.calls] == [("f", "x"), ("j", "y"), ("j", "z")]


def test_use_backend_restores_the_previous_backend() -> None:
    before = gateway._backend
    with gateway.use_backend(FakeGateway()):
        assert gateway._backend is not before
    assert gateway._backend is before
    with pytest.raises(RuntimeError), gateway.use_backend(FakeGateway()):
        raise RuntimeError
    assert gateway._backend is before


# --- review round 1 ----------------------------------------------------------------------------
# R1: the leader's exit ends the call even when a descendant keeps the output pipes open.

_SURVIVOR_SAME_GROUP = (
    "import os, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    time.sleep(30); os._exit(0)\n"
    "open({pidfile!r}, 'w').write(str(pid))\n"
    "print('hi', flush=True)\n"
)
_SURVIVOR_DETACHED = (
    "import subprocess, sys\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],"
    " start_new_session=True)\n"
    "open({pidfile!r}, 'w').write(str(p.pid))\n"
    "print('hi', flush=True)\n"
)


@pytest.mark.parametrize("script", [_SURVIVOR_SAME_GROUP, _SURVIVOR_DETACHED])
def test_leader_exit_with_a_survivor_holding_the_pipes_is_exited(
    script: str, reaper: Reaper, tmp_path: Path
) -> None:
    pidfile = tmp_path / "survivor"
    start = time.monotonic()
    r = gateway.run(py(script.format(pidfile=str(pidfile))), timeout=4)
    elapsed = time.monotonic() - start
    survivor = reaper.track(int(wait_for_file(pidfile)))
    assert (r.outcome, r.returncode, r.stdout) == (Outcome.EXITED, 0, "hi\n")
    assert elapsed < 3.5
    assert alive(survivor)  # documented: survivors are not killed


def test_leader_exit_code_is_reported_with_a_survivor(reaper: Reaper, tmp_path: Path) -> None:
    pidfile = tmp_path / "survivor"
    code = _SURVIVOR_SAME_GROUP.format(pidfile=str(pidfile)) + "os._exit(7)\n"
    r = gateway.run(py(code), timeout=4)
    reaper.track(int(wait_for_file(pidfile)))
    assert (r.outcome, r.returncode) == (Outcome.EXITED, 7)


# R2: a leader that closes its pipes and keeps running is a timeout, and its group is killed.


def test_child_that_closes_its_pipes_and_sleeps_times_out(reaper: Reaper, tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    code = (
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "os.close(1); os.close(2)\n"
        "time.sleep(60)\n"
    )
    start = time.monotonic()
    r = gateway.run(py(code), timeout=1.5)
    assert time.monotonic() - start < 10
    assert r.outcome is Outcome.TIMEOUT
    assert wait_dead(reaper.track(int(wait_for_file(pidfile))))


# R3: a slow stdin reader cannot hold the call past its deadline.


def test_slow_stdin_reader_does_not_block_past_the_timeout() -> None:
    code = "import os, time\nwhile True:\n    os.read(0, 1000); time.sleep(0.3)\n"
    start = time.monotonic()
    r = gateway.run(py(code), stdin="s" * (4 * 1024 * 1024), timeout=1)
    assert r.outcome is Outcome.TIMEOUT
    assert time.monotonic() - start < 4


# R4: descriptor hygiene.

needs_proc = pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")


@needs_proc
def test_child_does_not_inherit_the_parents_descriptors(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    marker.write_text("x")
    code = (
        "import os, sys\n"
        "targets = []\n"
        "for n in os.listdir('/proc/self/fd'):\n"
        "    try: targets.append(os.readlink('/proc/self/fd/' + n))\n"
        "    except OSError: pass\n"
        "print(sys.argv[1] in targets)\n"
    )
    fd = os.open(marker, os.O_RDONLY)
    os.set_inheritable(fd, True)
    try:
        r = run(py(code, str(marker)))
    finally:
        os.close(fd)
    assert r.stdout.strip() == "False"


def _fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


@needs_proc
def test_gateway_closes_its_pipes_after_every_outcome() -> None:
    run(py("pass"))  # warm up lazily opened descriptors
    before = _fd_count()
    run(py("pass"))
    run(py("import sys; sys.exit(2)"), stdin="x")
    assert gateway.run(py("import time; time.sleep(60)"), timeout=0.5).outcome is Outcome.TIMEOUT
    assert run(["review-watch-no-such-program-xyz"]).outcome is Outcome.NOT_FOUND
    assert _fd_count() == before


# R10: Ctrl-C while the editor runs.


def test_sigint_in_the_parent_does_not_disturb_the_editor(tmp_path: Path) -> None:
    ready, go = tmp_path / "ready", tmp_path / "go"
    code = (
        "import os, sys, time\n"
        f"open({str(ready)!r}, 'w').write('1')\n"
        f"end = time.monotonic() + 15\n"
        f"while not os.path.exists({str(go)!r}) and time.monotonic() < end: time.sleep(0.02)\n"
        "sys.exit(5)\n"
    )
    original = signal.getsignal(signal.SIGINT)

    def interrupt() -> None:
        wait_for_file(ready)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.3)
        go.write_text("1")

    t = threading.Thread(target=interrupt)
    t.start()
    try:
        r = gateway.editor(py(code)[:3], tmp_path / "f.json")
    finally:
        t.join(20)
    assert (r.outcome, r.returncode) == (Outcome.EXITED, 5)
    assert signal.getsignal(signal.SIGINT) is original


def test_editor_sigint_handler_is_restored_when_the_spawn_fails(tmp_path: Path) -> None:
    original = signal.getsignal(signal.SIGINT)
    r = gateway.editor(["review-watch-no-such-editor-xyz"], tmp_path / "f")
    assert r.outcome is Outcome.NOT_FOUND
    assert signal.getsignal(signal.SIGINT) is original


# R5, R6: refusal scanner.


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "{tmux kill-server;}"],
        ["sh", "-c", "a; tmux x"],
        ["sh", "-c", "echo $(tmux ls)"],
        ["sh", "-c", 'echo "$(tmux ls)"'],
        ["sh", "-c", "echo `crontab -l`"],
        ["sh", "-c", "true && ssh-add -l"],
        ["sh", "-c", "true || launchctl list"],
        ["sh", "-c", "sleep 1 & tmux ls"],
        ["sh", "-c", "x | crontab -"],
        ["sh", "-c", "(tmux ls)"],
        ["sh", "-c", "FOO=1 tmux ls"],
        ["sh", "-c", "true\ntmux ls"],
        ["sh", "-c", "if tmux ls; then true; fi"],
        ["sh", "-c", "env tmux ls"],
        ["sh", "-c", "! tmux ls"],
        ["sh", "-c", "'tmux' ls"],
        ["sh", "-c", "tmux"],
        ["sh", "-c", "sh -c 'crontab -l'"],
        ["bash", "-lc", "/usr/bin/tmux ls"],
        ["env", "nohup", "tmux", "ls"],
        ["nohup", "echo", "tmux"],  # wrapper argv: conservative, documented
        ["script", "-c", "tmux ls", "/dev/null"],
        ["flock", "/tmp/x", "tmux", "ls"],
        ["ionice", "-c", "3", "crontab", "-l"],
        ["chroot", "/r", "tmux"],
        ["strace", "-f", "tmux"],
        ["ssh", "host", "tmux ls"],
        ["find", ".", "-exec", "crontab", "-l", ";"],
        ["parallel", "tmux", ":::", "a"],
        ["at", "now", "tmux"],
        ["taskset", "1", "tmux"],
        ["nsenter", "-t", "1", "tmux"],
        ["systemd-run", "--user", "crontab", "-l"],
        ["su", "-c", "crontab -l"],
        ["uv", "run", "tmux"],
        ["npx", "tmux"],
        ["setsid", "tmux"],
        ["stdbuf", "-o0", "tmux"],
        ["nice", "-n", "5", "tmux"],
        ["command", "tmux"],
        ["exec", "tmux"],
        ["time", "tmux"],
        ["watch", "tmux ls"],
        ["xargs", "-0", "tmux"],
        ["busybox", "crontab", "-l"],
    ],
)
def test_wrapped_state_changing_tools_are_refused(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal, match="refused"):
        gateway.check_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "2>/dev/null crontab -r"],
        ["sh", "-c", "2>&1 tmux x"],
        ["sh", "-c", "2>&1 git config --global a b"],
        ["sh", "-c", "2> /dev/null tmux x"],
        ["sh", "-c", "eval tmux x"],
        ["sh", "-c", "eval 'tmux x'"],
        ["sh", "-c", "builtin tmux"],
        ["sh", "-c", "FOO=1 eval tmux"],
        ["sh", "-c", "trap 'tmux x' EXIT"],
        ["sh", "-c", "time -p tmux x"],
        ["eval", "tmux x"],
        ["trap", "tmux x", "EXIT"],
        ["builtin", "tmux"],
    ],
)
def test_fd_redirects_and_eval_builtins_do_not_hide_refused_tools(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal, match="refused"):
        gateway.check_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "echo tmux is nice"],
        ["sh", "-c", "git log -- crontab"],
        ["sh", "-c", "notify 'tmux done'"],
        ["bash", "-c", "echo 'a; tmux x'"],
        ["sh", "-c", "grep -r launchctl docs > crontab.txt"],
        ["sh", "-c", "echo hi # tmux"],
        ["sh", "-c", "cat tmux.conf"],
        ["sh", "-c", "2>/dev/null echo hi"],
        ["sh", "-c", "2>&1 echo tmux"],
        ["sh", "-c", "time -p echo tmux"],
        ["sh", "-c", 'echo "$(date) tmux"'],
        ["sh", "-c", "echo ssh-add"],
        ["env", "FOO=1", "ls"],
    ],
)
def test_tool_names_outside_command_position_are_allowed(argv: list[str]) -> None:
    assert gateway.check_argv(argv) == tuple(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "crontab\\\n -l"],
        ["sh", "-c", "cr\\\nontab -l"],
        ["sh", "-c", "true\\\r\n; tmux ls"],
        ["sh", "-c", "echo $(cr\\\nontab -l)"],
    ],
)
def test_backslash_newline_continuation_does_not_hide_a_refused_tool(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal, match="refused"):
        gateway.check_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "echo \\\\\ncrontab -l"],
        ["sh", "-c", "true \\\\\n tmux kill-server"],
        ["sh", "-c", "true \\\\\\\\\ntmux ls"],
        ["sh", "-c", "echo a\\\n b \\\\\ncrontab -l"],
    ],
)
def test_escaped_backslash_before_newline_is_not_a_continuation(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal, match="refused"):
        gateway.check_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        # three backslashes: an escaped backslash, then a real continuation (one word, no command).
        ["sh", "-c", "echo a \\\\\\\ncrontab -l"],
    ],
)
def test_odd_backslash_run_before_newline_is_an_escaped_backslash_then_continuation(
    argv: list[str],
) -> None:
    assert gateway.check_argv(argv) == tuple(argv)


@pytest.mark.parametrize(
    "argv",
    [["sh", "-c", "echo a\necho b"], ["sh", "-c", "echo a \\\n  b\nls"]],
)
def test_plain_multiline_and_continued_commands_still_pass(argv: list[str]) -> None:
    assert gateway.check_argv(argv) == tuple(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "$'crontab' -l"],
        ["sh", "-c", '$"tmux" ls'],
        ["sh", "-c", "$c -l"],
        ["sh", "-c", "${C:-crontab} -l"],
        ["sh", "-c", "${C:-/usr/bin/crontab} -l"],
        ["sh", "-c", "x=1; $t ls"],
        ["sh", "-c", "$'cron\\x74ab' -l"],
    ],
)
def test_indirect_command_words_are_refused(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal, match="refused"):
        gateway.check_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sh", "-c", "$HOME/bin/hook"],
        ["sh", "-c", "${HOME}/bin/hook --flag"],
        ["sh", "-c", "echo $c"],
        ["sh", "-c", "x=$(date) ls"],
    ],
)
def test_path_style_variable_commands_are_allowed(argv: list[str]) -> None:
    assert gateway.check_argv(argv) == tuple(argv)


@pytest.mark.parametrize(
    "wrapper",
    [
        ["caffeinate", "-i"],
        ["arch", "-arm64"],
        ["runuser", "-u", "me", "--"],
        ["fakeroot"],
        ["setpriv", "--reuid", "1"],
        ["pkexec"],
        ["bwrap", "--ro-bind", "/", "/"],
        ["numactl", "--cpunodebind=0"],
        ["unbuffer"],
        ["doas", "-u", "me"],
        ["chroot", "/r"],
        ["stdbuf", "-o0"],
        ["ionice", "-c", "3"],
        ["chrt", "-f", "1"],
        ["taskset", "1"],
    ],
)
def test_more_wrappers_cannot_hide_a_refused_tool(wrapper: list[str]) -> None:
    for tool in ("crontab", "tmux"):
        with pytest.raises(GatewayRefusal, match="refused"):
            gateway.check_argv([*wrapper, tool, "-l"])


def test_crontab_typed_calls_still_pass_the_scanner(fake_gateway: FakeGateway) -> None:
    gateway.crontab_write("x")
    assert fake_gateway.calls[0].argv == ("crontab", "-")


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "git", "config", "--global", "a", "b"],
        ["sh", "-c", "git config --global a b"],
        ["sh", "-c", "true; /usr/bin/git config a b"],
        ["nohup", "git", "-C", "/r", "config", "--add", "a", "b"],
        ["git", "config", "--uns", "a.b"],
        ["git", "config", "--unset-a", "a.b"],
        ["git", "config", "--repl", "a", "b"],
        ["git", "config", "--edi"],
        ["git", "config", "user.name"],
        ["git", "config", "get", "a", "--unset"],
        ["git", "config", "--global", "get", "a"],  # get/list must directly follow config
        ["git", "config", "set", "a", "b"],
        ["git", "config", "unset", "a"],
        ["git", "-c", "alias.x=!tmux ls", "status"],
        ["git", "-c", "alias.x=status", "status"],
        ["git", "-c", "core.sshCommand=ssh -i k", "fetch"],
        ["git", "-c", "core.pager=less", "log"],
        ["git", "-c", "core.editor=vi", "commit"],
        ["git", "-c", "core.fsmonitor=x", "status"],
        ["git", "-c", "core.hooksPath=/x", "status"],
        ["git", "-c", "credential.helper=!x", "fetch"],
        ["git", "--config-env=core.pager=PAGER", "log"],
        ["git", "--config-env", "alias.x=A", "log"],
        ["sh", "-c", "git -c core.pager=less log"],
    ],
)
def test_git_config_writes_and_program_running_config_are_refused(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal, match="git"):
        gateway.check_argv(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "config", "--get", "user.name"],
        ["git", "config", "get", "user.name"],
        ["git", "config", "list"],
        ["git", "config", "get", "--show-origin", "a"],
        ["git", "-c", "user.name=x", "log"],
        ["env", "git", "config", "--get", "a.b"],
        ["sh", "-c", "git config --list"],
        ["sh", "-c", "echo git config a b"],
    ],
)
def test_git_config_reads_are_allowed(argv: list[str]) -> None:
    assert gateway.check_argv(argv) == tuple(argv)


# R7: hook environment.


def test_run_merges_env_over_the_inherited_environment(
    fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RW_KEEP", "1")
    gateway.run(["hook"], timeout=5, env={"RW_EVENT": "done", "RW_KEEP": "2"})
    (call,) = fake_gateway.calls
    assert call.env["RW_EVENT"] == "done" and call.env["RW_KEEP"] == "2"
    assert call.env["PATH"] == os.environ["PATH"]


def test_run_env_reaches_the_real_child() -> None:
    r = gateway.run(
        py("import os; print(os.environ['RW_EVENT'])"), timeout=10, env={"RW_EVENT": "é"}
    )
    assert r.stdout.strip() == "é"


@pytest.mark.parametrize(
    "env",
    [{"A=B": "x"}, {"": "x"}, {"A\0": "x"}, {"1A": "x"}, {"LD_PRELOAD": "x"}, {"ld_preload": "x"},
     {"GIT_CONFIG_COUNT": "1"}, {"BASH_ENV": "x"}, {"A": "x\0"}, {"A": "\ud800"}, {"A": 1}],
)  # fmt: skip
def test_bad_hook_env_is_refused(env: Any, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.run(["hook"], timeout=5, env=env)
    assert fake_gateway.calls == []


# R8: working directory on every call.


@pytest.mark.parametrize(
    ("fn", "args"),
    [
        (gateway.forgectl, ["prs"]),
        (gateway.review_run, ["list"]),
        (gateway.pr_comment, ["review"]),
        (gateway.gatectl, ["stats"]),
        (gateway.jobsctl, ["capacity"]),
    ],
)
def test_typed_calls_forward_cwd_and_cancel(
    fn: Any, args: list[str], fake_gateway: FakeGateway, tmp_path: Path
) -> None:
    event = threading.Event()
    fn(["tool"], args, cwd=tmp_path, cancel=event)
    (call,) = fake_gateway.calls
    assert call.cwd == str(tmp_path) and call.cancel is event


def test_run_forwards_cwd_and_cancel(fake_gateway: FakeGateway, tmp_path: Path) -> None:
    event = threading.Event()
    gateway.run(["x"], timeout=5, cwd=tmp_path, cancel=event)
    assert fake_gateway.calls[0].cwd == str(tmp_path) and fake_gateway.calls[0].cancel is event


@pytest.mark.parametrize("cwd", ["jobs", "", "/a\0b", "/\ud800"])
def test_bad_cwd_is_refused_for_every_call(cwd: str, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.forgectl(["f"], ["x"], cwd=cwd)
    with pytest.raises(GatewayRefusal):
        gateway.run(["x"], timeout=5, cwd=cwd)
    assert fake_gateway.calls == []


def test_missing_cwd_is_spawn_failed_not_a_refusal(tmp_path: Path) -> None:
    r = gateway.forgectl([PY, "-c", "pass"], [], cwd=tmp_path / "missing")
    assert r.outcome is Outcome.SPAWN_FAILED


def test_launch_and_cwd_together_are_refused(fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.review_run(["rr"], ["run", "--no-wait"], launch=Launch("/tmp"), cwd="/tmp")


# R9: cancellation.


def test_cancel_from_another_thread_kills_the_group(reaper: Reaper, tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild"
    code = (
        "import os, time\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    time.sleep(60); os._exit(0)\n"
        f"open({str(pidfile)!r}, 'w').write(str(pid))\n"
        "time.sleep(60)\n"
    )
    event = threading.Event()

    def trip() -> None:
        wait_for_file(pidfile)
        event.set()

    t = threading.Thread(target=trip)
    t.start()
    start = time.monotonic()
    r = gateway.run(py(code), timeout=60, cancel=event)
    t.join(10)
    assert r.outcome is Outcome.CANCELLED and not r.ok
    assert r.returncode == -signal.SIGKILL
    assert time.monotonic() - start < 10
    assert wait_dead(reaper.track(int(pidfile.read_text())))


def test_cancel_keeps_partial_output() -> None:
    event = threading.Event()
    threading.Timer(1.0, event.set).start()
    r = gateway.run(
        py("import time; print('early', flush=True); time.sleep(60)"), timeout=60, cancel=event
    )
    assert r.outcome is Outcome.CANCELLED and r.stdout == "early\n"


def test_already_set_cancel_never_starts_the_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    event = threading.Event()
    event.set()
    r = gateway.run(py(f"open({str(marker)!r}, 'w')"), timeout=10, cancel=event)
    assert r.outcome is Outcome.CANCELLED and r.returncode is None
    assert not marker.exists()


# R9b: a graceful call (pr-comment's cancel and timeout) is asked to end before it is killed.

_TERM_CODE = (
    "import pathlib, signal, sys, time\n"
    "term = pathlib.Path(sys.argv[1] + '.term')\n"
    "def handler(*_):\n"
    "    term.write_text('seen')\n"
    "    {reaction}\n"
    "signal.signal(signal.SIGTERM, handler)\n"
    "pathlib.Path(sys.argv[1]).write_text('ready')\n"
    "time.sleep(60)\n"
)


def _graceful(tmp_path: Path, reaction: str, *, timeout: float = 60) -> tuple[gateway.Result, Path]:
    ready = tmp_path / "ready"
    event = threading.Event()

    def trip() -> None:
        wait_for_file(ready)
        event.set()

    t = threading.Thread(target=trip)
    t.start()
    r = gateway.pr_comment(
        [PY, "-c", _TERM_CODE.format(reaction=reaction), str(ready)],
        ["review"],
        cancel=event,
        graceful=True,
    )
    t.join(10)
    return r, ready


def test_a_graceful_cancel_sends_sigterm_first_and_lets_the_child_report(tmp_path: Path) -> None:
    r, ready = _graceful(tmp_path, "sys.exit(12)")
    assert r.outcome is Outcome.CANCELLED
    assert r.returncode == 12  # it ended by itself, not by SIGKILL
    assert Path(str(ready) + ".term").read_text() == "seen"


def test_a_graceful_cancel_kills_a_child_that_ignores_sigterm_after_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "TERM_GRACE", 0.5)
    start = time.monotonic()
    r, ready = _graceful(tmp_path, "pass")
    assert r.outcome is Outcome.CANCELLED and r.returncode == -signal.SIGKILL
    assert Path(str(ready) + ".term").read_text() == "seen"
    assert time.monotonic() - start < 20


def test_a_non_graceful_cancel_still_kills_at_once(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    event = threading.Event()
    t = threading.Thread(target=lambda: (wait_for_file(ready), event.set()))
    t.start()
    r = gateway.pr_comment(
        [PY, "-c", _TERM_CODE.format(reaction="sys.exit(12)"), str(ready)], ["review"], cancel=event
    )
    t.join(10)
    assert r.outcome is Outcome.CANCELLED and r.returncode == -signal.SIGKILL
    assert not Path(str(ready) + ".term").exists()


def test_a_graceful_timeout_is_asked_to_end_first_too(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(gateway, "TIMEOUT_PR_COMMENT_REVIEW", 1.0)
    ready = tmp_path / "ready"
    r = gateway.pr_comment(
        [PY, "-c", _TERM_CODE.format(reaction="sys.exit(12)"), str(ready)],
        ["review"],
        graceful=True,
    )
    assert r.outcome is Outcome.TIMEOUT and r.returncode == 12


# R11: validation.


@pytest.mark.parametrize("timeout", [86401, 1e12, float("inf")])
def test_huge_timeouts_are_refused(timeout: float, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.run(["x"], timeout=timeout)


def test_timeout_of_a_day_is_allowed(fake_gateway: FakeGateway) -> None:
    gateway.run(["x"], timeout=86400)
    assert fake_gateway.calls[0].timeout == 86400


@pytest.mark.parametrize("cap", [True, 1.5, "5", 0, -1, None])
def test_bad_max_stdout_is_refused(cap: Any, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.run(["x"], timeout=5, max_stdout=cap)


@pytest.mark.parametrize("argv", [["echo", "\ud800"], ["\ud800"], ["echo", "\udcff\ud801"]])
def test_unencodable_argv_is_a_refusal_not_a_unicode_error(argv: list[str]) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.check_argv(argv)


def test_surrogateescape_argv_is_allowed(fake_gateway: FakeGateway) -> None:
    gateway.run(["echo", "a\udcffb"], timeout=5)
    assert len(fake_gateway.calls) == 1


def test_run_requires_a_timeout() -> None:
    with pytest.raises(TypeError):
        gateway.run(["x"])  # type: ignore[call-arg]
    with pytest.raises(GatewayRefusal):
        gateway.run(["x"], timeout=None)  # type: ignore[arg-type]


# R12: a missing shebang interpreter is not a missing program.


def test_missing_shebang_interpreter_is_spawn_failed(tmp_path: Path) -> None:
    script = tmp_path / "tool"
    script.write_text("#!/nonexistent/interp\n")
    script.chmod(0o755)
    r = gateway.run([str(script)], timeout=10)
    assert r.outcome is Outcome.SPAWN_FAILED and r.detail


def test_missing_absolute_path_and_missing_name_are_not_found(tmp_path: Path) -> None:
    assert gateway.run([str(tmp_path / "nope")], timeout=10).outcome is Outcome.NOT_FOUND
    assert gateway.run(["review-watch-nope-xyz"], timeout=10).outcome is Outcome.NOT_FOUND


# R13: pass_env blocklist.


@pytest.mark.parametrize(
    "name",
    ["GIT_CONFIG_GLOBAL", "git_config_count", "LD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
     "PYTHONPATH", "PYTHONSTARTUP", "BASH_FUNC_x%%", "MALLOC_CONF", "BASH_ENV", "ENV", "IFS",
     "SHELLOPTS", "PS4", "PROMPT_COMMAND", "NODE_OPTIONS", "PERL5OPT", "PERL5LIB", "RUBYOPT",
     "RUBYLIB", "JAVA_TOOL_OPTIONS", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH",
     "GIT_PROXY_COMMAND", "GIT_DIR", "GIT_WORK_TREE", "GCONV_PATH", "NLSPATH", "LOCPATH",
     "PATH", "HOME", "LANG", "LC_ALL", "TZ", "XDG_CONFIG_HOME", "path"],
)  # fmt: skip
def test_pass_env_blocklist(name: str) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.launch_env([name])


@pytest.mark.parametrize(
    "name", ["GIT_ASKPASS", "SSH_ASKPASS", "GH_TOKEN", "GITLAB_TOKEN", "MY_VAR"]
)
def test_pass_env_allows_credential_names(name: str) -> None:
    gateway.launch_env([name])


# R15: gatectl --timeout consistency.


@pytest.mark.parametrize(
    "extra", [["--timeout", "60"], ["--timeout=60"], ["--timeout", "59.5"], []]
)
def test_gatectl_check_accepts_a_matching_timeout_arg(
    extra: list[str], fake_gateway: FakeGateway
) -> None:
    gateway.gatectl(["g"], ["check", "p", *extra], gate_timeout=60)
    assert len(fake_gateway.calls) == 1


@pytest.mark.parametrize(
    "extra",
    [["--timeout", "30"], ["--timeout=30"], ["--timeout", "x"], ["--timeout"], ["--timeout=61"]],
)
def test_gatectl_check_refuses_a_diverging_timeout_arg(
    extra: list[str], fake_gateway: FakeGateway
) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.gatectl(["g"], ["check", "p", *extra], gate_timeout=60)
    assert fake_gateway.calls == []


# #65: one public predicate for the refused pass_env names (config validation uses it too).


@pytest.mark.parametrize("name", pass_env_corpus.REFUSED + pass_env_corpus.MALFORMED)
def test_pass_env_refusal_reports_a_reason_for_refused_and_malformed(name: str) -> None:
    assert gateway.pass_env_refusal(name)


@pytest.mark.parametrize("name", pass_env_corpus.ALLOWED)
def test_pass_env_refusal_allows_the_allowed_corpus(name: str) -> None:
    assert gateway.pass_env_refusal(name) is None


@pytest.mark.parametrize("name", pass_env_corpus.CORPUS)
def test_launch_env_agrees_with_the_predicate(name: str) -> None:
    refused = gateway.pass_env_refusal(name) is not None
    try:
        gateway.launch_env([name])
    except GatewayRefusal:
        assert refused
    else:
        assert not refused


@pytest.mark.parametrize("bad", [None, 1, b"A", ["A"]])
def test_pass_env_refusal_rejects_non_strings(bad: object) -> None:
    assert gateway.pass_env_refusal(bad)


# #65 round 1: one refused-names list, bounded and safe echoes, ASCII-only folding.


def test_blocklist_does_not_fold_non_ascii_letters() -> None:
    assert gateway._BLOCKED_ENV.match("\u017fhellopts") is None  # long s folds to S
    assert gateway._BLOCKED_ENV.match("SSL\u212aEYLOGFILE") is None  # Kelvin sign folds to K
    assert gateway._BLOCKED_ENV.match("sslkeylogfile") is not None


@pytest.mark.parametrize("name", ["PATH", "LANG", "TZ", "home"])
def test_launch_env_names_are_refused_with_the_always_passed_reason(name: str) -> None:
    reason = gateway.pass_env_refusal(name)
    assert reason == "is always passed to the child (the launch environment)"


_HOSTILE_NAMES = [
    "A" * 100_000,
    "A\x1b]52;c;ZZZZ\x07",
    "A\x00B",
    "A\nB",
    "\u202eA",
    "A\ud800",
    "\x1b[2J",
]


@pytest.mark.parametrize("name", _HOSTILE_NAMES)
def test_launch_env_refusal_message_is_bounded_and_printable(name: str) -> None:
    with pytest.raises(GatewayRefusal) as exc:
        gateway.launch_env([name])
    msg = str(exc.value)
    assert len(msg) < 300
    assert msg.isascii() and msg.isprintable()


@pytest.mark.parametrize("name", [*_HOSTILE_NAMES[1:], "LD_" + "A" * 100_000])
def test_run_env_refusal_message_is_bounded_and_printable(name: str) -> None:
    with pytest.raises(GatewayRefusal) as exc:
        gateway._check_env({name: "x"})
    msg = str(exc.value)
    assert len(msg) < 300
    assert msg.isascii() and msg.isprintable()


def test_run_env_value_message_echoes_a_long_valid_name_bounded() -> None:
    with pytest.raises(GatewayRefusal) as exc:
        gateway._check_env({"A" * 100_000: "x\0"})
    assert len(str(exc.value)) < 300


_INTERFACE = Path(__file__).resolve().parent.parent / "docs" / "interface.md"


def _interface_pass_env_names() -> list[str]:
    lines = _INTERFACE.read_text().splitlines()
    row = next(ln for ln in lines if ln.startswith("| `jobs.pass_env`"))
    refused_part = row.split("(`GIT_ASKPASS`")[0]
    return re.findall(r"`([A-Z0-9_*]+)`", refused_part.split("|")[3])


def test_interface_row_names_are_all_refused() -> None:
    names = _interface_pass_env_names()
    assert len(names) > 40
    for n in names:
        stem = n.rstrip("*")
        sample = n if "*" not in n else stem + ("Y" if stem.endswith("_") else "_Y")
        assert gateway.pass_env_refusal(sample), n


def test_every_blocked_name_and_prefix_is_in_the_interface_row() -> None:
    prose = set(_interface_pass_env_names())
    assert set(gateway.LAUNCH_ENV_NAMES) <= prose
    assert set(gateway.BLOCKED_ENV_EXACT) <= prose
    assert {p + "*" for p in gateway.BLOCKED_ENV_PREFIXES} <= prose
    assert prose == (
        set(gateway.LAUNCH_ENV_NAMES)
        | set(gateway.BLOCKED_ENV_EXACT)
        | {p + "*" for p in gateway.BLOCKED_ENV_PREFIXES}
    )
