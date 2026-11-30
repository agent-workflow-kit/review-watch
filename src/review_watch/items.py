"""Items: keys, instances, the item state machine and its writer API (issue #15).

An item is one review request, keyed by ``(pr_id, reviewer, instance)`` (interface: Identifiers).
This module owns every write to the ``items`` and ``prs`` tables (rounds are written by #21 and
the round code; this module only reads them, and closes the non-terminal ones when it closes an
item). Everything runs through :meth:`Store.transaction` (``BEGIN IMMEDIATE``), so two processes
cannot both apply a transition: the loser re-reads inside its own transaction.

Item states and transitions are the interface's table, nothing else (:data:`TRANSITIONS`; a test
parses ``docs/interface.md`` and compares). Every transition names its cause, is checked against
the stored state and ``rev`` (compare-and-set) and writes an ``item_state`` event. A refused
transition raises :class:`IllegalTransition` and changes nothing; a state the code does not know,
read from an old or damaged store, raises :class:`ItemStateUnknown` (never a guess).

Round safety (what the invariants in :func:`invariant_violations` pin):

* an item with any round is never moved to ``skipped``; an item with a non-terminal round is not
  moved to ``rejected`` (the human action ends the round first) -- only ``closed`` moves it, and
  closing ends the item's non-terminal rounds in the same transaction (a ``posting`` round gets
  ``post_unconfirmed``), returned as :attr:`Change.closed_rounds` so the caller can cancel jobs;
* ``posted`` needs a ``posted`` latest round and no round in progress; ``posted -> open`` needs
  the new round to exist already (create the round, then move the item, in one transaction);
* a permanent skip (``bot_author``, ``bot_unknown``, ``own_pr``) is final except for ``closed``;
* ``hook_veto`` is never cleared by an ``open`` decision alone: only a new head (a current
  snapshot whose head differs from ``vetoed_head``) or ``rerun`` clears it.

Applying a snapshot (:meth:`Items.apply_snapshot`) is the one place that matches instances,
decides (``skiprules``), creates items and records what selection needs: the candidate's LISTING
values (head, draft, ``updated_at``) -- never the snapshot's, even when the head moved, so the
next listing differs and one more snapshot is taken --, ``last_snapshot_at``, and the cleared
``posted_since_snapshot`` and ``needs_snapshot`` flags. An ``undecided`` decision creates no item
and changes no state; it still records the attempt (``last_snapshot_at`` for an existing item, a
failure-like ``prs.last_failed_at`` marker for a brand-new candidate) so persistent undecided
requests cannot starve ``poll.max_snapshots``.

Decisions that deserve a note (conservative readings of the interface):

* A snapshot that says ``closed`` or ``merged`` closes nothing: it is not proof (a lagging
  replica), and a closed round is terminal. Only a ``forgectl show`` read does
  (:meth:`Items.record_pr_read`). A listed, open PR reopens a ``closed`` item when its snapshot
  is current, says ``open`` and the decision is ``open`` or ``skip`` (a ``skip`` is applied in the
  same transaction, so the item never shows up as an open item without a round); an
  ``undecided`` decision leaves it ``closed`` and only records the attempt (no round is created).
* A snapshot with no request entry of mine decides nothing for any instance: it reopens, creates
  and re-requests nothing (a withdrawn request leaves the item as it is).
* GitHub re-request: the item is ``posted``, the snapshot is current, the entry for the instance
  is ``outstanding`` and its ``requested_at`` is an instant later than the latest ``posted_at``
  (null or unreadable is not a re-request). GitLab: the stored request state was ``reviewed``,
  observed after ``posted_at``, and is ``outstanding`` now. Both only set
  :attr:`InstanceResult.re_request`; the round and the ``posted -> open`` move belong to #21.
  Detection is durable: while a GitLab item is ``posted`` and the re-request is detected, the
  stored ``reviewed`` state is kept, so every snapshot detects it again until the
  ``posted -> open`` move (``re_request``), which stores ``outstanding``.
* Adoption of a real instance by a null-instance item uses ``requested_at`` null or not later
  than the item's ``first_seen_at``; an unparseable time is a new request.
* One snapshot can carry several of my requests (several instances): each is matched and decided
  on its own; non-null instances first, then a null one, which then matches the pair's newest.
* Not implemented (optional hardening): pinning a trusted login to its author id at first sight.
  The match happens inside the pure ``skiprules`` function, which has no store; the store-side
  half (a pin table) is only useful with that change and belongs with the per-author rules
  (issue #46).

Logging: item transitions and renames are appended to the store's ``events`` table as
``item_state``, ``round_state`` and ``item_renamed`` records (the ``log.jsonl`` fields); the
poll cycle (``poll.py``) copies them to ``log.jsonl`` from the returned :class:`Change` records.
Time: stored timestamps never move backwards (``max(old, now)``); ``last_snapshot_at`` and
``prs.last_failed_at`` are wall-clock epoch seconds, as snapshot selection reads them.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from .discover import Candidate, Identity, Scope
from .sanitize import LowerContractMismatch, is_valid_id, validate_id
from .skiprules import PERMANENT_SKIPS, SkipConfig, SkipDecision, decide, facts_from_taken
from .snapshots import ITEM_STATES, SKIP_REASONS, KnownItem, KnownPr, Taken
from .store import (
    RefNotFound,
    Store,
    StoreCorrupt,
    StoreError,
    StoreInputError,
    check_ts,
)

__all__ = [
    "ActiveRound",
    "Change",
    "Choice",
    "ClosedRound",
    "IllegalTransition",
    "InstanceResult",
    "ItemCasLost",
    "ItemError",
    "ItemRow",
    "ItemStateUnknown",
    "Items",
    "MyRequest",
    "Rename",
    "SnapshotOutcome",
    "TRANSITIONS",
    "CLOSURE_PENDING_KEY",
    "VETO_KEY_PREFIX",
    "choose_item",
    "invariant_violations",
    "my_requests",
]

DAY_SECONDS: Final = 24 * 3600
READ_CODES: Final = frozenset({"not_found", "permission_denied"})
UNREACHABLE_AFTER: Final = 3
_ITEM_ALPHABET: Final = "abcdefghijklmnopqrstuvwxyz234567"
_ID_ATTEMPTS: Final = 20
_FINGERPRINT_RE: Final = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_REQUEST_STATES: Final = frozenset({"outstanding", "reviewed"})
_CLOSE_CAUSES: Final = {"closed": "pr_closed", "merged": "pr_merged"}

# (from, to) -> the causes that may drive it. A test parses docs/interface.md (Item transitions).
_ANY_TO_CLOSED: Final = ("pr_closed", "pr_merged")
TRANSITIONS: Final[Mapping[tuple[str, str], tuple[str, ...]]] = {
    ("open", "skipped"): ("skip_rule",),
    ("skipped", "open"): ("skip_cleared", "rerun"),
    ("open", "posted"): ("round_posted",),
    ("posted", "open"): ("re_request", "rerun"),
    ("open", "rejected"): ("reject",),
    ("posted", "rejected"): ("reject",),
    ("skipped", "rejected"): ("reject",),
    ("rejected", "open"): ("rerun",),
    ("open", "closed"): _ANY_TO_CLOSED,
    ("skipped", "closed"): _ANY_TO_CLOSED,
    ("posted", "closed"): _ANY_TO_CLOSED,
    ("rejected", "closed"): _ANY_TO_CLOSED,
    ("closed", "open"): ("reopened",),
}


# --- errors -----------------------------------------------------------------------------------


class ItemError(StoreError):
    """Base of the item writer's refusals."""


class IllegalTransition(ItemError):
    """The transition is not in the interface's table, or a precondition of it does not hold.

    A programming or caller error (the human commands check their own refusals first), so it is
    an internal error; nothing was changed. ``details``: ``from``, ``to``, ``cause``.
    """


class ActiveRound(IllegalTransition):
    """The item has a non-terminal round: end it first (exit 20 ``round_active``)."""

    exit_code = 20
    code = "refused"
    reason = "round_active"


class ItemCasLost(ItemError):
    """The item's stored state or ``rev`` is not what the caller read (exit 20 ``cas_lost``)."""

    exit_code = 20
    code = "refused"
    reason = "cas_lost"


class ItemStateUnknown(StoreCorrupt):
    """A stored item has a state or skip reason this code does not know: fail closed."""


# --- records ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemRow:
    """One stored item. ``unreachable`` and the two snapshot flags are booleans."""

    id: str
    pr_id: str
    pr: str
    repo: str
    reviewer: str
    instance: str | None
    state: str
    skip_reason: str | None
    request_state: str | None
    requested_at: str | None
    request_seen_at: str | None
    not_found_count: int
    unreachable: bool
    vetoed_head: str | None
    last_checked_at: str | None
    first_seen_at: str | None
    last_seen_at: str | None
    created_at: str
    updated_at: str
    rev: int
    last_snapshot_at: float | None
    posted_since_snapshot: bool
    needs_snapshot: bool


@dataclass(frozen=True)
class ClosedRound:
    round_id: str
    from_state: str
    job_id: str | None
    run_id: str | None


@dataclass(frozen=True)
class Change:
    """One item state change (the ``item_state`` log record's fields)."""

    item_id: str
    pr: str
    from_state: str | None
    to_state: str
    cause: str
    reason: str | None = None  # the skip reason when ``to_state`` is skipped
    created: bool = False
    closed_rounds: tuple[ClosedRound, ...] = ()


@dataclass(frozen=True)
class Rename:
    item_id: str
    pr: str
    repo: str
    previous_repo: str


@dataclass(frozen=True)
class InstanceResult:
    """What one instance of one snapshot did. ``skip_cleared``, ``re_request`` and ``reopened``
    are the hints the start step (#21) acts on; none of them creates a round here."""

    instance: str | None
    item_id: str | None
    decision: SkipDecision
    created: bool = False
    changes: tuple[Change, ...] = ()
    re_request: bool = False
    skip_cleared: bool = False
    reopened: bool = False


@dataclass(frozen=True)
class SnapshotOutcome:
    pr_id: str
    filtered: bool = False  # renamed out of scope: only the attempt was recorded
    results: tuple[InstanceResult, ...] = ()
    renames: tuple[Rename, ...] = ()


@dataclass(frozen=True)
class MyRequest:
    """My own review-request entry (``review_requests[]``) for one instance."""

    instance: str | None
    state: str
    requested_at: str | None
    duplicate: bool = False  # two entries of mine for the instance: nothing is read from it


@dataclass(frozen=True)
class Choice:
    item: ItemRow | None
    adopt: bool = False  # store the sighted instance on ``item`` (a null item adopts it)


# --- SQL (every statement is a constant; values only travel as bound parameters) ----------------

_TERMINAL: Final = "('posted', 'failed', 'rejected', 'closed')"  # the rounds_one_active index
_COLS: Final = (
    "SELECT id, pr_id, pr, repo, reviewer, instance, state, skip_reason, request_state,"
    " requested_at, request_seen_at, not_found_count, unreachable, vetoed_head, last_checked_at,"
    " first_seen_at, last_seen_at, created_at, updated_at, rev, last_snapshot_at,"
    " posted_since_snapshot, needs_snapshot FROM items"
)
_ITEM_BY_ID: Final = _COLS + " WHERE id = ?"
_ITEM_ALL: Final = _COLS + " ORDER BY created_at, rowid"
_ITEM_PAIR: Final = _COLS + " WHERE pr_id = ? AND reviewer = ? ORDER BY created_at DESC, rowid DESC"
_ITEM_OF_PR: Final = _COLS + " WHERE pr_id = ? ORDER BY created_at, rowid"
_ITEM_OF_REVIEWER: Final = _COLS + " WHERE reviewer = ? AND state != 'closed'"
_ITEM_EXISTS: Final = "SELECT 1 FROM items WHERE id = ?"
_ITEM_INSERT: Final = (
    "INSERT INTO items (id, pr_id, pr, repo, reviewer, instance, state, skip_reason,"
    " request_state, requested_at, request_seen_at, first_seen_at, last_seen_at, created_at,"
    " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_ITEM_MOVE: Final = (
    "UPDATE items SET state = ?, skip_reason = ?, vetoed_head = ?, rev = rev + 1,"
    " updated_at = max(updated_at, ?) WHERE id = ? AND state = ? AND rev = ?"
)
_ITEM_RESKIP: Final = (
    "UPDATE items SET skip_reason = ?, vetoed_head = NULL, rev = rev + 1,"
    " updated_at = max(updated_at, ?) WHERE id = ? AND state = 'skipped' AND skip_reason = ?"
    " AND rev = ?"
)
_ITEM_FLAG_POSTED: Final = "UPDATE items SET posted_since_snapshot = 1 WHERE id = ?"
_ITEM_DECISIONS: Final = "UPDATE items SET hook_decision_ids = ? WHERE id = ?"
_ITEM_ADOPT: Final = (
    "UPDATE items SET instance = ?, rev = rev + 1, updated_at = max(updated_at, ?)"
    " WHERE id = ? AND instance IS NULL AND rev = ?"
)
_ITEM_REQUEST: Final = (
    "UPDATE items SET request_state = ?, requested_at = ?, request_seen_at = ? WHERE id = ?"
)
_ITEMS_ATTEMPT: Final = (
    "UPDATE items SET last_snapshot_at = ?, posted_since_snapshot = 0, needs_snapshot = 0,"
    " last_seen_at = ?, last_checked_at = ?, unreachable = 0, not_found_count = 0"
    " WHERE pr_id = ? AND reviewer = ?"
)
_ITEMS_LISTED: Final = (
    "UPDATE items SET last_seen_at = ?, unreachable = 0, not_found_count = 0"
    " WHERE pr_id = ? AND reviewer = ?"
)
_ITEMS_PR_OK: Final = (
    "UPDATE items SET unreachable = 0, not_found_count = 0, last_checked_at = ? WHERE pr_id = ?"
)
_ITEM_REREQUESTED: Final = (
    "UPDATE items SET request_state = 'outstanding', request_seen_at = ?"
    " WHERE id = ? AND request_state = 'reviewed'"
)
_ITEMS_PR_MISS: Final = (
    "UPDATE items SET not_found_count = min(not_found_count + 1, 1000000), last_checked_at = ?,"
    " unreachable = CASE WHEN not_found_count + 1 >= ? THEN 1 ELSE unreachable END"
    " WHERE pr_id = ? AND state != 'closed'"
)
_ITEMS_PR_TRIED: Final = (
    "UPDATE items SET last_checked_at = ? WHERE pr_id = ? AND state != 'closed'"
)
_ITEM_RENAME: Final = "UPDATE items SET pr = ?, repo = ? WHERE id = ?"
_ITEMS_FLAG_EXTERNAL: Final = (
    "UPDATE items SET needs_snapshot = 1 WHERE state = 'skipped'"
    " AND skip_reason IN ('author_external', 'author_rule') AND needs_snapshot = 0"
)
_ROUNDS_ACTIVE: Final = (
    "SELECT id, state, job_id, run_id FROM rounds WHERE item_id = ? AND state NOT IN "
    + _TERMINAL
    + " ORDER BY n"
)
_ROUND_LATEST: Final = "SELECT state FROM rounds WHERE item_id = ? ORDER BY n DESC LIMIT 1"
_ROUND_ANY: Final = "SELECT 1 FROM rounds WHERE item_id = ? LIMIT 1"
_ROUND_LAST_POSTED: Final = (
    "SELECT max(posted_at) FROM rounds WHERE item_id = ? AND state = 'posted'"
)
_ROUND_CLOSE: Final = (
    "UPDATE rounds SET state = 'closed', closed_reason = ?,"
    " post_unconfirmed = CASE WHEN state = 'posting' THEN 1 ELSE post_unconfirmed END,"
    " rev = rev + 1, updated_at = max(updated_at, ?) WHERE id = ? AND state = ?"
)
_PRS_LISTING: Final = (
    "INSERT INTO prs (pr_id, listed_head, draft, listed_updated_at, last_listed_at,"
    " last_failed_at, updated_at) VALUES (?, ?, ?, ?, ?, NULL, ?)"
    " ON CONFLICT (pr_id) DO UPDATE SET listed_head = excluded.listed_head,"
    " draft = excluded.draft, listed_updated_at = excluded.listed_updated_at,"
    " last_listed_at = excluded.last_listed_at, last_failed_at = NULL,"
    " updated_at = max(prs.updated_at, excluded.updated_at)"
)
_PRS_FAILED: Final = (
    "INSERT INTO prs (pr_id, last_failed_at, updated_at) VALUES (?, ?, ?)"
    " ON CONFLICT (pr_id) DO UPDATE SET last_failed_at = excluded.last_failed_at,"
    " updated_at = max(prs.updated_at, excluded.updated_at)"
)
_PRS_LISTED: Final = (
    "UPDATE prs SET last_listed_at = ?, updated_at = max(updated_at, ?) WHERE pr_id = ?"
)
_PRS_KNOWN: Final = (
    "SELECT pr_id, listed_head, draft, listed_updated_at, last_failed_at FROM prs"
    " WHERE pr_id IN (SELECT value FROM json_each(?))"
)
_KNOWN_ITEMS: Final = (
    "SELECT i.pr_id, i.state, i.skip_reason, i.last_snapshot_at, i.posted_since_snapshot,"
    " i.needs_snapshot, EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id AND r.state"
    " NOT IN " + _TERMINAL + ") FROM items i WHERE i.reviewer = ?"
    " AND i.pr_id IN (SELECT value FROM json_each(?)) ORDER BY i.created_at, i.rowid"
)
_OPEN_NO_ROUND: Final = (
    _COLS + " WHERE reviewer = ? AND state = 'open' AND pr_id IN (SELECT value FROM json_each(?))"
    " AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = items.id)"
    " ORDER BY created_at, rowid"
)
_META_GET: Final = "SELECT value FROM meta WHERE key = ?"
_META_PUT: Final = (
    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)"
    " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
    " updated_at = max(meta.updated_at, excluded.updated_at)"
)
_META_DEL: Final = "DELETE FROM meta WHERE key = ?"
_FINGERPRINT_KEY: Final = "trust_fingerprint"
# The ``pre-round`` veto memory of one item (kept by :mod:`rounds`, forgotten here when the item
# reaches a terminal state, in the moving transaction).
VETO_KEY_PREFIX: Final = "veto:"
# Rounds closed with a PR whose jobs or runs may still be live: ``{round id: closed at}``. Written
# in the closing transaction (a crash cannot lose it), settled and removed by
# :mod:`staleness` (issue #24).
CLOSURE_PENDING_KEY: Final = "closure_cancel_pending"
_CLOSURE_STATES: Final = ("queued", "running", "escalated")
_V_SKIPPED_ROUND: Final = (
    "SELECT i.id FROM items i WHERE i.state = 'skipped'"
    " AND EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id)"
)
_V_CLOSED_ACTIVE: Final = (
    "SELECT i.id FROM items i WHERE i.state = 'closed' AND EXISTS"
    " (SELECT 1 FROM rounds r WHERE r.item_id = i.id AND r.state NOT IN " + _TERMINAL + ")"
)
_V_POSTED_LATEST: Final = (
    "SELECT i.id FROM items i WHERE i.state = 'posted' AND ("
    "(SELECT r.state FROM rounds r WHERE r.item_id = i.id ORDER BY r.n DESC LIMIT 1)"
    " IS NOT 'posted' OR EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id"
    " AND r.state NOT IN " + _TERMINAL + "))"
)
_V_STATE: Final = (
    "SELECT id FROM items WHERE state NOT IN ('open', 'skipped', 'posted', 'rejected', 'closed')"
)
_V_REASON: Final = (
    "SELECT id FROM items WHERE skip_reason IS NOT NULL AND skip_reason NOT IN"
    " ('draft', 'bot_author', 'bot_unknown', 'own_pr', 'author_rule', 'author_external',"
    " 'already_reviewed', 'hook_veto')"
)
_V_PERMANENT: Final = (
    "SELECT i.id FROM items i WHERE i.skip_reason IN ('bot_author', 'bot_unknown', 'own_pr')"
    " AND EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = i.id)"
)
assert ITEM_STATES == {"open", "skipped", "posted", "rejected", "closed"}
assert set(SKIP_REASONS) == {
    "draft", "bot_author", "bot_unknown", "own_pr", "author_rule", "author_external",
    "already_reviewed", "hook_veto",
}  # fmt: skip


# --- pure helpers -----------------------------------------------------------------------------


def _instant(text: object) -> datetime | None:
    """A timestamp with an offset as an aware datetime, else None."""
    if not isinstance(text, str) or len(text) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("t", "T").replace("z", "Z"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _row(values: Sequence[Any]) -> ItemRow:
    state, reason = values[6], values[7]
    if not isinstance(state, str) or state not in ITEM_STATES:
        raise ItemStateUnknown(
            f"item {values[0]} has an unknown state", details={"item": str(values[0])}
        )
    if (state == "skipped") != (reason is not None) or (
        reason is not None and reason not in SKIP_REASONS
    ):
        raise ItemStateUnknown(
            f"item {values[0]} has an inconsistent skip reason", details={"item": str(values[0])}
        )
    last = values[20]
    return ItemRow(
        id=values[0], pr_id=values[1], pr=values[2], repo=values[3], reviewer=values[4],
        instance=values[5], state=state, skip_reason=reason, request_state=values[8],
        requested_at=values[9], request_seen_at=values[10], not_found_count=int(values[11]),
        unreachable=bool(values[12]), vetoed_head=values[13], last_checked_at=values[14],
        first_seen_at=values[15], last_seen_at=values[16], created_at=values[17],
        updated_at=values[18], rev=int(values[19]),
        last_snapshot_at=float(last) if last is not None else None,
        posted_since_snapshot=bool(values[21]), needs_snapshot=bool(values[22]),
    )  # fmt: skip


def _adoptable(item: ItemRow, requested_at: str | None) -> bool:
    """A real instance may be adopted by a null-instance item (interface: Identifiers)."""
    if requested_at is None:
        return True
    asked, first = _instant(requested_at), _instant(item.first_seen_at or item.created_at)
    return asked is not None and first is not None and asked <= first


def choose_item(rows: Sequence[ItemRow], instance: str | None, requested_at: str | None) -> Choice:
    """Which of a pair's items (newest first) a sighted ``instance`` is, per the interface.

    A real instance matches exactly; otherwise the newest item adopts it when that item has no
    instance and the request is not newer than the item's first sight; otherwise it is new. A
    null instance is the pair's newest item, closed included; only when several items of the
    pair have a null instance does the newest one that is not closed win. Pure.
    """
    if not rows:
        return Choice(None)
    if instance is not None:
        for row in rows:
            if row.instance == instance:
                return Choice(row)
        newest = rows[0]
        if newest.instance is None and _adoptable(newest, requested_at):
            return Choice(newest, adopt=True)
        return Choice(None)
    nulls = [r for r in rows if r.instance is None]
    if len(nulls) > 1:
        return Choice(next((r for r in nulls if r.state != "closed"), nulls[0]))
    return Choice(rows[0])


def my_requests(document: object, who: Identity) -> list[MyRequest] | None:
    """My ``user`` entries of ``review_requests`` (teams and other accounts are not mine).

    ``None`` when the document cannot be read (a missing list, an entry of the wrong shape): the
    caller decides nothing. A malformed ``instance`` is a ``lower_contract_mismatch``. Two
    entries of mine for one instance are one entry marked ``duplicate``.
    """
    entries = document.get("review_requests") if isinstance(document, Mapping) else None
    if not isinstance(entries, list):
        return None
    found: dict[str | None, MyRequest] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            return None
        reviewer = entry.get("reviewer")
        if not isinstance(reviewer, Mapping):
            return None
        kind, rid = reviewer.get("kind"), reviewer.get("id")
        if not isinstance(kind, str) or not (rid is None or isinstance(rid, str)):
            return None
        if kind != "user" or not who.is_me(rid):
            continue
        instance = entry.get("instance")
        if instance is not None:
            validate_id("instance", instance, lower_tool="forgectl", field="instance")
        state, at = entry.get("state"), entry.get("requested_at")
        if not isinstance(state, str) or state not in _REQUEST_STATES:
            return None
        if not (at is None or (isinstance(at, str) and len(at) <= 64)):
            return None
        if instance in found:
            found[instance] = MyRequest(instance, state, at, duplicate=True)
        else:
            found[instance] = MyRequest(instance, state, at)
    return list(found.values())


def _check_pr_id(value: object) -> str:
    if not is_valid_id("pr_id", value):
        raise StoreInputError("pr_id is not a valid pull request id")
    assert isinstance(value, str)
    return value


def _check_reviewer(who: Identity) -> str:
    key = str(getattr(who, "key", ""))
    host, _, account = key.partition("/")
    if (
        not is_valid_id("host", host)
        or not re.fullmatch(r"[A-Za-z0-9:/_=-]{1,128}", account)
        or who.host != host
    ):
        raise StoreInputError("identity is not a valid reviewer key")
    return key


def _json_ids(pr_ids: Iterable[str]) -> str:
    return json.dumps([_check_pr_id(p) for p in pr_ids])


# --- the writer -------------------------------------------------------------------------------


class Items:
    """The item writer over one open :class:`Store`. Cheap; make one per command."""

    def __init__(
        self,
        store: Store,
        *,
        clock: Callable[[], str] | None = None,
        epoch: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self._clock = clock or store.now
        self._epoch = epoch

    @property
    def conn(self) -> sqlite3.Connection:
        return self.store.conn

    def _ts(self) -> str:
        return check_ts(self._clock())

    def _now_epoch(self) -> float:
        value = float(self._epoch())
        if not math.isfinite(value):
            raise StoreInputError("the epoch clock is not a finite number")
        return value

    # -- reads -----------------------------------------------------------------------------

    def get(self, item_id: str) -> ItemRow:
        if not is_valid_id("item_id", item_id):
            raise StoreInputError("item id must look like rw-xxxxxxxx")
        found = self.conn.execute(_ITEM_BY_ID, (item_id,)).fetchone()
        if found is None:
            raise RefNotFound(f"no item {item_id}")
        return _row(found)

    def all_rows(self) -> list[ItemRow]:
        return [_row(r) for r in self.conn.execute(_ITEM_ALL)]

    def of_pr(self, pr_id: str) -> list[ItemRow]:
        return [_row(r) for r in self.conn.execute(_ITEM_OF_PR, (_check_pr_id(pr_id),))]

    def _pair(self, pr_id: str, reviewer: str) -> list[ItemRow]:
        return [_row(r) for r in self.conn.execute(_ITEM_PAIR, (pr_id, reviewer))]

    def _has_round(self, item_id: str) -> bool:
        return self.conn.execute(_ROUND_ANY, (item_id,)).fetchone() is not None

    def open_without_round(self, who: Identity, pr_ids: Iterable[str]) -> list[ItemRow]:
        """Open items with no round of the listed pull requests (the start step's candidates)."""
        return [
            _row(r)
            for r in self.conn.execute(_OPEN_NO_ROUND, (_check_reviewer(who), _json_ids(pr_ids)))
        ]

    def known_prs(self, who: Identity, pr_ids: Iterable[str]) -> dict[str, KnownPr]:
        """The stored view :func:`snapshots.select` reads, for the given pull requests."""
        reviewer, wanted = _check_reviewer(who), _json_ids(pr_ids)
        items: dict[str, list[KnownItem]] = {}
        for pr_id, state, reason, last, posted, needs, has_round in self.conn.execute(
            _KNOWN_ITEMS, (reviewer, wanted)
        ):
            try:
                known = KnownItem(
                    state=state,
                    skip_reason=reason,
                    has_open_round=bool(has_round),
                    posted_since_snapshot=bool(posted),
                    needs_snapshot=bool(needs),
                    last_snapshot_at=float(last)
                    if last is not None and math.isfinite(last)
                    else None,
                )
            except ValueError as error:
                raise ItemStateUnknown(
                    "a stored item has an unknown state or skip reason", details={"pr_id": pr_id}
                ) from error
            items.setdefault(pr_id, []).append(known)
        out: dict[str, KnownPr] = {}
        seen: set[str] = set()
        for pr_id, head, draft, updated, failed in self.conn.execute(_PRS_KNOWN, (wanted,)):
            seen.add(pr_id)
            out[pr_id] = KnownPr(
                items=tuple(items.get(pr_id, ())),
                listed_head=head,
                listed_draft=None if draft is None else bool(draft),
                listed_updated_at=updated,
                last_failed_at=float(failed)
                if failed is not None and math.isfinite(failed)
                else None,
            )
        for pr_id, group in items.items():
            if pr_id not in seen:
                out[pr_id] = KnownPr(items=tuple(group))
        return out

    def unlisted_checks(
        self, who: Identity, *, listed: Collection[str], recheck_interval: float
    ) -> list[tuple[str, str]]:
        """``(pr_id, pr)`` of pull requests the listing did not return that are due one
        ``forgectl show``: an open item with no round every ``recheck_interval``, any other item
        without a round in progress every 24 hours. A closed item is never checked."""
        if (
            isinstance(recheck_interval, bool)
            or not isinstance(recheck_interval, int | float)
            or not math.isfinite(recheck_interval)
            or recheck_interval < 0
        ):
            raise StoreInputError("recheck_interval must be a finite number of seconds >= 0")
        reviewer, now = _check_reviewer(who), _instant(self._ts())
        assert now is not None
        skip = set(listed)
        due: dict[str, str] = {}
        for raw in self.conn.execute(_ITEM_OF_REVIEWER, (reviewer,)):
            row = _row(raw)
            if row.pr_id in skip or row.pr_id in due:
                continue
            if self.conn.execute(_ROUNDS_ACTIVE, (row.id,)).fetchone() is not None:
                continue  # read by the cycle's own PR read
            every = (
                float(recheck_interval)
                if row.state == "open" and not self._has_round(row.id)
                else DAY_SECONDS
            )
            last = _instant(row.last_checked_at)
            if last is None or (now - last).total_seconds() >= every:
                due[row.pr_id] = row.pr
        return sorted(due.items())

    # -- events ----------------------------------------------------------------------------

    def _event(self, item: ItemRow, change: Change) -> None:
        self.store.append_event(
            item.id,
            "item_state",
            {
                "item": item.id,
                "pr": item.pr,
                "from": change.from_state,
                "to": change.to_state,
                "reason": change.reason or change.cause,
            },
            ts=self._ts(),
        )

    # -- transitions -----------------------------------------------------------------------

    def transition(
        self,
        item_id: str,
        to: str,
        cause: str,
        *,
        expect_state: str,
        expect_rev: int,
        reason: str | None = None,
        vetoed_head: str | None = None,
    ) -> Change:
        """Move one item along the interface's table, or raise without changing anything.

        ``reason`` is the skip reason (required for ``skipped``, refused otherwise);
        ``vetoed_head`` is stored with a ``hook_veto``. ``expect_state`` and ``expect_rev`` are
        required: the move is a compare-and-set against what the caller read
        (:class:`ItemCasLost`), checked before the transition table.
        """
        with self.store.transaction():
            row = self.get(item_id)
            return self._move(
                row,
                to,
                cause,
                reason,
                vetoed_head,
                expect_state=expect_state,
                expect_rev=expect_rev,
            )

    def _refuse(self, row: ItemRow, to: str, cause: str, why: str) -> IllegalTransition:
        return IllegalTransition(
            f"item {row.id}: {row.state} -> {to} by {cause} is refused ({why})",
            details={"from": row.state, "to": to, "cause": cause, "why": why},
        )

    def _move(
        self,
        row: ItemRow,
        to: str,
        cause: str,
        reason: str | None = None,
        vetoed_head: str | None = None,
        *,
        expect_state: str | None = None,
        expect_rev: int | None = None,
        clear_veto: bool = False,
    ) -> Change:
        if (expect_state is not None and expect_state != row.state) or (
            expect_rev is not None and expect_rev != row.rev
        ):
            raise ItemCasLost(
                f"item {row.id} changed since it was read",
                details={"item": row.id, "state": row.state, "rev": row.rev},
            )
        if cause not in TRANSITIONS.get((row.state, to), ()):
            raise self._refuse(row, to, cause, "not in the transition table")
        if (to == "skipped") != (reason is not None) or (
            reason is not None and reason not in SKIP_REASONS
        ):
            raise self._refuse(row, to, cause, "skip reason")
        if vetoed_head is not None and reason != "hook_veto":
            raise self._refuse(row, to, cause, "vetoed_head without hook_veto")
        if vetoed_head is not None and not (
            isinstance(vetoed_head, str) and _SHA_RE.fullmatch(vetoed_head)
        ):
            raise StoreInputError("vetoed_head is not a valid head sha")
        if (row.state, row.skip_reason, to, cause) == (
            "skipped",
            "hook_veto",
            "open",
            "skip_cleared",
        ) and not clear_veto:
            raise self._refuse(row, to, cause, "a veto is cleared by a new head or rerun only")
        if row.state == "skipped" and row.skip_reason in PERMANENT_SKIPS and to != "closed":
            raise self._refuse(row, to, cause, "permanent skip")
        closed: tuple[ClosedRound, ...] = ()
        if to == "closed":
            closed = self._close_rounds(row, cause)
        else:
            active = self.conn.execute(_ROUNDS_ACTIVE, (row.id,)).fetchone()
            if to == "skipped" and self._has_round(row.id):
                raise self._refuse(row, to, cause, "the item has a round")
            if to == "rejected" and active is not None:
                raise ActiveRound(
                    f"item {row.id} has a round in progress: end it first",
                    details={"from": row.state, "to": to, "cause": cause},
                )
            if to == "posted":
                latest = self.conn.execute(_ROUND_LATEST, (row.id,)).fetchone()
                if latest is None or latest[0] != "posted" or active is not None:
                    raise self._refuse(row, to, cause, "needs a posted latest round only")
            if (row.state, to) == ("posted", "open") and active is None:
                raise self._refuse(row, to, cause, "create the new round first")
        stamp = self._ts()
        done = self.conn.execute(
            _ITEM_MOVE,
            (
                to,
                reason,
                vetoed_head if to == "skipped" else None,
                stamp,
                row.id,
                row.state,
                row.rev,
            ),
        )
        if done.rowcount != 1:
            raise ItemCasLost(f"item {row.id} changed concurrently", details={"item": row.id})
        if to in ("closed", "rejected"):
            self.conn.execute(_META_DEL, (VETO_KEY_PREFIX + row.id,))
        if to == "posted":
            self.conn.execute(_ITEM_FLAG_POSTED, (row.id,))
        if (row.state, to, cause) == ("posted", "open", "re_request"):
            self.conn.execute(_ITEM_REREQUESTED, (stamp, row.id))
        change = Change(row.id, row.pr, row.state, to, cause, reason, closed_rounds=closed)
        self._event(row, change)
        return change

    def _close_rounds(self, row: ItemRow, cause: str) -> tuple[ClosedRound, ...]:
        closed_reason = "pr_merged" if cause == "pr_merged" else "pr_closed"
        out: list[ClosedRound] = []
        for round_id, state, job_id, run_id in self.conn.execute(
            _ROUNDS_ACTIVE, (row.id,)
        ).fetchall():
            stamp = self._ts()
            done = self.conn.execute(_ROUND_CLOSE, (closed_reason, stamp, round_id, state))
            if done.rowcount != 1:
                raise ItemCasLost(
                    f"round {round_id} changed concurrently", details={"round": round_id}
                )
            self.store.append_event(
                row.id,
                "round_state",
                {"round": round_id, "from": state, "to": "closed", "reason": closed_reason},
                round_id=round_id,
                ts=stamp,
            )
            out.append(ClosedRound(round_id, state, job_id, run_id))
            if state in _CLOSURE_STATES:
                self._note_closure(round_id, stamp)
        return tuple(out)

    def _note_closure(self, round_id: str, stamp: str) -> None:
        """Remember, in the closing transaction, that the round may own a live job or run."""
        found = self.conn.execute(_META_GET, (CLOSURE_PENDING_KEY,)).fetchone()
        pending: dict[str, Any] = {}
        if found is not None:
            # A damaged list would lose the rounds already on it (and their live jobs): refuse.
            try:
                loaded = json.loads(found[0])
            except ValueError:
                loaded = None
            if not isinstance(loaded, dict):
                raise StoreCorrupt(f"the {CLOSURE_PENDING_KEY} meta value is damaged")
            pending = loaded
        pending[round_id] = stamp
        self.conn.execute(
            _META_PUT,
            (
                CLOSURE_PENDING_KEY,
                json.dumps(pending, separators=(",", ":"), sort_keys=True),
                stamp,
            ),
        )

    def note_closure(self, round_id: str) -> None:
        """Record that a round that was ended by a human (``reject``) may own a live job or run,
        in the caller's transaction: ``poll``'s closure settlement retries what the command's own
        cancel did not finish. Only a ``queued``, ``running`` or ``escalated`` round has any."""
        with self.store.transaction():
            self._note_closure(round_id, self._ts())

    def record_hook_decisions(self, item_id: str, decision_ids: Sequence[str]) -> None:
        """Store the ``pre-round`` hook's decision ids on the item (a veto; ids are validated)."""
        ids = list(decision_ids)
        if len(ids) > 32 or not all(is_valid_id("decision_id", d) for d in ids):
            raise StoreInputError("decision ids must be a short list of valid ids")
        self.get(item_id)
        self.conn.execute(_ITEM_DECISIONS, (json.dumps(ids) if ids else None, item_id))

    def mark_posted(self, item_id: str, *, expect_state: str, expect_rev: int) -> Change:
        """``open -> posted`` once the latest round is ``posted`` (flags a snapshot); a
        compare-and-set like :meth:`transition`."""
        return self.transition(
            item_id, "posted", "round_posted", expect_state=expect_state, expect_rev=expect_rev
        )

    def _reskip(self, row: ItemRow, reason: str) -> Change:
        """``skipped`` stays ``skipped`` with another non-permanent-to-any reason (draft cleared
        but the author is external, a veto replaced by a decided skip)."""
        if row.skip_reason in PERMANENT_SKIPS or reason not in SKIP_REASONS:
            raise self._refuse(row, "skipped", "skip_rule", "permanent or unknown reason")
        done = self.conn.execute(
            _ITEM_RESKIP, (reason, self._ts(), row.id, row.skip_reason, row.rev)
        )
        if done.rowcount != 1:
            raise ItemCasLost(f"item {row.id} changed concurrently", details={"item": row.id})
        change = Change(row.id, row.pr, "skipped", "skipped", "skip_rule", reason)
        self._event(row, change)
        return change

    # -- closing and PR reads --------------------------------------------------------------

    def close_pr(self, pr_id: str, how: str) -> list[Change]:
        """Close every not-yet-closed item of the pull request (``how``: ``closed`` or
        ``merged``), ending their non-terminal rounds. Idempotent.

        Deliberately unconditional (no compare-and-set): it records a fact about the pull
        request, not a decision about one item read earlier, so it wins over any item state. A
        round-lease holder committing with a stale ``rev`` then loses (``CasLost``)."""
        if how not in _CLOSE_CAUSES:
            raise StoreInputError("how must be closed or merged")
        out: list[Change] = []
        with self.store.transaction():
            for row in self.of_pr(pr_id):
                if row.state != "closed":
                    out.append(self._move(row, "closed", _CLOSE_CAUSES[how]))
        return out

    def record_pr_read(self, pr_id: str, state: str) -> list[Change]:
        """A successful ``forgectl show``: a merged or closed PR closes its items; any success
        clears ``unreachable`` and the miss count and stamps ``last_checked_at``."""
        if state not in {"open", "closed", "merged"}:
            raise StoreInputError("state must be open, closed or merged")
        _check_pr_id(pr_id)
        with self.store.transaction():
            self.conn.execute(_ITEMS_PR_OK, (self._ts(), pr_id))  # closed items included
            if state != "open":
                return self.close_pr(pr_id, state)
            return []

    def record_pr_read_failure(self, pr_id: str, code: str) -> None:
        """A failed ``forgectl show``. ``not_found`` and ``permission_denied`` count; the third
        in a row sets ``unreachable``. Any other failure only stamps ``last_checked_at`` (the
        read was tried), so a pull request whose read always fails is not retried before a
        later one every cycle. Nothing is ever closed."""
        _check_pr_id(pr_id)
        with self.store.transaction():
            if code in READ_CODES:
                self.conn.execute(_ITEMS_PR_MISS, (self._ts(), UNREACHABLE_AFTER, pr_id))
            else:
                self.conn.execute(_ITEMS_PR_TRIED, (self._ts(), pr_id))

    # -- listings and failures -------------------------------------------------------------

    def record_listing(self, who: Identity, candidates: Iterable[Candidate]) -> list[Rename]:
        """A host listing: items of listed pull requests are marked seen and reachable and
        follow a rename. Creates nothing and stores no listing values (those are stored with a
        snapshot, so a change is never marked as seen before it was read)."""
        reviewer = _check_reviewer(who)
        renames: list[Rename] = []
        for cand in candidates:
            pr_id = _check_pr_id(cand.pr_id)
            with self.store.transaction():
                if not self._pair(pr_id, reviewer):
                    continue
                stamp = self._ts()
                self.conn.execute(_ITEMS_LISTED, (stamp, pr_id, reviewer))
                self.conn.execute(_PRS_LISTED, (stamp, stamp, pr_id))
                renames += self._rename(pr_id, cand.pr, cand.repo)
        return renames

    def _rename(self, pr_id: str, pr: str, repo: str) -> list[Rename]:
        out: list[Rename] = []
        for row in self.of_pr(pr_id):
            if row.pr == pr and row.repo == repo:
                continue
            self.conn.execute(_ITEM_RENAME, (pr, repo, row.id))
            self.store.append_event(
                row.id,
                "item_renamed",
                {"item": row.id, "pr": pr, "repo": repo, "previous_repo": row.repo},
                ts=self._ts(),
            )
            out.append(Rename(row.id, pr, repo, row.repo))
        return out

    def record_snapshot_failure(self, pr_id: str) -> None:
        """A failed snapshot: stamp ``last_failed_at`` so the PR sorts behind untried ones. The
        stored listing values stay, so the change that caused the snapshot is still pending."""
        _check_pr_id(pr_id)
        with self.store.transaction():
            self.conn.execute(_PRS_FAILED, (pr_id, self._now_epoch(), self._ts()))

    # -- the trust fingerprint -------------------------------------------------------------

    def trust_fingerprint(self) -> str | None:
        found = self.conn.execute(_META_GET, (_FINGERPRINT_KEY,)).fetchone()
        return None if found is None else str(found[0])

    def sync_trust_fingerprint(self, fingerprint: str) -> int:
        """Flag every ``author_external`` and ``author_rule`` item ``needs_snapshot`` when the
        stored fingerprint differs, then store the new one, in one transaction. Returns the number
        flagged."""
        if not isinstance(fingerprint, str) or _FINGERPRINT_RE.fullmatch(fingerprint) is None:
            raise StoreInputError("the trust fingerprint must be 1 to 128 identifier characters")
        with self.store.transaction():
            if self.trust_fingerprint() == fingerprint:
                return 0
            flagged = self.conn.execute(_ITEMS_FLAG_EXTERNAL).rowcount
            self.conn.execute(_META_PUT, (_FINGERPRINT_KEY, fingerprint, self._ts()))
            return int(flagged)

    # -- applying a snapshot ---------------------------------------------------------------

    def apply_snapshot(
        self,
        taken: Taken,
        who: Identity,
        config: SkipConfig,
        *,
        scope: Scope | None = None,
    ) -> SnapshotOutcome:
        """Match, decide and record one taken snapshot in one transaction (see the module doc).

        Raises :class:`LowerContractMismatch` for a snapshot bound to another PR or an instance
        outside the grammar, and :class:`StoreInputError` for ids outside the grammars; nothing
        is written then. ``scope`` is re-applied to the snapshot's repo when it was renamed.
        """
        cand, snap = taken.pick.candidate, taken.snapshot
        pr_id, reviewer = _check_pr_id(cand.pr_id), _check_reviewer(who)
        if cand.repo.partition("/")[0] != who.host:
            raise StoreInputError("the candidate is not on the identity's host")
        if snap.pr_id != cand.pr_id:
            raise LowerContractMismatch("forgectl", "pr_id", "pr_id", snap.pr_id)
        if taken.renamed and scope is None:
            raise StoreInputError("a renamed snapshot needs the scope to re-apply")
        mine = my_requests(snap.doc, who)  # may raise before anything is written
        with self.store.transaction():
            stamp, epoch = self._ts(), self._now_epoch()
            if taken.renamed and scope is not None and not scope.contains(snap.repo):
                self._record_attempt(pr_id, reviewer, cand, stamp, epoch)
                return SnapshotOutcome(pr_id, filtered=True)
            renames = tuple(self._rename(pr_id, snap.pr, snap.repo)) if taken.renamed else ()
            results: list[InstanceResult] = []
            if mine is None:
                results.append(
                    InstanceResult(None, None, SkipDecision("undecided", why="facts_invalid"))
                )
            else:
                wanted = sorted(
                    (r for r in mine if r.instance is not None), key=lambda r: str(r.instance)
                ) + [r for r in mine if r.instance is None]
                for entry in wanted:  # no entry of mine: nothing is matched, nothing changes
                    results.append(self._apply_instance(taken, who, config, reviewer, entry, stamp))
            self._record_attempt(pr_id, reviewer, cand, stamp, epoch)
            return SnapshotOutcome(pr_id, results=tuple(results), renames=renames)

    def _record_attempt(
        self, pr_id: str, reviewer: str, cand: Candidate, stamp: str, epoch: float
    ) -> None:
        """Store the listing values and the attempt; a PR that still has no item gets the
        failure-like marker instead (and its listing values stay unset)."""
        if self._pair(pr_id, reviewer):
            self.conn.execute(_ITEMS_ATTEMPT, (epoch, stamp, stamp, pr_id, reviewer))
            self.conn.execute(
                _PRS_LISTING,
                (pr_id, cand.head_sha, int(bool(cand.draft)), cand.updated_at, stamp, stamp),
            )
        else:
            self.conn.execute(_PRS_FAILED, (pr_id, epoch, stamp))

    def _new_id(self) -> str:
        for _ in range(_ID_ATTEMPTS):
            item_id = "rw-" + "".join(secrets.choice(_ITEM_ALPHABET) for _ in range(8))
            if self.conn.execute(_ITEM_EXISTS, (item_id,)).fetchone() is None:
                return item_id
        raise ItemError("could not find a free item id")  # pragma: no cover

    def _apply_instance(
        self,
        taken: Taken,
        who: Identity,
        config: SkipConfig,
        reviewer: str,
        entry: MyRequest | None,
        stamp: str,
    ) -> InstanceResult:
        cand, snap = taken.pick.candidate, taken.snapshot
        instance = None if entry is None else entry.instance
        rows = self._pair(cand.pr_id, reviewer)
        choice = choose_item(rows, instance, None if entry is None else entry.requested_at)
        item = choice.item
        facts = facts_from_taken(
            taken, who, instance=instance, has_round=item is not None and self._has_round(item.id)
        )
        decision = decide(facts, config)
        has_round = item is not None and self._has_round(item.id)
        changes: list[Change] = []
        created = reopened = re_request = skip_cleared = False
        if item is None:
            if decision.outcome == "undecided":
                return InstanceResult(instance, None, decision)
            newest = rows[0].created_at if rows else stamp
            item_id = self._new_id()
            skipped = decision.outcome == "skip"
            self.conn.execute(
                _ITEM_INSERT,
                (
                    item_id, cand.pr_id, snap.pr, snap.repo, reviewer, instance,
                    "skipped" if skipped else "open", decision.reason if skipped else None,
                    None, None, None, stamp, stamp, max(stamp, newest), max(stamp, newest),
                ),
            )  # fmt: skip
            item = self.get(item_id)
            change = Change(
                item_id, item.pr, None, item.state, "new", item.skip_reason, created=True
            )
            self._event(item, change)
            changes.append(change)
            created = True
        else:
            if choice.adopt:
                done = self.conn.execute(_ITEM_ADOPT, (instance, stamp, item.id, item.rev))
                if done.rowcount != 1:
                    raise ItemCasLost(
                        f"item {item.id} changed concurrently", details={"item": item.id}
                    )
                item = self.get(item.id)
            if (
                item.state == "closed"
                and snap.state == "open"
                and taken.current
                and decision.outcome in {"open", "skip"}
            ):
                changes.append(self._move(item, "open", "reopened"))
                item, reopened = self.get(item.id), True
            re_request = self._is_re_request(item, entry, who, taken)
            for change in self._decide_on(item, decision, taken, has_round):
                changes.append(change)
                skip_cleared = skip_cleared or change.cause == "skip_cleared"
        keep_reviewed = re_request and who.backend == "gitlab"  # detect again until the move
        if entry is not None and not entry.duplicate and taken.current and not keep_reviewed:
            self.conn.execute(_ITEM_REQUEST, (entry.state, entry.requested_at, stamp, item.id))
        return InstanceResult(
            instance, item.id, decision, created, tuple(changes), re_request, skip_cleared, reopened
        )

    def _decide_on(
        self, item: ItemRow, decision: SkipDecision, taken: Taken, has_round: bool
    ) -> list[Change]:
        """Apply a decision to an existing item: only the moves the table allows, and never
        ``skipped`` for an item with a round."""
        if item.state == "open":
            if decision.outcome == "skip" and not has_round and decision.reason is not None:
                return [self._move(item, "skipped", "skip_rule", decision.reason)]
        elif item.state == "skipped" and item.skip_reason not in PERMANENT_SKIPS:
            veto_holds = item.skip_reason == "hook_veto" and not (
                taken.current
                and item.vetoed_head is not None
                and taken.snapshot.head_sha != item.vetoed_head
            )
            if decision.outcome == "skip" and decision.reason not in {None, item.skip_reason}:
                assert decision.reason is not None
                if veto_holds and decision.reason not in PERMANENT_SKIPS:
                    return []  # a transient skip never displaces a veto at the same head
                return [self._reskip(item, decision.reason)]
            if decision.outcome == "open":
                if veto_holds:
                    return []  # an open decision never clears a veto; a new head does
                return [self._move(item, "open", "skip_cleared", clear_veto=True)]
        return []

    def _is_re_request(
        self, item: ItemRow, entry: MyRequest | None, who: Identity, taken: Taken
    ) -> bool:
        if item.state != "posted" or entry is None or entry.duplicate or not taken.current:
            return False
        posted = _instant(
            (self.conn.execute(_ROUND_LAST_POSTED, (item.id,)).fetchone() or (None,))[0]
        )
        if posted is None or entry.state != "outstanding":
            return False
        if who.backend == "github":
            asked = _instant(entry.requested_at)
            return asked is not None and asked > posted
        if who.backend == "gitlab":
            seen = _instant(item.request_seen_at)
            return item.request_state == "reviewed" and seen is not None and seen > posted
        return False


def invariant_violations(store: Store) -> list[str]:
    """Every item whose stored state contradicts its rounds (empty when the store is sound).

    Used by the property tests and available to ``status``/``prune`` checks.
    """
    c = store.conn
    out: list[str] = []
    for label, cursor in (
        ("skipped item has a round", c.execute(_V_SKIPPED_ROUND)),
        ("closed item has a round in progress", c.execute(_V_CLOSED_ACTIVE)),
        ("posted item without a posted latest round, or with one in progress",
         c.execute(_V_POSTED_LATEST)),
        ("unknown item state", c.execute(_V_STATE)),
        ("unknown skip reason", c.execute(_V_REASON)),
        ("a round exists on a permanently skipped item", c.execute(_V_PERMANENT)),
    ):  # fmt: skip
        out.extend(f"{label}: {row[0]}" for row in cursor)
    return out
