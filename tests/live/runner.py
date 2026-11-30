"""Run external programs for the live suite: scratch environment, timeout, redaction.

The runner is the only place live tests start a process. It refuses the tools that change the
user's own state (crontab, tmux, ssh-add, launchctl), runs each child in its own session so a
timeout stops exactly that child's group, caps captured output and redacts every known secret
from what it returns.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from tests.conftest import refuse_state_changing_tool

MAX_CAPTURE = 4 * 1024 * 1024


@dataclass(frozen=True)
class Outcome:
    argv: tuple[str, ...]
    code: int
    out: str
    err: str
    timed_out: bool = False

    def describe(self) -> str:
        """A one-line summary for assertion messages (stdout and stderr, already redacted)."""
        head = " ".join(self.argv[:4])
        return f"{head} -> exit {self.code}; stdout={self.out[:300]!r}; stderr={self.err[:300]!r}"


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _decode(raw: bytes, secrets: Sequence[str]) -> str:
    return redact(raw[:MAX_CAPTURE].decode("utf-8", errors="replace"), secrets)


class Runner:
    def __init__(self, secrets: Sequence[str] = ()) -> None:
        self.secrets = tuple(secrets)
        self.history: list[tuple[str, ...]] = []

    def start(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: bytes | None = None,
        stdout_fd: int | None = None,
    ) -> Spawned:
        """Start a child in its own session, with exactly ``env`` (never the outer one).

        ``stdout_fd`` hands the child that descriptor as stdout instead of a capture pipe (used to
        give it a pipe whose reader is already closed); the caller keeps ownership of it.
        """
        words = tuple(str(a) for a in argv)
        refuse_state_changing_tool(list(words))
        if not words or not os.path.isabs(words[0]):
            raise ValueError(f"live tools run by absolute path, not {words[:1]!r}")
        self.history.append(words)
        proc = subprocess.Popen(  # noqa: S603 - argv is a list of fixed words
            list(words),
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE if stdout_fd is None else stdout_fd,
            stderr=subprocess.PIPE,
            env=dict(env),
            cwd=str(cwd),
            start_new_session=True,
        )
        return Spawned(proc, words, stdin, self.secrets)

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        timeout: float,
        stdin: bytes | None = None,
    ) -> Outcome:
        return self.start(argv, env=env, cwd=cwd, stdin=stdin).finish(timeout)


class Spawned:
    """A started child. ``signal_child`` signals that exact PID; nothing is ever found by name."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        argv: tuple[str, ...],
        stdin: bytes | None,
        secrets: Sequence[str],
    ) -> None:
        self.proc = proc
        self.argv = argv
        self._stdin = stdin
        self._secrets = tuple(secrets)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def signal_child(self, sig: signal.Signals) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(sig)

    def write_stdin(self) -> None:
        """Deliver the stdin given at start now (small payloads only), then close it."""
        data, self._stdin = self._stdin, None
        assert self.proc.stdin is not None and data is not None and len(data) <= 32 * 1024
        self.proc.stdin.write(data)
        self.proc.stdin.close()
        self.proc.stdin = None  # communicate() must not flush a closed pipe

    def finish(self, timeout: float) -> Outcome:
        """Wait for the child; on a timeout stop its own process group and report it."""
        try:
            out, err = self.proc.communicate(self._stdin, timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            self._kill_group()
            out, err = self.proc.communicate()
            timed_out = True
        return Outcome(
            self.argv,
            self.proc.returncode,
            _decode(out or b"", self._secrets),
            _decode(err or b"", self._secrets),
            timed_out,
        )

    def _kill_group(self) -> None:
        # start_new_session made the child its own group leader: its pgid is its pid. The group
        # is killed only while that still holds for the PID this object started.
        try:
            if os.getpgid(self.proc.pid) == self.proc.pid:
                os.killpg(self.proc.pid, signal.SIGKILL)
            else:
                self.proc.kill()
        except ProcessLookupError:
            pass
