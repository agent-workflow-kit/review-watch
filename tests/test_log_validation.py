"""The writers validate against the schemas at runtime (issue #9, review round 1, R3).

The code carries its own copy of every enum, pattern and range (jsonschema is a dev dependency
only). These tests derive the expectation from ``schemas/*.json`` so a drift in either side fails.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_watch import audit as au
from review_watch import log as lg
from tests.schema_helpers import errors, load_schema
from tests.test_audit import ACTOR, H64, PR, ROUND, SHA
from tests.test_log import EXAMPLES

DEFS = load_schema("defs")


def _resolve(ref: str) -> Any:
    assert ref.startswith(("defs.json#/", "#/")), ref
    _, pointer = ref.split("#", 1)
    node: Any = DEFS
    for part in pointer.lstrip("/").split("/"):
        node = node[part]
    return node


def norm(node: dict[str, Any]) -> dict[str, Any]:
    """A schema node as the normalized shape ``Spec.schema()`` returns."""
    if "$ref" in node:
        merged = {
            **norm(_resolve(node["$ref"])),
            **norm({k: v for k, v in node.items() if k != "$ref"}),
        }
        return merged
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in ("description", "x-untrusted"):
            continue
        if key == "oneOf":
            branches = [b for b in value if b != {"type": "null"}]
            assert len(branches) == 1 and len(value) == 2, node
            out.update(norm(branches[0]))
            out["nullable"] = True
        elif key == "type" and isinstance(value, list):
            rest = [t for t in value if t != "null"]
            if len(rest) != len(value):
                out["nullable"] = True
            out["type"] = rest[0] if len(rest) == 1 else sorted(rest)
        elif key == "items":
            out[key] = norm(value)
        elif key == "properties":
            out[key] = {k: norm(v) for k, v in value.items()}
        elif key == "required":
            out[key] = sorted(value)
        else:
            out[key] = value
    return out


def canon(node: Any) -> Any:
    """``node`` with every ``enum`` list sorted (the order of an enum carries no meaning)."""
    if isinstance(node, dict):
        return {
            k: (sorted(v, key=repr) if k == "enum" else canon(v))  # type: ignore[arg-type]
            for k, v in node.items()
        }
    return node


def same(spec: lg.Spec, node: dict[str, Any], label: str = "") -> None:
    assert canon(spec.schema()) == canon(norm(node)), label


# --- parity ----------------------------------------------------------------------------------


def test_event_field_specs_equal_the_schema() -> None:
    for member in load_schema("log")["oneOf"]:
        event = member["properties"]["event"]["const"]
        for name, node in member["properties"].items():
            if name in ("ts", "level", "event"):
                continue
            same(lg.EVENT_SPECS[event][name], node, f"{event}.{name}")
        assert set(lg.EVENT_SPECS[event]) == set(member["properties"]) - {"ts", "level", "event"}


def test_audit_field_specs_equal_the_schema() -> None:
    props = load_schema("audit")["properties"]
    for name, node in props["inputs"]["properties"].items():
        same(au.INPUT_SPECS[name], node, f"inputs.{name}")
    for name, node in props["result"]["oneOf"][0]["properties"].items():
        same(au.RESULT_SPECS[name], node, f"result.{name}")
    same(au.ATTEMPT_ID_SPEC, props["attempt_id"])
    same(au.ACTOR_SPEC, props["actor"])
    same(au.ACTION_SPEC, props["action"])
    same(lg.PR_SPEC, props["target"])
    decision = props["decision_id"]["oneOf"]
    same(au.DECISION_ID_SPEC, decision[0])
    same(au.DECISION_IDS_SPEC, decision[1])


def test_level_and_ts_specs_equal_the_schema() -> None:
    first = load_schema("log")["oneOf"][0]["properties"]
    same(lg.TS_SPEC, first["ts"])
    assert list(lg.LEVELS) == first["level"]["enum"]


# --- golden records ----------------------------------------------------------------------------


def _golden_log() -> dict[str, dict[str, Any]]:
    full = {event: dict(fields) for event, fields in EXAMPLES.items()}
    full["poll_cycle"].update(
        {
            "skipped": 0,
            "out_of_scope": 0,
            "finalized": 0,
            "stale": 0,
            "closed": 0,
            "started": 0,
            "queued": 0,
            "deadline_hit": False,
            "errors": 0,
            "forgectl_version": "1.2.3",
            "hosts": [
                {
                    "host": "github.com",
                    "listed": 3,
                    "complete": None,
                    "snapshots": 1,
                    "snapshots_deferred": 0,
                    "error": None,
                }
            ],
        }
    )
    full["gate_call"].update(
        {"decision_id": "d-1", "decision": "allow", "enforced": True, "error": None}
    )
    full["hook_result"].update(
        {"duration_ms": 4, "async": False, "vetoed": False, "decision_ids": ["d-1"]}
    )
    full["gate_outcome"].update({"changed": None, "error": "gate_error"})
    full["warning"].update({"key": "a.b:c-d", "pr": PR})
    return full


@pytest.mark.parametrize("event", sorted(EXAMPLES))
def test_golden_log_record_per_event(tmp_path: Path, event: str) -> None:
    writer = lg.LogWriter(tmp_path / "s")
    for fields in (EXAMPLES[event], _golden_log()[event]):
        record = writer.write(event, "warn", **fields)
        assert errors(json.loads(json.dumps(record)), "log") == []


def test_golden_log_covers_nullable_variants(tmp_path: Path) -> None:
    writer = lg.LogWriter(tmp_path / "s")
    writer.write("item_state", "info", **{**EXAMPLES["item_state"], "from": None})
    writer.write("round_state", "info", **{**EXAMPLES["round_state"], "from": None})
    writer.write(
        "gate_call",
        "info",
        round=ROUND,
        policy="p",
        exit_code=None,
        decision_id=None,
        decision=None,
        enforced=None,
        error="gate_error",
    )
    writer.write(
        "hook_result", "info", hook="pre-round", exit_code=None, timed_out=True, round=None
    )
    writer.write("finalize", "info", round=ROUND, step="retry", run_id=None)
    for record in lg.read_log(tmp_path / "s").records:
        assert errors(record, "log") == []


AUDIT_INPUTS: dict[str, Any] = {
    "head_sha": SHA,
    "draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
    "draft_sha256": H64,
    "config_sha256": H64,
    "plan_sha256": H64,
    "round": ROUND,
    "override_escalation": "reviewed by a human",
    "intent_decision_ids": ["d-1", "d-2"],
    "actor_source": "flag",
    "stdin_tty": False,
    "posted_review_id": "gh:r:R_1",
    "signal": "revert",
    "revert_pr": PR,
    "revert_merge_commit_sha": SHA,
}
AUDIT_RESULT: dict[str, Any] = {
    "status": "failed",
    "exit_code": 12,
    "reason": "lower_failed",
    "review_id": "R-1",
    "already_posted": True,
    "plan_sha256": H64,
    "run_canceled": False,
    "job_resolved": True,
    "outcome": "agree",
    "lower_code": "failed",
    "lower_reason": "rate_limited",
}


@pytest.mark.parametrize("action", au.ACTIONS)
def test_golden_audit_pair_per_action(tmp_path: Path, action: str) -> None:
    writer = au.AuditWriter(tmp_path / "s")
    attempt = writer.attempt(
        action=action, actor=ACTOR, target=PR, decision_id=["d-1"], inputs=AUDIT_INPUTS
    )
    attempt.finish(AUDIT_RESULT)
    for record in au.read_audit(tmp_path / "s").records:
        assert errors(record, "audit") == []


def test_input_and_result_tables_cover_every_schema_field() -> None:
    props = load_schema("audit")["properties"]
    assert set(AUDIT_INPUTS) == set(props["inputs"]["properties"])
    assert set(AUDIT_RESULT) == set(props["result"]["oneOf"][0]["properties"])


# --- refusals ----------------------------------------------------------------------------------


def _bad(event: str, **over: Any) -> tuple[str, dict[str, Any]]:
    return event, {**EXAMPLES[event], **over}


BAD_LOG: list[tuple[str, dict[str, Any]]] = [
    _bad("item_state", **{"from": "bogus"}),
    _bad("item_state", to="closed ", reason="Bad Reason"),
    _bad("item_state", to=None),
    _bad("item_state", reason=None),
    _bad("round_state", to="nonsense"),
    _bad("round_state", reason="x" * 65),
    _bad("round_state", tier=4),
    _bad("round_state", tier=True),
    _bad("round_state", tier="1"),
    _bad("round_state", tier=None),
    _bad("round_not_created", reason="other"),
    _bad("gate_call", exit_code="0"),
    _bad("gate_call", exit_code=True),
    _bad("gate_call", policy="Bad Policy"),
    _bad("gate_call", duration_ms=-1),
    _bad("gate_call", duration_ms=1.5),
    _bad("gate_call", duration_ms=None),
    _bad("gate_call", decision="maybe"),
    _bad("gate_call", enforced="yes"),
    _bad("gate_call", error="other"),
    _bad("hook_result", hook="mid-round"),
    _bad("hook_result", timed_out=0),
    _bad("hook_result", timed_out=None),
    _bad("hook_result", decision_ids=None),
    _bad("hook_result", decision_ids="d-1"),
    _bad("hook_result", decision_ids=[f"d-{i}" for i in range(17)]),
    _bad("hook_result", decision_ids=[{}]),
    _bad("hook_result", decision_ids=[None]),
    _bad("hook_result", vetoed=1),
    _bad("finalize", step="unknown"),
    _bad("finalize", attempt=-1),
    _bad("finalize", run_id="rr-short"),
    _bad("host_failed", code="Bad-Code"),
    _bad("host_failed", host="Not A Host"),
    _bad("host_failed", consecutive_failures=-1),
    _bad("gate_outcome", outcome="maybe"),
    _bad("gate_outcome", decision_id=None),
    _bad("gate_outcome", changed="yes"),
    _bad("gate_outcome", error="Bad Code"),
    _bad("item_renamed", repo="not a repo"),
    _bad("item_renamed", previous_repo=""),
    _bad("item_renamed", repo=None),
    _bad("warning", code="Bad Code"),
    _bad("warning", code=None),
    _bad("warning", key="has space"),
    _bad("warning", key="k" * 257),
    _bad("warning", key=""),
    _bad("warning", pr="nope"),
    _bad("warning", round="rw-abcdefgh#0"),
    _bad("poll_cycle", started_at="yesterday"),
    _bad("poll_cycle", started_at="2026-13-45T00:00:00.000000Z"),
    _bad("poll_cycle", already_running="no"),
    _bad("poll_cycle", already_running=None),
    _bad("poll_cycle", discovered=-1),
    _bad("poll_cycle", errors="3"),
    _bad("poll_cycle", forgectl_version="v" * 33),
    _bad("poll_cycle", forgectl_version=5),
    _bad("poll_cycle", hosts=None),
    _bad("poll_cycle", hosts=["github.com"]),
    _bad(
        "poll_cycle",
        hosts=[
            {
                "host": "github.com",
                "listed": 1,
                "complete": True,
                "snapshots": 0,
                "snapshots_deferred": 0,
                "error": None,
                "text": "from a host",
            }
        ],
    ),
    _bad("poll_cycle", hosts=[{"host": "github.com"}]),
    _bad(
        "poll_cycle",
        hosts=[
            {
                "host": "github.com",
                "listed": 1,
                "complete": True,
                "snapshots": 0,
                "snapshots_deferred": 0,
                "error": "free text with spaces",
            }
        ],
    ),
]


@pytest.mark.parametrize("case", range(len(BAD_LOG)))
def test_log_values_outside_the_schema_are_refused_not_sanitized(tmp_path: Path, case: int) -> None:
    event, fields = BAD_LOG[case]
    root = tmp_path / "s"
    with pytest.raises(lg.LogRecordInvalid):
        lg.LogWriter(root).write(event, "info", **fields)
    assert not (root / "log.jsonl").exists() or (root / "log.jsonl").read_bytes() == b""


def test_none_for_a_required_id_is_refused_not_a_type_error(tmp_path: Path) -> None:
    for name in ("item", "pr"):
        with pytest.raises(lg.LogRecordInvalid):
            lg.LogWriter(tmp_path / "s").write(
                "item_state", "info", **{**EXAMPLES["item_state"], name: None}
            )


def test_pattern_fields_are_never_marked_or_cut(tmp_path: Path) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        lg.LogWriter(tmp_path / "s").write("warning", "info", code="x" * 5000)
    with pytest.raises(lg.LogRecordInvalid):
        lg.LogWriter(tmp_path / "s").write("warning", "info", code="café")


def test_forgectl_version_length_is_checked_after_sanitizing(tmp_path: Path) -> None:
    # 20 control characters become 20 marks of 8 characters each: over 32 once sanitized.
    with pytest.raises(lg.LogRecordInvalid):
        lg.LogWriter(tmp_path / "s").write(
            "poll_cycle", "info", **{**EXAMPLES["poll_cycle"], "forgectl_version": "\x01" * 20}
        )


def test_unknown_event_object_is_refused_not_a_type_error(tmp_path: Path) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        lg.LogWriter(tmp_path / "s").write([], "info")  # type: ignore[arg-type]


BAD_INPUTS: list[dict[str, Any]] = [
    {"head_sha": "a" * 64},
    {"head_sha": "A" * 40},
    {"head_sha": None},
    {"draft_id": "not-a-ulid"},
    {"draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAI"},  # I is outside Crockford base32
    {"draft_id": "01arz3ndektsv4rrffq69g5fav"},
    {"draft_sha256": "a" * 63},
    {"round": None},
    {"round": "rw-abcdefgh#0"},
    {"override_escalation": "x" * 65},
    {"override_escalation": "\x01" * 10},  # 10 marks of 8 characters: over 64 once sanitized
    {"override_escalation": None},
    {"override_escalation": 1},
    {"intent_decision_ids": None},
    {"intent_decision_ids": "d-1"},
    {"intent_decision_ids": [f"d-{i}" for i in range(17)]},
    {"intent_decision_ids": [None]},
    {"actor_source": None},
    {"stdin_tty": None},
]


@pytest.mark.parametrize("inputs", BAD_INPUTS)
def test_audit_inputs_outside_the_schema_are_refused(
    tmp_path: Path, inputs: dict[str, Any]
) -> None:
    root = tmp_path / "s"
    with pytest.raises(lg.LogRecordInvalid):
        au.AuditWriter(root).attempt(
            action="accept", actor=ACTOR, target=PR, decision_id=None, inputs=inputs
        )
    assert not (root / "audit.jsonl").exists() or (root / "audit.jsonl").read_bytes() == b""


@pytest.mark.parametrize(
    "decision_id",
    [[f"d-{i}" for i in range(17)], [None], "a" * 129, {"a": 1}, [[]], 1.5],
)
def test_audit_decision_id_outside_the_schema_is_refused(tmp_path: Path, decision_id: Any) -> None:
    with pytest.raises(lg.LogRecordInvalid):
        au.AuditWriter(tmp_path / "s").attempt(
            action="accept", actor=ACTOR, target=PR, decision_id=decision_id, inputs={}
        )


def test_a_near_limit_attempted_record_still_gets_its_outcome(tmp_path: Path) -> None:
    # The largest fields the schema allows still fit the audit line cap with room for the outcome.
    ids = ["d" * 128 for _ in range(16)]
    writer = au.AuditWriter(tmp_path / "s")
    attempt = writer.attempt(
        action="accept",
        actor=ACTOR,
        target=PR,
        decision_id=ids,
        inputs={"intent_decision_ids": ids},
    )
    attempt.finish(AUDIT_RESULT)
    for record in au.read_audit(tmp_path / "s").records:
        assert errors(record, "audit") == []
