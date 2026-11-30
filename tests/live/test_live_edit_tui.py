"""Real editors, a real terminal handoff and the real Textual browser on a Linux pseudo-terminal
(comments of PR #96 and the TUI PR #36). macOS and iTerm checks are not automated: they are the
checklist of #38. `code --wait` and nano need a desktop or an interactive session and are in the
manual list of docs/live-tests.md.
"""

from __future__ import annotations

import shutil
import signal
import time

import pytest

from tests.live.ptyrun import PtySession
from tests.live.seeded import Seeded, seed_drafted_round
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
ALT_ON, ALT_OFF = "\x1b[?1049h", "\x1b[?1049l"
HUMAN = ["--actor", "human:live"]


def revisions(world: LiveWorld, seeded: Seeded) -> int:
    shown = parse_json(world.rw("show", seeded.round_id, "--no-refresh", "--json"))
    return len(shown["revisions"])


def need_vim() -> str:
    vim = shutil.which("vim")
    if vim is None:
        pytest.skip("vim is not installed")
    return vim


def test_edit_with_a_real_vim_stores_a_new_revision(world: LiveWorld) -> None:
    """PR #96: a real editor on a real TTY; the edit comes back as revision 2."""
    vim = need_vim()
    seeded = seed_drafted_round(world, world.factory())
    session = PtySession(
        world.rw_argv("edit", seeded.round_id, *HUMAN),
        world.env(extra={"EDITOR": f"{vim} -N -u NONE -n -i NONE", "VISUAL": ""}), world.work,
        cleanup=world.cleanup,
    )  # fmt: skip
    time.sleep(2.0)
    session.read(1.0)
    session.send("\x1b:%s/A review\\./Edited by the live suite/e\r")
    time.sleep(0.5)
    session.send(":wq\r")
    result = session.finish(60)
    assert result.code == 0, (result.code, result.output[-500:])
    assert revisions(world, seeded) == 2


def test_a_non_blocking_editor_stores_nothing_and_the_message_says_so(world: LiveWorld) -> None:
    """PR #96: an editor that returns at once looks unchanged (like `code` without `--wait`)."""
    seeded = seed_drafted_round(world, world.factory())
    session = PtySession(
        world.rw_argv("edit", seeded.round_id, *HUMAN),
        world.env(extra={"EDITOR": "/bin/true", "VISUAL": ""}),
        world.work,
        cleanup=world.cleanup,
    )
    result = session.finish(60)
    assert result.timed_out is False, result.output
    assert revisions(world, seeded) == 1
    assert result.code == 0, (result.code, result.output)
    assert "unchanged" in result.output.lower(), "the message must say the file is unchanged"


def test_the_editors_stdout_goes_to_stderr_when_stdout_is_a_pipe(world: LiveWorld) -> None:
    """PR #96: with stdout piped, the editor's own output must not corrupt the `--json` answer."""
    seeded = seed_drafted_round(world, world.factory())
    session = PtySession(
        world.rw_argv("edit", seeded.round_id, *HUMAN, "--json"),
        world.env(extra={"EDITOR": "/bin/echo EDITOR-OUT", "VISUAL": ""}),
        world.work,
        stdout_pipe=True,
        cleanup=world.cleanup,
    )  # fmt: skip
    result = session.finish(60)
    assert "EDITOR-OUT" not in result.stdout, result.stdout
    assert "EDITOR-OUT" in result.output, "the editor's output must reach stderr"
    assert result.stdout.strip() == "" or result.stdout.lstrip().startswith("{")


@pytest.mark.parametrize(
    ("action", "code"),
    [("q", 0), ("\x11", 0), (signal.SIGTERM, 143), (signal.SIGHUP, 129)],
    ids=["q", "ctrl-q", "sigterm", "sighup"],
)
def test_browse_exits_and_restores_the_terminal(
    world: LiveWorld, action: object, code: int
) -> None:
    """TUI PR #36 (Linux pty half; macOS is #38): `q` and ctrl+q exit 0, SIGTERM exits 143 and
    SIGHUP 129, and the alternate screen is left in every case."""
    seeded = seed_drafted_round(world, world.factory())
    del seeded
    session = PtySession(world.rw_argv("browse"), world.env(), world.work, cleanup=world.cleanup)
    assert session.wait_for(ALT_ON, 30), session.read(1)
    time.sleep(1.5)
    if isinstance(action, str):
        session.send(action)
    else:
        session.signal_child(action)  # type: ignore[arg-type]
    result = session.finish(30)
    assert result.code == code and not result.timed_out, (result.code, result.output[-300:])
    assert ALT_OFF in result.output, "the terminal must leave the alternate screen"


def test_browse_hands_the_terminal_to_a_real_editor_and_takes_it_back(world: LiveWorld) -> None:
    """TUI PR #36: `e` suspends the TUI for a real editor and restores it (Linux pty)."""
    vim = need_vim()
    seeded = seed_drafted_round(world, world.factory())
    session = PtySession(
        world.rw_argv("browse"),
        world.env(extra={"EDITOR": f"{vim} -N -u NONE -n -i NONE", "VISUAL": ""}),
        world.work,
        cleanup=world.cleanup,
    )
    assert session.wait_for(ALT_ON, 30)
    time.sleep(2.0)
    session.send("e")
    time.sleep(3.0)
    session.send("\x1b:q!\r")
    # review-watch pauses for Enter after the editor ("Press Enter to return to review-watch").
    assert session.wait_for("Press Enter", 30), session.read(1)
    session.send("\r")
    time.sleep(2.0)
    session.send("q")
    result = session.finish(30)
    assert result.code == 0, (result.code, result.output[-300:])
    assert result.output.count(ALT_ON) >= 2, "the TUI must re-enter its screen after the editor"
    assert revisions(world, seeded) == 1
