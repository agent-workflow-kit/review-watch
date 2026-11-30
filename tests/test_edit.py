"""``edit`` (#30): revisions with hashes, the editor round trip with a scripted fake editor, the
identity-field refusals and the compare-and-set store step, through the real CLI, the fake
pr-comment (a real process) and a fake editor behind the gateway's backend seam."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import cli, gateway
from review_watch.gateway import Call, Outcome, Result
from review_watch.store import MAX_REVISION_BYTES, Store
from tests import fakes_review_run as fr
from tests.faketools import Toolbox
from tests.finalize_harness import FEnv, make_fenv, run_obj
from tests.pollharness import Cli
from tests.schema_helpers import assert_valid

Editor = Callable[[Path], int]


class World:
    def __init__(self, e: FEnv, item: str, rid: str, capsys: pytest.CaptureFixture[str]) -> None:
        self.e, self.item, self.rid = e, item, rid
        self.cli = Cli(capsys, e.config)
        self.editor: Editor = lambda path: 0
        self.editor_calls: list[Call] = []

    def rev1(self) -> dict[str, Any]:
        with Store.open(self.e.root) as s:
            doc: dict[str, Any] = json.loads(s.get_revision(self.rid, 1))
        return doc

    def revisions(self) -> list[Any]:
        with Store.open(self.e.root) as s:
            return s.list_revisions(self.rid)

    def row(self) -> dict[str, Any]:
        with Store.open(self.e.root) as s:
            cur = s.conn.execute("SELECT * FROM rounds WHERE id = ?", (self.rid,))
            names = [d[0] for d in cur.description]
            return dict(zip(names, cur.fetchone(), strict=True))

    def sql(self, text: str, *args: Any) -> None:
        with Store.open(self.e.root) as s:
            s.conn.execute(text, args)

    def file(self, tmp: Path, doc: Any, name: str = "new.json") -> Path:
        path = tmp / name
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        return path

    def edit(self, *argv: str, actor: str | None = "human:me") -> tuple[int, dict[str, Any]]:
        extra = ["--actor", actor] if actor else []
        code, out, _ = self.cli("edit", self.rid, *argv, *extra, "--json")
        return code, json.loads(out)

    def edit_tty(self, *argv: str) -> tuple[int, dict[str, Any]]:
        return self.edit(*argv)


@pytest.fixture
def world(
    tmp_path: Path,
    fake_tools: Toolbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[World]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    e = make_fenv(tmp_path, fake_tools, rr=fr.world())
    item, rid = e.running(run_obj("x", state="running"))
    e.rr.set_scenario(fr.world([run_obj(item, state="done")]))
    assert e.fin.finalize(rid).outcome == "drafted"
    w = World(e, item, rid, capsys)

    real = gateway._spawn

    def backend(call: Call) -> Result:
        if not call.interactive:
            return real(call)
        w.editor_calls.append(call)
        code = w.editor(Path(call.argv[-1]))
        return Result(call.argv, Outcome.EXITED, code)

    with gateway.use_backend(backend):
        yield w
    e.db.close()


@pytest.fixture
def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "stdin_is_tty", lambda: True)


def changed(doc: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {**doc, **kw}


def reason(out: dict[str, Any]) -> tuple[str, str | None]:
    return out["error"]["code"], out["error"].get("reason")


# --- --draft-file ----------------------------------------------------------------------------


def test_a_changed_draft_is_a_new_revision_with_hash_and_author(
    world: World, tmp_path: Path
) -> None:
    doc = changed(world.rev1(), body="a better summary")
    code, out = world.edit("--draft-file", str(world.file(tmp_path, doc)))
    assert code == 0, out
    assert_valid(out, "cli/edit")
    assert out["round"] == world.rid and out["revision"] == 2 and out["changed"] is True
    revs = world.revisions()
    assert [(r.n, r.kind, r.author) for r in revs] == [(1, "draft", None), (2, "edit", "human:me")]
    with Store.open(world.e.root) as s:
        stored = s.get_revision(world.rid, 2)
    assert out["sha256"] == hashlib.sha256(stored).hexdigest() == revs[1].sha256
    assert out["size"] == len(stored) and json.loads(stored)["body"] == "a better summary"
    stored.decode("ascii")  # ASCII escapes only
    row = world.row()
    assert row["revision"] == 2 and row["edited"] == 1 and row["state"] == "drafted"
    assert row["rev"] > 0


def test_non_ascii_text_is_stored_with_ascii_escapes(world: World, tmp_path: Path) -> None:
    body = "café ‮ bidi \x85 end"
    code, out = world.edit(
        "--draft-file", str(world.file(tmp_path, changed(world.rev1(), body=body)))
    )
    assert code == 0, out
    with Store.open(world.e.root) as s:
        stored = s.get_revision(world.rid, 2)
    assert stored.isascii() and b"\\u202e" in stored and json.loads(stored)["body"] == body


def test_an_unchanged_draft_stores_nothing(world: World, tmp_path: Path) -> None:
    doc = world.rev1()
    reordered = json.dumps(dict(reversed(list(doc.items()))), indent=4)
    code, out = world.edit("--draft-file", str(world.file(tmp_path, reordered)))
    assert code == 0 and out["changed"] is False and out["revision"] == 1
    assert_valid(out, "cli/edit")
    assert len(world.revisions()) == 1 and world.row()["edited"] == 0


def test_stdin_is_a_draft_source(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    text = json.dumps(changed(world.rev1(), body="from stdin"))

    class In:
        buffer = io.BytesIO(text.encode())

    monkeypatch.setattr("sys.stdin", In())
    code, out = world.edit("--draft-file", "-")
    assert code == 0 and out["revision"] == 2


def test_edit_then_revert_keeps_edited_true(world: World, tmp_path: Path) -> None:
    original = world.rev1()
    world.edit("--draft-file", str(world.file(tmp_path, changed(original, body="x"))))
    code, out = world.edit("--draft-file", str(world.file(tmp_path, original, "b.json")))
    assert code == 0 and out["revision"] == 3 and out["changed"] is True
    assert world.row()["edited"] == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: changed(d, draft_id="01ARZ3NDEKTSV4RRFFQ69G5FAW"),
        lambda d: changed(d, pr="github.com/acme/widgets#2"),
        lambda d: changed(d, anchor={**d["anchor"], "head_sha": "c" * 40}),
        lambda d: changed(d, anchor={**d["anchor"], "base_ref": "other"}),
        lambda d: changed(d, schema_version=2),
        lambda d: {k: v for k, v in d.items() if k != "schema_version"},
        lambda d: changed(d, meta={"review_run": {**d["meta"]["review_run"], "summary": "x"}}),
        lambda d: changed(
            d, meta={"review_run": {**d["meta"]["review_run"], "verdict": "approve"}}
        ),
        lambda d: {k: v for k, v in d.items() if k != "meta"},
    ],
    ids=[
        "draft_id",
        "pr",
        "head",
        "base_ref",
        "schema_version",
        "no_schema_version",
        "summary",
        "verdict",
        "no_meta",
    ],
)
def test_identity_fields_and_meta_are_refused(
    world: World, tmp_path: Path, mutate: Callable[[dict[str, Any]], dict[str, Any]]
) -> None:
    doc = mutate(world.rev1())
    code, out = world.edit("--draft-file", str(world.file(tmp_path, doc)))
    assert (code, *reason(out)) == (2, "usage", "invalid_draft"), out
    assert len(world.revisions()) == 1 and world.row()["edited"] == 0


def test_pr_comment_must_accept_the_draft(world: World, tmp_path: Path) -> None:
    code, out = world.edit(
        "--draft-file", str(world.file(tmp_path, changed(world.rev1(), event="bogus")))
    )
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert out["error"]["details"]["cause"] == "draft_check_failed"
    assert len(world.revisions()) == 1
    checks = [c for c in world.e.pc.calls if c.argv[1:3] == ("draft", "check")]
    assert checks  # it really asked


def test_pr_comment_missing_fails_closed(world: World, tmp_path: Path, fake_tools: Toolbox) -> None:
    fake_tools.remove("pr-comment")
    code, out = world.edit(
        "--draft-file", str(world.file(tmp_path, changed(world.rev1(), body="x")))
    )
    assert (code, *reason(out)) == (12, "tool_missing", "tool_missing")
    assert len(world.revisions()) == 1


@pytest.mark.parametrize(
    "text", ["", "not json", "[]", "null", '{"a": 1, "a": 2}', '{"x": NaN}', "\x00\xff"]
)
def test_malformed_input_is_refused(world: World, tmp_path: Path, text: str) -> None:
    code, out = world.edit("--draft-file", str(world.file(tmp_path, text)))
    assert (code, *reason(out)) == (2, "usage", "invalid_draft"), out
    assert len(world.revisions()) == 1


def test_duplicate_identity_keys_are_refused(world: World, tmp_path: Path) -> None:
    text = json.dumps(world.rev1())
    dup = text[:-1] + ', "pr": "github.com/acme/widgets#1"}'
    code, out = world.edit("--draft-file", str(world.file(tmp_path, dup)))
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")


def test_an_oversized_draft_file_is_refused(world: World, tmp_path: Path) -> None:
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (MAX_REVISION_BYTES + 10))
    code, out = world.edit("--draft-file", str(big))
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert len(world.revisions()) == 1


def test_a_missing_or_non_regular_draft_file_is_exit_2(world: World, tmp_path: Path) -> None:
    for target in (tmp_path / "nope.json", tmp_path):
        code, out = world.edit("--draft-file", str(target))
        assert code == 2 and out["error"]["code"] == "usage"


def test_non_ascii_growth_over_the_bound_is_refused(world: World, tmp_path: Path) -> None:
    body = "é" * (MAX_REVISION_BYTES // 5)  # ~1.6 MiB raw, 6 bytes each once escaped
    code, out = world.edit(
        "--draft-file", str(world.file(tmp_path, changed(world.rev1(), body=body)))
    )
    assert code == 2 and len(world.revisions()) == 1


def test_the_revision_limit_is_refused(world: World, tmp_path: Path) -> None:
    with Store.open(world.e.root) as s:
        for i in range(49):
            s.add_revision(world.rid, "edit", f'{{"n": {i}}}'.encode(), author="human:me")
    code, out = world.edit(
        "--draft-file", str(world.file(tmp_path, changed(world.rev1(), body="x")))
    )
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert len(world.revisions()) == 50


def test_an_unchanged_draft_file_on_a_full_round_stores_nothing(
    world: World, tmp_path: Path
) -> None:
    with Store.open(world.e.root) as s:
        for i in range(48):
            s.add_revision(world.rid, "edit", f'{{"n": {i}}}'.encode(), author="human:me")
        s.add_revision(world.rid, "edit", json.dumps(world.rev1()).encode(), author="human:me")
    assert len(world.revisions()) == 50
    code, out = world.edit("--draft-file", str(world.file(tmp_path, world.rev1())))
    assert code == 0 and out["changed"] is False and out["revision"] == 50
    assert len(world.revisions()) == 50


def test_base_revision_must_be_the_latest(world: World, tmp_path: Path) -> None:
    path = str(world.file(tmp_path, changed(world.rev1(), body="x")))
    code, out = world.edit("--draft-file", path, "--base-revision", "2")
    assert (code, *reason(out)) == (20, "refused", "revision_changed")
    assert world.edit("--draft-file", path, "--base-revision", "1")[0] == 0
    code, out = world.edit("--draft-file", path, "--base-revision", "1")
    assert (code, *reason(out)) == (20, "refused", "revision_changed")


# --- preconditions ---------------------------------------------------------------------------


def test_without_a_terminal_and_without_a_file_is_exit_2(world: World) -> None:
    for actor in ("human:me", None):
        code, out = world.edit(actor=actor)
        assert (code, *reason(out)) == (2, "usage", "usage")
    assert world.editor_calls == []


def test_stdin_draft_on_a_terminal_is_exit_2(world: World, tty: None) -> None:
    code, out = world.edit("--draft-file", "-")
    assert code == 2 and out["error"]["code"] == "usage"


def test_edit_is_human_only(world: World, tmp_path: Path) -> None:
    path = str(world.file(tmp_path, changed(world.rev1(), body="x")))
    for actor in (None, "auto:bot"):
        code, out = world.edit("--draft-file", path, actor=actor)
        assert (code, *reason(out)) == (13, "confirmation_required", "human_required")
    assert len(world.revisions()) == 1


def test_unknown_ids_are_exit_10(world: World, tmp_path: Path) -> None:
    code, out, _ = world.cli(
        "edit", "rw-bbbbbbbb", "--draft-file", "x", "--actor", "human:me", "--json"
    )
    assert code == 10
    assert json.loads(out)["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "state", ["escalated", "running", "queued", "posting", "posted", "rejected"]
)
def test_only_drafted_and_stale_rounds_are_editable(
    world: World, tmp_path: Path, state: str
) -> None:
    world.sql("UPDATE rounds SET state = ? WHERE id = ?", state, world.rid)
    path = str(world.file(tmp_path, changed(world.rev1(), body="x")))
    code, out = world.edit("--draft-file", path)
    assert (code, *reason(out)) == (20, "refused", "not_editable")
    assert out["error"]["details"]["state"] == state
    assert len(world.revisions()) == 1


def test_a_stale_round_is_editable_by_item_id(world: World, tmp_path: Path) -> None:
    world.sql("UPDATE rounds SET state = 'stale' WHERE id = ?", world.rid)
    path = str(world.file(tmp_path, changed(world.rev1(), body="x")))
    code, out, _ = world.cli(
        "edit", world.item, "--draft-file", path, "--actor", "human:me", "--json"
    )
    assert code == 0 and json.loads(out)["revision"] == 2


# --- the editor round trip -------------------------------------------------------------------


def private_files(world: World) -> list[Path]:
    tmp = world.e.root / "tmp"
    return sorted(tmp.iterdir()) if tmp.exists() else []


def test_the_editor_round_trip_stores_a_revision_and_deletes_the_file(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "fake-ed")
    seen: dict[str, Any] = {}

    def editor(path: Path) -> int:
        info = path.lstat()
        seen["mode"] = stat.S_IMODE(info.st_mode)
        seen["parent"] = path.parent
        seen["shown"] = json.loads(path.read_text())
        doc = json.loads(path.read_text())
        doc["body"] = "edited in the editor"
        path.write_text(json.dumps(doc))
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert code == 0 and out["revision"] == 2, out
    assert seen["mode"] == 0o600 and seen["parent"] == world.e.root / "tmp"
    assert seen["shown"] == world.rev1()
    assert private_files(world) == []
    (call,) = world.editor_calls
    assert call.argv[0] == "fake-ed" and len(call.argv) == 2 and os.path.isabs(call.argv[1])


def test_visual_wins_over_editor_and_words_are_split_without_a_shell(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VISUAL", "vis --wait 'two words'")
    monkeypatch.setenv("EDITOR", "other")
    code, out = world.edit_tty()
    assert code == 0 and out["changed"] is False
    (call,) = world.editor_calls
    assert call.argv[:3] == ("vis", "--wait", "two words") and len(call.argv) == 4


def test_a_blank_visual_falls_back_to_editor(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VISUAL", "  ")
    monkeypatch.setenv("EDITOR", "ed2")
    assert world.edit_tty()[0] == 0
    assert world.editor_calls[0].argv[0] == "ed2"


def test_no_editor_is_exit_12_tool_missing(world: World, tty: None) -> None:
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (12, "tool_missing", "tool_missing")
    assert out["error"]["details"]["tool"] == "editor"
    assert private_files(world) == [] and world.editor_calls == []


def test_an_unsplittable_editor_is_exit_2(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VISUAL", "ed 'unterminated")
    code, out = world.edit_tty()
    assert code == 2 and world.editor_calls == []


def test_the_draft_text_never_reaches_argv_or_env(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    secret = "SECRET-BODY-TEXT-$(touch pwned)"

    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["body"] = secret
        path.write_text(json.dumps(doc))
        return 0

    world.editor = editor
    assert world.edit_tty()[0] == 0
    for call in world.editor_calls:
        assert secret not in " ".join(call.argv)
        assert all(secret not in v for v in call.env.values())
    for call in world.e.pc.calls:
        assert secret not in " ".join(call.argv)


@pytest.mark.parametrize("status", [1, 130, -9])
def test_a_failed_or_killed_editor_stores_nothing(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setenv("EDITOR", "ed")

    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["body"] = "half done"
        path.write_text(json.dumps(doc))
        return status

    world.editor = editor
    code, out = world.edit_tty()
    assert (code, out["error"]["code"]) == (12, "failed")
    assert out["error"]["details"]["exit_code"] == status
    assert len(world.revisions()) == 1 and world.row()["edited"] == 0
    assert private_files(world) == []


@pytest.mark.parametrize("content", ["not json {", "", "[1]"])
def test_an_invalid_result_keeps_the_temp_file(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    world.editor = lambda path: path.write_text(content) and 0 or 0
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    (kept,) = private_files(world)
    assert out["error"]["details"]["path"] == str(kept)
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert len(world.revisions()) == 1


def test_an_identity_edit_in_the_editor_keeps_the_file(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")

    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["schema_version"] = 2
        path.write_text(json.dumps(doc))
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert len(private_files(world)) == 1 and out["error"]["details"]["key"] == "schema_version"


def test_a_symlink_swapped_in_for_the_edit_file_is_not_followed(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    target = world.file(tmp_path, changed(world.rev1(), body="from elsewhere"), "elsewhere.json")

    def editor(path: Path) -> int:
        path.unlink()
        path.symlink_to(target)
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert len(world.revisions()) == 1


def test_an_oversized_editor_result_is_refused(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")

    def editor(path: Path) -> int:
        with path.open("ab") as handle:
            handle.write(b" " * (MAX_REVISION_BYTES + 1))
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert len(world.revisions()) == 1 and len(private_files(world)) == 1


def test_an_editor_that_is_not_installed_is_tool_missing(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    real_backend = gateway._backend

    def backend(call: Call) -> Result:
        if call.interactive:
            return Result(call.argv, Outcome.NOT_FOUND, None)
        return real_backend(call)

    with gateway.use_backend(backend):
        code, out = world.edit_tty()
    assert (code, *reason(out)) == (12, "tool_missing", "tool_missing")
    assert private_files(world) == []


# --- races -----------------------------------------------------------------------------------


def test_a_round_that_left_the_editable_states_during_the_edit_is_refused(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")

    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["body"] = "too late"
        path.write_text(json.dumps(doc))
        world.sql("UPDATE rounds SET state = 'posting', rev = rev + 1 WHERE id = ?", world.rid)
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (20, "refused", "not_editable")
    assert len(world.revisions()) == 1 and len(private_files(world)) == 1


def test_a_revision_stored_during_the_edit_wins(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")

    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["body"] = "mine"
        path.write_text(json.dumps(doc))
        with Store.open(world.e.root) as s:
            s.add_revision(world.rid, "edit", b'{"other": 1}', author="human:other")
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (20, "refused", "revision_changed")
    assert [r.n for r in world.revisions()] == [1, 2] and len(private_files(world)) == 1


def test_a_state_change_between_editable_states_during_the_edit_does_not_lose_the_edit(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")

    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["body"] = "mine"
        path.write_text(json.dumps(doc))
        world.sql("UPDATE rounds SET state = 'stale', rev = rev + 1 WHERE id = ?", world.rid)
        return 0

    world.editor = editor
    code, out = world.edit_tty()
    assert code == 0 and out["revision"] == 2
    assert world.row()["state"] == "stale"


def test_a_real_scripted_editor_through_the_real_gateway(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = tmp_path / "ed.sh"
    script.write_text('#!/bin/sh\nsed -i.bak \'s/"body": "[^"]*"/"body": "scripted"/\' "$1"\n')
    script.chmod(0o755)
    monkeypatch.setenv("VISUAL", str(script))
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}:/usr/bin:/bin")
    gateway_backend = gateway._spawn
    with gateway.use_backend(gateway_backend):
        code, out = world.edit_tty()
    assert code == 0 and out["revision"] == 2, out
    with Store.open(world.e.root) as s:
        assert json.loads(s.get_revision(world.rid, 2))["body"] == "scripted"


# --- late failures keep the path, the editor's stdout, hints (review round 1) ----------------


def _edit_body(world: World, body: str = "mine") -> None:
    def editor(path: Path) -> int:
        doc = json.loads(path.read_text())
        doc["body"] = body
        path.write_text(json.dumps(doc))
        return 0

    world.editor = editor


def test_a_full_round_is_refused_before_the_editor_opens(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    with Store.open(world.e.root) as s:
        for i in range(49):
            s.add_revision(world.rid, "edit", f'{{"n": {i}}}'.encode(), author="human:me")
    code, out = world.edit_tty()
    assert (code, *reason(out)) == (2, "usage", "invalid_draft")
    assert out["error"]["details"]["cause"] == "revision_limit"
    assert world.editor_calls == [] and private_files(world) == []


@pytest.mark.parametrize("which", ["limit", "busy", "lease"])
def test_a_store_failure_after_the_editor_keeps_and_names_the_file(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    from review_watch import leases as leases_mod
    from review_watch import store as store_mod

    monkeypatch.setenv("EDITOR", "ed")
    _edit_body(world)
    raised: dict[str, Exception] = {
        "limit": store_mod.RevisionLimit("full"),
        "busy": store_mod.StoreBusy("busy"),
        "lease": leases_mod.LeaseLost("lease"),
    }

    def boom(*a: Any, **k: Any) -> Any:
        raise raised[which]

    monkeypatch.setattr(store_mod.Store, "add_revision", boom)
    code, out = world.edit_tty()
    (kept,) = private_files(world)
    assert code != 0 and out["error"]["details"]["path"] == str(kept)
    assert str(kept) in out["error"]["message"]
    if which == "limit":
        assert (code, *reason(out)) == (2, "usage", "invalid_draft")
        assert out["error"]["details"]["cause"] == "revision_limit"
    if which == "busy":
        assert (code, *reason(out)) == (12, "failed", "store_busy")
    if which == "lease":
        assert (code, *reason(out)) == (20, "refused", "lease_lost")


def test_a_long_store_failure_message_still_names_the_kept_file(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import leases as leases_mod
    from review_watch import store as store_mod

    monkeypatch.setenv("EDITOR", "ed")
    _edit_body(world)

    def boom(*a: Any, **k: Any) -> Any:
        raise leases_mod.LeaseLost("x" * 2000)

    monkeypatch.setattr(store_mod.Store, "add_revision", boom)
    code, out = world.edit_tty()
    (kept,) = private_files(world)
    assert code != 0 and str(kept) in out["error"]["message"]
    assert out["error"]["message"].endswith(f"your edit is kept in {kept}")


def test_an_interrupt_after_the_editor_names_the_kept_file_on_stderr(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_watch import edit as edit_mod

    monkeypatch.setenv("EDITOR", "ed")
    _edit_body(world)

    def boom(*a: Any, **k: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(edit_mod, "_pr_comment_check", boom)
    code, _out, err = world.cli("edit", world.rid, "--actor", "human:me")
    (kept,) = private_files(world)
    assert code != 0 and f"edit kept at {kept}" in err


def test_the_editors_stdout_never_reaches_a_piped_stdout(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "noisy.sh"
    script.write_text("#!/bin/sh\necho NOISE-ON-STDOUT\n")
    script.chmod(0o755)
    capfd.readouterr()
    result = gateway._spawn(Call((str(script), str(tmp_path / "f")), {}, interactive=True))
    cap = capfd.readouterr()
    assert result.returncode == 0
    assert cap.out == "" and "NOISE-ON-STDOUT" in cap.err


def test_an_unchanged_result_hints_that_the_editor_must_wait(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    code, out, _ = world.cli("edit", world.rid, "--actor", "human:me")
    assert code == 0 and "--wait" in out


def test_a_spawn_failure_names_its_detail(
    world: World, tty: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOR", "ed")
    real_backend = gateway._backend

    def backend(call: Call) -> Result:
        if call.interactive:
            return Result(call.argv, Outcome.SPAWN_FAILED, None, detail="PermissionError: nope")
        return real_backend(call)

    with gateway.use_backend(backend):
        code, out = world.edit_tty()
    assert (code, out["error"]["code"]) == (12, "failed")
    assert "PermissionError: nope" in out["error"]["message"]
