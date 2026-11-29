"""Package layout, test isolation and the `live` marker."""

from __future__ import annotations

import importlib
import os
import tomllib
from pathlib import Path

import pytest

import review_watch

ROOT = Path(__file__).resolve().parent.parent

# One module per row of the module map in docs/plan.md.
MODULES = [
    "config",
    "store",
    "sanitize",
    "log",
    "audit",
    "gateway",
    "discover",
    "tiers",
    "rounds",
    "launch",
    "finalize",
    "hooks",
    "cron",
    "post",
    "gate",
    "tui",
    "cli",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_map_module_is_importable(name: str) -> None:
    module = importlib.import_module(f"review_watch.{name}")
    assert module.__doc__, f"review_watch.{name} needs a docstring naming its responsibility"


def test_every_module_file_is_in_the_module_map() -> None:
    pkg = Path(review_watch.__file__).parent
    on_disk = {p.stem for p in pkg.glob("*.py") if p.stem not in {"__init__", "__main__"}}
    assert on_disk == set(MODULES)


def test_only_gateway_imports_subprocess() -> None:
    pkg = Path(review_watch.__file__).parent
    offenders = [
        p.name
        for p in pkg.glob("*.py")
        if p.name != "gateway.py" and "subprocess" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_live_marker_is_registered_and_deselected_by_default() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"][
        "ini_options"
    ]
    assert any(m.startswith("live:") for m in cfg["markers"])
    assert "-m 'not live'" in cfg["addopts"]


def test_live_tests_are_deselected_by_default(pytester: pytest.Pytester) -> None:
    pytester.makeini(
        "[pytest]\n"
        "markers =\n    live: needs real models/hosts/credentials\n"
        "addopts = -m 'not live'\n"
    )
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.live
        def test_live():
            raise AssertionError("live test must not run by default")

        def test_plain():
            pass
        """
    )
    result = pytester.runpytest_inprocess()
    result.assert_outcomes(passed=1, deselected=1)


def test_ci_does_not_run_live_tests() -> None:
    workflows = (ROOT / ".github" / "workflows").glob("*.yml")
    assert not [w.name for w in workflows if "pytest -m live" in w.read_text(encoding="utf-8")]


def test_makefile_verify_covers_lint_format_types_tests_markdown() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    line = next(ln for ln in makefile.splitlines() if ln.startswith("verify:"))
    assert set(line.split(":")[1].split()) == {"lint", "fmt-check", "typecheck", "test", "mdlint"}


def test_tests_run_with_isolated_home(isolated_home: Path) -> None:
    assert Path(os.environ["HOME"]) == isolated_home
    assert Path(os.environ["XDG_CONFIG_HOME"]).is_relative_to(isolated_home)
    assert Path(os.environ["XDG_STATE_HOME"]).is_relative_to(isolated_home)
    assert os.environ["GIT_CONFIG_GLOBAL"].startswith(str(isolated_home))
    assert "TMUX" not in os.environ
