"""Leases with a heartbeat and the compare-and-set round commit (issue #8).

A *lease* is a named, exclusive claim kept in the ``leases`` table of ``state.db``: ``poll``
takes the lease ``poll`` and each round takes ``round:<round id>``. The holder renews it from a
heartbeat (every 60 s) for as long as it lives; the expiry (300 s after the last renewal) is
what lets another process take over from a holder that stalled or died. Nothing ever waits for
a lease: a taker that finds one held gets :class:`LeaseHeld` at once.

Rules this module keeps:

* **Serialized by the store.** Acquire, renew, release and the CAS commit each run in one
  ``BEGIN IMMEDIATE`` transaction (:meth:`Store.transaction`), so two processes cannot both
  take, steal or commit. A write lock that stays held is :class:`StoreBusy` (exit 12
  ``store_busy``), never a lease or CAS loss; those have their own typed errors (exit 20,
  reasons ``lease_held``, ``lease_lost``, ``cas_lost``) that the command layer maps to
  ``round_busy`` after one re-read.
* **Who may take a lease.** Only when it is free: released, expired, or its holder is provably
  dead. A holder is dead when its pid is gone or is a zombie, or when the pid now has another
  start time (pid reuse). Where the start time cannot be read (:data:`UNVERIFIED_START`) only
  the expiry frees the lease.
* **Clocks.** Wall-clock UTC is used only for what is persisted (``renewed_at``,
  ``expires_at``). A live lease whose expiry looks further ahead than one ``ttl`` (the clock
  stepped back, a damaged row) is never trusted: the taker that sees it rewrites the stamps to
  ``now`` / ``now + ttl`` (same token, so a live holder is unaffected) and refuses with
  :class:`LeaseHeld`; it is then takeable one ``ttl`` later like any lease that stopped
  renewing, so it can neither block forever nor be honored beyond one ``ttl``.
  The *holder* reasons with the monotonic clock: :meth:`Leases.ensure_held`
  fails once ``ttl`` has passed (monotonic) since its last successful renewal, whatever the
  wall clock says, because by then a taker may legitimately have stolen it. The stamp is taken
  *before* the renewing transaction, so the holder's local expiry is never later than the
  persisted one. Every process must use the same ``ttl``.
* **Fencing.** Every acquisition gets a ``fence``, an integer that grows by one per name and
  never resets: a released row is kept (pid 0, token ``<fence>.released``) so the counter
  survives. The token is ``<fence>.<32 hex>``; a stale holder fails ``renew``/``commit_round``
  with :class:`LeaseLost` because the stored token no longer matches.
* **Compare-and-set.** :meth:`Leases.commit_round` updates a round only if both its stored
  ``state`` and ``rev`` are what the caller read, bumps ``rev`` and ``updated_at`` in the same
  statement, and refuses terminal rounds (immutable). With a lease given, the lease check runs
  in the same transaction first, so a holder that lost its lease writes nothing.

Seams for later issues: #21 creates rounds and drives the state machine through
:meth:`Leases.commit_round`; #22 and #23 hold ``round:<id>`` leases around launch and finalize
with a :class:`Heartbeat` whose ``on_lost`` cancels the call in flight; #24 steals after
expiry through :meth:`Leases.acquire`. Process start times are read from ``/proc`` (Linux);
macOS reports :data:`UNVERIFIED_START` and relies on the expiry (macOS check: issue #38).
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from .sanitize import is_valid_id
from .store import (
    RefNotFound,
    Store,
    StoreCorrupt,
    StoreError,
    StoreInputError,
    format_utc,
)

LEASE_TTL_SECONDS: Final = 300.0
HEARTBEAT_SECONDS: Final = 60.0
UNVERIFIED_START: Final = "unverified"
TERMINAL_ROUND_STATES: Final = ("posted", "failed", "rejected", "closed")

_NAME_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:#@/+=-]{0,199}")
_TOKEN_RE: Final = re.compile(r"([0-9]{1,15})\.([0-9a-f]{32}|released)")
_TS_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
# Columns a CAS commit never sets: identity, the CAS counter and the stamp it maintains.
_PROTECTED_ROUND_COLUMNS: Final = frozenset(
    {"id", "item_id", "n", "rev", "created_at", "updated_at"}
)
# Columns of ``approvals`` a commit sets (the identity, ``rev`` and ``updated_at`` are its own).
# A write always carries all of them, so the statements below are constants.
_APPROVAL_COLUMNS: Final = (
    "state", "uncertain", "attempts", "call_started_at", "actor", "head_sha", "base_ref",
    "plan_sha256", "error", "result", "started_at", "approved_at",
)  # fmt: skip
_APPROVAL_INSERT: Final = (
    "INSERT INTO approvals (round_id, item_id, state, uncertain, attempts, call_started_at, actor,"
    " head_sha, base_ref, plan_sha256, error, result, started_at, approved_at, rev, updated_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)"
)
_APPROVAL_UPDATE: Final = (
    "UPDATE approvals SET state = ?, uncertain = ?, attempts = ?, call_started_at = ?, actor = ?,"
    " head_sha = ?, base_ref = ?, plan_sha256 = ?, error = ?, result = ?, started_at = ?,"
    " approved_at = ?, rev = rev + 1, updated_at = ? WHERE round_id = ? AND rev = ?"
)
_SQLITE_KEY_VIOLATIONS: Final = frozenset({1555, 2067})  # PRIMARYKEY, UNIQUE
_MAX_JOIN_SECONDS: Final = 10.0
_FUTURE_GRACE_SECONDS: Final = 5.0
MAX_TTL_SECONDS: Final = 86400.0
_MAX_PID: Final = 2**31 - 1  # pid_t is a signed 32-bit integer
_INT64_MIN: Final = -(2**63)
_INT64_MAX: Final = 2**63 - 1


# --- errors ----------------------------------------------------------------------------


class LeaseError(StoreError):
    """A refusal about a lease or a compare-and-set (exit 20); never ``store_busy``."""

    exit_code = 20
    code = "refused"
    reason = "lease_error"


class LeaseHeld(LeaseError):
    """The lease is held by a live holder and has not expired (taking it never waits)."""

    reason = "lease_held"


class LeaseLost(LeaseError):
    """The caller's lease was taken over, released or aged out locally: write nothing more."""

    reason = "lease_lost"


class CasLost(LeaseError):
    """A round's stored state or rev is not what the caller read (or the round is terminal).

    ``details``: ``round_id``, ``state`` and ``rev`` as stored now, ``terminal``.
    """

    reason = "cas_lost"


# --- clocks and process identity -------------------------------------------------------


def _default_monotonic() -> float:
    """Monotonic seconds that keep counting while the machine sleeps where the OS offers it.

    ``time.monotonic`` stops during suspend on Linux, so a holder that slept past its expiry
    would still believe it holds the lease; ``CLOCK_BOOTTIME`` counts the suspended time.
    """
    boottime = getattr(time, "CLOCK_BOOTTIME", None)
    if boottime is not None:
        return time.clock_gettime(boottime)
    return time.monotonic()


@dataclass(frozen=True)
class Clock:
    """Wall-clock UTC (persisted values only) and a monotonic clock (local reasoning)."""

    wall: Callable[[], datetime] = lambda: datetime.now(UTC)
    monotonic: Callable[[], float] = _default_monotonic


SYSTEM_CLOCK: Final = Clock()


@dataclass(frozen=True)
class Identity:
    """Who a holder is: pid plus start-time string (``linux:<boot id>:<ticks>``)."""

    pid: int
    start: str


class Platform(Protocol):
    def identity(self) -> Identity: ...

    def is_alive(self, pid: int, start: str) -> bool: ...


def _proc_stat(pid: int) -> tuple[str, str] | None:
    """``(state, starttime)`` from ``/proc/<pid>/stat``; None if no such process or no /proc."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    # The command name (field 2) is in parentheses and may contain anything: split after the
    # last ")". Remaining fields start at field 3 (state); starttime is field 22.
    rest = text.rpartition(")")[2].split()
    if len(rest) < 20:
        return None
    return rest[0], rest[19]


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None


class SystemPlatform:
    """The real process table (Linux ``/proc``; elsewhere start times are unverifiable)."""

    def _start_of(self, pid: int) -> str:
        boot = _boot_id()
        stat = _proc_stat(pid)
        if boot is None or stat is None:
            return UNVERIFIED_START
        return f"linux:{boot}:{stat[1]}"

    def identity(self) -> Identity:
        pid = os.getpid()  # read every call: a forked child is a different holder
        return Identity(pid=pid, start=self._start_of(pid))

    def is_alive(self, pid: int, start: str) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # exists, owned by someone else
        except (OSError, OverflowError):  # a pid no process can have is not alive
            return False
        stat = _proc_stat(pid)
        if stat is not None and stat[0] in ("Z", "X", "x"):
            return False  # a zombie (killed, not yet reaped) holds nothing
        if start == UNVERIFIED_START or not start.startswith("linux:"):
            return True
        now = self._start_of(pid)
        return now == UNVERIFIED_START or now == start  # a different start is pid reuse


# --- lease handle ----------------------------------------------------------------------


@dataclass
class Lease:
    """A lease this process holds. ``local_renewed`` is the monotonic stamp of the last renewal."""

    name: str
    token: str
    fence: int
    ttl: float
    pid: int
    start: str
    local_renewed: float = field(default=0.0)

    def local_age(self, clock: Clock) -> float:
        return clock.monotonic() - self.local_renewed

    def local_expired(self, clock: Clock) -> bool:
        return self.local_age(clock) >= self.ttl


@dataclass(frozen=True)
class LeaseInfo:
    """A read-only view of a stored lease."""

    name: str
    held: bool
    fence: int
    holder_pid: int
    holder_start: str
    expires_at: str


def check_lease_name(name: object) -> str:
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise StoreInputError("lease name must be 1-200 characters of [A-Za-z0-9._:#@/+=-]")
    return name


def round_lease_name(round_id: str) -> str:
    """The lease name of a round: ``round:<round id>``."""
    if not is_valid_id("round_id", round_id):
        raise StoreInputError("round id is not a valid identifier")
    return f"round:{round_id}"


def _check_encodable(value: str, what: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:  # a lone surrogate cannot be stored
        raise StoreInputError(f"{what} is not valid UTF-8 text") from error


def _parse_ts(value: object, what: str) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.strptime(value, _TS_FORMAT).replace(tzinfo=UTC)
        except ValueError:
            pass
    raise StoreCorrupt(f"leases.{what} is not a UTC timestamp", reason="lease_row_invalid")


def _parse_fence(token: object) -> int:
    match = _TOKEN_RE.fullmatch(token) if isinstance(token, str) else None
    if match is None:
        raise StoreCorrupt("leases.token is malformed", reason="lease_row_invalid")
    return int(match.group(1))


@dataclass(frozen=True)
class _Row:
    name: str
    pid: int
    start: str
    token: str
    fence: int
    released: bool
    expires_stored: str
    expires: datetime


_SELECT: Final = (
    "SELECT name, holder_pid, holder_start, token, renewed_at, expires_at"
    " FROM leases WHERE name = ?"
)


class Leases:
    """Lease and compare-and-set operations on one open :class:`Store` connection.

    One instance per connection (SQLite connections are not shared between threads: a
    :class:`Heartbeat` thread opens its own store and ``Leases``).
    """

    def __init__(
        self,
        store: Store,
        *,
        clock: Clock = SYSTEM_CLOCK,
        platform: Platform | None = None,
        ttl: float = LEASE_TTL_SECONDS,
    ) -> None:
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, (int, float))
            or not math.isfinite(ttl)
            or not 0 < ttl <= MAX_TTL_SECONDS
        ):
            raise StoreInputError(f"ttl must be above 0 and at most {MAX_TTL_SECONDS:.0f} seconds")
        self.store = store
        self.clock = clock
        self.platform: Platform = platform or SystemPlatform()
        self.ttl = float(ttl)

    # -- helpers ---------------------------------------------------------------------

    def _now(self) -> datetime:
        moment = self.clock.wall()
        if moment.tzinfo is None:
            raise StoreInputError("the wall clock must return an aware datetime")
        return moment.astimezone(UTC)

    def _read(self, name: str) -> _Row | None:
        found = self.store.conn.execute(_SELECT, (name,)).fetchone()
        if found is None:
            return None
        _name, pid, start, token, renewed, expires = found
        fence = _parse_fence(token)
        _parse_ts(renewed, "renewed_at")
        if not isinstance(pid, int) or not 0 <= pid <= _MAX_PID or not isinstance(start, str):
            raise StoreCorrupt("leases holder columns are malformed", reason="lease_row_invalid")
        return _Row(
            name=name,
            pid=pid,
            start=start,
            token=token,
            fence=fence,
            released=pid == 0 or token.endswith(".released"),
            expires_stored=expires,
            expires=_parse_ts(expires, "expires_at"),
        )

    def _is_free(self, row: _Row, now: datetime) -> bool:
        """Released, expired or holder dead."""
        if row.released or row.expires <= now:
            return True
        return not self.platform.is_alive(row.pid, row.start)

    def _looks_from_the_future(self, row: _Row, now: datetime) -> bool:
        """An expiry further ahead than any renewal could have set it (clock step, bad row)."""
        return row.expires > now + timedelta(seconds=self.ttl + _FUTURE_GRACE_SECONDS)

    # -- operations ------------------------------------------------------------------

    def inspect(self, name: str) -> LeaseInfo | None:
        """Read-only: who holds ``name`` and whether the lease is live. Never changes it."""
        check_lease_name(name)
        row = self._read(name)
        if row is None:
            return None
        return LeaseInfo(
            name=name,
            held=not self._is_free(row, self._now()),
            fence=row.fence,
            holder_pid=row.pid,
            holder_start=row.start,
            expires_at=row.expires_stored,
        )

    def acquire(self, name: str) -> Lease:
        """Take ``name`` or raise :class:`LeaseHeld` at once; a free lease is stolen atomically.

        Not re-entrant: the holder itself calling again gets :class:`LeaseHeld`.
        """
        check_lease_name(name)
        who = self.platform.identity()
        local = self.clock.monotonic()  # before the transaction: never later than persisted
        held: LeaseHeld | None = None
        with self.store.transaction():
            now = self._now()
            row = self._read(name)
            expires = format_utc(now + timedelta(seconds=self.ttl))
            stamp = format_utc(now)
            if row is None:
                fence, old_token = 1, None
            elif not self._is_free(row, now):
                if self._looks_from_the_future(row, now):
                    self.store.conn.execute(
                        "UPDATE leases SET renewed_at = ?, expires_at = ?"
                        " WHERE name = ? AND token = ?",
                        (stamp, expires, name, row.token),
                    )
                    row = self._read(name)
                    assert row is not None
                held = LeaseHeld(
                    f"lease {name} is held by pid {row.pid}",
                    details={
                        "name": name,
                        "holder_pid": row.pid,
                        "expires_at": row.expires_stored,
                        "fence": row.fence,
                    },
                )
                fence, old_token = row.fence, row.token
            else:
                fence, old_token = row.fence + 1, row.token
            token = f"{fence}.{os.urandom(16).hex()}"
            if held is not None:
                pass  # commit any normalization above, then refuse below
            elif old_token is None:
                try:
                    self.store.conn.execute(
                        "INSERT INTO leases (name, holder_pid, holder_start, token, acquired_at,"
                        " renewed_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (name, who.pid, who.start, token, stamp, stamp, expires),
                    )
                except sqlite3.IntegrityError as error:
                    raise LeaseHeld(
                        f"lease {name} was taken first", details={"name": name}
                    ) from error
            else:
                cur = self.store.conn.execute(
                    "UPDATE leases SET holder_pid = ?, holder_start = ?, token = ?,"
                    " acquired_at = ?, renewed_at = ?, expires_at = ? WHERE name = ? AND token = ?",
                    (who.pid, who.start, token, stamp, stamp, expires, name, old_token),
                )
                if cur.rowcount != 1:
                    raise LeaseHeld(f"lease {name} was taken first", details={"name": name})
        if held is not None:
            raise held
        return Lease(
            name=name,
            token=token,
            fence=fence,
            ttl=self.ttl,
            pid=who.pid,
            start=who.start,
            local_renewed=local,
        )

    def renew(self, lease: Lease) -> None:
        """Push the expiry to ``now + ttl``; :class:`LeaseLost` if the token no longer matches.

        Succeeds even past the expiry as long as nobody took the lease meanwhile (the stored
        token is the truth); a failed renewal changes nothing and leaves the local stamp alone.
        """
        local = self.clock.monotonic()
        with self.store.transaction():
            now = self._now()
            cur = self.store.conn.execute(
                "UPDATE leases SET renewed_at = ?, expires_at = ? WHERE name = ? AND token = ?",
                (
                    format_utc(now),
                    format_utc(now + timedelta(seconds=self.ttl)),
                    lease.name,
                    lease.token,
                ),
            )
            if cur.rowcount != 1:
                raise LeaseLost(
                    f"lease {lease.name} (fence {lease.fence}) is no longer ours",
                    details={"name": lease.name, "fence": lease.fence},
                )
        lease.local_renewed = local

    def ensure_held(self, lease: Lease) -> None:
        """Raise :class:`LeaseLost` unless the lease is fresh locally and still ours stored."""
        if lease.local_expired(self.clock):
            raise self._aged_out(lease)
        row = self.store.conn.execute(
            "SELECT token FROM leases WHERE name = ?", (lease.name,)
        ).fetchone()
        if row is None or row[0] != lease.token:
            raise self._lost(lease)

    def release(self, lease: Lease) -> bool:
        """Free the lease if it is still ours (True); False if it was already taken or freed.

        Never raises for a lost lease, so it is safe in ``finally``. The row stays (pid 0) so
        the fence keeps growing.
        """
        with self.store.transaction():
            now = format_utc(self._now())
            cur = self.store.conn.execute(
                "UPDATE leases SET holder_pid = 0, holder_start = '', token = ?,"
                " renewed_at = ?, expires_at = ? WHERE name = ? AND token = ?",
                (f"{lease.fence}.released", now, now, lease.name, lease.token),
            )
            return cur.rowcount == 1

    @staticmethod
    def _lost(lease: Lease) -> LeaseLost:
        return LeaseLost(
            f"lease {lease.name} (fence {lease.fence}) is no longer ours",
            details={"name": lease.name, "fence": lease.fence},
        )

    @staticmethod
    def _aged_out(lease: Lease) -> LeaseLost:
        return LeaseLost(
            f"lease {lease.name} (fence {lease.fence}) was not renewed within its ttl",
            details={"name": lease.name, "fence": lease.fence, "local": True},
        )

    # -- compare-and-set --------------------------------------------------------------

    def commit_round(
        self,
        round_id: str,
        *,
        expected_rev: int,
        expected_state: str,
        updates: Mapping[str, str | int | None],
        lease: Lease | None = None,
    ) -> int:
        """Apply ``updates`` to a round iff its ``state`` and ``rev`` are still as read.

        Returns the new ``rev`` (``expected_rev + 1``). ``updates`` names ``rounds`` columns
        (``state`` included; never ``id``, ``item_id``, ``n``, ``rev``, ``created_at`` or
        ``updated_at``) with ``str``/``int``/``None`` values; ``rev`` and ``updated_at`` are
        set here. Raises :class:`CasLost` (details: stored ``state``/``rev``, ``terminal``)
        when the round moved or is terminal, :class:`RefNotFound` for a missing round,
        :class:`LeaseLost` when ``lease`` is given and not held (checked first, in the same
        transaction), :class:`StoreInputError` for bad arguments or a violated column
        constraint (the transaction rolls back, ``rev`` unchanged).

        A caller that has no lease (a human action on a round nobody holds) passes none.
        """
        if not is_valid_id("round_id", round_id):
            raise StoreInputError("round id is not a valid identifier")
        if type(expected_rev) is not int or not 0 <= expected_rev < _INT64_MAX:
            raise StoreInputError("expected_rev must be a non-negative 63-bit integer")
        if not isinstance(expected_state, str) or not expected_state:
            raise StoreInputError("expected_state must be a non-empty string")
        _check_encodable(expected_state, "expected_state")
        columns = self._checked_updates(updates)
        sets = ", ".join(f'"{c}" = ?' for c in columns)
        placeholders = ", ".join("?" for _ in TERMINAL_ROUND_STATES)
        sql = (
            f"UPDATE rounds SET {sets}, rev = rev + 1, updated_at = ?"
            f" WHERE id = ? AND rev = ? AND state = ? AND state NOT IN ({placeholders})"
        )
        conn = self.store.conn
        with self.store.transaction():
            if lease is not None:
                if lease.local_expired(self.clock):
                    raise self._aged_out(lease)
                held = conn.execute(
                    "SELECT 1 FROM leases WHERE name = ? AND token = ?", (lease.name, lease.token)
                ).fetchone()
                if held is None:
                    raise self._lost(lease)
            args: list[Any] = [updates[c] for c in columns]
            args += [format_utc(self._now()), round_id, expected_rev, expected_state]
            args += TERMINAL_ROUND_STATES
            try:
                cur = conn.execute(sql, args)
            except sqlite3.IntegrityError as error:
                raise StoreInputError(f"update violates a rounds constraint: {error}") from error
            except (sqlite3.DataError, OverflowError) as error:
                raise StoreInputError(f"update value out of range: {error}") from error
            if cur.rowcount == 1:
                return expected_rev + 1
            now_row = conn.execute(
                "SELECT state, rev FROM rounds WHERE id = ?", (round_id,)
            ).fetchone()
            if now_row is None:
                raise RefNotFound(f"no round {round_id}")
            raise CasLost(
                f"round {round_id} is at {now_row[0]!r} rev {now_row[1]}, not the state read",
                details={
                    "round_id": round_id,
                    "state": now_row[0],
                    "rev": now_row[1],
                    "terminal": now_row[0] in TERMINAL_ROUND_STATES,
                },
            )

    def commit_approval(
        self,
        round_id: str,
        *,
        expected_rev: int | None,
        values: Mapping[str, str | int | None],
        lease: Lease,
    ) -> int:
        """Insert (``expected_rev`` None) or update the round's approval record iff its ``rev``
        is still as read; returns the new ``rev``. The lease check and the write are one
        transaction, so a holder that lost its lease writes nothing. The round itself is never
        changed; it must be ``posted`` (an approval of anything else is refused as a lost
        compare-and-set). ``values`` names every settable ``approvals`` column (the caller merges
        its change into the record it read)."""
        if not is_valid_id("round_id", round_id):
            raise StoreInputError("round id is not a valid identifier")
        if expected_rev is not None and (
            type(expected_rev) is not int or not 0 <= expected_rev < _INT64_MAX
        ):
            raise StoreInputError("expected_rev must be a non-negative 63-bit integer")
        if not isinstance(values, Mapping) or set(values) != set(_APPROVAL_COLUMNS):
            raise StoreInputError("values must name every settable approvals column")
        for column, value in values.items():
            if value is not None and type(value) not in (str, int):
                raise StoreInputError(f"value for {column} must be a str, an int or None")
            if isinstance(value, str):
                _check_encodable(value, f"value for {column}")
            elif isinstance(value, int) and not _INT64_MIN <= value <= _INT64_MAX:
                raise StoreInputError(f"value for {column} is outside the signed 64-bit range")
        conn = self.store.conn
        with self.store.transaction():
            if lease.local_expired(self.clock):
                raise self._aged_out(lease)
            held = conn.execute(
                "SELECT 1 FROM leases WHERE name = ? AND token = ?", (lease.name, lease.token)
            ).fetchone()
            if held is None:
                raise self._lost(lease)
            rnd = conn.execute(
                "SELECT item_id, state FROM rounds WHERE id = ?", (round_id,)
            ).fetchone()
            if rnd is None:
                raise RefNotFound(f"no round {round_id}")
            if rnd[1] != "posted":
                raise CasLost(
                    f"round {round_id} is {rnd[1]!r}, not posted",
                    details={"round_id": round_id, "state": rnd[1], "terminal": True},
                )
            stamp = format_utc(self._now())
            row_values = [values[c] for c in _APPROVAL_COLUMNS]
            try:
                if expected_rev is None:
                    conn.execute(_APPROVAL_INSERT, [round_id, rnd[0], *row_values, stamp])
                    return 0
                cur = conn.execute(_APPROVAL_UPDATE, [*row_values, stamp, round_id, expected_rev])
                if cur.rowcount == 1:
                    return expected_rev + 1
            except sqlite3.IntegrityError as error:
                # a second insert for the round is a lost compare-and-set; any other constraint
                # (a CHECK, a NOT NULL) is a bad write and is never mistaken for one
                if getattr(error, "sqlite_errorcode", 0) not in _SQLITE_KEY_VIOLATIONS:
                    raise StoreInputError(
                        f"write violates an approvals constraint: {error}"
                    ) from error
            except (sqlite3.DataError, OverflowError) as error:
                raise StoreInputError(f"write value out of range: {error}") from error
            now_row = conn.execute(
                "SELECT state, rev FROM approvals WHERE round_id = ?", (round_id,)
            ).fetchone()
            raise CasLost(
                f"the approval of {round_id} is not at the revision read",
                details={
                    "round_id": round_id,
                    "state": None if now_row is None else now_row[0],
                    "rev": None if now_row is None else now_row[1],
                    "terminal": False,
                },
            )

    def _checked_updates(self, updates: Mapping[str, str | int | None]) -> list[str]:
        if not isinstance(updates, Mapping) or not updates:
            raise StoreInputError("updates must be a non-empty mapping of column to value")
        known = {
            r[1] for r in self.store.conn.execute("PRAGMA table_info(rounds)")
        } - _PROTECTED_ROUND_COLUMNS
        columns: list[str] = []
        for column, value in updates.items():
            if not isinstance(column, str) or column not in known:
                raise StoreInputError(f"{column!r} is not an updatable rounds column")
            if value is not None and type(value) not in (str, int):
                raise StoreInputError(f"value for {column} must be a str, an int or None")
            if isinstance(value, str):
                _check_encodable(value, f"value for {column}")
            elif isinstance(value, int) and not _INT64_MIN <= value <= _INT64_MAX:
                raise StoreInputError(f"value for {column} is outside the signed 64-bit range")
            columns.append(column)
        return columns


# --- heartbeat -------------------------------------------------------------------------


class Heartbeat:
    """Renews one lease every ``interval`` seconds from a daemon thread.

    ``open_leases`` is called in the thread (SQLite connections belong to one thread) and
    returns that thread's :class:`Leases`; ``close_when_done`` closes its store at the end.
    On :class:`LeaseLost` (taken over) it sets :attr:`lost`, stores :attr:`error`, calls
    ``on_lost`` once and stops: the holder must then stop at once and write nothing more.
    A transient store failure (busy, I/O) is retried at the next tick, but once the lease's
    local monotonic age reaches its ``ttl`` the heartbeat declares it lost itself. Any other
    failure of the loop (including the wait) counts as a loss too.

    ``interval`` must be finite, above 0 and at most half the lease's ``ttl`` (so one missed
    beat still leaves time to renew). Stop the heartbeat
    *before* releasing the lease: once :meth:`stop` was called a beat never reports a loss and
    never calls ``on_lost``, so a beat racing the end of the work cannot cancel a finished
    call. An exception raised by ``on_lost`` is contained and kept in :attr:`callback_error`.

    After :meth:`stop`, :attr:`lost`, :attr:`error` and the return value of :meth:`beat` are
    not authoritative: a takeover seen by a beat in flight is dropped, and a release followed
    by stop must not look like a loss. Callers rely on ``commit_round(lease=...)`` or
    ``ensure_held`` for the final word on whether the lease is still held.
    """

    def __init__(
        self,
        open_leases: Callable[[], Leases],
        lease: Lease,
        *,
        interval: float = HEARTBEAT_SECONDS,
        on_lost: Callable[[LeaseLost], None] | None = None,
        clock: Clock = SYSTEM_CLOCK,
        close_when_done: bool = False,
    ) -> None:
        if (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or not math.isfinite(interval)
            or not 0 < interval <= min(lease.ttl, MAX_TTL_SECONDS) / 2
        ):
            raise StoreInputError("interval must be above 0 and at most half the lease ttl")
        self._open = open_leases
        self._leases: Leases | None = None
        self.lease = lease
        self.interval = float(interval)
        self._on_lost = on_lost
        self._clock = clock
        self._close = close_when_done
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost = threading.Event()
        self.error: LeaseLost | None = None
        self.callback_error: Exception | None = None

    def beat(self) -> bool:
        """One renewal. True while the lease is (still believed) held; False once lost.

        Before :meth:`stop` only: after stop a loss is not recorded (see :meth:`_lose`), so the
        return value is then not authoritative; use ``commit_round(lease=...)``/``ensure_held``.
        """
        if self.lost.is_set():
            return False
        try:
            if self._leases is None:
                self._leases = self._open()
            self._leases.renew(self.lease)
            return True
        except LeaseLost as error:
            self._lose(error)
        except StoreError:
            if self.lease.local_expired(self._clock):
                self._lose(Leases._aged_out(self.lease))
            else:
                return True
        except Exception as error:  # a crashed heartbeat must never look healthy
            lost = Leases._aged_out(self.lease)
            lost.__cause__ = error
            self._lose(lost)
        return False

    def _lose(self, error: LeaseLost) -> None:
        if self._stop.is_set():
            # Stopped on purpose (before release): nothing is lost, nothing to cancel. This also
            # drops a takeover seen by a beat in flight; after stop() ``lost``/``error`` are not
            # authoritative, ``commit_round(lease=...)``/``ensure_held`` decide.
            return
        self.error = error
        self.lost.set()
        if self._on_lost is not None:
            try:
                self._on_lost(error)
            except Exception as callback:  # a broken callback must not kill the thread
                self.callback_error = callback

    def _run(self) -> None:
        try:
            while not self._stop.wait(self.interval):
                if not self.beat():
                    break
        except Exception as error:  # a crashed heartbeat must never look healthy
            lost = Leases._aged_out(self.lease)
            lost.__cause__ = error
            self._lose(lost)
        finally:
            if self._close and self._leases is not None:
                try:
                    self._leases.store.close()
                except Exception:  # closing must not mask the loss
                    pass

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("heartbeat already started")
        self._thread = threading.Thread(target=self._run, name="lease-heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop and join (bounded); safe to call repeatedly and from ``on_lost``."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_MAX_JOIN_SECONDS)
