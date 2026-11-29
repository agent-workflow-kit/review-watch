"""Notification templates in the config (docs/interface.md, Config and Config validation; #47).

`templates` is a global map from a post hook name to a template. Every refusal names
`templates.<hook>` (or the layer that cannot set it) and never quotes the template.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from review_watch.config import ConfigError, LoadedConfig, load_config

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "schemas" / "config.json").read_text(encoding="utf-8"))
HOST = "git.example.com"
MINIMAL = f"hosts: [{HOST}]\n"
SECRET = "hunter2-do-not-echo"


@pytest.fixture(autouse=True)
def _no_review_watch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("REVIEW_WATCH_"):
            monkeypatch.delenv(name)


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def load_text(tmp_path: Path, text: str, **kw: Any) -> LoadedConfig:
    p = put(tmp_path / "explicit" / "config.yaml", text)
    (tmp_path / "explicit").chmod(0o700)
    return load_config(p, **kw)


def doc(templates: Any, extra: str = "") -> str:
    return MINIMAL + extra + yaml.safe_dump({"templates": templates})


def fails(tmp_path: Path, text: str, **kw: Any) -> ConfigError:
    with pytest.raises(ConfigError) as exc:
        load_text(tmp_path, text, **kw)
    return exc.value


def test_no_templates_by_default(tmp_path: Path) -> None:
    assert load_text(tmp_path, MINIMAL).settings.templates.by_hook() == {}
    assert load_text(tmp_path, MINIMAL + "templates: {}\n").settings.templates.by_hook() == {}


def test_each_post_hook_template_is_read(tmp_path: Path) -> None:
    mapping = {
        "post-draft": "d {{pr}}",
        "post-attention": "a {{reason}} {{details.code}}",
        "post-post": "p {{actor}}\n\tline two",
    }
    loaded = load_text(tmp_path, doc(mapping))
    assert loaded.settings.templates.by_hook() == mapping


def test_the_example_file_has_no_active_templates(tmp_path: Path) -> None:
    assert load_config(ROOT / "config.example.yaml").settings.templates.by_hook() == {}


def test_the_example_files_templates_block_compiles_when_uncommented(tmp_path: Path) -> None:
    lines = (ROOT / "config.example.yaml").read_text(encoding="utf-8").splitlines()
    start = lines.index("# templates:")
    block = ["templates:"]
    for ln in lines[start + 1 :]:
        if not ln.startswith("#   post-"):
            break
        block.append(ln[1:])
    assert len(block) == 4, block
    loaded = load_text(tmp_path, MINIMAL + "\n".join(block) + "\n")
    assert set(loaded.settings.templates.by_hook()) == {"post-draft", "post-attention", "post-post"}


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "x" * 1025,
        "{{nope}}",
        "{{ pr }}",
        "{{pr",
        "{{labels}}",
        "{{reason}}",
        "{{pr}}" * 33,
        "a\x1bb",
        "a‮b",
        "a\r\nb",
        "a\u00a0b",
        "a\u2028b",
    ],
)
def test_a_bad_template_is_config_invalid_with_its_key_and_never_its_text(
    tmp_path: Path, bad: str
) -> None:
    err = fails(tmp_path, doc({"post-draft": bad}))
    assert err.key == "templates.post-draft"
    assert err.details()["key"] == "templates.post-draft"
    assert bad.strip() == "" or bad not in str(err)


def test_the_message_never_holds_the_template_text(tmp_path: Path) -> None:
    err = fails(tmp_path, doc({"post-post": f"{SECRET} {{{{{SECRET}}}}}"}))
    assert err.key == "templates.post-post" and SECRET not in str(err)


@pytest.mark.parametrize("bad", [None, 5, True, ["x"], {"a": 1}])
def test_a_template_must_be_a_string(tmp_path: Path, bad: Any) -> None:
    assert fails(tmp_path, doc({"post-post": bad})).key == "templates.post-post"


def test_pre_round_has_no_template(tmp_path: Path) -> None:
    err = fails(tmp_path, doc({"pre-round": "x"}))
    assert err.key == "templates.pre-round"
    assert "pre-round" in err.message and "notification" in err.message


def test_an_unknown_hook_name_is_refused(tmp_path: Path) -> None:
    assert fails(tmp_path, doc({"post-nope": "x"})).key == "templates.post-nope"


def test_templates_must_be_a_mapping(tmp_path: Path) -> None:
    assert fails(tmp_path, MINIMAL + "templates: [x]\n").key == "templates"


def test_a_per_repo_templates_key_is_refused(tmp_path: Path) -> None:
    text = MINIMAL + f"repos:\n  {HOST}/team/svc:\n    templates:\n      post-draft: x\n"
    err = fails(tmp_path, text)
    assert err.key == f"repos[{HOST}/team/svc].templates" and "global only" in err.message


@pytest.mark.parametrize("key", ["templates.post-draft", "templates"])
def test_a_flag_cannot_set_templates(tmp_path: Path, key: str) -> None:
    value: Any = "x" if key.endswith("draft") else {"post-draft": "x"}
    err = fails(tmp_path, MINIMAL, flags={key: value})
    assert err.key == key and "global only" in err.message


@pytest.mark.parametrize(
    "name",
    ["REVIEW_WATCH_TEMPLATES", "REVIEW_WATCH_TEMPLATES__POST_DRAFT"],
)
def test_the_environment_cannot_set_templates(tmp_path: Path, name: str) -> None:
    err = fails(tmp_path, MINIMAL, env={name: "x"})
    assert err.key.startswith("templates") and "environment" in err.message


def test_drop_ins_replace_per_hook_name(tmp_path: Path) -> None:
    base = tmp_path / "cfg" / "review-watch"
    put(base / "config.yaml", doc({"post-draft": "one", "post-post": "keep"}, ""))
    put(base / "config.d" / "10.yaml", yaml.safe_dump({"templates": {"post-draft": "two"}}))
    put(base / "config.d" / "20.yaml", yaml.safe_dump({"templates": {"post-attention": "new"}}))
    for d in (base.parent, base, base / "config.d"):
        d.chmod(0o700)
    loaded = load_config(env={"XDG_CONFIG_HOME": str(base.parent), "HOME": str(tmp_path)})
    assert loaded.settings.templates.by_hook() == {
        "post-draft": "two",
        "post-post": "keep",
        "post-attention": "new",
    }


def test_a_bad_drop_in_template_blames_that_file(tmp_path: Path) -> None:
    base = tmp_path / "cfg" / "review-watch"
    put(base / "config.yaml", doc({"post-draft": "fine"}))
    bad = put(base / "config.d" / "10.yaml", yaml.safe_dump({"templates": {"post-draft": "{{x}}"}}))
    for d in (base.parent, base, base / "config.d"):
        d.chmod(0o700)
    with pytest.raises(ConfigError) as exc:
        load_config(env={"XDG_CONFIG_HOME": str(base.parent), "HOME": str(tmp_path)})
    assert exc.value.key == "templates.post-draft"
    assert exc.value.problems[0].source == str(bad)


def test_config_sha256_covers_the_templates(tmp_path: Path) -> None:
    plain = load_text(tmp_path, MINIMAL).sha256
    one = load_text(tmp_path, doc({"post-draft": "a"})).sha256
    two = load_text(tmp_path, doc({"post-draft": "b"})).sha256
    assert len({plain, one, two}) == 3
    assert one == load_text(tmp_path, doc({"post-draft": "a"})).sha256


def test_the_schema_accepts_the_map_and_refuses_the_rest() -> None:
    check = jsonschema.Draft202012Validator(SCHEMA).is_valid
    base = {"hosts": [HOST]}
    assert check({**base, "templates": {"post-draft": "x", "post-post": "y"}})
    assert check({**base, "templates": {}})
    assert not check({**base, "templates": {"pre-round": "x"}})
    assert not check({**base, "templates": {"post-draft": ""}})
    assert not check({**base, "templates": {"post-draft": "x" * 1025}})
    assert not check({**base, "templates": {"post-draft": 5}})
    assert not check({**base, "repos": {f"{HOST}/a/b": {"templates": {"post-draft": "x"}}}})
