"""Finalize (#23): the rows of the run-outcomes table with no run (a job decides), held jobs,
and a launch that was lost."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.finalize_harness import JOB, FEnv, make_fenv, run_obj


def jenv(tmp_path: Path, tools: Toolbox, job: dict[str, Any], **kw: Any) -> tuple[FEnv, str, str]:
    e = make_fenv(tmp_path, tools, rr=fr.world(), jc=fj.world([job]), **kw)
    item, rid = e.running(None, job=job["id"])
    return e, item, rid


def calls(e: FEnv, command: str) -> list[Any]:
    assert e.jc is not None
    return e.runs_of(e.jc, command)


def test_a_dead_poll_loses_nothing_and_the_next_poll_finalizes(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    """The round runs through a job; nobody finalizes while the job and its run end; the next
    finalize_active finds the run by its labels."""
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world())
    item, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    job = e.row(rid)["job_id"]
    assert e.row(rid)["run_id"] is None
    e.jc.set_scenario(fj.world([fj.job(job, status="done")]))  # type: ignore[union-attr]
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    report = e.fin.finalize_active()
    assert report.finalized == 1 and e.row(rid)["state"] == "drafted"
    assert e.fin.finalize_active().results == ()


@pytest.mark.parametrize("status", ["queued", "starting", "running"])
def test_no_run_and_a_live_job_changes_nothing(
    tmp_path: Path, fake_tools: Toolbox, status: str
) -> None:
    e, _, rid = jenv(tmp_path, fake_tools, fj.job(JOB, status=status))
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("unchanged", "job_live")
    assert e.row(rid)["state"] == "running" and calls(e, "resolve") == []


def test_a_job_held_with_exit_13_escalates_pre_run_and_stays_held(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = jenv(tmp_path, fake_tools, fj.job(JOB, status="held", hold_reason="exit_13"))
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "escalated")
    row = e.row(rid)
    assert (row["state"], row["escalation_kind"], row["job_id"]) == ("escalated", "pre_run", JOB)
    assert e.reasons(rid) == ["pre_run_escalated"]
    (note,) = e.outbox("post-attention")
    assert note.payload["details"]["kind"] == "pre_run"
    assert calls(e, "resolve") == []  # the job is held for resume or reject
    assert e.fin.finalize(rid).status == "unchanged" and len(e.outbox("post-attention")) == 1


def test_a_pre_run_escalation_with_no_job_is_skipped(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools)
    _, rid = e.running(None, state="escalated", escalation_kind="pre_run")
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("skipped", "pre_run_no_job")
    assert e.rr.calls == [] and e.row(rid)["state"] == "escalated"


@pytest.mark.parametrize("hold", ["manual", "escalated"])
def test_a_job_held_for_another_reason_is_left_alone(
    tmp_path: Path, fake_tools: Toolbox, hold: str
) -> None:
    e, _, rid = jenv(tmp_path, fake_tools, fj.job(JOB, status="held", hold_reason=hold))
    assert e.fin.finalize(rid).detail == "job_held" and e.row(rid)["state"] == "running"


def test_an_escalated_pre_run_round_with_a_held_job_keeps_it_escalated(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([
        fj.job(JOB, status="held", hold_reason="exit_13")]))  # fmt: skip
    _, rid = e.running(None, state="escalated", job=JOB, escalation_kind="pre_run")
    assert e.fin.finalize(rid).status == "unchanged"
    assert e.row(rid)["state"] == "escalated" and e.outbox() == []


def test_a_job_that_ended_with_exit_11_fails_the_round_pre_run_vetoed(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = jenv(tmp_path, fake_tools, fj.job(JOB, status="failed", exit_code=11))
    res = e.fin.finalize(rid)
    assert (res.outcome, res.detail) == ("failed", "pre_run_vetoed")
    failure = json.loads(e.row(rid)["failure"])
    assert (failure["reason"], failure["exit_code"], failure["retryable"]) == (
        "pre_run_vetoed", 11, False,
    )  # fmt: skip
    assert e.reasons(rid) == ["run_failed"]


@pytest.mark.parametrize(
    "job",
    [
        fj.job(JOB, status="failed", exit_code=12),
        fj.job(JOB, status="failed", exit_code=2),
        fj.job(JOB, status="failed", reason="signaled", signal=9),
        fj.job(JOB, status="failed", reason="timeout", exit_code=143),
        fj.job(JOB, status="failed", reason="lost"),
        fj.job(JOB, status="failed", reason="spawn_failed"),
        fj.job(JOB, status="failed", reason="missing_env"),
        fj.job(JOB, status="canceled"),
        fj.job(JOB, status="done"),
    ],
)
def test_a_lost_launch_is_retried_while_launches_remain(
    tmp_path: Path, fake_tools: Toolbox, job: dict[str, Any]
) -> None:
    e, item, rid = jenv(tmp_path, fake_tools, job)
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "retry")
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["job_id"], row["attempt"]) == (
        "queued", "retry_wait", None, 1,
    )  # fmt: skip
    assert json.loads(row["last_failure"])["reason"] == "no_run"
    assert e.reasons(rid) == ["retry"] and e.steps(rid) == ["run_missing", "retry"]
    assert e.launcher.launch(rid).status == "started"  # the next launch is number 2
    assert e.row(rid)["attempt"] == 2


def test_a_lost_launch_with_the_launches_used_up_fails_no_run_with_the_exit_code(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([
        fj.job(JOB, status="failed", exit_code=12)]))  # fmt: skip
    _, rid = e.running(None, job=JOB, attempt=2)
    res = e.fin.finalize(rid)
    assert (res.outcome, res.detail) == ("failed", "no_run")
    failure = json.loads(e.row(rid)["failure"])
    assert (failure["reason"], failure["exit_code"], failure["retryable"]) == ("no_run", 12, False)


def test_a_job_that_is_gone_is_a_lost_launch(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([]))
    _, rid = e.running(None, job=JOB)
    assert e.fin.finalize(rid).outcome == "retry"


def test_a_run_pruned_from_review_run_is_a_lost_launch(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    _, rid = e.running(run_obj("x", state="running"))  # the fake has no such run
    res = e.fin.finalize(rid)
    assert res.outcome == "retry" and e.row(rid)["state"] == "queued"
    assert json.loads(e.row(rid)["run_ids"]) == ["rr-aaaaaaaa"]


def test_inline_running_round_with_no_run_and_no_job_decides_nothing(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    _, rid = e.running(None)
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("deferred", "no_run_no_job")
    assert e.row(rid)["state"] == "running"


# --- held jobs --------------------------------------------------------------------------------


def held_world(job_id: str = JOB) -> dict[str, Any]:
    return fj.world([fj.job(job_id, status="held", hold_reason="exit_13", argv=fj.ARGV)])


def test_a_resumed_sessions_run_fails_retryably_and_its_held_job_is_resolved_first(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    item, rid = e.running(run_obj("x", state="running"), job=JOB)
    e.rr.set_scenario(
        fr.world([run_obj(item, state="failed", reason="stale_head", failure={"retryable": True})])
    )
    res = e.fin.finalize(rid)
    assert res.outcome == "retry"
    (resolve,) = calls(e, "resolve")
    assert resolve.argv[2:] == (JOB, "--as", "failed", "--json", "--actor", "auto:review-watch")
    assert e.row(rid)["job_id"] is None and e.row(rid)["state"] == "queued"
    assert e.steps(rid) == ["job_resolved", "retry"]
    # the retry creates a new job (a new key), never the resolved one
    assert e.launcher.launch(rid).status == "started"


@pytest.mark.parametrize(
    ("state", "kw", "as_"),
    [
        ("done", {}, "done"),
        ("failed", {"reason": "too_large"}, "failed"),
        ("failed", {"reason": "canceled"}, "canceled"),
    ],
)
def test_a_held_job_is_resolved_when_the_run_ends(
    tmp_path: Path, fake_tools: Toolbox, state: str, kw: dict[str, Any], as_: str
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    item, rid = e.running(run_obj("x", state="running"), job=JOB)
    e.rr.set_scenario(fr.world([run_obj(item, state=state, **kw)]))
    assert e.fin.finalize(rid).status == "finalized"
    (resolve,) = calls(e, "resolve")
    assert resolve.argv[3:5] == ("--as", as_)
    assert "job_resolved" in e.steps(rid)


def test_a_held_job_is_not_resolved_while_the_round_escalates(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    item, rid = e.running(run_obj("x", state="running"), job=JOB)
    e.rr.set_scenario(fr.world([run_obj(item, state="escalated")]))
    assert e.fin.finalize(rid).outcome == "escalated"
    assert calls(e, "resolve") == []


def test_not_held_and_a_gone_job_are_success(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([fj.job(JOB, status="done")]))
    item, rid = e.running(run_obj("x", state="running"), job=JOB)
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    assert e.fin.finalize(rid).outcome == "drafted"
    assert len(calls(e, "resolve")) == 1  # refused not_held: success, no job_resolved record
    assert "job_resolved" not in e.steps(rid)
    (tmp_path / "two").mkdir()
    e2 = make_fenv(tmp_path / "two", fake_tools, rr=fr.world(), jc=fj.world([]))
    item2, rid2 = e2.running(run_obj("x", state="running"), job=JOB)
    e2.rr.set_scenario(fr.world([run_obj(item2, state="done")]))
    assert e2.fin.finalize(rid2).outcome == "drafted"


def test_a_resolve_that_fails_keeps_the_round_and_the_next_step_retries(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(
        tmp_path, fake_tools, rr=fr.world(),
        jc=fj.world([fj.job(JOB, status="held", hold_reason="exit_13")],
                    faults=[fj.fault(command="resolve", nth=1, error=fj.error("busy"))]),
    )  # fmt: skip
    item, rid = e.running(run_obj("x", state="running"), job=JOB)
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("deferred", "job_resolve_failed")
    assert e.row(rid)["state"] == "running" and e.db.list_revisions(rid) == []
    assert e.fin.finalize(rid).outcome == "drafted"
    assert len(calls(e, "resolve")) == 2


def test_resolve_job_is_a_reusable_step_for_closure(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    assert e.fin.resolve_job(JOB, "canceled") is True
    assert e.fin.resolve_job(JOB, "canceled") is True  # already resolved: success
    assert e.fin.resolve_job("not a job", "done") is False
    assert e.fin.resolve_job(JOB, "bogus") is False


def test_resolve_job_accepts_not_held_only_for_a_terminal_job(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(
        tmp_path, fake_tools, rr=fr.world(),
        jc=fj.world([fj.job(JOB, status="queued")]),
    )  # fmt: skip
    assert e.fin.resolve_job(JOB, "canceled") is False  # released by hand: still alive
    (tmp_path / "two").mkdir()
    e2 = make_fenv(
        tmp_path / "two", fake_tools, rr=fr.world(), jc=fj.world([fj.job(JOB, status="running")])
    )
    assert e2.fin.resolve_job(JOB, "canceled") is False


def test_resolve_job_sends_the_given_actor(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    assert e.fin.resolve_job(JOB, "canceled", actor="human:me") is True
    [call] = calls(e, "resolve")
    assert call.argv[call.argv.index("--actor") + 1] == "human:me"
