"""Load and validate the live sandbox settings; the one place that decides a live run may start.

Nothing here infers a target. A live run needs, all explicit: ``REVIEW_WATCH_LIVE=1``, a settings
file named by ``REVIEW_WATCH_LIVE_CONFIG`` that names each sandbox repo and host, and
``REVIEW_WATCH_LIVE_CONFIRM_REPOS`` listing the same repos again (a second key). Every failure is a
``LiveRefusal`` that names what is missing and never shows a token.
"""

from __future__ import annotations

import errno
import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ENV_OPT_IN = "REVIEW_WATCH_LIVE"
ENV_CONFIG = "REVIEW_WATCH_LIVE_CONFIG"
ENV_CONFIRM = "REVIEW_WATCH_LIVE_CONFIRM_REPOS"
CI_VARIABLES = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "JENKINS_URL",
    "TF_BUILD",
    "CIRCLECI",
    "TRAVIS",
    "TEAMCITY_VERSION",
    "BITBUCKET_BUILD_NUMBER",
    "DRONE",
    "APPVEYOR",
    "CODEBUILD_BUILD_ID",
)
MAX_CONFIG_BYTES = 64 * 1024

MAX_BILLED_RUNS_CAP = 10
MAX_USD_CAP = 50.0
MAX_SECONDS_CAP = 4 * 3600

TOOL_NAMES = frozenset(
    {"forgectl", "review_run", "pr_comment", "jobsctl", "gatectl", "agent_spawn", "gh", "glab"}
)
# Never a configured tool: the live suite must not reach these through a settings entry.
_REFUSED_TOOL_BASENAMES = frozenset(
    {
        "crontab", "tmux", "ssh-add", "launchctl", "sh", "bash", "zsh", "dash", "ksh", "fish",
        "csh", "tcsh", "env", "nohup", "sudo", "doas", "xargs", "busybox", "osascript", "awk",
        "gawk", "node", "nodejs", "deno", "bun", "php", "lua", "tclsh", "expect", "osacompile",
    }
)  # fmt: skip
_INTERPRETER = re.compile(r"(python|pypy|perl|ruby|php|lua|node)[0-9.]*", re.IGNORECASE)

_REPO = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_ENV_NAME = re.compile(r"RW_LIVE_[A-Z0-9_]{1,50}")
# Every variable `LiveWorld.env()` sets or a tool reads for credentials; no configured name may be
# one of these (the RW_LIVE_ prefix already keeps them apart, this says so explicitly).
RESERVED_ENV = frozenset(
    {
        "HOME", "PATH", "LANG", "LC_ALL", "TZ", "GH_TOKEN", "GITLAB_TOKEN", "GITHUB_TOKEN",
        "ANTHROPIC_API_KEY", "TMUX_TMPDIR", "GNUPGHOME", "CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR",
        "GLAB_CONFIG_DIR", "GH_ENTERPRISE_TOKEN", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME",
        "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    }
)  # fmt: skip
_SANDBOX_NAME = re.compile(r"[A-Za-z0-9._-]*sandbox[A-Za-z0-9._-]*", re.IGNORECASE)
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_SAFE_TOKEN = re.compile(r"[\x21-\x7e]{8,512}")  # printable ASCII, no space


class LiveRefusal(Exception):
    """The live suite must not run (or must not run this part); the message says why."""


@dataclass(frozen=True)
class HostSandbox:
    """One dedicated sandbox repo on one host, with the reviewer account and an optional author."""

    key: str  # the settings key, ``github`` or ``gitlab`` (the backend)
    backend: str
    host: str
    repo: str
    token_env: str
    login: str
    author_token_env: str | None = None
    author_login: str | None = None

    @property
    def repo_id(self) -> str:
        """forgectl's canonical repo id."""
        return f"{self.host}/{self.repo}"


@dataclass(frozen=True)
class BudgetLimits:
    max_billed_runs: int
    max_usd: float
    est_usd_per_run: float
    max_seconds: int


@dataclass(frozen=True)
class LiveSettings:
    path: Path
    hosts: Mapping[str, HostSandbox]
    budget: BudgetLimits
    tools: Mapping[str, Path]
    llm_key_env: str | None
    secrets: Mapping[str, str] = field(repr=False, default_factory=dict)

    def host(self, key: str) -> HostSandbox:
        if key not in self.hosts:
            raise LiveRefusal(f"no `{key}` sandbox in the live settings ({self.path})")
        return self.hosts[key]

    def tool(self, name: str) -> Path:
        if name not in self.tools:
            raise LiveRefusal(f"tool `{name}` is not named under `tools` in {self.path}")
        return self.tools[name]

    def secret(self, env_name: str) -> str:
        return self.secrets[env_name]

    @property
    def redactions(self) -> tuple[str, ...]:
        """Every secret value, longest first, for scrubbing captured output."""
        return tuple(sorted(set(self.secrets.values()), key=len, reverse=True))


def _need(cond: bool, message: str) -> None:
    if not cond:
        raise LiveRefusal(message)


def _mapping(value: Any, where: str) -> dict[str, Any]:
    _need(
        isinstance(value, dict) and all(isinstance(k, str) for k in value), f"{where} must be a map"
    )
    return value  # type: ignore[no-any-return]


def _only(raw: Mapping[str, Any], allowed: set[str], where: str) -> None:
    extra = sorted(set(raw) - allowed)
    _need(not extra, f"{where}: unknown key(s) {', '.join(extra)}")


def _number(raw: Mapping[str, Any], key: str, where: str, low: float, high: float) -> float:
    value = raw.get(key)
    _need(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value),
        f"{where}.{key} is required and must be a number",
    )
    _need(low < value <= high, f"{where}.{key} must be above {low} and at most {high}")  # type: ignore[operator]
    return float(value)  # type: ignore[arg-type]


def _env_name(value: Any, where: str, claimed: dict[str, str]) -> str:
    """A variable name `RW_LIVE_*`, never reserved and never used for a second purpose."""
    _need(
        isinstance(value, str) and bool(_ENV_NAME.fullmatch(value)),
        f"{where} must be an environment variable name of the form RW_LIVE_<NAME>",
    )
    assert isinstance(value, str)
    _need(value not in RESERVED_ENV, f"{where}: {value} is a variable the suite sets itself")
    _need(
        value not in claimed,
        f"{where}: {value} is already used by {claimed.get(value)} (every credential needs "
        "its own variable)",
    )
    claimed[value] = where
    return value


def _read_secret(env: Mapping[str, str], name: str, where: str) -> str:
    value = env.get(name, "")
    _need(value != "", f"{where}: environment variable {name} is not set")
    _need(
        bool(_SAFE_TOKEN.fullmatch(value)),
        f"{where}: {name} is not a printable token (8 to 512 characters, no space)",
    )
    return value


def _parse_host(
    key: str,
    raw: Mapping[str, Any],
    env: Mapping[str, str],
    secrets: dict[str, str],
    claimed: dict[str, str],
) -> HostSandbox:
    where = f"hosts.{key}"
    _only(
        raw,
        {"backend", "host", "repo", "token_env", "login", "author_token_env", "author_login"},
        where,
    )
    backend = raw.get("backend")
    _need(
        backend in ("github", "gitlab"),
        f"{where}.backend must be `github` or `gitlab` (never inferred)",
    )
    _need(backend == key, f"{where}: the key must equal its backend")
    host = raw.get("host")
    _need(
        isinstance(host, str) and bool(_HOSTNAME.fullmatch(host)),
        f"{where}.host must be a host name",
    )
    if backend == "github":
        lowered = str(host).lower()
        _need(
            lowered == "github.com" or (lowered.endswith(".ghe.com") and len(lowered) > 8),
            f"{where}.host: a GitHub sandbox lives on github.com or a *.ghe.com host",
        )
    repo = raw.get("repo")
    _need(
        isinstance(repo, str) and bool(_REPO.fullmatch(repo)),
        f"{where}.repo must be owner/name (a path)",
    )
    assert isinstance(repo, str)
    segments = repo.split("/")
    _need(not any(seg in (".", "..") for seg in segments), f"{where}.repo has a dot segment")
    if backend == "github":
        _need(len(segments) == 2, f"{where}.repo must be exactly owner/name on GitHub")
    _need(
        not segments[-1].lower().endswith(".git"),
        f"{where}.repo must not end in .git",
    )
    _need(
        bool(_SANDBOX_NAME.fullmatch(segments[-1])),
        f"{where}.repo must name a dedicated sandbox: its last segment must contain `sandbox`",
    )
    login = raw.get("login")
    _need(
        isinstance(login, str) and bool(_LOGIN.fullmatch(login)),
        f"{where}.login is required (the account the token must resolve to)",
    )
    token_env = _env_name(raw.get("token_env"), f"{where}.token_env", claimed)
    secrets[token_env] = _read_secret(env, token_env, where)
    author_env = raw.get("author_token_env")
    author_login = raw.get("author_login")
    _need(
        author_env is not None and author_login is not None,
        f"{where}: author_token_env and author_login go together and are both required "
        "(the suite opens its PRs as a second account)",
    )
    author_env = _env_name(author_env, f"{where}.author_token_env", claimed)
    _need(
        isinstance(author_login, str) and bool(_LOGIN.fullmatch(author_login)),
        f"{where}.author_login is invalid",
    )
    assert isinstance(author_login, str)
    _need(
        author_login.lower() != str(login).lower(),
        f"{where}: the author must be a different account than the reviewer",
    )
    secrets[author_env] = _read_secret(env, author_env, where)
    _need(secrets[author_env] != secrets[token_env], f"{where}: the two tokens are equal")
    return HostSandbox(
        key=key, backend=str(backend), host=str(host).lower(), repo=str(repo), token_env=token_env,
        login=str(login), author_token_env=author_env, author_login=author_login,
    )  # fmt: skip


def _parse_tools(raw: Mapping[str, Any]) -> dict[str, Path]:
    _only(raw, set(TOOL_NAMES), "tools")
    tools: dict[str, Path] = {}
    for name, value in raw.items():
        _need(
            isinstance(value, str) and os.path.isabs(value),
            f"tools.{name} must be an absolute path",
        )
        path = Path(value)
        for label, base in (("given", path.name), ("resolved", Path(os.path.realpath(value)).name)):
            lowered = base.lower()
            _need(
                lowered not in _REFUSED_TOOL_BASENAMES and not _INTERPRETER.fullmatch(lowered),
                f"tools.{name}: {base} ({label} name) is never a live tool",
            )
        _need(
            path.is_file() and os.access(path, os.X_OK),
            f"tools.{name}: {value} is not an executable file",
        )
        tools[name] = path
    return tools


def _read_settings_file(path: Path, shown: str) -> str:
    """Read the settings file through one descriptor: no link, ours, private, safe directory."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LiveRefusal(f"{ENV_CONFIG} must be a regular file, not a link") from exc
        raise LiveRefusal(f"{ENV_CONFIG}: cannot read {shown}: {exc.strerror}") from exc
    try:
        info = os.fstat(fd)
        _need(stat.S_ISREG(info.st_mode), f"{ENV_CONFIG} must be a regular file, not a directory")
        _need(info.st_uid == os.getuid(), "the settings file must be owned by you")
        _need(
            not (info.st_mode & 0o077),
            "the settings file must be readable and writable by you only (mode 0600)",
        )
        _need(
            info.st_size <= MAX_CONFIG_BYTES, f"the settings file is over {MAX_CONFIG_BYTES} bytes"
        )
        parent = path.parent.stat()
        _need(
            not (parent.st_mode & 0o022),
            "the settings file's directory must not be writable by group or others",
        )
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)
    _need(len(data) <= MAX_CONFIG_BYTES, f"the settings file is over {MAX_CONFIG_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LiveRefusal("the settings file is not valid YAML: UnicodeDecodeError") from exc


def load_settings(env: Mapping[str, str], repo_root: Path) -> LiveSettings:
    """The validated settings, or a ``LiveRefusal``. ``env`` is the outer environment."""
    _need(env.get(ENV_OPT_IN) == "1", f"set {ENV_OPT_IN}=1 to opt in to the live suite")
    ci = [name for name in CI_VARIABLES if env.get(name)]
    _need(not ci, f"live tests never run in CI ({', '.join(ci)} is set)")
    config_value = env.get(ENV_CONFIG, "")
    _need(
        config_value != "",
        f"set {ENV_CONFIG} to the sandbox settings file (see docs/live-tests.md)",
    )
    _need(os.path.isabs(config_value), f"{ENV_CONFIG} must be an absolute path")
    path = Path(config_value)
    text = _read_settings_file(path, config_value)
    root = repo_root.resolve()
    _need(not path.resolve().is_relative_to(root), "keep the settings file outside the repository")
    try:
        loaded = yaml.safe_load(text)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise LiveRefusal(f"the settings file is not valid YAML: {type(exc).__name__}") from exc
    raw = _mapping(loaded, "the settings file")
    _only(raw, {"version", "hosts", "budget", "tools", "llm_key_env"}, "settings")
    _need(raw.get("version") == 1, "settings.version must be 1")

    secrets: dict[str, str] = {}
    hosts_raw = _mapping(raw.get("hosts"), "hosts")
    _need(bool(hosts_raw), "hosts must name at least one sandbox")
    claimed: dict[str, str] = {}
    hosts = {
        k: _parse_host(k, _mapping(v, f"hosts.{k}"), env, secrets, claimed)
        for k, v in hosts_raw.items()
    }

    confirmed = {part.strip() for part in env.get(ENV_CONFIRM, "").split(",") if part.strip()}
    for sandbox in hosts.values():
        _need(
            sandbox.repo_id in confirmed,
            f"{ENV_CONFIRM} must list {sandbox.repo_id} "
            "(a second, explicit confirmation of the target)",
        )

    braw = _mapping(raw.get("budget"), "budget")
    _only(braw, {"max_billed_runs", "max_usd", "est_usd_per_run", "max_seconds"}, "budget")
    runs = braw.get("max_billed_runs")
    _need(
        isinstance(runs, int) and not isinstance(runs, bool) and 0 <= runs <= MAX_BILLED_RUNS_CAP,
        f"budget.max_billed_runs is required, 0 to {MAX_BILLED_RUNS_CAP}",
    )
    budget = BudgetLimits(
        max_billed_runs=int(runs),  # type: ignore[arg-type]
        max_usd=_number(braw, "max_usd", "budget", 0, MAX_USD_CAP),
        est_usd_per_run=_number(braw, "est_usd_per_run", "budget", 0, MAX_USD_CAP),
        max_seconds=int(_number(braw, "max_seconds", "budget", 59, MAX_SECONDS_CAP)),
    )
    _need(budget.est_usd_per_run >= 0.01, "budget.est_usd_per_run must be at least 0.01")
    _need(
        budget.max_billed_runs == 0
        or budget.est_usd_per_run * budget.max_billed_runs >= 0.5 * budget.max_usd,
        "budget: est_usd_per_run times max_billed_runs must be at least half of max_usd "
        "(an estimate far below the cap would let the USD cap never trip)",
    )
    tools = _parse_tools(_mapping(raw.get("tools", {}), "tools"))
    _need("forgectl" in tools, "tools.forgectl is required")
    llm = raw.get("llm_key_env")
    llm_name = _env_name(llm, "llm_key_env", claimed) if llm is not None else None
    if llm_name is not None:
        secrets[llm_name] = _read_secret(env, llm_name, "llm_key_env")
    return LiveSettings(
        path=path, hosts=hosts, budget=budget, tools=tools, llm_key_env=llm_name, secrets=secrets
    )
