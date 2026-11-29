"""Finalize (#23) against hostile and broken input: drafts, run objects, unavailable tools, a
crash between observing and recording, leases and compare-and-set, two processes."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import finalize as fz
from review_watch import gateway, hooks
from tests import fakes_pr_comment as fpc
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.finalize_harness import PR1, RUN, FEnv, make_fenv, run_obj
from tests.launch_harness import real_backend

WORKER = Path(__file__).parent / "finalize_worker.py"


def done_env(
    tmp_path: Path, tools: Toolbox, draft: Any | None = None, **world: Any
) -> tuple[FEnv, str, str]:
    e = make_fenv(tmp_path, tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    run = run_obj(item, state="done")
    drafts = {RUN: draft} if draft is not None else None
    e.rr.set_scenario(fr.world([run], drafts=drafts, **world))
    return e, item, rid


def good() -> dict[str, Any]:
    return fr.draft(RUN, pr=PR1)


def mutated(fn: Any) -> dict[str, Any]:
    d = copy.deepcopy(good())
    fn(d)
    return d


def meta_of(d: dict[str, Any]) -> dict[str, Any]:
    return d["meta"]["review_run"]


BAD_DRAFTS: dict[str, Any] = {
    "draft_id_differs": mutated(lambda d: d.update(draft_id="01ARZ3NDEKTSV4RRFFQ69G5FAW")),
    "draft_id_malformed": mutated(lambda d: d.update(draft_id="x")),
    "pr_differs": mutated(lambda d: d.update(pr="github.com/acme/widgets#2")),
    "anchor_head_differs": mutated(lambda d: d["anchor"].update(head_sha="b" * 40)),
    "anchor_missing": mutated(lambda d: d.pop("anchor")),
    "meta_missing": mutated(lambda d: d.pop("meta")),
    "meta_extra_key": mutated(lambda d: d["meta"].update(other={})),
    "meta_not_object": mutated(lambda d: d.update(meta=[])),
    "meta_run_id_differs": mutated(lambda d: meta_of(d).update(run_id="rr-bbbbbbbb")),
    "meta_verdict_unknown": mutated(lambda d: meta_of(d).update(verdict="merge")),
    "meta_counts_missing_key": mutated(lambda d: meta_of(d)["severity_counts"].pop("nit")),
    "meta_counts_negative": mutated(lambda d: meta_of(d)["severity_counts"].update(nit=-1)),
    "meta_counts_bool": mutated(lambda d: meta_of(d)["severity_counts"].update(nit=True)),
    "meta_coverage_unknown": mutated(lambda d: meta_of(d)["coverage"].update(status="all")),
    "meta_field_missing": mutated(lambda d: meta_of(d).pop("code_run")),
    "meta_field_added": mutated(lambda d: meta_of(d).update(extra=1)),
    "meta_huge": mutated(lambda d: meta_of(d).update(summary="x" * 70_000)),
    "not_an_object": [],
    "duplicate_keys": '{"draft_id": "a", "draft_id": "b"}',
    "nan": '{"x": NaN}',
    "not_json": "this is not json",
    "empty": "",
    "pr_comment_rejects_it": mutated(lambda d: d.update(findings="nope")),
}


@pytest.mark.parametrize("name", sorted(BAD_DRAFTS))
def test_a_draft_that_fails_a_check_fails_the_round_draft_invalid(
    tmp_path: Path, fake_tools: Toolbox, name: str
) -> None:
    e, item, rid = done_env(tmp_path, fake_tools, BAD_DRAFTS[name])
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("finalized", "draft_invalid"), name
    row = e.row(rid)
    assert row["state"] == "failed" and row["revision"] is None and row["draft_id"] is None
    assert json.loads(row["failure"])["reason"] == "draft_invalid"
    assert e.db.list_revisions(rid) == [] and e.outbox("post-draft") == []
    (note,) = e.outbox("post-attention")
    assert note.payload["details"]["failure_reason"] == "draft_invalid"
    assert len(note.payload) == len(hooks.PAYLOAD_KEYS["post-attention"]) - 1  # ids, no text


def test_a_run_without_a_stored_draft_fails_draft_invalid(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)
    run = run_obj(e.row(rid)["item_id"], state="done")
    e.rr.set_scenario({**fr.world([run]), "drafts": {}})
    assert e.fin.finalize(rid).detail == "draft_invalid"


def test_a_draft_larger_than_a_revision_fails_draft_invalid(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    big = mutated(lambda d: d.update(body="x" * (9 * 1024 * 1024)))
    e, _, rid = done_env(tmp_path, fake_tools, big)
    assert e.fin.finalize(rid).detail == "draft_invalid" and e.db.list_revisions(rid) == []


def test_untrusted_text_never_reaches_argv_or_env(tmp_path: Path, fake_tools: Toolbox) -> None:
    hostile = mutated(lambda d: d.update(body="$(touch /tmp/x); `id` ; ‮ <script>"))
    e, _, rid = done_env(tmp_path, fake_tools, hostile)
    assert e.fin.finalize(rid).outcome == "drafted"
    for tool in (e.rr, e.pc):
        for c in tool.calls:
            assert not any("touch" in a or "script" in a for a in c.argv)
    stored = e.db.get_revision(rid, 1)
    assert json.loads(stored)["body"].startswith("$(touch")  # stored as it came, escaped at show


# --- environmental failures never fail a round ------------------------------------------------


def test_review_run_missing_for_a_cycle_fails_nothing_and_the_next_step_works(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)
    fake_tools.remove("review-run")
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("deferred", "tool_missing")
    assert e.row(rid)["state"] == "running" and e.outbox() == []
    warn = [x for x in e.db.list_events(e.row(rid)["item_id"]) if x.kind == "warning"]
    assert warn[-1].data["code"] == "finalize_deferred" and warn[-1].data["key"] == "tool_missing"
    fr.install(fake_tools, fr.world([run_obj(e.row(rid)["item_id"], state="done")]))
    assert e.fin.finalize(rid).outcome == "drafted"


def test_pr_comment_missing_stores_nothing_and_fails_nothing(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)
    fake_tools.remove("pr-comment")
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("deferred", "tool_missing")
    assert e.row(rid)["state"] == "running" and e.db.list_revisions(rid) == []


@pytest.mark.parametrize(
    "fault",
    [
        fpc.fault(command="draft check", error=fpc.error("failed")),
        fpc.fault(command="draft check", raw={"stdout": "not json", "exit": 0}),
        fpc.fault(command="draft check", raw={"stdout": '{"valid": true}', "exit": 0}),
        fpc.fault(command="draft check", raw={"stdout": '{"valid": false}', "exit": 0}),
        fpc.fault(command="draft check", raw={"stdout": "", "exit": 143}),
    ],
)
def test_an_unusable_draft_check_stores_nothing(
    tmp_path: Path, fake_tools: Toolbox, fault: dict[str, Any]
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world(), pc=fpc.world(faults=[fault]))
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    res = e.fin.finalize(rid)
    assert res.status == "deferred" and res.detail == "draft_check_unavailable"
    assert e.row(rid)["state"] == "running" and e.db.list_revisions(rid) == []


@pytest.mark.parametrize(
    "fault",
    [
        fr.fault(command="show", raw={"stdout": "not json", "exit": 0}),
        fr.fault(command="show", raw={"stdout": "", "exit": 143}),
        fr.fault(command="show", raw={"stdout": '{"error": {"code": "internal"}}', "exit": 1}),
        fr.fault(command="show", raw={"stdout": "[]", "exit": 0}),
        fr.fault(command="show", error=fr.error("failed")),
        fr.fault(command="show", error=fr.error("internal")),
    ],
)
def test_an_unreadable_show_decides_nothing(
    tmp_path: Path, fake_tools: Toolbox, fault: dict[str, Any]
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="done")], faults=[fault]))
    res = e.fin.finalize(rid)
    assert res.status == "deferred", res
    assert e.row(rid)["state"] == "running" and e.row(rid)["failure"] is None


def test_a_run_lookup_that_fails_never_reads_a_job_as_lost(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    from tests import fakes_jobsctl as fj

    e = make_fenv(
        tmp_path, fake_tools, jc=fj.world([fj.job("jb-aaaaaa22", status="failed", exit_code=1)]),
        rr=fr.world(faults=[fr.fault(command="list", raw={"stdout": "garbage", "exit": 0})]),
    )  # fmt: skip
    _, rid = e.running(None, job="jb-aaaaaa22")
    assert e.fin.finalize(rid).status == "deferred" and e.row(rid)["state"] == "running"


# --- a run that is not this round's -----------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"pr": "github.com/acme/widgets#2"},
        {"run_id": "rr-bbbbbbbb"},
        {"labels": []},
        {"labels": ["rw-item=rw-bbbbbbbb", "rw-round=1"]},
    ],
)
def test_a_run_that_is_not_the_rounds_fails_it_contract_mismatch(
    tmp_path: Path, fake_tools: Toolbox, change: dict[str, Any]
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    run = {**run_obj(item, state="done"), "run_id": RUN}
    other = {**run, **change}
    e.rr.set_scenario(
        fr.world([run], overlay={RUN: {k: v for k, v in change.items() if k != "run_id"}})
        if "run_id" not in change
        else {
            **fr.world([run]),
            "faults": [fr.fault(command="show", raw={"stdout": json.dumps(other), "exit": 0})],
        }  # fmt: skip
    )
    res = e.fin.finalize(rid)
    assert res.detail == "lower_contract_mismatch", res
    assert e.row(rid)["state"] == "failed" and e.db.list_revisions(rid) == []


def test_an_unknown_run_state_decides_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="running")], overlay={RUN: {"state": "weird"}}))
    assert e.fin.finalize(rid).status == "deferred" and e.row(rid)["state"] == "running"


# --- crash safety, leases and compare-and-set -------------------------------------------------


def test_a_crash_between_observing_and_recording_loses_nothing(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)

    class Crash(BaseException):
        pass

    def boom(*_a: Any, **_k: Any) -> str:
        raise Crash

    real = hooks.enqueue_post_draft
    monkeypatch.setattr(hooks, "enqueue_post_draft", boom)
    with pytest.raises(Crash):
        e.fin.finalize(rid)
    # the transaction rolled back as a whole: no state change, no revision, no outbox row
    assert e.row(rid)["state"] == "running" and e.db.list_revisions(rid) == []
    assert e.outbox() == [] and e.row(rid)["draft_id"] is None
    lease = e.db.conn.execute("SELECT token FROM leases WHERE name LIKE 'round:%'").fetchone()
    assert lease is None or lease[0].endswith(".released")
    monkeypatch.setattr(hooks, "enqueue_post_draft", real)
    assert e.fin.finalize(rid).outcome == "drafted"
    assert len(e.outbox("post-draft")) == 1


def test_a_held_lease_is_busy_and_writes_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    from review_watch import leases as lz

    e, _, rid = done_env(tmp_path, fake_tools)
    other = lz.Leases(e.db)
    lease = other.acquire(lz.round_lease_name(rid))
    res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("busy", "lease_held") and e.row(rid)["state"] == "running"
    assert e.rr.calls == []
    other.release(lease)
    assert e.fin.finalize(rid).status == "finalized"


def hook_backend(trigger: str, action: Any) -> Any:
    """A backend that runs ``action`` once, just before the first call whose argv holds
    ``trigger``, then runs the call for real."""
    done = threading.Event()

    def backend(call: gateway.Call) -> gateway.Result:
        if trigger in call.argv and not done.is_set():
            done.set()
            action()
        return real_backend(call)

    return backend


def test_a_lease_lost_during_the_draft_read_writes_nothing(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)

    def steal() -> None:
        c = sqlite3.connect(e.root / "state.db")
        c.execute("UPDATE leases SET token = 'stolen' WHERE name LIKE 'round:%'")
        c.commit()
        c.close()

    with gateway.use_backend(hook_backend("--draft", steal)):
        res = e.fin.finalize(rid)
    assert res.status == "lease_lost"
    assert e.row(rid)["state"] == "running" and e.db.list_revisions(rid) == [] and e.outbox() == []


def test_a_round_that_moves_during_the_step_is_reread_once_and_not_finalized_twice(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)

    def reject() -> None:  # a human rejected the round while the draft was being read
        c = sqlite3.connect(e.root / "state.db")
        c.execute("UPDATE rounds SET state = 'rejected', rev = rev + 1 WHERE id = ?", (rid,))
        c.commit()
        c.close()

    with gateway.use_backend(hook_backend("--draft", reject)):
        res = e.fin.finalize(rid)
    assert res.status == "skipped"
    assert e.row(rid)["state"] == "rejected" and e.db.list_revisions(rid) == []
    assert e.outbox() == []


def test_a_round_that_keeps_moving_is_busy(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)

    def bump() -> None:
        c = sqlite3.connect(e.root / "state.db")
        c.execute("UPDATE rounds SET rev = rev + 1 WHERE id = ?", (rid,))
        c.commit()
        c.close()

    def always(call: gateway.Call) -> gateway.Result:
        if "--draft" in call.argv:
            bump()
        return real_backend(call)

    with gateway.use_backend(always):
        res = e.fin.finalize(rid)
    assert (res.status, res.detail) == ("busy", "cas_lost")
    assert e.row(rid)["state"] == "running" and e.db.list_revisions(rid) == []


def test_two_pollers_finalize_a_done_round_once(tmp_path: Path, fake_tools: Toolbox) -> None:
    e, _, rid = done_env(tmp_path, fake_tools)
    e.db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    go = tmp_path / "go"
    procs: list[tuple[subprocess.Popen[bytes], Path]] = []
    for i in range(3):
        out = tmp_path / f"w{i}.json"
        proc = subprocess.Popen(
            [sys.executable, "-I", str(WORKER), str(e.root), str(e.config), str(go), str(out)],
            stdin=subprocess.DEVNULL,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        )
        procs.append((proc, out))
    go.write_text("go")
    for proc, _ in procs:
        assert proc.wait(timeout=120) == 0
    pids = {json.loads(out.read_text())["pid"] for _, out in procs}
    assert len(pids) == 3
    assert e.row(rid)["state"] == "drafted"
    assert len(e.db.list_revisions(rid)) == 1 and len(e.outbox("post-draft")) == 1
    assert e.reasons(rid) == ["draft_stored"]
    time.sleep(0)  # no leftover lease
    lease = e.db.conn.execute("SELECT token FROM leases WHERE name LIKE 'round:%'").fetchone()
    assert lease is None or lease[0].endswith(".released")


def test_finalize_active_visits_each_active_round_and_skips_the_rest(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item1, r1 = e.running(run_obj("x", state="running"), pr_n=1)
    _, r2 = e.new_round(2)  # queued: not finalized
    e.rr.set_scenario(fr.world([run_obj(item1, state="done")]))
    report = e.fin.finalize_active()
    assert [r.round_id for r in report.results] == [r1] and report.finalized == 1
    assert e.row(r2)["state"] == "queued"


def test_a_settings_object_names_the_tools(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_fenv(tmp_path, fake_tools)
    s = fz.FinalizeSettings.from_config(e.loaded, e.root)
    assert s.pr_comment_cmd == ("pr-comment",) and s.jobs_dir == e.root / "jobs"
