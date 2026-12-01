"""The Textual application behind ``browse`` (#36). Imports ``textual``; only ``tui.py`` imports
this module, and only after it found the extra installed.

Untrusted text (titles, finding bodies, reasons, hook output in logs) reaches the screen only as
``textual.content.Content`` objects built from sanitized text: ``Content(text)`` is never parsed
for markup, and ``sanitize_text`` first turns control, bidirectional and escape characters into
visible ``<U+XXXX>`` marks. Widgets that hold fixed words (states, keys, labels) never receive
external text. Every action calls the backend, which runs the same command handler as the
command line; this module decides nothing about what may happen.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Callable, Iterator, Sequence
from typing import Any, ClassVar, Final, TypeVar

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from .errors import CliError, to_cli_error
from .sanitize import is_valid_id, sanitize_text
from .store import create_private_file, state_dir
from .tui import BrowseResult, CliBackend, DoneAction, Outcome

LINE_LIMIT: Final = 200
BODY_LIMIT: Final = 1 << 20
MAX_FINDINGS: Final = 500
PROMPT_LIMIT: Final = 64 * 1024
T = TypeVar("T")
TERMINAL_STATES: Final = frozenset({"posted", "rejected", "closed", "failed"})
HELP: Final = """\
q       quit (back, or done when you acted)
o       open the selected round in the parent, then quit
?       this help
/       filter the list (empty clears)
s       show or hide skipped items
r       refresh
tab     switch between the list and the findings
enter   open a finding in full
a       accept (the plan is shown in full first)
A       accept with --reanchor
p       approve a posted review (the plan is shown in full first)
e       edit the draft in your editor
x       reject
R       rerun the item
u       resume a held or escalated round
l       logs of the item
"""


def plain(value: object, limit: int | None = LINE_LIMIT, *, multiline: bool = False) -> str:
    """Untrusted text as visible plain text."""
    return sanitize_text(value if isinstance(value, str) else str(value), limit=limit,
                         multiline=multiline)  # fmt: skip


def text(value: object, limit: int | None = LINE_LIMIT, *, multiline: bool = False) -> Content:
    return Content(plain(value, limit, multiline=multiline))


def _s(doc: Any, key: str, default: str = "-") -> str:
    value = doc.get(key) if isinstance(doc, dict) else None
    return (
        plain(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else default
    )


# --- dialogs --------------------------------------------------------------------------------


class TextDialog(ModalScreen[None]):
    """A scrollable read-only text (help, logs, a finding, an error)."""

    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        Binding("escape", "close", "close"),
        Binding("q", "close", "close"),
    ]

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self.title_text = title  # fixed words only
        self.body_text = body  # already sanitized, never parsed

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Content(self.title_text), id="dialog-title")
            with VerticalScroll(id="dialog-scroll"):
                yield Static(Content(self.body_text), id="dialog-body")
            yield Static(Content("escape: close"), id="dialog-hint")

    def on_mount(self) -> None:
        self.query_one("#dialog-scroll").focus()

    def action_close(self) -> None:
        self.dismiss(None)


class ConfirmDialog(ModalScreen[bool]):
    """The command that will run, its text in full (scrollable) and ``y`` or ``n``."""

    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        Binding("y", "yes", "yes"),
        Binding("n", "no", "no"),
        Binding("escape", "no", "cancel"),
    ]

    def __init__(self, command_line: str, body: str, question: str) -> None:
        super().__init__()
        self.command_line = command_line
        self.body_text = body
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Content(self.command_line), id="dialog-title")
            with VerticalScroll(id="dialog-scroll"):
                yield Static(Content(self.body_text), id="dialog-body")
            yield Static(Content(f"{self.question}  y: yes   n or escape: no"), id="dialog-hint")

    def on_mount(self) -> None:
        self.query_one("#dialog-scroll").focus()

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class PromptDialog(ModalScreen[str | None]):
    """The answer to a session escalation (it travels in a private file, never in argv)."""

    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        Binding("ctrl+s", "send", "send"),
        Binding("escape", "cancel", "cancel"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Content("The answer to the escalated session"), id="dialog-title")
            yield TextArea(id="prompt-area")
            yield Static(Content("ctrl+s: send   escape: cancel"), id="dialog-hint")

    def on_mount(self) -> None:
        self.query_one("#prompt-area").focus()

    def action_send(self) -> None:
        self.dismiss(self.query_one("#prompt-area", TextArea).text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class WorkingScreen(ModalScreen[None]):
    """Shown while a backend action runs in its worker thread. It takes every key and does
    nothing with it, so keys typed meanwhile can never reach the list or a later dialog."""

    def __init__(self, label: str) -> None:
        super().__init__()
        self.label = label  # fixed words and ids only

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Content(f"Working: {self.label}"), id="dialog-title")
            yield Static(Content("Keys are ignored until it finishes."), id="dialog-hint")

    def on_key(self, event: Key) -> None:
        event.stop()
        event.prevent_default()


class FilterDialog(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        Binding("escape", "cancel", "cancel"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Content("Filter (id, PR or state; empty clears)"), id="dialog-title")
            yield Input(id="filter-input", max_length=128)

    def on_mount(self) -> None:
        self.query_one("#filter-input").focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


# --- the application ------------------------------------------------------------------------


def _round_of(item: dict[str, Any]) -> dict[str, Any] | None:
    latest = item.get("latest_round")
    return latest if isinstance(latest, dict) else None


def _valid(kind: str, value: object) -> str | None:
    return value if isinstance(value, str) and is_valid_id(kind, value) else None


def _terminal_pause() -> None:
    with contextlib.suppress(EOFError, OSError):
        input("\nPress Enter to return to review-watch ")


class BrowseApp(App[BrowseResult]):
    """Left: items by need. Right: the selected round and its draft's findings."""

    CSS = """
    #panes { height: 1fr; }
    #items { width: 42%; border: round $primary; }
    #right { width: 58%; }
    #detail-scroll { height: auto; max-height: 55%; }
    #findings { height: 1fr; border: round $primary; }
    #status { height: 1; }
    #dialog { margin: 1 2; border: thick $primary; background: $surface; }
    #dialog-scroll { height: 1fr; }
    #prompt-area { height: 1fr; }
    """
    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        Binding("q", "quit_browser", "quit"),
        Binding("question_mark", "help", "help"),
        Binding("slash", "filter", "filter"),
        Binding("r", "refresh", "refresh"),
        Binding("s", "toggle_skipped", "skipped"),
        Binding("o", "open_selected", "open"),
        Binding("a", "accept", "accept"),
        Binding("A", "accept_reanchor", "reanchor"),
        Binding("p", "approve", "approve"),
        Binding("e", "edit", "edit"),
        Binding("x", "reject", "reject"),
        Binding("R", "rerun", "rerun"),
        Binding("u", "resume", "resume"),
        Binding("l", "logs", "logs"),
    ]

    def __init__(
        self,
        backend: CliBackend,
        *,
        focus: str | None = None,
        show_all: bool = False,
        suspender: Callable[[], contextlib.AbstractContextManager[Any]] | None = None,
        pause: Callable[[], None] = _terminal_pause,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.focus_id = focus
        self.show_all = show_all
        self.filter_text = ""
        self.items: list[dict[str, Any]] = []
        self.shown: list[dict[str, Any]] = []
        self.current: dict[str, Any] | None = None
        self.findings: list[dict[str, Any]] = []
        self.done: list[DoneAction] = []
        self.opened: tuple[str, ...] = ()
        self._suspender = suspender
        self._pause = pause
        self._busy = False

    # -- layout ------------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="panes"):
            yield OptionList(id="items")
            with Vertical(id="right"):
                with VerticalScroll(id="detail-scroll", can_focus=False):
                    yield Static(Content(""), id="detail")
                yield OptionList(id="findings")
        yield Static(Content(""), id="status")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "review-watch"
        self.load_items()
        self.query_one("#items").focus()

    # -- reading -----------------------------------------------------------------------------

    def say(self, message: str, *, error: bool = False) -> None:
        self.query_one("#status", Static).update(Content(plain(message, 300)))
        self.notify(plain(message, 300), severity="error" if error else "information",
                    markup=False)  # fmt: skip

    def load_items(self) -> None:
        argv = ["--limit", "1000"] + (["--all"] if self.show_all else [])
        out = self.backend.run("list", *argv)
        if not out.ok:
            self.say(out.message, error=True)
            return
        data = out.data if isinstance(out.data, dict) else {}
        found = data.get("items")
        self.items = [x for x in found if isinstance(x, dict)] if isinstance(found, list) else []
        self.apply_filter()
        if data.get("truncated"):
            self.say("the list is truncated: filter it")

    def apply_filter(self) -> None:
        needle = self.filter_text.casefold()
        self.shown = [i for i in self.items if not needle or needle in self._haystack(i)]
        options = self.query_one("#items", OptionList)
        keep = self.current.get("id") if self.current else self.focus_id
        options.clear_options()
        for item in self.shown:
            options.add_option(Option(text(self._row(item)), id=_valid("item_id", item.get("id"))))
        index = next((n for n, i in enumerate(self.shown) if self._is_focus(i, keep)), 0)
        if self.shown:
            options.highlighted = index
            self.select_item(self.shown[index])
        else:
            self.current = None
            self.show_detail(None, None)

    @staticmethod
    def _is_focus(item: dict[str, Any], keep: object) -> bool:
        if not isinstance(keep, str):
            return False
        latest = _round_of(item)
        return keep == item.get("id") or (latest is not None and keep == latest.get("id"))

    @staticmethod
    def _haystack(item: dict[str, Any]) -> str:
        latest = _round_of(item) or {}
        parts = [item.get("id"), item.get("pr"), item.get("state"), latest.get("state")]
        return " ".join(str(p) for p in parts if isinstance(p, str)).casefold()

    @staticmethod
    def _row(item: dict[str, Any]) -> str:
        latest = _round_of(item) or {}
        state = latest.get("state") or item.get("state")
        return f"{_s(item, 'state')}/{plain(state)}  {_s(item, 'id')}  {_s(item, 'pr')}"

    def select_item(self, item: dict[str, Any]) -> None:
        self.current = item
        latest = _round_of(item)
        draft: dict[str, Any] | None = None
        if latest is not None and latest.get("draft_id"):
            got = self.backend.run("show", str(latest.get("id")), "--draft", "--no-refresh")
            if got.ok and isinstance(got.data, dict):
                draft = got.data
        self.show_detail(item, draft)

    def show_detail(self, item: dict[str, Any] | None, draft: dict[str, Any] | None) -> None:
        detail = self.query_one("#detail", Static)
        findings = self.query_one("#findings", OptionList)
        findings.clear_options()
        self.findings = []
        if item is None:
            detail.update(Content("No items."))
            return
        latest = _round_of(item)
        lines = [f"item   {_s(item, 'id')}  {_s(item, 'state')}  {_s(item, 'pr')}"]
        if item.get("skip_reason"):
            lines.append(f"skip   {_s(item, 'skip_reason')}")
        if latest is not None:
            lines.append(f"round  {_s(latest, 'id')}  {_s(latest, 'state')}")
            lines.append(f"tier   {_s(latest, 'tier')}  {self._reasons(latest)}")
            if latest.get("stale_reason"):
                lines.append(f"stale  {_s(latest, 'stale_reason')}")
            if latest.get("queue_reason"):
                lines.append(f"queue  {_s(latest, 'queue_reason')}")
            lines.append(f"gate   {self._gate(latest.get('post_gate'))}")
            if latest.get("auto_blocked_by"):
                lines.append(f"blocked {_s(latest, 'auto_blocked_by')}")
        if draft is not None:
            raw = draft.get("findings")
            self.findings = [f for f in raw if isinstance(f, dict)][:MAX_FINDINGS] if isinstance(
                raw, list
            ) else []  # fmt: skip
            lines.append(f"event  {_s(draft, 'event')}  {self._severities(self.findings)}")
            lines.append(f"body   {plain(draft.get('body', ''), 400)}")
            for number, finding in enumerate(self.findings):
                findings.add_option(Option(text(self._finding_row(finding)), id=str(number)))
            if self.findings:
                findings.highlighted = 0
        detail.update(Content("\n".join(lines)))

    @staticmethod
    def _reasons(rnd: dict[str, Any]) -> str:
        reasons = rnd.get("tier_reasons")
        if not isinstance(reasons, list):
            return ""
        return plain(", ".join(str(r) for r in reasons[:8]))

    @staticmethod
    def _gate(gate: object) -> str:
        if not isinstance(gate, dict):
            return "-"
        return f"{_s(gate, 'policy')} {_s(gate, 'decision')} {_s(gate, 'state')}"

    @staticmethod
    def _severities(findings: Sequence[dict[str, Any]]) -> str:
        counts: dict[str, int] = {}
        for each in findings:
            sev = each.get("severity")
            key = plain(sev, 16) if isinstance(sev, str) else "-"
            counts[key] = counts.get(key, 0) + 1
        return " ".join(f"{k}:{v}" for k, v in sorted(counts.items())) or "no findings"

    @staticmethod
    def _finding_row(finding: dict[str, Any]) -> str:
        where = plain(finding.get("path", "-"), 80)
        line = finding.get("line")
        loc = f"{where}:{line}" if isinstance(line, int) and not isinstance(line, bool) else where
        title = finding.get("title") or str(finding.get("body", "")).split("\n", 1)[0]
        return f"{loc}  {plain(title, 100)}"

    # -- events ------------------------------------------------------------------------------

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "items" and 0 <= event.option_index < len(self.shown):
            item = self.shown[event.option_index]
            if item is not self.current:
                self.select_item(item)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "findings" and 0 <= event.option_index < len(self.findings):
            body = json.dumps(self.findings[event.option_index], indent=2, ensure_ascii=False,
                              default=str)  # fmt: skip
            self.push_screen(TextDialog("Finding", plain(body[:BODY_LIMIT], None, multiline=True)))
        elif event.option_list.id == "items":
            self.query_one("#findings").focus()

    # -- targets -----------------------------------------------------------------------------

    def _round_id(self) -> str | None:
        latest = _round_of(self.current) if self.current else None
        return _valid("round_id", latest.get("id")) if latest else None

    def _item_id(self) -> str | None:
        return _valid("item_id", self.current.get("id")) if self.current else None

    def _need(self, target: str | None, what: str) -> str | None:
        if target is None:
            self.say(f"nothing to {what}: select an item with a round" if "round" in what
                     else f"nothing to {what}", error=True)  # fmt: skip
        return target

    def record(self, action: str, target: str, outcome: Outcome) -> None:
        self.done.append(DoneAction(action, target, outcome.exit_code))
        self.say(
            f"{action} {target}: " + ("done" if outcome.ok else outcome.message),
            error=not outcome.ok,
        )
        self.load_items()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """While an action runs nothing else may start; quit is refused with a notice."""
        if self._busy and action != "quit":
            return False
        return True

    def background(self, label: str, work: Callable[[], T], then: Callable[[T], None]) -> bool:
        """Run ``work`` (one backend action, wholly) in a worker thread behind the working screen,
        then ``then(result)`` on the UI thread. The thread opens its own store connection and
        sets and reads ``capture_outbox`` itself; nothing is shared with this thread. A second
        action while one runs is refused."""
        if self._busy:
            return False
        self._busy = True
        self.push_screen(WorkingScreen(label))
        self.run_worker(self._job(work, then), name="action")
        return True

    async def _job(self, work: Callable[[], T], then: Callable[[T], None]) -> None:
        try:
            result = await asyncio.to_thread(work)
        finally:
            self._busy = False
            if isinstance(self.screen, WorkingScreen):
                self.pop_screen()
        then(result)

    # -- actions -----------------------------------------------------------------------------

    async def action_quit(self) -> None:
        """ctrl+q and the palette's Quit are ``q``: the intent follows what was done."""
        self.action_quit_browser()

    def action_quit_browser(self) -> None:
        if self._busy:
            self.notify("an action is running: wait for it", severity="error", markup=False)
            return
        self.exit(BrowseResult("done" if self.done else "back", (), tuple(self.done)))

    def action_open_selected(self) -> None:
        target = self._round_id() or self._item_id()
        if target is None:
            self.say("nothing is selected", error=True)
            return
        self.exit(BrowseResult("open", (target,), tuple(self.done)))

    def action_help(self) -> None:
        self.push_screen(TextDialog("Keys", HELP))

    def action_refresh(self) -> None:
        self.load_items()
        self.say("refreshed")

    def action_toggle_skipped(self) -> None:
        self.show_all = not self.show_all
        self.load_items()

    def action_filter(self) -> None:
        def got(value: str | None) -> None:
            if value is not None:
                self.filter_text = plain(value, 128)
                self.apply_filter()

        self.push_screen(FilterDialog(), got)

    def action_accept(self) -> None:
        self._accept(reanchor=False)

    def action_accept_reanchor(self) -> None:
        self._accept(reanchor=True)

    def _accept(self, *, reanchor: bool) -> None:
        target = self._need(self._round_id(), "accept (the item has no round)")
        if target is None:
            return
        flag = ["--reanchor"] if reanchor else []

        def planned(plan: Outcome) -> None:
            if not plan.ok:
                self.say(plan.message, error=True)
                return
            data = plan.data if isinstance(plan.data, dict) else {}
            if data.get("origin") == "automatic_intent" and data.get("approve"):
                # an automatic approve intent asks on the terminal itself, never through the dialog
                self.terminal("accept", target, *flag)
                return
            sha = data.get("plan_sha256")
            if not isinstance(sha, str) or len(sha) != 64:
                self.say("the plan has no checksum: not posting", error=True)
                return
            body = plain("\n".join(plan.lines), None, multiline=True)
            command = "review-watch accept " + target + (" --reanchor" if reanchor else "")

            def confirmed(yes: bool | None) -> None:
                if not yes:
                    self.say("not posted")
                    return
                self.background(
                    f"accept {target}",
                    lambda: self.backend.run(
                        "accept", target, "--yes", "--expect-plan", sha, *flag
                    ),
                    lambda out: self.record("accept", target, out),
                )

            self.push_screen(ConfirmDialog(command, body, "Post?"), confirmed)

        self.background(
            f"accept {target} (plan)",
            lambda: self.backend.run("accept", target, "--dry-run", *flag),
            planned,
        )

    def action_approve(self) -> None:
        """Approve the posted review of the selected round: the same plan, dialog and
        ``--yes --expect-plan`` as ``accept``; the command decides whether it may (it is a thin
        client), and refuses anything but a posted round."""
        target = self._need(self._round_id(), "approve (the item has no round)")
        if target is None:
            return
        latest = _round_of(self.current) if self.current else None
        if latest is None or latest.get("state") != "posted":
            self.say("nothing to approve: the round is not posted", error=True)
            return

        def planned(plan: Outcome) -> None:
            if not plan.ok:
                self.say(plan.message, error=True)
                return
            data = plan.data if isinstance(plan.data, dict) else {}
            if data.get("changed") is False:  # no plan: it is approved already
                self.say("nothing to approve: it is approved already")
                return
            sha = data.get("plan_sha256")
            if not isinstance(sha, str) or len(sha) != 64:
                self.say("the plan has no checksum: not approving", error=True)
                return
            body = plain("\n".join(plan.lines), None, multiline=True)

            def confirmed(yes: bool | None) -> None:
                if not yes:
                    self.say("not approved")
                    return
                self.background(
                    f"approve {target}",
                    lambda: self.backend.run("approve", target, "--yes", "--expect-plan", sha),
                    lambda out: self.record("approve", target, out),
                )

            self.push_screen(ConfirmDialog(f"review-watch approve {target}", body, "Approve?"),
                             confirmed)  # fmt: skip

        self.background(
            f"approve {target} (plan)",
            lambda: self.backend.run("approve", target, "--dry-run"),
            planned,
        )

    def action_edit(self) -> None:
        target = self._need(self._round_id(), "edit (the item has no round)")
        if target is not None and not self._busy:
            self.terminal("edit", target)

    def action_reject(self) -> None:
        item = self.current
        if item is None or self._busy:
            return
        latest = _round_of(item)
        live = latest is not None and latest.get("state") not in TERMINAL_STATES
        target = self._round_id() if live else self._item_id()
        if target is None:
            self.say("nothing to reject", error=True)
            return
        body = ("This ends the round; the item stays open." if "#" in target
                else "This rejects the item.")  # fmt: skip

        def confirmed(yes: bool | None) -> None:
            if yes:
                self.background(
                    f"reject {target}",
                    lambda: self.backend.run("reject", target, "--yes"),
                    lambda out: self.record("reject", target, out),
                )

        self.push_screen(ConfirmDialog(f"review-watch reject {target}", body, "Reject?"), confirmed)

    def action_rerun(self) -> None:
        target = self._need(self._item_id(), "rerun")
        if target is None or self._busy:
            return

        def confirmed(yes: bool | None) -> None:
            if yes:
                self.background(
                    f"rerun {target}",
                    lambda: self.backend.run("rerun", target, "--yes"),
                    lambda out: self.record("rerun", target, out),
                )

        body = "This starts another round for the item."
        self.push_screen(ConfirmDialog(f"review-watch rerun {target}", body, "Rerun?"), confirmed)

    def _resume_kind(self) -> str | None:
        """What a resume would do, from the round the list shows (the command re-checks it under
        its lease): ``session``, ``pre_run`` or ``pre_round``; None when nothing is held."""
        latest = _round_of(self.current) if self.current else None
        if latest is None:
            return None
        state, kind = latest.get("state"), latest.get("escalation_kind")
        if state == "escalated" and kind in ("session", "pre_run"):
            return str(kind)
        if state == "queued" and latest.get("queue_reason") == "held":
            return "pre_round"
        return None

    def action_resume(self) -> None:
        target = self._need(self._round_id(), "resume (the item has no round)")
        if target is None or self._busy:
            return
        kind = self._resume_kind()
        if kind is None:
            self.say("nothing to resume: the round is neither held nor escalated (r refreshes)",
                     error=True)  # fmt: skip
            return
        if kind == "session":
            self.push_screen(PromptDialog(), lambda answer: self._resume_session(target, answer))
            return

        def confirmed(yes: bool | None) -> None:
            if yes:
                self.background(
                    f"resume {target}",
                    lambda: self.backend.run("resume", target, "--yes"),
                    lambda out: self.record("resume", target, out),
                )

        body = plain(f"resume of a {kind} hold", 100)
        self.push_screen(ConfirmDialog(f"review-watch resume {target}", body, "Resume?"), confirmed)

    def _resume_session(self, target: str, answer: str | None) -> None:
        if not answer or not answer.strip():
            self.say("no answer: nothing resumed")
            return
        data = answer.encode("utf-8", "replace")[:PROMPT_LIMIT].decode("utf-8", "ignore").encode()

        def work() -> Outcome | str:
            try:
                fd, path = create_private_file(state_dir(), prefix="tui-prompt-", suffix=".txt")
            except (OSError, CliError) as exc:
                return (
                    f"the answer could not be kept in a private file: {to_cli_error(exc).message}"
                )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                return self.backend.run("resume", target, "--prompt-file", str(path), "--yes")
            except OSError as exc:
                return f"the answer could not be written: {exc.strerror or type(exc).__name__}"
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(path)

        def finished(out: Outcome | str) -> None:
            if isinstance(out, str):
                self.say(out, error=True)
            else:
                self.record("resume", target, out)

        self.background(f"resume {target}", work, finished)

    def action_logs(self) -> None:
        target = self._need(self._item_id(), "show logs for")
        if target is None:
            return
        out = self.backend.run("logs", target, "--limit", "200")
        if not out.ok:
            self.say(out.message, error=True)
            return
        rows = out.data if isinstance(out.data, list) else []
        body = "\n".join(json.dumps(r, ensure_ascii=True, sort_keys=True) for r in rows[-200:])
        self.push_screen(TextDialog("Logs", plain(body or "no records", None, multiline=True)))

    # -- the terminal handoff ----------------------------------------------------------------

    def terminal(self, command: str, target: str, *flags: str) -> None:
        """Hand the terminal over, run one command on it as on the command line, take it back.
        Only ``edit`` and a completing automatic ``approve`` intent come here."""
        with self._suspend():
            outcome = self.backend.run_terminal(command, target, *flags)
            self._pause()
        self.record(command, target, outcome)

    @contextlib.contextmanager
    def _suspend(self) -> Iterator[None]:
        manager = self._suspender() if self._suspender is not None else self.suspend()
        with manager:
            yield


def run(backend: CliBackend, *, focus: str | None, show_all: bool) -> BrowseResult:
    """Run the browser on the real terminal. A normal end (``q``, ``o``, ctrl+q) returns its
    result. A crash (an unhandled exception in a callback) is a ``failed`` error, and an end with
    no result and no failure (a signal) is an interrupt: neither writes a result file."""
    app = BrowseApp(backend, focus=focus, show_all=show_all)
    result = app.run()
    if isinstance(result, BrowseResult):
        return result
    if app.return_code or getattr(app, "_exception", None) is not None:
        raise CliError("failed", "the terminal browser stopped on an internal error",
                       reason=None)  # fmt: skip
    raise KeyboardInterrupt
