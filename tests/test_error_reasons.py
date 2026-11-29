"""Log, audit and lease reasons survive into the error envelope and audit outcomes (#66)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_watch import audit as au
from review_watch import errors, leases, store
from review_watch import log as lg
from review_watch.errors import CliError, to_cli_error
from tests.schema_helpers import assert_valid, load_schema
from tests.test_prose_schema import INTERFACE, codes, section, table_rows

LOG_REASONS = ("log_busy", "log_io", "log_disk_full", "invalid_record", "record_too_large")
LEASE_REASONS = ("lease_held", "lease_lost", "cas_lost", "lease_row_invalid")

# (make the exception, exit code, envelope code, reason); a factory so no test shares an instance
CASES: list[tuple[Callable[[], store.StoreError], int, str, str]] = [
    (lambda: lg.LogBusy("busy"), 12, "failed", "log_busy"),
    (lambda: lg.LogIOError("io"), 12, "failed", "log_io"),
    (lambda: lg.LogIOError("full", reason="log_disk_full"), 12, "failed", "log_disk_full"),
    (lambda: lg.LogRecordInvalid("bad"), 2, "usage", "invalid_record"),
    (lambda: lg.LogRecordTooLarge("big"), 2, "usage", "record_too_large"),
    (lambda: store.StateUnsafe("link", reason="hardlinked"), 12, "state_unsafe", "hardlinked"),
    (lambda: leases.LeaseHeld("held", details={"name": "poll"}), 20, "refused", "lease_held"),
    (
        lambda: leases.LeaseLost("lost", details={"name": "poll", "fence": 3}),
        20,
        "refused",
        "lease_lost",
    ),
    (
        lambda: leases.CasLost(
            "cas",
            details={"round_id": "rw-abcdefgh#1", "state": "drafted", "rev": 4, "terminal": False},
        ),
        20,
        "refused",
        "cas_lost",
    ),
    (
        lambda: store.StoreCorrupt("row", reason="lease_row_invalid"),
        12,
        "failed",
        "lease_row_invalid",
    ),
]


@pytest.mark.parametrize(("exc", "exit_code", "code", "reason"), CASES)
def test_each_reason_round_trips_to_a_valid_envelope(
    exc: Callable[[], store.StoreError], exit_code: int, code: str, reason: str
) -> None:
    err = to_cli_error(exc())
    envelope = err.envelope()
    body = envelope["error"]
    assert (err.exit_code, body["code"], body.get("reason")) == (exit_code, code, reason)
    assert_valid(envelope, "cli/error")


def test_cases_cover_every_new_reason() -> None:
    new = set(LOG_REASONS) | set(LEASE_REASONS) | {"hardlinked"}
    assert {c[3] for c in CASES} == new


def test_a_cas_lost_envelope_keeps_its_details() -> None:
    exc = leases.CasLost(
        "cas", details={"round_id": "rw-abcdefgh#1", "state": "stale", "rev": 4, "terminal": True}
    )
    details = to_cli_error(exc).envelope()["error"]["details"]
    assert details == {"round_id": "rw-abcdefgh#1", "state": "stale", "rev": 4, "terminal": True}


@pytest.mark.parametrize(("make", "exit_code", "code", "reason"), CASES)
def test_the_envelope_never_carries_the_exception_text(
    make: Callable[[], store.StoreError], exit_code: int, code: str, reason: str
) -> None:
    secret = "/home/someone/secret-path"
    exc = make()
    exc.args = (secret,)  # str(exc), exc.args and the constructor message all carry the secret
    assert str(exc) == secret
    assert secret not in repr(to_cli_error(exc).envelope())


@pytest.mark.parametrize(
    "exc", [leases.LeaseError("x"), leases.LeaseHeld("x", reason="store_busy")]
)
def test_a_refusal_without_a_refusal_reason_maps_to_round_busy(exc: store.StoreError) -> None:
    err = to_cli_error(exc)
    body = err.envelope()["error"]
    assert (err.exit_code, body["code"], body["reason"]) == (20, "refused", "round_busy")
    assert body["message"] == "the round is busy"
    assert_valid(err.envelope(), "cli/error")


def test_log_internal_and_unnamed_log_errors_stay_unmapped_or_reasonless() -> None:
    internal = to_cli_error(lg.LogInternalError("x", reason="lock_not_held"))
    assert (internal.exit_code, internal.envelope()["error"]["code"]) == (1, "internal")
    base = to_cli_error(lg.LogError("x"))
    assert base.exit_code == 12 and "reason" not in base.envelope()["error"]
    assert_valid(base.envelope(), "cli/error")
    assert_valid(internal.envelope(), "cli/error")


def test_lease_reasons_are_refusal_reasons_and_the_rest_are_not() -> None:
    refusal = set(load_schema("defs")["$defs"]["refusal_reason"]["enum"])
    assert {"lease_held", "lease_lost", "cas_lost"} <= refusal
    assert refusal == errors.REFUSAL_REASONS
    assert not refusal & (set(LOG_REASONS) | {"lease_row_invalid", "hardlinked"})
    with pytest.raises(ValueError, match="reason"):
        CliError("refused", "x", reason="log_busy")


def test_enum_errors_and_audit_agree() -> None:
    enum = set(load_schema("defs")["$defs"]["error_reason"]["enum"])
    assert errors.REASONS == enum
    assert au.REASONS == enum
    reason_schema = load_schema("audit")["properties"]["result"]["oneOf"][0]["properties"]["reason"]
    assert {"$ref": "defs.json#/$defs/error_reason"} in reason_schema["oneOf"]


def _row_for(rows: list[list[str]], reason: str) -> list[str]:
    found = [row for row in rows if len(row) > 2 and reason in codes(row[2])]
    assert len(found) == 1, f"{reason}: expected one prose row, found {len(found)}"
    return found[0]


def test_the_prose_rows_match_the_mapping() -> None:
    enum = set(load_schema("defs")["$defs"]["error_reason"]["enum"])
    store_rows = table_rows(section(INTERFACE, "### Store error reasons"))
    log_rows = table_rows(section(INTERFACE, "### Log and audit error reasons"))
    exit_rows: dict[str, str] = {}  # the section's first table: "Exit | Meaning"
    for row in table_rows(section(INTERFACE, "## Exit codes")):
        if len(row) == 2:
            exit_rows.setdefault(row[0], row[1])
    for _, exit_code, code, reason in CASES:
        assert reason in enum
        in_store = [r for r in store_rows if len(r) > 2 and reason in codes(r[2])]
        in_log = [r for r in log_rows if len(r) > 2 and reason in codes(r[2])]
        row = (in_store or in_log)[0]
        assert (row[0], codes(row[1])) == (str(exit_code), [code]), reason
        # the exit-code table's row 20 says only "refused, with a reason": it names no reasons
        if exit_code != 20:
            assert reason in codes(exit_rows[str(exit_code)]), reason
    assert _row_for(log_rows, "hardlinked")[1] == "`state_unsafe`"


@pytest.mark.parametrize("reason", sorted(set(LOG_REASONS) | set(LEASE_REASONS) | {"hardlinked"}))
def test_an_audit_outcome_carries_every_reason(reason: str, tmp_path: Path) -> None:
    writer = au.AuditWriter(tmp_path / "state" / "review-watch")
    attempt = writer.attempt(
        action="accept",
        actor="human:alice",
        target="github.com/acme/widgets#12",
        decision_id="d-1",
        inputs={"head_sha": "a" * 40, "config_sha256": "b" * 64, "stdin_tty": True},
    )
    record: dict[str, Any] = attempt.finish({"status": "failed", "reason": reason})
    assert record["result"]["reason"] == reason
