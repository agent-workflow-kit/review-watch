"""``poll --no-start`` with rounds in progress: staleness, closure and the cancel of their jobs
(issue #24), through the real CLI and the fakes of forgectl, review-run and jobsctl."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from review_watch import discover, poll, pollstate
from review_watch.config import load_config
from review_watch.leases import Leases, round_lease_name
from review_watch.store import Store, StoreError
from tests import fakes_forgectl as ff
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.pollharness import Cli, add_round, write_config
from tests.schema_helpers import assert_valid
from tests.test_poll import GH_PR, fix, install, poll_json

H2 = "c" * 40


@pytest.fixture
def rw(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Cli:
    return Cli(capsys, write_config(tmp_path / "config.yaml", ["github.com"]))


def first_item(rw: Cli, fake_tools: Toolbox) -> tuple[FakeTool, str]:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    with Store.open() as store:
        (iid,) = store.conn.execute("SELECT id FROM items").fetchone()
    return tool, iid


def round_row(rid: str) -> dict[str, Any]:
    with Store.open() as store:
        cur = store.conn.execute("SELECT * FROM rounds WHERE id = ?", (rid,))
        names = [d[0] for d in cur.description]
        return dict(zip(names, cur.fetchone(), strict=True))


def add(iid: str, **kw: Any) -> str:
    with Store.open() as store:
        kw.setdefault("head_sha", ff.SHA)
        return add_round(store.conn, iid, 1, **kw)


def test_a_push_after_the_draft_marks_the_round_stale_in_the_same_cycle(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool, iid = first_item(rw, fake_tools)
    rid = add(iid, state="drafted")
    assert poll_json(rw)["stale"] == 0 and round_row(rid)["state"] == "drafted"
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, head_sha=H2)])))
    report = poll_json(rw)
    assert report["stale"] == 1
    assert (round_row(rid)["state"], round_row(rid)["stale_reason"]) == ("stale", "stale_head")
    assert poll_json(rw)["stale"] == 0  # already stale: nothing new


def test_the_round_returns_to_drafted_when_the_head_is_back(fake_tools: Toolbox, rw: Cli) -> None:
    tool, iid = first_item(rw, fake_tools)
    rid = add(iid, state="drafted")
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, head_sha=H2)])))
    poll_json(rw)
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR)])))
    poll_json(rw)
    assert round_row(rid)["state"] == "drafted"


def test_a_retargeted_base_marks_the_round_retargeted(fake_tools: Toolbox, rw: Cli) -> None:
    tool, iid = first_item(rw, fake_tools)
    rid = add(iid, state="drafted")
    moved = ff.snapshot(GH_PR, base={"ref": "release", "sha": "d" * 40, "is_default": False})
    tool.set_scenario(fix(ff.world(prs=[moved])))
    assert poll_json(rw)["stale"] == 1
    assert round_row(rid)["stale_reason"] == "retargeted"


def test_a_failed_read_marks_nothing(fake_tools: Toolbox, rw: Cli) -> None:
    tool, iid = first_item(rw, fake_tools)
    rid = add(iid, state="drafted")
    moved = fix(
        ff.world(
            prs=[ff.snapshot(GH_PR, head_sha=H2)],
            faults=[ff.fault(command="show", error=ff.error("upstream_error"))],
        )
    )
    tool.set_scenario(moved)
    report = poll_json(rw)
    assert report["stale"] == 0 and round_row(rid)["state"] == "drafted"
    assert [e["code"] for e in report["errors"]] == ["upstream_error"]


def full_cycle(rw: Cli, repo: str | None = None) -> dict[str, Any]:
    """The settling step runs only in the full cycle (#28 wires it to the command), so the tests
    call ``run_poll`` with ``no_start=False``."""
    settings = load_config(str(rw.config)).settings
    with Store.open() as store:
        report, _ = poll.run_poll(settings, store, repo=repo, no_start=False)
    return report


def pending_rounds() -> dict[str, Any]:
    with Store.open() as store:
        return pollstate.get_json(store.conn, "closure_cancel_pending") or {}


def merged_round(
    rw: Cli, fake_tools: Toolbox, jobs: list[dict[str, Any]], **faults: Any
) -> tuple[FakeTool, Any, str, str]:
    tool, iid = first_item(rw, fake_tools)
    jc = fj.install(fake_tools, fj.world(jobs, **faults))
    fr.install(fake_tools, fr.world())
    rid = add(iid, state="running", job_id=jobs[0]["id"])
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="merged")])))
    return tool, jc, iid, rid


def cancel_calls(jc: Any) -> list[Any]:
    return [c for c in jc.calls if c.extra.get("command") == "cancel"]


def test_no_start_records_the_closure_but_cancels_nothing(fake_tools: Toolbox, rw: Cli) -> None:
    _, jc, _, rid = merged_round(rw, fake_tools, [fj.job("jb-aaaaaa23", status="queued")])
    report = poll_json(rw)
    assert report["closed"] == 1
    assert (round_row(rid)["state"], round_row(rid)["closed_reason"]) == ("closed", "pr_merged")
    assert cancel_calls(jc) == [] and jc.calls == []  # the preview touches no job
    assert rid in pending_rounds()
    poll_json(rw)
    assert cancel_calls(jc) == [] and rid in pending_rounds()


def test_the_full_cycle_cancels_the_queued_job_of_a_merged_pr(fake_tools: Toolbox, rw: Cli) -> None:
    _, jc, _, rid = merged_round(rw, fake_tools, [fj.job("jb-aaaaaa23", status="queued")])
    poll_json(rw)
    full_cycle(rw)
    cancels = cancel_calls(jc)
    assert len(cancels) == 1 and "jb-aaaaaa23" in cancels[0].argv
    assert pending_rounds() == {}


def test_a_cancel_that_failed_is_retried_by_the_next_full_cycle(
    fake_tools: Toolbox, rw: Cli
) -> None:
    _, jc, _, rid = merged_round(
        rw,
        fake_tools,
        [fj.job("jb-aaaaaa23", status="queued")],
        faults=[fj.fault(command="cancel", nth=1, error=fj.error("internal"))],
    )
    poll_json(rw)
    full_cycle(rw)
    assert len(cancel_calls(jc)) == 1 and rid in pending_rounds()
    full_cycle(rw)
    assert len(cancel_calls(jc)) == 2 and pending_rounds() == {}
    full_cycle(rw)
    assert len(cancel_calls(jc)) == 2


def test_a_pending_closure_is_logged_as_a_warning_with_ids_and_enums_only(
    fake_tools: Toolbox, rw: Cli
) -> None:
    _, _, iid, rid = merged_round(
        rw,
        fake_tools,
        [fj.job("jb-aaaaaa23", status="queued")],
        faults=[fj.fault(command="cancel", error=fj.error("internal"))],
    )
    poll_json(rw)
    full_cycle(rw)
    with Store.open() as store:
        rows = store.conn.execute(
            "SELECT level, data FROM events WHERE kind = 'warning' AND round_id = ?"
            " AND json_extract(data, '$.code') LIKE 'closure_%'",
            (rid,),
        ).fetchall()
    assert len(rows) == 1 and rows[0][0] == "warn"
    assert json.loads(rows[0][1]) == {
        "code": "closure_pending",
        "round": rid,
        "pr": GH_PR,
        "key": "job_cancel_failed",
    }


def test_a_busy_closure_is_logged_as_a_warning(fake_tools: Toolbox, rw: Cli) -> None:
    _, jc, _, rid = merged_round(rw, fake_tools, [fj.job("jb-aaaaaa23", status="queued")])
    poll_json(rw)
    with Store.open() as other:
        held = Leases(other).acquire(round_lease_name(rid))
        full_cycle(rw)
        Leases(other).release(held)
    assert cancel_calls(jc) == []
    with Store.open() as store:
        (data,) = store.conn.execute(
            "SELECT data FROM events WHERE kind = 'warning' AND round_id = ?"
            " AND json_extract(data, '$.code') LIKE 'closure_%'",
            (rid,),
        ).fetchone()
    assert json.loads(data)["code"] == "closure_busy"


def test_repo_limits_the_settlement_to_that_repo(fake_tools: Toolbox, rw: Cli) -> None:
    _, jc, _, rid = merged_round(rw, fake_tools, [fj.job("jb-aaaaaa23", status="queued")])
    poll_json(rw)
    full_cycle(rw, repo="github.com/acme/other")
    assert cancel_calls(jc) == [] and rid in pending_rounds()
    full_cycle(rw, repo="github.com/ACME/widgets")
    assert len(cancel_calls(jc)) == 1 and pending_rounds() == {}


def test_the_poll_deadline_stops_the_settlement_between_rounds(
    fake_tools: Toolbox, rw: Cli
) -> None:
    _, jc, _, rid = merged_round(rw, fake_tools, [fj.job("jb-aaaaaa23", status="queued")])
    poll_json(rw)
    settings = load_config(str(rw.config)).settings
    expired = discover.CycleHealth(deadline=0.0, clock=lambda: 1.0)
    rec = poll.Recorded("", "", discover.Discovery(hosts=()), health=expired)
    with Store.open() as store:
        poll._settle_closures(
            store, Leases(store), settings, threading.Event(), lambda: None, rec, None
        )
    assert jc.calls == [] and rid in pending_rounds() and rec.health_expired is True


def test_a_store_failure_on_one_round_is_reported_and_the_next_pr_is_still_read(
    fake_tools: Toolbox, rw: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "github.com/acme/widgets#8"
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR), ff.snapshot(other)]))
    poll_json(rw)
    with Store.open() as store:
        ids = dict(store.conn.execute("SELECT pr, id FROM items").fetchall())
    first, second = add(ids[GH_PR], state="drafted"), add(ids[other], state="drafted")
    tool.set_scenario(
        fix(ff.world(prs=[ff.snapshot(GH_PR, head_sha=H2), ff.snapshot(other, head_sha=H2)]))
    )
    real = Leases.acquire

    def damaged(self: Leases, name: str, *a: Any, **k: Any) -> Any:
        if name == round_lease_name(first):
            raise StoreError("lease row damaged")
        return real(self, name, *a, **k)

    monkeypatch.setattr(Leases, "acquire", damaged)
    report = poll_json(rw)
    assert [(e["pr"], e["code"]) for e in report["errors"]] == [(GH_PR, "store_error")]
    assert round_row(first)["state"] == "drafted" and round_row(second)["state"] == "stale"


def test_the_poll_report_stays_valid(fake_tools: Toolbox, rw: Cli) -> None:
    tool, iid = first_item(rw, fake_tools)
    add(iid, state="drafted")
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, head_sha=H2)])))
    code, doc = rw.json("poll", "--no-start")
    assert code == 0
    assert_valid(doc, "cli/poll")


def test_a_damaged_closure_list_is_reported_and_the_cycle_still_completes(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool, iid = first_item(rw, fake_tools)
    jc = fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa24", status="queued")]))
    fr.install(fake_tools, fr.world())
    rid = add(iid, state="closed", closed_reason="pr_merged", job_id="jb-aaaaaa24")
    with Store.open() as store:
        with store.conn:
            store.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
                ("closure_cancel_pending", "{not json", "2026-01-01T00:00:00Z"),
            )
    report = full_cycle(rw)
    assert [e["details"]["reason"] for e in report["errors"] if e["code"] == "store_corrupt"] == [
        "store_corrupt"
    ]
    assert cancel_calls(jc) == []
    assert round_row(rid)["state"] == "closed"
