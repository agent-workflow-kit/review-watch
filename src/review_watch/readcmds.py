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
from typing import Any, Final

from . import pollstate, views
from .command import CommandResult, Context
from .discover import check_repo_filter
from .errors import CliError, usage_error
from .log import PR_RE
from .sanitize import GRAMMARS, dumps_ascii, sanitize_text
from .store import RefNotFound, Store, StoreCorrupt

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


def show_command(ctx: Context) -> CommandResult:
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
        if args.draft:
            return _draft(store, rnd)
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
    # TODO(#28): finalize a running or escalated round first with
    # ``finalize.Finalizer.finalize`` (#23; needs a writable store and the round's lease); until
    # then nothing is finalized and the stored row is printed.
    finalize = None if rnd is None else "skipped"
    data = {
        "item": item,
        "round": rnd,
        "revisions": revisions,
        "hooks": hooks,
        "next_actions": actions,
        "finalize": finalize,
    }
    return CommandResult(data, _show_lines(item, rnd, revisions, hooks, actions))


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
        if rnd["auto_blocked_by"]:
            lines.append(
                "  auto blocked by: " + ", ".join(_s(c, 64) for c in rnd["auto_blocked_by"])
            )
        if rnd["failure"]:
            lines.append(f"  failure: {_s(json.dumps(rnd['failure']))}")
        if rnd["reject_reason"]:
            lines.append(f"  rejected: {_s(rnd['reject_reason'])}")
        lines.append(f"  revisions: {len(revisions)}")
        lines.extend(_hook_lines(hooks))
    lines.append("next: " + (", ".join(actions) if actions else "nothing"))
    return lines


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
        unmatched = pollstate.unmatched_repo_keys(
            list(settings.repos),
            list(settings.hosts),
            pollstate.get_json(conn, pollstate.META_SEEN),
            now,
        )
    data = {
        "items": c["items"],
        "rounds": c["rounds"],
        "skipped": c["skipped"],
        "today": {"rounds_started": started, "limit": settings.limits.rounds_per_day},
        "waiting": c["waiting"],
        "last_poll": last,
        "out_of_scope": out_of_scope,
        "unmatched_repo_keys": unmatched,
        "gatectl": "not_configured",  # TODO(#33): the stats branch (stage 5)
    }
    return CommandResult(data, _status_lines(data, undecided))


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
    lines.append("gatectl: " + data["gatectl"])
    return lines
