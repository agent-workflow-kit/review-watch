"""The revert detector (#44): evidence, exclusions, once-only filing and the safety rules, through
the real ``poll`` cycle, the real gateway and the fakes of forgectl and gatectl."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_watch import revert
from review_watch.discover import CycleHealth
from review_watch.errors import CliError
from tests import fakes_forgectl as ff
from tests import fakes_gatectl as fg
from tests.faketools import Toolbox
from tests.revert_harness import (
    DAY,
    DECISION,
    MARKER,
    P_DIFF,
    P_PR,
    POLICY,
    R2_HEAD,
    R2_MERGE,
    R2_PR,
    R_DIFF,
    R_HEAD,
    R_PR,
    REPO,
    RevertWorld,
    gate_record,
    stamp,
)
from tests.schema_helpers import assert_valid

Make = Callable[..., RevertWorld]


@pytest.fixture
def mk(tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]) -> Make:
    def build(**kw: Any) -> RevertWorld:
        return RevertWorld(tmp_path, fake_tools, capsys, **kw)

    return build


def filed(w: RevertWorld) -> int:
    return len(w.outcome_calls())


# --- the acceptance scenario ----------------------------------------------------------------------


def test_a_revert_files_exactly_one_outcome_and_the_next_poll_files_nothing(mk: Make) -> None:
    w = mk()
    doc = w.poll()
    assert (doc["revert_checked"], doc["revert_filed"]) == (1, 1)
    (call,) = w.outcome_calls()
    assert call.argv == (
        "gatectl", "outcome", DECISION, "disagree", "--actor", "auto:review-watch",
        "--signal", "revert", "--json",
    )  # fmt: skip
    assert call.stdin is None
    (recorded,) = w.decision_outcomes()
    assert recorded == {"outcome": "disagree", "actor": "auto:review-watch", "signal": "revert"}
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"], rec["revert_pr"], rec["changed"]) == (
        "filed", 1, R_PR, True,
    )  # fmt: skip
    row = w.watch()
    assert row is not None
    assert (row["state"], row["reason"], row["revert_pr"]) == ("filed", "filed", R_PR)
    assert row["revert_merge_commit_sha"] == "4" * 40 and row["next_check_at"] is None
    before = len(w.forge_calls())
    again = w.poll()
    assert (again["revert_checked"], again["revert_filed"]) == (0, 0)
    assert filed(w) == 1
    later = {c.extra.get("command") for c in w.forge_calls()[before:]}
    assert later <= {
        "--version",
        "whoami",
        "prs",
    }  # the cycle's own discovery; nothing for the watch


def test_the_filing_writes_the_audit_pair_and_the_log_events(mk: Make) -> None:
    w = mk()
    w.poll()
    records = [r for r in w.audit() if r["action"] == "gate_outcome"]
    assert [r["phase"] for r in records] == ["attempted", "outcome"]
    first = records[0]
    assert first["actor"] == "auto:review-watch" and first["target"] == P_PR
    assert first["decision_id"] == DECISION
    assert first["inputs"]["signal"] == "revert" and first["inputs"]["revert_pr"] == R_PR
    assert first["inputs"]["revert_merge_commit_sha"] == "4" * 40
    assert first["inputs"]["head_sha"] == "1" * 40
    assert records[1]["result"]["status"] == "ok"
    (outcome,) = w.events("gate_outcome")
    assert outcome["signal"] == "revert" and outcome["revert_pr"] == R_PR
    assert outcome["changed"] is True and "error" not in outcome
    states = [(e["from"], e["to"], e["reason"]) for e in w.events("revert_watch")]
    assert states == [
        (None, "watching", "merged"), ("watching", "found", "revert_found"),
        ("found", "filed", "filed"),
    ]  # fmt: skip


def test_the_log_and_audit_records_validate_against_the_schemas(mk: Make) -> None:
    from review_watch.log import read_log

    w = mk()
    w.poll()
    w.poll()
    from review_watch.store import state_dir

    for record in read_log(state_dir()).records:
        assert_valid(record, "log")
    for record in w.audit():
        assert_valid(record, "audit")


def test_status_counts_the_watches_and_show_carries_the_record(mk: Make) -> None:
    w = mk()
    w.poll()
    code, status = w.rw.json("status")
    assert code == 0
    assert_valid(status, "cli/status")
    assert status["revert"] == {"enabled": True, "watching": 0, "found": 0, "filed": 1}
    code, shown = w.rw.json("show", w.item)
    assert code == 0
    assert shown["round"]["approve_gate"]["revert_outcome"]["state"] == "filed"
    assert_valid(shown, "cli/show")
    code, text, _ = w.rw("show", w.item)
    assert code == 0 and "revert outcome: filed (1 call(s))" in text
    code, text, _ = w.rw("status")
    assert code == 0 and "revert detector: on, watching 0, found 0, filed 1" in text


# --- off by default ---------------------------------------------------------------------------


def test_off_by_default_makes_no_forgectl_call_for_it(mk: Make) -> None:
    w = mk(revert_cfg="enabled: false\n")
    doc = w.poll()
    assert (doc["revert_checked"], doc["revert_filed"]) == (0, 0)
    assert {c.extra.get("command") for c in w.forge_calls()} <= {"whoami", "prs", "--version"}
    assert filed(w) == 0 and w.watch() is None


def test_no_revert_section_is_the_same_as_off(mk: Make, tmp_path: Path) -> None:
    w = mk()
    w.config_path.write_text("hosts:\n  - github.com\njobs:\n  use_jobsctl: false\n")
    w.poll()
    assert filed(w) == 0 and w.watch() is None


def test_no_start_runs_no_step(mk: Make) -> None:
    w = mk()
    doc = w.poll("--no-start")
    assert (doc["revert_checked"], doc["revert_filed"]) == (0, 0)
    assert filed(w) == 0 and w.watch() is None
    assert [c for c in w.forge_calls() if c.extra.get("command") in ("diff", "compare")] == []


def test_poll_repo_limits_the_step(mk: Make) -> None:
    w = mk()
    assert w.poll("--repo", "github.com/other/thing")["revert_checked"] == 0
    assert filed(w) == 0 and w.watch() is None
    assert w.poll("--repo", REPO)["revert_filed"] == 1


# --- one test per evidence rule -----------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({"r_title": f'Revert "{"Something else"}"'}, id="wrong title"),
        pytest.param({"r_title": f"Revert {'Add the widget parser'}"}, id="no quotes"),
        pytest.param({"r_title": 'revert "Add the widget parser"'}, id="case"),
        pytest.param({"r_title": 'Revert "Add the widget parser" '}, id="trailing space"),
        pytest.param({"r_over": {"repo_id": "R_other"}}, id="other repo id"),
        pytest.param(
            {"r_over": {"base": {"ref": "release", "sha": "a" * 40, "is_default": False}}},
            id="other base",
        ),
        pytest.param({"r_ago": 4 * DAY}, id="merged before P"),
        pytest.param({"r_ago": 3 * DAY}, id="merged at the same instant"),
        pytest.param({"p_ago": 40 * DAY, "r_ago": 20 * DAY}, id="outside the window"),
        pytest.param({"compare": "behind"}, id="compare behind"),
        pytest.param({"compare": "diverged"}, id="compare diverged"),
        pytest.param({"compare": "identical"}, id="compare identical"),
        pytest.param({"compare": "unavailable"}, id="compare unavailable"),
        pytest.param({"compare": None}, id="compare unknown"),
        pytest.param({"r_diff": P_DIFF}, id="not the inverse"),
        pytest.param({"r_diff": R_DIFF + "surprise\n"}, id="unparsable diff"),
        pytest.param({"r_diff": ""}, id="empty diff"),
        pytest.param({"p_diff": ""}, id="empty original diff"),
    ],
)
def test_one_failing_evidence_rule_files_nothing(mk: Make, kw: dict[str, Any]) -> None:
    w = mk(**kw)
    doc = w.poll()
    assert doc["revert_filed"] == 0 and filed(w) == 0
    row = w.watch()
    assert row is not None and row["state"] in ("watching", "expired")
    assert w.events("gate_outcome") == []


def test_a_title_alone_proves_nothing(mk: Make) -> None:
    w = mk(r_diff="diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
    w.poll()
    assert filed(w) == 0
    assert [c for c in w.forge_calls() if c.extra.get("command") == "diff"]


def test_a_too_large_diff_is_no_evidence_and_a_warning(mk: Make) -> None:
    refused = ff.fault(command="diff", pr=R_PR, error=ff.error("refused", reason="too_large"))
    w = mk(faults=(refused,))
    w.poll()
    assert filed(w) == 0
    warns = [e for e in w.events("warning") if e["code"] == "revert_check_failed"]
    assert len(warns) == 1 and warns[0]["key"] == "refused" and warns[0]["pr"] == P_PR
    row = w.watch()
    assert row is not None and row["state"] == "watching" and row["last_error"] == "refused"


@pytest.mark.parametrize("fault_cmd", ["show", "prs", "compare", "diff"])
def test_a_failed_read_files_nothing_and_retries_later(mk: Make, fault_cmd: str) -> None:
    # the poll's own discovery is the first prs call; the merged listing is the second
    nth = 2 if fault_cmd == "prs" else None
    broken = ff.fault(command=fault_cmd, nth=nth, error=ff.error("upstream_error"))
    if fault_cmd == "show":
        broken = ff.fault(command="show", pr=P_PR, error=ff.error("upstream_error"))
    w = mk(faults=(broken,))
    w.poll()
    assert filed(w) == 0
    row = w.watch()
    assert row is not None and row["state"] == "watching" and row["last_error"] is not None
    assert row["next_check_at"] is not None
    # the host recovers: the next check (past the interval) files
    w.set_world(faults=[])
    w.detect(epoch=lambda: w.now + 7 * 3600)
    assert filed(w) == 1


@pytest.mark.parametrize(
    "raw",
    [{"stdout": "not json", "exit": 0}, {"stdout": "[]", "exit": 0}, {"stdout": "{}", "exit": 0}],
)
@pytest.mark.parametrize("cmd", ["show", "prs", "compare", "diff"])
def test_off_contract_answers_file_nothing(mk: Make, cmd: str, raw: dict[str, Any]) -> None:
    w = mk(faults=(ff.fault(command=cmd, nth=2 if cmd == "prs" else None, raw=raw),))
    w.poll()
    assert filed(w) == 0


def test_a_diff_taken_at_another_head_is_no_evidence(mk: Make) -> None:
    w = mk(p_diff={"diff": P_DIFF, "head_sha": "9" * 40})  # type: ignore[arg-type]
    w.poll()
    assert filed(w) == 0
    warns = w.events("warning")
    assert warns and warns[0]["key"] == "lower_contract_mismatch"


def test_a_compare_that_does_not_repeat_the_shas_is_no_evidence(mk: Make) -> None:
    raw = {"stdout": json.dumps({"pr": R_PR, "from_sha": "a" * 40, "to_sha": "b" * 40,
                                 "status": "ahead"}), "exit": 0}  # fmt: skip
    w = mk(faults=(ff.fault(command="compare", raw=raw),))
    w.poll()
    assert filed(w) == 0


def test_a_compare_answer_with_a_diff_key_is_a_contract_break(mk: Make) -> None:
    w = mk()
    w.set_world(
        compares=[{"from": "2" * 40, "to": "4" * 40, "status": "ahead", "diff": "x"}],
        faults=[
            ff.fault(
                command="compare",
                raw={
                    "stdout": json.dumps(
                        {
                            "pr": R_PR,
                            "from_sha": "2" * 40,
                            "to_sha": "4" * 40,
                            "status": "ahead",
                            "diff": "x",
                        }
                    ),
                    "exit": 0,
                },
            )  # fmt: skip
        ],
    )
    w.poll()
    assert filed(w) == 0


def test_a_revert_of_the_revert_is_a_reland_and_files_nothing(mk: Make) -> None:
    again = ff.snapshot(
        R2_PR, state="merged", title='Revert "Revert "Add the widget parser""',
        updated_at=stamp(__import__("time").time() - DAY), head_sha=R2_HEAD,
        merge_commit_sha=R2_MERGE,
    )  # fmt: skip
    w = mk(extra_prs=(again,))
    w.poll()
    assert filed(w) == 0
    row = w.watch()
    assert row is not None and row["state"] == "watching"


def test_a_revert_pr_that_is_not_merged_is_not_listed_or_used(mk: Make) -> None:
    w = mk(r_over={"state": "open"})
    w.poll()
    assert filed(w) == 0


def test_the_revert_inside_the_settle_time_is_found_and_filed_after_it(mk: Make) -> None:
    w = mk(revert_cfg="enabled: true\n  settle: 2d\n", r_ago=DAY)
    w.poll()
    assert filed(w) == 0
    row = w.watch()
    assert row is not None and row["state"] == "found" and row["revert_pr"] == R_PR
    assert row["next_check_at"] is not None
    states = [(e["from"], e["to"], e["reason"]) for e in w.events("revert_watch")]
    assert states == [(None, "watching", "merged"), ("watching", "found", "revert_found")]
    w.detect(epoch=lambda: w.now + 1.5 * DAY)  # settled now
    assert filed(w) == 1
    row = w.watch()
    assert row is not None and row["state"] == "filed"


def test_a_found_row_whose_evidence_is_gone_goes_back_to_watching(mk: Make) -> None:
    w = mk(revert_cfg="enabled: true\n  settle: 2d\n", r_ago=DAY)
    w.poll()
    assert (w.watch() or {}).get("state") == "found"
    w.set_world(compares=[{"from": "2" * 40, "to": "4" * 40, "status": "diverged"}])
    w.detect(epoch=lambda: w.now + 1.5 * DAY)
    row = w.watch()
    assert row is not None and row["state"] == "watching" and row["revert_pr"] is None
    assert filed(w) == 0
    assert w.events("revert_watch")[-1]["reason"] == "revert_gone"


def test_a_cut_listing_still_finds_a_listed_candidate_but_files_nothing(mk: Make) -> None:
    w = mk()
    scenario = json.loads((w.forge.state_dir / "scenario.json").read_text())
    scenario["hosts"]["github.com"]["complete"] = False
    w.forge.set_scenario(scenario)
    w.poll()
    assert filed(w) == 0
    row = w.watch()
    assert row is not None and row["state"] == "found" and row["revert_pr"] == R_PR
    assert row["last_error"] == "listing_incomplete"
    scenario["hosts"]["github.com"]["complete"] = True
    w.forge.set_scenario(scenario)
    w.detect(epoch=lambda: w.now + 7 * 3600)
    assert filed(w) == 1


def test_a_listing_that_reports_an_error_decides_nothing(mk: Make) -> None:
    w = mk(faults=(ff.fault(command="prs", nth=2, error=ff.error("upstream_error")),))
    w.poll()
    assert filed(w) == 0


def test_the_listing_is_read_once_per_repo_per_cycle(mk: Make) -> None:
    w = mk()
    other_merge = "7" * 40
    p2 = ff.snapshot(
        f"{REPO}#21", state="merged", title="Another change",
        updated_at=stamp(w.now - 3 * DAY), head_sha="8" * 40, merge_commit_sha=other_merge,
    )  # fmt: skip
    w.set_world(prs=[w.p, w.r, p2])
    w.seed_round(gate_record(decision_id="gd-aaaaaaaaaaac"), n=2, pr=f"{REPO}#21",
                 pr_id=p2["pr_id"], round_head="8" * 40, anchor_head="8" * 40)  # fmt: skip
    w.poll()
    listings = [c for c in w.forge_calls("prs") if "--state" in c.argv and "merged" in c.argv]
    assert len(listings) == 1
    assert "--updated-since" in listings[0].argv and "--limit" in listings[0].argv


# --- which decisions get the outcome --------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({"gate_slot": "post_gate"}, id="post gate"),
        pytest.param({"gate": gate_record(decision="deny")}, id="deny"),
        pytest.param({"gate": gate_record(decision="escalate")}, id="escalate"),
        pytest.param({"gate": gate_record(state="off", decision=None, enforced=False)}, id="off"),
        pytest.param(
            {"gate": gate_record(state="not_applicable", enforced=False)}, id="not applicable"
        ),
        pytest.param({"gate": gate_record(error="gate_error", state=None)}, id="gate error"),
        pytest.param({"gate": gate_record(warnings=["definition_changed"])}, id="warning"),
        pytest.param({"gate": gate_record(decision_id=None)}, id="no decision id"),
        pytest.param({"gate": gate_record(decision_id="gd-x; rm -rf")}, id="odd decision id"),
        pytest.param({"round_head": "9" * 40}, id="round gated at another head"),
        pytest.param({"anchor_head": "9" * 40}, id="revision anchored at another head"),
        pytest.param({"reanchored": 1}, id="re-anchored round"),
    ],
)
def test_the_exclusions_file_nothing_and_cost_no_evidence_reads(
    mk: Make, kw: dict[str, Any]
) -> None:
    w = mk(**kw)
    w.poll()
    assert filed(w) == 0 and w.events("gate_outcome") == []
    assert [c for c in w.forge_calls() if c.extra.get("command") in ("diff", "compare")] == []
    row = w.watch()
    assert row is None or row["state"] == "ineligible"


def test_a_head_that_is_not_the_merged_head_is_ineligible_for_good(mk: Make) -> None:
    w = mk(round_head="9" * 40)
    w.poll()
    row = w.watch()
    assert row is not None and (row["state"], row["reason"]) == ("ineligible", "no_decision")
    before = len(w.forge_calls())
    w.poll()
    assert [c for c in w.forge_calls()[before:] if c.extra.get("command") == "show"] == []


def test_a_shadow_allow_is_filed(mk: Make) -> None:
    w = mk(gate=gate_record(state="shadow", enforced=False))
    w.poll()
    assert filed(w) == 1


def test_a_human_agree_already_filed_does_not_stop_the_filing(mk: Make) -> None:
    w = mk(gate=gate_record(outcome="agree"))
    w.poll()
    assert filed(w) == 1


def test_two_rounds_of_one_pr_at_the_merged_head_are_each_filed_once(mk: Make) -> None:
    w = mk()
    w.seed_round(gate_record(decision_id="gd-aaaaaaaaaaac"), n=2, reviewer="github.com/9001")
    # the fake gatectl must know the second decision
    from review_watch import gateway

    got = gateway.gatectl(
        ["gatectl"],
        ["check", POLICY, "--repo", REPO, "--input", "-", "--timeout", "10", "--json"],
        gate_timeout=10, stdin=json.dumps({"repo": REPO}),
    )  # fmt: skip
    assert json.loads(got.stdout)["decision_id"] == "gd-aaaaaaaaaaac"
    w.poll()
    assert sorted(c.extra["decision_id"] for c in w.outcome_calls()) == [
        DECISION,
        "gd-aaaaaaaaaaac",
    ]
    w.poll()
    assert filed(w) == 2


def test_an_unrelated_pr_with_a_title_that_matches_is_not_a_revert_of_this_one(mk: Make) -> None:
    w = mk()
    twin = ff.snapshot(
        f"{REPO}#30", state="merged", title=w.p["title"], updated_at=stamp(w.now - 3 * DAY),
        head_sha="a" * 40, merge_commit_sha="b" * 40,
    )  # fmt: skip
    w.set_world(prs=[w.p, w.r, twin])
    w.poll()
    assert filed(w) == 1  # R reverts P; the twin is only another PR with the same title


# --- gatectl: missing, exit 10, lost answers, off-contract answers ----------------------------


def test_a_missing_gatectl_files_nothing_spends_nothing_and_costs_no_reads_for_found_rows(
    mk: Make, fake_tools: Toolbox
) -> None:
    w = mk(revert_cfg="enabled: true\n  settle: 2d\n", r_ago=DAY)
    w.poll()  # found (not settled): no gatectl needed yet
    assert (w.watch() or {}).get("state") == "found"
    fake_tools.remove("gatectl")
    before = len(w.forge_calls())
    w.detect(epoch=lambda: w.now + 1.5 * DAY)
    assert len(w.forge_calls()) == before  # a found row is not re-verified without gatectl
    row = w.watch()
    assert row is not None and row["state"] == "found" and row["checks"] == 1
    assert "revert_outcome" not in w.record()


def test_a_missing_gatectl_leaves_a_watching_row_found_and_unfiled(
    mk: Make, fake_tools: Toolbox
) -> None:
    w = mk()
    fake_tools.remove("gatectl")
    w.poll()
    row = w.watch()
    assert row is not None and row["state"] == "found" and row["last_error"] == "tool_missing"
    assert "revert_outcome" not in w.record()
    fake_tools.install("gatectl", fg.FAKE_SCRIPT, fg.world({POLICY: fg.policy()}))
    w.detect(epoch=lambda: w.now + 7 * 3600)  # gatectl is back: the next check files
    assert w.record()["revert_outcome"]["state"] == "filed" and filed(w) == 1


def test_gatectl_exit_10_is_final(mk: Make) -> None:
    w = mk(gatectl_faults=(fg.fault(command="outcome", error={"code": "not_found",
                                                               "message": "gone"}),))  # fmt: skip
    w.poll()
    assert w.record()["revert_outcome"]["state"] == "not_found"
    assert filed(w) == 1
    w.detect(epoch=lambda: w.now + 7 * 3600)
    w.detect(epoch=lambda: w.now + 14 * 3600)
    assert filed(w) == 1
    row = w.watch()
    assert row is not None and row["state"] == "filed"


def test_a_lost_answer_is_called_again_at_most_three_times_in_all(mk: Make) -> None:
    lost = fg.fault(command="outcome", raw={"stdout": "", "exit": 1})
    w = mk(gatectl_faults=(lost,))
    for n in range(1, 6):
        w.detect(epoch=lambda n=n: w.now + n * 7 * 3600)
    assert filed(w) == 3
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("failed", 3)
    row = w.watch()
    assert row is not None and row["state"] == "filed"


def test_a_lost_answer_then_a_good_one_is_two_calls_and_filed(mk: Make) -> None:
    lost = fg.fault(command="outcome", nth=1, raw={"stdout": "", "exit": 1})
    w = mk(gatectl_faults=(lost,))
    w.detect()
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filing", 1)
    w.detect(epoch=lambda: w.now + 7 * 3600)
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filed", 2)
    assert filed(w) == 2


@pytest.mark.parametrize(
    "answer",
    [
        {"decision_id": "gd-zzzzzzzzzzzz", "outcome": "disagree", "signal": "revert",
         "actor": "auto:review-watch", "changed": True},
        {"decision_id": DECISION, "outcome": "agree", "signal": "revert",
         "actor": "auto:review-watch", "changed": True},
        {"decision_id": DECISION, "outcome": "disagree", "signal": "human",
         "actor": "auto:review-watch", "changed": True},
        {"decision_id": DECISION, "outcome": "disagree", "signal": "revert",
         "actor": "human:me", "changed": True},
        {"decision_id": DECISION, "outcome": "disagree", "signal": "revert",
         "actor": "auto:review-watch", "changed": "yes"},
        {"decision_id": DECISION, "outcome": "disagree", "signal": "revert",
         "actor": "auto:review-watch"},
    ],
)  # fmt: skip
def test_an_off_contract_answer_is_not_a_filing(mk: Make, answer: dict[str, Any]) -> None:
    bad = fg.fault(command="outcome", raw={"stdout": json.dumps(answer), "exit": 0})
    w = mk(gatectl_faults=(bad,))
    w.detect()
    rec = w.record()["revert_outcome"]
    assert rec["state"] == "filing" and rec["changed"] is None
    (event,) = w.events("gate_outcome")
    assert event["changed"] is None and event["error"] == "lower_contract_mismatch"


def test_a_crash_after_filing_was_written_spends_the_call(mk: Make) -> None:
    w = mk()
    with_state = {"state": "filing", "attempts": 1, "revert_pr": R_PR, "changed": None,
                  "at": "2026-12-01T00:00:00.000000Z"}  # fmt: skip
    w.set_record(revert_outcome=with_state)  # the call may or may not have gone out
    w.detect()
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filed", 2)


def test_a_record_that_used_all_three_calls_is_never_called_again(mk: Make) -> None:
    spent = {"state": "filing", "attempts": 3, "revert_pr": R_PR, "changed": None,
             "at": "2026-12-01T00:00:00.000000Z"}  # fmt: skip
    w = mk(gate=gate_record(revert_outcome=spent))
    w.detect()
    assert filed(w) == 0
    assert w.record()["revert_outcome"]["state"] == "failed"


@pytest.mark.parametrize(
    "stored",
    [
        {"state": "filed", "attempts": 1, "revert_pr": R_PR, "changed": True, "at": "x"},
        {"state": "failed", "attempts": 3, "revert_pr": R_PR, "changed": None, "at": "x"},
        {"state": "not_found", "attempts": 1, "revert_pr": R_PR, "changed": None, "at": "x"},
        {"state": "weird"},
        "filed",
        {"state": "filing", "attempts": 99, "revert_pr": None, "changed": None, "at": "x"},
        {"state": "filing", "attempts": True, "revert_pr": None, "changed": None, "at": "x"},
    ],
)
def test_a_final_or_unreadable_memory_is_never_filed_again(mk: Make, stored: Any) -> None:
    w = mk(gate=gate_record(revert_outcome=stored))
    w.detect()
    assert filed(w) == 0
    assert w.record()["revert_outcome"] == stored


def test_the_audit_is_written_before_the_call_and_a_refused_audit_files_nothing(
    mk: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import audit

    def boom(*a: Any, **k: Any) -> Any:
        raise OSError("audit disk is full")

    real = audit.AuditWriter.attempt
    monkeypatch.setattr(audit.AuditWriter, "attempt", boom)
    w = mk()
    w.detect()
    assert filed(w) == 0
    assert "revert_outcome" not in w.record()  # no call was made: nothing was spent
    (event,) = w.events("gate_outcome")
    assert event["error"] == "audit_unavailable"
    for n in range(1, 5):  # the audit stays broken for more checks than there are attempts
        w.detect(epoch=lambda n=n: w.now + n * 7 * 3600)
    assert filed(w) == 0 and "revert_outcome" not in w.record()
    monkeypatch.setattr(audit.AuditWriter, "attempt", real)
    w.detect(epoch=lambda: w.now + 40 * 3600)
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filed", 1)


def test_two_pollers_cannot_file_the_same_decision_twice(mk: Make) -> None:
    w = mk()
    first = w.record()
    assert "revert_outcome" not in first
    # a rival writer got there first: the compare-and-set on the record loses
    from review_watch import outcomes
    from review_watch.store import Store

    rival = {"state": "filing", "attempts": 1, "revert_pr": R_PR, "changed": None, "at": "t"}
    with Store.open() as store:
        assert outcomes.set_revert_outcome(store, w.round, DECISION, None, rival)
        assert not outcomes.set_revert_outcome(store, w.round, DECISION, None, rival)
        assert not outcomes.set_revert_outcome(store, w.round, "gd-zzzzzzzzzzzz", rival, rival)


# --- time: expiry, ineligible, the interval ------------------------------------------------------


def test_the_window_passing_with_no_revert_expires_the_watch(mk: Make) -> None:
    w = mk(r_title="Revert something else")
    w.poll()
    row = w.watch()
    assert row is not None and row["state"] == "watching"
    w.detect(epoch=lambda: w.now + 20 * DAY)
    row = w.watch()
    assert row is not None and row["state"] == "expired" and row["next_check_at"] is None
    before = len(w.forge_calls())
    w.detect(epoch=lambda: w.now + 30 * DAY)
    assert len(w.forge_calls()) == before  # an expired row is never checked again
    assert w.events("revert_watch")[-1]["reason"] == "expired"


def test_a_pr_merged_longer_ago_than_the_window_is_expired_at_its_first_check(mk: Make) -> None:
    w = mk(p_ago=30 * DAY, r_ago=29 * DAY)
    w.seed_round(gate_record(decision_id="gd-aaaaaaaaaaac"), n=2, pr=P_PR, reviewer="github.com/1",
                 updated=w.now - 5 * DAY)  # fmt: skip
    w.detect()
    row = w.watch()
    # the first item's last change is old (3 days), the PR merged 30 days ago: expired, no search
    assert row is not None and row["state"] == "expired"
    assert [c for c in w.forge_calls() if c.extra.get("command") in ("diff", "compare")] == []


def test_a_closed_unmerged_pr_is_ineligible_and_read_again_after_a_merge(mk: Make) -> None:
    w = mk()
    w.replace_pr(P_PR, state="closed", merged_at=None, merged_head_sha=None, merge_commit_sha=None)
    w.poll()
    row = w.watch()
    assert row is not None and (row["state"], row["reason"]) == ("ineligible", "not_merged")
    assert filed(w) == 0
    shows = len([c for c in w.forge_calls("show") if c.extra.get("pr") == P_PR])
    w.poll()
    assert (
        len([c for c in w.forge_calls("show") if c.extra.get("pr") == P_PR]) == shows
    )  # not read again
    # the PR is reopened and merged: an item of it changes later than the row
    w.replace_pr(
        P_PR, state="merged", merged_at=stamp(w.now - 3 * DAY), merged_head_sha="1" * 40,
        merge_commit_sha="2" * 40,
    )  # fmt: skip
    from review_watch.store import Store

    with Store.open() as store:
        store.conn.execute("UPDATE items SET updated_at = ? WHERE id = ?",
                           ("2999-01-01T00:00:00.000000Z", w.item))  # fmt: skip
    w.detect(epoch=lambda: w.now + 7 * 3600)
    assert filed(w) == 1


def test_the_interval_spaces_the_checks_of_one_pr(mk: Make) -> None:
    w = mk(r_title="Revert something else")
    w.detect()
    first = len(w.forge_calls("show"))
    w.detect(epoch=lambda: w.now + 3600)  # inside the 6 h interval
    assert len(w.forge_calls("show")) == first
    w.detect(epoch=lambda: w.now + 7 * 3600)
    assert len(w.forge_calls("show")) > first


def test_a_watch_is_not_started_for_an_item_that_closed_before_the_window(mk: Make) -> None:
    w = mk(seed=False)
    w.seed_round(gate_record(), updated=w.now - 40 * DAY)
    w.detect()
    assert w.watch() is None
    assert w.forge_calls("show") == []


def test_an_open_item_is_not_watched(mk: Make) -> None:
    w = mk(item_state="open")
    w.detect()
    assert w.watch() is None


# --- budget, deadline, pauses, cancellation -----------------------------------------------------


def _many(w: RevertWorld, count: int) -> None:
    for n in range(count):
        number = 40 + n
        pr = f"{REPO}#{number}"
        doc = ff.snapshot(
            pr, state="merged", title=f"Change {number}", updated_at=stamp(w.now - 3 * DAY),
            head_sha=f"{n + 1:040x}", merge_commit_sha=f"{n + 100:040x}",
        )  # fmt: skip
        w.set_world(
            prs=json.loads((w.forge.state_dir / "scenario.json").read_text())["prs"] + [doc]
        )
        w.seed_round(gate_record(decision_id="gd-aaaaaaaaaaac"), n=10 + n, pr=pr,
                     pr_id=doc["pr_id"], round_head=doc["head"]["sha"],
                     anchor_head=doc["head"]["sha"], reviewer=f"github.com/{n + 50}")  # fmt: skip


def test_max_checks_bounds_the_prs_checked_per_cycle(mk: Make) -> None:
    w = mk(revert_cfg='enabled: true\n  settle: "0"\n  max_checks: 2\n')
    _many(w, 4)  # five watched PRs in all
    doc = w.poll()
    assert doc["revert_checked"] == 2
    assert len(w.forge_calls("show")) == 2
    second = w.poll()
    assert second["revert_checked"] == 2  # the next two (the first two wait out the interval)
    assert second["revert_checked"] + doc["revert_checked"] == len(w.forge_calls("show"))


def test_the_deadline_stops_new_checks_and_files_nothing_after_it(mk: Make) -> None:
    w = mk()
    health = CycleHealth(deadline=0.0, clock=lambda: 1.0)  # already expired
    det = w.detect(health=health)
    assert det.report.checked == 0 and det.report.deferred
    assert filed(w) == 0 and w.forge_calls("show") == []


def test_a_deadline_that_passes_before_filing_files_nothing(mk: Make) -> None:
    w = mk()
    health = CycleHealth(deadline=10.0, clock=lambda: 0.0)
    real = health.expired
    # the clock runs out once the evidence (the diffs) has been read, before the first call
    health.expired = lambda: real() or bool(w.forge_calls("diff"))  # type: ignore[method-assign]
    det = w.detect(health=health)
    assert det.report.deferred and det.report.filed == 0
    assert filed(w) == 0
    assert len(w.forge_calls("diff")) == 2  # the evidence was read, and then nothing was filed
    row = w.watch()
    assert row is not None and row["state"] == "found"
    assert "revert_outcome" not in w.record()
    w.detect(epoch=lambda: w.now + 7 * 3600)  # the next cycle files
    assert filed(w) == 1


def test_a_rate_limited_answer_pauses_the_host_and_ends_the_step(mk: Make) -> None:
    first = f"{REPO}#40"  # the step takes its PRs in order of their reference
    limited = ff.fault(command="show", pr=first, error=ff.error("rate_limited", retry_after=120))
    w = mk(faults=(limited,))
    _many(w, 2)
    health = CycleHealth()
    det = w.detect(health=health)
    assert health.blocked_code("github.com") == "rate_limited"
    assert det.report.checked == 1 and filed(w) == 0
    assert [c for c in w.forge_calls("show") if c.extra.get("pr") != first] == []


def test_a_rate_limit_in_the_poll_cycle_is_stored_as_a_pause(mk: Make) -> None:
    limited = ff.fault(command="show", pr=P_PR, error=ff.error("rate_limited", retry_after=120))
    w = mk(faults=(limited,))
    w.poll()
    from review_watch import pollstate
    from review_watch.store import Store

    with Store.open() as store:
        pauses = pollstate.get_json(store.conn, pollstate.META_PAUSE)
    assert isinstance(pauses, dict) and set(pauses) == {"github.com"}


def test_a_paused_host_is_not_asked(mk: Make) -> None:
    w = mk()
    health = CycleHealth()
    health.note_failure("github.com", "rate_limited", 60.0)
    det = w.detect(health=health)
    assert det.report.checked == 0 and w.forge_calls("show") == []


def test_a_cancelled_step_raises_the_lost_lease(mk: Make) -> None:
    w = mk()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CliError):
        w.detect(cancel=cancel)
    assert filed(w) == 0


# --- hostile text, privacy, argv ---------------------------------------------------------------


def _marked_world(mk: Make, fake_tools: Toolbox, kind: str) -> RevertWorld:
    """A world whose title, file paths, base ref and head refs all hold MARKER, run into the
    path ``kind`` (a success, or one of the ways a check ends without one)."""
    title = f"Add {MARKER} parser"
    base = {**ff.snapshot(P_PR)["base"], "ref": f"release/{MARKER}"}
    head = ff.snapshot(P_PR)["head"]
    marked = f"src/{MARKER}/widget.py"
    p_diff = P_DIFF.replace("src/widget.py", marked)
    r_diff = R_DIFF.replace("src/widget.py", marked)
    kw: dict[str, Any] = {
        "title": title, "p_diff": p_diff, "r_diff": r_diff,
        "p_over": {"base": base, "head": {**head, "sha": "1" * 40, "ref": f"feat/{MARKER}"}},
        "r_over": {"base": base, "head": {**head, "sha": R_HEAD, "ref": f"revert/{MARKER}"}},
    }  # fmt: skip
    if kind == "diff_unparsed":
        kw["r_diff"] = r_diff + "surprise\n"
    elif kind == "refused":
        kw["faults"] = (
            ff.fault(command="diff", pr=R_PR, error=ff.error("refused", reason="too_large")),
        )
    elif kind == "last_error":
        kw["gatectl_faults"] = (fg.fault(command="outcome", raw={"stdout": "", "exit": 1}),)
    w = mk(**kw)
    if kind == "listing_incomplete":
        scenario = json.loads((w.forge.state_dir / "scenario.json").read_text())
        scenario["hosts"]["github.com"]["complete"] = False
        w.forge.set_scenario(scenario)
    if kind == "tool_missing":
        fake_tools.remove("gatectl")
    return w


@pytest.mark.parametrize(
    "kind",
    ["success", "diff_unparsed", "refused", "listing_incomplete", "tool_missing", "last_error"],
)
def test_no_title_ref_path_or_diff_line_is_stored_logged_or_passed_on(
    mk: Make, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    w = _marked_world(mk, fake_tools, kind)
    w.poll()
    assert filed(w) == (1 if kind in ("success", "last_error") else 0)
    haystacks: list[bytes] = []
    for path in w.state_files():
        haystacks.append(path.read_bytes())
    out = capsys.readouterr()
    haystacks += [out.out.encode(), out.err.encode()]
    for tool in (w.forge, w.gatectl):
        for call in tool.calls:
            haystacks.append(json.dumps(list(call.argv)).encode())
            haystacks.append((call.stdin or "").encode())
            haystacks.append(json.dumps(dict(call.env)).encode())
    for record in w.audit():
        haystacks.append(json.dumps(record).encode())
    for blob in haystacks:
        assert MARKER.encode() not in blob


@pytest.mark.parametrize(
    "title",
    ["Add ‮ the parser", "Add\nthe parser", "x" * 3000, "'; rm -rf / #", "ü" * 10, "\u0000"],
)
def test_a_hostile_title_is_only_compared(mk: Make, title: str) -> None:
    w = mk(title=title)
    w.poll()
    assert filed(w) == 1  # the titles match exactly and the evidence holds: one filing, no error
    for call in w.gatectl.calls:
        assert all(title not in a for a in call.argv if len(title) > 3)


def test_the_forgectl_argv_holds_only_checked_values(mk: Make) -> None:
    w = mk()
    w.poll()
    for call in w.forge.calls:
        command = call.extra.get("command")
        if command == "compare":
            assert "--no-diff" in call.argv
            assert call.argv.count("--from") == 1 and call.argv.count("--to") == 1
        for arg in call.argv[1:]:
            assert not arg.startswith("-") or arg in {
                "--version",
                "--json",
                "--no-diff",
                "--from",
                "--to",
                "--repo",
                "--state",
                "--limit",
                "--updated-since",
                "--host",
                "--review-requested-from",
            }


def test_hostile_listing_items_fail_the_check_and_file_nothing(mk: Make) -> None:
    w = mk()
    good = {
        "pr": R_PR, "pr_id": w.r["pr_id"], "repo": REPO, "number": 9, "url": "u",
        "title": w.r["title"], "author": {"login": "x"}, "state": "merged", "draft": False,
        "labels": [], "head": {"sha": R_HEAD, "ref": "x", "repo": REPO, "is_fork": False},
        "base": {"ref": "main"}, "created_at": "2026-10-01T00:00:00Z",
        "updated_at": stamp(w.now - DAY), "repo_id": w.r["repo_id"],
    }  # fmt: skip
    answers = [
        {"items": [good, good], "complete": True, "errors": [], "hosts_queried": ["github.com"]},
        {"items": [{**good, "state": "open"}], "complete": True, "errors": [],
         "hosts_queried": ["github.com"]},
        {"items": [{**good, "repo": "github.com/evil/repo"}], "complete": True, "errors": [],
         "hosts_queried": ["github.com"]},
        {"items": [{**good, "pr": "github.com/acme/widgets#10"}], "complete": True, "errors": [],
         "hosts_queried": ["github.com"]},
        {"items": [{**good, "title": 7}], "complete": True, "errors": [],
         "hosts_queried": ["github.com"]},
        {"items": [good], "complete": "yes", "errors": [], "hosts_queried": ["github.com"]},
        {"items": [good], "complete": True, "errors": [], "hosts_queried": ["other.com"]},
        {"items": [good], "complete": True, "errors": [
            {"host": "github.com", "code": "upstream_error", "message": "x"}],
         "hosts_queried": ["github.com"]},
    ]  # fmt: skip
    for answer in answers:
        fault = ff.fault(command="prs", nth=1, raw={"stdout": json.dumps(answer), "exit": 0})
        w.set_world(faults=[fault])
        w.detect()
        assert filed(w) == 0, answer
        # the fault is the third prs call of the whole fake: reset the call counter by a new tool
        for name in ("calls.jsonl",):
            (w.forge.state_dir / name).write_text("")
        row = w.watch()
        if row is not None and row["state"] != "watching":
            pytest.fail(f"row advanced on {answer}")


def test_the_step_never_writes_a_row_for_a_pr_outside_a_configured_host(mk: Make) -> None:
    w = mk(seed=False)
    w.seed_round(gate_record(), pr="gitlab.com/acme/widgets#7")
    w.detect()
    assert w.forge_calls("show") == []


def test_a_damaged_watch_row_is_treated_as_absent_and_overwritten(mk: Make) -> None:
    w = mk()
    w.detect()  # a clean row exists
    from review_watch.store import Store

    with Store.open() as store:
        store.conn.execute("PRAGMA ignore_check_constraints = ON")
        store.conn.execute(
            "UPDATE revert_watches SET state = 'bogus', next_check_at = NULL, reason = NULL,"
            " merged_head_sha = 'zz'"
        )
        store.conn.execute("PRAGMA ignore_check_constraints = OFF")
    w.detect(epoch=lambda: w.now + 100)
    row = w.watch()
    assert row is not None and row["state"] in ("filed", "found", "watching")
    assert row["merged_head_sha"] == "1" * 40


def test_the_poll_report_and_a_store_failure_do_not_look_like_a_failed_cycle(
    mk: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = mk(
        r_title="Revert something else",
        faults=(ff.fault(command="diff", error=ff.error("upstream_error")),),
    )
    doc = w.poll()
    assert doc["errors"] == []  # a forgectl failure is a warning event, never errors[]


def test_a_store_failure_in_the_step_is_an_error_entry_of_the_cycle(
    mk: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch.store import StoreError

    def boom(self: Any, *a: Any, **k: Any) -> Any:
        raise StoreError("disk")

    monkeypatch.setattr(revert.Detector, "run", boom)
    w = mk()
    doc = w.poll()
    assert [e["code"] for e in doc["errors"]] == ["store_error"]
    assert doc["revert_filed"] == 0


def test_the_events_validate_against_the_log_schema(mk: Make) -> None:
    w = mk(
        r_title="Revert something else",
        faults=(ff.fault(command="diff", error=ff.error("upstream_error")),),
    )
    w.poll()
    from review_watch.log import read_log
    from review_watch.store import state_dir

    records = read_log(state_dir()).records
    assert any(r.get("event") == "revert_watch" for r in records)
    for record in records:
        assert_valid(record, "log")


# --- review findings: structure of the inverse, damaged records, hostile times --------------------

_BLANK_P = (
    "diff --git a/src/widget.py b/src/widget.py\n--- a/src/widget.py\n+++ b/src/widget.py\n"
    "@@ -4,2 +4,3 @@\n import os\n+\n tail\n"
)
_BLANK_R_ELSEWHERE = (
    "diff --git a/src/widget.py b/src/widget.py\n--- a/src/widget.py\n+++ b/src/widget.py\n"
    "@@ -88,3 +88,2 @@\n other\n-\n elsewhere\n"
)
_BLANK_R_SAME_PLACE = _BLANK_R_ELSEWHERE.replace(" other\n", " import os\n").replace(
    " elsewhere\n", " tail\n"
)


def test_a_blank_line_removed_in_another_place_is_not_a_revert(mk: Make) -> None:
    w = mk(p_diff=_BLANK_P, r_diff=_BLANK_R_ELSEWHERE)
    w.poll()
    assert filed(w) == 0
    assert [c for c in w.forge_calls("diff") if c.extra.get("pr") == R_PR]  # it was compared


def test_the_blank_line_removed_in_the_same_place_is_a_revert(mk: Make) -> None:
    w = mk(p_diff=_BLANK_P, r_diff=_BLANK_R_SAME_PLACE)
    w.poll()
    assert filed(w) == 1


_BAD_RECORDS: list[Any] = [
    {"state": []}, {"state": {}}, {"state": 5}, {"state": ["filed"]}, {}, ["filed"], 5, "x", [],
    {"state": "filing", "attempts": [], "revert_pr": None, "changed": None, "at": "x"},
]  # fmt: skip


@pytest.mark.parametrize("stored", _BAD_RECORDS)
def test_a_damaged_revert_outcome_of_any_type_is_final_and_never_fatal(
    mk: Make, stored: Any
) -> None:
    w = mk(gate=gate_record(revert_outcome=stored))
    _many(w, 1)  # another PR in the same cycle
    doc = w.poll()
    assert doc["errors"] == []
    assert filed(w) == 0
    assert w.record()["revert_outcome"] == stored
    shown = {c.extra.get("pr") for c in w.forge_calls("show")}
    assert f"{REPO}#40" in shown  # the other PR was processed too


# the arithmetic of a hostile time overflows: both ends of the calendar
_EXTREMES = ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"]


@pytest.mark.parametrize("hostile", _EXTREMES)
@pytest.mark.parametrize("which", ["p_merged_at", "r_merged_at", "r_listed_updated_at"])
def test_a_hostile_timestamp_is_an_unreadable_pr_never_an_error(
    mk: Make, hostile: str, which: str
) -> None:
    w = mk()
    pr, field = {
        "p_merged_at": (P_PR, "merged_at"),
        "r_merged_at": (R_PR, "merged_at"),
        "r_listed_updated_at": (R_PR, "updated_at"),
    }[which]  # fmt: skip
    w.replace_pr(pr, **{field: hostile})
    doc = w.poll()
    assert doc["errors"] == [] and filed(w) == 0
    warns = [e for e in w.events("warning") if e["code"] == "revert_check_failed"]
    if (which, hostile) == ("r_listed_updated_at", _EXTREMES[0]):
        assert warns == []  # the fake host does not list a PR from the year 1 at all
    else:
        assert [e["key"] for e in warns] == ["lower_contract_mismatch"]
    row = w.watch()
    assert row is not None and row["next_check_at"] is not None


@pytest.mark.parametrize("hostile", _EXTREMES)
def test_a_pr_with_a_hostile_time_does_not_starve_the_next_one(mk: Make, hostile: str) -> None:
    w = mk(revert_cfg='enabled: true\n  settle: "0"\n  max_checks: 1\n')
    w.replace_pr(P_PR, merged_at=hostile)
    other = ff.snapshot(
        f"{REPO}#80", state="merged", title="Another change", updated_at=stamp(w.now - 3 * DAY),
        head_sha="8" * 40, merge_commit_sha="7" * 40,
    )  # fmt: skip
    scenario = json.loads((w.forge.state_dir / "scenario.json").read_text())
    w.set_world(prs=[*scenario["prs"], other])
    w.seed_round(gate_record(decision_id="gd-aaaaaaaaaaac"), n=2, pr=f"{REPO}#80",
                 pr_id=other["pr_id"], round_head="8" * 40, anchor_head="8" * 40,
                 reviewer="github.com/9001")  # fmt: skip
    first = w.poll()
    assert first["errors"] == [] and first["revert_checked"] == 1
    second = w.poll()
    assert second["errors"] == [] and second["revert_checked"] == 1
    shown = {c.extra.get("pr") for c in w.forge_calls("show")}
    assert {P_PR, f"{REPO}#80"} <= shown


def test_an_unexpected_failure_for_one_pr_is_a_bounded_warning_and_the_others_go_on(
    mk: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = mk()
    _many(w, 1)
    real = revert.Detector._settle

    def settle(self: revert.Detector, target: Any, got: Any) -> Any:
        if target.pr == P_PR:
            raise RuntimeError(f"secret text {MARKER}")
        return real(self, target, got)

    monkeypatch.setattr(revert.Detector, "_settle", settle)
    doc = w.poll()
    assert doc["errors"] == [] and filed(w) == 0
    warns = [e for e in w.events("warning") if e["code"] == "revert_check_failed"]
    assert [(e["key"], e["pr"]) for e in warns] == [("internal", P_PR)]
    assert MARKER not in json.dumps(warns)
    row = w.watch()
    assert row is not None and row["last_error"] == "internal" and row["next_check_at"]
    assert w.watch(ff.snapshot(f"{REPO}#40")["pr_id"]) is not None  # the other PR was settled


# --- review findings: spending an attempt only when a call was made -----------------------------


def _three_more_checks(w: RevertWorld) -> None:
    for n in range(1, 5):
        w.detect(epoch=lambda n=n: w.now + n * 7 * 3600)


def test_a_refused_gateway_call_spends_nothing(mk: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    from review_watch import gateway

    real = gateway.gatectl

    def refuse(*a: Any, **k: Any) -> Any:
        raise gateway.GatewayRefusal("refused: test")

    w = mk()
    monkeypatch.setattr(gateway, "gatectl", refuse)
    w.detect()
    _three_more_checks(w)
    assert filed(w) == 0 and "revert_outcome" not in w.record()
    assert [e["key"] for e in w.events("warning")].count("refused") >= 1
    monkeypatch.setattr(gateway, "gatectl", real)
    w.detect(epoch=lambda: w.now + 40 * 3600)
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filed", 1)


def test_a_gatectl_that_vanished_after_the_lookup_spends_nothing(
    mk: Make, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = mk()
    fake_tools.remove("gatectl")
    monkeypatch.setattr(revert, "gatectl_found", lambda cmd: True)
    w.detect()
    _three_more_checks(w)
    assert "revert_outcome" not in w.record()
    row = w.watch()
    assert row is not None and row["state"] == "found"
    fake_tools.install("gatectl", fg.FAKE_SCRIPT, fg.world({POLICY: fg.policy()}))
    w.detect(epoch=lambda: w.now + 40 * 3600)
    assert w.record()["revert_outcome"]["state"] == "filed" and filed(w) == 1


def test_a_restored_attempt_keeps_the_count_of_earlier_started_calls(
    mk: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import gateway

    lost = fg.fault(command="outcome", nth=1, raw={"stdout": "", "exit": 1})
    w = mk(gatectl_faults=(lost,))
    w.detect()  # one started call whose answer was lost
    assert w.record()["revert_outcome"]["attempts"] == 1

    def refuse(*a: Any, **k: Any) -> Any:
        raise gateway.GatewayRefusal("refused: test")

    real = gateway.gatectl
    monkeypatch.setattr(gateway, "gatectl", refuse)
    _three_more_checks(w)
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filing", 1)
    monkeypatch.setattr(gateway, "gatectl", real)
    w.detect(epoch=lambda: w.now + 40 * 3600)
    rec = w.record()["revert_outcome"]
    assert (rec["state"], rec["attempts"]) == ("filed", 2)


# --- review findings: expiry --------------------------------------------------------------------


def _cut(w: RevertWorld, complete: bool) -> None:
    scenario = json.loads((w.forge.state_dir / "scenario.json").read_text())
    scenario["hosts"]["github.com"]["complete"] = complete
    w.forge.set_scenario(scenario)


def test_only_the_time_window_expires_a_watch_never_an_absence_in_a_cut_listing(mk: Make) -> None:
    w = mk(r_title="Revert something else")
    _cut(w, False)
    w.poll()
    row = w.watch()
    assert row is not None and row["state"] == "watching"
    w.detect(
        epoch=lambda: w.now + DAY
    )  # inside the window: the absence in a cut listing is nothing
    row = w.watch()
    assert row is not None and row["state"] == "watching"
    w.detect(epoch=lambda: w.now + 20 * DAY)  # past window plus settle, listing still cut
    row = w.watch()
    assert row is not None and row["state"] == "expired" and row["next_check_at"] is None


def test_a_found_row_that_cannot_be_filed_expires_a_window_after_it_was_found(mk: Make) -> None:
    w = mk()
    _cut(w, False)
    w.poll()
    row = w.watch()
    assert row is not None and row["state"] == "found" and row["last_error"] == "listing_incomplete"
    w.detect(epoch=lambda: w.now + 20 * DAY)  # more than a window after found_at
    row = w.watch()
    assert row is not None and row["state"] == "expired" and row["next_check_at"] is None
    reads = len(w.forge_calls())
    w.detect(epoch=lambda: w.now + 30 * DAY)
    assert len(w.forge_calls()) == reads and filed(w) == 0


# --- review findings: the documented warning keys -----------------------------------------------

_KEYS = {
    "lower_failed", "lower_contract_mismatch", "timeout", "rate_limited", "refused",
    "diff_unparsed", "listing_incomplete", "tool_missing", "audit_unavailable", "internal",
}  # fmt: skip


def test_the_warning_keys_are_documented_and_gatectl_failed_is_not(mk: Make) -> None:
    root = Path(__file__).resolve().parent.parent
    schema = (root / "schemas" / "log.json").read_text(encoding="utf-8")
    doc = (root / "docs" / "interface.md").read_text(encoding="utf-8")
    lines = [x for x in doc.splitlines() if "`revert_check_failed`" in x]
    assert lines
    for key in _KEYS:
        assert f"`{key}`" in "\n".join(lines) or key in schema, key
        assert key in schema, key
        assert any(f"`{key}`" in x for x in lines), key
    assert "gatectl_failed" not in schema and "gatectl_failed" not in doc


@pytest.mark.parametrize("kind", ["diff_unparsed", "refused", "listing_incomplete", "tool_missing"])
def test_every_emitted_warning_key_is_a_documented_one(
    mk: Make, fake_tools: Toolbox, kind: str
) -> None:
    w = _marked_world(mk, fake_tools, kind)
    w.poll()
    keys = {e["key"] for e in w.events("warning") if e["code"] == "revert_check_failed"}
    assert keys and keys <= _KEYS


def test_a_found_revert_is_filed_when_settle_is_longer_than_the_window(mk: Make) -> None:
    w = mk(
        revert_cfg="enabled: true\n  window: 1d\n  settle: 5d\n",
        p_ago=1.5 * DAY, r_ago=0.9 * DAY,
    )  # fmt: skip
    w.poll()
    row = w.watch()
    assert row is not None and row["state"] == "found"
    w.detect(epoch=lambda: w.now + 4.5 * DAY)  # past found_at + window, R settled
    assert filed(w) == 1
    row = w.watch()
    assert row is not None and row["state"] == "filed"
