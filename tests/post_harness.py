"""Shared setup for the accept tests (#31): a drafted round in a real store, the fake pr-comment
and the fake forgectl on PATH, and one CLI runner. Everything runs through the real gateway
against the fakes; nothing talks to a host."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from review_watch.store import Store
from tests import fakes_forgectl as ff
from tests import fakes_pr_comment as fpc
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.finalize_harness import PR1, FEnv, make_fenv, run_obj
from tests.pollharness import Cli

H1 = "a" * 40  # the head the fake review-run anchors its draft at
H2 = "c" * 40
HUMAN = "human:me"


@dataclass
class PEnv:
    f: FEnv
    item: str
    rid: str
    forge: FakeTool
    cli: Cli

    @property
    def root(self) -> Path:
        return self.f.root

    @property
    def pc(self) -> FakeTool:
        return self.f.pc

    def row(self) -> dict[str, Any]:
        with Store.open(self.root) as s:
            cur = s.conn.execute("SELECT * FROM rounds WHERE id = ?", (self.rid,))
            names = [d[0] for d in cur.description]
            return dict(zip(names, cur.fetchone(), strict=True))

    def sql(self, text: str, *args: Any) -> None:
        with Store.open(self.root) as s:
            s.conn.execute(text, args)

    def intent(self) -> dict[str, Any]:
        out: dict[str, Any] = json.loads(self.row()["post_intent"])
        return out

    def set_forge(self, head: str = H1, base: str = "main", state: str = "open") -> None:
        pr = ff.snapshot(
            PR1, head_sha=head, state=state, base={"ref": base, "sha": "a" * 40, "is_default": True}
        )
        pr["pr_id"] = self.pr_id
        self.forge.set_scenario(ff.world(prs=[pr]))

    @property
    def pr_id(self) -> str:
        return str(ff.snapshot(PR1)["pr_id"])

    def set_pc(self, scenario: dict[str, Any]) -> None:
        self.f.pc.set_scenario(scenario)

    def pc_world(
        self, *faults: dict[str, Any], head: str = H1, base: str = "main", **kw: Any
    ) -> dict[str, Any]:
        return fpc.world([fpc.pr_state(PR1, head_sha=head, base_ref=base, **kw)], faults=faults)

    def review_calls(self) -> list[Any]:
        return [c for c in self.pc.calls if c.extra.get("command") == "review"]

    def writes(self) -> list[Any]:
        return [c for c in self.pc.calls if c.extra.get("mode") == "write"]

    def dry_runs(self) -> list[Any]:
        return [c for c in self.pc.calls if c.extra.get("mode") == "dry_run"]

    def accept(
        self, *argv: str, actor: str | None = HUMAN, json_out: bool = True
    ) -> tuple[int, Any]:
        extra = ["--actor", actor] if actor else []
        code, out, err = self.cli(
            "accept", self.rid, *argv, *extra, *(["--json"] if json_out else [])
        )
        if json_out:
            return code, json.loads(out)
        return code, (out, err)

    def audit(self) -> list[dict[str, Any]]:
        path = self.root / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    def sent(self, hook: str) -> list[dict[str, Any]]:
        """Every outbox row of ``hook`` (delivered or not), as its payload."""
        with Store.open(self.root) as s:
            rows = s.conn.execute(
                "SELECT data, event_id FROM events WHERE hook = ? ORDER BY id", (hook,)
            ).fetchall()
        return [{**json.loads(r[0]), "event_id": r[1]} for r in rows]

    def outbox(self, hook: str) -> list[Any]:
        with Store.open(self.root) as s:
            return [o for o in s.pending_outbox(1000) if o.hook == hook]


def make_penv(
    tmp_path: Path,
    tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    pc_faults: tuple[dict[str, Any], ...] = (),
    extra: str = "",
    finalize: bool = True,
) -> PEnv:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.delenv("PAGER", raising=False)
    pc = fpc.world([fpc.pr_state(PR1, head_sha=H1)], faults=pc_faults)
    e = make_fenv(tmp_path, tools, rr=fr.world(), pc=pc, extra=extra)
    forge = ff.install(tools, ff.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    if finalize:
        assert e.fin.finalize(rid).outcome == "drafted"
    e.db.conn.execute("UPDATE items SET pr_id = ? WHERE id = ?", (ff.snapshot(PR1)["pr_id"], item))
    w = PEnv(e, item, rid, forge, Cli(capsys, e.config))
    w.set_forge()
    return w
