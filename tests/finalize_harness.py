"""Shared setup for the finalize tests (#23): the launch harness plus a finalizer, the fake
pr-comment and helpers that put a round in the state a launch leaves it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from review_watch import finalize as fz
from review_watch import leases as lz
from tests import fakes_pr_comment as fpc
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.launch_harness import Env, labels, make_env

PR1 = "github.com/acme/widgets#1"
RUN = "rr-aaaaaaaa"
JOB = "jb-aaaaaa22"


@dataclass
class FEnv:
    env: Env
    fin: fz.Finalizer
    pc: FakeTool

    def __getattr__(self, name: str) -> Any:
        return getattr(self.env, name)

    def make_finalizer(self, **kw: Any) -> fz.Finalizer:
        e = self.env
        settings = fz.FinalizeSettings.from_config(e.loaded, e.root)
        return fz.Finalizer(e.db, lz.Leases(e.db), e.book, settings, e.loaded, **kw)

    def running(
        self,
        run: dict[str, Any] | None = None,
        *,
        job: str | None = None,
        attempt: int = 1,
        state: str = "running",
        pr_n: int = 1,
        **cols: Any,
    ) -> tuple[str, str]:
        """A round the way a launch leaves it: ``running`` with its run (seeded in the fake
        review-run, labelled for the round) and/or its job. Returns (item id, round id)."""
        item, rid = self.env.new_round(pr_n)
        sets = {
            "state": state,
            "queue_reason": None,
            "attempt": attempt,
            "job_id": job,
            **cols,
        }
        if state == "escalated":
            sets.setdefault("escalation_kind", "session")
            sets.setdefault("escalations", 1)
            sets.setdefault("escalated_since", "2026-10-02T10:00:00.000000Z")
        if run is not None:
            sets["run_id"] = run["run_id"]
            sets["run_ids"] = json.dumps([run["run_id"]])
        marks = ", ".join(f"{k} = ?" for k in sets)
        self.env.db.conn.execute(f"UPDATE rounds SET {marks} WHERE id = ?", (*sets.values(), rid))
        return item, rid

    def outbox(self, hook: str | None = None) -> list[Any]:
        rows = self.env.db.pending_outbox(1000)
        return [r for r in rows if hook is None or r.hook == hook]

    def steps(self, rid: str) -> list[str]:
        item = rid.split("#")[0]
        evs = self.env.db.list_events(item)
        return [e.data["step"] for e in evs if e.kind == "finalize"]

    def reasons(self, rid: str) -> list[str]:
        item = rid.split("#")[0]
        evs = self.env.db.list_events(item)
        return [e.data["reason"] for e in evs if e.kind == "round_state" and e.data["from"]]


def make_fenv(
    tmp_path: Path,
    tools: Toolbox,
    *,
    rr: dict[str, Any] | None = None,
    jc: dict[str, Any] | None = None,
    pc: dict[str, Any] | None = None,
    extra: str = "",
    **kw: Any,
) -> FEnv:
    pc_tool = fpc.install(tools, pc if pc is not None else fpc.world())
    env = make_env(tmp_path, tools, rr=rr, jc=jc, extra=extra)
    settings = fz.FinalizeSettings.from_config(env.loaded, env.root)
    fin = fz.Finalizer(env.db, lz.Leases(env.db), env.book, settings, env.loaded, **kw)
    return FEnv(env, fin, pc_tool)


def run_obj(round_item: str, state: str = "done", run_id: str = RUN, n: int = 1, **kw: Any) -> Any:
    """A run object labelled for round ``n`` of ``round_item`` on the first fake pull request."""
    kw.setdefault("pr", PR1)
    return fr.run(run_id, state=state, labels=labels(round_item, n), **kw)


def rr_world(run: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return fr.world([run], **kw)
