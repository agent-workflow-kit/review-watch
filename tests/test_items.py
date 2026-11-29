"""Items: keys, instances, the state machine, the writer API and the snapshot builders (#15)."""

from __future__ import annotations

import ast
import itertools
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_watch import items as it
from review_watch import snapshots
from review_watch import store as st
from review_watch.store import Store
from tests.items_fixtures import (
    GH,
    GL,
    SHA,
    SHA2,
    T0,
    T1,
    T2,
    candidate,
    config,
    doc,
    identity,
    insert_item,
    request,
    row_for,
    taken,
)

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).parent / "items_worker.py"
RACE_WORKER = Path(__file__).parent / "items_race_worker.py"
ME = identity()
GLME = identity(GL, "11")
EPOCH0 = 1_800_000_000.0


class Clock:
    """A settable wall clock: stored timestamps and epoch seconds move together."""

    def __init__(self) -> None:
        self.now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=UTC)

    def ts(self) -> str:
        return st.format_utc(self.now)

    def epoch(self) -> float:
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
def book(db: Store, clock: Clock) -> it.Items:
    return it.Items(db, clock=clock.ts, epoch=clock.epoch)


def rows(book: it.Items) -> list[it.ItemRow]:
    return book.all_rows()


def only(book: it.Items) -> it.ItemRow:
    got = rows(book)
    assert len(got) == 1, got
    return got[0]


def add_round(db: Store, item_id: str, n: int = 1, state: str = "queued", **cols: Any) -> str:
    rid = f"{item_id}#{n}"
    db.conn.execute(
        "INSERT INTO rounds (id, item_id, n, state, created_at, updated_at, posted_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (rid, item_id, n, state, T0, T0, cols.get("posted_at")),
    )
    return rid


def go(book: it.Items, item_id: str, to: str, cause: str, **kw: Any) -> it.Change:
    """``transition`` with the compare-and-set read just now (the keywords are required)."""
    row = book.get(item_id)
    kw.setdefault("expect_state", row.state)
    kw.setdefault("expect_rev", row.rev)
    return book.transition(item_id, to, cause, **kw)


def post(book: it.Items, item_id: str) -> it.Change:
    row = book.get(item_id)
    return book.mark_posted(item_id, expect_state=row.state, expect_rev=row.rev)


def apply(book: it.Items, t: Any = None, who: Any = ME, cfg: Any = None, **kw: Any):
    return book.apply_snapshot(t or taken(), who, cfg or config(), **kw)


# --- migration ---------------------------------------------------------------------------------


def test_migration_two_adds_columns_and_meta(db: Store) -> None:
    assert db.schema_version() == st.latest_version() >= 2
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(items)")}
    assert {"rev", "last_snapshot_at", "posted_since_snapshot", "needs_snapshot"} <= cols
    assert {"request_seen_at"} <= cols
    pcols = {r[1] for r in db.conn.execute("PRAGMA table_info(prs)")}
    assert {"listed_updated_at", "last_failed_at"} <= pcols
    assert db.conn.execute("SELECT count(*) FROM meta").fetchone()[0] == 0


def test_migration_from_a_version_one_store_keeps_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "s" / "review-watch"
    with monkeypatch.context() as m:
        m.setattr(st, "MIGRATIONS", st.MIGRATIONS[:1])
        with Store.open(root) as old:
            old.conn.execute(
                "INSERT INTO items (id, pr_id, pr, repo, reviewer, instance, state, created_at,"
                " updated_at) VALUES ('rw-aaaaaaaa', 'PR_1', 'h.example/g/p#1', 'h.example/g/p',"
                " 'h.example/1', NULL, 'open', ?, ?)",
                (T0.replace("Z", ".000000Z"),) * 2,
            )
    for _ in range(2):  # and again: idempotent
        with Store.open(root) as new:
            row = new.conn.execute("SELECT rev, needs_snapshot FROM items").fetchone()
            assert tuple(row) == (0, 0)


# --- grammar and hostile input -----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "a b", "x" * 129, "../etc", "a\nb", "-", "é", "a..b", None, 5])
def test_bad_pr_id_is_refused(book: it.Items, bad: Any) -> None:
    c = candidate(pr_id=bad)
    with pytest.raises(st.StoreInputError):
        apply(book, taken(cand=c))
    assert rows(book) == []


@pytest.mark.parametrize("bad", ["", "a b", "x" * 129, "a\nb", "é", 7])
def test_bad_instance_is_refused_and_creates_nothing(book: it.Items, bad: Any) -> None:
    from review_watch.sanitize import LowerContractMismatch

    d = doc(requests=[request(bad)])
    with pytest.raises(LowerContractMismatch):
        apply(book, taken(d))
    assert rows(book) == []


def test_reviewer_key_is_host_prefixed_identity_key(book: it.Items) -> None:
    apply(book)
    assert only(book).reviewer == "github.com/9000" == ME.key


@pytest.mark.parametrize("account", ["", "a b", "x" * 200, "a\nb"])
def test_bad_reviewer_identity_is_refused(book: it.Items, account: str) -> None:
    bad = identity(account_id=account)
    with pytest.raises(st.StoreInputError):
        apply(book, who=bad)


# --- item keys and instances -------------------------------------------------------------------


def test_new_instance_is_a_new_item_and_a_new_head_is_not(book: it.Items) -> None:
    apply(book, taken(doc(requests=[request("i1")])))
    apply(book, taken(doc(requests=[request("i1")]), candidate(head_sha=SHA2), head=SHA2))
    assert len(rows(book)) == 1
    apply(book, taken(doc(requests=[request("i1"), request("i2")])))
    assert sorted(r.instance or "" for r in rows(book)) == ["i1", "i2"]


def test_null_instance_starts_once(book: it.Items) -> None:
    for _ in range(3):
        apply(book, taken(doc(requests=[request(None)])))
    assert [r.instance for r in rows(book)] == [None]


def test_null_then_real_instance_is_one_item_when_request_is_old(book: it.Items) -> None:
    apply(book, taken(doc(requests=[request(None, requested_at=None)])))
    first = only(book)
    apply(book, taken(doc(requests=[request("i9", requested_at="2020-01-01T00:00:00Z")])))
    got = only(book)
    assert (got.id, got.instance) == (first.id, "i9")


def test_null_then_real_instance_with_later_request_is_a_new_item(
    book: it.Items, clock: Clock
) -> None:
    apply(book, taken(doc(requests=[request(None, requested_at=None)])))
    later = "2099-01-01T00:00:00Z"
    apply(book, taken(doc(requests=[request("i9", requested_at=later)])))
    assert len(rows(book)) == 2


def test_null_then_real_with_unparseable_request_time_is_a_new_item(book: it.Items) -> None:
    apply(book, taken(doc(requests=[request(None, requested_at=None)])))
    apply(book, taken(doc(requests=[request("i9", requested_at="soon")])))
    assert len(rows(book)) == 2


def test_real_then_null_is_the_same_item(book: it.Items) -> None:
    apply(book, taken(doc(requests=[request("i1")])))
    apply(book, taken(doc(requests=[request(None)])))
    assert len(rows(book)) == 1


def test_choose_item_several_null_items_prefers_newest_not_closed() -> None:
    def row(i: str, state: str) -> it.ItemRow:
        return row_for(id=f"rw-aaaaaaa{i}", instance=None, state=state)

    rs = [row("c", "closed"), row("b", "open"), row("a", "closed")]  # newest first
    assert it.choose_item(rs, None, None).item == rs[1]
    allclosed = [row("c", "closed"), row("a", "closed")]
    assert it.choose_item(allclosed, None, None).item == allclosed[0]


def test_incomplete_review_requests_create_no_item(book: it.Items) -> None:
    t = taken(incomplete=("review_requests",), complete=False)
    out = apply(book, t)
    assert rows(book) == []
    assert out.results[0].decision.outcome == "undecided"


def test_two_requests_of_mine_for_one_instance_are_undecided(book: it.Items) -> None:
    out = apply(book, taken(doc(requests=[request("i1"), request("i1")])))
    assert rows(book) == []
    assert out.results[0].decision.outcome == "undecided"


def test_team_requests_and_other_reviewers_are_not_mine(book: it.Items) -> None:
    d = doc(requests=[request("t", kind="team"), request("o", account_id="1"), request("m")])
    apply(book, taken(d))
    assert [r.instance for r in rows(book)] == ["m"]


def test_malformed_request_entry_creates_nothing_and_records_attempt(book: it.Items) -> None:
    d = doc(requests=[{"reviewer": "x"}])
    apply(book, taken(d))
    assert rows(book) == []


# --- the transition table ----------------------------------------------------------------------

STATES = ("open", "skipped", "posted", "rejected", "closed")
ALLOWED = {
    ("open", "skipped"): {"skip_rule"},
    ("skipped", "open"): {"skip_cleared", "rerun"},
    ("open", "posted"): {"round_posted"},
    ("posted", "open"): {"re_request", "rerun"},
    ("open", "rejected"): {"reject"},
    ("posted", "rejected"): {"reject"},
    ("skipped", "rejected"): {"reject"},
    ("rejected", "open"): {"rerun"},
    ("open", "closed"): {"pr_closed", "pr_merged"},
    ("skipped", "closed"): {"pr_closed", "pr_merged"},
    ("posted", "closed"): {"pr_closed", "pr_merged"},
    ("rejected", "closed"): {"pr_closed", "pr_merged"},
    ("closed", "open"): {"reopened"},
}
ALL_CAUSES = sorted({c for v in ALLOWED.values() for c in v})


def make_item(
    book: it.Items, db: Store, state: str, *, reason: str = "draft", rounds: str = ""
) -> str:
    """An item in ``state`` with the rounds its invariants need (``rounds`` overrides)."""
    cand = candidate(n=random.randrange(10_000, 99_999))
    skip = reason if state == "skipped" else None
    item_id = insert_item(
        book.conn,
        pr_id=cand.pr_id,
        pr=cand.pr,
        repo=cand.repo,
        reviewer=ME.key,
        state=state,
        skip_reason=skip,
    )
    if state == "posted" and rounds == "":
        add_round(db, item_id, 1, "posted", posted_at="2026-10-02T09:00:00.000000Z")
    return item_id


def test_transition_table_matches_the_interface() -> None:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("### Item transitions", 1)[1].split("\n\n", 2)[1]
    pairs: set[tuple[str, str]] = set()
    for line in section.splitlines():
        if not (line.startswith("| `") or line.startswith("| any state")):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        froms = re.findall(r"`([a-z]+)`", cells[0]) if "any state" not in cells[0] else list(STATES)
        for f in froms:
            for to in re.findall(r"`([a-z]+)`", cells[1]):
                if f != to:
                    pairs.add((f, to))
    assert pairs == set(ALLOWED)
    assert set(it.TRANSITIONS) == set(ALLOWED)
    assert {k: set(v) for k, v in it.TRANSITIONS.items()} == ALLOWED


@pytest.mark.parametrize("frm,to", [p for p in itertools.product(STATES, STATES)])
def test_every_state_pair_is_allowed_or_refused(
    book: it.Items, db: Store, frm: str, to: str
) -> None:
    allowed = ALLOWED.get((frm, to), set())
    for cause in ALL_CAUSES:
        item = make_item(book, db, frm)
        before = book.get(item)
        if frm == to or cause not in allowed:
            with pytest.raises(it.IllegalTransition):
                go(book, item, to, cause, **extra(to, cause, db, item))
            assert book.get(item) == before  # nothing changed
            continue
        prepare_preconditions(db, item, frm, to, cause)
        change = go(book, item, to, cause, **extra(to, cause, db, item))
        got = book.get(item)
        assert (change.from_state, change.to_state, change.cause) == (frm, to, cause)
        assert got.state == to and got.rev == before.rev + 1
        assert (got.skip_reason is not None) == (to == "skipped")


def extra(to: str, cause: str, db: Store, item: str) -> dict[str, Any]:
    return {"reason": "draft"} if to == "skipped" else {}


def prepare_preconditions(db: Store, item: str, frm: str, to: str, cause: str) -> None:
    if (frm, to) == ("posted", "open"):
        add_round(db, item, 2, "queued")
    if (frm, to) == ("open", "posted"):
        add_round(db, item, 1, "posted")


def test_terminal_closed_is_immutable_except_reopen(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "closed")
    for to in ("skipped", "posted", "rejected", "closed"):
        with pytest.raises(it.IllegalTransition):
            go(book, item, to, "reopened", reason="draft")
    for cause in ("rerun", "skip_cleared", "re_request", "pr_closed"):
        with pytest.raises(it.IllegalTransition):
            go(book, item, "open", cause)
    go(book, item, "open", "reopened")
    assert book.get(item).state == "open"


@pytest.mark.parametrize("reason", ["bot_author", "bot_unknown", "own_pr"])
def test_permanent_skip_cannot_be_cleared_rejected_or_rerun(
    book: it.Items, db: Store, reason: str
) -> None:
    item = make_item(book, db, "skipped", reason=reason)
    for to, cause in (("open", "skip_cleared"), ("open", "rerun"), ("rejected", "reject")):
        with pytest.raises(it.IllegalTransition):
            go(book, item, to, cause)
    go(book, item, "closed", "pr_closed")  # closing is always allowed


def test_unknown_skip_reason_is_refused(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "open")
    with pytest.raises(it.IllegalTransition):
        go(book, item, "skipped", "skip_rule", reason="nonsense")
    with pytest.raises(it.IllegalTransition):
        go(book, item, "skipped", "skip_rule")  # reason required
    with pytest.raises(it.IllegalTransition):
        go(book, item, "open", "skip_cleared", reason="draft")  # reason only for skipped


def test_skip_requires_no_round_and_reject_requires_no_active_round(
    book: it.Items, db: Store
) -> None:
    item = make_item(book, db, "open")
    add_round(db, item, 1, "failed")
    with pytest.raises(it.IllegalTransition):
        go(book, item, "skipped", "skip_rule", reason="draft")
    other = make_item(book, db, "open")
    add_round(db, other, 1, "drafted")
    with pytest.raises(it.ActiveRound):
        go(book, other, "rejected", "reject")
    assert book.get(other).state == "open"


def test_posted_needs_a_posted_latest_round_and_no_active_round(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "open")
    with pytest.raises(it.IllegalTransition):
        go(book, item, "posted", "round_posted")  # no round at all
    add_round(db, item, 1, "posted")
    go(book, item, "posted", "round_posted")
    assert book.get(item).posted_since_snapshot is True
    other = make_item(book, db, "open")
    add_round(db, other, 1, "posted")
    add_round(db, other, 2, "drafted")
    with pytest.raises(it.IllegalTransition):
        go(book, other, "posted", "round_posted")


def test_posted_to_open_needs_the_new_round_first(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "posted")
    with pytest.raises(it.IllegalTransition):
        go(book, item, "open", "re_request")
    add_round(db, item, 2, "queued")
    go(book, item, "open", "re_request")


def test_closing_closes_non_terminal_rounds_and_keeps_terminal_ones(
    book: it.Items, db: Store
) -> None:
    item = make_item(book, db, "open")
    add_round(db, item, 1, "failed")
    rid = add_round(db, item, 2, "posting")
    change = go(book, item, "closed", "pr_merged")
    assert [(c.round_id, c.from_state) for c in change.closed_rounds] == [(rid, "posting")]
    r1, r2 = (
        tuple(r)
        for r in db.conn.execute(
            "SELECT state, closed_reason, post_unconfirmed, rev FROM rounds ORDER BY n"
        )
    )
    assert r1[0] == "failed"
    assert r2 == ("closed", "pr_merged", 1, 1)


def test_expected_state_and_rev_are_compare_and_set(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "open")
    row = book.get(item)
    with pytest.raises(it.ItemCasLost):
        book.transition(item, "closed", "pr_closed", expect_state="posted", expect_rev=row.rev)
    with pytest.raises(it.ItemCasLost):
        book.transition(item, "closed", "pr_closed", expect_state="open", expect_rev=row.rev + 5)
    book.transition(item, "closed", "pr_closed", expect_state="open", expect_rev=row.rev)
    with pytest.raises(it.ItemCasLost):  # the loser of a race re-reads and loses
        book.transition(item, "rejected", "reject", expect_state="open", expect_rev=row.rev)


def test_transition_of_a_missing_item_is_not_found(book: it.Items) -> None:
    with pytest.raises(st.RefNotFound):
        go(book, "rw-zzzzzzzz", "closed", "pr_closed", expect_state="open", expect_rev=0)
    with pytest.raises(st.StoreInputError):
        go(book, "nonsense", "closed", "pr_closed", expect_state="open", expect_rev=0)


def test_unknown_state_in_the_store_fails_closed(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "open")
    db.conn.execute("UPDATE items SET state = 'weird' WHERE id = ?", (item,))
    with pytest.raises(it.ItemStateUnknown):
        book.get(item)
    with pytest.raises(it.ItemStateUnknown):
        go(book, item, "closed", "pr_closed")
    pr_id = db.conn.execute("SELECT pr_id FROM items").fetchone()[0]
    with pytest.raises(it.ItemStateUnknown):
        book.known_prs(ME, [pr_id])
    with pytest.raises(st.StoreCorrupt):
        book.all_rows()


def test_transition_writes_item_state_event_and_bumps_time_monotonically(
    book: it.Items, db: Store, clock: Clock
) -> None:
    item = make_item(book, db, "open")
    go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=SHA)
    ev = db.list_events(item)[-1]
    assert ev.kind == "item_state"
    assert ev.data["from"] == "open" and ev.data["to"] == "skipped"
    assert ev.data["reason"] == "hook_veto" and ev.data["item"] == item
    assert book.get(item).vetoed_head == SHA
    stamp = book.get(item).updated_at
    clock.tick(-3600)  # the clock stepped back
    go(book, item, "open", "rerun")
    got = book.get(item)
    assert got.updated_at >= stamp and got.vetoed_head is None


# --- applying a snapshot ----------------------------------------------------------------------


def test_open_decision_creates_an_open_item_with_listing_values(book: it.Items) -> None:
    out = apply(book)
    row = only(book)
    assert (row.state, row.skip_reason, row.instance) == ("open", None, "i1")
    assert row.id.startswith("rw-") and len(row.id) == 11
    assert out.results[0].created and out.results[0].changes[0].to_state == "open"
    pr = book.conn.execute("SELECT listed_head, draft, listed_updated_at FROM prs").fetchone()
    assert tuple(pr) == (SHA, 0, T0)


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda d: d.update(author={"id": "1001", "login": "a", "is_bot": True}), "bot_author"),
        (lambda d: d.update(author={"id": "9000", "login": "a", "is_bot": False}), "own_pr"),
        (lambda d: d.update(author_association="NONE"), "author_external"),
    ],
)
def test_skip_decision_is_stored_as_skipped_with_reason(
    book: it.Items, mutate: Any, reason: str
) -> None:
    d = doc()
    mutate(d)
    c = candidate()
    if reason == "own_pr":
        c = candidate(author_id="9000")
    if reason == "bot_author":
        c = candidate(author_is_bot=True)
    apply(book, taken(d, c))
    row = only(book)
    assert (row.state, row.skip_reason) == ("skipped", reason)


def test_draft_skip_clears_when_ready_with_skip_cleared(book: it.Items) -> None:
    draft_c = candidate(draft=True)
    apply(book, taken(doc(draft=True), draft_c, draft=True))
    assert only(book).skip_reason == "draft"
    out = apply(book, taken(doc(), candidate(updated_at=T1), updated=T1))
    assert only(book).state == "open"
    assert out.results[0].skip_cleared is True


def test_skip_reason_can_change_between_non_permanent_reasons(book: it.Items) -> None:
    apply(book, taken(doc(draft=True), candidate(draft=True), draft=True))
    apply(book, taken(doc(author_association="NONE"), candidate(updated_at=T1), updated=T1))
    assert only(book).skip_reason == "author_external"


def test_undecided_new_candidate_creates_no_item_and_marks_failure(
    book: it.Items, clock: Clock
) -> None:
    out = apply(book, taken(doc(draft=True), candidate(draft=False), draft=None, head=SHA2))
    assert rows(book) == []
    assert out.results[0].decision.outcome == "undecided"
    known = book.known_prs(ME, ["PR_7"])["PR_7"]
    assert known.items == () and known.last_failed_at == clock.epoch()


def test_undecided_existing_item_records_attempt_and_listing_values(
    book: it.Items, clock: Clock
) -> None:
    apply(book)
    clock.tick(100)
    stale = taken(doc(), candidate(head_sha=SHA2, updated_at=T2), head=SHA, updated=T0)
    out = apply(book, stale)
    assert out.results[0].decision.outcome == "undecided"
    row = only(book)
    assert row.state == "open" and row.last_snapshot_at == clock.epoch()
    known = book.known_prs(ME, ["PR_7"])["PR_7"]
    assert (known.listed_head, known.listed_updated_at) == (
        SHA2,
        T2,
    )  # the LISTING, not the snapshot


def test_listing_values_not_snapshot_values_when_head_moved(book: it.Items) -> None:
    apply(book, taken(doc(), candidate(head_sha=SHA2), head=SHA2))
    # the snapshot saw a newer head (SHA2) than this listing (SHA): the LISTING is stored
    apply(book, taken(doc(), candidate(head_sha=SHA, updated_at=T1), head=SHA2, updated=T1))
    known = book.known_prs(ME, ["PR_7"])
    assert known["PR_7"].listed_head == SHA
    sel = snapshots.select(
        GH, [candidate(head_sha=SHA2)], known, budget=5, recheck_interval=3600, now=EPOCH0
    )
    assert [p.klass for p in sel.selected] == ["changed"]  # the next listing differs: one more


def test_item_with_a_round_is_never_skipped(book: it.Items, db: Store) -> None:
    apply(book)
    item = only(book).id
    add_round(db, item, 1, "drafted")
    out = apply(book, taken(doc(draft=True), candidate(draft=True, updated_at=T1), draft=True))
    assert only(book).state == "open" and out.results[0].changes == ()
    # and even a permanent skip decision changes nothing
    apply(book, taken(doc(), candidate(author_is_bot=True, updated_at=T2), updated=T2))
    assert only(book).state == "open"


def test_hook_veto_survives_open_until_a_new_head(book: it.Items, db: Store) -> None:
    apply(book)
    item = only(book).id
    go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=SHA)
    apply(book, taken(doc(), candidate(updated_at=T1), updated=T1))
    assert only(book).skip_reason == "hook_veto"  # open never clears a veto
    apply(book, taken(doc(), candidate(head_sha=SHA2, updated_at=T2), head=SHA2, updated=T2))
    assert only(book).state == "open"  # a push re-asks


def test_permanent_skip_is_never_changed_by_a_later_decision(book: it.Items) -> None:
    apply(book, taken(doc(), candidate(author_is_bot=True)))
    assert only(book).skip_reason == "bot_author"
    apply(book, taken(doc(), candidate(updated_at=T1), updated=T1))
    assert only(book).skip_reason == "bot_author"


def test_rejected_and_posted_items_ignore_open_and_skip_decisions(
    book: it.Items, db: Store
) -> None:
    apply(book)
    item = only(book).id
    go(book, item, "rejected", "reject")
    apply(book, taken(doc(draft=True), candidate(draft=True, updated_at=T1), draft=True))
    assert only(book).state == "rejected"


def test_apply_is_idempotent(book: it.Items, db: Store) -> None:
    t = taken()
    apply(book, t)
    snap1 = [
        tuple(r) for r in db.conn.execute("SELECT id, state, skip_reason, rev, instance FROM items")
    ]
    ev1 = db.conn.execute("SELECT count(*) FROM events").fetchone()[0]
    for _ in range(3):
        out = apply(book, t)
        assert all(not r.created and r.changes == () for r in out.results)
    snap2 = [
        tuple(r) for r in db.conn.execute("SELECT id, state, skip_reason, rev, instance FROM items")
    ]
    assert snap1 == snap2
    assert db.conn.execute("SELECT count(*) FROM events").fetchone()[0] == ev1


def test_snapshot_clears_bookkeeping_flags_and_records_time(
    book: it.Items, db: Store, clock: Clock
) -> None:
    apply(book)
    item = only(book).id
    db.conn.execute("UPDATE items SET posted_since_snapshot = 1, needs_snapshot = 1")
    clock.tick(5)
    apply(book)
    row = book.get(item)
    assert not row.posted_since_snapshot and not row.needs_snapshot
    assert row.last_snapshot_at == clock.epoch()


def test_renamed_repo_updates_items_and_logs_item_renamed(book: it.Items, db: Store) -> None:
    from review_watch.discover import Scope

    apply(book)
    item = only(book).id
    new_repo = f"{GH}/acme/gadgets"
    t = taken(doc(), candidate(), pr=f"{new_repo}#7", repo=new_repo)
    out = apply(book, t, scope=Scope.from_globs(["github.com/acme/*"], []))
    row = book.get(item)
    assert (row.repo, row.pr) == (new_repo, f"{new_repo}#7")
    assert [r.previous_repo for r in out.renames] == [f"{GH}/acme/widgets"]
    ev = [e for e in db.list_events(item) if e.kind == "item_renamed"]
    assert ev[0].data["repo"] == new_repo and ev[0].data["previous_repo"] == f"{GH}/acme/widgets"


def test_renamed_snapshot_without_a_scope_is_refused(book: it.Items) -> None:
    apply(book)
    new_repo = f"{GH}/acme/gadgets"
    with pytest.raises(st.StoreInputError):
        apply(book, taken(doc(), candidate(), pr=f"{new_repo}#7", repo=new_repo))
    assert only(book).repo == f"{GH}/acme/widgets"


def test_renamed_out_of_scope_is_filtered(book: it.Items) -> None:
    from review_watch.discover import Scope

    scope = Scope.from_globs(["github.com/acme/widgets"], [])
    apply(book, scope=scope)
    new_repo = f"{GH}/other/gadgets"
    out = apply(book, taken(doc(), candidate(), pr=f"{new_repo}#7", repo=new_repo), scope=scope)
    assert out.filtered and only(book).repo == f"{GH}/acme/widgets"


def test_snapshot_for_another_pr_or_host_is_refused(book: it.Items) -> None:
    from review_watch.sanitize import LowerContractMismatch

    t = taken()
    other = taken(doc(), candidate(), host=GH)
    bad = snapshots.Taken(
        pick=t.pick, snapshot=type(t.snapshot)(**{**t.snapshot.__dict__, "pr_id": "OTHER"})
    )
    with pytest.raises(LowerContractMismatch):
        apply(book, bad)
    with pytest.raises(st.StoreInputError):
        apply(book, other, who=GLME)
    assert rows(book) == []


def test_snapshot_that_says_closed_does_not_close_items(book: it.Items) -> None:
    apply(book)
    apply(book, taken(state="merged"))
    assert only(book).state == "open"  # only a show read closes: a lagging snapshot is no proof


def test_reopen_on_a_listed_open_pr_without_a_round(book: it.Items, db: Store) -> None:
    apply(book, taken(doc(requests=[request(None)])))
    item = only(book).id
    book.close_pr("PR_7", "merged")
    assert only(book).state == "closed"
    out = apply(book, taken(doc(requests=[request(None)]), candidate(updated_at=T1), updated=T1))
    got = only(book)
    assert (got.id, got.state) == (item, "open")
    assert out.results[0].reopened
    assert db.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 0


def test_closed_pr_with_a_round_reopens_without_a_new_round(book: it.Items, db: Store) -> None:
    apply(book)
    item = only(book).id
    add_round(db, item, 1, "drafted")
    book.close_pr("PR_7", "closed")
    assert db.conn.execute("SELECT state FROM rounds").fetchone()[0] == "closed"
    apply(book, taken(doc(), candidate(updated_at=T1), updated=T1))
    assert only(book).state == "open"
    assert db.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 1


# --- re-requests ------------------------------------------------------------------------------


def posted_item(book: it.Items, db: Store, who: Any = ME, *, posted_at: str, **kw: Any) -> str:
    item = insert_item(
        book.conn,
        pr_id="PR_7",
        pr=f"{who.host}/acme/widgets#7",
        repo=f"{who.host}/acme/widgets",
        reviewer=who.key,
        state="posted",
        instance=kw.get("instance"),
        request_state=kw.get("request_state"),
        request_seen_at=kw.get("request_seen_at"),
    )
    add_round(db, item, 1, "posted", posted_at=posted_at)
    return item


def test_github_listed_again_after_posting_is_a_re_request(book: it.Items, db: Store) -> None:
    posted_item(book, db, posted_at="2026-10-02T09:00:00.000000Z")
    fresh = request(None, requested_at="2026-10-02T09:30:00Z")
    out = apply(book, taken(doc(requests=[fresh])))
    assert out.results[0].re_request is True
    assert only(book).state == "posted"  # the round comes first (#21)


@pytest.mark.parametrize("at", [None, "2026-10-02T08:00:00Z", "garbage"])
def test_github_request_older_than_the_post_or_unreadable_is_not_a_re_request(
    book: it.Items, db: Store, at: str | None
) -> None:
    posted_item(book, db, posted_at="2026-10-02T09:00:00.000000Z")
    out = apply(book, taken(doc(requests=[request(None, requested_at=at)])))
    assert out.results[0].re_request is False


def test_github_changed_instance_is_a_new_item_not_a_re_request(book: it.Items, db: Store) -> None:
    posted_item(book, db, posted_at="2026-10-02T09:00:00.000000Z", instance="i1")
    fresh = request("i2", requested_at="2026-10-02T09:30:00Z")
    apply(book, taken(doc(requests=[fresh])))
    assert len(rows(book)) == 2


def test_gitlab_reviewed_then_outstanding_after_posting_is_a_re_request(
    book: it.Items, db: Store
) -> None:
    posted_item(
        book,
        db,
        GLME,
        posted_at="2026-10-02T09:00:00.000000Z",
        instance="i1",
        request_state="reviewed",
        request_seen_at="2026-10-02T09:10:00.000000Z",
    )
    c = candidate(host=GL)
    again = doc("gitlab", [request("i1", account_id="11", requested_at=None)])
    out = apply(book, taken(again, c, host=GL), who=GLME)
    assert out.results[0].re_request is True


def test_gitlab_state_seen_before_the_post_is_not_enough(book: it.Items, db: Store) -> None:
    posted_item(
        book,
        db,
        GLME,
        posted_at="2026-10-02T09:00:00.000000Z",
        instance="i1",
        request_state="reviewed",
        request_seen_at="2026-10-02T08:00:00.000000Z",
    )
    c = candidate(host=GL)
    again = doc("gitlab", [request("i1", account_id="11", requested_at=None)])
    out = apply(book, taken(again, c, host=GL), who=GLME)
    assert out.results[0].re_request is False


def test_gitlab_records_the_request_state_and_observation_time(
    book: it.Items, clock: Clock
) -> None:
    c = candidate(host=GL)
    reviewed = doc("gitlab", [request("i1", account_id="11", state="reviewed", requested_at=None)])
    apply(book, taken(reviewed, c, host=GL), who=GLME)
    row = only(book)
    assert row.state == "skipped" and row.skip_reason == "already_reviewed"
    assert row.request_state == "reviewed" and row.request_seen_at == clock.ts()


def test_gitlab_already_reviewed_turning_outstanding_is_skip_cleared(book: it.Items) -> None:
    c = candidate(host=GL)
    reviewed = doc("gitlab", [request("i1", account_id="11", state="reviewed", requested_at=None)])
    apply(book, taken(reviewed, c, host=GL), who=GLME)
    out_doc = doc("gitlab", [request("i1", account_id="11", requested_at=None)])
    c2 = candidate(host=GL, updated_at=T1)
    out = apply(book, taken(out_doc, c2, host=GL, updated=T1), who=GLME)
    assert only(book).state == "open"
    assert out.results[0].skip_cleared


# --- closing and the show reads ---------------------------------------------------------------


def test_failed_item_closes_when_its_pr_merges(book: it.Items, db: Store) -> None:
    apply(book)
    item = only(book).id
    add_round(db, item, 1, "failed")
    changes = book.record_pr_read("PR_7", "merged")
    assert [c.cause for c in changes] == ["pr_merged"]
    assert only(book).state == "closed"
    assert book.record_pr_read("PR_7", "merged") == []  # idempotent


def test_open_read_changes_no_state_and_clears_unreachable(book: it.Items, clock: Clock) -> None:
    apply(book)
    for _ in range(3):
        book.record_pr_read_failure("PR_7", "not_found")
    assert only(book).unreachable
    book.record_pr_read("PR_7", "open")
    row = only(book)
    assert not row.unreachable and row.not_found_count == 0 and row.state == "open"


@pytest.mark.parametrize("code", ["not_found", "permission_denied"])
def test_three_failures_in_a_row_set_unreachable_never_a_state_change(
    book: it.Items, code: str
) -> None:
    apply(book)
    for expected in (False, False, True):
        book.record_pr_read_failure("PR_7", code)
        assert only(book).unreachable is expected
    assert only(book).state == "open"


def test_other_failure_codes_only_stamp_the_attempt(book: it.Items, clock: Clock) -> None:
    apply(book)
    before = only(book)
    clock.tick(60)
    for code in ("rate_limited", "upstream_error", "network_error", "lower_contract_mismatch"):
        book.record_pr_read_failure("PR_7", code)
    after = only(book)
    assert (after.state, after.unreachable, after.not_found_count) == (
        before.state, before.unreachable, before.not_found_count,
    )  # fmt: skip
    assert after.last_checked_at == clock.ts() != before.last_checked_at


def test_a_failed_read_makes_the_item_not_due_again_until_the_interval(
    book: it.Items, clock: Clock
) -> None:
    apply(book)
    clock.tick(3601)
    assert [pr for pr, _ in book.unlisted_checks(ME, listed=[], recheck_interval=3600.0)] == [
        "PR_7"
    ]
    book.record_pr_read_failure("PR_7", "upstream_error")
    assert book.unlisted_checks(ME, listed=[], recheck_interval=3600.0) == []
    clock.tick(3601)
    assert [pr for pr, _ in book.unlisted_checks(ME, listed=[], recheck_interval=3600.0)] == [
        "PR_7"
    ]


def test_listing_clears_unreachable_and_renames(book: it.Items) -> None:
    apply(book)
    for _ in range(3):
        book.record_pr_read_failure("PR_7", "not_found")
    new_repo = f"{GH}/acme/gadgets"
    ren = book.record_listing(ME, [candidate(repo="acme/gadgets")])
    row = only(book)
    assert not row.unreachable and row.repo == new_repo and len(ren) == 1


def test_listing_creates_nothing(book: it.Items) -> None:
    book.record_listing(ME, [candidate(n=i) for i in range(1, 50)])
    assert rows(book) == []
    assert book.conn.execute("SELECT count(*) FROM prs").fetchone()[0] == 0


def test_unlisted_checks_follow_the_documented_intervals(
    book: it.Items, db: Store, clock: Clock
) -> None:
    for n in (1, 2, 3, 4):
        apply(book, taken(doc(), candidate(n=n)))
    ids = {r.pr_id: r.id for r in rows(book)}
    add_round(db, ids["PR_2"], 1, "drafted")  # a round in flight: read by step 8, not here
    go(book, ids["PR_3"], "rejected", "reject")
    clock.tick(25 * 3600)
    due = {pr for pr, _ in book.unlisted_checks(ME, listed={"PR_4"}, recheck_interval=3600)}
    assert due == {"PR_1", "PR_3"}  # never checked: both due
    book.record_pr_read("PR_1", "open")
    book.record_pr_read("PR_3", "open")
    clock.tick(3601)
    due = {pr for pr, _ in book.unlisted_checks(ME, listed={"PR_4"}, recheck_interval=3600)}
    assert due == {"PR_1"}  # the rejected one waits 24 hours
    clock.tick(24 * 3600)
    due = {pr for pr, _ in book.unlisted_checks(ME, listed={"PR_4"}, recheck_interval=3600)}
    assert due == {"PR_1", "PR_3"}


# --- builders for snapshot selection ----------------------------------------------------------


def test_known_prs_builds_what_select_reads(book: it.Items, db: Store, clock: Clock) -> None:
    apply(book)
    row = only(book)
    known = book.known_prs(ME, ["PR_7", "PR_missing"])
    assert set(known) == {"PR_7"}
    k = known["PR_7"]
    assert k.items == (
        snapshots.KnownItem(state="open", has_open_round=False, last_snapshot_at=clock.epoch()),
    )
    assert (k.listed_head, k.listed_draft, k.listed_updated_at) == (SHA, False, T0)
    add_round(db, row.id, 1, "queued")
    assert book.known_prs(ME, ["PR_7"])["PR_7"].items[0].has_open_round


def test_known_prs_only_this_reviewer(book: it.Items) -> None:
    apply(book)
    other = book.known_prs(identity(account_id="1"), ["PR_7"])
    assert other["PR_7"].items == ()  # the listing values are per PR; the items are mine


def test_known_prs_handles_more_than_a_thousand_prs(book: it.Items) -> None:
    for n in range(1200):
        insert_item(
            book.conn,
            pr_id=f"PR_{n}",
            pr=f"{GH}/a/b#{n + 1}",
            repo=f"{GH}/a/b",
            reviewer=ME.key,
            state="open",
        )
    got = book.known_prs(ME, [f"PR_{n}" for n in range(1200)])
    assert len(got) == 1200


def test_selection_classes_follow_the_stored_flags(book: it.Items, db: Store, clock: Clock) -> None:
    apply(book)
    item = only(book).id
    cand = candidate()

    def klass() -> str:
        sel = snapshots.select(
            GH,
            [cand],
            book.known_prs(ME, ["PR_7"]),
            budget=5,
            recheck_interval=3600,
            now=clock.epoch(),
        )
        return (sel.selected + sel.not_due + sel.permanent)[0].klass

    assert klass() == "not_due"
    db.conn.execute("UPDATE items SET needs_snapshot = 1")
    assert klass() == "changed"
    db.conn.execute("UPDATE items SET needs_snapshot = 0, posted_since_snapshot = 1")
    assert klass() == "changed"
    db.conn.execute("UPDATE items SET posted_since_snapshot = 0")
    clock.tick(3601)
    assert klass() == "recheck"
    go(book, item, "closed", "pr_closed")
    assert klass() == "changed"


def test_failed_snapshot_marks_the_pr_and_sorts_it_behind(book: it.Items, clock: Clock) -> None:
    book.record_snapshot_failure("PR_1")
    clock.tick(10)
    known = book.known_prs(ME, ["PR_1", "PR_2"])
    sel = snapshots.select(
        GH,
        [candidate(n=1), candidate(n=2)],
        known,
        budget=5,
        recheck_interval=3600,
        now=clock.epoch(),
    )
    assert [p.candidate.pr_id for p in sel.selected] == ["PR_2", "PR_1"]
    # a later successful snapshot clears the failure time
    apply(book, taken(doc(), candidate(n=1)))
    assert book.known_prs(ME, ["PR_1"])["PR_1"].last_failed_at is None


def test_mark_posted_sets_the_flag_the_snapshot_clears(book: it.Items, db: Store) -> None:
    apply(book)
    item = only(book).id
    add_round(db, item, 1, "posted", posted_at="2026-10-02T09:00:00.000000Z")
    post(book, item)
    assert book.known_prs(ME, ["PR_7"])["PR_7"].items[0].posted_since_snapshot
    assert only(book).state == "posted"
    apply(book)
    assert not book.known_prs(ME, ["PR_7"])["PR_7"].items[0].posted_since_snapshot


# --- the trust fingerprint --------------------------------------------------------------------


def test_fingerprint_change_flags_author_external_items_only(book: it.Items) -> None:
    apply(book, taken(doc(author_association="NONE"), candidate(n=1)))
    apply(book, taken(doc(), candidate(n=2)))
    apply(book, taken(doc(draft=True), candidate(n=3, draft=True), draft=True))
    assert book.sync_trust_fingerprint("fp1") == 1  # first sight: flags the external one
    assert {r.pr_id: r.needs_snapshot for r in rows(book)} == {
        "PR_1": True,
        "PR_2": False,
        "PR_3": False,
    }
    assert book.sync_trust_fingerprint("fp1") == 0  # same fingerprint: nothing
    # a snapshot of that item clears only its own flag
    apply(book, taken(doc(author_association="NONE"), candidate(n=1)))
    assert not any(r.needs_snapshot for r in rows(book))
    assert book.sync_trust_fingerprint("fp2") == 1
    assert book.trust_fingerprint() == "fp2"


def test_fingerprint_is_stored_last_in_one_transaction(book: it.Items, db: Store) -> None:
    apply(book, taken(doc(author_association="NONE")))
    db.conn.execute("CREATE TRIGGER boom BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT, 'x'); END")
    book.sync_trust_fingerprint("fp1")  # insert, not update: fine
    db.conn.execute("UPDATE items SET needs_snapshot = 0")
    with pytest.raises(sqlite3.DatabaseError):
        book.sync_trust_fingerprint("fp2")
    assert book.trust_fingerprint() == "fp1"
    assert not only(book).needs_snapshot  # the flagging rolled back with the failed store


@pytest.mark.parametrize("bad", ["", "x" * 300, 5, None])
def test_fingerprint_must_be_a_short_string(book: it.Items, bad: Any) -> None:
    with pytest.raises(st.StoreInputError):
        book.sync_trust_fingerprint(bad)


# --- round-safety invariants: random sequences ------------------------------------------------


def invariants(db: Store) -> list[str]:
    return it.invariant_violations(db)


def run_random(seed: int, db: Store, book: it.Items, clock: Clock, steps: int = 60) -> None:
    rnd = random.Random(seed)
    cfgs = [config(), config(external_authors="review")]
    for _ in range(steps):
        clock.tick(rnd.choice([1, 60, -30]))
        n = rnd.randrange(1, 4)
        op = rnd.choice(["snap", "snap", "snap", "read", "fail", "round", "human", "listing"])
        if op == "snap":
            inst = rnd.choice([None, "i1", "i2"])
            reqs = [request(inst, requested_at=rnd.choice([None, T0, T2, "x"]))]
            if rnd.random() < 0.2:
                reqs.append(request(rnd.choice([None, "i3"])))
            d = doc(requests=reqs, draft=rnd.random() < 0.2)
            d["author_association"] = rnd.choice(["MEMBER", "NONE"])
            c = candidate(
                n=n,
                draft=d["draft"],
                author_is_bot=rnd.random() < 0.1,
                head_sha=rnd.choice([SHA, SHA2]),
                updated_at=rnd.choice([T0, T1, T2]),
            )
            t = taken(
                d,
                c,
                head=rnd.choice([None, SHA2]),
                state=rnd.choice(["open", "open", "merged"]),
                incomplete=rnd.choice([(), (), ("reviews",), ("review_requests",)]),
            )
            book.apply_snapshot(t, ME, rnd.choice(cfgs))
        elif op == "read":
            book.record_pr_read(f"PR_{n}", rnd.choice(["open", "open", "merged", "closed"]))
        elif op == "fail":
            book.record_pr_read_failure(f"PR_{n}", rnd.choice(["not_found", "rate_limited"]))
            book.record_snapshot_failure(f"PR_{n}")
        elif op == "listing":
            book.record_listing(ME, [candidate(n=n)])
        elif op == "round":
            row = rnd.choice(book.all_rows() or [None])
            if row is not None and row.state in ("open", "posted"):
                latest = db.conn.execute(
                    "SELECT n, state FROM rounds WHERE item_id = ? ORDER BY n DESC LIMIT 1",
                    (row.id,),
                ).fetchone()
                if latest is None or latest[1] in ("posted", "failed", "rejected", "closed"):
                    nxt = 1 if latest is None else latest[0] + 1
                    choices = (
                        ["queued", "drafted"]
                        if row.state == "posted"
                        else ["queued", "drafted", "failed", "posted"]
                    )
                    state = rnd.choice(choices)
                    add_round(db, row.id, nxt, state, posted_at=clock.ts())
                    if state == "posted":
                        post(book, row.id)
                    elif row.state == "posted":
                        go(book, row.id, "open", "re_request")
        else:
            row = rnd.choice(book.all_rows() or [None])
            if row is not None:
                to, cause = rnd.choice(
                    [
                        ("rejected", "reject"),
                        ("open", "rerun"),
                        ("closed", "pr_closed"),
                        ("skipped", "skip_rule"),
                        ("open", "skip_cleared"),
                    ]
                )
                try:
                    go(book, row.id, to, cause, reason="hook_veto" if to == "skipped" else None)
                except (it.IllegalTransition, it.ActiveRound):
                    pass
        assert invariants(db) == [], (seed, invariants(db))


@pytest.mark.parametrize("seed", range(25))
def test_random_sequences_never_reach_an_illegal_state(
    seed: int, book: it.Items, db: Store, clock: Clock
) -> None:
    run_random(seed, db, book, clock)
    for r in book.all_rows():
        assert r.state in snapshots.ITEM_STATES


def test_invariant_checker_can_fail(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "skipped")
    add_round(db, item, 1, "queued")
    assert invariants(db) != []  # skipped with a round
    other = make_item(book, db, "posted", rounds="none")
    assert any(other in v for v in invariants(db))  # posted without a posted latest round


def test_updated_at_never_moves_back(book: it.Items, db: Store, clock: Clock) -> None:
    run_random(99, db, book, clock, steps=80)
    for r in book.all_rows():
        assert r.updated_at >= r.created_at


# --- concurrency with real processes ----------------------------------------------------------


def clean_env() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "HOME": os.environ["HOME"],
        "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
    }


def test_concurrent_pollers_create_one_item_per_key(tmp_path: Path) -> None:
    root = tmp_path / "shared" / "review-watch"
    Store.open(root).close()
    go = tmp_path / "go"
    outs = [tmp_path / f"out{i}.json" for i in range(6)]
    procs = [
        subprocess.Popen(
            [sys.executable, "-I", str(WORKER), str(root), str(go), str(o), "3"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=clean_env(),
        )
        for o in outs
    ]
    try:
        go.write_text("1")
        for p in procs:
            assert p.wait(timeout=120) == 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        for p in procs:
            p.wait(timeout=10)
    with Store.open(root, readonly=True) as store:
        got = [tuple(r) for r in store.conn.execute("SELECT pr_id, instance, state FROM items")]
        assert sorted(got) == [
            ("PR_1", None, "open"),
            ("PR_2", "i1", "open"),
            ("PR_3", "i1", "open"),
        ]
        assert it.invariant_violations(store) == []
    results = [json.loads(o.read_text()) for o in outs]
    assert all(r["ok"] for r in results)


# --- module hygiene ---------------------------------------------------------------------------


def _constant_definitions(tree: ast.Module) -> dict[str, ast.expr]:
    """Module-level ``NAME = <expr>`` (and ``NAME: T = <expr>``) definitions."""
    out: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name):
            out[target.id] = value
    return out


def _is_constant_sql(node: ast.expr, defs: dict[str, ast.expr], seen: frozenset[str]) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_constant_sql(node.left, defs, seen) and _is_constant_sql(node.right, defs, seen)
    if isinstance(node, ast.Name):
        return (
            node.id.isupper()
            and node.id in defs
            and node.id not in seen
            and _is_constant_sql(defs[node.id], defs, seen | {node.id})
        )
    return False


def test_every_sql_statement_in_items_is_a_constant() -> None:
    source = (Path(it.__file__)).read_text()
    tree = ast.parse(source)
    defs = _constant_definitions(tree)
    names = {"execute", "executemany", "executescript"}
    called: set[int] = set()
    seen = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in names
        ):
            called.add(id(node.func))
            seen += 1
            assert _is_constant_sql(node.args[0], defs, frozenset()), ast.get_source_segment(
                source, node
            )
    assert seen > 10
    for node in ast.walk(tree):  # `run = conn.execute; run(sql)` and friends are refused
        if isinstance(node, ast.Attribute) and node.attr in names:
            assert id(node) in called, ast.get_source_segment(source, node)


def test_the_constant_sql_check_resolves_names_and_rejects_aliases() -> None:
    tree = ast.parse('A = "x"\nB = A + "y"\nC = f"x{1}"\n')
    defs = _constant_definitions(tree)
    parse = lambda text: ast.parse(text, mode="eval").body  # noqa: E731
    assert _is_constant_sql(parse("B"), defs, frozenset())
    assert not _is_constant_sql(parse("C"), defs, frozenset())
    assert not _is_constant_sql(parse("D"), defs, frozenset())
    assert not _is_constant_sql(parse("sql"), defs, frozenset())


def test_items_module_does_not_import_subprocess() -> None:
    tree = ast.parse(Path(it.__file__).read_text())
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    assert "subprocess" not in mods


def test_open_without_round_lists_the_start_candidates(book: it.Items, db: Store) -> None:
    for n in (1, 2, 3):
        apply(book, taken(doc(), candidate(n=n)))
    by_pr = {r.pr_id: r.id for r in rows(book)}
    add_round(db, by_pr["PR_2"], 1, "queued")
    go(book, by_pr["PR_3"], "rejected", "reject")
    got = book.open_without_round(ME, ["PR_1", "PR_2", "PR_3", "PR_9"])
    assert [r.pr_id for r in got] == ["PR_1"]


# --- review round 1 ---------------------------------------------------------------------------


def closed_item(book: it.Items, **kw: Any) -> str:
    apply(book, taken(doc(requests=[request(None)]), **kw))
    item = only(book).id
    book.close_pr("PR_7", "closed")
    assert book.get(item).state == "closed"
    return item


@pytest.mark.parametrize(
    "variant,reason",
    [
        ("bot", "bot_author"),
        ("own", "own_pr"),
        ("draft", "draft"),
    ],
)
def test_reopen_applies_a_skip_decision_in_the_same_transaction(
    book: it.Items, db: Store, variant: str, reason: str
) -> None:
    item = closed_item(book)
    reqs = [request(None)]
    if variant == "bot":
        t = taken(doc(requests=reqs), candidate(author_is_bot=True, updated_at=T1), updated=T1)
    elif variant == "own":
        own = doc(requests=reqs)
        own["author"] = {"id": ME.account_id, "login": "someone", "is_bot": False}
        t = taken(own, candidate(author_id=ME.account_id, updated_at=T1), updated=T1)
    else:
        t = taken(
            doc(requests=reqs, draft=True), candidate(draft=True, updated_at=T1), updated=T1,
            draft=True,
        )  # fmt: skip
    out = apply(book, t)
    got = book.get(item)
    assert (got.state, got.skip_reason) == ("skipped", reason)
    assert book.open_without_round(ME, ["PR_7"]) == []
    steps = [(c.from_state, c.to_state) for c in out.results[0].changes]
    assert steps == [("closed", "open"), ("open", "skipped")]


def test_undecided_snapshot_does_not_reopen_a_closed_item(book: it.Items, clock: Clock) -> None:
    item = closed_item(book)
    clock.tick(5)
    t = taken(
        doc(requests=[request(None)]), candidate(updated_at=T1), updated=T1,
        incomplete=("review_requests",),
    )  # fmt: skip
    out = apply(book, t)
    got = book.get(item)
    assert got.state == "closed" and got.last_snapshot_at == clock.epoch()
    assert out.results[0].decision.outcome == "undecided" and not out.results[0].reopened
    assert book.open_without_round(ME, ["PR_7"]) == []


def test_no_request_of_mine_matches_no_item(book: it.Items) -> None:
    apply(book, taken(doc(requests=[request("i1")])))
    item = only(book).id
    book.close_pr("PR_7", "closed")
    for reqs in ([], [request("i1", account_id="1234")], [request("i1", kind="team")]):
        out = apply(book, taken(doc(requests=reqs), candidate(updated_at=T1), updated=T1))
        assert out.results == ()
        assert [(r.id, r.state) for r in rows(book)] == [(item, "closed")]


def test_withdrawn_request_leaves_an_open_item_unstarted(book: it.Items, db: Store) -> None:
    """Acceptance: a withdrawn request at the round cap starts nothing once the cap is raised.

    This layer pins its half: the item stays ``open`` without a round, the withdrawn snapshot
    creates no round and re-requests nothing, and the start candidates are only the listed items,
    so a withdrawn request (not returned by the listing) is never one of them.
    """
    apply(book)
    item = only(book).id
    out = apply(book, taken(doc(requests=[]), candidate(updated_at=T1), updated=T1))
    assert out.results == ()
    assert book.get(item).state == "open"
    assert db.conn.execute("SELECT count(*) FROM rounds").fetchone()[0] == 0
    assert book.open_without_round(ME, []) == []  # not listed this cycle
    assert [r.id for r in book.open_without_round(ME, ["PR_7"])] == [item]  # listed again


def test_gitlab_re_request_is_detected_by_every_snapshot_until_the_move(
    book: it.Items, db: Store
) -> None:
    item = posted_item(
        book, db, GLME, posted_at="2026-10-02T09:00:00.000000Z", instance="i1",
        request_state="reviewed", request_seen_at="2026-10-02T09:10:00.000000Z",
    )  # fmt: skip
    again = doc("gitlab", [request("i1", account_id="11", requested_at=None)])
    for n in range(2):
        t = taken(again, candidate(host=GL, updated_at=f"2026-10-02T1{n}:00:00Z"), host=GL)
        out = apply(book, t, who=GLME)
        assert out.results[0].re_request is True, n
        assert book.get(item).request_state == "reviewed"
    add_round(db, item, 2, "queued")
    go(book, item, "open", "re_request")
    assert book.get(item).request_state == "outstanding"


def test_hook_veto_survives_another_skip_at_the_same_head(book: it.Items) -> None:
    apply(book)
    item = only(book).id
    go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=SHA)
    apply(book, taken(doc(draft=True), candidate(draft=True, updated_at=T1), draft=True))
    got = book.get(item)
    assert (got.skip_reason, got.vetoed_head) == ("hook_veto", SHA)
    apply(book, taken(doc(), candidate(updated_at=T2), updated=T2))
    got = book.get(item)
    assert (got.state, got.skip_reason, got.vetoed_head) == ("skipped", "hook_veto", SHA)


@pytest.mark.parametrize(
    "mutate,cand,reason",
    [
        (
            lambda d: d.update(author={"id": "1001", "login": "a", "is_bot": True}),
            lambda: candidate(updated_at=T1, author_is_bot=True),
            "bot_author",
        ),
        (
            lambda d: d.update(author={"id": "9000", "login": "a", "is_bot": False}),
            lambda: candidate(updated_at=T1, author_id="9000"),
            "own_pr",
        ),
    ],
)
def test_permanent_skip_displaces_a_veto_at_the_same_head(
    book: it.Items, mutate: Any, cand: Any, reason: str
) -> None:
    apply(book)
    item = only(book).id
    go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=SHA)
    d = doc()
    mutate(d)
    apply(book, taken(d, cand(), updated=T1))
    got = book.get(item)
    assert (got.state, got.skip_reason) == ("skipped", reason)


def test_hook_veto_is_replaced_by_a_skip_at_a_new_head(book: it.Items) -> None:
    apply(book)
    item = only(book).id
    go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=SHA)
    t = taken(
        doc(draft=True), candidate(draft=True, head_sha=SHA2, updated_at=T1), head=SHA2,
        draft=True,
    )  # fmt: skip
    apply(book, t)
    assert book.get(item).skip_reason == "draft"


def test_skip_cleared_never_clears_a_veto_directly(book: it.Items) -> None:
    apply(book)
    item = only(book).id
    go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=SHA)
    with pytest.raises(it.IllegalTransition):
        go(book, item, "open", "skip_cleared")
    assert book.get(item).skip_reason == "hook_veto"
    go(book, item, "open", "rerun")
    assert book.get(item).state == "open"


def test_expectations_are_required_keywords(book: it.Items, db: Store) -> None:
    item = make_item(book, db, "open")
    with pytest.raises(TypeError):
        book.transition(item, "closed", "pr_closed")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        book.transition(item, "closed", "pr_closed", expect_state="open")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        book.mark_posted(item)  # type: ignore[call-arg]
    assert book.get(item).state == "open"


def test_a_successful_read_resets_unreachable_for_closed_items_too(book: it.Items) -> None:
    apply(book)
    for _ in range(3):
        book.record_pr_read_failure("PR_7", "not_found")
    assert only(book).unreachable
    book.conn.execute("UPDATE items SET state = 'closed'")  # a closed item that stayed flagged
    book.conn.execute("UPDATE items SET unreachable = 1, not_found_count = 3")
    book.record_pr_read("PR_7", "merged")
    row = only(book)
    assert (row.unreachable, row.not_found_count) == (False, 0)


@pytest.mark.parametrize("bad", ["", "not-a-sha", "A" * 40, "a" * 39, "a" * 41, "a" * 40 + "\n"])
def test_vetoed_head_must_be_a_head_sha(book: it.Items, bad: str) -> None:
    apply(book)
    item = only(book).id
    with pytest.raises(st.StoreInputError):
        go(book, item, "skipped", "skip_rule", reason="hook_veto", vetoed_head=bad)
    assert book.get(item).state == "open"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, -0.5, "3600", None, True])
def test_recheck_interval_must_be_a_finite_non_negative_number(book: it.Items, bad: Any) -> None:
    with pytest.raises(st.StoreInputError):
        book.unlisted_checks(ME, listed=set(), recheck_interval=bad)


def test_recheck_interval_zero_is_due_at_once(book: it.Items) -> None:
    apply(book)
    due = book.unlisted_checks(ME, listed=set(), recheck_interval=0)
    assert [pr for pr, _ in due] == ["PR_7"]


def test_concurrent_transitions_have_exactly_one_winner(tmp_path: Path) -> None:
    root = tmp_path / "shared" / "review-watch"
    with Store.open(root) as store:
        item = insert_item(
            store.conn, pr_id="PR_7", pr=f"{GH}/acme/widgets#7", repo=f"{GH}/acme/widgets",
            reviewer=ME.key, state="open",
        )  # fmt: skip
        rev = it.Items(store).get(item).rev
    go_file = tmp_path / "go"
    outs = [tmp_path / f"race{i}.json" for i in range(5)]
    procs = [
        subprocess.Popen(
            [sys.executable, "-I", str(RACE_WORKER), str(root), str(go_file), str(o), item,
             str(rev)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=clean_env(),
        )
        for o in outs
    ]  # fmt: skip
    try:
        go_file.write_text("1")
        for p in procs:
            assert p.wait(timeout=120) == 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        for p in procs:
            p.wait(timeout=10)
    results = sorted(json.loads(o.read_text())["outcome"] for o in outs)
    assert results == ["cas_lost"] * 4 + ["won"]
    with Store.open(root, readonly=True) as store:
        assert it.Items(store).get(item).state == "closed"
        events = [e for e in store.list_events(item) if e.kind == "item_state"]
        assert len(events) == 1


def test_close_pr_beats_a_round_holder_with_a_stale_rev(book: it.Items, db: Store) -> None:
    from review_watch import leases as lz

    apply(book)
    item = only(book).id
    rid = add_round(db, item, 1, "queued")
    book.close_pr("PR_7", "closed")
    assert (
        db.conn.execute("SELECT state FROM rounds WHERE id = ?", (rid,)).fetchone()[0] == "closed"
    )
    with pytest.raises(lz.CasLost):
        lz.Leases(db).commit_round(
            rid, expected_rev=0, expected_state="queued", updates={"phase": "late"}
        )
