"""The revert detector: a budgeted step of a full ``poll`` (issue #44, design D-27).

For a merged pull request P whose approve gate said ``allow`` at the head that merged, the step
looks for a merged pull request R that reverted it and, on strong evidence, files
``gatectl outcome <decision id> disagree --signal revert --actor auto:review-watch`` once per
decision id. The rules are the interface section Revert detector; in short, all of these hold in
one check, each read live from forgectl:

1. P is merged (``merged_at``, ``merged_head_sha``, ``merge_commit_sha``);
2. R is in the merged listing of P's repository, has P's ``repo_id`` and another ``pr_id``, and its
   title is exactly ``Revert "`` + P's title + ``"`` (titles only *select* candidates);
3. R is merged into the same base, after P and within ``revert.window``, with a merge commit;
4. ``compare`` says R's merge commit is ``ahead`` of P's;
5. R's diff is the exact inverse of P's (``revertdiff``);
6. R was merged at least ``revert.settle`` ago, the listing is complete, and no merged PR reverts R.

Every doubt files nothing: a failed, cut or unparsable read, a missing gatectl, the deadline.
Titles and diffs are compared in memory and are never stored, logged, audited or passed in argv.
The decisions that get the outcome are the approve gate's ``allow`` (enforced or shadow, no
warning) at exactly the merged head; the once-only memory is the gate record's ``revert_outcome``
(written before each call, at most three calls), and the watch row (``revert_watches``) holds the
state of the search. The step runs under the ``poll`` lease; the rows are written by
compare-and-set.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NoReturn, TypeGuard

from . import audit, discover, gateway, outcomes, revertdiff
from .config import LoadedConfig, parse_duration
from .discover import CycleHealth, HostFailure, MergedItem, MergedListing, MergedRead
from .errors import CliError
from .store import (
    Store,
    StoreError,
    StoreInputError,
    format_utc,
    get_revert_watch,
    put_revert_watch,
)

MAX_CANDIDATES: Final = 3  # revert PRs checked per pull request and check
MAX_ATTEMPTS: Final = 3  # gatectl calls per decision id
STATES: Final = ("watching", "found", "filed", "expired", "ineligible")
_FINAL_STATES: Final = ("filed", "expired", "ineligible")
_SHA40: Final = re.compile(r"[0-9a-f]{40}")
_DECISION_ID: Final = re.compile(r"gd-[a-z2-7]{12}")
_TS: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_RO_KEYS: Final = frozenset({"state", "attempts", "revert_pr", "changed", "at"})
_RO_STATES: Final = frozenset({"filing", "filed", "failed", "not_found"})

_NEWEST_ITEM: Final = (
    "SELECT id, pr FROM items WHERE pr_id = ? ORDER BY created_at DESC, id DESC LIMIT 1"
)
_DUE_ROWS: Final = (
    "SELECT pr_id, coalesce(next_check_at, '') FROM revert_watches"
    " WHERE (state IN ('watching', 'found') OR state NOT IN"
    " ('watching', 'found', 'filed', 'expired', 'ineligible'))"
    " AND (next_check_at IS NULL OR next_check_at <= ?)"
)
_REREAD_ROWS: Final = (
    "SELECT w.pr_id, coalesce(w.next_check_at, '') FROM revert_watches w"
    " WHERE w.state = 'ineligible' AND w.reason = 'not_merged'"
    " AND (w.next_check_at IS NULL OR w.next_check_at <= ?)"
    " AND EXISTS (SELECT 1 FROM items i WHERE i.pr_id = w.pr_id AND i.updated_at > w.updated_at)"
)
_NEW_CANDIDATES: Final = (
    "SELECT DISTINCT i.pr_id FROM items i JOIN rounds r ON r.item_id = i.id"
    " WHERE i.state = 'closed' AND i.updated_at >= ? AND r.gate_records LIKE '%approve_gate%'"
    " AND NOT EXISTS (SELECT 1 FROM revert_watches w WHERE w.pr_id = i.pr_id)"
)
_PR_ROUNDS: Final = (
    "SELECT r.id, r.item_id, r.head_sha, r.reanchored, r.gate_records FROM rounds r"
    " JOIN items i ON i.id = r.item_id WHERE i.pr_id = ? ORDER BY r.id"
)
_REVISION_ONE: Final = "SELECT blob FROM revisions WHERE round_id = ? AND n = 1"


@dataclass
class Report:
    """What one cycle's step did: pull requests checked and decisions filed."""

    checked: int = 0
    filed: int = 0
    deferred: bool = False  # the deadline or a lost lease stopped it early


@dataclass(frozen=True)
class Decision:
    """One approve-gate ``allow`` that may get the outcome."""

    round_id: str
    item_id: str
    decision_id: str
    state: str  # none, filing, filed, failed, not_found
    attempts: int
    record: Mapping[str, Any] = field(repr=False)

    @property
    def final(self) -> bool:
        return self.state in outcomes.FINAL_REVERT_STATES

    @property
    def revert_outcome(self) -> Mapping[str, Any] | None:
        found = self.record.get("revert_outcome")
        return found if isinstance(found, dict) else None


@dataclass
class _Target:
    pr_id: str
    pr: str
    repo: str
    host: str
    item_id: str
    row: dict[str, Any] | None  # a valid watch row
    rev: int | None  # the revision of the stored row, valid or damaged (None: no row)
    warned: bool = False


@dataclass(frozen=True)
class _Revert:
    pr: str
    merged_at: datetime
    merge_commit_sha: str
    title: str = field(repr=False)


def _ro_view(record: Mapping[str, Any]) -> tuple[str, int]:
    """(state, attempts) of a record's ``revert_outcome``: ``none`` when absent; a field of any
    other shape counts as ``failed`` (final: nothing is ever called on a doubt)."""
    if "revert_outcome" not in record or record["revert_outcome"] is None:
        return "none", 0
    ro = record["revert_outcome"]
    if (
        not isinstance(ro, dict)
        or set(ro) != _RO_KEYS
        or not isinstance(ro["state"], str)
        or ro["state"] not in _RO_STATES
        or type(ro["attempts"]) is not int
        or not 0 <= ro["attempts"] <= MAX_ATTEMPTS
    ):
        return "failed", MAX_ATTEMPTS
    return str(ro["state"]), int(ro["attempts"])


def _record_ok(rec: object) -> TypeGuard[dict[str, Any]]:
    """The approve gate record is an unflagged ``allow`` with a decision id (enforced or shadow)."""
    if not isinstance(rec, dict):
        return False
    ident = rec.get("decision_id")
    return (
        isinstance(ident, str)
        and _DECISION_ID.fullmatch(ident) is not None
        and rec.get("decision") == "allow"
        and rec.get("state") in ("enforced", "shadow")
        and rec.get("error") is None
        and rec.get("warnings") == []
    )


def gatectl_found(cmd: Sequence[str]) -> bool:
    """True when the configured gatectl command can be looked up at all (a missing program files
    nothing, spends nothing and costs no forgectl read)."""
    if not cmd:
        return False
    path = gateway.inherited_env().get("PATH")
    return shutil.which(cmd[0], path=path) is not None


class Detector:
    """One cycle's revert step (see the module docstring). ``guard`` raises when the poll lease is
    no longer held; ``lost`` raises the cycle's lost-lease error for a cancelled step."""

    def __init__(
        self,
        *,
        store: Store,
        loaded: LoadedConfig,
        health: CycleHealth,
        cancel: threading.Event,
        guard: Callable[[], None],
        lost: Callable[[], NoReturn],
        epoch: Callable[[], float],
    ) -> None:
        self.store = store
        self.loaded = loaded
        self.settings = loaded.settings
        self.cfg = loaded.settings.revert
        self.health = health
        self.cancel = cancel
        self.guard = guard
        self.lost = lost
        self.epoch = epoch
        self.report = Report()
        self._listings: dict[str, MergedListing | HostFailure] = {}
        self._now = datetime.now(UTC)

    # -- the step ------------------------------------------------------------------------------

    def run(self, repo: str | None = None) -> Report:
        if not self.cfg.enabled:
            return self.report
        self._now = datetime.fromtimestamp(self.epoch(), UTC)
        wanted = None if repo is None else discover.ascii_lower(repo)
        have_gatectl = gatectl_found(self.settings.gatectl_cmd)
        read: list[tuple[_Target, MergedRead]] = []
        for target in self._select(wanted):
            if self.report.checked >= self.cfg.max_checks:
                break
            if not self._go():
                break
            if target.host not in self.settings.hosts or self.health.skipped(target.host):
                continue
            if target.row is not None and target.row["state"] == "found" and not have_gatectl:
                continue  # nothing could be filed: no read is spent on it
            self.report.checked += 1
            with self._guarded(target):
                got = discover.fetch_merged_read(
                    self.settings.forgectl_cmd, target.pr, target.pr_id,
                    health=self.health, cancel=self.cancel,
                )  # fmt: skip
                if isinstance(got, HostFailure):
                    self._cancelled(got)
                    self._failed(target, got.code)
                    continue
                read.append((target, got))
        pending: list[tuple[_Target, MergedRead, list[Decision]]] = []
        for target, got in read:
            if not self._go():
                break
            with self._guarded(target):
                ready = self._settle(target, got)
                if ready is not None:
                    pending.append((target, got, ready))
        since: dict[str, datetime] = {}
        for target, got, _ in pending:
            assert got.merged_at is not None
            repo_key = target.repo
            since[repo_key] = min(since.get(repo_key, got.merged_at), got.merged_at)
        for target, got, decisions in pending:
            if not self._go():
                break
            if self.health.skipped(target.host):
                continue
            with self._guarded(target):
                self._evaluate(target, got, decisions, since[target.repo], have_gatectl)
        return self.report

    @contextlib.contextmanager
    def _guarded(self, target: _Target) -> Iterator[None]:
        """Work on one pull request. Any unexpected failure (data from a host that broke an
        assumption) becomes the warning ``internal`` and the normal failed-read stamp, so the
        other pull requests are still served and the same one is not selected first for ever. A
        store failure and a lost lease are not swallowed."""
        try:
            yield
        except (CliError, StoreError):
            raise
        except Exception:  # noqa: BLE001 - fail closed on whatever a host's data provoked
            self._warn(target, "internal")
            with contextlib.suppress(ValueError, TypeError, OverflowError, KeyError):
                self._save(
                    target, None, next_check_at=self._later(), last_error="internal", count=1
                )

    def _go(self) -> bool:
        """False once the step must stop (deadline); a cancelled step raises the lost lease."""
        if self.cancel.is_set():
            self.guard()
            self.lost()
        self.guard()
        if self.health.expired():
            self.report.deferred = True
            return False
        return True

    def _cancelled(self, failure: HostFailure) -> None:
        if failure.cancelled:
            self.guard()
            self.lost()

    # -- selection -----------------------------------------------------------------------------

    def _select(self, wanted: str | None) -> list[_Target]:
        conn = self.store.conn
        now = format_utc(self._now)
        horizon = format_utc(
            self._now
            - timedelta(seconds=parse_duration(self.cfg.window))
            - timedelta(seconds=parse_duration(self.cfg.settle))
        )
        ids: dict[str, str] = {}
        for pr_id, due in (*conn.execute(_DUE_ROWS, (now,)), *conn.execute(_REREAD_ROWS, (now,))):
            ids[pr_id] = due
        for (pr_id,) in conn.execute(_NEW_CANDIDATES, (horizon,)):
            if pr_id not in ids and self._possible(pr_id):
                ids[pr_id] = ""
        targets: list[_Target] = []
        for pr_id in ids:
            made = self._target(pr_id, wanted)
            if made is not None:
                targets.append(made)
        targets.sort(key=lambda t: (ids[t.pr_id], t.pr))
        return targets

    def _possible(self, pr_id: str) -> bool:
        """A closed item of the pull request has an approve gate record that could be eligible."""
        return bool(self._decisions(pr_id, None))

    def _target(self, pr_id: str, wanted: str | None) -> _Target | None:
        found = self.store.conn.execute(_NEWEST_ITEM, (pr_id,)).fetchone()
        if found is None:
            return None
        item_id, pr = found
        repo = pr.rpartition("#")[0]
        if wanted is not None and discover.ascii_lower(repo) != wanted:
            return None
        row, rev = self._load(pr_id)
        return _Target(pr_id, pr, repo, pr.split("/", 1)[0], item_id, row, rev)

    def _load(self, pr_id: str) -> tuple[dict[str, Any] | None, int | None]:
        """The stored watch row and its revision. A row outside the grammar (a state, a sha, a
        count) is treated as absent but keeps its revision, so the check overwrites it."""
        row = get_revert_watch(self.store.conn, pr_id)
        if row is None:
            return None, None
        rev = row["rev"]
        try:
            if row["state"] not in STATES:
                raise ValueError("state")
            for column in ("merged_head_sha", "merge_commit_sha", "revert_merge_commit_sha"):
                if row[column] is not None and _SHA40.fullmatch(row[column]) is None:
                    raise ValueError(column)
            if row["state"] == "found" and (
                row["revert_pr"] is None or row["revert_merge_commit_sha"] is None
            ):
                raise ValueError("found")
            if type(row["checks"]) is not int or row["checks"] < 0:
                raise ValueError("checks")
            for column in ("merged_at", "found_at", "next_check_at"):
                if row[column] is not None:
                    datetime.strptime(row[column], _TS)
        except (ValueError, TypeError):
            return None, int(rev)
        return row, int(rev)

    # -- decisions -----------------------------------------------------------------------------

    def _decisions(self, pr_id: str, merged_head: str | None) -> list[Decision]:
        """The approve gate ``allow`` decisions of the pull request's rounds that may get the
        outcome. With ``merged_head`` only those whose round was gated at exactly that head (the
        round's anchor, revision 1's anchor, and no re-anchoring); without it, the records that
        could be eligible at some head."""
        out: list[Decision] = []
        for round_id, item_id, head, reanchored, raw in self.store.conn.execute(
            _PR_ROUNDS, (pr_id,)
        ).fetchall():
            try:  # one damaged row is skipped, never fatal to the step
                records = json.loads(raw) if raw else None
                rec = records.get("approve_gate") if isinstance(records, dict) else None
                if not _record_ok(rec) or reanchored:
                    continue
                if merged_head is not None and not self._gated_at(round_id, head, merged_head):
                    continue
                state, attempts = _ro_view(rec)
                out.append(
                    Decision(round_id, item_id, str(rec["decision_id"]), state, attempts, rec)
                )
            except (ValueError, TypeError, KeyError, RecursionError, AttributeError):
                continue
        return out

    def _gated_at(self, round_id: str, head: object, merged_head: str) -> bool:
        if head != merged_head:
            return False
        found = self.store.conn.execute(_REVISION_ONE, (round_id,)).fetchone()
        if found is None or found[0] is None:
            return False
        try:
            doc = json.loads(bytes(found[0]).decode("utf-8"))
        except (ValueError, RecursionError):
            return False
        anchor = doc.get("anchor") if isinstance(doc, dict) else None
        return isinstance(anchor, dict) and anchor.get("head_sha") == merged_head

    # -- rows ----------------------------------------------------------------------------------

    def _values(self, target: _Target, **changes: Any) -> dict[str, Any]:
        row = target.row
        values: dict[str, Any] = {
            "item_id": target.item_id, "repo": target.repo, "pr": target.pr,
            "state": "watching", "reason": None, "merged_at": None, "merged_head_sha": None,
            "merge_commit_sha": None, "revert_pr": None, "revert_merge_commit_sha": None,
            "found_at": None, "checks": 0, "next_check_at": None, "last_error": None,
        }  # fmt: skip
        if row is not None:
            for column in values:
                values[column] = row[column]
        values.update(item_id=target.item_id, repo=target.repo, pr=target.pr)
        values.update(changes)
        return values

    def _save(self, target: _Target, event: str | None, **changes: Any) -> bool:
        """Write the row by compare-and-set; ``event`` is the ``reason`` of the ``revert_watch``
        log event written when the state changes (None: no event). False when another writer got
        there first or the row was refused (nothing is changed then)."""
        self.guard()
        old = target.row
        count = int(changes.pop("count", 0))
        values = self._values(target, **changes)
        values["checks"] = int(values["checks"]) + count
        try:
            landed = put_revert_watch(self.store, target.pr_id, values, expected_rev=target.rev)
        except StoreInputError:
            return False
        if not landed:
            return False
        fresh, rev = self._load(target.pr_id)
        target.row, target.rev = fresh, rev
        became_watched = (
            values["state"] == "watching" and values["merged_at"] is not None
            and (old is None or old["merged_at"] is None)
        )  # fmt: skip
        if event is not None and (old is None or old["state"] != values["state"] or became_watched):
            self._event(target, old["state"] if old is not None else None, values, event)
        return True

    def _event(
        self, target: _Target, previous: str | None, values: Mapping[str, Any], reason: str
    ) -> None:
        data: dict[str, Any] = {
            "item": target.item_id, "pr": target.pr, "from": previous, "to": values["state"],
            "reason": reason, "checks": values["checks"],
        }  # fmt: skip
        if values["revert_pr"] is not None:
            data["revert_pr"] = values["revert_pr"]
        with contextlib.suppress(StoreError):
            self.store.append_event(target.item_id, "revert_watch", data, level="info")

    def _warn(self, target: _Target, code: str) -> None:
        """One ``revert_check_failed`` warning per pull request and check (a code, never text)."""
        if target.warned:
            return
        target.warned = True
        data = {"code": "revert_check_failed", "key": code, "pr": target.pr}
        with contextlib.suppress(StoreError):
            self.store.append_event(target.item_id, "warning", data, level="warn")

    def _later(self, seconds: float | None = None) -> str:
        delta = parse_duration(self.cfg.interval) if seconds is None else seconds
        return format_utc(self._now + timedelta(seconds=delta))

    def _failed(self, target: _Target, code: str) -> None:
        """A check that could not decide: a warning, the next check an interval away, and
        nothing else changes (nothing is filed)."""
        self._warn(target, code)
        self._save(target, None, next_check_at=self._later(), last_error=code, count=1)

    # -- the check -----------------------------------------------------------------------------

    def _settle(self, target: _Target, got: MergedRead) -> list[Decision] | None:
        """Decide what P's own read decides (not merged, no decision, expired, all filed). The
        pending decisions of a pull request still to be searched, else None."""
        later = self._later()
        if got.state != "merged":
            self._save(target, "not_merged", state="ineligible", reason="not_merged",
                       merged_at=None, merged_head_sha=None, merge_commit_sha=None,
                       revert_pr=None, revert_merge_commit_sha=None, found_at=None,
                       next_check_at=later, last_error=None, count=1)  # fmt: skip
            return None
        assert got.merged_at is not None
        merged = {
            "merged_at": format_utc(got.merged_at), "merged_head_sha": got.merged_head_sha,
            "merge_commit_sha": got.merge_commit_sha,
        }  # fmt: skip
        decisions = self._decisions(target.pr_id, got.merged_head_sha)
        if not decisions:
            self._save(target, "no_decision", state="ineligible", reason="no_decision",
                       next_check_at=None, last_error=None, count=1, **merged)  # fmt: skip
            return None
        if all(d.final for d in decisions):
            self._save(target, "filed", state="filed", reason="filed", next_check_at=None,
                       last_error=None, count=1, **merged)  # fmt: skip
            return None
        limit = got.merged_at + timedelta(
            seconds=parse_duration(self.cfg.window) + parse_duration(self.cfg.settle)
        )
        row = target.row
        if row is not None and row["state"] == "found" and row["found_at"] is not None:
            # a found row is not kept for ever by an unfinishable filing (a listing that stays cut)
            found_at = datetime.strptime(row["found_at"], _TS).replace(tzinfo=UTC)
            limit = found_at + timedelta(seconds=parse_duration(self.cfg.window))
        if self._now > limit:
            self._save(target, "expired", state="expired", reason="expired", next_check_at=None,
                       last_error=None, count=1, **merged)  # fmt: skip
            return None
        if target.row is None or target.row["state"] not in ("watching", "found"):
            if not self._save(target, "merged", state="watching", reason="merged",
                              next_check_at=later, last_error=None, count=1, **merged):  # fmt: skip
                return None
        else:
            if not self._save(target, None, reason=target.row["reason"],
                              next_check_at=later, last_error=None, count=1, **merged):  # fmt: skip
                return None
        return [d for d in decisions if not d.final]

    def _listing(self, target: _Target, since: datetime) -> MergedListing | HostFailure:
        key = target.repo
        if key not in self._listings:
            got = discover.list_merged(
                self.settings.forgectl_cmd, target.repo, since,
                health=self.health, cancel=self.cancel,
            )  # fmt: skip
            if isinstance(got, HostFailure):
                self._cancelled(got)
            self._listings[key] = got
        return self._listings[key]

    def _evaluate(
        self,
        target: _Target,
        got: MergedRead,
        decisions: list[Decision],
        since: datetime,
        have_gatectl: bool,
    ) -> None:
        assert got.merged_at is not None and got.title is not None
        listing = self._listing(target, since)
        if isinstance(listing, HostFailure):
            self._failed_keep(target, listing.code)
            return
        wanted_title = f'Revert "{got.title}"'
        cands = sorted(
            (
                i for i in listing.items
                if i.pr_id != target.pr_id and i.repo_id == got.repo_id and i.title == wanted_title
            ),
            key=lambda i: (i.updated_at, i.pr),
        )[:MAX_CANDIDATES]  # fmt: skip
        found: _Revert | None = None
        diff_p: discover.DiffRead | None = None
        for cand in cands:
            if not self._go():
                return
            checked = self._candidate(target, got, cand, diff_p)
            if checked is None:
                return
            verdict, diff_p = checked
            if isinstance(verdict, _Revert):
                found = verdict
                break
        if found is not None and self._reverted_again(listing, found, target):
            found = None
        row = target.row
        if found is None:
            self._gone(target, row, listing.complete)
            return
        self._found(target, got, found)
        if not self._settled(found):
            return
        if not listing.complete:
            self._failed_keep(target, "listing_incomplete", found=True)
            return
        if not have_gatectl:
            self._failed_keep(target, "tool_missing", found=True)
            return
        self._file(target, got, found)

    def _failed_keep(self, target: _Target, code: str, *, found: bool = False) -> None:
        self._warn(target, code)
        self._save(target, None, next_check_at=self._later(), last_error=code)

    def _gone(self, target: _Target, row: dict[str, Any] | None, complete: bool) -> None:
        """No revert was proved this check. Only a complete listing lets the watch expire: an
        absence from a cut listing means nothing."""
        later = self._later()
        if row is not None and row["state"] == "found":
            self._save(target, "revert_gone", state="watching", reason="revert_gone",
                       revert_pr=None, revert_merge_commit_sha=None, found_at=None,
                       next_check_at=later, last_error=None)  # fmt: skip
        if not complete:
            return
        assert target.row is not None
        merged_at = datetime.strptime(target.row["merged_at"], _TS).replace(tzinfo=UTC)
        limit = merged_at + timedelta(
            seconds=parse_duration(self.cfg.window) + parse_duration(self.cfg.settle)
        )
        if self._now > limit:
            self._save(target, "expired", state="expired", reason="expired", next_check_at=None,
                       last_error=None)  # fmt: skip

    def _settled(self, found: _Revert) -> bool:
        return self._now >= found.merged_at + timedelta(seconds=parse_duration(self.cfg.settle))

    def _found(self, target: _Target, got: MergedRead, found: _Revert) -> None:
        settle = timedelta(seconds=parse_duration(self.cfg.settle))
        due = max(found.merged_at + settle, self._now)
        changes: dict[str, Any] = {
            "state": "found", "revert_pr": found.pr,
            "revert_merge_commit_sha": found.merge_commit_sha,
            "found_at": format_utc(self._now), "next_check_at": format_utc(due),
            "last_error": None, "reason": "revert_found",
        }  # fmt: skip
        row = target.row
        if row is not None and row["state"] == "found":
            if (
                row["revert_pr"] == found.pr
                and row["revert_merge_commit_sha"] == found.merge_commit_sha
            ):
                changes["found_at"] = row["found_at"]
        self._save(target, "revert_found", **changes)

    def _reverted_again(self, listing: MergedListing, found: _Revert, target: _Target) -> bool:
        """Rule 6: a merged PR titled exactly ``Revert "<R's title>"`` is a re-land, not a miss.
        Only ever suppresses."""
        wanted = f'Revert "{found.title}"'
        return any(i.title == wanted and i.pr != found.pr for i in listing.items)

    # -- candidates ----------------------------------------------------------------------------

    def _candidate(
        self,
        target: _Target,
        p: MergedRead,
        cand: MergedItem,
        diff_p: discover.DiffRead | None,
    ) -> tuple[_Revert | None, discover.DiffRead | None] | None:
        """Rules 3 to 5 for one candidate: ``(R or None, P's diff once read)``, or None when a
        read failed (nothing more is decided in this check)."""
        cmd = self.settings.forgectl_cmd
        assert p.merged_at is not None and p.merge_commit_sha is not None
        r = discover.fetch_merged_read(
            cmd, cand.pr, cand.pr_id, health=self.health, cancel=self.cancel
        )
        if isinstance(r, HostFailure):
            self._cancelled(r)
            self._failed_keep(target, r.code)
            return None
        window = timedelta(seconds=parse_duration(self.cfg.window))
        if not (
            r.state == "merged"
            and r.repo_id == p.repo_id
            and p.base_ref is not None
            and r.base_ref == p.base_ref
            and r.title == cand.title
            and r.merged_at is not None
            and r.merge_commit_sha is not None
            and p.merged_at < r.merged_at <= p.merged_at + window
        ):
            return None, diff_p
        status = discover.fetch_compare(
            cmd, cand.pr, p.merge_commit_sha, r.merge_commit_sha,
            health=self.health, cancel=self.cancel,
        )  # fmt: skip
        if isinstance(status, HostFailure):
            self._cancelled(status)
            self._failed_keep(target, status.code)
            return None
        if status != "ahead":
            return None, diff_p
        if diff_p is None:
            got_p = discover.fetch_diff(cmd, target.pr, health=self.health, cancel=self.cancel)
            if isinstance(got_p, HostFailure):
                self._cancelled(got_p)
                self._failed_keep(target, got_p.code)
                return None
            diff_p = got_p
        got_r = discover.fetch_diff(cmd, cand.pr, health=self.health, cancel=self.cancel)
        if isinstance(got_r, HostFailure):
            self._cancelled(got_r)
            self._failed_keep(target, got_r.code)
            return None
        if diff_p.head_sha != p.merged_head_sha or got_r.head_sha != r.merged_head_sha:
            self._failed_keep(target, "lower_contract_mismatch")
            return None
        verdict = revertdiff.verdict(diff_p.text, got_r.text)
        if verdict == revertdiff.UNPARSED:
            self._warn(target, "diff_unparsed")
        if verdict != revertdiff.INVERSE:
            return None, diff_p
        return _Revert(cand.pr, r.merged_at, r.merge_commit_sha, cand.title), diff_p

    # -- filing --------------------------------------------------------------------------------

    def _file(self, target: _Target, got: MergedRead, found: _Revert) -> None:
        """Rules 1 to 6 hold: file every pending decision once (a later check for a retry)."""
        assert got.merged_head_sha is not None
        decisions = self._decisions(target.pr_id, got.merged_head_sha)
        for decision in decisions:
            if decision.final:
                continue
            if not self._go():
                return  # the deadline: a call that has not started is never started
            self._file_one(target, got, found, decision)
        decisions = self._decisions(target.pr_id, got.merged_head_sha)
        if decisions and all(d.final for d in decisions):
            self._save(target, "filed", state="filed", reason="filed", next_check_at=None,
                       last_error=None)  # fmt: skip

    def _stamp(self, attempts: int, state: str, changed: bool | None, pr: str) -> dict[str, Any]:
        return {
            "state": state, "attempts": attempts, "revert_pr": pr, "changed": changed,
            "at": self.store.now(),
        }  # fmt: skip

    def _file_one(
        self, target: _Target, got: MergedRead, found: _Revert, decision: Decision
    ) -> None:
        expect = decision.revert_outcome
        round_id = decision.round_id
        if decision.attempts >= MAX_ATTEMPTS:  # the third call was spent (a crash or a lost answer)
            outcomes.set_revert_outcome(
                self.store, round_id, decision.decision_id, expect,
                self._stamp(decision.attempts, "failed", None, found.pr),
            )  # fmt: skip
            return
        attempts = decision.attempts + 1
        filing = self._stamp(attempts, "filing", None, found.pr)
        self.guard()
        if not outcomes.set_revert_outcome(
            self.store, round_id, decision.decision_id, expect, filing
        ):
            return  # another writer moved the record: nothing is called
        writer = audit.AuditWriter(self.store.root)
        try:
            attempt = writer.attempt(
                action="gate_outcome", actor=outcomes.REVERT_ACTOR, target=target.pr,
                decision_id=decision.decision_id,
                inputs={
                    "round": round_id, "config_sha256": self.loaded.sha256,
                    "head_sha": got.merged_head_sha, "signal": outcomes.REVERT_SIGNAL,
                    "revert_pr": found.pr, "revert_merge_commit_sha": found.merge_commit_sha,
                },
            )  # fmt: skip
        except (StoreError, OSError, ValueError):
            # no call was made: the attempt is given back
            self._log(target, decision, found, None, "audit_unavailable")
            self._warn(target, "audit_unavailable")
            outcomes.set_revert_outcome(self.store, round_id, decision.decision_id, filing, expect)
            return
        result: gateway.Result | None = None
        refused = False
        try:
            result = gateway.gatectl(
                self.settings.gatectl_cmd,
                outcomes.revert_args(decision.decision_id),
                cancel=self.cancel,
            )
        except gateway.GatewayRefusal:
            refused = True  # refused before any process started
        except (CliError, OSError, ValueError):
            result = None  # it may have started: the attempt stays spent
        # a call was made unless the gateway refused it or the program never started
        no_call = refused or (result is not None and result.returncode is None)
        changed = outcomes.parse_revert_answer(result, decision.decision_id) if result else None
        ok = changed is not None
        with contextlib.suppress(StoreError, OSError):
            attempt.finish(
                {
                    "status": "ok" if ok else "failed",
                    "exit_code": result.returncode if result else None,
                    "outcome": "disagree" if ok else None,
                }
            )  # fmt: skip
        error = None if ok else ("refused" if refused else _failure_code(result))
        self._log(target, decision, found, changed, error)
        if no_call:
            assert error is not None
            self._warn(target, error)
            outcomes.set_revert_outcome(self.store, round_id, decision.decision_id, filing, expect)
            return
        self._settle_attempt(round_id, decision, filing, found, result, attempts, changed)

    def _settle_attempt(
        self,
        round_id: str,
        decision: Decision,
        filing: Mapping[str, Any],
        found: _Revert,
        result: gateway.Result | None,
        attempts: int,
        changed: bool | None = None,
    ) -> None:
        """Record what the call came to: answered (``filed``), ``not_found`` (gatectl exit 10), a
        third lost call (``failed``); otherwise the ``filing`` record stays and a later check calls
        again."""
        if result is not None and changed is not None:
            final = self._stamp(attempts, "filed", changed, found.pr)
            self.report.filed += 1
        elif (
            result is not None
            and result.outcome is gateway.Outcome.EXITED
            and result.returncode == 10
        ):
            final = self._stamp(attempts, "not_found", None, found.pr)
        elif attempts >= MAX_ATTEMPTS:
            final = self._stamp(attempts, "failed", None, found.pr)
        else:
            return
        outcomes.set_revert_outcome(self.store, round_id, decision.decision_id, filing, final)

    def _log(
        self,
        target: _Target,
        decision: Decision,
        found: _Revert,
        changed: bool | None,
        error: str | None,
    ) -> None:
        data: dict[str, Any] = {
            "round": decision.round_id, "decision_id": decision.decision_id,
            "outcome": "disagree", "changed": changed, "signal": outcomes.REVERT_SIGNAL,
            "revert_pr": found.pr,
        }  # fmt: skip
        if error is not None:
            data["error"] = error
        with contextlib.suppress(StoreError):
            self.store.append_event(
                decision.item_id, "gate_outcome", data, round_id=decision.round_id,
                level="info" if error is None else "warn",
            )  # fmt: skip


def _failure_code(result: gateway.Result | None) -> str:
    if result is None:
        return "internal"
    if result.outcome is gateway.Outcome.NOT_FOUND:
        return "tool_missing"
    if result.outcome is not gateway.Outcome.EXITED:
        return "failed"
    return "lower_contract_mismatch" if result.returncode == 0 else "failed"


__all__ = ["Decision", "Detector", "Report", "gatectl_found"]
