"""The shared pieces ``validate`` is built from: the version classifier, ``resolve_program``,
the bounded forgectl routes, the schema version of an outdated store, the non-opening state
check and the identity read that exposes ``token_source``."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from review_watch import discover, gateway, log
from review_watch import store as st
from review_watch.errors import CliError
from review_watch.gateway import Outcome, Result
from review_watch.sanitize import LowerContractMismatch
from review_watch.store import StateUnsafe, Store
from tests.fakegateway import FakeGateway
from tests.validate_harness import whoami_doc

K = discover.VersionKind


def res(outcome: Outcome = Outcome.EXITED, code: int | None = 0, out: str = "") -> Result:
    return Result(("t", "--version"), outcome, code, out, "")


CASES = [
    (res(out="forgectl 0.57.0\n"), K.OK, "0.57.0"),
    (res(out="forgectl 0.57.3"), K.OK, "0.57.3"),
    (res(out="forgectl 0.58.0\n"), K.WRONG_VERSION, "0.58.0"),
    (res(out="forgectl 0.56.2\n"), K.WRONG_VERSION, "0.56.2"),
    (res(out="forgectl 1.56.2\n"), K.WRONG_VERSION, "1.56.2"),
    (res(out="forgectl 0.57.0\nx\n"), K.UNPARSEABLE, None),
    (res(out="nonsense"), K.UNPARSEABLE, None),
    (res(out=""), K.UNPARSEABLE, None),
    (res(out="forgectl 0.056.2\n"), K.UNPARSEABLE, None),
    (res(code=2, out="forgectl 0.57.0\n"), K.NONZERO, None),
    (res(Outcome.NOT_FOUND, None), K.MISSING, None),
    (res(Outcome.TIMEOUT, None), K.TIMEOUT, None),
    (res(Outcome.OUTPUT_TOO_LARGE, None), K.OVER_CAP, None),
    (res(Outcome.SPAWN_FAILED, None), K.SPAWN_FAILED, None),
    (res(Outcome.CANCELLED, None), K.SPAWN_FAILED, None),
]


@pytest.mark.parametrize(("result", "kind", "version"), CASES)
def test_the_classifier_kinds(result: Result, kind: K, version: str | None) -> None:
    got = discover.classify_version("forgectl", result)
    assert (got.kind, got.version) == (kind, version)


@pytest.mark.parametrize(("result", "kind", "version"), CASES)
def test_the_poll_preflight_keeps_its_mappings(
    fake_gateway: FakeGateway, result: Result, kind: K, version: str | None
) -> None:
    fake_gateway.respond_with(
        lambda call: Result(call.argv, result.outcome, result.returncode, result.stdout, "")
    )
    if kind is K.OK:
        assert discover.check_forgectl(["forgectl"]) == version
        return
    with pytest.raises((CliError, LowerContractMismatch)) as info:
        discover.check_forgectl(["forgectl"])
    exc = info.value
    expected = {
        K.WRONG_VERSION: "tool_too_old",
        K.UNPARSEABLE: "lower_contract_mismatch",
        K.NONZERO: "lower_failed",
        K.MISSING: "tool_missing",
        K.TIMEOUT: "lower_failed",
        K.OVER_CAP: "lower_failed",  # poll's generic call: as before
        K.SPAWN_FAILED: "lower_failed",
    }[kind]
    assert (getattr(exc, "reason", None)) == expected


# --- resolve_program ---------------------------------------------------------------------


def test_resolve_program_shapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "bin" / "tool"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    plain = tmp_path / "bin" / "plain"
    plain.write_text("x", encoding="utf-8")
    plain.chmod(0o644)
    monkeypatch.setenv("PATH", str(exe.parent))
    assert gateway.resolve_program("tool") == str(exe)
    assert gateway.resolve_program("plain") is None  # not executable
    assert gateway.resolve_program("absent") is None
    assert gateway.resolve_program(str(exe)) == str(exe)
    assert gateway.resolve_program(str(plain)) is None
    assert gateway.resolve_program(str(tmp_path / "bin")) is None  # a directory
    monkeypatch.chdir(tmp_path)
    assert gateway.resolve_program("bin/tool") == str(exe)  # relative to the working directory
    assert gateway.resolve_program("./bin/tool") == str(exe)
    assert gateway.resolve_program("nobin/tool") is None
    assert gateway.resolve_program("tool", {"PATH": "/nonexistent"}) is None  # env wins
    assert gateway.resolve_program("tool", {"PATH": str(exe.parent)}) == str(exe)
    for bad in ("", "a\0b"):
        assert gateway.resolve_program(bad) is None


# --- the bounded forgectl routes -----------------------------------------------------------


def test_forgectl_version_route_is_30_s_and_4_kib(fake_gateway: FakeGateway) -> None:
    gateway.forgectl_version(["forgectl"])
    call = fake_gateway.calls[0]
    assert call.argv == ("forgectl", "--version") and call.timeout == 30.0
    assert call.max_stdout == 4096 and call.stdin is None


def test_the_generic_forgectl_call_keeps_120_s_and_takes_a_smaller_timeout(
    fake_gateway: FakeGateway,
) -> None:
    gateway.forgectl(["forgectl"], ["--version"])
    gateway.forgectl(["forgectl"], ["whoami"], timeout=7.5)
    first, second = fake_gateway.calls
    assert first.timeout == 120.0 and first.max_stdout == gateway.MAX_STDOUT
    assert second.timeout == 7.5
    for bad in (0, -1, 120.5, True, float("nan"), "3"):
        with pytest.raises(gateway.GatewayRefusal):
            gateway.forgectl(["forgectl"], ["whoami"], timeout=bad)  # type: ignore[arg-type]


def test_read_whoami_passes_the_timeout_and_exposes_token_source(
    fake_gateway: FakeGateway,
) -> None:
    doc = whoami_doc("git.example.com", token_source="stored_login")
    fake_gateway.reply(stdout=json.dumps(doc))
    entry = discover.read_whoami(["forgectl"], "git.example.com", timeout=12.0)
    assert isinstance(entry, discover.WhoamiEntry)
    assert entry.token_source == "stored_login" and entry.login == "reviewer"
    assert fake_gateway.calls[0].timeout == 12.0
    assert fake_gateway.calls[0].argv == (
        "forgectl", "--json", "whoami", "--host", "git.example.com",
    )  # fmt: skip


def test_an_unknown_or_missing_token_source_is_none_and_poll_is_unaffected(
    fake_gateway: FakeGateway,
) -> None:
    doc = whoami_doc("git.example.com", token_source="weird")
    fake_gateway.reply(stdout=json.dumps(doc))
    entry = discover.read_whoami(["forgectl"], "git.example.com")
    assert isinstance(entry, discover.WhoamiEntry) and entry.token_source is None
    bare = whoami_doc("git.example.com")
    del bare["hosts"][0]["token_source"]
    fake_gateway.reply(stdout=json.dumps(bare))
    who = discover.resolve_identity(["forgectl"], "git.example.com")
    assert isinstance(who, discover.Identity) and who.login == "reviewer"
    assert fake_gateway.calls[1].timeout == 120.0


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"login": None}, "auth_required"),
        ({"id": None}, "auth_required"),
        ({"me": None}, "config_invalid"),
        ({"me_matches_login": False}, "config_invalid"),
        ({"me": "other"}, "config_invalid"),
    ],
)
def test_resolve_identity_failures_are_unchanged(
    fake_gateway: FakeGateway, over: dict[str, Any], code: str
) -> None:
    fake_gateway.reply(stdout=json.dumps(whoami_doc("git.example.com", **over)))
    who = discover.resolve_identity(["forgectl"], "git.example.com")
    assert isinstance(who, discover.HostFailure) and who.code == code


# --- the store's schema version and the state files --------------------------------------


def test_store_outdated_carries_the_schema_version_but_not_in_the_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(st, "MIGRATIONS", st.MIGRATIONS[:2])
        with Store.open(tmp_path / "s"):
            pass
    with pytest.raises(st.StoreOutdated) as info:
        Store.open(tmp_path / "s", readonly=True)
    assert info.value.schema_version == 2
    from review_watch.errors import to_cli_error

    assert "schema_version" not in to_cli_error(info.value).envelope()["error"].get("details", {})
    assert st.StoreOutdated("x").schema_version is None


FILES = (log.LOCK_FILE, log.LOG_FILE, "audit.jsonl")


def test_check_state_files_never_creates_and_reports_a_missing_directory(tmp_path: Path) -> None:
    assert log.check_state_files(tmp_path / "nope", FILES) is False
    assert not (tmp_path / "nope").exists()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    assert log.check_state_files(root, FILES) is True
    assert list(root.iterdir()) == []


def test_check_state_files_judges_by_lstat(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    f = root / "log.jsonl"
    f.write_text("x", encoding="utf-8")
    f.chmod(0o666)  # a loose mode alone is fine
    assert log.check_state_files(root, FILES) is True
    assert stat.S_IMODE(f.stat().st_mode) == 0o666
    (root / "jobs").mkdir(mode=0o700)
    (root / "jobs").chmod(0o770)
    with pytest.raises(StateUnsafe) as info:
        log.check_state_files(root, FILES)
    assert info.value.reason == "writable_by_others"


def test_a_file_owned_by_someone_else_is_not_owner(tmp_path: Path) -> None:
    mine = tmp_path / "f"
    mine.write_text("x", encoding="utf-8")
    info = mine.lstat()
    foreign = os.stat_result(
        (info.st_mode, info.st_ino, info.st_dev, 1, info.st_uid + 1, 0, 1, 0, 0, 0)
    )
    with pytest.raises(StateUnsafe) as caught:
        log._check_info(foreign, mine)
    assert caught.value.reason == "not_owner"


def test_the_fd_check_is_still_the_writers(tmp_path: Path) -> None:
    root = tmp_path / "r"
    root.mkdir(mode=0o700)
    fd = log.open_state_file(root, "log.jsonl", append=True)
    os.close(fd)
    assert stat.S_IMODE((root / "log.jsonl").stat().st_mode) == 0o600
