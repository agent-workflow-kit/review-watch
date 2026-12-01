"""Scenario builders for the fake pr-comment (tests/fakebin/fake_pr_comment.py).

The fake models the commands review-watch runs, ``review`` and ``approve`` (dry run and write)
and ``draft check``, plus ``--version``. The other commands accept their real flags and exit 99
(not modeled). A scenario is one JSON document (``world(...)``):

- ``version``: what ``--version`` prints after ``pr-comment ``.
- ``me_name``: config ``me.name`` (the default human actor; a test is never a TTY, so a run
  without ``--actor`` is ``auto:unknown`` as in the real tool).
- ``config``: ``allow_auto_approve``, ``gitlab_resolve_body_thread`` (``non_blocking``, ``never``,
  ``always``), ``mentions_allow``.
- ``prs``: what forgectl would report for each PR (``pr_state(...)``), plus the host's behavior
  (``state_step_fails``, ``drafts``, ``pending_review``, ``author_is_me``, ``moves``,
  ``invalid_positions``, ``body_thread_fails``, ``ids``).
- ``landed``: dedupe keys already on the host, ``{key: entry}`` (``landed_entry(...)``; an entry
  holds the key for the scenario's PRs, or for the one named by its ``pr``); a post that lands
  adds its key for its target PR (a key is per PR), so a rerun answers ``already_posted`` (state
  kept in ``state.json`` of the state dir, mode 0600, not in the scenario, so
  ``FakeTool.set_scenario`` between calls keeps it). Two simultaneous runs can both post: the
  state is locked only while a write loads, changes and saves it, never across a hang or sleep.
- ``faults``: ordered; the first whose ``when`` (``command``, ``host``, ``pr``, ``mode``, ``nth``)
  matches wins. ``mode`` is ``dry_run`` or ``write`` for ``review``. ``nth`` is the call's number
  among recorded calls that match the rest. A fault does one of ``error`` (an envelope the fake
  builds with the real ``landed`` and ``retry`` rules), ``raw`` (an off-contract answer, never
  validated), ``hang`` (block; a signal during a hung write ends it as the real tool does), and may
  first ``sleep`` (0 to 60 seconds). ``lands`` says whether the write reached the host before the
  fault (default: true for ``quick_action_ran``, ``approved_stale_head``, a GitLab
  ``outcome_partial``, an own ``audit_failed`` and a forgectl ``audit_failed`` whose
  ``details.outcome`` landed, else false); ``stage`` is ``call`` (the forgectl call: the pre-check
  of a dry run, the write of a post; the default) or ``read`` (before the PR is read). A fault
  has no other key, ``mode`` is ``dry_run``, ``write`` or ``check`` and ``command`` a pr-comment
  command or ``--version``.
- ``max_hang_seconds`` (0 to 120), ``record_env``: as for the other fakes.

A scenario the fake cannot honor is a harness error: ``fake pr-comment: harness error: ...`` on
stderr and exit 99, never a pr-comment exit code.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from tests.faketools import FAKEBIN, FakeTool, Toolbox

FAKE_SCRIPT = FAKEBIN / "fake_pr_comment.py"
VERSION = "0.39.1"  # the pr-comment release the schemas and the fake are pinned to
HEAD = "3f8a1c0d5e7b9a2c4d6e8f0a1b3c5d7e9f0a1b2c"
HEAD2 = "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a291807"
BASE_SHA = "a" * 40
MERGE_BASE = "b" * 40
DRAFT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
GH_PR = "github.com/acme/widgets#7"
GL_PR = "gitlab.com/grp/sub/proj#3"
ACTOR = "auto:review-watch"
HUMAN = "human:reviewer"


def pr_state(
    pr: str = GH_PR,
    *,
    state: str = "open",
    head_sha: str = HEAD,
    base_ref: str = "main",
    backend: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """What forgectl ``show`` reports for ``pr`` and how the host behaves when pr-comment posts.

    ``fields`` (all optional): ``base_sha``, ``merge_base_sha`` (null: unknown), ``pr_id``,
    ``author_is_me`` (an approval is refused ``self_approval``), ``pending_review`` (GitHub: a
    write is refused ``pending_review_exists``), ``drafts`` (GitLab: a count, refused
    ``drafts_present``), ``state_step_fails`` (GitLab: the approval or change request after the
    text fails, ``outcome_partial``), ``body_thread_fails`` (GitLab: the body thread cannot be
    resolved), ``moves`` (``{finding id: reason}``: findings a re-anchoring cannot map),
    ``invalid_positions`` (finding ids forgectl's position check refuses), ``ids`` (override of
    what a post answers: ``{ids, thread_ids, review_id}``).
    """
    host, _, rest = pr.partition("/")
    number = int(rest.rpartition("#")[2])
    kind = backend or ("gitlab" if host.startswith("gitlab") else "github")
    doc: dict[str, Any] = {
        "pr": pr,
        "pr_id": f"PR_kwDOexample{number}",
        "backend": kind,
        "state": state,
        "head_sha": head_sha,
        "base_ref": base_ref,
        "base_sha": BASE_SHA,
        "merge_base_sha": MERGE_BASE,
    }
    doc.update(fields)
    return doc


def finding(
    id: str = "f1", path: str = "src/app.py", line: int | None = 10, **fields: Any
) -> dict[str, Any]:
    out: dict[str, Any] = {"id": id, "path": path, "line": line, "body": f"Finding {id}."}
    out.update(fields)
    return out


def draft(
    pr: str = GH_PR,
    *,
    head_sha: str = HEAD,
    base_ref: str = "main",
    event: str = "comment",
    body: str = "A short summary.",
    draft_id: str = DRAFT_ID,
    findings: Sequence[Mapping[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A review draft that passes ``pr-comment draft check`` and the pinned review-draft schema."""
    doc: dict[str, Any] = {
        "schema_version": 1,
        "draft_id": draft_id,
        "pr": pr,
        "anchor": {
            "head_sha": head_sha,
            "base_ref": base_ref,
            "base_sha": BASE_SHA,
            "merge_base_sha": MERGE_BASE,
        },
        "event": event,
        "body": body,
        "findings": [dict(f) for f in (findings if findings is not None else [finding()])],
    }
    doc.update(overrides)
    return doc


def write_draft(path: Path, doc: Mapping[str, Any] | str) -> Path:
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return path


def landed_entry(
    event: str = "comment",
    *,
    review_id: str | None = "gh:r:R_0",
    ids: Sequence[str] = ("gh:rc:RC_0",),
    thread_ids: Sequence[str] = (),
    state_done: bool = True,
    body_thread_resolved: bool | None = None,
) -> dict[str, Any]:
    """A review already on the host under a dedupe key (scenario ``landed``)."""
    return {
        "event": event,
        "review_id": review_id,
        "ids": list(ids),
        "thread_ids": list(thread_ids),
        "state_done": state_done,
        "body_thread_resolved": body_thread_resolved,
    }


def error(code: str, message: str | None = None, **fields: Any) -> dict[str, Any]:
    """An error for a fault (``fields``: ``reason``, ``details``, ``retry_after``,
    ``lower_error``, ``write`` (a ``[landed, retry]`` pair, for ``lower_contract_mismatch`` after a
    write and ``audit_failed``), ``hook``, ``hook_stderr``, ``escalated_by``, ``escalated_hooks``,
    ``decision_ids``)."""
    return {"code": code, "message": message or f"{code} (fake)", **fields}


def fault(
    *,
    command: str | None = None,
    host: str | None = None,
    pr: str | None = None,
    mode: str | None = None,
    nth: int | list[int] | None = None,
    **behavior: Any,
) -> dict[str, Any]:
    """A fault (``behavior``: ``error``, ``raw``, ``hang``, ``sleep``, ``lands``, ``stage``) for the
    calls ``when`` names. A given selector must be meaningful (non-empty, ``nth`` from 1)."""
    for name, value in (("command", command), ("host", host), ("pr", pr), ("mode", mode)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"fault {name} must be a non-empty string, not {value!r}")
    if mode is not None and mode not in ("dry_run", "write", "check", "version", "help"):
        raise ValueError(f"fault mode must be dry_run, write, check, version or help, not {mode!r}")
    if nth is not None:
        numbers = nth if isinstance(nth, list) else [nth]
        if not numbers or not all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in numbers
        ):
            raise ValueError(f"fault nth counts calls from 1: {nth!r}")
    selectors = {"command": command, "host": host, "pr": pr, "mode": mode, "nth": nth}
    when = {k: v for k, v in selectors.items() if v is not None}
    return {"when": when, **behavior}


def world(
    prs: Iterable[Mapping[str, Any]] = (),
    *,
    config: Mapping[str, Any] | None = None,
    faults: Iterable[Mapping[str, Any]] = (),
    landed: Mapping[str, Mapping[str, Any]] | None = None,
    version: str = VERSION,
    me_name: str = "reviewer",
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "version": version,
        "me_name": me_name,
        "config": dict(config or {}),
        "prs": [dict(p) for p in prs],
        "faults": [dict(f) for f in faults],
    }
    if landed:
        doc["landed"] = {k: dict(v) for k, v in landed.items()}
    return doc


def install(tools: Toolbox, scenario: Mapping[str, Any]) -> FakeTool:
    return tools.install("pr-comment", FAKE_SCRIPT, scenario)


# --- argv as review-watch builds it (interface.md, Post intent and recovery) ----------------


def review_args(
    draft_file: str | Path,
    *,
    pr: str = GH_PR,
    head: str = HEAD,
    actor: str = ACTOR,
    decision_ids: Sequence[str] = (),
    approve: bool = False,
    reanchor_to: str | None = None,
    plan: str | None = None,
) -> list[str]:
    """The ``pr-comment review`` argv of the dry run (``plan`` None) or the post (``plan`` the
    ``plan_sha256`` the dry run printed), exactly as the interface table spells it."""
    args = ["review", pr, "--draft-file", str(draft_file)]
    if plan is None:
        args.append("--dry-run")
    if reanchor_to is not None:
        args += ["--reanchor-to", reanchor_to]
    if approve:
        args.append("--approve")
    args += ["--actor", actor, *(f"--decision-id={d}" for d in decision_ids)]
    args += ["--expected-head", head]
    if plan is not None:
        args += ["--yes", "--expect-plan", plan]
    args.append("--json")
    return args


def approve_args(
    *,
    pr: str = GH_PR,
    head: str = HEAD,
    base: str = "main",
    actor: str = HUMAN,
    plan: str | None = None,
    override: str | None = None,
) -> list[str]:
    """The ``pr-comment approve`` argv of the dry run (``plan`` None) or the approval, exactly as
    the interface table of ``approve`` spells it (no body file, no decision id, no dedupe key)."""
    args = ["approve", pr, "--expected-head", head, f"--expected-base={base}", "--actor", actor]
    if plan is None:
        args.append("--dry-run")
    else:
        if override is not None:
            args.append(f"--override-escalation={override}")
        args += ["--yes", "--expect-plan", plan]
    args.append("--json")
    return args


# --- named scenarios ----------------------------------------------------------------------


def _github(*faults: Mapping[str, Any], **kw: Any) -> dict[str, Any]:
    return world([pr_state(GH_PR, **kw)], faults=faults)


def _gitlab(*faults: Mapping[str, Any], **kw: Any) -> dict[str, Any]:
    return world([pr_state(GL_PR, **kw)], faults=faults)


def _write_error(code: str, **fields: Any) -> dict[str, Any]:
    """A fault of the first post call (a dry run is not affected)."""
    lands = fields.pop("lands", None)
    behavior: dict[str, Any] = {"error": error(code, **fields)}
    if lands is not None:
        behavior["lands"] = lands
    return fault(command="review", mode="write", nth=1, **behavior)


def _unknown_then_veto() -> dict[str, Any]:
    """The first write lands and its answer is lost; the retry is vetoed by a hook (exit 11)."""
    return _github(
        fault(command="review", mode="write", nth=1, error=error("outcome_unknown"), lands=True),
        fault(
            command="review",
            mode="write",
            nth=2,
            error=error("vetoed", hook="pre-post", hook_stderr="no weekends"),
        ),
    )


def _unknown_then_escalation() -> dict[str, Any]:
    return _github(
        fault(command="review", mode="write", nth=1, error=error("outcome_unknown"), lands=True),
        fault(
            command="review",
            mode="write",
            nth=2,
            error=error(
                "escalated",
                escalated_by="pr-comment",
                escalated_hooks=[{"hook": "pre-post", "index": 0}],
                hook="pre-post",
                hook_stderr="needs a human",
            ),
        ),
    )


def _event_changed() -> dict[str, Any]:
    """A comment review of this draft is already on GitHub; the draft now asks for changes."""
    key = f"prc:rv:{DRAFT_ID}"
    return world(
        [pr_state(GH_PR)],
        landed={key: landed_entry("comment", review_id="gh:r:R_9", ids=["gh:rc:RC_9"])},
    )


SCENARIOS: dict[str, Callable[[], dict[str, Any]]] = {
    # the ordinary cases
    "github_open": lambda: _github(),
    "gitlab_open": lambda: _gitlab(),
    "pushed": lambda: _github(head_sha=HEAD2),
    "retargeted": lambda: _github(base_ref="release"),
    "closed": lambda: _github(state="closed"),
    "merged": lambda: _github(state="merged"),
    "not_found": lambda: world([]),
    "self_authored": lambda: _github(author_is_me=True),
    "gitlab_drafts_present": lambda: _gitlab(drafts=2),
    "github_pending_review": lambda: _github(pending_review=True),
    # row: exit 0, also with already_posted (a rerun after "outcome_unknown_lands")
    # row: exit 12 landed true / retry none (a warning the round keeps)
    "quick_action_ran": lambda: _github(
        _write_error("quick_action_ran", details={"ids": ["gh:ic:IC_1"]})
    ),
    "approved_stale_head": lambda: _github(
        _write_error("approved_stale_head", details={"ids": ["gh:r:R_1"]})
    ),
    # pr-comment's own audit trail failed after the write: the result is in details.outcome
    "audit_failed_posted": lambda: _github(_write_error("audit_failed", own=True, lands=True)),
    # forgectl's audit_failed passed through: details null, which the pinned schema rejects (the
    # real tool at the pinned tag does the same, see the fidelity tests)
    "forgectl_audit_failed_posted": lambda: _github(
        _write_error("audit_failed", details={"outcome": "posted"}, lands=True)
    ),
    # row: exit 2 or 20, or exit 12 landed false / same_command: back to drafted
    "rate_limited": lambda: _github(_write_error("rate_limited", retry_after=60)),
    "auth_required": lambda: _github(_write_error("auth_required")),
    "permission_denied": lambda: _github(_write_error("permission_denied")),
    "network_error": lambda: _github(_write_error("network_error")),
    "upstream_error": lambda: _github(_write_error("upstream_error")),
    "unsupported_host_version": lambda: _github(_write_error("unsupported_host_version")),
    "wrong_host_response": lambda: _github(_write_error("wrong_host_response")),
    "invalid_position_on_write": lambda: _github(
        _write_error(
            "invalid_position",
            details={
                "invalid": [
                    {"index": 0, "path": "a.py", "line": 1, "side": "right", "start_line": None}
                ]
            },
        )
    ),
    "tool_missing": lambda: _github(
        fault(
            command="review",
            mode="write",
            stage="read",
            error=error("tool_missing", details={"install": "pipx install forgectl"}),
        )
    ),
    "audit_unavailable": lambda: _github(
        fault(command="review", mode="write", stage="read", error=error("audit_unavailable"))
    ),
    "state_unsafe": lambda: _github(
        fault(
            command="review",
            mode="write",
            stage="read",
            error=error("state_unsafe", details={"path": "/state/pr-comment", "errno": "EACCES"}),
        )
    ),
    "lower_contract_mismatch": lambda: _github(
        fault(
            command="review",
            mode="write",
            stage="read",
            error=error(
                "lower_contract_mismatch", details={"command": "show", "lower_version": None}
            ),
        )
    ),
    "internal": lambda: _github(
        fault(command="review", mode="write", error=error("internal", "unexpected"))
    ),
    # row: everything else: the round stays posting
    "outcome_unknown_lands": lambda: _github(
        _write_error("outcome_unknown", lands=True)  # posted, the answer was lost
    ),
    "outcome_unknown_lost": lambda: _github(_write_error("outcome_unknown", lands=False)),
    "outcome_unknown_then_veto": _unknown_then_veto,
    "outcome_unknown_then_escalation": _unknown_then_escalation,
    "vetoed": lambda: _github(_write_error("vetoed", hook="pre-post", hook_stderr="no weekends")),
    "escalated": lambda: _github(
        _write_error(
            "escalated",
            escalated_by="pr-comment",
            escalated_hooks=[{"hook": "pre-post", "index": 0}],
            hook="pre-post",
            hook_stderr="needs a human",
        )
    ),
    "escalated_by_forgectl": lambda: _github(
        _write_error(
            "escalated",
            escalated_by="forgectl",
            escalated_hooks=[{"hook": "pre-post", "index": 1}],
        )
    ),
    "host_rejected": lambda: _github(_write_error("host_rejected", details={"status": 422})),
    "host_rejected_leftover": lambda: _github(
        _write_error("host_rejected", details={"status": 500, "leftover_drafts": 1})
    ),
    "gitlab_partial_approve": lambda: _gitlab(state_step_fails=True),
    "github_event_changed": _event_changed,
    "gitlab_review_body_thread_unresolved": lambda: _gitlab(body_thread_fails=True),
    "hang_on_write": lambda: _github(
        fault(command="review", mode="write", nth=1, hang=True, lands=True)
    ),
    "hang_on_dry_run": lambda: _github(fault(command="review", mode="dry_run", nth=1, hang=True)),
}


def scenario(name: str) -> dict[str, Any]:
    """The named scenario (a ``world``); one PR, ``github.com/acme/widgets#7`` or
    ``gitlab.com/grp/sub/proj#3``, at ``HEAD`` on ``main``, unless the name says otherwise."""
    try:
        return SCENARIOS[name]()
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {sorted(SCENARIOS)}") from None
