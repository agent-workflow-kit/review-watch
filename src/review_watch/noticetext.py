"""Notification text templates: compile at load, render at delivery (#47, design D-25).

A template is literal text with ``{{name}}`` tokens, where ``name`` is a scalar field of one post
hook's payload (``details.code`` and ``severity_counts.major`` address the leaves of the one-level
objects). There are no filters, conditionals, escapes or expressions, and rendering is a single
pass: a value is never scanned for tokens.

Pure: this module imports neither ``config`` nor ``hooks``; tests pin :data:`FIELDS` to
``hooks.PAYLOAD_KEYS`` and the payload schemas. Messages name the problem and never quote the
template.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from review_watch.sanitize import is_safe_char

MAX_TEMPLATE_CHARS: Final = 1024
MAX_TOKENS: Final = 32
MAX_TEXT_CHARS: Final = 4096

TEMPLATE_HOOKS: Final = ("post-draft", "post-attention", "post-post")

_COMMON: Final = (
    "tool",
    "hook",
    "object_type",
    "object_id",
    "event_id",
    "repo",
    "pr",
    "item",
    "n",
    "head_sha",
)
_SEVERITIES: Final = ("blocker", "major", "minor", "nit", "info", "unspecified")
_DETAILS: Final = (
    "kind",
    "failure_reason",
    "retryable",
    "stale_reason",
    "host",
    "consecutive_failures",
    "code",
    "waiting",
)

# The closed list of addressable names per hook. Lists (labels, decision_ids) and whole objects
# (severity_counts, details) are not addressable.
FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    "post-draft": (
        *_COMMON,
        "draft_id",
        "tier",
        "verdict",
        "coverage_status",
        *(f"severity_counts.{s}" for s in _SEVERITIES),
    ),
    "post-attention": (*_COMMON, "reason", *(f"details.{d}" for d in _DETAILS)),
    "post-post": (*_COMMON, "actor", "review_id", "automatic", "reanchored", "edited"),
}

_NOT_ADDRESSABLE: Final = {
    "labels": "a list",
    "decision_ids": "a list",
    "tier_reasons": "a list",
    "severity_counts": "an object",
    "details": "an object",
}
_ALL_NAMES: Final = frozenset(n for names in FIELDS.values() for n in names)

# Every string field of a post hook payload keeps to this set; the renderer checks it again.
_VALUE_CHARS: Final = re.compile(r"[A-Za-z0-9._:@/=+#-]*")


class TemplateError(ValueError):
    """A template cannot be used; the message names the problem, never the template."""


class RenderFailure(Exception):
    """A render failed; ``cause`` is ``charset``, ``too_long`` or ``internal``."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class Compiled:
    """A checked template: literal strings and field names, in order."""

    hook: str
    parts: tuple[tuple[bool, str], ...]  # (is_field, text)


def _literal_ok(text: str) -> bool:
    return all(ch in "\t\n" or is_safe_char(ch) for ch in text)


def compile_template(hook: str, text: str) -> Compiled:
    """Check ``text`` for ``hook`` and split it into parts; raise :class:`TemplateError`."""
    if hook not in FIELDS:
        raise TemplateError(f"{hook!r} has no template (post hooks only)"[:80])
    if not isinstance(text, str):
        raise TemplateError("must be a string")
    if not text:
        raise TemplateError("must not be empty")
    if len(text) > MAX_TEMPLATE_CHARS:
        raise TemplateError(f"must be at most {MAX_TEMPLATE_CHARS} characters")
    allowed = FIELDS[hook]
    parts: list[tuple[bool, str]] = []
    tokens = 0
    pos = 0
    while True:
        start = text.find("{{", pos)
        literal = text[pos:] if start < 0 else text[pos:start]
        if not _literal_ok(literal):
            raise TemplateError(
                "holds a control, invisible or non-ASCII space character (a tab and a "
                "newline are allowed)"
            )
        if literal:
            parts.append((False, literal))
        if start < 0:
            break
        end = text.find("}}", start + 2)
        if end < 0:
            raise TemplateError("has an unterminated {{ token")
        name = text[start + 2 : end]
        if name not in allowed:
            if name in _NOT_ADDRESSABLE:
                raise TemplateError(
                    f"a token names {_NOT_ADDRESSABLE[name]}, which is not addressable"
                )
            if name in _ALL_NAMES:
                raise TemplateError(f"a token names a field of another hook (not {hook})")
            raise TemplateError("a token has an unknown field name")
        tokens += 1
        if tokens > MAX_TOKENS:
            raise TemplateError(f"has more than {MAX_TOKENS} tokens (at most {MAX_TOKENS})")
        parts.append((True, name))
        pos = end + 2
    return Compiled(hook, tuple(parts))


def _lookup(payload: Mapping[str, Any], name: str) -> Any:
    top, _, leaf = name.partition(".")
    value = payload[top]
    if not leaf:
        return value
    if value is None:
        return None
    return value[leaf]


def _value(raw: Any) -> str:
    if raw is None:
        return ""
    if raw is True:
        return "true"
    if raw is False:
        return "false"
    if type(raw) is int:
        return str(raw)
    if type(raw) is str:
        if _VALUE_CHARS.fullmatch(raw) is None:
            raise RenderFailure("charset")
        return raw
    raise RenderFailure("internal")


def render(compiled: Compiled, payload: Mapping[str, Any]) -> str:
    """The text of ``compiled`` for ``payload``; fails only with :class:`RenderFailure`."""
    out: list[str] = []
    try:
        for is_field, text in compiled.parts:
            out.append(_value(_lookup(payload, text)) if is_field else text)
        result = "".join(out)
    except RenderFailure:
        raise
    except Exception:  # a missing key, a wrong container type, an oversized integer
        raise RenderFailure("internal") from None
    if len(result) > MAX_TEXT_CHARS:
        raise RenderFailure("too_long")
    if not _literal_ok(result):
        raise RenderFailure("charset")
    return result


def _default(hook: str, text: str) -> Compiled:
    return compile_template(hook, text)


# Used only after a render failure. Compiled at import: a typo here fails every import.
DEFAULTS: Final[Mapping[str, Compiled]] = {
    "post-draft": _default(
        "post-draft",
        "review-watch: draft ready on {{pr}} (round {{n}}, tier {{tier}}, verdict {{verdict}})",
    ),
    "post-attention": _default(
        "post-attention", "review-watch: attention {{reason}} on {{object_type}} {{object_id}}"
    ),
    "post-post": _default(
        "post-post", "review-watch: review posted on {{pr}} (round {{n}}, {{actor}})"
    ),
}
