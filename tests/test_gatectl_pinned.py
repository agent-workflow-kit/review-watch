"""The pinned gatectl contract and the fake's fidelity to it.

- the pinned files are intact (SHA-256 manifest) and, when a sibling checkout is reachable,
  identical to the sibling's objects at the pinned tag (drift; skipped offline);
- the fake's tables equal the pinned ones;
- the fake reproduces gatectl's own golden outputs and every document it prints validates against
  the pinned schemas.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_gatectl as fg
from tests.faketools import Toolbox
from tests.pinned_schemas import PINNED, assert_valid, load, problems

PIN_DIR = PINNED / "gatectl"
PIN = json.loads((PIN_DIR / "PIN.json").read_text(encoding="utf-8"))
REPO_ROOT = Path(__file__).resolve().parent.parent


def fake_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fake_gatectl_under_test", fg.FAKE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def golden(name: str) -> Any:
    return json.loads((PIN_DIR / "golden" / f"{name}.json").read_text(encoding="utf-8"))


def run_check(
    policy: str = "review-post", *, repo: str = "github.com/org/repo", stdin: str = "{}"
) -> gateway.Result:
    return gateway.gatectl(
        ["gatectl"],
        ["check", policy, "--repo", repo, "--input", "-", "--timeout", "60", "--json"],
        gate_timeout=60.0,
        stdin=stdin,
    )


# --- the pin ----------------------------------------------------------------------------------


def test_the_pin_names_the_version_the_fake_reports() -> None:
    assert PIN["tag"] == f"v{fg.VERSION}"
    assert len(PIN["commit"]) == 40
    readme = (PIN_DIR / "README.md").read_text(encoding="utf-8")
    assert f"`{PIN['tag']}`" in readme and PIN["commit"] in readme


def test_every_pinned_file_is_listed_and_unmodified() -> None:
    on_disk = {
        p.relative_to(PIN_DIR).as_posix() for p in PIN_DIR.rglob("*.json") if p.name != "PIN.json"
    }
    assert on_disk == set(PIN["files"])
    for rel, entry in PIN["files"].items():
        digest = hashlib.sha256((PIN_DIR / rel).read_bytes()).hexdigest()
        assert digest == entry["sha256"], f"{rel} differs from the pin; re-copy it from the tag"


def _sibling() -> Path | None:
    candidates = [os.environ.get("GATECTL_REPO")]
    candidates += [str(REPO_ROOT.parent / "gatectl"), str(REPO_ROOT.parent.parent / "gatectl")]
    for text in candidates:
        if text and (Path(text) / ".git").exists():
            return Path(text)
    return None


def test_pinned_copies_equal_the_sibling_at_the_pinned_tag() -> None:
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no gatectl checkout reachable (set GATECTL_REPO)")
    tag = PIN["tag"]
    probe = gateway.run(["git", "-C", str(sibling), "rev-parse", f"{tag}^{{commit}}"], timeout=30)
    if not probe.ok:
        pytest.skip(f"the sibling checkout has no tag {tag} (git fetch --tags)")
    assert probe.stdout.strip() == PIN["commit"], "the tag moved: the pin names another commit"
    for rel, entry in PIN["files"].items():
        shown = gateway.run(
            ["git", "-C", str(sibling), "show", f"{tag}:{entry['source']}"],
            timeout=30,
            max_stdout=8_000_000,
        )
        assert shown.ok, f"{entry['source']} missing at {tag}"
        assert shown.stdout.encode("utf-8", "surrogateescape") == (PIN_DIR / rel).read_bytes(), (
            f"{rel} drifted from gatectl {tag}"
        )


# --- the fake's tables vs the pinned contract ---------------------------------------------------


def test_the_fakes_error_codes_equal_the_pinned_enum() -> None:
    pinned = set(load("gatectl", "defs")["$defs"]["error_code"]["enum"])
    assert set(fake_module().EXIT_BY_CODE) == pinned


def test_the_fakes_enums_equal_the_pinned_ones() -> None:
    defs = load("gatectl", "defs")["$defs"]
    module = fake_module()
    assert set(module.WARNINGS) == set(defs["warning"]["enum"])
    assert set(module.DECISIONS) == set(defs["decision"]["enum"])
    assert {*module.REASONS, "not_applicable"} == set(defs["reason"]["enum"])


def test_review_watchs_own_gate_enums_equal_the_pinned_ones() -> None:
    own = json.loads((REPO_ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))["$defs"]
    pinned = load("gatectl", "defs")["$defs"]
    record_warnings = own["gate"]["properties"]["warnings"]["items"]["enum"]
    assert set(record_warnings) == set(pinned["warning"]["enum"])
    assert set(own["gate_decision"]["enum"]) == set(pinned["decision"]["enum"])
    assert set(own["outcome"]["enum"]) == set(pinned["outcome"]["enum"])


# --- fidelity: gatectl's own goldens -------------------------------------------------------------


def test_the_goldens_validate_against_the_pinned_schemas() -> None:
    for name in (
        "check-shadow-allow", "check-enforced-deny", "check-shadow-error", "check-off",
        "check-not-applicable",
    ):  # fmt: skip
        assert_valid(golden(name), "gatectl", "cli/check")
    assert_valid(golden("outcome"), "gatectl", "cli/outcome")
    assert_valid(golden("stats"), "gatectl", "cli/stats")
    for name in ("error-refused", "error-usage"):
        assert_valid(golden(name), "gatectl", "cli/error")


def _golden_policy(want: dict[str, Any], state: str, decision: str | None) -> dict[str, Any]:
    """The scenario policy that makes the fake print ``want``: its scope, fingerprint, checks,
    warnings and id are the golden's own."""
    fields: dict[str, Any] = {
        "scope": want["scope"], "fingerprint": want["fingerprint"], "checks": want["checks"],
        "warnings": want["warnings"],
    }  # fmt: skip
    if want["error"] is not None:
        fields["error"] = True
    if want["reason"] not in (None, "not_applicable"):  # the fake derives those two itself
        fields["reason"] = want["reason"]
    if "decision_id" in want:
        fields["decision_id"] = want["decision_id"]
    return fg.policy(state, decision, **fields)


@pytest.mark.parametrize(
    ("name", "state", "decision", "exit_code", "repo"),
    [
        ("check-shadow-allow", "shadow", "allow", 0, "github.com/org/repo"),
        ("check-enforced-deny", "enforced", "deny", 11, "github.com/org/repo"),
        ("check-shadow-error", "shadow", "deny", 0, "github.com/org/repo"),
        ("check-off", "off", None, 0, "github.com/org/repo"),
        ("check-not-applicable", "not_applicable", "allow", 0, "github.com/org/repo"),
    ],
)
def test_check_reproduces_the_golden(
    fake_tools: Toolbox, name: str, state: str, decision: str | None, exit_code: int, repo: str
) -> None:
    want = golden(name)
    fg.install(fake_tools, fg.world({"auto-merge": _golden_policy(want, state, decision)}))
    result = run_check("auto-merge", repo=repo)
    assert result.returncode == exit_code, result.stdout + result.stderr
    got = json.loads(result.stdout)
    assert_valid(got, "gatectl", "cli/check")
    # the whole document, but the input hash (the golden's input is not known here)
    assert {k: v for k, v in got.items() if k != "input_sha256"} == {
        k: v for k, v in want.items() if k != "input_sha256"
    }
    assert ("input_sha256" in got) == ("input_sha256" in want)


def test_a_shadow_failure_prints_an_error_and_no_id(fake_tools: Toolbox) -> None:
    fg.install(fake_tools, fg.world({"review-post": fg.policy("shadow", error=True)}))
    got = json.loads(run_check().stdout)
    assert_valid(got, "gatectl", "cli/check")
    assert "decision_id" not in got and got["error"]["code"] == "internal"


def test_outcome_and_stats_validate(fake_tools: Toolbox) -> None:
    record = golden("stats")["records"][0]
    tool = fg.install(
        fake_tools, fg.world({"review-post": fg.policy()}, stats=[{**record, "policy": "p"}])
    )
    ident = json.loads(run_check().stdout)["decision_id"]
    out = gateway.gatectl(
        ["gatectl"], ["outcome", ident, "agree", "--actor", "human:ann", "--json"]
    )
    assert_valid(json.loads(out.stdout), "gatectl", "cli/outcome")
    stats = gateway.gatectl(["gatectl"], ["stats", "--policy", "p", "--json"])
    assert_valid(json.loads(stats.stdout), "gatectl", "cli/stats")
    assert [c.extra["command"] for c in tool.calls] == ["check", "outcome", "stats"]


@pytest.mark.parametrize("name", ["error-refused", "error-usage"])
def test_error_goldens_are_reproduced_by_a_fault(fake_tools: Toolbox, name: str) -> None:
    real = golden(name)["error"]
    spec = {k: v for k, v in real.items() if k in ("code", "message", "reason")}
    fg.install(fake_tools, fg.world({"review-post": fg.policy()}, faults=[fg.fault(error=spec)]))
    result = run_check()
    assert json.loads(result.stdout) == golden(name)
    assert result.returncode == fake_module().EXIT_BY_CODE[real["code"]]


def test_a_document_that_breaks_the_contract_is_caught() -> None:
    bad = {**golden("check-shadow-allow"), "enforced": True}
    assert problems(bad, "gatectl", "cli/check") != []


def test_the_fakes_flag_surface_is_a_subset_of_the_siblings_at_the_pinned_tag() -> None:
    """Every ``--flag`` the fake models exists in gatectl's parser (drift; skipped offline)."""
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no gatectl checkout reachable (set GATECTL_REPO)")
    shown = gateway.run(
        ["git", "-C", str(sibling), "ls-tree", "-r", "--name-only", PIN["tag"], "src/"],
        timeout=30,
        max_stdout=1_000_000,
    )
    if not shown.ok:
        pytest.skip(f"the sibling checkout has no tag {PIN['tag']} (git fetch --tags)")
    real: set[str] = set()
    for path in shown.stdout.split():
        if path.endswith(".py"):
            text = gateway.run(
                ["git", "-C", str(sibling), "show", f"{PIN['tag']}:{path}"],
                timeout=30,
                max_stdout=8_000_000,
            )
            real |= set(re.findall(r'"(--[a-z][a-z-]*)"', text.stdout))
    module = fake_module()
    fake = {
        f
        for flags in (*module.VALUE_FLAGS.values(), module.BOOL_FLAGS)
        for f in flags
        if f.startswith("--")
    }
    assert fake <= real, sorted(fake - real)
