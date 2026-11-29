"""Scenario builders for the fake jobsctl (tests/fakebin/fake_jobsctl.py).

A scenario is one JSON document (``world(...)``):

- ``version``: what ``--version`` prints after ``jobsctl `` (default: the pinned release).
- ``now``: the fixed clock; each job the fake creates is one second later than the last.
- ``jobs``: seed job objects (``job(...)``); ``show`` and ``cancel`` read them next to the jobs
  ``add`` created (the fake remembers those in its state dir). The fake never runs a job: a job
  changes status only through a command (``cancel``, ``resolve``) or the overlay.
- ``overlay``: ``{job id or unique key: fields}`` merged over a job when it is read: how a test
  makes a job it added start, finish, fail or hold between calls (``FakeTool.set_scenario``).
  Build the fields with ``job_fields(status=..., ...)``.
- ``outputs``: ``{job id: output object}`` for ``show``; a job without an entry shows ``null``.
- ``queues``: ``{name: {"cap": n | null}}`` configured queues; ``default_cap`` (default unbounded)
  is the cap of every other queue; ``global_cap``. ``capacity`` computes ``free`` and
  ``effective_free`` from these and the jobs, as jobsctl's Capacity rules say.
- ``env_defined``: names ``--pass-env`` finds in the env file. Without an env file configured
  (the default here: an empty list) every ``--pass-env`` name raises the ``pass_env_undefined``
  warning, as in jobsctl. ``env_file`` is ``none`` (no env file; the default when ``env_defined``
  is empty), ``available`` (the default otherwise) or ``unavailable`` (a configured file that
  cannot be read: nothing is defined, and a queued job with ``pass_env`` is ``blocked_by``
  ``env_file_unavailable``); the warning's message says which.
- ``rank`` and ``blocked_by`` of a queued job are computed (never taken from a seed): rank by
  pinned, priority, position (``add --top`` goes first) and id; ``blocked_by`` is the first of
  ``not_before``, ``env_file_unavailable``, a queue ``cap`` of 0 (``queue_paused``) and a
  ``global_cap`` of 0 (``global_paused``).
- ``faults``: ordered; the first whose ``when`` (``command``, ``job`` (the resolved job id),
  ``unique_key``, ``queue``, ``nth``, the call's number among calls that match the rest) matches
  wins. A fault does one of: ``error`` (an error envelope: ``{code, message, reason, candidates,
  details}``, with the exit its code maps to), ``raw`` (an off-contract answer, never
  validated), ``hang`` (block until signalled), and may first ``sleep`` seconds. A scenario or
  fault key not named here is a harness error (``world`` raises ValueError for it as well).
- ``max_hang_seconds``: how long a ``hang`` lasts when nothing signals the process (default 120).
- ``record_env``: extra environment names to record in ``calls.jsonl`` (never credentials).

``add`` records the job argv (``extra["job_argv"]``); ``resolve --note-file -`` records the stdin
it read. A scenario the fake cannot honor is a harness error: ``fake jobsctl: harness error: ...``
on stderr and exit 99.

Named scenarios (``scenario(name)``, ``SCENARIOS``) cover each jobsctl observation of the
run-outcomes table of interface.md; see the table at the end of this module.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Iterable, Mapping
from types import ModuleType
from typing import Any

from tests.faketools import FAKEBIN, FakeTool, Toolbox

FAKE_SCRIPT = FAKEBIN / "fake_jobsctl.py"
VERSION = "0.36.2"  # the jobsctl release the schemas and the fake are pinned to


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fake_jobsctl_for_builders", FAKE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FAKE = _load()
ERROR_EXIT: dict[str, int] = _FAKE.ERROR_EXIT
UNIQUE_KEY = "review:rd-1:1"
LABELS = ("owner=review-watch", "rw-item=it-1", "rw-round=1", "pr=github.com/acme/widgets#7")
ARGV = ("/usr/bin/review-run", "run", "github.com/acme/widgets#7", "--json")

# One definition of the job object: the fake's own builder (checked against the pinned goldens
# and schemas by tests/test_jobsctl_pinned.py).
job: Callable[..., dict[str, Any]] = _FAKE.build_job


def job_fields(**kwargs: Any) -> dict[str, Any]:
    """Fields for an overlay: what ``job(status=..., ...)`` sets on the job, without its identity
    (id, queue, argv, labels, unique key, creation time)."""
    built = job(**kwargs)
    keep = {
        "id", "queue", "argv", "cwd", "env", "pass_env", "labels", "unique_key", "priority",
        "created_at", "enqueued_at", "actor", "decision_ids", "overrides", "pinned",
    }  # fmt: skip
    return {k: v for k, v in built.items() if k not in keep}


def error(code: str, message: str | None = None, **fields: Any) -> dict[str, Any]:
    """An error spec for a fault: ``code``, ``message`` and the envelope's other keys."""
    return {"code": code, "message": message or f"{code} (fake)", **fields}


def fault(
    *,
    command: str | None = None,
    job: str | None = None,
    unique_key: str | None = None,
    queue: str | None = None,
    nth: int | list[int] | None = None,
    **behavior: Any,
) -> dict[str, Any]:
    """A fault (``behavior``: ``error``, ``raw``, ``hang``, ``sleep``) for the calls ``when``
    names. A selector that is given must be meaningful (see ``fakes_forgectl.fault``)."""
    for name, value in (("command", command), ("job", job), ("unique_key", unique_key),
                        ("queue", queue)):  # fmt: skip
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"fault {name} must be a non-empty string, not {value!r}")
    if nth is not None:
        numbers = nth if isinstance(nth, list) else [nth]
        if not numbers or not all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in numbers
        ):
            raise ValueError(f"fault nth counts calls from 1: {nth!r}")
    selectors = {"command": command, "job": job, "unique_key": unique_key, "queue": queue,
                 "nth": nth}  # fmt: skip
    return {"when": {k: v for k, v in selectors.items() if v is not None}, **behavior}


def world(
    jobs: Iterable[Mapping[str, Any]] = (),
    *,
    faults: Iterable[Mapping[str, Any]] = (),
    overlay: Mapping[str, Mapping[str, Any]] | None = None,
    outputs: Mapping[str, Any] | None = None,
    queues: Mapping[str, Mapping[str, Any]] | None = None,
    default_cap: int | None = None,
    global_cap: int | None = None,
    env_defined: Iterable[str] = (),
    env_file: str | None = None,
    version: str = VERSION,
    now: str | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "version": version,
        "jobs": [dict(j) for j in jobs],
        "faults": [dict(f) for f in faults],
        "overlay": {k: dict(v) for k, v in (overlay or {}).items()},
        "outputs": dict(outputs or {}),
        "queues": {
            k: dict(v)
            for k, v in (queues if queues is not None else {"reviews": {"cap": 2}}).items()
        },
        "default_cap": default_cap,
        "global_cap": global_cap,
        "env_defined": list(env_defined),
    }
    if now is not None:
        doc["now"] = now
    if env_file is not None:
        doc["env_file"] = env_file
    _FAKE.validate_scenario(doc)  # unknown scenario or fault keys are a test bug, caught here
    return doc


def install(tools: Toolbox, scenario: Mapping[str, Any]) -> FakeTool:
    return tools.install("jobsctl", FAKE_SCRIPT, scenario)


# --- named scenarios: the jobsctl observations of the run-outcomes table -------------------

JOB = "jb-aaaaaa22"


def _one(**kwargs: Any) -> Callable[[], dict[str, Any]]:
    def build() -> dict[str, Any]:
        return world([job(JOB, labels=LABELS, unique_key=UNIQUE_KEY, argv=ARGV,
                          pass_env=["GH_TOKEN"], **kwargs)])  # fmt: skip

    return build


SCENARIOS: dict[str, Callable[[], dict[str, Any]]] = {
    # nothing there yet: the queue is created by the first add
    "empty": lambda: world(queues={}),
    "queue_known": lambda: world(),
    # one job in each status review-watch reads
    "job_queued": _one(status="queued"),
    "job_starting": _one(status="starting"),
    "job_running": _one(status="running"),
    "job_done": _one(status="done"),
    # held: the job's own command exited 13 (a pre-run hook escalation), or a pre-start hook
    # escalated, or a human held it
    "held_exit_13": _one(status="held", hold_reason="exit_13"),
    "held_escalated": _one(status="held", hold_reason="escalated"),
    "held_manual": _one(status="held", hold_reason="manual"),
    # ended without a run: each exit the table names, and the ways a job is lost
    "failed_exit_11": _one(status="failed", exit_code=11),
    "failed_exit_12": _one(status="failed", exit_code=12),
    "failed_exit_2": _one(status="failed", exit_code=2),
    "failed_signaled": _one(status="failed", reason="signaled", signal=9),
    "failed_timeout": _one(status="failed", reason="timeout", exit_code=143),
    "failed_lost": _one(status="failed", reason="lost"),
    "failed_spawn_failed": _one(status="failed", reason="spawn_failed"),
    "failed_missing_env": _one(status="failed", reason="missing_env"),
    "canceled": _one(status="canceled"),
    "canceled_forced": _one(status="canceled", reason="forced"),
    "canceled_vetoed": _one(status="canceled", reason="vetoed"),
    # the job is gone (pruned): show exits 10
    "job_gone": lambda: world(),
    # add on a unique key a live job already holds
    "key_held_by_a_held_job": _one(status="held", hold_reason="exit_13"),
    # capacity
    "capacity_unbounded": lambda: world(queues={"reviews": {"cap": None}}),
    "capacity_full": lambda: world(
        [job("jb-aaaaaa23", status="running"), job("jb-aaaaaa24", status="running")],
        queues={"reviews": {"cap": 2}},
    ),
    "capacity_global_tighter": lambda: world(
        [job("jb-aaaaaa23", status="running")], queues={"reviews": {"cap": 5}}, global_cap=2
    ),
    "capacity_paused": lambda: world(queues={"reviews": {"cap": 0}}),
    # jobsctl itself is unhappy
    "busy": lambda: world(faults=[fault(error=error("busy"))]),
    "internal": lambda: world(faults=[fault(error=error("internal"))]),
}


def scenario(name: str) -> dict[str, Any]:
    """The named scenario (a ``world``)."""
    try:
        return SCENARIOS[name]()
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {sorted(SCENARIOS)}") from None
