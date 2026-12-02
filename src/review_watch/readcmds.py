"""The read-only commands ``list``, ``show`` and ``status`` (issue #16).

They open ``state.db`` read-only and never write or contact a host. A missing store is exit 10
``store_missing`` for all three (the decision the interface leaves to this issue: an empty
result would hide a wrong state directory), an older store exit 12 ``store_outdated``; both come
from the store. Human output prints every stored string that came from outside through
:func:`sanitize.sanitize_text`.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from typing import Any, Final

from . import gate, gateway, pollstate, views
from .command import CommandResult, Context
from .discover import check_repo_filter
from .errors import CliError, usage_error
from .finalize import Finalizer, FinalizeSettings
from .items import Items
from .leases import Leases
from .log import EVENT_REQUIRED, EVENT_SPECS, PR_RE, LogRecordInvalid
from .rounds import Rounds
from .sanitize import GRAMMARS, dumps_ascii, sanitize_text
from .store import RefNotFound, Store, StoreBusy, StoreCorrupt, format_utc

_KNOWN_STATES: Final = frozenset(views.ITEM_STATES) | frozenset(views.ROUND_STATES)


def _fold(text: str) -> str:
    return text.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))


def _s(text: object, limit: int = 256) -> str:
    return sanitize_text(str(text), limit=limit)


# --- list ---------------------------------------------------------------------------------


def list_command(ctx: Context) -> CommandResult:
    args = ctx.args
    states = frozenset(args.state or ())
    unknown = sorted(states - _KNOWN_STATES)
    if unknown:
        raise usage_error(f"--state: unknown state {_s(unknown[0], 32)!r}")
    repo = None if args.repo is None else _fold(check_repo_filter(args.repo))
    pr = None
    if args.pr is not None:
        if len(args.pr) > 512 or PR_RE.fullmatch(_fold(args.pr)) is None:
            raise usage_error("--pr takes a pull request: host/<project path>#N")
        pr = _fold(args.pr)
    flt = views.ListFilter(
        states=states,
        repo=repo,
        pr=pr,
        show_all=bool(args.all),
        limit=args.limit if args.limit is not None else 100,
    )
    with Store.open(readonly=True) as store, store.read_snapshot():
        found, truncated = views.list_items(store.conn, flt)
    lines = [_item_line(i) for i in found]
    if truncated:
        lines.append("... more items; raise --limit")
    return CommandResult({"items": found, "truncated": truncated}, lines)


def _item_line(item: dict[str, Any]) -> str:
    rnd = item["latest_round"]
    state = item["state"] if item["skip_reason"] is None else f"skipped:{item['skip_reason']}"
    where = f"#{rnd['n']} {rnd['state']}" if rnd else "no round"
    flag = " unreachable" if item["unreachable"] else ""
    return f"{item['id']}  {state}  {where}  {_s(item['pr'])}{flag}"


# --- show ---------------------------------------------------------------------------------


def _resolve(store: Store, ctx: Context) -> tuple[str, int | None]:
    ref: str = ctx.args.id
    if "#" in ref:
        if ctx.args.round is not None:
            raise usage_error("--round cannot be combined with a round id")
        round_id = store.resolve_round_ref(ref)
        item_id, _, n = round_id.partition("#")
        return item_id, int(n)
    return store.resolve_item_ref(ref), ctx.args.round


def _finalize(ctx: Context, round_id: str) -> str:
    """Finalize one round (interface: ``show``): ``done``, ``busy`` (the round's lease is held or
    lost meanwhile, the store is busy, or the finalize was deferred because a tool decided nothing:
    the stored row is printed) or ``skipped``. Finalizing writes, so the store is opened writable
    here and only here."""
    try:
        with Store.open() as writable:
            leases = Leases(writable)
            rounds = Rounds(writable, leases, Items(writable))
            finalizer = Finalizer(
                writable,
                leases,
                rounds,
                FinalizeSettings.from_config(ctx.config, writable.root),
                ctx.config,
            )
            result = finalizer.finalize(round_id)
    except StoreBusy:  # another writer holds the store: print what is stored
        return "busy"
    if result.status in ("busy", "lease_lost", "deferred"):
        return "busy"
    return "skipped" if result.status == "skipped" else "done"


def show_command(ctx: Context) -> CommandResult:
    """One read-only snapshot, unless a ``running`` or ``escalated`` round is finalized first
    (without ``--no-refresh``): then the view is read again after the finalize."""
    result, target = _show_view(ctx, None)
    if target is None:
        return result
    return _show_view(ctx, _finalize(ctx, target))[0]


def _show_view(ctx: Context, finalize: str | None) -> tuple[CommandResult, str | None]:
    """The view, and the round to finalize first when ``finalize`` is None and one is due."""
    args = ctx.args
    with Store.open(readonly=True) as store, store.read_snapshot():
        item_id, n = _resolve(store, ctx)
        conn = store.conn
        item = views.item_by_id(conn, item_id)
        if item is None:
            raise RefNotFound(f"no item {item_id}")
        if n is None:
            rnd = item["latest_round"]
        else:
            rnd = views.round_by_n(conn, item_id, n)
            if rnd is None:
                raise CliError("not_found", f"item {item_id} has no round {n}")
        refresh = (
            rnd is not None
            and finalize is None
            and not args.no_refresh
            and rnd["state"] in ("running", "escalated")
        )
        if refresh and rnd is not None:
            return CommandResult(None), str(rnd["id"])
        if args.draft:
            return _draft(store, rnd), None
        revisions = (
            []
            if rnd is None
            else [
                {
                    "n": r.n,
                    "kind": r.kind,
                    "sha256": r.sha256,
                    "size": r.size,
                    "author": r.author,
                    "created_at": r.created_at,
                }
                for r in store.list_revisions(rnd["id"])
            ]
        )
        hooks = [] if rnd is None else views.hook_records(store, item_id, rnd["n"])
        max_rounds = ctx.config.for_repo(item["repo"]).max_rounds
        actions = views.next_actions(conn, item, rnd, max_rounds)
    data = {
        "item": item,
        "round": rnd,
        "revisions": revisions,
        "hooks": hooks,
        "next_actions": actions,
        "finalize": None if rnd is None else (finalize or "skipped"),
    }
    return CommandResult(data, _show_lines(item, rnd, revisions, hooks, actions)), None


def _draft(store: Store, rnd: dict[str, Any] | None) -> CommandResult:
    if rnd is None or rnd["revision"] is None:
        raise CliError("not_found", "the round has no draft yet")
    revs = store.list_revisions(rnd["id"])
    if not revs:
        raise CliError("not_found", "the round has no stored revision")
    raw = store.get_revision(rnd["id"], revs[-1].n)
    try:
        doc = json.loads(raw.decode("utf-8", "surrogateescape"))
    except ValueError:
        raise StoreCorrupt("the stored draft is not JSON") from None
    if not isinstance(doc, dict):
        raise StoreCorrupt("the stored draft is not a JSON object")
    return CommandResult(doc, dumps_ascii(doc, indent=2).splitlines())


MAX_HOOK_LINES: Final = 20


def _gate_line(label: str, gate: object) -> str | None:
    if not isinstance(gate, dict):
        return None
    parts = [_s(gate.get("policy"), 64), _s(gate.get("state"), 32)]
    parts.append(f"decision {_s(gate.get('decision') or 'none', 64)}")
    if gate.get("error"):
        parts.append(f"error {_s(gate['error'], 64)}")
    if gate.get("outcome"):
        parts.append(f"outcome {_s(gate['outcome'], 64)}")
    return f"  {label}: " + ", ".join(parts)


def _hook_lines(hooks: list[dict[str, Any]]) -> list[str]:
    lines = []
    for hook in hooks[:MAX_HOOK_LINES]:
        timed_out = ", timed out" if hook.get("timed_out") else ""
        lines.append(
            f"  hook {_s(hook.get('hook'), 64)}: exit {_s(hook.get('exit_code'), 16)}{timed_out},"
            f" {_s(hook.get('duration_ms'), 16)} ms"
        )
    if len(hooks) > MAX_HOOK_LINES:
        lines.append(f"  ... and {len(hooks) - MAX_HOOK_LINES} more hooks")
    return lines


HEAD_VERIFIED_FALSE: Final = (
    "warning: head_verified_false: an earlier approval exists that the host may not count for"
    " this head and base"
)


def _approval_line(approval: dict[str, Any]) -> str:
    """One line for the round's approval record (every value sanitized)."""
    state = approval.get("state")
    if state == "approved":
        result = approval.get("result")
        review = result.get("review_id") if isinstance(result, dict) else None
        text = "approved" + (f" (review {_s(review, 128)})" if review else "")
        return f"  approval: {text} at head {_s(approval.get('head_sha'), 64)}"
    if state == "not_approved":
        error = approval.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        return f"  approval: not_approved ({_s(code or 'unknown', 64)})"
    return "  approval: approving" + (" (unconfirmed)" if approval.get("uncertain") else "")


def _show_lines(
    item: dict[str, Any],
    rnd: dict[str, Any] | None,
    revisions: list[Any],
    hooks: list[dict[str, Any]],
    actions: list[str],
) -> list[str]:
    reason = f" ({item['skip_reason']})" if item["skip_reason"] else ""
    lines = [
        f"item {item['id']}: {item['state']}{reason}",
        f"pr: {_s(item['pr'])}",
        f"instance: {_s(item['instance'])}" if item["instance"] else "instance: none",
        f"rounds: {item['rounds']}" + ("  unreachable" if item["unreachable"] else ""),
    ]
    if rnd is None:
        lines.append("round: none")
    else:
        lines.append(f"round {rnd['id']}: {rnd['state']}")
        for key in ("queue_reason", "stale_reason", "closed_reason", "phase", "run_id", "job_id"):
            if rnd[key]:
                lines.append(f"  {key}: {_s(rnd[key])}")
        lines.append(f"  head: {_s(rnd['head_sha'])}  base: {_s(rnd['base_ref'])}")
        lines.append(f"  tier: {rnd['tier']}  attempt: {rnd['attempt']}")
        if rnd["tier_reasons"]:
            lines.append("  tier reasons: " + ", ".join(_s(r, 64) for r in rnd["tier_reasons"]))
        if rnd["stale_head_sha"] or rnd["stale_since"]:
            lines.append(
                f"  stale head: {_s(rnd['stale_head_sha'] or 'unknown', 64)}"
                f"  since: {_s(rnd['stale_since'] or 'unknown', 64)}"
            )
        for label, key in (("post gate", "post_gate"), ("approve gate", "approve_gate")):
            gate_line = _gate_line(label, rnd[key])
            if gate_line is not None:
                lines.append(gate_line)
        revert_line = _revert_line(rnd["approve_gate"])
        if revert_line is not None:
            lines.append(revert_line)
        if rnd["auto_blocked_by"]:
            lines.append(
                "  auto blocked by: " + ", ".join(_s(c, 64) for c in rnd["auto_blocked_by"])
            )
        if isinstance(rnd.get("approval"), dict):
            lines.append(_approval_line(rnd["approval"]))
            result = rnd["approval"].get("result")
            if isinstance(result, dict) and result.get("head_verified") is False:
                lines.append("  " + HEAD_VERIFIED_FALSE)
        if rnd["failure"]:
            lines.append(f"  failure: {_s(json.dumps(rnd['failure']))}")
        if rnd["reject_reason"]:
            lines.append(f"  rejected: {_s(rnd['reject_reason'])}")
        lines.append(f"  revisions: {len(revisions)}")
        lines.extend(_hook_lines(hooks))
    lines.append("next: " + (", ".join(actions) if actions else "nothing"))
    return lines


def _revert_line(record: object) -> str | None:
    """``revert outcome: <state>`` of the approve gate record (the revert detector's memory), or
    None when it has none. Only the enum and the attempt count are printed."""
    found = record.get("revert_outcome") if isinstance(record, dict) else None
    if not isinstance(found, dict):
        return None
    attempts = found.get("attempts")
    count = attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else "?"
    return f"  revert outcome: {_s(found.get('state'), 16)} ({count} call(s))"


# --- status -------------------------------------------------------------------------------

_HOST_RE: Final = GRAMMARS["host"]
_TS_RE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_CODE_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _last_poll(
    doc: object, failures: dict[str, int]
) -> tuple[dict[str, Any] | None, int, dict[str, int]]:
    """The stored last-poll document, checked field by field (anything else is dropped)."""
    if not isinstance(doc, dict):
        return None, 0, {}
    start, end = doc.get("started_at"), doc.get("finished_at")
    if not (isinstance(start, str) and _TS_RE.fullmatch(start)):
        return None, 0, {}
    if not (isinstance(end, str) and _TS_RE.fullmatch(end)):
        return None, 0, {}
    hosts: list[dict[str, Any]] = []
    raw_hosts = doc.get("hosts")
    for h in raw_hosts if isinstance(raw_hosts, list) else []:
        if not isinstance(h, dict) or not isinstance(h.get("host"), str):
            continue
        if not _HOST_RE.fullmatch(h["host"]) or len(h["host"]) > 261:
            continue
        err = h.get("error")
        deferred = h.get("snapshots_deferred")
        complete = h.get("complete")
        hosts.append(
            {
                "host": h["host"],
                "complete": complete if isinstance(complete, bool) else None,
                "error": err if isinstance(err, str) and _CODE_RE.fullmatch(err) else None,
                "consecutive_failures": failures.get(h["host"], 0),
                "snapshots_deferred": deferred
                if isinstance(deferred, int) and not isinstance(deferred, bool) and deferred >= 0
                else 0,
            }
        )
    oos = doc.get("out_of_scope")
    out_of_scope = oos if isinstance(oos, int) and not isinstance(oos, bool) and oos >= 0 else 0
    undecided: dict[str, int] = {}
    raw = doc.get("undecided")
    if isinstance(raw, dict):
        for why, count in raw.items():
            if (
                isinstance(why, str)
                and _CODE_RE.fullmatch(why)
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count >= 0
            ):
                undecided[why] = count
    return {"started_at": start, "finished_at": end, "hosts": hosts}, out_of_scope, undecided


def status_command(ctx: Context) -> CommandResult:
    settings = ctx.config.settings
    now = time.time()
    with Store.open(readonly=True) as store, store.read_snapshot():
        conn = store.conn
        c = views.counts(conn)
        since = views.day_start(now, settings.limits.timezone)
        started = views.rounds_started_today(conn, since)
        last, out_of_scope, undecided = _last_poll(
            pollstate.get_json(conn, pollstate.META_LAST_POLL), pollstate.consecutive_failures(conn)
        )
        repos = [r[0] for r in conn.execute("SELECT DISTINCT repo FROM items ORDER BY repo")]
        watches = dict(
            conn.execute("SELECT state, count(*) FROM revert_watches GROUP BY state").fetchall()
        )
        pending = pollstate.load_nudge(conn)
        unmatched = pollstate.unmatched_repo_keys(
            list(settings.repos),
            list(settings.hosts),
            pollstate.get_json(conn, pollstate.META_SEEN),
            now,
        )
    gatectl = gate.status_stats(ctx.config, repos)
    data = {
        "items": c["items"],
        "rounds": c["rounds"],
        "skipped": c["skipped"],
        "today": {"rounds_started": started, "limit": settings.limits.rounds_per_day},
        "waiting": c["waiting"],
        "last_poll": last,
        "out_of_scope": out_of_scope,
        "unmatched_repo_keys": unmatched,
        "gatectl": gatectl,
        "revert": {
            "enabled": settings.revert.enabled,
            "watching": int(watches.get("watching", 0)),
            "found": int(watches.get("found", 0)),
            "filed": int(watches.get("filed", 0)),
        },
        "nudge": {
            "pending": pending is not None,
            "pending_since": None if pending is None else _epoch_ts(pending.row.since),
            "requests": None if pending is None else pending.row.count,
        },
    }
    return CommandResult(data, _status_lines(data, undecided))


def _epoch_ts(epoch: int) -> str:
    return format_utc(datetime.fromtimestamp(epoch, UTC))


def _status_lines(data: dict[str, Any], undecided: dict[str, int]) -> list[str]:
    def nonzero(d: dict[str, int]) -> str:
        parts = [f"{k} {v}" for k, v in d.items() if v]
        return ", ".join(parts) if parts else "none"

    lim = data["today"]["limit"]
    lines = [
        "items: " + nonzero(data["items"]),
        "rounds: " + nonzero(data["rounds"]),
        "skipped: " + nonzero(data["skipped"]),
        f"today: {data['today']['rounds_started']} started, limit {lim if lim else 'off'}",
        "waiting: " + nonzero(data["waiting"]),
    ]
    last = data["last_poll"]
    if last is None:
        lines.append("last poll: never")
    else:
        lines.append(f"last poll: {last['started_at']} to {last['finished_at']}")
        for h in last["hosts"]:
            err = f" error {_s(h['error'], 64)}" if h["error"] else ""
            comp = {True: "complete", False: "incomplete", None: "unknown"}[h["complete"]]
            lines.append(
                f"  {_s(h['host'], 261)}: {comp}{err}, {h['consecutive_failures']} failing, "
                f"{h['snapshots_deferred']} deferred"
            )
    lines.append(f"out of scope: {data['out_of_scope']}")
    for why, count in sorted(undecided.items()):
        lines.append(f"undecided ({_s(why, 64)}): {count}")
    for key in data["unmatched_repo_keys"]:
        lines.append(f"config key matches no seen repo: {_s(key)}")
    rev = data["revert"]
    lines.append(
        f"revert detector: {'on' if rev['enabled'] else 'off'}, watching {rev['watching']}, "
        f"found {rev['found']}, filed {rev['filed']}"
    )
    nudge = data["nudge"]
    if nudge["pending"]:
        lines.append(
            f"early poll: {nudge['requests']} request(s) pending since {nudge['pending_since']}"
        )
    else:
        lines.append("early poll: none pending")
    stats = data["gatectl"]
    if isinstance(stats, str):
        lines.append("gatectl: " + stats)
    else:
        lines.append(f"gatectl: {len(stats)} policy record(s)")
        for entry in stats:
            rec = entry["stats"]
            lines.append(
                f"  {_s(entry['policy'], 64)} {_s(entry['repo'], 261)}: "
                f"{_s(str(rec.get('recommend')), 32)}, "
                f"upper bound {_s(str(rec.get('upper_bound')), 32)}"
            )
    return lines


# --- logs ---------------------------------------------------------------------------------

LOGS_DEFAULT_LIMIT: Final = 200
MAX_RUNS_SHOWN: Final = 20
MAX_RUN_BYTES: Final = 1 << 20


def _event_record(event: Any) -> dict[str, Any] | None:
    """One stored event as the ``log.jsonl`` record it mirrors, or None when it does not fit the
    record's grammar (a row that the log would refuse is not shown as if it were a record)."""
    specs = EVENT_SPECS.get(event.kind)
    if specs is None or not isinstance(event.data, dict) or set(event.data) - set(specs):
        return None
    try:
        body = {k: specs[k].check(v, k) for k, v in event.data.items()}
    except LogRecordInvalid:
        return None
    if any(name not in body for name in EVENT_REQUIRED[event.kind]):
        return None
    return {"ts": event.ts, "level": event.level, "event": event.kind, **body}


def _run_view(ctx: Context, run_id: str) -> dict[str, Any] | None:
    """``review-run show <run> --no-refresh --json``, passed through. Anything that does not come
    back as one small JSON object is left out (the output is untrusted and capped)."""
    result = gateway.review_run(
        ctx.config.settings.review_run_cmd, ["show", run_id, "--no-refresh", "--json"]
    )
    if result.outcome is not gateway.Outcome.EXITED or result.returncode != 0:
        return None
    if len(result.stdout) > MAX_RUN_BYTES:
        return None
    try:
        doc = json.loads(result.stdout)
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def logs_command(ctx: Context) -> CommandResult:
    args = ctx.args
    limit = args.limit if args.limit is not None else LOGS_DEFAULT_LIMIT
    with Store.open(readonly=True) as store, store.read_snapshot():
        item_id, n = _resolve(store, ctx)
        if n is not None and views.round_by_n(store.conn, item_id, n) is None:
            raise CliError("not_found", f"item {item_id} has no round {n}")
        stored = store.list_events(item_id, round_n=n, limit=limit)
        run_ids: list[str] = []
        if args.run:
            for rnd in views.rounds_of_item(store.conn, item_id):
                if n is not None and rnd["n"] != n:
                    continue
                for run_id in [*rnd["run_ids"], rnd["run_id"]]:
                    if isinstance(run_id, str) and run_id not in run_ids:
                        run_ids.append(run_id)
    records = [r for r in (_event_record(e) for e in stored) if r is not None]
    runs: list[dict[str, Any]] = []
    not_shown = max(0, len(run_ids) - MAX_RUNS_SHOWN)
    for run_id in run_ids[:MAX_RUNS_SHOWN]:
        shown = _run_view(ctx, run_id)
        if shown is not None:
            runs.append(shown)
    lines = [_log_line(r) for r in records]
    dropped = len(stored) - len(records)
    if dropped:
        lines.append(f"{dropped} stored event(s) not shown (not valid log records)")
    for run in runs:
        lines.append("run: " + _s(dumps_ascii(run), 1024))
    if not_shown:
        lines.append(f"{not_shown} run(s) not shown (at most {MAX_RUNS_SHOWN} are fetched)")
    return CommandResult({"item": item_id, "events": records, "runs": runs}, lines)


def _log_line(record: dict[str, Any]) -> str:
    rest = " ".join(
        f"{k}={_s(json.dumps(v, ensure_ascii=True), 96)}"
        for k, v in record.items()
        if k not in ("ts", "level", "event")
    )
    return f"{record['ts']} {record['level']} {record['event']} {rest}".rstrip()
