"""Skip rules (docs/interface.md, Skip rules): which direct requests never become review items.

A pure function from plain facts and a compiled config to one decision. No I/O, no clock, no
store. :func:`facts_from_taken` reads a taken snapshot (``snapshots.Taken``) into
:class:`SkipFacts`; :func:`decide` applies the rules in the interface's table order and the first
that applies is the reason.

Discipline (the same as ``tiers`` and ``hardrules``): every unknown fails closed. A fact that is
missing, of the wrong type or contradictory never becomes "trusted", "human", "not a draft" or
"not own". The outcome has three values, not two:

- ``skip``: a rule applies; ``reason`` is its ``skip_reason`` and ``permanent`` says whether the
  interface never clears it (``bot_author``, ``bot_unknown``, ``own_pr``).
- ``open``: every rule is known to be clear. Only this outcome lets a round start.
- ``undecided``: the facts cannot decide (a snapshot that is not current, an incomplete read, an
  unreadable fact a rule needs). ``why`` names the cause. Nothing starts and nothing is recorded
  from it: an existing item is left exactly as it was; a request with no item yet creates none and
  is read again by the next cycle. This is deliberately not ``open``: leaving an undecided item
  ``open`` would let a round start for a PR whose bot or author facts are unknown.

Rules, in table order (``RULE_ORDER``): ``draft``, ``bot_author``, ``bot_unknown``, ``own_pr``,
``author_rule``, ``author_external``, ``already_reviewed``, ``hook_veto``. ``hook_veto`` is the
``pre-round`` hook's decision, made at round creation: ``decide`` never returns it and an
``open`` result never clears one (the caller keeps a ``hook_veto`` item until a new head or
``rerun``).

``author_rule`` (config ``authors``, D-23, #46). Only when the map is not empty: the request is
skipped when the author's exact ``<host>:<account id>`` has an entry with ``start: skip``, and
also when the author id or the host is unknown or cannot be compared with that key (fail closed;
an empty map changes nothing). It restricts only: no trust list, ``review`` mode or association
lifts it, and it is not permanent. It needs no complete snapshot (like ``author_external``).
Clearing: the listing carries ``author.id`` every cycle, so the caller sets ``needs_snapshot`` on
an ``author_rule`` item when :func:`author_rule_cleared` is true for its listing's author id (no
stored author id), and only when the stored fingerprint differs from the current one (see the
caller contract on :func:`author_rule_cleared`); ``SkipConfig.fingerprint`` also changes with the
map. A host or id outside the ``<host>:<account id>`` key grammar (``authorkeys``) is unknown.
With a non-empty map, a null author id is ``author_rule`` in ``review`` mode too (not
``undecided`` ``identity_unknown``).

``author_external`` (``start.external_authors: skip``). The author belongs only when one holds:

- their host-qualified account id, ``<host>:<account id>``, is in
  ``auto_approve.trusted_author_ids`` (exact string equality, no folding, no trimming);
- their raw login is in ``tiers.trusted_authors`` (interface: logins, compared case-insensitively;
  here ASCII folding only, and only a login that matches the config login grammar exactly);
- GitHub: ``author_association`` is exactly ``OWNER``, ``MEMBER`` or ``COLLABORATOR``;
- GitLab: ``author_association`` is null and the head is known not to be a fork.

Anyone else is external, and so is any author whose id is unknown: every route to belonging,
including the two trusted lists, requires a known author id. A null association is not trusted:
on GitHub it is unknown, on GitLab it only means the platform has none. ``review`` mode removes
the rule and nothing else.

Seam for #15 (items, instances, transitions in the store):

- Input: build :class:`SkipFacts` with :func:`facts_from_taken` from a ``Taken`` whose
  ``snapshot.doc`` was read this cycle, the host's ``Identity``, the item's (or candidate's)
  ``instance``, passed exactly, and whether the item already has a round (``has_round``: only
  ``already_reviewed`` reads it; the interface decides it for an item with no round only). Never
  build facts from a listing alone.
- Output: ``SkipDecision``. ``skip`` -> store ``skipped`` with ``reason`` (``permanent`` items are
  never snapshotted again, ``snapshots.PERMANENT_SKIPS``); ``open`` -> ``open`` (never clearing
  ``hook_veto``); ``undecided`` -> change no item and create none. An item with a round is never
  moved to ``skipped`` by this module's result: the interface only has ``open`` -> ``skipped``.
- todo(#15): record the snapshot attempt for an undecided result so it does not starve
  max_snapshots: set ``last_snapshot_at`` for an existing item (it then leaves the changed and
  recheck classes until due) and store a failure-like marker for a brand-new candidate (it sorts
  behind never-attempted candidates, as a snapshot failure does). Optional hardening: pin an
  author's login to their account id at first sight, so a recycled login cannot match.
- Re-apply scope to ``taken.snapshot.repo`` when ``taken.renamed`` before acting on a decision.
- ``SkipConfig.fingerprint`` changes exactly when a trust input changes (a new trusted login or
  id, the mode). Store it, and whenever the stored one differs from the current one set
  ``KnownItem.needs_snapshot`` on every ``author_external`` item (an addition cannot be told from
  a removal; a superset of snapshots is harmless, bounded by ``max_snapshots``). The same holds
  for every ``author_rule`` item (the fingerprint covers the ``authors`` map).
  ``needs_snapshot`` is stored per item and cleared only when that item's own snapshot is
  stored, never globally, so items deferred past the budget keep it. Store the new fingerprint
  only after every item is flagged, in the same transaction. The skip reasons' recheck schedule
  itself lives in ``snapshots``.
- The poll output (``poll.py``) and ``status`` (``readcmds.py``) count undecided per ``why``
  (``UNDECIDED_WHY``).

Decision notes. A permanent skip (``bot_author``, ``bot_unknown``, ``own_pr``) needs a snapshot
with ``complete`` true and empty ``incomplete``; when one would apply but cannot be decided, the
later non-permanent rules are still evaluated, so adding a skip signal never turns a skip into
``undecided``. A flag read from the listing and the snapshot is true if either is true and
unknown if either is unknown (a null ``is_bot`` counts as a bot, as the interface table says). A
null author id is ``author_external`` in skip mode and ``undecided`` (``identity_unknown``) in
``review`` mode; an unreadable, empty or contradicting id is ``undecided`` in both. For an item
with no round, a listed request that the snapshot does not show is ``undecided``
(``request_not_in_snapshot``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from review_watch.authorkeys import ACCOUNT_KEY as _ACCOUNT_ID
from review_watch.authorkeys import valid_host, valid_id
from review_watch.config import _LOGIN
from review_watch.discover import Identity, ascii_lower
from review_watch.hardrules import AuthorLimits, compile_authors
from review_watch.snapshots import PERMANENT_SKIPS, SKIP_REASONS, Taken
from review_watch.tiers import MISSING

if TYPE_CHECKING:
    from review_watch.config import Settings

__all__ = [
    "DECIDED_REASONS",
    "MISSING",
    "PERMANENT_SKIPS",
    "RULE_ORDER",
    "UNDECIDED_WHY",
    "MyRequest",
    "SkipConfig",
    "SkipDecision",
    "SkipFacts",
    "author_rule_cleared",
    "decide",
    "facts_from_taken",
]

Outcome = Literal["open", "skip", "undecided"]

# The interface table's order (a test parses docs/interface.md and compares).
RULE_ORDER: Final[tuple[str, ...]] = (
    "draft",
    "bot_author",
    "bot_unknown",
    "own_pr",
    "author_rule",
    "author_external",
    "already_reviewed",
    "hook_veto",
)
DECIDED_REASONS: Final = frozenset(RULE_ORDER) - {"hook_veto"}
# The ``why`` values ``poll`` and ``status`` count (``poll.py``, ``readcmds.py``).
UNDECIDED_WHY: Final = frozenset(
    {
        "facts_invalid",
        "snapshot_not_current",
        "review_requests_incomplete",
        "draft_unknown",
        "identity_unknown",
        "incomplete_snapshot",
        "already_reviewed_unknown",
        "request_not_in_snapshot",
        "internal_error",
    }
)
assert SKIP_REASONS == frozenset(RULE_ORDER)

_BELONGING_ASSOCIATIONS: Final = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


# --- config -----------------------------------------------------------------------------------


def _entries(name: str, value: object, grammar: Any) -> frozenset[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"{name} must be a list of strings: {value!r}")
    out: set[str] = set()
    for e in value:
        if type(e) is not str or grammar.fullmatch(e) is None:
            raise ValueError(f"{name} has an invalid entry: {e!r}")
        out.add(e)
    return frozenset(out)


@dataclass(frozen=True, slots=True)
class SkipConfig:
    """``start.external_authors`` and the two trust lists, compiled. ``trusted_authors`` holds
    ASCII-folded logins; ``trusted_author_ids`` holds ``<host>:<account id>`` as configured.

    A login is not an identity: if an account is renamed or deleted and the login is registered
    again, the new owner is trusted to start sessions until the entry is removed (interface,
    Residual risks). Code requires a known author id before any login matches, but cannot tell a
    recycled login from the original. ``auto_approve.trusted_author_ids`` is the identity-safe
    list: prefer it, and prune ``tiers.trusted_authors``."""

    external_authors: str
    trusted_authors: frozenset[str]
    trusted_author_ids: frozenset[str]
    # Equality covers the map; it is left out of the hash because a mapping proxy is unhashable.
    authors: Mapping[str, AuthorLimits] = field(
        default_factory=lambda: MappingProxyType({}), hash=False
    )

    def __post_init__(self) -> None:
        if not isinstance(self.authors, Mapping) or any(
            type(v) is not AuthorLimits for v in self.authors.values()
        ):
            raise ValueError("authors must map <host>:<account id> to AuthorLimits")
        object.__setattr__(self, "authors", compile_authors(self.authors))
        if type(self.external_authors) is not str or self.external_authors not in {
            "skip",
            "review",
        }:
            raise ValueError(
                f"start.external_authors must be skip or review: {self.external_authors!r}"
            )
        if (
            type(self.trusted_authors) is not frozenset
            or type(self.trusted_author_ids) is not frozenset
        ):
            raise ValueError("trust lists must be frozensets")
        for a in self.trusted_authors:
            if type(a) is not str or _LOGIN.fullmatch(a) is None or a != ascii_lower(a):
                raise ValueError(f"tiers.trusted_authors entry must be a folded login: {a!r}")
        for i in self.trusted_author_ids:
            if type(i) is not str or _ACCOUNT_ID.fullmatch(i) is None:
                raise ValueError(f"trusted_author_ids entries must be <host>:<account id>: {i!r}")

    @classmethod
    def from_strings(
        cls,
        *,
        external_authors: str,
        trusted_authors: Iterable[str],
        trusted_author_ids: Iterable[str],
        authors: Mapping[str, object],
    ) -> SkipConfig:
        """``authors`` is required (no default): the GLOBAL per-author map, ``{}`` for 0.x."""
        logins = _entries("tiers.trusted_authors", trusted_authors, _LOGIN)
        ids = _entries("auto_approve.trusted_author_ids", trusted_author_ids, _ACCOUNT_ID)
        return cls(
            external_authors,
            frozenset(ascii_lower(a) for a in logins),
            ids,
            compile_authors(authors),
        )

    @classmethod
    def from_settings(cls, s: Settings) -> SkipConfig:
        return cls.from_strings(
            external_authors=s.start.external_authors,
            trusted_authors=s.tiers.trusted_authors,
            trusted_author_ids=s.auto_approve.trusted_author_ids,
            authors={k: v.model_dump(exclude_none=True) for k, v in s.authors.items()},
        )

    def fingerprint(self) -> str:
        """A digest of every input that can change who belongs (set order never matters)."""
        doc: list[object] = [
            self.external_authors,
            sorted(self.trusted_authors),
            sorted(self.trusted_author_ids),
        ]
        if self.authors:  # an empty map keeps the 0.x digest, so an upgrade flags nothing
            doc.append([[k, *v.sort_key()] for k, v in sorted(self.authors.items())])
        return hashlib.sha256(json.dumps(doc, separators=(",", ":")).encode()).hexdigest()


# --- facts and decision -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MyRequest:
    """My own request entry for the item's instance (``review_requests[]``): its ``state`` and
    ``requested_at`` as read (untyped on purpose: ``decide`` checks them)."""

    state: object
    requested_at: object


@dataclass(frozen=True, slots=True)
class SkipFacts:
    """The facts the rules read. Every default fails closed (the default object is undecided).

    ``MISSING`` is a fact that was not read; ``None`` is a legitimate null from the host (a null
    ``author_association`` on GitLab, a null ``requested_at``, an unknown ``is_bot``).

    - ``current``/``complete``/``incomplete``: ``Taken.current``, the snapshot's ``complete`` and
      its ``incomplete`` part names (a tuple of strings).
    - ``backend``/``host``: ``github`` or ``gitlab``; the host of the PR. A host with a port cannot
      be keyed (config refuses a non-empty ``authors`` next to one); if one reaches the rule
      anyway it is an unknown host and ``author_rule`` skips (fail closed).
    - ``author_is_me``: ``Identity.is_me(author id)``, computed by the builder.
    - ``request``: ``None`` when I have no request entry for the instance, else my entry.
    - ``i_reviewed``: a review by my account exists (GitHub ``reviews``).
    """

    current: object = False
    complete: object = False
    incomplete: object = ()
    backend: object = MISSING
    host: object = MISSING
    draft: object = MISSING
    author_id: object = MISSING
    author_login: object = MISSING
    author_is_bot: object = MISSING
    author_is_me: object = MISSING
    author_association: object = MISSING
    head_is_fork: object = MISSING
    has_round: object = False
    request: object = MISSING
    i_reviewed: object = MISSING


@dataclass(frozen=True, slots=True)
class SkipDecision:
    outcome: str
    reason: str | None = None
    permanent: bool = False
    why: str | None = None

    def __post_init__(self) -> None:
        if self.outcome == "skip":
            if self.reason not in DECIDED_REASONS or self.why is not None:
                raise ValueError(f"a skip needs a decided reason: {self.reason!r}")
            if self.permanent != (self.reason in PERMANENT_SKIPS):
                raise ValueError("permanent must equal membership in PERMANENT_SKIPS")
        elif self.outcome == "undecided":
            if self.why not in UNDECIDED_WHY or self.reason is not None or self.permanent:
                raise ValueError(f"undecided needs a known why only: {self.why!r}")
        elif self.outcome == "open":
            if self.reason is not None or self.permanent or self.why is not None:
                raise ValueError("open carries nothing")
        else:
            raise ValueError(f"unknown outcome {self.outcome!r}")


def _skip(reason: str) -> SkipDecision:
    return SkipDecision("skip", reason=reason, permanent=reason in PERMANENT_SKIPS)


def _undecided(why: str) -> SkipDecision:
    return SkipDecision("undecided", why=why)


_OPEN: Final = SkipDecision("open")


# --- rules ------------------------------------------------------------------------------------


def _known_author_id(f: SkipFacts) -> str | None:
    v = f.author_id
    return v if type(v) is str and v != "" else None


def _author_skipped(host: object, author_id: object, config: SkipConfig) -> bool:
    """The ``author_rule``: True when the map is not empty and the author is skipped, that is the
    exact ``<host>:<account id>`` has ``start: skip``, or the host or id is unknown (fail
    closed). An id with a colon still compares exactly (the first colon splits the key)."""
    if not config.authors:
        return False
    if not (valid_host(host) and valid_id(author_id)):
        return True
    entry = config.authors.get(f"{host}:{author_id}")
    return entry is not None and entry.start_skip


def author_rule_cleared(host: str, listed_author_id: str | None, config: SkipConfig) -> bool:
    """True when an ``author_rule`` item of this listing should get ``needs_snapshot`` now: the
    rule would no longer skip the listing's author (the entry or its ``start: skip`` is gone, or
    the map is empty). False while it still applies, including an unknown id with entries.

    Caller contract (#15): call it only for an item whose stored skip reason is ``author_rule``
    AND only when the stored ``SkipConfig.fingerprint()`` differs from the current one; record
    the current fingerprint after the re-decision. Without that gate an item skipped because the
    stored snapshot id was unknown or contradicted the listing (while the listed id has no
    entry) is true every cycle and would be re-snapshotted forever; with it, at most once per
    fingerprint.
    """
    return not _author_skipped(host, listed_author_id, config)


def _belongs(f: SkipFacts, config: SkipConfig) -> bool:
    """The author is known to belong (every unknown is False)."""
    aid = _known_author_id(f)
    if aid is None:
        return False
    host = f.host
    if type(host) is str and host != "" and ":" not in host and "/" not in host:
        if f"{host}:{aid}" in config.trusted_author_ids:
            return True
    login = f.author_login
    if type(login) is str and _LOGIN.fullmatch(login) is not None:
        if ascii_lower(login) in config.trusted_authors:
            return True
    assoc = f.author_association
    backend = f.backend
    if type(backend) is str and backend == "github":
        return type(assoc) is str and assoc in _BELONGING_ASSOCIATIONS
    if type(backend) is str and backend == "gitlab":
        return assoc is None and f.head_is_fork is False
    return False


def _already_reviewed(f: SkipFacts, incomplete: tuple[str, ...]) -> SkipDecision | None:
    """``_skip`` when reviewed, ``_undecided`` when it matters and cannot be read, else None.
    Called only for an item with no round."""
    unknown = _undecided("already_reviewed_unknown")
    req = f.request
    if req is None:
        # The listing showed a request that the snapshot does not (withdrawn, cleared by a review
        # in between, or an instance mismatch): read again next cycle.
        return _undecided("request_not_in_snapshot")
    if not isinstance(req, MyRequest):
        return unknown
    backend = f.backend
    if type(backend) is str and backend == "github":
        at = req.requested_at
        if at is not None:
            if type(at) is not str:
                return unknown
            return None  # still outstanding: a listed request is outstanding
        if "reviews" in incomplete:
            return unknown
        if f.i_reviewed is True:
            return _skip("already_reviewed")
        if f.i_reviewed is False:
            return None
        return unknown
    if type(backend) is str and backend == "gitlab":
        state = req.state
        if type(state) is str and state == "reviewed":
            return _skip("already_reviewed")
        if type(state) is str and state == "outstanding":
            return None
        return unknown
    return unknown


def _decide(f: SkipFacts, config: SkipConfig) -> SkipDecision:
    if not isinstance(f, SkipFacts) or not isinstance(config, SkipConfig):
        return _undecided("facts_invalid")
    inc = f.incomplete
    if not isinstance(inc, tuple) or not all(type(x) is str for x in inc):
        return _undecided("facts_invalid")
    if not isinstance(f.has_round, bool):
        return _undecided("facts_invalid")
    if f.current is not True:
        return _undecided("snapshot_not_current")
    if "review_requests" in inc:
        return _undecided("review_requests_incomplete")
    complete = f.complete is True and not inc

    if f.draft is True:
        return _skip("draft")
    if f.draft is not False:
        return _undecided("draft_unknown")

    # A permanent skip is decided only from a complete snapshot (interface: never snapshotted
    # again, so a partial read must not make one). When one would apply but cannot be decided, the
    # later non-permanent skips are still evaluated (adding a skip signal never turns a skip into
    # undecided); only if none applies is the undecided cause returned.
    pending: SkipDecision | None = None
    if f.author_is_bot is not False:
        if complete:
            return _skip("bot_author" if f.author_is_bot is True else "bot_unknown")
        pending = _undecided("incomplete_snapshot")
    if f.author_is_me is True:
        if complete:
            return _skip("own_pr")
        pending = pending or _undecided("incomplete_snapshot")
    elif f.author_is_me is not False:
        pending = pending or _undecided("identity_unknown")

    # The per-author rule (restrict-only, non-permanent): it needs no complete snapshot.
    if _author_skipped(f.host, f.author_id, config):
        return _skip("author_rule")

    # A null author id is a legitimate null: external in skip mode; in review mode own PRs cannot
    # be excluded, so it is undecided. Any other unreadable id is undecided in both modes.
    skip_mode = config.external_authors == "skip"
    id_known = _known_author_id(f) is not None
    id_null = f.author_id is None
    if not id_known and (not id_null or not skip_mode):
        pending = pending or _undecided("identity_unknown")
    elif skip_mode and not _belongs(f, config):
        return _skip("author_external")

    if not f.has_round:
        r = _already_reviewed(f, inc)
        if r is not None and r.outcome == "skip":
            return r
        if pending is None:
            pending = r
    return pending or _OPEN


def decide(facts: SkipFacts, config: SkipConfig) -> SkipDecision:
    """Apply the skip rules. Total: junk facts or an unexpected error give ``undecided``, never a
    raise and never ``open``."""
    try:
        return _decide(facts, config)
    except Exception:
        return _undecided("internal_error")


# --- reading a taken snapshot -----------------------------------------------------------------


def _get(value: object, *path: str) -> object:
    """``value[path...]`` through mappings; ``MISSING`` when a step is absent or not a mapping."""
    for key in path:
        if not isinstance(value, Mapping) or key not in value:
            return MISSING
        value = value[key]
    return value


def _tri(*values: object) -> bool | None:
    """Combine a flag read from two sources: any ``True`` wins; any unknown makes it unknown;
    otherwise ``False``."""
    if any(v is True for v in values):
        return True
    if all(v is False for v in values):
        return False
    return None


def _author_id(snapshot_side: object, listing_side: object) -> object:
    """The snapshot's author id (the authority); ``None`` is a legitimate null only when the
    listing's is null too. A listing id that is null (against a snapshot id), not a str or unequal,
    or an unreadable snapshot id, is unknown."""
    if type(snapshot_side) is str and snapshot_side != "":
        if type(listing_side) is not str or listing_side != snapshot_side:
            return MISSING
        return snapshot_side
    if snapshot_side is None and listing_side is None:
        return None
    return MISSING


def _my_request(doc: Mapping[str, Any], who: Identity, instance: str | None) -> object:
    entries = _get(doc, "review_requests")
    if not isinstance(entries, list):
        return MISSING
    mine: list[MyRequest] = []
    for e in entries:
        reviewer = _get(e, "reviewer")
        kind, rid = _get(reviewer, "kind"), _get(reviewer, "id")
        if type(kind) is not str:
            return MISSING
        if kind != "user":
            continue  # a team (or any other reviewer kind) is not a request for me by name
        if not (rid is None or type(rid) is str):
            return MISSING
        if not who.is_me(rid):
            continue
        if _get(e, "instance") != instance:
            continue
        mine.append(MyRequest(_get(e, "state"), _get(e, "requested_at")))
    if not mine:
        return None
    return mine[0] if len(mine) == 1 else MISSING


def _i_reviewed(doc: Mapping[str, Any], who: Identity, incomplete: tuple[str, ...]) -> object:
    if "reviews" in incomplete:
        return MISSING
    reviews = _get(doc, "reviews")
    if not isinstance(reviews, list):
        return MISSING
    unreadable = False
    for r in reviews:
        aid = _get(r, "author", "id")
        if who.is_me(aid):
            return True
        if not (aid is None or isinstance(aid, str)):
            unreadable = True
    return MISSING if unreadable else False


def facts_from_taken(
    taken: Taken, who: Identity, *, instance: str | None, has_round: bool
) -> SkipFacts:
    """Read a taken snapshot. The document is the authority for the PR's current state, but only
    when ``taken.current``; a listing value that contradicts it makes that fact unknown (or, for
    a flag, the stricter reading). Never raises on a malformed document."""
    cand, snap = taken.pick.candidate, taken.snapshot
    doc = snap.doc
    host = cand.pr.partition("/")[0]
    incomplete = tuple(snap.incomplete)
    same_host = who.host == host
    backend: object = who.backend if _get(doc, "backend") == who.backend and same_host else MISSING

    aid = _author_id(_get(doc, "author", "id"), cand.author_id)
    if not same_host:
        is_me: object = MISSING
    elif aid is None:
        is_me = False
    elif isinstance(aid, str):
        is_me = who.is_me(aid)
    else:
        is_me = MISSING
    login = _get(doc, "author", "login")
    if login is not None and not isinstance(login, str):
        login = MISSING
    bot = _tri(_get(doc, "author", "is_bot"), cand.author_is_bot)
    head_fork_doc = _get(doc, "head", "is_fork")
    return SkipFacts(
        current=taken.current,
        complete=snap.complete,
        incomplete=incomplete,
        backend=backend,
        host=host,
        draft=snap.draft,
        author_id=aid,
        author_login=login,
        author_is_bot=bot,
        author_is_me=is_me,
        author_association=_get(doc, "author_association"),
        head_is_fork=_tri(head_fork_doc, cand.head_is_fork),
        has_round=has_round,
        request=_my_request(doc, who, instance),
        i_reviewed=_i_reviewed(doc, who, incomplete),
    )
