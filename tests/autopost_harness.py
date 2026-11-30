"""Setup for the automatic post tests (#34): a ``drafted`` round in a real store with its real draft
(through the fake review-run and the finalizer), the fake forgectl, gatectl and pr-comment on PATH,
and one runner for the gate step with the automatic post. Everything runs through the real gateway
against the fakes; nothing talks to a host and no process is started that is not a fake."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from review_watch import autopost, gate
from review_watch.config import load_config
from review_watch.discover import CycleHealth
from review_watch.leases import Leases
from review_watch.store import Store
from tests import fakes_forgectl as ff
from tests import fakes_gatectl as fg
from tests.faketools import FakeTool, Toolbox
from tests.finalize_harness import PR1
from tests.post_harness import H1, PEnv, make_penv
from tests.test_hardrules import good_meta
from tests.test_poll import fix

POST = "review-post"
APPROVE = "review-approve"
AUTO = f"auto:{POST}"
REPO = "github.com/acme/widgets"
ENABLED = "auto_post:\n  enabled: true\n"
APPROVE_CONFIG = (
    ENABLED
    + "auto_approve:\n  enabled: true\n  trusted_author_ids: [github.com:u-alice]\n"
    + f"repos:\n  {REPO}:\n    auto_approve:\n      paths: ['src/**']\n"
)


@dataclass
class AEnv:
    p: PEnv
    gatectl: FakeTool
    errors: list[tuple[Any, ...]]
    health: CycleHealth
    real_meta: dict[str, Any]  # the meta the finalizer stored, before ``tune``

    # -- the world ------------------------------------------------------------------------------

    def set_world(
        self,
        *,
        head: str = H1,
        base: str = "main",
        ci: str = "passing",
        paths: tuple[str, ...] = ("src/app.py",),
        files_head: str | None = None,
        faults: tuple[dict[str, Any], ...] = (),
        **snap: Any,
    ) -> None:
        """The forge: PR1 at ``head`` with CI ``ci`` and the changed ``paths``."""
        pr = ff.snapshot(
            PR1, head_sha=head, base={"ref": base, "sha": "a" * 40, "is_default": True}, **snap
        )
        pr["pr_id"] = self.p.pr_id
        if ci != "passing":
            pr["ci"] = {**pr["ci"], "state": ci}
        files = ff.files_doc(PR1, files_head or head, paths)
        self.p.forge.set_scenario(fix(ff.world(prs=[pr], files={PR1: files}, faults=faults)))

    def sql(self, text: str, *args: Any) -> None:
        self.p.sql(text, *args)

    def tune(self, meta: dict[str, Any] | None = None) -> None:
        """The drafted round the way a clean low-risk review leaves it: tier 0, meta that passes
        every rule."""
        self.sql(
            "UPDATE rounds SET tier = 0, tier_reasons = '[]', meta = ?, gate_records = NULL"
            " WHERE id = ?",
            json.dumps(meta or good_meta()),
            self.p.rid,
        )

    # -- running --------------------------------------------------------------------------------

    def step(
        self,
        *,
        config: str | None = None,
        cancel: threading.Event | None = None,
        auto: bool = True,
        **kw: Any,
    ) -> gate.GateReport:
        """One gate step with the automatic post, as ``poll`` builds it (``auto=False``: the gate
        calls only, for tests of what a human does with a gated draft)."""
        loaded = self.p.f.loaded if config is None else load_config(config)
        with Store.open(self.p.root) as store:
            step = (autopost.AutoStep if auto else gate.GateStep)(
                store=store, leases=Leases(store), loaded=loaded, health=self.health,
                cancel=cancel or threading.Event(), guard=lambda: None,
                on_error=lambda *a: self.errors.append(a), **kw,
            )  # fmt: skip
            return step.run()

    # -- reading --------------------------------------------------------------------------------

    def records(self) -> dict[str, Any]:
        raw = self.p.row()["gate_records"]
        out: dict[str, Any] = json.loads(raw) if raw else {}
        return out

    def checks(self) -> list[Any]:
        return [c for c in self.gatectl.calls if c.extra.get("command") == "check"]

    def outcome_calls(self) -> list[Any]:
        return [c for c in self.gatectl.calls if c.extra.get("command") == "outcome"]

    def forge_reads(self) -> list[str]:
        return [c.extra["command"] for c in self.p.forge.calls if c.extra.get("command")]

    def state(self) -> str:
        return str(self.p.row()["state"])


def make_aenv(
    tmp_path: Path,
    tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    extra: str = ENABLED,
    gatectl: dict[str, Any] | None = None,
    pc_faults: tuple[dict[str, Any], ...] = (),
    meta: dict[str, Any] | None = None,
    finalize: bool = True,
) -> AEnv:
    p = make_penv(
        tmp_path, tools, monkeypatch, capsys, pc_faults=pc_faults, extra=extra, finalize=finalize
    )
    fgt = fg.install(tools, gatectl or fg.scenario("enforced_allow"))
    real = json.loads(p.row()["meta"]) if p.row()["meta"] else {}
    env = AEnv(p, fgt, [], CycleHealth(), real)
    if finalize:
        env.tune(meta)
    env.set_world()
    return env


def aenv_fixture(
    tmp_path: Path,
    tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Callable[..., AEnv]:
    made: list[AEnv] = []

    def build(**kw: Any) -> AEnv:
        made.append(make_aenv(tmp_path, tools, monkeypatch, capsys, **kw))
        return made[-1]

    return build
