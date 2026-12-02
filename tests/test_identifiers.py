"""Accept and reject tables for every identifier grammar, plus the contract-mismatch path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from review_watch import sanitize as s
from review_watch.authorkeys import ACCOUNT_KEY

DEFS = json.loads((Path(__file__).parent.parent / "schemas" / "defs.json").read_text())["$defs"]

# The schema grammars of these let a leading dash through; callers must bind them as
# `--flag=value`, never as a separate argv word. Exception: queue is bound as two argv words
# (launch.py), because jobsctl's interface does not document `--queue=VALUE` and its own queue
# grammar ([a-z0-9][a-z0-9_-]{0,63}) refuses a leading dash anyway, so jobsctl exits 2.
DASH_LEADING_OK = {"instance", "decision_id", "login", "queue", "me_name"}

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
    "repo_id": ["github.com/o/r", "gitlab.example.org:8443/g/sub/p.git", "h/a-b_c.d", "a/..x"],
    "login": ["alice", "a.b_c@d-1", "-lead", "A" * 256],
    "policy": ["default", "a", "0a_b-c", "a" * 64],
    "account_id": ["github.com:1001", "gitlab.example.org:a/b_c=1+2", "a:" + "A" * 128],
    "queue": ["reviews", "a.b_c-1", "A" * 64],
    "skill": ["code-review", "a", "ns:skill.v2_x", "A" + "b" * 127],
    "me_name": ["alice", "a.b_c@d-1", "A" * 64],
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
    "repo_id": [
        "github.com",
        "github.com/",
        "GitHub.com/o/r",
        "github.com/o/..",
        "github.com/o/./r",
        "github.com//r",
        "github.com/o/r\n",
        "github.com/o r",
        "github.com/o/é",
        "/o/r",
    ],
    "login": ["", "a b", "a/b", "a:b", "a\n", "é", "A" * 257],
    "policy": ["", "A", "-a", "_a", "a b", "a.b", "a\n", "a" * 65],
    "account_id": ["a", "a:", ":1", "a:-1", "A.com:1", "a b:1", "a:1\n", "a:" + "A" * 129],
    "queue": ["", "a b", "a/b", "a:b", "a@b", "a\n", "A" * 65],
    "skill": ["", "-a", ".a", "a b", "a/b", "a@b", "a\n", "A" * 129],
    "me_name": ["", "a b", "a/b", "a:b", "a\n", "é", "A" * 65],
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


SCHEMA_NAMES = {
    "host": "host",
    "item_id": "item_id",
    "review_id": "review_id",
    "run_id": "run_id",
    "job_id": "job_id",
    "decision_id": "decision_id",
    "pr_id": "pr_id",
    "instance": "instance",
    "repo_id": "repo_id",
    "policy": "policy_name",
    "skill": "rr_skill",
}


@pytest.mark.parametrize(("kind", "name"), sorted(SCHEMA_NAMES.items()))
def test_patterns_match_defs_json(kind: str, name: str) -> None:
    pattern = DEFS[name]["pattern"]
    assert pattern.startswith("^")
    end = "(?![\\s\\S])" if pattern.endswith("(?![\\s\\S])") else "$"
    assert pattern.endswith(end)
    assert s.GRAMMARS[kind].pattern == pattern[1 : -len(end)]


def test_login_grammar_matches_defs_json() -> None:
    assert DEFS["login"]["pattern"] == "^[A-Za-z0-9._@-]+$"
    assert DEFS["login"]["maxLength"] == 256
    assert s.GRAMMARS["login"].pattern == "[A-Za-z0-9._@-]{1,256}"


def test_repo_id_cap_is_512_not_the_default() -> None:
    long_ok = "github.com/" + "a" * (s.MAX_REPO_ID_CHARS - len("github.com/"))
    assert s.is_valid_id("repo_id", long_ok)
    assert not s.is_valid_id("repo_id", long_ok + "a")
    assert not s.is_valid_id("pr_id", "a" * 301)


def test_account_id_is_the_author_key_grammar() -> None:
    assert s.GRAMMARS["account_id"] is ACCOUNT_KEY


def test_review_id_cap_matches_schema() -> None:
    assert DEFS["review_id"]["maxLength"] == 128


def test_round_id_matches_the_schema_number_rule() -> None:
    # the grammar is looser on the number; the number check makes the two agree
    assert DEFS["round_id"]["pattern"] == "^rw-[a-z2-7]{8}#[1-9][0-9]{0,8}$"
    assert s.GRAMMARS["round_id"].pattern == r"rw-[a-z2-7]{8}#[0-9]+"
    for value in ["rw-abcdefgh#0", "rw-abcdefgh#01", "rw-abcdefgh#1000000000"]:
        assert not s.is_valid_id("round_id", value)
    for value in ["rw-abcdefgh#1", "rw-abcdefgh#9", "rw-abcdefgh#999999999"]:
        assert s.is_valid_id("round_id", value)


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


def test_mismatch_attributes_hold_no_raw_text() -> None:
    with pytest.raises(s.LowerContractMismatch) as info:
        s.validate_id("run_id", "bad", lower_tool="t\x1b[2J\u202e", field="f\x1b\u202e" + "x" * 500)
    err = info.value
    for attr in (err.lower_tool, err.field, err.kind, err.shown):
        assert "\x1b" not in attr and "\u202e" not in attr
    assert err.lower_tool == "t<U+001B>[2J<U+202E>"
    assert len(err.field) < 600


def test_host_applies_the_schema_limits() -> None:
    assert s.is_valid_id("host", "a" * 253)
    assert s.is_valid_id("host", "a" * 253 + ":65535")
    assert not s.is_valid_id("host", "a" * 254)
    assert not s.is_valid_id("host", "a" * 253 + ":65536")
    assert not s.is_valid_id("host", "a.example:0")


def test_none_is_never_a_valid_id() -> None:
    for kind in s.GRAMMARS:
        assert not s.is_valid_id(kind, None)


def test_repo_id_applies_the_host_limits_the_loader_applies() -> None:
    assert not s.is_valid_id("repo_id", "github.com:99999/o/r")
    assert not s.is_valid_id("repo_id", "a" * 300 + "/o/r")
    assert s.is_valid_id("repo_id", "github.com:65535/o/r")


def test_account_id_cap_agrees_between_is_valid_id_and_the_loader() -> None:
    from review_watch import config as cfg

    key = "a" * 172 + ":" + "b" * 128
    assert len(key) == 301
    assert not s.is_valid_id("account_id", key)
    with pytest.raises(ValueError):
        cfg._account_id(key)
    ok = key[1:]
    assert s.is_valid_id("account_id", ok)
    assert cfg._account_id(ok) == ok


_CONFIG_SCHEMA = json.loads((Path(__file__).parent.parent / "schemas" / "config.json").read_text())


def _walk(node: object):  # type: ignore[no-untyped-def]
    yield node
    children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else []
    for child in children:
        yield from _walk(child)


def test_queue_grammar_matches_config_schema() -> None:
    node = next(
        v
        for v in _walk(_CONFIG_SCHEMA)
        if isinstance(v, dict) and v.get("default") == "reviews" and "pattern" in v
    )
    assert node["pattern"].startswith("^") and node["pattern"].endswith("(?![\\s\\S])")
    assert s.GRAMMARS["queue"].pattern == node["pattern"][1 : -len("(?![\\s\\S])")]


def test_me_name_grammar_matches_defs_json_actor_name() -> None:
    pattern = DEFS["actor"]["pattern"]
    prefix = "^(human|auto):"
    assert pattern.startswith(prefix) and pattern.endswith("$")
    assert s.GRAMMARS["me_name"].pattern == pattern[len(prefix) : -1]


def test_account_id_grammar_matches_config_schema() -> None:
    pattern = _CONFIG_SCHEMA["$defs"]["host_account_id"]["pattern"]
    suffix = r"(?![\s\S])"
    assert pattern.startswith("^") and pattern.endswith(suffix)
    assert s.GRAMMARS["account_id"].pattern == pattern[1 : -len(suffix)]
