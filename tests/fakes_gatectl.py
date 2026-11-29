"""Scenario builders for the fake gatectl (tests/fakebin/fake_gatectl.py).

A scenario is one JSON document (``world(...)``):

- ``version``: what ``--version`` prints after ``gatectl ``.
- ``policies``: ``{name: spec}``; spec keys ``state`` (``off``, ``shadow``, ``enforced``,
  ``not_applicable``; default ``enforced``), ``decision`` (``allow``, ``deny``, ``escalate``;
  default ``allow``), ``reason``, ``warnings``, ``decision_id`` (a fixed id), ``scope``,
  ``fingerprint``, ``checks`` (the check entries printed), ``no_id`` (record the decision but
  print no id) and ``error`` (the decision cannot be recorded: in ``shadow`` the answer carries
  an ``error`` and no id and exits 0, in ``enforced`` the call exits 1 with the error envelope;
  nothing is recorded, and it is a harness error under ``off`` and ``not_applicable``). A policy
  that is not listed is a usage error (``details.kind: unknown_policy``, exit 2). An input that is
  not a strict JSON object, or is over 1 MiB, is answered ``escalate`` / ``input_invalid``.
- ``stats``: the records ``stats`` prints (filtered by ``--policy`` and ``--repo``).
- ``faults``: ordered; the first whose ``when`` (``command``, ``policy``, ``repo``, ``nth``, the
  call's number among the calls that match the rest) matches wins. A fault does one of ``error``
  (an error envelope and its exit), ``raw`` (an off-contract answer), ``hang`` (block until
  signalled) or ``exit`` (end at once, no output), after an optional ``sleep``. ``lands: true``
  records the decision first (a call whose answer was lost; nothing is recorded under ``off``,
  ``not_applicable`` or an unknown policy, as gatectl records nothing there).
- ``max_hang_seconds``: how long a ``hang`` lasts when nothing signals the process.

A scenario the fake cannot honor is a harness error: exit 99 and a line on stderr. So is a flag it
does not model (``check --dry-run``). The automatic drop to ``shadow`` after a ``disagree`` outcome
is not modeled (see ``tests/fakebin/fake_gatectl.py``).
Decisions are kept in the fake's own ``state.json``: ``outcome`` finds the ones ``check`` recorded.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tests.faketools import FAKEBIN, FakeTool, Toolbox

FAKE_SCRIPT = FAKEBIN / "fake_gatectl.py"
VERSION = "0.34.0"  # the gatectl release the schemas and the fake are pinned to


def policy(
    state: str = "enforced", decision: str | None = "allow", **fields: Any
) -> dict[str, Any]:
    return {"state": state, "decision": decision, **fields}


def fault(
    *,
    command: str | None = None,
    policy: str | None = None,
    repo: str | None = None,
    nth: int | list[int] | None = None,
    **behavior: Any,
) -> dict[str, Any]:
    for name, value in (("command", command), ("policy", policy), ("repo", repo)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"fault {name} must be a non-empty string, not {value!r}")
    if nth is not None:
        numbers = nth if isinstance(nth, list) else [nth]
        if not numbers or not all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in numbers
        ):
            raise ValueError(f"fault nth counts calls from 1: {nth!r}")
    selectors = {"command": command, "policy": policy, "repo": repo, "nth": nth}
    return {"when": {k: v for k, v in selectors.items() if v is not None}, **behavior}


def world(
    policies: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    stats: Iterable[Mapping[str, Any]] = (),
    faults: Iterable[Mapping[str, Any]] = (),
    version: str = VERSION,
) -> dict[str, Any]:
    return {
        "version": version,
        "policies": {k: dict(v) for k, v in (policies or {}).items()},
        "stats": [dict(r) for r in stats],
        "faults": [dict(f) for f in faults],
    }


def install(tools: Toolbox, scenario: Mapping[str, Any]) -> FakeTool:
    return tools.install("gatectl", FAKE_SCRIPT, scenario)


SCENARIOS: dict[str, dict[str, Any]] = {
    "enforced_allow": world({"review-post": policy(), "review-approve": policy()}),
    "shadow_allow": world({"review-post": policy("shadow"), "review-approve": policy("shadow")}),
    "enforced_deny": world({"review-post": policy(decision="deny")}),
    "enforced_escalate": world({"review-post": policy(decision="escalate")}),
    "off": world({"review-post": policy("off", None)}),
    "not_applicable": world({"review-post": policy("not_applicable")}),
    "warning": world({"review-post": policy(warnings=["definition_changed"])}),
}


def scenario(name: str) -> dict[str, Any]:
    try:
        return SCENARIOS[name]
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {sorted(SCENARIOS)}") from None
