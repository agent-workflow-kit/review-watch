"""The ``revert`` config section (#44): defaults, bounds, and global-only safety (never under a
repo, never from the environment or a flag)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from review_watch.config import ConfigError, load_config
from tests.test_config import MINIMAL, body, env_with, fails, load_text, put, repo


@pytest.fixture(autouse=True)
def _no_review_watch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("REVIEW_WATCH_"):
            monkeypatch.delenv(name)


@pytest.fixture
def default_config(isolated_home: Path) -> Path:
    """A private default config dir with a minimal config file."""
    directory = isolated_home / ".config" / "review-watch"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return put(directory / "config.yaml", MINIMAL)


def test_the_defaults_are_off_and_conservative(tmp_path: Path) -> None:
    r = load_text(tmp_path, MINIMAL).settings.revert
    assert (r.enabled, r.window, r.settle, r.interval, r.max_checks) == (
        False,
        "14d",
        "1d",
        "6h",
        3,
    )


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("enabled: 1", "revert.enabled"),
        ("enabled: 'yes'", "revert.enabled"),
        ("window: 0d", "revert.window"),
        ("window: 91d", "revert.window"),
        ("window: 24h", "revert.window"),
        ("window: 01d", "revert.window"),
        ("window: 14", "revert.window"),
        ("settle: 8d", "revert.settle"),
        ("settle: 169h", "revert.settle"),
        ("settle: 0", "revert.settle"),  # a number, not the string "0"
        ("settle: 0h", "revert.settle"),
        ("settle: 30m", "revert.settle"),
        ("interval: 0h", "revert.interval"),
        ("interval: 30m", "revert.interval"),
        ("interval: 8d", "revert.interval"),
        ("interval: 169h", "revert.interval"),
        ("max_checks: 0", "revert.max_checks"),
        ("max_checks: 21", "revert.max_checks"),
        ("max_checks: '3'", "revert.max_checks"),
        ("max_checks: true", "revert.max_checks"),
        ("max_checks: 2.5", "revert.max_checks"),
        ("bogus: 1", "revert.bogus"),
    ],
)
def test_each_bound_names_its_key(tmp_path: Path, text: str, key: str) -> None:
    assert fails(tmp_path, body(f"revert:\n  {text}\n")).key == key


@pytest.mark.parametrize(
    "text",
    [
        "enabled: true",
        "window: 1d",
        "window: 90d",
        'settle: "0"',
        "settle: 168h",
        "settle: 7d",
        "interval: 1h",
        "interval: 7d",
        "max_checks: 1",
        "max_checks: 20",
    ],
)
def test_the_bounds_themselves_are_accepted(tmp_path: Path, text: str) -> None:
    load_text(tmp_path, body(f"revert:\n  {text}\n"))


def test_a_scalar_where_the_section_belongs_is_refused(tmp_path: Path) -> None:
    assert fails(tmp_path, body("revert: true\n")).key == "revert"


def test_the_section_is_refused_under_a_repo(tmp_path: Path) -> None:
    e = fails(tmp_path, repo("revert: {enabled: true}"))
    assert e.key.startswith("repos[") and e.key.endswith(".revert")


def test_the_environment_cannot_turn_it_on(default_config: Path) -> None:
    for var in ("REVIEW_WATCH_REVERT__ENABLED", "REVIEW_WATCH_REVERT__MAX_CHECKS"):
        with pytest.raises(ConfigError) as exc:
            load_config(env=env_with(**{var: "true"}))
        assert exc.value.key.startswith("revert.") and "environment" in str(exc.value)


def test_a_flag_cannot_turn_it_on(default_config: Path) -> None:
    for key in ("revert.enabled", "revert.max_checks", "revert"):
        with pytest.raises(ConfigError) as exc:
            load_config(flags={key: True})
        assert exc.value.key == key and "global only" in exc.value.message


def test_drop_ins_merge_the_section_key_by_key(tmp_path: Path) -> None:
    c = load_text(tmp_path, body("revert:\n  enabled: true\n  max_checks: 7\n")).settings.revert
    assert (c.enabled, c.max_checks, c.window) == (True, 7, "14d")


def test_the_config_digest_covers_the_section(tmp_path: Path) -> None:
    a = load_text(tmp_path, body("revert: {enabled: false}\n"))
    b = load_text(tmp_path, body("revert: {enabled: true}\n"))
    assert a.sha256 != b.sha256
