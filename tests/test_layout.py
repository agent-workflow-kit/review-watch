"""Package layout, test isolation and the `live` marker."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

import review_watch

ROOT = Path(__file__).resolve().parent.parent
CONFTEST = ROOT / "tests" / "conftest.py"
PKG = Path(review_watch.__file__).parent


def parse_module_map(text: str) -> list[str]:
    """Module names from the first column of the `## Module map` table in docs/plan.md."""
    section = text.split("## Module map", 1)[1]
    names: list[str] = []
    for line in section.splitlines()[1:]:
        if line.startswith("## "):
            break
        if not line.startswith("|"):
            continue
        first = line.split("|")[1]
        names.extend(re.findall(r"`([a-z_]+)`", first))
    return names


MODULES = parse_module_map((ROOT / "docs" / "plan.md").read_text(encoding="utf-8"))


def test_module_map_parser_finds_every_row() -> None:
    assert len(MODULES) == 18
    assert {"sanitize", "log", "audit"} <= set(MODULES)


@pytest.mark.parametrize("name", MODULES)
def test_module_map_module_is_importable(name: str) -> None:
    module = importlib.import_module(f"review_watch.{name}")
    assert module.__doc__, f"review_watch.{name} needs a docstring naming its responsibility"


def test_every_module_on_disk_is_in_the_module_map() -> None:
    on_disk = {p.stem for p in PKG.glob("*.py") if p.stem not in {"__init__", "__main__"}}
    on_disk |= {p.parent.name for p in PKG.glob("*/__init__.py")}
    assert on_disk == set(MODULES), (
        "a new module needs a row in the docs/plan.md Module map (and vice versa)"
    )


# --- subprocess confinement ------------------------------------------------------------

_FORBIDDEN_MODULES = {
    "subprocess",
    "pty",
    "multiprocessing",
    "urllib.request",
    "http.client",
    "socket",
    "asyncio.subprocess",
}
_FORBIDDEN_OS_PREFIXES = ("system", "popen", "exec", "spawn", "posix_spawn")


def _forbidden_module(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in _FORBIDDEN_MODULES)


def _forbidden_os_name(name: str) -> bool:
    return name.startswith(_FORBIDDEN_OS_PREFIXES)


def find_process_escapes(source: str) -> list[str]:
    """Imports and calls that start processes or network I/O outside the gateway."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if _forbidden_module(a.name)]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _forbidden_module(module):
                found.append(f"from {module} import ...")
            for a in node.names:
                if _forbidden_module(f"{module}.{a.name}"):
                    found.append(f"from {module} import {a.name}")
                elif module == "os" and _forbidden_os_name(a.name):
                    found.append(f"from os import {a.name}")
                elif module == "importlib" and a.name == "import_module":
                    found.append("from importlib import import_module")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in {"__import__", "import_module"}:
                found.append(f"call {func.id}")
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id == "os" and _forbidden_os_name(func.attr):
                    found.append(f"call os.{func.attr}")
                elif func.value.id == "importlib" and func.attr == "import_module":
                    found.append("call importlib.import_module")
    return found


def test_only_gateway_escapes_the_process_boundary() -> None:
    offenders = {
        str(p.relative_to(PKG)): escapes
        for p in PKG.rglob("*.py")
        if p.name != "gateway.py"
        if (escapes := find_process_escapes(p.read_text(encoding="utf-8")))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "snippet",
    [
        "import subprocess as sp",
        "from subprocess import run",
        "from os import system",
        "import os\nos.system('x')",
        "import os\nos.execvp('x', [])",
        "__import__('subprocess')",
        "import importlib\nimportlib.import_module('subprocess')",
        "import urllib.request",
        "from urllib import request",
        "from asyncio import subprocess",
        "import socket",
    ],
)
def test_process_escape_checker_flags(snippet: str) -> None:
    assert find_process_escapes(snippet)


def test_process_escape_checker_ignores_docstrings_and_comments() -> None:
    clean = '"""Uses subprocess via the gateway."""\n# import subprocess\nx = "os.system"\n'
    assert find_process_escapes(clean) == []


# --- live marker -----------------------------------------------------------------------


def _pytest_ini() -> dict[str, object]:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return cfg["tool"]["pytest"]["ini_options"]


def test_live_marker_is_registered_and_deselected_by_default() -> None:
    cfg = _pytest_ini()
    assert any(str(m).startswith("live:") for m in cfg["markers"])  # type: ignore[attr-defined]
    tokens = shlex.split(str(cfg["addopts"]))
    assert tokens.count("-m") == 1
    assert tokens[tokens.index("-m") + 1] == "not live"


_LIVE_AND_PLAIN = """
import pytest

@pytest.mark.live
def test_live():
    raise AssertionError("live test must not run by default")

def test_plain():
    pass
"""


def test_live_tests_are_deselected_by_the_real_project_settings(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("REVIEW_WATCH_LIVE", raising=False)
    test_file = pytester.makepyfile(_LIVE_AND_PLAIN)
    result = pytester.runpytest_subprocess(
        "-c", str(ROOT / "pyproject.toml"), "--rootdir", str(pytester.path), str(test_file)
    )
    result.assert_outcomes(passed=1, deselected=1)


@pytest.mark.parametrize("selector", [["-m", "live"], ["-m", "not slow"]])
def test_live_tests_skip_without_opt_in_even_when_selected(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, selector: list[str]
) -> None:
    monkeypatch.delenv("REVIEW_WATCH_LIVE", raising=False)
    pytester.makeconftest(CONFTEST.read_text(encoding="utf-8"))
    pytester.makeini("[pytest]\nmarkers =\n    live: live\n    slow: slow\n")
    pytester.makepyfile(_LIVE_AND_PLAIN)
    result = pytester.runpytest_inprocess(*selector)
    assert result.parseoutcomes().get("skipped") == 1
    assert "failed" not in result.parseoutcomes()


def test_live_tests_run_with_opt_in(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEW_WATCH_LIVE", "1")
    pytester.makeconftest(CONFTEST.read_text(encoding="utf-8"))
    pytester.makeini("[pytest]\nmarkers =\n    live: live\n")
    pytester.makepyfile(_LIVE_AND_PLAIN)
    result = pytester.runpytest_inprocess("-m", "live")
    result.assert_outcomes(failed=1)  # the live test body runs (and fails on purpose)


# --- CI and Makefile -------------------------------------------------------------------

_LIVE_SELECTION = re.compile(r"-m\s*=?\s*[\"']?live|PYTEST_ADDOPTS")
_MARKER_FLAG = re.compile(r"(^|\s)-m\b|PYTEST_ADDOPTS")


def ci_runs_live(text: str) -> bool:
    return bool(_LIVE_SELECTION.search(text))


def test_ci_does_not_run_live_tests() -> None:
    """No workflow in this repo selects live tests.

    The caller workflows delegate to awkit-ci, so this only checks what is visible here; the
    live-skip collection hook in conftest is the real backstop.
    """
    workflows = [
        *(ROOT / ".github" / "workflows").glob("*.yml"),
        *(ROOT / ".github" / "workflows").glob("*.yaml"),
    ]
    assert workflows
    assert [w.name for w in workflows if ci_runs_live(w.read_text(encoding="utf-8"))] == []


def test_ci_live_checker_negative_cases() -> None:
    assert ci_runs_live("run: pytest -m live")
    assert ci_runs_live("run: pytest -m='live'")
    assert ci_runs_live("env:\n  PYTEST_ADDOPTS: x")
    assert not ci_runs_live("run: pytest -m 'not live'")


def _makefile() -> str:
    return (ROOT / "Makefile").read_text(encoding="utf-8")


def _recipe(makefile: str, target: str) -> str:
    lines = makefile.splitlines()
    starts = [i for i, ln in enumerate(lines) if re.match(rf"{re.escape(target)}:(\s|$)", ln)]
    assert starts, f"Makefile has no `{target}:` rule"
    start = starts[0]
    body: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        body.append(line)
    return "\n".join(body)


def test_makefile_test_recipe_has_no_marker_override() -> None:
    recipe = _recipe(_makefile(), "test")
    assert recipe
    assert not _MARKER_FLAG.search(recipe)


def test_makefile_verify_runs_every_check_in_order() -> None:
    makefile = _makefile()
    line = next(ln for ln in makefile.splitlines() if ln.startswith("verify:"))
    prereqs = line.split(":")[1].split()
    assert prereqs == ["lint", "fmt-check", "typecheck", "test", "mdlint"]
    for name in prereqs:
        assert re.search(rf"^{re.escape(name)}:", makefile, re.M), f"missing rule {name}:"


def test_makefile_uses_locked_uv_run() -> None:
    recipes = [ln for ln in _makefile().splitlines() if "uv run" in ln]
    assert recipes
    assert all("uv run --locked " in ln for ln in recipes)


def test_version_matches_pyproject() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert review_watch.__version__ == cfg["project"]["version"]
    assert review_watch.__version__ == importlib.metadata.version("review-watch")


def test_version_falls_back_when_metadata_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError

    monkeypatch.setattr(importlib.metadata, "version", missing)
    try:
        assert importlib.reload(review_watch).__version__ == "0+unknown"
    finally:
        monkeypatch.undo()
        importlib.reload(review_watch)
    assert review_watch.__version__ == importlib.metadata.version("review-watch")


# --- isolation -------------------------------------------------------------------------


def test_tests_run_with_isolated_home(isolated_home: Path) -> None:
    assert Path(os.environ["HOME"]) == isolated_home
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        assert Path(os.environ[var]).is_relative_to(isolated_home)
    assert os.environ["GIT_CONFIG_GLOBAL"].startswith(str(isolated_home))
    assert "TMUX" not in os.environ


_STRIPPED = (
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    "GIT_SSH_COMMAND",
    "GIT_EDITOR",
    "GIT_SEQUENCE_EDITOR",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_EXEC_PATH",
    "SSH_AUTH_SOCK",
    "TMUX",
    "TMUX_PANE",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GLAB_TOKEN",
    "GH_HOST",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CONFIG_DIR",
)

_ISOLATION_CHECK = f"""
import os
from pathlib import Path

def test_isolated(isolated_home):
    for name in {_STRIPPED!r}:
        assert name not in os.environ, name
    for var in ("GH_CONFIG_DIR", "GLAB_CONFIG_DIR", "GNUPGHOME", "XDG_RUNTIME_DIR", "TMUX_TMPDIR"):
        assert Path(os.environ[var]).is_relative_to(isolated_home), var
    assert (Path(os.environ["XDG_RUNTIME_DIR"]).stat().st_mode & 0o777) == 0o700
    assert os.environ["GIT_CONFIG_SYSTEM"] == "/dev/null"
    assert os.environ["GIT_CEILING_DIRECTORIES"] == str(isolated_home.parent)
"""


def test_isolation_strips_inherited_tool_state(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in _STRIPPED:
        monkeypatch.setenv(name, "leaked")
    pytester.makeconftest(CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(_ISOLATION_CHECK)
    pytester.runpytest_inprocess().assert_outcomes(passed=1)


# --- exec guard ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["crontab", "-l"],
        ["/usr/bin/crontab", "-l"],
        ["tmux", "ls"],
        ["ssh-add", "-l"],
        ["launchctl", "list"],
    ],
)
def test_guard_refuses_state_changing_tools(argv: list[str]) -> None:
    with pytest.raises(AssertionError, match="must not run"):
        subprocess.run(argv, check=False)


def test_guard_refuses_shell_string_and_executable() -> None:
    with pytest.raises(AssertionError):
        subprocess.run("crontab -l", shell=True, check=False)
    with pytest.raises(AssertionError):
        subprocess.run(["x"], executable="/usr/bin/tmux", check=False)


@pytest.mark.parametrize(
    "argv",
    [["sh", "-c", "crontab -l"], ["env", "tmux", "ls"], ["nohup", "crontab", "-l"]],
)
def test_guard_refuses_wrapped_tools(argv: list[str]) -> None:
    with pytest.raises(AssertionError, match="must not run"):
        subprocess.run(argv, check=False)


@pytest.mark.parametrize(
    "command", ["crontab -l", "FOO=1 crontab -l", "cd x && tmux ls", "true;launchctl list"]
)
def test_guard_refuses_shell_commands(command: str) -> None:
    with pytest.raises(AssertionError, match="must not run"):
        subprocess.run(command, shell=True, check=False)
    with pytest.raises(AssertionError, match="must not run"):
        subprocess.run([command], shell=True, check=False)


def test_guard_allows_benign_wrapped_command() -> None:
    assert subprocess.run(["sh", "-c", "true"], check=False).returncode == 0


def test_guard_allows_ordinary_programs() -> None:
    assert subprocess.run(["true"], check=False).returncode == 0
