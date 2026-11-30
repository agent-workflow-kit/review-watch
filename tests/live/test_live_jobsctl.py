"""The real jobsctl, as review-watch's launch and finalize use it (comments of PR #20, #83, #85,
#86, #102). A private jobsctl home and harmless local commands (`/bin/sh`, `/bin/sleep`): no host,
no model. Each job a test adds is cancelled or left to expire by its own short command.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.live.util import eventually
from tests.live.world import LiveWorld, parse_json

pytestmark = pytest.mark.live
ACTOR = ["--actor", "auto:review-watch"]


@pytest.fixture
def jobs(tool_world: LiveWorld) -> LiveWorld:
    if "jobsctl" not in tool_world.settings.tools:
        pytest.skip("tools.jobsctl is not in the live settings")
    return tool_world


def add(world: LiveWorld, key: str, *argv: str, extra: tuple[str, ...] = ()) -> Any:
    out = world.tool(
        "jobsctl", "add", "--queue", "reviews", "--unique-key", key,
        "--label", "owner=review-watch",
        "--max-retries", "0", "--kill-grace", "125s", "--cwd", str(world.work), "--json",
        *ACTOR, *extra, "--", *argv,
    )  # fmt: skip
    assert out.code == 0, out.describe()
    return parse_json(out)


def show(world: LiveWorld, key: str) -> dict[str, Any]:
    out = world.tool("jobsctl", "show", "--unique-key", key, "--no-output", "--json")
    assert out.code == 0, out.describe()
    job: dict[str, Any] = parse_json(out)  # v0.36.2 prints the job object itself, unwrapped
    return job


def test_a_job_that_exits_13_is_held_and_resolve_ends_it(jobs: LiveWorld) -> None:
    """PR #85, #86, #102: `add` auto-starts a pass; exit 13 is `held`; `resolve --as canceled`
    ends it with `changed: true`; a repeat is `changed: false`; resolving a non-held job is
    exit 20 `not_held` carrying `details.status`."""
    created = add(jobs, "live:held:1", "/bin/sh", "-c", "exit 13")
    assert created["created"] is True and created["job"]["status"] in (
        "queued",
        "starting",
        "running",
        "held",
    )
    held = eventually(
        lambda: (j := show(jobs, "live:held:1"))["status"] == "held" and j, "the job is held"
    )
    assert held["hold_reason"] == "exit_13"
    out = jobs.tool("jobsctl", "resolve", held["id"], "--as", "canceled", "--json", *ACTOR)
    assert out.code == 0 and parse_json(out)["changed"] is True, out.describe()
    again = jobs.tool("jobsctl", "resolve", held["id"], "--as", "canceled", "--json", *ACTOR)
    assert again.code == 0 and parse_json(again)["changed"] is False, again.describe()
    done = add(jobs, "live:held:2", "/bin/true")
    eventually(lambda: show(jobs, "live:held:2")["status"] == "done", "the short job is done")
    refused = jobs.tool(
        "jobsctl", "resolve", done["job"]["id"], "--as", "canceled", "--json", *ACTOR
    )
    assert refused.code == 20, refused.describe()
    error = parse_json(refused)["error"]
    assert error["reason"] == "not_held" and "status" in (error.get("details") or {})


def test_cancel_of_a_running_job_is_refused_live_and_force_needs_a_human(jobs: LiveWorld) -> None:
    """PR #83, #86: `cancel` of a running job exits 20 `live`; `--force` is human-only (13)."""
    created = add(jobs, "live:running:1", "/bin/sleep", "20")
    job_id = created["job"]["id"]
    eventually(lambda: show(jobs, "live:running:1")["status"] == "running", "the job is running")
    refused = jobs.tool("jobsctl", "cancel", job_id, "--json", *ACTOR)
    assert refused.code == 20 and parse_json(refused)["error"]["reason"] == "live", (
        refused.describe()
    )
    forced = jobs.tool("jobsctl", "cancel", job_id, "--force", "--json", *ACTOR)
    assert forced.code == 13, forced.describe()
    eventually(
        lambda: show(jobs, "live:running:1")["status"] in ("done", "failed"),
        "the sleep ends",
        attempts=6,
        wait=5,
    )


def test_a_repeated_unique_key_returns_the_live_job_and_show_finds_the_newest(
    jobs: LiveWorld,
) -> None:
    """PR #83: `add` with a live key creates nothing (`created: false`); `show --unique-key` finds
    a terminal job and the newest of several."""
    first = add(jobs, "live:key:1", "/bin/sleep", "8")
    second = add(jobs, "live:key:1", "/bin/true")
    assert second["created"] is False and second["job"]["id"] == first["job"]["id"]
    eventually(
        lambda: show(jobs, "live:key:1")["status"] in ("done", "failed"),
        "the job ends",
        attempts=6,
        wait=5,
    )
    third = add(jobs, "live:key:1", "/bin/true")
    assert third["created"] is True and third["job"]["id"] != first["job"]["id"]
    eventually(
        lambda: show(jobs, "live:key:1")["id"] == third["job"]["id"], "show returns the newest job"
    )


def test_an_undefined_pass_env_warns_and_the_job_fails_missing_env(jobs: LiveWorld) -> None:
    """PR #83: `pass_env_undefined` carries the variable; the started job fails `missing_env`."""
    created = add(jobs, "live:env:1", "/bin/true", extra=("--pass-env", "RW_LIVE_UNDEFINED_NAME"))
    warnings = created["warnings"]
    assert any(
        w.get("code") == "pass_env_undefined" and w.get("variable") == "RW_LIVE_UNDEFINED_NAME"
        for w in warnings
    ), warnings
    job = eventually(
        lambda: (j := show(jobs, "live:env:1"))["status"] in ("failed", "canceled") and j,
        "the job ends",
    )
    assert job["reason"] == "missing_env", job


def test_add_options_review_watch_passes_are_honored(jobs: LiveWorld) -> None:
    """PR #83: `--cwd`, `--max-retries 0`, `--kill-grace 125s`, labels and `--actor`."""
    created = add(jobs, "live:opts:1", "/bin/true", extra=("--no-start",))
    job = created["job"]
    assert job["status"] == "queued"
    assert job["effective"]["max_retries"] == 0 and job["effective"]["kill_grace"] == 125
    assert job["cwd"] == str(jobs.work)
    assert "owner=review-watch" in job["labels"]
    cancelled = jobs.tool("jobsctl", "cancel", job["id"], "--json", *ACTOR)
    assert cancelled.code == 0, cancelled.describe()


def test_capacity_reports_a_known_queue_and_an_unknown_one(jobs: LiveWorld) -> None:
    """PR #83: `capacity --queue` for a queue with a null cap and for an unknown queue."""
    add(jobs, "live:cap:1", "/bin/true", extra=("--no-start",))
    known = jobs.tool("jobsctl", "capacity", "--queue", "reviews", "--json")
    assert known.code == 0, known.describe()
    row = parse_json(known)["queues"][0]
    assert row["queue"] == "reviews" and row["known"] is True and row["cap"] is None
    unknown = jobs.tool("jobsctl", "capacity", "--queue", "no-such-queue", "--json")
    assert unknown.code == 0, unknown.describe()
    assert parse_json(unknown)["queues"][0]["known"] is False
