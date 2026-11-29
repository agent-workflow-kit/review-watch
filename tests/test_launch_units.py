"""Pure parts of launch (#22): classification, settings, the jobs directory, the doc tables."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from review_watch import launch as lc
from review_watch.store import StateUnsafe

ROOT = Path(__file__).resolve().parent.parent


def env(code: str, **fields: object) -> dict[str, object]:
    return {"code": code, "message": "m", **fields}


def test_failure_reasons_equal_the_schema() -> None:
    defs = json.loads((ROOT / "schemas" / "defs.json").read_text())
    assert lc.FAILURE_REASONS == frozenset(defs["$defs"]["failure_reason"]["enum"])


def test_blocking_codes_equal_the_attention_schema() -> None:
    doc = json.loads((ROOT / "schemas" / "hooks" / "post-attention.json").read_text())
    codes = set(doc["properties"]["details"]["properties"]["code"]["oneOf"][0]["enum"])
    assert lc.BLOCKING_CODES <= codes
    assert codes - lc.BLOCKING_CODES == {"quick_action_ran", "approved_stale_head", "audit_failed"}


@pytest.mark.parametrize(
    ("rc", "error", "kind", "reason"),
    [
        (13, env("escalated", hook="pre-run", decision_ids=["d1"]), "escalate", None),
        (11, env("vetoed", hook="pre-run"), "failed", "pre_run_vetoed"),
        (12, env("failed", reason="tool_too_old"), "blocked", "tool_too_old"),
        (
            12,
            env("failed", reason="lower_failed", details={"retryable": True}),
            "retry",
            "lower_failed",
        ),
        (12, env("failed", reason="lower_failed"), "failed", "lower_failed"),
        (12, env("failed", reason="made_up"), "failed", "lower_contract_mismatch"),
        (12, env("failed"), "failed", "lower_contract_mismatch"),
        (20, env("refused", reason="not_open"), "failed", "not_open"),
        (20, env("refused", reason="weird"), "failed", "lower_contract_mismatch"),
        (2, env("usage"), "failed", "launch_usage"),
        (10, env("not_found"), "failed", "launch_usage"),
    ],
)
def test_classify(rc: int, error: object, kind: str, reason: str | None) -> None:
    v = lc.classify_no_run(rc, error)
    assert v is not None and (v.kind, v.reason) == (kind, reason)


@pytest.mark.parametrize(
    ("rc", "error"),
    [
        (1, env("internal")),
        (13, env("escalated")),  # no hook
        (13, env("escalated", hook="pre-run", decision_ids=["bad id"])),
        (13, env("escalated", hook="pre-run", decision_ids="d1")),
        (12, env("vetoed")),  # the exit does not match the code
        (0, env("failed")),
        (12, "not an object"),
        (12, None),
        (True, env("failed")),
    ],
)
def test_off_contract_pairs_have_no_verdict(rc: int, error: object) -> None:
    assert lc.classify_no_run(rc, error) is None


def test_retry_after_is_bounded() -> None:
    for raw, want in ((30, 30), (0, 0), (-1, None), (10**9, None), ("30", None), (True, None)):
        e = env("failed", reason="lower_failed", details={"retryable": True, "retry_after": raw})
        v = lc.classify_no_run(12, e)
        assert v is not None and v.retry_after_s == want, raw


def test_jobs_dir_is_private_and_checked(tmp_path: Path) -> None:
    d = tmp_path / "jobs"
    lc.ensure_jobs_dir(d)
    lc.ensure_jobs_dir(d)  # idempotent
    assert d.stat().st_mode & 0o777 == 0o700
    d.chmod(0o777)
    with pytest.raises(StateUnsafe):
        lc.ensure_jobs_dir(d)
    link = tmp_path / "link"
    os.symlink(tmp_path, link)
    with pytest.raises(StateUnsafe):
        lc.ensure_jobs_dir(link)


def test_launch_prose_in_the_interface_names_the_actor_flag() -> None:
    text = (ROOT / "docs" / "interface.md").read_text()
    assert re.search(r"--cwd <state dir>/jobs --json --actor auto:review-watch", text)
