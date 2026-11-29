"""The pinned pr-comment contract and the fake's fidelity to it.

- the pinned files are intact (SHA-256 manifest) and, when a sibling checkout is reachable,
  identical to the sibling's objects at the pinned tag (drift; skipped offline);
- the fake's tables equal the pinned ones (error codes, exit codes of the goldens);
- the fake reproduces pr-comment's own golden outputs from an equivalent scenario, and every
  document it prints validates against the pinned schemas.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_pr_comment as fp
from tests.faketools import Toolbox
from tests.pinned_schemas import PINNED, assert_valid, load, problems

PIN_DIR = PINNED / "pr-comment"
PIN = json.loads((PIN_DIR / "PIN.json").read_text(encoding="utf-8"))
REPO_ROOT = Path(__file__).resolve().parent.parent
A40 = "a" * 40


def fake_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fake_pr_comment_under_test", fp.FAKE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def golden(name: str) -> Any:
    return json.loads((PIN_DIR / "golden" / f"{name}.json").read_text(encoding="utf-8"))


def sp(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["pr-comment", *args],
        capture_output=True,
        text=True,
        input=stdin,
        check=False,
        stdin=None if stdin is not None else subprocess.DEVNULL,
    )


# --- the pin ----------------------------------------------------------------------------


def test_the_pin_names_the_version_the_fake_reports() -> None:
    assert PIN["tag"] == f"v{fp.VERSION}"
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
    candidates = [os.environ.get("PR_COMMENT_REPO")]
    candidates += [
        str(REPO_ROOT.parent / "pr-comment"),
        str(REPO_ROOT.parent.parent / "pr-comment"),
    ]
    for text in candidates:
        if text and (Path(text) / ".git").exists():
            return Path(text)
    return None


def test_pinned_copies_equal_the_sibling_at_the_pinned_tag() -> None:
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no pr-comment checkout reachable (set PR_COMMENT_REPO)")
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
            f"{rel} drifted from pr-comment {tag}"
        )


# --- the fake's tables vs the pinned contract ---------------------------------------------


def test_the_fakes_error_codes_equal_the_pinned_enum() -> None:
    pinned = set(load("pr-comment", "defs")["$defs"]["error_code"]["enum"])
    assert set(fake_module().EXIT_BY_CODE) == pinned


def test_the_fakes_refusal_reasons_equal_the_pinned_enum() -> None:
    pinned = set(load("pr-comment", "defs")["$defs"]["refusal_reason"]["enum"])
    assert set(fake_module().REFUSAL_REASONS) == pinned


def test_review_watchs_own_copies_of_the_enums_equal_the_pinned_ones() -> None:
    own = json.loads((REPO_ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))["$defs"]
    pinned = load("pr-comment", "defs")["$defs"]
    assert set(own["pr_comment_error_code"]["enum"]) == set(pinned["error_code"]["enum"])
    assert set(pinned["refusal_reason"]["enum"]) <= set(own["refusal_reason"]["enum"])


_ERROR_GOLDENS = sorted(p.stem for p in (PIN_DIR / "golden").glob("error-exit-*.json"))


def test_the_fakes_exit_codes_equal_the_goldens_file_names() -> None:
    exits = fake_module().EXIT_BY_CODE
    for name in _ERROR_GOLDENS:
        number = int(re.match(r"error-exit-(\d+)-", name).group(1))  # type: ignore[union-attr]
        code = golden(name)["error"]["code"]
        assert exits[code] == number, name


def test_the_fakes_moved_reasons_and_text_kinds_equal_the_pinned_ones() -> None:
    defs = load("pr-comment", "defs")["$defs"]
    assert set(fake_module().MOVED_REASONS) == set(defs["moved_reason"]["enum"])
    assert set(fake_module().TEXT_KIND_MESSAGES) == set(defs["text_kind"]["enum"])
    assert set(fake_module().SEVERITIES) == set(
        load("pr-comment", "review-draft")["properties"]["findings"]["items"]["properties"][
            "severity"
        ]["enum"]
    )


# --- fidelity: pr-comment's own goldens -----------------------------------------------------


def test_the_goldens_themselves_validate_against_the_pinned_schemas() -> None:
    for name in _ERROR_GOLDENS + ["draft-error-envelope"]:
        assert_valid(golden(name), "pr-comment", "cli/error")
    for name in ("check-valid", "check-schema-error", "check-invalid-text", "check-unreadable"):
        assert_valid(golden(f"draft-{name}"), "pr-comment", "cli/draft-check")


_VOLATILE = {"plan_sha256": "<plan>"}


def stable(value: Any) -> Any:
    """The scrub pr-comment's own golden test applies (tests/test_review_post.py)."""
    if isinstance(value, dict):
        return {
            k: (_VOLATILE[k] if k in _VOLATILE and v is not None else stable(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


def golden_world(**pr_fields: Any) -> dict[str, Any]:
    return fp.world([fp.pr_state(head_sha=A40, **pr_fields)])


def golden_draft(tmp_path: Path) -> Path:
    findings = [
        fp.finding("f1", "a.py", 3),
        fp.finding("f2", "b.py", None, body="file-level @amy"),
        fp.finding("f3", "a.py", 5, suggestion={"lines": ["x = 1"]}),
    ]
    return fp.write_draft(tmp_path / "d.json", fp.draft(head_sha=A40, findings=findings))


def test_the_review_result_and_its_dry_run_reproduce_the_goldens(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    ids = {"ids": ["gh:rc:RC_1", "gh:rc:RC_2"], "review_id": "gh:r:R_1", "thread_ids": []}
    fp.install(fake_tools, golden_world(ids=ids))
    path = golden_draft(tmp_path)
    dry = gateway.pr_comment(["pr-comment"], fp.review_args(path, head=A40))
    assert dry.returncode == 0, dry.stdout + dry.stderr
    preview = json.loads(dry.stdout)
    assert_valid(preview, "pr-comment", "cli/review")
    post = gateway.pr_comment(
        ["pr-comment"], fp.review_args(path, head=A40, plan=preview["plan_sha256"])
    )
    assert post.returncode == 0, post.stdout + post.stderr
    result = json.loads(post.stdout)
    assert_valid(result, "pr-comment", "cli/review")
    assert preview["plan_sha256"] == result["plan_sha256"]
    # the actor of the goldens' run is not in the scrubbed fields, so only the document's own
    # fields are compared
    assert stable(result) == golden("review-result")
    assert stable({**preview, "plan": None}) == golden("review-dry-run")


def test_the_approving_dry_run_reproduces_the_golden(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(
        fake_tools, fp.world([fp.pr_state(head_sha=A40)], config={"allow_auto_approve": True})
    )
    path = fp.write_draft(
        tmp_path / "d.json", fp.draft(head_sha=A40, findings=[fp.finding("f1", "a.py", 3)])
    )
    dry = gateway.pr_comment(
        ["pr-comment"],
        fp.review_args(path, head=A40, approve=True, decision_ids=["d-1"]),
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    got = json.loads(dry.stdout)
    assert_valid(got, "pr-comment", "cli/review")
    assert got["dedupe_key"] == f"prc:ra:{fp.DRAFT_ID}:{A40[:12]}"
    got["dedupe_key"] = "<key>"
    assert stable({**got, "plan": None}) == golden("review-approve-dry-run")


@pytest.mark.parametrize("name", _ERROR_GOLDENS)
def test_every_error_golden_is_reproduced_by_a_fault(fake_tools: Toolbox, name: str) -> None:
    real = golden(name)
    spec = {k: v for k, v in real["error"].items() if v is not None and k != "decision_ids"}
    if real["error"]["decision_ids"]:
        spec["decision_ids"] = real["error"]["decision_ids"]
    for key in ("landed", "retry"):
        spec.pop(key, None)  # the fake computes them from the code, as pr-comment does
    if "lower_error" not in spec:
        spec["lower_error"] = None
    backend = "gitlab" if "gitlab" in name else "github"
    pr = fp.GL_PR if backend == "gitlab" else fp.GH_PR
    fp.install(
        fake_tools,
        fp.world([fp.pr_state(pr)], faults=[fp.fault(command="review", error=spec)]),
    )
    path = fake_tools.root / "d.json"
    fp.write_draft(path, fp.draft(pr))
    result = gateway.pr_comment(["pr-comment"], fp.review_args(path, pr=pr))
    got = json.loads(result.stdout)
    assert_valid(got, "pr-comment", "cli/error")
    assert got == real
    assert result.returncode == int(re.match(r"error-exit-(\d+)-", name).group(1))  # type: ignore[union-attr]


def test_the_invalid_draft_envelope_reproduces_the_golden(
    fake_tools: Toolbox, tmp_path: Path
) -> None:
    fp.install(fake_tools, fp.scenario("github_open"))
    findings = [
        fp.finding("f1", line=5, start_line=5),
        fp.finding("f1", "src/other.py", 7),
    ]
    path = fp.write_draft(tmp_path / "d.json", fp.draft(findings=findings))
    result = gateway.pr_comment(["pr-comment"], fp.review_args(path))
    assert result.returncode == 2
    assert json.loads(result.stdout) == golden("draft-error-envelope")


def test_draft_check_reproduces_the_goldens(fake_tools: Toolbox, tmp_path: Path) -> None:
    fp.install(fake_tools, fp.world())

    def check(doc: Any) -> Any:
        path = tmp_path / "c.json"
        fp.write_draft(path, doc)
        result = gateway.pr_comment(["pr-comment"], ["draft", "check", str(path), "--json"])
        got = json.loads(result.stdout)
        assert_valid(got, "pr-comment", "cli/draft-check")
        assert result.returncode == (0 if got["valid"] else 2)
        return got

    three = [fp.finding("f1"), fp.finding("f2", "b.py", 4), fp.finding("f3", "c.py", 9)]
    assert check(fp.draft(findings=three)) == golden("draft-check-valid")
    bad_line = [{**three[0], "line": 0}, *three[1:]]
    assert check(fp.draft(findings=bad_line)) == golden("draft-check-schema-error")
    texts = [{**three[0], "body": "bad \x01 control"}, *three[1:]]
    assert check(fp.draft(findings=texts, body="```suggestion\nx\n```")) == golden(
        "draft-check-invalid-text"
    )
    unreadable = gateway.pr_comment(
        ["pr-comment"], ["draft", "check", str(tmp_path / "missing.json"), "--json"]
    )
    assert json.loads(unreadable.stdout) == golden("draft-check-unreadable")
    assert unreadable.returncode == 2


def _mutate(doc: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """``value`` at the JSON pointer ``path`` (``<delete>`` removes it)."""
    parts = path.strip("/").split("/")
    node: Any = doc
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    last = parts[-1]
    if value == "<delete>":
        del node[last]
    elif isinstance(node, list):
        node[int(last)] = value
    else:
        node[last] = value
    return doc


_RULES = {
    "anchor-head-short": ("/anchor/head_sha", "abc"),
    "anchor-head-uppercase": ("/anchor/head_sha", "A" * 40),
    "anchor-base-sha-bad": ("/anchor/base_sha", "xyz"),
    "anchor-merge-base-bad": ("/anchor/merge_base_sha", "xyz"),
    "anchor-missing-head": ("/anchor/head_sha", "<delete>"),
    "base-ref-dotdot": ("/anchor/base_ref", "a..b"),
    "base-ref-leading-dash": ("/anchor/base_ref", "-main"),
    "base-ref-refs": ("/anchor/base_ref", "refs"),
    "base-ref-space": ("/anchor/base_ref", "a b"),
    "body-type": ("/body", 5),
    "draft-id-lowercase": ("/draft_id", fp.DRAFT_ID.lower()),
    "draft-id-short": ("/draft_id", "01ARZ3"),
}


@pytest.mark.parametrize("name", sorted(_RULES))
def test_draft_rule_errors_reproduce_the_golden(
    fake_tools: Toolbox, tmp_path: Path, name: str
) -> None:
    fp.install(fake_tools, fp.world())
    pointer, value = _RULES[name]
    path = fp.write_draft(tmp_path / "r.json", _mutate(fp.draft(), pointer, value))
    result = gateway.pr_comment(["pr-comment"], ["draft", "check", str(path), "--json"])
    got = json.loads(result.stdout)
    assert [{"message": e["message"], "pointer": e["pointer"]} for e in got["errors"]] == golden(
        "draft-rule-errors"
    )[name]


# --- fidelity: schemas catch a contract break ---------------------------------------------


def test_a_document_that_breaks_the_contract_is_caught_by_the_schema() -> None:
    bad = {**golden("review-result"), "action": "comment"}
    assert problems(bad, "pr-comment", "cli/review") != []


def test_every_named_scenario_builds_and_installs(fake_tools: Toolbox) -> None:
    for name in sorted(fp.SCENARIOS):
        fp.install(fake_tools, fp.scenario(name))


def test_the_fakes_flag_surface_equals_the_siblings_at_the_pinned_tag() -> None:
    """Every ``--flag`` the real parser defines is known to the fake and the fake knows no other
    (drift; skipped offline)."""
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no pr-comment checkout reachable (set PR_COMMENT_REPO)")
    shown = gateway.run(
        ["git", "-C", str(sibling), "show", f"{PIN['tag']}:src/pr_comment/cli.py"],
        timeout=30,
        max_stdout=8_000_000,
    )
    if not shown.ok:
        pytest.skip(f"the sibling checkout has no tag {PIN['tag']} (git fetch --tags)")
    real = set(re.findall(r'"(--[a-z][a-z-]*)"', shown.stdout)) - {"--help"}
    module = fake_module()
    fake = {
        name
        for name in module.known_options(None)
        | {f for spec in module.COMMANDS.values() for f in (*spec[1], *spec[2])}
        if name.startswith("--")
    } - {"--help"}
    assert fake == real
