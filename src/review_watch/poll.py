"""The poll cycle: ``poll`` and its preview ``poll --no-start`` (issues #16 and #28).

One cycle (interface: Detection and the poll cycle), in this order:

1. take the ``poll`` lease (a second poll is ``already_running``, exit 0) and keep it alive with a
   heartbeat; a lease that is lost cancels the calls in flight and the cycle writes nothing more;
   the full cycle creates the private ``jobs`` directory first (``launch.ensure_jobs_dir``);
2. preflight ``forgectl``; sync the skip rules' trust fingerprint;
3. discover (identity and listing per host), honoring the cross-cycle pause a ``rate_limited``
   ``retry_after`` earned (``pollstate``), and record the listings;
4. select (``snapshots.plan_host``), take (``snapshots.take``) and apply every snapshot
   (``Items.apply_snapshot``); a failed host or PR is reported and changes nothing;
5. finalize every ``running`` or ``escalated`` round (``Finalizer.finalize_active``), before any
   head is compared, so a draft whose anchor is behind is ``stale`` in the same cycle;
6. one ``forgectl show`` per due item the listing did not return (``Items.unlisted_checks``) and
   per pull request with a round in progress (``staleness.apply_pr_read``);
7. the full cycle only (``--no-start`` is the preview and cancels, creates and submits nothing):
   settle the jobs and runs of closed rounds (``staleness.Closer``), retry automatic posts
   (``post.poll_posting``), gate the drafts and post the allowed ones (``autopost.AutoStep``),
   then start: create a round per wanted item (``start``), recompute ``queue_reason``
   (``Rounds.release_wait``, ``DailyLimit.settle``) and submit the queued rounds
   (``Launcher.launch_queued``), then the opt-in revert detector (``revert.Detector``: off by
   default, at most ``revert.max_checks`` pull requests, nothing after the deadline);
8. persist what ``status`` and the next cycle read, alert on a host that keeps failing;
9. the full cycle only: ``reconcile_attention`` and one ``OutboxDeliverer`` pass (the hooks);
10. copy the item events into ``log.jsonl`` (``logsync``) and write the cycle record.

A full cycle (a plain ``poll`` or a due ``poll --if-nudged``: not ``--no-start``, not ``--repo``)
also writes the ``poll_full_started`` stamp in one lease-guarded transaction right after taking the
lease (for ``--if-nudged`` that transaction is also the re-check of the not-due rules), and deletes
the early-poll request it saw in the end-of-cycle transaction (#41, D-28; ``pollstate``).

A failure in one step never skips a later one (it is an ``errors[]`` entry); only a lost lease, a
cancellation and a missing ``forgectl`` stop the cycle. Every step takes its own leases and
releases them before it returns. The whole cycle is bounded by ``poll.deadline``: once it passes
no new snapshot, finalize, read or launch starts, hooks still fire and the cycle record is written.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, NoReturn

from . import autopost, discover, hooks, logsync, pollstate, post, revert, snapshots, staleness
from .command import CommandResult, Context
from .config import LoadedConfig, Settings, parse_duration
from .dailylimit import DailyLimit
from .discover import (
    Discovery,
    HostFailure,
    HostListing,
    Identity,
    PrRead,
    Scope,
)
from .errors import CliError, safe_line, usage_error
from .finalize import Finalizer, FinalizeSettings
from .items import Change, Items, Rename, SnapshotOutcome
from .launch import Launcher, LaunchSettings, ensure_jobs_dir
from .leases import CasLost, Heartbeat, Lease, LeaseHeld, LeaseLost, Leases
from .log import LogWriter
from .rounds import Attention, Rounds
from .sanitize import LowerContractMismatch, sanitize_text
from .skiprules import SkipConfig
from .start import Starter, collect_wants
from .store import (
    Store,
    StoreCorrupt,
    StoreError,
    StoreInputError,
    StoreMissing,
    StoreOutdated,
    format_utc,
    utc_now,
)

LEASE_NAME: Final = "poll"
ERROR_MESSAGE_MAX: Final = 256
MAX_EVENT_LINES: Final = 40
_QUEUED: Final = "SELECT count(*) FROM rounds WHERE state = 'queued'"
_ROUND_PR: Final = "SELECT i.id, i.pr FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
_ROUND_PR_ID: Final = "SELECT i.pr_id FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
_PR_BY_ID: Final = "SELECT DISTINCT pr_id, pr FROM items WHERE pr_id = ?"
_ACTIVE_PRS: Final = (
    "SELECT DISTINCT i.pr_id, i.pr FROM items i JOIN rounds r ON r.item_id = i.id"
    " WHERE r.state IN ('queued', 'running', 'escalated', 'drafted', 'stale', 'posting')"
    " ORDER BY i.pr_id"
)


@dataclass(frozen=True)
class Clocks:
    """The three clocks of a cycle, injectable: stored UTC stamps, wall-clock epoch seconds (the
    snapshot bookkeeping) and the monotonic clock (the deadline)."""

    now: Callable[[], str] = utc_now
    epoch: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic


@dataclass
class Recorded:
    """What discovery and recording found, for the report and for the start step (#28)."""

    started_at: str
    forgectl_version: str
    discovery: Discovery
    cycle: snapshots.CycleSnapshots | None = None
    outcomes: list[tuple[Identity, SnapshotOutcome]] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    renames: list[Rename] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    undecided: Counter[str] = field(default_factory=Counter)
    new_items: int = 0
    skipped: int = 0
    closed: int = 0
    stale: int = 0
    restored: int = 0
    busy_rounds: int = 0
    checks_deadline_hit: bool = False
    host_errors: dict[str, str | None] = field(default_factory=dict)
    paused: dict[str, float] = field(default_factory=dict)
    new_pauses: dict[str, float] = field(default_factory=dict)
    health_expired: bool = False
    health: discover.CycleHealth | None = None
    finalized: int = 0
    started: int = 0
    created: int = 0
    revert_checked: int = 0
    revert_filed: int = 0
    hook_runs: hooks.DeliveryReport | None = None
    unapplied: set[str] = field(default_factory=set)  # pr_ids whose snapshot could not be applied


def _entry(
    host: str | None, pr: str | None, code: str, message: object, key: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "host": host,
        "pr": pr,
        "code": code,
        "message": safe_line(message, ERROR_MESSAGE_MAX),
    }
    if key is not None:
        out["details"] = {"key": safe_line(key, 256)}
    return out


def _lost(cancel: threading.Event) -> LeaseLost:
    return LeaseLost(
        "the poll lease was lost; nothing more was written", details={"name": LEASE_NAME}
    )


def discover_and_record(
    store: Store,
    settings: Settings,
    *,
    repo: str | None,
    cmd: Sequence[str],
    clocks: Clocks,
    cancel: threading.Event,
    guard: Callable[[], None],
    between: Callable[[Recorded, discover.CycleHealth], None] | None = None,
) -> Recorded:
    """Steps 2 to 6 of the cycle. ``guard`` raises when the lease is no longer held; it runs
    before every group of writes, so a holder that lost its lease writes nothing more.
    ``between`` is the finalize step: it runs after the snapshots are applied and before any
    pull request is read for staleness or closure."""
    version = discover.check_forgectl(cmd, cancel=cancel)
    items = Items(store, clock=clocks.now, epoch=clocks.epoch)
    started = clocks.now()
    skipcfg = SkipConfig.from_settings(settings)
    scope = Scope.from_settings(settings)
    guard()
    items.sync_trust_fingerprint(skipcfg.fingerprint())

    now_epoch = clocks.epoch()
    deadline = clocks.monotonic() + parse_duration(settings.poll.deadline)
    health = discover.CycleHealth(deadline=deadline, clock=clocks.monotonic)
    paused = pollstate.load_pauses(store.conn, now_epoch)
    for host, until in paused.items():
        if host in settings.hosts:
            health.note_failure(host, "rate_limited", max(0.0, until - now_epoch))

    found = discover.discover(cmd, settings.hosts, scope, repo=repo, health=health, cancel=cancel)
    rec = Recorded(started, version, found, paused=paused, health=health)
    # A pre-paused host was not asked: say why, and do not earn it a longer pause.
    failures = tuple(
        replace(f, message="paused after a rate limit; the pause has not ended")
        if f.host in paused and f.code == "rate_limited"
        else f
        for f in found.failures
    )
    rec.discovery = replace(found, failures=failures)
    for f in failures:
        rec.errors.append(_entry(f.host, None, f.code, f.message, f.key))
        rec.host_errors[f.host] = f.code
        if f.code == "rate_limited" and f.retry_after is not None and f.host not in paused:
            rec.new_pauses[f.host] = now_epoch + f.retry_after
    if found.cancelled:
        guard()
        raise _lost(cancel)

    identities: dict[str, Identity] = {}
    selections: list[snapshots.Selection] = []
    for listing in found.listings:
        identities[listing.host] = listing.identity
        guard()
        rec.renames += items.record_listing(listing.identity, listing.candidates)
        known = items.known_prs(listing.identity, [c.pr_id for c in listing.candidates])
        selections.append(
            snapshots.plan_host(
                listing,
                known,
                budget=settings.poll.max_snapshots,
                recheck_interval=parse_duration(settings.poll.recheck_interval),
                now=now_epoch,
            )
        )
    cycle = snapshots.take(cmd, selections, health=health, cancel=cancel)
    rec.cycle = cycle
    if cycle.cancelled:
        guard()
        raise _lost(cancel)

    for hs in cycle.hosts:
        who = identities[hs.host]
        for fail in hs.failed:
            guard()
            items.record_snapshot_failure(fail.pick.candidate.pr_id)
            rec.errors.append(_entry(hs.host, fail.pick.candidate.pr, fail.code, fail.message))
            if fail.code in snapshots.HOST_PAUSE_CODES and not rec.host_errors.get(hs.host):
                rec.host_errors[hs.host] = fail.code
        for taken in hs.taken:
            guard()
            pr = taken.pick.candidate.pr
            try:
                outcome = items.apply_snapshot(taken, who, skipcfg, scope=scope)
            except (LowerContractMismatch, StoreInputError) as exc:
                items.record_snapshot_failure(taken.pick.candidate.pr_id)
                rec.unapplied.add(taken.pick.candidate.pr_id)
                text = str(exc) if isinstance(exc, LowerContractMismatch) else "invalid identifier"
                rec.errors.append(_entry(hs.host, pr, discover.CONTRACT_MISMATCH, text))
                continue
            _count(rec, who, outcome)

    if between is not None:
        between(rec, health)
    _check_unlisted(store, items, settings, found.listings, repo, cmd, health, cancel, guard, rec)
    _check_active(store, items, settings, repo, cmd, health, cancel, guard, rec)
    # A host that blocked itself (a rate limit or timeouts) in the snapshots or in the closure
    # reads is a host error, and a rate limit's retry_after is a pause for the next cycles.
    for listing in found.listings:
        _note_blocked(rec, health, listing.host, paused, now_epoch)
    rec.health_expired = health.expired()
    return rec


def _note_blocked(
    rec: Recorded, health: discover.CycleHealth, host: str, paused: dict[str, float], now: float
) -> None:
    blocked = health.blocked_code(host)
    if blocked is not None and not rec.host_errors.get(host):
        rec.host_errors[host] = blocked
    retry_after = health.blocked_retry_after(host)
    if retry_after is not None and host not in paused:
        rec.new_pauses[host] = now + retry_after


def _count(rec: Recorded, who: Identity, outcome: SnapshotOutcome) -> None:
    rec.outcomes.append((who, outcome))
    rec.renames += list(outcome.renames)
    for result in outcome.results:
        if result.created:
            rec.new_items += 1
        if result.decision.outcome == "undecided" and result.decision.why:
            rec.undecided[result.decision.why] += 1
        for change in result.changes:
            rec.changes.append(change)
            if change.to_state == "skipped":
                rec.skipped += 1


def _check_unlisted(
    store: Store,
    items: Items,
    settings: Settings,
    listings: Sequence[HostListing],
    repo: str | None,
    cmd: Sequence[str],
    health: discover.CycleHealth,
    cancel: threading.Event,
    guard: Callable[[], None],
    rec: Recorded,
) -> None:
    """One ``forgectl show`` per due item the listing did not return (item closure)."""
    interval = parse_duration(settings.poll.recheck_interval)
    wanted = None if repo is None else discover.ascii_lower(repo)
    for listing in listings:
        due = items.unlisted_checks(
            listing.identity,
            listed={c.pr_id for c in listing.candidates},
            recheck_interval=interval,
        )
        for pr_id, pr in due:
            if wanted is not None and discover.ascii_lower(pr.rpartition("#")[0]) != wanted:
                continue
            if cancel.is_set():
                guard()
                raise _lost(cancel)
            if health.expired():
                rec.checks_deadline_hit = True
                return
            if health.skipped(listing.host):
                break
            guard()
            got = discover.fetch_pr_read(cmd, pr, pr_id, health=health, cancel=cancel)
            if isinstance(got, HostFailure):
                if got.cancelled:
                    guard()
                    raise _lost(cancel)
                guard()
                items.record_pr_read_failure(pr_id, got.code)
                rec.errors.append(_entry(listing.host, pr, got.code, got.message))
                if got.code in snapshots.HOST_PAUSE_CODES:
                    rec.host_errors.setdefault(listing.host, got.code)
                    break
                continue
            assert isinstance(got, PrRead)
            guard()
            changes = items.record_pr_read(pr_id, got.state)
            for change in changes:
                rec.changes.append(change)
                if change.to_state == "closed":
                    rec.closed += 1
    if cancel.is_set():  # cancelled during the last read: the cycle is not complete
        guard()
        raise _lost(cancel)


def _check_active(
    store: Store,
    items: Items,
    settings: Settings,
    repo: str | None,
    cmd: Sequence[str],
    health: discover.CycleHealth,
    cancel: threading.Event,
    guard: Callable[[], None],
    rec: Recorded,
    *,
    only: Collection[str] | None = None,
) -> None:
    """One ``forgectl show`` per pull request with a round in progress (Staleness): a merged or
    closed PR closes its items and rounds (their jobs and runs are settled by
    :class:`~review_watch.staleness.Closer`), an open one marks drafted rounds stale, restores
    stale ones and refreshes the head of queued ones. ``only`` limits the PRs (``pr_id``)."""
    wanted = None if repo is None else discover.ascii_lower(repo)
    leases = Leases(store)
    rounds = Rounds(store, leases, items)
    if only is None:
        targets = store.conn.execute(_ACTIVE_PRS).fetchall()
    else:  # the named pull requests, whatever state their rounds are in (a failed round is not
        # active, but its pull request may be closed: that is why it is named)
        targets = [
            row
            for pr_id in sorted(only)
            for row in store.conn.execute(_PR_BY_ID, (pr_id,)).fetchall()
        ]
    for pr_id, pr in targets:
        host = pr.split("/", 1)[0]
        if host not in settings.hosts:
            continue
        if wanted is not None and discover.ascii_lower(pr.rpartition("#")[0]) != wanted:
            continue
        if cancel.is_set():
            guard()
            raise _lost(cancel)
        if health.expired():
            rec.checks_deadline_hit = True
            return
        if health.skipped(host):
            continue
        guard()
        got = discover.fetch_pr_read(cmd, pr, pr_id, health=health, cancel=cancel)
        if isinstance(got, HostFailure):
            if got.cancelled:
                guard()
                raise _lost(cancel)
            guard()
            items.record_pr_read_failure(pr_id, got.code)
            rec.errors.append(_entry(host, pr, got.code, got.message))
            if got.code in snapshots.HOST_PAUSE_CODES:
                rec.host_errors.setdefault(host, got.code)
            continue
        assert isinstance(got, PrRead)
        guard()
        for change in items.record_pr_read(pr_id, got.state):
            rec.changes.append(change)
            if change.to_state == "closed":
                rec.closed += 1
        if got.state != "open":
            continue
        guard()
        for applied in staleness.apply_pr_read(store, leases, rounds, got):
            if applied.kind == "stale":
                rec.stale += 1
            elif applied.kind == "restored":
                rec.restored += 1
            elif applied.kind == "busy":
                rec.busy_rounds += 1
                if applied.reason == "store_error":  # the round could not be read or written
                    rec.errors.append(
                        _entry(host, pr, "store_error", "the store failed on a round")
                    )
    if cancel.is_set():
        guard()
        raise _lost(cancel)


# --- the report ---------------------------------------------------------------------------


def _host_entries(rec: Recorded) -> list[dict[str, Any]]:
    by_listing = {x.host: x for x in rec.discovery.listings}
    by_snap = {h.host: h for h in rec.cycle.hosts} if rec.cycle is not None else {}
    out: list[dict[str, Any]] = []
    for host in rec.discovery.hosts:
        listing = by_listing.get(host)
        snap = by_snap.get(host)
        out.append(
            {
                "host": host,
                "listed": listing.listed if listing else 0,
                "complete": listing.complete if listing else None,
                "snapshots": snap.snapshots if snap else 0,
                "snapshots_deferred": snap.snapshots_deferred if snap else 0,
                "error": rec.host_errors.get(host),
            }
        )
    return out


def _deadline_hit(rec: Recorded) -> bool:
    return bool(
        rec.discovery.deadline_hit
        or (rec.cycle is not None and rec.cycle.deadline_hit)
        or rec.checks_deadline_hit
        or rec.health_expired
    )


def build_report(
    rec: Recorded, finished_at: str, queued: int, *, deadline_hit: bool
) -> dict[str, Any]:
    listings = rec.discovery.listings
    return {
        "started_at": rec.started_at,
        "finished_at": finished_at,
        "hosts": _host_entries(rec),
        "discovered": sum(len(x.candidates) for x in listings),
        "new_items": rec.new_items,
        "skipped": rec.skipped,
        "out_of_scope": sum(x.out_of_scope for x in listings),
        "finalized": rec.finalized,
        "stale": rec.stale,
        "closed": rec.closed,
        "started": rec.started,
        "queued": queued,
        "revert_checked": rec.revert_checked,
        "revert_filed": rec.revert_filed,
        "errors": rec.errors,
        "already_running": False,
        "deadline_hit": deadline_hit,
        "nudge_consumed": False,  # persist sets it
        "not_due": None,
    }


def _empty_report(clocks: Clocks) -> dict[str, Any]:
    stamp = clocks.now()
    return {
        "started_at": stamp,
        "finished_at": stamp,
        "hosts": [],
        "discovered": 0,
        "new_items": 0,
        "skipped": 0,
        "out_of_scope": 0,
        "finalized": 0,
        "stale": 0,
        "closed": 0,
        "started": 0,
        "queued": 0,
        "revert_checked": 0,
        "revert_filed": 0,
        "errors": [],
        "already_running": False,
        "deadline_hit": False,
        "nudge_consumed": False,
        "not_due": None,
    }


def _already_running(clocks: Clocks) -> dict[str, Any]:
    return {**_empty_report(clocks), "already_running": True}


def _not_due(clocks: Clocks, reason: str) -> dict[str, Any]:
    """The report of a ``poll --if-nudged`` run that is not due: zero counts, no cycle."""
    return {**_empty_report(clocks), "not_due": reason}


# --- persistence and the log --------------------------------------------------------------


def persist(
    store: Store,
    rec: Recorded,
    report: dict[str, Any],
    clocks: Clocks,
    guard: Callable[[], None],
    nudge_text: str | None = None,
) -> bool:
    """Everything ``status`` and the next cycle read, in one transaction.

    ``guard`` runs inside the transaction, after it took the write lock: a takeover of the lease
    writes the ``leases`` row, so it cannot land between this check and the commit.

    ``nudge_text`` is the early-poll request this full cycle saw: it is deleted here, by a
    compare-and-delete on that exact text, when at least one host had a complete listing. Returns
    whether it was deleted."""
    stamp = clocks.now()
    epoch = clocks.epoch()
    reported = {h["host"]: h for h in report["hosts"]}
    with store.transaction():
        guard()
        consumed = False
        if nudge_text is not None and any(x.complete for x in rec.discovery.listings):
            consumed = pollstate.consume_nudge(store.conn, nudge_text)
        for host, entry in reported.items():
            if host in {u for u in rec.discovery.unvisited}:
                continue  # not reached: nothing was learned about it
            error = entry["error"]
            pollstate.record_host(store.conn, host, failed=error is not None, error=error, ts=stamp)
        pauses = {h: u for h, u in rec.paused.items() if u > epoch}
        for host in list(pauses):
            if host not in rec.host_errors:
                del pauses[host]
        pauses.update(rec.new_pauses)
        pollstate.put_json(store.conn, pollstate.META_PAUSE, pauses, stamp)
        repos = {r: epoch for x in rec.discovery.listings for r in x.seen_repos}
        complete = {x.host: epoch for x in rec.discovery.listings if x.complete}
        seen = pollstate.merge_seen(
            pollstate.get_json(store.conn, pollstate.META_SEEN), repos, complete, epoch
        )
        pollstate.put_json(store.conn, pollstate.META_SEEN, seen, stamp)
        pollstate.put_json(
            store.conn,
            pollstate.META_LAST_POLL,
            {
                "started_at": report["started_at"],
                "finished_at": report["finished_at"],
                "hosts": [
                    {
                        "host": h["host"],
                        "complete": h["complete"],
                        "error": h["error"],
                        "snapshots_deferred": h["snapshots_deferred"],
                    }
                    for h in report["hosts"]
                ],
                "out_of_scope": report["out_of_scope"],
                "undecided": dict(sorted(rec.undecided.items())),
            },
            stamp,
        )
    return consumed


def write_log(
    writer: LogWriter, rec: Recorded, report: dict[str, Any], counters: dict[str, int]
) -> None:
    """The cycle's own ``log.jsonl`` records: host failures and the cycle record. Item and round
    records are the store's ``events``, copied by :mod:`logsync` before this runs."""
    for h in report["hosts"]:
        if h["error"] is not None:
            writer.write(
                "host_failed",
                "warn",
                host=h["host"],
                code=h["error"],
                consecutive_failures=counters.get(h["host"], 0),
            )
    writer.write("poll_cycle", **_cycle_fields(report, rec.forgectl_version))


def _cycle_fields(report: dict[str, Any], version: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        k: report[k]
        for k in (
            "started_at",
            "finished_at",
            "discovered",
            "new_items",
            "skipped",
            "out_of_scope",
            "finalized",
            "stale",
            "closed",
            "started",
            "queued",
            "already_running",
            "deadline_hit",
            "nudge_consumed",
        )
    }
    fields["hosts"] = [
        {
            k: h[k]
            for k in ("host", "listed", "complete", "snapshots", "snapshots_deferred", "error")
        }
        for h in report["hosts"]
    ]
    fields["errors"] = len(report["errors"])
    if version:
        fields["forgectl_version"] = version
    return fields


# --- the command --------------------------------------------------------------------------


def run_poll(
    settings: Settings,
    store: Store,
    *,
    repo: str | None = None,
    clocks: Clocks | None = None,
    cancel: threading.Event | None = None,
    heartbeat_interval: float = 60.0,
    no_start: bool = True,
    loaded: LoadedConfig | None = None,
    hook_flags: Sequence[tuple[str, str]] = (),
    if_nudged: bool = False,
) -> tuple[dict[str, Any], Recorded | None]:
    """One cycle on an open writable store: ``no_start=True`` is the preview (it records and
    finalizes, and cancels, creates, submits and fires nothing), ``no_start=False`` the full
    cycle. ``loaded`` is the configuration with its flags (per-repo settings, the config hash);
    without it the settings alone are used. Returns the report (and what was recorded; None for
    ``already_running``). Raises ``CliError`` for the exit 12 cases.

    ``if_nudged`` (``poll --if-nudged``, a full cycle only) re-checks, right after the lease, that
    the run is still due; if not it writes nothing, releases the lease and returns the
    ``not_due`` report (no log record). With the lease held elsewhere it writes no log record."""
    if if_nudged and (no_start or repo is not None):
        raise usage_error("--if-nudged cannot be combined with --no-start or --repo")
    clocks = clocks or Clocks()
    cancel = cancel or threading.Event()
    if loaded is None:
        loaded = LoadedConfig(settings=settings, sources=(), sha256="0" * 64, flags={})
    writer = LogWriter(store.root, clock=clocks.now)
    leases = Leases(store)
    try:
        lease = leases.acquire(LEASE_NAME)
    except LeaseHeld:
        report = _already_running(clocks)
        if not if_nudged:  # a minute tick that meets a running cycle leaves no record
            write_log(writer, Recorded(report["started_at"], "", Discovery(hosts=())), report, {})
        return report, None
    root = store.root
    beat = Heartbeat(
        lambda: Leases(Store.open(root, clock=clocks.now)),
        lease,
        interval=heartbeat_interval,
        on_lost=lambda _e: cancel.set(),
        close_when_done=True,
    )
    beat.start()
    try:
        nudge_text: str | None = None
        if not no_start and repo is None:  # a full cycle: stamp it, and see the request
            stamped = pollstate.stamp_full_start(
                store,
                guard=lambda: leases.ensure_held(lease),
                epoch=clocks.epoch(),
                ts=clocks.now(),
                recheck=pollstate.Recheck(parse_duration(settings.poll.nudge_gap), settings.hosts)
                if if_nudged
                else None,
            )
            if stamped.not_due is not None:
                return _not_due(clocks, stamped.not_due), None
            nudge_text = stamped.nudge_text
        return _cycle(
            loaded,
            store,
            leases,
            lease,
            repo,
            clocks,
            cancel,
            writer,
            no_start,
            hook_flags,
            nudge_text,
        )
    finally:
        beat.stop()
        leases.release(lease)


def _settle_closures(
    store: Store,
    leases: Leases,
    settings: Settings,
    cancel: threading.Event,
    guard: Callable[[], None],
    rec: Recorded,
    repo: str | None,
) -> None:
    """Cancel the jobs and runs of rounds closed with their PR (this cycle's or an earlier one's).
    ``repo`` limits it to the rounds of that repo; the poll deadline stops it between rounds. A
    failure leaves the round pending (a ``warning`` event says so); the next cycle retries."""
    closer = staleness.Closer(
        store,
        leases,
        LaunchSettings(
            review_run_cmd=tuple(settings.review_run_cmd),
            jobsctl_cmd=tuple(settings.jobsctl_cmd),
            use_jobsctl=settings.jobs.use_jobsctl,
            queue=settings.jobs.queue,
            pass_env=tuple(settings.jobs.pass_env),
            previous=settings.review.previous,
            recheck_seconds=parse_duration(settings.poll.recheck_interval),
            jobs_dir=store.root / "jobs",
        ),
    )
    guard()
    try:
        only: set[str] | None = None
        if repo is not None:
            wanted = discover.ascii_lower(repo)
            only = set()
            for round_id in closer.pending():
                found = store.conn.execute(_ROUND_PR, (round_id,)).fetchone()
                if found is None:
                    continue
                if discover.ascii_lower(found[1].rpartition("#")[0]) == wanted:
                    only.add(round_id)

        def should_stop() -> bool:
            return cancel.is_set() or (rec.health is not None and rec.health.expired())

        for result in closer.settle(should_stop=should_stop, only=only):
            if result.status in ("pending", "busy"):
                guard()
                _warn_closure(store, result)
    except StoreCorrupt:  # a damaged pending list: report it and let the cycle persist
        entry = _entry(None, None, "store_corrupt", "the closure list is damaged")
        entry["details"] = {"reason": "store_corrupt"}
        rec.errors.append(entry)
        return
    if rec.health is not None:
        rec.health_expired = rec.health.expired()


def _warn_closure(store: Store, result: staleness.Settlement) -> None:
    """One ``warning`` event for a closure that is not settled yet (ids and enums only)."""
    found = store.conn.execute(_ROUND_PR, (result.round_id,)).fetchone()
    if found is None:
        return
    data: dict[str, Any] = {"code": f"closure_{result.status}", "round": result.round_id}
    data["pr"] = found[1]
    if result.detail is not None:
        data["key"] = result.detail
    store.append_event(found[0], "warning", data, round_id=result.round_id, level="warn")


def _wall_deadline(health: discover.CycleHealth | None, clocks: Clocks) -> float | None:
    """The cycle deadline as a ``time.monotonic`` value (the finalizer and the launcher read that
    clock; the cycle's own clock may be injected)."""
    if health is None or health.deadline is None:
        return None
    return time.monotonic() + (health.deadline - clocks.monotonic())


def _rounds_of_repo(store: Store, repo: str | None) -> set[str] | None:
    """The ids of the rounds of ``--repo`` (None: no filter)."""
    if repo is None:
        return None
    wanted = discover.ascii_lower(repo)
    found = store.conn.execute("SELECT r.id, i.repo FROM rounds r JOIN items i ON i.id = r.item_id")
    return {rid for rid, name in found if discover.ascii_lower(name) == wanted}


def _step(rec: Recorded, name: str, op: Callable[[], object]) -> None:
    """Run one step of the cycle so that its failure never skips the next one. A lost lease, a
    cancellation and a missing tool (``CliError``) end the cycle; anything else is an
    ``errors[]`` entry."""
    try:
        op()
    except (LeaseLost, CliError):
        raise
    except StoreError as error:
        rec.errors.append(_entry(None, None, "store_error", f"{name}: {type(error).__name__}"))
    except Exception as error:
        rec.errors.append(_entry(None, None, "internal_error", f"{name}: {type(error).__name__}"))


def _finalize_step(
    loaded: LoadedConfig,
    store: Store,
    leases: Leases,
    rounds: Rounds,
    repo: str | None,
    clocks: Clocks,
    cancel: threading.Event,
    guard: Callable[[], None],
) -> Callable[[Recorded, discover.CycleHealth], None]:
    def run(rec: Recorded, health: discover.CycleHealth) -> None:
        if health.expired():
            rec.checks_deadline_hit = True
            return
        guard()

        def op() -> None:
            finalizer = Finalizer(
                store, leases, rounds, FinalizeSettings.from_config(loaded, store.root), loaded
            )
            report = finalizer.finalize_active(
                deadline=_wall_deadline(health, clocks),
                should_stop=cancel.is_set,
                only=_rounds_of_repo(store, repo),
            )
            rec.finalized = report.finalized

        _step(rec, "finalize", op)
        guard()

    return run


def _gate_step(
    loaded: LoadedConfig,
    store: Store,
    leases: Leases,
    rec: Recorded,
    repo: str | None,
    cancel: threading.Event,
    guard: Callable[[], None],
    clocks: Clocks | None = None,
) -> None:
    """Bind facts and call the gates for every ``drafted`` round without a final gate record
    (``gate.GateStep``), before any round starts. A round whose post gate was called in this
    cycle and allowed is then posted automatically (``autopost.AutoStep``, fail closed)."""
    health = rec.health
    assert health is not None
    guard()

    def on_error(host: str | None, pr: str | None, code: str, message: str) -> None:
        rec.errors.append(_entry(host, pr, code, message))

    step = autopost.AutoStep(
        store=store, leases=leases, loaded=loaded, health=health, cancel=cancel, guard=guard,
        on_error=on_error, backoff=parse_duration(loaded.settings.poll.recheck_interval),
        epoch=(clocks or Clocks()).epoch,
    )  # fmt: skip
    step.run(only=_rounds_of_repo(store, repo))
    guard()


def _release_waits(store: Store, rounds: Rounds, guard: Callable[[], None]) -> None:
    """``queue_reason`` precedence, the part that is not the daily limit's: a ``retry_wait`` or
    ``submit_failed`` round whose ``not_before`` has passed waits for a slot again. A round that
    moved meanwhile is left to the next cycle."""
    due = store.conn.execute(
        "SELECT id, rev FROM rounds WHERE state = 'queued'"
        " AND queue_reason IN ('retry_wait', 'submit_failed') ORDER BY created_at, id"
    ).fetchall()
    for round_id, rev in due:
        guard()
        try:
            rounds.release_wait(round_id, expect_rev=rev)
        except CasLost:
            continue


def _start_step(
    loaded: LoadedConfig,
    store: Store,
    leases: Leases,
    items: Items,
    rounds: Rounds,
    rec: Recorded,
    hook_set: hooks.HookSet,
    recorder: hooks.HookRecorder,
    repo: str | None,
    clocks: Clocks,
    cancel: threading.Event,
    guard: Callable[[], None],
) -> None:
    """Step 11: create the rounds, recompute ``queue_reason``, submit what can start."""
    health = rec.health
    assert health is not None
    settings = loaded.settings
    if health.expired() or cancel.is_set():
        rec.checks_deadline_hit = rec.checks_deadline_hit or health.expired()
        guard()
        return
    closure_prs: set[str] = set()

    def create() -> None:
        listings = rec.discovery.listings
        taken = {
            t.pick.candidate.pr_id: t
            for hs in (rec.cycle.hosts if rec.cycle else ())
            for t in hs.taken
            if t.pick.candidate.pr_id not in rec.unapplied
        }
        cands = {c.pr_id: (c, x.identity) for x in listings for c in x.candidates}

        def on_error(host: str | None, pr: str | None, code: str, message: str) -> None:
            rec.errors.append(_entry(host, pr, code, message))

        starter = Starter(
            store=store, leases=leases, rounds=rounds, items=items, loaded=loaded,
            skipcfg=SkipConfig.from_settings(settings), scope=Scope.from_settings(settings),
            cmd=settings.forgectl_cmd, health=health, cancel=cancel, guard=guard,
            on_error=on_error, hook_set=hook_set, recorder=recorder, taken=taken,
            candidates=cands, unapplied=frozenset(rec.unapplied),
            recheck_interval=parse_duration(settings.poll.recheck_interval), epoch=clocks.epoch,
        )  # fmt: skip
        report = starter.run(collect_wants(items, listings, rec.outcomes))
        rec.created = report.created
        rec.checks_deadline_hit = rec.checks_deadline_hit or report.deadline_hit

    def recompute() -> None:
        guard()
        _release_waits(store, rounds, guard)
        guard()
        DailyLimit.from_config(store, rounds, loaded).settle()

    def launch() -> None:
        guard()
        launcher = Launcher(
            store, leases, rounds, LaunchSettings.from_config(loaded, store.root), loaded
        )
        report = launcher.launch_queued(
            deadline=_wall_deadline(health, clocks),
            should_stop=cancel.is_set,
            only=_rounds_of_repo(store, repo),
        )
        rec.started = report.started
        for result in report.results:
            if result.check_closure:
                found = store.conn.execute(_ROUND_PR_ID, (result.round_id,)).fetchone()
                if found is not None:
                    closure_prs.add(found[0])

    def recheck() -> None:
        if closure_prs:
            # review-run said ``not_open``: read those pull requests now (item closure).
            _check_active(
                store, items, settings, repo, settings.forgectl_cmd, health, cancel, guard, rec,
                only=closure_prs,
            )  # fmt: skip

    _step(rec, "start", create)
    _step(rec, "queue", recompute)
    _step(rec, "launch", launch)
    _step(rec, "closure_check", recheck)
    rec.health_expired = health.expired()


def _revert_step(
    loaded: LoadedConfig,
    store: Store,
    rec: Recorded,
    repo: str | None,
    clocks: Clocks,
    cancel: threading.Event,
    guard: Callable[[], None],
) -> None:
    """The revert detector (``revert.Detector``), after the start step: off by default, budgeted by
    ``revert.max_checks``, never starts a check after the deadline, files nothing on a doubt. A
    rate limit it met is a pause for the next cycles, like every other read's."""
    health = rec.health
    assert health is not None
    if not loaded.settings.revert.enabled:
        return
    guard()

    def lost() -> NoReturn:
        raise _lost(cancel)

    detector = revert.Detector(
        store=store, loaded=loaded, health=health, cancel=cancel, guard=guard, lost=lost,
        epoch=clocks.epoch,
    )  # fmt: skip
    try:
        report = detector.run(repo)
    finally:
        rec.revert_checked = detector.report.checked
        rec.revert_filed = detector.report.filed
        now = clocks.epoch()
        for host in loaded.settings.hosts:
            if health.blocked_code(host) != "rate_limited" or host in rec.paused:
                continue
            after = health.blocked_retry_after(host)
            if after is not None and host not in rec.new_pauses:
                rec.new_pauses[host] = now + after
    rec.checks_deadline_hit = rec.checks_deadline_hit or report.deferred


def _alert_failing_hosts(
    store: Store, settings: Settings, guard: Callable[[], None], rec: Recorded
) -> None:
    """``post-attention`` ``poll_failed`` once when a host reaches ``poll.failure_alert_after``
    consecutive failed cycles; again only after a successful cycle (which clears the marker).
    The row and the marker are one transaction."""
    after = settings.poll.failure_alert_after
    for host in settings.hosts:
        guard()
        try:
            _alert_host(store, host, after)
        except StoreError as error:  # one host's trouble never skips the hosts after it
            rec.errors.append(_entry(host, None, "store_error", f"alert: {type(error).__name__}"))


def _alert_host(store: Store, host: str, after: int) -> None:
    with store.transaction():
        found = store.conn.execute(
            "SELECT consecutive_failures, last_alert_at FROM hosts WHERE host = ?", (host,)
        ).fetchone()
        if found is None:
            return
        count, alerted = found
        if count == 0 and alerted is not None:
            store.conn.execute("UPDATE hosts SET last_alert_at = NULL WHERE host = ?", (host,))
        elif count >= after and alerted is None:
            hooks.enqueue_attention(
                store,
                Attention(
                    "poll_failed", "host", host, {"host": host, "consecutive_failures": count}
                ),
            )
            store.conn.execute(
                "UPDATE hosts SET last_alert_at = ? WHERE host = ?", (store.now(), host)
            )


def _hooks_step(
    store: Store,
    leases: Leases,
    hook_set: hooks.HookSet,
    templates: Mapping[str, str],
    recorder: hooks.HookRecorder,
    rec: Recorded,
    guard: Callable[[], None],
    cancel: threading.Event,
) -> None:
    """Step 13: close the crash window of the creation attentions, then one delivery pass. The
    deadline does not stop it: a cycle that ran out of time still tells you what it found."""
    guard()
    hooks.reconcile_attention(store, recorder)
    guard()
    deliverer = hooks.OutboxDeliverer(
        store, leases, hook_set, recorder=recorder, templates=templates
    )
    done = threading.Event()

    def relay() -> None:
        # The poll's cancel (its lease was lost, or an interrupt) stops the hooks in flight. The
        # pass clears its own event when it starts: the relay keeps setting it until the pass ends.
        while not done.is_set():
            if cancel.wait(0.05):
                deliverer.cancel.set()
                done.wait(0.05)

    watcher = threading.Thread(target=relay, name="hooks-cancel", daemon=True)
    watcher.start()
    try:
        rec.hook_runs = deliverer.run()
    finally:
        done.set()
        watcher.join(timeout=1.0)
    guard()  # a cancelled pass because of a lost lease ends the cycle there


def _log_step(store: Store, writer: LogWriter, rec: Recorded, guard: Callable[[], None]) -> None:
    """Copy the item events into ``log.jsonl``. A holder that lost its lease copies nothing (the
    cursor is also monotonic, so a replaced poller cannot make the next copy replay). A copy that
    stopped early is an ``errors[]`` entry; the cursor stays and the next cycle resumes."""
    guard()
    copied = logsync.copy_events(store, writer)
    if copied.stopped:
        rec.errors.append(
            _entry(None, None, copied.code or "internal_error", "log: the event copy stopped early")
        )


def _cycle(
    loaded: LoadedConfig,
    store: Store,
    leases: Leases,
    lease: Lease,
    repo: str | None,
    clocks: Clocks,
    cancel: threading.Event,
    writer: LogWriter,
    no_start: bool,
    hook_flags: Sequence[tuple[str, str]],
    nudge_text: str | None,
) -> tuple[dict[str, Any], Recorded | None]:
    settings = loaded.settings

    def guard() -> None:
        leases.ensure_held(lease)

    hook_set = hooks.HookSet()
    if not no_start:
        try:
            hook_set = hooks.build_hook_set(settings.hooks, hook_flags)
        except hooks.HookConfigError as error:
            raise CliError("config_invalid", f"hooks: {error}", reason="config_invalid") from error
        ensure_jobs_dir(store.root / "jobs")  # the launch cwd and the Closer's cwd
    logsync.start_cursor(store)  # records written from here on are this cycle's to copy
    items = Items(store, clock=clocks.now, epoch=clocks.epoch)
    rounds = Rounds(store, leases, items)
    recorder = hooks.HookRecorder(store, writer)

    rec = discover_and_record(
        store,
        settings,
        repo=repo,
        cmd=settings.forgectl_cmd,
        clocks=clocks,
        cancel=cancel,
        guard=guard,
        between=_finalize_step(loaded, store, leases, rounds, repo, clocks, cancel, guard),
    )
    if not no_start:
        # ``--no-start`` is the preview: it records closures but cancels nothing.
        _step(
            rec,
            "closure",
            lambda: _settle_closures(store, leases, settings, cancel, guard, rec, repo),
        )
        _step(
            rec,
            "posting",
            lambda: post.poll_posting(
                loaded,
                store,
                leases,
                repo=repo,
                guard=guard,
                cancel=cancel,
                recheck=autopost.make_recheck(
                    store, loaded, rec.health or discover.CycleHealth(), cancel
                ),
            ),
        )
        _step(
            rec, "gate", lambda: _gate_step(loaded, store, leases, rec, repo, cancel, guard, clocks)
        )
        _start_step(
            loaded,
            store,
            leases,
            items,
            rounds,
            rec,
            hook_set,
            recorder,
            repo,
            clocks,
            cancel,
            guard,
        )
        _step(
            rec,
            "revert",
            lambda: _revert_step(loaded, store, rec, repo, clocks, cancel, guard),
        )
    queued = int(store.conn.execute(_QUEUED).fetchone()[0])
    report = build_report(rec, clocks.now(), queued, deadline_hit=_deadline_hit(rec))
    # What ``status`` and the next cycle read (hosts, pauses, last poll) does not include
    # ``errors[]``, so the errors the alert and hook steps add below need no second persist: they
    # reach the printed report and the log.
    # the last lease check, inside its transaction, which also consumes the request this cycle saw
    report["nudge_consumed"] = persist(store, rec, report, clocks, guard, nudge_text)
    _step(rec, "alert", lambda: _alert_failing_hosts(store, settings, guard, rec))
    if not no_start:
        templates = settings.templates.by_hook()
        _step(
            rec,
            "hooks",
            lambda: _hooks_step(store, leases, hook_set, templates, recorder, rec, guard, cancel),
        )
    report["errors"] = rec.errors  # the steps after the report was built may have added some
    _step(rec, "log", lambda: _log_step(store, writer, rec, guard))
    write_log(writer, rec, report, pollstate.consecutive_failures(store.conn))
    if rec.discovery.all_failed:
        raise CliError(
            "failed",
            "every configured host failed",
            reason="all_hosts_failed",
            details={"hosts": [{"host": f.host, "code": f.code} for f in rec.discovery.failures]},
        )
    return report, rec


def human_lines(report: dict[str, Any], rec: Recorded | None) -> list[str]:
    """One line per notable event and a summary line (every untrusted string sanitized)."""
    if report["already_running"]:
        return ["another poll is running; nothing done"]
    if report["not_due"] is not None:
        return [f"not due: {report['not_due']}"]
    lines: list[str] = []
    if rec is not None:
        for change in rec.changes:
            why = change.reason or change.cause
            lines.append(
                f"{change.item_id} {sanitize_text(change.pr)}: "
                f"{change.from_state or 'new'} -> {change.to_state} "
                f"({sanitize_text(why, limit=64)})"
            )
        for err in report["errors"]:
            where = err["pr"] or err["host"] or "poll"
            lines.append(
                f"error {sanitize_text(str(where))}: {sanitize_text(err['code'], limit=64)}: "
                f"{sanitize_text(err['message'])}"
            )
        for why, count in sorted(rec.undecided.items()):
            lines.append(f"undecided ({why}): {count}")
    if len(lines) > MAX_EVENT_LINES:
        extra = len(lines) - MAX_EVENT_LINES
        lines = lines[:MAX_EVENT_LINES] + [f"... and {extra} more"]
    if report["deadline_hit"]:
        lines.append("the poll deadline ended the cycle early")
    lines.append(
        f"polled {len(report['hosts'])} host(s): {report['discovered']} discovered, "
        f"{report['new_items']} new, {report['skipped']} skipped, "
        f"{report['out_of_scope']} out of scope, {report['finalized']} finalized, "
        f"{report['stale']} stale, {report['closed']} closed, {report['started']} started, "
        f"{report['queued']} queued, {len(report['errors'])} error(s)"
    )
    return lines


def _nudge_precheck(settings: Settings, clocks: Clocks) -> str | None:
    """The not-due reason of ``poll --if-nudged`` before the lease, or None when it is due.

    The store is opened read-only (nothing is created or migrated): a missing, empty or older
    store is ``not_requested``, silently, so cron does not mail every minute; any other store
    error (corrupt, unsafe, busy) propagates as exit 12."""
    try:
        store = Store.open(readonly=True, clock=clocks.now)
    except (StoreMissing, StoreOutdated):
        return "not_requested"
    with store:
        now = clocks.epoch()
        with store.read_snapshot():
            return pollstate.nudge_due(
                now=now,
                gap=parse_duration(settings.poll.nudge_gap),
                requested=pollstate.load_nudge(store.conn) is not None,
                stamp=pollstate.load_stamp(store.conn),
                pauses=pollstate.load_pauses(store.conn, now),
                hosts=settings.hosts,
            )


def poll_command(ctx: Context) -> CommandResult:
    repo = ctx.args.repo
    if repo is not None:
        discover.check_repo_filter(repo)
    if_nudged = bool(ctx.args.if_nudged)
    if if_nudged and (ctx.args.no_start or repo is not None):
        raise usage_error("--if-nudged cannot be combined with --no-start or --repo")
    clocks = Clocks()
    if if_nudged:
        reason = _nudge_precheck(ctx.config.settings, clocks)
        if reason is not None:
            report = _not_due(clocks, reason)
            return CommandResult(report, human_lines(report, None))
    with Store.open(clock=clocks.now) as store:
        report, rec = run_poll(
            ctx.config.settings,
            store,
            repo=repo,
            clocks=clocks,
            no_start=bool(ctx.args.no_start),
            loaded=ctx.config,
            hook_flags=ctx.hooks,
            if_nudged=if_nudged,
        )
    return CommandResult(report, human_lines(report, rec))


def _rfc3339(epoch: int) -> str:
    return format_utc(datetime.fromtimestamp(epoch, UTC))


def nudge_command(ctx: Context) -> CommandResult:
    """Record one coalesced early-poll request and return (#41, D-28).

    No argument, no stdin, no network, no gateway call, no lease, no hook, no log or audit record,
    and no value from the caller: the row holds only this process's clock and counters. The store
    is opened write-capable but is never created or migrated (``store_missing`` 10,
    ``store_outdated`` 12), so a caller pointed at another state directory fails visibly."""
    now = max(0, int(Clocks().epoch()))
    with Store.open(existing=True) as store:
        row = pollstate.record_nudge(store, now, store.now())
    result = {
        "requested_at": _rfc3339(row.last),
        "pending_since": _rfc3339(row.since),
        "requests": row.count,
    }
    return CommandResult(result, [f"early poll requested ({row.count} pending)"])


__all__ = [
    "Clocks",
    "Recorded",
    "discover_and_record",
    "human_lines",
    "nudge_command",
    "poll_command",
    "run_poll",
]
