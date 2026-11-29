"""Snapshot selection, the per-host budget and the cycle deadline (interface: Snapshot selection).

Two halves. :func:`select` (and :func:`plan_host`) is pure: from a host's listed candidates, the
stored view of each pull request and the clock value ``now`` it decides which candidates are due,
in which order, and which fit ``poll.max_snapshots``. Every candidate lands in exactly one
bucket: ``selected``, ``deferred`` (due, beyond the budget), ``not_due`` (nothing to learn yet) or
``permanent`` (a permanent skip, never read again). Nothing is dropped and nothing is inferred
from being unselected: the caller never withdraws, closes or skips an item because it was not
snapshotted, and an absence from a listing (``complete: false`` or a ``--repo`` filter) is only
that (``HostListing``).

:func:`take` then makes the calls through the gateway: one candidate per host in turn (so a cut by
the deadline, a rate limit or a failing host is shared fairly), the deadline checked before every
call (the call in flight finishes), a host paused for the rest of the cycle after a rate limit,
two timeouts or three failures in a row. A snapshot that fails fails that pull request only. What
the call did not reach is returned as ``unattempted`` and counted as deferred.

It reads and writes no state. The stored view (:class:`KnownPr`, :class:`KnownItem`) is built by
the caller from the store (todo(#15)); skip rules read the returned snapshots (todo(#14)); the
poll report and the cycle record are todo(#16).
"""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from . import discover
from .discover import Candidate, CycleHealth, HostFailure, HostListing, Snapshot

ITEM_STATES: Final = frozenset({"open", "skipped", "posted", "rejected", "closed"})
SKIP_REASONS: Final = frozenset(
    {"draft", "bot_author", "bot_unknown", "own_pr", "author_external", "already_reviewed",
     "hook_veto"}
)  # fmt: skip
PERMANENT_SKIPS: Final = frozenset({"bot_author", "bot_unknown", "own_pr"})
FAILURES_TO_PAUSE: Final = 3  # consecutive failed snapshots that pause a host for the cycle

_RANK: Final = {"new": 0, "changed": 1, "recheck": 2}


@dataclass(frozen=True)
class KnownItem:
    """What selection needs to know about one stored item of a pull request."""

    state: str
    skip_reason: str | None = None
    has_open_round: bool = False  # a non-terminal round exists
    posted_since_snapshot: bool = False  # a round reached ``posted`` after the last snapshot
    # A rule the listing cannot show changed (a new trusted author, ``start.external_authors:
    # review``): one snapshot at the next poll. Never overrides a permanent skip.
    needs_snapshot: bool = False
    last_snapshot_at: float | None = None  # seconds on the ``now`` clock; None: never

    def __post_init__(self) -> None:
        if self.state not in ITEM_STATES:
            raise ValueError(f"unknown item state {self.state!r}")
        if (self.state == "skipped") != (self.skip_reason is not None):
            raise ValueError("skip_reason is set exactly when the state is skipped")
        if self.skip_reason is not None and self.skip_reason not in SKIP_REASONS:
            raise ValueError(f"unknown skip reason {self.skip_reason!r}")


@dataclass(frozen=True)
class KnownPr:
    """The listing values stored once per ``pr_id`` and the items of that pull request."""

    items: tuple[KnownItem, ...] = ()
    listed_head: str | None = None
    listed_draft: bool | None = None
    listed_updated_at: str | None = None


@dataclass(frozen=True)
class Pick:
    candidate: Candidate
    klass: str  # new, changed, recheck (due) or not_due, permanent (not)


@dataclass(frozen=True)
class Selection:
    host: str
    budget: int
    selected: tuple[Pick, ...]
    deferred: tuple[Pick, ...]
    not_due: tuple[Pick, ...]
    permanent: tuple[Pick, ...]
    complete: bool = True  # the listing was complete; false: nothing is inferred from absences
    repo_filter: str | None = None  # ``poll --repo``: an unlisted item is filtered, not withdrawn


# --- selection --------------------------------------------------------------------------------


def _epoch(text: str) -> float:
    try:
        parsed = datetime.fromisoformat(text.replace("t", "T").replace("z", "Z"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _recheck_due(item: KnownItem, cand: Candidate, now: float, interval: float) -> float | None:
    """The item's last snapshot time (``-inf`` when never) if it is in the recheck class and
    due, else None."""
    if item.has_open_round and item.state in {"open", "posted"}:
        return None
    if item.state == "skipped":
        if item.skip_reason == "draft":
            if cand.draft:
                return None
        elif item.skip_reason not in {"already_reviewed", "hook_veto"}:
            return None  # author_external is never rechecked by age
    elif item.state not in {"open", "posted"}:
        return None
    last = item.last_snapshot_at
    if last is None:
        return -math.inf
    if last > now or now - last > interval:
        return last  # a last snapshot in the future (a clock that moved) is due, not forever new
    return None


def _classify(
    cand: Candidate, known: KnownPr | None, now: float, interval: float
) -> tuple[str, float]:
    """``(class, recheck key)``: new, changed, recheck, not_due or permanent."""
    if known is None or not known.items:
        return "new", 0.0
    live = [
        i for i in known.items if not (i.state == "skipped" and i.skip_reason in PERMANENT_SKIPS)
    ]
    if not live:
        return "permanent", 0.0
    if (
        known.listed_head != cand.head_sha
        or known.listed_draft != cand.draft
        or known.listed_updated_at != cand.updated_at
        or any(i.state == "closed" or i.posted_since_snapshot or i.needs_snapshot for i in live)
    ):
        return "changed", 0.0
    keys = [k for i in live if (k := _recheck_due(i, cand, now, interval)) is not None]
    if keys:
        return "recheck", min(keys)
    return "not_due", 0.0


def select(
    host: str,
    candidates: Sequence[Candidate],
    known: Mapping[str, KnownPr],
    *,
    budget: int,
    recheck_interval: float,
    now: float,
    complete: bool = True,
    repo_filter: str | None = None,
) -> Selection:
    """Choose which of ``host``'s candidates to snapshot this cycle (see the module doc).

    ``known`` maps ``pr_id`` to the stored view; ``budget`` is ``poll.max_snapshots`` and
    ``recheck_interval`` ``poll.recheck_interval`` in seconds; ``now`` is on the clock of the
    items' ``last_snapshot_at``. The result depends on nothing but the arguments' values, not on
    their order.
    """
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise ValueError(f"budget must be a non-negative integer, not {budget!r}")
    if not math.isfinite(now) or not math.isfinite(recheck_interval) or recheck_interval < 0:
        raise ValueError("now and recheck_interval must be finite, the interval not negative")
    seen_pr: set[str] = set()
    seen_id: set[str] = set()
    for c in candidates:
        if c.repo.split("/", 1)[0] != host:
            raise ValueError(f"candidate {c.pr} is not on host {host}")
        folded = c.pr.translate(discover._LOWER)
        if folded in seen_pr or c.pr_id in seen_id:
            raise ValueError(f"duplicate candidate {c.pr}")
        seen_pr.add(folded)
        seen_id.add(c.pr_id)
    buckets: dict[str, list[tuple[tuple[float, float, str], Candidate]]] = {
        k: [] for k in ("new", "changed", "recheck", "not_due", "permanent")
    }
    for c in candidates:
        klass, last = _classify(c, known.get(c.pr_id), now, recheck_interval)
        # Newest update first, then the pull request reference (code point order, no locale).
        key = (
            (last, -_epoch(c.updated_at), c.pr)
            if klass == "recheck"
            else (0.0, -_epoch(c.updated_at), c.pr)
        )
        buckets[klass].append((key, c))
    ordered = {
        k: tuple(Pick(c, k) for _, c in sorted(v, key=lambda t: t[0])) for k, v in buckets.items()
    }
    due = ordered["new"] + ordered["changed"] + ordered["recheck"]
    return Selection(
        host=host,
        budget=budget,
        selected=due[:budget],
        deferred=due[budget:],
        not_due=ordered["not_due"],
        permanent=ordered["permanent"],
        complete=complete,
        repo_filter=repo_filter,
    )


def plan_host(
    listing: HostListing,
    known: Mapping[str, KnownPr],
    *,
    budget: int,
    recheck_interval: float,
    now: float,
) -> Selection:
    """:func:`select` for a host listing, carrying its ``complete`` flag and ``--repo`` filter."""
    return select(
        listing.host,
        listing.candidates,
        known,
        budget=budget,
        recheck_interval=recheck_interval,
        now=now,
        complete=listing.complete,
        repo_filter=listing.repo_filter,
    )


# --- taking the snapshots ---------------------------------------------------------------------


@dataclass(frozen=True)
class Taken:
    pick: Pick
    snapshot: Snapshot

    @property
    def head_moved(self) -> bool:
        """The snapshot saw another head than the listing did: it is newer than the listing."""
        return self.snapshot.head_sha != self.pick.candidate.head_sha

    @property
    def current(self) -> bool:
        """An open pull request at the listed head. A snapshot at another head, or of a closed
        or merged one, is never treated as the listing's current state."""
        return self.snapshot.state == "open" and not self.head_moved


@dataclass(frozen=True)
class Failed:
    pick: Pick
    code: str
    message: str
    retry_after: float | None = None


@dataclass(frozen=True)
class Unattempted:
    pick: Pick
    reason: str  # deadline, host_paused or cancelled


@dataclass(frozen=True)
class HostSnapshots:
    selection: Selection
    taken: tuple[Taken, ...] = ()
    failed: tuple[Failed, ...] = ()
    unattempted: tuple[Unattempted, ...] = ()
    retry_after: float | None = None  # the host's rate limit, when it paused for one

    @property
    def host(self) -> str:
        return self.selection.host

    @property
    def snapshots(self) -> int:
        return len(self.taken)

    @property
    def snapshots_deferred(self) -> int:
        """Due candidates not snapshotted that wait for the next cycle: beyond the budget, or not
        reached (deadline, paused host, cancellation). A failed one is in ``failed``."""
        return len(self.selection.deferred) + len(self.unattempted)

    def outcomes(self) -> dict[str, str]:
        """Every candidate's ``pr`` and what became of it: taken, failed, deferred, not_due or
        permanent. Exactly one entry per candidate."""
        out: dict[str, str] = {}
        for label, picks in (
            ("taken", [t.pick for t in self.taken]),
            ("failed", [f.pick for f in self.failed]),
            ("deferred", [u.pick for u in self.unattempted]),
            ("deferred", list(self.selection.deferred)),
            ("not_due", list(self.selection.not_due)),
            ("permanent", list(self.selection.permanent)),
        ):
            for p in picks:
                if p.candidate.pr in out:
                    raise AssertionError(f"{p.candidate.pr} accounted for twice")
                out[p.candidate.pr] = label
        return out


@dataclass(frozen=True)
class CycleSnapshots:
    hosts: tuple[HostSnapshots, ...]
    deadline_hit: bool = False  # the deadline left due candidates unsnapshotted
    cancelled: bool = False  # the cancel event stopped the cycle; write nothing more


@dataclass
class _Host:
    selection: Selection
    queue: deque[Pick] = field(default_factory=deque)
    taken: list[Taken] = field(default_factory=list)
    failed: list[Failed] = field(default_factory=list)
    unattempted: list[Unattempted] = field(default_factory=list)
    streak: int = 0
    paused: bool = False

    def flush(self, reason: str) -> None:
        while self.queue:
            self.unattempted.append(Unattempted(self.queue.popleft(), reason))


def take(
    cmd: Sequence[str],
    selections: Sequence[Selection],
    *,
    health: CycleHealth,
    cancel: threading.Event | None = None,
) -> CycleSnapshots:
    """Take the selected snapshots of every host, one host after the other in turn.

    The cancel event and the deadline are checked before each call; once either has fired no new
    call starts and everything left is ``unattempted``. The deadline stays hit even if the clock
    later reads earlier. ``tool_missing`` raises (nothing can run).
    """
    order = [s.host for s in selections]
    if len(set(order)) != len(order):
        raise ValueError("two selections for one host")
    hosts = {s.host: _Host(s, deque(s.selected)) for s in selections}
    stop: str | None = None
    while stop is None and any(h.queue for h in hosts.values()):
        for name in order:
            st = hosts[name]
            if not st.queue:
                continue
            if cancel is not None and cancel.is_set():
                stop = "cancelled"
                break
            if health.expired():
                stop = "deadline"
                break
            if st.paused or health.skipped(name):
                st.flush("host_paused")
                continue
            pick = st.queue.popleft()
            got = discover.fetch_snapshot(cmd, pick.candidate, health=health, cancel=cancel)
            if isinstance(got, Snapshot):
                st.taken.append(Taken(pick, got))
                st.streak = 0

                continue
            if got.cancelled:
                st.unattempted.append(Unattempted(pick, "cancelled"))
                stop = "cancelled"
                break
            st.failed.append(Failed(pick, got.code, got.message, got.retry_after))
            st.streak += 1
            if st.streak >= FAILURES_TO_PAUSE:
                st.paused = True
    if stop is not None:
        for st in hosts.values():
            st.flush(stop)
    return CycleSnapshots(
        hosts=tuple(
            HostSnapshots(
                s.selection,
                tuple(s.taken),
                tuple(s.failed),
                tuple(s.unattempted),
                health.blocked_retry_after(s.selection.host),
            )
            for s in (hosts[n] for n in order)
        ),
        deadline_hit=stop == "deadline",
        cancelled=stop == "cancelled",
    )


__all__ = [
    "CycleSnapshots", "Failed", "HostSnapshots", "KnownItem", "KnownPr", "Pick",
    "Selection", "Taken", "Unattempted", "plan_host", "select", "take",
]  # fmt: skip
