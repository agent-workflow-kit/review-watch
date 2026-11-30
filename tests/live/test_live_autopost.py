"""Real automatic posting and the real gate (comments of PR #103 and the gatectl fake).

A seeded draft (fake review-run, no model), the real gatectl with a rule-only policy, the real
pr-comment and forgectl, a sandbox PR. Shadow never acts; enforced posts through the dry run and
`--expect-plan`; pr-comment's `allow_auto_approve` default of false blocks an automatic approve.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.live.gate_setup import RULE_POLICY, set_state, write_gatectl_config
from tests.live.hostview import approved_by_me, my_posts, review_count
from tests.live.seeded import Seeded, list_items, seed_drafted_round
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
POLL_ROUNDS = 4


def auto_config(world: LiveWorld, *, approve: bool = False) -> dict[str, Any]:
    assert world.sandbox is not None
    repo: dict[str, Any] = {"auto_post": {"enabled": True, "policy": "review-post"}}
    if approve:
        repo["auto_approve"] = {
            "enabled": True,
            "policy": "review-approve",
            "paths": ["live/*.txt"],
        }
    return {"repos": {world.sandbox.repo_id: repo}, "gate": {"timeout": "60s"}}


def log_lines(world: LiveWorld) -> list[dict[str, Any]]:
    path = world.state_dir / "log.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def gate_decisions(world: LiveWorld, policy: str) -> list[dict[str, Any]]:
    out = world.tool("gatectl", "decisions", "--policy", policy, "--json")
    assert out.code == 0, out.describe()
    doc = parse_json(out)
    return list(doc.get("decisions", doc.get("items", [])))


def poll_until(world: LiveWorld, seeded: Seeded, states: tuple[str, ...]) -> str:
    state = "drafted"
    for _ in range(POLL_ROUNDS):
        out = world.rw("poll", "--json", timeout=1500)
        assert out.code == 0, out.describe()
        state = list_items(world, seeded.pr)[0]["latest_round"]["state"]
        if state in states:
            break
    return state


def test_enforced_gate_posts_automatically_through_dry_run_and_expect_plan(
    world: LiveWorld,
) -> None:
    write_gatectl_config(world, {"review-post": RULE_POLICY})
    assert world.sandbox is not None
    set_state(world, "review-post", "enforced", world.sandbox.repo_id)
    seeded = seed_drafted_round(
        world, world.factory(), extra_rw=auto_config(world), expect=("drafted", "posting", "posted")
    )
    assert poll_until(world, seeded, ("posted",)) == "posted"
    assert review_count(world, seeded.pr) == 1
    lines = log_lines(world)
    gate = [r for r in lines if r.get("event") == "gate_call"]
    assert gate, "poll must have called gatectl"
    audit_path = world.state_dir / "audit.jsonl"
    records = [
        json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines() if x.strip()
    ]
    auto = [r for r in records if r["action"] == "auto_post"]
    assert {r["phase"] for r in auto} == {"attempted", "outcome"}
    assert all(r["actor"].startswith("auto:") for r in auto)
    assert gate_decisions(world, "review-post"), "gatectl must hold the decision"


def test_shadow_gate_never_posts_automatically(world: LiveWorld) -> None:
    """A shadow answer is recorded for the track record and leaves the draft for the human."""
    write_gatectl_config(world, {"review-post": RULE_POLICY})
    seeded = seed_drafted_round(
        world, world.factory(), extra_rw=auto_config(world), expect=("drafted",)
    )
    assert poll_until(world, seeded, ("posted", "posting")) == "drafted"
    assert my_posts(world, seeded.pr) == []


def test_automatic_approve_is_blocked_while_pr_comment_allow_auto_approve_is_false(
    world: LiveWorld,
) -> None:
    """PR #103: pr-comment's `allow_auto_approve` defaults to false: the approve is refused with
    `auto_approve_disabled`, one `auto_post_dry_run_failed` warning is logged, and nothing is
    approved on the host."""
    assert world.sandbox is not None
    sb = world.sandbox
    write_gatectl_config(world, {"review-post": RULE_POLICY, "review-approve": RULE_POLICY})
    set_state(world, "review-post", "enforced", sb.repo_id)
    set_state(world, "review-approve", "enforced", sb.repo_id)
    factory = world.factory()
    author_id = world.forge().call("GET", "user", role="author")["id"]

    def approve_draft(draft: dict[str, Any]) -> None:
        draft["findings"] = []
        review = draft["meta"]["review_run"]
        review["verdict"] = "approve"
        review["severity_counts"] = dict.fromkeys(review["severity_counts"], 0)

    extra = auto_config(world, approve=True)
    extra["auto_approve"] = {"trusted_author_ids": [f"{sb.host}:{author_id}"]}
    seeded = seed_drafted_round(
        world,
        factory,
        extra_rw=extra,
        edit_draft=approve_draft,
        expect=("drafted", "posting", "posted"),
    )
    poll_until(world, seeded, ("posted",))
    text = (world.state_dir / "log.jsonl").read_text(encoding="utf-8")
    warned = [ln for ln in text.splitlines() if "auto_post_dry_run_failed" in ln]
    assert len(warned) == 1, "exactly one warning per failed dry run"
    # The warning's key is pr-comment's exit code and error code: the refusal is exit 20.
    assert "exit_20:refused" in warned[0], warned[0]
    assert not approved_by_me(world, seeded.pr)
