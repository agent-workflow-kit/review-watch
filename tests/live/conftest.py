"""Fixtures of the live suite. Every live test passes through the guards in this file.

``live_settings`` is the only door: it needs the explicit opt-in, the sandbox settings file and the
second confirmation of the target repos (see ``tests/live/settings.py``). The environment is read
once, at import (collection time), because the project's isolation fixture clears credentials
before each test; nothing here reads the outer environment afterwards.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live.budget import Budget
from tests.live.cleanup import Cleanup, Failure
from tests.live.runner import Runner
from tests.live.settings import LiveRefusal, LiveSettings, load_settings
from tests.live.world import LiveWorld

ROOT = Path(__file__).resolve().parents[2]
OUTER_ENV: dict[str, str] = dict(os.environ)
LEFTOVERS: list[Failure] = []
BUDGETS: list[Budget] = []


@pytest.fixture(scope="session")
def live_settings() -> LiveSettings:
    try:
        return load_settings(OUTER_ENV, ROOT)
    except LiveRefusal as exc:
        pytest.exit(f"live suite refused to run: {exc}", returncode=2)


@pytest.fixture(scope="session")
def live_budget(live_settings: LiveSettings) -> Budget:
    budget = Budget(live_settings.budget)
    BUDGETS.append(budget)
    return budget


@pytest.fixture(scope="session")
def live_runner(live_settings: LiveSettings) -> Runner:
    return Runner(live_settings.redactions)


@pytest.fixture(autouse=True)
def _live_time_cap(request: pytest.FixtureRequest) -> None:
    """Stop the session when the wall-clock cap is over, before the next test starts."""
    if request.node.get_closest_marker("live") and BUDGETS:
        try:
            BUDGETS[0].check_time()
        except Exception as exc:  # BudgetExceeded
            pytest.exit(f"live budget: {exc}", returncode=3)


def _make_world(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    settings: LiveSettings,
    runner: Runner,
    budget: Budget,
    key: str | None,
) -> Iterator[LiveWorld]:
    sandbox = None
    if key is not None:
        if key not in settings.hosts:
            pytest.skip(f"no `{key}` sandbox in the live settings")
        sandbox = settings.hosts[key]
    root = tmp_path_factory.mktemp("liveworld")
    root.chmod(0o700)
    cleanup = Cleanup()
    world = LiveWorld(settings, sandbox, root, runner, budget, cleanup, OUTER_ENV)
    try:
        yield world
    finally:
        failures = cleanup.run()
        LEFTOVERS.extend(failures)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def tool_world(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    live_settings: LiveSettings,
    live_runner: Runner,
    live_budget: Budget,
) -> Iterator[LiveWorld]:
    """A private world with no host sandbox: for tool contracts that touch no forge."""
    yield from _make_world(request, tmp_path_factory, live_settings, live_runner, live_budget, None)


@pytest.fixture(params=["github", "gitlab"])
def world(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    live_settings: LiveSettings,
    live_runner: Runner,
    live_budget: Budget,
) -> Iterator[LiveWorld]:
    """A private world on one sandbox host; the test runs once per configured host."""
    yield from _make_world(
        request, tmp_path_factory, live_settings, live_runner, live_budget, request.param
    )


def pytest_terminal_summary(
    terminalreporter: object, exitstatus: int, config: pytest.Config
) -> None:
    write = getattr(terminalreporter, "write_line", None)
    if write is None:
        return
    for budget in BUDGETS:
        write(f"live budget: {budget.summary()}; steps: {', '.join(budget.ledger) or 'none'}")
    if LEFTOVERS:
        write("live cleanup left these for manual removal:")
        for failure in LEFTOVERS:
            write(f"  {failure.label}: {failure.error}")


@pytest.fixture
def single_world(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    live_settings: LiveSettings,
    live_runner: Runner,
    live_budget: Budget,
) -> Iterator[LiveWorld]:
    """One sandbox host only (the first configured): for billed tests, so spend is not doubled."""
    key = "github" if "github" in live_settings.hosts else next(iter(live_settings.hosts))
    yield from _make_world(request, tmp_path_factory, live_settings, live_runner, live_budget, key)
