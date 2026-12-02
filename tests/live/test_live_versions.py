"""Real `--version` output of the sibling tools and the launcher's preflight (issue comments of
PR #99 and PR #92): the preflight needs one stdout line `<tool> X.Y.Z`, exit 0, at most 4 KiB, never
the `0.0.0` fallback, and the pinned major.minor."""

from __future__ import annotations

import os
import re

import pytest

from review_watch.discover import PINNED
from tests.live.world import LiveWorld

pytestmark = pytest.mark.live

LINE = re.compile(r"(?P<tool>[a-z-]+) (?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)")


@pytest.mark.parametrize(
    ("key", "name"),
    [
        ("review_run", "review-run"),
        ("pr_comment", "pr-comment"),
        ("forgectl", "forgectl"),
        ("jobsctl", "jobsctl"),
        ("gatectl", "gatectl"),
    ],
)
def test_version_is_one_line_tool_x_y_z(tool_world: LiveWorld, key: str, name: str) -> None:
    if key not in tool_world.settings.tools:
        pytest.skip(f"tools.{key} is not in the live settings")
    out = tool_world.tool(key, "--version")
    assert out.code == 0, out.describe()
    assert len(out.out.encode()) <= 4096
    lines = out.out.splitlines()
    assert len(lines) == 1, f"{name} --version must print exactly one line: {out.describe()}"
    found = LINE.fullmatch(lines[0].strip())
    assert found, f"{name} --version is not `<tool> X.Y.Z`: {lines[0]!r}"
    assert found["tool"] == name
    triple = (int(found["major"]), int(found["minor"]), int(found["patch"]))
    assert triple != (0, 0, 0), f"{name} reports the 0.0.0 fallback (not installed as a package)"
    if name in PINNED:
        assert triple[:2] == PINNED[name][:2], (
            f"{name} {triple} is not the pinned minor {PINNED[name]}"
        )


def test_preflight_accepts_the_installed_tools(world: LiveWorld) -> None:
    """`poll --no-start` runs the version probes: no `tool_too_old`, no `tool_missing`."""
    world.write_configs()
    out, report = world.rw_json("poll", "--no-start", timeout=900)
    assert out.code == 0, out.describe()
    problems = [e for e in report.get("errors", []) if "tool_" in str(e)]
    assert problems == [], problems


def test_validate_probe_passes_in_a_world_with_a_stub_crontab(world: LiveWorld) -> None:
    """`validate --probe` (#48): unbilled, calls only `--version` and `whoami`. It always reads
    `crontab -l`, and the suite never touches the real crontab: the child finds a stub first."""
    world.write_configs()
    stub = world.work / "stub-bin"
    stub.mkdir(exist_ok=True)
    script = stub / "crontab"
    script.write_text(
        '#!/bin/sh\n[ "$1" = "-l" ] || exit 2\necho "no crontab for stub" >&2\nexit 1\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    path = f"{stub}{os.pathsep}{world.env()['PATH']}"
    out, doc = world.rw_json("validate", "--probe", extra_env={"PATH": path})
    assert out.code == 0, out.describe()
    assert {t["name"] for t in doc["tools"] if t["version"]} >= {
        "forgectl",
        "review-run",
        "pr-comment",
    }
    assert doc["cron"]["state"] == "absent"
    assert doc["probe"]["hosts"], doc["probe"]
    for host in doc["probe"]["hosts"]:
        assert host["token_source"] not in (None, "none"), host
        assert host["me_matches_login"] is True, host
