"""Scenario builders for the fake forgectl (tests/fakebin/fake_forgectl.py).

A scenario is one JSON document (``world(...)``):

- ``version``: what ``--version`` prints after ``forgectl ``.
- ``now``: the fixed clock for ``--updated-since`` durations.
- ``hosts``: ``{host: entry}``; entry keys ``backend``, ``login``, ``id``, ``me``,
  ``me_matches_login``, ``token_source``, ``scopes``, ``in_scope`` (false: an undeclared built-in
  with no credential, left out of an unscoped ``prs``), ``complete`` (false: the host cut its
  list), ``rate_limit`` (``{remaining, reset_at}``) and ``error`` (``{code, message}``: every
  read of that host fails, as an identity or listing failure does).
- ``prs``: full snapshot documents (``snapshot(...)``). ``show`` and ``prs`` are projections of
  them, as in forgectl, so one document cannot disagree with itself.
- ``files``: ``{pr: files document}`` (a default empty one otherwise).
- ``faults``: ordered; the first whose ``when`` (``command``, ``host``, ``pr``, ``nth``, the
  call's number among calls that match the rest) matches wins. A fault does one of: ``error``
  (a forgectl error with its envelope and exit), ``raw`` (an off-contract answer, for contract
  mismatch tests; never validated against the schemas), ``hang`` (block until signalled), and may
  first ``sleep`` seconds.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from tests.faketools import FAKEBIN, FakeTool, Toolbox

FAKE_SCRIPT = FAKEBIN / "fake_forgectl.py"
VERSION = "0.56.2"  # the forgectl release the schemas and the fake are pinned to
SHA = "3f8a1c0d5e7b9a2c4d6e8f0a1b3c5d7e9f0a1b2c"
ME = "reviewer"
ME_ID = "1001"
T0 = "2026-10-01T08:00:00Z"
T1 = "2026-10-02T08:30:00Z"


def host(
    backend: str = "github",
    *,
    login: str | None = ME,
    id: str | None = ME_ID,
    me: str | None = None,
    me_matches_login: bool | None = True,
    token_source: str = "token_env",
    scopes: list[str] | None = None,
    in_scope: bool = True,
    complete: bool = True,
    rate_limit: Mapping[str, Any] | None = None,
    error: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "backend": backend,
        "login": login,
        "id": id,
        "me": login if me is None else me,
        "me_matches_login": me_matches_login,
        "token_source": token_source,
        "scopes": scopes,
        "in_scope": in_scope,
        "complete": complete,
    }
    if rate_limit is not None:
        entry["rate_limit"] = dict(rate_limit)
    if error is not None:
        entry["error"] = dict(error)
    return entry


def snapshot(
    pr: str = "github.com/acme/widgets#7",
    *,
    author: str = "alice",
    head_sha: str = SHA,
    updated_at: str = T1,
    state: str = "open",
    draft: bool = False,
    requested: Iterable[tuple[str, str]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A snapshot document that validates against the pinned ``cli/snapshot`` schema.

    ``requested`` is ``(login, state)`` pairs (default: the host's me, outstanding); extra keyword
    arguments replace top-level fields.
    """
    host_, _, rest = pr.partition("/")
    path, _, number_text = rest.rpartition("#")
    number = int(number_text)
    gitlab = overrides.pop("backend", "gitlab" if host_.startswith("gitlab") else "github")
    url = (
        f"https://{host_}/{path}/-/merge_requests/{number}"
        if gitlab == "gitlab"
        else f"https://{host_}/{path}/pull/{number}"
    )
    pairs = [(ME, "outstanding")] if requested is None else list(requested)
    ts = "2026-10-02T09:00:00Z"
    merged = state == "merged"
    doc: dict[str, Any] = {
        "pr": pr,
        "repo": f"{host_}/{path}",
        "repo_id": "R_kgDOexample1",
        "pr_id": f"PR_kwDOexample{number}",
        "number": number,
        "url": url,
        "backend": gitlab,
        "title": f"Change {number}",
        "body": "A change.",
        "author": {"login": author, "id": f"u-{author}", "is_bot": False},
        "state": state,
        "draft": draft,
        "created_at": T0,
        "updated_at": updated_at,
        "closed_at": updated_at if state != "open" else None,
        "merged_at": updated_at if merged else None,
        "merged_by": ME if merged else None,
        "labels": [],
        "author_association": "MEMBER",
        "head": {
            "sha": head_sha,
            "ref": f"feature/{number}",
            "repo": f"{host_}/{path}",
            "is_fork": False,
            "pushed_at": ts,
            "pushed_at_source": "push_event",
        },
        "base": {"ref": "main", "sha": "a" * 40, "is_default": True},
        "merged_head_sha": head_sha if merged else None,
        "merge_commit_sha": "b" * 40 if merged else None,
        "head_fetch_ref": (
            f"refs/merge-requests/{number}/head"
            if gitlab == "gitlab"
            else f"refs/pull/{number}/head"
        ),
        "mergeable": None if state != "open" else True,
        "blocked_by": [],
        "auto_merge": {"enabled": False, "by": None},
        "merge_queue": False,
        "merge_methods_allowed": ["squash", "merge"],
        "additions": 3,
        "deletions": 1,
        "changed_files": 1,
        "review_decision": "review_required",
        "approvals": 0,
        "approvals_at_head": 0,
        "approvals_left": None,
        "review_requests": [
            {
                "reviewer": {"login": login, "id": f"u-{login}", "kind": "user"},
                "state": request_state,
                "code_owner": None,
                "instance": f"RRE_{number}_{login}",
                "requested_at": T0,
            }
            for login, request_state in pairs
        ],
        "teams_visible": True,
        "reviews": [],
        "latest_by_reviewer": [],
        "threads": [],
        "ci": {
            "state": "passing",
            "head_sha": head_sha,
            "for_current_head": True,
            "complete": True,
            "checks": [],
        },
        "activity": {
            "comments_total": 0,
            "unresolved_threads": 0,
            "others_since_push": 0,
            "awaiting_my_reply": 0,
        },
        "rate_limit": {"host": host_, "remaining": 4990, "reset_at": "2026-10-02T10:00:00Z"},
        "complete": True,
        "incomplete": [],
        "fetched_at": ts,
    }
    doc.update(overrides)
    return doc


def files_doc(
    pr: str, head_sha: str = SHA, paths: Sequence[str] = ("src/app.py",)
) -> dict[str, Any]:
    return {
        "pr": pr,
        "head_sha": head_sha,
        "files": [
            {"path": p, "previous_path": None, "status": "modified", "additions": 1, "deletions": 0}
            for p in paths
        ],
        "files_complete": True,
        "changed_files": len(paths),
    }


def error(code: str, message: str | None = None, **fields: Any) -> dict[str, Any]:
    return {"code": code, "message": message or f"{code} (fake)", **fields}


def fault(
    *,
    command: str | None = None,
    host: str | None = None,
    pr: str | None = None,
    nth: int | list[int] | None = None,
    **behavior: Any,
) -> dict[str, Any]:
    when = {k: v for k, v in {"command": command, "host": host, "pr": pr, "nth": nth}.items() if v}
    return {"when": when, **behavior}


def world(
    hosts: Mapping[str, Mapping[str, Any]] | None = None,
    prs: Iterable[Mapping[str, Any]] = (),
    *,
    files: Mapping[str, Any] | None = None,
    faults: Iterable[Mapping[str, Any]] = (),
    version: str = VERSION,
    now: str | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "version": version,
        "hosts": dict(hosts) if hosts is not None else {"github.com": host()},
        "prs": [dict(p) for p in prs],
        "files": dict(files or {}),
        "faults": [dict(f) for f in faults],
    }
    if now is not None:
        doc["now"] = now
    return doc


def install(tools: Toolbox, scenario: Mapping[str, Any]) -> FakeTool:
    return tools.install("forgectl", FAKE_SCRIPT, scenario)
