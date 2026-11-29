"""The named scenarios of the fake jobsctl and the run-outcomes table of interface.md: every row
is reachable from a scenario of the fake review-run, the fake jobsctl or both."""

from __future__ import annotations

import json
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Outcome
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.pinned_schemas import assert_valid

PR = fr.PR


def launch() -> gateway.Result:
    return gateway.review_run(
        ["review-run"],
        ["run", PR, "--json", "--mode", "headless", "--no-wait", "--label", "rw-item=it-1",
         "--label", "rw-round=1", "--actor", "auto:review-watch"],
    )  # fmt: skip


def listing() -> list[dict[str, Any]]:
    got = gateway.review_run(
        ["review-run"], ["list", "--label", "rw-item=it-1", "--label", "rw-round=1", "--json"]
    )
    assert got.returncode == 0
    return json.loads(got.stdout)["runs"]  # type: ignore[no-any-return]


def show(ref: str = fj.JOB) -> gateway.Result:
    return gateway.jobsctl(["jobsctl"], ["show", ref, "--json"])


def shown() -> dict[str, Any]:
    result = show()
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert_valid(out, "jobsctl", "cli/show")
    return out  # type: ignore[no-any-return]


def test_an_unknown_scenario_name_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown scenario 'nope'"):
        fj.scenario("nope")


@pytest.mark.parametrize(
    "name,status,reason,hold,exit_code",
    [
        ("job_queued", "queued", None, None, None),
        ("job_starting", "starting", None, None, None),
        ("job_running", "running", None, None, None),
        ("job_done", "done", "exit", None, 0),
        ("held_exit_13", "held", None, "exit_13", 13),
        ("held_escalated", "held", None, "escalated", None),
        ("held_manual", "held", None, "manual", None),
        ("failed_exit_11", "failed", "exit", None, 11),
        ("failed_exit_12", "failed", "exit", None, 12),
        ("failed_exit_2", "failed", "exit", None, 2),
        ("failed_signaled", "failed", "signaled", None, None),
        ("failed_timeout", "failed", "timeout", None, 143),
        ("failed_lost", "failed", "lost", None, None),
        ("failed_spawn_failed", "failed", "spawn_failed", None, None),
        ("failed_missing_env", "failed", "missing_env", None, None),
        ("canceled", "canceled", "canceled", None, None),
        ("canceled_forced", "canceled", "forced", None, None),
        ("canceled_vetoed", "canceled", "vetoed", None, None),
    ],
)
def test_each_job_scenario_shows_the_status_review_watch_reads(
    fake_tools: Toolbox, name: str, status: str, reason: str | None, hold: str | None,
    exit_code: int | None,
) -> None:  # fmt: skip
    fj.install(fake_tools, fj.scenario(name))
    out = shown()
    assert (out["status"], out["reason"], out["hold_reason"]) == (status, reason, hold)
    assert (out["exit"] or {}).get("code") == exit_code
    assert out["unique_key"] == fj.UNIQUE_KEY
    assert out["labels"] == sorted(fj.LABELS)


def test_a_held_job_with_exit_13_is_the_pre_run_escalation(fake_tools: Toolbox) -> None:
    """interface.md: "no run; exit 13 (envelope with `hook`, or job `held` with `exit_13`)"."""
    fj.install(fake_tools, fj.scenario("held_exit_13"))
    out = shown()
    assert out["status"] == "held" and out["hold_reason"] == "exit_13"
    assert out["exit"] == {"kind": "exited", "code": 13, "signal": None, "core": False}
    result = gateway.jobsctl(["jobsctl"], ["resolve", fj.JOB, "--as", "canceled", "--json"])
    assert json.loads(result.stdout)["job"]["status"] == "canceled"


def test_the_job_is_gone(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("job_gone"))
    result = show()
    assert result.returncode == 10 and json.loads(result.stdout)["error"]["code"] == "not_found"


def test_jobsctl_itself_failing(fake_tools: Toolbox) -> None:
    for name, code in (("busy", "busy"), ("internal", "internal")):
        fj.install(fake_tools, fj.scenario(name))
        result = gateway.jobsctl(["jobsctl"], ["capacity", "--json"])
        assert result.returncode == 1 and json.loads(result.stdout)["error"]["code"] == code


def test_the_empty_scenario_has_no_queue_until_the_first_add(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("empty"))
    out = json.loads(
        gateway.jobsctl(["jobsctl"], ["capacity", "--queue", "reviews", "--json"]).stdout
    )
    assert out["queues"][0]["known"] is False


# --- the run-outcomes table, row by row -------------------------------------------------------

# Each row of the table in interface.md "Run outcomes", with the scenario(s) that produce its
# observation. The table's rows are the keys; a row missing here, or a scenario that no longer
# exists, fails the test.
ROWS: dict[str, dict[str, str]] = {
    "the round's run exists": {"review-run": "run_exists_running"},
    "no run; job queued, starting or running": {"jobsctl": "job_running"},
    "no run; exit 13, envelope with hook": {"review-run": "pre_run_escalated"},
    "no run; exit 13, job held with exit_13": {"jobsctl": "held_exit_13"},
    "no run; exit 11, envelope": {"review-run": "pre_run_vetoed"},
    "no run; exit 11, job ended with exit 11": {"jobsctl": "failed_exit_11"},
    "launch blocked: tool_missing": {"review-run": "blocked_tool_missing"},
    "launch blocked: tool_too_old": {"review-run": "blocked_tool_too_old"},
    "launch blocked: no_tmux": {"review-run": "blocked_no_tmux"},
    "launch blocked: schema_newer": {"review-run": "blocked_schema_newer"},
    "launch blocked: state_unsafe": {"review-run": "blocked_state_unsafe"},
    "launch blocked: plugin_changed": {"review-run": "blocked_plugin_changed"},
    "no run; exit 12 retryable": {"review-run": "envelope_retryable"},
    "no run; exit 12 not retryable": {
        "review-run": "envelope_not_retryable",
        "jobsctl": "failed_exit_12",
    },  # fmt: skip
    "no run; exit 20 envelope": {"review-run": "refused_not_open"},
    "no run; exit 2 envelope": {"review-run": "usage", "jobsctl": "failed_exit_2"},
    "no run; exit 10 envelope": {"review-run": "not_found"},
    "launch lost: job ended with another exit": {"jobsctl": "failed_signaled"},
    "launch lost: job gone": {"jobsctl": "job_gone"},
    "launch lost: inline call killed": {"review-run": "launch_killed"},
    "launch lost: inline call timed out": {"review-run": "launch_hangs"},
    "jobsctl pass_env_undefined (the created job is canceled)": {"jobsctl": "empty"},
}
INTERFACE = __import__("pathlib").Path(__file__).resolve().parent.parent / "docs" / "interface.md"


def table_rows() -> list[str]:
    text = INTERFACE.read_text(encoding="utf-8")
    start = text.index("| Observation | Round | Launch counted |")
    lines = text[start:].splitlines()[2:]
    return [ln for ln in lines[: next(i for i, x in enumerate(lines) if not x.startswith("|"))]]


NEEDLES = (
    "run exists", "queued", "exit 13", "exit 11", "launch blocked", "retryable: true",
    "not retryable", "exit 20", "exit 2 or 10", "launch lost",
)  # fmt: skip
# the table row (its index in interface.md) each ROWS key stands for
TABLE_ROW: dict[str, int] = {
    "the round's run exists": 0,
    "no run; job queued, starting or running": 1,
    "no run; exit 13, envelope with hook": 2,
    "no run; exit 13, job held with exit_13": 2,
    "no run; exit 11, envelope": 3,
    "no run; exit 11, job ended with exit 11": 3,
    "launch blocked: tool_missing": 4,
    "launch blocked: tool_too_old": 4,
    "launch blocked: no_tmux": 4,
    "launch blocked: schema_newer": 4,
    "launch blocked: state_unsafe": 4,
    "launch blocked: plugin_changed": 4,
    "no run; exit 12 retryable": 5,
    "no run; exit 12 not retryable": 6,
    "no run; exit 20 envelope": 7,
    "no run; exit 2 envelope": 8,
    "no run; exit 10 envelope": 8,
    "launch lost: job ended with another exit": 9,
    "launch lost: job gone": 9,
    "launch lost: inline call killed": 9,
    "launch lost: inline call timed out": 9,
    "jobsctl pass_env_undefined (the created job is canceled)": 4,
}


def test_the_table_in_the_interface_has_the_rows_this_module_covers() -> None:
    rows = table_rows()
    assert len(rows) == 10  # the ten observation rows of Run outcomes
    first_cells = [r.split("|")[1].strip() for r in rows]
    for needle in NEEDLES:
        assert any(needle in cell for cell in first_cells), needle


def test_every_table_row_is_mapped_to_a_rows_key_and_back() -> None:
    assert set(TABLE_ROW) == set(ROWS)
    assert set(TABLE_ROW.values()) == set(range(len(table_rows())))
    first_cells = [r.split("|")[1].strip() for r in table_rows()]
    for key, index in TABLE_ROW.items():
        assert NEEDLES[index] in first_cells[index], key


@pytest.mark.parametrize("row", sorted(ROWS))
def test_every_row_has_scenarios_that_exist(row: str) -> None:
    for tool, name in ROWS[row].items():
        scenario = (fr if tool == "review-run" else fj).scenario(name)
        assert isinstance(scenario, dict)


# What each scenario of ROWS makes review-watch observe: for review-run the launch (exit code, then
# the envelope's code and reason, or the run's state); for jobsctl a show (status, hold reason,
# reason, the job's own exit code).
RR_OBSERVED: dict[str, tuple[int, str | None, str | None]] = {
    "run_exists_running": (0, "running", None),
    "pre_run_escalated": (13, "escalated", None),
    "pre_run_vetoed": (11, "vetoed", None),
    "blocked_tool_missing": (12, "failed", "tool_missing"),
    "blocked_tool_too_old": (12, "failed", "tool_too_old"),
    "blocked_no_tmux": (12, "failed", "no_tmux"),
    "blocked_schema_newer": (12, "failed", "schema_newer"),
    "blocked_state_unsafe": (12, "failed", "state_unsafe"),
    "blocked_plugin_changed": (12, "failed", "plugin_changed"),
    "envelope_retryable": (12, "failed", "lower_failed"),
    "envelope_not_retryable": (12, "failed", "lower_failed"),
    "refused_not_open": (20, "refused", "not_open"),
    "usage": (2, "usage", None),
    "not_found": (10, "not_found", None),
    "launch_killed": (143, None, None),
}
JC_OBSERVED: dict[str, tuple[str, str | None, str | None, int | None]] = {
    "job_running": ("running", None, None, None),
    "held_exit_13": ("held", "exit_13", None, 13),
    "failed_exit_11": ("failed", None, "exit", 11),
    "failed_exit_12": ("failed", None, "exit", 12),
    "failed_exit_2": ("failed", None, "exit", 2),
    "failed_signaled": ("failed", None, "signaled", None),
}
FLAT = [(row, tool, name) for row, pairs in sorted(ROWS.items()) for tool, name in pairs.items()]


@pytest.mark.parametrize("row,tool,name", FLAT, ids=[f"{r[:30]}|{t}|{n}" for r, t, n in FLAT])
def test_every_row_scenario_makes_its_observation(
    fake_tools: Toolbox, row: str, tool: str, name: str
) -> None:
    if tool == "jobsctl":
        fj.install(fake_tools, fj.scenario(name))
        if name == "job_gone":
            result = show()
            assert (result.returncode, json.loads(result.stdout)["error"]["code"]) == (
                10, "not_found",
            )  # fmt: skip
        elif name == "empty":
            added = gateway.jobsctl(
                ["jobsctl"], ["add", "--pass-env", "GH_TOKEN", "--json", "--", "x"]
            )
            assert json.loads(added.stdout)["warnings"][0]["code"] == "pass_env_undefined"
        else:
            out = shown()
            status, hold, reason, code = JC_OBSERVED[name]
            assert (out["status"], out["hold_reason"], out["reason"]) == (status, hold, reason)
            assert (out["exit"] or {}).get("code") == code
        return
    fr.install(fake_tools, fr.scenario(name))
    if name == "launch_hangs":
        fr.install(fake_tools, {**fr.scenario(name), "max_hang_seconds": 30})
        hung = gateway.run(["review-run", "run", PR, "--json", "--no-wait"], timeout=1)
        assert hung.outcome is Outcome.TIMEOUT
        return
    if name == "run_exists_running":
        (found,) = listing()
        assert (found["state"], found["labels"]) == ("running", list(fr.ITEM_LABELS))
        return
    code, kind, reason = RR_OBSERVED[name]
    result = launch()
    assert result.returncode == code
    if kind is None:
        assert result.stdout == ""
        return
    error = json.loads(result.stdout)["error"]
    assert (error["code"], error.get("reason")) == (kind, reason)
    assert_valid({"error": error}, "review-run", "cli/error")
    assert listing() == []


def test_pass_env_undefined_is_reachable_from_the_default_add(fake_tools: Toolbox) -> None:
    fj.install(fake_tools, fj.scenario("empty"))
    result = gateway.jobsctl(
        ["jobsctl"],
        ["add", "--queue", "reviews", "--pass-env", "GH_TOKEN", "--json", "--", "x"],
    )
    out = json.loads(result.stdout)
    assert [w["code"] for w in out["warnings"]] == ["pass_env_undefined"]
    assert out["created"] is True
    cancel = gateway.jobsctl(["jobsctl"], ["cancel", out["job"]["id"], "--json"])
    assert json.loads(cancel.stdout)["jobs"][0]["status"] == "canceled"
