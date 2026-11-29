"""``poll --no-start`` with rounds in progress: staleness, closure and the cancel of their jobs
(issue #24), through the real CLI and the fakes of forgectl, review-run and jobsctl."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from review_watch.store import Store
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


def test_a_merged_pr_closes_the_item_and_cancels_the_queued_job(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool, iid = first_item(rw, fake_tools)
    jc = fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa23", status="queued")]))
    fr.install(fake_tools, fr.world())
    rid = add(iid, state="running", job_id="jb-aaaaaa23")
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="merged")])))
    report = poll_json(rw)
    assert report["closed"] == 1
    assert (round_row(rid)["state"], round_row(rid)["closed_reason"]) == ("closed", "pr_merged")
    cancels = [c for c in jc.calls if c.extra.get("command") == "cancel"]
    assert len(cancels) == 1 and "jb-aaaaaa23" in cancels[0].argv
    with Store.open() as store:
        pending = store.conn.execute(
            "SELECT value FROM meta WHERE key = 'closure_cancel_pending'"
        ).fetchone()
    assert pending is not None and pending[0] == "{}"


def test_a_cancel_that_failed_is_retried_by_the_next_cycle(fake_tools: Toolbox, rw: Cli) -> None:
    tool, iid = first_item(rw, fake_tools)
    jc = fj.install(
        fake_tools,
        fj.world(
            [fj.job("jb-aaaaaa23", status="queued")],
            faults=[fj.fault(command="cancel", nth=1, error=fj.error("internal"))],
        ),
    )
    fr.install(fake_tools, fr.world())
    rid = add(iid, state="running", job_id="jb-aaaaaa23")
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="closed")])))
    poll_json(rw)
    assert round_row(rid)["state"] == "closed"
    poll_json(rw)  # the PR is closed and the item too: only the pending cancel runs
    cancels = [c for c in jc.calls if c.extra.get("command") == "cancel"]
    assert len(cancels) == 2
    poll_json(rw)
    assert len([c for c in jc.calls if c.extra.get("command") == "cancel"]) == 2


def test_the_poll_report_stays_valid(fake_tools: Toolbox, rw: Cli) -> None:
    tool, iid = first_item(rw, fake_tools)
    add(iid, state="drafted")
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, head_sha=H2)])))
    code, doc = rw.json("poll", "--no-start")
    assert code == 0
    assert_valid(doc, "cli/poll")
