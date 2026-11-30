"""Staleness and the closure of rounds (issue #24).

Two halves, both driven by ``poll`` (and callable on their own):

**Staleness** (interface: Staleness). :func:`apply_pr_read` takes one successful
``forgectl show`` (:class:`~review_watch.discover.PrRead`) of an open PR and, per non-terminal
round of the PR, under that round's own lease and as one compare-and-set on ``state`` and
``rev``:

* ``drafted`` becomes ``stale`` (``stale_head``, or ``retargeted`` when the base moved, also when
  both moved) and the ``stale`` attention is queued in the same transaction (once per round);
* ``stale`` returns to ``drafted`` (``anchor_restored``) only when the head equals the anchor
  *and* the base is not known to differ;
* a ``queued`` round's ``head_sha`` and ``base_ref`` follow the PR's (no state change, no event).

An unknown fact (a reply without a usable head or base) never marks a round stale, restores one
or refreshes one: only a known difference acts, and a restore needs known equality. A round whose
anchor head is damaged is treated as moved (the safe direction: it cannot be posted unseen).
The anchor of a drafted round is its ``head_sha`` and ``base_ref`` columns (set by finalize).
A stale round is never relabelled in place (``stale -> stale`` is not in the table): a
``stale_head`` round whose base moved too stays ``stale_head``; ``accept`` re-reads live and
pr-comment pins the base, so the flag is information only.

**Closure** (Finalize step 7, Launch). A merged or closed PR closes the item and its rounds
through :meth:`Items.close_pr`, which records every closed ``queued``, ``running`` or ``escalated``
round in the ``closure_cancel_pending`` meta key in the closing transaction. :class:`Closer`
settles that list: for each round, under its lease (never waited for), it cancels

* every job of the round, only jobs this tool created: the stored ``job_id``, a job id left in
  ``launch_cancel_pending`` (a ``pass_env_undefined`` cancel that did not land), and the job whose
  unique key the round's next launch would have used (a crash between ``add`` and its commit; the
  job must carry this round's labels). A ``queued`` or ``starting`` job is canceled, a ``held``
  one is resolved ``canceled`` (``not_held`` is success), a ``running`` one is left to its run;
* every ``running`` or ``escalated`` run found by the round's two labels (and the stored
  ``run_id``) with ``review-run cancel <run> --actor auto:review-watch``.

A round is removed from the list only when every step is known to have landed. Everything else
(a failed or lost answer, a busy tool, a job that is running with no run yet, an unknown status, a
truncated listing) leaves it pending and is retried by the next cycle; the calls are idempotent,
so a lost answer costs one repeated call. Nothing is cancelled that this tool did not create.
"""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Final

from . import gateway
from .discover import PrRead
from .hooks import enqueue_attention
from .items import CLOSURE_PENDING_KEY, ItemCasLost
from .launch import ACTOR, CANCEL_PENDING_KEY, LaunchSettings, ensure_jobs_dir
from .leases import (
    HEARTBEAT_SECONDS,
    CasLost,
    Heartbeat,
    Lease,
    LeaseHeld,
    LeaseLost,
    Leases,
    round_lease_name,
)
from .pollstate import get_json, put_json
from .rounds import Attention, IllegalRoundTransition, Rounds
from .sanitize import is_valid_id
from .store import Store, StoreCorrupt, StoreError

__all__ = [
    "Applied",
    "Closer",
    "Decision",
    "Settlement",
    "apply_pr_read",
    "decide",
]

_ROUND_SQL: Final = (
    "SELECT id, item_id, n, state, rev, head_sha, base_ref, stale_reason, attempt, job_id, run_id"
    " FROM rounds WHERE id = ?"
)
_ACTIVE_OF_PR: Final = (
    "SELECT r.id FROM rounds r JOIN items i ON i.id = r.item_id WHERE i.pr_id = ?"
    " AND r.state IN ('queued', 'drafted', 'stale') ORDER BY r.created_at, r.id"
)
_STALE_SENT: Final = (
    "SELECT 1 FROM events WHERE hook = 'post-attention' AND round_id = ?"
    " AND json_extract(data, '$.reason') = 'stale' LIMIT 1"
)
_META_GET: Final = "SELECT value FROM meta WHERE key = ?"
_ROUND_PR_SQL: Final = "SELECT i.pr FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?"
_RUN_LIVE: Final = frozenset({"running", "escalated"})
_JOB_ENDED: Final = frozenset({"done", "failed", "canceled"})
_JOB_QUEUED: Final = frozenset({"queued", "starting"})
_ENDED: Final = frozenset({"closed", "rejected"})  # the rounds whose jobs and runs are settled
_BUSY: Final = (CasLost, LeaseHeld, LeaseLost, ItemCasLost, IllegalRoundTransition)


# --- staleness --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """What one PR read means for one round: ``stale`` (to ``to``/``reason``), ``restore`` or
    ``refresh`` (a queued round's head)."""

    kind: str
    cause: str | None = None
    reason: str | None = None


def decide(
    state: str,
    anchor_head: str | None,
    anchor_base: str | None,
    live_head: str | None,
    live_base: str | None,
) -> Decision | None:
    """The pure rule (see the module docstring). Facts are the stored anchor and the live PR."""
    if state == "drafted":
        head_moved = live_head is not None and live_head != anchor_head
        base_moved = live_base is not None and anchor_base is not None and live_base != anchor_base
        if base_moved:
            return Decision("stale", "base_moved", "retargeted")
        if head_moved:
            return Decision("stale", "head_moved", "stale_head")
        return None
    if state == "stale":
        same_head = live_head is not None and anchor_head is not None and live_head == anchor_head
        same_base = anchor_base is None or (live_base is not None and live_base == anchor_base)
        return Decision("restore", "anchor_restored") if same_head and same_base else None
    if state == "queued":
        head_differs = live_head is not None and live_head != anchor_head
        base_differs = live_base is not None and live_base != anchor_base
        if head_differs or base_differs:
            return Decision("refresh")
    return None


@dataclass(frozen=True)
class Applied:
    """One round the read changed (``kind``: ``stale``, ``restored``, ``refreshed``) or could not
    be touched (``busy``: its lease or compare-and-set was lost, or the store failed on it
    (``reason`` ``store_error``); the next cycle looks again)."""

    round_id: str
    kind: str
    reason: str | None = None


def apply_pr_read(store: Store, leases: Leases, rounds: Rounds, read: PrRead) -> list[Applied]:
    """Apply one successful read of an **open** pull request to its rounds. A read of a closed or
    merged PR is not staleness: it goes through ``Items.record_pr_read``."""
    if read.state != "open":
        raise ValueError("staleness applies to an open pull request")
    out: list[Applied] = []
    for (round_id,) in store.conn.execute(_ACTIVE_OF_PR, (read.pr_id,)).fetchall():
        try:
            lease = leases.acquire(round_lease_name(round_id))
        except LeaseHeld:
            out.append(Applied(round_id, "busy", "lease_held"))
            continue
        except StoreError:  # a damaged lease row: this round only, the next PR is still read
            out.append(Applied(round_id, "busy", "store_error"))
            continue
        try:
            applied = _apply_one(store, leases, rounds, lease, round_id, read)
        except _BUSY:
            applied = Applied(round_id, "busy", "cas_lost")
        except StoreError:
            applied = Applied(round_id, "busy", "store_error")
        finally:
            leases.release(lease)
        if applied is not None:
            out.append(applied)
    return out


def _apply_one(
    store: Store, leases: Leases, rounds: Rounds, lease: Lease, round_id: str, read: PrRead
) -> Applied | None:
    found = store.conn.execute(_ROUND_SQL, (round_id,)).fetchone()
    if found is None:
        return None
    _id, _item, _n, state, rev, head, base, _sr, _at, _job, _run = found
    decision = decide(state, head, base, read.head_sha, read.base_ref)
    if decision is None:
        return None
    if decision.kind == "refresh":
        updates: dict[str, str | int | None] = {}
        if read.head_sha is not None and read.head_sha != head:
            updates["head_sha"] = read.head_sha
        if read.base_ref is not None and read.base_ref != base:
            updates["base_ref"] = read.base_ref
        leases.commit_round(
            round_id, expected_rev=rev, expected_state="queued", updates=updates, lease=lease
        )
        return Applied(round_id, "refreshed")
    if decision.kind == "restore":
        rounds.transition(
            round_id,
            "drafted",
            "anchor_restored",
            expect_state="stale",
            expect_rev=rev,
            lease=lease,
        )
        return Applied(round_id, "restored")
    assert decision.cause is not None and decision.reason is not None
    with store.transaction():
        rounds.transition(
            round_id,
            "stale",
            decision.cause,
            expect_state="drafted",
            expect_rev=rev,
            updates={"stale_reason": decision.reason, "stale_head_sha": read.head_sha},
            lease=lease,
        )
        # Once per round, no reset (Attention reasons): a stale -> drafted -> stale round does
        # not fire again. The row commits with the transition, so a crash cannot lose it.
        if store.conn.execute(_STALE_SENT, (round_id,)).fetchone() is None:
            enqueue_attention(
                store, Attention("stale", "round", round_id, {"stale_reason": decision.reason})
            )
    return Applied(round_id, "stale", decision.reason)


# --- closure ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settlement:
    """``status``: ``settled`` (nothing live is left; removed from the list), ``pending`` (kept,
    ``detail`` says why), ``busy`` (another process holds the round's lease), ``dropped`` (not a
    closed round of this store: nothing is cancelled for it)."""

    round_id: str
    status: str
    detail: str | None = None
    # What this settlement itself did (``reject`` reports them): a live run cancelled, a held job
    # resolved ``canceled``, a queued or starting job cancelled.
    run_canceled: bool = False
    job_resolved: bool = False
    job_canceled: bool = False


class _Pending(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class _Row:
    id: str
    item_id: str
    n: int
    attempt: int
    job_id: str | None
    run_id: str | None
    pr: str


def _doc(text: str) -> dict[str, Any] | None:
    try:
        doc = json.loads(text) if text.strip() else None
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


class Closer:
    """Settles the jobs and runs of closed rounds. One per command; cheap."""

    def __init__(
        self,
        store: Store,
        leases: Leases,
        settings: LaunchSettings,
        *,
        heartbeat_interval: float | None = None,
        actor: str = ACTOR,
    ) -> None:
        self.store = store
        self.leases = leases
        self.settings = settings
        self._interval = heartbeat_interval
        self.actor = actor  # the ``--actor`` of every cancel and resolve (``reject``: the human)

    # -- public ----------------------------------------------------------------------------

    def pending(self) -> list[str]:
        found = self.store.conn.execute(_META_GET, (CLOSURE_PENDING_KEY,)).fetchone()
        if found is None:
            return []
        try:
            doc = json.loads(found[0])
        except (ValueError, TypeError, RecursionError):
            doc = None
        if not isinstance(doc, dict):  # present but damaged: never read as "nothing to settle"
            raise StoreCorrupt(f"the {CLOSURE_PENDING_KEY} meta value is damaged")
        return sorted(k for k in doc if is_valid_id("round_id", k))

    def settle(
        self,
        *,
        should_stop: Callable[[], bool] | None = None,
        only: Collection[str] | None = None,
    ) -> list[Settlement]:
        """Settle every pending closure (those in ``only`` when given); never raises for one
        round's trouble."""
        out: list[Settlement] = []
        for round_id in self.pending():
            if only is not None and round_id not in only:
                continue
            if should_stop is not None and should_stop():
                break
            out.append(self.settle_round(round_id))
        return out

    def settle_round(self, round_id: str) -> Settlement:
        try:
            lease = self.leases.acquire(round_lease_name(round_id))
        except LeaseHeld:
            return Settlement(round_id, "busy", "lease_held")
        cancel = threading.Event()
        beat = self._beat(lease, cancel)
        try:
            return self._settle_held(round_id, lease, cancel)
        except _Pending as pending:
            return Settlement(round_id, "pending", pending.detail)
        except _BUSY:
            return Settlement(round_id, "busy", "lease_lost")
        except StoreError:
            return Settlement(round_id, "pending", "store_error")
        finally:
            beat.stop()
            self.leases.release(lease)

    def _beat(self, lease: Lease, cancel: threading.Event) -> Heartbeat:
        root = self.store.root
        ttl = self.leases.ttl
        leases = self.leases

        def open_leases() -> Leases:
            return Leases(Store.open(root), clock=leases.clock, platform=leases.platform, ttl=ttl)

        beat = Heartbeat(
            open_leases,
            lease,
            interval=self._interval or min(HEARTBEAT_SECONDS, ttl / 2),
            on_lost=lambda _error: cancel.set(),
            clock=leases.clock,
            close_when_done=True,
        )
        beat.start()
        return beat

    # -- one round -------------------------------------------------------------------------

    def _load(self, round_id: str) -> _Row | None:
        found = self.store.conn.execute(_ROUND_SQL, (round_id,)).fetchone()
        if found is None or found[3] not in _ENDED:
            return None  # never cancel for a round that is neither closed nor rejected
        owner = self.store.conn.execute(_ROUND_PR_SQL, (round_id,)).fetchone()
        if owner is None:
            return None
        return _Row(found[0], found[1], found[2], found[8], found[9], found[10], owner[0])

    def _settle_held(self, round_id: str, lease: Lease, cancel: threading.Event) -> Settlement:
        row = self._load(round_id)
        if row is None:
            self._forget(round_id, lease)
            return Settlement(round_id, "dropped", "not_closed")
        job_ids = self._job_ids(row, lease, cancel)
        jobs = [self._job(j, lease, cancel) for j in job_ids]
        runs_live, run_canceled = self._runs(row, lease, cancel)
        for state in jobs:
            if state == "running" and not runs_live:
                # a running job with no run yet: its run appears later and is cancelled then
                raise _Pending("job_running_no_run")
        self._forget(round_id, lease)
        return Settlement(
            round_id,
            "settled",
            run_canceled=run_canceled,
            job_resolved="resolved" in jobs,
            job_canceled="canceled" in jobs,
        )

    def _forget(self, round_id: str, lease: Lease) -> None:
        with self.store.transaction():
            self.leases.ensure_held(lease)
            conn = self.store.conn
            for key in (CLOSURE_PENDING_KEY, CANCEL_PENDING_KEY):
                doc = get_json(conn, key)
                if isinstance(doc, dict) and round_id in doc:
                    del doc[round_id]
                    put_json(conn, key, doc, self.store.now())

    # -- tools -----------------------------------------------------------------------------

    def _call(
        self, lease: Lease, cancel: threading.Event, which: str, args: list[str]
    ) -> gateway.Result:
        self.leases.ensure_held(lease)  # the fence: nothing is sent once the lease is gone
        if cancel.is_set():
            raise _Pending("lease_lost")
        s = self.settings
        try:
            ensure_jobs_dir(s.jobs_dir)
        except StoreError as error:
            raise _Pending("jobs_dir_unusable") from error
        try:
            if which == "jobsctl":
                res = gateway.jobsctl(s.jobsctl_cmd, args, cwd=s.jobs_dir, cancel=cancel)
            else:
                res = gateway.review_run(s.review_run_cmd, args, cwd=s.jobs_dir, cancel=cancel)
        except gateway.GatewayRefusal as error:
            raise _Pending("gateway_refused") from error
        if res.outcome is gateway.Outcome.NOT_FOUND:
            raise _Pending("tool_missing")
        if res.outcome is not gateway.Outcome.EXITED:
            raise _Pending(f"call_{res.outcome.value}")
        return res

    def _job_ids(self, row: _Row, lease: Lease, cancel: threading.Event) -> list[str]:
        ids: list[str] = []
        if row.job_id is not None:
            ids.append(row.job_id)
        pending = get_json(self.store.conn, CANCEL_PENDING_KEY)
        left = pending.get(row.id) if isinstance(pending, dict) else None
        if isinstance(left, str) and left not in ids:
            ids.append(left)
        if row.job_id is None and self._jobsctl_wanted():
            key = f"review:{row.id}:{row.attempt + 1}"
            res = self._call(
                lease, cancel, "jobsctl", ["show", "--unique-key", key, "--no-output", "--json"]
            )
            if res.returncode != 10:
                doc = _doc(res.stdout) if res.ok else None
                if doc is None or not is_valid_id("job_id", doc.get("id")):
                    raise _Pending("job_lookup_failed")
                labels = doc.get("labels")
                mine = {
                    "owner=review-watch",
                    f"rw-item={row.item_id}",
                    f"rw-round={row.n}",
                    f"pr={row.pr}",
                }
                if doc.get("unique_key") != key or not isinstance(labels, list):
                    raise _Pending("job_lookup_invalid")
                if mine <= set(labels) and str(doc["id"]) not in ids:
                    ids.append(str(doc["id"]))
        return [i for i in ids if is_valid_id("job_id", i)]

    def _jobsctl_wanted(self) -> bool:
        mode = self.settings.use_jobsctl
        if mode == "auto":
            return shutil.which(self.settings.jobsctl_cmd[0]) is not None
        return mode is True

    def _job(self, job_id: str, lease: Lease, cancel: threading.Event) -> str:
        """Cancel one job. Returns what happened: ``canceled`` (a queued job cancelled now),
        ``resolved`` (a held job resolved ``canceled`` now), ``ended`` (it was over already),
        ``gone`` or ``running`` (left to its run)."""
        for _ in range(2):  # a cancel refused as ``live`` means it started: read it again
            shown = self._call(lease, cancel, "jobsctl", ["show", job_id, "--no-output", "--json"])
            if shown.returncode == 10:
                return "gone"
            doc = _doc(shown.stdout) if shown.ok else None
            status = doc.get("status") if doc is not None else None
            if not isinstance(status, str):
                raise _Pending("job_unreadable")
            if status in _JOB_ENDED:
                return "ended"
            if status == "running":
                return "running"
            if status in _JOB_QUEUED:
                res = self._call(
                    lease, cancel, "jobsctl", ["cancel", job_id, "--json", "--actor", self.actor]
                )
                if res.ok or res.returncode == 10:
                    return "canceled"
                if res.returncode == 20:
                    continue
                raise _Pending("job_cancel_failed")
            if status == "held":
                res = self._call(
                    lease,
                    cancel,
                    "jobsctl",
                    ["resolve", job_id, "--as", "canceled", "--json", "--actor", self.actor],
                )
                if res.ok or res.returncode == 10:
                    return "resolved"
                if res.returncode == 20 and _refusal_reason(res.stdout) == "not_held":
                    continue
                raise _Pending("job_resolve_failed")
            raise _Pending("job_status_unknown")
        raise _Pending("job_cancel_refused")

    def _runs(self, row: _Row, lease: Lease, cancel: threading.Event) -> tuple[bool, bool]:
        """Cancel the round's live runs; ``(found_live, canceled)``: a live run was found (and
        cancelled), and some ``cancel`` call landed on a run that still existed."""
        mine, number = f"rw-item={row.item_id}", f"rw-round={row.n}"
        res = self._call(
            lease, cancel, "review-run", ["list", "--label", mine, "--label", number, "--json"]
        )
        doc = _doc(res.stdout) if res.ok else None
        runs = doc.get("runs") if doc is not None else None
        if not isinstance(runs, list):
            raise _Pending("run_lookup_failed")
        seen: set[str] = set()
        found_live = False
        canceled = False
        for r in runs:
            labels = r.get("labels") if isinstance(r, dict) else None
            if (
                not isinstance(r, dict)
                or not is_valid_id("run_id", r.get("run_id"))
                or not isinstance(labels, list)
                or mine not in labels
                or number not in labels
            ):
                raise _Pending("run_lookup_invalid")
            if "pr" in r and r["pr"] != row.pr:
                continue  # a run of another pull request with the same labels is not ours
            seen.add(r["run_id"])
            state = r.get("state")
            if state in _RUN_LIVE:
                found_live = True
                self._cancel_run(r["run_id"], lease, cancel)
                canceled = True
            elif state not in ("done", "failed"):
                raise _Pending("run_state_unknown")
        if row.run_id is not None and row.run_id not in seen and is_valid_id("run_id", row.run_id):
            canceled = self._cancel_run(row.run_id, lease, cancel) or canceled
        if doc is not None and doc.get("truncated") is True:
            raise _Pending("run_lookup_truncated")
        return found_live, canceled

    def _cancel_run(self, run_id: str, lease: Lease, cancel: threading.Event) -> bool:
        """Cancel one run; True when the answer records this cancel request on the run."""
        res = self._call(
            lease, cancel, "review-run", ["cancel", run_id, "--json", "--actor", self.actor]
        )
        if res.returncode == 10:  # the run is gone
            return False
        if not res.ok:
            raise _Pending("run_cancel_failed")
        doc = _doc(res.stdout)
        run = doc.get("run") if doc is not None else None
        if not isinstance(run, dict) or not _cancel_landed(run):
            # exit 0 is not proof: a runner that outlives cancel's wait leaves the run running
            raise _Pending("run_cancel_unconfirmed")
        return run.get("cancel_requested_at") is not None


def _cancel_landed(run: dict[str, Any]) -> bool:
    """The run ended, the cancel is recorded on it, or it is finishing on its own (``finalize``
    is only waited for by cancel)."""
    return (
        run.get("state") in ("done", "failed")
        or run.get("cancel_requested_at") is not None
        or run.get("phase") == "finalize"
    )


def _refusal_reason(text: str) -> str | None:
    doc = _doc(text)
    error = doc.get("error") if doc is not None else None
    source = error if isinstance(error, dict) else doc
    reason = source.get("reason") if isinstance(source, dict) else None
    return reason if isinstance(reason, str) else None
