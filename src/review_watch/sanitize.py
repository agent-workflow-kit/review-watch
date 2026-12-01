"""The one sanitizer for untrusted text and the identifier grammars.

Untrusted text (host titles, bodies, model output, sibling free strings) is printed only through
:func:`sanitize_text`; nothing else in the tool sanitizes locally. Identifiers read from a sibling
tool or a hook are checked with :func:`validate_id` (or :func:`check_sibling_ids`); a mismatch
raises :class:`LowerContractMismatch` (``failed`` / ``lower_contract_mismatch``, exit 12).

External bytes are decoded with :func:`decode_utf8` (UTF-8, ``surrogateescape``), never through
the caller's locale; undecodable bytes become lone surrogates that the sanitizer then marks.
"""

from __future__ import annotations

import codecs
import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Final

from .authorkeys import ACCOUNT_KEY, MAX_ACCOUNT_KEY_CHARS

DEFAULT_LIMIT: Final = 256
ELLIPSIS: Final = "…"

# Categories that are never printed raw: controls (incl. ESC, C1, DEL), format characters (bidi
# marks, zero-width characters, BOM, tag characters), surrogates, private use, unassigned and
# the line and paragraph separators.
_MARKED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})

# Invisible or blank-looking characters outside those categories (combining and filler marks,
# variation selectors, the braille blank, the object replacement character). U+FE0E and U+FE0F
# (text and emoji presentation selectors) are deliberately absent: emoji print as they are.
# Other combining marks and symbols print as is. The Cn check follows the running interpreter's
# Unicode version: a newer Python marks fewer unassigned points, never more raw ones than before.
_MARKED_EXTRA: Final = frozenset(
    {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE0E))
    | set(range(0xE0100, 0xE01F0))
)


def is_safe_char(ch: str) -> bool:
    """True when ``ch`` may be printed as is: one visible character or a plain ASCII space."""
    if ch == " ":
        return True
    if ord(ch) in _MARKED_EXTRA:
        return False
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
    ``_MARKED_CATEGORIES``, ``_MARKED_EXTRA`` and non-ASCII spaces) become ``<U+XXXX>`` marks.
    ``limit`` caps the number of INPUT characters (cut before marking, so a mark is never split);
    the marks and the ellipsis are added after, so the output can be up to about nine times
    ``limit`` characters long (``<U+XXXXXX>`` per character, plus the ellipsis). ``None`` means
    no cap. ``multiline`` keeps ``\\n`` as is. ``limit`` must be ``None`` or a plain int >= 0.
    """
    if not isinstance(text, str):
        raise TypeError(f"sanitize_text needs str, got {type(text).__name__}")
    if limit is not None:
        if type(limit) is not int:
            raise TypeError(f"limit must be None or int, got {type(limit).__name__}")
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


def _escape_or_replace(exc: UnicodeError) -> tuple[str | bytes, int]:
    """Encode error handler: U+DC80-U+DCFF restore their byte, other lone surrogates give ``?``."""
    if not isinstance(exc, UnicodeEncodeError):
        raise exc
    out = bytearray()
    for ch in exc.object[exc.start : exc.end]:
        code = ord(ch)
        out.append(code - 0xDC00 if 0xDC80 <= code <= 0xDCFF else ord("?"))
    return bytes(out), exc.end


codecs.register_error("review_watch_escape", _escape_or_replace)


def encode_utf8(text: str) -> bytes:
    """Inverse of :func:`decode_utf8`: restores the original bytes.

    Never raises on content: a lone surrogate outside U+DC80-U+DCFF (for example from
    ``json.loads('"\\ud800"')``) is not an escaped byte and encodes as one ``?``.
    """
    if not isinstance(text, str):
        raise TypeError(f"encode_utf8 needs str, got {type(text).__name__}")
    return text.encode("utf-8", errors="review_watch_escape")


def byte_count(text: str) -> int:
    """UTF-8 length of ``text`` (shown beside each string in the accept plan view)."""
    return len(encode_utf8(text))


def dumps_ascii(
    value: object,
    *,
    indent: int | str | None = None,
    sort_keys: bool = False,
    separators: tuple[str, str] | None = None,
) -> str:
    """JSON with ASCII escapes only: every non-ASCII character and DEL appear as ``\\uXXXX``.

    ``ensure_ascii`` is not configurable.
    """
    out = json.dumps(
        value, ensure_ascii=True, indent=indent, sort_keys=sort_keys, separators=separators
    )
    return out.replace("\x7f", "\\u007f")


# --- identifier grammars -------------------------------------------------------------------
# Patterns copy schemas/defs.json (a test compares them); matched with fullmatch only, because
# ``$`` would accept a trailing newline.

_HOST_RE: Final = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
_HOST_PORT_RE: Final = _HOST_RE + r"(?::[0-9]{1,5})?"

GRAMMARS: Final[Mapping[str, re.Pattern[str]]] = {
    "host": re.compile(_HOST_PORT_RE),
    "item_id": re.compile(r"rw-[a-z2-7]{8}"),
    # defs.json allows any digits; is_valid_id also requires 1..999999999 with no leading zero.
    "round_id": re.compile(r"rw-[a-z2-7]{8}#[0-9]+"),
    "run_id": re.compile(r"rr-[a-z2-7]{8}"),
    "job_id": re.compile(r"jb-[a-z2-7]{8}"),
    # Callers must build decision_id/instance argv as --flag=value (post.py and humanact.py do).
    # Both grammars allow a leading dash (they copy defs.json and the siblings), so they are never
    # a separate argv token or a positional, and neither is ever a path component.
    "decision_id": re.compile(r"[A-Za-z0-9._:@/-]{1,128}"),
    # Intentionally stricter than forgectl's source grammar: alphanumeric first character, no
    # "..". A sibling id outside it is a lower_contract_mismatch.
    "pr_id": re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9:/_=.+-]{0,127}"),
    "instance": re.compile(r"[A-Za-z0-9:/_=.+-]{1,128}"),
    # Not in defs.json (the schema only caps it at 128): the host's review id. Intentionally
    # looser than a sibling's id pattern, so it accepts every id the pinned pr-comment and
    # forgectl schemas can emit; it cannot start with a dash (never option-like). A null review
    # id is handled by callers (is_valid_id(None) is False).
    "review_id": re.compile(r"[A-Za-z0-9._:@/=+#][A-Za-z0-9._:@/=+#-]{0,127}"),
    # Config value grammars (schemas/defs.json and config.json). The loader's matchers use these
    # objects, so there is one definition each. is_valid_id applies only the length cap below.
    "repo_id": re.compile(_HOST_PORT_RE + r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)+"),
    "login": re.compile(r"[A-Za-z0-9._@-]{1,256}"),
    "policy": re.compile(r"[a-z0-9][a-z0-9_-]{0,63}"),
    # <host>:<account id>; the authorkeys module owns it (config, hardrules, skiprules share it).
    "account_id": ACCOUNT_KEY,
    "queue": re.compile(r"[A-Za-z0-9._-]{1,64}"),
    "skill": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"),
    # me.name and the actor name of a hook or an author entry.
    "me_name": re.compile(r"[A-Za-z0-9._@-]{1,64}"),
}

# Hard cap on any identifier before a regex runs, so hostile input is never scanned at length.
_MAX_ID_LENGTH: Final = 300
# A repo id may be longer than any other identifier (schemas/defs.json repo_id maxLength).
MAX_REPO_ID_CHARS: Final = 512
MAX_HOST_CHARS: Final = 253
MAX_PORT: Final = 65535
_MAX_LENGTH: Final[Mapping[str, int]] = {
    "repo_id": MAX_REPO_ID_CHARS,
    "account_id": MAX_ACCOUNT_KEY_CHARS,
}
_ROUND_NUMBER_DIGITS: Final = 9


def check_host_limits(host: str) -> None:
    """Raise ValueError unless a host that matches the grammar has a name of at most 253
    characters and a port of 1 to 65535 (the grammar allows 1 to 5 digits). One check for the
    config loader and ``is_valid_id`` of a repo id."""
    name, _, port = host.partition(":")
    if len(name) > MAX_HOST_CHARS:
        raise ValueError(f"the host name must be at most {MAX_HOST_CHARS} characters")
    if port and not 1 <= int(port) <= MAX_PORT:
        raise ValueError(f"the port must be 1 to {MAX_PORT}")


def check_pr_limits(pr: str) -> None:
    """Raise ValueError unless a PR reference that matches the grammar has a repository part of
    at most 512 characters and a host within ``check_host_limits`` (the caps of a repo id)."""
    repo = pr.rsplit("#", 1)[0]
    if len(repo) > MAX_REPO_ID_CHARS:
        raise ValueError(f"the repository must be at most {MAX_REPO_ID_CHARS} characters")
    check_host_limits(repo.split("/", 1)[0])


def is_valid_id(kind: str, value: object) -> bool:
    """True when ``value`` is a str that fully matches the grammar named ``kind``."""
    grammar = GRAMMARS[kind]
    if not isinstance(value, str) or len(value) > _MAX_LENGTH.get(kind, _MAX_ID_LENGTH):
        return False
    if grammar.fullmatch(value) is None:
        return False
    if kind == "host":
        try:
            check_host_limits(value)
        except ValueError:
            return False
        return True
    if kind == "repo_id":
        try:
            check_host_limits(value.split("/", 1)[0])
        except ValueError:
            return False
        return True
    if kind == "round_id":
        number = value.rsplit("#", 1)[1]
        # Stricter than defs.json: rounds count from 1, no leading zeros, bounded digits.
        return number[0] != "0" and len(number) <= _ROUND_NUMBER_DIGITS
    return True


class LowerContractMismatch(Exception):
    """A sibling (or hook) returned a value that breaks its contract.

    Maps to the error envelope ``code: failed``, ``reason: lower_contract_mismatch`` with
    ``lower_tool``, exit 12. Nothing is stored raw: ``lower_tool``, ``field``, ``kind`` and
    ``shown`` are sanitized and capped, so the message is safe to print.
    """

    exit_code: Final = 12
    code: Final = "failed"
    reason: Final = "lower_contract_mismatch"

    def __init__(self, lower_tool: str, field: str, kind: str, value: object) -> None:
        self.lower_tool = sanitize_text(str(lower_tool), limit=64)
        self.field = sanitize_text(str(field), limit=64)
        self.kind = sanitize_text(str(kind), limit=64)
        if isinstance(value, str):
            self.shown = sanitize_text(value, limit=64)
        else:
            self.shown = f"<{type(value).__name__}>"
        super().__init__(
            f"{self.lower_tool} returned an invalid {self.kind} in {self.field}: {self.shown}"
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
