"""Gate outcomes: ``gatectl outcome`` filed per gate record after a human action (issue #34).

Interface: Gate outcomes. After a human ``accept`` (or ``reject``, #32) each gate record that has a
``decision_id`` gets one outcome, ``agree`` or ``disagree``, exactly as the table says:

=======  ==========================  ===================  =========
Gate     Human action                Gate's decision      Outcome
=======  ==========================  ===================  =========
post     accept, unedited            allow                agree
post     accept edited, or reject    allow                disagree
post     accept, unedited            deny or escalate     disagree
post     accept edited, or reject    deny or escalate     agree
approve  accept --approve, unedited  allow                agree
approve  reject, unedited            allow                disagree
approve  accept --approve, unedited  deny or escalate     disagree
approve  reject, unedited            deny or escalate     agree
=======  ==========================  ===================  =========

Nothing is filed for the approve gate of an edited round or for an ``accept`` without
``--approve``, for a round that was ever ``stale``, re-anchored, completed from an automatic intent
(the caller does not ask), or for a record without a ``decision_id`` or with an ``error``.

Safety:

* **Once per decision id.** A record whose ``outcome`` is set is never filed again; the field is
  stored only after gatectl answered. A lost answer leaves the field unset, but nothing re-files
  it: the round is already terminal and the filing runs once, right after the human action (a
  later call, such as a replay, would find gatectl answering ``changed: false``, which counts as
  success).
* **Never blocks the action.** The human action already happened. gatectl missing, failing,
  answering off-contract or hanging is logged (``gate_outcome`` event with ``error``) and the
  outcome stays unfiled; nothing here raises for a tool's trouble.
* **Hostile output.** The answer is parsed as strict JSON and must repeat the decision id and the
  outcome that was sent; ``changed`` must be a boolean. Nothing else is read or stored.
* **Audit.** Each filing is one audit pair (``gate_outcome``, the human actor) and one log event.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from . import audit, discover, gateway
from .config import LoadedConfig
from .errors import CliError
from .sanitize import LowerContractMismatch
from .store import Store, StoreError

SLOTS: Final = ("post_gate", "approve_gate")
SIGNAL: Final = "human"
REVERT_SIGNAL: Final = "revert"
REVERT_ACTOR: Final = "auto:review-watch"
FINAL_REVERT_STATES: Final = ("filed", "failed", "not_found")
# gatectl's own decision id grammar (the gate step stores nothing else)
_DECISION_ID: Final = re.compile(r"gd-[a-z2-7]{12}")
_ACTOR: Final = re.compile(r"human:[A-Za-z0-9._@-]{1,64}")
_EVER_STALE: Final = (
    "SELECT 1 FROM events WHERE round_id = ? AND kind = 'round_state'"
    " AND json_extract(data, '$.to') = 'stale' LIMIT 1"
)
_ROW: Final = "SELECT gate_records, rev, state FROM rounds WHERE id = ?"


@dataclass(frozen=True)
class Filed:
    """One outcome gatectl accepted (the shape of ``accept --json`` ``outcomes[]``)."""

    decision_id: str
    outcome: str
    changed: bool

    def doc(self) -> dict[str, Any]:
        return {"decision_id": self.decision_id, "outcome": self.outcome, "changed": self.changed}


def outcome_for(
    slot: str, record: object, *, action: str, edited: bool, approve: bool = False
) -> str | None:
    """The table as a function: the outcome to file for one gate record, or None for nothing.

    ``action`` is ``accept`` or ``reject``; ``approve`` is whether the ``accept`` carried
    ``--approve``. Anything unreadable gives None (nothing is filed on a guess)."""
    if slot not in SLOTS or action not in ("accept", "reject"):
        return None
    if not isinstance(record, Mapping):
        return None
    ident, decision = record.get("decision_id"), record.get("decision")
    if not (isinstance(ident, str) and _DECISION_ID.fullmatch(ident)):
        return None
    if record.get("error") is not None or record.get("outcome") is not None:
        return None
    if decision not in ("allow", "deny", "escalate"):
        return None
    allowed = decision == "allow"
    if slot == "post_gate":
        # "accept of an edited round, or reject" is the human overriding the draft
        overrode = action == "reject" or edited
        return (
            ("disagree" if overrode else "agree")
            if allowed
            else ("agree" if overrode else "disagree")
        )
    if edited or (action == "accept" and not approve):
        return None
    agreed = (action == "accept") == allowed
    return "agree" if agreed else "disagree"


def ever_stale(store: Store, round_id: str) -> bool:
    """True when the round was ``stale`` at any time. A failed read counts as stale: nothing is
    filed on a doubt."""
    try:
        return store.conn.execute(_EVER_STALE, (round_id,)).fetchone() is not None
    except StoreError:
        return True


def outcome_args(decision_id: str, outcome: str, actor: str) -> list[str]:
    """``gatectl outcome <id> agree|disagree --actor human:<name> --signal human --json``. Every
    value is checked here: no caller can put free text in argv."""
    if not _DECISION_ID.fullmatch(decision_id) or outcome not in ("agree", "disagree"):
        raise ValueError("bad decision id or outcome")
    if not _ACTOR.fullmatch(actor):
        raise ValueError("bad actor")
    return ["outcome", decision_id, outcome, "--actor", actor, "--signal", SIGNAL, "--json"]


def revert_args(decision_id: str) -> list[str]:
    """``gatectl outcome <id> disagree --actor auto:review-watch --signal revert --json`` (the
    revert detector, D-27). Nothing else can be filed this way: no ``agree``, no other signal or
    actor and no ``--reason-file`` (no host text goes to gatectl)."""
    if not _DECISION_ID.fullmatch(decision_id):
        raise ValueError("bad decision id")
    return [
        "outcome", decision_id, "disagree", "--actor", REVERT_ACTOR, "--signal", REVERT_SIGNAL,
        "--json",
    ]  # fmt: skip


def parse_revert_answer(result: gateway.Result, decision_id: str) -> bool | None:
    """``changed`` of a valid answer to :func:`revert_args`, else None. Stricter than the human
    path: the answer must repeat the signal and the actor too."""
    return _parse(result, decision_id, "disagree", signal=REVERT_SIGNAL, actor=REVERT_ACTOR)


def _parse(
    result: gateway.Result,
    decision_id: str,
    outcome: str,
    *,
    signal: str | None = None,
    actor: str | None = None,
) -> bool | None:
    """``changed`` of a valid answer, else None (failed or off-contract)."""
    if result.outcome is not gateway.Outcome.EXITED or result.returncode != 0:
        return None
    try:
        doc = discover.load_json(result.stdout, "stdout")
    except (LowerContractMismatch, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    changed = doc.get("changed")
    if doc.get("decision_id") != decision_id or doc.get("outcome") != outcome:
        return None
    if signal is not None and doc.get("signal") != signal:
        return None
    if actor is not None and doc.get("actor") != actor:
        return None
    return changed if type(changed) is bool else None


def _failure_code(result: gateway.Result | None) -> str:
    if result is None:
        return "internal"
    if result.outcome is gateway.Outcome.NOT_FOUND:
        return "tool_missing"
    if result.outcome is not gateway.Outcome.EXITED:
        return "failed"
    return "lower_contract_mismatch" if result.returncode == 0 else "failed"


def file_outcomes(
    store: Store,
    loaded: LoadedConfig,
    round_id: str,
    *,
    actor: str,
    action: str,
    edited: bool,
    approve: bool = False,
    writer: audit.AuditWriter | None = None,
    actor_source: str = "default",
    stdin_tty: bool = False,
) -> list[Filed]:
    """File every outcome the table asks for after a human ``action`` on the round. Returns the
    ones gatectl accepted, in order (post first). Never raises for a tool's or a record's
    trouble: the human action already happened."""
    if ever_stale(store, round_id):
        return []
    try:
        found = store.conn.execute(_ROW, (round_id,)).fetchone()
        item = store.conn.execute(
            "SELECT i.id, i.pr FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?",
            (round_id,),
        ).fetchone()
        records = json.loads(found[0]) if found is not None and found[0] else None
    except (StoreError, ValueError, RecursionError):
        return []
    if not isinstance(records, dict) or item is None:
        return []
    writer = writer or audit.AuditWriter(store.root)
    filed: list[Filed] = []
    for slot in SLOTS:
        rec = records.get(slot)
        outcome = outcome_for(slot, rec, action=action, edited=edited, approve=approve)
        if outcome is None or not isinstance(rec, dict):
            continue
        done = _file_one(
            store, loaded, writer, round_id, item[0], item[1], rec, outcome, actor,
            {"actor_source": actor_source, "stdin_tty": stdin_tty},
        )  # fmt: skip
        if done is not None:
            filed.append(done)
            _store(store, round_id, slot, done)
    return filed


def _file_one(
    store: Store,
    loaded: LoadedConfig,
    writer: audit.AuditWriter,
    round_id: str,
    item_id: str,
    pr: str,
    record: Mapping[str, Any],
    outcome: str,
    actor: str,
    who: Mapping[str, Any],
) -> Filed | None:
    decision_id = str(record["decision_id"])
    try:
        args = outcome_args(decision_id, outcome, actor)
    except ValueError:
        return None
    attempt: audit.Attempt | None = None
    try:
        attempt = writer.attempt(
            action="gate_outcome", actor=actor, target=pr, decision_id=decision_id,
            inputs={"round": round_id, "signal": SIGNAL, **who},
        )  # fmt: skip
    except (StoreError, OSError, ValueError):
        # Not audited, so not filed: the audit record announces every external action.
        _log(store, item_id, round_id, decision_id, outcome, None, "audit_unavailable")
        return None
    result: gateway.Result | None
    try:
        result = gateway.gatectl(loaded.settings.gatectl_cmd, args)
    except (gateway.GatewayRefusal, CliError, OSError):
        result = None
    changed = _parse(result, decision_id, outcome) if result is not None else None
    ok = changed is not None
    with contextlib.suppress(StoreError, OSError):
        attempt.finish(
            {"status": "ok" if ok else "failed", "exit_code": result.returncode if result else None,
             "outcome": outcome if ok else None}
        )  # fmt: skip
    error = None if ok else _failure_code(result)
    _log(store, item_id, round_id, decision_id, outcome, changed, error)
    return Filed(decision_id, outcome, changed) if changed is not None else None


def _log(
    store: Store,
    item_id: str,
    round_id: str,
    decision_id: str,
    outcome: str,
    changed: bool | None,
    error: str | None,
) -> None:
    data: dict[str, Any] = {
        "round": round_id, "decision_id": decision_id, "outcome": outcome, "changed": changed,
        "signal": SIGNAL,
    }  # fmt: skip
    if error is not None:
        data["error"] = error
    with contextlib.suppress(StoreError):
        store.append_event(
            item_id, "gate_outcome", data, round_id=round_id,
            level="info" if error is None else "warn",
        )  # fmt: skip


def _store(store: Store, round_id: str, slot: str, done: Filed) -> None:
    """Set the record's ``outcome`` (the "once per decision id" memory). The round is already
    terminal (``posted`` or ``rejected``), which the lease-fenced writers refuse, so this is its
    own compare-and-set on ``rev``; two writers lose and retry once, then give up (the next
    filing finds gatectl's ``changed: false``)."""
    for _ in range(2):
        try:
            with store.transaction():
                found = store.conn.execute(_ROW, (round_id,)).fetchone()
                if found is None or not found[0]:
                    return
                records = json.loads(found[0])
                rec = records.get(slot) if isinstance(records, dict) else None
                if not isinstance(rec, dict) or rec.get("decision_id") != done.decision_id:
                    return
                if rec.get("outcome") is not None:
                    return
                rec["outcome"] = done.outcome
                cur = store.conn.execute(
                    "UPDATE rounds SET gate_records = ?, rev = rev + 1, updated_at = ?"
                    " WHERE id = ? AND rev = ?",
                    (json.dumps(records), store.now(), round_id, found[1]),
                )
                if cur.rowcount == 1:
                    return
        except (StoreError, ValueError, RecursionError):
            return


def set_revert_outcome(
    store: Store,
    round_id: str,
    decision_id: str,
    expect: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
) -> bool:
    """Set the approve gate record's ``revert_outcome`` (the revert detector's once-only memory) by
    a compare-and-set: the record must still name ``decision_id`` and hold exactly ``expect`` (None
    for no field), and the round's ``rev`` must not have moved. True only when the write landed; a
    lost race, a changed record or a store failure is False (the caller files nothing then). The
    round is terminal for the lease-fenced writers, so this is its own write, like ``_store``.
    ``new`` None removes the field (a spent attempt given back when no call was made)."""
    try:
        with store.transaction():
            found = store.conn.execute(_ROW, (round_id,)).fetchone()
            if found is None or not found[0]:
                return False
            records = json.loads(found[0])
            rec = records.get("approve_gate") if isinstance(records, dict) else None
            if not isinstance(rec, dict) or rec.get("decision_id") != decision_id:
                return False
            if rec.get("revert_outcome") != (None if expect is None else dict(expect)):
                return False
            if new is None:
                rec.pop("revert_outcome", None)
            else:
                rec["revert_outcome"] = dict(new)
            cur = store.conn.execute(
                "UPDATE rounds SET gate_records = ?, rev = rev + 1, updated_at = ?"
                " WHERE id = ? AND rev = ?",
                (json.dumps(records), store.now(), round_id, found[1]),
            )
            return cur.rowcount == 1
    except (StoreError, ValueError, RecursionError):
        return False


__all__ = [
    "FINAL_REVERT_STATES",
    "Filed",
    "REVERT_ACTOR",
    "REVERT_SIGNAL",
    "SLOTS",
    "ever_stale",
    "file_outcomes",
    "outcome_args",
    "outcome_for",
    "parse_revert_answer",
    "revert_args",
    "set_revert_outcome",
]
