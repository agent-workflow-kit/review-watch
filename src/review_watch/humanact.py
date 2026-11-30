"""``reject``, ``rerun`` and ``resume``: the human actions on a round (issue #32).

Every command here is human-only, follows the interface's check order (usage 2, config 2, id
resolution 10 and 21, human-only 13, state preconditions 20, confirmation 13) and writes one
audit pair around its effect (``--dry-run`` and a refusal write none).

* :func:`reject_command` ends a non-terminal round ``rejected`` and, for an item target, moves the
  item to ``rejected`` in the same transaction (:meth:`Rounds.reject`). The ending is one
  compare-and-set on the round's ``state`` and ``rev`` under the round's lease; a ``posting``
  round also needs the 630 s write wait to have passed (a write whose result was lost may still
  land) and ends with ``post_unconfirmed``. The jobs and the run of the round are cancelled
  afterwards through :class:`~review_watch.staleness.Closer`, the same code that settles the
  rounds of a closed PR (only what this tool created; never ``--force``); the round is also
  recorded for ``poll``'s settlement in the ending transaction, so a failed or interrupted cancel
  is retried and reported as a warning, never lost.
* :func:`rerun_command` creates the item's next round for the PR's current head
  (:meth:`Rounds.create`, trigger ``rerun``): one ``forgectl show`` (a PR that is not open closes
  the item), one ``snapshot`` and one ``files`` read for the creation tier, then the cap (unless
  ``--force``), the ``pre-round`` hooks once, and the round is created ``queued``. It never
  launches and is never refused for the daily limit.
* :func:`resume_command` continues a hold or an escalation and never launches: a session
  escalation goes to ``review-run resume --no-wait`` (the answer travels in a private file), a
  ``pre_run`` escalation stores ``launch_override`` and queues the round for ``poll``, and a
  ``held`` round re-runs its ``pre-round`` hooks with an escalation counting as allow.

Fail-closed rules kept here: an actor that is not ``human:`` changes nothing; a round whose lease
is held, whose compare-and-set is lost twice or whose posting write may still be running is
``round_busy``; a hook runs at most once per call; a call whose outcome is unknown never moves
the round on its own (the next ``poll`` follows the run).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from . import audit, discover, gateway, hooks, outcomes, views
from .command import CommandResult, Context
from .errors import (
    REFUSAL_REASONS,
    CliError,
    from_gateway_result,
    safe_line,
    to_cli_error,
    usage_error,
)
from .finalize import Finalizer, FinalizeSettings
from .items import Change, ItemRow, Items
from .launch import LaunchSettings, ensure_jobs_dir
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
from .log import LogWriter
from .post import WRITE_WAIT_SECONDS, Intent
from .readcmds import _finalize as finalize_round  # pyright: ignore[reportPrivateUsage]
from .rounds import (
    Created,
    Exists,
    IllegalRoundTransition,
    PreRoundRequest,
    RoundActive,
    RoundBusy,
    RoundRow,
    Rounds,
    cap_count,
    failed_read_tier,
    with_reread,
)
from .sanitize import is_valid_id
from .skiprules import PERMANENT_SKIPS
from .start import creation_tier
from .store import Store, StoreCorrupt, create_private_file
from .tiers import TierConfig

REASON_MAX_BYTES: Final = 1024
PROMPT_MAX_BYTES: Final = 64 * 1024  # review-run's cap on an answer
_READ_CHUNK: Final = 1 << 16
_WARNING: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA: Final = re.compile(r"[0-9a-f]{40}")
_WORD: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PR_NUMBER: Final = re.compile(r"[1-9][0-9]{0,17}")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
# review-run's refusals of ``resume`` that pass through as exit 20 (anything else is a failure).
_RESUME_REFUSALS: Final = frozenset({"live", "lower_refused", "not_escalated"})
# Flags of ``--hook`` that these commands can honour: only ``pre-round`` entries run (``rerun`` and
# a ``resume`` of a held round); a post hook reaches the outbox through the configuration.
# TODO(#36): deliver per-invocation post hooks of these commands (the TUI and ``--hook`` are #36).
_FLAG_HOOKS: Final = frozenset({"pre-round"})


# --- shared helpers ---------------------------------------------------------------------------


def _require_human(ctx: Context) -> None:
    if not ctx.actor.startswith("human:"):
        raise CliError(
            "confirmation_required",
            f"{ctx.command} is human-only: run it on a terminal or pass --actor human:<name>",
            reason="human_required",
        )


def _check_hook_flags(ctx: Context, *, allowed: frozenset[str]) -> None:
    for name, _cmd in ctx.hooks:
        if name not in allowed:
            raise usage_error(
                f"--hook {safe_line(name, 32)} is not supported by {ctx.command} yet (todo(#36)): "
                "hooks reach it through the outbox and the configuration",
                reason="usage",
            )


def _hook_set(ctx: Context) -> hooks.HookSet:
    try:
        return hooks.build_hook_set(ctx.config.settings.hooks, ctx.hooks)
    except hooks.HookConfigError as error:
        raise CliError("config_invalid", f"hooks: {error}", reason=None) from error


def _refuse(reason: str, message: str, **details: Any) -> CliError:
    if reason not in REFUSAL_REASONS:
        raise ValueError(reason)
    return CliError("refused", message, reason=reason, details=details or None)


def _ask(ctx: Context, prompt: str) -> bool:
    ctx.out.raw_stderr(prompt)
    try:
        answer = sys.stdin.readline()
    except (OSError, ValueError, AttributeError):
        return False
    return answer.strip().lower() in ("y", "yes")


def _confirm(ctx: Context, question: str, lines: Sequence[str]) -> None:
    """Ask once on a terminal; ``--yes`` skips only the question. Without a terminal and without
    ``--yes`` exit 13: nothing is recorded, the caller runs it again after a human decision."""
    if ctx.args.yes:
        return
    if not ctx.stdin_tty:
        raise CliError(
            "confirmation_required",
            "confirmation is needed: run on a terminal, or pass --yes",
            reason="confirmation_required",
        )
    if not ctx.json and not ctx.quiet and lines:
        ctx.out.raw_stderr("\n".join(lines) + "\n")
    if not _ask(ctx, f"{question} [y/N] "):
        raise CliError(
            "confirmation_required",
            "not confirmed; nothing was changed",
            reason="confirmation_required",
        )


def _actor_source(ctx: Context) -> str:
    if ctx.actor_source == "default" and ctx.actor.startswith("human:"):
        return "tty"
    return ctx.actor_source if ctx.actor_source in ("flag", "tty", "default") else "default"


def _begin(
    ctx: Context, store: Store, action: str, pr: str, round_id: str | None, **inputs: Any
) -> audit.Attempt:
    """The ``attempted`` audit record, durable before anything changes (strict: a refusal of the
    record means the action does not run)."""
    fields: dict[str, Any] = {"actor_source": _actor_source(ctx), "stdin_tty": ctx.stdin_tty}
    if round_id is not None:
        fields["round"] = round_id
    fields.update({k: v for k, v in inputs.items() if v is not None})
    return audit.AuditWriter(store.root).attempt(
        action=action,
        actor=ctx.actor,
        target=pr,
        decision_id=list(ctx.decision_ids) or None,
        inputs=fields,
    )


def _finish(attempt: audit.Attempt, result: Mapping[str, Any]) -> list[str]:
    """The ``outcome`` record; a write failure after the action is a warning, never an error."""
    try:
        attempt.finish(dict(result))
    except Exception:  # the action happened: carry on and say so
        return ["audit_outcome_not_written"]
    return []


def _failed_result(error: BaseException) -> dict[str, Any]:
    err = to_cli_error(error)
    status = {11: "vetoed", 13: "escalated", 20: "refused"}.get(err.exit_code, "failed")
    reason = err.reason if err.reason in audit.REASONS else None
    return {"status": status, "exit_code": err.exit_code, "reason": reason}


@contextlib.contextmanager
def _held(store: Store, leases: Leases, round_id: str) -> Iterator[tuple[Lease, threading.Event]]:
    """The round's lease for the block, kept alive by a heartbeat; a loss sets the event (which
    cancels a child in flight). A held lease is :class:`LeaseHeld` (``round_busy`` by the caller's
    re-read rule); nothing waits for it."""
    lease = leases.acquire(round_lease_name(round_id))
    cancel = threading.Event()
    root, ttl = store.root, leases.ttl

    def open_leases() -> Leases:
        return Leases(Store.open(root), clock=leases.clock, platform=leases.platform, ttl=ttl)

    beat = Heartbeat(
        open_leases,
        lease,
        interval=min(HEARTBEAT_SECONDS, ttl / 2),
        on_lost=lambda _error: cancel.set(),
        clock=leases.clock,
        close_when_done=True,
    )
    beat.start()
    try:
        yield lease, cancel
    finally:
        beat.stop()  # before release: a stopped heartbeat never reports a loss
        leases.release(lease)


def _target(store: Store, ref: str) -> tuple[str | None, str]:
    """``(round id, item id)`` for a round id, ``(None, item id)`` for an item id or prefix."""
    if "#" in ref:
        round_id = store.resolve_round_ref(ref)
        return round_id, round_id.partition("#")[0]
    return None, store.resolve_item_ref(ref)


def _warning(code: str) -> str | None:
    return code if _WARNING.fullmatch(code) else None


def _item_doc(store: Store, item_id: str) -> dict[str, Any] | None:
    return views.item_by_id(store.conn, item_id)


def _round_doc(store: Store, round_id: str) -> dict[str, Any] | None:
    item_id, _, n = round_id.partition("#")
    return views.round_by_n(store.conn, item_id, int(n))


def _read_file(spec: str, limit: int, what: str, *, stdin_tty: bool) -> bytes:
    """At most ``limit + 1`` bytes of a regular file or of stdin (never a terminal): one more than
    allowed, so the caller can tell it is too large. Never blocks on a FIFO."""
    try:
        if spec == "-":
            if stdin_tty:
                raise usage_error(
                    f"--{what}-file - reads standard input, which is a terminal",
                    reason="usage",
                    cause="unreadable",
                )
            if sys.stdin is None:  # closed standard input
                raise OSError("standard input is closed")
            return _read_capped(lambda n: sys.stdin.buffer.read(n), limit)
        fd = os.open(spec, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a regular file")
            return _read_capped(lambda n: os.read(fd, n), limit)
        finally:
            os.close(fd)
    except (OSError, ValueError) as error:
        raise usage_error(
            f"cannot read the {what} file", reason="usage", cause="unreadable"
        ) from error


def _read_capped(read: Any, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        piece = read(min(_READ_CHUNK, limit + 1 - total))
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
    return b"".join(chunks)


def _wait_error(row_state: str, intent: Intent, now: str) -> RoundBusy | None:
    left = intent.wait_left(now)
    if left > 0:
        return RoundBusy(
            "the previous write may still be running",
            details={"state": row_state, "wait_s": int(left) + 1},
        )
    return None


def _posting_wait(store: Store, row: RoundRow) -> RoundBusy | None:
    """The 630 s write wait of a ``posting`` round, from its intent's ``call_started_at``; a
    damaged intent waits the full time from the round's ``updated_at`` (the human's only exit is
    not blocked for good)."""
    raw = store.conn.execute("SELECT post_intent FROM rounds WHERE id = ?", (row.id,)).fetchone()[0]
    try:
        intent = Intent.parse(raw)
    except StoreCorrupt:
        return _damaged_wait(row, store.now())
    return _wait_error(row.state, intent, store.now())


def _damaged_wait(row: RoundRow, now: str) -> RoundBusy | None:
    try:
        started = datetime.strptime(row.updated_at, _TS_FORMAT).replace(tzinfo=UTC)
        current = datetime.strptime(now, _TS_FORMAT).replace(tzinfo=UTC)
        left = WRITE_WAIT_SECONDS - (current - started).total_seconds()
    except ValueError:
        left = float(WRITE_WAIT_SECONDS)
    if left > 0:
        return RoundBusy(
            "the previous write may still be running",
            details={"state": row.state, "wait_s": int(left) + 1},
        )
    return None


# --- reject -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _RejectPlan:
    item: ItemRow
    round: RoundRow | None  # the non-terminal round to end
    end_item: bool  # the item itself becomes ``rejected``
    noop: bool = False  # the item is rejected already and nothing is in progress


def _plan_reject(store: Store, round_id: str | None, item_id: str) -> _RejectPlan:
    """What a reject would do now, or the exit-20 refusal of the interface's table."""
    items = Items(store)
    rounds = Rounds(store, Leases(store), items)
    item = items.get(item_id)
    if round_id is not None:
        row = rounds.get(round_id)
        if row.terminal:
            raise _refuse(
                "not_rejectable", f"a {row.state} round cannot be rejected", state=row.state
            )
        return _RejectPlan(item, row, False)
    if item.state == "closed":
        raise _refuse("item_closed", "the item is closed (its pull request is not open)")
    if item.state == "skipped" and item.skip_reason in PERMANENT_SKIPS:
        raise _refuse("not_rejectable", "the request is skipped for good and cannot be rejected")
    active = rounds.active(item.id)
    if item.state == "rejected" and active is None:
        return _RejectPlan(item, None, False, noop=True)
    return _RejectPlan(item, active, item.state != "rejected")


def _read_reason(ctx: Context) -> str | None:
    spec = ctx.args.reason_file
    if spec is None:
        return None
    raw = _read_file(spec, REASON_MAX_BYTES, "reason", stdin_tty=ctx.stdin_tty)
    text = raw[:REASON_MAX_BYTES].decode("utf-8", "replace")
    while len(text.encode("utf-8")) > REASON_MAX_BYTES:  # a cut inside a character
        text = text[:-1]
    return text.replace("\x00", "") or None


def reject_command(ctx: Context) -> CommandResult:
    args = ctx.args
    _check_hook_flags(ctx, allowed=frozenset())
    reason = _read_reason(ctx)  # usage (2) comes before the human-only check (13)
    with Store.open() as store:
        round_id, item_id = _target(store, args.id)
        _require_human(ctx)
        plan = _plan_reject(store, round_id, item_id)
        target = round_id or item_id
        if args.dry_run:
            if plan.round is not None and plan.round.state == "posting":
                busy = _posting_wait(store, plan.round)  # the real command waits the same way
                if busy is not None:
                    raise busy
            return _reject_result(store, ctx, target, plan, dry=True, changed=False)
        if not plan.noop:
            what = f"round {plan.round.id}" if plan.round else f"item {item_id}"
            _confirm(ctx, "Reject?", [f"reject {what}"])
        attempt = _begin(ctx, store, "reject", plan.item.pr, plan.round.id if plan.round else None)
        try:
            ended = _end_round(store, round_id, item_id, reason)
        except BaseException as error:
            _finish(attempt, _failed_result(error))
            raise
        # The ending is committed: from here the outcome is ``ok``. A cancel that fails stays
        # recorded for ``poll``'s settlement and shows as a warning.
        try:
            settled = _settle(ctx, store, ended)
        except BaseException:  # an interrupt: the audit still gets its outcome, then it propagates
            _finish(
                attempt,
                {
                    "status": "ok" if ended is not None else "noop",
                    "exit_code": 0,
                    "run_canceled": False,
                    "job_resolved": False,
                },
            )
            raise
        warnings = _settlement_warnings(ended, settled)
        warnings += _finish(
            attempt,
            {
                "status": "ok" if ended is not None else "noop",
                "exit_code": 0,
                "run_canceled": bool(settled and settled.run_canceled),
                "job_resolved": bool(settled and settled.job_resolved),
            },
        )
        if reason is not None and (ended is None or ended.round_change is None):
            warnings.append("reason_not_stored")
        return _reject_result(
            store, ctx, target, plan, dry=False, changed=ended is not None, ended=ended,
            settled=settled, warnings=warnings, filed=_file_reject_outcomes(ctx, store, ended),
        )  # fmt: skip


def _file_reject_outcomes(ctx: Context, store: Store, ended: _Ended | None) -> list[dict[str, Any]]:
    """The gate outcomes of the round this call ended (Gate outcomes). Only the call that ended
    the round files them, so a repeated ``reject`` files nothing; a tool's trouble is logged by
    ``file_outcomes`` and never fails the reject."""
    if ended is None or ended.round_id is None or ended.round_change is None:
        return []
    try:
        found = store.conn.execute(
            "SELECT edited FROM rounds WHERE id = ?", (ended.round_id,)
        ).fetchone()
        if found is None:
            return []
        return [
            f.doc()
            for f in outcomes.file_outcomes(
                store, ctx.config, ended.round_id, actor=ctx.actor, action="reject",
                edited=bool(found[0]), actor_source=_actor_source(ctx), stdin_tty=ctx.stdin_tty,
            )
        ]  # fmt: skip
    except Exception:  # the reject already happened: nothing here fails it
        return []


@dataclass(frozen=True)
class _Ended:
    """What the compare-and-set did: ``round_change`` (a round was ended; None for an item that
    had none), the item's move and the state the round was in."""

    round_id: str | None
    round_change: Any
    item_change: Change | None
    was: str | None


def _end_round(
    store: Store, round_id: str | None, item_id: str, reason: str | None
) -> _Ended | None:
    leases = Leases(store)
    rounds = Rounds(store, leases, Items(store))

    def once() -> _Ended | None:
        plan = _plan_reject(store, round_id, item_id)  # re-read: the state may have moved
        if plan.noop:
            return None
        if plan.round is None:
            change = rounds.items.transition(
                plan.item.id, "rejected", "reject", expect_state=plan.item.state,
                expect_rev=plan.item.rev,
            )  # fmt: skip
            return _Ended(None, None, change, None)
        rid = plan.round.id
        lease = leases.acquire(round_lease_name(rid))  # LeaseHeld: re-read once, then round_busy
        try:
            row = rounds.get(rid)  # the round as it is now, under its lease
            if row.terminal:
                _plan_reject(store, round_id, item_id)  # raises the refusal that now applies
                raise CasLost("the round ended meanwhile", details={"state": row.state})
            if row.state == "posting":
                busy = _posting_wait(store, row)
                if busy is not None:
                    raise busy
            change = rounds.reject(
                rid, expect_state=row.state, expect_rev=row.rev, reason=reason,
                item=plan.item if plan.end_item else None, lease=lease,
            )  # fmt: skip
            return _Ended(rid, change, change.item_change, row.state)
        finally:
            leases.release(lease)

    try:
        ended = with_reread(once)
    except IllegalRoundTransition as error:  # a state the plan did not foresee
        raise RoundBusy(
            "the round changed since it was read", details=dict(error.details or {})
        ) from error
    return ended


def _settle(ctx: Context, store: Store, ended: _Ended | None) -> Any:
    """The cancel of what the ended round owned, through the closure settlement. Never raises: a
    failure is a pending settlement (the round stays recorded for ``poll``)."""
    if ended is None or ended.was not in ("queued", "running", "escalated"):
        return None
    assert ended.round_id is not None
    from .staleness import Settlement

    try:
        return _closer(ctx, store, Leases(store)).settle_round(ended.round_id)
    except Exception:  # the ending committed; the closure record keeps the cancel for poll
        return Settlement(ended.round_id, "pending", "settle_error")


def _closer(ctx: Context, store: Store, leases: Leases) -> Any:
    from .staleness import Closer

    return Closer(
        store, leases, LaunchSettings.from_config(ctx.config, store.root), actor=ctx.actor
    )


def _settlement_warnings(ended: _Ended | None, settled: Any) -> list[str]:
    if settled is None or settled.status == "settled":
        return []
    out = ["cancel_pending"]
    detail = _warning(f"cancel_{settled.detail}") if settled.detail else None
    if detail is not None and detail not in out:
        out.append(detail)
    return out


def _reject_result(
    store: Store,
    ctx: Context,
    target: str,
    plan: _RejectPlan,
    *,
    dry: bool,
    changed: bool,
    ended: _Ended | None = None,
    settled: Any = None,
    warnings: Sequence[str] = (),
    filed: Sequence[dict[str, Any]] = (),
) -> CommandResult:
    round_id = plan.round.id if plan.round is not None else None
    if not dry:  # what the locked operation actually ended
        round_id = ended.round_id if ended is not None else None
    is_round_target = "#" in ctx.args.id
    data = {
        "target": target,
        "item": None if is_round_target else _item_doc(store, plan.item.id),
        "round": round_id,
        "run_canceled": bool(settled and settled.run_canceled),
        "job_resolved": bool(settled and settled.job_resolved),
        "job_canceled": bool(settled and settled.job_canceled),
        "outcomes": list(filed),
        "warnings": list(dict.fromkeys(warnings)),
        "dry_run": dry,
        "changed": changed,
    }
    if dry:
        head = f"would reject {round_id}" if round_id else f"would reject item {plan.item.id}"
        if plan.noop:
            head = f"item {plan.item.id} is rejected already"
        lines = [head]
    elif not changed:
        lines = [f"item {plan.item.id}: already rejected"]
    else:
        lines = [f"rejected {round_id}" if round_id else f"rejected item {plan.item.id}"]
        if plan.round is not None and plan.end_item:
            lines.append(f"item {plan.item.id}: rejected")
    lines += [f"warning: {safe_line(w, 64)}" for w in data["warnings"]]
    return CommandResult(data, lines)


# --- rerun ------------------------------------------------------------------------------------


def _live_read(ctx: Context, store: Store, item: ItemRow) -> discover.PrRead:
    """A fresh ``forgectl show``: the PR must be readable, and open with a usable head (a PR that
    is not open is returned as read: the caller refuses, see :func:`rerun_command`)."""
    read = discover.fetch_pr_read(ctx.config.settings.forgectl_cmd, item.pr, item.pr_id)
    if isinstance(read, discover.HostFailure):
        raise CliError(
            "failed",
            f"forgectl could not read the pull request ({read.code})",
            reason="lower_failed",
            lower_tool="forgectl",
            lower_code=read.code if _WORD.fullmatch(read.code) else None,
            retry_after=read.retry_after,
        )
    if read.state != "open":
        # Nothing is recorded here: a dry run and a refusal before the confirmation leave the
        # store as it was. The caller records the close once the human confirmed.
        return read
    if read.head_sha is None:
        raise CliError(
            "failed",
            "forgectl reported no usable head for the pull request",
            reason="lower_contract_mismatch",
            lower_tool="forgectl",
        )
    return read


def _rerun_tier(ctx: Context, item: ItemRow, read: discover.PrRead) -> tuple[int, tuple[str, ...]]:
    """The creation tier at the live head: a ``snapshot`` and a ``files`` read of that head, else
    the fail-closed tier 3 (``input_missing``). The tier the gate uses is bound again at
    ``drafted`` when an automatic action is enabled."""
    settings = ctx.config.settings
    number = item.pr.rpartition("#")[2]
    if _PR_NUMBER.fullmatch(number) is None:
        return failed_read_tier()
    candidate = discover.Candidate(
        pr=item.pr, pr_id=item.pr_id, repo=item.repo, number=int(number), draft=False,
        updated_at="1970-01-01T00:00:00Z", head_sha=str(read.head_sha), head_is_fork=None,
        author_id=None, author_login=None, author_is_bot=None,
    )  # fmt: skip
    snapshot = discover.fetch_snapshot(settings.forgectl_cmd, candidate)
    if isinstance(snapshot, discover.HostFailure) or snapshot.head_sha != read.head_sha:
        return failed_read_tier()
    files = discover.fetch_files(settings.forgectl_cmd, item.pr)
    if isinstance(files, discover.HostFailure):
        return failed_read_tier()
    repo = ctx.config.for_repo(item.repo)
    config = TierConfig.from_settings(repo, settings.tiers.trusted_authors)
    return creation_tier(snapshot, files, config)


@dataclass(frozen=True)
class _RerunPlan:
    item: ItemRow
    stale: RoundRow | None  # the stale round the new one supersedes
    max_rounds: int


def _plan_rerun(ctx: Context, store: Store, item_id: str) -> _RerunPlan:
    """The refusals of the table that need no host: closed, permanent skip, round in progress
    (a ``stale`` round is superseded), the cap (unless ``--force``)."""
    items = Items(store)
    rounds = Rounds(store, Leases(store), items)
    item = items.get(item_id)
    if item.state == "closed":
        raise _refuse("item_closed", "the item is closed (its pull request is not open)")
    if item.state == "skipped" and item.skip_reason in PERMANENT_SKIPS:
        raise _refuse("not_rerunnable", "the request is skipped for good and cannot be rerun")
    active = rounds.active(item.id)
    stale = None
    if active is not None:
        if active.state != "stale":
            raise _refuse(
                "round_active",
                f"the item has a round in progress ({active.id} is {active.state})",
                round=active.id, state=active.state,
            )  # fmt: skip
        stale = active
    repo = ctx.config.for_repo(item.repo)
    count = cap_count(store, item.pr_id)
    if not ctx.args.force and count >= repo.max_rounds:
        raise _refuse(
            "round_limit",
            f"the pull request is at its round cap ({count} of {repo.max_rounds}); "
            "rerun --force passes it",
            rounds=count, max_rounds=repo.max_rounds,
        )  # fmt: skip
    return _RerunPlan(item, stale, repo.max_rounds)


def rerun_command(ctx: Context) -> CommandResult:
    args = ctx.args
    _check_hook_flags(ctx, allowed=_FLAG_HOOKS)
    if "#" in args.id:
        raise usage_error("rerun takes an item id, not a round id", reason="usage")
    with Store.open() as store:
        item_id = store.resolve_item_ref(args.id)
        _require_human(ctx)
        plan = _plan_rerun(ctx, store, item_id)
        read = _live_read(ctx, store, plan.item)
        if read.state != "open" and (args.dry_run or not args.yes):
            raise _refuse(  # a refusal before the confirmation changes nothing
                "item_closed", f"the pull request is {read.state}", item=plan.item.id
            )
        if args.dry_run:
            data = _rerun_doc(
                store, plan.item.id, None, plan.stale.id if plan.stale else None,
                plan.item.state != "open", args.force, True,
            )  # fmt: skip
            return CommandResult(data, [f"would rerun item {plan.item.id}"])
        _confirm(
            ctx, "Rerun?",
            [f"rerun item {plan.item.id}" + (" (--force)" if args.force else "")],
        )  # fmt: skip
        attempt = _begin(ctx, store, "rerun", plan.item.pr, None, head_sha=read.head_sha)
        try:
            if read.state != "open":  # confirmed: the poll's own record, then the refusal
                Items(store).record_pr_read(plan.item.pr_id, read.state)
                raise _refuse("item_closed", f"the pull request is {read.state}", item=plan.item.id)
            created, reopened = _create_round(ctx, store, plan, read)
        except BaseException as error:
            _finish(attempt, _failed_result(error))
            raise
        warnings = _finish(attempt, {"status": "ok", "exit_code": 0})
        superseded = created.superseded.round_id if created.superseded is not None else None
        data = _rerun_doc(
            store, plan.item.id, created.round.id, superseded, reopened, args.force, False
        )
        lines = [f"created {created.round.id} (queued)"]
        if created.superseded is not None:
            lines.append(f"{created.superseded.round_id}: closed (superseded)")
        lines += [f"warning: {w}" for w in warnings]
        return CommandResult(data, lines)


def _create_round(
    ctx: Context, store: Store, plan: _RerunPlan, read: discover.PrRead
) -> tuple[Created, bool]:
    """The new round and whether the item was reopened (its state as the creation saw it)."""
    item = plan.item
    tier, reasons = _rerun_tier(ctx, item, read)
    runner = hooks.PreRoundRunner(
        _hook_set(ctx), repo=item.repo, recorder=hooks.HookRecorder(store, LogWriter(store.root))
    )
    rounds = Rounds(store, Leases(store), Items(store))
    fresh = Items(store).get(item.id)  # the item as the creation will see it
    outcome = rounds.create(
        item.id, "rerun", expect_item_state=fresh.state, expect_item_rev=fresh.rev,
        head_sha=str(read.head_sha), base_ref=read.base_ref, tier=tier, tier_reasons=reasons,
        max_rounds=plan.max_rounds, hook=runner, forced=bool(ctx.args.force),
    )  # fmt: skip
    if isinstance(outcome, Exists):  # cannot happen for a rerun (RoundActive); fail closed
        raise RoundActive("the item has a round in progress", details={"round": outcome.round.id})
    hooks.enqueue_outcome(store, outcome)
    if isinstance(outcome, Created):
        if outcome.held:
            raise CliError(
                "escalated",
                "a pre-round hook escalated: the round is created held (resume continues it)",
                decision_ids=list(outcome.decision_ids) or None,
                details={"round": outcome.round.id, "state": "queued"},
            )
        return outcome, fresh.state != "open"
    refusal = getattr(outcome, "refusal", lambda: None)()
    if refusal is not None:
        raise refusal
    raise CliError(  # a pre-round veto: no round, and the item is not changed by a rerun
        "vetoed",
        "a pre-round hook vetoed the round",
        decision_ids=list(getattr(outcome, "decision_ids", ())) or None,
    )


def _rerun_doc(
    store: Store,
    item_id: str,
    round_id: str | None,
    superseded: str | None,
    reopened: bool,
    forced: bool,
    dry: bool,
) -> dict[str, Any]:
    return {
        "item": _item_doc(store, item_id),
        "round": None if round_id is None else _round_doc(store, round_id),
        "superseded": superseded,
        "reopened": reopened,
        "forced": bool(forced),
        "dry_run": dry,
    }


# --- resume -----------------------------------------------------------------------------------


def _kind_of(row: RoundRow) -> str:
    if row.state == "escalated" and row.escalation_kind == "session":
        return "session"
    if row.state == "escalated" and row.escalation_kind == "pre_run":
        return "pre_run"
    if row.state == "queued" and row.queue_reason == "held":
        return "pre_round"
    raise _refuse("not_escalated", f"a {row.state} round has nothing to resume", state=row.state)


def _resume_target(store: Store, round_id: str | None, item_id: str) -> RoundRow:
    rounds = Rounds(store, Leases(store), Items(store))
    if round_id is not None:
        return rounds.get(round_id)
    latest = rounds.latest(item_id)
    if latest is None:
        raise CliError("not_found", f"item {item_id} has no round")
    return latest


def resume_command(ctx: Context) -> CommandResult:
    args = ctx.args
    _check_hook_flags(ctx, allowed=_FLAG_HOOKS)
    with Store.open() as store:
        round_id, item_id = _target(store, args.id)
        _require_human(ctx)
        row = _resume_target(store, round_id, item_id)
        if row.state in ("running", "escalated"):  # the run may have moved on (answered elsewhere)
            finalize_round(ctx, row.id)
            row = _resume_target(store, round_id, item_id)
        kind = _kind_of(row)
        if ctx.hooks and kind != "pre_round":  # only a held round runs hooks; never silently drop
            raise usage_error(
                "--hook applies to a held (pre-round) resume only", reason="usage", kind=kind
            )
        prompt = _check_prompt(ctx, kind)
        pr = Items(store).get(row.item_id).pr
        if args.dry_run:
            return _resume_result(store, row.id, kind, row.run_id, dry=True)
        _confirm(ctx, "Resume?", [f"resume {kind} {row.id}"])
        attempt = _begin(
            ctx, store, "resume", pr, row.id, override_escalation=True,
            head_sha=row.head_sha if row.head_sha and _SHA.fullmatch(row.head_sha) else None,
        )  # fmt: skip
        try:
            run_id = _resume(ctx, store, row, kind, prompt)
        except BaseException as error:
            _finish(attempt, _failed_result(error))
            raise
        warnings = _finish(attempt, {"status": "ok", "exit_code": 0})
        result = _resume_result(store, row.id, kind, run_id, dry=False)
        return CommandResult(result.data, [*result.lines, *[f"warning: {w}" for w in warnings]])


def _check_prompt(ctx: Context, kind: str) -> bytes | None:
    spec = ctx.args.prompt_file
    if kind != "session":
        if spec is not None:
            raise usage_error(
                "--prompt-file answers a session escalation only", reason="usage", kind=kind
            )
        return None
    if spec is None:
        raise usage_error("a session escalation needs --prompt-file <path>|-", reason="usage")
    data = _read_file(spec, PROMPT_MAX_BYTES, "prompt", stdin_tty=ctx.stdin_tty)
    if not data.strip():
        raise usage_error("the answer is empty", reason="usage", cause="empty")
    if len(data) > PROMPT_MAX_BYTES:
        raise usage_error("the answer is too large", reason="usage", cause="too_large")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise usage_error("the answer is not UTF-8 text", reason="usage") from error
    return data


def _resume(
    ctx: Context, store: Store, row: RoundRow, kind: str, prompt: bytes | None
) -> str | None:
    leases = Leases(store)
    if kind == "pre_round":
        _resume_pre_round(ctx, store, leases, row)
        return None
    if kind == "pre_run":
        with_reread(lambda: _resume_pre_run(ctx, store, leases, row.id))
        return None
    assert prompt is not None
    return with_reread(lambda: _resume_session(ctx, store, leases, row.id, prompt))


def _fresh(store: Store, rounds: Rounds, round_id: str, kind: str) -> RoundRow:
    """The round under its lease must still be what the command classified."""
    row = rounds.get(round_id)
    if _kind_of(row) != kind:
        raise _refuse("not_escalated", "the round is no longer what was resumed", state=row.state)
    return row


def _resume_session(
    ctx: Context, store: Store, leases: Leases, round_id: str, prompt: bytes
) -> str:
    rounds = Rounds(store, leases, Items(store))
    settings = ctx.config.settings
    jobs = store.root / "jobs"
    ensure_jobs_dir(jobs)
    with _held(store, leases, round_id) as (lease, cancel):
        row = _fresh(store, rounds, round_id, "session")
        run_id = row.run_id
        if run_id is None or not is_valid_id("run_id", run_id):
            raise StoreCorrupt(f"escalated round {round_id} has no run to answer")
        fd, path = create_private_file(store.root, prefix="answer-", suffix=".txt")
        try:
            view = memoryview(prompt)
            try:
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            args = ["resume", run_id, "--prompt-file", str(path), "--no-wait", "--json"]
            args += ["--actor", ctx.actor, *[f"--decision-id={d}" for d in ctx.decision_ids]]
            leases.ensure_held(lease)  # the last look before the answer is sent
            result = gateway.review_run(settings.review_run_cmd, args, cwd=jobs, cancel=cancel)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)
        _check_resume_answer(result, run_id)
        # The answer landed. Only a run that is ``running`` again moves the round here; anything
        # else (it escalated or ended already) is left to the next finalize, which knows the cases.
        if _answer_state(result) == "running":
            with contextlib.suppress(CasLost, IllegalRoundTransition, LeaseLost):
                rounds.transition(
                    round_id, "running", "resumed", expect_state="escalated",
                    expect_rev=row.rev, updates={"phase": "session"}, lease=lease,
                )  # fmt: skip
        return run_id


def _json_doc(text: str) -> dict[str, Any] | None:
    try:
        doc = json.loads(text) if text.strip() else None
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def _answer_state(result: gateway.Result) -> str | None:
    doc = _json_doc(result.stdout)
    state = doc.get("state") if doc is not None else None
    return state if isinstance(state, str) else None


def _check_resume_answer(result: gateway.Result, run_id: str) -> None:
    """Map review-run's answer to ``resume``; raises unless the answer landed."""
    lost = from_gateway_result("review-run", result)
    if lost is not None:
        if lost.code == "tool_missing":
            raise lost
        # The answer may have been delivered: never guess. The round is left as it is and the
        # next poll follows the run (finalize moves an escalated round whose run goes on).
        raise CliError(
            "failed",
            "review-run did not answer; the answer may have been delivered (poll follows the run)",
            reason="lower_failed",
            lower_tool="review-run",
            lower_code=result.outcome.value,
        )
    if result.returncode == 0:
        doc = _json_doc(result.stdout)
        if doc is None or doc.get("run_id") != run_id:
            raise CliError(
                "failed",
                "review-run's answer is not the run that was resumed",
                reason="lower_contract_mismatch",
                lower_tool="review-run",
            )
        return
    doc = _json_doc(result.stdout)
    error = doc.get("error") if doc is not None else None
    code = error.get("code") if isinstance(error, dict) else None
    reason = error.get("reason") if isinstance(error, dict) else None
    code = code if isinstance(code, str) and _WORD.fullmatch(code) else None
    reason = reason if isinstance(reason, str) and _WORD.fullmatch(reason) else None
    ids = error.get("decision_ids") if isinstance(error, dict) else None
    good = [i for i in ids if is_valid_id("decision_id", i)] if isinstance(ids, list) else None
    if result.returncode == 20 and reason in _RESUME_REFUSALS:
        raise _refuse(reason, "review-run refused the answer", lower_run=run_id)
    if result.returncode == 11:
        raise CliError("vetoed", "a review-run hook vetoed the answer", decision_ids=good or None)
    raise CliError(
        "failed",
        f"review-run resume failed (exit {result.returncode})",
        reason="lower_failed",
        lower_tool="review-run",
        lower_code=code,
        lower_reason=reason,
    )


def _resume_pre_run(ctx: Context, store: Store, leases: Leases, round_id: str) -> None:
    rounds = Rounds(store, leases, Items(store))
    settings = FinalizeSettings.from_config(ctx.config, store.root)
    finalizer = Finalizer(store, leases, rounds, settings, ctx.config)
    ensure_jobs_dir(settings.jobs_dir)
    with _held(store, leases, round_id) as (lease, cancel):
        row = _fresh(store, rounds, round_id, "pre_run")
        if row.job_id is not None:  # a held job is resolved first (as the human)
            leases.ensure_held(lease)
            if not finalizer.resolve_job(row.job_id, "canceled", cancel=cancel, actor=ctx.actor):
                raise CliError(
                    "failed",
                    "jobsctl could not resolve the held job; run resume again",
                    reason="lower_failed",
                    lower_tool="jobsctl",
                )
        override = json.dumps({"actor": ctx.actor, "at": store.now()}, separators=(",", ":"))
        rounds.transition(
            round_id, "queued", "resumed_pre_run", expect_state="escalated",
            expect_rev=row.rev,
            updates={"queue_reason": "waiting_slot", "launch_override": override}, lease=lease,
        )  # fmt: skip


def _resume_pre_round(ctx: Context, store: Store, leases: Leases, row: RoundRow) -> None:
    """Re-run every ``pre-round`` hook with the override. Never retried inside one call: a hook
    runs at most once, so a lease or compare-and-set lost afterwards is ``round_busy``."""
    rounds = Rounds(store, leases, Items(store))
    item = Items(store).get(row.item_id)
    try:
        with _held(store, leases, row.id) as (lease, cancel):
            fresh = _fresh(store, rounds, row.id, "pre_round")
            request = _pre_round_request(item, fresh)
            runner = hooks.PreRoundRunner(
                _hook_set(ctx), repo=item.repo,
                recorder=hooks.HookRecorder(store, LogWriter(store.root)),
                escalation_is_allow=True, cancel=cancel,
            )  # fmt: skip
            verdict = runner(request)
            if verdict.verdict != "allow":  # a veto, a failed hook and a timeout all hold it
                raise CliError(
                    "vetoed",
                    "a pre-round hook vetoed the resume; the round stays held",
                    decision_ids=list(verdict.decision_ids) or None,
                    details={"round": row.id, "state": "queued"},
                )
            leases.ensure_held(lease)
            rounds.release_hold(row.id, expect_rev=fresh.rev, lease=lease)
    except (CasLost, LeaseHeld, LeaseLost, IllegalRoundTransition) as error:
        raise RoundBusy(
            "the round changed while the hooks ran",
            details=dict(getattr(error, "details", {}) or {}),
        ) from error


def _pre_round_request(item: ItemRow, row: RoundRow) -> PreRoundRequest:
    from .rounds import TRIGGERS

    if (
        row.head_sha is None
        or not _SHA.fullmatch(row.head_sha)
        or row.tier is None
        or row.trigger not in TRIGGERS
    ):
        raise StoreCorrupt(f"held round {row.id} lacks what its pre-round hooks need")
    return PreRoundRequest(
        pr=item.pr, item=item.id, n=row.n, head_sha=row.head_sha, tier=row.tier,
        tier_reasons=row.tier_reasons, trigger=str(row.trigger), forced=row.limit_exempt,
    )  # fmt: skip


def _resume_result(
    store: Store, round_id: str, kind: str, run_id: str | None, *, dry: bool
) -> CommandResult:
    data = {
        "round": _round_doc(store, round_id),
        "run_id": run_id if kind == "session" else None,
        "kind": kind,
        "dry_run": dry,
    }
    verb = "would resume" if dry else "resumed"
    return CommandResult(data, [f"{verb} {round_id} ({kind})"])


__all__ = ["rerun_command", "resume_command", "reject_command"]
