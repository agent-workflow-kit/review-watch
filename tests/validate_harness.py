"""A world for ``review-watch validate`` tests: stub executables on a private PATH, a recording
gateway backend that answers only the calls ``validate`` may make, and the CLI runner.

The backend answers ``<tool> --version``, ``crontab -l`` (through ``FakeCrontab``, never the real
crontab) and ``forgectl --json whoami --host <h>``; any other argv fails the test. Every call is
recorded with its stdin, cwd, timeout and output cap.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_watch import cli, cron, gateway
from review_watch.gateway import Call, Outcome, Result
from tests.fakecrontab import FakeCrontab

VERSIONS = {"forgectl": "0.57.0", "review-run": "0.33.6", "pr-comment": "0.39.1"}
TOOLS = ("forgectl", "review-run", "pr-comment", "gatectl", "jobsctl")

Responder = Callable[[Call], Result]


def whoami_entry(host: str, **over: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "host": host,
        "backend": "github",
        "login": "reviewer",
        "id": "1001",
        "me": "reviewer",
        "me_matches_login": True,
        "token_source": "token_env",
        "scopes": None,
    }
    entry.update(over)
    return entry


def whoami_doc(host: str, **over: Any) -> dict[str, Any]:
    return {"hosts": [whoami_entry(host, **over)], "errors": []}


def error_doc(code: str, message: str = "boom") -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


class Backend:
    def __init__(self, crontab: FakeCrontab) -> None:
        self.crontab = crontab
        self.calls: list[Call] = []
        self.version: dict[str, Responder | str] = {t: f"{t} {v}\n" for t, v in VERSIONS.items()}
        self.whoami: dict[str, Any] = {}  # host -> document, or a Responder
        self.default_whoami: Callable[[str], Any] = lambda host: whoami_doc(host)

    def argvs(self) -> list[tuple[str, ...]]:
        return [c.argv for c in self.calls]

    def __call__(self, call: Call) -> Result:
        self.calls.append(call)
        argv = call.argv
        if argv[0] == "crontab":
            return self.crontab(call)
        if argv[1:] == ("--version",):
            answer = self.version[Path(argv[0]).name]
            if not isinstance(answer, str):
                return answer(call)
            return Result(argv, Outcome.EXITED, 0, answer, "")
        if argv[1:4] == ("--json", "whoami", "--host") and Path(argv[0]).name == "forgectl":
            host = argv[4]
            doc = self.whoami[host] if host in self.whoami else self.default_whoami(host)
            if callable(doc):
                return doc(call)  # type: ignore[no-any-return]
            return Result(argv, Outcome.EXITED, 0, json.dumps(doc), "")
        raise AssertionError(f"validate must not run {argv}")


class World:
    def __init__(self, tmp: Path, mp: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
        self.tmp = tmp
        self.capsys = capsys
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name in TOOLS:
            self.stub(name)
        mp.setenv("PATH", str(self.bin))
        rw = tmp / "rwbin" / "review-watch"
        rw.parent.mkdir()
        rw.write_text("#!/bin/sh\n", encoding="utf-8")
        rw.chmod(0o755)
        mp.setattr(cron, "find_executable", lambda: str(rw))
        self.crontab = FakeCrontab(None)
        self.backend = Backend(self.crontab)
        self.config_path = tmp / "config.yaml"
        self.write_config("hosts:\n  - git.example.com\n")

    def stub(self, name: str) -> Path:
        path = self.bin / name
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def write_config(self, text: str) -> None:
        self.config_path.write_text(text, encoding="utf-8")
        self.config_path.chmod(0o600)

    def run(self, *argv: str, json_out: bool = True) -> tuple[int, Any, str]:
        args = [*argv, "--config", str(self.config_path)]
        if json_out:
            args.append("--json")
        with gateway.use_backend(self.backend):
            code = cli.main(args)
        cap = self.capsys.readouterr()
        return code, (json.loads(cap.out) if json_out and cap.out else cap.out), cap.err

    def validate(self, *flags: str) -> tuple[int, Any, str]:
        return self.run("validate", *flags)

    def codes(self, doc: Any, which: str = "warnings") -> list[str]:
        return [f["code"] for f in doc[which]]


@pytest.fixture
def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> World:
    return World(tmp_path, monkeypatch, capsys)
