"""Launch without jobsctl: ``review-run run --no-wait`` started by review-watch (#22)."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from review_watch import gateway
from review_watch import launch as lc
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.launch_harness import Env, labels, lose_answer_after, make_env


@pytest.fixture
def env(tmp_path: Path, fake_tools: Toolbox) -> Env:
    return make_env(tmp_path, fake_tools)


def run_calls(e: Env) -> list:
    return e.runs_of(e.rr, "run")


def test_inline_launch_starts_the_round_with_the_pinned_argv(env: Env) -> None:
    item, rid = env.new_round()
    res = env.launcher.launch(rid)
    assert res.status == "started"
    row = env.row(rid)
    assert row["state"] == "running" and row["attempt"] == 1
    assert row["queue_reason"] is None and row["job_id"] is None
    assert row["run_id"] == res.run_id
    assert json.loads(row["run_ids"]) == [res.run_id]
    (call,) = run_calls(env)
    assert call.argv[1:] == (
        "run", "github.com/acme/widgets#1", "--json", "--mode", "headless",
        "--label", f"rw-item={item}", "--label", "rw-round=1",
        "--actor", "auto:review-watch", "--no-wait",
    )  # fmt: skip
    assert call.cwd == str(env.settings.jobs_dir)


def test_skill_and_previous_are_passed(tmp_path: Path, fake_tools: Toolbox) -> None:
    prev = fr.run(
        "rr-bbbbbbbb", pr="github.com/acme/widgets#1", state="done", labels=("rw-round=1",)
    )
    e = make_env(tmp_path, fake_tools, rr=fr.world([prev]), extra="review:\n  skill: my-skill\n")
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    (call,) = run_calls(e)
    argv = call.argv
    assert argv[argv.index("--skill") + 1] == "my-skill"
    assert argv[argv.index("--previous") + 1] == "rr-bbbbbbbb"


def test_previous_that_is_gone_is_dropped_with_a_warning(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    prev = fr.run(
        "rr-bbbbbbbb", pr="github.com/acme/widgets#1", state="done", labels=("rw-round=1",)
    )
    world = fr.world([prev], faults=[fr.fault(command="show", error=fr.error("not_found"))])
    e = make_env(tmp_path, fake_tools, rr=world)
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    (call,) = run_calls(e)
    assert "--previous" not in call.argv
    warned = [
        json.loads(r[0]) for r in e.db.conn.execute("SELECT data FROM events WHERE kind='warning'")
    ]
    assert [w["code"] for w in warned] == ["previous_unavailable"]


def test_previous_disabled_by_config(tmp_path: Path, fake_tools: Toolbox) -> None:
    prev = fr.run(
        "rr-bbbbbbbb", pr="github.com/acme/widgets#1", state="done", labels=("rw-round=1",)
    )
    e = make_env(tmp_path, fake_tools, rr=fr.world([prev]), extra="review:\n  previous: false\n")
    _, rid = e.new_round()
    e.launcher.launch(rid)
    assert "--previous" not in run_calls(e)[0].argv


def test_child_environment_is_limited_to_the_listed_names(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "tok-secret-1")
    monkeypatch.setenv("OTHER_THING", "x")
    e = make_env(
        tmp_path,
        fake_tools,
        extra="  pass_env: [GH_TOKEN, NOT_SET_ANYWHERE]\n".replace("  pass_env", "  pass_env"),
    )
    # pass_env belongs under jobs: the harness config ends inside ``jobs:``
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    seen = set(run_calls(e)[0].extra["env_all"])
    assert "GH_TOKEN" in seen and "HOME" in seen and "PATH" in seen
    assert "OTHER_THING" not in seen and "NOT_SET_ANYWHERE" not in seen
    logged = json.dumps([list(r) for r in e.db.conn.execute("SELECT data FROM events")])
    assert "tok-secret-1" not in logged


def test_an_existing_run_is_adopted_not_launched_again(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    e.rr.set_scenario(fr.world([fr.run("rr-cccccccc", labels=labels(item))]))
    res = e.launcher.launch(rid)
    assert res.status == "adopted" and res.run_id == "rr-cccccccc"
    assert run_calls(e) == []
    row = e.row(rid)
    assert (row["state"], row["attempt"], row["run_id"]) == ("running", 1, "rr-cccccccc")
    reasons = [
        json.loads(r[0])["reason"]
        for r in e.db.conn.execute("SELECT data FROM events WHERE kind='round_state'")
    ]
    assert reasons[-1] == "run_adopted"


def test_a_failed_run_already_recorded_is_not_adopted(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    old = fr.run("rr-cccccccc", state="failed", reason="stale_head", labels=labels(item))
    e.rr.set_scenario(fr.world([old]))
    e.db.conn.execute(
        "UPDATE rounds SET run_ids = ?, attempt = 1 WHERE id = ?", ('["rr-cccccccc"]', rid)
    )
    res = e.launcher.launch(rid)
    assert res.status == "started" and res.run_id != "rr-cccccccc"
    assert json.loads(e.row(rid)["run_ids"]) == ["rr-cccccccc", res.run_id]
    assert e.row(rid)["attempt"] == 2


def test_lost_answer_after_launch_never_launches_twice(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    with gateway.use_backend(lose_answer_after("--no-wait")):
        first = e.launcher.launch(rid)
    assert first.status == "started" or first.status == "adopted"
    assert len(run_calls(e)) == 1
    assert e.row(rid)["state"] == "running"
    assert e.launcher.launch(rid).status == "skipped"
    assert len(run_calls(e)) == 1


def test_lost_answer_then_crash_before_recording_recovers_by_labels(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()

    class Crash(BaseException):
        pass

    real = e.book.transition

    def boom(*a: object, **k: object) -> object:
        raise Crash

    monkeypatch.setattr(e.book, "transition", boom)
    with pytest.raises(Crash):
        e.launcher.launch(rid)
    assert e.row(rid)["state"] == "queued" and len(run_calls(e)) == 1
    monkeypatch.setattr(e.book, "transition", real)
    res = e.launcher.launch(rid)
    assert res.status == "adopted"
    assert len(run_calls(e)) == 1  # the label lookup found the run: no second launch


def test_without_the_label_lookup_a_second_run_would_start(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation check: the guard above is the label lookup, not luck."""
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()

    class Crash(BaseException):
        pass

    real = e.book.transition
    monkeypatch.setattr(e.book, "transition", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        e.launcher.launch(rid)
    monkeypatch.setattr(e.book, "transition", real)
    monkeypatch.setattr(lc.Launcher, "_find_run", lambda *a, **k: None)
    e.launcher.launch(rid)
    assert len(run_calls(e)) == 2


def test_a_failed_run_lookup_launches_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(
        tmp_path,
        fake_tools,
        rr=fr.world(faults=[fr.fault(command="list", error=fr.error("internal"))]),
    )
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "deferred"
    assert run_calls(e) == [] and e.row(rid)["state"] == "queued" and e.row(rid)["attempt"] == 0


def test_an_unknown_run_state_launches_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    weird = fr.run("rr-cccccccc", labels=labels(item), state="running")
    weird["state"] = "teleporting"
    e.rr.set_scenario(fr.world([weird]))
    res = e.launcher.launch(rid)
    assert res.status == "deferred" and run_calls(e) == []


@pytest.mark.parametrize(
    ("scenario", "state", "reason"),
    [
        ("pre_run_escalated", "escalated", None),
        ("pre_run_vetoed", "failed", "pre_run_vetoed"),
        ("usage", "failed", "launch_usage"),
        ("not_found", "failed", "launch_usage"),
        ("refused_not_open", "failed", "not_open"),
        ("envelope_not_retryable", "failed", "lower_failed"),
    ],
)
def test_envelope_rows(
    tmp_path: Path, fake_tools: Toolbox, scenario: str, state: str, reason: str | None
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario(scenario))
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    row = e.row(rid)
    assert row["state"] == state and row["attempt"] == 1 and row["run_id"] is None
    if state == "escalated":
        assert row["escalation_kind"] == "pre_run" and row["escalations"] == 1
        assert json.loads(row["hook_decision_ids"]) == ["d1"]
        assert [a.payload["reason"] for a in e.attentions()] == ["escalated"]
    else:
        assert json.loads(row["failure"])["reason"] == reason
        assert [a.payload["reason"] for a in e.attentions()] == ["failed"]
    assert res.check_closure == (reason == "not_open")


@pytest.mark.parametrize(
    "scenario",
    ["blocked_tool_missing", "blocked_tool_too_old", "blocked_no_tmux", "blocked_schema_newer",
     "blocked_state_unsafe", "blocked_plugin_changed"],
)  # fmt: skip
def test_blocked_launch_stays_queued_and_fires_once(
    tmp_path: Path, fake_tools: Toolbox, scenario: str
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario(scenario))
    _, rid = e.new_round()
    _, rid2 = e.new_round(2)
    res = e.launcher.launch(rid)
    assert res.status == "blocked"
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["attempt"]) == ("queued", "submit_failed", 0)
    assert row["not_before"] is not None
    assert [a.payload["reason"] for a in e.attentions()] == ["submit_failed"]
    assert e.attentions()[0].payload["details"]["code"] == scenario.removeprefix("blocked_")
    # another round blocked by the same code does not fire again
    res2 = e.launcher.launch(rid2)
    assert res2.status == "blocked" and len(e.attentions()) == 1
    # not due before not_before: nothing is called
    n = len(e.rr.calls)
    assert e.launcher.launch(rid).status == "skipped"
    assert len(e.rr.calls) == n


def test_blocked_attention_resets_after_a_successful_launch(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario("blocked_no_tmux"))
    _, r1 = e.new_round()
    _, r2 = e.new_round(2)
    e.launcher.launch(r1)
    assert len(e.attentions()) == 1
    e.rr.set_scenario(fr.world())
    e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    assert e.launcher.launch(r1).status == "started"
    e.rr.set_scenario(fr.scenario("blocked_no_tmux"))
    e.launcher.launch(r2)
    assert len(e.attentions()) == 2  # fires again after the success


def test_missing_review_run_for_one_cycle_fails_no_round(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    fake_tools.remove("review-run")
    res = e.launcher.launch(rid)
    assert res.status == "blocked" and res.detail == "tool_missing"
    assert e.row(rid)["state"] == "queued" and e.row(rid)["attempt"] == 0
    fr.install(fake_tools, fr.world())
    assert e.launcher.launch(rid).status == "started"  # the very next try


def test_retryable_envelope_waits_then_fails_after_max_attempts(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario("envelope_retryable"))
    _, rid = e.new_round()
    first = e.launcher.launch(rid)
    assert first.status == "retry_wait"
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["attempt"]) == ("queued", "retry_wait", 1)
    assert row["not_before"] is not None and json.loads(row["last_failure"])["retryable"] is True
    assert e.launcher.launch(rid).status == "skipped"  # retry_after_s is honored
    e.db.conn.execute("UPDATE rounds SET not_before = '2000-01-01T00:00:00.000000Z'")
    second = e.launcher.launch(rid)
    assert second.status == "failed"
    row = e.row(rid)
    assert row["state"] == "failed" and row["attempt"] == 2
    assert len(run_calls(e)) == 2  # exactly max_attempts launches
    failure = json.loads(row["failure"])
    assert failure["reason"] == "lower_failed" and failure["retryable"] is False
    assert [a.payload["details"]["retryable"] for a in e.attentions()] == [False]


def test_killed_launch_with_no_run_retries_then_fails_with_no_run(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario("launch_killed"))
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "retry_wait"
    e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    assert e.launcher.launch(rid).status == "failed"
    failure = json.loads(e.row(rid)["failure"])
    assert failure["reason"] == "no_run" and failure["exit_code"] == 143


def test_unparseable_success_with_no_run_is_a_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(
        tmp_path,
        fake_tools,
        rr=fr.world(faults=[fr.fault(command="run", raw={"exit": 0, "stdout": "not json"})]),
    )
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "failed"
    assert json.loads(e.row(rid)["failure"])["reason"] == "lower_contract_mismatch"


@pytest.mark.parametrize("state", [[], {}])
def test_unhashable_run_state_in_run_stdout_is_a_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, state: object
) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    doc = {"run_id": "rr-cccccccc", "state": state, "labels": list(labels(item))}
    raw = {"exit": 0, "stdout": json.dumps(doc)}
    e.rr.set_scenario(fr.world(faults=[fr.fault(command="run", raw=raw)]))
    res = e.launcher.launch(rid)
    assert res.status == "failed"
    assert json.loads(e.row(rid)["failure"])["reason"] == "lower_contract_mismatch"


def test_held_round_is_never_submitted(env: Env) -> None:
    _, rid = env.new_round()
    env.db.conn.execute("UPDATE rounds SET queue_reason = 'held' WHERE id = ?", (rid,))
    assert env.launcher.launch(rid).status == "skipped"
    assert env.launcher.launch_queued().started == 0
    assert env.rr.calls == []


def test_max_concurrent_bounds_running_rounds(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools, extra="max_concurrent: 1\n")
    rids = [e.new_round(n)[1] for n in (1, 2, 3)]
    report = e.launcher.launch_queued()
    assert report.started == 1
    assert [e.row(r)["state"] for r in rids] == ["running", "queued", "queued"]
    assert len(run_calls(e)) == 1
    assert e.launcher.launch(rids[1]).status == "waiting"
    assert e.row(rids[1])["queue_reason"] == "waiting_slot"


def test_admit_seam_can_hold_a_round(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools, admit=lambda row: "daily_limit")
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "waiting" and res.detail == "daily_limit"
    assert run_calls(e) == []


def test_launch_never_touches_an_escalated_round(tmp_path: Path, fake_tools: Toolbox) -> None:
    """Launch only reads ``queued`` rounds: an escalated one is skipped by ``launch_queued``.
    That the poll keeps it escalated, and does not relaunch it, is the finalize's
    (``tests/test_finalize_jobs.py``)."""
    e = make_env(tmp_path, fake_tools, rr=fr.scenario("pre_run_escalated"))
    _, rid = e.new_round()
    e.launcher.launch_queued()
    assert e.row(rid)["state"] == "escalated"
    before = len(e.rr.calls)
    for _ in range(5):
        assert e.launcher.launch_queued().started == 0
    assert e.row(rid)["state"] == "escalated" and len(e.rr.calls) == before


def test_resume_override_adds_the_flag_and_actor(env: Env) -> None:
    _, rid = env.new_round()
    env.db.conn.execute(
        "UPDATE rounds SET launch_override = ? WHERE id = ?",
        (json.dumps({"actor": "human:sam", "at": "2026-10-02T12:00:00.000000Z"}), rid),
    )
    assert env.launcher.launch(rid).status == "started"
    argv = run_calls(env)[0].argv
    assert "--override-escalation" in argv
    assert argv[argv.index("--actor") + 1] == "human:sam"
    assert env.row(rid)["launch_override"] is None  # a run of it exists now


def test_lease_loss_cancels_the_call_and_writes_nothing(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    import time

    e = make_env(
        tmp_path,
        fake_tools,
        rr=fr.scenario("launch_hangs"),
        heartbeat_interval=0.05,
    )
    _, rid = e.new_round()

    def steal() -> None:
        time.sleep(0.5)
        import sqlite3

        conn = sqlite3.connect(e.root / "state.db")
        conn.execute("UPDATE leases SET token = 'stolen' WHERE name LIKE 'round:%'")
        conn.commit()
        conn.close()

    import threading

    t = threading.Thread(target=steal)
    t.start()
    start = time.monotonic()
    res = e.launcher.launch(rid)
    t.join()
    assert res.status == "lease_lost"
    assert time.monotonic() - start < 20
    assert e.row(rid)["state"] == "queued" and e.row(rid)["attempt"] == 0


def test_random_faults_never_create_two_runs_for_one_round(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    """Property: whatever answers get lost, a round never has two live runs."""
    rng = random.Random(20261129)
    for _ in range(4):
        sub = tmp_path / f"s{rng.randrange(10**6)}"
        sub.mkdir()
        e = make_env(sub, fake_tools)
        _, rid = e.new_round()
        for _ in range(4):
            mode = rng.choice(["ok", "lose", "lose"])
            if mode == "lose":
                with gateway.use_backend(lose_answer_after("--no-wait")):
                    e.launcher.launch(rid)
            else:
                e.launcher.launch(rid)
            # the round is queued again (as a crash before the record leaves it), whatever the
            # launch did: the next launch must find the run by its labels, not start another
            e.db.conn.execute(
                "UPDATE rounds SET state = 'queued', queue_reason = 'waiting_slot',"
                " run_id = NULL, job_id = NULL, run_ids = NULL, attempt = 0, not_before = NULL"
                " WHERE id = ?",
                (rid,),
            )
        live = [c for c in run_calls(e)]
        assert len(live) == 1, len(live)
        e.db.close()


def test_pre_run_escalation_merges_with_the_ids_the_round_already_has(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.scenario("pre_run_escalated"))
    _, rid = e.new_round()
    e.db.conn.execute("UPDATE rounds SET hook_decision_ids = ? WHERE id = ?", ('["d0", "d1"]', rid))
    assert e.launcher.launch(rid).status == "escalated"
    assert json.loads(e.row(rid)["hook_decision_ids"]) == ["d0", "d1"]  # d1 once


def test_a_damaged_older_round_does_not_stop_the_younger_ones(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    _, bad_ids = e.new_round(1)
    _, bad_override = e.new_round(2)
    _, good = e.new_round(3)
    e.db.conn.execute("UPDATE rounds SET run_ids = '{bad' WHERE id = ?", (bad_ids,))
    e.db.conn.execute("UPDATE rounds SET launch_override = '[' WHERE id = ?", (bad_override,))
    report = e.launcher.launch_queued()
    assert report.started == 1 and e.row(good)["state"] == "running"
    by_round = {r.round_id: r for r in report.results}
    assert by_round[bad_ids].status == "deferred" and by_round[bad_ids].detail == "run_ids_damaged"
    assert by_round[bad_override].detail == "launch_override_damaged"
    assert e.row(bad_ids)["state"] == "queued" and e.row(bad_ids)["attempt"] == 0
    direct = e.launcher.launch(bad_ids)  # never raises
    assert direct.status == "deferred"


def test_a_tool_level_deferral_ends_the_cycle_after_one_round(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(
        tmp_path,
        fake_tools,
        rr=fr.world(faults=[fr.fault(command="list", error=fr.error("internal"))]),
    )
    rids = [e.new_round(n)[1] for n in (1, 2, 3)]
    report = e.launcher.launch_queued()
    assert [r.status for r in report.results] == ["deferred"]
    assert len(e.runs_of(e.rr, "list")) == 1
    assert all(e.row(r)["state"] == "queued" for r in rids)


def test_a_run_this_tool_canceled_is_not_adopted(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    gone = fr.run("rr-cccccccc", state="failed", reason="canceled", labels=labels(item))
    e.rr.set_scenario(fr.world([gone]))
    res = e.launcher.launch(rid)
    assert res.status == "started" and res.run_id != "rr-cccccccc"


def test_a_failed_commit_of_any_kind_cancels_the_run_it_created(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import rounds as rz

    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()

    def refuse(*a: object, **k: object) -> object:
        raise rz.IllegalRoundTransition("held meanwhile", details={})

    monkeypatch.setattr(e.book, "transition", refuse)
    res = e.launcher.launch(rid)
    assert res.status == "busy"
    assert len(e.runs_of(e.rr, "cancel")) == 1


def test_the_launch_slot_is_checked_at_the_commit(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()

    def backend(call: gateway.Call) -> gateway.Result:
        res = gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]
        if "--no-wait" in call.argv:  # another process takes the slot over while we start
            e.db.conn.execute("UPDATE leases SET token = 'stolen' WHERE name = 'launch-slot'")
        return res

    with gateway.use_backend(backend):
        res = e.launcher.launch(rid)
    assert res.status == "lease_lost" and e.row(rid)["state"] == "queued"
    e.db.conn.execute("DELETE FROM leases WHERE name = 'launch-slot'")
    again = e.launcher.launch(rid)  # the run is found by its labels
    assert again.status == "adopted" and len(run_calls(e)) == 1


@pytest.mark.parametrize(
    "actor", ["auto:review-watch", "human:", "human:a b", "human:" + "x" * 65, "x"]
)
def test_a_damaged_override_actor_launches_nothing(env: Env, actor: str) -> None:
    _, rid = env.new_round()
    env.db.conn.execute(
        "UPDATE rounds SET launch_override = ? WHERE id = ?",
        (json.dumps({"actor": actor, "at": "2026-10-02T12:00:00.000000Z"}), rid),
    )
    res = env.launcher.launch(rid)
    assert res.status == "deferred" and res.detail == "launch_override_damaged"
    assert run_calls(env) == []


def test_a_round_local_invalid_record_does_not_stop_the_younger_rounds(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    _, first = e.new_round(1)
    _, second = e.new_round(2)
    seen = []

    def fake_launch(round_id: str) -> lc.LaunchResult:
        seen.append(round_id)
        if round_id == first:
            return lc.LaunchResult(round_id, "deferred", "run_lookup_invalid")
        return lc.LaunchResult(round_id, "started", None)

    e.launcher.launch = fake_launch  # type: ignore[method-assign]
    report = e.launcher.launch_queued()
    assert seen == [first, second] and len(report.results) == 2
