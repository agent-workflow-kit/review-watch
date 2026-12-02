"""Fake forgectl: the read commands review-watch uses, faithful to forgectl's contract.

Pinned to forgectl v0.57.0 (see ``tests/schemas/forgectl/README.md``). Run by the shim that
``tests/faketools.py`` generates: ``python -I fake_forgectl.py <state_dir> <argv...>``. Stdlib
only; never reads the network, a real forge or anything outside ``<state_dir>``.

Modeled: ``--version``, ``prs``, ``show``, ``snapshot``, ``files``, ``diff``, ``compare``,
``whoami``, the global
flags, the PR grammar, the error envelope, exit codes and signal behavior. Any other command
exits 99 with a line on stderr (a test bug, never a forgectl exit code); the other commands
accept their real flags (so a call with ``--yes``, ``--expected-head`` and so on is still 99, not
a usage error). ``--help`` and ``-h`` are unmodeled too: real forgectl prints help and exits 0, the
fake exits 99. A harness error (a bad scenario, a bug in the fake) prints
``fake forgectl: harness error: ...`` and exits 99, never a forgectl exit code. The scenario
format is documented in ``tests/fakes_forgectl.py``.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta
from typing import Any, NoReturn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakecommon  # noqa: E402

PROG = "forgectl"
DEFAULT_VERSION = "0.57.0"
DEFAULT_NOW = "2026-10-02T12:00:00Z"

# interface.md "Exit codes": code -> exit; copied from forgectl/src/forgectl/errors.py v0.57.0
# and checked against the pinned defs.json `exit_code.x-codes` by the fidelity test.
EXIT_BY_CODE: dict[str, int] = {
    "internal": 1, "usage": 2, "config_invalid": 2, "invalid_pr": 2, "body_too_large": 2,
    "method_required": 2, "not_found": 10, "vetoed": 11, "auth_required": 12,
    "permission_denied": 12, "rate_limited": 12, "upstream_error": 12, "network_error": 12,
    "tool_missing": 12, "host_rejected": 12, "outcome_unknown": 12, "outcome_partial": 12,
    "merge_unverified": 12, "invalid_position": 12, "quick_action_ran": 12,
    "approved_stale_head": 12, "wrong_host_response": 12, "audit_unavailable": 12,
    "audit_failed": 12, "partial_results": 12, "unsupported_host_version": 12,
    "confirmation_required": 13, "escalated": 13, "refused": 20,
}  # fmt: skip
NOT_MODELED = 99

READ_COMMANDS = (
    "prs", "show", "snapshot", "snapshots", "poll", "diff", "compare", "files", "comments",
    "reviews", "ci", "access", "whoami",
)  # fmt: skip
OTHER_COMMANDS = (
    "merge", "review", "comment", "reply", "resolve", "unresolve", "approve", "browse", "export",
)  # fmt: skip
MODELED = ("prs", "show", "snapshot", "files", "whoami", "diff", "compare")
MAX_DURATION_SECONDS = 100 * 365 * 86400.0  # surface.py: now - duration can never overflow

GLOBAL_FLAGS = ("--json", "--verbose", "--quiet")
GLOBAL_VALUES = ("--config", "--timeout")
# Per command, from forgectl v0.57.0 surface.py. The unmodeled commands accept their real flags
# so that they exit 99 (not modeled) rather than 2 (usage). The write flags are not global: before
# the command they are a usage error, as in forgectl.
_WRITE_FLAGS = ("--yes", "--dry-run", "--override-escalation")
_WRITE_VALUES = ("--actor", "--decision-id")
REPEATABLE_VALUES = ("--decision-id",)
COMMAND_FLAGS: dict[str, tuple[str, ...]] = {
    "prs": ("--draft", "--no-draft", "--default-query"),
    "snapshot": ("--no-bodies",),
    "snapshots": ("--bulk-only", "--lookup"),
    "compare": ("--no-diff",),
    "merge": ("--auto", "--override-blocks", *_WRITE_FLAGS),
    "review": ("--allow-self", *_WRITE_FLAGS),
    "comment": _WRITE_FLAGS,
    "reply": _WRITE_FLAGS,
    "resolve": _WRITE_FLAGS,
    "unresolve": _WRITE_FLAGS,
    "approve": ("--allow-self", *_WRITE_FLAGS),
}
COMMAND_VALUES: dict[str, tuple[str, ...]] = {
    "prs": ("--repo", "--host", "--author", "--review-requested-from", "--state",
            "--updated-since", "--limit", "--query"),
    "whoami": ("--host",),
    "compare": ("--from", "--to"),
    "merge": ("--expected-head", "--expected-base", "--method", *_WRITE_VALUES),
    "review": ("--file", "--expected-head", "--expected-base", "--dedupe-key", *_WRITE_VALUES),
    "comment": ("--body-file", "--dedupe-key", *_WRITE_VALUES),
    "reply": ("--to", "--body-file", "--dedupe-key", *_WRITE_VALUES),
    "resolve": ("--thread", *_WRITE_VALUES),
    "unresolve": ("--thread", *_WRITE_VALUES),
    "approve": ("--expected-head", "--expected-base", "--body-file", "--dedupe-key",
                *_WRITE_VALUES),
    "browse": ("--focus", "--interval", "--result-file"),
    "export": ("--since",),
}  # fmt: skip
PR_COMMANDS = ("show", "snapshot", "files", "diff", "compare")
_SHA40_RE = re.compile(r"[0-9a-f]{40}", re.ASCII)

SNAPSHOT_ONLY = (
    "review_requests", "teams_visible", "reviews", "latest_by_reviewer", "threads", "ci",
    "activity", "rate_limit", "complete", "incomplete", "fetched_at",
)  # fmt: skip
LIST_ITEM_KEYS = (
    "pr", "pr_id", "repo", "number", "url", "title", "author", "state", "draft", "labels",
    "head", "base", "created_at", "updated_at", "repo_id",
)  # fmt: skip

_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
_SEG = r"(?!\.\.?(?:/|#|$))(?!-)[A-Za-z0-9._-]+"
_PR_RE = re.compile(rf"({_HOST})/({_SEG}(?:/{_SEG})*)#([1-9][0-9]{{0,9}})", re.ASCII | re.I)
_GH_URL_RE = re.compile(
    rf"https://({_HOST})/({_SEG}/{_SEG})/pull/([1-9][0-9]{{0,9}})"
    r"(?:/files|/commits|/commits/[0-9a-fA-F]{4,64}|/checks|\.diff|\.patch)?/?"
    r"(?:\?[A-Za-z0-9._~=&-]*)?(?:#[A-Za-z0-9._~=&-]*)?",
    re.ASCII | re.I,
)
_GL_URL_RE = re.compile(
    rf"https://({_HOST})/({_SEG}(?:/{_SEG})*?)(?:/-)?/merge_requests/([1-9][0-9]{{0,9}})"
    r"(?:/diffs|/commits|/pipelines)?/?(?:\?[A-Za-z0-9._~=&-]*)?(?:#[A-Za-z0-9._~=&-]*)?",
    re.ASCII | re.I,
)
_LOGIN_GH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}(?:\[bot\])?", re.ASCII)
_LOGIN_GL = re.compile(
    r"(?:[A-Za-z0-9_]|[A-Za-z0-9_.][A-Za-z0-9_.-]{0,253}[A-Za-z0-9_-])", re.ASCII
)
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})",
    re.ASCII,
)
_DURATION = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h|d)?", re.ASCII)
_UNIT = {None: 1.0, "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


class Fail(Exception):
    """A forgectl error: becomes the envelope on stdout (``--json``), a line on stderr, an exit."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
        retry_after: float | None = None,
        extra: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code not in EXIT_BY_CODE:
            raise ValueError(f"fake forgectl: unknown error code {code!r}")
        self.code, self.message, self.reason = code, message, reason
        self.details, self.retry_after = details, retry_after
        self.extra = extra or {}
        self.output = output

    @property
    def exit_code(self) -> int:
        return EXIT_BY_CODE[self.code]

    def envelope(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.reason is not None:
            body["reason"] = self.reason
        if self.details:
            body["details"] = self.details
        if self.retry_after is not None:
            body["retry_after"] = self.retry_after
        body.update(self.extra)
        return {"error": body}

    def text(self) -> str:
        label = self.code if self.reason is None else f"{self.code} ({self.reason})"
        return f"forgectl: error: {label}: {' '.join(self.message.split())}"


def usage(message: str) -> Fail:
    return Fail("usage", message)


def refused(reason: str, message: str, details: dict[str, Any] | None = None) -> Fail:
    return Fail("refused", message, reason=reason, details=details)


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=True)


# --- parsing ----------------------------------------------------------------------------


class Args:
    def __init__(self) -> None:
        self.command: str | None = None
        self.json = False
        self.flags: set[str] = set()
        self.values: dict[str, str] = {}
        self.positional: list[str] = []
        self.version = False
        self.help = False


def parse(argv: list[str]) -> Args:
    """argparse's surface for the modeled commands: exact option names, no abbreviations, a flag
    given twice is an error (before or after the command), values as ``--opt v`` or ``--opt=v``."""
    args = Args()
    seen: set[str] = set()
    i = 0
    while i < len(argv):
        tok = argv[i]
        i += 1
        if tok == "--":
            args.positional.extend(argv[i:])
            break
        if tok in ("--help", "-h"):
            args.help = True  # forgectl prints help and exits 0; the fake never models that
            return args
        if tok.startswith("--"):
            name, eq, inline = tok.partition("=")
            flags = GLOBAL_FLAGS + COMMAND_FLAGS.get(args.command or "", ())
            values = GLOBAL_VALUES + COMMAND_VALUES.get(args.command or "", ())
            if name == "--version" and args.command is None and not eq:
                args.version = True
                return args
            if name in flags:
                if eq:
                    raise usage(f"argument {name}: ignored explicit argument {inline!r}")
                if name in seen or (
                    {name, *seen} >= {"--draft", "--no-draft"}  # mutually exclusive
                ):
                    raise usage(f"argument {name}: not allowed twice")
                seen.add(name)
                args.flags.add(name)
            elif name in values:
                if name in seen and name not in REPEATABLE_VALUES:
                    raise usage(f"argument {name}: not allowed twice")
                seen.add(name)
                if eq:
                    value = inline
                elif i < len(argv) and not argv[i].startswith("--"):
                    value = argv[i]
                    i += 1
                else:
                    raise usage(f"argument {name}: expected one argument")
                args.values[name] = value
            else:
                raise usage(f"unrecognized arguments: {tok}")
        elif tok.startswith("-") and len(tok) > 1:
            raise usage(f"unrecognized arguments: {tok}")
        elif args.command is None:
            if tok not in READ_COMMANDS + OTHER_COMMANDS:
                raise usage(f"invalid choice: {tok!r}")
            args.command = tok
        else:
            args.positional.append(tok)
    if args.command is None:
        raise usage("the following arguments are required: <command>")
    if "--timeout" in args.values:
        duration(args.values["--timeout"])
    args.json = "--json" in args.flags
    if "--verbose" in args.flags and "--quiet" in args.flags:
        raise usage("--verbose and --quiet cannot be combined")
    return args


def duration(value: str) -> float:
    """A positive number of seconds, at most 100 years (surface.py ``duration``)."""
    m = _DURATION.fullmatch(value)
    seconds = float(m.group(1)) * _UNIT[m.group(2)] if m else math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        raise usage(
            f"not a positive duration (seconds, or a number with ms, s, m, h or d): {value!r}"
        )
    if seconds > MAX_DURATION_SECONDS:
        raise usage(f"longer than 100 years: {value!r}")
    return seconds


def instant(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.upper())


def time_or_duration(value: str) -> datetime | float:
    """RFC 3339 with an offset (a real time), or a duration (surface.py ``time_or_duration``)."""
    if _RFC3339.fullmatch(value):
        try:
            return instant(value)
        except ValueError:
            raise usage(f"not a real RFC 3339 time: {value!r}") from None
    return duration(value)


def parse_host(value: str) -> str:
    if not re.fullmatch(_HOST, value, re.ASCII):
        raise usage(f"not a host: {value!r}")
    return value


def parse_login(value: str) -> str:
    if value != "me" and value.lower() == "me":
        raise usage("`me` is reserved; write it as `me`")
    if value != "me" and not (_LOGIN_GH.fullmatch(value) or _LOGIN_GL.fullmatch(value)):
        raise usage(f"not a login: {value!r}")
    return value


def bind_login(value: str, backend: str) -> str:
    """The login under one backend's grammar (identifiers.py ``bind_login``); ``me`` passes."""
    pattern = _LOGIN_GH if backend == "github" else _LOGIN_GL
    if value != "me" and not pattern.fullmatch(value):
        raise usage(f"not a valid {backend} login: {value!r}")
    return value


class PrRef:
    def __init__(self, host: str, path: str, number: int, *, url_backend: str | None) -> None:
        self.host, self.path, self.number, self.url_backend = host, path, number, url_backend

    def text(self, path: str | None = None) -> str:
        return f"{self.host}/{path or self.path}#{self.number}"


def normalize_host(host: str) -> str:
    host = host.lower()
    host = host.removesuffix(":443")
    return host.removeprefix("www.") if host in ("www.github.com", "www.gitlab.com") else host


def parse_pr(text: str) -> PrRef:
    if m := _PR_RE.fullmatch(text):
        return PrRef(normalize_host(m.group(1)), m.group(2), int(m.group(3)), url_backend=None)
    for pattern, backend in ((_GH_URL_RE, "github"), (_GL_URL_RE, "gitlab")):
        if m := pattern.fullmatch(text):
            return PrRef(
                normalize_host(m.group(1)), m.group(2), int(m.group(3)), url_backend=backend
            )
    raise Fail("invalid_pr", "not a pull request reference")


# --- the world --------------------------------------------------------------------------


class World:
    def __init__(self, scenario: dict[str, Any]) -> None:
        self.s = scenario
        self.hosts: dict[str, dict[str, Any]] = scenario.get("hosts", {})
        self.prs: list[dict[str, Any]] = scenario.get("prs", [])
        self.now = instant(scenario.get("now", DEFAULT_NOW))

    def check_host(self, host: str) -> dict[str, Any]:
        if host not in self.hosts:
            raise refused("unknown_host", "the host is not built in or declared in the config")
        return self.hosts[host]

    def find(self, ref: PrRef) -> dict[str, Any]:
        entry = self.check_host(ref.host)
        if ref.url_backend is not None and ref.url_backend != entry["backend"]:
            raise Fail("invalid_pr", "the URL is not a pull request URL of this host's backend")
        if entry["backend"] == "github" and ref.path.count("/") != 1:
            raise Fail("invalid_pr", "a GitHub repository is owner/name")
        want = (ref.host, ref.path.lower(), ref.number)
        for doc in self.prs:
            host, _, rest = doc["pr"].partition("/")
            path = rest.rpartition("#")[0]
            if (host, path.lower(), doc["number"]) == want:
                return doc
        raise Fail("not_found", "no such pull request, or no access to it")


def show_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in doc.items() if k not in SNAPSHOT_ONLY}
    out["head"] = {
        k: v for k, v in doc["head"].items() if k not in ("pushed_at", "pushed_at_source")
    }
    return out


def snapshot_doc(doc: dict[str, Any], no_bodies: bool) -> dict[str, Any]:
    out = json.loads(json.dumps(doc))
    if no_bodies:
        for review in out["reviews"]:
            review.pop("body", None)
        for thread in out["threads"]:
            for comment in thread["comments"]:
                comment.pop("body", None)
    return out


def list_item(doc: dict[str, Any]) -> dict[str, Any]:
    item = {k: doc[k] for k in LIST_ITEM_KEYS}
    item["head"] = {k: doc["head"][k] for k in ("sha", "ref", "repo", "is_fork")}
    item["base"] = {"ref": doc["base"]["ref"]}
    return item


def host_of(doc: dict[str, Any]) -> str:
    return doc["pr"].partition("/")[0]


def is_requested_of(doc: dict[str, Any], entry: dict[str, Any], who: str) -> bool:
    """Review requested directly of ``who`` (``me`` is the host's me). GitHub lists only
    outstanding requests; GitLab also lists finished ones (interface: `prs`, People)."""
    me = entry.get("me") or entry.get("login")
    target = me if who == "me" else who
    for rr in doc.get("review_requests", ()):
        rv = rr["reviewer"]
        if rv.get("kind") != "user" or (rv["login"] or "").lower() != (target or "").lower():
            continue
        if entry["backend"] == "github" and rr["state"] != "outstanding":
            continue
        return True
    return False


# --- commands ---------------------------------------------------------------------------


def cmd_prs(world: World, args: Args) -> dict[str, Any]:
    v = args.values
    if "--query" in v or "--default-query" in args.flags:
        raise SystemExit(not_modeled("prs --query"))
    repo = None
    if "--repo" in v:
        m = re.fullmatch(rf"({_HOST})/({_SEG}(?:/{_SEG})*)", v["--repo"], re.ASCII | re.I)
        if not m:
            raise usage(f"not a repository id: {v['--repo']!r}")
        repo = (normalize_host(m.group(1)), m.group(2))
    if repo is not None and "--host" in v:
        raise usage("--repo and --host cannot be combined")
    if repo is None and "--author" not in v and "--review-requested-from" not in v:
        raise usage("without --repo, prs needs --author or --review-requested-from")
    host_flag = parse_host(v["--host"]) if "--host" in v else None
    author = parse_login(v["--author"]) if "--author" in v else None
    requested = (
        parse_login(v["--review-requested-from"]) if "--review-requested-from" in v else None
    )
    state = v.get("--state", "open")
    if state not in ("open", "closed", "merged", "all"):
        raise usage(f"invalid --state: {state!r}")
    draft = True if "--draft" in args.flags else False if "--no-draft" in args.flags else None
    limit = 100
    if "--limit" in v:
        if not re.fullmatch(r"[0-9]{1,4}", v["--limit"]) or not 1 <= int(v["--limit"]) <= 1000:
            raise usage("--limit must be a whole number from 1 to 1000")
        limit = int(v["--limit"])
    since = None
    if "--updated-since" in v:
        parsed = time_or_duration(v["--updated-since"])
        since = parsed if isinstance(parsed, datetime) else world.now - timedelta(seconds=parsed)
    if "--timeout" in v:
        duration(v["--timeout"])

    if repo is not None:
        hosts = [repo[0]]
    elif host_flag is not None:
        hosts = [host_flag]
    else:
        hosts = sorted(h for h, e in world.hosts.items() if e.get("in_scope", True))
    for host in hosts:
        world.check_host(host)
    # every host in scope binds the logins under its backend's grammar (fanout.py
    # _check_logins); one mismatch is a usage error before any host is asked
    for host in hosts:
        for login in (author, requested):
            if login is not None:
                bind_login(login, world.hosts[host]["backend"])

    queried = list(hosts)
    failures: list[tuple[str, dict[str, Any]]] = []
    items: list[dict[str, Any]] = []
    complete = True
    for host in queried:
        entry = world.hosts[host]
        if entry.get("error"):
            failures.append((host, entry["error"]))
            continue
        complete = complete and entry.get("complete", True)
        for doc in world.prs:
            if host_of(doc) != host:
                continue
            if repo is not None and doc["repo"].lower() != f"{repo[0]}/{repo[1]}".lower():
                continue
            if state != "all" and doc["state"] != state:
                continue
            if draft is not None and doc["draft"] != draft:
                continue
            if since is not None and instant(doc["updated_at"]) < since:
                continue
            if author is not None:
                me = entry.get("me") or entry.get("login")
                want = me if author == "me" else author
                if (doc["author"]["login"] or "").lower() != (want or "").lower():
                    continue
            if requested is not None and not is_requested_of(doc, entry, requested):
                continue
            items.append(doc)
    if failures and len(queried) == 1:  # one target: the ordinary exit and envelope
        raise fail_from(failures[0][1])
    by_pr = sorted(items, key=lambda d: d["pr"])
    merged = sorted(by_pr, key=lambda d: instant(d["updated_at"]), reverse=True)
    cut = len(merged) > limit
    output = {
        "items": [list_item(d) for d in merged[:limit]],
        "complete": not failures and complete and not cut,
        "errors": [
            {"host": h, "code": e["code"], "message": e.get("message", e["code"])}
            for h, e in failures
        ],
        "hosts_queried": queried,
        "rate_limit": lowest_rate_limit(world, queried),
    }
    if failures:
        shown = ", ".join(f"{h} ({e['code']})" for h, e in failures)
        raise Fail(
            "partial_results",
            f"{len(failures)} of {len(queried)} hosts failed: {shown}",
            output=output,
        )
    return output


def lowest_rate_limit(world: World, queried: list[str]) -> dict[str, Any]:
    known = [
        (world.hosts[h]["rate_limit"]["remaining"], h)
        for h in queried
        if (world.hosts[h].get("rate_limit") or {}).get("remaining") is not None
    ]
    if not known:
        return {"host": queried[0] if len(queried) == 1 else None, "remaining": None,
                "reset_at": None}  # fmt: skip
    _, host = min(known)
    rl = world.hosts[host]["rate_limit"]
    return {"host": host, "remaining": rl["remaining"], "reset_at": rl.get("reset_at")}


def cmd_whoami(world: World, args: Args) -> dict[str, Any]:
    if "--host" in args.values:
        hosts = [parse_host(args.values["--host"])]
        world.check_host(hosts[0])
    else:
        hosts = sorted(world.hosts)
    entries: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for host in hosts:
        e = world.hosts[host]
        bad = e.get("error")
        entry = {
            "host": host,
            "backend": e["backend"],
            "login": None if bad else e.get("login"),
            "id": None if bad else e.get("id"),
            "me": None if bad else e.get("me", e.get("login")),
            "me_matches_login": None if bad else e.get("me_matches_login", True),
            "token_source": e.get("token_source", "none"),
            "scopes": e.get("scopes"),
        }
        entries.append(entry)
        if entry["me_matches_login"] is False:
            fakecommon.write_text(
                sys.stderr,
                f"forgectl: warning: {host}: me is {entry['me']} but the authenticated login is "
                f"{entry['login']}; prs uses me, posts and rules act as the authenticated "
                "account\n",
            )
        if bad:
            errors.append({"host": host, "code": bad["code"], "message": bad.get("message", "")})
    output = {"hosts": entries, "errors": errors}
    if errors:
        shown = ", ".join(f"{x['host']} ({x['code']})" for x in errors)
        raise Fail(
            "partial_results", f"{len(errors)} of {len(hosts)} hosts failed: {shown}", output=output
        )
    return output


def cmd_diff(world: World, doc: dict[str, Any]) -> dict[str, Any]:
    """``diff <pr>``: the scenario's ``diffs[pr]`` (a text, or ``{diff, head_sha, base_sha,
    merge_base_sha}``), else an empty diff at the PR's head. A refusal (``too_large``) is a
    fault."""
    entry = world.s.get("diffs", {}).get(doc["pr"], "")
    if isinstance(entry, str):
        entry = {"diff": entry}
    return {
        "pr": doc["pr"],
        "head_sha": entry.get("head_sha", doc["head"]["sha"]),
        "base_sha": entry.get("base_sha"),
        "merge_base_sha": entry.get("merge_base_sha"),
        "diff": entry["diff"],
    }


def cmd_compare(world: World, args: Args, doc: dict[str, Any]) -> dict[str, Any]:
    """``compare [--no-diff] <pr> --from <sha> --to <sha>``: the status the scenario's
    ``compares`` gives for the pair (``{from, to, status, diff?}``), else ``identical`` for equal
    shas and ``unavailable`` for any other pair. ``diff`` is present unless ``--no-diff``: the
    given text on ``ahead``, empty on ``identical``, null on the others."""
    for flag in ("--from", "--to"):
        if flag not in args.values:
            raise usage(f"the following arguments are required: {flag}")
        if not _SHA40_RE.fullmatch(args.values[flag].lower()):
            raise usage(f"{flag} takes a full 40-hex commit sha")
    frm, to = args.values["--from"].lower(), args.values["--to"].lower()
    status, text = ("identical", "") if frm == to else ("unavailable", None)
    for entry in world.s.get("compares", []):
        if entry["from"] == frm and entry["to"] == to:
            status, text = entry["status"], entry.get("diff", "")
    out: dict[str, Any] = {"pr": doc["pr"], "from_sha": frm, "to_sha": to, "status": status}
    if "--no-diff" not in args.flags:
        out["diff"] = (text or "") if status in ("ahead", "identical") else None
        if status == "identical":
            out["diff"] = ""
    return out


def pr_arg(args: Args) -> PrRef:
    if not args.positional:
        raise usage("the following arguments are required: pr")
    ref = parse_pr(args.positional[0])  # an invalid PR is reported before surplus arguments
    check_no_extra(args.positional[1:])
    return ref


def check_no_extra(extra: list[str]) -> None:
    if extra:
        raise usage(f"unrecognized arguments: {' '.join(extra)}")


def fail_from(spec: dict[str, Any]) -> Fail:
    known = {"code", "message", "reason", "details", "retry_after"}
    extra = {k: v for k, v in spec.items() if k not in known}
    code = spec["code"]
    if code == "refused" and "reason" not in spec:
        raise ValueError("fake forgectl: a refused error needs a reason")
    return Fail(
        code,
        spec.get("message", code),
        reason=spec.get("reason"),
        details=spec.get("details"),
        retry_after=spec.get("retry_after"),
        extra=extra,
    )


# --- driver -----------------------------------------------------------------------------


def not_modeled(what: str) -> int:
    fakecommon.write_text(sys.stderr, f"fake forgectl: not modeled: {what}\n")
    return NOT_MODELED


def emit(data: dict[str, Any], json_mode: bool) -> None:
    if json_mode:
        fakecommon.write_text(sys.stdout, dumps(data) + "\n")
        return
    lines = [f"{k}: {v if isinstance(v, str) else dumps(v)}" for k, v in data.items()]
    fakecommon.write_text(sys.stdout, "\n".join(lines) + "\n")


def report(err: Fail, json_mode: bool) -> int:
    if err.code == "partial_results" and err.output is not None:
        emit(err.output, json_mode)
    elif json_mode:
        fakecommon.write_text(sys.stdout, dumps(err.envelope()) + "\n")
    fakecommon.write_text(sys.stderr, err.text() + "\n")
    return err.exit_code


def wants_json(argv: list[str]) -> bool:
    head = argv[: argv.index("--")] if "--" in argv else argv
    return any(a == "--json" or a.startswith("--json=") for a in head)


def validate_scenario(scenario: dict[str, Any]) -> None:
    """Reject a scenario the fake cannot honor, as a harness error (never a forgectl exit)."""

    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    def whole(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    hosts = scenario.get("hosts", {})
    if not isinstance(hosts, dict):
        raise ValueError("scenario hosts must be an object")
    for name, entry in hosts.items():
        if not isinstance(entry, dict) or entry.get("backend") not in ("github", "gitlab"):
            raise ValueError(f"scenario host {name!r} needs backend github or gitlab")
    faults = scenario.get("faults", [])
    if not isinstance(faults, list):
        raise ValueError("scenario faults must be a list")
    for n, fault in enumerate(faults):
        if not isinstance(fault, dict) or not isinstance(fault.get("when", {}), dict):
            raise ValueError(f"scenario fault {n} must be an object with an object `when`")
        when = fault.get("when", {})
        if unknown := set(when) - {"command", "host", "pr", "nth"}:
            raise ValueError(f"scenario fault {n}: unknown `when` keys {sorted(unknown)}")
        nth = when.get("nth")
        if nth is not None and not (
            whole(nth) or (isinstance(nth, list) and nth and all(whole(x) for x in nth))
        ):
            raise ValueError(f"scenario fault {n}: nth must be an integer or a list of integers")
        if "sleep" in fault and not number(fault["sleep"]):
            raise ValueError(f"scenario fault {n}: sleep must be a number of seconds")
        if "raw" in fault and not isinstance(fault["raw"], dict):
            raise ValueError(f"scenario fault {n}: raw must be an object")
        if "error" in fault:
            spec = fault["error"]
            if not isinstance(spec, dict) or spec.get("code") not in EXIT_BY_CODE:
                raise ValueError(f"scenario fault {n}: error needs a known code")
            if spec["code"] == "refused" and not spec.get("reason"):
                raise ValueError(f"scenario fault {n}: a refused error needs a reason")
    for key in ("max_hang_seconds",):
        if key in scenario and not number(scenario[key]):
            raise ValueError(f"scenario {key} must be a number")


def apply_fault(run: fakecommon.FakeRun, fault: dict[str, Any]) -> int | None:
    """Do what a matching fault says: sleep, then hang, answer raw (its exit code) or raise."""
    if "sleep" in fault:
        time.sleep(min(float(fault["sleep"]), 60.0))
    if fault.get("hang"):
        run.hang()
    if "raw" in fault:
        return fakecommon.run_raw(fault["raw"])
    if "error" in fault:
        raise fail_from(fault["error"])
    return None


def run_main(argv: list[str]) -> int:
    state_dir, rest = argv[0], argv[1:]
    run = fakecommon.FakeRun(PROG, state_dir, rest)
    scenario = run.scenario
    validate_scenario(scenario)
    json_mode = wants_json(rest)
    args: Args | None = None
    pr_text = host_text = None
    ref: PrRef | None = None
    try:
        args = parse(rest)
        json_mode = args.json
        if args.version:
            run.record(command="--version")
            fault = run.matching_fault(command="--version")
            if fault is not None and (code := apply_fault(run, fault)) is not None:
                return code
            fakecommon.write_text(
                sys.stdout, f"{PROG} {scenario.get('version', DEFAULT_VERSION)}\n"
            )
            return 0
        if args.help:
            run.record(command=args.command)
            return not_modeled("--help (real forgectl prints help and exits 0)")
        if args.command in PR_COMMANDS:  # the PR grammar comes before the config is read
            ref = pr_arg(args)
            host_text, pr_text = ref.host, ref.text()
        else:
            if args.command in ("prs", "whoami"):
                check_no_extra(args.positional)
            host_text = args.values.get("--host")
        if "--config" in args.values and not os.path.exists(args.values["--config"]):
            raise Fail(
                "config_invalid",
                "the config file does not exist",
                details={"key": os.path.abspath(args.values["--config"])},
            )
        world = World(scenario)
        run.record(command=args.command, pr=pr_text, host=host_text)
        if args.command not in MODELED:
            return not_modeled(f"command {args.command}")
        fault = run.matching_fault(command=args.command, pr=pr_text, host=host_text)
        if fault is not None and (code := apply_fault(run, fault)) is not None:
            return code
        if args.command == "prs":
            result = cmd_prs(world, args)
        elif args.command == "whoami":
            result = cmd_whoami(world, args)
        else:
            assert pr_text is not None
            assert ref is not None
            doc = world.find(ref)
            if args.command == "show":
                result = show_doc(doc)
            elif args.command == "snapshot":
                result = snapshot_doc(doc, "--no-bodies" in args.flags)
            elif args.command == "diff":
                result = cmd_diff(world, doc)
            elif args.command == "compare":
                result = cmd_compare(world, args, doc)
            else:
                default = {"pr": doc["pr"], "head_sha": doc["head"]["sha"], "files": [],
                           "files_complete": True, "changed_files": 0}  # fmt: skip
                result = scenario.get("files", {}).get(doc["pr"], default)
        emit(result, json_mode)
        return 0
    except Fail as err:
        if args is None or run.seq == 0:
            run.record(command=None if args is None else args.command, pr=pr_text, host=host_text)
        return report(err, json_mode)


def main(argv: list[str]) -> int:
    """``run_main``, with any failure of the fake itself reported as exit 99 (never as a
    forgectl error: exit 1 is ``internal``)."""
    try:
        return run_main(argv)
    except Exception as exc:  # noqa: BLE001 - everything that is not a forgectl error
        fakecommon.write_text(
            sys.stderr, f"fake forgectl: harness error: {type(exc).__name__}: {exc}\n"
        )
        return NOT_MODELED


def entry() -> NoReturn:
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    entry()
