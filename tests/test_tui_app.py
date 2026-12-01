"""The Textual browser (#36): pilot tests with a scripted backend (every key, hostile text) and
with the real handlers over the fake tools (the accept dialog, plan binding, human-only)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from review_watch import tuiapp
from review_watch.config import load_config
from review_watch.errors import CliError
from review_watch.tui import BrowseResult, CliBackend, DoneAction, Outcome
from review_watch.tuiapp import BrowseApp
from tests.faketools import Toolbox
from tests.post_harness import H2, HUMAN, PEnv
from tests.test_human_actions import (  # noqa: F401
    ctl_calls,
    escalate,
    make_henv,
    shell_for_hooks,
)
from tests.tui_harness import (
    ITEM,
    ROUND,
    SHA,
    FakeBackend,
    Suspender,
    drive,
    item_doc,
    press,
    screen_text,
    settle,
)

Scene = Pilot[BrowseResult]

HOSTILE_TITLE = "[b]bold[/b] [link=https://evil.example]click[/link] [@click=app.quit]quit[/]"
HOSTILE_BODY = "\x1b]52;c;ZXZpbA==\x07\x1b[31mred\x1b]0;pwned\x07 ‮gnp.exe\n[@click=app.quit]x"


def draft(findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if findings is None:
        findings = [
            {"id": "f1", "path": "a/b.py", "line": 3, "title": HOSTILE_TITLE, "body": HOSTILE_BODY}
        ]
    return {"draft_id": "x", "event": "comment", "body": HOSTILE_TITLE, "findings": findings}


SESSION_ITEM = item_doc(
    round_state="escalated", round_kw={"escalation_kind": "session", "queue_reason": None}
)
SESSION_ITEM_PRE_RUN = item_doc(round_state="escalated", round_kw={"escalation_kind": "pre_run"})


def listing(*items: dict[str, Any]) -> dict[str, Any]:
    return {"items": list(items) or [item_doc()], "truncated": False}


def plan_outcome(*lines: str, **data: Any) -> Outcome:
    doc = {"dry_run": True, "approve": False, "origin": "human", "plan_sha256": SHA, "plan": {}}
    doc.update(data)
    return Outcome(0, doc, list(lines))


def scripts(**more: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"list": listing(), "show": draft()}
    base.update(more)
    return base


# --- untrusted text ----------------------------------


def test_hostile_text_renders_as_plain_marked_text_and_a_click_does_not_run_markup() -> None:
    backend = FakeBackend(scripts())
    seen: dict[str, str] = {}

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        findings = app.query_one("#findings", OptionList)
        seen["row"] = findings.get_option_at_index(0).prompt.plain  # type: ignore[union-attr]
        seen["detail"] = screen_text(app)
        await pilot.click("#findings")  # the row text holds a click action: it must stay text
        await press(pilot, app, "enter")
        await settle(pilot, app)
        seen["dialog"] = screen_text(app)
        assert app.is_running

    drive(backend, scenario)
    assert "[b]bold[/b]" in seen["row"] and "[@click=app.quit]" in seen["row"]
    assert "[link=https://evil.example]" in seen["detail"]
    dialog = seen["dialog"]
    assert "\x1b" not in dialog and "\x07" not in dialog and "‮" not in dialog
    assert "\\u001b" in dialog and "\\u0007" in dialog and "<U+202E>" in dialog


def test_item_fields_from_the_store_are_sanitized_too() -> None:
    nasty = item_doc(pr="x\x1b[2J‮y")
    backend = FakeBackend(scripts(list=listing(nasty), show=draft([])))
    seen: list[str] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        row = app.query_one("#items", OptionList).get_option_at_index(0).prompt.plain  # type: ignore[union-attr]
        seen.extend([row, screen_text(app)])

    drive(backend, scenario)
    assert all("\x1b" not in t and "‮" not in t for t in seen)
    assert "<U+001B>" in seen[0]


# --- one test per key ----------------------------------


def run_keys(backend: FakeBackend, *keys: str, suspender: Suspender | None = None) -> BrowseApp:
    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, *keys)
        await settle(pilot, app)

    return drive(backend, scenario, suspender=suspender)


def test_q_quits_back_when_nothing_was_done() -> None:
    app = run_keys(FakeBackend(scripts()), "q")
    assert app.return_value == BrowseResult("back", (), ())


def test_o_opens_the_selected_round_and_quits() -> None:
    app = run_keys(FakeBackend(scripts()), "o")
    assert app.return_value == BrowseResult("open", (ROUND,), ())


def test_o_on_an_item_without_a_round_selects_the_item() -> None:
    backend = FakeBackend(scripts(list=listing(item_doc(round_state=None))))
    assert run_keys(backend, "o").return_value == BrowseResult("open", (ITEM,), ())


def test_question_mark_shows_the_keys() -> None:
    seen: list[str] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "question_mark")
        await settle(pilot, app)
        seen.append(screen_text(app))
        await press(pilot, app, "escape")
        await settle(pilot, app)
        assert len(app.screen_stack) == 1

    drive(FakeBackend(scripts()), scenario)
    assert "accept" in seen[0] and "reject" in seen[0]


def test_slash_filters_the_list_and_empty_clears_it() -> None:
    other = item_doc(state="posted", round_state="posted")
    other["id"] = "rw-aaaaaaac"
    backend = FakeBackend(scripts(list=listing(item_doc(), other)))
    counts: list[int] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        items = app.query_one("#items", OptionList)
        counts.append(items.option_count)
        await press(pilot, app, "slash", *"aaaaaaac", "enter")
        await settle(pilot, app)
        counts.append(items.option_count)
        await press(pilot, app, "slash", "enter")
        await settle(pilot, app)
        counts.append(items.option_count)

    drive(backend, scenario)
    assert counts == [2, 1, 2]


def test_r_refreshes_with_list_and_show_no_refresh_only() -> None:
    backend = FakeBackend(scripts())
    run_keys(backend, "r")
    assert backend.commands().count("list") == 2
    assert all(
        "--no-refresh" in argv for c, argv in backend.calls if c == "show"
    )  # never a refreshing read


def test_s_toggles_skipped_items() -> None:
    backend = FakeBackend(scripts())
    run_keys(backend, "s")
    lists = [argv for c, argv in backend.calls if c == "list"]
    assert "--all" not in lists[0] and "--all" in lists[1]


def test_enter_opens_the_finding_in_full() -> None:
    long_body = "word " * 4000 + "THE-END"
    backend = FakeBackend(scripts(show=draft([{"id": "f", "path": "p", "body": long_body}])))
    seen: list[str] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "tab", "enter")
        await settle(pilot, app)
        seen.append(screen_text(app))

    drive(backend, scenario)
    assert "THE-END" in seen[0]


def test_a_shows_the_plan_in_full_and_a_scroll_and_runs_accept_yes_with_the_plan_sha() -> None:
    ten_k = ("finding " * 1400)[:10240] + "LAST-LINE"
    lines = ["plan for " + ROUND, "finding: " + ten_k, "plan_sha256 " + SHA]
    backend = FakeBackend(scripts(accept=lambda argv: plan_outcome(*lines)))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "a")
        await settle(pilot, app)
        seen["text"] = screen_text(app)
        scroll = app.screen.query_one("#dialog-scroll")
        seen["max"] = scroll.max_scroll_y
        await press(pilot, app, "pagedown")
        await settle(pilot, app)
        seen["moved"] = scroll.scroll_y
        await press(pilot, app, "y")
        await settle(pilot, app)

    app = drive(backend, scenario, size=(100, 20))
    assert "LAST-LINE" in seen["text"] and SHA in seen["text"]
    assert seen["max"] > 0 and seen["moved"] > 0  # the dialog scrolls
    accepts = [argv for c, argv in backend.calls if c == "accept"]
    assert accepts[0][1:] == ("--dry-run",)
    assert accepts[1] == (ROUND, "--yes", "--expect-plan", SHA)
    assert app.done == [DoneAction("accept", ROUND, 0)]


def test_a_answered_no_posts_nothing() -> None:
    backend = FakeBackend(scripts(accept=lambda argv: plan_outcome("plan")))
    app = run_keys(backend, "a", "n")
    assert [argv for c, argv in backend.calls if c == "accept"] == [(ROUND, "--dry-run")]
    assert app.done == []


def test_capital_a_passes_reanchor_to_both_calls() -> None:
    backend = FakeBackend(scripts(accept=lambda argv: plan_outcome("plan")))
    run_keys(backend, "A", "y")
    accepts = [argv for c, argv in backend.calls if c == "accept"]
    assert all("--reanchor" in argv for argv in accepts) and len(accepts) == 2


def test_a_refused_dry_run_opens_no_dialog_and_posts_nothing() -> None:
    err = Outcome(20, error=_cli_error("refused", "stale_head"))
    backend = FakeBackend(scripts(accept=err))
    depth: list[int] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "a", "y")
        await settle(pilot, app)
        depth.append(len(app.screen_stack))

    drive(backend, scenario)
    assert depth == [1] and len([c for c in backend.calls if c[0] == "accept"]) == 1


def test_a_changed_plan_is_a_recorded_refusal() -> None:
    def accept(argv: tuple[str, ...]) -> Outcome:
        if "--dry-run" in argv:
            return plan_outcome("plan")
        return Outcome(20, error=_cli_error("refused", "plan_changed"))

    app = run_keys(FakeBackend(scripts(accept=accept)), "a", "y")
    assert app.done == [DoneAction("accept", ROUND, 20)]


def test_an_automatic_approve_intent_is_completed_on_the_terminal_not_in_the_dialog() -> None:
    backend = FakeBackend(
        scripts(accept=plan_outcome("plan", origin="automatic_intent", approve=True))
    )
    suspender = Suspender()
    depth: list[int] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "a")
        await settle(pilot, app)
        depth.append(len(app.screen_stack))

    app = drive(backend, scenario, suspender=suspender)
    assert backend.terminal_calls == [("accept", (ROUND,))]
    assert [argv for c, argv in backend.calls if c == "accept"] == [(ROUND, "--dry-run")]
    assert (suspender.entered, suspender.left) == (1, 1) and depth == [1]
    assert app.done == [DoneAction("accept", ROUND, 0)]


def test_e_suspends_runs_edit_on_the_terminal_and_resumes_even_on_failure() -> None:
    err = Outcome(2, error=_cli_error("usage", None))
    backend = FakeBackend(scripts(**{"terminal:edit": err}))
    suspender = Suspender()
    app = run_keys(backend, "e", suspender=suspender)
    assert backend.terminal_calls == [("edit", (ROUND,))]
    assert (suspender.entered, suspender.left) == (1, 1)
    assert app.done == [DoneAction("edit", ROUND, 2)]


def test_the_terminal_is_taken_back_when_the_command_raises() -> None:
    class Boom(FakeBackend):
        def run_terminal(self, command: str, *argv: str) -> Outcome:
            raise RuntimeError("boom")

    suspender = Suspender()
    with pytest.raises(RuntimeError):
        run_keys(Boom(scripts()), "e", suspender=suspender)
    assert (suspender.entered, suspender.left) == (1, 1)


def test_x_confirms_then_rejects_the_live_round() -> None:
    backend = FakeBackend(scripts())
    app = run_keys(backend, "x", "y")
    assert ("reject", (ROUND, "--yes")) in backend.calls
    assert app.done == [DoneAction("reject", ROUND, 0)]


def test_x_answered_no_rejects_nothing() -> None:
    backend = FakeBackend(scripts())
    run_keys(backend, "x", "n")
    assert "reject" not in backend.commands()


def test_x_on_a_terminal_round_rejects_the_item() -> None:
    backend = FakeBackend(scripts(list=listing(item_doc(round_state="posted"))))
    run_keys(backend, "x", "y")
    assert ("reject", (ITEM, "--yes")) in backend.calls


def test_capital_r_reruns_the_item() -> None:
    backend = FakeBackend(scripts())
    app = run_keys(backend, "R", "y")
    assert ("rerun", (ITEM, "--yes")) in backend.calls
    assert app.done == [DoneAction("rerun", ITEM, 0)]


def test_u_resumes_a_held_round_after_confirmation() -> None:
    held = item_doc(round_state="queued", round_kw={"queue_reason": "held"})
    backend = FakeBackend(scripts(list=listing(held), resume={"kind": "pre_round"}))
    app = run_keys(backend, "u", "y")
    assert [argv for c, argv in backend.calls if c == "resume"] == [(ROUND, "--yes")]
    assert app.done == [DoneAction("resume", ROUND, 0)]


def test_u_on_a_pre_run_escalation_confirms_then_resumes() -> None:
    backend = FakeBackend(scripts(list=listing(SESSION_ITEM_PRE_RUN)))
    app = run_keys(backend, "u", "y")
    assert [argv for c, argv in backend.calls if c == "resume"] == [(ROUND, "--yes")]
    assert app.done == [DoneAction("resume", ROUND, 0)]


def test_u_on_a_round_that_is_not_held_says_so_and_runs_nothing() -> None:
    backend = FakeBackend(scripts())
    app = run_keys(backend, "u", "y")
    assert "resume" not in backend.commands() and app.done == []


def test_u_on_a_session_escalation_sends_the_answer_in_a_private_file_not_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    secret = "the-agent-answer-0451"
    seen: dict[str, Any] = {}

    def resume(argv: tuple[str, ...]) -> Outcome:
        if "--prompt-file" in argv:
            path = Path(argv[argv.index("--prompt-file") + 1])
            seen["body"] = path.read_text()
            seen["mode"] = path.stat().st_mode & 0o777
            seen["path"] = path
            seen["argv"] = argv
        return Outcome(0, {"kind": "session", "dry_run": False}, [])

    backend = FakeBackend(scripts(list=listing(SESSION_ITEM), resume=resume))

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "u")
        await settle(pilot, app)
        await press(
            pilot,
            app,
            *secret.replace("-", "minus")
            .replace("0", "zero")
            .replace("4", "four")
            .replace("5", "five")
            .replace("1", "one"),
        )
        await press(pilot, app, "ctrl+s")
        await settle(pilot, app)

    drive(backend, scenario)
    assert seen["body"].startswith("the") and seen["mode"] == 0o600
    assert secret not in " ".join(seen["argv"]) and not seen["path"].exists()


def test_u_with_an_empty_answer_resumes_nothing() -> None:
    backend = FakeBackend(scripts(list=listing(SESSION_ITEM)))
    depth: list[int] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "u")
        await settle(pilot, app)
        depth.append(len(app.screen_stack))  # the prompt is open
        await press(pilot, app, "ctrl+s")
        await settle(pilot, app)

    app = drive(backend, scenario)
    assert depth == [2] and app.done == []
    assert "resume" not in backend.commands()


def test_l_shows_the_logs_of_the_item_sanitized() -> None:
    rows = [{"ts": "t", "event": "x\x1b[31m"}]
    backend = FakeBackend(scripts(logs=Outcome(0, rows, [])))
    seen: list[str] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "l")
        await settle(pilot, app)
        seen.append(screen_text(app))

    drive(backend, scenario)
    assert ("logs", (ITEM, "--limit", "200")) in backend.calls
    assert "\x1b" not in seen[0]


def test_q_after_an_action_reports_done_with_the_actions() -> None:
    backend = FakeBackend(scripts())
    app = run_keys(backend, "R", "y", "q")
    assert app.return_value == BrowseResult("done", (), (DoneAction("rerun", ITEM, 0),))


def test_focus_selects_that_item() -> None:
    second = item_doc()
    second["id"] = "rw-aaaaaaac"
    backend = FakeBackend(scripts(list=listing(item_doc(), second)))
    seen: list[Any] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        seen.append(app.current and app.current["id"])

    drive(backend, scenario, focus="rw-aaaaaaac")
    assert seen == ["rw-aaaaaaac"]


def test_an_empty_list_is_shown_and_keys_do_nothing() -> None:
    backend = FakeBackend(scripts(list={"items": [], "truncated": False}))
    app = run_keys(backend, "a", "e", "x", "R", "u", "l", "o")
    assert backend.terminal_calls == [] and app.done == []


def _cli_error(code: str, reason: str | None) -> Any:
    from review_watch.errors import CliError

    return CliError(code, "scripted", reason=reason)


# --- the real handlers: the same code path as the command line ----------------------------------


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


def real(w: PEnv, actor: str = HUMAN) -> CliBackend:
    return CliBackend(load_config(str(w.cli.config)), actor)


def test_the_accept_dialog_posts_through_accept_yes_expect_plan(w: PEnv) -> None:
    shown: list[str] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "a")
        await settle(pilot, app)
        shown.append(screen_text(app))
        code, cli_out, _ = w.cli("accept", w.rid, "--dry-run", "--actor", HUMAN)
        assert code == 0
        for line in cli_out.splitlines():  # the dialog shows what the command line prints
            assert line in shown[0], line
        await press(pilot, app, "y")
        await settle(pilot, app)

    app = drive(real(w), scenario)
    assert "plan_sha256" in shown[0]
    assert w.row()["state"] == "posted" and len(w.writes()) == 1
    assert [d.exit_code for d in app.done] == [0]  # one posting, recorded


def test_answering_no_in_the_real_dialog_posts_nothing(w: PEnv) -> None:
    drive(real(w), _press("a", "n"))
    assert w.row()["state"] == "drafted" and not w.writes()


def test_a_tui_accept_by_a_non_human_actor_is_refused_with_exit_13_and_posts_nothing(
    w: PEnv,
) -> None:
    app = drive(real(w, actor="auto:review-watch"), _press("a", "y"))
    assert w.row()["state"] == "drafted" and not w.writes()
    assert app.done == [] or app.done[0].exit_code == 13  # refused at the dry run or the post


def test_a_head_that_moved_is_refused_exactly_as_on_the_command_line(w: PEnv) -> None:
    w.set_forge(head=H2)
    app = drive(real(w), _press("a"))
    assert w.row()["state"] in ("drafted", "stale") and not w.writes()
    assert app.done == []  # refused at the dry run: no dialog, nothing to record


def test_capital_a_reanchors_and_posts(w: PEnv) -> None:
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(head=H2))
    drive(real(w), _press("A", "y"))
    assert w.row()["state"] == "posted"


def test_x_rejects_through_the_real_handler(w: PEnv) -> None:
    app = drive(real(w), _press("x", "y"))
    assert w.row()["state"] == "rejected" and app.done == [DoneAction("reject", w.rid, 0)]


def test_edit_without_a_terminal_is_exit_2_and_the_browser_survives(w: PEnv) -> None:
    app = drive(real(w), _press("e"), suspender=Suspender())
    assert app.done == [DoneAction("edit", w.rid, 2)]


def _press(*keys: str) -> Any:
    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, *keys)
        await settle(pilot, app)

    return scenario


def test_u_on_a_session_escalation_reaches_the_prompt_and_resumes_with_a_private_file(
    w: PEnv,
) -> None:
    escalate(w)

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "r", "u")
        assert type(app.screen).__name__ == "PromptDialog"  # no probe refused it
        await press(pilot, app, "g", "o", "ctrl+s")

    app = drive(real(w), scenario)
    [call] = ctl_calls(w.f.rr, "resume")
    assert call.extra.get("prompt") == "go"
    assert app.done == [DoneAction("resume", w.rid, 0)]


# --- one action at a time, behind the working screen ----------------------------------


def test_keys_typed_while_an_action_runs_are_swallowed_and_start_nothing() -> None:
    gate = threading.Event()
    started = threading.Event()

    def accept(argv: tuple[str, ...]) -> Outcome:
        if "--yes" in argv:
            started.set()
            assert gate.wait(30)
            return Outcome(0, {}, [])
        return plan_outcome("plan")

    backend = FakeBackend(scripts(accept=accept))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "a")  # the plan dialog
        await pilot.press("y")
        while not started.is_set():
            await pilot.pause()
        for key in ("a", "y", "A", "n", "x", "R", "u", "e", "o", "q", "ctrl+q", "escape"):
            await pilot.press(key)
        await pilot.pause()
        seen["working"] = type(app.screen).__name__
        seen["running"] = app.is_running
        gate.set()
        await settle(pilot, app)
        seen["after"] = (len(app.screen_stack), type(app.screen).__name__)

    app = drive(backend, scenario)
    assert seen["working"] == "WorkingScreen" and seen["running"]
    assert seen["after"] == (1, "Screen")
    accepts = [argv for c, argv in backend.calls if c == "accept"]
    assert accepts == [(ROUND, "--dry-run"), (ROUND, "--yes", "--expect-plan", SHA)]
    assert backend.commands().count("reject") == 0 and backend.terminal_calls == []
    assert app.done == [DoneAction("accept", ROUND, 0)]
    assert app.return_value is None  # q and ctrl+q did nothing while it ran


def test_a_real_action_runs_wholly_in_one_worker_thread(w: PEnv) -> None:
    seen: set[int] = set()
    backend = real(w)
    original = backend.run

    def spy(command: str, *argv: str) -> Outcome:
        if command == "reject":
            seen.add(threading.get_ident())
        return original(command, *argv)

    backend.run = spy  # type: ignore[method-assign]
    drive(backend, _press("x", "y"))
    assert w.row()["state"] == "rejected" and len(seen) == 1
    assert seen != {threading.main_thread().ident}


# --- ending ----------------------------------


def test_ctrl_q_is_q_and_keeps_what_was_done() -> None:
    app = run_keys(FakeBackend(scripts()), "R", "y", "ctrl+q")
    assert app.return_value == BrowseResult("done", (), (DoneAction("rerun", ITEM, 0),))
    assert run_keys(FakeBackend(scripts()), "ctrl+q").return_value == BrowseResult("back")


def test_a_crash_in_a_handler_is_a_failed_error_and_not_a_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_run = BrowseApp.run
    real_mount = BrowseApp.on_mount

    def crash() -> None:
        raise RuntimeError("scripted crash")

    def on_mount(self: BrowseApp) -> None:
        real_mount(self)
        self.set_timer(0.2, crash)  # an unhandled exception in a callback

    monkeypatch.setattr(BrowseApp, "run", lambda self: real_run(self, headless=True))
    monkeypatch.setattr(BrowseApp, "on_mount", on_mount)
    with pytest.raises(CliError) as caught:
        tuiapp.run(FakeBackend(scripts()), focus=None, show_all=False)
    assert caught.value.code == "failed" and caught.value.exit_code == 12


def test_a_signal_ended_app_is_an_interrupt_with_no_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(BrowseApp, "run", lambda self: None)  # no result, no failure
    with pytest.raises(KeyboardInterrupt):
        tuiapp.run(FakeBackend(scripts()), focus=None, show_all=False)


def test_an_unwritable_prompt_is_reported_in_the_status_line_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise CliError("failed", "no private state directory")

    monkeypatch.setattr(tuiapp, "create_private_file", refuse)
    backend = FakeBackend(scripts(list=listing(SESSION_ITEM)))

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "u", "g", "ctrl+s")

    app = drive(backend, scenario)
    assert "resume" not in backend.commands() and app.done == []


def test_capital_a_keeps_reanchor_when_an_automatic_approve_intent_goes_to_the_terminal() -> None:
    backend = FakeBackend(
        scripts(accept=plan_outcome("plan", origin="automatic_intent", approve=True))
    )
    app = run_keys(backend, "A", suspender=Suspender())
    assert backend.terminal_calls == [("accept", (ROUND, "--reanchor"))]
    assert app.done == [DoneAction("accept", ROUND, 0)]


# --- p: approve a posted review ----------------------------------

POSTED_ITEM = item_doc(state="posted", round_state="posted")


def approve_plan(*lines: str, **data: Any) -> Outcome:
    doc = {"dry_run": True, "round": ROUND, "head_sha": "a" * 40, "plan_sha256": SHA, "plan": {}}
    doc.update(data)
    return Outcome(0, doc, list(lines))


def test_p_shows_the_plan_then_runs_approve_yes_with_the_plan_sha() -> None:
    lines = ["approve: yes", "plan_sha256 " + SHA]
    backend = FakeBackend(
        scripts(approve=lambda argv: approve_plan(*lines), list=listing(POSTED_ITEM))
    )
    shown: list[str] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "p")
        await settle(pilot, app)
        shown.append(screen_text(app))
        await press(pilot, app, "y")
        await settle(pilot, app)

    app = drive(backend, scenario)
    assert "approve: yes" in shown[0] and SHA in shown[0] and "Approve?" in shown[0]
    calls = [argv for c, argv in backend.calls if c == "approve"]
    assert calls == [(ROUND, "--dry-run"), (ROUND, "--yes", "--expect-plan", SHA)]
    assert app.done == [DoneAction("approve", ROUND, 0)]


def test_p_answered_no_approves_nothing() -> None:
    backend = FakeBackend(scripts(approve=approve_plan("plan"), list=listing(POSTED_ITEM)))
    app = run_keys(backend, "p", "n")
    assert [argv for c, argv in backend.calls if c == "approve"] == [(ROUND, "--dry-run")]
    assert app.done == []


def test_p_on_a_round_that_is_not_posted_runs_nothing() -> None:
    backend = FakeBackend(scripts(approve=approve_plan("plan")))  # the default round is drafted
    app = run_keys(backend, "p", "y")
    assert [c for c, _ in backend.calls if c == "approve"] == [] and app.done == []


def test_p_on_an_item_without_a_round_runs_nothing() -> None:
    backend = FakeBackend(scripts(list=listing(item_doc(round_state=None))))
    run_keys(backend, "p", "y")
    assert [c for c, _ in backend.calls if c == "approve"] == []


def test_p_on_an_approved_round_says_so_and_asks_nothing() -> None:
    done = Outcome(0, {"round": ROUND, "approval": None, "changed": False,
                       "approved_with_review": True}, [])  # fmt: skip
    backend = FakeBackend(scripts(approve=done, list=listing(POSTED_ITEM)))
    depth: list[int] = []

    async def scenario(pilot: Scene, app: BrowseApp) -> None:
        await press(pilot, app, "p", "y")
        await settle(pilot, app)
        depth.append(len(app.screen_stack))

    app = drive(backend, scenario)
    assert depth == [1] and app.done == []
    assert [argv for c, argv in backend.calls if c == "approve"] == [(ROUND, "--dry-run")]


def test_a_refused_approve_dry_run_opens_no_dialog() -> None:
    err = Outcome(20, error=_cli_error("refused", "stale_head"))
    backend = FakeBackend(scripts(approve=err, list=listing(POSTED_ITEM)))
    app = run_keys(backend, "p", "y")
    assert [argv for c, argv in backend.calls if c == "approve"] == [(ROUND, "--dry-run")]
    assert app.done == []


def test_the_help_lists_p() -> None:
    assert "approve" in tuiapp.HELP and "\np " in tuiapp.HELP


def test_p_through_the_real_handler_approves(w: PEnv) -> None:
    from tests.approve_harness import approve_writes, posted, record

    posted(w)
    w.set_pc(w.pc_world())
    app = drive(real(w), _press("p", "y"))
    assert len(approve_writes(w)) == 1 and record(w)["state"] == "approved"  # type: ignore[index]
    assert app.done == [DoneAction("approve", w.rid, 0)]


def test_p_by_a_non_human_actor_is_refused_and_approves_nothing(w: PEnv) -> None:
    from tests.approve_harness import approve_calls, posted, record

    posted(w)
    w.set_pc(w.pc_world())
    app = drive(real(w, actor="auto:review-watch"), _press("p", "y"))
    assert approve_calls(w) == [] and record(w) is None and app.done == []
