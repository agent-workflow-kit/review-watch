"""Log, audit and lease reasons survive into the error envelope and audit outcomes (#66)."""

from __future__ import annotations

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

# (exception, exit code, envelope code, reason)
CASES: list[tuple[store.StoreError, int, str, str]] = [
    (lg.LogBusy("busy"), 12, "failed", "log_busy"),
    (lg.LogIOError("io"), 12, "failed", "log_io"),
    (lg.LogIOError("full", reason="log_disk_full"), 12, "failed", "log_disk_full"),
    (lg.LogRecordInvalid("bad"), 2, "usage", "invalid_record"),
    (lg.LogRecordTooLarge("big"), 2, "usage", "record_too_large"),
    (store.StateUnsafe("link", reason="hardlinked"), 12, "state_unsafe", "hardlinked"),
    (leases.LeaseHeld("held", details={"name": "poll"}), 20, "refused", "lease_held"),
    (leases.LeaseLost("lost", details={"name": "poll", "fence": 3}), 20, "refused", "lease_lost"),
    (
        leases.CasLost(
            "cas",
            details={"round_id": "rw-abcdefgh#1", "state": "drafted", "rev": 4, "terminal": False},
        ),
        20,
        "refused",
        "cas_lost",
    ),
    (store.StoreCorrupt("row", reason="lease_row_invalid"), 12, "failed", "lease_row_invalid"),
]


@pytest.mark.parametrize(("exc", "exit_code", "code", "reason"), CASES)
def test_each_reason_round_trips_to_a_valid_envelope(
    exc: store.StoreError, exit_code: int, code: str, reason: str
) -> None:
    err = to_cli_error(exc)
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


def test_the_envelope_never_carries_the_exception_text() -> None:
    secret = "/home/someone/secret-path"
    for exc, *_ in CASES:
        exc.args = (secret,)
        assert secret not in repr(to_cli_error(exc).envelope())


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


def test_enum_prose_errors_and_audit_agree() -> None:
    enum = set(load_schema("defs")["$defs"]["error_reason"]["enum"])
    assert errors.REASONS == enum
    assert au.REASONS == enum
    reason_schema = load_schema("audit")["properties"]["result"]["oneOf"][0]["properties"]["reason"]
    assert "defs.json#/$defs/error_reason" in str(reason_schema)


def _reasons_of(heading: str, skip: frozenset[str] = frozenset()) -> set[str]:
    rows = table_rows(section(INTERFACE, heading))
    return {c for row in rows if len(row) > 2 for c in codes(row[2]) if c not in skip}


def test_the_prose_tables_name_exactly_the_new_reasons() -> None:
    enum = set(load_schema("defs")["$defs"]["error_reason"]["enum"])
    store_table = _reasons_of("### Store error reasons")
    log_table = _reasons_of(
        "### Log and audit error reasons", frozenset({"lock_not_held", "attempt_finished"})
    )
    assert set(LEASE_REASONS) <= store_table
    assert set(LOG_REASONS) | {"hardlinked"} <= log_table
    assert (store_table | log_table) <= enum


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
