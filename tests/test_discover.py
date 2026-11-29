"""Host listing, identity and scope (discover.py), against the fake forgectl through the real
gateway. The fake is a real subprocess found on PATH; nothing here touches a real forge."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from review_watch import discover, gateway
from review_watch.config import Settings
from review_watch.errors import CliError
from review_watch.sanitize import LowerContractMismatch
from tests import fakes_forgectl as ff
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid

CMD = ["forgectl"]
GH = "github.com"
GL = "gitlab.com"


def scope(include: Sequence[str] = ("**",), exclude: Sequence[str] = ()) -> discover.Scope:
    return discover.Scope.from_globs(include, exclude)


def install(fake_tools: Toolbox, world: Mapping[str, Any]) -> FakeTool:
    return ff.install(fake_tools, world)


def two_host_world(*prs: Mapping[str, Any], **kw: Any) -> dict[str, Any]:
    hosts = {GH: ff.host(), GL: ff.host("gitlab", id="11", login="reviewer")}
    return ff.world(hosts, prs, **kw)


def gh_pr(n: int = 7, repo: str = "acme/widgets", **kw: Any) -> dict[str, Any]:
    return ff.snapshot(f"github.com/{repo}#{n}", **kw)


def prs_calls(tool: FakeTool) -> list[tuple[str, ...]]:
    return [c.argv[1:] for c in tool.calls if c.argv[1:2] != ("--version",)]


def raw_fault(command: str, doc: Any, exit_code: int = 0, **when: Any) -> dict[str, Any]:
    return ff.fault(command=command, raw={"stdout": json.dumps(doc), "exit": exit_code}, **when)


def good_prs_doc(host: str = GH, items: Sequence[Any] = ()) -> dict[str, Any]:
    return {
        "items": list(items),
        "complete": True,
        "errors": [],
        "hosts_queried": [host],
        "rate_limit": {"host": host, "remaining": None, "reset_at": None},
    }


def list_item(**over: Any) -> dict[str, Any]:
    item = copy.deepcopy(
        json.loads(
            (
                __import__("pathlib").Path(__file__).parent
                / "schemas/forgectl/golden/prs-github-open.json"
            ).read_text()
        )["items"][0]
    )
    item.update(over)
    return item


def identity(host: str = GH) -> discover.Identity:
    return discover.Identity(host=host, backend="github", login="reviewer", account_id="1001")


# --- version ------------------------------------------------------------------------------


def test_check_forgectl_accepts_the_pinned_version(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world())
    assert discover.check_forgectl(CMD) == "0.56.2"


@pytest.mark.parametrize("version", ["0.55.9", "0.56.1", "0.57.0", "1.0.0", "0.9.0"])
def test_check_forgectl_refuses_other_versions_as_too_old(
    fake_tools: Toolbox, version: str
) -> None:
    install(fake_tools, ff.world(version=version))
    with pytest.raises(CliError) as exc:
        discover.check_forgectl(CMD)
    assert exc.value.code == "tool_too_old"
    assert exc.value.details["found"] == version
    assert exc.value.details["tool"] == "forgectl"


def test_check_forgectl_accepts_a_newer_patch(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(version="0.56.40"))
    assert discover.check_forgectl(CMD) == "0.56.40"


def test_check_forgectl_missing_tool(fake_tools: Toolbox) -> None:
    with pytest.raises(CliError) as exc:
        discover.check_forgectl(CMD)
    assert exc.value.code == "tool_missing"


@pytest.mark.parametrize(
    "text", ["", "forgectl\n", "forgectl 0.56\n", "forgectl 0.56.2.1\n", "tool 0.56.2\n",
             "forgectl 0.56.2 extra\n", "forgectl 00.56.2\n", "forgectl 0.56.2\nmore\n"]
)  # fmt: skip
def test_check_forgectl_unparseable_version_is_a_contract_mismatch(
    fake_tools: Toolbox, text: str
) -> None:
    install(
        fake_tools,
        ff.world(faults=[ff.fault(command="--version", raw={"stdout": text, "exit": 0})]),
    )
    with pytest.raises(LowerContractMismatch):
        discover.check_forgectl(CMD)


def test_check_forgectl_nonzero_exit_is_lower_failed(fake_tools: Toolbox) -> None:
    install(
        fake_tools,
        ff.world(faults=[ff.fault(command="--version", raw={"stdout": "", "exit": 3})]),
    )
    with pytest.raises(CliError) as exc:
        discover.check_forgectl(CMD)
    assert exc.value.reason == "lower_failed"


# --- identity -----------------------------------------------------------------------------


def test_whoami_gives_the_account_id_and_login(fake_tools: Toolbox) -> None:
    tool = install(fake_tools, ff.world())
    got = discover.resolve_identity(CMD, GH)
    assert got == discover.Identity(GH, "github", "reviewer", "1001")
    assert prs_calls(tool) == [("whoami", "--host", GH, "--json")] or prs_calls(tool) == [
        ("--json", "whoami", "--host", GH)
    ]


def test_whoami_golden_output_is_what_the_fake_prints(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world())
    result = gateway.forgectl(CMD, ["--json", "whoami", "--host", GH])
    assert_valid(json.loads(result.stdout), "forgectl", "cli/whoami")


def test_me_matches_login_false_skips_the_host_with_config_invalid(fake_tools: Toolbox) -> None:
    tool = install(
        fake_tools,
        ff.world({GH: ff.host(me="someone-else", me_matches_login=False)}),
    )
    got = discover.resolve_identity(CMD, GH)
    assert isinstance(got, discover.HostFailure)
    assert (got.host, got.code, got.key) == (GH, "config_invalid", "forgectl me")
    assert [c.argv for c in tool.calls if "prs" in c.argv] == []


def test_me_differing_from_login_without_the_flag_fails_closed(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world({GH: ff.host(me="someone-else", me_matches_login=True)}))
    got = discover.resolve_identity(CMD, GH)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "config_invalid"


def test_me_differing_from_login_only_by_ascii_case_is_accepted(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world({GH: ff.host(login="Reviewer", me="reviewer")}))
    assert isinstance(discover.resolve_identity(CMD, GH), discover.Identity)


def test_me_differing_by_unicode_case_fold_is_not_accepted(fake_tools: Toolbox) -> None:
    # U+212A KELVIN SIGN folds to "k" with str.lower(); only ASCII folding is allowed
    install(fake_tools, ff.world({GH: ff.host(login="kim", me="Kim")}))
    got = discover.resolve_identity(CMD, GH)
    assert isinstance(got, discover.HostFailure)


def test_a_host_without_an_identity_is_a_failure_not_a_guess(fake_tools: Toolbox) -> None:
    install(
        fake_tools,
        ff.world({GL: ff.host("gitlab", login=None, id=None, me=None, me_matches_login=None)}),
    )
    got = discover.resolve_identity(CMD, GL)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "auth_required"


def test_a_host_error_is_reported_with_its_code(fake_tools: Toolbox) -> None:
    install(
        fake_tools,
        ff.world({GH: ff.host(error=ff.error("auth_required", "bad token ‮ secret"))}),
    )
    got = discover.resolve_identity(CMD, GH)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "auth_required"
    assert "‮" not in got.message
    assert len(got.message) <= 256


def test_unknown_host_is_a_failure_of_that_host(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world())
    got = discover.resolve_identity(CMD, "git.other.example")
    assert isinstance(got, discover.HostFailure)
    assert got.code == "refused"


def whoami_entry(**over: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "host": GH,
        "backend": "github",
        "login": "reviewer",
        "id": "1001",
        "me": "reviewer",
        "me_matches_login": True,
        "token_source": "token_env",
        "scopes": None,
    }
    entry.update(over)
    return entry


def whoami_world(*entries: Mapping[str, Any]) -> dict[str, Any]:
    return ff.world(faults=[raw_fault("whoami", {"hosts": list(entries), "errors": []})])


def test_whoami_entries_for_hosts_not_asked_are_ignored(fake_tools: Toolbox) -> None:
    install(
        fake_tools,
        whoami_world(whoami_entry(host=GL, id="666", login="intruder", me="intruder"),
                     whoami_entry()),
    )  # fmt: skip
    got = discover.resolve_identity(CMD, GH)
    assert got == discover.Identity(GH, "github", "reviewer", "1001")


def test_whoami_without_the_asked_host_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    install(fake_tools, whoami_world(whoami_entry(host=GL)))
    with pytest.raises(LowerContractMismatch):
        discover.resolve_identity(CMD, GH)


def test_whoami_with_the_host_twice_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    install(fake_tools, whoami_world(whoami_entry(), whoami_entry(id="2002")))
    with pytest.raises(LowerContractMismatch):
        discover.resolve_identity(CMD, GH)


@pytest.mark.parametrize(
    "over",
    [
        {"host": "GitHub.com"},  # case variant of the host
        {"id": "bad id"},
        {"id": ""},
        {"id": 1001},
        {"id": "x" * 129},
        {"backend": "gitea"},
        {"login": "a\nb"},
        {"login": "a‮b"},
        {"login": "a b"},
        {"login": "x" * 300},
        {"login": 7},
        {"me_matches_login": "yes"},
        {"me": 3},
    ],
)
def test_whoami_hostile_fields_are_contract_mismatches(
    fake_tools: Toolbox, over: dict[str, Any]
) -> None:
    host_value = over.get("host", GH)
    entry = whoami_entry(**over)
    install(fake_tools, whoami_world(entry))
    # a host written in another case is not the asked host: it is ignored, so the asked one is
    # missing, which is a mismatch as well
    assert host_value in (GH, "GitHub.com")
    with pytest.raises(LowerContractMismatch):
        discover.resolve_identity(CMD, GH)


@pytest.mark.parametrize("missing", ["host", "backend", "login", "id", "me", "me_matches_login"])
def test_whoami_missing_fields_are_contract_mismatches(fake_tools: Toolbox, missing: str) -> None:
    entry = whoami_entry()
    del entry[missing]
    install(fake_tools, whoami_world(entry))
    with pytest.raises(LowerContractMismatch):
        discover.resolve_identity(CMD, GH)


@pytest.mark.parametrize(
    "text",
    ["", "not json", "[]", "null", '{"hosts": 1, "errors": []}', '{"hosts": [], "errors": 3}',
     '{"hosts": [], "errors": [], "hosts": []}', '{"hosts": [NaN], "errors": []}',
     "[" * 100000],
)  # fmt: skip
def test_whoami_malformed_documents_are_contract_mismatches(fake_tools: Toolbox, text: str) -> None:
    install(
        fake_tools,
        ff.world(faults=[ff.fault(command="whoami", raw={"stdout": text, "exit": 0})]),
    )
    with pytest.raises(LowerContractMismatch):
        discover.resolve_identity(CMD, GH)


def test_identity_compares_account_ids_exactly() -> None:
    me = identity()
    assert me.is_me("1001")
    assert not me.is_me(None)
    assert not me.is_me("1001 ")
    assert not me.is_me("１００１")  # full-width digits
    upper = discover.Identity(GH, "github", "reviewer", "AbC")
    assert not upper.is_me("abc")


def test_identity_key_includes_the_host() -> None:
    assert identity(GH).key == "github.com:1001"
    assert discover.Identity(GL, "gitlab", "r", "1001").key != identity(GH).key


# --- scope --------------------------------------------------------------------------------


def test_scope_include_and_exclude_with_exclude_winning() -> None:
    s = scope(["github.com/acme/**"], ["github.com/acme/secret"])
    assert s.contains("github.com/acme/widgets")
    assert not s.contains("github.com/acme/secret")
    assert not s.contains("github.com/other/widgets")


def test_scope_folds_ascii_case() -> None:
    s = scope(["github.com/Acme/*"])
    assert s.contains("github.com/acme/widgets")
    assert s.contains("github.com/ACME/Widgets")


def test_scope_default_matches_every_repo() -> None:
    assert scope().contains("gitlab.com/a/b/c")


def test_scope_from_settings_uses_include_and_exclude() -> None:
    s = Settings.model_validate(
        {"hosts": [GH], "include": ["github.com/acme/**"], "exclude": ["**/private"]}
    )
    got = discover.Scope.from_settings(s)
    assert got.contains("github.com/acme/widgets")
    assert not got.contains("github.com/acme/private")


# --- listing ------------------------------------------------------------------------------


def listing_of(
    fake_tools: Toolbox, world: Mapping[str, Any], *, sc: discover.Scope | None = None, **kw: Any
) -> discover.HostListing | discover.HostFailure:
    install(fake_tools, world)
    return discover.list_requests(CMD, identity(), sc or scope(), **kw)


def test_listing_returns_candidates_with_the_listing_values(fake_tools: Toolbox) -> None:
    world = ff.world(prs=[gh_pr(7), gh_pr(8, "acme/gadgets", draft=True)])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostListing)
    assert got.host == GH
    assert got.complete is True
    assert got.listed == 2
    assert got.out_of_scope == 0
    by_pr = {c.pr: c for c in got.candidates}
    seven = by_pr["github.com/acme/widgets#7"]
    assert seven.repo == "github.com/acme/widgets"
    assert seven.number == 7
    assert seven.head_sha == ff.SHA
    assert seven.draft is False
    assert seven.updated_at == ff.T1
    assert seven.author_login == "alice"
    assert seven.author_is_bot is False
    assert by_pr["github.com/acme/gadgets#8"].draft is True


def test_listing_asks_forgectl_for_my_open_requests_with_the_max_limit(
    fake_tools: Toolbox,
) -> None:
    tool = install(fake_tools, ff.world(prs=[gh_pr()]))
    discover.list_requests(CMD, identity(), scope())
    (call,) = prs_calls(tool)
    assert "prs" in call
    assert call[call.index("--host") + 1] == GH
    assert call[call.index("--review-requested-from") + 1] == "me"
    assert call[call.index("--state") + 1] == "open"
    assert call[call.index("--limit") + 1] == "1000"
    assert "--json" in call
    assert "--repo" not in call  # the filter is applied after the fetch


def test_out_of_scope_requests_are_counted_not_returned(fake_tools: Toolbox) -> None:
    world = ff.world(prs=[gh_pr(1, "acme/a"), gh_pr(2, "acme/b"), gh_pr(3, "other/c")])
    got = listing_of(fake_tools, world, sc=scope(["github.com/acme/**"], ["github.com/acme/b"]))
    assert isinstance(got, discover.HostListing)
    assert [c.pr for c in got.candidates] == ["github.com/acme/a#1"]
    assert got.listed == 3
    assert got.out_of_scope == 2


def test_repo_filter_is_applied_after_the_fetch_and_after_scope(fake_tools: Toolbox) -> None:
    world = ff.world(prs=[gh_pr(1, "acme/a"), gh_pr(2, "acme/b"), gh_pr(3, "other/c")])
    tool = install(fake_tools, world)
    got = discover.list_requests(
        CMD, identity(), scope(["github.com/acme/**"]), repo="github.com/ACME/b"
    )
    assert isinstance(got, discover.HostListing)
    assert [c.pr for c in got.candidates] == ["github.com/acme/b#2"]
    assert got.listed == 3
    assert got.out_of_scope == 1  # counted over the whole listing, not the filtered one
    assert got.repo_filtered == 1
    assert got.repo_filter == "github.com/ACME/b"
    assert all("--repo" not in c for c in prs_calls(tool))


def test_repo_filter_cannot_widen_the_scope(fake_tools: Toolbox) -> None:
    world = ff.world(prs=[gh_pr(3, "other/c")])
    got = listing_of(fake_tools, world, sc=scope(["github.com/acme/**"]), repo="github.com/other/c")
    assert isinstance(got, discover.HostListing)
    assert got.candidates == ()
    assert got.out_of_scope == 1


@pytest.mark.parametrize(
    "bad", ["", "acme", "github.com", "github.com/", "GitHub.com/a/b", "github.com/a/../b",
            "github.com/a b/c", "github.com/a\nb", "-x", "github.com//a", "x" * 600]
)  # fmt: skip
def test_repo_filter_is_validated(bad: str) -> None:
    with pytest.raises(CliError) as exc:
        discover.check_repo_filter(bad)
    assert exc.value.code == "usage"


def test_repo_filter_valid_value_is_returned_unchanged() -> None:
    assert discover.check_repo_filter("gitlab.com/grp/sub/proj") == "gitlab.com/grp/sub/proj"


def test_an_incomplete_listing_keeps_its_items_and_says_so(fake_tools: Toolbox) -> None:
    world = ff.world({GH: ff.host(complete=False)}, [gh_pr()])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostListing)
    assert got.complete is False
    assert len(got.candidates) == 1


def test_a_failing_host_gives_no_listing_and_no_items(fake_tools: Toolbox) -> None:
    world = ff.world(
        faults=[ff.fault(command="prs", host=GH, error=ff.error("upstream_error", "boom"))],
        prs=[gh_pr()],
    )
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert (got.host, got.code) == (GH, "upstream_error")


def test_partial_results_discard_the_items(fake_tools: Toolbox) -> None:
    doc = good_prs_doc(items=[list_item()])
    doc["complete"] = False
    doc["errors"] = [{"host": GH, "code": "rate_limited", "message": "slow down"}]
    world = ff.world(faults=[raw_fault("prs", doc, exit_code=12)])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "rate_limited"


def test_partial_results_without_our_host_are_still_a_failure(fake_tools: Toolbox) -> None:
    doc = good_prs_doc(items=[list_item()])
    doc["errors"] = [{"host": GL, "code": "auth_required", "message": "x"}]
    world = ff.world(faults=[raw_fault("prs", doc, exit_code=12)])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "partial_results"


def test_errors_in_an_exit_0_document_make_the_host_fail(fake_tools: Toolbox) -> None:
    doc = good_prs_doc(items=[list_item()])
    doc["errors"] = [{"host": GH, "code": "upstream_error", "message": "x"}]
    got = listing_of(fake_tools, ff.world(faults=[raw_fault("prs", doc)]))
    assert isinstance(got, discover.HostFailure)
    assert got.code == "upstream_error"


def test_an_unknown_error_code_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    envelope = {"error": {"code": "made_up", "message": "x"}}
    world = ff.world(faults=[raw_fault("prs", envelope, exit_code=12)])
    install(fake_tools, world)
    with pytest.raises(LowerContractMismatch):
        discover.list_requests(CMD, identity(), scope())


def test_an_unparseable_failure_is_lower_failed(fake_tools: Toolbox) -> None:
    world = ff.world(faults=[ff.fault(command="prs", raw={"stdout": "oops", "exit": 99})])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "lower_failed"


def test_rate_limited_envelope_carries_retry_after(fake_tools: Toolbox) -> None:
    world = ff.world(
        faults=[ff.fault(command="prs", error=ff.error("rate_limited", "x", retry_after=30))]
    )
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert (got.code, got.retry_after) == ("rate_limited", 30.0)


@pytest.mark.parametrize("value", [-1, 1e12, float("inf"), "soon", True])
def test_a_hostile_retry_after_is_dropped(fake_tools: Toolbox, value: Any) -> None:
    body = json.dumps({"error": {"code": "rate_limited", "message": "x", "retry_after": value}})
    world = ff.world(faults=[ff.fault(command="prs", raw={"stdout": body, "exit": 12})])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert got.retry_after is None


# --- hostile listings ---------------------------------------------------------------------


def hostile(fake_tools: Toolbox, doc: Any) -> None:
    install(fake_tools, ff.world(faults=[raw_fault("prs", doc)]))
    with pytest.raises(LowerContractMismatch):
        discover.list_requests(CMD, identity(), scope())


def test_a_good_raw_document_is_accepted(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(faults=[raw_fault("prs", good_prs_doc(items=[list_item()]))]))
    got = discover.list_requests(CMD, identity(), scope())
    assert isinstance(got, discover.HostListing)
    assert [c.pr for c in got.candidates] == ["github.com/user-7/example-repo#31"]


@pytest.mark.parametrize(
    "over",
    [
        {"pr": "github.com/user-7/other#31"},  # pr names another repo than `repo`
        {"pr": "gitlab.com/user-7/example-repo#31", "repo": "gitlab.com/user-7/example-repo"},
        {"repo": "gitlab.com/user-7/example-repo"},  # another host than the one asked
        {"repo": "GITHUB.com/user-7/example-repo"},
        {"pr_id": "bad id"},
        {"pr_id": ""},
        {"pr_id": "a..b"},
        {"pr_id": "x" * 129},
        {"pr_id": None},
        {"number": 0},
        {"number": "31"},
        {"number": True},
        {"state": "closed"},
        {"state": "merged"},
        {"draft": "false"},
        {"draft": None},
        {"head": {"sha": "abc", "is_fork": False}},
        {"head": {"sha": "F" * 40, "is_fork": False}},
        {"head": {"sha": ff.SHA, "is_fork": "no"}},
        {"head": None},
        {"updated_at": "yesterday"},
        {"updated_at": None},
        {"author": {"id": "bad id", "is_bot": False, "login": "a"}},
        {"author": {"id": "1", "is_bot": "no", "login": "a"}},
        {"author": {"id": "1", "is_bot": False, "login": "a\nb"}},
        {"author": {"id": "1", "is_bot": False, "login": 5}},
        {"author": None},
        {"author": {"id": "1", "is_bot": False}},
    ],
)
def test_hostile_candidate_fields_are_contract_mismatches(
    fake_tools: Toolbox, over: dict[str, Any]
) -> None:
    hostile(fake_tools, good_prs_doc(items=[list_item(**over)]))


@pytest.mark.parametrize("missing", ["pr", "pr_id", "repo", "number", "state", "draft", "author",
                                     "head", "updated_at"])  # fmt: skip
def test_missing_candidate_fields_are_contract_mismatches(
    fake_tools: Toolbox, missing: str
) -> None:
    item = list_item()
    del item[missing]
    hostile(fake_tools, good_prs_doc(items=[item]))


def test_a_repo_with_a_dotdot_segment_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    hostile(
        fake_tools,
        good_prs_doc(
            items=[list_item(repo="github.com/a/../b", pr="github.com/a/../b#1", number=1)]
        ),
    )


def test_duplicate_pr_id_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    other = list_item(pr="github.com/user-7/example-repo#32", number=32)
    hostile(fake_tools, good_prs_doc(items=[list_item(), other]))


def test_duplicate_pr_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    hostile(fake_tools, good_prs_doc(items=[list_item(), list_item(pr_id="PR_other")]))


def test_pr_ids_that_differ_only_by_case_are_distinct_not_a_collision(
    fake_tools: Toolbox,
) -> None:
    a = list_item()
    b = list_item(pr="github.com/user-7/example-repo#32", number=32, pr_id=a["pr_id"].upper())
    install(fake_tools, ff.world(faults=[raw_fault("prs", good_prs_doc(items=[a, b]))]))
    got = discover.list_requests(CMD, identity(), scope())
    assert isinstance(got, discover.HostListing)
    assert len(got.candidates) == 2


def test_more_items_than_the_limit_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    items = [
        list_item(pr=f"github.com/o/r#{n}", repo="github.com/o/r", number=n, pr_id=f"PR_{n}")
        for n in range(1, 1002)
    ]
    hostile(fake_tools, good_prs_doc(items=items))


def test_exactly_the_limit_is_accepted(fake_tools: Toolbox) -> None:
    items = [
        list_item(pr=f"github.com/o/r#{n}", repo="github.com/o/r", number=n, pr_id=f"PR_{n}")
        for n in range(1, 1001)
    ]
    install(fake_tools, ff.world(faults=[raw_fault("prs", good_prs_doc(items=items))]))
    got = discover.list_requests(CMD, identity(), scope())
    assert isinstance(got, discover.HostListing)
    assert len(got.candidates) == 1000


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("items"),
        lambda d: d.update(items="x"),
        lambda d: d.update(items=[1]),
        lambda d: d.pop("complete"),
        lambda d: d.update(complete="true"),
        lambda d: d.update(complete=None),
        lambda d: d.pop("errors"),
        lambda d: d.update(errors={}),
        lambda d: d.update(errors=[1]),
        lambda d: d.pop("hosts_queried"),
        lambda d: d.update(hosts_queried=[]),
        lambda d: d.update(hosts_queried=[GH, GL]),  # asked for one host, another was queried
        lambda d: d.update(hosts_queried=[GL]),
        lambda d: d.update(hosts_queried="github.com"),
    ],
)
def test_malformed_listing_documents_are_contract_mismatches(
    fake_tools: Toolbox, mutate: Callable[[dict[str, Any]], Any]
) -> None:
    doc = good_prs_doc(items=[list_item()])
    mutate(doc)
    hostile(fake_tools, doc)


# --- identity from a different host never leaks into this one ------------------------------


def test_a_reviewer_key_is_never_derived_from_the_listing(fake_tools: Toolbox) -> None:
    got = listing_of(fake_tools, ff.world(prs=[gh_pr(author="reviewer")]))
    assert isinstance(got, discover.HostListing)
    assert got.identity == identity()
    assert not hasattr(got.candidates[0], "reviewer")


# --- cycle: several hosts, health, deadline -------------------------------------------------


def test_discover_lists_each_configured_host(fake_tools: Toolbox) -> None:
    world = two_host_world(gh_pr(7), ff.snapshot("gitlab.com/grp/proj#3"))
    install(fake_tools, world)
    got = discover.discover(CMD, [GH, GL], scope())
    assert [x.host for x in got.listings] == [GH, GL]
    assert got.failures == ()
    assert not got.all_failed
    assert [c.pr for c in got.listings[1].candidates] == ["gitlab.com/grp/proj#3"]


def test_hosts_not_in_config_are_never_queried_or_added(fake_tools: Toolbox) -> None:
    world = two_host_world(gh_pr(7), ff.snapshot("gitlab.com/grp/proj#3"))
    tool = install(fake_tools, world)
    got = discover.discover(CMD, [GH], scope())
    assert [x.host for x in got.listings] == [GH]
    assert all(GL not in " ".join(c.argv) for c in tool.calls)
    assert all(not c.pr.startswith("gitlab.com/") for x in got.listings for c in x.candidates)


def test_a_failed_host_is_reported_and_the_others_still_list(fake_tools: Toolbox) -> None:
    world = two_host_world(
        gh_pr(7),
        ff.snapshot("gitlab.com/grp/proj#3"),
        faults=[ff.fault(command="prs", host=GL, error=ff.error("network_error", "down"))],
    )
    install(fake_tools, world)
    got = discover.discover(CMD, [GH, GL], scope())
    assert [x.host for x in got.listings] == [GH]
    assert [(f.host, f.code) for f in got.failures] == [(GL, "network_error")]
    assert not got.all_failed


def test_all_hosts_failing_is_all_failed(fake_tools: Toolbox) -> None:
    world = two_host_world(
        faults=[
            ff.fault(command="whoami", host=GH, error=ff.error("auth_required")),
            ff.fault(command="whoami", host=GL, error=ff.error("auth_required")),
        ]
    )
    install(fake_tools, world)
    got = discover.discover(CMD, [GH, GL], scope())
    assert got.listings == ()
    assert got.all_failed
    assert [f.host for f in got.failures] == [GH, GL]


def test_a_host_that_fails_between_whoami_and_prs_lists_nothing(fake_tools: Toolbox) -> None:
    world = ff.world(
        faults=[ff.fault(command="prs", error=ff.error("upstream_error", "mid-cycle"))],
        prs=[gh_pr()],
    )
    install(fake_tools, world)
    got = discover.discover(CMD, [GH], scope())
    assert got.listings == ()
    assert [f.code for f in got.failures] == ["upstream_error"]


def test_a_mismatched_whoami_skips_that_host_and_lists_the_other(fake_tools: Toolbox) -> None:
    hosts = {
        GH: ff.host(me="x", me_matches_login=False),
        GL: ff.host("gitlab", id="11"),
    }
    install(fake_tools, ff.world(hosts, [ff.snapshot("gitlab.com/grp/proj#3")]))
    got = discover.discover(CMD, [GH, GL], scope())
    assert [x.host for x in got.listings] == [GL]
    assert [(f.host, f.code, f.key) for f in got.failures] == [
        (GH, "config_invalid", "forgectl me")
    ]


def test_a_contract_mismatch_in_any_host_aborts_the_cycle(fake_tools: Toolbox) -> None:
    world = two_host_world(
        faults=[raw_fault("prs", good_prs_doc(items=[list_item(pr_id="bad id")]), host=GL)]
    )
    install(fake_tools, world)
    with pytest.raises(LowerContractMismatch):
        discover.discover(CMD, [GH, GL], scope())


def test_repo_filter_is_passed_through_discover(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(prs=[gh_pr(1, "acme/a"), gh_pr(2, "acme/b")]))
    got = discover.discover(CMD, [GH], scope(), repo="github.com/acme/a")
    assert [c.pr for c in got.listings[0].candidates] == ["github.com/acme/a#1"]


def test_discover_does_not_deduplicate_configured_hosts_silently(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(prs=[gh_pr()]))
    with pytest.raises(ValueError, match="duplicate"):
        discover.discover(CMD, [GH, GH], scope())


def test_discover_refuses_an_invalid_host(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world())
    with pytest.raises(ValueError, match="host"):
        discover.discover(CMD, ["GitHub.com"], scope())


def test_an_expired_deadline_leaves_hosts_unvisited(fake_tools: Toolbox) -> None:
    tool = install(fake_tools, ff.world(prs=[gh_pr()]))
    health = discover.CycleHealth(deadline=0.0, clock=lambda: 1.0)
    got = discover.discover(CMD, [GH], scope(), health=health)
    assert got.listings == () and got.failures == ()
    assert got.unvisited == (GH,)
    assert got.deadline_hit
    assert tool.calls == []


def test_deadline_between_hosts_stops_the_next_host(fake_tools: Toolbox) -> None:
    install(fake_tools, two_host_world(gh_pr(), ff.snapshot("gitlab.com/grp/proj#3")))
    ticks = iter([0.0, 0.0, 99.0])
    health = discover.CycleHealth(deadline=10.0, clock=lambda: next(ticks, 99.0))
    got = discover.discover(CMD, [GH, GL], scope(), health=health)
    assert [x.host for x in got.listings] == [GH]
    assert got.unvisited == (GL,)
    assert got.deadline_hit


def timeout_backend(calls: list[tuple[str, ...]], outcome: gateway.Outcome) -> Any:
    def backend(call: gateway.Call) -> gateway.Result:
        calls.append(call.argv)
        return gateway.Result(argv=call.argv, outcome=outcome, returncode=None)

    return backend


def test_two_timeouts_skip_the_host_for_the_cycle(fake_tools: Toolbox) -> None:
    calls: list[tuple[str, ...]] = []
    health = discover.CycleHealth()
    with gateway.use_backend(timeout_backend(calls, gateway.Outcome.TIMEOUT)):
        first = discover.resolve_identity(CMD, GH, health=health)
        second = discover.resolve_identity(CMD, GH, health=health)
        third = discover.resolve_identity(CMD, GH, health=health)
    assert all(isinstance(x, discover.HostFailure) for x in (first, second, third))
    assert len(calls) == 2  # the third never ran
    assert third.code == "timeout"  # type: ignore[union-attr]
    assert health.skipped(GH)
    assert not health.skipped(GL)


def test_one_timeout_does_not_skip_the_host() -> None:
    calls: list[tuple[str, ...]] = []
    health = discover.CycleHealth()
    with gateway.use_backend(timeout_backend(calls, gateway.Outcome.TIMEOUT)):
        discover.resolve_identity(CMD, GH, health=health)
    assert not health.skipped(GH)


def test_rate_limited_pauses_the_host_for_the_rest_of_the_cycle(fake_tools: Toolbox) -> None:
    tool = install(
        fake_tools,
        ff.world(faults=[ff.fault(command="prs", error=ff.error("rate_limited", "x"))],
                 prs=[gh_pr()]),
    )  # fmt: skip
    health = discover.CycleHealth()
    first = discover.list_requests(CMD, identity(), scope(), health=health)
    before = len(tool.calls)
    second = discover.list_requests(CMD, identity(), scope(), health=health)
    third = discover.resolve_identity(CMD, GH, health=health)
    assert isinstance(first, discover.HostFailure) and first.code == "rate_limited"
    assert isinstance(second, discover.HostFailure) and second.code == "rate_limited"
    assert isinstance(third, discover.HostFailure) and third.code == "rate_limited"
    assert len(tool.calls) == before


def test_tool_missing_during_a_call_aborts_the_cycle() -> None:
    def backend(call: gateway.Call) -> gateway.Result:
        return gateway.Result(argv=call.argv, outcome=gateway.Outcome.NOT_FOUND, returncode=None)

    with gateway.use_backend(backend), pytest.raises(CliError) as exc:
        discover.resolve_identity(CMD, GH)
    assert exc.value.code == "tool_missing"


def test_output_too_large_is_a_failure_of_the_host() -> None:
    def backend(call: gateway.Call) -> gateway.Result:
        return gateway.Result(
            argv=call.argv, outcome=gateway.Outcome.OUTPUT_TOO_LARGE, returncode=None
        )

    with gateway.use_backend(backend):
        got = discover.resolve_identity(CMD, GH)
    assert isinstance(got, discover.HostFailure)
    assert got.code == "output_too_large"


def test_cancel_event_is_passed_to_the_gateway() -> None:
    import threading

    seen: list[Any] = []

    def backend(call: gateway.Call) -> gateway.Result:
        seen.append(call.cancel)
        return gateway.Result(argv=call.argv, outcome=gateway.Outcome.CANCELLED, returncode=None)

    event = threading.Event()
    with gateway.use_backend(backend):
        got = discover.resolve_identity(CMD, GH, cancel=event)
    assert seen == [event]
    assert isinstance(got, discover.HostFailure) and got.code == "cancelled"


# --- unmatched repo keys --------------------------------------------------------------------


def test_unmatched_repo_keys_lists_keys_no_listed_request_matches(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(prs=[gh_pr(1, "acme/a"), gh_pr(2, "acme/b")]))
    got = discover.discover(CMD, [GH], scope(), repo="github.com/acme/a")
    keys = ["github.com/acme/a", "github.com/acme/b", "github.com/acme/never"]
    # the --repo filter hides acme/b from the candidates but it was listed, so it matches
    assert discover.unmatched_repo_keys(keys, got) == ["github.com/acme/never"]


def test_keys_of_a_failed_or_incomplete_host_are_not_called_unmatched(
    fake_tools: Toolbox,
) -> None:
    hosts = {GH: ff.host(complete=False), GL: ff.host("gitlab", id="11")}
    world = ff.world(
        hosts, [gh_pr(1, "acme/a")],
        faults=[ff.fault(command="prs", host=GL, error=ff.error("network_error", "down"))],
    )  # fmt: skip
    install(fake_tools, world)
    got = discover.discover(CMD, [GH, GL], scope())
    keys = ["github.com/acme/never", "gitlab.com/grp/proj"]
    assert discover.unmatched_repo_keys(keys, got) == []


def test_a_key_of_a_host_that_is_not_configured_is_unmatched(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(prs=[gh_pr(1, "acme/a")]))
    got = discover.discover(CMD, [GH], scope())
    assert discover.unmatched_repo_keys(["gitlab.com/grp/proj"], got) == ["gitlab.com/grp/proj"]


def test_unmatched_repo_keys_compares_exactly(fake_tools: Toolbox) -> None:
    install(fake_tools, ff.world(prs=[gh_pr(1, "acme/a")]))
    got = discover.discover(CMD, [GH], scope())
    assert discover.unmatched_repo_keys(["github.com/ACME/a"], got) == ["github.com/ACME/a"]


# --- text safety ---------------------------------------------------------------------------


def test_failure_message_is_sanitized_and_capped(fake_tools: Toolbox) -> None:
    msg = "bad\x1b[31m‮" + "y" * 1000
    world = ff.world(faults=[ff.fault(command="prs", error=ff.error("upstream_error", msg))])
    got = listing_of(fake_tools, world)
    assert isinstance(got, discover.HostFailure)
    assert len(got.message) <= 256
    assert all(ord(c) >= 32 and ord(c) != 127 and c != "‮" for c in got.message)


def test_error_codes_equal_the_pinned_forgectl_schema() -> None:
    from tests.pinned_schemas import load

    pinned = load("forgectl", "defs")["$defs"]["error_code"]["enum"]
    assert discover.FORGECTL_ERROR_CODES == frozenset(pinned)


def test_the_pinned_version_is_the_fake_version() -> None:
    assert ".".join(map(str, discover.FORGECTL_PINNED)) == ff.VERSION
