"""Hooks: runner, payloads, pre-round adapter, attention enqueue and the outbox (#26).

Every hook here is a scratch script run through the REAL gateway as a real subprocess.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import hooks, sanitize
from review_watch import items as it
from review_watch import leases as lz
from review_watch import rounds as rz
from review_watch import store as st
from review_watch.config import Hooks
from review_watch.log import LogWriter, read_log
from review_watch.store import Store
from tests import schema_helpers
from tests.items_fixtures import SHA, insert_item

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).parent / "hooks_worker.py"
REPO = "github.com/acme/widgets"
DRAFT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
COUNTS = {"blocker": 0, "major": 1, "minor": 0, "nit": 0, "info": 0, "unspecified": 0}


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=UTC)

    def ts(self) -> str:
        return st.format_utc(self.now)

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.now.timestamp()

    def tick(self, seconds: float = 1) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "review-watch"


@pytest.fixture
def db(root: Path, clock: Clock):
    with Store.open(root, clock=clock.ts) as store:
        yield store


@pytest.fixture
def leases(db: Store, clock: Clock) -> lz.Leases:
    return lz.Leases(db, clock=lz.Clock(wall=clock.wall, monotonic=clock.monotonic))


@pytest.fixture
def book(db: Store, leases: lz.Leases, clock: Clock) -> rz.Rounds:
    return rz.Rounds(db, leases, it.Items(db, clock=clock.ts))


def mk_item(db: Store, pr_n: int = 1, state: str = "open") -> str:
    return insert_item(
        db.conn,
        pr_id=f"PR_{pr_n}",
        pr=f"{REPO}#{pr_n}",
        repo=REPO,
        reviewer="github.com/9000",
        state=state,
    )


def mk_round(db: Store, item_id: str, n: int = 1, state: str = "drafted") -> str:
    rid = f"{item_id}#{n}"
    stamp = "2026-10-02T10:00:00.000000Z"
    db.conn.execute(
        "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at, head_sha, tier)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
        (rid, item_id, n, state, stamp, stamp, SHA),
    )
    return rid


def script(tmp_path: Path, body: str, name: str = "hook.py") -> str:
    """A scratch python hook; returns the ``cmd`` that runs it."""
    path = tmp_path / name
    path.write_text("import sys, os, json, time, signal\n" + body)
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(path))}"


def spec(cmd: str, name: str = "post-draft", timeout: float = 20.0, is_async: bool = False):
    return hooks.HookSpec(name, cmd, timeout, is_async)


def hook_set(*specs: hooks.HookSpec) -> hooks.HookSet:
    by: dict[str, list[hooks.HookSpec]] = {}
    for s in specs:
        by.setdefault(s.name, []).append(s)
    return hooks.HookSet({k: tuple(v) for k, v in by.items()})


def pre_payload() -> dict[str, Any]:
    return hooks.pre_round_payload(
        repo=REPO,
        request=rz.PreRoundRequest(
            pr=f"{REPO}#1",
            item="rw-aaaaaaaa",
            n=1,
            head_sha=SHA,
            tier=1,
            tier_reasons=("lines_medium",),
            trigger="first_sight",
            forced=False,
        ),
    )


def _reap_exact(pidfile: Path, expected: str, wait: float = 6.0) -> None:
    """Wait for the exact recorded PID to end; kill it only if it still is the expected program."""
    if not pidfile.exists():
        return
    pid = int(pidfile.read_text().split()[0])
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    out = subprocess.run(
        ["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, timeout=10
    ).stdout
    if expected in out:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            return
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)


def recorder_lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


# --- configuration and flags ----------------------------------------------------------------


def test_build_hook_set_from_config_and_flags() -> None:
    cfg = Hooks.model_validate(
        {
            "post-draft": [{"cmd": "echo a", "timeout": "5s", "async": True}, {"cmd": "echo b"}],
            "pre-round": [{"cmd": "echo c", "timeout": 7}],
        }
    )
    hs = hooks.build_hook_set(cfg, [("post-draft", "echo flag")])
    drafts = hs.for_hook("post-draft")
    assert [s.cmd for s in drafts] == ["echo a", "echo b", "echo flag"]
    assert [s.timeout for s in drafts] == [5.0, 30.0, 30.0]
    assert [s.is_async for s in drafts] == [True, False, False]
    assert hs.for_hook("pre-round")[0].timeout == 7.0
    assert hs.for_hook("post-post") == ()


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "\t", "echo a\necho b", "echo a\rb", "echo \x00", "echo \x1b[31m", "x" * 5000],
)
def test_flag_hook_command_text_is_validated(bad: str) -> None:
    with pytest.raises(hooks.HookConfigError):
        hooks.build_hook_set(None, [("post-draft", bad)])


def test_flag_hook_unknown_name_is_refused() -> None:
    with pytest.raises(hooks.HookConfigError):
        hooks.build_hook_set(None, [("mid-round", "echo")])


def test_flag_hooks_are_capped() -> None:
    with pytest.raises(hooks.HookConfigError):
        hooks.build_hook_set(None, [("post-draft", "echo")] * 17)


def test_config_blank_command_is_refused() -> None:
    cfg = Hooks.model_validate({"post-post": [{"cmd": "   "}]})
    with pytest.raises(hooks.HookConfigError):
        hooks.build_hook_set(cfg, ())


# --- payloads -------------------------------------------------------------------------------


def test_payload_keys_equal_the_schemas() -> None:
    for name in hooks.HOOK_NAMES:
        schema = schema_helpers.load_schema(f"hooks/{name}")
        optional = {"text"} if name in hooks.POST_HOOKS else set()  # #47, added at delivery
        assert set(schema["properties"]) == hooks.PAYLOAD_KEYS[name] | optional
        assert set(schema["required"]) == hooks.PAYLOAD_KEYS[name]
    assert set(hooks.ATTENTION_DETAIL_KEYS) == set(
        schema_helpers.load_schema("hooks/post-attention")["properties"]["details"]["properties"]
    )


def test_pre_round_payload_golden_validates() -> None:
    payload = pre_payload()
    assert schema_helpers.errors(payload, "hooks/pre-round") == []
    assert "event_id" not in payload
    assert payload["object_id"] == "rw-aaaaaaaa#1"
    assert payload["labels"] == [
        "rw-item=rw-aaaaaaaa",
        "rw-round=1",
        f"pr={REPO}#1",
    ]


def test_post_draft_and_post_post_payloads_validate(db: Store) -> None:
    item_id = mk_item(db)
    rid = mk_round(db, item_id)
    items, rounds = it.Items(db), None
    row = items.get(item_id)
    rnd = rz.Rounds(db, lz.Leases(db), items).get(rid)
    draft = hooks.post_draft_body(
        row,
        rnd,
        draft_id=DRAFT,
        verdict="comment",
        severity_counts=COUNTS,
        coverage_status="full",
    )
    draft["event_id"] = f"{rid}-post-draft-1"
    assert schema_helpers.errors(draft, "hooks/post-draft") == [], draft
    post = hooks.post_post_body(
        row,
        rnd,
        actor="human:me",
        decision_ids=["d-1"],
        review_id="123",
        automatic=False,
        reanchored=False,
        edited=True,
    )
    post["event_id"] = f"{rid}-post-post-1"
    assert schema_helpers.errors(post, "hooks/post-post") == [], post
    assert rounds is None


@pytest.mark.parametrize(
    ("reason", "details"),
    [
        ("escalated", {"kind": "pre_round"}),
        ("stale", {"stale_reason": "stale_head"}),
        ("failed", {"failure_reason": "expired", "retryable": False}),
        ("post_failed", {"code": "quick_action_ran"}),
        ("submit_failed", {"code": "tool_missing"}),
    ],
)
def test_attention_round_payloads_validate(db: Store, reason: str, details: dict[str, Any]) -> None:
    item_id = mk_item(db)
    rid = mk_round(db, item_id)
    body = hooks.attention_body(db, rz.Attention(reason, "round", rid, details))
    body["event_id"] = f"{rid}-post-attention-1"
    assert schema_helpers.errors(body, "hooks/post-attention") == [], body


@pytest.mark.parametrize("reason", ["round_limit", "daily_limit"])
def test_attention_item_payloads_validate(db: Store, reason: str) -> None:
    item_id = mk_item(db)
    details = {"waiting": 3} if reason == "daily_limit" else {}
    body = hooks.attention_body(db, rz.Attention(reason, "item", item_id, details))
    body["event_id"] = f"{item_id}-post-attention-1"
    assert schema_helpers.errors(body, "hooks/post-attention") == [], body
    assert body["object_type"] == "item"
    assert body["head_sha"] is None


def test_attention_host_payload_validates(db: Store) -> None:
    att = rz.Attention("poll_failed", "host", "github.com", {"consecutive_failures": 3})
    body = hooks.attention_body(db, att)
    body["event_id"] = "github.com-post-attention-1"
    assert schema_helpers.errors(body, "hooks/post-attention") == [], body
    assert body["labels"] == []


@pytest.mark.parametrize(
    "bad",
    [
        rz.Attention("nonsense", "item", "rw-aaaaaaaa", {}),
        rz.Attention("escalated", "round", "rw-aaaaaaaa#1", {"text": "hello"}),
        rz.Attention("escalated", "round", "rw-aaaaaaaa#1", {"kind": "bogus"}),
        rz.Attention("round_limit", "round", "rw-aaaaaaaa", {}),
        rz.Attention("poll_failed", "item", "rw-aaaaaaaa", {}),
    ],
)
def test_attention_with_bad_fields_is_refused(db: Store, bad: rz.Attention) -> None:
    with pytest.raises(st.StoreInputError):
        hooks.attention_body(db, bad)


def test_attention_for_a_missing_object_is_refused(db: Store) -> None:
    with pytest.raises(st.StoreError):
        hooks.attention_body(db, rz.Attention("round_limit", "item", "rw-zzzzzzzz", {}))


# --- running one hook -----------------------------------------------------------------------


def test_payload_travels_on_stdin_and_env_names_are_the_documented_ones(tmp_path: Path) -> None:
    out = tmp_path / "seen.json"
    cmd = script(
        tmp_path,
        f"""
data = sys.stdin.read()
json.dump({{"stdin": data, "argv": sys.argv, "env": dict(os.environ)}}, open({str(out)!r}, "w"))
""",
    )
    payload = pre_payload()
    run = hooks.run_hook(
        spec(cmd, "pre-round"), payload, object_type="round", object_id="rw-aaaaaaaa#1"
    )
    seen = json.loads(out.read_text())
    assert json.loads(seen["stdin"]) == payload
    assert seen["env"]["REVIEW_WATCH_HOOK"] == "pre-round"
    assert seen["env"]["REVIEW_WATCH_ID"] == "rw-aaaaaaaa#1"
    assert seen["env"]["REVIEW_WATCH_OBJECT_TYPE"] == "round"
    assert SHA not in json.dumps(seen["env"]) and SHA not in json.dumps(seen["argv"])
    assert run.exit_code == 0 and not run.timed_out and run.outcome == "exited"


def test_inherited_hook_variables_are_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEW_WATCH_ID", "forged")
    out = tmp_path / "id"
    cmd = script(tmp_path, f"open({str(out)!r}, 'w').write(os.environ['REVIEW_WATCH_ID'])")
    hooks.run_hook(spec(cmd), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1")
    assert out.read_text() == "rw-aaaaaaaa#1"


@pytest.mark.parametrize("code", [0, 1, 2, 13, 127, 255])
def test_exit_codes_are_reported(tmp_path: Path, code: int) -> None:
    run = hooks.run_hook(
        spec(script(tmp_path, f"sys.exit({code})")),
        pre_payload(),
        object_type="round",
        object_id="rw-aaaaaaaa#1",
    )
    assert run.exit_code == code and run.outcome == "exited"


def test_timeout_kills_the_whole_group_and_ignores_sigterm(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    cmd = script(
        tmp_path,
        f"""
import subprocess
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c",
    "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
tmp = {str(pids)!r} + ".tmp"
open(tmp, "w").write(f"{{os.getpid()}} {{child.pid}}")
os.rename(tmp, {str(pids)!r})
time.sleep(60)
""",
    )
    start = time.monotonic()
    run = hooks.run_hook(
        spec(cmd, timeout=4.0), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1"
    )
    assert time.monotonic() - start < 20
    assert run.timed_out and run.outcome == "timeout" and run.exit_code is None
    ready = time.monotonic() + 5
    while not pids.exists() and time.monotonic() < ready:
        time.sleep(0.05)
    leader, child = (int(x) for x in pids.read_text().split())
    for pid in (leader, child):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"pid {pid} survived the timeout")


def test_survivors_after_a_normal_exit_do_not_hold_the_call(tmp_path: Path) -> None:
    """Decision: the leader's exit ends the hook; survivors are left alone (not killed)."""
    pidfile = tmp_path / "survivor.pid"
    cmd = f"sleep 3 >/dev/null 2>&1 & echo $! > {shlex.quote(str(pidfile))}; exit 0"
    start = time.monotonic()
    try:
        run = hooks.run_hook(
            spec(cmd), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1"
        )
        assert run.exit_code == 0
        assert time.monotonic() - start < 2.9
    finally:
        _reap_exact(pidfile, "sleep")


def test_huge_stdout_is_cut_and_the_hook_fails(tmp_path: Path) -> None:
    cmd = script(
        tmp_path,
        "sys.stdout.write('x' * (hooks_cap))\nsys.stdout.flush()\ntime.sleep(30)".replace(
            "hooks_cap", str(hooks.STDOUT_CAP + 1024 * 1024)
        ),
    )
    start = time.monotonic()
    run = hooks.run_hook(spec(cmd), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1")
    assert time.monotonic() - start < 15
    assert run.outcome == "output_too_large" and not run.ok


def test_binary_and_ansi_output_is_sanitized(tmp_path: Path) -> None:
    cmd = script(
        tmp_path,
        r"""
sys.stderr.buffer.write(b"\x1b[31mred\x1b]0;title\x07 \xff\xfe \xe2\x80\xae evil\n" + b"y" * 5000)
sys.stdout.buffer.write(b"\x00\x01\x02 not json \xff")
sys.exit(3)
""",
    )
    run = hooks.run_hook(spec(cmd), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1")
    assert run.exit_code == 3
    for raw in ("\x1b", "\x07", "‮", "\n"):
        assert raw not in run.stderr
    assert "<U+001B>" in run.stderr and "<U+202E>" in run.stderr
    assert len(run.stderr) < 3000
    assert run.decision_ids == ()


def test_a_hook_naming_tmux_is_refused_and_logged_as_a_failure(tmp_path: Path) -> None:
    run = hooks.run_hook(
        spec("tmux new-session -d"),
        pre_payload(),
        object_type="round",
        object_id="rw-aaaaaaaa#1",
    )
    assert run.outcome == "refused" and run.exit_code is None and not run.ok


def test_a_hook_script_that_hides_tmux_behind_a_file_is_not_the_scanners_business(
    tmp_path: Path,
) -> None:
    """Documented limit: the scanner reads the command string only, not scripts it runs."""
    sh = tmp_path / "wrapper.sh"
    sh.write_text("#!/bin/sh\nexit 0\n")
    sh.chmod(0o700)
    run = hooks.run_hook(
        spec(shlex.quote(str(sh))), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1"
    )
    assert run.ok


def test_a_command_that_cannot_start_is_a_failure_not_an_exception(tmp_path: Path) -> None:
    run = hooks.run_hook(
        spec("/definitely/not/here"),
        pre_payload(),
        object_type="round",
        object_id="rw-aaaaaaaa#1",
    )
    assert not run.ok  # sh reports 127


def test_a_payload_that_is_not_json_encodable_is_refused() -> None:
    with pytest.raises(hooks.HookConfigError):
        hooks.run_hook(
            spec("true"), {"x": object()}, object_type="round", object_id="rw-aaaaaaaa#1"
        )


def test_the_payload_has_a_size_cap() -> None:
    with pytest.raises(hooks.HookConfigError):
        hooks.run_hook(
            spec("true"),
            {"x": "y" * (hooks.MAX_PAYLOAD_BYTES + 1)},
            object_type="round",
            object_id="rw-aaaaaaaa#1",
        )


# --- decision ids ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stdout", "ids", "warned"),
    [
        ("", (), False),
        ("plain text", (), False),
        ('{"decision_id": "d-1"}', ("d-1",), False),
        ('{"decision_id": ["d-1", "d-2", "d-1"]}', ("d-1", "d-2"), False),
        ('{"decision_id": ["ok", "bad id", 7, ""]}', ("ok",), True),
        ('{"decision_id": "-leading-dash-is-legal"}', ("-leading-dash-is-legal",), False),
        ('{"decision_id": "d-1", "extra": 1}', (), True),
        ('{"decision_ids": ["d-1"]}', (), True),
        ('["d-1"]', (), True),
        ('{"decision_id": NaN}', (), True),
        ('{"decision_id": null}', (), True),
        ('{"decision_id": 5}', (), True),
        ("[" * 100000, (), True),
        ('{"decision_id": "' + "a" * 129 + '"}', (), True),
        ('{"decision_id": "../../etc"}', ("../../etc",), False),
    ],
)
def test_parse_decision_ids(stdout: str, ids: tuple[str, ...], warned: bool) -> None:
    found, warnings = hooks.parse_decision_ids(stdout)
    assert found == ids
    assert bool(warnings) is warned


def test_more_than_sixteen_ids_are_dropped_with_a_warning() -> None:
    doc = json.dumps({"decision_id": [f"d-{i}" for i in range(17)]})
    found, warnings = hooks.parse_decision_ids(doc)
    assert found == () and warnings


# --- the pre-round adapter ------------------------------------------------------------------


def run_pre(hs: hooks.HookSet, **kw: Any) -> tuple[rz.PreRoundResult, hooks.PreRoundRunner]:
    runner = hooks.PreRoundRunner(hs, repo=REPO, **kw)
    request = rz.PreRoundRequest(
        pr=f"{REPO}#1",
        item="rw-aaaaaaaa",
        n=1,
        head_sha=SHA,
        tier=1,
        tier_reasons=("lines_medium",),
        trigger="first_sight",
        forced=False,
    )
    return runner(request), runner


def pre(tmp_path: Path, body: str, name: str = "pre.py") -> hooks.HookSpec:
    return spec(script(tmp_path, body, name), "pre-round")


def test_no_pre_round_hook_allows() -> None:
    result, _ = run_pre(hook_set())
    assert result == rz.PreRoundResult("allow")


def test_exit_zero_allows_and_records_decision_ids(tmp_path: Path) -> None:
    s = pre(tmp_path, 'print(json.dumps({"decision_id": "d-9"}))')
    result, _ = run_pre(hook_set(s))
    assert result == rz.PreRoundResult("allow", ("d-9",))


def test_exit_thirteen_escalates(tmp_path: Path) -> None:
    result, _ = run_pre(hook_set(pre(tmp_path, "sys.exit(13)")))
    assert result.verdict == "escalate"


def test_override_counts_escalation_as_allow(tmp_path: Path) -> None:
    result, _ = run_pre(hook_set(pre(tmp_path, "sys.exit(13)")), escalation_is_allow=True)
    assert result.verdict == "allow"


@pytest.mark.parametrize("body", ["sys.exit(1)", "sys.exit(2)", "sys.exit(255)", "os.abort()"])
def test_any_other_failure_vetoes(tmp_path: Path, body: str) -> None:
    result, _ = run_pre(hook_set(pre(tmp_path, body)))
    assert result.verdict == "veto"


def test_timeout_vetoes(tmp_path: Path) -> None:
    s = spec(script(tmp_path, "time.sleep(60)"), "pre-round", timeout=1.0)
    result, runner = run_pre(hook_set(s))
    assert result.verdict == "veto" and runner.runs[0].timed_out


def test_refusal_and_oversized_output_veto(tmp_path: Path) -> None:
    result, _ = run_pre(hook_set(spec("tmux ls", "pre-round")))
    assert result.verdict == "veto"
    big = pre(tmp_path, f"sys.stdout.write('x' * {hooks.STDOUT_CAP * 2}); time.sleep(30)")
    result, _ = run_pre(hook_set(big))
    assert result.verdict == "veto"


def test_veto_stops_later_hooks_and_keeps_its_decision_ids(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    first = pre(tmp_path, 'print(json.dumps({"decision_id": "why"})); sys.exit(1)', "a.py")
    second = pre(tmp_path, f"open({str(marker)!r}, 'w').write('x')", "b.py")
    result, runner = run_pre(hook_set(first, second))
    assert result == rz.PreRoundResult("veto", ("why",))
    assert not marker.exists() and len(runner.runs) == 1


def test_escalation_lets_the_rest_run_and_a_later_veto_wins(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    esc = pre(tmp_path, 'print(json.dumps({"decision_id": "e"})); sys.exit(13)', "a.py")
    mid = pre(tmp_path, f"open({str(marker)!r}, 'w').write('x')", "b.py")
    result, _ = run_pre(hook_set(esc, mid))
    assert result == rz.PreRoundResult("escalate", ("e",)) and marker.exists()
    veto = pre(tmp_path, "sys.exit(9)", "c.py")
    result, _ = run_pre(hook_set(esc, veto))
    assert result.verdict == "veto" and result.decision_ids == ("e",)


def test_bad_ids_cannot_reach_the_round_and_the_cap_holds(tmp_path: Path) -> None:
    ids = [f"d-{i}" for i in range(20)]
    s = pre(tmp_path, f"print(json.dumps({{'decision_id': {ids!r}}}))")
    result, runner = run_pre(hook_set(s))
    assert result.verdict == "allow" and result.decision_ids == ()
    assert runner.runs[0].warnings
    s = pre(tmp_path, 'print(json.dumps({"decision_id": ["ok", "no spaces", "a;b"]}))', "b.py")
    result, _ = run_pre(hook_set(s))
    assert result.decision_ids == ("ok",)


def test_decision_ids_over_many_hooks_stay_within_sixteen(tmp_path: Path) -> None:
    specs = [
        pre(
            tmp_path,
            f'print(json.dumps({{"decision_id": [f"h{i}-{{k}}" for k in range(10)]}}))',
            f"h{i}.py",
        )
        for i in range(3)
    ]
    result, _ = run_pre(hook_set(*specs))
    assert len(result.decision_ids) == 16


def test_an_invalid_payload_fails_closed(tmp_path: Path) -> None:
    runner = hooks.PreRoundRunner(hook_set(pre(tmp_path, "pass")), repo="not a repo")
    request = rz.PreRoundRequest(
        pr=f"{REPO}#1",
        item="rw-aaaaaaaa",
        n=1,
        head_sha=SHA,
        tier=1,
        tier_reasons=(),
        trigger="first_sight",
        forced=False,
    )
    assert runner(request).verdict == "veto"


def test_runner_with_real_round_creation_veto_and_hold(
    db: Store, book: rz.Rounds, tmp_path: Path
) -> None:
    item_id = mk_item(db, 1)
    item = book.items.get(item_id)
    veto = hooks.PreRoundRunner(
        hook_set(pre(tmp_path, 'print(\'{"decision_id":"v1"}\'); sys.exit(1)')), repo=REPO
    )
    out = book.create(
        item_id,
        "first_sight",
        expect_item_state=item.state,
        expect_item_rev=item.rev,
        head_sha=SHA,
        base_ref="main",
        tier=1,
        tier_reasons=("lines_medium",),
        max_rounds=3,
        hook=veto,
    )
    assert isinstance(out, rz.NotCreated) and out.reason == "hook_veto"
    assert book.items.get(item_id).state == "skipped"
    assert book.items.get(item_id).vetoed_head == SHA
    item2 = mk_item(db, 2)
    row = book.items.get(item2)
    hold = hooks.PreRoundRunner(hook_set(pre(tmp_path, "sys.exit(13)", "h.py")), repo=REPO)
    out = book.create(
        item2,
        "first_sight",
        expect_item_state=row.state,
        expect_item_rev=row.rev,
        head_sha=SHA,
        base_ref="main",
        tier=1,
        tier_reasons=("lines_medium",),
        max_rounds=3,
        hook=hold,
    )
    assert isinstance(out, rz.Created) and out.held
    ids = hooks.enqueue_outcome(db, out)
    assert len(ids) == 1 and ids[0].endswith("-post-attention-1")


def test_recorder_writes_event_and_log(db: Store, root: Path, tmp_path: Path) -> None:
    item_id = mk_item(db)
    recorder = hooks.HookRecorder(db, LogWriter(root))
    s = pre(tmp_path, 'print(\'{"decision_id":"rec"}\'); sys.exit(1)')
    runner = hooks.PreRoundRunner(hook_set(s), repo=REPO, recorder=recorder)
    runner(
        rz.PreRoundRequest(
            pr=f"{REPO}#1",
            item=item_id,
            n=1,
            head_sha=SHA,
            tier=1,
            tier_reasons=(),
            trigger="first_sight",
            forced=False,
        )
    )
    records = [r for r in read_log(root).records if r["event"] == "hook_result"]
    assert records[0]["vetoed"] is True and records[0]["decision_ids"] == ["rec"]
    assert records[0]["exit_code"] == 1 and records[0]["hook"] == "pre-round"
    events = [e for e in db.list_events(item_id) if e.kind == "hook_result"]
    assert events and events[0].data["decision_ids"] == ["rec"]
    assert "stderr" not in json.dumps(records[0])


# --- attention enqueue ----------------------------------------------------------------------


def make_capped_item(db: Store, book: rz.Rounds, cap: int = 1) -> str:
    item_id = mk_item(db)
    mk_round(db, item_id, 1, "posted")
    db.conn.execute("UPDATE items SET state = 'posted' WHERE id = ?", (item_id,))
    db.conn.execute("UPDATE rounds SET session_launched = 1 WHERE item_id = ?", (item_id,))
    return item_id


def refuse(book: rz.Rounds, item_id: str) -> rz.NotCreated:
    item = book.items.get(item_id)
    out = book.create(
        item_id,
        "re_request",
        expect_item_state=item.state,
        expect_item_rev=item.rev,
        head_sha=SHA,
        base_ref="main",
        tier=1,
        tier_reasons=("lines_medium",),
        max_rounds=1,
    )
    assert isinstance(out, rz.NotCreated), out
    return out


def outbox_reasons(db: Store) -> list[str]:
    return [e.payload["reason"] for e in db.pending_outbox(100) if e.hook == "post-attention"]


def test_round_limit_attention_is_enqueued_when_logged(db: Store, book: rz.Rounds) -> None:
    item_id = make_capped_item(db, book)
    out = refuse(book, item_id)
    assert out.logged and out.reason == "round_limit"
    ids = hooks.enqueue_outcome(db, out)
    assert ids == [f"{item_id}-post-attention-1"]
    assert outbox_reasons(db) == ["round_limit"]
    event = db.pending_outbox(10)[0]
    assert event.payload["object_type"] == "item" and event.payload["repo"] == REPO
    again = refuse(book, item_id)
    assert not again.logged
    assert hooks.enqueue_outcome(db, again) == []
    assert outbox_reasons(db) == ["round_limit"]


def test_a_crash_between_record_and_enqueue_is_closed_by_reconcile(
    db: Store, book: rz.Rounds
) -> None:
    item_id = make_capped_item(db, book)
    out = refuse(book, item_id)
    assert out.logged  # ... and the process died before enqueue_outcome
    assert outbox_reasons(db) == []
    made = hooks.reconcile_attention(db)
    assert len(made) == 1 and outbox_reasons(db) == ["round_limit"]
    assert hooks.reconcile_attention(db) == []
    assert outbox_reasons(db) == ["round_limit"]


def test_reconcile_does_not_duplicate_a_normal_enqueue(db: Store, book: rz.Rounds) -> None:
    item_id = make_capped_item(db, book)
    hooks.enqueue_outcome(db, refuse(book, item_id))
    assert hooks.reconcile_attention(db) == []
    assert outbox_reasons(db) == ["round_limit"]


def test_reconcile_covers_a_held_round_and_not_a_normal_one(db: Store) -> None:
    a = mk_item(db, 1)
    held = mk_round(db, a, 1, "queued")
    db.conn.execute(
        "UPDATE rounds SET queue_reason = 'held', escalations = 1 WHERE id = ?", (held,)
    )
    b = mk_item(db, 2)
    mk_round(db, b, 1, "queued")
    made = hooks.reconcile_attention(db)
    assert len(made) == 1 and made[0].startswith(held)
    assert hooks.reconcile_attention(db) == []
    body = db.pending_outbox(10)[0].payload
    assert body["reason"] == "escalated" and body["details"]["kind"] == "pre_round"


def test_enqueue_joins_the_callers_transaction(db: Store) -> None:
    item_id = mk_item(db)
    with pytest.raises(RuntimeError), db.transaction():
        hooks.enqueue_attention(db, rz.Attention("round_limit", "item", item_id, {}))
        raise RuntimeError("rollback")
    assert db.pending_outbox(10) == []


# --- the outbox -----------------------------------------------------------------------------


def seed_drafts(db: Store, count: int = 1) -> list[str]:
    ids = []
    for i in range(count):
        item_id = mk_item(db, i + 1)
        rid = mk_round(db, item_id)
        row = it.Items(db).get(item_id)
        rnd = rz.Rounds(db, lz.Leases(db), it.Items(db)).get(rid)
        ids.append(
            hooks.enqueue_post_draft(
                db,
                row,
                rnd,
                draft_id=DRAFT,
                verdict="comment",
                severity_counts=None,
                coverage_status=None,
            )
        )
    return ids


def deliverer(db: Store, leases: lz.Leases, hs: hooks.HookSet, **kw: Any) -> hooks.OutboxDeliverer:
    return hooks.OutboxDeliverer(db, leases, hs, **kw)


def appender(tmp_path: Path, name: str = "log") -> tuple[str, Path]:
    out = tmp_path / name
    cmd = script(
        tmp_path,
        f"""
doc = json.load(sys.stdin)
fd = os.open({str(out)!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
os.write(fd, (doc["event_id"] + "\\n").encode())
""",
        f"app-{name}.py",
    )
    return cmd, out


def test_delivery_carries_event_id_and_validates(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    seen = tmp_path / "doc.json"
    cmd = script(tmp_path, f"open({str(seen)!r}, 'w').write(sys.stdin.read())")
    report = deliverer(db, leases, hook_set(spec(cmd))).run()
    assert report.delivered == 1 and report.failed == 0
    doc = json.loads(seen.read_text())
    assert doc["event_id"] == ids[0]
    assert schema_helpers.errors(doc, "hooks/post-draft") == []
    assert db.pending_outbox(10) == []


def test_every_configured_hook_runs_for_an_event(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db)
    c1, o1 = appender(tmp_path, "one")
    c2, o2 = appender(tmp_path, "two")
    deliverer(db, leases, hook_set(spec(c1), spec(c2))).run()
    assert len(recorder_lines(o1)) == 1 and len(recorder_lines(o2)) == 1


def test_no_configured_hook_marks_delivered_without_running(db: Store, leases: lz.Leases) -> None:
    seed_drafts(db, 2)
    report = deliverer(db, leases, hook_set()).run()
    assert report.delivered == 2 and report.no_hooks == 2
    assert db.pending_outbox(10) == []


def test_a_failed_hook_leaves_the_row_and_redelivers_with_the_same_event_id(
    db: Store, leases: lz.Leases, clock: Clock, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    flag = tmp_path / "ok"
    out = tmp_path / "events"
    cmd = script(
        tmp_path,
        f"""
doc = json.load(sys.stdin)
open({str(out)!r}, "a").write(doc["event_id"] + "\\n")
sys.exit(0 if os.path.exists({str(flag)!r}) else 1)
""",
    )
    d = deliverer(db, leases, hook_set(spec(cmd)), backoff_base=60.0)
    first = d.run()
    assert first.failed == 1 and first.delivered == 0
    assert [e.event_id for e in db.pending_outbox(10)] == ids
    again = d.run()
    assert again.deferred == 1 and recorder_lines(out) == [ids[0]]  # still backing off
    flag.write_text("x")
    clock.tick(61)
    third = d.run()
    assert third.delivered == 1
    assert recorder_lines(out) == [ids[0], ids[0]]
    assert db.pending_outbox(10) == []


def test_backoff_doubles_and_a_poison_row_goes_dead_without_blocking_others(
    db: Store, leases: lz.Leases, clock: Clock, tmp_path: Path
) -> None:
    ids = seed_drafts(db, 2)
    out = tmp_path / "seen"
    cmd = script(
        tmp_path,
        f"""
doc = json.load(sys.stdin)
open({str(out)!r}, "a").write(doc["event_id"] + "\\n")
sys.exit(1 if doc["event_id"] == {ids[0]!r} else 0)
""",
    )
    d = deliverer(
        db, leases, hook_set(spec(cmd)), max_attempts=3, backoff_base=10.0, backoff_cap=100.0
    )
    r1 = d.run()
    assert r1.delivered == 1 and r1.failed == 1  # the good row did not wait for the bad one
    clock.tick(5)
    assert d.run().deferred == 1
    clock.tick(6)
    r3 = d.run()  # attempt 2 after 10 s
    assert r3.failed == 1
    clock.tick(19)
    assert d.run().deferred == 1  # second backoff is 20 s
    clock.tick(2)
    r5 = d.run()  # attempt 3 = max: dead
    assert r5.dead == 1
    assert db.pending_outbox(10) == []
    assert recorder_lines(out).count(ids[0]) == 3
    assert recorder_lines(out).count(ids[1]) == 1
    clock.tick(10_000)
    assert d.run().delivered == 0 and recorder_lines(out).count(ids[0]) == 3


def test_a_clock_that_stepped_back_cannot_park_a_row_forever(
    db: Store, leases: lz.Leases, clock: Clock, tmp_path: Path
) -> None:
    seed_drafts(db)
    d = deliverer(
        db,
        leases,
        hook_set(spec(script(tmp_path, "sys.exit(1)"))),
        backoff_base=60.0,
        backoff_cap=120.0,
    )
    d.run()
    clock.tick(-86400 * 30)  # the clock jumps a month back
    assert d.run().deferred == 1
    clock.tick(121)
    assert d.run().failed == 1  # retried after at most one cap, not a month


def test_batch_is_bounded_and_the_rest_waits_for_the_next_pass(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db, 7)
    cmd, out = appender(tmp_path)
    d = deliverer(db, leases, hook_set(spec(cmd)), batch=3)
    assert d.run().delivered == 3
    assert len(recorder_lines(out)) == 3
    assert d.run().delivered == 3 and d.run().delivered == 1


def test_a_deadline_stops_new_rows(db: Store, leases: lz.Leases, tmp_path: Path) -> None:
    seed_drafts(db, 4)
    cmd, out = appender(tmp_path)
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0])
    d = deliverer(
        db, leases, hook_set(spec(cmd)), deadline=10.0, monotonic=lambda: next(ticks, 100.0)
    )
    report = d.run()
    assert 1 <= report.delivered < 4


def test_a_hook_timeout_bounds_the_pass_and_is_a_failure(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db)
    cmd = script(tmp_path, "time.sleep(60)")
    start = time.monotonic()
    report = deliverer(db, leases, hook_set(spec(cmd, timeout=1.0))).run()
    assert time.monotonic() - start < 15
    assert report.failed == 1 and len(db.pending_outbox(10)) == 1


def test_a_refused_hook_command_is_a_delivery_failure(db: Store, leases: lz.Leases) -> None:
    seed_drafts(db)
    report = deliverer(db, leases, hook_set(spec("crontab -l"))).run()
    assert report.failed == 1


def test_async_hooks_overlap_and_do_not_serialize_behind_sync_ones(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db)
    stamps = tmp_path / "stamps"
    body = f"""
a = time.monotonic()
time.sleep(1.0)
open({str(stamps)!r}, "a").write(f"{{a}} {{time.monotonic()}}\\n")
"""
    c1 = script(tmp_path, body, "a1.py")
    c2 = script(tmp_path, body, "a2.py")
    start = time.monotonic()
    report = deliverer(db, leases, hook_set(spec(c1, is_async=True), spec(c2, is_async=True))).run()
    elapsed = time.monotonic() - start
    assert report.delivered == 1
    first, second = (tuple(float(x) for x in ln.split()) for ln in recorder_lines(stamps))
    assert max(first[0], second[0]) < min(first[1], second[1])  # intervals overlap
    assert elapsed < 2.5


def test_async_hook_is_still_supervised_by_its_timeout(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db)
    cmd = script(tmp_path, "time.sleep(60)")
    start = time.monotonic()
    report = deliverer(db, leases, hook_set(spec(cmd, timeout=1.0, is_async=True))).run()
    assert time.monotonic() - start < 15 and report.failed == 1


def test_a_held_claim_means_this_pass_does_nothing(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path, clock: Clock
) -> None:
    seed_drafts(db)
    other = Store.open(root, clock=clock.ts)
    try:
        other_leases = lz.Leases(other, clock=lz.Clock(wall=clock.wall, monotonic=clock.monotonic))
        held = other_leases.acquire(hooks.OUTBOX_LEASE)
        cmd, out = appender(tmp_path)
        report = deliverer(db, leases, hook_set(spec(cmd))).run()
        assert report.locked and report.delivered == 0 and not out.exists()
        other_leases.release(held)
        assert deliverer(db, leases, hook_set(spec(cmd))).run().delivered == 1
    finally:
        other.close()


def test_delivery_failure_of_the_log_sink_does_not_lose_the_row(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    cmd, out = appender(tmp_path)
    recorder = hooks.HookRecorder(db, LogWriter(root))
    deliverer(db, leases, hook_set(spec(cmd)), recorder=recorder).run()
    records = [r for r in read_log(root).records if r["event"] == "hook_result"]
    assert records and records[0]["hook"] == "post-draft" and records[0]["exit_code"] == 0
    assert recorder_lines(out) == ids


def test_event_ids_count_per_object_and_hook(db: Store) -> None:
    item_id = mk_item(db)
    rid = mk_round(db, item_id)
    first = hooks.enqueue_attention(
        db, rz.Attention("escalated", "round", rid, {"kind": "session"})
    )
    second = hooks.enqueue_attention(
        db, rz.Attention("escalated", "round", rid, {"kind": "session"})
    )
    assert first.endswith("-post-attention-1") and second.endswith("-post-attention-2")


# --- two processes on one row ---------------------------------------------------------------


def race(root: Path, tmp_path: Path, mutated: bool) -> list[dict[str, Any]]:
    go = tmp_path / "go"
    cmd = script(
        tmp_path,
        f"""
doc = json.load(sys.stdin)
fd = os.open({str(tmp_path / "deliveries")!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
os.write(fd, (doc["event_id"] + "\\n").encode())
time.sleep(1.5)
""",
        "race.py",
    )
    procs = []
    outs = []
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("COV_")}
    for i in range(2):
        out = tmp_path / f"out{i}"
        outs.append(out)
        args = [sys.executable, str(WORKER), str(root), str(go), str(out), cmd]
        if mutated:
            args.append("noclaim")
        procs.append(
            subprocess.Popen(
                args, env={**clean_env, "PYTHONPATH": str(ROOT / "src")}, stdin=subprocess.DEVNULL
            )
        )
    try:
        time.sleep(0.5)
        go.write_text("go")
        for p in procs:
            assert p.wait(timeout=60) == 0
        return [json.loads(o.read_text()) for o in outs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)


def test_two_processes_deliver_one_row_exactly_once(db: Store, root: Path, tmp_path: Path) -> None:
    seed_drafts(db)
    reports = race(root, tmp_path, mutated=False)
    assert len(recorder_lines(tmp_path / "deliveries")) == 1
    assert sorted(r["delivered"] for r in reports) == [0, 1]
    assert any(r["locked"] for r in reports)
    assert db.pending_outbox(10) == []


def test_without_the_claim_the_race_delivers_twice(db: Store, root: Path, tmp_path: Path) -> None:
    """Mutation check: the claim is what makes the test above pass."""
    seed_drafts(db)
    race(root, tmp_path, mutated=True)
    assert len(recorder_lines(tmp_path / "deliveries")) == 2


def test_a_crash_mid_delivery_redelivers_with_the_same_event_id(
    db: Store, root: Path, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    out = tmp_path / "seen"
    hook_pid = tmp_path / "hook.pid"
    cmd = script(
        tmp_path,
        f"""
doc = json.load(sys.stdin)
open({str(hook_pid)!r}, "w").write(str(os.getpid()))
open({str(out)!r}, "a").write(doc["event_id"] + "\\n")
time.sleep(30)
""",
    )
    go = tmp_path / "go"
    go.write_text("go")
    result = tmp_path / "res"
    proc = subprocess.Popen(
        [sys.executable, str(WORKER), str(root), str(go), str(result), cmd],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not out.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert out.exists()
        proc.kill()  # exact handle we started; the worker dies mid-delivery
        proc.wait(timeout=10)
        with Store.open(root) as fresh:
            pending = fresh.pending_outbox(10)
            assert [e.event_id for e in pending] == ids
        with Store.open(root) as fresh:
            cmd2, out2 = appender(tmp_path, "second")
            d = hooks.OutboxDeliverer(fresh, lz.Leases(fresh), hook_set(spec(cmd2)))
            report = d.run()
            assert report.delivered == 1
            assert recorder_lines(out2) == ids
    finally:
        # the orphaned hook of the killed worker: end exactly that PID (verified by its script).
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        _reap_exact(hook_pid, "hook.py", wait=0.1)


# --- pins and hostile stored rows -----------------------------------------------------------


def test_constants_equal_the_schemas() -> None:
    defs = schema_helpers.load_schema("defs")["$defs"]
    assert set(defs["attention_reason"]["enum"]) == set(hooks.ATTENTION_REASONS)
    assert tuple(defs["trigger"]["enum"]) == hooks._TRIGGERS
    assert tuple(defs["hook_name"]["enum"]) == hooks.HOOK_NAMES
    assert tuple(defs["stale_reason"]["enum"]) == hooks._STALE_REASONS
    assert tuple(defs["verdict"]["enum"]) == hooks._VERDICTS
    assert tuple(defs["coverage_status"]["enum"]) == hooks._COVERAGE
    assert set(defs["severity_counts"]["properties"]) == set(hooks._SEVERITIES)
    details = schema_helpers.load_schema("hooks/post-attention")["properties"]["details"]
    assert tuple(details["properties"]["kind"]["oneOf"][0]["enum"]) == hooks._KINDS
    assert tuple(details["properties"]["code"]["oneOf"][0]["enum"]) == hooks._CODES
    assert defs["pr"]["pattern"] == f"^{hooks._PR_RE.pattern}(?![\\s\\S])"
    assert defs["repo_id"]["pattern"] == f"^{sanitize.GRAMMARS['repo_id'].pattern}(?![\\s\\S])"
    assert defs["sha"]["pattern"] == f"^{hooks._SHA_RE.pattern}$"
    assert defs["draft_id"]["pattern"] == f"^{hooks._DRAFT_RE.pattern}$"
    assert defs["actor"]["pattern"] == f"^{hooks._ACTOR_RE.pattern}$"


def test_a_stored_row_with_a_foreign_shape_goes_dead_and_blocks_nothing(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    item_id = mk_item(db)
    db.enqueue_outbox(item_id, "post-draft", {"hook": "post-draft", "extra": "text"})
    seed_drafts(db)  # a second item, a good row
    cmd, out = appender(tmp_path)
    report = deliverer(db, leases, hook_set(spec(cmd))).run()
    assert report.dead == 1 and report.delivered == 1
    assert db.pending_outbox(10) == []
    assert len(recorder_lines(out)) == 1


def test_a_hook_cannot_change_the_stored_document_it_was_given(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    cmd = script(tmp_path, "sys.stdin.read(); open(os.environ['HOME'] + '/x', 'w').write('hi')")
    deliverer(db, leases, hook_set(spec(cmd))).run()
    assert db.pending_outbox(10) == []
    assert ids  # delivered; the stored body has no event_id of its own
    assert "event_id" not in json.loads(
        db.conn.execute("SELECT data FROM events WHERE hook = 'post-draft'").fetchone()[0]
    )


# --- review round 1: hardening ---------------------------------------------------------------


def create_round_after(db: Store, item_id: str, n: int) -> str:
    """A round created after every record written so far (the fake clock stands at 12:00)."""
    rid = f"{item_id}#{n}"
    stamp = "2026-10-02T13:00:00.000000Z"
    db.conn.execute(
        "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at, head_sha, tier,"
        " session_launched) VALUES (?, ?, ?, 'posted', ?, ?, ?, 1, 1)",
        (rid, item_id, n, stamp, stamp, SHA),
    )
    return rid


def move_round_state(db: Store, item_id: str) -> None:
    """Any round state record: it resets the once-per-episode memory of refusals."""
    db.append_event(item_id, "round_state", {"to": "posted"}, round_id=f"{item_id}#1")


def test_enqueue_after_reconcile_does_not_duplicate_round_limit(db: Store, book: rz.Rounds) -> None:
    item_id = make_capped_item(db, book)
    out = refuse(book, item_id)
    assert len(hooks.reconcile_attention(db)) == 1
    assert hooks.enqueue_outcome(db, out) == []
    assert outbox_reasons(db) == ["round_limit"]


def test_enqueue_outcome_twice_enqueues_once(db: Store, book: rz.Rounds) -> None:
    item_id = make_capped_item(db, book)
    out = refuse(book, item_id)
    assert len(hooks.enqueue_outcome(db, out)) == 1
    assert hooks.enqueue_outcome(db, out) == []
    assert outbox_reasons(db) == ["round_limit"]


def test_round_state_moving_does_not_duplicate_round_limit(db: Store, book: rz.Rounds) -> None:
    item_id = make_capped_item(db, book)
    hooks.enqueue_outcome(db, refuse(book, item_id))
    move_round_state(db, item_id)
    again = refuse(book, item_id)
    assert again.logged  # the memory was reset by the round record
    assert hooks.enqueue_outcome(db, again) == []
    assert outbox_reasons(db) == ["round_limit"]


def test_a_round_created_since_allows_a_second_round_limit(db: Store, book: rz.Rounds) -> None:
    item_id = make_capped_item(db, book)
    hooks.enqueue_outcome(db, refuse(book, item_id))
    create_round_after(db, item_id, 2)
    move_round_state(db, item_id)
    db.conn.execute("UPDATE items SET state = 'posted' WHERE id = ?", (item_id,))
    out = refuse_at(book, item_id, max_rounds=2)
    assert len(hooks.enqueue_outcome(db, out)) == 1
    assert outbox_reasons(db) == ["round_limit", "round_limit"]


def refuse_at(book: rz.Rounds, item_id: str, max_rounds: int) -> rz.NotCreated:
    item = book.items.get(item_id)
    out = book.create(
        item_id,
        "re_request",
        expect_item_state=item.state,
        expect_item_rev=item.rev,
        head_sha=SHA,
        base_ref="main",
        tier=1,
        tier_reasons=("lines_medium",),
        max_rounds=max_rounds,
    )
    assert isinstance(out, rz.NotCreated), out
    return out


def failing_run(spec_: hooks.HookSpec, *_a: Any, **_k: Any) -> hooks.HookRun:
    return hooks.HookRun(spec_.name, "exited", 1, 0, False, spec_.is_async)


def test_default_attempts_reach_the_hour_cap_and_die_on_the_twelfth(
    db: Store, leases: lz.Leases, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = seed_drafts(db)
    monkeypatch.setattr(hooks, "run_hook", failing_run)
    d = deliverer(db, leases, hook_set(spec("true")))
    assert d.max_attempts == 12
    for attempt in range(1, 12):
        assert d.run().failed == 1
        delay = min(3600.0, 60.0 * 2 ** (attempt - 1))
        stamp = d._state(ids[0])["not_before"]
        assert hooks._parse_stamp(stamp) == clock.now + timedelta(seconds=delay)
        clock.tick(3601)
    assert d.run().dead == 1
    assert db.pending_outbox(10) == []


@pytest.mark.parametrize("bad", ["a\u2028b", "a\u0085b", "a\u202eb", "a\u200bb", "a\u2029b"])
@pytest.mark.parametrize("flag", [True, False])
def test_unicode_control_format_and_separator_characters_are_refused(bad: str, flag: bool) -> None:
    with pytest.raises(hooks.HookConfigError):
        hooks.check_command(f"echo {bad}", flag=flag)


def test_multibyte_text_is_accepted_and_the_limit_counts_utf8_bytes() -> None:
    assert hooks.check_command("echo café 日本") == "echo café 日本"
    limit = hooks.MAX_COMMAND_LENGTH
    hooks.check_command("e" * limit)
    with pytest.raises(hooks.HookConfigError):
        hooks.check_command("é" * (limit // 2 + 1))  # 2 bytes each, over the byte limit
    hooks.check_command("é" * (limit // 2))


def test_config_commands_may_hold_a_tab_and_newlines_but_flags_no_newline() -> None:
    hooks.check_command("a\tb\nc")
    with pytest.raises(hooks.HookConfigError):
        hooks.check_command("a\nb", flag=True)
    hooks.check_command("a\tb", flag=True)


def test_the_deliverer_is_reusable_after_a_lost_lease(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db)
    cmd, out = appender(tmp_path)
    d = deliverer(db, leases, hook_set(spec(cmd)))
    d.cancel.set()  # what a lost lease leaves behind
    assert d.run().delivered == 1
    assert len(recorder_lines(out)) == 1


def test_failure_reason_must_be_in_the_schema_enum(db: Store) -> None:
    item_id = mk_item(db)
    rid = mk_round(db, item_id)
    good = rz.Attention("failed", "round", rid, {"failure_reason": "expired", "retryable": False})
    assert hooks.attention_body(db, good)["details"]["failure_reason"] == "expired"
    bad = rz.Attention("failed", "round", rid, {"failure_reason": "banana"})
    with pytest.raises(hooks.HookConfigError):
        hooks.attention_body(db, bad)


def test_failure_reasons_equal_the_schema() -> None:
    defs = schema_helpers.load_schema("defs")["$defs"]
    assert tuple(defs["failure_reason"]["enum"]) == hooks._FAILURE_REASONS


def test_deferred_rows_do_not_consume_the_scan_window(
    db: Store, leases: lz.Leases, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = seed_drafts(db, 4)
    failing = set(ids[:2])

    def run(spec_: hooks.HookSpec, payload: Any, **_k: Any) -> hooks.HookRun:
        code = 1 if payload["event_id"] in failing else 0
        return hooks.HookRun(spec_.name, "exited", code, 0, False, spec_.is_async)

    monkeypatch.setattr(hooks, "run_hook", run)
    d = deliverer(db, leases, hook_set(spec("true")), scan=2, batch=2)
    first = d.run()
    assert first.failed == 2
    second = d.run()  # rows 1 and 2 are in backoff; rows 3 and 4 are past the scan window
    assert second.delivered == 2 and second.deferred == 2
    assert [e.event_id for e in db.pending_outbox(10)] == ids[:2]


def test_an_exception_in_the_loop_cancels_an_async_hook_and_returns_promptly(
    db: Store, leases: lz.Leases, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_drafts(db, 2)
    cmd = script(tmp_path, "sys.stdin.read()\ntime.sleep(25)")
    d = deliverer(db, leases, hook_set(spec(cmd, timeout=25.0, is_async=True)))
    real = d._due
    calls: list[str] = []

    def due(row: Any, now: Any) -> bool:
        calls.append(row.event_id)
        if len(calls) == 2:
            time.sleep(0.5)  # let the first hook start
            raise RuntimeError("boom")
        return real(row, now)

    monkeypatch.setattr(d, "_due", due)
    start = time.monotonic()
    with pytest.raises(RuntimeError):
        d.run()
    assert time.monotonic() - start < 15
    assert d._claim() is not None  # the lease was released


def test_an_unexpected_exception_in_a_sync_hook_is_a_failed_run_and_blocks_nothing(
    db: Store, leases: lz.Leases, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = seed_drafts(db, 3)

    def run(spec_: hooks.HookSpec, payload: Any, **_k: Any) -> hooks.HookRun:
        if payload["event_id"] == ids[0]:
            raise ValueError("surprise")
        return hooks.HookRun(spec_.name, "exited", 0, 0, False, spec_.is_async)

    monkeypatch.setattr(hooks, "run_hook", run)
    d = deliverer(db, leases, hook_set(spec("true")))
    report = d.run()
    assert report.failed == 1 and report.delivered == 2
    assert [e.event_id for e in db.pending_outbox(10)] == [ids[0]]
    assert d._state(ids[0])["attempts"] == 1


def test_a_failing_recorder_cannot_abort_other_rows(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    seed_drafts(db, 2)

    class Boom(hooks.HookRecorder):
        calls = 0

        def record(self, *_a: Any, **_k: Any) -> None:
            Boom.calls += 1
            if Boom.calls == 1:
                raise RuntimeError("sink")

    cmd, out = appender(tmp_path)
    d = deliverer(db, leases, hook_set(spec(cmd)), recorder=Boom())
    report = d.run()
    assert report.delivered == 1 and report.failed == 1 and len(recorder_lines(out)) == 2
    assert len(db.pending_outbox(10)) == 1  # the guarded row stays pending for the next pass


@pytest.mark.parametrize("bad", ["x", "1e999", "null", "[1]", "-3", "true", "2.5", "{}"])
def test_a_corrupt_attempts_value_is_treated_as_none(
    db: Store, leases: lz.Leases, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    ids = seed_drafts(db)
    monkeypatch.setattr(hooks, "run_hook", failing_run)
    key = hooks.outbox_meta_key(ids[0])
    db.conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
        (key, '{"attempts": ' + bad + "}", db.now()),
    )
    d = deliverer(db, leases, hook_set(spec("true")))
    assert d.run().failed == 1
    assert d._state(ids[0])["attempts"] == 1


@pytest.mark.parametrize("bad", ['"x"', "1e999", "null", "[1]", "-3", "true", "5", "{}"])
def test_a_corrupt_not_before_value_does_not_park_or_crash(
    db: Store, leases: lz.Leases, tmp_path: Path, bad: str
) -> None:
    ids = seed_drafts(db)
    db.conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
        (hooks.outbox_meta_key(ids[0]), '{"attempts": 1, "not_before": ' + bad + "}", db.now()),
    )
    cmd, out = appender(tmp_path)
    assert deliverer(db, leases, hook_set(spec(cmd))).run().delivered == 1


def test_a_corrupt_meta_document_is_ignored(db: Store, leases: lz.Leases, tmp_path: Path) -> None:
    ids = seed_drafts(db)
    for value in ("[1]", "not json", '"x"'):
        db.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
            (hooks.outbox_meta_key(ids[0]), value, db.now()),
        )
        d = deliverer(db, leases, hook_set(spec("exit 1")))
        assert d.run().failed == 1
        db.conn.execute("DELETE FROM meta WHERE key = ?", (hooks.outbox_meta_key(ids[0]),))


def test_exit_zero_output_between_the_old_and_the_new_cap_is_accepted(tmp_path: Path) -> None:
    assert hooks.STDOUT_CAP == 32 * 1024 * 1024
    cmd = script(tmp_path, "sys.stdout.write('x' * (300 * 1024))")
    run = hooks.run_hook(spec(cmd), pre_payload(), object_type="round", object_id="rw-aaaaaaaa#1")
    assert run.ok and run.outcome == "exited"


def test_reconcile_skips_a_bad_candidate_with_a_warning_and_continues(
    db: Store, root: Path, book: rz.Rounds, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_item = make_capped_item(db, book)
    refuse(book, bad_item)
    other = mk_item(db, 2)
    held = mk_round(db, other, 1, "queued")
    db.conn.execute(
        "UPDATE rounds SET queue_reason = 'held', escalations = 1 WHERE id = ?", (held,)
    )
    real = hooks.enqueue_attention

    def flaky(store: Store, attention: rz.Attention) -> str:
        if attention.object_id == bad_item:
            raise hooks.HookConfigError("corrupt row")
        return real(store, attention)

    monkeypatch.setattr(hooks, "enqueue_attention", flaky)
    log = tmp_path_log(root)
    made = hooks.reconcile_attention(db, recorder=hooks.HookRecorder(writer=log))
    assert len(made) == 1 and made[0].startswith(held)
    records = [json.loads(line) for line in (root / "log.jsonl").read_text().splitlines()]
    assert any(r.get("event") == "warning" and r["code"] == "reconcile_skipped" for r in records)


def tmp_path_log(root: Path) -> LogWriter:
    return LogWriter(root)


# --- notification templates (#47, D-25) ----------------------------------------------------------

DRAFT_TEMPLATE = "draft {{pr}} r{{n}} t{{tier}}"


def tap(tmp_path: Path, name: str = "tap") -> tuple[str, Path]:
    """A hook that appends its raw stdin, its argv and its environment (JSON lines) to a file."""
    out = tmp_path / f"{name}.out"
    cmd = script(
        tmp_path,
        f"""
raw = sys.stdin.read()
rec = {{"raw": raw, "argv": sys.argv, "env": dict(os.environ)}}
open({str(out)!r}, "a").write(json.dumps(rec) + "\\n")
""",
        f"{name}.py",
    )
    return cmd, out


def taps(out: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in recorder_lines(out)]


def enqueue_mutated_draft(db: Store, **changes: Any) -> str:
    """A post-draft row whose stored body holds ``changes`` (the delivery pass does not re-check
    field grammars, so this is how a value outside the renderer's character set gets there)."""
    item_id = mk_item(db)
    rid = mk_round(db, item_id)
    row = it.Items(db).get(item_id)
    rnd = rz.Rounds(db, lz.Leases(db), it.Items(db)).get(rid)
    body = hooks.post_draft_body(
        row, rnd, draft_id=DRAFT, verdict="comment", severity_counts=None, coverage_status=None
    )
    body.update(changes)
    return db.enqueue_outbox(item_id, "post-draft", body, round_id=rid)


def warnings_of(root: Path) -> list[dict[str, Any]]:
    return [r for r in read_log(root).records if r["event"] == "warning"]


def test_without_a_template_the_payload_is_the_0x_bytes(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    cmd, out = tap(tmp_path)
    stored = dict(db.pending_outbox(10)[0].payload, event_id=ids[0])
    deliverer(db, leases, hook_set(spec(cmd)), templates={}).run()
    expected = json.dumps(stored, ensure_ascii=True, separators=(",", ":")) + "\n"
    (seen,) = taps(out)
    assert seen["raw"] == expected
    assert "text" not in json.loads(seen["raw"])


def test_a_template_adds_text_to_every_entry_of_its_hook_only(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    ids = seed_drafts(db)
    attention = hooks.enqueue_attention(db, rz.Attention("round_limit", "item", mk_item(db, 5)))
    c1, o1 = tap(tmp_path, "one")
    c2, o2 = tap(tmp_path, "two")
    c3, o3 = tap(tmp_path, "three")
    hs = hook_set(spec(c1), spec(c2, is_async=True), spec(c3, name="post-attention"))
    deliverer(db, leases, hs, templates={"post-draft": DRAFT_TEMPLATE}).run()
    for out in (o1, o2):
        (seen,) = taps(out)
        doc = json.loads(seen["raw"])
        assert doc["text"] == f"draft {REPO}#1 r1 t1" and doc["event_id"] == ids[0]
        assert schema_helpers.errors(doc, "hooks/post-draft") == []
    (other,) = taps(o3)
    assert json.loads(other["raw"])["event_id"] == attention
    assert "text" not in json.loads(other["raw"])


def test_the_text_is_in_no_argv_env_outbox_row_or_log(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path
) -> None:
    seed_drafts(db)
    cmd, out = tap(tmp_path)
    failing = script(tmp_path, "sys.stdin.read(); sys.exit(3)", "fail.py")
    recorder = hooks.HookRecorder(db, LogWriter(root))
    d = deliverer(
        db,
        leases,
        hook_set(spec(cmd), spec(failing)),
        recorder=recorder,
        templates={"post-draft": "UNIQUE-{{head_sha}}-TEXT"},
    )
    assert d.run().failed == 1  # the row stays queued: inspect it
    needle = "UNIQUE-" + SHA + "-TEXT"
    (seen,) = taps(out)
    assert needle in seen["raw"]
    assert needle not in json.dumps(seen["argv"]) and needle not in json.dumps(seen["env"])
    assert all("text" not in e.payload for e in db.pending_outbox(10))
    tables = [r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    dump = "".join(
        json.dumps(
            [tuple(r) for r in db.conn.execute(f"SELECT * FROM {t}").fetchall()], default=str
        )
        for t in tables
    )
    assert needle not in dump
    for name in ("log.jsonl", "audit.jsonl"):
        path = root / name
        assert not path.exists() or needle not in path.read_text()


def test_a_charset_failure_sends_the_default_text_and_warns_once(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path
) -> None:
    ev = enqueue_mutated_draft(db, repo="a b")
    cmd, out = tap(tmp_path)
    recorder = hooks.HookRecorder(writer=LogWriter(root))
    d = deliverer(
        db, leases, hook_set(spec(cmd), spec(cmd)), recorder=recorder,
        templates={"post-draft": "{{repo}}"},
    )  # fmt: skip
    report = d.run()
    assert report.delivered == 1 and report.failed == 0 and db.pending_outbox(10) == []
    docs = [json.loads(s["raw"]) for s in taps(out)]
    assert len(docs) == 2 and {d_["event_id"] for d_ in docs} == {ev}
    assert (
        docs[0]["text"]
        == f"review-watch: draft ready on {REPO}#1 (round 1, tier 1, verdict comment)"
    )
    (warn,) = warnings_of(root)  # once per event and attempt, not per entry
    assert warn["code"] == "template_fallback" and warn["key"] == "post-draft:charset"


def test_a_result_over_the_cap_falls_back_with_too_long(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path
) -> None:
    enqueue_mutated_draft(db, repo="h.example/" + "a" * 200)
    cmd, out = tap(tmp_path)
    d = deliverer(
        db, leases, hook_set(spec(cmd)), recorder=hooks.HookRecorder(writer=LogWriter(root)),
        templates={"post-draft": "{{repo}}" * 32},
    )  # fmt: skip
    assert d.run().delivered == 1
    assert json.loads(taps(out)[0]["raw"])["text"].startswith("review-watch: draft ready")
    assert [w["key"] for w in warnings_of(root)] == ["post-draft:too_long"]


def test_a_failing_default_sends_null_text_and_still_delivers(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path
) -> None:
    enqueue_mutated_draft(db, pr="a b")
    cmd, out = tap(tmp_path)
    d = deliverer(
        db, leases, hook_set(spec(cmd)), recorder=hooks.HookRecorder(writer=LogWriter(root)),
        templates={"post-draft": "{{pr}}"},
    )  # fmt: skip
    assert d.run().delivered == 1
    doc = json.loads(taps(out)[0]["raw"])
    assert doc["text"] is None
    good = {**doc, "pr": f"{REPO}#1", "repo": REPO}  # only the stored values were hostile
    assert schema_helpers.errors(good, "hooks/post-draft") == []
    assert [w["key"] for w in warnings_of(root)] == ["post-draft:default_failed"]


def test_an_unexpected_render_error_is_an_internal_fallback(
    db: Store, leases: lz.Leases, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_drafts(db)
    cmd, out = tap(tmp_path)
    real = hooks.noticetext.render
    calls: list[str] = []

    def flaky(compiled: Any, payload: Any) -> str:
        calls.append("x")
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(compiled, payload)

    monkeypatch.setattr(hooks.noticetext, "render", flaky)
    d = deliverer(
        db, leases, hook_set(spec(cmd)), recorder=hooks.HookRecorder(writer=LogWriter(root)),
        templates={"post-draft": DRAFT_TEMPLATE},
    )  # fmt: skip
    assert d.run().delivered == 1
    assert json.loads(taps(out)[0]["raw"])["text"].startswith("review-watch: draft ready")
    assert [w["key"] for w in warnings_of(root)] == ["post-draft:internal"]


def test_a_retry_renders_again_with_the_same_event_id_and_each_attempt_warns(
    db: Store, leases: lz.Leases, clock: Clock, root: Path, tmp_path: Path
) -> None:
    enqueue_mutated_draft(db, repo="a b")
    flag = tmp_path / "ok"
    out = tmp_path / "attempts"
    cmd = script(
        tmp_path,
        f"""
doc = json.load(sys.stdin)
open({str(out)!r}, "a").write(json.dumps([doc["event_id"], doc["text"]]) + "\\n")
sys.exit(0 if os.path.exists({str(flag)!r}) else 1)
""",
    )
    rec = hooks.HookRecorder(writer=LogWriter(root))
    first = deliverer(
        db, leases, hook_set(spec(cmd)), recorder=rec, templates={"post-draft": "{{repo}}"}
    )
    assert first.run().failed == 1
    flag.write_text("x")
    clock.tick(61)
    # a config change between the attempts: a new template that renders
    later = deliverer(
        db, leases, hook_set(spec(cmd)), recorder=rec, templates={"post-draft": "{{event_id}}"}
    )
    assert later.run().delivered == 1
    (a, b) = [json.loads(line) for line in recorder_lines(out)]
    assert a[0] == b[0] and a[1].startswith("review-watch: ") and b[1] == b[0]
    assert [w["key"] for w in warnings_of(root)] == ["post-draft:charset"]


@pytest.mark.parametrize(
    "templates",
    [{"pre-round": "x"}, {"post-draft": "{{reason}}"}, {"post-draft": ""}, {"nope": "x"}],
)
def test_the_deliverer_refuses_a_bad_template_map(
    db: Store, leases: lz.Leases, templates: dict[str, str]
) -> None:
    with pytest.raises(hooks.HookConfigError):
        deliverer(db, leases, hook_set(), templates=templates)


def test_text_is_added_for_attention_and_post_post_payloads_too(
    db: Store, leases: lz.Leases, tmp_path: Path
) -> None:
    item_id = mk_item(db)
    rid = mk_round(db, item_id)
    hooks.enqueue_attention(db, rz.Attention("escalated", "round", rid, {"kind": "session"}))
    row = it.Items(db).get(item_id)
    rnd = rz.Rounds(db, lz.Leases(db), it.Items(db)).get(rid)
    hooks.enqueue_post_post(
        db, row, rnd, actor="human:al", decision_ids=[], review_id=None,
        automatic=False, reanchored=False, edited=False,
    )  # fmt: skip
    ca, oa = tap(tmp_path, "att")
    cp, op = tap(tmp_path, "pp")
    deliverer(
        db,
        leases,
        hook_set(spec(ca, name="post-attention"), spec(cp, name="post-post")),
        templates={
            "post-attention": "{{reason}} {{details.kind}} {{details.waiting}}|",
            "post-post": "{{actor}} [{{review_id}}] {{edited}}",
        },
    ).run()
    att = json.loads(taps(oa)[0]["raw"])
    assert att["text"] == "escalated session |"
    assert schema_helpers.errors(att, "hooks/post-attention") == []
    post = json.loads(taps(op)[0]["raw"])
    assert post["text"] == "human:al [] false"
    assert schema_helpers.errors(post, "hooks/post-post") == []
