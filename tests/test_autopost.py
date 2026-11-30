"""The automatic post and approve (#34): what runs after a gate call in the poll cycle, and what
never does. Everything goes through the real gateway against the fake forgectl, gatectl and
pr-comment; no process is started that is not a fake, and nothing posts to a forge."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import audit, autopost, gateway, post
from review_watch.discover import CycleHealth
from review_watch.leases import Leases, round_lease_name
from review_watch.store import Store
from tests import fakes_gatectl as fg
from tests import fakes_pr_comment as fpc
from tests.autopost_harness import (
    APPROVE,
    APPROVE_CONFIG,
    AUTO,
    ENABLED,
    POST,
    AEnv,
    aenv_fixture,
)
from tests.faketools import Toolbox
from tests.finalize_harness import PR1
from tests.post_harness import H1, H2
from tests.schema_helpers import assert_valid

OLD = "2020-01-01T00:00:00.000000Z"


@pytest.fixture
def make(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Callable[..., AEnv]]:
    build = aenv_fixture(tmp_path, fake_tools, monkeypatch, capsys)
    made: list[AEnv] = []

    def tracked(**kw: Any) -> AEnv:
        env = build(**kw)
        made.append(env)
        return env

    yield tracked
    for env in made:
        env.p.f.db.close()


def approving(*faults: dict[str, Any]) -> dict[str, Any]:
    """A pr-comment that allows automatic approvals for the repo (its own switch)."""
    return fpc.world(
        [fpc.pr_state(PR1, head_sha=H1)], config={"allow_auto_approve": True}, faults=faults
    )


def make_approving(make: Callable[..., AEnv], **kw: Any) -> AEnv:
    w = make(extra=APPROVE_CONFIG, **kw)
    w.p.set_pc(approving(*kw.get("pc_faults", ())))
    return w


def after_gate(monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    """Run ``action`` right after the real ``gatectl check`` returns: the world changes while the
    gate call (which can take minutes) is out."""
    real = gateway.gatectl

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        if args[1][0] == "check":
            action()
        return result

    monkeypatch.setattr(gateway, "gatectl", wrapper)


def argvs(w: AEnv) -> list[list[str]]:
    return [list(c.argv) for c in w.p.review_calls()]


def failed_attention(w: AEnv) -> list[dict[str, Any]]:
    return [a for a in w.p.sent("post-attention") if a["reason"] == "post_failed"]


def untouched(w: AEnv, *, state: str = "drafted") -> None:
    """Nothing was posted: no write reached pr-comment and the round is where the human left it."""
    assert w.p.writes() == [] and w.state() == state
    assert w.p.row()["post_intent"] is None
    assert not any(r["action"] == "auto_post" for r in w.p.audit())


def warnings(w: AEnv) -> list[dict[str, Any]]:
    """The ``warning`` log events of the store (what the automatic step writes for a failure)."""
    with Store.open(w.p.root) as store:
        rows = store.conn.execute(
            "SELECT data, level FROM events WHERE kind = 'warning' ORDER BY id"
        ).fetchall()
    return [json.loads(r[0]) | {"level": r[1]} for r in rows]


# --- the post -----------------------------------------------------------------------------------


def test_an_enforced_allow_posts_the_unedited_draft_without_approve(
    make: Callable[..., AEnv],
) -> None:
    w = make()
    report = w.step()
    assert report.auto == {"posted": 1} and w.state() == "posted"
    dry, write = argvs(w)
    assert "--dry-run" in dry and "--dry-run" not in write
    assert "--approve" not in dry + write
    gd = w.records()["post_gate"]["decision_id"]
    for argv in (dry, write):
        assert argv[argv.index("--actor") + 1] == AUTO
        assert f"--decision-id={gd}" in argv
        assert argv[argv.index("--expected-head") + 1] == H1
    assert "--yes" in write and "--expect-plan" in write and "--json" in write
    (hook,) = w.p.outbox("post-post")
    assert hook.payload["automatic"] is True and hook.payload["decision_ids"] == [gd]
    assert not failed_attention(w)
    assert len(w.checks()) == 1  # one gate call: the approve policy is not enabled


def test_the_audit_pair_of_an_automatic_post_is_auto_post_by_the_post_policy(
    make: Callable[..., AEnv],
) -> None:
    w = make()
    w.step()
    records = w.p.audit()
    assert [(r["phase"], r["action"], r["actor"]) for r in records] == [
        ("attempted", "auto_post", AUTO),
        ("outcome", "auto_post", AUTO),
    ]
    assert records[0]["decision_id"] == [w.records()["post_gate"]["decision_id"]]
    for record in records:
        assert_valid(record, "audit")


def test_the_post_uses_revision_one_and_the_intent_stores_it(make: Callable[..., AEnv]) -> None:
    w = make()
    w.step()
    intent = json.loads(w.p.row()["post_intent"])
    assert intent["automatic"] is True and intent["revision"] == 1 and intent["approve"] is False
    assert intent["actor"] == AUTO and intent["attempts"] == 1
    assert intent["decision_ids"] == [w.records()["post_gate"]["decision_id"]]


def test_the_argv_holds_ids_shas_and_flags_only_never_the_draft_text(
    make: Callable[..., AEnv],
) -> None:
    w = make()
    w.step()
    text = " ".join(a for argv in argvs(w) for a in argv)
    assert "A review." not in text and "Consider this" not in text


def test_a_gate_called_twice_never_posts_twice(make: Callable[..., AEnv]) -> None:
    w = make()
    w.step()
    w.step()
    w.step()
    assert len(w.p.writes()) == 1 and len(w.checks()) == 1


# --- approve ------------------------------------------------------------------------------------


def test_both_gates_enforced_allow_and_the_approve_rules_add_approve(
    make: Callable[..., AEnv],
) -> None:
    w = make_approving(make)
    w.step()
    assert w.state() == "posted"
    dry, write = argvs(w)
    assert "--approve" in dry and "--approve" in write
    records = w.records()
    ids = [records["post_gate"]["decision_id"], records["approve_gate"]["decision_id"]]
    assert [a for a in write if a.startswith("--decision-id=")] == [
        f"--decision-id={i}" for i in ids
    ]
    assert json.loads(w.p.row()["post_intent"])["approve"] is True
    assert [c.extra.get("policy") for c in w.checks()] == [POST, APPROVE]


def test_approve_needs_a_second_fresh_binding_before_the_approve_gate_and_a_third_to_post(
    make: Callable[..., AEnv],
) -> None:
    w = make_approving(make)
    w.step()
    # whoami, show, snapshot, files per binding: gate (post rules), approve gate, post time
    reads = w.forge_reads()
    assert reads.count("files") >= 3 and reads.count("snapshot") >= 3


def test_an_approve_gate_that_denies_posts_without_approve_and_without_its_id(
    make: Callable[..., AEnv],
) -> None:
    w = make_approving(
        make,
        gatectl=fg.world({POST: fg.policy(), APPROVE: fg.policy(decision="deny")}),
    )
    w.step()
    assert w.state() == "posted"
    dry, write = argvs(w)
    assert "--approve" not in dry + write
    approve_id = w.records()["approve_gate"]["decision_id"]
    assert approve_id is not None and not any(approve_id in a for a in dry + write)
    assert json.loads(w.p.row()["post_intent"])["approve"] is False


def test_a_shadow_approve_gate_is_called_and_recorded_but_never_acts(
    make: Callable[..., AEnv],
) -> None:
    w = make_approving(make, gatectl=fg.world({POST: fg.policy(), APPROVE: fg.policy("shadow")}))
    w.step()
    approve = w.records()["approve_gate"]
    assert approve["state"] == "shadow" and approve["decision_id"] is not None
    dry, write = argvs(w)
    assert "--approve" not in dry + write
    assert not any(approve["decision_id"] in a for a in dry + write)  # a shadow id never in argv
    assert w.state() == "posted"


def test_a_shadow_post_gate_with_allow_calls_the_approve_gate_in_shadow_and_posts_nothing(
    make: Callable[..., AEnv],
) -> None:
    w = make_approving(make, gatectl=fg.scenario("shadow_allow"))
    w.step()
    records = w.records()
    assert (
        records["post_gate"]["state"] == "shadow" and records["approve_gate"]["state"] == "shadow"
    )
    assert [c.extra.get("policy") for c in w.checks()] == [POST, APPROVE]
    assert w.p.review_calls() == []  # no pr-comment call at all, not even a dry run
    untouched(w)


def test_approve_is_refused_when_the_approve_hard_rules_fail_at_post_time(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make_approving(make)
    # the author stops being trusted for approve between the approve gate and the post: the
    # post rules still pass, the approve rules do not
    after_gate_calls = {"n": 0}
    real = gateway.gatectl

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        if args[1][0] == "check" and args[1][1] == APPROVE:
            after_gate_calls["n"] += 1
            w.set_world(paths=("src/app.py", "docs/readme.md"))  # off the approve allowlist
        return result

    monkeypatch.setattr(gateway, "gatectl", wrapper)
    w.step()
    assert after_gate_calls["n"] == 1 and w.state() == "posted"
    dry, write = argvs(w)
    assert "--approve" not in dry + write  # posted as a plain review
    assert json.loads(w.p.row()["post_intent"])["decision_ids"] == [
        w.records()["post_gate"]["decision_id"]
    ]


def test_auto_approve_disabled_in_config_posts_without_approve(make: Callable[..., AEnv]) -> None:
    w = make(extra=ENABLED)  # no auto_approve
    w.step()
    assert "--approve" not in " ".join(a for argv in argvs(w) for a in argv)
    assert [c.extra.get("policy") for c in w.checks()] == [POST]


# --- what is never automatic --------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario", ["enforced_deny", "enforced_escalate", "off", "not_applicable"]
)
def test_a_gate_that_does_not_allow_leaves_the_draft_for_the_human(
    make: Callable[..., AEnv], scenario: str
) -> None:
    w = make(gatectl=fg.scenario(scenario))
    report = w.step()
    assert report.auto == {"not_allowed": 1}
    assert w.p.review_calls() == []
    untouched(w)


def test_a_gate_warning_leaves_the_draft_for_the_human(make: Callable[..., AEnv]) -> None:
    w = make(gatectl=fg.scenario("warning"))
    w.step()
    assert w.p.review_calls() == [] and "gate_warning" in w.records()["auto_blocked_by"]
    untouched(w)


def test_a_failed_gate_call_posts_nothing(make: Callable[..., AEnv]) -> None:
    broken = fg.world(
        {POST: fg.policy()}, faults=[fg.fault(command="check", error={"code": "internal"})]
    )
    w = make(gatectl=broken)
    w.step()
    assert w.records()["post_gate"]["error"] == "gate_error"
    assert w.p.review_calls() == []
    untouched(w)


def test_a_missing_gatectl_posts_nothing(make: Callable[..., AEnv], fake_tools: Toolbox) -> None:
    w = make()
    fake_tools.remove("gatectl")
    w.step()
    assert w.p.review_calls() == []
    untouched(w)


def test_the_kill_switch_in_config_stops_everything(
    make: Callable[..., AEnv], tmp_path: Path
) -> None:
    w = make()
    off = tmp_path / "off.yaml"
    off.write_text(w.p.f.config.read_text().replace("enabled: true", "enabled: false"))
    w.step(config=str(off))
    assert w.checks() == [] and w.p.review_calls() == []
    untouched(w)


def test_an_edited_round_is_never_gated_or_posted(make: Callable[..., AEnv]) -> None:
    w = make()
    w.sql("UPDATE rounds SET edited = 1 WHERE id = ?", w.p.rid)
    w.step()
    assert w.checks() == [] and w.p.review_calls() == []
    assert w.records()["auto_blocked_by"] == ["edited"]
    untouched(w)


def test_a_reanchored_round_is_never_gated_or_posted(make: Callable[..., AEnv]) -> None:
    w = make()
    w.sql("UPDATE rounds SET reanchored = 1 WHERE id = ?", w.p.rid)
    w.step()
    assert w.checks() == [] and w.p.review_calls() == []
    assert w.records()["auto_blocked_by"] == ["reanchored"]
    untouched(w)


@pytest.mark.parametrize(
    ("paths", "code"),
    [(("Makefile",), "off_limits"), (("src/app.py", ".github/workflows/ci.yml"), "off_limits")],
)
def test_an_off_limits_path_blocks_before_any_gate_call(
    make: Callable[..., AEnv], paths: tuple[str, ...], code: str
) -> None:
    w = make()
    w.set_world(paths=paths)
    w.step()
    assert w.checks() == [] and code in w.records()["auto_blocked_by"]
    untouched(w)


def test_tier_three_is_never_automatic_whatever_the_configured_limit(
    make: Callable[..., AEnv],
) -> None:
    w = make(extra=ENABLED + "max_post_tier: 3\n")
    w.set_world(author_association="NONE")  # an outside contributor: tier 3
    w.step()
    assert w.checks() == [] and "tier_too_high" in w.records()["auto_blocked_by"]
    untouched(w)


def test_a_bot_author_and_own_pr_are_never_automatic(make: Callable[..., AEnv]) -> None:
    w = make()
    w.set_world(author_is_bot=True)
    w.step()
    assert w.checks() == [] and "bot_author" in w.records()["auto_blocked_by"]
    untouched(w)


def test_a_request_changes_draft_is_never_posted_automatically(make: Callable[..., AEnv]) -> None:
    w = make()
    with Store.open(w.p.root) as store:
        blob = store.get_revision(w.p.rid, 1)
        doc = json.loads(blob)
        doc["event"] = "request_changes"
        data = json.dumps(doc).encode()
        import hashlib

        store.conn.execute(
            "UPDATE revisions SET blob = ?, sha256 = ?, size = ? WHERE round_id = ? AND n = 1",
            (data, hashlib.sha256(data).hexdigest(), len(data), w.p.rid),
        )
    w.step()
    assert w.p.review_calls() == []
    assert "automatic_request_changes" in w.records()["auto_blocked_by"]
    untouched(w)


# --- the world changes while the gate call is out (TOCTOU) --------------------------------------


def test_ci_turning_red_during_the_gate_call_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    after_gate(monkeypatch, lambda: w.set_world(ci="failing"))  # a 10-minute gate call, say
    w.step()
    assert len(w.checks()) == 1  # the gate allowed on the facts it saw
    assert w.p.review_calls() == []
    assert "ci_not_passing" in w.records()["auto_blocked_by"]
    untouched(w)


def test_the_head_moving_during_the_gate_call_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    after_gate(monkeypatch, lambda: w.set_world(head=H2))
    w.step()
    assert w.p.review_calls() == []
    assert "head_moved_since_draft" in w.records()["auto_blocked_by"]
    untouched(w)


def test_the_files_changing_head_during_the_gate_call_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    after_gate(monkeypatch, lambda: w.set_world(files_head=H2))  # files of another head
    w.step()
    assert w.p.review_calls() == []
    assert "facts_unbound" in w.records()["auto_blocked_by"]
    untouched(w)


def test_a_higher_tier_than_the_gate_saw_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    five = tuple(f"src/m{i}.py" for i in range(5))  # files_medium: tier 1, still within the limit
    after_gate(monkeypatch, lambda: w.set_world(paths=five))
    w.step()
    assert w.p.review_calls() == []
    assert "facts_unbound" in w.records()["auto_blocked_by"]
    untouched(w)


def raise_tier_after_the_post_gate(w: AEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """The world goes to tier 1 right after the first (post) gate call: the approve gate then
    runs on the raised tier and used to overwrite the tier the post gate saw."""
    five = tuple(f"src/m{i}.py" for i in range(5))
    calls = {"n": 0}

    def once() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            w.set_world(paths=five)

    after_gate(monkeypatch, once)


def test_a_higher_tier_after_the_post_gate_with_the_approve_gate_enabled_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make_approving(make)
    raise_tier_after_the_post_gate(w, monkeypatch)
    w.step()
    assert w.p.review_calls() == []
    assert "facts_unbound" in w.records()["auto_blocked_by"]
    untouched(w)


def test_the_tier_the_post_gate_saw_is_stored_and_the_approve_call_keeps_it(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make_approving(make)
    raise_tier_after_the_post_gate(w, monkeypatch)
    w.step()
    assert w.records()["post_gate_tier"] == 0


def test_a_new_off_limits_path_during_the_gate_call_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    after_gate(monkeypatch, lambda: w.set_world(paths=("Makefile",)))
    w.step()
    assert w.p.review_calls() == []
    assert "off_limits" in w.records()["auto_blocked_by"]
    untouched(w)


def test_an_edit_after_the_gate_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    after_gate(
        monkeypatch,
        lambda: w.sql("UPDATE rounds SET edited = 1, revision = 2, rev = rev + 1 WHERE id = ?",
                      w.p.rid),
    )  # fmt: skip
    w.step()
    assert w.p.review_calls() == []
    untouched(w)


def test_an_edit_between_the_dry_run_and_the_compare_and_set_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    real = post.Poster.dry_run

    def edit_after(self: post.Poster, *args: Any, **kwargs: Any) -> Any:
        reply = real(self, *args, **kwargs)
        w.sql("UPDATE rounds SET edited = 1, revision = 2, rev = rev + 1 WHERE id = ?", w.p.rid)
        return reply

    monkeypatch.setattr(post.Poster, "dry_run", edit_after)
    report = w.step()
    assert report.auto == {"moved": 1}
    assert len(w.p.dry_runs()) == 1 and w.p.writes() == []
    assert w.state() == "drafted" and w.p.row()["post_intent"] is None


def test_a_head_move_between_the_dry_run_and_the_compare_and_set_posts_nothing(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    real = post.Poster.dry_run

    def move_after(self: post.Poster, *args: Any, **kwargs: Any) -> Any:
        reply = real(self, *args, **kwargs)
        w.sql("UPDATE rounds SET head_sha = ?, rev = rev + 1 WHERE id = ?", H2, w.p.rid)
        return reply

    monkeypatch.setattr(post.Poster, "dry_run", move_after)
    w.step()
    assert w.p.writes() == [] and w.p.row()["post_intent"] is None


def test_another_poller_holding_the_round_posts_nothing_twice(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    real = post.Poster.dry_run
    held: list[Any] = []

    def other_poller(self: post.Poster, *args: Any, **kwargs: Any) -> Any:
        reply = real(self, *args, **kwargs)
        with Store.open(w.p.root) as store:
            held.append(Leases(store).acquire(round_lease_name(w.p.rid)))
        return reply

    monkeypatch.setattr(post.Poster, "dry_run", other_poller)
    report = w.step()
    assert report.auto == {"busy": 1} and w.p.writes() == []
    assert w.state() == "drafted" and w.p.row()["post_intent"] is None
    assert held


def test_two_pollers_post_once(make: Callable[..., AEnv]) -> None:
    w = make()
    w.step()
    # a second poller finds a posted round: no gate call, no pr-comment call
    calls = len(w.p.review_calls())
    w.step()
    assert len(w.p.review_calls()) == calls and len(w.checks()) == 1


# --- crashes, deadlines, cancellation ------------------------------------------------------------


def test_a_crash_between_the_gate_and_the_post_leaves_a_draft_and_no_second_gate_call(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()

    def crash(self: autopost.AutoStep, round_id: str) -> str:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(autopost.AutoStep, "_auto", crash)
        with pytest.raises(KeyboardInterrupt):
            w.step()
    assert w.state() == "drafted" and len(w.checks()) == 1
    w.step()  # the next cycle: the record is final, so no gate call and no automatic post
    w.step()
    assert len(w.checks()) == 1 and w.p.review_calls() == []
    untouched(w)


def test_a_gate_record_from_an_earlier_cycle_never_posts(make: Callable[..., AEnv]) -> None:
    w = make(gatectl=fg.scenario("enforced_deny"))
    w.step()  # a deny
    rec = w.records()
    rec["post_gate"].update(decision="allow", enforced=True, state="enforced")
    w.sql("UPDATE rounds SET gate_records = ? WHERE id = ?", json.dumps(rec), w.p.rid)
    w.step()  # an allow nobody called in this cycle: the human decides
    assert w.p.review_calls() == []
    untouched(w)


def test_the_cycle_deadline_after_the_gate_leaves_the_draft_for_the_human(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()

    def expire() -> None:
        w.health.deadline = 0.0
        w.health._clock = lambda: 1.0  # pyright: ignore[reportPrivateUsage]

    after_gate(monkeypatch, expire)
    report = w.step()
    assert report.auto == {"deadline": 1} and w.p.review_calls() == []
    untouched(w)


def test_a_paused_host_leaves_the_draft_for_the_human(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    after_gate(monkeypatch, lambda: w.health.note_failure("github.com", "rate_limited"))
    report = w.step()
    assert report.auto == {"host_paused": 1} and w.p.review_calls() == []
    untouched(w)


def test_a_cancelled_poll_leaves_the_draft_for_the_human(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    stop = threading.Event()
    after_gate(monkeypatch, stop.set)
    w.step(cancel=stop)
    assert w.p.review_calls() == []
    untouched(w)


def test_a_lost_poll_lease_stops_the_flow(make: Callable[..., AEnv]) -> None:
    from review_watch.leases import LeaseLost

    w = make()
    calls = {"n": 0}

    def guard() -> None:
        calls["n"] += 1
        if calls["n"] > 3:  # after the gate step's own checks
            raise LeaseLost("gone")

    with Store.open(w.p.root) as store, pytest.raises(LeaseLost):
        autopost.AutoStep(
            store=store, leases=Leases(store), loaded=w.p.f.loaded, health=w.health,
            cancel=threading.Event(), guard=guard, on_error=lambda *a: None,
        ).run()  # fmt: skip
    assert w.p.writes() == []


# --- pr-comment trouble -------------------------------------------------------------------------


def test_a_refused_dry_run_leaves_the_draft_and_makes_no_write(make: Callable[..., AEnv]) -> None:
    refusal = fpc.fault(
        command="review", mode="dry_run", error=fpc.error("refused", reason="stale_head")
    )
    w = make(pc_faults=(refusal,))
    report = w.step()
    assert report.auto == {"dry_run_failed": 1}
    assert w.p.writes() == [] and w.state() == "drafted" and w.p.row()["post_intent"] is None
    assert not failed_attention(w)


def test_hostile_dry_run_output_posts_nothing(make: Callable[..., AEnv]) -> None:
    junk = fpc.fault(command="review", mode="dry_run", raw={"stdout": "{not json", "exit": 0})
    w = make(pc_faults=(junk,))
    w.step()
    assert w.p.writes() == [] and w.state() == "drafted"


def test_a_missing_pr_comment_leaves_the_draft_without_an_error(
    make: Callable[..., AEnv], fake_tools: Toolbox
) -> None:
    w = make()
    fake_tools.remove("pr-comment")
    report = w.step()
    assert report.auto == {"tool_unavailable": 1} and w.errors == []
    assert w.state() == "drafted" and warnings(w) == []


def test_a_refusal_of_the_first_write_goes_back_and_fires_post_failed_once(
    make: Callable[..., AEnv],
) -> None:
    refusal = fpc.fault(
        command="review", mode="write", nth=1, error=fpc.error("refused", reason="plan_changed")
    )
    w = make(pc_faults=(refusal,))
    report = w.step()
    assert report.auto == {"refused": 1} and w.state() == "drafted"
    assert len(failed_attention(w)) == 1
    w.step()  # no second automatic attempt, no second gate call
    assert len(w.p.writes()) == 1 and len(w.checks()) == 1 and len(failed_attention(w)) == 1


def test_a_failed_dry_run_writes_one_warning_with_the_code_and_exit_only(
    make: Callable[..., AEnv],
) -> None:
    refusal = fpc.fault(
        command="review", mode="dry_run", error=fpc.error("refused", reason="stale_head")
    )
    w = make(pc_faults=(refusal,))
    report = w.step()
    assert report.auto == {"dry_run_failed": 1} and w.errors == []
    (event,) = warnings(w)
    assert event["level"] == "warn" and event["code"] == "auto_post_dry_run_failed"
    assert event["key"] == "exit_20:refused" and event["round"] == w.p.rid
    assert_valid(event | {"ts": OLD, "event": "warning"}, "log")  # no raw text anywhere


def test_a_dry_run_with_a_lost_answer_writes_one_warning(make: Callable[..., AEnv]) -> None:
    junk = fpc.fault(command="review", mode="dry_run", raw={"stdout": "{not json", "exit": 0})
    w = make(pc_faults=(junk,))
    w.step()
    (event,) = warnings(w)
    assert event["code"] == "auto_post_dry_run_failed" and event["key"] == "malformed"


def test_a_tool_error_writes_one_warning_and_the_error_entry(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch.errors import CliError

    def boom(self: autopost.AutoStep, round_id: str) -> str:
        raise CliError("failed", "something broke")

    w = make()
    monkeypatch.setattr(autopost.AutoStep, "_auto", boom)
    report = w.step()
    assert report.auto == {"tool_error": 1} and len(w.errors) == 1
    (event,) = warnings(w)
    assert event["code"] == "auto_post_tool_error" and event["key"] == "failed"


def test_an_os_error_in_the_automatic_step_is_a_tool_error_and_the_step_goes_on(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()

    def flaky(self: autopost.AutoStep, round_id: str) -> str:
        if round_id == "first":
            raise OSError(28, "No space left on device")
        return "posted"

    monkeypatch.setattr(autopost.AutoStep, "_auto", flaky)
    with Store.open(w.p.root) as store:
        step = autopost.AutoStep(
            store=store, leases=Leases(store), loaded=w.p.f.loaded, health=w.health,
            cancel=threading.Event(), guard=lambda: None, on_error=lambda *a: w.errors.append(a),
        )  # fmt: skip
        report = autopost.gate.GateReport(gated=["first", w.p.rid])
        step._after_gate("first", report)  # pyright: ignore[reportPrivateUsage]
        step._after_gate(w.p.rid, report)  # pyright: ignore[reportPrivateUsage]
    assert report.auto == {"tool_error": 1, "posted": 1}


def test_an_os_error_while_posting_leaves_the_draft_and_does_not_raise(
    make: Callable[..., AEnv], monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: Any, **kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    w = make()
    # past the dry run, inside ``Poster.attempt``: the audit entry opens just before the spawn
    monkeypatch.setattr(audit.AuditWriter, "attempt", full)
    report = w.step()
    assert report.auto == {"tool_error": 1} and w.errors == []
    (event,) = warnings(w)
    assert event["code"] == "auto_post_tool_error" and event["key"] == "io_error"
    untouched(w)


def test_a_too_old_pr_comment_blocks_every_automatic_post_without_a_dry_run(
    make: Callable[..., AEnv],
) -> None:
    w = make()
    w.p.set_pc(fpc.world([fpc.pr_state(PR1, head_sha=H1)], version="9.9.9"))
    report = w.step()
    assert report.auto == {"tool_unavailable": 1} and w.errors == []
    assert w.p.review_calls() == [] and w.p.dry_runs() == []
    untouched(w)
    assert w.records().get("auto_blocked_by") == []  # nothing stored: the launch step reports


@pytest.mark.parametrize("name", ["quick_action_ran", "approved_stale_head", "audit_failed_posted"])
def test_a_landed_warning_posts_and_fires_post_failed_with_its_code(
    make: Callable[..., AEnv], name: str
) -> None:
    w = make()
    w.p.set_pc(fpc.scenario(name) | {"prs": [fpc.pr_state(PR1, head_sha=H1)]})
    w.step()
    assert w.state() == "posted"
    (attention,) = failed_attention(w)
    assert attention["details"]["code"] == {"audit_failed_posted": "audit_failed"}.get(name, name)
    assert_valid(attention, "hooks/post-attention")
    stored = json.loads(w.p.row()["post_result"])
    assert stored["warnings"] == [attention["details"]["code"]]


# --- the retry of an interrupted automatic post (poll's posting step) ---------------------------


def lost_first_write() -> dict[str, Any]:
    return fpc.fault(
        command="review", mode="write", nth=1, error=fpc.error("outcome_unknown"), lands=False
    )


def age(w: AEnv) -> None:
    intent = json.loads(w.p.row()["post_intent"]) | {"call_started_at": OLD}
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.p.rid)


def retry(
    w: AEnv, *, config: str | None = None, health: CycleHealth | None = None
) -> dict[str, str]:
    from review_watch.config import load_config

    loaded = w.p.f.loaded if config is None else load_config(config)
    with Store.open(w.p.root) as store:
        return post.poll_posting(
            loaded, store, Leases(store), repo=None, guard=lambda: None, cancel=threading.Event(),
            recheck=autopost.make_recheck(store, loaded, health or w.health),
        )  # fmt: skip


def interrupted(make: Callable[..., AEnv], **kw: Any) -> AEnv:
    """An automatic post whose first call's answer was lost, left ``posting`` and aged past the
    wait, with the call a retry may repeat (``same_command``)."""
    w = make(pc_faults=(lost_first_write(),), **kw)
    w.step()
    assert w.state() == "posting"
    w.sql(
        "UPDATE rounds SET post_error = ? WHERE id = ?",
        json.dumps({"exit_code": 12, "code": "rate_limited", "reason": None, "landed": False,
                    "retry": "same_command", "at": OLD}),
        w.p.rid,
    )  # fmt: skip
    age(w)
    return w


def test_poll_retries_an_interrupted_automatic_post_after_the_recheck(
    make: Callable[..., AEnv],
) -> None:
    w = interrupted(make)
    before = len(w.forge_reads())
    assert retry(w) == {w.p.rid: "posted"}
    assert w.state() == "posted" and len(w.p.writes()) == 2
    assert len(w.forge_reads()) > before  # a fresh binding, not a stored fact
    first, again = (list(c.argv) for c in w.p.writes())
    i = first.index("--draft-file") + 1
    assert first[:i] == again[:i] and first[i + 1 :] == again[i + 1 :]  # the same command
    assert [r["phase"] for r in w.p.audit()] == ["attempted", "outcome"] * 2
    assert {r["action"] for r in w.p.audit()} == {"auto_post"}


def test_the_retry_compares_the_tier_the_post_gate_saw_not_the_stored_one(
    make: Callable[..., AEnv],
) -> None:
    w = interrupted(make)
    # the approve gate (or a block) raised the stored tier; the world is at that tier now too
    w.sql("UPDATE rounds SET tier = 1 WHERE id = ?", w.p.rid)
    w.set_world(paths=tuple(f"src/m{i}.py" for i in range(5)))
    assert retry(w) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_cli_poll_retries_an_interrupted_automatic_post(make: Callable[..., AEnv]) -> None:
    w = interrupted(make)
    before = len(w.forge_reads())
    code, out, _ = w.p.cli("poll", "--json")
    assert code == 0, out
    assert w.state() == "posted" and len(w.p.writes()) == 2
    assert len(w.forge_reads()) > before  # forgectl was read again for the recheck


RECHECK_BLOCKS: list[tuple[str, Callable[[AEnv], None]]] = [
    ("ci red", lambda w: w.set_world(ci="failing")),
    ("head moved", lambda w: w.set_world(head=H2)),
    ("files of another head", lambda w: w.set_world(files_head=H2)),
    ("off limits", lambda w: w.set_world(paths=("Makefile",))),
    ("a bot author", lambda w: w.set_world(author_is_bot=True)),
    ("a closed pr", lambda w: w.set_world(state="closed")),
    ("a retargeted base", lambda w: w.set_world(base="release")),
    ("an edited round", lambda w: w.sql("UPDATE rounds SET edited = 1")),
    ("a re-anchored round", lambda w: w.sql("UPDATE rounds SET reanchored = 1")),
    ("tier 3", lambda w: w.sql("UPDATE rounds SET tier = 3")),
    (
        "a higher tier than the gate saw",
        lambda w: w.set_world(paths=tuple(f"s/{i}.py" for i in range(5))),
    ),
    (
        "a shadow post gate",
        lambda w: w.sql(
            "UPDATE rounds SET gate_records = json_set(gate_records, '$.post_gate.state', 'shadow',"
            " '$.post_gate.enforced', json('false'))"
        ),
    ),
    (
        "a gate warning",
        lambda w: w.sql(
            "UPDATE rounds SET gate_records = json_set(gate_records, '$.post_gate.warnings',"
            " json('[\"definition_changed\"]'))"
        ),
    ),
    (
        "another decision id",
        lambda w: w.sql(
            "UPDATE rounds SET gate_records = json_set(gate_records, '$.post_gate.decision_id',"
            " 'gd-bbbbbbbbbbbb')"
        ),
    ),
    (
        "another actor",
        lambda w: w.sql(
            "UPDATE rounds SET post_intent = json_set(post_intent, '$.actor', 'auto:other')"
        ),
    ),
]  # fmt: skip


@pytest.mark.parametrize(
    "block", [b[1] for b in RECHECK_BLOCKS], ids=[b[0] for b in RECHECK_BLOCKS]
)
def test_a_failed_recheck_leaves_the_round_posting_for_a_human(
    make: Callable[..., AEnv], block: Callable[[AEnv], None]
) -> None:
    w = interrupted(make)
    block(w)
    assert retry(w) == {w.p.rid: "waiting"}
    assert len(w.p.writes()) == 1 and w.state() == "posting"
    assert len(failed_attention(w)) == 1


def test_a_missing_forgectl_fails_the_recheck_closed(
    make: Callable[..., AEnv], fake_tools: Toolbox
) -> None:
    w = interrupted(make)
    fake_tools.remove("forgectl")
    assert retry(w) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_disabling_auto_post_before_the_retry_stops_it(
    make: Callable[..., AEnv], tmp_path: Path
) -> None:
    w = interrupted(make)
    off = tmp_path / "off.yaml"
    off.write_text(w.p.f.config.read_text().replace("enabled: true", "enabled: false"))
    assert retry(w, config=str(off)) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_disabling_auto_approve_before_the_retry_stops_it(
    make: Callable[..., AEnv], tmp_path: Path
) -> None:
    w = make_approving(make, pc_faults=(lost_first_write(),))
    w.step()
    assert json.loads(w.p.row()["post_intent"])["approve"] is True
    w.sql(
        "UPDATE rounds SET post_error = ? WHERE id = ?",
        json.dumps({"exit_code": 12, "code": "rate_limited", "reason": None, "landed": False,
                    "retry": "same_command", "at": OLD}),
        w.p.rid,
    )  # fmt: skip
    age(w)
    off = tmp_path / "noapprove.yaml"
    text = w.p.f.config.read_text().replace(
        "auto_approve:\n  enabled: true", "auto_approve:\n  enabled: false"
    )
    off.write_text(text)
    assert retry(w, config=str(off)) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_an_approve_retry_needs_the_approve_rules_to_still_hold(make: Callable[..., AEnv]) -> None:
    w = make_approving(make, pc_faults=(lost_first_write(),))
    w.step()
    w.sql(
        "UPDATE rounds SET post_error = ? WHERE id = ?",
        json.dumps({"exit_code": 12, "code": "rate_limited", "reason": None, "landed": False,
                    "retry": "same_command", "at": OLD}),
        w.p.rid,
    )  # fmt: skip
    age(w)
    w.set_world(paths=("src/app.py", "docs/readme.md"))  # post rules pass, approve rules do not
    assert retry(w) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_a_human_intent_is_never_retried_by_the_recheck(make: Callable[..., AEnv]) -> None:
    w = interrupted(make)
    intent = json.loads(w.p.row()["post_intent"]) | {"automatic": False}
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.p.rid)
    assert retry(w) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_the_recheck_never_retries_a_reanchored_intent(make: Callable[..., AEnv]) -> None:
    w = interrupted(make)
    intent = json.loads(w.p.row()["post_intent"]) | {"reanchor_to": H2}
    w.sql("UPDATE rounds SET post_intent = ? WHERE id = ?", json.dumps(intent), w.p.rid)
    assert retry(w) == {w.p.rid: "waiting"} and len(w.p.writes()) == 1


def test_a_closed_pr_under_posting_closes_the_round_and_is_never_retried(
    make: Callable[..., AEnv],
) -> None:
    w = interrupted(make)
    w.set_world(state="closed")
    assert retry(w) == {w.p.rid: "waiting"}
    assert len(w.p.writes()) == 1  # no pr-comment write for a PR that is gone
    code, out, _ = w.p.cli("poll", "--json")
    assert code == 0, out
    assert len(w.p.writes()) == 1
    assert w.state() == "closed" and w.p.row()["post_unconfirmed"] == 1


# --- poll end to end ----------------------------------------------------------------------------


def test_a_full_poll_gates_and_posts_a_drafted_round(make: Callable[..., AEnv]) -> None:
    w = make()
    code, out, _ = w.p.cli("poll", "--json")
    assert code == 0, out
    assert json.loads(out)["errors"] == []
    assert w.state() == "posted" and len(w.p.writes()) == 1 and len(w.checks()) == 1
    code, out, _ = w.p.cli("poll", "--json")
    assert code == 0 and len(w.p.writes()) == 1 and len(w.checks()) == 1


def test_poll_no_start_gates_and_posts_nothing(make: Callable[..., AEnv]) -> None:
    w = make()
    code, _, _ = w.p.cli("poll", "--no-start", "--json")
    assert code == 0 and w.checks() == [] and w.p.review_calls() == []
    untouched(w)


def test_a_round_finalized_by_show_is_gated_and_posted_by_the_next_poll(
    make: Callable[..., AEnv],
) -> None:
    w = make(finalize=False)
    assert w.state() == "running"
    code, out, _ = w.p.cli("show", w.p.rid, "--json")  # finalizes the round: it is drafted now
    assert code == 0, out
    assert w.state() == "drafted" and w.checks() == []
    w.tune()
    code, out, _ = w.p.cli("poll", "--json")
    assert code == 0, out
    assert w.state() == "posted" and len(w.checks()) == 1 and len(w.p.writes()) == 1
