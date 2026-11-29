"""The cron block writer and parser: ``cron install`` and ``cron uninstall``.

One managed block lives in the user's crontab::

    # review-watch managed v1
    PATH=<dirs>
    [XDG_CONFIG_HOME=<dir>]
    [XDG_STATE_HOME=<dir>]
    <schedule> [. '<env_file>' && ]'<absolute review-watch>' poll --quiet
    # review-watch managed end

Rules (docs/interface.md, ``cron``):

- This module owns a block only when its start line is exactly ``# review-watch managed v1`` and
  its end line is exactly ``# review-watch managed end`` (each compared after removing trailing
  spaces, tabs and carriage returns). Any other line beginning ``# review-watch managed v`` is a
  foreign or newer block, a start without an end, an end without a start, a nested start and two
  blocks are all refused for both commands (exit 2 ``usage``, with a hint): nothing is guessed
  and nothing is written.
- Everything outside the block is preserved byte for byte (lines are split on ``\\n`` only, so a
  CR stays part of its line; undecodable bytes travel as surrogate escapes).
- Values that reach the crontab are validated, never escaped: ``'``, ``%``, ``$``, backticks and
  control characters are refused, so no config value can inject cron or shell syntax.
- The crontab is read and written only through ``gateway.crontab_read`` and
  ``gateway.crontab_write``. A write replaces the table atomically, so a failed write leaves the
  previous crontab. The table is re-read right before the write and the command aborts when it
  changed; the window between that re-read and the write remains (crontab has no compare and
  swap).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from typing import Final

from . import gateway
from .command import CommandResult, Context
from .config import CRON_SCHEDULE
from .errors import CliError, from_gateway_result, usage_error

START: Final = "# review-watch managed v1"
START_PREFIX: Final = "# review-watch managed v"
END: Final = "# review-watch managed end"

MAX_CRONTAB_BYTES: Final = 1024 * 1024
MAX_BLOCK_LINES: Final = 16  # schemas/cli/cron-install.json block maxItems
MAX_BLOCK_LINE: Final = 4096  # ... and its item maxLength
MAX_CRON_LINE: Final = 1000  # cron's own line buffer is 1000 characters
_FIXED_PATH: Final = ("/usr/local/bin", "/usr/bin", "/bin")
_XDG: Final = ("XDG_CONFIG_HOME", "XDG_STATE_HOME")
_TOOL_KEYS: Final = ("forgectl", "review_run", "pr_comment", "gatectl", "jobsctl")
_NO_CRONTAB: Final = re.compile(r"(?:crontab: )?no crontab for \S+")
_LINE: Final = re.compile(
    r"(?P<schedule>\S+(?: \S+){4}) (?:\. '(?P<env>[^']+)' && )?'(?P<exe>[^']+)' poll --quiet"
)
_STRAY: Final = re.compile(
    r"(?:^|[\s/'\"])review-watch['\"]?(?:\s+[^\s;&|]+)*?\s+poll(?:\s|['\"]|$)"
)


class SpecError(ValueError):
    """A value that cannot be written into the block."""


class BlockProblem(ValueError):
    """The crontab holds something this module will not edit around."""

    def __init__(self, cause: str, message: str) -> None:
        super().__init__(message)
        self.cause = cause


_HINT = "remove it by hand with crontab -e, then run the command again"
_PROBLEMS: Final = {
    "missing_end": f"a review-watch cron block has no end line; {_HINT}",
    "orphan_end": f"a review-watch cron end line has no start line; {_HINT}",
    "nested_start": f"a review-watch cron block starts inside another; {_HINT}",
    "duplicate_block": f"the crontab holds more than one review-watch block; {_HINT}",
    "foreign_version": (
        "the crontab holds a block of a different or newer review-watch version"
        f" (only {START!r} is managed here); {_HINT}"
    ),
    "block_too_large": f"the review-watch cron block is larger than expected; {_HINT}",
    "nul": "the crontab holds a NUL byte; refusing to edit it",
    "too_large": "the crontab is larger than 1 MiB; refusing to edit it",
}


# --- the block ----------------------------------------------------------------------------


@dataclass(frozen=True)
class BlockSpec:
    schedule: str
    exe: str
    env_file: str | None
    path: tuple[str, ...]
    xdg: tuple[tuple[str, str], ...]


def _unsafe(value: str, banned: str) -> bool:
    if any(ord(c) < 32 or ord(c) == 127 or c in banned for c in value):
        return True
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _path_word(value: str, what: str, banned: str) -> str:
    if not value.startswith("/"):
        raise SpecError(f"{what} must be an absolute path")
    if _unsafe(value, banned):
        raise SpecError(
            f"{what} must not contain a control character, a quote, '%', '$' or a backtick"
        )
    return value


_QUOTED_BANNED: Final = "'%$`"
_VALUE_BANNED: Final = "'\"%$`\\"


def _check(spec: BlockSpec) -> None:
    if not CRON_SCHEDULE.fullmatch(spec.schedule) or len(spec.schedule) > 128:
        raise SpecError("the schedule must be five fields of [0-9A-Za-z*/,-]")
    _path_word(spec.exe, "the review-watch executable path", _QUOTED_BANNED)
    if spec.env_file is not None:
        _path_word(spec.env_file, "cron.env_file", _QUOTED_BANNED)
    if not spec.path:
        raise SpecError("PATH needs at least one directory")
    for directory in spec.path:
        _path_word(directory, "a PATH directory", _VALUE_BANNED + ":")
        if directory != directory.strip():
            raise SpecError("a PATH directory must not start or end with whitespace")
    for name, value in spec.xdg:
        if name not in _XDG:
            raise SpecError(f"{name} is not a variable the block carries")
        _path_word(value, name, _VALUE_BANNED)
        if value != value.strip():
            raise SpecError(f"{name} must not start or end with whitespace")


def render_block(spec: BlockSpec) -> list[str]:
    """The block lines for ``spec``; refuses unsafe values and checks the text parses back."""
    _check(spec)
    sourced = f". '{spec.env_file}' && " if spec.env_file is not None else ""
    lines = [START, "PATH=" + ":".join(spec.path)]
    lines += [f"{name}={value}" for name, value in spec.xdg]
    lines.append(f"{spec.schedule} {sourced}'{spec.exe}' poll --quiet")
    lines.append(END)
    if any(len(line) > MAX_CRON_LINE for line in lines):
        raise SpecError(f"a block line is longer than {MAX_CRON_LINE} characters")
    if parse_block(lines) != spec:
        raise SpecError("the generated block does not parse back to the requested values")
    return lines


def parse_block(lines: list[str]) -> BlockSpec:
    """Read a block of exactly the shape ``render_block`` writes; ``SpecError`` otherwise."""
    if len(lines) < 4 or lines[0] != START or lines[-1] != END:
        raise SpecError("not a review-watch block")
    if not lines[1].startswith("PATH="):
        raise SpecError("the PATH line is missing")
    path = tuple(lines[1][len("PATH=") :].split(":"))
    xdg: list[tuple[str, str]] = []
    rank = -1
    for line in lines[2:-2]:
        name, _, value = line.partition("=")
        if name not in _XDG or _XDG.index(name) <= rank:
            raise SpecError("unexpected lines in the block")
        rank = _XDG.index(name)
        xdg.append((name, value))
    match = _LINE.fullmatch(lines[-2])
    if match is None:
        raise SpecError("the poll line has an unexpected shape")
    return BlockSpec(match["schedule"], match["exe"], match["env"], path, tuple(xdg))


# --- the crontab text ---------------------------------------------------------------------


def _key(line: str) -> str:
    return line.rstrip(" \t\r")


def _split(text: str) -> tuple[list[str], bool]:
    """Lines split on LF only, and whether the last line is newline-terminated."""
    if not text:
        return [], True
    terminated = text.endswith("\n")
    lines = text.split("\n")
    if terminated:
        lines.pop()
    return lines, terminated


def _join(lines: list[str], terminated: bool) -> str:
    return "\n".join(lines) + ("\n" if terminated and lines else "")


def _locate(text: str) -> tuple[list[str], bool, tuple[int, int] | None]:
    """The lines and the span of the one managed block; ``BlockProblem`` for anything unsafe."""
    if "\x00" in text:
        raise BlockProblem("nul", _PROBLEMS["nul"])
    if len(text.encode("utf-8", "surrogateescape")) > MAX_CRONTAB_BYTES:
        raise BlockProblem("too_large", _PROBLEMS["too_large"])
    lines, terminated = _split(text)
    spans: list[tuple[int, int]] = []
    start: int | None = None
    for index, line in enumerate(lines):
        key = _key(line)
        if key == END:
            if start is None:
                raise BlockProblem("orphan_end", _PROBLEMS["orphan_end"])
            spans.append((start, index))
            start = None
        elif key.startswith(START_PREFIX):
            if key != START:
                raise BlockProblem("foreign_version", _PROBLEMS["foreign_version"])
            if start is not None:
                raise BlockProblem("nested_start", _PROBLEMS["nested_start"])
            start = index
    if start is not None:
        raise BlockProblem("missing_end", _PROBLEMS["missing_end"])
    if len(spans) > 1:
        raise BlockProblem("duplicate_block", _PROBLEMS["duplicate_block"])
    if not spans:
        return lines, terminated, None
    first, last = spans[0]
    body = lines[first : last + 1]
    if len(body) > MAX_BLOCK_LINES or any(len(line) > MAX_BLOCK_LINE for line in body):
        raise BlockProblem("block_too_large", _PROBLEMS["block_too_large"])
    return lines, terminated, spans[0]


def _is_stray(line: str) -> bool:
    return not line.lstrip().startswith("#") and _STRAY.search(line) is not None


@dataclass(frozen=True)
class InstallPlan:
    text: str
    changed: bool
    replaced: bool
    stray_poll_line: bool


@dataclass(frozen=True)
class UninstallPlan:
    text: str
    changed: bool
    block: list[str] | None


def plan_install(text: str, block: list[str]) -> InstallPlan:
    lines, terminated, span = _locate(text)
    outside = [
        line for index, line in enumerate(lines) if span is None or not span[0] <= index <= span[1]
    ]
    stray = any(_is_stray(line) for line in outside)
    if span is None:
        return InstallPlan(_join([*lines, *block], True), True, False, stray)
    first, last = span
    if lines[first : last + 1] == block:
        return InstallPlan(text, False, False, stray)
    merged = [*lines[:first], *block, *lines[last + 1 :]]
    return InstallPlan(_join(merged, terminated or last == len(lines) - 1), True, True, stray)


def plan_uninstall(text: str) -> UninstallPlan:
    lines, terminated, span = _locate(text)
    if span is None:
        return UninstallPlan(text, False, None)
    first, last = span
    kept = [*lines[:first], *lines[last + 1 :]]
    return UninstallPlan(
        _join(kept, terminated or last == len(lines) - 1), True, lines[first : last + 1]
    )


# --- the environment ----------------------------------------------------------------------


def find_executable() -> str | None:
    """The absolute path of this installation's ``review-watch`` (not resolved through links)."""
    beside = os.path.join(os.path.dirname(sys.executable), "review-watch")
    if os.path.isfile(beside) and os.access(beside, os.X_OK):
        return os.path.abspath(beside)
    found = shutil.which("review-watch")
    return os.path.abspath(found) if found else None


def _config_error(message: str, key: str | None = None) -> CliError:
    return CliError("config_invalid", message, details={"key": key} if key else None)


def _tool_directories(ctx: Context) -> list[str]:
    dirs: list[str] = []
    for key in _TOOL_KEYS:
        word = getattr(ctx.config.settings, f"{key}_cmd")[0]
        if "/" in word:
            if not word.startswith("/"):
                raise _config_error(
                    f"{key}_cmd[0] must be a bare name or an absolute path under cron",
                    f"{key}_cmd",
                )
            dirs.append(os.path.normpath(os.path.dirname(word)))
        elif (found := shutil.which(word)) is not None:
            dirs.append(os.path.dirname(os.path.abspath(found)))
        else:
            ctx.out.debug(f"{key}_cmd: {word} not found on PATH; no PATH entry for it")
    return dirs


def _home() -> str:
    return os.path.expanduser("~")


def _spec(ctx: Context, schedule: str) -> BlockSpec:
    exe = find_executable()
    if exe is None:
        raise CliError(
            "tool_missing",
            "review-watch is not installed as an executable file; cannot write an absolute path",
            reason="tool_missing",
            details={"tool": "review-watch"},
        )
    home = _home()
    seen: dict[str, None] = {}
    for directory in [*_tool_directories(ctx), f"{home}/.local/bin", *_FIXED_PATH]:
        seen.setdefault(directory)
    env_file = ctx.config.settings.cron.env_file
    if env_file is not None and env_file.startswith("~/"):
        env_file = home + env_file[1:]
    xdg = tuple((name, os.environ[name]) for name in _XDG if os.environ.get(name))
    try:
        # The refusal text never echoes the value (it may hold control characters).
        return_spec = BlockSpec(schedule, exe, env_file, tuple(seen), xdg)
        render_block(return_spec)
    except SpecError as exc:
        raise _config_error(f"cannot write the cron block: {exc}", "cron") from exc
    return return_spec


# --- the crontab calls --------------------------------------------------------------------


def _refusal(problem: BlockProblem) -> CliError:
    return usage_error(str(problem), cause=problem.cause, tool="crontab")


def _read_table() -> str:
    result = gateway.crontab_read()
    error = from_gateway_result("crontab", result)
    if error is not None:
        raise error
    if result.returncode == 0:
        return result.stdout
    if (
        result.returncode == 1
        and result.stdout == ""
        and _NO_CRONTAB.fullmatch(result.stderr.strip())
    ):
        return ""  # the one documented "no crontab for user" condition
    raise CliError(
        "failed",
        f"crontab -l failed (exit {result.returncode})",
        reason="lower_failed",
        details={"tool": "crontab", "exit_code": result.returncode, "stderr": result.stderr},
    )


def _write_table(before: str, after: str) -> None:
    if _read_table() != before:
        raise CliError(
            "failed",
            "the crontab changed while review-watch was editing it; nothing was written,"
            " run the command again",
            details={"cause": "changed_during_edit", "tool": "crontab"},
        )
    result = gateway.crontab_write(after)
    error = from_gateway_result("crontab", result)
    if error is not None:
        raise error
    if not result.ok:
        raise CliError(
            "failed",
            f"crontab - failed (exit {result.returncode}); the previous crontab is unchanged",
            reason="lower_failed",
            details={"tool": "crontab", "exit_code": result.returncode, "stderr": result.stderr},
        )


# --- the commands -------------------------------------------------------------------------


def _install(ctx: Context) -> CommandResult:
    schedule = ctx.args.schedule
    if schedule is None:
        schedule = ctx.config.settings.cron.schedule
    elif not CRON_SCHEDULE.fullmatch(schedule) or len(schedule) > 128:
        raise usage_error("--schedule must be five cron fields of [0-9A-Za-z*/,-]")
    block = render_block(_spec(ctx, schedule))
    before = _read_table()
    try:
        plan = plan_install(before, block)
    except BlockProblem as problem:
        raise _refusal(problem) from problem
    dry = bool(ctx.args.dry_run)
    if plan.changed and not dry:
        _write_table(before, plan.text)
    warnings = ["stray_poll_line"] if plan.stray_poll_line else []
    if not plan.changed:
        said = "The review-watch cron block is already installed; nothing to do."
    else:
        verb = "replace" if plan.replaced else "install"
        said = (
            f"Would {verb} the review-watch cron block."
            if dry
            else (f"{'Replaced' if plan.replaced else 'Installed'} the review-watch cron block.")
        )
    lines = [said]
    if warnings:
        lines.append("warning: a review-watch poll line exists outside the managed block")
    data = {
        "action": "install",
        "dry_run": dry,
        "changed": plan.changed,
        "replaced": plan.replaced,
        "block": block,
        "warnings": warnings,
    }
    return CommandResult(data, lines)


def _uninstall(ctx: Context) -> CommandResult:
    before = _read_table()
    try:
        plan = plan_uninstall(before)
    except BlockProblem as problem:
        raise _refusal(problem) from problem
    dry = bool(ctx.args.dry_run)
    if plan.changed and not dry:
        _write_table(before, plan.text)
    if not plan.changed:
        said = "No review-watch cron block is installed; nothing to do."
    elif dry:
        said = "Would remove the review-watch cron block."
    else:
        said = "Removed the review-watch cron block."
    data = {"action": "uninstall", "dry_run": dry, "changed": plan.changed, "block": plan.block}
    return CommandResult(data, [said])


def cron_command(ctx: Context) -> CommandResult:
    return _install(ctx) if ctx.args.action == "install" else _uninstall(ctx)
