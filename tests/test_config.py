"""Config loading: layers, precedence, permissions, validation, environment and hostile input."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from review_watch import config as cfg
from review_watch.config import ConfigError, LoadedConfig, load_config
from tests import pass_env_corpus

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.yaml"
SCHEMA = json.loads((ROOT / "schemas" / "config.json").read_text(encoding="utf-8"))

MINIMAL = "hosts: [git.example.com]\n"


@pytest.fixture(autouse=True)
def _no_review_watch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's REVIEW_WATCH_* variables must never change a result."""
    for name in list(os.environ):
        if name.startswith("REVIEW_WATCH_"):
            monkeypatch.delenv(name)


def base_env() -> dict[str, str]:
    """The minimal environment the loader needs to find the default config directory."""
    return {k: os.environ[k] for k in ("HOME", "XDG_CONFIG_HOME") if k in os.environ}


@pytest.fixture
def confdir(isolated_home: Path) -> Path:
    """The private default config dir (XDG_CONFIG_HOME/review-watch), mode 0700."""
    d = isolated_home / ".config" / "review-watch"
    d.mkdir(mode=0o700)
    d.chmod(0o700)
    return d


def put(path: Path, text: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture
def main_file(confdir: Path) -> Path:
    return put(confdir / "config.yaml", MINIMAL)


def dropin(confdir: Path, name: str, text: str) -> Path:
    d = confdir / "config.d"
    d.mkdir(mode=0o700, exist_ok=True)
    return put(d / name, text)


def load_text(tmp_path: Path, text: str, **kw: Any) -> LoadedConfig:
    p = put(tmp_path / "explicit" / "config.yaml", text)
    (tmp_path / "explicit").chmod(0o700)
    return load_config(p, **kw)


def fails(tmp_path: Path, text: str, **kw: Any) -> ConfigError:
    with pytest.raises(ConfigError) as exc:
        load_text(tmp_path, text, **kw)
    return exc.value


def body(extra: str) -> str:
    return MINIMAL + extra


# --- defaults, required keys, example --------------------------------------------------


def test_defaults_when_only_hosts_given(tmp_path: Path) -> None:
    c = load_text(tmp_path, MINIMAL).settings
    assert c.hosts == ["git.example.com"]
    assert (c.max_rounds, c.max_concurrent, c.max_attempts) == (3, 2, 2)
    assert c.tiers.lines == [50, 300] and c.tiers.files == [3, 15]
    assert (c.max_post_tier, c.max_approve_tier) == (1, 0)
    assert c.start.external_authors == "skip"
    assert c.gate.timeout == "60s" and c.poll.deadline == "20m"
    assert c.limits.rounds_per_day == 50 and c.limits.timezone is None
    assert c.forgectl_cmd == ["forgectl"]
    assert c.auto_post.enabled is False and c.auto_approve.enabled is False
    assert ".github/**" in c.off_limits and len(c.off_limits) == 38


def test_example_config_loads_and_equals_defaults(tmp_path: Path) -> None:
    loaded = load_config(EXAMPLE)
    base = load_text(tmp_path, body(""))
    assert loaded.settings.hosts == ["git.example.com"]
    a = loaded.settings.model_dump(exclude={"repos", "me"})
    b = base.settings.model_dump(exclude={"repos", "me"})
    assert a == b
    assert list(loaded.settings.repos) == ["git.example.com/team/service"]


def test_example_config_validates_against_schema() -> None:
    doc = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(SCHEMA).validate(doc)


def test_schema_validation_can_fail() -> None:
    errs = list(jsonschema.Draft202012Validator(SCHEMA).iter_errors({"hosts": [], "bogus": 1}))
    assert errs


def _walk_defaults(schema: Mapping[str, Any], model: Any, path: str, bad: list[str]) -> None:
    for name, prop in schema.get("properties", {}).items():
        if name in {"hooks", "repos", "me", "templates"}:
            continue
        value = model[name]
        here = f"{path}{name}"
        if "default" in prop and value != prop["default"]:
            bad.append(f"{here}: {value!r} != {prop['default']!r}")
        if prop.get("type") == "object":
            _walk_defaults(prop, value, here + ".", bad)


def test_model_defaults_equal_schema_defaults(tmp_path: Path) -> None:
    dumped = load_text(tmp_path, MINIMAL).settings.model_dump(mode="json")
    bad: list[str] = []
    _walk_defaults(SCHEMA, dumped, "", bad)
    assert bad == []


def test_missing_hosts_names_the_key(tmp_path: Path) -> None:
    e = fails(tmp_path, "max_rounds: 3\n")
    assert e.key == "hosts" and "required" in e.message


@pytest.mark.parametrize("text", ["", "# only a comment\n", "---\n", "{}\n"])
def test_empty_documents_mean_no_hosts(tmp_path: Path, text: str) -> None:
    assert fails(tmp_path, text).key == "hosts"


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "git.example.com",
        "[Git.Example.com]",
        "[a, a]",
        "['']",
        "[1]",
        "[a b]",
        "null",
        "[a/b]",
    ],
)
def test_bad_hosts(tmp_path: Path, value: str) -> None:
    assert fails(tmp_path, f"hosts: {value}\n").key.startswith("hosts")


def test_host_with_port_is_ok(tmp_path: Path) -> None:
    assert load_text(tmp_path, "hosts: [git.example.com:8443]\n").settings.hosts


# --- locations and layers --------------------------------------------------------------


def test_default_location_uses_xdg_config_home(main_file: Path) -> None:
    c = load_config()
    assert c.sources == (main_file,)


def test_default_location_falls_back_to_home_dot_config(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = isolated_home / "alt" / ".config" / "review-watch"
    d.mkdir(parents=True)
    d.chmod(0o700)
    put(d / "config.yaml", MINIMAL)
    env = {"HOME": str(isolated_home / "alt")}
    assert load_config(env=env).sources == (d / "config.yaml",)


def test_relative_xdg_config_home_is_ignored(isolated_home: Path) -> None:
    d = isolated_home / ".config" / "review-watch"
    d.mkdir()
    d.chmod(0o700)
    put(d / "config.yaml", MINIMAL)
    env = {"HOME": str(isolated_home), "XDG_CONFIG_HOME": "relative/dir"}
    assert load_config(env=env).sources == (d / "config.yaml",)


def test_missing_default_file_without_dropins_requires_hosts(confdir: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert exc.value.key == "hosts"
    assert str(confdir / "config.yaml") in exc.value.message


def test_dropin_alone_can_supply_hosts(confdir: Path) -> None:
    p = dropin(confdir, "awkit.yaml", MINIMAL)
    assert load_config().sources == (p,)


def test_missing_explicit_config_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "nope.yaml")
    assert exc.value.key == "" and exc.value.path == str(tmp_path / "nope.yaml")
    assert "key" not in exc.value.details()


def test_explicit_config_reads_no_dropins(tmp_path: Path) -> None:
    p = put(tmp_path / "c" / "config.yaml", MINIMAL)
    (tmp_path / "c").chmod(0o700)
    put(tmp_path / "c" / "config.d" / "x.yaml", "max_rounds: 9\n")
    assert load_config(p).settings.max_rounds == 3


def test_dropins_merge_in_lexical_order_after_the_file(main_file: Path, confdir: Path) -> None:
    main_file.write_text(body("max_rounds: 4\ntiers:\n  lines: [10, 20]\n  files: [1, 2]\n"))
    dropin(confdir, "20-b.yaml", "max_rounds: 6\ntiers: {lines: [11, 21]}\n")
    dropin(confdir, "10-a.yaml", "max_rounds: 5\nmax_attempts: 7\n")
    dropin(confdir, "2-late.yaml", "max_concurrent: 9\n")
    s = load_config().settings
    assert s.max_rounds == 6  # 20-b wins over 10-a wins over config.yaml
    assert s.max_attempts == 7
    assert s.max_concurrent == 9
    assert s.tiers.lines == [11, 21] and s.tiers.files == [1, 2]  # maps merge, lists replace
    names = [p.name for p in load_config().sources]
    assert names == ["config.yaml", "10-a.yaml", "2-late.yaml", "20-b.yaml"]


def test_dropin_lists_replace_but_hook_lists_append(main_file: Path, confdir: Path) -> None:
    main_file.write_text(body("include: [a.com/**]\nhooks:\n  post-draft:\n    - {cmd: one}\n"))
    dropin(confdir, "10.yaml", "include: [b.com/**]\nhooks:\n  post-draft:\n    - {cmd: two}\n")
    dropin(confdir, "20.yaml", "hooks:\n  post-attention:\n    - {cmd: three, async: true}\n")
    s = load_config().settings
    assert s.include == ["b.com/**"]
    assert [h.cmd for h in s.hooks.post_draft] == ["one", "two"]
    assert [h.cmd for h in s.hooks.post_attention] == ["three"]


def test_dropin_repos_merge_per_repo(main_file: Path, confdir: Path) -> None:
    rid = "git.example.com/t/s"
    main_file.write_text(body(f"repos:\n  {rid}:\n    max_rounds: 2\n"))
    dropin(confdir, "10.yaml", f"repos:\n  {rid}:\n    max_attempts: 5\n")
    r = load_config().settings.repos[rid]
    assert (r.max_rounds, r.max_attempts) == (2, 5)


def test_only_visible_yaml_files_are_dropins(main_file: Path, confdir: Path) -> None:
    dropin(confdir, "ok.yaml", "max_rounds: 5\n")
    dropin(confdir, "ignored.yml", "max_rounds: 6\n")
    dropin(confdir, "ignored.yaml.bak", "max_rounds: 7\n")
    dropin(confdir, ".hidden.yaml", "max_rounds: 8\n")
    assert load_config().settings.max_rounds == 5


def test_dropin_directory_named_like_a_file_is_refused(main_file: Path, confdir: Path) -> None:
    dropin(confdir, "ok.yaml", "max_rounds: 5\n")
    (confdir / "config.d" / "dir.yaml").mkdir()
    with pytest.raises(ConfigError, match="regular file"):
        load_config()


def test_too_many_dropins_refused(main_file: Path, confdir: Path) -> None:
    for i in range(cfg.MAX_DROPINS + 1):
        dropin(confdir, f"{i:04d}.yaml", "")
    with pytest.raises(ConfigError, match="too many"):
        load_config()


# --- precedence ------------------------------------------------------------------------


def test_precedence_flags_repo_env_global_defaults(main_file: Path, confdir: Path) -> None:
    rid = "git.example.com/t/s"
    main_file.write_text(body(f"max_rounds: 4\nrepos:\n  {rid}:\n    max_rounds: 2\n"))
    dropin(confdir, "10.yaml", "max_rounds: 5\nmax_attempts: 6\n")
    env = {**base_env(), "REVIEW_WATCH_MAX_ROUNDS": "8", "REVIEW_WATCH_MAX_CONCURRENT": "9"}
    c = load_config(env=env)
    assert c.settings.max_rounds == 8  # env beats drop-in beats file
    assert c.settings.max_attempts == 6  # drop-in beats default
    assert c.settings.max_concurrent == 9  # env beats default
    assert c.for_repo(rid).max_rounds == 2  # repo beats env
    assert c.for_repo("git.example.com/other/x").max_rounds == 8
    assert c.for_repo(rid).max_concurrent == 9  # repo silent: env stays
    f = load_config(env=env, flags={"max_rounds": 7})
    assert f.settings.max_rounds == 7  # flag beats env
    assert f.for_repo(rid).max_rounds == 7  # flag beats repo
    assert f.for_repo(rid).max_attempts == 6


def test_flag_values_are_validated(main_file: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(flags={"max_rounds": 0})
    assert exc.value.key == "max_rounds" and "flag" in str(exc.value)
    with pytest.raises(ConfigError) as exc2:
        load_config(flags={"bogus": 1})
    assert exc2.value.key == "bogus"


def test_flag_dotted_keys_nest(main_file: Path) -> None:
    c = load_config(flags={"tiers.lines": [1, 2]})
    assert c.settings.tiers.lines == [1, 2]
    assert c.for_repo(None).tiers.lines == [1, 2]


def test_repo_lists_add_and_scalars_replace(main_file: Path) -> None:
    rid = "git.example.com/t/s"
    main_file.write_text(
        body(
            "off_limits: [a/**]\ntiers: {sensitive_globs: [s/**], lines: [50, 300]}\n"
            f"repos:\n  {rid}:\n    off_limits: [b/**, a/**]\n"
            "    tiers: {sensitive_globs: [t/**], lines: [40, 200], allow_forks: false}\n"
            "    max_post_tier: 0\n    review: {skill: deep}\n"
            "    auto_post: {enabled: true, policy: p1}\n"
            "    auto_approve: {enabled: true, paths: [src/**]}\n"
        )
    )
    c = load_config()
    r = c.for_repo(rid)
    assert r.off_limits == ["a/**", "b/**"]
    assert r.tiers.sensitive_globs == ["s/**", "t/**"]
    assert r.tiers.lines == [40, 200] and r.tiers.files == [3, 15]
    assert r.tiers.allow_forks is False and r.max_post_tier == 0 and r.max_approve_tier == 0
    assert r.review_skill == "deep"
    assert (r.auto_post.enabled, r.auto_post.policy) == (True, "p1")
    assert r.auto_approve.enabled and r.auto_approve.paths == ["src/**"]
    assert r.auto_approve.policy == "review-approve"
    other = c.for_repo("git.example.com/other/x")
    assert other.off_limits == ["a/**"] and other.auto_post.enabled is False
    assert other.auto_approve.paths == []


def test_repo_null_skill_overrides_global_skill(main_file: Path) -> None:
    rid = "git.example.com/t/s"
    main_file.write_text(
        body(f"review: {{skill: deep}}\nrepos:\n  {rid}:\n    review: {{skill: null}}\n")
    )
    c = load_config()
    assert c.for_repo(rid).review_skill is None
    assert c.for_repo("git.example.com/o/o").review_skill == "deep"


# --- permissions, ownership, symlinks --------------------------------------------------


def test_world_writable_file_is_refused(main_file: Path) -> None:
    main_file.chmod(0o666)
    with pytest.raises(ConfigError, match="writable by other users"):
        load_config()


def test_world_writable_dropin_is_refused(main_file: Path, confdir: Path) -> None:
    p = dropin(confdir, "x.yaml", "max_rounds: 5\n")
    p.chmod(0o602)
    with pytest.raises(ConfigError, match="writable by other users"):
        load_config()


def test_group_writable_file_is_allowed(main_file: Path) -> None:
    main_file.chmod(0o664)
    assert load_config().settings.hosts == ["git.example.com"]


def test_world_writable_config_dir_is_refused(main_file: Path, confdir: Path) -> None:
    confdir.chmod(0o777)
    try:
        with pytest.raises(ConfigError, match="writable by other users"):
            load_config()
    finally:
        confdir.chmod(0o700)


def test_world_writable_dropin_dir_is_refused(main_file: Path, confdir: Path) -> None:
    dropin(confdir, "x.yaml", "")
    (confdir / "config.d").chmod(0o757)
    try:
        with pytest.raises(ConfigError, match="writable by other users"):
            load_config()
    finally:
        (confdir / "config.d").chmod(0o700)


def test_file_owned_by_someone_else_is_refused(
    main_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "_euid", lambda: os.geteuid() + 1)
    with pytest.raises(ConfigError, match="not owned by the current user"):
        load_config()


def test_explicit_path_is_checked_too(tmp_path: Path) -> None:
    p = put(tmp_path / "c.yaml", MINIMAL, 0o646)
    with pytest.raises(ConfigError, match="writable by other users"):
        load_config(p)


def test_symlinked_config_file_is_followed_and_target_checked(
    confdir: Path, tmp_path: Path
) -> None:
    target = put(tmp_path / "dotfiles" / "cfg.yaml", MINIMAL)
    (confdir / "config.yaml").symlink_to(target)
    assert load_config().settings.hosts == ["git.example.com"]
    target.chmod(0o666)
    with pytest.raises(ConfigError, match="writable by other users"):
        load_config()


def test_dangling_symlink_is_refused(confdir: Path, tmp_path: Path) -> None:
    (confdir / "config.yaml").symlink_to(tmp_path / "gone.yaml")
    with pytest.raises(ConfigError, match="gone.yaml|cannot read|does not exist"):
        load_config()


def test_symlink_loop_is_refused(confdir: Path) -> None:
    (confdir / "config.yaml").symlink_to(confdir / "config.yaml")
    with pytest.raises(ConfigError):
        load_config()


def test_fifo_is_refused_without_blocking(confdir: Path) -> None:
    os.mkfifo(confdir / "config.yaml", 0o600)
    with pytest.raises(ConfigError, match="regular file"):
        load_config()


def test_oversized_file_is_refused(tmp_path: Path) -> None:
    pad = "# " + "x" * (cfg.MAX_FILE_BYTES) + "\n"
    with pytest.raises(ConfigError, match="larger than"):
        load_text(tmp_path, MINIMAL + pad)


def test_invalid_utf8_is_refused(tmp_path: Path) -> None:
    p = tmp_path / "bad.yaml"
    p.write_bytes(b"hosts: [\xff\xfe]\n")
    p.chmod(0o600)
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(p)


def test_nul_byte_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_text(tmp_path, MINIMAL + "max_rounds: 3\x00\n")


# --- hostile YAML ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        (MINIMAL + "max_rounds: 1\nmax_rounds: 2\n", "duplicate key"),
        (MINIMAL + "tiers: {lines: [1, 2], lines: [3, 4]}\n", "duplicate key"),
        ("hosts: &h [a.com]\ninclude: *h\n", "alias"),
        (MINIMAL + "tiers: {<<: {allow_forks: true}}\n", "merge key"),
        (MINIMAL + "x: !!python/object/apply:os.system ['echo hi']\n", "tag"),
        (MINIMAL + "---\nmax_rounds: 2\n", "single"),
        (MINIMAL + "1: x\n", "must be a string"),
        (MINIMAL + "yes: x\n", "must be a string"),
        ("- a\n- b\n", "mapping"),
        ("just a string\n", "mapping"),
        (MINIMAL + "a: [unclosed\n", "YAML"),
        (MINIMAL + "\tbad: tab\n", "YAML"),
    ],
)
def test_hostile_yaml_is_refused(tmp_path: Path, text: str, fragment: str) -> None:
    e = fails(tmp_path, text)
    assert fragment in str(e)


def test_deep_nesting_is_refused_cleanly(tmp_path: Path) -> None:
    text = MINIMAL + "x: " + "[" * 20000 + "]" * 20000 + "\n"
    e = fails(tmp_path, text)
    assert "nested" in str(e) or "YAML" in str(e)


def test_alias_bomb_is_refused(tmp_path: Path) -> None:
    lines = ["a: &a [x, x, x, x, x, x, x, x, x]"]
    for i in range(1, 8):
        prev = chr(ord("a") + i - 1)
        cur = chr(ord("a") + i)
        lines.append(f"{cur}: &{cur} [{', '.join(['*' + prev] * 9)}]")
    assert "alias" in str(fails(tmp_path, MINIMAL + "\n".join(lines) + "\n"))


def test_yaml_errors_never_echo_a_traceback_type(tmp_path: Path) -> None:
    e = fails(tmp_path, MINIMAL + "x: !!binary |\n  ????\n")
    assert isinstance(e, ConfigError)


# --- per-key validation ----------------------------------------------------------------


def _bad(key: str, yaml_text: str) -> tuple[str, str]:
    return key, yaml_text


BAD_VALUES = [
    ("max_rounds", "max_rounds: 0\n"),
    ("max_rounds", "max_rounds: 1001\n"),
    ("max_rounds", "max_rounds: 99999999999999999999999999\n"),
    ("max_rounds", "max_rounds: 2.5\n"),
    ("max_rounds", "max_rounds: true\n"),
    ("max_rounds", "max_rounds: '3'\n"),
    ("max_rounds", "max_rounds: null\n"),
    ("max_concurrent", "max_concurrent: 0\n"),
    ("max_concurrent", "max_concurrent: 65\n"),
    ("max_attempts", "max_attempts: 21\n"),
    ("jobs.use_jobsctl", "jobs: {use_jobsctl: maybe}\n"),
    ("jobs.use_jobsctl", "jobs: {use_jobsctl: 1}\n"),
    ("jobs.queue", "jobs: {queue: 'a b'}\n"),
    ("jobs.queue", "jobs: {queue: ''}\n"),
    ("jobs.pass_env[0]", "jobs: {pass_env: ['1BAD']}\n"),
    ("jobs.pass_env", "jobs: {pass_env: [A, A]}\n"),
    ("jobs.pass_env", "jobs: {pass_env: A}\n"),
    ("review.skill", "review: {skill: '-x'}\n"),
    ("review.skill", "review: {skill: 'a b'}\n"),
    ("review.previous", "review: {previous: 'yes please'}\n"),
    ("tiers.lines", "tiers: {lines: [1]}\n"),
    ("tiers.lines", "tiers: {lines: [1, 2, 3]}\n"),
    ("tiers.lines[0]", "tiers: {lines: [-1, 2]}\n"),
    ("tiers.lines[1]", "tiers: {lines: [1, 100001]}\n"),
    ("tiers.lines", "tiers: {lines: [300, 50]}\n"),
    ("tiers.files", "tiers: {files: [16, 15]}\n"),
    ("tiers.files[1]", "tiers: {files: [1, x]}\n"),
    ("tiers.trusted_authors[0]", "tiers: {trusted_authors: ['a b']}\n"),
    ("tiers.trusted_authors", "tiers: {trusted_authors: [a, a]}\n"),
    ("tiers.allow_forks", "tiers: {allow_forks: 'false'}\n"),
    ("tiers.bogus", "tiers: {bogus: 1}\n"),
    ("max_post_tier", "max_post_tier: 4\n"),
    ("max_post_tier", "max_post_tier: -1\n"),
    ("max_approve_tier", "max_approve_tier: '1'\n"),
    ("auto_post.policy", "auto_post: {policy: 'Bad Name'}\n"),
    ("auto_approve.policy", "auto_approve: {policy: ''}\n"),
    ("auto_approve.trusted_author_ids[0]", "auto_approve: {trusted_author_ids: [nocolon]}\n"),
    ("auto_approve.trusted_author_ids[0]", "auto_approve: {trusted_author_ids: ['GIT:1']}\n"),
    ("auto_approve.paths", "auto_approve: {paths: [src/**]}\n"),
    ("start.external_authors", "start: {external_authors: maybe}\n"),
    ("start.external_authors", "start: {external_authors: true}\n"),
    ("gate.timeout", "gate: {timeout: 0s}\n"),
    ("gate.timeout", "gate: {timeout: 601s}\n"),
    ("gate.timeout", "gate: {timeout: 11m}\n"),
    ("gate.timeout", "gate: {timeout: 60}\n"),
    ("gate.timeout", "gate: {timeout: 1h}\n"),
    ("gate.timeout", "gate: {timeout: 1000ms}\n"),
    ("gate.timeout", "gate: {timeout: 060s}\n"),
    ("gate.timeout", "gate: {timeout: 01m}\n"),
    ("gate.timeout", "gate: {timeout: 0m}\n"),
    ("poll.deadline", "poll: {deadline: 300000ms}\n"),
    ("poll.deadline", "poll: {deadline: 0300s}\n"),
    ("poll.deadline", "poll: {deadline: 05m}\n"),
    ("gate.timeout", "gate: {timeout: -5s}\n"),
    ("gate.timeout", "gate: {timeout: 99999999999999999999s}\n"),
    ("limits.rounds_per_day", "limits: {rounds_per_day: 0}\n"),
    ("limits.rounds_per_day", "limits: {rounds_per_day: 100001}\n"),
    ("limits.timezone", "limits: {timezone: Not/AZone}\n"),
    ("limits.timezone", "limits: {timezone: ''}\n"),
    ("limits.timezone", "limits: {timezone: '../etc/passwd'}\n"),
    ("poll.deadline", "poll: {deadline: 4m}\n"),
    ("poll.deadline", "poll: {deadline: 121m}\n"),
    ("poll.deadline", "poll: {deadline: 3h}\n"),
    ("poll.deadline", "poll: {deadline: 7201s}\n"),
    ("poll.deadline", "poll: {deadline: 0}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 59s}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 0}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 61m}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 3601s}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 2h}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 60000ms}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 02m}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 0m}\n"),
    ("poll.nudge_gap", "poll: {nudge_gap: 120}\n"),
    ("cron.nudge", "cron: {nudge: yes please}\n"),
    ("cron.nudge", "cron: {nudge: 1}\n"),
    ("poll.max_snapshots", "poll: {max_snapshots: 0}\n"),
    ("poll.max_snapshots", "poll: {max_snapshots: 1001}\n"),
    ("poll.failure_alert_after", "poll: {failure_alert_after: 0}\n"),
    ("poll.recheck_interval", "poll: {recheck_interval: 1w}\n"),
    ("poll.recheck_interval", "poll: {recheck_interval: 1.5h}\n"),
    ("poll.recheck_interval", "poll: {recheck_interval: 3600}\n"),
    ("retention.closed", "retention: {closed: forever}\n"),
    ("retention.log", "retention: {log: ''}\n"),
    ("cron.schedule", "cron: {schedule: '* * * *'}\n"),
    ("cron.schedule", "cron: {schedule: '* * * * * *'}\n"),
    ("cron.schedule", 'cron: {schedule: "* * * * *; rm -rf ~"}\n'),
    ("cron.schedule", 'cron: {schedule: "*/5 * * * \'"}\n'),
    ("cron.env_file", 'cron: {env_file: "/a/b\'c"}\n'),
    ("cron.env_file", "cron: {env_file: '/a/b%c'}\n"),
    ("cron.env_file", 'cron: {env_file: "/a/b\\nc"}\n'),
    ("cron.env_file", 'cron: {env_file: "/a/b\\x07c"}\n'),
    ("cron.env_file", "cron: {env_file: ''}\n"),
    ("forgectl_cmd", "forgectl_cmd: []\n"),
    ("forgectl_cmd", "forgectl_cmd: forgectl\n"),
    ("review_run_cmd[0]", "review_run_cmd: ['']\n"),
    ("pr_comment_cmd[1]", "pr_comment_cmd: [a, 1]\n"),
    ("gatectl_cmd[0]", 'gatectl_cmd: ["a\\x00b"]\n'),
    ("jobsctl_cmd[0]", 'jobsctl_cmd: ["' + "x" * 4097 + '"]\n'),
    ("hooks.pre-round[0].cmd", "hooks: {pre-round: [{cmd: ''}]}\n"),
    ("hooks.post-draft[0].cmd", "hooks: {post-draft: [{timeout: 5}]}\n"),
    ("hooks.post-draft[0].timeout", "hooks: {post-draft: [{cmd: x, timeout: 0}]}\n"),
    ("hooks.post-draft[0].timeout", "hooks: {post-draft: [{cmd: x, timeout: 601}]}\n"),
    ("hooks.post-draft[0].timeout", "hooks: {post-draft: [{cmd: x, timeout: 11m}]}\n"),
    ("hooks.post-draft[0].timeout", "hooks: {post-draft: [{cmd: x, timeout: 0s}]}\n"),
    ("hooks.post-draft[0].timeout", "hooks: {post-draft: [{cmd: x, timeout: fast}]}\n"),
    ("hooks.post-draft[0].async", "hooks: {post-draft: [{cmd: x, async: 'yes'}]}\n"),
    ("hooks.post-draft[0].bogus", "hooks: {post-draft: [{cmd: x, bogus: 1}]}\n"),
    ("hooks.post-draft", "hooks: {post-draft: {cmd: x}}\n"),
    ("hooks.on-fire", "hooks: {on-fire: []}\n"),
    ("hooks.pre-round[0].async", "hooks: {pre-round: [{cmd: x, async: true}]}\n"),
    ("hooks.pre-round[0].async", "hooks: {pre-round: [{cmd: x, async: false}]}\n"),
    ("me.name", "me: {name: ''}\n"),
    ("me.name", "me: {name: 'a b'}\n"),
    ("me.name", "me: {name: " + "x" * 65 + "}\n"),
    ("me.github", "me: {github: x}\n"),
    ("bogus", "bogus: 1\n"),
    ("token_env", "token_env: X\n"),
    ("repos", "repos: []\n"),
]


@pytest.mark.parametrize(("key", "text"), BAD_VALUES)
def test_invalid_values_name_the_key(tmp_path: Path, key: str, text: str) -> None:
    e = fails(tmp_path, body(text))
    assert e.key == key, str(e)
    assert e.details()["key"] == key


@pytest.mark.parametrize(
    "text",
    [
        "max_rounds: 1000\n",
        "max_concurrent: 64\n",
        "jobs: {use_jobsctl: true, queue: a.b_c-d, pass_env: [A_B, _x]}\n",
        "jobs: {use_jobsctl: auto}\n",
        "review: {skill: 'a:b.c-d_e', previous: false}\n",
        "tiers: {lines: [0, 0], files: [0, 100000]}\n",
        "gate: {timeout: 1s}\n",
        "gate: {timeout: 600s}\n",
        "gate: {timeout: 10m}\n",
        "gate: {timeout: 1m}\n",
        "limits: {rounds_per_day: null, timezone: UTC}\n",
        "limits: {timezone: America/New_York}\n",
        "poll: {deadline: 5m}\n",
        "poll: {deadline: 2h}\n",
        "poll: {deadline: 7200s}\n",
        "poll: {nudge_gap: 1m}\n",
        "poll: {nudge_gap: 60s}\n",
        "poll: {nudge_gap: 3600s}\n",
        "poll: {nudge_gap: 1h}\n",
        "poll: {nudge_gap: 60m}\n",
        "poll: {nudge_gap: 3599s}\n",
        "cron: {nudge: true}\n",
        "poll: {recheck_interval: '0', max_snapshots: 1000}\n",
        "retention: {closed: '0', log: 365d}\n",
        "cron: {schedule: '0 9 * * mon-fri', env_file: ~/.config/review-watch/env}\n",
        "cron: {env_file: null}\n",
        "forgectl_cmd: [/usr/bin/forgectl, --flag]\n",
        "hooks: {post-draft: [{cmd: x, timeout: 45s, async: true}, {cmd: y, timeout: 600}]}\n",
        "hooks: {pre-round: [{cmd: x, timeout: 5}]}\n",
        "me: {name: a.b-c_d@e}\n",
        "start: {external_authors: review}\n",
        "auto_approve: {trusted_author_ids: ['git.example.com:123', 'h:node/id=']}\n",
        "tiers: {trusted_authors: [Some-User, bot@x]}\n",
    ],
)
def test_valid_values_load(tmp_path: Path, text: str) -> None:
    load_text(tmp_path, body(text))


def test_error_message_has_source_file_and_value(main_file: Path, confdir: Path) -> None:
    dropin(confdir, "50-bad.yaml", "max_rounds: 0\n")
    with pytest.raises(ConfigError) as exc:
        load_config()
    text = str(exc.value)
    assert "max_rounds" in text and "50-bad.yaml" in text
    assert "got" not in text  # the key and the problem, never the value


def test_multiple_problems_are_all_listed(tmp_path: Path) -> None:
    e = fails(tmp_path, body("max_rounds: 0\nmax_attempts: 99\n"))
    assert {p.key for p in e.problems} == {"max_rounds", "max_attempts"}
    assert e.key == "max_rounds"


def test_default_me_name_is_the_os_username(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "_os_username", lambda: "alice")
    assert load_text(tmp_path, MINIMAL).settings.me.name == "alice"
    assert load_text(tmp_path, body("me: {name: bob}\n")).settings.me.name == "bob"


def test_unusable_os_username_fails_naming_me_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "_os_username", lambda: "bad user!")
    e = fails(tmp_path, MINIMAL)
    assert e.key == "me.name"
    assert load_text(tmp_path, body("me: {name: ok}\n")).settings.me.name == "ok"


# --- glob validation -------------------------------------------------------------------

BAD_GLOBS = [
    "",
    "/a",
    "a/",
    "a//b",
    ".",
    "./a",
    "a/./b",
    "..",
    "a/../b",
    "a/..",
    "a**",
    "**a",
    "a/b**c",
    "***",
    "a[b]",
    "[a]1.pem",
    "a]",
    "a{b,c}",
    "{a}",
    "a\\b",
    "x" * 257,
    "*a*b*c*d",
    "a/**/**/**/**/b",
    "é",
    "a b",
    "a\x00b",
    "a\nb",
    "a;b",
    "~/x",
    "a#b",
]

GLOB_PLACES: list[tuple[str, Callable[[str], str]]] = [
    ("off_limits[0]", lambda g: f"off_limits: [{json.dumps(g)}]\n"),
    ("tiers.sensitive_globs[0]", lambda g: f"tiers: {{sensitive_globs: [{json.dumps(g)}]}}\n"),
    ("include[0]", lambda g: f"include: [{json.dumps(g)}]\n"),
    ("exclude[0]", lambda g: f"exclude: [{json.dumps(g)}]\n"),
    (
        "repos[git.example.com/t/s].off_limits[0]",
        lambda g: f"repos:\n  git.example.com/t/s:\n    off_limits: [{json.dumps(g)}]\n",
    ),
    (
        "repos[git.example.com/t/s].tiers.sensitive_globs[0]",
        lambda g: (
            f"repos:\n  git.example.com/t/s:\n    tiers: {{sensitive_globs: [{json.dumps(g)}]}}\n"
        ),
    ),
    (
        "repos[git.example.com/t/s].auto_approve.paths[0]",
        lambda g: (
            "repos:\n  git.example.com/t/s:\n"
            f"    auto_approve: {{paths: [{json.dumps('d/' + g)}]}}\n"
        ),
    ),
]


@pytest.mark.parametrize("glob", BAD_GLOBS, ids=lambda g: repr(g)[:30])
@pytest.mark.parametrize(("key", "render"), GLOB_PLACES, ids=[k for k, _ in GLOB_PLACES])
def test_bad_globs_are_refused_everywhere(
    tmp_path: Path, glob: str, key: str, render: Callable[[str], str]
) -> None:
    if key.endswith("paths[0]") and glob in {"", "x" * 257, "/a", "a/", "a//b", "a/../b"}:
        pytest.skip("prefixed with d/ the pattern becomes a different case; covered elsewhere")
    e = fails(tmp_path, body(render(glob)))
    assert e.key == key, str(e)


@pytest.mark.parametrize("glob", ["[", "]", "{", "}", "\\"])
def test_bracket_brace_backslash_have_a_clear_message(tmp_path: Path, glob: str) -> None:
    e = fails(tmp_path, body(f"off_limits: [{json.dumps('a' + glob + 'b')}]\n"))
    assert "[ ] { } or backslash" in e.message


@pytest.mark.parametrize(
    "glob",
    [
        ".github/**",
        "**/auth/**",
        "*.pem",
        ".env.*",
        "a/*.txt",
        "a/**/b.txt",
        "CLAUDE*.md",
        "git.example.com:8443/**",
        "a?b",
        "x" * 256,
        "***".replace("***", "*a*b*"),
        "**/**/**/a",
        "a@b+c-d_e.f:g",
    ],
)
def test_good_globs_load(tmp_path: Path, glob: str) -> None:
    load_text(tmp_path, body(f"off_limits: [{json.dumps(glob)}]\n"))


def test_default_off_limits_all_pass_validation() -> None:
    for g in cfg.Settings.model_fields["off_limits"].default_factory():  # type: ignore[misc]
        assert cfg.validate_glob(g) == g


def test_duplicate_globs_are_refused(tmp_path: Path) -> None:
    assert fails(tmp_path, body("off_limits: [a/**, a/**]\n")).key == "off_limits"


def test_auto_approve_paths_need_a_slash(tmp_path: Path) -> None:
    e = fails(
        tmp_path, body("repos:\n  git.example.com/t/s:\n    auto_approve: {paths: ['*.md']}\n")
    )
    assert e.key == "repos[git.example.com/t/s].auto_approve.paths[0]"
    assert "/" in e.message


# --- cross-field and per-repo rules ----------------------------------------------------

RID = "git.example.com/t/s"


def repo(extra: str) -> str:
    return body(
        "repos:\n  " + RID + ":\n" + "".join("    " + ln + "\n" for ln in extra.splitlines())
    )


def test_auto_approve_needs_auto_post_globally(tmp_path: Path) -> None:
    e = fails(tmp_path, body("auto_approve: {enabled: true}\n"))
    assert e.key == "auto_approve.enabled" and "auto_post.enabled" in e.message


def test_auto_approve_with_auto_post_is_fine(tmp_path: Path) -> None:
    load_text(tmp_path, body("auto_post: {enabled: true}\nauto_approve: {enabled: true}\n"))


def test_auto_approve_per_repo_needs_auto_post_for_that_repo(tmp_path: Path) -> None:
    e = fails(tmp_path, repo("auto_approve: {enabled: true}"))
    assert e.key == f"repos[{RID}].auto_approve.enabled"
    load_text(tmp_path, repo("auto_approve: {enabled: true}\nauto_post: {enabled: true}"))


def test_repo_cannot_turn_off_post_under_global_approve(tmp_path: Path) -> None:
    text = (
        "auto_post: {enabled: true}\nauto_approve: {enabled: true}\n"
        f"repos:\n  {RID}:\n    auto_post: {{enabled: false}}\n"
    )
    e = fails(tmp_path, body(text))
    assert e.key == f"repos[{RID}].auto_post.enabled"


def test_global_post_can_be_enabled_by_a_repo_only(tmp_path: Path) -> None:
    c = load_text(tmp_path, repo("auto_post: {enabled: true}"))
    assert c.for_repo(RID).auto_post.enabled and not c.for_repo("h.com/a/b").auto_post.enabled


@pytest.mark.parametrize(
    ("key", "text"),
    [
        ("include", "include: [a/**]"),
        ("exclude", "exclude: [a/**]"),
        ("start", "start: {external_authors: review}"),
        ("tiers.trusted_authors", "tiers: {trusted_authors: [bob]}"),
        ("auto_approve.trusted_author_ids", "auto_approve: {trusted_author_ids: ['h:1']}"),
    ],
)
def test_global_only_keys_are_refused_per_repo(tmp_path: Path, key: str, text: str) -> None:
    e = fails(tmp_path, repo(text))
    assert e.key == f"repos[{RID}].{key}", str(e)
    assert "global only" in e.message


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("tiers: {lines: [51, 300]}", "tiers.lines[0]"),
        ("tiers: {lines: [50, 301]}", "tiers.lines[1]"),
        ("tiers: {lines: [51, 301]}", "tiers.lines[0]"),
        ("tiers: {files: [4, 15]}", "tiers.files[0]"),
        ("tiers: {files: [3, 16]}", "tiers.files[1]"),
        ("tiers: {lines: [100, 50]}", "tiers.lines"),
        ("tiers: {allow_forks: true}", "tiers.allow_forks"),
        ("max_post_tier: 2", "max_post_tier"),
        ("max_approve_tier: 1", "max_approve_tier"),
    ],
)
def test_per_repo_may_only_be_stricter(tmp_path: Path, text: str, key: str) -> None:
    e = fails(tmp_path, repo(text))
    assert e.key == f"repos[{RID}].{key}", str(e)


@pytest.mark.parametrize(
    "text",
    [
        "tiers: {lines: [50, 300], files: [3, 15]}",
        "tiers: {lines: [0, 0], files: [0, 0], allow_forks: false}",
        "tiers: {lines: [10, 300]}",
        "max_post_tier: 1\nmax_approve_tier: 0",
        "max_post_tier: 0",
        "max_rounds: 1000\nmax_attempts: 20\nmax_concurrent: 64",
    ],
)
def test_per_repo_equal_or_stricter_is_accepted(tmp_path: Path, text: str) -> None:
    load_text(tmp_path, repo(text))


def test_per_repo_compares_against_the_global_value_after_dropins(
    main_file: Path, confdir: Path
) -> None:
    main_file.write_text(
        body(f"tiers: {{lines: [70, 300]}}\nrepos:\n  {RID}:\n    tiers: {{lines: [60, 300]}}\n")
    )
    assert load_config().for_repo(RID).tiers.lines == [60, 300]
    dropin(confdir, "10.yaml", "tiers: {lines: [55, 300]}\n")
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert exc.value.key == f"repos[{RID}].tiers.lines[0]"


def test_env_cannot_loosen_what_a_repo_tightens(main_file: Path) -> None:
    main_file.write_text(body(f"repos:\n  {RID}:\n    max_rounds: 1\n"))
    env = {**base_env(), "REVIEW_WATCH_MAX_ROUNDS": "50"}
    assert load_config(env=env).for_repo(RID).max_rounds == 1


@pytest.mark.parametrize(
    "rid",
    [
        "Git.example.com/a/b",
        "git.example.com",
        "git.example.com/",
        "git.example.com/a/../b",
        "git.example.com/a b",
        "git.example.com/a//b",
        "https://git.example.com/a/b",
        "git.example.com/a/b#1",
        "",
    ],
)
def test_bad_repo_keys(tmp_path: Path, rid: str) -> None:
    e = fails(tmp_path, body(f"repos:\n  {json.dumps(rid)}: {{}}\n"))
    assert e.key.startswith("repos")


def test_repo_value_must_be_a_mapping(tmp_path: Path) -> None:
    assert fails(tmp_path, body(f"repos:\n  {RID}: 5\n")).key == f"repos[{RID}]"


def test_unknown_repo_key_names_the_key(tmp_path: Path) -> None:
    e = fails(tmp_path, repo("bogus: 1"))
    assert e.key == f"repos[{RID}].bogus"
    assert fails(tmp_path, repo("hosts: [a.com]")).key == f"repos[{RID}].hosts"
    assert fails(tmp_path, repo("jobs: {queue: x}")).key == f"repos[{RID}].jobs"


# --- environment -----------------------------------------------------------------------


def env_with(**extra: str) -> dict[str, str]:
    return {**base_env(), **extra}


def test_env_sets_scalar_keys_with_types(main_file: Path) -> None:
    c = load_config(
        env=env_with(
            REVIEW_WATCH_MAX_ROUNDS="9",
            REVIEW_WATCH_JOBS__USE_JOBSCTL="false",
            REVIEW_WATCH_JOBS__QUEUE="q2",
            REVIEW_WATCH_REVIEW__PREVIOUS="False",
            REVIEW_WATCH_REVIEW__SKILL="deep",
            REVIEW_WATCH_POLL__MAX_SNAPSHOTS="5",
            REVIEW_WATCH_POLL__DEADLINE="30m",
            REVIEW_WATCH_RETENTION__LOG="30d",
            REVIEW_WATCH_CRON__SCHEDULE="0 * * * *",
            REVIEW_WATCH_ME__NAME="carol",
        )
    ).settings
    assert c.max_rounds == 9 and c.jobs.use_jobsctl is False and c.jobs.queue == "q2"
    assert c.review.previous is False and c.review.skill == "deep"
    assert c.poll.max_snapshots == 5 and c.poll.deadline == "30m"
    assert c.retention.log == "30d" and c.cron.schedule == "0 * * * *" and c.me.name == "carol"


def test_nudge_keys_default_and_read_from_the_environment(main_file: Path) -> None:
    base = load_config(env=env_with()).settings
    assert base.poll.nudge_gap == "2m" and base.cron.nudge is False
    s = load_config(
        env=env_with(REVIEW_WATCH_POLL__NUDGE_GAP="5m", REVIEW_WATCH_CRON__NUDGE="true")
    ).settings
    assert s.poll.nudge_gap == "5m" and s.cron.nudge is True


def test_env_auto_and_true(main_file: Path) -> None:
    s = load_config(env=env_with(REVIEW_WATCH_JOBS__USE_JOBSCTL="auto")).settings
    assert s.jobs.use_jobsctl == "auto"
    s = load_config(env=env_with(REVIEW_WATCH_JOBS__USE_JOBSCTL="true")).settings
    assert s.jobs.use_jobsctl is True


def test_env_empty_nullable_means_null(main_file: Path, confdir: Path) -> None:
    main_file.write_text(body("review: {skill: deep}\ncron: {env_file: /x}\n"))
    s = load_config(
        env=env_with(REVIEW_WATCH_REVIEW__SKILL="", REVIEW_WATCH_CRON__ENV_FILE="")
    ).settings
    assert s.review.skill is None and s.cron.env_file is None


@pytest.mark.parametrize(
    ("var", "value", "key"),
    [
        ("REVIEW_WATCH_MAX_ROUNDS", "abc", "max_rounds"),
        ("REVIEW_WATCH_MAX_ROUNDS", " 5", "max_rounds"),
        ("REVIEW_WATCH_MAX_ROUNDS", "5.0", "max_rounds"),
        ("REVIEW_WATCH_MAX_ROUNDS", "", "max_rounds"),
        ("REVIEW_WATCH_MAX_ROUNDS", "0", "max_rounds"),
        ("REVIEW_WATCH_MAX_ROUNDS", "9" * 40, "max_rounds"),
        ("REVIEW_WATCH_MAX_ROUNDS", "1\n", "max_rounds"),
        ("REVIEW_WATCH_REVIEW__PREVIOUS", "maybe", "review.previous"),
        ("REVIEW_WATCH_REVIEW__PREVIOUS", "1", "review.previous"),
        ("REVIEW_WATCH_JOBS__USE_JOBSCTL", "yes", "jobs.use_jobsctl"),
        ("REVIEW_WATCH_POLL__DEADLINE", "1m", "poll.deadline"),
        ("REVIEW_WATCH_POLL__NUDGE_GAP", "30s", "poll.nudge_gap"),
        ("REVIEW_WATCH_CRON__NUDGE", "1", "cron.nudge"),
        ("REVIEW_WATCH_CRON__SCHEDULE", "bad", "cron.schedule"),
        ("REVIEW_WATCH_ME__NAME", "a b", "me.name"),
    ],
)
def test_invalid_env_values_name_the_key_and_variable(
    main_file: Path, var: str, value: str, key: str
) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(env=env_with(**{var: value}))
    assert exc.value.key == key
    assert var in str(exc.value)


@pytest.mark.parametrize(
    ("var", "key"),
    [
        ("REVIEW_WATCH_MAX_POST_TIER", "max_post_tier"),
        ("REVIEW_WATCH_MAX_APPROVE_TIER", "max_approve_tier"),
        ("REVIEW_WATCH_TIERS__LINES", "tiers.lines"),
        ("REVIEW_WATCH_TIERS__ALLOW_FORKS", "tiers.allow_forks"),
        ("REVIEW_WATCH_TIERS__TRUSTED_AUTHORS", "tiers.trusted_authors"),
        ("REVIEW_WATCH_OFF_LIMITS", "off_limits"),
        ("REVIEW_WATCH_AUTO_POST__ENABLED", "auto_post.enabled"),
        ("REVIEW_WATCH_AUTO_POST__POLICY", "auto_post.policy"),
        ("REVIEW_WATCH_AUTO_APPROVE__ENABLED", "auto_approve.enabled"),
        ("REVIEW_WATCH_AUTO_APPROVE__TRUSTED_AUTHOR_IDS", "auto_approve.trusted_author_ids"),
        ("REVIEW_WATCH_GATE__TIMEOUT", "gate.timeout"),
        ("REVIEW_WATCH_LIMITS__ROUNDS_PER_DAY", "limits.rounds_per_day"),
        ("REVIEW_WATCH_LIMITS__TIMEZONE", "limits.timezone"),
        ("REVIEW_WATCH_START__EXTERNAL_AUTHORS", "start.external_authors"),
    ],
)
def test_safety_keys_are_refused_from_the_environment(main_file: Path, var: str, key: str) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(env=env_with(**{var: "1"}))
    assert exc.value.key == key
    assert "environment" in exc.value.message and var in str(exc.value)


@pytest.mark.parametrize(
    "var",
    [
        "REVIEW_WATCH_HOSTS",
        "REVIEW_WATCH_INCLUDE",
        "REVIEW_WATCH_EXCLUDE",
        "REVIEW_WATCH_JOBS__PASS_ENV",
        "REVIEW_WATCH_FORGECTL_CMD",
        "REVIEW_WATCH_REVIEW_RUN_CMD",
        "REVIEW_WATCH_PR_COMMENT_CMD",
        "REVIEW_WATCH_GATECTL_CMD",
        "REVIEW_WATCH_JOBSCTL_CMD",
        "REVIEW_WATCH_HOOKS",
        "REVIEW_WATCH_HOOKS__POST_DRAFT",
        "REVIEW_WATCH_REPOS",
        "REVIEW_WATCH_REPOS__X",
        "REVIEW_WATCH_JOBS__BOGUS",
        "REVIEW_WATCH_ME__GITHUB",
        "REVIEW_WATCH_POLL__NOPE",
        "REVIEW_WATCH_MAX_ROUNDS__X",
    ],
)
def test_non_scalar_or_unknown_nested_env_names_are_refused(main_file: Path, var: str) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(env=env_with(**{var: "x"}))
    assert var in str(exc.value)


@pytest.mark.parametrize(
    "var",
    [
        "REVIEW_WATCH_HOOK",
        "REVIEW_WATCH_ID",
        "REVIEW_WATCH_OBJECT_TYPE",
        "REVIEW_WATCH_LIVE",
        "REVIEW_WATCH_SOMETHING_ELSE",
        "review_watch_max_rounds",
        "REVIEW_WATCH_",
        "XREVIEW_WATCH_MAX_ROUNDS",
    ],
)
def test_other_variables_are_ignored(main_file: Path, var: str) -> None:
    assert load_config(env=env_with(**{var: "99"})).settings.max_rounds == 3


def test_env_never_reads_the_real_environment_when_passed(
    main_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEW_WATCH_MAX_ROUNDS", "11")
    assert load_config(env=base_env()).settings.max_rounds == 3
    assert load_config().settings.max_rounds == 11


# --- digest ----------------------------------------------------------------------------


def test_sha256_is_stable_and_follows_effective_content(tmp_path: Path) -> None:
    a = load_text(tmp_path, body("max_rounds: 4\nmax_attempts: 3\n"))
    b = load_text(tmp_path, body("max_attempts: 3\nmax_rounds: 4\n"))
    c = load_text(tmp_path, body("max_rounds: 5\n"))
    assert a.sha256 == b.sha256 and len(a.sha256) == 64
    assert a.sha256 != c.sha256


def test_loaded_settings_are_immutable(tmp_path: Path) -> None:
    s = load_text(tmp_path, MINIMAL).settings
    with pytest.raises(Exception):  # noqa: B017 - pydantic ValidationError
        s.max_rounds = 5  # type: ignore[misc]


def test_file_modes_in_this_test_module_are_private(main_file: Path) -> None:
    assert stat.S_IMODE(main_file.stat().st_mode) == 0o600


# --- review round 1 --------------------------------------------------------------------

SECRET = "SENTINEL-s3cr3t-value"


def _write_default(confdir: Path, text: str) -> None:
    put(confdir / "config.yaml", text)


def test_host_and_repo_id_caps(tmp_path: Path) -> None:
    for host in ("a" * 254, "h.example.com:0", "h.example.com:65536", "h.example.com:99999"):
        assert fails(tmp_path, f"hosts: ['{host}']\n").key == "hosts[0]"
    load_text(tmp_path, f"hosts: ['{'a' * 253}', 'h.example.com:65535', 'h.example.com:1']\n")
    long_id = "git.example.com/" + "a" * 520
    e = fails(tmp_path, body(f"repos:\n  {long_id}: {{max_rounds: 2}}\n"))
    assert e.key.startswith("repos[") and "512" in e.message
    bad_port = "git.example.com:0/t/s"
    assert fails(tmp_path, body(f"repos:\n  {bad_port}: {{max_rounds: 2}}\n")).key.startswith(
        "repos["
    )


@pytest.mark.parametrize(
    "text",
    [
        "x: 2023-02-30\n",
        "x: " + "9" * 5000 + "\n",
        "x: !!int abc\n",
    ],
    ids=["invalid-date", "huge-int", "bad-int-tag"],
)
def test_yaml_construction_errors_are_config_errors(tmp_path: Path, text: str) -> None:
    e = fails(tmp_path, MINIMAL + text)
    assert e.path is not None and e.path.endswith("config.yaml")
    assert "invalid YAML" in str(e)


@pytest.mark.parametrize("exc", [ValueError("x"), OverflowError("x"), TypeError("x")])
def test_yaml_load_exceptions_are_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise exc

    monkeypatch.setattr(cfg.yaml, "load", boom)
    e = fails(tmp_path, MINIMAL)
    assert e.path is not None and "invalid YAML" in e.message


def test_unreadable_dropin_directory_is_a_config_error(main_file: Path, confdir: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can list any directory")
    dropin(confdir, "a.yaml", "max_rounds: 4\n")
    d = confdir / "config.d"
    d.chmod(0)
    try:
        with pytest.raises(ConfigError) as exc:
            load_config()
    finally:
        d.chmod(0o700)
    assert exc.value.path == str(d) and "cannot list" in exc.value.message


def test_missing_passwd_entry_is_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def nobody(_uid: int) -> Any:
        raise KeyError("uid")

    monkeypatch.setattr(cfg.pwd, "getpwuid", nobody)
    with pytest.raises(ConfigError) as exc:
        cfg.default_config_dir({})
    assert exc.value.key == "HOME"


def test_errors_never_quote_values(tmp_path: Path) -> None:
    secret_cases = [
        f"max_rounds: {SECRET}\n",
        f"jobs: {{queue: '{SECRET} bad'}}\n",
        f'cron: {{env_file: "/x/{SECRET}\'"}}\n',
        f"hooks: {{post-draft: [{{cmd: x, timeout: {SECRET}}}]}}\n",
        f"hooks: {{post-draft: [{{cmd: x, timeout: '{SECRET}'}}]}}\n",
        f"gate: {{timeout: '{SECRET}'}}\n",
        f"tiers: {{lines: [{SECRET}, 2]}}\n",
        f"forgectl_cmd: [{SECRET}, '']\n",
        f"limits: {{timezone: '{SECRET}'}}\n",
        f"start: {{external_authors: {SECRET}}}\n",
    ]
    for text in secret_cases:
        e = fails(tmp_path, body(text))
        assert SECRET not in str(e), text
        assert SECRET not in json.dumps(e.details()), text


def test_hook_cmd_value_is_not_in_errors(tmp_path: Path) -> None:
    e = fails(tmp_path, body(f"hooks: {{post-draft: [{{cmd: 'run {SECRET}', timeout: 0}}]}}\n"))
    assert e.key == "hooks.post-draft[0].timeout" and SECRET not in str(e)


def test_env_values_are_not_in_errors(main_file: Path) -> None:
    for var in (
        "REVIEW_WATCH_MAX_ROUNDS",
        "REVIEW_WATCH_JOBS__QUEUE",
        "REVIEW_WATCH_POLL__DEADLINE",
    ):
        with pytest.raises(ConfigError) as exc:
            load_config(env={**base_env(), var: SECRET + " bad"})
        assert SECRET not in str(exc.value) and var in str(exc.value)


def test_yaml_syntax_error_has_position_but_no_source(tmp_path: Path) -> None:
    e = fails(tmp_path, MINIMAL + f"x: [{SECRET}\ny: 1\n")
    text = str(e)
    assert SECRET not in text and "line" in text and "column" in text
    e = fails(tmp_path, MINIMAL + f'x: "{SECRET} \\q"\n')
    assert SECRET not in str(e) and "line" in str(e)
    e = fails(tmp_path, MINIMAL + f"{SECRET}: [\n")
    assert SECRET not in str(e)


def test_flags_on_global_only_keys_are_refused_at_load(main_file: Path) -> None:
    for key, value in (
        ("tiers.trusted_authors", ["alice"]),
        ("auto_approve.trusted_author_ids", ["git.example.com:1"]),
    ):
        with pytest.raises(ConfigError) as exc:
            load_config(flags={key: value})
        assert exc.value.key == key and "global only" in exc.value.message
    with pytest.raises(ConfigError) as exc2:
        load_config(flags={"tiers": {"lines": [1, 2]}})
    assert exc2.value.key == "tiers"


def test_flags_cannot_leave_auto_approve_on_without_auto_post(main_file: Path) -> None:
    main_file.write_text(
        body(
            f"repos:\n  {RID}:\n    auto_post: {{enabled: true}}\n"
            "    auto_approve: {enabled: true}\n"
        )
    )
    assert load_config().for_repo(RID).auto_approve.enabled
    with pytest.raises(ConfigError) as exc:
        load_config(flags={"auto_post.enabled": False})
    assert exc.value.key == "auto_post.enabled" and "flag auto_post.enabled" in str(exc.value)


def test_flag_lists_set_the_base_and_repo_additions_still_add(main_file: Path) -> None:
    main_file.write_text(
        body(
            "off_limits: [a/**]\n"
            f"repos:\n  {RID}:\n    off_limits: [r/**]\n    tiers: {{sensitive_globs: [rs/**]}}\n"
        )
    )
    c = load_config(flags={"off_limits": ["f/**"], "tiers.sensitive_globs": ["fs/**"]})
    r = c.for_repo(RID)
    assert r.off_limits == ["f/**", "r/**"]
    assert r.tiers.sensitive_globs == ["fs/**", "rs/**"]
    other = c.for_repo("git.example.com/o/o")
    assert other.off_limits == ["f/**"] and other.tiers.sensitive_globs == ["fs/**"]


def test_env_cannot_replace_a_non_mapping_parent(main_file: Path) -> None:
    main_file.write_text(body("jobs: 5\n"))
    with pytest.raises(ConfigError) as exc:
        load_config(env=env_with(REVIEW_WATCH_JOBS__QUEUE="q"))
    assert exc.value.key == "jobs" and "REVIEW_WATCH_JOBS__QUEUE" in str(exc.value)
    main_file.write_text(body("poll: [1]\n"))
    with pytest.raises(ConfigError) as exc2:
        load_config(env=env_with(REVIEW_WATCH_POLL__DEADLINE="30m"))
    assert exc2.value.key == "poll"


def test_flag_cannot_replace_a_non_mapping_parent(main_file: Path) -> None:
    main_file.write_text(body("tiers: 7\n"))
    with pytest.raises(ConfigError) as exc:
        load_config(flags={"tiers.lines": [1, 2]})
    assert exc.value.key == "tiers" and "flag tiers.lines" in str(exc.value)


def test_file_problems_use_path_not_key(main_file: Path) -> None:
    main_file.chmod(0o666)
    with pytest.raises(ConfigError) as exc:
        load_config()
    d = exc.value.details()
    assert d["path"] == str(main_file) and "key" not in d
    assert d["problems"][0]["path"] == str(main_file) and "key" not in d["problems"][0]


def test_config_key_problems_keep_key_and_have_no_path(tmp_path: Path) -> None:
    d = fails(tmp_path, body("max_rounds: 0\n")).details()
    assert d["key"] == "max_rounds" and "path" not in d


def test_directory_world_writable_target_is_refused(confdir: Path, tmp_path: Path) -> None:
    wide = tmp_path / "wide"
    wide.mkdir()
    target = put(wide / "cfg.yaml", MINIMAL)
    (confdir / "config.yaml").symlink_to(target)
    assert load_config().settings.hosts == ["git.example.com"]
    wide.chmod(0o777)
    try:
        with pytest.raises(ConfigError, match="directory that holds the file"):
            load_config()
        wide.chmod(0o1777)  # sticky: allowed
        assert load_config().settings.hosts == ["git.example.com"]
    finally:
        wide.chmod(0o700)


def test_hook_errors_blame_the_file_that_holds_the_entry(main_file: Path, confdir: Path) -> None:
    bad = "hooks: {post-draft: [{cmd: x, timeout: 0}]}\n"
    good = "hooks: {post-draft: [{cmd: y, timeout: 5}]}\n"
    main_file.write_text(MINIMAL + bad)
    dropin(confdir, "50-good.yaml", good)
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert exc.value.problems[0].source == str(main_file)
    main_file.write_text(MINIMAL + good)
    p = dropin(confdir, "50-good.yaml", bad)
    with pytest.raises(ConfigError) as exc2:
        load_config()
    assert exc2.value.problems[0].source == str(p)
    assert exc2.value.key == "hooks.post-draft[1].timeout"


def test_auto_approve_error_blames_the_explicit_auto_post_source(
    main_file: Path, confdir: Path
) -> None:
    main_file.write_text(MINIMAL + "auto_post: {enabled: false}\n")
    dropin(confdir, "50-x.yaml", "auto_approve: {enabled: true}\n")
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert exc.value.key == "auto_approve.enabled"
    assert exc.value.problems[0].source == str(main_file)
    main_file.write_text(MINIMAL)
    with pytest.raises(ConfigError) as exc2:
        load_config()
    assert exc2.value.problems[0].source is not None
    assert exc2.value.problems[0].source.endswith("50-x.yaml")


def test_sha256_tells_repo_null_skill_from_inherit(tmp_path: Path) -> None:
    inherit = load_text(tmp_path, body(f"repos:\n  {RID}: {{max_rounds: 2}}\n"))
    null = load_text(
        tmp_path, body(f"repos:\n  {RID}:\n    max_rounds: 2\n    review: {{skill: null}}\n")
    )
    assert inherit.sha256 != null.sha256
    assert inherit.for_repo(RID).review_skill == null.for_repo(RID).review_skill


def test_paths_in_messages_are_escaped(main_file: Path, confdir: Path) -> None:
    dropin(confdir, "a\nb.yaml", "max_rounds: 0\n")
    with pytest.raises(ConfigError) as exc:
        load_config()
    text = str(exc.value)
    assert "\n" not in text and "a\\nb.yaml" in text
    (confdir / "config.d" / "a\nb.yaml").chmod(0o666)
    with pytest.raises(ConfigError) as exc2:
        load_config()
    assert "\n" not in str(exc2.value) and "a\\nb.yaml" in str(exc2.value)


def test_loaded_config_does_not_alias_caller_flags(main_file: Path) -> None:
    flags: dict[str, Any] = {"tiers.lines": [1, 2]}
    c = load_config(flags=flags)
    flags["tiers.lines"].append(99)
    flags["x"] = 1
    assert c.flags == {"tiers.lines": [1, 2]}
    assert c.for_repo(None).tiers.lines == [1, 2]


def test_empty_config_path_is_refused_with_a_sensible_message() -> None:
    with pytest.raises(ConfigError) as exc:
        load_config("")
    assert exc.value.key == "--config" and "empty" in exc.value.message


def test_glob_error_never_quotes_the_disallowed_character() -> None:
    with pytest.raises(ValueError) as exc:
        cfg.validate_glob("ab$cd")
    assert "$" not in str(exc.value)
    assert "disallowed character at index 2" in str(exc.value)


def test_auto_approve_error_blames_the_flag_that_enabled_it(main_file: Path) -> None:
    main_file.write_text(MINIMAL + "auto_post: {enabled: false}\n")
    with pytest.raises(ConfigError) as exc:
        load_config(flags={"auto_approve.enabled": True})
    assert exc.value.key == "auto_approve.enabled"
    assert exc.value.problems[0].source == "flag auto_approve.enabled"


# #65: pass_env rejects exactly the names the gateway refuses.


def _config_refuses(name: str) -> bool:
    try:
        cfg.Jobs.model_validate({"pass_env": [name]})
    except ValueError:
        return True
    return False


@pytest.mark.parametrize("name", pass_env_corpus.CORPUS)
def test_pass_env_rejected_set_equals_the_gateways(name: str) -> None:
    from review_watch import gateway

    assert _config_refuses(name) == (gateway.pass_env_refusal(name) is not None)


@pytest.mark.parametrize("name", pass_env_corpus.REFUSED + pass_env_corpus.MALFORMED)
def test_pass_env_refused_name_fails_load_naming_the_key(tmp_path: Path, name: str) -> None:
    e = fails(tmp_path, body(f"jobs: {{pass_env: [A_OK, {json.dumps(name)}]}}\n"))
    assert e.key == "jobs.pass_env[1]", str(e)


@pytest.mark.parametrize("name", pass_env_corpus.ALLOWED)
def test_pass_env_allowed_name_loads(tmp_path: Path, name: str) -> None:
    c = load_text(tmp_path, body(f"jobs: {{pass_env: [{json.dumps(name)}]}}\n"))
    assert c.settings.jobs.pass_env == [name]


def test_pass_env_huge_list_of_allowed_names_loads_and_one_bad_is_found(tmp_path: Path) -> None:
    names = [f"V{i}" for i in range(5000)]
    c = load_text(tmp_path, body(f"jobs: {{pass_env: {json.dumps(names)}}}\n"))
    assert len(c.settings.jobs.pass_env) == 5000
    e = fails(tmp_path, body(f"jobs: {{pass_env: {json.dumps([*names, 'LD_PRELOAD'])}}}\n"))
    assert e.key == "jobs.pass_env[5000]"


def test_pass_env_empty_list_loads(tmp_path: Path) -> None:
    assert load_text(tmp_path, body("jobs: {pass_env: []}\n")).settings.jobs.pass_env == []


def test_pass_env_case_variants_of_one_name_are_distinct_allowed_names(tmp_path: Path) -> None:
    c = load_text(tmp_path, body("jobs: {pass_env: [My_Tok, MY_TOK]}\n"))
    assert c.settings.jobs.pass_env == ["My_Tok", "MY_TOK"]


@pytest.mark.parametrize("name", ["A" * 100_000, "A\x1b]52;c;ZZZZ\x07", "LD_" + "A" * 100, "A\nB"])
def test_pass_env_config_error_never_echoes_the_raw_name(tmp_path: Path, name: str) -> None:
    e = fails(tmp_path, body(f"jobs: {{pass_env: [{json.dumps(name)}]}}\n"))
    text = str(e) + " ".join(str(p) for p in e.problems)
    assert name not in text
    assert len(text) < 2000


def test_config_grammars_are_the_sanitize_grammars() -> None:
    from review_watch import sanitize

    for name, kind in {
        "_HOST": "host",
        "_REPO_ID": "repo_id",
        "_LOGIN": "login",
        "_POLICY": "policy",
        "_ACCOUNT_ID": "account_id",
        "_QUEUE": "queue",
        "_SKILL": "skill",
        "_ACTOR_NAME": "me_name",
    }.items():
        assert getattr(cfg, name) is sanitize.GRAMMARS[kind], name
    assert cfg.MAX_REPO_ID_CHARS == sanitize.MAX_REPO_ID_CHARS
