"""Notification templates: the pure compile and render rules (#47, design D-25)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from review_watch import hooks, noticetext
from review_watch.noticetext import RenderFailure, TemplateError, compile_template, render
from tests import schema_helpers
from tests.test_hooks import COUNTS, DRAFT, REPO

SHA = "a" * 40
ITEM = "rw-abcdefgh"
ROUND = f"{ITEM}#2"
PR = f"{REPO}#7"
DRAFT_PAYLOAD: dict[str, Any] = {
    "tool": "review-watch",
    "hook": "post-draft",
    "object_type": "round",
    "object_id": ROUND,
    "repo": REPO,
    "labels": [f"rw-item={ITEM}", "rw-round=2", f"pr={PR}"],
    "pr": PR,
    "item": ITEM,
    "n": 2,
    "head_sha": SHA,
    "event_id": f"{ROUND}-post-draft-1",
    "draft_id": DRAFT,
    "tier": 1,
    "verdict": "comment",
    "severity_counts": COUNTS,
    "coverage_status": "full",
}
ATTENTION_PAYLOAD: dict[str, Any] = {
    "tool": "review-watch",
    "hook": "post-attention",
    "object_type": "item",
    "object_id": ITEM,
    "repo": REPO,
    "labels": [f"rw-item={ITEM}", f"pr={PR}"],
    "pr": PR,
    "item": ITEM,
    "n": None,
    "head_sha": None,
    "event_id": f"{ITEM}-post-attention-1",
    "reason": "round_limit",
    "details": dict.fromkeys(hooks.ATTENTION_DETAIL_KEYS),
}
POST_PAYLOAD: dict[str, Any] = {
    "tool": "review-watch",
    "hook": "post-post",
    "object_type": "round",
    "object_id": ROUND,
    "repo": REPO,
    "labels": [f"rw-item={ITEM}", "rw-round=2", f"pr={PR}"],
    "pr": PR,
    "item": ITEM,
    "n": 2,
    "head_sha": SHA,
    "event_id": f"{ROUND}-post-post-1",
    "actor": "human:alice",
    "decision_ids": [],
    "review_id": "R_kwDO123",
    "automatic": False,
    "reanchored": True,
    "edited": False,
}
GOLDEN = {
    "post-draft": DRAFT_PAYLOAD,
    "post-attention": ATTENTION_PAYLOAD,
    "post-post": POST_PAYLOAD,
}


def rendered(hook: str, text: str, payload: dict[str, Any] | None = None) -> str:
    return render(compile_template(hook, text), payload or GOLDEN[hook])


# --- the field lists are the payloads' scalar leaves -------------------------------------


def _leaves(hook: str) -> set[str]:
    props = schema_helpers.load_schema(f"hooks/{hook}")["properties"]
    out: set[str] = set()
    for name, sub in props.items():
        if name in {"labels", "decision_ids", "text"}:
            continue
        if name == "details":
            out |= {f"details.{k}" for k in sub["properties"]}
        elif name == "severity_counts":
            counts = schema_helpers.load_schema("defs")["$defs"]["severity_counts"]
            out |= {f"severity_counts.{k}" for k in counts["properties"]}
        else:
            out.add(name)
    return out


@pytest.mark.parametrize("hook", noticetext.TEMPLATE_HOOKS)
def test_field_lists_equal_the_payload_schemas(hook: str) -> None:
    assert set(noticetext.FIELDS[hook]) == _leaves(hook)
    assert len(noticetext.FIELDS[hook]) == len(set(noticetext.FIELDS[hook]))


@pytest.mark.parametrize("hook", noticetext.TEMPLATE_HOOKS)
def test_field_lists_equal_the_payload_keys(hook: str) -> None:
    keys = hooks.PAYLOAD_KEYS[hook] - {"labels", "decision_ids"}
    top = {n for n in noticetext.FIELDS[hook] if "." not in n}
    nested = {n.split(".")[0] for n in noticetext.FIELDS[hook] if "." in n}
    assert top | nested == keys


def test_template_hooks_are_the_post_hooks() -> None:
    assert noticetext.TEMPLATE_HOOKS == hooks.POST_HOOKS


def test_the_golden_payloads_have_exactly_the_stored_keys() -> None:
    for hook, payload in GOLDEN.items():
        assert set(payload) == hooks.PAYLOAD_KEYS[hook]
        assert schema_helpers.errors(payload, f"hooks/{hook}") == []


# --- compile: refusals ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("", "empty"),
        ("x" * 1025, "at most 1024"),
        ("{{zz_nope}}", "unknown field"),
        ("{{ pr }}", "unknown field"),
        ("{{pr }}", "unknown field"),
        ("{{}}", "unknown field"),
        ("{{pr", "unterminated"),
        ("a {{ b", "unterminated"),
        ("{{{pr}}}", "unknown field"),
        ("{{pr}} {{", "unterminated"),
        ("{{labels}}", "list"),
        ("{{decision_ids}}", "list"),
        ("{{severity_counts}}", "object"),
        ("{{reason}}", "another hook"),
        ("{{details.waiting}}", "another hook"),
        ("{{PR}}", "unknown field"),
        ("{{pr}}\r", "character"),
        ("a\x00b", "character"),
        ("a\x1bb", "character"),
        ("a‮b", "character"),
        ("a​b", "character"),
        ("a b", "character"),
        ("a b", "character"),
        ("a﻿b", "character"),
        ("a\x7fb", "character"),
        ("a\ud800b", "character"),
        ("ab", "character"),
    ],
)
def test_bad_templates_are_refused_with_a_problem_and_never_the_text(
    text: str, problem: str
) -> None:
    with pytest.raises(TemplateError) as err:
        compile_template("post-draft", text)
    assert problem in str(err.value)
    visible = text.strip()
    if visible and len(visible) <= 30:
        assert visible not in str(err.value) or visible in {"{{}}"}


def test_the_message_never_echoes_template_text() -> None:
    secret = "hunter2-" + "x" * 20
    with pytest.raises(TemplateError) as err:
        compile_template("post-draft", f"{secret} {{{{ {secret} }}}}")
    assert secret not in str(err.value)
    with pytest.raises(TemplateError) as err:
        compile_template("post-draft", f"{{{{{secret}}}}}")
    assert secret not in str(err.value)


def test_thirty_two_tokens_are_allowed_and_thirty_three_are_not() -> None:
    compile_template("post-draft", "{{pr}}" * 32)
    with pytest.raises(TemplateError, match="at most 32"):
        compile_template("post-draft", "{{pr}}" * 33)


def test_one_thousand_twenty_four_characters_are_allowed() -> None:
    compile_template("post-draft", "x" * 1024)
    compile_template("post-draft", "{{pr}}" + "x" * 1018)


def test_pre_round_and_unknown_hooks_have_no_template() -> None:
    for hook in ("pre-round", "nope", ""):
        with pytest.raises(TemplateError, match="no template"):
            compile_template(hook, "x")


def test_another_hooks_name_is_refused_by_name_of_the_problem() -> None:
    with pytest.raises(TemplateError, match="another hook"):
        compile_template("post-draft", "{{actor}}")
    with pytest.raises(TemplateError, match="another hook"):
        compile_template("post-post", "{{verdict}}")
    with pytest.raises(TemplateError, match="another hook"):
        compile_template("post-attention", "{{severity_counts.major}}")


def test_tab_newline_and_ordinary_unicode_are_allowed_literals() -> None:
    assert rendered("post-draft", "a\tb\nc é ✓ \U0001f600 {{n}}") == ("a\tb\nc é ✓ \U0001f600 2")


def test_a_closing_brace_pair_outside_a_token_is_literal() -> None:
    assert rendered("post-draft", "}} {{n}} }}") == "}} 2 }}"
    assert rendered("post-draft", "{{n}}}") == "2}"


def test_a_non_string_template_is_refused() -> None:
    for bad in (None, 5, b"x", ["x"]):
        with pytest.raises(TemplateError, match="string"):
            compile_template("post-draft", bad)  # type: ignore[arg-type]


# --- render --------------------------------------------------------------------------------


def test_every_field_of_every_hook_renders() -> None:
    for hook, names in noticetext.FIELDS.items():
        payload = copy.deepcopy(GOLDEN[hook])
        if hook == "post-attention":
            payload["details"].update(waiting=3, retryable=True, host="github.com")
        out = rendered(hook, "|".join(f"{{{{{n}}}}}" for n in names), payload)
        assert len(out.split("|")) == len(names)


def test_values_render_as_json_scalars_do() -> None:
    assert rendered("post-draft", "{{tier}} {{n}} {{severity_counts.major}}") == "1 2 1"
    assert rendered("post-post", "{{automatic}} {{reanchored}}") == "false true"
    assert rendered("post-draft", "{{verdict}}/{{coverage_status}}/{{draft_id}}") == (
        f"comment/full/{DRAFT}"
    )


def test_null_and_a_null_object_render_empty() -> None:
    assert rendered("post-attention", "[{{n}}][{{head_sha}}][{{details.waiting}}]") == "[][][]"
    payload = copy.deepcopy(DRAFT_PAYLOAD)
    payload.update(verdict=None, severity_counts=None, coverage_status=None)
    assert rendered("post-draft", "[{{verdict}}][{{severity_counts.major}}]", payload) == "[][]"


def test_a_value_is_never_rescanned_for_tokens() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["review_id"] = "{{actor}}"  # not in the charset: a failure, never an expansion
    with pytest.raises(RenderFailure):
        rendered("post-post", "{{review_id}}", payload)
    # A value with brace-free text that merely looks like a name stays literal.
    payload["review_id"] = "actor"
    assert rendered("post-post", "{{review_id}} {{actor}}", payload) == "actor human:alice"


def test_single_pass_even_when_a_value_contains_braces_inside_the_charset_gap() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["review_id"] = "a}}b"
    with pytest.raises(RenderFailure) as err:
        rendered("post-post", "{{review_id}}", payload)
    assert err.value.cause == "charset"


@pytest.mark.parametrize(
    "bad",
    [
        "a b",
        "a\nb",
        "a\tb",
        'a"b',
        "a'b",
        "a<b",
        "a>b",
        "a`b",
        "a$b",
        "a&b",
        "a*b",
        "a[b",
        "a]b",
        "a{b",
        "a|b",
        "a;b",
        "a\\b",
        "a%b",
        "a(b",
        "a!b",
        "aéb",
        "a‮b",
        "١",  # an Arabic-Indic digit is not 0-9
        "a\x00b",
        "a\nb\n",
    ],
)
def test_a_value_outside_the_character_set_is_a_charset_failure(bad: str) -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["review_id"] = bad
    with pytest.raises(RenderFailure) as err:
        rendered("post-post", "x {{review_id}}", payload)
    assert err.value.cause == "charset"


def test_the_whole_character_set_renders() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["review_id"] = "AZaz09._:@/=+#-"
    assert rendered("post-post", "{{review_id}}", payload) == "AZaz09._:@/=+#-"


def test_an_unused_bad_value_does_not_matter() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["review_id"] = "a b"
    assert rendered("post-post", "{{actor}}", payload) == "human:alice"


def test_a_result_over_4096_characters_is_a_too_long_failure() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["review_id"] = "r" * 128
    exact = "{{review_id}}" * 32  # 32 * 128 = 4096
    assert len(rendered("post-post", exact, payload)) == 4096
    with pytest.raises(RenderFailure) as err:
        rendered("post-post", "y" + exact, payload)  # 4097
    assert err.value.cause == "too_long"


def test_a_wrong_typed_value_is_an_internal_failure() -> None:
    for bad in (1.5, [1], {"a": 1}, b"x"):
        payload = copy.deepcopy(POST_PAYLOAD)
        payload["review_id"] = bad
        with pytest.raises(RenderFailure) as err:
            rendered("post-post", "{{review_id}}", payload)
        assert err.value.cause == "internal"
    payload = copy.deepcopy(DRAFT_PAYLOAD)
    payload["severity_counts"] = 3
    with pytest.raises(RenderFailure) as err:
        rendered("post-draft", "{{severity_counts.major}}", payload)
    assert err.value.cause == "internal"


def test_a_missing_field_is_an_internal_failure() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    del payload["actor"]
    with pytest.raises(RenderFailure) as err:
        rendered("post-post", "{{actor}}", payload)
    assert err.value.cause == "internal"


def test_a_huge_integer_is_a_failure_not_an_exception_of_another_kind() -> None:
    payload = copy.deepcopy(POST_PAYLOAD)
    payload["n"] = 10**5000
    with pytest.raises(RenderFailure):
        rendered("post-post", "{{n}}", payload)


def test_the_boolean_is_not_rendered_as_an_integer() -> None:
    payload = copy.deepcopy(DRAFT_PAYLOAD)
    payload["tier"] = True
    assert rendered("post-draft", "{{tier}}", payload) == "true"


# --- the defaults ----------------------------------------------------------------------------


@pytest.mark.parametrize("hook", noticetext.TEMPLATE_HOOKS)
def test_the_default_text_renders_the_golden_payload(hook: str) -> None:
    out = render(noticetext.DEFAULTS[hook], GOLDEN[hook])
    assert out.startswith("review-watch: ")
    assert "{{" not in out and len(out) < 300


def test_the_default_texts_are_the_documented_ones() -> None:
    assert render(noticetext.DEFAULTS["post-draft"], DRAFT_PAYLOAD) == (
        f"review-watch: draft ready on {PR} (round 2, tier 1, verdict comment)"
    )
    assert render(noticetext.DEFAULTS["post-attention"], ATTENTION_PAYLOAD) == (
        f"review-watch: attention round_limit on item {ITEM}"
    )
    assert render(noticetext.DEFAULTS["post-post"], POST_PAYLOAD) == (
        f"review-watch: review posted on {PR} (round 2, human:alice)"
    )


def test_the_default_texts_render_a_payload_with_nulls() -> None:
    payload = copy.deepcopy(DRAFT_PAYLOAD)
    payload.update(verdict=None, n=1)
    assert render(noticetext.DEFAULTS["post-draft"], payload).endswith("verdict )")
    host_payload = copy.deepcopy(ATTENTION_PAYLOAD)
    host_payload.update(object_type="host", object_id="github.com", pr=None, reason="poll_failed")
    assert render(noticetext.DEFAULTS["post-attention"], host_payload) == (
        "review-watch: attention poll_failed on host github.com"
    )
