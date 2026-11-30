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
from tests.live.cleanup import Cleanup

TERM_GRACE = 2.0
PIPE_SECONDS = 5.0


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
        cleanup: Cleanup | None = None,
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
        self._pgid = self.proc.pid  # captured at launch: the child is its own session leader
        self._closed = False
        if cleanup is not None:
            cleanup.add(f"close pty session {' '.join(words[:3])}", self.close)

    def _kill_group(self, sig: signal.Signals) -> None:
        """Signal the child's group, only while its leader is unreaped and still the leader."""
        if self.proc.returncode is not None:
            return
        try:
            if os.getpgid(self._pgid) == self._pgid:
                os.killpg(self._pgid, sig)
        except ProcessLookupError:
            pass

    def close(self) -> None:
        """Stop the whole group (TERM, then KILL), reap it and close the terminal; idempotent."""
        if not self._closed:
            self._closed = True
            if self.proc.poll() is None:
                self._kill_group(signal.SIGTERM)
                end = time.monotonic() + TERM_GRACE
                while self.proc.poll() is None and time.monotonic() < end:
                    time.sleep(0.05)
                if self.proc.poll() is None:
                    self._kill_group(signal.SIGKILL)
                try:
                    self.proc.wait(timeout=PIPE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            for fd_owner in (self.proc.stdout,):
                if fd_owner is not None:
                    fd_owner.close()
            try:
                os.close(self.master)
            except OSError:
                pass

    def _read_pipe(self) -> str:
        """The child's stdout pipe, read for a bounded time (a grandchild may keep it open)."""
        pipe = self.proc.stdout
        if pipe is None or pipe.closed:
            return ""
        fd = pipe.fileno()
        chunks = bytearray()
        end = time.monotonic() + PIPE_SECONDS
        while time.monotonic() < end:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks += chunk
        return chunks.decode("utf-8", errors="replace")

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
            self._kill_group(signal.SIGKILL)
            self.proc.wait()
        text = self.read(0.3)
        piped = self._read_pipe()
        code = self.proc.returncode
        self.close()
        return PtyResult(code, text, timed_out, piped)
