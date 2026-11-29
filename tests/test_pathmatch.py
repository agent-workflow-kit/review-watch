"""The path matcher (docs/interface.md, Path matching): golden table, validation, hostile input."""

from __future__ import annotations

import itertools
import random
import time

import pytest

from review_watch import pathmatch as pm
from review_watch.pathmatch import (
    InvalidPath,
    check_path,
    compile_glob,
    matches_any,
    validate_glob,
)

# --- golden table (the interface table plus the issue's acceptance list) --------------------

# (pattern, path, fold, expected)
GOLDEN = [
    (".github/**", ".github/workflows/ci.yml", True, True),
    (".github/**", "docs/.github/x.yml", True, False),
    (".github/**", ".github", True, True),
    (".github/**", ".github/CODEOWNERS", True, True),
    ("CODEOWNERS", "docs/CODEOWNERS", True, True),
    ("CODEOWNERS", "CODEOWNERS", True, True),
    ("**/auth/**", "src/Auth/login.py", True, True),
    ("**/auth/**", "src/Auth/login.py", False, False),
    ("docs/**", "Docs/x.md", True, True),
    ("docs/**", "Docs/x.md", False, False),
    ("*.pem", "certs/server.pem", True, True),
    ("Dockerfile*", "services/api/Dockerfile.prod", True, True),
    (".env.*", "config/.env.local", True, True),
    ("a/*.txt", "a/b.txt", True, True),
    ("a/*.txt", "a/c/b.txt", True, False),
    ("a/**/b.txt", "a/b.txt", True, True),
    ("a/**/b.txt", "a/x/y/b.txt", True, True),
    ("a/**", "a/b", True, True),
    # the default off_limits entries against the golden paths
    ("**/.vscode/**", "sub/.vscode/tasks.json", True, True),
    ("**/.cursor/**", "packages/a/.cursor/rules/x.mdc", True, True),
    ("**/.husky/**", "packages/a/.husky/pre-commit", True, True),
    ("**/.devcontainer/**", "sub/.devcontainer/devcontainer.json", True, True),
    ("**/.gemini/**", ".gemini/settings.json", True, True),
    (".windsurfrules", ".windsurfrules", True, True),
    (".circleci/**", "sub/.circleci/config.yml", True, False),
    (".circleci/**", ".circleci/config.yml", True, True),
]


@pytest.mark.parametrize(("pattern", "path", "fold", "expected"), GOLDEN)
def test_golden_table(pattern: str, path: str, fold: bool, expected: bool) -> None:
    assert compile_glob(pattern, fold=fold).matches(path) is expected


def test_dotfiles_are_matched_by_star() -> None:
    assert compile_glob("*", fold=True).matches(".env")
    assert compile_glob("a/*", fold=True).matches("a/.hidden")
    assert compile_glob("**", fold=True).matches(".git/config")


def test_star_and_question_never_cross_slash() -> None:
    g = compile_glob("a/*", fold=False)
    assert not g.matches("a/b/c")
    assert not compile_glob("a?b", fold=False).matches("a/b")
    assert compile_glob("a?b", fold=False).matches("axb")
    assert not compile_glob("a?b", fold=False).matches("ab")


def test_pattern_without_slash_matches_last_segment_only() -> None:
    g = compile_glob("secret", fold=True)
    assert g.matches("x/y/secret")
    assert not g.matches("secret/x")


def test_double_star_alone_matches_everything() -> None:
    g = compile_glob("**", fold=False)
    assert g.matches("a") and g.matches("a/b/c")


def test_double_star_zero_or_more_segments_anywhere() -> None:
    g = compile_glob("**/**/a/**/b", fold=False)
    assert g.matches("a/b")
    assert g.matches("x/a/y/z/b")
    assert not g.matches("a/c")


def test_repo_id_globs_have_no_any_depth_rule() -> None:
    g = compile_glob("secret", fold=True, any_depth=False)
    assert g.matches("secret")
    assert not g.matches("x/secret")
    assert compile_glob("git.example.com/**", fold=True, any_depth=False).matches(
        "git.example.com/team/repo"
    )
    assert compile_glob("**", fold=True, any_depth=False).matches("h/t/r")


# --- case folding ---------------------------------------------------------------------------


def test_fold_is_ascii_only() -> None:
    # U+212A KELVIN SIGN lowercases to "k" under str.lower(); it must not match "k".
    assert not compile_glob("k", fold=True).matches("K")
    assert not compile_glob("k", fold=True).matches("\u212a")
    # U+017F LATIN SMALL LETTER LONG S uppercases to "S".
    assert not compile_glob("s", fold=True).matches("ſ")
    assert not compile_glob("ss", fold=True).matches("ß")
    assert compile_glob("a?c", fold=True).matches("AéC")


def test_fold_folds_the_pattern_too() -> None:
    assert compile_glob("DOCS/**", fold=True).matches("docs/x")
    assert not compile_glob("DOCS/**", fold=False).matches("docs/x")


def test_unicode_is_not_normalized() -> None:
    nfc, nfd = "café", "café"
    assert not compile_glob("caf?", fold=True).matches(nfd)  # ? is one code point
    assert compile_glob("caf?", fold=True).matches(nfc)
    assert compile_glob("caf??", fold=True).matches(nfd)


# --- renames ----------------------------------------------------------------------------


def test_rename_matches_when_either_path_matches() -> None:
    g = [compile_glob(".github/**", fold=True)]
    assert matches_any(g, "docs/ci.yml", ".github/ci.yml")
    assert matches_any(g, ".github/ci.yml", "docs/ci.yml")
    assert not matches_any(g, "docs/a.yml", "docs/b.yml")
    assert not matches_any(g, "docs/a.yml", None)


def test_rename_to_allowlisted_name_from_elsewhere_does_not_match_allowlist() -> None:
    # The allowlist needs every changed path covered; matches_any is "any", so the caller
    # asks for each path (see all_match). A rename out of a protected area is not covered.
    allow = [compile_glob("docs/**", fold=False)]
    assert pm.all_match(allow, "docs/a.md", "docs/b.md")
    assert not pm.all_match(allow, "docs/a.md", ".github/b.md")
    assert not pm.all_match(allow, "docs/a.md", "src/b.md")
    assert pm.all_match(allow, "docs/a.md", None)
    assert not pm.all_match([], "docs/a.md", None)


def test_matches_any_rejects_a_bad_previous_path() -> None:
    g = [compile_glob("zzz", fold=True)]
    with pytest.raises(InvalidPath):
        matches_any(g, "ok.txt", '"quoted"')
    with pytest.raises(InvalidPath):
        pm.all_match(g, "zzz", "a\\b")


def test_matches_any_with_no_patterns_is_false_but_still_checks_paths() -> None:
    assert not matches_any([], "a")
    with pytest.raises(InvalidPath):
        matches_any([], "")


# --- validation refusals --------------------------------------------------------------------

BAD_PATTERNS = [
    "",
    "[a]1.pem",
    "a/{b,c}",
    "a\\b",
    "a//b",
    "a/",
    "/a",
    "./a",
    "a/./b",
    "../a",
    "a/..",
    "a**",
    "**a",
    "a/**b/c",
    "a/b**c",
    "****",
    "****/a",
    "*a*b*c*d",
    "?*a*b*c*",
    "**/**/**/**/a",
    "x" * 257,
    "a\x00b",
    "a\nb",
    "a b",
    "aé",
    "aK",
    "-a/\x7f",
    "a/b\n",
]


@pytest.mark.parametrize("pattern", BAD_PATTERNS, ids=lambda p: repr(p)[:30])
def test_bad_patterns_are_refused(pattern: str) -> None:
    with pytest.raises(ValueError):
        validate_glob(pattern)
    with pytest.raises(ValueError):
        compile_glob(pattern, fold=True)


def test_bad_pattern_is_refused_for_repo_ids_too() -> None:
    with pytest.raises(ValueError):
        compile_glob("a/{b,c}", fold=True, any_depth=False)


def test_allowlist_entry_needs_a_slash() -> None:
    with pytest.raises(ValueError, match="/"):
        pm.validate_allowlist_glob("x.md")
    assert pm.validate_allowlist_glob("docs/**") == "docs/**"
    with pytest.raises(ValueError):
        compile_glob("x.md", fold=False, require_slash=True)
    assert compile_glob("d/x.md", fold=False, require_slash=True).matches("d/x.md")


@pytest.mark.parametrize(
    "pattern",
    [
        "**",
        "*",
        "?",
        "a",
        "x" * 256,
        "*a*b*",
        "**/**/**/a",
        "a/**/**/**",
        "git.example.com:8443/**",
        "a@b+c-d_e.f:g",
        "-rf",
        "--help/**",
        "*-*-*",
    ],
)
def test_good_patterns_are_accepted(pattern: str) -> None:
    assert validate_glob(pattern) == pattern
    compile_glob(pattern, fold=True)


def test_validate_glob_is_the_one_config_uses() -> None:
    from review_watch import config

    assert config.validate_glob is validate_glob


# --- the raw-path check ---------------------------------------------------------------------

BAD_PATHS = [
    "",
    '"quoted/path"',
    '"',
    "a\\b",
    "\\",
    "a\x00b",
    "a\nb",
    "a\rb",
    "a\tb",
    "a\x1bb",
    "a\x7fb",
    "a\x85b",
    "a\ud800b",
    "/etc/passwd",
    "a//b",
    "a/",
    "a/b/",
    "./a",
    "a/./b",
    "../a",
    "a/../b",
    "a/..",
    ".",
    "..",
    "x" * 4097,
    "/".join(["a"] * 2049),
]


@pytest.mark.parametrize("path", BAD_PATHS, ids=lambda p: repr(p)[:30])
def test_bad_paths_fail_closed(path: str) -> None:
    with pytest.raises(InvalidPath):
        check_path(path)
    with pytest.raises(InvalidPath):
        compile_glob("**", fold=True).matches(path)  # never a quiet False


def test_invalid_path_is_a_value_error() -> None:
    assert issubclass(InvalidPath, ValueError)


@pytest.mark.parametrize(
    "path",
    [
        "a",
        "a/b.txt",
        ".github/CODEOWNERS",
        "-rf",
        "--force/x",
        "a b/c",
        "a..b",
        "...",
        "a/.../b",
        "..a/b",
        "café/☃.txt",
        "a/b‮c",  # bidi marks are legal filename characters; the matcher is not a sanitizer
        "x" * 4096,
        "'quoted'",
        "a/" + "b" * 255,
        "link -> target",
    ],
)
def test_good_paths_pass(path: str) -> None:
    assert check_path(path) == path


def test_symlink_looking_names_are_plain_names() -> None:
    assert compile_glob("*.pem", fold=True).matches("a/key.pem")
    assert compile_glob("a/*", fold=True).matches("a/link -> target")


def test_leading_dash_paths_are_matched_normally() -> None:
    assert compile_glob("-*", fold=True).matches("-rf")
    assert compile_glob("**/-*", fold=True).matches("x/-rf")


def test_a_trailing_newline_in_a_path_does_not_match_a_pattern() -> None:
    # "$"-style regex matching would accept "a.pem\n" for "*.pem"; here it is invalid.
    with pytest.raises(InvalidPath):
        compile_glob("*.pem", fold=True).matches("a.pem\n")


# --- bounds and speed -----------------------------------------------------------------------


def test_pattern_count_is_not_unbounded_by_the_matcher_api() -> None:
    # matches_any over many patterns stays linear in their number.
    globs = [compile_glob(f"d{i}/**", fold=True) for i in range(2000)]
    assert not matches_any(globs, "zzz/file")


def test_no_catastrophic_backtracking_in_a_segment() -> None:
    g = compile_glob("*a*a*a", fold=False)
    start = time.perf_counter()
    assert not g.matches("a" * 4000 + "b")
    assert time.perf_counter() - start < 2


def test_no_catastrophic_backtracking_across_segments() -> None:
    g = compile_glob("**/a/**/a/**/b", fold=False)
    path = "/".join(["a"] * 2000) + "/c"
    start = time.perf_counter()
    assert not g.matches(path)
    assert time.perf_counter() - start < 2


def test_question_marks_with_stars_are_bounded() -> None:
    g = compile_glob("*?*?*?" + "?" * 200 + "b", fold=False)
    start = time.perf_counter()
    assert not g.matches("a" * 4000)
    assert time.perf_counter() - start < 2


def test_longest_pattern_against_longest_path() -> None:
    g = compile_glob("/".join(["*"] * 128), fold=False)  # 255 characters
    assert g.matches("/".join(["x"] * 128))
    assert not g.matches("/".join(["x"] * 127))


# --- property test against a naive reference --------------------------------------------------


def _ref_seg(p: str, s: str) -> bool:
    if not p:
        return not s
    if p[0] == "*":
        return any(_ref_seg(p[1:], s[i:]) for i in range(len(s) + 1))
    if not s:
        return False
    if p[0] == "?" or p[0] == s[0]:
        return _ref_seg(p[1:], s[1:])
    return False


def _ref(pattern: str, path: str, any_depth: bool) -> bool:
    ps = pattern.split("/")
    if any_depth and "/" not in pattern:
        ps = ["**", *ps]
    xs = path.split("/")

    def go(i: int, j: int) -> bool:
        if i == len(ps):
            return j == len(xs)
        if ps[i] == "**":
            return any(go(i + 1, k) for k in range(j, len(xs) + 1))
        return j < len(xs) and _ref_seg(ps[i], xs[j]) and go(i + 1, j + 1)

    return go(0, 0)


def test_matches_the_reference_on_random_small_inputs() -> None:
    rng = random.Random(1729)
    pat_atoms = ["a", "b", "*", "?", ".", "A"]
    seg_atoms = ["a", "b", ".a", "A", "ab", "a.", "c"]
    checked = 0
    for _ in range(4000):
        segs = []
        for _ in range(rng.randint(1, 4)):
            if rng.random() < 0.25:
                segs.append("**")
            else:
                segs.append("".join(rng.choice(pat_atoms) for _ in range(rng.randint(1, 4))))
        pattern = "/".join(segs)
        try:
            validate_glob(pattern)
        except ValueError:
            continue
        path = "/".join(
            rng.choice(seg_atoms) + rng.choice(seg_atoms) + "x"[: rng.randint(0, 1)]
            for _ in range(rng.randint(1, 5))
        )
        for any_depth in (True, False):
            got = compile_glob(pattern, fold=False, any_depth=any_depth).matches(path)
            assert got == _ref(pattern, path, any_depth), (pattern, path, any_depth)
            checked += 1
    assert checked > 3000


def test_exhaustive_tiny_alphabet_against_the_reference() -> None:
    pats = ["".join(t) for n in (1, 2, 3) for t in itertools.product("a*?", repeat=n)]
    segs = ["", "a", "aa", "aaa"]
    for p in pats:
        if "**" in p:
            continue
        g = compile_glob(p, fold=False, any_depth=False)
        for s in segs[1:]:
            assert g.matches(s) == _ref(p, s, False), (p, s)


def test_fold_property_matches_lowercased_reference_for_ascii() -> None:
    rng = random.Random(7)
    letters = "abAB"
    for _ in range(500):
        p = "".join(rng.choice(letters + "*?") for _ in range(rng.randint(1, 5)))
        s = "".join(rng.choice(letters) for _ in range(rng.randint(1, 5)))
        if "**" in p:
            continue
        assert compile_glob(p, fold=True, any_depth=False).matches(s) == _ref(
            p.lower(), s.lower(), False
        )


# --- round 1 review items -------------------------------------------------------------------


def test_default_off_limits_match_the_issue_golden_paths() -> None:
    from review_watch.config import DEFAULT_OFF_LIMITS

    globs = [compile_glob(p, fold=True) for p in DEFAULT_OFF_LIMITS]
    for path in [
        "src/Auth/login.py",
        "sub/.vscode/tasks.json",
        "packages/a/.cursor/rules/x.mdc",
        "packages/a/.husky/pre-commit",
        "sub/.devcontainer/devcontainer.json",
        ".gemini/settings.json",
        ".windsurfrules",
        ".circleci/config.yml",
    ]:
        assert matches_any(globs, path), path
    assert not matches_any(globs, "sub/.circleci/config.yml")


def test_compile_veto_folds_and_matches_at_any_depth() -> None:
    g = pm.compile_veto("secret.txt")
    assert g.matches("a/b/SECRET.txt")
    assert pm.compile_veto("docs/**").matches("Docs/x.md")
    assert not pm.compile_veto("docs/**").matches("a/docs/x.md")  # slash: anchored


def test_compile_allowlist_is_exact_anchored_and_needs_a_slash() -> None:
    g = pm.compile_allowlist("docs/**")
    assert g.matches("docs/x.md")
    assert not g.matches("Docs/x.md")
    assert not g.matches("a/docs/x.md")
    with pytest.raises(ValueError, match="/"):
        pm.compile_allowlist("x.md")


def test_allowlist_double_star_needs_at_least_one_segment() -> None:
    g = pm.compile_allowlist("docs/**")
    assert g.matches("docs/a") and g.matches("docs/a/b/c")
    assert not g.matches("docs")  # a file named docs replacing a directory
    mid = pm.compile_allowlist("x/**/y")
    assert mid.matches("x/a/y") and mid.matches("x/a/b/y")
    assert not mid.matches("x/y")
    assert pm.compile_allowlist("x/**/**/y").matches("x/a/b/y")
    assert not pm.compile_allowlist("x/**/**/y").matches("x/a/y")
    assert pm.all_match([g], "docs/a") and not pm.all_match([g], "docs")
    # the vetoes stay permissive: zero segments still match
    assert pm.compile_veto("docs/**").matches("docs")
    assert pm.compile_veto("x/**/y").matches("x/y")


def test_compile_repo_id_folds_and_has_no_any_depth() -> None:
    g = pm.compile_repo_id("secret")
    assert g.matches("SECRET")
    assert not g.matches("h/secret")
    assert pm.compile_repo_id("Git.Example.com/**").matches("git.example.com/o/r")
    with pytest.raises(ValueError):
        pm.compile_repo_id("a/{b}")


@pytest.mark.parametrize("value", [None, 5, b"a/b", ["a"]])
def test_non_str_paths_raise_invalid_path(value: object) -> None:
    with pytest.raises(InvalidPath):
        check_path(value)  # type: ignore[arg-type]
    g = [pm.compile_veto("a")]
    with pytest.raises(InvalidPath):
        matches_any(g, value, "a")  # type: ignore[arg-type]
    if value is not None:  # None as previous_path means "not a rename"
        with pytest.raises(InvalidPath):
            matches_any(g, "a", value)  # type: ignore[arg-type]
        with pytest.raises(InvalidPath):
            pm.all_match(g, "a", value)  # type: ignore[arg-type]


def test_hand_built_glob_with_inconsistent_segments_is_refused() -> None:
    with pytest.raises(ValueError):
        pm.Glob("a/b", ("a", "c"), False, False)
    with pytest.raises(ValueError):
        pm.Glob("a[b]", ("a[b]",), False, False)
    with pytest.raises(ValueError):
        pm.Glob("A/b", ("A", "b"), True, False)  # fold=True needs folded segments
    assert pm.Glob("A/b", ("a", "b"), True, False).matches("a/b")  # a consistent one is accepted
    assert pm.Glob("a", ("**", "a"), False, True).matches("x/a")


def test_hand_built_glob_must_agree_with_its_any_depth_flag() -> None:
    with pytest.raises(ValueError):
        pm.Glob("a", ("**", "a"), False, False)  # a prefix needs any_depth=True
    with pytest.raises(ValueError):
        pm.Glob("a", ("a",), False, True)  # any_depth=True needs the prefix
    with pytest.raises(ValueError):
        pm.Glob("a/b", ("**", "a", "b"), False, True)  # no prefix for a pattern with "/"
    assert not pm.compile_repo_id("a").matches("x/a")
    assert pm.compile_veto("a").matches("x/a")


def test_triple_star_message_is_precise() -> None:
    with pytest.raises(ValueError, match="only as a whole segment.*at most three"):
        validate_glob("***")
