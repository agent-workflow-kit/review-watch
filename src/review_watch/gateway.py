"""Gateway for review-watch: the single boundary for process and network calls.

Every call to an external program (sibling awkit tools, the editor, crontab, hooks) goes through
this module, so tests can substitute fakes (``use_backend``) and one set of rules applies to
real and fake calls alike:

- argv is always a list; no shell is ever involved (``shell=False``);
- untrusted text travels on stdin or in files, never in argv or env: the typed calls take no
  environment parameter, and the launch child gets only a fixed list of names;
- the child runs in its own session, so a timeout, an oversized stdout or an interruption kills
  its exact process group (the group id is the child's pid, taken at launch);
- text is decoded as UTF-8 with ``surrogateescape``, never the caller's locale;
- state-changing tools (crontab, tmux, ssh-add, launchctl) and git-config writes are refused
  before a backend sees the call (``GatewayRefusal``); only the typed ``crontab_*`` calls may
  run ``crontab``, with a fixed argv.

Failures that are not a child's own exit status come back typed (``Outcome``), never as
exceptions: a timeout, an output over the cap, a missing program. Programming errors (a bad
argv, a refused tool) raise.
"""

from __future__ import annotations

import contextlib
import enum
import errno
import math
import os
import re
import selectors
import shlex
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

MAX_STDOUT = 32 * 1024 * 1024  # child stdout cap (interface: Timeouts and leases)
MAX_STDERR = 1024 * 1024  # stderr is diagnostic only; the excess is dropped
_CHUNK = 64 * 1024
_REAP_WAIT = 10.0  # seconds to wait for a killed leader to be reaped

# Fixed timeouts in seconds (interface: Timeouts and leases).
TIMEOUT_FORGECTL = 120.0
TIMEOUT_REVIEW_RUN_READ = 300.0  # list, show, cancel
TIMEOUT_REVIEW_RUN_LAUNCH = 30 * 60.0  # run --no-wait
TIMEOUT_REVIEW_RUN_RESUME = 300.0  # resume --no-wait
TIMEOUT_PR_COMMENT_CHECK = 300.0  # draft check
TIMEOUT_PR_COMMENT_REVIEW = 600.0
TIMEOUT_GATECTL_MARGIN = 30.0  # gatectl check waits gate.timeout plus this
TIMEOUT_GATECTL_OTHER = 60.0  # outcome, stats
TIMEOUT_JOBSCTL = 60.0
TIMEOUT_CRONTAB = 30.0

# The environment of the launch child: these names (each when set) plus jobs.pass_env.
LAUNCH_ENV_NAMES = (
    "HOME",
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
)

STATE_CHANGING_TOOLS = frozenset({"crontab", "tmux", "ssh-add", "launchctl"})

# Programs that run another program given as a later argument; every token is scanned.
_WRAPPERS = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "fish", "env", "nohup", "sudo", "doas", "command",
     "xargs", "exec", "time", "timeout", "nice", "setsid", "stdbuf", "busybox", "watch"}
)  # fmt: skip
_SEPARATORS = re.compile(r"[\s;&|()`$]+")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_BLOCKED_PASS_ENV = re.compile(r"(GIT_CONFIG|LD_|DYLD_)")

_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_GIT_CONFIG_READS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool",
     "--list", "-l"}
)  # fmt: skip
_GIT_CONFIG_WRITES = frozenset(
    {"--add", "--unset", "--unset-all", "--replace-all", "--rename-section", "--remove-section",
     "--edit", "-e", "--set", "--fixed-value"}
)  # fmt: skip


class GatewayRefusal(ValueError):
    """The call is refused by the gateway's rules (a programming error, never a runtime result)."""


class Outcome(enum.StrEnum):
    EXITED = "exited"  # the child ran and exited (any code; see Result.returncode)
    TIMEOUT = "timeout"  # killed with its process group at the deadline
    OUTPUT_TOO_LARGE = "output_too_large"  # stdout passed the cap; killed with its group
    NOT_FOUND = "not_found"  # the program does not exist or is not on PATH
    SPAWN_FAILED = "spawn_failed"  # any other failure to start (permissions, bad cwd)


@dataclass(frozen=True)
class Result:
    argv: tuple[str, ...]
    outcome: Outcome
    returncode: int | None  # negative: killed by that signal; None: never started
    stdout: str = ""
    stderr: str = ""
    stderr_truncated: bool = False
    detail: str = ""  # OS error text for spawn failures

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.EXITED and self.returncode == 0


@dataclass(frozen=True)
class Call:
    """One fully resolved call: what a backend (the real one or a fake) receives."""

    argv: tuple[str, ...]
    env: Mapping[str, str]
    stdin: bytes | None = None
    timeout: float | None = None
    cwd: str | None = None
    max_stdout: int = MAX_STDOUT
    interactive: bool = False  # inherits the terminal, no capture, no timeout, no new session


Backend = Callable[[Call], Result]


@dataclass(frozen=True)
class Launch:
    """Restricted environment and working directory of the launch child (review-run run)."""

    cwd: str | os.PathLike[str]
    pass_env: Sequence[str] = field(default_factory=tuple)


# --- validation -------------------------------------------------------------------------


def _basename(word: str) -> str:
    return Path(word).name.lower()


def _scan_words(text: str) -> str | None:
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    for word in words:
        for piece in _SEPARATORS.split(word):
            if piece and _basename(piece) in STATE_CHANGING_TOOLS:
                return _basename(piece)
    return None


def _git_subcommand(argv: Sequence[str]) -> tuple[str, int] | None:
    i = 1
    while i < len(argv):
        word = argv[i]
        if not word.startswith("-"):
            return word, i
        i += 2 if word in _GIT_VALUE_OPTIONS else 1
    return None


def _refused_git_config(argv: Sequence[str]) -> bool:
    found = _git_subcommand(argv)
    if found is None or found[0] != "config":
        return False
    rest = set(argv[found[1] + 1 :])
    return bool(rest & _GIT_CONFIG_WRITES) or not (rest & _GIT_CONFIG_READS)


def check_argv(argv: Sequence[str], *, allow: frozenset[str] = frozenset()) -> tuple[str, ...]:
    """Validate ``argv`` and apply the refusal rules; return it as a tuple.

    ``allow`` names state-changing tools the caller may run (only the typed crontab calls).
    """
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise GatewayRefusal("argv must be a list of strings, never a command string")
    items = tuple(argv)
    if not items or not all(isinstance(a, str) for a in items):
        raise GatewayRefusal("argv must be a non-empty list of strings")
    if not items[0]:
        raise GatewayRefusal("argv[0] is empty")
    if any("\0" in a for a in items):
        raise GatewayRefusal("argv holds a NUL byte")
    head = _basename(items[0])
    if head in STATE_CHANGING_TOOLS and head not in allow:
        raise GatewayRefusal(f"refused: {head!r} changes state outside review-watch")
    if head in _WRAPPERS:
        for token in items[1:]:
            if (name := _scan_words(token)) is not None and name not in allow:
                raise GatewayRefusal(f"refused: {name!r} changes state outside review-watch")
    if head == "git" and _refused_git_config(items):
        raise GatewayRefusal("refused: git config writes are never made by review-watch")
    return items


def _check_timeout(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise GatewayRefusal("timeout must be a number of seconds")
    if not math.isfinite(timeout) or timeout <= 0:
        raise GatewayRefusal("timeout must be finite and positive")
    return float(timeout)


def _encode_stdin(stdin: str | bytes | None) -> bytes | None:
    if stdin is None or isinstance(stdin, bytes):
        return stdin
    try:
        return stdin.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError as exc:
        raise GatewayRefusal(f"stdin is not encodable as UTF-8: {exc.reason}") from exc


def inherited_env() -> dict[str, str]:
    """The caller's environment, as the sibling calls inherit it (credentials included)."""
    return dict(os.environ)


def launch_env(pass_env: Sequence[str] = ()) -> dict[str, str]:
    """Only ``LAUNCH_ENV_NAMES`` and ``pass_env`` names, each when set in this process."""
    names: list[str] = list(LAUNCH_ENV_NAMES)
    for name in pass_env:
        if not isinstance(name, str) or not _ENV_NAME.match(name):
            raise GatewayRefusal(f"pass_env name {name!r} is not a valid variable name")
        if _BLOCKED_PASS_ENV.match(name):
            raise GatewayRefusal(f"pass_env name {name!r} may not be passed to a child")
        names.append(name)
    return {n: os.environ[n] for n in dict.fromkeys(names) if n in os.environ}


# --- backend ----------------------------------------------------------------------------

_popen = subprocess.Popen  # the one place a process starts; tests spy here


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the group the child leads. Only called while the leader is not yet reaped."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _reap(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_REAP_WAIT)


def _communicate(
    proc: subprocess.Popen[bytes], call: Call, deadline: float | None
) -> tuple[bytearray, bytearray, bool, Outcome | None]:
    """Feed stdin and drain stdout and stderr without deadlock; enforce deadline and cap."""
    out, err = bytearray(), bytearray()
    err_truncated = False
    sel = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    view = memoryview(call.stdin or b"")
    sent = 0
    if proc.stdin is not None:
        if view:
            os.set_blocking(proc.stdin.fileno(), False)
            sel.register(proc.stdin, selectors.EVENT_WRITE, "in")
        else:
            proc.stdin.close()
    try:
        while sel.get_map():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return out, err, err_truncated, Outcome.TIMEOUT
            for key, _ in sel.select(remaining):
                fileobj = key.fileobj
                assert not isinstance(fileobj, int)
                if key.data == "in":
                    try:
                        sent += os.write(fileobj.fileno(), view[sent : sent + _CHUNK])
                    except BlockingIOError:
                        continue
                    except OSError as exc:
                        if exc.errno != errno.EPIPE:
                            raise
                        sent = len(view)  # the child closed stdin early: not an error
                    if sent >= len(view):
                        sel.unregister(fileobj)
                        assert proc.stdin is not None
                        proc.stdin.close()
                    continue
                chunk = os.read(fileobj.fileno(), _CHUNK)
                if not chunk:
                    sel.unregister(fileobj)
                elif key.data == "out":
                    out += chunk
                    if len(out) > call.max_stdout:
                        del out[call.max_stdout :]
                        return out, err, err_truncated, Outcome.OUTPUT_TOO_LARGE
                else:
                    room = MAX_STDERR - len(err)
                    err += chunk[:room]
                    err_truncated = err_truncated or len(chunk) > room
        remaining = None if deadline is None else max(deadline - time.monotonic(), 0.0)
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            return out, err, err_truncated, Outcome.TIMEOUT
        return out, err, err_truncated, None
    finally:
        sel.close()


def _decode(data: bytes | bytearray) -> str:
    return bytes(data).decode("utf-8", "surrogateescape")


def _spawn_failure(call: Call, exc: OSError) -> Result:
    missing = isinstance(exc, FileNotFoundError) and exc.filename == call.argv[0]
    return Result(
        call.argv,
        Outcome.NOT_FOUND if missing else Outcome.SPAWN_FAILED,
        None,
        detail=f"{type(exc).__name__}: {exc.strerror or exc}",
    )


def _execute_captured(call: Call) -> Result:
    deadline = None if call.timeout is None else time.monotonic() + call.timeout
    try:
        proc = _popen(
            list(call.argv),
            stdin=subprocess.PIPE if call.stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(call.env),
            cwd=call.cwd,
            shell=False,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        return _spawn_failure(call, exc)
    # The child leads its own session and group, so its group id is proc.pid for as long as the
    # leader is not reaped; every kill below happens before the reap.
    try:
        out, err, err_truncated, failure = _communicate(proc, call, deadline)
    except BaseException:
        _kill_group(proc)
        _reap(proc)
        raise
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
    if failure is not None:
        _kill_group(proc)
        _reap(proc)
    return Result(
        call.argv,
        failure or Outcome.EXITED,
        proc.returncode,
        _decode(out),
        _decode(err),
        err_truncated,
    )


def _execute_interactive(call: Call) -> Result:
    try:
        proc = _popen(list(call.argv), env=dict(call.env), cwd=call.cwd, shell=False)
    except OSError as exc:
        return _spawn_failure(call, exc)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.wait()  # the terminal sent the same SIGINT to the foreground child
        raise
    return Result(call.argv, Outcome.EXITED, proc.returncode)


def _spawn(call: Call) -> Result:
    return _execute_interactive(call) if call.interactive else _execute_captured(call)


_backend: Backend = _spawn


@contextlib.contextmanager
def use_backend(backend: Backend) -> Iterator[None]:
    """Route every gateway call to ``backend`` (a fake) for the duration of the block."""
    global _backend
    previous, _backend = _backend, backend
    try:
        yield
    finally:
        _backend = previous


# --- generic call -----------------------------------------------------------------------


def _call(
    argv: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    timeout: float | None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_stdout: int = MAX_STDOUT,
    interactive: bool = False,
    allow: frozenset[str] = frozenset(),
) -> Result:
    items = check_argv(argv, allow=allow)
    if max_stdout <= 0:
        raise GatewayRefusal("max_stdout must be positive")
    return _backend(
        Call(
            argv=items,
            env=dict(inherited_env() if env is None else env),
            stdin=_encode_stdin(stdin),
            timeout=_check_timeout(timeout),
            cwd=None if cwd is None else os.fspath(cwd),
            max_stdout=max_stdout,
            interactive=interactive,
        )
    )


def run(
    argv: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_stdout: int = MAX_STDOUT,
) -> Result:
    """Run ``argv`` with the caller's environment, capturing text output.

    No shell, own process group, stdout capped, UTF-8 ``surrogateescape`` decoding. Prefer the
    typed calls below; this is the generic seam (hooks use it, TODO(#26)).
    """
    return _call(argv, stdin=stdin, timeout=timeout, cwd=cwd, max_stdout=max_stdout)


# --- typed calls ------------------------------------------------------------------------


def _tool(
    cmd: Sequence[str],
    args: Sequence[str],
    timeout: float,
    *,
    stdin: str | bytes | None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> Result:
    if not cmd:
        raise GatewayRefusal("tool command is empty")
    if isinstance(args, (str, bytes)):
        raise GatewayRefusal("args must be a list of strings")
    return _call([*cmd, *args], stdin=stdin, timeout=timeout, env=env, cwd=cwd)


def _word(args: Sequence[str], index: int = 0) -> str:
    return args[index] if len(args) > index else ""


def forgectl(
    cmd: Sequence[str], args: Sequence[str], *, stdin: str | bytes | None = None
) -> Result:
    """Run forgectl (reads only), 120 s."""
    return _tool(cmd, args, TIMEOUT_FORGECTL, stdin=stdin)


def review_run(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    launch: Launch | None = None,
) -> Result:
    """Run review-run: list, show, cancel 300 s; run --no-wait 30 min; resume --no-wait 300 s.

    ``run`` and ``resume`` must carry ``--no-wait`` (nothing waits on a review). ``launch`` gives
    the restricted-environment launch child; only ``run --no-wait`` may use it.
    """
    sub = _word(args)
    no_wait = "--no-wait" in args
    if sub in {"list", "show", "cancel"}:
        timeout = TIMEOUT_REVIEW_RUN_READ
    elif sub == "run" and no_wait:
        timeout = TIMEOUT_REVIEW_RUN_LAUNCH
    elif sub == "resume" and no_wait:
        timeout = TIMEOUT_REVIEW_RUN_RESUME
    else:
        raise GatewayRefusal(f"review-run {sub!r} (or without --no-wait) has no fixed timeout")
    if launch is None:
        return _tool(cmd, args, timeout, stdin=stdin)
    if sub != "run":
        raise GatewayRefusal("only review-run run --no-wait takes a launch environment")
    return _tool(
        cmd, args, timeout, stdin=stdin, env=launch_env(launch.pass_env), cwd=_launch_cwd(launch)
    )


def _launch_cwd(launch: Launch) -> str:
    cwd = os.fspath(launch.cwd)
    if not os.path.isabs(cwd) or "\0" in cwd:
        raise GatewayRefusal("the launch working directory must be an absolute path")
    return cwd


def pr_comment(
    cmd: Sequence[str], args: Sequence[str], *, stdin: str | bytes | None = None
) -> Result:
    """Run pr-comment: draft check 300 s, review 600 s."""
    if _word(args) == "draft" and _word(args, 1) == "check":
        timeout = TIMEOUT_PR_COMMENT_CHECK
    elif _word(args) == "review":
        timeout = TIMEOUT_PR_COMMENT_REVIEW
    else:
        raise GatewayRefusal("pr-comment: only 'draft check' and 'review' have a fixed timeout")
    return _tool(cmd, args, timeout, stdin=stdin)


def gatectl(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    gate_timeout: float | None = None,
    stdin: str | bytes | None = None,
) -> Result:
    """Run gatectl: check waits ``gate_timeout`` (seconds) plus 30 s; outcome, stats 60 s."""
    sub = _word(args)
    if sub == "check":
        if (
            gate_timeout is None
            or isinstance(gate_timeout, bool)
            or not (math.isfinite(gate_timeout) and 0 < gate_timeout <= 600)
        ):
            raise GatewayRefusal("gatectl check needs gate_timeout in (0, 600] seconds")
        timeout = gate_timeout + TIMEOUT_GATECTL_MARGIN
    elif sub in {"outcome", "stats"}:
        timeout = TIMEOUT_GATECTL_OTHER
    else:
        raise GatewayRefusal(f"gatectl {sub!r} has no fixed timeout")
    return _tool(cmd, args, timeout, stdin=stdin)


def jobsctl(cmd: Sequence[str], args: Sequence[str], *, stdin: str | bytes | None = None) -> Result:
    """Run jobsctl, 60 s."""
    return _tool(cmd, args, TIMEOUT_JOBSCTL, stdin=stdin)


def editor(words: Sequence[str], path: str | os.PathLike[str]) -> Result:
    """Run the user's editor on ``path`` in the foreground, on the caller's terminal.

    ``words`` is ``$VISUAL`` or ``$EDITOR`` already split with ``shlex``. No capture, no timeout,
    no new session (the editor must keep the controlling terminal). ``path`` must be absolute so
    it can never read as an option.
    """
    target = os.fspath(path)
    if not os.path.isabs(target):
        raise GatewayRefusal("the editor path must be absolute")
    if not words:
        raise GatewayRefusal("editor command is empty")
    return _call([*words, target], timeout=None, interactive=True)


def crontab_read() -> Result:
    """``crontab -l`` (exit 1 with no crontab is the caller's to interpret)."""
    return _call(["crontab", "-l"], timeout=TIMEOUT_CRONTAB, allow=frozenset({"crontab"}))


def crontab_write(text: str) -> Result:
    """Install ``text`` as the whole crontab (``crontab -``, text on stdin)."""
    return _call(
        ["crontab", "-"], stdin=text, timeout=TIMEOUT_CRONTAB, allow=frozenset({"crontab"})
    )
