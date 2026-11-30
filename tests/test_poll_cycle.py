"""The full poll cycle (#28): ordering, round creation, launch, finalize, hooks and the log, through
the real CLI, the real gateway and the fakes of forgectl, review-run, pr-comment and jobsctl."""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from review_watch import dailylimit, finalize, hooks, launch, logsync, poll, staleness
from review_watch.config import load_config
from review_watch.leases import Leases
from review_watch.log import read_log
from review_watch.store import Store
from tests import fakes_forgectl as ff
from tests import fakes_jobsctl as fj
from tests import fakes_pr_comment as fpc
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.launch_harness import labels
from tests.pollharness import Cli, write_config
from tests.schema_helpers import assert_valid
from tests.test_poll import GH, GH_PR, fix, install

SHA = ff.SHA


@pytest.fixture(autouse=True)
def shell_for_hooks(tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hooks run through ``sh -c``; the PATH holds only the fakes, so ``sh`` alone is added."""
    bindir = tmp_path / "shbin"
    bindir.mkdir()
    (bindir / "sh").symlink_to("/bin/sh")
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}:{bindir}")


class World:
    """One configured account with the four fake tools on PATH."""

    def __init__(
        self,
        tmp_path: Path,
        tools: Toolbox,
        capsys: pytest.CaptureFixture[str],
        *,
        extra: str = "",
        prs: list[dict[str, Any]] | None = None,
        jobsctl: bool = False,
    ) -> None:
        self.tmp = tmp_path
        self.out = tmp_path / "hook-out.jsonl"
        self.config = write_config(
            tmp_path / "config.yaml",
            [GH],
            f"jobs:\n  use_jobsctl: {'auto' if jobsctl else 'false'}\n" + extra,
        )
        self.rw = Cli(capsys, self.config)
        self.forge = install(tools, ff.world(prs=prs if prs is not None else [ff.snapshot(GH_PR)]))
        self.rr = fr.install(tools, fr.world())
        self.pc = fpc.install(tools, fpc.world())
        self.jc = fj.install(tools, fj.world()) if jobsctl else None

    # -- driving ---------------------------------------------------------------------------

    def poll(self, *extra: str, code: int = 0) -> dict[str, Any]:
        got, doc = self.rw.json("poll", *extra)
        assert got == code, doc
        if code == 0:
            assert_valid(doc, "cli/poll")
        return doc  # type: ignore[no-any-return]

    def hook_events(self) -> list[dict[str, Any]]:
        if not self.out.exists():
            return []
        return [json.loads(x) for x in self.out.read_text().splitlines() if x.strip()]

    def row(self, sql: str, *args: Any) -> Any:
        with Store.open() as store:
            return store.conn.execute(sql, args).fetchone()

    def rounds(self) -> list[dict[str, Any]]:
        with Store.open() as store:
            cur = store.conn.execute("SELECT * FROM rounds ORDER BY item_id, n")
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    def calls(self, tool: FakeTool, command: str) -> list[Any]:
        return [c for c in tool.calls if c.extra.get("command") == command]

    def finish_run(self, state: str = "done", **kw: Any) -> str:
        """The running round's run ends (``done`` with its draft, by default)."""
        (rnd,) = self.rounds()
        run = fr.run(
            rnd["run_id"],
            pr=GH_PR,
            state=state,
            labels=labels(rnd["item_id"], rnd["n"]),
            head_sha=SHA,
            **kw,
        )
        rid = rnd["run_id"]
        drafts = {rid: fr.draft(rid, GH_PR, SHA)} if state == "done" else {}
        self.rr.set_scenario(fr.world(overlay={rid: run}, drafts=drafts))
        return str(rnd["id"])


def py_hook(path: Path, body: str) -> str:
    """A hook command: a Python script (the tests' PATH holds only the fakes, no ``cat``)."""
    path.write_text(body)
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(path))}"


def hook_config(out: Path, name: str = "post-draft") -> str:
    cmd = py_hook(
        out.with_suffix(f".{name}.py"),
        f"import sys\nopen({str(out)!r}, 'a').write(sys.stdin.read() + '\\n')\n",
    )
    return f"hooks:\n  {name}:\n    - cmd: {json.dumps(cmd)}\n"


@pytest.fixture
def world(tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]) -> World:
    out = tmp_path / "hook-out.jsonl"
    return World(tmp_path, fake_tools, capsys, extra=hook_config(out))


# --- the happy path: the 0.1 milestone -------------------------------------------------------


def test_a_review_request_becomes_a_draft_and_a_hook_fires(world: World) -> None:
    first = world.poll()
    assert (first["new_items"], first["started"], first["queued"]) == (1, 1, 0)
    (rnd,) = world.rounds()
    assert rnd["state"] == "running" and rnd["trigger"] == "first_sight" and rnd["attempt"] == 1
    assert rnd["head_sha"] == SHA and rnd["base_ref"] == "main"
    assert len(world.calls(world.rr, "run")) == 1
    world.finish_run()
    second = world.poll()
    assert second["finalized"] == 1 and second["started"] == 0
    (done,) = world.rounds()
    assert done["state"] == "drafted"
    (event,) = world.hook_events()
    assert event["hook"] == "post-draft" and event["draft_id"]
    code, doc = world.rw.json("show", "--draft", done["item_id"])
    assert code == 0 and doc["draft_id"] == event["draft_id"]
    third = world.poll()
    assert (third["finalized"], third["started"]) == (0, 0)
    assert len(world.hook_events()) == 1  # delivered once


def test_the_poll_passes_the_configured_templates_to_the_hook(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "hook-out.jsonl"
    extra = hook_config(out) + 'templates:\n  post-draft: "draft {{pr}}"\n'
    world = World(tmp_path, fake_tools, capsys, extra=extra)
    world.poll()
    world.finish_run()
    world.poll()
    (event,) = world.hook_events()
    assert event["text"] == f"draft {event['pr']}"


def test_a_round_finalized_by_show_is_picked_up_by_the_next_poll(world: World) -> None:
    world.poll()
    world.finish_run()
    (rnd,) = world.rounds()
    code, doc = world.rw.json("show", rnd["item_id"])
    assert code == 0, doc
    assert_valid(doc, "cli/show")
    assert doc["finalize"] == "done" and doc["round"]["state"] == "drafted"
    assert world.hook_events() == []  # show queues the hook, it does not fire it
    report = world.poll()
    assert report["finalized"] == 0  # already done by show
    (event,) = world.hook_events()
    assert event["hook"] == "post-draft"
    assert world.poll()["finalized"] == 0 and len(world.hook_events()) == 1


def test_show_no_refresh_does_not_finalize(world: World) -> None:
    world.poll()
    world.finish_run()
    (rnd,) = world.rounds()
    code, doc = world.rw.json("show", "--no-refresh", rnd["item_id"])
    assert code == 0 and doc["finalize"] == "skipped" and doc["round"]["state"] == "running"


def test_show_prints_the_stored_row_when_the_round_is_busy(world: World) -> None:
    world.poll()
    world.finish_run()
    (rnd,) = world.rounds()
    with Store.open() as store:
        held = Leases(store).acquire(f"round:{rnd['id']}")
        code, doc = world.rw.json("show", rnd["item_id"])
        Leases(store).release(held)
    assert code == 0 and doc["finalize"] == "busy" and doc["round"]["state"] == "running"


# --- the order of the cycle ------------------------------------------------------------------


def test_the_cycle_runs_its_steps_in_the_documented_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def spy(owner: Any, name: str, label: str) -> None:
        real = getattr(owner, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            seen.append(label)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    spy(finalize.Finalizer, "finalize_active", "finalize")
    spy(staleness, "apply_pr_read", "pr_reads")
    spy(staleness.Closer, "settle", "closure")
    spy(poll.Starter, "run", "create_rounds")
    spy(dailylimit.DailyLimit, "settle", "daily_limit")
    spy(launch.Launcher, "launch_queued", "launch")
    spy(hooks, "reconcile_attention", "reconcile")
    spy(hooks.OutboxDeliverer, "run", "deliver")
    spy(logsync, "copy_events", "log")
    spy(poll, "persist", "persist")
    world.poll()  # creates the item, its round and the launch
    world.poll()  # a round in progress: its PR is read
    assert seen[:8] == [
        "finalize", "closure", "create_rounds", "daily_limit", "launch", "persist",
        "reconcile", "deliver",
    ]  # fmt: skip
    second = seen[seen.index("log") + 1 :]
    assert second.index("finalize") < second.index("pr_reads") < second.index("closure")
    assert second.index("closure") < second.index("create_rounds") < second.index("daily_limit")
    assert second.index("daily_limit") < second.index("launch") < second.index("persist")
    assert second.index("persist") < second.index("reconcile") < second.index("deliver")
    assert second.index("deliver") < second.index("log")


def test_the_preview_finalizes_but_creates_launches_cancels_and_fires_nothing(
    world: World,
) -> None:
    world.poll("--no-start")  # records the item only
    assert world.rounds() == [] and world.calls(world.rr, "run") == []
    world.poll()  # the full cycle starts it
    world.finish_run()
    report = world.poll("--no-start")
    assert report["finalized"] == 1 and report["started"] == 0
    assert world.rounds()[0]["state"] == "drafted"
    assert world.hook_events() == []  # the preview fires no hook
    world.poll()
    assert len(world.hook_events()) == 1


# --- held rounds and creation ----------------------------------------------------------------


def hook_script(tmp_path: Path, name: str, body: str) -> str:
    return py_hook(tmp_path / name, "import sys\nsys.stdin.read()\n" + body + "\n")


def test_a_held_round_is_not_submitted(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = hook_script(tmp_path, "escalate.py", "sys.exit(13)")
    out = tmp_path / "hook-out.jsonl"
    extra = f"hooks:\n  pre-round:\n    - cmd: {json.dumps(gate)}\n" + hook_config(
        out, "post-attention"
    ).removeprefix("hooks:\n")
    w = World(tmp_path, fake_tools, capsys, extra=extra)
    report = w.poll()
    assert (report["new_items"], report["started"], report["queued"]) == (1, 0, 1)
    (rnd,) = w.rounds()
    assert rnd["state"] == "queued" and rnd["queue_reason"] == "held"
    assert w.calls(w.rr, "run") == []
    again = w.poll()
    assert again["started"] == 0 and w.calls(w.rr, "run") == []
    attention = [e for e in w.hook_events() if e["reason"] == "escalated"]
    assert len(attention) == 1 and attention[0]["details"]["kind"] == "pre_round"


def test_a_vetoed_item_is_skipped_and_not_asked_again(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = tmp_path / "asked"
    gate = hook_script(tmp_path, "veto.py", f"open({str(asked)!r}, 'a').write('x')\nsys.exit(1)")
    w = World(
        tmp_path, fake_tools, capsys, extra=f"hooks:\n  pre-round:\n    - cmd: {json.dumps(gate)}\n"
    )
    w.poll()
    w.poll()
    assert w.rounds() == [] and w.calls(w.rr, "run") == []
    assert asked.read_text().count("x") == 1
    item = w.row("SELECT state, skip_reason FROM items")
    assert tuple(item) == ("skipped", "hook_veto")


def test_the_creation_tier_comes_from_the_files_read_and_fails_closed(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    w = World(tmp_path, fake_tools, capsys)
    w.poll()
    assert (w.rounds()[0]["tier"], w.rounds()[0]["tier_reasons"]) == (0, "[]")
    # a failed read: tier 3, input_missing, and the round is still created
    other = "github.com/acme/widgets#8"
    fault = ff.fault(command="files", pr=other, error=ff.error("upstream_error"))
    w.forge.set_scenario(
        fix(ff.world(prs=[ff.snapshot(GH_PR), ff.snapshot(other)], faults=[fault]))
    )
    w.poll()
    failed = [r for r in w.rounds() if r["tier"] == 3]
    assert len(failed) == 1 and json.loads(failed[0]["tier_reasons"]) == ["input_missing"]


def test_a_head_that_moved_between_the_reads_is_tier_3(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    moved = "d" * 40
    world_doc = ff.world(
        prs=[ff.snapshot(GH_PR)], files={GH_PR: ff.files_doc(GH_PR, head_sha=moved)}
    )
    w = World(tmp_path, fake_tools, capsys, prs=[ff.snapshot(GH_PR)])
    w.forge.set_scenario(fix(world_doc))
    w.poll()
    (rnd,) = w.rounds()
    assert rnd["tier"] == 3 and json.loads(rnd["tier_reasons"]) == ["input_missing"]


def test_an_author_rule_stops_the_round_before_it_exists(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    author = f"{GH}:u-{ff.ME}"
    w = World(tmp_path, fake_tools, capsys)
    snap = ff.snapshot(GH_PR)
    author_id = snap["author"]["id"]
    w.config.write_text(
        w.config.read_text() + f"authors:\n  '{GH}:{author_id}':\n    start: skip\n"
    )
    del author
    report = w.poll()
    assert report["started"] == 0 and w.rounds() == []


def test_two_instances_at_the_cap_create_one_round_and_one_attention(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "hook-out.jsonl"
    asked = [ff.request(ff.ME, instance="RRE_a"), ff.request(ff.ME, instance="RRE_b")]
    w = World(
        tmp_path,
        fake_tools,
        capsys,
        extra="max_rounds: 1\n" + hook_config(out, "post-attention"),
        prs=[ff.snapshot(GH_PR, requested=asked)],
    )
    report = w.poll()
    assert report["new_items"] == 2 and len(w.rounds()) == 1
    w.poll()
    attention = [e for e in w.hook_events() if e["reason"] == "round_limit"]
    assert len(attention) == 1  # once per item, not per cycle
    log = [r for r in read_log().records if r["event"] == "round_not_created"]
    assert [r["reason"] for r in log] == ["round_limit"]


# --- launching -------------------------------------------------------------------------------


def test_a_launch_slot_held_by_another_process_defers_the_start(world: World) -> None:
    with Store.open() as store:
        slot = Leases(store).acquire("launch-slot")
        report = world.poll()
        assert report["started"] == 0 and report["queued"] == 1
        Leases(store).release(slot)
    assert world.rounds()[0]["state"] == "queued"
    assert world.poll()["started"] == 1


def test_an_unsupported_review_run_blocks_the_launch_but_not_the_cycle(world: World) -> None:
    world.rr.set_scenario(fr.world(version="0.99.0"))
    report = world.poll()
    assert report["started"] == 0 and report["errors"] == []  # discovery, finalize, gate ran
    (rnd,) = world.rounds()
    assert (rnd["state"], rnd["queue_reason"], rnd["attempt"]) == ("queued", "submit_failed", 0)
    assert world.calls(world.rr, "run") == []
    assert len(world.calls(world.rr, "--version")) == 1
    world.rr.set_scenario(fr.world())
    with Store.open() as store:
        store.conn.execute("UPDATE rounds SET not_before = '2020-01-01T00:00:00.000000Z'")
    assert world.poll()["started"] == 1


def test_a_retry_wait_round_waits_for_not_before_then_starts(world: World) -> None:
    world.poll("--no-start")
    with Store.open() as store:
        item = store.conn.execute("SELECT id FROM items").fetchone()[0]
    world.rr.set_scenario(fr.scenario("envelope_retryable"))
    world.poll()
    (rnd,) = world.rounds()
    assert rnd["state"] == "queued" and rnd["queue_reason"] == "retry_wait" and item
    assert world.poll()["started"] == 0  # not due yet
    with Store.open() as store:
        store.conn.execute("UPDATE rounds SET not_before = '2020-01-01T00:00:00.000000Z'")
    world.rr.set_scenario(fr.world())
    report = world.poll()
    assert report["started"] == 1 and world.rounds()[0]["state"] == "running"


def test_the_daily_limit_settles_before_the_launch_and_holds_the_rest(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    prs = [ff.snapshot(GH_PR), ff.snapshot("github.com/acme/widgets#8")]
    out = tmp_path / "hook-out.jsonl"
    w = World(
        tmp_path,
        fake_tools,
        capsys,
        extra="limits:\n  rounds_per_day: 1\n" + hook_config(out, "post-attention"),
        prs=prs,
    )
    report = w.poll()
    assert (report["started"], report["queued"]) == (1, 1)
    states = sorted((r["state"], r["queue_reason"]) for r in w.rounds())
    assert states == [("queued", "daily_limit"), ("running", None)]
    attention = [e for e in w.hook_events() if e["reason"] == "daily_limit"]
    assert len(attention) == 1 and attention[0]["details"]["waiting"] == 1


def test_a_deadline_ends_the_cycle_but_hooks_and_the_record_still_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll()
    world.finish_run()
    expired = threading.Event()
    real = finalize.Finalizer.finalize_active

    def then_expire(self: Any, **kwargs: Any) -> Any:
        got = real(self, **kwargs)
        expired.set()
        return got

    monkeypatch.setattr(finalize.Finalizer, "finalize_active", then_expire)
    settings = load_config(str(world.config)).settings
    clocks = poll.Clocks(monotonic=lambda: 1_000_000.0 if expired.is_set() else 0.0)
    with Store.open() as store:
        report, _ = poll.run_poll(
            settings,
            store,
            clocks=clocks,
            no_start=False,
            loaded=load_config(str(world.config)),
        )
    assert report["deadline_hit"] is True and report["finalized"] == 1
    assert len(world.hook_events()) == 1  # the hook still fired
    assert [r["event"] for r in read_log().records][-1] == "poll_cycle"


# --- failures, leases and crashes ------------------------------------------------------------


def test_a_failing_step_is_reported_and_the_later_steps_still_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll()
    world.finish_run()

    def boom(self: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret detail that must not be echoed")

    real = finalize.Finalizer.finalize_active
    monkeypatch.setattr(finalize.Finalizer, "finalize_active", boom)
    report = world.poll()
    assert [e["code"] for e in report["errors"]] == ["internal_error"]
    assert "secret" not in json.dumps(report)
    assert report["already_running"] is False
    assert [r["event"] for r in read_log().records][-1] == "poll_cycle"
    monkeypatch.setattr(finalize.Finalizer, "finalize_active", real)
    assert world.poll()["already_running"] is False  # the lease was released


def test_a_crash_after_round_creation_loses_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(self: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt  # a BaseException: no step swallows it

    loaded = load_config(str(world.config))
    real = launch.Launcher.launch_queued
    monkeypatch.setattr(launch.Launcher, "launch_queued", crash)
    with Store.open() as store, pytest.raises(KeyboardInterrupt):
        poll.run_poll(loaded.settings, store, no_start=False, loaded=loaded)
    monkeypatch.setattr(launch.Launcher, "launch_queued", real)
    (rnd,) = world.rounds()
    assert rnd["state"] == "queued"  # the round survived
    report = world.poll()  # the poll lease was released: this is not already_running
    assert report["already_running"] is False and report["started"] == 1


def test_a_stolen_poll_lease_stops_the_launch_and_every_later_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = poll.Starter.run

    def steal_then_run(self: Any, wants: Any) -> Any:
        with Store.open() as other:
            other.conn.execute("DELETE FROM leases WHERE name = 'poll'")
            Leases(other).acquire("poll")
        return real(self, wants)

    monkeypatch.setattr(poll.Starter, "run", steal_then_run)
    code, doc = world.rw.json("poll")
    assert code == 20, doc
    assert world.calls(world.rr, "run") == []
    assert world.rounds() == []


def test_a_second_poller_does_nothing(world: World) -> None:
    with Store.open() as store:
        held = Leases(store).acquire("poll")
        report = world.poll()
        Leases(store).release(held)
    assert report["already_running"] is True
    assert world.rr.calls == [] and world.forge.calls == []


def test_a_wrongly_owned_jobs_directory_is_exit_12_and_releases_the_lease(world: World) -> None:
    world.poll("--no-start")  # creates the state directory
    jobs = Path(os.environ["XDG_STATE_HOME"]) / "review-watch" / "jobs"
    jobs.mkdir()
    jobs.chmod(0o775)
    code, doc = world.rw.json("poll")
    assert code == 12 and doc["error"]["code"] == "state_unsafe"
    assert world.rounds() == [] and world.calls(world.forge, "prs") != []
    jobs.chmod(0o700)
    assert world.poll()["started"] == 1


def test_the_jobs_directory_is_created_private_by_the_full_cycle(world: World) -> None:
    world.poll()
    jobs = Path(os.environ["XDG_STATE_HOME"]) / "review-watch" / "jobs"
    assert stat.S_IMODE(jobs.stat().st_mode) == 0o700


# --- hosts that keep failing -----------------------------------------------------------------


def test_a_host_that_keeps_failing_alerts_once_until_it_recovers(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "hook-out.jsonl"
    w = World(
        tmp_path,
        fake_tools,
        capsys,
        extra="poll:\n  failure_alert_after: 2\n" + hook_config(out, "post-attention"),
    )
    bad = fix(
        ff.world(
            prs=[ff.snapshot(GH_PR)],
            faults=[ff.fault(command="prs", error=ff.error("upstream_error"))],
        )
    )
    w.forge.set_scenario(bad)
    for _ in range(3):
        code, _doc = w.rw.json("poll")
        assert code == 12  # every host failed
    alerts = [e for e in w.hook_events() if e["reason"] == "poll_failed"]
    assert len(alerts) == 1 and alerts[0]["details"]["consecutive_failures"] == 2
    w.forge.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR)])))
    w.poll()
    w.forge.set_scenario(bad)
    for _ in range(2):
        w.rw.json("poll")
    assert len([e for e in w.hook_events() if e["reason"] == "poll_failed"]) == 2


# --- the log ---------------------------------------------------------------------------------


def test_round_events_reach_log_jsonl_once_and_validate(world: World) -> None:
    world.poll()
    world.finish_run()
    world.poll()
    world.poll()
    records = read_log().records
    for rec in records:
        assert_valid(rec, "log")
    states = [(r["from"], r["to"]) for r in records if r["event"] == "round_state"]
    assert states == [(None, "queued"), ("queued", "running"), ("running", "drafted")]
    kinds = [r["event"] for r in records]
    assert kinds.count("item_state") == 1 and kinds.count("hook_result") == 1
    assert kinds.count("poll_cycle") == 3


def test_a_stored_event_the_log_would_refuse_is_dropped_not_copied(world: World) -> None:
    world.poll()
    with Store.open() as store:
        item = store.conn.execute("SELECT id FROM items").fetchone()[0]
        store.append_event(item, "warning", {"code": "x\x1b[31m", "key": "ok"}, level="warn")
        store.append_event(item, "warning", {"nonsense": "field"}, level="warn")
    world.poll()
    text = (Path(os.environ["XDG_STATE_HOME"]) / "review-watch" / "log.jsonl").read_text()
    assert "\x1b" not in text and "nonsense" not in text
    with Store.open() as store:
        assert logsync.start_cursor(store) >= 1


def test_the_first_cycle_on_an_old_store_does_not_replay_old_events(world: World) -> None:
    world.poll("--no-start")
    with Store.open() as store:
        store.conn.execute("DELETE FROM meta WHERE key = ?", (logsync.META_CURSOR,))
    before = len(read_log().records)
    world.poll("--no-start")
    kinds = [r["event"] for r in read_log().records][before:]
    assert kinds == ["poll_cycle"]


# --- logs ------------------------------------------------------------------------------------


def test_logs_prints_the_items_events_oldest_first(world: World) -> None:
    world.poll()
    world.finish_run()
    world.poll()
    (rnd,) = world.rounds()
    code, doc = world.rw.json("logs", rnd["item_id"])
    assert code == 0, doc
    assert_valid(doc, "cli/logs")
    assert doc["item"] == rnd["item_id"] and doc["runs"] == []
    assert [e["event"] for e in doc["events"]][:2] == ["item_state", "round_state"]
    code, one = world.rw.json("logs", rnd["item_id"], "--limit", "1")
    assert code == 0 and len(one["events"]) == 1
    code, same = world.rw.json("logs", f"{rnd['item_id']}#1")
    assert code == 0 and same["events"][0]["event"] == "round_state"
    assert all(e["event"] != "item_state" for e in same["events"])
    code, none = world.rw.json("logs", rnd["item_id"], "--round", "7")
    assert code == 10 and none["error"]["code"] == "not_found"


def test_logs_run_passes_the_run_through(world: World) -> None:
    world.poll()
    world.finish_run()
    world.poll()
    (rnd,) = world.rounds()
    code, doc = world.rw.json("logs", rnd["item_id"], "--run")
    assert code == 0, doc
    assert_valid(doc, "cli/logs")
    assert [r["run_id"] for r in doc["runs"]] == [rnd["run_id"]]
    shown = world.calls(world.rr, "show")[-1]
    assert "--no-refresh" in shown.argv


def test_logs_human_output_is_sanitized(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.poll()
    (rnd,) = world.rounds()
    with Store.open() as store:
        # a row that bypassed the log's validation: it is not printed as if it were a record
        store.append_event(rnd["item_id"], "warning", {"code": "\x1b]0;x\x07"}, level="warn")
    code, out, _ = world.rw("logs", rnd["item_id"])
    assert code == 0 and "\x1b" not in out and "\x07" not in out
    assert "not shown" in out


# --- more of the start step ------------------------------------------------------------------


def _files_reply(**changes: Any) -> str:
    doc: dict[str, Any] = {
        "pr": GH_PR, "head_sha": SHA, "files": [], "files_complete": True, "changed_files": 0
    }  # fmt: skip
    return json.dumps({**doc, **changes})


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        _files_reply(pr="github.com/acme/widgets#9"),
        _files_reply(head_sha="zz"),
        _files_reply(files=[{"path": 3}], changed_files=1),
        _files_reply(files_complete="yes"),
    ],
)
def test_a_hostile_files_reply_is_tier_3_and_never_reaches_the_log(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    w = World(tmp_path, fake_tools, capsys)
    fault = ff.fault(command="files", raw={"stdout": raw, "exit": 0})
    w.forge.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR)], faults=[fault])))
    w.poll()
    (rnd,) = w.rounds()
    assert rnd["tier"] == 3 and json.loads(rnd["tier_reasons"]) == ["input_missing"]
    assert (
        raw[:12]
        not in (Path(os.environ["XDG_STATE_HOME"]) / "review-watch" / "log.jsonl").read_text()
    )


def test_the_other_repo_filter_starts_nothing(world: World) -> None:
    report = world.poll("--repo", "github.com/acme/other")
    assert report["discovered"] == 0 and world.rounds() == []
    assert world.poll("--repo", "github.com/ACME/widgets")["started"] == 1


def test_a_held_round_stays_held_after_its_not_before(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = hook_script(tmp_path, "escalate.py", "sys.exit(13)")
    w = World(
        tmp_path, fake_tools, capsys, extra=f"hooks:\n  pre-round:\n    - cmd: {json.dumps(gate)}\n"
    )
    w.poll()
    with Store.open() as store:
        store.conn.execute("UPDATE rounds SET not_before = '2020-01-01T00:00:00.000000Z'")
    assert w.poll()["started"] == 0
    assert w.rounds()[0]["queue_reason"] == "held" and w.calls(w.rr, "run") == []


def test_a_cleared_skip_starts_a_round_with_that_trigger(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    w = World(tmp_path, fake_tools, capsys, prs=[ff.snapshot(GH_PR, draft=True)])
    assert w.poll()["skipped"] == 1 and w.rounds() == []
    ready = ff.snapshot(GH_PR, draft=False, updated_at="2026-10-03T08:30:00Z")
    w.forge.set_scenario(fix(ff.world(prs=[ready])))
    assert w.poll()["started"] == 1
    assert w.rounds()[0]["trigger"] == "skip_cleared"


def test_a_re_request_of_a_posted_item_starts_a_new_round(world: World) -> None:
    world.poll()
    with Store.open() as store:
        store.conn.execute(
            "UPDATE rounds SET state = 'posted', posted_at = '2026-10-01T09:00:00.000000Z',"
            " queue_reason = NULL"
        )
        store.conn.execute("UPDATE items SET state = 'posted', posted_since_snapshot = 1")
    again = ff.snapshot(GH_PR, requested=[ff.request(ff.ME, requested_at="2026-10-02T08:00:00Z")])
    world.forge.set_scenario(fix(ff.world(prs=[again])))
    report = world.poll()
    assert report["started"] == 1
    assert [r["trigger"] for r in world.rounds()] == [None, "re_request"] or len(
        world.rounds()
    ) == 2


# --- the review round 1 fixes ----------------------------------------------------------------


def test_a_launch_attention_survives_a_crash_after_the_launch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rr.set_scenario(fr.scenario("envelope_not_retryable"))
    real = launch.Launcher.launch_queued

    def then_crash(self: Any, **kwargs: Any) -> Any:
        real(self, **kwargs)
        raise KeyboardInterrupt  # after the launch committed: nothing else runs

    monkeypatch.setattr(launch.Launcher, "launch_queued", then_crash)
    loaded = load_config(str(world.config))
    with Store.open() as store, pytest.raises(KeyboardInterrupt):
        poll.run_poll(loaded.settings, store, no_start=False, loaded=loaded)
    (rnd,) = world.rounds()
    assert rnd["state"] == "failed"
    with Store.open() as store:
        rows = [o for o in store.pending_outbox(100) if o.hook == "post-attention"]
    assert [o.payload["reason"] for o in rows] == ["failed"]


def test_a_snapshot_that_could_not_be_applied_starts_no_round(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = ff.snapshot(GH_PR, requested=[ff.request(ff.ME, instance="not a valid instance")])
    w = World(tmp_path, fake_tools, capsys, prs=[bad])
    report = w.poll()
    assert report["started"] == 0 and w.rounds() == []
    assert [e["code"] for e in report["errors"]] == ["lower_contract_mismatch"]
    assert w.calls(w.rr, "run") == []


def test_a_not_open_refusal_reads_the_pull_request_in_the_same_cycle(world: World) -> None:
    world.rr.set_scenario(fr.scenario("refused_not_open"))
    report = world.poll()
    assert world.rounds()[0]["state"] == "failed" and report["started"] == 0
    assert len(world.calls(world.forge, "show")) == 1  # the closure check of the failed round


def test_a_refused_item_costs_no_snapshot_until_the_next_recheck(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = [ff.request(ff.ME, instance="RRE_a"), ff.request(ff.ME, instance="RRE_b")]
    w = World(
        tmp_path, fake_tools, capsys, extra="max_rounds: 1\n",
        prs=[ff.snapshot(GH_PR, requested=asked)],
    )  # fmt: skip
    w.poll()
    assert len(w.rounds()) == 1
    reads = lambda: len(w.calls(w.forge, "snapshot")) + len(w.calls(w.forge, "files"))  # noqa: E731
    before = reads()
    for _ in range(3):
        w.poll()
    assert reads() == before  # the refused item is not read again inside the interval
    with Store.open() as store:  # the interval passes
        store.conn.execute("UPDATE items SET last_snapshot_at = 1.0")
    w.poll()
    assert reads() > before


def test_two_instances_of_one_snapshot_have_one_first_sight(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = [ff.request(ff.ME, instance="RRE_a"), ff.request(ff.ME, instance="RRE_b")]
    w = World(tmp_path, fake_tools, capsys, prs=[ff.snapshot(GH_PR, requested=asked)])
    w.poll()
    assert sorted(r["trigger"] for r in w.rounds()) == ["first_sight", "new_request"]


def test_show_prints_the_stored_row_when_the_store_is_busy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import readcmds
    from review_watch.store import StoreBusy

    world.poll()
    world.finish_run()
    (rnd,) = world.rounds()
    real = readcmds.Store.open

    def open_store(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("readonly"):
            raise StoreBusy("the store is busy")
        return real(*args, **kwargs)

    monkeypatch.setattr(readcmds.Store, "open", staticmethod(open_store))
    code, doc = world.rw.json("show", rnd["item_id"])
    assert code == 0, doc
    assert_valid(doc, "cli/show")
    assert doc["finalize"] == "busy" and doc["round"]["state"] == "running"


def test_show_says_busy_when_the_finalize_was_deferred(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.poll()
    world.finish_run()
    (rnd,) = world.rounds()

    def deferred(self: Any, round_id: str, **kwargs: Any) -> Any:
        return finalize.FinalizeResult(round_id, "deferred", detail="tool_error")

    monkeypatch.setattr(finalize.Finalizer, "finalize", deferred)
    code, doc = world.rw.json("show", rnd["item_id"])
    assert code == 0 and doc["finalize"] == "busy" and doc["round"]["state"] == "running"


def test_show_draft_finalizes_a_finished_run_first(world: World) -> None:
    world.poll()
    world.finish_run()
    (rnd,) = world.rounds()
    code, doc = world.rw.json("show", "--draft", rnd["item_id"])
    assert code == 0 and doc["draft_id"]
    assert world.rounds()[0]["state"] == "drafted"
    world.finish_run()  # nothing left to finalize: --no-refresh stays read-only
    code, doc = world.rw.json("show", "--draft", "--no-refresh", rnd["item_id"])
    assert code == 0


def test_a_stopped_log_copy_is_an_error_entry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        logsync, "copy_events", lambda store, writer: logsync.CopyReport(0, 0, True, "store_error")
    )
    report = world.poll()
    assert [e["code"] for e in report["errors"]] == ["store_error"]
    assert [r["event"] for r in read_log().records][-1] == "poll_cycle"


def test_the_log_cursor_never_moves_back(world: World) -> None:
    world.poll()
    with Store.open() as store:
        now = logsync.start_cursor(store)
        logsync._put(store, now + 5)
        logsync._put(store, now)  # a replaced poller's late update
        assert logsync.start_cursor(store) == now + 5


def test_a_poller_that_lost_its_lease_copies_no_log(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def steal(*args: Any, **kwargs: Any) -> None:
        with Store.open() as other:
            other.conn.execute("DELETE FROM leases WHERE name = 'poll'")
            Leases(other).acquire("poll")

    copies: list[int] = []
    real = logsync.copy_events
    monkeypatch.setattr(poll, "_alert_failing_hosts", steal)
    monkeypatch.setattr(
        logsync, "copy_events", lambda *a, **k: (copies.append(1), real(*a, **k))[1]
    )
    code, doc = world.rw.json("poll", "--no-start")
    assert code == 20, doc
    assert copies == []


def test_the_hooks_pass_is_cancelled_with_the_poll(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancel = threading.Event()
    seen: list[bool] = []
    real = hooks.OutboxDeliverer.run

    def run(self: Any) -> Any:
        cancel.set()  # the poll's lease was lost, say
        for _ in range(100):
            if self.cancel.is_set():
                break
            threading.Event().wait(0.05)
        seen.append(self.cancel.is_set())
        return real(self)

    monkeypatch.setattr(hooks.OutboxDeliverer, "run", run)
    loaded = load_config(str(world.config))
    with Store.open() as store:
        try:
            poll.run_poll(loaded.settings, store, cancel=cancel, no_start=False, loaded=loaded)
        except Exception:  # the cancelled cycle may end in a lost lease; the relay is the point
            pass
    assert seen == [True]


def test_a_forgectl_that_vanishes_mid_start_does_not_skip_the_later_steps(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import discover
    from review_watch.errors import CliError

    world.poll("--no-start")  # the item is recorded; the next listing is unchanged

    def gone(*args: Any, **kwargs: Any) -> Any:
        raise CliError("tool_missing", "forgectl is not installed", reason="tool_missing")

    monkeypatch.setattr(discover, "fetch_snapshot", gone)
    report = world.poll()
    assert [e["code"] for e in report["errors"]] == ["tool_missing"]
    assert world.rounds() == []
    assert [r["event"] for r in read_log().records][-1] == "poll_cycle"


def test_one_host_failing_its_alert_does_not_skip_the_next_host(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from review_watch import pollstate
    from review_watch.store import StoreError

    world.poll("--no-start")
    settings = SimpleNamespace(
        hosts=["a.example", "b.example"], poll=SimpleNamespace(failure_alert_after=1)
    )
    real = hooks.enqueue_attention

    def flaky(store: Any, attention: Any) -> str:
        if attention.object_id == "a.example":
            raise StoreError("boom")
        return real(store, attention)

    monkeypatch.setattr(hooks, "enqueue_attention", flaky)
    rec = poll.Recorded("t", "v", poll.Discovery(hosts=()))
    with Store.open() as store:
        for host in settings.hosts:
            pollstate.record_host(store.conn, host, failed=True, error="x", ts=store.now())
        poll._alert_failing_hosts(store, settings, lambda: None, rec)  # type: ignore[arg-type]
        alerted = dict(store.conn.execute("SELECT host, last_alert_at FROM hosts").fetchall())
    assert alerted["a.example"] is None and alerted["b.example"] is not None
    assert [e["code"] for e in rec.errors] == ["store_error"]


def test_a_failed_files_read_is_a_warning_in_the_log(
    tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]
) -> None:
    fault = ff.fault(command="files", error=ff.error("upstream_error"))
    w = World(tmp_path, fake_tools, capsys)
    w.forge.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR)], faults=[fault])))
    w.poll()
    warns = [r for r in read_log().records if r["event"] == "warning"]
    assert [(r["code"], r["key"]) for r in warns] == [("files_read_failed", "upstream_error")]
    assert (w.rounds()[0]["tier"], json.loads(w.rounds()[0]["tier_reasons"])) == (
        3,
        ["input_missing"],
    )


def test_logs_run_says_how_many_runs_it_did_not_show(world: World) -> None:
    world.poll()
    (rnd,) = world.rounds()
    ids = [f"RUN_{n:04d}" for n in range(23)]  # plus the round's own run_id: 24
    with Store.open() as store:
        store.conn.execute("UPDATE rounds SET run_ids = ?", (json.dumps(ids),))
    code, out, _ = world.rw("logs", rnd["item_id"], "--run")
    assert code == 0 and "4 run(s) not shown" in out


def test_logs_limit_above_the_store_cap_says_so(world: World) -> None:
    world.poll()
    (rnd,) = world.rounds()
    code, _, err = world.rw("logs", rnd["item_id"], "--limit", "20000")
    assert code == 2 and "10000" in err
    code, _, _ = world.rw("logs", rnd["item_id"], "--limit", "10000")
    assert code == 0
