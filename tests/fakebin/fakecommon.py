"""Runtime shared by the fake tool programs (stdlib only; runs under ``python -I``).

A fake program is started by a generated shim as
``python -I fake_<tool>.py <state_dir> <argv...>``. This module gives it the convention:

- ``<state_dir>/scenario.json`` is the scenario the test chose (read on every call);
- ``<state_dir>/calls.jsonl`` is the append-only record of invocations (argv, env subset, cwd,
  pid, stdin), one JSON line per call, written before any behavior runs;
- signals end the process as the real tools do (``128 + N``, no output) once the handlers are
  installed, which happens before the call is recorded;
- faults (``scenario["faults"]``) select a behavior by command, host, pr and call number;
- a fake that reads stdin must record it: ``record(stdin=<text read>)``, so tests can assert on
  what the code under test piped in (untrusted text travels on stdin, never in argv).

Concurrent invocations are safe: the call number, the append and the ``nth`` count happen under an
``flock`` on ``<state_dir>/calls.lock``.

Nothing here touches the network, the real home or any path outside ``state_dir``.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import signal
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

# Environment names recorded for assertions: locations and locale only, never credentials.
RECORDED_ENV = (
    "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR", "TMUX_TMPDIR", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR", "GNUPGHOME",
    "LANG", "LC_ALL", "PATH", "TZ",
)  # fmt: skip
RECORDED_ENV_PREFIXES: tuple[str, ...] = ()
# A name holding any of these (case-insensitive) is a credential: never recorded, and shown as
# ``<redacted>`` where a fake prints its environment. The one tuple the fakes share.
SECRET_MARKS = (
    "TOKEN", "SECRET", "PASSWORD", "PASS", "KEY", "CREDENTIAL", "AUTH", "COOKIE", "SESSION",
    "PRIVATE", "CERT", "DSN", "URL", "SOCK",
)  # fmt: skip


def is_secret_name(name: str) -> bool:
    upper = name.upper()
    return any(mark in upper for mark in SECRET_MARKS)


MAX_HANG_SECONDS = 120.0  # a hung fake always ends, even if its test forgets to kill it


# A fake may take over what a signal does (a command that records the cancellation first, a tool
# that dies by the default disposition): the hook runs first and may end the process itself;
# otherwise the process ends with ``128 + N``.
_SIGNAL_HOOK: Callable[[int], None] | None = None


def set_signal_hook(hook: Callable[[int], None] | None) -> None:
    global _SIGNAL_HOOK
    _SIGNAL_HOOK = hook


def _die_on_signal(signum: int, _frame: object) -> None:
    if _SIGNAL_HOOK is not None:
        _SIGNAL_HOOK(signum)
    os._exit(128 + signum)


def die_by_default_disposition(signum: int) -> None:
    """End the process as if the signal had no handler (the shell sees ``-N`` from a pipe
    reader: ``returncode == -N``)."""
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    time.sleep(5)  # the signal is delivered at once; never fall through
    os._exit(128 + signum)


def install_signal_handlers() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _die_on_signal)


_NEGATIVE_NUMBER = re.compile(r"^-\d+$|^-\d*\.\d+$")


def option_like(token: str) -> bool:
    """argparse's test (``_parse_optional``) for a token that starts with ``-``: it is taken for an
    option, never for a value or a positional, unless it is a bare ``-``, looks like a negative
    number (the parser has no option that does) or contains a space."""
    return (
        len(token) > 1
        and token.startswith("-")
        and not _NEGATIVE_NUMBER.match(token)
        and " " not in token
    )


def write_bytes(stream: Any, data: bytes) -> None:
    try:
        stream.buffer.write(data)
        stream.buffer.flush()
    except (OSError, ValueError):
        pass  # a closed pipe never changes the exit code


def write_text(stream: Any, text: str) -> None:
    write_bytes(stream, text.encode("utf-8", "surrogateescape"))


def recorded_env(env: dict[str, str], extra: tuple[str, ...] = ()) -> dict[str, str]:
    names = (*RECORDED_ENV, *extra)
    found = {n: v for n, v in env.items() if n in names or n.startswith(RECORDED_ENV_PREFIXES)}
    return {n: v for n, v in sorted(found.items()) if not is_secret_name(n)}


class FakeRun:
    """One invocation of a fake program."""

    def __init__(self, tool: str, state_dir: str, argv: list[str]) -> None:
        install_signal_handlers()
        self.tool = tool
        self.state_dir = state_dir
        self.argv = [tool, *argv]
        self.scenario: dict[str, Any] = self._load()
        self.seq = 0
        self.stdin_seen: str | None = None  # what ``read_stdin`` read, for the call record

    def _load(self) -> dict[str, Any]:
        try:
            with open(os.path.join(self.state_dir, "scenario.json"), encoding="utf-8") as f:
                loaded = json.load(f)
        except FileNotFoundError:
            return {}
        if not isinstance(loaded, dict):
            raise ValueError("scenario.json must hold a JSON object")
        return loaded

    @property
    def calls_path(self) -> str:
        return os.path.join(self.state_dir, "calls.jsonl")

    def previous_calls(self) -> list[dict[str, Any]]:
        try:
            with open(self.calls_path, encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    @contextmanager
    def _locked(self) -> Iterator[None]:
        fd = os.open(os.path.join(self.state_dir, "calls.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the lock

    def record(self, stdin: str | None = None, **extra: Any) -> None:
        """Append this call to the record. The number and the append are one locked step, so
        concurrent calls get unique, contiguous numbers. A fake that reads stdin passes it here."""
        with self._locked():
            self.seq = len(self.previous_calls()) + 1
            line = {
                "seq": self.seq,
                "argv": self.argv,
                "cwd": os.getcwd(),
                "pid": os.getpid(),
                "env": recorded_env(dict(os.environ), tuple(self.scenario.get("record_env", ()))),
                "stdin": stdin if stdin is not None else self.stdin_seen,
                **extra,
            }
            data = (json.dumps(line, ensure_ascii=True) + "\n").encode("ascii")
            fd = os.open(self.calls_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)

    @contextmanager
    def state(self) -> Iterator[dict[str, Any]]:
        """The fake's own mutable state (``<state_dir>/state.json``), for fakes that must remember
        what an earlier call did (a created run or job). A read-modify-write under its own
        ``flock``: the dict is loaded on entry and saved on a normal exit, so a call that fails
        with an exception changes nothing. The scenario file stays the test's, never written."""
        fd = os.open(os.path.join(self.state_dir, "state.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            path = os.path.join(self.state_dir, "state.json")
            try:
                with open(path, encoding="utf-8") as f:
                    data: dict[str, Any] = json.load(f)
            except FileNotFoundError:
                data = {}
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) == before and os.path.exists(path):
                return  # a read changes nothing on disk
            tmp = path + ".tmp"
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(out, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)
        finally:
            os.close(fd)  # closing releases the lock

    def matching_fault(self, **facts: Any) -> dict[str, Any] | None:
        """The first scenario fault whose ``when`` matches ``facts`` and this call's number.

        ``nth`` counts this call among the recorded calls that match the same facts, up to and
        including this call's own line (the first matching call is number 1), so a call that
        started later never changes the number.
        """
        with self._locked():
            previous = [c for c in self.previous_calls() if not self.seq or c["seq"] <= self.seq]
        for fault in self.scenario.get("faults", ()):
            when = fault.get("when", {})
            keys = {k: v for k, v in when.items() if k != "nth"}
            if any(facts.get(k) != v for k, v in keys.items()):
                continue
            nth = when.get("nth")
            if nth is not None:
                number = sum(1 for c in previous if all(c.get(k) == v for k, v in keys.items()))
                if number not in (nth if isinstance(nth, list) else [nth]):
                    continue
            return fault
        return None

    def read_stdin(self, limit: int) -> bytes:
        """At most ``limit`` bytes of stdin (fewer at end of input), like ``stdin.buffer.read``,
        but bounded by the scenario's ``max_hang_seconds``: an open pipe nobody writes to or
        closes is a harness error (exit 99), never a hang. The text is kept for the call record
        (``record`` writes it) even when the caller then refuses it."""
        deadline = time.monotonic() + float(self.scenario.get("max_hang_seconds", MAX_HANG_SECONDS))
        try:
            fd = sys.stdin.fileno()
        except (AttributeError, ValueError, OSError):
            return b""
        data = b""
        while len(data) < limit:
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError("stdin was not closed within max_hang_seconds")
            ready, _, _ = select.select([fd], [], [], min(left, 0.2))
            if not ready:
                continue
            chunk = os.read(fd, min(65536, limit - len(data)))
            if not chunk:
                break
            data += chunk
        self.stdin_seen = data.decode("utf-8", "surrogateescape")
        return data

    def hang(self) -> None:
        """Block until a signal ends the process (bounded, so a leaked fake still ends: after
        ``MAX_HANG_SECONDS``, or the scenario's ``max_hang_seconds``)."""
        limit = float(self.scenario.get("max_hang_seconds", MAX_HANG_SECONDS))
        deadline = time.monotonic() + limit
        # Readiness marker: signal handlers are installed (FakeRun.__init__) and we are parked.
        with open(os.path.join(self.state_dir, "hang.ready"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        while time.monotonic() < deadline:
            time.sleep(0.05)
        os._exit(124)


def run_raw(raw: dict[str, Any]) -> int:
    """A scripted off-contract answer: ``{"stdout": str, "stderr": str, "exit": int}``."""
    write_text(sys.stdout, raw.get("stdout", ""))
    write_text(sys.stderr, raw.get("stderr", ""))
    return int(raw.get("exit", 0))
