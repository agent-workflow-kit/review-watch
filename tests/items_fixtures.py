"""Builders shared by the item tests and the item worker process (plain imports only).

Candidates, snapshot documents and ``Taken`` objects with the shapes ``discover`` and
``snapshots`` produce, so the item writer is driven by the same values the poll will hand it.
"""

from __future__ import annotations

from typing import Any

from review_watch import discover, snapshots
from review_watch.skiprules import SkipConfig

GH = "github.com"
GL = "gitlab.com"
SHA = "a" * 40
SHA2 = "b" * 40
T0 = "2026-10-02T10:00:00Z"
T1 = "2026-10-02T11:00:00Z"
T2 = "2026-10-02T12:00:00Z"


def identity(host: str = GH, account_id: str = "9000") -> discover.Identity:
    return discover.Identity(
        host=host,
        backend="github" if host == GH else "gitlab",
        login="review-bot-me",
        account_id=account_id,
    )


def config(**kw: Any) -> SkipConfig:
    base: dict[str, Any] = {
        "external_authors": "skip",
        "trusted_authors": [],
        "trusted_author_ids": [],
        "authors": {},
    }
    base.update(kw)
    return SkipConfig.from_strings(**base)


def candidate(
    n: int = 7, host: str = GH, repo: str = "acme/widgets", **kw: Any
) -> discover.Candidate:
    base: dict[str, Any] = {
        "pr": f"{host}/{repo}#{n}",
        "pr_id": f"PR_{n}",
        "repo": f"{host}/{repo}",
        "number": n,
        "draft": False,
        "updated_at": T0,
        "head_sha": SHA,
        "head_is_fork": False,
        "author_id": "1001",
        "author_login": "alice",
        "author_is_bot": False,
    }
    base.update(kw)
    return discover.Candidate(**base)


def request(
    instance: str | None = "i1",
    *,
    state: str = "outstanding",
    requested_at: str | None = "2026-10-02T08:00:00Z",
    account_id: str = "9000",
    kind: str = "user",
) -> dict[str, Any]:
    return {
        "reviewer": {"login": "review-bot-me", "id": account_id, "kind": kind},
        "state": state,
        "code_owner": False,
        "instance": instance,
        "requested_at": requested_at,
    }


def doc(
    backend: str = "github", requests: list[dict[str, Any]] | None = None, **kw: Any
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "backend": backend,
        "author": {"id": "1001", "login": "alice", "is_bot": False},
        "author_association": "MEMBER" if backend == "github" else None,
        "head": {"is_fork": False, "sha": SHA},
        "draft": False,
        "labels": [],
        "review_requests": [request()] if requests is None else requests,
        "reviews": [],
    }
    base.update(kw)
    return base


def taken(
    document: dict[str, Any] | None = None,
    cand: discover.Candidate | None = None,
    *,
    host: str = GH,
    state: str = "open",
    head: str | None = None,
    updated: str | None = None,
    complete: bool = True,
    incomplete: tuple[str, ...] = (),
    draft: bool | None = None,
    pr: str | None = None,
    repo: str | None = None,
) -> snapshots.Taken:
    """A taken snapshot. Defaults: current (the listing's head and update time)."""
    c = cand or candidate(host=host)
    body = document if document is not None else doc("github" if host == GH else "gitlab")
    snap = discover.Snapshot(
        pr=pr or c.pr,
        pr_id=c.pr_id,
        repo=repo or c.repo,
        number=c.number,
        state=state,
        draft=body.get("draft", False) if draft is None else draft,
        updated_at=updated or c.updated_at,
        head_sha=head or c.head_sha,
        complete=complete,
        incomplete=incomplete,
        doc=body,
    )
    return snapshots.Taken(pick=snapshots.Pick(c, "new"), snapshot=snap)


def insert_item(conn: Any, **kw: Any) -> str:
    """A raw item row (tests of states the writer reaches only through several steps)."""
    base: dict[str, Any] = {
        "id": None,
        "instance": None,
        "skip_reason": None,
        "request_state": None,
        "request_seen_at": None,
    }
    base.update(kw)
    if base["id"] is None:
        n = conn.execute("SELECT count(*) FROM items").fetchone()[0]
        alphabet = "abcdefghijklmnopqrstuvwxyz234567"
        base["id"] = "rw-" + "".join(alphabet[(n >> s) & 31] for s in range(35, -1, -5))
    ts = "2026-10-02T09:00:00.000000Z"
    conn.execute(
        "INSERT INTO items (id, pr_id, pr, repo, reviewer, instance, state, skip_reason,"
        " request_state, request_seen_at, created_at, updated_at, first_seen_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            base["id"],
            base["pr_id"],
            base["pr"],
            base["repo"],
            base["reviewer"],
            base["instance"],
            base["state"],
            base["skip_reason"],
            base["request_state"],
            base["request_seen_at"],
            ts,
            ts,
            ts,
        ),
    )
    return str(base["id"])


def row_for(**kw: Any) -> Any:
    from review_watch import items

    base: dict[str, Any] = {
        "id": "rw-aaaaaaaa",
        "pr_id": "PR_1",
        "pr": f"{GH}/a/b#1",
        "repo": f"{GH}/a/b",
        "reviewer": "github.com/9000",
        "instance": None,
        "state": "open",
        "skip_reason": None,
        "request_state": None,
        "requested_at": None,
        "request_seen_at": None,
        "not_found_count": 0,
        "unreachable": False,
        "vetoed_head": None,
        "last_checked_at": None,
        "first_seen_at": None,
        "last_seen_at": None,
        "created_at": "2026-10-02T09:00:00.000000Z",
        "updated_at": "2026-10-02T09:00:00.000000Z",
        "rev": 0,
        "last_snapshot_at": None,
        "posted_since_snapshot": False,
        "needs_snapshot": False,
    }
    base.update(kw)
    return items.ItemRow(**base)
