"""Prose equals schema: `docs/interface.md` and `schemas/` list the same enums and fields.

Every list below is read out of the prose by an extractor and out of the schemas by a pointer,
never typed twice. A check passes when the two sets are equal. Each check is then mutated in both
directions (a value added or dropped in the schema, renamed or added in the prose) and must fail,
so editing an enum in only one place breaks the build.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from tests.schema_helpers import ROOT, SCHEMA_DIR, load_schema, schema_names

INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
Schemas = dict[str, dict[str, Any]]

# --- reading the prose ------------------------------------------------------------------


def section(text: str, heading: str) -> str:
    """The body of the section whose heading line is exactly `heading` (to the next heading
    of the same or a higher level)."""
    lines = text.splitlines(keepends=True)
    level = len(heading) - len(heading.lstrip("#"))
    start = next(i for i, ln in enumerate(lines) if ln.rstrip("\n") == heading)
    end = len(lines)
    for i in range(start + 1, len(lines)):
        m = re.match(r"(#+) ", lines[i])
        if m and len(m.group(1)) <= level:
            end = i
            break
    return "".join(lines[start:end])


def codes(fragment: str) -> list[str]:
    """Every backticked token of `fragment` (a code, a field, an enum value)."""
    return re.findall(r"`([^`]+)`", fragment)


def first(pattern: str, text: str) -> str:
    m = re.search(pattern, text, re.S | re.M)
    assert m, f"prose pattern not found: {pattern}"
    return m.group(1)


def strip_parens(fragment: str) -> str:
    return re.sub(r"\([^()]*\)", "", fragment)


def top_level_items(fragment: str) -> list[str]:
    """Split a comma list at depth 0 of (), [] and {}."""
    items: list[str] = []
    depth = 0
    current = ""
    for ch in fragment:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            items.append(current.strip())
            current = ""
        else:
            current += ch
    if current.strip():
        items.append(current.strip())
    return items


def field_names(fragment: str) -> list[str]:
    """The field each comma item of a field list names: its first backticked token."""
    names = []
    for item in top_level_items(fragment):
        m = re.search(r"`([^`]+)`", item)
        assert m, f"no field in {item!r}"
        names.append(m.group(1))
    return names


def brace_fields(fragment: str) -> list[str]:
    """Field names of a `{a, b?, c:[{...}]}` shape: depth-0 items, `?` and `:...` dropped."""
    inner = fragment.strip().removeprefix("{").removesuffix("}")
    return [re.split(r"[:?]", item, maxsplit=1)[0].strip() for item in top_level_items(inner)]


def table_first_column(text: str) -> list[str]:
    """First-column codes of the data rows of the first markdown table in `text`."""
    block: list[str] = []
    for line in text.splitlines():
        if line.startswith("|"):
            block.append(line)
        elif block:
            break
    return [c for line in block[2:] for c in codes(line.split("|")[1])]


def table_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        if line.startswith("|"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows[2:]  # header and separator


# --- reading the schemas ----------------------------------------------------------------


def registry_of(schemas: Schemas) -> Registry:
    return Registry().with_resources(
        [
            (d["$id"], Resource.from_contents(d, default_specification=DRAFT202012))
            for d in schemas.values()
        ]
    )


def follow(schemas: Schemas, file: str, pointer: str = "") -> Any:
    """The node at `pointer` of schema `file`, following `$ref`s on the way (the nodes are the
    objects inside `schemas`, so a mutation shows through every reference)."""
    resolver = registry_of(schemas).resolver(base_uri=schemas[file]["$id"])
    node: Any = schemas[file]

    def deref(n: Any) -> Any:
        nonlocal resolver
        while isinstance(n, dict) and "$ref" in n:
            resolved = resolver.lookup(n["$ref"])
            n, resolver = resolved.contents, resolved.resolver
        return n

    for token in [t for t in pointer.split("/") if t]:
        node = deref(node)
        node = node[int(token)] if isinstance(node, list) else node[token]
    return deref(node)


def schema_names_of(node: Any) -> list[str]:
    """Enum values (null left out), `properties` keys, or a `const` of a schema node."""
    if "enum" in node:
        return [v for v in node["enum"] if v is not None]
    if "properties" in node:
        return list(node["properties"])
    if "const" in node:
        return [node["const"]]
    raise AssertionError(f"neither enum nor properties: {sorted(node)}")


def mutate_add(node: Any) -> None:
    if "enum" in node:
        node["enum"].append("zz_mut")
    else:
        node["properties"]["zz_mut"] = {"type": "string"}


def mutate_drop(node: Any) -> None:
    if "enum" in node:
        node["enum"].pop(0)
    else:
        del node["properties"][next(iter(node["properties"]))]


# --- the checks -------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    heading: str  # the interface section holding the prose list
    prose: Callable[[str], list[str]]  # section text -> the listed names
    file: str  # the schema file
    pointer: str  # where the schema lists them (enum or properties)
    extra_schema_names: tuple[str, ...] = ()  # schema names the prose does not list, on purpose

    def schema(self, schemas: Schemas) -> list[str]:
        return schema_names_of(follow(schemas, self.file, self.pointer))


def _rule_rows(where: str) -> Callable[[str], list[str]]:
    def extract(text: str) -> list[str]:
        found: list[str] = []
        for row in table_rows(text):
            if len(row) >= 2 and where in row[1]:
                found += codes(row[0])
        return found

    return extract


def _tier_table(text: str) -> list[str]:
    return [
        c
        for row in table_rows(text)
        if row[0] in {"3", "2", "1"}
        for c in codes(strip_parens(row[1]))
    ]


def _log_events(text: str) -> list[str]:
    return codes(first(r"`log\.jsonl`\*\*[^\n]*?events (.*?)\. No text", text))


def _hook_names(text: str) -> list[str]:
    return re.findall(r"^- \*\*`([a-z-]+)`\*\*", text, re.M)


CHECKS: list[Check] = [
    # --- states, reasons and vocabularies
    Check(
        "item_state",
        "### Item states",
        lambda t: re.findall(r"^- `([a-z_]+)`:", t, re.M),
        "defs",
        "/$defs/item_state",
    ),
    Check("round_state", "### Round states", table_first_column, "defs", "/$defs/round_state"),
    Check(
        "queue_reason",
        "### Round states",
        lambda t: codes(first(r"`queue_reason` says why \(([^)]*)\)", t)),
        "defs",
        "/$defs/queue_reason",
    ),
    Check(
        "stale_reason",
        "### Round states",
        lambda t: codes(first(r"`stale_reason` is ([^|]*)\|", t)),
        "defs",
        "/$defs/stale_reason",
    ),
    Check(
        "closed_reason",
        "### Round states",
        lambda t: codes(first(r"`closed_reason`: ([^)]*)\)", t)),
        "defs",
        "/$defs/closed_reason",
    ),
    Check("skip_reason table", "### Skip rules", table_first_column, "defs", "/$defs/skip_reason"),
    Check(
        "skip_reason codes",
        "### Rule codes",
        _rule_rows("skip_reason"),
        "defs",
        "/$defs/skip_reason",
    ),
    Check("tier_reason table", "### Risk tiers", _tier_table, "defs", "/$defs/tier_reason"),
    Check("tier_reason codes", "### Rule codes", _rule_rows("tier "), "defs", "/$defs/tier_reason"),
    Check(
        "auto_blocked_by codes",
        "### Rule codes",
        _rule_rows("auto_blocked_by"),
        "defs",
        "/$defs/auto_blocked_code",
    ),
    Check(
        "attention_reason",
        "### Attention reasons",
        table_first_column,
        "defs",
        "/$defs/attention_reason",
    ),
    Check(
        "post-attention details.kind",
        "### Attention reasons",
        lambda t: codes(first(r"`details\.kind` is ([^|]*)\|", t)),
        "hooks/post-attention",
        "/properties/details/properties/kind/oneOf/0",
    ),
    Check("hook_name", "## Hooks", _hook_names, "defs", "/$defs/hook_name"),
    Check(
        "trigger",
        "## Hooks",
        lambda t: codes(first(r"`trigger` \(([^)]*)\)", t)),
        "defs",
        "/$defs/trigger",
    ),
    Check(
        "object_type",
        "## Hooks",
        lambda t: codes(strip_parens(first(r"`object_type` is (.*?), with `object_id`", t))),
        "hooks/post-attention",
        "/properties/object_type",
    ),
    Check(
        "gate warnings",
        "## Automatic actions",
        lambda t: codes(first(r"Any warning \(([^)]*)\)", t)),
        "defs",
        "/$defs/gate/properties/warnings/items",
    ),
    Check(
        "phase",
        "### Result objects",
        lambda t: codes(first(r"`phase` \(review-run's ([^)]*)\)", t)),
        "defs",
        "/$defs/phase",
    ),
    Check(
        "next_actions",
        "### Result objects",
        lambda t: codes(first(r"`next_actions` is a list of ([^.]*)\.", t)),
        "defs",
        "/$defs/next_action",
    ),
    Check(
        "resume kind",
        "### `resume`",
        lambda t: first(r"`kind: ([a-z_|]+)`", t).split("|"),
        "cli/resume",
        "/properties/kind",
    ),
    Check(
        "accept origin",
        "### Result objects",
        lambda t: codes(first(r"\(`origin` is (.*?) for a", t)),
        "cli/accept-dry-run",
        "/properties/origin",
    ),
    Check(
        "show finalize",
        "### Result objects",
        lambda t: codes(first(r"\(`finalize`: ([^)]*)\)", t)),
        "cli/show",
        "/properties/finalize",
    ),
    Check(
        "revision kind",
        "### Result objects",
        lambda t: [],
        "defs",
        "/$defs/revision/properties/kind",
    ),  # see test below
    # --- error envelope and exit codes
    Check(
        "error code",
        "### Error envelope",
        lambda t: codes(first(r"`code` is one of ([^.]*)\.", t)),
        "defs",
        "/$defs/error_code",
    ),
    Check(
        "refusal reason",
        "## Exit codes",
        lambda t: [
            c
            for c in codes(first(r"Refusal reasons \(exit 20\):(.*?)`human_required` is", t))
            if c != "resume"
        ],
        "defs",
        "/$defs/refusal_reason",
    ),
    Check(
        "error envelope fields",
        "### Error envelope",
        lambda t: [
            n
            for n in re.findall(r'"([a-z_]+)"', first(r"(`\{\"error\".*?\}\})", t))
            if n != "error"
        ],
        "defs",
        "/$defs/error_body",
    ),
    Check(
        "error details keys",
        "### Error envelope",
        lambda t: codes(first(r"open object \(([^)]*)\)", t)),
        "defs",
        "/$defs/error_body/properties/details",
    ),
    # --- result objects
    Check(
        "round fields",
        "### Result objects",
        lambda t: field_names(first(r"A \*\*round\*\* carries: (.*?)\. An \*\*item\*\*", t)),
        "defs",
        "/$defs/round",
    ),
    Check(
        "item fields",
        "### Result objects",
        lambda t: field_names(first(r"An \*\*item\*\* carries: (.*?)\. A \*\*revision\*\*", t)),
        "defs",
        "/$defs/item",
    ),
    Check(
        "revision fields",
        "### Result objects",
        lambda t: brace_fields(first(r"A \*\*revision\*\* is `(\{.*?\})`", t)),
        "defs",
        "/$defs/revision",
    ),
    Check(
        "hook record fields",
        "### Result objects",
        lambda t: brace_fields(first(r"A \*\*hook record\*\* is `(\{.*?\})`", t)),
        "defs",
        "/$defs/hook_record",
    ),
    Check(
        "round failure fields",
        "### Result objects",
        lambda t: codes(first(r"`failure` \(([^)]*)\)", t)),
        "defs",
        "/$defs/round/properties/failure/oneOf/0",
    ),
    Check(
        "round post fields",
        "### Result objects",
        lambda t: codes(first(r"`post` \(the stored pr-comment result: ([^)]*)\)", t)),
        "defs",
        "/$defs/round/properties/post/oneOf/0",
    ),
    Check(
        "post_error fields",
        "### Post intent and recovery",
        lambda t: brace_fields(first(r"`post_error` is `(\{.*?\})`", t)),
        "defs",
        "/$defs/post_error",
    ),
    # --- per-command results
    Check(
        "poll report",
        "### `poll`",
        lambda t: brace_fields(first(r"prints the poll report: `(\{.*\})`\. Every", t)),
        "cli/poll",
        "",
    ),
    Check(
        "poll host fields",
        "### `poll`",
        lambda t: brace_fields(first(r"hosts:\[(\{.*?\})\]", t)),
        "cli/poll",
        "/properties/hosts/items",
    ),
    Check(
        "poll error fields",
        "### `poll`",
        lambda t: brace_fields(first(r"errors:\[(\{.*?\})\]", t)),
        "cli/poll",
        "/properties/errors/items",
    ),
    Check(
        "list result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `list` \| `(\{.*?\})` \|", t)),
        "cli/list",
        "",
    ),
    Check(
        "show result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `show` \| `(\{.*?\})`", t)),
        "cli/show",
        "",
    ),
    Check(
        "edit result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `edit` \| `(\{.*?\})` \|", t)),
        "cli/edit",
        "",
    ),
    Check(
        "accept result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `accept` \| `(\{.*?\})`; with", t)),
        "cli/accept",
        "",
    ),
    Check(
        "accept dry-run result",
        "### Result objects",
        lambda t: brace_fields(first(r"with `--dry-run` `(\{.*?\})`", t)),
        "cli/accept-dry-run",
        "",
    ),
    Check(
        "reject result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `reject` \| `(\{.*?\})`", t)),
        "cli/reject",
        "",
    ),
    Check(
        "rerun result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `rerun` \| `(\{.*?\})` \|", t)),
        "cli/rerun",
        "",
    ),
    Check(
        "resume result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `resume` \| `(\{.*?\})` \|", t)),
        "cli/resume",
        "",
    ),
    Check(
        "status result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `status` \| `(\{.*?\})` \|", t)),
        "cli/status",
        "",
    ),
    Check(
        "status today",
        "### `status`",
        lambda t: codes(first(r"`today` \(([^)]*)\)", t)),
        "cli/status",
        "/properties/today",
    ),
    Check(
        "logs result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `logs` \| `(\{.*?\})` \|", t)),
        "cli/logs",
        "",
    ),
    Check(
        "prune result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `prune` \| `(\{.*?\})` \|", t)),
        "cli/prune",
        "",
    ),
    Check(
        "cron install result",
        "### `cron`",
        lambda t: brace_fields(first(r"Output `(\{[^}]*\})` \(install\)", t)),
        "cli/cron-install",
        "",
    ),
    Check(
        "cron uninstall result",
        "### `cron`",
        lambda t: brace_fields(first(r"and `(\{[^}]*\})` \(uninstall\)", t)),
        "cli/cron-uninstall",
        "",
    ),
    Check(
        "cron warnings",
        "### `cron`",
        lambda t: codes(first(r"`warnings` holds (`[a-z_]+`) when", t)),
        "cli/cron-install",
        "/properties/warnings/items",
    ),
    # --- hook payloads (the common fields are added to each hook's list, see below)
    Check(
        "post-attention details fields",
        "## Hooks",
        lambda t: codes(first(r"`details` \(([^;)]*)", t)),
        "hooks/post-attention",
        "/properties/details",
    ),
    # --- audit and log
    Check(
        "audit action",
        "## Audit and log",
        lambda t: codes(first(r"`action` \(([^)]*)\)", t)),
        "audit",
        "/properties/action",
    ),
    Check(
        "audit phase",
        "## Audit and log",
        lambda t: first(r"`phase: ([a-z_|]+)`", t).split("|"),
        "audit",
        "/properties/phase",
    ),
    Check(
        "audit fields",
        "## Audit and log",
        lambda t: field_names(first(r"Fields: (.*?)\. `poll`", t)),
        "audit",
        "",
    ),
    Check(
        "audit inputs",
        "## Audit and log",
        lambda t: codes(first(r"`inputs` \(([^)]*)\)", t)),
        "audit",
        "/properties/inputs",
    ),
    Check(
        "audit result lower fields",
        "## Audit and log",
        lambda t: ["lower_code", "lower_reason"] if "`lower_code` and `lower_reason`" in t else [],
        "audit",
        "/properties/result/oneOf/0/properties/lower",
    ),
]

# `revision kind` is spelled in prose only for `reanchor` (Post intent and recovery) and by the
# `draft` and `edit` revisions' creators; the closed list is the schema's. The check below keeps
# every kind the prose names inside the enum, and the schema's kinds all named somewhere.
_NO_PROSE_LIST = {"revision kind", "audit result lower fields"}


def _by_name(name: str) -> Check:
    return next(c for c in CHECKS if c.name == name)


LISTED = [c for c in CHECKS if c.name not in _NO_PROSE_LIST]


def compare(prose: list[str], schema: list[str]) -> str:
    """Empty when the two lists are the same set (and the prose lists nothing twice)."""
    problems = []
    if len(prose) != len(set(prose)):
        problems.append(f"prose lists twice: {sorted({p for p in prose if prose.count(p) > 1})}")
    if missing := sorted(set(prose) - set(schema)):
        problems.append(f"in the prose, not in the schema: {missing}")
    if extra := sorted(set(schema) - set(prose)):
        problems.append(f"in the schema, not in the prose: {extra}")
    return "; ".join(problems)


def run(check: Check, text: str, schemas: Schemas) -> str:
    body = section(text, check.heading)
    prose = check.prose(body)
    assert prose, f"{check.name}: the extractor found nothing (the prose or the pattern moved)"
    return compare(prose, check.schema(schemas))


@pytest.fixture
def schemas() -> Schemas:
    """A private copy of every schema, safe to mutate."""
    return {n: copy.deepcopy(load_schema(n)) for n in schema_names()}


@pytest.mark.parametrize("check", LISTED, ids=lambda c: c.name)
def test_prose_equals_schema(check: Check, schemas: Schemas) -> None:
    assert run(check, INTERFACE, schemas) == ""


@pytest.mark.parametrize("check", LISTED, ids=lambda c: c.name)
def test_schema_edit_alone_fails(check: Check, schemas: Schemas) -> None:
    mutate_add(follow(schemas, check.file, check.pointer))
    assert "in the schema, not in the prose" in run(check, INTERFACE, schemas)
    fresh = {n: copy.deepcopy(load_schema(n)) for n in schema_names()}
    mutate_drop(follow(fresh, check.file, check.pointer))
    assert "in the prose, not in the schema" in run(check, INTERFACE, fresh)


@pytest.mark.parametrize("check", LISTED, ids=lambda c: c.name)
def test_prose_edit_alone_fails(check: Check, schemas: Schemas) -> None:
    body = section(INTERFACE, check.heading)

    def pattern_for(value: str) -> re.Pattern[str]:
        return re.compile(rf"(?<=[`\"|:\[{{ ]){re.escape(value)}(?=[`\"|,\]}}?:)])")

    # rename the listed value that occurs least often, so the edit lands in the list itself
    value = min(check.prose(body), key=lambda v: len(pattern_for(v).findall(body)))
    pattern = pattern_for(value)
    assert pattern.search(body), f"{check.name}: cannot place {value!r} in the prose"
    renamed = INTERFACE.replace(body, pattern.sub("zz_mut", body))
    assert renamed != INTERFACE
    assert run(check, renamed, schemas) != ""


# --- sets assembled from several places ---------------------------------------------------


def test_hook_payload_fields_equal_the_schemas(schemas: Schemas) -> None:
    hooks = section(INTERFACE, "## Hooks")
    common = field_names(first(r"carry (.*?) and the fields below", hooks))
    assert {"tool", "hook", "object_type", "object_id", "repo", "labels"} == set(common)
    for name in codes(" ".join(_hook_names(hooks))) or _hook_names(hooks):
        bullet = first(rf"^- \*\*`{name}`\*\*(.*?)(?=^- |\Z)", hooks)
        payload = field_names(first(r"Payload: (.*?)\.(?:\s|$)", bullet))
        prose = sorted(set(common) | set(payload))
        assert len(payload) == len(set(payload)), f"{name} lists a field twice"
        assert prose == sorted(schema_names_of(follow(schemas, f"hooks/{name}"))), name


def test_hook_schemas_are_the_hooks_of_the_prose() -> None:
    on_disk = {n.removeprefix("hooks/") for n in schema_names() if n.startswith("hooks/")}
    assert on_disk == set(_hook_names(section(INTERFACE, "## Hooks")))


def test_command_schemas_are_the_commands_of_the_prose() -> None:
    table = table_rows(section(INTERFACE, "### Result objects"))
    commands = {c for row in table if len(row) == 2 for c in codes(row[0])}
    aliases = {"cron": ["cron-install", "cron-uninstall"], "browse": ["browse-result"]}
    expected = {"error", "accept-dry-run", "show-draft"}
    for command in commands:
        expected.update(aliases.get(command, [command]))
    on_disk = {n.removeprefix("cli/") for n in schema_names() if n.startswith("cli/")}
    assert on_disk == expected
    assert "--dry-run" in section(INTERFACE, "### `accept`")
    assert "--draft" in section(INTERFACE, "### `show`")


def test_top_level_schemas_exist() -> None:
    assert {"config", "audit", "log", "defs"} <= set(schema_names())


def test_rule_codes_are_all_described(schemas: Schemas) -> None:
    """Every hard-rule code is named in the Hard rules prose, every skip code in Skip rules."""
    hard = set(codes(section(INTERFACE, "### Hard rules")))
    blocked = set(schema_names_of(follow(schemas, "defs", "/$defs/auto_blocked_code")))
    assert blocked <= hard, sorted(blocked - hard)
    skip = set(codes(section(INTERFACE, "### Skip rules")))
    assert set(schema_names_of(follow(schemas, "defs", "/$defs/skip_reason"))) <= skip


def test_refusal_reasons_are_error_reasons(schemas: Schemas) -> None:
    refusal = set(schema_names_of(follow(schemas, "defs", "/$defs/refusal_reason")))
    error_reason = set(schema_names_of(follow(schemas, "defs", "/$defs/error_reason")))
    assert refusal <= error_reason
    exit_codes = set(codes(section(INTERFACE, "## Exit codes")))
    assert (error_reason - refusal) <= exit_codes, sorted(error_reason - refusal - exit_codes)


def test_error_envelope_required_fields(schemas: Schemas) -> None:
    prose = codes(first(r"Only (.*?) are required", section(INTERFACE, "### Error envelope")))
    assert sorted(prose) == sorted(follow(schemas, "defs", "/$defs/error_body")["required"])
    assert "`reason` is required when `code` is `refused`" in INTERFACE
    then = follow(schemas, "defs", "/$defs/error_body/allOf/0/then")
    assert then["required"] == ["reason"]


def test_revision_kinds_named_in_the_prose_are_in_the_schema(schemas: Schemas) -> None:
    kinds = set(schema_names_of(follow(schemas, "defs", "/$defs/revision/properties/kind")))
    assert kinds == {"draft", "edit", "reanchor"}
    interface = INTERFACE
    assert "revision of kind `reanchor`" in interface
    assert "`reanchor`" in interface and "`edit`" in interface and "`draft`" in interface


def test_pr_comment_error_codes_are_pinned_not_restated(schemas: Schemas) -> None:
    """The prose points at `defs.json#pr_comment_error_code` instead of copying the list, so the
    check is that the pointer exists, the enum is unique and every code the prose names for a
    pr-comment failure is in it."""
    assert "`defs.json#pr_comment_error_code`" in INTERFACE
    enum = schema_names_of(follow(schemas, "defs", "/$defs/pr_comment_error_code"))
    assert len(enum) == len(set(enum)) and enum
    # codes the prose uses for pr-comment failures (Exit codes, Post intent and recovery, the
    # attention table) must be real pr-comment codes
    named = {
        "approve_conflicts_event",
        "invalid_draft",
        "lower_contract_mismatch",
        "quick_action_ran",
        "approved_stale_head",
        "audit_failed",
    }
    assert named <= set(enum)
    for code in named:
        assert f"`{code}`" in INTERFACE, code


def test_policy_name_grammar_is_one_definition(schemas: Schemas) -> None:
    """`policy_name` is a grammar, not an enum; config and defs must carry the same pattern."""
    defs = follow(schemas, "defs", "/$defs/policy_name")
    config = follow(schemas, "config", "/$defs/policy_name")
    assert defs["pattern"] == config["pattern"]
    assert defs["type"] == config["type"] == "string"


# --- config keys ------------------------------------------------------------------------

# Keys whose value is an open structure the prose describes in its Notes column.
_LEAF_KEYS = {"me", "hooks", "repos"}


def _config_prose_keys() -> set[str]:
    keys: set[str] = set()
    for row in table_rows(section(INTERFACE, "## Config")):
        for key in codes(row[0]):
            key = re.sub(r"\.<[a-z]+>$", "", key)
            keys.add(key)
    return keys


def _flatten(node: dict[str, Any], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for name, sub in node["properties"].items():
        dotted = f"{prefix}{name}"
        if "properties" in sub and dotted not in _LEAF_KEYS:
            keys |= _flatten(sub, f"{dotted}.")
        else:
            keys.add(dotted)
    return keys


def test_config_keys_equal_the_schema(schemas: Schemas) -> None:
    config = schemas["config"]
    repo = next(iter(config["properties"]["repos"]["patternProperties"].values()))
    schema_keys = _flatten(config) | _flatten(repo)
    assert _config_prose_keys() == schema_keys


def test_config_key_check_catches_a_new_key(schemas: Schemas) -> None:
    schemas["config"]["properties"]["zz_mut"] = {"type": "string"}
    repo = next(iter(schemas["config"]["properties"]["repos"]["patternProperties"].values()))
    assert _config_prose_keys() != _flatten(schemas["config"]) | _flatten(repo)


def test_per_repo_overrides_equal_the_schema(schemas: Schemas) -> None:
    config = schemas["config"]
    repo = next(iter(config["properties"]["repos"]["patternProperties"].values()))
    row = next(r for r in table_rows(section(INTERFACE, "## Config")) if r[0] == "`repos.<id>`")
    listed = first(r"per-repo overrides of (.*?)\s*$", row[2])
    names: set[str] = set()
    children: dict[str, set[str]] = {}
    for item in top_level_items(listed.replace(" and ", ", ")):
        head = re.match(r"`([a-z_.]+)`(?: \((.*)\))?", item)
        assert head, item
        name, _, sub = head.group(1).partition(".")
        names.add(name)
        if sub:
            children.setdefault(name, set()).add(sub)
        if head.group(2):
            children.setdefault(name, set()).update(codes(head.group(2)))
    assert names == set(repo["properties"])
    for name, kids in children.items():
        assert kids == set(repo["properties"][name]["properties"]), name


# --- the extractors themselves ----------------------------------------------------------


def test_section_stops_at_the_next_heading_of_the_same_level() -> None:
    text = "## A\nx\n### B\ny\n## C\nz\n"
    assert section(text, "## A") == "## A\nx\n### B\ny\n"
    assert section(text, "### B") == "### B\ny\n"


def test_top_level_items_respects_nesting() -> None:
    assert top_level_items("`a` (x, y), `b`, `c` [1, 2]") == ["`a` (x, y)", "`b`", "`c` [1, 2]"]
    assert brace_fields("{a, b?, c:[{x, y}], d}") == ["a", "b", "c", "d"]


def test_compare_reports_both_directions_and_duplicates() -> None:
    assert compare(["a", "b"], ["b", "a"]) == ""
    assert "not in the schema: ['c']" in compare(["a", "c"], ["a"])
    assert "not in the prose: ['b']" in compare(["a"], ["a", "b"])
    assert "twice" in compare(["a", "a"], ["a"])


def test_schema_dir_files_are_all_known() -> None:
    assert {p.relative_to(SCHEMA_DIR).as_posix() for p in SCHEMA_DIR.rglob("*.json")} == {
        f"{n}.json" for n in schema_names()
    }
