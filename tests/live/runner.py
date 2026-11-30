"""Run external programs for the live suite: scratch environment, timeout, redaction.

The runner is the only place live tests start a process. It refuses the tools that change the
user's own state (crontab, tmux, ssh-add, launchctl), runs each child in its own session so a
timeout stops exactly that child's group, caps captured output and redacts every known secret
from what it returns.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from tests.conftest import refuse_state_changing_tool

MAX_CAPTURE = 4 * 1024 * 1024
DRAIN_SECONDS = 5.0
TERM_GRACE = 3.0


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
    """Replace every secret, and its JSON-escaped spelling (as a tool's JSON output shows it)."""
    for secret in secrets:
        if not secret:
            continue
        text = text.replace(secret, "[redacted]")
        escaped = json.dumps(secret)[1:-1]
        if escaped != secret:
            text = text.replace(escaped, "[redacted]")
    return text


def _decode(raw: bytes, secrets: Sequence[str]) -> str:
    return redact(raw[:MAX_CAPTURE].decode("utf-8", errors="replace"), secrets)


class Runner:
    def __init__(self, secrets: Sequence[str] = ()) -> None:
        self.secrets = tuple(secrets)
        self.history: list[tuple[str, ...]] = []
        self.spawned: list[Spawned] = []

    def mark(self) -> int:
        """A position in the list of children started so far (for ``stop_since``)."""
        return len(self.spawned)

    def stop_since(self, mark: int) -> None:
        """Stop every child started after ``mark`` that is still running (TERM, then KILL)."""
        for child in self.spawned[mark:]:
            child.stop_group()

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
        child = Spawned(proc, words, stdin, self.secrets)
        self.spawned.append(child)
        return child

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
        self._pgid = proc.pid  # start_new_session: the group id is the pid captured at launch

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
            try:
                out, err = self.proc.communicate(self._stdin, timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                self._kill_group()
                out, err = self._drain()
                timed_out = True
        except BaseException:
            self.stop_group()
            raise
        return Outcome(
            self.argv,
            self.proc.returncode,
            _decode(out or b"", self._secrets),
            _decode(err or b"", self._secrets),
            timed_out,
        )

    def _drain(self) -> tuple[bytes, bytes]:
        """After the group kill: collect what is left for a bounded time, then close the pipes.

        A grandchild that left the group (its own session) may hold a pipe open; waiting for end
        of file would hang, so what was read so far is returned and the pipes are closed.
        """
        try:
            out, err = self.proc.communicate(timeout=DRAIN_SECONDS)
        except subprocess.TimeoutExpired as exc:
            out, err = exc.stdout or b"", exc.stderr or b""
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        try:
            self.proc.wait(timeout=DRAIN_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        return out or b"", err or b""

    def stop_group(self) -> None:
        """Cleanup: TERM then KILL the group this object started, if it is still running.

        Only the pid captured at launch is signalled, and only while it is still unreaped and
        still its own group leader (a reaped pid may have been reused).
        """
        if self.proc.poll() is not None:
            return
        try:
            if os.getpgid(self._pgid) != self._pgid:
                return
            os.killpg(self._pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + TERM_GRACE
        while time.monotonic() < deadline and self.proc.poll() is None:
            time.sleep(0.05)
        self._kill_group()
        self._drain()

    def _kill_group(self) -> None:
        # start_new_session made the child its own group leader: its pgid is its pid. The group
        # is killed only while that still holds for the PID this object started.
        if self.proc.returncode is not None:
            return  # reaped: the pid may be reused, signal nothing
        try:
            if os.getpgid(self.proc.pid) == self.proc.pid:
                os.killpg(self.proc.pid, signal.SIGKILL)
            else:
                self.proc.kill()
        except ProcessLookupError:
            pass
