"""Create and remove sandbox PRs through ``gh api`` and ``glab api``.

Only two kinds of call exist: reads of the sandbox repo (and the two identity lookups) and writes
inside the sandbox repo's own path. ``check_endpoint`` refuses everything else before a process
starts, so a bug in a test cannot write to another repo. Each thing created registers its undo on
the cleanup stack at once (close the PR, delete the branch).
"""

from __future__ import annotations

import base64
import json
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from tests.live.cleanup import Cleanup
from tests.live.runner import Runner
from tests.live.settings import HostSandbox, LiveRefusal, LiveSettings

_TAIL = re.compile(r"[A-Za-z0-9_./=&?-]*")
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
API_TIMEOUT = 60.0


class ForgeError(Exception):
    """A host API call failed (the message holds the redacted tool output)."""


def repo_prefix(sandbox: HostSandbox) -> str:
    if sandbox.backend == "github":
        return f"repos/{sandbox.repo}/"
    return f"projects/{quote(sandbox.repo, safe='')}/"


def check_endpoint(sandbox: HostSandbox, method: str, endpoint: str) -> None:
    """Refuse any call that is not inside the sandbox repo (or an allowed identity read)."""
    if method not in _METHODS:
        raise LiveRefusal(f"refused method {method!r}")
    if method == "GET" and endpoint in {"user", f"users?username={sandbox.login}"}:
        return
    if (
        method == "GET"
        and sandbox.author_login
        and endpoint == f"users?username={sandbox.author_login}"
    ):
        return
    prefix = repo_prefix(sandbox)
    bare = endpoint.rstrip("/")
    if not (endpoint.startswith(prefix) or bare == prefix.rstrip("/")):
        raise LiveRefusal(f"refused {method} {endpoint!r}: outside the sandbox {sandbox.repo_id}")
    tail = endpoint[len(prefix) :]
    if not _TAIL.fullmatch(tail) or ".." in tail or "//" in tail or tail.startswith("/"):
        raise LiveRefusal(f"refused {method} {endpoint!r}: not a plain sandbox path")


class ForgeApi:
    """One sandbox's API; ``env_for(role)`` is the scratch environment with that role's token."""

    def __init__(
        self,
        sandbox: HostSandbox,
        settings: LiveSettings,
        runner: Runner,
        env_for: Callable[[str], Mapping[str, str]],
        cwd: Path,
    ) -> None:
        self.sandbox = sandbox
        self.settings = settings
        self.runner = runner
        self.env_for = env_for
        self.cwd = cwd

    def call(
        self,
        method: str,
        endpoint: str,
        body: Mapping[str, Any] | None = None,
        *,
        role: str = "reviewer",
    ) -> Any:
        check_endpoint(self.sandbox, method, endpoint)
        if role == "author" and not self.sandbox.author_token_env:
            raise LiveRefusal(
                "this step needs the author account (author_token_env) in the settings"
            )
        if self.sandbox.backend == "github":
            argv = [
                str(self.settings.tool("gh")),
                "api",
                "--hostname",
                self.sandbox.host,
                "-X",
                method,
            ]
            argv += ["-H", "Accept: application/vnd.github+json"]
        else:
            argv = [
                str(self.settings.tool("glab")),
                "api",
                "--hostname",
                self.sandbox.host,
                "-X",
                method,
            ]
        argv.append(endpoint)
        stdin: bytes | None = None
        if body is not None:
            argv += ["--input", "-"]
            if self.sandbox.backend == "gitlab":
                argv += ["-H", "Content-Type: application/json"]
            stdin = json.dumps(body).encode()
        result = self.runner.run(
            argv, env=self.env_for(role), cwd=self.cwd, timeout=API_TIMEOUT, stdin=stdin
        )
        if result.code != 0:
            raise ForgeError(f"{method} {endpoint}: {result.describe()}")
        text = result.out.strip()
        return json.loads(text) if text else None


@dataclass(frozen=True)
class SandboxPr:
    number: int
    branch: str
    head_sha: str
    ref: str  # host/owner/repo#N, forgectl's PR reference
    default_branch: str
    files: tuple[str, ...] = ()
    base_sha: str = ""


class SandboxFactory:
    """Open, change, re-request and close PRs in the sandbox, always as the author account."""

    def __init__(self, api: ForgeApi, cleanup: Cleanup) -> None:
        self.api = api
        self.cleanup = cleanup
        self.sandbox = api.sandbox
        self._tag = f"rw-live-{secrets.token_hex(4)}"
        self._count = 0
        self._reviewer_id: int | None = None

    def _name(self, what: str) -> str:
        self._count += 1
        return f"{self._tag}-{what}{self._count}"

    def _default_branch(self) -> tuple[str, str]:
        sb = self.sandbox
        if sb.backend == "github":
            info = self.api.call("GET", f"repos/{sb.repo}", role="author")
            name = str(info["default_branch"])
            ref = self.api.call("GET", f"repos/{sb.repo}/git/ref/heads/{name}", role="author")
            return name, str(ref["object"]["sha"])
        enc = quote(sb.repo, safe="")
        info = self.api.call("GET", f"projects/{enc}", role="author")
        name = str(info["default_branch"])
        branch = self.api.call("GET", f"projects/{enc}/repository/branches/{name}", role="author")
        return name, str(branch["commit"]["id"])

    def _reviewer(self) -> int:
        if self._reviewer_id is None:
            users = self.api.call("GET", f"users?username={self.sandbox.login}", role="author")
            if not users:
                raise ForgeError(f"no GitLab user {self.sandbox.login}")
            self._reviewer_id = int(users[0]["id"])
        return self._reviewer_id

    def open_pr(
        self,
        *,
        files: Mapping[str, str] | None = None,
        title: str = "review-watch live test",
        request_review: bool = True,
    ) -> SandboxPr:
        sb = self.sandbox
        files = dict(files or {f"live/{self._tag}.txt": "line one\nline two\nline three\n"})
        default, base_sha = self._default_branch()
        branch = self._name("b")
        if sb.backend == "github":
            self.api.call(
                "POST",
                f"repos/{sb.repo}/git/refs",
                {"ref": f"refs/heads/{branch}", "sha": base_sha},
                role="author",
            )
            self.cleanup.add(
                f"delete branch {sb.repo_id}:{branch}",
                lambda: self.api.call(
                    "DELETE", f"repos/{sb.repo}/git/refs/heads/{branch}", role="author"
                ),
            )
            head = ""
            for path, content in files.items():
                done = self.api.call(
                    "PUT",
                    f"repos/{sb.repo}/contents/{path}",
                    {
                        "message": "review-watch live test",
                        "content": base64.b64encode(content.encode()).decode(),
                        "branch": branch,
                    },
                    role="author",
                )
                head = str(done["commit"]["sha"])
            pr = self.api.call(
                "POST",
                f"repos/{sb.repo}/pulls",
                {
                    "title": title,
                    "head": branch,
                    "base": default,
                    "body": "Created by the review-watch live suite; safe to close.",
                },
                role="author",
            )
            number = int(pr["number"])
            self.cleanup.add(
                f"close PR {sb.repo_id}#{number}",
                lambda: self.api.call(
                    "PATCH", f"repos/{sb.repo}/pulls/{number}", {"state": "closed"}, role="author"
                ),
            )
            if request_review:
                self.api.call(
                    "POST",
                    f"repos/{sb.repo}/pulls/{number}/requested_reviewers",
                    {"reviewers": [sb.login]},
                    role="author",
                )
        else:
            enc = quote(sb.repo, safe="")
            self.api.call(
                "POST",
                f"projects/{enc}/repository/branches",
                {"branch": branch, "ref": default},
                role="author",
            )
            self.cleanup.add(
                f"delete branch {sb.repo_id}:{branch}",
                lambda: self.api.call(
                    "DELETE", f"projects/{enc}/repository/branches/{branch}", role="author"
                ),
            )
            actions = [{"action": "create", "file_path": p, "content": c} for p, c in files.items()]
            commit = self.api.call(
                "POST",
                f"projects/{enc}/repository/commits",
                {"branch": branch, "commit_message": "review-watch live test", "actions": actions},
                role="author",
            )
            head = str(commit["id"])
            body: dict[str, Any] = {
                "source_branch": branch,
                "target_branch": default,
                "title": title,
                "description": "Created by the review-watch live suite; safe to close.",
            }
            if request_review:
                body["reviewer_ids"] = [self._reviewer()]
            pr = self.api.call("POST", f"projects/{enc}/merge_requests", body, role="author")
            number = int(pr["iid"])
            self.cleanup.add(
                f"close MR {sb.repo_id}#{number}",
                lambda: self.api.call(
                    "PUT",
                    f"projects/{enc}/merge_requests/{number}",
                    {"state_event": "close"},
                    role="author",
                ),
            )
        return SandboxPr(
            number, branch, head, f"{sb.repo_id}#{number}", default, tuple(files), base_sha
        )

    def push(self, pr: SandboxPr, path: str, content: str) -> str:
        """Add a file on the PR's branch; returns the new head sha."""
        sb = self.sandbox
        if sb.backend == "github":
            done = self.api.call(
                "PUT", f"repos/{sb.repo}/contents/{path}",
                {"message": "review-watch live test push", "branch": pr.branch,
                 "content": base64.b64encode(content.encode()).decode()},
                role="author",
            )  # fmt: skip
            return str(done["commit"]["sha"])
        enc = quote(sb.repo, safe="")
        commit = self.api.call(
            "POST", f"projects/{enc}/repository/commits",
            {"branch": pr.branch, "commit_message": "review-watch live test push",
             "actions": [{"action": "create", "file_path": path, "content": content}]},
            role="author",
        )  # fmt: skip
        return str(commit["id"])

    def rerequest(self, pr: SandboxPr) -> None:
        """Ask the reviewer again: remove the request and add it, or re-send the same set."""
        sb = self.sandbox
        if sb.backend == "github":
            base = f"repos/{sb.repo}/pulls/{pr.number}/requested_reviewers"
            self.api.call("DELETE", base, {"reviewers": [sb.login]}, role="author")
            self.api.call("POST", base, {"reviewers": [sb.login]}, role="author")
        else:
            enc = quote(sb.repo, safe="")
            self.api.call(
                "PUT",
                f"projects/{enc}/merge_requests/{pr.number}",
                {"reviewer_ids": [self._reviewer()]},
                role="author",
            )

    def close(self, pr: SandboxPr) -> None:
        sb = self.sandbox
        if sb.backend == "github":
            self.api.call(
                "PATCH", f"repos/{sb.repo}/pulls/{pr.number}", {"state": "closed"}, role="author"
            )
        else:
            enc = quote(sb.repo, safe="")
            self.api.call(
                "PUT",
                f"projects/{enc}/merge_requests/{pr.number}",
                {"state_event": "close"},
                role="author",
            )
