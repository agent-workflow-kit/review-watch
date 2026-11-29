"""Deterministic risk tiers (docs/interface.md, Risk tiers and Rule codes).

A pure function from plain facts and a compiled config to a tier (0 to 3) and the reason codes
that triggered. The tier is the maximum over independent rules. Every ambiguity fails toward the
higher tier: an unknown, malformed or contradictory fact is tier 3 (``input_missing``), never a
quiet default. Model output (``model_risk``) can only raise the tier.

The hard rules (``hardrules``, #19) import this module; fact binding (``TODO(#33)``) builds the
facts from forgectl's answers. Nothing here reads a host, a file or the clock.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from review_watch.pathmatch import Glob, InvalidPath, check_path, compile_veto, matches_any

if TYPE_CHECKING:
    from review_watch.config import RepoSettings

# Reason code to the tier it sets, in canonical output order (the interface's tier table).
REASON_TIER: Final[dict[str, int]] = {
    "off_limits": 3,
    "size_unknown": 3,
    "files_incomplete": 3,
    "author_untrusted": 3,
    "ci_not_passing": 3,
    "base_not_default": 3,
    "fork_not_allowed": 3,
    "input_missing": 3,
    "model_risk_high": 3,
    "lines_high": 2,
    "files_high": 2,
    "sensitive_path": 2,
    "model_risk_medium": 2,
    "lines_medium": 1,
    "files_medium": 1,
}

# Compute-time bounds: matching costs up to ~65 ms per 2000-segment path, so past either cap no
# path is matched and the round fails closed (size_unknown and files_incomplete, tier 3).
MAX_FILES_CHECKED: Final = 2000
MAX_PATH_CHARS: Final = 100_000

_TRUSTED_ASSOCIATIONS: Final = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_STATUSES: Final = frozenset({"added", "modified", "deleted", "renamed"})
_ASCII_FOLD: Final = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


class _Missing:
    """Type of ``MISSING``: a fact that was not read (distinct from a legitimate null)."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Final = _Missing()


@dataclass(frozen=True, slots=True)
class FileFact:
    """One entry of forgectl's ``files`` (``status``: added, modified, deleted or renamed)."""

    path: str
    previous_path: str | None
    status: str
    additions: int | None
    deletions: int | None


@dataclass(frozen=True, slots=True)
class TierFacts:
    """The facts a tier reads. Every default fails closed (the default object is tier 3).

    ``files=None`` is a failed ``files`` read. ``author_association`` is null on GitLab and
    ``MISSING`` when the snapshot was not read. ``model_risk`` is ``None`` when there is no
    model output yet (round creation); any value but low, medium or high then fails closed.
    ``ci_blocked_by`` is the list of blocker codes (strings) from the snapshot. After round
    creation callers must pass the round's stored risk as ``model_risk``: ``None`` means "no
    model output yet" and cannot be told from a lost stored value.
    """

    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    files: Sequence[FileFact] | None = None
    files_complete: bool | None = None
    author_association: str | None | _Missing = MISSING
    author_login: str | None = None
    ci_state: str | None = None
    ci_blocked_by: Sequence[str] | None = None
    base_is_default: bool | None = None
    head_is_fork: bool | None = None
    model_risk: str | None = None


def _fold(s: str) -> str:
    return s.translate(_ASCII_FOLD)


def _pair(name: str, v: Sequence[int]) -> tuple[int, int]:
    ok = (
        isinstance(v, (tuple, list))
        and len(v) == 2
        and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in v)
        and v[0] <= v[1]
    )
    if not ok:
        raise ValueError(f"tiers.{name} must be two integers 0 <= [0] <= [1]: {v!r}")
    return (v[0], v[1])


@dataclass(frozen=True, slots=True)
class TierConfig:
    """The effective, compiled config a tier needs (global values with the repo's overrides)."""

    lines: tuple[int, int]
    files: tuple[int, int]
    off_limits: tuple[Glob, ...]
    sensitive_globs: tuple[Glob, ...]
    trusted_authors: frozenset[str]
    allow_forks: bool

    @classmethod
    def from_strings(
        cls,
        *,
        lines: Sequence[int],
        files: Sequence[int],
        off_limits: Sequence[str],
        sensitive_globs: Sequence[str],
        trusted_authors: Sequence[str],
        allow_forks: bool,
    ) -> TierConfig:
        """Validate and compile; ``ValueError`` on a bad threshold pair, glob or parameter type."""
        for name, v in (
            ("off_limits", off_limits),
            ("sensitive_globs", sensitive_globs),
            ("trusted_authors", trusted_authors),
        ):
            if not isinstance(v, (list, tuple, set, frozenset)):
                raise ValueError(f"tiers.{name} must be a list of strings: {v!r}")
        if type(allow_forks) is not bool:
            raise ValueError(f"tiers.allow_forks must be a boolean: {allow_forks!r}")
        for a in trusted_authors:
            if not isinstance(a, str) or not a:
                raise ValueError(f"tiers.trusted_authors entries must be non-empty strings: {a!r}")
        return cls(
            lines=_pair("lines", lines),
            files=_pair("files", files),
            off_limits=tuple(compile_veto(g) for g in off_limits),
            sensitive_globs=tuple(compile_veto(g) for g in sensitive_globs),
            trusted_authors=frozenset(_fold(a) for a in trusted_authors),
            allow_forks=allow_forks,
        )

    @classmethod
    def from_settings(cls, s: RepoSettings, trusted_authors: Sequence[str]) -> TierConfig:
        """From a repo's effective settings (overrides already merged and checked stricter)."""
        return cls.from_strings(
            lines=s.tiers.lines,
            files=s.tiers.files,
            off_limits=s.off_limits,
            sensitive_globs=s.tiers.sensitive_globs,
            trusted_authors=trusted_authors,
            allow_forks=s.tiers.allow_forks,
        )


@dataclass(frozen=True, slots=True)
class TierResult:
    """The tier and every reason that triggered, in the canonical order of ``REASON_TIER``."""

    tier: int
    reasons: tuple[str, ...]


def _count(v: object) -> int | None:
    """A valid count, else ``None`` (``bool`` is not a count)."""
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return v
    return None


def _over_caps(files: Sequence[object], changed: object) -> bool:
    """True when the list is too big to match paths in bounded time."""
    if len(files) > MAX_FILES_CHECKED:
        return True
    if isinstance(changed, int) and not isinstance(changed, bool) and changed > MAX_FILES_CHECKED:
        return True
    chars = 0
    for f in files:
        if isinstance(f, FileFact):
            for p in (f.path, f.previous_path):
                if isinstance(p, str):
                    chars += len(p)
    return chars > MAX_PATH_CHARS


def compute_tier(facts: TierFacts, config: TierConfig) -> TierResult:
    """The tier of a round. Total: any facts give a result, and ambiguity gives tier 3."""
    r: set[str] = set()

    # --- files: paths, vetoes, counts ---
    files = facts.files
    off_hit = sens_hit = False
    sums_ok = True
    file_lines = 0
    n_files: int | None = None
    if not isinstance(files, (list, tuple)):
        r.add("input_missing")
        sums_ok = False
    elif _over_caps(files, facts.changed_files):
        n_files = len(files)
        r.update(("size_unknown", "files_incomplete"))
        sums_ok = False
    else:
        n_files = len(files)
        seen: set[str] = set()
        for f in files:
            if isinstance(f, FileFact) and isinstance(f.path, str):
                if f.path in seen:
                    r.add("input_missing")  # a duplicate means real files were never listed
                seen.add(f.path)
            if not isinstance(f, FileFact):
                r.add("input_missing")
                sums_ok = False
                continue
            a, d = _count(f.additions), _count(f.deletions)
            if a is None or d is None:
                sums_ok = False
                if (f.additions is not None and a is None) or (
                    f.deletions is not None and d is None
                ):
                    r.add("input_missing")
            else:
                file_lines += a + d
            if (
                not isinstance(f.status, str)
                or f.status not in _STATUSES
                or (f.status == "renamed" and f.previous_path is None)
            ):
                r.add("input_missing")  # a rename without its old path is a malformed answer
            try:
                if off_hit and sens_hit:
                    check_path(f.path)
                    if f.previous_path is not None:
                        check_path(f.previous_path)
                else:
                    off_hit = matches_any(config.off_limits, f.path, f.previous_path) or off_hit
                    sens_hit = (
                        matches_any(config.sensitive_globs, f.path, f.previous_path) or sens_hit
                    )
            except InvalidPath:
                r.add("input_missing")
    if off_hit:
        r.add("off_limits")
    if sens_hit:
        r.add("sensitive_path")

    # --- completeness ---
    complete = facts.files_complete
    if complete is False:
        r.add("files_incomplete")
    elif complete is not True:
        r.add("input_missing")
        sums_ok = False
    if complete is not True:
        sums_ok = False

    # --- size ---
    changed = facts.changed_files
    if changed is None:
        r.add("size_unknown")
    elif _count(changed) is None:
        r.add("input_missing")
    elif complete is True and n_files is not None and n_files != changed:
        r.add("input_missing")  # a complete list that disagrees with the count is a bad answer
    count: int | None = None
    if changed is not None and _count(changed) is not None:
        count = max(changed, n_files or 0)
    elif n_files:
        count = n_files  # the listed files are a floor even when the count is unknown

    add, dele = _count(facts.additions), _count(facts.deletions)
    bad_totals = (facts.additions is not None and add is None) or (
        facts.deletions is not None and dele is None
    )
    if bad_totals:
        r.add("input_missing")
    candidates: list[int] = []
    if add is not None and dele is not None:
        candidates.append(add + dele)
    if sums_ok:
        candidates.append(file_lines)
    lines = max(candidates) if candidates else None
    if lines is None and not bad_totals:
        r.add("size_unknown")

    lo, hi = config.lines
    if lines is not None:
        if lines > hi:
            r.add("lines_high")
        elif lines > lo:
            r.add("lines_medium")
    flo, fhi = config.files
    if count is not None:
        if count > fhi:
            r.add("files_high")
        elif count > flo:
            r.add("files_medium")

    # --- author ---
    assoc = facts.author_association
    if isinstance(assoc, _Missing):
        r.add("input_missing")
    elif isinstance(assoc, str):
        if assoc not in _TRUSTED_ASSOCIATIONS:
            r.add("author_untrusted")
    elif assoc is None:
        login = facts.author_login
        if not (isinstance(login, str) and _fold(login) in config.trusted_authors):
            r.add("author_untrusted")
    else:
        r.add("input_missing")

    # --- CI ---
    if not isinstance(facts.ci_state, str):
        r.add("input_missing")
    elif facts.ci_state != "passing":
        r.add("ci_not_passing")
    blocked = facts.ci_blocked_by
    if not isinstance(blocked, (list, tuple)) or not all(isinstance(c, str) for c in blocked):
        r.add("input_missing")
    elif any(c == "other" or c.startswith("checks_") for c in blocked):
        r.add("ci_not_passing")

    # --- base, fork ---
    if facts.base_is_default is not True:
        r.add("base_not_default")
    if not config.allow_forks:
        if facts.head_is_fork is True:
            r.add("fork_not_allowed")
        elif facts.head_is_fork is not False:
            r.add("input_missing")

    # --- model output: raises only ---
    risk = facts.model_risk
    if risk == "high":
        r.add("model_risk_high")
    elif risk == "medium":
        r.add("model_risk_medium")
    elif risk is not None and risk != "low":
        r.add("input_missing")

    reasons = tuple(c for c in REASON_TIER if c in r)
    return TierResult(max((REASON_TIER[c] for c in reasons), default=0), reasons)


def over_caps(files: Sequence[object], changed_files: object) -> bool:
    """True when matching paths is not bounded (the caps of Risk tiers); the hard rules reuse it."""
    return _over_caps(files, changed_files)
