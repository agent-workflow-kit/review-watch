"""Config models, drop-ins, precedence and the stricter-only rule for per-repo safety values.

Layers, lowest to highest: built-in defaults, ``config.yaml``, ``config.d/*.yaml`` in lexical
order, ``REVIEW_WATCH_*`` environment variables, ``repos.<id>`` (per repo only), flags. The
global view (``LoadedConfig.settings``) holds defaults < file < drop-ins < environment < flags;
``LoadedConfig.for_repo`` puts the repo layer between the environment and the flags.

Every problem is a ``ConfigError`` (exit 2 ``config_invalid``) that names the key.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import pwd
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from review_watch.authorkeys import AUTHOR_KEYS, MAX_ACCOUNT_KEY_CHARS, MAX_AUTHORS
from review_watch.gateway import pass_env_refusal
from review_watch.noticetext import TEMPLATE_HOOKS, TemplateError, compile_template
from review_watch.pathmatch import validate_allowlist_glob, validate_glob
from review_watch.sanitize import GRAMMARS, check_host_limits
from review_watch.sanitize import MAX_HOST_CHARS as _MAX_HOST_CHARS
from review_watch.sanitize import MAX_REPO_ID_CHARS as _MAX_REPO_ID_CHARS

TOOL = "review-watch"
ENV_PREFIX = "REVIEW_WATCH_"
MAX_FILE_BYTES = 1024 * 1024
MAX_DROPINS = 256

DEFAULT_OFF_LIMITS: tuple[str, ...] = (
    ".github/**",
    ".gitlab-ci.yml",
    ".gitlab/**",
    ".circleci/**",
    "Jenkinsfile",
    "azure-pipelines.yml",
    "Dockerfile*",
    "docker-compose*",
    "Makefile",
    "GNUmakefile",
    "**/.husky/**",
    ".pre-commit-config.yaml",
    ".gitmodules",
    "**/.claude/**",
    "**/.cursor/**",
    "**/.gemini/**",
    "**/.codex/**",
    ".mcp.json",
    "CLAUDE*.md",
    "AGENTS.md",
    "GEMINI.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    "**/.vscode/**",
    "**/.devcontainer/**",
    "**/.zed/**",
    ".envrc",
    ".gitattributes",
    "CODEOWNERS",
    "**/auth/**",
    "**/security/**",
    "**/secrets/**",
    "**/crypto/**",
    "*.pem",
    "*.key",
    ".env",
    ".env.*",
)

# --- errors ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    """One problem: a config ``key`` or, for a file or directory, a ``path`` (never both).

    Messages never quote a config or environment value; paths are shown escaped (``ascii``).
    """

    key: str
    message: str
    source: str | None = None
    path: str | None = None

    def __str__(self) -> str:
        label = self.key if self.key else ascii(self.path)
        where = f" (in {ascii(self.source)})" if self.source else ""
        return f"{label}: {self.message}{where}"


class ConfigError(Exception):
    """Invalid config: exit 2 ``config_invalid`` with ``details.key`` set to ``key``."""

    def __init__(self, problems: list[Problem]) -> None:
        self.problems = problems
        super().__init__("; ".join(str(p) for p in problems))

    @classmethod
    def one(
        cls, key: str, message: str, source: str | None = None, path: str | None = None
    ) -> ConfigError:
        return cls([Problem(key, message, source, path)])

    @classmethod
    def file(cls, path: Path | str, message: str) -> ConfigError:
        """A problem with a file or directory: ``details.path``, no ``details.key``."""
        return cls([Problem("", message, None, str(path))])

    @property
    def key(self) -> str:
        return self.problems[0].key

    @property
    def message(self) -> str:
        return self.problems[0].message

    @property
    def path(self) -> str | None:
        return self.problems[0].path

    def details(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.key:
            out["key"] = self.key
        if self.path is not None:
            out["path"] = self.path
        out["problems"] = [self._problem(p) for p in self.problems]
        return out

    @staticmethod
    def _problem(p: Problem) -> dict[str, Any]:
        d: dict[str, Any] = {}
        if p.key:
            d["key"] = p.key
        if p.path is not None:
            d["path"] = p.path
        d["message"] = p.message
        d["source"] = p.source
        return d


# --- value grammars --------------------------------------------------------------------
# These grammars live in sanitize.GRAMMARS (equal to schemas/defs.json); the names here are the
# loader's handles to them, never copies.
_HOST = GRAMMARS["host"]
_REPO_ID = GRAMMARS["repo_id"]
MAX_HOST_CHARS = _MAX_HOST_CHARS
MAX_REPO_ID_CHARS = _MAX_REPO_ID_CHARS
_LOGIN = GRAMMARS["login"]
_POLICY = GRAMMARS["policy"]
_ACCOUNT_ID = GRAMMARS["account_id"]
_QUEUE = GRAMMARS["queue"]
_SKILL = GRAMMARS["skill"]
_ACTOR_NAME = GRAMMARS["me_name"]
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
_DAYS = "sun|mon|tue|wed|thu|fri|sat"


def _cron_field(names: str | None) -> str:
    value = "[0-9]+" if names is None else f"(?:[0-9]+|{names})"
    element = rf"(?:\*|{value}(?:-{value})?)(?:/[0-9]+)?"
    return rf"{element}(?:,{element})*"


# Five fields; month names only in field 4 and day names only in field 5 (case-insensitive).
# schemas/config.json cron.schedule is this grammar with each letter spelled as a class.
CRON_SCHEDULE = re.compile(  # the one grammar for cron.schedule, --schedule and the block parser
    " ".join(_cron_field(n) for n in (None, None, None, _MONTHS, _DAYS)),
    re.IGNORECASE | re.ASCII,  # ASCII: U+017F, U+0130 and U+0131 must not fold to s, i
)
_TZ = re.compile(r"[A-Za-z0-9._/+-]{1,64}")
_DURATION = re.compile(r"([0-9]{1,9})(ms|s|m|h|d)")
# schemas/config.json gate.timeout and poll.deadline patterns, verbatim.
_GATE_TIMEOUT = re.compile(r"(?:[1-9]|[1-9][0-9]|[1-5][0-9]{2}|600)s|(?:[1-9]|10)m")
_POLL_DEADLINE = re.compile(
    r"(?:[5-9]|[1-9][0-9]|1[01][0-9]|120)m|[12]h|"
    r"(?:30[0-9]|3[1-9][0-9]|[4-6][0-9]{2}|[1-6][0-9]{3}|7[01][0-9]{2}|7200)s"
)
# schemas/config.json revert.window, revert.settle and revert.interval patterns, verbatim.
# schemas/config.json poll.nudge_gap pattern, verbatim: 1 m to 1 h.
_NUDGE_GAP = re.compile(
    r"(?:[1-9]|[1-5][0-9]|60)m|1h|(?:6[0-9]|[7-9][0-9]|[1-9][0-9]{2}|[12][0-9]{3}|3[0-5][0-9]{2}|3600)s"
)
_REVERT_WINDOW = re.compile(r"(?:[1-9]|[1-8][0-9]|90)d")
_REVERT_SETTLE = re.compile(r"0|(?:[1-9]|[1-9][0-9]|1[0-5][0-9]|16[0-8])h|[1-7]d")
_REVERT_INTERVAL = re.compile(r"(?:[1-9]|[1-9][0-9]|1[0-5][0-9]|16[0-8])h|[1-7]d")
_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _pass_env_name(value: str) -> str:
    reason = pass_env_refusal(value)  # the gateway owns the rule; config rejects at load
    if reason:
        raise ValueError(f"must be an environment variable name the gateway passes: it {reason}")
    return value


def _matcher(regex: re.Pattern[str], what: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not regex.fullmatch(value):
            raise ValueError(f"must be {what}")
        return value

    return check


def parse_duration(text: str) -> float:
    """Seconds in a duration: ``0`` or an integer and a unit (ms, s, m, h, d)."""
    if text == "0":
        return 0.0
    m = _DURATION.fullmatch(text)
    if not m:
        raise ValueError("must be 0 or an integer and a unit (ms, s, m, h, d)")
    return int(m.group(1)) * _UNITS[m.group(2)]


def _duration(value: str) -> str:
    parse_duration(value)
    return value


def _duration_form(regex: re.Pattern[str], what: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not regex.fullmatch(value):
            raise ValueError(f"must be {what}")
        return value

    return check


def _unique(values: list[Any]) -> list[Any]:
    if len(set(map(str, values))) != len(values):
        raise ValueError("must not contain duplicates")
    return values


def _no_control(value: str) -> str:
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("must not contain control characters")
    return value


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


def _env_file(value: str) -> str:
    if any(ord(c) < 32 or ord(c) == 127 or c in "'%" for c in value):
        raise ValueError("must not contain a control character, a single quote or a percent sign")
    return value


def _hosts(value: list[str]) -> list[str]:
    if not value:
        raise ValueError("must list at least one host")
    return _unique(value)


def _timezone(value: str) -> str:
    if not _TZ.fullmatch(value):
        raise ValueError("must be an IANA zone name")
    try:
        ZoneInfo(value)
    except (ValueError, OSError, KeyError) as exc:
        raise ValueError(f"unknown time zone ({type(exc).__name__})") from None
    return value


_host_limits = check_host_limits


def _host(value: str) -> str:
    _matcher(_HOST, "a lowercase host name, optional :port")(value)
    _host_limits(value)
    return value


def _repo_id(value: str) -> str:
    if len(value) > MAX_REPO_ID_CHARS:
        raise ValueError(f"must be at most {MAX_REPO_ID_CHARS} characters")
    _matcher(_REPO_ID, "a repo id: host/<full project path>, host lowercase")(value)
    _host_limits(value.split("/", 1)[0])
    return value


Host = Annotated[str, AfterValidator(_host)]
RepoId = Annotated[str, AfterValidator(_repo_id)]
Glob = Annotated[str, AfterValidator(validate_glob)]
AllowGlob = Annotated[str, AfterValidator(validate_allowlist_glob)]
Globs = Annotated[list[Glob], AfterValidator(_unique)]
Login = Annotated[str, AfterValidator(_matcher(_LOGIN, "an account login"))]
Policy = Annotated[str, AfterValidator(_matcher(_POLICY, "a gatectl policy name"))]


def _account_id(value: str) -> str:
    # schemas/config.json host_account_id maxLength; is_valid_id enforces the same cap.
    if len(value) > MAX_ACCOUNT_KEY_CHARS:
        raise ValueError(f"must be at most {MAX_ACCOUNT_KEY_CHARS} characters")
    return _matcher(_ACCOUNT_ID, "<host>:<account id>")(value)


AccountId = Annotated[str, AfterValidator(_account_id)]
Duration = Annotated[str, AfterValidator(_duration)]
Cmd = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_no_control)]],
    Field(min_length=1),
]
LinePair = Annotated[
    list[Annotated[int, Field(ge=0, le=100000)]], Field(min_length=2, max_length=2)
]
Tier = Annotated[int, Field(ge=0, le=3)]
MaxRounds = Annotated[int, Field(ge=1, le=1000)]
MaxAttempts = Annotated[int, Field(ge=1, le=20)]
MaxConcurrent = Annotated[int, Field(ge=1, le=64)]
Skill = Annotated[str, AfterValidator(_matcher(_SKILL, "a skill name"))]

# --- models ----------------------------------------------------------------------------

_CFG = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Model(BaseModel):
    model_config = _CFG


def _refuse(message: str) -> Callable[[Any], Any]:
    def check(_value: Any) -> Any:
        raise ValueError(message)

    return check


class Me(_Model):
    name: (
        Annotated[str, AfterValidator(_matcher(_ACTOR_NAME, "1 to 64 of A-Za-z0-9._@-"))] | None
    ) = None


class Start(_Model):
    external_authors: Literal["skip", "review"] = "skip"


class Jobs(_Model):
    use_jobsctl: Any = "auto"
    queue: Annotated[str, AfterValidator(_matcher(_QUEUE, "1 to 64 of A-Za-z0-9._-"))] = "reviews"
    pass_env: Annotated[
        list[Annotated[str, AfterValidator(_pass_env_name)]],
        AfterValidator(_unique),
    ] = Field(default_factory=list)

    @field_validator("use_jobsctl")
    @classmethod
    def _tristate(cls, v: Any) -> Any:
        if v == "auto" and isinstance(v, str) or isinstance(v, bool):
            return v
        raise ValueError("must be auto, true or false")


class Review(_Model):
    skill: Skill | None = None
    previous: bool = True


class Tiers(_Model):
    lines: LinePair = Field(default_factory=lambda: [50, 300])
    files: LinePair = Field(default_factory=lambda: [3, 15])
    sensitive_globs: Globs = Field(default_factory=list)
    trusted_authors: Annotated[list[Login], AfterValidator(_unique)] = Field(default_factory=list)
    allow_forks: bool = True


class AutoPost(_Model):
    enabled: bool = False
    policy: Policy = "review-post"


class AutoApprove(_Model):
    enabled: bool = False
    policy: Policy = "review-approve"
    trusted_author_ids: Annotated[list[AccountId], AfterValidator(_unique)] = Field(
        default_factory=list
    )
    paths: Any = Field(default=None, exclude=True)

    _paths_refused = field_validator("paths")(
        _refuse("is per repo only; set it under repos.<id>.auto_approve")
    )


_TRUST_HINT = (
    "an author rule only restricts; to trust an author list <host>:<account id> "
    "in auto_approve.trusted_author_ids"
)


def _author_start(v: Any) -> Any:
    if type(v) is str and v == "skip":
        return v
    raise ValueError(f"must be skip ({_TRUST_HINT})")


def _author_false(v: Any) -> Any:
    if v is False:
        return v
    raise ValueError(f"must be false ({_TRUST_HINT})")


def _author_tier(v: Any) -> Any:
    if type(v) is int and 0 <= v <= 3:
        return v
    raise ValueError("must be an integer from 0 to 3")


class AuthorRule(_Model):
    """One per-author entry (restrict-only, D-23): unset is None, and null is refused."""

    start: Any = None
    auto_post: Any = None
    auto_approve: Any = None
    max_post_tier: Any = None
    max_approve_tier: Any = None

    _start_checked = field_validator("start")(_author_start)
    _false_checked = field_validator("auto_post", "auto_approve")(_author_false)
    _tier_checked = field_validator("max_post_tier", "max_approve_tier")(_author_tier)

    @model_validator(mode="after")
    def _not_empty(self) -> AuthorRule:
        if all(getattr(self, k) is None for k in AUTHOR_KEYS):
            raise ValueError("must set at least one of " + ", ".join(AUTHOR_KEYS))
        return self


class Gate(_Model):
    timeout: Annotated[
        str,
        AfterValidator(_duration_form(_GATE_TIMEOUT, "Ns (1 to 600) or Nm (1 to 10), no 0 lead")),
    ] = "60s"


class Limits(_Model):
    rounds_per_day: Annotated[int, Field(ge=1, le=100000)] | None = 50
    timezone: Annotated[str, AfterValidator(_timezone)] | None = None


class Poll(_Model):
    max_snapshots: Annotated[int, Field(ge=1, le=1000)] = 30
    failure_alert_after: Annotated[int, Field(ge=1, le=1000)] = 3
    recheck_interval: Duration = "1h"
    deadline: Annotated[
        str,
        AfterValidator(
            _duration_form(_POLL_DEADLINE, "5m to 120m, 1h or 2h, or 300s to 7200s (no leading 0)")
        ),
    ] = "20m"
    nudge_gap: Annotated[
        str,
        AfterValidator(_duration_form(_NUDGE_GAP, "1m to 60m, 1h, or 60s to 3600s (no leading 0)")),
    ] = "2m"


class Revert(_Model):
    """The revert detector (#44, D-27): global only, off by default."""

    enabled: bool = False
    window: Annotated[
        str, AfterValidator(_duration_form(_REVERT_WINDOW, "Nd with N from 1 to 90, no 0 lead"))
    ] = "14d"
    settle: Annotated[
        str,
        AfterValidator(
            _duration_form(_REVERT_SETTLE, "0, Nh (1 to 168) or Nd (1 to 7), no 0 lead")
        ),
    ] = "1d"
    interval: Annotated[
        str,
        AfterValidator(_duration_form(_REVERT_INTERVAL, "Nh (1 to 168) or Nd (1 to 7), no 0 lead")),
    ] = "6h"
    max_checks: Annotated[int, Field(ge=1, le=20)] = 3


class Retention(_Model):
    closed: Duration = "90d"
    log: Duration = "180d"


class Cron(_Model):
    schedule: Annotated[
        str,
        Field(max_length=128),
        AfterValidator(
            _matcher(CRON_SCHEDULE, "five cron fields; month and day names only in fields 4 and 5")
        ),
    ] = "*/5 * * * *"
    env_file: (
        Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_env_file)] | None
    ) = None
    nudge: bool = False


def _hook_timeout(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("must be an integer of seconds (1 to 600) or a duration")
    if isinstance(value, int):
        if not 1 <= value <= 600:
            raise ValueError("a bare integer is seconds, 1 to 600")
        return value
    if isinstance(value, str):
        seconds = parse_duration(value)
        if not 0 < seconds <= 600:
            raise ValueError("must be more than 0 and at most 600 seconds")
        return value
    raise ValueError("must be an integer of seconds (1 to 600) or a duration")


class _HookBase(_Model):
    cmd: Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_no_nul)]
    timeout: Any = 30

    _timeout_checked = field_validator("timeout")(_hook_timeout)

    @property
    def timeout_seconds(self) -> float:
        t = self.timeout
        return float(t) if isinstance(t, int) else parse_duration(t)


class Hook(_HookBase):
    async_: bool = Field(default=False, alias="async")


class PreRoundHook(_HookBase):
    async_: Any = Field(default=None, alias="async")

    _async_refused = field_validator("async_")(
        _refuse("is not allowed on a pre-round hook (it may veto, so it cannot be detached)")
    )


class Hooks(_Model):
    pre_round: list[PreRoundHook] = Field(default_factory=list, alias="pre-round")
    post_draft: list[Hook] = Field(default_factory=list, alias="post-draft")
    post_attention: list[Hook] = Field(default_factory=list, alias="post-attention")
    post_post: list[Hook] = Field(default_factory=list, alias="post-post")


def _template_check(hook: str) -> Callable[[Any], Any]:
    def check(value: Any) -> Any:
        try:
            compile_template(hook, value)
        except TemplateError as exc:
            raise ValueError(str(exc)) from None
        return value

    return check


class Templates(_Model):
    """Notification templates (#47, D-25): a global map from a post hook name to a template.

    An unset hook is None (null is refused: it must be a string). ``pre-round`` is a decision
    hook, not a notification, so its key is refused by name.
    """

    post_draft: Any = Field(default=None, alias="post-draft")
    post_attention: Any = Field(default=None, alias="post-attention")
    post_post: Any = Field(default=None, alias="post-post")
    pre_round: Any = Field(default=None, alias="pre-round", exclude=True)

    _draft_checked = field_validator("post_draft")(_template_check("post-draft"))
    _attention_checked = field_validator("post_attention")(_template_check("post-attention"))
    _post_checked = field_validator("post_post")(_template_check("post-post"))
    _pre_refused = field_validator("pre_round")(
        _refuse("is not a notification hook (pre-round decides whether a round starts)")
    )

    def by_hook(self) -> dict[str, str]:
        """The configured templates by post hook name."""
        out: dict[str, str] = {}
        for name in TEMPLATE_HOOKS:
            value = getattr(self, name.replace("-", "_"))
            if value is not None:
                out[name] = value
        return out


# Per-repo overrides. A key that exists only globally is declared as a placeholder that always
# refuses, so the error names the key instead of saying "unknown key".


class RepoTiers(_Model):
    lines: LinePair | None = None
    files: LinePair | None = None
    sensitive_globs: Globs | None = None
    allow_forks: Literal[False] | None = None
    trusted_authors: Any = None

    _trusted_refused = field_validator("trusted_authors")(_refuse("is global only"))

    @field_validator("allow_forks", mode="before")
    @classmethod
    def _bool_only(cls, value: object) -> object:
        # Literal[False] compares by equality, so 0 would pass; the schema allows only false.
        if value is not None and type(value) is not bool:
            raise ValueError("must be false or null")
        return value


class RepoAutoPost(_Model):
    enabled: bool | None = None
    policy: Policy | None = None


class RepoAutoApprove(_Model):
    enabled: bool | None = None
    policy: Policy | None = None
    paths: Annotated[list[AllowGlob], AfterValidator(_unique)] | None = None
    trusted_author_ids: Any = None

    _ids_refused = field_validator("trusted_author_ids")(_refuse("is global only"))


class RepoReview(_Model):
    skill: Skill | None = None


class RepoOverride(_Model):
    max_rounds: MaxRounds | None = None
    max_attempts: MaxAttempts | None = None
    max_concurrent: MaxConcurrent | None = None
    tiers: RepoTiers | None = None
    max_post_tier: Tier | None = None
    max_approve_tier: Tier | None = None
    off_limits: Globs | None = None
    auto_post: RepoAutoPost | None = None
    auto_approve: RepoAutoApprove | None = None
    review: RepoReview | None = None
    include: Any = None
    exclude: Any = None
    start: Any = None

    authors: Any = None
    templates: Any = None

    _global_only = field_validator("include", "exclude", "start", "authors", "templates")(
        _refuse("is global only")
    )


class Settings(_Model):
    """Every config key with its default; the merged global view."""

    hosts: Annotated[list[Host], AfterValidator(_hosts)]
    include: Globs = Field(default_factory=lambda: ["**"])
    exclude: Globs = Field(default_factory=list)
    me: Me = Field(default_factory=Me)
    start: Start = Field(default_factory=Start)
    max_rounds: MaxRounds = 3
    max_concurrent: MaxConcurrent = 2
    max_attempts: MaxAttempts = 2
    jobs: Jobs = Field(default_factory=Jobs)
    review: Review = Field(default_factory=Review)
    tiers: Tiers = Field(default_factory=Tiers)
    off_limits: Globs = Field(default_factory=lambda: list(DEFAULT_OFF_LIMITS))
    max_post_tier: Tier = 1
    max_approve_tier: Tier = 0
    auto_post: AutoPost = Field(default_factory=AutoPost)
    auto_approve: AutoApprove = Field(default_factory=AutoApprove)
    gate: Gate = Field(default_factory=Gate)
    limits: Limits = Field(default_factory=Limits)
    poll: Poll = Field(default_factory=Poll)
    revert: Revert = Field(default_factory=Revert)
    retention: Retention = Field(default_factory=Retention)
    cron: Cron = Field(default_factory=Cron)
    forgectl_cmd: Cmd = Field(default_factory=lambda: ["forgectl"])
    review_run_cmd: Cmd = Field(default_factory=lambda: ["review-run"])
    pr_comment_cmd: Cmd = Field(default_factory=lambda: ["pr-comment"])
    gatectl_cmd: Cmd = Field(default_factory=lambda: ["gatectl"])
    jobsctl_cmd: Cmd = Field(default_factory=lambda: ["jobsctl"])
    hooks: Hooks = Field(default_factory=Hooks)
    templates: Templates = Field(default_factory=Templates)
    authors: dict[AccountId, AuthorRule] = Field(default_factory=dict, max_length=MAX_AUTHORS)
    repos: dict[RepoId, RepoOverride] = Field(default_factory=dict)


# --- effective per-repo settings -------------------------------------------------------


class RepoTiersEffective(_Model):
    lines: list[int]
    files: list[int]
    sensitive_globs: list[str]
    allow_forks: bool


class RepoPolicyEffective(_Model):
    enabled: bool
    policy: str


class RepoAutoApproveEffective(_Model):
    enabled: bool
    policy: str
    paths: list[str]


class RepoSettings(_Model):
    """The settings one repo runs with: global values, then its overrides, then flags."""

    max_rounds: int
    max_attempts: int
    max_concurrent: int
    tiers: RepoTiersEffective
    max_post_tier: int
    max_approve_tier: int
    off_limits: list[str]
    auto_post: RepoPolicyEffective
    auto_approve: RepoAutoApproveEffective
    review_skill: str | None


def _add(base: list[str], extra: list[str]) -> list[str]:
    return base + [g for g in extra if g not in base]


def _effective(s: Settings, repo_id: str | None) -> dict[str, Any]:
    d: dict[str, Any] = {
        "max_rounds": s.max_rounds,
        "max_attempts": s.max_attempts,
        "max_concurrent": s.max_concurrent,
        "tiers": {
            "lines": list(s.tiers.lines),
            "files": list(s.tiers.files),
            "sensitive_globs": list(s.tiers.sensitive_globs),
            "allow_forks": s.tiers.allow_forks,
        },
        "max_post_tier": s.max_post_tier,
        "max_approve_tier": s.max_approve_tier,
        "off_limits": list(s.off_limits),
        "auto_post": {"enabled": s.auto_post.enabled, "policy": s.auto_post.policy},
        "auto_approve": {
            "enabled": s.auto_approve.enabled,
            "policy": s.auto_approve.policy,
            "paths": [],
        },
        "review_skill": s.review.skill,
    }
    r = s.repos.get(repo_id) if repo_id is not None else None
    if r is None:
        return d
    for name in (
        "max_rounds",
        "max_attempts",
        "max_concurrent",
        "max_post_tier",
        "max_approve_tier",
    ):
        if (v := getattr(r, name)) is not None:
            d[name] = v
    if r.off_limits is not None:
        d["off_limits"] = _add(d["off_limits"], r.off_limits)
    if (t := r.tiers) is not None:
        if t.lines is not None:
            d["tiers"]["lines"] = list(t.lines)
        if t.files is not None:
            d["tiers"]["files"] = list(t.files)
        if t.sensitive_globs is not None:
            d["tiers"]["sensitive_globs"] = _add(d["tiers"]["sensitive_globs"], t.sensitive_globs)
        if t.allow_forks is not None:
            d["tiers"]["allow_forks"] = t.allow_forks
    for part, sub in (("auto_post", r.auto_post), ("auto_approve", r.auto_approve)):
        if sub is None:
            continue
        for field in ("enabled", "policy", "paths"):
            if (v := getattr(sub, field, None)) is not None:
                d[part][field] = list(v) if field == "paths" else v
    if r.review is not None and "skill" in r.review.model_fields_set:
        d["review_skill"] = r.review.skill
    return d


def _set_path(
    target: dict[str, Any], path: tuple[str, ...], value: Any, source: str | None = None
) -> None:
    """Set a dotted path, creating missing parents; never replace an existing non-mapping."""
    for i, part in enumerate(path[:-1]):
        if part not in target:
            target[part] = {}
        nxt = target[part]
        if not isinstance(nxt, dict):
            parent = ".".join(path[: i + 1])
            raise ConfigError.one(
                parent,
                f"is not a mapping, so {'.'.join(path)} cannot be set inside it",
                source,
            )
        target = nxt
    target[path[-1]] = value


# Flags on these lists set the global base (already merged into the settings); the repo's own
# additions still add on top, so for_repo must not overlay them again.
_FLAG_BASE_LISTS = {("off_limits",), ("tiers", "sensitive_globs")}


def _flag_target(d: Mapping[str, Any], path: tuple[str, ...]) -> tuple[str, ...] | None:
    """Where a flag lands in a per-repo view; None when the view has no such key."""
    if path == ("review", "skill"):
        return ("review_skill",)
    if path[0] not in d:
        return None
    head = d[path[0]]
    if not isinstance(head, dict):
        return path if len(path) == 1 else None
    if len(path) == 2 and path[1] in head:
        return path
    return None


def _repo_view(settings: Settings, flags: Mapping[str, Any], repo_id: str | None) -> dict[str, Any]:
    d = _effective(settings, repo_id)
    for key, value in flags.items():
        path = tuple(key.split("."))
        if path in _FLAG_BASE_LISTS:
            continue
        if (target := _flag_target(d, path)) is not None:
            _set_path(d, target, copy.deepcopy(value))
    return d


@dataclass(frozen=True)
class LoadedConfig:
    settings: Settings
    sources: tuple[Path, ...]
    sha256: str
    flags: Mapping[str, Any]

    def for_repo(self, repo_id: str | None) -> RepoSettings:
        """Settings for ``repo_id`` (exact canonical id; unknown ids get the global values)."""
        return RepoSettings.model_validate(_repo_view(self.settings, self.flags, repo_id))


# --- environment layer -----------------------------------------------------------------


def _env_int(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,18}", text):
        raise ValueError("must be a decimal integer")
    return int(text)


def _env_bool(text: str) -> bool:
    if text.lower() not in {"true", "false"}:
        raise ValueError("must be true or false")
    return text.lower() == "true"


def _env_tristate(text: str) -> Any:
    return text if text == "auto" else _env_bool(text)


def _env_str(text: str) -> str:
    return text


def _env_nullable(text: str) -> str | None:
    return text or None


_ENV_KEYS: dict[tuple[str, ...], Callable[[str], Any]] = {
    ("me", "name"): _env_str,
    ("max_rounds",): _env_int,
    ("max_concurrent",): _env_int,
    ("max_attempts",): _env_int,
    ("jobs", "use_jobsctl"): _env_tristate,
    ("jobs", "queue"): _env_str,
    ("review", "skill"): _env_nullable,
    ("review", "previous"): _env_bool,
    ("poll", "max_snapshots"): _env_int,
    ("poll", "failure_alert_after"): _env_int,
    ("poll", "recheck_interval"): _env_str,
    ("poll", "deadline"): _env_str,
    ("poll", "nudge_gap"): _env_str,
    ("retention", "closed"): _env_str,
    ("retention", "log"): _env_str,
    ("cron", "schedule"): _env_str,
    ("cron", "env_file"): _env_nullable,
    ("cron", "nudge"): _env_bool,
}


def _top_level_keys() -> set[str]:
    return {(f.alias or n) for n, f in Settings.model_fields.items()}


def _env_layer(env: Mapping[str, str]) -> list[tuple[tuple[str, ...], Any, str]]:
    top = _top_level_keys()
    out: list[tuple[tuple[str, ...], Any, str]] = []
    for name in sorted(env):
        if not name.startswith(ENV_PREFIX):
            continue
        parts = tuple(name[len(ENV_PREFIX) :].lower().split("__"))
        if parts[0] not in top:
            continue  # REVIEW_WATCH_HOOK, _ID, _OBJECT_TYPE, _LIVE and unrelated names
        key = ".".join(parts)
        coerce = _ENV_KEYS.get(parts)
        if coerce is None:
            raise ConfigError.one(
                key,
                "cannot be set from the environment (only scalar, non-safety keys can)",
                f"environment variable {name}",
            )
        try:
            out.append((parts, coerce(env[name]), f"environment variable {name}"))
        except ValueError as exc:
            raise ConfigError.one(key, str(exc), f"environment variable {name}") from None
    return out


# --- files -----------------------------------------------------------------------------


def _euid() -> int:
    return os.geteuid()


def _os_username() -> str:
    try:
        return pwd.getpwuid(_euid()).pw_name
    except KeyError:
        return "unknown"


def _check_owner_and_mode(st: os.stat_result, what: str, path: Path) -> None:
    if st.st_uid != _euid():
        raise ConfigError.file(path, f"{what} is not owned by the current user")
    if st.st_mode & stat.S_IWOTH:
        raise ConfigError.file(path, f"{what} is writable by other users; refusing to read it")


def _check_dir(path: Path) -> bool:
    """True when ``path`` is a usable directory; False when it does not exist."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ConfigError.file(path, f"cannot read the directory: {exc.strerror}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise ConfigError.file(path, "is not a directory")
    _check_owner_and_mode(st, "the directory", path)
    return True


def _read_file(path: Path) -> str:
    """Read a config file: regular file (symlinks followed), mine, not world-writable, small."""
    try:
        real = Path(os.path.realpath(path, strict=True))
        pre = os.stat(real)
    except (OSError, RuntimeError) as exc:
        reason = getattr(exc, "strerror", None) or str(exc)
        raise ConfigError.file(path, f"cannot read the file: {reason}") from None
    if not stat.S_ISREG(pre.st_mode):
        raise ConfigError.file(path, "is not a regular file")
    try:
        parent = os.stat(real.parent)
    except OSError as exc:
        raise ConfigError.file(path, f"cannot read the file's directory: {exc.strerror}") from None
    if parent.st_mode & stat.S_IWOTH and not parent.st_mode & stat.S_ISVTX:
        raise ConfigError.file(
            path,
            "the directory that holds the file is writable by other users; refusing to read it",
        )
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise ConfigError.file(path, f"cannot read the file: {exc.strerror}") from None
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (pre.st_dev, pre.st_ino) or not stat.S_ISREG(st.st_mode):
            raise ConfigError.file(path, "changed while it was being opened")
        _check_owner_and_mode(st, "the file", path)
        if st.st_size > MAX_FILE_BYTES:
            raise ConfigError.file(path, f"is larger than {MAX_FILE_BYTES} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise ConfigError.file(path, f"is larger than {MAX_FILE_BYTES} bytes")
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError.file(path, "is not valid UTF-8") from None


class _YamlRefusal(yaml.YAMLError):
    pass


class _Loader(yaml.SafeLoader):
    """SafeLoader without aliases, merge keys, duplicate keys or non-string keys."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            mark = self.peek_event().start_mark
            raise _YamlRefusal(f"aliases are not allowed (line {mark.line + 1})")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, _ in node.value:
            line = key_node.start_mark.line + 1
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise _YamlRefusal(f"merge keys (<<) are not allowed (line {line})")
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, str):
                raise _YamlRefusal(
                    f"mapping keys must be a string, got {type(key).__name__} (line {line})"
                )
            if key in seen:
                raise _YamlRefusal(f"duplicate key {key!r} (line {line})")
            seen.add(key)
        return super().construct_mapping(node, deep)


def _yaml_problem(exc: yaml.YAMLError) -> str:
    """The problem text and position of a YAML error, never the source snippet."""
    if isinstance(exc, yaml.MarkedYAMLError):
        parts = [exc.context, exc.problem or "invalid syntax"]
        text = " ".join(" ".join(str(x) for x in parts if x).split())
        mark = exc.problem_mark
        if mark is not None:
            text += f" (line {mark.line + 1}, column {mark.column + 1})"
        return text
    return " ".join(str(exc).split())


def _parse_file(path: Path) -> dict[str, Any]:
    text = _read_file(path)
    try:
        doc = yaml.load(text, Loader=_Loader)  # noqa: S506 - restricted SafeLoader subclass
    except RecursionError:
        raise ConfigError.file(path, "is nested too deeply") from None
    except yaml.YAMLError as exc:
        raise ConfigError.file(path, f"invalid YAML: {_yaml_problem(exc)}") from None
    except (ValueError, OverflowError, TypeError):
        # An invalid date, an oversized integer, a bad !!int: the text is not echoed.
        raise ConfigError.file(path, "invalid YAML: a value cannot be constructed") from None
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise ConfigError.file(path, "the top level must be a mapping")
    return doc


def default_config_dir(env: Mapping[str, str]) -> Path:
    """``$XDG_CONFIG_HOME/review-watch`` (absolute only) or ``~/.config/review-watch``."""
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = env.get("HOME")
        if not home or not os.path.isabs(home):
            try:
                home = pwd.getpwuid(_euid()).pw_dir
            except KeyError:
                raise ConfigError.one(
                    "HOME", "is unset and the current user has no home directory entry"
                ) from None
        base = Path(home) / ".config"
    return base / TOOL


def _dropins(directory: Path) -> list[Path]:
    if not _check_dir(directory):
        return []
    try:
        listing = os.listdir(directory)
    except OSError as exc:
        raise ConfigError.file(directory, f"cannot list the directory: {exc.strerror}") from None
    names = sorted(n for n in listing if n.endswith(".yaml") and not n.startswith("."))
    if len(names) > MAX_DROPINS:
        raise ConfigError.file(directory, f"too many drop-ins (more than {MAX_DROPINS})")
    return [directory / n for n in names]


# --- merge and validation --------------------------------------------------------------

Provenance = dict[tuple[Any, ...], str]


def _merge(
    base: dict[str, Any],
    over: Mapping[str, Any],
    source: str,
    prov: Provenance,
    path: tuple[str, ...] = (),
) -> None:
    for key, value in over.items():
        here = (*path, key)
        current = base.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            _merge(current, value, source, prov, here)
        elif path == ("hooks",) and isinstance(value, list) and isinstance(current, list):
            # Hooks append: remember which file holds each entry so an error blames that file.
            for i in range(len(current)):
                prov.setdefault((*here, i), _source(prov, (*here, i)) or source)
            for j in range(len(value)):
                prov[(*here, len(current) + j)] = source
            base[key] = current + copy.deepcopy(value)
            prov[here] = source
        else:
            base[key] = copy.deepcopy(value)
            prov[here] = source


_SAFE_PART = re.compile(r"[A-Za-z0-9_.:/@+=-]{1,300}")
MAX_KEY_PART = 64


def _safe_part(p: str) -> str:
    """A key part for a message: itself when plain, else ASCII-escaped and cut."""
    if _SAFE_PART.fullmatch(p):
        return p
    return ascii(p)[:MAX_KEY_PART]


def _key(loc: tuple[Any, ...]) -> str:
    parts = list(loc)
    if parts and parts[-1] == "[key]":
        parts.pop()
    out = ""
    for i, p in enumerate(parts):
        if isinstance(p, str):
            p = _safe_part(p)
        if isinstance(p, int) or (i == 1 and parts[0] == "repos"):
            out += f"[{p}]"
        elif i == 1 and parts[0] == "authors" and not _ACCOUNT_ID.fullmatch(p):
            out += f"[{p}]"
        else:
            out += p if i == 0 else f".{p}"
    return out or "(config)"


def _source(prov: Provenance, loc: tuple[Any, ...]) -> str | None:
    for n in range(len(loc), 0, -1):
        if (src := prov.get(tuple(loc[:n]))) is not None:
            return src
    return None


def _blame_source(prov: Provenance, loc: tuple[Any, ...], blame: tuple[Any, ...]) -> str | None:
    """A flag that set the failing key itself is the cause; otherwise blame the blamed key."""
    own = prov.get(loc)
    if own is not None and own.startswith("flag "):
        return own
    return _source(prov, blame)


def _describe(err: Mapping[str, Any]) -> str:
    kind = err["type"]
    if kind == "missing":
        return "required"
    if kind == "extra_forbidden":
        return "unknown key"
    if kind == "value_error":
        return str(err["ctx"]["error"])
    return str(err["msg"])


def _cross_check(s: Settings) -> list[tuple[tuple[Any, ...], str, tuple[Any, ...]]]:
    """Cross-field and per-repo rules of docs/interface.md, Config validation.

    Each result is (key location, message, location whose source is blamed).
    """
    out: list[tuple[tuple[Any, ...], str, tuple[Any, ...]]] = []

    def add(loc: tuple[Any, ...], msg: str, blame: tuple[Any, ...] | None = None) -> None:
        out.append((loc, msg, loc if blame is None else blame))

    for name, pair in (("lines", s.tiers.lines), ("files", s.tiers.files)):
        if pair[0] > pair[1]:
            add(("tiers", name), "[0] may not exceed [1]")
    if s.auto_approve.enabled and not s.auto_post.enabled:
        # The cause is usually the explicit auto_post.enabled: blame the file that sets it.
        explicit = "enabled" in s.auto_post.model_fields_set
        add(
            ("auto_approve", "enabled"),
            "needs auto_post.enabled",
            ("auto_post", "enabled") if explicit else None,
        )
    if s.authors:
        for i, h in enumerate(s.hosts):
            if ":" in h:
                add(
                    ("hosts", i),
                    "has a port, so no authors key can name it and every request there "
                    "would be skipped; remove the port or empty authors",
                    ("authors",),
                )
    for aid, a in s.authors.items():
        base = ("authors", aid)
        if aid.partition(":")[0] not in s.hosts:
            add(base, "the host part is not one of hosts (an entry for it could never match)")
        for name in ("max_post_tier", "max_approve_tier"):
            v = getattr(a, name)
            if v is not None and v > getattr(s, name):
                add(
                    (*base, name),
                    f"is looser than the global value {getattr(s, name)}; {_TRUST_HINT}",
                )
    for rid, r in s.repos.items():
        base = ("repos", rid)
        if (t := r.tiers) is not None:
            for name in ("lines", "files"):
                pair = getattr(t, name)
                if pair is None:
                    continue
                if pair[0] > pair[1]:
                    add((*base, "tiers", name), "[0] may not exceed [1]")
                    continue
                limit = getattr(s.tiers, name)
                for i in (0, 1):
                    if pair[i] > limit[i]:
                        add(
                            (*base, "tiers", name, i),
                            f"is looser than the global value {limit[i]}; "
                            "a per-repo value may only be lower or equal",
                        )
        for name in ("max_post_tier", "max_approve_tier"):
            v = getattr(r, name)
            if v is not None and v > getattr(s, name):
                add(
                    (*base, name),
                    f"is looser than the global value {getattr(s, name)}; "
                    "a per-repo value may only be lower or equal",
                )
        eff = _effective(s, rid)
        if eff["auto_approve"]["enabled"] and not eff["auto_post"]["enabled"]:
            if r.auto_approve is not None and r.auto_approve.enabled:
                add((*base, "auto_approve", "enabled"), "needs auto_post.enabled for this repo")
            elif r.auto_post is not None and r.auto_post.enabled is not None:
                add((*base, "auto_post", "enabled"), "auto_approve.enabled needs auto_post.enabled")
    return out


def _validate(raw: dict[str, Any], prov: Provenance, hint: str) -> Settings:
    try:
        settings = Settings.model_validate(raw)
    except ValidationError as exc:
        problems = []
        for err in exc.errors():
            loc = tuple(err["loc"])
            msg = _describe(err)
            if err["type"] == "missing" and loc == ("hosts",):
                msg += f" (list the hosts to poll in {ascii(hint)})"
            problems.append(Problem(_key(loc), msg, _source(prov, loc)))
        raise ConfigError(problems) from None
    found = _cross_check(settings)
    if found:
        raise ConfigError(
            [Problem(_key(loc), msg, _blame_source(prov, loc, blame)) for loc, msg, blame in found]
        )
    if settings.me.name is None:
        name = _os_username()
        if not _ACTOR_NAME.fullmatch(name):
            raise ConfigError.one(
                "me.name",
                f"the OS username {name!r} is not a valid actor name; set me.name",
                "default",
            )
        settings = settings.model_copy(update={"me": Me(name=name)})
    return settings


def _check_flags(settings: Settings, flags: Mapping[str, Any]) -> None:
    """Refuse flags a per-repo view cannot take, and flags that break a repo's effective state."""
    base = _effective(settings, None)
    for key in flags:
        path = tuple(key.split("."))
        if path in _FLAG_BASE_LISTS or path == ("review", "skill"):
            continue
        if path[0] in base and _flag_target(base, path) is None:
            what = (
                "a whole section cannot be set by a flag; set its keys one by one"
                if len(path) == 1
                else "is global only and cannot be set by a flag"
            )
            raise ConfigError.one(key, what, f"flag {key}")
    for rid in [None, *settings.repos]:
        view = _repo_view(settings, flags, rid)
        if view["auto_approve"]["enabled"] and not view["auto_post"]["enabled"]:
            # The flags changed the repo's effective state; blame the flag that did it.
            blame = next(
                (k for k in ("auto_post.enabled", "auto_approve.enabled") if k in flags),
                "auto_approve.enabled",
            )
            where = "" if rid is None else " for repo " + ascii(rid)
            raise ConfigError.one(
                blame,
                f"leaves auto_approve.enabled on without auto_post.enabled{where}",
                f"flag {blame}",
            )
        try:
            RepoSettings.model_validate(view)
        except ValidationError:
            raise ConfigError.one(
                "(flags)", "the flags leave a repo with invalid effective settings"
            ) from None


def _digest(settings: Settings) -> str:
    """SHA-256 of the merged global settings (me.name filled in) and which repo fields are set."""
    canonical = json.dumps(
        {
            "settings": settings.model_dump(mode="json"),
            "repos_set": {
                rid: r.model_dump(mode="json", exclude_unset=True)
                for rid, r in settings.repos.items()
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_config(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    flags: Mapping[str, Any] | None = None,
) -> LoadedConfig:
    """Load, merge and validate the config.

    ``path`` is the ``--config`` file (only that file is read, no drop-ins); without it the
    default ``config.yaml`` and ``config.d/*.yaml`` are read. ``env`` defaults to
    ``os.environ``. ``flags`` maps dotted config keys to values given on the command line.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    files: list[Path] = []
    if path is not None:
        if str(path) == "":
            raise ConfigError.one("--config", "must not be empty")
        explicit = Path(path)
        if not os.path.lexists(explicit):
            raise ConfigError.file(explicit, "the --config file does not exist")
        files = [explicit]
        hint = str(explicit)
    else:
        directory = default_config_dir(environ)
        main = directory / "config.yaml"
        hint = str(main)
        _check_dir(directory)
        if os.path.lexists(main):
            files.append(main)
        files += _dropins(directory / "config.d")
    raw: dict[str, Any] = {}
    prov: Provenance = {}
    for f in files:
        _merge(raw, _parse_file(f), str(f), prov)
    for parts, value, source in _env_layer(environ):
        _set_path(raw, parts, value, source)
        prov[parts] = source
    flag_map = copy.deepcopy(dict(flags or {}))
    for key in flag_map:
        if key in ("authors", "templates", "revert") or key.startswith(
            ("authors.", "templates.", "revert.")
        ):  # safety keys: nothing a flag or the environment sets may turn the detector on
            raise ConfigError.one(key, "is global only and cannot be set by a flag", f"flag {key}")
    for key, value in flag_map.items():
        parts = tuple(key.split("."))
        _set_path(raw, parts, copy.deepcopy(value), f"flag {key}")
        prov[parts] = f"flag {key}"
    settings = _validate(raw, prov, hint)
    _check_flags(settings, flag_map)
    return LoadedConfig(settings, tuple(files), _digest(settings), flag_map)
