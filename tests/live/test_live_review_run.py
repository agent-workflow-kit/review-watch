"""The real review-run, as review-watch's launch, finalize and reject use it (comments of PR #20,
#83, #85, #86, #92, #102).

Two kinds of test. The `pre-run` hook tests start no model session by construction: the model
credential is never in the child's environment outside `billed_scope`, and the hook stops the
launch first. The `billed_scope` tests start one real headless session each, reserve budget first,
and cancel the run in a finalizer.
"""

from __future__ import annotations

import secrets
import signal
import time
from typing import Any

import pytest
import yaml

from tests.live.seeded import list_items, poll_until_item
from tests.live.util import eventually
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
ACTOR = ["--actor", "auto:review-watch"]
LABELS = ["--label", "rw-item=live", "--label", "rw-round=1"]
UNKNOWN_RUN = "rr-aaaaaaaa"  # well formed, never created: exit 10, not a usage error


def need_review_run(world: LiveWorld) -> None:
    if "review_run" not in world.settings.tools:
        pytest.skip("tools.review_run is not in the live settings")


def write_review_run_hooks(world: LiveWorld, pre_run: str) -> None:
    path = world.xdg_config / "review-run" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({"hooks": {"pre-run": [{"cmd": pre_run, "timeout": "30s"}]}}),
        encoding="utf-8",
    )


def run_state(world: LiveWorld, run_id: str) -> dict[str, Any]:
    out = world.tool("review_run", "show", run_id, "--json", timeout=300)
    assert out.code == 0, out.describe()
    doc: dict[str, Any] = parse_json(out)
    return doc


def test_pr_forms_are_canonicalized_by_forgectl(world: LiveWorld) -> None:
    """PR #20: host, URL and `host/owner/repo#N` forms name one PR (what review-run passes on)."""
    assert world.sandbox is not None
    sb = world.sandbox
    world.write_configs()
    pr = world.factory().open_pr(request_review=False)
    if sb.backend == "github":
        url = f"https://{sb.host}/{sb.repo}/pull/{pr.number}"
    else:
        url = f"https://{sb.host}/{sb.repo}/-/merge_requests/{pr.number}"
    shown = {
        parse_json(world.tool("forgectl", "show", form, "--json"))["pr"]
        for form in (pr.ref, url, pr.ref.replace(sb.host, sb.host.upper(), 1))
    }
    assert shown == {pr.ref}, shown


def test_previous_run_that_does_not_exist_is_refused_before_any_run(world: LiveWorld) -> None:
    """PR #83: `--previous` of an unknown run is exit 10, and no run is created. No model
    credential is in the environment, so even a wrong order of checks cannot spend."""
    need_review_run(world)
    world.write_configs()
    pr = world.factory().open_pr(request_review=False)
    out = world.tool(
        "review_run",
        "run",
        pr.ref,
        "--previous",
        UNKNOWN_RUN,
        "--no-wait",
        "--json",
        "--mode",
        "headless",
        *ACTOR,
        timeout=300,
    )
    assert out.code == 10, out.describe()
    listing = parse_json(world.tool("review_run", "list", "--pr", pr.ref, "--json"))
    assert (listing["runs"] if isinstance(listing, dict) else listing) == []
    assert world.tool("review_run", "show", UNKNOWN_RUN, "--no-refresh", "--json").code == 10


@pytest.mark.parametrize(("hook", "state", "reason_key", "reason"), [
    ("exit 11", "failed", "failure", "pre_run_vetoed"),
    ("exit 13", "escalated", "escalation_kind", "pre_run"),
])  # fmt: skip
def test_a_pre_run_hook_veto_or_escalation_maps_in_the_round(
    world: LiveWorld, hook: str, state: str, reason_key: str, reason: str
) -> None:
    """Design table: a `pre-run` veto fails the round `pre_run_vetoed`; an escalation (exit 13,
    no run exists) makes it `escalated` with kind `pre_run`. Inline launch, the real envelopes."""
    need_review_run(world)
    pr = world.factory().open_pr()
    write_review_run_hooks(world, hook)
    world.write_configs()
    poll_until_item(world, pr, start=True)
    latest = list_items(world, pr)[0]["latest_round"]
    assert latest, "poll must have created a round"
    assert latest["state"] == state, latest
    value = latest[reason_key]
    assert (value["reason"] if isinstance(value, dict) else value) == reason, value


def test_a_pre_run_escalation_under_jobsctl_holds_the_job_until_reject_resolves_it(
    world: LiveWorld,
) -> None:
    """PR #85, #102: a held `exit_13` job from a pre-run escalation; `reject` resolves it
    `canceled` (the Closer), through the real jobsctl and review-run."""
    need_review_run(world)
    if "jobsctl" not in world.settings.tools:
        pytest.skip("tools.jobsctl is not in the live settings")
    assert world.sandbox is not None
    sb = world.sandbox
    canonical = "GH_TOKEN" if sb.backend == "github" else "GITLAB_TOKEN"
    env_file = world.home / "jobsctl.env"
    env_file.write_text(f"{canonical}={world.settings.secret(sb.token_env)}\n", encoding="utf-8")
    env_file.chmod(0o600)
    (world.xdg_config / "jobsctl").mkdir(parents=True, exist_ok=True)
    (world.xdg_config / "jobsctl" / "config.yaml").write_text(
        yaml.safe_dump({"env_file": str(env_file)}), encoding="utf-8"
    )
    write_review_run_hooks(world, "exit 13")
    pr = world.factory().open_pr()
    world.write_configs(use_jobsctl=True, pass_env=[canonical])
    item = poll_until_item(world, pr, start=True)

    def held_jobs() -> list[dict[str, Any]]:
        doc = parse_json(world.tool("jobsctl", "list", "--status", "held", "--json"))
        return [j for j in doc["jobs"] if j["status"] == "held" and j["hold_reason"] == "exit_13"]

    held = eventually(held_jobs, "a job is held with exit_13", attempts=6, wait=10)
    held_ids = {j["id"] for j in held}
    out, doc = world.rw_json("reject", item["id"], "--yes", "--actor", "human:live")
    assert out.code == 0, out.describe()
    listing = parse_json(world.tool("jobsctl", "list", "--all", "--json"))["jobs"]
    after = {j["id"]: j["status"] for j in listing}
    assert {i: after.get(i) for i in held_ids} == dict.fromkeys(held_ids, "canceled"), after


def test_run_no_wait_returns_a_running_run_and_cancel_ends_it(single_world: LiveWorld) -> None:
    """PR #20, #83, #86 (billed, one session): the real `--no-wait` run object (phase, agent ids,
    head, labels), `list` by label pairs and key only, `cancel`, and `show` after it."""
    world = single_world
    need_review_run(world)
    world.write_configs()
    pr = world.factory().open_pr(request_review=False)
    tag = f"live=nowait-{secrets.token_hex(4)}"
    with world.billed_scope("review-run run --no-wait", undo=world.cancel_runs("--label", tag)):
        out = world.tool(
            "review_run",
            "run",
            pr.ref,
            "--no-wait",
            "--json",
            "--mode",
            "headless",
            *LABELS,
            "--label",
            tag,
            *ACTOR,
            timeout=1800,
        )
    assert out.code == 0, out.describe()
    run = parse_json(out)
    assert run["state"] == "running" and run["phase"] == "session"
    assert run["head_sha"] == pr.head_sha and run["pr"] == pr.ref
    assert sorted(run["labels"]) == sorted(["rw-item=live", "rw-round=1", tag])
    assert run.get("agent_id") and run.get("csession_id")
    for flags in (["--label", "rw-item=live", "--label", "rw-round=1"], ["--label", "rw-item"]):
        found = parse_json(world.tool("review_run", "list", *flags, "--json"))
        runs = found["runs"] if isinstance(found, dict) else found
        assert run["run_id"] in [r["run_id"] for r in runs], flags
    cancelled = world.tool("review_run", "cancel", run["run_id"], "--json", *ACTOR, timeout=300)
    assert cancelled.code in (0, 143), cancelled.describe()
    eventually(
        lambda: run_state(world, run["run_id"])["state"] in ("failed", "done"),
        "the run is finished",
        attempts=9,
        wait=10,
    )


def test_sigterm_during_a_blocking_run_ends_it_143(single_world: LiveWorld) -> None:
    """PR #20 (billed, one session): the exit code and the stored state after SIGTERM of a
    blocking `run`; the run is then cancelled."""
    world = single_world
    need_review_run(world)
    world.write_configs()
    pr = world.factory().open_pr(request_review=False)
    tag = f"live=sigterm-{secrets.token_hex(4)}"
    with world.billed_scope("review-run run (blocking)", undo=world.cancel_runs("--label", tag)):
        child = world.runner.start(
            [str(world.settings.tool("review_run")), "run", pr.ref, "--json", "--mode", "headless",
             *LABELS, "--label", tag, *ACTOR],
            env=world.env(), cwd=world.work,
        )  # fmt: skip
        found: list[Any] = []

        def created() -> bool:
            listing = parse_json(world.tool("review_run", "list", "--label", tag, "--json"))
            found[:] = listing["runs"] if isinstance(listing, dict) else listing
            return bool(found)

        eventually(created, "the run exists", attempts=18, wait=10)
        time.sleep(1)
        child.signal_child(signal.SIGTERM)
        out = child.finish(world.limit(180))
    assert out.code == 143 and not out.timed_out, out.describe()
    state = run_state(world, found[0]["run_id"])
    assert state["state"] in ("failed", "running"), state
    if state["state"] == "running":
        assert state.get("cancel_requested_at"), "a surviving run must record the cancel request"
