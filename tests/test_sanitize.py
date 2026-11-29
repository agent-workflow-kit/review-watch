"""Table and property tests for the one output sanitizer."""

from __future__ import annotations

import json
import random

import pytest

from review_watch import sanitize as s

# (input, expected) with the default 256 cap and no multiline.
MARKED = [
    ("", ""),
    ("plain text", "plain text"),
    ("tab\there", "tab<U+0009>here"),
    ("line1\nline2", "line1<U+000A>line2"),
    ("cr\rlf", "cr<U+000D>lf"),
    ("nul\x00byte", "nul<U+0000>byte"),
    ("bell\x07", "bell<U+0007>"),
    ("del\x7f", "del<U+007F>"),
    ("c1\x85next", "c1<U+0085>next"),
    ("c1\x9bcsi", "c1<U+009B>csi"),
    ("\x1b[31mred\x1b[0m", "<U+001B>[31mred<U+001B>[0m"),
    ("\x1b]0;title\x07", "<U+001B>]0;title<U+0007>"),
    ("\x1b]8;;http://x\x1b\\link", "<U+001B>]8;;http://x<U+001B>\\link"),
    # bidirectional controls
    ("a‮b", "a<U+202E>b"),
    ("a‪b‬", "a<U+202A>b<U+202C>"),
    ("⁦x⁩", "<U+2066>x<U+2069>"),
    ("‎x‏", "<U+200E>x<U+200F>"),
    ("؜x", "<U+061C>x"),
    # zero width, joiners, BOM, word joiner, tag characters
    ("a​b", "a<U+200B>b"),
    ("a‍b", "a<U+200D>b"),
    ("﻿bom", "<U+FEFF>bom"),
    ("a⁠b", "a<U+2060>b"),
    ("a\U000e0041b", "a<U+E0041>b"),
    # separators and exotic spaces
    ("a b", "a<U+2028>b"),
    ("a b", "a<U+2029>b"),
    ("a b", "a<U+00A0>b"),
    ("a　b", "a<U+3000>b"),
    # lone surrogates (undecodable bytes via surrogateescape) and private use
    ("a\udc80b", "a<U+DC80>b"),
    ("ab", "a<U+E000>b"),
    ("a\U0010ffffb", "a<U+10FFFF>b"),
    # noncharacter and unassigned
    ("a￾b", "a<U+FFFE>b"),
    ("a͸b", "a<U+0378>b"),
    # ordinary non-ASCII stays
    ("café 日本語 \U0001f600", "café 日本語 \U0001f600"),
    # space stays; markup is only text
    ("[bold]x[/bold] <b>", "[bold]x[/bold] <b>"),
]


@pytest.mark.parametrize(("raw", "expected"), MARKED)
def test_marks_table(raw: str, expected: str) -> None:
    assert s.sanitize_text(raw) == expected


def test_multiline_keeps_only_newline() -> None:
    assert s.sanitize_text("a\nb\r\nc\td", multiline=True) == "a\nb<U+000D>\nc<U+0009>d"


def test_multiline_does_not_let_a_newline_hide_other_controls() -> None:
    assert s.sanitize_text("a\n\x1b[2Jb", multiline=True) == "a\n<U+001B>[2Jb"


@pytest.mark.parametrize(
    ("limit", "raw", "expected"),
    [
        (256, "a" * 256, "a" * 256),
        (256, "a" * 257, "a" * 256 + s.ELLIPSIS),
        (256, "a" * 10_000, "a" * 256 + s.ELLIPSIS),
        (3, "abcd", "abc" + s.ELLIPSIS),
        (3, "abc", "abc"),
        (0, "abc", s.ELLIPSIS),
        (0, "", ""),
    ],
)
def test_length_cap_table(limit: int, raw: str, expected: str) -> None:
    assert s.sanitize_text(raw, limit=limit) == expected


def test_cap_counts_characters_not_bytes() -> None:
    assert s.sanitize_text("日" * 300) == "日" * 256 + s.ELLIPSIS


def test_cap_applies_before_marking_so_marks_are_never_cut() -> None:
    out = s.sanitize_text("\x00" * 300)
    assert out == "<U+0000>" * 256 + s.ELLIPSIS


def test_no_cap_with_none() -> None:
    raw = "a" * 5000 + "\x00"
    assert s.sanitize_text(raw, limit=None) == "a" * 5000 + "<U+0000>"


def test_default_limit_is_256() -> None:
    assert s.DEFAULT_LIMIT == 256


def test_negative_limit_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        s.sanitize_text("x", limit=-1)


@pytest.mark.parametrize("bad", [None, 1, b"bytes", ["x"]])
def test_non_str_is_a_type_error(bad: object) -> None:
    with pytest.raises(TypeError):
        s.sanitize_text(bad)  # type: ignore[arg-type]


def test_huge_input_is_cheap() -> None:
    out = s.sanitize_text("‮" * 5_000_000)
    assert out == "<U+202E>" * 256 + s.ELLIPSIS


def test_idempotent_on_output_without_marks() -> None:
    once = s.sanitize_text("a\x00b‮c")
    assert s.sanitize_text(once, limit=None) == once


def test_output_has_no_raw_control_characters_property() -> None:
    rng = random.Random(1234)
    pools = [
        range(0x0000, 0x0100),
        range(0x2000, 0x2070),
        range(0x0600, 0x0610),
        range(0xD800, 0xE000),
        range(0xE000, 0xE010),
        range(0xFFF0, 0x10000),
        range(0xE0000, 0xE0080),
        range(0x4E00, 0x4E10),
    ]
    for _ in range(500):
        chars = [chr(rng.choice(rng.choice(pools))) for _ in range(rng.randint(0, 40))]
        multiline = rng.random() < 0.5
        out = s.sanitize_text("".join(chars), limit=None, multiline=multiline)
        for ch in out:
            assert ch == " " or ch.isprintable() or (multiline and ch == "\n"), hex(ord(ch))


# Fixed points, independent of the module's own category set.
FIXED_MARKED = [
    0x0000, 0x001F, 0x007F, 0x0080, 0x009F,  # Cc
    0x00AD, 0x200B, 0x200E, 0x202E, 0x2066, 0xFEFF, 0xE0041,  # Cf
    0x2028, 0x2029,  # Zl, Zp
    0xD800, 0xDC80, 0xE000, 0xFFFE, 0x0378,  # Cs, Co, Cn
    0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180E, 0x180F,
    0x2800, 0x3164, 0xFE00, 0xFE01, 0xFE0D, 0xFFA0, 0xFFFC, 0xE0100, 0xE01EF,
]  # fmt: skip


@pytest.mark.parametrize("code", FIXED_MARKED)
def test_fixed_points_are_marked(code: int) -> None:
    assert s.sanitize_text(f"a{chr(code)}b") == f"a<U+{code:04X}>b"
    assert not s.is_safe_char(chr(code))


@pytest.mark.parametrize("raw", ["a\ufe0fb", "\u2764\ufe0f", "\u2764\ufe0e", "\U0001f44d\U0001f3fd",
                                 "e\u0301", "\u00e9", "\U0001f468\u200d"[:1]])  # fmt: skip
def test_emoji_selectors_and_ordinary_marks_print_raw(raw: str) -> None:
    assert s.sanitize_text(raw) == raw


def test_cap_counts_input_characters_so_output_may_be_longer() -> None:
    assert len(s.sanitize_text("\x00" * 300)) == 256 * len("<U+0000>") + len(s.ELLIPSIS)


@pytest.mark.parametrize("bad", [True, False, 2.5, "3", b"3"])
def test_limit_must_be_none_or_a_plain_int(bad: object) -> None:
    with pytest.raises(TypeError):
        s.sanitize_text("x", limit=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("text", ["\ud800x", "x\udfffy", "\ud800", "a\udc7fb"])
def test_lone_surrogates_outside_the_escape_range_never_raise(text: str) -> None:
    out = s.encode_utf8(text)
    assert isinstance(out, bytes)
    assert b"?" in out
    assert s.byte_count(text) == len(out)


def test_surrogate_escapes_still_round_trip() -> None:
    assert s.encode_utf8("\ud800x") == b"?x"
    assert s.encode_utf8("\udc80\udcff") == b"\x80\xff"


def test_dumps_ascii_options_are_explicit_and_ensure_ascii_is_not_one() -> None:
    assert s.dumps_ascii({"b": 1, "a": [1]}, sort_keys=True, separators=(",", ":")) == (
        '{"a":[1],"b":1}'
    )
    assert s.dumps_ascii({"a": 1}, indent=2) == '{\n  "a": 1\n}'
    with pytest.raises(TypeError):
        s.dumps_ascii({"a": "é"}, ensure_ascii=False)  # type: ignore[call-arg]


def test_is_safe_char_rules() -> None:
    assert s.is_safe_char("a")
    assert s.is_safe_char(" ")
    assert s.is_safe_char("é")
    assert not s.is_safe_char("\n")
    assert not s.is_safe_char("‮")
    assert not s.is_safe_char(" ")


def test_decode_utf8_is_explicit_and_lossless() -> None:
    raw = b"ok \xff\xfe \xe2\x82\xac"
    text = s.decode_utf8(raw)
    assert text == "ok \udcff\udcfe €"
    assert s.encode_utf8(text) == raw
    assert s.sanitize_text(text) == "ok <U+DCFF><U+DCFE> €"


def test_decode_ignores_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("LC_ALL", "LANG", "LC_CTYPE"):
        monkeypatch.setenv(var, "C")
    assert s.decode_utf8("€".encode()) == "€"


def test_decode_rejects_str() -> None:
    with pytest.raises(TypeError):
        s.decode_utf8("x")  # type: ignore[arg-type]


def test_encode_rejects_non_str() -> None:
    with pytest.raises(TypeError):
        s.encode_utf8(b"x")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "count"),
    [("", 0), ("abc", 3), ("€", 3), ("\U0001f600", 4), ("a\udc80", 2)],
)
def test_byte_count_is_utf8_length(text: str, count: int) -> None:
    assert s.byte_count(text) == count


def test_dumps_ascii_escapes_everything_outside_printable_ascii() -> None:
    value = {"k": "a‮b\x85c\x7fdé\U0001f600\x00"}
    out = s.dumps_ascii(value)
    assert out.isascii()
    assert "\x7f" not in out
    assert json.loads(out) == value
    assert "\\u202e" in out
    assert "\\u0085" in out
    assert "\\u007f" in out


def test_dumps_ascii_handles_lone_surrogates() -> None:
    out = s.dumps_ascii({"k": "\udc80"})
    assert out.isascii()
    assert "\\udc80" in out


def test_dumps_ascii_is_valid_json_for_nested_values() -> None:
    value = {"a": [1, None, True, "x "], "b‮": {"c": 1.5}}
    assert json.loads(s.dumps_ascii(value)) == value
