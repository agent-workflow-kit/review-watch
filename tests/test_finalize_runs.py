"""Finalize (#23): every row of the run-outcomes table that a run object decides, drafts,
retries and escalation, against the fake review-run, fake pr-comment and fake jobsctl."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import leases as lz
from review_watch.discover import PrRead
from review_watch.staleness import apply_pr_read
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.finalize_harness import PR1, RUN, FEnv, make_fenv, run_obj
from tests.launch_harness import labels
from tests.schema_helpers import assert_valid


def seeded(tmp_path: Path, tools: Toolbox, state: str, **kw: Any) -> tuple[FEnv, str, str]:
    """A running round whose run (``state``) is already in the fake review-run."""
    e = make_fenv(tmp_path, tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    run = run_obj(item, state=state, **kw)
    e.rr.set_scenario(fr.world([run]))
    return e, item, rid


def test_done_run_is_stored_as_revision_one_and_queues_post_draft(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "done")
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome, res.run_id) == ("finalized", "drafted", RUN)
    row = e.row(rid)
    assert row["state"] == "drafted" and row["draft_id"] == "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    assert row["revision"] == 1 and row["session_launched"] == 1 and row["phase"] is None
    assert row["run_id"] == RUN and json.loads(row["run_ids"]) == [RUN]
    assert row["head_sha"] == fr.SHA and row["drafted_at"]
    meta = json.loads(row["meta"])
    assert meta["run_id"] == RUN and meta["verdict"] == "comment"
    (rev,) = e.db.list_revisions(rid)
    assert (rev.n, rev.kind, rev.author) == (1, "draft", None)
    stored = e.db.get_revision(rid, 1)
    assert rev.sha256 == __import__("hashlib").sha256(stored).hexdigest()
    assert json.loads(stored)["draft_id"] == row["draft_id"]
    (ob,) = e.outbox("post-draft")
    assert ob.payload["draft_id"] == row["draft_id"] and ob.payload["verdict"] == "comment"
    assert ob.payload["severity_counts"]["minor"] == 1 and ob.payload["coverage_status"] == "full"
    assert e.reasons(rid) == ["draft_stored"] and e.steps(rid) == ["drafted"]
    checks = [c for c in e.pc.calls if c.argv[1:3] == ("draft", "check")]
    assert len(checks) == 1 and json.loads(checks[0].stdin or "")["draft_id"] == row["draft_id"]


def test_the_drafted_round_is_a_valid_round_object(tmp_path: Path, fake_tools: Toolbox) -> None:
    from review_watch import views

    e, item, rid = seeded(tmp_path, fake_tools, "done")
    e.fin.finalize(rid)
    obj = views.latest_round(e.db.conn, item)
    assert obj is not None and obj["state"] == "drafted"
    assert_valid(obj, "defs", "round")
    for ev in e.db.list_events(item):
        if ev.kind in ("finalize", "round_state"):
            record = {"ts": ev.ts, "level": ev.level, "event": ev.kind, **ev.data}
            assert_valid(record, "log")
    assert any(ev.kind == "finalize" for ev in e.db.list_events(item))


def test_a_second_step_after_drafted_does_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = seeded(tmp_path, fake_tools, "done")
    assert e.fin.finalize(rid).status == "finalized"
    again = e.fin.finalize(rid)
    assert (again.status, again.detail) == ("skipped", "not_active")
    assert len(e.outbox("post-draft")) == 1 and len(e.db.list_revisions(rid)) == 1


def test_a_running_run_records_phase_and_session_without_a_state_change(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "running", phase="code_run")
    res = e.fin.finalize(rid)
    assert res.status == "noted"
    row = e.row(rid)
    assert (row["state"], row["phase"], row["session_launched"]) == ("running", "code_run", 0)
    e.rr.set_scenario(fr.world([run_obj(item, state="running", phase="session")]))
    assert e.fin.finalize(rid).status == "noted"
    assert (e.row(rid)["phase"], e.row(rid)["session_launched"]) == ("session", 1)
    assert e.fin.finalize(rid).status == "unchanged"
    assert e.reasons(rid) == []  # no round_state record for an in-place note


def test_a_round_launched_through_a_job_finds_its_run_by_labels(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), jc=fj.world())
    item, rid = e.running(None, job=fj.job("jb-aaaaaa22", status="running")["id"])
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    e.jc.set_scenario(fj.world([fj.job("jb-aaaaaa22", status="done")]))  # type: ignore[union-attr]
    res = e.fin.finalize(rid)
    assert res.outcome == "drafted"
    row = e.row(rid)
    assert row["run_id"] == RUN and json.loads(row["run_ids"]) == [RUN]
    assert e.steps(rid)[0] == "run_found"


# --- escalation -------------------------------------------------------------------------------


def test_an_escalated_run_escalates_the_round_once_and_fires_nothing_twice(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = seeded(tmp_path, fake_tools, "escalated", reason="blocked")
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "escalated")
    row = e.row(rid)
    assert (row["state"], row["escalation_kind"], row["escalations"]) == ("escalated", "session", 1)
    assert row["session_launched"] == 1
    (note,) = e.outbox("post-attention")
    assert note.payload["reason"] == "escalated" and note.payload["details"]["kind"] == "session"
    for _ in range(3):
        assert e.fin.finalize(rid).status == "unchanged"
    assert len(e.outbox("post-attention")) == 1 and e.row(rid)["escalations"] == 1


def test_two_escalation_episodes_give_events_one_and_two(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "escalated")
    e.fin.finalize(rid)
    # a human answered through agent-spawn: the run goes on, then asks again
    e.rr.set_scenario(fr.world([run_obj(item, state="running")]))
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "resumed") and e.row(rid)[
        "state"
    ] == "running"
    e.rr.set_scenario(fr.world([run_obj(item, state="escalated")]))
    assert e.fin.finalize(rid).outcome == "escalated"
    ids = [o.event_id for o in e.outbox("post-attention")]
    assert ids == [f"{rid}-post-attention-1", f"{rid}-post-attention-2"]
    assert e.row(rid)["escalations"] == 2
    assert e.reasons(rid) == ["run_escalated", "resumed", "run_escalated"]


def test_an_escalated_round_whose_run_finishes_is_drafted_through_running(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "escalated")
    e.fin.finalize(rid)
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    assert e.fin.finalize(rid).outcome == "drafted"
    assert e.row(rid)["state"] == "drafted" and e.row(rid)["escalation_kind"] is None
    assert e.reasons(rid) == ["run_escalated", "resumed", "draft_stored"]


def test_an_escalated_round_whose_run_expired_fails_run_ended(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "escalated")
    e.fin.finalize(rid)
    e.rr.set_scenario(fr.world([run_obj(item, state="failed", reason="expired")]))
    res = e.fin.finalize(rid)
    assert (res.outcome, res.detail) == ("failed", "expired")
    assert e.row(rid)["state"] == "failed" and e.reasons(rid)[-1] == "run_ended"
    failed = [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"]
    assert len(failed) == 1


# --- failed runs and retries ------------------------------------------------------------------


def test_a_retryable_failure_moves_to_queued_never_through_failed(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(
        tmp_path, fake_tools, "failed", reason="prefetch_failed",
        failure={"retryable": True, "retry_after_s": 90, "lower_code": "rate_limited"},
    )  # fmt: skip
    res = e.fin.finalize(rid)
    assert (res.status, res.outcome) == ("finalized", "retry")
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["attempt"]) == ("queued", "retry_wait", 1)
    assert row["run_id"] is None and row["job_id"] is None and row["failure"] is None
    assert json.loads(row["run_ids"]) == [RUN] and row["not_before"] is not None
    last = json.loads(row["last_failure"])
    assert last == {
        "reason": "prefetch_failed", "retryable": True, "retry_after_s": 90, "exit_code": 12,
        "lower_reason": None,
    }  # fmt: skip
    assert e.reasons(rid) == ["retry"]
    assert [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"] == []
    assert_valid(json.loads(row["last_failure"]), "defs", "failure")


def test_retry_after_is_honored_and_a_retry_never_reads_the_failed_run_again(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(
        tmp_path, fake_tools, "failed", reason="prefetch_failed",
        failure={"retryable": True, "retry_after_s": 3600},
    )  # fmt: skip
    e.fin.finalize(rid)
    delta = datetime.strptime(e.row(rid)["not_before"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=UTC
    ) - datetime.now(UTC)
    assert timedelta(seconds=3500) < delta <= timedelta(seconds=3605)
    assert e.launcher.launch(rid).detail == "not_due"  # poll does not submit before not_before
    e.db.conn.execute("UPDATE rounds SET not_before = NULL WHERE id = ?", (rid,))
    shows_before = len(e.runs_of(e.rr, "show"))
    res = e.launcher.launch(rid)
    assert res.status == "started" and res.run_id != RUN  # a new run, never the failed one
    assert e.row(rid)["attempt"] == 2
    assert len(e.runs_of(e.rr, "show")) == shows_before  # the failed run was not read again


def test_a_retryable_failure_then_success_leaves_no_failed_record(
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
    states = [e.data["to"] for e in e.db.list_events(item) if e.kind == "round_state"]
    assert "failed" not in states and e.row(rid)["failure"] is None
    assert [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"] == []


def test_max_attempts_two_gives_exactly_two_launches(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, item, rid = seeded(
        tmp_path, fake_tools, "failed", reason="stale_head", failure={"retryable": True}
    )
    assert e.fin.finalize(rid).outcome == "retry"
    assert e.launcher.launch(rid).status == "started"  # launch 2
    new = e.row(rid)["run_id"]
    e.rr.set_scenario(
        fr.world(
            [run_obj(item, state="failed", reason="stale_head", failure={"retryable": True})],
            overlay={
                new: dict(
                    fr.run(
                        new,
                        state="failed",
                        reason="stale_head",
                        labels=labels(item),
                        pr=PR1,
                        failure={"retryable": True},
                    )  # fmt: skip
                )
            },
        )
    )
    res = e.fin.finalize(rid)
    assert (res.outcome, res.detail) == ("failed", "stale_head")
    row = e.row(rid)
    assert row["state"] == "failed" and row["attempt"] == 2
    assert json.loads(row["failure"])["reason"] == "stale_head"
    assert len(e.runs_of(e.rr, "run")) == 1  # the second launch; the first is the seeded run
    assert len([o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"]) == 1
    assert e.reasons(rid) == ["retry", "launched", "run_failed"]


@pytest.mark.parametrize(
    "reason", ["too_large", "canceled", "session_failed", "timeout", "expired", "internal"]
)
def test_a_failure_that_is_not_retryable_fails_the_round(
    tmp_path: Path, fake_tools: Toolbox, reason: str
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "failed", reason=reason)
    res = e.fin.finalize(rid)
    assert (res.outcome, res.detail) == ("failed", reason)
    row = e.row(rid)
    failure = json.loads(row["failure"])
    assert row["state"] == "failed" and failure["reason"] == reason
    assert failure["retryable"] is False
    assert_valid(failure, "defs", "failure")
    (note,) = [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"]
    assert note.payload["details"]["failure_reason"] == reason


def test_a_retryable_failure_with_launches_used_up_fails_with_the_runs_failure(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), attempt=2)
    e.rr.set_scenario(
        fr.world(
            [
                run_obj(
                    item,
                    state="failed",
                    reason="prefetch_failed",
                    failure={"retryable": True, "retry_after_s": 5},
                )
            ]
        )  # fmt: skip
    )
    assert e.fin.finalize(rid).outcome == "failed"
    failure = json.loads(e.row(rid)["failure"])
    assert (failure["reason"], failure["retry_after_s"]) == ("prefetch_failed", 5)
    assert failure["retryable"] is False  # the launches are used up: the failure is final
    (note,) = [o for o in e.outbox("post-attention") if o.payload["reason"] == "failed"]
    assert note.payload["details"]["retryable"] is False


def test_a_failed_run_with_an_unknown_reason_is_a_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, item, rid = seeded(tmp_path, fake_tools, "failed", reason="prefetch_failed")
    run = run_obj(item, state="failed", reason="prefetch_failed")
    run["reason"] = "<script>"
    e.rr.set_scenario(fr.world([run]))
    assert e.fin.finalize(rid).detail == "lower_contract_mismatch"
    assert json.loads(e.row(rid)["failure"])["reason"] == "lower_contract_mismatch"


def _draft_with_base(base: Any) -> dict[str, Any]:
    doc = fr.draft(RUN, pr=PR1)
    doc["anchor"]["base_ref"] = base
    return doc


@pytest.mark.parametrize("queued_base", ["main", None])
def test_a_drafted_round_records_the_drafts_base_ref_anchor(
    tmp_path: Path, fake_tools: Toolbox, queued_base: str | None
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), base_ref=queued_base)
    e.rr.set_scenario(
        fr.world([run_obj(item, state="done")], drafts={RUN: _draft_with_base("release")})
    )
    assert e.fin.finalize(rid).outcome == "drafted"
    assert e.row(rid)["base_ref"] == "release"


@pytest.mark.parametrize("bad", [None, "", 7, "x" * 300, "a\x00b"])
def test_an_unusable_draft_base_ref_leaves_the_rounds_base_ref_alone(
    tmp_path: Path, fake_tools: Toolbox, bad: Any
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="done")], drafts={RUN: _draft_with_base(bad)}))
    e.fin.finalize(rid)  # drafted or failed, the unusable anchor is never stored
    assert e.row(rid)["base_ref"] == "main"


def test_a_base_move_marks_the_drafted_round_retargeted(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"), base_ref=None)
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    assert e.fin.finalize(rid).outcome == "drafted"
    assert e.row(rid)["base_ref"] == "main"
    moved = PrRead(pr=PR1, pr_id="PR_1", state="open", head_sha=fr.SHA, base_ref="release")
    apply_pr_read(e.db, lz.Leases(e.db), e.book, moved)
    row = e.row(rid)
    assert (row["state"], row["stale_reason"]) == ("stale", "retargeted")
