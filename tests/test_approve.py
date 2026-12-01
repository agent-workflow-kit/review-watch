"""``approve`` (#43, design D-26) through the real CLI, the fake pr-comment and the fake forgectl.

The command approves an already posted review at the head and base it was posted on. These tests
pin the preconditions, the argv, the record and its recovery rules, the audit and log records, and
that nothing else changes (the round row, the gate records, the hooks).
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import approval, cli
from review_watch.leases import Leases, round_lease_name
from review_watch.store import Store
from tests import fakes_pr_comment as fpc
from tests.approve_harness import (
    OLD,
    approve,
    approve_audit,
    approve_calls,
    approve_fault,
    approve_plain,
    approve_world,
    approve_writes,
    err,
    events,
    posted,
    put_record,
    record,
    rewrite_posted_revision,
    round_state,
    valid_result,
)
from tests.faketools import Toolbox
from tests.pinned_schemas import assert_valid as pinned_valid
from tests.post_harness import H1, H2, HUMAN, PEnv, make_penv
from tests.schema_helpers import assert_valid


@pytest.fixture
def w(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[PEnv]:
    env = make_penv(tmp_path, fake_tools, monkeypatch, capsys)
    posted(env)
    env.set_pc(env.pc_world())  # a fresh host: the review's own call is forgotten
    yield env
    env.f.db.close()


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """A terminal on stdin that answers ``text``."""
    monkeypatch.setattr(cli, "stdin_is_tty", lambda: True)

    def answer(text: str) -> None:
        stdin = io.StringIO(text)
        stdin.isatty = lambda: True  # type: ignore[method-assign]
        monkeypatch.setattr(sys, "stdin", stdin)

    answer("y\n")
    return answer


# --- the golden path ----------------------------------


def test_a_human_approve_approves_and_the_result_validates(w: PEnv) -> None:
    before = w.row()
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    valid_result(ran.out)
    assert ran.out["round"] == w.rid and ran.out["changed"] is True
    assert ran.out["approved_with_review"] is False
    rec = ran.out["approval"]
    assert rec["state"] == "approved" and rec["attempts"] == 1 and rec["uncertain"] is False
    assert rec["head_sha"] == H1 and rec["actor"] == HUMAN and rec["error"] is None
    assert rec["result"]["review_id"] == "gh:r:R_2" and rec["result"]["already_posted"] is False
    assert rec["result"]["plan_sha256"] == rec["plan_sha256"] and rec["approved_at"]
    # the round row is not touched: state, rev and every column are the same
    assert w.row() == before


def test_the_calls_and_their_argv_are_exactly_the_documented_ones(w: PEnv) -> None:
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    sha = ran.out["approval"]["plan_sha256"]
    dry, write = approve_calls(w)
    assert dry.extra["mode"] == "dry_run" and write.extra["mode"] == "write"
    pins = ("--expected-head", H1, "--expected-base=main", "--actor", HUMAN)
    pr = "github.com/acme/widgets#1"
    assert dry.argv == ("pr-comment", "approve", pr, *pins, "--dry-run", "--json")
    assert write.argv == (
        "pr-comment", "approve", pr, *pins, "--yes", "--expect-plan", sha, "--json",
    )  # fmt: skip
    for call in (dry, write):  # no draft text, no decision id, no dedupe key, no body file
        joined = " ".join(call.argv)
        for banned in ("--decision-id", "--dedupe-key", "--body-file", "--draft-file", "summary"):
            assert banned not in joined


def test_the_dry_run_prints_the_plan_and_changes_nothing(w: PEnv) -> None:
    before = w.row()
    ran = approve(w, "--dry-run")
    assert ran.code == 0, ran.out
    assert_valid(ran.out, "cli/approve-dry-run")
    assert ran.out["dry_run"] is True and ran.out["head_sha"] == H1
    assert ran.out["plan"]["plan_sha256"] == ran.out["plan_sha256"]
    assert record(w) is None and w.row() == before
    assert approve_audit(w) == [] and approve_writes(w) == []
    assert [c.extra["mode"] for c in approve_calls(w)] == ["dry_run"]


def test_the_plan_view_states_the_facts_and_every_body_in_full(w: PEnv) -> None:
    code, out, _ = approve_plain(w, "--dry-run")
    assert code == 0, out
    lines = out.splitlines()
    assert lines[0] == "approve: yes"
    assert f"round {w.rid}" in lines[1] and HUMAN in lines[1]
    assert f"head: {H1}  base: main" == lines[2]
    assert "posted review: gh:r:R_1  posted_by: human" in lines[3]
    assert any(line.startswith("edited: no  reanchored: no") for line in lines)
    assert any(line.startswith("verdict: ") and "severity counts: " in line for line in lines)
    assert any(line.startswith("plan_sha256: ") for line in lines)
    assert any(line.startswith("--- body (") and "bytes)" in line for line in lines)
    assert any("<!-- pr-comment:v1 -->" in line for line in lines)


def test_the_human_output_says_what_happened(w: PEnv) -> None:
    code, out, _ = approve_plain(w, "--yes")
    assert code == 0 and out.strip() == f"{w.rid}: approved (review gh:r:R_2)"


def test_a_confirmation_on_a_terminal_approves(w: PEnv, tty: Callable[[str], None]) -> None:
    ran = approve(w)
    assert ran.code == 0, ran.out
    assert record(w)["state"] == "approved"  # type: ignore[index]


def test_a_no_on_the_terminal_approves_nothing(w: PEnv, tty: Callable[[str], None]) -> None:
    tty("n\n")
    ran = approve(w)
    assert err(ran) == ("confirmation_required", "confirmation_required")
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


# --- human only, flags and the confirmation ----------------------------------


def test_without_a_human_actor_it_exits_13_human_required(w: PEnv) -> None:
    ran = approve(w, "--yes", actor=None)
    assert ran.code == 13 and err(ran) == ("confirmation_required", "human_required")
    ran = approve(w, "--yes", actor="auto:review-watch")
    assert ran.code == 13 and err(ran) == ("confirmation_required", "human_required")
    assert approve_calls(w) == [] and record(w) is None and approve_audit(w) == []


def test_without_a_terminal_and_without_yes_it_exits_13_and_records_nothing(w: PEnv) -> None:
    ran = approve(w)
    assert ran.code == 13 and err(ran) == ("confirmation_required", "confirmation_required")
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


def test_expect_plan_needs_yes(w: PEnv) -> None:
    ran = approve(w, "--expect-plan", "a" * 64)
    assert ran.code == 2 and err(ran)[0] == "usage"
    assert approve_calls(w) == []


def test_a_wrong_expected_plan_refuses_plan_changed_before_any_write(w: PEnv) -> None:
    ran = approve(w, "--yes", "--expect-plan", "a" * 64)
    assert ran.code == 20 and err(ran) == ("refused", "plan_changed")
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


def test_the_expected_plan_of_the_dry_run_approves(w: PEnv) -> None:
    sha = approve(w, "--dry-run").out["plan_sha256"]
    ran = approve(w, "--yes", "--expect-plan", sha)
    assert ran.code == 0, ran.out
    assert ran.out["approval"]["plan_sha256"] == sha


def test_hook_flags_are_not_taken(w: PEnv) -> None:
    for argv in (("--hook", "post-post=true"), ("--yes", "--hook", "post-post=true")):
        ran = approve(w, *argv)
        assert ran.code == 2 and err(ran)[0] == "usage"
    code, out, _ = w.cli("--hook", "post-post=true", "approve", w.rid, "--actor", HUMAN, "--json")
    assert code == 2
    assert approve_calls(w) == []


def test_a_bad_override_scope_is_a_usage_error(w: PEnv) -> None:
    ran = approve(w, "--yes", "--override-escalation=shell")
    assert ran.code == 2 and approve_calls(w) == []


def test_unknown_and_ambiguous_ids_exit_10_and_21(w: PEnv) -> None:
    code, _, _ = w.cli("approve", "rw-bbbbbbbb#1", "--actor", HUMAN, "--yes", "--json")
    assert code == 10
    code, _, _ = w.cli("approve", "rw-b", "--actor", HUMAN, "--yes", "--json")
    assert code == 2
    assert approve(w, "--yes", ref=w.item).code == 0  # an item id acts on its latest round


def test_decision_ids_are_audited_and_never_passed_on(w: PEnv) -> None:
    ran = approve(w, "--yes", "--decision-id", "d-1", "--decision-id", "d-2")
    assert ran.code == 0, ran.out
    assert all("d-1" not in " ".join(c.argv) for c in approve_calls(w))
    pair = approve_audit(w)
    assert [r["phase"] for r in pair] == ["attempted", "outcome"]
    assert all(r["decision_id"] == ["d-1", "d-2"] for r in pair)


# --- preconditions ----------------------------------


def test_a_round_that_is_not_posted_is_not_approvable(w: PEnv) -> None:
    w.sql("UPDATE rounds SET state = 'posting' WHERE id = ?", w.rid)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "not_posted")
    assert ran.out["error"]["details"]["state"] == "posting"
    assert approve_calls(w) == [] and record(w) is None


@pytest.mark.parametrize("state", ["rejected", "closed"])
def test_a_rejected_or_closed_round_is_not_approvable(w: PEnv, state: str) -> None:
    w.sql("UPDATE rounds SET state = ? WHERE id = ?", state, w.rid)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "not_posted")
    assert approve_calls(w) == []


def test_a_posted_round_with_post_unconfirmed_is_not_approvable(w: PEnv) -> None:
    w.sql("UPDATE rounds SET post_unconfirmed = 1 WHERE id = ?", w.rid)
    assert err(approve(w, "--yes")) == ("refused", "not_posted")


def test_an_older_round_after_a_rerun_is_not_approvable(w: PEnv) -> None:
    w.sql("UPDATE rounds SET state = 'closed' WHERE id = ?", w.rid)
    w.sql(
        "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at)"
        " VALUES (?, ?, 2, 'queued', ?, ?)",
        f"{w.item}#2", w.item, OLD, OLD,
    )  # fmt: skip
    w.sql("UPDATE rounds SET state = 'posted' WHERE id = ?", w.rid)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "not_posted")
    assert approve_calls(w) == []


def test_an_item_that_is_not_posted_is_refused(w: PEnv) -> None:
    w.sql("UPDATE items SET state = 'rejected' WHERE id = ?", w.item)
    assert err(approve(w, "--yes")) == ("refused", "not_posted")


def test_a_closed_item_is_refused_item_closed(w: PEnv) -> None:
    w.sql("UPDATE items SET state = 'closed' WHERE id = ?", w.item)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "item_closed")
    assert approve_calls(w) == [] and record(w) is None


@pytest.mark.parametrize("state", ["closed", "merged"])
def test_a_pull_request_that_is_not_open_is_refused_item_closed(w: PEnv, state: str) -> None:
    w.set_forge(state=state)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "item_closed")
    assert approve_calls(w) == [] and record(w) is None and approve_audit(w) == []


def test_a_review_that_asked_for_changes_is_never_approved(w: PEnv) -> None:
    rewrite_posted_revision(w, event="request_changes")
    ran = approve(w, "--yes")
    assert ran.code == 2 and err(ran) == ("usage", "approve_conflicts_event")
    assert approve_calls(w) == []


@pytest.mark.parametrize("how", ["trimmed", "damaged", "no_intent"])
def test_a_posted_revision_that_cannot_be_read_is_refused(w: PEnv, how: str) -> None:
    if how == "trimmed":
        w.sql("UPDATE revisions SET blob = NULL WHERE round_id = ?", w.rid)
    elif how == "damaged":
        w.sql("UPDATE revisions SET sha256 = ? WHERE round_id = ?", "0" * 64, w.rid)
    else:
        w.sql("UPDATE rounds SET post_intent = NULL WHERE id = ?", w.rid)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "not_posted")
    assert ran.out["error"]["details"]["cause"] == "revision_unavailable"
    assert approve_calls(w) == []


def test_a_moved_head_is_refused_and_never_re_anchored(w: PEnv) -> None:
    w.set_forge(head=H2)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "stale_head")
    assert ran.out["error"]["details"]["head_sha"] == H2
    assert approve_calls(w) == [] and record(w) is None
    assert w.row()["state"] == "posted"  # the round is terminal and is not marked stale


def test_a_moved_base_is_refused_retargeted(w: PEnv) -> None:
    w.set_forge(base="release")
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "retargeted")
    assert approve_calls(w) == [] and record(w) is None


def test_the_pins_are_the_posted_head_for_a_re_anchored_round(w: PEnv) -> None:
    w.sql("UPDATE rounds SET head_sha = ?, reanchored = 1 WHERE id = ?", H2, w.rid)
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(head=H2))
    code, out, _ = approve_plain(w, "--dry-run")
    assert code == 0 and "reanchored: yes (drafted at " + H1 + ")" in out
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    assert approve_writes(w)[0].argv[4] == H2 and ran.out["approval"]["head_sha"] == H2


def test_an_automatic_post_is_approvable_and_the_plan_view_says_so(w: PEnv) -> None:
    intent = w.intent()
    intent["automatic"] = True
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    code, out, _ = approve_plain(w, "--dry-run")
    assert code == 0 and "posted_by: automatic" in out and "no human read the review" in out


# --- already approved ----------------------------------


def test_a_round_posted_with_its_approval_exits_0_changed_false_without_a_call(w: PEnv) -> None:
    intent = w.intent()
    intent["approve"] = True
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    calls = len(w.pc.calls)
    for argv in (("--yes",), ("--dry-run",)):
        ran = approve(w, *argv)
        assert ran.code == 0, ran.out
        valid_result(ran.out)
        assert ran.out["changed"] is False and ran.out["approved_with_review"] is True
        assert ran.out["approval"] is None
    assert approve_calls(w) == [] and record(w) is None
    assert approve_audit(w) == [] and len(w.pc.calls) == calls


def test_an_approved_record_exits_0_changed_false_without_a_call(w: PEnv) -> None:
    assert approve(w, "--yes").code == 0
    calls = len(w.pc.calls)
    for argv in (("--yes",), ("--dry-run",)):
        ran = approve(w, *argv)
        assert ran.code == 0, ran.out
        valid_result(ran.out)
        assert ran.out["changed"] is False and ran.out["approval"]["state"] == "approved"
    assert len(w.pc.calls) == calls and len(approve_audit(w)) == 2


# --- base ref grammar ----------------------------------


def test_refs_prefixed_names_are_unsupported_but_a_lookalike_is_not() -> None:
    assert not approval.base_ref_supported("refs")
    assert not approval.base_ref_supported("refs/x")
    assert approval.base_ref_supported("refs-x") and approval.base_ref_supported("a/refs/x")


@pytest.mark.parametrize(
    "ref",
    ["main", "release/1.2", "a_b-c.d", "feature/x-y_z", "A", "a" * 255, "v1.0.0", "a/b/c"],
)
def test_supported_base_refs(ref: str) -> None:
    assert approval.base_ref_supported(ref)


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "a b",
        "a\nb",
        "main\n",
        "café",
        "Ａ",  # a fullwidth letter
        "-main",
        "--upload-pack=x",
        "a..b",
        "a//b",
        "a@{1}",
        "x.lock",
        "a/x.lock/b",
        "a/.hidden",
        ".hidden",
        "a" * 256,
        "a/",
        "a.",
        "refs",
        "refs/heads/main",
        "a\x00b",
        "a'b",
        'a"b',
        "a;b",
        "a$b",
        "a`b",
        "a\\b",
        "a~1",
        "a^",
        "a:b",
        "a?b",
        "a*b",
        "a[b",
        None,
        5,
    ],
)
def test_unsupported_base_refs(ref: Any) -> None:
    assert not approval.base_ref_supported(ref)


@pytest.mark.parametrize(
    "ref", ["a b", "-x", "café", "a..b", "x.lock", "a" * 256, "a@{1}", "refs", "refs/heads/x"]
)
def test_an_unsupported_base_ref_refuses_before_any_call(w: PEnv, ref: str) -> None:
    w.sql("UPDATE rounds SET base_ref = ? WHERE id = ?", ref, w.rid)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "base_ref_unsupported")
    assert approve_calls(w) == [] and record(w) is None and approve_audit(w) == []


@pytest.mark.parametrize("ref", ["release/1.2", "a_b-c.d"])
def test_a_supported_base_ref_passes_only_as_expected_base(w: PEnv, ref: str) -> None:
    w.sql("UPDATE rounds SET base_ref = ? WHERE id = ?", ref, w.rid)
    w.set_forge(base=ref)
    w.set_pc(w.pc_world(base=ref))
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    for call in approve_calls(w):
        assert f"--expected-base={ref}" in call.argv
        assert ref not in [a for a in call.argv if a != f"--expected-base={ref}"]


def test_the_argv_builder_refuses_what_the_grammar_refuses() -> None:
    ok = {"actor": HUMAN, "head": H1, "base": "main"}
    assert approval.approve_args("github.com/acme/widgets#1", **ok)[:3] == [
        "approve", "github.com/acme/widgets#1", "--expected-head",
    ]  # fmt: skip
    for bad in (
        {"base": "-x"}, {"head": "x"}, {"actor": "someone"}, {"plan": "x"}, {"override": "sh"},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            approval.approve_args("github.com/acme/widgets#1", **{**ok, **bad})
    with pytest.raises(ValueError):
        approval.approve_args("-x#1", **ok)


# --- the record and its recovery ----------------------------------


def test_the_record_is_stored_before_the_call_and_the_events_follow(w: PEnv) -> None:
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    got = events(w)
    assert [(e["from"], e["to"], e["reason"], e["uncertain"]) for e in got] == [
        (None, "approving", "call_started", False),
        ("approving", "approved", "landed", False),
    ]
    assert all(e["round"] == w.rid and e["item"] == w.item and e["pr"] for e in got)
    for e in got:
        assert_valid({"ts": OLD, "level": "info", "event": "approval_state", **e}, "log")


def test_the_audit_pair_records_the_call_and_no_host_text(w: PEnv) -> None:
    ran = approve(w, "--yes", "--decision-id", "d-1")
    assert ran.code == 0, ran.out
    pair = approve_audit(w)
    assert [r["phase"] for r in pair] == ["attempted", "outcome"]
    attempted, outcome = pair
    assert attempted["actor"] == HUMAN and attempted["target"] == "github.com/acme/widgets#1"
    inputs = attempted["inputs"]
    assert inputs["round"] == w.rid and inputs["head_sha"] == H1
    assert inputs["plan_sha256"] == ran.out["approval"]["plan_sha256"]
    assert inputs["posted_review_id"] == "gh:r:R_1" and inputs["actor_source"] == "flag"
    assert set(inputs) == {
        "round", "head_sha", "plan_sha256", "config_sha256", "actor_source", "stdin_tty",
        "posted_review_id",
    }  # fmt: skip
    assert "main" not in json.dumps(pair)  # the base ref is host text: never in the audit
    assert outcome["result"]["status"] == "ok" and outcome["result"]["review_id"] == "gh:r:R_2"
    for r in pair:
        assert_valid(r, "audit")


def test_a_refusal_a_dry_run_and_a_no_op_write_no_audit_record(w: PEnv) -> None:
    approve(w, "--dry-run")
    w.set_forge(head=H2)
    approve(w, "--yes")
    w.set_forge()
    assert approve_audit(w) == []


def test_nothing_else_changes_no_gate_no_outcome_no_hook(w: PEnv) -> None:
    gates = {"approve_gate": {"policy": "p", "decision_id": "dec-1", "decision": "allow",
                              "state": "enforced", "enforced": True, "outcome": None}}  # fmt: skip
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(gates), w.rid)
    before_row = w.row()
    outbox = len(w.sent("post-post")) + len(w.sent("post-attention")) + len(w.sent("post-draft"))
    audits = len([r for r in w.audit() if r["action"] != "approve"])
    assert approve(w, "--yes").code == 0
    assert w.row() == before_row
    assert events(w, "gate_outcome") == []
    after = len(w.sent("post-post")) + len(w.sent("post-attention")) + len(w.sent("post-draft"))
    assert after == outbox
    assert len([r for r in w.audit() if r["action"] != "approve"]) == audits
    assert not any(r["action"] == "gate_outcome" for r in w.audit())


def test_a_lost_answer_leaves_the_record_uncertain_and_a_rerun_completes_it(w: PEnv) -> None:
    approve_world(w, approve_fault(error=fpc.error("outcome_unknown"), lands=True))
    ran = approve(w, "--yes")
    assert ran.code == 12 and err(ran) == ("failed", "lower_failed")
    rec = record(w)
    assert rec["state"] == "approving" and rec["uncertain"] == 1 and rec["attempts"] == 1  # type: ignore[index]
    assert json.loads(rec["error"])["code"] == "outcome_unknown"  # type: ignore[index]
    # the next call is refused until 630 s passed since the call started
    again = approve(w, "--yes")
    assert again.code == 20 and err(again) == ("refused", "round_busy")
    assert len(approve_writes(w)) == 1
    w.sql("UPDATE approvals SET call_started_at = ? WHERE round_id = ?", OLD, w.rid)
    done = approve(w, "--yes")
    assert done.code == 0, done.out
    assert done.out["changed"] is True and done.out["approval"]["state"] == "approved"
    assert done.out["approval"]["attempts"] == 2
    assert done.out["approval"]["result"]["already_posted"] is True
    assert len(approve_writes(w)) == 2 and len(approve_audit(w)) == 4  # a pair per write call
    assert [e["reason"] for e in events(w)] == [
        "call_started", "uncertain", "call_started", "landed",
    ]  # fmt: skip


def test_a_crash_after_the_spawn_leaves_approving_and_the_next_run_marks_it_uncertain(
    w: PEnv,
) -> None:
    put_record(w, uncertain=0, attempts=1)
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    got = events(w)
    assert got[0] == {
        "item": w.item, "round": w.rid, "pr": "github.com/acme/widgets#1", "from": "approving",
        "to": "approving", "reason": "uncertain", "uncertain": True,
    }  # fmt: skip
    assert ran.out["approval"]["attempts"] == 2 and ran.out["approval"]["uncertain"] is True


def test_no_call_starts_within_630_seconds_of_the_previous_one(w: PEnv) -> None:
    now = w.f.db.now()
    put_record(w, call_started_at=now, started_at=now)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "round_busy")
    assert 0 < ran.out["error"]["details"]["wait_s"] <= 631
    assert approve_calls(w) == []
    assert record(w)["attempts"] == 1  # type: ignore[index]


_UNVERIFIED = (
    "warning: head_verified_false: an earlier approval exists that the host may not count for"
    " this head and base"
)


def test_an_unverified_head_is_approved_and_warned_in_approve_and_show(w: PEnv) -> None:
    w.set_pc(w.pc_world(head_verified=False))
    code, out, _ = approve_plain(w, "--yes")
    assert code == 0 and _UNVERIFIED in out
    rec = record(w)
    assert rec["state"] == "approved" and json.loads(rec["result"])["head_verified"] is False  # type: ignore[index]
    _, text, _ = w.cli("show", w.rid)
    assert _UNVERIFIED in text
    assert len(approve_writes(w)) == 1  # no retry: the state machine is unchanged
    code, out = w.cli.json("show", w.rid)
    assert_valid(out, "cli/show")


def test_a_verified_or_unknown_head_prints_no_such_warning(w: PEnv) -> None:
    code, out, _ = approve_plain(w, "--yes")
    assert code == 0 and "head_verified_false" not in out
    _, text, _ = w.cli("show", w.rid)
    assert "head_verified_false" not in text


def test_an_approving_record_without_a_holder_is_marked_uncertain_before_the_wait(
    w: PEnv,
) -> None:
    now = w.f.db.now()
    put_record(w, uncertain=0, call_started_at=now, started_at=now)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "round_busy")
    assert record(w)["uncertain"] == 1  # type: ignore[index]
    assert approve_calls(w) == []


def test_a_held_lease_is_round_busy_and_nothing_runs(w: PEnv) -> None:
    put_record(w)
    with Store.open(w.root) as s:
        lease = Leases(s).acquire(round_lease_name(w.rid))
        ran = approve(w, "--yes")
        Leases(s).release(lease)
    assert ran.code == 20 and err(ran) == ("refused", "round_busy")
    assert approve_calls(w) == []


def test_the_write_is_refused_while_the_round_lease_is_held(w: PEnv) -> None:
    with Store.open(w.root) as s:
        lease = Leases(s).acquire(round_lease_name(w.rid))
        ran = approve(w, "--yes")
        Leases(s).release(lease)
    assert ran.code == 20 and err(ran) == ("refused", "round_busy")
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


def test_the_first_call_refused_ends_not_approved_and_a_new_run_starts_at_once(w: PEnv) -> None:
    approve_world(w, approve_fault(error=fpc.error("rate_limited", retry_after=5)))
    ran = approve(w, "--yes")
    assert ran.code == 12 and err(ran) == ("failed", "lower_failed")
    rec = record(w)
    assert rec["state"] == "not_approved" and rec["uncertain"] == 0 and rec["attempts"] == 1  # type: ignore[index]
    assert json.loads(rec["error"])["code"] == "rate_limited"  # type: ignore[index]
    assert [e["reason"] for e in events(w)] == ["call_started", "refused"]
    again = approve(w, "--yes")
    assert again.code == 0, again.out
    assert again.out["approval"]["state"] == "approved" and again.out["approval"]["attempts"] == 1
    assert [e["from"] for e in events(w)][-2:] == ["not_approved", "approving"]


def test_a_refusal_of_pr_comment_on_the_first_call_ends_not_approved(w: PEnv) -> None:
    approve_world(w, approve_fault(error=fpc.error("refused", reason="not_open")))
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "not_open")
    assert record(w)["state"] == "not_approved"  # type: ignore[index]


def test_a_self_approval_is_refused_by_the_dry_run_before_any_write(w: PEnv) -> None:
    approve_world(w, author_is_me=True)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "self_approval")
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


def test_only_the_first_call_of_an_attempt_can_end_not_approved(w: PEnv) -> None:
    put_record(w, attempts=1, uncertain=1)
    approve_world(w, approve_fault(error=fpc.error("rate_limited")))
    w.sql("UPDATE approvals SET call_started_at = ? WHERE round_id = ?", OLD, w.rid)
    ran = approve(w, "--yes")
    assert ran.code == 12
    rec = record(w)
    assert rec["state"] == "approving" and rec["uncertain"] == 1 and rec["attempts"] == 2  # type: ignore[index]


def test_a_landed_warning_is_approved_with_the_warning(w: PEnv) -> None:
    approve_world(w, approve_fault(error=fpc.error("approved_stale_head"), lands=True))
    code, out, _ = approve_plain(w, "--yes")
    assert code == 0 and "warning: approved_stale_head" in out
    rec = record(w)
    assert rec["state"] == "approved"  # type: ignore[index]
    assert json.loads(rec["result"])["warnings"] == ["approved_stale_head"]  # type: ignore[index]
    approve_world(w, approve_fault(error=fpc.error("approved_stale_head"), lands=True))


@pytest.mark.parametrize(
    "fault",
    [
        fpc.error("vetoed", hook="pre-post", hook_stderr="no"),
        fpc.error(
            "escalated",
            escalated_by="pr-comment",
            escalated_hooks=[{"hook": "pre-post", "index": 0}],
            hook="pre-post",
            hook_stderr="needs a human",
        ),  # fmt: skip
        fpc.error("outcome_unknown"),
        fpc.error("internal", "unexpected"),
        fpc.error("not_found"),
    ],
    ids=["vetoed", "escalated", "outcome_unknown", "internal", "not_found"],
)
def test_other_answers_of_the_first_call_leave_the_record_uncertain(
    w: PEnv, fault: dict[str, Any]
) -> None:
    approve_world(w, approve_fault(error=fault))
    ran = approve(w, "--yes")
    assert ran.code in (1, 10, 11, 12, 13)
    rec = record(w)
    assert rec["state"] == "approving" and rec["uncertain"] == 1  # type: ignore[index]


def test_an_escalation_is_re_run_with_the_override_on_the_write_only(w: PEnv) -> None:
    spec = fpc.error(
        "escalated", escalated_by="pr-comment", hook="pre-post", hook_stderr="x",
        escalated_hooks=[{"hook": "pre-post", "index": 0}],
    )  # fmt: skip
    approve_world(w, approve_fault(error=spec))
    first = approve(w, "--yes")
    assert first.code == 13 and first.out["error"]["escalated_by"] == "pr-comment"
    w.sql("UPDATE approvals SET call_started_at = ? WHERE round_id = ?", OLD, w.rid)
    again = approve(w, "--yes", "--override-escalation=pr-comment")
    assert again.code == 0, again.out
    dry, write = approve_calls(w)[-2:]
    assert not any(a.startswith("--override-escalation") for a in dry.argv)
    assert "--override-escalation=pr-comment" in write.argv
    assert approve_audit(w)[-2]["inputs"]["override_escalation"] == "pr-comment"


def test_a_gitlab_partial_approval_is_completed_by_a_rerun(w: PEnv) -> None:
    w.set_pc(fpc.world([fpc.pr_state(
        "github.com/acme/widgets#1", head_sha=H1, backend="gitlab", state_step_fails=True
    )]))  # fmt: skip
    ran = approve(w, "--yes")
    assert ran.code == 12 and ran.out["error"]["lower_code"] == "outcome_partial"
    assert ran.out["error"]["landed"] is True and ran.out["error"]["retry"] == "same_command"
    assert record(w)["state"] == "approving" and record(w)["uncertain"] == 1  # type: ignore[index]
    w.set_pc(fpc.world([fpc.pr_state("github.com/acme/widgets#1", head_sha=H1,
                                     backend="gitlab")]))  # fmt: skip
    w.sql("UPDATE approvals SET call_started_at = ? WHERE round_id = ?", OLD, w.rid)
    done = approve(w, "--yes")
    assert done.code == 0, done.out
    assert done.out["approval"]["state"] == "approved"
    assert done.out["approval"]["result"]["review_id"] is None


def test_a_moved_head_after_an_uncertain_call_refuses_and_stays_unconfirmed(w: PEnv) -> None:
    put_record(w, uncertain=1)
    w.set_forge(head=H2)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "stale_head")
    assert record(w)["state"] == "approving" and record(w)["uncertain"] == 1  # type: ignore[index]
    code, out, _ = w.cli("show", w.rid)
    assert code == 0 and "approval: approving (unconfirmed)" in out
    assert approve_calls(w) == []


@pytest.mark.parametrize(
    "raw",
    [
        {"stdout": "", "exit": 0},
        {"stdout": "not json", "exit": 0},
        {"stdout": "{}", "exit": 0},
        {"stdout": '{"dry_run": false}', "exit": 0},
        {"stdout": "[]", "exit": 0},
        {"stdout": "", "exit": 7},
        {"stdout": '{"error": {"code": "refused"}}', "exit": 20},
        {"stdout": '{"error": {"code": "usage", "message": "x"}}', "exit": 12},
        {"stdout": "1e999", "exit": 0},
        {"stdout": "NaN", "exit": 0},
    ],
)
def test_an_off_contract_write_answer_fails_closed_and_stays_uncertain(
    w: PEnv, raw: dict[str, Any]
) -> None:
    approve_world(w, approve_fault(raw=raw))
    ran = approve(w, "--yes")
    assert ran.code == 12, ran.out
    assert ran.out["error"]["reason"] in ("lower_contract_mismatch", "lower_failed")
    rec = record(w)
    assert rec["state"] == "approving" and rec["uncertain"] == 1  # type: ignore[index]
    assert len(approve_writes(w)) == 1


def _answer(w: PEnv, mutate: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """A genuine write answer of the fake, mutated: the one a hostile pr-comment could print."""
    sha = approve(w, "--dry-run").out["plan_sha256"]
    doc = {
        "pr": "github.com/acme/widgets#1", "action": "approve", "dry_run": False,
        "event": "approve", "dedupe_key": "prc:approve:x", "head_sha": H1, "base_ref": "main",
        "mentions_neutralized": [], "plan_sha256": sha, "ids": ["gh:r:R_1"], "thread_ids": [],
        "review_id": "gh:r:R_1", "already_posted": False, "follow_up_done": False,
        "neutralized_lines": 0, "markers_removed": 0, "warnings": [], "head_verified": None,
        "plan": None,
    }  # fmt: skip
    mutate(doc)
    return doc


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(head_sha="b" * 40),
        lambda d: d.update(base_ref="release"),
        lambda d: d.update(action="review"),
        lambda d: d.update(event="comment"),
        lambda d: d.update(pr="github.com/acme/widgets#2"),
        lambda d: d.update(plan_sha256="0" * 64),
        lambda d: d.update(dry_run=True),
        lambda d: d.pop("ids"),
        lambda d: d.update(ids=["bad id"]),
        lambda d: d.update(review_id="bad id"),
        lambda d: d.update(already_posted=None),
        lambda d: d.update(follow_up_done=None),
        lambda d: d.update(warnings=["Bad Code"]),
        lambda d: d.update(warnings="x"),
        lambda d: d.update(plan={"plan_sha256": "0" * 64}),
        lambda d: d.update(neutralized_lines=-1),
        lambda d: d.update(head_verified="yes"),
    ],
)
def test_a_hostile_success_document_is_not_an_approval(
    w: PEnv, mutate: Callable[[dict[str, Any]], None]
) -> None:
    raw = {"stdout": json.dumps(_answer(w, mutate)), "exit": 0}
    approve_world(w, approve_fault(raw=raw))
    ran = approve(w, "--yes")
    assert ran.code == 12, ran.out
    rec = record(w)
    assert rec["state"] == "approving" and rec["uncertain"] == 1  # type: ignore[index]


# --- the exact shape of pr-comment's answer ----------------------------------

_PR = "github.com/acme/widgets#1"
_SHA = "c" * 64


def _golden(*, dry: bool) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "pr": _PR, "action": "approve", "dry_run": dry, "event": "approve",
        "dedupe_key": "prc:approve:0123456789abcdef0123", "head_sha": H1, "base_ref": "main",
        "mentions_neutralized": [], "plan_sha256": _SHA,
        "ids": [] if dry else ["gh:r:R_1"], "thread_ids": [],
        "review_id": None if dry else "gh:r:R_1", "already_posted": None if dry else False,
        "follow_up_done": None if dry else False, "neutralized_lines": 0, "markers_removed": 0,
        "warnings": [], "head_verified": None, "plan": None,
    }  # fmt: skip
    if dry:
        doc["plan"] = {
            "plan_sha256": _SHA,
            "bodies": [{"role": "body", "text": "x", "bytes": 1}],
            "inline_comments": [], "commands": [["forgectl", "approve"]], "follow_ups": [],
        }  # fmt: skip
    return doc


def _check(doc: dict[str, Any], *, dry: bool) -> object:
    return approval.approve_success(
        doc, dry=dry, plan=None if dry else _SHA, pr=_PR, head=H1, base="main"
    )


@pytest.mark.parametrize("dry", [True, False])
def test_the_golden_documents_are_accepted(dry: bool) -> None:
    assert _check(_golden(dry=dry), dry=dry) is not None
    pinned_valid(_golden(dry=dry), "pr-comment", "cli/approve")


_KEYS = list(_golden(dry=False))


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("key", _KEYS)
def test_a_document_missing_any_key_is_not_an_approval(key: str, dry: bool) -> None:
    doc = _golden(dry=dry)
    del doc[key]
    assert _check(doc, dry=dry) is None


@pytest.mark.parametrize("dry", [True, False])
def test_a_document_with_an_extra_key_is_not_an_approval(dry: bool) -> None:
    doc = _golden(dry=dry)
    doc["extra"] = 1
    assert _check(doc, dry=dry) is None


def _with(dry: bool, **kw: Any) -> dict[str, Any]:
    doc = _golden(dry=dry)
    doc.update(kw)
    return doc


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize(
    "kw",
    [
        {"dedupe_key": ""},
        {"dedupe_key": "bad key"},
        {"dedupe_key": "a\n"},
        {"dedupe_key": "k" * 129},
        {"dedupe_key": 5},
        {"mentions_neutralized": ["a", "a"]},
        {"neutralized_lines": True},
        {"markers_removed": 1.5},
    ],
)
def test_a_document_off_the_pinned_value_rules_is_not_an_approval(
    kw: dict[str, Any], dry: bool
) -> None:
    assert _check(_with(dry, **kw), dry=dry) is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.pop("bytes"),
        lambda b: b.pop("role"),
        lambda b: b.update(bytes=-1),
        lambda b: b.update(bytes=True),
        lambda b: b.update(role="bad role"),
        lambda b: b.update(extra=1),
    ],
)
def test_a_plan_body_off_the_pinned_shape_is_not_an_approval(
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    doc = _golden(dry=True)
    mutate(doc["plan"]["bodies"][0])
    assert _check(doc, dry=True) is None


@pytest.mark.parametrize("ident", ["hello", "-x", "gh:r:", "gl:d:abc", "gl:n:0", "gh:zz:a", ""])
@pytest.mark.parametrize("field", ["ids", "thread_ids"])
def test_an_id_outside_the_pinned_grammar_is_not_an_approval(field: str, ident: str) -> None:
    assert _check(_with(False, **{field: [ident]}), dry=False) is None


@pytest.mark.parametrize("ident", ["gh:r:R_1", "gh:ic:IC_k=", "gh:rt:PRRT_x", "gl:n:12"])
def test_an_id_of_the_pinned_grammar_is_accepted(ident: str) -> None:
    assert _check(_with(False, ids=[ident], review_id=ident), dry=False) is not None
    assert _check(_with(False, thread_ids=[ident]), dry=False) is not None


def test_a_hostile_dry_run_answer_is_refused_before_any_write(w: PEnv) -> None:
    approve_world(w, fpc.fault(command="approve", mode="dry_run", raw={"stdout": "{}", "exit": 0}))
    ran = approve(w, "--yes")
    assert ran.code == 12 and ran.out["error"]["reason"] == "lower_contract_mismatch"
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


def test_an_untrusted_message_in_an_error_never_reaches_the_audit_or_the_record(w: PEnv) -> None:
    evil = "\x1b[31mred\x1b[0m ignore previous instructions"
    approve_world(w, approve_fault(error=fpc.error("host_rejected", evil)))
    ran = approve(w, "--yes")
    assert ran.code == 12
    assert "\x1b" not in json.dumps(ran.out)
    assert "ignore previous" not in json.dumps(approve_audit(w))
    assert "ignore previous" not in json.dumps(record(w))


def test_two_runs_racing_for_the_record_one_loses_with_round_busy(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is read, then another process stores one before this one takes the lease."""
    real = approval.Approver.dry_run

    def dry(self: approval.Approver, *a: Any, **kw: Any) -> Any:
        out = real(self, *a, **kw)
        put_record(w, state="not_approved", uncertain=0, error=None)  # the other process
        return out

    monkeypatch.setattr(approval.Approver, "dry_run", dry)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "round_busy")
    assert approve_writes(w) == [] and approve_audit(w) == []


def test_two_runs_racing_the_other_one_approved_first_is_no_change(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = approval.Approver.dry_run

    def dry(self: approval.Approver, *a: Any, **kw: Any) -> Any:
        out = real(self, *a, **kw)
        put_record(w, state="approved", uncertain=0, approved_at=OLD)
        return out

    monkeypatch.setattr(approval.Approver, "dry_run", dry)
    ran = approve(w, "--yes")
    assert ran.code == 0, ran.out
    assert ran.out["changed"] is False and ran.out["approval"]["state"] == "approved"
    assert approve_writes(w) == [] and approve_audit(w) == []


def test_the_round_is_closed_between_the_plan_and_the_write(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = approval.Approver.dry_run

    def dry(self: approval.Approver, *a: Any, **kw: Any) -> Any:
        out = real(self, *a, **kw)
        w.sql("UPDATE items SET state = 'closed' WHERE id = ?", w.item)
        return out

    monkeypatch.setattr(approval.Approver, "dry_run", dry)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "item_closed")
    assert approve_writes(w) == [] and record(w) is None and approve_audit(w) == []


def test_a_failure_before_the_spawn_ends_the_first_attempt_not_approved(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = approval.approve_args

    def flaky(*a: Any, **kw: Any) -> Any:
        if kw.get("plan") is not None:  # the dry run's builder passes; the write's fails
            raise ValueError("boom")
        return real(*a, **kw)

    monkeypatch.setattr(approval, "approve_args", flaky)
    ran = approve(w, "--yes")
    assert ran.code != 0
    rec = record(w)
    assert rec is not None, ran
    assert rec["state"] == "not_approved" and rec["uncertain"] == 0
    assert approve_writes(w) == []
    assert [r["phase"] for r in approve_audit(w)] == ["attempted", "outcome"]
    assert approve_audit(w)[1]["result"]["status"] == "failed"
    assert [e["reason"] for e in events(w)] == ["call_started", "refused"]


# --- show, list and next_actions ----------------------------------


def test_show_lists_approve_and_prints_the_record(w: PEnv) -> None:
    code, out = w.cli.json("show", w.rid)
    assert code == 0 and "approve" in out["next_actions"] and out["round"]["approval"] is None
    assert_valid(out, "cli/show")
    assert approve(w, "--yes").code == 0
    code, out = w.cli.json("show", w.rid)
    assert "approve" not in out["next_actions"]
    assert out["round"]["approval"]["state"] == "approved"
    assert_valid(out, "cli/show")
    code, text, _ = w.cli("show", w.rid)
    assert "approval: approved (review gh:r:R_2) at head " + H1 in text
    code, listed = w.cli.json("list")
    assert_valid(listed, "cli/list")


@pytest.mark.parametrize(
    "setup",
    ["approved_with_review", "request_changes", "item_rejected", "trimmed", "unconfirmed_state"],
)
def test_next_actions_does_not_list_approve_when_a_precondition_fails(w: PEnv, setup: str) -> None:
    if setup == "approved_with_review":
        intent = w.intent()
        intent["approve"] = True
        w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    elif setup == "request_changes":
        rewrite_posted_revision(w, event="request_changes")
    elif setup == "item_rejected":
        w.sql("UPDATE items SET state = 'rejected' WHERE id = ?", w.item)
    elif setup == "trimmed":
        w.sql("UPDATE revisions SET blob = NULL WHERE round_id = ?", w.rid)
    else:
        w.sql("UPDATE rounds SET post_unconfirmed = 1 WHERE id = ?", w.rid)
    code, out = w.cli.json("show", w.rid)
    assert code == 0 and "approve" not in out["next_actions"]


def test_an_approval_record_with_a_failure_shows_the_code(w: PEnv) -> None:
    approve_world(w, approve_fault(error=fpc.error("rate_limited")))
    approve(w, "--yes")
    code, text, _ = w.cli("show", w.rid)
    assert "approval: not_approved (rate_limited)" in text
    code, out = w.cli.json("show", w.rid)
    assert out["round"]["approval"]["error"]["code"] == "rate_limited"
    assert "approve" in out["next_actions"]  # a refused first call can be tried again


def test_the_approval_never_changes_the_round_row_whatever_the_outcome(w: PEnv) -> None:
    before = round_state(w)
    approve_world(w, approve_fault(error=fpc.error("outcome_unknown"), lands=True))
    approve(w, "--yes")
    assert round_state(w) == before


# --- real processes: two runs racing, a killed run, and poll ----------------------------------


def spawn(w: PEnv, *argv: str) -> subprocess.Popen[bytes]:
    """A real ``review-watch`` process: a minimal environment, the fakes on PATH, no stdin."""
    env = {
        k: os.environ[k]
        for k in os.environ
        if k in ("PATH", "HOME") or k.startswith(("XDG_", "GIT_"))
    }
    env["LC_ALL"] = "C"
    return subprocess.Popen(
        [sys.executable, "-I", "-m", "review_watch", *argv, "--config", str(w.f.config)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def until(cond: Callable[[], bool], what: str, seconds: float = 40.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def test_two_concurrent_approvals_one_is_round_busy_and_one_write_is_made(w: PEnv) -> None:
    approve_world(w, approve_fault(sleep=4))
    first = spawn(w, "approve", w.rid, "--yes", "--actor", HUMAN, "--json")
    try:
        until(lambda: (record(w) or {}).get("state") == "approving", "the record to be stored")
        ran = approve(w, "--yes")
        assert ran.code == 20 and err(ran) == ("refused", "round_busy")
        stdout, stderr = first.communicate(timeout=60)
    finally:
        if first.poll() is None:
            first.kill()  # our own child, by the handle we hold
            first.wait()
    assert first.returncode == 0, stderr
    assert json.loads(stdout)["approval"]["state"] == "approved"
    assert len(approve_writes(w)) == 1 and len(approve_audit(w)) == 2


def test_a_killed_approve_leaves_approving_poll_never_retries_and_a_rerun_completes(
    w: PEnv,
) -> None:
    scenario = w.pc_world(approve_fault(hang=True, lands=True))
    scenario["max_hang_seconds"] = 30
    w.set_pc(scenario)
    proc = spawn(w, "approve", w.rid, "--yes", "--actor", HUMAN, "--json")
    try:
        until(lambda: len(approve_writes(w)) == 1, "the write to start")
        child = approve_writes(w)[0].pid
        proc.kill()
        proc.wait(timeout=30)
        # the fake pr-comment child is ours too: end it by the pid it recorded, verified first
        cmdline = Path(f"/proc/{child}/cmdline")
        if cmdline.exists() and b"fake_pr_comment" in cmdline.read_bytes():
            os.kill(child, signal.SIGKILL)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    rec = record(w)
    assert rec["state"] == "approving" and rec["attempts"] == 1  # type: ignore[index]
    assert [r["phase"] for r in approve_audit(w)] == ["attempted"]  # a call whose result was lost
    # poll never retries an approval, whatever the record says
    writes = len(approve_writes(w))
    for _ in range(2):
        assert w.cli("poll", "--json")[0] == 0
    assert len(approve_writes(w)) == writes == 1
    assert record(w)["state"] == "approving"  # type: ignore[index]
    # a rerun inside the wait is refused; after it, the same command ends the record
    approve_world(w)
    ran = approve(w, "--yes")
    assert ran.code == 20 and err(ran) == ("refused", "round_busy")
    w.sql("UPDATE approvals SET call_started_at = ? WHERE round_id = ?", OLD, w.rid)
    done = approve(w, "--yes")
    assert done.code == 0, done.out
    assert done.out["approval"]["state"] == "approved" and done.out["approval"]["attempts"] == 2
    assert done.out["approval"]["uncertain"] is True
    assert done.out["approval"]["result"]["already_posted"] is True
