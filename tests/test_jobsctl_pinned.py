"""The pinned jobsctl contract and the fake's fidelity to it.

- the pinned files are intact (SHA-256 manifest) and, when a sibling checkout is reachable,
  identical to the sibling's objects at the pinned tag (drift; skipped offline);
- the fake's tables equal the pinned ones (error codes, exit codes, refusal reasons);
- the job and attempt objects the fake builds have the key structure of jobsctl's own goldens,
  the fake reproduces them from an equivalent scenario, and every document it prints validates
  against the pinned schemas.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_jobsctl as fj
from tests.faketools import Toolbox
from tests.pinned_schemas import PINNED, assert_valid, load, problems

PIN_DIR = PINNED / "jobsctl"
PIN = json.loads((PIN_DIR / "PIN.json").read_text(encoding="utf-8"))
REPO_ROOT = Path(__file__).resolve().parent.parent


def golden(name: str) -> Any:
    return json.loads((PIN_DIR / "golden" / f"{name}.json").read_text(encoding="utf-8"))


def jc(*args: str, stdin: str | None = None) -> gateway.Result:
    return gateway.jobsctl(["jobsctl"], list(args), stdin=stdin)


# --- the pin ----------------------------------------------------------------------------


def test_the_pin_names_the_version_the_fake_reports() -> None:
    assert PIN["tag"] == f"v{fj.VERSION}"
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
    candidates = [os.environ.get("JOBSCTL_REPO")]
    candidates += [str(REPO_ROOT.parent / "jobsctl"), str(REPO_ROOT.parent.parent / "jobsctl")]
    for text in candidates:
        if text and (Path(text) / ".git").exists():
            return Path(text)
    return None


def test_pinned_copies_equal_the_sibling_at_the_pinned_tag() -> None:
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no jobsctl checkout reachable (set JOBSCTL_REPO)")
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
            f"{rel} drifted from jobsctl {tag}"
        )


# --- the fake's tables vs the pinned contract ---------------------------------------------


def test_the_fakes_error_codes_and_refusal_reasons_equal_the_pinned_ones() -> None:
    defs = load("jobsctl", "defs")["$defs"]
    assert set(fj.ERROR_EXIT) == set(defs["error_code"]["enum"])
    assert set(fj._FAKE.REFUSAL_REASONS) == set(defs["refusal_reason"]["enum"])
    assert set(fj._FAKE.STATUSES) == set(defs["status"]["enum"])


# --- the goldens ----------------------------------------------------------------------------


def test_the_goldens_validate_against_the_pinned_schemas() -> None:
    assert_valid(golden("show"), "jobsctl", "cli/show")
    assert_valid(golden("list"), "jobsctl", "cli/list")
    assert_valid(golden("label_add"), "jobsctl", "cli/change")


def keys(doc: Any, path: str = "") -> set[str]:
    """Every key path of nested objects (list items merged under ``[]``)."""
    found: set[str] = set()
    if isinstance(doc, dict):
        for k, v in doc.items():
            found.add(f"{path}/{k}")
            found |= keys(v, f"{path}/{k}")
    elif isinstance(doc, list):
        for item in doc:
            found |= keys(item, f"{path}[]")
    return found


def test_the_job_builder_has_the_goldens_key_structure() -> None:
    real = golden("list")["jobs"][0]
    assert set(job_keys := fj.job(overrides={"timeout": "none"})) == set(real)
    assert keys(job_keys) - keys(real) == set()


def test_the_attempt_builder_has_the_goldens_key_structure() -> None:
    real = golden("show")
    built = fj.job("jb-aaaaaa22", queue="q", status="held", hold_reason="escalated", attempt=2)
    scenario = {"outputs": {"jb-aaaaaa22": real["output"]}}
    detail = fj._FAKE.job_detail(built, scenario, output=True)
    assert set(detail) == set(real)
    assert len(detail["attempts"]) == len(real["attempts"])
    for got, want in zip(detail["attempts"], real["attempts"], strict=True):
        assert set(got) == set(want)
    assert set(detail["attempts"][1]["hook_messages"][0]) == set(
        real["attempts"][1]["hook_messages"][0]
    )
    assert set(detail["output"]) == set(real["output"])
    assert_valid(detail, "jobsctl", "cli/show")
    # the second attempt is the held one with the escalating hook, as in the golden
    held = detail["attempts"][1]
    real_held = real["attempts"][1]
    for key in ("attempt", "status", "reason", "hold_reason", "exit", "escalated_hooks",
                "hook_messages", "force_requested_by", "resolved_by", "note"):  # fmt: skip
        assert held[key] == real_held[key], key


def test_show_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    real = golden("show")
    seed = {k: v for k, v in real.items() if k != "output"}
    fj.install(fake_tools, fj.world([seed], outputs={real["id"]: real["output"]}))
    assert json.loads(jc("show", real["id"], "--json").stdout) == real


def test_the_jobs_of_the_list_golden_are_valid_seeds_and_show_prints_them(
    fake_tools: Toolbox,
) -> None:
    real = golden("list")
    fj.install(fake_tools, fj.world(real["jobs"]))
    for j in real["jobs"]:
        got = json.loads(jc("show", j["id"], "--json", "--no-output").stdout)
        assert {k: v for k, v in got.items() if k not in ("attempts", "output")} == j


def test_a_change_document_has_the_goldens_shape(fake_tools: Toolbox) -> None:
    real = golden("label_add")
    held = fj.job("jb-aaaaaa22", status="held", hold_reason="exit_13")
    fj.install(fake_tools, fj.world([held]))
    got = json.loads(jc("resolve", "jb-aaaaaa22", "--as", "done", "--json").stdout)
    assert set(got) == set(real)
    assert keys(got) - {f"/job/exit/{k}" for k in ("kind", "code", "signal", "core")} == keys(real)
    assert_valid(got, "jobsctl", "cli/change")


# --- every error code the fake can print ------------------------------------------------------


def _error_spec(code: str) -> dict[str, Any]:
    if code == "refused":
        return fj.error(code, reason="live")
    if code == "ambiguous":
        return fj.error(code, candidates=["jb-aaaaaa22", "jb-aaaaaa23"])
    if code == "vetoed":
        return fj.error(code, details={"hook_id": "pre-add:0"})
    if code == "cancel_pending":
        return fj.error(code, details={"job_id": "jb-aaaaaa22"})
    return fj.error(code)


@pytest.mark.parametrize("code", sorted(load("jobsctl", "defs")["$defs"]["error_code"]["enum"]))
def test_every_error_code_prints_a_valid_envelope_with_its_pinned_exit(
    fake_tools: Toolbox, code: str
) -> None:
    fj.install(fake_tools, fj.world(faults=[fj.fault(command="capacity", error=_error_spec(code))]))
    result = jc("capacity", "--json")
    assert result.returncode == fj.ERROR_EXIT[code]
    assert problems(json.loads(result.stdout), "jobsctl", "cli/error") == []
    human = jc("capacity")
    assert human.stdout == "" and human.stderr.startswith("jobsctl: error: ")


# --- every document the fake prints validates ---------------------------------------------------


@pytest.mark.parametrize("name", sorted(fj.SCENARIOS))
def test_every_named_scenario_prints_schema_valid_documents(fake_tools: Toolbox, name: str) -> None:
    world = fj.scenario(name)
    if name in ("busy", "internal"):
        pytest.skip("every call fails by design")
    fj.install(fake_tools, world)
    for j in world["jobs"]:
        assert_valid(json.loads(jc("show", j["id"], "--json").stdout), "jobsctl", "cli/show")
    assert_valid(json.loads(jc("capacity", "--json").stdout), "jobsctl", "cli/capacity")
    added = jc("add", "--queue", "reviews", "--json", "--", *fj.ARGV)
    if added.returncode == 0:
        assert_valid(json.loads(added.stdout), "jobsctl", "cli/add")


def test_a_scenario_that_breaks_the_contract_is_caught_by_the_schema(fake_tools: Toolbox) -> None:
    """The fidelity check can fail: a job with a bad status is rejected by the pinned schema."""
    bad = fj.job("jb-aaaaaa22", status="queued", pinned="yes")
    fj.install(fake_tools, fj.world([bad]))
    assert problems(json.loads(jc("show", "jb-aaaaaa22", "--json").stdout), "jobsctl", "cli/show")
