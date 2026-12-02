"""Hook execution, payloads, the outbox and the pre-round hook (issue #26).

What lives here:

* :class:`HookSet` / :func:`build_hook_set`: the configured hooks plus ``--hook`` flag entries
  (appended, validated; a flag command is one line of printable text).
* :func:`run_hook`: one hook through ``gateway.run`` (``sh -c``, own process group, the payload
  as JSON on stdin, ``REVIEW_WATCH_HOOK``/``_ID``/``_OBJECT_TYPE`` in the environment, a
  timeout, stdout capped at :data:`STDOUT_CAP`). Payload and every other external text travel on
  stdin only, never in argv or env. A refusal of the gateway (a command naming ``tmux``,
  ``crontab``, ``ssh-add`` or ``launchctl`` in command position, an unencodable command) is a
  failed run (``outcome: refused``), never an exception and never a change of the exit code.
* payload builders (:func:`pre_round_payload`, :func:`post_draft_body`, :func:`post_post_body`,
  :func:`attention_body`): documents of ``schemas/hooks/*.json``. Post-hook bodies are stored in
  the outbox without ``event_id``; delivery adds the row's ``event_id``.
* :class:`PreRoundRunner`: the ``rounds.PreRoundHook`` adapter (exit 0 allow, 13 escalate, any
  other outcome, a timeout included, a veto; fail closed).
* :func:`enqueue_attention` and friends: outbox rows written in the caller's transaction;
  :func:`enqueue_outcome` enqueues what a creation outcome says; :func:`reconcile_attention`
  closes the crash window between a ``round_not_created`` record and its enqueue.
* :class:`OutboxDeliverer`: at-least-once delivery of outbox rows, one pass at a time.

Decisions (the interface leaves them open; each has a test):

* **Survivors.** A hook ends when its leader exits. Processes it left behind are not tracked and
  not killed (the gateway drains the pipes for a short grace and lets go); a hook that wants to
  detach may. A timeout, a cancellation and an oversized output kill the whole group.
* **Environment.** The hook inherits the tool's environment (the interface has no ``token_env``)
  with the three documented variables set over it.
* **Failure of a post hook** (non-zero exit, timeout, refusal, oversized output) leaves the
  outbox row pending: retried by a later pass with exponential backoff (``backoff_base`` doubling
  up to ``backoff_cap``), at most ``max_attempts`` attempts (default 12, about seven hours), then
  the row is marked delivered and recorded as dead in ``meta`` (``ob:<hash of event id>``) with a
  warning (``hook_delivery_dead``). Other rows never wait for it. A stored backoff stamp further
  than ``backoff_cap`` in the future (the clock stepped back) is rewritten to
  ``now + backoff_cap``. With several hooks for one event a retry reruns all of them
  (receivers deduplicate on ``event_id``). An event with no configured hook is marked delivered
  without running anything.
* **Claim.** One pass at a time holds the ``outbox`` lease (kept alive by a heartbeat; a lost
  lease cancels the hooks in flight and the pass writes nothing more). A second process gets
  ``locked`` and does nothing: it cannot deliver a row twice because rows are read after the
  claim and only the claim holder marks them.
* **Async.** An ``async`` entry runs on a worker thread (at most :data:`ASYNC_WORKERS` at once)
  beside the sync entries and the next rows, supervised by its own timeout; the pass joins the
  workers before it returns (so nothing runs unsupervised after the process exits) and the row
  is marked delivered only when all of its entries finished.
* **Hook records** go to the store's ``events`` table (kind ``hook_result``, item scoped) and
  ``log.jsonl`` (``hook_result``): exit code, duration, flags, decision ids; never output text.
  Copying the other item events into ``log.jsonl`` is the cycle's job (``logsync``, which skips
  ``hook_result``); only the direct write here goes to the log.
* A hook's ``decision_id`` output is a JSON object with exactly that key (a string or a list);
  anything else is ignored with a warning, each id must match its grammar (a bad one is dropped)
  and more than 16 per hook drop them all.
* **Text** (#47, D-25). With a template for a post hook, delivery adds one optional top-level
  ``text`` field to that hook's stdin payload (every entry, ``--hook`` entries included), rendered
  at each attempt from the checked payload; the outbox row, argv, the environment and the logs
  never hold it. A render failure sends the hook's default text and logs ``template_fallback``;
  a hook without a template gets exactly the 0.x payload.

The poll cycle calls :func:`reconcile_attention` and ``OutboxDeliverer.run`` at step 13
(``poll._hooks_step``), passing ``templates=settings.templates.by_hook()``.
``resume`` of a held round builds ``PreRoundRunner(..., escalation_is_allow=True)`` (``humanact``).
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from . import gateway, noticetext
from .command import CommandResult, Context, Handler
from .errors import usage_error
from .items import ItemRow, Items
from .leases import HEARTBEAT_SECONDS, Heartbeat, Lease, LeaseHeld, LeaseLost, Leases
from .log import LogWriter
from .rounds import Attention, Created, NotCreated, PreRoundRequest, PreRoundResult, RoundRow
from .sanitize import check_pr_limits, is_valid_id, sanitize_text
from .store import (
    OutboxEvent,
    Store,
    StoreError,
    StoreInputError,
    capture_outbox,
    check_ts,
    format_utc,
)

HOOK_NAMES: Final = ("pre-round", "post-draft", "post-attention", "post-post")
POST_HOOKS: Final = HOOK_NAMES[1:]
DEFAULT_TIMEOUT: Final = 30.0
MAX_FLAG_HOOKS: Final = 16
MAX_COMMAND_LENGTH: Final = 4096
STDOUT_CAP: Final = 32 * 1024 * 1024  # the interface cap on child stdout
MAX_PAYLOAD_BYTES: Final = 64 * 1024
MAX_DECISION_IDS: Final = 16
_MAX_ID_DOC_BYTES: Final = 64 * 1024
STDERR_SHOWN: Final = 256
OUTBOX_LEASE: Final = "outbox"
ASYNC_WORKERS: Final = 4
_COMMON: Final = frozenset(
    {"tool", "hook", "object_type", "object_id", "repo", "labels", "pr", "item", "n", "head_sha"}
)
PAYLOAD_KEYS: Final[Mapping[str, frozenset[str]]] = {
    "pre-round": frozenset(
        {"tool", "hook", "object_type", "object_id", "repo", "labels", "pr", "item", "n"}
        | {"head_sha", "tier", "tier_reasons", "trigger", "forced"}
    ),
    "post-draft": _COMMON
    | {"event_id", "draft_id", "tier", "verdict", "severity_counts", "coverage_status"},
    "post-attention": _COMMON | {"event_id", "reason", "details"},
    "post-post": _COMMON
    | {"event_id", "actor", "decision_ids", "review_id", "automatic", "reanchored", "edited"},
}
ATTENTION_DETAIL_KEYS: Final = (
    "kind",
    "failure_reason",
    "retryable",
    "stale_reason",
    "host",
    "consecutive_failures",
    "code",
    "waiting",
)
ATTENTION_REASONS: Final = (
    "escalated",
    "stale",
    "failed",
    "round_limit",
    "daily_limit",
    "poll_failed",
    "submit_failed",
    "post_failed",
)
_ITEM_REASONS: Final = frozenset({"round_limit", "daily_limit"})
_KINDS: Final = ("session", "pre_run", "pre_round")
_STALE_REASONS: Final = ("stale_head", "retargeted")
_FAILURE_REASONS: Final = (
    "prefetch_failed", "stale_head", "too_large", "launch_failed", "canceled", "session_failed",
    "unreported", "killed", "timeout", "lost", "runner_lost", "agent_gone", "expired",
    "implicit_done", "artifact_missing", "artifact_mismatch", "skill_missing",
    "artifact_invalid", "internal", "no_run", "draft_invalid", "pre_run_vetoed", "launch_usage",
    "tool_missing", "tool_too_old", "no_tmux", "state_unsafe", "schema_newer", "plugin_changed",
    "lower_failed", "not_open", "unknown_host", "lower_refused", "lower_contract_mismatch",
)  # fmt: skip
_CODES: Final = (
    "tool_missing",
    "tool_too_old",
    "no_tmux",
    "schema_newer",
    "state_unsafe",
    "plugin_changed",
    "pass_env_undefined",
    "quick_action_ran",
    "approved_stale_head",
    "audit_failed",
)
_TRIGGERS: Final = ("first_sight", "new_request", "re_request", "skip_cleared", "rerun")
_VERDICTS: Final = ("approve", "comment", "request_changes")
_COVERAGE: Final = ("full", "partial")
_SEVERITIES: Final = ("blocker", "major", "minor", "nit", "info", "unspecified")

_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
_PR_RE: Final = re.compile(_HOST + r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}")
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_DRAFT_RE: Final = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_ACTOR_RE: Final = re.compile(r"(human|auto):[A-Za-z0-9._@-]{1,64}")
_TIER_REASON_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _valid_pr(pr: str) -> bool:
    if _PR_RE.fullmatch(pr) is None:
        return False
    try:
        check_pr_limits(pr)
    except ValueError:
        return False
    return True


class HookConfigError(StoreInputError):
    """A hook command, a payload or a stored hook document is not acceptable."""


# --- configuration ----------------------------------------------------------------------


@dataclass(frozen=True)
class HookSpec:
    """One configured hook entry. ``timeout`` is in seconds (more than 0, at most 600)."""

    name: str
    cmd: str
    timeout: float = DEFAULT_TIMEOUT
    is_async: bool = False


@dataclass(frozen=True)
class HookSet:
    """The hook entries of one invocation, in order, by hook name."""

    by_name: Mapping[str, tuple[HookSpec, ...]] = field(default_factory=dict)

    def for_hook(self, name: str) -> tuple[HookSpec, ...]:
        return self.by_name.get(name, ())


def check_command(cmd: object, *, flag: bool = False) -> str:
    """A hook command: non-blank, no control, format or line-separator characters (Unicode
    categories C* and Zl, Zp; a tab is fine, a newline only outside a flag), at most 4096 UTF-8
    bytes."""
    if not isinstance(cmd, str) or not cmd.strip():
        raise HookConfigError("a hook command must not be blank")
    if len(cmd.encode("utf-8", "surrogatepass")) > MAX_COMMAND_LENGTH:
        raise HookConfigError(f"a hook command is at most {MAX_COMMAND_LENGTH} bytes")
    allowed = "\t" if flag else "\t\n"
    for ch in cmd:
        if ch in allowed:
            continue
        category = unicodedata.category(ch)
        if category[0] == "C" or category in ("Zl", "Zp"):
            raise HookConfigError("a hook command holds a control or invisible character")
    return cmd


def _attr(name: str) -> str:
    return name.replace("-", "_")


def build_hook_set(configured: object | None, flags: Sequence[tuple[str, str]] = ()) -> HookSet:
    """Configured entries (the ``hooks`` config section) plus ``--hook`` flags, flags last.

    A flag entry runs synchronously with the default timeout (30 s).
    """
    if len(flags) > MAX_FLAG_HOOKS:
        raise HookConfigError(f"at most {MAX_FLAG_HOOKS} --hook flags")
    by: dict[str, list[HookSpec]] = {name: [] for name in HOOK_NAMES}
    if configured is not None:
        for name in HOOK_NAMES:
            for entry in getattr(configured, _attr(name), ()):
                by[name].append(
                    HookSpec(
                        name,
                        check_command(entry.cmd),
                        float(entry.timeout_seconds),
                        bool(getattr(entry, "async_", False)),
                    )
                )
    for name, cmd in flags:
        if name not in by:
            raise HookConfigError("unknown hook name")
        by[name].append(HookSpec(name, check_command(cmd, flag=True)))
    return HookSet({k: tuple(v) for k, v in by.items() if v})


# --- payloads ---------------------------------------------------------------------------


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise HookConfigError(f"hook payload: {what} is not valid")


def _is_int(value: object, low: int, high: int | None = None) -> bool:
    return type(value) is int and value >= low and (high is None or value <= high)


def _labels(item: str | None, n: int | None, pr: str | None) -> list[str]:
    out: list[str] = []
    if item is not None:
        out.append(f"rw-item={item}")
    if n is not None:
        out.append(f"rw-round={n}")
    if pr is not None:
        out.append(f"pr={pr}")
    return out


def _base(
    hook: str,
    object_type: str,
    object_id: str,
    repo: str | None,
    pr: str | None,
    item: str | None,
    n: int | None,
    head_sha: str | None,
) -> dict[str, Any]:
    _need(repo is None or is_valid_id("repo_id", repo), "repo")
    _need(pr is None or _valid_pr(pr), "pr")
    _need(item is None or is_valid_id("item_id", item), "item")
    _need(n is None or _is_int(n, 1, 999_999_999), "n")
    _need(head_sha is None or _SHA_RE.fullmatch(head_sha) is not None, "head_sha")
    return {
        "tool": "review-watch",
        "hook": hook,
        "object_type": object_type,
        "object_id": object_id,
        "repo": repo,
        "labels": _labels(item, n if object_type == "round" else None, pr)
        if object_type != "host"
        else [],
        "pr": pr,
        "item": item,
        "n": n,
        "head_sha": head_sha,
    }


def pre_round_payload(*, repo: str, request: PreRoundRequest) -> dict[str, Any]:
    """The ``pre-round`` document (no ``event_id``: it is not delivered later)."""
    _need(is_valid_id("item_id", request.item), "item")
    _need(_is_int(request.n, 1, 999_999_999), "n")
    object_id = f"{request.item}#{request.n}"
    _need(is_valid_id("round_id", object_id), "object_id")
    _need(is_valid_id("repo_id", repo), "repo")
    _need(_is_int(request.tier, 0, 3), "tier")
    _need(request.trigger in _TRIGGERS, "trigger")
    _need(type(request.forced) is bool, "forced")
    reasons = list(request.tier_reasons)
    _need(
        all(isinstance(r, str) and _TIER_REASON_RE.fullmatch(r) for r in reasons)
        and len(set(reasons)) == len(reasons),
        "tier_reasons",
    )
    base = _base(
        "pre-round",
        "round",
        object_id,
        repo,
        request.pr,
        request.item,
        request.n,
        request.head_sha,
    )
    _need(request.head_sha is not None, "head_sha")
    base.update(
        tier=request.tier, tier_reasons=reasons, trigger=request.trigger, forced=request.forced
    )
    return base


def _round_base(hook: str, item: ItemRow, rnd: RoundRow) -> dict[str, Any]:
    _need(rnd.item_id == item.id, "round of another item")
    _need(rnd.head_sha is not None, "head_sha")
    return _base(hook, "round", rnd.id, item.repo, item.pr, item.id, rnd.n, rnd.head_sha)


def post_draft_body(
    item: ItemRow,
    rnd: RoundRow,
    *,
    draft_id: str,
    verdict: str | None,
    severity_counts: Mapping[str, int] | None,
    coverage_status: str | None,
) -> dict[str, Any]:
    """The stored body of a ``post-draft`` event (``event_id`` is added at delivery)."""
    _need(isinstance(draft_id, str) and _DRAFT_RE.fullmatch(draft_id) is not None, "draft_id")
    _need(rnd.tier is not None and _is_int(rnd.tier, 0, 3), "tier")
    _need(verdict is None or verdict in _VERDICTS, "verdict")
    _need(coverage_status is None or coverage_status in _COVERAGE, "coverage_status")
    counts: dict[str, int] | None = None
    if severity_counts is not None:
        _need(
            set(severity_counts) == set(_SEVERITIES)
            and all(_is_int(v, 0) for v in severity_counts.values()),
            "severity_counts",
        )
        counts = {k: severity_counts[k] for k in _SEVERITIES}
    body = _round_base("post-draft", item, rnd)
    body.update(
        draft_id=draft_id,
        tier=rnd.tier,
        verdict=verdict,
        severity_counts=counts,
        coverage_status=coverage_status,
    )
    return body


def post_post_body(
    item: ItemRow,
    rnd: RoundRow,
    *,
    actor: str,
    decision_ids: Sequence[str],
    review_id: str | None,
    automatic: bool,
    reanchored: bool,
    edited: bool,
) -> dict[str, Any]:
    """The stored body of a ``post-post`` event."""
    _need(isinstance(actor, str) and _ACTOR_RE.fullmatch(actor) is not None, "actor")
    ids = list(decision_ids)
    _need(
        len(ids) <= MAX_DECISION_IDS and all(is_valid_id("decision_id", i) for i in ids),
        "decision_ids",
    )
    _need(review_id is None or is_valid_id("review_id", review_id), "review_id")
    _need(all(type(b) is bool for b in (automatic, reanchored, edited)), "flags")
    body = _round_base("post-post", item, rnd)
    body.update(
        actor=actor,
        decision_ids=ids,
        review_id=review_id,
        automatic=automatic,
        reanchored=reanchored,
        edited=edited,
    )
    return body


def _details(raw: Mapping[str, Any]) -> dict[str, Any]:
    unknown = set(raw) - set(ATTENTION_DETAIL_KEYS)
    _need(not unknown, "details key")
    out: dict[str, Any] = dict.fromkeys(ATTENTION_DETAIL_KEYS)
    out.update(raw)
    _need(out["kind"] is None or out["kind"] in _KINDS, "details.kind")
    _need(
        out["failure_reason"] is None or out["failure_reason"] in _FAILURE_REASONS,
        "failure_reason",
    )
    _need(out["stale_reason"] is None or out["stale_reason"] in _STALE_REASONS, "stale_reason")
    _need(out["retryable"] is None or type(out["retryable"]) is bool, "retryable")
    _need(out["host"] is None or is_valid_id("host", out["host"]), "details.host")
    _need(out["code"] is None or out["code"] in _CODES, "details.code")
    for key in ("consecutive_failures", "waiting"):
        _need(out[key] is None or _is_int(out[key], 0), key)
    return out


_ITEM_SQL: Final = "SELECT 1 FROM items WHERE id = ?"
_ROUND_SQL: Final = "SELECT item_id, n, head_sha FROM rounds WHERE id = ?"


def attention_body(store: Store, attention: Attention) -> dict[str, Any]:
    """The stored body of a ``post-attention`` event, built from the rows it names.

    Raises :class:`HookConfigError` for a reason, object type or detail outside the closed
    lists (never text), and :class:`StoreError` (``RefNotFound``) for a missing object.
    """
    reason, otype, oid = attention.reason, attention.object_type, attention.object_id
    _need(reason in ATTENTION_REASONS, "reason")
    expected = "host" if reason == "poll_failed" else "item" if reason in _ITEM_REASONS else "round"
    _need(otype == expected, "object_type for the reason")
    details = _details(attention.details)
    if otype == "host":
        _need(is_valid_id("host", oid) and not is_valid_id("item_id", oid), "host")
        body = _base("post-attention", "host", oid, None, None, None, None, None)
    elif otype == "item":
        row = Items(store).get(oid)
        body = _base("post-attention", "item", row.id, row.repo, row.pr, row.id, None, None)
    else:
        _need(is_valid_id("round_id", oid), "object_id")
        found = store.conn.execute(_ROUND_SQL, (oid,)).fetchone()
        if found is None:
            from .store import RefNotFound

            raise RefNotFound(f"no round {oid}")
        row = Items(store).get(found[0])
        head = found[2] if isinstance(found[2], str) and _SHA_RE.fullmatch(found[2]) else None
        body = _base("post-attention", "round", oid, row.repo, row.pr, row.id, found[1], head)
    body.update(reason=reason, details=details)
    return body


def enqueue_attention(store: Store, attention: Attention) -> str:
    """Queue one ``post-attention`` (joins the caller's transaction); returns its event id."""
    body = attention_body(store, attention)
    if attention.object_type == "host":
        return store.enqueue_outbox(None, "post-attention", body, host=attention.object_id)
    if attention.object_type == "item":
        return store.enqueue_outbox(attention.object_id, "post-attention", body)
    return store.enqueue_outbox(body["item"], "post-attention", body, round_id=attention.object_id)


def enqueue_post_draft(
    store: Store,
    item: ItemRow,
    rnd: RoundRow,
    *,
    draft_id: str,
    verdict: str | None,
    severity_counts: Mapping[str, int] | None,
    coverage_status: str | None,
) -> str:
    """Queue ``post-draft`` in the caller's transaction (the ``drafted`` transition's)."""
    body = post_draft_body(
        item,
        rnd,
        draft_id=draft_id,
        verdict=verdict,
        severity_counts=severity_counts,
        coverage_status=coverage_status,
    )
    return store.enqueue_outbox(item.id, "post-draft", body, round_id=rnd.id)


def enqueue_post_post(
    store: Store,
    item: ItemRow,
    rnd: RoundRow,
    *,
    actor: str,
    decision_ids: Sequence[str],
    review_id: str | None,
    automatic: bool,
    reanchored: bool,
    edited: bool,
) -> str:
    """Queue ``post-post`` in the caller's transaction (the ``posted`` transition's)."""
    body = post_post_body(
        item,
        rnd,
        actor=actor,
        decision_ids=decision_ids,
        review_id=review_id,
        automatic=automatic,
        reanchored=reanchored,
        edited=edited,
    )
    return store.enqueue_outbox(item.id, "post-post", body, round_id=rnd.id)


def enqueue_outcome(store: Store, outcome: Created | NotCreated) -> list[str]:
    """Enqueue the attentions of a creation outcome, in the call that sees it.

    A refusal's attention is enqueued only when its record was just written (``logged``): a
    repeat refusal carries none. A crash between the record and this call is closed by
    :func:`reconcile_attention`.
    """
    attention = outcome.attention
    if isinstance(outcome, NotCreated) and not outcome.logged:
        return []
    ids: list[str] = []
    with store.transaction():
        for each in attention:
            if each.reason == "round_limit" and _round_limit_queued(store, each.object_id):
                continue  # once per item until a round was created after the last one
            ids.append(enqueue_attention(store, each))
    return ids


_RECONCILE_LIMIT: Final = 100
# A ``round_limit`` outbox row of the item (``{item}`` is the item id expression) that no round
# created after it has retired: the one predicate of enqueue_outcome and reconcile_attention.
_LIMIT_QUEUED: Final = """
EXISTS (SELECT 1 FROM events o WHERE o.hook = 'post-attention' AND o.object_id = {item}
        AND json_extract(o.data, '$.reason') = 'round_limit'
        AND NOT EXISTS (SELECT 1 FROM rounds q WHERE q.item_id = {item} AND q.created_at > o.ts))
"""


def _round_limit_queued(store: Store, item_id: str) -> bool:
    sql = "SELECT " + _LIMIT_QUEUED.format(item=":item")
    return bool(store.conn.execute(sql, {"item": item_id}).fetchone()[0])


_LIMIT_ITEMS: Final = (
    """
SELECT e.item_id FROM events e
WHERE e.hook IS NULL AND e.kind = 'round_not_created' AND e.item_id IS NOT NULL
  AND json_extract(e.data, '$.reason') = 'round_limit'
  AND e.id = (SELECT max(x.id) FROM events x WHERE x.item_id = e.item_id AND x.hook IS NULL
              AND x.kind = 'round_not_created' AND json_extract(x.data, '$.reason') = 'round_limit')
  AND NOT {queued}
  AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.item_id = e.item_id AND r.created_at > e.ts)
ORDER BY e.id LIMIT ?
"""
).replace("{queued}", _LIMIT_QUEUED.format(item="e.item_id"))
_HELD_ROUNDS: Final = """
SELECT r.id FROM rounds r
WHERE r.state = 'queued' AND r.queue_reason = 'held'
  AND NOT EXISTS (SELECT 1 FROM events o WHERE o.hook = 'post-attention' AND o.object_id = r.id
                  AND json_extract(o.data, '$.reason') = 'escalated'
                  AND json_extract(o.data, '$.details.kind') = 'pre_round')
ORDER BY r.created_at LIMIT ?
"""


def reconcile_attention(store: Store, recorder: HookRecorder | None = None) -> list[str]:
    """Enqueue the creation attentions a crash lost; returns the new event ids.

    Covers a ``round_limit`` refusal whose record exists with no ``round_limit`` outbox row
    (since the last round created) and no round created since, and a ``held`` round with no
    ``pre_round`` escalation row. Idempotent: a second call finds nothing. A candidate whose row
    cannot be built (a corrupt or missing object) is skipped with a ``reconcile_skipped``
    warning; the others are still enqueued.
    """
    ids: list[str] = []
    with store.transaction():
        items = [r[0] for r in store.conn.execute(_LIMIT_ITEMS, (_RECONCILE_LIMIT,))]
        rounds = [r[0] for r in store.conn.execute(_HELD_ROUNDS, (_RECONCILE_LIMIT,))]
        wanted = [Attention("round_limit", "item", i, {}) for i in items] + [
            Attention("escalated", "round", r, {"kind": "pre_round"}) for r in rounds
        ]
        for each in wanted:
            store.conn.execute("SAVEPOINT reconcile_one")
            try:
                ids.append(enqueue_attention(store, each))
            except (StoreError, HookConfigError):
                store.conn.execute("ROLLBACK TO reconcile_one")
                if recorder is not None:
                    recorder.warning("reconcile_skipped", each.reason)
            finally:
                store.conn.execute("RELEASE reconcile_one")
    return ids


# --- running one hook -------------------------------------------------------------------


@dataclass(frozen=True)
class HookRun:
    """What one hook run came to. ``stderr`` is sanitized and capped; stdout is never kept."""

    hook: str
    outcome: str  # exited, timeout, cancelled, output_too_large, refused, not_found, spawn_failed
    exit_code: int | None
    duration_ms: int
    timed_out: bool
    is_async: bool = False
    stderr: str = ""
    decision_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.outcome == "exited" and self.exit_code == 0

    @property
    def verdict(self) -> str:
        """The ``pre-round`` reading: 0 allow, 13 escalate, everything else a veto."""
        if self.ok:
            return "allow"
        if self.outcome == "exited" and self.exit_code == 13:
            return "escalate"
        return "veto"


def _reject_constant(name: str) -> Any:
    raise ValueError(f"constant {name}")


def parse_decision_ids(stdout: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The decision ids a hook printed, and warning codes for what was dropped.

    Plain (non-JSON) output is ignored without a warning. A JSON document counts only as an
    object with exactly the key ``decision_id`` (a string or a list of strings).
    """
    text = stdout.strip()
    if not text:
        return (), ()
    if len(text) > _MAX_ID_DOC_BYTES:
        return (), ("hook_output_ignored",)
    try:
        doc = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        # Not JSON at all is ordinary chatter; JSON-looking text that fails is a warning.
        return (), (("hook_output_ignored",) if text[0] in "{[" else ())
    if not isinstance(doc, dict) or set(doc) != {"decision_id"}:
        return (), ("hook_output_ignored",)
    raw = doc["decision_id"]
    candidates = [raw] if isinstance(raw, str) else raw
    if not isinstance(candidates, list):
        return (), ("hook_output_ignored",)
    warnings: list[str] = []
    found: list[str] = []
    for each in candidates:
        if is_valid_id("decision_id", each):
            if each not in found:
                found.append(each)
        else:
            warnings.append("hook_decision_id_dropped")
    if len(found) > MAX_DECISION_IDS:
        return (), ("hook_decision_id_dropped",)
    return tuple(found), tuple(dict.fromkeys(warnings))


_OUTCOME_NAMES: Final = {
    gateway.Outcome.EXITED: "exited",
    gateway.Outcome.TIMEOUT: "timeout",
    gateway.Outcome.CANCELLED: "cancelled",
    gateway.Outcome.OUTPUT_TOO_LARGE: "output_too_large",
    gateway.Outcome.NOT_FOUND: "not_found",
    gateway.Outcome.SPAWN_FAILED: "spawn_failed",
}


def run_hook(
    spec: HookSpec,
    payload: Mapping[str, Any],
    *,
    object_type: str,
    object_id: str,
    cancel: threading.Event | None = None,
) -> HookRun:
    """Run one hook: ``sh -c <cmd>``, the payload on stdin, the documented variables in env.

    Never raises for the hook's own behavior (see :class:`HookRun`); a payload that cannot be
    encoded or is over :data:`MAX_PAYLOAD_BYTES` raises :class:`HookConfigError` before any
    process starts.
    """
    _need(object_type in ("round", "item", "host"), "object_type")
    _need(
        is_valid_id("round_id", object_id)
        or is_valid_id("item_id", object_id)
        or is_valid_id("host", object_id),
        "object_id",
    )
    try:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise HookConfigError("the hook payload is not JSON") from error
    if len(body) + 1 > MAX_PAYLOAD_BYTES:
        raise HookConfigError("the hook payload is too large")
    env = {
        "REVIEW_WATCH_HOOK": spec.name,
        "REVIEW_WATCH_ID": object_id,
        "REVIEW_WATCH_OBJECT_TYPE": object_type,
    }
    started = time.monotonic()
    try:
        result = gateway.run(
            ["sh", "-c", spec.cmd],
            timeout=spec.timeout,
            stdin=body + "\n",
            env=env,
            max_stdout=STDOUT_CAP,
            cancel=cancel,
        )
    except gateway.GatewayRefusal:
        return HookRun(spec.name, "refused", None, 0, False, spec.is_async)
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    outcome = _OUTCOME_NAMES[result.outcome]
    ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    if result.outcome is gateway.Outcome.EXITED:
        ids, warnings = parse_decision_ids(result.stdout)
    return HookRun(
        spec.name,
        outcome,
        result.returncode if result.outcome is gateway.Outcome.EXITED else None,
        elapsed,
        result.outcome is gateway.Outcome.TIMEOUT,
        spec.is_async,
        sanitize_text(result.stderr[:1024], limit=STDERR_SHOWN),
        ids,
        warnings,
    )


# --- records ----------------------------------------------------------------------------


class HookRecorder:
    """Writes hook results to the item's events and ``log.jsonl``; never raises for a sink."""

    def __init__(self, store: Store | None = None, writer: LogWriter | None = None) -> None:
        self.store = store
        self.writer = writer

    def record(
        self,
        run: HookRun,
        *,
        item_id: str | None = None,
        round_id: str | None = None,
        vetoed: bool = False,
    ) -> None:
        fields: dict[str, Any] = {
            "hook": run.hook,
            "exit_code": run.exit_code,
            "duration_ms": run.duration_ms,
            "timed_out": run.timed_out,
            "async": run.is_async,
            "vetoed": vetoed,
            "decision_ids": list(run.decision_ids),
        }
        level = "info" if run.ok else "warn"
        if round_id is not None:
            fields["round"] = round_id
        try:
            if self.writer is not None:
                self.writer.write("hook_result", level, **fields)
                for code in run.warnings:
                    self.warning(code, run.hook, round_id)
            if self.store is not None and item_id is not None:
                self.store.append_event(
                    item_id, "hook_result", fields, round_id=round_id, level=level
                )
        except Exception:  # a sink must never abort the caller's pass
            pass

    def warning(self, code: str, key: str, round_id: str | None = None) -> None:
        if self.writer is None:
            return
        extra = {} if round_id is None else {"round": round_id}
        try:
            self.writer.write("warning", "warn", code=code, key=key, **extra)
        except Exception:  # a sink must never abort the caller's pass
            pass


# --- pre-round --------------------------------------------------------------------------


class PreRoundRunner:
    """The ``rounds.PreRoundHook`` adapter: run every ``pre-round`` hook in order.

    Exit 0 continues, 13 escalates (the rest still run), anything else (another exit code, a
    signal, a timeout, a refusal, oversized output, a command that cannot start, an invalid
    payload) vetoes at once and later hooks do not run. A veto beats an escalation. Decision ids
    from every hook that ran are returned (at most 16). ``escalation_is_allow`` is the override of
    ``resume``. ``runs`` holds the runs of the last call.
    """

    def __init__(
        self,
        hooks: HookSet,
        *,
        repo: str,
        recorder: HookRecorder | None = None,
        escalation_is_allow: bool = False,
        cancel: threading.Event | None = None,
    ) -> None:
        self.hooks = hooks
        self.repo = repo
        self.recorder = recorder
        self.escalation_is_allow = escalation_is_allow
        self.cancel = cancel
        self.runs: list[HookRun] = []

    def __call__(self, request: PreRoundRequest) -> PreRoundResult:
        self.runs = []
        specs = self.hooks.for_hook("pre-round")
        if not specs:
            return PreRoundResult("allow")
        try:
            payload = pre_round_payload(repo=self.repo, request=request)
        except HookConfigError:
            return PreRoundResult("veto")
        ids: list[str] = []
        verdict = "allow"
        for spec in specs:
            try:
                run = run_hook(
                    spec,
                    payload,
                    object_type="round",
                    object_id=payload["object_id"],
                    cancel=self.cancel,
                )
            except HookConfigError:
                verdict = "veto"
                break
            self.runs.append(run)
            for each in run.decision_ids:
                if each not in ids:
                    ids.append(each)
            one = run.verdict
            if self.recorder is not None:
                self.recorder.record(run, item_id=request.item, vetoed=one == "veto")
            if one == "veto":
                verdict = "veto"
                break
            if one == "escalate" and not self.escalation_is_allow:
                verdict = "escalate"
        if len(ids) > MAX_DECISION_IDS:
            if self.recorder is not None:
                self.recorder.warning("hook_decision_id_dropped", "pre-round")
            ids = ids[:MAX_DECISION_IDS]
        return PreRoundResult(verdict, tuple(ids))


# --- the outbox -------------------------------------------------------------------------


@dataclass
class DeliveryReport:
    delivered: int = 0
    failed: int = 0
    dead: int = 0
    deferred: int = 0
    no_hooks: int = 0
    locked: bool = False


_META_GET: Final = "SELECT value FROM meta WHERE key = ?"
_META_SET: Final = (
    "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)"
    " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
)
_META_DEL: Final = "DELETE FROM meta WHERE key = ?"


OUTBOX_META_PREFIX: Final = "ob:"


def outbox_meta_key(event_id: str) -> str:
    """The ``meta`` key of an outbox row's delivery backoff record."""
    digest = hashlib.sha256(event_id.encode("utf-8", "surrogateescape")).hexdigest()
    return OUTBOX_META_PREFIX + digest[:40]


def _count(value: object) -> int:
    """A stored attempt count; anything but a non-negative int (bool excluded) reads as 0."""
    if type(value) is int and 0 <= value <= 1_000_000:
        return value
    return 0


def _parse_stamp(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


@dataclass
class _Pending:
    row: OutboxEvent
    runs: list[HookRun]
    futures: list[Future[HookRun]]


class OutboxDeliverer:
    """One delivery pass over the undelivered outbox rows (see the module docstring)."""

    def __init__(
        self,
        store: Store,
        leases: Leases,
        hooks: HookSet,
        *,
        recorder: HookRecorder | None = None,
        batch: int = 20,
        max_attempts: int = 12,
        backoff_base: float = 60.0,
        backoff_cap: float = 3600.0,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        scan: int = 500,
        templates: Mapping[str, str] | None = None,
        only: Collection[str] | None = None,
    ) -> None:
        if not (_is_int(batch, 1, 1000) and _is_int(max_attempts, 1, 100) and _is_int(scan, 1)):
            raise StoreInputError("batch, max_attempts and scan must be positive integers")
        if not (backoff_base > 0 and backoff_cap >= backoff_base):
            raise StoreInputError("backoff_base must be positive and at most backoff_cap")
        self.store = store
        self.leases = leases
        self.hooks = hooks
        self.recorder = recorder or HookRecorder()
        self.batch = batch
        self.max_attempts = max_attempts
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        self.deadline = deadline
        self.monotonic = monotonic
        self.scan = scan
        self.only = None if only is None else frozenset(only)  # event ids; None: every row
        self.cancel = threading.Event()
        try:
            self.templates = {
                hook: noticetext.compile_template(hook, text)
                for hook, text in (templates or {}).items()
            }
        except noticetext.TemplateError as error:
            raise HookConfigError(f"a notification template is not valid: {error}") from None

    # -- the claim (overridden by the mutation test) ---------------------------------------

    def _claim(self) -> Lease | None:
        try:
            return self.leases.acquire(OUTBOX_LEASE)
        except LeaseHeld:
            return None

    def _unclaim(self, lease: Lease) -> None:
        try:
            self.leases.release(lease)
        except StoreError:
            pass

    def _keep_alive(self, lease: Lease) -> Heartbeat | None:
        root = self.store.root
        leases = self.leases

        def open_leases() -> Leases:
            return Leases(
                Store.open(root), clock=leases.clock, platform=leases.platform, ttl=leases.ttl
            )

        beat = Heartbeat(
            open_leases,
            lease,
            interval=min(HEARTBEAT_SECONDS, leases.ttl / 2),
            on_lost=lambda _error: self.cancel.set(),
            clock=leases.clock,
            close_when_done=True,
        )
        beat.start()
        return beat

    def _still_ours(self, lease: Lease) -> bool:
        if self.cancel.is_set():
            return False
        try:
            self.leases.ensure_held(lease)
        except (LeaseLost, StoreError):
            self.cancel.set()
            return False
        return True

    # -- state in meta ---------------------------------------------------------------------

    def _state(self, event_id: str) -> dict[str, Any]:
        found = self.store.conn.execute(_META_GET, (outbox_meta_key(event_id),)).fetchone()
        if found is None:
            return {}
        try:
            doc = json.loads(found[0])
        except ValueError:
            return {}
        return doc if isinstance(doc, dict) else {}

    def _save(self, event_id: str, doc: Mapping[str, Any]) -> None:
        with self.store.transaction():
            self.store.conn.execute(
                _META_SET, (outbox_meta_key(event_id), json.dumps(doc), self.store.now())
            )

    def _forget(self, event_id: str) -> None:
        with self.store.transaction():
            self.store.conn.execute(_META_DEL, (outbox_meta_key(event_id),))

    def _due(self, row: OutboxEvent, now: datetime) -> bool:
        """False while the row's backoff runs. A stamp beyond one cap ahead is pulled in."""
        state = self._state(row.event_id)
        stamp = state.get("not_before")
        if not isinstance(stamp, str):
            return True
        try:
            until = _parse_stamp(check_ts(stamp))
        except (ValueError, StoreError):
            return True
        if until <= now:
            return True
        limit = now + timedelta(seconds=self.backoff_cap)
        if until > limit:
            state["not_before"] = format_utc(limit)
            self._save(row.event_id, state)
        return False

    # -- the pass --------------------------------------------------------------------------

    def _rows(self) -> Iterator[OutboxEvent]:
        """Undelivered rows in order, page by page: a row in backoff never uses up the window."""
        after = 0
        while True:
            page = self.store.pending_outbox(self.scan, after=after)
            if not page:
                return
            yield from page
            after = page[-1].seq

    def run(self) -> DeliveryReport:
        self.cancel.clear()  # a lost lease of an earlier pass must not stop this one
        report = DeliveryReport()
        lease = self._claim()
        if lease is None:
            report.locked = True
            return report
        beat = self._keep_alive(lease)
        executor: ThreadPoolExecutor | None = None
        pending: list[_Pending] = []
        try:
            started = self.monotonic()
            now = _parse_stamp(self.store.now())
            taken = 0
            for row in self._rows():
                if self.only is not None and row.event_id not in self.only:
                    continue
                if taken >= self.batch or self.cancel.is_set():
                    break
                if self.deadline is not None and self.monotonic() - started >= self.deadline:
                    break
                if not self._due(row, now):
                    report.deferred += 1
                    continue
                taken += 1
                specs = self.hooks.for_hook(row.hook)
                if not specs:
                    if self._still_ours(lease) and self.store.mark_outbox_delivered(row.event_id):
                        report.delivered += 1
                        report.no_hooks += 1
                    continue
                try:
                    payload = self._payload(row)
                except HookConfigError:
                    self._give_up(row, report, lease, "bad_payload")
                    continue
                payload = self._with_text(row, payload)
                if executor is None and any(s.is_async for s in specs):
                    executor = ThreadPoolExecutor(
                        max_workers=ASYNC_WORKERS, thread_name_prefix="hook-async"
                    )
                entry = _Pending(row, [], [])
                for spec in specs:
                    if spec.is_async and executor is not None:
                        entry.futures.append(executor.submit(self._one, spec, payload))
                    else:
                        entry.runs.append(self._one(spec, payload))
                pending.append(entry)
                if not entry.futures:
                    self._finish_guarded(entry, report, lease, now)
            for entry in pending:
                if entry.futures:
                    entry.runs.extend(self._join(f, entry.row.hook) for f in entry.futures)
                    self._finish_guarded(entry, report, lease, now)
        except BaseException:
            self.cancel.set()  # stop the hooks in flight; the shutdown below must not wait them out
            raise
        finally:
            if executor is not None:
                executor.shutdown(wait=True)
            if beat is not None:
                beat.stop()
            self._unclaim(lease)
        return report

    def _payload(self, row: OutboxEvent) -> dict[str, Any]:
        body = dict(row.payload)
        body["event_id"] = row.event_id
        if body.get("hook") != row.hook or set(body) != PAYLOAD_KEYS.get(row.hook, frozenset()):
            raise HookConfigError("the stored hook document does not match its hook")
        return body

    def _with_text(self, row: OutboxEvent, payload: dict[str, Any]) -> dict[str, Any]:
        """Add the optional ``text`` of the hook's template; never fails, never blocks.

        Rendered at each delivery attempt from the checked payload, so the text is never stored.
        A render failure sends the hook's default text and logs ``template_fallback``; when that
        fails too the text is null.
        """
        compiled = self.templates.get(row.hook)
        if compiled is None:
            return payload
        round_id = payload["object_id"] if payload["object_type"] == "round" else None
        try:
            payload["text"] = noticetext.render(compiled, payload)
            return payload
        except noticetext.RenderFailure as failure:
            cause = failure.cause
        except Exception:  # a template must never lose or delay a notification
            cause = "internal"
        try:
            payload["text"] = noticetext.render(noticetext.DEFAULTS[row.hook], payload)
        except Exception:
            payload["text"] = None
            cause = "default_failed"
        self.recorder.warning("template_fallback", f"{row.hook}:{cause}", round_id)
        return payload

    def _one(self, spec: HookSpec, payload: Mapping[str, Any]) -> HookRun:
        try:
            return run_hook(
                spec,
                payload,
                object_type=payload["object_type"],
                object_id=payload["object_id"],
                cancel=self.cancel,
            )
        except HookConfigError:
            return HookRun(spec.name, "refused", None, 0, False, spec.is_async)
        except Exception:  # any other surprise is a failed run, never an aborted pass
            return HookRun(spec.name, "spawn_failed", None, 0, False, spec.is_async)

    @staticmethod
    def _join(future: Future[HookRun], hook: str) -> HookRun:
        try:
            return future.result()
        except Exception:  # a worker must never lose the row: it counts as a failed run
            return HookRun(hook, "spawn_failed", None, 0, False, True)

    def _finish_guarded(
        self, entry: _Pending, report: DeliveryReport, lease: Lease, now: datetime
    ) -> None:
        """One row's bookkeeping must not abort the other rows: the row stays pending."""
        try:
            self._finish(entry, report, lease, now)
        except Exception:
            report.failed += 1
            self.recorder.warning("hook_delivery_error", entry.row.hook)

    def _finish(self, entry: _Pending, report: DeliveryReport, lease: Lease, now: datetime) -> None:
        row = entry.row
        for run in entry.runs:
            self.recorder.record(
                run, item_id=row.item_id, round_id=row.round_id if row.item_id else None
            )
        if not self._still_ours(lease):
            return
        if all(run.ok for run in entry.runs):
            if self.store.mark_outbox_delivered(row.event_id):
                report.delivered += 1
            self._forget(row.event_id)
            return
        attempts = _count(self._state(row.event_id).get("attempts")) + 1
        if attempts >= self.max_attempts:
            self._give_up(row, report, lease, "delivery_dead", attempts)
            return
        delay = min(self.backoff_cap, self.backoff_base * 2 ** (attempts - 1))
        self._save(
            row.event_id,
            {"attempts": attempts, "not_before": format_utc(now + timedelta(seconds=delay))},
        )
        report.failed += 1

    def _give_up(
        self, row: OutboxEvent, report: DeliveryReport, lease: Lease, code: str, attempts: int = 0
    ) -> None:
        if not self._still_ours(lease):
            return
        self._save(row.event_id, {"attempts": attempts, "dead": True})
        self.store.mark_outbox_delivered(row.event_id)
        self.recorder.warning("hook_" + code, row.hook)
        report.dead += 1


# --- per-invocation ``--hook`` entries -------------------------------------------------------

_FLAG_WARNING_LOCKED: Final = "flag_hooks_not_run"
_FLAG_WARNING_FAILED: Final = "flag_hooks_failed"


def deliver_invocation(ctx: Context, event_ids: Sequence[str]) -> list[str]:
    """Deliver the outbox rows one command queued to the configured hooks and its ``--hook``
    entries, synchronously, before the command returns; returns warning codes (never raises).

    Only ``event_ids`` are touched (rows other processes queued are left to ``poll``). A flag
    entry exists for this call only: when the pass cannot take the outbox lease (``poll`` is
    delivering) or the command dies first, the rows stay queued and ``poll`` delivers them to
    the configured hooks alone (at least once; the flag entries are not retried).
    """
    if not event_ids:
        return []
    try:
        hook_set = build_hook_set(ctx.config.settings.hooks, ctx.hooks)
        with Store.open() as store:
            deliverer = OutboxDeliverer(
                store,
                Leases(store),
                hook_set,
                recorder=HookRecorder(store, LogWriter(store.root)),
                templates=ctx.config.settings.templates.by_hook(),
                only=event_ids,
            )
            report = deliverer.run()
    except Exception:  # a notification must never change what the command did
        return [_FLAG_WARNING_FAILED]
    return [_FLAG_WARNING_LOCKED] if report.locked else []


def with_flag_hooks(handler: Handler, *, pre_round: bool) -> Handler:
    """Wrap a human action so its ``--hook`` entries are delivered (interface: global flags).

    ``pre-round`` entries are the handler's own business (``pre_round``: it runs them; otherwise
    the name is refused so it is never silently dropped). Every other name is delivered for the
    rows the command queued, also when the command then fails (a stale head still queues its
    ``post-attention``). The command's exit code never depends on a hook.
    """

    def run(ctx: Context) -> CommandResult:
        names = {name for name, _ in ctx.hooks}
        for _name, text in ctx.hooks:  # a bad entry is a usage error before anything changes
            try:
                check_command(text, flag=True)
            except HookConfigError as error:
                raise usage_error(f"--hook: {error}", reason="usage") from error
        if "pre-round" in names and not pre_round:
            raise usage_error(
                f"--hook pre-round is not used by {ctx.command}: it runs before a round exists",
                reason="usage",
            )
        if not names - {"pre-round"}:
            return handler(ctx)
        with capture_outbox() as queued:
            try:
                result = handler(ctx)
            except Exception:
                deliver_invocation(ctx, list(queued))
                raise
        warnings = deliver_invocation(ctx, list(queued))
        if not warnings:
            return result
        return CommandResult(result.data, [*result.lines, *(f"warning: {w}" for w in warnings)])

    run.__name__ = getattr(handler, "__name__", "handler")
    return run
