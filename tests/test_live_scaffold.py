"""The scaffolding of the live suite (issue #37), tested with fakes: nothing here touches a host,
a tool or a model. The live tests themselves are deselected; these tests run in `make verify`."""

from __future__ import annotations

import ast
import os
import signal
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.live.budget import Budget, BudgetExceeded
from tests.live.cleanup import Cleanup
from tests.live.runner import Runner, redact
from tests.live.settings import (
    CI_VARIABLES,
    ENV_CONFIG,
    ENV_CONFIRM,
    ENV_OPT_IN,
    BudgetLimits,
    LiveRefusal,
    load_settings,
)
from tests.live.util import eventually

ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = ROOT / "tests" / "live"
TOKEN = "ghp_reviewerTOKEN123456"
AUTHOR = "ghp_authorTOKEN7654321"
LLM = "sk-ant-LLMKEY1234567890"


@pytest.fixture
def tools(tmp_path: Path) -> dict[str, Path]:
    found = {}
    for name in ("forgectl", "gh"):
        path = tmp_path / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
        found[name] = path
    return found


def base_config(tools: dict[str, Path]) -> dict[str, Any]:
    return {
        "version": 1,
        "hosts": {
            "github": {
                "backend": "github",
                "host": "github.com",
                "repo": "example-owner/review-watch-sandbox",
                "token_env": "RW_LIVE_GH",
                "login": "example-reviewer",
                "author_token_env": "RW_LIVE_GH_AUTHOR",
                "author_login": "example-author",
            }
        },
        "budget": {
            "max_billed_runs": 3,
            "max_usd": 10,
            "est_usd_per_run": 2.5,
            "max_seconds": 3600,
        },
        "tools": {k: str(v) for k, v in tools.items()},
        "llm_key_env": "RW_LIVE_LLM",
    }


class Setup:
    def __init__(self, tmp_path: Path, tools: dict[str, Path]) -> None:
        self.tmp = tmp_path
        self.cfg = base_config(tools)
        self.path = tmp_path / "outside" / "live.yaml"
        self.path.parent.mkdir(exist_ok=True)
        self.env: dict[str, str] = {
            ENV_OPT_IN: "1",
            ENV_CONFIG: str(self.path),
            ENV_CONFIRM: "github.com/example-owner/review-watch-sandbox",
            "RW_LIVE_GH": TOKEN,
            "RW_LIVE_GH_AUTHOR": AUTHOR,
            "RW_LIVE_LLM": LLM,
        }

    def load(self, root: Path | None = None) -> Any:
        self.path.write_text(yaml.safe_dump(self.cfg), encoding="utf-8")
        self.path.chmod(0o600)
        return load_settings(self.env, root or ROOT)


@pytest.fixture
def setup(tmp_path: Path, tools: dict[str, Path]) -> Setup:
    return Setup(tmp_path, tools)


# --- settings: the guards that decide a live run may start ---------------------------------


def test_valid_settings_load_and_name_the_sandbox(setup: Setup) -> None:
    s = setup.load()
    sb = s.host("github")
    assert sb.repo_id == "github.com/example-owner/review-watch-sandbox"
    assert s.budget == BudgetLimits(3, 10.0, 2.5, 3600)
    assert TOKEN in s.redactions and AUTHOR in s.redactions and LLM in s.redactions
    assert TOKEN not in repr(s) and AUTHOR not in repr(s) and LLM not in repr(s)


@pytest.mark.parametrize("value", [None, "", "0", "true", "yes"])
def test_without_the_exact_opt_in_the_suite_refuses(setup: Setup, value: str | None) -> None:
    if value is None:
        del setup.env[ENV_OPT_IN]
    else:
        setup.env[ENV_OPT_IN] = value
    with pytest.raises(LiveRefusal, match=ENV_OPT_IN):
        setup.load()


@pytest.mark.parametrize("name", CI_VARIABLES)
def test_a_ci_variable_refuses(setup: Setup, name: str) -> None:
    setup.env[name] = "true"
    with pytest.raises(LiveRefusal, match="never run in CI"):
        setup.load()


def test_the_settings_file_must_be_named_absolute_and_outside_the_repo(setup: Setup) -> None:
    del setup.env[ENV_CONFIG]
    with pytest.raises(LiveRefusal, match=ENV_CONFIG):
        setup.load()
    setup.env[ENV_CONFIG] = "relative.yaml"
    with pytest.raises(LiveRefusal, match="absolute"):
        setup.load()
    setup.env[ENV_CONFIG] = str(setup.tmp / "missing.yaml")
    with pytest.raises(LiveRefusal, match="cannot read"):
        setup.load()
    setup.env[ENV_CONFIG] = str(setup.path)
    with pytest.raises(LiveRefusal, match="outside the repository"):
        setup.load(root=setup.tmp)


def test_a_group_writable_or_linked_settings_file_is_refused(setup: Setup) -> None:
    setup.path.write_text(yaml.safe_dump(setup.cfg), encoding="utf-8")
    setup.path.chmod(0o664)
    with pytest.raises(LiveRefusal, match="writable"):
        load_settings(setup.env, ROOT)
    link = setup.tmp / "outside" / "link.yaml"
    link.symlink_to(setup.path)
    setup.env[ENV_CONFIG] = str(link)
    with pytest.raises(LiveRefusal, match="regular file"):
        load_settings(setup.env, ROOT)


def test_a_repo_that_is_not_a_named_sandbox_is_refused(setup: Setup) -> None:
    for repo in ("example-owner/widgets", "example-owner/prod", "a b/c", "../x/sandbox", "sandbox"):
        setup.cfg["hosts"]["github"]["repo"] = repo
        setup.env[ENV_CONFIRM] = f"github.com/{repo}"
        with pytest.raises(LiveRefusal, match="repo|sandbox"):
            setup.load()


def test_the_repo_needs_a_second_explicit_confirmation(setup: Setup) -> None:
    del setup.env[ENV_CONFIRM]
    with pytest.raises(LiveRefusal, match=ENV_CONFIRM):
        setup.load()
    setup.env[ENV_CONFIRM] = "github.com/example-owner/another-sandbox"
    with pytest.raises(LiveRefusal, match="second, explicit confirmation"):
        setup.load()
    setup.env[ENV_CONFIRM] = "github.com/example-owner/review-watch-sandbox , other"
    assert setup.load().host("github").login == "example-reviewer"


def test_the_backend_is_never_inferred_and_must_match_its_key(setup: Setup) -> None:
    del setup.cfg["hosts"]["github"]["backend"]
    with pytest.raises(LiveRefusal, match="never inferred"):
        setup.load()
    setup.cfg["hosts"]["github"]["backend"] = "gitlab"
    with pytest.raises(LiveRefusal, match="key must equal"):
        setup.load()


def test_tokens_must_be_set_distinct_and_printable(setup: Setup) -> None:
    del setup.env["RW_LIVE_GH"]
    with pytest.raises(LiveRefusal, match="RW_LIVE_GH is not set"):
        setup.load()
    setup.env["RW_LIVE_GH"] = "has a space"
    with pytest.raises(LiveRefusal, match="not a printable token"):
        setup.load()
    setup.env["RW_LIVE_GH"] = AUTHOR
    with pytest.raises(LiveRefusal, match="two tokens are equal"):
        setup.load()


def test_the_author_account_is_a_different_account_and_the_pair_goes_together(setup: Setup) -> None:
    setup.cfg["hosts"]["github"]["author_login"] = "example-reviewer"
    with pytest.raises(LiveRefusal, match="different account"):
        setup.load()
    del setup.cfg["hosts"]["github"]["author_login"]
    with pytest.raises(LiveRefusal, match="go together"):
        setup.load()


@pytest.mark.parametrize(
    "change",
    [
        {"max_billed_runs": 11},
        {"max_billed_runs": -1},
        {"max_billed_runs": True},
        {"max_usd": 0},
        {"max_usd": 51},
        {"max_usd": float("nan")},
        {"est_usd_per_run": 0},
        {"max_seconds": 10},
        {"max_seconds": 99999},
        {"extra": 1},
    ],
)
def test_the_budget_needs_every_cap_inside_the_hard_limits(
    setup: Setup, change: dict[str, Any]
) -> None:
    setup.cfg["budget"].update(change)
    with pytest.raises(LiveRefusal, match="budget"):
        setup.load()


def test_a_missing_budget_key_is_refused(setup: Setup) -> None:
    for key in ("max_billed_runs", "max_usd", "est_usd_per_run", "max_seconds"):
        cfg = base_config({})
        del cfg["budget"][key]
        setup.cfg["budget"] = cfg["budget"]
        with pytest.raises(LiveRefusal, match=key):
            setup.load()


def test_unknown_keys_and_bad_tools_are_refused(setup: Setup, tmp_path: Path) -> None:
    setup.cfg["surprise"] = 1
    with pytest.raises(LiveRefusal, match="unknown key"):
        setup.load()
    del setup.cfg["surprise"]
    for name in ("tmux", "crontab", "sh"):
        bad = tmp_path / "bin" / name
        bad.write_text("#!/bin/sh\n", encoding="utf-8")
        bad.chmod(0o755)
        setup.cfg["tools"]["gh"] = str(bad)
        with pytest.raises(LiveRefusal, match="never a live tool"):
            setup.load()
    setup.cfg["tools"]["gh"] = "gh"
    with pytest.raises(LiveRefusal, match="absolute path"):
        setup.load()
    setup.cfg["tools"]["gh"] = str(tmp_path / "bin" / "absent")
    with pytest.raises(LiveRefusal, match="not an executable"):
        setup.load()


def test_forgectl_is_required_and_the_model_key_is_optional(setup: Setup) -> None:
    del setup.cfg["tools"]["forgectl"]
    with pytest.raises(LiveRefusal, match="forgectl is required"):
        setup.load()
    setup.cfg["tools"]["forgectl"] = str(setup.tmp / "bin" / "forgectl")
    del setup.cfg["llm_key_env"]
    assert setup.load().llm_key_env is None


def test_an_unknown_host_or_tool_lookup_names_the_missing_part(setup: Setup) -> None:
    s = setup.load()
    with pytest.raises(LiveRefusal, match="`gitlab` sandbox"):
        s.host("gitlab")
    with pytest.raises(LiveRefusal, match="jobsctl"):
        s.tool("jobsctl")


def test_invalid_yaml_is_a_refusal_not_a_traceback(setup: Setup) -> None:
    setup.path.write_text("hosts: [unclosed", encoding="utf-8")
    setup.path.chmod(0o600)
    with pytest.raises(LiveRefusal, match="not valid YAML"):
        load_settings(setup.env, ROOT)
    setup.path.write_text("- a\n- list\n", encoding="utf-8")
    with pytest.raises(LiveRefusal, match="must be a map"):
        load_settings(setup.env, ROOT)


# --- budget ----------------------------------------------------------------------------------


def limits(**kw: Any) -> BudgetLimits:
    base = {"max_billed_runs": 2, "max_usd": 5.0, "est_usd_per_run": 2.0, "max_seconds": 100}
    return BudgetLimits(**{**base, **kw})


def test_budget_aborts_on_the_run_count_before_spending() -> None:
    b = Budget(limits())
    b.reserve_run("a")
    b.reserve_run("b")
    with pytest.raises(BudgetExceeded, match="max_billed_runs"):
        b.reserve_run("c")
    assert b.runs == 2 and b.ledger == ["a", "b"]


def test_budget_aborts_on_estimated_spend() -> None:
    b = Budget(limits(max_billed_runs=10, est_usd_per_run=2.0, max_usd=5.0))
    b.reserve_run("a")
    b.reserve_run("b")
    with pytest.raises(BudgetExceeded, match="max_usd"):
        b.reserve_run("c")
    assert b.usd == 4.0


def test_budget_aborts_on_the_wall_clock() -> None:
    now = [0.0]
    b = Budget(limits(), clock=lambda: now[0])
    b.reserve_run("a")
    now[0] = 101.0
    with pytest.raises(BudgetExceeded, match="max_seconds"):
        b.reserve_run("b")
    with pytest.raises(BudgetExceeded):
        b.check_time()
    assert b.runs == 1


def test_budget_summary_names_the_counts() -> None:
    b = Budget(limits())
    b.reserve_run("a")
    assert "1/2" in b.summary() and "2.00/5.00" in b.summary()


# --- cleanup ---------------------------------------------------------------------------------


def test_cleanup_runs_newest_first_and_one_failure_never_stops_the_rest() -> None:
    order: list[str] = []
    c = Cleanup()
    c.add("first", lambda: order.append("first"))

    def boom() -> None:
        raise RuntimeError("host said no")

    c.add("second", boom)
    c.add("third", lambda: order.append("third"))
    failures = c.run()
    assert order == ["third", "first"]
    assert [(f.label, f.error) for f in failures] == [("second", "RuntimeError: host said no")]
    assert c.run() == failures and len(c) == 0  # nothing runs twice


def test_cleanup_finishes_the_rest_before_an_interrupt_propagates() -> None:
    order: list[str] = []
    c = Cleanup()
    c.add("early", lambda: order.append("early"))

    def interrupt() -> None:
        raise KeyboardInterrupt

    c.add("interrupt", interrupt)
    with pytest.raises(KeyboardInterrupt):
        c.run()
    assert order == ["early"]


# --- runner ------------------------------------------------------------------------------------


def test_redact_removes_every_secret_and_ignores_empty() -> None:
    assert redact(f"a {TOKEN} b {AUTHOR}", [TOKEN, AUTHOR, ""]) == "a [redacted] b [redacted]"


def test_runner_uses_exactly_the_given_environment_and_redacts_output(tmp_path: Path) -> None:
    runner = Runner([TOKEN])
    out = runner.run(
        [
            sys.executable, "-I", "-c",
            "import os,sys;print(sorted(os.environ));print(os.environ.get('T'),file=sys.stderr)",
        ],
        env={"T": TOKEN, "ONLY": "1"}, cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert out.code == 0
    assert "HOME" not in out.out and "ONLY" in out.out
    assert TOKEN not in out.err and "[redacted]" in out.err


def test_runner_refuses_state_changing_tools_and_relative_programs(tmp_path: Path) -> None:
    runner = Runner()
    for name in ("crontab", "/usr/bin/tmux", "launchctl", "ssh-add"):
        with pytest.raises(AssertionError, match="must not run"):
            runner.start([name, "-l"], env={}, cwd=tmp_path)
    with pytest.raises(ValueError, match="absolute path"):
        runner.start(["true"], env={}, cwd=tmp_path)
    assert runner.history == []


def test_a_timeout_stops_only_that_childs_group(tmp_path: Path) -> None:
    runner = Runner()
    out = runner.run(
        [sys.executable, "-I", "-c", "import time;time.sleep(60)"], env={}, cwd=tmp_path, timeout=1
    )
    assert out.timed_out and out.code == -signal.SIGKILL


def test_a_signal_goes_to_the_started_pid_and_stdin_can_be_written_late(tmp_path: Path) -> None:
    runner = Runner()
    code = "import sys,time;sys.stdin.read();print('read',flush=True);time.sleep(60)"
    child = runner.start([sys.executable, "-I", "-c", code], env={}, cwd=tmp_path, stdin=b"data")
    child.write_stdin()
    child.signal_child(signal.SIGTERM)
    out = child.finish(30)
    assert out.code == -signal.SIGTERM and not out.timed_out


def test_stdout_can_be_a_closed_pipe(tmp_path: Path) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        out = (
            Runner()
            .start(
                [sys.executable, "-I", "-c", "import sys;print('x'*100000)"],
                env={},
                cwd=tmp_path,
                stdout_fd=write_end,
            )
            .finish(30)
        )
    finally:
        os.close(write_end)
    assert not out.timed_out  # the child ends either way: no hang, nothing captured
    assert out.out == ""


# --- the helper that waits --------------------------------------------------------------------


def test_eventually_is_bounded_and_returns_the_first_truthy_value() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def probe() -> int | None:
        calls.append(1)
        return len(calls) if len(calls) == 3 else None

    assert eventually(probe, "x", attempts=5, wait=7, sleep=sleeps.append) == 3
    assert sleeps == [7, 7]
    with pytest.raises(AssertionError, match="not true after 2 attempts"):
        eventually(lambda: False, "never", attempts=2, wait=1, sleep=lambda _s: None)


# --- structure of the suite itself -------------------------------------------------------------


def live_modules() -> list[Path]:
    return sorted(LIVE_DIR.glob("test_*.py"))


def test_every_live_module_marks_itself_live() -> None:
    assert live_modules(), "tests/live holds the live tests"
    for path in live_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        marked = any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
            and "pytest.mark.live" in ast.unparse(node.value)
            for node in tree.body
        )
        assert marked, f"{path.name} needs `pytestmark = pytest.mark.live`"


def test_live_test_functions_take_a_world_fixture_so_the_guards_apply() -> None:
    """A live test without a guarded fixture would run without the sandbox checks."""
    guarded = {"world", "single_world", "tool_world", "gate", "jobs"}
    for path in live_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                names = {a.arg for a in node.args.args}
                assert names & guarded, (
                    f"{path.name}::{node.name} does not use a guarded world fixture"
                )


def test_live_code_never_names_the_users_crontab_tmux_or_a_shell_command() -> None:
    for path in sorted(LIVE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    assert not (kw.arg == "shell" and getattr(kw.value, "value", False) is True), (
                        path.name
                    )
            if isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant):
                head = node.elts[0].value
                assert head not in {"crontab", "tmux", "ssh-add", "launchctl"}, (
                    f"{path.name}: {head}"
                )


def test_make_live_exists_and_is_not_part_of_verify() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "\nlive:" in makefile
    verify = next(ln for ln in makefile.splitlines() if ln.startswith("verify:"))
    assert "live" not in verify
    test_recipe = makefile.split("\ntest:", 1)[1].split("\n\n", 1)[0]
    assert "live" not in test_recipe


def test_the_live_guard_still_refuses_crontab_and_tmux_in_live_tests() -> None:
    """The exec guard in conftest no longer exempts `live` tests (the suite never needs them)."""
    source = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert (
        'get_closest_marker("live")'
        not in source.split("def no_state_changing_tools")[1].split("def pytest_collection")[0]
    )


def test_the_live_docs_exist_and_the_checklist_covers_every_live_test() -> None:
    doc = (ROOT / "docs" / "live-tests.md").read_text(encoding="utf-8")
    missing = []
    for path in live_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.FunctionDef)
                and node.name.startswith("test_")
                and node.name not in doc
            ):
                missing.append(f"{path.name}::{node.name}")
    assert missing == [], f"docs/live-tests.md must list: {missing}"


def test_file_modes_in_the_world_are_private(tmp_path: Path) -> None:
    from tests.live.budget import Budget as B
    from tests.live.settings import LiveSettings
    from tests.live.world import LiveWorld

    settings = LiveSettings(Path("x"), {}, limits(), {}, None, {})
    world = LiveWorld(
        settings,
        None,
        tmp_path / "w",
        Runner(),
        B(limits()),
        Cleanup(),
        {"PATH": "/usr/bin:rel:/bin"},
    )
    assert stat.S_IMODE(world.home.stat().st_mode) == 0o700
    env = world.env()
    assert env["HOME"] == str(world.home) and env["PATH"] == "/usr/bin:/bin"
    assert "TMUX" not in env and "SSH_AUTH_SOCK" not in env and "GH_TOKEN" not in env
    assert env["TMUX_TMPDIR"].startswith(str(world.home))
    assert world.state_dir == world.xdg_state / "review-watch"


# --- the whole suite, run for real in a subprocess, with nothing configured -------------------


def _run_live(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, **env: str
) -> pytest.RunResult:
    for name in (ENV_OPT_IN, ENV_CONFIG, ENV_CONFIRM, "PYTEST_ADDOPTS", *CI_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return pytester.runpytest_subprocess(
        "-c", str(ROOT / "pyproject.toml"), "--rootdir", str(ROOT), "-p", "no:cacheprovider",
        "-m", "live", "-q", "-rs", str(LIVE_DIR),
    )  # fmt: skip


def test_without_the_opt_in_every_live_test_skips_and_nothing_starts(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run_live(pytester, monkeypatch)
    outcomes = result.parseoutcomes()
    assert outcomes.get("skipped", 0) > 50 and "passed" not in outcomes and "failed" not in outcomes
    assert result.ret == 0


def test_with_the_opt_in_but_no_settings_the_session_stops_before_any_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run_live(pytester, monkeypatch, **{ENV_OPT_IN: "1"})
    assert result.ret == 2, result.stdout.str()
    result.stdout.fnmatch_lines([f"*live suite refused to run: set {ENV_CONFIG}*"])
    assert "passed" not in result.parseoutcomes()


def test_with_the_opt_in_in_ci_the_session_stops(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run_live(pytester, monkeypatch, **{ENV_OPT_IN: "1", "CI": "true"})
    assert result.ret == 2
    result.stdout.fnmatch_lines(["*live tests never run in CI*"])
