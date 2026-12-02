"""The pinned review-run contract and the fake's fidelity to it.

- the pinned files are intact (SHA-256 manifest) and, when a sibling checkout is reachable,
  identical to the sibling's objects at the pinned tag (drift; skipped offline);
- the fake's tables equal the pinned ones (error codes, exit codes);
- the fake reproduces review-run's own golden outputs (run objects, envelopes, list documents)
  from an equivalent scenario, and every document it prints validates against the pinned schemas.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from review_watch import gateway
from tests import fakes_review_run as fr
from tests.faketools import FakeTool, Toolbox
from tests.pinned_schemas import PINNED, assert_valid, load, problems

PIN_DIR = PINNED / "review-run"
PIN = json.loads((PIN_DIR / "PIN.json").read_text(encoding="utf-8"))
REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN = sorted(p.stem for p in (PIN_DIR / "golden").glob("*.json"))
RUN_ID = "rr-aaaaaaaa"


def golden(name: str) -> Any:
    return json.loads((PIN_DIR / "golden" / f"{name}.json").read_text(encoding="utf-8"))


def call(*args: str) -> gateway.Result:
    """Run the fake through the real gateway (which wants the subcommand first: global flags
    before it are moved after it)."""
    flags = [a for a in args[: next(i for i, a in enumerate(args) if not a.startswith("-"))]]
    rest = list(args[len(flags) :])
    return gateway.review_run(["review-run"], [rest[0], *flags, *rest[1:]] if rest else flags)


# --- the pin ----------------------------------------------------------------------------


def test_the_pin_names_the_version_the_fake_reports() -> None:
    assert PIN["tag"] == f"v{fr.VERSION}"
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
    candidates = [os.environ.get("REVIEW_RUN_REPO")]
    candidates += [
        str(REPO_ROOT.parent / "review-run"),
        str(REPO_ROOT.parent.parent / "review-run"),
    ]
    for text in candidates:
        if text and (Path(text) / ".git").exists():
            return Path(text)
    return None


def test_pinned_copies_equal_the_sibling_at_the_pinned_tag() -> None:
    sibling = _sibling()
    if sibling is None:
        pytest.skip("no review-run checkout reachable (set REVIEW_RUN_REPO)")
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
            f"{rel} drifted from review-run {tag}"
        )


# --- the fake's tables vs the pinned contract ---------------------------------------------


def test_the_fakes_error_codes_and_exit_codes_equal_the_pinned_ones() -> None:
    defs = load("review-run", "defs")["$defs"]
    assert set(fr._FAKE.ERROR_EXIT) == set(defs["error_code"]["enum"])  # pyright: ignore
    exits = set(defs["run_exit_code"]["enum"])
    assert set(fr.EXIT_BY_REASON.values()) <= exits
    assert set(fr.EXIT_BY_REASON) == set(defs["failed_reason"]["enum"])
    assert {"needs_input", "blocked"} | set(fr.EXIT_BY_REASON) == (
        set(defs["run"]["properties"]["reason"]["enum"]) - {None}
    )


# --- the goldens themselves ---------------------------------------------------------------

_SCHEMA_OF = {"envelope": "cli/error", "reason": "cli/run", "show": "cli/run", "list": "cli/list"}


@pytest.mark.parametrize("name", GOLDEN)
def test_the_goldens_validate_against_the_pinned_schemas(name: str) -> None:
    doc = golden(name)
    if name in ("usage", "internal"):
        schema = "cli/error"
    elif name == "failure-lower-codes":
        schema = "cli/run"
    else:
        schema = _SCHEMA_OF[name.split("-")[0]]
    if name == "show-unknown":
        schema = "cli/error"
    assert_valid(doc, "review-run", schema)


# --- fidelity: run objects ------------------------------------------------------------------


def run_golden_kwargs(doc: dict[str, Any]) -> dict[str, Any]:
    """The builder arguments that describe a golden run object (what the test scenario says)."""
    return {
        "run_id": doc["run_id"], "pr": doc["pr"], "state": doc["state"], "reason": doc["reason"],
        "phase": doc["phase"], "labels": doc["labels"],
    }  # fmt: skip


@pytest.mark.parametrize(
    "name", [n for n in GOLDEN if n.startswith("reason-") or n.startswith("show-")]
)
def test_the_run_builder_reproduces_the_real_golden(name: str) -> None:
    doc = golden(name)
    if "error" in doc:
        pytest.skip("an error envelope, covered below")
    assert fr.run(**run_golden_kwargs(doc)) == doc


def test_the_run_builder_reproduces_the_lower_failure_golden() -> None:
    doc = golden("failure-lower-codes")
    built = fr.run(pr=doc["pr"], state="failed", reason=doc["reason"], failure=doc["failure"])
    assert built == doc


@pytest.mark.parametrize("name", [n for n in GOLDEN if n.startswith(("reason-", "show-"))])
def test_show_prints_the_real_golden_and_exits_0(fake_tools: Toolbox, name: str) -> None:
    doc = golden(name)
    if "error" in doc:
        pytest.skip("an error envelope, covered below")
    fr.install(fake_tools, fr.world([doc]))
    result = call("--json", "show", doc["run_id"])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == doc
    assert result.stdout.endswith("\n") and result.stdout.count("\n") == 1


@pytest.mark.parametrize("name", [n for n in GOLDEN if n.startswith("reason-")])
def test_a_launch_that_ends_with_the_run_exits_with_the_runs_own_code(
    fake_tools: Toolbox, name: str
) -> None:
    doc = golden(name)
    own = ("run_id", "pr", "repo", "created_at", "labels", "schema_version", "head_sha", "mode",
           "skill", "previous_run")  # fmt: skip
    fields = {k: v for k, v in doc.items() if k not in own}
    fr.install(fake_tools, fr.world(faults=[fr.fault(command="run", run=fields)]))
    result = call("run", "github.com/acme/widgets#7", "--json", "--no-wait")
    assert result.returncode == doc["exit_code"]
    out = json.loads(result.stdout)
    assert_valid(out, "review-run", "cli/run")
    for key in ("state", "reason", "exit_code", "failure", "phase"):
        assert out[key] == doc[key], key


# --- fidelity: error envelopes --------------------------------------------------------------


@pytest.mark.parametrize("name", [n for n in GOLDEN if n.startswith("envelope-")] + ["internal"])
def test_an_error_fault_reproduces_the_real_envelope_golden(fake_tools: Toolbox, name: str) -> None:
    doc = golden(name)
    fr.install(
        fake_tools,
        fr.world([fr.run()], faults=[fr.fault(command="show", error=doc["error"])]),
    )
    result = call("--json", "show", RUN_ID)
    assert json.loads(result.stdout) == doc
    assert result.returncode == fr._FAKE.ERROR_EXIT[doc["error"]["code"]]
    assert result.stderr.startswith(f"review-run: {doc['error']['code']}: ")
    assert problems(json.loads(result.stdout), "review-run", "cli/error") == []


def test_the_usage_envelope_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world())
    result = gateway.run(["review-run", "--json", "run"], timeout=30)
    assert json.loads(result.stdout) == golden("usage")
    assert result.returncode == 2


def test_an_unknown_run_reproduces_the_real_golden(fake_tools: Toolbox) -> None:
    fr.install(fake_tools, fr.world())
    result = call("--json", "show", "rr-bbbbbbbb")
    assert json.loads(result.stdout) == golden("show-unknown")
    assert result.returncode == 10


# --- fidelity: list documents -----------------------------------------------------------------


def test_list_reproduces_the_real_goldens(fake_tools: Toolbox) -> None:
    two = golden("list-two")
    tool = fr.install(fake_tools, fr.world(two["runs"]))
    got = json.loads(call("--json", "list").stdout)
    assert got == {**two, "runs": got["runs"]}
    assert got["runs"] == two["runs"]
    tool.set_scenario(fr.world())
    assert json.loads(call("--json", "list").stdout) == golden("list-empty")
    cut = golden("list-truncated")
    older = fr.run("rr-cccccccc", created_at="2026-01-01T12:00:03.000Z")
    tool.set_scenario(fr.world([*cut["runs"], older]))
    assert json.loads(call("--json", "list", "--limit", "2").stdout) == cut


def test_list_pages_by_cursor_like_the_real_golden(fake_tools: Toolbox) -> None:
    first = golden("list-cursor-first-page")
    rest = fr.run("rr-aaaaaaaa", created_at="2026-01-01T12:00:00.000Z")
    fr.install(fake_tools, fr.world([*first["runs"], rest]))
    assert json.loads(call("--json", "list", "--limit", "2").stdout) == first
    cursor = first["next_cursor"]
    second = json.loads(call("--json", "list", "--limit", "2", "--cursor", cursor).stdout)
    assert [r["run_id"] for r in second["runs"]] == ["rr-aaaaaaaa"]
    assert second["truncated"] is False and second["next_cursor"] is None
    assert_valid(second, "review-run", "cli/list")


def test_list_pages_across_runs_sharing_a_created_at(fake_tools: Toolbox) -> None:
    same = "2026-01-01T12:00:05.000Z"
    ids = ["rr-bbbbbbbc", "rr-bbbbbbbd", "rr-bbbbbbbe", "rr-bbbbbbbf"]
    older = fr.run("rr-aaaaaaa2", created_at="2026-01-01T12:00:00.000Z")
    fr.install(fake_tools, fr.world([older, *(fr.run(i, created_at=same) for i in reversed(ids))]))
    seen: list[str] = []
    args = ["--json", "list", "--limit", "2"]
    for _ in range(5):
        page = json.loads(call(*args).stdout)
        seen += [r["run_id"] for r in page["runs"]]
        if not page["truncated"]:
            break
        args = ["--json", "list", "--limit", "2", "--cursor", page["next_cursor"]]
    assert seen == [*ids, "rr-aaaaaaa2"]  # created_at desc, then run_id; none skipped or repeated


@pytest.mark.parametrize(
    "cursor",
    ["", "rr-aaaaaaaa", "2026-13-01T00:00:00.000Z,rr-aaaaaaaa", "2026-01-01T12:00:00.000Z,x"],
)
def test_list_refuses_a_malformed_cursor(fake_tools: Toolbox, cursor: str) -> None:
    fr.install(fake_tools, fr.world([fr.run()]))
    result = call("--json", "list", "--cursor", cursor)
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "usage"


def test_a_cancelled_or_finished_run_has_an_updated_at_after_its_end() -> None:
    running = fr.run(state="running")
    assert running["updated_at"] == running["created_at"]
    done = fr.run(state="done")
    assert done["updated_at"] > done["finished_at"]
    canceled = fr.run(state="failed", reason="canceled")
    assert canceled["updated_at"] > canceled["finished_at"]


# --- every document the fake prints validates ---------------------------------------------------


def test_every_named_scenario_prints_schema_valid_documents(fake_tools: Toolbox) -> None:
    for name in sorted(fr.SCENARIOS):
        world = fr.scenario(name)
        tool = fr.install(fake_tools, world)
        tool.set_scenario({**world, "max_hang_seconds": 0.2})
        launch = call("run", fr.PR, "--json", "--no-wait", "--label", "rw-item=it-1")
        for text in (launch.stdout,):
            if text.strip():
                doc = json.loads(text)
                assert_valid(doc, "review-run", "cli/error" if "error" in doc else "cli/run")
        listing = json.loads(call("--json", "list", "--label", "rw-item=it-1").stdout)
        assert_valid(listing, "review-run", "cli/list")


def test_the_default_draft_meta_validates_against_the_pinned_meta_schema() -> None:
    meta = fr.draft()["meta"]["review_run"]
    assert problems(meta, "review-run", "meta") == []


def test_a_scenario_that_breaks_the_contract_is_caught_by_the_schema(
    fake_tools: Toolbox,
) -> None:
    """The fidelity check can fail: a run object with a bad field is rejected by the schema."""
    bad = fr.run(state="running", phase="bogus")
    fr.install(fake_tools, fr.world([bad]))
    assert problems(json.loads(call("--json", "show", RUN_ID).stdout), "review-run", "cli/run")


def test_the_fake_tool_is_a_fake_tool(fake_tools: Toolbox) -> None:
    tool: FakeTool = fr.install(fake_tools, fr.world())
    assert (
        gateway.run(["review-run", "--version"], timeout=30).stdout == f"review-run {fr.VERSION}\n"
    )
    assert [c.argv for c in tool.calls] == [("review-run", "--version")]
