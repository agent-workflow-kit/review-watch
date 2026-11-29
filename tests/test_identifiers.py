"""Accept and reject tables for every identifier grammar, plus the contract-mismatch path."""

from __future__ import annotations

import json
import random
import string
from pathlib import Path

import pytest

from review_watch import sanitize as s

DEFS = json.loads((Path(__file__).parent.parent / "schemas" / "defs.json").read_text())["$defs"]

# The schema grammars of these let a leading dash through; callers must bind them as
# `--flag=value`, never as a separate argv word.
DASH_LEADING_OK = {"instance", "decision_id"}

HOSTILE = [
    "",
    " ",
    "\n",
    "\x00",
    "-rf",
    "--help",
    "../etc/passwd",
    "a/../b",
    "x\n",
    "\nx",
    "x\x00",
    "x\x1b[31m",
    "x‮y",
    "x​y",
    "а",  # Cyrillic a
    "ｒｗ-abcdefgh",  # fullwidth
    "x" * 100_000,
    "\udc80",
    "'; DROP TABLE items;--",
    "$(id)",
    "`id`",
]

ACCEPT = {
    "host": ["github.com", "gitlab.example.org", "a", "a-b.c", "h:8080", "x.y:1", "1.2.3.4"],
    "item_id": ["rw-abcdefgh", "rw-a2b3c4d5", "rw-22222222", "rw-zzzzzzzz"],
    "round_id": ["rw-abcdefgh#1", "rw-abcdefgh#10", "rw-abcdefgh#123456789"],
    "run_id": ["rr-abcdefgh", "rr-22222222"],
    "job_id": ["jb-abcdefgh", "jb-77777777"],
    "decision_id": ["a", "01J.abc:def@x/y_z-1", "A" * 128],
    "pr_id": ["a", "123", "gh:org/repo=1+x_y.z-w", "A" + "b" * 127, "node.id.1"],
    "instance": ["a", "x:y/z=1+2_3.4-5", "-lead", "9" * 128],
    "review_id": ["1", "r-12:3@x/y=z+#1._", "a" * 128],
}

REJECT = {
    "host": [
        "GitHub.com",
        "-a.com",
        "a-.com",
        "a..b",
        ".a",
        "a.",
        "a b",
        "a/b",
        "a:",
        "a:123456",
        "a:x",
        "a_b",
        "github.com\n",
        "ｇithub.com",
        "a" * 262,
        "a@b",
        "user@host",
    ],
    "item_id": [
        "abcdefgh",
        "rw-abcdefg",
        "rw-abcdefghi",
        "rw-ABCDEFGH",
        "rw-abcdef18",
        "rw-abcdef0h",
        "rw-abcdefgh\n",
        "rw-abcdefgh#1",
        "RW-abcdefgh",
        "rr-abcdefgh",
    ],
    "round_id": [
        "rw-abcdefgh",
        "rw-abcdefgh#",
        "rw-abcdefgh#0",
        "rw-abcdefgh#01",
        "rw-abcdefgh#-1",
        "rw-abcdefgh#1.5",
        "rw-abcdefgh#1234567890",
        "rw-abcdefgh#1\n",
        "rw-abcdefg#1",
        "rw-abcdefgh#١",  # Arabic-Indic digit
        "rw-abcdefgh#1#2",
    ],
    "run_id": ["rr-abcdefg", "rw-abcdefgh", "rr-ABCDEFGH", "rr-abcdefg1", "rr-abcdefgh\n"],
    "job_id": ["jb-abcdefg", "jb-abcdefgh9", "rr-abcdefgh", "jb-ABCDEFGH", "jb-abcdefgh\n"],
    "decision_id": ["A" * 129, "a b", "a#b", "a;b", "a,b", "a\n", "é", "a*b", "a\\b", "a?b"],
    "pr_id": [
        "-a",
        ".a",
        "a..b",
        "..",
        "a" * 129,
        "a b",
        "a\n",
        "a#b",
        "a?b",
        "a;b",
        "/a",
        ":a",
    ],
    "instance": ["a" * 129, "a b", "a\n", "a#b", "a,b", "é", "a*b"],
    "review_id": [
        "-a",
        "--help",
        "a" * 129,
        "a b",
        "a\n",
        "a;b",
        "é",
        "a`b",
        "a$b",
        "a'b",
        'a"b',
        "a(b",
    ],
}


@pytest.mark.parametrize("kind", sorted(s.GRAMMARS))
def test_every_grammar_has_tables(kind: str) -> None:
    assert ACCEPT[kind]
    assert REJECT[kind]


@pytest.mark.parametrize(("kind", "value"), [(k, v) for k, vs in ACCEPT.items() for v in vs])
def test_accepts(kind: str, value: str) -> None:
    assert s.is_valid_id(kind, value)
    assert s.validate_id(kind, value, lower_tool="t") == value


@pytest.mark.parametrize(("kind", "value"), [(k, v) for k, vs in REJECT.items() for v in vs])
def test_rejects(kind: str, value: str) -> None:
    assert not s.is_valid_id(kind, value)
    with pytest.raises(s.LowerContractMismatch):
        s.validate_id(kind, value, lower_tool="t")


@pytest.mark.parametrize("kind", sorted(s.GRAMMARS))
@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_values_never_pass_unless_in_the_grammar(kind: str, value: str) -> None:
    ok = s.is_valid_id(kind, value)
    if ok:
        # A value that passes must be plain ASCII, one line, with no leading dash for hosts
        # and ids that start with a letter or digit.
        assert value.isascii()
        assert value.isprintable()
        assert " " not in value
        assert not value.startswith("-") or kind in DASH_LEADING_OK
        assert ".." not in value or kind in {"instance", "decision_id", "review_id", "host"}


@pytest.mark.parametrize("kind", sorted(s.GRAMMARS))
@pytest.mark.parametrize("bad", [None, 1, 1.5, True, b"rw-abcdefgh", ["x"], {"a": 1}])
def test_non_strings_are_mismatches(kind: str, bad: object) -> None:
    assert not s.is_valid_id(kind, bad)
    with pytest.raises(s.LowerContractMismatch) as info:
        s.validate_id(kind, bad, lower_tool="t")
    assert type(bad).__name__ in str(info.value)


@pytest.mark.parametrize("kind", sorted(s.GRAMMARS))
def test_random_strings_agree_with_a_reference_regex(kind: str) -> None:
    rng = random.Random(7)
    alphabet = string.ascii_letters + string.digits + "-_.:/@=+# \n\x00é" + "‮"
    ref = s.GRAMMARS[kind]
    for _ in range(3000):
        value = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 20)))
        if kind in ACCEPT and rng.random() < 0.3:
            value = rng.choice(ACCEPT[kind]) + rng.choice(["", "\n", "x", "#1"])
        expected = ref.fullmatch(value) is not None
        if expected and kind == "round_id":
            expected = value.rsplit("#", 1)[1][0] != "0"
        assert s.is_valid_id(kind, value) == expected


SCHEMA_NAMES = {
    "host": "host",
    "item_id": "item_id",
    "round_id": "round_id",
    "run_id": "run_id",
    "job_id": "job_id",
    "decision_id": "decision_id",
    "pr_id": "pr_id",
    "instance": "instance",
}


@pytest.mark.parametrize(("kind", "name"), sorted(SCHEMA_NAMES.items()))
def test_patterns_match_defs_json(kind: str, name: str) -> None:
    pattern = DEFS[name]["pattern"]
    assert pattern.startswith("^") and pattern.endswith("$")
    assert s.GRAMMARS[kind].pattern == pattern[1:-1]


def test_review_id_cap_matches_schema() -> None:
    assert DEFS["post_result"]["properties"]["review_id"]["maxLength"] == 128


def test_round_id_is_stricter_than_the_schema_only_on_the_number() -> None:
    assert DEFS["round_id"]["pattern"] == "^rw-[a-z2-7]{8}#[0-9]+$"
    assert not s.is_valid_id("round_id", "rw-abcdefgh#0")
    assert s.is_valid_id("round_id", "rw-abcdefgh#9")


def test_huge_input_is_rejected_without_scanning() -> None:
    assert not s.is_valid_id("pr_id", "a" * 10_000_000)


def test_unknown_kind_is_a_key_error() -> None:
    with pytest.raises(KeyError):
        s.is_valid_id("nope", "x")


# --- contract mismatch -----------------------------------------------------------------------


def test_mismatch_carries_the_envelope_fields() -> None:
    with pytest.raises(s.LowerContractMismatch) as info:
        s.validate_id("run_id", "rr-BAD", lower_tool="review-run", field="run.id")
    err = info.value
    assert (err.exit_code, err.code, err.reason) == (12, "failed", "lower_contract_mismatch")
    assert err.lower_tool == "review-run"
    assert err.field == "run.id"
    assert err.kind == "run_id"


def test_mismatch_message_never_carries_raw_control_characters() -> None:
    hostile = "\x1b]0;pwn\x07‮" + "x" * 500
    with pytest.raises(s.LowerContractMismatch) as info:
        s.validate_id("run_id", hostile, lower_tool="t\x1b", field="f\n")
    text = str(info.value)
    assert "\x1b" not in text and "\x07" not in text and "‮" not in text and "\n" not in text
    assert len(text) < 400
    assert "<U+001B>" in text


def test_check_sibling_ids_reports_the_first_bad_field() -> None:
    s.check_sibling_ids("forgectl", {"pr_id": ("pr_id", "gh:1"), "instance": ("instance", "i1")})
    with pytest.raises(s.LowerContractMismatch) as info:
        s.check_sibling_ids(
            "forgectl", {"pr_id": ("pr_id", "gh:1"), "instance": ("instance", "bad value")}
        )
    assert info.value.field == "instance"
    assert info.value.lower_tool == "forgectl"


def test_fake_sibling_output_with_a_bad_id_is_a_contract_mismatch() -> None:
    stdout = b'{"run": {"id": "rr-abcdefg", "job": "jb-abcdefgh"}, "x": "\xff"}'
    doc = json.loads(s.decode_utf8(stdout))
    with pytest.raises(s.LowerContractMismatch) as info:
        s.validate_id("run_id", doc["run"]["id"], lower_tool="review-run", field="run.id")
    assert info.value.reason == "lower_contract_mismatch"
    assert info.value.exit_code == 12
    s.validate_id("job_id", doc["run"]["job"], lower_tool="jobsctl", field="run.job")


# --- typed references ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("rw-abcdefgh", "rw-abcdefgh"),
        ("abcdefgh", "rw-abcdefgh"),
        ("abcd", "rw-abcd"),
        ("rw-abcd", "rw-abcd"),
        ("rw-a2c7", "rw-a2c7"),
    ],
)
def test_item_ref_accepts(text: str, expected: str) -> None:
    assert s.parse_item_ref(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "rw-", "abc", "rw-abc", "abcdefghi", "ABCD", "rw-ab1d", "-abcd", "--help", "abcd\n",
     "rw-abcd#1", "../x", "ab cd", "abcd" * 1000, "\x00abcd"],
)  # fmt: skip
def test_item_ref_rejects(text: str) -> None:
    with pytest.raises(s.ItemRefError):
        s.parse_item_ref(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("rw-abcdefgh", ("rw-abcdefgh", None)),
        ("abcd#3", ("rw-abcd", 3)),
        ("rw-abcdefgh#123456789", ("rw-abcdefgh", 123456789)),
    ],
)
def test_round_ref_accepts(text: str, expected: tuple[str, int | None]) -> None:
    assert s.parse_round_ref(text) == expected


@pytest.mark.parametrize(
    "text",
    ["abcd#", "abcd#0", "abcd#01", "abcd#-1", "abcd#1#2", "abc#1", "abcd#1234567890",
     "abcd#١", "#1", "abcd# 1", "abcd#1\n", "a" * 400 + "#1"],
)  # fmt: skip
def test_round_ref_rejects(text: str) -> None:
    with pytest.raises(s.ItemRefError):
        s.parse_round_ref(text)
