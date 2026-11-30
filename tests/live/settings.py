"""Load and validate the live sandbox settings; the one place that decides a live run may start.

Nothing here infers a target. A live run needs, all explicit: ``REVIEW_WATCH_LIVE=1``, a settings
file named by ``REVIEW_WATCH_LIVE_CONFIG`` that names each sandbox repo and host, and
``REVIEW_WATCH_LIVE_CONFIRM_REPOS`` listing the same repos again (a second key). Every failure is a
``LiveRefusal`` that names what is missing and never shows a token.
"""

from __future__ import annotations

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
CI_VARIABLES = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL", "TF_BUILD")
MAX_CONFIG_BYTES = 64 * 1024

MAX_BILLED_RUNS_CAP = 10
MAX_USD_CAP = 50.0
MAX_SECONDS_CAP = 4 * 3600

TOOL_NAMES = frozenset(
    {"forgectl", "review_run", "pr_comment", "jobsctl", "gatectl", "agent_spawn", "gh", "glab"}
)
# Never a configured tool: the live suite must not reach these through a settings entry.
_REFUSED_TOOL_BASENAMES = frozenset(
    {"crontab", "tmux", "ssh-add", "launchctl", "sh", "bash", "env"}
)

_REPO = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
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


def _env_name(value: Any, where: str) -> str:
    _need(
        isinstance(value, str) and bool(_ENV_NAME.fullmatch(value)),
        f"{where} must be an environment variable name",
    )
    return value  # type: ignore[no-any-return]


def _read_secret(env: Mapping[str, str], name: str, where: str) -> str:
    value = env.get(name, "")
    _need(value != "", f"{where}: environment variable {name} is not set")
    _need(
        bool(_SAFE_TOKEN.fullmatch(value)),
        f"{where}: {name} is not a printable token (8 to 512 characters, no space)",
    )
    return value


def _parse_host(
    key: str, raw: Mapping[str, Any], env: Mapping[str, str], secrets: dict[str, str]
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
    repo = raw.get("repo")
    _need(
        isinstance(repo, str) and bool(_REPO.fullmatch(repo)),
        f"{where}.repo must be owner/name (a path)",
    )
    _need(not any(seg in (".", "..") for seg in repo.split("/")), f"{where}.repo has a dot segment")  # type: ignore[union-attr]
    last = repo.split("/")[-1].lower()  # type: ignore[union-attr]
    _need(
        "sandbox" in last,
        f"{where}.repo must name a dedicated sandbox: its last segment must contain `sandbox`",
    )
    login = raw.get("login")
    _need(
        isinstance(login, str) and bool(_LOGIN.fullmatch(login)),
        f"{where}.login is required (the account the token must resolve to)",
    )
    token_env = _env_name(raw.get("token_env"), f"{where}.token_env")
    secrets[token_env] = _read_secret(env, token_env, where)
    author_env = raw.get("author_token_env")
    author_login = raw.get("author_login")
    _need(
        (author_env is None) == (author_login is None),
        f"{where}: author_token_env and author_login go together",
    )
    if author_env is not None:
        author_env = _env_name(author_env, f"{where}.author_token_env")
        _need(
            isinstance(author_login, str) and bool(_LOGIN.fullmatch(author_login)),
            f"{where}.author_login is invalid",
        )
        _need(
            author_env != token_env,
            f"{where}: the author token must differ from the reviewer token",
        )
        _need(
            author_login != login,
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
        _need(
            path.name.lower() not in _REFUSED_TOOL_BASENAMES,
            f"tools.{name}: {path.name} is never a live tool",
        )
        _need(
            path.is_file() and os.access(path, os.X_OK),
            f"tools.{name}: {value} is not an executable file",
        )
        tools[name] = path
    return tools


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
    try:
        info = path.lstat()
    except OSError as exc:
        raise LiveRefusal(f"{ENV_CONFIG}: cannot read {config_value}: {exc.strerror}") from exc
    _need(
        stat.S_ISREG(info.st_mode),
        f"{ENV_CONFIG} must be a regular file, not a link or a directory",
    )
    _need(info.st_size <= MAX_CONFIG_BYTES, f"the settings file is over {MAX_CONFIG_BYTES} bytes")
    _need(not (info.st_mode & 0o022), "the settings file must not be writable by group or others")
    root = repo_root.resolve()
    _need(not path.resolve().is_relative_to(root), "keep the settings file outside the repository")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise LiveRefusal(f"the settings file is not valid YAML: {type(exc).__name__}") from exc
    raw = _mapping(loaded, "the settings file")
    _only(raw, {"version", "hosts", "budget", "tools", "llm_key_env"}, "settings")
    _need(raw.get("version") == 1, "settings.version must be 1")

    secrets: dict[str, str] = {}
    hosts_raw = _mapping(raw.get("hosts"), "hosts")
    _need(bool(hosts_raw), "hosts must name at least one sandbox")
    hosts = {
        k: _parse_host(k, _mapping(v, f"hosts.{k}"), env, secrets) for k, v in hosts_raw.items()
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
    tools = _parse_tools(_mapping(raw.get("tools", {}), "tools"))
    _need("forgectl" in tools, "tools.forgectl is required")
    llm = raw.get("llm_key_env")
    llm_name = _env_name(llm, "llm_key_env") if llm is not None else None
    if llm_name is not None:
        secrets[llm_name] = _read_secret(env, llm_name, "llm_key_env")
    return LiveSettings(
        path=path, hosts=hosts, budget=budget, tools=tools, llm_key_env=llm_name, secrets=secrets
    )
