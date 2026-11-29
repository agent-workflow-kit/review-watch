"""``poll --no-start`` end to end: the real CLI, the real gateway and the fake forgectl."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from review_watch import cli, discover, poll
from review_watch.config import load_config
from review_watch.leases import LeaseLost, Leases
from review_watch.log import read_log
from review_watch.store import Store, StoreError
from tests import fakes_forgectl as ff
from tests.faketools import FakeTool, Toolbox
from tests.pollharness import Cli, write_config
from tests.schema_helpers import assert_valid

GH = "github.com"
GH_PR = "github.com/acme/widgets#7"
GL_PR = "gitlab.com/grp/sub/proj#3"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    return write_config(tmp_path / "config.yaml", [GH])


@pytest.fixture
def rw(capsys: pytest.CaptureFixture[str], config: Path) -> Cli:
    return Cli(capsys, config)


def fix(world: dict[str, Any]) -> dict[str, Any]:
    for entry in world["hosts"].values():
        entry["id"] = f"u-{ff.ME}"
    for doc in world["prs"]:
        if doc["backend"] == "gitlab":
            doc["author_association"] = None  # GitLab has no association (the fake sets one)
    return world


def age_items() -> None:
    """Make every item's last PR read old, so the next cycle checks the unlisted ones."""
    with Store.open() as store:
        store.conn.execute("UPDATE items SET last_checked_at = '2020-01-01T00:00:00.000000Z'")


def read_calls(tool: FakeTool) -> int:
    return len([c for c in tool.calls if c.extra.get("command") != "--version"])


def install(tools: Toolbox, world: dict[str, Any]) -> FakeTool:
    """Install the fake; the account id of every host is the one ``ff.snapshot`` puts on the
    request of ``ff.ME`` (``u-<login>``), so the requests are the account's own."""
    return ff.install(tools, fix(world))


def poll_json(rw: Cli, *extra: str) -> dict[str, Any]:
    code, doc = rw.json("poll", "--no-start", *extra)
    assert code == 0, doc
    assert_valid(doc, "cli/poll")
    return doc  # type: ignore[no-any-return]


def states(rw: Cli) -> dict[str, tuple[str, str | None]]:
    code, doc = rw.json("list", "--all")
    assert code == 0
    assert_valid(doc, "cli/list")
    return {i["pr"]: (i["state"], i["skip_reason"]) for i in doc["items"]}


def test_a_new_request_becomes_an_open_item(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    report = poll_json(rw)
    assert (report["discovered"], report["new_items"], report["skipped"]) == (1, 1, 0)
    assert report["hosts"] == [
        {
            "host": GH,
            "listed": 1,
            "complete": True,
            "snapshots": 1,
            "snapshots_deferred": 0,
            "error": None,
        }
    ]
    assert (report["started"], report["finalized"], report["already_running"]) == (0, 0, False)
    assert states(rw) == {GH_PR: ("open", None)}


@pytest.mark.parametrize(
    ("name", "pr", "expected"),
    [
        ("team_and_direct", GH_PR, ("open", None)),
        ("null_instance", GH_PR, ("open", None)),
        ("null_requested_at", GH_PR, ("open", None)),
        ("null_is_bot", GH_PR, ("skipped", "bot_unknown")),
        ("draft", GH_PR, ("skipped", "draft")),
        ("already_reviewed_github", GH_PR, ("skipped", "already_reviewed")),
        ("already_reviewed_gitlab", GL_PR, ("skipped", "already_reviewed")),
    ],
)
def test_the_named_scenarios_record_the_documented_state(
    fake_tools: Toolbox,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    pr: str,
    expected: tuple[str, str | None],
) -> None:
    world = ff.scenario(name)
    host = pr.partition("/")[0]
    rw = Cli(capsys, write_config(tmp_path / "c.yaml", [host]))
    install(fake_tools, world)
    report = poll_json(rw)
    assert report["errors"] == []
    assert states(rw) == {pr: expected}
    assert report["skipped"] == (1 if expected[0] == "skipped" else 0)


def test_gitlab_finished_requests_next_to_an_outstanding_one(
    fake_tools: Toolbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rw = Cli(capsys, write_config(tmp_path / "c.yaml", ["gitlab.com"]))
    install(fake_tools, ff.scenario("gitlab_finished_requests"))
    poll_json(rw)
    assert states(rw) == {
        "gitlab.com/grp/sub/proj#3": ("skipped", "already_reviewed"),
        "gitlab.com/grp/sub/proj#4": ("open", None),
    }


def test_a_draft_made_ready_is_snapshotted_again_and_opens(fake_tools: Toolbox, rw: Cli) -> None:
    tool = install(fake_tools, ff.scenario("draft"))
    poll_json(rw)
    assert states(rw) == {GH_PR: ("skipped", "draft")}
    tool.set_scenario(fix(ff.scenario("draft_ready")))
    report = poll_json(rw)
    assert report["hosts"][0]["snapshots"] == 1
    assert states(rw) == {GH_PR: ("open", None)}


def test_a_second_cycle_with_nothing_new_takes_no_snapshot(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    again = poll_json(rw)
    assert (again["new_items"], again["hosts"][0]["snapshots"]) == (0, 0)


def test_max_snapshots_defers_the_rest_and_reports_it(
    fake_tools: Toolbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rw = Cli(capsys, write_config(tmp_path / "c.yaml", [GH], "poll:\n  max_snapshots: 1\n"))
    prs = [ff.snapshot(f"github.com/acme/widgets#{n}") for n in (7, 8, 9)]
    install(fake_tools, ff.world(prs=prs))
    report = poll_json(rw)
    assert report["hosts"][0]["snapshots"] == 1
    assert report["hosts"][0]["snapshots_deferred"] == 2
    assert report["new_items"] == 1
    code, status = rw.json("status")
    assert status["last_poll"]["hosts"][0]["snapshots_deferred"] == 2
    poll_json(rw)
    poll_json(rw)
    assert len(states(rw)) == 3


def test_a_failed_host_is_reported_and_the_others_continue(
    fake_tools: Toolbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rw = Cli(capsys, write_config(tmp_path / "c.yaml", [GH, "gitlab.com"]))
    world = ff.world(
        {
            GH: ff.host(),
            "gitlab.com": ff.host("gitlab", id="11", error=ff.error("upstream_error", "down")),
        },
        [ff.snapshot(GH_PR)],
    )
    install(fake_tools, world)
    report = poll_json(rw)
    by_host = {h["host"]: h for h in report["hosts"]}
    assert by_host[GH]["error"] is None and by_host["gitlab.com"]["error"] is not None
    assert [e["host"] for e in report["errors"]] == ["gitlab.com"]
    assert report["errors"][0]["pr"] is None
    assert states(rw) == {GH_PR: ("open", None)}
    code, status = rw.json("status")
    failing = {h["host"]: h["consecutive_failures"] for h in status["last_poll"]["hosts"]}
    assert failing == {GH: 0, "gitlab.com": 1}
    poll_json(rw)
    _, status = rw.json("status")
    assert {h["host"]: h["consecutive_failures"] for h in status["last_poll"]["hosts"]}[
        "gitlab.com"
    ] == 2


def test_every_host_failing_is_exit_12_with_only_the_envelope(fake_tools: Toolbox, rw: Cli) -> None:
    world = ff.world({GH: ff.host(error=ff.error("auth_required", "no token"))}, [])
    install(fake_tools, world)
    code, out, _ = rw("poll", "--no-start", "--json")
    assert code == 12
    doc = json.loads(out)
    assert_valid(doc, "cli/error")
    assert doc["error"]["reason"] == "all_hosts_failed"
    assert doc["error"]["details"]["hosts"] == [{"host": GH, "code": "auth_required"}]
    # the failure was still counted
    _, status = rw.json("status")
    assert status["last_poll"]["hosts"][0]["consecutive_failures"] == 1


def test_a_snapshot_failure_is_one_pr_and_leaves_the_others(fake_tools: Toolbox, rw: Cli) -> None:
    prs = [ff.snapshot(GH_PR), ff.snapshot("github.com/acme/widgets#8")]
    fault = ff.fault(command="snapshot", pr=GH_PR, error=ff.error("not_found", "gone"))
    install(fake_tools, ff.world(prs=prs, faults=[fault]))
    report = poll_json(rw)
    assert [(e["host"], e["pr"], e["code"]) for e in report["errors"]] == [(GH, GH_PR, "not_found")]
    assert states(rw) == {"github.com/acme/widgets#8": ("open", None)}
    assert report["hosts"][0]["error"] is None


def test_rate_limited_with_retry_after_pauses_the_host_across_cycles(
    fake_tools: Toolbox, rw: Cli
) -> None:
    fault = ff.fault(
        command="whoami", error=ff.error("rate_limited", "slow down", retry_after=3600)
    )
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)], faults=[fault]))
    code, out, _ = rw("poll", "--no-start", "--json")
    assert code == 12  # the only host failed
    first = read_calls(tool)
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR)])))  # the host is healthy again
    code, out, _ = rw("poll", "--no-start", "--json")
    assert code == 12  # but the pause has not ended: no call is made
    assert read_calls(tool) == first
    assert json.loads(out)["error"]["details"]["hosts"] == [{"host": GH, "code": "rate_limited"}]


def test_a_pause_that_has_ended_is_dropped(fake_tools: Toolbox, rw: Cli, config: Path) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    settings = load_config(str(config)).settings
    with Store.open() as store:
        store.conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES ('host_pause', ?, ?)",
            (json.dumps({GH: time.time() - 5}), store.now()),
        )
    report = poll_json(rw)
    assert report["errors"] == [] and tool.calls
    assert settings.hosts == [GH]


def test_a_partial_whoami_failure_code_is_the_hosts(
    fake_tools: Toolbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rw = Cli(capsys, write_config(tmp_path / "c.yaml", [GH, "gitlab.com"]))
    world = ff.world(
        {GH: ff.host(), "gitlab.com": ff.host("gitlab", id="11", me_matches_login=False)},
        [ff.snapshot(GH_PR)],
    )
    install(fake_tools, world)
    report = poll_json(rw)
    (err,) = report["errors"]
    assert (err["host"], err["code"], err["details"]) == (
        "gitlab.com",
        "config_invalid",
        {"key": "forgectl me"},
    )


def test_poll_repo_filters_the_listing_after_it_is_fetched(fake_tools: Toolbox, rw: Cli) -> None:
    prs = [ff.snapshot(GH_PR), ff.snapshot("github.com/acme/other#1")]
    install(fake_tools, ff.world(prs=prs))
    report = poll_json(rw, "--repo", "github.com/acme/other")
    assert report["discovered"] == 1 and report["hosts"][0]["listed"] == 2
    assert list(states(rw)) == ["github.com/acme/other#1"]


def test_a_bad_repo_filter_is_exit_2(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world())
    code, out, _ = rw("poll", "--no-start", "--repo", "-x", "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "usage"


def test_out_of_scope_requests_are_counted_and_not_recorded(
    fake_tools: Toolbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write_config(tmp_path / "c.yaml", [GH], "exclude:\n  - github.com/acme/secret\n")
    rw = Cli(capsys, cfg)
    prs = [ff.snapshot(GH_PR), ff.snapshot("github.com/acme/secret#1")]
    install(fake_tools, ff.world(prs=prs))
    report = poll_json(rw)
    assert (report["discovered"], report["out_of_scope"]) == (1, 1)
    assert list(states(rw)) == [GH_PR]
    _, status = rw.json("status")
    assert status["out_of_scope"] == 1


def test_a_listed_request_that_is_gone_and_merged_closes_its_item(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    age_items()
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="merged")])))
    report = poll_json(rw)
    assert report["closed"] == 1
    assert states(rw) == {GH_PR: ("closed", None)}


def test_a_pr_read_of_another_pr_id_is_a_contract_mismatch_and_closes_nothing(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    age_items()
    with Store.open() as store:
        store.conn.execute("UPDATE items SET pr_id = 'PR_other'")
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="merged")])))
    report = poll_json(rw)
    assert report["closed"] == 0
    assert [e["code"] for e in report["errors"]] == ["lower_contract_mismatch"]


def test_a_failed_pr_read_closes_nothing(fake_tools: Toolbox, rw: Cli) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    age_items()
    fault = ff.fault(command="show", error=ff.error("upstream_error", "x"))
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="merged")], faults=[fault])))
    report = poll_json(rw)
    assert report["closed"] == 0
    assert [e["code"] for e in report["errors"]] == ["upstream_error"]
    assert states(rw) == {GH_PR: ("open", None)}


def test_untrusted_text_in_an_error_is_sanitized_everywhere(fake_tools: Toolbox, rw: Cli) -> None:
    fault = ff.fault(command="snapshot", error=ff.error("not_found", "gone \x1b[31mred‮ rtl"))
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)], faults=[fault]))
    code, out, err = rw("poll", "--no-start")
    assert code == 0
    assert "\x1b" not in out + err and "‮" not in out + err
    assert "<U+001B>" in out
    _, doc = rw.json("poll", "--no-start")
    assert "\x1b" not in json.dumps(doc, ensure_ascii=False)


def test_the_log_gets_the_cycle_and_the_item_changes(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    records = read_log().records
    for rec in records:
        assert_valid(rec, "log")
    events = [r["event"] for r in records]
    assert events == ["item_state", "poll_cycle"]
    assert records[0]["to"] == "open" and records[0]["from"] is None
    assert records[1]["hosts"][0]["host"] == GH and records[1]["forgectl_version"] == ff.VERSION


def test_poll_without_no_start_is_not_implemented_yet(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world())
    code, out, _ = rw("poll", "--json")
    assert code == 2
    assert json.loads(out)["error"]["details"] == {"command": "poll", "not_implemented": True}


def test_a_missing_forgectl_is_exit_12_and_releases_the_lease(fake_tools: Toolbox, rw: Cli) -> None:
    code, out, _ = rw("poll", "--no-start", "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "tool_missing"
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    assert poll_json(rw)["already_running"] is False


# --- the lease -------------------------------------------------------------------------------


def test_a_second_poll_exits_0_already_running(fake_tools: Toolbox, rw: Cli) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    with Store.open() as store:
        held = Leases(store).acquire("poll")
        report = poll_json(rw)
        assert report["already_running"] is True
        assert report["started_at"] == report["finished_at"]
        assert report["hosts"] == [] and report["errors"] == []
        assert all(report[k] == 0 for k in ("discovered", "new_items", "queued", "closed"))
        assert tool.calls == []
        Leases(store).release(held)
    rec = read_log().records[-1]
    assert rec["event"] == "poll_cycle" and rec["already_running"] is True
    assert poll_json(rw)["already_running"] is False


def test_a_lease_of_a_dead_holder_is_taken_over(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    with Store.open() as store:
        store.conn.execute(
            "INSERT INTO leases (name, holder_pid, holder_start, token, acquired_at, renewed_at,"
            " expires_at) VALUES ('poll', ?, 'unverified', '1.' || lower(hex(randomblob(16))),"
            " ?, ?, ?)",
            (dead.pid, "2999-01-01T00:00:00.000000Z", store.now(), "2999-01-01T00:00:00.000000Z"),
        )
    assert poll_json(rw)["already_running"] is False


def test_the_lease_is_released_when_the_cycle_ends(fake_tools: Toolbox, rw: Cli) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    with Store.open(readonly=True) as store:
        (pid, token) = store.conn.execute(
            "SELECT holder_pid, token FROM leases WHERE name = 'poll'"
        ).fetchone()
    assert pid == 0 and token.endswith(".released")


def test_a_lost_lease_writes_nothing_more(fake_tools: Toolbox, config: Path) -> None:
    install(
        fake_tools, ff.world(prs=[ff.snapshot(GH_PR), ff.snapshot("github.com/acme/widgets#8")])
    )
    settings = load_config(str(config)).settings
    calls = {"n": 0}

    def guard() -> None:
        calls["n"] += 1
        if calls["n"] >= 4:
            raise LeaseLost("lost")

    with Store.open() as store:
        with pytest.raises(LeaseLost):
            poll.discover_and_record(
                store, settings, repo=None, cmd=["forgectl"], clocks=poll.Clocks(),
                cancel=threading.Event(), guard=guard,
            )  # fmt: skip
        count = store.conn.execute("SELECT count(*) FROM items").fetchone()[0]
        assert count <= 1  # the PR applied before the loss; none after it
        assert (
            store.conn.execute("SELECT count(*) FROM meta WHERE key = 'last_poll'").fetchone()[0]
            == 0
        )


def test_the_deadline_stops_the_cycle_and_is_reported(
    fake_tools: Toolbox, tmp_path: Path, config: Path
) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    settings = load_config(str(config)).settings
    ticks = iter(range(0, 10**6, 1000))  # every read of the clock is 1000 s later
    clocks = poll.Clocks(monotonic=lambda: float(next(ticks)))
    with Store.open() as store:
        report, rec = poll.run_poll(settings, store, clocks=clocks)
        assert rec is not None
        assert report["deadline_hit"] is True
        assert_valid(report, "cli/poll")
        assert report["hosts"][0]["error"] is None and report["hosts"][0]["listed"] == 0
        assert store.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0


# --- real processes ---------------------------------------------------------------------------


def lease_holder() -> int | None:
    try:
        with Store.open(readonly=True) as store:
            row = store.conn.execute("SELECT holder_pid FROM leases WHERE name = 'poll'").fetchone()
    except StoreError:
        return None  # the first writer has not finished creating the store
    return None if row is None else int(row[0])


def _cli_env(tools: Toolbox) -> dict[str, str]:
    keep = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME")
    env = {k: os.environ[k] for k in keep}
    env.update(PATH=str(tools.bin_dir), LC_ALL="C", PYTHONDONTWRITEBYTECODE="1")
    return env


def _spawn(args: list[str], env: dict[str, str], cwd: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "review_watch", *args],
        env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )  # fmt: skip


def test_two_concurrent_polls_one_runs_and_one_is_already_running(
    fake_tools: Toolbox, config: Path, tmp_path: Path
) -> None:
    slow = ff.fault(command="whoami", sleep=3)
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)], faults=[slow]))
    env = _cli_env(fake_tools)
    argv = ["poll", "--no-start", "--json", "--config", str(config)]
    first = _spawn(argv, env, tmp_path)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:  # wait until the first one holds the lease
            if (Path(os.environ["XDG_STATE_HOME"]) / "review-watch" / "state.db").exists():
                if lease_holder() == first.pid:
                    break
            time.sleep(0.05)
        second = _spawn(argv, env, tmp_path)
        out2, _ = second.communicate(timeout=60)
        out1, _ = first.communicate(timeout=60)
    finally:
        for proc in (first,):
            if proc.poll() is None:
                proc.terminate()
    assert (first.returncode, second.returncode) == (0, 0)
    r1, r2 = json.loads(out1), json.loads(out2)
    assert_valid(r1, "cli/poll")
    assert_valid(r2, "cli/poll")
    assert (r1["already_running"], r2["already_running"]) == (False, True)
    assert r1["new_items"] == 1


def test_sigterm_unwinds_releases_the_lease_and_writes_nothing(
    fake_tools: Toolbox, config: Path, tmp_path: Path
) -> None:
    hang = ff.fault(command="prs", hang=True)
    install(
        fake_tools, {**ff.world(prs=[ff.snapshot(GH_PR)], faults=[hang]), "max_hang_seconds": 30}
    )
    env = _cli_env(fake_tools)
    proc = _spawn(["poll", "--no-start", "--json", "--config", str(config)], env, tmp_path)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if (Path(os.environ["XDG_STATE_HOME"]) / "review-watch" / "state.db").exists():
                if lease_holder() == proc.pid:
                    break
            time.sleep(0.05)
        time.sleep(1.0)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 143 and out == ""
    with Store.open(readonly=True) as store:
        assert (
            store.conn.execute("SELECT token FROM leases WHERE name = 'poll'")
            .fetchone()[0]
            .endswith(".released")
        )
        assert store.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0
        assert (
            store.conn.execute("SELECT count(*) FROM meta WHERE key = 'last_poll'").fetchone()[0]
            == 0
        )
    assert read_log().records == []


def test_the_cli_entry_point_and_main_agree(fake_tools: Toolbox, config: Path) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    assert cli.main(["poll", "--no-start", "--quiet", "--config", str(config)]) == 0
    assert discover.TOOL == "forgectl"


def test_undecided_results_are_counted_per_cause_and_printed() -> None:
    from review_watch.discover import Discovery
    from review_watch.items import Items
    from tests import items_fixtures as fx

    who = fx.identity()
    body = fx.doc()
    body["author"] = {"id": "2002", "login": "alice", "is_bot": False}  # not the listing's id
    taken = fx.taken(body, fx.candidate(author_id="1001"))
    with Store.open() as store:
        outcome = Items(store).apply_snapshot(taken, who, fx.config())
    rec = poll.Recorded("2026-10-02T09:00:00.000000Z", "0.56.2", Discovery(hosts=()))
    poll._count(rec, who, outcome)
    assert dict(rec.undecided) == {"identity_unknown": 1} and rec.new_items == 0
    report = poll.build_report(rec, rec.started_at, 0, deadline_hit=False)
    assert "undecided (identity_unknown): 1" in poll.human_lines(report, rec)
