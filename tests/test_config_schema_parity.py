"""Loader and schema parity (#107): each case runs one document through ``schemas/config.json``
(or a ``schemas/defs.json`` definition) and the loader, and both must give the expected verdict.

Documents are JSON text (valid YAML), so what the schema sees is what the loader reads. The
schema is checked with the Python ``jsonschema`` package, whose ``pattern`` is ``re.search``, so a
pattern ending in ``$`` would let a trailing newline through; the patterns end in ``(?![\\s\\S])``
and the cases include a trailing newline.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from review_watch import config as cfg
from review_watch.config import ConfigError, load_config
from review_watch.sanitize import is_valid_id
from tests import schema_helpers as sh

HOST = "git.example.com"
SCHEMA = sh.load_schema("config")


def schema_ok(doc: Any) -> bool:
    return not list(sh.Draft202012Validator(SCHEMA, registry=sh.registry()).iter_errors(doc))


def loader_ok(tmp_path: Path, doc: Any) -> bool:
    d = tmp_path / "explicit"
    d.mkdir(mode=0o700, parents=True)
    d.chmod(0o700)
    p = d / "config.yaml"
    p.write_text(json.dumps(doc), encoding="utf-8")
    p.chmod(0o600)
    try:
        load_config(p)
    except ConfigError:
        return False
    return True


def both(tmp_path: Path, doc: Any, expected: bool) -> None:
    assert (schema_ok(doc), loader_ok(tmp_path, doc)) == (expected, expected), json.dumps(doc)[:300]


def doc_with(path: tuple[str, ...], value: Any, **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {"hosts": [HOST], **copy.deepcopy(extra)}
    node = doc
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value
    return doc


def repo_doc(repo_id: str, override: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"hosts": [HOST], "repos": {repo_id: override or {}}}


# --- 1. cron.schedule ----------------------------------------------------------------------

SCHEDULES = [
    ("*/5 * * * *", True),
    ("0 9 * * mon-fri", True),
    ("0 0 1 jan *", True),
    ("0 0 * JAN SUN", True),
    ("0 0 * Jan-Mar Mon,Wed", True),
    ("1,2,3 */2 1-5/2 * 1-5", True),
    ("mon * * * *", False),
    ("* jan * * *", False),
    ("* * jan * *", False),
    ("* * * mon *", False),
    ("* * * * jan", False),
    ("* * * * funday", False),
    ("5x * * * *", False),
    ("*/ * * * *", False),
    ("1- * * * *", False),
    ("*-5 * * * *", False),
    ("1,,2 * * * *", False),
    ("* * * *", False),
    ("* * * * * *", False),
    ("*  * * * *", False),
    ("* * * * *x", False),
    (" * * * * *", False),
    ("0 " * 4 + "a" * 130, False),
    # Non-ASCII letters that fold to ASCII ones under Unicode case-insensitive matching.
    ("* * * \u017fep *", False),
    ("* * * * \u017fat", False),
    ("* * * * fr\u0130", False),
    ("* * * * fr\u0131", False),
    ("* * * * *\n", False),
]

MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DAYS = "sun mon tue wed thu fri sat".split()


def _case_variants(name: str) -> list[str]:
    return [name, name.upper(), name.capitalize(), name[0] + name[1:].upper()]


NAMED_SCHEDULES = (
    [(f"* * * {v} *", True) for m in MONTHS for v in _case_variants(m)]
    + [(f"* * * {v}-{v} *", True) for m in MONTHS for v in _case_variants(m)[:1]]
    + [(f"* * * * {v}", True) for d in DAYS for v in _case_variants(d)]
    + [(f"* * * * {v},{v}-{v}", True) for d in DAYS for v in _case_variants(d)[:1]]
    + [(f"* * {m} * *", False) for m in MONTHS]
    + [(f"* * * * {m}", False) for m in MONTHS]
    + [(f"* * * {d} *", False) for d in DAYS]
    + [(f"* * {d} * *", False) for d in DAYS]
)


@pytest.mark.parametrize(("schedule", "expected"), NAMED_SCHEDULES)
def test_cron_every_month_and_day_name(tmp_path: Path, schedule: str, expected: bool) -> None:
    from review_watch import cron

    both(tmp_path, doc_with(("cron", "schedule"), schedule), expected)
    assert cron.valid_schedule(schedule) is expected


@pytest.mark.parametrize(("schedule", "expected"), SCHEDULES)
def test_cron_schedule(tmp_path: Path, schedule: str, expected: bool) -> None:
    both(tmp_path, doc_with(("cron", "schedule"), schedule), expected)


@pytest.mark.parametrize(("schedule", "expected"), SCHEDULES)
def test_cron_install_grammar_is_the_config_grammar(schedule: str, expected: bool) -> None:
    from review_watch import cron

    assert cron.valid_schedule(schedule) is expected
    assert bool(cfg.CRON_SCHEDULE.fullmatch(schedule)) is (expected and len(schedule) <= 128)


# --- 2. duration -----------------------------------------------------------------------------

DURATIONS = [
    ("0", True),
    ("0s", True),
    ("90d", True),
    ("007s", True),
    ("123456789d", True),
    ("1234567890d", False),
    ("00000000000s", False),
    ("1", False),
    ("1x", False),
    ("-1s", False),
    ("1.5s", False),
    ("s", False),
    ("", False),
    (" 1s", False),
    ("1s\n", False),
    ("0\n", False),
]


@pytest.mark.parametrize(("value", "expected"), DURATIONS)
def test_duration_in_config(tmp_path: Path, value: str, expected: bool) -> None:
    both(tmp_path, doc_with(("retention", "closed"), value), expected)


@pytest.mark.parametrize(("value", "expected"), DURATIONS)
def test_duration_in_defs(value: str, expected: bool) -> None:
    assert (not sh.errors(value, "defs", "duration")) is expected


# --- 3. host and repo_id ---------------------------------------------------------------------

LONG_NAME = ".".join(["a" * 61] * 4)  # 247 characters
assert len(LONG_NAME) == 247
HOSTS = [
    (HOST, True),
    (f"{HOST}:1", True),
    (f"{HOST}:65535", True),
    (f"{HOST}:00080", True),
    (f"{HOST}:65536", False),
    (f"{HOST}:99999", False),
    (f"{HOST}:0", False),
    (f"{HOST}:00000", False),
    (f"{HOST}:123456", False),
    (f"{HOST}:6553a", False),
    (f"{HOST}:", False),
    ("a" * 253, True),
    ("a" * 254, False),
    ("a" * 253 + ":65535", True),
    ("a" * 254 + ":80", False),
    (LONG_NAME + ".bbbbb", True),
    (LONG_NAME + ".bbbbbb", False),
    ("Git.example.com", False),
    ("", False),
    (f"{HOST}\n", False),
    (f"{HOST}:80\n", False),
]


@pytest.mark.parametrize(("value", "expected"), HOSTS)
def test_host_in_config(tmp_path: Path, value: str, expected: bool) -> None:
    both(tmp_path, {"hosts": [value]}, expected)


@pytest.mark.parametrize(("value", "expected"), HOSTS)
def test_host_in_defs(value: str, expected: bool) -> None:
    assert (not sh.errors(value, "defs", "host")) is expected
    assert is_valid_id("host", value) is (expected and len(value) <= 261)


def _repo_cases() -> list[tuple[str, bool]]:
    out = [(f"{host}/team/service", ok) for host, ok in HOSTS if host]
    tail = "/" + "p" * 8
    head = f"{HOST}"
    fill = 512 - len(head) - len(tail)
    out += [
        (head + tail + "/" + "q" * (fill - 1), True),
        (head + tail + "/" + "q" * fill, False),
        (f"{HOST}/a/../b", False),
        (f"{HOST}", False),
        (f"{HOST}/", False),
        (f"{HOST}/a//b", False),
        (f"{HOST}/a b", False),
        (f"{HOST}/a/b\n", False),
    ]
    return out


REPOS = _repo_cases()


def test_repo_cases_hit_the_cap_exactly() -> None:
    at = [r for r, ok in REPOS if len(r) == 512]
    over = [r for r, ok in REPOS if len(r) == 513]
    assert at and over


@pytest.mark.parametrize(("value", "expected"), REPOS)
def test_repo_id_in_config(tmp_path: Path, value: str, expected: bool) -> None:
    both(tmp_path, repo_doc(value), expected)


@pytest.mark.parametrize(("value", "expected"), REPOS)
def test_repo_id_in_defs(value: str, expected: bool) -> None:
    assert (not sh.errors(value, "defs", "repo_id")) is expected
    assert is_valid_id("repo_id", value) is expected


# --- 4. me.name ------------------------------------------------------------------------------

ME_NAMES: list[tuple[Any, bool]] = [
    (None, True),
    ("alice", True),
    ("a.b_c@d-e", True),
    ("a" * 64, True),
    ("a" * 65, False),
    ("a" * 128, False),
    ("", False),
    ("a b", False),
    ("a/b", False),
    ("ä", False),
    (5, False),
    (True, False),
]


@pytest.mark.parametrize(("value", "expected"), ME_NAMES)
def test_me_name(tmp_path: Path, value: Any, expected: bool) -> None:
    both(tmp_path, doc_with(("me", "name"), value), expected)


def test_me_name_newline_is_refused_by_the_schema_too() -> None:
    assert not schema_ok(doc_with(("me", "name"), "alice\n"))


# --- 5. hook timeout -------------------------------------------------------------------------

TIMEOUTS: list[tuple[Any, bool]] = [
    (1, True),
    (30, True),
    (600, True),
    (0, False),
    (-1, False),
    (601, False),
    (True, False),
    (30.5, False),
    ("30", False),
    ("0", False),
    ("0s", False),
    ("0ms", False),
    ("0d", False),
    ("1ms", True),
    ("30s", True),
    ("0030s", True),
    ("600s", True),
    ("601s", False),
    ("10m", True),
    ("11m", False),
    ("599999ms", True),
    ("600000ms", True),
    ("600001ms", False),
    ("1h", False),
    ("1d", False),
    ("1x", False),
    ("1234567890s", False),
    ("", False),
    (None, False),
]


@pytest.mark.parametrize("hook", ["pre-round", "post-draft", "post-attention", "post-post"])
@pytest.mark.parametrize(("value", "expected"), TIMEOUTS)
def test_hook_timeout(tmp_path: Path, hook: str, value: Any, expected: bool) -> None:
    doc = {"hosts": [HOST], "hooks": {hook: [{"cmd": "true", "timeout": value}]}}
    both(tmp_path, doc, expected)


# --- 6. per-repo null ------------------------------------------------------------------------

NULLABLE_REPO_KEYS = [
    ("max_rounds",),
    ("max_attempts",),
    ("max_concurrent",),
    ("tiers",),
    ("tiers", "lines"),
    ("tiers", "files"),
    ("tiers", "sensitive_globs"),
    ("tiers", "allow_forks"),
    ("max_post_tier",),
    ("max_approve_tier",),
    ("off_limits",),
    ("auto_post",),
    ("auto_post", "enabled"),
    ("auto_post", "policy"),
    ("auto_approve",),
    ("auto_approve", "enabled"),
    ("auto_approve", "policy"),
    ("auto_approve", "paths"),
    ("review",),
    ("review", "skill"),
]


@pytest.mark.parametrize("path", NULLABLE_REPO_KEYS, ids=lambda p: ".".join(p))
def test_per_repo_null_means_inherit(tmp_path: Path, path: tuple[str, ...]) -> None:
    override: dict[str, Any] = {}
    node = override
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = None
    both(tmp_path, repo_doc(f"{HOST}/team/service", override), True)


GLOBAL_ONLY_REPO_KEYS = [
    ("include",),
    ("exclude",),
    ("start",),
    ("authors",),
    ("templates",),
    ("tiers", "trusted_authors"),
    ("auto_approve", "trusted_author_ids"),
    ("hooks",),
    ("me",),
]


@pytest.mark.parametrize("path", GLOBAL_ONLY_REPO_KEYS, ids=lambda p: ".".join(p))
def test_per_repo_null_of_a_global_only_key_is_refused(
    tmp_path: Path, path: tuple[str, ...]
) -> None:
    override: dict[str, Any] = {}
    node = override
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = None
    both(tmp_path, repo_doc(f"{HOST}/team/service", override), False)


def test_global_null_is_not_allowed_for_a_key_with_no_null(tmp_path: Path) -> None:
    for key in ("max_rounds", "max_attempts", "max_concurrent", "max_post_tier", "off_limits"):
        both(tmp_path / key, {"hosts": [HOST], key: None}, False)


# --- shared account-key cap (follow-up b of #108) ---------------------------------------------


def test_account_key_cap_agrees_across_loader_hard_rules_and_skip_rules() -> None:
    from review_watch import hardrules, skiprules

    ok, over = "a" * 171 + ":" + "b" * 128, "a" * 172 + ":" + "b" * 128
    assert (len(ok), len(over)) == (300, 301)
    for key, expected in ((ok, True), (over, False)):
        assert (not sh.errors(key, "config", "host_account_id")) is expected
        assert is_valid_id("account_id", key) is expected
        for call in (
            lambda k=key: hardrules.compile_authors({k: {"start": "skip"}}),
            lambda k=key: skiprules.SkipConfig.from_strings(
                external_authors="skip", trusted_authors=[], trusted_author_ids=[k], authors={}
            ),
        ):
            try:
                call()
                raised = False
            except ValueError:
                raised = True
            assert raised is not expected


def test_hooks_repo_uses_the_repo_id_cap() -> None:
    from review_watch import hooks

    at = f"{HOST}/" + "p" * (512 - len(HOST) - 1)
    for repo, ok in ((at, True), (at + "p", False), (f"{HOST}:65536/a/b", False)):
        call = lambda r=repo: hooks._base("post-draft", "round", "x", r, None, None, None, None)  # noqa: E731
        if ok:
            assert call()["repo"] == repo
        else:
            with pytest.raises(hooks.HookConfigError):
                call()


def test_log_specs_apply_the_host_and_repo_limits() -> None:
    from review_watch import log as lg

    at = f"{HOST}/" + "p" * (512 - len(HOST) - 1)
    for spec, value, ok in (
        (lg.REPO_SPEC, at, True),
        (lg.REPO_SPEC, at + "p", False),
        (lg.REPO_SPEC, f"{HOST}:65536/a/b", False),
        (lg.HOST_SPEC, "a" * 253, True),
        (lg.HOST_SPEC, "a" * 254, False),
        (lg.HOST_SPEC, f"{HOST}:0", False),
    ):
        if ok:
            assert spec.check(value) == value
        else:
            with pytest.raises(lg.LogRecordInvalid):
                spec.check(value)


# --- pr carries the host, port and repository caps of repo_id (#107) -----------------------


def _pr_cases() -> list[tuple[str, bool]]:
    out = [(f"{host}/team/service#5", ok) for host, ok in HOSTS if host and "\n" not in host]
    tail = "/" + "p" * 8
    fill = 512 - len(HOST) - len(tail)
    out += [
        (HOST + tail + "/" + "q" * (fill - 1) + "#1", True),
        (HOST + tail + "/" + "q" * (fill - 1) + "#1234567890", True),
        (HOST + tail + "/" + "q" * fill + "#1", False),
        (f"{HOST}/a/b#0", False),
        (f"{HOST}/a/b#12345678901", False),
        (f"{HOST}/a/b#5\n", False),
        (f"{HOST}/a/../b#5", False),
    ]
    return out


PRS = _pr_cases()


def test_pr_cases_hit_the_cap_exactly() -> None:
    assert any(len(p.split("#")[0]) == 512 and ok for p, ok in PRS)
    assert any(len(p.split("#")[0]) == 513 and not ok for p, ok in PRS)


@pytest.mark.parametrize(("value", "expected"), PRS)
def test_pr_in_defs(value: str, expected: bool) -> None:
    assert (not sh.errors(value, "defs", "pr")) is expected


@pytest.mark.parametrize(("value", "expected"), PRS)
def test_pr_in_hooks(value: str, expected: bool) -> None:
    from review_watch import hooks

    if expected:
        assert hooks._base("post-draft", "round", "x", None, value, None, None, None)["pr"] == value
    else:
        with pytest.raises(hooks.HookConfigError):
            hooks._base("post-draft", "round", "x", None, value, None, None, None)


@pytest.mark.parametrize(("value", "expected"), PRS)
def test_pr_in_log(value: str, expected: bool) -> None:
    from review_watch import log as lg

    if expected:
        assert lg.PR_SPEC.check(value) == value
    else:
        with pytest.raises(lg.LogRecordInvalid):
            lg.PR_SPEC.check(value)


# --- documented gaps: the loader is stricter than the schema -------------------------------------


@pytest.mark.parametrize("hook", ["pre-round", "post-draft"])
@pytest.mark.parametrize("value", [30.0, 1.0, 600.0])
def test_known_gap_hook_timeout_float_with_integral_value(
    tmp_path: Path, hook: str, value: float
) -> None:
    """JSON Schema counts 30.0 as an integer; the loader refuses a float (fail closed)."""
    doc = {"hosts": [HOST], "hooks": {hook: [{"cmd": "true", "timeout": value}]}}
    assert (schema_ok(doc), loader_ok(tmp_path, doc)) == (True, False)


def test_known_gap_integral_float_per_repo_integer(tmp_path: Path) -> None:
    doc = repo_doc(f"{HOST}/team/service", {"max_rounds": 5.0})
    assert (schema_ok(doc), loader_ok(tmp_path, doc)) == (True, False)


def test_per_repo_allow_forks_zero_is_refused_by_both(tmp_path: Path) -> None:
    for value in (0, 1, "false"):
        doc = repo_doc(f"{HOST}/team/service", {"tiers": {"allow_forks": value}})
        both(tmp_path / str(value), doc, False)


# --- 7. trailing newline in every anchored pattern --------------------------------------------

NEWLINE_FIELDS: list[tuple[tuple[str, ...], str]] = [
    (("gate", "timeout"), "30s"),
    (("gate", "timeout"), "5m"),
    (("poll", "deadline"), "10m"),
    (("poll", "nudge_gap"), "2m"),
    (("revert", "window"), "7d"),
    (("revert", "settle"), "2h"),
    (("revert", "interval"), "1h"),
    (("limits", "timezone"), "UTC"),
    (("jobs", "queue"), "reviews"),
    (("review", "skill"), "review"),
    (("repos", "a.example.com/o/r", "review", "skill"), "review"),
    (("tiers", "sensitive_globs"), "docs/**"),
]


def _newline_doc(path: tuple[str, ...], value: str) -> dict[str, Any]:
    if path[-1] == "sensitive_globs":
        return doc_with(path, [value])
    return doc_with(path, value)


@pytest.mark.parametrize(("path", "value"), NEWLINE_FIELDS)
def test_trailing_newline_is_refused_by_schema_and_loader(
    tmp_path: Path, path: tuple[str, ...], value: str
) -> None:
    (tmp_path / "ok").mkdir()
    (tmp_path / "bad").mkdir()
    both(tmp_path / "ok", _newline_doc(path, value), True)
    both(tmp_path / "bad", _newline_doc(path, value + "\n"), False)


@pytest.mark.parametrize("section", ["auto_post", "auto_approve"])
def test_policy_name_trailing_newline_is_a_documented_schema_gap(
    tmp_path: Path, section: str
) -> None:
    # Documented gap: $defs/policy_name is pinned to gatectl's literal pattern (docs/interface.md,
    # tests/test_prose_schema.py), which ends in `$`, so the schema accepts a trailing newline.
    # The loader still refuses it.
    doc = doc_with(("repos", "a.example.com/o/r", section, "policy"), "review-post\n")
    assert schema_ok(doc) is True
    assert loader_ok(tmp_path, doc) is False


def test_pass_env_trailing_newline_is_refused_by_schema_and_loader(tmp_path: Path) -> None:
    (tmp_path / "ok").mkdir()
    (tmp_path / "bad").mkdir()
    both(tmp_path / "ok", doc_with(("jobs", "pass_env"), ["MY_VAR"]), True)
    both(tmp_path / "bad", doc_with(("jobs", "pass_env"), ["MY_VAR\n"]), False)
