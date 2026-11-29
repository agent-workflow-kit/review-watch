"""What the poll cycle remembers between cycles, in the ``meta`` and ``hosts`` tables (issue #16).

``poll`` writes it; ``status`` reads it (read-only). No new table or migration: ``meta`` holds
one JSON document per key and ``hosts`` holds each host's consecutive failure count.

* ``last_poll``: the last cycle's summary (times, per host ``complete``, ``error`` and
  ``snapshots_deferred``, the out-of-scope count and the undecided counts per cause).
* ``host_pause``: ``{host: epoch seconds}``, the cross-cycle ``not_before`` that a
  ``rate_limited`` ``retry_after`` earned. A pause is only politeness toward a host that said
  to wait, so a damaged value is dropped (the host is tried again), never trusted.
* ``poll_seen``: ``{"repos": {repo id: epoch}, "complete_hosts": {host: epoch}}``, the repos a
  listing returned and the hosts whose listing was complete, for ``unmatched_repo_keys`` (a
  ``repos.<id>`` key that matched no seen repo in the last 30 days).

Times in these documents are wall-clock epoch seconds, like the snapshot bookkeeping.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping
from typing import Any, Final

from .discover import MAX_RETRY_AFTER
from .sanitize import GRAMMARS, is_valid_id

META_LAST_POLL: Final = "last_poll"
META_PAUSE: Final = "host_pause"
META_SEEN: Final = "poll_seen"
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
