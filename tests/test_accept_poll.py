"""The automatic half of the post flow (#31): the call engine as the automatic flow (#34) will
use it, and ``poll``'s retry of automatic ``posting`` rounds with its ``post_failed`` attention."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import post
from review_watch.leases import Leases, round_lease_name
from review_watch.store import Store
from tests import fakes_pr_comment as fpc
from tests.faketools import Toolbox
from tests.finalize_harness import PR1
from tests.post_harness import H1, PEnv, make_penv
from tests.schema_helpers import assert_valid

AUTO = "auto:review-post"
OLD = "2020-01-01T00:00:00.000000Z"
ENABLED = "auto_post:\n  enabled: true\n"
ALLOW = {"post_gate": {"enforced": True, "decision": "allow", "decision_id": "gd-1"}}


def maker(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *faults: dict[str, Any],
    extra: str = ENABLED,
) -> PEnv:
    env = make_penv(tmp_path, fake_tools, monkeypatch, capsys, pc_faults=faults, extra=extra)
    env.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(ALLOW), env.rid)
    return env


@pytest.fixture
def make(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Callable[..., PEnv]]:
    made: list[PEnv] = []

    def build(*faults: dict[str, Any], extra: str = ENABLED) -> PEnv:
        made.append(maker(tmp_path, fake_tools, monkeypatch, capsys, *faults, extra=extra))
        return made[-1]

    yield build
    for env in made:
        env.f.db.close()


def lost_first_write() -> dict[str, Any]:
    return fpc.fault(
        command="review", mode="write", nth=1, error=fpc.error("outcome_unknown"), lands=False
    )


def automatic_attempt(w: PEnv, *, approve: bool = False, ids: tuple[str, ...] = ("gd-1",)) -> Any:
    """What the automatic flow does: a dry run with the final flags, then the one write."""
    with Store.open(w.root) as store:
        poster = post.Poster(store, Leases(store), w.f.loaded)
        row = post.Row.load(store, w.rid)
        rev = post._latest_revision(store, w.rid)  # pyright: ignore[reportPrivateUsage]
        reply = poster.dry_run(
            row, rev, actor=AUTO, expected_head=H1, approve=approve, reanchor_to=None,
            decision_ids=ids,
        )  # fmt: skip
        assert reply.doc is not None
        plan = post.Plan(
            round_id=w.rid, mode="new", approve=approve, reanchor_to=None, actor=AUTO,
            decision_ids=ids, automatic=True, plan_sha256=str(reply.doc["plan_sha256"]),
            expected_head=H1, expect_state="drafted", expect_revision=rev.n,
            expect_revision_sha256=rev.sha256, expect_head_sha=row.head_sha,
            expect_base_ref=row.base_ref,
        )  # fmt: skip
        return poster.attempt(plan, post.Who("default", False))


def poll_step(
    w: PEnv,
    *,
    recheck: post.Recheck | None = post.fail_closed_recheck,
    repo: str | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, str]:
    with Store.open(w.root) as store:
        return post.poll_posting(
            w.f.loaded, store, Leases(store), repo=repo, guard=lambda: None,
            cancel=cancel or threading.Event(), recheck=recheck,
        )  # fmt: skip


def age(w: PEnv) -> None:
    intent = w.intent() | {"call_started_at": OLD}
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)


def yes(row: post.Row, intent: post.Intent) -> bool:
    return True


def failed_attention(w: PEnv) -> list[dict[str, Any]]:
    return [a for a in w.sent("post-attention") if a["reason"] == "post_failed"]


# ------------------------------------------------------------------------------------------------


def test_an_automatic_post_is_audited_as_auto_post_with_its_decision_ids(
    make: Callable[..., PEnv],
) -> None:
    w = make()
    done = automatic_attempt(w)
    assert done.verdict.kind == "posted"
    records = w.audit()
    assert [(r["phase"], r["action"], r["actor"]) for r in records] == [
        ("attempted", "auto_post", AUTO),
        ("outcome", "auto_post", AUTO),
    ]
    assert records[0]["decision_id"] == ["gd-1"]
    for r in records:
        assert_valid(r, "audit")
    (write,) = w.writes()
    assert "--decision-id=gd-1" in write.argv and "--yes" in write.argv
    (hook,) = w.outbox("post-post")
    assert hook.payload["automatic"] is True and hook.payload["decision_ids"] == ["gd-1"]
    assert not failed_attention(w)


def test_an_automatic_call_that_stays_posting_fires_post_failed_once(
    make: Callable[..., PEnv],
) -> None:
    w = make(lost_first_write())
    done = automatic_attempt(w)
    assert done.verdict.kind == "stays"
    assert w.row()["state"] == "posting"
    assert len(failed_attention(w)) == 1
    poll_step(w)
    poll_step(w)
    assert len(failed_attention(w)) == 1  # once per round
    assert_valid(failed_attention(w)[0], "hooks/post-attention")


def test_a_refusal_of_an_automatic_first_call_goes_back_and_fires_post_failed(
    make: Callable[..., PEnv],
) -> None:
    refusal = fpc.fault(
        command="review", mode="write", nth=1, error=fpc.error("refused", reason="plan_changed")
    )
    w = make(refusal)
    assert automatic_attempt(w).verdict.kind == "back"
    assert w.row()["state"] == "drafted"
    assert len(failed_attention(w)) == 1


def test_an_automatic_landed_warning_posts_and_fires_post_failed_with_its_code(
    make: Callable[..., PEnv],
) -> None:
    w = make()
    w.set_pc(fpc.scenario("approved_stale_head") | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    done = automatic_attempt(w)
    assert done.verdict.kind == "posted" and w.row()["state"] == "posted"
    (attention,) = failed_attention(w)
    assert attention["details"]["code"] == "approved_stale_head"
    assert_valid(attention, "hooks/post-attention")


# ------------------------------------------------------------------------------------------------


def test_poll_retries_an_automatic_posting_round_with_the_same_command(
    make: Callable[..., PEnv],
) -> None:
    w = make(lost_first_write())
    automatic_attempt(w)
    first = w.writes()[0].argv
    age(w)
    assert poll_step(w, recheck=yes) == {w.rid: "posted"}
    row = w.row()
    assert row["state"] == "posted" and json.loads(row["post_intent"])["attempts"] == 2
    again = w.writes()[1].argv
    i = first.index("--draft-file") + 1
    assert again[:i] == first[:i] and again[i + 1 :] == first[i + 1 :]  # the same command
    assert again[again.index("--actor") + 1] == AUTO
    assert "--decision-id=gd-1" in again
    records = w.audit()
    assert [r["phase"] for r in records] == ["attempted", "outcome"] * 2  # a pair per call
    assert {r["action"] for r in records} == {"auto_post"}
    assert {r["actor"] for r in records} == {AUTO}
    assert records[0]["attempt_id"] != records[2]["attempt_id"]
    assert len(failed_attention(w)) == 1  # fired by the first call, not again
    (hook,) = w.outbox("post-post")
    assert hook.payload["automatic"] is True


def test_the_retry_does_not_start_inside_the_630_second_wait(make: Callable[..., PEnv]) -> None:
    w = make(lost_first_write())
    automatic_attempt(w)
    assert poll_step(w, recheck=yes) == {w.rid: "waiting"}
    assert len(w.writes()) == 1 and w.row()["state"] == "posting"


def test_without_the_automatic_flows_fact_check_nothing_is_retried(
    make: Callable[..., PEnv],
) -> None:
    w = make(lost_first_write())
    automatic_attempt(w)
    age(w)
    assert poll_step(w) == {w.rid: "waiting"}  # the default check fails closed
    assert len(w.writes()) == 1 and len(failed_attention(w)) == 1


def with_intent(w: PEnv, **changes: Any) -> None:
    intent = w.intent() | {"call_started_at": OLD} | changes
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.rid)


BLOCKS: list[tuple[str, Callable[[PEnv], None]]] = [
    ("a human intent", lambda w: with_intent(w, automatic=False)),
    ("attempts used", lambda w: with_intent(w, attempts=2)),
    ("tier 3", lambda w: w.sql("UPDATE rounds SET tier = 3, tier_reasons = '[\"off_limits\"]'")),
    ("no tier", lambda w: w.sql("UPDATE rounds SET tier = NULL, tier_reasons = NULL")),
    ("no stored result", lambda w: w.sql("UPDATE rounds SET post_error = NULL")),
    (
        "retry none",
        lambda w: w.sql(
            "UPDATE rounds SET post_error = ?",
            json.dumps({"exit_code": 12, "code": "host_rejected", "reason": None, "landed": False,
                        "retry": "none", "at": OLD}),
        ),
    ),
    (
        "a shadow gate",
        lambda w: w.sql(
            "UPDATE rounds SET gate_records = ?",
            json.dumps({"post_gate": {"enforced": False, "decision": "allow"}}),
        ),
    ),
    (
        "a denied gate",
        lambda w: w.sql(
            "UPDATE rounds SET gate_records = ?",
            json.dumps({"post_gate": {"enforced": True, "decision": "deny"}}),
        ),
    ),
    ("no gate", lambda w: w.sql("UPDATE rounds SET gate_records = NULL")),
    ("a damaged gate", lambda w: w.sql("UPDATE rounds SET gate_records = 'not json'")),
    ("an approve intent without its gate", lambda w: with_intent(w, approve=True)),
]  # fmt: skip


@pytest.mark.parametrize("block", [b[1] for b in BLOCKS], ids=[b[0] for b in BLOCKS])
def test_a_blocked_retry_leaves_the_round_for_a_human(
    make: Callable[..., PEnv], block: Callable[[PEnv], None]
) -> None:
    w = make(lost_first_write())
    automatic_attempt(w)
    # a stored result, as a retriable first call leaves it
    w.sql(
        "UPDATE rounds SET post_error = ? WHERE id = ?",
        json.dumps({"exit_code": 12, "code": "rate_limited", "reason": None, "landed": False,
                    "retry": "same_command", "at": OLD}),
        w.rid,
    )  # fmt: skip
    age(w)
    block(w)
    assert poll_step(w, recheck=yes) == {w.rid: "waiting"}
    assert len(w.writes()) == 1 and w.row()["state"] == "posting"
    assert len(failed_attention(w)) == 1


def test_disabling_the_action_stops_the_retry(make: Callable[..., PEnv]) -> None:
    w = make(lost_first_write(), extra="")
    automatic_attempt(w)
    age(w)
    assert poll_step(w, recheck=yes) == {w.rid: "waiting"} and len(w.writes()) == 1


def test_a_crashed_automatic_round_has_no_stored_result_and_is_not_retried(
    make: Callable[..., PEnv],
) -> None:
    w = make(lost_first_write())
    automatic_attempt(w)
    w.sql("UPDATE rounds SET post_error = NULL WHERE id = ?", w.rid)  # a crash lost the answer
    age(w)
    assert poll_step(w, recheck=yes) == {w.rid: "waiting"} and len(w.writes()) == 1


def test_a_found_round_is_marked_uncertain(make: Callable[..., PEnv]) -> None:
    w = make()
    from tests.test_accept import to_posting

    to_posting(w, automatic=True, actor=AUTO, uncertain=False, post_error=None)
    poll_step(w)
    assert w.intent()["uncertain"] is True and w.row()["state"] == "posting"
    assert len(failed_attention(w)) == 1


def test_a_live_holder_is_left_alone(make: Callable[..., PEnv]) -> None:
    w = make()
    from tests.test_accept import to_posting

    to_posting(w, automatic=True, actor=AUTO, uncertain=False)
    with Store.open(w.root) as store:
        lease = Leases(store).acquire(round_lease_name(w.rid))
        assert poll_step(w, recheck=yes) == {w.rid: "busy"}
        Leases(store).release(lease)
    assert w.intent()["uncertain"] is False and not failed_attention(w)


def test_the_repo_filter_skips_other_repos(make: Callable[..., PEnv]) -> None:
    w = make()
    from tests.test_accept import to_posting

    to_posting(w, automatic=True, actor=AUTO)
    assert poll_step(w, repo="github.com/other/repo") == {w.rid: "skipped"}
    assert not failed_attention(w)


def test_a_cancelled_poll_stops_before_the_next_round(make: Callable[..., PEnv]) -> None:
    w = make()
    from tests.test_accept import to_posting

    to_posting(w, automatic=True, actor=AUTO)
    stop = threading.Event()
    stop.set()
    assert poll_step(w, cancel=stop) == {}


def test_a_poll_that_lost_its_lease_stops(make: Callable[..., PEnv]) -> None:
    from review_watch.leases import LeaseLost

    w = make()
    from tests.test_accept import to_posting

    to_posting(w, automatic=True, actor=AUTO)

    def guard() -> None:
        raise LeaseLost("gone")

    with Store.open(w.root) as store, pytest.raises(LeaseLost):
        post.poll_posting(
            w.f.loaded, store, Leases(store), repo=None, guard=guard, cancel=threading.Event()
        )


def test_a_full_poll_runs_the_posting_step(make: Callable[..., PEnv]) -> None:
    w = make()
    from tests.test_accept import to_posting

    to_posting(w, automatic=True, actor=AUTO)
    code, out, _ = w.cli("poll", "--json")
    assert code == 0 and json.loads(out)["errors"] == []
    assert len(failed_attention(w)) == 1
    code, out, _ = w.cli("poll", "--no-start", "--json")  # the preview posts and fires nothing
    assert code == 0 and len(failed_attention(w)) == 1


def test_one_damaged_round_does_not_stop_the_others(make: Callable[..., PEnv]) -> None:
    from review_watch.items import Items
    from review_watch.rounds import Rounds

    w = make()
    from tests.test_accept import to_posting
    from tests.test_rounds import mk_item

    to_posting(w, automatic=True, actor=AUTO)
    with Store.open(w.root) as store:
        other = mk_item(store, pr_n=2)
        made = Rounds(store, Leases(store), Items(store)).create(
            other, "first_sight", expect_item_state="open", expect_item_rev=0, head_sha=H1,
            base_ref="main", tier=1, tier_reasons=("lines_medium",), max_rounds=3,
        )  # fmt: skip
        sid = made.round.id  # type: ignore[union-attr]
        store.conn.execute(
            "UPDATE rounds SET state = 'posting', queue_reason = NULL, post_intent = 'junk',"
            " created_at = '2019-01-01T00:00:00.000000Z' WHERE id = ?",
            (sid,),
        )
    with Store.open(w.root) as store, pytest.raises(post.PostingFailed):
        post.poll_posting(
            w.f.loaded, store, Leases(store), repo=None, guard=lambda: None,
            cancel=threading.Event(), recheck=yes,
        )  # fmt: skip
    assert len(failed_attention(w)) == 1  # the good round was still handled
    code, out, _ = w.cli("poll", "--json")
    assert code == 0
    assert any(e["code"] == "store_error" for e in json.loads(out)["errors"])
