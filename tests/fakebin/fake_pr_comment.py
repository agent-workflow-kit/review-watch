"""Fake pr-comment: ``review``, ``approve`` and ``draft check``, faithful to pr-comment's contract.

Pinned to pr-comment v0.39.1 (see ``tests/schemas/pr-comment/README.md``). Run by the shim that
``tests/faketools.py`` generates: ``python -I fake_pr_comment.py <state_dir> <argv...>``. Stdlib
only; never reads the network, a real forge or anything outside ``<state_dir>`` (and the draft
file it is told to read).

Modeled: ``--version``, ``draft check``, ``review`` and ``approve`` (dry run and post, the
approve order: usage, read, pins, render, pre-check, plan binding, write; both pins are required
outside an interactive run) and the surface of every
command (global flags before, between and after the command words, the grammars of every value, the
argparse rules of ``cli.py``: exact names, no abbreviations, a value that looks like an option
needs ``--flag=value``, a scalar flag given twice with different values is an error), the actor and
interactive rules, the draft rules (schema, text pipeline steps 1 and 2, inline cap), the review
order (read, state, head and base pins, re-anchoring, left-side check, pre-check, plan binding, dry
run, confirmation, write), the dedupe keys and the idempotent replies of forgectl's dedupe hits,
the automatic approval guard, the GitLab state step and body thread, the error envelope with the
real ``landed`` and ``retry`` rules, exit codes and signal behavior. The other commands accept
their real flags and exit 99 (not modeled). An approval's body is the attribution line and the
marker (and the ``--body-file`` text between them, neutralized), a simplification like the review's;
the ``--body-file`` checks of the real tool (code of an oversized body, the suggestion-fence check,
the no-follow and regular-file checks) are not modeled.
``--help`` prints a short usage on stdout and exits 0.

Deliberate simplifications (never a reason to relax a test): the plan's bodies come from a small
renderer (attribution line, marker, neutralized characters and mentions, finding entries); it
does not model open fences, link counts, degraded suggestions beyond the first four reasons, the
re-anchoring diff (a scenario names the findings that cannot map) or hooks (a scenario injects the
veto or escalation). ``plan_sha256`` is the real function over those bodies, so it changes with
everything the real hash covers but is not byte-equal to the real tool's. A harness error (a bad
scenario, a bug in the fake) prints ``fake pr-comment: harness error: ...`` and exits 99.
"""

from __future__ import annotations

import copy
import hashlib
import html
import json
import math
import os
import re
import signal
import stat
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, NoReturn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakecommon  # noqa: E402

PROG = "pr-comment"
DEFAULT_VERSION = "0.39.1"
NOT_MODELED = 99
MAX_ARGV_TOKENS = 1024
MAX_DECISION_IDS = 32
MAX_THREADS = 100
MAX_DRAFT_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 64 * 1024
MAX_PATH_BYTES = 4096
MAX_LINE = 2**31 - 1
MAX_TITLE_CHARS = 256
MAX_ITEMS = 500
MAX_INLINE_COMMENTS = 200
MAX_REPORTED_ERRORS = 100
MAX_PR_CHARS = 2048
MAX_SLEEP_SECONDS = 60.0  # a scenario may sleep this long at most
MAX_HANG_SECONDS = fakecommon.MAX_HANG_SECONDS  # and may shorten a hang, never lengthen it
FAULT_KEYS = frozenset({"when", "error", "raw", "hang", "sleep", "lands", "stage"})
FAULT_MODES = frozenset({"dry_run", "write", "check", "version", "help"})
OMITTED = "further errors omitted"
MARKER = "<!-- pr-comment:v1 -->"
MOVED_NOTE = "Suggestion shown as code: this finding could not be posted inline."
DEGRADED_NOTE = "Suggestion shown as code: it cannot be posted as an applicable suggestion safely."

# src/pr_comment/errors.py CODE_EXIT at the pinned tag; the fidelity test checks the code set
# against the pinned defs.json and the exits against the pinned goldens' file names.
EXIT_BY_CODE: dict[str, int] = {
    "internal": 1,
    "usage": 2,
    "config_invalid": 2,
    "invalid_pr": 2,
    "invalid_draft": 2,
    "invalid_text": 2,
    "unsupported_draft_version": 2,
    "draft_pr_mismatch": 2,
    "approve_conflicts_event": 2,
    "body_too_large": 2,
    "not_found": 10,
    "vetoed": 11,
    "tool_missing": 12,
    "lower_contract_mismatch": 12,
    "audit_unavailable": 12,
    "audit_failed": 12,
    "state_unsafe": 12,
    "invalid_position": 12,
    "outcome_unknown": 12,
    "outcome_partial": 12,
    "quick_action_ran": 12,
    "approved_stale_head": 12,
    "auth_required": 12,
    "permission_denied": 12,
    "rate_limited": 12,
    "upstream_error": 12,
    "network_error": 12,
    "host_rejected": 12,
    "unsupported_host_version": 12,
    "wrong_host_response": 12,
    "confirmation_required": 13,
    "escalated": 13,
    "refused": 20,
}
REFUSAL_REASONS = frozenset(
    {
        "stale_head",
        "stale_base",
        "auto_approve_disabled",
        "auto_approve_reanchored",
        "not_open",
        "plan_changed",
        "self_approval",
        "drafts_present",
        "pending_review_exists",
        "not_resolvable",
        "too_large",
        "unknown_host",
    }
)
FIXED_LANDED_RETRY: dict[str, tuple[bool | None, str]] = {
    **dict.fromkeys(
        (
            "tool_missing",
            "audit_unavailable",
            "state_unsafe",
            "invalid_position",
            "auth_required",
            "permission_denied",
            "rate_limited",
            "upstream_error",
            "network_error",
            "unsupported_host_version",
            "wrong_host_response",
        ),
        (False, "same_command"),
    ),
    "outcome_unknown": (None, "same_command"),
    "quick_action_ran": (True, "none"),
    "approved_stale_head": (True, "none"),
}
WRITE_PAIRS = {(True, "none"), (False, "same_command"), (False, "new_key"), (None, "same_command")}
# Codes that come from forgectl: a fault's error carries forgectl's object in ``lower_error``.
LOWER_CODES = frozenset(
    {
        "not_found",
        "outcome_unknown",
        "outcome_partial",
        "quick_action_ran",
        "approved_stale_head",
        "auth_required",
        "permission_denied",
        "rate_limited",
        "upstream_error",
        "network_error",
        "host_rejected",
        "unsupported_host_version",
        "wrong_host_response",
        "invalid_position",
    }
)
LANDED_AUDIT = frozenset({"posted", "approved", "resolved", "unresolved", "quick_action_ran"})
BACKENDS = ("github", "gitlab")
MOVED_REASONS = (
    "changed",
    "file_removed",
    "diff_unavailable",
    "base_changed",
    "invalid_position",
    "files_incomplete",
)
MOVED_TEXT = {
    "changed": "the commented line changed after this review was drafted",
    "file_removed": "the file was deleted or renamed after this review was drafted",
    "diff_unavailable": "the changes since this review was drafted could not be compared",
    "base_changed": "the base branch changed after this review was drafted",
    "invalid_position": "the line is not part of this pull request's diff",
    "files_incomplete": "the host's file list for this pull request is incomplete",
}
SEVERITIES = ("blocker", "major", "minor", "nit", "info")
SIDES = ("right", "left")
EVENTS = ("comment", "request_changes")

# --- grammars (src/pr_comment/grammars.py; fullmatch, ASCII classes) ---------------------------

PR_URL_RE = re.compile(r"https://[\x21-\x7e]+")
PR_SHORT_RE = re.compile(r"(?!-)[\x21-\x7e]+#[0-9]+")
SHA_RE = re.compile(r"[0-9A-Fa-f]{40}")
PLAN_HASH_RE = re.compile(r"[0-9a-f]{64}")
DEDUPE_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
DECISION_ID_RE = re.compile(r"[A-Za-z0-9._:@/-]{1,128}")
ACTOR_RE = re.compile(r"(?:human|auto):[A-Za-z0-9._@-]{1,64}")
NAME_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MENTION_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
NODE = r"[A-Za-z0-9_=-]{1,100}"
THREAD_RE = re.compile(rf"gh:rt:{NODE}|gl:d:[0-9a-f]{{40}}")
REPLY_RE = re.compile(rf"gh:(?:ic|rc|rt|r):{NODE}|gl:d:[0-9a-f]{{40}}|gl:n:[1-9][0-9]{{0,18}}")
DRAFT_ID_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
FINDING_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
DRAFT_PR_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}"
)
ONE_LINE_RE = re.compile("[^\n\r\x0b\x0c\x1c-\x1e\x85  ]*")
BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
BRANCH_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
SURROGATE_RE = re.compile("[\ud800-\udfff]")
SEPARATOR_RE = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85  ]")
FORBIDDEN_RANGES = ((0x00, 0x08), (0x0B, 0x1F), (0x7F, 0x9F), (0xD800, 0xDFFF))


def has_forbidden(text: str) -> bool:
    return any(lo <= ord(ch) <= hi for ch in text for lo, hi in FORBIDDEN_RANGES)


FENCE_RE = re.compile(r"(?:`{3,}|~{3,})([^`~\n]*)")
INVISIBLE_POINTS = (
    {0x034F, 0x17B4, 0x17B5, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
)
MARKED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class GrammarError(ValueError):
    pass


def _full(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not pattern.fullmatch(value):
        raise GrammarError(f"invalid {what}")
    return value


def check_pr(value: str) -> str:
    if not (PR_URL_RE.fullmatch(value) or PR_SHORT_RE.fullmatch(value)):
        raise GrammarError("invalid PR (expected https://... or <repo>#<number>, no leading '-')")
    return value


def check_sha(value: str) -> str:
    return _full(SHA_RE, value, "sha (40 hex digits)").lower()


def check_plan_hash(value: str) -> str:
    return _full(PLAN_HASH_RE, value, "plan hash (64 lowercase hex digits)")


def check_branch(value: str) -> str:
    if (
        not 1 <= len(value) <= 1024
        or value[0] in "-/"
        or value[-1] in "/."
        or ".." in value
        or "@{" in value
        or "//" in value
        or BRANCH_FORBIDDEN_RE.search(value)
        or value in ("@", "refs")
        or value.startswith("refs/")
        or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
        or any(unicodedata.category(c) in BRANCH_FORBIDDEN_CATEGORIES for c in value)
    ):
        raise GrammarError("invalid branch name (git check-ref-format rules, no leading '-')")
    return value


def check_dedupe_key(value: str) -> str:
    return _full(DEDUPE_KEY_RE, value, "dedupe key")


def check_decision_id(value: str) -> str:
    return _full(DECISION_ID_RE, value, "decision id")


def check_actor(value: str) -> str:
    return _full(ACTOR_RE, value, "actor (human:<name> or auto:<name>)")


def check_thread(value: str) -> str:
    return _full(THREAD_RE, value, "thread id (gh:rt:<id> or gl:d:<40 hex>)")


def check_reply_target(value: str) -> str:
    return _full(REPLY_RE, value, "id (gh:ic:, gh:rc:, gh:rt:, gh:r:, gl:d:<40 hex> or gl:n:<n>)")


def check_mention_name(value: str) -> str:
    return _full(MENTION_NAME_RE, value, "mention name (a name, or a team as org/team)")


def check_hook(value: str) -> str:
    name, sep, cmd = value.partition("=")
    if (
        not sep
        or name not in ("pre-post", "post-post")
        or not cmd
        or "\x00" in cmd
        or SURROGATE_RE.search(cmd)
    ):
        raise GrammarError("invalid hook (expected <name>=<cmd> with name pre-post or post-post)")
    return value


def check_scope(value: str) -> str:
    if value not in ("pr-comment", "forgectl"):
        raise GrammarError("invalid scope (expected one of: pr-comment, forgectl)")
    return value


def check_any(value: str) -> str:
    return value


def check_since(value: str) -> str:
    if not (
        re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
            r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})",
            value,
        )
        or re.fullmatch(r"[0-9]{1,12}[smhd]", value)
    ):
        raise GrammarError("invalid --since (RFC 3339 with an offset or Z, or a duration)")
    return value


# --- errors (src/pr_comment/errors.py) ------------------------------------------------------


def landed_retry(
    code: str,
    *,
    details: dict[str, Any] | None,
    backend: str | None,
    from_forgectl: bool,
    write: tuple[bool | None, str] | None,
) -> tuple[bool | None, str | None]:
    if EXIT_BY_CODE[code] != 12:
        return None, None
    if code in FIXED_LANDED_RETRY:
        return FIXED_LANDED_RETRY[code]
    if code == "host_rejected":
        if details is not None and "leftover_drafts" in details:
            return False, "none"
        return False, "same_command"
    if code == "outcome_partial":
        if backend == "gitlab":
            landed = (details or {}).get("landed")
            if not isinstance(landed, dict):
                raise ValueError("outcome_partial on gitlab needs details.landed as a mapping")
            return bool(landed.get("ids") or landed.get("thread_ids")), "same_command"
        if backend == "github":
            return False, "new_key"
        raise ValueError(f"outcome_partial needs backend github or gitlab, got {backend!r}")
    if code == "audit_failed":
        if from_forgectl:
            return (True, "none") if write is None else write
        if write is None:
            raise ValueError("own audit_failed always follows a write: write is required")
        return write
    return (False, "same_command") if write is None else write  # lower_contract_mismatch


def audit_failed_pair(details: dict[str, Any] | None) -> tuple[bool | None, str]:
    outcome = (details or {}).get("outcome")
    if outcome in LANDED_AUDIT:
        return True, "none"
    if outcome == "failed":
        return False, "same_command"
    return None, "same_command"


class Fail(Exception):
    """A pr-comment failure: the envelope on stdout (``--json``), a line on stderr, an exit."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
        retry_after: float | None = None,
        backend: str | None = None,
        from_forgectl: bool = False,
        write: tuple[bool | None, str] | None = None,
        lower_error: dict[str, Any] | None = None,
        hook: str | None = None,
        hook_stderr: str | None = None,
        escalated_by: str | None = None,
        escalated_hooks: list[dict[str, Any]] | None = None,
        decision_ids: list[str] | None = None,
        document: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code not in EXIT_BY_CODE:
            raise ValueError(f"unknown error code {code!r}")
        if code == "refused":
            if reason not in REFUSAL_REASONS:
                raise ValueError(f"refused needs a reason from the refusal list, got {reason!r}")
        elif reason is not None:
            raise ValueError(f"reason is only valid with code refused, not {code!r}")
        if code == "escalated":
            if escalated_by not in ("pr-comment", "forgectl") or not escalated_hooks:
                raise ValueError("escalated needs escalated_by and a non-empty escalated_hooks")
            if escalated_by == "forgectl" and (hook is not None or hook_stderr is not None):
                raise ValueError("hook and hook_stderr name pr-comment's own hook")
        elif escalated_by is not None or escalated_hooks is not None:
            raise ValueError("escalated_by and escalated_hooks are only valid with escalated")
        if hook is not None and (hook != "pre-post" or code not in ("vetoed", "escalated")):
            raise ValueError("hook is only valid as pre-post with code vetoed or escalated")
        if hook is None and hook_stderr is not None:
            raise ValueError("hook_stderr needs hook")
        if write is not None and code not in ("lower_contract_mismatch", "audit_failed"):
            raise ValueError(f"write is not valid with code {code!r}")
        if write is not None and tuple(write) not in WRITE_PAIRS:
            raise ValueError(f"write {write!r} is not a pair a write can report")
        self.code, self.message, self.reason = code, message, reason
        self.fields = {
            "details": details,
            "retry_after": retry_after,
            "lower_error": lower_error,
            "hook": hook,
            "hook_stderr": (hook_stderr or "")[:4096] if hook else None,
            "escalated_by": escalated_by,
            "escalated_hooks": escalated_hooks,
            "decision_ids": list(decision_ids or []),
        }
        self.landed, self.retry = landed_retry(
            code,
            details=details,
            backend=backend,
            from_forgectl=from_forgectl,
            write=None if write is None else (write[0], write[1]),
        )
        self.document = document

    @property
    def exit_code(self) -> int:
        return EXIT_BY_CODE[self.code]

    def envelope(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "reason": self.reason,
                "landed": self.landed,
                "retry": self.retry,
                **self.fields,
            }
        }


def usage(message: str, code: str = "usage") -> Fail:
    return Fail(code, message[:200] if len(message) <= 200 else message[:197] + "...")


def refused(
    reason: str, message: str, details: dict[str, Any] | None = None, lower: str | None = None
) -> Fail:
    """A refusal; ``lower`` is how forgectl said it: ``would_refuse`` (a dry run's document, the
    pre-check) or ``error`` (its error object, a write's refusal), None when pr-comment's own."""
    lowers = {
        "would_refuse": {
            "would_refuse": {"reason": reason, "message": message, "details": details}
        },
        "error": {"code": "refused", "message": message, "reason": reason, "details": details},
        None: None,
    }
    return Fail("refused", message, reason=reason, details=details, lower_error=lowers[lower])


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=True, allow_nan=False)


# --- parsing (src/pr_comment/cli.py: argparse, allow_abbrev=False) ----------------------------

GLOBAL_BOOL = ("--json", "--dry-run", "--yes", "--verbose", "--quiet")
# name -> (kind, check): kind once (store once), list (repeatable)
GLOBAL_VALUE: dict[str, tuple[str, Callable[[str], str]]] = {
    "--config": ("once", check_any),
    "--expect-plan": ("once", check_plan_hash),
    "--override-escalation": ("list", check_scope),
    "--actor": ("once", check_actor),
    "--decision-id": ("list", check_decision_id),
    "--hook": ("list", check_hook),
}
_COMMON: dict[str, tuple[str, Callable[[str], str]]] = {
    "--expected-head": ("once", check_sha),
    "--dedupe-key": ("once", check_dedupe_key),
    "--allow-mention": ("list", check_mention_name),
}
# command path -> (positional names, bool flags, value flags, required value flags)
COMMANDS: dict[str, tuple[tuple[str, ...], tuple[str, ...], dict[str, Any], tuple[str, ...]]] = {
    "review": (
        ("pr",),
        ("--approve",),
        {"--draft-file": ("once", check_any), "--reanchor-to": ("once", check_sha), **_COMMON},
        ("--draft-file",),
    ),
    "comment": (("pr",), (), {"--body-file": ("once", check_any), **_COMMON}, ("--body-file",)),
    "reply": (
        ("pr",),
        (),
        {"--to": ("once", check_reply_target), "--body-file": ("once", check_any), **_COMMON},
        ("--to", "--body-file"),
    ),
    "approve": (
        ("pr",),
        (),
        {"--body-file": ("once", check_any), "--expected-base": ("once", check_branch), **_COMMON},
        (),
    ),
    "resolve": (("pr",), (), {"--thread": ("list", check_thread)}, ("--thread",)),
    "unresolve": (("pr",), (), {"--thread": ("list", check_thread)}, ("--thread",)),
    "draft check": ((), (), {}, ()),
    "draft new": (("pr",), (), {"--event": ("once", check_any), "--from": ("once", check_any)}, ()),
    "export": ((), ("--log",), {"--since": ("once", check_since)}, ()),
    "validate": ((), (), {}, ()),
}
POSTING = ("review", "comment", "reply", "approve")
NEG_NUMBER = re.compile(r"^-\d+$|^-\d*\.\d+$")


class Args:
    def __init__(self) -> None:
        self.command: str | None = None
        self.flags: set[str] = set()
        self.values: dict[str, Any] = {}
        self.positional: list[str] = []
        self.version = False
        self.help = False

    def get(self, name: str, default: Any = None) -> Any:
        return self.values.get(name, default)


def help_text(command: str | None) -> str:
    """A short stand-in for argparse's help: usage on stdout, exit 0, with or without --json."""
    shown = f" {command}" if command else " <command>"
    flags = " ".join(
        f"[{name}]" for name in sorted(known_options(command)) if name.startswith("--")
    )
    return f"usage: {PROG}{shown} {flags}\n(fake pr-comment: the help text is not modeled)\n"


def known_options(command: str | None) -> set[str]:
    names = {*GLOBAL_BOOL, *GLOBAL_VALUE, "--version", "--help", "-h"}
    if command in COMMANDS:
        _, bools, values, _ = COMMANDS[command]
        names |= {*bools, *values}
    return names


def looks_like_option(token: str, known: set[str]) -> bool:
    if not token or token[0] != "-" or token == "-":
        return False
    if token in known or ("=" in token and token.split("=", 1)[0] in known):
        return True
    if NEG_NUMBER.match(token) or " " in token:
        return False
    return True


def positional_names(command: str) -> tuple[str, ...]:
    return ("path",) if command == "draft check" else COMMANDS[command][0]


def parse(argv: list[str]) -> Args:
    args = Args()
    extras: list[str] = []
    words: list[str] = []
    after_positional = False  # the previous token was taken as a positional
    i = 0

    def need_command() -> bool:
        return args.command is None

    while i < len(argv):
        tok = argv[i]
        i += 1
        was_positional, after_positional = after_positional, False
        known = known_options(args.command)
        if tok == "--":
            # argparse (3.12 and 3.13 agree, probed on a replica of the real parser's structure):
            # a `--` is absorbed by the positional slot it touches, i.e. one that follows it or that
            # was just filled before it; anywhere else it and what follows are unrecognized.
            rest = argv[i:]
            if args.command is None:  # refused by dash_dash_before_command before parse() runs
                extras.extend(rest)
            elif not rest:
                if not was_positional:
                    extras.append("--")
            else:
                free = len(positional_names(args.command)) - len(args.positional)
                if free <= 0:
                    extras.extend(["--", *rest])
                else:
                    args.positional.extend(rest[:free])
                    extras.extend(rest[free:])
            break
        if tok in ("-h", "--help"):
            args.help = True
            return args
        if tok == "--version":
            args.version = True
            return args
        if tok.startswith("-") and tok != "-" and looks_like_option(tok, known):
            name, eq, inline = tok.partition("=")
            if name in GLOBAL_BOOL or (args.command and name in COMMANDS[args.command][1]):
                if eq:
                    raise usage(f"argument {name}: ignored explicit argument")
                args.flags.add(name)
                continue
            spec = GLOBAL_VALUE.get(name) or (
                COMMANDS[args.command][2].get(name) if args.command else None
            )
            if spec is None:
                extras.append(tok)
                continue
            if eq:
                value = inline
            elif i < len(argv) and not looks_like_option(argv[i], known):
                value = argv[i]
                i += 1
            else:
                raise usage(f"argument {name}: expected one argument")
            kind, check = spec
            try:
                value = check(value)
            except GrammarError as exc:
                raise usage(f"argument {name}: {exc}") from None
            if kind == "list":
                items = args.values.setdefault(name, [])
                items.append(value)
                limit = MAX_THREADS if name == "--thread" else MAX_DECISION_IDS
                if name in ("--thread", "--decision-id") and len(items) > limit:
                    raise usage(f"at most {limit} {name} values")
            else:
                if name in args.values and args.values[name] != value:
                    raise usage(f"{name} given more than once with different values")
                args.values[name] = value
            continue
        # a token that is not an option (a negative number, one with a space, `-`) is a positional
        if need_command():
            words.append(tok)
            path = " ".join(words)
            if words[0] == "draft" and len(words) == 1:
                continue
            if path not in COMMANDS:
                raise usage("argument <command>: invalid choice")
            args.command = path
        else:
            args.positional.append(tok)
            after_positional = True
    if args.command is None:
        raise usage("the following arguments are required: <command>")
    _, _, _, required = COMMANDS[args.command]
    names = positional_names(args.command)
    missing = [n for n in names[len(args.positional) :]] + [
        r for r in required if r not in args.values
    ]
    if missing:
        raise usage("the following arguments are required: " + ", ".join(missing))
    if extras or len(args.positional) > len(names):
        raise usage("unrecognized arguments")
    return args


def wants_json(argv: list[str]) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    return any(a == "--json" or a.startswith("--json=") for a in head)


def has_flag(argv: list[str], flag: str) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    return flag in head


# the real cli.py: _VALUE_FLAGS (the global value flags) for the `--`-before-command and the command
# scans; VALUE_FLAGS (global and per command) only for the leading-dash PR scan
GLOBAL_VALUE_FLAGS = frozenset(GLOBAL_VALUE)
VALUE_FLAGS = GLOBAL_VALUE_FLAGS | {f for spec in COMMANDS.values() for f in spec[2]}
VALUELESS_FLAGS = {
    "--approve",
    "--dry-run",
    "--help",
    "--json",
    "--log",
    "--quiet",
    "--verbose",
    "--version",
    "--yes",
    "-h",
}
COMMANDS_WITH_PR = {"review", "comment", "reply", "approve", "resolve", "unresolve"}


def dash_dash_before_command(argv: list[str]) -> bool:
    skip = False
    seen_draft = False
    for token in argv:
        if token == "--":
            return True
        if skip:
            skip = False
        elif token in GLOBAL_VALUE_FLAGS:
            skip = True
        elif token.startswith("-"):
            continue
        elif token == "draft" and not seen_draft:
            seen_draft = True
        else:
            return False
    return False


def command_path(argv: list[str]) -> tuple[list[str], int]:
    words: list[str] = []
    skip = False
    for index, token in enumerate(argv):
        if skip:
            skip = False
        elif token in GLOBAL_VALUE_FLAGS:
            skip = True
        elif token.startswith("-"):
            continue
        else:
            words.append(token)
            if token != "draft" or len(words) == 2:
                return words, index + 1
    return words, len(argv)


def leading_dash_pr(argv: list[str]) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    if any(token in ("-h", "--help", "--version") for token in head):
        return False
    words, start = command_path(argv)
    if not (words and words[-1] in COMMANDS_WITH_PR) and words != ["draft", "new"]:
        return False
    unknown_dash = False
    skip = False
    for token in argv[start:]:
        if skip:
            skip = False
            continue
        if token == "--":
            return False
        if token == "-":
            return True
        if not token.startswith("-"):
            return False
        name = token.partition("=")[0]
        if name in VALUE_FLAGS:
            skip = "=" not in token
        elif name not in VALUELESS_FLAGS:
            unknown_dash = True
    return unknown_dash


# --- actor and interactive rules (src/pr_comment/actor.py) ------------------------------------


def stream_is_tty(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


class RunContext:
    def __init__(self, actor: str, source: str, stdin_tty: bool, interactive: bool) -> None:
        self.actor, self.source, self.stdin_tty, self.interactive = (
            actor,
            source,
            stdin_tty,
            interactive,
        )


INPUT_ATTR = {
    "review": "--draft-file",
    "comment": "--body-file",
    "reply": "--body-file",
    "approve": "--body-file",
    "draft new": "--from",
}


def reads_stdin(args: Args) -> bool:
    if args.command == "draft check":
        return bool(args.positional) and args.positional[0] == "-"
    attr = INPUT_ATTR.get(args.command or "")
    return attr is not None and args.get(attr) == "-"


def resolve_run(args: Args, me_name: str) -> RunContext:
    stdin_tty = stream_is_tty(sys.stdin)
    stderr_tty = stream_is_tty(sys.stderr)
    dash = reads_stdin(args)
    if dash and stdin_tty and args.command in POSTING + ("draft new",):
        raise usage("stdin is a terminal: `-` cannot be read; pipe the input or pass a file path")
    flag = args.get("--actor")
    if flag is not None:
        actor, source = flag, "flag"
    elif stdin_tty:
        actor, source = (
            f"human:{me_name}" if NAME_RE.fullmatch(me_name) else "human:unknown",
            "tty",
        )
    else:
        actor, source = "auto:unknown", "default"
    human = actor.startswith("human:")
    interactive = stdin_tty and stderr_tty and human and "--yes" not in args.flags and not dash
    if args.get("--allow-mention") and not (human and interactive):
        raise usage("--allow-mention needs a human: actor and an interactive run")
    if args.get("--override-escalation") and not human:
        raise usage("--override-escalation needs a human actor (--actor human:<name>)")
    return RunContext(actor, source, stdin_tty, interactive)


def validate_args(args: Args, me_name: str) -> RunContext:
    if args.command in COMMANDS_WITH_PR or args.command == "draft new":
        try:
            check_pr(args.positional[0])
        except GrammarError as exc:
            raise usage(str(exc), "invalid_pr") from None
    run = resolve_run(args, me_name)
    if args.get("--expect-plan") is not None and args.command not in POSTING:
        raise usage("--expect-plan is only valid with " + ", ".join(sorted(POSTING)))
    return run


# --- drafts (src/pr_comment/draft.py, textpipe.py) --------------------------------------------


class Refused(ValueError):
    pass


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise Refused("draft has an object with a duplicate key")
        out[key] = value
    return out


def _constant(_name: str) -> Any:
    raise Refused("draft holds NaN or infinity, which JSON cannot represent")


def _float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise Refused("draft holds a number too large to represent")
    return value


def _int(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        return 10**4300 if not text.startswith("-") else -(10**4300)


def draft_fail(message: str) -> Fail:
    return invalid_draft([{"pointer": "", "message": message}])


def invalid_draft(errors: list[dict[str, str]]) -> Fail:
    where = errors[0]["pointer"] or "the document"
    text = f"invalid draft: {errors[0]['message']} (at {where})"
    if len(errors) > 1:
        text += f" and {len(errors) - 1} more"
    return Fail("invalid_draft", text, details={"errors": [dict(e) for e in errors]})


def parse_document(raw: bytes) -> Any:
    if len(raw) > MAX_DRAFT_BYTES:
        raise draft_fail("draft is larger than 16 MiB")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise draft_fail("draft starts with a byte order mark")
    failure: str
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=_constant,
            parse_float=_float,
            parse_int=_int,
        )
    except UnicodeDecodeError:
        failure = "draft is not valid UTF-8"
    except Refused as exc:
        failure = str(exc)
    except RecursionError:
        failure = "draft is nested too deeply"
    except ValueError:
        failure = "draft is not valid JSON"
    raise draft_fail(failure)


def read_draft_bytes(source: str, stdin_bytes: bytes | None) -> bytes:
    if source == "-":
        if stdin_bytes is None:
            raise draft_fail("draft could not be read from stdin")
        if len(stdin_bytes) > MAX_DRAFT_BYTES:
            raise draft_fail("draft is larger than 16 MiB")
        return stdin_bytes
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | getattr(os, "O_NOCTTY", 0)
    try:
        fd = os.open(source, flags)
    except OSError as exc:
        if exc.errno == 40:  # ELOOP
            raise draft_fail("draft file is a symbolic link") from None
        raise draft_fail("draft file cannot be opened") from None
    except ValueError:
        raise draft_fail("draft file cannot be opened") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise draft_fail("draft file is not a regular file")
        if info.st_size > MAX_DRAFT_BYTES:
            raise draft_fail("draft is larger than 16 MiB")
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as handle:
            return handle.read(MAX_DRAFT_BYTES + 1)
    except OSError:
        raise draft_fail("draft file cannot be read") from None
    finally:
        os.close(fd)


def normalize_lines(text: str) -> str:
    return SEPARATOR_RE.sub("\n", text)


def is_marked(ch: str) -> bool:
    return ord(ch) in INVISIBLE_POINTS or unicodedata.category(ch) in MARKED_CATEGORIES


def is_blank_text(text: str) -> bool:
    normalized = normalize_lines(text)
    if has_forbidden(normalized):
        return False
    return all(ch.isspace() or is_marked(ch) for ch in set(normalized))


def suggestion_fence(normalized: str) -> bool:
    def info(segment: str) -> bool:
        decoded = html.unescape(segment).replace("\\", "").lstrip()
        return (
            decoded[:10].translate({ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"})
            == "suggestion"
        )

    return any(info(m.group(1)) for m in FENCE_RE.finditer(normalized))


class Issues:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []
        self.full = False

    def add(self, pointer: str, message: str) -> None:
        if len(self.items) < MAX_REPORTED_ERRORS:
            self.items.append({"pointer": pointer, "message": message})
        elif not self.full:
            self.full = True
            self.items.append({"pointer": "", "message": OMITTED})


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def check_object(value: Any, pointer: str, issues: Issues, allowed: Any, required: Any) -> Any:
    if not isinstance(value, dict):
        issues.add(pointer, "must be an object")
        return None
    for key in required:
        if key not in value:
            issues.add(pointer, f"missing required property {key}")
    if any(key not in allowed for key in value):
        issues.add(pointer, "unknown property")
    return value


def check_text(
    value: Any,
    pointer: str,
    issues: Issues,
    *,
    max_bytes: int,
    non_empty: bool = False,
    blank_ok: bool = True,
    visible: bool = False,
    one_line: bool = False,
) -> None:
    if type(value) is not str:
        issues.add(pointer, "must be a string")
    elif non_empty and (not value or (not blank_ok and not value.strip())):
        issues.add(pointer, "must not be empty")
    elif visible and is_blank_text(value):
        issues.add(pointer, "must contain a character that is not blank")
    elif utf8_len(value) > max_bytes:
        issues.add(pointer, f"is longer than {max_bytes} bytes of UTF-8")
    elif one_line and not ONE_LINE_RE.fullmatch(value):
        issues.add(pointer, "must be one line")


def check_sha_field(value: Any, pointer: str, issues: Issues, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not (type(value) is str and SHA_RE.fullmatch(value) and value == value.lower()):
        issues.add(pointer, "must be 40 lowercase hex digits" + (" or null" if nullable else ""))


def check_finding(value: Any, pointer: str, issues: Issues, seen: set[str]) -> None:
    keys = {"id", "path", "line", "start_line", "side", "severity", "title", "body", "suggestion"}
    finding = check_object(value, pointer, issues, keys, ("id", "path", "line", "body"))
    if finding is None:
        return
    if "id" in finding:
        ident = finding["id"]
        if type(ident) is not str or not FINDING_ID_RE.fullmatch(ident):
            issues.add(f"{pointer}/id", "is not in the required form")
        elif ident in seen:
            issues.add(f"{pointer}/id", "duplicates an id of another finding")
        else:
            seen.add(ident)
    if "path" in finding:
        check_text(
            finding["path"],
            f"{pointer}/path",
            issues,
            max_bytes=MAX_PATH_BYTES,
            non_empty=True,
            blank_ok=False,
            one_line=True,
        )
    line = finding.get("line")
    file_level = "line" in finding and line is None
    is_int = type(line) is int
    if "line" in finding and not file_level and (not is_int or line < 1):
        issues.add(f"{pointer}/line", "must be an integer of at least 1, or null")
    elif is_int and line > MAX_LINE:
        issues.add(f"{pointer}/line", f"must be at most {MAX_LINE}")
    if file_level:
        for key in ("start_line", "side", "suggestion"):
            if key in finding:
                issues.add(f"{pointer}/{key}", "is not allowed on a file-level finding")
    elif "start_line" in finding:
        start = finding["start_line"]
        if type(start) is not int or start < 1:
            issues.add(f"{pointer}/start_line", "must be an integer of at least 1")
        elif start > MAX_LINE:
            issues.add(f"{pointer}/start_line", f"must be at most {MAX_LINE}")
        elif is_int and start >= line:
            issues.add(f"{pointer}/start_line", "must be less than line")
    side_ok = True
    if "side" in finding and not file_level:
        side_ok = type(finding["side"]) is str and finding["side"] in SIDES
        if not side_ok:
            issues.add(f"{pointer}/side", "must be right or left")
    if "severity" in finding and not (
        type(finding["severity"]) is str and finding["severity"] in SEVERITIES
    ):
        issues.add(f"{pointer}/severity", "is not a known severity")
    if "title" in finding:
        title = finding["title"]
        if type(title) is not str:
            issues.add(f"{pointer}/title", "must be a string")
        elif len(title) > MAX_TITLE_CHARS:
            issues.add(f"{pointer}/title", f"is longer than {MAX_TITLE_CHARS} characters")
        elif not ONE_LINE_RE.fullmatch(title):
            issues.add(f"{pointer}/title", "must be one line")
    if "body" in finding:
        check_text(
            finding["body"],
            f"{pointer}/body",
            issues,
            max_bytes=MAX_TEXT_BYTES,
            non_empty=True,
            visible=True,
        )
    if "suggestion" in finding and not file_level:
        if side_ok and finding.get("side") == "left":
            issues.add(f"{pointer}/suggestion", "is not allowed on side left")
        else:
            check_suggestion(finding["suggestion"], f"{pointer}/suggestion", issues)


def check_suggestion(value: Any, pointer: str, issues: Issues) -> None:
    sug = check_object(value, pointer, issues, ("lines",), ("lines",))
    if sug is None or "lines" not in sug:
        return
    lines = sug["lines"]
    if not isinstance(lines, list):
        issues.add(f"{pointer}/lines", "must be an array")
        return
    total, sound = 0, True
    for index, line in enumerate(lines):
        if type(line) is not str:
            issues.add(f"{pointer}/lines/{index}", "must be a string")
            sound = False
        elif not ONE_LINE_RE.fullmatch(line):
            issues.add(f"{pointer}/lines/{index}", "must be one line")
            sound = False
        else:
            total += utf8_len(line) + 1
    if sound and total - 1 > MAX_TEXT_BYTES:
        issues.add(pointer, f"is longer than {MAX_TEXT_BYTES} bytes of UTF-8")


def check_unanchored(value: Any, pointer: str, issues: Issues, seen: set[str]) -> None:
    keys = ("finding", "head_sha", "reason")
    entry = check_object(value, pointer, issues, keys, keys)
    if entry is None:
        return
    if "finding" in entry:
        check_finding(entry["finding"], f"{pointer}/finding", issues, seen)
    if "head_sha" in entry:
        check_sha_field(entry["head_sha"], f"{pointer}/head_sha", issues)
    if "reason" in entry and not (
        type(entry["reason"]) is str and entry["reason"] in MOVED_REASONS
    ):
        issues.add(f"{pointer}/reason", "is not a known moved reason")


def validate_document(document: Any) -> list[dict[str, str]]:
    issues = Issues()
    top = {
        "schema_version",
        "draft_id",
        "pr",
        "anchor",
        "event",
        "body",
        "findings",
        "unanchored",
        "meta",
    }
    root = check_object(
        document,
        "",
        issues,
        top,
        ("schema_version", "draft_id", "pr", "anchor", "event", "body", "findings"),
    )
    if root is None:
        return issues.items
    if "schema_version" in root:
        version = root["schema_version"]
        if type(version) is not int:
            issues.add("/schema_version", "must be an integer")
        elif version != 1:
            issues.add("/schema_version", "is not a supported version")
    if "draft_id" in root and not (
        type(root["draft_id"]) is str and DRAFT_ID_RE.fullmatch(root["draft_id"])
    ):
        issues.add("/draft_id", "is not in the required form")
    if "pr" in root:
        pr = root["pr"]
        if type(pr) is str and len(pr) > MAX_PR_CHARS:
            issues.add("/pr", f"is longer than {MAX_PR_CHARS} characters")
        elif not (type(pr) is str and DRAFT_PR_RE.fullmatch(pr)):
            issues.add("/pr", "is not in the required form")
    if "anchor" in root:
        keys = ("head_sha", "base_ref", "base_sha", "merge_base_sha")
        anchor = check_object(root["anchor"], "/anchor", issues, keys, keys)
        if anchor is not None:
            if "head_sha" in anchor:
                check_sha_field(anchor["head_sha"], "/anchor/head_sha", issues)
            if "base_ref" in anchor:
                try:
                    check_branch(anchor["base_ref"]) if type(anchor["base_ref"]) is str else 1 / 0
                except (GrammarError, ZeroDivisionError):
                    issues.add("/anchor/base_ref", "is not a valid branch name")
            for key in ("base_sha", "merge_base_sha"):
                if key in anchor:
                    check_sha_field(anchor[key], f"/anchor/{key}", issues, nullable=True)
    if "event" in root and not (type(root["event"]) is str and root["event"] in EVENTS):
        issues.add("/event", "must be comment or request_changes")
    if "body" in root:
        check_text(root["body"], "/body", issues, max_bytes=MAX_TEXT_BYTES)
    if "meta" in root and not isinstance(root["meta"], dict):
        issues.add("/meta", "must be an object")
    findings, unanchored = root.get("findings"), root.get("unanchored")
    if "findings" in root and not isinstance(findings, list):
        issues.add("/findings", "must be an array")
    if "unanchored" in root and not isinstance(unanchored, list):
        issues.add("/unanchored", "must be an array")
    n_f = len(findings) if isinstance(findings, list) else 0
    n_u = len(unanchored) if isinstance(unanchored, list) else 0
    if n_f > MAX_ITEMS:
        issues.add("/findings", f"has more than {MAX_ITEMS} items")
        return issues.items
    if n_f + n_u > MAX_ITEMS:
        issues.add(
            "/unanchored", f"findings and unanchored together have more than {MAX_ITEMS} items"
        )
        return issues.items
    seen: set[str] = set()
    if isinstance(findings, list):
        for index, item in enumerate(findings):
            check_finding(item, f"/findings/{index}", issues, seen)
    if isinstance(unanchored, list):
        for index, item in enumerate(unanchored):
            check_unanchored(item, f"/unanchored/{index}", issues, seen)
    return issues.items


def text_fields(finding: Any, pointer: str) -> Iterator[tuple[str, str, bool]]:
    if not isinstance(finding, dict):
        return
    for key, fence in (("path", False), ("title", False), ("body", True)):
        if type(finding.get(key)) is str:
            yield f"{pointer}/{key}", finding[key], fence
    sug = finding.get("suggestion")
    lines = sug.get("lines") if isinstance(sug, dict) else None
    if isinstance(lines, list):
        for index, line in enumerate(lines):
            if type(line) is str:
                yield f"{pointer}/suggestion/lines/{index}", line, True


def text_issues(document: Any) -> list[dict[str, str]]:
    if not isinstance(document, dict):
        return []
    fields: list[tuple[str, str, bool]] = []
    if type(document.get("body")) is str:
        fields.append(("/body", document["body"], True))
    if isinstance(document.get("findings"), list):
        for index, item in enumerate(document["findings"]):
            fields.extend(text_fields(item, f"/findings/{index}"))
    if isinstance(document.get("unanchored"), list):
        for index, entry in enumerate(document["unanchored"]):
            if isinstance(entry, dict):
                fields.extend(text_fields(entry.get("finding"), f"/unanchored/{index}/finding"))
    controls, fences = [], []
    for pointer, text, check_fence in fields:
        normalized = normalize_lines(text)
        if has_forbidden(normalized):
            controls.append({"pointer": pointer, "kind": "control_character"})
        elif check_fence and suggestion_fence(normalized):
            fences.append({"pointer": pointer, "kind": "suggestion_fence"})
    return controls + fences


TEXT_KIND_MESSAGES = {
    "control_character": "control character or lone surrogate",
    "suggestion_fence": "suggestion fence",
}


def parse_draft(raw: bytes) -> dict[str, Any]:
    document = parse_document(raw)
    if (
        isinstance(document, dict)
        and type(document.get("schema_version")) is int
        and document["schema_version"] != 1
    ):
        raise Fail(
            "unsupported_draft_version",
            "unsupported draft schema_version (supported: 1)",
            details={"supported": [1]},
        )
    errors = validate_document(document)
    if errors:
        raise invalid_draft(errors)
    issues = text_issues(document)
    if issues:
        first = issues[0]
        raise Fail(
            "invalid_text",
            f"invalid draft text: {TEXT_KIND_MESSAGES[first['kind']]} (at {first['pointer']})",
            details=dict(first),
        )
    return document  # type: ignore[no-any-return]


def inline_count(document: Any) -> int:
    if not isinstance(document, dict) or not isinstance(document.get("findings"), list):
        return 0
    return sum(1 for f in document["findings"] if isinstance(f, dict) and f.get("line") is not None)


def check_result(raw: bytes) -> dict[str, Any]:
    try:
        document = parse_document(raw)
    except Fail as exc:
        errors = (exc.fields["details"] or {}).get("errors") or [
            {"pointer": "", "message": exc.message}
        ]
        return result_doc(None, [{**e, "kind": None} for e in errors])
    entries: list[dict[str, Any]] = [{**e, "kind": None} for e in validate_document(document)]
    omitted = False
    if entries and entries[-1]["message"] == OMITTED and len(entries) > MAX_REPORTED_ERRORS:
        entries.pop()
        omitted = True
    cap_at = len(entries)
    for issue in text_issues(document):
        entries.append(
            {
                "pointer": issue["pointer"],
                "message": TEXT_KIND_MESSAGES[issue["kind"]],
                "kind": issue["kind"],
            }
        )
    room = MAX_REPORTED_ERRORS
    over = inline_count(document) > MAX_INLINE_COMMENTS
    if over:
        room -= 1
    if len(entries) > room:
        entries = entries[:room]
        omitted = True
    if over:
        entries.insert(
            min(cap_at, len(entries)),
            {
                "pointer": "/findings",
                "kind": None,
                "message": f"has more than {MAX_INLINE_COMMENTS} findings with a line; forgectl "
                f"accepts at most {MAX_INLINE_COMMENTS} inline comments in one review",
            },
        )
    if omitted:
        entries.append({"pointer": "", "message": OMITTED, "kind": None})
    return result_doc(document, entries)


def result_doc(document: Any, entries: list[dict[str, Any]]) -> dict[str, Any]:
    version = draft_id = findings = None
    if isinstance(document, dict):
        v = document.get("schema_version")
        version = v if type(v) is int and abs(v) < 2**63 else None
        d = document.get("draft_id")
        draft_id = d if type(d) is str and DRAFT_ID_RE.fullmatch(d) else None
        f = document.get("findings")
        findings = len(f) if isinstance(f, list) else None
    return {
        "valid": not entries,
        "schema_version": version,
        "draft_id": draft_id,
        "findings": findings,
        "errors": entries,
    }


# --- rendering (a small stand-in for assemble/render/neutralize/mentions) ----------------------

ENTITY_TAIL = re.compile(r"&(?:#[0-9]+|#[xX][0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*)$")
NAME_PART = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
AFTER_OK = " \t\n,;:!?)]}'\"*~"


class Neutralizer:
    def __init__(self, allow: list[str]) -> None:
        self.allow = {a.lower() for a in allow}
        self.names: list[str] = []
        self.count = 0

    def mentions(self, text: str) -> str:
        out: list[str] = []
        last = 0
        for m in re.finditer("@", text):
            start = m.start()
            if start < last:
                continue
            prev = text[start - 1] if start else ""
            live = not (prev.isascii() and prev.isalnum()) or bool(ENTITY_TAIL.search(text[:start]))
            if not live:
                continue
            found = NAME_PART.match(text, start + 1)
            name = found.group(0).rstrip(".") if found else ""
            after = text[start + 1 + len(name) :] if found else text[start + 1 :]
            if (
                name
                and name.lower() in self.allow
                and (after == "" or after[0] in AFTER_OK or re.match(r"\.+(\s|$)", after))
            ):
                continue
            out.append(text[last:start])
            out.append("＠")
            last = start + 1
            self.count += 1
            if name and name.lower() not in self.names:
                self.names.append(name.lower())
        out.append(text[last:])
        return "".join(out)

    def untrusted(self, text: str) -> str:
        text = self.mentions(normalize_lines(text))
        return text.replace("<", "＜").replace("![", "！[")


def code_span(text: str) -> str:
    longest = max((len(r) for r in re.findall("`+", text)), default=0)
    ticks = "`" * (longest + 1)
    return f"{ticks} {text} {ticks}"


def finding_text(
    f: dict[str, Any],
    neut: Neutralizer,
    backend: str,
    *,
    applicable: bool,
    degraded_note: str | None = None,
) -> str:
    parts = [p for p in (f.get("severity"), (f.get("title") or "").strip() or None) if p]
    prefix = ""
    if parts:
        title = parts[-1] if f.get("title") and (f["title"].strip()) else None
        shown = list(parts)
        if title is not None:
            # step 3 first (mentions, then < and ![), the backslash escaping after it (render.py)
            shown[-1] = re.sub(r"([!-/:-?\[-`{-~])", r"\\\1", neut.untrusted(title))
        prefix = "**" + " · ".join(shown) + "**\n\n"
    text = prefix + neut.untrusted(f["body"])
    sug = f.get("suggestion")
    if sug is not None:
        lines = sug["lines"]
        if applicable:
            n = (f["line"] - f["start_line"]) if f.get("start_line") else 0
            tag = f"suggestion:-{n}+0" if backend == "gitlab" else "suggestion"
            text += "\n\n" + "\n".join([f"```{tag}", *lines, "```"])
        else:
            longest = max((len(r) for r in re.findall("`+", "\n".join(lines))), default=0)
            ticks = "`" * max(3, longest + 1)
            text += f"\n\n_{degraded_note}_\n\n" + "\n".join([f"{ticks}text", *lines, ticks])
    return text


def degrade_reason(f: dict[str, Any]) -> str | None:
    lines = f["suggestion"]["lines"]
    if any(is_marked(c) and c != "\t" for line in lines for c in line):
        return "invisible_chars"
    if any(re.search(r"`{3,}|~{3,}", line) for line in lines):
        return "fence"
    if any(line.startswith("/") for line in lines):
        return "slash_line"
    if any("forgectl:dedupe:" in line.lower() for line in lines):
        return "dedupe_text"
    return None


def forgectl_neutralize(text: str) -> tuple[str, int, int]:
    lines = text.split("\n")
    n = 0
    for i, line in enumerate(lines):
        if line.startswith("/"):
            lines[i] = " " + line
            n += 1
    out = "\n".join(lines)
    removed = len(re.findall(r"forgectl:dedupe:", out, re.I))
    out = re.sub(r"(forgectl:dedupe)(:)", r"\1-", out, flags=re.I)
    return out, n, removed


def plan_sha256(plan: dict[str, Any]) -> str:
    raw = json.dumps(plan, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --- the world: what forgectl and the host answer ----------------------------------------------


def canonical_pr(text: str) -> str:
    """The ``host/path#N`` form of a PR argument (``invalid_pr`` when forgectl could not)."""
    m = re.fullmatch(r"https://([^/]+)/(.+?)/pull/([1-9][0-9]*)(?:/.*)?", text)
    if m:
        return f"{m.group(1).lower()}/{m.group(2)}#{m.group(3)}"
    m = re.fullmatch(r"https://([^/]+)/(.+?)(?:/-)?/merge_requests/([1-9][0-9]*)(?:/.*)?", text)
    if m:
        return f"{m.group(1).lower()}/{m.group(2)}#{m.group(3)}"
    if text.startswith("https://") or not DRAFT_PR_RE.fullmatch(text.lower()):
        raise Fail(
            "invalid_pr", "invalid PR", lower_error={"code": "invalid_pr", "message": "invalid PR"}
        )
    host, _, rest = text.partition("/")
    return f"{host.lower()}/{rest}"


class World:
    def __init__(self, scenario: dict[str, Any]) -> None:
        self.config = scenario.get("config", {})
        self.prs = {p["pr"].lower(): p for p in scenario.get("prs", [])}

    def lookup(self, text: str) -> dict[str, Any] | None:
        return self.prs.get(canonical_pr(text).lower())

    def show(self, text: str) -> dict[str, Any]:
        found = self.lookup(text)
        if found is None:
            pr = canonical_pr(text)
            raise Fail(
                "not_found",
                "no such PR",
                details={"what": "pr", "id": pr},
                lower_error={"code": "not_found", "message": "no such PR"},
            )
        return found


# --- state: what has landed, kept in the state dir ---------------------------------------------


def slot(pr: str, key: str) -> str:
    """The dedupe store key: per target PR, as forgectl's is (a PR never holds a newline)."""
    return f"{pr.lower()}\n{key}"


def _seed(scenario: dict[str, Any]) -> dict[str, Any]:
    """The keys on the host before any write: the scenario's ``landed`` entries."""
    keys: dict[str, Any] = {}
    prs = [p["pr"] for p in scenario.get("prs", [])]
    for key, entry in scenario.get("landed", {}).items():
        # a landed entry belongs to its own `pr`, else to every PR of the scenario
        for pr in [entry["pr"]] if "pr" in entry else prs:
            keys[slot(pr, key)] = copy.deepcopy({k: v for k, v in entry.items() if k != "pr"})
    return {"seq": 0, "keys": keys}


def snapshot(state_dir: str, scenario: dict[str, Any]) -> dict[str, Any]:
    """The keys on the host as of now. The state file is replaced atomically (FakeRun.state), so a
    read needs no lock; nothing is written, so a read leaves no file behind."""
    try:
        with open(os.path.join(state_dir, "state.json"), encoding="utf-8") as f:
            loaded: dict[str, Any] = json.load(f)
        if loaded:
            return loaded
    except FileNotFoundError:
        pass
    return _seed(scenario)


@contextmanager
def posted_state(run: fakecommon.FakeRun, scenario: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Load, modify and save the keys on the host in one locked step (FakeRun.state), saved however
    the step ends (a write that landed stays landed when its answer is an error). Never held
    across a hang, a sleep or a raw answer: two simultaneous runs can both post
    (docs/interface.md), and the second one to write finds the key of the first."""
    failure: Exception | None = None
    with run.state() as state:
        if not state:
            state.update(_seed(scenario))
        try:
            yield state
        except Exception as exc:  # noqa: BLE001 - re-raised below, after the state is saved
            failure = exc
    if failure is not None:
        raise failure


def thread_id(n: int, i: int) -> str:
    return "gl:d:" + hashlib.sha1(f"{n}:{i}".encode()).hexdigest()


# --- review ------------------------------------------------------------------------------------


class Review:
    """One ``review`` run: the order of docs/interface.md, Review order."""

    def __init__(
        self,
        run: fakecommon.FakeRun,
        args: Args,
        ctx: RunContext,
        world: World,
        data: dict[str, Any],
        fault: dict[str, Any] | None,
    ) -> None:
        self.run, self.args, self.ctx, self.world, self.data = run, args, ctx, world, data
        self.fault = fault
        self.dry_run = "--dry-run" in args.flags
        self.approving = "--approve" in args.flags
        self.actor = ctx.actor
        self.decision_ids: list[str] = list(args.get("--decision-id", []))
        self.override: list[str] = list(args.get("--override-escalation", []))
        self.pr: dict[str, Any] = {}
        self.backend = "github"

    # step 2 -------------------------------------------------------------------------------
    def read(self) -> None:
        pr = self.world.show(self.args.positional[0])
        self.pr, self.backend = pr, pr["backend"]
        data = self.data
        if data["pr"].lower() != pr["pr"].lower():
            other = self.world.lookup(data["pr"]) if DRAFT_PR_RE.fullmatch(data["pr"]) else None
            if other is None or other.get("pr_id") != pr.get("pr_id"):
                raise Fail(
                    "draft_pr_mismatch",
                    "the draft is for another pull request",
                    details={"draft_pr": data["pr"][:1024], "pr": pr["pr"]},
                )
        if pr["state"] != "open":
            raise refused("not_open", "the pull request is not open", {"state": pr["state"]})
        anchor = data["anchor"]
        self.head_a = anchor["head_sha"]
        self.reanchor_to = self.args.get("--reanchor-to")
        self.head_b = self.reanchor_to or self.head_a
        if pr["head_sha"] != self.head_b:
            hint = "" if self.reanchor_to else "; rerun with --reanchor-to <head>"
            raise refused(
                "stale_head",
                "the head moved after this review was drafted" + hint,
                {"head_sha": pr["head_sha"]},
            )
        if pr["base_ref"] != anchor["base_ref"]:
            raise refused(
                "stale_base",
                "the base branch was retargeted; this review needs a new draft",
                {"base_ref": pr["base_ref"]},
            )
        expected = self.args.get("--expected-head")
        if expected is not None and expected != self.head_b:
            raise refused(
                "stale_head", "the head is not the one expected", {"head_sha": self.head_b}
            )
        self.guard(expected)

    def guard(self, expected: str | None) -> None:
        """The automatic approval guard (approve.py)."""
        if not (self.actor.startswith("auto:") and self.approving):
            return
        if not self.world.config.get("allow_auto_approve", False):
            raise refused(
                "auto_approve_disabled",
                "automatic approval is not enabled for this repository (allow_auto_approve)",
            )
        if not self.decision_ids:
            raise refused(
                "auto_approve_disabled",
                "an automatic approval needs a --decision-id from the caller",
            )
        if expected is None:
            raise usage("--expected-head is required to approve as an automatic actor")
        if self.head_a != self.head_b:
            raise refused(
                "auto_approve_reanchored",
                "an automatic approval cannot approve a re-anchored draft: "
                "the gate saw the old head",
            )

    # step 3: re-anchoring and the left-side check --------------------------------------------
    def reanchor(self) -> None:
        data, pr = self.data, self.pr
        findings = data["findings"]
        self.moves: dict[str, str] = {}  # id -> reason, this run, before the pre-check
        moved_by = pr.get("moves", {})
        anchor = data["anchor"]
        lefts = [f for f in findings if f["line"] is not None and f.get("side") == "left"]
        self.left_check = bool(lefts)
        base_ok = (
            anchor["merge_base_sha"] is not None
            and pr.get("merge_base_sha") is not None
            and anchor["merge_base_sha"] == pr["merge_base_sha"]
        )
        for f in findings:
            if f["line"] is None:
                continue
            if f.get("side") == "left" and not base_ok:
                self.moves[f["id"]] = "base_changed"
            elif self.head_a != self.head_b and f["id"] in moved_by:
                self.moves[f["id"]] = moved_by[f["id"]]
        self.base_ok = base_ok

    def pre_check_moves(self) -> dict[str, str]:
        """Position validation (forgectl, once), and a path holding a sanitizing marker."""
        out: dict[str, str] = {}
        bad = set(self.pr.get("invalid_positions", []))
        for f in self.data["findings"]:
            if f["line"] is None or f["id"] in self.moves:
                continue
            if "<U+" in f["path"] or f["id"] in bad:
                out[f["id"]] = "invalid_position"
        return out

    # step 4: render --------------------------------------------------------------------------
    def render(self) -> None:
        data, pr = self.data, self.pr
        self.moves.update(self.pre_check_moves())
        head = self.head_b
        key = self.args.get("--dedupe-key") or (
            f"prc:ra:{data['draft_id']}:{head[:12]}"
            if self.approving
            else f"prc:rv:{data['draft_id']}"
        )
        self.key = key
        self.slot = slot(pr["pr"], key)
        self.event = "approve" if self.approving else data["event"]
        neut = Neutralizer(
            self.world.config.get("mentions_allow", []) + list(self.args.get("--allow-mention", []))
        )
        findings = data["findings"]
        inline = [f for f in findings if f["line"] is not None and f["id"] not in self.moves]
        if len(inline) > MAX_INLINE_COMMENTS:
            raise Fail(
                "usage",
                "the review would post more than 200 inline comments, the most "
                "forgectl accepts in one review",
                details={"limit": MAX_INLINE_COMMENTS, "inline_comments": len(inline)},
            )
        self.inline = inline
        self.file_level = [f for f in findings if f["line"] is None]
        moved = [f for f in findings if f["id"] in self.moves]
        self.moved = [{"id": f["id"], "reason": self.moves[f["id"]]} for f in moved]
        # attribution line, then the parts, then the marker
        sha12 = head[:12]
        if self.actor.startswith("human:"):
            attribution = (
                f"Drafted with AI assistance · posted by `{self.actor[6:]}` after review · {sha12}"
            )
        else:
            attribution = (
                f"Posted automatically under policy `{self.actor[5:]}` · no human review · {sha12}"
            )
        attribution = neut.mentions(attribution)
        parts: list[str] = []
        if data["body"].strip():
            parts.append(neut.untrusted(data["body"]).rstrip("\n"))
        if self.file_level:
            entries = ["### File-level findings"]
            for f in self.file_level:
                entries.append(
                    code_span(neut.untrusted(f["path"]))
                    + "\n\n"
                    + finding_text(f, neut, self.backend, applicable=False).rstrip("\n")
                )
            parts.append("\n\n".join(entries))
        tail = []
        for f in moved:
            where = f"{f['path']}:" + (
                f"{f['start_line']}-{f['line']}" if f.get("start_line") else str(f["line"])
            )
            tail.append(
                code_span(neut.untrusted(where))
                + (" (left)" if f.get("side") == "left" else "")
                + f" (at {self.head_a[:12]}) — "
                + MOVED_TEXT[self.moves[f["id"]]]
                + "\n\n"
                + finding_text(
                    f,
                    neut,
                    self.backend,
                    applicable=False,
                    degraded_note=MOVED_NOTE,
                ).rstrip("\n")
            )
        for entry in data.get("unanchored", []):
            f = entry["finding"]
            tail.append(
                code_span(neut.untrusted(f["path"]))
                + f" (at {entry['head_sha'][:12]}) — "
                + MOVED_TEXT[entry["reason"]]
                + "\n\n"
                + finding_text(
                    f,
                    neut,
                    self.backend,
                    applicable=False,
                    degraded_note=MOVED_NOTE,
                ).rstrip("\n")
            )
        if tail:
            parts.append("\n\n".join(["### Findings that could not be anchored", *tail]))
        body = attribution + "\n\n" + ("---\n\n" + "\n\n".join(parts) + "\n\n" if parts else "")
        body += MARKER
        bodies = [("body", body)]
        self.degraded: list[dict[str, str]] = []
        inline_comments = []
        for f in inline:
            reason = degrade_reason(f) if f.get("suggestion") is not None else None
            if reason:
                self.degraded.append({"id": f["id"], "reason": reason})
            text = finding_text(
                f,
                neut,
                self.backend,
                applicable=reason is None,
                degraded_note=DEGRADED_NOTE,
            )
            bodies.append((f"inline:{f['id']}", text.rstrip("\n") + "\n\n" + MARKER))
            inline_comments.append(
                {
                    "finding_id": f["id"],
                    "path": f["path"],
                    "line": f["line"],
                    "start_line": f.get("start_line"),
                    "side": f.get("side", "right"),
                    "role": f"inline:{f['id']}",
                }
            )
        self.neutralized_lines = self.markers_removed = 0
        final = []
        for role, text in bodies:
            text, n, r = forgectl_neutralize(text)
            self.neutralized_lines += n
            self.markers_removed += r
            final.append({"role": role, "text": text})
        self.bodies = final
        self.inline_comments = inline_comments
        self.mentions_neutralized = neut.names[:100]
        self.follow_ups = self.follow_up_plan()
        self.plan_hash = plan_sha256(
            {
                "pr": pr["pr"],
                "action": "review",
                "event": self.event,
                "head_sha": head,
                "base_ref": data["anchor"]["base_ref"],
                "dedupe_key": key,
                "to": None,
                "actor": self.actor,
                "decision_id": self.decision_ids,
                "bodies": final,
                "inline_comments": inline_comments,
                "follow_ups": self.follow_ups,
            }
        )

    def follow_up_plan(self) -> list[dict[str, Any]]:
        setting = self.world.config.get("gitlab_resolve_body_thread", "non_blocking")
        if self.backend != "gitlab" or setting == "never":
            return []
        if self.event == "request_changes" and setting != "always":
            return []
        return [{"action": "resolve", "thread_id": None}]

    def command(self) -> list[str]:
        out = [
            "forgectl",
            "review",
            self.pr["pr"],
            "--file",
            "-",
            f"--expected-head={self.head_b}",
            f"--expected-base={self.data['anchor']['base_ref']}",
            f"--dedupe-key={self.key}",
            "--json",
            "--yes",
            f"--actor={self.actor}",
            *(f"--decision-id={d}" for d in self.decision_ids),
        ]
        if "forgectl" in self.override:
            out.append("--override-escalation")
        return out

    # step 5: the pre-check (forgectl's dry run) ----------------------------------------------
    def precheck(self, entry: dict[str, Any] | None) -> None:
        """forgectl's order: self approval (step 2), then the drafts check (step 5), which only
        runs with text to post: a key already on the host has none."""
        pr = self.pr
        if self.event == "approve" and pr.get("author_is_me"):
            raise refused(
                "self_approval",
                "the PR's author is the authenticated user",
                {"basis": "authenticated"},
                lower="would_refuse",
            )
        if entry is None and self.backend == "gitlab" and pr.get("drafts"):
            raise refused(
                "drafts_present",
                "the account has unpublished draft notes on the MR",
                {"count": pr["drafts"]},
                lower="would_refuse",
            )
        if entry is not None and self.backend == "github" and entry["event"] != self.event:
            raise self.partial(entry, self.event)

    def partial(self, entry: dict[str, Any], failed: str) -> Fail:
        landed = {"ids": entry["ids"], "thread_ids": entry["thread_ids"]}
        details = {"landed": landed, "failed": failed}
        return Fail(
            "outcome_partial",
            "the requested state did not land",
            details=details,
            backend=self.backend,
            lower_error={
                "code": "outcome_partial",
                "message": "the requested state did not land",
                "details": details,
            },
        )

    # step 9: the write -------------------------------------------------------------------------
    def write(self, state: dict[str, Any], *, tolerate: bool = False) -> dict[str, Any]:
        """What forgectl does with the real call; the key's entry is created or completed."""
        pr, event = self.pr, self.event
        keys = state["keys"]
        entry = keys.get(self.slot)
        gitlab = self.backend == "gitlab"
        stateful = gitlab and event in ("approve", "request_changes")
        out: dict[str, Any] = {"already_posted": False, "follow_up_done": False, "warnings": []}
        if entry is None:
            if not gitlab and pr.get("pending_review"):
                raise refused(
                    "pending_review_exists", "the account has a pending review", None, lower="error"
                )
            state["seq"] += 1
            n = state["seq"]
            count = len(self.inline)
            override = pr.get("ids", {})
            ids, threads, review_id = self.new_ids(n, count)
            entry = {
                "event": event,
                "review_id": override.get("review_id", review_id),
                "ids": override.get("ids", ids),
                "thread_ids": override.get("thread_ids", threads),
                "state_done": not stateful,
                "body_thread_resolved": None,
            }
            keys[self.slot] = entry
            if stateful and pr.get("state_step_fails"):
                if not tolerate:
                    raise self.partial(entry, event)
                return out
            entry["state_done"] = True
        else:
            out["already_posted"] = True
            if not gitlab and entry["event"] != event:
                raise self.partial(entry, event)
            if gitlab and (entry["event"] != event or not entry["state_done"]):
                if pr.get("state_step_fails"):
                    if not tolerate:
                        raise self.partial(entry, event)
                    return out
                entry["event"], entry["state_done"] = event, True
                out["follow_up_done"] = True
        out.update(ids=entry["ids"], thread_ids=entry["thread_ids"], review_id=entry["review_id"])
        out["head_verified"] = (
            pr.get("head_verified")
            if "head_verified" in pr
            else (True if (out["already_posted"] and not gitlab and event == "approve") else None)
        )
        if self.follow_ups:
            thread = entry["thread_ids"][-1] if entry["thread_ids"] else None
            if pr.get("body_thread_fails") and not entry["body_thread_resolved"]:
                out["warnings"].append("body_thread_unresolved")
                out["body_thread"] = (False, thread)
            else:
                entry["body_thread_resolved"] = True
                out["body_thread"] = (True, thread)
        return out

    def new_ids(self, n: int, count: int) -> tuple[list[str], list[str], str | None]:
        """The ids a new write gets: (ids, thread ids, review id)."""
        if self.backend == "gitlab":
            return (
                [f"gl:n:{n * 100 + i}" for i in range(count + 1)],
                [thread_id(n, i) for i in range(count + 1)],
                None,
            )
        return [f"gh:rc:RC_{n}_{i}" for i in range(count)], [], f"gh:r:R_{n}"

    # the documents ---------------------------------------------------------------------------
    def reanchored_draft(self) -> dict[str, Any] | None:
        if self.reanchor_to is None:
            return None
        data = copy.deepcopy(self.data)
        by_reanchor = {i: r for i, r in self.moves.items() if r != "invalid_position"}
        unanchored = list(data.get("unanchored", []))
        for f in self.data["findings"]:
            if f["id"] in by_reanchor:
                unanchored.append(
                    {"finding": f, "head_sha": self.head_a, "reason": by_reanchor[f["id"]]}
                )
        data["findings"] = [f for f in data["findings"] if f["id"] not in by_reanchor]
        data["unanchored"] = unanchored
        if not unanchored:
            data.pop("unanchored", None)
        data["anchor"] = {
            "head_sha": self.head_b,
            "base_ref": self.pr["base_ref"],
            "base_sha": self.pr.get("base_sha"),
            "merge_base_sha": self.pr.get("merge_base_sha") if self.left_check else None,
        }
        return data

    def result(self, wrote: dict[str, Any] | None, hint: bool | None, dry: bool) -> dict[str, Any]:
        dry_extra = {
            "ids": [],
            "thread_ids": [],
            "review_id": None,
            "follow_up_done": None,
            "head_verified": None,
            "body_thread_resolved": None,
            "body_thread_id": None,
            "already_posted": True if hint else None,
        }
        doc: dict[str, Any] = {
            "pr": self.pr["pr"],
            "action": "review",
            "dry_run": dry,
            "event": self.event,
            "draft_id": self.data["draft_id"],
            "dedupe_key": self.key,
            "head_sha": self.head_b,
            "base_ref": self.data["anchor"]["base_ref"],
            "plan_sha256": self.plan_hash,
            "posted_inline": [f["id"] for f in self.inline],
            "moved": self.moved,
            "file_level": [f["id"] for f in self.file_level],
            "suggestions_degraded": self.degraded,
            "mentions_neutralized": self.mentions_neutralized,
            "neutralized_lines": self.neutralized_lines,
            "markers_removed": self.markers_removed,
            "warnings": [],
            "reanchored_draft": self.reanchored_draft(),
        }
        if dry:
            doc.update(dry_extra)
            doc["plan"] = {
                "plan_sha256": self.plan_hash,
                "bodies": [{**b, "bytes": len(b["text"].encode("utf-8"))} for b in self.bodies],
                "inline_comments": self.inline_comments,
                "commands": [self.command()],
                "follow_ups": self.follow_ups,
            }
            return doc
        assert wrote is not None
        resolved, thread = wrote.get("body_thread", (None, None))
        doc.update(
            ids=wrote["ids"],
            thread_ids=wrote["thread_ids"],
            review_id=wrote["review_id"],
            already_posted=wrote["already_posted"],
            follow_up_done=wrote["follow_up_done"],
            head_verified=wrote["head_verified"],
            warnings=wrote["warnings"],
            body_thread_resolved=resolved,
            body_thread_id=thread,
            plan=None,
        )
        return doc


class Approve(Review):
    """One ``approve`` run: the order of docs/interface.md, Approve order (usage, read with the
    pins, render, pre-check, plan binding, dry run, confirmation, write). It reuses the review's
    host model (the dedupe store, the GitLab state step, the pre-check) with no draft."""

    def __init__(
        self,
        run: fakecommon.FakeRun,
        args: Args,
        ctx: RunContext,
        world: World,
        fault: dict[str, Any] | None,
        stdin_bytes: bytes | None = None,
    ) -> None:
        super().__init__(run, args, ctx, world, {}, fault)
        self.stdin_bytes = stdin_bytes
        self.approving = True
        self.event = "approve"
        self.body = self.read_body()

    def read_body(self) -> str:
        """``--body-file``: text after the pipeline's step 1; blank counts as no body.

        Not modeled (review-watch never passes ``--body-file``): the real tool's error codes for
        an oversized body (``body_too_large`` against usage here), the suggestion-fence check and
        the no-follow and regular-file checks on the path."""
        path = self.args.get("--body-file")
        if path is None:
            return ""
        try:
            if path == "-":
                raw = (self.stdin_bytes or b"")[: MAX_TEXT_BYTES + 1]
            else:
                with open(path, "rb") as f:
                    raw = f.read(MAX_TEXT_BYTES + 1)
        except OSError:
            raise usage("the body file cannot be read") from None
        if len(raw) > MAX_TEXT_BYTES:
            raise Fail("body_too_large", "the body is over 64 KiB")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise usage("the body file is not UTF-8") from None
        if has_forbidden(text):
            raise usage("the body holds a control character", "invalid_text")
        return "" if is_blank_text(text) else normalize_lines(text)

    def require_pins(self) -> None:
        """Usage step: outside an interactive run both pins are required (exit 2), and so is the
        head for an automatic actor."""
        if not self.ctx.interactive:
            for flag in ("--expected-head", "--expected-base"):
                if self.args.get(flag) is None:
                    raise usage(f"{flag} is required outside an interactive run")
        if self.actor.startswith("auto:") and self.args.get("--expected-head") is None:
            raise usage("--expected-head is required to approve as an automatic actor")

    def read(self) -> None:  # type: ignore[override]
        pr = self.world.show(self.args.positional[0])
        self.pr, self.backend = pr, pr["backend"]
        if pr["state"] != "open":
            raise refused("not_open", "the pull request is not open", {"state": pr["state"]})
        expected_head = self.args.get("--expected-head")
        expected_base = self.args.get("--expected-base")
        self.head_b = expected_head if expected_head is not None else pr["head_sha"]
        self.base = expected_base if expected_base is not None else pr["base_ref"]
        if pr["head_sha"] != self.head_b:
            raise refused(
                "stale_head", "the head is not the one expected", {"head_sha": pr["head_sha"]}
            )
        if pr["base_ref"] != self.base:
            raise refused(
                "stale_base",
                "the base branch is not the one expected",
                {"base_ref": pr["base_ref"]},
            )
        self.head_a = self.head_b
        self.guard(expected_head)

    def guard(self, expected: str | None) -> None:
        if not self.actor.startswith("auto:"):
            return
        if not self.world.config.get("allow_auto_approve", False):
            raise refused(
                "auto_approve_disabled",
                "automatic approval is not enabled for this repository (allow_auto_approve)",
            )
        if not self.decision_ids:
            raise refused(
                "auto_approve_disabled",
                "an automatic approval needs a --decision-id from the caller",
            )

    def render(self) -> None:  # type: ignore[override]
        pr, head, base = self.pr, self.head_b, self.base
        raw = json.dumps(
            [pr.get("pr_id", pr["pr"]), "approve", head, base, self.body],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self.key = self.args.get("--dedupe-key") or (
            "prc:approve:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
        )
        self.slot = slot(pr["pr"], self.key)
        neut = Neutralizer(
            self.world.config.get("mentions_allow", []) + list(self.args.get("--allow-mention", []))
        )
        sha12 = head[:12]
        if self.actor.startswith("human:"):
            attribution = (
                f"Drafted with AI assistance · posted by `{self.actor[6:]}` after review · {sha12}"
            )
        else:
            attribution = (
                f"Posted automatically under policy `{self.actor[5:]}` · no human review · {sha12}"
            )
        attribution = neut.mentions(attribution)
        text = attribution + "\n\n"
        if self.body:
            text += neut.untrusted(self.body).rstrip("\n") + "\n\n"
        text += MARKER
        text, n, r = forgectl_neutralize(text)
        self.neutralized_lines, self.markers_removed = n, r
        self.bodies = [{"role": "body", "text": text}]
        self.mentions_neutralized = neut.names[:100]
        self.inline, self.inline_comments, self.moved, self.file_level = [], [], [], []
        self.degraded: list[dict[str, str]] = []
        self.follow_ups = []
        self.plan_hash = plan_sha256(
            {
                "pr": pr["pr"],
                "action": "approve",
                "event": "approve",
                "head_sha": head,
                "base_ref": base,
                "dedupe_key": self.key,
                "to": None,
                "actor": self.actor,
                "decision_id": self.decision_ids,
                "bodies": self.bodies,
                "inline_comments": [],
                "follow_ups": [],
            }
        )

    def command(self) -> list[str]:
        out = [
            "forgectl",
            "approve",
            self.pr["pr"],
            "--body-file",
            "-",
            f"--expected-head={self.head_b}",
            f"--expected-base={self.base}",
            f"--dedupe-key={self.key}",
            "--json",
            "--yes",
            f"--actor={self.actor}",
            *(f"--decision-id={d}" for d in self.decision_ids),
        ]
        if "forgectl" in self.override:
            out.append("--override-escalation")
        return out

    def new_ids(self, n: int, count: int) -> tuple[list[str], list[str], str | None]:
        if self.backend == "gitlab":
            return [f"gl:n:{n * 100}"], [], None
        return [f"gh:r:R_{n}"], [], f"gh:r:R_{n}"

    def result(self, wrote: dict[str, Any] | None, hint: bool | None, dry: bool) -> dict[str, Any]:  # type: ignore[override]
        doc: dict[str, Any] = {
            "pr": self.pr["pr"],
            "action": "approve",
            "dry_run": dry,
            "event": "approve",
            "dedupe_key": self.key,
            "head_sha": self.head_b,
            "base_ref": self.base,
            "mentions_neutralized": self.mentions_neutralized,
            "plan_sha256": self.plan_hash,
            "neutralized_lines": self.neutralized_lines,
            "markers_removed": self.markers_removed,
            "warnings": [],
        }
        if dry:
            doc.update(
                ids=[],
                thread_ids=[],
                review_id=None,
                already_posted=True if hint else None,
                follow_up_done=None,
                head_verified=None,
                plan={
                    "plan_sha256": self.plan_hash,
                    "bodies": [{**b, "bytes": len(b["text"].encode("utf-8"))} for b in self.bodies],
                    "inline_comments": [],
                    "commands": [self.command()],
                    "follow_ups": [],
                },
            )
            return doc
        assert wrote is not None
        doc.update(
            ids=wrote["ids"],
            thread_ids=wrote["thread_ids"],
            review_id=wrote["review_id"],
            already_posted=wrote["already_posted"],
            follow_up_done=wrote["follow_up_done"],
            head_verified=wrote["head_verified"],
            warnings=wrote["warnings"],
            plan=None,
        )
        return doc


# --- faults ------------------------------------------------------------------------------------


def lands_by_default(spec: dict[str, Any], backend: str | None) -> bool:
    code = spec["code"]
    if code in ("quick_action_ran", "approved_stale_head"):
        return True
    if code == "audit_failed":
        # pr-comment's own audit trail fails after its write; forgectl's says what it did
        return bool(spec.get("own")) or audit_failed_pair(spec.get("details"))[0] is True
    return code == "outcome_partial" and backend == "gitlab"


def fail_from(
    spec: dict[str, Any], backend: str | None, outcome: Callable[[], dict[str, Any]] | None = None
) -> Fail:
    known = {
        "code",
        "message",
        "reason",
        "details",
        "retry_after",
        "lower_error",
        "write",
        "hook",
        "hook_stderr",
        "escalated_by",
        "escalated_hooks",
        "decision_ids",
        "own",
    }
    if unknown := set(spec) - known:
        raise ValueError(f"unknown error fields {sorted(unknown)}")
    code, message = spec["code"], spec.get("message", spec["code"])
    details = spec.get("details")
    absent = object()
    lower = spec.get("lower_error", absent)
    kwargs: dict[str, Any] = {}
    if code == "audit_failed" and spec.get("own"):
        # pr-comment's own audit trail failed after the write: the result document is in details
        kwargs.update(write=tuple(spec.get("write", (True, "none"))))
        done = outcome() if outcome is not None else (details or {}).get("outcome", {})
        details = {"outcome": done}
    elif code == "audit_failed":
        kwargs.update(from_forgectl=True, write=audit_failed_pair(details))
        if lower is absent:
            lower = {"code": code, "message": message, "details": details}
        details = None
    elif code in LOWER_CODES and lower is absent:
        lower = {"code": code, "message": message}
        for k in ("reason", "details", "retry_after"):
            if spec.get(k) is not None:
                lower[k] = spec[k]
    if spec.get("write") is not None and "write" not in kwargs:
        kwargs["write"] = tuple(spec["write"])
    if lower is absent:
        lower = None
    return Fail(
        code,
        message,
        reason=spec.get("reason"),
        details=details,
        retry_after=spec.get("retry_after"),
        backend=backend,
        lower_error=lower,
        hook=spec.get("hook"),
        hook_stderr=spec.get("hook_stderr"),
        escalated_by=spec.get("escalated_by"),
        escalated_hooks=spec.get("escalated_hooks"),
        decision_ids=spec.get("decision_ids"),
        **kwargs,
    )


def validate_scenario(scenario: dict[str, Any]) -> None:
    def bounded(v: Any, ceiling: float) -> bool:
        number = isinstance(v, (int, float)) and not isinstance(v, bool)
        return number and math.isfinite(v) and 0 <= v <= ceiling

    prs = scenario.get("prs", [])
    if not isinstance(prs, list):
        raise ValueError("scenario prs must be a list")
    for p in prs:
        if not isinstance(p, dict) or p.get("backend") not in BACKENDS or "pr" not in p:
            raise ValueError("scenario prs need pr and backend github or gitlab")
        if p.get("state") not in ("open", "closed", "merged"):
            raise ValueError(f"scenario pr {p['pr']!r}: state must be open, closed or merged")
    faults = scenario.get("faults", [])
    if not isinstance(faults, list):
        raise ValueError("scenario faults must be a list")
    for n, fault in enumerate(faults):
        if not isinstance(fault, dict) or not isinstance(fault.get("when", {}), dict):
            raise ValueError(f"scenario fault {n} must be an object with an object `when`")
        when = fault.get("when", {})
        if unknown := set(fault) - FAULT_KEYS:
            raise ValueError(f"scenario fault {n}: unknown keys {sorted(unknown)}")
        if unknown := set(when) - {"command", "host", "pr", "mode", "nth"}:
            raise ValueError(f"scenario fault {n}: unknown `when` keys {sorted(unknown)}")
        if "mode" in when and when["mode"] not in FAULT_MODES:
            raise ValueError(f"scenario fault {n}: when.mode must be one of {sorted(FAULT_MODES)}")
        if "command" in when and when["command"] not in {*COMMANDS, "--version"}:
            raise ValueError(f"scenario fault {n}: when.command is not a pr-comment command")
        nth = when.get("nth")
        if nth is not None and not (
            (isinstance(nth, int) and not isinstance(nth, bool))
            or (isinstance(nth, list) and nth and all(isinstance(x, int) for x in nth))
        ):
            raise ValueError(f"scenario fault {n}: nth must be an integer or a list of integers")
        if "sleep" in fault and not bounded(fault["sleep"], MAX_SLEEP_SECONDS):
            raise ValueError(
                f"scenario fault {n}: sleep must be a finite number of seconds, "
                f"0 to {MAX_SLEEP_SECONDS:g}"
            )
        if "raw" in fault and not isinstance(fault["raw"], dict):
            raise ValueError(f"scenario fault {n}: raw must be an object")
        if fault.get("stage", "call") not in ("call", "read"):
            raise ValueError(f"scenario fault {n}: stage must be call or read")
        if "error" in fault:
            spec = fault["error"]
            if not isinstance(spec, dict) or spec.get("code") not in EXIT_BY_CODE:
                raise ValueError(f"scenario fault {n}: error needs a known code")
    if "max_hang_seconds" in scenario and not bounded(
        scenario["max_hang_seconds"], MAX_HANG_SECONDS
    ):
        raise ValueError(
            "scenario max_hang_seconds must be a finite number of seconds, "
            f"0 to {MAX_HANG_SECONDS:g}"
        )


# --- driver ------------------------------------------------------------------------------------


def emit_fail(err: Fail, json_mode: bool, quiet: bool, verbose: bool) -> int:
    document = err.document if err.document is not None else err.envelope()
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(document) + "\n")
    lines = [f"{PROG}: {' '.join(err.message.split())}"]
    if verbose and not quiet:
        parts = [f"code={err.code}"]
        if err.reason:
            parts.append(f"reason={err.reason}")
        if err.landed is not None:
            parts.append(f"landed={err.landed}")
        if err.retry:
            parts.append(f"retry={err.retry}")
        lines.append(f"{PROG}: " + " ".join(parts))
    fakecommon.write_text(sys.stderr, "".join(line + "\n" for line in lines))
    return err.exit_code


def apply_pre(fault: dict[str, Any]) -> None:
    """The fault's sleep (validate_scenario bounds it)."""
    if "sleep" in fault:
        time.sleep(float(fault["sleep"]))


def run_check(
    run: fakecommon.FakeRun,
    args: Args,
    json_mode: bool,
    quiet: bool,
    stdin_bytes: bytes | None,
    fault: dict[str, Any] | None,
) -> int:
    if fault is not None:
        apply_pre(fault)
        if fault.get("hang"):
            run.hang()
        if "raw" in fault:
            return fakecommon.run_raw(fault["raw"])
        if "error" in fault:
            raise fail_from(fault["error"], None)
    try:
        raw = read_draft_bytes(args.positional[0], stdin_bytes)
        doc = check_result(raw)
    except Fail as exc:
        errors = (exc.fields["details"] or {}).get("errors") or [
            {"pointer": "", "message": exc.message}
        ]
        doc = result_doc(None, [{**e, "kind": None} for e in errors])
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(doc) + "\n")
    if doc["valid"]:
        if not quiet:
            fakecommon.write_text(sys.stderr, f"draft is valid ({doc['findings']} findings)\n")
        return 0
    if not quiet:
        lines = ["draft is invalid"] + [
            f"{e['pointer'] or '(document)'}: {e['message']}" for e in doc["errors"]
        ]
        fakecommon.write_text(sys.stderr, "".join(line + "\n" for line in lines))
    return 2


def run_review(
    run: fakecommon.FakeRun,
    args: Args,
    ctx: RunContext,
    scenario: dict[str, Any],
    raw_draft: bytes,
    fault: dict[str, Any] | None,
    json_mode: bool,
) -> int:
    data = parse_draft(raw_draft)
    review = Review(run, args, ctx, World(scenario), data, fault)
    if review.approving and data["event"] == "request_changes":
        raise Fail("approve_conflicts_event", "--approve conflicts with a request_changes draft")
    if review.approving and ctx.actor.startswith("auto:") and args.get("--expected-head") is None:
        raise usage("--expected-head is required to approve as an automatic actor")
    found = review.world.lookup(args.positional[0])
    backend = None if found is None else found["backend"]
    # a stage "read" fault replaces everything from the first forgectl read on
    if fault is not None and fault.get("stage", "call") == "read":
        apply_fault(run, fault, backend, json_mode, landing=None)
    review.read()
    review.reanchor()
    # Nothing is locked while the run decides, sleeps or hangs; a write loads, changes and saves
    # the store in one locked step (posted_state).
    review.render()
    entry = snapshot(run.state_dir, scenario)["keys"].get(review.slot)
    review.precheck(entry)
    hint = entry is not None
    call_fault = fault if fault is not None and fault.get("stage", "call") == "call" else None
    if review.dry_run and call_fault is not None:
        apply_fault(run, call_fault, backend, json_mode, landing=None)
    expect = args.get("--expect-plan")
    if expect is not None and expect != review.plan_hash:
        raise refused(
            "plan_changed",
            "the plan changed since it was previewed",
            {"plan_sha256": review.plan_hash},
        )
    if review.dry_run:
        doc = review.result(None, hint, True)
        fakecommon.write_text(sys.stdout, dumps(doc) + "\n") if json_mode else None
        return 0
    if "--yes" not in args.flags:
        if ctx.interactive:
            raise RuntimeError("the interactive confirmation dialog is not modeled")
        raise Fail(
            "confirmation_required",
            "confirmation required: run on a terminal to answer, or pass --yes",
        )
    install_write_signals(json_mode)
    if call_fault is not None:
        box: dict[str, Any] = {}

        def land() -> None:
            # the write reaches the host (and is saved) before the fault hangs or answers
            with posted_state(run, scenario) as state:
                try:
                    box["wrote"] = review.write(state, tolerate=True)
                except Fail:
                    pass

        def outcome() -> dict[str, Any]:
            return review.result(box["wrote"], None, False) if "wrote" in box else {}

        apply_fault(run, call_fault, backend, json_mode, landing=land, outcome=outcome)
    with posted_state(run, scenario) as state:
        wrote = review.write(state)
    doc = review.result(wrote, None, False)
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(doc) + "\n")
    return 0


def run_approve(
    run: fakecommon.FakeRun,
    args: Args,
    ctx: RunContext,
    scenario: dict[str, Any],
    fault: dict[str, Any] | None,
    json_mode: bool,
    stdin_bytes: bytes | None = None,
) -> int:
    approval = Approve(run, args, ctx, World(scenario), fault, stdin_bytes)
    approval.require_pins()
    found = approval.world.lookup(args.positional[0])
    backend = None if found is None else found["backend"]
    if fault is not None and fault.get("stage", "call") == "read":
        apply_fault(run, fault, backend, json_mode, landing=None)
    approval.read()
    approval.render()
    entry = snapshot(run.state_dir, scenario)["keys"].get(approval.slot)
    approval.precheck(entry)
    hint = entry is not None
    call_fault = fault if fault is not None and fault.get("stage", "call") == "call" else None
    if approval.dry_run and call_fault is not None:
        apply_fault(run, call_fault, backend, json_mode, landing=None)
    expect = args.get("--expect-plan")
    if expect is not None and expect != approval.plan_hash:
        raise refused(
            "plan_changed",
            "the plan changed since it was previewed",
            {"plan_sha256": approval.plan_hash},
        )
    if approval.dry_run:
        doc = approval.result(None, hint, True)
        fakecommon.write_text(sys.stdout, dumps(doc) + "\n") if json_mode else None
        return 0
    if "--yes" not in args.flags:
        if ctx.interactive:
            raise RuntimeError("the interactive confirmation dialog is not modeled")
        raise Fail(
            "confirmation_required",
            "confirmation required: run on a terminal to answer, or pass --yes",
        )
    install_write_signals(json_mode)
    if call_fault is not None:
        box: dict[str, Any] = {}

        def land() -> None:
            with posted_state(run, scenario) as state:
                try:
                    box["wrote"] = approval.write(state, tolerate=True)
                except Fail:
                    pass

        def outcome() -> dict[str, Any]:
            return approval.result(box["wrote"], None, False) if "wrote" in box else {}

        apply_fault(run, call_fault, backend, json_mode, landing=land, outcome=outcome)
    with posted_state(run, scenario) as state:
        wrote = approval.write(state)
    doc = approval.result(wrote, None, False)
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(doc) + "\n")
    return 0


def install_write_signals(json_mode: bool) -> None:
    """A signal during the write: forgectl is signalled, its result is unknown (exit 12)."""

    def handler(signum: int, _frame: object) -> None:
        err = Fail(
            "outcome_unknown",
            f"interrupted by signal {signum} during the write; whether it posted is unknown",
        )
        if json_mode:
            fakecommon.write_text(sys.stdout, dumps(err.envelope()) + "\n")
        fakecommon.write_text(sys.stderr, f"{PROG}: {err.message}\n")
        os._exit(12)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handler)


def apply_fault(
    run: fakecommon.FakeRun,
    fault: dict[str, Any],
    backend: str | None,
    json_mode: bool,
    landing: Callable[[], None] | None,
    outcome: Callable[[], dict[str, Any]] | None = None,
) -> None:
    """Do what the fault says: sleep, land, then hang, answer raw or raise its error."""
    apply_pre(fault)
    lands = fault.get("lands")
    if "error" in fault and lands is None:
        lands = lands_by_default(fault["error"], backend)
    if landing is not None and lands:
        landing()
    if fault.get("hang"):
        run.hang()
    if "raw" in fault:
        code = fakecommon.run_raw(fault["raw"])
        sys.stdout.flush()
        os._exit(code)
    if "error" in fault:
        raise fail_from(fault["error"], backend, outcome)


def record_stdin(run: fakecommon.FakeRun, text: str) -> None:
    """Add the stdin text to this call's line of the record. FakeRun.record writes one line per
    call and has no second write, so the line is rewritten in place under the record's own lock
    (the other fakes record once, after EOF)."""
    with run._locked():  # noqa: SLF001 - the shared record lock; fakecommon is not edited here
        lines = run.previous_calls()
        fd = os.open(run.calls_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            for line in lines:
                if line["seq"] == run.seq:
                    line["stdin"] = text
                f.write(json.dumps(line, ensure_ascii=True) + "\n")
        os.replace(run.calls_path + ".tmp", run.calls_path)


def main(argv: list[str]) -> int:
    state_dir, rest = argv[0], argv[1:]
    run = fakecommon.FakeRun(PROG, state_dir, rest)
    scenario = run.scenario
    validate_scenario(scenario)
    json_mode, quiet, verbose = (
        wants_json(rest),
        has_flag(rest, "--quiet"),
        has_flag(rest, "--verbose"),
    )
    args: Args | None = None
    recorded = False

    def record(stdin: str | None = None, **facts: Any) -> None:
        nonlocal recorded
        if not recorded:
            recorded = True
            run.record(stdin=stdin, **facts)

    try:
        if len(rest) > MAX_ARGV_TOKENS:
            raise usage(f"too many arguments (at most {MAX_ARGV_TOKENS})")
        if dash_dash_before_command(rest):
            raise usage("'--' is not allowed before the command")
        if leading_dash_pr(rest):
            raise usage("invalid PR (a PR argument must not start with '-')", "invalid_pr")
        args = parse(rest)
        json_mode = "--json" in args.flags
        quiet, verbose = "--quiet" in args.flags, "--verbose" in args.flags
        if args.version:
            record(command="--version", mode="version")
            fault = run.matching_fault(command="--version", mode="version")
            if fault is not None:
                apply_pre(fault)
                if "raw" in fault:
                    return fakecommon.run_raw(fault["raw"])
                if fault.get("hang"):
                    run.hang()
                if "error" in fault:
                    raise fail_from(fault["error"], None)
            fakecommon.write_text(
                sys.stdout, f"{PROG} {scenario.get('version', DEFAULT_VERSION)}\n"
            )
            return 0
        if args.help:
            record(command=args.command, mode="help")
            fakecommon.write_text(sys.stdout, help_text(args.command))
            return 0
        assert args.command is not None
        ctx = validate_args(args, scenario.get("me_name", "reviewer"))
        pr_text = host_text = None
        if args.command in COMMANDS_WITH_PR or args.command == "draft new":
            try:
                pr_text = canonical_pr(args.positional[0])
                host_text = pr_text.partition("/")[0]
            except Fail:
                pr_text = args.positional[0]
        mode = {
            "review": "dry_run" if "--dry-run" in args.flags else "write",
            "approve": "dry_run" if "--dry-run" in args.flags else "write",
            "draft check": "check",
        }.get(args.command, "write")
        # The call is recorded before stdin is read, so a caller that holds the pipe open never
        # leaves it unrecorded; the text is added to the record at EOF (record_stdin). The read
        # happens only for ``-`` and is bounded.
        record(command=args.command, pr=pr_text, host=host_text, mode=mode)
        stdin_bytes: bytes | None = None
        if reads_stdin(args):
            stdin_bytes = run.read_stdin(MAX_DRAFT_BYTES + 1)
            record_stdin(run, run.stdin_seen or "")
        if args.command not in ("review", "approve", "draft check"):
            fakecommon.write_text(
                sys.stderr, f"fake pr-comment: not modeled: command {args.command}\n"
            )
            return NOT_MODELED
        fault = run.matching_fault(command=args.command, pr=pr_text, host=host_text, mode=mode)
        if args.command == "draft check":
            return run_check(run, args, json_mode, quiet, stdin_bytes, fault)
        if args.command == "approve":
            return run_approve(run, args, ctx, scenario, fault, json_mode, stdin_bytes)
        raw = read_draft_bytes(args.get("--draft-file"), stdin_bytes)
        return run_review(run, args, ctx, scenario, raw, fault, json_mode)
    except Fail as err:
        if not recorded:
            record(command=None if args is None else args.command)
        return emit_fail(err, json_mode, quiet, verbose)


def entry() -> NoReturn:
    try:
        code = main(sys.argv[1:])
    except Exception as exc:  # noqa: BLE001 - everything that is not a pr-comment error
        fakecommon.write_text(
            sys.stderr, f"fake pr-comment: harness error: {type(exc).__name__}: {exc}\n"
        )
        sys.exit(NOT_MODELED)
    sys.stdout.flush()
    sys.exit(code)


if __name__ == "__main__":
    entry()
