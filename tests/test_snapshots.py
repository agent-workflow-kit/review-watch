"""Snapshot selection, budget and deadline (snapshots.py), and the typed snapshot read
(discover.fetch_snapshot). The calls go through the real gateway to the fake forgectl, a real
subprocess found on PATH; nothing here touches a real forge."""

from __future__ import annotations

import json
import random
import threading
from collections.abc import Callable, Mapping, Sequence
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


# --- what makes a stored candidate due ------------------------------------------------------


@pytest.mark.parametrize("over", [{"listed_head": SHA_B}, {"listed_draft": True},
                                  {"listed_updated_at": "2026-10-01T00:00:00Z"},
                                  {"listed_head": None}, {"listed_updated_at": None},
                                  {"listed_draft": None}])  # fmt: skip
def test_a_changed_listing_value_makes_the_pr_changed(over: dict[str, Any]) -> None:
    c = cand(1)
    sel = plan([c], {c.pr_id: stored(c, item(last_snapshot_at=fresh()), **over)})
    assert [(p.klass) for p in sel.selected] == ["changed"]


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
                        state="open" if i.state == "closed" else i.state,  # a reopen
                        skip_reason=i.skip_reason, has_open_round=i.has_open_round,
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


def test_three_failures_in_a_row_pause_the_host_but_a_success_resets(fake_tools: Toolbox) -> None:
    docs = [gh_doc(n, updated_at=f"2026-10-02T10:{n:02d}:00Z") for n in range(1, 9)]
    order = [d["pr"] for d in reversed(docs)]  # the selection order, newest first
    bad = {order[0], order[1], order[3], order[4], order[5]}
    faults = [ff.fault(command="snapshot", pr=p, error=ff.error("upstream_error")) for p in bad]
    install(fake_tools, *docs, faults=faults)
    host = run([sel_for(GH, [cand_of(d) for d in docs])]).hosts[0]
    # fail, fail, ok, fail, fail, fail -> paused; the last two are never tried
    assert [f.pick.candidate.pr for f in host.failed] == [order[i] for i in (0, 1, 3, 4, 5)]
    assert [u.pick.candidate.pr for u in host.unattempted] == [order[6], order[7]]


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
