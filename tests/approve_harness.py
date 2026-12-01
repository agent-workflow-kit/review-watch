"""Shared setup for the ``approve`` tests (#43): a posted round in a real store (posted through
the real ``accept`` against the fake pr-comment), the fakes on PATH, and helpers to read what the
command left (record, events, audit, calls). Nothing talks to a host."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from review_watch.store import Store
from tests import fakes_pr_comment as fpc
from tests.post_harness import H1, HUMAN, PEnv
from tests.schema_helpers import assert_valid

OLD = "2020-01-01T00:00:00.000000Z"
APPROVE = "approve"


def approve_fault(**kw: Any) -> dict[str, Any]:
    """A fault of the first approval write (a dry run is not affected)."""
    return fpc.fault(command="approve", mode="write", nth=1, **kw)


def approve_world(w: PEnv, *faults: dict[str, Any], head: str = H1, **kw: Any) -> None:
    w.set_pc(w.pc_world(*faults, head=head, **kw))


def posted(w: PEnv, **kw: Any) -> None:
    """Post the draft with a human ``accept`` (nothing else: the round ends ``posted``)."""
    code, out = w.accept("--yes", *kw.get("flags", ()))
    assert code == 0, out


@dataclass
class Ran:
    code: int
    out: Any
    err: str


def approve(w: PEnv, *argv: str, actor: str | None = HUMAN, ref: str | None = None) -> Ran:
    extra = ["--actor", actor] if actor else []
    code, out, err = w.cli("approve", ref or w.rid, *argv, *extra, "--json")
    try:
        doc = json.loads(out) if out.strip() else None
    except ValueError:
        doc = out
    return Ran(code, doc, err)


def approve_plain(w: PEnv, *argv: str, actor: str | None = HUMAN) -> tuple[int, str, str]:
    extra = ["--actor", actor] if actor else []
    return w.cli("approve", w.rid, *argv, *extra)


def err(ran: Ran) -> tuple[str, str | None]:
    assert isinstance(ran.out, dict) and "error" in ran.out, ran.out
    return ran.out["error"]["code"], ran.out["error"].get("reason")


def approve_calls(w: PEnv) -> list[Any]:
    return [c for c in w.pc.calls if c.extra.get("command") == "approve"]


def approve_writes(w: PEnv) -> list[Any]:
    return [c for c in approve_calls(w) if c.extra.get("mode") == "write"]


def record(w: PEnv) -> dict[str, Any] | None:
    with Store.open(w.root) as s:
        cur = s.conn.execute("SELECT * FROM approvals WHERE round_id = ?", (w.rid,))
        found = cur.fetchone()
        if found is None:
            return None
        return dict(zip([d[0] for d in cur.description], found, strict=True))


def put_record(w: PEnv, **kw: Any) -> None:
    """An approval record the way an earlier call leaves it."""
    base: dict[str, Any] = {
        "round_id": w.rid,
        "item_id": w.item,
        "state": "approving",
        "rev": 0,
        "uncertain": 1,
        "attempts": 1,
        "call_started_at": OLD,
        "actor": HUMAN,
        "head_sha": H1,
        "base_ref": "main",
        "plan_sha256": "e" * 64,
        "error": None,
        "result": None,
        "started_at": OLD,
        "approved_at": None,
        "updated_at": OLD,
    }
    base.update(kw)
    cols = list(base)
    w.sql(
        f"INSERT INTO approvals ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        *base.values(),
    )


def events(w: PEnv, kind: str = "approval_state") -> list[dict[str, Any]]:
    with Store.open(w.root) as s:
        rows = s.conn.execute(
            "SELECT data FROM events WHERE kind = ? AND hook IS NULL ORDER BY id", (kind,)
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


def approve_audit(w: PEnv) -> list[dict[str, Any]]:
    return [r for r in w.audit() if r["action"] == "approve"]


def round_state(w: PEnv) -> tuple[str, int]:
    row = w.row()
    return row["state"], row["rev"]


def rewrite_posted_revision(w: PEnv, **fields: Any) -> None:
    """Change the posted revision's JSON (the stored hash, the size and the intent follow)."""
    with Store.open(w.root) as s:
        number = w.intent()["revision"]
        doc = json.loads(s.get_revision(w.rid, number))
        doc.update(fields)
        data = (json.dumps(doc, indent=2) + "\n").encode("ascii")
        digest = hashlib.sha256(data).hexdigest()
        s.conn.execute(
            "UPDATE revisions SET blob = ?, size = ?, sha256 = ? WHERE round_id = ? AND n = ?",
            (data, len(data), digest, w.rid, number),
        )
        intent = w.intent()
        intent["revision_sha256"] = digest
        s.conn.execute(
            "UPDATE rounds SET post_intent = ? WHERE id = ?", (json.dumps(intent), w.rid)
        )


def valid_result(out: Any) -> None:
    assert_valid(out, "cli/approve")
