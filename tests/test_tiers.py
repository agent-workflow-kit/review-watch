"""Deterministic risk tiers (docs/interface.md, Risk tiers and Rule codes)."""

from __future__ import annotations

import dataclasses
import random
import time
from typing import Any

import pytest

from review_watch import tiers as t
from review_watch.config import DEFAULT_OFF_LIMITS
from review_watch.tiers import MISSING, FileFact, TierConfig, TierFacts, compute_tier
from tests.schema_helpers import load_schema


def cfg(**kw: Any) -> TierConfig:
    base: dict[str, Any] = {
        "lines": (50, 300),
        "files": (3, 15),
        "off_limits": list(DEFAULT_OFF_LIMITS),
        "sensitive_globs": [],
        "trusted_authors": [],
        "allow_forks": True,
    }
    base.update(kw)
    return TierConfig.from_strings(**base)


def ff(
    path: str = "src/a.py",
    status: str = "modified",
    previous_path: str | None = None,
    additions: int | None = 1,
    deletions: int | None = 1,
) -> FileFact:
    return FileFact(path, previous_path, status, additions, deletions)


def facts(**kw: Any) -> TierFacts:
    """A clean tier-0 PR; keywords override."""
    base: dict[str, Any] = {
        "additions": 5,
        "deletions": 5,
        "changed_files": 1,
        "files": [ff()],
        "files_complete": True,
        "author_association": "MEMBER",
        "author_login": "alice",
        "ci_state": "passing",
        "ci_blocked_by": [],
        "base_is_default": True,
        "head_is_fork": False,
        "model_risk": None,
    }
    base.update(kw)
    return TierFacts(**base)


def run(f: TierFacts | None = None, c: TierConfig | None = None) -> t.TierResult:
    return compute_tier(f or facts(), c or cfg())


# --- vocabulary pinned to the schema and the interface -----------------------------------------


def test_reason_codes_equal_schema_enum() -> None:
    enum = set(load_schema("defs")["$defs"]["tier_reason"]["enum"])
    assert set(t.REASON_TIER) == enum


def test_reason_tiers_equal_interface_table() -> None:
    assert {c: v for c, v in t.REASON_TIER.items() if v == 3} == {
        c: 3
        for c in (
            "off_limits size_unknown files_incomplete author_untrusted ci_not_passing "
            "base_not_default fork_not_allowed input_missing model_risk_high"
        ).split()
    }
    assert {c for c, v in t.REASON_TIER.items() if v == 2} == {
        "lines_high",
        "files_high",
        "sensitive_path",
        "model_risk_medium",
    }
    assert {c for c, v in t.REASON_TIER.items() if v == 1} == {"lines_medium", "files_medium"}


# --- golden table: one test per row ------------------------------------------------------------


def test_clean_pr_is_tier_0() -> None:
    r = run()
    assert (r.tier, r.reasons) == (0, ())


def test_off_limits() -> None:
    r = run(facts(files=[ff(".github/workflows/ci.yml")]))
    assert r.tier == 3 and "off_limits" in r.reasons


def test_size_unknown_changed_files_null() -> None:
    r = run(facts(changed_files=None))
    assert r.tier == 3 and "size_unknown" in r.reasons


def test_size_unknown_totals_null_and_files_without_counts() -> None:
    r = run(facts(additions=None, deletions=None, files=[ff(additions=None, deletions=None)]))
    assert r.tier == 3 and "size_unknown" in r.reasons


def test_size_unknown_one_total_null() -> None:
    r = run(facts(additions=None, files=[ff(additions=None)]))
    assert r.tier == 3 and "size_unknown" in r.reasons


def test_totals_null_but_files_complete_with_counts_sums() -> None:
    f = facts(
        additions=None,
        deletions=None,
        changed_files=2,
        files=[ff("a.py", additions=20, deletions=0), ff("b.py", additions=20, deletions=11)],
    )
    r = run(f)
    assert r.tier == 1 and r.reasons == ("lines_medium",)  # 51 lines


def test_files_incomplete() -> None:
    r = run(facts(files_complete=False))
    assert r.tier == 3 and "files_incomplete" in r.reasons
    assert "size_unknown" not in r.reasons  # totals are known


def test_files_incomplete_without_totals_is_also_size_unknown() -> None:
    r = run(facts(files_complete=False, additions=None, deletions=None))
    assert {"files_incomplete", "size_unknown"} <= set(r.reasons)


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_author_trusted_associations(assoc: str) -> None:
    assert run(facts(author_association=assoc)).tier == 0


@pytest.mark.parametrize(
    "assoc",
    ["CONTRIBUTOR", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "NONE", "MANNEQUIN", "owner", ""],
)
def test_author_untrusted(assoc: str) -> None:
    r = run(facts(author_association=assoc))
    assert r.tier == 3 and "author_untrusted" in r.reasons


def test_gitlab_null_association_untrusted_by_default() -> None:
    r = run(facts(author_association=None))
    assert r.tier == 3 and "author_untrusted" in r.reasons


def test_gitlab_null_association_trusted_by_login_case_insensitive() -> None:
    c = cfg(trusted_authors=["Alice"])
    assert run(facts(author_association=None, author_login="ALICE"), c).tier == 0


def test_trusted_login_does_not_lift_a_github_association() -> None:
    c = cfg(trusted_authors=["alice"])
    r = run(facts(author_association="NONE", author_login="alice"), c)
    assert r.tier == 3 and "author_untrusted" in r.reasons


def test_trusted_login_needs_ascii_fold_only() -> None:
    c = cfg(trusted_authors=["sam"])
    r = run(facts(author_association=None, author_login="ſam"), c)  # long s
    assert "author_untrusted" in r.reasons


def test_gitlab_null_association_unknown_login_untrusted() -> None:
    c = cfg(trusted_authors=["alice"])
    assert "author_untrusted" in run(facts(author_association=None, author_login=None), c).reasons


@pytest.mark.parametrize("state", ["failing", "pending", "none", "skipped", "PASSING", "", "x"])
def test_ci_not_passing_state(state: str) -> None:
    r = run(facts(ci_state=state))
    assert r.tier == 3 and "ci_not_passing" in r.reasons


@pytest.mark.parametrize("code", ["checks_failing", "checks_pending", "checks_absent", "other"])
def test_ci_blocked_by_checks_or_other(code: str) -> None:
    r = run(facts(ci_blocked_by=[code]))
    assert r.tier == 3 and "ci_not_passing" in r.reasons


@pytest.mark.parametrize("code", ["review_required", "conflicts", "draft", "mergeability_unknown"])
def test_ci_blocked_by_other_codes_are_not_ci(code: str) -> None:
    assert run(facts(ci_blocked_by=[code])).tier == 0


@pytest.mark.parametrize("v", [False, None])
def test_base_not_default(v: bool | None) -> None:
    r = run(facts(base_is_default=v))
    assert r.tier == 3 and "base_not_default" in r.reasons


def test_fork_allowed_by_default() -> None:
    assert run(facts(head_is_fork=True)).tier == 0


def test_fork_not_allowed() -> None:
    r = run(facts(head_is_fork=True), cfg(allow_forks=False))
    assert r.tier == 3 and "fork_not_allowed" in r.reasons


def test_fork_unknown_fails_only_when_forks_are_banned() -> None:
    assert run(facts(head_is_fork=None)).tier == 0
    r = run(facts(head_is_fork=None), cfg(allow_forks=False))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_input_missing_files_read_failed() -> None:
    r = run(facts(files=None))
    assert r.tier == 3 and "input_missing" in r.reasons


@pytest.mark.parametrize(
    "bad",
    [
        '"quoted"',
        "",
        "/abs",
        "a//b",
        "a/./b",
        "../x",
        "a\\b",
        "a\x00b",
        "a\nb",
        "a\x7fb",
        "x" * 4097,
    ],
)
def test_input_missing_bad_path_even_with_empty_globs(bad: str) -> None:
    c = cfg(off_limits=[], sensitive_globs=[])
    r = run(facts(files=[ff(bad)]), c)
    assert r.tier == 3 and "input_missing" in r.reasons


def test_bad_previous_path() -> None:
    r = run(facts(files=[ff("b.py", "renamed", previous_path="../a.py")]))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_non_string_path() -> None:
    r = run(facts(files=[ff(None)]))  # type: ignore[arg-type]
    assert r.tier == 3 and "input_missing" in r.reasons


def test_lone_surrogate_path() -> None:
    r = run(facts(files=[ff("a\ud800b")]))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_renamed_with_null_previous_path_is_input_missing() -> None:
    r = run(facts(files=[ff("b.py", "renamed", previous_path=None)]))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_renamed_from_off_limits_path() -> None:
    r = run(facts(files=[ff("docs/a.md", "renamed", previous_path=".github/workflows/ci.yml")]))
    assert r.tier == 3 and "off_limits" in r.reasons


def test_unknown_status_is_input_missing() -> None:
    for s in ("copied", "removed", "", None, "MODIFIED", ["x"], {}, 5):
        r = run(facts(files=[ff(status=s)]))  # type: ignore[arg-type]
        assert r.tier == 3 and "input_missing" in r.reasons, s


def test_duplicate_listed_paths_are_input_missing() -> None:
    r = run(facts(files=[ff("a.py"), ff("a.py")], changed_files=2))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_judgment_9_shortcut_still_validates_later_paths() -> None:
    """Veto and sensitive both hit, then a later invalid path still fails closed."""
    c = cfg(sensitive_globs=["src/**"])
    hits = [ff(".github/ci.yml"), ff("src/a.py")]
    for bad in (ff("/bad"), ff("ok.py", "renamed", previous_path="/bad")):
        r = run(facts(files=[*hits, bad], changed_files=3), c)
        assert r.tier == 3 and "input_missing" in r.reasons, bad
    r = run(facts(files=[ff(".github/ci.yml", "renamed", previous_path="a//b")]))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_input_missing_unknown_snapshot_facts() -> None:
    for kw in (
        {"author_association": MISSING},
        {"ci_state": None},
        {"ci_blocked_by": None},
        {"files_complete": None},
    ):
        r = run(facts(**kw))
        assert r.tier == 3 and "input_missing" in r.reasons, kw


def test_default_facts_are_tier_3() -> None:
    r = compute_tier(TierFacts(), cfg())
    assert r.tier == 3 and "input_missing" in r.reasons


@pytest.mark.parametrize("bad", [-1, True, "5", 1.5, float("nan")])
def test_malformed_counts_are_input_missing(bad: Any) -> None:
    for kw in ({"additions": bad}, {"deletions": bad}, {"changed_files": bad}):
        r = run(facts(**kw))
        assert r.tier == 3 and "input_missing" in r.reasons, kw


def test_count_mismatch_on_complete_list_is_input_missing() -> None:
    r = run(facts(changed_files=2))  # one file listed, complete
    assert r.tier == 3 and "input_missing" in r.reasons


def test_model_risk_high() -> None:
    r = run(facts(model_risk="high"))
    assert r.tier == 3 and "model_risk_high" in r.reasons


def test_model_risk_medium_is_tier_2() -> None:
    r = run(facts(model_risk="medium"))
    assert (r.tier, r.reasons) == (2, ("model_risk_medium",))


def test_model_risk_low_changes_nothing() -> None:
    assert run(facts(model_risk="low")) == run()


@pytest.mark.parametrize("v", ["HIGH", "critical", "", 3])
def test_model_risk_unknown_value_fails_closed(v: Any) -> None:
    r = run(facts(model_risk=v))
    assert r.tier == 3 and "input_missing" in r.reasons


def test_lines_high() -> None:
    r = run(facts(additions=200, deletions=101))
    assert (r.tier, r.reasons) == (2, ("lines_high",))


def test_lines_medium() -> None:
    r = run(facts(additions=30, deletions=21))
    assert (r.tier, r.reasons) == (1, ("lines_medium",))


def test_files_high() -> None:
    fs = [ff(f"src/f{i}.py") for i in range(16)]
    r = run(facts(files=fs, changed_files=16, additions=16, deletions=0))
    assert (r.tier, r.reasons) == (2, ("files_high",))


def test_files_medium() -> None:
    fs = [ff(f"src/f{i}.py") for i in range(4)]
    r = run(facts(files=fs, changed_files=4, additions=4, deletions=0))
    assert (r.tier, r.reasons) == (1, ("files_medium",))


def test_sensitive_path() -> None:
    r = run(facts(files=[ff("src/Billing/x.py")]), cfg(sensitive_globs=["**/billing/**"]))
    assert (r.tier, r.reasons) == (2, ("sensitive_path",))


def test_sensitive_path_on_previous_path() -> None:
    f = facts(files=[ff("src/x.py", "renamed", previous_path="billing/x.py")])
    r = run(f, cfg(sensitive_globs=["billing/**"]))
    assert "sensitive_path" in r.reasons


def test_sensitive_default_none() -> None:
    assert run(facts(files=[ff("billing/x.py")])).tier == 0


# --- thresholds: edges --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "tier"), [(0, 0), (50, 0), (51, 1), (300, 1), (301, 2), (10**12, 2)]
)
def test_lines_edges(lines: int, tier: int) -> None:
    assert run(facts(additions=lines, deletions=0)).tier == tier


@pytest.mark.parametrize("n,tier", [(0, 0), (3, 0), (4, 1), (15, 1), (16, 2)])
def test_files_edges(n: int, tier: int) -> None:
    fs = [ff(f"src/f{i}.py", additions=0, deletions=0) for i in range(n)]
    assert run(facts(files=fs, changed_files=n, additions=0, deletions=0)).tier == tier


def test_custom_thresholds() -> None:
    c = cfg(lines=(0, 1), files=(0, 1))
    one = facts(additions=1, deletions=0, files=[ff(additions=1, deletions=0)])
    assert run(one, c).reasons == ("lines_medium", "files_medium")
    two = facts(additions=1, deletions=1, files=[ff(additions=1, deletions=1)])
    assert run(two, c).reasons == ("lines_high", "files_medium")


def test_only_highest_band_per_metric_is_reported() -> None:
    r = run(facts(additions=400, deletions=0))
    assert "lines_medium" not in r.reasons


def test_empty_file_list_complete_zero_changes() -> None:
    f = facts(files=[], changed_files=0, additions=0, deletions=0)
    assert run(f).tier == 0


def test_empty_file_list_but_changes_claimed() -> None:
    r = run(facts(files=[], changed_files=3))
    assert r.tier == 3


def test_tier_is_max_and_reasons_are_all_triggered_in_canonical_order() -> None:
    f = facts(
        files=[ff(".env")], additions=400, deletions=0, model_risk="medium", base_is_default=False
    )
    r = run(f)
    assert r.tier == 3
    assert r.reasons == ("off_limits", "base_not_default", "lines_high", "model_risk_medium")


# --- hostile paths and facts --------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".ENV",
        "Makefile",
        "SRC/AUTH/login.py",
        "sub/.GitHub/x",  # not anchored: .github/** only at root
        "certs/SERVER.PEM",
        "CLAUDE.md",
        "docs/CLAUDE-extra.md",
        ".gitmodules",
        "vendor/Dockerfile.dev",
    ],
)
def test_case_variants_and_default_list(path: str) -> None:
    r = run(facts(files=[ff(path)]))
    expected = path != "sub/.GitHub/x"
    assert ("off_limits" in r.reasons) is expected


def test_symlink_or_submodule_named_paths_are_just_paths() -> None:
    assert run(facts(files=[ff("link-to-etc"), ff("vendor/lib")], changed_files=2)).tier == 0
    assert "off_limits" in run(facts(files=[ff(".gitmodules")])).reasons


def test_unicode_paths_pass_and_do_not_fold() -> None:
    f = facts(files=[ff("src/café/日本.py")])
    assert run(f).tier == 0
    with pytest.raises(ValueError):  # globs are ASCII only, so no non-ASCII folding question
        cfg(sensitive_globs=["é/**"])
    assert "sensitive_path" not in run(f, cfg(sensitive_globs=["cafe/**", "?/**"])).reasons


def test_deleted_and_mode_change_like_files_still_checked() -> None:
    f = facts(files=[ff(".env", "deleted", additions=0, deletions=3)])
    assert "off_limits" in run(f).reasons


def test_binary_file_null_counts_with_totals_present() -> None:
    f = facts(files=[ff("img.png", additions=None, deletions=None)])
    assert run(f).tier == 0


def test_nul_in_login_does_not_crash() -> None:
    c = cfg(trusted_authors=["alice"])
    r = run(facts(author_association=None, author_login="alice\x00"), c)
    assert "author_untrusted" in r.reasons


def test_huge_file_list_is_linear() -> None:
    n = t.MAX_FILES_CHECKED
    fs = [ff(f"src/pkg{i % 97}/mod{i}.py", additions=0, deletions=0) for i in range(n)]
    f = facts(files=fs, changed_files=n, additions=0, deletions=0)
    c = cfg(sensitive_globs=["**/billing/**", "*.lock", "a/**/b/**/c"])
    start = time.monotonic()
    r = compute_tier(f, c)
    assert time.monotonic() - start < 20
    assert r.reasons == ("files_high",)


def test_huge_path_and_pathological_glob_do_not_blow_up() -> None:
    c = cfg(sensitive_globs=["**/**/**/x"], off_limits=["**/a/**/a/**/zz"])
    p = "/".join(["a"] * 1500)  # 3000 chars
    start = time.monotonic()
    run(facts(files=[ff(p)]), c)
    assert time.monotonic() - start < 10


def _caps_ok(r: t.TierResult) -> None:
    assert r.tier == 3
    assert "size_unknown" in r.reasons and "files_incomplete" in r.reasons


def test_too_many_files_is_tier_3_without_matching() -> None:
    n = t.MAX_FILES_CHECKED + 1
    fs = [ff(f"src/f{i}.py", additions=0, deletions=0) for i in range(n)]
    start = time.monotonic()
    r = run(facts(files=fs, changed_files=n, additions=0, deletions=0))
    assert time.monotonic() - start < 5
    _caps_ok(r)


def test_changed_files_above_cap_is_tier_3() -> None:
    r = run(facts(changed_files=t.MAX_FILES_CHECKED + 1, files_complete=False))
    _caps_ok(r)


def test_huge_total_path_chars_is_tier_3_quickly() -> None:
    p = "/".join(["a"] * 2000)  # 3999 chars
    k = t.MAX_PATH_CHARS // len(p) + 1
    fs = [ff(f"{i}/{p}") for i in range(k)]
    start = time.monotonic()
    r = run(facts(files=fs, changed_files=k))
    assert time.monotonic() - start < 5
    _caps_ok(r)


def test_previous_path_counts_toward_char_cap() -> None:
    r = run(facts(files=[ff("b" * 10, "renamed", previous_path="c" * t.MAX_PATH_CHARS)]))
    _caps_ok(r)


def test_cap_boundaries_are_processed_normally() -> None:
    n = t.MAX_FILES_CHECKED
    fs = [ff(f"s/f{i}.py", additions=0, deletions=0) for i in range(n)]
    r = run(facts(files=fs, changed_files=n, additions=0, deletions=0))
    assert r.reasons == ("files_high",)
    path_len = 4000
    k = t.MAX_PATH_CHARS // path_len
    fs2 = [ff(f"{i:04d}" + "x" * (path_len - 4)) for i in range(k)]
    assert sum(len(f.path) for f in fs2) == t.MAX_PATH_CHARS
    r2 = run(facts(files=fs2, changed_files=k, additions=2 * k, deletions=0), cfg(files=(100, 200)))
    assert "size_unknown" not in r2.reasons and "files_incomplete" not in r2.reasons


def test_config_rejects_bad_list_params_and_flags() -> None:
    for kw in (
        {"off_limits": ".github/**"},
        {"sensitive_globs": "src/**"},
        {"trusted_authors": "alice"},
        {"trusted_authors": [""]},
        {"trusted_authors": [5]},
        {"trusted_authors": None},
        {"allow_forks": "false"},
        {"allow_forks": 0},
        {"allow_forks": None},
    ):
        with pytest.raises(ValueError):
            cfg(**kw)


def test_config_rejects_bad_thresholds() -> None:
    for kw in ({"lines": (5, 1)}, {"files": (-1, 3)}, {"lines": (1,)}, {"files": (1.5, 3)}):
        with pytest.raises(ValueError):
            cfg(**kw)


def test_config_rejects_invalid_glob() -> None:
    with pytest.raises(ValueError):
        cfg(off_limits=["a\\b"])


def test_result_is_immutable() -> None:
    r = run()
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.tier = 0  # type: ignore[misc]


# --- repo overrides can only be stricter (through the config's effective settings) -------------


def test_from_settings_uses_effective_repo_values() -> None:
    from review_watch.config import RepoSettings

    s = RepoSettings.model_validate(
        {
            "max_rounds": 1,
            "max_attempts": 1,
            "max_concurrent": 1,
            "tiers": {
                "lines": [10, 20],
                "files": [1, 2],
                "sensitive_globs": ["secret/**"],
                "allow_forks": False,
            },
            "max_post_tier": 1,
            "max_approve_tier": 0,
            "off_limits": ["internal/**"],
            "auto_post": {"enabled": False, "policy": "p"},
            "auto_approve": {"enabled": False, "policy": "p", "paths": []},
            "review_skill": None,
        }
    )
    c = TierConfig.from_settings(s, trusted_authors=["bob"])
    assert c.lines == (10, 20) and c.files == (1, 2) and c.allow_forks is False
    assert "off_limits" in run(facts(files=[ff("internal/x")]), c).reasons
    assert "sensitive_path" in run(facts(files=[ff("secret/x")]), c).reasons
    assert (
        "author_untrusted" not in run(facts(author_association=None, author_login="BOB"), c).reasons
    )


# --- properties: determinism, order independence, totality, monotonicity -----------------------

_PATHS = [
    "src/a.py",
    "src/b.py",
    "docs/readme.md",
    ".github/workflows/x.yml",
    "billing/ledger.py",
    "BILLING/x.py",
    "src/auth/login.py",
    ".env",
    "a b/c.txt",
    "x/é.py",
    "bad//path",
    "../up",
]


def _rand_file(rng: random.Random) -> FileFact:
    status = rng.choice(["added", "modified", "deleted", "renamed", "renamed"])
    prev = rng.choice(_PATHS) if status == "renamed" and rng.random() < 0.8 else None
    n = rng.choice([None, 0, 1, 40, 400])
    return FileFact(rng.choice(_PATHS), prev, status, n, rng.choice([None, 0, 5]))


def _rand_facts(rng: random.Random) -> TierFacts:
    files = [_rand_file(rng) for _ in range(rng.randint(0, 6))]
    return TierFacts(
        additions=rng.choice([None, 0, 10, 100, 1000]),
        deletions=rng.choice([None, 0, 10, 100]),
        changed_files=rng.choice([None, len(files), len(files) + 1, 20]),
        files=rng.choice([files, files, files, None]),
        files_complete=rng.choice([True, True, False, None]),
        author_association=rng.choice(["OWNER", "NONE", None, MISSING]),
        author_login=rng.choice(["alice", "bob", None]),
        ci_state=rng.choice(["passing", "passing", "failing", None]),
        ci_blocked_by=rng.choice([[], [], ["checks_failing"], ["conflicts"], None]),
        base_is_default=rng.choice([True, True, False, None]),
        head_is_fork=rng.choice([True, False, None]),
        model_risk=rng.choice([None, "low", "medium", "high", "weird"]),
    )


def _rand_cfg(rng: random.Random) -> TierConfig:
    lo = rng.choice([0, 10, 50])
    return cfg(
        lines=(lo, lo + rng.choice([0, 100, 250])),
        files=(rng.choice([0, 2, 3]), rng.choice([3, 5, 15])),
        sensitive_globs=rng.choice([[], ["billing/**"], ["**/auth/**", "*.md"]]),
        off_limits=rng.choice([[], list(DEFAULT_OFF_LIMITS), [".env"]]),
        trusted_authors=rng.choice([[], ["alice"]]),
        allow_forks=rng.choice([True, False]),
    )


def test_totality_and_determinism_and_order_independence() -> None:
    rng = random.Random(18)
    for _ in range(1500):
        f, c = _rand_facts(rng), _rand_cfg(rng)
        r = compute_tier(f, c)
        assert r.tier in (0, 1, 2, 3)
        assert r.tier == max((t.REASON_TIER[x] for x in r.reasons), default=0)
        assert set(r.reasons) <= set(t.REASON_TIER)
        assert len(set(r.reasons)) == len(r.reasons)
        assert compute_tier(f, c) == r
        if f.files:
            shuffled = list(f.files)
            rng.shuffle(shuffled)
            assert compute_tier(dataclasses.replace(f, files=shuffled), c) == r


def test_monotone_adding_a_file_never_lowers() -> None:
    rng = random.Random(7)
    for _ in range(1500):
        f, c = _rand_facts(rng), _rand_cfg(rng)
        if f.files is None:
            continue
        more = dataclasses.replace(f, files=[*f.files, _rand_file(rng)])
        assert compute_tier(more, c).tier >= compute_tier(f, c).tier


def test_monotone_adding_a_sensitive_glob_or_off_limits_never_lowers() -> None:
    rng = random.Random(11)
    for _ in range(800):
        f = _rand_facts(rng)
        sens = rng.choice([[], ["billing/**"]])
        off = rng.choice([[], [".env"]])
        base = cfg(sensitive_globs=sens, off_limits=off)
        more = cfg(sensitive_globs=[*sens, "src/**"], off_limits=[*off, "docs/**"])
        assert compute_tier(f, more).tier >= compute_tier(f, base).tier


def test_monotone_stricter_thresholds_and_forks_never_lower() -> None:
    rng = random.Random(13)
    for _ in range(800):
        f = _rand_facts(rng)
        loose = cfg(lines=(50, 300), files=(3, 15), allow_forks=True)
        strict = cfg(lines=(10, 100), files=(1, 5), allow_forks=False)
        assert compute_tier(f, strict).tier >= compute_tier(f, loose).tier


def test_monotone_removing_a_fact_never_lowers() -> None:
    """Consistent facts only: the totals equal the file sums, and a null association only occurs
    on a platform that has none. Inconsistent facts are an accepted hole (docs/interface.md).

    ``model_risk`` is excluded by design: a stored ``high`` becoming ``None`` legitimately
    lowers the tier.
    """
    rng = random.Random(17)
    removable: dict[str, Any] = {
        "additions": None,
        "deletions": None,
        "changed_files": None,
        "files": None,
        "files_complete": None,
        "author_association": MISSING,
        "ci_state": None,
        "ci_blocked_by": None,
        "base_is_default": None,
        "head_is_fork": None,
        "author_login": None,
    }
    for _ in range(600):
        n = rng.randint(0, 5)
        fs = [FileFact(f"src/f{i}.py", None, "modified", 3, 4) for i in range(n)]
        f = facts(files=fs, changed_files=n, additions=3 * n, deletions=4 * n)
        c = _rand_cfg(rng)
        before = compute_tier(f, c).tier
        key = rng.choice(list(removable))
        after = compute_tier(dataclasses.replace(f, **{key: removable[key]}), c).tier
        assert after >= before, key


def test_monotone_model_risk_only_raises() -> None:
    rng = random.Random(19)
    for _ in range(300):
        f, c = _rand_facts(rng), _rand_cfg(rng)
        base = compute_tier(dataclasses.replace(f, model_risk=None), c).tier
        for risk in ("low", "medium", "high"):
            assert compute_tier(dataclasses.replace(f, model_risk=risk), c).tier >= base
