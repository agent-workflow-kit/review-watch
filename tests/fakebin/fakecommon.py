"""Runtime shared by the fake tool programs (stdlib only; runs under ``python -I``).

A fake program is started by a generated shim as
``python -I fake_<tool>.py <state_dir> <argv...>``. This module gives it the convention:

- ``<state_dir>/scenario.json`` is the scenario the test chose (read on every call);
- ``<state_dir>/calls.jsonl`` is the append-only record of invocations (argv, env subset, cwd,
  pid, stdin), one JSON line per call, written before any behavior runs;
- signals end the process as the real tools do (``128 + N``, no output) once the handlers are
  installed, which happens before the call is recorded;
- faults (``scenario["faults"]``) select a behavior by command, host, pr and call number.

Nothing here touches the network, the real home or any path outside ``state_dir``.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from typing import Any

# Environment names recorded for assertions: locations and locale only, never credentials.
RECORDED_ENV = (
    "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR", "TMUX_TMPDIR", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR", "GNUPGHOME",
    "LANG", "LC_ALL", "PATH", "TZ",
)  # fmt: skip
RECORDED_ENV_PREFIXES: tuple[str, ...] = ()
_SECRET_MARKS = ("TOKEN", "SECRET", "PASSWORD", "KEY", "CREDENTIAL")

MAX_HANG_SECONDS = 120.0  # a hung fake always ends, even if its test forgets to kill it


def _die_on_signal(signum: int, _frame: object) -> None:
    os._exit(128 + signum)


def install_signal_handlers() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _die_on_signal)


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
    return {n: v for n, v in sorted(found.items()) if not any(m in n.upper() for m in _SECRET_MARKS)}


class FakeRun:
    """One invocation of a fake program."""

    def __init__(self, tool: str, state_dir: str, argv: list[str]) -> None:
        install_signal_handlers()
        self.tool = tool
        self.state_dir = state_dir
        self.argv = [tool, *argv]
        self.scenario: dict[str, Any] = self._load()
        self.seq = 0

    def _load(self) -> dict[str, Any]:
        try:
            with open(os.path.join(self.state_dir, "scenario.json"), encoding="utf-8") as f:
                loaded = json.load(f)
        except FileNotFoundError:
            return {}
        return loaded if isinstance(loaded, dict) else {}

    @property
    def calls_path(self) -> str:
        return os.path.join(self.state_dir, "calls.jsonl")

    def previous_calls(self) -> list[dict[str, Any]]:
        try:
            with open(self.calls_path, encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    def record(self, stdin: str | None = None, **extra: Any) -> None:
        """Append this call to the record (one ``O_APPEND`` write, so calls never interleave)."""
        self.seq = len(self.previous_calls()) + 1
        line = {
            "seq": self.seq,
            "argv": self.argv,
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "env": recorded_env(dict(os.environ), tuple(self.scenario.get("record_env", ()))),
            "stdin": stdin,
            **extra,
        }
        data = (json.dumps(line, ensure_ascii=True) + "\n").encode("ascii")
        fd = os.open(self.calls_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def matching_fault(self, **facts: Any) -> dict[str, Any] | None:
        """The first scenario fault whose ``when`` matches ``facts`` and this call's number.

        ``nth`` counts this call among earlier recorded calls that match the same facts (this
        call is already recorded, so the first matching call is number 1).
        """
        previous = self.previous_calls()
        for fault in self.scenario.get("faults", ()):
            when = fault.get("when", {})
            keys = {k: v for k, v in when.items() if k != "nth"}
            if any(facts.get(k) != v for k, v in keys.items()):
                continue
            nth = when.get("nth")
            if nth is not None:
                number = sum(
                    1 for c in previous if all(c.get(k) == v for k, v in keys.items())
                )
                if number not in (nth if isinstance(nth, list) else [nth]):
                    continue
            return fault
        return None

    def hang(self) -> None:
        """Block until a signal ends the process (bounded, so a leaked fake still ends)."""
        deadline = time.monotonic() + MAX_HANG_SECONDS
        while time.monotonic() < deadline:
            time.sleep(0.05)
        os._exit(124)


def run_raw(raw: dict[str, Any]) -> int:
    """A scripted off-contract answer: ``{"stdout": str, "stderr": str, "exit": int}``."""
    write_text(sys.stdout, raw.get("stdout", ""))
    write_text(sys.stderr, raw.get("stderr", ""))
    return int(raw.get("exit", 0))
