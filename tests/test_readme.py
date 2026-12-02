"""The README and the examples cannot drift from the interface (#39).

README blocks that carry a `<!-- check: <kind> -->` marker are validated: config blocks against
`schemas/config.json` and the real loader, hook payloads against `schemas/hooks/`, the cron block
against the block writer. Every `review-watch ...` line in a shell block must parse with the real
argument parser. Pinned sibling versions, exit codes, TUI keys and links are cross-checked with
`PIN.json`, `docs/interface.md` and the files on disk. The `examples/` files are loaded and
validated, and the example hook scripts are run.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from review_watch import cron
from review_watch.cli import COMMANDS, _Usage, build_parser
from review_watch.config import load_config
from review_watch.render import Output
from tests.schema_helpers import assert_valid

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
INTERFACE = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
CONFIG_SCHEMA = json.loads((ROOT / "schemas" / "config.json").read_text(encoding="utf-8"))
EXAMPLES = ROOT / "examples"

_MARKED = re.compile(
    r"<!-- check: (?P<kind>[a-z0-9 -]+) -->\n\s*\n(?P<indent> *)```(?P<lang>\w+)\n"
    r"(?P<body>.*?)\n(?P=indent)```",
    re.DOTALL,
)
_FENCE = re.compile(r"^( *)```(\w*)\n(.*?)\n\1```", re.DOTALL | re.MULTILINE)


def marked(kind: str) -> list[str]:
    out = []
    for m in _MARKED.finditer(README):
        if m["kind"] == kind:
            out.append(textwrap.dedent(m["body"]))
    return out


def shell_blocks() -> list[str]:
    return [m[3] for m in _FENCE.finditer(README) if m[2] == "sh"]


@pytest.fixture(autouse=True)
def _private_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("REVIEW_WATCH_"):
            monkeypatch.delenv(name)


def load_yaml_text(tmp_path: Path, text: str) -> Any:
    d = tmp_path / "cfg"
    d.mkdir(mode=0o700, exist_ok=True)
    d.chmod(0o700)
    p = d / "config.yaml"
    p.write_text(text, encoding="utf-8")
    p.chmod(0o600)
    return load_config(p)


def check_config(tmp_path: Path, text: str) -> None:
    jsonschema.Draft202012Validator(CONFIG_SCHEMA).validate(yaml.safe_load(text))
    load_yaml_text(tmp_path, text)  # the real loader, with its extra checks (templates, globs)


# --- marked blocks ---------------------------------------------------------------------


def test_the_markers_are_found() -> None:
    assert len(marked("config")) == 3
    assert len(marked("hook post-attention")) == 1
    assert len(marked("hook pre-round")) == 1
    assert len(marked("cron-block")) == 1
    assert len(marked("cron-block-nudge")) == 1
    assert len(marked("pr-watch-hooks")) == 1
    assert README.count("<!-- check:") == 8  # a marker the regex misses would skip a block


def test_readme_config_blocks_validate(tmp_path: Path) -> None:
    for text in marked("config"):
        check_config(tmp_path, text)


def test_a_drifting_config_block_would_be_caught(tmp_path: Path) -> None:
    with pytest.raises(jsonschema.ValidationError):
        check_config(tmp_path, "hosts: [git.example.com]\nnot_a_key: 1\n")


@pytest.mark.parametrize("hook", ["post-attention", "pre-round"])
def test_readme_hook_payloads_validate(hook: str) -> None:
    (block,) = marked(f"hook {hook}")
    assert_valid(json.loads(block), f"hooks/{hook}")


@pytest.mark.parametrize(("kind", "nudge"), [("cron-block", False), ("cron-block-nudge", True)])
def test_readme_cron_block_is_what_cron_install_writes(kind: str, nudge: bool) -> None:
    (block,) = marked(kind)
    lines = block.splitlines()
    spec = cron.parse_block(lines)
    assert cron.render_block(spec) == lines
    assert spec.schedule == "*/5 * * * *"  # the documented default
    assert spec.nudge is nudge


def _pr_watch_event_types() -> set[str]:
    """The event types of the pinned pr-watch event schema (a hook is `on-<type>`)."""
    event = json.loads((ROOT / "tests/schemas/pr-watch/event.json").read_text(encoding="utf-8"))
    return {branch["properties"]["type"]["const"] for branch in event["oneOf"]}


def test_readme_pr_watch_hook_recipe_runs_nudge_quietly_with_no_env_file() -> None:
    # a pr-watch config, not a review-watch one: it is parsed here, never loaded as a config
    (recipe,) = marked("pr-watch-hooks")
    parsed = yaml.safe_load(recipe)
    assert set(parsed) == {"hooks"}
    doc = parsed["hooks"]
    assert set(doc) == {"on-pushed", "on-retargeted", "on-merged", "on-closed"}
    types = _pr_watch_event_types()
    for name, entries in doc.items():
        assert name.removeprefix("on-") in types  # a hook the pinned pr-watch does not emit
        assert len(entries) == 1
        for entry in entries:
            assert set(entry) == {"cmd"}  # the default 30 s timeout is enough
            assert entry["cmd"].endswith("/review-watch nudge --quiet")
            assert "env" not in entry["cmd"] and "poll" not in entry["cmd"]


def test_the_pr_watch_hook_block_is_not_a_review_watch_config(tmp_path: Path) -> None:
    (recipe,) = marked("pr-watch-hooks")
    assert recipe not in marked("config")
    with pytest.raises(jsonschema.ValidationError):
        check_config(tmp_path, recipe)  # it would be rejected: it must never be checked as one


# --- shell blocks parse with the real parser -------------------------------------------


_PLACEHOLDER = re.compile(r"<[a-z-]+>")
_ABS_CALL = re.compile(r"(?<=\s)/[\w./-]*/review-watch\s+([^'\"`\n]+)")


def _argv(line: str) -> list[str]:
    return shlex.split(_PLACEHOLDER.sub("rw-abcd2345", line))


def shell_command_lines() -> list[list[str]]:
    """`review-watch ...` lines of the sh blocks (a backslash continuation joins its lines)."""
    out: list[list[str]] = []
    for block in shell_blocks():
        for line in block.replace("\\\n", " ").splitlines():
            line = line.strip()
            if line.startswith("review-watch "):
                out.append(_argv(line)[1:])
    return out


def inline_command_lines(readme: str = README) -> list[list[str]]:
    """Inline code spans that start with `review-watch `, and absolute-path calls in any span."""
    stripped = _FENCE.sub("", readme)
    out: list[list[str]] = []
    for span in re.findall(r"`([^`\n]+)`", stripped):
        if span.startswith("review-watch ") and not span.startswith("review-watch["):
            out.append(_argv(span)[1:])
        else:
            out.extend(_argv(m[1].strip()) for m in _ABS_CALL.finditer(" " + span))
    return out


def command_lines() -> list[list[str]]:
    return shell_command_lines() + inline_command_lines()


def test_every_readme_command_parses() -> None:
    # the floors are the counts at the time of writing; a dropped extraction (a regex that
    # stops matching) shows up as a smaller count
    assert len(shell_command_lines()) >= 22
    assert len(inline_command_lines()) >= 6
    for argv in command_lines():
        parser = build_parser(Output(io.StringIO(), io.StringIO(), {}))
        try:
            parser.parse_args(argv)
        except _Usage as exc:
            raise AssertionError(
                f"README command does not parse: review-watch {argv}: {exc}"
            ) from exc


def test_a_continued_line_and_an_absolute_call_are_extracted() -> None:
    assert _argv("review-watch accept rw-x --dry-run") == [
        "review-watch",
        "accept",
        "rw-x",
        "--dry-run",
    ]
    text = "run `sh -c '. /e && exec /home/you/bin/review-watch poll --quiet'` now"
    assert inline_command_lines(text) == [["poll", "--quiet"]]
    assert inline_command_lines("`review-watch logs <id> --run`") == [
        ["logs", "rw-abcd2345", "--run"]
    ]


def test_a_wrong_flag_would_be_caught() -> None:
    parser = build_parser(Output(io.StringIO(), io.StringIO(), {}))
    with pytest.raises(_Usage):
        parser.parse_args(["accept", "rw-abcd2345", "--no-such-flag"])


def test_every_command_has_an_example_in_a_shell_block() -> None:
    used = {next(w for w in argv if not w.startswith("-")) for argv in command_lines()}
    assert set(COMMANDS) <= used, set(COMMANDS) - used


# --- pins, exit codes, keys ------------------------------------------------------------


def readme_pins() -> dict[str, str]:
    pins = {}
    for m in re.finditer(r"^\| `(\w[\w-]*)` \|.*\| (\d+\.\d+)\.x \|$", README, re.MULTILINE):
        pins[m[1]] = m[2]
    return pins


def test_pinned_sibling_versions_match_the_pins() -> None:
    pins = readme_pins()
    assert set(pins) == {"forgectl", "review-run", "pr-comment", "jobsctl", "gatectl"}
    for tool, version in pins.items():
        pin = json.loads((ROOT / "tests" / "schemas" / tool / "PIN.json").read_text("utf-8"))
        major, minor, _ = pin["tag"].lstrip("v").split(".")
        assert version == f"{major}.{minor}", tool


_REASON = re.compile(r"^(?:[a-z]+(?:_[a-z]+)+|pre-round)$")


def interface_exit_rows() -> dict[str, str]:
    section = INTERFACE.split("## Exit codes", 1)[1].split("## Output by exit code", 1)[0]
    rows: dict[str, str] = {}
    for code, text in re.findall(r"^\| (\d+) \| (.+?) \|$", section, re.MULTILINE):
        rows.setdefault(code, text)  # the first table; later tables key on a code too
    return rows


def readme_exit_rows(readme: str = README) -> dict[str, tuple[str, str]]:
    section = readme.split("## Troubleshooting", 1)[1].split("The full table", 1)[0]
    rows = re.findall(r"^\| (\d+) \| ([^|]+) \| ([^|]+) \|$", section, re.MULTILINE)
    return {code: (meaning, cause) for code, meaning, cause in rows}


def check_exit_rows(readme: str) -> None:
    interface = interface_exit_rows()
    # the exit 20 reasons are listed in a paragraph of their own, not in the table row
    refusals = INTERFACE.split("Refusal reasons (exit 20):", 1)[1].split("\n", 1)[0]
    rows = readme_exit_rows(readme)
    assert set(rows) == {"0", "2", "10", "11", "12", "13", "20", "21"}
    for code, (meaning, cause) in rows.items():
        assert code in interface, code
        normative = interface[code] + (refusals if code == "20" else "")
        # the meaning's first word names the same condition as the interface row
        assert meaning.split()[0].strip("`") == interface[code].split()[0].strip("`"), (
            code,
            meaning,
        )
        tokens = [x for x in re.findall(r"`([^`]+)`", meaning + " " + cause) if _REASON.match(x)]
        for token in tokens:
            assert f"`{token}`" in normative, (code, token)
    # the reasons a reader acts on are under the right code
    assert "`tool_missing`" in rows["12"][1] and "`tool_too_old`" in rows["12"][1]
    assert "`stale_head`" in rows["20"][1]


def test_readme_exit_codes_are_in_the_interface() -> None:
    check_exit_rows(README)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "| 12 | failed for a reportable reason | `tool_missing`",
            "| 13 | failed for a reportable reason | `tool_missing`",
        ),
        (
            "| 20 | refused, with a `reason` | `stale_head`",
            "| 20 | refused, with a `reason` | `stale_headx`",
        ),
        ("| 13 | needs a human |", "| 13 | refused |"),
        (
            "`state_unsafe`, `all_hosts_failed` |",
            "`state_unsafe`, `all_hosts_failed`, `no_such_reason` |",
        ),
    ],
)
def test_a_drifting_exit_row_would_be_caught(old: str, new: str) -> None:
    assert old in README
    with pytest.raises(AssertionError):
        check_exit_rows(README.replace(old, new))


def test_browse_keys_match_the_interface() -> None:
    section = README.split("### Browse", 1)[1].split("```sh", 1)[0]
    readme_keys = set(re.findall(r"^\| `(.+?)` \|", section, re.MULTILINE))
    assert readme_keys == {
        "q",
        "?",
        "/",
        "enter",
        "r",
        "s",
        "o",
        "tab",
        "a",
        "A",
        "p",
        "e",
        "x",
        "R",
    } | {
        "u",
        "l",
    }
    keys_paragraph = INTERFACE.split("- **Keys:**", 1)[1].split("- **Result file:**", 1)[0]
    for key in readme_keys:
        assert f"`{key}`" in keys_paragraph, key


def test_install_documents_the_tui_extra() -> None:
    assert "uv tool install 'review-watch[tui]'" in README
    assert "pip install 'review-watch[tui]'" in README
    assert "textual" in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_the_allow_auto_approve_gotcha_is_documented() -> None:
    para = next(
        p for p in README.split("\n\n") if p.startswith("**pr-comment must allow it too.**")
    )
    claims = [
        "allow_auto_approve",
        "auto_post_dry_run_failed",
        "auto_approve_disabled",
        "exits 20",
        "both gates are enforced `allow`",
    ]
    for claim in claims:
        assert claim in para, claim
    # each claim has a normative source in the interface
    for source in (
        "`allow_auto_approve: true`",
        "`auto_post_dry_run_failed`",
        "`auto_approve_disabled`",
        "If only the post gate allowed, the review is posted without `--approve`",
        "one `pr-comment review --dry-run`",
    ):
        assert source in INTERFACE, source


# --- prose facts: hooks, reasons, defaults, keys ---------------------------------------


def _ticks(text: str) -> set[str]:
    return set(re.findall(r"`([^`\n]+)`", _FENCE.sub("", text)))


def _table_first_column(markdown: str, heading: str) -> set[str]:
    section = markdown.split(heading, 1)[1]
    section = re.split(r"^#{1,3} ", section, maxsplit=1, flags=re.MULTILINE)[0]
    return set(re.findall(r"^\| `([a-z_-]+)` \|", section, re.MULTILINE))


def check_hook_names(readme: str) -> None:
    section = readme.split("## Hooks and notifications", 1)[1].split("### Notification", 1)[0]
    names = set(re.findall(r"^\| `([a-z-]+)` \|", section, re.MULTILINE))
    stems = {q.stem for q in (ROOT / "schemas" / "hooks").glob("*.json")}
    assert "post-attention" in names
    assert names == stems
    assert "`--hook <name>=<cmd>`" in readme


def check_attention_reasons(readme: str) -> None:
    row = next(r for r in readme.splitlines() if r.startswith("| `post-attention` |"))
    readme_reasons = _ticks(row.split("`reason`:", 1)[1])
    interface = _table_first_column(INTERFACE, "### Attention reasons")
    assert "escalated" in readme_reasons
    assert readme_reasons == interface


def check_skip_reasons(readme: str) -> None:
    interface = _table_first_column(INTERFACE, "### Skip rules")
    # the README names reasons in the first bullet, the rerun note and the troubleshooting bullet
    bullet = next(b for b in readme.split("\n") if b.startswith("- **Nothing happens on `poll`.**"))
    named = {x for x in _ticks(bullet) if _REASON.match(x) or x in interface}
    named &= interface | {"draft"}
    assert {"own_pr", "bot_author", "author_external", "author_rule", "hook_veto"} <= named
    assert named <= interface
    for reason in ("bot_author", "bot_unknown", "own_pr"):  # the permanent skips
        assert f"`{reason}`" in readme
        assert reason in interface


def _days(text: str) -> int:
    return int(text.rstrip("d"))


def schema_default(*path: str) -> Any:
    node: Any = CONFIG_SCHEMA
    for key in path:
        node = node["properties"][key]
    return node["default"]


def check_defaults(readme: str) -> None:
    found = {
        "max_rounds": re.search(r"`max_rounds` reviews per PR \(default (\d+)\)", readme),
        "rounds_per_day": re.search(
            r"`limits.rounds_per_day` reviews started per day \(default (\d+)\)", readme
        ),
        "closed": re.search(r"`retention.closed` \(default (\d+) days\)", readme),
        "log": re.search(r"`retention.log`, default (\d+) days\)", readme),
        "deadline": re.search(r"`poll.deadline` \(default (\d+) minutes\)", readme),
        "hook": re.search(r"and a (\d+) second default timeout", readme),
    }
    assert all(found.values()), [k for k, v in found.items() if not v]
    got = {k: int(v[1]) for k, v in found.items() if v}
    assert got["max_rounds"] == schema_default("max_rounds")
    assert got["rounds_per_day"] == schema_default("limits", "rounds_per_day")
    assert got["closed"] == _days(schema_default("retention", "closed"))
    assert got["log"] == _days(schema_default("retention", "log"))
    assert got["deadline"] == int(schema_default("poll", "deadline").rstrip("m"))
    assert f"{got['hook']}-second default timeout" in INTERFACE
    assert f"default {got['hook']})" in (ROOT / "config.example.yaml").read_text(encoding="utf-8")


def _per_repo_schema() -> dict[str, Any]:
    repos = CONFIG_SCHEMA["properties"]["repos"]
    return repos.get("additionalProperties") or next(iter(repos["patternProperties"].values()))


def config_key_resolves(key: str) -> bool:
    for root in (CONFIG_SCHEMA, _per_repo_schema()):
        node: Any = root
        for part in key.split("."):
            if "properties" not in node or part not in node["properties"]:
                break
            node = node["properties"][part]
        else:
            return True
    return False


def check_config_keys(readme: str) -> None:
    top = set(CONFIG_SCHEMA["properties"])
    keys = {k for k in _ticks(readme) if re.fullmatch(r"[a-z_]+(?:\.[a-z_]+)+", k)}
    keys = {k for k in keys if k.split(".")[0] in top}
    assert "auto_post.enabled" in keys
    assert len(keys) >= 8
    missing = sorted(k for k in keys if not config_key_resolves(k))
    assert not missing, missing


def test_hook_names_match_the_schemas() -> None:
    check_hook_names(README)


def test_attention_reasons_match_the_interface() -> None:
    check_attention_reasons(README)


def test_skip_reasons_match_the_interface() -> None:
    check_skip_reasons(README)


def test_documented_defaults_match_the_schema() -> None:
    check_defaults(README)


def test_config_keys_named_in_prose_exist_in_the_schema() -> None:
    check_config_keys(README)


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (check_hook_names, "| `post-draft` | a draft", "| `post-drafted` | a draft"),
        (check_attention_reasons, "`daily_limit`, `poll_failed`", "`daily_cap`, `poll_failed`"),
        (check_attention_reasons, "`post_failed` |", "`post_failed`, `extra` |"),
        (check_skip_reasons, "`hook_veto`, and others", "`hook_vet`, and others"),
        (check_defaults, "(default 90 days)", "(default 30 days)"),
        (
            check_defaults,
            "`max_rounds` reviews per PR (default 3)",
            "`max_rounds` reviews per PR (default 4)",
        ),
        (check_defaults, "a 30 second default timeout", "a 60 second default timeout"),
        (check_config_keys, "`limits.rounds_per_day`", "`limits.rounds_a_day`"),
    ],
)
def test_prose_drift_would_be_caught(check: Any, old: str, new: str) -> None:
    assert old in README, old
    with pytest.raises(AssertionError):
        check(README.replace(old, new))


# --- links -----------------------------------------------------------------------------


def slugs(markdown: str) -> set[str]:
    """GitHub's anchors: headings outside code fences; a repeated heading gets -1, -2, ..."""
    body = _FENCE.sub("", markdown)
    out: set[str] = set()
    seen: dict[str, int] = {}
    for m in re.finditer(r"^#{1,6} (.+?)\s*$", body, re.MULTILINE):
        s = re.sub(r"[^\w\- ]", "", m[1].lower().replace("`", "")).replace(" ", "-")
        n = seen.get(s, 0)
        seen[s] = n + 1
        out.add(s if n == 0 else f"{s}-{n}")
    return out


def test_slugs_follow_the_github_rules() -> None:
    text = "# A b\n\n```sh\n# not a heading\n```\n\n## `C` d\n\n## A b\n\n## A b\n"
    assert slugs(text) == {"a-b", "c-d", "a-b-1", "a-b-2"}


def test_relative_links_and_anchors_resolve() -> None:
    cache: dict[Path, set[str]] = {}
    links = re.findall(r"\]\(([^)\s]+)\)", README)
    assert len(links) > 20
    for link in links:
        if re.match(r"[a-z]+://", link):
            continue
        path_part, _, anchor = link.partition("#")
        target = ROOT / path_part if path_part else ROOT / "README.md"
        assert target.exists(), link
        if anchor:
            if target not in cache:
                cache[target] = slugs(target.read_text(encoding="utf-8"))
            assert anchor in cache[target], link


def test_documents_named_by_the_issue_are_linked() -> None:
    for name in ("docs/interface.md", "docs/design.md", "docs/live-tests.md"):
        assert f"]({name})" in README, name


def test_no_secret_shaped_or_private_hosts_in_readme_and_examples() -> None:
    texts = [README] + [p.read_text(encoding="utf-8") for p in EXAMPLES.rglob("*") if p.is_file()]
    for text in texts:
        assert not re.search(r"gh[pousr]_[A-Za-z0-9]{20,}|glpat-|sk-ant-|AKIA[0-9A-Z]{12}", text)
        for host in re.findall(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", text):
            if host.endswith((".com", ".org", ".net", ".io", ".dev")):
                assert host.split(".")[-2] in {
                    "example",
                    "github",
                    "textualize",
                    "claude",
                    "anthropic",
                }, host


# --- examples --------------------------------------------------------------------------


def example_configs() -> list[Path]:
    return sorted(EXAMPLES.glob("config.*.yaml"))


def test_example_configs_exist_and_validate(tmp_path: Path) -> None:
    names = {p.name for p in example_configs()}
    assert names == {
        "config.minimal.yaml",
        "config.notifications.yaml",
        "config.auto-post.yaml",
    }
    for p in example_configs():
        check_config(tmp_path, p.read_text(encoding="utf-8"))


def test_readme_config_blocks_equal_the_example_files() -> None:
    files = {
        yaml.dump(yaml.safe_load(p.read_text("utf-8")), sort_keys=True) for p in example_configs()
    }
    for block in marked("config"):
        assert yaml.dump(yaml.safe_load(block), sort_keys=True) in files


def test_example_hook_scripts_are_named_in_the_example_config() -> None:
    cfg = (EXAMPLES / "config.notifications.yaml").read_text(encoding="utf-8")
    for script in (EXAMPLES / "hooks").glob("*.sh"):
        assert script.name in cfg
        assert script.name in README
        assert script.read_text(encoding="utf-8").splitlines()[1].startswith("# EXAMPLE")


@pytest.mark.parametrize("script", sorted((EXAMPLES / "hooks").glob("*.sh")), ids=lambda p: p.name)
def test_example_hook_scripts_have_valid_shell_syntax(script: Path) -> None:
    sh = shutil.which("sh")
    assert sh
    subprocess.run([sh, "-n", str(script)], check=True, timeout=15)  # noqa: S603


# A missing jq skips these locally, but never in CI (GitHub's ubuntu runners ship jq): there the
# scripts run, `run_script` asserts jq is found, and a missing jq fails instead of skipping.
needs_jq = pytest.mark.skipif(
    shutil.which("jq") is None and not os.environ.get("CI"),
    reason="the example scripts need jq",
)


def run_script(
    script: str, payload: dict[str, Any], tmp_path: Path, *, fake_notifier: bool = True
) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    record = tmp_path / "notify.args"
    if fake_notifier:
        fake = bindir / "notify-send"
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {shlex.quote(str(record))}\n')
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    jq = shutil.which("jq")
    assert jq
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    link = tools / "jq"
    if not link.exists():
        link.symlink_to(jq)
    path = f"{bindir}:{tools}:/usr/bin:/bin" if fake_notifier else f"{tools}:/usr/bin:/bin"
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "PATH": path}
    return subprocess.run(  # noqa: S603
        ["/bin/sh", str(EXAMPLES / "hooks" / script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


@needs_jq
def test_notify_script_passes_the_text_without_interpreting_it(tmp_path: Path) -> None:
    text = "-n review-watch: stale on host/x#1; $(touch pwned) `id`"
    r = run_script("notify.sh", {"text": text}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "notify.args").read_text().splitlines() == ["--", "review-watch", text]
    assert not (tmp_path / "pwned").exists()


@needs_jq
def test_notify_script_does_nothing_without_a_template(tmp_path: Path) -> None:
    r = run_script("notify.sh", {"tool": "review-watch"}, tmp_path)
    assert r.returncode == 0
    assert not (tmp_path / "notify.args").exists()


@needs_jq
def test_notify_script_falls_back_to_stderr(tmp_path: Path) -> None:
    r = run_script("notify.sh", {"text": "hello"}, tmp_path, fake_notifier=False)
    assert (r.returncode, r.stderr) == (0, "hello\n")


@needs_jq
@pytest.mark.parametrize(("tier", "exit_code"), [(0, 0), (1, 0), (2, 0), (3, 13)])
def test_pre_round_script_escalates_only_tier_3(tmp_path: Path, tier: int, exit_code: int) -> None:
    (block,) = marked("hook pre-round")
    payload = json.loads(block) | {"tier": tier}
    r = run_script("pre-round-escalate-tier3.sh", payload, tmp_path)
    assert r.returncode == exit_code


@needs_jq
def test_pre_round_script_fails_closed_on_an_unknown_shape(tmp_path: Path) -> None:
    r = run_script("pre-round-escalate-tier3.sh", {"tier": "high"}, tmp_path)
    assert r.returncode == 1
    r = run_script("pre-round-escalate-tier3.sh", {}, tmp_path)
    assert r.returncode == 1


def test_readme_downgrade_note_says_to_delete_the_nudge_keys() -> None:
    assert "delete the `cron.nudge` and `poll.nudge_gap` keys" in README
    assert "the cron lines source it before `poll`" in README
