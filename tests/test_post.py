"""The pure half of ``post`` (#31): reading pr-comment's answer strictly, the result table of
Post intent and recovery as a function, the argv and the plan view."""

from __future__ import annotations

import json
from typing import Any

import pytest

from review_watch import post
from review_watch.gateway import Outcome, Result
from review_watch.store import StoreCorrupt
from tests.schema_helpers import errors as schema_errors
from tests.schema_helpers import load_schema

PLAN = "b" * 64
HEAD = "a" * 40
NOW = "2026-11-29T12:00:00.000000Z"


def ok_doc(**kw: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "pr": "github.com/acme/widgets#1",
        "dry_run": False,
        "plan_sha256": PLAN,
        "review_id": "gh:r:R_1",
        "posted_inline": ["f1"],
        "moved": [],
        "already_posted": False,
        "warnings": [],
        "reanchored_draft": None,
    }
    doc.update(kw)
    return doc


def exited(code: int, doc: Any) -> Result:
    text = doc if isinstance(doc, str) else json.dumps(doc)
    return Result(("pr-comment",), Outcome.EXITED, code, text)


def failure(
    exit_code: int, code: str, *, reason: str | None = None, landed: Any = None, retry: Any = None
) -> Result:
    err: dict[str, Any] = {"code": code, "message": "m"}
    if reason is not None:
        err["reason"] = reason
    if exit_code == 12:
        err["landed"], err["retry"] = landed, retry
    return exited(exit_code, {"error": err})


def reply(result: Result, *, dry: bool = False) -> post.Reply:
    return post.parse_reply(result, dry=dry, plan=None if dry else PLAN)


# --- the table of Post intent and recovery, one test row each ----------------------------------

ROWS = [
    # (name, result, first_call, kind, warning, stale)
    ("exit 0", exited(0, ok_doc()), True, "posted", None, None),
    ("exit 0 already_posted", exited(0, ok_doc(already_posted=True)), False, "posted", None, None),
    ("exit 0 on a later call", exited(0, ok_doc()), False, "posted", None, None),
    (
        "quick_action_ran",
        failure(12, "quick_action_ran", landed=True, retry="none"),
        True,
        "posted",
        "quick_action_ran",
        None,
    ),
    (
        "approved_stale_head",
        failure(12, "approved_stale_head", landed=True, retry="none"),
        False,
        "posted",
        "approved_stale_head",
        None,
    ),
    (
        "forgectl audit_failed landed",
        failure(12, "audit_failed", landed=True, retry="none"),
        True,
        "posted",
        "audit_failed",
        None,
    ),
    ("exit 2 first", failure(2, "invalid_draft"), True, "back", None, None),
    ("exit 20 first", failure(20, "refused", reason="plan_changed"), True, "back", None, None),
    (
        "stale_head first",
        failure(20, "refused", reason="stale_head"),
        True,
        "back",
        None,
        "stale_head",
    ),
    (
        "stale_base first",
        failure(20, "refused", reason="stale_base"),
        True,
        "back",
        None,
        "retargeted",
    ),
    (
        "same_command first",
        failure(12, "rate_limited", landed=False, retry="same_command"),
        True,
        "back",
        None,
        None,
    ),
    ("exit 2 later", failure(2, "invalid_draft"), False, "stays", None, None),
    ("exit 20 later", failure(20, "refused", reason="stale_head"), False, "stays", None, None),
    (
        "same_command later",
        failure(12, "rate_limited", landed=False, retry="same_command"),
        False,
        "stays",
        None,
        None,
    ),
    (
        "outcome_unknown",
        failure(12, "outcome_unknown", landed=None, retry="same_command"),
        True,
        "stays",
        None,
        None,
    ),
    (
        "gitlab outcome_partial",
        failure(12, "outcome_partial", landed=True, retry="same_command"),
        True,
        "stays",
        None,
        None,
    ),
    (
        "new_key",
        failure(12, "outcome_partial", landed=False, retry="new_key"),
        True,
        "stays",
        None,
        None,
    ),
    (
        "retry none landed false",
        failure(12, "host_rejected", reason=None, landed=False, retry="none"),
        True,
        "stays",
        None,
        None,
    ),
    ("exit 1", failure(1, "internal"), True, "stays", None, None),
    ("exit 10", failure(10, "not_found"), True, "stays", None, None),
    ("exit 11", failure(11, "vetoed"), True, "stays", None, None),
    ("exit 13 escalated", failure(13, "escalated"), True, "stays", None, None),
    ("exit 13 confirmation", failure(13, "confirmation_required"), True, "stays", None, None),
]


@pytest.mark.parametrize(
    ("result", "first", "kind", "warning", "stale"),
    [r[1:] for r in ROWS],
    ids=[r[0] for r in ROWS],
)
def test_the_result_table(
    result: Result, first: bool, kind: str, warning: str | None, stale: str | None
) -> None:
    verdict = post.classify(reply(result), first_call=first)
    assert (verdict.kind, verdict.warning, verdict.stale) == (kind, warning, stale)


@pytest.mark.parametrize("outcome", [Outcome.TIMEOUT, Outcome.CANCELLED, Outcome.OUTPUT_TOO_LARGE])
@pytest.mark.parametrize("first", [True, False])
def test_a_lost_answer_never_leaves_posting(outcome: Outcome, first: bool) -> None:
    r = reply(Result(("pr-comment",), outcome, None))
    assert post.classify(r, first_call=first).kind == "stays"
    assert post.post_error_doc(r, NOW)["code"] == "outcome_unknown"


def test_a_program_that_never_ran_landed_nothing() -> None:
    r = reply(Result(("pr-comment",), Outcome.NOT_FOUND, None))
    assert not r.started
    assert post.classify(r, first_call=True).kind == "back"
    assert post.classify(r, first_call=False).kind == "stays"
    err = post.post_error_doc(r, NOW)
    assert (err["code"], err["landed"], err["retry"]) == ("tool_missing", False, "same_command")


def test_closure_check_follows_exit_10_and_not_open() -> None:
    assert post.classify(reply(failure(10, "not_found")), first_call=True).closure_check
    not_open = failure(20, "refused", reason="not_open")
    assert post.classify(reply(not_open), first_call=True).closure_check
    assert not post.classify(reply(failure(11, "vetoed")), first_call=True).closure_check


# --- fail closed on anything off-contract -------------------------------------------------------


@pytest.mark.parametrize(
    "result",
    [
        exited(0, "not json"),
        exited(0, "[]"),
        exited(0, "NaN"),
        exited(0, ok_doc(dry_run=True)),
        exited(0, ok_doc(plan_sha256="c" * 64)),  # a plan other than the one bound
        exited(0, ok_doc(plan_sha256="XYZ")),
        exited(0, ok_doc(review_id="has space")),
        exited(0, ok_doc(review_id=7)),
        exited(0, ok_doc(posted_inline="f1")),
        exited(0, ok_doc(posted_inline=["a b"])),
        exited(0, ok_doc(moved=[{"id": "f1"}])),
        exited(0, ok_doc(warnings=["Bad Warning"])),
        exited(0, ok_doc(already_posted="yes")),
        exited(12, "garbage"),
        exited(12, {"error": "x"}),
        exited(12, {"error": {"code": "mystery", "message": "m", "landed": True, "retry": "none"}}),
        exited(12, {"error": {"code": "rate_limited", "message": "m"}}),  # no landed or retry
        exited(
            12, {"error": {"code": "rate_limited", "message": "m", "landed": False, "retry": None}}
        ),
        exited(
            12, {"error": {"code": "rate_limited", "message": "m", "landed": False, "retry": "x"}}
        ),
        exited(2, {"error": {"code": "rate_limited", "message": "m"}}),  # a code of another exit
        exited(20, {"error": {"code": "refused", "message": "m"}}),  # no reason
        exited(20, {"error": {"code": "refused", "message": "m", "reason": "not-a-reason"}}),
        exited(11, {"error": {"code": "vetoed", "message": "m", "landed": True}}),
        exited(7, {"error": {"code": "internal", "message": "m"}}),
        exited(99, ""),
        Result(("pr-comment",), Outcome.EXITED, -9, ""),
    ],
)
def test_an_off_contract_answer_is_malformed_and_stays_posting(result: Result) -> None:
    r = reply(result)
    assert r.malformed and not r.ok
    for first in (True, False):
        assert post.classify(r, first_call=first).kind == "stays"


def test_a_malformed_answer_is_never_a_refusal_that_returns_the_round() -> None:
    bad = exited(20, {"error": {"code": "refused", "message": "m", "reason": "bogus_reason"}})
    assert post.classify(reply(bad), first_call=True).kind == "stays"


def test_the_code_set_equals_the_pinned_schema() -> None:
    enum = load_schema("defs")["$defs"]["pr_comment_error_code"]["enum"]
    assert post.ERROR_CODES == frozenset(enum)


def test_a_dry_run_document_needs_its_plan() -> None:
    plan = {"plan_sha256": PLAN, "bodies": [{"role": "body", "text": "x", "bytes": 1}]}
    doc = ok_doc(dry_run=True, plan=plan)
    assert reply(exited(0, doc), dry=True).ok
    assert reply(exited(0, {**doc, "plan": None}), dry=True).malformed
    assert reply(exited(0, {**doc, "plan": {**plan, "plan_sha256": "c" * 64}}), dry=True).malformed
    assert reply(
        exited(0, {**doc, "plan": {**plan, "bodies": [{"role": "b"}]}}), dry=True
    ).malformed


# --- the stored post_error and the CLI error ------------------------------------------------------


def test_post_error_validates_against_its_schema() -> None:
    for result in (
        failure(12, "outcome_unknown", landed=None, retry="same_command"),
        failure(20, "refused", reason="stale_head"),
        failure(12, "rate_limited", landed=False, retry="same_command"),
        Result(("pr-comment",), Outcome.TIMEOUT, None),
        Result(("pr-comment",), Outcome.NOT_FOUND, None),
    ):
        doc = post.post_error_doc(reply(result), NOW)
        assert schema_errors(doc, "defs", "post_error") == []


@pytest.mark.parametrize(
    ("result", "code", "exit_code"),
    [
        (failure(2, "approve_conflicts_event"), "usage", 2),
        (failure(10, "not_found"), "not_found", 10),
        (failure(11, "vetoed"), "vetoed", 11),
        (failure(13, "escalated"), "escalated", 13),
        (failure(13, "confirmation_required"), "confirmation_required", 13),
        (failure(20, "refused", reason="plan_changed"), "refused", 20),
        (failure(12, "rate_limited", landed=False, retry="same_command"), "failed", 12),
        (failure(1, "internal"), "internal", 1),
    ],
)
def test_every_exit_passes_through_with_its_fields(
    result: Result, code: str, exit_code: int
) -> None:
    err = post.reply_error(reply(result))
    assert (err.code, err.exit_code) == (code, exit_code)
    body = err.envelope()["error"]
    assert body["lower_tool"] == "pr-comment" and body["lower_code"] == reply(result).code


def test_exit_12_keeps_landed_and_retry_and_names_lower_failed() -> None:
    r = reply(failure(12, "outcome_partial", landed=True, retry="same_command"))
    body = post.reply_error(r, state="posting").envelope()["error"]
    assert body["reason"] == "lower_failed" and body["landed"] is True
    assert body["retry"] == "same_command" and body["details"]["state"] == "posting"


def test_a_lost_answer_is_lower_failed_with_the_outcome_as_code() -> None:
    body = post.reply_error(reply(Result(("pr-comment",), Outcome.TIMEOUT, None))).envelope()
    assert body["error"]["reason"] == "lower_failed" and body["error"]["lower_code"] == "timeout"


# ------------------------------------------------------------------------------------------------


def intent(**kw: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "revision": 1,
        "revision_sha256": "d" * 64,
        "approve": False,
        "reanchor_to": None,
        "actor": "human:me",
        "decision_ids": [],
        "plan_sha256": PLAN,
        "automatic": False,
        "uncertain": False,
        "attempts": 1,
        "call_started_at": NOW,
        "started_at": NOW,
    }
    doc.update(kw)
    return doc


def test_an_intent_round_trips_and_matches_its_schema() -> None:
    doc = intent(decision_ids=["gd-1"], reanchor_to=HEAD)
    parsed = post.Intent.parse(json.dumps(doc))
    assert parsed.doc() == doc and schema_errors(doc, "defs", "post_intent") == []
    assert post.Intent.parse(parsed.text()) == parsed


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "not json",
        "[]",
        json.dumps({**intent(), "extra": 1}),
        json.dumps({k: v for k, v in intent().items() if k != "attempts"}),
        json.dumps(intent(attempts=0)),
        json.dumps(intent(attempts=True)),
        json.dumps(intent(revision_sha256="x")),
        json.dumps(intent(actor="root")),
        json.dumps(intent(reanchor_to="short")),
        json.dumps(intent(decision_ids=["a b"])),
        json.dumps(intent(decision_ids=["a"] * 17)),
        json.dumps(intent(call_started_at="yesterday")),
        json.dumps(intent(approve="yes")),
    ],
)
def test_a_damaged_intent_is_store_corrupt(bad: Any) -> None:
    with pytest.raises(StoreCorrupt):
        post.Intent.parse(bad)


def test_the_wait_is_630_seconds_from_the_start_of_the_call() -> None:
    i = post.Intent.parse(json.dumps(intent()))
    assert i.wait_left("2026-11-29T12:00:00.000000Z") == 630
    assert i.wait_left("2026-11-29T12:10:29.000000Z") == pytest.approx(1)
    assert i.wait_left("2026-11-29T12:10:30.000000Z") == 0
    assert i.wait_left("garbage") == 630  # a damaged clock waits the full time


# ------------------------------------------------------------------------------------------------


def test_the_dry_run_and_post_argv_are_the_interface_table(tmp_path: Any) -> None:
    f = tmp_path / "d.json"
    dry = post.review_args(
        "github.com/acme/widgets#1", f, actor="human:me", expected_head=HEAD, approve=True,
        reanchor_to="c" * 40, decision_ids=["gd-1"],
    )  # fmt: skip
    assert dry == [
        "review", "github.com/acme/widgets#1", "--draft-file", str(f), "--dry-run",
        "--reanchor-to", "c" * 40, "--approve", "--actor", "human:me", "--decision-id=gd-1",
        "--expected-head", HEAD, "--json",
    ]  # fmt: skip
    write = post.review_args(
        "github.com/acme/widgets#1", f, actor="auto:review-watch", expected_head=HEAD, plan=PLAN,
        override="pr-comment",
    )  # fmt: skip
    assert write == [
        "review", "github.com/acme/widgets#1", "--draft-file", str(f), "--actor",
        "auto:review-watch", "--expected-head", HEAD, "--yes", "--expect-plan", PLAN,
        "--override-escalation=pr-comment", "--json",
    ]  # fmt: skip
    assert "--expected-base" not in dry + write


@pytest.mark.parametrize(
    "kw",
    [
        {"actor": "--yes"},
        {"actor": "root"},
        {"expected_head": "HEAD"},
        {"expected_head": "-" + "a" * 39},
        {"reanchor_to": "--approve"},
        {"plan": "--yes"},
        {"decision_ids": ["a b"]},
        {"override": "root"},
    ],
)
def test_no_value_can_become_an_option(tmp_path: Any, kw: dict[str, Any]) -> None:
    base: dict[str, Any] = {"actor": "human:me", "expected_head": HEAD}
    with pytest.raises(ValueError):
        post.review_args("github.com/acme/widgets#1", tmp_path / "d.json", **{**base, **kw})


def test_a_relative_draft_path_is_refused() -> None:
    from pathlib import Path

    with pytest.raises(ValueError):
        post.review_args("github.com/acme/widgets#1", Path("d.json"), actor="human:me",
                         expected_head=HEAD)  # fmt: skip


def test_a_decision_id_with_a_leading_dash_is_one_token() -> None:
    from pathlib import Path

    args = post.review_args("github.com/acme/widgets#1", Path("/x/d.json"), actor="auto:a",
                            expected_head=HEAD, decision_ids=["-gd"])  # fmt: skip
    assert "--decision-id=-gd" in args and "-gd" not in args


# ------------------------------------------------------------------------------------------------


def dry_doc(text: str, *, role: str = "body", **kw: Any) -> dict[str, Any]:
    plan = {
        "plan_sha256": PLAN,
        "bodies": [{"role": role, "text": text, "bytes": len(text.encode())}],
        "inline_comments": [],
        "commands": [],
        "follow_ups": [],
    }
    return {"pr": "github.com/acme/widgets#1", "event": "comment", "plan_sha256": PLAN,
            "plan": plan, **kw}  # fmt: skip


def view(doc: dict[str, Any], **kw: Any) -> list[str]:
    args: dict[str, Any] = {
        "round_id": "rw-aaaaaaaa#1", "approve": False, "origin": "human", "actor": "human:me",
        "head": HEAD, "reanchor_to": None,
    }  # fmt: skip
    return post.plan_lines(doc, **{**args, **kw})


def test_a_10_kib_body_is_printed_whole_with_its_byte_count() -> None:
    text = "".join(f"line {i:04d} " + "x" * 40 + "\n" for i in range(220))
    assert len(text) > 10 * 1024
    lines = view(dry_doc(text))
    printed = "\n".join(line[4:] for line in lines if line.startswith("  | "))
    assert printed == text
    assert any(f"({len(text.encode())} bytes)" in line for line in lines)
    assert not any("..." in line or "…" in line for line in lines)


def test_untrusted_text_is_visible_marks_and_stays_one_line_each() -> None:
    nasty = "evil ‮ txt \x1b[31m \x85   end \r\n next"
    lines = view(dry_doc(nasty, role="inline:f1"), reanchor_to=HEAD)
    joined = "\n".join(lines)
    assert "<U+202E>" in joined and "<U+001B>" in joined and "<U+0085>" in joined
    assert "<U+2028>" in joined and "<U+000D>" in joined
    for line in lines:
        assert "‮" not in line and "\x1b" not in line and "\r" not in line
        assert "\n" not in line


def test_the_first_line_states_approve_and_origin() -> None:
    plain = view(dry_doc("x"))
    assert plain[0] == "approve: no  origin: human"
    intent_view = view(dry_doc("x"), approve=True, origin="automatic_intent")
    assert intent_view[0] == "approve: yes  origin: automatic intent"


def test_moved_unanchored_and_neutralized_are_listed() -> None:
    doc = dry_doc(
        "x",
        moved=[{"id": "f2", "reason": "changed"}],
        mentions_neutralized=["bob"],
        neutralized_lines=2,
        markers_removed=1,
        warnings=["body_thread_unresolved"],
        reanchored_draft={
            "unanchored": [
                {
                    "finding": {"id": "f3", "path": "a.py"},
                    "head_sha": HEAD,
                    "reason": "file_removed",
                }
            ]
        },
    )
    text = "\n".join(view(doc))
    assert "f2 (changed)" in text and "f3 (file_removed)" in text
    assert "neutralized: 2 line(s), 1 marker(s), 1 mention(s) (bob)" in text
    assert "warnings: body_thread_unresolved" in text


def test_a_malformed_unanchored_entry_does_not_break_the_view() -> None:
    doc = dry_doc(
        "x",
        reanchored_draft={
            "unanchored": [None, {"finding": "f1", "reason": "x"}, {"reason": "r"}, {"finding": {}}]
        },
    )
    assert view(doc)


def test_a_hostile_non_string_field_does_not_break_the_view() -> None:
    doc = dry_doc("x")
    doc["plan"]["bodies"].append({"role": 5, "text": 7, "bytes": None})
    doc["plan"]["bodies"].append("not a dict")
    doc["moved"] = [None, {"id": 1, "reason": ["a"]}]
    assert view(doc)


# --- round 1 review: parse_reply robustness ----------------------------------------------------


def raw_error(exit_code: int, **err: Any) -> Result:
    return exited(exit_code, {"error": {"message": "m", **err}})


@pytest.mark.parametrize(
    "result",
    [
        raw_error(12, code="rate_limited", landed=False, retry=["same_command"]),
        raw_error(12, code="rate_limited", landed=False, retry={"a": 1}),
        raw_error(12, code=["rate_limited"], landed=False, retry="same_command"),
        raw_error(2, code={"x": 1}),
        raw_error(20, code="refused", reason=["stale_head"]),
        raw_error(12, code="rate_limited", landed=[], retry="same_command"),
        raw_error(12, code="rate_limited", landed=False, retry="same_command", retry_after=10**400),
        # booleans only: 1 and 0 are not true and false
        raw_error(12, code="rate_limited", landed=0, retry="same_command"),
        raw_error(12, code="quick_action_ran", landed=1, retry="none"),
        exited(0, ok_doc(already_posted=1)),
        exited(0, ok_doc(already_posted=0)),
        exited(0, '{"error": {"code": "rate_limited", "message": "m", "retry_after": 1e999}}'),
    ],
)
def test_a_hostile_error_envelope_is_a_lost_answer_not_a_crash(result: Result) -> None:
    r = reply(result)
    assert r.malformed and not r.ok
    for first in (True, False):
        assert post.classify(r, first_call=first).kind == "stays"


def test_a_warning_is_judged_by_the_pinned_pattern_not_a_length() -> None:
    long_code = "a" + "b" * 100
    r = reply(exited(0, ok_doc(warnings=[long_code])))
    assert r.ok and r.doc is not None and r.doc["warnings"] == [long_code]
    assert reply(exited(0, ok_doc(warnings=["Bad"]))).malformed


@pytest.mark.parametrize("text", ["Infinity", "-Infinity", "NaN", "1e999", "-1e999"])
def test_a_non_finite_number_in_a_dry_run_is_a_malformed_answer(text: str) -> None:
    plan = '{"plan_sha256": "' + PLAN + '", "bodies": [{"role": "b", "text": "x", "bytes": '
    plan += text + "}]}"
    body = '{"dry_run": true, "plan_sha256": "' + PLAN + '", "plan": ' + plan + "}"
    assert reply(exited(0, body), dry=True).malformed


# --- round 1 review: the (landed, retry) pair of an exit 12 ------------------------------------

_ALLOWED = [
    ("tool_missing", False, "same_command"),
    ("network_error", False, "same_command"),
    ("host_rejected", False, "same_command"),
    ("host_rejected", False, "none"),
    ("lower_contract_mismatch", False, "same_command"),
    ("audit_failed", True, "none"),
    ("audit_failed", False, "same_command"),
    ("audit_failed", None, "same_command"),
    ("audit_failed", False, "none"),
    ("audit_failed", None, "none"),
    ("outcome_unknown", None, "same_command"),
    ("outcome_partial", True, "same_command"),
    ("outcome_partial", False, "same_command"),
    ("outcome_partial", False, "new_key"),
    ("quick_action_ran", True, "none"),
    ("approved_stale_head", True, "none"),
]
_FORBIDDEN = [
    ("outcome_unknown", False, "same_command"),
    ("outcome_unknown", True, "none"),
    ("outcome_unknown", None, "none"),
    ("tool_missing", True, "none"),
    ("network_error", True, "none"),
    ("network_error", None, "same_command"),
    ("rate_limited", False, "none"),
    ("rate_limited", False, "new_key"),
    ("host_rejected", True, "none"),
    ("host_rejected", False, "new_key"),
    ("quick_action_ran", False, "same_command"),
    ("quick_action_ran", True, "same_command"),
    ("approved_stale_head", None, "none"),
    ("outcome_partial", None, "same_command"),
    ("outcome_partial", True, "none"),
    ("audit_failed", True, "same_command"),
    ("lower_contract_mismatch", True, "new_key"),
]


@pytest.mark.parametrize(("code", "landed", "retry"), _ALLOWED)
def test_a_pair_the_contract_allows_is_read(code: str, landed: Any, retry: str) -> None:
    r = reply(failure(12, code, landed=landed, retry=retry))
    assert not r.malformed and r.code == code


@pytest.mark.parametrize(("code", "landed", "retry"), _FORBIDDEN)
def test_a_pair_the_contract_forbids_is_a_lost_answer(code: str, landed: Any, retry: str) -> None:
    r = reply(failure(12, code, landed=landed, retry=retry))
    assert r.malformed
    for first in (True, False):
        assert post.classify(r, first_call=first).kind == "stays"


def test_a_first_call_outcome_unknown_with_landed_false_is_not_definitive() -> None:
    r = reply(failure(12, "outcome_unknown", landed=False, retry="same_command"))
    assert post.classify(r, first_call=True).kind == "stays"


def test_every_documented_code_has_an_allowed_pair() -> None:
    assert set(post.PAIRS_BY_CODE) == set(post._CODES_BY_EXIT[12])  # pyright: ignore
