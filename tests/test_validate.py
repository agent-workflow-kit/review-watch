"""``review-watch validate [--probe]`` (#48, D-29): the checks, the exits and what it never does.

Every test runs against the recording backend of ``tests/validate_harness.py``: the only calls it
answers are ``<tool> --version``, ``crontab -l`` (``FakeCrontab``) and ``forgectl whoami``; the
real crontab is never reachable.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from review_watch import readiness
from review_watch import store as st
from review_watch.gateway import Call, Outcome, Result
from review_watch.store import Store
from tests import pinned_schemas
from tests.schema_helpers import assert_valid
from tests.validate_harness import (
    World,
    error_doc,
    whoami_doc,
    whoami_entry,
)

GOLDEN = Path(__file__).resolve().parent / "schemas" / "forgectl" / "golden"
VERSION_ARGV = [("forgectl", "--version"), ("review-run", "--version"), ("pr-comment", "--version")]


def result(argv: tuple[str, ...], **fields: Any) -> Result:
    base: dict[str, Any] = {"outcome": Outcome.EXITED, "returncode": 0, "stdout": "", "stderr": ""}
    base.update(fields)
    return Result(argv, base["outcome"], base["returncode"], base["stdout"], base["stderr"])


def tree(root: Path) -> dict[str, tuple[int, str]]:
    """Every path under ``root`` with its mode and a content hash (a directory: empty hash)."""
    out: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        out[str(path)] = (path.lstat().st_mode, digest)
    return out


def state_root() -> Path:
    return st.state_dir()


# --- the happy path and what it runs ----------------------------------------------------


def test_a_clean_run_exits_0_validates_and_runs_only_the_allowed_calls(world: World) -> None:
    code, doc, err = world.validate()
    assert code == 0 and err == "", (doc, err)
    assert_valid(doc, "cli/validate")
    assert doc["ok"] is True
    assert [c["name"] for c in doc["checks"]] == list(readiness.CHECKS)
    assert world.backend.argvs() == [*VERSION_ARGV, ("crontab", "-l")]
    assert all(c.stdin is None and c.cwd is None for c in world.backend.calls)
    assert world.crontab.writes == [] and world.crontab.reads == 1


def test_the_forgectl_version_call_is_bounded_to_30_s_and_4_kib(world: World) -> None:
    world.validate()
    first = world.backend.calls[0]
    assert first.argv == ("forgectl", "--version")
    assert first.timeout == 30.0 and first.max_stdout == 4096
    assert all(c.timeout == 30.0 and c.max_stdout == 4096 for c in world.backend.calls[:3])


def test_probe_runs_one_whoami_per_host_in_config_order(world: World) -> None:
    world.write_config("hosts:\n  - git.example.com\n  - github.com\n")
    code, doc, _ = world.validate("--probe")
    assert code == 0
    assert_valid(doc, "cli/validate")
    assert world.backend.argvs()[4:] == [
        ("forgectl", "--json", "whoami", "--host", "git.example.com"),
        ("forgectl", "--json", "whoami", "--host", "github.com"),
    ]
    assert all(c.timeout is not None and c.timeout <= 120.0 for c in world.backend.calls[4:])
    assert doc["probe"] == {
        "hosts": [
            {"host": h, "token_source": "token_env", "me_matches_login": True, "error": None}
            for h in ("git.example.com", "github.com")
        ],
        "complete": True,
    }
    assert world.codes(doc) == ["store_missing"]


def test_the_real_whoami_golden_is_usable(world: World) -> None:
    real = json.loads((GOLDEN / "whoami-github.json").read_text(encoding="utf-8"))
    pinned_schemas.assert_valid(real, "forgectl", "cli/whoami")
    world.write_config("hosts:\n  - github.com\n  - gitlab.com\n")
    for entry in real["hosts"]:
        world.backend.whoami[entry["host"]] = {"hosts": [entry], "errors": []}
        pinned_schemas.assert_valid(world.backend.whoami[entry["host"]], "forgectl", "cli/whoami")
    code, doc, _ = world.validate("--probe")
    assert code == 0, doc
    by = {h["host"]: h for h in doc["probe"]["hosts"]}
    assert by["github.com"]["error"] is None
    assert (
        by["gitlab.com"]["error"] == "auth_required" and by["gitlab.com"]["token_source"] == "none"
    )
    assert world.codes(doc).count("probe_host_failed") == 1


def test_no_file_is_created_and_the_store_is_not_made(world: World) -> None:
    home = Path(os.environ["HOME"])
    before = tree(home)
    assert world.validate("--probe")[0] == 0
    assert tree(home) == before
    assert not state_root().exists()


def test_stdin_is_never_read(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom:
        def isatty(self) -> bool:
            return False

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"stdin.{name} was used")

    monkeypatch.setattr(sys, "stdin", Boom())
    assert world.validate("--probe")[0] == 0


def test_hook_and_dry_run_flags_are_usage_errors_and_actor_is_ignored(world: World) -> None:
    code, doc, _ = world.validate("--hook", "post-draft=true")
    assert code == 2 and doc["error"]["code"] == "usage"
    code, doc, _ = world.validate("--dry-run")
    assert code == 2 and doc["error"]["code"] == "usage"
    assert world.validate("--actor", "human:me", "--decision-id", "x")[0] == 0
    assert world.backend.argvs().count(("crontab", "-l")) == 1


def test_a_config_failure_runs_nothing_else(world: World) -> None:
    world.write_config("hosts: []\n")
    code, doc, _ = world.validate()
    assert code == 2 and doc["error"]["code"] == "config_invalid"
    assert world.backend.calls == []


def test_human_output_and_quiet(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = world.run("validate", json_out=False)
    assert code == 0
    lines = out.splitlines()
    assert lines[0] == "config: ok: ok"
    assert "store: warning: 1 warning(s)" in lines
    assert lines[13].startswith("warning: store_missing: state.db: ")
    assert any(ln.startswith("note: cron_block_absent: cron: ") for ln in lines)
    code, out, _ = world.run("validate", "--quiet", json_out=False)
    assert code == 0 and out == ""


# --- the three pinned siblings ------------------------------------------------------------


def _missing(world: World, tool: str) -> None:
    (world.bin / tool).unlink()


def test_a_tool_that_does_not_resolve_is_tool_missing_and_runs_nothing(world: World) -> None:
    _missing(world, "forgectl")
    code, doc, _ = world.validate()
    assert code == 12
    err = doc["error"]
    assert err["code"] == "tool_missing" and err["details"]["tool"] == "forgectl"
    assert world.backend.calls == []


@pytest.mark.parametrize("tool", ["review-run", "pr-comment"])
def test_review_run_and_pr_comment_not_found_fail_in_order(world: World, tool: str) -> None:
    _missing(world, tool)
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["details"]["tool"] == tool
    # the tools before it were probed, the ones after it were not
    ran = [a[0] for a in world.backend.argvs()]
    assert ran == ["forgectl", "review-run"][: 1 if tool == "review-run" else 2]


def _fail_with(tool: str, how: str) -> Any:
    def responder(call: Call) -> Result:
        argv = call.argv
        return {
            "nonzero": result(argv, returncode=3, stdout=f"{tool} 0.1.0\n"),
            "spawn": result(argv, outcome=Outcome.SPAWN_FAILED, returncode=None),
            "cancel": result(argv, outcome=Outcome.CANCELLED, returncode=None),
            "timeout": result(argv, outcome=Outcome.TIMEOUT, returncode=None),
            "overcap": result(argv, outcome=Outcome.OUTPUT_TOO_LARGE, returncode=None),
            "notfound": result(argv, outcome=Outcome.NOT_FOUND, returncode=None),
            "garbage": result(argv, stdout="SENTINELRAW\x1b[31m hello\n"),
            "extra": result(argv, stdout=f"{tool} 0.1.0\nmore\n"),
            "minor": result(argv, stdout=f"{tool} 9.9.9\n"),
        }[how]

    return responder


FORGECTL_MAP = [
    ("nonzero", "failed", "lower_failed"),
    ("spawn", "failed", "lower_failed"),
    ("cancel", "failed", "lower_failed"),
    ("timeout", "failed", "lower_failed"),
    ("overcap", "failed", "lower_contract_mismatch"),
    ("notfound", "tool_missing", "tool_missing"),
    ("garbage", "failed", "lower_contract_mismatch"),
    ("extra", "failed", "lower_contract_mismatch"),
    ("minor", "tool_too_old", "tool_too_old"),
]


@pytest.mark.parametrize(("how", "code_name", "reason"), FORGECTL_MAP)
def test_forgectl_version_failures_map_as_the_poll_preflight_does(
    world: World,
    how: str,
    code_name: str,
    reason: str,
) -> None:
    world.backend.version["forgectl"] = _fail_with("forgectl", how)
    code, doc, _ = world.validate()
    err = doc["error"]
    assert code == 12 and err["code"] == code_name and err["reason"] == reason, err
    assert world.backend.argvs() == [("forgectl", "--version")]  # no later version call
    assert "SENTINELRAW" not in json.dumps(doc) and "\x1b" not in json.dumps(doc)
    if how == "timeout":
        assert err["lower_tool"] == "forgectl" and err["lower_code"] == "timeout"
        assert "cause" not in err.get("details", {})
    if how == "minor":
        assert err["details"]["found"] == "9.9.9" and err["details"]["required"] == "0.57.x"


@pytest.mark.parametrize("tool", ["review-run", "pr-comment"])
@pytest.mark.parametrize(
    "how", ["nonzero", "spawn", "cancel", "overcap", "garbage", "extra", "minor"]
)
def test_other_siblings_fail_as_tool_too_old_with_found_unknown(
    world: World,
    tool: str,
    how: str,
) -> None:
    world.backend.version[tool] = _fail_with(tool, how)
    code, doc, _ = world.validate()
    err = doc["error"]
    assert code == 12 and err["code"] == "tool_too_old" and err["details"]["found"] == "unknown"
    assert "SENTINELRAW" not in json.dumps(doc)


@pytest.mark.parametrize("tool", ["review-run", "pr-comment"])
def test_other_siblings_timeout_is_lower_failed(world: World, tool: str) -> None:
    world.backend.version[tool] = _fail_with(tool, "timeout")
    code, doc, _ = world.validate()
    err = doc["error"]
    assert code == 12 and err["code"] == "failed" and err["reason"] == "lower_failed"
    assert err["lower_tool"] == tool and err["lower_code"] == "timeout"


def test_a_hostile_version_line_is_bounded_and_sanitized(world: World) -> None:
    noise = "\x1b]0;x\x07\u202e" * 2000

    def responder(call: Call) -> Result:
        return result(call.argv, stdout="forgectl 0.57.0\n" + noise)

    world.backend.version["forgectl"] = responder
    code, doc, _ = world.validate()
    text = json.dumps(doc)
    assert code == 12 and len(text) < 2000 and "\x1b" not in text and "\u202e" not in text


@pytest.mark.parametrize(
    ("tool", "line"),
    [
        ("forgectl", "forgectl 0.57.5\n"),
        ("review-run", "review-run 0.33.0\n"),
        ("review-run", "review-run 0.33.6\n"),
    ],
)
def test_the_accepted_minors_validate(world: World, tool: str, line: str) -> None:
    world.backend.version[tool] = line
    code, doc, _ = world.validate()
    assert code == 0, doc


@pytest.mark.parametrize(
    ("tool", "line"),
    [
        ("forgectl", "forgectl 0.56.2\n"),
        ("forgectl", "forgectl 0.58.0\n"),
        ("review-run", "review-run 0.23.0\n"),
        ("review-run", "review-run 0.34.0\n"),
    ],
)
def test_the_refused_minors_fail_tool_too_old(world: World, tool: str, line: str) -> None:
    world.backend.version[tool] = line
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["code"] == "tool_too_old", doc


def test_a_patch_other_than_the_pinned_one_is_accepted(world: World) -> None:
    world.backend.version["pr-comment"] = "pr-comment 0.39.9\n"
    code, doc, _ = world.validate()
    assert code == 0
    assert [t["version"] for t in doc["tools"][:3]] == ["0.57.0", "0.33.6", "0.39.9"]


# --- the state directory and the store ----------------------------------------------------


def make_store(root: Path | None = None) -> Path:
    path = root or state_root()
    with Store.open(path):
        pass
    return path


def test_a_present_store_reports_its_version_and_is_not_changed(world: World) -> None:
    root = make_store()
    before = tree(root)
    code, doc, _ = world.validate()
    assert code == 0 and doc["store"] == {"state": "present", "schema_version": st.latest_version()}
    assert "store_missing" not in world.codes(doc)
    after = tree(root)
    # SQLite may add its sidecars to a WAL store; nothing else changes
    assert {k: v for k, v in after.items() if not k.endswith(("-shm", "-wal"))} == {
        k: v for k, v in before.items() if not k.endswith(("-shm", "-wal"))
    }


def test_an_outdated_store_is_a_note_with_its_version_and_is_not_migrated(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as m:
        m.setattr(st, "MIGRATIONS", st.MIGRATIONS[:3])
        make_store()
    db = state_root() / "state.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    code, doc, _ = world.validate()
    assert code == 0 and doc["store"] == {"state": "outdated", "schema_version": 3}
    assert world.codes(doc, "notes")[0] == "store_outdated"
    assert "store_missing" not in world.codes(doc)
    assert sqlite3.connect(db).execute("PRAGMA user_version").fetchone()[0] == 3
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_a_missing_or_empty_store_warns(world: World) -> None:
    code, doc, _ = world.validate()
    assert doc["store"] == {"state": "missing", "schema_version": None}
    root = state_root()
    root.mkdir(parents=True, mode=0o700)
    code, doc, _ = world.validate()
    assert "store_missing" in world.codes(doc)  # a state directory with no state.db
    (root / "state.db").write_bytes(b"")
    (root / "state.db").chmod(0o600)
    code, doc, _ = world.validate()
    assert code == 0 and doc["store"]["state"] == "missing"
    assert (root / "state.db").stat().st_size == 0 and sorted(os.listdir(root)) == ["state.db"]


def test_a_busy_store_is_a_warning_not_a_failure(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_store()

    def busy(*a: Any, **k: Any) -> Any:
        raise st.StoreBusy("busy")

    monkeypatch.setattr(readiness.Store, "open", busy)
    code, doc, _ = world.validate()
    assert code == 0 and doc["store"] == {"state": "busy", "schema_version": None}
    assert "store_busy" in world.codes(doc)


def test_a_busy_version_read_is_a_fact_and_another_sqlite_error_is_a_store_refusal(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_store()
    message = ["database is locked"]

    class Fake:
        def schema_version(self) -> int:
            raise sqlite3.OperationalError(message[0])

        def close(self) -> None:
            pass

    monkeypatch.setattr(readiness.Store, "open", lambda *a, **k: Fake())
    code, doc, _ = world.validate()
    assert code == 0 and doc["store"] == {"state": "busy", "schema_version": None}
    message[0] = "disk I/O error"
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["reason"] == "store_io"


def test_a_newer_store_fails_state_unsafe(world: World) -> None:
    root = make_store()
    con = sqlite3.connect(root / "state.db")
    con.execute(f"PRAGMA user_version = {st.latest_version() + 1}")
    con.close()
    code, doc, _ = world.validate()
    assert code == 12
    assert doc["error"]["code"] == "state_unsafe" and doc["error"]["reason"] == "newer_schema"


def test_a_foreign_database_fails_store_corrupt(world: World) -> None:
    root = state_root()
    root.mkdir(parents=True, mode=0o700)
    (root / "state.db").write_bytes(b"not a database" * 20)
    (root / "state.db").chmod(0o600)
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["reason"] == "store_corrupt"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (st.StoreIOError("x", reason="store_disk_full"), "store_disk_full"),
        (st.StoreReadOnly("x"), "store_read_only"),
        (st.StoreIOError("x"), "store_io"),
    ],
)
def test_io_errors_of_the_open_are_fatal(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    reason: str,
) -> None:
    make_store()

    def fail(*a: Any, **k: Any) -> Any:
        raise error

    monkeypatch.setattr(readiness.Store, "open", fail)
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["reason"] == reason


@pytest.mark.parametrize("name", ["log.lock", "log.jsonl", "audit.jsonl"])
def test_an_unsafe_log_file_fails_state_unsafe(world: World, name: str) -> None:
    root = make_store()
    target = world.tmp / "elsewhere"
    target.write_text("x", encoding="utf-8")
    (root / name).symlink_to(target)
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["code"] == "state_unsafe"
    assert doc["error"]["reason"] == "symlink"
    assert target.read_text(encoding="utf-8") == "x"


def test_a_hard_linked_or_fifo_log_file_fails_and_a_fifo_is_never_opened(world: World) -> None:
    root = make_store()
    (root / "log.jsonl").write_text("", encoding="utf-8")
    (root / "log.jsonl").chmod(0o600)
    os.link(root / "log.jsonl", world.tmp / "other-name")
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["reason"] == "hardlinked"
    os.unlink(root / "log.jsonl")
    os.mkfifo(root / "log.jsonl")
    code, doc, _ = world.validate()  # an open would block: lstat only
    assert code == 12 and doc["error"]["reason"] == "not_a_file"


def test_a_loose_log_mode_is_not_a_failure_and_is_not_tightened(world: World) -> None:
    root = make_store()
    (root / "log.jsonl").write_text("", encoding="utf-8")
    (root / "log.jsonl").chmod(0o644)
    code, doc, _ = world.validate()
    assert code == 0, doc
    assert (root / "log.jsonl").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("sub", ["tmp", "jobs"])
def test_an_unsafe_tmp_or_jobs_directory_fails(world: World, sub: str) -> None:
    root = make_store()
    (world.tmp / "real").mkdir()
    (root / sub).symlink_to(world.tmp / "real")
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["reason"] == "symlink"


def test_an_unsafe_state_root_fails_even_without_a_store(world: World) -> None:
    root = state_root()
    root.mkdir(parents=True, mode=0o700)
    root.chmod(0o777)
    code, doc, _ = world.validate()
    assert code == 12 and doc["error"]["reason"] == "writable_by_others"


# --- gatectl and jobsctl ------------------------------------------------------------------


def test_gatectl_is_resolved_only_when_something_needs_it(world: World) -> None:
    _missing(world, "gatectl")
    code, doc, _ = world.validate()
    assert code == 0 and doc["checks"][6]["status"] == "skipped"
    world.write_config("hosts: [git.example.com]\nrevert:\n  enabled: true\n")
    code, doc, _ = world.validate()
    gate = [f for f in doc["warnings"] if f["code"] == "gatectl_missing"]
    assert [f["key"] for f in gate] == ["revert.enabled"]
    assert doc["checks"][6]["status"] == "warning"
    world.stub("gatectl")
    code, doc, _ = world.validate()
    assert "gatectl_missing" not in world.codes(doc)
    assert doc["tools"][3]["path"] == str(world.bin / "gatectl")
    assert all("gatectl" not in a[0] for a in world.backend.argvs())  # resolved, never run


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ("auto_post: {enabled: true}\n", "auto_post.enabled"),
        (
            "auto_approve: {enabled: true}\nauto_post: {enabled: true}\n",
            "auto_post.enabled",
        ),
        ("revert: {enabled: true}\n", "revert.enabled"),
        (
            "revert: {enabled: true}\nrepos:\n  git.example.com/a/b:\n"
            "    auto_post: {enabled: true}\n",
            "repos.git.example.com/a/b.auto_post.enabled",
        ),
        (
            "auto_post: {enabled: true}\nrepos:\n  git.example.com/a/b:\n"
            "    auto_approve: {enabled: true}\n",
            "repos.git.example.com/a/b.auto_approve.enabled",
        ),
    ],
)
def test_the_gatectl_key_is_the_first_enabling_key(world: World, config: str, key: str) -> None:
    _missing(world, "gatectl")
    world.write_config(f"hosts: [git.example.com]\n{config}")
    code, doc, _ = world.validate()
    assert code == 0, doc
    assert [f["key"] for f in doc["warnings"] if f["code"] == "gatectl_missing"] == [key]


@pytest.mark.parametrize(
    ("mode", "present", "warn", "note", "skipped"),
    [
        ("true", False, "jobsctl_missing", None, False),
        ("auto", False, None, "jobsctl_inline", False),
        ("false", False, None, None, True),
        ("true", True, None, None, False),
        ("auto", True, None, None, False),
    ],
)
def test_jobsctl_decisions(
    world: World,
    mode: str,
    present: bool,
    warn: str | None,
    note: str | None,
    skipped: bool,
) -> None:
    if not present:
        _missing(world, "jobsctl")
    world.write_config(f"hosts: [git.example.com]\njobs:\n  use_jobsctl: {mode}\n")
    code, doc, _ = world.validate()
    assert code == 0, doc
    assert ("jobsctl_missing" in world.codes(doc)) == (warn is not None)
    assert ("jobsctl_inline" in world.codes(doc, "notes")) == (note is not None)
    assert (doc["checks"][7]["status"] == "skipped") == skipped
    assert all("jobsctl" not in a[0] for a in world.backend.argvs())


# --- cron -------------------------------------------------------------------------------


def install(world: World, config: str | None = None) -> None:
    if config is not None:
        world.write_config(config)
    with_gateway(world, ["cron", "install"])


def with_gateway(world: World, argv: list[str]) -> None:
    from review_watch import cli, gateway

    with gateway.use_backend(world.backend):
        assert cli.main([*argv, "--config", str(world.config_path), "--json"]) == 0
    world.capsys.readouterr()


def test_an_installed_block_is_installed_and_any_valid_schedule_passes(world: World) -> None:
    install(world)
    reads = world.crontab.reads
    code, doc, _ = world.validate()
    assert doc["cron"] == {"state": "installed"} and "cron_block_outdated" not in world.codes(doc)
    assert world.crontab.reads == reads + 1 and len(world.crontab.writes) == 1
    with_gateway(world, ["cron", "install", "--schedule", "7 * * * *"])
    code, doc, _ = world.validate()
    assert doc["cron"] == {"state": "installed"}


def test_turning_nudge_on_makes_the_block_outdated(world: World) -> None:
    install(world)
    world.write_config("hosts: [git.example.com]\ncron:\n  nudge: true\n")
    code, doc, _ = world.validate()
    assert code == 0 and doc["cron"] == {"state": "outdated"}
    assert "cron_block_outdated" in world.codes(doc)
    assert len(world.crontab.writes) == 1  # read only


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        ("# review-watch managed v1\nPATH=/bin\n", "missing_end"),
        ("# review-watch managed end\n", "orphan_end"),
        ("# review-watch managed v1\n# review-watch managed v1\n", "nested_start"),
        ("# review-watch managed v2\nx\n# review-watch managed end\n", "foreign_version"),
        ("# review-watch managed vx\n", "foreign_version"),
        ("# review-watch managed v1\nPATH=/bin\nx\n# review-watch managed end\n", "edited_block"),
        (
            "# review-watch managed v1\n" + "# x\n" * 20 + "# review-watch managed end\n",
            "block_too_large",
        ),
    ],
)
def test_the_readers_refusals_are_cron_block_invalid_with_their_cause(
    world: World,
    text: str,
    cause: str,
) -> None:
    world.crontab.text = text + "SENTINELCRON * * * * * x\n"
    code, doc, _ = world.validate()
    assert code == 0 and doc["cron"] == {"state": "invalid"}
    found = [f for f in doc["warnings"] if f["code"] == "cron_block_invalid"]
    assert found[0]["details"] == {"cause": cause}
    assert "SENTINELCRON" not in json.dumps(doc)


def test_a_duplicate_block_is_invalid(world: World) -> None:
    install(world)
    world.crontab.text = (world.crontab.text or "") * 2
    code, doc, _ = world.validate()
    assert doc["cron"]["state"] == "invalid"
    assert [f["details"] for f in doc["warnings"] if f["code"] == "cron_block_invalid"] == [
        {"cause": "duplicate_block"}
    ]


@pytest.mark.parametrize(("text", "cause"), [("a\x00b\n", "nul"), ("# x\n" * 300000, "too_large")])
def test_a_nul_or_oversized_table_is_unreadable(world: World, text: str, cause: str) -> None:
    world.crontab.text = text
    code, doc, _ = world.validate()
    assert code == 0 and doc["cron"] == {"state": "unreadable"}
    assert [f["details"] for f in doc["warnings"] if f["code"] == "crontab_unreadable"] == [
        {"cause": cause}
    ]


def test_a_failing_crontab_read_is_unreadable_and_a_missing_program_is_a_note(world: World) -> None:
    argv = ("crontab", "-l")
    world.crontab.read_failure = result(argv, returncode=2, stderr="SENTINELERR")
    code, doc, _ = world.validate()
    assert doc["cron"]["state"] == "unreadable" and "crontab_unreadable" in world.codes(doc)
    assert "SENTINELERR" not in json.dumps(doc)
    world.crontab.read_failure = result(argv, outcome=Outcome.TIMEOUT, returncode=None)
    assert world.validate()[1]["cron"]["state"] == "unreadable"
    world.crontab.read_failure = result(argv, outcome=Outcome.NOT_FOUND, returncode=None)
    code, doc, _ = world.validate()
    assert code == 0 and doc["cron"] == {"state": "no_crontab"}
    assert world.codes(doc, "notes")[0] == "crontab_missing"


def test_no_block_is_a_note_and_no_crontab_at_all_reads_as_an_empty_table(world: World) -> None:
    world.crontab.text = "0 * * * * other\n"
    code, doc, _ = world.validate()
    assert doc["cron"]["state"] == "absent" and "cron_block_absent" in world.codes(doc, "notes")
    assert "cron_block_unbuildable" not in world.codes(doc)


def test_a_stray_poll_line_is_reported_like_cron_install(world: World) -> None:
    world.crontab.text = "*/5 * * * * /usr/bin/review-watch poll --quiet\n"
    code, doc, _ = world.validate()
    assert "stray_poll_line" in world.codes(doc)


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ("cron: {env_file: relative/env}\n", "cron.env_file"),
        ("cron: {env_file: '/a/b$c'}\n", "cron.env_file"),
        ("forgectl_cmd: [rel/forgectl]\n", "forgectl_cmd"),
        ("gatectl_cmd: [rel/gatectl]\n", "gatectl_cmd"),
    ],
)
def test_an_unbuildable_block_is_a_warning_with_the_key(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    key: str,
) -> None:
    world.write_config(f"hosts: [git.example.com]\n{config}")
    if key == "forgectl_cmd":  # a relative word: resolve it for the version call
        (world.tmp / "rel").mkdir()
        (world.tmp / "rel" / "forgectl").write_text("#!/bin/sh\n", encoding="utf-8")
        (world.tmp / "rel" / "forgectl").chmod(0o755)
        monkeypatch.chdir(world.tmp)
    code, doc, _ = world.validate()
    assert code == 0, doc
    found = [f["key"] for f in doc["warnings"] if f["code"] == "cron_block_unbuildable"]
    assert found == [key] and doc["cron"] == {"state": "unbuildable"}


def test_a_missing_review_watch_executable_is_unbuildable(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from review_watch import cron

    monkeypatch.setattr(cron, "find_executable", lambda: None)
    code, doc, _ = world.validate()
    assert code == 0 and doc["cron"] == {"state": "unbuildable"}
    assert [f["key"] for f in doc["warnings"] if f["code"] == "cron_block_unbuildable"] == ["cron"]


def test_a_table_that_would_outgrow_the_limit_is_unbuildable(world: World) -> None:
    # 1048576 - 40 bytes: readable, but the block would tip it over 1 MiB
    world.crontab.text = ("#" + "x" * 998 + "\n") * 1048 + "#" + "x" * 534 + "\n"
    code, doc, _ = world.validate()
    assert code == 0, doc
    assert doc["cron"] == {"state": "unbuildable"}
    assert [f["key"] for f in doc["warnings"] if f["code"] == "cron_block_unbuildable"] == ["cron"]


def test_cron_path_unresolved_uses_the_path_of_the_installed_block(world: World) -> None:
    install(world)
    lines = (world.crontab.text or "").splitlines()
    lines[1] = "PATH=/nonexistent/bin:/usr/bin"
    world.crontab.text = "\n".join(lines) + "\n"
    code, doc, _ = world.validate()
    assert doc["cron"]["state"] == "outdated"
    unresolved = [f for f in doc["warnings"] if f["code"] == "cron_path_unresolved"]
    assert [f["key"] for f in unresolved] == ["forgectl_cmd", "review_run_cmd", "pr_comment_cmd"]
    assert unresolved[0]["details"] == {"tool": "forgectl"}


def test_cron_path_unresolved_is_skipped_without_a_block(world: World) -> None:
    code, doc, _ = world.validate()
    assert "cron_path_unresolved" not in world.codes(doc)


# --- the env file -------------------------------------------------------------------------


def env_config(world: World, path: str) -> None:
    world.write_config(f"hosts: [git.example.com]\ncron:\n  env_file: '{path}'\n")


def test_env_file_missing_safe_and_unsafe(world: World) -> None:
    env = world.tmp / "env"
    env_config(world, str(env))
    code, doc, _ = world.validate()
    assert "env_file_missing" in world.codes(doc)
    assert [f["key"] for f in doc["warnings"] if f["code"] == "env_file_missing"] == [
        "cron.env_file"
    ]
    env.write_text("TOKEN=SENTINELENV\n", encoding="utf-8")
    env.chmod(0o600)
    code, doc, _ = world.validate()
    assert not {"env_file_missing", "env_file_unsafe"} & set(world.codes(doc))
    assert doc["checks"][9]["status"] == "ok"
    for mode in (0o644, 0o660, 0o606):
        env.chmod(mode)
        assert "env_file_unsafe" in world.codes(world.validate()[1])
    assert "SENTINELENV" not in json.dumps(world.validate()[1])


def test_env_file_is_never_opened(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    env = world.tmp / "fifo-env"
    os.mkfifo(env)  # opening it for reading would block
    env_config(world, str(env))
    code, doc, _ = world.validate()
    assert code == 0 and "env_file_unsafe" in world.codes(doc)


def test_env_file_symlinks_are_judged_by_their_target(world: World) -> None:
    target = world.tmp / "target"
    target.write_text("x", encoding="utf-8")
    target.chmod(0o600)
    link = world.tmp / "link"
    link.symlink_to(target)
    env_config(world, str(link))
    assert not {"env_file_missing", "env_file_unsafe"} & set(world.codes(world.validate()[1]))
    target.chmod(0o666)
    assert "env_file_unsafe" in world.codes(world.validate()[1])
    target.unlink()
    assert "env_file_missing" in world.codes(world.validate()[1])


def test_env_file_tilde_is_expanded_and_a_relative_value_is_unbuildable(world: World) -> None:
    env_config(world, "~/rw-env")
    assert "env_file_missing" in world.codes(world.validate()[1])
    env_config(world, "rw-env")
    code, doc, _ = world.validate()
    keys = [f["key"] for f in doc["warnings"] if f["code"] == "cron_block_unbuildable"]
    assert keys == ["cron.env_file"] and "env_file_missing" not in world.codes(doc)
    assert doc["checks"][9]["status"] == "skipped"


def test_a_relative_env_file_is_reported_even_without_a_crontab_program(world: World) -> None:
    world.crontab.read_failure = result(
        ("crontab", "-l"), outcome=Outcome.NOT_FOUND, returncode=None
    )
    env_config(world, "rw-env")
    code, doc, _ = world.validate()
    assert doc["cron"]["state"] == "no_crontab"
    assert "cron_block_unbuildable" in world.codes(doc)


# --- hooks and settings -------------------------------------------------------------------


def hooks_config(**entries: list[str]) -> str:
    out = "hosts: [git.example.com]\nhooks:\n"
    for name, cmds in entries.items():
        out += f"  {name.replace('_', '-')}:\n" + "".join(
            f"    - cmd: {json.dumps(c)}\n" for c in cmds
        )
    return out


def test_refused_hooks_are_warnings_that_name_the_key_and_never_the_command(world: World) -> None:
    world.write_config(
        hooks_config(
            pre_round=["crontab SENTINELHOOK"],
            post_draft=['sh -c "tmux SENTINELHOOK"', "ok-hook-not-there SENTINELHOOK"],
        )
    )
    code, doc, _ = world.validate()
    assert code == 0, doc
    got = {(f["code"], f["key"]) for f in doc["warnings"]}
    assert ("hook_refused", "hooks.pre-round[0]") in got
    assert ("hook_refused", "hooks.post-draft[0]") in got
    assert ("hook_unresolved", "hooks.post-draft[1]") in got
    assert doc["checks"][10]["status"] == "warning"
    assert "SENTINELHOOK" not in json.dumps(doc)
    assert not any("hook" in a[0] for a in world.backend.argvs())


@pytest.mark.parametrize(
    "command",
    [
        "A=1 nothere",
        "if true; then nothere; fi",
        "./relative-script.sh",
        "$HOME/bin/x",
        "'quoted' word",
        "cd /tmp && nothere",
        "> /dev/null",
        *(f"{w} nothere" for w in ("let", "pushd", "popd", "dirs", "shopt", "fc", "disown")),
        *(f"{w} nothere" for w in ("help", "history")),
    ],
)
def test_hook_first_words_the_shell_interprets_are_not_judged(world: World, command: str) -> None:
    world.write_config(hooks_config(post_attention=[command]))
    code, doc, _ = world.validate()
    assert "hook_unresolved" not in world.codes(doc) and "hook_refused" not in world.codes(doc)


def test_a_resolvable_hook_and_the_notification_notes(world: World) -> None:
    code, doc, _ = world.validate()
    assert "no_notification_hook" in world.codes(doc, "notes")
    world.stub("notify")
    world.write_config(hooks_config(post_attention=["notify --x"]))
    code, doc, _ = world.validate()
    assert "hook_unresolved" not in world.codes(doc)
    assert "no_notification_hook" not in world.codes(doc, "notes")
    world.write_config(
        hooks_config(post_attention=["notify"]) + "templates:\n  post-draft: 'draft {item}'\n"
    )
    code, doc, _ = world.validate()
    unused = [f for f in doc["notes"] if f["code"] == "template_unused"]
    assert [f["key"] for f in unused] == ["templates.post-draft"]


def test_settings_findings(world: World) -> None:
    world.write_config(
        "hosts: [git.example.com]\nlimits: {rounds_per_day: null}\n"
        "start: {external_authors: review}\n"
        "auto_post: {enabled: true}\nauto_approve: {enabled: true}\n"
        "repos:\n  git.example.com/a/b: {}\n  git.example.com/a/c:\n    auto_approve:\n"
        "      paths: ['docs/**']\n"
    )
    code, doc, _ = world.validate()
    assert code == 0, doc
    warned = {(f["code"], f["key"]) for f in doc["warnings"]}
    assert ("auto_approve_no_paths", "repos.git.example.com/a/b.auto_approve.paths") in warned
    assert ("auto_approve_no_paths", "repos.git.example.com/a/c.auto_approve.paths") not in warned
    assert ("auto_approve_no_trusted_authors", "auto_approve.trusted_author_ids") in warned
    assert {"daily_limit_off", "external_authors_review"} <= set(world.codes(doc, "notes"))


def test_revert_needs_an_approve_policy_somewhere(world: World) -> None:
    world.write_config("hosts: [git.example.com]\nrevert: {enabled: true}\n")
    assert "revert_without_approve_policy" in world.codes(world.validate()[1])
    world.write_config(
        "hosts: [git.example.com]\nrevert: {enabled: true}\n"
        "auto_post: {enabled: true}\nauto_approve:\n  enabled: true\n"
        "  trusted_author_ids: ['git.example.com:1']\n"
    )
    assert "revert_without_approve_policy" not in world.codes(world.validate()[1])


def test_revert_needs_a_policy_even_when_only_the_global_flag_is_on(world: World) -> None:
    world.write_config(
        "hosts: [git.example.com]\nrevert: {enabled: true}\n"
        "auto_post: {enabled: true}\nauto_approve:\n  enabled: true\n"
        "  trusted_author_ids: ['git.example.com:1']\n"
        "repos:\n  git.example.com/a/b:\n    auto_approve: {enabled: false}\n"
    )
    assert "revert_without_approve_policy" in world.codes(world.validate()[1])


# --- the probe --------------------------------------------------------------------------


def hosts_config(n: int) -> str:
    return "hosts:\n" + "".join(f"  - h{i}.example.com\n" for i in range(n))


def test_a_failing_host_is_a_warning_and_the_others_pass(world: World) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = error_doc("network_error", "SENTINELMSG\x1b[31m")
    world.backend.whoami["h0.example.com"] = lambda c: result(
        c.argv, returncode=12, stdout=json.dumps(error_doc("network_error", "SENTINELMSG\x1b[1m"))
    )
    code, doc, _ = world.validate("--probe")
    assert code == 0, doc
    failed = [f for f in doc["warnings"] if f["code"] == "probe_host_failed"]
    assert [(f["key"], f["details"]) for f in failed] == [("hosts[0]", {"code": "network_error"})]
    assert "SENTINELMSG" not in json.dumps(doc)
    assert doc["probe"]["hosts"][0]["error"] == "network_error"
    assert doc["probe"]["hosts"][1]["error"] is None
    assert_valid(doc, "cli/validate")


def test_every_host_failing_is_all_hosts_failed_with_pollss_shape(world: World) -> None:
    world.write_config(hosts_config(2))
    for h in ("h0.example.com", "h1.example.com"):
        world.backend.whoami[h] = lambda c: result(
            c.argv, returncode=12, stdout=json.dumps(error_doc("auth_required"))
        )
    code, doc, _ = world.validate("--probe")
    err = doc["error"]
    assert code == 12 and err["code"] == "failed" and err["reason"] == "all_hosts_failed"
    assert err["details"]["hosts"] == [
        {"host": "h0.example.com", "code": "auth_required"},
        {"host": "h1.example.com", "code": "auth_required"},
    ]
    assert set(doc) == {"error"}


def test_a_null_login_or_id_is_probe_host_failed_auth_required(world: World) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = whoami_doc(
        "h0.example.com", login=None, id=None, me=None, me_matches_login=None, token_source="none"
    )
    code, doc, _ = world.validate("--probe")
    assert code == 0
    found = [f for f in doc["warnings"] if f["key"] == "hosts[0]"]
    assert [(f["code"], f["details"]) for f in found] == [
        ("probe_host_failed", {"code": "auth_required"})
    ]


def test_a_null_me_is_probe_host_failed_config_invalid(world: World) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = whoami_doc("h0.example.com", me=None)
    code, doc, _ = world.validate("--probe")
    found = [f for f in doc["warnings"] if f["key"] == "hosts[0]"]
    assert [(f["code"], f["details"]) for f in found] == [
        ("probe_host_failed", {"code": "config_invalid"})
    ]


def test_no_credential_does_not_depend_on_other_hosts(world: World) -> None:
    world.write_config(hosts_config(1))
    world.backend.whoami["h0.example.com"] = whoami_doc("h0.example.com", token_source="none")
    code, doc, _ = world.validate("--probe")
    assert code == 0 and world.codes(doc).count("probe_no_credential") == 1
    assert doc["probe"]["hosts"][0]["token_source"] == "none"


def test_a_me_mismatch_warns_only_when_another_host_is_usable(world: World) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = whoami_doc(
        "h0.example.com", me="someoneelse", me_matches_login=False
    )
    code, doc, _ = world.validate("--probe")
    assert code == 0 and "probe_me_mismatch" in world.codes(doc)
    assert doc["probe"]["hosts"][0]["error"] == "config_invalid"
    world.write_config(hosts_config(1))
    code, doc, _ = world.validate("--probe")
    assert code == 12 and doc["error"]["reason"] == "all_hosts_failed"
    assert doc["error"]["details"]["hosts"] == [
        {"host": "h0.example.com", "code": "config_invalid"}
    ]


def test_a_me_that_differs_only_in_ascii_case_is_usable_and_a_unicode_fold_is_not(
    world: World,
) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = whoami_doc("h0.example.com", me="REVIEWER")
    world.backend.whoami["h1.example.com"] = whoami_doc("h1.example.com", login="ſ", me="S")
    code, doc, _ = world.validate("--probe")
    assert code == 0
    assert doc["probe"]["hosts"][0]["error"] is None
    assert [f["key"] for f in doc["warnings"] if f["code"] == "probe_me_mismatch"] == ["hosts[1]"]


@pytest.mark.parametrize(
    "stdout",
    [
        "{not json",
        "[]",
        json.dumps({"hosts": [], "errors": []}),
        json.dumps({"hosts": [{"host": "h0.example.com", "backend": "svn"}], "errors": []}),
        json.dumps(whoami_doc("h0.example.com", login="x" * 5000)),
    ],
)
def test_a_malformed_answer_is_probe_host_failed_contract_mismatch(
    world: World,
    stdout: str,
) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = lambda c: result(c.argv, stdout=stdout)
    code, doc, _ = world.validate("--probe")
    assert code == 0, doc
    found = [f for f in doc["warnings"] if f["key"] == "hosts[0]"]
    assert [f["details"] for f in found] == [{"code": "lower_contract_mismatch"}]


@pytest.mark.parametrize(
    ("outcome", "code_name"),
    [(Outcome.TIMEOUT, "timeout"), (Outcome.SPAWN_FAILED, "spawn_failed")],
)
def test_a_lost_whoami_call_is_probe_host_failed(
    world: World,
    outcome: Outcome,
    code_name: str,
) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = lambda c: result(
        c.argv, outcome=outcome, returncode=None
    )
    code, doc, _ = world.validate("--probe")
    found = [f for f in doc["warnings"] if f["key"] == "hosts[0]"]
    assert [f["details"] for f in found] == [{"code": code_name}]


def test_a_reserved_or_odd_error_code_never_reaches_the_output_raw(world: World) -> None:
    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = lambda c: result(
        c.argv, returncode=12, stdout=json.dumps(error_doc("Not A Code\x1b[31m"))
    )
    code, doc, _ = world.validate("--probe")
    assert code == 0
    assert [f["details"] for f in doc["warnings"] if f["key"] == "hosts[0]"] == [
        {"code": "lower_contract_mismatch"}
    ]


def test_the_probe_budget_is_300_s_on_a_simulated_clock(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(readiness, "CLOCK", lambda: now[0])
    timeouts: list[float] = []

    def slow(call: Call) -> Result:
        timeouts.append(call.timeout or 0)
        now[0] += 100.0
        return result(call.argv, returncode=12, stdout=json.dumps(error_doc("network_error")))

    world.write_config(hosts_config(5))
    for i in range(5):
        world.backend.whoami[f"h{i}.example.com"] = slow
    code, doc, _ = world.validate("--probe")
    # every asked host failed, but two hosts were not reached: never all_hosts_failed
    assert code == 0, doc
    assert timeouts == [120.0, 120.0, 100.0]
    assert doc["probe"]["complete"] is False and len(doc["probe"]["hosts"]) == 3
    assert [f["key"] for f in doc["warnings"] if f["code"] == "probe_deadline"] == ["hosts"]
    assert world.codes(doc).count("probe_host_failed") == 3


def test_a_mismatch_is_reported_when_the_deadline_hides_the_other_hosts(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(readiness, "CLOCK", lambda: now[0])

    def mismatch(call: Call) -> Result:
        now[0] += 300.0
        doc = whoami_doc("h0.example.com", me="someoneelse", me_matches_login=False)
        return result(call.argv, stdout=json.dumps(doc))

    world.write_config(hosts_config(2))
    world.backend.whoami["h0.example.com"] = mismatch
    code, doc, _ = world.validate("--probe")
    assert code == 0, doc
    assert doc["probe"]["complete"] is False and len(doc["probe"]["hosts"]) == 1
    assert [f["key"] for f in doc["warnings"] if f["code"] == "probe_me_mismatch"] == ["hosts[0]"]
    assert "probe_deadline" in world.codes(doc)


def test_fifty_one_mismatching_hosts_are_reported_not_all_hosts_failed(world: World) -> None:
    world.write_config(hosts_config(51))
    world.backend.default_whoami = lambda h: whoami_doc(h, me="someoneelse", me_matches_login=False)
    code, doc, _ = world.validate("--probe")
    assert code == 0, doc
    assert world.codes(doc).count("probe_me_mismatch") == 50
    assert doc["probe"]["complete"] is False


def test_hosts_past_the_cap_are_unvisited_and_never_all_hosts_failed(world: World) -> None:
    world.write_config(hosts_config(52))
    world.backend.default_whoami = lambda h: (
        lambda c: result(c.argv, returncode=12, stdout=json.dumps(error_doc("network_error")))
    )
    code, doc, _ = world.validate("--probe")
    assert code == 0, doc
    assert len(doc["probe"]["hosts"]) == 50 and doc["probe"]["complete"] is False
    truncated = [f for f in doc["notes"] if f["code"] == "output_truncated"]
    assert [f["key"] for f in truncated] == ["hosts"]
    whoamis = [a for a in world.backend.argvs() if a[1:3] == ("--json", "whoami")]
    assert len(whoamis) == 50
    assert_valid(doc, "cli/validate")


def test_the_tools_array_lists_the_five_siblings_in_order(world: World) -> None:
    code, doc, _ = world.validate()
    assert [t["name"] for t in doc["tools"]] == list(readiness.TOOLS)


def test_the_whoami_answers_validate_against_the_pinned_schema(world: World) -> None:
    for doc in (
        whoami_doc("h0.example.com"),
        whoami_doc("h0.example.com", token_source="none", login=None, id=None, me=None),
    ):
        pinned_schemas.assert_valid(doc, "forgectl", "cli/whoami")
    assert set(whoami_entry("x")) == {
        "host", "backend", "login", "id", "me", "me_matches_login", "token_source", "scopes",
    }  # fmt: skip


# --- bounds, secrets, internal errors ----------------------------------------------------


def test_the_warning_list_holds_100_entries_and_one_output_truncated(world: World) -> None:
    repos = "".join(
        f"  git.example.com/org/r{i}:\n    auto_approve: {{enabled: true}}\n" for i in range(130)
    )
    world.write_config(f"hosts: [git.example.com]\nauto_post: {{enabled: true}}\nrepos:\n{repos}")
    code, doc, _ = world.validate()
    assert code == 0, doc
    warnings = doc["warnings"]
    assert len(warnings) == 101 and warnings[-1]["code"] == "output_truncated"
    assert warnings[-1]["key"] == "warnings"
    assert all(f["code"] != "output_truncated" for f in warnings[:-1])
    assert_valid(doc, "cli/validate")


def test_findings_cut_notes_the_same_way() -> None:
    findings = readiness.Findings()
    for i in range(250):
        findings.note("daily_limit_off", f"k{i}")
    assert len(findings.notes) == 101
    assert findings.notes[-1].code == "output_truncated" and findings.notes[-1].key == "notes"
    assert findings.warnings == []


def test_every_code_has_fixed_text_within_the_bounds() -> None:
    for text in (*readiness._WARNING_TEXT.values(), *readiness._NOTE_TEXT.values()):
        assert 0 < len(text) <= readiness.MAX_MESSAGE
    assert set(readiness._WARNING_TEXT) == set(readiness.WARNING_CODES)
    assert set(readiness._NOTE_TEXT) == set(readiness.NOTE_CODES)


def test_no_config_value_hook_crontab_line_or_sibling_output_is_printed(world: World) -> None:
    secret = "SENTINEL" + "VALUE"
    env = world.tmp / f"{secret}-env"
    env.write_text("x", encoding="utf-8")
    env.chmod(0o644)
    world.write_config(
        f"hosts: [git.example.com]\nme: {{name: {secret}me}}\njobs: {{queue: {secret}q}}\n"
        f"cron: {{env_file: '{env}'}}\nreview: {{skill: {secret}skill}}\n"
        f"hooks:\n  post-draft:\n    - cmd: 'crontab {secret}'\n"
        f"    - cmd: 'notthere{secret}'\n"
    )
    world.crontab.text = f"# {secret}\n0 * * * * {secret}\n"
    world.backend.version["forgectl"] = lambda c: result(
        c.argv, stdout=f"forgectl 0.57.0\n{secret}"
    )
    code, out, _ = world.validate()
    assert code == 12 and secret not in json.dumps(out)
    world.backend.version["forgectl"] = "forgectl 0.57.0\n"
    world.backend.whoami["git.example.com"] = whoami_doc(
        "git.example.com", login=f"{secret}login", me=f"{secret}login"
    )
    for json_mode in (True, False):
        code, out, err = world.run("validate", "--probe", "--verbose", json_out=json_mode)
        assert code == 0
        assert secret not in (json.dumps(out) if json_mode else out) and secret not in err


def test_an_unexpected_exception_exits_1_and_writes_no_log_record(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_store()
    log_file = state_root() / "log.jsonl"
    assert not log_file.exists()

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("SENTINELBOOM")

    monkeypatch.setattr(readiness, "read_store", boom)
    code, doc, _ = world.validate()
    assert code == 1 and doc["error"]["code"] == "internal"
    assert "SENTINELBOOM" not in json.dumps(doc)
    assert not log_file.exists() and not (state_root() / "audit.jsonl").exists()


def test_other_commands_still_write_the_internal_error_record(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from review_watch import cli

    make_store()

    def boom(ctx: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setitem(cli.HANDLERS, "status", boom)
    code, doc, _ = world.run("status")
    assert code == 1 and (state_root() / "log.jsonl").exists()


def test_the_readiness_code_never_reaches_a_write_or_a_hook_runner() -> None:
    source = Path(readiness.__file__).read_text(encoding="utf-8")
    tree_ = ast.parse(source)
    names = {n.attr for n in ast.walk(tree_) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree_) if isinstance(n, ast.Name)}
    for banned in ("crontab_write", "run_hook", "OutboxDeliverer", "subprocess", "write_table"):
        assert banned not in names, banned
    imported = {
        a.name
        for n in ast.walk(tree_)
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in n.names
    } | {n.module for n in ast.walk(tree_) if isinstance(n, ast.ImportFrom) and n.module}
    assert "hooks" not in imported and "subprocess" not in imported
