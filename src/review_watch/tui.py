"""The optional terminal browser: the ``browse`` command, its backend and the result file (#36).

The browser is a thin client. Every action runs the same command handler as the command line
(``cli.invoke``: same parse, same human-only check, same preconditions, same audit, same plan
binding); nothing here posts, rejects or edits by itself. This module never imports ``textual``
(an optional extra, imported only by :mod:`review_watch.tuiapp` once the checks below passed), so
the backend, the result file and the checks are testable without it.

Order of ``browse``: flags (2), a terminal on stdin and stdout (2), ``--result-file`` writable
(2, 12), ``--focus`` resolves (10, 21), the ``textual`` extra (12 ``tool_missing``), the browser.
The result file is written only after the browser ended normally.
"""

from __future__ import annotations

import os
import secrets
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .command import CommandResult, Context
from .config import LoadedConfig
from .errors import CliError, to_cli_error, usage_error
from .render import Output
from .sanitize import dumps_ascii, is_valid_id, sanitize_text

MAX_RESULT_BYTES: Final = 64 * 1024
MAX_DONE: Final = 500
RESULT_ACTIONS: Final = frozenset({"accept", "approve", "edit", "reject", "rerun", "resume"})
_PATH_MAX: Final = 4096
_TMP_ATTEMPTS: Final = 8


# --- the backend: every action is one command ------------------------------------------------


@dataclass
class Outcome:
    """What one in-process command produced."""

    exit_code: int
    data: Any = None
    lines: list[str] = field(default_factory=list)
    error: CliError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def message(self) -> str:
        if self.error is None:
            return ""
        reason = f" ({self.error.reason})" if self.error.reason else ""
        return f"{self.error.code}{reason}: {self.error.message}"


class CliBackend:
    """Runs commands through ``cli.invoke`` with the browser's actor and decision ids."""

    def __init__(self, config: LoadedConfig, actor: str, decision_ids: Sequence[str] = ()) -> None:
        self.config = config
        self.actor = actor
        self.decision_ids = tuple(decision_ids)

    @property
    def human(self) -> bool:
        return self.actor.startswith("human:")

    def _argv(self, command: str, argv: Sequence[str], *, json_mode: bool) -> list[str]:
        out = [command, *argv, "--actor", self.actor]
        for each in self.decision_ids:
            out += ["--decision-id", each]
        return out + (["--json"] if json_mode else [])

    def run(self, command: str, *argv: str) -> Outcome:
        """One command with no terminal output: its result document and human lines come back."""
        from . import cli  # late: cli imports this module

        out = Output(None, None)
        try:
            result = cli.invoke(self._argv(command, argv, json_mode=True), self.config, out)
        except Exception as exc:  # a failure is a result here, never a crash of the browser
            err = to_cli_error(exc)
            return Outcome(err.exit_code, error=err)
        return Outcome(0, result.data, [str(x) for x in result.lines])

    def run_terminal(self, command: str, *argv: str) -> Outcome:
        """One command on the real terminal (the caller suspended the browser): the human
        output and the error go to stdout and stderr as on the command line."""
        from . import cli

        out = Output(sys.stdout, sys.stderr)
        try:
            result = cli.invoke(self._argv(command, argv, json_mode=False), self.config, out)
            out.result(result.data, result.lines)
        except Exception as exc:
            err = to_cli_error(exc)
            out.error(err)
            return Outcome(err.exit_code, error=err)
        return Outcome(0, result.data, [str(x) for x in result.lines])


# --- the result file ------------------------------------------------------------------------


@dataclass(frozen=True)
class DoneAction:
    action: str
    target: str
    exit_code: int


@dataclass(frozen=True)
class BrowseResult:
    intent: str
    selected: tuple[str, ...] = ()
    done: tuple[DoneAction, ...] = ()

    def document(self) -> dict[str, Any]:
        """The documented fields only, rebuilt from checked values."""
        if self.intent not in ("open", "back", "done"):
            raise ValueError("intent")
        selected = [x for x in self.selected if _is_target(x)]
        done = [
            {"action": d.action, "target": d.target, "exit_code": int(d.exit_code)}
            for d in self.done[:MAX_DONE]
            if d.action in RESULT_ACTIONS and _is_target(d.target)
        ]
        return {"intent": self.intent, "selected": selected[:MAX_DONE], "done": done}


def _is_target(value: object) -> bool:
    return is_valid_id("item_id", value) or is_valid_id("round_id", value)


def result_path(text: str) -> Path:
    """The absolute result path; relative paths are against the working directory. Refuses
    what could never be written: control characters, a directory, a missing or non-directory
    parent."""
    if not text or len(text) > _PATH_MAX or "\x00" in text:
        raise usage_error("--result-file is not a usable path", reason="usage")
    if sanitize_text(text, limit=None) != text:
        raise usage_error("--result-file holds a control character", reason="usage")
    if text.endswith(("/", os.sep)):  # abspath would strip it and name a file the user did not
        raise usage_error("--result-file must name a file, not end in a slash", reason="usage")
    path = Path(os.path.abspath(text))
    if path.name in ("", ".", ".."):
        raise usage_error("--result-file must name a file", reason="usage")
    try:
        if not stat.S_ISDIR(os.stat(path.parent).st_mode):
            raise usage_error("the directory of --result-file is not a directory", reason="usage")
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return path
        if stat.S_ISDIR(mode):
            raise usage_error("--result-file is a directory", reason="usage")
    except OSError as error:
        raise usage_error(
            f"the directory of --result-file cannot be used ({error.strerror})", reason="usage"
        ) from None
    return path


def write_result_file(path: Path, result: BrowseResult) -> None:
    """Write the result atomically and privately: a new ``O_EXCL|O_NOFOLLOW`` 0600 file next to
    the target, then a rename (which replaces a symlink at the target, never follows it)."""
    body = (dumps_ascii(result.document()) + "\n").encode("ascii")
    if len(body) > MAX_RESULT_BYTES:
        raise CliError("failed", "the result is too large for --result-file", reason=None)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    tmp: Path | None = None
    tmp_path = path
    try:
        fd = -1
        for _ in range(_TMP_ATTEMPTS):
            tmp = tmp_path = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(tmp, flags, 0o600)
                break
            except FileExistsError:
                continue
        if fd < 0:
            raise OSError("no unique temporary name")
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp = None
    except OSError as error:
        raise CliError(
            "failed",
            f"could not write --result-file ({error.strerror or type(error).__name__})",
            reason=None,
        ) from None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# --- the command ----------------------------------------------------------------------------


def _have_terminal() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _check_start(ctx: Context) -> tuple[Path | None, str | None]:
    args = ctx.args
    if not _have_terminal():
        raise usage_error("browse needs a terminal on stdin and stdout", reason="usage")
    path = result_path(args.result_file) if args.result_file else None
    focus: str | None = args.focus
    if focus is not None and not _is_target(focus):
        raise usage_error("--focus takes an item id or a round id", reason="usage")
    return path, focus


def _require_textual() -> None:
    try:
        import textual  # noqa: F401  (the optional extra)
    except ImportError:
        raise CliError(
            "tool_missing",
            "the terminal browser needs the tui extra: uv tool install 'review-watch[tui]'",
            reason="tool_missing",
            details={"tool": "textual"},
        ) from None


def browse_command(ctx: Context) -> CommandResult:
    path, focus = _check_start(ctx)
    backend = CliBackend(ctx.config, ctx.actor, ctx.decision_ids)
    if focus is not None:
        found = backend.run("show", focus, "--no-refresh")
        if found.error is not None:
            raise found.error
    _require_textual()
    from . import tuiapp  # late: imports textual

    result = tuiapp.run(backend, focus=focus, show_all=bool(ctx.args.all))
    if path is not None:
        write_result_file(path, result)
    return CommandResult(result.document(), [])


__all__ = [
    "BrowseResult",
    "CliBackend",
    "DoneAction",
    "Outcome",
    "browse_command",
    "result_path",
    "write_result_file",
]
