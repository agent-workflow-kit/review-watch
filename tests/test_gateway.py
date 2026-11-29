"""The gateway: argv/env/limits rules, refusals, real children, typed calls and the fake."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import GatewayRefusal, Launch, Outcome
from tests.fakegateway import FakeGateway

PY = sys.executable


def py(code: str, *args: str) -> list[str]:
    return [PY, "-c", code, *args]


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
    r = gateway.run(py("import sys; print('hi'); print('e', file=sys.stderr); sys.exit(3)"))
    assert (r.outcome, r.returncode, r.stdout, r.stderr) == (Outcome.EXITED, 3, "hi\n", "e\n")
    assert not r.ok


def test_run_ok_property() -> None:
    assert gateway.run(py("pass")).ok


def test_child_leads_its_own_process_group() -> None:
    r = gateway.run(
        py("import os; print(os.getpid() == os.getpgid(0) != os.getpgid(os.getppid()))")
    )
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
    r = gateway.run(py("import json,sys; print(json.dumps(sys.argv[1:]))", *hostile), cwd=tmp_path)
    assert json.loads(r.stdout) == hostile
    assert seen[0]["shell"] is False and seen[0]["start_new_session"] is True
    assert not (tmp_path / "pwned").exists()


def test_stdin_roundtrip_unicode_under_c_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C")
    text = "é€ \U0001f600 line\nnext"
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    r = gateway.run(py(code), stdin=text)
    assert r.stdout == text


def test_output_decodes_utf8_with_surrogateescape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C")
    r = gateway.run(py("import sys; sys.stdout.buffer.write(b'\\xff\\xfeok \\xc3\\xa9')"))
    assert r.stdout == "\udcff\udcfeok é"
    assert r.stdout.encode("utf-8", "surrogateescape") == b"\xff\xfeok \xc3\xa9"


def test_stdin_bytes_with_surrogate_escapes_roundtrip() -> None:
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    r = gateway.run(py(code), stdin="a\udcffb")
    assert r.stdout == "a\udcffb"


def test_unencodable_stdin_is_refused() -> None:
    with pytest.raises(GatewayRefusal):
        gateway.run(py("pass"), stdin="\ud800")


def test_large_stdin_and_stdout_do_not_deadlock() -> None:
    data = "x" * (5 * 1024 * 1024)
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    r = gateway.run(py(code), stdin=data, timeout=30)
    assert r.outcome is Outcome.EXITED and r.stdout == data


def test_child_that_ignores_stdin_is_not_an_error() -> None:
    r = gateway.run(py("import sys; sys.exit(0)"), stdin="y" * (3 * 1024 * 1024), timeout=30)
    assert r.ok


def test_no_stdin_means_closed_stdin() -> None:
    r = gateway.run(py("import sys; print(repr(sys.stdin.read()))"), timeout=10)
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
    r = gateway.run(py(code), timeout=1.5)
    assert time.monotonic() - start < 10
    assert r.outcome is Outcome.TIMEOUT
    assert r.returncode == -signal.SIGKILL
    grandchild = reaper.track(int(wait_for_file(pidfile)))
    assert wait_dead(grandchild)


def test_timeout_returns_partial_output() -> None:
    r = gateway.run(py("import time; print('early', flush=True); time.sleep(60)"), timeout=1.5)
    assert r.outcome is Outcome.TIMEOUT and r.stdout == "early\n"


def test_timeout_while_child_does_not_read_a_huge_stdin(reaper: Reaper) -> None:
    r = gateway.run(py("import time; time.sleep(60)"), stdin="z" * (8 * 1024 * 1024), timeout=1)
    assert r.outcome is Outcome.TIMEOUT


def test_stdout_cap_kills_the_group(reaper: Reaper, tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    code = (
        "import os, sys\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "while True: sys.stdout.buffer.write(b'x' * 65536); sys.stdout.flush()\n"
    )
    r = gateway.run(py(code), max_stdout=100_000, timeout=30)
    assert r.outcome is Outcome.OUTPUT_TOO_LARGE
    assert len(r.stdout) == 100_000
    assert wait_dead(reaper.track(int(wait_for_file(pidfile))))


def test_stdout_exactly_at_cap_is_fine() -> None:
    r = gateway.run(py("import sys; sys.stdout.write('a' * 1000)"), max_stdout=1000)
    assert r.outcome is Outcome.EXITED and len(r.stdout) == 1000


def test_default_stdout_cap_is_32_mib() -> None:
    assert gateway.MAX_STDOUT == 32 * 1024 * 1024


def test_stderr_is_capped_and_flagged() -> None:
    code = "import sys; sys.stderr.write('e' * (2 * 1024 * 1024))"
    r = gateway.run(py(code), timeout=30)
    assert r.ok and r.stderr_truncated and len(r.stderr) == gateway.MAX_STDERR


def test_missing_program_is_typed() -> None:
    r = gateway.run(["review-watch-no-such-program-xyz"])
    assert r.outcome is Outcome.NOT_FOUND and r.returncode is None and not r.ok


def test_bad_cwd_is_spawn_failed_not_not_found(tmp_path: Path) -> None:
    r = gateway.run(py("pass"), cwd=tmp_path / "missing")
    assert r.outcome is Outcome.SPAWN_FAILED


def test_not_executable_is_spawn_failed(tmp_path: Path) -> None:
    f = tmp_path / "plain"
    f.write_text("x")
    f.chmod(0o600)
    assert gateway.run([str(f)]).outcome is Outcome.SPAWN_FAILED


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
        gateway.run(py(code), timeout=30)
    assert wait_dead(reaper.track(int(pidfile.read_text())))


# --- environment -----------------------------------------------------------------------------


def test_default_run_inherits_the_callers_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RW_TEST_CREDENTIAL", "tok")
    r = gateway.run(py("import os; print(os.environ.get('RW_TEST_CREDENTIAL'))"))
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
        gateway.run(argv)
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
        gateway.run(argv)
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
    gateway.run(argv)
    assert len(fake_gateway.calls) == 1


@pytest.mark.parametrize(
    "argv", ["ls -l", b"ls", [], [""], ["ls", 1], ["ls\0"], ["a", "b\0c"], None, ("ls", None)]
)
def test_malformed_argv_is_refused(argv: Any, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.run(argv)
    assert fake_gateway.calls == []


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, "5"])
def test_bad_timeouts_are_refused(timeout: Any, fake_gateway: FakeGateway) -> None:
    with pytest.raises(GatewayRefusal):
        gateway.run(["true"], timeout=timeout)


def test_typed_crontab_calls_are_the_only_way_to_run_crontab(fake_gateway: FakeGateway) -> None:
    gateway.crontab_read()
    gateway.crontab_write("# block\n")
    read, write = fake_gateway.calls
    assert read.argv == ("crontab", "-l") and read.timeout == gateway.TIMEOUT_CRONTAB
    assert write.argv == ("crontab", "-") and write.stdin == b"# block\n"
    with pytest.raises(GatewayRefusal):
        gateway.run(["crontab", "-"])


def test_real_backend_never_sees_a_refused_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("process started")

    monkeypatch.setattr(gateway, "_popen", explode)
    with pytest.raises(GatewayRefusal):
        gateway.run(["tmux", "ls"])
    with pytest.raises(GatewayRefusal):
        gateway.run(["git", "config", "a", "b"])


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
