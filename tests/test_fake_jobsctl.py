"""The fake jobsctl: argument grammar, job bookkeeping, refusals, capacity, faults and signals.

Everything runs the fake through the real gateway (a real subprocess on a private PATH)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Outcome, Result
from tests import fakes_jobsctl as fj
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid, problems

PR = "github.com/acme/widgets#7"
HUMAN = ("--actor", "human:jake")


def jc(*args: str, stdin: str | None = None) -> Result:
    return gateway.jobsctl(["jobsctl"], list(args), stdin=stdin)


def doc(result: Result) -> Any:
    return json.loads(result.stdout)


def submit(*extra: str, key: str = fj.UNIQUE_KEY) -> Result:
    """``add`` as review-watch submits a round (interface.md, Launch)."""
    return jc(
        "add", "--queue", "reviews", "--unique-key", key, "--label", "owner=review-watch",
        "--label", "rw-item=it-1", "--label", "rw-round=1", "--label", f"pr={PR}",
        "--max-retries", "0", "--kill-grace", "125s", "--cwd", "/state/jobs", "--json", *extra,
        "--", "/usr/bin/review-run", "run", PR, "--json", "--mode", "headless",
        "--actor", "auto:review-watch",
    )  # fmt: skip


@pytest.fixture
def tool(fake_tools: Toolbox) -> FakeTool:
    return fj.install(fake_tools, fj.world())


def set_scenario(tool: FakeTool, **changes: Any) -> None:
    current = json.loads((tool.state_dir / "scenario.json").read_text(encoding="utf-8"))
    tool.set_scenario({**current, **changes})


# --- version and the grammar --------------------------------------------------------------


def test_version(tool: FakeTool) -> None:
    assert gateway.run(["jobsctl", "--version"], timeout=30).stdout == f"jobsctl {fj.VERSION}\n"


@pytest.mark.parametrize(
    "args",
    [
        ["add"],  # no argv
        ["add", "--"],
        ["add", "--queue", "Bad", "--", "x"],
        ["add", "--unique-key", "has space", "--", "x"],
        ["add", "--label", "nokey", "--", "x"],
        ["add", "--label", "Bad=1", "--", "x"],
        ["add", "--priority", "1001", "--", "x"],
        ["add", "--max-retries", "101", "--", "x"],
        ["add", "--max-retries", "-1", "--", "x"],
        ["add", "--cwd", "relative", "--", "x"],
        ["add", "--kill-grace", "0s", "--", "x"],
        ["add", "--kill-grace", "10", "--", "x"],
        ["add", "--timeout", "soon", "--", "x"],
        ["add", "--pass-env", "A=b", "--", "x"],
        ["add", "--pass-env", "1A", "--", "x"],
        ["add", "--env", "A", "--", "x"],
        ["add", "--env", "A=1", "--env", "A=2", "--", "x"],
        ["add", "--env", "A=1", "--pass-env", "A", "--", "x"],
        ["add", "--wait-timeout", "5s", "--", "x"],
        ["add", "--dry-run", "--wait", "--", "x"],
        ["add", "--actor", "me", "--", "x"],
        ["add", "--actor", "auto:jobsctl", "--", "x"],
        ["add", "--decision-id", "bad id", "--", "x"],
        ["add", "--nope", "--", "x"],
        ["add", "--top=1", "--", "x"],
        ["show"],
        ["show", "jb-aaaaaa22", "--unique-key", "k"],
        ["show", "abc"],  # too short
        ["show", "JB-AAAAAA22"],
        ["show", "jb-aaaaaa229"],
        ["show", "jb-aaaaaa22", "--attempt", "0"],
        ["cancel"],
        ["cancel", "jb-aaaaaa22", "--queue", "reviews"],
        ["cancel", "--all"],
        ["cancel", "jb-aaaaaa22", "--wait-timeout", "5s"],
        ["cancel", "--queue", "reviews", "--force"],
        ["resolve"],
        ["resolve", "jb-aaaaaa22", "--as", "exploded"],
        ["capacity", "--queue", "Bad"],
        ["capacity", "extra"],
        ["bogus"],
        [],
    ],
)
def test_usage_errors_exit_2_with_the_envelope(tool: FakeTool, args: list[str]) -> None:
    result = gateway.run(["jobsctl", "--json", *args], timeout=30)
    assert result.returncode == 2, result.stdout
    assert doc(result)["error"]["code"] == "usage"
    assert problems(doc(result), "jobsctl", "cli/error") == []
    assert [r["queued"] for r in doc(jc("capacity", "--json"))["queues"]] == [0]  # nothing added


def test_verbose_and_quiet_conflict_and_a_usage_error_never_echoes_the_input(
    tool: FakeTool,
) -> None:
    assert jc("capacity", "--verbose", "--quiet").returncode == 2
    result = gateway.run(
        ["jobsctl", "--json", "add", "--label", "hunter2-secret", "--", "x"], timeout=30
    )
    assert "hunter2" not in result.stdout + result.stderr


def test_a_human_usage_error_goes_to_stderr_only(tool: FakeTool) -> None:
    result = gateway.run(["jobsctl", "show"], timeout=30)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("jobsctl: error: ")


def test_global_flags_before_and_after_the_command(tool: FakeTool) -> None:
    a = gateway.run(["jobsctl", "--json", "capacity"], timeout=30)
    b = gateway.run(["jobsctl", "capacity", "--json"], timeout=30)
    assert a.stdout == b.stdout


@pytest.mark.parametrize(
    "args",
    [["list"], ["wait", "jb-aaaaaa22"], ["hold", "jb-aaaaaa22"], ["release", "jb-aaaaaa22"],
     ["retry", "jb-aaaaaa22"], ["label", "add", "jb-aaaaaa22", "k=v"], ["queues"],
     ["add", "--wait", "--", "x"], ["cancel", "--queue", "reviews"], ["reconcile"],
     ["export", "--log"], ["cron", "install"], ["run"], ["browse"],
     ["prune", "--older-than", "1d"], ["move", "jb-aaaaaa22", "--top"], ["pin", "jb-aaaaaa22"]],
)  # fmt: skip
def test_an_unmodeled_command_is_loud_and_not_a_jobsctl_exit_code(
    tool: FakeTool, args: list[str]
) -> None:
    result = gateway.run(["jobsctl", *args], timeout=30)
    assert result.returncode == 99, (args, result.stderr)
    assert "fake jobsctl: not modeled" in result.stderr and result.stdout == ""


def test_help_is_unmodeled(tool: FakeTool) -> None:
    assert gateway.run(["jobsctl", "--help"], timeout=30).returncode == 99


def test_the_fake_never_runs_the_job(tool: FakeTool, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    jc("add", "--cwd", str(tmp_path), "--json", "--", "/bin/sh", "-c", f"touch {marker}")
    assert not marker.exists()


# --- add ---------------------------------------------------------------------------------


def test_add_as_review_watch_submits_a_round(tool: FakeTool) -> None:
    result = submit()
    assert result.returncode == 0
    out = doc(result)
    assert_valid(out, "jobsctl", "cli/add")
    assert (out["created"], out["queue_created"], out["dry_run"], out["waited"]) == (
        True, False, False, False,
    )  # fmt: skip
    job = out["job"]
    assert job["status"] == "queued" and job["queue"] == "reviews"
    assert job["unique_key"] == fj.UNIQUE_KEY and job["cwd"] == "/state/jobs"
    assert job["argv"] == ["/usr/bin/review-run", "run", PR, "--json", "--mode", "headless",
                           "--actor", "auto:review-watch"]  # fmt: skip
    assert job["labels"] == sorted(["owner=review-watch", "rw-item=it-1", "rw-round=1", f"pr={PR}"])
    assert job["overrides"] == {"max_retries": 0, "kill_grace": 125}
    assert job["effective"] == {"timeout": None, "max_retries": 0, "kill_grace": 125}
    assert job["actor"] == "auto:unknown" and job["attempt"] == 0 and job["rank"] == 1
    assert job["id"].startswith("jb-")
    assert tool.calls[0].extra["job_argv"] == job["argv"]
    assert tool.calls[0].extra["unique_key"] == fj.UNIQUE_KEY


def test_the_first_add_to_an_unknown_queue_creates_it(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(queues={}))
    assert doc(submit())["queue_created"] is True
    assert doc(submit(key="k2"))["queue_created"] is False


def test_a_unique_key_held_by_a_live_job_returns_that_job(tool: FakeTool) -> None:
    first = doc(submit())
    second = doc(
        jc("add", "--unique-key", fj.UNIQUE_KEY, "--label", "x=1", "--json", "--", "other")
    )
    assert_valid(second, "jobsctl", "cli/add")
    assert second["created"] is False and second["queue_created"] is False
    assert second["job"]["id"] == first["job"]["id"]
    assert second["job"]["argv"] == first["job"]["argv"]  # the new settings are ignored


def test_a_held_job_holding_the_key_adds_the_warning(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("key_held_by_a_held_job"))
    out = doc(submit())
    assert out["created"] is False
    (warning,) = out["warnings"]
    assert warning["code"] == "existing_job_held" and warning["job_id"] == out["job"]["id"]
    assert_valid(out, "jobsctl", "cli/add")


def test_a_terminal_job_does_not_block_its_key(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("job_done"))
    out = doc(submit())
    assert out["created"] is True and out["job"]["id"] != fj.JOB


def test_unique_keys_hold_across_queues(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("job_queued"))
    out = doc(jc("add", "--queue", "other", "--unique-key", fj.UNIQUE_KEY, "--json", "--", "x"))
    assert out["created"] is False and out["job"]["queue"] == "reviews"


def test_pass_env_is_undefined_without_an_env_file(tool: FakeTool) -> None:
    out = doc(submit("--pass-env", "GH_TOKEN", "--pass-env", "GH_TOKEN"))
    (warning,) = out["warnings"]
    assert (warning["code"], warning["variable"]) == ("pass_env_undefined", "GH_TOKEN")
    assert out["job"]["pass_env"] == ["GH_TOKEN"]  # the job was created: review-watch cancels it
    assert_valid(out, "jobsctl", "cli/add")


def test_pass_env_defined_in_the_env_file_warns_not(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(env_defined=["GH_TOKEN"]))
    assert doc(submit("--pass-env", "GH_TOKEN"))["warnings"] == []


def test_add_dry_run_creates_nothing(tool: FakeTool) -> None:
    out = doc(submit("--dry-run"))
    assert (out["created"], out["dry_run"], out["job"]) == (False, True, None)
    assert_valid(out, "jobsctl", "cli/add")
    assert doc(submit())["created"] is True


def test_human_add_prints_the_id_and_the_warnings_on_stderr(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(queues={}))
    result = jc("add", "--pass-env", "TOKEN_X", "--unique-key", "k", "--", "x")
    assert result.stdout.startswith("jb-") and result.stdout.count("\n") == 1
    assert "was created on first use" in result.stderr and "TOKEN_X" in result.stderr
    assert jc("add", "--quiet", "--queue", "q2", "--", "x").stderr == ""


def test_add_defaults_the_queue_cwd_and_actor(tool: FakeTool) -> None:
    out = doc(jc("add", "--json", "--", "x"))["job"]
    assert out["queue"] == "default" and out["cwd"].startswith("/")
    assert doc(jc("add", "--json", *HUMAN, "--decision-id", "d1", "--", "x"))["job"]["actor"] == (
        "human:jake"
    )


def test_add_normalizes_the_cwd_and_keeps_flag_like_argv(tool: FakeTool) -> None:
    out = doc(jc("add", "--json", "--cwd", "/a/./b/../c", "--", "--version", "-x", "--"))["job"]
    assert out["cwd"] == "/a/c" and out["argv"] == ["--version", "-x", "--"]


def test_job_ids_are_distinct_and_never_reuse_a_seeded_id(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job(fj._FAKE.job_id_for(1))]))
    ids = {doc(jc("add", "--json", "--", "x"))["job"]["id"] for _ in range(3)}
    assert len(ids) == 3 and fj._FAKE.job_id_for(1) not in ids


def test_ranks_count_the_queued_jobs_of_the_queue(tool: FakeTool) -> None:
    a = doc(jc("add", "--queue", "q", "--json", "--", "x"))["job"]["rank"]
    b = doc(jc("add", "--queue", "q", "--json", "--", "x"))["job"]["rank"]
    c = doc(jc("add", "--queue", "r", "--json", "--", "x"))["job"]["rank"]
    assert (a, b, c) == (1, 2, 1)


# --- show --------------------------------------------------------------------------------


def test_show_by_id_prefix_and_unique_key(tool: FakeTool) -> None:
    job = doc(submit())["job"]
    for ref in (job["id"], job["id"][3:], job["id"][:8]):
        out = doc(jc("show", ref, "--json"))
        assert_valid(out, "jobsctl", "cli/show")
        assert out["id"] == job["id"] and out["attempts"] == [] and out["output"] is None
    assert doc(jc("show", "--unique-key", fj.UNIQUE_KEY, "--json"))["id"] == job["id"]


def test_show_errors(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22"), fj.job("jb-aaaaaa23")]))
    missing = jc("show", "jb-zzzzzzzz", "--json")
    assert (missing.returncode, doc(missing)["error"]["code"]) == (10, "not_found")
    ambiguous = jc("show", "jb-aaaa", "--json")
    assert (ambiguous.returncode, doc(ambiguous)["error"]["code"]) == (21, "ambiguous")
    assert doc(ambiguous)["error"]["candidates"] == ["jb-aaaaaa22", "jb-aaaaaa23"]
    assert problems(doc(ambiguous), "jobsctl", "cli/error") == []
    assert jc("show", "--unique-key", "nope", "--json").returncode == 10
    human = jc("show", "jb-zzzzzzzz")
    assert human.stdout == "" and "jobsctl: error:" in human.stderr


def test_show_unique_key_prefers_a_live_job_then_the_newest(fake_tools: Toolbox) -> None:
    old = fj.job(
        "jb-aaaaaa22", status="done", unique_key="k", created_at="2026-03-10T09:00:00.000Z"
    )
    new = fj.job(
        "jb-aaaaaa23", status="failed", unique_key="k", created_at="2026-03-10T10:00:00.000Z"
    )
    tool = fj.install(fake_tools, fj.world([old, new]))
    assert doc(jc("show", "--unique-key", "k", "--json"))["id"] == "jb-aaaaaa23"
    live = fj.job(
        "jb-aaaaaa24", status="running", unique_key="k", created_at="2026-03-10T08:00:00.000Z"
    )
    tool.set_scenario(fj.world([old, new, live]))
    assert doc(jc("show", "--unique-key", "k", "--json"))["id"] == "jb-aaaaaa24"


def test_show_attempt_and_no_output(fake_tools: Toolbox) -> None:
    printed = {"tail": "hi\n", "bytes_seen": 3, "truncated": False,
               "updated_at": "2026-03-10T09:00:00.000Z"}  # fmt: skip
    fj.install(
        fake_tools,
        fj.world(
            [fj.job("jb-aaaaaa22", status="failed", attempt=2)], outputs={"jb-aaaaaa22": printed}
        ),  # fmt: skip
    )
    out = doc(jc("show", "jb-aaaaaa22", "--json"))
    assert len(out["attempts"]) == 2 and out["output"] == printed
    assert doc(jc("show", "jb-aaaaaa22", "--json", "--no-output"))["output"] is None
    assert jc("show", "jb-aaaaaa22", "--attempt", "2", "--json").returncode == 0
    assert jc("show", "jb-aaaaaa22", "--attempt", "3", "--json").returncode == 10


def test_the_overlay_moves_a_job_through_its_statuses(tool: FakeTool) -> None:
    job = doc(submit())["job"]
    for status, kwargs in (
        ("starting", {}),
        ("running", {}),
        ("held", {"hold_reason": "exit_13"}),
        ("failed", {"exit_code": 11}),
    ):
        set_scenario(tool, overlay={job["id"]: fj.job_fields(status=status, **kwargs)})
        out = doc(jc("show", job["id"], "--json"))
        assert_valid(out, "jobsctl", "cli/show")
        assert out["status"] == status and out["unique_key"] == fj.UNIQUE_KEY
    assert (out["exit"]["code"], out["reason"]) == (11, "exit")
    # the overlay can be keyed by the unique key as well
    set_scenario(tool, overlay={fj.UNIQUE_KEY: fj.job_fields(status="done")})
    assert doc(jc("show", job["id"], "--json"))["status"] == "done"


# --- cancel ------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["queued", "starting"])
def test_cancel_ends_a_queued_or_starting_job(fake_tools: Toolbox, status: str) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status=status)]))
    result = jc("cancel", "jb-aaaaaa22", "--json", "--actor", "auto:review-watch")
    assert result.returncode == 0
    out = doc(result)
    assert_valid(out, "jobsctl", "cli/cancel")
    assert out["changed"] is True and out["refused"] == []
    assert (out["jobs"][0]["status"], out["jobs"][0]["reason"]) == ("canceled", "canceled")
    assert doc(jc("show", "jb-aaaaaa22", "--json"))["status"] == "canceled"


def test_cancel_of_a_held_job_and_of_a_terminal_one(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="held"),
                                     fj.job("jb-aaaaaa23", status="done")]))  # fmt: skip
    held = doc(jc("cancel", "jb-aaaaaa22", "--json"))
    assert held["changed"] is True and held["jobs"][0]["status"] == "canceled"
    assert_valid(held, "jobsctl", "cli/cancel")
    done = doc(jc("cancel", "jb-aaaaaa23", "--json"))
    assert done["changed"] is False and done["jobs"][0]["status"] == "done"


def test_cancel_of_a_running_job_is_refused_without_force(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="running")]))
    result = jc("cancel", "jb-aaaaaa22", "--json")
    assert (result.returncode, doc(result)["error"]["reason"]) == (20, "live")
    assert doc(jc("show", "jb-aaaaaa22", "--json"))["status"] == "running"


def test_cancel_force_is_human_only(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="running")]))
    result = jc("cancel", "jb-aaaaaa22", "--force", "--json", "--actor", "auto:review-watch")
    assert (result.returncode, doc(result)["error"]["code"]) == (13, "needs_human")
    assert problems(doc(result), "jobsctl", "cli/error") == []
    # past the human gate the fake does not model the kill: loud, never a jobsctl outcome
    ok = jc("cancel", "jb-aaaaaa22", "--force", "--json", *HUMAN, "--wait-timeout", "5s")
    assert (ok.returncode, ok.stdout) == (99, "")
    assert "fake jobsctl: not modeled: cancel --force of a running job" in ok.stderr
    assert doc(jc("show", "jb-aaaaaa22", "--json"))["status"] == "running"  # nothing changed


def test_cancel_force_on_a_job_that_is_not_running_is_a_plain_cancel(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="queued")]))
    out = doc(jc("cancel", "jb-aaaaaa22", "--force", "--json", "--actor", "auto:x"))
    assert out["changed"] is True and out["jobs"][0]["reason"] == "canceled"


def test_cancel_dry_run_changes_nothing(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world([fj.job("jb-aaaaaa22", status="queued")]))
    out = doc(jc("cancel", "jb-aaaaaa22", "--dry-run", "--json"))
    assert (out["dry_run"], out["jobs"][0]["status"]) == (True, "canceled")
    assert doc(jc("show", "jb-aaaaaa22", "--json"))["status"] == "queued"


def test_cancel_of_an_unknown_job_is_not_found(tool: FakeTool) -> None:
    assert jc("cancel", "jb-zzzzzzzz", "--json").returncode == 10


# --- resolve -----------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["done", "failed", "canceled"])
def test_resolve_closes_a_held_job_for_good(fake_tools: Toolbox, target: str) -> None:
    fj.install(fake_tools, fj.scenario("held_exit_13"))
    result = jc("resolve", fj.JOB, "--as", target, "--json", "--actor", "auto:review-watch")
    assert result.returncode == 0
    out = doc(result)
    assert_valid(out, "jobsctl", "cli/change")
    assert out["changed"] is True and out["dry_run"] is False
    assert (out["job"]["status"], out["job"]["reason"]) == (target, "resolved")
    assert out["job"]["resolved_by"] == "auto:review-watch"
    assert doc(jc("show", fj.JOB, "--json"))["status"] == target


def test_resolve_defaults_to_done_and_is_idempotent(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("held_exit_13"))
    assert doc(jc("resolve", fj.JOB, "--json"))["job"]["status"] == "done"
    again = doc(jc("resolve", fj.JOB, "--json"))
    assert again["changed"] is False and again["job"]["status"] == "done"
    other = jc("resolve", fj.JOB, "--as", "failed", "--json")
    assert (other.returncode, doc(other)["error"]["reason"]) == (20, "not_held")


@pytest.mark.parametrize("scenario", ["job_running", "job_queued", "failed_exit_12"])
def test_resolve_of_a_job_that_is_not_held_is_refused_with_its_status(
    fake_tools: Toolbox, scenario: str
) -> None:
    world = fj.scenario(scenario)
    fj.install(fake_tools, world)
    result = jc("resolve", fj.JOB, "--json")
    assert (result.returncode, doc(result)["error"]["reason"]) == (20, "not_held")
    assert doc(result)["error"]["details"] == {"status": world["jobs"][0]["status"]}
    assert problems(doc(result), "jobsctl", "cli/error") == []


def test_resolve_records_the_note_and_stdin(fake_tools: Toolbox, tmp_path: Path) -> None:
    tool = fj.install(fake_tools, fj.scenario("held_exit_13"))
    note = tmp_path / "note.txt"
    note.write_text("resolved by review-watch", encoding="utf-8")
    out = doc(jc("resolve", fj.JOB, "--note-file", str(note), "--json"))
    assert out["job"]["note"] == "resolved by review-watch"
    tool.set_scenario(fj.scenario("held_exit_13"))
    (tool.state_dir / "state.json").unlink()
    piped = doc(jc("resolve", fj.JOB, "--note-file", "-", "--json", stdin="from stdin"))
    assert piped["job"]["note"] == "from stdin"
    assert tool.calls[-1].stdin == "from stdin"


def test_resolve_note_limits(fake_tools: Toolbox, tmp_path: Path) -> None:
    fj.install(fake_tools, fj.scenario("held_exit_13"))
    big = tmp_path / "big"
    big.write_text("x" * 4097, encoding="utf-8")
    assert jc("resolve", fj.JOB, "--note-file", str(big), "--json").returncode == 2
    assert jc("resolve", fj.JOB, "--note-file", str(tmp_path / "none"), "--json").returncode == 2
    binary = tmp_path / "bin"
    binary.write_bytes(b"\xff\xfe")
    assert jc("resolve", fj.JOB, "--note-file", str(binary), "--json").returncode == 2
    assert doc(jc("show", fj.JOB, "--json"))["status"] == "held"


# --- capacity ----------------------------------------------------------------------------


def cap(*args: str) -> Any:
    result = jc("capacity", *args, "--json")
    assert result.returncode == 0, result.stderr
    assert_valid(doc(result), "jobsctl", "cli/capacity")
    return doc(result)


def row(out: Any, queue: str = "reviews") -> dict[str, Any]:
    return next(r for r in out["queues"] if r["queue"] == queue)  # type: ignore[no-any-return]


def test_capacity_counts_running_and_queued_against_the_cap(fake_tools: Toolbox) -> None:
    jobs = [fj.job("jb-aaaaaa23", status="running"), fj.job("jb-aaaaaa24", status="starting"),
            fj.job("jb-aaaaaa25", status="queued"), fj.job("jb-aaaaaa26", status="held"),
            fj.job("jb-aaaaaa27", status="done")]  # fmt: skip
    fj.install(fake_tools, fj.world(jobs, queues={"reviews": {"cap": 4}}))
    out = cap("--queue", "reviews")
    assert row(out) == {"queue": "reviews", "known": True, "cap": 4, "running": 2, "queued": 1,
                        "free": 1, "effective_free": 1}  # fmt: skip
    assert out["global"] == {"cap": None, "running": 2, "queued": 1, "free": None}


def test_a_full_queue_has_no_free_slot_and_never_a_negative_one(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("capacity_full"))
    assert (row(cap())["free"], row(cap())["effective_free"]) == (0, 0)


def test_an_unbounded_queue_has_a_null_free(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("capacity_unbounded"))
    r = row(cap("--queue", "reviews"))
    assert (r["cap"], r["free"], r["effective_free"]) == (None, None, None)


def test_the_global_cap_can_be_the_tighter_one(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("capacity_global_tighter"))
    out = cap()
    assert row(out)["free"] == 4 and row(out)["effective_free"] == 1
    assert out["global"]["free"] == 1


def test_a_paused_queue_has_no_free_slot(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("capacity_paused"))
    assert (row(cap())["cap"], row(cap())["effective_free"]) == (0, 0)


def test_an_unknown_queue_is_reported_with_the_default_cap(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(default_cap=3, queues={}))
    r = row(cap("--queue", "nothing"), "nothing")
    assert (r["known"], r["cap"], r["free"], r["running"]) == (False, 3, 3, 0)


def test_queued_jobs_waiting_for_not_before_do_not_count_against_the_global_cap(
    fake_tools: Toolbox,
) -> None:
    waiting = fj.job("jb-aaaaaa23", status="queued", not_before="2099-01-01T00:00:00.000Z",
                     blocked_by="not_before")  # fmt: skip
    fj.install(fake_tools, fj.world([waiting], queues={"reviews": {"cap": 5}}, global_cap=2))
    out = cap()
    assert row(out)["queued"] == 1 and out["global"]["queued"] == 0
    assert out["global"]["free"] == 2


def test_capacity_lists_every_known_queue_sorted(fake_tools: Toolbox) -> None:
    fj.install(
        fake_tools, fj.world([fj.job("jb-aaaaaa23", queue="zeta")], queues={"alpha": {"cap": 1}})
    )
    assert [r["queue"] for r in cap()["queues"]] == ["alpha", "zeta"]


# --- faults ------------------------------------------------------------------------------


def test_an_error_fault_prints_the_envelope_with_its_exit(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(faults=[fj.fault(command="add", error=fj.error("busy"))]))
    result = submit()
    assert (result.returncode, doc(result)["error"]["code"]) == (1, "busy")
    assert jc("capacity", "--json").returncode == 0


def test_a_fault_can_target_a_unique_key_a_job_and_a_call_number(fake_tools: Toolbox) -> None:
    fj.install(
        fake_tools,
        fj.world([fj.job("jb-aaaaaa22")], faults=[
            fj.fault(command="add", unique_key="k1", nth=2, error=fj.error("internal")),
            fj.fault(command="show", job="jb-aaaaaa22", error=fj.error("internal")),
        ]),
    )  # fmt: skip
    assert submit(key="k1").returncode == 0
    assert submit(key="k2").returncode == 0
    assert submit(key="k1").returncode == 1  # the second call for that key (a held one reuses)
    assert jc("show", "jb-aaaaaa22", "--json").returncode == 1


def test_a_raw_fault_is_delivered_verbatim(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(faults=[fj.fault(command="capacity",
               raw={"stdout": "garbage", "stderr": "e", "exit": 3})]))  # fmt: skip
    result = jc("capacity", "--json")
    assert (result.returncode, result.stdout, result.stderr) == (3, "garbage", "e")


def test_a_sleep_and_a_hang_fault(fake_tools: Toolbox) -> None:
    tool = fj.install(fake_tools, fj.world(faults=[fj.fault(command="capacity", sleep=0.3)]))
    started = time.monotonic()
    assert jc("capacity", "--json").returncode == 0
    assert time.monotonic() - started >= 0.3
    set_scenario(tool, faults=[fj.fault(command="capacity", hang=True)], max_hang_seconds=30)
    started = time.monotonic()
    hung = gateway.run(["jobsctl", "capacity", "--json"], timeout=1)
    assert hung.outcome is Outcome.TIMEOUT and time.monotonic() - started < 10


def test_a_signal_ends_the_process_as_the_real_tool_does(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, {**fj.world(faults=[fj.fault(command="capacity", hang=True)]),
                            "max_hang_seconds": 30})  # fmt: skip
    proc = subprocess.Popen(["jobsctl", "capacity", "--json"], env=dict(os.environ),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)  # fmt: skip
    try:
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)  # the exact child this test started
        out, _ = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert (proc.returncode, out) == (-signal.SIGTERM, b"")  # no handler: the default disposition


def test_version_honors_a_fault(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.world(faults=[fj.fault(command="--version",
               raw={"stdout": "jobsctl 0.1.0\n"})]))  # fmt: skip
    assert gateway.run(["jobsctl", "--version"], timeout=30).stdout == "jobsctl 0.1.0\n"


def _write(tool: FakeTool, text: str) -> None:
    (tool.state_dir / "scenario.json").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "scenario",
    [
        '{"faults": [{"when": {"nth": 0.5}}]}',
        '{"faults": [{"when": {"colour": "red"}}]}',
        '{"faults": [{"when": {}, "sleep": "x"}]}',
        '{"faults": [{"when": {}, "error": {"code": "nope"}}]}',
        '{"faults": [{"when": {}, "error": {"code": "refused"}}]}',
        '{"faults": [{"when": {}, "error": {"code": "ambiguous"}}]}',
        '{"faults": [{"when": {}, "error": {"code": "ambiguous", "candidates": ["jb-aaaaaa22"]}}]}',
        '{"faults": [{"when": {}, "error": {"code": "usage", "x": 1}}]}',
        '{"faults": "x"}',
        '{"jobs": [{"id": "bad"}]}',
        '{"queues": []}',
        '{"global_cap": "x"}',
        '{"env_defined": "x"}',
        '{"max_hang_seconds": "x"}',
        "[1]",
        "not json",
    ],
)
def test_a_bad_scenario_is_a_harness_error_with_exit_99(tool: FakeTool, scenario: str) -> None:
    _write(tool, scenario)
    result = jc("capacity", "--json")
    assert result.returncode == 99
    assert "fake jobsctl: harness error" in result.stderr


def test_the_fake_cannot_be_installed_under_a_state_changing_name(fake_tools: Toolbox) -> None:
    for name in ("crontab", "Jobsctl", "sh"):
        with pytest.raises(ValueError):
            fake_tools.install(name, fj.FAKE_SCRIPT, {})


def test_calls_are_recorded_with_command_cwd_and_env(tool: FakeTool, tmp_path: Path) -> None:
    gateway.jobsctl(["jobsctl"], ["capacity", "--json"], cwd=tmp_path)
    (call,) = tool.calls
    assert call.extra["command"] == "capacity" and call.cwd == str(tmp_path)
    assert call.argv == ("jobsctl", "capacity", "--json") and "HOME" in call.env
