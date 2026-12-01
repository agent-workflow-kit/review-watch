"""The revert detector's inverse-diff rule (#44): ``revertdiff.verdict`` and ``is_exact_inverse``.

Real forgectl diffs (the pinned goldens, GitHub and GitLab) and hand-made inverses match; every
shape that is not an exact inverse, and every text the parser does not know, is no evidence; none
of it raises."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from review_watch import revertdiff as rd
from tests.pinned_schemas import PINNED

GOLDEN = PINNED / "forgectl" / "golden"


def _diff(name: str) -> str:
    return str(json.loads((GOLDEN / name).read_text(encoding="utf-8"))["diff"])


def _unprefix(path: str, prefix: str) -> str:
    return path if path.startswith("/dev/null") else path.removeprefix(prefix)


def invert(text: str) -> str:
    """The textual inverse of a diff written by forgectl: paths, headers and hunks swapped."""
    sections: list[list[str]] = []
    for line in text.rstrip("\n").split("\n"):
        if line.startswith("diff --git "):
            sections.append([])
        sections[-1].append(line)
    result: list[str] = []
    for lines in sections:
        old = new = ""
        extra: list[str] = []
        body: list[str] = []
        hunk = False
        for line in lines[1:]:
            if hunk:
                body.append(line)
            elif line.startswith("@@"):
                hunk = True
                body.append(line)
            elif line.startswith("--- "):
                old = line[4:]
            elif line.startswith("+++ "):
                new = line[4:]
            elif line.startswith("new file mode "):
                extra.append("deleted file mode " + line[len("new file mode ") :])
            elif line.startswith("deleted file mode "):
                extra.append("new file mode " + line[len("deleted file mode ") :])
            elif line.startswith("rename from "):
                extra.append("rename to " + line[len("rename from ") :])
            elif line.startswith("rename to "):
                extra.append("rename from " + line[len("rename to ") :])
        flipped = [
            "+" + x[1:] if x.startswith("-") else "-" + x[1:] if x.startswith("+") else x
            for x in body
        ]
        new_old = new if new.startswith("/dev/null") else "a/" + _unprefix(new, "b/")
        new_new = old if old.startswith("/dev/null") else "b/" + _unprefix(old, "a/")
        result += [lines[0], *extra, f"--- {new_old}", f"+++ {new_new}", *flipped]
    return "\n".join(result) + "\n"


def section(path: str, removed: list[str], added: list[str], ctx: str = "c") -> str:
    lines = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", "@@ -1,3 +1,3 @@"]
    lines += [f" {ctx}", *[f"-{x}" for x in removed], *[f"+{x}" for x in added]]
    return "\n".join(lines) + "\n"


P = section("a.py", ["old"], ["new"])
R = section("a.py", ["new"], ["old"])


@pytest.mark.parametrize("name", ["diff-github-open.json", "diff-gitlab-open.json"])
def test_a_golden_diff_and_its_inverse_match(name: str) -> None:
    text = _diff(name)
    assert rd.verdict(text, invert(text)) == rd.INVERSE
    assert rd.is_exact_inverse(text, invert(text))


@pytest.mark.parametrize("name", ["diff-github-open.json", "diff-gitlab-open.json"])
def test_a_diff_is_not_its_own_inverse(name: str) -> None:
    text = _diff(name)
    assert rd.verdict(text, text) == rd.DIFFERENT


def test_a_simple_revert_matches() -> None:
    assert rd.is_exact_inverse(P, R)


def test_hunk_numbers_and_far_context_are_ignored() -> None:
    other = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -40,2 +90,2 @@ def f():\n"
        " c\n-new\n+old\n"
    )
    assert rd.is_exact_inverse(P, other)


def test_a_partial_revert_is_no_evidence() -> None:
    p = section("a.py", ["one", "two"], ["x", "y"])
    r = section("a.py", ["x"], ["one"])
    assert rd.verdict(p, r) == rd.DIFFERENT


def test_an_extra_file_in_the_revert_is_no_evidence() -> None:
    assert rd.verdict(P, R + section("b.py", ["q"], ["r"])) == rd.DIFFERENT


def test_a_missing_file_in_the_revert_is_no_evidence() -> None:
    assert rd.verdict(P + section("b.py", ["q"], ["r"]), R) == rd.DIFFERENT


def test_an_extra_line_in_the_revert_is_no_evidence() -> None:
    r = section("a.py", ["new", "extra"], ["old"])
    assert rd.verdict(P, r) == rd.DIFFERENT


def test_a_different_path_is_no_evidence() -> None:
    assert rd.verdict(P, section("b.py", ["new"], ["old"])) == rd.DIFFERENT


def test_a_reordered_hunk_is_no_evidence() -> None:
    h = "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
    p = h + "@@ -1 +1 @@\n k\n-1\n+2\n@@ -9 +9 @@\n k\n-3\n+4\n"
    r_ok = h + "@@ -1 +1 @@\n k\n-2\n+1\n@@ -9 +9 @@\n k\n-4\n+3\n"
    r_bad = h + "@@ -1 +1 @@\n k\n-4\n+3\n@@ -9 +9 @@\n k\n-2\n+1\n"
    assert rd.is_exact_inverse(p, r_ok)
    assert rd.verdict(p, r_bad) == rd.DIFFERENT


def test_the_end_of_file_mark_must_be_on_both_sides() -> None:
    nl = "\\ No newline at end of file"
    p = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n k\n-x\n{nl}\n+y\n"
    same = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n k\n-y\n+x\n{nl}\n"
    other = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n k\n-y\n+x\n"
    assert rd.is_exact_inverse(p, same)
    assert rd.verdict(p, other) == rd.DIFFERENT


def test_a_mark_after_a_context_line_is_ignored_but_a_mark_alone_is_unparsed() -> None:
    nl = "\\ No newline at end of file"
    ok = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1,2 +1,2 @@\n ctx\n{nl}\n-x\n+y\n"
    assert rd.verdict(ok, ok) == rd.DIFFERENT
    bad = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n{nl}\n-x\n+y\n"
    assert rd.verdict(bad, bad) == rd.UNPARSED
    twice = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n{nl}\n{nl}\n+y\n"
    assert rd.verdict(twice, twice) == rd.UNPARSED


def test_added_and_deleted_files_with_modes_invert() -> None:
    p = (
        "diff --git a/n b/n\nnew file mode 100644\nindex 000..111\n--- /dev/null\n+++ b/n\n"
        "@@ -0,0 +1,2 @@\n+a\n+b\n"
    )
    r = (
        "diff --git a/n b/n\ndeleted file mode 100644\nindex 111..000\n--- a/n\n+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n-a\n-b\n"
    )
    assert rd.is_exact_inverse(p, r)
    wrong_mode = r.replace("100644", "100755")
    assert rd.verdict(p, wrong_mode) == rd.DIFFERENT


def test_a_mode_change_must_swap() -> None:
    head = "diff --git a/f b/f\n"
    body = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n k\n"
    p = head + "old mode 100644\nnew mode 100755\n" + body + "-a\n+b\n"
    ok = head + "old mode 100755\nnew mode 100644\n" + body + "-b\n+a\n"
    no_mode = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n k\n-b\n+a\n"
    assert rd.is_exact_inverse(p, ok)
    assert rd.verdict(p, no_mode) == rd.DIFFERENT


def test_a_rename_with_edits_inverts() -> None:
    hunk = "@@ -1 +1 @@\n k\n"
    p = f"diff --git a/o b/n\nrename from o\nrename to n\n--- a/o\n+++ b/n\n{hunk}-a\n+b\n"
    r = f"diff --git a/n b/o\nrename from n\nrename to o\n--- a/n\n+++ b/o\n{hunk}-b\n+a\n"
    assert rd.is_exact_inverse(p, r)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        "not a diff\n",
        "diff --git a/a b/a\n",  # no paths, no hunk
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n",  # no hunk
        "diff --git a/a b/a\nBinary files a/a and b/a differ\n",  # a binary notice
        "diff --git a/a b/a\nGIT binary patch\nliteral 1\n",
        "diff --git a/a b/a\nold mode 100644\nnew mode 100755\n",  # mode only
        "diff --git a/o b/n\nrename from o\nrename to n\n",  # pure rename
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\nsurprise\n",
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n\n+y\n",  # an empty line
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ bad @@\n-x\n+y\n",
        "diff --git a/a b/a\ncopy from a\ncopy to b\n--- a/a\n+++ b/b\n@@ -1 +1 @@\n-x\n+y\n",
        "diff --git a/a b/a\n--- a/a\nsurprise\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n",
        "--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n",  # no section header
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n ctx\n",  # no change at all
    ],
)
def test_text_the_parser_does_not_know_is_unparsed_and_never_evidence(text: str) -> None:
    assert rd.verdict(text, text) == rd.UNPARSED
    assert rd.verdict(P, text) == rd.UNPARSED
    assert rd.verdict(text, R) == rd.UNPARSED
    assert not rd.is_exact_inverse(text, R)


def test_a_duplicate_path_pair_is_unparsed() -> None:
    twice = P + P
    assert rd.verdict(twice, R + R) == rd.UNPARSED


def test_quoted_paths_with_a_tab_and_trailing_tabs_compare_as_written() -> None:
    head = 'diff --git "a/x\\ty" "b/x\\ty"\n--- "a/x\\ty"\t\n+++ "b/x\\ty"\t\n@@ -1 +1 @@\n k\n'
    p = head + "-a\n+b\n"
    r = head + "-b\n+a\n"
    assert rd.is_exact_inverse(p, r)
    other = r.replace("x\\ty", "x\\tz")
    assert rd.verdict(p, other) == rd.DIFFERENT


def test_unicode_and_hostile_content_lines_are_data() -> None:
    p = section("a.py", ["‮\u0000 diff --git a/x b/x", "-- not a header", "+++ nor this"], ["é"])
    r = section("a.py", ["é"], ["‮\u0000 diff --git a/x b/x", "-- not a header", "+++ nor this"])
    assert rd.is_exact_inverse(p, r)


def test_a_content_line_that_looks_like_a_section_header_is_content() -> None:
    p = section("a.py", ["diff --git a/q b/q"], ["x"])
    r = section("a.py", ["x"], ["diff --git a/q b/q"])
    assert rd.is_exact_inverse(p, r)


def test_a_ten_mib_diff_decides_correctly_and_does_not_raise() -> None:
    lines = [f"line number {i} of the file" for i in range(250_000)]
    p = section("big.txt", lines, [x.upper() for x in lines])
    r = section("big.txt", [x.upper() for x in lines], lines)
    assert len(p) > 10 * 1024 * 1024
    p10, r10 = p * 1, r * 1
    assert rd.is_exact_inverse(p10, r10)
    assert rd.verdict(p10, p10) == rd.DIFFERENT


@pytest.mark.parametrize("value", ["x" * 5, "\ud800", "diff --git " * 1000])
def test_it_never_raises(value: str) -> None:
    assert rd.verdict(value, value) in (rd.UNPARSED, rd.DIFFERENT, rd.INVERSE)


def test_the_module_keeps_nothing(tmp_path: Path) -> None:
    before = {p.name for p in tmp_path.iterdir()}
    rd.verdict(P, R)
    assert {p.name for p in tmp_path.iterdir()} == before


HEAD = "diff --git a/f b/f\n--- a/f\n+++ b/f\n"


def hunks(*bodies: str) -> str:
    return HEAD + "".join(f"@@ -1 +1 @@\n{b}" for b in bodies)


def test_two_hunks_folded_into_one_are_no_evidence() -> None:
    p = hunks(" k\n-A\n+B\n", " k\n-C\n+D\n")
    r = hunks(" k\n-B\n-D\n+A\n+C\n")
    assert rd.verdict(p, r) == rd.DIFFERENT


def test_a_blank_line_added_and_a_blank_line_removed_elsewhere_are_no_evidence() -> None:
    p = hunks(" k\n+\n")
    r = hunks(" z\n-\n")
    assert rd.verdict(p, r) == rd.DIFFERENT
    brace = hunks(" k\n+}\n")
    assert rd.verdict(brace, hunks(" z\n-}\n")) == rd.DIFFERENT


def test_a_genuine_multi_hunk_inverse_matches() -> None:
    p = hunks(" k\n-A\n+B\n", " m\n-C\n+D\n")
    r = hunks(" k\n-B\n+A\n", " m\n-D\n+C\n")
    assert rd.verdict(p, r) == rd.INVERSE


def test_blocks_must_pair_in_order_with_equal_context_between() -> None:
    p = hunks(" k\n-A\n+B\n mid\n-C\n+D\n")
    ok = hunks(" k\n-B\n+A\n mid\n-D\n+C\n")
    swapped_blocks = hunks(" k\n-D\n+C\n mid\n-B\n+A\n")
    other_mid = hunks(" k\n-B\n+A\n other\n-D\n+C\n")
    assert rd.verdict(p, ok) == rd.INVERSE
    assert rd.verdict(p, swapped_blocks) == rd.DIFFERENT
    assert rd.verdict(p, other_mid) == rd.DIFFERENT


def test_a_hunk_needs_an_equal_nonblank_anchor() -> None:
    p = hunks(" k\n-A\n+B\n")
    assert rd.verdict(p, hunks(" other\n-B\n+A\n")) == rd.DIFFERENT
    assert rd.verdict(p, hunks("-B\n+A\n")) == rd.DIFFERENT
    blank = hunks(" \n-A\n+B\n")
    assert rd.verdict(blank, hunks(" \n-B\n+A\n")) == rd.DIFFERENT


def test_an_anchor_after_the_changes_is_enough() -> None:
    p = hunks("-A\n+B\n tail\n")
    assert rd.verdict(p, hunks("-B\n+A\n tail\n")) == rd.INVERSE
    assert rd.verdict(p, hunks("-B\n+A\n tails\n")) == rd.DIFFERENT


def test_a_different_number_of_hunks_is_no_evidence() -> None:
    p = hunks(" k\n-A\n+B\n", " m\n-C\n+D\n")
    assert rd.verdict(p, hunks(" k\n-B\n+A\n")) == rd.DIFFERENT


def test_a_common_nearest_line_is_not_enough_without_equal_whole_context_runs() -> None:
    # a blank line added after a brace, a blank removed after a brace elsewhere
    p = hunks(" a\n b\n }\n+\n next1\n n2\n n3\n")
    r = hunks(" x\n y\n }\n-\n other1\n o2\n o3\n")
    assert rd.verdict(p, r) == rd.DIFFERENT
    # the same nearest line before, different trailing run and different leading run
    p = hunks(" aaa\n bbb\n ccc\n-old\n+new\n zzz\n")
    r = hunks(" qqq\n rrr\n ccc\n-new\n+old\n yyy\n")
    assert rd.verdict(p, r) == rd.DIFFERENT
    # the same nearest line after
    p = hunks(" ctx1\n return x\n-a\n+b\n }\n")
    r = hunks(" other\n return y\n-b\n+a\n }\n")
    assert rd.verdict(p, r) == rd.DIFFERENT


def test_equal_whole_context_runs_with_a_nonblank_anchor_are_an_inverse() -> None:
    p = hunks(" a\n b\n }\n-old\n+new\n n1\n n2\n")
    r = hunks(" a\n b\n }\n-new\n+old\n n1\n n2\n")
    assert rd.verdict(p, r) == rd.INVERSE
