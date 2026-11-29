"""``export``: print ``audit.jsonl`` (or ``log.jsonl`` with ``--log``) records (issue #35).

Read-only: it opens no store and writes no file. Each stored line is parsed, **validated against
the record's grammar and rebuilt from the checked fields** (unknown fields and invalid records
are dropped, never printed), and printed ASCII-escaped, so nothing a damaged or tampered file
holds reaches the output unchecked. ``--since`` takes an RFC 3339 time or a duration (records
at or after it). The file is read through the bounded reader (the last 64 MiB, the same bound
``awkit`` uses).
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from . import audit
from .command import CommandResult, Context
from .config import parse_duration
from .errors import usage_error
from .log import (
    EVENT_REQUIRED,
    EVENT_SPECS,
    LEVELS,
    LogRecordInvalid,
    check_ts,
    read_jsonl,
)
from .sanitize import dumps_ascii
from .store import format_utc

_RFC3339: Final = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))"
)
_OLDEST: Final = "0001-01-01T00:00:00.000000Z"


def parse_since(text: str, now: datetime) -> str:
    """``--since`` as a stored-format UTC stamp: a duration (``now`` minus it) or RFC 3339."""
    m = _RFC3339.fullmatch(text) if len(text) <= 64 else None
    if m is None:
        try:
            age = timedelta(seconds=parse_duration(text))
        except (ValueError, OverflowError) as error:
            raise usage_error("--since takes an RFC 3339 time or a duration") from error
        try:
            return format_utc(now - age)
        except (ValueError, OverflowError):
            return _OLDEST  # before year 1: everything is at or after it
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    micro = int((m.group(7) or "0").ljust(6, "0")[:6])
    try:
        moment = datetime(year, month, day, hour, minute, second, micro, tzinfo=UTC)
        if m.group(9):
            offset = timedelta(hours=int(m.group(10)), minutes=int(m.group(11)))
            if int(m.group(10)) > 23 or int(m.group(11)) > 59:
                raise ValueError("offset")
            moment -= offset if m.group(9) == "+" else -offset
        return format_utc(moment)
    except (ValueError, OverflowError) as error:
        raise usage_error("--since is not a valid RFC 3339 time") from error


def check_log_record(raw: Any) -> dict[str, Any] | None:
    """The record rebuilt from its checked fields, or None when it is not a valid log record."""
    if not isinstance(raw, dict):
        return None
    event, level = raw.get("event"), raw.get("level")
    if not isinstance(event, str) or event not in EVENT_SPECS or level not in LEVELS:
        return None
    specs = EVENT_SPECS[event]
    try:
        if set(raw) - set(specs) - {"ts", "level", "event"}:
            return None
        body = {k: specs[k].check(v, k) for k, v in raw.items() if k in specs}
        if any(name not in body for name in EVENT_REQUIRED[event]):
            return None
        return {"ts": check_ts(raw.get("ts")), "level": level, "event": event, **body}
    except LogRecordInvalid:
        return None


def export_command(ctx: Context) -> CommandResult:
    args = ctx.args
    since = (
        parse_since(args.since, datetime.fromtimestamp(time.time(), UTC))
        if args.since is not None
        else None
    )
    name, check = (
        ("log.jsonl", check_log_record) if args.log else ("audit.jsonl", audit.check_record)
    )
    read = read_jsonl(None, name)
    records: list[dict[str, Any]] = []
    invalid = 0
    for raw in read.records:
        record = check(raw)
        if record is None:
            invalid += 1
        elif since is None or record["ts"] >= since:
            records.append(record)
    skipped = read.skipped + invalid
    if skipped:
        ctx.out.debug(f"{skipped} stored line(s) were not valid records and are not shown")
    return CommandResult(records, [dumps_ascii(r) for r in records])


__all__ = ["check_log_record", "export_command", "parse_since"]
