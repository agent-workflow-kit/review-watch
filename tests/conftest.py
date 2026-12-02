"""Shared pytest fixtures. Fakes for sibling tools are owned by their own issues."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.faketools import Toolbox

pytest_plugins = ["pytester", "tests.fakegateway", "tests.validate_harness"]

# Variables that point real tools (tmux, git, ssh, gh, glab, gpg, editors, XDG-aware programs)
# at the user's state or credentials.
_REAL_STATE_VARS = (
    "TMUX",
    "TMUX_PANE",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_EXEC_PATH",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_SSH_COMMAND",
    "GIT_EDITOR",
    "GIT_SEQUENCE_EDITOR",
    "SSH_AUTH_SOCK",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GLAB_TOKEN",
    "GH_HOST",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CONFIG_DIR",
    "VISUAL",
    "EDITOR",
)
_REAL_STATE_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

# Tools that change user state outside the sandbox: refused at spawn, matched by basename.
STATE_CHANGING_TOOLS = frozenset({"crontab", "tmux", "ssh-add", "launchctl"})


@pytest.fixture(autouse=True)
def isolated_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Point HOME, XDG dirs and tool config at a private temp dir for every test.

    Programs never fall back to the real home: HOME is always set, never unset.
    """
    home = tmp_path_factory.mktemp("home")
    dirs = {
        "config": home / ".config",
        "state": home / ".local/state",
        "data": home / ".local/share",
        "cache": home / ".cache",
        "gh": home / ".config/gh",
        "glab": home / ".config/glab-cli",
        "gnupg": home / ".gnupg",
        "run": home / "run",
        "tmux": home / "tmux",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    for private in (dirs["run"], dirs["gnupg"], dirs["tmux"]):
        private.chmod(0o700)
    for name in list(os.environ):
        if name in _REAL_STATE_VARS or name.startswith(_REAL_STATE_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(dirs["config"]))
    monkeypatch.setenv("XDG_STATE_HOME", str(dirs["state"]))
    monkeypatch.setenv("XDG_DATA_HOME", str(dirs["data"]))
    monkeypatch.setenv("XDG_CACHE_HOME", str(dirs["cache"]))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(dirs["run"]))
    monkeypatch.setenv("TMUX_TMPDIR", str(dirs["tmux"]))
    monkeypatch.setenv("GH_CONFIG_DIR", str(dirs["gh"]))
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(dirs["glab"]))
    monkeypatch.setenv("GNUPGHOME", str(dirs["gnupg"]))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(home.parent))
    return home


@pytest.fixture
def fake_tools(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Toolbox:
    """A private bin dir for fake sibling tools, the only entry of PATH (see tests/faketools.py)."""
    box = Toolbox(tmp_path_factory.mktemp("faketools"))
    monkeypatch.setenv("PATH", str(box.bin_dir))
    return box


@pytest.fixture
def fake_tools_with_system_path(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Toolbox:
    """As ``fake_tools``, with the inherited PATH kept behind the fakes (tests that need git)."""
    box = Toolbox(tmp_path_factory.mktemp("faketools"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(box.bin_dir), os.environ.get("PATH", "")]))
    return box


def _program_basename(arg: object) -> str | None:
    if isinstance(arg, (str, bytes, os.PathLike)):
        return Path(os.fsdecode(arg)).name.lower()
    return None


# Programs that run another program given as a later argument.
_WRAPPER_PROGRAMS = frozenset(
    {"sh", "bash", "zsh", "dash", "env", "nohup", "sudo", "command", "xargs", "exec", "time",
     "timeout", "nice"}
)  # fmt: skip
_COMMAND_SEPARATORS = re.compile(r"[\s;&|]+")


def _scan_text(text: str) -> str | None:
    """First state-changing tool named by any command word in a shell-ish string."""
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    for word in words:
        for piece in _COMMAND_SEPARATORS.split(word):
            name = Path(piece).name.lower() if piece else None
            if name in STATE_CHANGING_TOOLS:
                return name
    return None


def _scan_tokens(tokens: list[str]) -> str | None:
    for token in tokens:
        if (name := _scan_text(token)) is not None:
            return name
    return None


def refuse_state_changing_tool(
    args: object, shell: bool = False, executable: object = None
) -> None:
    """Raise AssertionError when a spawn would run crontab, tmux, ssh-add or launchctl.

    Backstop only: it hooks subprocess.Popen (so run/check_output/call too). Shell strings,
    shell=True lists and wrapper programs (sh -c, env, nohup, sudo, ...) are scanned token by
    token, so it errs toward refusing. os.system and os.exec* are covered only by the AST
    import test in test_layout.py.
    """
    found: str | None = None
    candidates: list[object] = [executable]
    tokens: list[str] = []
    if isinstance(args, (list, tuple)):
        candidates.append(args[0] if args else None)
        tokens = [os.fsdecode(a) for a in args if isinstance(a, (str, bytes, os.PathLike))]
        head = _program_basename(args[0]) if args else None
        if shell or head in _WRAPPER_PROGRAMS:
            found = _scan_tokens(tokens)
    elif isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        if shell:
            found = _scan_text(text)
        else:
            candidates.append(args)
    for candidate in candidates:
        if found is None and candidate is not None:
            name = _program_basename(candidate)
            if name in STATE_CHANGING_TOOLS:
                found = name
    if found is not None:
        raise AssertionError(f"tests must not run {found!r}; use a fake from the gateway")


@pytest.fixture(autouse=True)
def no_state_changing_tools(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Refuse to spawn state-changing tools, in `live` tests too (the live suite never needs them:
    its children get a private HOME and TMUX_TMPDIR, and it never installs a crontab)."""
    original = subprocess.Popen.__init__

    def guarded(self: Any, *args: Any, **kwargs: Any) -> None:
        popen_args = args[0] if args else kwargs.get("args")
        shell = bool(kwargs.get("shell", args[8] if len(args) > 8 else False))
        executable = kwargs.get("executable", args[2] if len(args) > 2 else None)
        refuse_state_changing_tool(popen_args, shell, executable)
        original(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)
    yield


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip `live` tests unless REVIEW_WATCH_LIVE=1, even when -m or PYTEST_ADDOPTS selects them."""
    if os.environ.get("REVIEW_WATCH_LIVE") == "1":
        return
    skip = pytest.mark.skip(reason="live tests need REVIEW_WATCH_LIVE=1")
    for item in items:
        if item.get_closest_marker("live"):
            item.add_marker(skip)
