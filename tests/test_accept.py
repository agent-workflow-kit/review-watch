"""``accept`` (#31) through the real CLI, the fake pr-comment and the fake forgectl."""

from __future__ import annotations

import hashlib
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

from review_watch import cli, gateway
from review_watch.gateway import Call, Result
from review_watch.store import Store
from tests import fakes_pr_comment as fpc
from tests.faketools import Toolbox
from tests.finalize_harness import PR1
from tests.post_harness import H1, H2, HUMAN, PEnv, make_penv
from tests.schema_helpers import assert_valid
from tests.schema_helpers import errors as schema_errors

OLD = "2020-01-01T00:00:00.000000Z"


@pytest.fixture
def w(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[PEnv]:
    env = make_penv(tmp_path, fake_tools, monkeypatch, capsys)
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


def write_fault(**kw: Any) -> dict[str, Any]:
    return fpc.fault(command="review", mode="write", nth=1, **kw)


def to_posting(
    w: PEnv,
    *,
    automatic: bool = False,
    approve: bool = False,
    actor: str = HUMAN,
    decision_ids: tuple[str, ...] = (),
    attempts: int = 1,
    started: str = OLD,
    uncertain: bool = True,
    reanchor_to: str | None = None,
    post_error: dict[str, Any] | None = None,
    plan: str | None = "f" * 64,
) -> None:
    """The round as an interrupted post leaves it."""
    with Store.open(w.root) as s:
        rev = s.list_revisions(w.rid)[-1]
    intent = {
        "revision": rev.n,
        "revision_sha256": rev.sha256,
        "approve": approve,
        "reanchor_to": reanchor_to,
        "actor": actor,
        "decision_ids": list(decision_ids),
        "plan_sha256": plan,
        "automatic": automatic,
        "uncertain": uncertain,
        "attempts": attempts,
        "call_started_at": started,
        "started_at": started,
    }
    w.sql(
        "UPDATE rounds SET state = 'posting', post_intent = ?, post_error = ? WHERE id = ?",
        json.dumps(intent),
        None if post_error is None else json.dumps(post_error),
        w.rid,
    )


def error_doc(code: str = "outcome_unknown", **kw: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "exit_code": 12,
        "code": code,
        "reason": None,
        "landed": None,
        "retry": "same_command",
        "at": OLD,
    }
    doc.update(kw)
    return doc


def reason(out: dict[str, Any]) -> tuple[str, str | None]:
    return out["error"]["code"], out["error"].get("reason")


def post_calls(w: PEnv) -> list[Any]:
    return [c for c in w.review_calls() if c.extra.get("mode") == "write"]


def argv_value(argv: tuple[str, ...], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


# --- the golden result and the call --------------------------------------------------------------


def test_a_human_accept_posts_and_the_result_validates(w: PEnv) -> None:
    code, out = w.accept("--yes")
    assert code == 0, out
    assert_valid(out, "cli/accept")
    assert out["automatic"] is False and out["reanchored"] is False and out["outcomes"] == []
    assert out["post"]["review_id"] == "gh:r:R_1" and out["post"]["already_posted"] is False
    rnd = out["round"]
    assert rnd["state"] == "posted" and rnd["post"] == out["post"]
    assert rnd["post_intent"]["attempts"] == 1 and rnd["post_intent"]["actor"] == HUMAN
    assert rnd["post_intent"]["plan_sha256"] == out["post"]["plan_sha256"]
    row = w.row()
    assert row["state"] == "posted" and row["posted_at"] and row["post_error"] is None
    with Store.open(w.root) as s:
        assert s.conn.execute("SELECT state FROM items WHERE id = ?", (w.item,)).fetchone()[0] == (
            "posted"
        )


def test_the_post_call_argv_pins_the_head_and_the_plan_and_carries_no_text(w: PEnv) -> None:
    code, out = w.accept("--yes")
    assert code == 0
    (dry,) = w.dry_runs()
    (write,) = w.writes()
    sha = out["post"]["plan_sha256"]
    assert "--dry-run" in dry.argv and "--dry-run" not in write.argv
    assert argv_value(write.argv, "--expected-head") == H1
    assert argv_value(write.argv, "--expect-plan") == sha and "--yes" in write.argv
    assert argv_value(write.argv, "--actor") == HUMAN
    assert "--expected-base" not in write.argv and "--reanchor-to" not in write.argv
    assert not [a for a in write.argv if a.startswith("--decision-id")]
    # neither the draft's text nor anything of it is in argv or environment
    for call in (dry, write):
        blob = " ".join(call.argv) + " ".join(f"{k}={v}" for k, v in call.env.items())
        assert "A review." not in blob and "Consider this." not in blob


def test_the_posted_file_is_exactly_the_stored_revision(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, bool, int]] = []
    real = gateway._spawn  # pyright: ignore[reportPrivateUsage]

    def backend(call: Call) -> Result:
        if "--draft-file" in call.argv:
            path = Path(call.argv[call.argv.index("--draft-file") + 1])
            data = path.read_bytes()
            seen.append(
                (hashlib.sha256(data).hexdigest(), "--dry-run" in call.argv, path.stat().st_mode)
            )
            assert path.is_absolute() and path.parent.name == "tmp"
        return real(call)

    with gateway.use_backend(backend):
        code, _ = w.accept("--yes")
    assert code == 0
    with Store.open(w.root) as s:
        stored = s.list_revisions(w.rid)[-1].sha256
    assert [h for h, _, _ in seen] == [stored, stored]
    assert all(mode & 0o777 == 0o600 for _, _, mode in seen)
    assert not list((w.root / "tmp").glob("post-*"))  # the files are removed


def test_the_audit_pair_and_the_post_hook(w: PEnv) -> None:
    code, out = w.accept("--yes", "--decision-id=gd-1")
    assert code == 0
    records = w.audit()
    assert [r["phase"] for r in records] == ["attempted", "outcome"]
    for r in records:
        assert_valid(r, "audit")
    first, last = records
    assert first["attempt_id"] == last["attempt_id"] and first["action"] == "accept"
    assert first["actor"] == HUMAN and first["decision_id"] == ["gd-1"]
    assert first["target"] == PR1 and first["result"] is None
    inputs = first["inputs"]
    assert inputs["round"] == w.rid and inputs["head_sha"] == H1
    assert inputs["plan_sha256"] == out["post"]["plan_sha256"]
    assert inputs["actor_source"] == "flag" and inputs["stdin_tty"] is False
    with Store.open(w.root) as s:
        assert inputs["draft_sha256"] == s.list_revisions(w.rid)[0].sha256
    assert inputs["config_sha256"] == w.f.loaded.sha256 and inputs["draft_id"] == fpc.DRAFT_ID
    assert last["result"]["status"] == "ok" and last["result"]["review_id"] == "gh:r:R_1"
    (hook,) = w.outbox("post-post")
    body = hook.payload
    assert body["actor"] == HUMAN and body["decision_ids"] == ["gd-1"]
    assert body["review_id"] == "gh:r:R_1" and body["automatic"] is False
    assert body["reanchored"] is False and body["edited"] is False
    assert w.pc.calls[-1].argv.count("--decision-id=gd-1") == 1


def test_an_edited_round_posts_the_edited_revision_and_says_so(w: PEnv, tmp_path: Path) -> None:
    with Store.open(w.root) as s:
        doc = json.loads(s.get_revision(w.rid, 1))
    doc["body"] = "An edited summary."
    path = tmp_path / "edit.json"
    path.write_text(json.dumps(doc))
    code, out, _ = w.cli("edit", w.rid, "--draft-file", str(path), "--actor", HUMAN, "--json")
    assert code == 0, out
    code, out2 = w.accept("--yes")
    assert code == 0
    with Store.open(w.root) as s:
        sha = s.list_revisions(w.rid)[-1].sha256
    assert w.row()["post_intent"].count(sha) == 1 and w.row()["edited"] == 1
    (hook,) = w.outbox("post-post")
    assert hook.payload["edited"] is True
    assert out2["round"]["revision"] == 2


# ------------------------------------------------------------------------------------------------


def test_the_dry_run_prints_the_plan_and_changes_nothing(w: PEnv) -> None:
    code, out = w.accept("--dry-run")
    assert code == 0, out
    assert_valid(out, "cli/accept-dry-run")
    assert (out["dry_run"], out["approve"], out["origin"]) == (True, False, "human")
    assert out["round"] == w.rid and out["plan"]["plan_sha256"] == out["plan_sha256"]
    assert w.row()["state"] == "drafted" and w.row()["post_intent"] is None
    assert not w.writes() and w.audit() == []


def test_the_human_plan_view_has_every_posted_string(w: PEnv) -> None:
    code, (text, _) = w.accept("--dry-run", json_out=False)
    assert code == 0
    lines = text.splitlines()
    assert lines[0] == "approve: no  origin: human"
    assert any(line.startswith("plan_sha256: ") for line in lines)
    assert "A review." in text and "Consider this." in text
    assert "--- body (" in text and "--- inline:" in text or "bytes)" in text


def test_a_10_kib_finding_is_printed_whole(w: PEnv, tmp_path: Path) -> None:
    body = "".join(f"row {i:04d} {'y' * 40}\n" for i in range(240))
    assert len(body) > 10 * 1024
    with Store.open(w.root) as s:
        doc = json.loads(s.get_revision(w.rid, 1))
    doc["findings"][0]["body"] = body
    path = tmp_path / "big.json"
    path.write_text(json.dumps(doc))
    code, out, err = w.cli("edit", w.rid, "--draft-file", str(path), "--actor", HUMAN, "--json")
    assert code == 0, (out, err)
    code, (text, _) = w.accept("--dry-run", json_out=False)
    assert code == 0
    for i in (0, 120, 239):
        assert f"row {i:04d} {'y' * 40}" in text
    assert "..." not in text and "…" not in text


def test_without_a_terminal_and_without_yes_it_exits_13_and_records_nothing(w: PEnv) -> None:
    code, out = w.accept()
    assert code == 13 and reason(out) == ("confirmation_required", "confirmation_required")
    assert w.row()["state"] == "drafted" and w.row()["post_intent"] is None
    assert not w.writes() and w.audit() == []


def test_a_terminal_asks_once_and_a_yes_posts(w: PEnv, tty: Callable[[str], None]) -> None:
    code, out = w.accept()
    assert code == 0, out
    assert w.row()["state"] == "posted"


def test_a_declined_prompt_posts_nothing(w: PEnv, tty: Callable[[str], None]) -> None:
    tty("n\n")
    code, out = w.accept()
    assert code == 13 and out["error"]["code"] == "confirmation_required"
    assert w.row()["state"] == "drafted" and not w.writes()


def test_expect_plan_without_yes_is_usage(w: PEnv) -> None:
    code, out = w.accept("--expect-plan", "a" * 64)
    assert code == 2 and out["error"]["code"] == "usage"
    assert not w.review_calls()


def test_a_plan_other_than_the_expected_one_is_refused(w: PEnv) -> None:
    code, out = w.accept("--yes", "--expect-plan", "a" * 64)
    assert code == 20 and reason(out) == ("refused", "plan_changed")
    assert len(out["error"]["details"]["plan_sha256"]) == 64
    assert w.row()["state"] == "drafted" and not w.writes()


def test_the_dry_run_hash_binds_the_post(w: PEnv) -> None:
    code, out = w.accept("--dry-run")
    code, posted = w.accept("--yes", "--expect-plan", out["plan_sha256"])
    assert code == 0 and posted["post"]["plan_sha256"] == out["plan_sha256"]


def test_a_draft_edited_between_the_plan_and_the_post_is_not_posted(
    w: PEnv, tmp_path: Path
) -> None:
    code, plan = w.accept("--dry-run")
    with Store.open(w.root) as s:
        doc = json.loads(s.get_revision(w.rid, 1))
    doc["body"] = "Changed after the plan was shown."
    path = tmp_path / "e.json"
    path.write_text(json.dumps(doc))
    assert w.cli("edit", w.rid, "--draft-file", str(path), "--actor", HUMAN)[0] == 0
    code, out = w.accept("--yes", "--expect-plan", plan["plan_sha256"])
    assert code == 20 and reason(out) == ("refused", "plan_changed")
    assert not w.writes()


def test_a_revision_edited_while_the_prompt_is_open_is_refused(
    w: PEnv, tmp_path: Path, tty: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store.open(w.root) as s:
        doc = json.loads(s.get_revision(w.rid, 1))
    doc["body"] = "Edited while the human was reading."
    path = tmp_path / "e.json"
    path.write_text(json.dumps(doc))

    class Edits(io.StringIO):
        def readline(self, *a: Any) -> str:  # the edit lands while the question is open
            assert w.cli("edit", w.rid, "--draft-file", str(path), "--actor", HUMAN)[0] == 0
            return "y\n"

    stdin = Edits()
    stdin.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdin", stdin)
    code, out = w.accept()
    assert code == 20 and reason(out) == ("refused", "revision_changed")
    assert not w.writes() and w.row()["state"] == "drafted"


# ------------------------------------------------------------------------------------------------


def test_accept_is_human_only(w: PEnv) -> None:
    for actor in ("auto:bot", None):
        code, out = w.accept("--yes", actor=actor)
        assert code == 13 and reason(out) == ("confirmation_required", "human_required")
    assert not w.review_calls() and w.row()["state"] == "drafted"


def test_an_unknown_id_wins_over_the_human_check(w: PEnv) -> None:
    code, out, _ = w.cli("accept", "rw-zzzzzzzz#1", "--actor", "auto:x", "--json")
    assert code == 10 and json.loads(out)["error"]["code"] == "not_found"


def test_human_check_wins_over_state(w: PEnv) -> None:
    w.sql("UPDATE rounds SET state = 'closed', closed_reason = 'pr_closed' WHERE id = ?", w.rid)
    code, out = w.accept(actor="auto:x")
    assert code == 13 and out["error"]["reason"] == "human_required"
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "not_drafted")


def test_an_item_id_accepts_its_latest_round(w: PEnv) -> None:
    code, out, _ = w.cli("accept", w.item, "--yes", "--actor", HUMAN, "--json")
    assert code == 0 and json.loads(out)["round"]["id"] == w.rid


def test_a_bad_override_scope_is_usage(w: PEnv) -> None:
    code, out = w.accept("--yes", "--override-escalation=root")
    assert code == 2 and out["error"]["code"] == "usage" and not w.review_calls()


def test_the_override_scope_reaches_the_write_and_the_audit(w: PEnv) -> None:
    code, _ = w.accept("--yes", "--override-escalation=pr-comment")
    assert code == 0
    (dry,) = w.dry_runs()
    (write,) = w.writes()
    assert "--override-escalation=pr-comment" in write.argv
    assert not [a for a in dry.argv if a.startswith("--override")]
    assert w.audit()[0]["inputs"]["override_escalation"] == "pr-comment"


@pytest.mark.parametrize(
    "state", ["queued", "running", "escalated", "posted", "failed", "rejected"]
)
def test_other_states_are_not_drafted(w: PEnv, state: str) -> None:
    extra = ", queue_reason = 'waiting_slot'" if state == "queued" else ""
    extra += ", escalation_kind = 'session'" if state == "escalated" else ""
    w.sql(f"UPDATE rounds SET state = ?{extra} WHERE id = ?", state, w.rid)
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "not_drafted")
    assert out["error"]["details"]["state"] == state


# ------------------------------------------------------------------------------------------------


def test_a_moved_head_marks_the_round_stale_and_refuses(w: PEnv) -> None:
    w.set_forge(head=H2)
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "stale_head")
    assert out["error"]["details"]["head_sha"] == H2
    row = w.row()
    assert (row["state"], row["stale_reason"], row["stale_head_sha"]) == ("stale", "stale_head", H2)
    assert not w.writes() and not w.dry_runs()
    attention = w.sent("post-attention")
    assert [a["reason"] for a in attention] == ["stale"]
    code, out = w.accept("--yes")  # stale without --reanchor: refused, no second attention
    assert code == 20 and reason(out) == ("refused", "stale_head")
    assert len(w.sent("post-attention")) == 1


def test_a_moved_base_marks_the_round_retargeted(w: PEnv) -> None:
    w.set_forge(base="release")
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "retargeted")
    assert (w.row()["state"], w.row()["stale_reason"]) == ("stale", "retargeted")
    code, out = w.accept("--yes", "--reanchor")  # a retargeted round cannot be re-anchored
    assert code == 20 and reason(out) == ("refused", "retargeted")
    assert not w.review_calls()


def test_reanchor_stores_the_reanchored_draft_and_posts_at_the_new_head(w: PEnv) -> None:
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(head=H2))
    code, out = w.accept("--yes", "--reanchor")
    assert code == 0, out
    assert_valid(out, "cli/accept")
    assert out["reanchored"] is True
    (write,) = w.writes()
    assert argv_value(write.argv, "--reanchor-to") == H2
    assert argv_value(write.argv, "--expected-head") == H2
    row = w.row()
    assert (row["state"], row["head_sha"], row["reanchored"], row["edited"]) == (
        "posted",
        H2,
        1,
        0,
    )
    with Store.open(w.root) as s:
        revs = s.list_revisions(w.rid)
        stored = json.loads(s.get_revision(w.rid, revs[-1].n))
    assert [r.kind for r in revs] == ["draft", "reanchor"] and revs[1].author == HUMAN
    assert row["revision"] == 2 and stored["anchor"]["head_sha"] == H2
    assert stored["draft_id"] == fpc.DRAFT_ID
    (hook,) = w.outbox("post-post")
    assert hook.payload["reanchored"] is True and hook.payload["edited"] is False
    assert w.outbox("post-attention") == []  # the stale step was transient: no attention


def test_reanchor_on_a_drafted_round_marks_it_stale_in_the_same_step(w: PEnv) -> None:
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(head=H2))
    states: list[str] = []
    real = gateway._spawn  # pyright: ignore[reportPrivateUsage]

    def backend(call: Call) -> Result:
        if "--dry-run" not in call.argv and "--draft-file" in call.argv:
            states.append(w.row()["state"])
        return real(call)

    with gateway.use_backend(backend):
        assert w.accept("--yes", "--reanchor")[0] == 0
    assert states == ["posting"]
    assert w.f.reasons(w.rid)[-3:] == ["head_moved", "reanchored", "post_landed"]


def test_reanchor_with_the_head_unchanged_is_a_plain_accept(w: PEnv) -> None:
    code, out = w.accept("--yes", "--reanchor")
    assert code == 0 and out["reanchored"] is False
    assert "--reanchor-to" not in post_calls(w)[0].argv


def test_a_stale_round_is_reanchored_with_the_flag(w: PEnv) -> None:
    w.set_forge(head=H2)
    assert w.accept("--yes")[0] == 20  # stale now
    w.set_pc(w.pc_world(head=H2))
    code, out = w.accept("--yes", "--reanchor")
    assert code == 0 and out["reanchored"] is True and w.row()["state"] == "posted"


def test_a_closed_pull_request_is_not_open_and_closes_the_item(w: PEnv) -> None:
    w.set_forge(state="closed")
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "not_open")
    assert w.row()["state"] == "closed" and not w.review_calls()
    with Store.open(w.root) as s:
        assert s.conn.execute("SELECT state FROM items").fetchone()[0] == "closed"


def test_a_forgectl_failure_is_lower_failed_and_changes_nothing(w: PEnv) -> None:
    w.forge.set_scenario({"version": "0.56.2", "hosts": {}, "prs": [], "files": {}, "faults": []})
    code, out = w.accept("--yes")
    assert code == 12 and out["error"]["lower_tool"] == "forgectl"
    assert w.row()["state"] == "drafted" and not w.review_calls()


# ------------------------------------------------------------------------------------------------


BACK = [
    ("rate_limited", 12, "same_command"),
    ("auth_required", 12, "same_command"),
    ("permission_denied", 12, "same_command"),
    ("network_error", 12, "same_command"),
    ("upstream_error", 12, "same_command"),
    ("unsupported_host_version", 12, "same_command"),
    ("wrong_host_response", 12, "same_command"),
    ("invalid_position_on_write", 12, "same_command"),
    ("tool_missing", 12, "same_command"),
    ("audit_unavailable", 12, "same_command"),
    ("state_unsafe", 12, "same_command"),
    ("lower_contract_mismatch", 12, "same_command"),
    ("host_rejected", 12, "same_command"),
]


@pytest.mark.parametrize(("name", "exit_code", "retry"), BACK, ids=[b[0] for b in BACK])
def test_a_clean_refusal_of_the_first_call_goes_back_to_drafted(
    w: PEnv, name: str, exit_code: int, retry: str
) -> None:
    w.set_pc(fpc.scenario(name) | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    code, out = w.accept("--yes")
    assert code == exit_code, out
    body = out["error"]
    assert body["lower_tool"] == "pr-comment" and body["landed"] is False and body["retry"] == retry
    row = w.row()
    assert row["state"] == "drafted" and row["post_intent"] is None
    err = json.loads(row["post_error"])
    assert schema_errors(err, "defs", "post_error") == []
    assert err["retry"] == retry and err["landed"] is False and err["exit_code"] == exit_code
    assert [r["phase"] for r in w.audit()] == ["attempted", "outcome"]
    assert w.audit()[1]["result"]["exit_code"] == exit_code
    assert not w.outbox("post-post") and not w.outbox("post-attention")


def test_a_refusal_of_the_first_call_goes_back_and_the_next_accept_works(w: PEnv) -> None:
    w.set_pc(w.pc_world(write_fault(error=fpc.error("refused", reason="plan_changed"))))
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "plan_changed")
    assert w.row()["state"] == "drafted"
    code, out = w.accept("--yes")  # the fault was for the first write only
    assert code == 0 and w.row()["state"] == "posted"


def test_pr_comment_seeing_a_pushed_head_marks_the_round_stale(w: PEnv) -> None:
    stale = fpc.error("refused", reason="stale_head", details={"head_sha": H2})
    w.set_pc(w.pc_world(write_fault(error=stale)))
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "stale_head")
    row = w.row()
    assert (row["state"], row["stale_reason"], row["stale_head_sha"]) == ("stale", "stale_head", H2)
    assert row["post_intent"] is None
    assert [o.payload["reason"] for o in w.outbox("post-attention")] == ["stale"]


def test_pr_comment_seeing_another_base_marks_the_round_retargeted(w: PEnv) -> None:
    w.set_pc(w.pc_world(write_fault(error=fpc.error("refused", reason="stale_base"))))
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "stale_base")
    row = w.row()
    assert (row["state"], row["stale_reason"]) == ("stale", "retargeted")


@pytest.mark.parametrize("name", ["quick_action_ran", "approved_stale_head", "audit_failed_posted"])
def test_a_landed_warning_posts_the_round_with_the_warning(w: PEnv, name: str) -> None:
    w.set_pc(fpc.scenario(name) | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    code, out = w.accept("--yes")
    assert code == 0, out
    assert_valid(out, "cli/accept")
    code_name = {"audit_failed_posted": "audit_failed"}.get(name, name)
    assert out["post"]["warnings"] == [code_name]
    assert out["post"]["review_id"] is None
    assert w.row()["state"] == "posted"
    assert not w.outbox("post-attention")  # a human is looking at the result
    assert w.audit()[1]["result"]["status"] == "ok"


@pytest.mark.parametrize(
    ("name", "exit_code", "code_name"),
    [
        ("vetoed", 11, "vetoed"),
        ("escalated", 13, "escalated"),
        ("escalated_by_forgectl", 13, "escalated"),
        ("outcome_unknown_lands", 12, "outcome_unknown"),
        ("outcome_unknown_lost", 12, "outcome_unknown"),
        ("host_rejected_leftover", 12, "host_rejected"),
        ("internal", 1, "internal"),
    ],
)
def test_everything_else_keeps_the_round_posting_and_uncertain(
    w: PEnv, name: str, exit_code: int, code_name: str
) -> None:
    w.set_pc(fpc.scenario(name) | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    code, out = w.accept("--yes")
    assert code == exit_code, out
    body = out["error"]
    assert body["lower_code"] == code_name and body["details"]["state"] == "posting"
    row = w.row()
    assert row["state"] == "posting" and json.loads(row["post_intent"])["uncertain"] is True
    assert json.loads(row["post_error"])["code"] == code_name
    assert schema_errors(json.loads(row["post_error"]), "defs", "post_error") == []
    assert schema_errors(json.loads(row["post_intent"]), "defs", "post_intent") == []
    assert w.row()["post_result"] is None and not w.outbox("post-post")


def test_a_veto_passes_its_hook_through(w: PEnv) -> None:
    w.set_pc(fpc.scenario("vetoed") | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    code, out = w.accept("--yes")
    assert code == 11 and out["error"]["hook"] == "pre-post"


def test_an_escalation_passes_who_escalated_through(w: PEnv) -> None:
    w.set_pc(fpc.scenario("escalated") | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    code, out = w.accept("--yes")
    assert code == 13 and out["error"]["escalated_by"] == "pr-comment"
    assert out["error"]["code"] == "escalated"


def test_a_lost_answer_that_landed_is_resolved_by_the_next_accept_as_already_posted(
    w: PEnv,
) -> None:
    w.set_pc(fpc.scenario("outcome_unknown_lands") | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    assert w.accept("--yes")[0] == 12
    assert w.row()["state"] == "posting"
    code, out = w.accept("--yes")  # inside the 630 s wait
    assert code == 20 and reason(out) == ("refused", "round_busy")
    assert len(post_calls(w)) == 1
    intent = w.intent()
    intent["call_started_at"] = OLD
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    code, out = w.accept("--yes")
    assert code == 0, out
    assert out["post"]["already_posted"] is True and out["post"]["review_id"] == "gh:r:R_1"
    assert w.row()["state"] == "posted"
    assert len(post_calls(w)) == 2
    records = w.audit()
    assert [r["phase"] for r in records] == ["attempted", "outcome"] * 2  # a pair per call
    assert records[1]["result"]["lower_code"] == "outcome_unknown"
    assert records[1]["result"]["status"] == "failed"
    assert records[3]["result"]["already_posted"] is True
    assert w.intent()["attempts"] == 2


def test_a_lost_answer_that_did_not_land_posts_for_real_on_the_second_call(w: PEnv) -> None:
    w.set_pc(fpc.scenario("outcome_unknown_lost") | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    assert w.accept("--yes")[0] == 12
    intent = w.intent()
    intent["call_started_at"] = OLD
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    code, out = w.accept("--yes")
    assert code == 0 and out["post"]["already_posted"] is False


def test_a_second_attempt_that_gets_a_refusal_stays_posting(w: PEnv) -> None:
    """Once an intent is uncertain only posted, rejected or closed can follow."""
    faults = (
        write_fault(error=fpc.error("outcome_unknown"), lands=True),
        fpc.fault(
            command="review", mode="write", nth=2,
            error=fpc.error("refused", reason="plan_changed"),
        ),
    )  # fmt: skip
    w.set_pc(w.pc_world(*faults))
    assert w.accept("--yes")[0] == 12
    intent = w.intent()
    intent["call_started_at"] = OLD
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "plan_changed")
    row = w.row()
    assert row["state"] == "posting" and json.loads(row["post_intent"])["uncertain"] is True
    assert json.loads(row["post_error"])["reason"] == "plan_changed"


def test_a_veto_on_the_retry_after_a_landed_write_keeps_posting(w: PEnv) -> None:
    w.set_pc(fpc.scenario("outcome_unknown_then_veto") | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    assert w.accept("--yes")[0] == 12
    to_old = w.intent() | {"call_started_at": OLD}
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(to_old), w.rid)
    code, _ = w.accept("--yes")
    assert code == 11 and w.row()["state"] == "posting"


# ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        {"stdout": "", "exit": 0},
        {"stdout": "not json", "exit": 0},
        {"stdout": json.dumps({"dry_run": False, "plan_sha256": "e" * 64}), "exit": 0},
        {"stdout": json.dumps({"error": {"code": "mystery", "message": "m"}}), "exit": 12},
        {"stdout": "", "exit": 12},
        {"stdout": "x" * 100, "exit": 99},
        {"stdout": "", "exit": 20},
    ],
    ids=[
        "empty ok",
        "text ok",
        "wrong shape ok",
        "unknown code",
        "empty 12",
        "exit 99",
        "empty 20",
    ],
)
def test_an_answer_off_the_contract_never_posts_and_never_goes_back(
    w: PEnv, raw: dict[str, Any]
) -> None:
    w.set_pc(w.pc_world(write_fault(raw=raw, lands=True)))
    code, out = w.accept("--yes")
    assert code != 0
    row = w.row()
    assert row["state"] == "posting" and row["post_result"] is None
    assert json.loads(row["post_intent"])["uncertain"] is True
    assert not w.outbox("post-post")


def test_a_review_id_with_a_space_in_an_ok_answer_is_not_posted(w: PEnv) -> None:
    w.set_pc(w.pc_world(write_fault(raw={"stdout": json.dumps({"dry_run": False}), "exit": 0})))
    assert w.accept("--yes")[0] != 0 and w.row()["state"] == "posting"


def test_a_dry_run_off_the_contract_is_a_contract_mismatch(w: PEnv) -> None:
    w.set_pc(
        w.pc_world(fpc.fault(command="review", mode="dry_run", raw={"stdout": "{}", "exit": 0}))
    )
    code, out = w.accept("--dry-run")
    assert code == 12 and reason(out) == ("failed", "lower_contract_mismatch")
    assert w.row()["state"] == "drafted"


def test_a_refused_dry_run_prints_only_the_envelope(w: PEnv) -> None:
    w.set_pc(w.pc_world(head=H2))
    code, out = w.accept("--dry-run")
    assert code == 20 and reason(out) == ("refused", "stale_head")
    assert "plan" not in out and w.row()["state"] == "drafted"


def test_approve_with_a_request_changes_draft_is_pr_comments_usage_refusal(
    w: PEnv, tmp_path: Path
) -> None:
    with Store.open(w.root) as s:
        doc = json.loads(s.get_revision(w.rid, 1))
    doc["event"] = "request_changes"
    path = tmp_path / "rc.json"
    path.write_text(json.dumps(doc))
    assert w.cli("edit", w.rid, "--draft-file", str(path), "--actor", HUMAN)[0] == 0
    code, out = w.accept("--yes", "--approve")
    assert code == 2 and reason(out) == ("usage", "approve_conflicts_event")
    assert w.row()["state"] == "drafted" and not w.writes()


# ------------------------------------------------------------------------------------------------


def test_a_lost_lease_discards_the_result_and_writes_nothing(w: PEnv) -> None:
    """The fence: a holder whose lease was taken over commits nothing, whatever the call said."""
    real = gateway._spawn  # pyright: ignore[reportPrivateUsage]
    name = f"round:{w.rid}"

    def backend(call: Call) -> Result:
        if "--dry-run" not in call.argv and "--draft-file" in call.argv:
            w.sql("UPDATE leases SET token = '99.stolen' WHERE name = ?", name)
        return real(call)

    with gateway.use_backend(backend):
        code, out = w.accept("--yes")
    assert code == 20 and out["error"]["reason"] == "lease_lost"
    row = w.row()
    assert row["state"] == "posting" and row["post_result"] is None and row["post_error"] is None
    assert not w.outbox("post-post")
    assert [r["phase"] for r in w.audit()] == ["attempted", "outcome"]  # the call was made


def test_a_held_lease_is_round_busy_and_starts_nothing(w: PEnv) -> None:
    from review_watch.leases import Leases, round_lease_name

    with Store.open(w.root) as s:
        lease = Leases(s).acquire(round_lease_name(w.rid))
        code, out = w.accept("--yes")
        assert code == 20 and reason(out) == ("refused", "round_busy")
        Leases(s).release(lease)
    assert w.row()["state"] == "drafted" and not w.writes()


def test_a_posting_round_whose_holder_is_live_is_round_busy_even_when_old(w: PEnv) -> None:
    from review_watch.leases import Leases, round_lease_name

    to_posting(w)
    with Store.open(w.root) as s:
        lease = Leases(s).acquire(round_lease_name(w.rid))
        code, out = w.accept("--yes")
        Leases(s).release(lease)
    assert code == 20 and reason(out) == ("refused", "round_busy") and not w.review_calls()


def spawn(w: PEnv, *argv: str) -> subprocess.Popen[bytes]:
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


def test_two_concurrent_accepts_one_is_round_busy(w: PEnv) -> None:
    w.set_pc(w.pc_world(write_fault(sleep=4)))
    first = spawn(w, "accept", w.rid, "--yes", "--actor", HUMAN, "--json")
    try:
        until(lambda: w.row()["state"] == "posting", "the first accept to enter posting")
        code, out = w.accept("--yes")
        assert code == 20 and reason(out) == ("refused", "round_busy")
        stdout, stderr = first.communicate(timeout=60)
    finally:
        if first.poll() is None:
            first.kill()  # our own child, by the handle we hold
            first.wait()
    assert first.returncode == 0, stderr
    assert json.loads(stdout)["round"]["state"] == "posted"
    assert len(post_calls(w)) == 1


def test_a_killed_accept_leaves_posting_and_the_next_poll_fires_post_failed_once(
    w: PEnv,
) -> None:
    scenario = w.pc_world(write_fault(hang=True, lands=True))
    scenario["max_hang_seconds"] = 30
    w.set_pc(scenario)
    proc = spawn(w, "accept", w.rid, "--yes", "--actor", HUMAN, "--json")
    try:
        until(lambda: len(post_calls(w)) == 1, "the write to start")
        child = post_calls(w)[0].pid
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
    row = w.row()
    assert row["state"] == "posting" and json.loads(row["post_intent"])["attempts"] == 1
    assert [r["phase"] for r in w.audit()] == ["attempted"]  # a call whose result was lost
    first, second = w.cli("poll", "--json"), w.cli("poll", "--json")
    assert first[0] == 0 and second[0] == 0, (first, second)
    sent = [o for o in w.sent("post-attention") if o["reason"] == "post_failed"]
    assert len(sent) == 1 and sent[0]["object_id"] == w.rid
    assert w.row()["state"] == "posting"
    assert json.loads(w.row()["post_intent"])["uncertain"] is True


# ------------------------------------------------------------------------------------------------


def test_a_crashed_automatic_approve_intent_is_completed_by_a_human(
    w: PEnv, tty: Callable[[str], None]
) -> None:
    to_posting(w, automatic=True, approve=True, actor="auto:review-post", decision_ids=("gd-1",))
    code, plan = w.accept("--dry-run", actor="human:x")
    assert code == 0, plan
    assert (plan["approve"], plan["origin"]) == (True, "automatic_intent")
    assert_valid(plan, "cli/accept-dry-run")
    code, (text, _) = w.accept("--dry-run", actor="human:x", json_out=False)
    assert text.splitlines()[0] == "approve: yes  origin: automatic intent"
    code, out = w.accept("--yes", actor="human:x")
    assert code == 0, out
    assert_valid(out, "cli/accept")
    (write,) = w.writes()
    assert argv_value(write.argv, "--actor") == "human:x" and "--approve" in write.argv
    assert not [a for a in write.argv if a.startswith("--decision-id")]
    first = w.audit()[0]
    assert first["actor"] == "human:x" and first["decision_id"] is None
    assert first["inputs"]["intent_decision_ids"] == ["gd-1"] and first["action"] == "accept"
    row = w.row()
    assert row["state"] == "posted"
    intent = json.loads(row["post_intent"])
    assert (intent["actor"], intent["decision_ids"], intent["automatic"]) == ("human:x", [], False)
    assert intent["attempts"] == 2 and intent["approve"] is True
    (hook,) = w.outbox("post-post")
    assert hook.payload["automatic"] is False and hook.payload["decision_ids"] == []


def test_completing_an_approve_intent_ignores_yes_and_needs_a_terminal(w: PEnv) -> None:
    to_posting(w, automatic=True, approve=True, actor="auto:review-post", decision_ids=("gd-1",))
    code, out = w.accept("--yes", actor="human:x")
    assert code == 13 and reason(out) == ("confirmation_required", "confirmation_required")
    assert not w.writes() and w.row()["state"] == "posting"
    assert json.loads(w.row()["post_intent"])["uncertain"] is True


def test_completing_an_approve_intent_asks_even_with_yes_on_a_terminal(
    w: PEnv, tty: Callable[[str], None]
) -> None:
    to_posting(w, automatic=True, approve=True, actor="auto:review-post")
    tty("n\n")
    code, out = w.accept("--yes", actor="human:x")
    assert code == 13 and not w.writes()
    tty("y\n")
    code, out = w.accept("--yes", actor="human:x")
    assert code == 0 and w.row()["state"] == "posted"


def test_an_approve_intent_with_a_moved_head_is_refused(w: PEnv) -> None:
    to_posting(w, automatic=True, approve=True, actor="auto:review-post")
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(head=H2))
    code, out = w.accept("--yes", actor="human:x")
    assert code == 20 and reason(out) == ("refused", "stale_head")
    assert out["error"]["details"]["head_sha"] == H2
    assert w.row()["state"] == "posting" and not w.review_calls()


def test_a_human_completion_of_a_non_approve_intent_reanchors_to_the_moved_head(
    w: PEnv,
) -> None:
    """A crash between the host write and the state write, then a push: the review's dedupe key
    ignores the anchor, so the re-anchored retry is ``already_posted`` and nothing posts twice."""
    w.set_pc(w.pc_world(write_fault(error=fpc.error("outcome_unknown"), lands=True)))
    assert w.accept("--yes")[0] == 12
    w.set_forge(head=H2)
    w.set_pc({**w.pc_world(head=H2), "faults": []})  # the host kept the landed review under its key
    intent = w.intent() | {"call_started_at": OLD}
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)
    code, out = w.accept("--yes")
    assert code == 0, out
    assert out["post"]["already_posted"] is True and out["reanchored"] is True
    last = post_calls(w)[-1]
    assert argv_value(last.argv, "--reanchor-to") == H2
    assert argv_value(last.argv, "--expected-head") == H2
    assert "--approve" not in last.argv
    assert w.row()["state"] == "posted" and w.row()["head_sha"] == H2


def test_a_completion_inside_the_wait_is_round_busy(w: PEnv) -> None:
    to_posting(w, started=w.f.db.now())
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "round_busy")
    assert out["error"]["details"]["state"] == "posting" and not w.review_calls()


def test_the_wait_ends_630_seconds_after_the_start(w: PEnv) -> None:
    started = w.f.db.now()
    to_posting(w, started=started)
    assert w.accept("--yes")[0] == 20
    to_posting(w, started="2020-01-01T00:00:00.000000Z")
    assert w.accept("--yes")[0] == 0


def test_a_posting_round_refuses_approve_and_reanchor_flags(w: PEnv) -> None:
    to_posting(w)
    for flag in ("--approve", "--reanchor"):
        code, out = w.accept("--yes", flag)
        assert code == 2 and out["error"]["code"] == "usage"
    assert not w.review_calls()


def test_new_key_cannot_be_completed(w: PEnv) -> None:
    to_posting(w, post_error=error_doc("outcome_partial", landed=False, retry="new_key"))
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "needs_new_draft")
    code, shown, _ = w.cli("show", w.rid, "--json")
    assert json.loads(shown)["next_actions"] == ["reject"]


def test_a_posting_round_shows_accept_and_reject(w: PEnv) -> None:
    to_posting(w)
    code, shown, _ = w.cli("show", w.rid, "--json")
    assert json.loads(shown)["next_actions"] == ["accept", "reject"]


def test_a_found_round_is_marked_uncertain_before_anything_else(w: PEnv) -> None:
    to_posting(w, uncertain=False)
    code, out = w.accept("--dry-run")
    assert code == 0 and json.loads(w.row()["post_intent"])["uncertain"] is True


def test_a_pull_request_closed_under_a_posting_round_closes_it_unconfirmed(w: PEnv) -> None:
    to_posting(w)
    w.set_forge(state="merged")
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "not_open")
    row = w.row()
    assert (row["state"], row["post_unconfirmed"], row["closed_reason"]) == (
        "closed",
        1,
        "pr_merged",
    )
    assert not w.outbox("post-post")


def test_a_closed_pull_request_found_by_exit_10_closes_the_item(w: PEnv) -> None:
    w.set_pc(fpc.scenario("closed") | {"prs": [fpc.pr_state(PR1, head_sha=H1, state="closed")]})
    code, out = w.accept("--yes")
    assert code == 20 and reason(out) == ("refused", "not_open")
    assert (
        w.row()["state"] == "drafted"
    )  # forgectl (the fake) still says open: only the post saw it
    w.set_forge(state="closed")
    assert w.accept("--yes")[0] == 20 and w.row()["state"] == "closed"


# ------------------------------------------------------------------------------------------------


def test_a_missing_pr_comment_is_tool_missing_and_nothing_is_lost(
    w: PEnv, fake_tools: Toolbox
) -> None:
    fake_tools.remove("pr-comment")
    code, out = w.accept("--yes")
    assert code == 12 and out["error"]["code"] == "tool_missing"
    assert w.row()["state"] == "drafted" and w.row()["post_intent"] is None


# ------------------------------------------------------------------------------------------------


def test_a_human_approve_posts_an_approving_review(w: PEnv) -> None:
    code, out = w.accept("--yes", "--approve")
    assert code == 0, out
    (write,) = w.writes()
    assert "--approve" in write.argv and w.intent()["approve"] is True
    assert not [a for a in write.argv if a.startswith("--decision-id")]
    (dry,) = w.dry_runs()
    assert "--approve" in dry.argv


def test_the_post_hook_payload_validates(w: PEnv) -> None:
    assert w.accept("--yes")[0] == 0
    (body,) = w.sent("post-post")
    assert_valid(body, "hooks/post-post")


def test_the_draft_file_is_removed_after_a_failure_too(w: PEnv) -> None:
    w.set_pc(w.pc_world(write_fault(error=fpc.error("rate_limited"))))
    assert w.accept("--yes")[0] == 12
    assert not list((w.root / "tmp").glob("post-*"))


def test_a_terminal_in_json_mode_shows_the_plan_on_stderr(
    w: PEnv, tty: Callable[[str], None]
) -> None:
    code, out, err = w.cli("accept", w.rid, "--actor", HUMAN, "--json")
    assert code == 0 and json.loads(out)["round"]["state"] == "posted"
    assert err.splitlines()[0] == "approve: no  origin: human" and "Post? [y/N] " in err


def test_the_plan_goes_through_the_pager_on_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import post

    shown: list[tuple[tuple[str, ...], str]] = []
    real = gateway._spawn  # pyright: ignore[reportPrivateUsage]

    def backend(call: Call) -> Result:
        if not call.interactive:
            return real(call)
        shown.append((call.argv, Path(call.argv[-1]).read_text()))
        return Result(call.argv, gateway.Outcome.EXITED, 0)

    monkeypatch.setenv("PAGER", "mypager -R")
    with gateway.use_backend(backend):
        assert post._page(tmp_path, "line one\nline two\n")  # pyright: ignore[reportPrivateUsage]
    ((argv, text),) = shown
    assert argv[:2] == ("mypager", "-R") and text == "line one\nline two\n"
    assert not list((tmp_path / "tmp").glob("plan-*"))
    monkeypatch.setenv("PAGER", "'unbalanced")
    assert post._page(tmp_path, "x") is False  # pyright: ignore[reportPrivateUsage]


def test_a_damaged_intent_is_store_corrupt(w: PEnv) -> None:
    w.sql("UPDATE rounds SET state = 'posting', post_intent = 'nope' WHERE id = ?", w.rid)
    code, out = w.accept("--yes")
    assert code == 12 and out["error"]["reason"] == "store_corrupt"
    assert not w.review_calls()


def test_accept_finalizes_a_finished_run_first(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = make_penv(tmp_path, fake_tools, monkeypatch, capsys, finalize=False)
    assert w.row()["state"] == "running"
    code, out = w.accept("--yes")
    assert code == 0, out
    assert w.row()["state"] == "posted"
    w.f.db.close()


def test_an_audit_record_that_cannot_be_written_stops_the_call_before_it_starts(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import audit, log

    def refuse(self: Any, **kw: Any) -> Any:
        raise log.LogError("the disk is full", reason="log_disk_full")

    monkeypatch.setattr(audit.AuditWriter, "attempt", refuse)
    code, out = w.accept("--yes")
    assert code == 12 and out["error"]["reason"] == "log_disk_full"
    assert not w.writes()  # the external action never ran
    row = w.row()
    assert row["state"] == "drafted" and row["post_intent"] is None  # nothing landed: back


def test_an_unwritable_outcome_record_does_not_hide_a_landed_post(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import audit, log

    def refuse(self: Any, result: Any) -> Any:
        raise log.LogError("the disk is full", reason="log_disk_full")

    monkeypatch.setattr(audit.Attempt, "finish", refuse)
    code, (text, _) = w.accept("--yes", json_out=False)
    assert code == 0 and w.row()["state"] == "posted"
    assert "audit_outcome_not_written" in text


def test_a_hook_that_cannot_be_queued_does_not_undo_a_landed_post(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import hooks

    def broken(*a: Any, **kw: Any) -> Any:
        raise hooks.HookConfigError("bad payload")

    monkeypatch.setattr(hooks, "enqueue_post_post", broken)
    code, (text, _) = w.accept("--yes", json_out=False)
    assert code == 0 and w.row()["state"] == "posted" and "post_hook_not_queued" in text


# --- round 1 review (#31) ------------------------------------------------------------------------


def _raise_once_second_call(real: Any, error: BaseException) -> Callable[..., Any]:
    """A stand-in for ``post._draft_file`` that works for the dry run and fails for the post."""
    import contextlib

    calls: list[int] = []

    @contextlib.contextmanager
    def fake(*a: Any, **kw: Any) -> Iterator[Path]:
        calls.append(1)
        if len(calls) >= 2:
            raise error
        with real(*a, **kw) as path:
            yield path

    return fake


def _break_before_spawn(w: PEnv, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    from review_watch import audit, log, post
    from review_watch.leases import LeaseLost, Leases

    if how == "audit_is_a_directory":
        (w.root / "audit.jsonl").mkdir()
    elif how == "record_invalid":

        def refuse(self: Any, **kw: Any) -> Any:
            raise log.LogRecordInvalid("the record is not allowed")

        monkeypatch.setattr(audit.AuditWriter, "attempt", refuse)
    elif how == "store_error":
        from review_watch.store import StoreError

        def broken(self: Any, **kw: Any) -> Any:
            raise StoreError("the store failed")

        monkeypatch.setattr(audit.AuditWriter, "attempt", broken)
    elif how == "lease_lost":

        def lost(self: Any, lease: Any) -> None:
            raise LeaseLost("the lease was taken over")

        monkeypatch.setattr(Leases, "ensure_held", lost)
    elif how == "draft_file":
        real = post._draft_file  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(
            post, "_draft_file", _raise_once_second_call(real, OSError(28, "no space left"))
        )
    else:
        raise AssertionError(how)


BEFORE_SPAWN = ["audit_is_a_directory", "record_invalid", "store_error", "draft_file"]


@pytest.mark.parametrize("how", BEFORE_SPAWN)
def test_a_failure_before_the_spawn_sends_a_first_attempt_back_to_drafted(
    w: PEnv, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _break_before_spawn(w, monkeypatch, how)
    code, _ = w.accept("--yes")
    assert code != 0
    assert not w.writes()  # nothing was spawned
    row = w.row()
    assert row["state"] == "drafted" and row["post_intent"] is None
    assert not w.outbox("post-attention")


def test_a_lost_lease_before_the_spawn_finishes_the_audit_attempt_as_failed(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_before_spawn(w, monkeypatch, "lease_lost")
    code, out = w.accept("--yes")
    assert code == 20 and out["error"]["reason"] == "lease_lost"
    assert not w.writes()
    records = w.audit()
    assert [r["phase"] for r in records] == ["attempted", "outcome"]
    assert records[1]["result"]["status"] == "failed"
    # the lease is lost: nothing is written to the round by this process
    assert w.row()["state"] == "posting"


@pytest.mark.parametrize("how", ["record_invalid", "store_error", "draft_file"])
def test_a_failure_before_the_spawn_of_a_later_attempt_keeps_the_intent(
    w: PEnv, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    to_posting(w, attempts=1, uncertain=True, post_error=error_doc())
    _break_before_spawn(w, monkeypatch, how)
    code, _ = w.accept("--yes")
    assert code != 0 and not w.writes()
    row = w.row()
    assert row["state"] == "posting"
    assert json.loads(row["post_intent"])["uncertain"] is True


def test_an_audit_attempt_opened_before_a_later_failure_is_closed_as_failed(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import post

    real = post._draft_file  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        post, "_draft_file", _raise_once_second_call(real, OSError(28, "no space left"))
    )
    code, _ = w.accept("--yes")
    assert code != 0 and not w.writes()
    records = w.audit()
    assert [r["phase"] for r in records] == ["attempted", "outcome"]
    assert records[1]["result"]["status"] == "failed"


def test_a_stale_round_returns_to_stale_when_the_spawn_never_happened(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import audit, log

    def refuse(self: Any, **kw: Any) -> Any:
        raise log.LogRecordInvalid("the record is not allowed")

    w.set_forge(head=H2)
    assert w.accept("--yes")[0] == 20  # marks the round stale
    monkeypatch.setattr(audit.AuditWriter, "attempt", refuse)
    code, _ = w.accept("--yes", "--reanchor")
    assert code != 0 and not w.writes()
    assert w.row()["state"] == "stale"


# item 2: post_error does not outlive the attempt that follows it


def test_a_refusal_then_a_successful_accept_leaves_no_post_error(w: PEnv) -> None:
    w.set_pc(w.pc_world(write_fault(error=fpc.error("refused", reason="plan_changed"))))
    assert w.accept("--yes")[0] == 20
    assert w.row()["post_error"] is not None and w.row()["state"] == "drafted"
    code, out = w.accept("--yes")
    assert code == 0, out
    row = w.row()
    assert row["state"] == "posted" and row["post_error"] is None


def test_a_second_accept_that_is_interrupted_leaves_posting_without_a_post_error(
    w: PEnv,
) -> None:
    w.set_pc(w.pc_world(write_fault(error=fpc.error("refused", reason="plan_changed"))))
    assert w.accept("--yes")[0] == 20
    assert w.row()["post_error"] is not None
    real = gateway._spawn  # pyright: ignore[reportPrivateUsage]

    def backend(call: Call) -> Result:
        if "--dry-run" not in call.argv and "--draft-file" in call.argv:
            raise KeyboardInterrupt  # the process is interrupted during the call
        return real(call)

    with gateway.use_backend(backend):
        code, _, _ = w.cli("accept", w.rid, "--yes", "--actor", HUMAN, "--json")
    assert code != 0
    row = w.row()
    assert row["state"] == "posting" and row["post_error"] is None


def test_a_stale_round_re_entering_posting_clears_the_old_post_error(w: PEnv) -> None:
    w.set_forge(head=H2)
    w.sql(
        "UPDATE rounds SET post_error = ? WHERE id = ?",
        json.dumps(error_doc("rate_limited", landed=False)),
        w.rid,
    )
    assert w.accept("--yes")[0] == 20  # drafted -> stale
    w.set_pc(w.pc_world(head=H2))
    code, out = w.accept("--yes", "--reanchor")
    assert code == 0, out
    assert w.row()["post_error"] is None


# item 6: --hook on accept is refused until #36


def test_a_hook_flag_on_accept_is_a_usage_error_and_nothing_is_posted(w: PEnv) -> None:
    code, out, _ = w.cli("accept", w.rid, "--hook", "post-post=true", "--actor", HUMAN, "--json")
    assert code == 2
    body = json.loads(out)["error"]
    assert body["code"] == "usage" and "#36" in body["message"]
    assert not w.review_calls() and w.row()["state"] == "drafted"


def test_a_configured_hook_still_reaches_the_outbox_on_accept(w: PEnv) -> None:
    assert w.accept("--yes")[0] == 0
    assert len(w.outbox("post-post")) == 1


# item 7: the pager


def _pager_backend(
    shown: list[str], returncode: int, outcome: Any = None
) -> Callable[[Call], Result]:
    real = gateway._spawn  # pyright: ignore[reportPrivateUsage]

    def backend(call: Call) -> Result:
        if not call.interactive:
            return real(call)
        shown.append(Path(call.argv[-1]).read_bytes().decode("utf-8"))
        return Result(call.argv, outcome or gateway.Outcome.EXITED, returncode)

    return backend


@pytest.mark.parametrize("returncode", [1, 3, 127])
def test_a_pager_that_exits_non_zero_did_not_show_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    from review_watch import post

    shown: list[str] = []
    monkeypatch.setenv("PAGER", "mypager")
    with gateway.use_backend(_pager_backend(shown, returncode)):
        assert post._page(tmp_path, "plan\n") is False  # pyright: ignore[reportPrivateUsage]


def test_a_pager_that_could_not_run_did_not_show_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import post

    monkeypatch.setenv("PAGER", "mypager")
    backend = _pager_backend([], 0, outcome=gateway.Outcome.NOT_FOUND)
    with gateway.use_backend(backend):
        assert post._page(tmp_path, "plan\n") is False  # pyright: ignore[reportPrivateUsage]


def test_a_failing_pager_falls_back_to_printing_the_plan(
    w: PEnv, tty: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PAGER", "false")
    monkeypatch.setattr("review_watch.post._stdout_tty", lambda ctx: True)
    code, out, err = w.cli("accept", w.rid, "--actor", HUMAN)
    assert code == 0, err
    assert "approve: no  origin: human" in out  # printed, since the pager showed nothing


def test_a_non_ascii_plan_still_goes_through_the_pager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import post

    shown: list[str] = []
    monkeypatch.setenv("PAGER", "mypager")
    with gateway.use_backend(_pager_backend(shown, 0)):
        assert post._page(tmp_path, "café ✓\n") is True  # pyright: ignore[reportPrivateUsage]
    assert shown == ["café ✓\n"]


def test_the_pager_file_never_holds_a_control_or_bidi_character(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import post

    shown: list[str] = []
    monkeypatch.setenv("PAGER", "mypager")
    with gateway.use_backend(_pager_backend(shown, 0)):
        assert post._page(tmp_path, "a‮b\x1b[31mc d\n") is True  # pyright: ignore
    (text,) = shown
    assert "‮" not in text and "\x1b" not in text and " " not in text
    assert "<U+202E>" in text and "<U+001B>" in text


# item 8: --yes prints the plan


def test_yes_prints_the_plan_to_stderr_in_text_mode(w: PEnv) -> None:
    code, (out, err) = w.accept("--yes", json_out=False)
    assert code == 0 and w.row()["state"] == "posted"
    assert "approve: no  origin: human" in err and "plan_sha256: " in err
    assert "Post?" not in err and "plan_sha256" not in out


def test_yes_with_json_prints_no_plan(w: PEnv) -> None:
    code, _, err = w.cli("accept", w.rid, "--yes", "--actor", HUMAN, "--json")
    assert code == 0 and "plan_sha256" not in err


# item 9: no stale attention for a transient stale


def _stale_attentions(w: PEnv) -> list[dict[str, Any]]:
    return [o for o in w.sent("post-attention") if o["reason"] == "stale"]


def test_a_reanchored_accept_of_a_drafted_round_sends_no_stale_attention(w: PEnv) -> None:
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(head=H2))
    code, out = w.accept("--yes", "--reanchor")
    assert code == 0, out
    assert _stale_attentions(w) == []


def test_a_first_call_refusal_after_a_transient_stale_sends_no_stale_attention(w: PEnv) -> None:
    w.set_forge(head=H2)
    w.set_pc(w.pc_world(write_fault(error=fpc.error("refused", reason="plan_changed")), head=H2))
    code, out = w.accept("--yes", "--reanchor")
    assert code == 20 and w.row()["state"] == "drafted", out
    assert _stale_attentions(w) == []


def test_a_round_that_really_ends_stale_still_sends_the_attention_once(w: PEnv) -> None:
    w.set_forge(head=H2)
    assert w.accept("--yes")[0] == 20  # no --reanchor: the round is marked stale
    assert w.row()["state"] == "stale"
    assert len(_stale_attentions(w)) == 1


# item 10: the GitLab outcome_partial row, end to end


def test_a_gitlab_outcome_partial_is_completed_by_the_human_accept(
    w: PEnv, tty: Callable[[str], None]
) -> None:
    w.set_pc(w.pc_world(backend="gitlab", state_step_fails=True))
    code, out = w.accept("--yes", "--approve")
    assert code == 12, out
    assert out["error"]["lower_code"] == "outcome_partial"
    assert out["error"]["landed"] is True and out["error"]["retry"] == "same_command"
    row = w.row()
    assert row["state"] == "posting" and json.loads(row["post_intent"])["uncertain"] is True
    err = json.loads(row["post_error"])
    assert (err["code"], err["landed"], err["retry"]) == ("outcome_partial", True, "same_command")
    assert len(post_calls(w)) == 1
    # the host recovers; the human completes (an approve intent always asks)
    w.set_pc(w.pc_world(backend="gitlab"))
    w.sql(
        "UPDATE rounds SET post_intent = ? WHERE id = ?",
        json.dumps(w.intent() | {"call_started_at": OLD}),
        w.rid,
    )
    code, out = w.accept()
    assert code == 0, out
    assert out["post"]["already_posted"] is True
    assert w.row()["state"] == "posted" and w.row()["post_error"] is None
    assert len(post_calls(w)) == 2


# item 5: a timeout asks pr-comment to end (SIGTERM) and the wait counts from the kill


def test_a_timed_out_post_is_a_lost_answer_and_the_wait_starts_at_the_kill(
    w: PEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "TIMEOUT_PR_COMMENT_REVIEW", 1.0)
    scenario = w.pc_world(write_fault(hang=True, lands=True))
    scenario["max_hang_seconds"] = 30
    w.set_pc(scenario)
    code, out = w.accept("--yes")
    assert code == 12, out
    assert out["error"]["reason"] == "lower_failed" and out["error"]["lower_code"] == "timeout"
    row = w.row()
    assert row["state"] == "posting" and row["post_result"] is None
    intent = json.loads(row["post_intent"])
    assert intent["uncertain"] is True and intent["attempts"] == 1
    # the wait runs from the end of the call, not from its start
    assert intent["call_started_at"] > intent["started_at"]
    assert [r["phase"] for r in w.audit()] == ["attempted", "outcome"]


def test_a_call_that_a_signal_ended_is_never_parsed_as_success() -> None:
    from review_watch import post
    from tests.test_post import PLAN, exited, ok_doc

    ok = exited(0, ok_doc())
    for outcome in (
        gateway.Outcome.TIMEOUT, gateway.Outcome.CANCELLED, gateway.Outcome.OUTPUT_TOO_LARGE,
    ):  # fmt: skip
        killed = Result(ok.argv, outcome, 0, ok.stdout)
        assert post.parse_reply(killed, dry=False, plan=PLAN).malformed
