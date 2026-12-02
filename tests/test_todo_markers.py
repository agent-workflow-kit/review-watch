"""Marker hygiene: every ``todo(#N)`` / ``TODO(#N)`` names an issue that is still open.

The test is offline (no ``gh`` call), so the open issues are listed by hand below. When an issue
closes, delete its markers (or repoint them to the open issue that now owns the work) and drop the
number from ``OPEN_MARKER_ISSUES``; when a marker needs a new owner, file the issue first, then add
its number here (kept sorted).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("src", "tests", "docs", "schemas")
SCAN_FILES = ("README.md", "CLAUDE.md")
MARKER = re.compile(r"\btodo\(#(\d+)\)", re.IGNORECASE)
LOOSE_MARKER = re.compile(r"\btodo\b(?!\(#\d+\))", re.IGNORECASE)

OPEN_MARKER_ISSUES: tuple[int, ...] = ()


def _files() -> list[Path]:
    found = [ROOT / name for name in SCAN_FILES if (ROOT / name).is_file()]
    for name in SCAN_DIRS:
        found += [
            p
            for p in sorted((ROOT / name).rglob("*"))
            if p.is_file() and p.suffix in {".py", ".md", ".json", ".txt"} and p != Path(__file__)
        ]
    return found


def _markers() -> list[tuple[Path, int, int]]:
    out = []
    for path in _files():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            out += [(path, lineno, int(m.group(1))) for m in MARKER.finditer(line)]
    return out


def test_allowlist_is_sorted_and_unique() -> None:
    assert list(OPEN_MARKER_ISSUES) == sorted(set(OPEN_MARKER_ISSUES))


def test_every_marker_names_a_known_open_issue() -> None:
    bad = [
        f"{p.relative_to(ROOT)}:{n}: todo(#{issue})"
        for p, n, issue in _markers()
        if issue not in OPEN_MARKER_ISSUES
    ]
    assert not bad, "markers naming an issue not in OPEN_MARKER_ISSUES:\n" + "\n".join(bad)


def test_every_allowlisted_issue_still_has_a_marker() -> None:
    used = {issue for _, _, issue in _markers()}
    assert used == set(OPEN_MARKER_ISSUES), sorted(set(OPEN_MARKER_ISSUES) ^ used)


def test_marker_pattern_catches_the_forms() -> None:
    assert MARKER.search("# TODO(#12): x") and MARKER.search("# todo(#7)")
    assert not MARKER.search("# TODO: x") and not MARKER.search("todo (#3)")


def test_no_todo_without_an_issue_number() -> None:
    bad = []
    for path in _files():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if LOOSE_MARKER.search(line):
                bad.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()[:80]}")
    assert not bad, "todo without (#N):\n" + "\n".join(bad)
