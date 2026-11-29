"""Load `schemas/` and validate documents against it (shared by schema tests and golden tests).

Schemas name each other by relative `$id` (`review-watch/cli/list.json`) and reference shared
definitions with relative `$ref`s, so every schema is registered under its `$id` and nothing is
ever fetched. A schema is addressed by its path under `schemas/` without `.json`:
`cli/list`, `hooks/post-draft`, `config`, `audit`, `log`, `defs`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = ROOT / "schemas"
DRAFT = "https://json-schema.org/draft/2020-12/schema"


def schema_names() -> list[str]:
    """Every schema, as its path under `schemas/` without the extension."""
    return sorted(
        p.relative_to(SCHEMA_DIR).with_suffix("").as_posix() for p in SCHEMA_DIR.rglob("*.json")
    )


def load_schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMA_DIR / f"{name}.json").read_text(encoding="utf-8"))


@cache
def registry() -> Registry:
    resources = [
        (schema["$id"], Resource.from_contents(schema, default_specification=DRAFT202012))
        for schema in (load_schema(n) for n in schema_names())
    ]
    return Registry().with_resources(resources)


def validator(name: str, definition: str | None = None) -> Draft202012Validator:
    """A validator for a schema, or for one `$defs` entry of it (`validator("defs", "round")`)."""
    schema = load_schema(name)
    if definition is not None:
        schema = {"$ref": f"{schema['$id']}#/$defs/{definition}"}
    return Draft202012Validator(schema, registry=registry(), format_checker=FormatChecker())


def errors(instance: Any, name: str, definition: str | None = None) -> list[str]:
    """Every violation, as `<json path>: <message>` (empty when the document is valid)."""
    found = validator(name, definition).iter_errors(instance)
    return sorted(
        f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in found
    )


def assert_valid(instance: Any, name: str, definition: str | None = None) -> None:
    problems = errors(instance, name, definition)
    assert not problems, f"{name} rejects the document:\n" + "\n".join(problems)


def assert_invalid(instance: Any, name: str, definition: str | None = None) -> None:
    assert errors(instance, name, definition), f"{name} accepts a document it must reject"


def load_jsonl(text: str) -> Iterator[Any]:
    """Records of a `.jsonl` text, one JSON document per non-empty line."""
    for line in text.splitlines():
        if line.strip():
            yield json.loads(line)
