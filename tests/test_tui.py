"""``browse``: start checks, the result file and a real terminal (#36).

The pilot tests of the screens are in ``test_tui_app.py``; this file needs no terminal emulation
except the two tests that run the program under a pseudo terminal.
"""

from __future__ import annotations

import json
import os
import pty
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import tui, tuiapp
from review_watch.errors import CliError
from review_watch.store import Store
from review_watch.tui import BrowseResult, DoneAction, result_path, write_result_file
from tests.faketools import Toolbox
from tests.post_harness import PEnv
from tests.schema_helpers import errors as schema_errors
from tests.test_human_actions import make_henv, shell_for_hooks  # noqa: F401

ITEM = "rw-aaaaaaab"
ROUND = "rw-aaaaaaab#1"


def valid(doc: Any) -> list[str]:
    return schema_errors(doc, "cli/browse-result")


# --- the result file --------------------------------------------------------------------------


def test_the_document_matches_the_schema_for_each_intent() -> None:
    done = (DoneAction("accept", ROUND, 0), DoneAction("reject", ITEM, 20))
    for intent in ("open", "back", "done"):
        doc = BrowseResult(intent, (ROUND, ITEM), done).document()
        assert valid(doc) == [] and doc["intent"] == intent


def test_the_document_holds_only_valid_ids_and_documented_fields() -> None:
    hostile = BrowseResult(
        "open",
        ("rw-aaaaaaab\n", ROUND, "../etc/passwd", "\x1b[31m"),
        (DoneAction("accept", "x\x1b]52;c;AAAA\x07", 0), DoneAction("bogus", ITEM, 0)),
    )
    doc = hostile.document()
    assert doc == {"intent": "open", "selected": [ROUND], "done": []}


def test_an_unknown_intent_is_refused() -> None:
    with pytest.raises(ValueError):
        BrowseResult("quit").document()


def test_the_done_list_is_bounded() -> None:
    many = tuple(DoneAction("rerun", ITEM, 0) for _ in range(5000))
    assert len(BrowseResult("done", (), many).document()["done"]) == tui.MAX_DONE


def test_written_private_atomic_and_without_leftovers(tmp_path: Path) -> None:
    tmp_path = tmp_path / "out"
    tmp_path.mkdir()
    path = result_path(str(tmp_path / "r.json"))
    write_result_file(path, BrowseResult("open", (ROUND,)))
    assert json.loads(path.read_text()) == {"intent": "open", "selected": [ROUND], "done": []}
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]
    write_result_file(path, BrowseResult("back"))  # a later run replaces it
    assert json.loads(path.read_text())["intent"] == "back"


def test_a_symlink_at_the_target_is_replaced_never_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "r.json"
    link.symlink_to(victim)
    write_result_file(result_path(str(link)), BrowseResult("back"))
    assert victim.read_text() == "keep"
    assert not link.is_symlink() and json.loads(link.read_text())["intent"] == "back"


@pytest.mark.parametrize(
    "text",
    ["", "\x00", "a\nb", "x\x1b[2Jy", "a‮b", "/", ".", "..", "q" * 5000, "out/", "dir//", "a/b/./"],
)
def test_unusable_paths_are_usage_errors(text: str) -> None:
    with pytest.raises(CliError) as caught:
        result_path(text)
    assert caught.value.code == "usage"


def test_a_trailing_slash_never_names_an_existing_file(tmp_path: Path) -> None:
    existing = tmp_path / "out"
    existing.write_text("keep")
    with pytest.raises(CliError) as caught:
        result_path(str(existing) + "/")
    assert caught.value.code == "usage" and existing.read_text() == "keep"


def test_a_directory_target_or_a_missing_parent_is_a_usage_error(tmp_path: Path) -> None:
    for text in (str(tmp_path), str(tmp_path / "missing" / "r.json")):
        with pytest.raises(CliError) as caught:
            result_path(text)
        assert caught.value.code == "usage"
    plain = tmp_path / "file"
    plain.write_text("x")
    with pytest.raises(CliError):
        result_path(str(plain / "r.json"))  # the parent is a file


def test_a_relative_path_is_taken_against_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert result_path("r.json") == tmp_path / "r.json"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_an_unwritable_directory_is_exit_12_and_leaves_nothing(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    path = result_path(str(locked / "r.json"))
    locked.chmod(0o500)
    try:
        with pytest.raises(CliError) as caught:
            write_result_file(path, BrowseResult("back"))
    finally:
        locked.chmod(0o700)
    assert caught.value.code == "failed" and list(locked.iterdir()) == []


def test_a_target_that_turns_into_a_directory_is_exit_12_and_leaves_no_temp(
    tmp_path: Path,
) -> None:
    tmp_path = tmp_path / "out"
    tmp_path.mkdir()
    path = result_path(str(tmp_path / "r.json"))
    path.mkdir()
    with pytest.raises(CliError) as caught:
        write_result_file(path, BrowseResult("back"))
    assert caught.value.code == "failed"
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]


# --- starting ------------------------------------------------------------------------------


@pytest.fixture
def w(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[PEnv]:
    env = make_henv(tmp_path, fake_tools, monkeypatch, capsys)
    yield env
    env.f.db.close()


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tui, "_have_terminal", lambda: True)


def never_run(*_a: Any, **_k: Any) -> BrowseResult:
    raise AssertionError("the browser must not start")


def test_without_a_terminal_it_exits_2_before_anything_else(
    w: PEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tuiapp, "run", never_run)
    out = tmp_path / "r.json"
    code, body, _ = w.cli("browse", "--result-file", str(out), "--json")
    assert code == 2 and json.loads(body)["error"]["code"] == "usage"
    assert not out.exists()


def test_without_the_extra_it_exits_12_tool_missing(
    w: PEnv, terminal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "textual", None)  # an import now fails
    code, body, _ = w.cli("browse", "--json")
    err = json.loads(body)["error"]
    assert code == 12 and err["code"] == "tool_missing" and err["details"]["tool"] == "textual"


def test_a_bad_result_path_is_usage_before_the_browser(
    w: PEnv, terminal: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tuiapp, "run", never_run)
    code, _, _ = w.cli("browse", "--result-file", str(tmp_path / "no" / "r.json"), "--json")
    assert code == 2


def test_a_malformed_focus_is_usage_and_an_unknown_one_is_not_found(
    w: PEnv, terminal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tuiapp, "run", never_run)
    assert w.cli("browse", "--focus", "nonsense", "--json")[0] == 2
    code, body, _ = w.cli("browse", "--focus", "rw-zzzzzzzz", "--json")
    assert code in (10, 21), body


def test_the_command_writes_the_result_file_only_when_asked_and_only_on_a_normal_end(
    w: PEnv, terminal: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = BrowseResult("open", (w.rid,), (DoneAction("rerun", w.item, 0),))
    seen: dict[str, Any] = {}

    def fake_run(backend: Any, *, focus: str | None, show_all: bool) -> BrowseResult:
        seen.update(focus=focus, show_all=show_all, actor=backend.actor)
        return result

    monkeypatch.setattr(tuiapp, "run", fake_run)
    out = tmp_path / "r.json"
    code, body, _ = w.cli("browse", "--focus", w.rid, "--all", "--actor", "human:me", "--json")
    assert code == 0 and not out.exists()  # not asked: nothing written
    assert valid(json.loads(body)) == []
    assert seen == {"focus": w.rid, "show_all": True, "actor": "human:me"}
    code, _, _ = w.cli("browse", "--result-file", str(out), "--actor", "human:me", "--json")
    assert code == 0 and json.loads(out.read_text()) == result.document()
    out.unlink()

    def interrupted(*_a: Any, **_k: Any) -> BrowseResult:
        raise KeyboardInterrupt

    monkeypatch.setattr(tuiapp, "run", interrupted)
    code, _, _ = w.cli("browse", "--result-file", str(out), "--actor", "human:me", "--json")
    assert code == 130 and not out.exists()


def test_browse_takes_no_hook_flag(w: PEnv, terminal: None) -> None:
    assert w.cli("browse", "--hook", "post-post=true", "--json")[0] == 2


# --- a real terminal -----------------------------------------------------------------------


class Pty:
    """The program under a pseudo terminal; only this process is ever signaled."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        self.master, slave = pty.openpty()
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        self.output = b""

    def read_until(self, needle: bytes, timeout: float = 30.0) -> bool:
        end = time.monotonic() + timeout
        while needle not in self.output and time.monotonic() < end:
            ready, _, _ = select.select([self.master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.output += chunk
        return needle in self.output

    def drain(self) -> None:
        while True:
            ready, _, _ = select.select([self.master], [], [], 0.1)
            if not ready:
                return
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return
            if not chunk:
                return
            self.output += chunk

    def finish(self, timeout: float = 30.0) -> int:
        """Read the output while waiting: a full pty buffer would block the program."""
        end = time.monotonic() + timeout
        try:
            while self.proc.poll() is None and time.monotonic() < end:
                self.read_until(b"\x00never", timeout=0.3)
            code = self.proc.wait(timeout=max(0.1, end - time.monotonic()))
        finally:
            self.drain()
            os.close(self.master)
        return code

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()  # the exact child this test started
            self.proc.wait(timeout=10)
        try:
            os.close(self.master)
        except OSError:
            pass


@pytest.fixture
def program(tmp_path: Path) -> Iterator[Callable[..., Pty]]:
    config = tmp_path / "config.yaml"
    config.write_text("hosts:\n  - git.example.com\n", encoding="utf-8")
    state = tmp_path / "xdg-state"
    state.mkdir(mode=0o700)
    Store.open(state / "review-watch").close()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(state),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "TERM": "xterm-256color",
        "LC_ALL": "C.UTF-8",
        "COLUMNS": "100",
        "LINES": "30",
    }
    (tmp_path / "home").mkdir()
    started: list[Pty] = []

    def start(*args: str) -> Pty:
        argv = [sys.executable, "-m", "review_watch", "browse", "--config", str(config), *args]
        item = Pty(argv, env)
        started.append(item)
        return item

    yield start
    for each in started:
        each.close()


ALT_SCREEN_ON = b"\x1b[?1049h"
ALT_SCREEN_OFF = b"\x1b[?1049l"


def test_a_real_terminal_q_leaves_the_screen_restored_and_writes_the_result(
    program: Callable[..., Pty], tmp_path: Path
) -> None:
    out = tmp_path / "r.json"
    run = program("--actor", "human:me", "--result-file", str(out))
    assert run.read_until(ALT_SCREEN_ON)
    time.sleep(1.0)  # let the first frame and the key handlers come up
    os.write(run.master, b"q")
    assert run.finish() == 0
    assert ALT_SCREEN_OFF in run.output
    assert json.loads(out.read_text()) == {"intent": "back", "selected": [], "done": []}


def test_sigterm_restores_the_terminal_exits_143_and_writes_no_result(
    program: Callable[..., Pty], tmp_path: Path
) -> None:
    out = tmp_path / "r.json"
    run = program("--actor", "human:me", "--result-file", str(out))
    assert run.read_until(ALT_SCREEN_ON)
    time.sleep(1.0)
    run.proc.send_signal(signal.SIGTERM)  # the exact child this test started
    assert run.finish() == 143
    assert ALT_SCREEN_OFF in run.output
    assert not out.exists()


def test_sighup_restores_the_terminal_and_exits_129(program: Callable[..., Pty]) -> None:
    run = program("--actor", "human:me")
    assert run.read_until(ALT_SCREEN_ON)
    time.sleep(1.0)
    run.proc.send_signal(signal.SIGHUP)  # what a closing terminal window sends
    assert run.finish() == 129
    assert ALT_SCREEN_OFF in run.output


def test_no_terminal_at_all_exits_2_with_no_hang(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("hosts:\n  - git.example.com\n", encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "s")}
    done = subprocess.run(
        [sys.executable, "-m", "review_watch", "browse", "--config", str(config), "--json"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert done.returncode == 2
    assert json.loads(done.stdout)["error"]["code"] == "usage"


def test_e_hands_the_real_terminal_to_the_editor_and_takes_it_back(
    w: PEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "editor-saw"
    editor = tmp_path / "editor.py"
    editor.write_text(
        f"import os, sys\nopen({str(marker)!r}, 'w').write(f'{{os.isatty(0)}} {{os.isatty(1)}}')\n"
    )
    out = tmp_path / "r.json"
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "XDG_STATE_HOME")}
    env.update(
        XDG_CONFIG_HOME=str(tmp_path / "xdg-config"),
        TERM="xterm-256color",
        LC_ALL="C.UTF-8",
        EDITOR=f"{sys.executable} {editor}",
    )
    argv = [sys.executable, "-m", "review_watch", "browse", "--config", str(w.cli.config)]
    run = Pty([*argv, "--actor", "human:me", "--result-file", str(out)], env)
    try:
        assert run.read_until(ALT_SCREEN_ON)
        time.sleep(1.5)
        os.write(run.master, b"e")
        assert run.read_until(b"Press Enter to return"), run.output[-500:]
        assert run.output.count(ALT_SCREEN_OFF) >= 1  # the screen was given back first
        os.write(run.master, b"\r")
        time.sleep(1.0)
        os.write(run.master, b"q")
        assert run.finish() == 0
    finally:
        run.close()
    assert marker.read_text() == "True True"  # the editor had a terminal on stdin and stdout
    doc = json.loads(out.read_text())
    assert doc["intent"] == "done"
    assert [(d["action"], d["exit_code"]) for d in doc["done"]] == [("edit", 0)]
    assert valid(doc) == []


BASE_INSTALL_SCRIPT = """\
import importlib.abc, sys


class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("textual", "rich"):
            raise ImportError("blocked: " + name)
        return None


sys.meta_path.insert(0, Block())
import review_watch.cli, review_watch.tui  # noqa: E401
from review_watch.errors import CliError

assert not [m for m in sys.modules if m.split(".")[0] in ("textual", "rich")], "imported"
assert "review_watch.tuiapp" not in sys.modules
try:
    review_watch.tui._require_textual()
except CliError as error:
    assert error.code == "tool_missing" and error.exit_code == 12, error
else:
    raise SystemExit("textual was found")
print("ok")
"""


def test_a_base_install_never_imports_textual(tmp_path: Path) -> None:
    import subprocess

    env = {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "PATH": os.environ["PATH"],
    }
    done = subprocess.run(
        [sys.executable, "-I", "-c", BASE_INSTALL_SCRIPT],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr
