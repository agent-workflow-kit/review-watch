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
    assert README.count("<!-- check:") == 6  # a marker the regex misses would skip a block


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


def test_readme_cron_block_is_what_cron_install_writes() -> None:
    (block,) = marked("cron-block")
    lines = block.splitlines()
    spec = cron.parse_block(lines)
    assert cron.render_block(spec) == lines
    assert spec.schedule == "*/5 * * * *"  # the documented default


# --- shell blocks parse with the real parser -------------------------------------------


def command_lines() -> list[list[str]]:
    out: list[list[str]] = []
    for block in shell_blocks():
        for raw in block.splitlines():
            line = raw.strip()
            if line.startswith("review-watch "):
                out.append(shlex.split(line)[1:])
    return out


def test_every_readme_command_parses() -> None:
    lines = command_lines()
    assert len(lines) >= 20
    for argv in lines:
        parser = build_parser(Output(io.StringIO(), io.StringIO(), {}))
        try:
            parser.parse_args(argv)
        except _Usage as exc:
            raise AssertionError(
                f"README command does not parse: review-watch {argv}: {exc}"
            ) from exc


def test_a_wrong_flag_would_be_caught() -> None:
    parser = build_parser(Output(io.StringIO(), io.StringIO(), {}))
    with pytest.raises(_Usage):
        parser.parse_args(["accept", "rw-abcd2345", "--no-such-flag"])


def test_every_command_has_an_example_in_a_shell_block() -> None:
    used = {next(w for w in argv if not w.startswith("-")) for argv in command_lines()}
    assert set(COMMANDS) <= used, set(COMMANDS) - used


def test_readme_lists_every_command_in_the_commands_table() -> None:
    for name in COMMANDS:
        assert f"review-watch {name}" in README, name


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


def test_readme_exit_codes_are_in_the_interface() -> None:
    interface = dict(re.findall(r"^\| (\d+) \| (.+?) \|$", INTERFACE, re.MULTILINE))
    section = README.split("## Troubleshooting", 1)[1].split("The full table", 1)[0]
    readme = re.findall(r"^\| (\d+) \| ([^|]+) \|", section, re.MULTILINE)
    assert {code for code, _ in readme} == {"0", "2", "10", "11", "12", "13", "20", "21"}
    for code, _ in readme:
        assert code in interface, code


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
    assert "allow_auto_approve" in README
    assert "auto_post_dry_run_failed" in README
    assert "allow_auto_approve" in INTERFACE  # the claim has a normative source


# --- links -----------------------------------------------------------------------------


def slugs(markdown: str) -> set[str]:
    out = set()
    for m in re.finditer(r"^#{1,6} (.+?)\s*$", markdown, re.MULTILINE):
        s = re.sub(r"[^\w\- ]", "", m[1].lower().replace("`", "")).replace(" ", "-")
        out.add(s)
    return out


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


needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="the example scripts need jq")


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
