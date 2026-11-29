"""Fake gateway backend: records every call and replies.

A recorded ``Call`` carries argv, environment, stdin, timeout, cwd, the stdout cap, the
interactive flag and the cancel event; the fake keeps the real backend's signature (``Call`` in,
``Result`` out).

Use the ``fake_gateway`` fixture. Calls pass the gateway's real validation and environment
construction first.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from review_watch import gateway
from review_watch.gateway import Call, Outcome, Result

Responder = Callable[[Call], Result]


def make_result(
    call: Call,
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int | None = 0,
    outcome: Outcome = Outcome.EXITED,
) -> Result:
    return Result(call.argv, outcome, returncode, stdout, stderr)


class FakeGateway:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._queue: list[Responder] = []
        self.default: Responder = make_result

    def reply(self, **fields: object) -> None:
        """Queue one reply for the next unanswered call (keywords of ``make_result``)."""
        self._queue.append(lambda call: make_result(call, **fields))  # type: ignore[arg-type]

    def respond_with(self, responder: Responder) -> None:
        self._queue.append(responder)

    def __call__(self, call: Call) -> Result:
        self.calls.append(call)
        responder = self._queue.pop(0) if self._queue else self.default
        return responder(call)


@pytest.fixture
def fake_gateway() -> Iterator[FakeGateway]:
    fake = FakeGateway()
    with gateway.use_backend(fake):
        yield fake
