"""One live test's world: a private home, scratch config files, and the runners for the tools.

Nothing is inherited from the user's shell except a filtered PATH and the locale: ``env()`` builds
each child's environment from scratch, with only the tokens of the role that child needs (the
reviewer for review-watch and the siblings, the author only for PR set-up calls).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.live.budget import Budget, BudgetExceeded
from tests.live.cleanup import Cleanup
from tests.live.forge import ForgeApi, SandboxFactory
from tests.live.runner import Outcome, Runner
from tests.live.settings import HostSandbox, LiveRefusal, LiveSettings

MODEL_KEY_ENV = "ANTHROPIC_API_KEY"  # the name the model session reads (see docs/live-tests.md)
RUN_DONE_STATES = ("done", "failed")
BUILTIN_HOSTS = {"github.com": "github", "gitlab.com": "gitlab"}
_LOCALE = ("LANG", "LC_ALL")


def system_path(outer: Mapping[str, str], extra_dirs: Sequence[Path] = ()) -> str:
    """The outer PATH reduced to absolute entries, with ``extra_dirs`` first."""
    entries = [str(d) for d in extra_dirs]
    entries += [p for p in outer.get("PATH", "").split(os.pathsep) if p and os.path.isabs(p)]
    return os.pathsep.join(dict.fromkeys(entries))


def check_ancestors(path: Path, stop_at: Path | None = None) -> None:
    """Refuse a path with a group- or world-writable ancestor directory (up to ``stop_at``).

    Sibling tools (jobsctl's shim and env files, for one) refuse to trust a path someone else
    could swap; the world must live where only its owner can rename anything above it.
    """
    for parent in path.resolve().parents:
        if stop_at is not None and parent == stop_at.resolve():
            break
        if parent.stat().st_mode & 0o022:
            raise LiveRefusal(
                f"{parent} is writable by group or others: the live world's root must "
                "sit under directories only you can change"
            )


def make_world_root(base: Path, stop_at: Path | None = None) -> Path:
    """A new private directory under ``base`` (itself private, and under safe ancestors)."""
    base.mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    check_ancestors(base, stop_at)
    root = Path(tempfile.mkdtemp(prefix="world-", dir=base))
    root.chmod(0o700)
    return root


def parse_json(outcome: Outcome) -> Any:
    try:
        return json.loads(outcome.out)
    except json.JSONDecodeError:
        raise AssertionError(f"stdout is not JSON: {outcome.describe()}") from None


@dataclass
class LiveWorld:
    settings: LiveSettings
    sandbox: HostSandbox | None
    root: Path
    runner: Runner
    budget: Budget
    cleanup: Cleanup
    outer_env: Mapping[str, str]

    def __post_init__(self) -> None:
        self._llm_open = False
        self.home = self.root / "home"
        self.xdg_config = self.home / ".config"
        self.xdg_state = self.home / ".local/state"
        self.xdg_data = self.home / ".local/share"
        self.xdg_cache = self.home / ".cache"
        self.xdg_run = self.home / "run"
        self.tmux_dir = self.home / "tmux"
        self.work = self.root / "work"
        for d in (self.xdg_config, self.xdg_state, self.xdg_data, self.xdg_cache, self.work):
            d.mkdir(parents=True, exist_ok=True)
        for private in (self.home, self.xdg_run, self.tmux_dir):
            private.mkdir(parents=True, exist_ok=True)
            private.chmod(0o700)
        self.config_path = self.root / "review-watch.yaml"

    # -- locations ---------------------------------------------------------------------------

    @property
    def state_dir(self) -> Path:
        """review-watch's state directory (``$XDG_STATE_HOME/review-watch``), always private."""
        return self.xdg_state / "review-watch"

    # -- environment -------------------------------------------------------------------------

    def env(
        self, role: str = "reviewer", *, extra: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """A fresh child environment: private home, filtered PATH, and one role's token.

        The model credential (``llm_key_env``) is in it only inside ``billed_scope``, under the
        name the model session reads (``ANTHROPIC_API_KEY``), never under the configured name:
        without it no child can start a billed model session, whatever a test asks of a tool.
        """
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.xdg_state),
            "XDG_DATA_HOME": str(self.xdg_data),
            "XDG_CACHE_HOME": str(self.xdg_cache),
            "XDG_RUNTIME_DIR": str(self.xdg_run),
            "TMUX_TMPDIR": str(self.tmux_dir),
            "GH_CONFIG_DIR": str(self.xdg_config / "gh"),
            "GLAB_CONFIG_DIR": str(self.xdg_config / "glab-cli"),
            "GNUPGHOME": str(self.home / ".gnupg"),
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "TZ": "UTC",
            "PATH": system_path(self.outer_env, [p.parent for p in self.settings.tools.values()]),
        }
        for name in _LOCALE:
            if name in self.outer_env:
                env[name] = self.outer_env[name]
        env.setdefault("LANG", "C.UTF-8")
        if self.sandbox is not None:
            sb = self.sandbox
            canonical = "GH_TOKEN" if sb.backend == "github" else "GITLAB_TOKEN"
            if role == "author":
                if not sb.author_token_env:
                    pytest.skip("this test needs the author account (author_token_env)")
                env[canonical] = self.settings.secret(sb.author_token_env)
            else:
                env[sb.token_env] = self.settings.secret(sb.token_env)
                env[canonical] = self.settings.secret(sb.token_env)
        if self._llm_open:
            assert self.settings.llm_key_env
            env[MODEL_KEY_ENV] = self.settings.secret(self.settings.llm_key_env)
        if extra:
            env.update(extra)
        return env

    # -- configuration -----------------------------------------------------------------------

    def write_configs(
        self,
        *,
        extra_rw: Mapping[str, Any] | None = None,
        use_jobsctl: bool = False,
        tool_overrides: Mapping[str, Path] | None = None,
        pass_env: Sequence[str] = (),
    ) -> Path:
        """Write forgectl's and review-watch's configuration into the private home."""
        sb = self.sandbox
        assert sb is not None, "write_configs needs a sandbox host"
        tools = {**self.settings.tools, **(tool_overrides or {})}
        fg: dict[str, Any] = {"hosts": {}}
        entry: dict[str, Any] = {"token_env": sb.token_env, "me": sb.login}
        if sb.host not in BUILTIN_HOSTS:
            entry["backend"] = sb.backend
        fg["hosts"][sb.host] = entry
        for key, name in (("gh_bin", "gh"), ("glab_bin", "glab")):
            if name in tools:
                fg[key] = str(tools[name])
        fg_path = self.xdg_config / "forgectl" / "config.yaml"
        fg_path.parent.mkdir(parents=True, exist_ok=True)
        fg_path.write_text(yaml.safe_dump(fg), encoding="utf-8")

        rw: dict[str, Any] = {
            "hosts": [sb.host],
            "include": [sb.repo_id],
            "me": {"name": "live"},
            "forgectl_cmd": [str(tools["forgectl"])],
            "jobs": {"use_jobsctl": bool(use_jobsctl), "pass_env": list(pass_env)},
            "poll": {"max_snapshots": 10, "deadline": "10m"},
        }
        if sb.author_login:
            rw["tiers"] = {"trusted_authors": [sb.author_login]}
        for key, name in (
            ("review_run_cmd", "review_run"),
            ("pr_comment_cmd", "pr_comment"),
            ("gatectl_cmd", "gatectl"),
            ("jobsctl_cmd", "jobsctl"),
        ):
            if name in tools:
                rw[key] = [str(tools[name])]
        for key, value in (extra_rw or {}).items():
            rw[key] = value
        self.config_path.write_text(yaml.safe_dump(rw), encoding="utf-8")
        return self.config_path

    def patch_forgectl(self, keys: Mapping[str, Any]) -> None:
        """Add top-level keys to forgectl's private config (after ``write_configs``)."""
        path = self.xdg_config / "forgectl" / "config.yaml"
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        doc.update(keys)
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")

    # -- running -----------------------------------------------------------------------------

    @contextmanager
    def billed_scope(self, label: str, *, undo: Callable[[], object]) -> Iterator[None]:
        """Reserve one billed step, then let children see the model credential until the block ends.

        ``undo`` ends whatever the step may start (cancel its runs); it is on the cleanup stack
        before the first billed call, so a failure inside the block still stops the spend.
        Skips the test when the settings hold no credential; over a cap the whole session stops
        (finalizers still run).
        """
        if not self.settings.llm_key_env:
            pytest.skip("this test starts a model session: set llm_key_env in the live settings")
        try:
            self.budget.reserve_run(label)
        except BudgetExceeded as exc:
            pytest.exit(f"live budget: {exc}", returncode=3)
        self.cleanup.add(f"stop billed work: {label}", undo)
        self._llm_open = True
        try:
            yield
        finally:
            self._llm_open = False

    def limit(self, timeout: float) -> float:
        """Clamp a child's timeout to the wall-clock time left while a billed scope is open."""
        if not self._llm_open:
            return timeout
        left = self.budget.remaining()
        if left <= 0:
            self.budget.check_time()  # raises BudgetExceeded
        return min(timeout, left)

    def cancel_runs(self, *selector: str) -> Callable[[], None]:
        """An undo that cancels every unfinished review-run run the selector lists.

        The selector is a per-test unique label (``--label k=v``) or the test's own PR
        (``--pr <ref>``), so it can run before the run's id is known.
        """

        def undo() -> None:
            listing = parse_json(self.tool("review_run", "list", *selector, "--json", timeout=300))
            runs = listing["runs"] if isinstance(listing, dict) else listing
            for run in runs:
                if run.get("state") not in RUN_DONE_STATES:
                    self.tool(
                        "review_run", "cancel", str(run["run_id"]), "--json",
                        "--actor", "auto:review-watch", timeout=300,
                    )  # fmt: skip

        return undo

    def refuse_other_review_requests(self, pr_ref: str) -> None:
        """Fail before a billed scope when the sandbox lists a review request that is not ours.

        A billed poll would start a session for every open request it finds, and the budget counts
        only the reserved steps: the test's own PR must be the only candidate in the sandbox repo.
        Without a model credential nothing can be billed, so nothing is checked.
        """
        assert self.sandbox is not None
        if not self.settings.llm_key_env:
            return
        out = self.tool(
            "forgectl", "prs", "--host", self.sandbox.host, "--review-requested-from", "me",
            "--state", "open", "--limit", "1000", "--json",
        )  # fmt: skip
        assert out.code == 0, out.describe()
        prefix = self.sandbox.repo_id + "#"
        others = sorted(
            i["pr"]
            for i in parse_json(out)["items"]
            if i["pr"].startswith(prefix) and i["pr"] != pr_ref
        )
        if others:
            pytest.fail(
                "refusing to start a billed poll: the sandbox has other open review requests "
                f"({', '.join(others[:5])}); close them first (docs/live-tests.md, Budget)"
            )

    def rw(
        self,
        *args: str,
        timeout: float = 600.0,
        role: str = "reviewer",
        extra_env: Mapping[str, str] | None = None,
    ) -> Outcome:
        """Run ``review-watch <args> --config <cfg>`` in the private world."""
        argv = [sys.executable, "-m", "review_watch", *args, "--config", str(self.config_path)]
        return self.runner.run(
            argv, env=self.env(role, extra=extra_env), cwd=self.work, timeout=self.limit(timeout)
        )

    def start_rw(
        self, *args: str, role: str = "reviewer", extra_env: Mapping[str, str] | None = None
    ) -> Any:
        """Start ``review-watch`` without waiting (signal probes and concurrent runs)."""
        argv = [sys.executable, "-m", "review_watch", *args, "--config", str(self.config_path)]
        return self.runner.start(argv, env=self.env(role, extra=extra_env), cwd=self.work)

    def rw_argv(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "review_watch", *args, "--config", str(self.config_path)]

    def rw_json(self, *args: str, **kw: Any) -> tuple[Outcome, Any]:
        out = self.rw(*args, "--json", **kw)
        return out, parse_json(out)

    def tool(
        self,
        name: str,
        *args: str,
        timeout: float = 120.0,
        extra_env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        path: Path | None = None,
    ) -> Outcome:
        """Run a configured sibling tool directly (a contract probe)."""
        exe = path or self.settings.tool(name)
        return self.runner.run(
            [str(exe), *args],
            env=self.env(extra=extra_env),
            cwd=self.work,
            timeout=self.limit(timeout),
            stdin=stdin,
        )

    def start_tool(self, name: str, *args: str, extra_env: Mapping[str, str] | None = None) -> Any:
        """Start a sibling tool without waiting (signal probes)."""
        return self.runner.start(
            [str(self.settings.tool(name)), *args], env=self.env(extra=extra_env), cwd=self.work
        )

    # -- the sandbox ---------------------------------------------------------------------------

    def forge(self) -> ForgeApi:
        assert self.sandbox is not None
        return ForgeApi(
            self.sandbox, self.settings, self.runner, lambda role: self.env(role), self.work
        )

    def factory(self) -> SandboxFactory:
        return SandboxFactory(self.forge(), self.cleanup)
