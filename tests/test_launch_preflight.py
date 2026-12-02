"""The ``--version`` preflight of the launch step (#89): review-run always, pr-comment when an
automatic action is enabled for the round's repo; same major and minor as the pin, any patch.
A tool that is missing, fails, prints anything else or is another minor blocks the launch
(``tool_missing`` / ``tool_too_old``), costs nothing but the round's ``submit_failed`` wait."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from review_watch import gateway
from tests import fakes_pr_comment as fp
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.launch_harness import make_env

AUTO = "auto_post:\n  enabled: true\n"


def versions(tool: FakeTool) -> list:
    return [c for c in tool.calls if c.extra.get("command") == "--version"]


def raw(stdout: str, exit_code: int = 0) -> list:
    return [fr.fault(command="--version", raw={"stdout": stdout, "exit": exit_code})]


@pytest.mark.parametrize("version", ["0.33.0", "0.33.6", "0.33.40"])
def test_review_run_patches_of_the_pinned_minor_launch(
    tmp_path: Path, fake_tools: Toolbox, version: str
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.world(version=version))
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    assert len(versions(e.rr)) == 1


@pytest.mark.parametrize("version", ["0.23.0", "0.32.9", "0.34.0", "1.0.0", "0.9.0", "0.32.99"])
def test_review_run_other_minor_blocks_without_running(
    tmp_path: Path, fake_tools: Toolbox, version: str
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.world(version=version))
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_too_old")
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["attempt"]) == ("queued", "submit_failed", 0)
    assert e.runs_of(e.rr, "run") == [] and e.runs_of(e.rr, "list") == []
    assert [a.payload["details"]["code"] for a in e.attentions()] == ["tool_too_old"]


@pytest.mark.parametrize(
    ("stdout", "code"),
    [
        ("", 0), ("review-run\n", 0), ("review-run 0.33\n", 0), ("review-run 0.33.6.1\n", 0),
        ("forgectl 0.33.6\n", 0), ("review-run 0.33.6 extra\n", 0), ("review-run 00.33.6\n", 0),
        ("review-run 0.33.6\nmore\n", 0), ("\x1b[31mreview-run 0.33.6\x1b[0m\n", 0),
        ("review-run 0.33.6\x00\n", 0), ("review-run \xff0.33.6\n", 0),
        ("review-run 0.33.9999999\n", 0), ("review-run " + "9" * 5000 + ".0.0\n", 0),
        ("x" * 100_000, 0), ("review-run 0.33.6\n", 3), ("", 127),
    ],
)  # fmt: skip
def test_review_run_hostile_or_failed_version_blocks_closed(
    tmp_path: Path, fake_tools: Toolbox, stdout: str, code: int
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.world(faults=raw(stdout, code)))
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_too_old")
    assert e.runs_of(e.rr, "run") == []


def test_review_run_missing_blocks_as_tool_missing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    fake_tools.remove("review-run")
    res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_missing")


def test_not_found_between_which_and_the_probe_is_tool_missing(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    """The probe's own NOT_FOUND (a race after ``which``) maps like the rest."""

    def backend(call: gateway.Call) -> gateway.Result:
        if "--version" in call.argv:
            return gateway.Result(call.argv, gateway.Outcome.NOT_FOUND, None)
        return gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]

    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    with gateway.use_backend(backend):
        res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_missing")


def test_a_timed_out_probe_decides_nothing_and_is_retried(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    def backend(call: gateway.Call) -> gateway.Result:
        if "--version" in call.argv:
            return gateway.Result(call.argv, gateway.Outcome.TIMEOUT, None)
        return gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]

    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    with gateway.use_backend(backend):
        res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("deferred", "version_timeout")
    assert e.row(rid)["attempt"] == 0 and e.runs_of(e.rr, "run") == []
    assert e.launcher.launch(rid).status == "started"  # not remembered: asked again


def probe_backend(outcome: gateway.Outcome, seen: list[gateway.Call] | None = None):
    def backend(call: gateway.Call) -> gateway.Result:
        if "--version" in call.argv:
            if seen is not None:
                seen.append(call)
            return gateway.Result(call.argv, outcome, None)
        return gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]

    return backend


def test_a_timed_out_probe_ends_the_cycle_after_one_wait(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    for n in (1, 2, 3):
        e.new_round(n)
    seen: list[gateway.Call] = []
    with gateway.use_backend(probe_backend(gateway.Outcome.TIMEOUT, seen)):
        report = e.launcher.launch_queued()
    assert len(seen) == 1
    assert [(r.status, r.detail) for r in report.results] == [("deferred", "version_timeout")]


def test_the_probe_call_is_capped_in_time_and_output(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    seen: list[gateway.Call] = []

    def backend(call: gateway.Call) -> gateway.Result:
        if "--version" in call.argv:
            seen.append(call)
        return gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]

    with gateway.use_backend(backend):
        assert e.launcher.launch(rid).status == "started"
    assert (seen[0].timeout, seen[0].max_stdout) == (
        gateway.TIMEOUT_VERSION,
        gateway.MAX_STDOUT_VERSION,
    )


def test_an_over_cap_version_output_is_cut_off_by_the_gateway(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    fr.install(fake_tools, fr.world(faults=raw("x" * 20_000)))
    res = gateway.review_run(["review-run"], ["--version"])
    assert res.outcome is gateway.Outcome.OUTPUT_TOO_LARGE
    assert len(res.stdout or "") <= gateway.MAX_STDOUT_VERSION


def test_an_over_cap_outcome_is_tool_too_old(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    with gateway.use_backend(probe_backend(gateway.Outcome.OUTPUT_TOO_LARGE)):
        res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_too_old")


def test_a_cancelled_probe_is_lease_lost_and_not_cached(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    seen: list[gateway.Call] = []
    with gateway.use_backend(probe_backend(gateway.Outcome.CANCELLED, seen)):
        res = e.launcher.launch(rid)
    assert res.status == "lease_lost"
    assert e.launcher.launch(rid).status == "started"  # asked again


def test_a_spawn_failed_probe_defers_and_is_not_cached(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    with gateway.use_backend(probe_backend(gateway.Outcome.SPAWN_FAILED)):
        res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("deferred", "spawn_failed")
    assert e.launcher.launch(rid).status == "started"  # asked again


def test_the_probe_runs_once_per_launcher_and_the_failure_is_remembered(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.world(version="0.34.0"))
    _, r1 = e.new_round()
    _, r2 = e.new_round(2)
    assert e.launcher.launch(r1).detail == "tool_too_old"
    assert e.launcher.launch(r2).detail == "tool_too_old"
    assert len(versions(e.rr)) == 1
    # a new launcher (the next cycle) asks again, and sees the repaired tool
    e.rr.set_scenario(fr.world())
    e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    assert e.make_launcher().launch(r1).status == "started"
    assert len(versions(e.rr)) == 2


def test_success_is_cached_across_rounds(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    _, r1 = e.new_round()
    _, r2 = e.new_round(2)
    assert e.launcher.launch(r1).status == "started"
    assert e.launcher.launch(r2).status == "started"
    assert len(versions(e.rr)) == 1


def test_the_probe_only_calls_version(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools, rr=fr.world(version="0.34.0"))
    _, rid = e.new_round()
    e.launcher.launch(rid)
    assert [c.argv[1:] for c in e.rr.calls] == [("--version",)]


# --- pr-comment ---------------------------------------------------------------------------


def test_pr_comment_is_not_probed_without_an_automatic_action(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    pc = fp.install(fake_tools, fp.world(version="9.9.9"))
    e = make_env(tmp_path, fake_tools)
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    assert pc.calls == []


def test_pr_comment_probed_when_auto_post_is_enabled(tmp_path: Path, fake_tools: Toolbox) -> None:
    pc = fp.install(fake_tools, fp.world())
    e = make_env(tmp_path, fake_tools, extra=AUTO)
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    assert len(versions(pc)) == 1


@pytest.mark.parametrize("version", ["0.38.9", "0.40.0", "1.0.0"])
def test_pr_comment_other_minor_blocks_the_launch(
    tmp_path: Path, fake_tools: Toolbox, version: str
) -> None:
    fp.install(fake_tools, fp.world(version=version))
    e = make_env(tmp_path, fake_tools, extra=AUTO)
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_too_old")
    assert e.runs_of(e.rr, "run") == []


def test_pr_comment_missing_blocks_as_tool_missing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools, extra=AUTO)
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_missing")


@pytest.mark.parametrize("stdout", ["", "pr-comment 0.39\n", "review-run 0.39.1\n", "y" * 50_000])
def test_pr_comment_hostile_version_blocks_closed(
    tmp_path: Path, fake_tools: Toolbox, stdout: str
) -> None:
    fault = fp.fault(command="--version", raw={"stdout": stdout, "exit": 0})
    fp.install(fake_tools, fp.world(faults=[fault]))
    e = make_env(tmp_path, fake_tools, extra=AUTO)
    _, rid = e.new_round()
    assert e.launcher.launch(rid).detail == "tool_too_old"


def test_a_repo_without_automatic_actions_still_launches_when_pr_comment_is_missing(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    extra = "repos:\n  acme/other:\n    auto_post:\n      enabled: true\n"
    e = make_env(tmp_path, fake_tools, extra=extra)
    _, rid = e.new_round()  # acme/widgets: no auto action
    assert e.launcher.launch(rid).status == "started"


def test_version_probe_is_refused_by_the_gateway_only_in_its_exact_form() -> None:
    with pytest.raises(gateway.GatewayRefusal):
        gateway.review_run(["review-run"], ["--version", "x"])
    with pytest.raises(gateway.GatewayRefusal):
        gateway.pr_comment(["pr-comment"], ["--version", "x"])


def test_a_non_executable_pr_comment_is_tool_missing(tmp_path: Path, fake_tools: Toolbox) -> None:
    fp.install(fake_tools, fp.world())
    e = make_env(tmp_path, fake_tools, extra=AUTO)
    plain = tmp_path / "pr-comment-plain"
    plain.write_text("#!/bin/sh\nexit 0\n")
    plain.chmod(0o644)
    e.launcher.settings = dataclasses.replace(e.settings, pr_comment_cmd=(str(plain),))
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert (res.status, res.detail) == ("blocked", "tool_missing")
