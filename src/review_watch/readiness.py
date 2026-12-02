"""``validate [--probe]``: would ``poll`` and ``accept`` work here, as configured? (#48, D-29)

A read-only check of the configuration and the environment, in the order of docs/interface.md
(Readiness check). A condition under which ``poll`` or ``accept`` cannot work at all ends the
command with the envelope it gives elsewhere (the checks raise ``CliError`` or a store error and
the frame prints it); every other finding is a closed-code entry of ``warnings`` (something
configured will not happen) or ``notes`` (valid, easy to misread), with exit 0.

What it never does: write a file, row or crontab line, take a lease, fire a hook, read stdin, run
anything but the three ``--version`` calls, ``crontab -l`` and, with ``--probe``, ``forgectl
--json whoami --host <h>``, or print a config value, a hook command, an environment value, a
token, a crontab line or raw sibling output. Every message is fixed text; the only user text it
prints are keys (``hooks.post-draft[0]``), resolved tool paths and host names, sanitized.
Everything is gathered by ``validate_command``; the decisions are the pure functions below it.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from . import audit, cron, discover, gateway, log
from .command import CommandResult, Context
from .config import Settings
from .discover import VersionCheck, VersionKind, WhoamiEntry
from .errors import CliError, from_gateway_result, safe_line
from .store import Store, StoreBusy, StoreMissing, StoreOutdated, state_dir, wrap_operational

CHECKS: Final = (
    "config",
    "state_dir",
    "store",
    "forgectl",
    "review-run",
    "pr-comment",
    "gatectl",
    "jobsctl",
    "cron",
    "env_file",
    "hooks",
    "settings",
    "probe",
)
WARNING_CODES: Final = (
    "store_missing", "store_busy", "gatectl_missing", "jobsctl_missing", "crontab_unreadable",
    "cron_block_invalid", "cron_block_outdated", "cron_block_unbuildable", "cron_path_unresolved",
    "stray_poll_line", "env_file_missing", "env_file_unsafe", "hook_refused", "hook_unresolved",
    "auto_approve_no_paths", "auto_approve_no_trusted_authors", "revert_without_approve_policy",
    "probe_host_failed", "probe_no_credential", "probe_me_mismatch", "probe_deadline",
    "output_truncated",
)  # fmt: skip
NOTE_CODES: Final = (
    "store_outdated", "jobsctl_inline", "crontab_missing", "cron_block_absent",
    "no_notification_hook", "template_unused", "daily_limit_off", "external_authors_review",
    "output_truncated",
)  # fmt: skip
STORE_STATES: Final = ("present", "missing", "outdated", "busy")
CRON_STATES: Final = (
    "installed", "outdated", "invalid", "unbuildable", "absent", "unreadable", "no_crontab",
)  # fmt: skip
CRON_CAUSES: Final = tuple(cron._PROBLEMS)  # every cause the reader or the size rule refuses with
TOKEN_SOURCES: Final = ("token_env", "token_command", "stored_login", "none")
TOOLS: Final = ("forgectl", "review-run", "pr-comment", "gatectl", "jobsctl")
PINNED_TOOLS: Final = ("forgectl", "review-run", "pr-comment")
BUILD_KEYS: Final = (
    "cron", "cron.env_file", "cron.schedule", "PATH",
    "forgectl_cmd", "review_run_cmd", "pr_comment_cmd", "gatectl_cmd", "jobsctl_cmd",
)  # fmt: skip

MAX_FINDINGS: Final = 100
MAX_KEY: Final = 256
MAX_MESSAGE: Final = 256
MAX_PATH: Final = 4096
MAX_PROBE_HOSTS: Final = 50
PROBE_BUDGET: Final = 300.0

_WARNING_TEXT: Final = {
    "store_missing": (
        "no state store was found: expected before the first poll; afterwards this "
        "environment's state directory is not the one poll writes (compare XDG_STATE_HOME)"
    ),
    "store_busy": "the state store was busy; run validate again",
    "gatectl_missing": "gatectl was not found, so no automatic action and no revert filing runs",
    "jobsctl_missing": "jobsctl was not found and jobs.use_jobsctl is true, so no review starts",
    "crontab_unreadable": "the crontab could not be read, or it is too large or holds a NUL byte",
    "cron_block_invalid": "the review-watch cron block in the crontab cannot be read",
    "cron_block_outdated": (
        "the installed cron block differs from the one cron install would write now"
    ),
    "cron_block_unbuildable": "cron install could not build its block from this setting",
    "cron_path_unresolved": (
        "this command does not resolve in the PATH of the installed cron block, "
        "so cron's poll would not find it"
    ),
    "stray_poll_line": "a review-watch poll line exists outside the managed cron block",
    "env_file_missing": "cron.env_file does not exist",
    "env_file_unsafe": (
        "cron.env_file is not a regular file you own, or others can read or write it"
    ),
    "hook_refused": "the gateway refuses this hook command, so every run of it fails",
    "hook_unresolved": "the first word of this hook command was not found",
    "auto_approve_no_paths": "automatic approve is on for this repo with no paths: no approval",
    "auto_approve_no_trusted_authors": (
        "automatic approve is on and the trusted author list is empty, so it never approves"
    ),
    "revert_without_approve_policy": (
        "the revert detector is on and no repo has automatic approve, so there is no approve "
        "decision to file against"
    ),
    "probe_host_failed": "forgectl whoami failed for this host",
    "probe_no_credential": "forgectl has no credential for this host (token_source is none)",
    "probe_me_mismatch": "forgectl's me is not the authenticated login on this host",
    "probe_deadline": "the probe budget ended before every host was asked",
    "output_truncated": "more findings than the output holds; the rest are not listed",
}  # fmt: skip
_NOTE_TEXT: Final = {
    "store_outdated": "the state store is older than this review-watch; the next poll migrates it",
    "jobsctl_inline": "jobsctl was not found; poll starts reviews inline",
    "crontab_missing": "no crontab program was found; poll must be run by another scheduler",
    "cron_block_absent": "no review-watch cron block is installed (fine if another runs poll)",
    "no_notification_hook": (
        "no post-draft or post-attention hook is configured; a draft is seen only through "
        "list, status or browse"
    ),
    "template_unused": "a notification template is set for a hook that has no entry",
    "daily_limit_off": "limits.rounds_per_day is null: there is no daily limit",
    "external_authors_review": (
        "start.external_authors is review: any account that requests your review starts a session"
    ),
    "output_truncated": "more findings than the output holds; the rest are not listed",
}  # fmt: skip
_HOSTS_TRUNCATED: Final = (
    f"more than {MAX_PROBE_HOSTS} hosts are configured; the rest were not probed"
)
assert set(_WARNING_TEXT) == set(WARNING_CODES) and set(_NOTE_TEXT) == set(NOTE_CODES)
assert all(len(t) <= MAX_MESSAGE for t in (*_WARNING_TEXT.values(), *_NOTE_TEXT.values()))

_SHELL_WORDS: Final = frozenset(
    {
        "if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac",
        "in", "function", "select", "time", "!", "{", "}", "[[", "]]", ".", ":", "[", "source",
        "cd", "exit", "export", "set", "unset", "read", "eval", "exec", "return", "shift", "trap",
        "wait", "umask", "ulimit", "alias", "unalias", "type", "command", "times", "break",
        "continue", "true", "false", "test", "echo", "printf", "kill", "fg", "bg", "jobs",
        "local", "readonly", "getopts", "hash", "pwd", "builtin", "declare", "typeset", "let",
        "pushd", "popd", "dirs", "shopt", "fc", "disown", "help", "history",
    }
)  # fmt: skip
_PLAIN_WORD: Final = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./+-@:,%"
)


# --- findings ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    code: str
    key: str
    message: str
    details: dict[str, Any] | None = None

    def document(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "key": safe_line(self.key, MAX_KEY),
            "message": safe_line(self.message, MAX_MESSAGE),
            "details": self.details,
        }


@dataclass
class Findings:
    """The two lists, each held to ``MAX_FINDINGS`` entries and one ``output_truncated``."""

    warnings: list[Finding] = field(default_factory=list)
    notes: list[Finding] = field(default_factory=list)
    by_check: dict[str, int] = field(default_factory=dict)  # warnings added per check
    _cut: set[str] = field(default_factory=set)

    def warn(self, check: str, code: str, key: str, details: dict[str, Any] | None = None) -> None:
        self.by_check[check] = self.by_check.get(check, 0) + 1
        self._add("warnings", self.warnings, code, key, _WARNING_TEXT[code], details)

    def note(
        self, code: str, key: str, details: dict[str, Any] | None = None, *, text: str | None = None
    ) -> None:
        self._add("notes", self.notes, code, key, text or _NOTE_TEXT[code], details)

    def _add(
        self,
        which: str,
        target: list[Finding],
        code: str,
        key: str,
        text: str,
        details: dict[str, Any] | None,
    ) -> None:
        if len(target) < MAX_FINDINGS:
            target.append(Finding(code, key, text, details))
        elif which not in self._cut:
            self._cut.add(which)
            fixed = _WARNING_TEXT if which == "warnings" else _NOTE_TEXT
            target.append(Finding("output_truncated", which, fixed["output_truncated"], None))


# --- check 4: the three pinned siblings -------------------------------------------------


def version_error(tool: str, check: VersionCheck, result: gateway.Result) -> CliError | None:
    """The envelope a ``--version`` result earns, or None when it is fine.

    ``forgectl`` is mapped as ``poll``'s preflight does (a bad output is a contract mismatch, a
    wrong major or minor is ``tool_too_old`` with ``details.found`` the parsed version);
    ``review-run`` and ``pr-comment`` as the launch probe does (every failure shape but a
    missing tool or a timeout is ``tool_too_old`` with ``details.found`` ``unknown``). A timeout
    fails here where ``poll`` defers: a readiness answer must not pass on an unknown."""
    kind = check.kind
    if kind is VersionKind.OK:
        return None
    if kind is VersionKind.MISSING:
        return from_gateway_result(tool, result)  # tool_missing
    if kind is VersionKind.TIMEOUT:
        return from_gateway_result(tool, result)  # lower_failed, lower_code timeout
    if tool == "forgectl":
        if kind is VersionKind.SPAWN_FAILED:
            return from_gateway_result(tool, result)
        if kind is VersionKind.NONZERO:
            return CliError(
                "failed",
                f"forgectl --version exited {result.returncode}",
                reason="lower_failed",
                details={"tool": tool},
                lower_tool=tool,
            )
        if kind is VersionKind.WRONG_VERSION:
            assert check.version is not None
            return discover.too_old(tool, check.version)
        return CliError(
            "failed",
            "forgectl returned an invalid version in version",
            reason="lower_contract_mismatch",
            lower_tool=tool,
            details={"field": "version"},
        )
    return discover.too_old(tool, "unknown")


def tool_check(tool: str, cmd: Sequence[str], run: Callable[[], gateway.Result]) -> tuple[str, str]:
    """Resolve ``cmd[0]``, run ``--version`` once and classify it: ``(path, version)``.

    Raises the envelope of the failure (a word that does not resolve is ``tool_missing``)."""
    path = gateway.resolve_program(cmd[0])
    if path is None:
        raise CliError(
            "tool_missing",
            f"{tool} is not installed or not on PATH",
            reason="tool_missing",
            details={"tool": tool},
        )
    result = run()
    check = discover.classify_version(tool, result)
    error = version_error(tool, check, result)
    if error is not None:
        raise error
    assert check.version is not None
    return path, check.version


# --- check 3: the store -----------------------------------------------------------------


@dataclass(frozen=True)
class StoreFacts:
    state: str  # one of STORE_STATES
    schema_version: int | None


def read_store(root: Any, *, exists: bool) -> StoreFacts:
    """The read-only open of ``list`` and ``status``: nothing is created, migrated or tightened.

    A missing or empty store, an outdated one and a busy one are facts; every other refusal
    (newer, foreign, damaged, unsafe, inaccessible, I/O, disk full, read-only) is raised."""
    if not exists:
        return StoreFacts("missing", None)
    try:
        store = Store.open(root, readonly=True)
    except StoreMissing:
        return StoreFacts("missing", None)
    except StoreOutdated as old:
        return StoreFacts("outdated", old.schema_version)
    except StoreBusy:
        return StoreFacts("busy", None)
    try:
        return StoreFacts("present", store.schema_version())
    except sqlite3.OperationalError as error:
        mapped = wrap_operational(error)  # as Store.open maps its own refusals
        if isinstance(mapped, StoreBusy):
            return StoreFacts("busy", None)
        raise mapped from error
    finally:
        store.close()


def store_findings(findings: Findings, facts: StoreFacts) -> None:
    if facts.state == "missing":
        findings.warn("store", "store_missing", "state.db")
    elif facts.state == "busy":
        findings.warn("store", "store_busy", "state.db")
    elif facts.state == "outdated":
        findings.note("store_outdated", "state.db")


# --- checks 5 and 6: the siblings that are only resolved ---------------------------------


def gatectl_key(settings: Settings) -> str | None:
    """The first key that makes automatic actions or the revert detector need gatectl."""
    for repo_id, repo in settings.repos.items():
        if repo.auto_post is not None and repo.auto_post.enabled is True:
            return f"repos.{repo_id}.auto_post.enabled"
        if repo.auto_approve is not None and repo.auto_approve.enabled is True:
            return f"repos.{repo_id}.auto_approve.enabled"
    if settings.auto_post.enabled:
        return "auto_post.enabled"
    if settings.auto_approve.enabled:
        return "auto_approve.enabled"
    if settings.revert.enabled:
        return "revert.enabled"
    return None


# --- check 7: cron ----------------------------------------------------------------------


def cron_findings(findings: Findings, state: cron.BlockState, commands: Mapping[str, str]) -> None:
    """``commands`` maps each tool the config uses to the first word of its command."""
    kind = state.state
    if kind == "no_crontab":
        findings.note("crontab_missing", "crontab")
    elif kind == "unreadable":
        cause = state.cause if state.cause in CRON_CAUSES else None
        findings.warn("cron", "crontab_unreadable", "crontab", {"cause": cause} if cause else None)
    elif kind == "invalid":
        cause = state.cause if state.cause in CRON_CAUSES else None
        findings.warn("cron", "cron_block_invalid", "cron", {"cause": cause} if cause else None)
    elif kind == "unbuildable":
        key = state.key if state.key in BUILD_KEYS else "cron"
        findings.warn("cron", "cron_block_unbuildable", key)
    elif kind == "absent":
        findings.note("cron_block_absent", "cron")
    elif kind == "outdated":
        findings.warn("cron", "cron_block_outdated", "cron")
    if state.stray_poll_line:
        findings.warn("cron", "stray_poll_line", "cron")
    if kind in ("installed", "outdated"):
        env = {"PATH": os.pathsep.join(cron.block_path_dirs(state))}
        for tool, word in commands.items():
            if gateway.resolve_program(word, env) is None:
                findings.warn("cron", "cron_path_unresolved", f"{tool.replace('-', '_')}_cmd",
                              {"tool": tool})  # fmt: skip


# --- check 8: the env file --------------------------------------------------------------


def env_file_state(value: str) -> str | None:
    """``missing``, ``unsafe`` or None (fine) for ``cron.env_file``: ``lstat`` and ``stat``
    only, the file is never opened. ``value`` starts with ``~/`` or ``/``."""
    path = cron.expand_env_file(value)
    assert path is not None
    try:
        os.lstat(path)
        info = os.stat(path)  # follows a symlink: the target must pass the same rule
    except FileNotFoundError:
        return "missing"
    except OSError as error:
        return "missing" if error.errno in (errno.ENOENT, errno.ENOTDIR) else "unsafe"
    except ValueError:
        return "unsafe"
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o066:
        return "unsafe"
    return None


# --- check 9: hooks ---------------------------------------------------------------------


def first_word(command: str) -> str | None:
    """The first word of a hook command when it is a plain program name or an absolute path
    that can be looked up; None for anything the shell would interpret (a keyword, an
    assignment, a redirection, an expansion, a quote, a relative path with a slash)."""
    words = command.split(None, 1)
    if not words:
        return None
    word = words[0]
    if word in _SHELL_WORDS or not all(c in _PLAIN_WORD for c in word):
        return None
    if "=" in word or word.startswith(("~", "-")):
        return None
    if "/" in word and not word.startswith("/"):
        return None
    return word


def hook_findings(findings: Findings, settings: Settings, env: Mapping[str, str]) -> None:
    hooks = settings.hooks
    entries = {
        "pre-round": hooks.pre_round,
        "post-draft": hooks.post_draft,
        "post-attention": hooks.post_attention,
        "post-post": hooks.post_post,
    }
    for name, hooks_of in entries.items():
        for index, hook in enumerate(hooks_of):
            key = f"hooks.{name}[{index}]"
            try:
                gateway.check_argv(["sh", "-c", hook.cmd])
            except gateway.GatewayRefusal:
                findings.warn("hooks", "hook_refused", key)
                continue
            word = first_word(hook.cmd)
            if word is not None and gateway.resolve_program(word, env) is None:
                findings.warn("hooks", "hook_unresolved", key)
    if not entries["post-draft"] and not entries["post-attention"]:
        findings.note("no_notification_hook", "hooks")
    for name in settings.templates.by_hook():
        if not entries[name]:
            findings.note("template_unused", f"templates.{name}")


# --- check 10: settings -----------------------------------------------------------------


def settings_findings(findings: Findings, ctx_config: Any) -> None:
    settings: Settings = ctx_config.settings
    # for_repo inherits the global flag: with repos configured only their effective values count
    approving = False if settings.repos else bool(settings.auto_approve.enabled)
    for repo_id in settings.repos:
        repo = ctx_config.for_repo(repo_id)
        if repo.auto_approve.enabled:
            approving = True
            if not repo.auto_approve.paths:
                findings.warn("settings", "auto_approve_no_paths",
                              f"repos.{repo_id}.auto_approve.paths")  # fmt: skip
    if approving and not settings.auto_approve.trusted_author_ids:
        findings.warn("settings", "auto_approve_no_trusted_authors",
                      "auto_approve.trusted_author_ids")  # fmt: skip
    if settings.revert.enabled and not approving:
        findings.warn("settings", "revert_without_approve_policy", "revert.enabled")
    if settings.limits.rounds_per_day is None:
        findings.note("daily_limit_off", "limits.rounds_per_day")
    if settings.start.external_authors == "review":
        findings.note("external_authors_review", "start.external_authors")


# --- check 11: the probe ----------------------------------------------------------------


@dataclass(frozen=True)
class HostProbe:
    host: str
    token_source: str | None
    me_matches_login: bool | None
    error: str | None  # why the host is not usable: a code, or None when it is
    kind: str  # "usable", "failed", "no_credential" or "mismatch"
    usable: bool


@dataclass(frozen=True)
class ProbeResult:
    hosts: tuple[HostProbe, ...]  # in config order, those asked
    complete: bool  # false: a host was left unasked (the budget ended, or past the cap)
    deadline_hit: bool
    capped: bool  # hosts past MAX_PROBE_HOSTS were not asked


def judge_host(host: str, answer: WhoamiEntry | discover.HostFailure) -> HostProbe:
    """One host's answer as ``poll`` would read it, plus the finding kind by priority."""
    if isinstance(answer, discover.HostFailure):
        code = "cancelled" if answer.cancelled else answer.code
        return HostProbe(host, None, None, code, "failed", False)
    bad = discover.identity_failure(answer)
    source = answer.token_source
    if bad is None:
        kind = "no_credential" if source == "none" else "usable"
        return HostProbe(host, source, answer.me_matches_login, None, kind, True)
    code = bad[0]
    if code == "config_invalid" and answer.me is not None:
        kind = "no_credential" if source == "none" else "mismatch"
    else:  # no login or id (auth_required), or a null me
        kind = "failed"
    return HostProbe(host, source, answer.me_matches_login, code, kind, False)


def run_probe(
    cmd: Sequence[str],
    hosts: Sequence[str],
    *,
    clock: Callable[[], float] = time.monotonic,
    budget: float = PROBE_BUDGET,
    ask: Callable[..., WhoamiEntry | discover.HostFailure] | None = None,
) -> ProbeResult:
    """One ``forgectl --json whoami --host <h>`` per host in order, at most ``MAX_PROBE_HOSTS``
    of them and ``budget`` seconds in all; each call gets the smaller of forgectl's read timeout
    and the time left."""
    asker = ask or discover.read_whoami
    started = clock()
    asked: list[HostProbe] = []
    deadline_hit = False
    for host in hosts[:MAX_PROBE_HOSTS]:
        left = budget - (clock() - started)
        if left <= 0:
            deadline_hit = True
            break
        answer = asker(cmd, host, timeout=min(gateway.TIMEOUT_FORGECTL, left))
        asked.append(judge_host(host, answer))
    capped = len(hosts) > MAX_PROBE_HOSTS
    return ProbeResult(
        tuple(asked), complete=not deadline_hit and not capped, deadline_hit=deadline_hit,
        capped=capped,
    )  # fmt: skip


def probe_findings(findings: Findings, probe: ProbeResult) -> None:
    """The findings of a probe, or the ``all_hosts_failed`` envelope: raised when every host was
    asked and none is usable (a mismatch counts as unusable, the same line ``poll`` draws)."""
    usable = any(h.usable for h in probe.hosts)
    if probe.complete and probe.hosts and not usable:
        raise CliError(
            "failed",
            "every configured host failed",
            reason="all_hosts_failed",
            details={"hosts": [{"host": h.host, "code": h.error} for h in probe.hosts]},
        )
    for index, host in enumerate(probe.hosts):
        key = f"hosts[{index}]"
        if host.kind == "failed":
            findings.warn("probe", "probe_host_failed", key, {"code": host.error})
        elif host.kind == "no_credential":
            findings.warn("probe", "probe_no_credential", key)
        elif host.kind == "mismatch":  # all_hosts_failed above is the only run without one
            findings.warn("probe", "probe_me_mismatch", key)
    if probe.deadline_hit:
        findings.warn("probe", "probe_deadline", "hosts")
    if probe.capped:
        findings.note("output_truncated", "hosts", text=_HOSTS_TRUNCATED)


# --- the document -----------------------------------------------------------------------


def _check_rows(findings: Findings, skipped: set[str]) -> list[dict[str, str]]:
    rows = []
    for name in CHECKS:
        if name in skipped:
            status, message = "skipped", "skipped"
        elif findings.by_check.get(name):
            status, message = "warning", f"{findings.by_check[name]} warning(s)"
        else:
            status, message = "ok", "ok"
        rows.append({"name": name, "status": status, "message": message})
    return rows


def human_lines(doc: Mapping[str, Any]) -> list[str]:
    lines = [f"{c['name']}: {c['status']}: {c['message']}" for c in doc["checks"]]
    for kind, items in (("warning", doc["warnings"]), ("note", doc["notes"])):
        lines += [f"{kind}: {f['code']}: {f['key']}: {f['message']}" for f in items]
    return lines


# --- the command ------------------------------------------------------------------------


def validate_command(ctx: Context) -> CommandResult:
    settings = ctx.config.settings
    findings = Findings()
    skipped: set[str] = set()

    # 2. state_dir: judged by lstat only, never opened or created
    root = state_dir()
    exists = log.check_state_files(root, (log.LOCK_FILE, log.LOG_FILE, audit.AUDIT_FILE))
    # 3. store: the read-only open
    facts = read_store(root, exists=exists)
    store_findings(findings, facts)

    # 4. the three pinned siblings, in order: the first failure ends the command
    paths: dict[str, str | None] = {t: None for t in TOOLS}
    versions: dict[str, str | None] = {t: None for t in TOOLS}
    runs: dict[str, Callable[[Sequence[str]], gateway.Result]] = {
        "forgectl": lambda cmd: gateway.forgectl_version(cmd),
        "review-run": lambda cmd: gateway.review_run(cmd, ["--version"]),
        "pr-comment": lambda cmd: gateway.pr_comment(cmd, ["--version"]),
    }
    commands = {
        "forgectl": settings.forgectl_cmd,
        "review-run": settings.review_run_cmd,
        "pr-comment": settings.pr_comment_cmd,
        "gatectl": settings.gatectl_cmd,
        "jobsctl": settings.jobsctl_cmd,
    }
    for tool in PINNED_TOOLS:
        cmd = commands[tool]
        paths[tool], versions[tool] = tool_check(tool, cmd, lambda c=cmd, t=tool: runs[t](c))

    # 5. gatectl (resolution only)
    used = {t: commands[t][0] for t in PINNED_TOOLS}
    need = gatectl_key(settings)
    if need is None:
        skipped.add("gatectl")
    else:
        paths["gatectl"] = gateway.resolve_program(commands["gatectl"][0])
        used["gatectl"] = commands["gatectl"][0]
        if paths["gatectl"] is None:
            findings.warn("gatectl", "gatectl_missing", need, {"tool": "gatectl"})

    # 6. jobsctl (resolution only)
    mode = settings.jobs.use_jobsctl
    if mode is False:
        skipped.add("jobsctl")
    else:
        paths["jobsctl"] = gateway.resolve_program(commands["jobsctl"][0])
        if mode is True:
            used["jobsctl"] = commands["jobsctl"][0]
        if paths["jobsctl"] is None:
            if mode is True:
                findings.warn("jobsctl", "jobsctl_missing", "jobs.use_jobsctl", {"tool": "jobsctl"})
            else:
                findings.note("jobsctl_inline", "jobs.use_jobsctl")

    # 7. cron: one `crontab -l` through the gateway's reader, compared, never written
    block = cron.compare_block(ctx)
    cron_findings(findings, block, used)

    # 8. env_file: stat only
    env_value = settings.cron.env_file
    if env_value is None:
        skipped.add("env_file")
    elif not env_value.startswith(("~/", "/")):
        skipped.add("env_file")
        # the shape cron install refuses; reported by check 7 unless it stopped before the build
        if not any(
            f.code == "cron_block_unbuildable" and f.key == "cron.env_file"
            for f in findings.warnings
        ):
            findings.warn("cron", "cron_block_unbuildable", "cron.env_file")
    else:
        problem = env_file_state(env_value)
        if problem is not None:
            findings.warn("env_file", f"env_file_{problem}", "cron.env_file")

    # 9 and 10. hooks and settings
    hook_findings(findings, settings, os.environ)
    settings_findings(findings, ctx.config)

    # 11. probe
    probe_doc: dict[str, Any] | None = None
    if getattr(ctx.args, "probe", False):
        probe = run_probe(settings.forgectl_cmd, settings.hosts, clock=CLOCK)
        probe_findings(findings, probe)
        probe_doc = {
            "hosts": [
                {
                    "host": h.host,
                    "token_source": h.token_source,
                    "me_matches_login": h.me_matches_login,
                    "error": h.error,
                }
                for h in probe.hosts
            ],
            "complete": probe.complete,
        }
    else:
        skipped.add("probe")

    doc: dict[str, Any] = {
        "ok": True,
        "checks": _check_rows(findings, skipped),
        "tools": [
            {
                "name": t,
                "path": None if paths[t] is None else safe_line(paths[t], MAX_PATH),
                "version": versions[t],
                "required": _required(t),
            }
            for t in TOOLS
        ],
        "store": {"state": facts.state, "schema_version": facts.schema_version},
        "cron": {"state": block.state},
        "probe": probe_doc,
        "warnings": [f.document() for f in findings.warnings],
        "notes": [f.document() for f in findings.notes],
    }
    return CommandResult(doc, human_lines(doc))


def _required(tool: str) -> str | None:
    if tool not in PINNED_TOOLS:
        return None
    pinned = discover.PINNED[tool]
    return f"{pinned[0]}.{pinned[1]}.x"


CLOCK: Callable[[], float] = time.monotonic  # replaced by the tests' simulated clock
