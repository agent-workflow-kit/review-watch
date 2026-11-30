"""Helpers for the browser tests (#36): a scripted backend and a pilot runner."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterator, Sequence
from typing import Any

from textual.pilot import Pilot

from review_watch.tui import BrowseResult, CliBackend, Outcome
from review_watch.tuiapp import BrowseApp

ITEM = "rw-aaaaaaab"
ROUND = "rw-aaaaaaab#1"
SHA = "d" * 64


def item_doc(
    state: str = "open",
    round_state: str | None = "drafted",
    round_kw: dict[str, Any] | None = None,
    **kw: Any,
) -> dict[str, Any]:
    latest = (
        None
        if round_state is None
        else {
            "id": ROUND,
            "state": round_state,
            "tier": "tier_1",
            "tier_reasons": ["small_change"],
            "draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "post_gate": None,
        }
    )
    if latest is not None:
        latest.update(round_kw or {})
    doc = {"id": ITEM, "pr": "git.example.com/a/b#1", "state": state, "latest_round": latest}
    doc.update(kw)
    return doc


class FakeBackend(CliBackend):
    """Scripted outcomes by command; records every call (command, argv)."""

    def __init__(self, scripts: dict[str, Any] | None = None, actor: str = "human:me") -> None:
        self.actor = actor
        self.decision_ids = ()
        self.scripts: dict[str, Any] = scripts or {}
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.terminal_calls: list[tuple[str, tuple[str, ...]]] = []

    def _answer(self, command: str, argv: tuple[str, ...]) -> Outcome:
        script = self.scripts.get(command)
        if callable(script):
            script = script(argv)
        if isinstance(script, Outcome):
            return script
        return Outcome(0, script, [])

    def run(self, command: str, *argv: str) -> Outcome:
        self.calls.append((command, argv))
        return self._answer(command, argv)

    def run_terminal(self, command: str, *argv: str) -> Outcome:
        self.terminal_calls.append((command, argv))
        return self._answer("terminal:" + command, argv)

    def commands(self) -> list[str]:
        return [c for c, _ in self.calls]


class Suspender:
    """A stand-in for ``App.suspend`` (headless drivers cannot suspend)."""

    def __init__(self) -> None:
        self.entered = 0
        self.left = 0

    def __call__(self) -> contextlib.AbstractContextManager[None]:
        @contextlib.contextmanager
        def manager() -> Iterator[None]:
            self.entered += 1
            try:
                yield
            finally:
                self.left += 1

        return manager()


def drive(
    backend: CliBackend,
    scenario: Callable[[Pilot[BrowseResult], BrowseApp], Awaitable[None]],
    *,
    size: tuple[int, int] = (140, 40),
    suspender: Suspender | None = None,
    focus: str | None = None,
    show_all: bool = False,
    keys: Sequence[str] = (),
) -> BrowseApp:
    app = BrowseApp(
        backend,
        focus=focus,
        show_all=show_all,
        suspender=suspender,
        pause=lambda: None,
    )

    async def main() -> None:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            if keys:
                await press(pilot, app, *keys)
            await scenario(pilot, app)

    asyncio.run(main())
    return app


async def settle(pilot: Pilot[BrowseResult], app: BrowseApp) -> None:
    """Wait until the message queue is idle and no worker thread is running."""
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def press(pilot: Pilot[BrowseResult], app: BrowseApp, *keys: str) -> None:
    """One key at a time, each settled: an action runs in a worker behind the working screen
    that swallows keys, so the next key must wait for its dialog."""
    for key in keys:
        await pilot.press(key)
        await settle(pilot, app)


def screen_text(app: BrowseApp) -> str:
    """Every static text visible on the top screen, plain."""
    from textual.widgets import Static

    out: list[str] = []
    for widget in app.screen.query(Static):
        content = getattr(widget, "content", None)
        out.append(getattr(content, "plain", str(content)))
    return "\n".join(out)
