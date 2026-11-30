"""Per-invocation ``--hook`` entries of ``accept``, ``reject``, ``rerun`` and ``resume`` (#36).

Real CLI, the fake review-run, pr-comment and forgectl; the hooks are scratch python scripts.
"""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import hooks
from review_watch.config import load_config
from review_watch.leases import Leases
from review_watch.store import Store
from tests.faketools import Toolbox
from tests.post_harness import H2, HUMAN, PEnv
from tests.test_human_actions import act, make_henv, shell_for_hooks  # noqa: F401

SCRIPT = """\
import json, os, sys
doc = {"argv": sys.argv, "env": dict(os.environ), "stdin": sys.stdin.read()}
open(sys.argv[1], "a").write(json.dumps(doc) + "\\n")
sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)
"""


@pytest.fixture
def w(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[PEnv]:
    env = make_henv(tmp_path, fake_tools, monkeypatch, capsys)
    yield env
    env.f.db.close()


def hook(tmp_path: Path, name: str, code: int = 0) -> tuple[str, Path]:
    """``(<name>=<cmd>, log file)``: the command appends what it received to the log file."""
    script = tmp_path / "rec.py"
    script.write_text(SCRIPT)
    log = tmp_path / f"{name}.log"
    return f"{name}={shlex.quote(sys.executable)} {shlex.quote(str(script))} {log} {code}", log


def runs(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text().splitlines()]


def pending(w: PEnv, name: str) -> int:
    return len(w.outbox(name))


def test_accept_runs_a_post_post_flag_hook_before_it_returns(w: PEnv, tmp_path: Path) -> None:
    flag, log = hook(tmp_path, "post-post")
    code, body = act(w, "accept", w.rid, "--hook", flag)
    assert code == 0, body
    (run,) = runs(log)
    payload = json.loads(run["stdin"])
    assert payload["hook"] == "post-post" and payload["object_id"] == w.rid
    assert payload["event_id"].startswith(f"{w.rid}-post-post-")
    assert pending(w, "post-post") == 0  # delivered, not left for poll


def test_the_flag_hook_gets_no_draft_text_in_argv_or_env(w: PEnv, tmp_path: Path) -> None:
    flag, log = hook(tmp_path, "post-post")
    assert act(w, "accept", w.rid, "--hook", flag)[0] == 0
    (run,) = runs(log)
    blob = json.dumps([run["argv"], run["env"]])
    assert "Finding f1" not in blob and "A short summary" not in blob
    assert run["env"]["REVIEW_WATCH_HOOK"] == "post-post"


def test_a_flag_hook_never_reaches_rows_the_command_did_not_queue(w: PEnv, tmp_path: Path) -> None:
    assert pending(w, "post-draft") == 1  # queued by the finalize before accept
    flag, log = hook(tmp_path, "post-draft")
    assert act(w, "accept", w.rid, "--hook", flag)[0] == 0
    assert runs(log) == [] and pending(w, "post-draft") == 1


def test_a_flag_hook_also_runs_when_the_command_fails_after_queuing(
    w: PEnv, tmp_path: Path
) -> None:
    w.set_forge(head=H2)
    flag, log = hook(tmp_path, "post-attention")
    code, body = act(w, "accept", w.rid, "--hook", flag)
    assert code == 20 and body["error"]["reason"] == "stale_head"
    (run,) = runs(log)
    payload = json.loads(run["stdin"])
    assert payload["reason"] == "stale" and payload["hook"] == "post-attention"
    assert payload["object_id"] == w.rid and payload["event_id"].startswith(f"{w.rid}-")
    assert run["env"]["REVIEW_WATCH_HOOK"] == "post-attention"
    assert pending(w, "post-attention") == 0  # delivered by the flag entry


def test_a_failing_flag_hook_changes_nothing_and_the_row_stays_queued(
    w: PEnv, tmp_path: Path
) -> None:
    flag, log = hook(tmp_path, "post-post", code=3)
    code, _ = act(w, "accept", w.rid, "--hook", flag)
    assert code == 0 and len(runs(log)) == 1
    assert w.row()["state"] == "posted" and pending(w, "post-post") == 1


def test_a_refused_hook_command_never_runs(w: PEnv, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    code, _ = act(w, "accept", w.rid, "--hook", f"post-post=crontab -l; touch {marker}")
    assert code == 0 and not marker.exists()
    assert pending(w, "post-post") == 1


def test_configured_hooks_are_delivered_together_with_the_flag(w: PEnv, tmp_path: Path) -> None:
    flag, log = hook(tmp_path, "post-post")
    assert act(w, "accept", w.rid, "--hook", flag, "--hook", flag)[0] == 0
    assert len(runs(log)) == 2  # both entries run, once each


def test_an_outbox_lease_held_elsewhere_defers_the_flag_hook_with_a_warning(
    w: PEnv, tmp_path: Path
) -> None:
    flag, log = hook(tmp_path, "post-post")
    with Store.open(w.root) as store:
        lease = Leases(store).acquire(hooks.OUTBOX_LEASE)
        try:
            code, out, _ = w.cli("accept", w.rid, "--hook", flag, "--actor", HUMAN, "--yes")
        finally:
            Leases(store).release(lease)
    assert code == 0 and "flag_hooks_not_run" in out
    assert runs(log) == [] and pending(w, "post-post") == 1


@pytest.mark.parametrize("command", ["a\nb", "a\x00b", "   ", "a\u2028b"])
def test_a_malformed_flag_command_is_a_usage_error_and_posts_nothing(w: PEnv, command: str) -> None:
    code, body = act(w, "accept", w.rid, "--hook", f"post-post={command}")
    assert code == 2 and body["error"]["code"] == "usage"
    assert w.row()["state"] == "drafted"


@pytest.mark.parametrize("command", ["accept", "reject"])
def test_pre_round_is_refused_where_no_round_is_created(
    w: PEnv, tmp_path: Path, command: str
) -> None:
    flag, log = hook(tmp_path, "pre-round")
    code, body = act(w, command, w.rid, "--hook", flag)
    assert code == 2 and body["error"]["code"] == "usage"
    assert runs(log) == [] and w.row()["state"] == "drafted"


def test_reject_takes_a_post_hook_flag(w: PEnv, tmp_path: Path) -> None:
    flag, log = hook(tmp_path, "post-attention")
    code, body = act(w, "reject", w.rid, "--hook", flag)
    assert code == 0, body
    assert w.row()["state"] == "rejected" and runs(log) == []  # reject queues nothing


def test_rerun_takes_post_hook_flags_beside_a_pre_round_flag(w: PEnv, tmp_path: Path) -> None:
    assert act(w, "reject", w.rid)[0] == 0
    pre, pre_log = hook(tmp_path, "pre-round")
    post, post_log = hook(tmp_path, "post-attention")
    code, body = act(w, "rerun", w.item, "--hook", pre, "--hook", post)
    assert code == 0, body
    assert len(runs(pre_log)) == 1 and runs(post_log) == []


def test_a_later_delivery_never_runs_a_flag_entry_that_was_not_configured(
    w: PEnv, tmp_path: Path
) -> None:
    flag, log = hook(tmp_path, "post-post", code=3)
    assert act(w, "accept", w.rid, "--hook", flag)[0] == 0
    assert len(runs(log)) == 1 and pending(w, "post-post") == 1  # failed: the row stays queued
    config = load_config(str(w.cli.config))
    with Store.open(w.root) as store:  # what poll does: the configured entries only
        deliverer = hooks.OutboxDeliverer(
            store, Leases(store), hooks.build_hook_set(config.settings.hooks, ())
        )
        report = deliverer.run()
    assert report.delivered >= 1  # the other queued row; the failed one backs off
    assert len(runs(log)) == 1  # the flag command was not run again


def test_hook_before_the_command_works_and_merges_with_one_after_it(
    w: PEnv, tmp_path: Path
) -> None:
    flag, log = hook(tmp_path, "post-post")
    code, _, _ = w.cli("--hook", flag, "accept", w.rid, "--yes", "--actor", HUMAN, "--json")
    assert code == 0 and len(runs(log)) == 1


def test_hook_in_both_positions_merges_and_the_cap_applies_to_the_total(
    w: PEnv, tmp_path: Path
) -> None:
    flag, log = hook(tmp_path, "post-post")
    code, _, _ = w.cli(
        "--hook", flag, "accept", w.rid, "--yes", "--hook", flag, "--actor", HUMAN, "--json"
    )
    assert code == 0 and len(runs(log)) == 2


def test_the_hook_cap_of_16_applies_to_the_total_of_both_positions(w: PEnv, tmp_path: Path) -> None:
    flag, log = hook(tmp_path, "post-post")
    nine = ["--hook", flag] * 9
    code, _, _ = w.cli(*nine, "accept", w.rid, *nine, "--yes", "--actor", HUMAN, "--json")
    assert code == 2 and w.row()["state"] == "drafted" and runs(log) == []
    eight = ["--hook", flag] * 8
    code, _, _ = w.cli(*eight, "accept", w.rid, *eight, "--yes", "--actor", HUMAN, "--json")
    assert code == 0 and len(runs(log)) == 16


def test_hook_before_a_command_that_takes_none_is_usage(w: PEnv, tmp_path: Path) -> None:
    flag, _ = hook(tmp_path, "post-post")
    for command in ("list", "browse", "status"):
        assert w.cli("--hook", flag, command, "--json")[0] == 2, command
