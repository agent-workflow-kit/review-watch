"""A drafted round on a real sandbox PR without a model session.

The real forgectl lists the real request and the real review-watch creates the item and the round;
only ``review-run`` is a fake (the repo's own, from ``tests/fakebin``), so the draft costs nothing.
The draft is then posted by the real ``pr-comment`` through the real ``forgectl``. This is the
workhorse of the posting, editing, gate, prune and TUI checks; the tests that need a real model
session say so and reserve budget.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.live.forge import SandboxFactory, SandboxPr
from tests.live.world import LiveWorld, parse_json

LIST_ATTEMPTS = 9
LIST_WAIT = 10.0  # seconds between polls while a host's search index catches up


@dataclass
class Seeded:
    pr: SandboxPr
    item: str
    round_id: str
    run_id: str
    fake: Toolbox
    shim: Path


def poll_until_item(world: LiveWorld, pr: SandboxPr, *, start: bool, **kw: Any) -> dict[str, Any]:
    """Poll until the item for ``pr`` exists (hosts index review requests with a delay)."""
    flags = [] if start else ["--no-start"]
    last = ""
    for _ in range(LIST_ATTEMPTS):
        world.budget.check_time()
        out, report = world.rw_json("poll", *flags, timeout=1500, **kw)
        assert out.code == 0, out.describe()
        found = list_items(world, pr)
        if found:
            return found[0]
        last = out.describe()
        time.sleep(LIST_WAIT)
    raise AssertionError(f"{pr.ref} never appeared after {LIST_ATTEMPTS} polls; last: {last}")


def list_items(world: LiveWorld, pr: SandboxPr) -> list[dict[str, Any]]:
    out = world.rw("list", "--all", "--pr", pr.ref, "--json")
    assert out.code == 0, out.describe()
    items: list[dict[str, Any]] = parse_json(out)["items"]
    return items


def install_fake_review_run(world: LiveWorld) -> tuple[Toolbox, FakeTool, Path]:
    box = Toolbox(world.root / "fakes")
    fake = fr.install(box, fr.world())
    return box, fake, box.bin_dir / "review-run"


def seed_drafted_round(
    world: LiveWorld,
    factory: SandboxFactory,
    *,
    extra_rw: dict[str, Any] | None = None,
    edit_draft: Callable[[dict[str, Any]], None] | None = None,
    expect: tuple[str, ...] = ("drafted",),
    pr: SandboxPr | None = None,
) -> Seeded:
    """Open a PR that requests the reviewer, then run poll twice: launch (fake), then finalize."""
    pr = pr or factory.open_pr()
    box, fake, shim = install_fake_review_run(world)
    world.write_configs(extra_rw=extra_rw, tool_overrides={"review_run": shim})
    item = poll_until_item(world, pr, start=True)
    run_id, labels = _created_run(world, shim)
    done = fr.run(run_id, state="done", pr=pr.ref, head_sha=pr.head_sha, labels=labels)
    draft = fr.draft(run_id, pr.ref, pr.head_sha)
    path = pr.files[0]
    draft["anchor"].update(
        base_ref=pr.default_branch, base_sha=pr.base_sha, merge_base_sha=pr.base_sha
    )
    draft["findings"][0]["path"] = path
    draft["findings"][0]["line"] = 2
    if edit_draft is not None:
        edit_draft(draft)
    fake.set_scenario(
        fr.world(
            overlay={run_id: {k: v for k, v in done.items() if k != "run_id"}},
            drafts={run_id: draft},
        )
    )
    out = world.rw("poll", "--json", timeout=1500)
    assert out.code == 0, out.describe()
    latest = list_items(world, pr)[0]["latest_round"]
    assert latest and latest["state"] in expect, (
        f"round is {latest and latest['state']}, wanted {expect}"
    )
    return Seeded(pr, item["id"], latest["id"], run_id, box, shim)


def _created_run(world: LiveWorld, shim: Path) -> tuple[str, list[str]]:
    out = world.tool("review_run", "list", "--json", path=shim)
    assert out.code == 0, out.describe()
    doc = parse_json(out)
    runs = doc["runs"] if isinstance(doc, dict) else doc
    assert runs, "the fake review-run created no run: did poll launch?"
    run = runs[0]
    return str(run["run_id"]), list(run["labels"])


def skip_unless(condition: bool, reason: str) -> None:
    if not condition:
        pytest.skip(reason)
