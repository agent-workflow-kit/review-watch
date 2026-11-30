"""Read-only views of what the sandbox PR holds, to prove what a post did (and did not do)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from tests.live.forge import SandboxPr
from tests.live.world import LiveWorld


def my_posts(world: LiveWorld, pr: SandboxPr) -> list[dict[str, Any]]:
    """The reviews (GitHub) or user notes (GitLab) the reviewer account wrote on the PR."""
    assert world.sandbox is not None
    sb = world.sandbox
    api = world.forge()
    if sb.backend == "github":
        reviews = api.call("GET", f"repos/{sb.repo}/pulls/{pr.number}/reviews?per_page=100")
        return [
            r for r in reviews if (r.get("user") or {}).get("login", "").lower() == sb.login.lower()
        ]
    notes = api.call(
        "GET", f"projects/{quote(sb.repo, safe='')}/merge_requests/{pr.number}/notes?per_page=100"
    )
    return [
        n
        for n in notes
        if not n.get("system") and n["author"]["username"].lower() == sb.login.lower()
    ]


SUMMARY_MARKER = "A review."  # the seeded draft's summary: one per posted review


def review_count(world: LiveWorld, pr: SandboxPr) -> int:
    """How many reviews the reviewer account posted: GitHub counts reviews; GitLab posts several
    notes per review (summary and one per finding), so it counts the summary notes."""
    posts = my_posts(world, pr)
    assert world.sandbox is not None
    if world.sandbox.backend == "github":
        return len(posts)
    return sum(1 for note in posts if SUMMARY_MARKER in str(note.get("body", "")))


def approved_by_me(world: LiveWorld, pr: SandboxPr) -> bool:
    assert world.sandbox is not None
    sb = world.sandbox
    api = world.forge()
    if sb.backend == "github":
        return any(r.get("state") == "APPROVED" for r in my_posts(world, pr))
    doc = api.call(
        "GET", f"projects/{quote(sb.repo, safe='')}/merge_requests/{pr.number}/approvals"
    )
    return any(
        u["user"]["username"].lower() == sb.login.lower() for u in doc.get("approved_by", [])
    )
