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
    """Fields of a `{a, b?, c:[{...}]}` shape: the depth-0 items with `:...` dropped. A trailing
    `?` (an optional field) is kept; `plain` drops it."""
    inner = fragment.strip().removeprefix("{").removesuffix("}")
    return [re.split(r":", item, maxsplit=1)[0].strip() for item in top_level_items(inner)]


def plain(names: list[str]) -> list[str]:
    return [n.removesuffix("?") for n in names]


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
        return [str(v).lower() if isinstance(v, bool) else v for v in node["enum"] if v is not None]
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


def mutate_drop(node: Any, keep: tuple[str, ...] = ()) -> None:
    if "enum" in node:
        node["enum"].pop(0)
    else:
        del node["properties"][next(n for n in node["properties"] if n not in keep)]


# --- the checks -------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    heading: str  # the interface section holding the prose list
    prose: Callable[[str], list[str]]  # section text -> the listed names
    file: str  # the schema file
    pointer: str  # where the schema lists them (enum or properties)
    extra_schema_names: tuple[str, ...] = ()  # schema names the prose does not list, on purpose
    # for a list that is not one enum or one properties map: read and mutate it by function
    schema_fn: Callable[[Schemas], list[str]] | None = None
    add_fn: Callable[[Schemas], None] | None = None
    drop_fn: Callable[[Schemas], None] | None = None

    def node(self, schemas: Schemas) -> Any:
        return follow(schemas, self.file, self.pointer)

    def schema(self, schemas: Schemas) -> list[str]:
        if self.schema_fn:
            return self.schema_fn(schemas)
        return [n for n in schema_names_of(self.node(schemas)) if n not in self.extra_schema_names]

    def add(self, schemas: Schemas) -> None:
        if self.add_fn:
            self.add_fn(schemas)
        else:
            mutate_add(self.node(schemas))

    def drop(self, schemas: Schemas) -> None:
        if self.drop_fn:
            self.drop_fn(schemas)
        else:
            mutate_drop(self.node(schemas), self.extra_schema_names)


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
    """The events the `log.jsonl` sentence lists (its parentheses hold reasons, not events)."""
    return codes(strip_parens(first(r"`log\.jsonl`\*\*[^\n]*?events (.*?)\. No text", text)))


def _log_pointer(event: str, field: str) -> str:
    """Where log.json lists `field` of `event` (the position in `oneOf` is read, not typed)."""
    members = load_schema("log")["oneOf"]
    index = next(i for i, o in enumerate(members) if o["properties"]["event"]["const"] == event)
    return f"/oneOf/{index}/properties/{field}"


def _log_event_names(schemas: Schemas) -> list[str]:
    return [o["properties"]["event"]["const"] for o in schemas["log"]["oneOf"]]


def _log_event_add(schemas: Schemas) -> None:
    schemas["log"]["oneOf"].append({"properties": {"event": {"const": "zz_mut"}}})


def _log_event_drop(schemas: Schemas) -> None:
    schemas["log"]["oneOf"].pop(0)


def _table_column(index: int) -> Callable[[str], list[str]]:
    """The distinct backticked codes of one column of the (only) table of a section."""

    def extract(text: str) -> list[str]:
        found = [c for row in table_rows(text) if len(row) > index for c in codes(row[index])]
        return list(dict.fromkeys(found))

    return extract


def _config_row(text: str, key: str) -> list[str]:
    return next(r for r in table_rows(text) if r[0] == f"`{key}`")


def _hook_names(text: str) -> list[str]:
    return re.findall(r"^- \*\*`([a-z-]+)`\*\*", text, re.M)


WHOLE = "# review-watch: interface"  # the section that is the whole document


def _last_poll_text(text: str) -> tuple[str, str]:
    """`status` prose: the last poll's own fields, then `per host` the fields of each host."""
    inner = first(r"the last poll \((.*?)\); out-of-scope", text)
    before, _, after = inner.partition("per host")
    return before, after


def _last_poll_fields(text: str) -> list[str]:
    return codes(_last_poll_text(text)[0])  # `hosts` itself is implied by `per host`


def _last_poll_host_fields(text: str) -> list[str]:
    after = _last_poll_text(text)[1]
    # `error` and the failure count are named in words (the prose backticks the other two)
    words = [
        n for n, w in (("error", "error"), ("consecutive_failures", "failure count")) if w in after
    ]
    return codes(after) + words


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
        "## Review drafts",
        lambda t: codes(strip_parens(first(r"`kind` is (.*?); `author`", t))),
        "defs",
        "/$defs/revision/properties/kind",
    ),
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
        "approve result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `approve` \| `(\{.*?\})`; with", t)),
        "cli/approve",
        "",
    ),
    Check(
        "approve dry-run result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `approve` \|[^\n]*with `--dry-run` `(\{.*?\})`", t)),
        "cli/approve-dry-run",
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
        "nudge result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `nudge` \| `(\{.*?\})` \|", t)),
        "cli/nudge",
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
    # --- closed lists the prose spells out (each fails when only one side changes)
    Check(
        "log events",
        "## Audit and log",
        _log_events,
        "log",
        "",
        schema_fn=_log_event_names,
        add_fn=_log_event_add,
        drop_fn=_log_event_drop,
    ),
    Check(
        "log round_not_created reasons",
        "## Audit and log",
        lambda t: codes(first(r"`round_not_created` \(reasons (.*?)\)", t)),
        "log",
        _log_pointer("round_not_created", "reason"),
    ),
    Check(
        "failure_reason",
        "### Run outcomes",
        lambda t: codes(first(r"The `failure\.reason` set is (.*?)\. The failure object", t)),
        "defs",
        "/$defs/failure_reason",
    ),
    Check(
        "gate state",
        "## Automatic actions",
        lambda t: codes(first(r"`state` is (.*?) \(what the call reported\)", t)),
        "defs",
        "/$defs/gate/properties/state",
    ),
    Check(
        "retry",
        "### Post intent and recovery",
        lambda t: list(dict.fromkeys(re.findall(r"retry(?:: |` is `)([a-z_]+)", t))),
        "defs",
        "/$defs/post_error/properties/retry",
    ),
    Check(
        "escalation_kind",
        WHOLE,
        lambda t: list(dict.fromkeys(re.findall(r"escalation_kind: ([a-z_]+)", t))),
        "defs",
        "/$defs/round/properties/escalation_kind/oneOf/0",
    ),
    Check(
        "prune result values",
        "### `prune`",
        lambda t: codes(first(r"`result` one of ([^.]*)\.", t)),
        "cli/prune",
        "/properties/results/items/properties/result",
    ),
    Check(
        "browse intent",
        "## TUI",
        lambda t: codes(strip_parens(first(r"`intent` is (.*?)\. `target`", t))),
        "cli/browse-result",
        "/properties/intent",
    ),
    Check(
        "gate decision",
        "### Gate outcomes",
        _table_column(2),
        "defs",
        "/$defs/gate_decision",
    ),
    Check(
        "gate outcome",
        "### Gate outcomes",
        _table_column(3),
        "defs",
        "/$defs/outcome",
    ),
    Check(
        "post-attention details.code",
        WHOLE,
        lambda t: (
            codes(first(r"launch blocked: (.*?) \(the created job", t))
            + codes(first(r"`details\.code` set to the warning \(([^)]*)\)", t))
        ),
        "hooks/post-attention",
        "/properties/details/properties/code/oneOf/0",
    ),
    Check(
        "start.external_authors",
        "## Config",
        lambda t: codes(_config_row(t, "start.external_authors")[2].split(";")[0]),
        "config",
        "/properties/start/properties/external_authors",
    ),
    Check(
        "jobs.use_jobsctl",
        "## Config",
        lambda t: codes(_config_row(t, "jobs.use_jobsctl")[2]),
        "config",
        "/properties/jobs/properties/use_jobsctl",
    ),
    # --- object field lists (and which of them are required, see `required_problem`)
    Check(
        "post_intent fields",
        "### Post intent and recovery",
        lambda t: brace_fields(first(r"`post_intent`: `(\{.*?\})`", t)),
        "defs",
        "/$defs/post_intent",
    ),
    Check(
        "gate record fields",
        "## Automatic actions",
        lambda t: brace_fields(first(r"Gate records store `(\{.*?\})`", t)),
        "defs",
        "/$defs/gate",
    ),
    Check(
        "status waiting keys",
        "### `status`",
        lambda t: codes(first(r"rounds waiting \(([^)]*)\)", t)),
        "cli/status",
        "/properties/waiting",
    ),
    Check(
        "status last_poll fields",
        "### `status`",
        _last_poll_fields,
        "cli/status",
        "/properties/last_poll/oneOf/0",
        extra_schema_names=("hosts",),  # implied by `per host`
    ),
    Check(
        "status last_poll host fields",
        "### `status`",
        _last_poll_host_fields,
        "cli/status",
        "/properties/last_poll/oneOf/0/properties/hosts/items",
        extra_schema_names=("host",),  # the key of each entry, implied by `per host`
    ),
    Check(
        "hooks.<name> entry fields",
        "## Config",
        lambda t: brace_fields(first(r"lists of `(\{.*?\})`", t)),
        "config",
        "/properties/hooks/properties/pre-round/items",
    ),
    Check(
        "config hooks keys",
        "## Hooks",
        _hook_names,
        "config",
        "/properties/hooks",
    ),
    Check(
        "me fields",
        "## Config",
        lambda t: brace_fields(first(r"^\| `me` \| `(\{.*?\})`", t)),
        "config",
        "/properties/me",
    ),
    # --- validate (#48)
    Check(
        "validate result",
        "### Result objects",
        lambda t: brace_fields(first(r"\| `validate` \| `(\{.*?\})` \|", t)),
        "cli/validate",
        "",
    ),
    Check(
        "validate check names",
        "### `validate`",
        lambda t: codes(first(r"`name` one of (.*?) \(in that order", t)),
        "cli/validate",
        "/properties/checks/items/properties/name",
    ),
    Check(
        "validate warning codes",
        "### `validate`",
        lambda t: codes(first(r"^- Warning codes: (.*?)$", t)),
        "cli/validate",
        "/properties/warnings/items/properties/code",
    ),
    Check(
        "validate note codes",
        "### `validate`",
        lambda t: codes(first(r"^- Note codes: (.*?)$", t)),
        "cli/validate",
        "/properties/notes/items/properties/code",
    ),
    Check(
        "validate store states",
        "### `validate`",
        lambda t: codes(first(r"with `state` (`.*?`) and `schema_version`", t)),
        "cli/validate",
        "/properties/store/properties/state",
    ),
    Check(
        "validate details causes",
        "### `validate`",
        lambda t: codes(
            first(
                r"`details\.cause` is the cause `cron install` would refuse it with "
                r"\(([^\n]*)\)\.$",
                t,
            )
        ),
        "cli/validate",
        "/properties/warnings/items/properties/details/oneOf/1/properties/cause",
        extra_schema_names=("nul", "too_large"),  # the crontab_unreadable causes
    ),
    Check(
        "validate cron states",
        "### `validate`",
        lambda t: codes(strip_parens(first(r"`cron` is `\{state\}`: (.*?)\. `probe` is", t))),
        "cli/validate",
        "/properties/cron/properties/state",
    ),
]

LISTED = CHECKS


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


# Prose lists that mark no field optional say only which fields exist, so they cannot fix
# `required`. These pin it per check, so emptying or deleting it in a schema fails.
EXPECTED_REQUIRED: dict[str, frozenset[str]] = {
    "error envelope fields": frozenset(["code", "message"]),
    "round fields": frozenset(
        [
            "approve_gate",
            "attempt",
            "auto_blocked_by",
            "base_ref",
            "closed_reason",
            "created_at",
            "draft_id",
            "drafted_at",
            "edited",
            "escalated_since",
            "escalation_kind",
            "escalations",
            "failure",
            "head_sha",
            "hook_decision_ids",
            "id",
            "item",
            "job_id",
            "last_failure",
            "launch_override",
            "limit_exempt",
            "meta",
            "n",
            "not_before",
            "phase",
            "post",
            "post_error",
            "post_gate",
            "post_intent",
            "post_unconfirmed",
            "posted_at",
            "queue_reason",
            "reanchored",
            "reject_reason",
            "revision",
            "run_id",
            "run_ids",
            "session_launched",
            "stale_head_sha",
            "stale_reason",
            "stale_since",
            "state",
            "tier",
            "tier_reasons",
            "updated_at",
        ]
    ),
    "item fields": frozenset(
        [
            "first_seen_at",
            "hook_decision_ids",
            "id",
            "instance",
            "last_seen_at",
            "latest_round",
            "pr",
            "pr_id",
            "repo",
            "rounds",
            "skip_reason",
            "state",
            "unreachable",
            "updated_at",
            "vetoed_head_sha",
        ]
    ),
    "revision fields": frozenset(["author", "created_at", "kind", "n", "sha256", "size"]),
    "hook record fields": frozenset(
        ["decision_ids", "duration_ms", "exit_code", "hook", "timed_out", "ts"]
    ),
    "round failure fields": frozenset(
        ["exit_code", "lower_reason", "reason", "retry_after_s", "retryable"]
    ),
    "round post fields": frozenset(
        ["already_posted", "moved", "plan_sha256", "posted_inline", "review_id", "warnings"]
    ),
    "post_error fields": frozenset(["at", "code", "exit_code", "landed", "reason", "retry"]),
    "poll report": frozenset(
        [
            "already_running",
            "closed",
            "deadline_hit",
            "discovered",
            "errors",
            "finalized",
            "finished_at",
            "hosts",
            "new_items",
            "not_due",
            "nudge_consumed",
            "out_of_scope",
            "queued",
            "revert_checked",
            "revert_filed",
            "skipped",
            "stale",
            "started",
            "started_at",
        ]
    ),
    "poll host fields": frozenset(
        ["complete", "error", "host", "listed", "snapshots", "snapshots_deferred"]
    ),
    "list result": frozenset(["items", "truncated"]),
    "show result": frozenset(["finalize", "hooks", "item", "next_actions", "revisions", "round"]),
    "edit result": frozenset(["changed", "revision", "round", "sha256", "size"]),
    "accept result": frozenset(["automatic", "outcomes", "post", "reanchored", "round"]),
    "accept dry-run result": frozenset(
        ["approve", "dry_run", "origin", "plan", "plan_sha256", "round"]
    ),
    "approve result": frozenset(["approval", "approved_with_review", "changed", "round"]),
    "approve dry-run result": frozenset(["dry_run", "head_sha", "plan", "plan_sha256", "round"]),
    "reject result": frozenset(
        [
            "changed",
            "dry_run",
            "item",
            "job_canceled",
            "job_resolved",
            "outcomes",
            "round",
            "run_canceled",
            "target",
            "warnings",
        ]
    ),
    "rerun result": frozenset(["dry_run", "forced", "item", "reopened", "round", "superseded"]),
    "resume result": frozenset(["dry_run", "kind", "round", "run_id"]),
    "nudge result": frozenset(["pending_since", "requested_at", "requests"]),
    "status result": frozenset(
        [
            "gatectl",
            "items",
            "last_poll",
            "nudge",
            "out_of_scope",
            "revert",
            "rounds",
            "skipped",
            "today",
            "unmatched_repo_keys",
            "waiting",
        ]
    ),
    "status today": frozenset(["limit", "rounds_started"]),
    "logs result": frozenset(["events", "item", "runs"]),
    "prune result": frozenset(["dry_run", "older_than", "results", "warnings"]),
    "cron install result": frozenset(
        ["action", "block", "changed", "dry_run", "replaced", "warnings"]
    ),
    "cron uninstall result": frozenset(["action", "block", "changed", "dry_run"]),
    "post-attention details fields": frozenset(
        [
            "code",
            "consecutive_failures",
            "failure_reason",
            "host",
            "kind",
            "retryable",
            "stale_reason",
            "waiting",
        ]
    ),
    "audit fields": frozenset(
        [
            "action",
            "actor",
            "attempt_id",
            "decision_id",
            "inputs",
            "phase",
            "result",
            "target",
            "ts",
        ]
    ),
    "audit inputs": frozenset([]),
    "post_intent fields": frozenset(
        [
            "actor",
            "approve",
            "attempts",
            "automatic",
            "call_started_at",
            "decision_ids",
            "plan_sha256",
            "reanchor_to",
            "revision",
            "revision_sha256",
            "started_at",
            "uncertain",
        ]
    ),
    "gate record fields": frozenset(
        [
            "attempts",
            "checked_at",
            "decision",
            "decision_id",
            "enforced",
            "error",
            "outcome",
            "policy",
            "state",
            "warnings",
        ]
    ),
    "status waiting keys": frozenset(
        ["daily_limit", "held", "retry_wait", "submit_failed", "waiting_slot"]
    ),
    "status last_poll fields": frozenset(["finished_at", "hosts", "started_at"]),
    "status last_poll host fields": frozenset(
        ["complete", "consecutive_failures", "error", "host", "snapshots_deferred"]
    ),
    "hooks.<name> entry fields": frozenset(["cmd"]),
    "validate result": frozenset(
        ["checks", "cron", "notes", "ok", "probe", "store", "tools", "warnings"]
    ),
}


def required_problem(
    raw: list[str],
    node: Any,
    extra: tuple[str, ...] = (),
    expected: frozenset[str] | None = None,
) -> str:
    """The schema's `required` against the prose list. Where the prose marks optional fields
    with `?`, `required` is exactly the unmarked fields. Where it marks none (it says only which
    fields exist), `required` is the pinned set (EXPECTED_REQUIRED) when there is one."""
    if not isinstance(node, dict) or ("required" not in node and expected is None):
        return ""
    names = plain(raw)
    required = set(node.get("required", []))
    if optional := {n for n in raw if n.endswith("?")}:
        marked = set(names) - {n.removesuffix("?") for n in optional}
        if required != marked:
            return f"required is {sorted(required)}, the prose marks {sorted(marked)}"
    elif expected is not None:
        if required != expected:
            return f"required is {sorted(required)}, the pinned set is {sorted(expected)}"
    elif stray := required - set(names) - set(extra):
        return f"required names fields the prose does not list: {sorted(stray)}"
    return ""


def run(check: Check, text: str, schemas: Schemas) -> str:
    body = section(text, check.heading)
    raw = check.prose(body)
    assert raw, f"{check.name}: the extractor found nothing (the prose or the pattern moved)"
    problems = compare(plain(raw), check.schema(schemas))
    if not check.schema_fn and not problems:
        problems = required_problem(
            raw, check.node(schemas), check.extra_schema_names, EXPECTED_REQUIRED.get(check.name)
        )
    return problems


@pytest.fixture
def schemas() -> Schemas:
    """A private copy of every schema, safe to mutate."""
    return {n: copy.deepcopy(load_schema(n)) for n in schema_names()}


@pytest.mark.parametrize("check", LISTED, ids=lambda c: c.name)
def test_prose_equals_schema(check: Check, schemas: Schemas) -> None:
    assert run(check, INTERFACE, schemas) == ""


@pytest.mark.parametrize("check", LISTED, ids=lambda c: c.name)
def test_schema_edit_alone_fails(check: Check, schemas: Schemas) -> None:
    check.add(schemas)
    assert "in the schema, not in the prose" in run(check, INTERFACE, schemas)
    fresh = {n: copy.deepcopy(load_schema(n)) for n in schema_names()}
    check.drop(fresh)
    assert "in the prose, not in the schema" in run(check, INTERFACE, fresh)


@pytest.mark.parametrize("check", LISTED, ids=lambda c: c.name)
def test_prose_edit_alone_fails(check: Check, schemas: Schemas) -> None:
    body = section(INTERFACE, check.heading)

    def pattern_for(value: str) -> re.Pattern[str]:
        return re.compile(rf"(?<=[`\"|:\[{{ ]){re.escape(value)}(?=[`\"|,\]}}?:)])")

    # rename the listed value that occurs least often, so the edit lands in the list itself (a
    # name the prose gives only in words, not as a token, cannot be renamed)
    placeable = [v for v in plain(check.prose(body)) if pattern_for(v).search(body)]
    assert placeable, f"{check.name}: no listed value can be placed in the prose"
    value = min(placeable, key=lambda v: len(pattern_for(v).findall(body)))
    pattern = pattern_for(value)
    renamed = INTERFACE.replace(body, pattern.sub("zz_mut", body))
    assert renamed != INTERFACE
    assert run(check, renamed, schemas) != ""


def _with_required(check: Check) -> bool:
    node = check.node({n: load_schema(n) for n in schema_names()}) if not check.schema_fn else None
    return isinstance(node, dict) and bool(node.get("required"))


REQUIRED_CHECKS = [c for c in LISTED if _with_required(c)]


def test_some_prose_lists_mark_optional_fields() -> None:
    marked = [
        c.name
        for c in REQUIRED_CHECKS
        if any(n.endswith("?") for n in c.prose(section(INTERFACE, c.heading)))
    ]
    assert marked, "no prose field list marks an optional field with `?` (the exact check is idle)"


@pytest.mark.parametrize("check", REQUIRED_CHECKS, ids=lambda c: c.name)
def test_required_edit_alone_fails(check: Check, schemas: Schemas) -> None:
    raw = check.prose(section(INTERFACE, check.heading))
    node = check.node(schemas)
    if any(n.endswith("?") for n in raw):
        node["required"].pop(0)  # the prose still says the field is required
    else:
        node["required"].append("zz_mut")  # a required field the prose never names
    assert "required" in run(check, INTERFACE, schemas)


def test_every_unmarked_prose_list_with_required_is_pinned() -> None:
    unmarked = {
        c.name
        for c in REQUIRED_CHECKS
        if not any(n.endswith("?") for n in c.prose(section(INTERFACE, c.heading)))
    }
    assert unmarked <= set(EXPECTED_REQUIRED)
    assert set(EXPECTED_REQUIRED) <= {c.name for c in LISTED}


PINNED_NONEMPTY = [c for c in LISTED if EXPECTED_REQUIRED.get(c.name)]


@pytest.mark.parametrize("check", PINNED_NONEMPTY, ids=lambda c: c.name)
def test_emptying_or_deleting_required_fails(check: Check, schemas: Schemas) -> None:
    check.node(schemas)["required"] = []
    assert "required" in run(check, INTERFACE, schemas)
    fresh = {n: copy.deepcopy(load_schema(n)) for n in schema_names()}
    del check.node(fresh)["required"]
    assert "required" in run(check, INTERFACE, fresh)


def test_an_optional_marker_in_the_prose_must_match_the_schema(schemas: Schemas) -> None:
    check = next(c for c in LISTED if c.name == "poll error fields")
    raw = check.prose(section(INTERFACE, check.heading))
    assert "details?" in raw
    assert run(check, INTERFACE, schemas) == ""
    node = check.node(schemas)
    node["required"].append("details")  # the prose marks `details?` optional
    assert "required" in run(check, INTERFACE, schemas)


# --- names the prose uses but does not list (reference checks, weaker than equality) -------

# (name, schema file, pointer, why there is no list to compare with)
REFERENCED = [
    ("verdict", "defs", "/$defs/verdict", "review-run's verdict values are named only in rules"),
    (
        "accept outcomes item",
        "cli/accept",
        "/properties/outcomes/items",
        "Gate outcomes names the fields in running text, not as a list",
    ),
    (
        "reject outcomes item",
        "cli/reject",
        "/properties/outcomes/items",
        "Gate outcomes names the fields in running text, not as a list",
    ),
]


def _in_code_spans(text: str) -> set[str]:
    return {w for span in codes(text) for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", span)}


@pytest.mark.parametrize("ref", REFERENCED, ids=lambda r: r[0])
def test_unlisted_names_are_used_in_the_prose(
    ref: tuple[str, str, str, str], schemas: Schemas
) -> None:
    _, file, pointer, _ = ref
    names = schema_names_of(follow(schemas, file, pointer))
    assert not set(names) - _in_code_spans(INTERFACE), "named nowhere in the prose"
    mutate_add(follow(schemas, file, pointer))
    assert set(schema_names_of(follow(schemas, file, pointer))) - _in_code_spans(INTERFACE)


def test_accept_and_reject_outcome_items_are_the_same_shape(schemas: Schemas) -> None:
    accept = follow(schemas, "cli/accept", "/properties/outcomes/items")
    reject = follow(schemas, "cli/reject", "/properties/outcomes/items")
    assert accept == reject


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
    expected = {"error", "accept-dry-run", "approve-dry-run", "show-draft"}
    for command in commands:
        expected.update(aliases.get(command, [command]))
    on_disk = {n.removeprefix("cli/") for n in schema_names() if n.startswith("cli/")}
    assert on_disk == expected
    assert "--dry-run" in section(INTERFACE, "### `accept`")
    assert "--dry-run" in section(INTERFACE, "### `approve`")
    assert "--draft" in section(INTERFACE, "### `show`")


def test_top_level_schemas_exist() -> None:
    assert {"config", "audit", "log", "defs"} <= set(schema_names())


def _hard_rule_codes(text: str) -> list[str]:
    """The codes each bullet of Hard rules leads with (before its first colon or ` are `)."""
    found: list[str] = []
    for line in text.splitlines():
        if line.startswith("- `"):
            found += codes(re.split(r":| are ", strip_parens(line), maxsplit=1)[0])
    return found


def test_hard_rule_codes_are_the_auto_blocked_codes(schemas: Schemas) -> None:
    """The bullets of Hard rules and `auto_blocked_code` are the same set (both directions).
    The skip codes are compared against the Skip rules table by the `skip_reason table` check."""
    prose = _hard_rule_codes(section(INTERFACE, "### Hard rules"))
    assert prose
    schema = schema_names_of(follow(schemas, "defs", "/$defs/auto_blocked_code"))
    assert compare(prose, schema) == ""
    schemas["defs"]["$defs"]["auto_blocked_code"]["enum"].append("zz_mut")
    assert "not in the prose" in compare(
        prose, schema_names_of(follow(schemas, "defs", "/$defs/auto_blocked_code"))
    )


def test_refusal_reasons_are_error_reasons(schemas: Schemas) -> None:
    """The refusal sentence is compared with `refusal_reason` by the `refusal reason` check. The
    other error reasons are the codes the exit-code table names for exit 2, 12 and 13."""
    refusal = set(schema_names_of(follow(schemas, "defs", "/$defs/refusal_reason")))
    error_reason = set(schema_names_of(follow(schemas, "defs", "/$defs/error_reason")))
    error_code = set(schema_names_of(follow(schemas, "defs", "/$defs/error_code")))
    assert refusal <= error_reason
    exits = section(INTERFACE, "## Exit codes")
    table = {
        c for row in table_rows(exits) if row[0] in {"2", "10", "12", "13"} for c in codes(row[1])
    }
    others = error_reason - refusal
    assert others <= table, sorted(others - table)
    hooks = set(schema_names_of(follow(schemas, "defs", "/$defs/hook_name")))  # `pre-round` vetoes
    assert table - others <= error_code | hooks, sorted(table - others - error_code - hooks)
    sentence = first(r"(Refusal reasons \(exit 20\):.*?)`human_required` is", exits)
    assert not others & set(codes(sentence)), "a non-refusal reason sits in the refusal sentence"


def test_error_envelope_required_fields(schemas: Schemas) -> None:
    prose = codes(first(r"Only (.*?) are required", section(INTERFACE, "### Error envelope")))
    assert sorted(prose) == sorted(follow(schemas, "defs", "/$defs/error_body")["required"])
    assert "`reason` is required when `code` is `refused`" in INTERFACE
    then = follow(schemas, "defs", "/$defs/error_body/allOf/0/then")
    assert then["required"] == ["reason"]


def test_pr_comment_error_codes_are_pinned_not_restated(schemas: Schemas) -> None:
    """The prose lists none of these codes (it points at `defs.json#pr_comment_error_code`), so
    this is a reference check, not an equality: the pointer exists, the enum is unique and
    every code the prose names for a pr-comment failure is in it."""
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


# Each grammar the prose states as a literal pattern, and where the schemas carry it.
GRAMMARS: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "actor": (
        r"\*\*Actor:\*\* `([^`]+)`",
        [("defs", "/$defs/actor")],
    ),
    "decision id": (
        r"at most 16, `([^`]+)`",
        [("defs", "/$defs/decision_id")],
    ),
    "policy name": (
        r"gatectl's pattern `([^`]+)`",
        [("defs", "/$defs/policy_name"), ("config", "/$defs/policy_name")],
    ),
    "refusal reason": (
        r"refusal grammar `([^`]+)`",
        [
            ("defs", "/$defs/post_error/properties/reason/oneOf/0"),
            ("defs", "/$defs/failure/properties/lower_reason/oneOf/0"),
            ("defs", "/$defs/error_body/properties/lower_reason/oneOf/0"),
            ("audit", "/properties/result/oneOf/0/properties/lower_reason/oneOf/0"),
        ],
    ),
}


def grammar_problem(name: str, text: str, schemas: Schemas) -> str:
    pattern, places = GRAMMARS[name]
    literal = first(pattern, text)
    return "; ".join(
        f"{file}{pointer} has {node.get('pattern')!r}, the prose {literal!r}"
        for file, pointer in places
        if (node := follow(schemas, file, pointer)).get("pattern") != literal
    )


@pytest.mark.parametrize("name", sorted(GRAMMARS))
def test_grammar_is_the_literal_of_the_prose(name: str, schemas: Schemas) -> None:
    assert grammar_problem(name, INTERFACE, schemas) == ""


@pytest.mark.parametrize("name", sorted(GRAMMARS))
def test_grammar_edit_in_one_place_fails(name: str, schemas: Schemas) -> None:
    literal = first(GRAMMARS[name][0], INTERFACE)
    assert grammar_problem(name, INTERFACE.replace(literal, literal + "x"), schemas) != ""
    for file, pointer in GRAMMARS[name][1]:
        fresh = {n: copy.deepcopy(load_schema(n)) for n in schema_names()}
        follow(fresh, file, pointer)["pattern"] += "x"
        assert grammar_problem(name, INTERFACE, fresh) != "", (file, pointer)


def test_audit_result_lower_fields_are_the_ones_the_prose_names(schemas: Schemas) -> None:
    """The prose names the pair twice (Post intent and recovery, Audit and log); the audit
    `result` properties carry both, and nothing else is claimed about the rest of `result`."""

    def problem(text: str) -> str:
        pairs = [
            codes(first(r"the audit `result` carries (`\w+` and `\w+`)", text)),
            codes(first(r"it carries (`\w+` and `\w+`) when pr-comment failed", text)),
        ]
        result = follow(schemas, "audit", "/properties/result/oneOf/0")["properties"]
        return "; ".join(
            f"{p} not in result {sorted(result)}" for p in pairs if set(p) - set(result)
        )

    assert problem(INTERFACE) == ""
    renamed = INTERFACE.replace("`lower_code` and `lower_reason`", "`lower_cod` and `lower_reason`")
    assert problem(renamed) != ""
    del schemas["audit"]["properties"]["result"]["oneOf"][0]["properties"]["lower_code"]
    assert problem(INTERFACE) != ""


def test_the_two_audit_result_shapes_are_the_same_object(schemas: Schemas) -> None:
    """`result` is spelled out for the outcome record (`oneOf`) and for the `allOf` `else` that
    keeps `attempted` records null; the two copies must not drift."""
    outcome = "/properties/result/oneOf/0"
    branch = "/allOf/0/else/properties/result"
    assert follow(schemas, "audit", outcome) == follow(schemas, "audit", branch)
    follow(schemas, "audit", branch)["properties"]["zz_mut"] = {"type": "string"}
    assert follow(schemas, "audit", outcome) != follow(schemas, "audit", branch)


def test_config_required_is_hosts_only(schemas: Schemas) -> None:
    rows = table_rows(section(INTERFACE, "## Config"))
    required = [codes(row[0])[0] for row in rows if "required" in row[1]]
    assert required == ["hosts"], "the prose marks these keys `(required)`"
    assert schemas["config"]["required"] == required


def test_poll_report_def_equals_the_poll_command_schema(schemas: Schemas) -> None:
    report = follow(schemas, "defs", "/$defs/poll_report")
    command = follow(schemas, "cli/poll")
    assert set(report["properties"]) == set(command["properties"])
    # the command schema may state a property itself or point at the def's own subschema; either
    # way the full subschema must be the same
    for key, sub in command["properties"].items():
        pointer = f"../defs.json#/$defs/poll_report/properties/{key}"
        assert sub in (report["properties"][key], {"$ref": pointer}), key
    assert sorted(report["required"]) == sorted(command["required"])


# --- per-author entries -----------------------------------------------------------------


def author_entry_problems(config: dict[str, Any], text: str = INTERFACE) -> str:
    """The `authors.<id>` row of the Config table and `$defs/author_rule` list the same entry
    fields with the same restrict-only values."""
    row = _config_row(section(text, "## Config"), "authors.<id>")[2]
    listed = codes(first(r"at least one of ((?:`[a-z_]+`(?:, )?)+):", row))
    entry = config["$defs"]["author_rule"]
    props = entry["properties"]
    problems = []
    if sorted(listed) != sorted(props):
        problems.append(f"prose {sorted(listed)}, schema {sorted(props)}")
    wants = {
        "start": props.get("start", {}).get("enum") == ["skip"] and "`start` only `skip`" in row,
        "auto_post": props.get("auto_post", {}).get("const") is False
        and "`auto_post` and `auto_approve` only `false`" in row,
        "auto_approve": props.get("auto_approve", {}).get("const") is False,
        "max_post_tier": props.get("max_post_tier", {}).get("enum") == [0, 1, 2, 3]
        and "the tiers 0 to 3" in row,
        "max_approve_tier": props.get("max_approve_tier", {}).get("enum") == [0, 1, 2, 3],
    }
    problems += [f"values of {k} differ" for k, ok in wants.items() if not ok]
    if entry.get("minProperties") != 1 or entry.get("additionalProperties") is not False:
        problems.append("entry must be non-empty and closed")
    if config["properties"]["authors"].get("maxProperties") != 1000 or "1000 entries" not in row:
        problems.append("1000 entries")
    return "; ".join(problems)


def test_author_entry_fields_equal_the_schema(schemas: Schemas) -> None:
    assert author_entry_problems(schemas["config"]) == ""


def test_author_entry_check_catches_a_schema_field(schemas: Schemas) -> None:
    schemas["config"]["$defs"]["author_rule"]["properties"]["zz_mut"] = {"const": False}
    assert "schema" in author_entry_problems(schemas["config"])


def test_author_entry_check_catches_a_loosened_value(schemas: Schemas) -> None:
    schemas["config"]["$defs"]["author_rule"]["properties"]["auto_post"] = {"type": "boolean"}
    assert "values of auto_post differ" in author_entry_problems(schemas["config"])


def test_author_entry_check_catches_a_prose_edit(schemas: Schemas) -> None:
    body = section(INTERFACE, "## Config")
    edited = INTERFACE.replace(
        body, body.replace("`max_approve_tier`: `start`", "`zz_mut`: `start`")
    )
    assert edited != INTERFACE
    assert author_entry_problems(schemas["config"], edited) != ""


# --- config keys ------------------------------------------------------------------------

# Keys whose value is a structure listed elsewhere: `me` and `hooks.<name>` entries by the `me
# fields`, `config hooks keys` and `hooks.<name> entry fields` checks, `repos` by the per-repo
# test below. The key test compares their parents only.
_LEAF_KEYS = {"me", "hooks", "templates", "repos"}


def _config_prose_keys(text: str = INTERFACE, only: str | None = None) -> set[str]:
    """The keys of the Config table; with `only`, those whose notes contain that phrase."""
    keys: set[str] = set()
    for row in table_rows(section(text, "## Config")):
        if only is not None and only not in row[2]:
            continue
        for key in codes(row[0]):
            keys.add(re.sub(r"\.<[a-z]+>$", "", key))
    return keys


def _global_only_keys(text: str = INTERFACE) -> set[str]:
    sentence = first(
        r"(`include`, `exclude`.*?) are global only", section(text, "### Config validation")
    )
    return set(codes(sentence))


def _flatten(node: dict[str, Any], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for name, sub in node["properties"].items():
        dotted = f"{prefix}{name}"
        if "properties" in sub and dotted not in _LEAF_KEYS:
            keys |= _flatten(sub, f"{dotted}.")
        else:
            keys.add(dotted)
    return keys


def config_key_problems(config: dict[str, Any], text: str = INTERFACE) -> str:
    """The global keys are the table's keys without the ones it marks `per repo only`; the
    per-repo keys are the global keys the prose lets a repo override, plus the `per repo only`
    ones, and never a key the prose calls global only."""
    repo = next(iter(config["properties"]["repos"]["patternProperties"].values()))
    global_keys, repo_keys = _flatten(config), _flatten(repo)
    global_only = _global_only_keys(text)
    problems = []
    repo_only = _config_prose_keys(text, only="per repo only")
    prose = _config_prose_keys(text) - repo_only
    if prose != global_keys:
        problems.append(
            f"prose only {sorted(prose - global_keys)}, schema only {sorted(global_keys - prose)}"
        )
    if (repo_keys - global_keys) != repo_only:
        problems.append(
            f"per-repo keys that are not global keys: {sorted(repo_keys - global_keys)}, "
            f"the prose says per repo only: {sorted(repo_only)}"
        )
    # a section named whole (`revert`) stands for every key under it
    leaked = {k for k in repo_keys if k in global_only or k.split(".")[0] in global_only}
    if leaked:
        problems.append(f"global-only keys in the per-repo schema: {sorted(leaked)}")
    covered = {
        k
        for k in global_only
        if k in global_keys or any(g.startswith(f"{k}.") for g in global_keys)
    }
    if missing := global_only - covered:
        problems.append(f"global-only keys the global schema lacks: {sorted(missing)}")
    return "; ".join(problems)


def test_config_keys_equal_the_schema(schemas: Schemas) -> None:
    assert config_key_problems(schemas["config"]) == ""


def test_config_key_check_catches_a_new_global_key(schemas: Schemas) -> None:
    schemas["config"]["properties"]["zz_mut"] = {"type": "string"}
    assert "schema only ['zz_mut']" in config_key_problems(schemas["config"])


def test_config_key_check_catches_a_global_only_key_in_the_repo_schema(schemas: Schemas) -> None:
    repo = next(iter(schemas["config"]["properties"]["repos"]["patternProperties"].values()))
    repo["properties"]["start"] = {
        "type": "object",
        "properties": {"external_authors": {"type": "string"}},
    }
    problem = config_key_problems(schemas["config"])
    assert "global-only keys in the per-repo schema: ['start.external_authors']" in problem


def test_config_key_check_catches_a_repo_only_key(schemas: Schemas) -> None:
    repo = next(iter(schemas["config"]["properties"]["repos"]["patternProperties"].values()))
    repo["properties"]["zz_mut"] = {"type": "string"}
    assert "per-repo keys that are not global keys: ['auto_approve.paths', 'zz_mut']" in (
        config_key_problems(schemas["config"])
    )


def test_config_key_check_catches_a_prose_edit(schemas: Schemas) -> None:
    body = section(INTERFACE, "## Config")
    renamed = INTERFACE.replace(body, body.replace("`jobs.queue`", "`jobs.zz_mut`"))
    assert renamed != INTERFACE
    assert config_key_problems(schemas["config"], renamed) != ""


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


# --- notification templates (#47) ---------------------------------------------------------


def template_field_lists(text: str = INTERFACE) -> dict[str, list[str]]:
    """The Fields table of Notification templates: hook name -> the field names it lists."""
    body = section(text, "### Notification templates")
    rows = [r for r in table_rows(body) if r[0].startswith("`post-") and "{{" not in r[1]]
    return {codes(r[0])[0]: codes(r[1]) for r in rows}


def template_default_texts(text: str = INTERFACE) -> dict[str, str]:
    """The default-text table of Notification templates: hook name -> its default template."""
    body = section(text, "### Notification templates")
    rows = [r for r in table_rows(body) if r[0].startswith("`post-") and "{{" in r[1]]
    return {codes(r[0])[0]: re.fullmatch(r"`(.*)`", r[1]).group(1) for r in rows}  # type: ignore[union-attr]


def template_problems(config: dict[str, Any], text: str = INTERFACE) -> str:
    from review_watch import noticetext
    from review_watch.noticetext import compile_template

    lists = template_field_lists(text)
    problems = []
    for hook, names in lists.items():
        if len(names) != len(set(names)):
            problems.append(f"{hook} lists a field twice")
        if names != list(noticetext.FIELDS.get(hook, ())):
            problems.append(
                f"{hook}: prose {names} != code {list(noticetext.FIELDS.get(hook, ()))}"
            )
    if set(lists) != set(noticetext.TEMPLATE_HOOKS):
        problems.append(f"hooks: prose {sorted(lists)}, code {sorted(noticetext.TEMPLATE_HOOKS)}")
    for hook, default in template_default_texts(text).items():
        if compile_template(hook, default) != noticetext.DEFAULTS.get(hook):
            problems.append(f"{hook}: the default text differs from the code's")
    if set(template_default_texts(text)) != set(noticetext.TEMPLATE_HOOKS):
        problems.append("the default texts do not cover the three post hooks")
    if set(config["properties"]["templates"]["properties"]) != set(lists):
        problems.append("the config schema's template hooks differ from the prose")
    return "; ".join(problems)


def test_template_fields_and_hooks_equal_code_and_schema(schemas: Schemas) -> None:
    assert template_problems(schemas["config"]) == ""


def test_template_check_catches_a_schema_hook(schemas: Schemas) -> None:
    schemas["config"]["properties"]["templates"]["properties"]["pre-round"] = {"type": "string"}
    assert "config schema" in template_problems(schemas["config"])


def test_template_check_catches_a_prose_field_edit(schemas: Schemas) -> None:
    body = section(INTERFACE, "### Notification templates")
    edited = INTERFACE.replace(body, body.replace("`coverage_status`, ", "", 1))
    assert edited != INTERFACE
    assert "post-draft" in template_problems(schemas["config"], edited)


def test_template_check_catches_a_default_text_edit(schemas: Schemas) -> None:
    body = section(INTERFACE, "### Notification templates")
    edited = INTERFACE.replace(body, body.replace("draft ready on", "draft zz on", 1))
    assert "default text differs" in template_problems(schemas["config"], edited)


def test_template_check_catches_a_prose_hook_edit(schemas: Schemas) -> None:
    body = section(INTERFACE, "### Notification templates")
    edited = INTERFACE.replace(body, body.replace("| `post-post` |", "| `post-zz` |", 1))
    assert "hooks:" in template_problems(schemas["config"], edited)


# --- the extractors themselves ----------------------------------------------------------


def test_section_stops_at_the_next_heading_of_the_same_level() -> None:
    text = "## A\nx\n### B\ny\n## C\nz\n"
    assert section(text, "## A") == "## A\nx\n### B\ny\n"
    assert section(text, "### B") == "### B\ny\n"


def test_top_level_items_respects_nesting() -> None:
    assert top_level_items("`a` (x, y), `b`, `c` [1, 2]") == ["`a` (x, y)", "`b`", "`c` [1, 2]"]
    assert brace_fields("{a, b?, c:[{x, y}], d}") == ["a", "b?", "c", "d"]
    assert plain(brace_fields("{a, b?, c:[{x, y}], d}")) == ["a", "b", "c", "d"]


def test_compare_reports_both_directions_and_duplicates() -> None:
    assert compare(["a", "b"], ["b", "a"]) == ""
    assert "not in the schema: ['c']" in compare(["a", "c"], ["a"])
    assert "not in the prose: ['b']" in compare(["a"], ["a", "b"])
    assert "twice" in compare(["a", "a"], ["a"])


def test_schema_dir_files_are_all_known() -> None:
    assert {p.relative_to(SCHEMA_DIR).as_posix() for p in SCHEMA_DIR.rglob("*.json")} == {
        f"{n}.json" for n in schema_names()
    }
