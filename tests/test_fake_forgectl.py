"""Behavior of the fake forgectl: argv grammar, commands, errors, partial results, faults.

Each test runs the fake through the real gateway (a real subprocess). Every successful or error
document is also validated against the pinned schemas.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from review_watch.gateway import Result
from tests import fakes_forgectl as ff
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid

GH = "github.com"
GL = "gitlab.com"
PR7 = "github.com/acme/widgets#7"


def run(*args: str) -> Result:
    return gateway.forgectl(["forgectl"], list(args))


def doc(result: Result) -> Any:
    return json.loads(result.stdout)


def prs_of(result: Result) -> list[str]:
    return [i["pr"] for i in doc(result)["items"]]


@pytest.fixture
def two_hosts(fake_tools: Toolbox) -> FakeTool:
    hosts = {
        GH: ff.host("github", rate_limit={"remaining": 100, "reset_at": "2026-10-02T10:00:00Z"}),
        GL: ff.host("gitlab", login="reviewer", id="11"),
    }
    prs = [
        ff.snapshot("github.com/acme/widgets#7", updated_at="2026-10-02T08:00:00Z"),
        ff.snapshot("github.com/acme/widgets#9", updated_at="2026-10-02T08:00:00Z"),
        ff.snapshot("github.com/acme/old#1", updated_at="2026-09-01T08:00:00Z"),
        ff.snapshot("github.com/acme/widgets#8", draft=True, updated_at="2026-10-02T09:00:00Z"),
        ff.snapshot("github.com/acme/widgets#10", state="merged", updated_at=ff.T1),
        ff.snapshot(
            "github.com/acme/widgets#11",
            requested=[("someone", "outstanding")],
            updated_at=ff.T1,
        ),  # fmt: skip
        ff.snapshot(
            "github.com/acme/widgets#12", requested=[("reviewer", "reviewed")], updated_at=ff.T1
        ),
        ff.snapshot(
            "gitlab.com/grp/sub/proj#3", requested=[("reviewer", "reviewed")], updated_at=ff.T1
        ),
        ff.snapshot("gitlab.com/grp/sub/proj#4", author="reviewer", requested=[], updated_at=ff.T0),
    ]
    return ff.install(fake_tools, ff.world(hosts, prs, now="2026-10-02T12:00:00Z"))


# --- version, grammar -------------------------------------------------------------------


def test_version(two_hosts: FakeTool) -> None:
    result = run("--version")
    assert (result.returncode, result.stdout, result.stderr) == (0, f"forgectl {ff.VERSION}\n", "")


@pytest.mark.parametrize(
    "args",
    [
        ("--json", "show"),  # no pr
        ("--json", "show", PR7, "extra"),
        ("--json", "bogus"),
        ("--json",),
        ("--json", "--js", "whoami"),  # no abbreviations
        ("--json", "--json", "whoami"),
        ("--json", "whoami", "--json"),  # given before and after the command
        ("--json", "--verbose", "--quiet", "whoami"),
        ("--json", "--timeout", "5", "whoami", "--timeout", "6"),
        ("--json", "--timeout", "abc", "whoami"),
        ("--json", "whoami", "--bogus"),
        ("--json", "whoami", "--host"),  # missing value
        ("--json", "prs"),  # no --repo/--author/--review-requested-from
        ("--json", "prs", "--repo", "github.com/a/b", "--host", GH, "--author", "me"),
        ("--json", "prs", "--author", "me", "--limit", "0"),
        ("--json", "prs", "--author", "me", "--limit", "1001"),
        ("--json", "prs", "--author", "me", "--state", "nope"),
        ("--json", "prs", "--author", "ME"),
        ("--json", "prs", "--author", "me", "--draft", "--no-draft"),
        ("--json", "prs", "--author", "me", "--updated-since", "2026-10-01T00:00:00"),
        ("--json", "--yes", "whoami"),  # write-only flags are not global
    ],
)
def test_usage_errors_exit_2_with_the_envelope(two_hosts: FakeTool, args: Sequence[str]) -> None:
    result = run(*args)
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "usage"
    assert_valid(doc(result), "forgectl", "cli/error")
    assert result.stderr.startswith("forgectl: error: usage: ")
    assert result.stderr.count("\n") == 1


def test_a_usage_error_without_json_prints_no_envelope(two_hosts: FakeTool) -> None:
    result = run("show")
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("forgectl: error: usage:")


def test_global_flags_are_accepted_before_and_after_the_command(two_hosts: FakeTool) -> None:
    a = run("--json", "--timeout", "30s", "whoami")
    b = run("whoami", "--json", "--timeout=30s")
    assert a.returncode == b.returncode == 0
    assert a.stdout == b.stdout


def test_a_missing_config_file_is_config_invalid(two_hosts: FakeTool, tmp_path: Path) -> None:
    result = run("--json", "--config", str(tmp_path / "none.toml"), "whoami")
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "config_invalid"
    assert_valid(doc(result), "forgectl", "cli/error")


def test_an_unmodeled_command_is_loud_and_not_a_forgectl_exit_code(two_hosts: FakeTool) -> None:
    result = run("--json", "merge", PR7)
    assert result.returncode == 99
    assert "not modeled" in result.stderr


# --- PR references ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref",
    [
        PR7,
        "GitHub.com/Acme/Widgets#7",
        "https://github.com/acme/widgets/pull/7",
        "https://github.com/acme/widgets/pull/7/files",
        "https://github.com/acme/widgets/pull/7.diff",
        "https://github.com/acme/widgets/pull/7/?a=b#frag",
        "https://www.github.com:443/acme/widgets/pull/7",
    ],
)
def test_pr_forms_normalize_to_the_canonical_pr(two_hosts: FakeTool, ref: str) -> None:
    result = run("--json", "show", ref)
    assert result.returncode == 0, result.stderr
    assert doc(result)["pr"] == PR7


def test_gitlab_url_forms(two_hosts: FakeTool) -> None:
    for ref in (
        "https://gitlab.com/grp/sub/proj/-/merge_requests/3",
        "https://gitlab.com/grp/sub/proj/merge_requests/3/diffs",
        "gitlab.com/grp/sub/proj#3",
    ):
        assert doc(run("--json", "show", ref))["pr"] == "gitlab.com/grp/sub/proj#3"


@pytest.mark.parametrize(
    "ref",
    [
        "github.com/acme/widgets#0",
        "github.com/acme/widgets#07",
        "github.com/acme/widgets#12345678901",
        "github.com/acme/widgets#7abc",
        "github.com/acme/widgets",
        "github.com/acme/../widgets#7",
        "github.com/-acme/widgets#7",
        "http://github.com/acme/widgets/pull/7",
        "https://user@github.com/acme/widgets/pull/7",
        "https://github.com/acme/widgets/pull/7%2f",
        "https://github.com/acme/widgets/pull/7\\x",
        "https://github.com/acme/widgets/pull/٧",
        "https://github.com/acme/widgets/issues/7",
        " github.com/acme/widgets#7",
        "github.com/acme/widgets#7\n",
        "",
    ],
)
def test_malformed_pr_references_are_invalid_pr(two_hosts: FakeTool, ref: str) -> None:
    result = run("--json", "show", ref)
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "invalid_pr"
    assert_valid(doc(result), "forgectl", "cli/error")


def test_a_url_of_the_wrong_backend_is_invalid_pr(two_hosts: FakeTool) -> None:
    result = run("--json", "show", "https://github.com/acme/widgets/-/merge_requests/7")
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "invalid_pr"


def test_an_unknown_host_is_refused_with_exit_20(two_hosts: FakeTool) -> None:
    result = run("--json", "show", "evil.example/acme/widgets#7")
    assert result.returncode == 20
    error = doc(result)["error"]
    assert (error["code"], error["reason"]) == ("refused", "unknown_host")
    assert_valid(doc(result), "forgectl", "cli/error")
    assert "refused (unknown_host)" in result.stderr


def test_a_pr_that_does_not_exist_is_not_found(two_hosts: FakeTool) -> None:
    result = run("--json", "show", "github.com/acme/widgets#999")
    assert result.returncode == 10
    assert doc(result)["error"]["code"] == "not_found"
    assert_valid(doc(result), "forgectl", "cli/error")


# --- show, snapshot, files ----------------------------------------------------------------


def test_show_is_the_snapshot_without_the_snapshot_only_parts(two_hosts: FakeTool) -> None:
    shown = doc(run("--json", "show", PR7))
    snap = doc(run("--json", "snapshot", PR7))
    assert_valid(shown, "forgectl", "cli/show")
    assert_valid(snap, "forgectl", "cli/snapshot")
    assert "threads" not in shown
    assert "pushed_at" not in shown["head"]
    assert "pushed_at" in snap["head"]
    assert {k: v for k, v in snap.items() if k in shown and k != "head"} == {
        k: v for k, v in shown.items() if k != "head"
    }


def test_snapshot_no_bodies_removes_review_and_comment_bodies_only(
    fake_tools: Toolbox,
) -> None:
    author = {"login": "bob", "id": "u-bob", "is_bot": False}
    comment = {
        "id": "gh:ic:abc", "author": author, "body": "hi", "created_at": ff.T0,
        "updated_at": ff.T0, "minimized": False, "reply_to": None, "review_id": None,
    }  # fmt: skip
    thread = {
        "id": "gh:ic:abc", "resolvable": False, "resolved": False, "outdated": False,
        "path": None, "line": None, "side": None, "start_line": None, "commit_sha": None,
        "comments": [comment],
    }  # fmt: skip
    review = {
        "id": "gh:r:r1", "author": author, "state": "commented", "commit_sha": ff.SHA,
        "submitted_at": ff.T0, "body": "note", "minimized": True,
    }  # fmt: skip
    pr = ff.snapshot(PR7, threads=[thread], reviews=[review])
    ff.install(fake_tools, ff.world(prs=[pr]))
    full = doc(run("--json", "snapshot", PR7))
    bare = doc(run("--json", "snapshot", "--no-bodies", PR7))
    assert full["reviews"][0]["body"] == "note"
    assert "body" not in bare["reviews"][0]
    assert bare["reviews"][0]["minimized"] is True  # 0.57: kept by --no-bodies
    assert "body" not in bare["threads"][0]["comments"][0]
    assert bare["body"] == full["body"]  # the PR's own body stays
    assert_valid(full, "forgectl", "cli/snapshot")
    assert_valid(bare, "forgectl", "cli/snapshot")


def test_files_default_and_scripted(fake_tools: Toolbox) -> None:
    pr = ff.snapshot(PR7)
    ff.install(
        fake_tools, ff.world(prs=[pr], files={PR7: ff.files_doc(PR7, paths=["a.py", "b.py"])})
    )
    got = doc(run("--json", "files", PR7))
    assert [f["path"] for f in got["files"]] == ["a.py", "b.py"]
    assert_valid(got, "forgectl", "cli/files")


def test_files_default_is_empty_and_valid(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world(prs=[ff.snapshot(PR7)]))
    got = doc(run("--json", "files", PR7))
    assert got["files"] == [] and got["head_sha"] == ff.SHA
    assert_valid(got, "forgectl", "cli/files")


def test_human_output_is_key_value_lines(two_hosts: FakeTool) -> None:
    result = run("whoami")
    assert result.returncode == 0
    assert result.stdout.startswith("hosts: [")
    assert result.stdout.splitlines()[1].startswith("errors: ")


# --- whoami ---------------------------------------------------------------------------------


def test_whoami_lists_every_host_sorted_and_validates(two_hosts: FakeTool) -> None:
    got = doc(run("--json", "whoami"))
    assert [h["host"] for h in got["hosts"]] == [GH, GL]
    assert got["errors"] == []
    assert_valid(got, "forgectl", "cli/whoami")


def test_whoami_host_filter_and_unknown_host(two_hosts: FakeTool) -> None:
    assert [h["host"] for h in doc(run("--json", "whoami", "--host", GL))["hosts"]] == [GL]
    result = run("--json", "whoami", "--host", "evil.example")
    assert result.returncode == 20


def test_whoami_failure_is_partial_results_even_for_one_host(fake_tools: Toolbox) -> None:
    bad = ff.host(error=ff.error("auth_required", "bad token"), token_source="token_env")
    ff.install(fake_tools, ff.world({GH: bad}))
    result = run("--json", "whoami", "--host", GH)
    assert result.returncode == 12
    got = doc(result)
    assert got["errors"] == [{"host": GH, "code": "auth_required", "message": "bad token"}]
    assert got["hosts"][0]["login"] is None
    assert_valid(got, "forgectl", "cli/whoami")
    assert "partial_results" in result.stderr


def test_whoami_warns_on_a_me_mismatch_and_exits_0(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world({GH: ff.host(me="other", me_matches_login=False)}))
    result = run("--json", "whoami")
    assert result.returncode == 0
    assert result.stderr.startswith(f"forgectl: warning: {GH}: me is other but the authenticated")
    assert doc(result)["hosts"][0]["me_matches_login"] is False


# --- prs ----------------------------------------------------------------------------------


def test_prs_review_requested_from_me_github_lists_outstanding_only(two_hosts: FakeTool) -> None:
    result = run("--json", "prs", "--host", GH, "--review-requested-from", "me")
    assert result.returncode == 0
    # #8 is a draft (still listed), #10 is merged (state default open), #11 names someone
    # else, #12 is a finished request (GitHub clears those)
    assert prs_of(result) == [
        "github.com/acme/widgets#8",
        "github.com/acme/widgets#7",
        "github.com/acme/widgets#9",
        "github.com/acme/old#1",
    ]
    assert_valid(doc(result), "forgectl", "cli/prs")


def test_prs_gitlab_also_lists_finished_requests(two_hosts: FakeTool) -> None:
    result = run("--json", "prs", "--host", GL, "--review-requested-from", "me")
    assert prs_of(result) == ["gitlab.com/grp/sub/proj#3"]


def test_prs_order_is_updated_desc_then_pr_and_limit_sets_complete(two_hosts: FakeTool) -> None:
    result = run("--json", "prs", "--host", GH, "--review-requested-from", "me")
    ids = prs_of(result)
    assert ids[0] == "github.com/acme/widgets#8"  # newest
    assert ids[1:3] == ["github.com/acme/widgets#7", "github.com/acme/widgets#9"]  # tie: pr asc
    assert doc(result)["complete"] is True
    cut = run("--json", "prs", "--host", GH, "--review-requested-from", "me", "--limit", "2")
    assert len(prs_of(cut)) == 2
    assert doc(cut)["complete"] is False
    assert_valid(doc(cut), "forgectl", "cli/prs")


def test_prs_filters(two_hosts: FakeTool) -> None:
    base = ("--json", "prs", "--host", GH, "--review-requested-from", "me")
    assert "github.com/acme/widgets#8" not in prs_of(run(*base, "--no-draft"))
    assert prs_of(run(*base, "--draft")) == ["github.com/acme/widgets#8"]
    assert "github.com/acme/old#1" in prs_of(run(*base))
    assert "github.com/acme/old#1" not in prs_of(run(*base, "--updated-since", "7d"))
    assert "github.com/acme/old#1" not in prs_of(
        run(*base, "--updated-since", "2026-10-01T00:00:00+00:00")
    )
    merged = run("--json", "prs", "--host", GH, "--author", "alice", "--state", "merged")
    assert prs_of(merged) == ["github.com/acme/widgets#10"]
    assert (
        len(prs_of(run("--json", "prs", "--host", GH, "--author", "alice", "--state", "all"))) > 6
    )


def test_prs_author_me_and_repo(two_hosts: FakeTool) -> None:
    mine = run("--json", "prs", "--author", "me")
    assert prs_of(mine) == ["gitlab.com/grp/sub/proj#4"]
    repo = run("--json", "prs", "--repo", "github.com/acme/old", "--author", "alice")
    assert prs_of(repo) == ["github.com/acme/old#1"]
    assert doc(repo)["hosts_queried"] == [GH]


def test_prs_without_host_asks_every_in_scope_host_and_reports_the_lowest_rate_limit(
    two_hosts: FakeTool,
) -> None:
    result = run("--json", "prs", "--review-requested-from", "me")
    got = doc(result)
    assert got["hosts_queried"] == [GH, GL]
    assert got["rate_limit"] == {
        "host": GH, "remaining": 100, "reset_at": "2026-10-02T10:00:00Z"
    }  # fmt: skip
    assert_valid(got, "forgectl", "cli/prs")


def test_prs_out_of_scope_host_is_skipped_and_none_in_scope_is_empty(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world({GH: ff.host(in_scope=False)}))
    got = doc(run("--json", "prs", "--author", "me"))
    assert got == {
        "items": [], "complete": True, "errors": [], "hosts_queried": [],
        "rate_limit": {"host": None, "remaining": None, "reset_at": None},
    }  # fmt: skip
    assert_valid(got, "forgectl", "cli/prs")
    named = run("--json", "prs", "--host", GH, "--author", "me")
    assert doc(named)["hosts_queried"] == [GH]


def test_prs_one_host_failing_among_two_is_partial_results(fake_tools: Toolbox) -> None:
    hosts = {GH: ff.host(), GL: ff.host("gitlab", error=ff.error("rate_limited", "slow down"))}
    ff.install(fake_tools, ff.world(hosts, [ff.snapshot(PR7)]))
    result = run("--json", "prs", "--review-requested-from", "me")
    assert result.returncode == 12
    got = doc(result)
    assert prs_of(result) == [PR7]
    assert got["complete"] is False
    assert got["errors"] == [{"host": GL, "code": "rate_limited", "message": "slow down"}]
    assert_valid(got, "forgectl", "cli/prs")
    assert "partial_results" in result.stderr


def test_prs_all_hosts_failing_is_partial_results_with_no_items(fake_tools: Toolbox) -> None:
    err = ff.error("network_error")
    hosts = {GH: ff.host(error=err), GL: ff.host("gitlab", error=err)}
    ff.install(fake_tools, ff.world(hosts))
    result = run("--json", "prs", "--review-requested-from", "me")
    assert result.returncode == 12
    assert doc(result)["items"] == [] and len(doc(result)["errors"]) == 2


def test_prs_a_single_target_failure_uses_the_ordinary_envelope(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world({GH: ff.host(error=ff.error("auth_required", "no token"))}))
    result = run("--json", "prs", "--host", GH, "--author", "me")
    assert result.returncode == 12
    assert doc(result)["error"]["code"] == "auth_required"
    assert "items" not in doc(result)
    assert_valid(doc(result), "forgectl", "cli/error")


def test_prs_a_host_that_cut_its_list_is_incomplete(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world({GH: ff.host(complete=False)}, [ff.snapshot(PR7)]))
    assert (
        doc(run("--json", "prs", "--host", GH, "--review-requested-from", "me"))["complete"]
        is False
    )


def test_prs_query_is_not_modeled(two_hosts: FakeTool) -> None:
    result = run("--json", "prs", "--author", "me", "--query", "draft")
    assert result.returncode == 99


# --- faults -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "exit_code"),
    [("rate_limited", 12), ("upstream_error", 12), ("not_found", 10), ("internal", 1),
     ("config_invalid", 2)],
)  # fmt: skip
def test_an_error_fault_prints_the_envelope_with_the_documented_exit(
    fake_tools: Toolbox, code: str, exit_code: int
) -> None:
    fields: dict[str, Any] = {"retry_after": 30} if code == "rate_limited" else {}
    if code == "config_invalid":
        fields["details"] = {"key": "hosts"}
    fault = ff.fault(command="show", error=ff.error(code, "boom", **fields))
    ff.install(fake_tools, ff.world(prs=[ff.snapshot(PR7)], faults=[fault]))
    result = run("--json", "show", PR7)
    assert result.returncode == exit_code
    error = doc(result)["error"]
    assert error["code"] == code and error["message"] == "boom"
    if code == "rate_limited":
        assert error["retry_after"] == 30
    assert_valid(doc(result), "forgectl", "cli/error")
    assert result.stderr == f"forgectl: error: {code}: boom\n"


def test_a_refusal_fault_needs_a_reason_and_prints_it(fake_tools: Toolbox) -> None:
    fault = ff.fault(
        command="show",
        error=ff.error("refused", "no", reason="not_open", details={"state": "closed"}),
    )
    ff.install(fake_tools, ff.world(prs=[ff.snapshot(PR7)], faults=[fault]))
    result = run("--json", "show", PR7)
    assert result.returncode == 20
    assert doc(result)["error"]["reason"] == "not_open"
    assert_valid(doc(result), "forgectl", "cli/error")


def test_a_fault_can_target_one_pr_and_one_call_number(fake_tools: Toolbox) -> None:
    other = "github.com/acme/widgets#8"
    fault = ff.fault(command="show", pr=PR7, nth=[1, 3], error=ff.error("upstream_error"))
    ff.install(fake_tools, ff.world(prs=[ff.snapshot(PR7), ff.snapshot(other)], faults=[fault]))
    codes = [run("--json", "show", PR7).returncode for _ in range(4)]
    assert codes == [12, 0, 12, 0]
    assert run("--json", "show", other).returncode == 0


def test_a_raw_fault_is_delivered_verbatim_for_contract_mismatch_tests(
    fake_tools: Toolbox,
) -> None:
    raw = {"stdout": "{not json", "stderr": "boom\n", "exit": 0}
    ff.install(fake_tools, ff.world(faults=[ff.fault(command="whoami", raw=raw)]))
    result = run("--json", "whoami")
    assert (result.stdout, result.stderr, result.returncode) == ("{not json", "boom\n", 0)


def test_output_is_deterministic(two_hosts: FakeTool) -> None:
    outs = {run("--json", "prs", "--review-requested-from", "me").stdout for _ in range(3)}
    assert len(outs) == 1


def test_calls_record_the_command_pr_and_host(two_hosts: FakeTool) -> None:
    run("--json", "show", "https://github.com/acme/widgets/pull/7")
    run("--json", "whoami", "--host", GL)
    first, second = two_hosts.calls
    assert first.extra["command"] == "show" and first.extra["pr"] == PR7
    assert second.extra["host"] == GL


# --- --version honors faults ----------------------------------------------------------------


def test_version_honors_an_error_fault(fake_tools: Toolbox) -> None:
    fault = ff.fault(command="--version", error=ff.error("internal", "boom"))
    ff.install(fake_tools, ff.world(faults=[fault]))
    result = run("--version")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "forgectl: error: internal: boom\n"


def test_version_honors_a_raw_fault(fake_tools: Toolbox) -> None:
    raw = {"stdout": "forgectl banana\n", "stderr": "", "exit": 0}
    ff.install(fake_tools, ff.world(faults=[ff.fault(command="--version", raw=raw)]))
    assert run("--version").stdout == "forgectl banana\n"


def test_version_honors_a_sleep_fault(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world(faults=[ff.fault(command="--version", sleep=0.5)]))
    started = time.monotonic()
    result = run("--version")
    assert result.stdout == f"forgectl {ff.VERSION}\n"
    assert 0.4 <= time.monotonic() - started < 20


def test_version_honors_a_hang_fault_and_nth(fake_tools: Toolbox) -> None:
    scenario = ff.world(faults=[ff.fault(command="--version", nth=2, hang=True)])
    scenario["max_hang_seconds"] = 0.3
    ff.install(fake_tools, scenario)
    assert run("--version").returncode == 0
    assert run("--version").returncode == 124


# --- harness errors are never forgectl exit codes -------------------------------------------


def _write_raw_scenario(tool: FakeTool, text: str) -> None:
    (tool.state_dir / "scenario.json").write_text(text, encoding="utf-8")


def _bad_fault(**fields: Any) -> dict[str, Any]:
    return {"hosts": {GH: ff.host()}, "faults": [{"when": {"command": "whoami"}, **fields}]}


@pytest.mark.parametrize(
    "scenario",
    [
        [],
        "text",
        {"hosts": []},
        {"hosts": {GH: {"login": "x"}}},  # no backend
        {"hosts": {GH: {"backend": "bitbucket"}}},
        {"hosts": {GH: ff.host()}, "faults": {}},
        _bad_fault(error={"code": "no_such_code"}),
        _bad_fault(error={"message": "no code"}),
        _bad_fault(error={"code": "refused", "message": "no reason"}),
        _bad_fault(sleep="fast"),
        _bad_fault(sleep=True),
        _bad_fault(raw="text"),
        {"hosts": {GH: ff.host()}, "faults": [{"when": {"nth": "1", "command": "whoami"}}]},
        {"hosts": {GH: ff.host()}, "faults": [{"when": {"nth": [1, "2"]}}]},
        {"hosts": {GH: ff.host()}, "faults": [{"when": {"nth": []}}]},
        {"hosts": {GH: ff.host()}, "faults": [{"when": {"nth": True}}]},
        {"hosts": {GH: ff.host()}, "faults": [{"when": {"colour": "red"}}]},
        {"hosts": {GH: ff.host()}, "max_hang_seconds": "soon"},
    ],
)
def test_a_bad_scenario_is_a_harness_error_with_exit_99(fake_tools: Toolbox, scenario: Any) -> None:
    tool = ff.install(fake_tools, ff.world())
    _write_raw_scenario(tool, json.dumps(scenario))
    result = run("--json", "whoami")
    assert result.returncode == 99
    assert result.stdout == ""
    assert result.stderr.startswith("fake forgectl: harness error: ")


def test_an_unparseable_scenario_file_is_a_harness_error(fake_tools: Toolbox) -> None:
    tool = ff.install(fake_tools, ff.world())
    _write_raw_scenario(tool, "{not json")
    result = run("--json", "whoami")
    assert result.returncode == 99
    assert result.stderr.startswith("fake forgectl: harness error: ")


def test_a_valid_scenario_with_every_fault_key_is_accepted(fake_tools: Toolbox) -> None:
    faults = [
        ff.fault(command="show", nth=[1, 2], sleep=0, error=ff.error("refused", reason="x")),
        ff.fault(command="whoami", raw={"stdout": "x"}),
    ]
    ff.install(fake_tools, ff.world(faults=faults))
    assert run("--version").returncode == 0


# --- surplus positionals --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "extra"),
    [
        (("--json", "prs", "--author", "me", "extra"), "extra"),
        (("--json", "prs", "--author", "me", "a", "b"), "a b"),
        (("--json", "whoami", "extra"), "extra"),
        (("--json", "show", PR7, "extra"), "extra"),
        (("--json", "snapshot", PR7, "x", "y"), "x y"),
        (("--json", "files", PR7, "extra"), "extra"),
    ],
)
def test_surplus_positionals_are_unrecognized_arguments(
    two_hosts: FakeTool, args: Sequence[str], extra: str
) -> None:
    result = run(*args)
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "usage"
    assert doc(result)["error"]["message"] == f"unrecognized arguments: {extra}"


def test_an_invalid_pr_is_reported_before_surplus_arguments(two_hosts: FakeTool) -> None:
    result = run("--json", "show", "nonsense", "extra")
    assert doc(result)["error"]["code"] == "invalid_pr"


# --- durations and times --------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ("--updated-since", "2026-13-45T00:00:00Z"),
        ("--updated-since", "2026-02-30T00:00:00Z"),
        ("--updated-since", "2026-10-01T25:00:00+00:00"),
        ("--updated-since", "0"),
        ("--updated-since", "0s"),
        ("--updated-since", "0.0d"),
        ("--updated-since", "36501d"),
        ("--updated-since", "99999999999999999999d"),
        ("--timeout", "0"),
        ("--timeout", "0ms"),
        ("--timeout", "36501d"),
    ],
)
def test_impossible_times_and_non_positive_or_huge_durations_are_usage_errors(
    two_hosts: FakeTool, args: tuple[str, str]
) -> None:
    result = run("--json", "prs", "--host", GH, "--author", "me", *args)
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "usage"
    assert "Traceback" not in result.stderr
    assert_valid(doc(result), "forgectl", "cli/error")


@pytest.mark.parametrize("value", ["36500d", "0.5", "1ms", "2026-10-01T00:00:00.5Z"])
def test_the_edge_of_the_allowed_durations_and_times_is_accepted(
    two_hosts: FakeTool, value: str
) -> None:
    base = ("--json", "prs", "--host", GH, "--author", "me")
    assert run(*base, "--updated-since", value).returncode == 0
    if "T" not in value:
        assert run("--json", "--timeout", value, "whoami").returncode == 0


# --- unmodeled commands accept their real flags ---------------------------------------------

_SHA40 = "a" * 40


@pytest.mark.parametrize(
    "args",
    [
        ("merge", PR7, "--yes", "--dry-run", "--actor", "human:me", "--decision-id", "a",
         "--decision-id", "b", "--expected-head", _SHA40, "--expected-base", "main",
         "--method", "squash", "--override-escalation", "--auto", "--override-blocks"),
        ("review", PR7, "--file", "-", "--allow-self", "--dedupe-key", "k", "--yes"),
        ("comment", PR7, "--body-file", "-", "--dedupe-key", "k", "--dry-run"),
        ("reply", PR7, "--to", "gh:ic:x", "--body-file", "-", "--actor", "auto:rw"),
        ("resolve", PR7, "--thread", "gh:rt:x", "--yes"),
        ("unresolve", PR7, "--thread", "gh:rt:x"),
        ("approve", PR7, "--expected-head", _SHA40, "--allow-self", "--body-file", "f"),
        ("snapshots", PR7, "--bulk-only", "--lookup"),
        ("snapshots", "-"),
        ("comments", PR7), ("reviews", PR7), ("ci", PR7),
        ("access", "github.com/acme/widgets", "bob"),
        ("poll",),
        ("browse", "--focus", PR7, "--interval", "0", "--result-file", "out"),
        ("export", "--since", "1d"),
    ],
)  # fmt: skip
def test_an_unmodeled_command_with_its_real_flags_exits_99_not_2(
    two_hosts: FakeTool, args: tuple[str, ...]
) -> None:
    result = run("--json", *args)
    assert result.returncode == 99, result.stderr
    assert "not modeled" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "args",
    [("--help",), ("-h",), ("show", "--help"), ("prs", "-h"), ("--json", "merge", PR7, "--help")],
)
def test_help_is_unmodeled_real_forgectl_prints_help_and_exits_0(
    two_hosts: FakeTool, args: tuple[str, ...]
) -> None:
    result = run(*args)
    assert result.returncode == 99
    assert "not modeled" in result.stderr and "--help" in result.stderr


def test_write_flags_are_still_wrong_before_the_command_and_not_repeatable(
    two_hosts: FakeTool,
) -> None:
    assert run("--yes", "merge", PR7).returncode == 2
    assert run("merge", PR7, "--actor", "a", "--actor", "b").returncode == 2
    assert run("merge", PR7, "--yes", "--yes").returncode == 2
    assert run("whoami", "--yes").returncode == 2  # a write flag of another command


# --- order of checks: PR grammar before the config ------------------------------------------


def test_an_invalid_pr_is_reported_before_a_missing_config(
    two_hosts: FakeTool, tmp_path: Path
) -> None:
    result = run("--json", "--config", str(tmp_path / "none.toml"), "show", "nonsense")
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "invalid_pr"


def test_config_invalid_names_the_absolute_path_of_the_config_file(
    two_hosts: FakeTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = run("--json", "--config", "rel/none.toml", "show", PR7)
    error = doc(result)["error"]
    assert error["code"] == "config_invalid"
    assert error["details"] == {"key": str(tmp_path / "rel" / "none.toml")}
    assert_valid(doc(result), "forgectl", "cli/error")


# --- prs logins follow the declared host's grammar -------------------------------------------


@pytest.mark.parametrize(
    ("args", "bad"),
    [
        (("--host", GH, "--author", "a.b"), "github"),
        (("--host", GH, "--review-requested-from", "a.b"), "github"),
        (("--repo", "github.com/acme/widgets", "--author", "a.b"), "github"),
        (("--host", GL, "--author", "a[bot]"), "gitlab"),
        (("--host", GL, "--review-requested-from", "a[bot]"), "gitlab"),
    ],
)
def test_a_login_invalid_for_the_hosts_backend_is_a_usage_error(
    two_hosts: FakeTool, args: tuple[str, ...], bad: str
) -> None:
    result = run("--json", "prs", *args)
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "usage"
    assert f"not a valid {bad} login" in doc(result)["error"]["message"]


def test_a_login_valid_for_the_hosts_backend_or_me_is_accepted(two_hosts: FakeTool) -> None:
    assert run("--json", "prs", "--host", GL, "--author", "a.b").returncode == 0
    assert run("--json", "prs", "--host", GH, "--author", "a[bot]").returncode == 0
    assert run("--json", "prs", "--host", GH, "--author", "me").returncode == 0


def test_without_a_repo_or_host_every_candidate_host_checks_the_login(
    fake_tools: Toolbox, two_hosts: FakeTool
) -> None:
    # real fanout.run_prs checks each declared candidate host: a login valid on only one
    # backend is a usage error before any call, even though the other host would take it
    for bad in ("a.b", "a[bot]"):
        result = run("--json", "prs", "--author", bad)
        assert result.returncode == 2
        assert doc(result)["error"]["code"] == "usage"
    assert run("--json", "prs", "--author", "alice").returncode == 0
    assert run("--json", "prs", "--review-requested-from", "me").returncode == 0


def test_a_github_only_world_checks_the_login_without_a_host_flag(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world({GH: ff.host("github")}))
    result = run("--json", "prs", "--author", "a.b")
    assert result.returncode == 2
    assert doc(result)["error"]["code"] == "usage"
    assert "not a valid github login" in doc(result)["error"]["message"]


def test_an_out_of_scope_host_does_not_check_the_login(fake_tools: Toolbox) -> None:
    hosts = {GH: ff.host("github", in_scope=False), GL: ff.host("gitlab")}
    ff.install(fake_tools, ff.world(hosts))
    assert run("--json", "prs", "--author", "a.b").returncode == 0


def test_an_unknown_host_is_refused_before_the_login_is_checked(two_hosts: FakeTool) -> None:
    result = run("--json", "prs", "--host", "evil.example", "--author", "a.b")
    assert result.returncode == 20


def test_two_repositories_never_share_a_pr_id() -> None:
    """A real forgectl pr_id is host-global; the fake must not give the same number in two
    repositories the same one."""
    a = ff.snapshot("github.com/acme/widgets#7")["pr_id"]
    b = ff.snapshot("github.com/acme/gadgets#7")["pr_id"]
    assert a != b
    assert a == ff.snapshot("github.com/acme/widgets#7")["pr_id"]  # stable for one PR


def test_compare_lowercases_the_shas_like_the_real_tool(two_hosts: FakeTool) -> None:
    low_a, low_b = "a" * 40, "b" * 40
    two_hosts.set_scenario(
        {**json.loads((two_hosts.state_dir / "scenario.json").read_text()),
         "compares": [{"from": low_a, "to": low_b, "status": "ahead"}]}
    )  # fmt: skip
    got = run("--json", "compare", "--no-diff", PR7, "--from", low_a.upper(), "--to", low_b.upper())
    assert got.returncode == 0, got.stderr
    answer = doc(got)
    assert (answer["from_sha"], answer["to_sha"], answer["status"]) == (low_a, low_b, "ahead")
