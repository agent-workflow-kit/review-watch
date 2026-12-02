"""Gateway for review-watch: the single boundary for process and network calls.

Every call to an external program (sibling awkit tools, the editor, crontab, hooks) goes through
this module, so tests can substitute fakes (``use_backend``) and one set of rules applies to
real and fake calls alike:

- argv is always a list; no shell is ever involved (``shell=False``);
- untrusted text travels on stdin or in files, never in argv or env: the typed calls take no
  environment parameter, and the launch child gets only a fixed list of names;
- the child runs in its own session, so a timeout, a cancellation, an oversized stdout or an
  interruption kills its exact process group (the group id is the child's pid, taken at launch);
- a call returns when its leader exits. Descendants that outlive the leader and keep its output
  pipes open are expected (``review-run run --no-wait`` leaves its agent running on purpose):
  the gateway drains what is readable for a short grace, closes the pipes and does not kill
  them. Hooks leave survivors alone too (decided in ``hooks``: not killed);
- text is decoded as UTF-8 with ``surrogateescape``, never the caller's locale;
- state-changing tools (crontab, tmux, ssh-add, launchctl) and git-config writes are refused
  before a backend sees the call (``GatewayRefusal``); only the typed ``crontab_*`` calls may
  run ``crontab``, with a fixed argv. The refusal scanner is a best-effort guard against
  accidents, not a sandbox: indirection (``c=cron; ${c}tab``, ``python -c``, a script that runs
  tmux) is not caught, and nothing here claims completeness.

Failures that are not a child's own exit status come back typed (``Outcome``), never as
exceptions: a timeout, a cancellation, an output over the cap, a missing program. Programming
errors (a bad argv, a refused tool, an invalid limit) raise ``GatewayRefusal``. Callers on paths
that carry user configuration (hooks, argv built from config) must catch it and turn it into a
logged failure of that object (``hooks.run_hook`` does). Async hooks run on worker threads of
``hooks.OutboxDeliverer``, supervised by their timeout.

The library installs no signal handlers. A SIGTERM or SIGHUP to the parent orphans captured
children (``finally`` cleanup does not run on the default action); the CLI entry installs
handlers (``cli._sigterm``, ``cli._sighup``) that unwind the stack, so the gateway's cleanup
kills in-flight groups.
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
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

MAX_STDOUT = 32 * 1024 * 1024  # child stdout cap (interface: Timeouts and leases)
MAX_STDERR = 1024 * 1024  # stderr is diagnostic only; the excess is dropped
_CHUNK = 64 * 1024
_TICK = 0.05  # seconds between checks of the leader, the deadline and the cancel event
_EXIT_GRACE = 1.0  # seconds to drain pipes after the leader exited (survivors may hold them)
MAX_TIMEOUT = 86400.0  # the longest timeout a call may ask for
_REAP_WAIT = 10.0  # seconds to wait for a killed leader to be reaped
# A ``graceful`` call is first sent SIGTERM (to the leader only) and gets this long to end before
# its group is killed: pr-comment forwards the signal to forgectl, waits for it (up to its own 5 s
# between SIGTERM and SIGKILL) and exits 12 ``outcome_unknown`` (pr-comment v0.39.1, Process
# control and Signals).
TERM_GRACE = 10.0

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
TIMEOUT_VERSION = 30.0  # ``--version`` of review-run and pr-comment (the preflight)
MAX_STDOUT_VERSION = 4096  # a version line is short; more is hostile or broken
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
_LAUNCH_ENV_UPPER = frozenset(n.upper() for n in LAUNCH_ENV_NAMES)

STATE_CHANGING_TOOLS = frozenset({"crontab", "tmux", "ssh-add", "launchctl"})

# Programs that run another program given as a later argument. Their later argv tokens are all
# scanned for a refused tool name (conservative: a file named ``crontab`` after ``nohup`` is
# refused too).
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_WRAPPERS = frozenset(
    {"env", "nohup", "sudo", "doas", "command", "xargs", "exec", "time", "timeout", "nice",
     "setsid", "stdbuf", "busybox", "watch", "script", "flock", "ionice", "chroot", "strace",
     "ltrace", "gdb", "ssh", "find", "parallel", "at", "batch", "taskset", "chrt", "nsenter",
     "unshare", "systemd-run", "su", "uv", "npx", "eval", "builtin", "trap", "caffeinate",
     "arch", "runuser", "fakeroot", "setpriv", "pkexec", "bwrap", "numactl", "unbuffer"}
    | _SHELLS
)  # fmt: skip
# A backslash-newline pair joins two lines, unless the backslash is itself escaped (an even run
# of backslashes before the newline is literal backslashes, and the newline ends the command).
_CONTINUATION = re.compile(r"(?<!\\)((?:\\\\)*)\\\r?\n")
# A command word that is a whole variable or parameter expansion (``$c``, ``${C:-crontab}``).
_WHOLE_EXPANSION = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^}]*\}|[0-9@*#?$!-])\Z")
_SHELL_META = re.compile(r"[\s;&|()`$<>]")  # a token with these is scanned as a shell string
_SEP_CHARS = frozenset(";&|()")
_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "time", "coproc"}
)
_GLUED_REDIRECT = re.compile(r"\d*[<>]&?\d*-?\Z")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PASS_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")  # the config schema's pattern

# Variables that change what a child executes or loads (case-insensitive, ASCII only). Neither
# ``run(env=)`` nor ``jobs.pass_env`` may name them. GIT_ASKPASS, SSH_ASKPASS and credential
# names stay allowed. These two tuples are the one list: the regex is built from them and
# docs/interface.md (``jobs.pass_env``) is tested against them.
BLOCKED_ENV_PREFIXES = (
    "GIT_CONFIG", "LD_", "DYLD_", "PYTHON", "BASH_FUNC_", "MALLOC_", "OPENSSL_", "DOTNET_",
    "GIT_TRACE",
)  # fmt: skip
BLOCKED_ENV_EXACT = (
    "BASH_ENV", "ENV", "IFS", "SHELLOPTS", "PS4", "PROMPT_COMMAND", "NODE_OPTIONS", "PERL5OPT",
    "PERL5LIB", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH", "GIT_PROXY_COMMAND", "GIT_DIR", "GIT_WORK_TREE", "GCONV_PATH", "NLSPATH",
    "LOCPATH", "NODE_PATH", "GLIBC_TUNABLES", "PERL5DB", "PERLLIB", "RUBYGEMS_GEMDEPS",
    "CLASSPATH", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "BASH_XTRACEFD", "GIT_EXTERNAL_DIFF",
    "GIT_PAGER", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_TEMPLATE_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR",
    "SSLKEYLOGFILE",
)  # fmt: skip
_BLOCKED_ENV = re.compile(
    "(?:"
    + "|".join(re.escape(p) for p in BLOCKED_ENV_PREFIXES)
    + "|(?:"
    + "|".join(re.escape(n) for n in BLOCKED_ENV_EXACT)
    + r")\Z)",
    re.IGNORECASE | re.ASCII,
)

_ECHO_MAX = 64


def _echo(name: object) -> str:
    """``name`` for a message: ASCII-escaped (no control, bidi or surrogate characters), bounded."""
    text = ascii(name)
    return text if len(text) <= _ECHO_MAX else text[:_ECHO_MAX] + "..."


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
_GIT_CONFIG_READ_SUBCOMMANDS = frozenset({"get", "list"})  # git 2.46+
# Config that makes git run a program (besides every ``alias.*`` and any value holding ``!``).
_GIT_EXEC_KEYS = frozenset(
    {"core.sshcommand", "core.pager", "core.editor", "core.fsmonitor", "core.hookspath"}
)


class GatewayRefusal(ValueError):
    """The call is refused by the gateway's rules (a programming error, never a runtime result).

    Callers on paths that carry user configuration (hooks, argv built from config) must catch it
    and report a failure of that object; it is never a result of the child.
    """


class Outcome(enum.StrEnum):
    EXITED = "exited"  # the child ran and exited (any code; see Result.returncode)
    TIMEOUT = "timeout"  # killed with its process group at the deadline
    CANCELLED = "cancelled"  # the call's cancel event was set; killed with its group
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
    graceful: bool = False  # a timeout or cancel sends SIGTERM to the leader before the group kill
    cancel: threading.Event | None = field(default=None, compare=False, repr=False)


Backend = Callable[[Call], Result]


@dataclass(frozen=True)
class Launch:
    """Restricted environment and working directory of the launch child (review-run run)."""

    cwd: str | os.PathLike[str]
    pass_env: Sequence[str] = field(default_factory=tuple)


# --- validation -------------------------------------------------------------------------


def _basename(word: str) -> str:
    return Path(word).name.lower()


def _check_text(text: str, what: str) -> None:
    """Refuse text the OS layer cannot encode (a lone surrogate outside surrogateescape)."""
    try:
        os.fsencode(text)
    except UnicodeEncodeError as exc:
        raise GatewayRefusal(f"{what} is not encodable: {exc.reason}") from exc


def _refuse_tool(name: str) -> GatewayRefusal:
    return GatewayRefusal(f"refused: {name!r} changes state outside review-watch")


def _dangerous_git_config(pair: str) -> bool:
    key = pair.split("=", 1)[0].lower()
    return key.startswith("alias.") or key in _GIT_EXEC_KEYS or "!" in pair


def _git_subcommand(argv: Sequence[str]) -> tuple[str, int] | None:
    i = 1
    while i < len(argv):
        word = argv[i]
        if not word.startswith("-"):
            return word, i
        i += 2 if word in _GIT_VALUE_OPTIONS else 1
    return None


def _git_runs_programs(argv: Sequence[str]) -> bool:
    """``-c`` / ``--config-env`` options before the subcommand that make git run a program."""
    i = 1
    while i < len(argv):
        word = argv[i]
        if not word.startswith("-"):
            return False
        if word in {"-c", "--config-env"} and i + 1 < len(argv):
            if _dangerous_git_config(argv[i + 1]):
                return True
        elif word.startswith("--config-env=") and _dangerous_git_config(word.split("=", 1)[1]):
            return True
        i += 2 if word in _GIT_VALUE_OPTIONS else 1
    return False


def _is_git_write_flag(token: str) -> bool:
    if token in _GIT_CONFIG_WRITES:
        return True
    name = token.split("=", 1)[0]
    if not name.startswith("--") or len(name) < 3:
        return False
    # git accepts unambiguous abbreviations (``--uns`` is ``--unset``): refuse any prefix.
    return any(w.startswith(name) for w in _GIT_CONFIG_WRITES if w.startswith("--"))


def _refused_git_config(argv: Sequence[str]) -> bool:
    """Default-deny for ``git config``.

    Allowed: a read flag (``--get``, ``--list``, ...) or ``get`` / ``list`` directly after
    ``config``, and no write flag or abbreviation of one. ``git config <key>`` without a read
    flag is refused (it can be read or write by version), as is every ``set`` / ``unset`` form.
    """
    found = _git_subcommand(argv)
    if found is None or found[0] != "config":
        return False
    rest = list(argv[found[1] + 1 :])
    if any(_is_git_write_flag(t) for t in rest):
        return True
    if rest and rest[0] in _GIT_CONFIG_READ_SUBCOMMANDS:
        return False
    return not (set(rest) & _GIT_CONFIG_READS)


def _check_git(argv: Sequence[str]) -> None:
    if _git_runs_programs(argv):
        raise GatewayRefusal("refused: git config that runs programs (alias, pager, hooks, ...)")
    if _refused_git_config(argv):
        raise GatewayRefusal("refused: git config writes are never made by review-watch")


def _shell_words(text: str) -> list[str]:
    text = _CONTINUATION.sub(r"\1", text).replace("\n", " ; ").replace("`", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:  # unbalanced quotes: fall back to a plain split
        return re.sub(r"([;&|()])", r" \1 ", text).split()


def _substitution_bodies(text: str) -> Iterator[str]:
    """Bodies of ``$(...)`` and backticks, wherever they sit (also inside double quotes)."""
    for match in re.finditer(r"\$\(", text):
        depth, end = 1, len(text)
        for index in range(match.end(), len(text)):
            depth += (text[index] == "(") - (text[index] == ")")
            if depth == 0:
                end = index
                break
        yield text[match.end() : end]
    parts = text.split("`")
    yield from parts[1::2]


def _refuse_indirect(word: str) -> None:
    """Refuse a command word the shell would only resolve at run time.

    ``$'crontab'`` and ``$"tmux"`` reach this scan as ``$crontab`` (the quotes are gone), a whole
    expansion (``$c``, ``${C:-crontab}``) hides the name; ``$HOME/bin/tool`` names a path and
    passes.
    """
    if len(word) > 1 and word[0] == "$" and word[1] != "(":
        if _WHOLE_EXPANSION.match(word) or "/" not in word:
            raise GatewayRefusal(f"refused: command word {_echo(word)} is only known at run time")


def _scan_command(words: Sequence[str]) -> None:
    i = 0
    while i < len(words):
        word = words[i]
        if word == "time":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1  # ``time -p``
        elif word in _KEYWORDS or _ASSIGNMENT.match(word):
            i += 1
        elif word.isdigit() and i + 1 < len(words) and words[i + 1][:1] in {"<", ">"}:
            i += 1  # the fd number of ``2>file``
        elif set(word) <= set("<>&") and ("<" in word or ">" in word):
            i += 2  # a redirection and its target
        elif _GLUED_REDIRECT.match(word):
            i += 1  # ``2>&1``: the target is part of the word
        else:
            break
    rest = list(words[i:])
    if not rest:
        return
    rest[0] = rest[0].lstrip("{!")
    _refuse_indirect(rest[0])
    base = _basename(rest[0])
    if base in STATE_CHANGING_TOOLS:
        raise _refuse_tool(base)
    if base == "git":
        _check_git(rest)
    elif base in _WRAPPERS:
        _scan_tail(rest[1:])


def _scan_shell_string(text: str) -> None:
    """Refuse a state-changing tool in command position of a shell string.

    Command position is the first word of the string or of a simple command after ``;``, ``&&``,
    ``||``, ``|``, ``&``, parentheses, braces, ``!``, a newline, a backtick or ``$(``; leading
    ``VAR=x`` assignments, redirections and keywords are skipped. ``echo tmux is nice`` and
    ``git log -- crontab`` pass. Best effort: expansion tricks are not followed.
    """
    text = _CONTINUATION.sub(r"\1", text)
    for body in _substitution_bodies(text):
        _scan_shell_string(body)
    command: list[str] = []
    for word in [*_shell_words(text), ";"]:
        if word and set(word) <= _SEP_CHARS:
            _scan_command(command)
            command = []
        else:
            command.append(word)


def _scan_tail(tokens: Sequence[str]) -> None:
    """Scan argv tokens after a wrapper: plain tokens by name, shell-looking ones by position."""
    for i, token in enumerate(tokens):
        if _SHELL_META.search(token):
            _scan_shell_string(token)
            continue
        base = _basename(token)
        if base in STATE_CHANGING_TOOLS:
            raise _refuse_tool(base)
        if base == "git":
            _check_git(tokens[i:])


def check_argv(argv: Sequence[str], *, allow: frozenset[str] = frozenset()) -> tuple[str, ...]:
    """Validate ``argv`` and apply the refusal rules; return it as a tuple.

    ``allow`` names state-changing tools the caller may run (only the typed crontab calls).

    The scanner is a best-effort guard against accidents, not a sandbox. It refuses ``crontab``,
    ``tmux``, ``ssh-add`` and ``launchctl`` as the program, anywhere in the argv of a wrapper
    (``env``, ``nohup``, ``timeout``, ``xargs``, ``ssh``, ...), and in command position of any
    shell string (``sh -c``, ``ssh host '...'``); and git config writes and program-running
    config (see ``_refused_git_config``). Indirection (``c=cron; ${c}tab``, ``python -c``, a
    script that runs tmux) is not caught.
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
    for item in items:
        _check_text(item, "argv")
    head = _basename(items[0])
    if head in STATE_CHANGING_TOOLS and head not in allow:
        raise _refuse_tool(head)
    if head == "git":
        _check_git(items)
    elif head in _WRAPPERS:
        _scan_tail(items[1:])
    return items


def _check_timeout(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise GatewayRefusal("timeout must be a number of seconds")
    if not math.isfinite(timeout) or timeout <= 0:
        raise GatewayRefusal("timeout must be finite and positive")
    if timeout > MAX_TIMEOUT:
        raise GatewayRefusal(f"timeout may not exceed {MAX_TIMEOUT:.0f} seconds")
    return float(timeout)


def _check_max_stdout(max_stdout: int) -> int:
    if isinstance(max_stdout, bool) or not isinstance(max_stdout, int):
        raise GatewayRefusal("max_stdout must be an integer")
    if max_stdout <= 0:
        raise GatewayRefusal("max_stdout must be positive")
    return max_stdout


def _check_cwd(cwd: str | os.PathLike[str] | None) -> str | None:
    """An absolute path without NUL. Whether it exists is the spawn's to find out."""
    if cwd is None:
        return None
    try:
        path = os.fspath(cwd)
    except TypeError as exc:
        raise GatewayRefusal("the working directory must be a path") from exc
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        raise GatewayRefusal("the working directory must be an absolute path")
    _check_text(path, "the working directory")
    return path


def pass_env_refusal(name: object) -> str | None:
    """Why ``name`` may not be in ``jobs.pass_env``, or ``None`` when it may.

    The one rule for the gateway's ``launch_env`` and for config validation: a valid variable
    name (at most 128 characters), not on the blocklist (matched case-insensitively), and not
    one of ``LAUNCH_ENV_NAMES`` (already passed; matched case-insensitively too).
    """
    if not isinstance(name, str) or not _PASS_ENV_NAME.fullmatch(name):
        return "is not a valid environment variable name"
    if _BLOCKED_ENV.match(name):
        return "may not be passed to a child"
    if name.upper() in _LAUNCH_ENV_UPPER:
        return "is always passed to the child (the launch environment)"
    return None


def _check_env_name(name: object, what: str) -> str:
    if not isinstance(name, str) or not _ENV_NAME.match(name):
        raise GatewayRefusal(f"{what} name {_echo(name)} is not a valid variable name")
    if _BLOCKED_ENV.match(name):
        raise GatewayRefusal(f"{what} name {_echo(name)} may not be passed to a child")
    return name


def _check_env(env: Mapping[str, str]) -> dict[str, str]:
    checked: dict[str, str] = {}
    for name, value in env.items():
        _check_env_name(name, "env")
        if not isinstance(value, str) or "\0" in value:
            raise GatewayRefusal(f"env value of {_echo(name)} must be a string without NUL")
        _check_text(value, f"env value of {_echo(name)}")
        checked[name] = value
    return checked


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
    """Only ``LAUNCH_ENV_NAMES`` and ``pass_env`` names, each when set in this process.

    ``pass_env`` names may not be in the blocklist (loader, interpreter and shell-startup
    variables, git config and exec variables) nor one of ``LAUNCH_ENV_NAMES`` (already passed).
    The match is case-insensitive.
    """
    names: list[str] = list(LAUNCH_ENV_NAMES)
    for name in pass_env:
        reason = pass_env_refusal(name)
        if reason:
            raise GatewayRefusal(f"pass_env name {_echo(name)} {reason}")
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


def _terminate_then_kill(proc: subprocess.Popen[bytes]) -> None:
    """SIGTERM to the leader only, a bounded wait for it to end by itself, then the group kill.

    For a tool that forwards the signal to its own child and reports (pr-comment): a SIGKILL
    would leave that child, which may be in the middle of a write, running on its own.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=TERM_GRACE)
    if proc.returncode is None:
        _kill_group(proc)


def _reap(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_REAP_WAIT)


_Drained = tuple[bytearray, bytearray, bool, Outcome | None]


def _communicate(proc: subprocess.Popen[bytes], call: Call, deadline: float | None) -> _Drained:
    """Feed stdin and drain stdout and stderr; enforce deadline, cancel event and cap.

    The leader's exit ends the call: pipes still open then (a survivor holds them) are drained
    for ``_EXIT_GRACE`` seconds and left. The leader is polled every ``_TICK`` seconds.
    """
    out, err = bytearray(), bytearray()
    err_truncated = False
    sel = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    view = memoryview(call.stdin or b"")
    sent = 0
    stdin_registered = False
    if proc.stdin is not None:
        if view:
            os.set_blocking(proc.stdin.fileno(), False)
            sel.register(proc.stdin, selectors.EVENT_WRITE, "in")
            stdin_registered = True
        else:
            proc.stdin.close()
    exited_at: float | None = None
    try:
        while True:
            now = time.monotonic()
            if proc.returncode is None:
                if call.cancel is not None and call.cancel.is_set():
                    return out, err, err_truncated, Outcome.CANCELLED
                if deadline is not None and now >= deadline:
                    return out, err, err_truncated, Outcome.TIMEOUT
            else:
                if exited_at is None:
                    exited_at = now
                    if stdin_registered:
                        sel.unregister(proc.stdin)  # type: ignore[arg-type]
                        stdin_registered = False
                if not sel.get_map() or now - exited_at >= _EXIT_GRACE:
                    return out, err, err_truncated, None
            tick = _TICK if deadline is None else min(_TICK, max(deadline - now, 0.001))
            if not sel.get_map():  # pipes done, leader still running
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=tick)
                continue
            for key, _ in sel.select(tick):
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
                        stdin_registered = False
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
            if proc.returncode is None:
                proc.poll()
    finally:
        sel.close()


def _decode(data: bytes | bytearray) -> str:
    return bytes(data).decode("utf-8", "surrogateescape")


def resolve_program(word: str, env: Mapping[str, str] | None = None) -> str | None:
    """The absolute path ``word`` runs as, or None when it does not resolve.

    One rule everywhere a program is looked up without running it: a word with a ``/`` must be an
    existing executable file (a relative one is resolved against the process's working directory,
    as a spawn does); a bare name is looked up on ``PATH`` of ``env`` (default: this process's)
    with :func:`shutil.which`. Nothing is run and nothing changes.
    """
    if not isinstance(word, str) or not word or "\0" in word:
        return None
    if "/" in word:
        path = os.path.abspath(word)
        return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
    source = os.environ if env is None else env
    return shutil.which(word, path=source.get("PATH", os.defpath))


def _resolves(call: Call) -> bool:
    """Whether ``argv[0]`` names an existing file, or a name found on the child's PATH."""
    program = call.argv[0]
    if "/" in program:
        return os.path.exists(os.path.join(call.cwd or ".", program))
    path = os.pathsep.join(os.get_exec_path(dict(call.env)))
    return shutil.which(program, path=path) is not None


def _spawn_failure(call: Call, exc: OSError) -> Result:
    # A FileNotFoundError can also name a missing shebang interpreter or working directory.
    missing = isinstance(exc, FileNotFoundError) and not _resolves(call)
    if missing and call.cwd is not None and not os.path.isdir(call.cwd):
        missing = False
    return Result(
        call.argv,
        Outcome.NOT_FOUND if missing else Outcome.SPAWN_FAILED,
        None,
        detail=f"{type(exc).__name__}: {exc.strerror or exc}",
    )


def _execute_captured(call: Call) -> Result:
    if call.cancel is not None and call.cancel.is_set():
        return Result(call.argv, Outcome.CANCELLED, None)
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
        if proc.returncode is None:
            if call.graceful:
                _terminate_then_kill(proc)
            else:
                _kill_group(proc)
            _reap(proc)
        raise
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
    if failure is not None and proc.returncode is None:
        if call.graceful:
            _terminate_then_kill(proc)
        else:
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
    # A no-op handler (not SIG_IGN) keeps the parent alive on Ctrl-C while the editor, which
    # gets the default disposition back at exec, handles the same SIGINT itself.
    try:
        previous = signal.signal(signal.SIGINT, lambda *_: None)
    except ValueError:  # not the main thread: no handler can be installed
        previous = None
    try:
        try:
            # With a piped stdout (a --json envelope) the editor's output goes to stderr instead.
            proc = _popen(
                list(call.argv),
                env=dict(call.env),
                cwd=call.cwd,
                shell=False,
                stdout=None if os.isatty(1) else 2,
            )
        except OSError as exc:
            return _spawn_failure(call, exc)
        proc.wait()
        return Result(call.argv, Outcome.EXITED, proc.returncode)
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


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
    cancel: threading.Event | None = None,
    graceful: bool = False,
) -> Result:
    items = check_argv(argv, allow=allow)
    if timeout is None and not interactive:
        raise GatewayRefusal("every captured call needs a timeout")
    return _backend(
        Call(
            argv=items,
            env=dict(inherited_env() if env is None else env),
            stdin=_encode_stdin(stdin),
            timeout=_check_timeout(timeout),
            cwd=_check_cwd(cwd),
            max_stdout=_check_max_stdout(max_stdout),
            interactive=interactive,
            graceful=graceful,
            cancel=cancel,
        )
    )


def run(
    argv: Sequence[str],
    *,
    timeout: float,
    stdin: str | bytes | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_stdout: int = MAX_STDOUT,
    cancel: threading.Event | None = None,
) -> Result:
    """Run ``argv`` with the caller's environment, capturing text output.

    No shell, own process group, stdout capped, UTF-8 ``surrogateescape`` decoding. ``timeout``
    (seconds, at most 86400) is required. ``env`` is merged over the inherited environment (names
    are validated like ``jobs.pass_env``). ``cancel``: setting the event kills the group and
    returns ``Outcome.CANCELLED``. Prefer the typed calls below; this is the generic seam (hooks
    use it).
    """
    merged = None if env is None else {**inherited_env(), **_check_env(env)}
    return _call(
        argv, stdin=stdin, timeout=timeout, env=merged, cwd=cwd, max_stdout=max_stdout,
        cancel=cancel,
    )  # fmt: skip


# --- typed calls ------------------------------------------------------------------------


def _tool(
    cmd: Sequence[str],
    args: Sequence[str],
    timeout: float,
    *,
    stdin: str | bytes | None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    max_stdout: int = MAX_STDOUT,
    cancel: threading.Event | None = None,
    graceful: bool = False,
) -> Result:
    if not cmd:
        raise GatewayRefusal("tool command is empty")
    if isinstance(args, (str, bytes)):
        raise GatewayRefusal("args must be a list of strings")
    return _call(
        [*cmd, *args], stdin=stdin, timeout=timeout, env=env, cwd=cwd, max_stdout=max_stdout,
        cancel=cancel, graceful=graceful,
    )  # fmt: skip


def _word(args: Sequence[str], index: int = 0) -> str:
    return args[index] if len(args) > index else ""


def forgectl(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    cwd: str | os.PathLike[str] | None = None,
    cancel: threading.Event | None = None,
    timeout: float | None = None,
) -> Result:
    """Run forgectl (reads only), 120 s. ``timeout`` asks for less (never more): the readiness
    check spends one budget over many calls."""
    if timeout is None:
        timeout = TIMEOUT_FORGECTL
    elif (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 0 < timeout <= TIMEOUT_FORGECTL
    ):
        raise GatewayRefusal(f"forgectl timeout must be above 0 and at most {TIMEOUT_FORGECTL} s")
    return _tool(cmd, args, timeout, stdin=stdin, cwd=cwd, cancel=cancel)


def forgectl_version(
    cmd: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    cancel: threading.Event | None = None,
) -> Result:
    """``forgectl --version``, bounded (30 s, 4 KiB of stdout): the route of ``validate``. The
    poll preflight keeps the generic call (120 s, 32 MiB)."""
    return _version(cmd, cwd=cwd, cancel=cancel)


def review_run(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    launch: Launch | None = None,
    cwd: str | os.PathLike[str] | None = None,
    cancel: threading.Event | None = None,
) -> Result:
    """Run review-run: list, show, cancel 300 s; run --no-wait 30 min; resume --no-wait 300 s.

    ``run`` and ``resume`` must carry ``--no-wait`` (nothing waits on a review). ``launch`` gives
    the restricted-environment launch child (its own ``cwd``); only ``run --no-wait`` may use it,
    and ``cwd`` may not be given with it.
    """
    if list(args) == ["--version"]:
        return _version(cmd, cwd=cwd, cancel=cancel)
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
        return _tool(cmd, args, timeout, stdin=stdin, cwd=cwd, cancel=cancel)
    if sub != "run":
        raise GatewayRefusal("only review-run run --no-wait takes a launch environment")
    if cwd is not None:
        raise GatewayRefusal("a launch environment brings its own working directory")
    return _tool(
        cmd, args, timeout, stdin=stdin, env=launch_env(launch.pass_env),
        cwd=_launch_cwd(launch), cancel=cancel,
    )  # fmt: skip


def _launch_cwd(launch: Launch) -> str:
    cwd = _check_cwd(launch.cwd)
    assert cwd is not None
    return cwd


def pr_comment(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    cwd: str | os.PathLike[str] | None = None,
    cancel: threading.Event | None = None,
    graceful: bool = False,
) -> Result:
    """Run pr-comment: draft check 300 s, review and approve 600 s, ``--version`` 30 s.
    ``graceful``: a timeout or cancel sends SIGTERM to pr-comment first and kills its group only
    after ``TERM_GRACE`` seconds (the default kills at once)."""
    if list(args) == ["--version"]:
        return _version(cmd, cwd=cwd, cancel=cancel)
    if _word(args) == "draft" and _word(args, 1) == "check":
        timeout = TIMEOUT_PR_COMMENT_CHECK
    elif _word(args) in ("review", "approve"):
        timeout = TIMEOUT_PR_COMMENT_REVIEW
    else:
        raise GatewayRefusal(
            "pr-comment: only 'draft check', 'review' and 'approve' have a fixed timeout"
        )
    return _tool(cmd, args, timeout, stdin=stdin, cwd=cwd, cancel=cancel, graceful=graceful)


def _version(
    cmd: Sequence[str], *, cwd: str | os.PathLike[str] | None, cancel: threading.Event | None
) -> Result:
    """``<tool> --version``: read-only, short, stdout capped at a few KiB (the probe of the
    launch preflight); the cap kills a tool that streams without end."""
    return _tool(
        cmd, ["--version"], TIMEOUT_VERSION, stdin=None, cwd=cwd, max_stdout=MAX_STDOUT_VERSION,
        cancel=cancel,
    )  # fmt: skip


def _timeout_arg(args: Sequence[str]) -> str | None:
    """The value of ``--timeout`` / ``--timeout=N`` in ``args`` ("" when it has no value)."""
    for i, arg in enumerate(args):
        if arg == "--timeout":
            return args[i + 1] if i + 1 < len(args) else ""
        if arg.startswith("--timeout="):
            return arg.split("=", 1)[1]
    return None


def gatectl(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    gate_timeout: float | None = None,
    stdin: str | bytes | None = None,
    cwd: str | os.PathLike[str] | None = None,
    cancel: threading.Event | None = None,
) -> Result:
    """Run gatectl: check waits ``gate_timeout`` (seconds) plus 30 s; outcome, stats 60 s.

    A ``--timeout`` in a ``check``'s args must equal ``gate_timeout`` rounded up to whole seconds.
    """
    sub = _word(args)
    if sub == "check":
        if (
            gate_timeout is None
            or isinstance(gate_timeout, bool)
            or not (math.isfinite(gate_timeout) and 0 < gate_timeout <= 600)
        ):
            raise GatewayRefusal("gatectl check needs gate_timeout in (0, 600] seconds")
        given = _timeout_arg(args)
        if given is not None:
            try:
                same = math.ceil(float(given)) == math.ceil(gate_timeout)
            except (ValueError, OverflowError):
                same = False
            if not same:
                raise GatewayRefusal("gatectl --timeout must match gate_timeout (whole seconds)")
        timeout = gate_timeout + TIMEOUT_GATECTL_MARGIN
    elif sub in {"outcome", "stats"}:
        timeout = TIMEOUT_GATECTL_OTHER
    else:
        raise GatewayRefusal(f"gatectl {sub!r} has no fixed timeout")
    return _tool(cmd, args, timeout, stdin=stdin, cwd=cwd, cancel=cancel)


def jobsctl(
    cmd: Sequence[str],
    args: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    cwd: str | os.PathLike[str] | None = None,
    cancel: threading.Event | None = None,
) -> Result:
    """Run jobsctl, 60 s."""
    return _tool(cmd, args, TIMEOUT_JOBSCTL, stdin=stdin, cwd=cwd, cancel=cancel)


def editor(words: Sequence[str], path: str | os.PathLike[str]) -> Result:
    """Run the user's editor on ``path`` in the foreground, on the caller's terminal.

    ``words`` is ``$VISUAL`` or ``$EDITOR`` already split with ``shlex``. No capture, no timeout,
    no new session (the editor must keep the controlling terminal). ``path`` must be absolute so
    it can never read as an option. SIGINT is absorbed by the parent while the editor runs (the
    editor gets the same signal from the terminal); the editor's exit status is returned.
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
