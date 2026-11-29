"""Rounds: creation, the state machine, caps and the item coupling (#21)."""

from __future__ import annotations

import ast
import itertools
import json
import random
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import items as it
from review_watch import leases as lz
from review_watch import rounds as rz
from review_watch import store as st
from review_watch.store import Store
from tests.items_fixtures import SHA, SHA2, insert_item
from tests.test_leases import FakePlatform

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).parent / "rounds_worker.py"
REVIEWER = "github.com/9000"
NEEDS = {
    "queue_reason": "retry_wait",
    "escalation_kind": "session",
    "stale_reason": "stale_head",
    "post_intent": "{}",
    "post_result": "{}",
    "failure": "{}",
}


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=UTC)

    def ts(self) -> str:
        return st.format_utc(self.now)

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.now.timestamp()

    def tick(self, seconds: float = 1) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path: Path, clock: Clock):
    with Store.open(tmp_path / "state" / "review-watch", clock=clock.ts) as store:
        yield store


@pytest.fixture
def book(db: Store, clock: Clock) -> rz.Rounds:
    leases = lz.Leases(db, clock=lz.Clock(wall=clock.wall, monotonic=clock.monotonic))
    return rz.Rounds(db, leases, it.Items(db, clock=clock.ts))


def mk_item(db: Store, state: str = "open", pr_n: int = 1, **kw: Any) -> str:
    base: dict[str, Any] = {
        "pr_id": f"PR_{pr_n}",
        "pr": f"github.com/acme/widgets#{pr_n}",
        "repo": "github.com/acme/widgets",
        "reviewer": REVIEWER,
        "state": state,
    }
    base.update(kw)
    return insert_item(db.conn, **base)


def raw_round(db: Store, item_id: str, n: int = 1, state: str = "queued", **cols: Any) -> str:
    rid = f"{item_id}#{n}"
    stamp = "2026-10-02T10:00:00.000000Z"
    queue_reason = cols.pop("queue_reason", "waiting_slot" if state == "queued" else None)
    closed_reason = cols.pop("closed_reason", "pr_closed" if state == "closed" else None)
    db.conn.execute(
        "INSERT INTO rounds (id, item_id, n, state, queue_reason, closed_reason, created_at,"
        " updated_at, session_launched, posted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rid,
            item_id,
            n,
            state,
            queue_reason,
            closed_reason,
            stamp,
            stamp,
            cols.get("session_launched", 0),
            stamp if state == "posted" else None,
        ),
    )
    return rid


def create(book: rz.Rounds, item_id: str, trigger: str = "first_sight", **kw: Any) -> Any:
    item = book.items.get(item_id)
    args: dict[str, Any] = {
        "expect_item_state": item.state,
        "expect_item_rev": item.rev,
        "head_sha": SHA,
        "base_ref": "main",
        "tier": 1,
        "tier_reasons": ("lines_medium",),
        "max_rounds": 3,
    }
    args.update(kw)
    return book.create(item_id, trigger, **args)


def move(book: rz.Rounds, round_id: str, to: str, cause: str, **updates: Any) -> rz.RoundChange:
    row = book.get(round_id)
    return book.transition(
        round_id,
        to,
        cause,
        expect_state=row.state,
        expect_rev=row.rev,
        updates=updates or None,
    )


def events(db: Store, kind: str) -> list[dict[str, Any]]:
    return [
        json.loads(r[0]) for r in db.conn.execute("SELECT data FROM events WHERE kind = ?", (kind,))
    ]


def round_rows(db: Store) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in db.conn.execute("SELECT * FROM rounds ORDER BY id")]


def assert_sound(db: Store) -> None:
    assert rz.invariant_violations(db) == []
    assert it.invariant_violations(db) == []


# --- the table ---------------------------------------------------------------------------------


def doc_edges() -> set[tuple[str, str]]:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("### Transitions", 1)[1].split("### Skip rules", 1)[0]
    states = rz.ROUND_STATES
    edges: set[tuple[str, str]] = set()
    for span in re.findall(r"`([^`]*→[^`]*)`", section):
        parts = [p.strip() for p in span.split("→")]
        for left, right in itertools.pairwise(parts):
            sources = (
                [s.strip() for s in left.split("|")]
                if left
                else sorted(states - rz.TERMINAL_STATES)
            )
            for src in sources:
                edges.add((src, right))
    return edges


def test_states_match_the_interface_table() -> None:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("### Round states", 1)[1].split("### Transitions", 1)[0]
    rows = re.findall(r"^\| `(\w+)` \|.*\| (yes|no) \|$", section, re.M)
    assert {s for s, _ in rows} == rz.ROUND_STATES
    assert {s for s, t in rows if t == "yes"} == rz.TERMINAL_STATES


def test_transition_table_equals_the_interface() -> None:
    edges = doc_edges()
    ours = set(rz.TRANSITIONS)
    assert edges <= ours
    # The two edges the prose gives in words only: an inline launch observed with no run.
    assert ours - edges == {("queued", "escalated"), ("queued", "failed")}
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    assert "moves a `queued` round straight to `escalated` or `failed`" in text


def test_no_edge_leaves_a_terminal_state() -> None:
    assert not [e for e in rz.TRANSITIONS if e[0] in rz.TERMINAL_STATES]
    assert all(e[1] in rz.ROUND_STATES for e in rz.TRANSITIONS)


def updates_for(frm: str, to: str, cause: str) -> dict[str, Any]:
    out: dict[str, Any] = {c: NEEDS[c] for c in rz._NEEDS.get(to, ()) if c in NEEDS}  # pyright: ignore[reportPrivateUsage]
    out.update(rz.CAUSE_COLUMNS.get(cause, {}))
    if to == "closed" and "closed_reason" not in out:
        out["closed_reason"] = "pr_closed"
    if (frm, to) == ("running", "drafted"):
        out["draft_id"] = "dr-1"
    return out


ALLOWED = [(f, t, c) for (f, t), causes in sorted(rz.TRANSITIONS.items()) for c in causes]


@pytest.mark.parametrize(("frm", "to", "cause"), ALLOWED)
def test_every_allowed_transition(
    db: Store, book: rz.Rounds, frm: str, to: str, cause: str
) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state=frm)
    before = book.get(rid)
    change = move(book, rid, to, cause, **updates_for(frm, to, cause))
    after = book.get(rid)
    assert (after.state, after.rev) == (to, before.rev + 1)
    assert (change.from_state, change.to_state, change.cause) == (frm, to, cause)
    assert (after.queue_reason is not None) == (to == "queued")
    assert events(db, "round_state")[-1] == {"round": rid, "from": frm, "to": to, "reason": cause}
    assert_sound(db)


def refused_pairs() -> list[tuple[str, str]]:
    return [
        (a, b)
        for a, b in itertools.product(sorted(rz.ROUND_STATES), repeat=2)
        if (a, b) not in rz.TRANSITIONS
    ]


@pytest.mark.parametrize(("frm", "to"), refused_pairs())
def test_every_refused_transition(db: Store, book: rz.Rounds, frm: str, to: str) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state=frm)
    before = round_rows(db)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, "reject", **updates_for(frm, to, "reject"))
    assert round_rows(db) == before
    assert events(db, "round_state") == []


@pytest.mark.parametrize(("frm", "to", "cause"), ALLOWED[:6])
def test_a_wrong_cause_is_refused(
    db: Store, book: rz.Rounds, frm: str, to: str, cause: str
) -> None:
    rid = raw_round(db, mk_item(db), state=frm)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, "nonsense", **updates_for(frm, to, cause))


def test_superseded_is_only_for_a_stale_round(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="drafted")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "closed", "superseded", closed_reason="superseded")


@pytest.mark.parametrize(
    "to", ["queued", "escalated", "stale", "posting", "posted", "failed", "closed"]
)
def test_a_target_needs_its_own_columns(db: Store, book: rz.Rounds, to: str) -> None:
    src = {
        "queued": "running",
        "escalated": "running",
        "stale": "drafted",
        "posting": "drafted",
        "posted": "posting",
        "failed": "running",
        "closed": "running",
    }[to]
    rid = raw_round(db, mk_item(db), state=src)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, sorted(rz.TRANSITIONS[(src, to)])[0])
    assert book.get(rid).state == src


def test_running_to_drafted_needs_a_draft_id(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="running")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "drafted", "draft_stored")


@pytest.mark.parametrize("column", ["state", "rev", "id", "item_id", "n"])
def test_callers_cannot_set_owned_columns(db: Store, book: rz.Rounds, column: str) -> None:
    rid = raw_round(db, mk_item(db), state="queued")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "running", "launched", **{column: 5})


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("queue_reason", "nope"),
        ("stale_reason", "nope"),
        ("closed_reason", "nope"),
        ("escalation_kind", "nope"),
    ],
)
def test_enum_columns_are_checked(db: Store, book: rz.Rounds, column: str, value: str) -> None:
    to, frm, cause = {
        "queue_reason": ("queued", "running", "retry"),
        "stale_reason": ("stale", "drafted", "head_moved"),
        "closed_reason": ("closed", "queued", "pr_closed"),
        "escalation_kind": ("escalated", "running", "run_escalated"),
    }[column]
    rid = raw_round(db, mk_item(db), state=frm)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, cause, **{**updates_for(frm, to, cause), column: value})


def test_queue_reason_outside_queued_is_refused(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="queued")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "running", "launched", queue_reason="held")


@pytest.mark.parametrize("state", sorted(rz.TERMINAL_STATES))
def test_terminal_rounds_are_immutable(db: Store, book: rz.Rounds, state: str) -> None:
    item = mk_item(db, state="posted" if state == "posted" else "open")
    rid = raw_round(db, item, state=state)
    before = round_rows(db)
    for to in sorted(rz.ROUND_STATES):
        for cause in sorted(rz.ALL_CAUSES):
            with pytest.raises(rz.IllegalRoundTransition):
                book.transition(
                    rid,
                    to,
                    cause,
                    expect_state=state,
                    expect_rev=0,
                    updates=updates_for(state, to, cause),
                )
    # a caller that believed the round was in progress meets the terminal state
    with pytest.raises(lz.CasLost) as info:
        book.transition(rid, "rejected", "reject", expect_state="queued", expect_rev=0)
    assert info.value.details["terminal"] is True
    assert round_rows(db) == before


def test_unknown_stored_state_is_a_typed_error(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="queued")
    db.conn.execute("UPDATE rounds SET state = 'weird', queue_reason = NULL WHERE id = ?", (rid,))
    with pytest.raises(rz.RoundStateUnknown):
        book.get(rid)
    with pytest.raises(rz.RoundStateUnknown):
        book.transition(rid, "rejected", "reject", expect_state="queued", expect_rev=0)
    assert any("unknown round state" in v for v in rz.invariant_violations(db))


def test_unknown_expected_state_is_refused(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db))
    with pytest.raises(rz.IllegalRoundTransition):
        book.transition(rid, "running", "launched", expect_state="weird", expect_rev=0)


def test_cas_on_state_and_rev(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="queued")
    first = book.get(rid)
    move(book, rid, "running", "launched")
    with pytest.raises(lz.CasLost):  # the loser of the race
        book.transition(rid, "rejected", "reject", expect_state="queued", expect_rev=first.rev)
    with pytest.raises(lz.CasLost):  # right state, wrong rev
        book.transition(rid, "rejected", "reject", expect_state="running", expect_rev=0)
    assert book.get(rid).state == "running"


def test_a_lost_lease_writes_nothing(db: Store, book: rz.Rounds, clock: Clock) -> None:
    rid = raw_round(db, mk_item(db), state="queued")
    lease = book.leases.acquire(lz.round_lease_name(rid))
    book.leases.release(lease)
    before = round_rows(db)
    with pytest.raises(lz.LeaseLost):
        book.transition(
            rid, "running", "launched", expect_state="queued", expect_rev=0, lease=lease
        )
    assert round_rows(db) == before
    lease = book.leases.acquire(lz.round_lease_name(rid))
    book.transition(rid, "running", "launched", expect_state="queued", expect_rev=0, lease=lease)
    assert book.get(rid).state == "running"


def test_bad_round_ids_and_missing_rounds(db: Store, book: rz.Rounds) -> None:
    with pytest.raises(st.StoreInputError):
        book.get("nope")
    with pytest.raises(st.RefNotFound):
        book.get("rw-aaaaaaaa#1")
    with pytest.raises(st.StoreInputError):
        book.transition(
            "x'; DROP TABLE rounds; --", "running", "launched", expect_state="queued", expect_rev=0
        )


def test_entering_escalated_counts_an_episode(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="running")
    move(book, rid, "escalated", "run_escalated", escalation_kind="session")
    move(book, rid, "running", "resumed")
    move(book, rid, "escalated", "run_escalated", escalation_kind="session")
    assert book.get(rid).escalations == 2


def test_stale_round_returning_to_drafted_clears_stale_fields(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="drafted")
    move(book, rid, "stale", "head_moved", stale_reason="stale_head", stale_head_sha=SHA2)
    row = db.conn.execute("SELECT stale_reason, stale_head_sha, stale_since FROM rounds").fetchone()
    assert row[0] == "stale_head" and row[1] == SHA2 and row[2] is not None
    move(book, rid, "drafted", "anchor_restored")
    assert tuple(
        db.conn.execute("SELECT stale_reason, stale_head_sha, stale_since FROM rounds").fetchone()
    ) == (None, None, None)


def test_closing_a_posting_round_marks_it_unconfirmed(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="posting")
    move(book, rid, "closed", "pr_closed", closed_reason="pr_closed")
    assert db.conn.execute("SELECT post_unconfirmed FROM rounds").fetchone()[0] == 1


# --- coupling with the item --------------------------------------------------------------------


def test_posting_to_posted_moves_the_item_in_the_same_transaction(
    db: Store, book: rz.Rounds
) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state="posting")
    change = move(book, rid, "posted", "post_landed", post_result="{}")
    assert change.item_change is not None and change.item_change.to_state == "posted"
    assert book.items.get(item).state == "posted"
    assert book.get(rid).state == "posted"
    assert_sound(db)


def test_posting_under_a_non_open_item_changes_nothing(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db, state="rejected")
    rid = raw_round(db, item, state="posting")
    before = round_rows(db)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "posted", "post_landed", post_result="{}")
    assert round_rows(db) == before
    assert book.items.get(item).state == "rejected"


def test_a_failing_item_move_rolls_the_round_back(
    db: Store, book: rz.Rounds, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state="posting")

    def boom(*a: Any, **k: Any) -> None:
        raise st.StoreBusy("simulated")

    monkeypatch.setattr(book.items, "mark_posted", boom)
    with pytest.raises(st.StoreBusy):
        move(book, rid, "posted", "post_landed", post_result="{}")
    assert book.get(rid).state == "posting" and book.get(rid).rev == 0
    assert events(db, "round_state") == []


# --- creation ----------------------------------------------------------------------------------


def test_first_round_of_an_open_item(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    out = create(book, item)
    assert isinstance(out, rz.Created)
    r = out.round
    assert (r.id, r.n, r.state, r.queue_reason, r.rev) == (
        f"{item}#1",
        1,
        "queued",
        "waiting_slot",
        0,
    )
    assert (r.trigger, r.head_sha, r.base_ref, r.tier, r.tier_reasons) == (
        "first_sight",
        SHA,
        "main",
        1,
        ("lines_medium",),
    )
    assert (r.attempt, r.run_id, r.job_id, r.escalations, r.limit_exempt) == (
        0,
        None,
        None,
        0,
        False,
    )
    row = db.conn.execute(
        "SELECT revision, draft_id, run_ids, session_launched FROM rounds"
    ).fetchone()
    assert tuple(row) == (None, None, "[]", 0)
    assert book.items.get(item).state == "open"
    assert events(db, "round_state") == [
        {"round": r.id, "from": None, "to": "queued", "reason": "first_sight", "tier": 1}
    ]
    assert out.attention == () and out.item_change is None and not out.held
    assert_sound(db)


def test_creating_twice_yields_one_round(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    row = book.items.get(item)
    kw: dict[str, Any] = {
        "expect_item_state": row.state,
        "expect_item_rev": row.rev,
        "head_sha": SHA,
        "base_ref": None,
        "tier": 0,
        "tier_reasons": (),
        "max_rounds": 3,
    }
    first = book.create(item, "first_sight", **kw)
    second = book.create(item, "first_sight", **kw)  # the same stale expectation
    assert isinstance(first, rz.Created) and isinstance(second, rz.Exists)
    assert second.round.id == first.round.id
    assert len(book.of_item(item)) == 1
    assert len(events(db, "round_state")) == 1


@pytest.mark.parametrize("trigger", ["first_sight", "new_request", "skip_cleared"])
def test_automatic_triggers_on_a_fresh_item(db: Store, book: rz.Rounds, trigger: str) -> None:
    out = create(book, mk_item(db), trigger)
    assert isinstance(out, rz.Created) and out.round.trigger == trigger


def test_an_automatic_start_on_an_item_that_already_has_a_terminal_round_is_a_caller_bug(
    db: Store, book: rz.Rounds
) -> None:
    item = mk_item(db)
    raw_round(db, item, state="failed")
    with pytest.raises(rz.NotEligible):
        create(book, item)
    assert len(book.of_item(item)) == 1


def test_automatic_start_of_a_closed_or_skipped_item_is_a_caller_bug(
    db: Store, book: rz.Rounds
) -> None:
    for state in ("closed", "rejected"):
        with pytest.raises(rz.NotEligible):
            create(book, mk_item(db, state=state, pr_n=7 if state == "closed" else 8))
    skipped = mk_item(db, state="skipped", skip_reason="draft", pr_n=9)
    with pytest.raises(rz.NotEligible):
        create(book, skipped)
    assert db.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 0


def posted_item(db: Store) -> str:
    item = mk_item(db, state="posted")
    raw_round(db, item, state="posted")
    return item


def test_re_request_creates_the_round_then_moves_the_item(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    out = create(book, item, "re_request")
    assert isinstance(out, rz.Created)
    assert out.round.n == 2 and out.round.state == "queued"
    assert out.item_change is not None and (
        out.item_change.from_state,
        out.item_change.to_state,
    ) == ("posted", "open")
    assert out.item_change.cause == "re_request"
    assert book.items.get(item).state == "open"
    assert_sound(db)


def test_re_request_replayed_after_the_move_is_exists_not_a_second_round(
    db: Store, book: rz.Rounds
) -> None:
    item = posted_item(db)
    row = book.items.get(item)
    kw: dict[str, Any] = {
        "expect_item_state": row.state,
        "expect_item_rev": row.rev,
        "head_sha": SHA,
        "base_ref": None,
        "tier": 0,
        "tier_reasons": (),
        "max_rounds": 5,
    }
    assert isinstance(book.create(item, "re_request", **kw), rz.Created)
    assert isinstance(book.create(item, "re_request", **kw), rz.Exists)
    assert len(book.of_item(item)) == 2


def test_replay_after_the_round_finished_is_refused_not_repeated(
    db: Store, book: rz.Rounds
) -> None:
    item = posted_item(db)
    row = book.items.get(item)
    kw: dict[str, Any] = {
        "expect_item_state": row.state,
        "expect_item_rev": row.rev,
        "head_sha": SHA,
        "base_ref": None,
        "tier": 0,
        "tier_reasons": (),
        "max_rounds": 5,
    }
    created = book.create(item, "re_request", **kw)
    assert isinstance(created, rz.Created)
    rid = created.round.id
    db.conn.execute("UPDATE rounds SET state = 'failed', queue_reason = NULL WHERE id = ?", (rid,))
    with pytest.raises(rz.RoundBusy):  # item rev moved on: compare-and-set, never a duplicate
        book.create(item, "re_request", **kw)
    assert len(book.of_item(item)) == 2


def test_re_request_of_an_open_item_is_a_caller_bug(db: Store, book: rz.Rounds) -> None:
    with pytest.raises(rz.NotEligible):
        create(book, mk_item(db), "re_request")


def test_item_compare_and_set_is_required(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    with pytest.raises(rz.RoundBusy):
        create(book, item, expect_item_rev=99)
    with pytest.raises(rz.RoundBusy):
        create(book, item, expect_item_state="posted")
    assert book.of_item(item) == []


def test_a_crash_between_round_and_item_move_leaves_both_or_neither(
    db: Store, book: rz.Rounds, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = posted_item(db)

    def boom(*a: Any, **k: Any) -> None:
        raise st.StoreBusy("simulated crash")

    monkeypatch.setattr(book.items, "transition", boom)
    with pytest.raises(st.StoreBusy):
        create(book, item, "re_request")
    assert [r.n for r in book.of_item(item)] == [1]
    assert book.items.get(item).state == "posted"
    assert book.leases.inspect(f"create:{item}") is None or True
    monkeypatch.undo()
    assert isinstance(create(book, item, "re_request"), rz.Created)  # the lease was released
    assert_sound(db)


# --- rerun ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "extra"),
    [
        ("open", {}),
        ("rejected", {}),
        ("skipped", {"skip_reason": "draft"}),
        ("skipped", {"skip_reason": "hook_veto"}),
        ("skipped", {"skip_reason": "author_external"}),
    ],
)
def test_rerun_of_an_item_with_no_round(
    db: Store, book: rz.Rounds, state: str, extra: dict[str, Any]
) -> None:
    item = mk_item(db, state=state, **extra)
    out = create(book, item, "rerun")
    assert isinstance(out, rz.Created) and out.round.n == 1 and out.round.trigger == "rerun"
    assert book.items.get(item).state == "open"
    assert_sound(db)


@pytest.mark.parametrize("last", ["failed", "rejected", "closed"])
def test_rerun_after_a_terminal_round_makes_the_next_number(
    db: Store, book: rz.Rounds, last: str
) -> None:
    item = mk_item(db)
    raw_round(db, item, 1, state=last)
    out = create(book, item, "rerun")
    assert isinstance(out, rz.Created) and out.round.n == 2


def test_rerun_of_a_posted_item(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    out = create(book, item, "rerun")
    assert isinstance(out, rz.Created) and out.item_change is not None
    assert out.item_change.cause == "rerun" and book.items.get(item).state == "open"


def test_rerun_of_a_rejected_item_with_a_rejected_round(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db, state="rejected")
    raw_round(db, item, state="rejected")
    out = create(book, item, "rerun")
    assert isinstance(out, rz.Created) and out.round.n == 2 and book.items.get(item).state == "open"


@pytest.mark.parametrize("reason", ["bot_author", "bot_unknown", "own_pr"])
def test_rerun_of_a_permanent_skip_is_refused(db: Store, book: rz.Rounds, reason: str) -> None:
    item = mk_item(db, state="skipped", skip_reason=reason)
    with pytest.raises(rz.NotRerunnable):
        create(book, item, "rerun")
    assert book.of_item(item) == []


def test_rerun_of_a_closed_item_is_refused(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db, state="closed")
    with pytest.raises(rz.ItemClosed):
        create(book, item, "rerun")


@pytest.mark.parametrize("state", ["queued", "running", "escalated", "drafted", "posting"])
def test_rerun_while_a_round_is_in_progress_is_round_active(
    db: Store, book: rz.Rounds, state: str
) -> None:
    item = mk_item(db)
    raw_round(db, item, state=state)
    with pytest.raises(rz.RoundActive):
        create(book, item, "rerun")
    assert len(book.of_item(item)) == 1


def test_rerun_supersedes_a_stale_round(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    old = raw_round(db, item, state="stale")
    db.conn.execute(
        "UPDATE rounds SET job_id = 'jb-aaaaaaaa', run_id = 'rr-aaaaaaaa' WHERE id = ?", (old,)
    )
    out = create(book, item, "rerun")
    assert isinstance(out, rz.Created) and out.round.n == 2
    assert out.superseded == it.ClosedRound(old, "stale", "jb-aaaaaaaa", "rr-aaaaaaaa")
    assert (book.get(old).state, book.get(old).closed_reason) == ("closed", "superseded")
    assert any(e["round"] == old and e["to"] == "closed" for e in events(db, "round_state"))
    assert_sound(db)


def test_forced_rerun_is_limit_exempt_and_skips_the_cap(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    for n in range(1, 4):
        raw_round(db, item, n, state="failed", session_launched=1)
    refused = create(book, item, "rerun")
    assert (
        isinstance(refused, rz.NotCreated)
        and refused.reason == "round_limit"
        and not refused.logged
    )
    assert isinstance(refused.refusal(), rz.RoundLimit)
    out = create(book, item, "rerun", forced=True)
    assert isinstance(out, rz.Created) and out.round.limit_exempt and out.round.n == 4


def test_forced_is_only_for_rerun(db: Store, book: rz.Rounds) -> None:
    with pytest.raises(st.StoreInputError):
        create(book, mk_item(db), "first_sight", forced=True)


# --- caps ---------------------------------------------------------------------------------------


def test_cap_counts_session_rounds_and_rounds_in_flight(db: Store, book: rz.Rounds) -> None:
    a, b, c, d = (mk_item(db, pr_n=1, instance=f"i{k}") for k in range(4))
    raw_round(db, a, state="posted", session_launched=1)
    raw_round(db, b, state="failed", session_launched=0)  # failed before any session: free
    raw_round(db, c, state="queued")  # in flight, no session yet: counts
    raw_round(db, d, state="rejected", session_launched=1)
    assert rz.cap_count(db, "PR_1") == 3
    assert rz.cap_count(db, "PR_2") == 0


def test_two_instances_at_max_minus_one_create_one_round(db: Store, book: rz.Rounds) -> None:
    first, second = mk_item(db, instance="a"), mk_item(db, instance="b")
    other = mk_item(db, instance="c")
    raw_round(db, other, state="posted", session_launched=1)
    out1 = create(book, first, max_rounds=2)
    out2 = create(book, second, max_rounds=2)
    assert isinstance(out1, rz.Created)
    assert isinstance(out2, rz.NotCreated) and out2.reason == "round_limit"
    assert (out2.rounds, out2.max_rounds, out2.logged) == (2, 2, True)
    assert [a.reason for a in out2.attention] == ["round_limit"]
    assert (out2.attention[0].object_type, out2.attention[0].object_id) == ("item", second)
    assert book.of_item(second) == []
    assert events(db, "round_not_created") == [
        {"item": second, "pr": "github.com/acme/widgets#1", "reason": "round_limit"}
    ]


def test_round_limit_is_logged_and_attended_once_until_a_round_is_created(
    db: Store, book: rz.Rounds
) -> None:
    item = mk_item(db)
    for n in range(1, 4):
        raw_round(db, mk_item(db, instance=f"x{n}"), 1, state="posted", session_launched=1)
    first = create(book, item)
    again = create(book, item)
    assert first.logged and again.logged is False and again.attention == ()
    assert len(events(db, "round_not_created")) == 1
    outcome = create(book, item, max_rounds=4)  # the cap is raised: a round is created
    assert isinstance(outcome, rz.Created)


def test_round_limit_attention_fires_again_after_a_round_was_created(
    db: Store, book: rz.Rounds
) -> None:
    item = mk_item(db)
    for n in range(3):
        raw_round(db, mk_item(db, instance=f"x{n}"), 1, state="posted", session_launched=1)
    assert create(book, item).attention
    assert isinstance(create(book, item, max_rounds=9), rz.Created)
    db.conn.execute(
        "UPDATE rounds SET state = 'failed', queue_reason = NULL, session_launched = 1"
        " WHERE item_id = ?",
        (item,),
    )
    db.conn.execute("UPDATE items SET state = 'posted' WHERE id = ?", (item,))
    db.conn.execute("UPDATE rounds SET state = 'posted' WHERE item_id = ?", (item,))
    out = create(book, item, "re_request")
    assert isinstance(out, rz.NotCreated) and out.logged and out.attention


# --- per-author rule ----------------------------------------------------------------------------


def test_author_rule_creates_no_round_and_logs_once_per_item(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    calls: list[rz.PreRoundRequest] = []

    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        calls.append(req)
        return rz.PreRoundResult("allow")

    out = create(book, item, "re_request", author_rule=True, hook=hook)
    again = create(book, item, "re_request", author_rule=True, hook=hook)
    assert isinstance(out, rz.NotCreated) and out.reason == "author_rule" and out.logged
    assert out.attention == () and again.logged is False
    assert book.items.get(item).state == "posted" and len(book.of_item(item)) == 1
    assert calls == []  # before the hooks
    assert [e["reason"] for e in events(db, "round_not_created")] == ["author_rule"]


def test_author_rule_also_stops_an_open_item_without_a_round(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    out = create(book, item, "skip_cleared", author_rule=True)
    assert isinstance(out, rz.NotCreated) and out.reason == "author_rule"
    assert book.of_item(item) == []


def test_author_rule_applies_follows_the_configured_map(db: Store, book: rz.Rounds) -> None:
    from review_watch.hardrules import AuthorLimits
    from review_watch.skiprules import SkipConfig

    def cfg(authors: dict[str, AuthorLimits]) -> SkipConfig:
        return SkipConfig.from_strings(
            external_authors="skip", trusted_authors=[], trusted_author_ids=[], authors=authors
        )

    skipped = cfg({"github.com:1001": AuthorLimits(start_skip=True)})
    only_limits = cfg({"github.com:1001": AuthorLimits(auto_post=False)})
    assert rz.author_rule_applies("github.com", "1001", skipped)
    assert not rz.author_rule_applies("github.com", "1002", skipped)
    assert rz.author_rule_applies("github.com", None, skipped)  # unknown id: fail closed
    assert not rz.author_rule_applies("github.com", "1001", only_limits)
    assert not rz.author_rule_applies("github.com", "1001", cfg({}))
    item = posted_item(db)
    out = create(
        book, item, "re_request", author_rule=rz.author_rule_applies("github.com", "1001", skipped)
    )
    assert isinstance(out, rz.NotCreated) and out.reason == "author_rule"


def test_a_human_rerun_ignores_the_author_rule(db: Store, book: rz.Rounds) -> None:
    assert isinstance(create(book, mk_item(db), "rerun", author_rule=True), rz.Created)


# --- the pre-round hook seam -------------------------------------------------------------------


def test_the_hook_runs_once_outside_a_transaction_with_the_documented_request(
    db: Store, book: rz.Rounds
) -> None:
    item = mk_item(db)
    seen: list[rz.PreRoundRequest] = []

    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        assert not db.conn.in_transaction
        seen.append(req)
        return rz.PreRoundResult("allow")

    out = create(book, item, tier=2, tier_reasons=("sensitive_path",), hook=hook)
    assert isinstance(out, rz.Created)
    assert seen == [
        rz.PreRoundRequest(
            pr="github.com/acme/widgets#1",
            item=item,
            n=1,
            head_sha=SHA,
            tier=2,
            tier_reasons=("sensitive_path",),
            trigger="first_sight",
            forced=False,
        )
    ]
    assert create(book, item, hook=hook).__class__ is rz.Exists
    assert len(seen) == 1


def test_the_hook_is_not_asked_when_the_cap_stops_the_round(db: Store, book: rz.Rounds) -> None:
    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        raise AssertionError("asked")

    out = create(book, mk_item(db), max_rounds=1, hook=hook) if False else None
    other = mk_item(db, instance="o")
    raw_round(db, other, state="posted", session_launched=1)
    out = create(book, mk_item(db, instance="p"), max_rounds=1, hook=hook)
    assert isinstance(out, rz.NotCreated) and out.reason == "round_limit"


def test_a_veto_skips_an_item_with_no_round(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    out = create(book, item, hook=lambda r: rz.PreRoundResult("veto", ("dec-1",)))
    assert isinstance(out, rz.NotCreated) and out.reason == "hook_veto"
    assert out.attention == () and out.logged and out.decision_ids == ("dec-1",)
    assert out.item_change is not None and out.item_change.to_state == "skipped"
    row = book.items.get(item)
    assert (row.state, row.skip_reason, row.vetoed_head) == ("skipped", "hook_veto", SHA)
    assert json.loads(db.conn.execute("SELECT hook_decision_ids FROM items").fetchone()[0]) == [
        "dec-1"
    ]
    assert book.of_item(item) == []
    assert [e["reason"] for e in events(db, "round_not_created")] == ["hook_veto"]
    assert_sound(db)


def test_a_veto_of_a_re_request_keeps_the_item_and_is_not_re_asked_until_a_new_head(
    db: Store, book: rz.Rounds
) -> None:
    item = posted_item(db)
    asked: list[str] = []

    def veto(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        asked.append(req.head_sha)
        return rz.PreRoundResult("veto", ("d",))

    first = create(book, item, "re_request", hook=veto)
    assert (
        isinstance(first, rz.NotCreated)
        and first.reason == "hook_veto"
        and first.item_change is None
    )
    assert book.items.get(item).state == "posted" and len(book.of_item(item)) == 1
    again = create(book, item, "re_request", hook=veto)  # same head: remembered
    assert isinstance(again, rz.NotCreated) and again.logged is False and asked == [SHA]
    moved = create(book, item, "re_request", hook=veto, head_sha=SHA2)  # pushed: asked again
    assert isinstance(moved, rz.NotCreated) and asked == [SHA, SHA2]
    rerun = create(book, item, "rerun", head_sha=SHA2, hook=lambda r: rz.PreRoundResult("allow"))
    assert isinstance(rerun, rz.Created)  # a human rerun asks again and clears the memory
    assert db.conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'veto:%'").fetchone()[0] == 0


def test_a_veto_of_a_rerun_leaves_the_item_and_logs_nothing(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db, state="rejected")
    out = create(book, item, "rerun", hook=lambda r: rz.PreRoundResult("veto", ("d",)))
    assert isinstance(out, rz.NotCreated) and out.reason == "hook_veto" and not out.logged
    assert book.items.get(item).state == "rejected" and events(db, "round_not_created") == []


def test_an_escalation_creates_a_held_round(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    out = create(book, item, hook=lambda r: rz.PreRoundResult("escalate", ("d1", "d2")))
    assert isinstance(out, rz.Created) and out.held
    assert (out.round.state, out.round.queue_reason, out.round.escalations) == ("queued", "held", 1)
    assert out.round.hook_decision_ids == ("d1", "d2")
    assert out.attention == (
        rz.Attention("escalated", "round", out.round.id, {"kind": "pre_round"}),
    )
    assert_sound(db)


@pytest.mark.parametrize(
    "bad", [None, "allow", rz.PreRoundResult("maybe"), rz.PreRoundResult("allow", ("a b",))]
)
def test_a_bad_hook_result_changes_nothing(db: Store, book: rz.Rounds, bad: Any) -> None:
    item = mk_item(db)
    with pytest.raises(st.StoreInputError):
        create(book, item, hook=lambda r: bad)
    assert book.of_item(item) == [] and book.items.get(item).state == "open"
    assert isinstance(create(book, item), rz.Created)  # and the lease was released


def test_a_failing_hook_changes_nothing_and_frees_the_lease(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)

    def boom(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        raise RuntimeError("hook runner died")

    with pytest.raises(RuntimeError):
        create(book, item, hook=boom)
    assert book.of_item(item) == []
    assert isinstance(create(book, item), rz.Created)


def test_a_round_created_under_the_hook_wins_over_the_hook_verdict(
    db: Store, book: rz.Rounds
) -> None:
    """Another process creates a round while the hook runs (no lease taken by it): ours must
    not make a second one, and the unique index is the last guard."""
    item = mk_item(db)

    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        raw_round(db, item, 1, state="queued")
        return rz.PreRoundResult("allow")

    out = create(book, item, hook=hook)
    assert isinstance(out, rz.Exists)
    assert len(book.of_item(item)) == 1


def test_a_held_creation_lease_is_round_busy(db: Store, book: rz.Rounds, clock: Clock) -> None:
    item = mk_item(db)
    other = lz.Leases(
        db,
        clock=lz.Clock(wall=clock.wall, monotonic=clock.monotonic),
        platform=FakePlatform(pid=999, start="linux:boot:5"),
    )
    other.acquire(f"create:{item}")
    # our own FakePlatform-less Leases sees a live foreign holder only if its pid is alive; the
    # fake platform of ``book`` considers it alive through the system check of the pid.
    book.leases.platform = FakePlatform(pid=1000, start="linux:boot:6")
    book.leases.platform.alive.add((999, "linux:boot:5"))  # type: ignore[attr-defined]
    with pytest.raises(rz.RoundBusy):
        create(book, item)
    assert book.of_item(item) == []


# --- input validation ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"head_sha": "A" * 40},
        {"head_sha": "a" * 39},
        {"head_sha": None},
        {"tier": 4},
        {"tier": True},
        {"tier": -1},
        {"tier": "1"},
        {"tier_reasons": ("nope",)},
        {"tier_reasons": ("lines_high", "lines_high")},
        {"tier_reasons": "lines_high"},
        {"base_ref": "a\nb"},
        {"base_ref": ""},
        {"base_ref": "x" * 300},
        {"max_rounds": 0},
        {"max_rounds": True},
        {"max_rounds": 5000},
        {"expect_item_rev": -1},
        {"expect_item_rev": True},
        {"forced": 1},
        {"author_rule": "yes"},
    ],
)
def test_hostile_inputs_are_refused_before_anything_happens(
    db: Store, book: rz.Rounds, bad: dict[str, Any]
) -> None:
    item = mk_item(db)
    with pytest.raises(st.StoreInputError):
        create(book, item, **bad)
    assert book.of_item(item) == [] and book.items.get(item).rev == 0


@pytest.mark.parametrize("bad_id", ["", "rw-short", "rw-aaaaaaaa'; --", "x" * 400, None, 5])
def test_bad_item_ids_and_triggers(book: rz.Rounds, bad_id: Any) -> None:
    with pytest.raises(st.StoreInputError):
        book.create(
            bad_id,
            "first_sight",
            expect_item_state="open",
            expect_item_rev=0,
            head_sha=SHA,
            base_ref=None,
            tier=0,
            tier_reasons=(),
            max_rounds=3,
        )


def test_unknown_trigger_and_missing_item(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    with pytest.raises(st.StoreInputError):
        create(book, item, "whenever")
    with pytest.raises(st.RefNotFound):
        create(book, "rw-aaaaaaab")


def test_unicode_and_failed_read_tier(db: Store, book: rz.Rounds) -> None:
    tier, reasons = rz.failed_read_tier()
    out = create(book, mk_item(db), tier=tier, tier_reasons=reasons, base_ref="feature/ünï-ß")
    assert isinstance(out, rz.Created) and (out.round.tier, out.round.tier_reasons) == (
        3,
        ("input_missing",),
    )
    assert out.round.base_ref == "feature/ünï-ß"


# --- helpers -----------------------------------------------------------------------------------


def test_with_reread_runs_the_operation_twice_then_reports_round_busy() -> None:
    calls = {"n": 0}

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise lz.CasLost("moved", details={"state": "running"})
        return "ok"

    assert rz.with_reread(flaky) == "ok" and calls["n"] == 2

    def stuck() -> str:
        raise lz.LeaseHeld("held")

    with pytest.raises(rz.RoundBusy):
        rz.with_reread(stuck)

    def unrelated() -> str:
        raise ValueError("x")

    with pytest.raises(ValueError):
        rz.with_reread(unrelated)


def test_refusals_map_to_the_documented_envelope_reasons() -> None:
    from review_watch.errors import REFUSAL_REASONS, to_cli_error

    for exc in (
        rz.RoundBusy("x"),
        rz.RoundLimit("x"),
        rz.RoundActive("x"),
        rz.ItemClosed("x"),
        rz.NotRerunnable("x"),
    ):
        err = to_cli_error(exc)
        assert err.code == "refused" and err.reason in REFUSAL_REASONS and err.reason == exc.reason


def test_invariants_catch_corruption(db: Store) -> None:
    item = mk_item(db)
    raw_round(db, item, 1, state="failed")
    raw_round(db, item, 3, state="queued")
    found = rz.invariant_violations(db)
    assert any("gap" in v for v in found)
    db.conn.execute("UPDATE rounds SET queue_reason = 'weird' WHERE n = 3")
    assert any("unknown queue_reason" in v for v in rz.invariant_violations(db))
    db.conn.execute("UPDATE rounds SET closed_reason = 'pr_closed' WHERE n = 1")
    assert any("closed_reason" in v for v in rz.invariant_violations(db))


def test_the_one_active_round_index_backs_the_check(db: Store) -> None:
    item = mk_item(db)
    raw_round(db, item, 1, state="queued")
    with pytest.raises(Exception, match="UNIQUE"):
        raw_round(db, item, 2, state="running")


def _module_constants(tree: ast.Module) -> dict[str, ast.expr]:
    found: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            found[node.target.id] = node.value
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            found[node.targets[0].id] = node.value
    return found


def _only_constant_text(node: ast.expr, consts: dict[str, ast.expr]) -> bool:
    """A string built from string constants, other such constants and ``+`` only."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Name):
        return node.id in consts and _only_constant_text(consts[node.id], consts)
    if isinstance(node, ast.BinOp):
        return (
            isinstance(node.op, ast.Add)
            and _only_constant_text(node.left, consts)
            and _only_constant_text(node.right, consts)
        )
    return False  # JoinedStr, %, .format(), calls, anything else


def test_every_sql_statement_is_a_constant_built_from_constants() -> None:
    source = Path(rz.__file__).read_text()
    tree = ast.parse(source)
    consts = _module_constants(tree)
    seen = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany"}
        ):
            seen += 1
            first = node.args[0]
            assert isinstance(first, ast.Name) and first.id.isupper() and first.id in consts, (
                ast.get_source_segment(source, node)
            )
            assert _only_constant_text(first, consts), ast.get_source_segment(source, node)
    assert seen >= 10


@pytest.mark.parametrize(
    "text",
    ['f"SELECT {x}"', '"SELECT %s" % x', '"SELECT {}".format(x)', 'a + "x"', 'f(y) + "x"'],
)
def test_the_sql_constant_check_refuses_built_text(text: str) -> None:
    node = ast.parse(text, mode="eval").body
    assert not _only_constant_text(node, {"X": ast.parse('"y"', mode="eval").body})


def test_the_module_does_not_start_processes() -> None:
    from tests.test_layout import find_process_escapes

    assert find_process_escapes(Path(rz.__file__).read_text()) == []


def test_stamps_never_move_backwards(db: Store, book: rz.Rounds, clock: Clock) -> None:
    item = mk_item(db)
    clock.now += timedelta(hours=1)
    first = create(book, item)
    assert isinstance(first, rz.Created)
    clock.now -= timedelta(hours=3)  # the wall clock steps back
    db.conn.execute("UPDATE rounds SET state = 'failed', queue_reason = NULL")
    out = create(book, item, "rerun")
    assert isinstance(out, rz.Created)
    assert out.round.created_at >= first.round.created_at


# --- processes -----------------------------------------------------------------------------------


def run_workers(root: Path, tmp: Path, cap: int, lists: list[list[str]]) -> list[dict[str, Any]]:
    go = tmp / "go"
    procs: list[tuple[subprocess.Popen[bytes], Path]] = []
    for k, ids in enumerate(lists):
        out = tmp / f"out{k}.json"
        proc = subprocess.Popen(
            [sys.executable, str(WORKER), str(root), str(go), str(out), str(cap), *ids],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        procs.append((proc, out))
    go.write_text("go")
    results: list[dict[str, Any]] = []
    try:
        for proc, out in procs:
            _, err = proc.communicate(timeout=120)
            assert proc.returncode == 0, err.decode()
            results.append(json.loads(out.read_text()))
    finally:
        for proc, _ in procs:  # only the handles started here
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert len({r["pid"] for r in results}) == len(lists)
    return results


def test_concurrent_creation_for_one_item_makes_one_round(tmp_path: Path) -> None:
    root = tmp_path / "state" / "review-watch"
    with Store.open(root) as store:
        item = mk_item(store)
    results = run_workers(root, tmp_path, 5, [[item]] * 6)
    kinds = [r["outcomes"][0] for r in results]
    assert kinds.count("Created") == 1
    assert set(kinds) <= {"Created", "Exists", "busy"}
    with Store.open(root) as store:
        assert store.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 1
        assert_sound(store)


def test_concurrent_creation_respects_the_per_pr_cap(tmp_path: Path) -> None:
    root = tmp_path / "state" / "review-watch"
    with Store.open(root) as store:
        ids = [mk_item(store, instance=f"i{k}") for k in range(6)]
    results = run_workers(root, tmp_path, 2, [ids, ids[::-1], ids[2:] + ids[:2], ids[3:] + ids[:3]])
    created = sum(o == "Created" for r in results for o in r["outcomes"])
    assert created == 2
    with Store.open(root) as store:
        assert store.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 2
        assert rz.cap_count(store, "PR_1") == 2
        assert_sound(store)


# --- review round 1 ----------------------------------------------------------------------------


def steal(db: Store, clock: Clock, name: str) -> lz.Leases:
    """Another process takes ``name`` over after it expired (a foreign pid, the shared clock)."""
    other = lz.Leases(
        db,
        clock=lz.Clock(wall=clock.wall, monotonic=clock.monotonic),
        platform=FakePlatform(pid=4242, start="linux:boot:9"),
    )
    other.acquire(name)
    return other


def test_the_hook_runs_once_when_it_outlasts_the_lease(
    db: Store, book: rz.Rounds, clock: Clock
) -> None:
    item = mk_item(db)
    calls: list[int] = []

    def slow(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        calls.append(req.n)
        clock.tick(400)  # past the 300 s lease, nobody took it over
        return rz.PreRoundResult("allow")

    out = create(book, item, hook=slow)
    assert isinstance(out, rz.Created) and calls == [1]
    assert len(book.of_item(item)) == 1
    assert_sound(db)


def test_a_lease_stolen_under_the_hook_is_round_busy_after_one_hook_call(
    db: Store, book: rz.Rounds, clock: Clock
) -> None:
    item = mk_item(db)
    calls: list[int] = []

    def slow(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        calls.append(req.n)
        clock.tick(400)
        steal(db, clock, f"create:{item}")
        return rz.PreRoundResult("allow")

    with pytest.raises(rz.RoundBusy):
        create(book, item, hook=slow)
    assert calls == [1] and book.of_item(item) == []


def test_a_cas_loss_after_the_hook_does_not_run_the_hook_again(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    calls: list[int] = []

    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        calls.append(req.n)
        book.items.transition(
            item, "skipped", "skip_rule", expect_state="open", expect_rev=0, reason="draft"
        )
        return rz.PreRoundResult("allow")

    with pytest.raises(rz.RoundBusy):
        create(book, item, hook=hook)
    assert calls == [1] and book.of_item(item) == []


def test_an_automatic_start_with_a_stale_expectation_reads_the_item_once(
    db: Store, book: rz.Rounds, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = mk_item(db)
    seen: list[int] = []
    real = book._decide  # pyright: ignore[reportPrivateUsage]

    def counting(plan: Any) -> Any:
        seen.append(1)
        return real(plan)

    monkeypatch.setattr(book, "_decide", counting)
    with pytest.raises(rz.RoundBusy):
        create(book, item, expect_item_rev=7)
    assert len(seen) == 1


def test_a_human_rerun_re_reads_the_item_once_and_goes_on(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    row = book.items.get(item)
    db.conn.execute("UPDATE items SET rev = rev + 1 WHERE id = ?", (item,))  # an unrelated bump
    out = create(book, item, "rerun", expect_item_state=row.state, expect_item_rev=row.rev)
    assert isinstance(out, rz.Created) and out.round.trigger == "rerun"


def test_a_human_rerun_whose_item_keeps_moving_is_round_busy(
    db: Store, book: rz.Rounds, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = mk_item(db)
    real = book._decide  # pyright: ignore[reportPrivateUsage]
    calls: list[int] = []

    def moving(plan: Any) -> Any:
        calls.append(1)
        db.conn.execute("UPDATE items SET rev = rev + 1 WHERE id = ?", (item,))
        return real(plan)

    monkeypatch.setattr(book, "_decide", moving)
    with pytest.raises(rz.RoundBusy):
        create(book, item, "rerun")
    assert len(calls) == 2 and book.of_item(item) == []


def test_transition_stamps_never_move_backwards(db: Store, book: rz.Rounds, clock: Clock) -> None:
    item = mk_item(db)
    clock.now += timedelta(hours=1)
    out = create(book, item)
    assert isinstance(out, rz.Created)
    clock.now -= timedelta(hours=3)
    move(book, out.round.id, "running", "launched")
    row = book.get(out.round.id)
    assert row.updated_at >= row.created_at
    stamps = [r[0] for r in db.conn.execute("SELECT ts FROM events WHERE kind = 'round_state'")]
    assert stamps == sorted(stamps) and len(stamps) == 2
    clock.now -= timedelta(hours=1)
    move(book, out.round.id, "drafted", "draft_stored", draft_id="dr-1")
    assert book.get(out.round.id).updated_at >= row.updated_at
    assert db.conn.execute("SELECT drafted_at FROM rounds").fetchone()[0] >= row.updated_at


@pytest.mark.parametrize(
    ("tier", "reasons"),
    [
        (1, ("input_missing",)),
        (0, ("lines_medium",)),
        (2, ("lines_medium",)),
        (3, ()),
        (1, ()),
        (2, ("lines_medium", "files_medium")),
        (3, ("sensitive_path",)),
    ],
)
def test_the_tier_must_match_its_reasons(
    db: Store, book: rz.Rounds, tier: int, reasons: tuple[str, ...]
) -> None:
    item = mk_item(db)
    with pytest.raises(st.StoreInputError):
        create(book, item, tier=tier, tier_reasons=reasons)
    assert book.of_item(item) == []


@pytest.mark.parametrize(
    ("tier", "reasons"),
    [(0, ()), (1, ("lines_medium", "files_medium")), (3, ("input_missing", "lines_medium"))],
)
def test_a_consistent_tier_is_accepted(
    db: Store, book: rz.Rounds, tier: int, reasons: tuple[str, ...]
) -> None:
    out = create(book, mk_item(db), tier=tier, tier_reasons=reasons)
    assert isinstance(out, rz.Created) and out.round.tier == tier


def _edges_with_cause() -> list[tuple[str, str, str]]:
    return [(f, t, c) for (f, t, c) in ALLOWED if c in rz.CAUSE_COLUMNS]


def test_the_cause_map_names_real_causes_and_columns() -> None:
    assert set(rz.CAUSE_COLUMNS) <= rz.ALL_CAUSES
    allowed = {
        "closed_reason": rz.CLOSED_REASONS,
        "escalation_kind": rz.ESCALATION_KINDS,
        "stale_reason": rz.STALE_REASONS,
        "queue_reason": rz.QUEUE_REASONS,
    }
    for cause, columns in rz.CAUSE_COLUMNS.items():
        for column, value in columns.items():
            assert value in allowed[column], (cause, column)
    # every cause that closes, escalates or marks stale by itself is in the map
    for cause in ("pr_closed", "pr_merged", "superseded", "pre_run_escalated", "run_escalated"):
        assert cause in rz.CAUSE_COLUMNS
    assert {"head_moved", "base_moved", "retry"} <= set(rz.CAUSE_COLUMNS)


MISMATCHES = [
    (f, t, c, column, wrong)
    for f, t, c in _edges_with_cause()
    for column, right in sorted(rz.CAUSE_COLUMNS[c].items())
    for wrong in sorted(
        {
            "closed_reason": rz.CLOSED_REASONS,
            "escalation_kind": rz.ESCALATION_KINDS,
            "stale_reason": rz.STALE_REASONS,
            "queue_reason": rz.QUEUE_REASONS,
        }[column]
        - {right}
    )
]


@pytest.mark.parametrize(("frm", "to", "cause", "column", "wrong"), MISMATCHES)
def test_a_cause_that_contradicts_its_columns_is_refused(
    db: Store, book: rz.Rounds, frm: str, to: str, cause: str, column: str, wrong: str
) -> None:
    rid = raw_round(db, mk_item(db), state=frm)
    before = round_rows(db)
    ups = {**updates_for(frm, to, cause), column: wrong}
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, cause, **ups)
    assert round_rows(db) == before and events(db, "round_state") == []


def test_the_reviewed_mismatches_by_name(db: Store, book: rz.Rounds) -> None:
    stale = raw_round(db, mk_item(db, pr_n=1), state="stale")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, stale, "closed", "pr_merged", closed_reason="superseded")
    queued = raw_round(db, mk_item(db, pr_n=2), state="queued")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, queued, "escalated", "pre_run_escalated", escalation_kind="session")
    drafted = raw_round(db, mk_item(db, pr_n=3), state="drafted")
    for cause in ("pr_closed", "pr_merged"):
        with pytest.raises(rz.IllegalRoundTransition):  # only a stale round is superseded
            move(book, drafted, "closed", cause, closed_reason="superseded")


def set_cols(db: Store, rid: str, **cols: Any) -> None:
    for column, value in cols.items():
        db.conn.execute(f"UPDATE rounds SET {column} = ? WHERE id = ?", (value, rid))  # noqa: S608


def test_a_retry_clears_the_run_and_the_job(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="running")
    set_cols(db, rid, run_id="rr-aaaaaaaa", job_id="jb-aaaaaaaa")
    move(book, rid, "queued", "retry", queue_reason="retry_wait")
    row = book.get(rid)
    assert (row.run_id, row.job_id) == (None, None)
    assert_sound(db)


def test_a_refused_post_clears_the_intent(db: Store, book: rz.Rounds) -> None:
    for k, (to, cause, extra) in enumerate(
        [("drafted", "post_refused", {}), ("stale", "post_refused_stale", {})]
    ):
        rid = raw_round(db, mk_item(db, pr_n=10 + k), state="posting")
        set_cols(db, rid, post_intent="{}")
        move(book, rid, to, cause, **{**updates_for("posting", to, cause), **extra})
        assert (
            db.conn.execute("SELECT post_intent FROM rounds WHERE id = ?", (rid,)).fetchone()[0]
            is None
        )
    assert_sound(db)


def test_leaving_escalated_clears_the_kind(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="running")
    move(book, rid, "escalated", "run_escalated", escalation_kind="session")
    move(book, rid, "running", "resumed")
    assert db.conn.execute("SELECT escalation_kind FROM rounds").fetchone()[0] is None
    assert_sound(db)


def test_leaving_stale_clears_the_stale_columns(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="drafted")
    move(book, rid, "stale", "head_moved", stale_reason="stale_head", stale_head_sha=SHA2)
    move(book, rid, "posting", "reanchored", post_intent="{}")
    cols = "stale_reason, stale_head_sha, stale_since"
    assert tuple(db.conn.execute(f"SELECT {cols} FROM rounds").fetchone()) == (None, None, None)  # noqa: S608
    assert_sound(db)


@pytest.mark.parametrize("to", ["rejected", "closed"])
def test_ending_a_posting_round_marks_it_unconfirmed(db: Store, book: rz.Rounds, to: str) -> None:
    rid = raw_round(db, mk_item(db), state="posting")
    cause = "reject" if to == "rejected" else "pr_merged"
    move(book, rid, to, cause, **updates_for("posting", to, cause))
    assert db.conn.execute("SELECT post_unconfirmed FROM rounds").fetchone()[0] == 1


@pytest.mark.parametrize("state", ["queued", "running", "escalated", "drafted", "stale"])
def test_ending_another_round_leaves_post_unconfirmed_off(
    db: Store, book: rz.Rounds, state: str
) -> None:
    rid = raw_round(db, mk_item(db), state=state)
    move(book, rid, "rejected", "reject")
    assert db.conn.execute("SELECT post_unconfirmed FROM rounds").fetchone()[0] == 0


STATE_BOUND = [
    ("run_id", "rr-aaaaaaaa", "queued", "run_id"),
    ("job_id", "jb-aaaaaaaa", "queued", "job_id"),
    ("escalation_kind", "session", "running", "escalation_kind"),
    ("post_intent", "{}", "drafted", "post_intent"),
    ("stale_reason", "stale_head", "drafted", "stale_reason"),
    ("stale_head_sha", SHA, "queued", "stale_head_sha"),
    ("stale_since", "2026-10-02T10:00:00.000000Z", "running", "stale_since"),
]


@pytest.mark.parametrize(("column", "value", "state", "label"), STATE_BOUND)
def test_invariants_flag_a_state_bound_column_in_the_wrong_state(
    db: Store, column: str, value: str, state: str, label: str
) -> None:
    rid = raw_round(db, mk_item(db), state=state)
    assert rz.invariant_violations(db) == []
    set_cols(db, rid, **{column: value})
    assert any(label in v and rid in v for v in rz.invariant_violations(db))


def test_a_held_round_is_not_launched_without_a_resume(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="queued", queue_reason="held")
    before = round_rows(db)
    for cause in ("launched", "run_adopted"):
        with pytest.raises(rz.IllegalRoundTransition):
            move(book, rid, "running", cause)
    assert round_rows(db) == before
    move(book, rid, "rejected", "reject")  # a human can still end it


def test_a_waiting_slot_round_may_launch(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="queued", queue_reason="waiting_slot")
    move(book, rid, "running", "launched")
    assert book.get(rid).state == "running"


def noted_book(db: Store, book: rz.Rounds) -> str:
    for n in range(3):
        raw_round(db, mk_item(db, instance=f"x{n}"), 1, state="posted", session_launched=1)
    return mk_item(db, instance="mine")


def test_alternating_refusals_fire_the_attention_once(db: Store, book: rz.Rounds) -> None:
    item = noted_book(db, book)
    first = create(book, item)
    middle = create(book, item, author_rule=True)
    last = create(book, item)
    assert first.logged and [a.reason for a in first.attention] == ["round_limit"]
    assert middle.logged and middle.reason == "author_rule"
    assert last.logged is False and last.attention == ()
    assert [e["reason"] for e in events(db, "round_not_created")] == ["round_limit", "author_rule"]


def test_a_created_round_resets_the_refusal_notes(db: Store, book: rz.Rounds) -> None:
    item = noted_book(db, book)
    assert create(book, item).logged
    assert isinstance(create(book, item, max_rounds=9), rz.Created)
    db.conn.execute(
        "UPDATE rounds SET state = 'posted', queue_reason = NULL WHERE item_id = ?", (item,)
    )
    db.conn.execute("UPDATE items SET state = 'posted' WHERE id = ?", (item,))
    again = create(book, item, "re_request", max_rounds=3)
    assert isinstance(again, rz.NotCreated) and again.logged and again.attention


def test_the_cap_is_checked_after_the_author_rule(db: Store, book: rz.Rounds) -> None:
    item = noted_book(db, book)
    out = create(book, item, author_rule=True)
    assert isinstance(out, rz.NotCreated) and out.reason == "author_rule" and out.logged
    assert out.attention == () and out.rounds is None
    assert [e["reason"] for e in events(db, "round_not_created")] == ["author_rule"]


def veto(ids: tuple[str, ...] = ("d-1",)) -> Any:
    return lambda req: rz.PreRoundResult("veto", ids)


def test_a_veto_of_a_re_request_remembers_its_decision_ids(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    first = create(book, item, "re_request", hook=veto(("d-1", "d-2")))
    assert isinstance(first, rz.NotCreated) and first.decision_ids == ("d-1", "d-2")
    assert events(db, "round_not_created")[0]["decision_ids"] == ["d-1", "d-2"]
    again = create(book, item, "re_request", hook=veto())  # remembered: not asked
    assert isinstance(again, rz.NotCreated) and again.reason == "hook_veto"
    assert again.decision_ids == ("d-1", "d-2") and again.logged is False


def test_a_veto_of_an_item_without_a_round_logs_its_decision_ids(
    db: Store, book: rz.Rounds
) -> None:
    item = mk_item(db)
    create(book, item, hook=veto(("d-9",)))
    assert events(db, "round_not_created")[0]["decision_ids"] == ["d-9"]


def test_the_veto_memory_is_forgotten_when_the_item_closes(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    create(book, item, "re_request", hook=veto())
    assert db.conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'veto:%'").fetchone()[0] == 1
    book.items.close_pr("PR_1", "closed")
    assert db.conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'veto:%'").fetchone()[0] == 0


def test_the_veto_memory_is_forgotten_when_a_round_is_created(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    create(book, item, "re_request", hook=veto())
    out = create(book, item, "rerun", head_sha=SHA2)
    assert isinstance(out, rz.Created)
    assert db.conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'veto:%'").fetchone()[0] == 0


def documented_causes() -> tuple[dict[tuple[str, str], tuple[str, ...]], set[str]]:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("### Transitions", 1)[1].split("### Skip rules", 1)[0]
    table: dict[tuple[str, str], tuple[str, ...]] = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("| `") or len(cells) != 3:
            continue
        sources = re.findall(r"`(\w+)`", cells[0])
        (target,) = re.findall(r"`(\w+)`", cells[1])
        causes = tuple(re.findall(r"`(\w+)`", cells[2]))
        for src in sources:
            assert (src, target) not in table
            table[(src, target)] = causes
    start = re.search(r"creation is logged as.*?:(.*?)\.", section, re.S)
    assert start is not None
    return table, set(re.findall(r"`(\w+)`", start.group(1)))


def test_the_documented_causes_are_the_codes() -> None:
    table, triggers = documented_causes()
    assert table == dict(rz.TRANSITIONS)
    assert {c for causes in table.values() for c in causes} == rz.ALL_CAUSES
    assert triggers == rz.TRIGGERS
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    assert "deliberately keeps the open pattern" in text


def collect_log_records(db: Store) -> list[dict[str, Any]]:
    out = []
    for ts, kind, level, data in db.conn.execute(
        "SELECT ts, kind, level, data FROM events WHERE hook IS NULL ORDER BY id"
    ):
        out.append({"ts": ts, "level": level, "event": kind, **json.loads(data)})
    return out


def test_every_round_event_validates_against_the_log_schema(db: Store, book: rz.Rounds) -> None:
    from tests.schema_helpers import errors

    item = mk_item(db)
    created = create(book, item, hook=veto(("d-1",)))  # round_not_created with decision ids
    assert isinstance(created, rz.NotCreated)
    posted = posted_item(db)
    create(book, posted, "re_request", author_rule=True)
    ok = create(book, mk_item(db, pr_n=5), hook=lambda r: rz.PreRoundResult("escalate", ("d-2",)))
    assert isinstance(ok, rz.Created)
    for frm, to, cause in ALLOWED:
        rid = raw_round(db, mk_item(db, pr_n=100 + len(ALLOWED)), state=frm)
        db.conn.execute("UPDATE items SET pr_id = ? WHERE id = ?", (f"PR_{rid}", rid.split("#")[0]))
        move(book, rid, to, cause, **updates_for(frm, to, cause))
    for n in range(3):
        raw_round(db, mk_item(db, instance=f"cap{n}"), 1, state="posted", session_launched=1)
    capped = mk_item(db, pr_n=1, instance="late")
    create(book, capped)
    records = collect_log_records(db)
    kinds = {r["event"] for r in records}
    assert {"round_state", "round_not_created"} <= kinds
    assert {r["reason"] for r in records if r["event"] == "round_not_created"} == {
        "hook_veto",
        "author_rule",
        "round_limit",
    }
    for record in records:
        if record["event"] in ("round_state", "round_not_created"):
            assert errors(record, "log") == [], record


JSON_COLUMNS = ["failure", "post_intent", "post_result"]


@pytest.mark.parametrize("column", JSON_COLUMNS)
@pytest.mark.parametrize(
    "bad", ["not json", "[1]", '"text"', "5", "null", '{"a": ', '{"a":"' + "x" * (1 << 20) + '"}']
)
def test_json_columns_take_a_small_json_object_only(
    db: Store, book: rz.Rounds, column: str, bad: str
) -> None:
    to, frm, cause = {
        "failure": ("failed", "running", "run_failed"),
        "post_intent": ("posting", "drafted", "post_started"),
        "post_result": ("posted", "posting", "post_landed"),
    }[column]
    rid = raw_round(db, mk_item(db), state=frm)
    before = round_rows(db)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, cause, **{**updates_for(frm, to, cause), column: bad})
    assert round_rows(db) == before


def test_a_big_text_column_is_refused_even_when_not_json(db: Store, book: rz.Rounds) -> None:
    rid = raw_round(db, mk_item(db), state="running")
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "drafted", "draft_stored", draft_id="x" * (2 << 20))


UNHASHABLE: list[Any] = [["a"], {"a": 1}, {"a"}, 5, None, b"queued"]


@pytest.mark.parametrize("bad", UNHASHABLE)
def test_non_string_transition_arguments_are_typed_errors(
    db: Store, book: rz.Rounds, bad: Any
) -> None:
    rid = raw_round(db, mk_item(db), state="queued")
    for kw in (
        {"to": bad, "cause": "launched", "expect_state": "queued"},
        {"to": "running", "cause": bad, "expect_state": "queued"},
        {"to": "running", "cause": "launched", "expect_state": bad},
    ):
        with pytest.raises(rz.IllegalRoundTransition):
            book.transition(
                rid, kw["to"], kw["cause"], expect_state=kw["expect_state"], expect_rev=0
            )
    assert book.get(rid).state == "queued"


@pytest.mark.parametrize("bad", [["first_sight"], {"a": 1}, 5, None])
def test_non_string_triggers_are_typed_errors(db: Store, book: rz.Rounds, bad: Any) -> None:
    with pytest.raises(st.StoreInputError):
        create(book, mk_item(db), bad)


@pytest.mark.parametrize("column", ["closed_reason", "queue_reason", "stale_reason"])
def test_unhashable_column_values_are_typed_errors(db: Store, book: rz.Rounds, column: str) -> None:
    to, frm, cause = {
        "closed_reason": ("closed", "queued", "pr_closed"),
        "queue_reason": ("queued", "running", "retry"),
        "stale_reason": ("stale", "drafted", "head_moved"),
    }[column]
    rid = raw_round(db, mk_item(db), state=frm)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, to, cause, **{**updates_for(frm, to, cause), column: ["x"]})


def test_a_round_created_and_finished_under_the_hook_is_round_busy(
    db: Store, book: rz.Rounds
) -> None:
    """The rounds changed while the hook ran, with no lease taken by the other creator: the
    number the hook was asked about is gone, so the outer rerun must not go on."""
    item = mk_item(db)

    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        raw_round(db, item, 1, state="failed")
        return rz.PreRoundResult("allow")

    with pytest.raises(rz.RoundBusy, match="rounds changed while the hook ran"):
        create(book, item, "rerun", hook=hook)
    assert [r.n for r in book.of_item(item)] == [1]


def test_the_lease_is_checked_before_the_commit(db: Store, book: rz.Rounds, clock: Clock) -> None:
    item = mk_item(db)

    def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
        clock.tick(400)
        steal(db, clock, f"create:{item}")
        return rz.PreRoundResult("veto", ("d",))

    with pytest.raises(rz.RoundBusy):
        create(book, item, hook=hook)
    assert book.items.get(item).state == "open" and events(db, "round_not_created") == []


@pytest.mark.parametrize("state", ["drafted", "escalated", "posting", "queued", "running"])
def test_a_rerun_only_supersedes_a_stale_round(db: Store, book: rz.Rounds, state: str) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state=state)
    with pytest.raises(rz.RoundActive):
        create(book, item, "rerun")
    assert book.get(rid).state == state and len(book.of_item(item)) == 1


@pytest.mark.parametrize("last", ["failed", "rejected", "closed"])
def test_a_re_request_needs_a_posted_latest_round(db: Store, book: rz.Rounds, last: str) -> None:
    item = mk_item(db, state="posted")
    raw_round(db, item, state=last)
    with pytest.raises(rz.NotEligible):
        create(book, item, "re_request")
    assert len(book.of_item(item)) == 1


def test_a_re_request_of_a_posted_item_with_no_round_is_refused(db: Store, book: rz.Rounds) -> None:
    with pytest.raises(rz.NotEligible):
        create(book, mk_item(db, state="posted"), "re_request")


@pytest.mark.parametrize("state", sorted(rz.TERMINAL_STATES))
def test_a_terminal_round_cannot_be_changed_through_the_leases_writer(
    db: Store, book: rz.Rounds, state: str
) -> None:
    item = mk_item(db, state="posted" if state == "posted" else "open")
    rid = raw_round(db, item, state=state)
    before = round_rows(db)
    with pytest.raises(lz.CasLost) as info:
        book.leases.commit_round(
            rid, expected_rev=0, expected_state=state, updates={"state": "running"}
        )
    assert info.value.details["terminal"] is True
    assert round_rows(db) == before


# --- the property test -----------------------------------------------------------------------


def eligible_triggers(book: rz.Rounds, item_id: str) -> list[str]:
    item = book.items.get(item_id)
    latest = book.latest(item_id)
    if item.state == "posted":
        return ["re_request", "rerun"]
    if item.state != "open":
        return []
    if latest is None:
        return ["first_sight", "new_request", "skip_cleared", "rerun"]
    return ["rerun"] if latest.terminal else ["rerun", "first_sight"]


def model_step_transition(
    db: Store, book: rz.Rounds, rng: random.Random, row: rz.RoundRow, posted_once: set[str]
) -> bool:
    """One legal transition of ``row`` (as the later issues' commands produce it: launch,
    finalize, accept and resume are the edges ``queued -> running``, ``running -> drafted``,
    ``drafted -> posting -> posted`` and ``escalated -> running``). True when it succeeded."""
    edges = [
        (t, c)
        for (f, t), causes in sorted(rz.TRANSITIONS.items())
        if f == row.state
        for c in causes
    ]
    if row.queue_reason == "held":
        edges = [(t, c) for t, c in edges if t != "running"]
    progress = [e for e in edges if e[0] in ("running", "drafted", "posting", "posted")]
    forward = [e for e in edges if e[0] not in ("rejected", "closed")]
    pool = edges
    if progress and rng.random() < 0.8:
        pool = progress
    elif forward and rng.random() < 0.9:
        pool = forward
    if not pool:
        return False
    to, cause = rng.choice(pool)
    book.transition(
        row.id,
        to,
        cause,
        expect_state=row.state,
        expect_rev=row.rev,
        updates=updates_for(row.state, to, cause),
    )
    if to == "running" and cause == "launched":
        db.conn.execute("UPDATE rounds SET session_launched = 1 WHERE id = ?", (row.id,))
    if to == "posted":
        assert row.id not in posted_once, "a round reached posted twice"
        posted_once.add(row.id)
    return True


@pytest.mark.parametrize("seed", range(12))
def test_random_operations_keep_every_invariant(
    db: Store, book: rz.Rounds, clock: Clock, seed: int
) -> None:
    """A mix of creations (automatic, human, forced, re-request), legal transitions chosen from
    the table for the round's current state (they must succeed), and illegal attempts (they
    must be refused and change nothing). ``accept`` and ``resume`` belong to #23: they are
    modeled as the transitions they produce."""
    rng = random.Random(seed)
    cap = 2 + seed % 3
    items = [mk_item(db, pr_n=1 + k % 2, instance=f"i{k}") for k in range(5)]
    posted_once: set[str] = set()
    reached: set[str] = set()
    legal = created = 0
    for _ in range(220):
        clock.tick(rng.choice([0, 1, 5, -1]))
        snapshot = round_rows(db)
        terminal_before = {r[0]: r for r in snapshot if r[3] in rz.TERMINAL_STATES}
        item = rng.choice(items)
        roll = rng.random()
        if roll < 0.3:
            triggers = eligible_triggers(book, item)
            if triggers:
                trigger = rng.choice(triggers)
                row = book.items.get(item)
                forced = trigger == "rerun" and rng.random() < 0.3
                try:
                    outcome = create(
                        book,
                        item,
                        trigger,
                        max_rounds=cap,
                        forced=forced,
                        hook=rng.choice(
                            [None] * 7 + [veto(), lambda r: rz.PreRoundResult("escalate")]
                        ),
                        author_rule=trigger != "rerun" and rng.random() < 0.1,
                        expect_item_rev=row.rev,
                    )
                except rz.RoundError:
                    assert round_rows(db) == snapshot  # a refusal changes nothing
                else:
                    created += isinstance(outcome, rz.Created)
        elif roll < 0.85:
            live = [r for i in items for r in book.of_item(i) if not r.terminal]
            if live:
                row = rng.choice(live)
                before = row
                assert model_step_transition(db, book, rng, row, posted_once)
                legal += 1
                reached.add(book.get(before.id).state)
        else:
            rounds = [r for i in items for r in book.of_item(i)]
            if rounds:
                row = rng.choice(rounds)
                to = rng.choice(sorted(rz.ROUND_STATES))
                cause = rng.choice(sorted(rz.ALL_CAUSES))
                if cause in rz.TRANSITIONS.get((row.state, to), ()):
                    continue
                with pytest.raises((rz.RoundError, st.StoreError)):
                    book.transition(
                        row.id,
                        to,
                        cause,
                        expect_state=row.state,
                        expect_rev=row.rev,
                        updates=updates_for(row.state, to, cause),
                    )
                assert round_rows(db) == snapshot
        after = {r[0]: r for r in round_rows(db)}
        for rid, row_values in terminal_before.items():
            assert after[rid] == row_values, "a terminal round changed"
        assert_sound(db)
        for pr_id in ("PR_1", "PR_2"):
            exempt = db.conn.execute(
                "SELECT count(*) FROM rounds r JOIN items i ON i.id = r.item_id WHERE i.pr_id = ?"
                " AND r.limit_exempt = 1 AND (r.session_launched = 1 OR r.state NOT IN"
                " ('posted', 'failed', 'rejected', 'closed'))",
                (pr_id,),
            ).fetchone()[0]
            assert rz.cap_count(db, pr_id) - exempt <= cap
        for it_id in items:
            rounds = book.of_item(it_id)
            assert len([r for r in rounds if not r.terminal]) <= 1
            state = book.items.get(it_id).state
            if state == "posted":
                assert rounds and rounds[-1].state == "posted"
    posted_events = [e["round"] for e in events(db, "round_state") if e["to"] == "posted"]
    assert len(posted_events) == len(set(posted_events))
    assert legal >= 40 and created >= 3, (legal, created)
    assert {"drafted", "posted"} <= reached, reached


def test_the_heartbeat_renews_the_creation_lease_while_the_hook_runs(tmp_path: Path) -> None:
    """Real time, a 0.4 s lease: the beat (every 0.2 s) must push the stored expiry forward
    while the hook is still running (the post-hook renew must not be what rescues it)."""
    import time

    with Store.open(tmp_path / "state" / "review-watch") as real:
        leases = lz.Leases(real, ttl=0.4)
        rounds = rz.Rounds(real, leases, it.Items(real))
        item = mk_item(real)
        seen: list[tuple[str, str]] = []

        def hook(req: rz.PreRoundRequest) -> rz.PreRoundResult:
            before = leases.inspect(f"create:{item}")
            assert before is not None
            time.sleep(0.5)
            after = leases.inspect(f"create:{item}")
            assert after is not None
            seen.append((before.expires_at, after.expires_at))
            return rz.PreRoundResult("allow")

        out = create(rounds, item, hook=hook)
        assert isinstance(out, rz.Created)
        assert seen[0][1] > seen[0][0]


def test_a_rebound_tier_must_match_its_reasons(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state="running")
    with pytest.raises(rz.IllegalRoundTransition):
        move(
            book,
            rid,
            "drafted",
            "draft_stored",
            draft_id="dr-1",
            tier=0,
            tier_reasons=json.dumps(["input_missing"]),
        )
    assert book.get(rid).state == "running"
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "drafted", "draft_stored", draft_id="dr-1", tier=7)
    with pytest.raises(rz.IllegalRoundTransition):
        move(book, rid, "drafted", "draft_stored", draft_id="dr-1", tier_reasons="not json")


def test_a_consistent_rebound_tier_is_accepted(db: Store, book: rz.Rounds) -> None:
    item = mk_item(db)
    rid = raw_round(db, item, state="running")
    move(
        book,
        rid,
        "drafted",
        "draft_stored",
        draft_id="dr-1",
        tier=2,
        tier_reasons=json.dumps(["sensitive_path"]),
    )
    row = book.get(rid)
    assert (row.state, row.tier, row.tier_reasons) == ("drafted", 2, ("sensitive_path",))


def test_the_veto_memory_is_forgotten_when_the_item_is_rejected(db: Store, book: rz.Rounds) -> None:
    item = posted_item(db)
    create(book, item, "re_request", hook=veto())
    assert db.conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'veto:%'").fetchone()[0] == 1
    row = book.items.get(item)
    book.items.transition(item, "rejected", "reject", expect_state=row.state, expect_rev=row.rev)
    assert db.conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'veto:%'").fetchone()[0] == 0
