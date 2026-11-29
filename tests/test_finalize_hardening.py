"""Finalize (#23) round-1 review fixes: hostile non-string values, terminal retryable, retry-after
clamp, resumed-then-failed escalations, repeated episodes, warning dedupe, oversize output and
the stricter meta and agent-id grammars."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import finalize as fz
from review_watch import gateway
from review_watch.launch import RunLookupError, select_run
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.finalize_harness import JOB, PR1, RUN, FEnv, make_fenv, run_obj
from tests.launch_harness import labels
from tests.test_finalize_jobs import held_world
from tests.test_finalize_runs import seeded
from tests.test_finalize_safety import done_env, good, meta_of, mutated

HOSTILE = [[], {}, [1], {"a": 1}]


def _items(e: FEnv, rid: str, kind: str) -> list[Any]:
    item = rid.split("#")[0]
    return [x for x in e.db.list_events(item) if x.kind == kind]


# --- R1: unhashable values never escape ------------------------------------------------------


@pytest.mark.parametrize("bad", HOSTILE)
def test_a_non_string_run_state_is_deferred(tmp_path: Path, fake_tools: Toolbox, bad: Any) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="running")], overlay={RUN: {"state": bad}}))
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("deferred", "run_state_unknown")
    assert e.row(rid)["state"] == "running"


@pytest.mark.parametrize("bad", HOSTILE)
def test_a_non_string_phase_is_stored_as_none(
    tmp_path: Path, fake_tools: Toolbox, bad: Any
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "running", phase="session")
    e.rr.set_scenario(fr.world([run_obj(item, state="running")], overlay={RUN: {"phase": bad}}))
    assert e.fin.finalize(rid).status in ("noted", "unchanged")
    assert e.row(rid)["phase"] is None and e.row(rid)["state"] == "running"


@pytest.mark.parametrize("bad", HOSTILE)
def test_a_non_string_failure_reason_is_a_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, bad: Any
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "failed", reason="prefetch_failed")
    run = run_obj(item, state="failed", reason="prefetch_failed")
    e.rr.set_scenario(fr.world([run], overlay={RUN: {"reason": bad}}))
    assert e.fin.finalize(rid).detail == "lower_contract_mismatch"
    assert json.loads(e.row(rid)["failure"])["reason"] == "lower_contract_mismatch"


@pytest.mark.parametrize("bad", HOSTILE)
def test_a_non_string_job_status_is_deferred(tmp_path: Path, fake_tools: Toolbox, bad: Any) -> None:
    job = {**fj.job(JOB, status="running"), "status": bad}
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([job]))
    _, rid = e.running(None, job=JOB)
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("deferred", "job_read_failed")
    assert e.row(rid)["state"] == "running"


@pytest.mark.parametrize("bad", HOSTILE)
def test_a_non_string_meta_verdict_is_draft_invalid(
    tmp_path: Path, fake_tools: Toolbox, bad: Any
) -> None:
    draft = mutated(lambda d: meta_of(d).update(verdict=bad))
    e, _, rid = done_env(tmp_path, fake_tools, draft)
    assert e.fin.finalize(rid).detail == "draft_invalid"
    assert e.row(rid)["state"] == "failed"


@pytest.mark.parametrize("field", ["mode", "risk"])
@pytest.mark.parametrize("bad", HOSTILE)
def test_other_non_string_meta_enums_are_draft_invalid(
    tmp_path: Path, fake_tools: Toolbox, field: str, bad: Any
) -> None:
    draft = mutated(lambda d: meta_of(d).update({field: bad}))
    e, _, rid = done_env(tmp_path, fake_tools, draft)
    assert e.fin.finalize(rid).detail == "draft_invalid"


def test_select_run_rejects_a_non_string_state() -> None:
    doc = {"runs": [{"run_id": RUN, "labels": ["a", "b"], "state": []}]}
    with pytest.raises(RunLookupError):
        select_run(doc, "a", "b", ())


def test_a_raising_round_is_deferred_and_the_next_round_still_runs(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    _, first = e.running(None)
    _, second = e.running(None, pr_n=2)
    real = fz.Finalizer._step

    def step(self: fz.Finalizer, held: Any, row: Any) -> Any:
        if row.id == first:
            raise RuntimeError("secret text from a tool")
        return real(self, held, row)

    monkeypatch.setattr(fz.Finalizer, "_step", step)
    report = e.fin.finalize_active()
    by = {r.round_id: r for r in report.results}
    assert (by[first].status, by[first].detail) == ("deferred", "internal_error")
    assert by[second].detail == "no_run_no_job"  # the loop went on
    (warn,) = _items(e, first, "warning")
    assert warn.data["key"] == "internal_error" and "secret" not in json.dumps(warn.data)


# --- R2: terminal failure after the launches are used up --------------------------------------


def test_a_terminal_failure_after_the_launches_are_used_up_is_not_retryable(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), attempt=2)
    run = run_obj(item, state="failed", reason="stale_head", failure={"retryable": True})
    e.rr.set_scenario(fr.world([run]))
    assert e.fin.finalize(rid).outcome == "failed"
    assert json.loads(e.row(rid)["failure"])["retryable"] is False
    (note,) = [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"]
    assert note.payload["details"]["retryable"] is False


# --- R3: retry_after_s -------------------------------------------------------------------------


def _not_before(e: FEnv, rid: str) -> datetime:
    return datetime.strptime(e.row(rid)["not_before"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def test_retry_after_beyond_a_day_is_clamped_to_a_day(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = seeded(
        tmp_path, fake_tools, "failed", reason="stale_head",
        failure={"retryable": True, "retry_after_s": 100_000},
    )  # fmt: skip
    assert e.fin.finalize(rid).outcome == "retry"
    delta = _not_before(e, rid) - datetime.now(UTC)
    assert timedelta(hours=23, minutes=55) < delta <= timedelta(hours=24, minutes=1)
    assert json.loads(e.row(rid)["last_failure"])["retry_after_s"] == 86400


def test_retry_after_is_now_plus_the_seconds(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = seeded(
        tmp_path, fake_tools, "failed", reason="stale_head",
        failure={"retryable": True, "retry_after_s": 600},
    )  # fmt: skip
    e.fin.finalize(rid)
    delta = _not_before(e, rid) - datetime.now(UTC)
    assert timedelta(seconds=540) < delta <= timedelta(seconds=605)


def test_a_null_retry_after_retries_now(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = seeded(
        tmp_path, fake_tools, "failed", reason="stale_head",
        failure={"retryable": True, "retry_after_s": None},
    )  # fmt: skip
    e.fin.finalize(rid)
    assert e.row(rid)["not_before"] is None


# --- R4: a resumed session fails retryably while the round is still escalated ------------------


def test_a_retryable_failure_of_an_escalated_round_retries_through_running(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    item, rid = e.running(run_obj("x", state="running"), job=JOB, state="escalated")
    run = run_obj(item, state="failed", reason="stale_head", failure={"retryable": True})
    e.rr.set_scenario(fr.world([run]))
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "retry")
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["job_id"]) == ("queued", "retry_wait", None)
    assert e.reasons(rid) == ["resumed", "retry"]
    assert e.steps(rid) == ["job_resolved", "retry"]
    assert [x.data["to"] for x in _items(e, rid, "round_state")] == ["queued", "running", "queued"]
    assert len(e.runs_of(e.jc, "resolve")) == 1  # type: ignore[arg-type]
    assert [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"] == []


def test_an_escalated_round_with_the_launches_used_up_fails_not_retryable(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=held_world())
    item, rid = e.running(run_obj("x", state="running"), job=JOB, state="escalated", attempt=2)
    run = run_obj(item, state="failed", reason="stale_head", failure={"retryable": True})
    e.rr.set_scenario(fr.world([run]))
    assert e.fin.finalize(rid).outcome == "failed"
    assert e.row(rid)["state"] == "failed" and e.reasons(rid)[-1] == "run_ended"
    assert json.loads(e.row(rid)["failure"])["retryable"] is False


# --- R5: a second escalation episode not seen between polls ------------------------------------


def test_a_later_escalation_episode_on_an_escalated_round_fires_again(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), state="escalated")
    run = run_obj(item, state="escalated", escalated_at="2026-10-03T10:00:00.000000Z")
    e.rr.set_scenario(fr.world([run]))
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "escalated")
    row = e.row(rid)
    assert (row["state"], row["escalations"]) == ("escalated", 2)
    assert e.reasons(rid) == ["resumed", "run_escalated"]
    (note,) = e.outbox("post-attention")
    assert note.payload["reason"] == "escalated"
    assert e.fin.finalize(rid).status == "unchanged"  # the same episode is not fired twice


def test_a_naive_escalated_at_never_raises_and_is_compared_as_utc(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), state="escalated", session_launched=1)
    run = run_obj(item, state="escalated", escalated_at="2026-10-03T10:00:00")
    e.rr.set_scenario(fr.world([run]))
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "escalated")
    assert e.row(rid)["escalations"] == 2


def test_an_escalation_that_is_not_later_is_unchanged(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), state="escalated", session_launched=1)
    run = run_obj(item, state="escalated", escalated_at="2026-10-02T09:00:00.000000Z")
    e.rr.set_scenario(fr.world([run]))
    assert e.fin.finalize(rid).status == "unchanged"
    assert e.row(rid)["escalations"] == 1 and e.outbox("post-attention") == []


# --- R6: deferred warnings are deduped ---------------------------------------------------------


def test_a_repeated_deferral_warns_once(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)
    fake_tools.remove("review-run")
    for _ in range(3):
        assert e.fin.finalize(rid).status == "deferred"
    assert len(_items(e, rid, "warning")) == 1


def test_a_changed_key_or_a_step_between_warns_again(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    fake_tools.remove("review-run")
    e.fin.finalize(rid)  # tool_missing
    fr.install(fake_tools, fr.world([run_obj(item, state="running")]))
    fr.install(fake_tools, fr.world([run_obj(item, state="running")], overlay={RUN: {"state": []}}))
    e.fin.finalize(rid)  # run_state_unknown: a changed key
    assert [w.data["key"] for w in _items(e, rid, "warning")] == [
        "tool_missing", "run_state_unknown",
    ]  # fmt: skip
    fr.install(fake_tools, fr.world([run_obj(item, state="escalated")]))
    assert e.fin.finalize(rid).status == "finalized"  # a successful step in between
    fr.install(fake_tools, fr.world([run_obj(item, state="running")], overlay={RUN: {"state": []}}))
    e.fin.finalize(rid)
    assert len(_items(e, rid, "warning")) == 3


# --- R7: oversized output fails closed ---------------------------------------------------------


@pytest.fixture
def too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    """``review-run show`` and ``list`` and ``jobsctl show`` print more than the cap."""
    real_rr, real_jc = gateway.review_run, gateway.jobsctl

    def big(argv: Any) -> gateway.Result:
        return gateway.Result(tuple(argv), gateway.Outcome.OUTPUT_TOO_LARGE, None, "x")

    def rr(cmd: Any, args: Any, **kw: Any) -> gateway.Result:
        if args and args[0] in ("show", "list") and "--draft" not in args:
            return big([*cmd, *args])
        return real_rr(cmd, args, **kw)

    def jc(cmd: Any, args: Any, **kw: Any) -> gateway.Result:
        if args and args[0] == "show":
            return big([*cmd, *args])
        return real_jc(cmd, args, **kw)

    monkeypatch.setattr(gateway, "review_run", rr)
    monkeypatch.setattr(gateway, "jobsctl", jc)


def test_an_oversized_run_show_fails_the_round_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, too_large: None
) -> None:
    e, _, rid = seeded(tmp_path, fake_tools, "running")
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("finalized", "lower_contract_mismatch")
    assert e.row(rid)["state"] == "failed"


def test_an_oversized_run_list_fails_the_round_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, too_large: None
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    _, rid = e.running(None)
    assert e.fin.finalize(rid).detail == "lower_contract_mismatch"
    assert e.row(rid)["state"] == "failed"


def test_an_oversized_job_show_fails_the_round_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, too_large: None
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([fj.job(JOB, status="running")]))
    _, rid = e.running(run_obj("x", state="running"), job=JOB)
    e.rr.set_scenario(fr.world())  # no run: the job decides
    assert e.fin.finalize(rid).detail == "lower_contract_mismatch"
    assert e.row(rid)["state"] == "failed"


# --- R8: meta bounds ---------------------------------------------------------------------------


def test_the_good_meta_still_passes() -> None:
    fz.check_meta(meta_of(good()), RUN)


@pytest.mark.parametrize(
    "skipped",
    [
        "x",
        {"file": "f0001", "reason": "size_cap"},
        ["f0001"],
        [{"file": "f0001"}],
        [{"file": "nope", "reason": "size_cap"}],
        [{"file": "f0001", "reason": "other"}],
        [{"file": "f0001", "reason": ["size_cap"]}],
        [{"file": "f0001", "reason": "size_cap", "extra": 1}],
        [{"file": f"f{i % 10000:04d}", "reason": "size_cap"} for i in range(10_000)],
    ],
)
def test_coverage_skipped_is_checked(skipped: Any) -> None:
    meta = copy.deepcopy(meta_of(good()))
    meta["coverage"] = {**meta["coverage"], "status": "partial", "skipped": skipped}
    with pytest.raises(fz.DraftInvalid):
        fz.check_meta(meta, RUN)


def test_a_valid_skipped_list_passes() -> None:
    meta = copy.deepcopy(meta_of(good()))
    meta["coverage"] = {
        **meta["coverage"],
        "status": "partial",
        "skipped": [{"file": "f0001", "reason": "size_cap"}],
    }
    fz.check_meta(meta, RUN)


def test_severity_counts_are_bounded() -> None:
    meta = copy.deepcopy(meta_of(good()))
    meta["severity_counts"]["nit"] = 10**9 + 1
    with pytest.raises(fz.DraftInvalid):
        fz.check_meta(meta, RUN)
    meta["severity_counts"]["nit"] = 10**9
    fz.check_meta(meta, RUN)


# --- R9: run reasons use the run schema's list -------------------------------------------------


@pytest.mark.parametrize("reason", ["draft_invalid", "no_run", "pre_run_vetoed", "tool_missing"])
def test_a_run_reason_only_the_round_can_have_is_a_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, reason: str
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "failed", reason="prefetch_failed")
    e.rr.set_scenario(fr.world([run_obj(item, state="failed", reason="prefetch_failed")],
                               overlay={RUN: {"reason": reason}}))  # fmt: skip
    assert e.fin.finalize(rid).detail == "lower_contract_mismatch"


def test_the_run_reason_list_is_the_pinned_schemas() -> None:
    schema = json.loads(
        (Path(__file__).parent / "schemas" / "review-run" / "defs.json").read_text()
    )
    assert fz.RUN_FAILURE_REASONS == frozenset(schema["$defs"]["failed_reason"]["enum"])


# --- R10: agent id grammar ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent", "launched"),
    [
        ("ag-abcdefg2", 1),
        ("ag-abcdefg1", 0),
        ("ag-abc", 0),
        ("ag-ABCDEFGH", 0),
        ("ag-abcdefgh2", 0),
    ],
)
def test_session_launched_follows_the_agent_id_grammar(
    tmp_path: Path, fake_tools: Toolbox, agent: str, launched: int
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    run = run_obj(item, state="running")
    e.rr.set_scenario(fr.world([run], overlay={RUN: {"agent_id": agent}}))
    e.fin.finalize(rid)
    assert e.row(rid)["session_launched"] == launched


# --- R11: gaps ---------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["failed", "done"])
def test_an_escalated_round_with_a_lost_launch_fails_run_ended_no_run(
    tmp_path: Path, fake_tools: Toolbox, status: str
) -> None:
    job = fj.job(JOB, status=status, **({"exit_code": 12} if status == "failed" else {}))
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world([job]))
    _, rid = e.running(None, job=JOB, state="escalated")
    res = e.fin.finalize(rid)
    assert (res.outcome, res.detail) == ("failed", "no_run")
    assert e.row(rid)["state"] == "failed" and e.reasons(rid) == ["run_ended"]


def test_a_retry_then_success_leaves_no_failed_event_anywhere(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(
        tmp_path, fake_tools, "failed", reason="stale_head", failure={"retryable": True}
    )
    e.fin.finalize(rid)
    assert e.launcher.launch(rid).status == "started"
    new = e.row(rid)["run_id"]
    e.rr.set_scenario(
        fr.world(
            [run_obj(item, state="failed", reason="stale_head", failure={"retryable": True})],
            overlay={new: dict(fr.run(new, state="done", labels=labels(item), pr=PR1))},
            drafts={new: fr.draft(new, pr=PR1)},
        )
    )
    assert e.fin.finalize(rid).outcome == "drafted"
    for ev in e.db.list_events(item):
        assert ev.data.get("to") != "failed" and ev.data.get("reason") not in (
            "run_failed",
            "run_ended",
            "failed",
        ), ev
        assert ev.data.get("step") != "failed", ev
    assert [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"] == []
