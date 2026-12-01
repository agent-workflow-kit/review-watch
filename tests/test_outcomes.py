"""Gate outcomes (#34): ``gatectl outcome`` filed per gate record after a human ``accept``
exactly as the table of the interface says, once per decision id, and never in the way of the
human action. Everything goes through the real gateway against the fake gatectl, forgectl and
pr-comment."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway, outcomes
from review_watch.store import Store
from tests import fakes_gatectl as fg
from tests import fakes_pr_comment as fpc
from tests.autopost_harness import APPROVE, APPROVE_CONFIG, ENABLED, POST, AEnv, aenv_fixture
from tests.faketools import Toolbox
from tests.finalize_harness import PR1
from tests.post_harness import H1, H2
from tests.schema_helpers import assert_valid

ID = "gd-aaaaaaaaaaab"


@pytest.fixture
def make(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Callable[..., AEnv]]:
    build = aenv_fixture(tmp_path, fake_tools, monkeypatch, capsys)
    made: list[AEnv] = []

    def tracked(**kw: Any) -> AEnv:
        env = build(**kw)
        made.append(env)
        return env

    yield tracked
    for env in made:
        env.p.f.db.close()


def gated(
    make: Callable[..., AEnv],
    post: str = "allow",
    approve: str | None = None,
    state: str = "enforced",
    **kw: Any,
) -> AEnv:
    """A drafted round with its gate records (the gates called, nothing posted)."""
    policies = {POST: fg.policy(state, post)}
    if approve is not None:
        policies[APPROVE] = fg.policy(state, approve)
    w = make(
        extra=APPROVE_CONFIG if approve is not None else ENABLED,
        gatectl=fg.world(policies),
        **kw,
    )
    if approve is not None:
        w.p.set_pc(fpc.world([fpc.pr_state(PR1, head_sha=H1)], config={"allow_auto_approve": True}))
    w.step(auto=False)
    assert w.records()["post_gate"]["decision_id"] is not None
    return w


def filed(w: AEnv) -> list[tuple[str, str]]:
    """``(decision id, outcome)`` of every ``gatectl outcome`` call, in order."""
    return [(c.extra["decision_id"], c.extra["outcome"]) for c in w.outcome_calls()]


# --- the table ----------------------------------------------------------------------------------

# (gate, action, edited, decision) -> outcome, the eight rows of the interface
ROWS: list[tuple[str, str, bool, str, str]] = [
    ("post", "accept", False, "allow", "agree"),
    ("post", "accept", True, "allow", "disagree"),
    ("post", "reject", False, "allow", "disagree"),
    ("post", "accept", False, "deny", "disagree"),
    ("post", "accept", False, "escalate", "disagree"),
    ("post", "accept", True, "deny", "agree"),
    ("post", "reject", False, "escalate", "agree"),
    ("approve", "accept", False, "allow", "agree"),
    ("approve", "reject", False, "allow", "disagree"),
    ("approve", "accept", False, "deny", "disagree"),
    ("approve", "accept", False, "escalate", "disagree"),
    ("approve", "reject", False, "deny", "agree"),
    ("approve", "reject", False, "escalate", "agree"),
]


@pytest.mark.parametrize(("gate", "action", "edited", "decision", "outcome"), ROWS)
def test_outcome_for_follows_the_table(
    gate: str, action: str, edited: bool, decision: str, outcome: str
) -> None:
    record = {"decision_id": ID, "decision": decision, "error": None, "outcome": None}
    got = outcomes.outcome_for(
        f"{gate}_gate", record, action=action, edited=edited, approve=gate == "approve"
    )
    assert got == outcome


@pytest.mark.parametrize("action", ["accept", "reject"])
@pytest.mark.parametrize("decision", ["allow", "deny", "escalate"])
def test_nothing_is_filed_for_the_approve_gate_of_an_edited_round(
    action: str, decision: str
) -> None:
    record = {"decision_id": ID, "decision": decision, "error": None, "outcome": None}
    assert (
        outcomes.outcome_for("approve_gate", record, action=action, edited=True, approve=True)
        is None
    )


@pytest.mark.parametrize("decision", ["allow", "deny", "escalate"])
def test_nothing_is_filed_for_the_approve_gate_of_an_accept_without_approve(decision: str) -> None:
    record = {"decision_id": ID, "decision": decision, "error": None, "outcome": None}
    got = outcomes.outcome_for("approve_gate", record, action="accept", edited=False, approve=False)
    assert got is None


@pytest.mark.parametrize(
    "record",
    [
        None,
        "x",
        {},
        {"decision_id": None, "decision": "allow", "error": None, "outcome": None},
        {"decision_id": ID, "decision": None, "error": None, "outcome": None},  # off
        {"decision_id": ID, "decision": "allow", "error": "gate_error", "outcome": None},
        {"decision_id": ID, "decision": "allow", "error": None, "outcome": "agree"},  # filed
        {"decision_id": "gd-x; rm -rf", "decision": "allow", "error": None, "outcome": None},
        {"decision_id": ID, "decision": "maybe", "error": None, "outcome": None},
        {"decision_id": ID, "decision": ["allow"], "error": None, "outcome": None},
    ],
)
def test_a_record_that_is_not_a_clean_decision_files_nothing(record: Any) -> None:
    for slot in outcomes.SLOTS:
        for action in ("accept", "reject"):
            assert (
                outcomes.outcome_for(slot, record, action=action, edited=False, approve=True)
                is None
            )


def test_outcome_args_refuses_anything_but_ids_enums_and_actors() -> None:
    assert outcomes.outcome_args(ID, "agree", "human:me") == [
        "outcome", ID, "agree", "--actor", "human:me", "--signal", "human", "--json",
    ]  # fmt: skip
    for bad in ("--signal", "gd-a b", "gd-AAAAAAAAAAAB", "gd-aaaaaaaaaaab\n", "", "gd-aaaaaaaaaaa"):
        with pytest.raises(ValueError):
            outcomes.outcome_args(bad, "agree", "human:me")
    with pytest.raises(ValueError):
        outcomes.outcome_args(ID, "maybe", "human:me")
    for actor in ("auto:x", "human:", "human:a b", "human:a\n", "me", "human:" + "a" * 65):
        with pytest.raises(ValueError):
            outcomes.outcome_args(ID, "agree", actor)


# --- the table through accept -------------------------------------------------------------------


def test_row_post_accept_unedited_allow_files_agree(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    code, out = w.p.accept("--yes")
    assert code == 0, out
    gd = w.records()["post_gate"]["decision_id"]
    assert filed(w) == [(gd, "agree")]
    assert out["outcomes"] == [{"decision_id": gd, "outcome": "agree", "changed": True}]
    assert w.records()["post_gate"]["outcome"] == "agree"
    (call,) = w.outcome_calls()
    assert list(call.argv[1:]) == [
        "outcome", gd, "agree", "--actor", "human:me", "--signal", "human", "--json"
    ]  # fmt: skip


def test_the_accept_result_with_outcomes_validates_against_the_schema(
    make: Callable[..., AEnv],
) -> None:
    w = make(gatectl=fg.world({POST: fg.policy()}))
    w.tune(w.real_meta | {"risk": "low"})  # the round's real meta (the schema checks it)
    w.step(auto=False)
    code, out = w.p.accept("--yes")
    assert code == 0 and len(out["outcomes"]) == 1, out
    assert_valid(out, "cli/accept")


def test_row_post_accept_edited_allow_files_disagree(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    w.sql("UPDATE rounds SET edited = 1 WHERE id = ?", w.p.rid)
    code, out = w.p.accept("--yes")
    assert code == 0, out
    gd = w.records()["post_gate"]["decision_id"]
    assert filed(w) == [(gd, "disagree")] and w.records()["post_gate"]["outcome"] == "disagree"


@pytest.mark.parametrize("decision", ["deny", "escalate"])
def test_row_post_accept_unedited_of_a_deny_or_escalate_files_disagree(
    make: Callable[..., AEnv], decision: str
) -> None:
    w = gated(make, post=decision)
    code, out = w.p.accept("--yes")
    assert code == 0, out
    gd = w.records()["post_gate"]["decision_id"]
    assert filed(w) == [(gd, "disagree")]  # over-strict, counted only


@pytest.mark.parametrize("decision", ["deny", "escalate"])
def test_row_post_accept_edited_of_a_deny_or_escalate_files_agree(
    make: Callable[..., AEnv], decision: str
) -> None:
    w = gated(make, post=decision)
    w.sql("UPDATE rounds SET edited = 1 WHERE id = ?", w.p.rid)
    code, out = w.p.accept("--yes")
    assert code == 0, out
    gd = w.records()["post_gate"]["decision_id"]
    assert filed(w) == [(gd, "agree")]  # a human was needed


def test_row_approve_accept_with_approve_of_an_allow_files_both_agree(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make, approve="allow")
    code, out = w.p.accept("--yes", "--approve")
    assert code == 0, out
    records = w.records()
    ids = [records["post_gate"]["decision_id"], records["approve_gate"]["decision_id"]]
    assert filed(w) == [(ids[0], "agree"), (ids[1], "agree")]  # post first
    assert [o["decision_id"] for o in out["outcomes"]] == ids
    assert records["approve_gate"]["outcome"] == "agree"


@pytest.mark.parametrize("decision", ["deny", "escalate"])
def test_row_approve_accept_with_approve_of_a_deny_or_escalate_files_disagree(
    make: Callable[..., AEnv], decision: str
) -> None:
    w = gated(make, approve=decision)
    code, out = w.p.accept("--yes", "--approve")
    assert code == 0, out
    records = w.records()
    assert filed(w) == [
        (records["post_gate"]["decision_id"], "agree"),
        (records["approve_gate"]["decision_id"], "disagree"),
    ]


def test_an_accept_without_approve_files_nothing_for_the_approve_gate(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make, approve="allow")
    code, out = w.p.accept("--yes")
    assert code == 0, out
    records = w.records()
    assert filed(w) == [(records["post_gate"]["decision_id"], "agree")]
    assert records["approve_gate"]["outcome"] is None


def test_an_accept_with_approve_of_an_edited_round_files_nothing_for_the_approve_gate(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make, approve="allow")
    w.sql("UPDATE rounds SET edited = 1 WHERE id = ?", w.p.rid)
    code, out = w.p.accept("--yes", "--approve")
    assert code == 0, out
    assert filed(w) == [(w.records()["post_gate"]["decision_id"], "disagree")]
    assert w.records()["approve_gate"]["outcome"] is None


# --- the table through reject (the command is #32: its seam is file_outcomes) -------------------


@pytest.mark.parametrize(
    ("post", "approve", "expected"),
    [
        ("allow", None, ["disagree"]),
        ("escalate", None, ["agree"]),
        ("allow", "allow", ["disagree", "disagree"]),
        ("allow", "deny", ["disagree", "agree"]),
        ("allow", "escalate", ["disagree", "agree"]),
    ],
)
def test_a_reject_files_the_reject_rows(
    make: Callable[..., AEnv], post: str, approve: str | None, expected: list[str]
) -> None:
    w = gated(make, post=post, approve=approve)
    with Store.open(w.p.root) as store:
        got = outcomes.file_outcomes(
            store, w.p.f.loaded, w.p.rid, actor="human:me", action="reject", edited=False
        )
    assert [f.outcome for f in got] == expected
    assert [o for _, o in filed(w)] == expected


def test_a_reject_of_an_edited_round_files_the_post_gate_only(make: Callable[..., AEnv]) -> None:
    w = gated(make, approve="allow")
    with Store.open(w.p.root) as store:
        got = outcomes.file_outcomes(
            store, w.p.f.loaded, w.p.rid, actor="human:me", action="reject", edited=True
        )
    assert [f.outcome for f in got] == ["disagree"]
    assert len(w.outcome_calls()) == 1


# --- the table through the reject command -------------------------------------------------------


def reject(w: AEnv, *argv: str) -> tuple[int, Any]:
    code, out, _err = w.p.cli("reject", w.p.rid, "--yes", "--actor", "human:me", "--json", *argv)
    return code, json.loads(out)


@pytest.mark.parametrize(
    ("post", "approve", "expected"),
    [
        ("allow", None, ["disagree"]),
        ("escalate", None, ["agree"]),
        ("deny", None, ["agree"]),
        ("allow", "allow", ["disagree", "disagree"]),
        ("allow", "deny", ["disagree", "agree"]),
        ("allow", "escalate", ["disagree", "agree"]),
    ],
)
def test_the_reject_command_files_the_reject_rows(
    make: Callable[..., AEnv], post: str, approve: str | None, expected: list[str]
) -> None:
    w = gated(make, post=post, approve=approve)
    code, out = reject(w)
    assert code == 0, out
    assert [o for _, o in filed(w)] == expected
    assert [o["outcome"] for o in out["outcomes"]] == expected
    assert w.state() == "rejected"
    assert_valid(out, "cli/reject")


def test_the_reject_command_of_an_edited_round_files_the_post_gate_only(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make, approve="allow")
    w.sql("UPDATE rounds SET edited = 1 WHERE id = ?", w.p.rid)
    code, out = reject(w)
    assert code == 0, out
    assert [o for _, o in filed(w)] == ["disagree"]
    assert w.records()["approve_gate"]["outcome"] is None


def test_the_reject_command_files_a_shadow_decision(make: Callable[..., AEnv]) -> None:
    w = gated(make, state="shadow")
    code, out = reject(w)
    assert code == 0, out
    assert filed(w) == [(w.records()["post_gate"]["decision_id"], "disagree")]
    assert w.records()["post_gate"]["outcome"] == "disagree"


def test_a_repeated_reject_files_nothing_more(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    assert reject(w)[0] == 0
    code, _out = reject(w)  # a terminal round is refused (20): nothing is filed again
    assert code == 20
    code, out, _ = w.p.cli("reject", w.p.item, "--yes", "--actor", "human:me", "--json")
    assert code == 0, out
    assert len(w.outcome_calls()) == 1


def test_a_reject_dry_run_files_nothing(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    code, out = reject(w, "--dry-run")
    assert code == 0 and out["outcomes"] == [] and w.outcome_calls() == []


def test_a_missing_gatectl_does_not_stop_the_reject(
    make: Callable[..., AEnv], fake_tools: Toolbox
) -> None:
    w = gated(make)
    fake_tools.remove("gatectl")
    code, out = reject(w)
    assert code == 0 and w.state() == "rejected" and out["outcomes"] == []
    assert w.records()["post_gate"]["outcome"] is None
    (event,) = gate_events(w)
    assert event["error"] == "tool_missing"


def test_a_failing_gatectl_does_not_stop_the_reject(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    w.gatectl.set_scenario(
        fg.world(
            {POST: fg.policy("enforced", "allow")},
            faults=[fg.fault(command="outcome", exit=1)],
        )
    )
    code, out = reject(w)
    assert code == 0 and w.state() == "rejected" and out["outcomes"] == []
    assert w.records()["post_gate"]["outcome"] is None


def test_the_reject_outcome_audit_pair_carries_the_actor_source(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    reject(w)
    records = w.p.audit()
    rej = next(r for r in records if r["action"] == "reject" and r["phase"] == "attempted")
    out = next(r for r in records if r["action"] == "gate_outcome" and r["phase"] == "attempted")
    assert out["actor"] == "human:me"
    assert out["inputs"]["actor_source"] == rej["inputs"]["actor_source"] == "flag"
    assert out["inputs"]["stdin_tty"] is rej["inputs"]["stdin_tty"]
    assert_valid(out, "audit")


def test_rejecting_an_item_files_the_outcomes_of_its_round(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    code, out, _ = w.p.cli("reject", w.p.item, "--yes", "--actor", "human:me", "--json")
    assert code == 0, out
    assert [o for _, o in filed(w)] == ["disagree"]


# --- once per decision id, and nothing filed on a doubt -----------------------------------------


def test_an_outcome_is_filed_once_per_decision_id(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    w.p.accept("--yes")
    assert len(w.outcome_calls()) == 1
    with Store.open(w.p.root) as store:  # a second filing (a replay) calls nothing
        again = outcomes.file_outcomes(
            store, w.p.f.loaded, w.p.rid, actor="human:me", action="accept", edited=False
        )
    assert again == [] and len(w.outcome_calls()) == 1


def test_a_lost_filing_is_repeated_and_gatectl_answers_changed_false(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make)
    w.p.accept("--yes")
    rec = w.records()
    rec["post_gate"]["outcome"] = None  # the store lost the memory (a crash after the call)
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(rec), w.p.rid)
    with Store.open(w.p.root) as store:
        got = outcomes.file_outcomes(
            store, w.p.f.loaded, w.p.rid, actor="human:me", action="accept", edited=False
        )
    assert [(f.outcome, f.changed) for f in got] == [("agree", False)]  # changed: false is success
    assert w.records()["post_gate"]["outcome"] == "agree"


def test_a_shadow_gate_record_with_a_decision_id_gets_its_outcome(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make, state="shadow")
    code, out = w.p.accept("--yes")
    assert code == 0, out
    assert filed(w) == [(w.records()["post_gate"]["decision_id"], "agree")]


@pytest.mark.parametrize("scenario", ["off", "not_applicable"])
def test_a_record_without_a_decision_id_files_nothing(
    make: Callable[..., AEnv], scenario: str
) -> None:
    w = make(gatectl=fg.scenario(scenario))
    w.step(auto=False)
    code, out = w.p.accept("--yes")
    assert code == 0 and out["outcomes"] == [] and w.outcome_calls() == []


def test_a_round_without_gate_records_files_nothing(make: Callable[..., AEnv]) -> None:
    w = make(extra="")
    code, out = w.p.accept("--yes")
    assert code == 0 and out["outcomes"] == [] and w.outcome_calls() == []


def test_a_gate_error_record_files_nothing(make: Callable[..., AEnv]) -> None:
    broken = fg.world(
        {POST: fg.policy()}, faults=[fg.fault(command="check", error={"code": "internal"})]
    )
    w = make(gatectl=broken)
    w.step(auto=False)
    code, out = w.p.accept("--yes")
    assert code == 0 and out["outcomes"] == [] and w.outcome_calls() == []


def test_nothing_is_filed_for_a_round_that_was_ever_stale(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    with Store.open(w.p.root) as store:
        item = store.conn.execute("SELECT item_id FROM rounds WHERE id = ?", (w.p.rid,)).fetchone()[
            0
        ]
        store.append_event(
            item, "round_state",
            {"round": w.p.rid, "from": "drafted", "to": "stale", "reason": "head_moved"},
            round_id=w.p.rid,
        )  # fmt: skip
        store.append_event(
            item, "round_state",
            {"round": w.p.rid, "from": "stale", "to": "drafted", "reason": "anchor_restored"},
            round_id=w.p.rid,
        )  # fmt: skip
    code, out = w.p.accept("--yes")
    assert code == 0 and out["outcomes"] == [] and w.outcome_calls() == []


def test_nothing_is_filed_for_a_reanchored_post(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    w.set_world(head=H2)
    w.p.set_forge(head=H2)
    w.p.set_pc(w.p.pc_world(head=H2))
    code, out = w.p.accept("--yes", "--reanchor")
    assert code == 0 and out["reanchored"] is True, out
    assert out["outcomes"] == [] and w.outcome_calls() == []


def test_a_dry_run_and_a_failed_accept_file_nothing(make: Callable[..., AEnv]) -> None:
    refusal = fpc.fault(
        command="review", mode="write", nth=1, error=fpc.error("refused", reason="plan_changed")
    )
    w = gated(make, pc_faults=(refusal,))
    code, _ = w.p.accept("--dry-run")
    assert code == 0 and w.outcome_calls() == []
    code, _ = w.p.accept("--yes")
    assert code != 0 and w.outcome_calls() == []  # refused: nothing was posted


def test_completing_an_automatic_intent_files_nothing(make: Callable[..., AEnv]) -> None:
    from tests.test_accept import to_posting

    w = gated(make)
    gd = w.records()["post_gate"]["decision_id"]
    to_posting(w.p, automatic=True, actor="auto:review-post", decision_ids=(gd,))
    code, out = w.p.accept("--yes")
    assert code == 0, out
    assert out["outcomes"] == [] and w.outcome_calls() == []


# --- trouble with gatectl never blocks the human action -----------------------------------------


def gate_events(w: AEnv) -> list[dict[str, Any]]:
    with Store.open(w.p.root) as store:
        rows = store.conn.execute(
            "SELECT data, level FROM events WHERE kind = 'gate_outcome' ORDER BY id"
        ).fetchall()
    return [json.loads(r[0]) | {"level": r[1]} for r in rows]


def test_a_missing_gatectl_does_not_stop_the_accept(
    make: Callable[..., AEnv], fake_tools: Toolbox
) -> None:
    w = gated(make)
    fake_tools.remove("gatectl")
    code, out = w.p.accept("--yes")
    assert code == 0 and w.state() == "posted" and out["outcomes"] == []
    assert w.records()["post_gate"]["outcome"] is None  # not filed, so not remembered as filed
    (event,) = gate_events(w)
    assert (
        event["error"] == "tool_missing" and event["changed"] is None and event["level"] == "warn"
    )


@pytest.mark.parametrize(
    "fault",
    [
        fg.fault(command="outcome", error={"code": "internal"}),
        fg.fault(command="outcome", error={"code": "not_found"}),
        fg.fault(command="outcome", raw={"stdout": "{not json", "exit": 0}),
        fg.fault(command="outcome", raw={"stdout": "[]", "exit": 0}),
        fg.fault(command="outcome", raw={"stdout": json.dumps({"decision_id": ID}), "exit": 0}),
        fg.fault(
            command="outcome",
            raw={
                "stdout": json.dumps({"decision_id": ID, "outcome": "agree", "changed": "yes"}),
                "exit": 0,
            },
        ),
        fg.fault(command="outcome", exit=1),
    ],
    ids=["exit-1", "not-found", "junk", "list", "partial", "changed-not-bool", "no-answer"],
)
def test_a_failing_or_hostile_gatectl_does_not_stop_the_accept_and_files_nothing(
    make: Callable[..., AEnv], fault: dict[str, Any]
) -> None:
    w = gated(make)
    w.gatectl.set_scenario(fg.world({POST: fg.policy()}, faults=[fault]))
    code, out = w.p.accept("--yes")
    assert code == 0 and w.state() == "posted", out
    assert out["outcomes"] == [] and w.records()["post_gate"]["outcome"] is None


def test_an_answer_for_another_decision_is_not_a_filing(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    wrong = json.dumps({"decision_id": "gd-bbbbbbbbbbbb", "outcome": "agree", "changed": True})
    w.gatectl.set_scenario(
        fg.world({POST: fg.policy()}, faults=[fg.fault(command="outcome", raw={"stdout": wrong})])
    )
    code, out = w.p.accept("--yes")
    assert code == 0 and out["outcomes"] == [] and w.records()["post_gate"]["outcome"] is None


# --- audit, log and arguments -------------------------------------------------------------------


def test_each_filing_is_one_audit_pair_and_one_log_event(make: Callable[..., AEnv]) -> None:
    w = gated(make, approve="allow")
    w.p.accept("--yes", "--approve")
    pairs = [r for r in w.p.audit() if r["action"] == "gate_outcome"]
    assert [r["phase"] for r in pairs] == ["attempted", "outcome"] * 2
    assert {r["actor"] for r in pairs} == {"human:me"}
    records = w.records()
    assert [r["decision_id"] for r in pairs[::2]] == [
        records["post_gate"]["decision_id"],
        records["approve_gate"]["decision_id"],
    ]
    assert pairs[0]["attempt_id"] == pairs[1]["attempt_id"] != pairs[2]["attempt_id"]
    assert [r["result"]["status"] for r in pairs[1::2]] == ["ok", "ok"]
    assert [r["result"]["outcome"] for r in pairs[1::2]] == ["agree", "agree"]
    for record in pairs:
        assert_valid(record, "audit")
    events = gate_events(w)
    assert [(e["outcome"], e["changed"]) for e in events] == [("agree", True), ("agree", True)]
    assert all("error" not in e for e in events)
    # the human filings say so: signal human (the revert detector's say revert)
    assert {e["signal"] for e in events} == {"human"} and all("revert_pr" not in e for e in events)
    assert {r["inputs"]["signal"] for r in pairs} == {"human"}


def outcome_inputs(w: AEnv) -> tuple[dict[str, Any], dict[str, Any]]:
    """``inputs`` of the accept pair and of the first ``gate_outcome`` pair."""
    records = w.p.audit()
    accept = next(r for r in records if r["action"] == "accept" and r["phase"] == "attempted")
    out = next(r for r in records if r["action"] == "gate_outcome" and r["phase"] == "attempted")
    return accept["inputs"], out["inputs"]


def test_the_outcome_audit_pair_carries_the_real_actor_source_for_actor(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make)
    w.p.accept("--yes")  # with ``--actor human:me``
    accept, out = outcome_inputs(w)
    assert accept["actor_source"] == "flag" and out["actor_source"] == "flag"
    assert out["stdin_tty"] is accept["stdin_tty"]


def test_the_outcome_audit_pair_carries_the_callers_source_and_tty(
    make: Callable[..., AEnv],
) -> None:
    w = gated(make)  # a default (TTY) actor cannot be driven from a test: call the seam
    with Store.open(w.p.root) as store:
        outcomes.file_outcomes(
            store, w.p.f.loaded, w.p.rid, actor="human:me", action="accept", edited=False,
            actor_source="tty", stdin_tty=True,
        )  # fmt: skip
    out = next(r for r in w.p.audit() if r["action"] == "gate_outcome")
    assert out["inputs"]["actor_source"] == "tty" and out["inputs"]["stdin_tty"] is True
    assert_valid(out, "audit")


def test_a_filing_that_cannot_be_audited_is_not_made(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import audit

    w = gated(make)

    def refuse(self: audit.AuditWriter, **kwargs: Any) -> Any:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(audit.AuditWriter, "attempt", refuse)
        # the accept's own audit pair needs the writer too, so call the filing directly
        with Store.open(w.p.root) as store:
            got = outcomes.file_outcomes(
                store, w.p.f.loaded, w.p.rid, actor="human:me", action="accept", edited=False
            )
    assert got == [] and w.outcome_calls() == []


def test_the_outcome_calls_carry_ids_and_enums_only(make: Callable[..., AEnv]) -> None:
    w = gated(make)
    w.p.accept("--yes")
    gd = w.records()["post_gate"]["decision_id"]
    for call in w.outcome_calls():
        assert list(call.argv[1:]) == [
            "outcome", gd, "agree", "--actor", "human:me", "--signal", "human", "--json"
        ]  # fmt: skip


# --- the revert filing's builder, parser and memory writer (#44) -------------------------------


def test_the_revert_argv_is_exactly_one_checked_command() -> None:
    assert outcomes.revert_args(ID) == [
        "outcome", ID, "disagree", "--actor", "auto:review-watch", "--signal", "revert", "--json",
    ]  # fmt: skip
    for bad in ("", "gd-a b", "gd-AAAAAAAAAAAB", "gd-aaaaaaaaaaab\n", "--signal", "gd-aaaaaaaaaaa",
                "gd-aaaaaaaaaaab --reason-file x"):  # fmt: skip
        with pytest.raises(ValueError):
            outcomes.revert_args(bad)


def _answer(**kw: Any) -> gateway.Result:
    doc: dict[str, Any] = {
        "decision_id": ID, "outcome": "disagree", "signal": "revert", "actor": "auto:review-watch",
        "changed": True, "effective_outcome": "disagree", "miss": "unsafe", "state_change": None,
    }  # fmt: skip
    doc.update(kw)
    doc = {k: v for k, v in doc.items() if v is not _MISSING}
    return gateway.Result(("gatectl",), gateway.Outcome.EXITED, 0, stdout=json.dumps(doc))


_MISSING = object()


def test_the_revert_parser_takes_the_good_answer_and_reads_only_changed() -> None:
    assert outcomes.parse_revert_answer(_answer(), ID) is True
    assert outcomes.parse_revert_answer(_answer(changed=False), ID) is False


@pytest.mark.parametrize(
    "kw",
    [
        {"decision_id": "gd-bbbbbbbbbbbb"},
        {"outcome": "agree"},
        {"signal": "human"},
        {"signal": _MISSING},
        {"actor": "human:me"},
        {"actor": _MISSING},
        {"changed": "true"},
        {"changed": 1},
        {"changed": None},
        {"changed": _MISSING},
    ],
)
def test_the_revert_parser_refuses_a_wrong_or_missing_field(kw: dict[str, Any]) -> None:
    assert outcomes.parse_revert_answer(_answer(**kw), ID) is None


@pytest.mark.parametrize(
    "result",
    [
        gateway.Result(("g",), gateway.Outcome.EXITED, 1, stdout="{}"),
        gateway.Result(("g",), gateway.Outcome.EXITED, 0, stdout="not json"),
        gateway.Result(("g",), gateway.Outcome.EXITED, 0, stdout="[]"),
        gateway.Result(("g",), gateway.Outcome.EXITED, 0, stdout='{"changed": NaN}'),
        gateway.Result(("g",), gateway.Outcome.TIMEOUT, None),
        gateway.Result(("g",), gateway.Outcome.NOT_FOUND, None),
    ],
)
def test_the_revert_parser_refuses_a_failed_or_unreadable_call(result: gateway.Result) -> None:
    assert outcomes.parse_revert_answer(result, ID) is None


def test_the_human_parser_stays_as_loose_as_before() -> None:
    doc = {"decision_id": ID, "outcome": "agree", "changed": False}
    res = gateway.Result(("g",), gateway.Outcome.EXITED, 0, stdout=json.dumps(doc))
    assert outcomes._parse(res, ID, "agree") is False
