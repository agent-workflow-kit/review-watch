"""The inverse-diff rule of the revert detector (issue #44, design D-27).

One pure function, :func:`is_exact_inverse`: does the unified diff ``r_text`` (of a revert) undo the
unified diff ``p_text`` (of the reviewed change) exactly? The rules are those of the interface
section Revert detector, "Inverse diff rule":

* A diff is split into file sections at each line that starts with ``diff --git `` (and a space).
* In a section the old path is the text after ``--- `` and the new path the text after ``+++ ``
  (a leading ``a/`` or ``b/`` removed, one trailing tab removed, ``/dev/null`` kept), taken from the
  first two such lines before the first ``@@`` line.
* The changes are the section's hunk lines after its first ``@@`` line, in order: ``-`` removed,
  ``+`` added, a space context, ``@@`` a new hunk, ``\\ No newline at end of file`` a mark on the
  line before it.
* Anything else inside a hunk, a section without both path lines or without a hunk, two sections
  with the same path pair and an empty diff make the whole comparison fail (no evidence).
* R undoes P when both have the same number of sections and every P section with paths ``(a, b)``,
  removed lines X and added lines Y has exactly one R section with paths ``(b, a)``, removed lines
  Y and added lines X, hunk by hunk: both sections have the same number of hunks, paired in
  order; in a pair the change blocks (maximal runs of changed lines) are swapped one by one
  (end-of-file marks included), the context runs between blocks are equal, and the context line
  nearest the changes on at least one side (before the first block or after the last) is present
  in both, equal and not blank (a created or deleted file, whose one hunk is the whole file, needs
  no anchor). Hunk numbers are ignored.

Fail closed, beyond that text: a header line before the first path line that is not one of git's
known extended headers (a binary notice, a copy, anything unknown) fails the comparison, and the
mode and rename headers must be each other's inverse too. The function never raises and keeps
nothing: the text is compared in memory only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

_SECTION: Final = "diff --git "
_NO_NEWLINE: Final = "\\ No newline at end of file"
_HUNK: Final = re.compile(r"@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@")
_NULL: Final = "/dev/null"
# the extended header lines git writes before the path lines, and what each one is called here
_HEADERS: Final = {
    "new file mode ": "new_file_mode",
    "deleted file mode ": "deleted_file_mode",
    "old mode ": "old_mode",
    "new mode ": "new_mode",
    "rename from ": "rename_from",
    "rename to ": "rename_to",
}
_IGNORED: Final = ("index ", "similarity index ", "dissimilarity index ")
# (old, new) of the three header pairs that must swap
_SWAPS: Final = (
    ("new_file_mode", "deleted_file_mode"),
    ("old_mode", "new_mode"),
    ("rename_from", "rename_to"),
)

Line = tuple[str, bool]  # the text after the marker, and whether "\ No newline" followed it
Key = tuple[tuple[bool, str], tuple[bool, str]]


class _Unparsed(Exception):
    """The diff is not one this module understands (no evidence)."""


@dataclass
class _Block:
    """A maximal run of changed lines inside a hunk."""

    removed: list[Line] = field(default_factory=list)
    added: list[Line] = field(default_factory=list)


@dataclass
class _Hunk:
    """One hunk: its change blocks and the context runs around them. ``context`` holds one run
    before the first block, one between each pair of blocks and one after the last (a run may be
    empty); its length is the number of blocks plus one once the hunk is closed."""

    blocks: list[_Block] = field(default_factory=list)
    context: list[list[str]] = field(default_factory=lambda: [[]])
    in_block: bool = False

    def add(self, kind: str, text: str) -> None:
        if kind == " ":
            if self.in_block:
                self.context.append([])
                self.in_block = False
            self.context[-1].append(text)
            return
        if not self.in_block:
            self.blocks.append(_Block())
            self.in_block = True
        block = self.blocks[-1]
        (block.removed if kind == "-" else block.added).append((text, False))

    def mark(self, kind: str) -> None:
        if not self.in_block or kind not in ("-", "+"):
            return
        block = self.blocks[-1]
        target = block.removed if kind == "-" else block.added
        text_, _ = target[-1]
        target[-1] = (text_, True)

    def closed_context(self) -> list[list[str]]:
        return self.context + [[]] if self.in_block else self.context


@dataclass
class _Section:
    old: tuple[bool, str] | None = None
    new: tuple[bool, str] | None = None
    headers: dict[str, str] = field(default_factory=dict)
    hunks: list[_Hunk] = field(default_factory=list)

    def changed(self) -> bool:
        return any(block.removed or block.added for h in self.hunks for block in h.blocks)


def _path(text: str, prefix: str) -> tuple[bool, str]:
    """A path as written after ``---`` or ``+++``: one trailing tab and the ``a/`` or ``b/`` prefix
    removed; the quoted form (git's C-quoting) is compared as written, flagged apart."""
    if text.endswith("\t"):
        text = text[:-1]
    if text == _NULL:
        return (False, _NULL)
    quoted = len(text) >= 2 and text.startswith('"') and text.endswith('"')
    if quoted:
        text = text[1:-1]
    if text.startswith(prefix):
        text = text[len(prefix) :]
    if not text:
        raise _Unparsed
    return (quoted, text)


def _sections(text: str) -> list[_Section]:
    if not text:
        raise _Unparsed
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    if not lines or not lines[0].startswith(_SECTION):
        raise _Unparsed
    out: list[_Section] = []
    current: _Section | None = None
    in_hunk = False
    last: str | None = None  # the kind of the previous hunk line: "-", "+", " "
    for line in lines:
        if line.startswith(_SECTION):
            current = _Section()
            out.append(current)
            in_hunk, last = False, None
            continue
        assert current is not None
        if in_hunk or line.startswith("@@"):
            if line.startswith("@@"):
                if _HUNK.match(line) is None:
                    raise _Unparsed
                in_hunk, last = True, None
                current.hunks.append(_Hunk())
            elif line == _NO_NEWLINE:
                if last is None:
                    raise _Unparsed
                current.hunks[-1].mark(last)
                last = None
            elif line[:1] in ("-", "+", " "):
                last = line[0]
                current.hunks[-1].add(last, line[1:])
            else:
                raise _Unparsed
            continue
        _header(current, line)
    return out


def _header(section: _Section, line: str) -> None:
    if line.startswith("--- ") and section.old is None and section.new is None:
        section.old = _path(line[4:], "a/")
        return
    if line.startswith("+++ ") and section.old is not None and section.new is None:
        section.new = _path(line[4:], "b/")
        return
    if section.old is not None and section.new is None:
        raise _Unparsed  # something between the two path lines
    if section.old is not None:
        raise _Unparsed  # a header line after the path lines and before the first hunk
    for prefix, name in _HEADERS.items():
        if line.startswith(prefix):
            if name in section.headers:
                raise _Unparsed
            section.headers[name] = line[len(prefix) :]
            return
    if line.startswith(_IGNORED):
        return
    raise _Unparsed


def _index(sections: list[_Section]) -> dict[Key, _Section]:
    found: dict[Key, _Section] = {}
    for section in sections:
        if section.old is None or section.new is None or not section.hunks:
            raise _Unparsed
        if not section.changed():
            raise _Unparsed
        key = (section.old, section.new)
        if key in found:
            raise _Unparsed
        found[key] = section
    return found


def _swapped(p: _Section, r: _Section) -> bool:
    for a, b in _SWAPS:
        if p.headers.get(a) != r.headers.get(b) or p.headers.get(b) != r.headers.get(a):
            return False
    return True


def _anchor(p: list[str], r: list[str], last: bool) -> bool:
    """The context line nearest the changes (the last of a run before them, the first of a run
    after them) is present in both hunks, equal, and not blank."""
    if not p or not r:
        return False
    one, two = (p[-1], r[-1]) if last else (p[0], r[0])
    return one == two and one.strip() != ""


def _hunk_inverse(p: _Hunk, r: _Hunk, whole_file: bool) -> bool:
    if not p.blocks or len(p.blocks) != len(r.blocks):
        return False
    for a, b in zip(p.blocks, r.blocks, strict=True):
        if b.removed != a.added or b.added != a.removed:
            return False
    pc, rc = p.closed_context(), r.closed_context()
    if pc[1:-1] != rc[1:-1]:
        return False
    if whole_file:  # a created or deleted file: the hunk is the whole file, nothing to anchor to
        return True
    return _anchor(pc[0], rc[0], True) or _anchor(pc[-1], rc[-1], False)


def _inverse(p: _Section, r: _Section) -> bool:
    if len(p.hunks) != len(r.hunks):
        return False
    whole = (False, _NULL) in (p.old, p.new)
    return all(_hunk_inverse(a, b, whole) for a, b in zip(p.hunks, r.hunks, strict=True))


INVERSE: Final = "inverse"
DIFFERENT: Final = "different"
UNPARSED: Final = "unparsed"


def verdict(p_text: str, r_text: str) -> str:
    """``inverse`` when ``r_text`` undoes ``p_text`` section by section (module docstring),
    ``different`` when both parse and it does not, ``unparsed`` for text this module cannot read
    and for any internal failure. Only ``inverse`` is evidence."""
    try:
        p = _index(_sections(p_text))
        r = _index(_sections(r_text))
        if len(p) != len(r):
            return DIFFERENT
        for (old, new), section in p.items():
            other = r.get((new, old))
            if other is None:
                return DIFFERENT
            if not _inverse(section, other):
                return DIFFERENT
            if not _swapped(section, other):
                return DIFFERENT
        return INVERSE
    except Exception:  # noqa: BLE001 - _Unparsed, and fail closed on anything unforeseen
        return UNPARSED


def is_exact_inverse(p_text: str, r_text: str) -> bool:
    """True only when ``r_text`` undoes ``p_text`` (see :func:`verdict`); never raises."""
    return verdict(p_text, r_text) == INVERSE


__all__ = ["DIFFERENT", "INVERSE", "UNPARSED", "is_exact_inverse", "verdict"]
