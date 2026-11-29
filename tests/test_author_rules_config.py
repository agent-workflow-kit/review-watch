"""Per-author rules in the config (docs/interface.md, Config and Config validation; D-23, #46).

The `authors` map is global only and restrict-only: every refusal names `authors.<id>.<key>`,
a loosening value points at the trust lists, and nothing but the strictest reading survives.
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
KEY = f"{HOST}:1001"
MINIMAL = f"hosts: [{HOST}]\n"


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


def authors_doc(authors: Any, extra: str = "") -> str:
    return MINIMAL + extra + yaml.safe_dump({"authors": authors})


def fails(tmp_path: Path, text: str, **kw: Any) -> ConfigError:
    with pytest.raises(ConfigError) as exc:
        load_text(tmp_path, text, **kw)
    return exc.value


# --- the happy path --------------------------------------------------------------------------


def test_an_empty_or_missing_map_is_the_default(tmp_path: Path) -> None:
    assert load_text(tmp_path, MINIMAL).settings.authors == {}
    assert load_text(tmp_path, MINIMAL + "authors: {}\n").settings.authors == {}


def test_every_entry_key_is_read(tmp_path: Path) -> None:
    doc = authors_doc(
        {
            KEY: {
                "start": "skip",
                "auto_post": False,
                "auto_approve": False,
                "max_post_tier": 0,
                "max_approve_tier": 0,
            }
        }
    )
    e = load_text(tmp_path, doc).settings.authors[KEY]
    assert (e.start, e.auto_post, e.auto_approve) == ("skip", False, False)
    assert (e.max_post_tier, e.max_approve_tier) == (0, 0)


@pytest.mark.parametrize(
    "entry",
    [
        {"start": "skip"},
        {"auto_post": False},
        {"auto_approve": False},
        {"max_post_tier": 1},
        {"max_approve_tier": 0},
    ],
)
def test_each_single_key_entry_is_valid(tmp_path: Path, entry: dict[str, Any]) -> None:
    s = load_text(tmp_path, authors_doc({KEY: entry})).settings
    assert list(s.authors) == [KEY]


def test_a_tier_equal_to_the_global_value_is_valid(tmp_path: Path) -> None:
    doc = authors_doc({KEY: {"max_post_tier": 2, "max_approve_tier": 1}}, "max_post_tier: 2\n")
    doc = doc.replace("max_post_tier: 2\n", "max_post_tier: 2\nmax_approve_tier: 1\n", 1)
    assert load_text(tmp_path, doc).settings.authors[KEY].max_post_tier == 2


def test_a_tier_above_the_repo_value_is_valid(tmp_path: Path) -> None:
    doc = authors_doc({KEY: {"max_post_tier": 1}}) + (
        f"repos:\n  {HOST}/t/s:\n    max_post_tier: 0\n"
    )
    assert load_text(tmp_path, doc).settings.authors[KEY].max_post_tier == 1


def test_a_thousand_entries_load_and_a_thousand_and_one_do_not(tmp_path: Path) -> None:
    many = {f"{HOST}:{i}": {"start": "skip"} for i in range(1000)}
    assert len(load_text(tmp_path, authors_doc(many)).settings.authors) == 1000
    many[f"{HOST}:1000"] = {"start": "skip"}
    e = fails(tmp_path, authors_doc(many))
    assert e.key == "authors"


# --- refusals name authors.<id>.<key> ---------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "key"),
    [
        ({"start": "review"}, "start"),
        ({"start": "Skip"}, "start"),
        ({"start": True}, "start"),
        ({"start": None}, "start"),
        ({"auto_post": True}, "auto_post"),
        ({"auto_post": "false"}, "auto_post"),
        ({"auto_post": 0}, "auto_post"),
        ({"auto_post": None}, "auto_post"),
        ({"auto_approve": True}, "auto_approve"),
        ({"auto_approve": 0}, "auto_approve"),
        ({"max_post_tier": 4}, "max_post_tier"),
        ({"max_post_tier": -1}, "max_post_tier"),
        ({"max_post_tier": True}, "max_post_tier"),
        ({"max_post_tier": "1"}, "max_post_tier"),
        ({"max_post_tier": 1.0}, "max_post_tier"),
        ({"max_post_tier": None}, "max_post_tier"),
        ({"max_approve_tier": 9}, "max_approve_tier"),
    ],
)
def test_a_bad_value_names_the_entry_key(tmp_path: Path, entry: dict[str, Any], key: str) -> None:
    e = fails(tmp_path, authors_doc({KEY: entry}))
    assert e.key == f"authors.{KEY}.{key}", str(e)


@pytest.mark.parametrize(
    "entry",
    [{"start": "review"}, {"auto_post": True}, {"auto_approve": True}],
)
def test_a_loosening_value_names_the_trust_list(tmp_path: Path, entry: dict[str, Any]) -> None:
    e = fails(tmp_path, authors_doc({KEY: entry}))
    assert "auto_approve.trusted_author_ids" in e.message


def test_a_tier_above_the_global_value_is_refused_with_the_hint(tmp_path: Path) -> None:
    e = fails(tmp_path, authors_doc({KEY: {"max_post_tier": 2}}))
    assert e.key == f"authors.{KEY}.max_post_tier"
    assert "global value 1" in e.message and "auto_approve.trusted_author_ids" in e.message
    e = fails(tmp_path, authors_doc({KEY: {"max_approve_tier": 1}}))
    assert e.key == f"authors.{KEY}.max_approve_tier" and "global value 0" in e.message


def test_a_tier_above_a_flag_lowered_global_value_is_refused(tmp_path: Path) -> None:
    doc = authors_doc({KEY: {"max_post_tier": 1}})
    with pytest.raises(ConfigError) as exc:
        load_text(tmp_path, doc, flags={"max_post_tier": 0})
    assert exc.value.key == f"authors.{KEY}.max_post_tier"


def test_an_empty_entry_is_refused(tmp_path: Path) -> None:
    for entry in ({}, None, [], "skip"):
        e = fails(tmp_path, authors_doc({KEY: entry}))
        assert e.key == f"authors.{KEY}", str(e)


def test_an_empty_entry_message_lists_the_keys(tmp_path: Path) -> None:
    e = fails(tmp_path, authors_doc({KEY: {}}))
    assert "at least one of" in e.message and "max_approve_tier" in e.message


def test_an_unknown_entry_key_is_refused(tmp_path: Path) -> None:
    e = fails(tmp_path, authors_doc({KEY: {"start": "skip", "max_tier": 1}}))
    assert e.key == f"authors.{KEY}.max_tier" and e.message == "unknown key"


def test_a_host_that_is_not_in_hosts_is_refused(tmp_path: Path) -> None:
    e = fails(tmp_path, authors_doc({"other.example.com:5": {"start": "skip"}}))
    assert e.key == "authors.other.example.com:5" and "hosts" in e.message


@pytest.mark.parametrize(
    "key",
    [
        "1001",  # no host
        f"{HOST}:",  # empty id
        f":{'1'}",  # empty host
        f"{HOST.upper()}:1001",  # host case is not folded
        f"{HOST}:1001 ",  # trailing space
        f" {HOST}:1001",
        f"{HOST}:10\n01",
        f"{HOST}:10\x0001",
        f"{HOST}:\u0661\u0660",  # non-ASCII digits
        f"{HOST}:{'1' * 129}",  # too long
        f"{HOST}/team:1001",  # a repo id is not a key
        "octocat",  # a login is not a key
        f"{HOST}:é",
    ],
)
def test_a_hostile_key_is_refused_and_never_echoed_raw(tmp_path: Path, key: str) -> None:
    e = fails(tmp_path, authors_doc({key: {"start": "skip"}}))
    assert e.key.startswith("authors")
    assert e.key.isascii() and e.key.isprintable(), ascii(e.key)
    assert "\n" not in str(e) and "\x00" not in str(e)


def test_a_huge_key_is_refused_without_echoing_it_whole(tmp_path: Path) -> None:
    e = fails(tmp_path, authors_doc({HOST + ":" + "9" * 100000: {"start": "skip"}}))
    assert len(e.key) < 300 and len(str(e)) < 600


def test_keys_that_differ_only_in_case_are_distinct_and_the_host_must_be_lowercase(
    tmp_path: Path,
) -> None:
    # the id grammar is case-sensitive ("Ab" and "aB" are two accounts), the host is lowercase
    doc = authors_doc({f"{HOST}:Ab": {"start": "skip"}, f"{HOST}:aB": {"auto_post": False}})
    s = load_text(tmp_path, doc).settings
    assert set(s.authors) == {f"{HOST}:Ab", f"{HOST}:aB"}


def test_a_duplicate_key_in_one_file_is_a_yaml_refusal(tmp_path: Path) -> None:
    text = MINIMAL + f"authors:\n  {KEY}:\n    start: skip\n  {KEY}:\n    auto_post: false\n"
    with pytest.raises(ConfigError) as exc:
        load_text(tmp_path, text)
    assert "duplicate key" in exc.value.message


def test_authors_must_be_a_mapping(tmp_path: Path) -> None:
    for value in ([KEY], KEY, 3, True):
        e = fails(tmp_path, MINIMAL + yaml.safe_dump({"authors": value}))
        assert e.key == "authors", str(e)


# --- global only ------------------------------------------------------------------------------


def test_a_per_repo_authors_key_is_refused(tmp_path: Path) -> None:
    text = MINIMAL + f"repos:\n  {HOST}/t/s:\n    authors:\n      {KEY}:\n        start: skip\n"
    e = fails(tmp_path, text)
    assert e.key == f"repos[{HOST}/t/s].authors" and "global only" in e.message


def test_a_flag_on_authors_is_refused(tmp_path: Path) -> None:
    for flag in ("authors", f"authors.{KEY}.start", f"authors.{KEY}"):
        with pytest.raises(ConfigError) as exc:
            load_text(tmp_path, authors_doc({KEY: {"start": "skip"}}), flags={flag: "skip"})
        assert exc.value.key == flag and "flag" in exc.value.message


def test_the_environment_cannot_set_authors(tmp_path: Path) -> None:
    for name in ("REVIEW_WATCH_AUTHORS", f"REVIEW_WATCH_AUTHORS__{KEY.upper()}__START"):
        with pytest.raises(ConfigError) as exc:
            load_text(tmp_path, MINIMAL, env={name: "skip"})
        assert exc.value.key.startswith("authors")
        assert "environment" in exc.value.message


# --- drop-ins merge per entry -----------------------------------------------------------------


def _confdir(home: Path) -> Path:
    d = home / ".config" / "review-watch"
    d.mkdir(parents=True, mode=0o700, exist_ok=True)
    d.chmod(0o700)
    return d


def _env(home: Path) -> dict[str, str]:
    return {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}


def test_dropins_merge_per_entry_and_a_later_field_replaces(
    tmp_path: Path, isolated_home: Path
) -> None:
    d = _confdir(isolated_home)
    put(d / "config.yaml", authors_doc({KEY: {"start": "skip", "auto_post": False}}))
    other = f"{HOST}:7"
    put(
        d / "config.d" / "10.yaml",
        yaml.safe_dump({"authors": {KEY: {"max_post_tier": 0}, other: {"auto_approve": False}}}),
    )
    put(d / "config.d" / "20.yaml", yaml.safe_dump({"authors": {KEY: {"max_post_tier": 1}}}))
    (d / "config.d").chmod(0o700)
    s = load_config(env=_env(isolated_home)).settings
    e = s.authors[KEY]
    assert (e.start, e.auto_post, e.max_post_tier) == ("skip", False, 1)
    assert s.authors[other].auto_approve is False


def test_a_dropin_cannot_loosen_by_value(tmp_path: Path, isolated_home: Path) -> None:
    d = _confdir(isolated_home)
    put(d / "config.yaml", authors_doc({KEY: {"start": "skip"}}))
    put(d / "config.d" / "10.yaml", yaml.safe_dump({"authors": {KEY: {"start": "review"}}}))
    (d / "config.d").chmod(0o700)
    with pytest.raises(ConfigError) as exc:
        load_config(env=_env(isolated_home))
    assert exc.value.key == f"authors.{KEY}.start"
    assert "10.yaml" in str(exc.value)


# --- config_sha256 ----------------------------------------------------------------------------


def test_sha_covers_the_map_and_ignores_order(tmp_path: Path) -> None:
    a = load_text(tmp_path, authors_doc({KEY: {"start": "skip"}}))
    b = load_text(tmp_path, authors_doc({KEY: {"auto_post": False}}))
    c = load_text(tmp_path, authors_doc({KEY: {"start": "skip"}, f"{HOST}:2": {"start": "skip"}}))
    d = load_text(tmp_path, authors_doc({f"{HOST}:2": {"start": "skip"}, KEY: {"start": "skip"}}))
    base = load_text(tmp_path, MINIMAL)
    assert len({a.sha256, b.sha256, c.sha256, base.sha256}) == 4
    assert c.sha256 == d.sha256


def test_an_empty_map_has_the_digest_of_no_map(tmp_path: Path) -> None:
    assert (
        load_text(tmp_path, MINIMAL).sha256 == load_text(tmp_path, MINIMAL + "authors: {}\n").sha256
    )


def test_loading_is_idempotent(tmp_path: Path) -> None:
    doc = authors_doc({KEY: {"start": "skip", "max_post_tier": 0}})
    a, b = load_text(tmp_path, doc), load_text(tmp_path, doc)
    assert a.settings == b.settings and a.sha256 == b.sha256


# --- the schema agrees with the loader --------------------------------------------------------


def _valid(doc: Any) -> bool:
    return jsonschema.Draft202012Validator(SCHEMA).is_valid({"hosts": [HOST], "authors": doc})


def test_the_schema_accepts_what_the_loader_accepts() -> None:
    assert _valid({})
    assert _valid({KEY: {"start": "skip", "auto_post": False, "max_post_tier": 3}})
    assert _valid({f"{HOST}:Ab_=.+-/:x": {"auto_approve": False}})


@pytest.mark.parametrize(
    "doc",
    [
        {KEY: {}},
        {KEY: {"start": "review"}},
        {KEY: {"auto_post": True}},
        {KEY: {"auto_approve": True}},
        {KEY: {"max_post_tier": 4}},
        {KEY: {"max_approve_tier": -1}},
        {KEY: {"x": 1, "start": "skip"}},
        {"octocat": {"start": "skip"}},
        {f"{HOST.upper()}:1": {"start": "skip"}},
        {f"{HOST}:{'1' * 129}": {"start": "skip"}},
        {f"{HOST}:{i}": {"start": "skip"} for i in range(1001)},
    ],
)
def test_the_schema_refuses_what_the_loader_refuses(doc: Any, tmp_path: Path) -> None:
    assert not _valid(doc)
    with pytest.raises(ConfigError):
        load_text(tmp_path, authors_doc(doc))


def test_the_per_repo_schema_has_no_authors() -> None:
    repo = next(iter(SCHEMA["properties"]["repos"]["patternProperties"].values()))
    assert "authors" not in repo["properties"]


def test_the_schema_entry_has_no_defaults() -> None:
    entry = SCHEMA["$defs"]["author_rule"]
    assert entry["minProperties"] == 1 and entry["additionalProperties"] is False
    assert not any("default" in v for v in entry["properties"].values())
    assert SCHEMA["properties"]["authors"]["maxProperties"] == 1000


def test_the_example_config_carries_a_commented_authors_example() -> None:
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert "# authors:" in text
    uncommented = [ln for ln in text.splitlines() if ln.startswith("authors:")]
    assert uncommented == []


# --- review round 1 -----------------------------------------------------------------------------


def test_a_port_host_with_a_non_empty_map_is_refused_naming_the_host(tmp_path: Path) -> None:
    doc = f"hosts: [{HOST}, 'ghe.example.com:8443']\n" + yaml.safe_dump(
        {"authors": {KEY: {"start": "skip"}}}
    )
    e = fails(tmp_path, doc)
    assert e.key == "hosts[1]", e.key
    assert "port" in e.message and "authors" in e.message


def test_a_port_host_with_an_empty_or_missing_map_still_loads(tmp_path: Path) -> None:
    base = f"hosts: [{HOST}, 'ghe.example.com:8443']\n"
    assert load_text(tmp_path, base).settings.authors == {}
    assert load_text(tmp_path, base + "authors: {}\n").settings.authors == {}


@pytest.mark.parametrize("bad", [f"{HOST}:1001\n", f"{HOST}:1001 ", f"\n{HOST}:1001"])
def test_the_schema_refuses_a_key_with_a_trailing_newline_like_the_loader(
    bad: str, tmp_path: Path
) -> None:
    assert not _valid({bad: {"start": "skip"}})
    with pytest.raises(ConfigError):
        load_text(tmp_path, authors_doc({bad: {"start": "skip"}}))


def test_the_schema_refuses_a_trusted_author_id_with_a_trailing_newline() -> None:
    def ok(i: str) -> bool:
        doc = {"hosts": [HOST], "auto_approve": {"trusted_author_ids": [i]}}
        return jsonschema.Draft202012Validator(SCHEMA).is_valid(doc)

    assert ok(f"{HOST}:1001")
    assert not ok(f"{HOST}:1001\n")


def test_an_empty_entry_in_a_later_dropin_merges_per_field_and_changes_nothing(
    tmp_path: Path, isolated_home: Path
) -> None:
    d = _confdir(isolated_home)
    put(d / "config.yaml", authors_doc({KEY: {"start": "skip", "max_post_tier": 1}}))
    put(d / "config.d" / "10.yaml", yaml.safe_dump({"authors": {KEY: {}}}))
    (d / "config.d").chmod(0o700)
    e = load_config(env=_env(isolated_home)).settings.authors[KEY]
    assert (e.start, e.max_post_tier) == ("skip", 1)
    put(d / "config.d" / "20.yaml", yaml.safe_dump({"authors": {KEY: {"max_post_tier": 0}}}))
    e = load_config(env=_env(isolated_home)).settings.authors[KEY]
    assert (e.start, e.max_post_tier) == ("skip", 0)


def test_key_escaping_applies_to_every_key_family_in_messages(tmp_path: Path) -> None:
    # repos.<id>: a control character never reaches the message, a long id is cut
    rid = f"{HOST}/o/\x07bad"
    e = fails(tmp_path, MINIMAL + yaml.safe_dump({"repos": {rid: {"bogus": 1}}}))
    assert e.key.isascii() and e.key.isprintable() and "\\x07" in e.key, ascii(e.key)
    long_rid = f"{HOST}/o/" + "x" * 500 + "\n"
    e = fails(tmp_path, MINIMAL + yaml.safe_dump({"repos": {long_rid: {"bogus": 1}}}))
    assert e.key.isprintable() and len(e.key) < 200, len(e.key)
    # an unknown top-level key
    e = fails(tmp_path, MINIMAL + yaml.safe_dump({"bogus\x1b[31m": 1}))
    assert e.key.isascii() and e.key.isprintable() and "\\x1b" in e.key, ascii(e.key)
    e = fails(tmp_path, MINIMAL + yaml.safe_dump({"k" * 500 + "\n": 1}))
    assert e.key.isprintable() and len(e.key) < 200, len(e.key)
