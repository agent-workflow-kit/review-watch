"""``review-watch nudge`` (#41, D-28): one coalesced request row, no network, no lease, no stdin,
no hook; never creates or migrates the store. Includes the acceptance test that runs it the way
pr-watch runs a hook, with pr-watch's pinned ``on-pushed`` payload on stdin."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from review_watch import cli, gateway, poll, pollstate
from review_watch import store as st
from review_watch.store import Store
from tests.fakegateway import FakeGateway
from tests.pinned_schemas import PINNED
from tests.pinned_schemas import assert_valid as assert_pinned
from tests.schema_helpers import assert_valid
from tests.test_store import extra_migration

PIN_DIR = PINNED / "pr-watch"
PIN = json.loads((PIN_DIR / "PIN.json").read_text(encoding="utf-8"))
REPO_ROOT = Path(__file__).resolve().parent.parent
HOST = "git.example.com"


@pytest.fixture
def config(isolated_home: Path) -> Path:
    """The default config, where a hook's ``nudge`` finds it (no ``--config``)."""
    d = isolated_home / ".config" / "review-watch"
    d.mkdir(mode=0o700, exist_ok=True)
    d.chmod(0o700)
    path = d / "config.yaml"
    path.write_text(f"hosts: [{HOST}]\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def state_root() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "review-watch"


def make_store() -> None:
    with Store.open():
        pass


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def row() -> dict[str, int] | None:
    with Store.open(readonly=True) as store:
        found = store.conn.execute("SELECT value FROM meta WHERE key = 'poll_nudge'").fetchone()
    return None if found is None else json.loads(found[0])


# --- the pin -----------------------------------------------------------------------------------


def test_every_pinned_file_is_listed_and_unmodified() -> None:
    on_disk = {
        p.relative_to(PIN_DIR).as_posix() for p in PIN_DIR.rglob("*.json") if p.name != "PIN.json"
    }
    assert on_disk == set(PIN["files"])
    for rel, entry in PIN["files"].items():
        digest = hashlib.sha256((PIN_DIR / rel).read_bytes()).hexdigest()
        assert digest == entry["sha256"], f"{rel} differs from the pin; re-copy it from the tag"
    readme = (PIN_DIR / "README.md").read_text(encoding="utf-8")
    assert f"`{PIN['tag']}`" in readme and PIN["commit"] in readme


def _sibling() -> Path | None:
    for text in (
        os.environ.get("PR_WATCH_REPO"),
        str(REPO_ROOT.parent / "pr-watch"),
        str(REPO_ROOT.parent.parent / "pr-watch"),
    ):
        if text and (Path(text) / ".git").exists():
            return Path(text)
    return None


def test_pinned_copies_equal_the_sibling_at_the_pinned_tag() -> None:
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no pr-watch checkout reachable (set PR_WATCH_REPO)")
    tag = PIN["tag"]
    probe = gateway.run(["git", "-C", str(sibling), "rev-parse", f"{tag}^{{commit}}"], timeout=30)
    if not probe.ok:
        pytest.skip(f"the sibling checkout has no tag {tag} (git fetch --tags)")
    assert probe.stdout.strip() == PIN["commit"], "the tag moved: the pin names another commit"
    for rel, entry in PIN["files"].items():
        shown = gateway.run(
            ["git", "-C", str(sibling), "show", f"{tag}:{entry['source']}"],
            timeout=30,
            max_stdout=8_000_000,
        )
        assert shown.ok, f"{entry['source']} missing at {tag}"
        assert shown.stdout.encode("utf-8", "surrogateescape") == (PIN_DIR / rel).read_bytes(), (
            f"{rel} drifted from pr-watch {tag}"
        )


def test_the_golden_payload_is_valid_against_the_pinned_schema() -> None:
    payload = json.loads((PIN_DIR / "golden" / "on-pushed.json").read_text(encoding="utf-8"))
    assert_pinned(payload, "pr-watch", "hooks/on-pushed")


# --- in process --------------------------------------------------------------------------------


def test_nudge_records_one_request_and_validates(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_store()
    code, out, _ = run(capsys, "nudge", "--json")
    doc = json.loads(out)
    assert code == 0
    assert_valid(doc, "cli/nudge")
    assert doc["requests"] == 1 and doc["requested_at"] == doc["pending_since"]
    assert row() is not None and row()["count"] == 1  # type: ignore[index]


def test_a_second_nudge_coalesces(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_store()
    run(capsys, "nudge")
    code, out, _ = run(capsys, "nudge", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["requests"] == 2
    assert_valid(doc, "cli/nudge")
    stored = row()
    assert stored is not None and (stored["count"], stored["seq"]) == (2, 2)


def test_quiet_prints_nothing_and_human_prints_one_line(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_store()
    assert run(capsys, "nudge", "--quiet") == (0, "", "")
    code, out, err = run(capsys, "nudge")
    assert code == 0 and err == "" and out == "early poll requested (2 pending)\n"


def test_a_missing_store_is_exit_10_and_creates_nothing(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "nudge", "--json")
    doc = json.loads(out)
    assert code == 10 and doc["error"]["reason"] == "store_missing"
    assert_valid(doc, "cli/error")
    assert not state_root().exists()


def test_a_missing_state_db_in_an_existing_dir_creates_no_file(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root().mkdir(parents=True, mode=0o700)
    code, out, _ = run(capsys, "nudge", "--json")
    assert code == 10 and json.loads(out)["error"]["reason"] == "store_missing"
    assert list(state_root().iterdir()) == []


def test_an_older_store_is_exit_12_and_is_not_migrated(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_store()
    new = extra_migration("CREATE TABLE extra (a TEXT)")
    monkeypatch.setattr(st, "MIGRATIONS", (*st.MIGRATIONS, new))
    code, out, _ = run(capsys, "nudge", "--json")
    assert code == 12 and json.loads(out)["error"]["reason"] == "store_outdated"
    con = sqlite3.connect(state_root() / "state.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == new.version - 1
    assert con.execute("SELECT count(*) FROM meta WHERE key = 'poll_nudge'").fetchone()[0] == 0
    con.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_an_unwritable_store_is_refused_then_works_after_chmod(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_store()
    db = state_root() / "state.db"
    for sidecar in ("state.db-wal", "state.db-shm"):
        (state_root() / sidecar).unlink(missing_ok=True)
    db.chmod(0o400)
    try:
        code, out, _ = run(capsys, "nudge", "--json")
        assert code == 12 and json.loads(out)["error"]["reason"] == "store_read_only"
        assert not (state_root() / "state.db-wal").exists()
        assert not (state_root() / "state.db-shm").exists()
    finally:
        db.chmod(0o600)
    assert run(capsys, "nudge", "--json")[0] == 0


def test_a_negative_clock_still_writes_a_readable_row(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_store()
    real_clocks = poll.Clocks
    monkeypatch.setattr(poll, "Clocks", lambda: real_clocks(epoch=lambda: -5.0))
    code, out, _ = run(capsys, "nudge", "--json")
    assert code == 0 and json.loads(out)["requests"] == 1
    stored = row()
    assert stored is not None and (stored["since"], stored["last"]) == (0, 0)
    with Store.open(readonly=True) as store:
        assert pollstate.load_nudge(store.conn) is not None


def test_nudge_time_comes_from_the_injected_clock(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_store()
    real_clocks = poll.Clocks
    monkeypatch.setattr(poll, "Clocks", lambda: real_clocks(epoch=lambda: 1_700_000_000.9))
    run(capsys, "nudge")
    stored = row()
    assert stored is not None and stored["last"] == 1_700_000_000


def test_a_busy_store_is_exit_12_store_busy(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_store()
    real = Store.open

    def short(cls: Any, root: Any = None, **kw: Any) -> Store:
        return real(root, busy_timeout_ms=100, **kw)

    monkeypatch.setattr(Store, "open", classmethod(short))
    holder = sqlite3.connect(state_root() / "state.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        code, out, _ = run(capsys, "nudge", "--json")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert code == 12 and json.loads(out)["error"]["reason"] == "store_busy"
    assert row() is None


def test_a_broken_config_is_exit_2(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_store()
    config.write_text("hosts: 5\n", encoding="utf-8")
    code, out, _ = run(capsys, "nudge", "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "config_invalid"
    assert row() is None


def test_hook_is_refused_and_nothing_is_recorded(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_store()
    code, out, _ = run(capsys, "nudge", "--hook", "post-draft=true", "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "usage"
    assert row() is None


@pytest.mark.parametrize("extra", [["--dry-run"], ["extra"], ["--repo", "x"], ["--yes"]])
def test_nothing_but_the_global_flags_is_taken(
    config: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    make_store()
    code, out, _ = run(capsys, "nudge", *extra, "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "usage"
    assert row() is None


def test_actor_and_decision_id_are_accepted_and_ignored(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_store()
    code, out, _ = run(
        capsys, "nudge", "--actor", "auto:hook", "--decision-id", "d1", "--decision-id", "d2",
        "--json",
    )  # fmt: skip
    assert code == 0 and json.loads(out)["requests"] == 1
    stored = row()
    assert stored is not None and set(stored) == {"since", "last", "count", "seq"}


def test_nudge_makes_no_gateway_call_and_leaves_no_other_trace(
    config: Path, capsys: pytest.CaptureFixture[str], fake_gateway: FakeGateway
) -> None:
    make_store()
    before = sorted(p.name for p in state_root().iterdir())
    assert run(capsys, "nudge", "--quiet")[0] == 0
    assert fake_gateway.calls == []
    new = {p.name for p in state_root().iterdir()} - set(before)
    assert new <= {"state.db-wal", "state.db-shm"}  # no log, no audit, no lease file
    assert not (state_root() / "log.jsonl").exists()
    assert not (state_root() / "audit.jsonl").exists()
    with Store.open(readonly=True) as store:
        assert store.conn.execute("SELECT count(*) FROM leases").fetchone()[0] == 0
        assert store.conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


class _NoStdin(io.StringIO):
    def read(self, *a: Any, **k: Any) -> str:
        raise AssertionError("nudge must never read stdin")

    readline = readlines = __iter__ = read  # type: ignore[assignment]


def test_stdin_is_never_read(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_store()
    monkeypatch.setattr(sys, "stdin", _NoStdin())
    assert run(capsys, "nudge", "--quiet")[0] == 0
    assert row() is not None


def test_fifty_runs_leave_one_row_with_count_fifty(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_store()
    payload = (PIN_DIR / "golden" / "on-pushed.json").read_text(encoding="utf-8")
    for _ in range(50):
        monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
        assert run(capsys, "nudge", "--quiet")[0] == 0
    stored = row()
    assert stored is not None and (stored["count"], stored["seq"]) == (50, 50)
    assert stored["since"] <= stored["last"]


# --- real processes ------------------------------------------------------------------------------


def hook_env() -> dict[str, str]:
    """pr-watch's clean hook environment: PATH, HOME, LANG, TERM and the absolute XDG_* only; no
    token variable."""
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"], "LANG": "C.UTF-8", "TERM": "dumb"}
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        if os.environ.get(name, "").startswith("/"):
            env[name] = os.environ[name]
    return env


def nudge_command_line() -> str:
    return f"{shlex.quote(sys.executable)} -I -m review_watch nudge --quiet"


def run_as_a_hook(payload: bytes, *, timeout: float = 30) -> subprocess.CompletedProcess[bytes]:
    """``sh -c`` in its own session, the payload on a stdin pipe, stdout and stderr to a file
    (pr-watch discards them), a clean environment and pr-watch's default 30 s timeout."""
    with open(os.devnull, "wb") as sink:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", nudge_command_line()],
            stdin=subprocess.PIPE,
            stdout=sink,
            stderr=sink,
            env=hook_env(),
            start_new_session=True,
            cwd="/",
        )
        try:
            proc.communicate(input=payload, timeout=timeout)  # a closed pipe is not an error
        except subprocess.TimeoutExpired:
            proc.kill()  # exactly the PID this test started
            proc.communicate()
            raise
    return subprocess.CompletedProcess(proc.args, proc.returncode)


def test_acceptance_run_as_pr_watch_runs_a_hook(config: Path) -> None:
    make_store()
    payload = (PIN_DIR / "golden" / "on-pushed.json").read_bytes()
    assert_pinned(json.loads(payload), "pr-watch", "hooks/on-pushed")
    assert "GH_TOKEN" not in hook_env() and "GITHUB_TOKEN" not in hook_env()
    done = run_as_a_hook(payload)
    assert done.returncode == 0
    stored = row()
    assert stored is not None and stored["count"] == 1
    # nothing of the payload is in the store
    with Store.open(readonly=True) as store:
        dump = " ".join(str(r) for r in store.conn.iterdump())
    assert "ev-aaaaaaaaaaab" not in dump and "example.net" not in dump


def test_a_one_mebibyte_payload_changes_nothing(config: Path) -> None:
    make_store()
    done = run_as_a_hook(b"{" + b'"x":"' + b"a" * (1 << 20) + b'"}')
    assert done.returncode == 0
    stored = row()
    assert stored is not None and stored["count"] == 1


def test_a_hook_that_cannot_find_the_store_fails_visibly(isolated_home: Path, config: Path) -> None:
    # XDG_STATE_HOME differs from the cron block's: nothing exists there, so nudge must not fill it
    make_store()
    other = isolated_home / "other-state"
    other.mkdir()
    env = hook_env() | {"XDG_STATE_HOME": str(other)}
    done = subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", nudge_command_line()],
        input=b"{}",
        env=env,
        cwd="/",
        timeout=30,
        capture_output=True,
    )
    assert done.returncode == 10
    assert list(other.iterdir()) == []
    assert row() is None


def test_fifty_parallel_processes_lose_no_write(config: Path) -> None:
    make_store()
    argv = [sys.executable, "-I", "-m", "review_watch", "nudge", "--quiet"]
    procs: list[subprocess.Popen[bytes]] = []
    try:
        with open(os.devnull, "wb") as sink:
            for _ in range(50):
                procs.append(
                    subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=sink,
                        stderr=sink,
                        env=hook_env(),
                        cwd="/",
                    )
                )
            codes = [p.wait(timeout=240) for p in procs]
    finally:
        for p in procs:  # exactly the PIDs launched above
            if p.poll() is None:
                p.kill()
                p.wait()
    assert set(codes) <= {0, 12}  # 12 is store_busy past the 5 s timeout: nothing recorded
    successes = codes.count(0)
    assert successes > 0
    stored = row()
    assert stored is not None
    assert (stored["count"], stored["seq"]) == (successes, successes)  # no lost write
    assert re.fullmatch(r"[0-9]+", str(stored["since"])) and stored["since"] <= stored["last"]
