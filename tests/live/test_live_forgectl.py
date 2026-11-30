"""The real forgectl contract that review-watch relies on (issue comments of PR #11, #79, #86, #92).

Read-only against the sandbox, plus PRs the test opens itself and closes in a finalizer. Nothing
here uses a model. Each test names the comment it answers.
"""

from __future__ import annotations

import json
import os
import signal
from datetime import datetime
from typing import Any

import pytest

from review_watch.sanitize import is_valid_id
from tests.live.forge import SandboxPr
from tests.live.util import eventually
from tests.live.world import LiveWorld, parse_json
from tests.pinned_schemas import assert_valid

pytestmark = pytest.mark.live


def prs_doc(world: LiveWorld) -> dict[str, Any]:
    assert world.sandbox is not None
    out = world.tool(
        "forgectl", "prs", "--host", world.sandbox.host, "--review-requested-from", "me", "--json"
    )
    assert out.code == 0, out.describe()
    doc: dict[str, Any] = parse_json(out)
    return doc


def listed(world: LiveWorld, pr: SandboxPr) -> dict[str, Any] | None:
    for item in prs_doc(world)["items"]:
        if item["pr"] == pr.ref:
            return item  # type: ignore[no-any-return]
    return None


def stub_backend(world: LiveWorld) -> dict[str, str]:
    """Environment that points forgectl's gh and glab at a stub that only sleeps."""
    bindir = world.work / "stubbin"
    bindir.mkdir(exist_ok=True)
    for name in ("gh", "glab"):
        stub = bindir / name
        stub.write_text("#!/bin/sh\nexec /bin/sleep 120\n", encoding="utf-8")
        stub.chmod(0o755)
    return {"FORGECTL_GH_BIN": str(bindir / "gh"), "FORGECTL_GLAB_BIN": str(bindir / "glab")}


@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_signals_end_a_read_command_as_128_plus_n_with_no_output(
    world: LiveWorld, sig: signal.Signals, code: int
) -> None:
    """PR #11: SIGINT, SIGTERM and SIGHUP end a read as 130, 143, 129, silent on stdout."""
    assert world.sandbox is not None
    world.write_configs()
    child = world.start_tool(
        "forgectl", "prs", "--host", world.sandbox.host, "--review-requested-from", "me", "--json",
        extra_env=stub_backend(world),
    )  # fmt: skip
    import time

    time.sleep(2.0)
    assert child.proc.poll() is None, (
        "forgectl finished before the signal: its backend was not the stub"
    )
    child.signal_child(sig)
    out = child.finish(30)
    assert not out.timed_out
    assert out.code == code, out.describe()
    assert out.out == ""


def test_review_requested_listing_follows_the_request_state(world: LiveWorld) -> None:
    """PR #11: GitHub lists outstanding requests only; GitLab also lists finished ones."""
    assert world.sandbox is not None
    world.write_configs()
    factory = world.factory()
    pr = factory.open_pr()
    item = eventually(lambda: listed(world, pr), f"{pr.ref} listed as review-requested")
    assert item["pr"] == pr.ref
    assert_valid(prs_doc(world), "forgectl", "cli/prs")
    api = world.forge()
    sb = world.sandbox
    if sb.backend == "github":
        api.call(
            "POST",
            f"repos/{sb.repo}/pulls/{pr.number}/reviews",
            {"event": "COMMENT", "body": "live test"},
        )
        eventually(lambda: listed(world, pr) is None, f"{pr.ref} no longer listed after the review")
    else:
        from urllib.parse import quote

        api.call("POST", f"projects/{quote(sb.repo, safe='')}/merge_requests/{pr.number}/approve")
        still = listed(world, pr)
        assert still is not None, "GitLab must keep listing a finished request"
        snap = parse_json(world.tool("forgectl", "snapshot", pr.ref, "--json"))
        states = {r["state"] for r in snap["review_requests"]}
        assert "outstanding" not in states, states


def test_prs_order_is_updated_desc_then_pr_asc(world: LiveWorld) -> None:
    """PR #11: `prs` order is updated_at descending (as instants), then `pr` ascending."""
    assert world.sandbox is not None
    world.write_configs()
    factory = world.factory()
    first, second = factory.open_pr(), factory.open_pr()
    eventually(lambda: listed(world, first) and listed(world, second), "both PRs listed")
    out = world.tool(
        "forgectl", "prs", "--host", world.sandbox.host, "--review-requested-from", "me", "--json"
    )
    items = parse_json(out)["items"]
    keys = [
        (datetime.fromisoformat(i["updated_at"].replace("Z", "+00:00")), i["pr"]) for i in items
    ]
    for (t1, p1), (t2, p2) in zip(keys, keys[1:], strict=False):
        assert t1 > t2 or (t1 == t2 and p1 <= p2), f"order broken between {p1} and {p2}"


def test_no_host_in_scope_gives_empty_listing_and_null_rate_limit(tool_world: LiveWorld) -> None:
    """PR #11: with no host in scope `rate_limit` is all null and `hosts_queried` empty."""
    cfg = tool_world.xdg_config / "forgectl" / "config.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps({"gh_bin": "/nonexistent/gh", "glab_bin": "/nonexistent/glab", "hosts": {}}),
        encoding="utf-8",
    )
    out = tool_world.tool("forgectl", "prs", "--review-requested-from", "me", "--json")
    assert out.code == 0, out.describe()
    doc = parse_json(out)
    assert doc["hosts_queried"] == [] and doc["items"] == [] and doc["complete"] is True
    assert set(doc["rate_limit"].values()) == {None}


def test_whoami_lists_every_host_sorted_and_failures_are_partial_results(world: LiveWorld) -> None:
    """PR #11: whoami lists built-in and declared hosts sorted; a failing host is exit 12 with
    the normal document, also with `--host`; an unknown `--host` is exit 20 `unknown_host`."""
    assert world.sandbox is not None
    sb = world.sandbox
    world.write_configs()
    dead = "rw-live-dead.invalid"
    backend = {} if sb.host in ("github.com", "gitlab.com") else {"backend": sb.backend}
    world.patch_forgectl({"hosts": {
        sb.host: {"token_env": sb.token_env, "me": sb.login, **backend},
        dead: {"backend": "gitlab", "token_env": "RW_LIVE_DEAD_TOKEN"},
    }})  # fmt: skip
    env = {"RW_LIVE_DEAD_TOKEN": "x" * 20}
    out = world.tool("forgectl", "whoami", "--json", "--timeout", "20s", extra_env=env, timeout=180)
    assert out.code == 12, out.describe()
    doc = parse_json(out)
    hosts = [h["host"] for h in doc["hosts"]]
    assert hosts == sorted(hosts) and dead in hosts and sb.host in hosts
    failure = next(e for e in doc["errors"] if e["host"] == dead)
    assert failure["code"] and failure["message"], failure  # the failure entry's own fields
    assert_valid(doc, "forgectl", "cli/whoami")
    mine = next(h for h in doc["hosts"] if h["host"] == sb.host)
    assert mine["login"] == sb.login and mine["token_source"] == "token_env"
    only = world.tool(
        "forgectl",
        "whoami",
        "--host",
        dead,
        "--json",
        "--timeout",
        "20s",
        extra_env=env,
        timeout=180,
    )
    assert only.code == 12 and parse_json(only)["hosts"], only.describe()
    unknown = world.tool("forgectl", "whoami", "--host", "never-declared.example", "--json")
    assert unknown.code == 20, unknown.describe()
    assert parse_json(unknown)["error"]["reason"] == "unknown_host"


def test_missing_config_file_is_config_invalid(tool_world: LiveWorld) -> None:
    """PR #11: a missing `--config` is `config_invalid` (exit 2); `details` is present."""
    missing = tool_world.work / "no-such-config.yaml"
    out = tool_world.tool("forgectl", "--config", str(missing), "whoami", "--json")
    assert out.code == 2, out.describe()
    error = parse_json(out)["error"]
    assert error["code"] == "config_invalid"
    assert "details" in error, "the envelope must say which key is wrong"


def test_usage_edges_and_help(world: LiveWorld) -> None:
    """PR #11: `--timeout 0` and an out-of-range `--updated-since` exit 2; `--help` exits 0."""
    assert world.sandbox is not None
    world.write_configs()
    host = world.sandbox.host
    zero = world.tool(
        "forgectl",
        "prs",
        "--host",
        host,
        "--review-requested-from",
        "me",
        "--timeout",
        "0",
        "--json",
    )
    assert zero.code == 2, zero.describe()
    early = world.tool(
        "forgectl",
        "prs",
        "--host",
        host,
        "--review-requested-from",
        "me",
        "--updated-since",
        "0001-01-01T00:00:00+05:00",
        "--json",
    )
    assert early.code == 2, early.describe()
    assert world.tool("forgectl", "--help").code == 0


def test_closed_stdout_pipe_is_silent(world: LiveWorld) -> None:
    """PR #11: a reader that closes the pipe early causes no traceback."""
    world.write_configs()
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        child = world.runner.start(
            [str(world.settings.tool("forgectl")), "whoami", "--json"],
            env=world.env(), cwd=world.work, stdout_fd=write_end,
        )  # fmt: skip
        out = child.finish(120)
    finally:
        os.close(write_end)
    assert "Traceback" not in out.err, out.describe()


def test_hidden_repos_are_not_listed(world: LiveWorld) -> None:
    """PR #11 (not modeled in the fake): the PR is listed first (a positive control, so an empty
    answer later cannot be an index delay), then with the repo hidden nothing is listed."""
    assert world.sandbox is not None
    world.write_configs()
    pr = world.factory().open_pr()
    eventually(lambda: listed(world, pr), f"{pr.ref} listed before the repo is hidden")
    world.patch_forgectl({"hidden_repos": [world.sandbox.repo_id]})
    doc = prs_doc(world)
    assert doc["items"] == [] and doc["complete"] is True, doc


def test_read_commands_match_the_pinned_schemas_and_ids_are_host_global(world: LiveWorld) -> None:
    """PR #79, #86, #92: `show`, `snapshot` and `files` documents, `pr_id` formats and equality,
    `head.sha` and `base.ref`, and the closed state read after the PR is closed."""
    assert world.sandbox is not None
    world.write_configs()
    factory = world.factory()
    one, two = factory.open_pr(), factory.open_pr()
    docs = {}
    for pr in (one, two):
        show = parse_json(world.tool("forgectl", "show", pr.ref, "--json"))
        snap = parse_json(world.tool("forgectl", "snapshot", pr.ref, "--json"))
        files = parse_json(world.tool("forgectl", "files", pr.ref, "--json"))
        assert_valid(show, "forgectl", "cli/show")
        assert_valid(snap, "forgectl", "cli/snapshot")
        assert_valid(files, "forgectl", "cli/files")
        assert is_valid_id("pr_id", show["pr_id"]), show["pr_id"]
        assert show["pr_id"] == snap["pr_id"]
        assert show["head"]["sha"] == pr.head_sha and show["base"]["ref"] == pr.default_branch
        docs[pr.ref] = show["pr_id"]
    assert docs[one.ref] != docs[two.ref]
    factory.close(one)
    closed = parse_json(world.tool("forgectl", "show", one.ref, "--json"))
    assert closed["state"] == "closed", closed["state"]
    assert closed["pr_id"] == docs[one.ref]
