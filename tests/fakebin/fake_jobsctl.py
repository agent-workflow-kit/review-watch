"""Fake jobsctl: the commands review-watch uses, faithful to jobsctl's contract.

Pinned to jobsctl v0.36.2 (see ``tests/schemas/jobsctl/README.md``). Run by the shim that
``tests/faketools.py`` generates: ``python -I fake_jobsctl.py <state_dir> <argv...>``. Stdlib only;
it never runs a job, starts a pass, writes a crontab or touches anything outside ``<state_dir>``
(and the note file it is given). A job's status changes only when the scenario says so.

Modeled: ``--version``, ``add`` (unique keys, labels, the ``--`` argv, warnings), ``show`` (by id
prefix or ``--unique-key``), ``cancel <id>``, ``resolve``, ``capacity``, the global flags, the
argument grammar (argparse's: option values that look like options are refused, messages never
quote the input), the error envelope, exit codes, ``rank`` and ``blocked_by``, and signal behavior
(SIGINT: the ``interrupted`` error, exit 130; SIGTERM and SIGHUP: death by the signal).
Every other command (``list``, ``wait``, ``hold``, ``release``, ``retry``, ``label``, ``queues``,
``cancel`` with selectors, ``cancel --force`` of a running job (after its human gate), ``add
--wait``, ...) accepts its real flags and exits 99 with a line
on stderr (a test bug, never a jobsctl exit code). Not modeled inside the modeled commands: the
secret refusals of ``add`` (no masking set exists in the fake), hooks and ``strict_queues``. A
harness error (a bad scenario, a bug in the fake) prints ``fake jobsctl: harness error: ...`` and
exits 99. The scenario format is documented in ``tests/fakes_jobsctl.py``.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import signal
import sys
import time
from datetime import datetime, timedelta
from typing import Any, NoReturn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakecommon  # noqa: E402

PROG = "jobsctl"
DEFAULT_VERSION = "0.36.2"
DEFAULT_NOW = "2026-10-02T12:00:00.000Z"
NOT_MODELED = 99
B32 = "abcdefghijklmnopqrstuvwxyz234567"
T0 = "2026-03-10T09:00:00.000Z"
DEFAULT_KILL_GRACE = 30

# interface.md "Exit codes" / "Errors": code -> exit; checked against the pinned defs.json.
ERROR_EXIT: dict[str, int] = {
    "usage": 2, "config_invalid": 2, "tui_missing": 2, "not_found": 10, "unknown_queue": 10,
    "cancel_pending": 12, "version_skew": 12, "interrupted": 130, "vetoed": 11,
    "needs_human": 13, "refused": 20, "ambiguous": 21, "busy": 1, "internal": 1,
}  # fmt: skip
REFUSAL_REASONS = frozenset({
    "live", "not_queued", "not_held", "not_terminal", "not_releasable", "not_escalated",
    "override_required", "duplicate_key", "other_queue", "attempt_mismatch",
})  # fmt: skip
STATUSES = ("queued", "starting", "running", "held", "done", "failed", "canceled")
NON_TERMINAL = ("queued", "starting", "running", "held")
MAX_ARGV_ITEMS = 4096
MAX_ARGV_BYTES = 1024 * 1024
MAX_ENTRIES = 256
MAX_LABELS = 32
MAX_NOTE_BYTES = 4096

_QUEUE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_LABEL_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_LABEL_VALUE = re.compile(r"[A-Za-z0-9._:/#@+=,-]{0,256}")
_UNIQUE_KEY = re.compile(r"[A-Za-z0-9._:/#@+=,-]{1,256}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_DECISION_ID = re.compile(r"[A-Za-z0-9._:@/-]{1,128}")
_ACTOR = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
_DURATION = re.compile(r"([1-9][0-9]*)([smhd])")
_JOB_BODY = re.compile(r"[a-z2-7]{4,8}")
_JOB_ID = re.compile(r"jb-[a-z2-7]{8}")
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_INT = re.compile(r"-?[0-9]+")


class Fail(Exception):
    """A jobsctl error: the envelope on stdout (``--json``), a line on stderr, an exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        candidates: list[str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code not in ERROR_EXIT:
            raise ValueError(f"unknown error code {code!r}")
        if (code == "refused") != (reason is not None):
            raise ValueError("reason is required with, and only with, code 'refused'")
        if reason is not None and reason not in REFUSAL_REASONS:
            raise ValueError(f"unknown refusal reason {reason!r}")
        if (code == "ambiguous") != (candidates is not None):
            raise ValueError("candidates are required with, and only with, code 'ambiguous'")
        if candidates is not None and (
            len(candidates) < 2 or not all(_JOB_ID.fullmatch(c) for c in candidates)
        ):
            raise ValueError("candidates are at least two full job ids")
        self.code, self.message, self.reason = code, message, reason
        self.candidates, self.details = candidates, details

    @property
    def exit_code(self) -> int:
        return ERROR_EXIT[self.code]

    def envelope(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.reason is not None:
            body["reason"] = self.reason
        if self.candidates is not None:
            body["candidates"] = self.candidates
        if self.details:
            body["details"] = self.details
        return {"error": body}

    def human(self) -> str:
        lines = [f"jobsctl: error: {' '.join(self.message.split())}"]
        if self.candidates:
            lines.append("candidates: " + ", ".join(self.candidates))
        return "\n".join(lines) + "\n"


def usage(message: str, **details: Any) -> Fail:
    return Fail("usage", message, details=details or None)


def dumps(data: Any) -> str:
    return json.dumps(data) + "\n"


# --- time and ids --------------------------------------------------------------------------


def timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def job_id_for(n: int) -> str:
    """The n-th job id the fake allocates (0 to 1023): ``jb-aaaaaa`` plus two base32 digits."""
    return f"jb-aaaaaa{B32[n // 32 % 32]}{B32[n % 32]}"


# --- the job object ----------------------------------------------------------------------


def build_job(
    job_id: str = "jb-aaaaaa22",
    *,
    queue: str = "reviews",
    status: str = "queued",
    reason: str | None = None,
    hold_reason: str | None = None,
    argv: list[str] | tuple[str, ...] = ("/usr/bin/review-run", "run", "github.com/acme/widgets#7"),
    cwd: str = "/work",
    env: dict[str, str] | None = None,
    pass_env: list[str] | tuple[str, ...] = (),
    labels: list[str] | tuple[str, ...] = (),
    unique_key: str | None = None,
    priority: int = 0,
    attempt: int | None = None,
    exit_code: int | None = None,
    signal: int | None = None,
    created_at: str = T0,
    actor: str = "human:test",
    overrides: dict[str, Any] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """A job object (``defs.json`` ``job``) with the defaults jobsctl's goldens use.

    ``status`` decides the rest. ``queued``: rank 1. ``starting`` and ``running``: attempt 1.
    ``held``: ``hold_reason`` (default ``exit_13``: the job exited 13; ``escalated``: a pre-start
    hook did; ``manual``: a human held it queued). ``done``, ``failed`` and ``canceled``: ``reason``
    (defaults ``exit``, ``exit`` and ``canceled``); ``exit_code`` is the job's exit status
    (``failed``/``exit``: default 1) and ``signal`` the signal of a ``signaled`` end. Any other
    keyword replaces that field.
    """
    if status not in STATUSES:
        raise ValueError(f"unknown job status {status!r}")
    live = status in ("starting", "running", "held") and hold_reason != "manual"
    if status == "held":
        hold_reason = hold_reason or "exit_13"
        if hold_reason not in ("manual", "escalated", "exit_13"):
            raise ValueError(f"unknown hold reason {hold_reason!r}")
        live = hold_reason != "manual"
    else:
        hold_reason = None
    if status in ("queued", "starting", "running", "held"):
        reason = None
    elif reason is None:
        reason = "canceled" if status == "canceled" else "exit"
    if attempt is None:
        attempt = 1 if (live or status in ("done", "failed")) else 0
    ended = status in ("done", "failed", "canceled")
    # the exit record of the current attempt
    exit_rec: dict[str, Any] | None = None
    ran = False
    if status in ("done", "failed") and reason in ("exit", "timeout"):
        exit_rec = {"kind": "exited", "code": exit_code if exit_code is not None else (
            0 if status == "done" else 1), "signal": None, "core": False}  # fmt: skip
        ran = True
    elif reason == "signaled" or (reason == "timeout" and signal is not None):
        exit_rec = {"kind": "signaled", "code": None, "signal": signal or 9, "core": False}
        ran = True
    elif reason == "spawn_failed":
        exit_rec = {"kind": "spawn_failed", "code": None, "signal": None, "core": False}
    elif reason in ("lost", "forced"):
        exit_rec = {"kind": "unknown", "code": None, "signal": None, "core": False}
        ran = True
    elif status == "held" and hold_reason == "exit_13":
        exit_rec = {"kind": "exited", "code": 13, "signal": None, "core": False}
        ran = True
    elif status in ("done", "failed") and reason == "resolved":
        exit_rec = None
    ran = ran or status == "running"
    if (
        status in ("failed", "done")
        and reason in ("exit", "timeout")
        and exit_rec
        and (exit_rec["code"] is not None)
    ):
        ran = True
    claimed = created_at if live or (ended and attempt > 0) else None
    base_eff = {"timeout": None, "max_retries": 0, "kill_grace": DEFAULT_KILL_GRACE}
    overrides = dict(overrides or {})
    effective = dict(base_eff)
    for key in ("max_retries", "kill_grace"):
        if key in overrides:
            effective[key] = overrides[key]
    if "timeout" in overrides:
        effective["timeout"] = None if overrides["timeout"] == "none" else overrides["timeout"]
    obj: dict[str, Any] = {
        "id": job_id,
        "queue": queue,
        "status": status,
        "reason": reason,
        "hold_reason": hold_reason,
        "argv": list(argv),
        "cwd": cwd,
        "env": dict(env or {}),
        "pass_env": list(pass_env),
        "labels": sorted(set(labels)),
        "unique_key": unique_key,
        "priority": priority,
        "pinned": False,
        "rank": 1 if status == "queued" else None,
        "attempt": attempt,
        "retried_from_attempt": None,
        "overrides": overrides,
        "effective": effective,
        "not_before": None,
        "blocked_by": None,
        "force_requested_by": None,
        "override_hooks": [],
        "shim_lost": False,
        "created_at": created_at,
        "enqueued_at": created_at,
        "status_changed_at": created_at,
        "claimed_at": claimed,
        "ended_at": created_at if ended else None,
        "actor": actor,
        "decision_ids": [],
        "exit": exit_rec,
        "leftovers": 0 if ran and exit_rec and exit_rec["kind"] != "unknown" else None,
        "resolved_path": (
            (argv[0] if argv and argv[0].startswith("/") else "/usr/bin/job") if ran else None
        ),
        "resolved_by": None,
        "note": None,
    }
    if status == "running":
        obj["resolved_path"] = argv[0] if argv and argv[0].startswith("/") else "/usr/bin/job"
    if reason == "resolved":
        obj["resolved_by"] = "human:test"
    if reason == "forced":
        obj["force_requested_by"] = "human:test"
    unknown = set(fields) - set(obj)
    if unknown:
        raise ValueError(f"unknown job fields {sorted(unknown)}")
    obj.update(fields)
    return obj


def attempts_for(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The attempts of a job as ``show`` lists them: earlier ones failed with exit 1, the last
    follows the job's own status."""
    out: list[dict[str, Any]] = []
    n = job["attempt"]
    base_eff = {"timeout": None, "max_retries": 0, "kill_grace": DEFAULT_KILL_GRACE}
    for k in range(1, n + 1):
        last = k == n
        status, reason = (job["status"], job["reason"]) if last else ("failed", "exit")
        hold = job["hold_reason"] if last and status == "held" else None
        rec = job["exit"] if last else {"kind": "exited", "code": 1, "signal": None, "core": False}
        started = status == "running" or (rec is not None and rec["kind"] != "spawn_failed")
        claimed = job["claimed_at"] or job["created_at"]
        if not last:
            ended = job["created_at"]
        elif status in ("starting", "running"):
            ended = None
        else:
            ended = job["ended_at"] or job["status_changed_at"]
        out.append(
            {
                "attempt": k,
                "status": status,
                "reason": reason,
                "hold_reason": hold,
                "claimed_at": claimed,
                "running_at": claimed if started else None,
                "ended_at": ended,
                "exit": rec,
                "leftovers": (job["leftovers"] if last else 0),
                "resolved_path": (
                    (job["resolved_path"] if last else "/usr/bin/job") if started else None
                ),
                "effective": (job["effective"] if last else base_eff) if started else None,
                "escalated_hooks": ["pre-start:0"] if hold == "escalated" else [],
                "vetoed_by": None,
                "hook_messages": (
                    [{"hook_id": "pre-start:0", "outcome": "escalate", "message": "ask a human"}]
                    if hold == "escalated" else []),
                "decision_ids": [],
                "force_requested_by": job["force_requested_by"] if last else None,
                "resolved_by": job["resolved_by"] if last else None,
                "note": job["note"] if last else None,
                "jobsctl_version": DEFAULT_VERSION,
            }
        )  # fmt: skip
    return out


def job_detail(job: dict[str, Any], scenario: dict[str, Any], *, output: bool) -> dict[str, Any]:
    detail = dict(job)
    detail["attempts"] = job.get("attempts") or attempts_for(job)
    # the output is what the scenario says the job printed; without it there is none (null)
    detail["output"] = scenario.get("outputs", {}).get(job["id"]) if output else None
    return detail


def public(job: dict[str, Any]) -> dict[str, Any]:
    """The job as ``add``, ``cancel`` and the change commands print it (no ``attempts``)."""
    return {k: v for k, v in job.items() if k not in ("attempts", "outputs")}


# --- parsing -----------------------------------------------------------------------------

GLOBAL_FLAGS = ("--json", "--verbose", "--quiet")
GLOBAL_VALUES = ("--config",)
_MUT_FLAGS = ("--dry-run", "--yes")
_MUT_VALUES = ("--actor", "--decision-id")
_SELECTORS = ("--queue", "--label", "--unique-key")
COMMAND_FLAGS: dict[str, tuple[str, ...]] = {
    "add": ("--top", "--pin", "--no-start", "--wait", *_MUT_FLAGS),
    "list": ("--all",),
    "show": ("--no-output",),
    "move": ("--top", "--bottom", *_MUT_FLAGS),
    "pin": _MUT_FLAGS,
    "unpin": _MUT_FLAGS,
    "priority": _MUT_FLAGS,
    "hold": _MUT_FLAGS,
    "release": ("--override-escalation", *_MUT_FLAGS),
    "resolve": _MUT_FLAGS,
    "cancel": ("--all", "--force", *_MUT_FLAGS),
    "retry": ("--top", *_MUT_FLAGS),
    "label": _MUT_FLAGS,
    "reconcile": ("--dry-run",),
    "prune": _MUT_FLAGS,
    "export": ("--audit", "--log"),
    "cron": ("--dry-run",),
    "run": ("--loop",),
}
COMMAND_VALUES: dict[str, tuple[str, ...]] = {
    "add": ("--queue", "--unique-key", "--priority", "--cwd", "--env", "--pass-env", "--label",
            "--timeout", "--max-retries", "--kill-grace", "--wait-timeout", *_MUT_VALUES),
    "list": (*_SELECTORS, "--status", "--limit"),
    "show": ("--unique-key", "--attempt"),
    "move": ("--before", "--after", *_MUT_VALUES),
    "pin": _MUT_VALUES, "unpin": _MUT_VALUES, "priority": _MUT_VALUES, "hold": _MUT_VALUES,
    "release": _MUT_VALUES,
    "resolve": ("--as", "--note-file", *_MUT_VALUES),
    "cancel": (*_SELECTORS, "--wait-timeout", *_MUT_VALUES),
    "retry": ("--attempt", "--timeout", "--max-retries", "--kill-grace", *_MUT_VALUES),
    "label": _MUT_VALUES,
    "capacity": ("--queue",),
    "prune": ("--older-than", *_MUT_VALUES),
    "export": ("--since", "--after-seq"),
    "run": ("--interval", "--max-starts"),
    "browse": ("--focus", "--result-file"),
    "wait": ("--timeout",),
}  # fmt: skip
REPEATABLE = ("--env", "--pass-env", "--label", "--decision-id", "--status")
COMMANDS = ("add", "list", "show", "wait", "move", "pin", "unpin", "priority", "hold", "release",
            "resolve", "cancel", "retry", "label", "capacity", "queues", "run", "reconcile",
            "prune", "export", "cron", "browse")  # fmt: skip
MODELED = ("add", "show", "cancel", "resolve", "capacity")


class Args:
    def __init__(self) -> None:
        self.command: str | None = None
        self.json = False
        self.flags: set[str] = set()
        self.values: dict[str, str] = {}
        self.multi: dict[str, list[str]] = {}
        self.positional: list[str] = []
        self.argv: list[str] = []  # the job argv of add, after --
        self.version = False
        self.help = False


ENV_NAME_MESSAGE = "use [A-Za-z_][A-Za-z0-9_]{0,127}"
JOB_ID_MESSAGE = (
    "invalid job id: a job id is jb- plus 8 characters of a-z2-7, or a prefix of at least 4 "
    "characters"
)
DECLARED_OPTIONS = frozenset(
    {"-h", "--help", "--version", "--triggered", *GLOBAL_FLAGS, *GLOBAL_VALUES,
     *(o for group in (COMMAND_FLAGS, COMMAND_VALUES) for names in group.values() for o in names)}
)  # fmt: skip
MAX_POSITIONS = 8
# the positionals each command requires, as argparse names them in its message
REQUIRED_POSITIONALS: dict[str, tuple[str, ...]] = {
    "wait": ("id",), "move": ("id",), "pin": ("id",), "unpin": ("id",), "hold": ("id",),
    "release": ("id",), "resolve": ("id",), "retry": ("id",), "priority": ("id", "value"),
    "label": ("id", "labels"), "cron": ("<install|uninstall>",),
}  # fmt: skip
ID_POSITIONALS = ("show", "cancel", "wait", "move", "pin", "unpin", "hold", "release", "resolve",
                  "retry", "priority")  # fmt: skip


def command_of(head: list[str]) -> str | None:
    """cli.py ``_command_of``: the first non-flag token, skipping the value of ``--config``."""
    skip = False
    for token in head:
        if skip:
            skip = False
        elif token == "--config":
            skip = True
        elif not token.startswith("-"):
            return token
    return None


def unrecognized(token: str, tokens: list[str]) -> Fail:
    """cli_surface.py ``Parser._unrecognized``: an option some command declares is named, any
    other text is given by its position(s), never quoted."""
    name = token.partition("=")[0]
    if name in DECLARED_OPTIONS:
        return usage("unrecognized argument: " + name)
    found = [str(i) for i, t in enumerate(tokens, 1) if t == token]
    if len(found) > MAX_POSITIONS:
        where = f"{', '.join(found[:MAX_POSITIONS])}, or later ({len(found)} occurrences in total)"
    else:
        where = ", ".join(found[:-1]) + " or " + found[-1] if len(found) > 1 else found[0]
    return usage(f"unrecognized argument at position {where}")


def parse(argv: list[str]) -> Args:
    """argparse's surface: exact option names, no abbreviations, values as ``--opt v`` or
    ``--opt=v``, a value that looks like an option refused (``fakecommon.option_like``), a bare
    ``--`` ending the options of any command. ``add`` takes its job argv after ``--``. Values
    are checked as they are consumed and no message quotes the input."""
    args = Args()
    words = list(argv)
    if "--" in words:
        cut = words.index("--")
        if command_of(words[:cut]) == "add":
            args.argv = words[cut + 1 :]
            words = words[:cut]
    tokens = list(words)
    extras: list[str] = []
    only_positionals = False
    i = 0
    while i < len(words):
        tok = words[i]
        i += 1
        if not only_positionals and tok == "--":
            only_positionals = True
            continue
        if not only_positionals and tok in ("--help", "-h"):
            args.help = True
            return args
        flags = GLOBAL_FLAGS + COMMAND_FLAGS.get(args.command or "", ())
        values = GLOBAL_VALUES + COMMAND_VALUES.get(args.command or "", ())
        name, eq, inline = tok.partition("=")
        # argparse looks the name up before its space rule: ``--opt=a b`` is an option.
        known_with_value = bool(eq) and name in flags + values
        if not only_positionals and (known_with_value or fakecommon.option_like(tok)):
            if name == "--version" and args.command is None and not eq:
                args.version = True
                return args
            if not name.startswith("--"):
                extras.append(tok)
            elif name in flags:
                if eq:
                    raise usage(f"argument {name}: takes no value")
                args.flags.add(name)
            elif name in values:
                if eq:
                    value = inline
                elif i < len(words) and not fakecommon.option_like(words[i]):
                    value = words[i]
                    i += 1
                else:
                    raise usage(f"argument {name}: expected one argument")
                check_value(args.command, name, value)
                args.values[name] = value
                if name in REPEATABLE:
                    args.multi.setdefault(name, []).append(value)
            else:
                extras.append(tok)
        elif args.command is None:
            if tok not in COMMANDS:
                raise usage("unknown command: choose from " + ", ".join(COMMANDS))
            args.command = tok
        else:
            if args.command in ID_POSITIONALS and not args.positional:
                check_job_id(tok, "id")
            elif args.command == "priority" and len(args.positional) == 1:
                number(tok, -1000, 1000, "N", "priority")
            args.positional.append(tok)
    if args.command is None:
        if extras:
            raise unrecognized(extras[0], tokens)
        raise usage("a command is required (see --help)")
    args.json = "--json" in args.flags
    low, high = positional_limits(args.command)
    missing = REQUIRED_POSITIONALS.get(args.command, ())[len(args.positional) :]
    if len(args.positional) < low and missing:
        raise usage("the following arguments are required: " + ", ".join(missing))
    extras.extend(args.positional[high:])
    if extras:
        raise unrecognized(extras[0], tokens)
    if "--verbose" in args.flags and "--quiet" in args.flags:
        raise usage("--verbose and --quiet cannot be combined")
    check_command(args)
    return args


def positional_limits(command: str) -> tuple[int, int]:
    if command in ("show", "cancel"):
        return 0, 1
    if command == "priority":
        return 2, 2
    if command in ID_POSITIONALS:
        return 1, 1
    if command == "label":
        return 3, 99
    if command == "cron":
        return 1, 1
    return 0, 0


def check_job_id(text: str, name: str) -> None:
    body = text[3:] if text.startswith("jb-") else text
    if not _JOB_BODY.fullmatch(body):
        raise usage(f"argument {name}: {JOB_ID_MESSAGE}")


def check_value(command: str | None, name: str, value: str) -> None:
    """The ``type=`` callables of cli_values.py (their messages, as ``argument <name>: ...``)."""
    if name == "--actor":
        if not _ACTOR.fullmatch(value):
            raise usage(
                f"argument {name}: actor must look like human:<name> or auto:<name> "
                "(name: 1 to 64 of A-Za-z0-9._@-)"
            )
        if value == "auto:jobsctl":
            raise usage(
                f"argument {name}: the actor auto:jobsctl is reserved for jobsctl's own transitions"
            )
    elif name == "--decision-id":
        if not _DECISION_ID.fullmatch(value):
            raise usage(
                f"argument {name}: invalid decision id: 1 to 128 characters from [A-Za-z0-9._:@/-]"
            )
    elif name == "--queue":
        if not _QUEUE.fullmatch(value):
            raise usage(f"argument {name}: invalid queue name: use [a-z0-9][a-z0-9_-]{{0,63}}")
    elif name == "--unique-key":
        if not _UNIQUE_KEY.fullmatch(value):
            raise usage(
                f"argument {name}: invalid unique key: 1 to 256 characters from "
                "[A-Za-z0-9._:/#@+=,-]"
            )
    elif name == "--status":
        if value not in STATUSES:
            choices = ", ".join(repr(x) for x in STATUSES)
            raise usage(f"argument {name}: invalid choice (choose from {choices})")
    elif name == "--as":
        if value not in ("done", "failed", "canceled"):
            raise usage(
                f"argument {name}: invalid choice (choose from 'done', 'failed', 'canceled')"
            )
    elif name == "--attempt" or name == "--limit" or name == "--max-starts":
        number(value, 1, None, name, "number")
    elif name == "--after-seq":
        number(value, 0, None, name, "number")
    elif name == "--priority":
        number(value, -1000, 1000, name, "priority")
    elif name == "--max-retries":
        number(value, 0, 100, name, "max retries")
    elif name == "--cwd":
        if "\x00" in value:
            raise usage(f"argument {name}: --cwd contains a NUL byte")
        if "\n" in value:
            raise usage(f"argument {name}: --cwd contains a newline")
        if not value.startswith("/"):
            raise usage(f"argument {name}: --cwd must be an absolute path")
    elif name == "--env":
        check_env_assign(value)
    elif name == "--pass-env":
        check_env_name(value, name)
    elif name == "--label":
        if command in ("add", "list", "cancel"):
            parse_label(value, name)
    elif name in ("--kill-grace", "--interval", "--older-than"):
        duration(value, name)
    elif name == "--timeout":
        if not (command in ("add", "retry") and value == "none"):
            duration(value, name)
    elif name == "--wait-timeout":
        if not (command == "cancel" and value == "0"):
            duration(value, name)
    elif name in ("--before", "--after", "--focus"):
        check_job_id(value, name)


def check_env_name(text: str, name: str) -> None:
    if name == "--pass-env" and "=" in text:
        raise usage(
            f"argument {name}: invalid variable name: --pass-env takes a name, not NAME=value"
        )
    if not _ENV_NAME.fullmatch(text):
        raise usage(f"argument {name}: invalid variable name: {ENV_NAME_MESSAGE}")
    if text.startswith("JOBSCTL_"):
        raise usage(f"argument {name}: invalid variable name: JOBSCTL_ is reserved")


def check_env_assign(text: str) -> None:
    name, sep, value = text.partition("=")
    if not sep:
        raise usage("argument --env: invalid --env entry: expected NAME=value")
    check_env_name(name, "--env")
    if "\x00" in value:
        raise usage("argument --env: an --env value contains a NUL byte")
    if len(value.encode("utf-8", "surrogateescape")) > 128 * 1024:
        raise usage("argument --env: an --env value is over 128 KiB")


def check_command(args: Args) -> None:
    if args.command == "add":
        check_add_values(args)
    v = args.values
    if args.command == "show" and (len(args.positional) == 1) == ("--unique-key" in v):
        raise usage("show needs exactly one of <id> and --unique-key")
    if args.command == "cancel":
        selectors = [s for s in _SELECTORS if s in v or s in args.multi]
        if args.positional and selectors:
            raise usage("an id cannot be combined with selectors")
        if not args.positional and not selectors:
            raise usage("cancel needs an id or a selector (--queue, --label, --unique-key)")
        if "--all" in args.flags and not selectors:
            raise usage("--all needs a selector")
        if "--force" in args.flags and selectors and selectors != ["--unique-key"]:
            raise usage("--force cannot be combined with selectors other than --unique-key")
        if "--wait-timeout" in v and "--force" not in args.flags:
            raise usage("--wait-timeout needs --force")


def number(text: str, low: int, high: int | None, name: str, what: str = "number") -> int:
    if not _INT.fullmatch(text):
        raise usage(f"argument {name}: invalid {what}: not an integer")
    digits = text.lstrip("-").lstrip("0")
    value = None if len(digits) > 18 else int(text)
    if value is None or value < low or (high is not None and value > high):
        bound = f"at least {low}" if high is None else f"{low} to {high}"
        raise usage(f"argument {name}: invalid {what}: must be {bound}")
    return value


def duration(text: str, name: str) -> int:
    m = _DURATION.fullmatch(text)
    if not m:
        raise usage(
            f"argument {name}: invalid duration: a duration is <integer><unit> with unit s, m, h "
            "or d, the integer at least 1 without leading zeros (e.g. 30s, 10m)"
        )
    if len(m.group(1)) > 12 or int(m.group(1)) * _UNIT[m.group(2)] > 100 * 365 * 86400:
        raise usage(f"argument {name}: invalid duration: a duration is at most 100 years")
    return int(m.group(1)) * _UNIT[m.group(2)]


def parse_label(text: str, name: str = "--label") -> tuple[str, str]:
    key, sep, value = text.partition("=")
    if not sep:
        raise usage(f"argument {name}: invalid label: expected key=value")
    if not _LABEL_KEY.fullmatch(key):
        raise usage(f"argument {name}: invalid label key: use [a-z0-9][a-z0-9_.-]{{0,63}}")
    if not _LABEL_VALUE.fullmatch(value):
        raise usage(
            f"argument {name}: invalid label value: 0 to 256 characters from [A-Za-z0-9._:/#@+=,-]"
        )
    return key, value


def check_add_values(args: Args) -> None:
    argv = args.argv
    if not argv:
        raise usage("add needs a command: put its argv after --")
    if len(argv) > MAX_ARGV_ITEMS:
        raise usage(f"argv has more than {MAX_ARGV_ITEMS} arguments")
    if any("\x00" in a for a in argv):
        raise usage("an argv element contains a NUL byte")
    if sum(len(a.encode("utf-8", "surrogateescape")) for a in argv) > MAX_ARGV_BYTES:
        raise usage("argv is larger than 1 MiB in total")
    if len(args.multi.get("--env", ())) > MAX_ENTRIES:
        raise usage("more than 256 --env entries")
    if len(args.multi.get("--pass-env", ())) > MAX_ENTRIES:
        raise usage("more than 256 --pass-env entries")
    labels = {parse_label(x) for x in args.multi.get("--label", ())}
    if len(labels) > MAX_LABELS:
        raise usage(f"a job has at most {MAX_LABELS} labels", limit=MAX_LABELS)
    if "--dry-run" in args.flags and "--wait" in args.flags:
        raise usage("--dry-run cannot be combined with --wait")
    if "--wait-timeout" in args.values and "--wait" not in args.flags:
        raise usage("--wait-timeout needs --wait")
    names = [x.partition("=")[0] for x in args.multi.get("--env", ())]
    if len(set(names)) != len(names):
        raise usage("an --env name is given more than once")
    if set(names) & set(args.multi.get("--pass-env", ())):
        raise usage("a name is given with both --env and --pass-env")


# --- the world: jobs, queues, capacity ---------------------------------------------------


class World:
    def __init__(self, scenario: dict[str, Any], state: dict[str, Any]) -> None:
        self.scenario = scenario
        self.state = state
        self.now = parse_ts(scenario.get("now", DEFAULT_NOW))

    def jobs(self) -> dict[str, dict[str, Any]]:
        """Seeds, then jobs the fake created, then the changes it made, then the scenario's
        overlay (a test's late edit of a job, keyed by job id or unique key)."""
        found: dict[str, dict[str, Any]] = {}
        for j in self.scenario.get("jobs", ()):
            found[j["id"]] = j
        for j in self.state.get("created", ()):
            found[j["id"]] = j
        for jid, j in self.state.get("changes", {}).items():
            found[jid] = j
        for key, patch in self.scenario.get("overlay", {}).items():
            for jid, j in list(found.items()):
                if key in (jid, j.get("unique_key")):
                    found[jid] = {**j, **patch}
        return self.decorate(found)

    def position(self, job_id: str) -> int:
        """Where the job sits in its queue (lower is earlier); seeds all sit at 0."""
        return int(self.state.get("positions", {}).get(job_id, 0))

    def env_file_state(self) -> str:
        """``none`` (no env_file configured), ``available`` or ``unavailable``."""
        default = "available" if self.scenario.get("env_defined") else "none"
        return str(self.scenario.get("env_file", default))

    def decorate(self, found: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """``rank`` and ``blocked_by`` of every queued job, as order.py computes them: the rank is
        the place among the queue's queued jobs by pinned first, priority (highest first),
        position, id; ``blocked_by`` is the first of ``not_before``, ``env_file_unavailable``,
        ``queue_paused``, ``global_paused`` that applies."""
        queued = [j for j in found.values() if j["status"] == "queued"]

        def order(j: dict[str, Any]) -> tuple[int, int, int, str]:
            return (-int(bool(j["pinned"])), -int(j["priority"]), self.position(j["id"]), j["id"])

        out: dict[str, dict[str, Any]] = {}
        for jid, j in found.items():
            if j["status"] != "queued":
                out[jid] = j
                continue
            mine = [o for o in queued if o["queue"] == j["queue"]]
            rank = 1 + sum(1 for o in mine if order(o) < order(j))
            out[jid] = {**j, "rank": rank, "blocked_by": self.blocked_by(j)}
        return out

    def blocked_by(self, job: dict[str, Any]) -> str | None:
        if job.get("not_before") and parse_ts(job["not_before"]) > self.now:
            return "not_before"
        if job.get("pass_env") and self.env_file_state() == "unavailable":
            return "env_file_unavailable"
        if self.queue_cap(job["queue"]) == 0:
            return "queue_paused"
        if self.scenario.get("global_cap") == 0:
            return "global_paused"
        return None

    def resolve(self, text: str) -> dict[str, Any]:
        body = text[3:] if text.startswith("jb-") else text
        if not _JOB_BODY.fullmatch(body):
            raise usage(JOB_ID_MESSAGE)
        jobs = self.jobs()
        matches = sorted(j for j in jobs if j[3:].startswith(body))
        if not matches:
            raise Fail("not_found", f"no job matches 'jb-{body}'")
        if len(matches) > 1:
            raise Fail("ambiguous", f"'jb-{body}' matches {len(matches)} jobs", candidates=matches)
        return jobs[matches[0]]

    def by_unique_key(self, key: str) -> dict[str, Any]:
        found = [j for j in self.jobs().values() if j["unique_key"] == key]
        live = [j for j in found if j["status"] in NON_TERMINAL]
        pool = live or sorted(found, key=lambda j: (j["created_at"], j["id"]))[-1:]
        if not pool:
            raise Fail("not_found", "no job has that unique key")
        return pool[0]

    def next_id(self) -> str:
        taken = set(self.jobs())
        n = int(self.state.get("next", 1))
        while job_id_for(n) in taken:
            n += 1
        self.state["next"] = n + 1
        return job_id_for(n)

    def clock(self) -> str:
        return timestamp(self.now + timedelta(seconds=len(self.state.get("created", ()))))

    def store(self, job: dict[str, Any]) -> None:
        jid = job["id"]
        if any(j["id"] == jid for j in self.state.get("created", ())):
            self.state["created"] = [job if j["id"] == jid else j for j in self.state["created"]]
        else:
            self.state.setdefault("changes", {})[jid] = job

    def queue_known(self, name: str) -> bool:
        return name in self.scenario.get("queues", {}) or any(
            j["queue"] == name for j in self.jobs().values()
        )

    def queue_cap(self, name: str) -> int | None:
        cfg = self.scenario.get("queues", {}).get(name, {})
        return cfg["cap"] if "cap" in cfg else self.scenario.get("default_cap")


def capacity_doc(world: World, queue: str | None) -> dict[str, Any]:
    jobs = list(world.jobs().values())
    names = sorted(
        {q for q in world.scenario.get("queues", {})} | {j["queue"] for j in jobs}
        if queue is None
        else {queue}
    )
    gcap = world.scenario.get("global_cap")

    def counts(name: str) -> tuple[int, int, int]:
        mine = [j for j in jobs if j["queue"] == name]
        running = sum(1 for j in mine if j["status"] in ("starting", "running"))
        queued = [j for j in mine if j["status"] == "queued"]
        ready = sum(
            1 for j in queued if not j["not_before"] or parse_ts(j["not_before"]) <= world.now
        )
        return running, len(queued), ready

    total_running = 0
    total_queued = 0
    for name in {q for q in world.scenario.get("queues", {})} | {j["queue"] for j in jobs}:
        running, queued, ready = counts(name)
        cap = world.queue_cap(name)
        total_running += running
        total_queued += ready if cap is None else min(ready, max(0, cap - running))
    gfree = None if gcap is None else max(0, gcap - total_running - total_queued)
    rows = []
    for name in names:
        running, queued, _ = counts(name)
        cap = world.queue_cap(name)
        free = None if cap is None else max(0, cap - running - queued)
        limits = [x for x in (free, gfree) if x is not None]
        rows.append(
            {
                "queue": name,
                "known": world.queue_known(name),
                "cap": cap,
                "running": running,
                "queued": queued,
                "free": free,
                "effective_free": min(limits) if limits else None,
            }
        )
    return {
        "queues": rows,
        "global": {"cap": gcap, "running": total_running, "queued": total_queued, "free": gfree},
    }


# --- commands ----------------------------------------------------------------------------


def stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def actor_of(args: Args) -> str:
    return args.values.get("--actor") or ("human:user" if stdin_is_tty() else "auto:unknown")


def caller_cwd() -> str:
    """add.py ``caller_cwd``: ``$PWD`` when it names the current directory (as a shell sets it),
    else the resolved path."""
    pwd = os.environ.get("PWD")
    try:
        if pwd and os.path.isabs(pwd) and os.path.samefile(pwd, "."):
            return pwd
    except OSError:
        pass  # a stale or unreadable $PWD: fall back to the resolved directory
    return os.getcwd()


def cmd_add(world: World, args: Args) -> tuple[str, str]:
    v = args.values
    queue = v.get("--queue", "default")
    key = v.get("--unique-key")
    dry = "--dry-run" in args.flags
    held = None
    if key is not None:
        held = next(
            (
                j
                for j in world.jobs().values()
                if j["unique_key"] == key and j["status"] in NON_TERMINAL
            ),
            None,
        )
    warnings: list[dict[str, Any]] = []
    if held is not None:
        if held["status"] == "held":
            message = f"{held['id']} holds the key and is held"
            warnings.append({"code": "existing_job_held", "message": message, "job_id": held["id"]})
        return render_add(args, False, False, dry, warnings, public(held))
    cwd = v.get("--cwd")
    if cwd is None:
        cwd = caller_cwd()
    cwd = "/" + posixpath.normpath(cwd).lstrip("/")
    env_file = world.env_file_state()
    defined = set(world.scenario.get("env_defined", ())) if env_file == "available" else set()
    why = {
        "unavailable": "env_file is unavailable",
        "none": "no env_file is configured",
        "available": "it is not defined in env_file",
    }[env_file]
    for name in dict.fromkeys(args.multi.get("--pass-env", ())):
        if name not in defined:
            warnings.append({"code": "pass_env_undefined",
                             "message": f"--pass-env {name}: {why}",
                             "variable": name})  # fmt: skip
    if dry:
        return render_add(args, False, False, True, warnings, None)
    queue_created = not world.queue_known(queue)
    overrides: dict[str, Any] = {}
    if "--timeout" in v:
        overrides["timeout"] = "none" if v["--timeout"] == "none" else duration(v["--timeout"], "")
    if "--max-retries" in v:
        overrides["max_retries"] = int(v["--max-retries"])
    if "--kill-grace" in v:
        overrides["kill_grace"] = duration(v["--kill-grace"], "")
    created_at = world.clock()
    job_id = world.next_id()
    positions = world.state.setdefault("positions", {})
    if "--top" in args.flags:
        positions[job_id] = min([0, *positions.values()]) - 1
    else:
        positions[job_id] = max([0, *positions.values()]) + 1
    job = build_job(
        job_id,
        queue=queue,
        argv=args.argv,
        cwd=cwd,
        env={x.partition("=")[0]: x.partition("=")[2] for x in args.multi.get("--env", ())},
        pass_env=list(dict.fromkeys(args.multi.get("--pass-env", ()))),
        labels=[x for x in args.multi.get("--label", ())],
        unique_key=key,
        priority=int(v.get("--priority", "0")),
        created_at=created_at,
        actor=actor_of(args),
        overrides=overrides,
        pinned="--pin" in args.flags,
        decision_ids=list(args.multi.get("--decision-id", ())),
    )
    world.state.setdefault("created", []).append(job)
    return render_add(args, True, queue_created, False, warnings, public(world.jobs()[job_id]))


def render_add(
    args: Args, created: bool, queue_created: bool, dry: bool, warnings: list[dict[str, Any]],
    job: dict[str, Any] | None,
) -> tuple[str, str]:  # fmt: skip
    if args.json:
        return dumps({"created": created, "queue_created": queue_created, "dry_run": dry,
                      "waited": False, "warnings": warnings, "job": job}), ""  # fmt: skip
    err = ""
    if "--quiet" not in args.flags:
        if queue_created:
            name = job["queue"] if job else ""
            err += f"jobsctl: warning: the queue {name} was created on first use\n"
        for w in warnings:
            err += f"jobsctl: warning: {w['message']}\n"
    return (job["id"] + "\n" if job else ""), err


def cmd_show(world: World, args: Args, target: dict[str, Any]) -> str:
    if "--attempt" in args.values:
        n = int(args.values["--attempt"])
        if n > target["attempt"]:
            raise Fail("not_found", f"job {target['id']} has no attempt {n}")
    detail = job_detail(target, world.scenario, output="--no-output" not in args.flags)
    if args.json:
        return dumps(detail)
    return (
        "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v)}" for k, v in detail.items())
        + "\n"
    )


def human_only(args: Args) -> bool:
    """actors.py ``require_human``: a TTY on stdin, or ``--actor human:<name>`` (either one)."""
    actor = args.values.get("--actor")
    return stdin_is_tty() or (actor is not None and actor.startswith("human:"))


def end_job(
    world: World, job: dict[str, Any], status: str, reason: str, **fields: Any
) -> dict[str, Any]:
    now = timestamp(world.now)
    return {
        **job,
        "status": status,
        "reason": reason,
        "hold_reason": None,
        "rank": None,
        "not_before": None,
        "blocked_by": None,
        "override_hooks": [],
        "ended_at": now,
        "status_changed_at": now,
        **fields,
    }


class NotModeled(Exception):
    """A behavior the fake does not model: exit 99 with a clear line on stderr, never a jobsctl
    outcome."""


def human_only_error(flag: str) -> Fail:
    return Fail(
        "needs_human",
        f"{flag} needs a human: run it from a terminal or pass --actor human:<user>",
    )


def cmd_cancel(world: World, args: Args, target: dict[str, Any]) -> tuple[str, int]:
    dry = "--dry-run" in args.flags
    status = target["status"]
    changed = False
    job = target
    if status == "running":
        if "--force" not in args.flags:
            raise Fail("refused", f"{target['id']} is running; cancel --force stops it",
                       reason="live")  # fmt: skip
        if not human_only(args):
            raise human_only_error("cancel --force")
        raise NotModeled("cancel --force of a running job (the shim, the kill and the wait)")
    if status in ("queued", "held", "starting"):
        keep = {} if target.get("exit") else {"exit": None}
        job = end_job(world, target, "canceled", "canceled", **keep)
        changed = True
        if not dry:
            world.store(job)
    doc = {"changed": changed, "dry_run": dry, "jobs": [public(job)], "refused": []}
    if args.json:
        return dumps(doc), 0
    return human_change(args, job, changed, "canceled"), 0


def human_change(args: Args, job: dict[str, Any], changed: bool, verb: str) -> str:
    """The human line of cancel, resolve and the other change commands (``--quiet``: none)."""
    if "--quiet" in args.flags:
        return ""
    prefix = "would " if "--dry-run" in args.flags else ""
    state = verb if changed else "already " + job["status"]
    return f"{prefix}{job['id']}: {state}\n"


def read_note(args: Args, run: fakecommon.FakeRun) -> str | None:
    """The ``--note-file`` text (stdin for ``-``, which the call record keeps even when the note
    is refused). At most 4096 bytes of UTF-8."""
    path = args.values.get("--note-file")
    if path is None:
        return None
    try:
        if path == "-":
            data = run.read_stdin(MAX_NOTE_BYTES + 1)
        else:
            if not os.path.isfile(path):
                raise OSError
            with open(path, "rb") as f:
                data = f.read(MAX_NOTE_BYTES + 1)
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise usage("the note cannot be read as UTF-8 text") from None
    if len(data) > MAX_NOTE_BYTES:
        raise usage("the note is over 4096 bytes")
    return text


def cmd_resolve(
    world: World, args: Args, target: dict[str, Any], note: str | None
) -> tuple[str, int]:
    dry = "--dry-run" in args.flags
    as_ = args.values.get("--as", "done")
    if target["status"] == as_ and target["reason"] == "resolved":
        job, changed = target, False
    elif target["status"] != "held":
        raise Fail("refused", f"{target['id']} is {target['status']}, not held",
                   reason="not_held", details={"status": target["status"]})  # fmt: skip
    else:
        job = end_job(world, target, as_, "resolved", resolved_by=actor_of(args), note=note)
        changed = True
        if not dry:
            world.store(job)
    doc = {"changed": changed, "dry_run": dry, "job": public(job)}
    return (dumps(doc) if args.json else human_change(args, job, changed, "resolved")), 0


def cmd_capacity(world: World, args: Args) -> str:
    doc = capacity_doc(world, args.values.get("--queue"))
    if args.json:
        return dumps(doc)
    if "--quiet" in args.flags:
        return ""
    lines = [
        f"{r['queue']}: cap={r['cap']} running={r['running']} queued={r['queued']} "
        f"free={r['free']} effective_free={r['effective_free']}\n"
        for r in doc["queues"]
    ]
    g = doc["global"]
    lines.append(
        f"global: cap={g['cap']} running={g['running']} queued={g['queued']} free={g['free']}\n"
    )
    return "".join(lines)


# --- driver ------------------------------------------------------------------------------


def fail_from(spec: dict[str, Any]) -> Fail:
    known = {"code", "message", "reason", "candidates", "details"}
    if set(spec) - known:
        raise ValueError(f"unknown error fields {sorted(set(spec) - known)}")
    return Fail(
        spec["code"],
        spec.get("message", "closed message"),
        reason=spec.get("reason"),
        candidates=spec.get("candidates"),
        details=spec.get("details"),
    )


def apply_fault(run: fakecommon.FakeRun, fault: dict[str, Any]) -> int | None:
    if "sleep" in fault:
        time.sleep(min(float(fault["sleep"]), 60.0))
    if fault.get("hang"):
        run.hang()
    if "raw" in fault:
        return fakecommon.run_raw(fault["raw"])
    if "error" in fault:
        raise fail_from(fault["error"])
    return None


def not_modeled(what: str) -> int:
    fakecommon.write_text(sys.stderr, f"fake jobsctl: not modeled: {what}\n")
    return NOT_MODELED


def report(err: Fail, json_mode: bool) -> int:
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(err.envelope()))
    else:
        fakecommon.write_text(sys.stderr, err.human())
    return err.exit_code


def wants_json(argv: list[str]) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    return "--json" in head


SCENARIO_KEYS = frozenset({"version", "now", "jobs", "overlay", "outputs", "queues", "default_cap",
                           "global_cap", "env_defined", "env_file", "faults", "max_hang_seconds",
                           "record_env"})  # fmt: skip
FAULT_KEYS = frozenset({"when", "sleep", "hang", "raw", "error"})


def validate_scenario(scenario: dict[str, Any]) -> None:
    def number_(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    if unknown_keys := set(scenario) - SCENARIO_KEYS:
        raise ValueError(f"unknown scenario keys {sorted(unknown_keys)}")
    for j in scenario.get("jobs", []):
        if not isinstance(j, dict) or not _JOB_ID.fullmatch(str(j.get("id"))):
            raise ValueError("scenario jobs must be job objects with an id")
    for key in ("overlay", "queues", "outputs"):
        if not isinstance(scenario.get(key, {}), dict):
            raise ValueError(f"scenario {key} must be an object")
    for key in ("default_cap", "global_cap"):
        if scenario.get(key) is not None and not (
            isinstance(scenario[key], int) and not isinstance(scenario[key], bool)
        ):
            raise ValueError(f"scenario {key} must be an integer or null")
    if not isinstance(scenario.get("env_defined", []), list):
        raise ValueError("scenario env_defined must be a list of names")
    if scenario.get("env_file", "none") not in ("none", "available", "unavailable"):
        raise ValueError("scenario env_file must be none, available or unavailable")
    faults = scenario.get("faults", [])
    if not isinstance(faults, list):
        raise ValueError("scenario faults must be a list")
    for n, fault in enumerate(faults):
        if not isinstance(fault, dict) or not isinstance(fault.get("when", {}), dict):
            raise ValueError(f"scenario fault {n} must be an object with an object `when`")
        if unknown := set(fault) - FAULT_KEYS:
            raise ValueError(f"scenario fault {n}: unknown keys {sorted(unknown)}")
        when = fault.get("when", {})
        if unknown := set(when) - {"command", "job", "unique_key", "queue", "nth"}:
            raise ValueError(f"scenario fault {n}: unknown `when` keys {sorted(unknown)}")
        nth = when.get("nth")
        whole = lambda x: isinstance(x, int) and not isinstance(x, bool)  # noqa: E731
        if nth is not None and not (
            whole(nth) or (isinstance(nth, list) and nth and all(whole(x) for x in nth))
        ):
            raise ValueError(f"scenario fault {n}: nth must be an integer or a list of integers")
        if "sleep" in fault and not number_(fault["sleep"]):
            raise ValueError(f"scenario fault {n}: sleep must be a number of seconds")
        if "raw" in fault and not isinstance(fault["raw"], dict):
            raise ValueError(f"scenario fault {n}: raw must be an object")
        if "error" in fault:
            if not isinstance(fault["error"], dict) or fault["error"].get("code") not in ERROR_EXIT:
                raise ValueError(f"scenario fault {n}: error needs a known code")
            fail_from(fault["error"])
    if "max_hang_seconds" in scenario and not number_(scenario["max_hang_seconds"]):
        raise ValueError("scenario max_hang_seconds must be a number")


# What a signal does (cli.py): SIGINT is a KeyboardInterrupt, which prints the ``interrupted``
# error and exits 130; SIGTERM and SIGHUP have no handler and end the process by their default
# disposition (no output, the caller sees the signal, not an exit code).
_SIGNALED: dict[str, Any] = {"json": False}


def _on_signal(signum: int) -> None:
    if signum == signal.SIGINT:
        err = Fail("interrupted", "interrupted")
        if _SIGNALED["json"]:
            fakecommon.write_text(sys.stdout, dumps(err.envelope()))
        else:
            fakecommon.write_text(sys.stderr, err.human())
        os._exit(err.exit_code)
    fakecommon.die_by_default_disposition(signum)


def run_main(argv: list[str]) -> int:
    state_dir, rest = argv[0], argv[1:]
    run = fakecommon.FakeRun(PROG, state_dir, rest)
    fakecommon.set_signal_hook(_on_signal)
    scenario = run.scenario
    validate_scenario(scenario)
    json_mode = wants_json(rest)
    _SIGNALED["json"] = json_mode
    args: Args | None = None
    facts: dict[str, Any] = {}
    note: str | None = None
    try:
        args = parse(rest)
        json_mode = args.json
        _SIGNALED["json"] = json_mode
        if args.version:
            run.record(command="--version")
            fault = run.matching_fault(command="--version")
            if fault is not None and (code := apply_fault(run, fault)) is not None:
                return code
            fakecommon.write_text(
                sys.stdout, f"{PROG} {scenario.get('version', DEFAULT_VERSION)}\n"
            )
            return 0
        if args.help:
            run.record(command=args.command)
            return not_modeled("--help (real jobsctl prints help and exits 0)")
        cmd = args.command
        assert cmd is not None
        extra: dict[str, Any] = {}
        if cmd == "add":
            extra["job_argv"] = args.argv
            facts.update(unique_key=args.values.get("--unique-key"),
                         queue=args.values.get("--queue", "default"))  # fmt: skip
        if cmd == "show" and "--unique-key" in args.values:
            facts["unique_key"] = args.values["--unique-key"]
        if cmd == "resolve":
            note = read_note(args, run)
            extra["note"] = note
        run.record(command=cmd, **facts, **extra)
        if "--config" in args.values and not os.path.exists(args.values["--config"]):
            raise Fail(
                "config_invalid", f"the config file does not exist: {args.values['--config']}"
            )
        if cmd not in MODELED:
            return not_modeled(f"command {cmd}")
        if cmd == "add" and "--wait" in args.flags:
            return not_modeled("add --wait")
        if cmd == "cancel" and not args.positional:
            return not_modeled("cancel with selectors")
        target_id = None
        with run.state() as st:
            world = World(scenario, st)
            if cmd in ("show", "cancel", "resolve") and (
                args.positional or "--unique-key" in args.values
            ):
                if args.positional:
                    target_id = world.resolve(args.positional[0])["id"]
                elif cmd == "show":
                    target_id = world.by_unique_key(args.values["--unique-key"])["id"]
        if target_id:
            facts["job"] = target_id
        fault = run.matching_fault(command=cmd, **facts)
        if fault is not None and (code := apply_fault(run, fault)) is not None:
            return code
        err = ""
        with run.state() as st:
            world = World(scenario, st)
            target = world.jobs()[target_id] if target_id else None
            if cmd == "add":
                text, err = cmd_add(world, args)
                code = 0
            elif cmd == "show":
                assert target is not None
                text, code = cmd_show(world, args, target), 0
            elif cmd == "cancel":
                assert target is not None
                text, code = cmd_cancel(world, args, target)
            elif cmd == "resolve":
                assert target is not None
                text, code = cmd_resolve(world, args, target, note)
            else:
                text, code = cmd_capacity(world, args), 0
        fakecommon.write_text(sys.stdout, text)
        fakecommon.write_text(sys.stderr, err)
        return code
    except NotModeled as exc:
        return not_modeled(str(exc))
    except Fail as err:
        if run.seq == 0:
            run.record(command=None if args is None else args.command, **facts)
        return report(err, json_mode)


def main(argv: list[str]) -> int:
    """``run_main``, with any failure of the fake itself reported as exit 99 (never as a
    jobsctl error: exit 1 is ``internal``)."""
    try:
        return run_main(argv)
    except Exception as exc:  # noqa: BLE001 - everything that is not a jobsctl error
        fakecommon.write_text(
            sys.stderr, f"fake jobsctl: harness error: {type(exc).__name__}: {exc}\n"
        )
        return NOT_MODELED


def entry() -> NoReturn:
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    entry()
