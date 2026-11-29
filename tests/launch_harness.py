"""Shared setup for the launch tests: a state store, the round writer, the fakes on PATH and a
loaded config, driven through the real gateway (real subprocess against the fake tools)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from review_watch import gateway
from review_watch import items as it
from review_watch import launch as lc
from review_watch import leases as lz
from review_watch import rounds as rz
from review_watch.config import load_config
from review_watch.store import Store
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.items_fixtures import SHA
from tests.test_rounds import mk_item

HOST = "github.com"


@dataclass
class Env:
    root: Path
    db: Store
    book: rz.Rounds
    launcher: lc.Launcher
    rr: FakeTool
    jc: FakeTool | None
    config: Path
    loaded: Any
    settings: lc.LaunchSettings

    def new_round(self, pr_n: int = 1, **item_kw: Any) -> tuple[str, str]:
        """An open item with its first round (queued, waiting_slot): (item id, round id)."""
        item_id = mk_item(self.db, pr_n=pr_n, **item_kw)
        item = self.book.items.get(item_id)
        made = self.book.create(
            item_id,
            "first_sight",
            expect_item_state=item.state,
            expect_item_rev=item.rev,
            head_sha=SHA,
            base_ref="main",
            tier=1,
            tier_reasons=("lines_medium",),
            max_rounds=3,
        )
        assert isinstance(made, rz.Created)
        return item_id, made.round.id

    def attentions(self) -> list[Any]:
        """The queued ``post-attention`` rows (the launcher enqueues them in its transaction)."""
        return [o for o in self.db.pending_outbox(1000) if o.hook == "post-attention"]

    def row(self, round_id: str) -> dict[str, Any]:
        cur = self.db.conn.execute("SELECT * FROM rounds WHERE id = ?", (round_id,))
        names = [d[0] for d in cur.description]
        return dict(zip(names, cur.fetchone(), strict=True))

    def runs_of(self, tool: FakeTool, command: str) -> list[Any]:
        return [c for c in tool.calls if c.extra.get("command") == command]

    def make_launcher(self, **kw: Any) -> lc.Launcher:
        return lc.Launcher(
            self.db,
            lz.Leases(self.db),
            self.book,
            self.settings,
            self.loaded,
            **kw,
        )


def make_env(
    tmp_path: Path,
    tools: Toolbox,
    *,
    rr: dict[str, Any] | None = None,
    jc: dict[str, Any] | None = None,
    extra: str = "",
    use_jobsctl: bool | None = None,
    **launcher_kw: Any,
) -> Env:
    """``jc`` given installs the fake jobsctl and (unless ``use_jobsctl`` says otherwise) uses
    it; without it the config says ``jobs.use_jobsctl: false``."""
    rr_tool = fr.install(tools, rr if rr is not None else fr.world())
    jc_tool = fj.install(tools, jc) if jc is not None else None
    use = (jc is not None) if use_jobsctl is None else use_jobsctl
    config = tmp_path / "config.yaml"
    config.write_text(
        f"hosts:\n  - {HOST}\njobs:\n  use_jobsctl: {'true' if use else 'false'}\n" + extra,
        encoding="utf-8",
    )
    root = tmp_path / "state" / "review-watch"
    db = Store.open(root)
    loaded = load_config(str(config))
    settings = lc.LaunchSettings.from_config(loaded, root)
    lc.ensure_jobs_dir(settings.jobs_dir)
    leases = lz.Leases(db)
    book = rz.Rounds(db, leases, it.Items(db))
    launcher = lc.Launcher(db, leases, book, settings, loaded, **launcher_kw)
    return Env(root, db, book, launcher, rr_tool, jc_tool, config, loaded, settings)


def real_backend(call: gateway.Call) -> gateway.Result:
    return gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]


def lose_answer_after(command: str, outcome: gateway.Outcome = gateway.Outcome.TIMEOUT) -> Callable:
    """A backend that runs the real (fake-tool) call and then reports ``outcome`` instead of its
    answer, for calls whose argv holds ``command``: the action happened, its answer is lost."""

    def backend(call: gateway.Call) -> gateway.Result:
        res = real_backend(call)
        if command in call.argv:
            return gateway.Result(call.argv, outcome, None)
        return res

    return backend


def labels(item_id: str, n: int = 1) -> tuple[str, str]:
    return (f"rw-item={item_id}", f"rw-round={n}")


def jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
