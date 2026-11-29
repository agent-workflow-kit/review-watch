"""The one sanitizer for untrusted text and the identifier grammars.

Untrusted text (host titles, bodies, model output, sibling free strings) is printed only through
:func:`sanitize_text`; nothing else in the tool sanitizes locally. Identifiers read from a sibling
tool or a hook are checked with :func:`validate_id` (or :func:`check_sibling_ids`); a mismatch
raises :class:`LowerContractMismatch` (``failed`` / ``lower_contract_mismatch``, exit 12).

External bytes are decoded with :func:`decode_utf8` (UTF-8, ``surrogateescape``), never through
the caller's locale; undecodable bytes become lone surrogates that the sanitizer then marks.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Final

DEFAULT_LIMIT: Final = 256
ELLIPSIS: Final = "…"

# Categories that are never printed raw: controls (incl. ESC, C1, DEL), format characters (bidi
# marks, zero-width characters, BOM, tag characters), surrogates, private use, unassigned and
# the line and paragraph separators.
_MARKED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def is_safe_char(ch: str) -> bool:
    """True when ``ch`` may be printed as is: one visible character or a plain ASCII space."""
    if ch == " ":
        return True
    category = unicodedata.category(ch)
    if category in _MARKED_CATEGORIES:
        return False
    # Other space separators (no-break space, ideographic space, ...) look like a space.
    return category != "Zs"


def _mark(ch: str) -> str:
    return f"<U+{ord(ch):04X}>"


def sanitize_text(text: str, *, limit: int | None = DEFAULT_LIMIT, multiline: bool = False) -> str:
    """Return ``text`` as plain, visible text.

    Control and bidirectional characters (and every other character in
    ``_MARKED_CATEGORIES``, plus non-ASCII spaces) become ``<U+XXXX>`` marks. ``limit`` caps the
    input at that many characters (cut before marking, so a mark is never split) and appends an
    ellipsis when it cut; ``None`` means no cap. ``multiline`` keeps ``\\n`` as is.
    """
    if not isinstance(text, str):
        raise TypeError(f"sanitize_text needs str, got {type(text).__name__}")
    if limit is not None:
        if limit < 0:
            raise ValueError("limit must not be negative")
        cut = len(text) > limit
        text = text[:limit]
    else:
        cut = False
    parts = [ch if (is_safe_char(ch) or (multiline and ch == "\n")) else _mark(ch) for ch in text]
    if cut:
        parts.append(ELLIPSIS)
    return "".join(parts)


def decode_utf8(data: bytes) -> str:
    """Decode external bytes as UTF-8 with ``surrogateescape``, independent of the locale."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"decode_utf8 needs bytes, got {type(data).__name__}")
    return bytes(data).decode("utf-8", errors="surrogateescape")


def encode_utf8(text: str) -> bytes:
    """Inverse of :func:`decode_utf8`: restores the original bytes."""
    if not isinstance(text, str):
        raise TypeError(f"encode_utf8 needs str, got {type(text).__name__}")
    return text.encode("utf-8", errors="surrogateescape")


def byte_count(text: str) -> int:
    """UTF-8 length of ``text`` (shown beside each string in the accept plan view)."""
    return len(encode_utf8(text))


def dumps_ascii(value: object, **kwargs: object) -> str:
    """JSON with ASCII escapes only: every non-ASCII character and DEL appear as ``\\uXXXX``."""
    out = json.dumps(value, ensure_ascii=True, **kwargs)  # type: ignore[arg-type]
    return out.replace("\x7f", "\\u007f")


# --- identifier grammars -------------------------------------------------------------------
# Patterns copy schemas/defs.json (a test compares them); matched with fullmatch only, because
# ``$`` would accept a trailing newline.

_HOST_RE: Final = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
_HOST_PORT_RE: Final = _HOST_RE + r"(?::[0-9]{1,5})?"

GRAMMARS: Final[Mapping[str, re.Pattern[str]]] = {
    "host": re.compile(_HOST_PORT_RE),
    "item_id": re.compile(r"rw-[a-z2-7]{8}"),
    "round_id": re.compile(r"rw-[a-z2-7]{8}#[0-9]+"),
    "run_id": re.compile(r"rr-[a-z2-7]{8}"),
    "job_id": re.compile(r"jb-[a-z2-7]{8}"),
    "decision_id": re.compile(r"[A-Za-z0-9._:@/-]{1,128}"),
    "pr_id": re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9:/_=.+-]{0,127}"),
    "instance": re.compile(r"[A-Za-z0-9:/_=.+-]{1,128}"),
    # Not in defs.json (the schema only caps it at 128): the host's review id, restricted here
    # to a conservative printable ASCII set that cannot start with a dash (never option-like).
    "review_id": re.compile(r"[A-Za-z0-9._:@/=+#][A-Za-z0-9._:@/=+#-]{0,127}"),
}

# Hard cap on any identifier before a regex runs, so hostile input is never scanned at length.
_MAX_ID_LENGTH: Final = 300
_ROUND_NUMBER_DIGITS: Final = 9


def is_valid_id(kind: str, value: object) -> bool:
    """True when ``value`` is a str that fully matches the grammar named ``kind``."""
    grammar = GRAMMARS[kind]
    if not isinstance(value, str) or len(value) > _MAX_ID_LENGTH:
        return False
    if grammar.fullmatch(value) is None:
        return False
    if kind == "host":
        return len(value) <= 261  # 253-character name, ':' and a 5-digit port
    if kind == "round_id":
        number = value.rsplit("#", 1)[1]
        # Stricter than defs.json: rounds count from 1, no leading zeros, bounded digits.
        return number[0] != "0" and len(number) <= _ROUND_NUMBER_DIGITS
    return True


class LowerContractMismatch(Exception):
    """A sibling (or hook) returned a value that breaks its contract.

    Maps to the error envelope ``code: failed``, ``reason: lower_contract_mismatch`` with
    ``lower_tool``, exit 12. The offending value is never stored raw: ``shown`` is sanitized
    and capped, so the message is safe to print.
    """

    exit_code: Final = 12
    code: Final = "failed"
    reason: Final = "lower_contract_mismatch"

    def __init__(self, lower_tool: str, field: str, kind: str, value: object) -> None:
        self.lower_tool = lower_tool
        self.field = field
        self.kind = kind
        if isinstance(value, str):
            self.shown = sanitize_text(value, limit=64)
        else:
            self.shown = f"<{type(value).__name__}>"
        super().__init__(
            f"{sanitize_text(lower_tool, limit=64)} returned an invalid {kind} "
            f"in {sanitize_text(field, limit=64)}: {self.shown}"
        )


def validate_id(kind: str, value: object, *, lower_tool: str, field: str | None = None) -> str:
    """Return ``value`` when it matches grammar ``kind``, else raise LowerContractMismatch."""
    if not is_valid_id(kind, value):
        raise LowerContractMismatch(lower_tool, field or kind, kind, value)
    assert isinstance(value, str)
    return value


def check_sibling_ids(lower_tool: str, fields: Mapping[str, tuple[str, object]]) -> None:
    """Validate ``{field: (kind, value)}`` read from one sibling; first mismatch raises."""
    for field, (kind, value) in fields.items():
        validate_id(kind, value, lower_tool=lower_tool, field=field)


# --- identifiers typed by a human ----------------------------------------------------------

_MIN_PREFIX: Final = 4
_ITEM_PREFIX_RE: Final = re.compile(r"(?:rw-)?([a-z2-7]{1,8})")


class ItemRefError(ValueError):
    """A typed item or round reference is malformed (a usage error, exit 2)."""


def parse_item_ref(text: str) -> str:
    """Normalize a typed item id or prefix to ``rw-<chars>`` (4 to 8 chars after ``rw-``).

    Matching a prefix against stored items (unique, ambiguous, unknown) belongs to the store.
    """
    if len(text) > _MAX_ID_LENGTH:
        raise ItemRefError("item id too long")
    match = _ITEM_PREFIX_RE.fullmatch(text)
    if match is None:
        raise ItemRefError("not an item id")
    chars = match.group(1)
    if len(chars) < _MIN_PREFIX:
        raise ItemRefError(f"item id prefix needs at least {_MIN_PREFIX} characters")
    return f"rw-{chars}"


def parse_round_ref(text: str) -> tuple[str, int | None]:
    """Split a typed ``<item id or prefix>`` or ``<item id or prefix>#<n>`` reference."""
    if len(text) > _MAX_ID_LENGTH:
        raise ItemRefError("reference too long")
    head, sep, number = text.partition("#")
    item = parse_item_ref(head)
    if not sep:
        return item, None
    if re.fullmatch(r"[1-9][0-9]{0,8}", number) is None:
        raise ItemRefError("round number must be a positive integer")
    return item, int(number)
