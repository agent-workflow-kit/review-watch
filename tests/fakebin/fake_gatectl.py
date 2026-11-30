"""Fake gatectl: the three commands review-watch runs, faithful to gatectl's contract.

Pinned to gatectl v0.34.0 (see ``tests/schemas/gatectl/README.md``). Run by the shim that
``tests/faketools.py`` generates: ``python -I fake_gatectl.py <state_dir> <argv...>``. Stdlib only;
never reads anything outside ``<state_dir>``.

Modeled: ``--version``, ``check`` (``--input -`` on stdin, ``--timeout`` in whole seconds,
``--repo``, ``--actor``, ``--json``), ``outcome`` and ``stats``. Any other command exits 99 (a
test bug, never a gatectl exit code), as does any harness error (a bad scenario, a bug in the fake):
``fake gatectl: harness error: ...`` on stderr. The scenario format is documented in
``tests/fakes_gatectl.py``.

``check`` answers per policy: the state (``off``, ``shadow``, ``enforced``, ``not_applicable``),
the would-be decision and reason, warnings, and an optional fixed ``decision_id``. A recorded
decision gets a fresh ``gd-<12 base32>`` id and is kept in ``state.json`` with its outcomes, so a
later ``outcome`` finds it (an unknown id exits 10). Exits follow gatectl: 0 for an allow, for
every shadow answer, for ``off`` and for ``not_applicable``; 11 for an enforced deny; 13 for an
enforced escalate. The result is printed on stdout whatever ``--json`` says.

An input that is not a strict JSON object, or is over 1 MiB, is unusable: the decision is
``escalate`` with reason ``input_invalid`` (exit 13 enforced, 0 shadow), recorded like any decision
with the hash of the raw bytes read; ``off`` still answers ``off`` and records nothing.
``--timeout`` takes gatectl's grammar (a plain decimal number above 0 and at most 86400, exit 2
otherwise).
``input_sha256`` is the hash of the canonical serialization of the parsed input (sorted keys,
compact separators, ``ensure_ascii=False``). ``error: true`` on a policy is a recording failure:
in ``shadow`` exit 0 with an ``error`` and no id, in ``enforced`` exit 1 with the error envelope;
nothing is recorded either way. Nothing is recorded under ``off``, ``not_applicable`` or an unknown
policy, even with a fault that ``lands``. ``--dry-run`` is not modeled (exit 99).

Not modeled: the automatic drop to ``shadow`` after a ``disagree`` outcome on an enforced ``allow``
(gatectl's Outcomes, "Automatic drop to shadow"). An ``outcome`` here never changes a policy's
state, so a test cannot see the drop; a caller that must handle it needs its own scenario change
(``FakeTool.set_scenario``) between calls.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from typing import Any, NoReturn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakecommon  # noqa: E402

PROG = "gatectl"
DEFAULT_VERSION = "0.34.0"
NOT_MODELED = 99
MAX_INPUT = 1 << 20
FINGERPRINT = "sha256:" + "b9a50a638686288206d70f8a087450b5e930526a93ab09a182468a21c57b7f6" + "3"
BASE32 = "abcdefghijklmnopqrstuvwxyz234567"

# Copied from gatectl's cli/error.json description at v0.34.0; the fidelity test checks the keys
# against the pinned defs.json error_code enum.
EXIT_BY_CODE: dict[str, int] = {
    "usage": 2, "config_invalid": 2, "not_found": 10, "failed": 12, "refused": 20,
    "ambiguous": 21, "internal": 1,
}  # fmt: skip
STATES = ("off", "shadow", "enforced", "not_applicable")
DECISIONS = ("allow", "deny", "escalate")
WARNINGS = (
    "repo_invalid", "repo_mismatch", "definition_changed", "config_problem", "output_truncated"
)  # fmt: skip
REASONS = (
    "all_passed", "check_denied", "check_escalated", "input_invalid", "timeout",
    "budget_exhausted", "busy", "tool_missing", "agent_unreported", "artifact_invalid",
    "low_confidence", "sandbox_unavailable", "check_error",
)  # fmt: skip
SIGNAL = re.compile(r"[a-z][a-z0-9_-]{0,31}")  # gatectl's signal grammar: a free label
TIMEOUT = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
MAX_TIMEOUT = 86400
MAX_SLEEP = 30.0


class Fail(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code, self.message, self.reason, self.details = code, message, reason, details


def harness(message: str) -> NoReturn:
    raise ValueError(message)


def emit(doc: Any) -> None:
    fakecommon.write_text(sys.stdout, json.dumps(doc, separators=(",", ":")) + "\n")


def report(err: Fail) -> int:
    emit(
        {
            "error": {
                "code": err.code,
                "message": err.message,
                "reason": err.reason,
                "details": err.details,
            }
        }
    )
    fakecommon.write_text(sys.stderr, f"gatectl: {err.code}\n")
    return EXIT_BY_CODE[err.code]


# --- argv ------------------------------------------------------------------------------------

VALUE_FLAGS = {
    "check": ("--input", "--timeout", "--repo", "--actor", "--decision-id"),
    "outcome": ("--signal", "--actor", "--reason-file", "--decision-id"),
    "stats": ("--policy", "--repo", "--since", "--actor"),
}
BOOL_FLAGS = ("--json", "--quiet", "--verbose", "--no-cache", "--dry-run")
SIGNAL_DEFAULT = {"human": "human", "auto": "auto"}


def parse(argv: list[str]) -> tuple[str, list[str], dict[str, str], set[str]]:
    if not argv:
        raise Fail("usage", "a command is required")
    command, rest = argv[0], argv[1:]
    values: dict[str, str] = {}
    flags: set[str] = set()
    positional: list[str] = []
    allowed = VALUE_FLAGS.get(command, ())
    i = 0
    while i < len(rest):
        token = rest[i]
        if token in BOOL_FLAGS:
            flags.add(token)
        elif token in allowed:
            if i + 1 >= len(rest):
                raise Fail("usage", f"{token} needs a value")
            values[token] = rest[i + 1]
            i += 1
        elif token.startswith("--"):
            raise Fail("usage", f"unknown option {token[:40]}")
        else:
            positional.append(token)
        i += 1
    return command, positional, values, flags


def timeout_seconds(text: str) -> int | float:
    """gatectl's ``--timeout``: an unsigned ASCII decimal number (``5``, ``.5``, ``5.``, ``1e2``)
    above 0 and at most 86400; anything else exits 2 (also without ``--dry-run``)."""
    if TIMEOUT.fullmatch(text) is None:
        raise Fail("usage", "--timeout takes a plain number of seconds")
    try:
        value = float(text)
    except (ValueError, OverflowError):
        raise Fail("usage", "--timeout is out of range") from None
    if not (0 < value <= MAX_TIMEOUT):
        raise Fail("usage", "--timeout is out of range")
    return int(value) if value == int(value) else value


# --- scenario --------------------------------------------------------------------------------


def validate_scenario(scenario: dict[str, Any]) -> None:
    def number(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e9

    policies = scenario.get("policies", {})
    if not isinstance(policies, dict):
        harness("scenario policies must be an object")
    for name, spec in policies.items():
        if not isinstance(spec, dict):
            harness(f"policy {name!r} must be an object")
        if unknown := set(spec) - {
            "state",
            "decision",
            "reason",
            "warnings",
            "decision_id",
            "scope",
            "error",
            "no_id",
            "fingerprint",
            "checks",
        }:
            harness(f"policy {name!r}: unknown keys {sorted(unknown)}")
        if spec.get("state", "enforced") not in STATES:
            harness(f"policy {name!r}: bad state")
        if spec.get("decision", "allow") not in (*DECISIONS, None):
            harness(f"policy {name!r}: bad decision")
        if spec.get("reason") is not None and spec["reason"] not in REASONS:
            harness(f"policy {name!r}: bad reason")
        if not set(spec.get("warnings", [])) <= set(WARNINGS):
            harness(f"policy {name!r}: bad warnings")
        if spec.get("error") and spec.get("state", "enforced") not in ("shadow", "enforced"):
            harness(f"policy {name!r}: error needs shadow or enforced (nothing is recorded else)")
        if "fingerprint" in spec and not re.fullmatch(
            r"sha256:[0-9a-f]{64}", str(spec["fingerprint"])
        ):
            harness(f"policy {name!r}: bad fingerprint")
        checks = spec.get("checks", [])
        if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
            harness(f"policy {name!r}: checks must be a list of objects")
    faults = scenario.get("faults", [])
    if not isinstance(faults, list):
        harness("scenario faults must be a list")
    for n, fault in enumerate(faults):
        if not isinstance(fault, dict) or not isinstance(fault.get("when", {}), dict):
            harness(f"fault {n} must be an object with an object `when`")
        if unknown := set(fault) - {"when", "error", "raw", "hang", "sleep", "lands", "exit"}:
            harness(f"fault {n}: unknown keys {sorted(unknown)}")
        if unknown := set(fault.get("when", {})) - {"command", "policy", "repo", "nth"}:
            harness(f"fault {n}: unknown `when` keys {sorted(unknown)}")
        nth = fault.get("when", {}).get("nth")
        if nth is not None and not (
            (isinstance(nth, int) and not isinstance(nth, bool) and nth >= 1)
            or (isinstance(nth, list) and nth and all(isinstance(x, int) and x >= 1 for x in nth))
        ):
            harness(f"fault {n}: nth counts calls from 1")
        if "sleep" in fault and not (number(fault["sleep"]) and fault["sleep"] <= MAX_SLEEP):
            harness(f"fault {n}: sleep must be 0 to {MAX_SLEEP:.0f} seconds")
        if "lands" in fault and not isinstance(fault["lands"], bool):
            harness(f"fault {n}: lands must be a boolean")
        if "error" in fault:
            spec = fault["error"]
            if not isinstance(spec, dict) or spec.get("code") not in EXIT_BY_CODE:
                harness(f"fault {n}: error needs a known code")
        if "raw" in fault and not isinstance(fault["raw"], dict):
            harness(f"fault {n}: raw must be an object")
        modes = [k for k in ("error", "raw", "hang") if k in fault]
        if len(modes) > 1:
            harness(f"fault {n}: one of error, raw, hang")
    for key in ("max_hang_seconds",):
        if key in scenario and not number(scenario[key]):
            harness(f"scenario {key} must be a number")


# --- state -----------------------------------------------------------------------------------


def new_decision_id(state: dict[str, Any]) -> str:
    n = int(state.get("counter", 0)) + 1
    state["counter"] = n
    digits = ""
    for _ in range(12):
        digits = BASE32[n & 31] + digits
        n >>= 5
    return "gd-" + digits


def effective(outcomes: list[dict[str, Any]]) -> str:
    result = "pending"
    for rec in outcomes:
        if rec["outcome"] == "disagree":
            result = "disagree"
        elif rec["outcome"] == "agree" and rec["actor"].startswith("human:"):
            result = "agree"
    return result


# --- commands --------------------------------------------------------------------------------


def apply_fault(run: fakecommon.FakeRun, fault: dict[str, Any], land: Any = None) -> int | None:
    if "sleep" in fault:
        time.sleep(min(float(fault["sleep"]), MAX_SLEEP))
    if fault.get("lands") and land is not None:
        land()
    if fault.get("hang"):
        run.hang()
    if "exit" in fault:
        os._exit(int(fault["exit"]))
    if "raw" in fault:
        return fakecommon.run_raw(fault["raw"])
    if "error" in fault:
        spec = fault["error"]
        raise Fail(spec["code"], spec.get("message", "fault"), spec.get("reason"))
    return None


def strict_object(raw: bytes) -> dict[str, Any] | None:
    """The input as a strict JSON object (UTF-8, no duplicate key, no ``NaN``), else None: an
    unusable input (also one over the size cap)."""
    if len(raw) > MAX_INPUT:
        return None

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        if len({k for k, _ in items}) != len(items):
            raise ValueError("duplicate key")
        return dict(items)

    def refuse(token: str) -> NoReturn:
        raise ValueError(token)

    try:
        parsed = json.loads(
            raw.decode("utf-8", "strict"), object_pairs_hook=pairs, parse_constant=refuse
        )
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def input_sha256(parsed: dict[str, Any] | None, raw: bytes) -> str:
    """The canonical serialization of the parsed input; the raw bytes read when none parsed."""
    if parsed is None:
        return hashlib.sha256(raw).hexdigest()
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cmd_check(
    run: fakecommon.FakeRun, positional: list[str], values: dict[str, str], flags: set[str]
) -> int:
    if len(positional) != 1:
        raise Fail("usage", "check takes exactly one policy")
    policy = positional[0]
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", policy) is None:
        raise Fail("usage", "invalid policy name")
    if values.get("--input") != "-":
        harness("the fake models only --input -")
    timeout = timeout_seconds(values["--timeout"]) if "--timeout" in values else None
    if "--dry-run" in flags:
        harness("the fake does not model --dry-run (it records nothing and prints a plan)")
    repo = values.get("--repo")
    raw = run.read_stdin(MAX_INPUT + 1)
    run.record(command="check", policy=policy, repo=repo, timeout=timeout)
    spec = run.scenario.get("policies", {}).get(policy)
    parsed = strict_object(raw)
    decision_of = (spec or {}).get("decision", "allow")

    def land() -> None:
        # a call whose answer was lost: the decision is recorded, but only where gatectl records
        if spec is None or spec.get("state", "enforced") in ("off", "not_applicable"):
            return
        with run.state() as state:
            record_decision(
                state, policy, repo, spec, raw,
                decision_of if parsed is not None else "escalate",
            )  # fmt: skip

    fault = run.matching_fault(command="check", policy=policy, repo=repo)
    if fault is not None and (code := apply_fault(run, fault, land)) is not None:
        return code
    if spec is None:
        raise Fail("usage", f"unknown policy {policy}", details={"kind": "unknown_policy"})
    scope = spec.get("scope", repo if repo else "*")
    shadow_state = spec.get("state", "enforced")
    decision = spec.get("decision", "allow")
    reason = spec.get("reason") or {
        "allow": "all_passed", "deny": "check_denied", "escalate": "check_escalated",
    }.get(decision or "", None)  # fmt: skip
    doc: dict[str, Any] = {
        "schema_version": 1, "policy": policy, "scope": scope, "state": shadow_state,
        "shadow": shadow_state == "shadow", "enforced": shadow_state == "enforced",
        "decision": decision, "reason": reason,
        "fingerprint": spec.get("fingerprint", FINGERPRINT), "checks": list(spec.get("checks", [])),
        "warnings": list(spec.get("warnings", [])), "error": None,
    }  # fmt: skip
    if shadow_state == "off":
        doc.update(decision=None, reason=None, state="off", checks=[])
    elif shadow_state == "not_applicable":
        if parsed is None:
            # gatectl treats an unusable input as applicable (fail closed); not modeled
            harness("a not_applicable policy needs a usable JSON object input")
        doc.update(state="enforced", shadow=False, enforced=False, decision="allow",
                   reason="not_applicable", checks=[])  # fmt: skip
    else:
        if parsed is None:  # an unusable input: no check runs, a human is needed
            doc.update(decision="escalate", reason="input_invalid", checks=[])
        if spec.get("error"):  # the decision could not be recorded; nothing was
            if shadow_state == "enforced":
                raise Fail("internal", "could not record the decision")
            doc["error"] = {"code": "internal", "message": "could not record the decision",
                            "reason": None, "details": None}  # fmt: skip
            fakecommon.write_text(sys.stderr, f"gatectl: warning shadow_failure {policy}@{scope}\n")
        else:
            with run.state() as state:
                decision_id = spec.get("decision_id") or new_decision_id(state)
                record_decision(state, policy, repo, spec, raw, doc["decision"], decision_id)
            if not spec.get("no_id"):
                doc = {"schema_version": 1, "decision_id": decision_id, **{
                    k: v for k, v in doc.items() if k != "schema_version"
                }, "input_sha256": input_sha256(parsed, raw)}  # fmt: skip
    emit(doc)
    if doc["state"] == "enforced" and doc["enforced"]:
        return {"allow": 0, "deny": 11, "escalate": 13}[doc["decision"]]
    return 0


def record_decision(
    state: dict[str, Any], policy: str, repo: str | None, spec: dict[str, Any], raw: bytes,
    decision: str | None, decision_id: str | None = None,
) -> None:  # fmt: skip
    ident = decision_id or new_decision_id(state)
    state.setdefault("decisions", {})[ident] = {
        "policy": policy, "repo": repo, "decision": decision,
        "state": spec.get("state", "enforced"), "input": raw.decode("utf-8", "replace")[:4096],
        "outcomes": [],
    }  # fmt: skip


def cmd_outcome(run: fakecommon.FakeRun, positional: list[str], values: dict[str, str]) -> int:
    if len(positional) != 2:
        raise Fail("usage", "outcome takes a decision id and agree or disagree")
    ident, outcome = positional
    run.record(command="outcome", decision_id=ident, outcome=outcome)
    if outcome not in ("agree", "disagree"):
        raise Fail("usage", "outcome must be agree or disagree")
    if re.fullmatch(r"gd-[a-z2-7]{12}", ident) is None:
        raise Fail("usage", "invalid decision id")
    actor = values.get("--actor", "auto:unknown")
    if re.fullmatch(r"(?:human|auto):[A-Za-z0-9._@-]{1,64}", actor) is None:
        raise Fail("usage", "invalid --actor value")
    signal = values.get("--signal")
    if signal is None:
        signal = "human" if actor.startswith("human:") else "auto"
    if SIGNAL.fullmatch(signal) is None:
        raise Fail("usage", "invalid --signal value")
    fault = run.matching_fault(command="outcome")
    if fault is not None and (code := apply_fault(run, fault)) is not None:
        return code
    with run.state() as state:
        decision = state.get("decisions", {}).get(ident)
        if decision is None:
            raise Fail("not_found", "unknown or pruned id; see audit.jsonl")
        before = effective(decision["outcomes"])
        decision["outcomes"].append({"outcome": outcome, "actor": actor, "signal": signal})
        after = effective(decision["outcomes"])
    miss = None
    if after == "disagree" and before != "disagree":
        miss = "unsafe" if decision["decision"] == "allow" else "over_strict"
    emit({
        "decision_id": ident, "outcome": outcome, "signal": signal, "actor": actor,
        "changed": after != before, "effective_outcome": after, "miss": miss, "state_change": None,
    })  # fmt: skip
    return 0


def cmd_stats(run: fakecommon.FakeRun, values: dict[str, str]) -> int:
    run.record(command="stats", policy=values.get("--policy"), repo=values.get("--repo"))
    fault = run.matching_fault(command="stats")
    if fault is not None and (code := apply_fault(run, fault)) is not None:
        return code
    records = [
        r for r in run.scenario.get("stats", [])
        if values.get("--policy") in (None, r.get("policy"))
        and values.get("--repo") in (None, r.get("repo"))
    ]  # fmt: skip
    emit({"since": None, "records": records})
    return 0


def run_main(argv: list[str]) -> int:
    state_dir, rest = argv[0], argv[1:]
    run = fakecommon.FakeRun(PROG, state_dir, rest)
    validate_scenario(run.scenario)
    if rest == ["--version"]:
        run.record(command="--version")
        fakecommon.write_text(
            sys.stdout, f"{PROG} {run.scenario.get('version', DEFAULT_VERSION)}\n"
        )
        return 0
    try:
        command, positional, values, flags = parse(rest)
        if command not in VALUE_FLAGS:
            run.record(command=command)
            fakecommon.write_text(sys.stderr, f"fake gatectl: harness error: command {command}\n")
            return NOT_MODELED
        if command == "check":
            return cmd_check(run, positional, values, flags)
        if command == "outcome":
            return cmd_outcome(run, positional, values)
        return cmd_stats(run, values)
    except Fail as err:
        if run.seq == 0:
            run.record(command=rest[0] if rest else None)
        return report(err)


def main(argv: list[str]) -> int:
    try:
        return run_main(argv)
    except Exception as exc:  # noqa: BLE001 - a failure of the fake itself is never a gatectl exit
        fakecommon.write_text(
            sys.stderr, f"fake gatectl: harness error: {type(exc).__name__}: {exc}\n"
        )
        return NOT_MODELED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
