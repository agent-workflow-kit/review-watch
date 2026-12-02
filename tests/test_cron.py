"""cron install and uninstall: the block text, the crontab transformation and the commands.

Nothing here runs a crontab program. The commands run against ``FakeCrontab`` (an in-process
gateway backend); the text rules are tested as pure functions.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_watch import cli, cron, gateway
from review_watch.gateway import Outcome, Result
from tests.conftest import refuse_state_changing_tool
from tests.fakecrontab import FakeCrontab
from tests.schema_helpers import assert_valid

START = "# review-watch managed v1"
END = "# review-watch managed end"
EXE = "/opt/rw/bin/review-watch"


def spec(**over: Any) -> cron.BlockSpec:
    base: dict[str, Any] = {
        "schedule": "*/5 * * * *",
        "exe": EXE,
        "env_file": None,
        "path": ("/opt/tools/bin", "/usr/bin", "/bin"),
        "xdg": (),
    }
    base.update(over)
    return cron.BlockSpec(**base)


def block(**over: Any) -> list[str]:
    return cron.render_block(spec(**over))


# --- the block text -------------------------------------------------------------------


def test_block_golden() -> None:
    assert block() == [
        START,
        "PATH=/opt/tools/bin:/usr/bin:/bin",
        f"*/5 * * * * '{EXE}' poll --quiet",
        END,
    ]


def test_block_golden_with_env_file_and_xdg() -> None:
    lines = block(
        env_file="/home/u/.config/review-watch/env",
        xdg=(("XDG_CONFIG_HOME", "/home/u/.config"), ("XDG_STATE_HOME", "/home/u/.state")),
    )
    assert lines == [
        START,
        "PATH=/opt/tools/bin:/usr/bin:/bin",
        "XDG_CONFIG_HOME=/home/u/.config",
        "XDG_STATE_HOME=/home/u/.state",
        f"*/5 * * * * . '/home/u/.config/review-watch/env' && '{EXE}' poll --quiet",
        END,
    ]


def test_parse_back_roundtrip() -> None:
    s = spec(
        env_file="/a b/env",
        exe="/opt/with space/review-watch",
        xdg=(("XDG_CONFIG_HOME", "/c d"),),
        schedule="0 9 * jan mon-fri",
    )
    assert cron.parse_block(cron.render_block(s)) == s


@pytest.mark.parametrize(
    "bad",
    [
        {"exe": "/a/it's"},
        {"exe": "/a/100%"},
        {"exe": "/a/$HOME/x"},
        {"exe": "/a/`id`/x"},
        {"exe": "/a/b\nc"},
        {"exe": "/a/b\rc"},
        {"exe": "/a/b\x00c"},
        {"exe": "/a/\x7fx"},
        {"exe": "relative/rw"},
        {"exe": "/a/\udcffx"},
        {"env_file": "/e/it's"},
        {"env_file": "/e/%"},
        {"env_file": "/e/$x"},
        {"env_file": "/e/`x`"},
        {"env_file": "/e/\nx"},
        {"env_file": "env"},
        {"path": ("/a:b",)},
        {"path": ("/a'b",)},
        {"path": ('/a"b',)},
        {"path": ("/a%b",)},
        {"path": ("/a$b",)},
        {"path": ("/a\\b",)},
        {"path": ("/a\nb",)},
        {"path": (" /a",)},
        {"path": ("/a ",)},
        {"path": ("rel",)},
        {"path": ()},
        {"xdg": (("XDG_CONFIG_HOME", "/a%b"),)},
        {"xdg": (("XDG_CONFIG_HOME", "rel"),)},
        {"xdg": (("XDG_CONFIG_HOME", "/a\nb"),)},
        {"xdg": (("EVIL", "/a"),)},
        {"schedule": "* * * *"},
        {"schedule": "* * * * * *"},
        {"schedule": "@reboot"},
        {"schedule": "* * * * %"},
        {"schedule": "*/5 * * * *\n* * * * * evil"},
        {"schedule": "* * * * * ; evil"},
        {"schedule": "\uff11 * * * *"},
        {"exe": "/" + "a" * 1100},
        {"exe": "/a\\b"},
        {"env_file": "/e/\\x"},
        {"exe": "/a\u2028b"},
        {"exe": "/a\u0085b"},
        {"env_file": "/e\u202ex"},
        {"path": ("/a\u2029b",)},
        {"xdg": (("XDG_CONFIG_HOME", "/a\u202eb"),)},
        {"schedule": "a b c d e"},
        {"schedule": "mon * * * *"},
        {"schedule": "* * * mon *"},
        {"schedule": "* * * * jan"},
        {"schedule": "* * * foo *"},
        {"schedule": "* * * * *" + " *" * 70},
    ],
)
def test_hostile_values_are_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(cron.SpecError):
        cron.render_block(spec(**bad))


@pytest.mark.parametrize(
    "schedule", ["*/5 * * jan mon-fri", "0 9 * JAN,feb MON", "1-5/2 0,12 1 * sun-sat", "* * * * 7"]
)
def test_schedule_grammar_accepts(schedule: str) -> None:
    assert cron.valid_schedule(schedule)
    assert cron.parse_block(block(schedule=schedule)).schedule == schedule


def test_spaces_in_paths_are_accepted_and_quoted() -> None:
    lines = block(exe="/opt/my tools/review-watch", env_file="/h/my env")
    assert lines[-2] == ("*/5 * * * * . '/h/my env' && '/opt/my tools/review-watch' poll --quiet")


def test_parse_block_rejects_a_changed_shape() -> None:
    good = block()
    for bad in (
        [*good[:2], f"*/5 * * * * '{EXE}' poll", good[3]],
        [good[0], good[1], f"*/5 * * * * '{EXE}' poll --quiet; evil", good[3]],
        [good[0], good[2], good[3]],
        good[1:],
    ):
        with pytest.raises(cron.SpecError):
            cron.parse_block(bad)


# --- the optional nudge line (#41) -------------------------------------------------------------

NUDGE_ENV = "/home/u/.config/review-watch/env"


def test_block_golden_with_the_nudge_line() -> None:
    assert block(nudge=True) == [
        START,
        "PATH=/opt/tools/bin:/usr/bin:/bin",
        f"*/5 * * * * '{EXE}' poll --quiet",
        f"* * * * * '{EXE}' poll --if-nudged --quiet",
        END,
    ]


def test_block_golden_with_the_nudge_line_env_file_and_xdg() -> None:
    lines = block(
        nudge=True,
        env_file=NUDGE_ENV,
        xdg=(("XDG_CONFIG_HOME", "/home/u/.config"), ("XDG_STATE_HOME", "/home/u/.state")),
    )
    assert lines == [
        START,
        "PATH=/opt/tools/bin:/usr/bin:/bin",
        "XDG_CONFIG_HOME=/home/u/.config",
        "XDG_STATE_HOME=/home/u/.state",
        f"*/5 * * * * . '{NUDGE_ENV}' && '{EXE}' poll --quiet",
        f"* * * * * . '{NUDGE_ENV}' && '{EXE}' poll --if-nudged --quiet",
        END,
    ]


@pytest.mark.parametrize("nudge", [False, True])
@pytest.mark.parametrize("env_file", [None, NUDGE_ENV])
@pytest.mark.parametrize("schedule", ["*/5 * * * *", "* * * * *", "0 9 * * mon-fri"])
@pytest.mark.parametrize("xdg", [(), (("XDG_STATE_HOME", "/s"),)])
def test_the_reader_accepts_every_shape_and_parses_back(
    nudge: bool, env_file: str | None, schedule: str, xdg: tuple[tuple[str, str], ...]
) -> None:
    s = spec(nudge=nudge, env_file=env_file, schedule=schedule, xdg=xdg)
    assert cron.parse_block(cron.render_block(s)) == s


def test_a_minute_schedule_line_is_told_from_the_nudge_line_by_its_command() -> None:
    s = spec(nudge=True, schedule="* * * * *")
    lines = cron.render_block(s)
    assert lines[-3].endswith("poll --quiet") and lines[-2].endswith("poll --if-nudged --quiet")
    assert cron.parse_block(lines).schedule == "* * * * *"
    assert cron.parse_block(lines).nudge is True


def _edited(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _with_nudge_variants() -> dict[str, list[str]]:
    good = block(nudge=True, env_file=NUDGE_ENV)
    sched, nudge = good[-3], good[-2]
    return {
        "nudge before the schedule line": [*good[:-3], nudge, sched, END],
        "a duplicated nudge line": [*good[:-1], nudge, END],
        "a duplicated schedule line": [*good[:-3], sched, sched, nudge, END],
        "a nudge line with another exe": [
            *good[:-2],
            nudge.replace(EXE, "/opt/other/review-watch"),
            END,
        ],
        "a nudge line without the env file": [
            *good[:-2],
            f"* * * * * '{EXE}' poll --if-nudged --quiet",
            END,
        ],
        "a nudge line with an env file the schedule line lacks": [
            *good[:-3],
            f"*/5 * * * * '{EXE}' poll --quiet",
            nudge,
            END,
        ],
        "a nudge line on another schedule": [
            *good[:-2],
            nudge.replace("* * * * *", "*/2 * * * *"),
            END,
        ],
        "a nudge line with an extra word": [*good[:-2], nudge + " --verbose", END],
        "only a nudge line": [good[0], good[1], nudge, END],
        "a foreign line after the nudge line": [*good[:-1], "* * * * * evil", END],
    }


@pytest.mark.parametrize("case", sorted(_with_nudge_variants()))
def test_a_malformed_nudge_block_is_edited_block(case: str) -> None:
    text = _edited(_with_nudge_variants()[case])
    with pytest.raises(cron.SpecError):
        cron.parse_block(_with_nudge_variants()[case])
    for plan in (lambda: cron.plan_install(text, block()), lambda: cron.plan_uninstall(text)):
        with pytest.raises(cron.BlockProblem) as refused:
            plan()
        assert refused.value.cause == "edited_block", case


def test_a_0x_block_is_replaced_by_one_with_the_nudge_line_and_back() -> None:
    old = cron.plan_install(FOREIGN, block())
    with_nudge = cron.plan_install(old.text, block(nudge=True))
    assert with_nudge.changed and with_nudge.replaced
    assert with_nudge.text == FOREIGN + "\n".join(block(nudge=True)) + "\n"
    back = cron.plan_install(with_nudge.text, block())
    assert back.changed and back.replaced and back.text == old.text
    again = cron.plan_install(with_nudge.text, block(nudge=True))
    assert again.changed is False


def test_uninstall_removes_both_lines() -> None:
    text = FOREIGN + "\n".join(block(nudge=True)) + "\n"
    plan = cron.plan_uninstall(text)
    assert plan.changed and plan.text == FOREIGN
    assert plan.block == block(nudge=True)


def test_the_nudge_line_has_the_same_refusals_as_the_schedule_line() -> None:
    with pytest.raises(cron.SpecError):
        block(nudge=True, exe="/opt/it's/review-watch")
    with pytest.raises(cron.SpecError):
        block(nudge=True, env_file="/h/100%")


def test_the_nudge_line_inside_the_block_is_not_a_stray_poll_line() -> None:
    text = FOREIGN + "\n".join(block(nudge=True)) + "\n"
    assert cron.plan_install(text, block(nudge=True)).stray_poll_line is False
    outside = f"* * * * * '{EXE}' poll --if-nudged --quiet\n"
    assert cron.plan_install(outside, block(nudge=True)).stray_poll_line is True


# --- install and uninstall as text transformations -------------------------------------


FOREIGN = "MAILTO=me@example.invalid\n0 * * * * /usr/bin/backup --now\n# a comment\n"


def test_install_into_empty() -> None:
    plan = cron.plan_install("", block())
    assert plan.text == "\n".join(block()) + "\n"
    assert plan.changed and not plan.replaced


def test_install_appends_and_preserves_everything_else_byte_for_byte() -> None:
    plan = cron.plan_install(FOREIGN, block())
    assert plan.text == FOREIGN + "\n".join(block()) + "\n"


def test_install_adds_the_missing_final_newline_only_as_a_separator() -> None:
    plan = cron.plan_install("0 * * * * x", block())
    assert plan.text == "0 * * * * x\n" + "\n".join(block()) + "\n"


def test_install_is_idempotent() -> None:
    first = cron.plan_install(FOREIGN, block())
    second = cron.plan_install(first.text, block())
    assert second.text == first.text
    assert not second.changed and not second.replaced


def test_install_replaces_in_place_and_keeps_the_rest() -> None:
    old = block(schedule="0 * * * *")
    text = "# top\n" + "\n".join(old) + "\n1 1 * * * after\n"
    plan = cron.plan_install(text, block())
    assert plan.text == "# top\n" + "\n".join(block()) + "\n1 1 * * * after\n"
    assert plan.changed and plan.replaced


def test_replace_preserves_a_missing_final_newline_after_the_block() -> None:
    text = "\n".join(block(schedule="0 * * * *")) + "\nlast"
    plan = cron.plan_install(text, block())
    assert plan.text == "\n".join(block()) + "\nlast"


def test_replace_of_a_final_unterminated_block_terminates_it() -> None:
    text = "x\n" + "\n".join(block(schedule="0 * * * *"))
    assert cron.plan_install(text, block()).text == "x\n" + "\n".join(block()) + "\n"


def test_uninstall_removes_exactly_the_block() -> None:
    text = FOREIGN + "\n".join(block()) + "\n" + "9 9 * * * tail\n"
    plan = cron.plan_uninstall(text)
    assert plan.text == FOREIGN + "9 9 * * * tail\n"
    assert plan.block == block() and plan.changed


def test_install_then_uninstall_restores_the_original() -> None:
    for original in ("", FOREIGN, "\n", "a\r\nb\r\n", "x" * 5000 + "\n"):
        installed = cron.plan_install(original, block()).text
        assert cron.plan_uninstall(installed).text == original


def test_uninstall_without_a_block_changes_nothing() -> None:
    plan = cron.plan_uninstall(FOREIGN)
    assert plan.text == FOREIGN and plan.block is None and not plan.changed


def test_uninstall_keeps_an_unterminated_last_line() -> None:
    text = "\n".join(block()) + "\nlast"
    assert cron.plan_uninstall(text).text == "last"


def test_uninstall_of_the_whole_table_gives_an_empty_table() -> None:
    assert cron.plan_uninstall("\n".join(block()) + "\n").text == ""


def test_crlf_foreign_lines_survive() -> None:
    text = "0 * * * * a\r\n5 * * * * b\r\n"
    out = cron.plan_install(text, block()).text
    assert out.startswith(text)
    assert cron.plan_uninstall(out).text == text


def test_markers_with_trailing_whitespace_and_cr_are_recognized() -> None:
    body = block()[1:-1]
    text = "\n".join([f"{START} \t\r", *body, f"{END}\r", "keep"]) + "\n"
    plan = cron.plan_uninstall(text)
    assert plan.text == "keep\n" and plan.block is not None


def test_comments_that_only_look_like_markers_are_foreign_lines() -> None:
    text = f" {START}\n#{START}\n# review-watch managed\n# review-watch managed ended\n x {END}\n"
    plan = cron.plan_install(text, block())
    assert plan.text == text + "\n".join(block()) + "\n"
    assert cron.plan_uninstall(text).block is None


def test_environment_assignments_are_foreign_lines() -> None:
    text = "PATH=/x:/y\nSHELL=/bin/zsh\n"
    out = cron.plan_install(text, block()).text
    assert out.startswith(text) and cron.plan_uninstall(out).text == text


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        (f"{START}\nPATH=/x\n", "missing_end"),
        (f"{START}\n{START}\n{END}\n", "nested_start"),
        (f"{END}\n", "orphan_end"),
        (f"x\n{END}\n{START}\nPATH=/x\n{END}\n", "orphan_end"),
        ("\n".join(block()) + "\n" + "\n".join(block()) + "\n", "duplicate_block"),
        ("# review-watch managed v2\nx\n" + END + "\n", "foreign_version"),
        ("# review-watch managed v\n", "foreign_version"),
        ("# review-watch managed v1.1\n", "foreign_version"),
        ("# review-watch managed vacation\n", "foreign_version"),
        (f"{START}\n# review-watch managed v2\n{END}\n", "foreign_version"),
        ("a\x00b\n", "nul"),
        (f"{START}\n" + "x\n" * 15 + f"{END}\n", "block_too_large"),
        (f"{START}\n" + "x" * 4097 + f"\n{END}\n", "block_too_large"),
        (f"{START}\nPATH=/x\n{END}\n", "edited_block"),
        ("\n".join([*block()[:-2], "* * * * * my-own-job", END]) + "\n", "edited_block"),
        ("\n".join([*block()[:-1], "# note", END]) + "\n", "edited_block"),
    ],
)
def test_unsafe_tables_are_refused_for_both_commands(text: str, cause: str) -> None:
    with pytest.raises(cron.BlockProblem) as install:
        cron.plan_install(text, block())
    assert install.value.cause == cause
    with pytest.raises(cron.BlockProblem) as uninstall:
        cron.plan_uninstall(text)
    assert uninstall.value.cause == cause


def test_a_huge_table_is_refused_but_a_long_foreign_line_is_preserved() -> None:
    long_line = "0 * * * * " + "x" * 100_000 + "\n"
    out = cron.plan_install(long_line, block()).text
    assert out.startswith(long_line)
    with pytest.raises(cron.BlockProblem) as big:
        cron.plan_install("# x\n" * (cron.MAX_CRONTAB_BYTES // 4 + 1), block())
    assert big.value.cause == "too_large"


def test_install_refuses_a_result_over_the_cap_and_accepts_exactly_the_cap() -> None:
    tail = len(("\n".join(block()) + "\n").encode())
    fits = "#" * (cron.MAX_CRONTAB_BYTES - tail - 1) + "\n"
    assert len(cron.plan_install(fits, block()).text.encode()) == cron.MAX_CRONTAB_BYTES
    with pytest.raises(cron.BlockProblem) as big:
        cron.plan_install("#" + fits, block())
    assert big.value.cause == "too_large"


def test_replacing_a_block_that_would_exceed_the_cap_is_refused() -> None:
    old = block(schedule="0 * * * *")
    filler = "#" * (cron.MAX_CRONTAB_BYTES - len(("\n".join(old) + "\n").encode()) - 1) + "\n"
    text = filler + "\n".join(old) + "\n"
    with pytest.raises(cron.BlockProblem) as big:
        cron.plan_install(text, block(xdg=(("XDG_CONFIG_HOME", "/" + "c" * 300),)))
    assert big.value.cause == "too_large"


def test_a_hand_edited_block_is_not_replaced_or_removed() -> None:
    edited = "\n".join([*block()[:-1], "* * * * * my-own-job", END]) + "\n"
    for plan in (lambda: cron.plan_install(edited, block()), lambda: cron.plan_uninstall(edited)):
        with pytest.raises(cron.BlockProblem) as refused:
            plan()
        assert refused.value.cause == "edited_block" and "by hand" in str(refused.value)


def test_lookalike_comment_gets_the_reserved_prefix_message() -> None:
    with pytest.raises(cron.BlockProblem) as refused:
        cron.plan_install("# review-watch managed vacation\n", block())
    message = str(refused.value)
    assert "reserved prefix" in message and "reword" in message
    assert "newer" not in message
    with pytest.raises(cron.BlockProblem) as version:
        cron.plan_install("# review-watch managed v2\n", block())
    assert "newer" in str(version.value)


HEADER = (
    "# DO NOT EDIT THIS FILE - edit the master and reinstall.\n"
    "# (/tmp/crontab.abc installed on Mon Jan  1 00:00:00 2024)\n"
    "# (Cron version V5.0 -- $Id: crontab.c $)\n"
)


def test_vixie_header_is_dropped_on_install_and_uninstall() -> None:
    installed = cron.plan_install(HEADER + FOREIGN, block())
    assert installed.text == FOREIGN + "\n".join(block()) + "\n"
    assert cron.plan_uninstall(HEADER + "\n".join(block()) + "\n" + FOREIGN).text == FOREIGN
    replaced = cron.plan_install(HEADER + "\n".join(block(schedule="0 * * * *")) + "\n", block())
    assert replaced.text == "\n".join(block()) + "\n"


def test_header_roundtrip_does_not_grow_the_table() -> None:
    text = HEADER + FOREIGN
    once = cron.plan_install(text, block()).text
    assert cron.plan_uninstall(once).text == FOREIGN
    replaced = cron.plan_install(once, block(schedule="1 * * * *")).text
    assert cron.plan_uninstall(replaced).text == FOREIGN


def test_header_is_kept_when_no_write_happens() -> None:
    text = HEADER + "\n".join(block()) + "\n"
    assert cron.plan_install(text, block()).text == text
    assert cron.plan_uninstall(HEADER + FOREIGN).text == HEADER + FOREIGN


@pytest.mark.parametrize(
    "text",
    [
        FOREIGN + HEADER,  # not at the top
        "\n" + HEADER,
        "".join(HEADER.splitlines(keepends=True)[:2]),  # incomplete
        HEADER.replace("DO NOT EDIT", "do not edit"),
        "# x\n" + HEADER,
        "".join(HEADER.splitlines(keepends=True)[1:]),
    ],
)
def test_header_like_lines_elsewhere_or_incomplete_are_preserved(text: str) -> None:
    assert cron.plan_install(text, block()).text == text + "\n".join(block()) + "\n"


def test_final_newline_is_added_when_missing_and_not_restored() -> None:
    installed = cron.plan_install("0 * * * * x", block()).text
    assert installed.endswith("\n")
    assert cron.plan_uninstall(installed).text == "0 * * * * x\n"


def test_non_utf8_bytes_roundtrip_through_surrogates() -> None:
    text = "0 * * * * echo \udcff\udcfe\n"
    out = cron.plan_install(text, block()).text
    assert out.startswith(text) and cron.plan_uninstall(out).text == text


def test_stray_poll_lines_outside_the_block_are_reported() -> None:
    assert cron.plan_install("* * * * * /x/review-watch poll\n", block()).stray_poll_line
    assert cron.plan_install(
        "* * * * * '/x y/review-watch' poll --quiet\n", block()
    ).stray_poll_line
    assert cron.plan_install("* * * * * review-watch --config c poll\n", block()).stray_poll_line
    assert cron.plan_install("* * * * * python -m review_watch poll\n", block()).stray_poll_line
    assert cron.plan_install("* * * * * /opt/x/review-watch poll\n", block()).stray_poll_line
    assert not cron.plan_install("* * * * * review-watch status poll\n", block()).stray_poll_line
    assert not cron.plan_install("  # * * * * * review-watch poll\n", block()).stray_poll_line
    assert not cron.plan_install("# review-watch poll\n", block()).stray_poll_line
    assert not cron.plan_install("* * * * * review-watch status\n", block()).stray_poll_line
    inside = cron.plan_install("\n".join(block()) + "\n", block())
    assert not inside.stray_poll_line


def test_stray_scan_is_linear_and_the_long_line_is_preserved() -> None:
    line = "0 * * * * " + "review-watch " * 15_000 + "\n"  # about 200 KB
    started = time.monotonic()
    plan = cron.plan_install(line, block())
    assert time.monotonic() - started < 2.0
    assert plan.text.startswith(line)


@pytest.mark.parametrize("word", ["review-watch ", "review-watch --config "])
def test_stray_scan_stays_linear_when_the_words_repeat(word: str) -> None:
    line = "0 * * * * " + word * 8_000 + "\n"
    started = time.monotonic()
    plan = cron.plan_install(line, block())
    assert time.monotonic() - started < 1.0
    assert plan.text.startswith(line)


# --- the commands ----------------------------------------------------------------------


@pytest.fixture
def crontab(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCrontab]:
    fake = FakeCrontab("")
    with gateway.use_backend(fake):
        yield fake


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tool directory holding fake executables, on PATH, and a fixed review-watch path."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("forgectl", "review-run", "pr-comment", "gatectl"):
        path = tools / name
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    rw = tmp_path / "rwbin" / "review-watch"
    rw.parent.mkdir()
    rw.write_text("#!/bin/sh\n", encoding="utf-8")
    rw.chmod(0o755)
    monkeypatch.setattr(cron, "find_executable", lambda: str(rw))
    return tools


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text("hosts:\n  - git.example.com\n", encoding="utf-8")
    return path


Run = Callable[..., tuple[int, Any, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], config_file: Path) -> Run:
    def _run(*argv: str) -> tuple[int, Any, str]:
        code = cli.main([*argv, "--json", "--config", str(config_file)])
        cap = capsys.readouterr()
        return code, json.loads(cap.out), cap.err

    return _run


def test_cron_nudge_true_writes_the_minute_line_and_a_second_install_is_a_noop(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "n.yaml"
    cfg.write_text("hosts: [git.example.com]\ncron:\n  nudge: true\n", encoding="utf-8")
    rw = str(tmp_path / "rwbin" / "review-watch")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert_valid(doc, "cli/cron-install")
    assert doc["block"][-3] == f"*/5 * * * * '{rw}' poll --quiet"
    assert doc["block"][-2] == f"* * * * * '{rw}' poll --if-nudged --quiet"
    assert crontab.text == "\n".join(doc["block"]) + "\n"
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] is False


def test_cron_nudge_false_replaces_a_block_that_has_the_line_and_uninstall_removes_both(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    on = tmp_path / "on.yaml"
    on.write_text("hosts: [git.example.com]\ncron: {nudge: true}\n", encoding="utf-8")
    off = tmp_path / "off.yaml"
    off.write_text("hosts: [git.example.com]\n", encoding="utf-8")
    crontab.text = FOREIGN
    assert cli.main(["cron", "install", "--json", "--config", str(on)]) == 0
    capsys.readouterr()
    assert cli.main(["cron", "install", "--json", "--config", str(off)]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["replaced"] is True and not any("--if-nudged" in line for line in doc["block"])
    assert cli.main(["cron", "install", "--json", "--config", str(on)]) == 0
    assert json.loads(capsys.readouterr().out)["replaced"] is True
    assert cli.main(["cron", "uninstall", "--json", "--config", str(off)]) == 0
    capsys.readouterr()
    assert crontab.text == FOREIGN


def test_install_writes_the_block_and_reports_it(
    run: Run, crontab: FakeCrontab, world: Path, tmp_path: Path
) -> None:
    crontab.text = FOREIGN
    code, doc, _ = run("cron", "install")
    assert code == 0
    assert_valid(doc, "cli/cron-install")
    assert doc["action"] == "install" and doc["changed"] is True
    assert doc["replaced"] is False and doc["dry_run"] is False and doc["warnings"] == []
    assert crontab.text == FOREIGN + "\n".join(doc["block"]) + "\n"
    rw = str(tmp_path / "rwbin" / "review-watch")
    assert doc["block"][0] == START and doc["block"][-1] == END
    assert doc["block"][-2] == f"*/5 * * * * '{rw}' poll --quiet"
    assert doc["block"][1].startswith(f"PATH={world}:")
    assert doc["block"][1].endswith(":/usr/bin:/bin")
    assert len(crontab.writes) == 1


def test_path_line_is_the_resolved_tool_directories_then_the_fixed_ones(
    run: Run, crontab: FakeCrontab, world: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    jobs = other / "myjobs"
    jobs.write_text("#!/bin/sh\n", encoding="utf-8")
    jobs.chmod(0o755)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"hosts: [git.example.com]\njobsctl_cmd: ['{jobs}']\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    code = cli.main(["cron", "install", "--json", "--config", str(cfg)])
    assert code == 0
    path = crontab.text.splitlines()[1]  # type: ignore[union-attr]
    assert path == (
        f"PATH={world}:{other}:{tmp_path / 'home'}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    )


def test_second_install_is_a_noop_that_says_so(
    run: Run,
    crontab: FakeCrontab,
    world: Path,
    capsys: pytest.CaptureFixture[str],
    config_file: Path,
) -> None:
    assert run("cron", "install")[0] == 0
    code, doc, _ = run("cron", "install")
    assert code == 0 and doc["changed"] is False and doc["replaced"] is False
    assert len(crontab.writes) == 1
    assert cli.main(["cron", "install", "--config", str(config_file)]) == 0
    assert "already installed" in capsys.readouterr().out


def test_schedule_flag_replaces_the_block(run: Run, crontab: FakeCrontab, world: Path) -> None:
    run("cron", "install")
    code, doc, _ = run("cron", "install", "--schedule", "*/10 * * * *")
    assert code == 0 and doc["changed"] is True and doc["replaced"] is True
    assert doc["block"][-2].startswith("*/10 * * * * '")
    assert crontab.text.count(START) == 1  # type: ignore[union-attr]


def test_schedule_comes_from_config(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\ncron:\n  schedule: '7 * * * *'\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 0
    assert json.loads(capsys.readouterr().out)["block"][-2].startswith("7 * * * * '")


def test_env_file_from_config_is_sourced_in_the_line(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\ncron:\n  env_file: '/h/my env'\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 0
    line = json.loads(capsys.readouterr().out)["block"][-2]
    assert " . '/h/my env' && '" in line and line.endswith(" poll --quiet")


@pytest.mark.parametrize(
    "env_file",
    [
        "/h/a$b",
        "/h/a`b`",
        "relative/env",
        "/h/it's",
        "/h/100%",
        "/h/a\nb",
        "/h/a\\b",
        "/h/a\u2028b",
    ],
)
def test_env_file_refusals_exit_2_config_invalid_and_write_nothing(
    crontab: FakeCrontab,
    world: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env_file: str,
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        f"hosts: [git.example.com]\ncron:\n  env_file: {json.dumps(env_file)}\n", encoding="utf-8"
    )
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "config_invalid"
    assert crontab.writes == []


def test_env_file_tilde_is_expanded_to_home(
    crontab: FakeCrontab,
    world: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\ncron:\n  env_file: '~/e'\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 0
    line = json.loads(capsys.readouterr().out)["block"][-2]
    assert f" . '{home}/e' && '" in line


@pytest.mark.parametrize("name", ["it's", "a$b"])
def test_hostile_home_is_refused(
    crontab: FakeCrontab,
    world: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / name))
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\ncron:\n  env_file: '~/e'\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "config_invalid"
    assert crontab.writes == []


def test_xdg_lines_appear_when_set_and_are_refused_when_hostile(
    run: Run, crontab: FakeCrontab, world: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    code, doc, _ = run("cron", "install")
    assert code == 0
    assert doc["block"][2:4] == [
        f"XDG_CONFIG_HOME={tmp_path / 'c'}",
        f"XDG_STATE_HOME={tmp_path / 's'}",
    ]
    monkeypatch.setenv("XDG_STATE_HOME", "/s%x")
    code, doc, _ = run("cron", "install")
    assert code == 2 and doc["error"]["code"] == "config_invalid"


def test_empty_xdg_values_are_unset(
    run: Run, crontab: FakeCrontab, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("XDG_STATE_HOME", "")
    code, doc, _ = run("cron", "install")
    assert code == 0, doc
    assert not any(line.startswith("XDG_") for line in doc["block"])


def test_bad_schedule_flag_is_usage(run: Run, crontab: FakeCrontab, world: Path) -> None:
    bad_schedules = ("* * * *", "@reboot", "* * * * * ; x", "", "a\n* * * * *", "a b c d e")
    for bad in (*bad_schedules, "mon * * * *"):
        code, doc, _ = run("cron", "install", "--schedule", bad)
        assert code == 2 and doc["error"]["code"] == "usage", bad
    assert crontab.writes == [] and crontab.reads == 0


def test_schedule_config_with_letters_in_the_minute_field_is_config_invalid(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\ncron:\n  schedule: 'a b c d e'\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "config_invalid"
    assert crontab.writes == []


def test_names_are_accepted_in_the_schedule_flag(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    code, doc, _ = run("cron", "install", "--schedule", "*/5 * * jan mon-fri")
    assert code == 0 and doc["block"][-2].startswith("*/5 * * jan mon-fri '")


def test_dry_run_changes_nothing_and_reports(run: Run, crontab: FakeCrontab, world: Path) -> None:
    crontab.text = FOREIGN
    code, doc, _ = run("cron", "install", "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["changed"] is True
    assert_valid(doc, "cli/cron-install")
    assert crontab.writes == [] and crontab.text == FOREIGN
    run("cron", "install")
    code, doc, _ = run("cron", "install", "--dry-run")
    assert doc["changed"] is False and doc["dry_run"] is True


def test_stray_poll_line_warning(run: Run, crontab: FakeCrontab, world: Path) -> None:
    crontab.text = "* * * * * /usr/bin/review-watch poll\n"
    code, doc, _ = run("cron", "install")
    assert code == 0 and doc["warnings"] == ["stray_poll_line"]
    assert_valid(doc, "cli/cron-install")
    assert crontab.text.startswith("* * * * * /usr/bin/review-watch poll\n")


def test_no_crontab_for_user_is_an_empty_table(run: Run, crontab: FakeCrontab, world: Path) -> None:
    crontab.text = None
    code, doc, _ = run("cron", "install")
    assert code == 0 and doc["changed"] is True
    assert crontab.text == "\n".join(doc["block"]) + "\n"


def test_uninstall_with_no_crontab_is_a_noop(run: Run, crontab: FakeCrontab, world: Path) -> None:
    crontab.text = None
    code, doc, _ = run("cron", "uninstall")
    assert code == 0 and doc == {
        "action": "uninstall",
        "dry_run": False,
        "changed": False,
        "block": None,
    }
    assert crontab.writes == []


@pytest.mark.parametrize(
    "result",
    [
        Result(
            ("crontab", "-l"),
            Outcome.EXITED,
            1,
            "",
            "crontab: you are not allowed to use this program\n",
        ),
        Result(("crontab", "-l"), Outcome.EXITED, 1, "some\n", "no crontab for tester\n"),
        Result(("crontab", "-l"), Outcome.EXITED, 1, "", "no crontab for tester\nand more\n"),
        Result(("crontab", "-l"), Outcome.EXITED, 1, "", ""),
        Result(("crontab", "-l"), Outcome.EXITED, 2, "", "no crontab for tester\n"),
        Result(("crontab", "-l"), Outcome.TIMEOUT, None),
        Result(("crontab", "-l"), Outcome.OUTPUT_TOO_LARGE, None),
        Result(("crontab", "-l"), Outcome.SPAWN_FAILED, None, detail="PermissionError"),
    ],
)
def test_other_read_failures_never_read_as_an_empty_table(
    run: Run, crontab: FakeCrontab, world: Path, result: Result
) -> None:
    crontab.read_failure = result
    for action in ("install", "uninstall"):
        code, doc, _ = run("cron", action)
        assert code == 12 and doc["error"]["code"] == "failed"
    assert crontab.writes == []


@pytest.mark.parametrize(
    ("text", "cause"),
    [("a\x00b\n", "nul"), ("#" * (cron.MAX_CRONTAB_BYTES + 1) + "\n", "too_large")],
)
def test_nul_and_too_large_tables_exit_12_failed_with_the_cause(
    run: Run, crontab: FakeCrontab, world: Path, text: str, cause: str
) -> None:
    crontab.text = text
    for action in ("install", "uninstall"):
        code, doc, _ = run("cron", action)
        assert code == 12 and doc["error"]["code"] == "failed"
        assert doc["error"]["details"]["cause"] == cause
    assert crontab.writes == []


def test_a_result_over_the_cap_exits_12_and_writes_nothing(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    crontab.text = "#" * (cron.MAX_CRONTAB_BYTES - 100) + "\n"
    code, doc, _ = run("cron", "install")
    assert code == 12 and doc["error"]["details"]["cause"] == "too_large"
    assert crontab.writes == []


def test_hand_edited_block_exits_2_usage_with_a_hint(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    crontab.text = "\n".join([*block()[:-1], "* * * * * mine", END]) + "\n"
    for action in ("install", "uninstall"):
        code, doc, _ = run("cron", action)
        assert code == 2 and doc["error"]["code"] == "usage"
        assert doc["error"]["details"]["cause"] == "edited_block"
        assert "by hand" in doc["error"]["message"]
    assert crontab.writes == []


def test_header_is_dropped_by_a_real_install_and_uninstall(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    crontab.text = HEADER + FOREIGN
    assert run("cron", "install")[0] == 0
    assert HEADER not in crontab.text
    assert run("cron", "uninstall")[0] == 0
    assert crontab.text == FOREIGN


def test_no_crontab_binary_is_tool_missing(run: Run, crontab: FakeCrontab, world: Path) -> None:
    crontab.read_failure = Result(("crontab", "-l"), Outcome.NOT_FOUND, None)
    code, doc, _ = run("cron", "install")
    assert code == 12 and doc["error"]["code"] == "tool_missing"


def test_write_failure_leaves_the_original_and_exits_12(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    crontab.text = FOREIGN
    crontab.write_failure = Result(
        ("crontab", "-"), Outcome.EXITED, 1, "", "crontab: permission denied\n"
    )
    code, doc, _ = run("cron", "install")
    assert code == 12 and doc["error"]["code"] == "failed"
    assert crontab.text == FOREIGN and crontab.writes == []
    crontab.write_failure = Result(("crontab", "-"), Outcome.TIMEOUT, None)
    assert run("cron", "install")[0] == 12


def test_a_change_between_read_and_write_aborts(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    crontab.text = FOREIGN

    # Change the table on the second read (the re-read right before the write).
    reads = {"n": 0}
    original = crontab.__call__

    def racing(call: Any) -> Result:
        if call.argv == ("crontab", "-l"):
            reads["n"] += 1
            if reads["n"] == 2:
                crontab.text = "0 0 * * * someone-else\n"
        return original(call)

    with gateway.use_backend(racing):
        code, doc, _ = run("cron", "install")
    assert code == 12 and doc["error"]["code"] == "failed"
    assert doc["error"]["details"]["cause"] == "changed_during_edit"
    assert crontab.writes == [] and crontab.text == "0 0 * * * someone-else\n"


@pytest.mark.parametrize(
    "text",
    [
        f"{START}\nPATH=/x\n",
        "# review-watch managed v2\nPATH=/x\n# review-watch managed end\n",
        f"{END}\n",
        "\n".join(block()) + "\n" + "\n".join(block()) + "\n",
    ],
)
def test_unsafe_blocks_exit_2_usage_with_a_hint_and_write_nothing(
    run: Run, crontab: FakeCrontab, world: Path, text: str
) -> None:
    crontab.text = text
    for action in ("install", "uninstall"):
        code, doc, _ = run("cron", action)
        assert code == 2 and doc["error"]["code"] == "usage"
        assert "by hand" in doc["error"]["message"]
        assert "cause" in doc["error"]["details"]
    assert crontab.writes == [] and crontab.text == text


def test_dry_run_still_refuses_unsafe_tables(run: Run, crontab: FakeCrontab, world: Path) -> None:
    crontab.text = f"{START}\n"
    assert run("cron", "install", "--dry-run")[0] == 2


def test_uninstall_removes_the_block_and_reports_it(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    crontab.text = FOREIGN
    run("cron", "install")
    code, doc, _ = run("cron", "uninstall")
    assert code == 0
    assert_valid(doc, "cli/cron-uninstall")
    assert doc["changed"] is True and doc["block"][0] == START and doc["dry_run"] is False
    assert crontab.text == FOREIGN
    code, doc, _ = run("cron", "uninstall")
    assert doc["changed"] is False and doc["block"] is None
    assert_valid(doc, "cli/cron-uninstall")


def test_uninstall_dry_run(run: Run, crontab: FakeCrontab, world: Path) -> None:
    run("cron", "install")
    before = crontab.text
    code, doc, _ = run("cron", "uninstall", "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["changed"] is True
    assert doc["block"] is not None and crontab.text == before


def test_uninstall_needs_no_executable_or_tools(
    run: Run, crontab: FakeCrontab, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run("cron", "install")
    monkeypatch.setattr(cron, "find_executable", lambda: None)
    assert run("cron", "uninstall")[0] == 0


def test_missing_review_watch_executable_is_refused(
    run: Run, crontab: FakeCrontab, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cron, "find_executable", lambda: None)
    code, doc, _ = run("cron", "install")
    assert code == 12 and doc["error"]["code"] == "tool_missing" and crontab.reads == 0


def test_relative_tool_path_in_config_is_refused(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("hosts: [git.example.com]\nforgectl_cmd: ['./bin/forgectl']\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "config_invalid"
    assert crontab.writes == []


def test_tool_directory_with_a_percent_is_refused(
    crontab: FakeCrontab, world: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "100%"
    bad.mkdir()
    tool = bad / "forgectl"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"hosts: [git.example.com]\nforgectl_cmd: ['{tool}']\n", encoding="utf-8")
    assert cli.main(["cron", "install", "--json", "--config", str(cfg)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "config_invalid"


def test_human_output_is_not_printed_with_quiet(
    crontab: FakeCrontab, world: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["cron", "install", "--quiet", "--config", str(config_file)]) == 0
    assert capsys.readouterr().out == ""


def test_the_calls_are_the_two_typed_crontab_argvs(
    run: Run, crontab: FakeCrontab, world: Path
) -> None:
    seen: list[tuple[str, ...]] = []
    inner = crontab.__call__

    def spy(call: Any) -> Result:
        seen.append(call.argv)
        return inner(call)

    with gateway.use_backend(spy):
        run("cron", "install")
    assert seen == [("crontab", "-l"), ("crontab", "-l"), ("crontab", "-")]


# --- executable lookup -----------------------------------------------------------------


def test_find_executable_prefers_the_interpreter_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "venv" / "bin"
    bindir.mkdir(parents=True)
    exe = bindir / "review-watch"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setattr(cron.sys, "executable", str(bindir / "python"))
    assert cron.find_executable() == str(exe)


def test_find_executable_falls_back_to_path_and_requires_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(cron.sys, "executable", str(empty / "python"))
    monkeypatch.setenv("PATH", str(tmp_path / "onpath"))
    assert cron.find_executable() is None
    (tmp_path / "onpath").mkdir()
    exe = tmp_path / "onpath" / "review-watch"
    exe.write_text("x", encoding="utf-8")
    exe.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert cron.find_executable() is None
    exe.chmod(0o755)
    assert cron.find_executable() == str(exe)


def test_find_executable_ignores_relative_and_empty_path_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "cwd"
    (cwd / "bin2").mkdir(parents=True)
    for planted in (cwd / "review-watch", cwd / "bin2" / "review-watch"):
        planted.write_text("#!/bin/sh\n", encoding="utf-8")
        planted.chmod(0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(cron.sys, "executable", "")
    for path in (".:" + str(tmp_path / "none"), ":" + str(tmp_path / "none"), "bin2", ""):
        monkeypatch.setenv("PATH", path)
        assert cron.find_executable() is None, path
    monkeypatch.setattr(cron.sys, "executable", "python")  # relative interpreter path
    monkeypatch.setenv("PATH", ".")
    assert cron.find_executable() is None


def test_tool_directories_ignore_relative_path_entries(
    crontab: FakeCrontab,
    world: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config_file: Path,
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    planted = cwd / "forgectl"
    planted.write_text("#!/bin/sh\n", encoding="utf-8")
    planted.chmod(0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", f".::bin2:{world}")
    assert cli.main(["cron", "install", "--json", "--config", str(config_file)]) == 0
    path_line = json.loads(capsys.readouterr().out)["block"][1]
    assert str(cwd) not in path_line and path_line.startswith(f"PATH={world}:")


# --- safety: no test can reach the real crontab ----------------------------------------


def test_the_real_gateway_backend_cannot_reach_the_real_crontab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no fake backend the typed calls hit the exec guard before any program starts.

    PATH is emptied first, so even a broken guard could not find a crontab by name.
    """
    monkeypatch.setenv("PATH", str(tmp_path))
    assert gateway._backend is gateway._spawn
    with pytest.raises(AssertionError, match="crontab"):
        gateway.crontab_read()
    with pytest.raises(AssertionError, match="crontab"):
        gateway.crontab_write("# never written\n")


@pytest.mark.parametrize("program", ["/usr/bin/crontab", "/bin/crontab", "crontab", "/x/CRONTAB"])
def test_the_exec_guard_names_the_real_crontab_paths(program: str) -> None:
    """The guard function itself (no spawn): the absolute system paths are refused by basename."""
    with pytest.raises(AssertionError, match="crontab"):
        refuse_state_changing_tool([program, "-l"])
    with pytest.raises(AssertionError, match="crontab"):
        refuse_state_changing_tool(["sh", "-c", f"{program} -l"])


def test_the_autouse_guard_is_installed_on_popen(tmp_path: Path) -> None:
    """A spawn of a crontab-named program (in a directory that does not exist) is refused."""
    with pytest.raises(AssertionError, match="crontab"):
        subprocess.Popen([str(tmp_path / "nowhere" / "crontab"), "-l"])


def test_the_fake_crontab_refuses_any_other_argv() -> None:
    fake = FakeCrontab("")
    with gateway.use_backend(fake), pytest.raises(gateway.GatewayRefusal):
        gateway.run(["crontab", "-r"], timeout=5)
    assert os.environ.get("HOME")


# --- compare_block (the readiness check's read-only comparison) ------------------------


def _ctx(config_file: Path) -> Any:
    import argparse
    import sys

    from review_watch.command import Context
    from review_watch.config import load_config
    from review_watch.render import Output

    return Context(
        "validate", argparse.Namespace(), load_config(str(config_file)),
        Output(sys.stdout, sys.stderr), True, False, False, "auto:x", "default", (), (), False,
    )  # fmt: skip


def test_compare_block_states_and_it_only_reads(
    crontab: FakeCrontab, world: Path, config_file: Path, tmp_path: Path
) -> None:
    ctx = _ctx(config_file)
    assert cron.compare_block(ctx).state == "absent"
    crontab.text = "0 * * * * other\n"
    assert cron.compare_block(ctx).state == "absent"
    assert (
        cron.compare_block(ctx, read=lambda: "# review-watch managed v1\n").cause == "missing_end"
    )
    assert crontab.writes == []
    # a block written by cron install, with the default schedule and with another one
    block_lines = cron.render_block(cron._spec(ctx, "*/5 * * * *"))
    crontab.text = "\n".join(block_lines) + "\n"
    state = cron.compare_block(ctx)
    assert state.state == "installed" and state.path == tuple(cron.parse_block(block_lines).path)
    other = cron.render_block(cron._spec(ctx, "7 * * * *"))
    crontab.text = "\n".join(other) + "\n"
    assert cron.compare_block(ctx).state == "installed"
    assert cron.block_path_dirs(cron.compare_block(ctx)) == cron.parse_block(other).path
    # nudge turned on in the config: the installed block lacks its line
    nudge = tmp_path / "nudge.yaml"
    nudge.write_text("hosts: [git.example.com]\ncron: {nudge: true}\n", encoding="utf-8")
    assert cron.compare_block(_ctx(nudge)).state == "outdated"
    assert crontab.writes == [] and crontab.reads >= 5
    assert crontab.text == "\n".join(other) + "\n"


def test_compare_block_translates_every_refusal_into_a_state(
    crontab: FakeCrontab, world: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(config_file)

    def read(text: str) -> Any:
        return lambda: text

    assert cron.compare_block(ctx, read=read("a\x00")).cause == "nul"
    assert cron.compare_block(ctx, read=read("a\x00")).state == "unreadable"
    assert cron.compare_block(ctx, read=read("#" * 2_000_000)).state == "unreadable"

    def gone() -> str:
        from review_watch.errors import CliError

        raise CliError("tool_missing", "crontab", reason="tool_missing")

    assert cron.compare_block(ctx, read=gone).state == "no_crontab"
    monkeypatch.setattr(cron, "find_executable", lambda: None)
    built = cron.compare_block(ctx, read=read(""))
    assert (built.state, built.key) == ("unbuildable", "cron")


def test_compare_block_never_prints_the_command_word_debug_line(
    crontab: FakeCrontab, world: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = _ctx(config_file)
    ctx.out.verbose = True
    (world / "gatectl").unlink()
    cron.compare_block(ctx)
    assert "not found on PATH" not in capsys.readouterr().err
