"""Run a program on a pseudo-terminal, send keys, and read what it drew.

The live TUI, editor and pager checks need a real controlling terminal, not pipes. The child gets
the slave side as stdin, stdout and stderr in its own session (so it owns the terminal) and
exactly the environment given. Signals go only to the PID this module started.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import termios
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from tests.conftest import refuse_state_changing_tool


@dataclass(frozen=True)
class PtyResult:
    code: int
    output: str
    timed_out: bool = False
    stdout: str = ""  # the child's stdout when it was a pipe (``stdout_pipe``), else empty


class PtySession:
    def __init__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        cwd: Path,
        rows: int = 40,
        cols: int = 120,
        *,
        stdout_pipe: bool = False,
    ) -> None:
        words = [str(a) for a in argv]
        refuse_state_changing_tool(words)
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        try:
            self.proc = subprocess.Popen(  # noqa: S603
                words, stdin=slave, stdout=subprocess.PIPE if stdout_pipe else slave,
                stderr=slave, env=dict(env), cwd=str(cwd),
                start_new_session=True, close_fds=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
            )  # fmt: skip
        finally:
            os.close(slave)
        self._buffer = bytearray()

    def read(self, seconds: float) -> str:
        """Drain output for up to ``seconds`` (returns early at end of file)."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ready, _, _ = select.select(
                [self.master], [], [], min(0.1, max(0.0, end - time.monotonic()))
            )
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._buffer += chunk
        return self._buffer.decode("utf-8", errors="replace")

    def wait_for(self, text: str, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if text in self.read(0.2):
                return True
            if self.proc.poll() is not None:
                return text in self.read(0.2)
        return False

    def send(self, data: str) -> None:
        os.write(self.master, data.encode())

    def signal_child(self, sig: signal.Signals) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(sig)

    def finish(self, seconds: float) -> PtyResult:
        end = time.monotonic() + seconds
        while self.proc.poll() is None and time.monotonic() < end:
            self.read(0.2)
        timed_out = self.proc.poll() is None
        if timed_out:
            self.proc.kill()
            self.proc.wait()
        text = self.read(0.3)
        piped = (
            self.proc.stdout.read().decode("utf-8", errors="replace") if self.proc.stdout else ""
        )
        try:
            os.close(self.master)
        except OSError:
            pass
        return PtyResult(self.proc.returncode, text, timed_out, piped)
