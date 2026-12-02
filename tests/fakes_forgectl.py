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
- ``diffs``: ``{pr: text | {diff, head_sha, base_sha, merge_base_sha}}`` for ``diff`` (an empty
  diff at the PR's head otherwise); ``too_large`` and the like are faults.
- ``compares``: ``[{from, to, status, diff?}]`` for ``compare`` (``identical`` for equal shas and
  ``unavailable`` for any other pair otherwise).
- ``faults``: ordered; the first whose ``when`` (``command``, ``host``, ``pr``, ``nth``, the
  call's number among calls that match the rest) matches wins. A fault does one of: ``error``
  (a forgectl error with its envelope and exit), ``raw`` (an off-contract answer, for contract
  mismatch tests; never validated against the schemas), ``hang`` (block until signalled), and may
  first ``sleep`` seconds. ``--version`` is a command like the others (``command="--version"``).
- ``max_hang_seconds``: how long a ``hang`` lasts when nothing signals the process (default 120).
- ``record_env``: extra environment names to record in ``calls.jsonl`` (never credentials).

A scenario the fake cannot honor (a fault with a bad ``nth``, ``sleep``, error code, a host with no
backend) is a harness error: ``fake forgectl: harness error: ...`` on stderr and exit 99.

Named scenarios (``scenario(name)``, ``SCENARIOS``) cover the shapes review-watch must handle;
see the table at the end of this module.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from tests.faketools import FAKEBIN, FakeTool, Toolbox

FAKE_SCRIPT = FAKEBIN / "fake_forgectl.py"
VERSION = "0.57.0"  # the forgectl release the schemas and the fake are pinned to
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


_REQUEST_FIELDS = frozenset({"kind", "instance", "requested_at", "code_owner", "id"})


def request(login: str, state: str = "outstanding", **fields: Any) -> dict[str, Any]:
    """One review request for ``snapshot(requested=[...])``.

    ``fields`` (``kind`` user or team, ``instance``, ``requested_at``, ``code_owner``, ``id``)
    replace the defaults; pass ``instance=None`` or ``requested_at=None`` for a null.
    """
    if unknown := set(fields) - _REQUEST_FIELDS:
        raise ValueError(f"unknown review request fields {sorted(unknown)}")
    return {"login": login, "state": state, **fields}


def review(
    login: str,
    state: str = "commented",
    *,
    submitted_at: str = T0,
    commit_sha: str | None = SHA,
    minimized: bool = False,
) -> dict[str, Any]:
    """A GitHub review object (``snapshot(reviews=[...])``); ``minimized`` is forgectl 0.57's
    ``isMinimized`` (the host hid the review)."""
    return {
        "id": f"gh:r:{re.sub('[^A-Za-z0-9]', '', login)}1",
        "author": {"login": login, "id": f"u-{login}", "is_bot": False},
        "state": state,
        "commit_sha": commit_sha,
        "submitted_at": submitted_at,
        "body": "",
        "minimized": minimized,
    }


def latest(login: str, state: str = "commented", *, at: str | None = T0) -> dict[str, Any]:
    """The ``latest_by_reviewer`` entry that matches ``review(login, state)``."""
    return {
        "login": login,
        "id": f"u-{login}",
        "state": state,
        "commit_sha": SHA,
        "at": at,
        "can_push": None,
    }


def snapshot(
    pr: str = "github.com/acme/widgets#7",
    *,
    author: str = "alice",
    author_is_bot: bool | None = False,
    head_sha: str = SHA,
    updated_at: str = T1,
    state: str = "open",
    draft: bool = False,
    requested: Iterable[tuple[str, str] | Mapping[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A snapshot document that validates against the pinned ``cli/snapshot`` schema.

    ``requested`` is ``(login, state)`` pairs or ``request(...)`` dicts (default: the host's me,
    outstanding); ``author_is_bot=None`` is the unknown bot flag; extra keyword arguments replace
    top-level fields.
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
    asked = [request(ME)] if requested is None else [
        request(*r) if isinstance(r, tuple) else dict(r) for r in requested
    ]  # fmt: skip
    ts = "2026-10-02T09:00:00Z"
    merged = state == "merged"
    doc: dict[str, Any] = {
        "pr": pr,
        "repo": f"{host_}/{path}",
        "repo_id": "R_kgDOexample1",
        # a real pr_id is host-global: two repositories never share one, so the repo is in it
        "pr_id": f"PR_kwDO{hashlib.sha256(f'{host_}/{path}'.encode()).hexdigest()[:6]}x{number}",
        "number": number,
        "url": url,
        "backend": gitlab,
        "title": f"Change {number}",
        "body": "A change.",
        "author": {"login": author, "id": f"u-{author}", "is_bot": author_is_bot},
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
                "reviewer": {
                    "login": r["login"],
                    "id": r.get("id", f"u-{r['login']}"),
                    "kind": r.get("kind", "user"),
                },
                "state": r["state"],
                "code_owner": r.get("code_owner"),
                "instance": (
                    r["instance"]
                    if "instance" in r
                    else f"RRE_{number}_{re.sub('[^A-Za-z0-9]', '', r['login'])}"
                ),
                "requested_at": r["requested_at"] if "requested_at" in r else T0,
            }
            for r in asked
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
    """A fault (``behavior``: ``error``, ``raw``, ``hang``, ``sleep``) for the calls ``when`` names.

    A selector that is given must be meaningful: an empty ``host`` or ``pr``, or an ``nth`` below 1
    (calls count from 1), would never match or silently match everything, so it is a ValueError.
    """
    for name, value in (("command", command), ("host", host), ("pr", pr)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"fault {name} must be a non-empty string, not {value!r}")
    if nth is not None:
        numbers = nth if isinstance(nth, list) else [nth]
        if not numbers or not all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in numbers
        ):
            raise ValueError(f"fault nth counts calls from 1: {nth!r}")
    selectors = {"command": command, "host": host, "pr": pr, "nth": nth}
    when = {k: v for k, v in selectors.items() if v is not None}
    return {"when": when, **behavior}


def world(
    hosts: Mapping[str, Mapping[str, Any]] | None = None,
    prs: Iterable[Mapping[str, Any]] = (),
    *,
    files: Mapping[str, Any] | None = None,
    diffs: Mapping[str, Any] | None = None,
    compares: Iterable[Mapping[str, Any]] = (),
    faults: Iterable[Mapping[str, Any]] = (),
    version: str = VERSION,
    now: str | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "version": version,
        "hosts": dict(hosts) if hosts is not None else {"github.com": host()},
        "prs": [dict(p) for p in prs],
        "files": dict(files or {}),
        "diffs": dict(diffs or {}),
        "compares": [dict(c) for c in compares],
        "faults": [dict(f) for f in faults],
    }
    if now is not None:
        doc["now"] = now
    return doc


def install(tools: Toolbox, scenario: Mapping[str, Any]) -> FakeTool:
    return tools.install("forgectl", FAKE_SCRIPT, scenario)


# --- named scenarios ----------------------------------------------------------------------

_GH_PR = "github.com/acme/widgets#7"
_GL_PR = "gitlab.com/grp/sub/proj#3"


def _github(*prs: Mapping[str, Any]) -> dict[str, Any]:
    return world({"github.com": host()}, prs)


def _gitlab(*prs: Mapping[str, Any]) -> dict[str, Any]:
    return world({"gitlab.com": host("gitlab", id="11")}, prs)


def _team_and_direct() -> dict[str, Any]:
    """My direct request next to a team request: only the direct one counts."""
    asked = [request("platform", kind="team", id="t-platform", instance="RRE_team"), request(ME)]
    return _github(snapshot(_GH_PR, requested=asked))


def _null_instance() -> dict[str, Any]:
    return _github(snapshot(_GH_PR, requested=[request(ME, instance=None)]))


def _null_is_bot() -> dict[str, Any]:
    return _github(snapshot(_GH_PR, author_is_bot=None))


def _null_requested_at() -> dict[str, Any]:
    return _github(snapshot(_GH_PR, requested=[request(ME, requested_at=None)]))


def _draft() -> dict[str, Any]:
    return _github(snapshot(_GH_PR, draft=True))


def _draft_ready() -> dict[str, Any]:
    """``draft`` after the author marked it ready (switch with ``FakeTool.set_scenario``)."""
    return _github(snapshot(_GH_PR, draft=False, updated_at="2026-10-02T10:00:00Z"))


def _already_reviewed_github() -> dict[str, Any]:
    """GitHub clears a finished request, so the signal is a null ``requested_at`` plus my review."""
    return _github(
        snapshot(
            _GH_PR,
            requested=[request(ME, requested_at=None)],
            reviews=[review(ME, "approved")],
            latest_by_reviewer=[latest(ME, "approved")],
        )
    )


def _already_reviewed_gitlab() -> dict[str, Any]:
    """GitLab keeps a finished request, with state ``reviewed``."""
    return _gitlab(snapshot(_GL_PR, requested=[request(ME, "reviewed")]))


def _gitlab_finished_requests() -> dict[str, Any]:
    """GitLab lists finished requests next to outstanding ones (forgectl CF-2)."""
    return _gitlab(
        snapshot("gitlab.com/grp/sub/proj#3", requested=[request(ME, "reviewed")]),
        snapshot("gitlab.com/grp/sub/proj#4", requested=[request(ME, "outstanding")]),
    )


SCENARIOS: dict[str, Callable[[], dict[str, Any]]] = {
    "team_and_direct": _team_and_direct,
    "null_instance": _null_instance,
    "null_is_bot": _null_is_bot,
    "null_requested_at": _null_requested_at,
    "draft": _draft,
    "draft_ready": _draft_ready,
    "already_reviewed_github": _already_reviewed_github,
    "already_reviewed_gitlab": _already_reviewed_gitlab,
    "gitlab_finished_requests": _gitlab_finished_requests,
}


def scenario(name: str) -> dict[str, Any]:
    """The named scenario (a ``world``); one PR, ``github.com/acme/widgets#7`` or
    ``gitlab.com/grp/sub/proj#3``, unless the name says otherwise."""
    try:
        return SCENARIOS[name]()
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {sorted(SCENARIOS)}") from None
