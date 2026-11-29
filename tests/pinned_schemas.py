"""Validate documents against a sibling tool's pinned schemas (``tests/schemas/<tool>/``).

Schemas are addressed by their path under the tool's dir without ``.json``
(``pinned_validator("forgectl", "cli/prs")``). Every pinned schema is registered under its
``$id`` so relative ``$ref``s resolve offline; nothing is ever fetched.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

PINNED = Path(__file__).resolve().parent / "schemas"


def load(tool: str, name: str) -> dict[str, Any]:
    return json.loads((PINNED / tool / f"{name}.json").read_text(encoding="utf-8"))


@cache
def _registry() -> Registry:
    resources = []
    for path in sorted(PINNED.rglob("*.json")):
        if "golden" in path.parts or path.name == "PIN.json":
            continue
        schema = json.loads(path.read_text(encoding="utf-8"))
        resources.append(
            (schema["$id"], Resource.from_contents(schema, default_specification=DRAFT202012))
        )
    return Registry().with_resources(resources)


def pinned_validator(tool: str, name: str) -> Draft202012Validator:
    return Draft202012Validator(
        load(tool, name), registry=_registry(), format_checker=FormatChecker()
    )


def problems(doc: Any, tool: str, name: str) -> list[str]:
    found = pinned_validator(tool, name).iter_errors(doc)
    return sorted(
        f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in found
    )


def assert_valid(doc: Any, tool: str, name: str) -> None:
    errs = problems(doc, tool, name)
    assert not errs, f"pinned {tool}/{name} rejects the document:\n" + "\n".join(errs)
