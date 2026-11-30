"""Fact binding for automatic actions (docs/interface.md, Fact binding; issue #33).

:func:`bind_facts` makes its own ``forgectl whoami``, ``show``, ``snapshot`` and ``files`` calls at
the time it runs and builds the :class:`~review_watch.hardrules.HardRuleFacts` the hard rules read.
Nothing read earlier (the cycle's snapshot, a stored value, a listing) is reused, so a CI result is
never older than the binding. Every read that fails, is incomplete or names another head leaves its
field unread (``None``), which the hard rules turn into ``facts_unbound`` (the tier into 3): this
module never defaults a fact to a passing value.

The binding is to the draft's anchor head and base. The reads must all agree with it: ``show``'s
head and base, the snapshot's own head and ``ci.head_sha``, and ``files``' ``head_sha``. A
snapshot whose head differs from ``show``'s is not complete for this purpose.

``tool_missing`` (``CliError``) propagates: no tool, nothing to bind.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from . import discover
from .discover import Candidate, CycleHealth, HostFailure, Identity
from .hardrules import HardRuleFacts
from .start import tier_facts
from .tiers import MISSING, TierFacts

# The snapshot parts a binding uses: ``ci`` (state and head) and ``review_requests``. A part it
# does not use (threads, reviews) may be incomplete.
USED_PARTS: Final = frozenset({"ci", "review_requests"})


@dataclass(frozen=True)
class RoundFacts:
    """What the store says about the round (never read from a host)."""

    pr: str
    pr_id: str
    repo: str
    round_repo: str | None
    anchor_head_sha: str | None
    anchor_base_ref: str | None
    event: str | None
    edited: bool | None
    reanchored: bool | None
    meta: Mapping[str, object] | None
    model_risk: str | None


@dataclass(frozen=True)
class Bound:
    """The result: facts for ``check_hard_rules`` and the number of reads that failed."""

    facts: HardRuleFacts
    failed_reads: int


def _number(pr: str) -> int | None:
    _, sep, tail = pr.rpartition("#")
    return int(tail) if sep and tail.isdigit() and len(tail) <= 10 else None


def _get(doc: Mapping[str, Any], *path: str) -> object:
    node: object = doc
    for key in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    return node


def bind_facts(
    cmd: Sequence[str],
    rf: RoundFacts,
    *,
    health: CycleHealth | None = None,
    cancel: threading.Event | None = None,
    identities: dict[str, Identity] | None = None,
) -> Bound:
    """Four fresh reads, bound to ``rf.anchor_head_sha``. Never raises for a host's trouble.

    ``identities`` (optional) is a per-host cache of ``whoami`` answers for the caller's own
    lifetime (the gate step's cycle): a stored identity replaces that one read and only a
    successful answer is stored. The post-time binding passes none and always reads all four.
    """
    health = health or CycleHealth()
    host = rf.pr.partition("/")[0]
    failed = 0

    me = identities.get(host) if identities is not None else None
    if me is None:
        found = discover.resolve_identity(cmd, host, health=health, cancel=cancel)
        if isinstance(found, HostFailure):
            failed += 1
        else:
            me = found
            if identities is not None:
                identities[host] = found
    show = discover.fetch_pr_read(cmd, rf.pr, rf.pr_id, health=health, cancel=cancel)
    if isinstance(show, HostFailure):
        failed += 1
        show = None
    number = _number(rf.pr)
    snap = None
    if number is not None:
        cand = Candidate(
            pr=rf.pr, pr_id=rf.pr_id, repo=rf.repo, number=number, draft=False, updated_at="",
            head_sha=rf.anchor_head_sha or "", head_is_fork=None, author_id=None,
            author_login=None, author_is_bot=None,
        )  # fmt: skip
        got = discover.fetch_snapshot(cmd, cand, health=health, cancel=cancel)
        if isinstance(got, HostFailure):
            failed += 1
        else:
            snap = got
    else:
        failed += 1
    files = discover.fetch_files(cmd, rf.pr, health=health, cancel=cancel)
    if isinstance(files, HostFailure):
        failed += 1
        files = None

    # show says the PR is open and where it points; a PR that closed since is unbound too
    show_ok = show is not None and show.state == "open"
    show_head = show.head_sha if show is not None else None
    show_base = show.base_ref if show is not None else None

    tf = tier_facts(snap, files) if snap is not None else None
    if tf is None:
        tf = TierFacts(
            changed_files=files.changed_files if files is not None else None,
            files=files.files if files is not None else None,
            files_complete=files.files_complete if files is not None else None,
        )
    if show is not None:
        # the fork and default-branch facts come from show; a snapshot that disagrees is unknown
        snap_default, snap_fork = tf.base_is_default, tf.head_is_fork
        tf = replace(
            tf,
            base_is_default=show.base_is_default
            if snap is None or snap_default == show.base_is_default
            else None,
            head_is_fork=show.head_is_fork
            if snap is None or snap_fork == show.head_is_fork
            else None,
        )
    tf = replace(tf, model_risk=rf.model_risk)

    snap_complete: bool | None = None
    ci_head: str | None = None
    author_id = author_login = None
    author_bot: bool | None = None
    if snap is not None:
        used_ok = not (USED_PARTS & set(snap.incomplete))
        agrees = show_head is not None and snap.head_sha == show_head and snap.state == "open"
        snap_complete = bool(used_ok and agrees)
        ci_head_v = _get(snap.doc, "ci", "head_sha")
        ci_head = ci_head_v if isinstance(ci_head_v, str) else None
        a_id, a_login = _get(snap.doc, "author", "id"), _get(snap.doc, "author", "login")
        author_id = a_id if isinstance(a_id, str) else None
        author_login = a_login if isinstance(a_login, str) else None
        a_bot = _get(snap.doc, "author", "is_bot")
        author_bot = a_bot if isinstance(a_bot, bool) else None
        if "author_association" not in snap.doc:
            tf = replace(tf, author_association=MISSING)

    facts = HardRuleFacts(
        tier=tf,
        anchor_head_sha=rf.anchor_head_sha,
        anchor_base_ref=rf.anchor_base_ref,
        head_sha=show_head if show_ok else None,
        base_ref=show_base if show_ok else None,
        ci_head_sha=ci_head,
        files_head_sha=files.head_sha if files is not None else None,
        show_complete=True if show_ok else None,
        snapshot_complete=snap_complete,
        host=host,
        author_account_id=author_id,
        author_login=author_login,
        author_is_bot=author_bot,
        me_account_id=me.account_id if me is not None else None,
        me_login=me.login if me is not None else None,
        repo=rf.repo,
        round_repo=rf.round_repo,
        event=rf.event,
        edited=rf.edited,
        reanchored=rf.reanchored,
        meta=rf.meta,
    )
    return Bound(facts, failed)


__all__ = ["Bound", "RoundFacts", "bind_facts"]
