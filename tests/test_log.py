"""log.jsonl writer and the shared append/lock/read machinery (issue #9)."""

from __future__ import annotations

import errno
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import log as lg
from review_watch.store import StateUnsafe, StoreError
from tests.schema_helpers import errors, load_schema

ITEM = "rw-abcdefgh"
ROUND = f"{ITEM}#1"
PR = "github.com/acme/widgets#12"
T0 = "2026-01-02T03:04:05.000006Z"
SRC = Path(__file__).resolve().parent.parent / "src"

# One valid example per event (also the golden records of the log schema).
EXAMPLES: dict[str, dict[str, Any]] = {
    "poll_cycle": {
        "started_at": T0,
        "finished_at": T0,
        "discovered": 3,
        "new_items": 1,
        "already_running": False,
    },
    "item_state": {"item": ITEM, "pr": PR, "from": "open", "to": "skipped", "reason": "draft"},
    "round_state": {
        "round": ROUND,
        "from": "queued",
        "to": "running",
        "reason": "started",
        "tier": 1,
    },
    "round_not_created": {"item": ITEM, "pr": PR, "reason": "round_limit"},
    "gate_call": {"round": ROUND, "policy": "auto_post", "exit_code": 0, "duration_ms": 12},
    "hook_result": {"hook": "post-draft", "exit_code": 0, "timed_out": False, "round": ROUND},
    "finalize": {"round": ROUND, "step": "drafted", "run_id": "rr-abcdefgh", "attempt": 1},
    "host_failed": {"host": "github.com", "code": "unreachable", "consecutive_failures": 2},
    "gate_outcome": {"round": ROUND, "decision_id": "d-1", "outcome": "agree"},
    "revert_watch": {
        "item": ITEM,
        "pr": PR,
        "from": None,
        "to": "watching",
        "reason": "merged",
        "checks": 1,
    },
    "item_renamed": {"item": ITEM, "pr": PR, "repo": "acme/widgets", "previous_repo": "acme/old"},
    "approval_state": {
        "item": ITEM,
        "round": ROUND,
        "pr": PR,
        "from": None,
        "to": "approving",
        "reason": "call_started",
        "uncertain": False,
    },
    "warning": {"code": "previous_unavailable", "round": ROUND},
    "internal_error": {"location": "cli.py:610 in _fail_with"},
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "review-watch"


@pytest.fixture
def writer(root: Path) -> lg.LogWriter:
    return lg.LogWriter(root)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def lines(root: Path, name: str = "log.jsonl") -> list[bytes]:
    return (root / name).read_bytes().splitlines(keepends=True)


# --- records ------------------------------------------------------------------------------


@pytest.mark.parametrize("event", sorted(EXAMPLES))
def test_every_event_example_writes_a_schema_valid_record(
    root: Path, writer: lg.LogWriter, event: str
) -> None:
    writer.write(event, "info", **EXAMPLES[event])
    (line,) = lines(root)
    assert line.endswith(b"\n")
    record = json.loads(line)
    assert errors(record, "log") == []
    assert record["event"] == event


@pytest.mark.parametrize("reason", ["round_limit", "hook_veto", "author_rule"])
def test_round_not_created_takes_each_reason(root: Path, writer: lg.LogWriter, reason: str) -> None:
    writer.write("round_not_created", "info", item=ITEM, pr=PR, reason=reason)
    assert errors(json.loads(lines(root)[0]), "log") == []


def test_round_not_created_refuses_an_unknown_reason(writer: lg.LogWriter) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        writer.write("round_not_created", "info", item=ITEM, pr=PR, reason="author_ruleX")


def test_examples_cover_every_schema_event() -> None:
    schema_events = {m["properties"]["event"]["const"] for m in load_schema("log")["oneOf"]}
    assert set(EXAMPLES) == schema_events


def test_event_tables_equal_the_schema() -> None:
    for member in load_schema("log")["oneOf"]:
        event = member["properties"]["event"]["const"]
        fields = set(member["properties"]) - {"ts", "level", "event"}
        required = set(member["required"]) - {"ts", "level", "event"}
        assert set(lg.EVENT_FIELDS[event]) == fields, event
        assert set(lg.EVENT_REQUIRED[event]) == required, event
    assert set(lg.EVENT_FIELDS) == set(lg.EVENT_REQUIRED)
    levels = load_schema("log")["oneOf"][0]["properties"]["level"]["enum"]
    assert list(lg.LEVELS) == levels


def test_pr_pattern_equals_defs() -> None:
    assert lg.PR_RE.pattern == load_schema("defs")["$defs"]["pr"]["pattern"]


def test_record_is_ascii_one_line(root: Path, writer: lg.LogWriter) -> None:
    writer.write(
        "poll_cycle", "warn", **EXAMPLES["poll_cycle"], forgectl_version="caf\u00e9\u202e\n"
    )
    (line,) = lines(root)
    assert line.isascii() and line.count(b"\n") == 1
    record = json.loads(line)
    version = record["forgectl_version"]
    assert "\n" not in version and "\u202e" not in version
    assert "<U+202E>" in version and "<U+000A>" in version


@pytest.mark.parametrize(
    "call",
    [
        lambda w: w.write("nope", "info"),
        lambda w: w.write("warning", "loud", code="x"),
        lambda w: w.write("warning", "info"),  # missing code
        lambda w: w.write("warning", "info", code="x", extra=1),
        lambda w: w.write("warning", "info", code="x", ts=T0),
        lambda w: w.write("item_state", "info", **{**EXAMPLES["item_state"], "item": "../x"}),
        lambda w: w.write("warning", "info", code=object()),
        lambda w: w.write("warning", "info", code={"a": {"b": {"c": {"d": {"e": 1}}}}}),
        lambda w: w.write("poll_cycle", "info", **{**EXAMPLES["poll_cycle"], "discovered": 2**70}),
        lambda w: w.write("warning", "info", code=float("nan")),
    ],
)
def test_invalid_records_are_refused_and_nothing_is_written(
    root: Path, writer: lg.LogWriter, call: Any
) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        call(writer)
    assert not (root / "log.jsonl").exists() or (root / "log.jsonl").read_bytes() == b""


def test_oversize_record_is_refused_not_truncated(root: Path, writer: lg.LogWriter) -> None:
    host = {
        "host": "github.com",
        "listed": 1,
        "complete": True,
        "snapshots": 1,
        "snapshots_deferred": 0,
        "error": None,
    }
    big = {"hosts": [dict(host) for _ in range(800)]}
    with pytest.raises(lg.LogRecordTooLarge):
        writer.write("poll_cycle", "info", **EXAMPLES["poll_cycle"], **big)
    assert not (root / "log.jsonl").exists() or (root / "log.jsonl").read_bytes() == b""


def test_bad_injected_clock_is_refused(root: Path) -> None:
    w = lg.LogWriter(root, clock=lambda: "yesterday")
    with pytest.raises(lg.LogRecordInvalid):
        w.write("warning", "info", code="x")


def test_clock_going_backwards_never_reorders_the_file(root: Path) -> None:
    stamps = iter(["2026-01-02T03:04:05.000006Z", "2026-01-02T02:04:05.000006Z"])
    w = lg.LogWriter(root, clock=lambda: next(stamps))
    w.write("warning", "info", code="a")
    w.write("warning", "info", code="b")
    first, second = (json.loads(x)["ts"] for x in lines(root))
    assert second >= first


def test_timestamps_are_utc_microseconds(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", json.loads(lines(root)[0])["ts"])


def test_default_root_follows_xdg_state_home(isolated_home: Path) -> None:
    lg.LogWriter().write("warning", "info", code="a")
    assert (isolated_home / ".local/state/review-watch/log.jsonl").is_file()


# --- files and modes ----------------------------------------------------------------------


def test_files_and_dir_are_private(root: Path, writer: lg.LogWriter) -> None:
    old = os.umask(0)
    try:
        writer.write("warning", "info", code="a")
    finally:
        os.umask(old)
    assert mode(root) == 0o700
    assert mode(root / "log.jsonl") == 0o600
    assert mode(root / "log.lock") == 0o600
    assert (root / "log.lock").read_bytes() == b""


def test_loose_log_mode_is_tightened(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    (root / "log.jsonl").chmod(0o666)
    writer.write("warning", "info", code="b")
    assert mode(root / "log.jsonl") == 0o600


def test_symlinked_log_is_refused_and_target_untouched(
    root: Path, writer: lg.LogWriter, tmp_path: Path
) -> None:
    writer.write("warning", "info", code="a")
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (root / "log.jsonl").unlink()
    (root / "log.jsonl").symlink_to(victim)
    with pytest.raises(StateUnsafe):
        writer.write("warning", "info", code="b")
    assert victim.read_text() == "keep"


def test_symlinked_lock_is_refused(root: Path, writer: lg.LogWriter, tmp_path: Path) -> None:
    writer.write("warning", "info", code="a")
    (root / "log.lock").unlink()
    (root / "log.lock").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(StateUnsafe):
        writer.write("warning", "info", code="b")
    assert not (tmp_path / "elsewhere").exists()


def test_directory_in_place_of_log_is_refused(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    (root / "log.jsonl").unlink()
    (root / "log.jsonl").mkdir()
    with pytest.raises(StateUnsafe):
        writer.write("warning", "info", code="b")


def test_group_writable_root_is_refused(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    root.chmod(0o770)
    with pytest.raises(StateUnsafe):
        writer.write("warning", "info", code="b")


def test_symlinked_root_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(StateUnsafe):
        lg.LogWriter(link).write("warning", "info", code="a")


def test_hardlinked_log_is_refused(root: Path, writer: lg.LogWriter, tmp_path: Path) -> None:
    writer.write("warning", "info", code="a")
    os.link(root / "log.jsonl", tmp_path / "alias")
    with pytest.raises(StateUnsafe):
        writer.write("warning", "info", code="b")


# --- torn tails, reading -----------------------------------------------------------------


def test_torn_last_line_is_isolated_by_the_next_append(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    with open(root / "log.jsonl", "ab") as handle:
        handle.write(b'{"ts":"2026')
    writer.write("warning", "info", code="b")
    result = lg.read_log(root)
    assert [r["code"] for r in result.records] == ["a", "b"]
    assert result.skipped == 1


def test_reader_skips_garbage_and_non_objects(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    with open(root / "log.jsonl", "ab") as handle:
        handle.write(b'\n[1,2]\n\xff\xfe\n"s"\n\n')
    writer.write("warning", "info", code="b")
    result = lg.read_log(root)
    assert [r["code"] for r in result.records] == ["a", "b"]
    assert result.skipped == 3


def test_reader_missing_file_is_empty(root: Path) -> None:
    result = lg.read_log(root)
    assert result.records == [] and result.skipped == 0 and not result.truncated


def test_reader_default_bound_is_64_mib() -> None:
    assert lg.MAX_READ_BYTES == 64 * 1024 * 1024


def test_reader_reads_only_the_last_bytes_and_drops_the_cut_line(
    root: Path, writer: lg.LogWriter
) -> None:
    for i in range(50):
        writer.write("warning", "info", code=f"c{i:02d}")
    size = (root / "log.jsonl").stat().st_size
    one = size // 50
    result = lg.read_log(root, max_bytes=one * 5 + one // 2)
    assert result.truncated
    codes = [r["code"] for r in result.records]
    assert codes == [f"c{i:02d}" for i in range(45, 50)]
    assert result.skipped == 0


def test_reader_refuses_a_symlinked_file(root: Path, writer: lg.LogWriter, tmp_path: Path) -> None:
    writer.write("warning", "info", code="a")
    (root / "log.jsonl").rename(tmp_path / "real.jsonl")
    (root / "log.jsonl").symlink_to(tmp_path / "real.jsonl")
    with pytest.raises(StateUnsafe):
        lg.read_log(root)


def test_reader_skips_a_giant_line(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    with open(root / "log.jsonl", "ab") as handle:
        handle.write(b'{"x":"' + b"a" * (lg.MAX_RECORD_BYTES * 2) + b'"}\n')
    writer.write("warning", "info", code="b")
    result = lg.read_log(root)
    assert [r["code"] for r in result.records] == ["a", "b"] and result.skipped == 1


@pytest.mark.parametrize("line_bytes", [lg.MAX_RECORD_BYTES, lg.MAX_RECORD_BYTES + 1])
def test_reader_and_rewrite_agree_on_the_line_cap_boundary(
    root: Path, writer: lg.LogWriter, line_bytes: int
) -> None:
    writer.write("warning", "info", code="a")
    prefix = b'{"x":"'
    suffix = b'"}'
    filler = line_bytes - 1 - len(prefix) - len(suffix)  # the line, newline included
    with open(root / "log.jsonl", "ab") as handle:
        handle.write(prefix + b"a" * filler + suffix + b"\n")
    allowed = line_bytes <= lg.MAX_RECORD_BYTES
    read = lg.read_log(root)
    assert len(read.records) == (2 if allowed else 1)
    with lg.log_lock(root) as locked:
        result = locked.rewrite(lambda ls: ls)
    assert result.written == (2 if allowed else 1)


# --- disk full, durability ---------------------------------------------------------------


def test_disk_full_is_a_typed_error_and_leaves_the_file_unchanged(
    root: Path, writer: lg.LogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer.write("warning", "info", code="a")
    before = (root / "log.jsonl").read_bytes()
    real_write = os.write

    def fail(fd: int, data: Any) -> int:
        if os.fstat(fd).st_ino == (root / "log.jsonl").stat().st_ino:
            real_write(fd, bytes(data)[: len(data) // 2])  # a torn partial write, then ENOSPC
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", fail)
    with pytest.raises(lg.LogIOError) as raised:
        writer.write("warning", "info", code="b")
    assert raised.value.reason == "log_disk_full"
    assert (root / "log.jsonl").read_bytes() == before


def test_other_io_error_is_typed(
    root: Path, writer: lg.LogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer.write("warning", "info", code="a")

    def fail(fd: int, data: Any) -> int:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "write", fail)
    with pytest.raises(lg.LogIOError) as raised:
        writer.write("warning", "info", code="b")
    assert raised.value.reason == "log_io"
    assert isinstance(raised.value, StoreError) and raised.value.exit_code == 12


def test_short_writes_are_completed(
    root: Path, writer: lg.LogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, bytes(data)[:7]))
    writer.write("warning", "info", code="abc")
    monkeypatch.undo()
    assert json.loads(lines(root)[0])["code"] == "abc"


def test_log_appends_are_not_fsynced(
    root: Path, writer: lg.LogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    writer.write("warning", "info", code="a")
    assert calls == []


# --- the lock ----------------------------------------------------------------------------


def test_lock_held_elsewhere_is_a_bounded_typed_wait(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    short = lg.LogWriter(root, lock_timeout=0.2)
    with lg.log_lock(root, timeout=1.0):
        start = time.monotonic()
        with pytest.raises(lg.LogBusy) as raised:
            short.write("warning", "info", code="b")
        assert time.monotonic() - start >= 0.15
    assert raised.value.reason == "log_busy" and raised.value.exit_code == 12
    short.write("warning", "info", code="c")
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "c"]


def test_lock_wait_succeeds_when_released_in_time(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    entered = threading.Event()

    def hold() -> None:
        with lg.log_lock(root):
            entered.set()
            time.sleep(0.3)

    thread = threading.Thread(target=hold)
    thread.start()
    entered.wait(5)
    writer.write("warning", "info", code="b")
    thread.join()
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "b"]


def test_zero_timeout_is_a_single_try(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    with lg.log_lock(root):
        with pytest.raises(lg.LogBusy):
            with lg.log_lock(root, timeout=0):
                pass


def test_negative_or_bad_timeout_is_refused(root: Path) -> None:
    for bad in (-1, float("nan"), "5", None):
        with pytest.raises(lg.LogRecordInvalid):
            with lg.log_lock(root, timeout=bad):  # type: ignore[arg-type]
                pass


HOLDER = """
import sys, time
from review_watch import log
with log.log_lock(sys.argv[1]):
    print("locked", flush=True)
    time.sleep(60)
"""


def child_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "PYTHONPATH": str(SRC),
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def test_lock_dies_with_its_holder_no_stale_lock(
    root: Path, writer: lg.LogWriter, tmp_path: Path
) -> None:
    writer.write("warning", "info", code="a")
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(root)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        env=child_env(tmp_path),
    )
    pid = child.pid
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == b"locked"
        with pytest.raises(lg.LogBusy):
            lg.LogWriter(root, lock_timeout=0.2).write("warning", "info", code="b")
    finally:
        os.kill(pid, signal.SIGKILL)
        child.wait(10)
        if child.stdout:
            child.stdout.close()
    lg.LogWriter(root, lock_timeout=2).write("warning", "info", code="c")
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "c"]


def test_lock_file_replaced_while_waiting_is_noticed(root: Path, writer: lg.LogWriter) -> None:
    """A lock file unlinked between open and flock must not give two holders the 'same' lock."""
    writer.write("warning", "info", code="a")
    first = lg.log_lock(root)
    first.__enter__()
    result: list[object] = []

    def waiter() -> None:
        with lg.log_lock(root, timeout=5):
            result.append((root / "log.lock").stat().st_ino)

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.2)
    (root / "log.lock").unlink()  # a hostile or buggy cleanup
    first.__exit__(None, None, None)
    thread.join(10)
    assert result and (root / "log.lock").exists()
    assert result[0] == (root / "log.lock").stat().st_ino


WRITER = """
import sys
from review_watch import log
w = log.LogWriter(sys.argv[1], lock_timeout=30)
tag = sys.argv[2]
for i in range(int(sys.argv[3])):
    w.write("warning", "info", code=tag, key="k" * 200 + str(i))
"""


def test_concurrent_processes_lose_no_record_and_tear_none(root: Path, tmp_path: Path) -> None:
    lg.LogWriter(root).write("warning", "info", code="seed")
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", WRITER, str(root), f"p{n}", "60"],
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
    result = lg.read_log(root)
    assert result.skipped == 0
    counts: dict[str, int] = {}
    for record in result.records:
        counts[record["code"]] = counts.get(record["code"], 0) + 1
    assert counts == {"seed": 1, **{f"p{n}": 60 for n in range(5)}}
    stamps = [r["ts"] for r in result.records]
    assert stamps == sorted(stamps)  # file order is time order even across processes


# --- rewrite under the lock (what prune uses) ---------------------------------------------


def test_rewrite_replaces_the_file_atomically_under_the_lock(
    root: Path, writer: lg.LogWriter
) -> None:
    for code in ("a", "b", "c"):
        writer.write("warning", "info", code=code)
    old_inode = (root / "log.jsonl").stat().st_ino
    with lg.log_lock(root) as locked:
        kept = locked.rewrite(lambda ls: (x for x in ls if b'"code":"b"' not in x))
    assert kept.read == 3 and kept.written == 2
    assert (root / "log.jsonl").stat().st_ino != old_inode
    assert mode(root / "log.jsonl") == 0o600
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "c"]
    writer.write("warning", "info", code="d")  # writers open by path, so they follow the new file
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "c", "d"]
    assert not list((root / "tmp").iterdir())


def test_a_concurrent_append_waits_for_the_rewrite_and_is_not_lost(
    root: Path, writer: lg.LogWriter
) -> None:
    writer.write("warning", "info", code="a")
    inside = threading.Event()
    done: list[str] = []

    def append() -> None:
        inside.wait(5)
        writer.write("warning", "info", code="late")
        done.append("x")

    thread = threading.Thread(target=append)
    thread.start()
    with lg.log_lock(root) as locked:
        inside.set()

        def slow(ls: Any) -> Any:
            for item in ls:
                time.sleep(0.3)
                yield item

        locked.rewrite(slow)
        assert done == []  # the writer is still waiting for the lock
    thread.join(10)
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "late"]


def test_failed_rewrite_leaves_the_log_and_no_temp_file(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    before = (root / "log.jsonl").read_bytes()

    def boom(ls: Any) -> Any:
        yield from ls
        raise RuntimeError("boom")

    with lg.log_lock(root) as locked:
        with pytest.raises(RuntimeError):
            locked.rewrite(boom)
    assert (root / "log.jsonl").read_bytes() == before
    assert not list((root / "tmp").iterdir())


def test_rewrite_of_a_missing_log_is_a_noop(root: Path) -> None:
    with lg.log_lock(root) as locked:
        kept = locked.rewrite(lambda ls: ls)
    assert kept.read == 0 and not (root / "log.jsonl").exists()


# --- review round 1 ----------------------------------------------------------------------------


def append_raw(root: Path, data: bytes) -> None:
    with open(root / "log.jsonl", "ab") as handle:
        handle.write(data)


def test_deeply_nested_tail_line_does_not_break_writes_or_reads(
    root: Path, writer: lg.LogWriter
) -> None:
    writer.write("warning", "info", code="a")
    append_raw(root, b"[" * 30000)  # a torn, hostile last line: json.loads raises RecursionError
    writer.write("warning", "info", code="b")
    append_raw(root, b"\n" + b"[" * 30000 + b"\n")
    result = lg.read_log(root)
    assert [r["code"] for r in result.records] == ["a", "b"]
    assert result.skipped == 2
    writer.write("warning", "info", code="c")  # the last line is hostile: writing still works
    assert [r["code"] for r in lg.read_log(root).records] == ["a", "b", "c"]


def test_reader_rejects_nan_and_infinity_constants(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    append_raw(root, b'{"x": NaN}\n{"x": Infinity}\n{"x": -Infinity}\n')
    result = lg.read_log(root)
    assert [r["code"] for r in result.records] == ["a"] and result.skipped == 3


def test_reader_reads_across_the_chunk_size(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    filler = b'{"ts":"2026-01-01T00:00:00.000000Z","level":"info","event":"warning","code":"f"}\n'
    append_raw(root, filler * (((1 << 20) * 2) // len(filler) + 5))
    result = lg.read_log(root)
    assert result.skipped == 0 and result.records[0]["code"] == "a"
    assert len(result.records) == 1 + ((1 << 20) * 2) // len(filler) + 5


def test_ts_clamps_to_a_recent_previous_ts(root: Path) -> None:
    stamps = iter(["2026-01-02T04:00:00.000000Z", "2026-01-02T03:00:00.000000Z"])
    w = lg.LogWriter(root, clock=lambda: next(stamps))
    w.write("warning", "info", code="a")
    w.write("warning", "info", code="b")
    assert [json.loads(x)["ts"] for x in lines(root)] == ["2026-01-02T04:00:00.000000Z"] * 2


def test_a_far_future_last_ts_does_not_poison_the_clamp(root: Path) -> None:
    stamps = iter(["2099-01-01T00:00:00.000000Z", "2026-01-02T03:00:00.000000Z"])
    w = lg.LogWriter(root, clock=lambda: next(stamps))
    w.write("warning", "info", code="a")
    w.write("warning", "info", code="b")
    assert [json.loads(x)["ts"] for x in lines(root)][1] == "2026-01-02T03:00:00.000000Z"


def test_a_previous_ts_just_over_a_day_ahead_is_not_a_clamp(root: Path) -> None:
    stamps = iter(["2026-01-03T03:00:01.000000Z", "2026-01-02T03:00:00.000000Z"])
    w = lg.LogWriter(root, clock=lambda: next(stamps))
    w.write("warning", "info", code="a")
    w.write("warning", "info", code="b")
    assert [json.loads(x)["ts"] for x in lines(root)][1] == "2026-01-02T03:00:00.000000Z"


def test_store_helpers_are_public() -> None:
    from review_watch import store

    assert callable(store.check_ts) and callable(store.map_oserror)
    assert not hasattr(store, "_check_ts") and not hasattr(store, "_map_oserror")


def test_programmer_errors_are_internal_not_exit_12(root: Path) -> None:
    with lg.log_lock(root) as locked:
        pass
    with pytest.raises(lg.LogInternalError) as raised:
        locked.append(b"{}\n")
    assert raised.value.exit_code == 1 and raised.value.code == "internal"
    assert raised.value.reason == "lock_not_held"
    assert not isinstance(raised.value, lg.LogError)


def open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_rewrite_closes_the_source_when_the_temp_file_fails(
    root: Path, writer: lg.LogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer.write("warning", "info", code="a")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(lg, "create_private_file", fail)
    with lg.log_lock(root) as locked:
        before = open_fds()
        with pytest.raises(lg.LogIOError):
            locked.rewrite(lambda ls: ls)
        assert open_fds() == before


def bounded(call: Any) -> BaseException | None:
    """Run ``call`` in a thread; fail the test when it blocks (a FIFO open must not hang)."""
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            call()
            outcome.append(None)
        except BaseException as error:  # noqa: BLE001
            outcome.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive(), "the call blocked on a FIFO"
    return outcome[0]


def fifo_log(root: Path, writer: lg.LogWriter) -> None:
    writer.write("warning", "info", code="a")
    (root / "log.jsonl").unlink()
    os.mkfifo(root / "log.jsonl", 0o600)


def test_a_fifo_in_place_of_the_log_does_not_block_the_reader(
    root: Path, writer: lg.LogWriter
) -> None:
    fifo_log(root, writer)
    assert isinstance(bounded(lambda: lg.read_log(root)), StateUnsafe)


def test_a_fifo_in_place_of_the_log_does_not_block_rewrite(
    root: Path, writer: lg.LogWriter
) -> None:
    fifo_log(root, writer)

    def call() -> None:
        with lg.log_lock(root) as locked:
            locked.rewrite(lambda ls: ls)

    assert isinstance(bounded(call), StateUnsafe)


def test_a_fifo_in_place_of_the_log_does_not_block_the_writer(
    root: Path, writer: lg.LogWriter
) -> None:
    fifo_log(root, writer)
    assert isinstance(bounded(lambda: writer.write("warning", "info", code="b")), StateUnsafe)


@pytest.mark.parametrize(
    "location",
    [
        "unknown",
        "cli.py:1 in <module>",
        "a_b-c.py:9999999 in <lambda>",
        "x" * 128 + ":1 in " + "y" * 128,
    ],
)
def test_internal_error_takes_a_location(root: Path, writer: lg.LogWriter, location: str) -> None:
    writer.write("internal_error", "error", location=location)
    (line,) = lines(root)
    assert errors(json.loads(line), "log") == []


@pytest.mark.parametrize(
    "location",
    [
        "",
        "cli.py:1 in f\n",
        "cli.py:1 in f\nTraceback",
        "/abs/cli.py:1 in f",
        "cli.py:1",
        "cli.py:x in f",
        "cli.py:1 in f; rm -rf /",
        "ké.py:1 in f",
        "x" * 129 + ":1 in f",
        "cli.py:1 in " + "y" * 129,
        None,
        7,
    ],
)
def test_internal_error_refuses_anything_but_a_location(
    root: Path, writer: lg.LogWriter, location: object
) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        writer.write("internal_error", "error", location=location)
    assert not (root / "log.jsonl").exists()
    with pytest.raises(lg.LogRecordInvalid):
        writer.write("internal_error", "error", location="cli.py:1 in f", message="boom")
