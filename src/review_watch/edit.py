"""``edit``: store a human's change to a draft as a new revision (issue #30).

Flow: usage checks, id resolution (10, 21), human-only (13), state preconditions (20), the new
draft (an editor round trip or ``--draft-file``), local checks, ``pr-comment draft check -`` on
the exact bytes that will be stored, then one transaction that re-reads the round, refuses when
it is no longer editable or its latest revision is no longer the one the edit started from, adds
the revision and sets ``revision`` and ``edited`` through a compare-and-set on the round's
``state`` and ``rev``.

Safety rules kept here:

* The draft's text is untrusted: it travels in files and on stdin only. The editor's argv is the
  words of ``$VISUAL`` / ``$EDITOR`` (split with ``shlex``, no shell) plus one random,
  absolute path in the private ``tmp/`` directory; nothing from the draft reaches argv or env.
* The edit file is created ``O_CREAT|O_EXCL|O_NOFOLLOW`` mode 0600 (``store.create_private_file``)
  and read back with ``O_NOFOLLOW``, as a regular file owned by us, capped at the revision bound.
* What is stored is the canonical re-serialization (ASCII escapes) of the checked document, so
  the bytes pr-comment checked are the bytes stored. ``draft_id``, ``anchor``, ``pr`` and
  ``schema_version`` must equal the revision the edit started from, and ``meta`` must equal
  revision 1's.
* An unchanged draft (equal after canonicalization) stores nothing.
* Anything that fails after the editor returned keeps the edit file and names its path, so a
  human's work is never lost to a refusal; a non-zero editor exit or a missing editor stores
  nothing and removes the file.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import gateway
from .command import CommandResult, Context
from .errors import MESSAGE_MAX, CliError, safe_line, to_cli_error, usage_error
from .finalize import DraftInvalid, check_draft
from .launch import ensure_jobs_dir
from .leases import Leases
from .sanitize import dumps_ascii
from .store import (
    MAX_REVISION_BYTES,
    MAX_REVISIONS_PER_ROUND,
    RefNotFound,
    Revision,
    Store,
    StoreCorrupt,
    StoreError,
    create_private_file,
)

EDITABLE_STATES: Final = ("drafted", "stale")
IDENTITY_FIELDS: Final = ("draft_id", "anchor", "pr", "schema_version")
_READ_CHUNK: Final = 1 << 16


def _canonical(value: object) -> str:
    return dumps_ascii(value, sort_keys=True, separators=(",", ":"))


def _err(
    keep: Path | None,
    code: str,
    message: str,
    *,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    **lower: Any,
) -> CliError:
    """An error; when an edit file is kept, its path is in ``details.path`` and the message."""
    out = dict(details or {})
    if keep is not None:
        out["path"] = str(keep)
        message = f"{message}; your edit is kept in {keep}"
    return CliError(code, message, reason=reason, details=out or None, **lower)


def _invalid(keep: Path | None, cause: str, text: str, **details: Any) -> CliError:
    return _err(
        keep,
        "usage",
        f"invalid draft: {text}",
        reason="invalid_draft",
        details={"cause": cause, **details},
    )


# --- the starting point ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Start:
    root: Path
    round_id: str
    pr: str
    base: Revision
    base_doc: dict[str, Any]
    first_meta: object  # ``meta`` of revision 1
    run_id: str  # meta.review_run.run_id of revision 1


def _load(raw: bytes, what: str) -> dict[str, Any]:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise StoreCorrupt(f"the stored {what} is not JSON") from None
    if not isinstance(doc, dict):
        raise StoreCorrupt(f"the stored {what} is not a JSON object")
    return doc


def _resolve(store: Store, ref: str) -> str:
    if "#" in ref:
        return store.resolve_round_ref(ref)
    item_id = store.resolve_item_ref(ref)
    row = store.conn.execute(
        "SELECT id FROM rounds WHERE item_id = ? ORDER BY n DESC LIMIT 1", (item_id,)
    ).fetchone()
    if row is None:
        raise CliError("not_found", f"item {item_id} has no round")
    return str(row[0])


def _start(ctx: Context) -> _Start:
    args = ctx.args
    with Store.open(readonly=True) as store, store.read_snapshot():
        round_id = _resolve(store, args.id)
        if not ctx.actor.startswith("human:"):
            raise CliError(
                "confirmation_required",
                "edit is human-only: run it on a terminal or pass --actor human:<name>",
                reason="human_required",
            )
        row = store.conn.execute(
            "SELECT r.state, i.pr FROM rounds r JOIN items i ON i.id = r.item_id WHERE r.id = ?",
            (round_id,),
        ).fetchone()
        if row is None:
            raise RefNotFound(f"no round {round_id}")
        state, pr = row
        if state not in EDITABLE_STATES:
            raise CliError(
                "refused",
                f"a {state} round cannot be edited",
                reason="not_editable",
                details={"state": state},
            )
        revisions = store.list_revisions(round_id)
        if not revisions:
            raise CliError("refused", "the round has no draft", reason="not_editable")
        base = revisions[-1]
        if args.base_revision is not None and args.base_revision != base.n:
            raise CliError(
                "refused",
                f"the latest revision is {base.n}, not {args.base_revision}",
                reason="revision_changed",
                details={"revision": base.n},
            )
        # Editor mode only: a --draft-file that equals the latest revision stores nothing, so a
        # full round leaves the limit to the late check (when something would be stored).
        if args.draft_file is None and len(revisions) >= MAX_REVISIONS_PER_ROUND:
            raise _invalid(
                None,
                "revision_limit",
                f"the round already has {MAX_REVISIONS_PER_ROUND} revisions",
            )
        base_doc = _load(store.get_revision(round_id, base.n), "draft")
        first = _load(store.get_revision(round_id, 1), "draft")
        meta = first.get("meta")
        review = meta.get("review_run") if isinstance(meta, dict) else None
        run_id = review.get("run_id") if isinstance(review, dict) else None
        if not isinstance(run_id, str):
            raise StoreCorrupt("the stored draft has no meta.review_run.run_id")
        return _Start(store.root, round_id, str(pr), base, base_doc, meta, run_id)


# --- the new draft ---------------------------------------------------------------------------


def _read_regular(path: str | Path, *, nofollow: bool, own: bool) -> bytes:
    """At most ``MAX_REVISION_BYTES + 1`` bytes of a regular file (one more than allowed, so the
    caller can tell it is too large). Never blocks on a FIFO and never follows a final symlink
    when ``nofollow``."""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
    if nofollow:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (own and info.st_uid != os.geteuid()):
            raise OSError("not a regular file of ours")
        return _read_capped(lambda n: os.read(fd, n))
    finally:
        os.close(fd)


def _read_capped(read: Any) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total <= MAX_REVISION_BYTES:
        piece = read(min(_READ_CHUNK, MAX_REVISION_BYTES + 1 - total))
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
    return b"".join(chunks)


def _read_draft_file(spec: str) -> bytes:
    try:
        if spec == "-":
            return _read_capped(lambda n: sys.stdin.buffer.read(n))
        return _read_regular(spec, nofollow=False, own=False)
    except (OSError, ValueError) as error:
        raise usage_error("cannot read the draft", reason="usage", cause="unreadable") from error


def _editor_words() -> list[str]:
    for name in ("VISUAL", "EDITOR"):
        value = os.environ.get(name, "")
        if not value.strip():
            continue
        try:
            words = shlex.split(value)
        except ValueError:
            raise usage_error(f"${name} cannot be split into words") from None
        if words:
            return words
    raise CliError(
        "tool_missing",
        "no editor: set VISUAL or EDITOR",
        reason="tool_missing",
        details={"tool": "editor"},
    )


def _unlink(path: Path | None) -> None:
    if path is not None:
        try:
            os.unlink(path)
        except OSError:
            pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _round_trip(start: _Start) -> tuple[bytes, Path]:
    """The editor on a private file holding the latest revision; returns what the file holds
    after a zero exit and its path (kept or removed by the caller). Nothing else survives: a
    missing editor, a spawn failure and a non-zero exit remove the file and raise."""
    words = _editor_words()
    shown = dumps_ascii(start.base_doc, indent=2) + "\n"
    fd, path = create_private_file(start.root, prefix="edit-", suffix=".json")
    try:
        _write_all(fd, shown.encode("ascii"))
    except BaseException:
        os.close(fd)
        _unlink(path)
        raise
    os.close(fd)
    try:
        result = gateway.editor(words, path)
    except gateway.GatewayRefusal as error:
        _unlink(path)
        raise usage_error(f"the editor command is refused: {error}") from None
    except BaseException:
        _unlink(path)
        raise
    if result.outcome is gateway.Outcome.NOT_FOUND:
        _unlink(path)
        raise CliError(
            "tool_missing",
            "the editor is not installed or not on PATH",
            reason="tool_missing",
            details={"tool": "editor"},
        )
    if result.outcome is not gateway.Outcome.EXITED:
        _unlink(path)
        detail = f": {safe_line(result.detail, 200)}" if result.detail else ""
        raise CliError(
            "failed", f"the editor could not be started{detail}", details={"tool": "editor"}
        )
    if result.returncode != 0:
        _unlink(path)
        raise CliError(
            "failed",
            f"the editor exited with status {result.returncode}; nothing was stored",
            details={"tool": "editor", "exit_code": result.returncode},
        )
    try:
        return _read_regular(path, nofollow=True, own=True), path
    except OSError:
        raise _invalid(
            path if path.exists() else None, "unreadable", "the edit file cannot be read back"
        ) from None


# --- checks ----------------------------------------------------------------------------------


def _validate(start: _Start, raw: bytes, keep: Path | None) -> dict[str, Any]:
    """The edited document: a valid draft for this round whose identity fields and ``meta`` are
    those of the revisions it descends from."""
    if len(raw) > MAX_REVISION_BYTES:
        raise _invalid(keep, "revision_too_large", "the draft is over 8 MiB")
    base = start.base_doc
    run = {
        "draft_id": base.get("draft_id"),
        "pr": start.pr,
        "anchor": base.get("anchor"),
        "run_id": start.run_id,
    }
    try:
        doc, _meta = check_draft(raw, run, start.pr)
    except DraftInvalid as error:
        raise _invalid(keep, "draft_invalid", f"{error.detail}", check=error.detail) from None
    for key in IDENTITY_FIELDS:
        if (key in doc) != (key in base) or _canonical(doc.get(key)) != _canonical(base.get(key)):
            raise _invalid(keep, "identity_field_changed", f"{key} cannot be edited", key=key)
    if _canonical(doc.get("meta")) != _canonical(start.first_meta):
        raise _invalid(keep, "identity_field_changed", "meta cannot be edited", key="meta")
    return doc


def _pr_comment_check(ctx: Context, start: _Start, canon: bytes, keep: Path | None) -> None:
    """``pr-comment draft check -`` on the bytes about to be stored; anything but a clean
    ``valid: true`` for this draft id fails closed."""
    jobs = start.root / "jobs"
    ensure_jobs_dir(jobs)
    try:
        res = gateway.pr_comment(
            tuple(ctx.config.settings.pr_comment_cmd),
            ["draft", "check", "-", "--json"],
            stdin=canon,
            cwd=jobs,
        )
    except gateway.GatewayRefusal:
        raise _err(keep, "failed", "the pr-comment command is refused") from None
    if res.outcome is gateway.Outcome.NOT_FOUND:
        raise _err(
            keep,
            "tool_missing",
            "pr-comment is not installed or not on PATH",
            reason="tool_missing",
            details={"tool": "pr-comment"},
        )
    verdict: Any = None
    if res.outcome is gateway.Outcome.EXITED and res.returncode in (0, 2):
        try:
            verdict = json.loads(res.stdout)
        except ValueError:
            verdict = None
    if not isinstance(verdict, dict):
        raise _err(
            keep,
            "failed",
            "pr-comment draft check gave no usable answer; nothing was stored",
            details={"tool": "pr-comment"},
            lower_tool="pr-comment",
        )
    if res.returncode == 2 and verdict.get("valid") is False:
        raise _invalid(keep, "draft_check_failed", _first_error(verdict))
    if (
        res.returncode == 0
        and verdict.get("valid") is True
        and verdict.get("draft_id") == start.base_doc.get("draft_id")
    ):
        return
    raise _err(
        keep,
        "failed",
        "pr-comment draft check was not a clean pass; nothing was stored",
        details={"tool": "pr-comment"},
        lower_tool="pr-comment",
    )


def _first_error(verdict: dict[str, Any]) -> str:
    errors = verdict.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        pointer, message = errors[0].get("pointer"), errors[0].get("message")
        if isinstance(pointer, str) and isinstance(message, str):
            return safe_line(f"pr-comment: {pointer or '(document)'}: {message}", 300)
    return "pr-comment rejected the draft"


# --- the store step --------------------------------------------------------------------------


def _store_revision(start: _Start, canon: bytes, actor: str, keep: Path | None) -> Revision:
    with Store.open(start.root) as store, store.transaction():
        row = store.conn.execute(
            "SELECT state, rev FROM rounds WHERE id = ?", (start.round_id,)
        ).fetchone()
        if row is None:
            raise RefNotFound(f"no round {start.round_id}")
        state, rev = row
        # ``rev`` is read here, inside the transaction that commits, so the compare-and-set below
        # cannot lose to a bump during the edit (a state change between editable states is
        # tolerated); the protection against a racing edit is the revision-count check below.
        if state not in EDITABLE_STATES:
            raise _err(
                keep,
                "refused",
                f"the round is {state} now and cannot be edited",
                reason="not_editable",
                details={"state": state},
            )
        revisions = store.list_revisions(start.round_id)
        latest = revisions[-1].n if revisions else 0
        if latest != start.base.n:
            raise _err(
                keep,
                "refused",
                f"revision {latest} was stored while this edit was open (it started from"
                f" {start.base.n})",
                reason="revision_changed",
                details={"revision": latest},
            )
        stored = store.add_revision(start.round_id, "edit", canon, author=actor)
        Leases(store).commit_round(
            start.round_id,
            expected_rev=rev,
            expected_state=state,
            updates={"revision": stored.n, "edited": 1},
        )
        return stored


# --- the command -----------------------------------------------------------------------------


def edit_command(ctx: Context) -> CommandResult:
    args = ctx.args
    if args.draft_file is None and not ctx.stdin_tty:
        raise usage_error("edit without --draft-file needs a terminal for the editor")
    if args.draft_file == "-" and ctx.stdin_tty:
        raise usage_error("--draft-file - reads stdin, which is a terminal")
    start = _start(ctx)
    if args.draft_file is not None:
        return _finish(ctx, start, _read_draft_file(args.draft_file), None)
    raw, keep = _round_trip(start)
    try:
        return _finish(ctx, start, raw, keep)
    except (CliError, StoreError) as error:
        raise _with_path(error, keep) from None
    except BaseException:
        if keep.exists():
            print(f"edit kept at {keep}", file=sys.stderr)
        raise


def _with_path(error: CliError | StoreError, keep: Path) -> CliError:
    """``error`` as a CliError that names the kept edit file (code, reason and exit unchanged)."""
    out = error if isinstance(error, CliError) else to_cli_error(error)
    if "path" not in out.details:
        out.details["path"] = str(keep)
        suffix = f"; your edit is kept in {keep}"
        head = safe_line(out.message, MESSAGE_MAX - len(suffix))
        out.message = safe_line(f"{head}{suffix}", MESSAGE_MAX)
    return out


def _finish(ctx: Context, start: _Start, raw: bytes, keep: Path | None) -> CommandResult:
    doc = _validate(start, raw, keep)
    if _canonical(doc) == _canonical(start.base_doc):
        _unlink(keep)
        base = start.base
        return CommandResult(
            {
                "round": start.round_id,
                "revision": base.n,
                "changed": False,
                "sha256": base.sha256,
                "size": base.size,
            },
            [
                f"{start.round_id}: the draft is unchanged; nothing was stored"
                + (
                    " (if you changed it, the editor must wait until the file is closed: use its"
                    " wait flag, for example --wait)"
                    if keep is not None
                    else ""
                )
            ],
        )
    canon = (dumps_ascii(doc, indent=2) + "\n").encode("ascii")
    if len(canon) > MAX_REVISION_BYTES:
        raise _invalid(keep, "revision_too_large", "the draft is over 8 MiB")
    _pr_comment_check(ctx, start, canon, keep)
    stored = _store_revision(start, canon, ctx.actor, keep)
    _unlink(keep)
    return CommandResult(
        {
            "round": start.round_id,
            "revision": stored.n,
            "changed": True,
            "sha256": stored.sha256,
            "size": stored.size,
        },
        [f"{start.round_id}: stored revision {stored.n} ({stored.size} bytes)"],
    )
