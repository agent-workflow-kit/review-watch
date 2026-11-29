"""Helpers shared by the poll, list, show and status tests: a config file, one CLI run and raw
round rows (the round writer belongs to #21, so the read side is tested against rows)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from review_watch import cli
from review_watch.store import Store

ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
SHA = "a" * 40
TS = "2026-10-02T09:00:00.000000Z"


def item_id(n: int) -> str:
    return "rw-" + "".join(ALPHABET[(n >> s) & 31] for s in range(35, -1, -5))


def write_config(path: Path, hosts: list[str], extra: str = "") -> Path:
    body = "hosts:\n" + "".join(f"  - {h}\n" for h in hosts) + extra
    path.write_text(body, encoding="utf-8")
    return path


class Cli:
    def __init__(self, capsys: pytest.CaptureFixture[str], config: Path) -> None:
        self.capsys = capsys
        self.config = config

    def __call__(self, *argv: str) -> tuple[int, str, str]:
        code = cli.main([*argv, "--config", str(self.config)])
        cap = self.capsys.readouterr()
        return code, cap.out, cap.err

    def json(self, *argv: str) -> tuple[int, Any]:
        code, out, _ = self(*argv, "--json")
        return code, json.loads(out)


def add_item(conn: sqlite3.Connection, n: int, **kw: Any) -> str:
    base: dict[str, Any] = {
        "pr_id": f"PR_{n}",
        "pr": f"github.com/acme/widgets#{n}",
        "repo": "github.com/acme/widgets",
        "reviewer": "github.com/9000",
        "instance": None,
        "state": "open",
        "skip_reason": None,
        "created_at": TS,
        "updated_at": TS,
        "first_seen_at": TS,
        "last_seen_at": TS,
    }
    base.update(kw)
    iid = item_id(n)
    cols = ["id", *base]
    conn.execute(
        f"INSERT INTO items ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [iid, *base.values()],
    )
    return iid


def add_round(conn: sqlite3.Connection, iid: str, n: int = 1, **kw: Any) -> str:
    base: dict[str, Any] = {
        "state": "drafted",
        "head_sha": SHA,
        "base_ref": "main",
        "tier": 1,
        "created_at": TS,
        "updated_at": TS,
    }
    base.update(kw)
    rid = f"{iid}#{n}"
    cols = ["id", "item_id", "n", *base]
    conn.execute(
        f"INSERT INTO rounds ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [rid, iid, n, *base.values()],
    )
    return rid


def open_rw(root: Path | None = None) -> Store:
    return Store.open(root)
