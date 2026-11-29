"""``poll --no-start``: the discovery, snapshot and item-recording half of a poll cycle (issue #16).

One cycle (interface: Detection and the poll cycle), without rounds:

1. take the ``poll`` lease (a second poll is ``already_running``, exit 0) and keep it alive with a
   heartbeat; a lease that is lost cancels the calls in flight and the cycle writes nothing more;
2. preflight ``forgectl``; sync the skip rules' trust fingerprint;
3. discover (identity and listing per host), honoring the cross-cycle pause a ``rate_limited``
   ``retry_after`` earned (``pollstate``), and record the listings;
4. select (``snapshots.plan_host``), take (``snapshots.take``) and apply every snapshot
   (``Items.apply_snapshot``); a failed host or PR is reported and changes nothing;
5. one ``forgectl show`` per due item the listing did not return (``Items.unlisted_checks``);
6. persist what ``status`` and the next cycle read, and write ``log.jsonl``.

Seams for the poll cycle (#28): :func:`discover_and_record` returns a :class:`Recorded` with every
:class:`~review_watch.items.SnapshotOutcome` (its ``InstanceResult`` hints ``skip_cleared``,
``re_request`` and ``reopened`` are what round creation acts on, TODO(#21)) and every item
:class:`~review_watch.items.Change` (``closed_rounds`` are closed with their PR; their jobs and runs
are settled by :class:`~review_watch.staleness.Closer`, #24). Staleness (#24) runs in this half: one
``show`` per PR with a round in progress. Finalize (written in ``finalize``; the call is TODO(#28)),
gates (TODO(#33)), round creation
(TODO(#21)), launch (:class:`~review_watch.launch.Launcher` is written, the cycle that calls
``launch_queued`` is TODO(#28)) and hooks (TODO(#26)) are not part of this half; their report
counters are 0 here. ``poll`` without ``--no-start`` is the stub until #28.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from . import discover, pollstate, snapshots, staleness
from .command import CommandResult, Context
from .config import Settings, parse_duration
from .discover import (
    Discovery,
    HostFailure,
    HostListing,
    Identity,
    PrRead,
    Scope,
)
from .errors import CliError, safe_line
from .items import Change, Items, Rename, SnapshotOutcome
from .launch import LaunchSettings
from .leases import Heartbeat, Lease, LeaseHeld, LeaseLost, Leases
from .log import LogWriter
from .rounds import Rounds
from .sanitize import LowerContractMismatch, sanitize_text
from .skiprules import SkipConfig
from .store import Store, StoreCorrupt, StoreInputError, utc_now

LEASE_NAME: Final = "poll"
ERROR_MESSAGE_MAX: Final = 256
MAX_EVENT_LINES: Final = 40
_QUEUED: Final = "SELECT count(*) FROM rounds WHERE state = 'queued'"
_ROUND_PR: Final = "SELECT i.id, i.pr FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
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
) -> Recorded:
    """Steps 2 to 5 of the cycle. ``guard`` raises when the lease is no longer held; it runs
    before every group of writes, so a holder that lost its lease writes nothing more."""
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
                text = str(exc) if isinstance(exc, LowerContractMismatch) else "invalid identifier"
                rec.errors.append(_entry(hs.host, pr, discover.CONTRACT_MISMATCH, text))
                continue
            _count(rec, who, outcome)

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
    for pr_id, pr in store.conn.execute(_ACTIVE_PRS).fetchall():
        if only is not None and pr_id not in only:
            continue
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
        "finalized": 0,  # TODO(#28): FinalizeReport.finalized of ``Finalizer.finalize_active``
        "stale": rec.stale,
        "closed": rec.closed,
        "started": 0,  # TODO(#28): Launcher.launch_queued().started (launch.py)
        "queued": queued,
        "errors": rec.errors,
        "already_running": False,
        "deadline_hit": deadline_hit,
    }


def _already_running(clocks: Clocks) -> dict[str, Any]:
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
        "errors": [],
        "already_running": True,
        "deadline_hit": False,
    }


# --- persistence and the log --------------------------------------------------------------


def persist(
    store: Store,
    rec: Recorded,
    report: dict[str, Any],
    clocks: Clocks,
    guard: Callable[[], None],
) -> None:
    """Everything ``status`` and the next cycle read, in one transaction.

    ``guard`` runs inside the transaction, after it took the write lock: a takeover of the lease
    writes the ``leases`` row, so it cannot land between this check and the commit."""
    stamp = clocks.now()
    epoch = clocks.epoch()
    reported = {h["host"]: h for h in report["hosts"]}
    with store.transaction():
        guard()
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


def write_log(
    writer: LogWriter, rec: Recorded, report: dict[str, Any], counters: dict[str, int]
) -> None:
    """The public ``log.jsonl`` records of the cycle: item changes, renames, host failures and
    the cycle record (item events are already in the store's ``events`` table)."""
    for change in rec.changes:
        fields: dict[str, Any] = {
            "item": change.item_id,
            "pr": change.pr,
            "from": change.from_state,
            "to": change.to_state,
            "reason": change.reason or change.cause,
        }
        writer.write("item_state", **fields)
    for rename in rec.renames:
        writer.write(
            "item_renamed",
            item=rename.item_id,
            pr=rename.pr,
            repo=rename.repo,
            previous_repo=rename.previous_repo,
        )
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
) -> tuple[dict[str, Any], Recorded | None]:
    """One ``poll --no-start`` cycle on an open writable store (``no_start=False``: the settling
    step of the full cycle, which only #28 wires to the command). Returns the report (and what was
    recorded; None for ``already_running``). Raises ``CliError`` for the exit 12 cases."""
    clocks = clocks or Clocks()
    cancel = cancel or threading.Event()
    writer = LogWriter(store.root, clock=clocks.now)
    leases = Leases(store)
    try:
        lease = leases.acquire(LEASE_NAME)
    except LeaseHeld:
        report = _already_running(clocks)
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
        return _cycle(settings, store, leases, lease, repo, clocks, cancel, writer, no_start)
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


def _cycle(
    settings: Settings,
    store: Store,
    leases: Leases,
    lease: Lease,
    repo: str | None,
    clocks: Clocks,
    cancel: threading.Event,
    writer: LogWriter,
    no_start: bool,
) -> tuple[dict[str, Any], Recorded | None]:
    def guard() -> None:
        leases.ensure_held(lease)

    rec = discover_and_record(
        store,
        settings,
        repo=repo,
        cmd=settings.forgectl_cmd,
        clocks=clocks,
        cancel=cancel,
        guard=guard,
    )
    if not no_start:
        # ``--no-start`` is the preview: it records closures but cancels nothing. The full cycle
        # (TODO(#28)) is what settles them.
        _settle_closures(store, leases, settings, cancel, guard, rec, repo)
    queued = int(store.conn.execute(_QUEUED).fetchone()[0])
    report = build_report(rec, clocks.now(), queued, deadline_hit=_deadline_hit(rec))
    persist(store, rec, report, clocks, guard)  # the last lease check, inside its transaction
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
        f"{report['out_of_scope']} out of scope, {report['closed']} closed, "
        f"{len(report['errors'])} error(s)"
    )
    return lines


def poll_command(ctx: Context) -> CommandResult:
    repo = ctx.args.repo
    if repo is not None:
        discover.check_repo_filter(repo)
    if not ctx.args.no_start:
        # TODO(#28): the full cycle (finalize, start, launch, hooks); only --no-start exists here.
        raise CliError(
            "usage",
            "poll without --no-start is not implemented yet",
            reason="usage",
            details={"command": "poll", "not_implemented": True},
        )
    clocks = Clocks()
    with Store.open(clock=clocks.now) as store:
        report, rec = run_poll(ctx.config.settings, store, repo=repo, clocks=clocks)
    return CommandResult(report, human_lines(report, rec))


__all__ = [
    "Clocks",
    "Recorded",
    "discover_and_record",
    "human_lines",
    "poll_command",
    "run_poll",
]
