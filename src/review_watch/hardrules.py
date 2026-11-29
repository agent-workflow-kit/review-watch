"""Hard rules for automatic actions (docs/interface.md, Hard rules, Rule codes, Fact binding).

A pure function from plain facts and a compiled config to the list of failing rule codes.
No I/O, no clock. The caller (fact binding, ``TODO(#33)``, and the automatic post and approve
flow, ``TODO(#34)``) reads forgectl and the round, builds :class:`HardRuleFacts` and acts only
when ``check_hard_rules(...).blocked`` is false. ``gate_warning`` and ``gate_error`` belong to
the gate flow: it merges them with :func:`canonical_codes`.

Discipline (the same as ``tiers``): every ambiguity fails closed. A fact that is ``None``, of
the wrong type, empty or contradictory blocks, with the rule's own code or ``facts_unbound``;
nothing defaults to "fine". Every failing rule is reported, none short-circuits another, so
adding a blocker never removes a code (monotone). The result lists codes in the schema's order,
whatever the input order. The function is total: junk facts give a blocked result and an
unexpected exception inside it gives every hard-rule code, never a raise and never a pass.

Actions: ``post`` applies the common rules. ``approve`` applies them plus the approve-only rules
(``findings_block_approve``, ``approve_path_not_allowed``, ``approve_author_not_trusted``) and
the stricter of ``max_post_tier`` and ``max_approve_tier``: an approval is posted with a review.

Bound facts. Paths are not matched here a second time: the tier computation (``tiers``) already
runs the raw-path check, the caps, the rename check, duplicates and statuses, and its
``input_missing``, ``size_unknown`` and ``files_incomplete`` become ``facts_unbound`` (and an
incomplete or oversized list also ``off_limits``); its ``off_limits`` and ``ci_not_passing`` are
the hard rules' own. Only the allowlist walk for approve lives here.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

from review_watch.authorkeys import (
    ACCOUNT_KEY,
    AUTHOR_KEYS,
    MAX_AUTHORS,
    valid_host,
    valid_id,
)
from review_watch.pathmatch import Glob, InvalidPath, all_match, compile_allowlist
from review_watch.tiers import FileFact, TierConfig, TierFacts, TierResult, compute_tier, over_caps

if TYPE_CHECKING:
    from review_watch.config import RepoSettings

__all__ = [
    "GATE_CODES",
    "HARD_RULE_CODES",
    "RULE_ORDER",
    "MAX_AUTHORS",
    "Action",
    "AuthorLimits",
    "HardRuleConfig",
    "HardRuleFacts",
    "HardRuleResult",
    "canonical_codes",
    "check_hard_rules",
]

Action = Literal["post", "approve"]

# The auto_blocked_by vocabulary in the schema's order (defs.json auto_blocked_code); a test
# pins it to the schema enum. The output order of every result.
RULE_ORDER: Final[tuple[str, ...]] = (
    "own_pr",
    "bot_author",
    "ci_not_passing",
    "off_limits",
    "tier_too_high",
    "author_rule",
    "meta_signal",
    "head_moved_since_draft",
    "reanchored",
    "edited",
    "facts_unbound",
    "repo_changed",
    "findings_block_approve",
    "automatic_request_changes",
    "approve_path_not_allowed",
    "approve_author_not_trusted",
    "gate_warning",
    "gate_error",
)
GATE_CODES: Final[tuple[str, ...]] = ("gate_warning", "gate_error")
HARD_RULE_CODES: Final[tuple[str, ...]] = tuple(c for c in RULE_ORDER if c not in GATE_CODES)

_ASCII_FOLD: Final = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}
_SHA: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RISKS: Final = ("low", "medium", "high")
_UNSAFE_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs"})
# An automatic action is never allowed at tier 3, whatever the configured limit says.
_MAX_AUTO_TIER: Final = 2
_CODE_RUN_OK: Final = frozenset({"ok", "failed", "not_configured"})  # `skipped` fails
_ABSENT: Final = object()


def canonical_codes(codes: Iterable[str]) -> tuple[str, ...]:
    """Deduplicate and order codes as the schema does; ``ValueError`` on an unknown code."""
    wanted = set(codes)
    unknown = wanted - set(RULE_ORDER)
    if unknown:
        raise ValueError(f"unknown rule codes: {sorted(unknown)!r}")
    return tuple(c for c in RULE_ORDER if c in wanted)


def _tier_limit(name: str, v: object) -> int:
    if type(v) is not int or not 0 <= v <= 3:
        raise ValueError(f"{name} must be an integer from 0 to 3: {v!r}")
    return v


def _safe_token(v: object) -> bool:
    """A plain ``str`` that is non-empty and has no whitespace, control, format (Cf) or
    surrogate character (no real id, login, ref, repo or sha has one)."""
    return (
        type(v) is str
        and v != ""
        and not any(c.isspace() or unicodedata.category(c) in _UNSAFE_CATEGORIES for c in v)
    )


def _trusted_pair(entry: str) -> tuple[str, str] | None:
    """``<host>:<account id>`` split at the first colon; ``None`` when malformed."""
    host, sep, aid = entry.partition(":")
    if not sep or not _safe_token(host) or not _safe_token(aid):
        return None
    return host, aid


AUTHOR_ENTRY_KEYS: Final = AUTHOR_KEYS


@dataclass(frozen=True, slots=True)
class AuthorLimits:
    """One compiled per-author entry (config ``authors.<id>``, D-23). It can only restrict:
    ``start_skip`` stores the author's requests skipped (``author_rule``), ``auto_post`` and
    ``auto_approve`` False forbid the automatic action, a tier limit lowers the tier an
    automatic action may reach. At least one restriction is set."""

    start_skip: bool = False
    auto_post: bool = True
    auto_approve: bool = True
    max_post_tier: int | None = None
    max_approve_tier: int | None = None

    def __post_init__(self) -> None:
        for name in ("start_skip", "auto_post", "auto_approve"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a bool")
        for name in ("max_post_tier", "max_approve_tier"):
            v = getattr(self, name)
            if v is not None:
                _tier_limit(name, v)
        if not (
            self.start_skip
            or not self.auto_post
            or not self.auto_approve
            or self.max_post_tier is not None
            or self.max_approve_tier is not None
        ):
            raise ValueError("an author entry must restrict something")

    @classmethod
    def from_entry(cls, entry: object) -> AuthorLimits:
        """From a config entry (a mapping with the config keys); ``ValueError`` on anything but
        a restricting value: ``start`` only ``skip``, ``auto_*`` only ``false``, tiers 0 to 3."""
        if not isinstance(entry, Mapping):
            raise ValueError(f"an author entry must be a mapping: {entry!r}")
        extra = set(entry) - set(AUTHOR_ENTRY_KEYS)
        if extra:
            raise ValueError(f"unknown author entry keys: {sorted(map(str, extra))!r}")
        start = entry.get("start")
        if start is not None and not (type(start) is str and start == "skip"):
            raise ValueError(f"start may only be skip: {start!r}")
        flags: dict[str, bool] = {}
        for k in ("auto_post", "auto_approve"):
            v = entry.get(k)
            if v is not None and v is not False:
                raise ValueError(f"{k} may only be false: {v!r}")
            flags[k] = v is None
        return cls(
            start_skip=start is not None,
            auto_post=flags["auto_post"],
            auto_approve=flags["auto_approve"],
            max_post_tier=entry.get("max_post_tier"),
            max_approve_tier=entry.get("max_approve_tier"),
        )

    def sort_key(self) -> tuple[object, ...]:
        """A deterministic, JSON-friendly form (fingerprints)."""
        return (
            self.start_skip,
            self.auto_post,
            self.auto_approve,
            self.max_post_tier,
            self.max_approve_tier,
        )


def compile_authors(authors: object) -> Mapping[str, AuthorLimits]:
    """Validate and freeze a ``<host>:<account id>`` map of entries (dicts or ``AuthorLimits``);
    ``ValueError`` on any bad key or entry, or more than ``MAX_AUTHORS`` entries."""
    if authors is None:
        return MappingProxyType({})
    if not isinstance(authors, Mapping):
        raise ValueError("authors must be a mapping")
    if len(authors) > MAX_AUTHORS:
        raise ValueError(f"authors has more than {MAX_AUTHORS} entries")
    out: dict[str, AuthorLimits] = {}
    for key, entry in authors.items():
        if type(key) is not str or ACCOUNT_KEY.fullmatch(key) is None:
            raise ValueError(f"authors keys must be <host>:<account id>: {key!r}")
        out[key] = entry if isinstance(entry, AuthorLimits) else AuthorLimits.from_entry(entry)
    return MappingProxyType(out)


def _str_list(name: str, v: object) -> list[str]:
    if not isinstance(v, (list, tuple, set, frozenset)):
        raise ValueError(f"{name} must be a list of strings: {v!r}")
    out = list(v)
    for e in out:
        if not isinstance(e, str):
            raise ValueError(f"{name} entries must be strings: {e!r}")
    return out


@dataclass(frozen=True, slots=True)
class HardRuleConfig:
    """The effective, compiled config the hard rules read (global values with the repo's
    overrides already merged and checked stricter-only by ``config``).

    ``approve_paths`` is the repo's ``auto_approve.paths`` (exact case, anchored; empty means no
    automatic approve). ``trusted_author_ids`` is the global ``auto_approve.trusted_author_ids``
    (``<host>:<account id>``, compared exactly).
    """

    tiers: TierConfig
    max_post_tier: int
    max_approve_tier: int
    approve_paths: tuple[Glob, ...]
    trusted_author_ids: frozenset[str]
    # Equality covers the map; it is left out of the hash because a mapping proxy is unhashable.
    author_rules: Mapping[str, AuthorLimits] = field(
        default_factory=lambda: MappingProxyType({}), hash=False
    )

    def __post_init__(self) -> None:
        """Validate a directly built config too (``replace`` and the constructor)."""
        if not isinstance(self.author_rules, Mapping) or any(
            type(v) is not AuthorLimits for v in self.author_rules.values()
        ):
            raise ValueError("author_rules must map <host>:<account id> to AuthorLimits")
        object.__setattr__(self, "author_rules", compile_authors(self.author_rules))
        if not isinstance(self.tiers, TierConfig):
            raise ValueError(f"tiers must be a TierConfig: {self.tiers!r}")
        _tier_limit("max_post_tier", self.max_post_tier)
        _tier_limit("max_approve_tier", self.max_approve_tier)
        if type(self.trusted_author_ids) is not frozenset:
            raise ValueError("trusted_author_ids must be a frozenset of strings")
        for i in self.trusted_author_ids:
            if type(i) is not str or _trusted_pair(i) is None:
                raise ValueError(f"trusted_author_ids entries must be <host>:<account id>: {i!r}")
        if type(self.approve_paths) is not tuple:
            raise ValueError("approve_paths must be a tuple of allowlist globs")
        for g in self.approve_paths:
            if not isinstance(g, Glob) or g != compile_allowlist(g.pattern):
                raise ValueError(f"approve_paths entries must come from compile_allowlist: {g!r}")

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
        max_post_tier: int,
        max_approve_tier: int,
        approve_paths: Sequence[str],
        trusted_author_ids: Sequence[str],
        authors: Mapping[str, object],
    ) -> HardRuleConfig:
        """Validate and compile; ``ValueError`` on any bad value (a bare string is refused).
        ``authors`` is required (no default, so a caller cannot forget it and silently drop every
        rule): the GLOBAL per-author map (config keys per entry); pass ``{}`` for 0.x behavior."""
        ids = _str_list("trusted_author_ids", trusted_author_ids)
        for i in ids:
            if _trusted_pair(i) is None:
                raise ValueError(f"trusted_author_ids entries must be <host>:<account id>: {i!r}")
        globs = _str_list("approve_paths", approve_paths)
        return cls(
            tiers=TierConfig.from_strings(
                lines=lines,
                files=files,
                off_limits=off_limits,
                sensitive_globs=sensitive_globs,
                trusted_authors=trusted_authors,
                allow_forks=allow_forks,
            ),
            max_post_tier=_tier_limit("max_post_tier", max_post_tier),
            max_approve_tier=_tier_limit("max_approve_tier", max_approve_tier),
            approve_paths=tuple(compile_allowlist(g) for g in globs),
            trusted_author_ids=frozenset(ids),
            author_rules=compile_authors(authors),
        )

    @classmethod
    def from_settings(
        cls,
        s: RepoSettings,
        trusted_authors: Sequence[str],
        trusted_author_ids: Sequence[str],
        *,
        authors: Mapping[str, object],
    ) -> HardRuleConfig:
        """From a repo's effective settings plus the two global trust lists and the global
        ``authors`` map (``Settings.authors``; models or plain mappings). ``authors`` is required
        and keyword-only: pass the GLOBAL ``settings.authors`` (repo-effective settings carry
        none); callers #33 and #34 must not omit it."""
        entries: dict[str, object] = {}
        for k, v in authors.items():
            dump = getattr(v, "model_dump", None)
            entries[k] = dump(exclude_none=True) if callable(dump) else v
        return cls.from_strings(
            lines=s.tiers.lines,
            files=s.tiers.files,
            off_limits=s.off_limits,
            sensitive_globs=s.tiers.sensitive_globs,
            trusted_authors=trusted_authors,
            allow_forks=s.tiers.allow_forks,
            max_post_tier=s.max_post_tier,
            max_approve_tier=s.max_approve_tier,
            approve_paths=s.auto_approve.paths,
            trusted_author_ids=trusted_author_ids,
            authors=entries,
        )


@dataclass(frozen=True, slots=True)
class HardRuleFacts:
    """Facts bound to the draft's head. Every default is "unknown", which blocks.

    ``tier`` holds the bound tier facts (forgectl ``show``, ``snapshot`` and ``files``; its
    ``model_risk`` is the round's stored risk). The binding fields carry what each read said:
    ``head_sha`` and ``base_ref`` from ``show``, ``ci_head_sha`` from the snapshot's
    ``ci.head_sha``, ``files_head_sha`` from ``files``; ``show_complete`` and
    ``snapshot_complete`` are those reads' ``complete`` flags. ``anchor_*`` is the draft's
    anchor. ``author_*`` and ``host`` come from the snapshot (``author_is_bot`` is null when
    unknown) and ``me_*`` from ``forgectl whoami``. ``repo`` is the item's current repo and
    ``round_repo`` the repo at round creation. ``event`` is the draft's event, ``edited`` and
    ``reanchored`` the round's flags and ``meta`` the stored ``meta.review_run`` (untrusted).
    """

    tier: TierFacts = TierFacts()
    anchor_head_sha: str | None = None
    anchor_base_ref: str | None = None
    head_sha: str | None = None
    base_ref: str | None = None
    ci_head_sha: str | None = None
    files_head_sha: str | None = None
    show_complete: bool | None = None
    snapshot_complete: bool | None = None
    host: str | None = None
    author_account_id: str | None = None
    author_login: str | None = None
    author_is_bot: bool | None = None
    me_account_id: str | None = None
    me_login: str | None = None
    repo: str | None = None
    round_repo: str | None = None
    event: str | None = None
    edited: bool | None = None
    reanchored: bool | None = None
    meta: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class HardRuleResult:
    """The failing rule codes (schema order) and the tier they were computed with."""

    codes: tuple[str, ...]
    tier: TierResult

    @property
    def blocked(self) -> bool:
        return bool(self.codes)


def check_hard_rules(
    facts: HardRuleFacts, config: HardRuleConfig, action: Action
) -> HardRuleResult:
    """The hard-rule result for one automatic action. Total; fails closed (see module doc).

    ``ValueError`` only for an ``action`` other than ``post`` or ``approve`` (a caller bug).
    """
    if type(action) is not str or action not in ("post", "approve"):
        raise ValueError(f"action must be post or approve: {action!r}")
    try:
        return _check(facts, config, action)
    except Exception:  # fail closed: a bug here must never read as a pass
        return HardRuleResult(HARD_RULE_CODES, TierResult(3, ("input_missing",)))


def _ok_str(v: object) -> bool:
    """A safe token (see ``_safe_token``): ids, logins, refs, repos."""
    return _safe_token(v)


def _ok_sha(v: object) -> bool:
    """A full lowercase hex object id (40 or 64 digits)."""
    return type(v) is str and _SHA.fullmatch(v) is not None


def _fold(s: str) -> str:
    return s.translate(_ASCII_FOLD)


def _walk(obj: object, *keys: str) -> object:
    cur = obj
    for k in keys:
        if not isinstance(cur, Mapping) or k not in cur:
            return _ABSENT
        cur = cur[k]
    return cur


def _is_count(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _meta_signal(meta: object) -> bool:
    """True when the round's meta shows a reason not to act (or does not show it is fine)."""
    if not isinstance(meta, Mapping):
        return True
    tools = _walk(meta, "session", "tools_unexpected")
    code_run = _walk(meta, "code_run", "status")
    return not (
        _walk(meta, "coverage", "status") == "full"
        and isinstance(code_run, str)
        and code_run in _CODE_RUN_OK
        and _walk(meta, "head_moved") is False
        and _walk(meta, "session", "sandbox") == "required"
        and _walk(meta, "session", "tools_checked") is True
        and _is_count(tools)
        and tools == 0
    )


def _findings_block(meta: object) -> bool:
    if not isinstance(meta, Mapping) or _walk(meta, "verdict") != "approve":
        return True
    for key in ("blocker", "major", "unspecified"):
        n = _walk(meta, "severity_counts", key)
        if not _is_count(n) or n != 0:
            return True
    skipped = _walk(meta, "coverage", "skipped")
    return not (isinstance(skipped, (list, tuple)) and len(skipped) == 0)


def _paths_not_allowed(t: TierFacts, config: HardRuleConfig) -> bool:
    """True unless every changed path and previous path is covered by ``auto_approve.paths``.

    An empty allowlist covers nothing and an empty file list is not "every path covered".
    """
    files = t.files
    if not config.approve_paths or not isinstance(files, (list, tuple)) or not files:
        return True
    if t.files_complete is not True or over_caps(files, t.changed_files):
        return True
    if t.changed_files != len(files) or isinstance(t.changed_files, bool):
        return True
    try:
        for f in files:
            if not isinstance(f, FileFact) or (f.status == "renamed" and f.previous_path is None):
                return True
            if not all_match(config.approve_paths, f.path, f.previous_path):
                return True
    except InvalidPath:
        return True
    return False


def _own_pr(f: HardRuleFacts, r: set[str]) -> None:
    a_id, m_id = f.author_account_id, f.me_account_id
    if a_id is not None and m_id is not None:
        if _ok_str(a_id) and _ok_str(m_id):
            if a_id == m_id:
                r.add("own_pr")
            elif ":" in a_id or ":" in m_id:
                r.add("facts_unbound")  # plain and host-qualified ids cannot be compared
        else:
            r.add("facts_unbound")
        return
    a_login, m_login = f.author_login, f.me_login
    if _ok_str(a_login) and _ok_str(m_login):
        assert isinstance(a_login, str) and isinstance(m_login, str)
        if _fold(a_login) == _fold(m_login) or a_login.casefold() == m_login.casefold():
            r.add("own_pr")
    else:
        r.add("facts_unbound")


def _with_meta_risk(t: TierFacts, meta: object, r: set[str]) -> TierFacts:
    """``t`` with ``model_risk`` the higher of the supplied value and ``meta.risk``.

    A missing or unknown ``meta.risk`` is ``facts_unbound``. A supplied value that is not
    ``low``, ``medium`` or ``high`` is kept so that the tier reports it (``input_missing``);
    ``None`` (a lost stored value) never loosens what ``meta`` says.
    """
    meta_risk = _walk(meta, "risk")
    if not isinstance(meta_risk, str) or meta_risk not in _RISKS:
        r.add("facts_unbound")
        return t
    supplied = t.model_risk
    if supplied is None:
        return replace(t, model_risk=meta_risk)
    if isinstance(supplied, str) and supplied in _RISKS:
        higher = max(supplied, meta_risk, key=_RISKS.index)
        return replace(t, model_risk=higher)
    return t


def _author_trusted(f: HardRuleFacts, config: HardRuleConfig, r: set[str]) -> bool:
    """The author's ``(host, account id)`` pair is trusted. A colon in either part is ambiguous
    against ``<host>:<account id>``: not trusted and ``facts_unbound``."""
    host, aid = f.host, f.author_account_id
    if not (_ok_str(host) and _ok_str(aid)):
        return False
    assert isinstance(host, str) and isinstance(aid, str)
    if ":" in host or ":" in aid:
        r.add("facts_unbound")
        return False
    pairs = {_trusted_pair(e) for e in config.trusted_author_ids}
    return (host, aid) in pairs


def _author_rule(
    f: HardRuleFacts, config: HardRuleConfig, action: Action, tier: int, r: set[str]
) -> None:
    """Per-author restrictions (D-23). Nothing happens with an empty map. With entries, an author
    id or host that is not bound, is outside the key grammar or contains a colon cannot be
    compared with ``<host>:<account id>``: ``facts_unbound``. Else the entry for the exact pair
    restricts."""
    rules = config.author_rules
    if not rules:
        return
    host, aid = f.host, f.author_account_id
    # A host or id outside the key grammar can never match a key: unknown, so fail closed.
    if not (valid_host(host) and valid_id(aid)) or ":" in aid:  # type: ignore[operator]
        r.add("facts_unbound")
        return
    entry = rules.get(f"{host}:{aid}")
    if entry is None:
        return
    blocked = not entry.auto_post or (
        entry.max_post_tier is not None and tier > entry.max_post_tier
    )
    if action == "approve":
        blocked = blocked or not entry.auto_approve
        if entry.max_approve_tier is not None and tier > entry.max_approve_tier:
            blocked = True
    if blocked:
        r.add("author_rule")


def _check(f: HardRuleFacts, config: HardRuleConfig, action: Action) -> HardRuleResult:
    r: set[str] = set()

    # --- the tier, and what its reasons say ---
    tier_facts = f.tier if isinstance(f.tier, TierFacts) else TierFacts()
    if tier_facts is not f.tier:
        r.add("facts_unbound")
    tier_facts = _with_meta_risk(tier_facts, f.meta, r)
    if tier_facts.author_login != f.author_login:
        r.add("facts_unbound")  # the same fact read twice must agree
    tier = compute_tier(tier_facts, config.tiers)
    reasons = set(tier.reasons)
    if "off_limits" in reasons:
        r.add("off_limits")
    if "ci_not_passing" in reasons:
        r.add("ci_not_passing")
    if reasons & {"input_missing", "size_unknown", "files_incomplete"}:
        r.add("facts_unbound")
    if "files_incomplete" in reasons:
        r.add("off_limits")  # an incomplete or oversized list cannot show the veto is clear
    limit = min(config.max_post_tier, _MAX_AUTO_TIER)
    if action == "approve":
        limit = min(limit, config.max_approve_tier)
    if tier.tier > limit:
        r.add("tier_too_high")
    _author_rule(f, config, action, tier.tier, r)

    # --- identity ---
    _own_pr(f, r)
    if f.author_is_bot is not False:
        r.add("bot_author")

    # --- binding to the draft's head and base ---
    anchor = f.anchor_head_sha
    if not _ok_sha(anchor):
        r.add("facts_unbound")
    if not _ok_sha(f.head_sha):
        r.add("facts_unbound")
    elif f.head_sha != anchor:
        r.update(("head_moved_since_draft", "facts_unbound"))
    for read_head in (f.ci_head_sha, f.files_head_sha):
        if not _ok_sha(read_head) or read_head != anchor:
            r.add("facts_unbound")
    if not (_ok_str(f.anchor_base_ref) and _ok_str(f.base_ref)):
        r.add("facts_unbound")
    elif f.base_ref != f.anchor_base_ref:
        r.update(("head_moved_since_draft", "facts_unbound"))
    if f.show_complete is not True or f.snapshot_complete is not True:
        r.add("facts_unbound")

    # --- the round ---
    if not (_ok_str(f.repo) and f.repo == f.round_repo):
        r.add("repo_changed")
    if f.edited is not False:
        r.add("edited")
    if f.reanchored is not False:
        r.add("reanchored")
    if f.event != "comment":
        r.add("automatic_request_changes")
    if _meta_signal(f.meta):
        r.add("meta_signal")

    # --- approve only ---
    if action == "approve":
        if _findings_block(f.meta):
            r.add("findings_block_approve")
        if _paths_not_allowed(tier_facts, config):
            r.add("approve_path_not_allowed")
        if not _author_trusted(f, config, r):
            r.add("approve_author_not_trusted")

    return HardRuleResult(canonical_codes(r), tier)
