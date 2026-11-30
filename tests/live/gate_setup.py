"""A private gatectl configuration with rule-only policies (no model session, no spend)."""

from __future__ import annotations

from typing import Any

import yaml

from tests.live.ptyrun import PtySession
from tests.live.world import LiveWorld

# Allows every declared input except risk tier 3. `repo` and `head_sha` are required, as the
# interface asks of a review-watch policy.
RULE_POLICY: dict[str, Any] = {
    "state": "shadow",
    "input": {"require": ["repo", "head_sha"]},
    "checks": [
        {
            "name": "not-tier-3",
            "type": "rule",
            "when": [{"path": "risk_tier", "op": "in", "value": [3]}],
            "then": "deny",
            "else": "allow",
        }
    ],
}


def write_gatectl_config(world: LiveWorld, policies: dict[str, dict[str, Any]]) -> None:
    path = world.xdg_config / "gatectl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"policies": policies}), encoding="utf-8")


def set_state(world: LiveWorld, policy: str, state: str, repo: str | None = None) -> None:
    """`gatectl set` needs a human: run it on a pseudo-terminal and confirm."""
    argv = [str(world.settings.tool("gatectl")), "set", policy, state]
    if repo:
        argv += ["--repo", repo]
    session = PtySession(argv, world.env(), world.work)
    session.read(2.0)
    session.send("y\r")
    result = session.finish(30)
    assert result.code == 0, (
        f"gatectl set {policy} {state}: exit {result.code}: {result.output[-300:]}"
    )
