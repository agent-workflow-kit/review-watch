"""The spend guard: every billed step reserves first, and the run aborts when a cap would break.

A "billed" step is one that can start a real model session (``review-run run`` or ``resume``,
anything that runs ``claude``). The estimate is the settings' ``est_usd_per_run`` per step: the
suite cannot read real spend, so the cap is a conservative count, not an invoice. The wall-clock
cap bounds a hung run.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from tests.live.settings import BudgetLimits


class BudgetExceeded(Exception):
    """A cap would be broken; the live session must stop."""


class Budget:
    def __init__(self, limits: BudgetLimits, clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self._clock = clock
        self._started = clock()
        self.runs = 0
        self.usd = 0.0
        self.ledger: list[str] = []

    def check_time(self) -> None:
        elapsed = self._clock() - self._started
        if elapsed > self.limits.max_seconds:
            raise BudgetExceeded(
                f"the live session ran {elapsed:.0f}s, over budget.max_seconds "
                f"{self.limits.max_seconds}"
            )

    def remaining(self) -> float:
        """Seconds left under ``max_seconds`` (never negative)."""
        return max(0.0, self.limits.max_seconds - (self._clock() - self._started))

    def reserve_run(self, label: str) -> None:
        """Count one billed step before it starts; raises, and records nothing, over a cap."""
        self.check_time()
        if self.runs + 1 > self.limits.max_billed_runs:
            raise BudgetExceeded(
                f"{label}: billed step {self.runs + 1} is over budget.max_billed_runs "
                f"{self.limits.max_billed_runs}"
            )
        cost = self.usd + self.limits.est_usd_per_run
        if cost > self.limits.max_usd:
            raise BudgetExceeded(
                f"{label}: estimated spend {cost:.2f} USD is over budget.max_usd "
                f"{self.limits.max_usd:.2f}"
            )
        self.runs += 1
        self.usd = cost
        self.ledger.append(label)

    def summary(self) -> str:
        return (
            f"billed steps {self.runs}/{self.limits.max_billed_runs}, estimated "
            f"{self.usd:.2f}/{self.limits.max_usd:.2f} USD"
        )
