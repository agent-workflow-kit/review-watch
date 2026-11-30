"""A last-in-first-out cleanup stack for what a live test creates (PRs, branches, state)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Failure:
    label: str
    error: str


class Cleanup:
    """Register an undo as soon as the thing exists; ``run`` undoes all of them, newest first.

    One failing undo never stops the others. Failures are kept so the terminal summary can name
    what a human must remove by hand.
    """

    def __init__(self) -> None:
        self._undo: list[tuple[str, Callable[[], object]]] = []
        self.failures: list[Failure] = []

    def add(self, label: str, undo: Callable[[], object]) -> None:
        self._undo.append((label, undo))

    def __len__(self) -> int:
        return len(self._undo)

    def run(self) -> list[Failure]:
        while self._undo:
            label, undo = self._undo.pop()
            try:
                undo()
            except BaseException as exc:  # noqa: BLE001 - nothing may stop the rest
                self.failures.append(Failure(label, f"{type(exc).__name__}: {exc}"))
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    # Still undo what is left, then let the interrupt through.
                    self.run()
                    raise
        return list(self.failures)
