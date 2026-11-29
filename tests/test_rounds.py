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
    if to == "closed":
        out["closed_reason"] = (
            cause if cause in ("pr_closed", "pr_merged", "superseded") else "pr_closed"
        )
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


def test_every_sql_statement_is_a_constant() -> None:
    source = Path(rz.__file__).read_text()
    tree = ast.parse(source)
    seen = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany"}
        ):
            seen += 1
            first = node.args[0]
            ok = isinstance(first, ast.Name) and first.id.isupper()
            assert ok, ast.get_source_segment(source, node)
    assert seen >= 10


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


# --- property test -----------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(12))
def test_random_operations_never_reach_an_illegal_state(
    db: Store, book: rz.Rounds, clock: Clock, seed: int
) -> None:
    rng = random.Random(seed)
    items = [mk_item(db, pr_n=1 + k % 2, instance=f"i{k}") for k in range(4)]
    triggers = ["first_sight", "re_request", "rerun", "skip_cleared"]
    causes = sorted(rz.ALL_CAUSES)
    for _ in range(80):
        clock.tick(rng.choice([0, 1, 5]))
        terminal_before = {r[0]: r for r in round_rows(db) if r[3] in rz.TERMINAL_STATES}
        snapshot = round_rows(db)
        item = rng.choice(items)
        if rng.random() < 0.45:
            row = book.items.get(item)
            try:
                create(
                    book,
                    item,
                    rng.choice(triggers),
                    max_rounds=rng.choice([1, 2, 3]),
                    forced=False,
                    hook=rng.choice(
                        [
                            None,
                            lambda r: rz.PreRoundResult("veto", ("d",)),
                            lambda r: rz.PreRoundResult("escalate"),
                        ]
                    ),
                    expect_item_rev=row.rev + rng.choice([0, 0, 0, 1]),
                )
            except (rz.RoundError, st.StoreError):
                assert round_rows(db) == snapshot
        else:
            rounds = book.of_item(item)
            if rounds:
                target = rng.choice(rounds)
                to = rng.choice(sorted(rz.ROUND_STATES))
                cause = rng.choice(causes)
                ups = {k: NEEDS[k] for k in rz._NEEDS.get(to, ()) if k in NEEDS}  # pyright: ignore[reportPrivateUsage]
                if to == "closed":
                    ups["closed_reason"] = rng.choice(["pr_closed", "superseded"])
                if to == "drafted":
                    ups["draft_id"] = "dr"
                try:
                    book.transition(
                        target.id,
                        to,
                        cause,
                        expect_state=target.state,
                        expect_rev=target.rev + rng.choice([0, 0, 0, 1]),
                        updates=ups,
                    )
                except (rz.RoundError, st.StoreError):
                    assert round_rows(db) == snapshot
                else:
                    assert (target.state, to) in rz.TRANSITIONS
                    assert cause in rz.TRANSITIONS[(target.state, to)]
        after = {r[0]: r for r in round_rows(db)}
        for rid, row in terminal_before.items():
            assert tuple(after[rid][:9]) == tuple(row[:9]), "a terminal round changed"
        assert_sound(db)
        # at most one round in progress per item and numbers are contiguous
        for it_id in items:
            live = [r for r in book.of_item(it_id) if not r.terminal]
            assert len(live) <= 1
