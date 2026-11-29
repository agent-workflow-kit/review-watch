"""The start step of the poll cycle: create the rounds this cycle's listing asks for (issue #28).

Interface, Detection and the poll cycle, step 11, first half: a round is created for each ``open``
item with no round and for each re-request (and cleared skip) that this cycle's listing returned.
A withdrawn request (an ``open`` item the listing did not return) never starts a review. Launching
the queued rounds is :class:`~review_watch.launch.Launcher`'s, called by the cycle after this.

What one creation does, in order (every step fails closed):

1. the facts: this cycle's snapshot of the pull request when it is current (an open PR at the
   listed head); otherwise one fresh ``forgectl snapshot`` that goes through the same item
   recording as any snapshot (so a draft or a changed author is still a skip). A snapshot that is
   not current starts nothing this cycle (the next listing shows the new head);
2. one ``forgectl files`` read for the creation tier. A failed read, a head that differs from the
   snapshot's, or an unusable reply is the fail-closed tier 3 with ``input_missing``;
3. :meth:`Rounds.create` with the author rule, the item's state and ``rev`` as read (a stale
   expectation is ``round_busy``: the next cycle re-reads), the ``pre-round`` hook as ``hook=``;
4. the attentions of the outcome are enqueued by :func:`~review_watch.hooks.enqueue_outcome` in
   the call that sees the outcome (a crash in between is closed by ``reconcile_attention``).

One item's trouble never stops the others; the cycle's deadline and cancel event are checked
before each item, and the poll lease is checked (``guard``) before each group of writes.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import discover, hooks
from .config import LoadedConfig
from .discover import Candidate, CycleHealth, HostFailure, HostListing, Identity, Snapshot
from .errors import CliError
from .items import ItemRow, Items
from .leases import Leases
from .rounds import (
    Created,
    Exists,
    NotCreated,
    RoundBusy,
    RoundError,
    Rounds,
    author_rule_applies,
    failed_read_tier,
)
from .sanitize import LowerContractMismatch
from .skiprules import SkipConfig
from .snapshots import Pick, Taken
from .store import Store, StoreError, StoreInputError
from .tiers import MISSING, TierConfig, TierFacts, compute_tier

_REFUSED_SINCE = (
    "SELECT 1 FROM events WHERE item_id = ? AND kind = 'round_not_created' AND id >"
    " coalesce((SELECT max(id) FROM events WHERE item_id = ? AND kind = 'round_state'), 0) LIMIT 1"
)
ErrorSink = Callable[[str | None, str | None, str, str], None]


@dataclass
class StartReport:
    """What the start step did, for the cycle's counters and the tests."""

    created: int = 0
    held: int = 0
    exists: int = 0
    refused: Counter[str] = field(default_factory=Counter)  # NotCreated reasons
    deferred: Counter[str] = field(default_factory=Counter)  # why an item was left for later
    deadline_hit: bool = False
    attention: list[str] = field(default_factory=list)  # outbox event ids enqueued here


@dataclass(frozen=True)
class Want:
    """One item the step should try to start, and by which trigger."""

    item_id: str
    trigger: str


def _hint_wants(outcomes: Sequence[tuple[Identity, Any]]) -> dict[str, str]:
    """The triggers this cycle's snapshots hinted at (``re_request``, ``skip_cleared``)."""
    out: dict[str, str] = {}
    for _who, outcome in outcomes:
        for result in outcome.results:
            if result.item_id is None:
                continue
            if result.re_request:
                out[result.item_id] = "re_request"
            elif result.skip_cleared:
                out[result.item_id] = "skip_cleared"
    return out


def collect_wants(
    items: Items, listings: Sequence[HostListing], outcomes: Sequence[tuple[Identity, Any]]
) -> list[Want]:
    """Items to start, oldest first: the ``open`` items with no round of the listed pull requests
    (``first_sight`` for the first item of a pull request and reviewer, ``new_request`` for a
    later one) and the hinted re-requests. Nothing an unlisted item could add."""
    triggers: dict[str, str] = {}
    rows: dict[str, ItemRow] = {}
    for listing in listings:
        pr_ids = [c.pr_id for c in listing.candidates]
        for row in items.open_without_round(listing.identity, pr_ids):
            # Strictly older by (created_at, id): two items of one snapshot share ``created_at``,
            # and exactly one of them (the smaller id) is the first sight.
            older = [
                o
                for o in items.of_pr(row.pr_id)
                if o.reviewer == row.reviewer and (o.created_at, o.id) < (row.created_at, row.id)
            ]
            triggers[row.id] = "new_request" if older else "first_sight"
            rows[row.id] = row
    for item_id, trigger in _hint_wants(outcomes).items():
        try:
            rows[item_id] = items.get(item_id)
        except StoreError:
            continue
        triggers[item_id] = trigger
    ordered = sorted(rows.values(), key=lambda r: (r.created_at, r.id))
    return [Want(r.id, triggers[r.id]) for r in ordered]


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _get(doc: Mapping[str, Any], *path: str) -> object:
    node: object = doc
    for key in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    return node


def tier_facts(snapshot: Snapshot, files: discover.FilesRead | None) -> TierFacts:
    """The creation tier's facts: the snapshot's document and the ``files`` read. A part that is
    incomplete or unusable stays at its fail-closed default (the tier is then 3)."""
    doc = snapshot.doc
    ci_ok = snapshot.complete or "ci" not in snapshot.incomplete
    blockers = doc.get("blocked_by")
    codes: list[Any] | None = (
        [b.get("code") for b in blockers if isinstance(b, Mapping)]
        if isinstance(blockers, list)
        else None
    )
    ci_state = _get(doc, "ci", "state")
    base_default = _get(doc, "base", "is_default")
    fork = _get(doc, "head", "is_fork")
    login = _get(doc, "author", "login")
    return TierFacts(
        additions=doc.get("additions") if _is_count(doc.get("additions")) else None,
        deletions=doc.get("deletions") if _is_count(doc.get("deletions")) else None,
        changed_files=files.changed_files if files is not None else None,
        files=files.files if files is not None else None,
        files_complete=files.files_complete if files is not None else None,
        author_association=doc["author_association"] if "author_association" in doc else MISSING,
        author_login=login if isinstance(login, str) else None,
        ci_state=ci_state if ci_ok and isinstance(ci_state, str) else None,
        ci_blocked_by=codes if ci_ok else None,
        base_is_default=base_default if isinstance(base_default, bool) else None,
        head_is_fork=fork if isinstance(fork, bool) else None,
        model_risk=None,
    )


def creation_tier(
    snapshot: Snapshot, files: discover.FilesRead | None, config: TierConfig
) -> tuple[int, tuple[str, ...]]:
    """The tier and its reasons; a missing or mismatched ``files`` read is tier 3."""
    if files is None or files.head_sha != snapshot.head_sha:
        return failed_read_tier()
    result = compute_tier(tier_facts(snapshot, files), config)
    return result.tier, tuple(result.reasons)


@dataclass
class Starter:
    """Everything the step needs; build one per cycle."""

    store: Store
    leases: Leases
    rounds: Rounds
    items: Items
    loaded: LoadedConfig
    skipcfg: SkipConfig
    scope: discover.Scope
    cmd: Sequence[str]
    health: CycleHealth
    cancel: threading.Event
    guard: Callable[[], None]
    on_error: ErrorSink
    hook_set: hooks.HookSet
    recorder: hooks.HookRecorder
    taken: Mapping[str, Taken] = field(default_factory=dict)  # this cycle's, by pr_id
    candidates: Mapping[str, tuple[Candidate, Identity]] = field(default_factory=dict)
    # pull requests whose snapshot of this cycle could not be applied (a malformed document): no
    # round is started from them this cycle
    unapplied: Collection[str] = frozenset()
    # an item whose start was refused is read afresh at most once per interval (``recheck_interval``
    # seconds, the poll's own pacing); 0 reads it every cycle
    recheck_interval: float = 0.0
    epoch: Callable[[], float] = time.time

    def run(self, wants: Sequence[Want]) -> StartReport:
        report = StartReport()
        for want in wants:
            if self.cancel.is_set():
                self.guard()  # a lost lease raises; a plain cancel ends the step
                return report
            if self.health.expired():
                report.deadline_hit = True
                return report
            self.guard()
            try:
                self._start(want, report)
            except RoundBusy:
                report.deferred["busy"] += 1  # the next cycle re-reads, silently
            except (RoundError, StoreError):
                report.deferred["store_error"] += 1
                self.on_error(None, None, "store_error", "the store failed on a round start")
            except CliError as error:
                # A tool that vanished mid-cycle (``tool_missing``): the same call would fail for
                # every later item, so the rest wait for the next cycle; the later steps still run.
                report.deferred["tool_error"] += 1
                self.on_error(None, None, error.code, error.message)
                return report
        return report

    # -- one item --------------------------------------------------------------------------

    def _start(self, want: Want, report: StartReport) -> None:
        item = self.items.get(want.item_id)
        found = self.candidates.get(item.pr_id)
        if found is None:
            report.deferred["not_listed"] += 1
            return
        cand, who = found
        host = item.pr.partition("/")[0]
        if self.health.skipped(host):
            report.deferred["host_paused"] += 1
            return
        if item.pr_id in self.unapplied:
            report.deferred["snapshot_failed"] += 1  # already reported by the recording step
            return
        snapshot = self._snapshot(item, cand, who, report)
        if snapshot is None:
            return
        item = self.items.get(want.item_id)  # a fresh snapshot may have moved the item
        if not self._still_wanted(item, want.trigger):
            report.deferred["not_wanted"] += 1
            return
        files = self._files(item)
        repo = self.loaded.for_repo(item.repo)
        tier, reasons = creation_tier(
            snapshot,
            files,
            TierConfig.from_settings(repo, self.loaded.settings.tiers.trusted_authors),
        )
        base = _get(snapshot.doc, "base", "ref")
        runner = hooks.PreRoundRunner(
            self.hook_set, repo=item.repo, recorder=self.recorder, cancel=self.cancel
        )
        self.guard()
        try:
            outcome = self.rounds.create(
                item.id,
                want.trigger,
                expect_item_state=item.state,
                expect_item_rev=item.rev,
                head_sha=snapshot.head_sha,
                base_ref=base if isinstance(base, str) else None,
                tier=tier,
                tier_reasons=reasons,
                max_rounds=repo.max_rounds,
                hook=runner,
                author_rule=author_rule_applies(host_of(item), cand.author_id, self.skipcfg),
            )
        except StoreInputError:
            self.on_error(host_of(item), item.pr, "store_error", "a round start was refused")
            report.deferred["input"] += 1
            return
        self._record(outcome, report)

    def _still_wanted(self, item: ItemRow, trigger: str) -> bool:
        if trigger == "re_request":
            return item.state == "posted"
        return item.state == "open"

    def _record(self, outcome: Created | NotCreated | Exists, report: StartReport) -> None:
        if isinstance(outcome, Exists):
            report.exists += 1
            return
        report.attention += hooks.enqueue_outcome(self.store, outcome)
        if isinstance(outcome, Created):
            report.created += 1
            report.held += 1 if outcome.held else 0
        else:
            report.refused[outcome.reason] += 1

    # -- facts -----------------------------------------------------------------------------

    def _snapshot(
        self, item: ItemRow, cand: Candidate, who: Identity, report: StartReport
    ) -> Snapshot | None:
        have = self.taken.get(item.pr_id)
        if have is not None and have.current:
            return have.snapshot
        if have is None and self._refused_recently(item):
            report.deferred["refused_recently"] += 1
            return None
        self.guard()
        got = discover.fetch_snapshot(self.cmd, cand, health=self.health, cancel=self.cancel)
        if isinstance(got, HostFailure):
            if not got.cancelled:
                self.on_error(got.host, item.pr, got.code, got.message)
            report.deferred["snapshot_failed"] += 1
            return None
        taken = Taken(Pick(cand, "recheck"), got)
        try:
            self.guard()
            self.items.apply_snapshot(taken, who, self.skipcfg, scope=self.scope)
        except StoreError:
            report.deferred["snapshot_failed"] += 1
            return None
        except LowerContractMismatch as error:  # the document: this item only
            self.on_error(who.host, item.pr, discover.CONTRACT_MISMATCH, str(error))
            report.deferred["snapshot_failed"] += 1
            return None
        if not taken.current:
            report.deferred["snapshot_not_current"] += 1
            return None
        return got

    def _refused_recently(self, item: ItemRow) -> bool:
        """An item whose start was refused (a ``round_not_created`` record since its last round
        change) and that was read within the interval waits for the interval: reading it every
        cycle would cost two ``forgectl`` calls per refused item per cycle, outside
        ``poll.max_snapshots``. A changed listing brings a taken snapshot, which skips this."""
        if self.recheck_interval <= 0 or item.last_snapshot_at is None:
            return False
        if self.epoch() - item.last_snapshot_at >= self.recheck_interval:
            return False
        found = self.store.conn.execute(_REFUSED_SINCE, (item.id, item.id)).fetchone()
        return found is not None

    def _files(self, item: ItemRow) -> discover.FilesRead | None:
        self.guard()
        got = discover.fetch_files(self.cmd, item.pr, health=self.health, cancel=self.cancel)
        if isinstance(got, HostFailure):
            # A failed read is tier 3 (input_missing), never a failed start; the cause is a
            # ``warning`` event (code and failure code only: no tool text), copied into the log.
            if not got.cancelled:
                self._warn_files(item, got.code)
            return None
        return got

    def _warn_files(self, item: ItemRow, code: str) -> None:
        data: dict[str, Any] = {"code": "files_read_failed", "pr": item.pr, "key": code}
        try:
            self.store.append_event(item.id, "warning", data, level="warn")
        except StoreError:
            pass  # the tier is already 3; the warning is best effort


def host_of(item: ItemRow) -> str:
    return item.pr.partition("/")[0]


__all__ = ["StartReport", "Starter", "Want", "collect_wants", "creation_tier", "tier_facts"]
