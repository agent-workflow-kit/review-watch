"""Per-author rules in the hard rules, the skip rules and snapshot selection (D-23, #46).

Restrict-only: adding an entry never makes anything more permissive, an empty map is exactly
0.x, and every unknown fails closed only while the map is not empty.
"""

from __future__ import annotations

import dataclasses
import itertools
import random
from typing import Any

import pytest

from review_watch import config as cfgmod
from review_watch import hardrules as h
from review_watch import skiprules, snapshots
from review_watch.hardrules import HardRuleConfig, check_hard_rules
from review_watch.skiprules import SkipConfig, decide
from tests.test_hardrules import cfg as hcfg
from tests.test_hardrules import facts as hfacts
from tests.test_hardrules import tier_facts
from tests.test_skiprules import GH, GL, gitlab
from tests.test_skiprules import cfg as scfg
from tests.test_skiprules import facts as sfacts

KEY = "github.com:12345"  # the hard-rule facts' author


def hc(authors: Any = None, **kw: Any) -> HardRuleConfig:
    return hcfg(authors=authors, **kw)


def codes(f: Any = None, c: Any = None, a: str = "post") -> tuple[str, ...]:
    return check_hard_rules(f or hfacts(), c or hc(), a).codes  # type: ignore[arg-type]


# --- hard rules: the golden table, one test per field and action -------------------------------


def test_vocabulary_has_author_rule_after_tier_too_high() -> None:
    i = h.RULE_ORDER.index("tier_too_high")
    assert h.RULE_ORDER[i + 1] == "author_rule"
    assert "author_rule" in h.HARD_RULE_CODES


def test_no_entry_for_the_author_changes_nothing() -> None:
    c = hc({"github.com:99999": {"auto_post": False}})
    assert codes(c=c) == () and codes(c=c, a="approve") == ()


def test_golden_auto_post_false_blocks_post_and_approve() -> None:
    c = hc({KEY: {"auto_post": False}})
    assert codes(c=c) == ("author_rule",)
    assert codes(c=c, a="approve") == ("author_rule",)


def test_golden_auto_approve_false_blocks_approve_only() -> None:
    c = hc({KEY: {"auto_approve": False}})
    assert codes(c=c) == ()
    assert codes(c=c, a="approve") == ("author_rule",)


def test_golden_max_post_tier_blocks_both_actions_above_it() -> None:
    f = hfacts(tier=tier_facts(additions=40, deletions=40))  # tier 1 (lines_medium)
    c = hc({KEY: {"max_post_tier": 0}}, max_approve_tier=1)
    assert codes(f, c) == ("author_rule",)
    assert codes(f, c, "approve") == ("author_rule",)
    assert codes(hfacts(), c) == ()  # tier 0 passes


def test_golden_max_approve_tier_blocks_approve_only() -> None:
    f = hfacts(tier=tier_facts(additions=40, deletions=40))
    c = hc({KEY: {"max_approve_tier": 0}}, max_approve_tier=1)
    assert codes(f, c) == ()
    assert codes(f, c, "approve") == ("author_rule",)


def test_golden_the_approve_limit_is_the_lower_of_the_entrys_two() -> None:
    f = hfacts(tier=tier_facts(additions=40, deletions=40))
    c = hc({KEY: {"max_post_tier": 0, "max_approve_tier": 1}}, max_approve_tier=1)
    assert codes(f, c, "approve") == ("author_rule",)


def test_golden_start_skip_alone_does_not_block_a_post() -> None:
    # start only governs starting; a human rerun's automatic actions obey only the other keys
    assert codes(c=hc({KEY: {"start": "skip"}})) == ()


def test_golden_both_codes_when_both_layers_block() -> None:
    f = hfacts(tier=tier_facts(additions=40, deletions=40))
    c = hc({KEY: {"max_post_tier": 0}}, max_post_tier=0)
    assert codes(f, c) == ("tier_too_high", "author_rule")


def test_golden_author_rule_is_independent_of_the_global_limits() -> None:
    f = hfacts(tier=tier_facts(additions=40, deletions=40))
    assert codes(f, hc({KEY: {"max_post_tier": 0}})) == ("author_rule",)
    assert codes(f, hc()) == ()


def test_golden_a_matching_id_on_another_host_does_not_match() -> None:
    c = hc({"gitlab.com:12345": {"auto_post": False}})
    assert codes(c=c) == ()


def test_golden_a_login_equal_to_a_key_does_not_match() -> None:
    c = hc({"github.com:alice": {"auto_post": False}})
    assert codes(hfacts(author_login="alice"), c) == ()


def test_golden_ids_compare_exactly_not_folded() -> None:
    c = hc({"github.com:Ab": {"auto_post": False}})
    assert codes(hfacts(author_account_id="aB"), c) == ()
    assert codes(hfacts(author_account_id="Ab"), c, "post") == ("author_rule",)


def test_golden_an_empty_map_changes_no_result() -> None:
    for a in ("post", "approve"):
        assert (
            check_hard_rules(hfacts(), hc(), a).codes == check_hard_rules(hfacts(), hcfg(), a).codes
        )


@pytest.mark.parametrize(
    "bad",
    [None, "", " ", "12 3", "1\n2", "1​2", "a:b", 123],
)
def test_golden_an_unbound_or_unsafe_author_id_is_facts_unbound_with_entries(bad: Any) -> None:
    c = hc({"github.com:7": {"auto_post": False}})
    r = codes(hfacts(author_account_id=bad), c)
    assert "facts_unbound" in r, r


@pytest.mark.parametrize("bad", [None, "", "a b", "a:b"])
def test_golden_an_unbound_host_is_facts_unbound_with_entries(bad: Any) -> None:
    c = hc({"github.com:7": {"auto_post": False}})
    assert "facts_unbound" in codes(hfacts(host=bad), c)


def test_golden_a_colon_in_the_id_is_facts_unbound_only_when_the_map_is_non_empty() -> None:
    f = hfacts(author_account_id="a:b", me_account_id=None, me_login="x")
    assert "facts_unbound" not in codes(f, hc())
    assert "facts_unbound" in codes(f, hc({"github.com:7": {"auto_post": False}}))


def test_an_entry_binds_a_drafted_round_at_check_time() -> None:
    f = hfacts()
    assert codes(f, hc()) == ()
    assert codes(f, hc({KEY: {"auto_post": False}})) == ("author_rule",)


def test_hard_rule_config_validates_the_map() -> None:
    for bad in (
        {"nohost": {"auto_post": False}},
        {"github.com:1": {}},
        {"github.com:1": {"auto_post": True}},
        {"github.com:1": {"start": "review"}},
        {"github.com:1": {"max_post_tier": 4}},
        {"github.com:1": {"bogus": 1}},
        {"github.com:1": "x"},
        {"gi thub.com:1": {"auto_post": False}},
        {"github.com:1\n": {"auto_post": False}},
        {1: {"auto_post": False}},
        {f"github.com:{i}": {"start": "skip"} for i in range(1001)},
    ):
        with pytest.raises(ValueError):
            hc(bad)
    with pytest.raises(ValueError):
        dataclasses.replace(hc(), author_rules={"github.com:1": object()})  # type: ignore[arg-type]


def test_from_settings_reads_the_authors_map() -> None:
    s = cfgmod.Settings.model_validate(
        {"hosts": ["github.com"], "authors": {KEY: {"auto_post": False}}}
    )
    rs = cfgmod.LoadedConfig(s, (), "x", {}).for_repo(None)
    c = HardRuleConfig.from_settings(rs, [], [], authors=s.authors)
    assert codes(c=c) == ("author_rule",)
    assert codes(c=HardRuleConfig.from_settings(rs, [], [])) == ()


# --- hard rules: properties ------------------------------------------------------------------

_ENTRIES: list[dict[str, Any]] = [
    {"start": "skip"},
    {"auto_post": False},
    {"auto_approve": False},
    {"max_post_tier": 0},
    {"max_post_tier": 1},
    {"max_approve_tier": 0},
    {"auto_post": False, "max_approve_tier": 0},
]
_SIZES = [(2, 2), (40, 40), (200, 200), (400, 400)]


def _scenarios() -> list[tuple[Any, ...]]:
    return [
        (hfacts(tier=tier_facts(additions=a, deletions=d), author_account_id=i), act)
        for (a, d), i, act in itertools.product(_SIZES, ["12345", "7", "a:b"], ["post", "approve"])
    ]


@pytest.mark.parametrize("entry", _ENTRIES)
def test_property_adding_an_entry_never_removes_a_code(entry: dict[str, Any]) -> None:
    base = hc(max_post_tier=2, max_approve_tier=1, authors=None)
    for facts_, act in _scenarios():
        before = set(check_hard_rules(facts_, base, act).codes)
        for other in (None, {"github.com:7": {"auto_post": False}}):
            authors = {KEY: entry, **(other or {})}
            c = hc(authors, max_post_tier=2, max_approve_tier=1)
            after = set(check_hard_rules(facts_, c, act).codes)
            assert before <= after, (entry, before, after)


def test_property_more_entries_never_remove_a_code_and_order_is_irrelevant() -> None:
    rng = random.Random(46)
    keys = [KEY, "github.com:7", "github.com:8", "gitlab.com:1"]
    for _ in range(40):
        picks = {k: rng.choice(_ENTRIES) for k in rng.sample(keys, rng.randint(1, 4))}
        c1 = hc(picks, max_post_tier=2, max_approve_tier=1)
        c2 = hc(dict(reversed(list(picks.items()))), max_post_tier=2, max_approve_tier=1)
        assert c1 == c2
        for k in picks:
            smaller = {x: v for x, v in picks.items() if x != k}
            cs = hc(smaller or None, max_post_tier=2, max_approve_tier=1)
            for facts_, act in _scenarios():
                assert set(check_hard_rules(facts_, cs, act).codes) <= set(
                    check_hard_rules(facts_, c1, act).codes
                )


def test_differential_an_empty_map_equals_the_0x_results_over_the_tables() -> None:
    for facts_, act in _scenarios():
        assert (
            check_hard_rules(facts_, hc({}), act).codes
            == check_hard_rules(facts_, hc(None), act).codes
        )
        assert "author_rule" not in check_hard_rules(facts_, hc({}), act).codes


def test_the_check_is_deterministic() -> None:
    c = hc({KEY: {"auto_approve": False}})
    assert codes(c=c, a="approve") == codes(c=c, a="approve")


# --- skip rules --------------------------------------------------------------------------------

SKEY = f"{GH}:1001"


def sc(authors: Any = None, **kw: Any) -> SkipConfig:
    return scfg(authors=authors, **kw)


def test_skip_vocabulary_places_author_rule_after_own_pr() -> None:
    o = skiprules.RULE_ORDER
    assert o[o.index("own_pr") + 1] == "author_rule"
    assert o[o.index("author_rule") + 1] == "author_external"
    assert "author_rule" in snapshots.SKIP_REASONS
    assert "author_rule" not in snapshots.PERMANENT_SKIPS


def test_golden_author_rule_skips_and_is_not_permanent() -> None:
    d = decide(sfacts(), sc({SKEY: {"start": "skip"}}))
    assert (d.outcome, d.reason, d.permanent) == ("skip", "author_rule", False)


def test_golden_an_entry_without_start_does_not_skip() -> None:
    d = decide(sfacts(), sc({SKEY: {"auto_post": False}}))
    assert d.outcome == "open"


def test_golden_another_host_or_id_does_not_match() -> None:
    for key in (f"{GL}:1001", f"{GH}:1002", f"{GH}:1001x"):
        assert decide(sfacts(), sc({key: {"start": "skip"}})).outcome == "open", key


def test_golden_a_login_key_does_not_match() -> None:
    assert decide(sfacts(), sc({f"{GH}:alice": {"start": "skip"}})).outcome == "open"


def test_golden_ids_compare_exactly() -> None:
    assert decide(sfacts(author_id="Ab"), sc({f"{GH}:aB": {"start": "skip"}})).outcome == "open"
    d = decide(sfacts(author_id="Ab"), sc({f"{GH}:Ab": {"start": "skip"}}))
    assert d.reason == "author_rule"


def test_golden_after_own_pr_and_before_author_external() -> None:
    c = sc({SKEY: {"start": "skip"}})
    assert decide(sfacts(author_is_me=True), c).reason == "own_pr"
    assert decide(sfacts(author_is_bot=True), c).reason == "bot_author"
    assert decide(sfacts(draft=True), c).reason == "draft"
    ext = sfacts(author_association="CONTRIBUTOR")
    assert decide(ext, c).reason == "author_rule"
    assert decide(ext, scfg()).reason == "author_external"


def test_golden_review_mode_does_not_remove_author_rule() -> None:
    c = sc({SKEY: {"start": "skip"}}, external_authors="review")
    assert decide(sfacts(), c).reason == "author_rule"


def test_golden_a_trusted_author_is_still_skipped_by_an_entry() -> None:
    c = sc({SKEY: {"start": "skip"}}, trusted_author_ids=[SKEY], trusted_authors=["alice"])
    assert decide(sfacts(), c).reason == "author_rule"


def test_golden_an_incomplete_snapshot_still_skips() -> None:
    f = sfacts(complete=False, incomplete=("files",))
    assert decide(f, sc({SKEY: {"start": "skip"}})).reason == "author_rule"


def test_golden_a_pending_unknown_still_skips_author_rule() -> None:
    f = sfacts(author_is_me=MISSING_)
    assert decide(f, sc({SKEY: {"start": "skip"}})).reason == "author_rule"


MISSING_ = skiprules.MISSING


@pytest.mark.parametrize("unknown", [None, MISSING_, "", 5])
def test_golden_an_unknown_author_id_is_skipped_when_the_map_is_not_empty(unknown: Any) -> None:
    c = sc({f"{GH}:7": {"auto_post": False}})  # even an entry with no start
    d = decide(sfacts(author_id=unknown), c)
    assert (d.outcome, d.reason) == ("skip", "author_rule"), d


@pytest.mark.parametrize("unknown", [None, MISSING_])
def test_golden_an_unknown_author_id_changes_nothing_with_an_empty_map(unknown: Any) -> None:
    for c in (scfg(), sc({})):
        assert decide(sfacts(author_id=unknown), c) == decide(sfacts(author_id=unknown), scfg())


@pytest.mark.parametrize("host", [MISSING_, None, "", "git.example.com:8443", "a/b", 3])
def test_golden_an_uncomparable_host_is_skipped_when_the_map_is_not_empty(host: Any) -> None:
    d = decide(sfacts(host=host), sc({SKEY: {"start": "skip"}}))
    assert (d.outcome, d.reason) == ("skip", "author_rule")


def test_golden_not_current_stays_undecided() -> None:
    d = decide(sfacts(current=False), sc({SKEY: {"start": "skip"}}))
    assert (d.outcome, d.why) == ("undecided", "snapshot_not_current")


def test_golden_gitlab_matches_the_same_way() -> None:
    d = decide(gitlab(author_id="1001"), sc({f"{GL}:1001": {"start": "skip"}}))
    assert d.reason == "author_rule"


def test_skip_config_from_settings_reads_the_map() -> None:
    s = cfgmod.Settings.model_validate(
        {"hosts": [GH], "authors": {SKEY: {"start": "skip"}, f"{GH}:2": {"auto_post": False}}}
    )
    c = SkipConfig.from_settings(s)
    assert decide(sfacts(), c).reason == "author_rule"
    assert decide(sfacts(author_id="2"), c).outcome == "open"


def test_skip_config_validates_the_map() -> None:
    for bad in (
        {"nohost": {"start": "skip"}},
        {SKEY: {}},
        {SKEY: {"start": "review"}},
        {SKEY: {"x": 1}},
        {f"{GH}:{i}": {"start": "skip"} for i in range(1001)},
    ):
        with pytest.raises(ValueError):
            sc(bad)


# --- the fingerprint ---------------------------------------------------------------------------

_0X_FINGERPRINT_INPUT = ["skip", [], []]


def test_an_empty_map_keeps_the_0x_fingerprint() -> None:
    import hashlib
    import json

    old = hashlib.sha256(json.dumps(_0X_FINGERPRINT_INPUT, separators=(",", ":")).encode())
    assert scfg().fingerprint() == old.hexdigest()
    assert sc({}).fingerprint() == old.hexdigest()


def test_the_fingerprint_covers_every_field_and_ignores_order() -> None:
    a = sc({SKEY: {"start": "skip"}, f"{GH}:2": {"auto_post": False}})
    b = sc({f"{GH}:2": {"auto_post": False}, SKEY: {"start": "skip"}})
    assert a.fingerprint() == b.fingerprint()
    variants = [
        sc({SKEY: {"start": "skip"}}),
        sc({SKEY: {"start": "skip"}, f"{GH}:2": {"auto_approve": False}}),
        sc({SKEY: {"start": "skip"}, f"{GH}:2": {"max_post_tier": 0}}),
        sc({SKEY: {"start": "skip"}, f"{GH}:3": {"auto_post": False}}),
        sc({SKEY: {"start": "skip", "max_approve_tier": 0}, f"{GH}:2": {"auto_post": False}}),
        scfg(),
    ]
    assert len({v.fingerprint() for v in variants} | {a.fingerprint()}) == len(variants) + 1


# --- clearing: the listing's author id through needs_snapshot -----------------------------------


def test_needs_snapshot_is_set_only_when_the_author_rule_no_longer_applies() -> None:
    on = sc({SKEY: {"start": "skip"}})
    off = sc({SKEY: {"auto_post": False}})
    gone = scfg()
    assert skiprules.author_rule_cleared(GH, "1001", on) is False
    assert skiprules.author_rule_cleared(GH, "1001", off) is True
    assert skiprules.author_rule_cleared(GH, "1001", gone) is True
    assert skiprules.author_rule_cleared(GH, "1002", on) is True
    # unknown id with a non-empty map: still skipped, so nothing to clear
    assert skiprules.author_rule_cleared(GH, None, off) is False
    assert skiprules.author_rule_cleared(GH, None, gone) is True
    assert skiprules.author_rule_cleared("git.example.com:1", "1", on) is False


def test_an_author_rule_item_is_not_rechecked_by_age_and_a_flag_forces_one_snapshot() -> None:
    from tests.test_snapshots import HOUR, NOW, cand, item, plan, stored

    c = cand(1)
    old = item("skipped", "author_rule", last_snapshot_at=NOW - 100 * HOUR)
    assert plan([c], {c.pr_id: stored(c, old)}).selected == ()
    forced = item("skipped", "author_rule", last_snapshot_at=NOW - 60, needs_snapshot=True)
    assert [p.klass for p in plan([c], {c.pr_id: stored(c, forced)}).selected] == ["changed"]


def test_a_thousand_author_rule_items_stay_within_the_budget() -> None:
    from tests.test_snapshots import NOW, cand, item, plan, stored

    cs = [cand(n) for n in range(1, 1001)]
    known = {
        c.pr_id: stored(
            c, item("skipped", "author_rule", last_snapshot_at=NOW - 60, needs_snapshot=True)
        )
        for c in cs
    }
    sel = plan(cs, known)
    assert len(sel.selected) <= 30 and len(sel.selected) + len(sel.deferred) == 1000


def test_known_item_accepts_the_new_reason() -> None:
    snapshots.KnownItem("skipped", "author_rule")
    with pytest.raises(ValueError):
        snapshots.KnownItem("open", "author_rule")
    with pytest.raises(ValueError):
        snapshots.KnownItem("skipped", "author_ruleX")


# --- skip properties ---------------------------------------------------------------------------


def _skip_facts() -> list[Any]:
    out = []
    for a, d, w, assoc, aid in itertools.product(
        [False, True], [False, True], [False, None], ["MEMBER", "CONTRIBUTOR"], ["1001", "5", None]
    ):
        out.append(sfacts(draft=d, author_is_bot=a or w, author_association=assoc, author_id=aid))
    return out


@pytest.mark.parametrize("entry", [{"start": "skip"}, {"auto_post": False}])
def test_property_adding_an_entry_never_turns_a_skip_into_open(entry: dict[str, Any]) -> None:
    for f in _skip_facts():
        before = decide(f, scfg())
        after = decide(f, sc({SKEY: entry}))
        if before.outcome == "skip":
            assert after.outcome == "skip"
            assert after.permanent == before.permanent or after.reason == "author_rule"
        if after.outcome == "open":
            assert before.outcome == "open"


def test_property_the_empty_map_equals_0x_over_the_facts() -> None:
    for f in _skip_facts():
        assert decide(f, sc({})) == decide(f, scfg())


def test_property_decide_is_total_for_junk_with_entries() -> None:
    c = sc({SKEY: {"start": "skip"}})
    for host in (MISSING_, None, 3, "x:y", ""):
        for aid in (MISSING_, None, 3, "", "a:b", "1001"):
            d = decide(dataclasses.replace(sfacts(), host=host, author_id=aid), c)
            assert d.outcome in {"skip", "undecided"}, (host, aid, d)
