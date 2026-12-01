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
        {"base_ref": "b" * 256},  # the schema allows 255
        {"repo": "Not A Repo"},
        {"pr": "github.com/acme/widgets"},  # no #N
        {"head_sha": "A" * 40},
        {"head_sha": "x" * 300},
        {"tier": 4},
    ],
)
def test_an_unusable_declared_field_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(gate.GateInputInvalid):
        good_input(**change)


def test_a_base_ref_of_255_characters_is_the_longest_that_fits_the_schema() -> None:
    assert_valid(good_input(base_ref="b" * 255), "gate-input")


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
    assert gate.acts(rec, POST) and rec["attempts"] == 1 and rec["outcome"] is None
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
    assert gate.acts(w.row()["records"]["post_gate"], POST)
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
    assert gate.acts(world.row()["records"]["post_gate"], POST)
    assert world.row()["records"]["auto_blocked_by"] == []


def test_an_incomplete_file_list_blocks(tmp_path: Path, fake_tools: Toolbox) -> None:
    files = {**files_for(), "files_complete": False}
    w = World(tmp_path, fake_tools, forge=fix(ff.world(prs=[snap()],
              files={GH_PR: files})))  # fmt: skip
    w.step()
    blocked = w.row()["records"]["auto_blocked_by"]
    assert "facts_unbound" in blocked and "off_limits" in blocked and w.checks() == []
    assert w.row()["tier"] == 0  # unbound facts never replace the draft's stored tier


def test_a_failed_read_blocks_and_keeps_the_stored_tier(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = World(tmp_path, fake_tools)
    w.forge.set_scenario(
        fix(ff.world(prs=[snap()], files={GH_PR: files_for()},
                     faults=[ff.fault(command="files", error=ff.error("upstream_error"))]))
    )  # fmt: skip
    w.step()
    assert "facts_unbound" in w.row()["records"]["auto_blocked_by"]
    assert w.row()["tier"] == 0 and w.checks() == []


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
    assert not gate.acts(rec, POST)
    w.step()
    assert len(w.checks()) == 1  # final: never called again
    assert w.row()["state"] == "drafted"


def test_a_warning_means_no_action(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools, gatectl=fg.scenario("warning"))
    w.step()
    row = w.row()
    assert row["records"]["post_gate"]["warnings"] == ["definition_changed"]
    assert not gate.acts(row["records"]["post_gate"], POST)
    assert row["records"]["auto_blocked_by"] == ["gate_warning"]


def test_an_allow_without_an_id_does_not_act(tmp_path: Path, fake_tools: Toolbox) -> None:
    scenario = fg.world({POST: fg.policy(no_id=True)})
    w = World(tmp_path, fake_tools, gatectl=scenario)
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert rec["decision_id"] is None and rec["decision"] == "allow" and not gate.acts(rec, POST)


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
    assert gate.acts(record, POST) is False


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
    assert gate.acts(rec, POST) and rec["attempts"] == 2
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
    assert rec["error"] == "gate_error" and not gate.acts(rec, POST)
    # every field of the schema but the revert detector's optional memory
    assert set(rec) == set(
        json.loads(Path("schemas/defs.json").read_text())["$defs"]["gate"]["properties"]
    ) - {"revert_outcome"}


GONE = object()  # a key the test removes from the answer


def _answer(**fields: Any) -> dict[str, Any]:
    if "decision_id" in fields and fields["decision_id"] is None:
        # no decision was recorded: no id and, unless the test sets one, no hash
        fields = {"input_sha256": GONE} | fields | {"decision_id": GONE}
    base: dict[str, Any] = {
        "schema_version": 1, "decision_id": "gd-aaaaaaaaaaaa", "policy": POST,
        "scope": REPO, "state": "enforced", "shadow": False, "enforced": True,
        "decision": "allow", "reason": "all_passed", "fingerprint": "sha256:" + "a" * 64,
        "checks": [], "warnings": [], "error": None, "input_sha256": "a" * 64,
    }  # fmt: skip
    return {k: v for k, v in (base | fields).items() if v is not GONE}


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
        # not_applicable never carries shadow or enforced true, an id, a check or state off (R5)
        (
            _answer(
                reason="not_applicable",
                decision_id=None,
                state="shadow",
                shadow=True,
                enforced=False,
            ),
            0,
        ),
        (
            _answer(
                reason="not_applicable", decision_id=None, state="off", shadow=False, enforced=False
            ),
            0,
        ),
        (
            _answer(reason="not_applicable", state="shadow", shadow=False, enforced=False),
            0,
        ),  # an id
        (
            _answer(
                reason="not_applicable",
                decision_id=None,
                state="shadow",
                shadow=False,
                enforced=False,
                checks=[{"name": "x"}],
            ),
            0,
        ),
        (
            _answer(
                reason="not_applicable",
                decision_id=None,
                state="shadow",
                shadow=False,
                enforced=False,
            ),
            11,
        ),  # not_applicable exits 0 in every state
        # the pinned schema's required keys, its pairing and its closed lists (R11)
        (_answer(fingerprint=GONE), 0),
        (_answer(checks=GONE), 0),
        (_answer(reason=GONE), 0),
        (_answer(error=GONE), 0),
        (_answer(scope=GONE), 0),
        (_answer(scope="github.com/other/repo"), 0),
        (_answer(extra="boom"), 0),  # no top-level key the schema does not list
        (_answer(input_sha256=GONE), 0),  # an id without its hash
        (_answer(decision_id=GONE), 0),  # a hash without its id
        (_answer(decision_id=None, input_sha256="a" * 64), 0),
        (_answer(input_sha256="A" * 64), 0),
        (_answer(fingerprint="sha256:xyz"), 0),
        (_answer(checks={}), 0),
        (_answer(reason="check_denied"), 0),  # an allow is all_passed
        (_answer(reason="made_up"), 0),
        (_answer(reason=None), 0),  # reason is null only when the decision is
        (
            _answer(
                state="off",
                shadow=False,
                enforced=False,
                decision=None,
                reason="all_passed",
                decision_id=None,
            ),
            0,
        ),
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
    doc = _answer(checks=[{"name": "x", "detail": "<script>alert(1)</script> boom"}])
    w = World(tmp_path, fake_tools, gatectl=faulty(raw={"stdout": json.dumps(doc), "exit": 0}))
    w.step()
    stored = json.dumps(w.row()["records"])
    assert "script" not in stored and "boom" not in stored
    assert gate.acts(w.row()["records"]["post_gate"], POST)


def result(doc: object, code: int = 0) -> gateway.Result:
    return gateway.Result((), gateway.Outcome.EXITED, code, stdout=json.dumps(doc))


def pinned_golden(name: str) -> Any:
    path = Path("tests/schemas/gatectl/golden") / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("name", "repo", "code", "state", "decision", "enforced"),
    [
        ("check-shadow-allow", "github.com/org/repo", 0, "shadow", "allow", False),
        ("check-enforced-deny", "github.com/org/repo", 11, "enforced", "deny", True),
        ("check-off", "github.com/org/repo", 0, "off", None, False),
        ("check-not-applicable", "*", 0, "not_applicable", "allow", False),
    ],
)
def test_gatectls_own_goldens_are_accepted_as_they_are(
    name: str, repo: str, code: int, state: str, decision: str | None, enforced: bool
) -> None:
    reply = gate.parse_check(result(pinned_golden(name), code), "auto-merge", repo)
    assert reply.record is not None
    assert (reply.record["state"], reply.record["decision"], reply.record["enforced"]) == (
        state,
        decision,
        enforced,
    )


def test_not_applicable_under_a_shadow_scope_is_a_real_answer_and_never_acts() -> None:
    doc = _answer(
        reason="not_applicable", decision_id=None, state="shadow", shadow=False, enforced=False
    )
    reply = gate.parse_check(result(doc), POST, REPO)
    assert reply.record is not None and reply.record["state"] == "not_applicable"
    assert not gate.acts(reply.record, POST)


def test_an_off_answer_is_final_and_never_called_again(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools, gatectl=fg.scenario("off"))
    for _ in range(3):
        w.step()
    assert len(w.checks()) == 1 and w.row()["records"]["post_gate"]["state"] == "off"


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


def test_a_final_record_is_never_called_again_in_later_cycles(world: World) -> None:
    world.step()  # the record is final; whatever happens next (the post is #34's) is a new cycle
    before = world.row()
    for _ in range(2):
        world.step()
    assert len(world.checks()) == 1 and world.row()["records"] == before["records"]
    assert world.row()["state"] == "drafted"


def test_an_interrupt_after_the_answer_is_stored_never_calls_the_gate_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gate.GateStep._commit
    seen = {"n": 0}

    def interrupt_after_the_answer(self: Any, held: Any, row: Any, mutate: Any) -> Any:
        seen["n"] += 1
        stored = real(self, held, row, mutate)  # 1: the write-ahead, 2: the answer
        if seen["n"] == 2:
            raise KeyboardInterrupt
        return stored

    monkeypatch.setattr(gate.GateStep, "_commit", interrupt_after_the_answer)
    with pytest.raises(KeyboardInterrupt):
        world.step()
    monkeypatch.setattr(gate.GateStep, "_commit", real)
    before = world.row()
    assert gate.acts(before["records"]["post_gate"], POST)
    world.step()
    world.step()
    assert len(world.checks()) == 1 and world.row()["records"] == before["records"]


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
    assert gate.acts(world.row()["records"]["post_gate"], POST)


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
    assert gate.acts(records["post_gate"], POST) and gate.acts(records["approve_gate"], APPROVE)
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
    assert not gate.acts(records["post_gate"], POST) and not gate.acts(
        records["approve_gate"], APPROVE
    )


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
    assert gate.acts(records["post_gate"], POST) and "approve_gate" not in records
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
    assert gate.acts(records["post_gate"], POST)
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


# --- review round 1 ---------------------------------------------------------------------------

AUTHOR_KEY = "github.com:u-alice"


def final_record(policy: str, **fields: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "policy": policy, "decision_id": "gd-aaaaaaaaaaaa", "decision": "allow",
        "enforced": True, "state": "enforced", "warnings": [], "error": None, "attempts": 1,
        "outcome": None, "checked_at": TS,
    }  # fmt: skip
    return rec | fields


def error_record(policy: str, attempts: Any) -> dict[str, Any]:
    return final_record(
        policy, decision_id=None, decision=None, enforced=False, state=None, error="gate_error",
        attempts=attempts,
    )  # fmt: skip


def put_records(w: World, records: dict[str, Any]) -> None:
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(records), w.round)


def test_a_global_author_entry_blocks_before_any_gate_call(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    config = ENABLED + f"authors:\n  '{AUTHOR_KEY}':\n    auto_post: false\n"
    w = World(tmp_path, fake_tools, config=config)
    w.step()
    assert "author_rule" in w.row()["records"]["auto_blocked_by"] and w.checks() == []


def test_a_global_author_tier_limit_blocks_a_draft_above_it(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    config = ENABLED + f"authors:\n  '{AUTHOR_KEY}':\n    max_post_tier: 0\n"
    big = snap(additions=200, deletions=0)
    w = World(
        tmp_path, fake_tools, config=config,
        forge=fix(ff.world(prs=[big], files={GH_PR: files_for()})),
    )  # fmt: skip
    w.step()
    blocked = w.row()["records"]["auto_blocked_by"]
    assert "author_rule" in blocked and w.checks() == []


def test_the_per_repo_effective_settings_do_not_carry_authors(tmp_path: Path) -> None:
    config = ENABLED + f"authors:\n  '{AUTHOR_KEY}':\n    auto_post: false\n"
    loaded = load_config(str(write_config(tmp_path / "config.yaml", [GH], config)))
    assert loaded.settings.authors  # the map is global only
    effective = loaded.for_repo(REPO)
    assert "authors" not in type(effective).model_fields
    assert not hasattr(effective, "authors")


def count_bindings(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real = gate.bind_facts
    seen: list[int] = []

    def counting(*args: Any, **kwargs: Any) -> Any:
        seen.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(gate, "bind_facts", counting)
    return seen


def test_the_approve_rules_reuse_the_binding_when_no_post_call_is_needed(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = approve_world(tmp_path, fake_tools)
    put_records(w, {"post_gate": final_record(POST)})
    bindings = count_bindings(monkeypatch)
    w.step()
    assert len(bindings) == 1
    assert [c.extra["policy"] for c in w.checks()] == [APPROVE]


def test_a_post_call_is_followed_by_a_second_binding_for_the_approve_rules(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = approve_world(tmp_path, fake_tools)
    bindings = count_bindings(monkeypatch)
    w.step()
    assert len(bindings) == 2
    assert [c.extra["policy"] for c in w.checks()] == [POST, APPROVE]


def test_an_approve_input_that_turns_invalid_stores_facts_unbound(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gate.build_input

    def refuse_approve(**kwargs: Any) -> dict[str, Any]:
        if kwargs["action"] == "approve":
            raise gate.GateInputInvalid("anchor")
        return real(**kwargs)

    monkeypatch.setattr(gate, "build_input", refuse_approve)
    w = approve_world(tmp_path, fake_tools)
    report = w.step()
    records = w.row()["records"]
    assert gate.acts(records["post_gate"], POST) and "approve_gate" not in records
    assert records["auto_blocked_by"] == ["facts_unbound"] and report.blocked == 1
    assert [c.extra["policy"] for c in w.checks()] == [POST]


def test_a_moved_head_never_replaces_the_stored_tier(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = World(tmp_path, fake_tools, tier=2, tier_reasons='["lines_medium"]')
    w.forge.set_scenario(fix(ff.world(prs=[snap(head_sha=H2)], files={GH_PR: files_for(H2)})))
    w.step()
    row = w.row()
    assert "head_moved_since_draft" in row["records"]["auto_blocked_by"]
    assert row["tier"] == 2 and row["tier_reasons"] == ["lines_medium"] and w.checks() == []


@pytest.mark.parametrize("attempts", [True, "2", -1, 1.5, None, [3]])
def test_a_corrupt_attempt_count_is_spent_and_other_rounds_are_still_gated(
    world: World, attempts: Any
) -> None:
    with Store.open() as store:
        bad_item = add_item(store.conn, 8)
        add_round(
            store.conn, bad_item, head_sha=SHA, tier=0, drafted_at=TS, revision=1,
            meta=json.dumps(good_meta()), tier_reasons="[]",
            gate_records=json.dumps({"post_gate": error_record(POST, attempts)}),
        )  # fmt: skip
    world.sql("UPDATE rounds SET drafted_at = ? WHERE id = ?", "2026-10-03T09:00:00.000000Z",
              world.round)  # fmt: skip
    report = world.step()
    assert report.skipped == 1 and report.called == 1
    assert len(world.checks()) == 1  # the corrupt round was not called
    assert gate.acts(world.row()["records"]["post_gate"], POST)


@pytest.mark.parametrize("kind", ["final", "exhausted"])
def test_a_record_of_another_policy_counts_as_absent(
    tmp_path: Path, fake_tools: Toolbox, kind: str
) -> None:
    renamed = "review-post-2"
    w = World(
        tmp_path, fake_tools, config=f"auto_post:\n  enabled: true\n  policy: {renamed}\n",
        gatectl=fg.world({POST: fg.policy(), renamed: fg.policy()}),
    )  # fmt: skip
    old = final_record(POST) if kind == "final" else error_record(POST, 3)
    put_records(w, {"post_gate": old})
    w.step()
    rec = w.row()["records"]["post_gate"]
    assert [c.extra["policy"] for c in w.checks()] == [renamed]
    assert rec["policy"] == renamed and rec["attempts"] == 1  # the count restarted
    assert gate.acts(rec, renamed) and not gate.acts(rec, POST)


def test_a_record_of_another_policy_never_acts() -> None:
    assert gate.acts(final_record(POST), POST) and not gate.acts(final_record(POST), APPROVE)


def stats_calls(w: World) -> int:
    return len([c for c in w.gatectl.calls if c.extra.get("command") == "stats"])


def test_status_stops_starting_reads_when_the_time_budget_is_spent(world: World) -> None:
    loaded = load_config(str(world.config))
    repos = [REPO, "github.com/acme/other"]
    ticks = iter([0.0, 1.0, 31.0])  # the start, the first pair, the second pair (over budget)
    assert gate.status_stats(loaded, repos, budget=30.0, clock=lambda: next(ticks)) == []
    assert stats_calls(world) == 1


def test_status_reads_every_pair_within_the_budget_and_caps_the_pairs_at_twenty(
    world: World,
) -> None:
    loaded = load_config(str(world.config))
    repos = [f"github.com/acme/r{n:02d}" for n in range(25)]
    assert gate.status_stats(loaded, repos) == []
    assert stats_calls(world) == 20


# --- backing off a blocked binding (#94) ------------------------------------------------------

HOUR = 3600.0


class Epoch:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def blocked_world(tmp_path: Path, fake_tools: Toolbox) -> World:
    other = snap(author_association="NONE")  # tier 3: blocked without a gate call
    return World(tmp_path, fake_tools, forge=fix(ff.world(prs=[other], files={GH_PR: files_for()})))


def memory(w: World) -> Any:
    return w.row()["records"].get(gate.BACKOFF_KEY)


def test_a_blocked_round_is_not_bound_again_within_the_interval(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    first = len(w.forge_reads())
    assert first >= 4 and "tier_too_high" in w.row()["records"]["auto_blocked_by"]
    clock.now += HOUR - 1
    report = w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) == first and report.deferred == {"bind_backoff": 1}
    clock.now += 1
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) == 2 * first  # due again at the interval


def test_without_a_backoff_a_blocked_round_is_bound_every_cycle(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = blocked_world(tmp_path, fake_tools)
    w.step()
    first = len(w.forge_reads())
    w.step()
    assert len(w.forge_reads()) == 2 * first and memory(w) is None


def test_a_never_gated_round_is_bound_at_once(world: World) -> None:
    world.step(backoff=HOUR, epoch=Epoch())
    assert world.forge_reads() and len(world.checks()) == 1
    assert memory(world) is None  # a gate ran: nothing to back off from


def test_a_block_that_clears_without_a_push_is_found_after_the_interval(world: World) -> None:
    clock = Epoch()
    failing = snap()
    failing["ci"] = {**failing["ci"], "state": "failing"}
    world.forge.set_scenario(fix(ff.world(prs=[failing], files={GH_PR: files_for()})))
    world.step(backoff=HOUR, epoch=clock)
    assert "ci_not_passing" in world.row()["records"]["auto_blocked_by"] and memory(world)
    world.forge.set_scenario(fix(ff.world(prs=[snap()], files={GH_PR: files_for()})))
    world.step(backoff=HOUR, epoch=clock)
    assert world.checks() == []  # still inside the interval
    clock.now += HOUR
    world.step(backoff=HOUR, epoch=clock)
    assert gate.acts(world.row()["records"]["post_gate"], POST)
    assert memory(world) is None


def test_the_memory_survives_a_restart_and_names_head_and_time(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = blocked_world(tmp_path, fake_tools)
    w.step(backoff=HOUR, epoch=Epoch(5.0))
    mem = memory(w)
    assert mem["head_sha"] == SHA and mem["at"] == 5.0 and isinstance(mem["mark"], int)
    before = len(w.forge_reads())
    w.step(backoff=HOUR, epoch=Epoch(6.0))  # a new step object on the stored state
    assert len(w.forge_reads()) == before


def test_a_transition_after_the_binding_voids_the_memory(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    # stale and back to drafted (anchor_restored) leaves a round_state event behind
    w = blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    before = len(w.forge_reads())
    with Store.open() as store:
        store.append_event(
            w.item, "round_state",
            {"round": w.round, "from": "stale", "to": "drafted", "reason": "anchor_restored"},
            round_id=w.round,
        )  # fmt: skip
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


def test_a_memory_for_another_head_is_not_honored(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    before = len(w.forge_reads())
    records = w.row()["records"]
    records[gate.BACKOFF_KEY]["head_sha"] = H2
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(records), w.round)
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


@pytest.mark.parametrize(
    "damage",
    [
        "junk",
        [],
        None,
        {},
        {"at": 1_000_000.0},  # head and mark missing
        {"head_sha": SHA, "at": "now", "mark": 1},
        {"head_sha": SHA, "at": True, "mark": 1},
        {"head_sha": SHA, "at": float("nan"), "mark": 1},
        {"head_sha": SHA, "at": float("inf"), "mark": 1},
        {"head_sha": SHA, "at": 10**400, "mark": 1},  # beyond float range
        {"head_sha": SHA, "at": -(10**400), "mark": 1},
        {"head_sha": SHA, "at": 2_000_000.0, "mark": 1},  # the future: a clock that went back
        {"head_sha": SHA, "at": 1_000_000.0, "mark": "1"},
        {"head_sha": SHA, "at": 1_000_000.0, "mark": True},
    ],
)
def test_a_damaged_memory_means_due_never_never(
    tmp_path: Path, fake_tools: Toolbox, damage: Any
) -> None:
    w = blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    before = len(w.forge_reads())
    records = w.row()["records"]
    if isinstance(damage, dict) and type(damage.get("mark")) is int:  # a real mark, bad rest
        damage = {**damage, "mark": records[gate.BACKOFF_KEY]["mark"]}
    records[gate.BACKOFF_KEY] = damage
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(records), w.round)
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


def test_a_failed_read_leaves_no_memory_and_is_retried_next_cycle(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = World(tmp_path, fake_tools)
    w.forge.set_scenario(
        fix(ff.world(prs=[snap()], files={GH_PR: files_for()},
                     faults=[ff.fault(command="files", error=ff.error("upstream_error"))]))
    )  # fmt: skip
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    assert "facts_unbound" in w.row()["records"]["auto_blocked_by"] and memory(w) is None
    before = len(w.forge_reads())
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


@pytest.mark.parametrize("flag", ["edited", "reanchored"])
def test_an_edited_or_reanchored_round_stores_no_memory(
    tmp_path: Path, fake_tools: Toolbox, flag: str
) -> None:
    w = World(tmp_path, fake_tools, **{flag: 1})  # pyright: ignore[reportArgumentType]
    w.step(backoff=HOUR, epoch=Epoch())
    assert memory(w) is None and w.row()["records"]["auto_blocked_by"] == [flag]


def test_a_transition_during_the_binding_voids_the_memory(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The mark is taken before the reads: an event written while binding is newer than it.
    w = blocked_world(tmp_path, fake_tools)
    real = gate.GateStep._hard

    def hard(self: Any, *args: Any, **kw: Any) -> Any:
        out = real(self, *args, **kw)
        self.store.append_event(
            w.item, "round_state",
            {"round": w.round, "from": "drafted", "to": "drafted", "reason": "during"},
            round_id=w.round,
        )  # fmt: skip
        return out

    clock = Epoch()
    with monkeypatch.context() as m:
        m.setattr(gate.GateStep, "_hard", hard)
        w.step(backoff=HOUR, epoch=clock)
    before = len(w.forge_reads())
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


def test_a_memory_written_while_waiting_for_the_lease_stops_the_reads(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    real = gate.GateStep._hold

    def hold(self: Any, lease: Any) -> Any:
        with Store.open() as store:  # another poller bound the round before we got the lease
            mark = int(store.conn.execute(
                "SELECT MAX(id) FROM events WHERE round_id = ? AND kind = 'round_state'",
                (w.round,),
            ).fetchone()[0])  # fmt: skip
        records = {gate.BACKOFF_KEY: {"head_sha": SHA, "at": clock.now, "mark": mark}}
        w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(records), w.round)
        return real(self, lease)

    with monkeypatch.context() as m:
        m.setattr(gate.GateStep, "_hold", hold)
        report = w.step(backoff=HOUR, epoch=clock)
    assert w.forge_reads() == [] and report.deferred == {"bind_backoff": 1}


# --- backing off an approve-blocked round (#98) -----------------------------------------------


def approve_blocked_world(tmp_path: Path, tools: Toolbox, **kw: Any) -> World:
    """The post gate allows; the approve rules block (a path outside ``auto_approve.paths``)."""
    files = {GH_PR: files_for(paths=("docs/readme.md",))}
    return World(
        tmp_path, tools, config=ENABLED + APPROVE_CONFIG,
        forge=fix(ff.world(prs=[snap()], files=files)), **kw,
    )  # fmt: skip


def test_an_approve_blocked_round_is_not_bound_again_within_the_interval(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    first = len(w.forge_reads())
    assert gate.acts(w.row()["records"]["post_gate"], POST) and memory(w) is not None
    assert "approve_gate" not in w.row()["records"] and len(w.checks()) == 1
    clock.now += HOUR - 1
    report = w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) == first and report.deferred == {"bind_backoff": 1}
    clock.now += 1
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > first and len(w.checks()) == 1  # bound again, no second call


def test_the_approve_memory_comes_from_the_binding_after_the_post_call(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    clock = Epoch(10.0)
    real = gate.GateStep._call

    def call(self: Any, *args: Any, **kw: Any) -> Any:
        clock.now = 50.0  # the gate call took time
        return real(self, *args, **kw)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(gate.GateStep, "_call", call)
        w.step(backoff=HOUR, epoch=clock)
    mem = memory(w)
    assert mem["at"] == 50.0 and mem["head_sha"] == SHA


def test_a_final_post_gate_round_blocked_at_the_approve_rules_writes_one_rev(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    with Store.open() as store:  # a transition voids the memory; the post record stays final
        store.append_event(
            w.item, "round_state",
            {"round": w.round, "from": "stale", "to": "drafted", "reason": "anchor_restored"},
            round_id=w.round,
        )  # fmt: skip
    rev = w.row()["rev"]
    w.step(backoff=HOUR, epoch=clock)
    assert memory(w) is not None and w.row()["rev"] == rev + 1
    assert len(w.checks()) == 1


def test_the_approve_memory_is_dropped_when_the_approve_gate_is_called(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    w.forge.set_scenario(fix(ff.world(prs=[snap()], files={GH_PR: files_for()})))
    w.step(backoff=HOUR, epoch=clock)
    assert [c.extra["policy"] for c in w.checks()] == [POST]  # inside the interval
    clock.now += HOUR
    w.step(backoff=HOUR, epoch=clock)
    assert [c.extra["policy"] for c in w.checks()] == [POST, APPROVE]
    assert memory(w) is None


def test_an_approve_block_after_a_failed_read_stores_no_memory(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    files = {GH_PR: files_for()}
    faults = [ff.fault(command="files", nth=2, error=ff.error("upstream_error"))]
    w = World(
        tmp_path, fake_tools, config=ENABLED + APPROVE_CONFIG,
        forge=fix(ff.world(prs=[snap()], files=files, faults=faults)),
    )  # fmt: skip
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)  # the second binding (after the post call) fails
    assert "approve_gate" not in w.row()["records"] and memory(w) is None
    before = len(w.forge_reads())
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


def test_an_approve_blocked_round_is_bound_every_cycle_without_a_backoff(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    w.step()
    first = len(w.forge_reads())
    w.step()
    assert len(w.forge_reads()) > first
    assert memory(w) is None


@pytest.mark.parametrize(
    "damage", ["junk", {"head_sha": H2, "at": 1_000_000.0, "mark": 1}, {"at": float("nan")}]
)
def test_a_damaged_approve_memory_means_due(
    tmp_path: Path, fake_tools: Toolbox, damage: Any
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    before = len(w.forge_reads())
    records = w.row()["records"]
    records[gate.BACKOFF_KEY] = damage
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(records), w.round)
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > before


def test_a_shadow_post_gate_round_blocked_at_the_approve_rules_is_not_bound_again(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools, gatectl=fg.scenario("shadow_allow"))
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    first = len(w.forge_reads())
    records = w.row()["records"]
    assert records["post_gate"]["state"] == "shadow" and "approve_gate" not in records
    assert memory(w) is not None and len(w.checks()) == 1
    clock.now += HOUR - 1
    report = w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) == first and report.deferred == {"bind_backoff": 1}
    clock.now += 1
    w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) > first and len(w.checks()) == 1  # bound again, no second call


def test_an_approve_input_that_turns_invalid_stores_the_memory_and_backs_off(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = gate.GateStep._input

    def refuse_approve(self: Any, *args: Any) -> dict[str, Any]:
        if args[-1] == "approve":
            raise gate.GateInputInvalid("anchor")
        return real(self, *args)

    monkeypatch.setattr(gate.GateStep, "_input", refuse_approve)
    w = World(
        tmp_path, fake_tools, config=ENABLED + APPROVE_CONFIG,
        forge=fix(ff.world(prs=[snap()], files={GH_PR: files_for()})),
    )  # fmt: skip
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    first = len(w.forge_reads())
    records = w.row()["records"]
    assert "facts_unbound" in records["auto_blocked_by"] and "approve_gate" not in records
    assert memory(w) is not None and [c.extra["policy"] for c in w.checks()] == [POST]
    clock.now += HOUR - 1
    report = w.step(backoff=HOUR, epoch=clock)
    assert len(w.forge_reads()) == first and report.deferred == {"bind_backoff": 1}
    assert [c.extra["policy"] for c in w.checks()] == [POST]


def test_the_second_binding_takes_its_mark_and_time_before_its_reads(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    clock = Epoch(10.0)
    with Store.open(readonly=True) as store:
        mark_before = int(store.conn.execute(
            "SELECT MAX(id) FROM events WHERE round_id = ? AND kind = 'round_state'", (w.round,)
        ).fetchone()[0])  # fmt: skip
    real = gate.GateStep._hard
    calls: list[str] = []

    def hard(self: Any, held: Any, row: Any, repo: Any, action: Any) -> Any:
        out = real(self, held, row, repo, action)
        calls.append(action)
        if len(calls) == 2:  # the binding after the post call: time passes and a transition lands
            clock.now = 500.0
            with Store.open() as store:
                store.append_event(
                    w.item, "round_state",
                    {"round": w.round, "from": "drafted", "to": "drafted", "reason": "x"},
                    round_id=w.round,
                )  # fmt: skip
        return out

    with pytest.MonkeyPatch.context() as m:
        m.setattr(gate.GateStep, "_hard", hard)
        w.step(backoff=HOUR, epoch=clock)
    assert len(calls) == 2 and len(w.checks()) == 1
    mem = memory(w)
    assert mem["at"] == 10.0 and mem["mark"] == mark_before


def test_a_round_holding_backoff_memory_that_goes_into_a_gate_call_stores_none(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = blocked_world(tmp_path, fake_tools)
    clock = Epoch()
    w.step(backoff=HOUR, epoch=clock)
    assert memory(w) is not None and "post_gate" not in w.row()["records"]
    w.forge.set_scenario(fix(ff.world(prs=[snap()], files={GH_PR: files_for()})))
    clock.now += HOUR  # the block cleared and the interval is over: the post gate is called
    w.step(backoff=HOUR, epoch=clock)
    records = w.row()["records"]
    assert gate.acts(records["post_gate"], POST) and gate.BACKOFF_KEY not in records


# --- one whoami per host and cycle (#98) ------------------------------------------------------


def whoami_calls(w: World) -> int:
    return w.forge_reads().count("whoami")


def test_the_two_bindings_of_one_gate_step_read_whoami_once(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    w = approve_world(tmp_path, fake_tools)
    w.step()
    assert len(w.checks()) == 2 and whoami_calls(w) == 1
    assert w.forge_reads().count("show") == 2  # the other reads stay fresh


def test_a_new_gate_step_reads_whoami_again(tmp_path: Path, fake_tools: Toolbox) -> None:
    w = approve_blocked_world(tmp_path, fake_tools)
    w.step()
    w.step()  # backoff 0: bound again
    assert whoami_calls(w) == 2  # one per step: the first has two bindings, the second one


def _round_facts() -> Any:
    from review_watch.bind import RoundFacts

    return RoundFacts(
        pr=GH_PR, pr_id=snap()["pr_id"], repo=REPO, round_repo=REPO, anchor_head_sha=SHA,
        anchor_base_ref="main", event="comment", edited=False, reanchored=False,
        meta=good_meta(), model_risk="low",
    )  # fmt: skip


def test_bind_facts_without_a_cache_reads_whoami_every_time(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    from review_watch.bind import bind_facts

    w = World(tmp_path, fake_tools)
    bind_facts(["forgectl"], _round_facts())
    bind_facts(["forgectl"], _round_facts())
    assert whoami_calls(w) == 2


def test_a_failed_whoami_is_never_cached(tmp_path: Path, fake_tools: Toolbox) -> None:
    from review_watch.bind import bind_facts

    faults = [ff.fault(command="whoami", nth=1, error=ff.error("auth_required"))]
    w = World(
        tmp_path, fake_tools,
        forge=fix(ff.world(prs=[snap()], files={GH_PR: files_for()}, faults=faults)),
    )  # fmt: skip
    cache: dict[str, Any] = {}
    first = bind_facts(["forgectl"], _round_facts(), identities=cache)
    assert first.failed_reads >= 1 and cache == {}
    second = bind_facts(["forgectl"], _round_facts(), identities=cache)
    third = bind_facts(["forgectl"], _round_facts(), identities=cache)
    assert second.facts.me_account_id is not None and len(cache) == 1
    assert third.facts.me_account_id == second.facts.me_account_id
    assert whoami_calls(w) == 2


def test_each_binding_gets_its_own_hosts_identity_with_one_whoami_per_host(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    from review_watch.bind import RoundFacts, bind_facts

    gl_pr = "gitlab.com/grp/sub/proj#3"
    hosts = {
        "github.com": ff.host(login="gh-me", id="u-gh"),
        "gitlab.com": ff.host("gitlab", login="gl-me", id="11"),
    }
    prs = [snap(), ff.snapshot(gl_pr)]
    w = World(tmp_path, fake_tools, forge=ff.world(hosts, prs))

    def facts(pr: str, pr_id: str, repo: str) -> RoundFacts:
        return RoundFacts(
            pr=pr, pr_id=pr_id, repo=repo, round_repo=repo, anchor_head_sha=SHA,
            anchor_base_ref="main", event="comment", edited=False, reanchored=False,
            meta=good_meta(), model_risk="low",
        )  # fmt: skip

    cache: dict[str, Any] = {}
    gh = facts(GH_PR, snap()["pr_id"], REPO)
    gl = facts(gl_pr, ff.snapshot(gl_pr)["pr_id"], "gitlab.com/grp/sub/proj")
    logins = [
        bind_facts(["forgectl"], rf, identities=cache).facts.me_login for rf in (gh, gl, gh, gl)
    ]
    assert logins == ["gh-me", "gl-me", "gh-me", "gl-me"]  # each host's own answer, never shared
    assert whoami_calls(w) == 2 and set(cache) == {"github.com", "gitlab.com"}
