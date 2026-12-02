"""The CLI frame: parsing, dispatch, output discipline, exit codes and signals."""

from __future__ import annotations

import fcntl
import importlib.metadata
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_watch import __version__, cli, cron, gateway
from review_watch.command import CommandResult, Context
from review_watch.errors import CliError
from review_watch.render import Output, use_color
from tests.fakecrontab import FakeCrontab
from tests.schema_helpers import assert_valid, errors

COMMANDS = [
    "poll",
    "nudge",
    "list",
    "show",
    "edit",
    "accept",
    "approve",
    "reject",
    "rerun",
    "resume",
    "status",
    "validate",
    "logs",
    "cron",
    "export",
    "prune",
    "browse",
]

# Commands whose handler is still the stub (an implemented command is tested in its own file).
STUBBED = [
    name
    for name in COMMANDS
    if name
    not in (
        "cron",
        "poll",
        "nudge",
        "list",
        "show",
        "status",
        "validate",
        "logs",
        "export",
        "prune",
        "edit",
        "accept",
        "approve",
        "reject",
        "rerun",
        "resume",
    )
]

# One valid invocation per command (a flag from every row of the interface table).
VALID = {
    "poll": ["poll", "--repo", "git.example.com/a/b", "--no-start", "--hook", "post-draft=true"],
    "nudge": ["nudge"],
    "list": ["list", "--state", "drafted", "--state", "open", "--repo", "h/a", "--all"]
    + ["--limit", "5", "--pr", "h/a#1"],
    "show": ["show", "rw-aaaaaaaa", "--round", "2", "--draft", "--no-refresh"],
    "edit": ["edit", "rw-aaaaaaaa", "--draft-file", "-", "--base-revision", "1"],
    "accept": ["accept", "rw-aaaaaaaa#1", "--reanchor", "--dry-run", "--approve"]
    + ["--override-escalation=scope", "--yes", "--expect-plan", "a" * 64],
    "approve": ["approve", "rw-aaaaaaaa#1", "--dry-run", "--override-escalation=scope", "--yes"]
    + ["--expect-plan", "a" * 64],
    "reject": ["reject", "rw-aaaaaaaa", "--reason-file", "-", "--dry-run", "--yes"],
    "rerun": ["rerun", "rw-aaaaaaaa", "--force", "--dry-run", "--yes"],
    "resume": ["resume", "rw-aaaaaaaa#1", "--prompt-file", "-", "--dry-run", "--yes"],
    "status": ["status"],
    "validate": ["validate", "--probe"],
    "logs": ["logs", "rw-aaaaaaaa", "--round", "1", "--run", "--limit", "10"],
    "cron": ["cron", "install", "--schedule", "*/5 * * * *", "--dry-run"],
    "export": ["export", "--log", "--since", "2d"],
    "prune": ["prune", "--older-than", "30d", "--dry-run"],
    "browse": ["browse", "--focus", "rw-aaaaaaaa", "--result-file", "/x/r.json", "--all"],
}


@pytest.fixture(autouse=True)
def browse_is_the_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    """These frame tests use ``browse`` as the stub command: it needs a terminal and the extra in
    real life (tests/test_tui.py); here only the frame is under test."""
    monkeypatch.setitem(cli.HANDLERS, "browse", cli.not_implemented)


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text("hosts:\n  - git.example.com\n", encoding="utf-8")
    return path


Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], config_file: Path) -> Run:
    def _run(*argv: str, config: bool = True) -> tuple[int, str, str]:
        full = list(argv) + (["--config", str(config_file)] if config else [])
        code = cli.main(full)
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    return _run


def envelope(out: str) -> dict[str, Any]:
    doc = json.loads(out)
    assert_valid(doc, "cli/error")
    return doc["error"]


@pytest.fixture
def handler(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, Callable[[Context], Any]], None]:
    def install(name: str, fn: Callable[[Context], Any]) -> None:
        handlers = dict(cli.HANDLERS)
        handlers[name] = fn
        monkeypatch.setattr(cli, "HANDLERS", handlers)

    return install


# --- version, help, no command ---------------------------------------------------------


def test_version_prints_package_metadata(run: Run) -> None:
    code, out, err = run("--version", config=False)
    assert (code, err) == (0, "")
    assert out.strip() == f"review-watch {__version__}"
    assert __version__ in (importlib.metadata.version("review-watch"), "0+unknown")


def test_version_wins_over_later_junk_but_not_after_dashdash(run: Run) -> None:
    assert run("poll", "--version", "--bogus", config=False)[0] == 0
    assert run("show", "--", "--version", config=False)[0] == 2  # an id, not a flag... stub


def test_help_goes_to_stdout_and_exits_zero(run: Run) -> None:
    code, out, err = run("--help", config=False)
    assert code == 0 and err == ""
    for name in COMMANDS:
        assert name in out
    assert run("poll", "-h", config=False)[0] == 0


def test_no_command_is_a_usage_error(run: Run) -> None:
    code, out, err = run("--json", config=False)
    assert code == 2 and err == ""
    assert envelope(out)["code"] == "usage"
    code, out, err = run(config=False)
    assert code == 2 and out == "" and "usage" in err


def test_unknown_command(run: Run) -> None:
    code, out, err = run("--json", "frobnicate", config=False)
    assert code == 2
    assert envelope(out)["code"] == "usage"


# --- every command parses and reaches its stub ----------------------------------------


def test_command_table_matches_the_interface() -> None:
    assert list(cli.COMMANDS) == COMMANDS
    assert set(cli.HANDLERS) == set(COMMANDS)


@pytest.mark.parametrize("name", STUBBED)
def test_stub_exits_2_with_a_not_implemented_envelope(run: Run, name: str) -> None:
    code, out, err = run(*VALID[name], "--json")
    assert (code, err) == (2, "")
    body = envelope(out)
    assert body["code"] == "usage"
    assert body["details"]["command"] == name
    assert body["details"]["not_implemented"] is True


@pytest.mark.parametrize("name", STUBBED)
def test_stub_in_human_mode_prints_one_line_on_stderr_only(run: Run, name: str) -> None:
    code, out, err = run(*VALID[name])
    assert code == 2 and out == ""
    assert err.count("\n") == 1 and "not implemented" in err


@pytest.mark.parametrize("name", STUBBED)
def test_global_flags_are_taken_by_every_command(run: Run, name: str) -> None:
    code, _, _ = run(
        *VALID[name], "--verbose", "--actor", "human:me", "--decision-id", "d1", "--json"
    )
    assert code == 2  # not_implemented, not a parse error
    code, out, _ = run(*VALID[name], "--quiet", "--json")
    assert envelope(out).get("details", {}).get("not_implemented") is True


def test_global_flags_are_taken_by_cron(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cron, "find_executable", lambda: "/opt/rw/bin/review-watch")
    with gateway.use_backend(FakeCrontab("")):  # never the real crontab
        code, _, _ = run(
            *VALID["cron"], "--verbose", "--actor", "human:me", "--decision-id", "d1", "--json"
        )
    assert code == 0


def test_global_flags_also_work_before_the_command(run: Run) -> None:
    code, out, _ = run("--json", "--verbose", "browse")
    assert envelope(out)["details"]["command"] == "browse"


# --- argv edge cases ------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["poll", "--js"],  # no abbreviations
        ["poll", "--no-sta"],
        ["pol"],
        ["--verb", "poll"],
        ["poll", "--json", "--json"],
        ["poll", "--json", "--no-start", "--no-start"],
        ["poll", "--repo", "a", "--repo", "b"],
        ["status", "--actor", "human:a", "--actor", "human:b"],
        ["--json", "status", "--json"],  # twice across positions
        ["poll", "--repo"],  # missing value
        ["poll", "--dry-run"],  # not taken by poll
        ["edit", "rw-aaaaaaaa", "--dry-run"],  # nor by edit
        ["list", "--hook", "post-draft=true"],  # --hook only on five commands
        ["poll", "--hook", "nope=true"],
        ["poll", "--hook", "post-draft"],
        ["poll", "--hook", "post-draft="],
        ["status", "extra"],
        ["show"],  # id required
        ["show", "a", "b"],
        ["show", "-x"],  # leading dash is a flag
        ["show", "--weird"],
        ["list", "--limit", "0"],
        ["list", "--limit", "-1"],
        ["list", "--limit", "x"],
        ["list", "--limit", str(10**30)],
        ["show", "rw-aaaaaaaa", "--round", "0"],
        ["edit", "x", "--base-revision", "-3"],
        ["cron"],
        ["cron", "explode"],
        ["status", "--actor", "root"],
        ["status", "--actor", "human:"],
        ["status", "--actor", "human:a b"],
        ["status", "--decision-id", "bad id"],
        ["status", "--decision-id", "-x"],  # separate token: looks like a flag
        ["status", "--decision-id="],
        ["status", "--quiet", "--verbose"],
        ["accept", "x", "--expect-plan", "a" * 64],  # needs --yes
        ["accept", "x", "--yes", "--expect-plan", "xyz"],
        ["accept", "x", "--yes", "--expect-plan", "A" * 64],
        ["rerun", "x", "--reanchor"],  # accept-only
    ],
)
def test_bad_argv_is_a_usage_error(run: Run, argv: list[str]) -> None:
    code, out, err = run(*argv, "--json")
    assert (code, err) == (2, "")
    assert envelope(out)["code"] in {"usage"}


def test_dashdash_lets_an_id_start_with_a_dash(run: Run, config_file: Path) -> None:
    code, out, _ = run(
        "logs", "--json", "--config", str(config_file), "--", "--weird", config=False
    )
    assert code == 10  # "--weird" is read as the reference (no such item), not as a flag
    assert "not_implemented" not in out


def test_decision_id_may_start_with_a_dash_after_an_equals_sign(
    run: Run, handler: Callable[..., None]
) -> None:
    seen: list[tuple[str, ...]] = []

    def h(ctx: Context) -> CommandResult:
        seen.append(ctx.decision_ids)
        return CommandResult({})

    handler("status", h)
    assert run("status", "--decision-id=-a", "--decision-id", "b:c", "--json")[0] == 0
    assert seen == [("-a", "b:c")]


def test_sixteen_decision_ids_pass_and_seventeen_fail(run: Run) -> None:
    ids = lambda n: [x for i in range(n) for x in ("--decision-id", f"d{i}")]  # noqa: E731
    assert run("browse", *ids(16), "--json")[2] == ""
    assert envelope(run("browse", *ids(16), "--json")[1])["details"]["not_implemented"]
    code, out, _ = run("browse", *ids(17), "--json")
    assert code == 2 and "not_implemented" not in out


def test_repeated_decision_ids_are_not_a_duplicate_flag(run: Run) -> None:
    code, out, _ = run("browse", "--decision-id", "a", "--decision-id", "a", "--json")
    assert envelope(out)["details"]["not_implemented"] is True


def test_usage_error_does_not_echo_raw_argv(run: Run) -> None:
    hostile = "\x1b[31mred‮evil\x07"
    for argv in (["--json", hostile], ["--json", "status", hostile], ["--json", "list", hostile]):
        code, out, _ = run(*argv, config=False)
        assert code == 2
        assert "\x1b" not in out and "‮" not in out and "\x07" not in out
        assert len(envelope(out)["message"]) <= 512
    code, out, err = run(hostile, config=False)
    assert code == 2
    assert "\x1b" not in err and "‮" not in err and "\x07" not in err


def test_undecodable_argv_does_not_crash(run: Run) -> None:
    bad = os.fsdecode(b"\xff\xfe")
    code, out, _ = run("--json", "show", bad, config=False)
    assert code == 2
    json.loads(out)


def test_huge_argument_is_capped_in_the_message(run: Run) -> None:
    code, out, _ = run("--json", "x" * 200_000, config=False)
    assert code == 2 and len(out) < 5_000
    assert len(envelope(out)["message"]) <= 512


def test_usage_error_wants_json_only_when_the_flag_is_before_dashdash(run: Run) -> None:
    code, out, err = run("bogus", "--", "--json", config=False)
    assert code == 2 and out == "" and err


def test_usage_error_in_human_mode_goes_to_stderr(run: Run) -> None:
    code, out, err = run("poll", "--bogus", config=False)
    assert code == 2 and out == ""
    assert err.startswith("review-watch: ") and err.count("\n") == 1


# --- check order: usage, then config, then the handler --------------------------------


def test_usage_beats_config(run: Run, tmp_path: Path) -> None:
    code, out, _ = run(
        "--json", "--config", str(tmp_path / "missing.yaml"), "--bogus", config=False
    )
    assert envelope(out)["code"] == "usage"


def test_bad_config_beats_the_handler(
    run: Run, tmp_path: Path, handler: Callable[..., None]
) -> None:
    called: list[int] = []
    handler("status", lambda ctx: called.append(1) or CommandResult({}))
    bad = tmp_path / "bad.yaml"
    bad.write_text("hosts: []\n", encoding="utf-8")
    code, out, err = run("status", "--json", "--config", str(bad), config=False)
    body = envelope(out)
    assert (code, err, called) == (2, "", [])
    assert body["code"] == "config_invalid"
    assert body["details"]["problems"]


def test_missing_config_file_names_the_path(run: Run, tmp_path: Path) -> None:
    code, out, _ = run("status", "--json", "--config", str(tmp_path / "nope.yaml"), config=False)
    body = envelope(out)
    assert code == 2 and body["code"] == "config_invalid"
    assert body["details"]["path"].endswith("nope.yaml")


def test_config_error_in_human_mode(run: Run, tmp_path: Path) -> None:
    code, out, err = run("status", "--config", str(tmp_path / "nope.yaml"), config=False)
    assert code == 2 and out == "" and "config_invalid" in err


# --- handlers: results, sanitizing, errors --------------------------------------------

PRUNE = {"older_than": "30d", "results": [], "warnings": [], "dry_run": True}


def test_json_result_is_one_valid_document_on_stdout(
    run: Run, handler: Callable[..., None]
) -> None:
    handler("prune", lambda ctx: CommandResult(PRUNE, lines=["nothing to prune"]))
    code, out, err = run("prune", "--json")
    assert (code, err) == (0, "")
    assert out.count("\n") == 1 and out.endswith("\n")
    assert_valid(json.loads(out), "cli/prune")


def test_json_output_is_ascii_even_for_untrusted_strings(
    run: Run, handler: Callable[..., None]
) -> None:
    data = dict(PRUNE, warnings=["é", "‮"])
    handler("prune", lambda ctx: CommandResult(data))
    out = run("prune", "--json")[1]
    assert out.isascii() and json.loads(out)["warnings"] == ["é", "‮"]


def test_human_lines_are_sanitized_and_json_lines_are_not_printed(
    run: Run, handler: Callable[..., None]
) -> None:
    handler("prune", lambda ctx: CommandResult(PRUNE, lines=["ok \x1b[31m red‮\nsecond"]))
    code, out, err = run("prune")
    assert (code, err) == (0, "")
    assert "\x1b" not in out and "‮" not in out
    assert "<U+001B>" in out and "<U+202E>" in out
    assert out.count("\n") == 1  # an embedded newline is marked, never printed raw
    assert run("prune", "--json")[1].count("<U+") == 0


def test_quiet_suppresses_human_result_output_but_not_json(
    run: Run, handler: Callable[..., None]
) -> None:
    handler("prune", lambda ctx: CommandResult(PRUNE, lines=["hello"]))
    assert run("prune", "--quiet") == (0, "", "")
    assert run("prune", "--quiet", "--json")[1] != ""


def test_quiet_does_not_hide_errors(run: Run) -> None:
    code, out, err = run("browse", "--quiet")
    assert code == 2 and err


def test_handler_gets_its_context(run: Run, handler: Callable[..., None]) -> None:
    seen: list[Context] = []

    def h(ctx: Context) -> CommandResult:
        seen.append(ctx)
        return CommandResult({})

    handler("poll", h)
    run("poll", "--repo", "r", "--actor", "auto:x", "--decision-id", "d", "--hook", "pre-round=sh")
    (ctx,) = seen
    assert ctx.command == "poll"
    assert ctx.args.repo == "r" and ctx.args.no_start is False
    assert (ctx.actor, ctx.actor_source) == ("auto:x", "flag")
    assert ctx.decision_ids == ("d",)
    assert ctx.hooks == (("pre-round", "sh"),)
    assert ctx.config.settings.hosts == ["git.example.com"]
    assert (ctx.json, ctx.quiet, ctx.verbose) == (False, False, False)


def test_default_actor_without_a_tty_is_auto_unknown(
    run: Run, handler: Callable[..., None]
) -> None:
    seen: list[Context] = []
    handler("status", lambda ctx: seen.append(ctx) or CommandResult({}))
    run("status")
    assert (seen[0].actor, seen[0].actor_source) == ("auto:unknown", "default")


def test_default_actor_on_a_tty_is_human_with_the_config_name(
    run: Run, handler: Callable[..., None], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[Context] = []
    handler("status", lambda ctx: seen.append(ctx) or CommandResult({}))
    monkeypatch.setattr(cli, "stdin_is_tty", lambda: True)
    cfg = tmp_path / "named.yaml"
    cfg.write_text("hosts: [git.example.com]\nme:\n  name: alice\n", encoding="utf-8")
    run("status", "--config", str(cfg), config=False)
    assert seen[0].actor == "human:alice" and seen[0].stdin_tty is True


def test_note_lines_are_human_only_and_flushed(run: Run, handler: Callable[..., None]) -> None:
    def h(ctx: Context) -> CommandResult:
        ctx.out.note("step one \x1b[0m")
        return CommandResult(PRUNE)

    handler("prune", h)
    code, out, _ = run("prune")
    assert out == "step one <U+001B>[0m\n"
    assert run("prune", "--json")[1].count("step") == 0
    assert run("prune", "--quiet")[1] == ""


def test_verbose_diagnostics_go_to_stderr(run: Run, handler: Callable[..., None]) -> None:
    def h(ctx: Context) -> CommandResult:
        ctx.out.debug("detail")
        return CommandResult(PRUNE)

    handler("prune", h)
    assert run("prune", "--json")[2] == ""
    code, out, err = run("prune", "--json", "--verbose")
    assert err == "detail\n" and json.loads(out)


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (CliError("not_found", "no item"), 10),
        (CliError("ambiguous", "two"), 21),
        (CliError("vetoed", "no"), 11),
        (CliError("confirmation_required", "ask", reason="human_required"), 13),
        (CliError("refused", "no", reason="not_drafted", details={"state": "running"}), 20),
        (CliError("failed", "lower", reason="all_hosts_failed"), 12),
        (CliError("state_unsafe", "unsafe", reason="state_unsafe"), 12),
    ],
)
def test_cli_errors_exit_with_their_code(
    run: Run, handler: Callable[..., None], error: CliError, exit_code: int
) -> None:
    def h(ctx: Context) -> CommandResult:
        raise error

    handler("show", h)
    code, out, err = run("show", "x", "--json")
    assert (code, err) == (exit_code, "")
    assert envelope(out)["code"] == error.code
    code, out, err = run("show", "x")
    assert code == exit_code and out == "" and error.code in err


def test_unknown_exception_is_a_safe_internal_error(run: Run, handler: Callable[..., None]) -> None:
    def h(ctx: Context) -> CommandResult:
        raise RuntimeError("password=hunter2")

    handler("status", h)
    for extra in ([], ["--json"], ["--verbose"], ["--json", "--verbose"]):
        code, out, err = run("status", *extra)
        assert code == 1
        assert "hunter2" not in out + err and "Traceback" not in out + err
        assert "RuntimeError" in out + err


def test_verbose_internal_error_names_the_location_not_a_traceback(
    run: Run, handler: Callable[..., None]
) -> None:
    def h(ctx: Context) -> CommandResult:
        raise RuntimeError("secret")

    handler("status", h)
    code, out, err = run("status", "--verbose")
    assert "test_cli.py" in err and "Traceback" not in err and "secret" not in err


def _log_records(state: Path) -> list[dict[str, Any]]:
    path = state / "review-watch" / "log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _state_root() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "review-watch"


def test_unexpected_exception_writes_one_internal_error_record(
    run: Run, handler: Callable[..., None], tmp_path: Path
) -> None:
    _state_root().mkdir(mode=0o700, parents=True, exist_ok=True)

    def h(ctx: Context) -> CommandResult:
        raise RuntimeError("password=hunter2\nTraceback /home/x/secret.py ghp_token")

    handler("status", h)
    code, out, err = run("status", "--json")
    assert code == 1 and envelope(out)["code"] == "internal" and err == ""
    (record,) = _log_records(Path(os.environ["XDG_STATE_HOME"]))
    assert record["event"] == "internal_error" and record["level"] == "error"
    assert set(record) == {"ts", "level", "event", "location"}
    assert record["location"].startswith("test_cli.py:") and record["location"].endswith(" in h")
    assert errors(record, "log") == []
    text = json.dumps(record)
    assert not any(bad in text for bad in ("hunter2", "secret", "ghp_", "RuntimeError", "/home"))


def _failing_status(handler: Callable[..., None]) -> None:
    def h(ctx: Context) -> CommandResult:
        raise RuntimeError("boom")

    handler("status", h)


def test_a_busy_log_lock_never_delays_the_internal_error_exit(
    run: Run, handler: Callable[..., None]
) -> None:
    _failing_status(handler)
    baseline = run("status", "--json")
    root = _state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = root / "log.lock"
    lock.touch()
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = time.monotonic()
        result = run("status", "--json")
        elapsed = time.monotonic() - start
    finally:
        os.close(fd)
    assert result == baseline and result[0] == 1
    assert elapsed < 3
    assert _log_records(Path(os.environ["XDG_STATE_HOME"])) == []


def test_a_failing_log_write_keeps_the_exit_and_output(
    run: Run, handler: Callable[..., None]
) -> None:
    _failing_status(handler)
    baseline = run("status", "--json")
    root = _state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "log.jsonl").unlink(missing_ok=True)
    (root / "log.jsonl").mkdir()  # the log path is a directory: the append cannot work
    result = run("status", "--json")
    assert result == baseline and result[0] == 1


def test_no_internal_error_record_creates_the_state_directory(
    run: Run, handler: Callable[..., None]
) -> None:
    _failing_status(handler)
    assert not _state_root().exists()
    code, out, err = run("status", "--json")
    assert code == 1 and envelope(out)["code"] == "internal" and err == ""
    assert not _state_root().exists()


def test_a_deliberate_cli_error_writes_no_internal_error_record(
    run: Run, handler: Callable[..., None]
) -> None:
    def h(ctx: Context) -> CommandResult:
        raise CliError("failed", "x", reason="all_hosts_failed")

    handler("status", h)
    _state_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    run("status", "--json")
    assert _log_records(Path(os.environ["XDG_STATE_HOME"])) == []


def test_a_hostile_function_name_is_bounded_in_the_record(
    run: Run, handler: Callable[..., None]
) -> None:
    def h(ctx: Context) -> CommandResult:
        raise RuntimeError("x")

    h.__code__ = h.__code__.replace(co_name="f\u00e9\n" + "n" * 500)
    handler("status", h)
    _state_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    code, out, _ = run("status", "--json")
    assert code == 1 and envelope(out)["code"] == "internal"
    (record,) = _log_records(Path(os.environ["XDG_STATE_HOME"]))
    assert record["location"] == "unknown" and errors(record, "log") == []


def test_a_failing_log_write_still_exits_1_internal_with_the_same_output(
    run: Run, handler: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    def h(ctx: Context) -> CommandResult:
        raise RuntimeError("boom")

    handler("status", h)
    before = run("status", "--json")

    def broken(*a: object, **k: object) -> None:
        raise OSError("disk full: hunter2")

    monkeypatch.setattr("review_watch.cli.LogWriter.write", broken)
    after = run("status", "--json")
    assert after == before and after[0] == 1
    assert "hunter2" not in after[1] + after[2]
    monkeypatch.setattr("review_watch.cli.LogWriter", lambda *a, **k: 1 / 0)
    assert run("status", "--json") == before


def test_no_partial_json_when_a_handler_fails_after_building_data(
    run: Run, handler: Callable[..., None]
) -> None:
    handler("prune", lambda ctx: CommandResult({"older_than": object()}))  # not serializable
    code, out, err = run("prune", "--json")
    assert code == 1 and envelope(out)["code"] == "internal"
    assert out.count("\n") == 1


def test_handler_returning_the_wrong_type_is_internal(
    run: Run, handler: Callable[..., None]
) -> None:
    handler("status", lambda ctx: None)
    code, out, _ = run("status", "--json")
    assert code == 1 and envelope(out)["code"] == "internal"


def test_error_after_notes_in_json_mode_prints_only_the_envelope(
    run: Run, handler: Callable[..., None]
) -> None:
    def h(ctx: Context) -> CommandResult:
        ctx.out.note("progress")
        raise CliError("not_found", "gone")

    handler("show", h)
    code, out, _ = run("show", "x", "--json")
    assert code == 10 and envelope(out)["code"] == "not_found" and "progress" not in out


def test_keyboard_interrupt_exits_130_quietly(run: Run, handler: Callable[..., None]) -> None:
    def h(ctx: Context) -> CommandResult:
        raise KeyboardInterrupt

    handler("status", h)
    code, out, err = run("status", "--json")
    assert code == 130 and out == "" and "Traceback" not in err


def test_sigterm_handler_is_installed_during_the_run_and_restored(
    run: Run, handler: Callable[..., None]
) -> None:
    during: list[Any] = []

    def h(ctx: Context) -> CommandResult:
        during.append(signal.getsignal(signal.SIGTERM))
        return CommandResult({})

    handler("status", h)
    before = signal.getsignal(signal.SIGTERM)
    run("status")
    assert during[0] is not before and callable(during[0])
    assert signal.getsignal(signal.SIGTERM) == before


def test_sigterm_handler_raises_a_dedicated_exception_with_the_exit_code() -> None:
    with pytest.raises(cli._Terminated) as exc:
        cli._sigterm(signal.SIGTERM, None)
    assert exc.value.code == 143 and not isinstance(exc.value, Exception)


# --- broken pipe -----------------------------------------------------------------------


class _Closed:
    def __init__(self) -> None:
        self.writes = 0

    def write(self, text: str) -> int:
        self.writes += 1
        raise BrokenPipeError

    def flush(self) -> None:
        raise BrokenPipeError

    def isatty(self) -> bool:
        return False


def test_broken_stdout_keeps_the_commands_exit_code(
    monkeypatch: pytest.MonkeyPatch, config_file: Path, handler: Callable[..., None]
) -> None:
    closed = _Closed()
    monkeypatch.setattr(sys, "stdout", closed)
    handler("prune", lambda ctx: CommandResult(PRUNE))
    assert cli.main(["prune", "--json", "--config", str(config_file)]) == 0
    handler("show", lambda ctx: (_ for _ in ()).throw(CliError("not_found", "x")))
    assert cli.main(["show", "x", "--json", "--config", str(config_file)]) == 10
    assert closed.writes >= 1


def test_broken_stdout_does_not_raise_for_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    out = Output(_Closed(), _Closed(), env={})  # type: ignore[arg-type]
    out.note("a")
    out.note("b")  # swallowed after the first break
    out.finish()


# --- color -----------------------------------------------------------------------------


class _Tty:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.mark.parametrize(
    ("tty", "env", "json_mode", "expected"),
    [
        (True, {"TERM": "xterm"}, False, True),
        (True, {}, False, True),
        (True, {"TERM": "xterm", "NO_COLOR": "1"}, False, False),
        (True, {"TERM": "xterm", "NO_COLOR": ""}, False, True),  # empty NO_COLOR is ignored
        (True, {"TERM": "dumb"}, False, False),
        (False, {"TERM": "xterm"}, False, False),
        (True, {"TERM": "xterm"}, True, False),
    ],
)
def test_use_color(tty: bool, env: dict[str, str], json_mode: bool, expected: bool) -> None:
    assert use_color(_Tty(tty), env, json_mode=json_mode) is expected  # type: ignore[arg-type]


# --- real processes: env -i, LC_ALL=C, stdin from /dev/null ---------------------------


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True, exist_ok=True)
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "LC_ALL": "C",
    }


def _spawn(
    args: list[str], tmp_path: Path, *, stdout: Any = subprocess.PIPE, code: str | None = None
) -> subprocess.Popen[bytes]:
    cmd = (
        [sys.executable, "-I", "-c", code] if code else [sys.executable, "-I", "-m", "review_watch"]
    )
    return subprocess.Popen(
        cmd + args,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=subprocess.PIPE,
        env=_env(tmp_path),
        cwd=tmp_path,
    )


def test_process_version_and_exit_status(tmp_path: Path) -> None:
    proc = _spawn(["--version"], tmp_path)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0 and out.decode().strip() == f"review-watch {__version__}"
    assert err == b""


def test_process_usage_error_with_non_ascii_in_the_c_locale(tmp_path: Path) -> None:
    proc = _spawn(["--json", "café"], tmp_path)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 2 and err == b""
    assert envelope(out.decode())["code"] == "usage"


def test_process_missing_config_is_exit_2_without_a_traceback(tmp_path: Path) -> None:
    proc = _spawn(["status"], tmp_path)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 2 and out == b"" and b"Traceback" not in err


def test_process_closed_stdout_pipe_is_silent(tmp_path: Path) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = _spawn(["--json", "bogus"], tmp_path, stdout=write_fd)
        _, err = proc.communicate(timeout=60)
    finally:
        os.close(write_fd)
    assert proc.returncode == 2  # the exit code of the error, not 120 or a crash
    assert err == b""


_SLOW = """
import sys, time
from pathlib import Path
from review_watch import cli
from review_watch.command import CommandResult

ready, marker = Path(sys.argv[1]), Path(sys.argv[2])

def slow(ctx):
    try:
        ready.write_text("up")
        time.sleep(60)
    finally:
        marker.write_text("cleaned")
    return CommandResult({})

cli.HANDLERS["status"] = slow
sys.exit(cli.main(sys.argv[3:]))
"""


def test_process_sigterm_runs_finally_cleanup_and_exits_143(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\n", encoding="utf-8")
    ready, marker = tmp_path / "ready", tmp_path / "marker"
    proc = _spawn([str(ready), str(marker), "status", "--config", str(cfg)], tmp_path, code=_SLOW)
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), proc.stderr.read() if proc.stderr else b""
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 143
    assert marker.read_text() == "cleaned"
    assert b"Traceback" not in err


# --- round 1 review fixes ----------------------------------------------------------------


def _ids(prefix: str, n: int) -> list[str]:
    return [x for i in range(n) for x in ("--decision-id", f"{prefix}{i}")]


def test_decision_ids_merge_before_and_after_the_command(
    run: Run, handler: Callable[..., None]
) -> None:
    seen: list[tuple[str, ...]] = []

    def h(ctx: Context) -> CommandResult:
        seen.append(ctx.decision_ids)
        return CommandResult({})

    handler("status", h)
    assert run("--decision-id", "a", "status", "--decision-id", "b", "--json")[0] == 0
    assert seen == [("a", "b")]


def test_decision_id_cap_applies_to_the_merged_total(run: Run) -> None:
    code, out, _ = run(*_ids("a", 9), "browse", *_ids("b", 8), "--json")
    assert code == 2 and "not_implemented" not in out
    code, out, _ = run(*_ids("a", 8), "browse", *_ids("b", 8), "--json")
    assert envelope(out)["details"]["not_implemented"] is True


def test_hooks_given_twice_are_kept_and_not_lost(run: Run, handler: Callable[..., None]) -> None:
    seen: list[tuple[Any, ...]] = []
    handler("poll", lambda ctx: seen.append(ctx.hooks) or CommandResult({}))
    run("poll", "--hook", "pre-round=a", "--hook", "post-draft=b", "--json")
    assert seen == [(("pre-round", "a"), ("post-draft", "b"))]


@pytest.mark.parametrize("text", ["\x85", "a b", "a‮b", "   ", "​", "a "])
def test_text_values_reject_unicode_controls_and_blank_text(run: Run, text: str) -> None:
    for argv in (["show", text], ["list", "--repo", text]):
        code, out, _ = run("--json", *argv)
        assert code == 2 and "not_implemented" not in out, argv


def test_text_values_allow_zero_width_joiners(run: Run) -> None:
    for text in ("a\u200db", "a\u200cb"):
        for argv in (["logs", text], ["browse", "--focus", text]):
            code, out, _ = run("--json", *argv)
            if argv[0] == "logs":  # implemented: the text is only a bad reference
                assert "not_implemented" not in out, argv
            else:
                assert envelope(out)["details"]["not_implemented"] is True, argv


def test_handler_system_exit_is_an_internal_envelope(
    run: Run, handler: Callable[..., None]
) -> None:
    for exit_arg in (3, "secret=hunter2", None, 0):

        def h(ctx: Context, arg: Any = exit_arg) -> CommandResult:
            raise SystemExit(arg)

        handler("status", h)
        code, out, err = run("status", "--json")
        assert code == 1 and err == "" and "hunter2" not in out
        assert envelope(out)["code"] == "internal"
        code, out, err = run("status")
        assert code == 1 and out == "" and "hunter2" not in err and "internal" in err


@pytest.mark.parametrize(
    ("sig", "exit_code", "text"),
    [(signal.SIGTERM, 143, ""), (signal.SIGHUP, 129, "hangup")],
)
def test_terminating_signals_unwind_with_their_exit_code(
    run: Run, handler: Callable[..., None], sig: int, exit_code: int, text: str
) -> None:
    cleaned: list[bool] = []

    def h(ctx: Context) -> CommandResult:
        try:
            os.kill(os.getpid(), sig)
            time.sleep(5)
        finally:
            cleaned.append(True)
        return CommandResult({})

    handler("status", h)
    before = signal.getsignal(sig)
    code, out, err = run("status", "--json")
    assert (code, out) == (exit_code, "") and cleaned == [True]
    assert (text in err) and "Traceback" not in err and len(err.splitlines()) <= 1
    assert signal.getsignal(sig) == before


def test_sighup_handler_is_installed_during_the_run_and_restored(
    run: Run, handler: Callable[..., None]
) -> None:
    during: list[Any] = []

    def h(ctx: Context) -> CommandResult:
        during.append(signal.getsignal(signal.SIGHUP))
        return CommandResult({})

    handler("status", h)
    before = signal.getsignal(signal.SIGHUP)
    run("status")
    assert during[0] is not before and callable(during[0])
    assert signal.getsignal(signal.SIGHUP) == before


def test_store_error_through_main_is_exit_10_with_a_valid_envelope(
    run: Run, handler: Callable[..., None]
) -> None:
    from review_watch import store

    def h(ctx: Context) -> CommandResult:
        raise store.StoreMissing("no state.db at /secret/place: boom")

    handler("list", h)
    code, out, err = run("list", "--json")
    body = envelope(out)
    assert (code, err) == (10, "")
    assert body["code"] == "not_found" and body["reason"] == "store_missing"
    assert "/secret" not in out and "boom" not in out


def test_non_finite_numbers_never_crash_the_error_path(
    run: Run, handler: Callable[..., None]
) -> None:
    def h(ctx: Context) -> CommandResult:
        raise CliError(
            "failed",
            "x",
            reason="lower_failed",
            details={"a": float("inf"), "b": float("nan"), "c": 10**400, "d": [float("-inf")]},
            retry_after=float("inf"),
        )

    handler("status", h)
    code, out, err = run("status", "--json")
    assert code == 12 and err == ""
    body = envelope(out)
    assert "retry_after" not in body


def test_unprintable_error_falls_back_to_a_fixed_internal_envelope(
    run: Run, handler: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_watch.render as render

    real = render.dump_document

    def flaky(data: Any) -> str:
        if isinstance(data, dict) and data.get("error", {}).get("code") != "internal":
            raise ValueError("nope")
        return real(data)

    monkeypatch.setattr(render, "dump_document", flaky)
    handler("status", lambda ctx: (_ for _ in ()).throw(CliError("not_found", "gone")))
    code, out, _ = run("status", "--json")
    assert code == 1 and envelope(out)["code"] == "internal"
    monkeypatch.setattr(render, "dump_document", lambda data: (_ for _ in ()).throw(ValueError()))
    code, out, err = run("status", "--json")
    assert code == 10 and out == "" and err == ""


def _shell(args: list[str], tmp_path: Path, redirect: str) -> subprocess.CompletedProcess[bytes]:
    script = 'exec "$0" "$@" ' + redirect
    cmd = ["/bin/sh", "-c", script, sys.executable, "-I", "-m", "review_watch"]
    return subprocess.run(
        cmd + args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=_env(tmp_path),
        cwd=tmp_path,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("redirect", [">&-", "2>&-", ">&- 2>&-"])
@pytest.mark.parametrize(("args", "code"), [(["--version"], 0), (["--json", "bogus"], 2)])
def test_process_closed_standard_streams_keep_the_exit_code(
    tmp_path: Path, redirect: str, args: list[str], code: int
) -> None:
    done = _shell(args, tmp_path, redirect)
    assert done.returncode == code
    assert b"Traceback" not in done.stderr


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="no /dev/full")
@pytest.mark.parametrize("redirect", [">/dev/full", "2>/dev/full"])
@pytest.mark.parametrize(
    ("args", "code"),
    [(["--version"], 0), (["--json", "bogus"], 2), (["bogus"], 2), (["--help"], 0)],
)
def test_process_full_device_keeps_the_exit_code(
    tmp_path: Path, redirect: str, args: list[str], code: int
) -> None:
    done = _shell(args, tmp_path, redirect)
    assert done.returncode == code
    assert b"Traceback" not in done.stderr and b"Exception ignored" not in done.stderr


def test_output_handles_missing_and_failing_streams() -> None:
    class Full:
        def write(self, text: str) -> int:
            raise OSError(28, "No space left on device")

        def flush(self) -> None:
            raise OSError(28, "No space left on device")

    out = Output(None, Full(), env={})  # type: ignore[arg-type]
    out.note("a")
    out.raw_stderr("x")
    out.raw_stderr("y")
    out.finish()


def test_process_sighup_runs_finally_cleanup_and_exits_129(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\n", encoding="utf-8")
    ready, marker = tmp_path / "ready", tmp_path / "marker"
    proc = _spawn([str(ready), str(marker), "status", "--config", str(cfg)], tmp_path, code=_SLOW)
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists()
        proc.send_signal(signal.SIGHUP)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 129 and marker.read_text() == "cleaned"
    assert b"Traceback" not in err and out == b""


def test_process_ignored_sighup_stays_ignored(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\n", encoding="utf-8")
    ready, marker = tmp_path / "ready", tmp_path / "marker"
    cmd = [sys.executable, "-I", "-c", _SLOW, str(ready), str(marker)]
    cmd += ["status", "--config", str(cfg)]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_env(tmp_path),
        cwd=tmp_path,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists()
        proc.send_signal(signal.SIGHUP)
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
        assert proc.poll() is None, "an ignored SIGHUP must not end the process"
        assert not marker.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


def test_unicode_encode_error_on_the_text_fallback_does_not_break_the_stream() -> None:
    class Ascii:
        encoding = "ascii"

        def __init__(self) -> None:
            self.got: list[str] = []

        def write(self, text: str) -> int:
            text.encode("ascii")
            self.got.append(text)
            return len(text)

        def flush(self) -> None:
            pass

    stream = Ascii()
    out = Output(stream, stream, env={})  # type: ignore[arg-type]
    out.write(stream, "caf\u00e9\n")  # type: ignore[arg-type]
    out.write(stream, "ok\n")  # type: ignore[arg-type]
    assert stream.got == ["caf?\n", "ok\n"]


def test_closed_file_value_error_still_breaks_the_stream() -> None:
    class Closed:
        writes = 0

        def write(self, text: str) -> int:
            self.writes += 1
            raise ValueError("I/O operation on closed file.")

        def flush(self) -> None:
            pass

    stream = Closed()
    out = Output(stream, stream, env={})  # type: ignore[arg-type]
    out.write(stream, "a")  # type: ignore[arg-type]
    out.write(stream, "b")  # type: ignore[arg-type]
    assert stream.writes == 1
