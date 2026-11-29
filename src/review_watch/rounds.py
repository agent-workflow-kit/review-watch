"""The round state machine: creation, transitions and caps (issue #21).

A round is one review attempt of one item (interface: Rounds, Round states, Transitions). This
module owns every change of a round's ``state``; the item rows stay with :mod:`items`, and the
two are coupled in one transaction (below). Launch (#22), finalize (#23), staleness and cancel
(#24), the daily limit (#25), the hook runner (#26) and ``poll`` (#28) call into it.

State machine
-------------

:data:`TRANSITIONS` is the interface's list of transitions as ``(from, to) -> causes`` (a test
parses ``docs/interface.md``, Transitions, and compares; the two edges the prose gives only in
words, ``queued -> escalated`` and ``queued -> failed`` for an inline launch that observed no
run, are pinned by that test). :meth:`Rounds.transition` is the one writer. It is a
compare-and-set on the stored ``state`` and ``rev`` (:meth:`Leases.commit_round`), checked
against the table first; terminal rounds are immutable; a stored state this code does not know
raises :class:`RoundStateUnknown`, never a guess. A refused transition changes nothing.

Creation (interface: Creating a round)
--------------------------------------

:meth:`Rounds.create` runs the checks in the interface's order and returns one of three typed
outcomes (:class:`Created`, :class:`NotCreated`, :class:`Exists`):

1. the item's own state against the trigger (a stale compare-and-set that finds a round already
   in progress is :class:`Exists`, or :class:`RoundActive` for ``rerun``);
2. the per-author rule (``author_rule``, from :func:`author_rule_applies`, #46): no round, the
   item untouched;
3. the round cap (``max_rounds`` per PR across instances; counted by :func:`cap_count`);
4. the ``pre-round`` hook through the seam below (never held inside a database transaction);
5. one transaction: the round is inserted ``queued`` and the item is moved (``posted -> open``,
   ``skipped -> open``, ``rejected -> open``) -- the round first, as the item writer requires --
   so a crash leaves either both or neither. A ``stale`` latest round of a ``rerun`` is closed
   (``superseded``) in the same transaction.

Race safety. Every decision is re-evaluated inside the writing transaction (``BEGIN
IMMEDIATE``), so the cap and the one-round-per-item rule hold across processes: the partial
unique index ``rounds_one_active`` backs the check, never replaces it. A per-item lease
(``create:<item id>``) serializes creators around the hook call; nothing waits for it
(:class:`RoundBusy` after one re-read). Creating twice yields one round: the second call is
:class:`Exists`.

Seams
-----

* ``pre-round`` hook (#26): :class:`PreRoundRequest` in, :class:`PreRoundResult` out
  (``allow``, ``veto`` or ``escalate`` plus the decision ids). The runner supplies the callable
  to :meth:`Rounds.create`; the default allows. A veto of an item with no round skips the item
  (``hook_veto``, ``vetoed_head``); the item writer refuses ``skipped`` for an item that has a
  round, so a veto of a re-request or a ``rerun`` leaves the item as it is and the vetoed head
  is remembered here (``meta`` key ``veto:<item id>``) so the next poll does not re-ask until
  the head moves or a human runs ``rerun``. An escalation creates the round ``queued`` /
  ``held`` with one escalation episode.
* ``post-attention`` (#26): outcomes list :class:`Attention` records, already deduplicated
  (``round_limit`` once per item until a round is created). The hook runner enqueues them.
* Tier (#33): the caller passes the creation tier and reasons (:func:`failed_read_tier` is the
  fail-closed value for a failed ``forgectl files`` read).
* Launch capacity and the daily limit are not creation checks (#22, #25).
* The log: every state change writes a ``round_state`` event, a refusal a ``round_not_created``
  event, into the store's ``events`` table in the same transaction; ``poll`` copies them to
  ``log.jsonl``.

Time: stored stamps never move backwards for one item (``max(clock, latest stamp)``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from .items import Change, ClosedRound, ItemCasLost, ItemRow, Items
from .leases import CasLost, Lease, LeaseHeld, LeaseLost, Leases
from .sanitize import is_safe_char, is_valid_id
from .skiprules import PERMANENT_SKIPS, SkipConfig, author_rule_cleared
from .store import (
    RefNotFound,
    Store,
    StoreCorrupt,
    StoreError,
    StoreInputError,
)
from .tiers import REASON_TIER

__all__ = [
    "ALL_CAUSES",
    "Attention",
    "Created",
    "Exists",
    "IllegalRoundTransition",
    "ItemClosed",
    "NotCreated",
    "NotEligible",
    "NotRerunnable",
    "PreRoundHook",
    "PreRoundRequest",
    "PreRoundResult",
    "ROUND_STATES",
    "RoundActive",
    "RoundBusy",
    "RoundChange",
    "RoundError",
    "RoundLimit",
    "RoundRow",
    "RoundStateUnknown",
    "Rounds",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "allow_all",
    "author_rule_applies",
    "cap_count",
    "failed_read_tier",
    "invariant_violations",
    "with_reread",
]

ROUND_STATES: Final = frozenset(
    {
        "queued", "running", "escalated", "drafted", "stale", "posting", "posted", "failed",
        "rejected", "closed",
    }
)  # fmt: skip
TERMINAL_STATES: Final = frozenset({"posted", "failed", "rejected", "closed"})
QUEUE_REASONS: Final = frozenset(
    {"waiting_slot", "daily_limit", "held", "submit_failed", "retry_wait"}
)
TRIGGERS: Final = frozenset({"first_sight", "new_request", "re_request", "skip_cleared", "rerun"})
STALE_REASONS: Final = frozenset({"stale_head", "retargeted"})
CLOSED_REASONS: Final = frozenset({"pr_closed", "pr_merged", "superseded"})
ESCALATION_KINDS: Final = frozenset({"session", "pre_run"})
_AUTOMATIC_TRIGGERS: Final = frozenset({"first_sight", "new_request", "re_request", "skip_cleared"})

_PR_CAUSES: Final = ("pr_closed", "pr_merged")
_NON_TERMINAL: Final = ("queued", "running", "escalated", "drafted", "stale", "posting")

# (from, to) -> the causes that may drive it. A test parses docs/interface.md (Transitions).
TRANSITIONS: Final[Mapping[tuple[str, str], tuple[str, ...]]] = {
    ("queued", "running"): ("launched", "run_adopted"),
    ("queued", "escalated"): ("pre_run_escalated",),
    ("queued", "failed"): ("launch_failed",),
    ("running", "drafted"): ("draft_stored",),
    ("running", "queued"): ("retry",),
    ("running", "failed"): ("run_failed",),
    ("running", "escalated"): ("run_escalated", "pre_run_escalated"),
    ("escalated", "running"): ("resumed",),
    ("escalated", "queued"): ("resumed_pre_run",),
    ("escalated", "failed"): ("run_ended",),
    ("drafted", "stale"): ("head_moved", "base_moved"),
    ("stale", "drafted"): ("anchor_restored",),
    ("drafted", "posting"): ("post_started",),
    ("stale", "posting"): ("reanchored",),
    ("posting", "posted"): ("post_landed",),
    ("posting", "drafted"): ("post_refused",),
    ("posting", "stale"): ("post_refused_stale",),
    **{(src, "rejected"): ("reject",) for src in _NON_TERMINAL},
    # ``superseded`` is only for a stale round that ``rerun`` replaces (Staleness).
    **{
        (src, "closed"): (_PR_CAUSES if src != "stale" else (*_PR_CAUSES, "superseded"))
        for src in _NON_TERMINAL
    },
}
ALL_CAUSES: Final = frozenset(c for causes in TRANSITIONS.values() for c in causes)

# The columns each target state needs from the caller (a JSON column takes the JSON text).
_NEEDS: Final[Mapping[str, tuple[str, ...]]] = {
    "queued": ("queue_reason",),
    "escalated": ("escalation_kind",),
    "stale": ("stale_reason",),
    "posting": ("post_intent",),
    "posted": ("post_result",),
    "failed": ("failure",),
    "closed": ("closed_reason",),
}
# Columns only this module sets, derived from the transition.
_OWNED: Final = frozenset({"state"})
_MAX_BASE_REF: Final = 256
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_VETO_KEY_PREFIX: Final = "veto:"
_N_MAX: Final = 999_999_999
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"


# --- errors -----------------------------------------------------------------------------------


class RoundError(StoreError):
    """Base of the round writer's refusals."""


class IllegalRoundTransition(RoundError):
    """The transition is not in the interface's table, or its inputs break a precondition.

    A programming or caller error (commands check their own refusals first): nothing changed.
    ``details``: ``from``, ``to``, ``cause`` and ``why``.
    """


class NotEligible(RoundError):
    """An automatic start was asked for an item the trigger does not fit (a caller bug)."""


class RoundStateUnknown(StoreCorrupt):
    """A stored round has a state this code does not know: fail closed."""


class _Refused(RoundError):
    exit_code = 20
    code = "refused"


class RoundBusy(_Refused):
    """Another process holds the item's lease or changed the row (exit 20 ``round_busy``)."""

    reason = "round_busy"


class RoundLimit(_Refused):
    """The PR is at ``max_rounds`` (exit 20 ``round_limit``; ``rerun --force`` or a raised cap)."""

    reason = "round_limit"


class RoundActive(_Refused):
    """The item has a round in progress (exit 20 ``round_active``)."""

    reason = "round_active"


class ItemClosed(_Refused):
    """The item is closed (exit 20 ``item_closed``)."""

    reason = "item_closed"


class NotRerunnable(_Refused):
    """A permanent skip is final (exit 20 ``not_rerunnable``)."""

    reason = "not_rerunnable"


# --- records ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class RoundRow:
    """The columns creation and the state machine read (the full object is built by ``show``)."""

    id: str
    item_id: str
    n: int
    state: str
    queue_reason: str | None
    rev: int
    trigger: str | None
    head_sha: str | None
    base_ref: str | None
    tier: int | None
    tier_reasons: tuple[str, ...]
    run_id: str | None
    job_id: str | None
    attempt: int
    session_launched: bool
    limit_exempt: bool
    escalations: int
    hook_decision_ids: tuple[str, ...]
    closed_reason: str | None
    created_at: str
    updated_at: str

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES


@dataclass(frozen=True)
class RoundChange:
    """One round state change (the ``round_state`` log record's fields)."""

    round_id: str
    item_id: str
    from_state: str
    to_state: str
    cause: str
    rev: int
    item_change: Change | None = None


@dataclass(frozen=True)
class PreRoundRequest:
    """What a ``pre-round`` hook is told (the hook payload's fields; interface: Hooks)."""

    pr: str
    item: str
    n: int
    head_sha: str
    tier: int
    tier_reasons: tuple[str, ...]
    trigger: str
    forced: bool


@dataclass(frozen=True)
class PreRoundResult:
    """The runner's verdict: ``allow``, ``veto`` (also a timeout) or ``escalate`` (exit 13)."""

    verdict: str
    decision_ids: tuple[str, ...] = ()


PreRoundHook = Callable[[PreRoundRequest], PreRoundResult]


def allow_all(_request: PreRoundRequest) -> PreRoundResult:
    """The default seam: no hook configured."""
    return PreRoundResult("allow")


@dataclass(frozen=True)
class Attention:
    """A ``post-attention`` for the hook runner (#26) to enqueue; already deduplicated."""

    reason: str
    object_type: str
    object_id: str
    details: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Created:
    """A round was created. ``held`` is a ``pre-round`` escalation (``queue_reason: held``).

    ``superseded`` is the stale round a ``rerun`` closed (jobs and runs to cancel are in it);
    ``item_change`` is the item's move, when there was one.
    """

    round: RoundRow
    item_change: Change | None = None
    superseded: ClosedRound | None = None
    held: bool = False
    decision_ids: tuple[str, ...] = ()
    attention: tuple[Attention, ...] = ()


@dataclass(frozen=True)
class Exists:
    """The item already has a round in progress: nothing was created (idempotence)."""

    round: RoundRow


@dataclass(frozen=True)
class NotCreated:
    """No round: ``reason`` is ``round_limit``, ``hook_veto`` or ``author_rule``.

    ``logged`` is true when a ``round_not_created`` record was written (automatic starts, once
    per item until a round is created), ``attention`` lists the ``post-attention`` to fire
    (only on that first record), ``item_change`` is the ``hook_veto`` skip of an item with no
    round.
    """

    item_id: str
    reason: str
    logged: bool = False
    attention: tuple[Attention, ...] = ()
    item_change: Change | None = None
    decision_ids: tuple[str, ...] = ()
    rounds: int | None = None
    max_rounds: int | None = None

    def refusal(self) -> RoundError | None:
        """The exit-20 refusal a human ``rerun`` reports for this outcome (``vetoed`` and
        ``escalated`` are exits 11 and 13, built by the command)."""
        if self.reason == "round_limit":
            return RoundLimit(
                "the pull request is at its round cap",
                details={"rounds": self.rounds, "max_rounds": self.max_rounds},
            )
        return None


def author_rule_applies(host: str, listed_author_id: str | None, config: SkipConfig) -> bool:
    """True when the global ``authors`` map says ``start: skip`` for the listing's author (D-23,
    #46), or the map is not empty and the author is unknown (fail closed). The caller passes
    the result as ``author_rule`` to :meth:`Rounds.create` for every item about to get a round
    by an automatic trigger, so a new entry also stops a round that was not yet created."""
    return not author_rule_cleared(host, listed_author_id, config)


def failed_read_tier() -> tuple[int, tuple[str, ...]]:
    """The creation tier of a failed ``forgectl files`` read: tier 3, ``input_missing``."""
    return 3, ("input_missing",)


# --- SQL (every statement is a constant; values only travel as bound parameters) ---------------

_TERMINAL_SQL: Final = "('posted', 'failed', 'rejected', 'closed')"
_COLS: Final = (
    "SELECT id, item_id, n, state, queue_reason, rev, trigger, head_sha, base_ref, tier,"
    " tier_reasons, run_id, job_id, attempt, session_launched, limit_exempt, escalations,"
    " hook_decision_ids, closed_reason, created_at, updated_at FROM rounds"
)
_BY_ID: Final = _COLS + " WHERE id = ?"
_OF_ITEM: Final = _COLS + " WHERE item_id = ? ORDER BY n"
_LATEST: Final = _COLS + " WHERE item_id = ? ORDER BY n DESC LIMIT 1"
_ACTIVE: Final = _COLS + " WHERE item_id = ? AND state NOT IN " + _TERMINAL_SQL + " ORDER BY n"
_MAX_N: Final = "SELECT coalesce(max(n), 0) FROM rounds WHERE item_id = ?"
_CAP_COUNT: Final = (
    "SELECT count(*) FROM rounds r JOIN items i ON i.id = r.item_id WHERE i.pr_id = ?"
    " AND (r.session_launched = 1 OR r.state NOT IN " + _TERMINAL_SQL + ")"
)
_INSERT: Final = (
    "INSERT INTO rounds (id, item_id, n, state, queue_reason, rev, trigger, head_sha, base_ref,"
    " tier, tier_reasons, run_ids, attempt, hook_decision_ids, limit_exempt, escalations,"
    " created_at, updated_at) VALUES (?, ?, ?, 'queued', ?, 0, ?, ?, ?, ?, ?, '[]', 0, ?, ?, ?,"
    " ?, ?)"
)
_LAST_NOTE: Final = (
    "SELECT kind, data FROM events WHERE item_id = ? AND kind IN ('round_not_created',"
    " 'round_state') ORDER BY id DESC LIMIT 1"
)
_META_GET: Final = "SELECT value FROM meta WHERE key = ?"
_META_PUT: Final = (
    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)"
    " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
    " updated_at = max(meta.updated_at, excluded.updated_at)"
)
_META_DEL: Final = "DELETE FROM meta WHERE key = ?"
_ITEM_STAMP: Final = "SELECT max(updated_at) FROM rounds WHERE item_id = ?"
_V_STATE: Final = (
    "SELECT id FROM rounds WHERE state NOT IN ('queued', 'running', 'escalated', 'drafted',"
    " 'stale', 'posting', 'posted', 'failed', 'rejected', 'closed')"
)
_V_ACTIVE: Final = (
    "SELECT item_id FROM rounds WHERE state NOT IN " + _TERMINAL_SQL + " GROUP BY item_id"
    " HAVING count(*) > 1"
)
_V_QUEUE: Final = "SELECT id FROM rounds WHERE (state = 'queued') != (queue_reason IS NOT NULL)"
_V_QUEUE_REASON: Final = (
    "SELECT id FROM rounds WHERE queue_reason IS NOT NULL AND queue_reason NOT IN"
    " ('waiting_slot', 'daily_limit', 'held', 'submit_failed', 'retry_wait')"
)
_V_CLOSED: Final = "SELECT id FROM rounds WHERE (state = 'closed') != (closed_reason IS NOT NULL)"
_V_GAPS: Final = "SELECT item_id FROM rounds GROUP BY item_id HAVING max(n) != count(*)"
_V_TERMINAL_ACTIVE: Final = (
    "SELECT r.id FROM rounds r JOIN items i ON i.id = r.item_id WHERE i.state = 'closed'"
    " AND r.state NOT IN " + _TERMINAL_SQL
)


# --- helpers ----------------------------------------------------------------------------------


def _instant(text: object) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, _TS_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _later(*stamps: str | None) -> str:
    """The latest of the stamps in the one stored format (others are ignored)."""
    best: tuple[datetime, str] | None = None
    for stamp in stamps:
        moment = _instant(stamp)
        if moment is not None and stamp is not None and (best is None or moment > best[0]):
            best = (moment, stamp)
    if best is None:
        raise StoreInputError("no valid timestamp")
    return best[1]


def _json_tuple(raw: object, what: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    try:
        value = json.loads(str(raw))
    except ValueError as error:
        raise StoreCorrupt(f"round {what} is not JSON") from error
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise StoreCorrupt(f"round {what} is not a list of strings")
    return tuple(value)


def _row(values: Sequence[Any]) -> RoundRow:
    state = values[3]
    if state not in ROUND_STATES:
        raise RoundStateUnknown(
            f"round {values[0]} has an unknown state", details={"round": str(values[0])}
        )
    return RoundRow(
        id=values[0],
        item_id=values[1],
        n=values[2],
        state=state,
        queue_reason=values[4],
        rev=values[5],
        trigger=values[6],
        head_sha=values[7],
        base_ref=values[8],
        tier=values[9],
        tier_reasons=_json_tuple(values[10], "tier_reasons"),
        run_id=values[11],
        job_id=values[12],
        attempt=values[13],
        session_launched=bool(values[14]),
        limit_exempt=bool(values[15]),
        escalations=values[16],
        hook_decision_ids=_json_tuple(values[17], "hook_decision_ids"),
        closed_reason=values[18],
        created_at=values[19],
        updated_at=values[20],
    )


def _check_sha(value: object) -> str:
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        raise StoreInputError("head_sha must be a 40-character lowercase hex sha")
    return value


def _check_base_ref(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= _MAX_BASE_REF
        or not all(is_safe_char(c) for c in value)
    ):
        raise StoreInputError("base_ref must be a short printable string")
    return value


def _check_tier(tier: object, reasons: object) -> tuple[int, tuple[str, ...]]:
    if type(tier) is not int or not 0 <= tier <= 3:
        raise StoreInputError("tier must be an integer from 0 to 3")
    if (
        not isinstance(reasons, (tuple, list))
        or not all(isinstance(r, str) and r in REASON_TIER for r in reasons)
        or len(set(reasons)) != len(reasons)
    ):
        raise StoreInputError("tier_reasons must be distinct known tier reason codes")
    return tier, tuple(reasons)


def _check_decision_ids(ids: object) -> tuple[str, ...]:
    if not isinstance(ids, (tuple, list)) or len(ids) > 32:
        raise StoreInputError("decision_ids must be a short list")
    if not all(is_valid_id("decision_id", d) for d in ids):
        raise StoreInputError("a decision id does not match its grammar")
    return tuple(ids)


def with_reread[T](op: Callable[[], T]) -> T:
    """Run ``op`` (which reads what it needs); on a lost lease or compare-and-set run it once
    more, and if it is still blocked raise :class:`RoundBusy` (exit 20 ``round_busy``).

    This is the interface's rule for every command that meets ``lease_held``, ``lease_lost`` or
    ``cas_lost``: re-read once, re-evaluate the preconditions, then report ``round_busy``.
    """
    blocked = (CasLost, LeaseHeld, LeaseLost, ItemCasLost)
    try:
        return op()
    except blocked:
        pass
    try:
        return op()
    except blocked as error:
        details = dict(getattr(error, "details", {}) or {})
        raise RoundBusy("the round is busy", details=details) from error


def cap_count(store: Store, pr_id: str) -> int:
    """Rounds of one PR (across instances) that count toward ``max_rounds``: those with a
    session launched, and every round in progress. A round that ended before any session
    (a ``pre-run`` veto, a missing tool) stops counting."""
    if not isinstance(pr_id, str) or not pr_id:
        raise StoreInputError("pr_id must be a non-empty string")
    return int(store.conn.execute(_CAP_COUNT, (pr_id,)).fetchone()[0])


# --- the writer -------------------------------------------------------------------------------


class Rounds:
    """The round writer over one open :class:`Store`. Cheap; make one per command."""

    def __init__(self, store: Store, leases: Leases, items: Items | None = None) -> None:
        self.store = store
        self.leases = leases
        self.items = items or Items(store)

    # -- reads -----------------------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        return self.store.conn

    def get(self, round_id: str) -> RoundRow:
        if not is_valid_id("round_id", round_id):
            raise StoreInputError("round id is not a valid identifier")
        found = self.conn.execute(_BY_ID, (round_id,)).fetchone()
        if found is None:
            raise RefNotFound(f"no round {round_id}")
        return _row(found)

    def of_item(self, item_id: str) -> list[RoundRow]:
        return [_row(r) for r in self.conn.execute(_OF_ITEM, (self._item_id(item_id),))]

    def latest(self, item_id: str) -> RoundRow | None:
        found = self.conn.execute(_LATEST, (self._item_id(item_id),)).fetchone()
        return None if found is None else _row(found)

    def active(self, item_id: str) -> RoundRow | None:
        """The item's one non-terminal round, or None."""
        found = [_row(r) for r in self.conn.execute(_ACTIVE, (self._item_id(item_id),))]
        if len(found) > 1:
            raise StoreCorrupt(
                f"item {item_id} has {len(found)} rounds in progress", details={"item": item_id}
            )
        return found[0] if found else None

    @staticmethod
    def _item_id(item_id: str) -> str:
        if not is_valid_id("item_id", item_id):
            raise StoreInputError("item id must look like rw-xxxxxxxx")
        return item_id

    def _stamp(self, item: ItemRow) -> str:
        top = self.conn.execute(_ITEM_STAMP, (item.id,)).fetchone()[0]
        return _later(self.store.now(), item.updated_at if _instant(item.updated_at) else None, top)

    # -- events ----------------------------------------------------------------------------

    def _state_event(
        self,
        item_id: str,
        round_id: str,
        from_state: str | None,
        to: str,
        reason: str,
        tier: int | None,
        stamp: str,
    ) -> None:
        data: dict[str, Any] = {"round": round_id, "from": from_state, "to": to, "reason": reason}
        if tier is not None:
            data["tier"] = tier
        self.store.append_event(item_id, "round_state", data, round_id=round_id, ts=stamp)

    def _noted(self, item: ItemRow, reason: str) -> bool:
        """True when the item's newest creation record already says ``reason``: a refusal is
        logged once until a round is created (a ``round_state`` record resets it)."""
        last = self.conn.execute(_LAST_NOTE, (item.id,)).fetchone()
        if last is None or last[0] != "round_not_created":
            return False
        try:
            return bool(json.loads(last[1]).get("reason") == reason)
        except ValueError:
            return False

    def _note_refusal(self, item: ItemRow, reason: str, stamp: str) -> bool:
        """Write the ``round_not_created`` record unless it is a repeat; True when written."""
        if self._noted(item, reason):
            return False
        self.store.append_event(
            item.id,
            "round_not_created",
            {"item": item.id, "pr": item.pr, "reason": reason},
            ts=stamp,
        )
        return True

    # -- transitions -----------------------------------------------------------------------

    def transition(
        self,
        round_id: str,
        to: str,
        cause: str,
        *,
        expect_state: str,
        expect_rev: int,
        updates: Mapping[str, str | int | None] | None = None,
        lease: Lease | None = None,
    ) -> RoundChange:
        """Move one round along the interface's table, or raise without changing anything.

        ``expect_state`` and ``expect_rev`` are what the caller read (a compare-and-set:
        :class:`CasLost`, lease errors as :meth:`Leases.commit_round`); ``updates`` are the
        other columns to set in the same statement. A target state needs its own columns
        (``queued``: ``queue_reason``; ``escalated``: ``escalation_kind``; ``stale``:
        ``stale_reason``; ``posting``: ``post_intent``; ``posted``: ``post_result``; ``failed``:
        ``failure``; ``closed``: ``closed_reason``; ``running -> drafted``: ``draft_id``); every
        other column of the new state is cleared or kept as stated in the code below. Moving to
        ``posted`` moves the item ``open -> posted`` in the same transaction.
        """
        if not is_valid_id("round_id", round_id):
            raise StoreInputError("round id is not a valid identifier")
        if to not in ROUND_STATES or expect_state not in ROUND_STATES:
            raise IllegalRoundTransition(
                f"unknown round state {expect_state!r} or {to!r}",
                details={"from": str(expect_state)[:32], "to": str(to)[:32], "cause": str(cause)},
            )
        if cause not in TRANSITIONS.get((expect_state, to), ()):
            raise IllegalRoundTransition(
                f"round {round_id}: {expect_state} -> {to} by {cause} is not in the table",
                details={"from": expect_state, "to": to, "cause": str(cause)[:64]},
            )
        extra = dict(updates or {})
        with self.store.transaction():
            row = self.get(round_id)  # also rejects an unknown stored state
            merged = self._derive(row, expect_state, to, cause, extra)
            new_rev = self.leases.commit_round(
                round_id,
                expected_rev=expect_rev,
                expected_state=expect_state,
                updates=merged,
                lease=lease,
            )
            item_change = self._couple(row, to)
            stamp = self.get(round_id).updated_at
            tier = merged.get("tier", row.tier)
            self._state_event(
                row.item_id,
                round_id,
                expect_state,
                to,
                cause,
                tier if isinstance(tier, int) else None,
                stamp,
            )
        return RoundChange(round_id, row.item_id, expect_state, to, cause, new_rev, item_change)

    def _derive(
        self, row: RoundRow, expect_state: str, to: str, cause: str, extra: dict[str, Any]
    ) -> dict[str, str | int | None]:
        why = self._refusal_of(row, expect_state, to, extra)
        if why is not None:
            raise IllegalRoundTransition(
                f"round {row.id}: {expect_state} -> {to} by {cause} is refused ({why})",
                details={"from": expect_state, "to": to, "cause": cause, "why": why},
            )
        stamp = self.store.now()
        merged: dict[str, Any] = dict(extra)
        merged["state"] = to
        if to != "queued":
            merged["queue_reason"] = None
        if to == "drafted" and expect_state == "stale":
            merged.update(stale_reason=None, stale_head_sha=None, stale_since=None)
        if to == "stale":
            merged.setdefault("stale_since", stamp)
        if to == "escalated":
            merged.setdefault("escalated_since", stamp)
            merged["escalations"] = row.escalations + 1
        if to == "drafted" and expect_state == "running":
            merged.setdefault("drafted_at", stamp)
        if to == "posted":
            merged.setdefault("posted_at", stamp)
        if to == "closed" and expect_state == "posting":
            merged["post_unconfirmed"] = 1
        return merged

    @staticmethod
    def _refusal_of(
        row: RoundRow, expect_state: str, to: str, extra: Mapping[str, Any]
    ) -> str | None:
        owned = sorted(c for c in extra if c in _OWNED or c in ("rev", "id", "item_id", "n"))
        if owned:
            return f"{owned[0]} is not the caller's to set"
        needed: list[str] = list(_NEEDS.get(to, ()))
        if (expect_state, to) == ("running", "drafted"):
            needed.append("draft_id")
        for column in needed:
            if extra.get(column) is None:
                return f"{column} is required"
        if to != "queued" and extra.get("queue_reason") is not None:
            return "queue_reason belongs to queued"
        checks: Mapping[str, tuple[str, Collection[str]]] = {
            "queue_reason": ("queue_reason", QUEUE_REASONS),
            "stale_reason": ("stale_reason", STALE_REASONS),
            "closed_reason": ("closed_reason", CLOSED_REASONS),
            "escalation_kind": ("escalation_kind", ESCALATION_KINDS),
        }
        for column, (label, allowed) in checks.items():
            value = extra.get(column)
            if value is not None and value not in allowed:
                return f"{label} is not one of its values"
        if (
            to == "closed"
            and extra.get("closed_reason") == "superseded"
            and expect_state != "stale"
        ):
            return "only a stale round is superseded"
        return None

    def _couple(self, row: RoundRow, to: str) -> Change | None:
        """The item side of a round transition, inside the same transaction."""
        if to != "posted":
            return None
        item = self.items.get(row.item_id)
        if item.state != "open":
            raise IllegalRoundTransition(
                f"item {item.id} is {item.state}: a round cannot post under it",
                details={"from": row.state, "to": to, "cause": "item_state"},
            )
        return self.items.mark_posted(item.id, expect_state=item.state, expect_rev=item.rev)

    # -- creation --------------------------------------------------------------------------

    def create(
        self,
        item_id: str,
        trigger: str,
        *,
        expect_item_state: str,
        expect_item_rev: int,
        head_sha: str,
        base_ref: str | None,
        tier: int,
        tier_reasons: Sequence[str],
        max_rounds: int,
        hook: PreRoundHook | None = None,
        forced: bool = False,
        author_rule: bool = False,
    ) -> Created | NotCreated | Exists:
        """Create the item's next round, or say why not (see the module docstring)."""
        self._item_id(item_id)
        if trigger not in TRIGGERS:
            raise StoreInputError("unknown trigger")
        if type(expect_item_rev) is not int or expect_item_rev < 0:
            raise StoreInputError("expect_item_rev must be a non-negative integer")
        if not isinstance(expect_item_state, str):
            raise StoreInputError("expect_item_state must be a string")
        if type(max_rounds) is not int or not 1 <= max_rounds <= 1000:
            raise StoreInputError("max_rounds must be an integer from 1 to 1000")
        if type(forced) is not bool or (forced and trigger != "rerun"):
            raise StoreInputError("forced belongs to a rerun")
        if type(author_rule) is not bool:
            raise StoreInputError("author_rule must be a bool")
        plan = _Plan(
            item_id=item_id,
            trigger=trigger,
            expect_state=expect_item_state,
            expect_rev=expect_item_rev,
            head_sha=_check_sha(head_sha),
            base_ref=_check_base_ref(base_ref),
            tier=_check_tier(tier, tier_reasons),
            max_rounds=max_rounds,
            forced=forced,
            author_rule=author_rule,
            hook=hook or allow_all,
        )

        def attempt() -> Created | NotCreated | Exists:
            return self._create_once(plan)

        return with_reread(attempt)

    def _create_once(self, plan: _Plan) -> Created | NotCreated | Exists:
        lease = self.leases.acquire(f"create:{plan.item_id}")
        try:
            with self.store.transaction():
                first = self._decide(plan)
                if isinstance(first, (NotCreated, Exists)):
                    return self._finish_refusal(plan, first)
            result = plan.hook(first.request)
            verdict = self._check_verdict(result)
            self.leases.ensure_held(lease)
            return self._commit(plan, first.request.n, verdict)
        finally:
            self.leases.release(lease)

    @staticmethod
    def _check_verdict(result: object) -> PreRoundResult:
        if not isinstance(result, PreRoundResult) or result.verdict not in (
            "allow",
            "veto",
            "escalate",
        ):
            raise StoreInputError("a pre-round hook must return an allow, veto or escalate result")
        return PreRoundResult(result.verdict, _check_decision_ids(result.decision_ids))

    def _decide(self, plan: _Plan) -> _Go | NotCreated | Exists:
        """Evaluate every check that needs no hook (reads only; repeated under the lock)."""
        item = self.items.get(plan.item_id)
        active = self.active(item.id)
        automatic = plan.trigger in _AUTOMATIC_TRIGGERS
        if item.state != plan.expect_state or item.rev != plan.expect_rev:
            if active is not None:
                return self._existing(active, automatic)
            raise ItemCasLost(
                f"item {item.id} changed since it was read",
                details={"item": item.id, "state": item.state, "rev": item.rev},
            )
        if item.state == "closed":
            if automatic:
                raise NotEligible(f"item {item.id} is closed")
            raise ItemClosed(f"item {item.id} is closed", details={"item": item.id})
        superseded: RoundRow | None = None
        if active is not None:
            if automatic:
                return Exists(active)
            if active.state != "stale":
                raise RoundActive(
                    f"item {item.id} has a round in progress",
                    details={"round": active.id, "state": active.state},
                )
            superseded = active
        latest = self.latest(item.id)
        self._check_eligible(item, latest, plan.trigger)
        stamp = self._stamp(item)
        if plan.author_rule and automatic:
            return self._not_created(item, "author_rule", stamp)
        count = cap_count(self.store, item.pr_id)
        if not plan.forced and count >= plan.max_rounds:
            return self._not_created(item, "round_limit", stamp, count, plan.max_rounds)
        if automatic and latest is not None and self._vetoed(item) == plan.head_sha:
            return self._not_created(item, "hook_veto", stamp)
        n = int(self.conn.execute(_MAX_N, (item.id,)).fetchone()[0]) + 1
        if n > _N_MAX:
            raise StoreCorrupt(f"item {item.id} has no round numbers left")
        request = PreRoundRequest(
            pr=item.pr,
            item=item.id,
            n=n,
            head_sha=plan.head_sha,
            tier=plan.tier[0],
            tier_reasons=plan.tier[1],
            trigger=plan.trigger,
            forced=plan.forced,
        )
        return _Go(request, item, latest, superseded)

    @staticmethod
    def _existing(active: RoundRow, automatic: bool) -> Exists:
        if not automatic:
            raise RoundActive(
                f"item {active.item_id} has a round in progress",
                details={"round": active.id, "state": active.state},
            )
        return Exists(active)

    @staticmethod
    def _check_eligible(item: ItemRow, latest: RoundRow | None, trigger: str) -> None:
        if trigger in ("first_sight", "new_request", "skip_cleared"):
            ok = item.state == "open" and latest is None
        elif trigger == "re_request":
            ok = item.state == "posted" and latest is not None and latest.state == "posted"
        else:
            if item.state == "skipped" and item.skip_reason in PERMANENT_SKIPS:
                raise NotRerunnable(
                    f"item {item.id} is skipped for good", details={"item": item.id}
                )
            ok = item.state in ("open", "posted", "skipped", "rejected")
        if not ok:
            raise NotEligible(
                f"item {item.id} ({item.state}) cannot start a round by {trigger}",
                details={"item": item.id, "state": item.state, "trigger": trigger},
            )

    def _vetoed(self, item: ItemRow) -> str | None:
        found = self.conn.execute(_META_GET, (_VETO_KEY_PREFIX + item.id,)).fetchone()
        return None if found is None else str(found[0])

    def _not_created(
        self,
        item: ItemRow,
        reason: str,
        stamp: str,
        count: int | None = None,
        max_rounds: int | None = None,
    ) -> NotCreated:
        return NotCreated(item.id, reason, rounds=count, max_rounds=max_rounds)

    def _commit(
        self, plan: _Plan, n: int, verdict: PreRoundResult
    ) -> Created | NotCreated | Exists:
        with self.store.transaction():
            again = self._decide(plan)
            if isinstance(again, (NotCreated, Exists)):
                return self._finish_refusal(plan, again)
            if again.request.n != n:
                raise RoundBusy(
                    "the item's rounds changed while the hook ran", details={"item": plan.item_id}
                )
            item, latest = again.item, again.latest
            stamp = self._stamp(item)
            if verdict.verdict == "veto":
                return self._veto(plan, item, latest, stamp, verdict.decision_ids)
            held = verdict.verdict == "escalate"
            superseded = self._supersede(again.superseded, stamp)
            created = self._insert(plan, item, n, held, stamp, verdict.decision_ids)
            change = self._move_item(plan, item)
            self._state_event(
                item.id, created.id, None, "queued", plan.trigger, created.tier, stamp
            )
            if latest is not None or plan.trigger == "rerun":
                self._forget_veto(item)
            attention = (
                (
                    Attention(
                        "escalated",
                        "round",
                        created.id,
                        {"kind": "pre_round"},
                    ),
                )
                if held
                else ()
            )
            return Created(
                self.get(created.id),
                change,
                superseded,
                held,
                verdict.decision_ids,
                attention,
            )

    def _finish_refusal(self, plan: _Plan, outcome: NotCreated | Exists) -> NotCreated | Exists:
        """A refusal found under the write lock: log it (automatic starts, once)."""
        if not isinstance(outcome, NotCreated):
            return outcome
        item = self.items.get(plan.item_id)
        return self._record(plan, item, outcome)

    def _record(self, plan: _Plan, item: ItemRow, outcome: NotCreated) -> NotCreated:
        if plan.trigger == "rerun":
            return outcome
        written = self._note_refusal(item, outcome.reason, self._stamp(item))
        attention: tuple[Attention, ...] = ()
        if written and outcome.reason == "round_limit":
            attention = (Attention("round_limit", "item", item.id, {}),)
        return NotCreated(
            outcome.item_id,
            outcome.reason,
            logged=written,
            attention=attention,
            item_change=outcome.item_change,
            decision_ids=outcome.decision_ids,
            rounds=outcome.rounds,
            max_rounds=outcome.max_rounds,
        )

    def _veto(
        self,
        plan: _Plan,
        item: ItemRow,
        latest: RoundRow | None,
        stamp: str,
        decision_ids: tuple[str, ...],
    ) -> NotCreated:
        change: Change | None = None
        if latest is None and item.state == "open":
            change = self.items.transition(
                item.id,
                "skipped",
                "skip_rule",
                expect_state=item.state,
                expect_rev=item.rev,
                reason="hook_veto",
                vetoed_head=plan.head_sha,
            )
            self.items.record_hook_decisions(item.id, decision_ids)
        elif plan.trigger != "rerun":
            self.conn.execute(_META_PUT, (_VETO_KEY_PREFIX + item.id, plan.head_sha, stamp))
        written = False
        if plan.trigger != "rerun":
            written = self._note_refusal(item, "hook_veto", stamp)
        return NotCreated(
            item.id,
            "hook_veto",
            logged=written,
            item_change=change,
            decision_ids=decision_ids,
        )

    def _forget_veto(self, item: ItemRow) -> None:
        self.conn.execute(_META_DEL, (_VETO_KEY_PREFIX + item.id,))

    def _supersede(self, old: RoundRow | None, stamp: str) -> ClosedRound | None:
        if old is None:
            return None
        self.transition(
            old.id,
            "closed",
            "superseded",
            expect_state=old.state,
            expect_rev=old.rev,
            updates={"closed_reason": "superseded"},
        )
        return ClosedRound(old.id, old.state, old.job_id, old.run_id)

    def _insert(
        self,
        plan: _Plan,
        item: ItemRow,
        n: int,
        held: bool,
        stamp: str,
        decision_ids: tuple[str, ...],
    ) -> RoundRow:
        round_id = f"{item.id}#{n}"
        params = (
            round_id,
            item.id,
            n,
            "held" if held else "waiting_slot",
            plan.trigger,
            plan.head_sha,
            plan.base_ref,
            plan.tier[0],
            json.dumps(list(plan.tier[1])),
            json.dumps(list(decision_ids)) if decision_ids else None,
            1 if plan.forced else 0,
            1 if held else 0,
            stamp,
            stamp,
        )
        try:
            self.conn.execute(_INSERT, params)
        except sqlite3.IntegrityError as error:
            raise RoundBusy(
                "another round started for the item", details={"item": item.id}
            ) from error
        return self.get(round_id)

    def _move_item(self, plan: _Plan, item: ItemRow) -> Change | None:
        if plan.trigger in ("first_sight", "new_request", "skip_cleared"):
            return None
        if item.state == "open":
            return None
        cause = "re_request" if plan.trigger == "re_request" else "rerun"
        return self.items.transition(
            item.id, "open", cause, expect_state=item.state, expect_rev=item.rev
        )


@dataclass(frozen=True)
class _Plan:
    item_id: str
    trigger: str
    expect_state: str
    expect_rev: int
    head_sha: str
    base_ref: str | None
    tier: tuple[int, tuple[str, ...]]
    max_rounds: int
    forced: bool
    author_rule: bool
    hook: PreRoundHook


@dataclass(frozen=True)
class _Go:
    request: PreRoundRequest
    item: ItemRow
    latest: RoundRow | None
    superseded: RoundRow | None


# --- invariants -------------------------------------------------------------------------------


def invariant_violations(store: Store) -> list[str]:
    """Every stored round that contradicts the state machine (empty when the store is sound)."""
    c = store.conn
    out: list[str] = []
    for label, cursor in (
        ("unknown round state", c.execute(_V_STATE)),
        ("item with more than one round in progress", c.execute(_V_ACTIVE)),
        ("queue_reason set outside queued, or missing on queued", c.execute(_V_QUEUE)),
        ("unknown queue_reason", c.execute(_V_QUEUE_REASON)),
        ("closed_reason set outside closed, or missing on closed", c.execute(_V_CLOSED)),
        ("round numbers have a gap", c.execute(_V_GAPS)),
        ("closed item with a round in progress", c.execute(_V_TERMINAL_ACTIVE)),
    ):
        out.extend(f"{label}: {row[0]}" for row in cursor)
    return out
