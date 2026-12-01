"""Skip rules (docs/interface.md, Skip rules): pure facts in, one decision out.

The golden table has one test per ``skip_reason`` row. The property tests pin determinism,
order independence, totality and monotonicity (adding a skip signal never un-skips)."""

from __future__ import annotations

import dataclasses
import json
import random
import re
from pathlib import Path
from typing import Any

import pytest

from review_watch import authorkeys, discover, skiprules, snapshots
from review_watch import config as cfgmod
from review_watch.skiprules import (
    MISSING,
    MyRequest,
    SkipConfig,
    SkipDecision,
    SkipFacts,
    decide,
    facts_from_taken,
)

ROOT = Path(__file__).resolve().parent.parent
GH = "github.com"
GL = "gitlab.com"


def cfg(**kw: Any) -> SkipConfig:
    base: dict[str, Any] = {
        "external_authors": "skip",
        "trusted_authors": [],
        "trusted_author_ids": [],
        "authors": {},
    }
    base.update(kw)
    return SkipConfig.from_strings(**base)


def facts(**kw: Any) -> SkipFacts:
    """A clean GitHub PR by a MEMBER: nothing skips it. Keywords override."""
    base: dict[str, Any] = {
        "current": True,
        "complete": True,
        "incomplete": (),
        "backend": "github",
        "host": GH,
        "draft": False,
        "author_id": "1001",
        "author_login": "alice",
        "author_is_bot": False,
        "author_is_me": False,
        "author_association": "MEMBER",
        "head_is_fork": False,
        "has_round": False,
        "request": MyRequest(state="outstanding", requested_at="2026-10-02T08:00:00Z"),
        "i_reviewed": False,
    }
    base.update(kw)
    return SkipFacts(**base)


def gitlab(**kw: Any) -> SkipFacts:
    base: dict[str, Any] = {
        "backend": "gitlab",
        "host": GL,
        "author_association": None,
        "request": MyRequest(state="outstanding", requested_at=None),
        "i_reviewed": MISSING,
    }
    base.update(kw)
    return facts(**base)


def skipped(d: SkipDecision, reason: str) -> None:
    assert (d.outcome, d.reason) == ("skip", reason), d


# --- golden table: one test per skip_reason row ----------------------------------------------


def test_clean_pr_is_open() -> None:
    d = decide(facts(), cfg())
    assert (d.outcome, d.reason, d.permanent, d.why) == ("open", None, False, None)


def test_golden_draft() -> None:
    d = decide(facts(draft=True), cfg())
    skipped(d, "draft")
    assert not d.permanent


def test_golden_bot_author() -> None:
    d = decide(facts(author_is_bot=True), cfg())
    skipped(d, "bot_author")
    assert d.permanent


@pytest.mark.parametrize("unknown", [None, MISSING, "false", 0, 1, "yes"])
def test_golden_bot_unknown(unknown: object) -> None:
    d = decide(facts(author_is_bot=unknown), cfg())
    skipped(d, "bot_unknown")
    assert d.permanent


def test_golden_own_pr() -> None:
    d = decide(facts(author_is_me=True), cfg())
    skipped(d, "own_pr")
    assert d.permanent


def test_golden_author_external() -> None:
    d = decide(facts(author_association="CONTRIBUTOR"), cfg())
    skipped(d, "author_external")
    assert not d.permanent


def test_golden_already_reviewed_github() -> None:
    f = facts(request=MyRequest("outstanding", None), i_reviewed=True)
    skipped(decide(f, cfg()), "already_reviewed")


def test_golden_already_reviewed_gitlab() -> None:
    f = gitlab(head_is_fork=False, request=MyRequest("reviewed", None))
    d = decide(f, cfg())
    skipped(d, "already_reviewed")
    assert not d.permanent


def test_golden_hook_veto_is_never_decided_here() -> None:
    """``hook_veto`` is the pre-round hook's decision, not a fact rule: ``decide`` never gives it
    and an ``open`` result never clears one (seam for the round-creation step)."""
    assert "hook_veto" in snapshots.SKIP_REASONS
    assert "hook_veto" not in skiprules.DECIDED_REASONS
    assert skiprules.DECIDED_REASONS | {"hook_veto"} == snapshots.SKIP_REASONS


def test_the_table_order_and_permanence_equal_the_interface() -> None:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("### Skip rules", 1)[1].split("\n### ", 1)[0]
    rows = [
        [c.strip() for c in line.strip().strip("|").split("|")]
        for line in section.splitlines()
        if line.startswith("| `") and not line.startswith("| `skip_reason`")
    ]
    order = [r[0].strip("`") for r in rows]
    assert tuple(order) == skiprules.RULE_ORDER
    never = {r[0].strip("`") for r in rows if r[2] == "never"}
    assert never == set(snapshots.PERMANENT_SKIPS)
    assert snapshots.PERMANENT_SKIPS == skiprules.PERMANENT_SKIPS


# --- precedence: table order, first that applies ----------------------------------------------


def test_draft_wins_over_every_later_rule() -> None:
    f = facts(
        draft=True,
        author_is_bot=True,
        author_is_me=True,
        author_association="NONE",
        i_reviewed=True,
        request=MyRequest("outstanding", None),
    )
    skipped(decide(f, cfg()), "draft")


def test_bot_wins_over_own_external_and_reviewed() -> None:
    f = facts(author_is_bot=True, author_is_me=True, author_association="NONE")
    skipped(decide(f, cfg()), "bot_author")
    f = facts(author_is_bot=None, author_is_me=True, author_association="NONE")
    skipped(decide(f, cfg()), "bot_unknown")


def test_own_pr_wins_over_external_and_reviewed() -> None:
    f = facts(
        author_is_me=True,
        author_association="NONE",
        i_reviewed=True,
        request=MyRequest("outstanding", None),
    )
    skipped(decide(f, cfg()), "own_pr")


def test_external_wins_over_already_reviewed() -> None:
    f = facts(author_association="NONE", i_reviewed=True, request=MyRequest("outstanding", None))
    skipped(decide(f, cfg()), "author_external")


# --- author_external ---------------------------------------------------------------------------


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_github_belonging_associations_start(assoc: str) -> None:
    assert decide(facts(author_association=assoc), cfg()).outcome == "open"


@pytest.mark.parametrize(
    "assoc",
    [
        "CONTRIBUTOR",
        "FIRST_TIME_CONTRIBUTOR",
        "FIRST_TIMER",
        "MANNEQUIN",
        "NONE",
        "member",
        "Owner",
        " MEMBER",
        "MEMBER ",
        "MEMBER\n",
        "MEMBER\x00",
        "MÉMBER",
        "",
        "COLLABORATOR,OWNER",
        None,
        MISSING,
        7,
        True,
        ["MEMBER"],
    ],
)
def test_github_anything_else_is_external_including_null_and_junk(assoc: object) -> None:
    skipped(decide(facts(author_association=assoc), cfg()), "author_external")


def test_github_null_association_is_not_gitlab_semantics() -> None:
    """A null association on GitHub is not the GitLab path: a same-repo head does not help."""
    skipped(decide(facts(author_association=None, head_is_fork=False), cfg()), "author_external")


def test_gitlab_same_project_starts_fork_is_external() -> None:
    assert decide(gitlab(head_is_fork=False), cfg()).outcome == "open"
    skipped(decide(gitlab(head_is_fork=True), cfg()), "author_external")


@pytest.mark.parametrize("fork", [None, MISSING, "false", 0, 1])
def test_gitlab_unknown_fork_is_external(fork: object) -> None:
    skipped(decide(gitlab(head_is_fork=fork), cfg()), "author_external")


@pytest.mark.parametrize("assoc", ["MEMBER", "OWNER", MISSING, "NONE"])
def test_gitlab_with_a_non_null_association_is_contradictory_and_external(assoc: object) -> None:
    skipped(decide(gitlab(head_is_fork=False, author_association=assoc), cfg()), "author_external")


@pytest.mark.parametrize("backend", [None, MISSING, "gitea", "GitHub", "", 3])
def test_unknown_backend_is_external(backend: object) -> None:
    skipped(decide(facts(backend=backend), cfg()), "author_external")


def test_trusted_id_starts_on_github_and_gitlab() -> None:
    c = cfg(trusted_author_ids=[f"{GH}:1001", f"{GL}:77"])
    assert decide(facts(author_association="NONE"), c).outcome == "open"
    f = gitlab(author_id="77", head_is_fork=True)
    assert decide(f, c).outcome == "open"


def test_trusted_id_is_host_qualified_and_exact() -> None:
    c = cfg(trusted_author_ids=[f"{GH}:1001"])
    # the same account id on another host is another account
    skipped(decide(facts(host="ghe.example.test", author_association="NONE"), c), "author_external")
    # no prefix, suffix, case or whitespace tolerance
    for aid in ("100", "10010", " 1001", "1001 ", "1001\n", "１００１"):
        skipped(decide(facts(author_id=aid, author_association="NONE"), c), "author_external")
    c2 = cfg(trusted_author_ids=[f"{GH}:AbC"])
    skipped(decide(facts(author_id="abc", author_association="NONE"), c2), "author_external")
    assert decide(facts(author_id="AbC", author_association="NONE"), c2).outcome == "open"


def test_trusted_id_does_not_match_across_the_host_id_boundary() -> None:
    # host "a" with id "b:c" must not be confused with an entry for host "a:b" and id "c"
    c = cfg(trusted_author_ids=["a:b:c"])
    assert decide(facts(host="a", author_id="b:c", author_association="NONE"), c).outcome == "open"
    skipped(
        decide(facts(host="a:b", author_id="c", author_association="NONE"), c), "author_external"
    )


@pytest.mark.parametrize("host", [None, MISSING, "", 5, "gi:thub.com", "a/b"])
def test_unknown_or_ambiguous_host_is_never_trusted_by_id(host: object) -> None:
    c = cfg(trusted_author_ids=[f"{GH}:1001", "a:b"])
    skipped(decide(facts(host=host, author_association="NONE"), c), "author_external")


def test_trusted_login_starts_and_folds_ascii_case_only() -> None:
    c = cfg(trusted_authors=["Alice"])
    assert decide(facts(author_login="alice", author_association="NONE"), c).outcome == "open"
    assert decide(facts(author_login="ALICE", author_association="NONE"), c).outcome == "open"
    skipped(decide(facts(author_login="alicé", author_association="NONE"), c), "author_external")
    # the Kelvin sign and the dotless i fold to ASCII under Unicode folding: never here
    c2 = cfg(trusted_authors=["kim", "iris"])
    for login in ("Kim", "ıris"):
        skipped(decide(facts(author_login=login, author_association="NONE"), c2), "author_external")


@pytest.mark.parametrize(
    "login", ["alice ", " alice", "alice\n", "ali​ce", "alice\x00", "al ice", "", None, MISSING, 5]
)
def test_trusted_login_needs_the_exact_raw_login(login: object) -> None:
    c = cfg(trusted_authors=["alice"])
    skipped(decide(facts(author_login=login, author_association="NONE"), c), "author_external")


@pytest.mark.parametrize("aid", [None])
def test_null_author_id_is_external_even_for_a_trusted_login_or_association(
    aid: object,
) -> None:
    c = cfg(trusted_authors=["alice"], trusted_author_ids=[f"{GH}:1001"])
    skipped(decide(facts(author_id=aid, author_association="OWNER"), c), "author_external")
    skipped(decide(facts(author_id=aid, author_association="NONE"), c), "author_external")


def test_trusted_entries_do_not_lift_other_skips() -> None:
    c = cfg(trusted_authors=["alice"], trusted_author_ids=[f"{GH}:1001"])
    skipped(decide(facts(draft=True), c), "draft")
    skipped(decide(facts(author_is_bot=True), c), "bot_author")
    skipped(decide(facts(author_is_me=True), c), "own_pr")


def test_review_mode_removes_only_the_external_rule() -> None:
    c = cfg(external_authors="review")
    assert decide(facts(author_association="NONE"), c).outcome == "open"
    assert decide(facts(author_association=MISSING), c).outcome == "open"
    skipped(decide(facts(author_association="NONE", draft=True), c), "draft")
    skipped(decide(facts(author_is_bot=None), c), "bot_unknown")
    skipped(decide(facts(author_is_me=True), c), "own_pr")
    f = facts(author_association="NONE", request=MyRequest("outstanding", None), i_reviewed=True)
    skipped(decide(f, c), "already_reviewed")


def test_config_rejects_unknown_modes_and_bad_entries() -> None:
    for mode in ("Skip", "REVIEW", "", None, "off", True):
        with pytest.raises(ValueError):
            cfg(external_authors=mode)
    for bad in ("", "a b", "x\n", 5, None):
        with pytest.raises(ValueError):
            cfg(trusted_authors=[bad])
    for bad in ("1001", f"{GH}:", ":1001", f"{GH}:1001\n", "GitHub.com:1", 5, None):
        with pytest.raises(ValueError):
            cfg(trusted_author_ids=[bad])
    with pytest.raises(ValueError):
        cfg(trusted_authors="alice")


def test_config_grammar_is_the_config_modules_grammar() -> None:
    assert skiprules._LOGIN is cfgmod._LOGIN
    assert skiprules.is_account_key is authorkeys.is_account_key
    assert cfgmod._ACCOUNT_ID is authorkeys.ACCOUNT_KEY


def test_config_from_settings() -> None:
    s = cfgmod.Settings.model_validate(
        {
            "hosts": [GH],
            "start": {"external_authors": "review"},
            "tiers": {"trusted_authors": ["Bob"]},
            "auto_approve": {"trusted_author_ids": [f"{GH}:5"]},
        }
    )
    c = SkipConfig.from_settings(s)
    assert c.external_authors == "review"
    assert c.trusted_authors == frozenset({"bob"})
    assert c.trusted_author_ids == frozenset({f"{GH}:5"})
    d = SkipConfig.from_settings(cfgmod.Settings.model_validate({"hosts": [GH]}))
    assert d.external_authors == "skip"


def test_fingerprint_changes_with_each_trust_input_and_not_with_order() -> None:
    a = cfg(trusted_authors=["a", "b"], trusted_author_ids=[f"{GH}:1", f"{GH}:2"])
    b = cfg(trusted_authors=["B", "a"], trusted_author_ids=[f"{GH}:2", f"{GH}:1"])
    assert a.fingerprint() == b.fingerprint()
    others = [
        cfg(trusted_authors=["a"], trusted_author_ids=[f"{GH}:1", f"{GH}:2"]),
        cfg(trusted_authors=["a", "b"], trusted_author_ids=[f"{GH}:1"]),
        cfg(
            external_authors="review",
            trusted_authors=["a", "b"],
            trusted_author_ids=[f"{GH}:1", f"{GH}:2"],
        ),
    ]
    assert len({o.fingerprint() for o in others} | {a.fingerprint()}) == 4


# --- bot, own PR -------------------------------------------------------------------------------


@pytest.mark.parametrize("v", [None, MISSING, "x", 2])
def test_unknown_own_identity_is_undecided_never_open(v: object) -> None:
    d = decide(facts(author_is_me=v), cfg())
    assert (d.outcome, d.why) == ("undecided", "identity_unknown")


# --- already_reviewed --------------------------------------------------------------------------


def test_github_needs_both_a_null_requested_at_and_my_review() -> None:
    c = cfg()
    assert (
        decide(facts(request=MyRequest("outstanding", None), i_reviewed=False), c).outcome == "open"
    )
    f = facts(request=MyRequest("outstanding", "2026-10-02T08:00:00Z"), i_reviewed=True)
    assert decide(f, c).outcome == "open"


def test_github_request_state_alone_does_not_decide() -> None:
    f = facts(request=MyRequest("reviewed", "2026-10-02T08:00:00Z"), i_reviewed=False)
    assert decide(f, cfg()).outcome == "open"


def test_gitlab_outstanding_is_not_reviewed_even_if_a_comment_exists() -> None:
    f = gitlab(head_is_fork=False, request=MyRequest("outstanding", None), i_reviewed=True)
    assert decide(f, cfg()).outcome == "open"


def test_no_request_entry_for_an_item_with_no_round_is_undecided() -> None:
    # the listing showed a request the snapshot does not show: read again next cycle
    for f in (facts(request=None, i_reviewed=True), gitlab(head_is_fork=False, request=None)):
        d = decide(f, cfg())
        assert (d.outcome, d.why) == ("undecided", "request_not_in_snapshot")
    # with a round the request entry is not read at all
    assert decide(facts(request=None, has_round=True), cfg()).outcome == "open"
    assert decide(gitlab(head_is_fork=False, request=None, has_round=True), cfg()).outcome == "open"


def test_an_item_with_a_round_is_never_already_reviewed() -> None:
    f = facts(request=MyRequest("outstanding", None), i_reviewed=True, has_round=True)
    assert decide(f, cfg()).outcome == "open"
    f = gitlab(head_is_fork=False, request=MyRequest("reviewed", None), has_round=True)
    assert decide(f, cfg()).outcome == "open"


def test_unreadable_review_facts_are_undecided_not_open_when_they_matter() -> None:
    d = decide(facts(request=MyRequest("outstanding", None), i_reviewed=MISSING), cfg())
    assert (d.outcome, d.why) == ("undecided", "already_reviewed_unknown")
    d = decide(facts(request=MISSING), cfg())
    assert (d.outcome, d.why) == ("undecided", "already_reviewed_unknown")
    d = decide(gitlab(head_is_fork=False, request=MyRequest("weird", None)), cfg())
    assert (d.outcome, d.why) == ("undecided", "already_reviewed_unknown")
    d = decide(facts(request=MyRequest("outstanding", 5), i_reviewed=True), cfg())
    assert (d.outcome, d.why) == ("undecided", "already_reviewed_unknown")


def test_unknown_review_facts_do_not_matter_when_a_round_exists_or_the_pr_is_withdrawn() -> None:
    assert (
        decide(facts(request=MISSING, i_reviewed=MISSING, has_round=True), cfg()).outcome == "open"
    )
    assert decide(facts(request=None, i_reviewed=MISSING, has_round=True), cfg()).outcome == "open"
    # an earlier rule still decides
    skipped(decide(facts(draft=True, request=MISSING), cfg()), "draft")


def test_incomplete_reviews_makes_no_already_reviewed_decision() -> None:
    f = facts(incomplete=("reviews",), complete=False, request=MyRequest("outstanding", None))
    d = decide(f, cfg())
    assert (d.outcome, d.why) == ("undecided", "already_reviewed_unknown")
    # but the other rules decide as ever
    skipped(decide(dataclasses.replace(f, author_association="NONE"), cfg()), "author_external")
    skipped(decide(dataclasses.replace(f, draft=True), cfg()), "draft")


def test_incomplete_reviews_on_gitlab_is_irrelevant() -> None:
    f = gitlab(head_is_fork=False, incomplete=("reviews",), complete=False)
    assert decide(f, cfg()).outcome == "open"


def test_incomplete_review_requests_decides_nothing() -> None:
    for over in ({}, {"draft": True}, {"author_is_bot": True}, {"author_association": "NONE"}):
        f = facts(incomplete=("review_requests",), complete=False, **over)
        d = decide(f, cfg())
        assert (d.outcome, d.why, d.reason) == ("undecided", "review_requests_incomplete", None)


# --- currency, completeness, permanence --------------------------------------------------------


def test_a_snapshot_that_is_not_current_decides_nothing() -> None:
    for over in ({}, {"draft": True}, {"author_is_bot": True}, {"author_is_me": True}):
        d = decide(facts(current=False, **over), cfg())
        assert (d.outcome, d.why) == ("undecided", "snapshot_not_current")


@pytest.mark.parametrize("current", [None, 1, "yes", MISSING])
def test_current_must_be_exactly_true(current: object) -> None:
    assert decide(facts(current=current), cfg()).outcome == "undecided"


@pytest.mark.parametrize(
    "over, reason",
    [
        ({"author_is_bot": True}, "bot_author"),
        ({"author_is_bot": None}, "bot_unknown"),
        ({"author_is_me": True}, "own_pr"),
    ],
)
def test_a_permanent_skip_needs_a_complete_snapshot(over: dict[str, Any], reason: str) -> None:
    d = decide(facts(**over), cfg())
    skipped(d, reason)
    assert d.permanent
    d = decide(facts(complete=False, incomplete=("ci",), **over), cfg())
    assert (d.outcome, d.why, d.permanent) == ("undecided", "incomplete_snapshot", False)


def test_non_permanent_skips_are_decided_from_an_incomplete_snapshot() -> None:
    inc = {"complete": False, "incomplete": ("ci",)}
    skipped(decide(facts(draft=True, **inc), cfg()), "draft")
    skipped(decide(facts(author_association="NONE", **inc), cfg()), "author_external")
    assert decide(facts(**inc), cfg()).outcome == "open"


@pytest.mark.parametrize("complete", [None, 1, "true", MISSING])
def test_complete_must_be_exactly_true_for_a_permanent_skip(complete: object) -> None:
    d = decide(facts(author_is_bot=True, complete=complete), cfg())
    assert (d.outcome, d.why) == ("undecided", "incomplete_snapshot")


def test_complete_true_with_a_non_empty_incomplete_list_is_contradictory() -> None:
    d = decide(facts(author_is_bot=True, complete=True, incomplete=("ci",)), cfg())
    assert d.outcome == "undecided"


@pytest.mark.parametrize("draft", [None, MISSING, 0, 1, "false"])
def test_unknown_draft_is_undecided(draft: object) -> None:
    d = decide(facts(draft=draft), cfg())
    assert (d.outcome, d.why) == ("undecided", "draft_unknown")


@pytest.mark.parametrize("inc", ["reviews", None, 5, ("a", 1), MISSING, ["ci"]])
def test_malformed_incomplete_is_undecided(inc: object) -> None:
    d = decide(facts(incomplete=inc), cfg())
    assert (d.outcome, d.why) == ("undecided", "facts_invalid")


def test_has_round_must_be_a_bool() -> None:
    for v in (None, MISSING, 0, "no"):
        d = decide(facts(has_round=v), cfg())
        assert (d.outcome, d.why) == ("undecided", "facts_invalid")


def test_decision_invariants_are_enforced() -> None:
    with pytest.raises(ValueError):
        SkipDecision("open", reason="draft")
    with pytest.raises(ValueError):
        SkipDecision("skip", reason=None)
    with pytest.raises(ValueError):
        SkipDecision("skip", reason="hook_veto")
    with pytest.raises(ValueError):
        SkipDecision("skip", reason="draft", permanent=True)
    with pytest.raises(ValueError):
        SkipDecision("skip", reason="bot_author", permanent=False)
    with pytest.raises(ValueError):
        SkipDecision("undecided", why=None)
    with pytest.raises(ValueError):
        SkipDecision("undecided", why="because")
    with pytest.raises(ValueError):
        SkipDecision("open", why="facts_invalid")
    with pytest.raises(ValueError):
        SkipDecision("maybe")


# --- totality and junk -------------------------------------------------------------------------


def test_junk_facts_object_and_junk_config_never_raise_and_never_open() -> None:
    for junk in (None, 5, "x", object(), {}, [], facts):
        d = decide(junk, cfg())  # type: ignore[arg-type]
        assert (d.outcome, d.why) == ("undecided", "facts_invalid")
    d = decide(facts(), None)  # type: ignore[arg-type]
    assert d.outcome == "undecided"


class _Hostile:
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("boom")

    def __hash__(self) -> int:
        raise RuntimeError("boom")

    def __bool__(self) -> bool:
        raise RuntimeError("boom")


@pytest.mark.parametrize(
    "field",
    [
        "draft",
        "author_id",
        "author_login",
        "author_is_bot",
        "author_is_me",
        "author_association",
        "head_is_fork",
        "host",
        "backend",
        "request",
        "i_reviewed",
        "incomplete",
        "complete",
        "current",
        "has_round",
    ],
)
def test_hostile_values_in_any_field_never_raise_and_never_open(field: str) -> None:
    c = cfg(trusted_authors=["alice"])
    # on an external-looking author a hostile value can only ever create trust: it never does
    trust = {"author_login", "author_association", "head_is_fork", "host", "backend", "author_id"}
    if field in trust:
        over: dict[str, Any] = {"author_login": "mallory", "author_association": "NONE"}
        over[field] = _Hostile()
        assert decide(facts(**over), c).outcome != "open"
    # on a clean PR a hostile value never raises; it only may be irrelevant to the clean outcome
    d = decide(facts(**{field: _Hostile()}), c)
    irrelevant = {"head_is_fork", "host", "i_reviewed", "complete", "author_login"}
    assert d.outcome != "open" or field in irrelevant | {"author_association"}


def _random_facts(rng: random.Random) -> SkipFacts:
    pick = rng.choice
    values: dict[str, list[object]] = {
        "current": [True, True, True, False],
        "complete": [True, True, False],
        "incomplete": [(), (), ("ci",), ("reviews",), ("review_requests",)],
        "backend": ["github", "gitlab", "github", None, "other"],
        "host": [GH, GL, "ghe.example.test", None],
        "draft": [False, False, True, None],
        "author_id": ["1001", "77", "x:y", None, ""],
        "author_login": ["alice", "Bob", "mallory", None, "a b"],
        "author_is_bot": [False, False, True, None],
        "author_is_me": [False, False, True, None],
        "author_association": [
            "OWNER",
            "MEMBER",
            "COLLABORATOR",
            "CONTRIBUTOR",
            "NONE",
            None,
            MISSING,
        ],
        "head_is_fork": [False, True, None],
        "has_round": [False, False, True],
        "request": [
            None,
            MISSING,
            MyRequest("outstanding", None),
            MyRequest("outstanding", "2026-10-02T08:00:00Z"),
            MyRequest("reviewed", None),
        ],
        "i_reviewed": [False, True, MISSING],
    }
    return SkipFacts(**{k: pick(v) for k, v in values.items()})


def _random_cfg(rng: random.Random) -> SkipConfig:
    return cfg(
        external_authors=rng.choice(["skip", "skip", "review"]),
        trusted_authors=rng.sample(["alice", "bob", "carol"], rng.randint(0, 2)),
        trusted_author_ids=rng.sample([f"{GH}:1001", f"{GL}:77", f"{GH}:5"], rng.randint(0, 2)),
    )


def test_decide_is_deterministic_and_total_over_random_facts() -> None:
    rng = random.Random(14)
    for _ in range(3000):
        f, c = _random_facts(rng), _random_cfg(rng)
        d = decide(f, c)
        assert d == decide(f, c) == decide(dataclasses.replace(f), c)
        assert d.outcome in {"open", "skip", "undecided"}
        if d.reason is not None:
            assert d.reason in skiprules.DECIDED_REASONS


def test_trust_list_order_never_matters() -> None:
    rng = random.Random(15)
    logins = ["alice", "bob", "carol", "dave"]
    ids = [f"{GH}:1001", f"{GL}:77", f"{GH}:5", f"{GH}:6"]
    for _ in range(300):
        f = _random_facts(rng)
        a = cfg(trusted_authors=logins, trusted_author_ids=ids)
        rl, ri = logins[:], ids[:]
        rng.shuffle(rl)
        rng.shuffle(ri)
        assert decide(f, a) == decide(f, cfg(trusted_authors=rl, trusted_author_ids=ri))


_SEVERITY = {"open": 0, "undecided": 1, "skip": 2}


def _blocks(d: SkipDecision) -> bool:
    """Does the decision stop a round from starting? Only ``open`` lets one start."""
    return d.outcome != "open"


def test_adding_a_skip_signal_never_makes_a_blocked_pr_startable() -> None:
    """Monotone: every change below only adds a reason not to start. Starting is allowed only
    from ``open``, so a blocked decision must stay blocked."""
    rng = random.Random(16)
    worsen: list[Any] = [
        lambda f: dataclasses.replace(f, draft=True),
        lambda f: dataclasses.replace(f, author_is_bot=True),
        lambda f: dataclasses.replace(f, author_is_bot=None),
        lambda f: dataclasses.replace(f, author_is_me=True),
        lambda f: dataclasses.replace(f, author_association="NONE"),
        lambda f: dataclasses.replace(f, author_association=MISSING),
        lambda f: dataclasses.replace(f, head_is_fork=True),
        lambda f: dataclasses.replace(f, author_id=None),
        lambda f: dataclasses.replace(f, current=False),
        lambda f: dataclasses.replace(f, complete=False),
        lambda f: dataclasses.replace(f, incomplete=("review_requests",)),
    ]
    n = 0
    for _ in range(4000):
        f, c = _random_facts(rng), _random_cfg(rng)
        d = decide(f, c)
        if not _blocks(d):
            continue
        for w in worsen:
            n += 1
            assert _blocks(decide(w(f), c)), (f, w(f), c)
    assert n > 1000


def test_removing_trust_never_makes_a_blocked_pr_startable() -> None:
    rng = random.Random(17)
    for _ in range(3000):
        f = _random_facts(rng)
        logins = rng.sample(["alice", "bob", "carol"], rng.randint(1, 3))
        ids = rng.sample([f"{GH}:1001", f"{GL}:77", f"{GH}:5"], rng.randint(1, 3))
        big = cfg(trusted_authors=logins, trusted_author_ids=ids)
        small = cfg(trusted_authors=logins[:-1], trusted_author_ids=ids[:-1])
        nothing = cfg()
        if _blocks(decide(f, big)):
            assert _blocks(decide(f, small))
        if _blocks(decide(f, small)):
            assert _blocks(decide(f, nothing))
        # and the strict mode is never looser than review mode
        strict = decide(f, cfg(trusted_authors=logins, trusted_author_ids=ids))
        loose = decide(
            f, cfg(external_authors="review", trusted_authors=logins, trusted_author_ids=ids)
        )
        if _blocks(loose) and loose.reason != "author_external":
            assert _blocks(strict)


def test_skip_mode_never_starts_what_review_mode_blocks_for_another_reason() -> None:
    rng = random.Random(18)
    for _ in range(3000):
        f = _random_facts(rng)
        strict, loose = decide(f, cfg()), decide(f, cfg(external_authors="review"))
        if strict.outcome == "open":
            assert loose.outcome == "open"


def test_a_pr_is_open_only_when_every_rule_is_known_clear() -> None:
    """The reverse check: open implies each input is exactly the clear value."""
    rng = random.Random(19)
    for _ in range(4000):
        f, c = _random_facts(rng), _random_cfg(rng)
        if decide(f, c).outcome != "open":
            continue
        assert f.current is True and f.draft is False
        assert f.author_is_bot is False and f.author_is_me is False
        assert isinstance(f.incomplete, tuple) and "review_requests" not in f.incomplete
        if c.external_authors == "skip":
            ident = f.author_id
            assert isinstance(ident, str) and ident
            trusted_id = f"{f.host}:{ident}" in c.trusted_author_ids
            trusted_login = isinstance(f.author_login, str) and (
                f.author_login.lower() in c.trusted_authors
            )
            belongs = (
                f.backend == "github"
                and f.author_association in {"OWNER", "MEMBER", "COLLABORATOR"}
                or f.backend == "gitlab"
                and f.author_association is None
                and f.head_is_fork is False
            )
            assert trusted_id or trusted_login or belongs


# --- facts from a taken snapshot ---------------------------------------------------------------

NOW_UPDATED = "2026-10-02T10:00:00Z"
SHA = "a" * 40


def identity(
    host: str = GH, backend: str = "github", account_id: str = "9000"
) -> discover.Identity:
    return discover.Identity(
        host=host, backend=backend, login="review-bot-me", account_id=account_id
    )


def candidate(host: str = GH, **kw: Any) -> discover.Candidate:
    base: dict[str, Any] = {
        "pr": f"{host}/acme/widgets#7",
        "pr_id": "PR_7",
        "repo": f"{host}/acme/widgets",
        "number": 7,
        "draft": False,
        "updated_at": NOW_UPDATED,
        "head_sha": SHA,
        "head_is_fork": False,
        "author_id": "1001",
        "author_login": "alice",
        "author_is_bot": False,
    }
    base.update(kw)
    return discover.Candidate(**base)


def doc(host: str = GH, backend: str = "github", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "backend": backend,
        "author": {"id": "1001", "login": "alice", "is_bot": False},
        "author_association": "MEMBER" if backend == "github" else None,
        "head": {"is_fork": False, "sha": SHA},
        "draft": False,
        "labels": [],
        "review_requests": [
            {
                "reviewer": {"login": "review-bot-me", "id": "9000", "kind": "user"},
                "state": "outstanding",
                "code_owner": False,
                "instance": "i1",
                "requested_at": "2026-10-02T08:00:00Z",
            }
        ],
        "reviews": [],
    }
    base.update(kw)
    return base


def taken(
    d: dict[str, Any] | None = None,
    cand: discover.Candidate | None = None,
    *,
    host: str = GH,
    state: str = "open",
    head: str = SHA,
    updated: str = NOW_UPDATED,
    complete: bool = True,
    incomplete: tuple[str, ...] = (),
    draft: bool | None = None,
) -> snapshots.Taken:
    c = cand or candidate(host)
    document = d if d is not None else doc(host, "github" if host != GL else "gitlab")
    snap = discover.Snapshot(
        pr=c.pr,
        pr_id=c.pr_id,
        repo=c.repo,
        number=c.number,
        state=state,
        draft=document.get("draft", False) if draft is None else draft,
        updated_at=updated,
        head_sha=head,
        complete=complete,
        incomplete=incomplete,
        doc=document,
    )
    return snapshots.Taken(pick=snapshots.Pick(c, "new"), snapshot=snap)


def build(t: snapshots.Taken, who: discover.Identity | None = None, **kw: Any) -> SkipFacts:
    kw.setdefault("instance", "i1")
    kw.setdefault("has_round", False)
    return facts_from_taken(t, who or identity(), **kw)


def test_builder_clean_github_pr_is_open() -> None:
    f = build(taken())
    assert f.current is True and f.complete is True and f.host == GH and f.backend == "github"
    assert decide(f, cfg()).outcome == "open"


def test_builder_marks_a_snapshot_that_is_not_current() -> None:
    for t in (
        taken(state="closed"),
        taken(state="merged"),
        taken(head="b" * 40),
        taken(updated="2026-10-02T09:00:00Z"),
    ):
        d = decide(build(t), cfg())
        assert (d.outcome, d.why) == ("undecided", "snapshot_not_current")


def test_builder_own_pr_compares_account_ids_never_logins() -> None:
    mine = doc(author={"id": "9000", "login": "someone-else", "is_bot": False})
    skipped(decide(build(taken(mine, candidate(author_id="9000"))), cfg()), "own_pr")
    # same login as the review account but another account id: not mine
    imposter = doc(author={"id": "1234", "login": "review-bot-me", "is_bot": False})
    f = build(taken(imposter, candidate(author_id="1234", author_login="review-bot-me")))
    assert f.author_is_me is False
    assert decide(f, cfg()).outcome == "open"  # a MEMBER association; own_pr is by id only
    # another host's identity with the same account id is not this host's account
    other = identity(host="ghe.example.test", account_id="9000")
    f = build(taken(mine, candidate(author_id="9000")), other)
    assert f.author_is_me is MISSING
    # the later non-permanent rule still decides (the backend is unreadable too); never open
    skipped(decide(f, cfg()), "author_external")
    assert decide(f, cfg(external_authors="review")).why == "identity_unknown"


def test_builder_null_author_id_is_not_own_and_is_external() -> None:
    d = doc(author={"id": None, "login": None, "is_bot": False})
    f = build(taken(d, candidate(author_id=None, author_login=None)))
    assert f.author_is_me is False
    skipped(decide(f, cfg(trusted_authors=["alice"])), "author_external")


def test_builder_listing_and_snapshot_author_disagreement_is_unknown_author() -> None:
    f = build(taken(doc(), candidate(author_id="2002")))
    assert f.author_id is MISSING
    assert f.author_is_me is MISSING
    d = decide(f, cfg())
    assert d.outcome == "undecided"  # identity_unknown precedes external
    f2 = build(taken(doc(), candidate(author_id="2002")), who=identity())
    assert decide(f2, cfg(external_authors="review")).outcome == "undecided"


def test_builder_bot_flag_any_true_wins_and_any_unknown_is_unknown() -> None:
    f = build(taken(doc(), candidate(author_is_bot=True)))
    assert f.author_is_bot is True
    d = doc(author={"id": "1001", "login": "alice", "is_bot": True})
    assert build(taken(d, candidate(author_is_bot=False))).author_is_bot is True
    d = doc(author={"id": "1001", "login": "alice", "is_bot": None})
    assert build(taken(d, candidate(author_is_bot=False))).author_is_bot is None
    d = doc(author={"id": "1001", "login": "alice", "is_bot": False})
    assert build(taken(d, candidate(author_is_bot=None))).author_is_bot is None
    assert build(taken()).author_is_bot is False


def test_builder_fork_flag_any_true_wins_any_unknown_is_unknown() -> None:
    g = doc(GL, "gitlab", head={"is_fork": False, "sha": SHA})
    t = taken(g, candidate(GL, head_is_fork=True), host=GL)
    f = build(t, identity(GL, "gitlab"))
    assert f.head_is_fork is True
    skipped(decide(f, cfg()), "author_external")
    t = taken(g, candidate(GL, head_is_fork=None), host=GL)
    assert build(t, identity(GL, "gitlab")).head_is_fork is None
    t = taken(g, candidate(GL), host=GL)
    f = build(t, identity(GL, "gitlab"))
    assert f.head_is_fork is False
    assert decide(f, cfg()).outcome == "open"


def test_builder_backend_must_agree_between_identity_and_snapshot() -> None:
    f = build(taken(), identity(backend="gitlab"))
    assert f.backend is MISSING
    skipped(decide(f, cfg()), "author_external")


def test_builder_reads_the_raw_login_not_the_listing_text() -> None:
    d = doc(author={"id": "1001", "login": "ali​ce", "is_bot": False}, author_association="NONE")
    t = taken(d, candidate(author_login="alice"))  # listing text is sanitized display text
    f = build(t)
    assert f.author_login == "ali​ce"
    skipped(decide(f, cfg(trusted_authors=["alice"])), "author_external")


def test_builder_github_already_reviewed() -> None:
    d = doc(
        review_requests=[
            {
                "reviewer": {"login": "x", "id": "9000", "kind": "user"},
                "state": "outstanding",
                "code_owner": None,
                "instance": "i1",
                "requested_at": None,
            }
        ],
        reviews=[{"author": {"id": "9000", "login": "x"}, "state": "commented"}],
    )
    skipped(decide(build(taken(d)), cfg()), "already_reviewed")
    d["reviews"] = [{"author": {"id": "9001", "login": "x"}, "state": "commented"}]
    assert decide(build(taken(d)), cfg()).outcome == "open"
    d["reviews"] = [{"author": {"id": None, "login": None}, "state": "commented"}]
    assert decide(build(taken(d)), cfg()).outcome == "open"
    d["reviews"] = [{"state": "commented"}]  # no readable author: cannot exclude mine
    assert decide(build(taken(d)), cfg()).why == "already_reviewed_unknown"
    d["reviews"] = ["x"]
    assert decide(build(taken(d)), cfg()).why == "already_reviewed_unknown"
    d["reviews"] = [{"author": {"id": "9000"}, "state": "commented"}]
    t = taken(d, complete=False, incomplete=("reviews",))
    assert decide(build(t), cfg()).why == "already_reviewed_unknown"


def test_builder_picks_my_request_by_account_id_kind_and_instance() -> None:
    def entry(rid: str, kind: str, inst: str | None, at: str | None) -> dict[str, Any]:
        return {
            "reviewer": {"login": "x", "id": rid, "kind": kind},
            "state": "outstanding",
            "code_owner": None,
            "instance": inst,
            "requested_at": at,
        }

    d = doc(
        review_requests=[
            entry("9000", "team", "i1", None),  # a team never counts
            entry("9001", "user", "i1", None),  # another account
            entry("9000", "user", "i2", None),  # another instance
            entry("9000", "user", "i1", "2026-10-02T08:00:00Z"),
        ],
        reviews=[{"author": {"id": "9000"}, "state": "commented"}],
    )
    f = build(taken(d))
    assert f.request == MyRequest("outstanding", "2026-10-02T08:00:00Z")
    assert decide(f, cfg()).outcome == "open"
    f = build(taken(d), instance="i2")
    assert f.request == MyRequest("outstanding", None)
    assert build(taken(d), instance="i3").request is None
    # two entries of mine for one instance: ambiguous, never guessed
    d["review_requests"].append(entry("9000", "user", "i1", None))
    assert build(taken(d)).request is MISSING


def test_builder_gitlab_reviewed_state() -> None:
    g = doc(GL, "gitlab")
    g["review_requests"][0]["state"] = "reviewed"
    t = taken(g, candidate(GL), host=GL)
    f = build(t, identity(GL, "gitlab"))
    skipped(decide(f, cfg()), "already_reviewed")
    f = build(t, identity(GL, "gitlab"), has_round=True)
    assert decide(f, cfg()).outcome == "open"


def test_builder_incomplete_and_complete_are_carried() -> None:
    f = build(taken(complete=False, incomplete=("ci",)))
    assert (f.complete, f.incomplete) == (False, ("ci",))
    d = decide(
        build(
            taken(
                doc(author={"id": "1001", "login": "a", "is_bot": True}),
                complete=False,
                incomplete=("ci",),
            )
        ),
        cfg(),
    )
    assert (d.outcome, d.why) == ("undecided", "incomplete_snapshot")


def test_builder_is_total_over_malformed_documents() -> None:
    for bad in (
        {},
        {"author": 5},
        {"author": {}, "review_requests": 5, "reviews": 5, "head": 7},
        {"author": {"id": 5, "login": 5, "is_bot": "no"}},
        {"review_requests": [5, None, {"reviewer": 5}], "reviews": [None]},
    ):
        f = build(taken(bad, candidate()))
        assert decide(f, cfg()).outcome != "open"


def test_builder_never_mutates_the_document() -> None:
    d = doc()
    import copy

    before = copy.deepcopy(d)
    build(taken(d))
    assert d == before


def test_the_spec_example_a_contributor_fork_pr_is_skipped_not_permanently() -> None:
    d = doc(author_association="CONTRIBUTOR", head={"is_fork": True, "sha": SHA})
    r = decide(build(taken(d)), cfg())
    skipped(r, "author_external")
    assert not r.permanent
    assert r.reason not in snapshots.PERMANENT_SKIPS


def test_login_pattern_for_trusted_login_matches_config_grammar() -> None:
    assert re.fullmatch(cfgmod._LOGIN, "a.b_c@d-1")


# --- round 1 review fixes ----------------------------------------------------------------------


def test_the_skip_reason_schema_enum_equals_the_rule_order() -> None:
    defs = json.loads((ROOT / "schemas" / "defs.json").read_text())
    assert defs["$defs"]["skip_reason"]["enum"] == list(skiprules.RULE_ORDER)


def test_every_undecided_why_is_documented_in_the_interface() -> None:
    text = (ROOT / "docs" / "interface.md").read_text()
    for why in skiprules.UNDECIDED_WHY:
        assert f"`{why}`" in text, why


def test_a_request_missing_from_the_snapshot_is_undecided_through_the_builder() -> None:
    f = build(taken(), instance="i3")
    assert f.request is None
    d = decide(f, cfg())
    assert (d.outcome, d.why) == ("undecided", "request_not_in_snapshot")
    assert decide(build(taken(), instance="i3", has_round=True), cfg()).outcome == "open"


def test_a_listed_request_with_incomplete_reviews_is_outstanding_and_open() -> None:
    f = facts(incomplete=("reviews",), complete=False, request=MyRequest("outstanding", "t"))
    assert decide(f, cfg()).outcome == "open"


def _entry(kind: object, rid: object, inst: str = "i1") -> Any:
    return {
        "reviewer": {"login": "x", "id": rid, "kind": kind},
        "state": "outstanding",
        "code_owner": None,
        "instance": inst,
        "requested_at": "2026-10-02T08:00:00Z",
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"reviewer": {"login": "x", "id": "9000"}, "instance": "i1"},  # no kind
        _entry(5, "9000"),  # kind not a str
        _entry("user", 9000),  # reviewer id not a str
        "junk",
    ],
)
def test_an_unreadable_request_entry_makes_the_request_unreadable(bad: object) -> None:
    d = doc(review_requests=[bad, _entry("user", "9000")])
    f = build(taken(d))
    assert f.request is MISSING
    assert decide(f, cfg()).why == "already_reviewed_unknown"


def test_team_entries_and_null_ids_are_skipped_not_unreadable() -> None:
    d = doc(review_requests=[_entry("team", "t1"), _entry("user", None), _entry("user", "9000")])
    assert build(taken(d)).request == MyRequest("outstanding", "2026-10-02T08:00:00Z")


def test_null_author_id_in_review_mode_is_undecided_in_skip_mode_external() -> None:
    f = facts(author_id=None, author_login=None)
    skipped(decide(f, cfg()), "author_external")
    d = decide(f, cfg(external_authors="review"))
    assert (d.outcome, d.why) == ("undecided", "identity_unknown")
    # a known own PR is still decided
    skipped(
        decide(dataclasses.replace(f, author_is_me=True), cfg(external_authors="review")), "own_pr"
    )


def test_builder_null_author_id_in_review_mode_is_undecided() -> None:
    d = doc(author={"id": None, "login": None, "is_bot": False})
    f = build(taken(d, candidate(author_id=None, author_login=None)))
    assert f.author_is_me is False
    got = decide(f, cfg(external_authors="review"))
    assert (got.outcome, got.why) == ("undecided", "identity_unknown")
    skipped(decide(f, cfg()), "author_external")


@pytest.mark.parametrize("v", [MISSING, "", 5, b"1"])
def test_an_unreadable_author_id_is_undecided_in_both_modes(v: object) -> None:
    for mode in ("skip", "review"):
        d = decide(facts(author_id=v), cfg(external_authors=mode))
        assert (d.outcome, d.why) == ("undecided", "identity_unknown")


def test_an_incomplete_snapshot_keeps_the_non_permanent_skips() -> None:
    inc: dict[str, Any] = {"complete": False, "incomplete": ("ci",)}
    skipped(
        decide(facts(author_is_bot=True, author_association="NONE", **inc), cfg()),
        "author_external",
    )
    skipped(
        decide(facts(author_is_bot=None, author_association="NONE", **inc), cfg()),
        "author_external",
    )
    skipped(
        decide(facts(author_is_me=True, author_association="NONE", **inc), cfg()), "author_external"
    )
    g = gitlab(head_is_fork=False, request=MyRequest("reviewed", None), author_is_bot=True, **inc)
    skipped(decide(g, cfg()), "already_reviewed")
    # unknown own identity does not hide a later skip either
    skipped(decide(facts(author_is_me=None, author_association="NONE"), cfg()), "author_external")
    # nothing later applies: undecided, with the permanent signal's cause first
    d = decide(facts(author_is_bot=True, **inc), cfg())
    assert (d.outcome, d.why) == ("undecided", "incomplete_snapshot")
    d = decide(facts(author_is_me=None), cfg())
    assert (d.outcome, d.why) == ("undecided", "identity_unknown")
    # a complete snapshot still decides the permanent skip first
    skipped(decide(facts(author_is_bot=True, author_association="NONE"), cfg()), "bot_author")


def test_adding_a_skip_signal_never_moves_a_skip_to_undecided_or_open() -> None:
    rng = random.Random(21)
    signals: list[Any] = [
        lambda f: dataclasses.replace(f, draft=True),
        lambda f: dataclasses.replace(f, author_is_bot=True),
        lambda f: dataclasses.replace(f, author_is_bot=None),
        lambda f: dataclasses.replace(f, author_is_me=True),
        lambda f: dataclasses.replace(f, author_association="NONE"),
        lambda f: dataclasses.replace(f, author_association=MISSING),
        lambda f: dataclasses.replace(f, head_is_fork=True),
        lambda f: dataclasses.replace(f, author_id=None),
    ]
    n = 0
    for _ in range(3000):
        f, c = _random_facts(rng), _random_cfg(rng)
        if decide(f, c).outcome != "skip":
            continue
        for w in signals:
            n += 1
            assert decide(w(f), c).outcome == "skip", (f, w(f), c)
    assert n > 500


class _Spoof(str):
    """Equal to every str and hashed like its value: ``isinstance`` and set membership accept it."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str)

    def __hash__(self) -> int:
        return str.__hash__(self)


@pytest.mark.parametrize(
    "over",
    [
        {"author_association": _Spoof("OWNER"), "author_login": "mallory"},
        {"backend": _Spoof("github"), "author_association": "NONE"},
        {"host": _Spoof(GH), "author_association": "NONE"},
        {"author_login": _Spoof("alice"), "author_association": "NONE"},
    ],
)
def test_str_subclasses_never_confer_trust(over: dict[str, Any]) -> None:
    c = cfg(trusted_authors=["alice"], trusted_author_ids=[f"{GH}:1001"])
    base = {"author_login": "mallory", "author_id": "7", "author_association": "NONE"}
    d = decide(facts(**{**base, **over}), c)
    assert d.outcome != "open", over


def test_str_subclasses_in_other_fields_are_unreadable() -> None:
    d = decide(facts(author_id=_Spoof("1001")), cfg())
    assert (d.outcome, d.why) == ("undecided", "identity_unknown")
    g = gitlab(head_is_fork=False, request=MyRequest(_Spoof("reviewed"), None))
    assert decide(g, cfg()).why == "already_reviewed_unknown"
    f = facts(request=MyRequest("outstanding", _Spoof("2026-10-02T08:00:00Z")))
    assert decide(f, cfg()).why == "already_reviewed_unknown"
    assert (
        decide(facts(request=MyRequest("outstanding", None), i_reviewed=_Spoof("x")), cfg()).why
        == "already_reviewed_unknown"
    )


@pytest.mark.parametrize("listing", [None, 5, "", "2002", _Spoof("1001")])
def test_a_listing_author_id_that_is_not_the_snapshots_is_unknown(listing: object) -> None:
    f = build(taken(doc(), candidate(author_id=listing)))  # type: ignore[arg-type]
    assert f.author_id is MISSING
    assert f.author_is_me is MISSING
    assert decide(f, cfg()).why == "identity_unknown"


def test_a_snapshot_author_id_of_null_with_a_listing_str_or_junk_is_unknown() -> None:
    d = doc(author={"id": None, "login": None, "is_bot": False})
    for listing in ("1001", 5):
        f = build(taken(d, candidate(author_id=listing)))  # type: ignore[arg-type]
        assert f.author_id is MISSING


@pytest.mark.parametrize("v", [["skip"], [], {}, 5, None, b"skip", _Spoof("skip")])
def test_config_mode_of_any_other_type_is_a_value_error(v: object) -> None:
    with pytest.raises(ValueError):
        SkipConfig(v, frozenset(), frozenset())  # type: ignore[arg-type]


def _known_skipped(last: float | None, *, needs: bool = False) -> snapshots.KnownPr:
    item = snapshots.KnownItem(
        state="skipped", skip_reason="author_external", needs_snapshot=needs, last_snapshot_at=last
    )
    return snapshots.KnownPr(
        items=(item,), listed_head=SHA, listed_draft=False, listed_updated_at=NOW_UPDATED
    )


def _select(cand: discover.Candidate, known: snapshots.KnownPr) -> snapshots.Selection:
    return snapshots.select(
        GH, [cand], {cand.pr_id: known}, budget=5, recheck_interval=3600.0, now=1_000_000.0
    )


def test_a_stored_author_external_item_is_not_selected_while_the_listing_is_unchanged() -> None:
    d = doc(author_association="CONTRIBUTOR", head={"is_fork": True, "sha": SHA})
    r = decide(build(taken(d)), cfg())
    skipped(r, "author_external")
    known = _known_skipped(1_000_000.0 - 7200)  # older than the hourly recheck
    assert known.items[0].skip_reason == r.reason
    sel = _select(candidate(), known)
    assert sel.selected == () and [p.candidate.pr for p in sel.not_due] == [candidate().pr]


def test_a_stored_author_external_item_is_selected_on_a_listing_or_rule_change() -> None:
    old = 1_000_000.0 - 7200
    sel = _select(candidate(head_sha="b" * 40), _known_skipped(old))
    assert [p.klass for p in sel.selected] == ["changed"]
    sel = _select(candidate(updated_at="2026-10-02T11:00:00Z"), _known_skipped(old))
    assert [p.klass for p in sel.selected] == ["changed"]
    sel = _select(candidate(), _known_skipped(old, needs=True))
    assert [p.klass for p in sel.selected] == ["changed"]
