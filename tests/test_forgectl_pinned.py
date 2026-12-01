"""The pinned forgectl contract and the fake's fidelity to it.

- the pinned files are intact (SHA-256 manifest) and, when a sibling checkout is reachable,
  identical to the sibling's objects at the pinned tag (drift; skipped offline);
- the fake's tables equal the pinned ones (codes, exit codes);
- the fake reproduces forgectl's real golden outputs byte for byte (as data) from an equivalent
  scenario, and every document it prints validates against the pinned schemas.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_forgectl as ff
from tests.faketools import Toolbox
from tests.pinned_schemas import PINNED, assert_valid, load, problems

PIN_DIR = PINNED / "forgectl"
PIN = json.loads((PIN_DIR / "PIN.json").read_text(encoding="utf-8"))
REPO_ROOT = Path(__file__).resolve().parent.parent


def fake_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fake_forgectl_under_test", ff.FAKE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_json(*args: str) -> Any:
    result = gateway.forgectl(["forgectl"], list(args))
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def golden(name: str) -> Any:
    return json.loads((PIN_DIR / "golden" / f"{name}.json").read_text(encoding="utf-8"))


# --- the pin ----------------------------------------------------------------------------


def test_the_pin_names_the_version_the_fake_reports() -> None:
    assert PIN["tag"] == f"v{ff.VERSION}"
    assert len(PIN["commit"]) == 40
    assert f"`{PIN['tag']}`" in (PIN_DIR / "README.md").read_text(encoding="utf-8")
    assert PIN["commit"] in (PIN_DIR / "README.md").read_text(encoding="utf-8")


def test_every_pinned_file_is_listed_and_unmodified() -> None:
    on_disk = {
        p.relative_to(PIN_DIR).as_posix() for p in PIN_DIR.rglob("*.json") if p.name != "PIN.json"
    }
    assert on_disk == set(PIN["files"])
    for rel, entry in PIN["files"].items():
        digest = hashlib.sha256((PIN_DIR / rel).read_bytes()).hexdigest()
        assert digest == entry["sha256"], f"{rel} differs from the pin; re-copy it from the tag"


def _sibling() -> Path | None:
    candidates = [os.environ.get("FORGECTL_REPO")]
    candidates += [str(REPO_ROOT.parent / "forgectl"), str(REPO_ROOT.parent.parent / "forgectl")]
    for text in candidates:
        if text and (Path(text) / ".git").exists():
            return Path(text)
    return None


def test_pinned_copies_equal_the_sibling_at_the_pinned_tag() -> None:
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no forgectl checkout reachable (set FORGECTL_REPO)")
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
            f"{rel} drifted from forgectl {tag}"
        )


# --- the fake's tables vs the pinned contract ---------------------------------------------


def test_the_fakes_error_codes_and_exits_equal_the_pinned_ones() -> None:
    defs = load("forgectl", "defs")["$defs"]
    fake = fake_module().EXIT_BY_CODE
    assert set(fake) == set(defs["error_code"]["enum"])
    pinned = {code: int(exit_) for exit_, codes in defs["exit_code"]["x-codes"].items()
              for code in codes}  # fmt: skip
    assert fake == pinned


# --- fidelity: real golden outputs --------------------------------------------------------


def test_the_goldens_themselves_validate_against_the_pinned_schemas() -> None:
    assert_valid(golden("prs-github-open"), "forgectl", "cli/prs")
    assert_valid(golden("show-github-open-clean"), "forgectl", "cli/show")
    assert_valid(golden("snapshot-github-open"), "forgectl", "cli/snapshot")
    assert_valid(golden("whoami-github"), "forgectl", "cli/whoami")
    assert_valid(golden("files-github-complete"), "forgectl", "cli/files")
    assert_valid(golden("harness-usage-error"), "forgectl", "cli/error")
    assert_valid(golden("prs-gitlab-repo"), "forgectl", "cli/prs")
    assert_valid(golden("show-gitlab-open-ready"), "forgectl", "cli/show")
    assert_valid(golden("snapshot-gitlab-open"), "forgectl", "cli/snapshot")
    for name in ("diff-github-open", "diff-gitlab-open"):
        assert_valid(golden(name), "forgectl", "cli/diff")
    for name in ("compare-github-ahead", "compare-gitlab-ahead"):
        assert_valid(golden(name), "forgectl", "cli/compare")


def test_snapshot_and_show_reproduce_the_real_goldens(fake_tools: Toolbox) -> None:
    snap = golden("snapshot-github-open")
    ff.install(fake_tools, ff.world({"github.com": ff.host()}, [snap]))
    assert run_json("--json", "snapshot", snap["pr"]) == snap
    shown = run_json("--json", "show", snap["pr"])
    assert shown == golden("show-github-open-clean")


def test_files_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    files = golden("files-github-complete")
    pr = ff.snapshot(files["pr"], head_sha=files["head_sha"])
    ff.install(fake_tools, ff.world(prs=[pr], files={files["pr"]: files}))
    assert run_json("--json", "files", files["pr"]) == files


_BOTH = {"github.com": ff.host(), "gitlab.com": ff.host("gitlab")}


@pytest.mark.parametrize("name", ["diff-github-open", "diff-gitlab-open"])
def test_diff_reproduces_the_real_golden(fake_tools: Toolbox, name: str) -> None:
    real = golden(name)
    pr = ff.snapshot(real["pr"], head_sha=real["head_sha"], state="merged")
    ff.install(fake_tools, ff.world(_BOTH, [pr], diffs={real["pr"]: dict(real)}))
    assert run_json("--json", "diff", real["pr"]) == real


@pytest.mark.parametrize("name", ["compare-github-ahead", "compare-gitlab-ahead"])
def test_compare_reproduces_the_real_golden(fake_tools: Toolbox, name: str) -> None:
    real = golden(name)
    pr = ff.snapshot(real["pr"], state="merged")
    compares = [{"from": real["from_sha"], "to": real["to_sha"], "status": "ahead",
                 "diff": real["diff"]}]  # fmt: skip
    ff.install(fake_tools, ff.world(_BOTH, [pr], compares=compares))
    pair = ["--from", real["from_sha"], "--to", real["to_sha"]]
    assert run_json("--json", "compare", real["pr"], *pair) == real
    bare = run_json("--json", "compare", "--no-diff", real["pr"], *pair)
    assert bare == {k: v for k, v in real.items() if k != "diff"}
    assert_valid(bare, "forgectl", "cli/compare")


def test_compare_statuses_and_their_diffs_follow_the_pinned_schema(fake_tools: Toolbox) -> None:
    pr = ff.snapshot("github.com/acme/widgets#7", state="merged")
    a, b, c = "1" * 40, "2" * 40, "3" * 40
    compares = [
        {"from": a, "to": b, "status": "behind"},
        {"from": a, "to": c, "status": "diverged"},
    ]
    ff.install(fake_tools, ff.world(prs=[pr], compares=compares))
    for to, status, diff in (
        (b, "behind", None),
        (c, "diverged", None),
        ("4" * 40, "unavailable", None),
    ):
        got = run_json("--json", "compare", pr["pr"], "--from", a, "--to", to)
        assert (got["status"], got["diff"]) == (status, diff)
        assert_valid(got, "forgectl", "cli/compare")
    same = run_json("--json", "compare", pr["pr"], "--from", a, "--to", a)
    assert (same["status"], same["diff"]) == ("identical", "")
    assert_valid(same, "forgectl", "cli/compare")


@pytest.mark.parametrize(
    "args",
    [(), ("--from", "1" * 40), ("--to", "1" * 40), ("--from", "short", "--to", "1" * 40)],
)
def test_compare_needs_both_full_shas(fake_tools: Toolbox, args: tuple[str, ...]) -> None:
    pr = ff.snapshot("github.com/acme/widgets#7", state="merged")
    ff.install(fake_tools, ff.world(prs=[pr]))
    result = gateway.forgectl(["forgectl"], ["--json", "compare", pr["pr"], *args])
    assert result.returncode == 2
    assert_valid(json.loads(result.stdout), "forgectl", "cli/error")


def test_a_default_diff_is_empty_and_validates(fake_tools: Toolbox) -> None:
    pr = ff.snapshot("github.com/acme/widgets#7", state="merged")
    ff.install(fake_tools, ff.world(prs=[pr]))
    got = run_json("--json", "diff", pr["pr"])
    assert got["diff"] == "" and got["head_sha"] == pr["head"]["sha"]
    assert_valid(got, "forgectl", "cli/diff")


def test_a_too_large_diff_is_the_refusal_exit_20(fake_tools: Toolbox) -> None:
    pr = ff.snapshot("github.com/acme/widgets#7", state="merged")
    refused = ff.fault(command="diff", error=ff.error("refused", reason="too_large"))
    ff.install(fake_tools, ff.world(prs=[pr], faults=[refused]))
    result = gateway.forgectl(["forgectl"], ["--json", "diff", pr["pr"]])
    assert result.returncode == 20
    assert_valid(json.loads(result.stdout), "forgectl", "cli/error")


def test_whoami_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    real = golden("whoami-github")
    hosts = {}
    for h in real["hosts"]:
        hosts[h["host"]] = ff.host(
            h["backend"], login=h["login"], id=h["id"], me=h["me"],
            me_matches_login=h["me_matches_login"], token_source=h["token_source"],
            scopes=h["scopes"],
        )  # fmt: skip
    ff.install(fake_tools, ff.world(hosts))
    assert run_json("--json", "whoami") == real


def test_prs_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    real = golden("prs-github-open")
    prs = []
    for item in real["items"]:
        doc = ff.snapshot(item["pr"], requested=[("user-1", "outstanding")])
        doc.update(item)
        prs.append(doc)
    rl = real["rate_limit"]
    hosts = {"github.com": ff.host(login="user-1", me="user-1", rate_limit=rl)}
    ff.install(fake_tools, ff.world(hosts, prs, now="2026-10-02T12:00:00Z"))
    got = run_json("--json", "prs", "--host", "github.com", "--review-requested-from", "me")
    assert got == real


def test_the_usage_error_envelope_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    ff.install(fake_tools, ff.world())
    result = gateway.forgectl(["forgectl"], ["--json", "show"])
    assert json.loads(result.stdout) == golden("harness-usage-error")
    assert result.returncode == 2


# --- fidelity: every error code the fake can print ------------------------------------------

_DETAILS: dict[str, dict[str, Any]] = {
    "method_required": {"allowed": ["squash"]},
    "invalid_position": {
        "invalid": [{"index": 0, "path": "a.py", "line": 1, "side": "right", "start_line": None}]
    },
    "outcome_partial": {"landed": {"ids": [], "thread_ids": []}, "failed": "note"},
    "host_rejected": {"status": 422},
    "quick_action_ran": {"ids": ["gh:ic:x"]},
    "approved_stale_head": {"ids": ["gh:ic:x"]},
    "audit_failed": {"outcome": "outcome_unknown"},
    "body_too_large": {"index": None, "limit": 1},
    "config_invalid": {"key": "hosts"},
    "tool_missing": {"install": "gh"},
    "wrong_host_response": {"observed": "x"},
    "merge_unverified": {"observed": "x", "head_sha": ff.SHA},
}
_EXTRA: dict[str, dict[str, Any]] = {
    "vetoed": {"hook": "pre-post", "hook_stderr": ""},
    "escalated": {
        "hook": "pre-post",
        "hook_stderr": "",
        "escalated_hooks": [{"hook": "pre-post", "index": 0}],
    },  # fmt: skip
}


@pytest.mark.parametrize("code", sorted(load("forgectl", "defs")["$defs"]["error_code"]["enum"]))
def test_every_error_code_prints_a_valid_envelope_with_its_pinned_exit(
    fake_tools: Toolbox, code: str
) -> None:
    fields: dict[str, Any] = {**_EXTRA.get(code, {})}
    if code in _DETAILS:
        fields["details"] = _DETAILS[code]
    if code == "refused":
        fields["reason"] = "unknown_host"
    if code == "rate_limited":
        fields["retry_after"] = 1.5
    ff.install(
        fake_tools,
        ff.world(faults=[ff.fault(command="whoami", error=ff.error(code, "m", **fields))]),
    )
    result = gateway.forgectl(["forgectl"], ["--json", "whoami"])
    defs = load("forgectl", "defs")["$defs"]["exit_code"]["x-codes"]
    assert str(result.returncode) in defs and code in defs[str(result.returncode)]
    assert problems(json.loads(result.stdout), "forgectl", "cli/error") == []
    assert code in result.stderr


def test_a_scenario_that_breaks_the_contract_is_caught_by_the_schema(
    fake_tools: Toolbox,
) -> None:
    """The fidelity check can fail: a snapshot with a bad field is rejected by the pinned schema."""
    bad = ff.snapshot(PR := "github.com/acme/widgets#7", state="bogus")
    ff.install(fake_tools, ff.world(prs=[bad]))
    shown = run_json("--json", "show", PR)
    assert problems(shown, "forgectl", "cli/show") != []


def test_builders_produce_schema_valid_documents_for_each_command(fake_tools: Toolbox) -> None:
    prs = [
        ff.snapshot("github.com/acme/widgets#7"),
        ff.snapshot("gitlab.com/grp/sub/proj#3", state="merged", backend="gitlab"),
    ]
    hosts = {"github.com": ff.host(), "gitlab.com": ff.host("gitlab", id="11")}
    ff.install(fake_tools, ff.world(hosts, prs))
    for pr in (p["pr"] for p in prs):
        assert_valid(run_json("--json", "show", pr), "forgectl", "cli/show")
        assert_valid(run_json("--json", "snapshot", pr), "forgectl", "cli/snapshot")
        assert_valid(run_json("--json", "files", pr), "forgectl", "cli/files")
    assert_valid(
        run_json("--json", "prs", "--review-requested-from", "me", "--state", "all"),
        "forgectl",
        "cli/prs",
    )
    assert_valid(run_json("--json", "whoami"), "forgectl", "cli/whoami")


# --- the builder's GitLab output has the real GitLab key structure ----------------------------


def key_differences(got: Any, real: Any, path: str = "") -> list[str]:
    """Differences in the key sets of nested objects (lists: their first element when both have
    one; values are not compared, and a null on either side ends the comparison there)."""
    if isinstance(got, dict) and isinstance(real, dict):
        found = [f"{path}/{k}: only in the builder" for k in sorted(got.keys() - real.keys())]
        found += [f"{path}/{k}: only in the golden" for k in sorted(real.keys() - got.keys())]
        for key in sorted(got.keys() & real.keys()):
            found += key_differences(got[key], real[key], f"{path}/{key}")
        return found
    if isinstance(got, list) and isinstance(real, list) and got and real:
        return key_differences(got[0], real[0], f"{path}[0]")
    return []


def test_the_builders_gitlab_snapshot_and_show_have_the_goldens_key_structure(
    fake_tools: Toolbox,
) -> None:
    pr = "gitlab.com/grp/sub/proj#3"
    ff.install(
        fake_tools,
        ff.world({"gitlab.com": ff.host("gitlab", id="11")}, [ff.snapshot(pr)]),
    )
    assert key_differences(run_json("--json", "snapshot", pr), golden("snapshot-gitlab-open")) == []
    assert key_differences(run_json("--json", "show", pr), golden("show-gitlab-open-ready")) == []


def test_the_builders_gitlab_prs_item_has_the_goldens_key_structure(fake_tools: Toolbox) -> None:
    real = golden("prs-gitlab-repo")
    pr = "gitlab.com/user-9/proj#31"
    ff.install(
        fake_tools,
        ff.world({"gitlab.com": ff.host("gitlab", id="11")}, [ff.snapshot(pr)]),
    )
    got = run_json("--json", "prs", "--repo", "gitlab.com/user-9/proj", "--state", "all")
    assert key_differences(got, real) == []
    assert key_differences(got["items"][0], real["items"][0]) == []


def test_the_key_structure_check_can_fail() -> None:
    assert key_differences({"a": {"b": 1}, "c": 1}, {"a": {}, "d": 1}) == [
        "/c: only in the builder",
        "/d: only in the golden",
        "/a/b: only in the builder",
    ]
