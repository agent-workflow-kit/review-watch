"""Scenario builders for the fake review-run (tests/fakebin/fake_review_run.py).

A scenario is one JSON document (``world(...)``):

- ``version``: what ``--version`` prints after ``review-run `` (default: the pinned release).
- ``now``: the fixed clock; each run the fake creates is one second later than the last.
- ``runs``: seed run objects (``run(...)``); ``list`` and ``show`` read them next to the runs the
  fake itself creates (``run`` and ``resume`` remember what they did in the fake's state dir).
- ``overlay``: ``{run_id: fields}`` merged over any run when it is read: how a test makes a run
  it started finish, escalate or fail between calls (``FakeTool.set_scenario``).
- ``drafts``: ``{run_id: draft}``, what ``show <run> --draft`` prints for a ``done`` run (a dict
  is dumped as JSON, a string is printed as it is). ``world`` adds ``draft(...)`` for every seed
  run that is ``done`` and has no entry.
- ``faults``: ordered; the first whose ``when`` (``command``, ``pr`` (canonical, ``run`` only),
  ``run`` (the resolved run id; ``fault(run_id=...)``), ``nth``, the call's number among calls
  that match the rest) matches wins. A fault does one of: ``error`` (an error envelope:
  ``{code, message, reason,
  details, tool, lower_code, hook, decision_ids}``, with the exit its code maps to), ``run`` (for
  ``run`` and ``resume``: field overrides of the run the command creates or continues, printed
  as the run object with the exit code the real outcome mapping gives: a ``failed`` or
  ``escalated`` run, say), ``raw`` (an off-contract answer, for contract-mismatch tests; never
  validated), ``hang`` (block until signalled), ``cancel_pending`` (``cancel`` records its request
  but the run stays ``running``, as when the runner outlives cancel's wait), ``refresh_error``
  (an error code: ``show`` prints the stored run, exits 0 and writes ``review-run: not refreshed
  (<code>)`` on stderr), and may first ``sleep`` seconds. ``--version`` is a command like the
  others (``command="--version"``). A scenario or fault key not named here is a harness error
  (``world`` raises ValueError for it as well).
- ``print_env``: ``run`` and ``resume`` also print their environment on stderr (secret-looking
  values redacted); every ``run`` and ``resume`` call records it as ``extra["env_all"]`` anyway.
- ``max_hang_seconds``: how long a ``hang`` lasts when nothing signals the process (default 120).
- ``record_env``: extra environment names to record in ``calls.jsonl`` (never credentials).

Without a fault, ``run <pr> --no-wait`` creates a ``running`` run in phase ``session`` and prints
it (exit 0); without ``--no-wait`` the fake would block until the review ends, so it blocks (a
bounded hang): a test that finds it blocked passed the wrong flags. ``resume`` likewise.

``resume`` records the answer it was given (``extra["prompt"]``, and for ``--prompt-file -`` the
stdin it read). A scenario the fake cannot honor is a harness error: ``fake review-run: harness
error: ...`` on stderr and exit 99.

Named scenarios (``scenario(name)``, ``SCENARIOS``) cover each row of the run-outcomes table of
interface.md; see the table at the end of this module.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Iterable, Mapping
from types import ModuleType
from typing import Any

from tests.faketools import FAKEBIN, FakeTool, Toolbox

FAKE_SCRIPT = FAKEBIN / "fake_review_run.py"
VERSION = "0.23.0"  # the review-run release the schemas and the fake are pinned to


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fake_review_run_for_builders", FAKE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FAKE = _load()
SHA: str = _FAKE.SHA
PR: str = _FAKE.PR
T0: str = _FAKE.T0
EXIT_BY_REASON: dict[str, int] = _FAKE.EXIT_BY_REASON

# One definition of the run object: the fake's own builder (checked against the pinned goldens
# and schemas by tests/test_review_run_pinned.py).
run: Callable[..., dict[str, Any]] = _FAKE.build_run


def error(code: str, message: str | None = None, **fields: Any) -> dict[str, Any]:
    """An error spec for a fault: ``code``, ``message`` and the envelope's other keys."""
    return {"code": code, "message": message or f"{code} (fake)", **fields}


def fault(
    *,
    command: str | None = None,
    pr: str | None = None,
    run_id: str | None = None,
    nth: int | list[int] | None = None,
    **behavior: Any,
) -> dict[str, Any]:
    """A fault (``behavior``: ``error``, ``run``, ``raw``, ``hang``, ``sleep``) for the calls
    ``when`` names. A selector that is given must be meaningful: an empty one, or an ``nth``
    below 1 (calls count from 1), would never match or silently match everything, so it is a
    ValueError."""
    for name, value in (("command", command), ("pr", pr), ("run_id", run_id)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"fault {name} must be a non-empty string, not {value!r}")
    if nth is not None:
        numbers = nth if isinstance(nth, list) else [nth]
        if not numbers or not all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in numbers
        ):
            raise ValueError(f"fault nth counts calls from 1: {nth!r}")
    selectors = {"command": command, "pr": pr, "run": run_id, "nth": nth}
    return {"when": {k: v for k, v in selectors.items() if v is not None}, **behavior}


def draft(run_id: str = "rr-aaaaaaaa", pr: str = PR, head_sha: str = SHA) -> dict[str, Any]:
    """A stored ``review.json``: a pr-comment review draft whose ``meta.review_run`` validates
    against the pinned ``meta.json``. The envelope of the draft (pr-comment's schema) is owned by
    the fake pr-comment's pin; this builder keeps to the fields review-watch reads."""
    return {
        "schema_version": 1,
        "draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "pr": pr,
        "anchor": {
            "head_sha": head_sha,
            "base_ref": "main",
            "base_sha": "e" * 40,
            "merge_base_sha": None,
        },  # fmt: skip
        "event": "comment",
        "body": "A review.",
        "findings": [
            {
                "id": "f1",
                "path": "src/app.py",
                "line": 3,
                "side": "right",
                "severity": "minor",
                "title": "A finding",
                "body": "Consider this.",
            },
        ],  # fmt: skip
        "meta": {
            "review_run": {
                "version": 1,
                "run_id": run_id,
                "skill": "review-run:review-pr",
                "skill_version": None,
                "skill_checked": True,
                "mode": "headless",
                "session": {
                    "sandbox": "required",
                    "profile": "bundled",
                    "profile_sha256": "f" * 64,
                    "tools_checked": True,
                    "tools_unexpected": 0,
                },  # fmt: skip
                "verdict": "comment",
                "risk": "medium",
                "risk_reasons": ["touches the parser"],
                "summary": "One minor finding.",
                "severity_counts": {
                    "blocker": 0,
                    "major": 0,
                    "minor": 1,
                    "nit": 0,
                    "info": 0,
                    "unspecified": 0,
                },  # fmt: skip
                "coverage": {
                    "status": "full",
                    "reviewed": ["f0001"],
                    "skipped": [],
                    "ignored_ids": 0,
                },  # fmt: skip
                "pr": {
                    "draft": False,
                    "is_bot": False,
                    "is_fork": False,
                    "base_is_default": True,
                },  # fmt: skip
                "code_run": {
                    "status": "not_configured",
                    "reason": None,
                    "exit_code": None,
                    "signal": None,
                    "timed_out": False,
                    "truncated": False,
                    "bytes": None,
                    "duration_ms": None,
                    "sandbox": None,
                    "output_sha256": None,
                },  # fmt: skip
                "head_at_end": head_sha,
                "head_moved": False,
                "normalized": [],
                "previous_run": None,
            }
        },
    }


def world(
    runs: Iterable[Mapping[str, Any]] = (),
    *,
    faults: Iterable[Mapping[str, Any]] = (),
    drafts: Mapping[str, Any] | None = None,
    overlay: Mapping[str, Mapping[str, Any]] | None = None,
    version: str = VERSION,
    now: str | None = None,
    print_env: bool = False,
) -> dict[str, Any]:
    seeds = [dict(r) for r in runs]
    stored = dict(drafts or {})
    for r in seeds:
        if r["state"] == "done" and r["run_id"] not in stored:
            stored[r["run_id"]] = draft(r["run_id"], r["pr"], r["head_sha"])
    doc: dict[str, Any] = {
        "version": version,
        "runs": seeds,
        "faults": [dict(f) for f in faults],
        "drafts": stored,
        "overlay": {k: dict(v) for k, v in (overlay or {}).items()},
    }
    if now is not None:
        doc["now"] = now
    if print_env:
        doc["print_env"] = True
    _FAKE.validate_scenario(doc)  # unknown scenario or fault keys are a test bug, caught here
    return doc


def install(tools: Toolbox, scenario: Mapping[str, Any]) -> FakeTool:
    return tools.install("review-run", FAKE_SCRIPT, scenario)


# --- named scenarios: the rows of the run-outcomes table -----------------------------------

ITEM_LABELS = ("rw-item=it-1", "rw-round=1")


def _launch_fault(**behavior: Any) -> dict[str, Any]:
    return world(faults=[fault(command="run", **behavior)])


INSTALL_AGENT_SPAWN = _FAKE.INSTALL_FROM + "agent-spawn"


def _blocked(code: str) -> Callable[[], dict[str, Any]]:
    """The envelopes of preflight.py: the tool is a top-level field, not a detail."""

    def build() -> dict[str, Any]:
        fields: dict[str, Any] = {"reason": code}
        if code == "tool_missing":
            fields.update(tool="agent-spawn", details={"install": INSTALL_AGENT_SPAWN})
        elif code == "tool_too_old":
            fields.update(
                tool="agent-spawn",
                details={"found": "0.37.0", "minimum": "0.38.1", "install": INSTALL_AGENT_SPAWN},
            )
        elif code == "no_tmux":
            fields.update(tool="termctl", lower_code="failed")
        return _launch_fault(error=error("failed", **fields))

    return build


def _run_exists() -> dict[str, Any]:
    """The round's run exists (a launch whose result was lost): found by its labels."""
    return world([run(labels=ITEM_LABELS)])


def _held_escalated_run() -> dict[str, Any]:
    return world([run(state="escalated", reason="needs_input", labels=ITEM_LABELS)])


def _run_failed(reason: str, **failure: Any) -> Callable[[], dict[str, Any]]:
    def build() -> dict[str, Any]:
        return world([run(state="failed", reason=reason, labels=ITEM_LABELS, failure=failure)])

    return build


SCENARIOS: dict[str, Callable[[], dict[str, Any]]] = {
    # a launch that returns a run (exit 0, state running)
    "launch_ok": lambda: world(),
    # the round's run already exists, in each state review-watch finalizes
    "run_exists_running": _run_exists,
    "run_done": lambda: world([run(state="done", labels=ITEM_LABELS)]),
    "run_escalated_session": _held_escalated_run,
    "run_failed_retryable": _run_failed("stale_head"),
    "run_failed_rate_limited": _run_failed(
        "prefetch_failed",
        tool="forgectl",
        lower_code="rate_limited",
        retryable=True,
        retry_after_s=30,
    ),
    "run_failed_not_retryable": _run_failed("too_large"),
    "run_failed_canceled": _run_failed("canceled"),
    # pre-run hook: both exit-13 shapes (the envelope here, the run object above) and exit 11
    "pre_run_escalated": lambda: _launch_fault(
        error=error("escalated", hook="pre-run", decision_ids=["d1"])
    ),
    "pre_run_vetoed": lambda: _launch_fault(
        error=error("vetoed", hook="pre-run", decision_ids=["d1"])
    ),
    # launch blocked (stays queued, submit_failed)
    "blocked_tool_missing": _blocked("tool_missing"),
    "blocked_tool_too_old": _blocked("tool_too_old"),
    "blocked_no_tmux": _blocked("no_tmux"),
    "blocked_schema_newer": _blocked("schema_newer"),
    "blocked_state_unsafe": _blocked("state_unsafe"),
    "blocked_plugin_changed": _blocked("plugin_changed"),
    # exit 12: retryable and not
    "envelope_retryable": lambda: _launch_fault(
        error=error(
            "failed",
            reason="lower_failed",
            tool="forgectl",
            lower_code="rate_limited",
            details={"retryable": True, "retry_after": 30},
        )  # fmt: skip
    ),
    "envelope_not_retryable": lambda: _launch_fault(
        error=error("failed", reason="lower_failed", tool="agent-spawn", lower_code="failed")
    ),
    # exit 20, 2, 10
    "refused_not_open": lambda: _launch_fault(
        error=error("refused", reason="not_open", tool="forgectl")
    ),
    "usage": lambda: _launch_fault(error=error("usage", "invalid arguments")),
    "not_found": lambda: _launch_fault(
        error=error("not_found", tool="forgectl", lower_code="not_found")
    ),  # fmt: skip
    # launch lost: the process dies (143) or the inline call would run past its timeout
    "launch_killed": lambda: _launch_fault(raw={"exit": 143}),
    "launch_hangs": lambda: _launch_fault(hang=True),
    # a fake that prints its environment
    "prints_environment": lambda: world(print_env=True),
    # show could not refresh the run: it prints the stored row, exits 0 and says so on stderr
    "refresh_failed": lambda: world(
        [run(labels=ITEM_LABELS)], faults=[fault(command="show", refresh_error="failed")]
    ),
}


def scenario(name: str) -> dict[str, Any]:
    """The named scenario (a ``world``)."""
    try:
        return SCENARIOS[name]()
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {sorted(SCENARIOS)}") from None
