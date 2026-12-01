"""Structure of `schemas/`: meta-validation, identity, references and strictness."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urldefrag, urljoin

import pytest
from jsonschema import Draft202012Validator

from tests.schema_helpers import (
    DRAFT,
    SCHEMA_DIR,
    assert_invalid,
    assert_valid,
    errors,
    load_schema,
    registry,
    schema_names,
)

NAMES = schema_names()

# Objects that are open on purpose (`additionalProperties` not false), by schema and JSON path.
# Anything else with `properties` must close itself, so a stray field fails validation.
OPEN_OBJECTS: dict[str, set[str]] = {
    # pr-comment's or gatectl's own documents, passed through; their schemas are pinned elsewhere
    "cli/accept-dry-run": {"/properties/plan"},
    "cli/approve-dry-run": {"/properties/plan"},
    "cli/show-draft": {"<root>"},
    "cli/status": {"/properties/gatectl/oneOf/1/items/properties/stats"},
    # `details` is an open object by design (Error envelope)
    "defs": {"/$defs/error_body/properties/details"},
}


# Keywords whose value is data (not a schema) and keywords whose value maps a *name* to a schema.
_DATA_KEYS = {"enum", "const", "default", "examples", "required"}
_NAME_MAPS = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}


def walk(node: Any, path: str = "", names: bool = False) -> Iterator[tuple[str, Any]]:
    """Every schema-shaped dict under `node`, with its JSON pointer.

    Data keywords are skipped, but only where they are keywords: a property (or definition) that
    happens to be called `required` or `enum` is a name in a name map and is walked. The name map
    itself is not a schema and is not yielded.
    """
    if isinstance(node, dict):
        if not names:
            yield path, node
        for key, value in node.items():
            if not names and key in _DATA_KEYS:
                continue
            yield from walk(value, f"{path}/{key}", names=(not names and key in _NAME_MAPS))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from walk(value, f"{path}/{i}")


def test_schema_tree_is_not_empty() -> None:
    assert {"config", "defs", "audit", "log", "cli/error", "hooks/pre-round"} <= set(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_schema_meta_validates(name: str) -> None:
    Draft202012Validator.check_schema(load_schema(name))


@pytest.mark.parametrize("name", NAMES)
def test_schema_declares_the_awkit_draft(name: str) -> None:
    assert load_schema(name)["$schema"] == DRAFT


@pytest.mark.parametrize("name", NAMES)
def test_schema_id_is_its_path(name: str) -> None:
    assert load_schema(name)["$id"] == f"review-watch/{name}.json"


@pytest.mark.parametrize("name", NAMES)
def test_schema_has_title_and_description(name: str) -> None:
    schema = load_schema(name)
    assert schema.get("title")
    assert schema.get("description")


def test_meta_validation_rejects_a_broken_schema() -> None:
    from jsonschema import SchemaError

    with pytest.raises(SchemaError):
        Draft202012Validator.check_schema({"type": "objekt"})
    with pytest.raises(SchemaError):
        Draft202012Validator.check_schema({"properties": {"a": {"minimum": "high"}}})


def _refs(node: Any) -> Iterator[str]:
    for _, sub in walk(node):
        ref = sub.get("$ref")
        if isinstance(ref, str):
            yield ref


@pytest.mark.parametrize("name", NAMES)
def test_every_reference_resolves(name: str) -> None:
    schema = load_schema(name)
    resolver = registry().resolver(base_uri=schema["$id"])
    refs = list(_refs(schema))
    for ref in refs:
        resolver.lookup(ref)  # raises Unresolvable when the file or the pointer is missing
    # a reference never leaves the tree, never carries a scheme
    for ref in refs:
        target, _ = urldefrag(urljoin(schema["$id"], ref))
        assert target.startswith("review-watch/"), ref


def test_reference_checker_catches_a_dangling_pointer() -> None:
    resolver = registry().resolver(base_uri="review-watch/cli/list.json")
    for bad in ("../defs.json#/$defs/no_such_def", "../nowhere.json#/$defs/x"):
        with pytest.raises(Exception, match="Unresolvable|PointerToNowhere|nowhere|no_such"):
            resolver.lookup(bad)


def test_every_definition_is_used() -> None:
    """A shared definition no schema references is dead weight and a drift hazard."""
    used: set[str] = set()
    for name in NAMES:
        schema = load_schema(name)
        for ref in _refs(schema):
            target, fragment = urldefrag(urljoin(schema["$id"], ref))
            if target == "review-watch/defs.json" or target == schema["$id"]:
                used.add("/".join(fragment.split("/")[:3]))  # `/$defs/<name>` of a deeper pointer
    # a definition may be used only through another definition (counted above)
    unused = [d for d in load_schema("defs")["$defs"] if f"/$defs/{d}" not in used]
    assert unused == [], "defs.json entries no schema references"


@pytest.mark.parametrize("name", [n for n in NAMES if n != "defs"])
def test_objects_are_closed(name: str) -> None:
    """An object with `properties` rejects unknown fields (the interface lists every field)."""
    assert _loose_objects(load_schema(name), OPEN_OBJECTS.get(name, set())) == []


def _closed(sub: dict[str, Any]) -> bool:
    """`additionalProperties: false`, or `unevaluatedProperties: false` for an object that
    composes with allOf."""
    return sub.get("additionalProperties") is False or sub.get("unevaluatedProperties") is False


_BRANCH = re.compile(r"/(?:then|else|allOf/\d+)(?:/(?:anyOf|oneOf)/\d+)*$")
_PURE_CONDITION = re.compile(r"/(?:if|not)(?:/|$)")


def node_at(schema: dict[str, Any], path: str) -> Any:
    node: Any = schema
    for token in [t for t in path.split("/") if t]:
        node = node[int(token)] if isinstance(node, list) else node[token]
    return node


def _owner(path: str) -> str:
    """The object a `then`, `else` or `allOf` branch adds conditions to."""
    while _BRANCH.search(path):
        path = _BRANCH.sub("", path, count=1)
    return path


def _loose_objects(schema: dict[str, Any], allowed: set[str]) -> list[str]:
    """Objects with `properties` that accept unknown fields.

    `if` and `not` subtrees are pure conditions and are skipped. A `then`, `else` or `allOf`
    branch (or an `anyOf` or `oneOf` alternative inside one) is checked against the object it
    belongs to (its owner): it may only constrain properties the closed owner declares (or the
    owner closes with `unevaluatedProperties`).
    Every other object, including one nested inside a branch, must close itself.
    """
    loose: list[str] = []
    for path, sub in walk(schema):
        if "properties" not in sub or _PURE_CONDITION.search(path):
            continue
        name = path or "<root>"
        if _BRANCH.search(path):
            owner_path = _owner(path)
            owner = node_at(schema, owner_path)
            declared = set(owner.get("properties", {}))
            open_branch = not _closed(owner) or (
                owner.get("unevaluatedProperties") is not False
                and bool(set(sub["properties"]) - declared)
            )
            if open_branch and name not in allowed and (owner_path or "<root>") not in allowed:
                loose.append(name)
        elif not _closed(sub) and name not in allowed:
            loose.append(name)
    return loose


def _stale_allowances(schema: dict[str, Any], allowed: set[str]) -> list[str]:
    """Entries of `allowed` that no longer name an open object."""
    open_now = set(_loose_objects(schema, set()))
    return sorted(allowed - open_now)


def test_defs_objects_are_closed() -> None:
    assert _loose_objects(load_schema("defs"), OPEN_OBJECTS.get("defs", set())) == []


@pytest.mark.parametrize("name", sorted(OPEN_OBJECTS))
def test_open_object_allowances_are_not_stale(name: str) -> None:
    """An OPEN_OBJECTS entry that names nothing open any more is dead and must go."""
    assert _stale_allowances(load_schema(name), OPEN_OBJECTS[name]) == []


def test_strictness_checker_flags_an_open_object() -> None:
    schema = {"properties": {"a": {"type": "string"}}}
    assert _loose_objects(schema, set()) == ["<root>"]
    nested = {"additionalProperties": False, "properties": {"a": {"properties": {"b": {}}}}}
    assert _loose_objects(nested, set()) == ["/properties/a"]


def test_strictness_checker_honours_and_audits_the_allow_list() -> None:
    nested = {"additionalProperties": False, "properties": {"a": {"properties": {"b": {}}}}}
    assert _loose_objects(nested, {"/properties/a"}) == []
    assert _stale_allowances(nested, {"/properties/a"}) == []
    # an entry for a closed or missing object is stale
    assert _stale_allowances(nested, {"/properties/a", "<root>", "/nowhere"}) == [
        "/nowhere",
        "<root>",
    ]


def test_strictness_checker_checks_condition_branches() -> None:
    def owner(**extra: Any) -> dict[str, Any]:
        return {
            "properties": {"a": {}, "kind": {}},
            "allOf": [{"if": {"properties": {"kind": {"const": 1}}}, "then": {}, "else": {}}],
            **extra,
        }

    # an `if` of properties is a condition, never flagged
    closed = owner(additionalProperties=False)
    assert _loose_objects(closed, set()) == []
    # a branch constraining a property the closed owner declares is fine
    closed["allOf"][0]["then"] = {"properties": {"a": {"type": "string"}}}
    assert _loose_objects(closed, set()) == []
    # a branch declaring a field the closed owner does not is flagged
    closed["allOf"][0]["else"] = {"properties": {"zz": {"type": "string"}}}
    assert _loose_objects(closed, set()) == ["/allOf/0/else"]
    # unevaluatedProperties: false on the owner evaluates the branch's fields too
    composed = owner(unevaluatedProperties=False)
    composed["allOf"][0]["else"] = {"properties": {"zz": {"type": "string"}}}
    assert _loose_objects(composed, set()) == []
    # an open object inside a branch is flagged on its own
    nested = owner(additionalProperties=False)
    nested["allOf"][0]["then"] = {"properties": {"a": {"type": "object", "properties": {"x": {}}}}}
    assert _loose_objects(nested, set()) == ["/allOf/0/then/properties/a"]
    # a branch of an open owner is open (and the owner can carry the allowance)
    opened = owner()
    opened["allOf"][0]["then"] = {"properties": {"a": {"type": "string"}}}
    assert _loose_objects(opened, set()) == ["<root>", "/allOf/0/then"]
    assert _loose_objects(opened, {"<root>"}) == []


def test_walk_skips_data_keywords_but_not_property_names() -> None:
    schema = {
        "required": ["a"],
        "enum": [{"properties": {"hidden": 1}}],
        "properties": {
            "required": {"type": "object", "properties": {"inner": {"x-untrusted": True}}},
            "enum": {"type": "string"},
        },
    }
    paths = {p for p, _ in walk(schema)}
    assert "/properties/required" in paths
    assert "/properties/required/properties/inner" in paths
    assert "/properties/enum" in paths
    assert "/properties" not in paths  # the name map is not a schema
    assert not any("hidden" in p or p.startswith("/enum") for p in paths)


def test_untrusted_text_is_marked() -> None:
    """Design guide section 13: fields that carry agent or host text are marked `x-untrusted`."""
    marked = [
        (name, path)
        for name in NAMES
        for path, sub in walk(load_schema(name))
        if sub.get("x-untrusted") is True
    ]
    assert marked, "no schema marks any field untrusted"
    assert all(
        isinstance(sub.get("x-untrusted", True), bool) for _, sub in walk(load_schema("defs"))
    )


# --- the helper itself ------------------------------------------------------------------


def test_helper_validates_an_error_envelope() -> None:
    assert_valid({"error": {"code": "usage", "message": "bad flag"}}, "cli/error")


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"error": {"code": "usage"}},
        {"error": {"code": "no_such_code", "message": "x"}},
        {"error": {"code": "usage", "message": "x"}, "extra": 1},
        {"error": {"code": "usage", "message": "x", "stray": 1}},
        {"error": {"code": "refused", "message": "x"}},
    ],
)
def test_helper_rejects_bad_envelopes(document: object) -> None:
    assert_invalid(document, "cli/error")


def test_helper_validates_a_definition_and_reports_paths() -> None:
    assert_valid("rw-abcdefgh", "defs", "item_id")
    problems = errors({"error": {"code": 5, "message": "x"}}, "cli/error")
    assert any(p.startswith("error/code:") for p in problems)


def test_helper_resolves_cross_file_references() -> None:
    assert_invalid({"items": [{"id": "bogus"}], "truncated": False}, "cli/list")


def test_schemas_dir_has_only_json() -> None:
    files = [p for p in SCHEMA_DIR.rglob("*") if p.is_file() and not p.name.startswith(".")]
    assert {p.suffix for p in files} == {".json"}


# --- identifier grammars (the review id mirrors the sanitizer's grammar, PR #55) ----------


@pytest.mark.parametrize(
    "value",
    ["a", "r1", "PRR_kw.x:y@z/q=+#-", "#abc", "a" * 128, "1-2", "x#-"],
)
def test_review_id_accepts(value: str) -> None:
    assert_valid(value, "defs", "review_id")


@pytest.mark.parametrize("value", ["", "-lead", "a" * 129, "has space", "a\tb", "é", "a$b"])
def test_review_id_rejects(value: str) -> None:
    assert_invalid(value, "defs", "review_id")


@pytest.mark.parametrize("char", list("#/=+"))
def test_review_id_allows_host_punctuation(char: str) -> None:
    assert_valid(f"a{char}b", "defs", "review_id")
    assert_valid(f"{char}ab", "defs", "review_id")


def test_review_id_stays_nullable_and_untrusted_where_it_is_a_result_field() -> None:
    fields = [
        load_schema("defs")["$defs"]["post_result"]["properties"]["review_id"],
        load_schema("hooks/post-post")["properties"]["review_id"],
        load_schema("audit")["properties"]["result"]["oneOf"][0]["properties"]["review_id"],
    ]
    for field in fields:
        refs = [alt.get("$ref", "") for alt in field["oneOf"]]
        assert any(
            r.endswith("defs.json#/$defs/review_id") or r == "#/$defs/review_id" for r in refs
        )
        assert {"type": "null"} in field["oneOf"]
        assert field["x-untrusted"] is True


@pytest.mark.parametrize("value", ["rw-abcdefgh#1", "rw-abcdefgh#10", "rw-abcdefgh#999999999"])
def test_round_id_accepts(value: str) -> None:
    assert_valid(value, "defs", "round_id")


@pytest.mark.parametrize(
    "value",
    [
        "rw-abcdefgh#0",
        "rw-abcdefgh#01",
        "rw-abcdefgh#1000000000",
        "rw-abcdefgh#",
        "rw-abcdefgh",
        "rw-abcdefg#1",
        "rw-abcdefg1#1",
    ],
)
def test_round_id_rejects(value: str) -> None:
    assert_invalid(value, "defs", "round_id")


# --- round numbers and event ids (n runs from 1 to 999999999) ---------------------------

_HOOKS = ["post-draft", "post-attention", "post-post"]


def _property_errors(instance: Any, schema: dict[str, Any]) -> list[Any]:
    return list(Draft202012Validator(schema, registry=registry()).iter_errors(instance))


@pytest.mark.parametrize("hook", ["pre-round", "post-draft", "post-post"])
def test_hook_round_number_is_bounded(hook: str) -> None:
    n = load_schema(f"hooks/{hook}")["properties"]["n"]
    assert not _property_errors(999999999, n)
    assert _property_errors(1000000000, n)
    assert _property_errors(0, n)


@pytest.mark.parametrize("path", ["round", "revision"])
def test_defs_round_number_is_bounded(path: str) -> None:
    n = load_schema("defs")["$defs"][path]["properties"]["n"]
    assert not _property_errors(999999999, n)
    assert _property_errors(1000000000, n)


@pytest.mark.parametrize("hook", _HOOKS)
@pytest.mark.parametrize(
    "value",
    ["rw-abcdefgh#1-%s-1", "rw-abcdefgh#999999999-%s-3", "rw-abcdefgh-%s-2"],
)
def test_event_id_accepts(hook: str, value: str) -> None:
    schema = load_schema(f"hooks/{hook}")["properties"]["event_id"]
    assert not _property_errors(value % hook, schema)


@pytest.mark.parametrize("hook", _HOOKS)
@pytest.mark.parametrize(
    "value",
    [
        "rw-abcdefgh#0-%s-1",
        "rw-abcdefgh#01-%s-1",
        "rw-abcdefgh#1000000000-%s-1",
        "rw-abcdefgh#-%s-1",
    ],
)
def test_event_id_rejects_bad_round_numbers(hook: str, value: str) -> None:
    schema = load_schema(f"hooks/{hook}")["properties"]["event_id"]
    assert _property_errors(value % hook, schema)
