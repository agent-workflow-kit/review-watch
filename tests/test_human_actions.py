"""``reject``, ``rerun`` and ``resume`` (#32) through the real CLI, the fake review-run, jobsctl,
pr-comment and forgectl."""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import audit, gateway, leases
from review_watch.store import Store
from tests import fakes_forgectl as ff
from tests import fakes_jobsctl as fj
from tests import fakes_pr_comment as fpc
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.finalize_harness import PR1, make_fenv, run_obj
from tests.pollharness import Cli
from tests.post_harness import H1, HUMAN, PEnv
from tests.schema_helpers import assert_valid


def hk(tmp_path: Path, code: int, name: str = "hook.py") -> str:
    """``--hook`` value for a pre-round hook that exits ``code`` (a scratch python script)."""
    path = tmp_path / name
    path.write_text(f"import sys\nsys.stdin.read()\nsys.exit({code})\n")
    return f"pre-round={shlex.quote(sys.executable)} {shlex.quote(str(path))}"


OLD = "2020-01-01T00:00:00.000000Z"
RR = "rr-aaaaaaaa"


def make_henv(
    tmp_path: Path,
    tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    jobs: bool = False,
    extra: str = "",
) -> PEnv:
    """A round 1 of the first fake pull request that is ``drafted``; jobsctl on request."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for name in ("VISUAL", "EDITOR", "PAGER"):
        monkeypatch.delenv(name, raising=False)
    pc = fpc.world([fpc.pr_state(PR1, head_sha=H1)])
    e = make_fenv(
        tmp_path, tools, rr=fr.world(), pc=pc, jc=fj.world() if jobs else None, extra=extra
    )
    forge = ff.install(tools, ff.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    assert e.fin.finalize(rid).outcome == "drafted"
    e.db.conn.execute("UPDATE items SET pr_id = ? WHERE id = ?", (ff.snapshot(PR1)["pr_id"], item))
    w = PEnv(e, item, rid, forge, Cli(capsys, e.config))
    w.set_forge()
    return w


@pytest.fixture(autouse=True)
def shell_for_hooks(tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hooks run through ``sh -c``; the PATH holds only the fakes, so ``sh`` alone is added."""
    bindir = tmp_path / "shbin"
    bindir.mkdir()
    (bindir / "sh").symlink_to("/bin/sh")
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}:{bindir}")


@pytest.fixture
def w(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[PEnv]:
    env = make_henv(tmp_path, fake_tools, monkeypatch, capsys)
    yield env
    env.f.db.close()


@pytest.fixture
def wj(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[PEnv]:
    env = make_henv(tmp_path, fake_tools, monkeypatch, capsys, jobs=True)
    yield env
    env.f.db.close()


def act(
    w: PEnv, command: str, ref: str, *argv: str, actor: str | None = HUMAN, yes: bool = True
) -> tuple[int, Any]:
    flags = (["--actor", actor] if actor else []) + (["--yes"] if yes else [])
    code, out, err = w.cli(command, ref, *argv, *flags, "--json")
    text = out if out.strip() else err
    return code, json.loads(text)


def err(body: dict[str, Any]) -> tuple[str, str | None]:
    return body["error"]["code"], body["error"].get("reason")


def set_round(w: PEnv, state: str, **cols: Any) -> None:
    sets = {"state": state, **cols}
    marks = ", ".join(f"{k} = ?" for k in sets)
    w.sql(f"UPDATE rounds SET {marks} WHERE id = ?", *sets.values(), w.rid)


def set_item(w: PEnv, state: str, skip_reason: str | None = None) -> None:
    w.sql("UPDATE items SET state = ?, skip_reason = ? WHERE id = ?", state, skip_reason, w.item)


def state_of(w: PEnv) -> tuple[str, str]:
    with Store.open(w.root) as s:
        i = s.conn.execute("SELECT state FROM items WHERE id = ?", (w.item,)).fetchone()[0]
        r = s.conn.execute("SELECT state FROM rounds WHERE id = ?", (w.rid,)).fetchone()[0]
    return i, r


def running_with_run(w: PEnv, run_state: str = "running") -> None:
    run = run_obj(w.item, state=run_state, run_id=RR)
    w.f.rr.set_scenario(fr.world([run]))
    set_round(
        w,
        "running",
        run_id=RR,
        run_ids=json.dumps([RR]),
        post_intent=None,
        draft_id=None,
        revision=None,
    )


def ctl_calls(tool: Any, command: str) -> list[Any]:
    return [c for c in tool.calls if command in c.argv]


# --- human-only and the check order -----------------------------------------------------------


@pytest.mark.parametrize("command", ["reject", "rerun", "resume"])
def test_an_automatic_actor_is_refused_with_human_required(w: PEnv, command: str) -> None:
    ref = w.item if command == "rerun" else w.rid
    code, body = act(w, command, ref, actor="auto:x")
    assert (code, err(body)) == (13, ("confirmation_required", "human_required"))
    assert state_of(w) == ("open", "drafted")


@pytest.mark.parametrize("command", ["reject", "rerun"])
def test_without_a_terminal_and_without_yes_exit_13(w: PEnv, command: str) -> None:
    ref = w.item if command == "rerun" else w.rid
    if command == "rerun":
        set_round(w, "posted")
    code, body = act(w, command, ref, yes=False)
    assert (code, err(body)) == (13, ("confirmation_required", "confirmation_required"))
    assert state_of(w)[1] in ("drafted", "posted")


def test_a_refusal_comes_before_the_confirmation(w: PEnv) -> None:
    set_round(w, "posted")
    code, body = act(w, "reject", w.rid, yes=False)  # a terminal round: 20 wins over 13
    assert (code, err(body)) == (20, ("refused", "not_rejectable"))


def test_an_unknown_and_an_ambiguous_id(w: PEnv) -> None:
    code, body = act(w, "reject", "rw-bbbbbbbb")
    assert code == 10
    code, body = act(w, "reject", "ab")
    assert code == 2


# --- reject: the table ------------------------------------------------------------------------


def test_reject_item_with_a_non_terminal_round_ends_both(w: PEnv) -> None:
    code, body = act(w, "reject", w.item)
    assert code == 0
    assert (body["round"], body["changed"], body["dry_run"]) == (w.rid, True, False)
    assert body["item"]["state"] == "rejected"
    assert state_of(w) == ("rejected", "rejected")
    assert_valid(body, "cli/reject")


def test_reject_round_leaves_the_item_open(w: PEnv) -> None:
    code, body = act(w, "reject", w.rid)
    assert code == 0 and body["item"] is None and body["target"] == w.rid
    assert state_of(w) == ("open", "rejected")
    assert_valid(body, "cli/reject")


@pytest.mark.parametrize("item_state", ["open", "posted"])
def test_reject_item_whose_latest_round_is_terminal(w: PEnv, item_state: str) -> None:
    set_round(w, "failed")
    set_item(w, item_state)
    code, body = act(w, "reject", w.item)
    assert code == 0 and body["round"] is None and body["changed"] is True
    assert state_of(w) == ("rejected", "failed")


def test_reject_item_with_no_round(w: PEnv) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    code, body = act(w, "reject", w.item)
    assert code == 0 and body["round"] is None and body["changed"] is True
    assert state_of_item(w) == "rejected"


def state_of_item(w: PEnv) -> str:
    with Store.open(w.root) as s:
        return str(s.conn.execute("SELECT state FROM items WHERE id = ?", (w.item,)).fetchone()[0])


@pytest.mark.parametrize(
    "why", ["draft", "already_reviewed", "hook_veto", "author_rule", "author_external"]
)
def test_reject_a_skipped_item(w: PEnv, why: str) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    set_item(w, "skipped", why)
    code, body = act(w, "reject", w.item)
    assert code == 0 and state_of_item(w) == "rejected"


@pytest.mark.parametrize("why", ["bot_author", "bot_unknown", "own_pr"])
def test_reject_a_permanent_skip_is_not_rejectable(w: PEnv, why: str) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    set_item(w, "skipped", why)
    code, body = act(w, "reject", w.item)
    assert (code, err(body)) == (20, ("refused", "not_rejectable"))
    assert state_of_item(w) == "skipped"


def test_reject_a_rejected_item_changes_nothing(w: PEnv) -> None:
    assert act(w, "reject", w.item)[0] == 0
    code, body = act(w, "reject", w.item)
    assert code == 0 and body["changed"] is False and body["round"] is None
    assert_valid(body, "cli/reject")
    assert [r["action"] for r in w.audit()].count("reject") == 4  # two pairs: noop is audited


def test_reject_a_closed_item(w: PEnv) -> None:
    set_round(w, "closed", closed_reason="pr_closed")
    set_item(w, "closed")
    code, body = act(w, "reject", w.item)
    assert (code, err(body)) == (20, ("refused", "item_closed"))


def test_reject_a_terminal_round_is_not_rejectable(w: PEnv) -> None:
    set_round(w, "posted")
    code, body = act(w, "reject", w.rid)
    assert (code, err(body)) == (20, ("refused", "not_rejectable"))


@pytest.mark.parametrize("state", ["drafted", "stale", "queued", "running", "escalated"])
def test_every_non_terminal_state_can_be_rejected(w: PEnv, state: str) -> None:
    cols: dict[str, Any] = {}
    if state == "stale":
        cols = {"stale_reason": "stale_head", "stale_head_sha": "c" * 40, "stale_since": OLD}
    if state == "queued":
        cols = {"queue_reason": "waiting_slot", "run_id": None, "post_intent": None}
    if state == "escalated":
        cols = {"escalation_kind": "session", "escalations": 1, "escalated_since": OLD}
    set_round(w, state, **cols)
    code, body = act(w, "reject", w.rid)
    assert code == 0, body
    assert state_of(w)[1] == "rejected"


def test_dry_run_changes_nothing_and_writes_no_audit(w: PEnv) -> None:
    code, body = act(w, "reject", w.item, "--dry-run", yes=False)
    assert code == 0 and body["dry_run"] is True and body["changed"] is False
    assert body["round"] == w.rid
    assert state_of(w) == ("open", "drafted") and w.audit() == []
    assert_valid(body, "cli/reject")


def test_the_reason_is_stored(w: PEnv, tmp_path: Path) -> None:
    f = tmp_path / "why.txt"
    f.write_text("not now\n")
    code, body = act(w, "reject", w.rid, "--reason-file", str(f))
    assert code == 0
    assert w.row()["reject_reason"] == "not now\n"


def test_a_long_reason_is_capped_at_1_kib(w: PEnv, tmp_path: Path) -> None:
    f = tmp_path / "why.txt"
    f.write_text("é" * 5000)
    assert act(w, "reject", w.rid, "--reason-file", str(f))[0] == 0
    stored = w.row()["reject_reason"]
    assert 0 < len(stored.encode()) <= 1024


def test_an_unreadable_reason_file_is_usage(w: PEnv, tmp_path: Path) -> None:
    code, body = act(w, "reject", w.rid, "--reason-file", str(tmp_path / "nope"))
    assert code == 2 and state_of(w)[1] == "drafted"


def test_the_audit_pair_is_written_and_valid(w: PEnv) -> None:
    assert act(w, "reject", w.rid)[0] == 0
    records = w.audit()
    assert [(r["action"], r["phase"]) for r in records] == [
        ("reject", "attempted"),
        ("reject", "outcome"),
    ]
    assert records[0]["attempt_id"] == records[1]["attempt_id"]
    assert records[1]["result"]["status"] == "ok"
    assert records[0]["actor"] == HUMAN
    assert all(audit.check_record(r) is not None for r in records)


# --- reject: cancel, jobs, posting ------------------------------------------------------------


def test_a_live_run_is_cancelled_with_the_humans_actor(w: PEnv) -> None:
    running_with_run(w)
    code, body = act(w, "reject", w.rid)
    assert code == 0 and body["run_canceled"] is True and body["warnings"] == []
    [cancel] = ctl_calls(w.f.rr, "cancel")
    assert RR in cancel.argv and HUMAN in cancel.argv and "--force" not in cancel.argv
    assert state_of(w)[1] == "rejected"
    assert w.audit()[-1]["result"]["run_canceled"] is True


def test_a_queued_job_is_cancelled_and_a_held_job_is_resolved(wj: PEnv) -> None:
    job = "jb-aaaaaa22"
    set_round(wj, "queued", queue_reason="waiting_slot", run_id=None, post_intent=None, job_id=None)
    wj.sql(
        "UPDATE rounds SET job_id = ?, state = 'running', queue_reason = NULL WHERE id = ?",
        job,
        wj.rid,
    )
    labels = fj.LABELS
    wj.f.jc.set_scenario(
        fj.world(
            [
                fj.job(
                    job,
                    status="held",
                    hold_reason="exit_13",
                    labels=["owner=review-watch", f"rw-item={wj.item}", "rw-round=1", f"pr={PR1}"],
                )
            ]
        )
    )
    _ = labels
    code, body = act(wj, "reject", wj.rid)
    assert code == 0, body
    assert body["job_resolved"] is True and body["warnings"] == []
    [resolve] = ctl_calls(wj.f.jc, "resolve")
    assert "canceled" in resolve.argv and HUMAN in resolve.argv
    assert_valid(body, "cli/reject")


def test_a_failed_cancel_leaves_the_round_rejected_and_pending(w: PEnv) -> None:
    running_with_run(w)
    w.f.rr.set_scenario(
        fr.world(
            [run_obj(w.item, state="running", run_id=RR)],
            faults=[fr.fault(command="cancel", error=fr.error("failed", "boom"))],
        )
    )
    code, body = act(w, "reject", w.rid)
    assert code == 0 and "cancel_pending" in body["warnings"]
    assert state_of(w)[1] == "rejected"
    with Store.open(w.root) as s:
        pending = json.loads(
            s.conn.execute(
                "SELECT value FROM meta WHERE key = 'closure_cancel_pending'"
            ).fetchone()[0]
        )
    assert w.rid in pending
    assert_valid(body, "cli/reject")


def test_poll_settlement_retries_the_cancel_of_a_rejected_round(w: PEnv) -> None:
    from review_watch.launch import LaunchSettings
    from review_watch.staleness import Closer

    running_with_run(w)
    w.f.rr.set_scenario(
        fr.world(
            [run_obj(w.item, state="running", run_id=RR)],
            faults=[fr.fault(command="cancel", error=fr.error("failed", "boom"), nth=1)],
        )
    )
    assert act(w, "reject", w.rid)[0] == 0
    with Store.open(w.root) as s:
        closer = Closer(s, leases.Leases(s), LaunchSettings.from_config(w.f.loaded, w.root))
        [res] = closer.settle()
    assert (res.round_id, res.status) == (w.rid, "settled")
    assert len(ctl_calls(w.f.rr, "cancel")) == 2


def posting(w: PEnv, *, started: str = OLD, attempts: int = 1) -> None:
    with Store.open(w.root) as s:
        rev = s.list_revisions(w.rid)[-1]
    intent = {
        "revision": rev.n,
        "revision_sha256": rev.sha256,
        "approve": False,
        "reanchor_to": None,
        "actor": HUMAN,
        "decision_ids": [],
        "plan_sha256": "f" * 64,
        "automatic": False,
        "uncertain": True,
        "attempts": attempts,
        "call_started_at": started,
        "started_at": started,
    }
    set_round(w, "posting", post_intent=json.dumps(intent))


def test_reject_of_a_posting_round_is_unconfirmed(w: PEnv) -> None:
    posting(w)
    code, body = act(w, "reject", w.rid)
    assert code == 0, body
    row = w.row()
    assert (row["state"], row["post_unconfirmed"]) == ("rejected", 1)
    assert row["post_intent"] is not None
    assert w.writes() == []  # nothing was sent to pr-comment


def test_reject_of_a_posting_round_waits_out_a_possible_write(w: PEnv) -> None:
    posting(w, started=w.f.db.now())
    code, body = act(w, "reject", w.rid)
    assert (code, err(body)) == (20, ("refused", "round_busy"))
    assert body["error"]["details"]["state"] == "posting"
    assert w.row()["state"] == "posting"


def test_a_refused_reject_after_the_audit_is_closed_in_the_audit(w: PEnv) -> None:
    with Store.open(w.root) as other:
        held = leases.Leases(other).acquire(leases.round_lease_name(w.rid))
        assert act(w, "reject", w.rid)[0] == 20
        leases.Leases(other).release(held)
    records = w.audit()
    assert [r["phase"] for r in records] == ["attempted", "outcome"]
    assert records[1]["result"]["status"] == "refused"
    assert records[1]["result"]["reason"] == "round_busy"


def test_reject_while_another_process_holds_the_lease(w: PEnv) -> None:
    with Store.open(w.root) as other:
        held = leases.Leases(other).acquire(leases.round_lease_name(w.rid))
        code, body = act(w, "reject", w.rid)
        leases.Leases(other).release(held)
    assert (code, err(body)) == (20, ("refused", "round_busy"))
    assert state_of(w)[1] == "drafted"


def test_a_pr_closed_round_cannot_be_rejected_any_more(w: PEnv) -> None:
    with Store.open(w.root) as s:
        s.conn.execute("SELECT 1")
        from review_watch.items import Items

        Items(s).close_pr(w.pr_id, "merged")
    code, body = act(w, "reject", w.rid)
    assert (code, err(body)) == (20, ("refused", "not_rejectable"))
    code, body = act(w, "reject", w.item)
    assert (code, err(body)) == (20, ("refused", "item_closed"))


def test_a_per_invocation_post_hook_is_taken_by_reject(w: PEnv) -> None:
    code, body = act(w, "reject", w.rid, "--hook", "post-attention=true")
    assert code == 0, body
    assert state_of(w)[1] == "rejected"


# --- rerun ------------------------------------------------------------------------------------


def rounds_of(w: PEnv) -> list[tuple[int, str]]:
    with Store.open(w.root) as s:
        return [
            (int(r[0]), str(r[1]))
            for r in s.conn.execute(
                "SELECT n, state FROM rounds WHERE item_id = ? ORDER BY n", (w.item,)
            )
        ]


def test_rerun_with_a_round_in_progress_is_round_active(w: PEnv) -> None:
    code, body = act(w, "rerun", w.item)
    assert (code, err(body)) == (20, ("refused", "round_active"))
    assert rounds_of(w) == [(1, "drafted")]


@pytest.mark.parametrize(
    ("item_state", "skip"), [("open", None), ("posted", None), ("rejected", None)]
)
def test_rerun_creates_the_next_round(w: PEnv, item_state: str, skip: str | None) -> None:
    set_round(w, "posted" if item_state == "posted" else "failed")
    set_item(w, item_state)
    code, body = act(w, "rerun", w.item)
    assert code == 0, body
    assert rounds_of(w)[-1] == (2, "queued")
    assert body["round"]["id"] == f"{w.item}#2" and body["round"]["queue_reason"] == "waiting_slot"
    assert body["reopened"] is (item_state != "open") and body["forced"] is False
    assert state_of_item(w) == "open"
    assert w.row() is not None
    assert_valid(body, "cli/rerun")
    assert [(r["action"], r["phase"]) for r in w.audit()] == [
        ("rerun", "attempted"),
        ("rerun", "outcome"),
    ]


def test_rerun_of_an_open_item_with_no_round_creates_round_1(w: PEnv) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    code, body = act(w, "rerun", w.item)
    assert code == 0 and body["round"]["id"] == f"{w.item}#1"
    assert body["round"]["trigger"] if "trigger" in body["round"] else True


def test_rerun_of_a_skipped_item_opens_it(w: PEnv) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    set_item(w, "skipped", "draft")
    code, body = act(w, "rerun", w.item)
    assert code == 0 and body["reopened"] is True and state_of_item(w) == "open"


@pytest.mark.parametrize("why", ["bot_author", "bot_unknown", "own_pr"])
def test_rerun_of_a_permanent_skip_is_not_rerunnable(w: PEnv, why: str) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    set_item(w, "skipped", why)
    code, body = act(w, "rerun", w.item)
    assert (code, err(body)) == (20, ("refused", "not_rerunnable"))


def test_rerun_of_a_closed_item(w: PEnv) -> None:
    set_round(w, "closed", closed_reason="pr_closed")
    set_item(w, "closed")
    code, body = act(w, "rerun", w.item)
    assert (code, err(body)) == (20, ("refused", "item_closed"))


def test_rerun_of_a_pr_that_is_not_open_closes_the_item(w: PEnv) -> None:
    set_round(w, "failed")
    w.set_forge(state="merged")
    code, body = act(w, "rerun", w.item)
    assert (code, err(body)) == (20, ("refused", "item_closed"))
    assert state_of_item(w) == "closed" and rounds_of(w) == [(1, "failed")]


def test_rerun_supersedes_a_stale_round(w: PEnv) -> None:
    set_round(w, "stale", stale_reason="stale_head", stale_head_sha="c" * 40, stale_since=OLD)
    code, body = act(w, "rerun", w.item)
    assert code == 0 and body["superseded"] == w.rid
    assert rounds_of(w) == [(1, "closed"), (2, "queued")]
    assert w.row()["closed_reason"] == "superseded"
    assert_valid(body, "cli/rerun")


def test_rerun_at_the_round_cap_needs_force(w: PEnv) -> None:
    set_round(w, "failed", session_launched=1)
    for n in (2, 3):
        w.sql(
            "INSERT INTO rounds (id, item_id, n, state, rev, attempt, created_at, updated_at,"
            " session_launched, tier) VALUES (?, ?, ?, 'failed', 0, 0, ?, ?, 1, 1)",
            f"{w.item}#{n}",
            w.item,
            n,
            OLD,
            OLD,
        )
    code, body = act(w, "rerun", w.item)
    assert (code, err(body)) == (20, ("refused", "round_limit"))
    code, body = act(w, "rerun", w.item, "--force")
    assert code == 0 and body["forced"] is True and body["round"]["limit_exempt"] is True
    assert rounds_of(w)[-1] == (4, "queued")


def test_rerun_dry_run_creates_nothing(w: PEnv) -> None:
    set_round(w, "failed")
    code, body = act(w, "rerun", w.item, "--dry-run", yes=False)
    assert code == 0 and body["round"] is None and body["dry_run"] is True
    assert rounds_of(w) == [(1, "failed")] and w.audit() == []
    assert_valid(body, "cli/rerun")


def test_rerun_takes_an_item_id_only(w: PEnv) -> None:
    code, body = act(w, "rerun", w.rid)
    assert code == 2


def test_a_pre_round_veto_exits_11_and_creates_no_round(w: PEnv, tmp_path: Path) -> None:
    set_round(w, "failed")
    code, body = act(w, "rerun", w.item, "--hook", hk(tmp_path, 3))
    assert (code, body["error"]["code"]) == (11, "vetoed")
    assert rounds_of(w) == [(1, "failed")]
    assert w.audit()[-1]["result"]["status"] == "vetoed"


def test_a_pre_round_escalation_creates_a_held_round(w: PEnv, tmp_path: Path) -> None:
    set_round(w, "failed")
    code, body = act(w, "rerun", w.item, "--hook", hk(tmp_path, 13))
    assert (code, body["error"]["code"]) == (13, "escalated")
    assert rounds_of(w)[-1] == (2, "queued")
    with Store.open(w.root) as s:
        assert (
            s.conn.execute(
                "SELECT queue_reason FROM rounds WHERE id = ?", (f"{w.item}#2",)
            ).fetchone()[0]
            == "held"
        )
    assert w.audit()[-1]["result"]["status"] == "escalated"


def test_rerun_never_launches(w: PEnv) -> None:
    set_round(w, "failed")
    assert act(w, "rerun", w.item)[0] == 0
    assert [c for c in w.f.rr.calls if "run" in c.argv[:1]] == []


# --- resume -----------------------------------------------------------------------------------


def escalate(w: PEnv, kind: str = "session", **cols: Any) -> None:
    set_round(
        w,
        "escalated",
        escalation_kind=kind,
        escalations=1,
        escalated_since=OLD,
        post_intent=None,
        run_id=RR if kind == "session" else None,
        queue_reason=None,
        **cols,
    )
    if kind == "session":
        w.f.rr.set_scenario(fr.world([run_obj(w.item, state="escalated", run_id=RR)]))


def test_resume_of_a_session_needs_a_prompt_before_any_call(w: PEnv) -> None:
    escalate(w)
    before = len(w.f.rr.calls)
    code, body = act(w, "resume", w.rid)
    assert code == 2
    assert [c for c in w.f.rr.calls[before:] if "resume" in c.argv] == []
    assert state_of(w)[1] == "escalated"


def test_resume_of_a_session_returns_at_once_and_moves_the_round(w: PEnv, tmp_path: Path) -> None:
    escalate(w)
    f = tmp_path / "answer.txt"
    f.write_text("use the second option\n")
    code, body = act(w, "resume", w.rid, "--prompt-file", str(f))
    assert code == 0, body
    assert (body["kind"], body["run_id"], body["round"]["state"]) == ("session", RR, "running")
    [call] = ctl_calls(w.f.rr, "resume")
    assert "--no-wait" in call.argv and "--prompt-file" in call.argv and HUMAN in call.argv
    assert "use the second option" not in " ".join(call.argv)  # the answer is in the file only
    assert call.extra.get("prompt") == "use the second option\n"
    assert_valid(body, "cli/resume")
    rec = w.audit()[0]
    assert rec["action"] == "resume" and rec["inputs"]["override_escalation"] is True


def test_resume_reads_the_answer_from_stdin(w: PEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys

    escalate(w)

    class In(io.TextIOWrapper):
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", In(io.BytesIO(b"yes\n")))
    code, body = act(w, "resume", w.rid, "--prompt-file", "-")
    assert code == 0, body
    [call] = ctl_calls(w.f.rr, "resume")
    assert call.extra.get("prompt") == "yes\n"


def test_resume_refusals_of_review_run_pass_through(w: PEnv, tmp_path: Path) -> None:
    escalate(w)
    w.f.rr.set_scenario(
        fr.world(
            [run_obj(w.item, state="escalated", run_id=RR)],
            faults=[fr.fault(command="resume", error=fr.error("refused", "live", reason="live"))],
        )
    )
    f = tmp_path / "a.txt"
    f.write_text("x")
    code, body = act(w, "resume", w.rid, "--prompt-file", str(f))
    assert (code, err(body)) == (20, ("refused", "live"))
    assert state_of(w)[1] == "escalated"
    assert w.audit()[-1]["result"]["status"] == "refused"


def test_a_lost_answer_leaves_the_round_for_the_poll(
    w: PEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    escalate(w)
    real = gateway.review_run

    def lose(cmd: Any, args: Any, **kw: Any) -> Any:
        res = real(cmd, args, **kw)
        if list(args)[0] == "resume":
            return gateway.Result(res.argv, gateway.Outcome.TIMEOUT, None)
        return res

    monkeypatch.setattr(gateway, "review_run", lose)
    f = tmp_path / "a.txt"
    f.write_text("x")
    code, body = act(w, "resume", w.rid, "--prompt-file", str(f))
    assert code == 12 and body["error"]["lower_tool"] == "review-run"
    assert state_of(w)[1] == "escalated"


def test_a_resumed_session_that_escalates_again_is_left_to_finalize(
    w: PEnv, tmp_path: Path
) -> None:
    escalate(w)
    w.f.rr.set_scenario(
        fr.world(
            [run_obj(w.item, state="escalated", run_id=RR)],
            faults=[fr.fault(command="resume", run={"state": "escalated", "phase": "session"})],
        )
    )
    f = tmp_path / "a.txt"
    f.write_text("x")
    code, body = act(w, "resume", w.rid, "--prompt-file", str(f))
    assert state_of(w)[1] == "escalated"


def test_resume_pre_run_queues_the_round_with_the_override(w: PEnv) -> None:
    escalate(w, "pre_run")
    code, body = act(w, "resume", w.rid)
    assert code == 0, body
    assert (body["kind"], body["run_id"]) == ("pre_run", None)
    r = body["round"]
    assert (r["state"], r["queue_reason"]) == ("queued", "waiting_slot")
    assert r["launch_override"]["actor"] == HUMAN
    assert r["escalation_kind"] is None and r["job_id"] is None
    assert_valid(body, "cli/resume")
    assert [c for c in w.f.rr.calls if "run" in c.argv[:1] or "resume" in c.argv[:1]] == []


def test_the_next_launch_carries_the_override_and_the_humans_actor(w: PEnv) -> None:
    escalate(w, "pre_run")
    assert act(w, "resume", w.rid)[0] == 0
    w.f.rr.set_scenario(fr.world([]))
    res = w.f.env.launcher.launch(w.rid)
    assert res.status == "started"
    [run_call] = [c for c in w.f.rr.calls if c.extra.get("command") == "run"]
    assert "--override-escalation" in run_call.argv
    assert run_call.argv[run_call.argv.index("--actor") + 1] == HUMAN
    assert w.row()["launch_override"] is None  # cleared once a run of the round exists


def test_resume_pre_run_resolves_a_held_job_first(wj: PEnv) -> None:
    job = "jb-aaaaaa22"
    escalate(wj, "pre_run", job_id=job)
    wj.f.rr.set_scenario(fr.world())  # no run of the round: the launch ended before one existed
    wj.f.jc.set_scenario(fj.world([fj.job(job, status="held", hold_reason="exit_13")]))
    code, body = act(wj, "resume", wj.rid)
    assert code == 0, body
    [resolve] = ctl_calls(wj.f.jc, "resolve")
    assert "canceled" in resolve.argv and HUMAN in resolve.argv
    assert wj.row()["job_id"] is None and wj.row()["state"] == "queued"


def test_a_job_that_cannot_be_resolved_keeps_the_round_escalated(wj: PEnv) -> None:
    job = "jb-aaaaaa22"
    escalate(wj, "pre_run", job_id=job)
    wj.f.jc.set_scenario(
        fj.world(
            [fj.job(job, status="held", hold_reason="exit_13")],
            faults=[fj.fault(command="resolve", error=fj.error("internal", "boom"))],
        )
    )
    code, body = act(wj, "resume", wj.rid)
    assert code == 12 and wj.row()["state"] == "escalated"


def held(w: PEnv) -> None:
    set_round(
        w,
        "queued",
        queue_reason="held",
        run_id=None,
        post_intent=None,
        escalation_kind=None,
        trigger="first_sight",
        tier=1,
    )


def test_resume_of_a_held_round_releases_it_when_every_hook_allows(w: PEnv, tmp_path: Path) -> None:
    held(w)
    code, body = act(w, "resume", w.rid, "--hook", hk(tmp_path, 0))
    assert code == 0, body
    assert body["kind"] == "pre_round" and body["round"]["queue_reason"] == "waiting_slot"
    assert body["round"]["state"] == "queued" and body["round"]["launch_override"] is None
    assert_valid(body, "cli/resume")


def test_an_escalating_hook_counts_as_allow_on_resume(w: PEnv, tmp_path: Path) -> None:
    held(w)
    code, body = act(w, "resume", w.rid, "--hook", hk(tmp_path, 13))
    assert code == 0 and body["round"]["queue_reason"] == "waiting_slot"


def test_a_veto_during_resume_exits_11_and_leaves_the_round_held(w: PEnv, tmp_path: Path) -> None:
    held(w)
    code, body = act(
        w, "resume", w.rid, "--hook", hk(tmp_path, 0), "--hook", hk(tmp_path, 1, "veto.py")
    )
    assert (code, body["error"]["code"]) == (11, "vetoed")
    assert w.row()["queue_reason"] == "held" and w.row()["state"] == "queued"
    assert w.audit()[-1]["result"]["status"] == "vetoed"


def test_a_held_round_is_never_launched_without_resume(w: PEnv) -> None:
    held(w)
    res = w.f.env.launcher.launch(w.rid)
    assert res.status != "started" and w.row()["state"] == "queued"


@pytest.mark.parametrize("kind", ["pre_run", "pre_round"])
def test_a_prompt_file_is_usage_unless_the_escalation_is_a_session(
    w: PEnv, kind: str, tmp_path: Path
) -> None:
    held(w) if kind == "pre_round" else escalate(w, "pre_run")
    f = tmp_path / "a.txt"
    f.write_text("x")
    code, body = act(w, "resume", w.rid, "--prompt-file", str(f))
    assert code == 2


@pytest.mark.parametrize("state", ["drafted", "running", "posted", "queued"])
def test_resume_of_anything_else_is_not_escalated(w: PEnv, state: str) -> None:
    if state == "posted":
        set_round(w, "posted")
    elif state == "queued":
        set_round(w, "queued", queue_reason="waiting_slot", run_id=None, post_intent=None)
    elif state == "running":
        running_with_run(w)
    code, body = act(w, "resume", w.rid)
    assert (code, err(body)) == (20, ("refused", "not_escalated"))


def test_resume_dry_run_calls_nothing(w: PEnv) -> None:
    escalate(w, "pre_run")
    code, body = act(w, "resume", w.rid, "--dry-run", yes=False)
    assert code == 0 and body["dry_run"] is True and w.row()["state"] == "escalated"
    assert w.audit() == []


def test_two_resumes_race_and_only_one_wins(w: PEnv) -> None:
    escalate(w, "pre_run")
    with Store.open(w.root) as other:
        held_lease = leases.Leases(other).acquire(leases.round_lease_name(w.rid))
        code, body = act(w, "resume", w.rid)
        leases.Leases(other).release(held_lease)
    assert (code, err(body)) == (20, ("refused", "round_busy"))
    assert act(w, "resume", w.rid)[0] == 0
    code, body = act(w, "resume", w.rid)  # a repeat: the round is queued now
    assert (code, err(body)) == (20, ("refused", "not_escalated"))


def test_resume_by_item_id_acts_on_the_latest_round(w: PEnv) -> None:
    escalate(w, "pre_run")
    code, body = act(w, "resume", w.item)
    assert code == 0 and body["round"]["id"] == w.rid


# --- review round 1 ---------------------------------------------------------------------------


def test_a_cancel_that_raises_after_the_commit_is_audited_ok_and_stays_pending(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch.staleness import Closer

    running_with_run(w)

    def boom(self: Any, round_id: str) -> Any:
        raise RuntimeError("settlement exploded")

    monkeypatch.setattr(Closer, "settle_round", boom)
    code, body = act(w, "reject", w.rid)
    assert code == 0 and body["changed"] is True and "cancel_pending" in body["warnings"]
    assert state_of(w)[1] == "rejected"
    assert w.audit()[-1]["result"]["status"] == "ok"
    with Store.open(w.root) as s:
        pending = json.loads(
            s.conn.execute(
                "SELECT value FROM meta WHERE key = 'closure_cancel_pending'"
            ).fetchone()[0]
        )
    assert w.rid in pending


def test_an_interrupt_during_the_settle_still_completes_the_audit(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch.staleness import Closer

    running_with_run(w)

    def interrupt(self: Any, round_id: str) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(Closer, "settle_round", interrupt)
    code, _out, _err = w.cli("reject", w.rid, "--actor", HUMAN, "--yes", "--json")
    assert code == 130  # the interrupt propagated to main's handler, not swallowed as ok
    assert state_of(w)[1] == "rejected"
    assert w.audit()[-1]["result"]["status"] == "ok"
    with Store.open(w.root) as s:
        pending = json.loads(
            s.conn.execute(
                "SELECT value FROM meta WHERE key = 'closure_cancel_pending'"
            ).fetchone()[0]
        )
    assert w.rid in pending


def test_a_damaged_post_intent_waits_from_the_round_update_then_allows_reject(w: PEnv) -> None:
    set_round(w, "posting", post_intent="not json", updated_at=OLD)
    code, body = act(w, "reject", w.rid)
    assert code == 0, body
    assert w.row()["state"] == "rejected"


def test_a_damaged_post_intent_on_a_fresh_round_is_round_busy(w: PEnv) -> None:
    set_round(w, "posting", post_intent="not json", updated_at=w.f.db.now())
    code, body = act(w, "reject", w.rid)
    assert (code, err(body)) == (20, ("refused", "round_busy"))
    assert w.row()["state"] == "posting"


def test_reject_dry_run_of_a_posting_round_with_a_fresh_write_is_round_busy(w: PEnv) -> None:
    posting(w, started=w.f.db.now())
    code, body = act(w, "reject", w.rid, "--dry-run", yes=False)
    assert (code, err(body)) == (20, ("refused", "round_busy"))
    assert w.row()["state"] == "posting"


def test_reject_with_a_gone_run_reports_run_canceled_false(w: PEnv) -> None:
    running_with_run(w)
    w.f.rr.set_scenario(
        fr.world(
            [run_obj(w.item, state="running", run_id=RR)],
            faults=[fr.fault(command="cancel", error=fr.error("not_found", "gone"))],
        )
    )
    code, body = act(w, "reject", w.rid)
    assert code == 0 and body["run_canceled"] is False, body


def test_reject_of_a_round_less_item_with_a_reason_warns_not_stored(
    w: PEnv, tmp_path: Path
) -> None:
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    f = tmp_path / "why.txt"
    f.write_text("because")
    code, body = act(w, "reject", w.item, "--reason-file", str(f))
    assert code == 0 and "reason_not_stored" in body["warnings"]
    assert_valid(body, "cli/reject")


def test_a_missing_reason_file_is_usage_before_human_only(w: PEnv, tmp_path: Path) -> None:
    code, body = act(w, "reject", w.rid, "--reason-file", str(tmp_path / "nope"), actor="auto:x")
    assert code == 2
    assert state_of(w)[1] == "drafted"


def test_a_closed_stdin_is_a_usage_error_not_internal(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    escalate(w)
    monkeypatch.setattr(sys, "stdin", None)
    code, body = act(w, "resume", w.rid, "--prompt-file", "-")
    assert code == 2 and body["error"].get("cause") in ("unreadable", None)
    assert state_of(w)[1] == "escalated"


@pytest.mark.parametrize("kind", ["session", "pre_run"])
def test_resume_with_a_hook_is_usage_unless_the_round_is_held(
    w: PEnv, kind: str, tmp_path: Path
) -> None:
    escalate(w, kind)
    f = tmp_path / "a.txt"
    f.write_text("x")
    extra = ["--prompt-file", str(f)] if kind == "session" else []
    code, body = act(w, "resume", w.rid, *extra, "--hook", hk(tmp_path, 0))
    assert code == 2
    assert [c for c in w.f.rr.calls if "resume" in c.argv] == []
    assert state_of(w)[1] == "escalated"


def test_rerun_dry_run_does_not_close_the_item_of_a_merged_pr(w: PEnv) -> None:
    set_round(w, "failed")
    w.set_forge(state="merged")
    code, body = act(w, "rerun", w.item, "--dry-run", yes=False)
    assert (code, err(body)) == (20, ("refused", "item_closed"))
    assert state_of_item(w) == "open"


def test_rerun_refused_before_confirmation_does_not_close_the_item(w: PEnv) -> None:
    set_round(w, "failed")
    w.set_forge(state="merged")
    code, body = act(w, "rerun", w.item, yes=False)
    assert (code, err(body)) == (20, ("refused", "item_closed"))
    assert state_of_item(w) == "open"


def test_rerun_refusals_say_why(w: PEnv) -> None:
    code, body = act(w, "rerun", w.item)
    assert "round in progress" in body["error"]["message"]
    set_round(w, "failed")
    set_item(w, "closed")
    code, body = act(w, "rerun", w.item)
    assert "closed" in body["error"]["message"]
    w.sql("DELETE FROM rounds WHERE id = ?", w.rid)
    set_item(w, "skipped", "own_pr")
    code, body = act(w, "rerun", w.item)
    assert "skipped for good" in body["error"]["message"]


def test_the_round_limit_refusal_names_force(w: PEnv) -> None:
    set_round(w, "failed", session_launched=1)
    for n in (2, 3):
        w.sql(
            "INSERT INTO rounds (id, item_id, n, state, rev, attempt, created_at, updated_at,"
            " session_launched, tier) VALUES (?, ?, ?, 'failed', 0, 0, ?, ?, 1, 1)",
            f"{w.item}#{n}", w.item, n, OLD, OLD,
        )  # fmt: skip
    code, body = act(w, "rerun", w.item)
    assert (code, err(body)) == (20, ("refused", "round_limit"))
    assert "rerun --force" in body["error"]["message"]


def test_rerun_at_the_daily_limit_creates_a_queued_round(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_henv(
        tmp_path, fake_tools, monkeypatch, capsys, extra="limits:\n  rounds_per_day: 1\n"
    )
    try:
        set_round(env, "failed", session_launched=1, created_at=env.f.db.now())
        code, body = act(env, "rerun", env.item)
        assert code == 0, body
        assert rounds_of(env)[-1] == (2, "queued") and body["round"]["limit_exempt"] is False
        set_round(env, "failed")
        env.sql("UPDATE rounds SET state = 'failed' WHERE id = ?", f"{env.item}#2")
        code, body = act(env, "rerun", env.item, "--force")
        assert code == 0 and body["round"]["limit_exempt"] is True
    finally:
        env.f.db.close()


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_held_job_released_by_hand_keeps_the_round_escalated(wj: PEnv, status: str) -> None:
    job = "jb-aaaaaa22"
    escalate(wj, "pre_run", job_id=job)
    wj.f.jc.set_scenario(fj.world([fj.job(job, status=status)]))
    code, body = act(wj, "resume", wj.rid)
    assert code == 12 and wj.row()["state"] == "escalated"
