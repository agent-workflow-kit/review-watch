"""The read side: stored items and rounds as the documented result objects (issue #16).

``list``, ``show`` and ``status`` read ``state.db`` through a read-only :class:`Store` and never
write. This module turns the stored rows into the ``item`` and ``round`` objects of
``schemas/defs.json`` (interface: Result objects) and computes the counts of ``status``. The
column encodings are the store's (``store.py``, the comment above ``_V1``): JSON text for the
list and object columns, ``gate_records`` holding ``post_gate``, ``approve_gate`` and
``auto_blocked_by`` together. A column that does not decode is ``store_corrupt``.

Untrusted strings (``base_ref``, ``reject_reason``, anything under ``meta``) are returned
verbatim; the human output sanitizes them (``readcmds``).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import Store, StoreCorrupt, format_utc

ITEM_STATES: Final = ("open", "skipped", "posted", "rejected", "closed")
ROUND_STATES: Final = (
    "queued", "running", "escalated", "drafted", "stale", "posting", "posted", "failed",
    "rejected", "closed",
)  # fmt: skip
TERMINAL_ROUNDS: Final = frozenset({"posted", "failed", "rejected", "closed"})
SKIP_REASONS: Final = (
    "draft", "bot_author", "bot_unknown", "own_pr", "author_rule", "author_external",
    "already_reviewed", "hook_veto",
)  # fmt: skip
PERMANENT_SKIPS: Final = frozenset({"bot_author", "bot_unknown", "own_pr"})
QUEUE_REASONS: Final = ("waiting_slot", "daily_limit", "held", "submit_failed", "retry_wait")
# `list` order (interface: list): the state of the row, by this rank.
LIST_ORDER: Final = (
    "drafted", "escalated", "posting", "stale", "failed", "running", "queued", "open",
    "posted", "rejected", "closed", "skipped",
)  # fmt: skip
MAX_LIST: Final = 5000

_ITEM_COLS: Final = (
    "id, pr_id, pr, repo, instance, state, skip_reason, vetoed_head, hook_decision_ids,"
    " unreachable, first_seen_at, last_seen_at, created_at, updated_at"
)
_ROUND_COLS: Final = (
    "id, item_id, n, state, queue_reason, head_sha, base_ref, tier, tier_reasons, run_id,"
    " run_ids, phase, attempt, session_launched, job_id, draft_id, revision, edited, reanchored,"
    " stale_reason, stale_head_sha, stale_since, escalated_since, escalation_kind, escalations,"
    " launch_override, limit_exempt, not_before, last_failure, failure, gate_records, meta,"
    " post_result, post_intent, post_error, post_unconfirmed, hook_decision_ids, reject_reason,"
    " closed_reason, created_at, updated_at, drafted_at, posted_at"
)
_LATEST: Final = "SELECT " + _ROUND_COLS + " FROM rounds WHERE item_id = ? ORDER BY n DESC LIMIT 1"
_ROUND_N: Final = "SELECT " + _ROUND_COLS + " FROM rounds WHERE item_id = ? AND n = ?"
_ITEM_BY_ID: Final = "SELECT " + _ITEM_COLS + " FROM items WHERE id = ?"
_ITEM_ALL: Final = (
    "SELECT i.id, i.state, i.skip_reason, i.repo, i.pr, i.updated_at, r.state, r.updated_at"
    " FROM items i LEFT JOIN rounds r ON r.item_id = i.id AND r.n ="
    " (SELECT max(n) FROM rounds WHERE item_id = i.id)"
)
_ROUND_COUNT: Final = "SELECT count(*) FROM rounds WHERE item_id = ?"
_CAP_COUNT: Final = (
    "SELECT count(*) FROM rounds r JOIN items i ON i.id = r.item_id WHERE i.pr_id = ?"
    " AND (r.session_launched = 1 OR r.state NOT IN ('posted', 'failed', 'rejected', 'closed'))"
)


def _json(value: object, what: str, default: Any = None) -> Any:
    if value is None:
        return default
    try:
        return json.loads(str(value))
    except (ValueError, RecursionError):
        raise StoreCorrupt(f"stored {what} is not JSON") from None


def _list(value: object, what: str) -> list[Any]:
    got = _json(value, what, [])
    if not isinstance(got, list):
        raise StoreCorrupt(f"stored {what} is not a list")
    return got


def round_object(row: Sequence[Any]) -> dict[str, Any]:
    """The documented round object of one ``rounds`` row (columns of ``_ROUND_COLS``)."""
    (
        rid, item_id, n, state, queue_reason, head, base, tier, tier_reasons, run_id, run_ids,
        phase, attempt, session, job_id, draft_id, revision, edited, reanchored, stale_reason,
        stale_head, stale_since, esc_since, esc_kind, escalations, override, exempt, not_before,
        last_failure, failure, gates, meta, post, intent, post_error, unconfirmed, hook_ids,
        reject_reason, closed_reason, created, updated, drafted, posted,
    ) = row  # fmt: skip
    gate = _json(gates, "gate_records", {})
    if not isinstance(gate, dict):
        raise StoreCorrupt("stored gate_records is not an object")
    return {
        "id": rid,
        "item": item_id,
        "n": n,
        "state": state,
        "queue_reason": queue_reason,
        "head_sha": head,
        "base_ref": base,
        "tier": tier,
        "tier_reasons": _list(tier_reasons, "tier_reasons"),
        "run_id": run_id,
        "run_ids": _list(run_ids, "run_ids"),
        "phase": phase,
        "attempt": attempt,
        "session_launched": bool(session),
        "job_id": job_id,
        "draft_id": draft_id,
        "revision": revision,
        "edited": bool(edited),
        "reanchored": bool(reanchored),
        "stale_reason": stale_reason,
        "stale_head_sha": stale_head,
        "stale_since": stale_since,
        "escalated_since": esc_since,
        "escalation_kind": esc_kind,
        "escalations": escalations,
        "launch_override": _json(override, "launch_override"),
        "limit_exempt": bool(exempt),
        "not_before": not_before,
        "last_failure": _json(last_failure, "last_failure"),
        "failure": _json(failure, "failure"),
        "post_gate": gate.get("post_gate"),
        "approve_gate": gate.get("approve_gate"),
        "auto_blocked_by": gate.get("auto_blocked_by") or [],
        "meta": _json(meta, "meta"),
        "post": _json(post, "post_result"),
        "post_intent": _json(intent, "post_intent"),
        "post_error": _json(post_error, "post_error"),
        "post_unconfirmed": bool(unconfirmed),
        "hook_decision_ids": _list(hook_ids, "hook_decision_ids"),
        "reject_reason": reject_reason,
        "closed_reason": closed_reason,
        "created_at": created,
        "updated_at": updated,
        "drafted_at": drafted,
        "posted_at": posted,
    }


def latest_round(conn: sqlite3.Connection, item_id: str) -> dict[str, Any] | None:
    row = conn.execute(_LATEST, (item_id,)).fetchone()
    return None if row is None else round_object(row)


def round_by_n(conn: sqlite3.Connection, item_id: str, n: int) -> dict[str, Any] | None:
    row = conn.execute(_ROUND_N, (item_id, n)).fetchone()
    return None if row is None else round_object(row)


def item_object(conn: sqlite3.Connection, row: Sequence[Any]) -> dict[str, Any]:
    (
        item_id, pr_id, pr, repo, instance, state, skip_reason, vetoed, hook_ids, unreachable,
        first_seen, last_seen, created, updated,
    ) = row  # fmt: skip
    return {
        "id": item_id,
        "pr": pr,
        "pr_id": pr_id,
        "repo": repo,
        "instance": instance,
        "state": state,
        "skip_reason": skip_reason,
        "vetoed_head_sha": vetoed,
        "hook_decision_ids": _list(hook_ids, "hook_decision_ids"),
        "unreachable": bool(unreachable),
        "rounds": int(conn.execute(_ROUND_COUNT, (item_id,)).fetchone()[0]),
        "latest_round": latest_round(conn, item_id),
        "first_seen_at": first_seen or created,
        "last_seen_at": last_seen or first_seen or created,
        "updated_at": updated,
    }


def item_by_id(conn: sqlite3.Connection, item_id: str) -> dict[str, Any] | None:
    row = conn.execute(_ITEM_BY_ID, (item_id,)).fetchone()
    return None if row is None else item_object(conn, row)


# --- list ---------------------------------------------------------------------------------


def _rank(item_state: str, round_state: str | None) -> int:
    """The row's place in the documented order: an item that is rejected, closed or skipped by
    its own state; otherwise the latest round's state, or ``open`` with no round."""
    if item_state in ("rejected", "closed", "skipped"):
        key = item_state
    else:
        key = round_state or item_state
    try:
        return LIST_ORDER.index(key)
    except ValueError:
        return len(LIST_ORDER)


@dataclass(frozen=True)
class ListFilter:
    states: frozenset[str] = frozenset()
    repo: str | None = None  # ASCII-lowercased
    pr: str | None = None  # ASCII-lowercased
    show_all: bool = False
    limit: int = 100


def list_items(conn: sqlite3.Connection, flt: ListFilter) -> tuple[list[dict[str, Any]], bool]:
    """The matching items with their latest round in the documented order, and whether the limit
    cut the list (deterministic: last change newest first, then item id)."""
    rows = []
    for item_id, state, _skip, repo, pr, i_upd, r_state, r_upd in conn.execute(_ITEM_ALL):
        if state == "skipped" and not flt.show_all and "skipped" not in flt.states:
            continue
        if flt.states and state not in flt.states and r_state not in flt.states:
            continue
        if flt.repo is not None and _fold(repo) != flt.repo:
            continue
        if flt.pr is not None and _fold(pr) != flt.pr:
            continue
        rows.append((_rank(state, r_state), r_upd or i_upd or "", item_id))
    rows.sort(key=lambda t: (t[0], _neg(t[1]), t[2]))
    limit = min(flt.limit, MAX_LIST)
    page = rows[:limit]
    out = []
    for _, _, item_id in page:
        obj = item_by_id(conn, item_id)
        if obj is not None:
            out.append(obj)
    return out, len(rows) > limit


def _neg(stamp: str) -> tuple[int, ...]:
    """Sort key that orders timestamps newest first (the stamps are fixed-width ASCII)."""
    return tuple(-ord(c) for c in stamp)


def _fold(text: str) -> str:
    return text.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))


# --- show ---------------------------------------------------------------------------------


def next_actions(
    conn: sqlite3.Connection, item: dict[str, Any], rnd: dict[str, Any] | None, max_rounds: int
) -> list[str]:
    """The commands now possible (interface: Human actions by state, edit, accept, resume).

    Conservative: a command is listed only when its own state precondition holds; checks that
    need a live read (a closed PR, a moved head) are the command's. ``rerun_force`` is listed
    when the round cap is reached, ``rerun`` otherwise."""
    state = item["state"]
    latest = item["latest_round"]
    if rnd is not None and latest is not None and rnd["id"] != latest["id"]:
        return []
    if rnd is not None and rnd["state"] not in TERMINAL_ROUNDS:
        by_state: dict[str, list[str]] = {
            "drafted": ["accept", "edit", "reject"],
            "stale": ["edit", "reject"]
            if rnd["stale_reason"] == "retargeted"
            else ["accept_reanchor", "edit", "reject"],
            "posting": ["accept", "reject"],
            "escalated": ["resume", "reject"],
            "queued": ["reject"],
            "running": ["reject"],
        }
        return by_state.get(rnd["state"], [])
    out: list[str] = []
    if state == "closed" or (state == "skipped" and item["skip_reason"] in PERMANENT_SKIPS):
        return out
    if state in ("open", "posted", "skipped"):
        out.append("reject")
    capped = int(conn.execute(_CAP_COUNT, (item["pr_id"],)).fetchone()[0]) >= max_rounds
    out.append("rerun_force" if capped else "rerun")
    return out


def hook_records(store: Store, item_id: str, n: int) -> list[dict[str, Any]]:
    """The round's hook results from the ``events`` table (kind ``hook_result``)."""
    out: list[dict[str, Any]] = []
    for event in store.list_events(item_id, round_n=n, limit=1000):
        if event.kind != "hook_result":
            continue
        d = event.data
        ids = d.get("decision_ids", [])
        out.append(
            {
                "hook": d.get("hook"),
                "ts": event.ts,
                "exit_code": d.get("exit_code"),
                "duration_ms": d.get("duration_ms", 0),
                "timed_out": bool(d.get("timed_out", False)),
                "decision_ids": ids if isinstance(ids, list) else [],
            }
        )
    return out


# --- status -------------------------------------------------------------------------------


def day_start(epoch: float, timezone: str | None) -> str:
    """The stored stamp of this local day's midnight (``limits.timezone``, else the machine's).

    The machine's zone is applied to a naive local midnight, so a day on which the clocks change
    still starts at its own midnight, not at the current offset's."""
    moment = datetime.fromtimestamp(epoch, UTC)
    if timezone is not None:
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
        else:
            local = moment.astimezone(zone)
            return format_utc(datetime.combine(local.date(), time.min, tzinfo=zone).astimezone(UTC))
    local_day = moment.astimezone().date()
    return format_utc(datetime.combine(local_day, time.min).astimezone().astimezone(UTC))


def rounds_started_today(conn: sqlite3.Connection, since: str) -> int:
    """Rounds whose first launch was today: the first ``queued -> running`` event of the round,
    not counting ``limit_exempt`` rounds. TODO(#25): read the daily limit's own counter if it
    stores one."""
    first: dict[str, str] = {}
    for round_id, ts, data in conn.execute(
        "SELECT round_id, ts, data FROM events WHERE kind = 'round_state' AND round_id IN"
        " (SELECT round_id FROM events WHERE kind = 'round_state' AND ts >= ?)"
        " ORDER BY id",
        (since,),
    ):
        try:
            doc = json.loads(data)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("to") == "running" and round_id not in first:
            first[round_id] = ts
    exempt = {
        r[0] for r in conn.execute("SELECT id FROM rounds WHERE limit_exempt = 1") if r[0] in first
    }
    return sum(1 for rid, ts in first.items() if ts >= since and rid not in exempt)


def counts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Counts per item state, round state and skip reason, every key present."""
    items: dict[str, int] = dict.fromkeys(ITEM_STATES, 0)
    rounds: dict[str, int] = dict.fromkeys(ROUND_STATES, 0)
    skipped: dict[str, int] = dict.fromkeys(SKIP_REASONS, 0)
    waiting: dict[str, int] = dict.fromkeys(QUEUE_REASONS, 0)
    for state, count in conn.execute("SELECT state, count(*) FROM items GROUP BY state"):
        if state in items:
            items[state] = int(count)
    for state, count in conn.execute("SELECT state, count(*) FROM rounds GROUP BY state"):
        if state in rounds:
            rounds[state] = int(count)
    for reason, count in conn.execute(
        "SELECT skip_reason, count(*) FROM items WHERE state = 'skipped' GROUP BY skip_reason"
    ):
        if reason in skipped:  # the schema's enum is the contract: an unknown reason is not counted
            skipped[reason] = int(count)
    for reason, count in conn.execute(
        "SELECT queue_reason, count(*) FROM rounds WHERE state = 'queued' GROUP BY queue_reason"
    ):
        if reason in waiting:
            waiting[reason] = int(count)
    return {"items": items, "rounds": rounds, "skipped": skipped, "waiting": waiting}
