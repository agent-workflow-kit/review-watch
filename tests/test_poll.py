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

from review_watch import cli, discover, poll, pollstate
from review_watch.config import load_config
from review_watch.errors import CliError
from review_watch.items import Items
from review_watch.leases import Heartbeat, LeaseLost, Leases
from review_watch.log import read_log
from review_watch.store import Store, StoreError, StoreMissing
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


def test_an_unlisted_item_whose_pull_request_is_still_open_stays_open(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    age_items()
    elsewhere = ff.snapshot(GH_PR, requested=[("someone-else", "outstanding")])  # not listed for us
    tool.set_scenario(fix(ff.world(prs=[elsewhere])))
    report = poll_json(rw)
    assert report["closed"] == 0 and report["errors"] == []
    assert states(rw) == {GH_PR: ("open", None)}
    with Store.open(readonly=True) as store:  # the read happened and was recorded
        stamp = store.conn.execute("SELECT last_checked_at FROM items").fetchone()[0]
    assert stamp > "2021"


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_an_unlisted_item_whose_pull_request_ended_closes(
    fake_tools: Toolbox, rw: Cli, state: str
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    poll_json(rw)
    age_items()
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state=state)])))
    assert poll_json(rw)["closed"] == 1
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


def test_the_full_poll_is_the_command_and_validates_against_its_schema(
    fake_tools: Toolbox, rw: Cli
) -> None:
    install(fake_tools, ff.world())
    code, doc = rw.json("poll")
    assert code == 0
    assert_valid(doc, "cli/poll")
    assert (doc["started"], doc["finalized"], doc["already_running"]) == (0, 0, False)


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


# --- real processes --------------------------------------------------------------------------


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


@pytest.mark.parametrize("hung", ["prs", "snapshot"])
def test_sigterm_unwinds_releases_the_lease_and_writes_nothing(
    fake_tools: Toolbox, config: Path, tmp_path: Path, hung: str
) -> None:
    hang = ff.fault(command=hung, hang=True)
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


# --- closure reads: a rate limit, a poison PR (review round 1) -------------------------------

GH_PR8 = "github.com/acme/widgets#8"


def meta_doc(key: str) -> Any:
    with Store.open(readonly=True) as store:
        return pollstate.get_json(store.conn, key)


def test_a_rate_limited_closure_read_is_reported_and_pauses_the_host(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR), ff.snapshot(GH_PR8)]))
    poll_json(rw)
    age_items()
    fault = ff.fault(command="show", error=ff.error("rate_limited", "slow down", retry_after=3600))
    merged = [ff.snapshot(GH_PR, state="merged"), ff.snapshot(GH_PR8, state="merged")]
    tool.set_scenario(fix(ff.world(prs=merged, faults=[fault])))
    report = poll_json(rw)
    assert report["hosts"][0]["error"] == "rate_limited"
    assert [e["code"] for e in report["errors"]] == ["rate_limited"]  # the host is then skipped
    assert report["closed"] == 0
    pause = meta_doc("host_pause")[GH]
    assert 3500 < pause - time.time() <= 3600
    _, status = rw.json("status")
    assert status["last_poll"]["hosts"][0]["consecutive_failures"] == 1
    calls = read_calls(tool)
    code, _, _ = rw("poll", "--no-start", "--json")
    assert code == 12 and read_calls(tool) == calls  # the pause holds across cycles


def test_a_closure_read_that_always_fails_does_not_starve_the_later_pull_requests(
    fake_tools: Toolbox, rw: Cli
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR), ff.snapshot(GH_PR8)]))
    poll_json(rw)
    age_items()
    poison = ff.fault(command="show", pr=GH_PR, error=ff.error("upstream_error", "boom"))
    merged = [ff.snapshot(GH_PR, state="merged"), ff.snapshot(GH_PR8, state="merged")]
    tool.set_scenario(fix(ff.world(prs=merged, faults=[poison])))
    first = poll_json(rw)
    assert first["closed"] == 0 and [e["pr"] for e in first["errors"]] == [GH_PR]
    assert states(rw) == {GH_PR: ("open", None), GH_PR8: ("open", None)}
    second = poll_json(rw)  # the failed read is not due again for a recheck interval
    assert second["closed"] == 1 and second["errors"] == []
    assert states(rw) == {GH_PR: ("open", None), GH_PR8: ("closed", None)}


# --- the lease: where it is checked (review round 1) -----------------------------------------


class Tape:
    """Records ``guard`` calls and the calls that must follow one immediately."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.unguarded: list[str] = []

    def guard(self) -> None:
        self.events.append("guard")

    def watch(self, owner: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        real = getattr(owner, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not self.events or self.events[-1] != "guard":
                self.unguarded.append(name)
            self.events.append(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)


def test_a_guard_runs_right_before_every_write_and_every_closure_read(
    fake_tools: Toolbox, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prs = [ff.snapshot(GH_PR), ff.snapshot(GH_PR8)]
    tool = install(fake_tools, ff.world(prs=prs))
    settings = load_config(str(config)).settings
    with Store.open() as store:
        poll.run_poll(settings, store)
    age_items()
    # #7 stays listed, #8 is merged and unlisted, #9 fails its snapshot, #10 is new
    new = [ff.snapshot("github.com/acme/widgets#9"), ff.snapshot("github.com/acme/widgets#10")]
    bad = ff.fault(
        command="snapshot", pr="github.com/acme/widgets#9", error=ff.error("not_found", "x")
    )
    tool.set_scenario(
        fix(ff.world(prs=[prs[0], ff.snapshot(GH_PR8, state="merged"), *new], faults=[bad]))
    )
    tape = Tape()
    for owner, name in (
        (Items, "sync_trust_fingerprint"),
        (Items, "record_listing"),
        (Items, "record_snapshot_failure"),
        (Items, "apply_snapshot"),
        (Items, "record_pr_read"),
        (Items, "record_pr_read_failure"),
        (discover, "fetch_pr_read"),
    ):
        tape.watch(owner, name, monkeypatch)
    with Store.open() as store:
        leases = Leases(store)
        lease = leases.acquire("poll")
        rec = poll.discover_and_record(
            store, settings, repo=None, cmd=["forgectl"], clocks=poll.Clocks(),
            cancel=threading.Event(), guard=tape.guard,
        )  # fmt: skip
        leases.release(lease)
    assert tape.unguarded == []
    for name in ("record_snapshot_failure", "apply_snapshot", "fetch_pr_read", "record_pr_read"):
        assert name in tape.events, name
    assert rec.closed == 1


def test_a_failed_closure_read_is_guarded_before_it_is_recorded(
    fake_tools: Toolbox, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    settings = load_config(str(config)).settings
    with Store.open() as store:
        poll.run_poll(settings, store)
    age_items()
    fault = ff.fault(command="show", error=ff.error("not_found", "gone"))
    tool.set_scenario(fix(ff.world(prs=[], faults=[fault])))
    tape = Tape()
    tape.watch(Items, "record_pr_read_failure", monkeypatch)
    tape.watch(discover, "fetch_pr_read", monkeypatch)  # the read sits between the two guards
    with Store.open() as store:
        leases = Leases(store)
        lease = leases.acquire("poll")
        poll.discover_and_record(
            store, settings, repo=None, cmd=["forgectl"], clocks=poll.Clocks(),
            cancel=threading.Event(), guard=tape.guard,
        )  # fmt: skip
        leases.release(lease)
    assert tape.events.count("record_pr_read_failure") == 1 and tape.unguarded == []


def steal_lease() -> None:
    with Store.open() as store:
        store.conn.execute("UPDATE leases SET token = '99.thief' WHERE name = 'poll'")


def written(*keys: str) -> list[str]:
    try:
        store = Store.open(readonly=True)
    except StoreMissing:
        return []
    with store:
        marks = ",".join("?" * len(keys))
        rows = store.conn.execute(f"SELECT key FROM meta WHERE key IN ({marks})", keys).fetchall()
    return sorted(r[0] for r in rows)


@pytest.mark.parametrize("stolen", [False, True], ids=["cancelled", "cancelled_and_stolen"])
@pytest.mark.parametrize("phase", ["discovery", "snapshots", "closure_reads", "closure_last_read"])
def test_a_cancelled_cycle_raises_lease_lost_and_persists_nothing(
    fake_tools: Toolbox,
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    stolen: bool,
) -> None:
    prs = [ff.snapshot(GH_PR), ff.snapshot(GH_PR8)]
    tool = install(fake_tools, ff.world(prs=prs))
    settings = load_config(str(config)).settings
    closure = phase.startswith("closure")
    if closure:  # items the listing no longer returns, all due (one for the last-read case)
        with Store.open() as store:
            poll.run_poll(settings, store)
        age_items()
        if phase == "closure_last_read":
            with Store.open() as store:
                store.conn.execute("DELETE FROM items WHERE pr != ?", (GH_PR,))
        ended = [ff.snapshot(pr, state="merged") for pr in (GH_PR, GH_PR8)]
        tool.set_scenario(fix(ff.world(prs=ended)))  # both read fine and close
    cancel = threading.Event()
    # the first call of each phase completes, then the cycle is cancelled (and the lease taken)
    owner, name = {
        "discovery": (discover, "resolve_identity"),
        "snapshots": (discover, "fetch_snapshot"),
        "closure_reads": (Items, "record_pr_read"),
        "closure_last_read": (Items, "record_pr_read"),
    }[phase]
    real = getattr(owner, name)

    def then_cancel(*args: Any, **kwargs: Any) -> Any:
        got = real(*args, **kwargs)
        if not cancel.is_set():
            if stolen:
                steal_lease()
            cancel.set()
        return got

    monkeypatch.setattr(owner, name, then_cancel)
    before = written("last_poll", "host_pause", "poll_seen")
    with Store.open() as store:
        with pytest.raises(LeaseLost) as caught:
            poll.run_poll(settings, store, cancel=cancel)
        items_now = store.conn.execute("SELECT count(*) FROM items").fetchone()[0]
    # the lease check names the stolen lease; a lost heartbeat alone says the cycle wrote nothing
    assert ("no longer ours" in str(caught.value)) is stolen
    assert written("last_poll", "host_pause", "poll_seen") == before
    assert items_now == {"closure_last_read": 1, "closure_reads": 2}.get(phase, 0)
    if closure:
        assert before == ["host_pause", "last_poll", "poll_seen"]  # only the setup cycle's


def test_a_cycle_cancelled_between_two_hosts_records_no_listing_of_the_first(
    fake_tools: Toolbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_config(str(write_config(tmp_path / "c2.yaml", [GH, "gitlab.com"]))).settings
    world = ff.world(
        {GH: ff.host(), "gitlab.com": ff.host("gitlab", id="11")}, [ff.snapshot(GH_PR)]
    )
    install(fake_tools, world)
    with Store.open() as store:
        poll.run_poll(settings, store)
        store.conn.execute("UPDATE items SET last_seen_at = '2020-01-01T00:00:00.000000Z'")
    cancel = threading.Event()
    real = discover.list_requests

    def then_cancel(*args: Any, **kwargs: Any) -> Any:
        got = real(*args, **kwargs)
        cancel.set()  # the first host's listing is complete; the second host is cancelled
        return got

    monkeypatch.setattr(discover, "list_requests", then_cancel)
    with Store.open() as store:
        with pytest.raises(LeaseLost):
            poll.run_poll(settings, store, cancel=cancel)
        seen = store.conn.execute("SELECT last_seen_at FROM items").fetchone()[0]
    assert seen == "2020-01-01T00:00:00.000000Z"  # the first host's listing was not recorded


def test_a_read_cancelled_in_flight_records_nothing(
    fake_tools: Toolbox, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    settings = load_config(str(config)).settings
    with Store.open() as store:
        poll.run_poll(settings, store)
    age_items()
    tool.set_scenario(fix(ff.world(prs=[ff.snapshot(GH_PR, state="merged")])))
    cancel = threading.Event()
    real = discover.fetch_pr_read

    def cancelled_during(*args: Any, **kwargs: Any) -> Any:
        cancel.set()  # the call sees the event and is killed: a cancelled outcome
        return real(*args, **kwargs)

    monkeypatch.setattr(discover, "fetch_pr_read", cancelled_during)
    with Store.open() as store:
        with pytest.raises(LeaseLost):
            poll.run_poll(settings, store, cancel=cancel)
        checked = store.conn.execute("SELECT last_checked_at FROM items").fetchone()[0]
    assert checked == "2020-01-01T00:00:00.000000Z"  # neither a failure nor a close was recorded


def test_a_lease_stolen_just_before_the_final_write_exits_20_and_persists_nothing(
    fake_tools: Toolbox, rw: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    real = poll.build_report

    def steal_then_build(*args: Any, **kwargs: Any) -> Any:
        steal_lease()  # after the last guard of the discovery, before the persistence
        return real(*args, **kwargs)

    monkeypatch.setattr(poll, "build_report", steal_then_build)
    code, out, _ = rw("poll", "--no-start", "--json")
    assert code == 20
    assert written("last_poll", "host_pause", "poll_seen") == []
    assert [r["event"] for r in read_log().records] == []


def test_a_lease_stolen_mid_cycle_exits_20(
    fake_tools: Toolbox, rw: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR), ff.snapshot(GH_PR8)]))
    real = discover.fetch_snapshot
    calls = {"n": 0}

    def steal_on_first(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            steal_lease()
        return real(*args, **kwargs)

    monkeypatch.setattr(discover, "fetch_snapshot", steal_on_first)
    code, out, _ = rw("poll", "--no-start", "--json")
    assert code == 20 and json.loads(out)["error"]["reason"] == "lease_lost"
    assert written("last_poll") == []
    with Store.open(readonly=True) as store:
        assert store.conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0


def test_the_heartbeat_stops_before_the_lease_is_released(
    fake_tools: Toolbox, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    settings = load_config(str(config)).settings
    order: list[str] = []
    stop, release = Heartbeat.stop, Leases.release

    def stop_spy(self: Heartbeat) -> None:
        order.append("stop")
        stop(self)

    def release_spy(self: Leases, lease: Any) -> bool:
        order.append("release")
        return release(self, lease)

    monkeypatch.setattr(Heartbeat, "stop", stop_spy)
    monkeypatch.setattr(Leases, "release", release_spy)
    with Store.open() as store:
        poll.run_poll(settings, store)
    assert order == ["stop", "release"]


# --- what a cycle persists (review round 1) --------------------------------------------------


def two_host_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Cli:
    return Cli(capsys, write_config(tmp_path / "c2.yaml", [GH, "gitlab.com"]))


def put_meta(key: str, doc: object) -> None:
    with Store.open() as store:
        store.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
            (key, json.dumps(doc), store.now()),
        )


def test_a_paused_host_is_not_asked_keeps_its_pause_and_counts_as_a_failed_cycle(
    fake_tools: Toolbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rw2 = two_host_cli(tmp_path, capsys)
    world = ff.world(
        {GH: ff.host(), "gitlab.com": ff.host("gitlab", id="11")}, [ff.snapshot(GL_PR)]
    )
    install(fake_tools, world)
    until = time.time() + 5000.0
    put_meta("host_pause", {GH: until, "gone.example": until, "stale.example": time.time() - 5})
    report = poll_json(rw2)
    # the paused host was not asked, the message says why, and the other host ran
    assert [(e["host"], e["code"], e["message"]) for e in report["errors"]] == [
        (GH, "rate_limited", "paused after a rate limit; the pause has not ended")
    ]
    assert list(states(rw2)) == [GL_PR]
    # its pause is kept as it was, a host that is no longer configured has none
    assert meta_doc("host_pause") == pytest.approx({GH: until})
    # a paused host is a failed cycle for that host (interface: Repeated failures)
    _, status = rw2.json("status")
    failing = {h["host"]: h["consecutive_failures"] for h in status["last_poll"]["hosts"]}
    assert failing == {GH: 1, "gitlab.com": 0}
    poll_json(rw2)
    assert meta_doc("host_pause") == pytest.approx({GH: until})  # still held on the next cycle
    assert meta_doc("host_pause")[GH] == until
    failed = [r for r in read_log().records if r["event"] == "host_failed"]
    assert [(r["host"], r["code"]) for r in failed] == [(GH, "rate_limited")] * 2


def test_the_pause_a_rate_limit_earns_is_the_stored_retry_after_and_not_more(
    fake_tools: Toolbox, config: Path
) -> None:
    fault = ff.fault(command="whoami", error=ff.error("rate_limited", "slow", retry_after=3600))
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)], faults=[fault]))
    settings = load_config(str(config)).settings
    clocks = poll.Clocks(epoch=lambda: 1_000_000.0)
    with Store.open() as store:
        with pytest.raises(CliError):
            poll.run_poll(settings, store, clocks=clocks)
    assert meta_doc("host_pause") == {GH: 1_003_600.0}


def test_a_host_the_deadline_never_reached_keeps_its_failure_count(
    fake_tools: Toolbox, config: Path
) -> None:
    install(fake_tools, ff.world(prs=[ff.snapshot(GH_PR)]))
    settings = load_config(str(config)).settings
    with Store.open() as store:
        store.conn.execute(
            "INSERT INTO hosts (host, consecutive_failures, updated_at) VALUES (?, 2, ?)",
            (GH, store.now()),
        )
        ticks = iter(range(0, 10**6, 1000))
        clocks = poll.Clocks(monotonic=lambda: float(next(ticks)))
        report, _ = poll.run_poll(settings, store, clocks=clocks)
        assert report["deadline_hit"] is True
        assert pollstate.consecutive_failures(store.conn) == {GH: 2}
