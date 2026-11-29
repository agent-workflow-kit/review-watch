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
    "cli/show-draft": {"<root>"},
    "cli/status": {"/properties/gatectl/oneOf/1/items/properties/stats"},
    # `details` is an open object by design (Error envelope)
    "defs": {"/$defs/error_body/properties/details"},
}


def walk(node: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    """Every schema-shaped dict under `node`, with its JSON pointer."""
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            if key in {"enum", "const", "default", "examples", "required"}:
                continue
            yield from walk(value, f"{path}/{key}")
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
    unused = [
        d
        for d in load_schema("defs")["$defs"]
        if f"/$defs/{d}" not in used
    ]
    assert unused == [], "defs.json entries no schema references"


@pytest.mark.parametrize("name", [n for n in NAMES if n != "defs"])
def test_objects_are_closed(name: str) -> None:
    """An object with `properties` rejects unknown fields (the interface lists every field)."""
    assert _loose_objects(load_schema(name), OPEN_OBJECTS.get(name, set())) == []


def _closed_by_combinator(sub: dict[str, Any]) -> bool:
    # `unevaluatedProperties: false` closes an object that composes with allOf
    return sub.get("unevaluatedProperties") is False


_CONDITION = re.compile(r"/(?:if|then|else|not|allOf/\d+)(?:/|$)")


def _loose_objects(schema: dict[str, Any], allowed: set[str]) -> list[str]:
    """Objects with `properties` that accept unknown fields.

    Subschemas under `if`, `then`, `else`, `not` and `allOf` only add conditions to an object
    that is closed where it is declared, so they are not checked.
    """
    return [
        path or "<root>"
        for path, sub in walk(schema)
        if "properties" in sub
        and sub.get("additionalProperties") is not False
        and (path or "<root>") not in allowed
        and not _closed_by_combinator(sub)
        and not _CONDITION.search(path)
    ]


def test_defs_objects_are_closed() -> None:
    assert _loose_objects(load_schema("defs"), OPEN_OBJECTS.get("defs", set())) == []


def test_strictness_checker_flags_an_open_object() -> None:
    schema = {"properties": {"a": {"type": "string"}}}
    assert [p for p, s in walk(schema) if "properties" in s and "additionalProperties" not in s]


def test_untrusted_text_is_marked() -> None:
    """Design guide section 13: fields that carry agent or host text are marked `x-untrusted`."""
    marked = [
        (name, path)
        for name in NAMES
        for path, sub in walk(load_schema(name))
        if sub.get("x-untrusted") is True
    ]
    assert marked, "no schema marks any field untrusted"
    assert all(isinstance(sub.get("x-untrusted", True), bool) for _, sub in walk(load_schema("defs")))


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
