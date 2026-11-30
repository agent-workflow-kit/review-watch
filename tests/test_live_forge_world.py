"""The live suite's forge driver and world builder, tested with a fake runner (no host)."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from review_watch.config import load_config
from tests.live.budget import Budget, BudgetExceeded
from tests.live.cleanup import Cleanup
from tests.live.forge import (
    ForgeApi,
    ForgeError,
    SandboxFactory,
    SandboxPr,
    check_endpoint,
    repo_prefix,
    verify_sandbox,
)
from tests.live.runner import Outcome, Runner
from tests.live.settings import BudgetLimits, HostSandbox, LiveRefusal, LiveSettings
from tests.live.world import LiveWorld

GH = HostSandbox(
    "github", "github", "github.com", "o/review-watch-sandbox", "T_REV", "rev", "T_AUT", "aut"
)
GL = HostSandbox(
    "gitlab", "gitlab", "git.example.test", "grp/sub/rw-sandbox", "T_REV", "rev", "T_AUT", "aut"
)
LIMITS = BudgetLimits(2, 10.0, 3.0, 600)


def settings(tmp_path: Path, **kw: Any) -> LiveSettings:
    tools = {}
    for name in ("forgectl", "gh", "glab", "review_run", "pr_comment"):
        path = tmp_path / "tools" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
        tools[name] = path
    secrets = {"T_REV": "reviewer-secret-1", "T_AUT": "author-secret-22", "LLM": "llm-secret-333"}
    return LiveSettings(
        tmp_path / "live.yaml", {"github": GH, "gitlab": GL}, LIMITS, tools,
        kw.get("llm", "LLM"), secrets,
    )  # fmt: skip


class FakeRunner(Runner):
    def __init__(self, answers: Sequence[Any] = ()) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []
        self.answers = list(answers)

    def run(  # type: ignore[override]
        self, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path, timeout: float,
        stdin: bytes | None = None,
    ) -> Outcome:  # fmt: skip
        self.calls.append({"argv": list(argv), "env": dict(env), "stdin": stdin})
        answer = self.answers.pop(0) if self.answers else {}
        if isinstance(answer, Outcome):
            return answer
        return Outcome(tuple(argv), 0, json.dumps(answer), "")


def endpoint_of(argv: Sequence[str]) -> str:
    return next(a for a in argv if a.startswith(("repos/", "projects/")))


# --- check_endpoint ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sandbox", "method", "endpoint"),
    [
        (GH, "GET", "user"),
        (GH, "GET", "repos/o/review-watch-sandbox"),
        (GH, "POST", "repos/o/review-watch-sandbox/pulls"),
        (GH, "PUT", "repos/o/review-watch-sandbox/contents/live/a.txt"),
        (GH, "GET", "repos/o/review-watch-sandbox/pulls/3/reviews?per_page=100"),
        (GL, "GET", "users?username=rev"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/merge_requests"),
        (GL, "DELETE", "projects/grp%2Fsub%2Frw-sandbox/repository/branches/rw-live-ab12cd34-b1"),
    ],
)
def test_check_endpoint_allows_the_sandbox_and_the_identity_reads(
    sandbox: HostSandbox, method: str, endpoint: str
) -> None:
    check_endpoint(sandbox, method, endpoint)


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("POST", "repos/o/other-repo/pulls"),
        ("DELETE", "repos/o/review-watch-sandbox-two/git/refs/heads/x"),
        ("POST", "repos/o/review-watch-sandbox/../prod/pulls"),
        ("POST", "repos/o/review-watch-sandbox//pulls"),
        ("POST", "repos/o/review-watch-sandbox/pulls;rm"),
        ("POST", "user"),
        ("PATCH", "user/repos"),
        ("GET", "orgs/o/repos"),
        ("GET", "users?username=someone-else"),
        ("TRACE", "repos/o/review-watch-sandbox"),
        ("POST", "/repos/o/review-watch-sandbox/pulls"),
        ("POST", "repos/o/review-watch-sandbox/pulls%2e%2e/x"),
    ],
)
def test_check_endpoint_refuses_everything_outside_the_sandbox(method: str, endpoint: str) -> None:
    with pytest.raises(LiveRefusal):
        check_endpoint(GH, method, endpoint)


def test_repo_prefix_encodes_a_gitlab_path() -> None:
    assert repo_prefix(GL) == "projects/grp%2Fsub%2Frw-sandbox/"
    assert repo_prefix(GH) == "repos/o/review-watch-sandbox/"


# --- ForgeApi ---------------------------------------------------------------------------------


def api_for(tmp_path: Path, sandbox: HostSandbox, runner: FakeRunner) -> ForgeApi:
    def env_for(role: str) -> dict[str, str]:
        return {"ROLE": role}

    return ForgeApi(sandbox, settings(tmp_path), runner, env_for, tmp_path)


def test_a_github_call_builds_the_gh_argv_and_parses_json(tmp_path: Path) -> None:
    runner = FakeRunner([{"number": 7}])
    api = api_for(tmp_path, GH, runner)
    out = api.call("POST", "repos/o/review-watch-sandbox/pulls", {"title": "t"}, role="author")
    assert out == {"number": 7}
    call = runner.calls[0]
    assert call["argv"][1:6] == ["api", "--hostname", "github.com", "-X", "POST"]
    assert call["argv"][-3:] == ["repos/o/review-watch-sandbox/pulls", "--input", "-"]
    assert json.loads(call["stdin"]) == {"title": "t"} and call["env"] == {"ROLE": "author"}


def test_a_gitlab_call_sets_the_json_content_type(tmp_path: Path) -> None:
    runner = FakeRunner([None])
    api_for(tmp_path, GL, runner).call(
        "PUT",
        "projects/grp%2Fsub%2Frw-sandbox/merge_requests/2",
        {"state_event": "close"},
        role="author",
    )
    argv = runner.calls[0]["argv"]
    assert argv[0].endswith("glab") and "Content-Type: application/json" in argv


def test_a_failed_call_raises_with_the_tool_output_and_a_refused_one_never_runs(
    tmp_path: Path,
) -> None:
    runner = FakeRunner([Outcome(("gh",), 1, "", "HTTP 422")])
    api = api_for(tmp_path, GH, runner)
    with pytest.raises(ForgeError, match="HTTP 422"):
        api.call("GET", "repos/o/review-watch-sandbox")
    with pytest.raises(LiveRefusal):
        api.call("DELETE", "repos/o/elsewhere/git/refs/heads/x")
    assert len(runner.calls) == 1


def test_the_author_role_needs_an_author_account(tmp_path: Path) -> None:
    solo = HostSandbox("github", "github", "github.com", "o/review-watch-sandbox", "T_REV", "rev")
    with pytest.raises(LiveRefusal, match="author account"):
        api_for(tmp_path, solo, FakeRunner()).call(
            "GET", "repos/o/review-watch-sandbox", role="author"
        )


# --- SandboxFactory -----------------------------------------------------------------------------


def test_a_github_pr_is_created_step_by_step_and_every_step_registers_its_undo(
    tmp_path: Path,
) -> None:
    runner = FakeRunner([
        {"default_branch": "main"},
        {"object": {"sha": "b" * 40}},
        {},
        {"commit": {"sha": "c" * 40}},
        {"number": 5},
        {},
    ])  # fmt: skip
    cleanup = Cleanup()
    factory = SandboxFactory(api_for(tmp_path, GH, runner), cleanup)
    pr = factory.open_pr(files={"live/a.txt": "x\n"})
    assert pr.base_sha == "b" * 40
    assert (pr.number, pr.head_sha, pr.ref, pr.files) == (
        5,
        "c" * 40,
        "github.com/o/review-watch-sandbox#5",
        ("live/a.txt",),
    )
    steps = [c["argv"][-3 if c["stdin"] else -1] for c in runner.calls]
    assert steps[0] == "repos/o/review-watch-sandbox" and steps[1].endswith("git/ref/heads/main")
    assert steps[2].endswith("git/refs") and "contents/live/a.txt" in steps[3]
    assert steps[4].endswith("/pulls") and steps[5].endswith("requested_reviewers")
    content = json.loads(runner.calls[3]["stdin"])["content"]
    assert base64.b64decode(content) == b"x\n"
    assert json.loads(runner.calls[5]["stdin"]) == {"reviewers": ["rev"]}
    runner.answers = [{}, {}]
    assert cleanup.run() == []
    undo = [(c["argv"][5], endpoint_of(c["argv"])) for c in runner.calls[6:]]
    assert undo[0][0] == "PATCH" and undo[0][1].endswith("/pulls/5")
    assert undo[1][0] == "DELETE" and "git/refs/heads/rw-live-" in undo[1][1]


def test_a_failed_step_still_leaves_the_branch_to_be_deleted(tmp_path: Path) -> None:
    runner = FakeRunner([
        {"default_branch": "main"},
        {"object": {"sha": "b" * 40}},
        {},
        Outcome(("gh",), 1, "", "boom"),
    ])  # fmt: skip
    cleanup = Cleanup()
    with pytest.raises(ForgeError):
        SandboxFactory(api_for(tmp_path, GH, runner), cleanup).open_pr()
    assert len(cleanup) == 1


def test_a_gitlab_mr_asks_the_reviewer_by_id_and_closes_on_cleanup(tmp_path: Path) -> None:
    runner = FakeRunner([
        {"default_branch": "main"},
        {"commit": {"id": "a" * 40}},
        {},
        {"id": "d" * 40},
        [{"id": 42}],
        {"iid": 9},
    ])  # fmt: skip
    cleanup = Cleanup()
    pr = SandboxFactory(api_for(tmp_path, GL, runner), cleanup).open_pr()
    assert (
        pr.number == 9
        and pr.head_sha == "d" * 40
        and pr.ref == "git.example.test/grp/sub/rw-sandbox#9"
    )
    body = json.loads(runner.calls[5]["stdin"])
    assert body["reviewer_ids"] == [42] and body["target_branch"] == "main"
    assert len(cleanup) == 2


def test_a_pr_without_a_review_request_does_not_look_up_the_reviewer(tmp_path: Path) -> None:
    runner = FakeRunner(
        [{"default_branch": "main"}, {"commit": {"id": "a" * 40}}, {}, {"id": "e" * 40}, {"iid": 1}]
    )
    SandboxFactory(api_for(tmp_path, GL, runner), Cleanup()).open_pr(request_review=False)
    assert all("users?username" not in c["argv"] for c in runner.calls)


# --- LiveWorld -----------------------------------------------------------------------------------


def make_world(tmp_path: Path, sandbox: HostSandbox | None, **kw: Any) -> LiveWorld:
    return LiveWorld(
        settings(tmp_path, **kw),
        sandbox,
        tmp_path / "w",
        FakeRunner(),
        Budget(LIMITS),
        Cleanup(),
        {"PATH": "/usr/bin:/bin"},
    )


def test_each_role_sees_only_its_own_token(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    reviewer = world.env("reviewer")
    assert reviewer["T_REV"] == "reviewer-secret-1" and reviewer["GH_TOKEN"] == "reviewer-secret-1"
    assert "reviewer-secret-1" not in json.dumps(dict(world.env("author").items()))
    author = world.env("author")
    assert (
        author["GH_TOKEN"] == "author-secret-22" and "T_REV" not in author and "T_AUT" not in author
    )
    assert "LLM" not in reviewer, "the model credential is never in a plain environment"


def test_the_gitlab_token_uses_the_gitlab_variable(tmp_path: Path) -> None:
    env = make_world(tmp_path, GL).env()
    assert env["GITLAB_TOKEN"] == "reviewer-secret-1" and "GH_TOKEN" not in env


def test_billed_scope_reserves_first_and_exposes_the_model_key_only_inside(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    with world.billed_scope("one", undo=lambda: None):
        env = world.env()
        assert env["ANTHROPIC_API_KEY"] == "llm-secret-333"
        assert "LLM" not in env, "the model key never travels under its configured name"
    assert "ANTHROPIC_API_KEY" not in world.env() and "LLM" not in world.env()
    assert world.budget.runs == 1


def test_billed_scope_without_a_model_key_skips_and_reserves_nothing(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH, llm=None)
    with pytest.raises(pytest.skip.Exception), world.billed_scope("one", undo=lambda: None):
        pass
    assert world.budget.runs == 0


def test_billed_scope_over_the_cap_stops_the_session_and_never_opens(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    for label in ("a", "b"):
        with world.billed_scope(label, undo=lambda: None):
            pass
    with (
        pytest.raises(pytest.exit.Exception) as caught,
        world.billed_scope("c", undo=lambda: None),
    ):
        raise AssertionError("the scope must not open over the cap")
    assert caught.value.returncode == 3
    assert "ANTHROPIC_API_KEY" not in world.env()


def test_the_scope_closes_when_the_body_raises(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    undone: list[str] = []
    with (
        pytest.raises(RuntimeError),
        world.billed_scope("a", undo=lambda: undone.append("undo")),
    ):
        raise RuntimeError
    assert "ANTHROPIC_API_KEY" not in world.env()
    assert len(world.cleanup) == 1
    assert world.cleanup.run() == []
    assert undone == ["undo"]


def test_written_configs_load_in_review_watch_and_name_only_the_sandbox(tmp_path: Path) -> None:
    world = make_world(tmp_path, GL)
    path = world.write_configs(
        use_jobsctl=True, pass_env=["GITLAB_TOKEN"], extra_rw={"max_rounds": 2}
    )
    loaded = load_config(path)
    assert loaded.settings.hosts == ["git.example.test"]
    assert loaded.settings.include == ["git.example.test/grp/sub/rw-sandbox"]
    forgectl = yaml.safe_load((world.xdg_config / "forgectl" / "config.yaml").read_text())
    assert forgectl["hosts"]["git.example.test"] == {
        "token_env": "T_REV",
        "me": "rev",
        "backend": "gitlab",
    }
    assert "reviewer-secret-1" not in path.read_text() and "reviewer-secret-1" not in json.dumps(
        forgectl
    )


def test_a_built_in_host_gets_no_backend_key_and_tool_overrides_win(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    shim = tmp_path / "shim"
    path = world.write_configs(tool_overrides={"review_run": shim})
    doc = yaml.safe_load(path.read_text())
    assert doc["review_run_cmd"] == [str(shim)] and doc["forgectl_cmd"][0].endswith("forgectl")
    assert (
        "backend"
        not in yaml.safe_load((world.xdg_config / "forgectl" / "config.yaml").read_text())["hosts"][
            "github.com"
        ]
    )
    world.patch_forgectl({"hidden_repos": ["x"]})
    assert yaml.safe_load((world.xdg_config / "forgectl" / "config.yaml").read_text())[
        "hidden_repos"
    ] == ["x"]


def test_the_trusted_author_is_the_author_login(tmp_path: Path) -> None:
    path = make_world(tmp_path, GH).write_configs()
    assert yaml.safe_load(path.read_text())["tiers"] == {"trusted_authors": ["aut"]}


# --- round 1 review: the allow-list, the session check and the billed scope ----------------------

OWN = "rw-live-ab12cd34-b1"


@pytest.mark.parametrize(
    ("sandbox", "method", "endpoint"),
    [
        (GH, "PATCH", "repos/o/review-watch-sandbox"),  # the bare repo: settings, rename, archive
        (GH, "DELETE", "repos/o/review-watch-sandbox"),
        (GH, "POST", "repos/o/review-watch-sandbox/transfer"),
        (GH, "POST", "repos/o/review-watch-sandbox/forks"),
        (GH, "PUT", "repos/o/review-watch-sandbox/pulls/3/merge"),
        (GH, "PUT", "repos/o/review-watch-sandbox/collaborators/someone"),
        (GH, "POST", "repos/o/review-watch-sandbox/hooks"),
        (GH, "PUT", "repos/o/review-watch-sandbox/actions/secrets/X"),
        (GH, "DELETE", "repos/o/review-watch-sandbox/git/refs/heads/main"),  # not our branch
        (GH, "DELETE", "repos/o/review-watch-sandbox/git/refs/heads/rw-live-zz"),
        (GH, "DELETE", "repos/o/review-watch-sandbox/contents/live/a.txt"),
        (GH, "PATCH", "repos/o/review-watch-sandbox/pulls/x"),
        (GH, "GET", "repos/o/review-watch-sandbox/pulls/3/reviews?per_page=1000"),
        (GH, "GET", "repos/o/review-watch-sandbox/pulls/3/reviews?per_page=100&x=1"),
        (GH, "PUT", f"repos/o/review-watch-sandbox/git/refs/heads/{OWN}"),
        (GH, "POST", "repos/o/review-watch-sandbox/git/refs\n"),
        (GH, "POST", "repos/O/review-watch-sandbox/pulls"),  # the repo's spelling is exact
        (GL, "PUT", "projects/grp%2Fsub%2Frw-sandbox"),  # the bare project
        (GL, "DELETE", "projects/grp%2Fsub%2Frw-sandbox"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/fork"),
        (GL, "PUT", "projects/grp%2Fsub%2Frw-sandbox/merge_requests/2/merge"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/hooks"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/members"),
        (GL, "DELETE", "projects/grp%2Fsub%2Frw-sandbox/repository/branches/main"),
        (GL, "DELETE", "projects/grp/sub/rw-sandbox/repository/branches/" + OWN),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox-two/merge_requests"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/merge_requests/../x"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/variables"),
    ],
)
def test_check_endpoint_refuses_every_shape_the_suite_never_uses(
    sandbox: HostSandbox, method: str, endpoint: str
) -> None:
    with pytest.raises(LiveRefusal):
        check_endpoint(sandbox, method, endpoint)


@pytest.mark.parametrize(
    ("sandbox", "method", "endpoint"),
    [
        (GH, "GET", "repos/o/review-watch-sandbox/git/ref/heads/main"),
        (GH, "POST", "repos/o/review-watch-sandbox/git/refs"),
        (GH, "DELETE", f"repos/o/review-watch-sandbox/git/refs/heads/{OWN}"),
        (GH, "PATCH", "repos/o/review-watch-sandbox/pulls/12"),
        (GH, "POST", "repos/o/review-watch-sandbox/pulls/12/requested_reviewers"),
        (GH, "DELETE", "repos/o/review-watch-sandbox/pulls/12/requested_reviewers"),
        (GH, "POST", "repos/o/review-watch-sandbox/pulls/12/reviews"),
        (GL, "GET", "projects/grp%2Fsub%2Frw-sandbox"),
        (GL, "GET", "projects/grp%2Fsub%2Frw-sandbox/repository/branches/main"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/repository/branches"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/repository/commits"),
        (GL, "PUT", "projects/grp%2Fsub%2Frw-sandbox/merge_requests/9"),
        (GL, "POST", "projects/grp%2Fsub%2Frw-sandbox/merge_requests/9/approve"),
        (GL, "GET", "projects/grp%2Fsub%2Frw-sandbox/merge_requests/9/notes?per_page=100"),
        (GL, "GET", "projects/grp%2Fsub%2Frw-sandbox/merge_requests/9/approvals"),
        (GL, "GET", "users?username=aut"),
    ],
)
def test_check_endpoint_allows_exactly_the_shapes_the_factory_and_views_use(
    sandbox: HostSandbox, method: str, endpoint: str
) -> None:
    check_endpoint(sandbox, method, endpoint)


def test_every_call_the_factory_makes_passes_the_allow_list(tmp_path: Path) -> None:
    """The recorded calls of a full GitHub and GitLab PR life cycle all pass ``check_endpoint``
    (``ForgeApi.call`` checks each one; a refusal would have raised)."""
    gh = FakeRunner([
        {"default_branch": "main"}, {"object": {"sha": "b" * 40}}, {},
        {"commit": {"sha": "c" * 40}}, {"number": 5}, {},
        {"commit": {"sha": "d" * 40}}, {}, {}, {}, {}, {},
    ])  # fmt: skip
    factory = SandboxFactory(api_for(tmp_path, GH, gh), Cleanup())
    pr = factory.open_pr()
    factory.push(pr, "live/second.txt", "x\n")
    factory.rerequest(pr)
    factory.close(pr)
    gl = FakeRunner([
        {"default_branch": "main"}, {"commit": {"id": "a" * 40}}, {}, {"id": "d" * 40},
        [{"id": 42}], {"iid": 9}, {"id": "e" * 40}, {}, {}, {},
    ])  # fmt: skip
    factory2 = SandboxFactory(api_for(tmp_path, GL, gl), Cleanup())
    pr2 = factory2.open_pr()
    factory2.push(pr2, "live/second.txt", "x\n")
    factory2.rerequest(pr2)
    factory2.close(pr2)
    assert len(gh.calls) >= 10 and len(gl.calls) >= 8


def test_verify_sandbox_accepts_the_matching_logins_and_repo(tmp_path: Path) -> None:
    runner = FakeRunner(
        [{"login": "Rev"}, {"login": "aut"}, {"full_name": "o/review-watch-sandbox"}]
    )
    verify_sandbox(api_for(tmp_path, GH, runner))
    assert [c["env"]["ROLE"] for c in runner.calls] == ["reviewer", "author", "reviewer"]


def test_verify_sandbox_refuses_a_token_of_another_login_before_anything_else(
    tmp_path: Path,
) -> None:
    runner = FakeRunner([{"login": "someone-else"}])
    with pytest.raises(LiveRefusal, match="reviewer token.*someone-else"):
        verify_sandbox(api_for(tmp_path, GH, runner))
    assert len(runner.calls) == 1
    runner = FakeRunner([{"username": "rev"}, {"username": "not-aut"}])
    with pytest.raises(LiveRefusal, match="author token"):
        verify_sandbox(api_for(tmp_path, GL, runner))


@pytest.mark.parametrize(
    ("sandbox", "answer"),
    [
        (GH, {"full_name": "O/Review-Watch-Sandbox"}),
        (GL, {"path_with_namespace": "Grp/sub/rw-sandbox"}),
    ],
)
def test_verify_sandbox_refuses_a_repo_spelled_differently_by_the_host(
    tmp_path: Path, sandbox: HostSandbox, answer: dict[str, str]
) -> None:
    field = "login" if sandbox.backend == "github" else "username"
    runner = FakeRunner([{field: "rev"}, {field: "aut"}, answer])
    with pytest.raises(LiveRefusal, match="spelling must match exactly"):
        verify_sandbox(api_for(tmp_path, sandbox, runner))


def test_verify_sandbox_turns_a_failed_read_into_a_refusal(tmp_path: Path) -> None:
    runner = FakeRunner([Outcome(("gh",), 1, "", "HTTP 401")])
    with pytest.raises(LiveRefusal, match="cannot verify"):
        verify_sandbox(api_for(tmp_path, GH, runner))


def test_a_raise_inside_billed_scope_still_leaves_its_undo_on_the_cleanup_stack(
    tmp_path: Path,
) -> None:
    world = make_world(tmp_path, GH)
    ran: list[str] = []
    with pytest.raises(RuntimeError), world.billed_scope("x", undo=lambda: ran.append("undo")):
        raise RuntimeError("the billed call failed")
    assert len(world.cleanup) == 1
    assert world.cleanup.run() == [] and ran == ["undo"]


def test_the_billed_undo_is_registered_before_the_first_billed_call(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    with world.billed_scope("x", undo=lambda: None):
        assert len(world.cleanup) == 1


def test_cancel_runs_cancels_only_unfinished_runs_of_the_selector(tmp_path: Path) -> None:
    runner = FakeRunner([
        {"runs": [{"run_id": "rr-aaaaaaaa", "state": "running"},
                  {"run_id": "rr-bbbbbbbb", "state": "done"},
                  {"run_id": "rr-cccccccc", "state": "escalated"}]},
    ])  # fmt: skip
    world = make_world(tmp_path, GH)
    world.runner = runner
    world.cancel_runs("--label", "live=x")()
    argvs = [c["argv"] for c in runner.calls]
    assert argvs[0][1:] == ["list", "--label", "live=x", "--json"]
    cancelled = [a[2] for a in argvs[1:] if a[1] == "cancel"]
    assert cancelled == ["rr-aaaaaaaa", "rr-cccccccc"]


def test_a_child_timeout_is_clamped_to_the_time_left_inside_a_billed_scope(
    tmp_path: Path,
) -> None:
    now = [0.0]
    world = make_world(tmp_path, GH)
    world.budget = Budget(BudgetLimits(5, 100.0, 3.0, 600), clock=lambda: now[0])
    assert world.limit(1800) == 1800, "outside a scope nothing is clamped"
    with world.billed_scope("x", undo=lambda: None):
        now[0] = 500.0
        assert world.limit(1800) == pytest.approx(100.0)
        now[0] = 601.0
        with pytest.raises(BudgetExceeded):
            world.limit(10)


def test_a_billed_poll_is_refused_when_the_sandbox_has_another_review_request(
    tmp_path: Path,
) -> None:
    world = make_world(tmp_path, GH)
    world.runner = FakeRunner([{"items": [{"pr": "github.com/o/review-watch-sandbox#5"}]}])
    world.refuse_other_review_requests("github.com/o/review-watch-sandbox#5")
    world.runner = FakeRunner([
        {"items": [{"pr": "github.com/o/review-watch-sandbox#5"},
                   {"pr": "github.com/o/review-watch-sandbox#2"}]}
    ])  # fmt: skip
    with pytest.raises(pytest.fail.Exception, match="other open review requests"):
        world.refuse_other_review_requests("github.com/o/review-watch-sandbox#5")


def test_a_request_in_another_repo_does_not_refuse_the_billed_poll(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH)
    runner = FakeRunner([{"items": [
        {"pr": "github.com/o/review-watch-sandbox#5"}, {"pr": "github.com/o/elsewhere#2"},
    ]}])  # fmt: skip
    world.runner = runner
    world.refuse_other_review_requests("github.com/o/review-watch-sandbox#5")
    argv = runner.calls[0]["argv"]
    assert argv[argv.index("--state") + 1] == "open"
    assert argv[argv.index("--limit") + 1] == "1000"


def test_the_billed_poll_check_is_skipped_without_a_model_credential(tmp_path: Path) -> None:
    world = make_world(tmp_path, GH, llm=None)
    runner = FakeRunner()
    world.runner = runner
    world.refuse_other_review_requests("github.com/o/review-watch-sandbox#5")
    assert runner.calls == []


def test_a_gitlab_rerequest_empties_the_reviewer_set_then_restores_it(tmp_path: Path) -> None:
    runner = FakeRunner([{}, [{"id": 42}], {}])
    factory = SandboxFactory(api_for(tmp_path, GL, runner), Cleanup())
    factory.rerequest(SandboxPr(9, "b", "s", "r", "main"))
    bodies = [json.loads(c["stdin"]) for c in runner.calls if c["stdin"]]
    assert bodies == [{"reviewer_ids": []}, {"reviewer_ids": [42]}]
