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
)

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
    key: str
    message: str
    source: str | None = None

    def __str__(self) -> str:
        where = f" (in {self.source})" if self.source else ""
        return f"{self.key}: {self.message}{where}"


class ConfigError(Exception):
    """Invalid config: exit 2 ``config_invalid`` with ``details.key`` set to ``key``."""

    def __init__(self, problems: list[Problem]) -> None:
        self.problems = problems
        super().__init__("; ".join(str(p) for p in problems))

    @classmethod
    def one(cls, key: str, message: str, source: str | None = None) -> ConfigError:
        return cls([Problem(key, message, source)])

    @property
    def key(self) -> str:
        return self.problems[0].key

    @property
    def message(self) -> str:
        return self.problems[0].message

    def details(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "problems": [
                {"key": p.key, "message": p.message, "source": p.source} for p in self.problems
            ],
        }


# --- value grammars --------------------------------------------------------------------
# TODO(#4): the host, repo id, login, policy name and account id grammars below are local
# stand-ins copied from schemas/defs.json; replace them with the identifier grammars of #4.

_HOST_RE = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
_HOST = re.compile(_HOST_RE)
_REPO_ID = re.compile(_HOST_RE + r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)+")
_LOGIN = re.compile(r"[A-Za-z0-9._@-]{1,256}")
_POLICY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ACCOUNT_ID = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?:[A-Za-z0-9][A-Za-z0-9:/_=.+-]{0,127}")
_QUEUE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SKILL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_ACTOR_NAME = re.compile(r"[A-Za-z0-9._@-]{1,64}")
_CRON = re.compile(r"[0-9A-Za-z*/,-]+(?: [0-9A-Za-z*/,-]+){4}")
_TZ = re.compile(r"[A-Za-z0-9._/+-]{1,64}")
_DURATION = re.compile(r"([0-9]{1,9})(ms|s|m|h|d)")
_GLOB_CHARS = re.compile(r"[A-Za-z0-9._*?/:@+-]+")
_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _short(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _matcher(regex: re.Pattern[str], what: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not regex.fullmatch(value):
            raise ValueError(f"must be {what}")
        return value

    return check


def validate_glob(pattern: str) -> str:
    """Validate a repo-id or path glob (docs/interface.md, Path matching); return it."""
    if not pattern:
        raise ValueError("must not be empty")
    if len(pattern) > 256:
        raise ValueError("must be at most 256 characters")
    if any(c in pattern for c in "[]{}\\"):
        raise ValueError(
            "contains [ ] { } or backslash, which are not allowed "
            "(there is no bracket class, alternation or escape)"
        )
    if not _GLOB_CHARS.fullmatch(pattern):
        bad = next(c for c in pattern if not _GLOB_CHARS.fullmatch(c))
        raise ValueError(
            f"contains the disallowed character {bad!r} (allowed: letters, digits and ._*?/:@+-)"
        )
    if pattern.startswith("/"):
        raise ValueError("must not start with /")
    segments = pattern.split("/")
    if "" in segments:
        raise ValueError("must not have an empty segment (a trailing / or //)")
    if any(s in {".", ".."} for s in segments):
        raise ValueError("must not have a . or .. segment")
    for seg in segments:
        if "**" in seg and seg != "**":
            raise ValueError("** is allowed only as a whole segment")
        if seg != "**" and seg.count("*") > 3:
            raise ValueError("a segment may have at most three *")
    if segments.count("**") > 3:
        raise ValueError("at most three ** segments are allowed")
    return pattern


def _path_with_slash(pattern: str) -> str:
    validate_glob(pattern)
    if "/" not in pattern:
        raise ValueError("every auto_approve.paths entry must contain a /")
    return pattern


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


def _bounded_duration(low: float, high: float, whole_seconds: bool) -> Callable[[str], str]:
    def check(value: str) -> str:
        seconds = parse_duration(value)
        if not low <= seconds <= high:
            raise ValueError(f"must be between {low:g}s and {high:g}s")
        if whole_seconds and seconds != int(seconds):
            raise ValueError("must be a whole number of seconds")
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


Host = Annotated[str, AfterValidator(_matcher(_HOST, "a lowercase host name, optional :port"))]
RepoId = Annotated[
    str, AfterValidator(_matcher(_REPO_ID, "a repo id: host/<full project path>, host lowercase"))
]
Glob = Annotated[str, AfterValidator(validate_glob)]
Globs = Annotated[list[Glob], AfterValidator(_unique)]
Login = Annotated[str, AfterValidator(_matcher(_LOGIN, "an account login"))]
Policy = Annotated[str, AfterValidator(_matcher(_POLICY, "a gatectl policy name"))]
AccountId = Annotated[str, AfterValidator(_matcher(_ACCOUNT_ID, "<host>:<account id>"))]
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
        list[Annotated[str, AfterValidator(_matcher(_ENV_NAME, "an environment variable name"))]],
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


class Gate(_Model):
    timeout: Annotated[str, AfterValidator(_bounded_duration(1, 600, True))] = "60s"


class Limits(_Model):
    rounds_per_day: Annotated[int, Field(ge=1, le=100000)] | None = 50
    timezone: Annotated[str, AfterValidator(_timezone)] | None = None


class Poll(_Model):
    max_snapshots: Annotated[int, Field(ge=1, le=1000)] = 30
    failure_alert_after: Annotated[int, Field(ge=1, le=1000)] = 3
    recheck_interval: Duration = "1h"
    deadline: Annotated[str, AfterValidator(_bounded_duration(300, 7200, False))] = "20m"


class Retention(_Model):
    closed: Duration = "90d"
    log: Duration = "180d"


class Cron(_Model):
    schedule: Annotated[
        str,
        Field(max_length=128),
        AfterValidator(_matcher(_CRON, "five fields of [0-9*/,-] or month and day names")),
    ] = "*/5 * * * *"
    env_file: (
        Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_env_file)] | None
    ) = None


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


# Per-repo overrides. A key that exists only globally is declared as a placeholder that always
# refuses, so the error names the key instead of saying "unknown key".


class RepoTiers(_Model):
    lines: LinePair | None = None
    files: LinePair | None = None
    sensitive_globs: Globs | None = None
    allow_forks: Literal[False] | None = None
    trusted_authors: Any = None

    _trusted_refused = field_validator("trusted_authors")(_refuse("is global only"))


class RepoAutoPost(_Model):
    enabled: bool | None = None
    policy: Policy | None = None


class RepoAutoApprove(_Model):
    enabled: bool | None = None
    policy: Policy | None = None
    paths: (
        Annotated[list[Annotated[str, AfterValidator(_path_with_slash)]], AfterValidator(_unique)]
        | None
    ) = None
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

    _global_only = field_validator("include", "exclude", "start")(_refuse("is global only"))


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
    retention: Retention = Field(default_factory=Retention)
    cron: Cron = Field(default_factory=Cron)
    forgectl_cmd: Cmd = Field(default_factory=lambda: ["forgectl"])
    review_run_cmd: Cmd = Field(default_factory=lambda: ["review-run"])
    pr_comment_cmd: Cmd = Field(default_factory=lambda: ["pr-comment"])
    gatectl_cmd: Cmd = Field(default_factory=lambda: ["gatectl"])
    jobsctl_cmd: Cmd = Field(default_factory=lambda: ["jobsctl"])
    hooks: Hooks = Field(default_factory=Hooks)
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


def _set_path(target: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    for part in path[:-1]:
        nxt = target.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            target[part] = nxt
        target = nxt
    target[path[-1]] = value


@dataclass(frozen=True)
class LoadedConfig:
    settings: Settings
    sources: tuple[Path, ...]
    sha256: str
    flags: Mapping[str, Any]

    def for_repo(self, repo_id: str | None) -> RepoSettings:
        """Settings for ``repo_id`` (exact canonical id; unknown ids get the global values)."""
        d = _effective(self.settings, repo_id)
        for key, value in self.flags.items():
            path = tuple(key.split("."))
            if path == ("review", "skill"):
                path = ("review_skill",)
            if path[0] in d and (len(path) == 1 or isinstance(d[path[0]], dict)):
                _set_path(d, path, copy.deepcopy(value))
        return RepoSettings.model_validate(d)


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
    ("retention", "closed"): _env_str,
    ("retention", "log"): _env_str,
    ("cron", "schedule"): _env_str,
    ("cron", "env_file"): _env_nullable,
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
        raise ConfigError.one(str(path), f"{what} is not owned by the current user")
    if st.st_mode & stat.S_IWOTH:
        raise ConfigError.one(str(path), f"{what} is writable by other users; refusing to read it")


def _check_dir(path: Path) -> bool:
    """True when ``path`` is a usable directory; False when it does not exist."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ConfigError.one(str(path), f"cannot read the directory: {exc.strerror}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise ConfigError.one(str(path), "is not a directory")
    _check_owner_and_mode(st, "the directory", path)
    return True


def _read_file(path: Path) -> str:
    """Read a config file: regular file (symlinks followed), mine, not world-writable, small."""
    try:
        real = Path(os.path.realpath(path, strict=True))
        pre = os.stat(real)
    except (OSError, RuntimeError) as exc:
        reason = getattr(exc, "strerror", None) or str(exc)
        raise ConfigError.one(str(path), f"cannot read the file: {reason}") from None
    if not stat.S_ISREG(pre.st_mode):
        raise ConfigError.one(str(path), "is not a regular file")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise ConfigError.one(str(path), f"cannot read the file: {exc.strerror}") from None
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (pre.st_dev, pre.st_ino) or not stat.S_ISREG(st.st_mode):
            raise ConfigError.one(str(path), "changed while it was being opened")
        _check_owner_and_mode(st, "the file", path)
        if st.st_size > MAX_FILE_BYTES:
            raise ConfigError.one(str(path), f"is larger than {MAX_FILE_BYTES} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise ConfigError.one(str(path), f"is larger than {MAX_FILE_BYTES} bytes")
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError.one(str(path), "is not valid UTF-8") from None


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


def _parse_file(path: Path) -> dict[str, Any]:
    text = _read_file(path)
    try:
        doc = yaml.load(text, Loader=_Loader)  # noqa: S506 - restricted SafeLoader subclass
    except RecursionError:
        raise ConfigError.one(str(path), "is nested too deeply") from None
    except yaml.YAMLError as exc:
        detail = " ".join(str(exc).split())
        raise ConfigError.one(str(path), f"invalid YAML: {detail}") from None
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise ConfigError.one(str(path), "the top level must be a mapping")
    return doc


def default_config_dir(env: Mapping[str, str]) -> Path:
    """``$XDG_CONFIG_HOME/review-watch`` (absolute only) or ``~/.config/review-watch``."""
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = env.get("HOME")
        if not home or not os.path.isabs(home):
            home = pwd.getpwuid(_euid()).pw_dir
        base = Path(home) / ".config"
    return base / TOOL


def _dropins(directory: Path) -> list[Path]:
    if not _check_dir(directory):
        return []
    names = sorted(
        n for n in os.listdir(directory) if n.endswith(".yaml") and not n.startswith(".")
    )
    if len(names) > MAX_DROPINS:
        raise ConfigError.one(str(directory), f"too many drop-ins (more than {MAX_DROPINS})")
    return [directory / n for n in names]


# --- merge and validation --------------------------------------------------------------

Provenance = dict[tuple[str, ...], str]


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
            base[key] = current + copy.deepcopy(value)
            prov[here] = source
        else:
            base[key] = copy.deepcopy(value)
            prov[here] = source


def _key(loc: tuple[Any, ...]) -> str:
    parts = list(loc)
    if parts and parts[-1] == "[key]":
        parts.pop()
    out = ""
    for i, p in enumerate(parts):
        if isinstance(p, int) or (i == 1 and parts[0] == "repos"):
            out += f"[{p}]"
        else:
            out += p if i == 0 else f".{p}"
    return out or "(config)"


def _source(prov: Provenance, loc: tuple[Any, ...]) -> str | None:
    for n in range(len(loc), 0, -1):
        if (src := prov.get(tuple(loc[:n]))) is not None:
            return src
    return None


def _describe(err: Mapping[str, Any]) -> str:
    kind = err["type"]
    if kind == "missing":
        return "required"
    if kind == "extra_forbidden":
        return "unknown key"
    if kind == "value_error":
        msg = str(err["ctx"]["error"])
    else:
        msg = str(err["msg"])
    return f"{msg} (got {_short(err.get('input'))})"


def _cross_check(s: Settings) -> list[tuple[tuple[Any, ...], str]]:
    """Cross-field and per-repo rules of docs/interface.md, Config validation."""
    out: list[tuple[tuple[Any, ...], str]] = []
    for name, pair in (("lines", s.tiers.lines), ("files", s.tiers.files)):
        if pair[0] > pair[1]:
            out.append((("tiers", name), f"[0] may not exceed [1] (got {pair})"))
    if s.auto_approve.enabled and not s.auto_post.enabled:
        out.append((("auto_approve", "enabled"), "needs auto_post.enabled"))
    for rid, r in s.repos.items():
        base = ("repos", rid)
        if (t := r.tiers) is not None:
            for name in ("lines", "files"):
                pair = getattr(t, name)
                if pair is None:
                    continue
                if pair[0] > pair[1]:
                    out.append(((*base, "tiers", name), f"[0] may not exceed [1] (got {pair})"))
                    continue
                limit = getattr(s.tiers, name)
                for i in (0, 1):
                    if pair[i] > limit[i]:
                        out.append(
                            (
                                (*base, "tiers", name, i),
                                f"{pair[i]} is looser than the global {limit[i]}; "
                                "a per-repo value may only be lower or equal",
                            )
                        )
        for name in ("max_post_tier", "max_approve_tier"):
            v = getattr(r, name)
            if v is not None and v > getattr(s, name):
                out.append(
                    (
                        (*base, name),
                        f"{v} is looser than the global {getattr(s, name)}; "
                        "a per-repo value may only be lower or equal",
                    )
                )
        eff = _effective(s, rid)
        if eff["auto_approve"]["enabled"] and not eff["auto_post"]["enabled"]:
            if r.auto_approve is not None and r.auto_approve.enabled:
                out.append(
                    ((*base, "auto_approve", "enabled"), "needs auto_post.enabled for this repo")
                )
            elif r.auto_post is not None and r.auto_post.enabled is not None:
                out.append(
                    (
                        (*base, "auto_post", "enabled"),
                        "auto_approve.enabled needs auto_post.enabled",
                    )
                )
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
                msg += f" (list the hosts to poll in {hint})"
            problems.append(Problem(_key(loc), msg, _source(prov, loc)))
        raise ConfigError(problems) from None
    found = _cross_check(settings)
    if found:
        raise ConfigError([Problem(_key(loc), msg, _source(prov, loc)) for loc, msg in found])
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
        explicit = Path(path)
        if not os.path.lexists(explicit):
            raise ConfigError.one("--config", f"{explicit} does not exist")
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
        _set_path(raw, parts, value)
        prov[parts] = source
    flag_map = dict(flags or {})
    for key, value in flag_map.items():
        parts = tuple(key.split("."))
        _set_path(raw, parts, copy.deepcopy(value))
        prov[parts] = f"flag {key}"
    settings = _validate(raw, prov, hint)
    canonical = json.dumps(settings.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return LoadedConfig(settings, tuple(files), digest, flag_map)
