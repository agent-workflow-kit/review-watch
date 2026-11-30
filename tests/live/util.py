"""Small helpers shared by the live tests (kept free of fixtures so they can be unit-tested)."""

from __future__ import annotations

import time
from collections.abc import Callable

ATTEMPTS = 9
WAIT = 10.0  # seconds: hosts index review requests and search results with a delay


def eventually[T](
    probe: Callable[[], T | None | bool],
    what: str,
    *,
    attempts: int = ATTEMPTS,
    wait: float = WAIT,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call ``probe`` until it returns something truthy; bounded, never open-ended."""
    for attempt in range(attempts):
        found = probe()
        if found:
            return found  # type: ignore[return-value]
        if attempt + 1 < attempts:
            sleep(wait)
    raise AssertionError(f"{what}: not true after {attempts} attempts of {wait:.0f}s")
