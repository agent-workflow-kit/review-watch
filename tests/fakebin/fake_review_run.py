"""Fake review-run: the commands review-watch uses, faithful to review-run's contract.

Pinned to review-run v0.33.6 (see ``tests/schemas/review-run/README.md``). Run by the shim that
``tests/faketools.py`` generates: ``python -I fake_review_run.py <state_dir> <argv...>``. Stdlib
only; never starts a session, reads the network or touches anything outside ``<state_dir>`` (and
the ``--prompt-file`` it is given).

Modeled: ``--version``, ``run``, ``resume``, ``list``, ``show`` (also ``--draft``), ``cancel``, the
global flags, the argument grammar (PR shape, labels, actor, decision ids, durations, run id
prefixes), the error envelope, exit codes, the run object, the outcome-to-exit mapping and signal
behavior: ``run``, ``resume`` and ``wait`` end 130 (SIGINT, SIGHUP) or 143 (SIGTERM) with no
output, and a blocked ``run`` or ``resume`` first leaves its run ``failed``/``canceled``; every
other command dies with ``128 + N``. ``run`` and ``resume`` without ``--no-wait`` would block
until the review ends, so they block (a hang, bounded) unless a fault answers. ``wait``,
``reconcile``, ``prune``, ``cron``, ``export`` and ``run --dry-run`` accept their real flags and
exit 99 with a line on stderr (a test bug, never a review-run exit code). ``--help`` prints a short
help. A harness error (a bad scenario, a bug in the fake) prints ``fake review-run: harness
error: ...`` and exits 99. The scenario format is documented in ``tests/fakes_review_run.py``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakecommon  # noqa: E402

PROG = "review-run"
DEFAULT_VERSION = "0.33.6"
DEFAULT_NOW = "2026-10-02T12:00:00.000Z"
NOT_MODELED = 99
BLOCKS = -1  # internal: the command would block (never an exit code)
SHA = "a" * 40
PR = "github.com/acme/widgets#7"
T0 = "2026-01-01T12:00:01.000Z"
B32 = "abcdefghijklmnopqrstuvwxyz234567"

# interface.md "Exit codes" / "Reasons": envelope code -> exit; checked against the pinned
# defs.json by the fidelity test.
ERROR_EXIT: dict[str, int] = {
    "usage": 2, "config_invalid": 2, "not_found": 10, "ambiguous": 21, "vetoed": 11,
    "escalated": 13, "refused": 20, "failed": 12, "unavailable": 23, "internal": 1,
}  # fmt: skip
# a failed run's reason -> the exit code it ends with
EXIT_BY_REASON: dict[str, int] = {
    "prefetch_failed": 12, "stale_head": 12, "too_large": 12, "launch_failed": 12,
    "canceled": 143, "session_failed": 18, "unreported": 14, "killed": 15, "timeout": 16,
    "lost": 17, "runner_lost": 12, "agent_gone": 12, "expired": 12, "implicit_done": 22,
    "artifact_missing": 22, "artifact_mismatch": 22, "skill_missing": 22,
    "artifact_invalid": 22, "internal": 12,
}  # fmt: skip
RETRYABLE_REASONS = frozenset({"stale_head", "runner_lost"})
STATES = ("running", "done", "escalated", "failed")
RESERVED_LABEL_KEYS = frozenset({"owner", "run", "pr", "repo", "agent", "kind"})
MAX_LABELS = 60
MAX_DECISION_IDS = 32
MAX_ANSWER_BYTES = 64 * 1024
MIN_PREFIX = 4
MAX_PR_ARG = 2048

_PR_ARG = re.compile(r"https://[!-~]+|[!-~]+/[!-~]+#[1-9][0-9]{0,9}")
_GH_URL = re.compile(r"https://([^/]+)/(.+?)/pull/([1-9][0-9]{0,9})(?:[/?#].*)?")
_GL_URL = re.compile(r"https://([^/]+)/(.+?)(?:/-)?/merge_requests/([1-9][0-9]{0,9})(?:[/?#].*)?")
_ACTOR = re.compile(r"(?:human|auto):[A-Za-z0-9._@-]{1,64}", re.ASCII)
_DECISION_ID = re.compile(r"[A-Za-z0-9._:@/-]{1,128}", re.ASCII)
_HOOK = re.compile(r"[A-Za-z0-9_-]+=.+", re.ASCII | re.DOTALL)
_LABEL_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}", re.ASCII)
_LABEL_VALUE = re.compile(r"[A-Za-z0-9._:/#@+=,-]{0,256}", re.ASCII)
_DURATION = re.compile(r"(0|[0-9]+)(ms|s|m|h|d)?", re.ASCII)
_RFC3339 = re.compile(  # durations.py: an upper-case T and Z, one to nine fraction digits
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})",
    re.ASCII,
)
_SKILL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)  # defs.json skill
_PR_CANONICAL = re.compile(  # defs.json pr
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
    r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}",
    re.ASCII,
)
MAX_DURATION_MS = 100 * 365 * 86_400_000
MAX_DURATION_DIGITS = 15
MAX_LIST_LABEL = 330
_RUN_ID = re.compile(r"rr-[a-z2-7]{8}")
_UNIT_MS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
INSTALL_FROM = "uv tool install git+https://github.com/agent-workflow-kit/"
HELP_COMMANDS = ("run", "resume", "wait", "list", "show", "reconcile", "prune", "cancel", "cron",
                 "export")  # fmt: skip


class Fail(Exception):
    """A review-run error: the envelope on stdout (``--json``), a line on stderr, an exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
        tool: str | None = None,
        lower_code: str | None = None,
        hook: str | None = None,
        decision_ids: list[str] | None = None,
        human_detail: str | None = None,
    ) -> None:
        super().__init__(message)
        if code not in ERROR_EXIT:
            raise ValueError(f"unknown error code {code!r}")
        self.code, self.message, self.reason, self.details = code, message, reason, details
        self.tool, self.lower_code, self.hook = tool, lower_code, hook
        self.decision_ids, self.human_detail = decision_ids, human_detail

    @property
    def exit_code(self) -> int:
        return ERROR_EXIT[self.code]

    def envelope(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        for key in ("reason", "details", "tool", "lower_code", "hook", "decision_ids"):
            value = getattr(self, key)
            if value is not None:
                error[key] = value
        if self.code in ("vetoed", "escalated"):
            error.setdefault("hook", None)
        return {"error": error}

    def human(self) -> str:
        return f"{PROG}: {self.code}: {' '.join((self.human_detail or self.message).split())}"


def usage(detail: str, message: str = "invalid arguments", **fields: Any) -> Fail:
    return Fail("usage", message, human_detail=detail, **fields)


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=True) + "\n"


# --- the run object ----------------------------------------------------------------------


def run_id_for(n: int) -> str:
    """The n-th run id the fake allocates (0 to 1023): ``rr-aaaaaa`` plus two base32 digits."""
    return f"rr-aaaaaa{B32[n // 32 % 32]}{B32[n % 32]}"


def timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.upper().replace("Z", "+00:00"))


def build_run(
    run_id: str = "rr-aaaaaaaa",
    *,
    pr: str = PR,
    state: str = "running",
    phase: str | None = None,
    reason: str | None = None,
    exit_code: int | None = None,
    labels: list[str] | tuple[str, ...] = (),
    previous_run: str | None = None,
    head_sha: str = SHA,
    mode: str = "headless",
    skill: str = "review-run:review-pr",
    created_at: str = T0,
    agent: bool | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A run object (``schemas/cli/run.json``) with the defaults review-run's goldens use.

    ``state`` and ``reason`` decide the rest: ``running`` is in ``phase`` (default ``session``,
    with an agent from ``session`` on), ``done`` has its stored artifact and summary,
    ``escalated`` (``needs_input`` or ``blocked``) keeps its agent, ``failed`` carries its
    ``reason``'s exit code and a ``failure``. ``agent`` forces the agent ids on or off. Any other
    keyword replaces that field of the object; a ``failure`` dict replaces keys of the default.
    """
    if state not in STATES:
        raise ValueError(f"unknown run state {state!r}")
    suffix = run_id[3:]
    if state == "running":
        phase = phase or "session"
        has_agent = phase in ("session", "finalize") if agent is None else agent
    elif state == "failed":
        if reason not in EXIT_BY_REASON:
            raise ValueError(f"a failed run needs a known reason, not {reason!r}")
        phase, has_agent = None, bool(agent)
    elif state == "escalated":
        reason = reason or "needs_input"
        if reason not in ("needs_input", "blocked"):
            raise ValueError(f"an escalated run's reason is needs_input or blocked: {reason!r}")
        phase, has_agent = None, agent is None or agent
    else:
        reason, phase, has_agent = None, None, agent is None or agent
    if state in ("running", "done"):
        reason = None if state == "done" else reason
    code: int | None
    if exit_code is not None:
        code = exit_code
    elif state == "running":
        code = None
    elif state == "done":
        code = 0
    elif state == "escalated":
        code = 13
    else:
        code = EXIT_BY_REASON[str(reason)]
    obj: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "pr": pr,
        "repo": pr.rpartition("#")[0],
        "state": state,
        "phase": phase,
        "reason": reason,
        "exit_code": code,
        "mode": mode,
        "skill": skill,
        "labels": list(labels),
        "previous_run": previous_run,
        "agent_id": f"ag-{suffix}" if has_agent else None,
        "csession_id": f"cs-{suffix}" if has_agent else None,
        "draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV" if state == "done" else None,
        "anchor": (
            {"head_sha": head_sha, "base_ref": "main", "base_sha": "e" * 40, "merge_base_sha": None}
            if state == "done"
            else None
        ),
        "head_sha": head_sha,
        "created_at": created_at,
        "updated_at": created_at,  # recomputed below, once the overrides are in
        "escalated_at": created_at if state == "escalated" else None,
        "cancel_requested_at": created_at if reason == "canceled" else None,
        "finished_at": created_at if state in ("done", "failed") else None,
        "artifact": (
            {
                "path": f"/state/runs/{run_id}/review.json",
                "sha256": "c" * 64,
                "size": 1234,
                "original_sha256": "d" * 64,
            }
            if state == "done"
            else None
        ),
        "summary": (
            {
                "verdict": "comment",
                "severity_counts": {
                    "blocker": 0, "major": 1, "minor": 2, "nit": 0, "info": 0, "unspecified": 0,
                },
                "risk": "medium",
                "coverage_status": "full",
                "code_run_status": "skipped",
                "code_run_reason": "sandbox_unavailable",
                "skipped_files": 0,
                "normalized_count": 1,
                "head_moved": False,
            }
            if state == "done"
            else None
        ),
        "failure": (
            {
                "tool": None,
                "lower_code": None,
                "lower_reason": None,
                "retryable": reason in RETRYABLE_REASONS,
                "retry_after_s": None,
                "errors": [],
            }
            if state == "failed"
            else None
        ),
        "warnings": [],
        "teardown": ("done" if state == "done" or (state == "failed" and has_agent) else None),
    }  # fmt: skip
    failure = overrides.pop("failure", None)
    if isinstance(failure, dict) and obj["failure"] is not None:
        obj["failure"].update(failure)
    elif "failure" in overrides or failure is not None:
        obj["failure"] = failure
    unknown = set(overrides) - set(obj)
    if unknown:
        raise ValueError(f"unknown run fields {sorted(unknown)}")
    obj.update(overrides)
    if "updated_at" not in overrides:
        obj["updated_at"] = _updated_at(obj)
    return obj


def _updated_at(obj: dict[str, Any]) -> str:
    """When the stored row last changed (``defs.json`` run.updated_at): ``created_at`` for a run
    still running, else strictly later than every other stamp: one write after the run ended or
    escalated, two for a cancel (the request, then the end), as review-run's goldens show."""
    stamps = [obj[k] for k in ("created_at", "escalated_at", "cancel_requested_at", "finished_at")]
    moments = []
    for text in stamps:  # a scenario may carry a deliberately odd stamp (naive, unparseable)
        try:
            moment = parse_ts(text) if text else None
        except ValueError:
            continue
        if moment is not None and moment.tzinfo is not None:
            moments.append(moment)
    if not moments:
        return str(obj["created_at"])
    latest = max(moments)
    if obj["state"] == "running":
        return timestamp(latest)
    return timestamp(latest + timedelta(milliseconds=2 if obj["reason"] == "canceled" else 1))


def _line(label: str, value: object) -> str:
    return f"{label}: {'' if value is None else value}"


def human_run(obj: dict[str, Any]) -> str:
    head = obj["state"] + (f" ({obj['reason']})" if obj["reason"] else "")
    lines = [f"run {obj['run_id']}: {head}"]
    if obj["phase"]:
        lines.append(_line("phase", obj["phase"]))
    if obj["exit_code"] is not None:
        lines.append(_line("exit code", obj["exit_code"]))
    for key in ("pr", "repo", "mode", "skill", "head_sha", "agent_id", "created_at"):
        lines.append(_line(key.replace("_", " "), obj[key]))
    for key in ("escalated_at", "cancel_requested_at", "finished_at", "previous_run"):
        if obj[key]:
            lines.append(_line(key.replace("_", " "), obj[key]))
    for label in obj["labels"]:
        lines.append(_line("label", label))
    if obj["anchor"]:
        lines.append(_line("anchor head", obj["anchor"]["head_sha"]))
        lines.append(_line("base ref", obj["anchor"]["base_ref"]))
    if obj["artifact"]:
        lines.append(_line("artifact", obj["artifact"]["path"]))
    summary = obj["summary"]
    if summary:
        counts = ", ".join(f"{k} {v}" for k, v in summary["severity_counts"].items() if v)
        lines += [
            _line("verdict", summary["verdict"]),
            _line("risk", summary["risk"]),
            _line("coverage", summary["coverage_status"]),
            _line("code run", summary["code_run_status"]),
            _line("findings", counts or "none"),
        ]
    failure = obj["failure"]
    if failure:
        if failure["tool"]:
            lines.append(_line("failed tool", failure["tool"]))
        if failure["lower_code"]:
            lines.append(_line("lower code", failure["lower_code"]))
        lines.append(_line("retryable", "yes" if failure["retryable"] else "no"))
        for err in failure["errors"]:
            lines.append(_line("error", f"{err['pointer']} {err['kind']}"))
    if obj["warnings"]:
        lines.append(_line("warnings", " ".join(obj["warnings"])))
    return "\n".join(lines) + "\n"


def render_run(
    obj: dict[str, Any], *, command: str, as_json: bool, no_wait: bool = False
) -> tuple[str, int]:
    """What ``run``, ``resume`` and ``show`` print and exit with for a run object (outcome.py)."""
    text = dumps(obj) if as_json else None
    if command == "show":
        return text or human_run(obj), 0
    if obj["state"] == "running":
        if not no_wait:
            raise Fail("internal", "the run is still running")
        return text or f"{obj['run_id']}\n", 0
    return text or human_run(obj), int(obj["exit_code"])


# --- parsing -----------------------------------------------------------------------------

GLOBAL_FLAGS = ("--json", "--verbose", "--quiet")
GLOBAL_VALUES = ("--config",)
_AUDIT = ("--actor", "--decision-id")
COMMAND_FLAGS: dict[str, tuple[str, ...]] = {
    "run": ("--no-wait", "--override-escalation", "--dry-run"),
    "resume": ("--no-wait",),
    "list": ("--read-only",),  # accepted by the parser, then refused as not modeled
    "show": ("--no-refresh", "--draft"),
    "cancel": ("--dry-run",),
    "reconcile": ("--dry-run",),
    "prune": ("--dry-run",),
    "cron": ("--dry-run",),
    "export": ("--log",),
}
COMMAND_VALUES: dict[str, tuple[str, ...]] = {
    "run": ("--skill", "--mode", "--label", "--previous", "--model", "--timeout", "--hook",
            *_AUDIT),
    "resume": ("--prompt-file", "--hook", *_AUDIT),
    "wait": ("--timeout",),
    "list": ("--state", "--pr", "--repo", "--label", "--head", "--since", "--limit", "--cursor"),
    "cancel": _AUDIT,
    "prune": ("--older-than",),
    "export": ("--since",),
}  # fmt: skip
REPEATABLE = ("--label", "--hook", "--decision-id", "--state")
COMMANDS = ("run", "resume", "wait", "list", "show", "reconcile", "prune", "cancel", "cron",
            "export")  # fmt: skip
MODELED = ("run", "resume", "list", "show", "cancel")


class Args:
    def __init__(self) -> None:
        self.command: str | None = None
        self.json = False
        self.flags: set[str] = set()
        self.values: dict[str, str] = {}
        self.multi: dict[str, list[str]] = {}
        self.positional: list[str] = []
        self.version = False
        self.help = False


def parse(argv: list[str]) -> Args:
    """argparse's surface: exact option names (no abbreviations), a switch given twice is
    accepted, a value option given twice keeps the last (``--label``, ``--hook``,
    ``--decision-id`` and ``--state`` repeat), values as ``--opt v`` or ``--opt=v``."""
    args = Args()
    i = 0
    while i < len(argv):
        tok = argv[i]
        i += 1
        if tok == "--":
            args.positional.extend(argv[i:])
            break
        if tok in ("--help", "-h"):
            args.help = True
            return args
        if tok.startswith("--"):
            name, eq, inline = tok.partition("=")
            flags = GLOBAL_FLAGS + COMMAND_FLAGS.get(args.command or "", ())
            values = GLOBAL_VALUES + COMMAND_VALUES.get(args.command or "", ())
            if name == "--version" and args.command is None and not eq:
                args.version = True
                return args
            if name in flags:
                if eq:
                    raise usage(f"argument {name}: ignored explicit argument")
                args.flags.add(name)
            elif name in values:
                if eq:
                    value = inline
                elif i < len(argv) and not fakecommon.option_like(argv[i]):
                    value = argv[i]
                    i += 1
                else:
                    raise usage(f"argument {name}: expected one argument")
                args.values[name] = value
                if name in REPEATABLE:
                    args.multi.setdefault(name, []).append(value)
            else:
                raise usage(f"unrecognized arguments: {name}")
        elif fakecommon.option_like(tok):
            raise usage("unrecognized arguments")
        elif args.command is None:
            if tok not in COMMANDS:
                raise usage("invalid choice for <command>")
            args.command = tok
        else:
            args.positional.append(tok)
    if args.command is None:
        raise usage("a command is required")
    args.json = "--json" in args.flags
    if args.command == "cron":
        if not args.positional:
            raise usage("the following arguments are required: action")
        if args.positional[0] not in ("install", "uninstall"):
            raise usage("argument action: invalid choice (choose from install, uninstall)")
    needs_run = args.command in ("resume", "wait", "show", "cancel")
    if (needs_run or args.command == "run") and not args.positional:
        raise usage("the following arguments are required")
    if args.command == "resume" and "--prompt-file" not in args.values:
        raise usage("the following arguments are required: --prompt-file")
    limit = 1 if args.command in ("run", "resume", "wait", "show", "cancel", "cron") else 0
    if len(args.positional) > limit:
        raise usage("unrecognized arguments")
    check_values(args)
    return args


def check_values(args: Args) -> None:
    v = args.values
    if "--mode" in v and v["--mode"] not in ("headless", "interactive"):
        raise usage("argument --mode: invalid choice")
    if "--timeout" in v and not duration_ms(v["--timeout"], positive=True, quiet=True):
        raise usage("argument --timeout: not a valid duration greater than 0")
    if "--skill" in v and not _SKILL.fullmatch(v["--skill"]):
        raise usage("argument --skill: not a valid skill name")
    if "--since" in v and since_of(v["--since"], parse_ts(DEFAULT_NOW)) is None:
        raise usage("argument --since: not a valid duration or RFC 3339 timestamp")
    for item in args.multi.get("--label", ()) if args.command == "list" else ():
        if not item or len(item) > MAX_LIST_LABEL or "\x00" in item:
            raise usage("argument --label: not a valid label filter")
    if "--actor" in v and not _ACTOR.fullmatch(v["--actor"]):
        raise usage("argument --actor: not a valid actor")
    for item in args.multi.get("--decision-id", ()):
        if not _DECISION_ID.fullmatch(item):
            raise usage("argument --decision-id: not a valid decision id")
    for item in args.multi.get("--hook", ()):
        if not _HOOK.fullmatch(item):
            raise usage("argument --hook: not a valid NAME=CMD hook")
    for item in args.multi.get("--state", ()):
        if item not in STATES:
            raise usage("argument --state: invalid choice")
    if "--limit" in v and not re.fullmatch(r"[1-9][0-9]{0,8}", v["--limit"], re.ASCII):
        raise usage("argument --limit: not a positive integer")
    if "--cursor" in v and not _cursor_key(v["--cursor"]):
        raise usage("argument --cursor: not a valid cursor")
    if len(args.multi.get("--decision-id", ())) > MAX_DECISION_IDS:
        raise Fail("usage", "too many decision ids", details={"max": MAX_DECISION_IDS})


_CURSOR = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z),(rr-[a-z2-7]{8})",
    re.ASCII,
)
MAX_LIST_LIMIT = 1_000_000


def _cursor_key(text: str) -> tuple[str, str] | None:
    """``--cursor`` as ``(created_at, run id)``: exactly ``<created_at>,<run id>``, a real time."""
    match = _CURSOR.fullmatch(text) if len(text) <= 64 else None
    if match is None:
        return None
    try:
        datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return None
    return match.group(1), match.group(2)


def duration_ms(text: str, *, positive: bool = False, quiet: bool = False) -> int:
    """durations.py: ``0`` or digits and a unit (``05s`` is fine), at most 15 significant digits
    and 100 years; ``positive`` refuses zero. Returns the milliseconds, or 0 with ``quiet`` for
    text that is not valid (a valid positive duration is never 0)."""
    match = _DURATION.fullmatch(text)
    if match is None or (match.group(2) is None and text != "0"):
        return _bad_duration(quiet)
    digits = match.group(1)
    if len(digits.lstrip("0")) > MAX_DURATION_DIGITS:
        return _bad_duration(quiet)
    millis = int(digits) * _UNIT_MS[match.group(2) or "s"]
    if millis > MAX_DURATION_MS or (positive and millis == 0):
        return _bad_duration(quiet)
    return millis


def _bad_duration(quiet: bool) -> int:
    if quiet:
        return 0
    raise usage("not a valid duration")


def since_of(text: str, now: datetime) -> datetime | None:
    """``--since`` as an instant: an RFC 3339 timestamp or an age back from ``now``; ``None`` for
    anything else."""
    if _RFC3339.fullmatch(text):
        try:
            return datetime.fromisoformat(text).astimezone(UTC)
        except (ValueError, OverflowError):
            return None
    match = _DURATION.fullmatch(text)
    if match is None or (match.group(2) is None and text != "0"):
        return None
    if len(match.group(1).lstrip("0")) > MAX_DURATION_DIGITS:
        return None
    millis = int(match.group(1)) * _UNIT_MS[match.group(2) or "s"]
    if millis > MAX_DURATION_MS:
        return None
    return now - timedelta(milliseconds=millis)


# --- the world: runs, drafts, ids ---------------------------------------------------------


class World:
    def __init__(self, scenario: dict[str, Any], state: dict[str, Any]) -> None:
        self.scenario = scenario
        self.state = state
        self.now = parse_ts(scenario.get("now", DEFAULT_NOW))

    def runs(self) -> dict[str, dict[str, Any]]:
        """Seeds, then runs the fake created, then the changes it made, then the scenario's
        overlay (a test's late edit of any run)."""
        found: dict[str, dict[str, Any]] = {}
        for r in self.scenario.get("runs", ()):
            found[r["run_id"]] = r
        for r in self.state.get("created", ()):
            found[r["run_id"]] = r
        for rid, r in self.state.get("changes", {}).items():
            found[rid] = r
        for rid, patch in self.scenario.get("overlay", {}).items():
            if rid in found:
                found[rid] = {**found[rid], **patch}
        return found

    def resolve(self, ref: str) -> dict[str, Any]:
        body = ref[3:] if ref.startswith("rr-") else ref
        if not re.fullmatch(r"[a-z2-7]*", body, re.ASCII) or len(body) > 8:
            raise Fail("usage", "not a run id or run id prefix")
        if len(body) < MIN_PREFIX:
            raise Fail(
                "usage",
                f"a run id prefix needs at least {MIN_PREFIX} characters",
                details={"min": MIN_PREFIX},
            )
        runs = self.runs()
        matches = sorted(rid for rid in runs if rid[3:].startswith(body))
        if not matches:
            raise Fail("not_found", "no such run")
        if len(matches) > 1:
            raise Fail(
                "ambiguous",
                "the run id prefix matches several runs",
                details={"matches": matches[:20], "truncated": len(matches) > 20},
            )
        return runs[matches[0]]

    def next_id(self) -> str:
        taken = set(self.runs())
        n = int(self.state.get("next", 1))
        while run_id_for(n) in taken:
            n += 1
        self.state["next"] = n + 1
        return run_id_for(n)

    def clock(self) -> str:
        n = len(self.state.get("created", ()))
        return timestamp(self.now + timedelta(seconds=n))

    def store(self, obj: dict[str, Any]) -> None:
        rid = obj["run_id"]
        if any(r["run_id"] == rid for r in self.state.get("created", ())):
            self.state["created"] = [
                obj if r["run_id"] == rid else r for r in self.state["created"]
            ]
        else:
            self.state.setdefault("changes", {})[rid] = obj


def canonical_pr(arg: str) -> str:
    """The PR as forgectl names it: ``host/project#N`` with the host in lower case (the pinned
    ``pr`` pattern). An argument forgectl would refuse is ``usage`` with ``lower_code``."""
    found = arg
    if arg.startswith("https://"):
        for pattern in (_GH_URL, _GL_URL):
            m = pattern.fullmatch(arg)
            if m:
                found = f"{m.group(1)}/{m.group(2)}#{m.group(3)}"
                break
    host, sep, rest = found.partition("/")
    found = f"{host.lower()}{sep}{rest}"
    if not _PR_CANONICAL.fullmatch(found):
        raise Fail(
            "usage",
            "forgectl rejected the pull request argument (invalid_pr)",
            tool="forgectl",
            lower_code="invalid_pr",
        )
    return found


def check_pr_argument(arg: str) -> str:
    if (
        not arg.isascii()
        or len(arg) > MAX_PR_ARG
        or arg.startswith("-")
        or not _PR_ARG.fullmatch(arg)
    ):
        raise Fail("usage", "the pull request argument has an invalid shape")
    return arg


def check_labels(labels: list[str]) -> None:
    if len(labels) > MAX_LABELS:
        raise Fail(
            "usage", "too many labels", reason="too_many_labels", details={"max": MAX_LABELS}
        )
    for label in labels:
        key, sep, value = label.partition("=")
        if not sep or not _LABEL_KEY.fullmatch(key) or not _LABEL_VALUE.fullmatch(value):
            raise Fail("usage", "a label is not key=value in the label grammar")
        if key in RESERVED_LABEL_KEYS:
            raise Fail("usage", "a label uses a reserved key", reason="label_reserved")


def stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def check_override(args: Args) -> None:
    if "--override-escalation" not in args.flags:
        return
    actor = args.values.get("--actor")
    human = actor.startswith("human:") if actor else stdin_is_tty()
    if not human:
        raise Fail("usage", "--override-escalation needs a human actor")


# --- commands ----------------------------------------------------------------------------


def fail_from(spec: dict[str, Any]) -> Fail:
    known = {"code", "message", "reason", "details", "tool", "lower_code", "hook", "decision_ids"}
    extra = set(spec) - known
    if extra:
        raise ValueError(f"unknown error fields {sorted(extra)}")
    if spec["code"] == "refused" and not spec.get("reason"):
        raise ValueError("a refused error needs a reason")
    return Fail(
        spec["code"],
        spec.get("message", "closed message"),
        reason=spec.get("reason"),
        details=spec.get("details"),
        tool=spec.get("tool"),
        lower_code=spec.get("lower_code"),
        hook=spec.get("hook"),
        decision_ids=spec.get("decision_ids"),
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


def launched(world: World, args: Args, previous: str | None) -> dict[str, Any]:
    return {
        "run_id": world.next_id(),
        "pr": canonical_pr(args.positional[0]),
        "labels": args.multi.get("--label", []),
        "previous_run": previous,
        "mode": args.values.get("--mode", "headless"),
        "skill": args.values.get("--skill", "review-run:review-pr"),
        "created_at": world.clock(),
    }


def finish_run(
    obj: dict[str, Any], args: Args, command: str, fault: dict[str, Any] | None
) -> tuple[str, int]:
    no_wait = "--no-wait" in args.flags
    if fault is None and not no_wait:
        return obj["run_id"], BLOCKS  # the run exists; the command would wait for it to end
    return render_run(obj, command=command, as_json=args.json, no_wait=no_wait)


def cmd_run(world: World, args: Args, fault: dict[str, Any] | None) -> tuple[str, int]:
    previous = None
    if "--previous" in args.values:
        prev = world.resolve(args.values["--previous"])
        if prev["state"] != "done":
            raise Fail(
                "usage",
                "the previous run is not done",
                reason="previous_not_done",
                details={"state": prev["state"]},
            )
        previous = prev["run_id"]
    kwargs = launched(world, args, previous)
    if previous is not None and world.runs()[previous]["pr"] != kwargs["pr"]:
        raise Fail(
            "usage", "the previous run is of another pull request", reason="previous_mismatch"
        )
    if len(kwargs["pr"]) > 256:
        raise Fail("usage", "the pr label value is too long", reason="pr_too_long")
    if fault is not None and "run" in fault:
        kwargs.update(fault["run"])
    obj = build_run(**kwargs)
    world.state.setdefault("created", []).append(obj)
    return finish_run(obj, args, "run", fault)


def read_answer(args: Args, run: fakecommon.FakeRun) -> str:
    """The ``--prompt-file`` text (from stdin for ``-``, which the call record keeps even when the
    answer is refused). Unreadable or not a regular file, empty (only whitespace, control and
    format characters) or above the cap is a usage error. At most twice the cap is read."""
    path = args.values["--prompt-file"]
    size = 2 * MAX_ANSWER_BYTES + 1
    try:
        if path == "-":
            data = run.read_stdin(size)
        else:
            if not os.path.isfile(path):
                raise OSError
            with open(path, "rb") as f:
                data = f.read(size)
    except OSError:
        raise Fail("usage", "the prompt file cannot be read") from None
    text = data.decode("utf-8", "replace")
    if all(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text):
        raise Fail("usage", "the answer is empty")
    if len(data) > MAX_ANSWER_BYTES:
        raise Fail(
            "usage",
            "the answer is above limits.max_answer_bytes",
            details={"max": MAX_ANSWER_BYTES},
        )
    return text


def after_every_stamp(obj: dict[str, Any], *extra: str) -> str:
    """One millisecond past the latest stamp of the row (updated_at included): the real
    ``updated_at`` strictly increases with every write to the row."""
    moments = []
    for key in ("created_at", "escalated_at", "cancel_requested_at", "finished_at", "updated_at"):
        try:
            text = obj.get(key)
            moment = parse_ts(text) if text else None
        except ValueError:
            continue
        if moment is not None and moment.tzinfo is not None:
            moments.append(moment)
    for text in extra:
        moments.append(parse_ts(text))
    return timestamp(max(moments) + timedelta(milliseconds=1))


def cmd_resume(
    world: World, args: Args, fault: dict[str, Any] | None, target: dict[str, Any]
) -> tuple[str, int]:
    if target["state"] != "escalated" and not (fault and "run" in fault):
        raise Fail(
            "refused",
            "the run is not escalated",
            reason="not_escalated",
            details={"state": target["state"]},
        )
    changes: dict[str, Any] = {"state": "running", "phase": "session"}
    if fault is not None and "run" in fault:
        changes = dict(fault["run"])
    obj = {k: v for k, v in target.items() if k not in ("schema_version",)}
    fields = {
        k: obj[k]
        for k in ("run_id", "pr", "labels", "previous_run", "head_sha", "mode", "skill",
                  "created_at")
    }  # fmt: skip
    changes.setdefault("updated_at", after_every_stamp(target))
    rebuilt = build_run(**{**fields, "agent": True, **changes})
    world.store(rebuilt)
    return finish_run(rebuilt, args, "resume", fault)


def matches_list(r: dict[str, Any], args: Args, since: datetime | None) -> bool:
    v = args.values
    states = args.multi.get("--state")
    if states and r["state"] not in states:
        return False
    if "--pr" in v and r["pr"] != v["--pr"]:
        return False
    if "--repo" in v and r["repo"] != v["--repo"]:
        return False
    if "--head" in v and v["--head"] not in (r["head_sha"], (r["anchor"] or {}).get("head_sha")):
        return False
    if since is not None and parse_ts(r["created_at"]) < since:
        return False
    for label in set(args.multi.get("--label", ())):
        key, sep, value = label.partition("=")
        have = [x.partition("=") for x in r["labels"]]
        if sep and (key, "=", value) not in have:
            return False
        if not sep and key not in [h[0] for h in have]:
            return False
    return True


def cmd_list(world: World, args: Args) -> str:
    if len(set(args.multi.get("--label", ()))) > 50:
        raise Fail("usage", "more than 50 distinct --label filters")
    since = None
    if "--since" in args.values:
        since = since_of(args.values["--since"], world.now)
        assert since is not None  # checked with the other values
    limit = min(int(args.values.get("--limit", "100")), MAX_LIST_LIMIT)
    found = [r for r in world.runs().values() if matches_list(r, args, since)]
    found.sort(key=lambda r: r["run_id"])
    found.sort(key=lambda r: parse_ts(r["created_at"]), reverse=True)
    if "--cursor" in args.values:  # only runs strictly after the key, in this order
        after = _cursor_key(args.values["--cursor"])
        assert after is not None  # checked with the other values
        stamp, last = after  # the fixed-width timestamps compare as text
        found = [
            r
            for r in found
            if r["created_at"] < stamp or (r["created_at"] == stamp and r["run_id"] > last)
        ]
    truncated = len(found) > limit
    doc = {
        "schema_version": 1,
        "runs": found[:limit],
        "truncated": truncated,
        "next_cursor": f"{found[limit - 1]['created_at']},{found[limit - 1]['run_id']}"
        if truncated
        else None,
    }
    if args.json:
        return dumps(doc)
    rows = [
        "  ".join(
            str(p)
            for p in (
                o["run_id"],
                o["state"] + (f"/{o['reason']}" if o["reason"] else ""),
                "-" if o["exit_code"] is None else o["exit_code"],
                o["pr"] or "-",
                (o["head_sha"] or "")[:12],
                o["created_at"],
            )
        )
        for o in found[:limit]
    ]
    if doc["truncated"]:
        rows.append("[more runs match; raise --limit]")
    return "\n".join(rows) + ("\n" if rows else "")


RUN_KEYS = ("run_id", "pr", "labels", "previous_run", "head_sha", "mode", "skill", "created_at")


def canceled(world: World, target: dict[str, Any]) -> dict[str, Any]:
    """The run as ``cancel`` leaves it: ``failed`` with reason ``canceled`` (exit 143)."""
    return build_run(
        **{k: target[k] for k in RUN_KEYS},
        state="failed",
        reason="canceled",
        agent=target["agent_id"] is not None,
        finished_at=timestamp(world.now),
        cancel_requested_at=timestamp(world.now),
    )


def cancel_action(target: dict[str, Any]) -> str | None:
    """cancel.py ``decide``: ``None`` when nothing is left to cancel (a terminal run, or one in
    ``finalize``, which cancel only waits for). A parked (escalated) agent is torn down after the
    run ends, so no action; a live agent is stopped; without an agent the runner is signaled, or
    the launcher while the session is still being launched."""
    if target["state"] in ("done", "failed") or target["phase"] == "finalize":
        return None
    if target["state"] == "escalated":
        return "none"
    if target["agent_id"]:
        return "stop"
    return "signal_launcher" if target["phase"] == "session" else "signal_runner"


def cmd_cancel(
    world: World, args: Args, target: dict[str, Any], fault: dict[str, Any] | None
) -> str:
    dry = "--dry-run" in args.flags
    action = cancel_action(target)
    changed = action is not None
    obj = target
    if action is not None and not dry:
        if fault is not None and fault.get("cancel_pending"):
            # the runner outlived cancel's wait: the request is recorded, the row stays running
            asked = timestamp(world.now)
            obj = {
                **target,
                "cancel_requested_at": asked,
                "updated_at": after_every_stamp(target, asked),
            }
            changed = False
        else:
            obj = canceled(world, target)
        world.store(obj)
    if args.json:
        return dumps(
            {
                "schema_version": 1,
                "run": obj,
                "changed": changed and not dry,
                "action": action or "none",
                "dry_run": dry,
                "warnings": list(obj["warnings"]),
            }
        )
    head = "dry run: would " if dry else ""
    return (
        human_run(obj)
        + f"{head}action: {action or 'none'}\nchanged: {'yes' if changed and not dry else 'no'}\n"
    )


def cmd_show(
    world: World, args: Args, target: dict[str, Any], fault: dict[str, Any] | None = None
) -> tuple[str, int]:
    if fault is not None and "refresh_error" in fault and "--no-refresh" not in args.flags:
        # the refresh failed: the stored row is shown as stored, with one closed line on stderr
        fakecommon.write_text(sys.stderr, f"{PROG}: not refreshed ({fault['refresh_error']})\n")
    if "--draft" in args.flags:
        draft = world.scenario.get("drafts", {}).get(target["run_id"])
        if target["state"] != "done" or target["artifact"] is None or draft is None:
            raise Fail(
                "not_found",
                "the run has no stored draft",
                details={"run_id": target["run_id"]},
            )
        fakecommon.write_text(
            sys.stderr, f"{PROG}: printing the stored draft as stored (untrusted text)\n"
        )
        return (draft if isinstance(draft, str) else json.dumps(draft, ensure_ascii=True)), 0
    return render_run(target, command="show", as_json=args.json)


# --- driver ------------------------------------------------------------------------------


def not_modeled(what: str) -> int:
    fakecommon.write_text(sys.stderr, f"fake review-run: not modeled: {what}\n")
    return NOT_MODELED


def report(err: Fail, json_mode: bool) -> int:
    fakecommon.write_text(sys.stderr, err.human() + "\n")
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(err.envelope()))
    return err.exit_code


def wants_json(argv: list[str]) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    return "--json" in head


SCENARIO_KEYS = frozenset({"version", "now", "runs", "overlay", "drafts", "faults", "print_env",
                           "max_hang_seconds", "record_env"})  # fmt: skip
FAULT_KEYS = frozenset({"when", "sleep", "hang", "raw", "error", "run", "cancel_pending",
                        "refresh_error"})  # fmt: skip


def validate_scenario(scenario: dict[str, Any]) -> None:
    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    if unknown_keys := set(scenario) - SCENARIO_KEYS:
        raise ValueError(f"unknown scenario keys {sorted(unknown_keys)}")

    for r in scenario.get("runs", []):
        if not isinstance(r, dict) or not _RUN_ID.fullmatch(str(r.get("run_id"))):
            raise ValueError("scenario runs must be run objects with a run_id")
    for key in ("overlay", "drafts"):
        if not isinstance(scenario.get(key, {}), dict):
            raise ValueError(f"scenario {key} must be an object")
    faults = scenario.get("faults", [])
    if not isinstance(faults, list):
        raise ValueError("scenario faults must be a list")
    for n, fault in enumerate(faults):
        if not isinstance(fault, dict) or not isinstance(fault.get("when", {}), dict):
            raise ValueError(f"scenario fault {n} must be an object with an object `when`")
        if unknown := set(fault) - FAULT_KEYS:
            raise ValueError(f"scenario fault {n}: unknown keys {sorted(unknown)}")
        when = fault.get("when", {})
        if unknown := set(when) - {"command", "pr", "run", "nth"}:
            raise ValueError(f"scenario fault {n}: unknown `when` keys {sorted(unknown)}")
        nth = when.get("nth")
        whole = lambda x: isinstance(x, int) and not isinstance(x, bool)  # noqa: E731
        if nth is not None and not (
            whole(nth) or (isinstance(nth, list) and nth and all(whole(x) for x in nth))
        ):
            raise ValueError(f"scenario fault {n}: nth must be an integer or a list of integers")
        if "sleep" in fault and not number(fault["sleep"]):
            raise ValueError(f"scenario fault {n}: sleep must be a number of seconds")
        if "raw" in fault and not isinstance(fault["raw"], dict):
            raise ValueError(f"scenario fault {n}: raw must be an object")
        if "run" in fault and not isinstance(fault["run"], dict):
            raise ValueError(f"scenario fault {n}: run must be an object")
        if "cancel_pending" in fault and fault["cancel_pending"] is not True:
            raise ValueError(f"scenario fault {n}: cancel_pending must be true")
        if "refresh_error" in fault and fault["refresh_error"] not in ERROR_EXIT:
            raise ValueError(f"scenario fault {n}: refresh_error must be an error code")
        if "error" in fault:
            spec = fault["error"]
            if not isinstance(spec, dict) or spec.get("code") not in ERROR_EXIT:
                raise ValueError(f"scenario fault {n}: error needs a known code")
            fail_from(spec)
    if "max_hang_seconds" in scenario and not number(scenario["max_hang_seconds"]):
        raise ValueError("scenario max_hang_seconds must be a number")


def env_snapshot() -> dict[str, str]:
    return {
        n: ("<redacted>" if fakecommon.is_secret_name(n) else v)
        for n, v in sorted(os.environ.items())
    }


HELP = {
    None: f"usage: {PROG} [-h] [--version] [--json] [--config PATH] [--verbose] [--quiet] "
    f"<command> ...\n\nRun a review skill on a pull request and store the resulting review "
    f"draft.\n\ncommands: {', '.join(HELP_COMMANDS)}\n",
}  # fmt: skip

# What a signal does to the command in flight (signals.py): ``run``, ``resume`` and ``wait`` run
# under a guard that exits 130 (SIGINT, SIGHUP) or 143 (SIGTERM) and prints nothing; every other
# command dies of the signal (128 + N). A guarded command that is blocked on its run first
# records the cancellation, which is what the next finalizer finds.
_SIGNALED: dict[str, Any] = {"guarded": False, "blocked": None, "run": None, "scenario": {}}


def _on_signal(signum: int) -> None:
    if not _SIGNALED["guarded"]:
        return  # the default: 128 + N
    rid = _SIGNALED["blocked"]
    if rid is not None:
        _SIGNALED["blocked"] = None
        try:
            with _SIGNALED["run"].state() as st:
                world = World(_SIGNALED["scenario"], st)
                found = world.runs().get(rid)
                if found is not None and found["state"] in ("running", "escalated"):
                    world.store(canceled(world, found))
        except Exception:  # noqa: BLE001 - the exit code must not depend on the bookkeeping
            pass
    os._exit(143 if signum == signal.SIGTERM else 130)


def help_text(command: str | None) -> str:
    if command is None:
        return HELP[None]
    return f"usage: {PROG} {command} [-h] [--json] [--config PATH] [--verbose] [--quiet] ...\n"


def run_main(argv: list[str]) -> int:
    state_dir, rest = argv[0], argv[1:]
    run = fakecommon.FakeRun(PROG, state_dir, rest)
    fakecommon.set_signal_hook(_on_signal)
    scenario = run.scenario
    validate_scenario(scenario)
    _SIGNALED.update(run=run, scenario=scenario)
    json_mode = wants_json(rest)
    args: Args | None = None
    facts: dict[str, Any] = {}
    try:
        args = parse(rest)
        json_mode = args.json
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
            fakecommon.write_text(sys.stdout, help_text(args.command))
            return 0
        cmd = args.command
        assert cmd is not None
        _SIGNALED["guarded"] = cmd in ("run", "resume", "wait")
        extra: dict[str, Any] = {}
        config_checked = cmd in ("run", "list", "export")  # the others never fail on a bad one
        if (
            config_checked
            and "--config" in args.values
            and not os.path.exists(args.values["--config"])
        ):
            raise Fail(
                "config_invalid", "the config file does not exist", details={"key": "config"}
            )
        if cmd == "run":
            facts["pr"] = canonical_pr(check_pr_argument(args.positional[0]))
            check_override(args)
            check_labels(args.multi.get("--label", []))
            extra["labels"] = args.multi.get("--label", [])
        target_id = None
        if cmd in ("resume", "show", "cancel"):  # the run is resolved before anything else
            with run.state() as st:
                target_id = World(scenario, st).resolve(args.positional[0])["run_id"]
            facts["run"] = target_id
        if cmd == "resume":
            extra["prompt"] = read_answer(args, run)
            extra["prompt_file"] = args.values["--prompt-file"]
        if cmd in ("run", "resume"):
            extra["env_all"] = env_snapshot()
        run.record(command=cmd, **facts, **extra)
        if cmd not in MODELED or (cmd == "run" and "--dry-run" in args.flags):
            return not_modeled(f"command {cmd}" + (" --dry-run" if cmd == "run" else ""))
        if cmd == "list" and "--read-only" in args.flags:
            return not_modeled("command list --read-only")
        if scenario.get("print_env") and cmd in ("run", "resume"):
            fakecommon.write_text(
                sys.stderr, f"fake review-run: env {json.dumps(env_snapshot())}\n"
            )
        fault = run.matching_fault(command=cmd, **facts)
        if fault is not None and (code := apply_fault(run, fault)) is not None:
            return code
        with run.state() as st:  # the fault ran outside the lock: a hang never blocks others
            world = World(scenario, st)
            target = world.runs()[target_id] if target_id else None
            if cmd == "run":
                text, code = cmd_run(world, args, fault)
            elif cmd == "resume":
                assert target is not None
                text, code = cmd_resume(world, args, fault, target)
            elif cmd == "list":
                text, code = cmd_list(world, args), 0
            elif cmd == "show":
                assert target is not None
                text, code = cmd_show(world, args, target, fault)
            else:
                assert target is not None
                text, code = cmd_cancel(world, args, target, fault), 0
        if code == BLOCKS:
            _SIGNALED["blocked"] = text  # from here a signal records the cancellation first
            run.hang()
        fakecommon.write_text(sys.stdout, text)
        return code
    except Fail as err:
        if run.seq == 0:
            run.record(command=None if args is None else args.command, **facts)
        return report(err, json_mode)


def main(argv: list[str]) -> int:
    """``run_main``, with any failure of the fake itself reported as exit 99 (never as a
    review-run error: exit 1 is ``internal``)."""
    try:
        return run_main(argv)
    except Exception as exc:  # noqa: BLE001 - everything that is not a review-run error
        fakecommon.write_text(
            sys.stderr, f"fake review-run: harness error: {type(exc).__name__}: {exc}\n"
        )
        return NOT_MODELED


def entry() -> NoReturn:
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    entry()
