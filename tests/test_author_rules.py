"""Per-author rules in the hard rules, the skip rules and snapshot selection (D-23, #46).

Restrict-only: adding an entry never makes anything more permissive, an empty map is exactly
0.x, and every unknown fails closed only while the map is not empty.
"""

from __future__ import annotations

import dataclasses
import inspect
import itertools
import random
import re
from typing import Any

import pytest

from review_watch import config as cfgmod
from review_watch import hardrules as h
from review_watch import skiprules, snapshots
from review_watch.hardrules import HardRuleConfig, check_hard_rules
from review_watch.skiprules import SkipConfig, decide
from tests.test_hardrules import _JUNK, _MINIMAL, _junk_facts, tier_facts
from tests.test_hardrules import cfg as hcfg
from tests.test_hardrules import facts as hfacts
from tests.test_skiprules import GH, GL, _random_cfg, _random_facts, gitlab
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


def _both(*codes: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return codes, codes


# Hard-coded results of the 0.x golden table (tests/test_hardrules.py _MINIMAL), per action.
_GOLDEN_0X: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "own_pr": (("own_pr",), ("own_pr", "approve_author_not_trusted")),
    "bot_author": (("bot_author",), ("bot_author",)),
    "ci_not_passing": _both("ci_not_passing", "tier_too_high"),
    "off_limits": (
        ("off_limits", "tier_too_high"),
        ("off_limits", "tier_too_high", "approve_path_not_allowed"),
    ),
    "tier_too_high": _both("tier_too_high"),
    "meta_signal": _both("meta_signal"),
    "head_moved_since_draft": _both("head_moved_since_draft", "facts_unbound"),
    "reanchored": _both("reanchored"),
    "edited": _both("edited"),
    "facts_unbound": _both("facts_unbound"),
    "repo_changed": _both("repo_changed"),
    "findings_block_approve": ((), ("findings_block_approve",)),
    "automatic_request_changes": _both("automatic_request_changes"),
    "approve_path_not_allowed": ((), ("approve_path_not_allowed",)),
    "approve_author_not_trusted": ((), ("approve_author_not_trusted",)),
}


def test_golden_table_is_complete() -> None:
    assert set(_GOLDEN_0X) == set(_MINIMAL) - {"author_rule"}


@pytest.mark.parametrize("code", sorted(_GOLDEN_0X))
def test_golden_an_empty_map_changes_no_result(code: str) -> None:
    f, c, _ = _MINIMAL[code]
    assert c.author_rules == {}
    for act, want in zip(("post", "approve"), _GOLDEN_0X[code], strict=True):
        assert check_hard_rules(f, c, act).codes == want, (code, act)  # type: ignore[arg-type]


@pytest.mark.parametrize("code", sorted(_GOLDEN_0X))
def test_golden_a_non_matching_entry_changes_no_golden_result(code: str) -> None:
    f, c, _ = _MINIMAL[code]
    with_entry = dataclasses.replace(c, author_rules=h.compile_authors(_OTHER))
    for act, want in zip(("post", "approve"), _GOLDEN_0X[code], strict=True):
        assert check_hard_rules(f, with_entry, act).codes == want, (code, act)  # type: ignore[arg-type]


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
    assert codes(c=HardRuleConfig.from_settings(rs, [], [], authors={})) == ()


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


_OTHER = {"github.com:99999": {"auto_post": False, "start": "skip"}}
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:/_=.+-]{0,127}")
_KEY_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


def _expect_unbound(f: Any) -> bool:
    """Independent of the code under test: an id or host that cannot be a key part."""
    host, aid = f.host, f.author_account_id
    return not (
        type(host) is str
        and type(aid) is str
        and _KEY_HOST.fullmatch(host)
        and _KEY_ID.fullmatch(aid)
        and ":" not in aid
    )


def _reference(monkeypatch: pytest.MonkeyPatch, f: Any, c: Any, act: str) -> tuple[str, ...]:
    """The result computed with the author step removed entirely."""
    with monkeypatch.context() as m:
        m.setattr(h, "_author_rule", lambda *a, **k: None)
        return check_hard_rules(f, c, act).codes  # type: ignore[arg-type]


def _junk_corpus() -> list[Any]:
    rnd = random.Random(4646)
    out = [hfacts()] + [_junk_facts(rnd) for _ in range(300)]
    for bad in _JUNK:
        out.append(hfacts(author_account_id=bad))
        out.append(hfacts(host=bad))
    out += [hfacts(author_account_id=i) for i in ("a:b", " 1", "1\n", "\uff11", "_1", "x" * 200)]
    out += [hfacts(host=x) for x in ("GitHub.com", "git.example.com:8443", "a b", "")]
    return out


def test_differential_an_empty_map_equals_a_run_without_the_author_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = hc({})
    for f in _junk_corpus():
        for act in ("post", "approve"):
            assert check_hard_rules(f, c, act).codes == _reference(  # type: ignore[arg-type]
                monkeypatch, f, c, act
            )


def test_property_a_non_matching_entry_changes_only_facts_unbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = hc(_OTHER)
    for f in _junk_corpus():
        for act in ("post", "approve"):
            ref = set(_reference(monkeypatch, f, c, act))
            got = set(check_hard_rules(f, c, act).codes)  # type: ignore[arg-type]
            assert got - ref <= {"facts_unbound"}, (got, ref)
            assert ref <= got
            if "facts_unbound" in got - ref:
                assert _expect_unbound(f)
            if not _expect_unbound(f):
                assert got == ref  # a valid, unmatched author never gets any new code
            else:
                assert "facts_unbound" in got  # fail closed for a part that cannot be keyed
            assert "author_rule" not in got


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
    assert len(sel.selected) == 30 and len(sel.deferred) == 970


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


def _skip_reference(monkeypatch: pytest.MonkeyPatch, f: Any, c: Any) -> Any:
    with monkeypatch.context() as m:
        m.setattr(skiprules, "_author_skipped", lambda *a, **k: False)
        return decide(f, c)


def _random_skip_corpus() -> list[tuple[Any, Any]]:
    rng = random.Random(14)
    out = [(_random_facts(rng), _random_cfg(rng)) for _ in range(1500)]
    for aid in ("1001", " 1001", "1001\n", "\uff11\uff10", "_1", "a:b", "", None, 5, "x" * 200):
        for host in (GH, "GitHub.com", "git.example.com:8443", "a b", "", None, 3):
            out.append((dataclasses.replace(sfacts(), author_id=aid, host=host), scfg()))
    return out


def test_property_the_empty_map_equals_a_run_without_the_author_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for f, c in _random_skip_corpus():
        c0 = dataclasses.replace(c, authors={})
        assert decide(f, c0) == _skip_reference(monkeypatch, f, c0)
        assert decide(f, c0).reason != "author_rule"


def test_property_a_non_matching_entry_changes_only_unknown_ids_and_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = {f"{GH}:99999": {"start": "skip"}}
    for f, c in _random_skip_corpus():
        cn = dataclasses.replace(c, authors=skiprules.compile_authors(other))
        ref = _skip_reference(monkeypatch, f, cn)
        got = decide(f, cn)
        valid = (
            type(f.host) is str
            and _KEY_HOST.fullmatch(f.host) is not None
            and type(f.author_id) is str
            and _KEY_ID.fullmatch(f.author_id) is not None
        )
        if valid:
            assert got == ref, (f, got, ref)
        else:
            assert got == ref or got.reason == "author_rule", (f, got, ref)


def test_property_decide_is_total_for_junk_with_entries() -> None:
    c = sc({SKEY: {"start": "skip"}})
    for host in (MISSING_, None, 3, "x:y", ""):
        for aid in (MISSING_, None, 3, "", "a:b", "1001"):
            d = decide(dataclasses.replace(sfacts(), host=host, author_id=aid), c)
            assert d.outcome in {"skip", "undecided"}, (host, aid, d)


# --- review round 1 ----------------------------------------------------------------------------

UNSAFE_IDS = [
    " 1001",
    "1001 ",
    "1001\n",
    "\n1001",
    "\uff11\uff10\uff10\uff11",
    "_1001",
    "10\x0001",
    "",
]
UNSAFE_HOSTS = ["GitHub.com", "github.com\n", "git hub.com", "\uff47ithub.com", "-github.com", ""]


@pytest.mark.parametrize(
    "key",
    ["GitHub.com:1", "github.com:_1", "github.com:\uff11", "github.com:1\n", " github.com:1", "x:"],
)
def test_compile_authors_requires_the_full_key_grammar(key: str) -> None:
    with pytest.raises(ValueError):
        h.compile_authors({key: {"auto_post": False}})
    with pytest.raises(ValueError):
        sc({key: {"start": "skip"}})


@pytest.mark.parametrize("aid", UNSAFE_IDS)
def test_skip_rule_treats_an_id_outside_the_grammar_as_unknown(aid: str) -> None:
    d = decide(sfacts(author_id=aid), sc({SKEY: {"start": "skip"}}))
    assert (d.outcome, d.reason) in {("skip", "author_rule"), ("undecided", None)}, d
    if aid != "":  # "" is an unreadable id (undecided) before the rule is reached
        assert d.reason == "author_rule"
    assert decide(sfacts(author_id=aid), sc({})).reason != "author_rule"


@pytest.mark.parametrize("host", UNSAFE_HOSTS)
def test_skip_rule_treats_a_host_outside_the_grammar_as_unknown(host: str) -> None:
    d = decide(sfacts(host=host), sc({SKEY: {"start": "skip"}}))
    assert d.reason == "author_rule"
    assert decide(sfacts(host=host), sc({})).reason != "author_rule"


@pytest.mark.parametrize("aid", [i for i in UNSAFE_IDS if i])
def test_hard_rule_treats_an_id_outside_the_grammar_as_unbound(aid: str) -> None:
    f = hfacts(author_account_id=aid, me_account_id=None, me_login="x")
    assert "facts_unbound" in codes(f, hc({KEY: {"auto_post": False}}))
    assert "facts_unbound" not in codes(f, hc())


@pytest.mark.parametrize("host", UNSAFE_HOSTS)
def test_hard_rule_treats_a_host_outside_the_grammar_as_unbound(host: str) -> None:
    c = hc({KEY: {"auto_post": False}})
    assert "facts_unbound" in codes(hfacts(host=host), c)
    assert "facts_unbound" not in codes(hfacts(host=host), hc()) or host == ""


def test_valid_grammar_values_stay_exact_including_leading_zeros_and_case() -> None:
    c = hc({"github.com:012345": {"auto_post": False}})
    assert codes(hfacts(author_account_id="12345"), c) == ()
    assert codes(hfacts(author_account_id="012345", me_account_id="1"), c) == ("author_rule",)
    s = sc({f"{GH}:Ab": {"start": "skip"}})
    assert decide(sfacts(author_id="aB"), s).outcome == "open"
    assert decide(sfacts(author_id="Ab"), s).reason == "author_rule"


def test_author_rule_cleared_for_an_unknown_id_with_no_entry_is_true_every_time() -> None:
    # Pins the documented caller contract: the pure function alone says "cleared" on every
    # call for a skip caused by an unknown id when the listed id has no entry, so the caller
    # (#15) must gate it on a changed SkipConfig.fingerprint().
    c = sc({f"{GH}:7": {"start": "skip"}})
    assert skiprules.author_rule_cleared(GH, "1001", c) is True
    assert skiprules.author_rule_cleared(GH, "1001", c) is True
    assert skiprules.author_rule_cleared(GH, None, c) is False  # still unknown: still skipped
    doc = skiprules.author_rule_cleared.__doc__ or ""
    assert "fingerprint" in doc and "author_rule" in doc


@pytest.mark.parametrize(
    "fn", [HardRuleConfig.from_settings, HardRuleConfig.from_strings, SkipConfig.from_strings]
)
def test_authors_is_a_required_keyword_only_parameter(fn: Any) -> None:
    p = inspect.signature(fn).parameters["authors"]
    assert p.default is inspect.Parameter.empty
    assert p.kind is inspect.Parameter.KEYWORD_ONLY


def test_skip_config_from_settings_still_reads_settings_authors() -> None:
    assert "authors" not in inspect.signature(SkipConfig.from_settings).parameters


def test_the_author_constants_have_one_source_and_equal_the_schema() -> None:
    import json
    from pathlib import Path

    from review_watch import authorkeys

    schema = json.loads((Path(__file__).parent.parent / "schemas/config.json").read_text())
    assert authorkeys.MAX_AUTHORS == schema["properties"]["authors"]["maxProperties"]
    assert set(authorkeys.AUTHOR_KEYS) == set(schema["$defs"]["author_rule"]["properties"])
    assert h.MAX_AUTHORS is authorkeys.MAX_AUTHORS or h.MAX_AUTHORS == authorkeys.MAX_AUTHORS
    assert cfgmod.MAX_AUTHORS == authorkeys.MAX_AUTHORS
    assert tuple(cfgmod.AUTHOR_KEYS) == tuple(authorkeys.AUTHOR_KEYS) == h.AUTHOR_ENTRY_KEYS


def test_configs_with_a_map_are_hashable_and_equal_configs_hash_equal() -> None:
    a = hc({KEY: {"auto_post": False}})
    b = hc({KEY: {"auto_post": False}})
    other = hc({KEY: {"auto_approve": False}})
    assert hash(a) == hash(b) and a == b
    assert a != other  # equality still covers the map
    s1, s2 = sc({SKEY: {"start": "skip"}}), sc({SKEY: {"start": "skip"}})
    assert hash(s1) == hash(s2) and s1 == s2
    assert s1 != sc({SKEY: {"auto_post": False}})


def test_review_mode_with_a_null_author_id_and_a_map_is_author_rule_not_undecided() -> None:
    f = sfacts(author_id=None, author_login=None)
    d = decide(f, sc({f"{GH}:7": {"start": "skip"}}, external_authors="review"))
    assert (d.outcome, d.reason) == ("skip", "author_rule")
    d0 = decide(f, sc({}, external_authors="review"))
    assert (d0.outcome, d0.why) == ("undecided", "identity_unknown")
