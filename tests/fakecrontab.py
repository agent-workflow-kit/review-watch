"""An in-process fake crontab for the gateway (never a program, never the real crontab).

``FakeCrontab`` is a gateway backend: install it with ``gateway.use_backend``. It answers the two
typed calls only (``crontab -l`` and ``crontab -``) from a string held in memory, so a test can
never reach the real crontab, and it refuses any other argv.

Behaviours a test can switch: ``text`` (None means "no crontab for user"), ``read_failure`` and
``write_failure`` (a ready ``Result`` for that call), ``before_write`` (a hook that runs just
before a write, to change the table under the caller), and ``reads`` / ``writes`` (what was asked).
"""

from __future__ import annotations

from collections.abc import Callable

from review_watch.gateway import Call, Outcome, Result


class FakeCrontab:
    def __init__(self, text: str | None = "") -> None:
        self.text = text
        self.reads = 0
        self.writes: list[str] = []
        self.read_failure: Result | None = None
        self.write_failure: Result | None = None
        self.before_write: Callable[[FakeCrontab], None] | None = None

    def _reply(self, call: Call, *, stdout: str = "", stderr: str = "", code: int = 0) -> Result:
        return Result(call.argv, Outcome.EXITED, code, stdout, stderr)

    def __call__(self, call: Call) -> Result:
        if call.argv == ("crontab", "-l"):
            self.reads += 1
            if self.read_failure is not None:
                return self.read_failure
            if self.text is None:
                return self._reply(call, stderr="no crontab for tester\n", code=1)
            return self._reply(call, stdout=self.text)
        if call.argv == ("crontab", "-"):
            if self.before_write is not None:
                self.before_write(self)
            if self.write_failure is not None:
                return self.write_failure
            stdin = (call.stdin or b"").decode("utf-8", "surrogateescape")
            self.writes.append(stdin)
            self.text = stdin
            return self._reply(call, stderr="")
        raise AssertionError(f"the fake crontab answers crontab -l and crontab - only: {call.argv}")
