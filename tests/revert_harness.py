"""Shared setup for the revert detector tests (#44): a merged pull request P with an approve gate
``allow`` in a real store, a revert PR R in the fake forgectl's world, the fake gatectl, and the
poll cycle (or the detector alone, with an injected clock) run against them. Nothing talks to a
host: every sibling is a fake on a private PATH."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import pytest

from review_watch import gateway, revert
from review_watch.config import LoadedConfig, load_config
from review_watch.discover import CycleHealth
from review_watch.errors import CliError
from review_watch.store import Store, format_utc
from tests import fakes_forgectl as ff
from tests import fakes_gatectl as fg
from tests.faketools import FakeTool, Toolbox
from tests.pollharness import Cli, add_item, add_round, write_config
from tests.schema_helpers import assert_valid

GH = "github.com"
REPO = f"{GH}/acme/widgets"
P_PR = f"{REPO}#7"
R_PR = f"{REPO}#9"
R2_PR = f"{REPO}#11"
P_HEAD = "1" * 40
P_MERGE = "2" * 40
R_HEAD = "3" * 40
R_MERGE = "4" * 40
R2_HEAD = "5" * 40
R2_MERGE = "6" * 40
POLICY = "review-approve"
DECISION = "gd-aaaaaaaaaaab"
TITLE = "Add the widget parser"
MARKER = "SECRETMARK-9f3a"
DAY = 86400.0
TS = "2026-10-02T09:00:00.000000Z"

P_DIFF = (
    "diff --git a/src/widget.py b/src/widget.py\n--- a/src/widget.py\n+++ b/src/widget.py\n"
    f"@@ -1,3 +1,3 @@\n import os\n-old = 1  # {MARKER}\n+new = 2  # {MARKER}\n tail\n"
)
R_DIFF = (
    "diff --git a/src/widget.py b/src/widget.py\n--- a/src/widget.py\n+++ b/src/widget.py\n"
    f"@@ -1,3 +1,3 @@\n import os\n-new = 2  # {MARKER}\n+old = 1  # {MARKER}\n tail\n"
)


def stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def gate_record(**kw: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "policy": POLICY, "decision_id": DECISION, "decision": "allow", "enforced": True,
        "state": "enforced", "warnings": [], "error": None, "attempts": 1, "outcome": None,
        "checked_at": TS,
    }  # fmt: skip
    rec.update(kw)
    return rec


class RevertWorld:
    """P (#7) merged ``p_ago`` seconds ago and R (#9, titled ``Revert "<P's title>"``) merged
    ``r_ago`` seconds ago, with the diffs, the compare answer and one approve gate ``allow``."""

    def __init__(
        self,
        tmp_path: Path,
        tools: Toolbox,
        capsys: pytest.CaptureFixture[str],
        *,
        revert_cfg: str = 'enabled: true\n  settle: "0"\n',
        extra_cfg: str = "",
        p_ago: float = 3 * DAY,
        r_ago: float = 2 * DAY,
        title: str = TITLE,
        r_title: str | None = None,
        r_over: Mapping[str, Any] | None = None,
        p_over: Mapping[str, Any] | None = None,
        compare: str | None = "ahead",
        p_diff: str = P_DIFF,
        r_diff: str = R_DIFF,
        extra_prs: tuple[Mapping[str, Any], ...] = (),
        faults: tuple[Mapping[str, Any], ...] = (),
        gate: Mapping[str, Any] | None = None,
        gatectl_faults: tuple[Mapping[str, Any], ...] = (),
        seed: bool = True,
        gate_slot: str = "approve_gate",
        round_head: str = P_HEAD,
        anchor_head: str = P_HEAD,
        reanchored: int = 0,
        item_state: str = "closed",
    ) -> None:
        self.tmp = tmp_path
        self.tools = tools
        self.now = time.time()
        self.config_path = write_config(
            tmp_path / "config.yaml",
            [GH],
            f"jobs:\n  use_jobsctl: false\nrevert:\n  {revert_cfg}" + extra_cfg,
        )
        self.rw = Cli(capsys, self.config_path)
        p_at, r_at = stamp(self.now - p_ago), stamp(self.now - r_ago)
        p_over, r_over = dict(p_over or {}), dict(r_over or {})
        p_state, r_state = p_over.pop("state", "merged"), r_over.pop("state", "merged")
        self.p = ff.snapshot(
            P_PR, state=p_state, title=title, updated_at=p_at, head_sha=P_HEAD,
            merge_commit_sha=P_MERGE, **p_over,
        )  # fmt: skip
        self.r = ff.snapshot(
            R_PR, state=r_state, title=r_title if r_title is not None else f'Revert "{title}"',
            updated_at=r_at, head_sha=R_HEAD, merge_commit_sha=R_MERGE, **r_over,
        )  # fmt: skip
        compares = (
            [{"from": P_MERGE, "to": R_MERGE, "status": compare, "diff": ""}] if compare else []
        )
        self.forge = ff.install(
            tools,
            ff.world(
                prs=[self.p, self.r, *extra_prs],
                diffs={P_PR: p_diff, R_PR: r_diff},
                compares=compares,
                faults=list(faults),
            ),
        )
        self.gatectl = fg.install(
            tools, fg.world({POLICY: fg.policy("enforced", "allow")}, faults=list(gatectl_faults))
        )
        self.seeded_decision = self._seed_decision()
        self.item = ""
        self.round = ""
        if seed:
            self.item, self.round = self.seed_round(
                gate if gate is not None else gate_record(), slot=gate_slot,
                round_head=round_head, anchor_head=anchor_head, reanchored=reanchored,
                item_state=item_state,
            )  # fmt: skip

    # -- seeding -------------------------------------------------------------------------------

    def _seed_decision(self) -> str:
        """The fake gatectl keeps decisions: one ``check`` makes ``gd-aaaaaaaaaaab`` known."""
        got = gateway.gatectl(
            ["gatectl"],
            ["check", POLICY, "--repo", REPO, "--input", "-", "--timeout", "10",
             "--actor", "auto:review-watch", "--json"],
            gate_timeout=10, stdin=json.dumps({"repo": REPO}),
        )  # fmt: skip
        assert got.returncode == 0, got.stderr
        decision = json.loads(got.stdout)
        assert decision["decision"] == "allow"
        self.gatectl_seeded_calls = len(self.gatectl.calls)
        return DECISION

    def seed_round(
        self,
        gate: Mapping[str, Any],
        *,
        slot: str = "approve_gate",
        n: int = 1,
        pr: str = P_PR,
        pr_id: str | None = None,
        round_head: str = P_HEAD,
        anchor_head: str = P_HEAD,
        reanchored: int = 0,
        item_state: str = "closed",
        updated: float | None = None,
        reviewer: str = "github.com/9000",
    ) -> tuple[str, str]:
        stamp_ = format_utc(datetime.fromtimestamp(updated or self.now - 3 * DAY, UTC))
        with Store.open() as store:
            iid = add_item(
                store.conn, n, pr=pr, pr_id=pr_id or self.p["pr_id"], repo=pr.rpartition("#")[0],
                state=item_state, updated_at=stamp_, created_at=stamp_, reviewer=reviewer,
            )  # fmt: skip
            rid = add_round(
                store.conn, iid, 1, state="posted", head_sha=round_head,
                reanchored=reanchored, gate_records=json.dumps({slot: dict(gate)}),
            )  # fmt: skip
            doc = {"schema_version": 1, "anchor": {"head_sha": anchor_head, "base_ref": "main"}}
            store.add_revision(rid, "draft", json.dumps(doc).encode())
        return iid, rid

    def set_world(self, **changes: Any) -> None:
        """Replace parts of the forge scenario (``prs``, ``diffs``, ``compares``, ``faults``)."""
        scenario = json.loads((self.forge.state_dir / "scenario.json").read_text())
        scenario.update(changes)
        self.forge.set_scenario(scenario)

    def replace_pr(self, pr: str, **changes: Any) -> None:
        scenario = json.loads((self.forge.state_dir / "scenario.json").read_text())
        for doc in scenario["prs"]:
            if doc["pr"] == pr:
                doc.update(changes)
        self.forge.set_scenario(scenario)

    # -- driving -------------------------------------------------------------------------------

    def poll(self, *extra: str, code: int = 0) -> dict[str, Any]:
        got, doc = self.rw.json("poll", *extra)
        assert got == code, doc
        if code == 0:
            assert_valid(doc, "cli/poll")
        return doc  # type: ignore[no-any-return]

    def loaded(self) -> LoadedConfig:
        return load_config(self.config_path)

    def detect(
        self,
        *,
        epoch: Callable[[], float] | None = None,
        health: CycleHealth | None = None,
        repo: str | None = None,
        cancel: threading.Event | None = None,
    ) -> revert.Detector:
        """Run the detector alone (an injected clock); returns it for its report."""
        cancel = cancel or threading.Event()

        def lost() -> NoReturn:
            raise CliError("failed", "lost", reason="lease_lost")

        with Store.open() as store:
            detector = revert.Detector(
                store=store, loaded=self.loaded(), health=health or CycleHealth(), cancel=cancel,
                guard=lambda: None, lost=lost, epoch=epoch or (lambda: self.now),
            )  # fmt: skip
            detector.run(repo)
        return detector

    # -- reading -------------------------------------------------------------------------------

    def outcome_calls(self) -> list[Any]:
        return [c for c in self.gatectl.calls if c.extra.get("command") == "outcome"]

    def decision_outcomes(self) -> list[dict[str, Any]]:
        state = json.loads((self.gatectl.state_dir / "state.json").read_text())
        return list(state["decisions"][DECISION]["outcomes"])  # type: ignore[no-any-return]

    def forge_calls(self, command: str | None = None) -> list[Any]:
        return [c for c in self.forge.calls if command is None or c.extra.get("command") == command]

    def watch(self, pr_id: str | None = None) -> dict[str, Any] | None:
        from review_watch.store import get_revert_watch

        with Store.open() as store:
            return get_revert_watch(store.conn, pr_id or self.p["pr_id"])

    def record(self, slot: str = "approve_gate") -> dict[str, Any]:
        with Store.open() as store:
            raw = store.conn.execute(
                "SELECT gate_records FROM rounds WHERE id = ?", (self.round,)
            ).fetchone()[0]
        return dict(json.loads(raw)[slot])

    def set_record(self, **changes: Any) -> None:
        with Store.open() as store:
            raw = store.conn.execute(
                "SELECT gate_records FROM rounds WHERE id = ?", (self.round,)
            ).fetchone()[0]
            records = json.loads(raw)
            records["approve_gate"].update(changes)
            store.conn.execute(
                "UPDATE rounds SET gate_records = ?, rev = rev + 1 WHERE id = ?",
                (json.dumps(records), self.round),
            )

    def events(self, kind: str) -> list[dict[str, Any]]:
        with Store.open() as store:
            rows = store.conn.execute(
                "SELECT data FROM events WHERE kind = ? AND hook IS NULL ORDER BY id", (kind,)
            ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def audit(self) -> list[dict[str, Any]]:
        from review_watch.audit import AUDIT_FILE
        from review_watch.store import state_dir

        path = state_dir() / AUDIT_FILE
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    def state_files(self) -> list[Path]:
        from review_watch.store import state_dir

        root = state_dir()
        return [p for p in root.rglob("*") if p.is_file() and p.name != "state.db-shm"]


def forge_tool(w: RevertWorld) -> FakeTool:
    return w.forge


def in_later(w: RevertWorld, seconds: float) -> Callable[[], float]:
    return lambda: w.now + seconds


__all__ = [
    "DECISION", "GH", "MARKER", "P_PR", "R_PR", "REPO", "RevertWorld", "gate_record", "in_later",
    "timedelta",
]  # fmt: skip
