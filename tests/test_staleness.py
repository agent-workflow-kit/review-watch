"""Staleness and round closure (issue #24), on the real store, gateway and fakes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway, staleness
from review_watch import leases as lz
from review_watch.discover import PrRead
from review_watch.items import CLOSURE_PENDING_KEY
from review_watch.launch import CANCEL_PENDING_KEY
from review_watch.pollstate import get_json, put_json
from review_watch.staleness import Closer, Decision, apply_pr_read, decide
from review_watch.store import StoreCorrupt
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.launch_harness import Env, lose_answer_after, make_env
from tests.pollharness import add_round

H1 = "a" * 40
H2 = "b" * 40
PR_ID = "PR_1"
ITEM_PR = "github.com/acme/widgets#1"  # the pull request of the items the harness creates


def rr_run(run_id: str, **kw: Any) -> dict[str, Any]:
    """A review-run run object of the items' pull request (the closure only cancels its own)."""
    return fr.run(run_id, **{"pr": ITEM_PR, **kw})


def read(head: str | None = H1, base: str | None = "main", state: str = "open") -> PrRead:
    return PrRead(
        pr="github.com/acme/widgets#1", pr_id=PR_ID, state=state, head_sha=head, base_ref=base
    )


# --- the pure rule ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "ah", "ab", "lh", "lb", "expected"),
    [
        ("drafted", H1, "main", H1, "main", None),
        ("drafted", H1, "main", H2, "main", Decision("stale", "head_moved", "stale_head")),
        ("drafted", H1, "main", H1, "dev", Decision("stale", "base_moved", "retargeted")),
        ("drafted", H1, "main", H2, "dev", Decision("stale", "base_moved", "retargeted")),
        ("drafted", H1, "main", None, None, None),  # unknown facts never mark a round stale
        ("drafted", H1, "main", H1, None, None),
        ("drafted", H1, None, H1, "dev", None),  # an unknown anchor base is not compared
        ("drafted", None, "main", H2, "main", Decision("stale", "head_moved", "stale_head")),
        ("stale", H1, "main", H1, "main", Decision("restore", "anchor_restored")),
        ("stale", H1, "main", H2, "main", None),
        ("stale", H1, "main", H1, "dev", None),  # base still moved
        ("stale", H1, "main", H1, None, None),  # restoring needs known equality
        ("stale", H1, "main", None, "main", None),
        ("stale", None, "main", H1, "main", None),  # a damaged anchor never restores
        ("stale", H1, None, H1, None, Decision("restore", "anchor_restored")),
        ("queued", H1, "main", H2, "main", Decision("refresh")),
        ("queued", H1, "main", H1, "main", None),
        ("queued", H1, "main", None, "main", None),
        ("running", H1, "main", H2, "main", None),
        ("posting", H1, "main", H2, "main", None),
    ],
)
def test_decide(state: str, ah: Any, ab: Any, lh: Any, lb: Any, expected: Decision | None) -> None:
    assert decide(state, ah, ab, lh, lb) == expected


# --- staleness on the store -------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path, fake_tools: Toolbox) -> Env:
    return make_env(tmp_path, fake_tools, jc=fj.world())


def drafted(e: Env, state: str = "drafted", **cols: Any) -> str:
    from tests.test_rounds import mk_item

    iid = mk_item(e.db)
    return add_round(e.db.conn, iid, 1, state=state, head_sha=H1, base_ref="main", **cols)


def row(e: Env, rid: str) -> dict[str, Any]:
    return e.row(rid)


def attention_rows(e: Env, rid: str) -> list[dict[str, Any]]:
    cur = e.db.conn.execute(
        "SELECT data FROM events WHERE hook = 'post-attention' AND round_id = ?", (rid,)
    )
    return [json.loads(r[0]) for r in cur]


def apply(e: Env, r: PrRead) -> list[staleness.Applied]:
    return apply_pr_read(e.db, lz.Leases(e.db), e.book, r)


def test_a_moved_head_marks_a_drafted_round_stale_with_one_attention(env: Env) -> None:
    rid = drafted(env)
    out = apply(env, read(head=H2))
    assert [(a.round_id, a.kind, a.reason) for a in out] == [(rid, "stale", "stale_head")]
    r = row(env, rid)
    assert (r["state"], r["stale_reason"], r["stale_head_sha"]) == ("stale", "stale_head", H2)
    assert r["stale_since"] is not None and r["head_sha"] == H1  # the anchor is kept
    [att] = attention_rows(env, rid)
    assert att["reason"] == "stale" and att["details"]["stale_reason"] == "stale_head"
    events = env.db.list_events(r["item_id"])
    assert [(e.data["from"], e.data["to"], e.data["reason"]) for e in events
            if e.kind == "round_state"] == [("drafted", "stale", "head_moved")]  # fmt: skip


def test_a_moved_base_is_retargeted_and_wins_when_both_moved(env: Env) -> None:
    rid = drafted(env)
    assert apply(env, read(head=H2, base="dev"))[0].reason == "retargeted"
    r = row(env, rid)
    assert (r["state"], r["stale_reason"]) == ("stale", "retargeted")


def test_an_unchanged_or_unknown_read_changes_nothing(env: Env) -> None:
    rid = drafted(env)
    for r in (read(), read(head=None, base=None), read(head=None)):
        assert apply(env, r) == []
    assert row(env, rid)["state"] == "drafted" and row(env, rid)["rev"] == 0
    assert attention_rows(env, rid) == []


def test_the_attention_fires_once_per_round_even_after_a_restore(env: Env) -> None:
    rid = drafted(env)
    apply(env, read(head=H2))
    assert [a.kind for a in apply(env, read(head=H1))] == ["restored"]
    r = row(env, rid)
    assert r["state"] == "drafted"
    assert (r["stale_reason"], r["stale_head_sha"], r["stale_since"]) == (None, None, None)
    apply(env, read(head=H2))
    assert row(env, rid)["state"] == "stale"
    assert len(attention_rows(env, rid)) == 1


def test_a_retargeted_round_returns_only_when_head_and_base_are_both_back(env: Env) -> None:
    rid = drafted(env)
    apply(env, read(head=H1, base="dev"))
    assert apply(env, read(head=H2, base="main")) == []  # base back, head moved
    assert row(env, rid)["state"] == "stale"
    assert [a.kind for a in apply(env, read(head=H1, base="main"))] == ["restored"]


def test_a_stale_round_with_unknown_facts_stays_stale(env: Env) -> None:
    rid = drafted(env)
    apply(env, read(head=H2))
    assert apply(env, read(head=None, base=None)) == []
    assert row(env, rid)["state"] == "stale"


def test_a_queued_round_follows_the_base_too(env: Env) -> None:
    rid = drafted(env, state="queued", queue_reason="waiting_slot")
    assert [a.kind for a in apply(env, read(head=H1, base="dev"))] == ["refreshed"]
    r = row(env, rid)
    assert (r["state"], r["head_sha"], r["base_ref"], r["rev"]) == ("queued", H1, "dev", 1)
    assert attention_rows(env, rid) == []
    assert apply(env, read(head=H1, base=None)) == []  # an unknown base changes nothing
    assert row(env, rid)["base_ref"] == "dev"


def test_a_queued_round_follows_the_head_without_changing_state(env: Env) -> None:
    rid = drafted(env, state="queued", queue_reason="waiting_slot")
    assert [a.kind for a in apply(env, read(head=H2))] == ["refreshed"]
    r = row(env, rid)
    assert (r["state"], r["head_sha"], r["rev"]) == ("queued", H2, 1)
    assert attention_rows(env, rid) == []


@pytest.mark.parametrize("state", ["running", "escalated", "posting", "posted", "closed"])
def test_other_states_are_never_touched(env: Env, state: str) -> None:
    extra: dict[str, Any] = {}
    if state == "closed":
        extra["closed_reason"] = "pr_closed"
    rid = drafted(env, state=state, **extra)
    assert apply(env, read(head=H2, base="dev")) == []
    assert row(env, rid)["state"] == state


def test_a_round_whose_lease_is_held_is_left_alone(env: Env) -> None:
    rid = drafted(env)
    other = lz.Leases(env.db)
    held = other.acquire(lz.round_lease_name(rid))
    out = apply(env, read(head=H2))
    assert [(a.kind, a.reason) for a in out] == [("busy", "lease_held")]
    assert row(env, rid)["state"] == "drafted"
    other.release(held)
    assert apply(env, read(head=H2))[0].kind == "stale"


def test_a_compare_and_set_lost_between_read_and_write_writes_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = drafted(env)
    real = staleness.decide

    def racing(*args: Any) -> Decision | None:
        env.db.conn.execute("UPDATE rounds SET rev = rev + 1 WHERE id = ?", (rid,))
        return real(*args)

    monkeypatch.setattr(staleness, "decide", racing)
    out = apply(env, read(head=H2))
    assert [a.kind for a in out] == ["busy"]
    assert row(env, rid)["state"] == "drafted" and attention_rows(env, rid) == []


def test_a_failed_attention_rolls_the_transition_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = drafted(env)

    def boom(*_a: Any, **_k: Any) -> str:
        raise staleness.StoreError("outbox down")

    monkeypatch.setattr(staleness, "enqueue_attention", boom)
    out = apply(env, read(head=H2))  # a store failure is this round's, never the whole read's
    assert [(a.round_id, a.kind, a.reason) for a in out] == [(rid, "busy", "store_error")]
    assert row(env, rid)["state"] == "drafted"  # the move and its event are one transaction


def test_a_store_failure_on_a_round_is_reported_as_busy_not_raised(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = drafted(env)

    def damaged(self: lz.Leases, name: str, *a: Any, **k: Any) -> lz.Lease:
        raise staleness.StoreError("lease row damaged")

    monkeypatch.setattr(lz.Leases, "acquire", damaged)
    out = apply(env, read(head=H2))
    assert [(a.round_id, a.kind, a.reason) for a in out] == [(rid, "busy", "store_error")]
    assert row(env, rid)["state"] == "drafted"


def test_a_closed_pull_request_is_not_staleness(env: Env) -> None:
    with pytest.raises(ValueError):
        apply(env, read(state="merged"))


# --- closure ----------------------------------------------------------------------------------


def calls(tool: Any, command: str) -> list[Any]:
    return [c for c in tool.calls if c.extra.get("command") == command]


def closer(e: Env) -> Closer:
    return Closer(e.db, lz.Leases(e.db), e.settings)


def launched_job(e: Env) -> tuple[str, str, str]:
    item, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "started" and res.job_id
    return item, rid, res.job_id


def close_pr(e: Env, how: str = "merged") -> None:
    e.book.items.record_pr_read(PR_ID, how)


def test_closing_records_the_round_in_the_same_transaction(env: Env) -> None:
    _, rid, _ = launched_job(env)
    close_pr(env)
    assert row(env, rid)["state"] == "closed"
    assert rid in get_json(env.db.conn, CLOSURE_PENDING_KEY)


def test_drafted_and_stale_rounds_leave_nothing_pending(env: Env) -> None:
    drafted(env)
    close_pr(env)
    assert get_json(env.db.conn, CLOSURE_PENDING_KEY) in (None, {})


def test_a_queued_job_is_canceled_when_the_pr_merges(env: Env) -> None:
    assert env.jc is not None
    _, rid, job = launched_job(env)
    other = "jb-aaaaaa42"
    env.jc.set_scenario(fj.world([fj.job(other, status="queued")]))  # a job that is not ours
    close_pr(env)
    [res] = closer(env).settle()
    assert (res.round_id, res.status) == (rid, "settled")
    cancels = calls(env.jc, "cancel")
    assert [c.extra.get("job") or c.argv[-1] for c in cancels] != []
    assert all(other not in " ".join(c.argv) for c in env.jc.calls)
    assert get_json(env.db.conn, CLOSURE_PENDING_KEY) == {}
    assert job in " ".join(" ".join(c.argv) for c in cancels)


def test_a_second_settle_has_nothing_to_do(env: Env) -> None:
    assert env.jc is not None
    launched_job(env)
    close_pr(env)
    closer(env).settle()
    before = len(env.jc.calls) + len(env.rr.calls)
    assert closer(env).settle() == []
    assert len(env.jc.calls) + len(env.rr.calls) == before


def test_a_running_job_with_no_run_is_left_until_its_run_exists(env: Env) -> None:
    assert env.jc is not None
    item, rid, job = launched_job(env)
    env.jc.set_scenario(fj.world(overlay={job: fj.job_fields(status="running")}))
    close_pr(env)
    [res] = closer(env).settle()
    assert (res.status, res.detail) == ("pending", "job_running_no_run")
    assert calls(env.jc, "cancel") == [] and calls(env.rr, "cancel") == []
    assert rid in get_json(env.db.conn, CLOSURE_PENDING_KEY)
    # the run appears: it, not the job, is cancelled
    live = rr_run("rr-aaaaaaa5", labels=[f"rw-item={item}", "rw-round=1"])
    env.rr.set_scenario(fr.world([live]))
    [res] = closer(env).settle()
    assert res.status == "settled"
    assert "rr-aaaaaaa5" in calls(env.rr, "cancel")[0].argv
    assert calls(env.jc, "cancel") == []


def test_a_job_that_started_between_show_and_cancel_is_not_force_cancelled(env: Env) -> None:
    """``jobsctl cancel`` refuses a running job (exit 20, ``live``): re-read, never ``--force``."""
    assert env.jc is not None
    _, rid, job = launched_job(env)
    env.jc.set_scenario(
        fj.world(
            overlay={job: fj.job_fields(status="queued")},
            faults=[fj.fault(command="cancel", error=fj.error("refused", reason="live"))],
        )
    )
    close_pr(env)
    [res] = closer(env).settle()
    assert res.status == "pending"
    assert all("--force" not in c.argv for c in env.jc.calls)


def test_a_held_job_is_resolved_canceled(env: Env) -> None:
    assert env.jc is not None
    _, rid, job = launched_job(env)
    env.jc.set_scenario(
        fj.world(overlay={job: fj.job_fields(status="held", hold_reason="exit_13")})
    )
    close_pr(env)
    [res] = closer(env).settle()
    assert res.status == "settled"
    [resolve] = calls(env.jc, "resolve")
    assert "canceled" in resolve.argv and job in resolve.argv


def test_an_ended_job_needs_no_cancel(env: Env) -> None:
    assert env.jc is not None
    _, rid, job = launched_job(env)
    env.jc.set_scenario(fj.world(overlay={job: fj.job_fields(status="done")}))
    close_pr(env)
    assert closer(env).settle()[0].status == "settled"
    assert calls(env.jc, "cancel") == []


def test_a_lost_cancel_answer_is_repeated_and_the_job_ends_canceled(env: Env) -> None:
    assert env.jc is not None
    _, rid, job = launched_job(env)
    close_pr(env)
    with gateway.use_backend(lose_answer_after("cancel")):
        [first] = closer(env).settle()
    assert first.status == "pending"
    [second] = closer(env).settle()
    assert second.status == "settled"
    shown = [c for c in env.jc.calls if c.extra.get("command") == "show"]
    assert shown  # the second pass read the job: it was already canceled by the lost call


def test_a_failing_tool_keeps_the_round_pending(env: Env) -> None:
    assert env.jc is not None
    _, rid, job = launched_job(env)
    env.jc.set_scenario(
        fj.world(
            overlay={job: fj.job_fields(status="queued")},
            faults=[fj.fault(command="cancel", error=fj.error("busy"))],
        )
    )
    close_pr(env)
    [res] = closer(env).settle()
    assert (res.status, res.detail) == ("pending", "job_cancel_failed")
    assert rid in get_json(env.db.conn, CLOSURE_PENDING_KEY)


def test_a_job_left_by_a_failed_pass_env_cancel_is_canceled_on_closure(env: Env) -> None:
    assert env.jc is not None
    item, rid = env.new_round()
    stray = "jb-aaaaaa77"
    env.jc.set_scenario(fj.world([fj.job(stray, status="queued")]))
    put_json(env.db.conn, CANCEL_PENDING_KEY, {rid: stray}, env.db.now())
    close_pr(env)
    [res] = closer(env).settle()
    assert res.status == "settled"
    assert stray in " ".join(" ".join(c.argv) for c in calls(env.jc, "cancel"))
    assert get_json(env.db.conn, CANCEL_PENDING_KEY) == {}


def test_a_job_found_by_key_with_foreign_labels_is_never_cancelled(env: Env) -> None:
    assert env.jc is not None
    item, rid = env.new_round()  # queued, no job recorded: the launch crashed after ``add``
    key = f"review:{rid}:1"
    foreign = fj.job("jb-aaaaaa55", status="queued", unique_key=key, labels=["owner=someone"])
    env.jc.set_scenario(fj.world([foreign]))
    close_pr(env)
    [res] = closer(env).settle()
    assert res.status == "settled"
    assert calls(env.jc, "cancel") == []


def test_a_job_found_by_key_with_this_rounds_labels_is_cancelled(env: Env) -> None:
    assert env.jc is not None
    item, rid = env.new_round()
    key = f"review:{rid}:1"
    mine = fj.job(
        "jb-aaaaaa56",
        status="queued",
        unique_key=key,
        labels=["owner=review-watch", f"rw-item={item}", "rw-round=1", f"pr={ITEM_PR}"],
    )
    env.jc.set_scenario(fj.world([mine]))
    close_pr(env)
    assert closer(env).settle()[0].status == "settled"
    assert "jb-aaaaaa56" in " ".join(" ".join(c.argv) for c in calls(env.jc, "cancel"))


def test_a_pending_round_that_is_not_closed_is_dropped_without_a_call(env: Env) -> None:
    assert env.jc is not None
    item, rid = env.new_round()
    put_json(env.db.conn, CLOSURE_PENDING_KEY, {rid: env.db.now()}, env.db.now())
    [res] = closer(env).settle()
    assert (res.status, res.detail) == ("dropped", "not_closed")
    assert env.jc.calls == [] and env.rr.calls == []
    assert get_json(env.db.conn, CLOSURE_PENDING_KEY) == {}


def test_a_round_whose_lease_is_held_is_settled_later(env: Env) -> None:
    assert env.jc is not None
    _, rid, _ = launched_job(env)
    close_pr(env)
    other = lz.Leases(env.db)
    held = other.acquire(lz.round_lease_name(rid))
    before = len(env.jc.calls)
    assert closer(env).settle()[0].status == "busy"
    assert len(env.jc.calls) == before
    other.release(held)
    assert closer(env).settle()[0].status == "settled"


def test_inline_a_live_run_is_cancelled_by_its_labels(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    e.rr.set_scenario(fr.world([rr_run("rr-aaaaaaa2", labels=[f"rw-item={item}", "rw-round=1"])]))
    res = e.launcher.launch(rid)  # adopts that run
    assert res.status == "adopted"
    close_pr(e, "closed")
    [done] = closer(e).settle()
    assert done.status == "settled"
    [cancel] = calls(e.rr, "cancel")
    assert "rr-aaaaaaa2" in cancel.argv and "auto:review-watch" in cancel.argv


def test_a_terminal_run_is_a_no_op(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    put_json(e.db.conn, CLOSURE_PENDING_KEY, {}, e.db.now())
    e.rr.set_scenario(
        fr.world([rr_run("rr-aaaaaaa3", state="done", labels=[f"rw-item={item}", "rw-round=1"])])
    )
    e.db.conn.execute(
        "UPDATE rounds SET state = 'closed', queue_reason = NULL, closed_reason = 'pr_closed'"
    )
    put_json(e.db.conn, CLOSURE_PENDING_KEY, {rid: e.db.now()}, e.db.now())
    assert closer(e).settle()[0].status == "settled"
    assert calls(e.rr, "cancel") == []


def test_a_run_of_another_round_is_never_cancelled(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    e.rr.set_scenario(fr.world([rr_run("rr-aaaaaaa4", labels=["rw-item=other", "rw-round=1"])]))
    close_pr(e)
    assert closer(e).settle()[0].status == "settled"
    assert calls(e.rr, "cancel") == []


def test_a_listing_with_foreign_labels_stops_the_settlement(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    bad = {"runs": [rr_run("rr-aaaaaaa4", labels=["rw-item=other"])]}
    e.rr.set_scenario(fr.world(faults=[fr.fault(command="list", raw={"stdout": json.dumps(bad)})]))
    close_pr(e)
    [res] = closer(e).settle()
    assert (res.status, res.detail) == ("pending", "run_lookup_invalid")
    assert calls(e.rr, "cancel") == []


def test_a_listing_that_cannot_prove_it_is_complete_stays_pending(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    e.rr.set_scenario(fr.world(faults=[fr.fault(command="list", error=fr.error("internal"))]))
    close_pr(e)
    [res] = closer(e).settle()
    assert (res.status, res.detail) == ("pending", "run_lookup_failed")


def test_a_pr_closed_under_posting_closes_unconfirmed_and_nothing_is_cancelled(env: Env) -> None:
    rid = drafted(env, state="posting", post_intent='{"a":1}')
    close_pr(env, "closed")
    r = row(env, rid)
    assert (r["state"], r["closed_reason"], r["post_unconfirmed"]) == ("closed", "pr_closed", 1)
    assert closer(env).settle() == []


# --- the cancel answer, ownership, damage (review round 1) --------------------------------------


def _live_run_env(tmp_path: Path, fake_tools: Toolbox, faults: list[Any] | None = None) -> Any:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    labels = [f"rw-item={item}", "rw-round=1"]
    e.rr.set_scenario(fr.world([rr_run("rr-aaaaaaa2", labels=labels)], faults=faults or []))
    assert e.launcher.launch(rid).status == "adopted"
    close_pr(e, "closed")
    return e, rid


def test_a_cancel_the_runner_acknowledged_lands_and_the_round_is_forgotten(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, rid = _live_run_env(tmp_path, fake_tools, [fr.fault(command="cancel", cancel_pending=True)])
    [res] = closer(e).settle()  # the run stays running but cancel_requested_at is recorded
    assert res.status == "settled"
    assert rid not in get_json(e.db.conn, CLOSURE_PENDING_KEY)


def test_a_cancel_with_an_unparseable_body_stays_pending(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, rid = _live_run_env(
        tmp_path, fake_tools, [fr.fault(command="cancel", raw={"stdout": "not json"})]
    )
    [res] = closer(e).settle()
    assert (res.status, res.detail) == ("pending", "run_cancel_unconfirmed")
    assert rid in get_json(e.db.conn, CLOSURE_PENDING_KEY)


def test_a_cancel_answer_without_a_recorded_request_stays_pending(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    body = {"schema_version": 1, "run": {"state": "running", "cancel_requested_at": None}}
    e, rid = _live_run_env(
        tmp_path, fake_tools, [fr.fault(command="cancel", raw={"stdout": json.dumps(body)})]
    )
    [res] = closer(e).settle()
    assert (res.status, res.detail) == ("pending", "run_cancel_unconfirmed")


def test_a_run_of_another_pull_request_with_our_labels_is_left_alone(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    item, rid = e.new_round()
    foreign = fr.run(
        "rr-aaaaaaa6", pr="github.com/acme/widgets#99", labels=[f"rw-item={item}", "rw-round=1"]
    )
    e.rr.set_scenario(fr.world([foreign]))
    close_pr(e)
    assert closer(e).settle()[0].status == "settled"
    assert calls(e.rr, "cancel") == []


def test_a_job_found_by_key_without_the_pr_label_is_never_cancelled(env: Env) -> None:
    assert env.jc is not None
    item, rid = env.new_round()
    key = f"review:{rid}:1"
    other_pr = fj.job(
        "jb-aaaaaa57",
        status="queued",
        unique_key=key,
        labels=["owner=review-watch", f"rw-item={item}", "rw-round=1", "pr=github.com/acme/x#9"],
    )
    env.jc.set_scenario(fj.world([other_pr]))
    close_pr(env)
    assert closer(env).settle()[0].status == "settled"
    assert calls(env.jc, "cancel") == []


def test_a_job_that_is_still_starting_is_cancelled_on_closure(env: Env) -> None:
    assert env.jc is not None
    _, rid, job = launched_job(env)
    env.jc.set_scenario(fj.world(overlay={job: fj.job_fields(status="starting")}))
    close_pr(env)
    [res] = closer(env).settle()
    assert (res.round_id, res.status) == (rid, "settled")
    assert job in " ".join(" ".join(c.argv) for c in calls(env.jc, "cancel"))


def test_a_damaged_closure_list_is_an_error_not_an_empty_list(env: Env) -> None:
    for damaged in ("not json", "[]", '"x"'):
        env.db.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
            (CLOSURE_PENDING_KEY, damaged, env.db.now()),
        )
        with pytest.raises(StoreCorrupt):
            closer(env).pending()


def test_closing_a_round_refuses_to_overwrite_a_damaged_closure_list(env: Env) -> None:
    _, rid, _ = launched_job(env)
    env.db.conn.execute(
        "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
        (CLOSURE_PENDING_KEY, "[1]", env.db.now()),
    )
    with pytest.raises(StoreCorrupt):
        close_pr(env)
    assert row(env, rid)["state"] != "closed"  # nothing was half-written


@pytest.mark.parametrize(
    ("sha", "usable"),
    [("a" * 40, True), ("b" * 64, True), ("a" * 41, False), ("A" * 40, False), ("a" * 39, False)],
)
def test_a_pr_read_accepts_a_40_or_64_digit_head(sha: str, usable: bool) -> None:
    from review_watch import discover

    got = discover._read_head({"head": {"sha": sha}})
    assert got == (sha if usable else None)
