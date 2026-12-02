"""Command-line entry point: parsing, dispatch, exit codes and the error envelope.

Order of every invocation (interface.md, Flags): parse and flag usage (exit 2), config (2), then
the command's handler. Id resolution, human-only checks, state preconditions and confirmation
belong to the handlers, in that order.

Adding a command implementation (the registration seam)
-------------------------------------------------------
Every command starts as a stub (``not_implemented``, exit 2). The issue that owns a command
writes its handler in its own module, ``def handler(ctx: Context) -> CommandResult`` (types in
``command.py``, errors in ``errors.py``), and replaces the stub with one line in the
registration block below::

    HANDLERS["poll"] = poll_command

The handler never prints or exits: it returns ``CommandResult(data, lines)`` or raises
``CliError``; the frame prints once, sanitized. A module that owns an exception type maps it to
an envelope with ``errors.register_mapper``. Flags of a command live in ``_FLAGS`` below; a
command that needs a new flag adds it there.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import re
import signal
import sys
import threading
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from types import TracebackType
from typing import Any, Final, NoReturn

from . import __version__
from .approval import approve_command
from .command import CommandResult, Context, Handler
from .config import LoadedConfig, load_config
from .cron import cron_command
from .edit import edit_command
from .errors import CliError, fallback_error, safe_line, to_cli_error, usage_error
from .export import export_command
from .hooks import MAX_FLAG_HOOKS, with_flag_hooks
from .humanact import reject_command, rerun_command, resume_command
from .log import LOCATION_PATTERN, LogWriter
from .poll import nudge_command, poll_command
from .post import accept_command
from .prune import prune_command
from .readcmds import list_command, logs_command, show_command, status_command
from .readiness import validate_command
from .render import PROG, Output
from .sanitize import is_valid_id
from .store import MAX_LIST_LIMIT, state_dir
from .tui import browse_command

DESCRIPTION = "Run reviews on incoming review requests unattended, as drafts you accept."
SIGTERM_EXIT = 143
SIGINT_EXIT = 130
SIGHUP_EXIT = 129
MAX_DECISION_IDS = 16
HOOK_NAMES: Final = frozenset({"pre-round", "post-draft", "post-attention", "post-post"})

_ACTOR = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
_STATE = re.compile(r"[a-z_]{1,32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_INT = 999_999_999
_MAX_TEXT = 4096
_JOINERS: Final = frozenset({"\u200c", "\u200d"})  # ZWNJ and ZWJ: needed by real scripts
_REJECTED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Zl", "Zp"})  # as sanitize.py marks them


# --- parser plumbing -------------------------------------------------------------------


class _Usage(Exception):
    """argparse reported a usage problem (its text may echo argv; it is sanitized later)."""


class _Exit(Exception):
    """argparse finished (help or version): exit with this status, output already written."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, out: Output, **kwargs: Any) -> None:
        self._out = out
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise _Usage(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            self._print_message(message, sys.stderr)
        raise _Exit(status)

    def _print_message(self, message: str, file: Any = None) -> None:
        if not message:
            return
        if file is self._out.stderr:
            self._out.raw_stderr(message)
        else:
            self._out.raw_stdout(message)


class _OnceTrue(argparse.Action):
    """A boolean flag that exits 2 when given twice (``seen`` is shared by every parser)."""

    def __init__(
        self,
        option_strings: Sequence[str],
        dest: str,
        seen: set[str],
        default: Any = False,
        help: str | None = None,
    ) -> None:
        super().__init__(option_strings, dest, nargs=0, default=default, help=help)
        self.seen = seen

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        _once(self.seen, self.dest, option_string)
        setattr(namespace, self.dest, True)


class _OnceValue(argparse.Action):
    def __init__(self, option_strings: Sequence[str], dest: str, seen: set[str], **kw: Any) -> None:
        super().__init__(option_strings, dest, **kw)
        self.seen = seen

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        _once(self.seen, self.dest, option_string)
        setattr(namespace, self.dest, values)


class _Many(argparse.Action):
    """A repeatable flag; ``limit`` caps the occurrences. ``bag`` is shared by every parser, so
    values given before and after the command merge and the cap applies to the total."""

    def __init__(
        self,
        option_strings: Sequence[str],
        dest: str,
        bag: dict[str, list[Any]],
        limit: int | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(option_strings, dest, **kw)
        self.bag = bag
        self.limit = limit

    def __call__(self, parser: Any, namespace: Any, values: Any, option_string: Any = None) -> None:
        items = self.bag.setdefault(self.dest, [])
        items.append(values)
        if self.limit is not None and len(items) > self.limit:
            raise argparse.ArgumentError(self, f"at most {self.limit} times")
        setattr(namespace, self.dest, list(items))


def _once(seen: set[str], dest: str, option_string: str | None) -> None:
    if dest in seen:
        raise argparse.ArgumentError(None, f"{option_string or dest} given twice")
    seen.add(dest)


def _fail(message: str) -> NoReturn:
    raise argparse.ArgumentTypeError(message)


def _posint(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", text) or not 1 <= int(text) <= _MAX_INT:
        _fail("must be a whole number from 1 to 999999999")
    return int(text)


def _event_limit(text: str) -> int:
    """``logs --limit``: the store lists at most ``MAX_LIST_LIMIT`` events."""
    if not re.fullmatch(r"[0-9]{1,9}", text) or not 1 <= int(text) <= MAX_LIST_LIMIT:
        _fail(f"must be a whole number from 1 to {MAX_LIST_LIMIT}")
    return int(text)


def _text(text: str) -> str:
    if (
        not text.strip()
        or len(text) > _MAX_TEXT
        or any(unicodedata.category(c) in _REJECTED_CATEGORIES and c not in _JOINERS for c in text)
    ):
        _fail("must be 1 to 4096 non-blank characters without control or format characters")
    return text


def _any_text(text: str) -> str:  # ``--config`` accepts "" and lets the loader refuse it
    if len(text) > _MAX_TEXT or "\x00" in text:
        _fail("must be at most 4096 characters")
    return text


def _actor(text: str) -> str:
    if not _ACTOR.fullmatch(text):
        _fail("must be human:<name> or auto:<name> (A-Za-z0-9._@-, 1 to 64)")
    return text


def _decision_id(text: str) -> str:
    if not is_valid_id("decision_id", text):
        _fail("must be 1 to 128 of A-Za-z0-9._:@/-")
    return text


def _state(text: str) -> str:
    if not _STATE.fullmatch(text):
        _fail("must be a state name")
    return text


def _sha256(text: str) -> str:
    if not _SHA256.fullmatch(text):
        _fail("must be 64 lowercase hexadecimal digits")
    return text


def _hook(text: str) -> tuple[str, str]:
    name, sep, command = text.partition("=")
    if not sep or name not in HOOK_NAMES or not command or len(command) > _MAX_TEXT:
        _fail(f"must be <name>=<command> with a name of: {', '.join(sorted(HOOK_NAMES))}")
    return name, command


class _Builder:
    """Adds flags to one parser; every flag exits 2 when given twice."""

    def __init__(
        self, parser: argparse.ArgumentParser, seen: set[str], bag: dict[str, list[Any]]
    ) -> None:
        self.parser, self.seen, self.bag = parser, seen, bag

    def flag(self, name: str, help: str) -> None:
        self.parser.add_argument(name, action=_OnceTrue, seen=self.seen, help=help)

    def value(self, name: str, type: Callable[[str], Any], metavar: str, help: str) -> None:
        self.parser.add_argument(
            name, action=_OnceValue, seen=self.seen, type=type, metavar=metavar, help=help
        )

    def many(self, name: str, type: Callable[[str], Any], metavar: str, help: str) -> None:
        self.parser.add_argument(
            name, action=_Many, bag=self.bag, type=type, metavar=metavar, help=help
        )

    def positional(self, name: str, help: str) -> None:
        self.parser.add_argument(name, type=_text, help=help)

    # shared flag groups of the interface table
    def hooks(self) -> None:
        # the default is suppressed: a value given before the command (see _add_globals) stays
        self.parser.add_argument(
            "--hook", action=_Many, bag=self.bag, limit=MAX_FLAG_HOOKS, type=_hook,
            metavar="NAME=CMD", default=argparse.SUPPRESS, help="add a hook for this invocation",
        )  # fmt: skip

    def dry_run(self) -> None:
        self.flag("--dry-run", "show what would change and change nothing")

    def yes(self) -> None:
        self.flag("--yes", "skip the confirmation review-watch itself asks for")


def _add_globals(b: _Builder, *, suppress: bool) -> None:
    """The flags every command takes. On a subparser their defaults are suppressed so a value
    given before the command is not overwritten."""
    p, sup = b.parser, argparse.SUPPRESS
    p.add_argument(
        "--json", action=_OnceTrue, seen=b.seen, default=sup if suppress else False,
        help="print one JSON document (or the error envelope) on stdout",
    )  # fmt: skip
    for name, type_, metavar, help_ in (
        ("--config", _any_text, "PATH", "use only this config file"),
        ("--actor", _actor, "ACTOR", "human:<name> or auto:<name>"),
    ):
        p.add_argument(
            name, action=_OnceValue, seen=b.seen, type=type_, metavar=metavar, help=help_,
            default=sup if suppress else None,
        )  # fmt: skip
    for name, help_ in (("--verbose", "print diagnostics on stderr"), ("--quiet", "print less")):
        p.add_argument(
            name, action=_OnceTrue, seen=b.seen, default=sup if suppress else False, help=help_
        )
    p.add_argument(
        "--decision-id", action=_Many, bag=b.bag, limit=MAX_DECISION_IDS, type=_decision_id,
        metavar="ID", default=sup if suppress else None,
        help="a gatectl decision id (repeatable, at most 16)",
    )  # fmt: skip
    if not suppress:  # before the command; _check_flag_rules refuses it where no command takes it
        p.add_argument(
            "--hook", action=_Many, bag=b.bag, limit=MAX_FLAG_HOOKS, type=_hook,
            metavar="NAME=CMD", default=None,
            help="add a hook for this invocation (poll, accept, reject, rerun, resume)",
        )  # fmt: skip
    p.add_argument("--version", action="version", version=f"{PROG} {__version__}")


# --- the commands and their flags (interface.md, Flags) --------------------------------


def _poll(b: _Builder) -> None:
    b.value("--repo", _text, "ID", "only this repo id")
    b.flag("--no-start", "discover and record, start no review")
    b.flag("--if-nudged", "run a full cycle only when an early poll was requested and is due")
    b.hooks()


def _nudge(b: _Builder) -> None:
    """No flag and no positional of its own: nothing the caller passes reaches the request."""


def _list(b: _Builder) -> None:
    b.many("--state", _state, "S", "item or round state (repeatable)")
    b.value("--repo", _text, "ID", "only this repo id")
    b.value("--pr", _text, "PR", "only this pull request")
    b.flag("--all", "include skipped items")
    b.value("--limit", _posint, "N", "at most N items")


def _show(b: _Builder) -> None:
    b.positional("id", "item id or round id")
    b.value("--round", _posint, "N", "this round instead of the latest")
    b.flag("--draft", "print the latest draft revision")
    b.flag("--no-refresh", "do not finalize a running round first")


def _edit(b: _Builder) -> None:
    b.positional("id", "round id or item id")
    b.value("--draft-file", _text, "PATH|-", "the new draft (a file or stdin)")
    b.value("--base-revision", _posint, "N", "refuse unless the latest revision is N")


def _accept(b: _Builder) -> None:
    b.positional("id", "round id or item id")
    b.flag("--reanchor", "re-anchor a stale draft to the current head")
    b.dry_run()
    b.flag("--approve", "also approve (comment drafts only)")
    b.value("--override-escalation", _text, "SCOPE", "override an escalation of this scope")
    b.yes()
    b.value("--expect-plan", _sha256, "SHA256", "post only the plan with this hash (needs --yes)")
    b.hooks()


def _approve(b: _Builder) -> None:
    b.positional("id", "round id or item id")
    b.dry_run()
    b.value("--override-escalation", _text, "SCOPE", "override an escalation of this scope")
    b.yes()
    b.value(
        "--expect-plan", _sha256, "SHA256", "approve only the plan with this hash (needs --yes)"
    )


def _reject(b: _Builder) -> None:
    b.positional("id", "round id or item id")
    b.value("--reason-file", _text, "PATH|-", "why (a file or stdin)")
    b.dry_run()
    b.yes()
    b.hooks()


def _rerun(b: _Builder) -> None:
    b.positional("id", "item id")
    b.flag("--force", "skip the round cap")
    b.dry_run()
    b.yes()
    b.hooks()


def _resume(b: _Builder) -> None:
    b.positional("id", "round id or item id")
    b.value("--prompt-file", _text, "PATH|-", "the answer to a session escalation")
    b.dry_run()
    b.yes()
    b.hooks()


def _status(b: _Builder) -> None:
    return None


def _logs(b: _Builder) -> None:
    b.positional("id", "item id or round id")
    b.value("--round", _posint, "N", "this round only")
    b.flag("--run", "include review-run's view of each run")
    b.value("--limit", _event_limit, "N", "the newest N events (at most 10000)")


def _cron(b: _Builder) -> None:
    b.parser.add_argument("action", choices=("install", "uninstall"), help="what to do")
    b.value("--schedule", _text, "FIELDS", "five cron fields")
    b.dry_run()


def _export(b: _Builder) -> None:
    b.flag("--log", "export log.jsonl instead of audit.jsonl")
    b.value("--since", _text, "TIME", "an RFC 3339 time or a duration")


def _prune(b: _Builder) -> None:
    b.value("--older-than", _text, "DURATION", "override the retention")
    b.dry_run()


def _validate(b: _Builder) -> None:
    b.flag("--probe", "also ask forgectl who it is on each host (one whoami per host)")


def _browse(b: _Builder) -> None:
    b.value("--focus", _text, "ID", "start on this item or round")
    b.value("--result-file", _text, "PATH", "write the result here")
    b.flag("--all", "include skipped items")


# name -> (help, flag adder); iteration order is the help order.
COMMANDS: Final[dict[str, tuple[str, Callable[[_Builder], None]]]] = {
    "poll": ("find review requests and start reviews", _poll),
    "nudge": ("ask for an early poll (recorded, run by cron)", _nudge),
    "list": ("list items with their latest round", _list),
    "show": ("show one item and round", _show),
    "edit": ("edit a draft", _edit),
    "accept": ("post a draft", _accept),
    "approve": ("approve an already posted review", _approve),
    "reject": ("reject an item or a round", _reject),
    "rerun": ("start another round", _rerun),
    "resume": ("continue a held or escalated round", _resume),
    "status": ("counts and the last poll", _status),
    "validate": ("check that poll and accept can work here (read-only)", _validate),
    "logs": ("an item's events", _logs),
    "cron": ("install or remove the cron block", _cron),
    "export": ("print audit or log records", _export),
    "prune": ("delete old state", _prune),
    "browse": ("the terminal browser", _browse),
}


def build_parser(out: Output) -> argparse.ArgumentParser:
    seen: set[str] = set()  # flags already given, across the top level and the subcommand
    bag: dict[str, list[Any]] = {}  # repeatable flags' values, merged across both positions
    parser = _Parser(prog=PROG, description=DESCRIPTION, out=out)
    _add_globals(_Builder(parser, seen, bag), suppress=False)
    subs = parser.add_subparsers(dest="command", metavar="<command>", required=True)
    for name, (help_, add) in COMMANDS.items():
        sub = subs.add_parser(name, help=help_, description=help_, out=out)
        builder = _Builder(sub, seen, bag)
        _add_globals(builder, suppress=True)
        add(builder)
    return parser


# --- handlers: the registration seam ---------------------------------------------------


def not_implemented(ctx: Context) -> CommandResult:
    """The stub every command starts with."""
    raise CliError(
        "usage",
        f"{ctx.command} is not implemented yet",
        reason="usage",
        details={"command": ctx.command, "not_implemented": True},
    )


HANDLERS: dict[str, Handler] = {name: not_implemented for name in COMMANDS}
HANDLERS["cron"] = cron_command
HANDLERS["poll"] = poll_command
HANDLERS["nudge"] = nudge_command
HANDLERS["list"] = list_command
HANDLERS["show"] = show_command
HANDLERS["status"] = status_command
HANDLERS["validate"] = validate_command
HANDLERS["logs"] = logs_command
HANDLERS["edit"] = edit_command
HANDLERS["accept"] = with_flag_hooks(accept_command, pre_round=False)
HANDLERS["approve"] = approve_command
# Registration: one line per command, added by the issue that owns it (import above, line here).
HANDLERS["reject"] = with_flag_hooks(reject_command, pre_round=False)
HANDLERS["rerun"] = with_flag_hooks(rerun_command, pre_round=True)
HANDLERS["resume"] = with_flag_hooks(resume_command, pre_round=True)
HANDLERS["export"] = export_command
HANDLERS["prune"] = prune_command
HANDLERS["browse"] = browse_command
# The store's errors are already mapped (errors.py). Handlers open the store themselves.
# poll: the full cycle and its --no-start preview (poll.py).


# --- the run ---------------------------------------------------------------------------


def stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


class _Terminated(BaseException):
    """SIGTERM or SIGHUP arrived. A BaseException that is not a SystemExit, so a handler's
    ``except Exception`` and its ``finally`` cleanup behave, and no handler can swallow it by
    accident; ``main`` maps it to the signal's exit code."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _sigterm(signum: int, frame: Any) -> NoReturn:
    """SIGTERM must unwind (not die) so ``finally`` blocks, such as the gateway's process-group
    cleanup, run."""
    raise _Terminated(SIGTERM_EXIT)


def _sighup(signum: int, frame: Any) -> NoReturn:
    """SIGHUP (the terminal went away) unwinds the same way, so no gateway group is orphaned."""
    raise _Terminated(SIGHUP_EXIT)


@contextlib.contextmanager
def _signals_unwind() -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {signal.SIGTERM: signal.signal(signal.SIGTERM, _sigterm)}
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # nohup: leave it ignored
        previous[signal.SIGHUP] = signal.signal(signal.SIGHUP, _sighup)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _wants_json(argv: Sequence[str]) -> bool:
    for token in argv:
        if token == "--":
            return False
        if token == "--json":
            return True
    return False


HOOK_COMMANDS: Final = frozenset({"poll", "accept", "reject", "rerun", "resume"})


def _check_flag_rules(args: argparse.Namespace) -> None:
    if getattr(args, "hook", None) and args.command not in HOOK_COMMANDS:
        raise usage_error(f"--hook is not taken by {args.command}")
    if args.quiet and args.verbose:
        raise usage_error("--quiet and --verbose cannot be combined")
    if getattr(args, "expect_plan", None) and not getattr(args, "yes", False):
        raise usage_error("--expect-plan requires --yes")


def _default_actor(config_name: str | None, tty: bool) -> str:
    if not tty:
        return "auto:unknown"
    name = config_name
    if not name:
        try:
            name = getpass.getuser()
        except (OSError, KeyError, ImportError):
            name = None
    candidate = f"human:{name}" if name else ""
    return candidate if _ACTOR.fullmatch(candidate) else "auto:unknown"


def _context(args: argparse.Namespace, config: Any, out: Output) -> Context:
    tty = stdin_is_tty()
    if args.actor:
        actor, source = args.actor, "flag"
    else:
        actor, source = _default_actor(config.settings.me.name, tty), "default"
    return Context(
        command=args.command,
        args=args,
        config=config,
        out=out,
        json=args.json,
        quiet=args.quiet,
        verbose=args.verbose,
        actor=actor,
        actor_source=source,
        decision_ids=tuple(args.decision_id or ()),
        hooks=tuple(getattr(args, "hook", None) or ()),
        stdin_tty=tty,
    )


LOCATION_RE = re.compile(LOCATION_PATTERN)


def _where(tb: TracebackType | None) -> str:
    """The innermost frame as ``file:line in function`` (no values, no traceback)."""
    last = None
    while tb is not None:
        last, tb = tb, tb.tb_next
    if last is None:
        return "unknown"
    code = last.tb_frame.f_code
    return f"{os.path.basename(code.co_filename)}:{last.tb_lineno} in {code.co_name}"


_INTERNAL_ERROR_LOCK_S: Final = 0.25  # the best-effort write never waits for a busy log


def _log_internal_error(exc: BaseException, *, log: bool = True) -> None:
    """Append one ``internal_error`` log record (the location only, never the message or a
    traceback); any failure of the write is swallowed so the original error still exits 1."""
    if not log:  # validate writes nothing, on any path
        return
    try:
        location = _where(exc.__traceback__)
        if LOCATION_RE.fullmatch(location) is None:  # an odd file or function name: no guess
            location = "unknown"
        if not state_dir().is_dir():  # a command that creates nothing must leave nothing
            return
        writer = LogWriter(lock_timeout=_INTERNAL_ERROR_LOCK_S)
        writer.write("internal_error", "error", location=location)
    except Exception:
        return


def _fail_with(out: Output, exc: BaseException, *, log: bool = True) -> int:
    """Print the error once and return its exit code; this path itself never raises."""
    try:
        err = to_cli_error(exc)
    except Exception:
        err = fallback_error()
    try:
        out.error(err)
    except Exception:  # e.g. a detail that cannot be serialized: print the fixed envelope instead
        try:
            fallback = fallback_error()
            out.error(fallback)
            return fallback.exit_code
        except Exception:
            return err.exit_code  # even that failed: the intended exit code, silently
    if err.code == "internal" and not isinstance(exc, CliError):
        with contextlib.suppress(Exception):
            out.debug(f"internal error at {safe_line(_where(exc.__traceback__), 256)}")
        _log_internal_error(exc, log=log)
    return err.exit_code


def invoke(argv: Sequence[str], config: LoadedConfig, out: Output) -> CommandResult:
    """Run one command in this process with its own parse, flag rules and handler (the TUI's way
    in: the same code path as the command line, with the already loaded ``config``).

    Raises :class:`CliError` (or what the handler raises); never prints the result itself.
    """
    try:
        args = build_parser(out).parse_args(list(argv))
    except _Usage as problem:
        raise usage_error(str(problem)) from None
    except _Exit:
        raise usage_error("not a runnable command") from None
    out.configure(json_mode=args.json, quiet=args.quiet, verbose=args.verbose)
    _check_flag_rules(args)
    result = HANDLERS[args.command](_context(args, config, out))
    if not isinstance(result, CommandResult):
        raise TypeError("a handler must return a CommandResult")
    return result


def _run(argv: list[str], out: Output) -> int:
    try:
        args = build_parser(out).parse_args(argv)
    except _Exit as done:
        return done.status
    except _Usage as problem:
        return _fail_with(out, usage_error(str(problem)))
    out.configure(json_mode=args.json, quiet=args.quiet, verbose=args.verbose)
    try:
        _check_flag_rules(args)
        config = load_config(args.config)
        ctx = _context(args, config, out)
        result = HANDLERS[args.command](ctx)
        if not isinstance(result, CommandResult):
            raise TypeError("a handler must return a CommandResult")
        out.result(result.data, result.lines)
    except (KeyboardInterrupt, _Terminated):
        raise
    except BaseException as exc:  # every failure (also a SystemExit) is one envelope, no traceback
        return _fail_with(out, exc, log=args.command != "validate")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out = Output(sys.stdout, sys.stderr)
    out.json_mode = _wants_json(args)
    try:
        with _signals_unwind():
            try:
                return _run(args, out)
            except KeyboardInterrupt:
                out.raw_stderr(f"{PROG}: interrupted\n")
                return SIGINT_EXIT
            except _Terminated as done:
                if done.code == SIGHUP_EXIT:
                    out.raw_stderr(f"{PROG}: hangup\n")
                return done.code
    finally:
        out.finish()
