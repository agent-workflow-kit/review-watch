"""Fake sibling tools on a private PATH (the pytest side of the fake-tool convention).

Convention every fake (forgectl, review-run, jobsctl, pr-comment, gatectl) follows:

- The fake program is ``tests/fakebin/fake_<tool>.py``: stdlib only, built on
  ``tests/fakebin/fakecommon.py``. Its pytest-side helpers (scenario builders, ``install``) live
  in ``tests/fakes_<tool>.py``, never in ``conftest.py``.
- A test requests the ``fake_tools`` fixture and calls ``install(name, script, scenario)``. That
  writes an executable shim ``<bin_dir>/<name>`` and a state dir with ``scenario.json`` (what the
  fake answers) and ``calls.jsonl`` (what it was asked); the fixture sets PATH to ``bin_dir`` only,
  so no real tool can be reached and the real gateway resolves the fake like the real program.
- The code under test runs the fake through ``review_watch.gateway`` (real subprocess, real
  launch environment). Tests that only need recorded calls use ``FakeGateway`` instead.
- ``tool.calls`` lists the recorded invocations; ``tool.set_scenario`` changes the answers between
  calls; ``Toolbox.remove`` makes the tool vanish (``NOT_FOUND``).
- Fakes cannot be installed under the names of the tools the autouse exec guard refuses
  (crontab, tmux, ssh-add, launchctl); those are never run, even as fakes. Tool names are
  lower-case (``[a-z0-9][a-z0-9_-]*``, so ``Tmux`` and ``tmux.exe`` are refused too) and never
  ``sh``, ``bash``, ``zsh``, ``dash``, ``env`` or ``python*``.
- A fake that must remember what an earlier call did (a created run or job) keeps it with
  ``FakeRun.state()`` (``<state_dir>/state.json``, saved only when the call succeeds); the scenario
  file stays the test's and is never written by the fake.
- A fake that reads stdin records it (``FakeRun.record(stdin=...)``, ``Invocation.stdin``).
- Everything lives in per-test temp dirs; nothing is written elsewhere. Decoding is UTF-8 with
  surrogateescape.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FAKEBIN = Path(__file__).resolve().parent / "fakebin"
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# Never shadowed by a fake: a shim named like a shell, env or an interpreter would be run by the
# shims themselves, the gateway or the exec guard's wrapper handling.
_DENIED_NAMES = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "busybox", "env"}
)


@dataclass(frozen=True)
class Invocation:
    """One recorded call of a fake."""

    seq: int
    argv: tuple[str, ...]
    cwd: str
    pid: int
    env: Mapping[str, str]
    stdin: str | None
    extra: Mapping[str, Any]


def _decode(raw: dict[str, Any]) -> Invocation:
    known = {"seq", "argv", "cwd", "pid", "env", "stdin"}
    return Invocation(
        seq=raw["seq"],
        argv=tuple(raw["argv"]),
        cwd=raw["cwd"],
        pid=raw["pid"],
        env=raw["env"],
        stdin=raw["stdin"],
        extra={k: v for k, v in raw.items() if k not in known},
    )


class FakeTool:
    def __init__(self, name: str, state_dir: Path) -> None:
        self.name = name
        self.state_dir = state_dir

    @property
    def calls(self) -> list[Invocation]:
        path = self.state_dir / "calls.jsonl"
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8", errors="surrogateescape")
        return [_decode(json.loads(line)) for line in text.splitlines() if line.strip()]

    def set_scenario(self, scenario: Mapping[str, Any]) -> None:
        tmp = self.state_dir / "scenario.json.tmp"
        tmp.write_text(json.dumps(scenario), encoding="utf-8")
        os.replace(tmp, self.state_dir / "scenario.json")


class Toolbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir(parents=True)
        self._tools: dict[str, FakeTool] = {}

    def install(self, name: str, script: Path, scenario: Mapping[str, Any]) -> FakeTool:
        from tests.conftest import STATE_CHANGING_TOOLS

        if not _NAME.fullmatch(name):
            raise ValueError(f"bad fake tool name {name!r} (lower-case letters, digits, _ and -)")
        if name in _DENIED_NAMES or name.startswith("python"):
            raise ValueError(f"{name!r} is a shell, env or interpreter name; fakes never use it")
        if name in STATE_CHANGING_TOOLS:
            raise ValueError(f"{name!r} is refused by the exec guard; fakes never use that name")
        state_dir = self.root / "state" / name
        state_dir.mkdir(parents=True, exist_ok=True)
        shim = self.bin_dir / name
        shim.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -I {shlex.quote(str(script))} "
            f'{shlex.quote(str(state_dir))} "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        tool = FakeTool(name, state_dir)
        tool.set_scenario(scenario)
        self._tools[name] = tool
        return tool

    def remove(self, name: str) -> None:
        (self.bin_dir / name).unlink()
        self._tools.pop(name, None)
