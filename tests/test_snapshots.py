"""Snapshot selection, budget and deadline (snapshots.py), and the typed snapshot read
(discover.fetch_snapshot). The calls go through the real gateway to the fake forgectl, a real
subprocess found on PATH; nothing here touches a real forge."""

from __future__ import annotations

import dataclasses
import json
import math
import random
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from review_watch import discover, gateway, snapshots
from review_watch.snapshots import KnownItem, KnownPr
from tests import fakes_forgectl as ff
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import assert_valid

CMD = ["forgectl"]
GH = "github.com"
GL = "gitlab.com"
NOW = 1_800_000_000.0
HOUR = 3600.0
SHA_A = "a" * 40
SHA_B = "b" * 40


def cand(
    n: int,
    *,
    host: str = GH,
    repo: str = "acme/widgets",
    updated: str = "2026-10-02T10:00:00Z",
    head: str = SHA_A,
    draft: bool = False,
) -> discover.Candidate:
    full = f"{host}/{repo}"
    return discover.Candidate(
        pr=f"{full}#{n}",
        pr_id=f"PR_{host[:2]}{repo.replace('/', '_')}_{n}",
        repo=full,
        number=n,
        draft=draft,
        updated_at=updated,
        head_sha=head,
        head_is_fork=False,
        author_id="u-alice",
        author_login="alice",
        author_is_bot=False,
    )


def stored(c: discover.Candidate, *items: KnownItem, **over: Any) -> KnownPr:
    """The stored view of ``c`` as listed now (so nothing differs) unless ``over`` says."""
    values: dict[str, Any] = {
        "listed_head": c.head_sha,
        "listed_draft": c.draft,
        "listed_updated_at": c.updated_at,
    }
    values.update(over)
    return KnownPr(items=tuple(items), **values)


def item(state: str = "open", reason: str | None = None, **kw: Any) -> KnownItem:
    return KnownItem(state=state, skip_reason=reason, **kw)


def fresh() -> float:
    return NOW - 60.0  # a snapshot a minute ago


def old() -> float:
    return NOW - 2 * HOUR


def plan(
    cands: Sequence[discover.Candidate],
    known: Mapping[str, KnownPr] | None = None,
    *,
    budget: int = 30,
    interval: float = HOUR,
) -> snapshots.Selection:
    return snapshots.select(
        GH, cands, known or {}, budget=budget, recheck_interval=interval, now=NOW
    )


def prs(sel: snapshots.Selection, which: str = "selected") -> list[str]:
    return [p.candidate.pr for p in getattr(sel, which)]


# --- golden ordering ------------------------------------------------------------------------


def test_new_candidates_come_first_newest_updated_first() -> None:
    a = cand(1, updated="2026-10-01T00:00:00Z")
    b = cand(2, updated="2026-10-03T00:00:00Z")
    c = cand(3, updated="2026-10-02T00:00:00Z")
    sel = plan([a, b, c])
    assert prs(sel) == [b.pr, c.pr, a.pr]
    assert {p.klass for p in sel.selected} == {"new"}


def test_equal_updated_at_is_ordered_by_pr_not_by_input_order() -> None:
    xs = [cand(n) for n in (10, 9, 2)]
    expect = sorted(c.pr for c in xs)
    assert prs(plan(xs)) == expect
    assert prs(plan(list(reversed(xs)))) == expect


def test_timestamps_are_compared_as_instants_not_as_text() -> None:
    later = cand(1, updated="2026-10-02T12:00:00+02:00")  # 10:00Z
    earlier = cand(2, updated="2026-10-02T10:30:00Z")
    assert prs(plan([later, earlier])) == [earlier.pr, later.pr]


def test_class_order_new_then_changed_then_recheck() -> None:
    new = cand(1, updated="2026-10-01T00:00:00Z")
    changed = cand(2, head=SHA_B, updated="2026-10-05T00:00:00Z")
    due = cand(3, updated="2026-10-06T00:00:00Z")
    known = {
        changed.pr_id: stored(changed, item(), listed_head=SHA_A),
        due.pr_id: stored(due, item("skipped", "already_reviewed", last_snapshot_at=old())),
    }
    sel = plan([due, changed, new], known)
    assert [(p.candidate.pr, p.klass) for p in sel.selected] == [
        (new.pr, "new"),
        (changed.pr, "changed"),
        (due.pr, "recheck"),
    ]


def test_recheck_class_is_oldest_last_snapshot_first_and_never_snapshotted_first() -> None:
    a, b, c = cand(1), cand(2), cand(3)
    known = {
        a.pr_id: stored(a, item(last_snapshot_at=NOW - 5 * HOUR)),
        b.pr_id: stored(b, item(last_snapshot_at=NOW - 9 * HOUR)),
        c.pr_id: stored(c, item(last_snapshot_at=None)),
    }
    assert prs(plan([a, b, c], known)) == [c.pr, b.pr, a.pr]


def test_changed_class_is_oldest_last_snapshot_first_not_newest_updated_first() -> None:
    a = cand(1, head=SHA_B, updated="2026-10-09T00:00:00Z")  # bumped updated_at must not lead
    b = cand(2, head=SHA_B, updated="2026-10-01T00:00:00Z")
    c = cand(3, head=SHA_B, updated="2026-10-05T00:00:00Z")
    known = {
        a.pr_id: stored(a, item(last_snapshot_at=NOW - 1 * HOUR), listed_head=SHA_A),
        b.pr_id: stored(b, item(last_snapshot_at=NOW - 9 * HOUR), listed_head=SHA_A),
        c.pr_id: stored(c, item(last_snapshot_at=None), listed_head=SHA_A),
    }
    assert prs(plan([a, b, c], known)) == [c.pr, b.pr, a.pr]


def test_changed_class_ties_on_last_snapshot_are_ordered_by_pr() -> None:
    xs = [cand(n, head=SHA_B) for n in (10, 9, 2)]
    known = {c.pr_id: stored(c, item(last_snapshot_at=NOW - HOUR), listed_head=SHA_A) for c in xs}
    assert prs(plan(xs, known)) == sorted(c.pr for c in xs)


@pytest.mark.parametrize("klass", ["new", "changed", "recheck"])
def test_a_failed_pr_sorts_after_the_never_failed_oldest_failure_first(klass: str) -> None:
    cands = [cand(n, head=SHA_B, updated=f"2026-10-0{n}T00:00:00Z") for n in (1, 2, 3, 4)]
    failed_at = {cands[3].pr_id: NOW - 10, cands[1].pr_id: NOW - 500}  # n=2 failed longer ago
    known: dict[str, KnownPr] = {}
    for c in cands:
        over: dict[str, Any] = {"last_failed_at": failed_at.get(c.pr_id)}
        if klass == "new":
            known[c.pr_id] = stored(c, **over)
        elif klass == "changed":
            known[c.pr_id] = stored(c, item(last_snapshot_at=fresh()), listed_head=SHA_A, **over)
        else:
            known[c.pr_id] = stored(c, item(last_snapshot_at=old()), listed_head=SHA_B, **over)
    sel = plan(cands, known)
    assert {p.klass for p in sel.selected} == {klass}
    # never failed first (class order of that class), then failed, oldest failure first
    never = [c for c in cands if c.pr_id not in failed_at]
    assert prs(sel)[2:] == [cands[1].pr, cands[3].pr]
    assert sorted(prs(sel)[:2]) == sorted(c.pr for c in never)


def test_a_failed_pr_that_always_fails_does_not_starve_the_others_across_cycles() -> None:
    cands = [cand(n, updated=f"2026-10-0{n}T00:00:00Z") for n in (1, 2, 3, 4)]
    known: dict[str, KnownPr] = {}
    taken: set[str] = set()
    bad = cands[3]  # the newest, so it would lead every cycle
    for cycle in range(4):
        sel = plan(cands, known, budget=1)
        (pick,) = sel.selected
        if pick.candidate.pr == bad.pr:
            known[bad.pr_id] = stored(bad, last_failed_at=NOW + cycle)
        else:
            taken.add(pick.candidate.pr)
            known[pick.candidate.pr_id] = stored(pick.candidate, item(last_snapshot_at=NOW))
    assert taken == {c.pr for c in cands[:3]}


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_a_non_finite_last_snapshot_counts_as_unknown_and_is_due(bad: float) -> None:
    a, b = cand(1), cand(2)
    known = {
        a.pr_id: stored(a, item(last_snapshot_at=bad)),
        b.pr_id: stored(b, item(last_snapshot_at=NOW - 9 * HOUR)),
    }
    sel = plan([b, a], known)
    assert prs(sel) == [a.pr, b.pr]  # unknown first, then oldest; no NaN reaches the sort
    assert plan([a, b], known) == sel


def test_a_non_finite_last_snapshot_in_the_changed_class_does_not_break_order() -> None:
    xs = [cand(n, head=SHA_B) for n in (1, 2, 3)]
    lasts = [math.nan, NOW - 5 * HOUR, None]
    known = {
        c.pr_id: stored(c, item(last_snapshot_at=last), listed_head=SHA_A)
        for c, last in zip(xs, lasts, strict=True)
    }
    assert prs(plan(xs, known)) == [xs[0].pr, xs[2].pr, xs[1].pr]
    assert prs(plan(list(reversed(xs)), known)) == prs(plan(xs, known))


def test_a_non_finite_last_failed_at_is_a_failure_not_a_free_pass() -> None:
    a, b = cand(1, updated="2026-10-09T00:00:00Z"), cand(2, updated="2026-10-01T00:00:00Z")
    known = {a.pr_id: stored(a, last_failed_at=math.nan), b.pr_id: stored(b)}
    assert prs(plan([a, b], known)) == [b.pr, a.pr]


# --- what makes a stored candidate due ------------------------------------------------------


@pytest.mark.parametrize("over", [{"listed_head": SHA_B}, {"listed_draft": True},
                                  {"listed_updated_at": "2026-10-01T00:00:00Z"},
                                  {"listed_head": None}, {"listed_updated_at": None},
                                  {"listed_draft": None}])  # fmt: skip
def test_a_changed_listing_value_makes_the_pr_changed(over: dict[str, Any]) -> None:
    c = cand(1)
    sel = plan([c], {c.pr_id: stored(c, item(last_snapshot_at=fresh()), **over)})
    assert [(p.klass) for p in sel.selected] == ["changed"]


@pytest.mark.parametrize(
    ("stored_at", "listed_at", "changed"),
    [
        ("2026-10-02T10:00:00+00:00", "2026-10-02T10:00:00Z", False),
        ("2026-10-02T10:00:00z", "2026-10-02T10:00:00+00:00", False),
        ("2026-10-02T12:00:00+02:00", "2026-10-02T10:00:00Z", False),
        ("2026-10-02T10:00:00.000Z", "2026-10-02T10:00:00Z", False),
        ("2026-10-02T10:00:01Z", "2026-10-02T10:00:00Z", True),
        ("yesterday", "2026-10-02T10:00:00Z", True),
        ("2026-10-02T10:00:00", "2026-10-02T10:00:00Z", True),  # no offset: not an instant
        ("", "2026-10-02T10:00:00Z", True),
    ],
)
def test_updated_at_is_compared_as_an_instant(
    stored_at: str, listed_at: str, changed: bool
) -> None:
    c = cand(1, updated=listed_at)
    known = {c.pr_id: stored(c, item(last_snapshot_at=fresh()), listed_updated_at=stored_at)}
    assert [p.klass for p in plan([c], known).selected] == (["changed"] if changed else [])


def test_listed_head_is_compared_exactly() -> None:
    c = cand(1)
    known = {c.pr_id: stored(c, item(last_snapshot_at=fresh()), listed_head=SHA_A.upper())}
    assert [p.klass for p in plan([c], known).selected] == ["changed"]


def test_a_draft_skip_whose_listing_is_newer_than_the_snapshot_is_due_at_once() -> None:
    newer = datetime.fromtimestamp(NOW - 30.0, tz=UTC).isoformat()
    c = cand(1, draft=False, updated=newer)  # the stored listing value agrees
    known = {c.pr_id: stored(c, item("skipped", "draft", last_snapshot_at=fresh()))}
    assert [p.klass for p in plan([c], known).selected] == ["recheck"]
    still = cand(2, draft=True)
    known = {still.pr_id: stored(still, item("skipped", "draft", last_snapshot_at=old()))}
    assert plan([still], known).selected == ()


def test_a_draft_skip_the_snapshot_already_contradicted_waits_for_the_interval() -> None:
    # the snapshot is newer than the listing's update (a lagging replica said ready)
    c = cand(1, draft=False)
    known = {c.pr_id: stored(c, item("skipped", "draft", last_snapshot_at=fresh()))}
    assert plan([c], known).selected == ()
    due = {c.pr_id: stored(c, item("skipped", "draft", last_snapshot_at=old()))}
    assert [p.klass for p in plan([c], due).selected] == ["recheck"]


def test_an_unchanged_fresh_open_item_is_not_due() -> None:
    c = cand(1)
    sel = plan([c], {c.pr_id: stored(c, item(last_snapshot_at=fresh()))})
    assert sel.selected == () and prs(sel, "not_due") == [c.pr]


def test_a_closed_item_that_is_listed_again_is_snapshotted_as_a_reopen() -> None:
    c = cand(1)
    sel = plan([c], {c.pr_id: stored(c, item("closed", last_snapshot_at=fresh()))})
    assert [p.klass for p in sel.selected] == ["changed"]


def test_a_round_that_reached_posted_gets_one_snapshot_next_cycle() -> None:
    c = cand(1)
    known = {
        c.pr_id: stored(c, item("posted", last_snapshot_at=fresh(), posted_since_snapshot=True))
    }
    assert [p.klass for p in plan([c], known).selected] == ["changed"]
    known = {c.pr_id: stored(c, item("posted", last_snapshot_at=fresh()))}
    assert plan([c], known).selected == ()  # after that snapshot, nothing until the recheck


def test_a_forced_item_is_snapshotted_once() -> None:
    c = cand(1)
    forced = item("skipped", "author_external", last_snapshot_at=fresh(), needs_snapshot=True)
    assert [p.klass for p in plan([c], {c.pr_id: stored(c, forced)}).selected] == ["changed"]


@pytest.mark.parametrize("reason", ["bot_author", "bot_unknown", "own_pr"])
def test_permanent_skips_are_never_snapshotted_again(reason: str) -> None:
    c = cand(1, head=SHA_B, draft=True)  # even when every listing value changed
    known = {
        c.pr_id: stored(
            c,
            item("skipped", reason, last_snapshot_at=old(), needs_snapshot=True),
            listed_head=SHA_A,
            listed_draft=False,
        )
    }
    sel = plan([c], known)
    assert sel.selected == () and prs(sel, "permanent") == [c.pr]


def test_author_external_is_not_in_the_recheck_class() -> None:
    c = cand(1)
    ext = item("skipped", "author_external", last_snapshot_at=NOW - 100 * HOUR)
    assert plan([c], {c.pr_id: stored(c, ext)}).selected == ()
    changed = stored(c, ext, listed_head=SHA_B)  # its listing values changed: class 2
    assert [p.klass for p in plan([c], {c.pr_id: changed}).selected] == ["changed"]


@pytest.mark.parametrize("reason", ["already_reviewed", "hook_veto"])
def test_already_reviewed_and_hook_veto_are_rechecked_when_old(reason: str) -> None:
    c = cand(1)
    due = {c.pr_id: stored(c, item("skipped", reason, last_snapshot_at=old()))}
    not_due = {c.pr_id: stored(c, item("skipped", reason, last_snapshot_at=fresh()))}
    assert [p.klass for p in plan([c], due).selected] == ["recheck"]
    assert plan([c], not_due).selected == ()


def test_a_draft_skip_is_rechecked_only_when_the_listing_says_ready() -> None:
    still = cand(1, draft=True)
    ready = cand(2, draft=False)
    known = {
        still.pr_id: stored(still, item("skipped", "draft", last_snapshot_at=old())),
        ready.pr_id: stored(ready, item("skipped", "draft", last_snapshot_at=old())),
    }
    sel = plan([still, ready], known)
    assert prs(sel) == [ready.pr] and prs(sel, "not_due") == [still.pr]


def test_open_and_posted_items_recheck_only_without_a_non_terminal_round() -> None:
    free, busy, posted = cand(1), cand(2), cand(3)
    known = {
        free.pr_id: stored(free, item("open", last_snapshot_at=old())),
        busy.pr_id: stored(busy, item("open", last_snapshot_at=old(), has_open_round=True)),
        posted.pr_id: stored(posted, item("posted", last_snapshot_at=old())),
    }
    sel = plan([free, busy, posted], known)
    assert sorted(prs(sel)) == sorted([free.pr, posted.pr])
    assert prs(sel, "not_due") == [busy.pr]


def test_a_rejected_item_is_not_rechecked() -> None:
    c = cand(1)
    assert plan([c], {c.pr_id: stored(c, item("rejected", last_snapshot_at=old()))}).selected == ()


def test_recheck_interval_boundary_is_strictly_older() -> None:
    c = cand(1)
    at = lambda age: {c.pr_id: stored(c, item(last_snapshot_at=NOW - age))}  # noqa: E731
    assert plan([c], at(HOUR)).selected == ()
    assert len(plan([c], at(HOUR + 1)).selected) == 1


def test_a_last_snapshot_in_the_future_counts_as_due() -> None:
    c = cand(1)  # a clock that went backwards must not suppress rechecks forever
    known = {c.pr_id: stored(c, item(last_snapshot_at=NOW + 10 * HOUR))}
    assert [p.klass for p in plan([c], known).selected] == ["recheck"]


def test_a_pr_with_several_items_is_one_candidate_due_if_any_item_is() -> None:
    c = cand(1)
    known = {
        c.pr_id: stored(
            c,
            item("posted", last_snapshot_at=fresh()),
            item("skipped", "already_reviewed", last_snapshot_at=old()),
        )
    }
    assert [p.klass for p in plan([c], known).selected] == ["recheck"]


def test_a_known_pr_without_items_is_new() -> None:
    c = cand(1)
    assert [p.klass for p in plan([c], {c.pr_id: stored(c)}).selected] == ["new"]


# --- the two acceptance scenarios -----------------------------------------------------------


def test_forty_finished_gitlab_requests_do_not_starve_a_new_one() -> None:
    finished = [
        cand(n, host=GL, repo="grp/proj", updated="2026-10-04T00:00:00Z") for n in range(40)
    ]
    new = cand(100, host=GL, repo="grp/proj", updated="2026-09-01T00:00:00Z")  # oldest of all
    known = {
        c.pr_id: stored(c, item("skipped", "already_reviewed", last_snapshot_at=old()))
        for c in finished
    }
    sel = snapshots.select(GL, [*finished, new], known, budget=30, recheck_interval=HOUR, now=NOW)
    assert sel.selected[0].candidate.pr == new.pr
    assert len(sel.selected) == 30 and len(sel.deferred) == 11


def test_an_800_request_first_poll_stays_within_budget_and_counts_the_rest() -> None:
    cands = [
        cand(n, updated=f"2026-10-02T{(n // 60) % 24:02d}:{n % 60:02d}:00Z") for n in range(1, 801)
    ]
    sel = plan(cands, budget=30)
    assert len(sel.selected) == 30 and len(sel.deferred) == 770
    assert sel.not_due == () and sel.permanent == ()
    assert len(set(prs(sel)) | set(prs(sel, "deferred"))) == 800


def test_the_deferred_wait_in_order_and_are_selected_in_later_cycles() -> None:
    cands = [cand(n, updated=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 41)]
    known: dict[str, KnownPr] = {}
    seen: list[str] = []
    for _ in range(3):
        sel = plan(cands, known, budget=15)
        seen += prs(sel)
        for p in sel.selected:  # a snapshot makes an item
            known[p.candidate.pr_id] = stored(p.candidate, item(last_snapshot_at=NOW))
    assert len(seen) == len(set(seen)) == 40  # in three cycles every candidate was taken once
    assert seen[0] == cands[-1].pr  # newest first


def test_the_listing_flags_pass_through_and_nothing_is_withdrawn() -> None:
    ident = discover.Identity(GH, "github", "reviewer", "1001")
    c = cand(1)
    listing = discover.HostListing(
        host=GH, identity=ident, candidates=(c,), complete=False, listed=1000, out_of_scope=0,
        repo_filtered=3, repo_filter="github.com/acme/widgets", seen_repos=frozenset(),
    )  # fmt: skip
    sel = snapshots.plan_host(listing, {}, budget=30, recheck_interval=HOUR, now=NOW)
    assert sel.complete is False and sel.repo_filter == "github.com/acme/widgets"
    assert prs(sel) == [c.pr]


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize("budget", [-1, True, 1.5, "30"])
def test_a_bad_budget_is_refused(budget: Any) -> None:
    with pytest.raises(ValueError):
        plan([cand(1)], budget=budget)


def test_a_zero_budget_defers_everything_it_never_drops() -> None:
    sel = plan([cand(1), cand(2)], budget=0)
    assert sel.selected == () and len(sel.deferred) == 2


def test_a_duplicate_candidate_is_refused() -> None:
    with pytest.raises(ValueError):
        plan([cand(1), cand(1)])


def test_a_candidate_of_another_host_is_refused() -> None:
    with pytest.raises(ValueError):
        plan([cand(1, host=GL, repo="grp/proj")])


def test_inconsistent_stored_item_is_refused() -> None:
    with pytest.raises(ValueError):
        KnownItem(state="skipped", skip_reason=None)
    with pytest.raises(ValueError):
        KnownItem(state="open", skip_reason="draft")
    with pytest.raises(ValueError):
        KnownItem(state="nonsense", skip_reason=None)
    with pytest.raises(ValueError):
        KnownItem(state="skipped", skip_reason="made_up")


# --- property tests -------------------------------------------------------------------------

REASONS = ["draft", "already_reviewed", "hook_veto", "author_external", "bot_author", "own_pr"]


def random_world(rng: random.Random) -> tuple[list[discover.Candidate], dict[str, KnownPr]]:
    cands: list[discover.Candidate] = []
    known: dict[str, KnownPr] = {}
    for n in range(rng.randint(0, 60)):
        c = cand(
            n + 1,
            repo=rng.choice(["acme/a", "acme/b", "other/c"]),
            updated=f"2026-10-0{rng.randint(1, 5)}T0{rng.randint(0, 9)}:00:00Z",
            head=rng.choice([SHA_A, SHA_B]),
            draft=rng.random() < 0.2,
        )
        cands.append(c)
        if rng.random() < 0.7:
            items = []
            for _ in range(rng.randint(0, 2)):
                state = rng.choice(["open", "skipped", "posted", "rejected", "closed"])
                reason = rng.choice(REASONS) if state == "skipped" else None
                items.append(
                    KnownItem(
                        state=state,
                        skip_reason=reason,
                        has_open_round=rng.random() < 0.3,
                        posted_since_snapshot=rng.random() < 0.1,
                        needs_snapshot=rng.random() < 0.05,
                        last_snapshot_at=rng.choice([None, NOW - 30, NOW - 2 * HOUR, NOW + 99]),
                    )
                )
            known[c.pr_id] = KnownPr(
                items=tuple(items),
                listed_head=rng.choice([SHA_A, SHA_B, None]),
                listed_draft=rng.choice([True, False, None]),
                listed_updated_at=c.updated_at if rng.random() < 0.7 else "2026-01-01T00:00:00Z",
            )
    return cands, known


@pytest.mark.parametrize("seed", range(120))
def test_property_every_candidate_is_accounted_for_once_and_the_budget_holds(seed: int) -> None:
    rng = random.Random(seed)
    cands, known = random_world(rng)
    budget = rng.choice([0, 1, 5, 30])
    sel = plan(cands, known, budget=budget)
    buckets = [prs(sel), prs(sel, "deferred"), prs(sel, "not_due"), prs(sel, "permanent")]
    flat = [x for b in buckets for x in b]
    assert sorted(flat) == sorted(c.pr for c in cands)  # a partition: none lost, none twice
    assert len(sel.selected) <= budget
    if len(sel.selected) < budget:
        assert sel.deferred == ()  # budget is only the reason for deferring
    due = len(sel.selected) + len(sel.deferred)
    assert len(sel.selected) == min(budget, due)


@pytest.mark.parametrize("seed", range(60))
def test_property_selection_is_deterministic_and_independent_of_input_order(seed: int) -> None:
    rng = random.Random(1000 + seed)
    cands, known = random_world(rng)
    first = plan(cands, known, budget=7)
    shuffled = list(cands)
    rng.shuffle(shuffled)
    again = plan(shuffled, dict(reversed(list(known.items()))), budget=7)
    assert first == again
    # every deferred candidate ranks after every selected one
    keys = [(p.klass, p) for p in (*first.selected, *first.deferred)]
    order = {"new": 0, "changed": 1, "recheck": 2}
    ranks = [order[k] for k, _ in keys]
    assert ranks == sorted(ranks)


def cleared(i: KnownItem, p: snapshots.Pick) -> bool:
    return i.skip_reason == "draft" and not p.candidate.draft


@pytest.mark.parametrize("seed", range(40))
def test_property_no_due_candidate_starves_across_cycles(seed: int) -> None:
    rng = random.Random(5000 + seed)
    cands, known = random_world(rng)
    budget = rng.choice([1, 3, 7])
    bound = len(cands) // budget + 2
    taken: set[str] = set()
    first_due = {p.candidate.pr for p in plan(cands, known, budget=10**6).selected}
    for _ in range(bound):
        sel = plan(cands, known, budget=budget)
        for p in sel.selected:
            taken.add(p.candidate.pr)
            # a snapshot refreshes the stored values and the last snapshot time
            known[p.candidate.pr_id] = KnownPr(
                items=tuple(
                    KnownItem(
                        # a reopen; a draft skip of a PR now listed ready is cleared by the read
                        state="open" if i.state == "closed" or cleared(i, p) else i.state,
                        skip_reason=None if cleared(i, p) else i.skip_reason,
                        has_open_round=i.has_open_round,
                        last_snapshot_at=NOW,
                    )
                    for i in (known.get(p.candidate.pr_id) or KnownPr()).items
                ) or (KnownItem(state="open", skip_reason=None, last_snapshot_at=NOW),),
                listed_head=p.candidate.head_sha,
                listed_draft=p.candidate.draft,
                listed_updated_at=p.candidate.updated_at,
            )  # fmt: skip
    assert first_due <= taken


# --- the typed snapshot read ----------------------------------------------------------------


def install(fake_tools: Toolbox, *docs: Mapping[str, Any], faults: Sequence[Any] = ()) -> FakeTool:
    hosts = {GH: ff.host(), GL: ff.host("gitlab", id="11", login="reviewer")}
    return ff.install(fake_tools, ff.world(hosts, docs, faults=faults))


def gh_doc(n: int, **kw: Any) -> dict[str, Any]:
    return ff.snapshot(f"github.com/acme/widgets#{n}", **kw)


def cand_of(doc: Mapping[str, Any]) -> discover.Candidate:
    host, _, rest = doc["pr"].partition("/")
    return discover.Candidate(
        pr=doc["pr"], pr_id=doc["pr_id"], repo=doc["repo"], number=doc["number"],
        draft=doc["draft"], updated_at=doc["updated_at"], head_sha=doc["head"]["sha"],
        head_is_fork=False, author_id=None, author_login=None, author_is_bot=False,
    )  # fmt: skip


def test_fetch_snapshot_reads_the_document_through_the_gateway(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    tool = install(fake_tools, doc)
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.Snapshot)
    assert got.pr == doc["pr"] and got.pr_id == doc["pr_id"] and got.state == "open"
    assert got.head_sha == doc["head"]["sha"] and got.complete is True and got.incomplete == ()
    assert_valid(dict(got.doc), "forgectl", "cli/snapshot")
    assert [c.argv[1:] for c in tool.calls] == [("--json", "snapshot", doc["pr"])]


def test_fetch_snapshot_of_a_gitlab_request(fake_tools: Toolbox) -> None:
    doc = ff.snapshot("gitlab.com/grp/sub/proj#3", requested=[ff.request("reviewer", "reviewed")])
    install(fake_tools, doc)
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.Snapshot) and got.repo == "gitlab.com/grp/sub/proj"


def test_a_snapshot_of_another_pr_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    asked, answered = gh_doc(7), gh_doc(8)
    install(fake_tools, asked, faults=[raw("snapshot", answered)])
    got = discover.fetch_snapshot(CMD, cand_of(asked))
    assert isinstance(got, discover.HostFailure) and got.code == "lower_contract_mismatch"


def test_a_snapshot_with_another_pr_id_is_a_contract_mismatch(fake_tools: Toolbox) -> None:
    asked = gh_doc(7)
    answered = dict(asked, pr_id="PR_someone_else")
    install(fake_tools, asked, faults=[raw("snapshot", answered)])
    got = discover.fetch_snapshot(CMD, cand_of(asked))
    assert isinstance(got, discover.HostFailure) and got.code == "lower_contract_mismatch"


def test_ascii_lower_is_public_and_folds_ascii_only() -> None:
    assert discover.ascii_lower("Github.COM/Acme#7") == "github.com/acme#7"
    assert discover.ascii_lower("\u0130\u00c9") == "\u0130\u00c9"


@pytest.mark.parametrize("ref", ["-x", "--help", "github.com/acme/widgets#0", "", "x" * 2000])
def test_a_bad_pr_reference_is_an_invalid_pr_failure_with_no_call(
    fake_tools: Toolbox, ref: str
) -> None:
    doc = gh_doc(7)
    tool = install(fake_tools, doc)
    bad = dataclasses.replace(cand_of(doc), pr=ref)
    got = discover.fetch_snapshot(CMD, bad)
    assert isinstance(got, discover.HostFailure) and got.code == "invalid_pr"
    assert tool.calls == []


def test_a_bad_pr_reference_fails_that_pr_in_take_and_the_rest_continue(
    fake_tools: Toolbox,
) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2)]
    tool = install(fake_tools, *docs)
    bad = dataclasses.replace(cand_of(docs[1]), pr="-x")
    host = run([sel_for(GH, [cand_of(docs[0]), bad])]).hosts[0]
    assert [f.code for f in host.failed] == ["invalid_pr"] and len(host.taken) == 1
    assert len(tool.calls) == 1


def test_a_renamed_repo_with_the_same_pr_id_and_number_is_accepted(fake_tools: Toolbox) -> None:
    asked = gh_doc(7)
    answered = mutate(asked, repo="github.com/acme/renamed", pr="github.com/acme/renamed#7")
    install(fake_tools, asked, faults=[raw("snapshot", answered)])
    got = discover.fetch_snapshot(CMD, cand_of(asked))
    assert isinstance(got, discover.Snapshot)
    assert got.pr == "github.com/acme/renamed#7" and got.repo == "github.com/acme/renamed"
    assert got.pr_id == asked["pr_id"] and got.number == 7


def test_a_rename_is_visible_on_the_taken_snapshot(fake_tools: Toolbox) -> None:
    asked = gh_doc(7)
    answered = mutate(asked, repo="github.com/acme/renamed", pr="github.com/acme/renamed#7")
    install(fake_tools, asked, faults=[raw("snapshot", answered)])
    (taken,) = run([sel_for(GH, [cand_of(asked)])]).hosts[0].taken
    assert taken.renamed and taken.snapshot.pr == "github.com/acme/renamed#7"
    install(fake_tools, asked)
    (same,) = run([sel_for(GH, [cand_of(asked)])]).hosts[0].taken
    assert not same.renamed


@pytest.mark.parametrize(
    "over",
    [
        {"repo": "github.com/acme/renamed"},  # pr no longer equals repo#number
        {"repo": "github.com/acme/renamed", "pr": "github.com/acme/renamed#8"},
        {"repo": "gitlab.com/acme/widgets", "pr": "gitlab.com/acme/widgets#7"},  # another host
        {"repo": "github.com/ac me", "pr": "github.com/ac me#7"},
        {"repo": "github.com/acme/../x", "pr": "github.com/acme/../x#7"},
        {"pr_id": "PR_someone_else", "repo": "github.com/acme/renamed",
         "pr": "github.com/acme/renamed#7"},
        {"number": 7.0}, {"number": True}, {"number": "7"},
    ],
)  # fmt: skip
def test_a_rename_that_breaks_the_grammar_host_or_pr_id_is_refused(
    fake_tools: Toolbox, over: dict[str, Any]
) -> None:
    asked = gh_doc(7)
    install(fake_tools, asked, faults=[raw("snapshot", mutate(asked, **over))])
    got = discover.fetch_snapshot(CMD, cand_of(asked))
    assert isinstance(got, discover.HostFailure) and got.code == "lower_contract_mismatch"


def deep(doc: Mapping[str, Any], path: Sequence[Any], value: Any) -> dict[str, Any]:
    out = json.loads(json.dumps(doc))
    node: Any = out
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return out


HOSTILE = [
    (("author",), "x"), (("author", "is_bot"), "no"), (("author", "login"), 7),
    (("author", "id"), {"a": 1}),
    (("labels",), "bug"), (("labels",), [1]), (("labels",), None),
    (("author_association",), 5), (("author_association",), ["MEMBER"]),
    (("head", "is_fork"), "false"), (("head", "is_fork"), 0),
    (("blocked_by",), {}), (("blocked_by",), ["draft"]), (("blocked_by",), [{"code": 5}]),
    (("additions",), "3"), (("additions",), True), (("additions",), -1), (("additions",), 1.5),
    (("deletions",), []), (("changed_files",), "1"),
    (("reviews",), {}), (("reviews",), [1]),
    (("ci",), []), (("ci", "state"), "great"), (("ci", "state"), None),
    (("ci", "for_current_head"), "yes"), (("ci", "complete"), 1), (("ci", "checks"), {}),
    (("review_requests", 0, "state"), "maybe"), (("review_requests", 0, "state"), 3),
    (("review_requests", 0, "reviewer"), "me"), (("review_requests", 0, "reviewer", "kind"), "bot"),
    (("review_requests", 0, "reviewer", "login"), None),
    (("review_requests", 0, "reviewer", "id"), 1001),
    (("review_requests", 0, "code_owner"), "true"),
    (("review_requests", 0, "instance"), 12), (("review_requests", 0, "requested_at"), 5),
    (("review_requests", 0, "reviewer", "id"), ["x"]),
]  # fmt: skip


@pytest.mark.parametrize(("path", "value"), HOSTILE)
def test_wrongly_typed_fields_that_poll_reads_fail_that_pr_only(
    fake_tools: Toolbox, path: tuple[Any, ...], value: Any
) -> None:
    doc = gh_doc(7)
    install(fake_tools, doc, faults=[raw("snapshot", deep(doc, path, value))])
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.HostFailure) and got.code == "lower_contract_mismatch"


def test_null_values_the_schema_allows_are_accepted(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    for path, value in [
        (("author", "is_bot"), None), (("author", "login"), None), (("author", "id"), None),
        (("author_association",), None), (("head", "is_fork"), None), (("additions",), None),
        (("deletions",), None), (("changed_files",), None),
        (("review_requests", 0, "instance"), None), (("review_requests", 0, "code_owner"), None),
        (("review_requests", 0, "requested_at"), None),
        (("review_requests", 0, "reviewer", "id"), None),
    ]:  # fmt: skip
        doc = deep(doc, path, value)
    install(fake_tools, gh_doc(7), faults=[raw("snapshot", doc)])
    assert isinstance(discover.fetch_snapshot(CMD, cand_of(gh_doc(7))), discover.Snapshot)


def raw(command: str, doc: Any, exit_code: int = 0, **when: Any) -> dict[str, Any]:
    return ff.fault(command=command, raw={"stdout": json.dumps(doc), "exit": exit_code}, **when)


def mutate(doc: Mapping[str, Any], **over: Any) -> dict[str, Any]:
    out = json.loads(json.dumps(doc))
    out.update(over)
    return out


@pytest.mark.parametrize(
    "over",
    [
        {"state": "weird"}, {"state": None}, {"draft": "no"}, {"updated_at": "yesterday"},
        {"head": {"sha": "zz"}}, {"head": None}, {"complete": "yes"}, {"incomplete": "ci"},
        {"incomplete": ["bogus"]}, {"incomplete": ["ci", "ci"]},
        {"complete": False, "incomplete": []},
        {"complete": True, "incomplete": ["ci"]}, {"review_requests": {}},
        {"review_requests": ["x"]}, {"repo": "gitlab.com/acme/widgets"},
        {"repo": "github.com/acme/other"}, {"pr": None}, {"pr_id": 7}, {"number": 8},
    ],
)  # fmt: skip
def test_off_contract_snapshots_fail_that_pr_only(
    fake_tools: Toolbox, over: dict[str, Any]
) -> None:
    doc = gh_doc(7)
    install(fake_tools, doc, faults=[raw("snapshot", mutate(doc, **over))])
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.HostFailure) and got.code == "lower_contract_mismatch"


@pytest.mark.parametrize(
    "text",
    ['{"pr": 1, "pr": 2}', "[]", "null", "NaN", '{"state": NaN}', "", "{", "x" * 50],
)
def test_unparseable_snapshot_output_is_a_contract_mismatch(fake_tools: Toolbox, text: str) -> None:
    doc = gh_doc(7)
    install(fake_tools, doc, faults=[ff.fault(command="snapshot", raw={"stdout": text, "exit": 0})])
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.HostFailure) and got.code == "lower_contract_mismatch"


def test_forgectl_cannot_supply_reserved_codes_for_a_snapshot(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    env = {"error": {"code": "cancelled", "message": "stop"}}
    install(fake_tools, doc, faults=[raw("snapshot", env, exit_code=12)])
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.HostFailure)
    assert got.code == "lower_contract_mismatch" and not got.cancelled


def test_a_not_found_snapshot_is_the_prs_failure(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    install(fake_tools, doc, faults=[ff.fault(command="snapshot", error=ff.error("not_found"))])
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.HostFailure) and got.code == "not_found"


def test_a_merged_snapshot_is_returned_with_its_state(fake_tools: Toolbox) -> None:
    doc = gh_doc(7, state="merged")
    install(fake_tools, doc)
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.Snapshot) and got.state == "merged"


def test_incomplete_parts_are_reported_not_hidden(fake_tools: Toolbox) -> None:
    doc = gh_doc(7, complete=False, incomplete=["review_requests"])
    install(fake_tools, doc)
    got = discover.fetch_snapshot(CMD, cand_of(doc))
    assert isinstance(got, discover.Snapshot)
    assert got.complete is False and got.incomplete == ("review_requests",)


# --- taking the snapshots -------------------------------------------------------------------


def run(
    selections: Sequence[snapshots.Selection],
    *,
    health: discover.CycleHealth | None = None,
    cancel: threading.Event | None = None,
) -> snapshots.CycleSnapshots:
    return snapshots.take(CMD, selections, health=health or discover.CycleHealth(), cancel=cancel)


def sel_for(
    host: str, cands: Sequence[discover.Candidate], budget: int = 30
) -> snapshots.Selection:
    return snapshots.select(host, cands, {}, budget=budget, recheck_interval=HOUR, now=NOW)


def test_selected_candidates_are_snapshotted_in_order_within_budget(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 8)]
    tool = install(fake_tools, *docs)
    cycle = run([sel_for(GH, [cand_of(d) for d in docs], budget=3)])
    host = cycle.hosts[0]
    assert [t.pick.candidate.pr for t in host.taken] == [
        d["pr"] for d in (docs[6], docs[5], docs[4])
    ]
    assert len(tool.calls) == 3 and host.snapshots == 3 and host.snapshots_deferred == 4
    assert host.failed == () and host.unattempted == () and not cycle.deadline_hit


def test_a_snapshot_at_another_head_is_not_current(fake_tools: Toolbox) -> None:
    listed = gh_doc(7)
    moved = gh_doc(7, head_sha=SHA_B)
    install(fake_tools, moved)
    cycle = run([sel_for(GH, [cand_of(listed)])])
    (taken,) = cycle.hosts[0].taken
    assert taken.head_moved and not taken.current
    assert taken.snapshot.head_sha == SHA_B and taken.pick.candidate.head_sha != SHA_B


def test_a_snapshot_at_the_listed_head_is_current(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    install(fake_tools, doc)
    (taken,) = run([sel_for(GH, [cand_of(doc)])]).hosts[0].taken
    assert taken.current and not taken.head_moved


def test_a_merged_snapshot_is_never_current(fake_tools: Toolbox) -> None:
    listed = gh_doc(7)
    install(fake_tools, gh_doc(7, state="merged"))
    (taken,) = run([sel_for(GH, [cand_of(listed)])]).hosts[0].taken
    assert not taken.current and not taken.head_moved


def test_a_snapshot_older_than_the_listing_is_not_current(fake_tools: Toolbox) -> None:
    lagging = gh_doc(7, updated_at="2026-10-02T10:00:00Z")
    listed = dataclasses.replace(cand_of(lagging), updated_at="2026-10-02T10:00:05Z")
    install(fake_tools, lagging)
    (taken,) = run([sel_for(GH, [listed])]).hosts[0].taken
    assert not taken.head_moved and not taken.current


@pytest.mark.parametrize(
    "listed_at", ["2026-10-02T10:00:00Z", "2026-10-02T12:00:00+02:00", "2026-10-02T09:59:59Z"]
)
def test_a_snapshot_as_new_as_the_listing_is_current(fake_tools: Toolbox, listed_at: str) -> None:
    doc = gh_doc(7, updated_at="2026-10-02T10:00:00+00:00")
    listed = dataclasses.replace(cand_of(doc), updated_at=listed_at)
    install(fake_tools, doc)
    (taken,) = run([sel_for(GH, [listed])]).hosts[0].taken
    assert taken.current


def test_one_bad_snapshot_fails_that_pr_and_the_rest_continue(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3)]
    install(fake_tools, *docs, faults=[raw("snapshot", {"pr": 5}, pr=docs[1]["pr"])])
    host = run([sel_for(GH, [cand_of(d) for d in docs])]).hosts[0]
    assert [f.pick.candidate.pr for f in host.failed] == [docs[1]["pr"]]
    assert host.failed[0].code == "lower_contract_mismatch"
    assert len(host.taken) == 2 and host.unattempted == ()


def test_a_not_found_pr_does_not_stop_the_host(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3)]
    fault = ff.fault(command="snapshot", pr=docs[2]["pr"], error=ff.error("not_found"))
    install(fake_tools, *docs, faults=[fault])
    host = run([sel_for(GH, [cand_of(d) for d in docs])]).hosts[0]
    assert [f.code for f in host.failed] == ["not_found"] and len(host.taken) == 2


def test_rate_limited_pauses_that_host_and_leaves_the_rest_deferred(fake_tools: Toolbox) -> None:
    gh = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3, 4)]
    gl = [ff.snapshot(f"gitlab.com/grp/proj#{n}") for n in (1, 2)]
    err = ff.error("rate_limited", "slow down", retry_after=42)
    tool = install(fake_tools, *gh, *gl, faults=[ff.fault(command="snapshot", host=GH, error=err)])
    cycle = run([
        sel_for(GH, [cand_of(d) for d in gh]),
        sel_for(GL, [cand_of(d) for d in gl]),
    ])  # fmt: skip
    ghr, glr = cycle.hosts
    assert [f.code for f in ghr.failed] == ["rate_limited"] and ghr.failed[0].retry_after == 42.0
    assert len(ghr.unattempted) == 3 and {u.reason for u in ghr.unattempted} == {"host_paused"}
    assert ghr.snapshots_deferred == 3
    assert len(glr.taken) == 2  # the other host is unaffected
    assert sum(1 for c in tool.calls if "github.com/acme/widgets" in c.argv[-1]) == 1


def test_hosts_are_served_round_robin_so_a_deadline_cuts_them_fairly(fake_tools: Toolbox) -> None:
    gh = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 6)]
    gl = [ff.snapshot(f"gitlab.com/grp/proj#{n}") for n in range(1, 6)]
    tool = install(fake_tools, *gh, *gl)
    clock = Clock()
    health = discover.CycleHealth(deadline=3.5, clock=clock)
    with gateway.use_backend(clock.wrap(gateway._spawn)):
        cycle = run(
            [sel_for(GH, [cand_of(d) for d in gh]), sel_for(GL, [cand_of(d) for d in gl])],
            health=health,
        )
    hosts_called = [c.argv[-1].split("/")[0] for c in tool.calls]
    assert hosts_called == [GH, GL, GH, GL]  # alternating; the deadline ended it at four calls
    assert cycle.deadline_hit
    assert [len(h.taken) for h in cycle.hosts] == [2, 2]
    assert [len(h.unattempted) for h in cycle.hosts] == [3, 3]
    assert {u.reason for h in cycle.hosts for u in h.unattempted} == {"deadline"}


class Clock:
    """An injected clock that moves one second per gateway call (never wall time)."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def wrap(self, backend: Callable[[gateway.Call], gateway.Result]) -> Any:
        def call(c: gateway.Call) -> gateway.Result:
            self.t += 1.0
            return backend(c)

        return call


def test_an_already_expired_deadline_takes_no_snapshot(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    tool = install(fake_tools, doc)
    health = discover.CycleHealth(deadline=0.0, clock=lambda: 5.0)
    cycle = run([sel_for(GH, [cand_of(doc)])], health=health)
    assert tool.calls == [] and cycle.deadline_hit
    assert cycle.hosts[0].snapshots == 0 and cycle.hosts[0].snapshots_deferred == 1


def test_a_deadline_that_passes_after_the_last_snapshot_is_not_a_hit(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    install(fake_tools, doc)
    clock = Clock()
    health = discover.CycleHealth(deadline=1.0, clock=clock)  # passes during the only call
    with gateway.use_backend(clock.wrap(gateway._spawn)):
        cycle = run([sel_for(GH, [cand_of(doc)])], health=health)
    assert len(cycle.hosts[0].taken) == 1 and not cycle.deadline_hit
    assert health.expired()  # the cycle-wide check is the caller's


def test_the_deadline_latches_even_if_the_clock_runs_backwards(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3)]
    tool = install(fake_tools, *docs)
    times = iter([0.0, 99.0, 0.0, 0.0, 0.0])  # expired, then the clock steps back
    health = discover.CycleHealth(deadline=10.0, clock=lambda: next(times, 0.0))
    cycle = run([sel_for(GH, [cand_of(d) for d in docs])], health=health)
    assert len(tool.calls) == 1 and cycle.deadline_hit
    assert len(cycle.hosts[0].unattempted) == 2


def test_two_timeouts_pause_the_host(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3, 4)]
    seen: list[tuple[str, ...]] = []

    def backend(call: gateway.Call) -> gateway.Result:
        seen.append(call.argv)
        return gateway.Result(call.argv, gateway.Outcome.TIMEOUT, None)

    with gateway.use_backend(backend):
        host = run([sel_for(GH, [cand_of(d) for d in docs])]).hosts[0]
    assert len(seen) == 2 and [f.code for f in host.failed] == ["timeout", "timeout"]
    assert len(host.unattempted) == 2 and {u.reason for u in host.unattempted} == {"host_paused"}


@pytest.mark.parametrize("code", ["not_found", "permission_denied", "invalid_pr"])
def test_three_always_failing_newest_prs_do_not_stop_the_rest(
    fake_tools: Toolbox, code: str
) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 8)]
    order = [d["pr"] for d in reversed(docs)]  # the selection order, newest first
    faults = [ff.fault(command="snapshot", pr=p, error=ff.error(code)) for p in order[:3]]
    install(fake_tools, *docs, faults=faults)
    host = run([sel_for(GH, [cand_of(d) for d in docs])]).hosts[0]
    assert [f.pick.candidate.pr for f in host.failed] == order[:3]
    assert [t.pick.candidate.pr for t in host.taken] == order[3:] and host.unattempted == ()


def test_three_always_off_contract_newest_prs_do_not_stop_the_rest(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 6)]
    order = [d["pr"] for d in reversed(docs)]
    faults = [raw("snapshot", {"pr": 5}, pr=p) for p in order[:3]]
    install(fake_tools, *docs, faults=faults)
    host = run([sel_for(GH, [cand_of(d) for d in docs])]).hosts[0]
    assert {f.code for f in host.failed} == {"lower_contract_mismatch"} and len(host.failed) == 3
    assert len(host.taken) == 2 and host.unattempted == ()


@pytest.mark.parametrize("code", ["auth_required", "upstream_error", "network_error"])
def test_a_host_level_failure_pauses_that_host_for_the_cycle(
    fake_tools: Toolbox, code: str
) -> None:
    gh = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3, 4)]
    gl = [ff.snapshot(f"gitlab.com/grp/proj#{n}") for n in (1, 2)]
    fault = ff.fault(command="snapshot", host=GH, error=ff.error(code))
    tool = install(fake_tools, *gh, *gl, faults=[fault])
    ghr, glr = run([
        sel_for(GH, [cand_of(d) for d in gh]),
        sel_for(GL, [cand_of(d) for d in gl]),
    ]).hosts  # fmt: skip
    assert [f.code for f in ghr.failed] == [code]
    assert len(ghr.unattempted) == 3 and {u.reason for u in ghr.unattempted} == {"host_paused"}
    assert len(glr.taken) == 2
    assert sum(1 for c in tool.calls if "github.com/acme/widgets" in c.argv[-1]) == 1


def test_cancellation_stops_everything_and_is_not_a_failure(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3)]
    seen: list[Any] = []

    def backend(call: gateway.Call) -> gateway.Result:
        seen.append(call.cancel)
        return gateway.Result(call.argv, gateway.Outcome.CANCELLED, None)

    event = threading.Event()
    with gateway.use_backend(backend):
        cycle = run([sel_for(GH, [cand_of(d) for d in docs])], cancel=event)
    assert cycle.cancelled and seen == [event]
    host = cycle.hosts[0]
    assert host.failed == () and host.taken == ()
    assert len(host.unattempted) == 3 and {u.reason for u in host.unattempted} == {"cancelled"}


def test_a_preset_cancel_event_makes_no_call(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    tool = install(fake_tools, doc)
    event = threading.Event()
    event.set()
    cycle = run([sel_for(GH, [cand_of(doc)])], cancel=event)
    assert tool.calls == [] and cycle.cancelled


def test_a_missing_forgectl_aborts_the_cycle(fake_tools: Toolbox) -> None:
    def backend(call: gateway.Call) -> gateway.Result:
        return gateway.Result(call.argv, gateway.Outcome.NOT_FOUND, None)

    with gateway.use_backend(backend), pytest.raises(Exception) as exc:
        run([sel_for(GH, [cand(1)])])
    assert getattr(exc.value, "code", None) == "tool_missing"


def test_a_host_blocked_before_the_snapshots_takes_none(fake_tools: Toolbox) -> None:
    doc = gh_doc(7)
    tool = install(fake_tools, doc)
    health = discover.CycleHealth()
    health.note_failure(GH, "rate_limited", 12.0)  # the listing was rate limited
    host = run([sel_for(GH, [cand_of(doc)])], health=health).hosts[0]
    assert tool.calls == []
    assert [u.reason for u in host.unattempted] == ["host_paused"]
    assert host.retry_after == 12.0


def test_every_candidate_is_accounted_for_in_the_outcome(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 7)]
    permanent = cand_of(docs[0])
    known = {permanent.pr_id: stored(permanent, item("skipped", "bot_author"))}
    fresh_one = cand_of(docs[1])
    known[fresh_one.pr_id] = stored(fresh_one, item(last_snapshot_at=fresh()))
    fault = ff.fault(command="snapshot", pr=docs[5]["pr"], error=ff.error("not_found"))
    install(fake_tools, *docs, faults=[fault])
    sel = snapshots.select(
        GH, [cand_of(d) for d in docs], known, budget=3, recheck_interval=HOUR, now=NOW
    )
    host = run([sel]).hosts[0]
    outcome = host.outcomes()
    assert sorted(outcome) == sorted(d["pr"] for d in docs)
    assert outcome[docs[0]["pr"]] == "permanent" and outcome[docs[1]["pr"]] == "not_due"
    assert outcome[docs[5]["pr"]] == "failed"
    assert sorted(set(outcome.values())) == ["deferred", "failed", "not_due", "permanent", "taken"]


def test_take_refuses_two_selections_for_one_host() -> None:
    with pytest.raises(ValueError):
        run([sel_for(GH, [cand(1)]), sel_for(GH, [cand(2)])])


def test_the_real_listing_feeds_selection_and_the_snapshots(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in (1, 2, 3)]
    tool = install(fake_tools, *docs)
    ident = discover.resolve_identity(CMD, GH)
    assert isinstance(ident, discover.Identity)
    scope = discover.Scope.from_globs(["**"], [])
    listing = discover.list_requests(CMD, ident, scope)
    assert isinstance(listing, discover.HostListing)
    sel = snapshots.plan_host(listing, {}, budget=2, recheck_interval=HOUR, now=NOW)
    host = run([sel]).hosts[0]
    assert len(host.taken) == 2 and host.snapshots_deferred == 1
    assert [c.argv[-1] for c in tool.calls if "snapshot" in c.argv] == [
        t.pick.candidate.pr for t in host.taken
    ]
