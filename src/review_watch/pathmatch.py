"""The one path matcher (docs/interface.md, Path matching).

Every path glob in the tool (``off_limits``, ``tiers.sensitive_globs``, ``auto_approve.paths``
and the repo-id globs) is validated by :func:`validate_glob` and matched by :class:`Glob`.
It is not ``fnmatch`` and it uses no regular expressions, so there is no backtracking blowup:
a path is matched by walking its segments once against the set of pattern positions still
alive, and a segment by the classic linear wildcard walk.

Semantics
- Patterns and paths are split on ``/``. ``*`` and ``?`` match within one segment (``?`` is one
  code point); a ``**`` segment matches zero or more whole segments. A dot-leading name is an
  ordinary name: ``*`` matches ``.env``.
- With ``any_depth`` (the default, for path globs), a pattern without ``/`` matches the last
  segment at any depth; a pattern with ``/`` is anchored at the repo root.
- ``fold=True`` compares after ASCII case folding of both sides (``A-Z`` only: no Unicode
  folding, no normalization, so ``K`` U+212A never equals ``k``).
- A path is checked first (:func:`check_path`); an invalid path raises :class:`InvalidPath`
  and is never a quiet "no match", because "no match" fails open for a veto. Callers map
  ``InvalidPath`` to ``input_missing`` (tier) or ``facts_unbound`` (hard rules).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

__all__ = [
    "MAX_PATH_CHARS",
    "MAX_PATTERN_CHARS",
    "Glob",
    "InvalidPath",
    "all_match",
    "check_path",
    "compile_allowlist",
    "compile_glob",
    "compile_repo_id",
    "compile_veto",
    "matches_any",
    "validate_allowlist_glob",
    "validate_glob",
]

MAX_PATTERN_CHARS = 256
MAX_PATH_CHARS = 4096  # git's PATH_MAX

_GLOB_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._*?/:@+-")
_FOLD = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}
_DOUBLE = "**"


class InvalidPath(ValueError):
    """A changed path that cannot be matched safely: the caller must fail closed."""


def validate_glob(pattern: str) -> str:
    """Validate a repo-id or path glob (docs/interface.md, Path matching); return it."""
    if not pattern:
        raise ValueError("must not be empty")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(f"must be at most {MAX_PATTERN_CHARS} characters")
    if any(c in pattern for c in "[]{}\\"):
        raise ValueError(
            "contains [ ] { } or backslash, which are not allowed "
            "(there is no bracket class, alternation or escape)"
        )
    for at, c in enumerate(pattern):
        if c not in _GLOB_CHARS:
            raise ValueError(
                f"contains a disallowed character at index {at} "
                "(allowed: letters, digits and ._*?/:@+-)"
            )
    if pattern.startswith("/"):
        raise ValueError("must not start with /")
    segments = pattern.split("/")
    if "" in segments:
        raise ValueError("must not have an empty segment (a trailing / or //)")
    if any(s in {".", ".."} for s in segments):
        raise ValueError("must not have a . or .. segment")
    for seg in segments:
        if _DOUBLE in seg and seg != _DOUBLE:
            raise ValueError(
                "`**` may appear only as a whole segment, and a segment may have at most three `*`"
            )
        if seg != _DOUBLE and seg.count("*") > 3:
            raise ValueError("a segment may have at most three *")
    if segments.count(_DOUBLE) > 3:
        raise ValueError("at most three ** segments are allowed")
    return pattern


def validate_allowlist_glob(pattern: str) -> str:
    """``validate_glob`` plus the ``auto_approve.paths`` rule: the entry contains a ``/``."""
    validate_glob(pattern)
    if "/" not in pattern:
        raise ValueError("every auto_approve.paths entry must contain a /")
    return pattern


def check_path(path: str) -> str:
    """Return ``path`` if it is a plain repo-relative path; raise :class:`InvalidPath` if not.

    Refused: a non-``str`` (``None``, ``int``, ``bytes``), empty, longer than 4096 characters
    (characters, not bytes), starting with ``"`` (a quoted path), any backslash, any control
    (Cc) or lone surrogate (Cs) character (this covers NUL, newline and DEL), a leading or
    trailing ``/``, an empty segment, and a ``.`` or ``..`` segment.
    Git never reports such a path; accepting one could make a veto compare against a
    different path than the one acted on. This is not a sanitizer: bidirectional marks pass,
    and there is no Unicode normalization.
    """
    if not isinstance(path, str):
        raise InvalidPath(f"path is not a string ({type(path).__name__})")
    if not path:
        raise InvalidPath("path is empty")
    if len(path) > MAX_PATH_CHARS:
        raise InvalidPath(f"path is longer than {MAX_PATH_CHARS} characters")
    if path[0] == '"':
        raise InvalidPath("path starts with a quote")
    if "\\" in path:
        raise InvalidPath("path contains a backslash")
    for c in path:
        if c >= " " and c < "\x7f":
            continue
        if unicodedata.category(c) in {"Cc", "Cs"}:
            raise InvalidPath(f"path contains a control or surrogate character U+{ord(c):04X}")
    segments = path.split("/")
    if "" in segments:
        raise InvalidPath("path is absolute or has an empty segment")
    if any(s in {".", ".."} for s in segments):
        raise InvalidPath("path has a . or .. segment")
    return path


def _segment_match(pat: str, text: str) -> bool:
    """Wildcard match of one segment: ``*`` any run, ``?`` one character; no recursion."""
    p = t = 0
    star = -1
    mark = 0
    while t < len(text):
        if p < len(pat) and pat[p] == "*":
            star = p
            mark = t
            p += 1
        elif p < len(pat) and (pat[p] == "?" or pat[p] == text[t]):
            p += 1
            t += 1
        elif star >= 0:
            mark += 1
            t = mark
            p = star + 1
        else:
            return False
    while p < len(pat) and pat[p] == "*":
        p += 1
    return p == len(pat)


@dataclass(frozen=True)
class Glob:
    """A validated, compiled glob. Build with :func:`compile_veto`, :func:`compile_allowlist`
    or :func:`compile_repo_id`; a hand-built one is revalidated and must be consistent."""

    pattern: str
    segments: tuple[str, ...]
    fold: bool
    any_depth: bool
    strict_double: bool = False  # allowlist: every `**` segment matches one or more segments

    def __post_init__(self) -> None:
        validate_glob(self.pattern)
        text = self.pattern.translate(_FOLD) if self.fold else self.pattern
        expected = tuple(text.split("/"))
        if self.any_depth and "/" not in self.pattern:
            expected = (_DOUBLE, *expected)
        if self.segments != expected:
            raise ValueError("segments do not match the pattern and fold flag")

    def matches(self, path: str) -> bool:
        """Whether ``path`` matches; :class:`InvalidPath` if the path fails the raw check."""
        check_path(path)
        return self._matches(path)

    def _matches(self, path: str) -> bool:
        """Match an already checked path (callers validate once, not once per glob)."""
        text = path.translate(_FOLD) if self.fold else path
        segs = self.segments
        n = len(segs)
        strict = self.strict_double

        def close(states: set[int]) -> set[int]:
            if strict:
                return states  # no zero-segment `**`
            for i in range(n):  # states only move forward, one pass is a full closure
                if i in states and segs[i] == _DOUBLE:
                    states.add(i + 1)
            return states

        cur = close({0})
        for part in text.split("/"):
            nxt: set[int] = set()
            for i in cur:
                if i >= n:
                    continue
                if segs[i] == _DOUBLE:
                    nxt.add(i)
                    if strict:
                        nxt.add(i + 1)
                elif _segment_match(segs[i], part):
                    nxt.add(i + 1)
            if not nxt:
                return False
            cur = close(nxt)
        return n in cur


def compile_glob(
    pattern: str,
    *,
    fold: bool,
    any_depth: bool = True,
    require_slash: bool = False,
    strict_double: bool = False,
) -> Glob:
    """General compiler behind the three fixed constructors; callers use those instead.

    Validate and compile ``pattern``; ``ValueError`` if it breaks a validation rule.

    ``fold`` is ASCII case folding (vetoes and repo ids: True; ``auto_approve.paths``: False).
    ``any_depth`` is the rule that a pattern without ``/`` matches the last segment anywhere
    (path globs: True; repo-id globs: False). ``require_slash`` is the allowlist rule, and
    ``strict_double`` makes each ``**`` match at least one segment (allowlist: ``docs/**`` does
    not cover a file named ``docs``, ``x/**/y`` does not cover ``x/y``).
    """
    if require_slash:
        validate_allowlist_glob(pattern)
    else:
        validate_glob(pattern)
    text = pattern.translate(_FOLD) if fold else pattern
    segments = tuple(text.split("/"))
    if any_depth and "/" not in pattern:
        segments = (_DOUBLE, *segments)
    return Glob(pattern, segments, fold, any_depth, strict_double)


def compile_veto(pattern: str) -> Glob:
    """``off_limits`` and ``tiers.sensitive_globs``: ASCII-folded, any depth without ``/``."""
    return compile_glob(pattern, fold=True, any_depth=True)


def compile_allowlist(pattern: str) -> Glob:
    """``auto_approve.paths``: exact (no folding), anchored, the entry must contain ``/``, and
    every ``**`` matches one or more segments."""
    return compile_glob(
        pattern, fold=False, any_depth=False, require_slash=True, strict_double=True
    )


def compile_repo_id(pattern: str) -> Glob:
    """Repo-id globs (``include``, ``exclude``): ASCII-folded, no any-depth rule."""
    return compile_glob(pattern, fold=True, any_depth=False)


def _paths(path: str, previous_path: str | None) -> list[str]:
    """The changed paths, all checked (a bad one raises).

    ``previous_path=None`` means "not a rename", so it cannot be told from a rename whose
    previous path is missing. Callers must treat ``status == "renamed"`` with a null
    ``previous_path`` as a failed raw-path check (``input_missing`` in the tier,
    ``facts_unbound`` in the hard rules) before calling.
    """
    # The rename check lives in the callers: tiers.compute_tier (input_missing) and, through the
    # tier's input_missing, the hard rules (facts_unbound); tests/test_hardrules.py pins it.
    paths = [path] if previous_path is None else [path, previous_path]
    for p in paths:  # check both before matching anything: a bad one must raise
        check_path(p)
    return paths


def matches_any(globs: Iterable[Glob], path: str, previous_path: str | None = None) -> bool:
    """Veto question: does any glob match ``path`` or, for a rename, ``previous_path``?"""
    paths = _paths(path, previous_path)
    return any(g._matches(p) for g in globs for p in paths)


def all_match(globs: Sequence[Glob], path: str, previous_path: str | None = None) -> bool:
    """Allowlist question: is every one of the changed paths covered by some glob?

    A rename has two paths (``path`` and ``previous_path``) and both must be covered. With no
    globs nothing is covered.
    """
    paths = _paths(path, previous_path)
    return all(any(g._matches(p) for g in globs) for p in paths)
