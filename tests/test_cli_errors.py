"""Error codes, exit codes and the error envelope (review_watch.errors)."""

from __future__ import annotations

import pytest

from review_watch import errors, gateway, store
from review_watch.config import ConfigError
from review_watch.errors import CliError, to_cli_error
from review_watch.gateway import Outcome, Result
from review_watch.sanitize import LowerContractMismatch
from tests.schema_helpers import assert_valid, load_schema

EXIT_TABLE = {
    "usage": 2,
    "config_invalid": 2,
    "not_found": 10,
    "ambiguous": 21,
    "vetoed": 11,
    "escalated": 13,
    "confirmation_required": 13,
    "refused": 20,
    "failed": 12,
    "tool_missing": 12,
    "tool_too_old": 12,
    "state_unsafe": 12,
    "internal": 1,
}


def test_exit_table_is_the_interface_table() -> None:
    assert errors.EXIT_BY_CODE == EXIT_TABLE


def test_every_schema_error_code_has_an_exit_code() -> None:
    schema_codes = set(load_schema("defs")["$defs"]["error_code"]["enum"])
    assert set(errors.EXIT_BY_CODE) == schema_codes


def test_known_reasons_are_the_schema_reasons() -> None:
    schema_reasons = set(load_schema("defs")["$defs"]["error_reason"]["enum"])
    assert errors.REASONS == frozenset(schema_reasons)


@pytest.mark.parametrize(("code", "exit_code"), sorted(EXIT_TABLE.items()))
def test_each_code_maps_to_its_exit(code: str, exit_code: int) -> None:
    reason = "not_drafted" if code == "refused" else None
    err = CliError(code, "msg", reason=reason)
    assert err.exit_code == exit_code
    assert_valid(err.envelope(), "cli/error")


def test_unknown_code_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="code"):
        CliError("nope", "msg")


def test_refused_needs_a_known_refusal_reason() -> None:
    with pytest.raises(ValueError, match="reason"):
        CliError("refused", "msg")
    with pytest.raises(ValueError, match="reason"):
        CliError("refused", "msg", reason="usage")  # exit 2 reason, not a refusal


def test_reason_must_be_a_known_reason() -> None:
    with pytest.raises(ValueError, match="reason"):
        CliError("failed", "msg", reason="made_up")


def test_envelope_carries_only_what_is_set() -> None:
    env = CliError("not_found", "no such item").envelope()
    assert env == {"error": {"code": "not_found", "message": "no such item"}}


def test_envelope_full_shape_validates() -> None:
    err = CliError(
        "failed",
        "pr-comment failed",
        reason="lower_failed",
        details={"tool": "pr-comment", "state": "posting"},
        retry_after=3.5,
        lower_tool="pr-comment",
        lower_code="post_failed",
        lower_reason="outcome_unknown",
        escalated_by="pr-comment",
        hook="pre-post",
        landed=False,
        retry="same_command",
        decision_ids=["d-1", "d.2"],
    )
    assert_valid(err.envelope(), "cli/error")
    body = err.envelope()["error"]
    assert body["lower_tool"] == "pr-comment"
    assert body["landed"] is False
    assert body["decision_ids"] == ["d-1", "d.2"]


def test_sibling_fields_that_break_their_grammar_are_dropped_not_echoed() -> None:
    err = CliError(
        "failed",
        "x",
        reason="lower_failed",
        lower_tool="rm -rf /",
        lower_code="Bad Code\x1b[31m",
        lower_reason="\x00",
        escalated_by="mallory",
        hook="h" * 500,
        retry="sometimes",
        decision_ids=["ok", "bad id\n", 5],  # type: ignore[list-item]
        retry_after=-1,
    )
    body = err.envelope()["error"]
    assert_valid(err.envelope(), "cli/error")
    for key in ("lower_tool", "lower_code", "lower_reason", "escalated_by", "retry", "retry_after"):
        assert key not in body
    assert body["hook"].endswith("…") and len(body["hook"]) <= 128
    assert body["decision_ids"] == ["ok"]


@pytest.mark.parametrize(
    "text",
    [
        "plain",
        "esc \x1b[31mred\x1b[0m",
        "bidi ‮ evil",
        "line1\nline2\r\n",
        "nul \x00 byte",
        "\udcff lone surrogate",
        "x" * 100_000,
        "\x1b" * 5_000,
        "‮" * 5_000,
    ],
)
def test_message_is_one_safe_line_within_the_schema_cap(text: str) -> None:
    err = CliError("usage", text)
    message = err.envelope()["error"]["message"]
    assert len(message) <= 512
    assert all(ch.isprintable() for ch in message), repr(message)
    assert_valid(err.envelope(), "cli/error")


def test_details_are_sanitized_and_bounded() -> None:
    err = CliError(
        "config_invalid",
        "bad",
        details={
            "path": "/tmp/\x1b[2Jevil" + "p" * 9000,
            "key": "k" * 1000,
            "problems": [{"key": "a\x00b", "message": "m‮"}] * 500,
            "nested": {"deep": {"deeper": {"deepest": {"x": 1}}}},
        },
    )
    details = err.envelope()["error"]["details"]
    assert_valid(err.envelope(), "cli/error")
    assert "\x1b" not in details["path"] and len(details["path"]) <= 4096
    assert len(details["key"]) <= 256
    assert len(details["problems"]) <= 50
    assert "\x00" not in str(details["problems"][0])


def test_details_drop_keys_that_are_not_strings() -> None:
    err = CliError("usage", "x", details={"ok": 1, 5: "no"})  # type: ignore[dict-item]
    assert err.envelope()["error"]["details"] == {"ok": 1}


# --- mapping exceptions ----------------------------------------------------------------


def test_config_error_maps_to_config_invalid_with_problems() -> None:
    exc = ConfigError.one("poll.deadline", "must be between 5m and 2h", "/etc/rw/config.yaml")
    err = to_cli_error(exc)
    assert err.exit_code == 2
    body = err.envelope()["error"]
    assert body["code"] == "config_invalid"
    assert body["details"]["key"] == "poll.deadline"
    assert body["details"]["problems"][0]["key"] == "poll.deadline"
    assert_valid(err.envelope(), "cli/error")


def test_config_error_for_a_file_carries_the_path() -> None:
    err = to_cli_error(ConfigError.file("/nope/\x1b[1mconfig.yaml", "does not exist"))
    body = err.envelope()["error"]
    assert "\x1b" not in body["details"]["path"]
    assert "key" not in body["details"]
    assert_valid(err.envelope(), "cli/error")


def test_lower_contract_mismatch_maps_to_exit_12() -> None:
    exc = LowerContractMismatch("forgectl", "pr_id", "pr_id", "bad\x1b[31m value")
    err = to_cli_error(exc)
    assert err.exit_code == 12
    body = err.envelope()["error"]
    assert (body["code"], body["reason"], body["lower_tool"]) == (
        "failed",
        "lower_contract_mismatch",
        "forgectl",
    )
    assert "\x1b" not in body["message"]
    assert_valid(err.envelope(), "cli/error")


def test_lower_contract_mismatch_from_an_unlisted_tool_keeps_the_envelope_valid() -> None:
    err = to_cli_error(LowerContractMismatch("hook", "decision_id", "decision_id", "x y"))
    assert "lower_tool" not in err.envelope()["error"]
    assert_valid(err.envelope(), "cli/error")


def test_cli_error_passes_through() -> None:
    original = CliError("not_found", "nope")
    assert to_cli_error(original) is original


def test_unknown_exception_never_echoes_its_text() -> None:
    err = to_cli_error(ValueError("token=hunter2 /home/secret/path"))
    text = repr(err.envelope())
    assert "hunter2" not in text and "secret" not in text
    body = err.envelope()["error"]
    assert (err.exit_code, body["code"]) == (1, "internal")
    assert "ValueError" in body["message"]
    assert_valid(err.envelope(), "cli/error")


def test_exception_type_names_are_sanitized() -> None:
    weird = type("Weird\x1b[31m‮Name", (Exception,), {})
    err = to_cli_error(weird("x"))
    message = err.envelope()["error"]["message"]
    assert all(ch.isprintable() for ch in message)
    assert_valid(err.envelope(), "cli/error")


def test_gateway_refusal_is_an_internal_error_without_its_text() -> None:
    err = to_cli_error(gateway.GatewayRefusal("tool 'x\x1b' is refused"))
    assert err.exit_code == 1
    assert "refused" not in err.envelope()["error"]["message"].replace("GatewayRefusal", "")


def test_registered_mapper_wins_and_unrelated_exceptions_skip_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Special(Exception):
        pass

    monkeypatch.setattr(errors, "_MAPPERS", [])
    errors.register_mapper(Special, lambda exc: CliError("state_unsafe", "unsafe store"))
    assert to_cli_error(Special()).exit_code == 12
    assert to_cli_error(KeyError("k")).exit_code == 1


def test_a_failing_mapper_degrades_to_internal(monkeypatch: pytest.MonkeyPatch) -> None:
    class Special(Exception):
        pass

    def broken(exc: Special) -> CliError:
        raise RuntimeError("mapper bug")

    monkeypatch.setattr(errors, "_MAPPERS", [])
    errors.register_mapper(Special, broken)
    assert to_cli_error(Special()).exit_code == 1


def test_cli_error_envelope_is_rebuilt_each_call() -> None:
    err = CliError("usage", "x", details={"a": 1})
    err.envelope()["error"]["details"]["a"] = 2
    assert err.envelope()["error"]["details"] == {"a": 1}


# --- gateway outcomes ------------------------------------------------------------------


def _result(outcome: Outcome, returncode: int | None = None, detail: str = "") -> Result:
    return Result(("forgectl", "show"), outcome, returncode, detail=detail)


def test_a_child_that_exited_is_not_an_error_here() -> None:
    assert errors.from_gateway_result("forgectl", _result(Outcome.EXITED, 3)) is None


def test_not_found_is_tool_missing() -> None:
    err = errors.from_gateway_result("forgectl", _result(Outcome.NOT_FOUND))
    assert err is not None
    body = err.envelope()["error"]
    assert (err.exit_code, body["code"], body["reason"]) == (12, "tool_missing", "tool_missing")
    assert body["details"]["tool"] == "forgectl"
    assert_valid(err.envelope(), "cli/error")


@pytest.mark.parametrize(
    "outcome", [Outcome.TIMEOUT, Outcome.CANCELLED, Outcome.OUTPUT_TOO_LARGE, Outcome.SPAWN_FAILED]
)
def test_other_outcomes_are_lower_failed(outcome: Outcome) -> None:
    err = errors.from_gateway_result("review-run", _result(outcome, detail="EACCES /secret"))
    assert err is not None
    body = err.envelope()["error"]
    assert (err.exit_code, body["code"], body["reason"]) == (12, "failed", "lower_failed")
    assert body["lower_tool"] == "review-run"
    assert body["lower_code"] == outcome.value
    assert "EACCES" not in repr(body)  # the OS text is not echoed
    assert_valid(err.envelope(), "cli/error")


def test_timeout_and_cancelled_say_so_in_the_message() -> None:
    for outcome, word in ((Outcome.TIMEOUT, "timed out"), (Outcome.CANCELLED, "canceled")):
        err = errors.from_gateway_result("gatectl", _result(outcome))
        assert err is not None
        assert word in err.envelope()["error"]["message"]


def test_an_unlisted_tool_has_no_lower_tool_field() -> None:
    err = errors.from_gateway_result("editor", _result(Outcome.NOT_FOUND))
    assert err is not None
    body = err.envelope()["error"]
    assert "lower_tool" not in body and body["details"]["tool"] == "editor"
    assert_valid(err.envelope(), "cli/error")


# --- the state store's errors ----------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "exit_code", "code", "reason"),
    [
        (store.StoreMissing("no store"), 10, "not_found", "store_missing"),
        (store.StoreCorrupt("bad", reason="not_a_database"), 12, "failed", "store_corrupt"),
        (store.StoreOutdated("old"), 12, "failed", "store_outdated"),
        (store.StoreMigrationError("m"), 12, "failed", "migration_failed"),
        (store.StoreBusy("busy"), 12, "failed", "store_busy"),
        (store.StoreReadOnly("ro"), 12, "failed", "store_read_only"),
        (store.StoreIOError("io", reason="store_disk_full"), 12, "failed", "store_disk_full"),
        (store.StateUnsafe("u", reason="symlink"), 12, "state_unsafe", "symlink"),
        (store.StateUnsafe("u", reason="newer_schema"), 12, "state_unsafe", "newer_schema"),
        (store.RefNotFound("none"), 10, "not_found", None),
        (
            store.RefAmbiguous("two", candidates=["rw-aaaaaaaa", "rw-aaaabbbb"]),
            21,
            "ambiguous",
            None,
        ),
        (store.BadRef("short"), 2, "usage", "usage"),
        (store.RevisionLimit("51st"), 2, "usage", "invalid_draft"),
        (store.RevisionTooLarge("9 MiB"), 2, "usage", "invalid_draft"),
    ],
)
def test_store_errors_map_to_the_documented_envelope(
    exc: store.StoreError, exit_code: int, code: str, reason: str | None
) -> None:
    err = to_cli_error(exc)
    body = err.envelope()["error"]
    assert (err.exit_code, body["code"], body.get("reason")) == (exit_code, code, reason)
    assert_valid(err.envelope(), "cli/error")


def test_an_internal_store_error_hides_its_text() -> None:
    err = to_cli_error(store.StoreError("path /home/x/state.db exploded"))
    assert err.exit_code == 1 and "exploded" not in repr(err.envelope())


def test_ambiguous_candidates_are_listed() -> None:
    err = to_cli_error(store.RefAmbiguous("two", candidates=["rw-aaaaaaaa", "rw-aaaabbbb"]))
    assert err.envelope()["error"]["details"]["candidates"] == ["rw-aaaaaaaa", "rw-aaaabbbb"]


# --- round 1 review fixes ----------------------------------------------------------------


def test_safe_line_truncates_to_exactly_maxlen() -> None:
    assert errors.safe_line("a" * 512, 512) == "a" * 512
    out = errors.safe_line("a" * 513, 512)
    assert len(out) == 512 and out == "a" * 511 + "…"
    marked = errors.safe_line("\x1b" * 100, 20)
    assert len(marked) <= 20 and marked.endswith("…") and "\x1b" not in marked
    assert errors.safe_line("a" * 10, 0) == ""


def test_non_finite_numbers_are_dropped_from_details_and_retry_after() -> None:
    err = CliError(
        "failed",
        "x",
        reason="lower_failed",
        details={"f": float("inf"), "n": float("nan"), "big": 10**5000, "ok": 3, "l": [1.5]},
        retry_after=float("inf"),
    )
    body = err.envelope()["error"]
    assert body["details"] == {"f": None, "n": None, "big": None, "ok": 3, "l": [1.5]}
    assert "retry_after" not in body
    for bad in (float("nan"), 10**5000, -1, True):
        assert "retry_after" not in CliError("failed", "x", retry_after=bad).envelope()["error"]
    assert CliError("failed", "x", retry_after=1.5).envelope()["error"]["retry_after"] == 1.5
    errors_json = __import__("json").dumps(err.envelope(), allow_nan=False)
    assert errors_json


def test_known_round_states_are_the_schema_states() -> None:
    assert errors.ROUND_STATES == frozenset(load_schema("defs")["$defs"]["round_state"]["enum"])


_HOSTILE_DETAILS = [
    {"head_sha": "zz", "state": "bogus", "hosts": "x", "required": "r" * 99, "found": "f" * 99},
    {"head_sha": 5, "state": 5, "hosts": [1, None, "a", {"host": "BAD HOST", "code": "x"}]},
    {"hosts": [{"host": "git.example.com", "code": "Not Ok"}, {"host": "a.b:99999999"}]},
    {"hosts": [{"host": "git.example.com", "code": "timeout", "extra": "x"}] * 80},
    {"head_sha": "a" * 40, "state": "drafted", "found": None, "required": "ok", "key": 3},
    {"key": ["x"], "path": {"a": 1}, "install": 4, "tool": 5.5, "found": 7},
    {"head_sha": "A" * 40, "state": "Drafted\n", "tool": "t" * 500, "install": "i" * 900},
]


@pytest.mark.parametrize("details", _HOSTILE_DETAILS)
def test_hostile_details_still_validate_against_the_error_schema(details: dict) -> None:
    err = CliError("failed", "x", reason="lower_failed", details=details)
    assert_valid(err.envelope(), "cli/error")


def test_valid_schema_details_are_kept() -> None:
    details = {
        "head_sha": "a" * 40,
        "state": "drafted",
        "hosts": [{"host": "git.example.com:8443", "code": "timeout"}],
        "required": "x",
        "found": None,
    }
    body = CliError("failed", "x", reason="all_hosts_failed", details=details).envelope()["error"]
    assert body["details"] == details


def test_store_error_text_is_never_echoed() -> None:
    secret = "ENOSPC /home/someone/.secret/state.db: password=hunter2"
    for exc in (
        store.StoreIOError(secret, reason="store_disk_full"),
        store.StoreIOError(secret),
        store.StoreMissing(secret),
        store.StoreCorrupt(secret, reason="open_failed"),
        store.StoreBusy(secret),
        store.StateUnsafe(secret, reason="symlink"),
        store.RefNotFound(secret),
        store.BadRef(secret),
        store.RevisionLimit(secret),
        store.RefAmbiguous(secret, candidates=["rw-aaaaaaaa"]),
    ):
        err = to_cli_error(exc)
        assert "hunter2" not in repr(err.envelope()) and err.message
        assert_valid(err.envelope(), "cli/error")
