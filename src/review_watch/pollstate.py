"""What the poll cycle remembers between cycles, in the ``meta`` and ``hosts`` tables (issue #16).

``poll`` writes it; ``status`` reads it (read-only). No new table or migration: ``meta`` holds
one JSON document per key and ``hosts`` holds each host's consecutive failure count.

* ``last_poll``: the last cycle's summary (times, per host ``complete``, ``error`` and
  ``snapshots_deferred``, the out-of-scope count and the undecided counts per cause).
* ``host_pause``: ``{host: epoch seconds}``, the cross-cycle ``not_before`` that a
  ``rate_limited`` ``retry_after`` earned. A pause is only politeness toward a host that said
  to wait, so a damaged value is dropped (the host is tried again), never trusted.
* ``poll_nudge``: the early-poll request ``{since, last, count, seq}`` (#41, D-28), written by
  ``nudge`` and deleted by the full cycle that consumed it, by a compare-and-delete on its text.
* ``poll_full_started``: epoch seconds, written by every full cycle right after it takes the lease;
  the gap of ``poll --if-nudged`` is measured from it.
* ``poll_seen``: ``{"repos": {repo id: epoch}, "complete_hosts": {host: epoch}}``, the repos a
  listing returned and the hosts whose listing was complete, for ``unmatched_repo_keys`` (a
  ``repos.<id>`` key that matched no seen repo in the last 30 days).

Times in these documents are wall-clock epoch seconds, like the snapshot bookkeeping.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from .discover import MAX_RETRY_AFTER
from .sanitize import GRAMMARS, is_valid_id

if TYPE_CHECKING:
    from .store import Store

META_LAST_POLL: Final = "last_poll"
META_PAUSE: Final = "host_pause"
META_SEEN: Final = "poll_seen"
META_NUDGE: Final = "poll_nudge"
META_FULL_STARTED: Final = "poll_full_started"
NUDGE_COUNT_CAP: Final = 1_000_000
MAX_EPOCH: Final = 253402300799  # 9999-12-31T23:59:59Z: a larger stored time is damaged
_NUDGE_KEYS: Final = frozenset({"since", "last", "count", "seq"})
SEEN_WINDOW_SECONDS: Final = 30 * 24 * 3600.0
SEEN_FUTURE_SLACK_SECONDS: Final = 3600.0  # clock skew a stored "seen" stamp may be ahead by
MAX_SEEN_REPOS: Final = 20000  # a bound on the stored map (entries beyond it are not kept)

_META_GET: Final = "SELECT value FROM meta WHERE key = ?"
_META_PUT: Final = (
    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)"
    " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
    " updated_at = max(meta.updated_at, excluded.updated_at)"
)
_HOST_GET: Final = "SELECT host, consecutive_failures FROM hosts"
_HOST_PUT: Final = (
    "INSERT INTO hosts (host, consecutive_failures, last_error, updated_at)"
    " VALUES (?, ?, ?, ?)"
    " ON CONFLICT (host) DO UPDATE SET"
    " consecutive_failures = CASE WHEN ? THEN hosts.consecutive_failures + 1 ELSE 0 END,"
    " last_error = excluded.last_error,"
    " updated_at = max(hosts.updated_at, excluded.updated_at)"
)
_HOST_FAILURES: Final = "SELECT consecutive_failures FROM hosts WHERE host = ?"


def get_json(conn: sqlite3.Connection, key: str) -> Any:
    """The JSON document stored under ``key``, or None when absent or not JSON."""
    found = conn.execute(_META_GET, (key,)).fetchone()
    if found is None:
        return None
    try:
        return json.loads(found[0])
    except (ValueError, TypeError, RecursionError):
        return None


def put_json(conn: sqlite3.Connection, key: str, doc: object, ts: str) -> None:
    conn.execute(_META_PUT, (key, json.dumps(doc, separators=(",", ":"), sort_keys=True), ts))


def _epoch(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def load_pauses(conn: sqlite3.Connection, now: float) -> dict[str, float]:
    """Hosts that must not be asked before the stored epoch, expired and damaged entries dropped.

    A stamp further ahead than the longest ``retry_after`` a host can earn (``MAX_RETRY_AFTER``)
    is damaged (a clock that stepped back, a bad value): it is dropped, so it cannot block the
    host for good."""
    doc = get_json(conn, META_PAUSE)
    if not isinstance(doc, dict):
        return {}
    out: dict[str, float] = {}
    for host, until in doc.items():
        stamp = _epoch(until)
        if is_valid_id("host", host) and stamp is not None and now < stamp <= now + MAX_RETRY_AFTER:
            out[host] = stamp
    return out


def record_host(
    conn: sqlite3.Connection, host: str, *, failed: bool, error: str | None, ts: str
) -> None:
    """One cycle's outcome for a host: its consecutive failure count goes up by one or resets."""
    conn.execute(_HOST_PUT, (host, 1 if failed else 0, error, ts, 1 if failed else 0))


def consecutive_failures(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for host, count in conn.execute(_HOST_GET):
        if isinstance(count, int):
            out[str(host)] = count
    return out


def merge_seen(
    old: object, repos: Mapping[str, float], complete_hosts: Mapping[str, float], now: float
) -> dict[str, Any]:
    """The ``poll_seen`` document after a cycle: the old entries of the window plus this cycle's."""
    seen_repos: dict[str, float] = {}
    seen_hosts: dict[str, float] = {}
    if isinstance(old, dict):
        for name, target, kind in (
            ("repos", seen_repos, "repo_id"),
            ("complete_hosts", seen_hosts, "host"),
        ):
            section = old.get(name)
            if not isinstance(section, dict):
                continue
            for key, stamp in section.items():
                at = _epoch(stamp)
                if (
                    at is not None
                    and _in_window(now, at)
                    and (kind == "host" and is_valid_id("host", key) or _is_repo(key))
                ):
                    target[key] = at
    seen_repos.update(repos)
    seen_hosts.update(complete_hosts)
    if len(seen_repos) > MAX_SEEN_REPOS:  # keep the newest
        newest = sorted(seen_repos.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_SEEN_REPOS]
        seen_repos = dict(newest)
    return {"repos": seen_repos, "complete_hosts": seen_hosts}


def _is_repo(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 512 or "/" not in value:
        return False
    return GRAMMARS["host"].fullmatch(value.partition("/")[0]) is not None


def _in_window(now: float, stamp: float) -> bool:
    """A seen stamp counts when it is at most 30 days old and not ahead by more than the slack."""
    return -SEEN_FUTURE_SLACK_SECONDS <= now - stamp <= SEEN_WINDOW_SECONDS


def unmatched_repo_keys(keys: list[str], hosts: list[str], seen: object, now: float) -> list[str]:
    """``repos.<id>`` keys that matched no seen repo in the last 30 days (exact ids).

    A key of a host that is not configured never matches. A key of a configured host is only
    reported once a complete listing of that host was seen inside the window: until then the
    absence proves nothing (the host failed, was cut off or was never read).
    """
    repos: dict[str, Any] = {}
    complete: dict[str, Any] = {}
    if isinstance(seen, dict):
        repos = seen["repos"] if isinstance(seen.get("repos"), dict) else {}
        complete = seen["complete_hosts"] if isinstance(seen.get("complete_hosts"), dict) else {}
    configured = set(hosts)
    out: list[str] = []
    for key in keys:
        host = key.partition("/")[0]
        if host not in configured:
            out.append(key)
            continue
        looked = _epoch(complete.get(host))
        if looked is None or not _in_window(now, looked):
            continue
        stamp = _epoch(repos.get(key))
        if stamp is None or not _in_window(now, stamp):
            out.append(key)
    return sorted(set(out))


def failures_of(conn: sqlite3.Connection, host: str) -> int:
    found = conn.execute(_HOST_FAILURES, (host,)).fetchone()
    return int(found[0]) if found is not None and isinstance(found[0], int) else 0


# --- the early-poll request and the full-cycle stamp (#41, D-28) ---------------------------


def _encode(doc: object) -> str:
    """The text ``put_json`` stores: compact, sorted keys (what a cycle compares)."""
    return json.dumps(doc, separators=(",", ":"), sort_keys=True)


@dataclass(frozen=True)
class NudgeRow:
    """The request: wall-clock epoch seconds of the oldest and newest request not yet consumed,
    their number (capped) and an uncapped generation."""

    since: int
    last: int
    count: int
    seq: int

    def doc(self) -> dict[str, int]:
        return {"since": self.since, "last": self.last, "count": self.count, "seq": self.seq}


@dataclass(frozen=True)
class NudgeRead:
    """A valid stored row and the exact text it was read as."""

    row: NudgeRow
    text: str


def _whole(value: object, low: int, high: int | None = None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        return None
    return None if high is not None and value > high else value


def _parse_nudge(text: str) -> NudgeRow | None:
    """The row in ``text``, or None when it is not exactly the shape ``nudge`` writes."""
    try:
        doc = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(doc, dict) or set(doc) != _NUDGE_KEYS:
        return None
    since = _whole(doc["since"], 0, MAX_EPOCH)
    last = _whole(doc["last"], 0, MAX_EPOCH)
    count = _whole(doc["count"], 1, NUDGE_COUNT_CAP)
    seq = _whole(doc["seq"], 1)
    if since is None or last is None or count is None or seq is None:
        return None
    return NudgeRow(since, last, count, seq)


def _nudge_text(conn: sqlite3.Connection) -> str | None:
    found = conn.execute(_META_GET, (META_NUDGE,)).fetchone()
    return None if found is None else str(found[0])


def load_nudge(conn: sqlite3.Connection) -> NudgeRead | None:
    """The stored request, or None when it is absent or damaged (a damaged row reads as absent)."""
    text = _nudge_text(conn)
    if text is None:
        return None
    row = _parse_nudge(text)
    return None if row is None else NudgeRead(row, text)


def record_nudge(store: Store, now: int, ts: str) -> NudgeRow:
    """Record one request in one transaction: ``since`` is kept, ``last`` becomes ``now`` and
    ``count`` (capped) and ``seq`` (not capped) grow. An absent or damaged row becomes
    ``{now, now, 1, 1}``. Nothing in the row comes from the caller."""
    with store.transaction():
        text = _nudge_text(store.conn)
        old = None if text is None else _parse_nudge(text)
        if old is None:
            row = NudgeRow(now, now, 1, 1)
        else:
            row = NudgeRow(old.since, now, min(old.count + 1, NUDGE_COUNT_CAP), old.seq + 1)
        store.conn.execute(_META_PUT, (META_NUDGE, _encode(row.doc()), ts))
    return row


def consume_nudge(conn: sqlite3.Connection, expected_text: str) -> bool:
    """Delete the request only if its stored text is still exactly ``expected_text``. Run it
    inside the end-of-cycle transaction (the caller holds the write lock)."""
    done = conn.execute("DELETE FROM meta WHERE key = ? AND value = ?", (META_NUDGE, expected_text))
    return done.rowcount == 1


class Stamp(NamedTuple):
    """The ``poll_full_started`` key: ``present`` False is absent; present with no ``value`` is
    unreadable."""

    present: bool
    value: float | None


def load_stamp(conn: sqlite3.Connection) -> Stamp:
    found = conn.execute(_META_GET, (META_FULL_STARTED,)).fetchone()
    if found is None:
        return Stamp(False, None)
    try:
        value = _epoch(json.loads(found[0]))
    except (ValueError, TypeError, RecursionError):
        value = None
    return Stamp(True, value if value is not None and value >= 0 else None)


def nudge_due(
    *,
    now: float,
    gap: float,
    requested: bool,
    stamp: Stamp,
    pauses: Mapping[str, float],
    hosts: Sequence[str],
) -> str | None:
    """None when a nudged cycle is due, else the first reason it is not: ``not_requested``,
    ``gap`` (the stamp is less than ``gap`` ago, in the future or unreadable; an absent stamp
    passes) or ``hosts_paused`` (every configured host has a stored pause that has not ended)."""
    if not requested:
        return "not_requested"
    if stamp.present and (stamp.value is None or stamp.value > now or now - stamp.value < gap):
        return "gap"
    if hosts and all(pauses.get(host, 0.0) > now for host in hosts):
        return "hosts_paused"
    return None


@dataclass(frozen=True)
class Recheck:
    """What the post-lease re-check of ``poll --if-nudged`` needs."""

    gap: float
    hosts: Sequence[str]


@dataclass(frozen=True)
class Stamped:
    """``not_due`` is the reason the run is no longer due (nothing was written); otherwise
    ``nudge_text`` is the request the cycle saw (None: none, or a damaged one) for its
    compare-and-delete at the end of the cycle."""

    not_due: str | None
    nudge_text: str | None


def stamp_full_start(
    store: Store,
    *,
    guard: Callable[[], None],
    epoch: float,
    ts: str,
    recheck: Recheck | None,
) -> Stamped:
    """One lease-guarded transaction right after a full cycle took the lease: read the request,
    and, for ``poll --if-nudged`` (``recheck``), the stamp and the stored pauses, and only if the
    run is still due write ``poll_full_started``. Otherwise nothing is written."""
    conn = store.conn
    with store.transaction():
        guard()
        read = load_nudge(conn)
        if recheck is not None:
            reason = nudge_due(
                now=epoch,
                gap=recheck.gap,
                requested=read is not None,
                stamp=load_stamp(conn),
                pauses=load_pauses(conn, epoch),
                hosts=recheck.hosts,
            )
            if reason is not None:
                return Stamped(reason, None)
        conn.execute(_META_PUT, (META_FULL_STARTED, _encode(epoch), ts))
    return Stamped(None, None if read is None else read.text)
