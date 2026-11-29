"""Hard rules for automatic actions (docs/interface.md, Hard rules and Rule codes)."""

from __future__ import annotations

import copy
import dataclasses
import random
import time
from typing import Any

import pytest

from review_watch import hardrules as h
from review_watch import pathmatch as pm
from review_watch.config import DEFAULT_OFF_LIMITS
from review_watch.hardrules import HardRuleConfig, HardRuleFacts, check_hard_rules
from review_watch.tiers import MISSING, FileFact, TierFacts
from tests.schema_helpers import load_schema

HEAD = "a" * 40
OTHER = "b" * 40


def ff(
    path: str = "src/a.py",
    status: str = "modified",
    previous_path: str | None = None,
    additions: int | None = 1,
    deletions: int | None = 1,
) -> FileFact:
    return FileFact(path, previous_path, status, additions, deletions)


def tier_facts(**kw: Any) -> TierFacts:
    base: dict[str, Any] = {
        "additions": 2,
        "deletions": 2,
        "changed_files": 2,
        "files": [ff("src/a.py"), ff("src/b.py")],
        "files_complete": True,
        "author_association": "MEMBER",
        "author_login": "alice",
        "ci_state": "passing",
        "ci_blocked_by": [],
        "base_is_default": True,
        "head_is_fork": False,
        "model_risk": "low",
    }
    base.update(kw)
    return TierFacts(**base)


def good_meta() -> dict[str, Any]:
    return {
        "version": 1,
        "verdict": "approve",
        "risk": "low",
        "severity_counts": {
            "blocker": 0,
            "major": 0,
            "minor": 1,
            "nit": 2,
            "info": 0,
            "unspecified": 0,
        },
        "coverage": {"status": "full", "reviewed": [], "skipped": [], "ignored_ids": 0},
        "code_run": {"status": "not_configured"},
        "head_moved": False,
        "session": {
            "sandbox": "required",
            "profile": "bundled",
            "tools_checked": True,
            "tools_unexpected": 0,
        },
    }


def facts(**kw: Any) -> HardRuleFacts:
    """Facts that pass every rule for both actions; keywords override."""
    base: dict[str, Any] = {
        "tier": tier_facts(),
        "anchor_head_sha": HEAD,
        "anchor_base_ref": "main",
        "head_sha": HEAD,
        "base_ref": "main",
        "ci_head_sha": HEAD,
        "files_head_sha": HEAD,
        "show_complete": True,
        "snapshot_complete": True,
        "host": "github.com",
        "author_account_id": "12345",
        "author_login": "alice",
        "author_is_bot": False,
        "me_account_id": "999",
        "me_login": "reviewer-bot",
        "repo": "github.com/o/r",
        "round_repo": "github.com/o/r",
        "event": "comment",
        "edited": False,
        "reanchored": False,
        "meta": good_meta(),
    }
    base.update(kw)
    return HardRuleFacts(**base)


def cfg(**kw: Any) -> HardRuleConfig:
    base: dict[str, Any] = {
        "lines": (50, 300),
        "files": (3, 15),
        "off_limits": list(DEFAULT_OFF_LIMITS),
        "sensitive_globs": [],
        "trusted_authors": [],
        "allow_forks": True,
        "max_post_tier": 1,
        "max_approve_tier": 0,
        "approve_paths": ["src/**"],
        "trusted_author_ids": ["github.com:12345"],
        "authors": {},
    }
    base.update(kw)
    return HardRuleConfig.from_strings(**base)


def codes(f: HardRuleFacts | None = None, c: HardRuleConfig | None = None, a: str = "post") -> Any:
    return check_hard_rules(f or facts(), c or cfg(), a).codes  # type: ignore[arg-type]


def meta_with(**path_values: Any) -> dict[str, Any]:
    """good_meta with dotted-path replacements; the value ``MISSING`` deletes the key."""
    m = good_meta()
    for dotted, v in path_values.items():
        parts = dotted.split("__")
        d = m
        for p in parts[:-1]:
            d = d[p]
        if v is MISSING:
            del d[parts[-1]]
        else:
            d[parts[-1]] = v
    return m


# --- vocabulary pinned to the schema and the interface -----------------------------------------


def test_codes_in_schema_order_equal_schema_enum() -> None:
    enum = load_schema("defs")["$defs"]["auto_blocked_code"]["enum"]
    assert list(h.RULE_ORDER) == enum
    assert set(h.GATE_CODES) == {"gate_warning", "gate_error"}
    assert set(h.HARD_RULE_CODES) == set(enum) - {"gate_warning", "gate_error"}


def test_clean_facts_pass_both_actions() -> None:
    for a in ("post", "approve"):
        r = check_hard_rules(facts(), cfg(), a)  # type: ignore[arg-type]
        assert r.codes == () and r.blocked is False and r.tier.tier == 0


def test_unknown_action_is_refused() -> None:
    with pytest.raises(ValueError):
        check_hard_rules(facts(), cfg(), "delete")  # type: ignore[arg-type]


def test_default_facts_are_blocked() -> None:
    r = check_hard_rules(HardRuleFacts(), cfg(), "post")
    assert r.blocked and "facts_unbound" in r.codes


# --- golden table: one test per rule code ------------------------------------------------------


def test_own_pr_by_account_id() -> None:
    assert "own_pr" in codes(facts(author_account_id="999"))


def test_own_pr_by_login_when_ids_missing_case_insensitive() -> None:
    f = facts(author_account_id=None, me_account_id=None, author_login="Reviewer-Bot")
    assert "own_pr" in codes(f)


def test_own_pr_ids_decide_over_login() -> None:
    f = facts(author_login="reviewer-bot")  # same login, different ids
    assert "own_pr" not in codes(f)


def test_own_pr_identity_unknown_is_facts_unbound() -> None:
    f = facts(author_account_id=None, me_account_id=None, author_login=None)
    assert "facts_unbound" in codes(f)


def test_bot_author() -> None:
    assert "bot_author" in codes(facts(author_is_bot=True))


@pytest.mark.parametrize("v", [None, "false", 0, 1])
def test_bot_author_unknown_or_malformed_is_bot(v: Any) -> None:
    assert "bot_author" in codes(facts(author_is_bot=v))


@pytest.mark.parametrize("state", ["failing", "pending", "unknown", "none"])
def test_ci_not_passing_state(state: str) -> None:
    assert "ci_not_passing" in codes(facts(tier=tier_facts(ci_state=state)))


@pytest.mark.parametrize("code", ["checks_missing", "checks_pending", "other"])
def test_ci_not_passing_blocked_by(code: str) -> None:
    assert "ci_not_passing" in codes(facts(tier=tier_facts(ci_blocked_by=[code])))


def test_ci_not_passing_also_in_tier_reasons_union() -> None:
    r = check_hard_rules(facts(tier=tier_facts(ci_state="failing")), cfg(), "post")
    assert "ci_not_passing" in r.codes and "ci_not_passing" in r.tier.reasons


def test_off_limits() -> None:
    f = facts(tier=tier_facts(files=[ff(".github/workflows/x.yml")], changed_files=1))
    assert "off_limits" in codes(f)


def test_off_limits_via_rename_source() -> None:
    fl = ff("docs/ci.yml", "renamed", previous_path=".github/workflows/ci.yml")
    f = facts(tier=tier_facts(files=[fl], changed_files=1))
    assert "off_limits" in codes(f)


def test_off_limits_folds_ascii_case() -> None:
    f = facts(tier=tier_facts(files=[ff("MAKEFILE")], changed_files=1))
    assert "off_limits" in codes(f)


def test_off_limits_kelvin_sign_is_not_ascii_folded() -> None:
    # `*.key` is a default veto: U+212A KELVIN SIGN is not ASCII-folded to k (exact rule).
    f = facts(tier=tier_facts(files=[ff("a.\u212aey")], changed_files=1))
    assert "off_limits" not in codes(f)
    f2 = facts(tier=tier_facts(files=[ff("a.KEY")], changed_files=1))
    assert "off_limits" in codes(f2)


def test_off_limits_zero_width_suffix_is_another_name() -> None:
    f = facts(tier=tier_facts(files=[ff("a.pem\u200b")], changed_files=1))
    assert "off_limits" not in codes(f)


def test_tier_too_high_post_and_approve() -> None:
    big = tier_facts(
        additions=100,
        deletions=0,
        changed_files=1,
        files=[ff(additions=100, deletions=0)],
    )  # tier 1: lines_medium
    assert "tier_too_high" not in codes(facts(tier=big), a="post")
    assert "tier_too_high" in codes(facts(tier=big), cfg(max_post_tier=0), "post")
    assert "tier_too_high" in codes(facts(tier=big), a="approve")  # max_approve_tier 0


@pytest.mark.parametrize("action", ["post", "approve"])
@pytest.mark.parametrize(
    "tier",
    [
        tier_facts(author_association="NONE"),  # author_untrusted
        tier_facts(base_is_default=False),  # base_not_default
        tier_facts(model_risk="high"),  # model_risk_high
        tier_facts(head_is_fork=True),  # fork_not_allowed (with allow_forks false)
    ],
)
def test_tier_three_is_never_allowed_even_with_limit_three(tier: TierFacts, action: str) -> None:
    c = cfg(max_post_tier=3, max_approve_tier=3, allow_forks=False)
    assert "tier_too_high" in codes(facts(tier=tier, meta=meta_with(risk="high")), c, action)
    f = facts(tier=tier)
    r = check_hard_rules(f, c, action)  # type: ignore[arg-type]
    assert r.tier.tier == 3 and "tier_too_high" in r.codes


def test_tier_two_allowed_with_limit_three() -> None:
    sens = tier_facts(files=[ff("src/a.py"), ff("src/b.py")])
    c = cfg(max_post_tier=3, max_approve_tier=3, sensitive_globs=["src/**"])
    r = check_hard_rules(facts(tier=sens), c, "post")
    assert r.tier.tier == 2 and "tier_too_high" not in r.codes


def test_tier_too_high_approve_superset_of_post_limit() -> None:
    big = tier_facts(
        additions=100, deletions=0, changed_files=1, files=[ff(additions=100, deletions=0)]
    )
    c = cfg(max_post_tier=0, max_approve_tier=1)
    assert "tier_too_high" in codes(facts(tier=big), c, "approve")


@pytest.mark.parametrize(
    "meta",
    [
        meta_with(coverage__status="partial"),
        meta_with(coverage__status="weird"),
        meta_with(coverage__status=MISSING),
        meta_with(code_run__status="skipped"),
        meta_with(code_run__status=MISSING),
        meta_with(code_run__status="surprise"),
        meta_with(head_moved=True),
        meta_with(head_moved=None),
        meta_with(head_moved=MISSING),
        meta_with(head_moved=0),
        meta_with(session__sandbox="preferred"),
        meta_with(session__sandbox="off"),
        meta_with(session__sandbox=MISSING),
        meta_with(session__tools_checked=False),
        meta_with(session__tools_checked=MISSING),
        meta_with(session__tools_unexpected=1),
        meta_with(session__tools_unexpected=True),
        meta_with(session__tools_unexpected=MISSING),
        meta_with(session=MISSING),
        meta_with(coverage=MISSING),
        meta_with(code_run=MISSING),
        None,
        "not a mapping",
        [],
        {},
    ],
)
def test_meta_signal(meta: Any) -> None:
    assert "meta_signal" in codes(facts(meta=meta))


@pytest.mark.parametrize("status", ["ok", "failed", "not_configured"])
def test_meta_signal_code_run_other_statuses_pass(status: str) -> None:
    assert "meta_signal" not in codes(facts(meta=meta_with(code_run__status=status)))


def test_head_moved_since_draft_head() -> None:
    assert "head_moved_since_draft" in codes(facts(head_sha=OTHER))


def test_head_moved_since_draft_base() -> None:
    assert "head_moved_since_draft" in codes(facts(base_ref="develop"))


def test_reanchored() -> None:
    assert "reanchored" in codes(facts(reanchored=True))


@pytest.mark.parametrize("v", [None, "no", 0])
def test_reanchored_unknown_is_blocked(v: Any) -> None:
    assert "reanchored" in codes(facts(reanchored=v))


def test_edited() -> None:
    assert "edited" in codes(facts(edited=True))


@pytest.mark.parametrize("v", [None, "no", 0])
def test_edited_unknown_is_blocked(v: Any) -> None:
    assert "edited" in codes(facts(edited=v))


def test_facts_unbound_snapshot_head_differs() -> None:
    assert "facts_unbound" in codes(facts(ci_head_sha=OTHER))


def test_facts_unbound_files_head_differs() -> None:
    assert "facts_unbound" in codes(facts(files_head_sha=OTHER))


def test_show_head_differs_is_head_moved_and_facts_unbound() -> None:
    c = codes(facts(head_sha=OTHER))
    assert "head_moved_since_draft" in c and "facts_unbound" in c


def test_show_base_differs_is_head_moved_and_facts_unbound() -> None:
    c = codes(facts(base_ref="other"))
    assert "head_moved_since_draft" in c and "facts_unbound" in c


@pytest.mark.parametrize(
    "kw",
    [
        {"anchor_head_sha": None},
        {"anchor_head_sha": ""},
        {"head_sha": None},
        {"ci_head_sha": None},
        {"files_head_sha": None},
        {"ci_head_sha": ""},
        {"ci_head_sha": 5},
        {"files_head_sha": HEAD.upper()},  # exact compare, no case folding
        {"show_complete": False},
        {"show_complete": None},
        {"snapshot_complete": False},
        {"snapshot_complete": None},
    ],
)
def test_facts_unbound_variants(kw: dict[str, Any]) -> None:
    assert "facts_unbound" in codes(facts(**kw))


def test_facts_unbound_files_read_failed() -> None:
    assert "facts_unbound" in codes(facts(tier=tier_facts(files=None)))


def test_facts_unbound_files_incomplete_also_fails_off_limits() -> None:
    c = codes(facts(tier=tier_facts(files_complete=False)))
    assert "facts_unbound" in c and "off_limits" in c


def test_facts_unbound_tier_input_missing() -> None:
    assert "facts_unbound" in codes(facts(tier=tier_facts(author_association=MISSING)))


@pytest.mark.parametrize(
    "bad",
    [
        '"quoted"',
        "a\\b",
        "a\nb",
        "a\x00b",
        "",
        "/abs",
        "a//b",
        "a/../b",
        "./a",
        "a/",
        "x" * 4097,
        "a\ud800b",
        5,
        None,
        b"bytes",
    ],
)
def test_facts_unbound_bad_path(bad: Any) -> None:
    f = facts(tier=tier_facts(files=[ff(bad)], changed_files=1))
    assert "facts_unbound" in codes(f)
    assert "facts_unbound" in codes(f, a="approve")


def test_facts_unbound_bad_previous_path() -> None:
    fl = ff("a.py", "renamed", previous_path="../x")
    assert "facts_unbound" in codes(facts(tier=tier_facts(files=[fl], changed_files=1)))


def test_facts_unbound_bad_path_even_with_empty_veto_list() -> None:
    c = cfg(off_limits=[])
    f = facts(tier=tier_facts(files=[ff("a\nb")], changed_files=1))
    assert "facts_unbound" in codes(f, c)


def test_facts_unbound_renamed_with_null_previous_path() -> None:
    fl = ff("src/new.py", "renamed", previous_path=None)
    f = facts(tier=tier_facts(files=[fl], changed_files=1))
    assert "facts_unbound" in codes(f)
    assert "facts_unbound" in codes(f, a="approve")


@pytest.mark.parametrize("status", ["copied", "removed", "weird", "", None])
def test_facts_unbound_unknown_status(status: Any) -> None:
    f = facts(tier=tier_facts(files=[ff(status=status)], changed_files=1))
    assert "facts_unbound" in codes(f)


def test_facts_unbound_duplicate_path() -> None:
    f = facts(tier=tier_facts(files=[ff("src/a.py"), ff("src/a.py")], changed_files=2))
    assert "facts_unbound" in codes(f)


def test_facts_unbound_non_filefact_entry() -> None:
    f = facts(tier=tier_facts(files=["src/a.py"], changed_files=1))  # type: ignore[list-item]
    assert "facts_unbound" in codes(f)


def test_facts_unbound_count_mismatch() -> None:
    assert "facts_unbound" in codes(facts(tier=tier_facts(changed_files=3)))


def test_repo_changed() -> None:
    assert "repo_changed" in codes(facts(repo="github.com/o/renamed"))


@pytest.mark.parametrize("repo,round_repo", [(None, "x/y"), ("x/y", None), (None, None), ("", "")])
def test_repo_changed_unknown(repo: Any, round_repo: Any) -> None:
    assert "repo_changed" in codes(facts(repo=repo, round_repo=round_repo))


def test_repo_changed_is_exact_not_folded() -> None:
    assert "repo_changed" in codes(facts(repo="github.com/O/r"))


def test_findings_block_approve_only_for_approve() -> None:
    m = meta_with(verdict="comment")
    assert "findings_block_approve" not in codes(facts(meta=m), a="post")
    assert "findings_block_approve" in codes(facts(meta=m), a="approve")


@pytest.mark.parametrize(
    "meta",
    [
        meta_with(verdict="request_changes"),
        meta_with(verdict=MISSING),
        meta_with(verdict=None),
        meta_with(severity_counts__blocker=1),
        meta_with(severity_counts__major=1),
        meta_with(severity_counts__unspecified=1),
        meta_with(severity_counts__blocker=True),
        meta_with(severity_counts__major="0"),
        meta_with(severity_counts__major=-1),
        meta_with(severity_counts__blocker=MISSING),
        meta_with(severity_counts__unspecified=MISSING),
        meta_with(severity_counts=MISSING),
        meta_with(coverage__skipped=[{"file": "f1", "reason": "size_cap"}]),
        meta_with(coverage__skipped=MISSING),
        meta_with(coverage__skipped=None),
        None,
        {},
    ],
)
def test_findings_block_approve(meta: Any) -> None:
    assert "findings_block_approve" in codes(facts(meta=meta), a="approve")


def test_findings_minor_and_nit_do_not_block() -> None:
    m = meta_with(severity_counts__minor=50, severity_counts__nit=50)
    assert codes(facts(meta=m), a="approve") == ()


@pytest.mark.parametrize("event", ["request_changes", "approve", "", None, "COMMENT", 5])
def test_automatic_request_changes(event: Any) -> None:
    assert "automatic_request_changes" in codes(facts(event=event))
    assert "automatic_request_changes" in codes(facts(event=event), a="approve")


def test_approve_path_not_allowed_outside_allowlist() -> None:
    f = facts(tier=tier_facts(files=[ff("docs/a.md")], changed_files=1))
    assert "approve_path_not_allowed" in codes(f, a="approve")
    assert "approve_path_not_allowed" not in codes(f, a="post")


def test_approve_path_not_allowed_empty_allowlist() -> None:
    assert "approve_path_not_allowed" in codes(facts(), cfg(approve_paths=[]), "approve")


def test_approve_path_not_allowed_no_changed_files() -> None:
    f = facts(tier=tier_facts(files=[], changed_files=0, additions=0, deletions=0))
    assert "approve_path_not_allowed" in codes(f, a="approve")


def test_approve_path_case_sensitive() -> None:
    f = facts(tier=tier_facts(files=[ff("SRC/a.py")], changed_files=1))
    assert "approve_path_not_allowed" in codes(f, a="approve")


def test_approve_path_rename_source_must_be_covered() -> None:
    fl = ff("src/new.py", "renamed", previous_path="docs/old.py")
    f = facts(tier=tier_facts(files=[fl], changed_files=1))
    assert "approve_path_not_allowed" in codes(f, a="approve")


def test_approve_path_rename_both_covered_passes() -> None:
    fl = ff("src/new.py", "renamed", previous_path="src/old.py")
    f = facts(tier=tier_facts(files=[fl], changed_files=1))
    assert codes(f, a="approve") == ()


def test_approve_path_every_file_must_be_covered() -> None:
    f = facts(tier=tier_facts(files=[ff("src/a.py"), ff("lib/b.py")], changed_files=2))
    assert "approve_path_not_allowed" in codes(f, a="approve")


def test_approve_path_unicode_lookalike_not_covered() -> None:
    f = facts(tier=tier_facts(files=[ff("sрc/a.py")], changed_files=1))  # Cyrillic er
    assert "approve_path_not_allowed" in codes(f, a="approve")


def test_approve_path_anchored_not_any_depth() -> None:
    f = facts(tier=tier_facts(files=[ff("vendor/src/a.py")], changed_files=1))
    assert "approve_path_not_allowed" in codes(f, a="approve")


def test_approve_author_not_trusted() -> None:
    assert "approve_author_not_trusted" in codes(facts(author_account_id="777"), a="approve")
    assert "approve_author_not_trusted" not in codes(facts(author_account_id="777"), a="post")


def test_approve_author_trusted_id_from_another_host_does_not_match() -> None:
    c = cfg(trusted_author_ids=["gitlab.com:12345"])
    assert "approve_author_not_trusted" in codes(facts(), c, "approve")
    assert "approve_author_not_trusted" in codes(facts(host="gitlab.example"), c, "approve")


def test_approve_author_association_and_login_never_suffice() -> None:
    c = cfg(trusted_author_ids=[], trusted_authors=["alice"])
    assert "approve_author_not_trusted" in codes(facts(), c, "approve")


@pytest.mark.parametrize("host,aid", [(None, "12345"), ("github.com", None), ("", ""), (1, 2)])
def test_approve_author_unknown_fails(host: Any, aid: Any) -> None:
    assert "approve_author_not_trusted" in codes(
        facts(host=host, author_account_id=aid), a="approve"
    )


def test_approve_author_id_is_exact_not_folded_or_suffix_matched() -> None:
    c = cfg(trusted_author_ids=["github.com:Abc"])
    assert "approve_author_not_trusted" in codes(facts(author_account_id="abc"), c, "approve")
    assert "approve_author_not_trusted" in codes(facts(author_account_id="Abc1"), c, "approve")


def test_gate_codes_are_not_computed_here_but_canonical() -> None:
    assert h.canonical_codes(["gate_error", "edited", "own_pr", "gate_warning"]) == (
        "own_pr",
        "edited",
        "gate_warning",
        "gate_error",
    )
    with pytest.raises(ValueError):
        h.canonical_codes(["nope"])


def test_int_subclass_tier_limit_is_rejected_on_direct_construction() -> None:
    class MyInt(int):
        pass

    good = cfg()
    with pytest.raises(ValueError):
        HardRuleConfig(
            tiers=good.tiers,
            max_post_tier=MyInt(1),
            max_approve_tier=0,
            approve_paths=good.approve_paths,
            trusted_author_ids=good.trusted_author_ids,
        )


# --- caps and bounded time ---------------------------------------------------------------------


def test_over_file_cap_fails_closed_without_matching() -> None:
    files = [ff(f"src/f{i}.py") for i in range(2001)]
    f = facts(tier=tier_facts(files=files, changed_files=2001))
    start = time.monotonic()
    c = codes(f, a="approve")
    assert time.monotonic() - start < 5
    assert {"facts_unbound", "off_limits", "approve_path_not_allowed"} <= set(c)


def test_exactly_at_file_cap_is_processed() -> None:
    files = [ff(f"src/f{i}.py", additions=0, deletions=0) for i in range(2000)]
    f = facts(tier=tier_facts(files=files, changed_files=2000, additions=0, deletions=0))
    assert "facts_unbound" not in codes(f)
    assert "off_limits" not in codes(f)


def test_changed_files_over_cap_with_short_list() -> None:
    f = facts(tier=tier_facts(files=[ff()], changed_files=5000))
    assert {"facts_unbound", "off_limits"} <= set(codes(f))


def test_over_path_char_cap() -> None:
    long = "src/" + "d" * 3000
    files = [ff(f"{long}{i}") for i in range(40)]  # > 100_000 characters in total
    f = facts(tier=tier_facts(files=files, changed_files=40))
    assert {"facts_unbound", "off_limits"} <= set(codes(f))


def test_huge_allowlist_is_bounded_and_correct() -> None:
    paths = [f"mod{i}/**" for i in range(1500)] + ["src/**"]
    c = cfg(approve_paths=paths)
    start = time.monotonic()
    assert codes(facts(), c, "approve") == ()
    assert time.monotonic() - start < 5
    assert "approve_path_not_allowed" in codes(
        facts(tier=tier_facts(files=[ff("none/x.py")], changed_files=1)), c, "approve"
    )


def test_deep_path_is_bounded() -> None:
    p = "/".join(["d"] * 2000) + "/x.py"
    f = facts(tier=tier_facts(files=[ff(p)], changed_files=1))
    start = time.monotonic()
    codes(f, a="approve")
    assert time.monotonic() - start < 5


# --- repo overrides can only be stricter (through the config's effective settings) -------------


def _settings(**kw: Any) -> Any:
    from review_watch.config import RepoSettings

    base: dict[str, Any] = {
        "max_rounds": 1,
        "max_attempts": 1,
        "max_concurrent": 1,
        "tiers": {"lines": [10, 20], "files": [1, 2], "sensitive_globs": [], "allow_forks": True},
        "max_post_tier": 1,
        "max_approve_tier": 0,
        "off_limits": ["internal/**"],
        "auto_post": {"enabled": True, "policy": "p"},
        "auto_approve": {"enabled": True, "policy": "p", "paths": ["pkg/**"]},
        "review_skill": None,
    }
    base.update(kw)
    return RepoSettings.model_validate(base)


def test_from_settings_uses_effective_repo_values() -> None:
    c = HardRuleConfig.from_settings(
        _settings(), trusted_authors=[], trusted_author_ids=["github.com:12345"], authors={}
    )
    assert c.max_post_tier == 1 and c.max_approve_tier == 0
    f = facts(tier=tier_facts(files=[ff("internal/x")], changed_files=1))
    assert "off_limits" in codes(f, c)
    f2 = facts(tier=tier_facts(files=[ff("pkg/x.py")], changed_files=1))
    assert "approve_path_not_allowed" not in codes(f2, c, "approve")
    assert "approve_path_not_allowed" in codes(facts(), c, "approve")  # src/** not in pkg/**


def test_from_settings_empty_paths_means_no_automatic_approve() -> None:
    s = _settings(auto_approve={"enabled": True, "policy": "p", "paths": []})
    c = HardRuleConfig.from_settings(s, [], ["github.com:12345"], authors={})
    assert "approve_path_not_allowed" in codes(facts(), c, "approve")


def test_config_validation() -> None:
    base: dict[str, Any] = {
        "lines": (50, 300),
        "files": (3, 15),
        "off_limits": [],
        "sensitive_globs": [],
        "trusted_authors": [],
        "allow_forks": True,
        "max_post_tier": 1,
        "max_approve_tier": 0,
        "approve_paths": [],
        "trusted_author_ids": [],
        "authors": {},
    }
    for bad in (
        {"max_post_tier": 4},
        {"max_post_tier": -1},
        {"max_approve_tier": True},
        {"max_approve_tier": "0"},
        {"approve_paths": "src/**"},  # a bare string is not a list
        {"approve_paths": ["src"]},  # no slash: not an allowlist entry
        {"approve_paths": ["src/[a]"]},
        {"trusted_author_ids": "github.com:1"},
        {"trusted_author_ids": [""]},
        {"trusted_author_ids": ["noprefix"]},
        {"trusted_author_ids": [5]},
        {"off_limits": "x/**"},
    ):
        with pytest.raises(ValueError):
            HardRuleConfig.from_strings(**{**base, **bad})


def test_allowlist_never_folds_and_veto_always_folds() -> None:
    c = cfg()
    assert all(not g.fold for g in c.approve_paths)
    assert all(g.fold for g in c.tiers.off_limits)


# --- review-round fixes ------------------------------------------------------------------------


def test_meta_risk_high_with_no_supplied_model_risk_raises_tier() -> None:
    f = facts(tier=tier_facts(model_risk=None), meta=meta_with(risk="high"))
    r = check_hard_rules(f, cfg(), "post")
    assert r.tier.tier == 3 and "tier_too_high" in r.codes


def test_meta_risk_high_beats_supplied_low() -> None:
    f = facts(tier=tier_facts(model_risk="low"), meta=meta_with(risk="high"))
    assert "tier_too_high" in codes(f)


def test_supplied_high_beats_meta_low() -> None:
    f = facts(tier=tier_facts(model_risk="high"), meta=meta_with(risk="low"))
    assert "tier_too_high" in codes(f)


def test_meta_risk_medium_raises_tier_two() -> None:
    f = facts(tier=tier_facts(model_risk=None), meta=meta_with(risk="medium"))
    assert check_hard_rules(f, cfg(), "post").tier.tier == 2


@pytest.mark.parametrize("risk", [MISSING, None, "", "HIGH", "unknown", 3, [], {}])
def test_meta_without_valid_risk_is_facts_unbound(risk: Any) -> None:
    assert "facts_unbound" in codes(facts(meta=meta_with(risk=risk)))


def test_supplied_none_with_valid_meta_risk_is_clean() -> None:
    f = facts(tier=tier_facts(model_risk=None))
    assert codes(f) == ()


@pytest.mark.parametrize("action", [True, 1, None, b"post", ["post"]])
def test_action_must_be_str(action: Any) -> None:
    with pytest.raises(ValueError):
        check_hard_rules(facts(), cfg(), action)


def test_action_str_subclass_is_refused() -> None:
    class Flip(str):
        n = 0

        def __eq__(self, other: object) -> bool:
            Flip.n += 1
            return Flip.n <= 1 and str.__eq__(self, other)

        __hash__ = str.__hash__

    with pytest.raises(ValueError):
        check_hard_rules(facts(), cfg(), Flip("approve"))  # type: ignore[arg-type]


def test_trusted_id_with_colons_is_ambiguous() -> None:
    c = cfg(trusted_author_ids=["a:b:c"])
    for host, aid in (("a:b", "c"), ("a", "b:c")):
        r = check_hard_rules(facts(host=host, author_account_id=aid), c, "approve")
        assert "approve_author_not_trusted" in r.codes and "facts_unbound" in r.codes
    ok = cfg(trusted_author_ids=["a:b"])
    assert "approve_author_not_trusted" not in codes(
        facts(host="a", author_account_id="b"), ok, "approve"
    )


def test_trusted_pair_not_matched_by_concatenation() -> None:
    c = cfg(trusted_author_ids=["github.com:12345"])
    assert "approve_author_not_trusted" in codes(
        facts(host="github", author_account_id="com:12345"), c, "approve"
    )


def test_tier_author_login_must_match_facts_author_login() -> None:
    assert "facts_unbound" in codes(facts(author_login="mallory"))
    assert "facts_unbound" in codes(facts(author_login=None))
    f = facts(tier=tier_facts(author_login=None))
    assert "facts_unbound" in codes(f)


@pytest.mark.parametrize(
    "bad",
    [" ", " x", "x ", "a b", "a\tb", "a\u200bb", "\u200b", "a\u00a0b", "a\u2028b", "\ufeffx"],
)
def test_ids_and_refs_with_whitespace_or_format_chars_are_not_ok(bad: str) -> None:
    assert "facts_unbound" in codes(facts(author_account_id=bad, me_account_id="1"))
    assert "facts_unbound" in codes(facts(base_ref=bad))
    assert "repo_changed" in codes(facts(repo=bad, round_repo=bad))
    assert "approve_author_not_trusted" in codes(facts(host=bad), a="approve")


@pytest.mark.parametrize(
    "sha",
    ["a" * 39, "a" * 41, "A" * 40, "g" * 40, "a" * 40 + "\n", " " + "a" * 39, "a" * 63, "a" * 65],
)
@pytest.mark.parametrize("field", ["anchor_head_sha", "head_sha", "ci_head_sha", "files_head_sha"])
def test_malformed_head_sha_is_facts_unbound(field: str, sha: str) -> None:
    kw: dict[str, Any] = {field: sha}
    if field != "anchor_head_sha":
        assert "facts_unbound" in codes(facts(**kw))
    else:
        all_four = facts(anchor_head_sha=sha, head_sha=sha, ci_head_sha=sha, files_head_sha=sha)
        assert "facts_unbound" in codes(all_four)


def test_sha256_heads_are_accepted() -> None:
    h64 = "c" * 64
    f = facts(anchor_head_sha=h64, head_sha=h64, ci_head_sha=h64, files_head_sha=h64)
    assert codes(f) == ()


def test_own_pr_plain_vs_host_qualified_ids_are_unbound() -> None:
    f = facts(author_account_id="github.com:999", me_account_id="999")
    c = codes(f)
    assert "facts_unbound" in c and "own_pr" not in c
    f = facts(author_account_id="999", me_account_id="github.com:1")
    assert "facts_unbound" in codes(f)
    same = facts(author_account_id="github.com:999", me_account_id="github.com:999")
    assert "own_pr" in codes(same)


@pytest.mark.parametrize("junk", [[], {}, ["full"], {"a": 1}, [[]], {"x": []}])
def test_unhashable_meta_values_give_only_meta_signal(junk: Any) -> None:
    for path in ("code_run__status", "coverage__status", "session__sandbox"):
        r = codes(facts(meta=meta_with(**{path: junk})))
        assert r == ("meta_signal",), (path, junk)
    assert codes(facts(meta=meta_with(risk=junk))) == ("facts_unbound",)
    assert codes(facts(meta=meta_with(verdict=junk)), a="approve") == ("findings_block_approve",)


# --- config built directly ---------------------------------------------------------------------


def test_direct_config_validation() -> None:
    c = cfg()
    for bad in (
        {"max_post_tier": 99},
        {"max_post_tier": True},
        {"max_approve_tier": -1},
        {"max_approve_tier": "0"},
        {"trusted_author_ids": "github.com:1"},
        {"trusted_author_ids": ["github.com:1"]},  # a list, not a frozenset
        {"trusted_author_ids": frozenset({"noprefix"})},
        {"trusted_author_ids": frozenset({5})},
        {"trusted_author_ids": frozenset({"a b:c"})},
        {"approve_paths": c.tiers.off_limits},  # veto globs are not an allowlist
        {"approve_paths": list(c.approve_paths)},
        {"approve_paths": "src/**"},
        {"approve_paths": (pm.compile_veto("src/**"),)},
        {"approve_paths": (pm.compile_glob("src/**", fold=False, any_depth=False),)},
        {"approve_paths": ("src/**",)},
        {"tiers": None},
    ):
        with pytest.raises(ValueError):
            dataclasses.replace(c, **bad)
    ok = dataclasses.replace(c, max_post_tier=0, approve_paths=(pm.compile_allowlist("a/**"),))
    assert ok.max_post_tier == 0


# --- precedence, determinism, order independence -----------------------------------------------


def test_codes_are_in_canonical_order_and_unique() -> None:
    f = facts(
        author_is_bot=True,
        edited=True,
        reanchored=True,
        repo="x",
        event="request_changes",
        meta=None,
        ci_head_sha=OTHER,
    )
    r = check_hard_rules(f, cfg(), "approve")
    assert list(r.codes) == [c for c in h.RULE_ORDER if c in set(r.codes)]
    assert len(set(r.codes)) == len(r.codes)
    assert {
        "bot_author",
        "edited",
        "reanchored",
        "repo_changed",
        "automatic_request_changes",
        "meta_signal",
        "findings_block_approve",
        "facts_unbound",
    } <= set(r.codes)


def test_every_failing_rule_is_reported_not_just_the_first() -> None:
    f = facts(edited=True, reanchored=True)
    assert codes(f) == ("reanchored", "edited")


def test_file_order_does_not_change_result() -> None:
    files = [
        ff("src/a.py"),
        ff(".github/x.yml"),
        ff("docs/r.md"),
        ff("n.py", "renamed", previous_path="Makefile"),
    ]
    base = codes(facts(tier=tier_facts(files=files, changed_files=4)), a="approve")
    rnd = random.Random(7)
    for _ in range(20):
        shuffled = files[:]
        rnd.shuffle(shuffled)
        got = codes(facts(tier=tier_facts(files=shuffled, changed_files=4)), a="approve")
        assert got == base


def test_input_is_not_mutated() -> None:
    m = good_meta()
    before = copy.deepcopy(m)
    check_hard_rules(facts(meta=m), cfg(), "approve")
    assert m == before


# --- properties: totality, monotonicity --------------------------------------------------------

_JUNK: list[Any] = [
    None,
    True,
    False,
    0,
    -1,
    10**30,
    "",
    "x",
    "\ud800",
    b"b",
    [],
    {},
    [None],
    {"a": 1},
    1.5,
    float("nan"),
    MISSING,
    (),
    ["checks_x", 3],
    object(),
]


def _junk_facts(rnd: random.Random) -> HardRuleFacts:
    kw: dict[str, Any] = {}
    for fld in dataclasses.fields(HardRuleFacts):
        if fld.name == "tier":
            continue
        if rnd.random() < 0.5:
            kw[fld.name] = rnd.choice(_JUNK)
    tkw: dict[str, Any] = {}
    for fld in dataclasses.fields(TierFacts):
        if rnd.random() < 0.5:
            tkw[fld.name] = rnd.choice(_JUNK)
    if rnd.random() < 0.5:
        tkw["files"] = rnd.choice([[rnd.choice(_JUNK)], [ff(rnd.choice(_JUNK))], None, "x", 5])
    return facts(tier=TierFacts(**tkw), **kw)


def test_total_on_junk_facts() -> None:
    rnd = random.Random(1234)
    c = cfg()
    for i in range(400):
        f = _junk_facts(rnd)
        for a in ("post", "approve"):
            r = check_hard_rules(f, c, a)  # type: ignore[arg-type]
            assert set(r.codes) <= set(h.HARD_RULE_CODES), i
            assert r.codes == h.canonical_codes(r.codes)


def test_junk_never_passes_unless_everything_is_clean() -> None:
    # A passing result needs a fully valid fact set: replacing any one fact by junk blocks it.
    base = facts()
    c = cfg()
    assert check_hard_rules(base, c, "approve").blocked is False
    for fld in dataclasses.fields(HardRuleFacts):
        if fld.name in {"tier", "me_login", "author_login"}:
            continue  # the logins only matter when an account id is missing
        for junk in (None, MISSING, 5, [], object(), "\x00"):
            if junk is None and fld.name in {"me_account_id", "author_account_id"}:
                continue  # a missing id falls back to the logins (ids, else logins)
            r = check_hard_rules(dataclasses.replace(base, **{fld.name: junk}), c, "approve")
            assert r.blocked, (fld.name, junk)


def _w_ci(f: HardRuleFacts) -> HardRuleFacts:
    return dataclasses.replace(f, tier=dataclasses.replace(f.tier, ci_state="failing"))


def _w_files(f: HardRuleFacts) -> HardRuleFacts:
    t = dataclasses.replace(f.tier, files=[ff("Makefile"), ff("src/a.py")])
    return dataclasses.replace(f, tier=t)


def _w_assoc(f: HardRuleFacts) -> HardRuleFacts:
    return dataclasses.replace(f, tier=dataclasses.replace(f.tier, author_association="NONE"))


_WORSEN: list[Any] = [
    _w_ci,
    _w_files,
    _w_assoc,
    lambda f: dataclasses.replace(f, author_is_bot=True),
    lambda f: dataclasses.replace(f, author_account_id="999"),
    lambda f: dataclasses.replace(f, edited=True),
    lambda f: dataclasses.replace(f, reanchored=True),
    lambda f: dataclasses.replace(f, head_sha=OTHER),
    lambda f: dataclasses.replace(f, base_ref="x"),
    lambda f: dataclasses.replace(f, ci_head_sha=OTHER),
    lambda f: dataclasses.replace(f, files_head_sha=None),
    lambda f: dataclasses.replace(f, repo="other"),
    lambda f: dataclasses.replace(f, event="request_changes"),
    lambda f: dataclasses.replace(f, meta=meta_with(head_moved=True)),
    lambda f: dataclasses.replace(f, snapshot_complete=False),
]


def test_adding_blockers_never_unblocks() -> None:
    rnd = random.Random(99)
    c = cfg()
    for _ in range(200):
        muts = rnd.sample(_WORSEN, rnd.randint(0, len(_WORSEN)))
        extra = rnd.choice(_WORSEN)
        for a in ("post", "approve"):
            f1 = facts()
            for m in muts:
                f1 = m(f1)
            f2 = extra(f1)
            r1 = check_hard_rules(f1, c, a)  # type: ignore[arg-type]
            r2 = check_hard_rules(f2, c, a)  # type: ignore[arg-type]
            if r1.blocked:
                assert r2.blocked
            assert r2.blocked  # every mutation is a real blocker
            assert set(r1.codes) <= set(r2.codes)


def test_each_single_blocker_blocks_alone() -> None:
    for m in _WORSEN:
        assert check_hard_rules(m(facts()), cfg(), "post").blocked


def test_approve_blocks_whenever_post_blocks() -> None:
    rnd = random.Random(5)
    c = cfg()
    for _ in range(200):
        f = facts()
        for m in rnd.sample(_WORSEN, rnd.randint(0, 4)):
            f = m(f)
        p = check_hard_rules(f, c, "post")
        a = check_hard_rules(f, c, "approve")
        assert set(p.codes) <= set(a.codes)


# --- exception injection ------------------------------------------------------------------------


@pytest.mark.parametrize("exc", [MemoryError, RecursionError, RuntimeError, ZeroDivisionError])
def test_internal_exception_gives_every_hard_rule_code(
    monkeypatch: pytest.MonkeyPatch, exc: type[Exception]
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise exc("injected")

    monkeypatch.setattr(h, "compute_tier", boom)
    for a in ("post", "approve"):
        r = check_hard_rules(facts(), cfg(), a)  # type: ignore[arg-type]
        assert r.codes == h.HARD_RULE_CODES and r.blocked


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_base_exceptions_propagate(
    monkeypatch: pytest.MonkeyPatch, exc: type[BaseException]
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise exc()

    monkeypatch.setattr(h, "compute_tier", boom)
    with pytest.raises(exc):
        check_hard_rules(facts(), cfg(), "post")


# --- baseline clean, and each rule code by one minimal mutation ---------------------------------


def _lines_100() -> TierFacts:
    return tier_facts(
        additions=100, deletions=0, changed_files=1, files=[ff(additions=100, deletions=0)]
    )


# code -> (facts, config, the actions in which the mutation must raise it)
_MINIMAL: dict[str, tuple[HardRuleFacts, HardRuleConfig, tuple[str, ...]]] = {
    "own_pr": (facts(author_account_id="999"), cfg(), ("post", "approve")),
    "bot_author": (facts(author_is_bot=True), cfg(), ("post", "approve")),
    "ci_not_passing": (facts(tier=tier_facts(ci_state="failing")), cfg(), ("post", "approve")),
    "off_limits": (
        facts(tier=tier_facts(files=[ff("Makefile")], changed_files=1)),
        cfg(),
        ("post", "approve"),
    ),
    "tier_too_high": (facts(tier=_lines_100()), cfg(max_post_tier=0), ("post", "approve")),
    "author_rule": (
        facts(),
        cfg(authors={"github.com:12345": {"auto_post": False}}),
        ("post", "approve"),
    ),
    "meta_signal": (facts(meta=meta_with(head_moved=True)), cfg(), ("post", "approve")),
    "head_moved_since_draft": (facts(head_sha=OTHER), cfg(), ("post", "approve")),
    "reanchored": (facts(reanchored=True), cfg(), ("post", "approve")),
    "edited": (facts(edited=True), cfg(), ("post", "approve")),
    "facts_unbound": (facts(show_complete=False), cfg(), ("post", "approve")),
    "repo_changed": (facts(round_repo="github.com/o/other"), cfg(), ("post", "approve")),
    "findings_block_approve": (
        facts(meta=meta_with(verdict="comment")),
        cfg(),
        ("approve",),
    ),
    "automatic_request_changes": (facts(event="request_changes"), cfg(), ("post", "approve")),
    "approve_path_not_allowed": (
        facts(tier=tier_facts(files=[ff("docs/a.md")], changed_files=1)),
        cfg(),
        ("approve",),
    ),
    "approve_author_not_trusted": (facts(author_account_id="777"), cfg(), ("approve",)),
}


def test_minimal_mutation_table_covers_every_hard_rule_code() -> None:
    assert set(_MINIMAL) == set(h.HARD_RULE_CODES)


@pytest.mark.parametrize("code", h.HARD_RULE_CODES)
def test_baseline_is_clean_and_one_mutation_raises_each_code(code: str) -> None:
    for a in ("post", "approve"):
        assert check_hard_rules(facts(), cfg(), a).codes == ()  # type: ignore[arg-type]
    f, c, actions = _MINIMAL[code]
    for a in ("post", "approve"):
        got = check_hard_rules(f, c, a).codes  # type: ignore[arg-type]
        assert (code in got) == (a in actions), (code, a, got)


# --- seeded randomized monotonicity -------------------------------------------------------------


def _meta_set(f: HardRuleFacts, key: str, value: Any) -> HardRuleFacts:
    """Set one top-level meta key on a copy (so meta mutations compose instead of replacing)."""
    return dataclasses.replace(f, meta={**f.meta, key: value})  # type: ignore[dict-item]


_ADD_RISK: list[Any] = [
    *(m for m in _WORSEN if m not in _WORSEN[13:14]),  # the whole-meta replacement
    lambda f: _meta_set(f, "head_moved", True),
    lambda f: _meta_set(f, "risk", "high"),
    lambda f: dataclasses.replace(f, tier=dataclasses.replace(f.tier, model_risk="medium")),
    lambda f: dataclasses.replace(f, show_complete=False),
    lambda f: dataclasses.replace(f, author_login="mallory"),
    lambda f: dataclasses.replace(f, host="gitlab.example"),
    lambda f: dataclasses.replace(f, tier=dataclasses.replace(f.tier, additions=400)),
    lambda f: dataclasses.replace(f, author_is_bot=None),
    lambda f: _meta_set(f, "verdict", "comment"),
    lambda f: dataclasses.replace(f, tier=dataclasses.replace(f.tier, files_complete=False)),
]


def test_seeded_adding_risk_never_removes_a_code_and_approve_is_superset() -> None:
    rnd = random.Random(20261128)
    for c in (cfg(), cfg(max_post_tier=3, max_approve_tier=3), cfg(max_post_tier=0)):
        for _ in range(300):
            f1 = facts()
            for m in rnd.sample(_ADD_RISK, rnd.randint(0, 5)):
                f1 = m(f1)
            f2 = rnd.choice(_ADD_RISK)(f1)
            for a in ("post", "approve"):
                r1 = set(check_hard_rules(f1, c, a).codes)  # type: ignore[arg-type]
                r2 = set(check_hard_rules(f2, c, a).codes)  # type: ignore[arg-type]
                assert r1 <= r2, (a, r1 - r2)
            p = set(check_hard_rules(f2, c, "post").codes)
            ap = set(check_hard_rules(f2, c, "approve").codes)
            assert p <= ap


# --- LoadedConfig.for_repo -> from_settings -----------------------------------------------------


def test_from_settings_on_loaded_config_for_repo(tmp_path: Any) -> None:
    from review_watch.config import load_config

    d = tmp_path / "conf"
    d.mkdir(mode=0o700)
    d.chmod(0o700)
    path = d / "config.yaml"
    path.write_text(
        "hosts: [git.example.com]\n"
        "off_limits: [internal/**]\n"
        "auto_approve: {trusted_author_ids: ['git.example.com:123']}\n"
        "repos:\n"
        "  git.example.com/o/r:\n"
        "    max_post_tier: 0\n"
        "    auto_post: {enabled: true, policy: p}\n"
        "    auto_approve: {enabled: true, policy: p, paths: ['pkg/**']}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    loaded = load_config(path, env={})
    s = loaded.for_repo("git.example.com/o/r")
    c = HardRuleConfig.from_settings(s, [], ["git.example.com:123"], authors={})
    assert c.max_post_tier == 0 and c.max_approve_tier == 0
    assert [g.pattern for g in c.approve_paths] == ["pkg/**"]
    assert "internal/**" in [g.pattern for g in c.tiers.off_limits]
    f = facts(
        tier=tier_facts(files=[ff("pkg/x.py")], changed_files=1),
        host="git.example.com",
        author_account_id="123",
    )
    assert "approve_path_not_allowed" not in codes(f, c, "approve")
    assert "approve_author_not_trusted" not in codes(f, c, "approve")
    other = HardRuleConfig.from_settings(loaded.for_repo("git.example.com/o/x"), [], [], authors={})
    assert other.max_post_tier == 1 and other.approve_paths == ()
