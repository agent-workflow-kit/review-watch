"""audit.jsonl writer: attempted/outcome pairs (issue #9)."""

from __future__ import annotations

import inspect
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import audit as au
from review_watch import log as lg
from review_watch.store import StateUnsafe
from tests.schema_helpers import errors, load_schema
from tests.test_log import child_env

PR = "github.com/acme/widgets#12"
ACTOR = "human:alice"
SHA = "a" * 40
H64 = "b" * 64
ROUND = "rw-abcdefgh#1"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "review-watch"


@pytest.fixture
def audit(root: Path) -> au.AuditWriter:
    return au.AuditWriter(root)


def records(root: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (root / "audit.jsonl").read_bytes().splitlines()]


def begin(audit: au.AuditWriter, **over: Any) -> au.Attempt:
    args: dict[str, Any] = {
        "action": "accept",
        "actor": ACTOR,
        "target": PR,
        "decision_id": "d-1",
        "inputs": {"head_sha": SHA, "config_sha256": H64, "round": ROUND, "stdin_tty": True},
    }
    args.update(over)
    return audit.attempt(**args)


def test_pair_shares_attempt_id_and_validates(root: Path, audit: au.AuditWriter) -> None:
    attempt = begin(audit)
    attempt.finish({"status": "ok", "exit_code": 0, "review_id": "R-1"})
    first, second = records(root)
    assert first["phase"] == "attempted" and first["result"] is None
    assert second["phase"] == "outcome" and second["result"]["status"] == "ok"
    assert first["attempt_id"] == second["attempt_id"] == attempt.attempt_id
    for key in ("actor", "target", "action", "decision_id", "inputs"):
        assert first[key] == second[key]
    assert second["ts"] >= first["ts"]
    assert errors(first, "audit") == [] and errors(second, "audit") == []


def test_attempted_is_on_disk_before_finish(root: Path, audit: au.AuditWriter) -> None:
    begin(audit)
    (only,) = records(root)
    assert only["phase"] == "attempted"


def test_outcome_ts_never_precedes_attempted_even_if_clock_steps_back(root: Path) -> None:
    stamps = iter(["2026-01-02T00:00:00.000000Z", "2026-01-01T00:00:00.000000Z"])
    writer = au.AuditWriter(root, clock=lambda: next(stamps))
    begin(writer).finish({"status": "ok"})
    first, second = records(root)
    assert second["ts"] >= first["ts"]


@pytest.mark.parametrize(
    "action", ["accept", "auto_post", "reject", "rerun", "resume", "gate_outcome"]
)
def test_every_action(root: Path, audit: au.AuditWriter, action: str) -> None:
    begin(audit, action=action).finish({"status": "noop"})
    assert all(errors(r, "audit") == [] for r in records(root))


def test_decision_id_forms(root: Path, audit: au.AuditWriter) -> None:
    begin(audit, decision_id=None).finish({"status": "ok"})
    begin(audit, decision_id=["d-1", "d-2"]).finish({"status": "ok"})
    assert all(errors(r, "audit") == [] for r in records(root))


def test_result_fields_round_trip(root: Path, audit: au.AuditWriter) -> None:
    result = {
        "status": "failed",
        "exit_code": 12,
        "reason": "lower_failed",
        "review_id": None,
        "already_posted": False,
        "plan_sha256": H64,
        "run_canceled": False,
        "job_resolved": True,
        "outcome": None,
        "lower_code": "lower_failed",
        "lower_reason": "rate_limited",
    }
    begin(audit).finish(result)
    assert errors(records(root)[1], "audit") == []
    assert records(root)[1]["result"] == result


def test_finish_twice_is_refused(root: Path, audit: au.AuditWriter) -> None:
    attempt = begin(audit)
    attempt.finish({"status": "ok"})
    with pytest.raises(lg.LogInternalError):
        attempt.finish({"status": "ok"})
    assert len(records(root)) == 2


def test_failed_attempted_write_leaves_no_attempt(
    root: Path, audit: au.AuditWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(fd: int, data: Any) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "write", fail)
    with pytest.raises(lg.LogIOError):
        begin(audit)


@pytest.mark.parametrize(
    "over",
    [
        {"action": "delete"},
        {"actor": "root"},
        {"actor": "human:" + "x" * 80},
        {"target": "not a pr"},
        {"target": "github.com/a/b#0"},
        {"decision_id": "has space"},
        {"decision_id": []},
        {"decision_id": 5},
        {"inputs": {"head_sha": "short"}},
        {"inputs": {"surprise": 1}},
        {"inputs": {"draft_sha256": "z" * 64}},
        {"inputs": {"round": "bad"}},
        {"inputs": {"actor_source": "nope"}},
        {"inputs": {"stdin_tty": "yes"}},
        {"inputs": "x"},
    ],
)
def test_invalid_attempt_is_refused_and_nothing_written(
    root: Path, audit: au.AuditWriter, over: dict[str, Any]
) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        begin(audit, **over)
    assert not (root / "audit.jsonl").exists() or (root / "audit.jsonl").read_bytes() == b""


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"status": "maybe"}, {"status": "failed"}),
        ({}, {"status": "failed"}),
        (None, {"status": "failed"}),
        ("not an object", {"status": "failed"}),
        ({"status": ["ok"]}, {"status": "failed"}),
        ({"status": "ok", "extra": 1}, {"status": "ok"}),
        ({"status": "ok", "exit_code": "0"}, {"status": "ok", "exit_code": None}),
        ({"status": "ok", "exit_code": 2**80}, {"status": "ok", "exit_code": None}),
        ({"status": "ok", "exit_code": True}, {"status": "ok", "exit_code": None}),
        (
            {"status": "ok", "reason": "free text from a host"},
            {"status": "ok", "reason": None},
        ),
        ({"status": "ok", "reason": ["x"]}, {"status": "ok", "reason": None}),
        ({"status": "ok", "reason": {"a": 1}}, {"status": "ok", "reason": None}),
        ({"status": "ok", "reason": 7}, {"status": "ok", "reason": None}),
        ({"status": "ok", "reason": "log_io"}, {"status": "ok", "reason": "log_io"}),
        ({"status": "ok", "lower_code": "Not-Valid"}, {"status": "ok", "lower_code": None}),
        ({"status": "ok", "lower_reason": "x" * 70}, {"status": "ok", "lower_reason": None}),
        ({"status": "ok", "plan_sha256": "nope"}, {"status": "ok", "plan_sha256": None}),
        ({"status": "ok", "already_posted": "no"}, {"status": "ok", "already_posted": None}),
        ({"status": "ok", "review_id": "has space"}, {"status": "ok", "review_id": None}),
        ({"status": "ok", "review_id": "x\n" + "y" * 500}, {"status": "ok", "review_id": None}),
        ({"status": "ok", "outcome": "unlisted"}, {"status": "ok", "outcome": None}),
        ({"status": "ok", "run_canceled": "yes"}, {"status": "ok"}),
        ({"status": "ok", "job_resolved": None}, {"status": "ok"}),
        (
            {"status": "ok", "exit_code": 3, "reason": "bogus"},
            {"status": "ok", "exit_code": 3, "reason": None},
        ),
    ],
)
def test_finish_is_total_each_bad_field_is_coerced_on_its_own(
    root: Path, audit: au.AuditWriter, result: Any, expected: dict[str, Any]
) -> None:
    attempt = begin(audit)
    record = attempt.finish(result)
    assert record["result"] == expected
    assert records(root)[1]["result"] == expected
    assert errors(records(root)[1], "audit") == []


def test_listed_reason_is_kept_and_unlisted_reason_is_coerced_in_an_outcome(
    root: Path, audit: au.AuditWriter
) -> None:
    kept = begin(audit).finish({"status": "failed", "reason": "store_busy"})
    assert kept["result"]["reason"] == "store_busy"
    coerced = begin(audit).finish({"status": "failed", "reason": "made_up"})
    assert coerced["result"]["reason"] is None
    outcomes = [r for r in records(root) if r["phase"] == "outcome"]
    assert [r["result"]["reason"] for r in outcomes] == ["store_busy", None]
    assert all(errors(r, "audit") == [] for r in outcomes)


def test_finish_with_unhashable_values_never_raises_a_type_error(
    root: Path, audit: au.AuditWriter
) -> None:
    result = {"status": {}, "reason": [], "outcome": {}, "exit_code": [], "lower_code": {}}
    begin(audit).finish(result)
    assert errors(records(root)[1], "audit") == []


def test_finish_survives_an_unusable_clock(root: Path) -> None:
    stamps = iter(["2026-01-02T00:00:00.000000Z", "garbage"])
    writer = au.AuditWriter(root, clock=lambda: next(stamps))
    begin(writer).finish({"status": "ok"})
    first, second = records(root)
    assert second["ts"] == first["ts"]


def test_a_real_write_failure_in_finish_raises_and_leaves_the_attempt_open(
    root: Path, audit: au.AuditWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = begin(audit)

    def fail(fd: int, data: Any) -> int:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "write", fail)
    with pytest.raises(lg.LogIOError):
        attempt.finish({"status": "ok"})
    monkeypatch.undo()
    attempt.finish({"status": "ok"})  # the retry can still close the pair
    assert [r["phase"] for r in records(root)] == ["attempted", "outcome"]


def test_generated_attempt_ids_are_valid_and_unique(audit: au.AuditWriter) -> None:
    ids = {au.new_attempt_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(re.fullmatch(r"[A-Za-z0-9._-]{8,64}", i) for i in ids)


def test_attempt_takes_no_caller_supplied_id() -> None:
    assert "attempt_id" not in inspect.signature(au.AuditWriter.attempt).parameters
    with pytest.raises(TypeError):
        au.AuditWriter().attempt(
            action="accept",
            actor=ACTOR,
            target=PR,
            decision_id=None,
            inputs={},
            attempt_id="x",  # pyright: ignore[reportCallIssue]
        )


def test_an_injected_id_factory_supplies_ids(root: Path) -> None:
    ids = iter(["retry-0001.a", "retry-0002.b"])
    writer = au.AuditWriter(root, id_factory=lambda: next(ids))
    assert begin(writer).attempt_id == "retry-0001.a"
    assert begin(writer).attempt_id == "retry-0002.b"


def test_a_bad_injected_id_is_refused(root: Path) -> None:
    writer = au.AuditWriter(root, id_factory=lambda: "short")
    with pytest.raises(lg.LogRecordInvalid):
        begin(writer)
    assert not (root / "audit.jsonl").exists()


def test_attempt_cannot_be_built_directly() -> None:
    with pytest.raises(TypeError):
        au.Attempt()  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        au.Attempt(object(), {"attempt_id": "x" * 8}, "ts", lambda body: body)  # type: ignore[arg-type]


def test_tables_equal_the_schema() -> None:
    schema = load_schema("audit")
    props = schema["properties"]
    assert set(au.ACTIONS) == set(props["action"]["enum"])
    assert set(au.INPUT_FIELDS) == set(props["inputs"]["properties"])
    assert set(au.RESULT_FIELDS) == set(props["result"]["oneOf"][0]["properties"])
    assert set(au.STATUSES) == set(props["result"]["oneOf"][0]["properties"]["status"]["enum"])
    defs = load_schema("defs")["$defs"]
    assert au.REASONS == set(defs["error_reason"]["enum"])
    assert au.OUTCOMES == set(defs["outcome"]["enum"])


def test_files_are_private_and_loose_mode_tightened(root: Path, audit: au.AuditWriter) -> None:
    begin(audit)
    assert stat.S_IMODE((root / "audit.jsonl").stat().st_mode) == 0o600
    (root / "audit.jsonl").chmod(0o644)
    begin(audit)
    assert stat.S_IMODE((root / "audit.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_symlinked_audit_is_refused(root: Path, audit: au.AuditWriter, tmp_path: Path) -> None:
    begin(audit)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (root / "audit.jsonl").unlink()
    (root / "audit.jsonl").symlink_to(victim)
    with pytest.raises(StateUnsafe):
        begin(audit)
    assert victim.read_text() == "keep"


def test_every_append_is_fsynced(
    root: Path, audit: au.AuditWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    attempt = begin(audit)
    n_after_attempted = len(calls)
    attempt.finish({"status": "ok"})
    assert n_after_attempted >= 1 and len(calls) > n_after_attempted


def test_audit_does_not_wait_for_the_log_lock(root: Path, audit: au.AuditWriter) -> None:
    begin(audit)
    start = time.monotonic()
    with lg.log_lock(root):  # a long prune of log.jsonl
        begin(audit).finish({"status": "ok"})
    assert time.monotonic() - start < 2
    assert len(records(root)) == 3


def test_torn_tail_does_not_swallow_the_next_record(root: Path, audit: au.AuditWriter) -> None:
    begin(audit)
    with open(root / "audit.jsonl", "ab") as handle:
        handle.write(b'{"ts":"2026-01')
    begin(audit)
    result = au.read_audit(root)
    assert len(result.records) == 2 and result.skipped == 1


def test_read_audit_bound_and_default() -> None:
    assert au.MAX_READ_BYTES == 64 * 1024 * 1024 == lg.MAX_READ_BYTES


def test_read_audit_returns_the_tail(root: Path, audit: au.AuditWriter) -> None:
    ids = [begin(audit).attempt_id for _ in range(20)]
    size = (root / "audit.jsonl").stat().st_size
    result = au.read_audit(root, max_bytes=size // 4)
    assert result.truncated
    assert [r["attempt_id"] for r in result.records] == ids[-len(result.records) :]
    assert 0 < len(result.records) < 20


def test_there_is_no_way_to_prune_audit() -> None:
    public = {n for n in dir(au) if not n.startswith("_")}
    assert not {n for n in public if re.search(r"prune|rewrite|truncate|delete|remove", n)}


APPENDER = """
import sys
from review_watch import audit
w = audit.AuditWriter(sys.argv[1])
for i in range(int(sys.argv[3])):
    a = w.attempt(action="accept", actor="human:p" + sys.argv[2], target="github.com/a/b#1",
                  decision_id=None, inputs={"round": "rw-abcdefgh#1"})
    a.finish({"status": "ok", "exit_code": 0})
"""


def test_concurrent_processes_never_tear_or_lose_a_pair(root: Path, tmp_path: Path) -> None:
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", APPENDER, str(root), str(n), "40"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=child_env(tmp_path),
        )
        for n in range(5)
    ]
    for proc in procs:
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err.decode()
    result = au.read_audit(root)
    assert result.skipped == 0 and len(result.records) == 5 * 40 * 2
    groups: dict[str, list[str]] = {}
    for record in result.records:
        groups.setdefault(record["attempt_id"], []).append(record["phase"])
    assert len(groups) == 200
    assert all(phases == ["attempted", "outcome"] for phases in groups.values())
