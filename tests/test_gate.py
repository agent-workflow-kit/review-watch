"""Fact binding and the gate step (#33): the declared input, the answers a gate can give, the
fail-closed paths, the call budget, crashes and races, all through the real gateway and the fakes
of forgectl and gatectl."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from review_watch import gate, gateway
from review_watch.config import load_config
from review_watch.discover import CycleHealth
from review_watch.leases import Leases
from review_watch.store import Store
from tests import fakes_forgectl as ff
from tests import fakes_gatectl as fg
from tests.faketools import Toolbox
from tests.pollharness import SHA, TS, add_item, add_round, write_config
from tests.schema_helpers import assert_invalid, assert_valid
from tests.test_hardrules import good_meta
from tests.test_poll import GH, GH_PR, fix, install

H2 = "b" * 40
POST = "review-post"
APPROVE = "review-approve"
REPO = "github.com/acme/widgets"
APPROVE_CONFIG = (
    "auto_approve:\n  enabled: true\n  trusted_author_ids: [github.com:u-alice]\n"
    f"repos:\n  {REPO}:\n    auto_approve:\n      paths: ['src/**']\n"
)
ENABLED = "auto_post:\n  enabled: true\n"


def snap(**kw: Any) -> dict[str, Any]:
    """A snapshot of ``GH_PR`` at the round anchor (``SHA``) unless ``head_sha`` says otherwise."""
    return ff.snapshot(GH_PR, **({"head_sha": SHA} | kw))  # pyright: ignore[reportArgumentType]


def files_for(head_sha: str = SHA, **kw: Any) -> dict[str, Any]:
    return ff.files_doc(GH_PR, head_sha, **kw)


class World:
    """One drafted round of ``GH_PR`` with the two fakes on PATH."""

    def __init__(
        self,
        tmp_path: Path,
        tools: Toolbox,
        *,
        config: str = ENABLED,
        forge: dict[str, Any] | None = None,
        gatectl: dict[str, Any] | None = None,
        head: str = SHA,
        **round_fields: Any,
    ) -> None:
        self.config = write_config(tmp_path / "config.yaml", [GH], config)
        files = {GH_PR: files_for(head)}
        self.forge = install(
            tools,
            forge or ff.world(prs=[snap(head_sha=head)], files=files),
        )
        self.gatectl = fg.install(tools, gatectl or fg.scenario("enforced_allow"))
        self.errors: list[tuple[Any, ...]] = []
        pr_id = snap()["pr_id"]
        with Store.open() as store:
            self.item = add_item(store.conn, 7, pr_id=pr_id)
            fields: dict[str, Any] = {"head_sha": head, "tier": 0, "drafted_at": TS}
            fields |= {"meta": json.dumps(good_meta()), "revision": 1, "tier_reasons": "[]"}
            fields |= round_fields
            self.round = add_round(store.conn, self.item, **fields)
            blob = json.dumps({"event": "comment", "draft_id": "x"}).encode()
            store.conn.execute(
                "INSERT INTO revisions (round_id, n, kind, author, sha256, size, blob, created_at)"
                " VALUES (?, 1, 'draft', NULL, ?, ?, ?, ?)",
                (self.round, hashlib.sha256(blob).hexdigest(), len(blob), blob, TS),
            )
            store.append_event(
                self.item, "round_state",
                {"round": self.round, "from": None, "to": "queued", "reason": "x"},
                round_id=self.round,
            )  # fmt: skip

    def step(self, **kw: Any) -> gate.GateReport:
        with Store.open() as store:
            step = gate.GateStep(
                store=store, leases=Leases(store), loaded=load_config(str(self.config)),
                health=CycleHealth(), cancel=threading.Event(), guard=lambda: None,
                on_error=lambda *a: self.errors.append(a), **kw,
            )  # fmt: skip
            return step.run()

    def row(self) -> dict[str, Any]:
        with Store.open(readonly=True) as store:
            r = store.conn.execute(
                "SELECT state, rev, tier, tier_reasons, gate_records, head_sha FROM rounds"
                " WHERE id = ?", (self.round,),
            ).fetchone()  # fmt: skip
        return {
            "state": r[0], "rev": r[1], "tier": r[2], "tier_reasons": json.loads(r[3] or "[]"),
            "records": json.loads(r[4]) if r[4] else {}, "head": r[5],
        }  # fmt: skip

    def sql(self, statement: str, *args: Any) -> None:
        with Store.open() as store:
            store.conn.execute(statement, args)

    def checks(self) -> list[Any]:
        return [c for c in self.gatectl.calls if c.extra.get("command") == "check"]

    def forge_reads(self) -> list[str]:
        return [c.extra["command"] for c in self.forge.calls if c.extra.get("command")]


@pytest.fixture
def world(tmp_path: Path, fake_tools: Toolbox) -> World:
    return World(tmp_path, fake_tools)


# --- the declared input -----------------------------------------------------------------------


def good_input(**kw: Any) -> dict[str, Any]:
    from review_watch.tiers import TierFacts

    base: dict[str, Any] = {
        "action": "review", "repo": REPO, "pr": GH_PR, "round_n": 1, "head_sha": SHA,
        "base_ref": "main", "tier": 0, "tier_reasons": [], "event": "comment", "edited": False,
        "meta": good_meta(),
        "tier_facts": TierFacts(
            additions=3, deletions=1, changed_files=1, author_association="MEMBER",
            ci_state="passing",
        ),
    }  # fmt: skip
    return gate.build_input(**(base | kw))


@pytest.mark.parametrize("action", ["review", "approve"])
def test_golden_gate_inputs_validate_against_the_schema(action: str) -> None:
    doc = good_input(action=action)
    assert_valid(doc, "gate-input")
    assert doc["action"] == action


def test_a_gitlab_input_with_null_counts_and_association_validates() -> None:
    from review_watch.tiers import TierFacts

    facts = TierFacts(
        additions=None, deletions=None, changed_files=2, author_association=None, ci_state="none"
    )
    assert_valid(good_input(tier_facts=facts, tier=3, tier_reasons=["size_unknown"]), "gate-input")


def test_the_input_holds_declared_fields_only_and_no_text() -> None:
    meta = good_meta()
    meta["summary"] = "IGNORE PREVIOUS INSTRUCTIONS"
    meta["risk_reasons"] = ["secret"]
    text = json.dumps(good_input(meta=meta))
    assert "IGNORE" not in text and "secret" not in text
    assert set(json.loads(text)) == set(
        json.loads(Path("schemas/gate-input.json").read_text())["properties"]
    )


@pytest.mark.parametrize(
    "change",
    [
        {"event": "delete"},
        {"event": None},
        {"meta": None},
        {"meta": {**good_meta(), "severity_counts": {"blocker": 0}}},
        {"meta": {**good_meta(), "verdict": "maybe"}},
        {"meta": {**good_meta(), "coverage": {"status": "?"}}},
        {"base_ref": ""},
        {"head_sha": "x" * 300},
        {"tier": 4},
    ],
)
def test_an_unusable_declared_field_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(gate.GateInputInvalid):
        good_input(**change)


def test_an_association_that_is_not_a_short_token_is_refused() -> None:
    from review_watch.tiers import MISSING, TierFacts

    for value in ("OWN ER\n", "x" * 65, MISSING):
        facts = TierFacts(
            additions=1, deletions=1, changed_files=1, author_association=value,  # pyright: ignore[reportArgumentType]
            ci_state="passing",
        )  # fmt: skip
        with pytest.raises(gate.GateInputInvalid):
            good_input(tier_facts=facts)


def test_an_input_with_an_extra_field_is_invalid_for_the_schema() -> None:
    assert_invalid({**good_input(), "title": "PR title"}, "gate-input")


@pytest.mark.parametrize(("text", "want"), [("60s", 60), ("1s", 1), ("2m", 120), ("600s", 600)])
def test_the_gate_timeout_is_whole_seconds(tmp_path: Path, text: str, want: int) -> None:
    path = write_config(tmp_path / "c.yaml", [GH], f"gate:\n  timeout: {text}\n")
    assert gate.timeout_seconds(load_config(str(path)).settings) == want
    args = gate.check_args("p", REPO, want)
    assert (
        args[args.index("--timeout") + 1] == str(want)
        and "s" not in args[args.index("--timeout") + 1]
    )


# --- the happy path ---------------------------------------------------------------------------


def test_an_enforced_allow_is_recorded_and_acts(world: World) -> None:
    report = world.step()
    assert report.called == 1
    row = world.row()
    rec = row["records"]["post_gate"]
    assert_valid(rec, "defs", "gate")
    assert gate.acts(rec) and rec["attempts"] == 1 and rec["outcome"] is None
    assert row["records"]["auto_blocked_by"] == []
    assert row["state"] == "drafted"


def test_the_call_carries_only_the_declared_fields_on_stdin(world: World) -> None:
    world.step()
    (call,) = world.checks()
    doc = json.loads(call.stdin or "")
    assert_valid(doc, "gate-input")
    assert doc["head_sha"] == SHA and doc["action"] == "review" and doc["round"] == 1
    assert doc["object_id"] == GH_PR and doc["repo"] == REPO
    argv = list(call.argv)
    assert argv[1:4] == ["check", POST, "--repo"] and "--input" in argv
    assert argv[argv.index("--timeout") + 1] == "60"
    assert argv[argv.index("--actor") + 1] == "auto:review-watch"
    assert "title" not in call.stdin and "Change 7" not in (call.stdin or "")  # type: ignore[operator]


def test_a_gate_call_event_is_logged_without_text(world: World) -> None:
    world.step()
    with Store.open(readonly=True) as store:
        events = [e for e in store.list_events(world.item) if e.kind == "gate_call"]
    (event,) = events
    assert event.data["policy"] == POST and event.data["exit_code"] == 0
    assert event.data["decision"] == "allow" and event.data["error"] is None
    assert event.data["decision_id"].startswith("gd-")


def test_a_gate_is_called_once_per_round_and_policy(world: World) -> None:
    world.step()
    for _ in range(3):
        report = world.step()
        assert report.called == 0
    assert len(world.checks()) == 1


def test_the_bound_tier_replaces_the_stored_one(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools, tier=1, tier_reasons='["lines_medium"]')
    w.step()
    row = w.row()
    assert row["tier"] == 0 and row["tier_reasons"] == []


def test_a_disabled_repo_makes_no_call_at_all(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools, config="")
    w.step()
    assert w.checks() == [] and w.forge_reads() == []
    assert w.row()["records"] == {}


# --- fact binding -----------------------------------------------------------------------------


def test_the_facts_are_read_fresh_at_every_binding(world: World) -> None:
    world.sql("UPDATE rounds SET meta = ? WHERE id = ?", json.dumps({**good_meta(), "risk": "x"}),
              world.round)  # fmt: skip
    world.step()
    first = world.forge_reads()
    world.step()
    second = world.forge_reads()
    assert {"whoami", "show", "snapshot", "files"} <= set(first)
    assert len(second) == 2 * len(first)  # nothing from the first binding is reused


def test_a_push_between_creation_and_the_session_binds_at_the_new_head(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    # the round was created at SHA; the session anchored the draft at H2 (round.head_sha is H2)
    w = World(tmp_path, fake_tools, head=H2)
    w.step()
    (call,) = w.checks()
    assert json.loads(call.stdin or "")["head_sha"] == H2
    assert gate.acts(w.row()["records"]["post_gate"])
    files_calls = [c for c in w.forge.calls if c.extra.get("command") == "files"]
    assert files_calls  # read at H2: the fake's files document is at H2 and bound


def test_a_head_that_moved_after_the_draft_blocks_without_a_gate_call(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = World(tmp_path, fake_tools)
    w.forge.set_scenario(
        fix(ff.world(prs=[snap(head_sha=H2)], files={GH_PR: files_for(H2)}))  # fmt: skip
    )
    w.step()
    blocked = w.row()["records"]["auto_blocked_by"]
    assert "head_moved_since_draft" in blocked and "facts_unbound" in blocked
    assert w.checks() == []


def test_ci_from_an_old_head_is_never_reused(tmp_path: Path, fake_tools: Toolbox) -> None:
    old = snap()
    old["ci"] = {**old["ci"], "head_sha": H2}  # passing, but for another commit
    w = World(tmp_path, fake_tools, forge=fix(ff.world(prs=[old],
              files={GH_PR: files_for()})))  # fmt: skip
    w.step()
    assert "facts_unbound" in w.row()["records"]["auto_blocked_by"]
    assert w.checks() == []


def test_a_ci_state_that_changes_between_cycles_is_read_again(world: World) -> None:
    failing = snap()
    failing["ci"] = {**failing["ci"], "state": "failing"}
    world.forge.set_scenario(fix(ff.world(prs=[failing], files={GH_PR: files_for()})))
    world.step()
    assert "ci_not_passing" in world.row()["records"]["auto_blocked_by"]
    assert world.checks() == []
    world.forge.set_scenario(fix(ff.world(prs=[snap()], files={GH_PR: files_for()})))
    world.step()
    assert gate.acts(world.row()["records"]["post_gate"])
    assert world.row()["records"]["auto_blocked_by"] == []


def test_an_incomplete_file_list_blocks(tmp_path: Path, fake_tools: Toolbox) -> None:
    files = {**files_for(), "files_complete": False}
    w = World(tmp_path, fake_tools, forge=fix(ff.world(prs=[snap()],
              files={GH_PR: files})))  # fmt: skip
    w.step()
    blocked = w.row()["records"]["auto_blocked_by"]
    assert "facts_unbound" in blocked and "off_limits" in blocked and w.checks() == []
    assert w.row()["tier"] == 3


def test_a_failed_read_blocks_and_makes_the_tier_3(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools)
    w.forge.set_scenario(
        fix(ff.world(prs=[snap()], files={GH_PR: files_for()},
                     faults=[ff.fault(command="files", error=ff.error("upstream_error"))]))
    )  # fmt: skip
    w.step()
    assert "facts_unbound" in w.row()["records"]["auto_blocked_by"]
    assert w.row()["tier"] == 3 and w.checks() == []


def test_an_untrusted_author_is_tier_3_and_never_automatic(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    other = snap(author_association="NONE")
    w = World(tmp_path, fake_tools, forge=fix(ff.world(prs=[other],
              files={GH_PR: files_for()})))  # fmt: skip
    w.step()
    assert "tier_too_high" in w.row()["records"]["auto_blocked_by"]
    assert w.row()["tier"] == 3 and w.checks() == []


def test_an_own_pr_and_a_bot_author_never_reach_the_gate(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    own = snap(author=ff.ME)
    own["author"]["id"] = f"u-{ff.ME}"
    w = World(tmp_path, fake_tools, forge=fix(ff.world(prs=[own],
              files={GH_PR: files_for()})))  # fmt: skip
    w.step()
    assert "own_pr" in w.row()["records"]["auto_blocked_by"] and w.checks() == []


def test_an_off_limits_path_blocks(tmp_path: Path, fake_tools: Toolbox) -> None:
    files = files_for(paths=(".github/workflows/ci.yml",))
    w = World(tmp_path, fake_tools, forge=fix(ff.world(prs=[snap()],
              files={GH_PR: files})))  # fmt: skip
    w.step()
    assert "off_limits" in w.row()["records"]["auto_blocked_by"] and w.checks() == []


@pytest.mark.parametrize("flag", ["edited", "reanchored"])
def test_an_edited_or_reanchored_round_is_never_read_or_gated(
    tmp_path: Path, fake_tools: Toolbox, flag: str
) -> None:
    w = World(tmp_path, fake_tools, **{flag: 1})  # pyright: ignore[reportArgumentType]
    w.step()
    assert w.checks() == [] and w.forge_reads() == []
    assert w.row()["records"]["auto_blocked_by"] == [flag]


def test_a_repo_rename_since_creation_blocks(world: World) -> None:
    with Store.open() as store:
        store.append_event(
            world.item, "item_renamed",
            {"item": world.item, "pr": GH_PR, "repo": REPO, "previous_repo": "github.com/old/name"},
        )  # fmt: skip
    world.step()
    assert "repo_changed" in world.row()["records"]["auto_blocked_by"]
    assert world.checks() == []


def test_a_round_without_a_creation_event_cannot_prove_its_repo(world: World) -> None:
    world.sql("DELETE FROM events WHERE round_id = ?", world.round)
    world.step()
    assert "repo_changed" in world.row()["records"]["auto_blocked_by"]


def test_a_draft_that_asks_for_changes_is_never_automatic(world: World) -> None:
    blob = json.dumps({"event": "request_changes"}).encode()
    world.sql("UPDATE revisions SET blob = ?, size = ? WHERE round_id = ?", blob, len(blob),
              world.round)  # fmt: skip
    world.step()
    assert "automatic_request_changes" in world.row()["records"]["auto_blocked_by"]
    assert world.checks() == []


# --- gate answers -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "state", "decision", "enforced"),
    [
        ("shadow_allow", "shadow", "allow", False),
        ("enforced_deny", "enforced", "deny", True),
        ("enforced_escalate", "enforced", "escalate", True),
        ("off", "off", None, False),
        ("not_applicable", "not_applicable", "allow", False),
    ],
)
def test_only_enforced_allow_acts_every_other_answer_leaves_the_draft(
    tmp_path: Path, fake_tools: Toolbox, name: str, state: str, decision: str | None, enforced: bool
) -> None:
    w = World(tmp_path, fake_tools, gatectl=fg.scenario(name))
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert_valid(rec, "defs", "gate")
    assert (rec["state"], rec["decision"], rec["enforced"]) == (state, decision, enforced)
    assert not gate.acts(rec)
    w.step()
    assert len(w.checks()) == 1  # final: never called again
    assert w.row()["state"] == "drafted"


def test_a_warning_means_no_action(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools, gatectl=fg.scenario("warning"))
    w.step()
    row = w.row()
    assert row["records"]["post_gate"]["warnings"] == ["definition_changed"]
    assert not gate.acts(row["records"]["post_gate"])
    assert row["records"]["auto_blocked_by"] == ["gate_warning"]


def test_an_allow_without_an_id_does_not_act(tmp_path: Path, fake_tools: Toolbox) -> None:
    scenario = fg.world({POST: fg.policy(no_id=True)})
    w = World(tmp_path, fake_tools, gatectl=scenario)
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert rec["decision_id"] is None and rec["decision"] == "allow" and not gate.acts(rec)


@pytest.mark.parametrize(
    "record",
    [
        None,
        {},
        {
            "enforced": True,
            "state": "enforced",
            "decision": "allow",
            "decision_id": "gd-aaaaaaaaaaaa",
            "warnings": ["config_problem"],
            "error": None,
        },  # fmt: skip
        {
            "enforced": True,
            "state": "shadow",
            "decision": "allow",
            "decision_id": "gd-aaaaaaaaaaaa",
            "warnings": [],
            "error": None,
        },  # fmt: skip
        {
            "enforced": True,
            "state": "enforced",
            "decision": "allow",
            "decision_id": "gd-aaaaaaaaaaaa",
            "warnings": [],
            "error": "gate_error",
        },  # fmt: skip
    ],
)
def test_acts_is_false_for_anything_but_a_clean_enforced_allow(record: Any) -> None:
    assert gate.acts(record) is False


# --- errors, hostile output and the call budget -----------------------------------------------


def faulty(**behavior: Any) -> dict[str, Any]:
    return fg.world({POST: fg.policy()}, faults=[fg.fault(command="check", **behavior)])


def test_a_gate_error_allows_three_calls_in_all_then_stops(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    spec = {"code": "failed", "message": "x"}
    w = World(tmp_path, fake_tools, gatectl=faulty(error=spec))
    for n in range(1, 6):
        w.step()
        rec = w.row()["records"]["post_gate"]
        assert rec["error"] == "gate_error" and rec["attempts"] == min(n, 3)
        assert rec["decision_id"] is None and rec["state"] is None and not rec["enforced"]
        assert_valid(rec, "defs", "gate")
    assert len(w.checks()) == 3
    assert w.row()["records"]["auto_blocked_by"] == ["gate_error"]


def test_a_gate_error_then_an_answer_is_final(tmp_path: Path, fake_tools: Toolbox) -> None:
    spec = {"code": "internal", "message": "x"}
    w = World(tmp_path, fake_tools, gatectl=faulty(error=spec, nth=1))
    w.step()
    assert w.row()["records"]["post_gate"]["error"] == "gate_error"
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert gate.acts(rec) and rec["attempts"] == 2
    assert w.row()["records"]["auto_blocked_by"] == []
    w.step()
    assert len(w.checks()) == 2


def test_a_missing_gatectl_is_a_gate_error_and_the_draft_waits(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = World(tmp_path, fake_tools)
    fake_tools.remove("gatectl")
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert rec["error"] == "gate_error" and rec["attempts"] == 1 and w.row()["state"] == "drafted"


@pytest.mark.parametrize(
    "raw",
    [
        {"stdout": "", "exit": 0},
        {"stdout": "not json", "exit": 0},
        {"stdout": "[]", "exit": 0},
        {"stdout": '{"schema_version":1,"schema_version":1}', "exit": 0},
        {"stdout": "NaN", "exit": 0},
        {"stdout": '{"schema_version":2}', "exit": 0},
        {"stdout": json.dumps({"a": "x" * 2_000_000}), "exit": 0},
        {"stdout": "\x1b[31m" + "x" * 500, "stderr": "y" * 100000, "exit": 0},
        {"stdout": "", "exit": 3},
        {"stdout": "", "exit": 12},
    ],
)
def test_hostile_or_unparseable_output_is_a_gate_error(
    tmp_path: Path, fake_tools: Toolbox, raw: dict[str, Any]
) -> None:
    w = World(tmp_path, fake_tools, gatectl=faulty(raw=raw))
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert rec["error"] == "gate_error" and not gate.acts(rec)
    assert set(rec) == set(
        json.loads(Path("schemas/defs.json").read_text())["$defs"]["gate"]["properties"]
    )


def _answer(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1, "decision_id": "gd-aaaaaaaaaaaa", "policy": POST,
        "scope": REPO, "state": "enforced", "shadow": False, "enforced": True,
        "decision": "allow", "reason": "all_passed", "fingerprint": "sha256:" + "a" * 64,
        "checks": [], "warnings": [], "error": None, "input_sha256": "a" * 64,
    }  # fmt: skip
    return base | fields


@pytest.mark.parametrize(
    ("doc", "exit_code"),
    [
        (_answer(), 11),  # allow on an exit that says deny
        (_answer(decision="deny"), 0),  # enforced deny on exit 0
        (_answer(decision="escalate"), 11),
        (_answer(shadow=True), 0),  # shadow and enforced both true
        (_answer(enforced=False), 0),  # state enforced, enforced false
        (_answer(state="shadow", shadow=True, enforced=False), 11),  # a shadow answer exits 0
        (_answer(policy="other"), 0),
        (_answer(warnings=["surprise"]), 0),  # an unknown warning
        (_answer(warnings=["config_problem", "config_problem"]), 0),
        (_answer(decision_id="gd-AAAA"), 0),
        (_answer(decision=None), 0),
        (_answer(error={"code": "internal"}), 0),  # a shadow failure
        (_answer(state="off", enforced=False, decision=None, decision_id=None), 11),
        (_answer(state="bogus"), 0),
        (_answer(enforced="yes"), 0),
        (_answer(reason="not_applicable", decision_id=None), 0),  # enforced true: contradiction
    ],
)
def test_an_answer_that_contradicts_itself_or_the_exit_is_a_gate_error(
    tmp_path: Path, fake_tools: Toolbox, doc: dict[str, Any], exit_code: int
) -> None:
    raw = {"stdout": json.dumps(doc), "exit": exit_code}
    w = World(tmp_path, fake_tools, gatectl=faulty(raw=raw))
    w.step()
    assert w.row()["records"]["post_gate"]["error"] == "gate_error"


def test_a_text_in_the_answer_never_lands_in_the_record(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    doc = _answer(checks=[{"name": "x", "detail": "<script>alert(1)</script>"}], extra="boom")
    w = World(tmp_path, fake_tools, gatectl=faulty(raw={"stdout": json.dumps(doc), "exit": 0}))
    w.step()
    stored = json.dumps(w.row()["records"])
    assert "script" not in stored and "boom" not in stored
    assert gate.acts(w.row()["records"]["post_gate"])


# --- crashes, races and leases ----------------------------------------------------------------


def test_a_crash_between_the_call_and_the_record_leaves_a_counted_attempt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gate.GateStep._commit
    seen = {"n": 0}

    def crash_on_the_answer(self: Any, held: Any, row: Any, mutate: Any) -> Any:
        seen["n"] += 1
        if seen["n"] == 2:  # 1: the write-ahead, 2: the answer
            raise KeyboardInterrupt
        return real(self, held, row, mutate)

    monkeypatch.setattr(gate.GateStep, "_commit", crash_on_the_answer)
    with pytest.raises(KeyboardInterrupt):
        world.step()
    monkeypatch.setattr(gate.GateStep, "_commit", real)
    rec = world.row()["records"]["post_gate"]
    assert rec["error"] == "gate_error" and rec["attempts"] == 1  # the call is counted
    assert len(world.checks()) == 1
    world.step()  # the budget allows a retry; nothing allows a free one
    assert world.row()["records"]["post_gate"]["attempts"] == 2


def test_a_crash_after_the_record_never_calls_the_gate_again(world: World) -> None:
    world.step()  # the record is final; whatever happens next (the post is #34's) is a new cycle
    before = world.row()
    for _ in range(2):
        world.step()
    assert len(world.checks()) == 1 and world.row()["records"] == before["records"]
    assert world.row()["state"] == "drafted"


def test_an_edit_during_the_call_drops_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gateway.gatectl

    def edit_then_answer(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        with Store.open() as store:
            store.conn.execute(
                "UPDATE rounds SET edited = 1, rev = rev + 1 WHERE id = ?", (world.round,)
            )
        return result

    monkeypatch.setattr(gateway, "gatectl", edit_then_answer)
    report = world.step()
    assert report.deferred.get("busy") == 1
    rec = world.row()["records"]["post_gate"]
    assert rec["error"] == "gate_error"  # only the write-ahead stands: the answer was dropped


def test_a_move_that_leaves_the_draft_the_same_keeps_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gateway.gatectl

    def bump_then_answer(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        with Store.open() as store:
            store.conn.execute("UPDATE rounds SET rev = rev + 1 WHERE id = ?", (world.round,))
        return result

    monkeypatch.setattr(gateway, "gatectl", bump_then_answer)
    world.step()
    assert gate.acts(world.row()["records"]["post_gate"])


def test_a_round_that_became_stale_during_the_call_is_not_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gateway.gatectl

    def stale_then_answer(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        with Store.open() as store:
            store.conn.execute(
                "UPDATE rounds SET state = 'stale', stale_reason = 'new_head', rev = rev + 1"
                " WHERE id = ?", (world.round,),
            )  # fmt: skip
        return result

    monkeypatch.setattr(gateway, "gatectl", stale_then_answer)
    world.step()
    assert world.row()["state"] == "stale"
    assert world.row()["records"]["post_gate"]["error"] == "gate_error"


def test_a_round_whose_lease_is_held_is_left_alone(world: World) -> None:
    with Store.open() as store:
        held = Leases(store).acquire(f"round:{world.round}")
        report = world.step()
        Leases(store).release(held)
    assert report.deferred == {"lease_held": 1}
    assert world.checks() == [] and world.forge_reads() == []


def test_a_lost_poll_lease_stops_the_step(world: World) -> None:
    from review_watch.leases import LeaseLost

    def lost() -> None:
        raise LeaseLost("lost")

    with Store.open() as store:
        step = gate.GateStep(
            store=store, leases=Leases(store), loaded=load_config(str(world.config)),
            health=CycleHealth(), cancel=threading.Event(), guard=lost, on_error=lambda *a: None,
        )  # fmt: skip
        with pytest.raises(LeaseLost):
            step.run()
    assert world.checks() == []


def test_the_lease_is_released_after_the_step(world: World) -> None:
    world.step()
    with Store.open() as store:
        again = Leases(store).acquire(f"round:{world.round}")
        Leases(store).release(again)


def test_a_missing_forgectl_ends_the_step_and_is_reported(
    world: World, fake_tools: Toolbox
) -> None:
    fake_tools.remove("forgectl")
    report = world.step()
    assert report.deferred == {"tool_error": 1} and world.checks() == []
    assert world.errors and world.errors[0][2] == "tool_missing"


# --- the approve gate -------------------------------------------------------------------------


def approve_world(
    tmp_path: Path, tools: Toolbox, gatectl: dict[str, Any] | None = None, **kw: Any
) -> World:
    files = {GH_PR: files_for()}
    return World(
        tmp_path, tools, config=ENABLED + APPROVE_CONFIG, gatectl=gatectl,
        forge=fix(ff.world(prs=[snap()], files=files)), **kw,
    )  # fmt: skip


def test_both_gates_are_called_when_the_post_gate_allows(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_world(tmp_path, fake_tools)
    w.step()
    records = w.row()["records"]
    assert gate.acts(records["post_gate"]) and gate.acts(records["approve_gate"])
    assert_valid(records["approve_gate"], "defs", "gate")
    review, approve = (json.loads(c.stdin or "") for c in w.checks())
    assert (review["action"], approve["action"]) == ("review", "approve")
    assert [c.extra["policy"] for c in w.checks()] == [POST, APPROVE]
    assert_valid(approve, "gate-input")
    w.step()
    assert len(w.checks()) == 2


def test_a_shadow_post_gate_still_builds_the_approve_record(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_world(tmp_path, fake_tools, fg.scenario("shadow_allow"))
    w.step()
    records = w.row()["records"]
    assert (
        records["post_gate"]["state"] == "shadow" and records["approve_gate"]["state"] == "shadow"
    )
    assert not gate.acts(records["post_gate"]) and not gate.acts(records["approve_gate"])


@pytest.mark.parametrize("name", ["enforced_deny", "enforced_escalate", "off", "not_applicable"])
def test_no_approve_call_unless_the_post_gate_allowed(
    tmp_path: Path, fake_tools: Toolbox, name: str
) -> None:
    gatectl = fg.world(
        {**fg.scenario(name)["policies"], APPROVE: fg.policy()}  # the approve policy would allow
    )
    w = approve_world(tmp_path, fake_tools, gatectl)
    w.step()
    assert [c.extra["policy"] for c in w.checks()] == [POST]
    assert "approve_gate" not in w.row()["records"]


def test_an_approve_hard_rule_blocks_the_approve_call_but_not_the_post_gate(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    files = {GH_PR: files_for(paths=("docs/readme.md",))}  # outside auto_approve.paths
    w = World(
        tmp_path, fake_tools, config=ENABLED + APPROVE_CONFIG,
        forge=fix(ff.world(prs=[snap()], files=files)),
    )  # fmt: skip
    w.step()
    records = w.row()["records"]
    assert gate.acts(records["post_gate"]) and "approve_gate" not in records
    assert [c.extra["policy"] for c in w.checks()] == [POST]


def test_an_approve_gate_error_has_its_own_budget(tmp_path: Path, fake_tools: Toolbox) -> None:
    gatectl = fg.world(
        {POST: fg.policy(), APPROVE: fg.policy()},
        faults=[fg.fault(command="check", policy=APPROVE, error={"code": "failed"})],
    )
    w = approve_world(tmp_path, fake_tools, gatectl)
    for _ in range(5):
        w.step()
    records = w.row()["records"]
    assert gate.acts(records["post_gate"])
    assert (
        records["approve_gate"]["error"] == "gate_error"
        and records["approve_gate"]["attempts"] == 3
    )
    assert [c.extra["policy"] for c in w.checks()].count(POST) == 1
    assert [c.extra["policy"] for c in w.checks()].count(APPROVE) == 3


# --- the poll cycle and status ----------------------------------------------------------------


@pytest.fixture
def cycle(tmp_path: Path, fake_tools: Toolbox, capsys: pytest.CaptureFixture[str]) -> Any:
    from tests.test_poll_cycle import World as CycleWorld

    cw = CycleWorld(tmp_path, fake_tools, capsys, extra=ENABLED)
    gatectl = fg.install(fake_tools, fg.scenario("enforced_allow"))
    cw.poll("--no-start")  # the item, no round
    with Store.open() as store:
        item = store.conn.execute("SELECT id FROM items").fetchone()[0]
        rid = add_round(
            store.conn, item, head_sha=ff.SHA, tier=0, drafted_at=TS, meta=json.dumps(good_meta()),
            revision=1, tier_reasons="[]",
        )  # fmt: skip
        blob = b'{"event":"comment"}'
        store.conn.execute(
            "INSERT INTO revisions (round_id, n, kind, author, sha256, size, blob, created_at)"
            " VALUES (?, 1, 'draft', NULL, ?, ?, ?, ?)",
            (rid, hashlib.sha256(blob).hexdigest(), len(blob), blob, TS),
        )
        store.append_event(
            item, "round_state", {"round": rid, "from": None, "to": "queued", "reason": "x"},
            round_id=rid,
        )  # fmt: skip
    return cw, gatectl, rid


def test_poll_gates_a_drafted_round_and_show_prints_the_record(cycle: Any) -> None:
    cw, gatectl, rid = cycle
    cw.poll()
    assert len([c for c in gatectl.calls if c.extra.get("command") == "check"]) == 1
    code, doc = cw.rw.json("show", rid)
    assert code == 0
    assert_valid(doc["round"]["post_gate"], "defs", "gate")  # the test's meta is not review-run's
    assert doc["round"]["post_gate"]["enforced"] is True
    assert doc["round"]["auto_blocked_by"] == []
    cw.poll()
    assert len([c for c in gatectl.calls if c.extra.get("command") == "check"]) == 1


def test_poll_no_start_gates_nothing(cycle: Any) -> None:
    cw, gatectl, _ = cycle
    cw.poll("--no-start")
    assert gatectl.calls == []


def test_status_reports_gatectl_stats_for_enabled_policies(cycle: Any, fake_tools: Toolbox) -> None:
    cw, _, _ = cycle
    record = {
        "policy": POST, "repo": REPO, "recommend": "not_yet", "upper_bound": 0.5, "current": True,
        "configured": True,
    }  # fmt: skip
    fg.install(fake_tools, fg.world({POST: fg.policy()}, stats=[record]))
    code, doc = cw.rw.json("status")
    assert code == 0
    assert_valid(doc, "cli/status")
    assert doc["gatectl"] == [{"policy": POST, "repo": REPO, "stats": record}]


def test_status_is_not_configured_without_gatectl_or_policies(
    cycle: Any, fake_tools: Toolbox
) -> None:
    cw, _, _ = cycle
    fake_tools.remove("gatectl")
    code, doc = cw.rw.json("status")
    assert code == 0 and doc["gatectl"] == "not_configured"
    assert_valid(doc, "cli/status")
