"""Launch through jobsctl (#22): keys, adoption, capacity, pass_env_undefined, recovery."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_jobsctl as fj
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.launch_harness import Env, lose_answer_after, make_env


def adds(e: Env) -> list[Any]:
    assert e.jc is not None
    return e.runs_of(e.jc, "add")


def jenv(tmp_path: Path, tools: Toolbox, jc: dict[str, Any] | None = None, **kw: Any) -> Env:
    return make_env(tmp_path, tools, jc=jc if jc is not None else fj.world(), **kw)


def test_add_carries_the_pinned_argv_and_the_job_is_recorded(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools)
    item, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "started" and res.job_id is not None
    row = e.row(rid)
    assert (row["state"], row["attempt"], row["job_id"], row["run_id"]) == (
        "running", 1, res.job_id, None,
    )  # fmt: skip
    (call,) = adds(e)
    a = call.argv
    assert a[1:] == (
        "add", "--queue", "reviews", "--unique-key", f"review:{rid}:1",
        "--label", "owner=review-watch", "--label", f"rw-item={item}", "--label", "rw-round=1",
        "--label", "pr=github.com/acme/widgets#1", "--max-retries", "0", "--kill-grace", "125s",
        "--cwd", str(e.settings.jobs_dir), "--json", "--actor", "auto:review-watch", "--",
        call.extra["job_argv"][0], "run", "github.com/acme/widgets#1", "--json", "--mode",
        "headless", "--label", f"rw-item={item}", "--label", "rw-round=1",
        "--actor", "auto:review-watch",
    )  # fmt: skip
    argv = call.extra["job_argv"]
    assert argv[0].startswith("/") and "--no-wait" not in argv
    assert len(f"review:{rid}:1") < 40
    assert e.runs_of(e.rr, "run") == []  # review-watch never ran review-run itself


def test_two_items_for_one_pr_get_two_jobs(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = jenv(tmp_path, fake_tools)
    _, r1 = e.new_round(1, reviewer="github.com/9000")
    _, r2 = e.new_round(1, reviewer="github.com/9001", pr_id="PR_other")
    assert e.launcher.launch(r1).status == "started"
    assert e.launcher.launch(r2).status == "started"
    keys = [c.argv[c.argv.index("--unique-key") + 1] for c in adds(e)]
    assert len(set(keys)) == 2 and e.row(r1)["job_id"] != e.row(r2)["job_id"]


def test_a_crash_after_add_recovers_that_launchs_job(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()

    class Crash(BaseException):
        pass

    real = e.book.transition
    monkeypatch.setattr(e.book, "transition", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        e.launcher.launch(rid)
    assert e.row(rid)["state"] == "queued" and len(adds(e)) == 1
    monkeypatch.setattr(e.book, "transition", real)
    res = e.launcher.launch(rid)
    assert res.status == "adopted" and len(adds(e)) == 1
    assert e.row(rid)["job_id"] == res.job_id and e.row(rid)["attempt"] == 1


def test_an_earlier_attempts_job_is_never_adopted(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = jenv(tmp_path, fake_tools)
    item, rid = e.new_round()
    old = fj.job(
        "jb-aaaaaa42", status="failed", exit_code=12, unique_key=f"review:{rid}:1",
        labels=fj.LABELS, argv=fj.ARGV,
    )  # fmt: skip
    e.jc.set_scenario(fj.world([old]))  # type: ignore[union-attr]
    e.db.conn.execute("UPDATE rounds SET attempt = 1 WHERE id = ?", (rid,))
    res = e.launcher.launch(rid)
    assert res.status == "started" and res.job_id != "jb-aaaaaa42"
    assert adds(e)[0].argv[adds(e)[0].argv.index("--unique-key") + 1] == f"review:{rid}:2"
    assert e.row(rid)["attempt"] == 2


def test_a_live_job_with_the_key_is_adopted_without_add(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()
    live = fj.job("jb-aaaaaa43", status="running", unique_key=f"review:{rid}:1", argv=fj.ARGV)
    e.jc.set_scenario(fj.world([live]))  # type: ignore[union-attr]
    res = e.launcher.launch(rid)
    assert res.status == "adopted" and res.job_id == "jb-aaaaaa43"
    assert adds(e) == []


def test_a_held_job_with_the_key_is_adopted(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()
    held = fj.job(
        "jb-aaaaaa44", status="held", hold_reason="exit_13", unique_key=f"review:{rid}:1",
        argv=fj.ARGV,
    )  # fmt: skip
    e.jc.set_scenario(fj.world([held]))  # type: ignore[union-attr]
    assert e.launcher.launch(rid).job_id == "jb-aaaaaa44"
    assert e.row(rid)["state"] == "running" and adds(e) == []


def test_add_that_finds_the_key_taken_adopts_the_job(tmp_path: Path, fake_tools: Toolbox) -> None:
    """The show before add misses (a race); add answers ``created: false``."""
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()
    live = fj.job("jb-aaaaaa45", status="queued", unique_key=f"review:{rid}:1", argv=fj.ARGV)
    e.jc.set_scenario(  # type: ignore[union-attr]
        fj.world([live], faults=[fj.fault(command="show", nth=1, error=fj.error("not_found"))])
    )
    res = e.launcher.launch(rid)
    assert res.status == "adopted" and res.job_id == "jb-aaaaaa45"
    assert len(adds(e)) == 1


def test_pass_env_undefined_cancels_the_job_and_blocks_once_per_interval(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools, extra="  pass_env: [GH_TOKEN]\n")
    _, rid = e.new_round()
    first = e.launcher.launch(rid)
    assert first.status == "blocked" and first.detail == "pass_env_undefined"
    assert [a.payload["reason"] for a in e.attentions()] == ["submit_failed"]
    assert e.attentions()[0].payload["details"]["code"] == "pass_env_undefined"
    row = e.row(rid)
    assert (row["state"], row["queue_reason"], row["attempt"]) == ("queued", "submit_failed", 0)
    assert row["job_id"] is None and row["not_before"] is not None
    assert [c.extra["command"] for c in e.jc.calls if c.extra["command"] == "cancel"] == ["cancel"]  # type: ignore[union-attr]
    n = len(e.jc.calls)  # type: ignore[union-attr]
    for _ in range(3):  # later cycles inside the interval call nothing
        assert e.launcher.launch(rid).status == "skipped"
    assert len(e.jc.calls) == n  # type: ignore[union-attr]
    # after the interval it tries again; the withdrawn job is not adopted; no second attention
    e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    again = e.launcher.launch(rid)
    assert again.status == "blocked" and len(e.attentions()) == 1
    assert len(adds(e)) == 2


def test_pass_env_defined_launches(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = jenv(
        tmp_path,
        fake_tools,
        jc=fj.world(env_defined=["GH_TOKEN"], env_file="available"),
        extra="  pass_env: [GH_TOKEN]\n",
    )
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    assert "--pass-env" in adds(e)[0].argv


def test_full_queue_submits_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    """Two resumed sessions already hold both slots of a cap of 2: no third starts."""
    e = jenv(tmp_path, fake_tools, jc=fj.scenario("capacity_full"))
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "waiting" and res.detail == "jobsctl_full"
    assert adds(e) == [] and e.row(rid)["state"] == "queued"
    assert e.launcher.launch_queued().started == 0


def test_global_cap_tighter_than_the_queue_is_respected(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools, jc=fj.scenario("capacity_global_tighter"))
    rids = [e.new_round(n)[1] for n in (1, 2, 3)]
    report = e.launcher.launch_queued()
    assert report.started == 1  # effective_free was 1
    assert [e.row(r)["state"] for r in rids] == ["running", "queued", "queued"]


def test_capacity_that_cannot_be_read_launches_nothing(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = jenv(
        tmp_path,
        fake_tools,
        jc=fj.world(faults=[fj.fault(command="capacity", error=fj.error("internal"))]),
    )
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "deferred"
    assert adds(e) == []


def test_failed_add_with_no_job_defers_and_the_next_cycle_launches_once(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(
        tmp_path,
        fake_tools,
        jc=fj.world(faults=[fj.fault(command="add", nth=1, error=fj.error("busy"))]),
    )
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "deferred"
    assert e.row(rid)["attempt"] == 0
    assert e.launcher.launch(rid).status == "started"
    assert e.row(rid)["attempt"] == 1


def test_lost_add_answer_is_recovered_by_key_not_added_twice(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()
    with gateway.use_backend(lose_answer_after("add")):
        res = e.launcher.launch(rid)
    assert res.status == "adopted" and len(adds(e)) == 1
    assert e.row(rid)["state"] == "running"


def test_without_the_key_lookup_a_lost_add_would_add_twice(
    tmp_path: Path, fake_tools: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation check on the recovery path: a crash, then no ``show --unique-key``."""
    from review_watch import launch as lc

    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()

    class Crash(BaseException):
        pass

    real = e.book.transition
    monkeypatch.setattr(e.book, "transition", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        e.launcher.launch(rid)
    monkeypatch.setattr(e.book, "transition", real)
    monkeypatch.setattr(lc.Launcher, "_job_by_key", lambda *a, **k: None)
    e.launcher.launch(rid)
    # the fake's own key rule saves the day here (created: false); the real guard is ours
    assert len(adds(e)) == 2


def test_round_ended_during_the_launch_cancels_what_it_created(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()

    def backend(call: gateway.Call) -> gateway.Result:
        res = gateway._spawn(call)  # pyright: ignore[reportPrivateUsage]
        if "add" in call.argv:  # a human rejects the round while the launch runs
            e.db.conn.execute(
                "UPDATE rounds SET state = 'rejected', rev = rev + 1, queue_reason = NULL"
                " WHERE id = ?",
                (rid,),
            )
        return res

    with gateway.use_backend(backend):
        res = e.launcher.launch(rid)
    assert res.status == "busy"
    cancels = e.runs_of(e.jc, "cancel")  # type: ignore[arg-type]
    assert len(cancels) == 1


def test_jobsctl_required_but_missing_blocks(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = jenv(tmp_path, fake_tools)
    _, rid = e.new_round()
    fake_tools.remove("jobsctl")
    res = e.launcher.launch(rid)
    assert res.status == "blocked" and res.detail == "tool_missing"
    assert e.row(rid)["state"] == "queued"


def test_auto_without_jobsctl_starts_inline(tmp_path: Path, fake_tools: Toolbox) -> None:
    e = make_env(tmp_path, fake_tools)
    e.config.write_text(
        e.config.read_text().replace("use_jobsctl: false", "use_jobsctl: auto"), encoding="utf-8"
    )
    from review_watch import launch as lc
    from review_watch.config import load_config

    e.launcher.settings = lc.LaunchSettings.from_config(load_config(str(e.config)), e.root)
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "started"
    assert len(e.runs_of(e.rr, "run")) == 1


def test_jobs_run_review_run_that_exists_before_any_add(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    """A run found by its labels wins over submitting a job."""
    e = jenv(tmp_path, fake_tools)
    item, rid = e.new_round()
    e.rr.set_scenario(fr.world([fr.run("rr-cccccccc", labels=(f"rw-item={item}", "rw-round=1"))]))
    res = e.launcher.launch(rid)
    assert res.status == "adopted" and res.run_id == "rr-cccccccc"
    assert adds(e) == []
    assert json.loads(e.row(rid)["run_ids"]) == ["rr-cccccccc"]


@pytest.mark.parametrize(
    ("err", "reason"),
    [
        (fj.error("usage"), "launch_usage"),
        (fj.error("unknown_queue"), "launch_usage"),
        (fj.error("vetoed"), "pre_run_vetoed"),
        (fj.error("needs_human"), "lower_refused"),
        (fj.error("refused", reason="other_queue"), "lower_refused"),
    ],
)
def test_a_permanent_add_failure_fails_the_round_with_a_known_reason(
    tmp_path: Path, fake_tools: Toolbox, err: dict[str, Any], reason: str
) -> None:
    e = jenv(tmp_path, fake_tools, jc=fj.world(faults=[fj.fault(command="add", error=err)]))
    _, rid = e.new_round()
    res = e.launcher.launch(rid)
    assert res.status == "failed" and res.detail == reason
    row = e.row(rid)
    assert (row["state"], row["attempt"], row["job_id"]) == ("failed", 1, None)
    assert json.loads(row["failure"])["reason"] == reason
    assert [a.payload["reason"] for a in e.attentions()] == ["failed"]
    assert len(adds(e)) == 1  # never added twice


@pytest.mark.parametrize("code", ["busy", "internal"])
def test_a_transient_add_failure_defers(tmp_path: Path, fake_tools: Toolbox, code: str) -> None:
    e = jenv(
        tmp_path, fake_tools, jc=fj.world(faults=[fj.fault(command="add", error=fj.error(code))])
    )
    _, rid = e.new_round()
    assert e.launcher.launch(rid).status == "deferred"
    assert e.row(rid)["state"] == "queued" and e.row(rid)["attempt"] == 0


def _missing_env(rid: str) -> dict[str, Any]:
    return fj.world(
        env_defined=["GH_TOKEN"],
        env_file="available",
        overlay={f"review:{rid}:1": fj.job_fields(status="failed", reason="missing_env")},
    )


def test_a_job_that_failed_missing_env_right_after_add_is_blocked(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools, extra="  pass_env: [GH_TOKEN]\n")
    _, rid = e.new_round()
    e.jc.set_scenario(_missing_env(rid))  # type: ignore[union-attr]
    res = e.launcher.launch(rid)
    assert res.status == "blocked" and res.detail == "pass_env_undefined"
    row = e.row(rid)
    assert (row["state"], row["attempt"], row["job_id"]) == ("queued", 0, None)


def test_a_failed_missing_env_job_found_by_key_is_never_adopted(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(tmp_path, fake_tools, extra="  pass_env: [GH_TOKEN]\n")
    _, rid = e.new_round()
    e.jc.set_scenario(_missing_env(rid))  # type: ignore[union-attr]
    with gateway.use_backend(lose_answer_after("add")):  # the add answer is lost
        res = e.launcher.launch(rid)
    assert res.status == "blocked" and res.detail == "pass_env_undefined"
    assert e.row(rid)["state"] == "queued"
    assert adds(e) and len(adds(e)) == 1 and e.row(rid)["job_id"] is None
    # a later cycle submits again: the failed job holds no key, it is not adopted
    e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    again = e.launcher.launch(rid)
    assert again.status == "blocked" and len(e.attentions()) == 1 and len(adds(e)) == 2


def test_a_failed_cancel_keeps_the_round_blocked_and_is_retried(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(
        tmp_path,
        fake_tools,
        jc=fj.world(faults=[fj.fault(command="cancel", nth=1, error=fj.error("busy"))]),
        extra="  pass_env: [GH_TOKEN]\n",
    )
    _, rid = e.new_round()
    first = e.launcher.launch(rid)
    assert first.status == "blocked" and first.detail == "pass_env_undefined"
    assert len(e.runs_of(e.jc, "cancel")) == 1  # type: ignore[arg-type]
    # the live job is not adopted next cycle: the cancel is retried first
    e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    second = e.launcher.launch(rid)
    assert second.status == "blocked" and e.row(rid)["state"] == "queued"
    cancels = e.runs_of(e.jc, "cancel")  # type: ignore[arg-type]
    # the first job's cancel is retried (and lands); the job added after it is canceled too
    assert len(cancels) == 3 and cancels[0].argv[2] == cancels[1].argv[2] != cancels[2].argv[2]
    assert len(adds(e)) == 2


def test_a_cancel_that_keeps_failing_never_adopts_the_job(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    e = jenv(
        tmp_path,
        fake_tools,
        jc=fj.world(faults=[fj.fault(command="cancel", error=fj.error("busy"))]),
        extra="  pass_env: [GH_TOKEN]\n",
    )
    _, rid = e.new_round()
    for _ in range(3):
        res = e.launcher.launch(rid)
        assert res.status == "blocked"
        e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    assert len(adds(e)) == 1 and e.row(rid)["job_id"] is None


def test_a_cancel_refused_live_keeps_the_job_pending_and_is_never_adopted(
    tmp_path: Path, fake_tools: Toolbox
) -> None:
    live = fj.error("refused", reason="live")
    e = jenv(
        tmp_path,
        fake_tools,
        jc=fj.world(faults=[fj.fault(command="cancel", error=live)]),
        extra="  pass_env: [GH_TOKEN]\n",
    )
    _, rid = e.new_round()
    for _ in range(3):
        res = e.launcher.launch(rid)
        assert res.status == "blocked" and res.detail == "pass_env_undefined"
        e.db.conn.execute("UPDATE rounds SET not_before = NULL")
    assert len(adds(e)) == 1 and e.row(rid)["job_id"] is None
    pending = e.db.conn.execute(
        "SELECT value FROM meta WHERE key = 'launch_cancel_pending'"
    ).fetchone()
    assert pending is not None and rid in pending[0]
