"""Small helpers shared by the live tests (kept free of fixtures so they can be unit-tested)."""

from __future__ import annotations

import time
from collections.abc import Callable

_TIME_GUARD: list[Callable[[], None]] = []
ATTEMPTS = 9
WAIT = 10.0  # seconds: hosts index review requests and search results with a delay


def set_time_guard(check: Callable[[], None] | None) -> None:
    """Install the wall-clock check every `eventually` attempt makes (the session's budget)."""
    _TIME_GUARD[:] = [check] if check is not None else []


def eventually[T](
    probe: Callable[[], T | None | bool],
    what: str,
    *,
    attempts: int = ATTEMPTS,
    wait: float = WAIT,
    sleep: Callable[[float], None] = time.sleep,
    check: Callable[[], None] | None = None,
) -> T:
    """Call ``probe`` until it returns something truthy; bounded, never open-ended.

    ``check`` (default: the session's wall-clock check, when installed) runs before each attempt
    and raises to stop the wait.
    """
    guard = check or (_TIME_GUARD[0] if _TIME_GUARD else None)
    for attempt in range(attempts):
        if guard is not None:
            guard()
        found = probe()
        if found:
            return found  # type: ignore[return-value]
        if attempt + 1 < attempts:
            sleep(wait)
    raise AssertionError(f"{what}: not true after {attempts} attempts of {wait:.0f}s")
