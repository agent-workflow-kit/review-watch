"""The named scenarios of the fake pr-comment (``tests/fakes_pr_comment.py``) and the flows
review-watch's post recovery depends on: every row of the pr-comment result table, a post whose
answer was lost, the idempotent rerun, stale heads, the GitLab state step, signals."""

from __future__ import annotations

import json
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Result
from tests import fakes_pr_comment as fp
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid


def call(*args: str, stdin: str | bytes | None = None) -> Result:
    return gateway.pr_comment(["pr-comment"], list(args), stdin=stdin)


def doc(result: Result) -> Any:
    return json.loads(result.stdout)


class Flow:
    """The dry run then the post that review-watch makes (interface.md, Post intent)."""

    def __init__(self, path: Path, **kw: Any) -> None:
        self.path, self.kw = path, kw

    def dry(self, **extra: Any) -> Result:
        return call(*fp.review_args(self.path, **{**self.kw, **extra}))

    def plan(self, **extra: Any) -> str:
        got = self.dry(**extra)
        assert got.returncode == 0, got.stdout + got.stderr
        assert_valid(doc(got), "pr-comment", "cli/review")
        return str(doc(got)["plan_sha256"])

    def post(self, plan: str | None = None, **extra: Any) -> Result:
        plan = plan or self.plan(**extra)
        return call(*fp.review_args(self.path, **{**self.kw, **extra}, plan=plan))


def flow(tmp_path: Path, pr: str = fp.GH_PR, **kw: Any) -> Flow:
    path = fp.write_draft(tmp_path / "draft.json", fp.draft(pr, **kw.pop("draft", {})))
    return Flow(path, pr=pr, **kw)


@pytest.fixture
def scenario_tool(request: pytest.FixtureRequest, fake_tools: Toolbox) -> FakeTool:
    """The fake installed with the scenario named by the test's indirect parameter."""
    return fp.install(fake_tools, fp.scenario(request.param))


def tool_of(fake_tools: Toolbox, name: str) -> FakeTool:
    return fp.install(fake_tools, fp.scenario(name))


# --- every row of the result table (review-watch interface.md, Post intent and recovery) ------


def row(returncode: int | None, envelope: dict[str, Any] | None) -> str:
    """The row of the table a result falls in, as review-watch must classify it."""
    if returncode == 0:
        return "posted"
    assert envelope is not None
    err = envelope["error"]
    if returncode == 12 and err["landed"] is True and err["retry"] == "none":
        return "posted_with_warning"
    if returncode in (2, 20) or (
        returncode == 12 and err["landed"] is False and err["retry"] == "same_command"
    ):
        return "back_to_drafted"
    return "stays_posting"


# scenario -> (exit, code, row)
TABLE: dict[str, tuple[int, str | None, str]] = {
    "github_open": (0, None, "posted"),
    "gitlab_open": (0, None, "posted"),
    "quick_action_ran": (12, "quick_action_ran", "posted_with_warning"),
    "approved_stale_head": (12, "approved_stale_head", "posted_with_warning"),
    "audit_failed_posted": (12, "audit_failed", "posted_with_warning"),
    "forgectl_audit_failed_posted": (12, "audit_failed", "posted_with_warning"),
    "pushed": (20, "refused", "back_to_drafted"),
    "retargeted": (20, "refused", "back_to_drafted"),
    "closed": (20, "refused", "back_to_drafted"),
    "merged": (20, "refused", "back_to_drafted"),
    "self_authored": (0, None, "posted"),  # a comment review may be posted on one's own PR
    "gitlab_drafts_present": (20, "refused", "back_to_drafted"),
    "github_pending_review": (20, "refused", "back_to_drafted"),
    "rate_limited": (12, "rate_limited", "back_to_drafted"),
    "auth_required": (12, "auth_required", "back_to_drafted"),
    "permission_denied": (12, "permission_denied", "back_to_drafted"),
    "network_error": (12, "network_error", "back_to_drafted"),
    "upstream_error": (12, "upstream_error", "back_to_drafted"),
    "unsupported_host_version": (12, "unsupported_host_version", "back_to_drafted"),
    "wrong_host_response": (12, "wrong_host_response", "back_to_drafted"),
    "invalid_position_on_write": (12, "invalid_position", "back_to_drafted"),
    "tool_missing": (12, "tool_missing", "back_to_drafted"),
    "audit_unavailable": (12, "audit_unavailable", "back_to_drafted"),
    "state_unsafe": (12, "state_unsafe", "back_to_drafted"),
    "lower_contract_mismatch": (12, "lower_contract_mismatch", "back_to_drafted"),
    "not_found": (10, "not_found", "stays_posting"),
    "internal": (1, "internal", "stays_posting"),
    "outcome_unknown_lands": (12, "outcome_unknown", "stays_posting"),
    "outcome_unknown_lost": (12, "outcome_unknown", "stays_posting"),
    "outcome_unknown_then_veto": (12, "outcome_unknown", "stays_posting"),
    "vetoed": (11, "vetoed", "stays_posting"),
    "escalated": (13, "escalated", "stays_posting"),
    "escalated_by_forgectl": (13, "escalated", "stays_posting"),
    "host_rejected": (12, "host_rejected", "back_to_drafted"),
    "host_rejected_leftover": (12, "host_rejected", "stays_posting"),  # retry none, landed false
}


# scenario -> (landed, retry) of the error envelope (exit 12 codes have a pair, others have none)
_UNKNOWN = (None, "same_command")
_CLEAN = (False, "same_command")
PAIRS: dict[str, tuple[bool | None, str | None]] = {
    "quick_action_ran": (True, "none"),
    "approved_stale_head": (True, "none"),
    "audit_failed_posted": (True, "none"),
    "forgectl_audit_failed_posted": (True, "none"),
    "pushed": (None, None),
    "retargeted": (None, None),
    "closed": (None, None),
    "merged": (None, None),
    "gitlab_drafts_present": (None, None),
    "github_pending_review": (None, None),
    "rate_limited": _CLEAN,
    "auth_required": _CLEAN,
    "permission_denied": _CLEAN,
    "network_error": _CLEAN,
    "upstream_error": _CLEAN,
    "unsupported_host_version": _CLEAN,
    "wrong_host_response": _CLEAN,
    "invalid_position_on_write": _CLEAN,
    "tool_missing": _CLEAN,
    "audit_unavailable": _CLEAN,
    "state_unsafe": _CLEAN,
    "lower_contract_mismatch": _CLEAN,
    "not_found": (None, None),
    "internal": (None, None),
    "outcome_unknown_lands": _UNKNOWN,
    "outcome_unknown_lost": _UNKNOWN,
    "outcome_unknown_then_veto": _UNKNOWN,
    "vetoed": (None, None),
    "escalated": (None, None),
    "escalated_by_forgectl": (None, None),
    "host_rejected": _CLEAN,
    "host_rejected_leftover": (False, "none"),
}


@pytest.mark.parametrize("name", sorted(TABLE))
def test_each_scenario_lands_in_its_row_of_the_table(
    fake_tools: Toolbox, tmp_path: Path, name: str
) -> None:
    """The dry run passes on an open PR; the scenario is what the host answers to the post."""
    exit_code, code, expected_row = TABLE[name]
    gitlab = name.startswith("gitlab")
    pr = fp.GL_PR if gitlab else fp.GH_PR
    tool = fp.install(fake_tools, fp.scenario("gitlab_open" if gitlab else "github_open"))
    f = flow(tmp_path, pr, head=fp.HEAD)
    plan = f.plan()
    tool.set_scenario(fp.scenario(name))
    got = f.post(plan)
    assert got.returncode == exit_code, got.stdout + got.stderr
    document = doc(got)
    if exit_code == 0:
        assert_valid(document, "pr-comment", "cli/review")
        assert row(got.returncode, document) == expected_row
        return
    if name != "forgectl_audit_failed_posted":  # its null details break the schema (see below)
        assert_valid(document, "pr-comment", "cli/error")
    assert document["error"]["code"] == code
    assert row(got.returncode, document) == expected_row
    err = document["error"]
    assert (err["landed"], err["retry"]) == PAIRS[name]


def test_every_failing_scenario_of_the_table_has_its_pair() -> None:
    assert set(PAIRS) == {name for name, (exit_code, _, _) in TABLE.items() if exit_code != 0}


def test_the_table_covers_every_row() -> None:
    rows = {r for _, _, r in TABLE.values()}
    assert rows == {"posted", "posted_with_warning", "back_to_drafted", "stays_posting"}


def test_every_scenario_is_in_the_table_or_has_its_own_test() -> None:
    own = {
        "gitlab_partial_approve",
        "github_event_changed",
        "gitlab_review_body_thread_unresolved",
        "hang_on_write",
        "hang_on_dry_run",
        "outcome_unknown_then_escalation",
    }
    assert set(fp.SCENARIOS) - set(TABLE) == own


# --- a post whose answer was lost -----------------------------------------------------------


def test_a_post_that_landed_with_its_answer_lost_is_found_by_the_rerun(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.scenario("outcome_unknown_lands"))
    f = flow(tmp_path)
    plan = f.plan()
    first = f.post(plan)
    assert first.returncode == 12
    err = doc(first)["error"]
    assert (err["code"], err["landed"], err["retry"]) == ("outcome_unknown", None, "same_command")
    again = f.post(plan)  # the same command: the key makes it post nothing again
    assert again.returncode == 0
    assert doc(again)["already_posted"] is True
    assert doc(again)["review_id"] is not None


def test_a_post_that_did_not_land_is_posted_by_the_rerun(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.scenario("outcome_unknown_lost"))
    f = flow(tmp_path)
    plan = f.plan()
    assert f.post(plan).returncode == 12
    again = doc(f.post(plan))
    assert again["already_posted"] is False


def test_stale_head_after_outcome_unknown(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = tool_of(fake_tools, "outcome_unknown_lands")
    f = flow(tmp_path)
    plan = f.plan()
    assert f.post(plan).returncode == 12
    tool.set_scenario(fp.scenario("pushed"))  # the author pushed while the answer was lost
    second = f.post(plan)
    assert second.returncode == 20
    err = doc(second)["error"]
    assert (err["code"], err["reason"], err["details"]) == (
        "refused",
        "stale_head",
        {"head_sha": fp.HEAD2},
    )
    # re-anchored to the new head, the landed review is found by its key: nothing posts twice
    reanchored = Flow(f.path, pr=fp.GH_PR, head=fp.HEAD2, reanchor_to=fp.HEAD2)
    got = reanchored.post()
    assert got.returncode == 0, got.stdout
    assert doc(got)["already_posted"] is True
    assert doc(got)["reanchored_draft"]["anchor"]["head_sha"] == fp.HEAD2


def test_exit_11_after_a_first_write_that_landed(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(fake_tools, fp.scenario("outcome_unknown_then_veto"))
    f = flow(tmp_path)
    plan = f.plan()
    assert f.post(plan).returncode == 12
    second = f.post(plan)
    assert second.returncode == 11
    err = doc(second)["error"]
    assert (err["code"], err["hook"], err["landed"], err["retry"]) == (
        "vetoed",
        "pre-post",
        None,
        None,
    )
    assert_valid(doc(second), "pr-comment", "cli/error")


def test_exit_13_after_a_first_write_that_landed(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(fake_tools, fp.scenario("outcome_unknown_then_escalation"))
    f = flow(tmp_path)
    plan = f.plan()
    assert f.post(plan).returncode == 12
    second = f.post(plan)
    assert second.returncode == 13
    err = doc(second)["error"]
    assert (err["escalated_by"], err["escalated_hooks"]) == (
        "pr-comment",
        [{"hook": "pre-post", "index": 0}],
    )
    assert_valid(doc(second), "pr-comment", "cli/error")


def test_exit_10_when_the_pr_is_gone(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(fake_tools, fp.scenario("not_found"))
    got = flow(tmp_path).dry()
    assert got.returncode == 10
    assert doc(got)["error"]["details"] == {"what": "pr", "id": fp.GH_PR}


# --- the GitLab state step and body thread --------------------------------------------------


def test_outcome_partial_with_approve_on_gitlab_is_completed_by_the_same_command(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "gitlab_partial_approve")
    f = flow(tmp_path, fp.GL_PR, actor=fp.HUMAN, approve=True)
    plan = f.plan()
    first = f.post(plan)
    assert first.returncode == 12
    err = doc(first)["error"]
    assert (err["code"], err["landed"], err["retry"]) == ("outcome_partial", True, "same_command")
    assert err["details"]["failed"] == "approve" and err["details"]["landed"]["ids"]
    assert row(first.returncode, doc(first)) == "stays_posting"
    tool.set_scenario(fp.scenario("gitlab_open"))  # the host accepts the approval now
    second = doc(f.post(plan))
    assert_valid(second, "pr-comment", "cli/review")
    assert (second["already_posted"], second["event"]) == (True, "approve")
    assert second["review_id"] is None and second["ids"] == err["details"]["landed"]["ids"]
    # a GitLab body thread follow-up is part of the plan and resolved
    assert second["body_thread_resolved"] is True
    assert second["body_thread_id"] == err["details"]["landed"]["thread_ids"][-1]


def test_outcome_partial_on_github_when_the_event_changed_needs_a_new_key(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.scenario("github_event_changed"))
    f = flow(tmp_path, draft={"event": "request_changes"})
    dry = f.dry()  # already from the pre-check: nothing is sent
    assert dry.returncode == 12
    err = doc(dry)["error"]
    assert (err["code"], err["landed"], err["retry"]) == ("outcome_partial", False, "new_key")
    assert err["details"]["landed"]["ids"] == ["gh:rc:RC_9"]
    assert row(12, doc(dry)) == "stays_posting"


def test_the_gitlab_body_thread_that_cannot_be_resolved_is_a_warning(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.scenario("gitlab_review_body_thread_unresolved"))
    got = doc(flow(tmp_path, fp.GL_PR).post())
    assert_valid(got, "pr-comment", "cli/review")
    assert got["warnings"] == ["body_thread_unresolved"]
    assert got["body_thread_resolved"] is False and got["body_thread_id"] is not None
    assert got["review_id"] is None and all(i.startswith("gl:n:") for i in got["ids"])


def test_gitlab_never_setting_has_no_follow_up(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(
        fake_tools,
        fp.world([fp.pr_state(fp.GL_PR)], config={"gitlab_resolve_body_thread": "never"}),
    )
    f = flow(tmp_path, fp.GL_PR)
    plan = doc(f.dry())["plan"]
    assert plan["follow_ups"] == []
    assert doc(f.post())["body_thread_id"] is None


def test_github_has_no_body_thread(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")
    got = doc(flow(tmp_path).post())
    assert (got["body_thread_id"], got["body_thread_resolved"]) == (None, None)
    assert got["review_id"].startswith("gh:r:")


# --- pins, plan binding, confirmation ------------------------------------------------------


def test_a_moved_head_is_stale_head_and_reanchoring_maps_findings(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    pr = fp.pr_state(head_sha=fp.HEAD2, moves={"f2": "changed"})
    fp.install(fake_tools, fp.world([pr]))
    findings = [fp.finding("f1", line=3), fp.finding("f2", "b.py", 9)]
    f = flow(tmp_path, draft={"findings": findings}, head=fp.HEAD2)
    plain = f.dry()
    assert plain.returncode == 20
    assert doc(plain)["error"]["reason"] == "stale_head"
    assert "--reanchor-to" in doc(plain)["error"]["message"]
    got = doc(f.dry(reanchor_to=fp.HEAD2))
    assert_valid(got, "pr-comment", "cli/review")
    assert got["moved"] == [{"id": "f2", "reason": "changed"}]
    assert got["posted_inline"] == ["f1"]
    reanchored = got["reanchored_draft"]
    assert reanchored["anchor"]["head_sha"] == fp.HEAD2
    assert [x["id"] for x in reanchored["findings"]] == ["f1"]
    assert reanchored["unanchored"] == [
        {"finding": findings[1], "head_sha": fp.HEAD, "reason": "changed"}
    ]
    assert_valid(reanchored, "pr-comment", "review-draft")


def test_a_retargeted_pr_is_stale_base_and_a_closed_one_not_open(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "retargeted")
    f = flow(tmp_path)
    err = doc(f.dry())["error"]
    assert (err["reason"], err["details"]) == ("stale_base", {"base_ref": "release"})
    tool.set_scenario(fp.scenario("closed"))
    err = doc(f.dry())["error"]
    assert (err["reason"], err["details"]) == ("not_open", {"state": "closed"})


def test_a_wrong_expected_head_is_stale_head_with_the_pinned_head(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    got = flow(tmp_path, head=fp.HEAD2).dry()
    assert got.returncode == 20
    assert doc(got)["error"]["details"] == {"head_sha": fp.HEAD}


def test_a_plan_that_changed_is_refused_before_any_write(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    plan = f.plan()
    got = f.post("f" * 64)
    assert got.returncode == 20
    err = doc(got)["error"]
    assert (err["reason"], err["details"]) == ("plan_changed", {"plan_sha256": plan})
    assert f.post(plan).returncode == 0
    assert len(tool.calls) == 3


def test_the_plan_hash_follows_the_actor_the_decision_ids_and_the_draft(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    base = f.plan()
    assert f.plan() == base  # deterministic
    assert f.plan(actor="auto:other") != base
    assert f.plan(decision_ids=["gate-1"]) != base
    assert f.plan(decision_ids=["-leading"]) != f.plan(decision_ids=["gate-1"])  # --decision-id=-x
    other = flow(
        tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, draft={"body": "other"}
    )
    assert other.plan() != base


def test_a_post_without_yes_needs_a_human(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    args = [a for a in fp.review_args(f.path, plan=f.plan()) if a != "--yes"]
    got = call(*args)
    assert got.returncode == 13
    assert doc(got)["error"]["code"] == "confirmation_required"
    again = call(*fp.review_args(f.path, plan=f.plan()))
    assert doc(again)["already_posted"] is False  # nothing was written by the refused call
    assert len(tool.calls) == 4


def test_the_automatic_approval_guard(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = tool_of(fake_tools, "github_open")
    f = flow(tmp_path, approve=True, decision_ids=["gate-1"])
    err = doc(f.dry())["error"]
    assert (err["reason"]) == "auto_approve_disabled"  # allow_auto_approve is false
    tool.set_scenario(fp.world([fp.pr_state()], config={"allow_auto_approve": True}))
    assert doc(f.dry())["event"] == "approve"
    assert doc(flow(tmp_path, approve=True).dry())["error"]["reason"] == "auto_approve_disabled"
    no_head = [
        a
        for a in fp.review_args(f.path, approve=True, decision_ids=["g"])
        if a not in ("--expected-head", fp.HEAD)
    ]
    got = call(*no_head)
    assert got.returncode == 2 and doc(got)["error"]["code"] == "usage"
    pr = fp.pr_state(head_sha=fp.HEAD2)
    tool.set_scenario(fp.world([pr], config={"allow_auto_approve": True}))
    moved = flow(tmp_path, approve=True, decision_ids=["g"], head=fp.HEAD2, reanchor_to=fp.HEAD2)
    assert doc(moved.dry())["error"]["reason"] == "auto_approve_reanchored"
    human = flow(tmp_path, approve=True, actor=fp.HUMAN, reanchor_to=fp.HEAD2, head=fp.HEAD2)
    assert doc(human.dry())["event"] == "approve"  # a human is never affected


def test_approve_conflicts_with_a_request_changes_draft(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    got = flow(tmp_path, draft={"event": "request_changes"}, approve=True, actor=fp.HUMAN).dry()
    assert got.returncode == 2
    assert doc(got)["error"]["code"] == "approve_conflicts_event"


def test_a_self_approval_is_refused_by_forgectl_and_passed_through(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "self_authored")
    got = flow(tmp_path, approve=True, actor=fp.HUMAN).dry()
    assert got.returncode == 20
    err = doc(got)["error"]
    assert (err["reason"], err["details"]) == ("self_approval", {"basis": "authenticated"})
    assert err["lower_error"] is not None


def test_a_draft_for_another_pr_is_refused(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")
    path = fp.write_draft(tmp_path / "d.json", fp.draft("github.com/acme/other#1"))
    got = call(*fp.review_args(path))
    assert got.returncode == 2
    err = doc(got)["error"]
    assert (err["code"], err["details"]) == (
        "draft_pr_mismatch",
        {"draft_pr": "github.com/acme/other#1", "pr": fp.GH_PR},
    )


def test_a_pr_given_as_a_url_is_the_same_pr(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    url = "https://github.com/acme/widgets/pull/7"
    got = call(*fp.review_args(f.path, pr=url))
    assert got.returncode == 0, got.stdout
    assert doc(got)["pr"] == fp.GH_PR


def test_more_than_200_inline_comments_is_a_usage_error(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    many = [fp.finding(f"f{i}", line=i + 1) for i in range(201)]
    got = flow(tmp_path, draft={"findings": many}).dry()
    assert got.returncode == 2
    assert doc(got)["error"]["details"] == {"limit": 200, "inline_comments": 201}


def test_findings_the_position_check_refuses_move_to_the_body(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(invalid_positions=["f2"])]))
    findings = [fp.finding("f1", line=3), fp.finding("f2", "b.py", 9)]
    got = doc(flow(tmp_path, draft={"findings": findings}).dry())
    assert got["moved"] == [{"id": "f2", "reason": "invalid_position"}]
    assert got["posted_inline"] == ["f1"]
    body = got["plan"]["bodies"][0]["text"]
    assert "### Findings that could not be anchored" in body and body.endswith(
        "<!-- pr-comment:v1 -->"
    )


def test_a_left_side_finding_moves_when_the_merge_base_is_unknown(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(merge_base_sha=None)]))
    findings = [fp.finding("f1", line=3, side="left")]
    got = doc(flow(tmp_path, draft={"findings": findings}).dry())
    assert got["moved"] == [{"id": "f1", "reason": "base_changed"}]


def test_the_rendered_plan_neutralizes_untrusted_text(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")
    findings = [
        fp.finding("f1", line=3, body="ping @octo <b>x</b> ![i](u)\n/slash\nforgectl:dedupe:x")
    ]
    got = doc(flow(tmp_path, draft={"findings": findings, "body": "hi @amy"}).dry())
    texts = {b["role"]: b["text"] for b in got["plan"]["bodies"]}
    assert "＠amy" in texts["body"] and "@" not in texts["body"].replace("＠", "")
    assert "<b>" not in texts["inline:f1"] and "＜b>" in texts["inline:f1"]
    assert "！[i]" in texts["inline:f1"]
    assert got["mentions_neutralized"] == ["amy", "octo"]
    assert got["neutralized_lines"] == 1 and got["markers_removed"] == 1
    assert texts["body"].startswith("Posted automatically under policy `review-watch`")


def test_the_commands_of_the_plan_are_the_real_forgectl_call(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    f = flow(tmp_path, decision_ids=["-gate"])
    (command,) = doc(f.dry())["plan"]["commands"]
    assert command == [
        "forgectl",
        "review",
        fp.GH_PR,
        "--file",
        "-",
        f"--expected-head={fp.HEAD}",
        "--expected-base=main",
        f"--dedupe-key=prc:rv:{fp.DRAFT_ID}",
        "--json",
        "--yes",
        "--actor=auto:review-watch",
        "--decision-id=-gate",
    ]


# --- recording and faults ------------------------------------------------------------------


def test_every_call_is_recorded_with_its_argv_and_mode(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    f.post()
    dry, post = tool.calls[0], tool.calls[1]
    assert dry.argv[:3] == ("pr-comment", "review", fp.GH_PR)
    assert (dry.extra["mode"], post.extra["mode"], post.extra["command"]) == (
        "dry_run",
        "write",
        "review",
    )
    assert post.extra["pr"] == fp.GH_PR and post.extra["host"] == "github.com"
    assert "--yes" in post.argv and "--expect-plan" in post.argv


def test_a_draft_piped_on_stdin_is_recorded(fake_tools: Toolbox) -> None:
    tool = tool_of(fake_tools, "github_open")
    text = json.dumps(fp.draft())
    got = call(
        "review",
        fp.GH_PR,
        "--draft-file",
        "-",
        "--dry-run",
        "--actor",
        fp.ACTOR,
        "--json",
        stdin=text,
    )
    assert got.returncode == 0, got.stdout + got.stderr
    assert tool.calls[0].stdin == text


def test_stdin_is_not_read_when_the_arguments_are_refused(fake_tools: Toolbox) -> None:
    tool = tool_of(fake_tools, "github_open")
    got = call("review", fp.GH_PR, "--draft-file", "-", "--bogus", "--json", stdin="never read")
    assert got.returncode == 2
    assert tool.calls[0].stdin is None


def test_nth_counts_calls_that_match_the_rest_of_the_selector(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    faults = [fp.fault(command="review", mode="write", nth=2, error=fp.error("network_error"))]
    fp.install(fake_tools, fp.world([fp.pr_state()], faults=faults))
    f = flow(tmp_path, draft={"draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV"})
    plan = f.plan()
    assert f.post(plan).returncode == 0  # a dry run in between does not count
    assert f.post(plan).returncode == 12


def test_a_raw_answer_is_printed_as_given(fake_tools: Toolbox, tmp_path: Path) -> None:
    fault = fp.fault(command="review", raw={"stdout": "not json", "stderr": "boom", "exit": 3})
    fp.install(fake_tools, fp.world([fp.pr_state()], faults=[fault]))
    got = flow(tmp_path).dry()
    assert (got.returncode, got.stdout, got.stderr) == (3, "not json", "boom")


def test_a_fault_on_draft_check(fake_tools: Toolbox) -> None:
    fault = fp.fault(command="draft check", mode="check", error=fp.error("internal", "bug"))
    fp.install(fake_tools, fp.world(faults=[fault]))
    got = call("draft", "check", "-", "--json", stdin=json.dumps(fp.draft()))
    assert got.returncode == 1 and doc(got)["error"]["code"] == "internal"


def test_a_sleep_fault_delays_the_answer(fake_tools: Toolbox, tmp_path: Path) -> None:
    fault = fp.fault(command="review", mode="dry_run", sleep=0.4)
    fp.install(fake_tools, fp.world([fp.pr_state()], faults=[fault]))
    started = time.monotonic()
    assert flow(tmp_path).dry().returncode == 0
    assert time.monotonic() - started >= 0.4


@pytest.mark.parametrize(
    "bad",
    [
        {"faults": [{"when": {"nth": 0}, "error": {"code": "nope"}}]},
        {"faults": [{"when": {"colour": "red"}}]},
        {"faults": [{"error": {"code": "refused"}}]},
        {"faults": [{"error": {"code": "escalated", "message": "x"}}]},
        {"faults": [{"error": {"code": "usage", "reason": "stale_head"}}]},
        {"faults": [{"error": {"code": "quick_action_ran", "write": [True, "none"]}}]},
        {"faults": [{"stage": "later"}]},
        {"prs": [{"pr": "github.com/a/b#1", "backend": "svn", "state": "open"}]},
        # numbers a hang or a sleep could never honor (a finite, bounded wait)
        {"max_hang_seconds": float("inf")},
        {"max_hang_seconds": float("nan")},
        {"max_hang_seconds": -1},
        {"max_hang_seconds": 120.5},
        {"max_hang_seconds": 1e12},
        {"faults": [{"sleep": float("inf")}]},
        {"faults": [{"sleep": float("nan")}]},
        {"faults": [{"sleep": -0.5}]},
        {"faults": [{"sleep": 60.5}]},
        {"faults": [{"sleep": 1e12}]},
        # keys, modes and commands the fake would silently ignore
        {"faults": [{"hangs": True}]},
        {"faults": [{"when": {"command": "review", "mode": "dryrun"}, "hang": True}]},
        {"faults": [{"when": {"command": "reveiw"}, "hang": True}]},
    ],
)
def test_a_scenario_the_fake_cannot_honor_is_a_harness_error(
    fake_tools: Toolbox, tmp_path: Path, bad: dict[str, Any]
) -> None:
    fp.install(fake_tools, {**fp.scenario("github_open"), **bad})
    got = subprocess.run(
        [
            "pr-comment",
            "review",
            fp.GH_PR,
            "--draft-file",
            str(flow(tmp_path).path),
            "--dry-run",
            "--actor",
            fp.ACTOR,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert got.returncode == 99
    assert "harness error" in got.stderr


# --- signals ----------------------------------------------------------------------------------


def start(args: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["pr-comment", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def wait_for(predicate: Any, what: str) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


SIGNALS = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_during_a_hung_write_is_outcome_unknown_and_the_write_landed(
    fake_tools: Toolbox, tmp_path: Path, sig: signal.Signals
) -> None:
    tool = tool_of(fake_tools, "hang_on_write")
    f = flow(tmp_path)
    plan = f.plan()
    child = start(fp.review_args(f.path, plan=plan))
    try:
        wait_for(lambda: (tool.state_dir / "posted.json").exists(), "the write to land")
        time.sleep(0.2)
        child.send_signal(sig)
        out, err_text = child.communicate(timeout=20)
    finally:
        if child.poll() is None:
            child.kill()  # a child this test started, by its own handle
            child.wait()
    assert child.returncode == 12
    err = json.loads(out)["error"]
    assert (err["code"], err["landed"], err["retry"]) == ("outcome_unknown", None, "same_command")
    assert err_text == (
        f"pr-comment: interrupted by signal {int(sig)} during the write; "
        "whether it posted is unknown\n"
    )
    rerun = f.post(plan)  # the hang is for the first write only; the key finds the landed review
    assert rerun.returncode == 0 and doc(rerun)["already_posted"] is True


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_before_any_write_is_128_plus_n_with_no_output(
    fake_tools: Toolbox, tmp_path: Path, sig: signal.Signals
) -> None:
    """SIGINT too: pr-comment v0.39.1 holds and handles SIGINT, SIGTERM and SIGHUP alike."""
    tool = tool_of(fake_tools, "hang_on_dry_run")
    f = flow(tmp_path)
    child = start(fp.review_args(f.path))
    try:
        wait_for(lambda: len(tool.calls) == 1, "the call to start")
        time.sleep(0.2)
        child.send_signal(sig)
        out, err_text = child.communicate(timeout=20)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert (child.returncode, out, err_text) == (128 + int(sig), "", "")


def test_forgectls_audit_failed_has_null_details_and_the_pinned_schema_rejects_it(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    """pr-comment v0.39.1 carries forgectl's audit_failed with ``details: null`` (its code and the
    interface say so) while its schema requires ``details.outcome``; the fake keeps the code's
    behavior, own ``audit_failed`` keeps the schema's."""
    from tests.pinned_schemas import problems

    fp.install(fake_tools, fp.scenario("forgectl_audit_failed_posted"))
    f = flow(tmp_path)
    first = f.post()
    assert first.returncode == 12
    err = doc(first)["error"]
    assert (err["landed"], err["retry"], err["details"]) == (True, "none", None)
    assert err["lower_error"]["details"] == {"outcome": "posted"}
    found = problems(doc(first), "pr-comment", "cli/error")
    assert found != [] and any("details" in p for p in found)


def test_own_audit_failed_carries_the_result_document_of_the_landed_write(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.scenario("audit_failed_posted"))
    f = flow(tmp_path)
    err = doc(f.post())["error"]
    assert (err["landed"], err["retry"]) == (True, "none")
    assert_valid(err["details"]["outcome"], "pr-comment", "cli/review")
    assert err["details"]["outcome"]["review_id"].startswith("gh:r:")


# --- the bounds a scenario may ask for ------------------------------------------------------


def test_the_largest_hang_and_sleep_a_scenario_may_ask_for_are_accepted(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    scenario = {**fp.scenario("github_open"), "max_hang_seconds": 120}
    scenario["faults"] = [{"when": {"command": "review", "mode": "dry_run"}, "sleep": 0}]
    fp.install(fake_tools, scenario)
    assert flow(tmp_path).dry().returncode == 0


# --- helpers for the flows below -------------------------------------------------------------


def raw(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Any argv shape (the gateway's typed call only runs `review` and `draft check`)."""
    return subprocess.run(
        ["pr-comment", *args],
        capture_output=True,
        text=True,
        input=stdin,
        check=False,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        timeout=30,
    )


def keyed(f: Flow, key: str, *, post: bool) -> Result:
    """The dry run or the post of ``f`` under an explicit ``--dedupe-key``."""
    dry_args = [*fp.review_args(f.path, **f.kw), "--dedupe-key", key]
    if not post:
        return call(*dry_args)
    plan = str(doc(call(*dry_args))["plan_sha256"])
    return call(*fp.review_args(f.path, **f.kw, plan=plan), "--dedupe-key", key)


def posted_state(tool: FakeTool) -> dict[str, Any]:
    result: dict[str, Any] = json.loads((tool.state_dir / "posted.json").read_text("utf-8"))
    return result


def sub_flow(tmp_path: Path, name: str, pr: str = fp.GH_PR, **kw: Any) -> Flow:
    (tmp_path / name).mkdir()
    return flow(tmp_path / name, pr, **kw)


# --- the dedupe store: per PR, shared by concurrent runs -----------------------------------


def test_the_same_dedupe_key_on_another_pr_posts_again(fake_tools: Toolbox, tmp_path: Path) -> None:
    pr8 = "github.com/acme/widgets#8"
    tool = fp.install(fake_tools, fp.world([fp.pr_state(fp.GH_PR), fp.pr_state(pr8)]))
    f7 = sub_flow(tmp_path, "a")
    f8 = sub_flow(tmp_path, "b", pr8)
    assert doc(keyed(f7, "k:1", post=True))["already_posted"] is False
    assert doc(keyed(f8, "k:1", post=True))["already_posted"] is False
    assert doc(keyed(f7, "k:1", post=True))["already_posted"] is True
    assert doc(keyed(f8, "k:1", post=True))["already_posted"] is True
    assert posted_state(tool)["seq"] == 2


def test_two_concurrent_writes_with_one_key_land_one_post(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    # both runs pass the pre-check before either writes (the write sleeps first)
    slow = fp.fault(command="review", mode="write", sleep=0.5)
    tool = fp.install(fake_tools, fp.world([fp.pr_state()], faults=[slow]))
    f = flow(tmp_path)
    argv = fp.review_args(f.path, plan=f.plan())
    children = [start(argv), start(argv)]
    outs: list[tuple[int, str]] = []
    try:
        for child in children:
            out, _ = child.communicate(timeout=30)
            outs.append((child.returncode, out))
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
    assert [code for code, _ in outs] == [0, 0]
    docs = [json.loads(out) for _, out in outs]
    assert sorted(d["already_posted"] for d in docs) == [False, True]
    assert docs[0]["ids"] == docs[1]["ids"] and docs[0]["review_id"] == docs[1]["review_id"]
    state = posted_state(tool)
    assert state["seq"] == 1 and len(state["keys"]) == 1
    writes = [c.seq for c in tool.calls if c.extra["mode"] == "write"]
    assert sorted(writes) == [2, 3]  # the two posts are numbered 2 and 3, once each


def test_a_dry_run_is_not_blocked_by_a_hung_write(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = tool_of(fake_tools, "hang_on_write")
    f = flow(tmp_path)
    plan = f.plan()
    child = start(fp.review_args(f.path, plan=plan))
    try:
        wait_for(lambda: (tool.state_dir / "posted.json").exists(), "the write to land")
        started = time.monotonic()
        got = subprocess.run(
            ["pr-comment", *fp.review_args(f.path)],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=15,
        )
        assert time.monotonic() - started < 10
        assert got.returncode == 0, got.stdout + got.stderr
        assert json.loads(got.stdout)["already_posted"] is True
    finally:
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=20)


def test_a_dry_run_after_a_landed_post_reports_already_posted_with_no_ids(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    assert f.post().returncode == 0
    got = doc(f.dry())
    assert_valid(got, "pr-comment", "cli/review")
    assert got["already_posted"] is True
    assert (got["ids"], got["thread_ids"], got["review_id"]) == ([], [], None)


def test_different_keys_never_share_ids(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    first = doc(keyed(f, "k:a", post=True))
    second = doc(keyed(f, "k:b", post=True))
    assert first["review_id"] != second["review_id"]
    assert not set(first["ids"]) & set(second["ids"])
    fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR)]))
    gitlab = sub_flow(tmp_path, "g", fp.GL_PR)
    one = doc(keyed(gitlab, "k:a", post=True))
    two = doc(keyed(gitlab, "k:b", post=True))
    assert not set(one["ids"]) & set(two["ids"])
    assert not set(one["thread_ids"]) & set(two["thread_ids"])


# --- a write that landed is complete, whatever ends the run --------------------------------


def test_a_gitlab_write_that_landed_before_a_signal_is_complete_on_rerun(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    hang = fp.fault(command="review", mode="write", nth=1, hang=True, lands=True)
    tool = fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR)], faults=[hang]))
    f = flow(tmp_path, fp.GL_PR, actor=fp.HUMAN, approve=True)
    plan = f.plan()
    child = start(fp.review_args(f.path, **f.kw, plan=plan))
    try:
        wait_for(lambda: (tool.state_dir / "posted.json").exists(), "the write to land")
        time.sleep(0.3)
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=20)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert child.returncode == 12
    rerun = doc(f.post(plan))
    assert_valid(rerun, "pr-comment", "cli/review")
    assert (rerun["already_posted"], rerun["follow_up_done"]) == (True, False)
    assert rerun["body_thread_resolved"] is True and rerun["event"] == "approve"


def test_a_clean_gitlab_approval_then_its_rerun(fake_tools: Toolbox, tmp_path: Path) -> None:
    """What the test above must equal: the rerun of a write that finished."""
    tool_of(fake_tools, "gitlab_open")
    f = flow(tmp_path, fp.GL_PR, actor=fp.HUMAN, approve=True)
    plan = f.plan()
    assert f.post(plan).returncode == 0
    rerun = doc(f.post(plan))
    assert (rerun["already_posted"], rerun["follow_up_done"]) == (True, False)
    assert rerun["body_thread_resolved"] is True


@pytest.mark.parametrize(
    "name",
    [
        "quick_action_ran",
        "approved_stale_head",
        "audit_failed_posted",
        "forgectl_audit_failed_posted",
    ],
)
def test_a_write_that_landed_with_its_error_is_found_by_the_rerun_and_not_posted_twice(
    fake_tools: Toolbox, tmp_path: Path, name: str
) -> None:
    tool = tool_of(fake_tools, name)
    f = flow(tmp_path)
    plan = f.plan()
    assert f.post(plan).returncode == 12
    again = f.post(plan)
    assert again.returncode == 0, again.stdout
    assert doc(again)["already_posted"] is True
    assert posted_state(tool)["seq"] == 1


def test_a_gitlab_outcome_partial_has_landed_and_is_not_posted_twice(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "gitlab_partial_approve")
    f = flow(tmp_path, fp.GL_PR, actor=fp.HUMAN, approve=True)
    plan = f.plan()
    assert f.post(plan).returncode == 12
    tool.set_scenario(fp.scenario("gitlab_open"))
    again = doc(f.post(plan))
    assert again["already_posted"] is True
    assert posted_state(tool)["seq"] == 1


def test_gitlab_redo_after_a_state_step_failure(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = tool_of(fake_tools, "gitlab_partial_approve")
    f = flow(tmp_path, fp.GL_PR, actor=fp.HUMAN, approve=True)
    plan = f.plan()
    first = doc(f.post(plan))["error"]
    # the host still fails: the same partial answer, and nothing new was posted
    second = f.post(plan)
    assert second.returncode == 12
    again = doc(second)["error"]
    assert (again["code"], again["landed"], again["retry"]) == (
        "outcome_partial",
        True,
        "same_command",
    )
    assert again["details"] == first["details"]
    assert posted_state(tool)["seq"] == 1
    tool.set_scenario(fp.scenario("gitlab_open"))
    redo = doc(f.post(plan))
    assert (redo["already_posted"], redo["follow_up_done"]) == (True, True)
    assert redo["body_thread_resolved"] is True
    third = doc(f.post(plan))  # a clean hit now
    assert (third["already_posted"], third["follow_up_done"]) == (True, False)


def test_gitlab_request_changes_with_a_failing_state_step(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR, state_step_fails=True)]))
    f = flow(tmp_path, fp.GL_PR, draft={"event": "request_changes"})
    got = f.post()
    assert got.returncode == 12
    err = doc(got)["error"]
    assert (err["code"], err["landed"], err["retry"]) == ("outcome_partial", True, "same_command")
    assert err["details"]["failed"] == "request_changes"
    assert_valid(doc(got), "pr-comment", "cli/error")


# --- error pairs --------------------------------------------------------------------------


def write_fault(code: str, **fields: Any) -> dict[str, Any]:
    lands = fields.pop("lands", None)
    behavior: dict[str, Any] = {"error": fp.error(code, **fields)}
    if lands is not None:
        behavior["lands"] = lands
    return fp.fault(command="review", mode="write", nth=1, **behavior)


@pytest.mark.parametrize(
    ("landed", "expected"),
    [
        ({"ids": [], "thread_ids": []}, False),
        ({"ids": [], "thread_ids": ["gl:d:" + "a" * 40]}, True),
        ({"ids": ["gl:n:101"], "thread_ids": []}, True),
    ],
)
def test_a_gitlab_outcome_partial_has_landed_when_it_names_ids_or_threads(
    fake_tools: Toolbox, tmp_path: Path, landed: dict[str, Any], expected: bool
) -> None:
    details = {"landed": landed, "failed": "approve"}
    fault = write_fault("outcome_partial", details=details, lands=False)
    fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR)], faults=[fault]))
    err = doc(flow(tmp_path, fp.GL_PR).post())["error"]
    assert (err["landed"], err["retry"]) == (expected, "same_command")


@pytest.mark.parametrize(
    ("write", "pair"),
    [
        (None, (False, "same_command")),
        ([True, "none"], (True, "none")),
        ([None, "same_command"], (None, "same_command")),
        ([False, "new_key"], (False, "new_key")),
    ],
)
def test_lower_contract_mismatch_takes_the_pair_of_its_write(
    fake_tools: Toolbox, tmp_path: Path, write: list[Any] | None, pair: tuple[Any, str]
) -> None:
    fields = {} if write is None else {"write": write}
    fp.install(
        fake_tools,
        fp.world([fp.pr_state()], faults=[write_fault("lower_contract_mismatch", **fields)]),
    )
    err = doc(flow(tmp_path).post())["error"]
    assert (err["landed"], err["retry"]) == pair


@pytest.mark.parametrize(
    ("outcome", "pair", "lands"),
    [
        ("posted", (True, "none"), True),
        ("approved", (True, "none"), True),
        ("resolved", (True, "none"), True),
        ("unresolved", (True, "none"), True),
        ("quick_action_ran", (True, "none"), True),
        ("failed", (False, "same_command"), False),
        ("other", (None, "same_command"), False),
        (None, (None, "same_command"), False),  # no details.outcome at all
    ],
)
def test_forgectls_audit_failed_outcomes(
    fake_tools: Toolbox,
    tmp_path: Path,
    outcome: str | None,
    pair: tuple[bool | None, str],
    lands: bool,
) -> None:
    fields = {} if outcome is None else {"details": {"outcome": outcome}}
    fp.install(
        fake_tools, fp.world([fp.pr_state()], faults=[write_fault("audit_failed", **fields)])
    )
    f = flow(tmp_path)
    plan = f.plan()
    first = f.post(plan)
    assert first.returncode == 12
    err = doc(first)["error"]
    assert (err["landed"], err["retry"]) == pair
    assert doc(f.post(plan))["already_posted"] is lands  # the default of `lands` follows the pair


def test_own_audit_failed_lands_by_default_with_the_post_result(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(
        fake_tools, fp.world([fp.pr_state()], faults=[write_fault("audit_failed", own=True)])
    )
    f = flow(tmp_path)
    plan = f.plan()
    first = f.post(plan)
    assert first.returncode == 12
    err = doc(first)["error"]
    assert (err["landed"], err["retry"]) == (True, "none")
    assert err["details"]["outcome"]["already_posted"] is False
    assert err["details"]["outcome"]["ids"]
    assert_valid(doc(first), "pr-comment", "cli/error")
    assert doc(f.post(plan))["already_posted"] is True


# --- the pre-check order and the shape of a write refusal ---------------------------------


def test_self_approval_is_checked_before_drafts_present(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR, author_is_me=True, drafts=2)]))
    got = flow(tmp_path, fp.GL_PR, actor=fp.HUMAN, approve=True).dry()
    assert got.returncode == 20
    err = doc(got)["error"]
    assert err["reason"] == "self_approval"
    assert "would_refuse" in err["lower_error"]  # a dry run's refusal


def test_drafts_present_is_not_checked_when_the_key_is_already_on_the_host(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "gitlab_open")
    f = flow(tmp_path, fp.GL_PR)
    plan = f.plan()
    assert f.post(plan).returncode == 0
    tool.set_scenario(fp.world([fp.pr_state(fp.GL_PR, drafts=2)]))
    again = f.post(plan)  # nothing to post: no drafts check
    assert again.returncode == 0, again.stdout
    assert doc(again)["already_posted"] is True
    assert doc(f.dry())["already_posted"] is True
    new_key = keyed(f, "k:new", post=False)  # text to post: refused
    assert new_key.returncode == 20
    assert doc(new_key)["error"]["details"] == {"count": 2}


def test_a_pending_review_refused_at_the_write_carries_forgectls_error_object(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_pending_review")
    f = flow(tmp_path)
    assert f.dry().returncode == 0
    got = f.post()
    assert got.returncode == 20
    err = doc(got)["error"]
    assert (err["reason"], err["details"]) == ("pending_review_exists", None)
    lower = err["lower_error"]
    assert "would_refuse" not in lower
    assert (lower["code"], lower["reason"]) == ("refused", "pending_review_exists")
    assert_valid({"error": lower}, "forgectl", "cli/error")
    assert_valid(doc(got), "pr-comment", "cli/error")


def test_drafts_present_is_refused_only_on_gitlab_and_reports_the_count(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(fp.GH_PR, drafts=2)]))
    assert flow(tmp_path).post().returncode == 0  # GitHub has no draft notes
    fp.install(fake_tools, fp.scenario("gitlab_drafts_present"))
    got = flow(tmp_path, fp.GL_PR).dry()
    err = doc(got)["error"]
    assert (got.returncode, err["reason"], err["details"]) == (20, "drafts_present", {"count": 2})


def test_a_pending_review_is_refused_only_on_github(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR, pending_review=True)]))
    assert flow(tmp_path, fp.GL_PR).post().returncode == 0


def test_a_post_time_stale_head_posts_nothing_and_the_rerun_posts(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    plan = f.plan()
    tool.set_scenario(fp.scenario("pushed"))  # the author pushed after the dry run
    got = f.post(plan)
    assert got.returncode == 20
    err = doc(got)["error"]
    assert (err["reason"], err["details"]) == ("stale_head", {"head_sha": fp.HEAD2})
    assert not (tool.state_dir / "posted.json").exists()
    tool.set_scenario(fp.scenario("github_open"))
    assert doc(f.post(plan))["already_posted"] is False


def test_a_pr_that_vanishes_after_the_dry_run_is_exit_10_at_the_post(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool = tool_of(fake_tools, "github_open")
    f = flow(tmp_path)
    plan = f.plan()
    tool.set_scenario(fp.world([]))
    got = f.post(plan)
    assert got.returncode == 10
    err = doc(got)["error"]
    assert (err["code"], err["details"]) == ("not_found", {"what": "pr", "id": fp.GH_PR})
    assert row(got.returncode, doc(got)) == "stays_posting"


def test_a_fault_that_lands_survives_a_write_that_refuses(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    """A fault's landing step swallows a refusal of the write itself; the fault's error wins."""
    fault = write_fault("network_error", lands=True)
    fp.install(fake_tools, fp.world([fp.pr_state(pending_review=True)], faults=[fault]))
    got = flow(tmp_path).post()
    assert got.returncode == 12
    assert doc(got)["error"]["code"] == "network_error"


def test_a_dry_run_fault_comes_before_the_plan_check(fake_tools: Toolbox, tmp_path: Path) -> None:
    fault = fp.fault(command="review", mode="dry_run", nth=1, error=fp.error("network_error"))
    fp.install(fake_tools, fp.world([fp.pr_state()], faults=[fault]))
    f = flow(tmp_path)
    args = [*fp.review_args(f.path), "--expect-plan", "f" * 64]
    first = call(*args)
    assert (first.returncode, doc(first)["error"]["code"]) == (12, "network_error")
    second = call(*args)
    assert second.returncode == 20
    assert doc(second)["error"]["reason"] == "plan_changed"


# --- rendering ---------------------------------------------------------------------------


def inline_text(got: dict[str, Any], finding: str = "f1") -> str:
    return {b["role"]: b["text"] for b in got["plan"]["bodies"]}[f"inline:{finding}"]


def test_an_empty_suggestion_renders_an_empty_fence(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")

    def planned(name: str, lines: list[str]) -> dict[str, Any]:
        findings = [fp.finding("f1", line=3, suggestion={"lines": lines})]
        return doc(sub_flow(tmp_path, name, draft={"findings": findings}).dry())  # type: ignore[no-any-return]

    empty = planned("a", [])
    assert "```suggestion\n```" in inline_text(empty)
    assert "```suggestion\n\n```" not in inline_text(empty)
    assert planned("b", [])["plan_sha256"] == empty["plan_sha256"]
    assert planned("c", [""])["plan_sha256"] != empty["plan_sha256"]  # one empty line is not none


def test_a_title_is_neutralized_before_it_is_escaped(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")
    title = "see @org/team <b> ![x]"
    findings = [fp.finding("f1", line=3, severity="major", title=title)]
    got = doc(flow(tmp_path, draft={"findings": findings}).dry())
    assert inline_text(got).startswith("**major · see ＠org\\/team ＜b\\> ！\\[x\\]**\n\n")
    assert got["mentions_neutralized"] == ["org/team"]


# --- the plan hash ---------------------------------------------------------------------------


def test_the_plan_hash_changes_with_exactly_one_input(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool_of(fake_tools, "github_open")

    def plan_of(name: str, *, key: str | None = None, **draft: Any) -> str:
        draft.setdefault("findings", [fp.finding("f1", line=10)])
        f = sub_flow(tmp_path, name, draft=draft)
        args = [*fp.review_args(f.path, **f.kw), *([] if key is None else ["--dedupe-key", key])]
        return str(doc(call(*args))["plan_sha256"])

    base = plan_of("base")
    variants = {
        "event": plan_of("event", event="request_changes"),
        "key": plan_of("key", key="k:other"),
        "line": plan_of("line", findings=[fp.finding("f1", line=11)]),
        "side": plan_of("side", findings=[fp.finding("f1", line=10, side="left")]),
    }
    assert base not in variants.values()
    assert len(set(variants.values())) == len(variants)


def test_the_plan_hash_follows_the_gitlab_body_thread_setting(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    def plan_of(name: str, setting: str, event: str) -> str:
        config = {"gitlab_resolve_body_thread": setting}
        fp.install(fake_tools, fp.world([fp.pr_state(fp.GL_PR)], config=config))
        f = sub_flow(tmp_path, name, fp.GL_PR, draft={"event": event})
        return str(doc(f.dry())["plan_sha256"])

    assert plan_of("a", "never", "comment") != plan_of("b", "non_blocking", "comment")
    assert plan_of("c", "always", "request_changes") != plan_of(
        "d", "non_blocking", "request_changes"
    )


def test_a_reanchored_human_approval_is_keyed_by_the_new_head(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.world([fp.pr_state(head_sha=fp.HEAD2)]))
    f = flow(tmp_path, actor=fp.HUMAN, approve=True, head=fp.HEAD2, reanchor_to=fp.HEAD2)
    got = doc(f.dry())
    assert got["dedupe_key"] == f"prc:ra:{fp.DRAFT_ID}:{fp.HEAD2[:12]}"
    assert not got["dedupe_key"].endswith(fp.HEAD[:12])


# --- small pins ---------------------------------------------------------------------------


def test_a_draft_under_another_name_of_the_same_pr_is_accepted(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    alias = "github.com/acme/renamed#7"  # the same pr_id as widgets#7
    other = "github.com/acme/other#7"
    fp.install(
        fake_tools,
        fp.world([fp.pr_state(fp.GH_PR), fp.pr_state(alias), fp.pr_state(other, pr_id="PR_other")]),
    )
    ok = fp.write_draft(tmp_path / "ok.json", fp.draft(alias))
    got = call(*fp.review_args(ok))
    assert got.returncode == 0, got.stdout
    assert doc(got)["pr"] == fp.GH_PR
    bad = fp.write_draft(tmp_path / "bad.json", fp.draft(other))
    refused = call(*fp.review_args(bad))
    assert refused.returncode == 2
    assert doc(refused)["error"]["code"] == "draft_pr_mismatch"


def test_expect_plan_is_only_valid_with_a_posting_command(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    tool_of(fake_tools, "github_open")
    text = json.dumps(fp.draft())
    for argv in (
        ["draft", "check", "-", "--expect-plan", "a" * 64, "--json"],
        ["--json", "export", "--expect-plan", "a" * 64],
        ["--json", "validate", "--expect-plan", "a" * 64],
    ):
        got = raw(*argv, stdin=text)
        assert got.returncode == 2, argv
        err = json.loads(got.stdout)["error"]
        assert err["code"] == "usage"
        assert err["message"].startswith("--expect-plan is only valid with ")


def test_without_a_scenario_version_the_fake_reports_the_pinned_one(fake_tools: Toolbox) -> None:
    fp.install(fake_tools, {})
    got = raw("--version")
    assert (got.returncode, got.stdout) == (0, f"pr-comment {fp.VERSION}\n")
