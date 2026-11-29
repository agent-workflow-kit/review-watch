# review-watch: interface

Status: designed, 2026-11-11 (interface 0.1.0-design). This document is the single normative source for review-watch's rules. `design.md` records the decisions and the internal structure and links to the headings here instead of restating them; the README, the architecture and the schemas follow it. Machine-readable shapes are in `schemas/`.

## Concepts

review-watch finds the pull requests (GitHub) and merge requests (GitLab) that ask you to review them, runs a review on each through review-run, and holds the result as a **draft** that you edit and accept. Accepting posts the review through pr-comment. Nothing is posted without a human acceptance unless an enforced gatectl policy allows it and the built-in hard rules pass. `poll` is the only command that looks for new requests; it never waits for a review.

Only `poll`, `accept`, `rerun` (one `forgectl show`), `resume`, `reject` (the cancel) and `show` (through finalize) contact a host or a sibling tool, apart from `edit` (`pr-comment draft check`) and `logs --run` (`review-run show`). Only `poll` submits a launch; `resume` and `rerun` change state and `poll` launches. `list` reads `state.db`; `status` reads `state.db` and `gatectl stats`.

### Identifiers

- **Repo id** and **PR reference:** as in the design guide, section 4.1. `host/<full project path>` for a repo; a PR is a URL or `host/<full project path>#N` (GitLab numbers written without `!`); output always uses `#N`. The canonical `pr` and `pr_id` come from forgectl (`pr_id` is stable across repository renames). On every listing, snapshot and show, review-watch matches by `pr_id` and updates the item's stored `pr` and `repo` (logged as `item_renamed`); a read whose `pr_id` differs from the item's is refused as `lower_contract_mismatch` for that item.
- **Item:** one review request. An item is keyed by `(pr_id, reviewer, instance)`, where the reviewer is the user's own account (compared by account id, which comes from `forgectl whoami`) and `instance` is forgectl's `review_requests[].instance` (its grammar is forgectl's; this tool caps it at 128 characters). A new instance is a new item. A push does not change the instance, so a new head under one instance is the same item and never starts a review by itself. A null `instance` matches the pair's newest item, `closed` included; when that item is `closed` and the PR is open and listed, the `closed → open` transition applies (no round). Only when several items of the pair have a null instance does the newest one that is not `closed` win. A non-null instance first seen for a pair whose newest item has `instance: null` is adopted by that item (stored, no new item) when its `requested_at` is null or not later than the item's `first_seen_at`; otherwise it is a new request. The first sight of `(pr_id, reviewer)` with `instance: null` starts once; later sightings of null are the same item.
- **Re-request:** a `posted` item whose request is outstanding again after its latest round posted. On GitHub the request is listed and the snapshot's `review_requests` names you (a submitted review clears a GitHub request, so being listed again after `posted_at` means a new request) and the instance is null or unchanged (a changed instance is a new item). On GitLab the stored request state went from `reviewed` (seen in a snapshot after `posted_at`) to `outstanding`. The stored state stays `reviewed` while the item is `posted` and the re-request is detected, so every snapshot detects it again until the `posted → open` move (trigger `re_request`) stores `outstanding`; a round that was not created (cap, `--no-start`, a crash) loses nothing. A re-request adds a round with trigger `re_request` (the item goes `posted → open`), subject to `max_rounds`. A `skipped` (`already_reviewed`) item whose condition clears uses trigger `skip_cleared` on both hosts; `re_request` is only for `posted` items. After a GitLab comment-only review the state stays `outstanding`, so a re-sent request then is not detectable; the user runs `rerun`.
- **Round:** one review of an item at one head sha. A round has its own run, draft and state. Rounds are numbered per item from 1.
- **Item id:** `rw-` followed by 8 lowercase base32 characters (`a-z`, `2-7`); the `rw-` is optional in input. A unique prefix of at least 4 characters after `rw-` is accepted (shorter exits 2, ambiguous exits 21, unknown exits 10); output always shows the full id. **Round id:** `<item id>#<n>`; a prefix applies to the item part. A command that takes an item id accepts a round id where noted, and otherwise acts on the item's latest round. `--round` together with a round id exits 2.
- **Grammar notes:** `round_id` is `<item id>#<n>` with `n` from 1 to 999999999 and no leading zero (stricter than the `#[0-9]+` pattern in `defs.json`; aligning the schema is the schemas issue's job). `pr_id` is intentionally stricter than forgectl's source grammar (alphanumeric first character, no `..`, `.` and `+` allowed); a sibling id outside it is `lower_contract_mismatch`. `review_id` is a printable ASCII id (`[A-Za-z0-9._:@/=+#]` first, then the same set and `-`, at most 128 characters), intentionally looser than a sibling's id pattern so that every id the pinned pr-comment and forgectl schemas can emit passes; a null `review_id` is handled by the caller (it is never a valid id). `decision_id` and `instance` keep the sibling grammars, which allow a leading dash, so argv builders pass them only as `--flag=value`, never as a separate token or a positional, and neither is ever a path component.
- Run, job, draft and decision ids, `instance` and `pr_id` follow the siblings' grammars (review-run's `rr-` ids, jobsctl's `jb-` ids, pr-comment's draft ids, gatectl's decision ids); the schemas in `schemas/defs.json` copy them, pinned by the siblings' repository versions.
- **Labels passed to review-run:** `rw-item=<item id>` and `rw-round=<n>` only (`owner` and `pr` are reserved by review-run). The jobsctl job's own labels are listed under Launch.
- **Time:** every stored and printed timestamp is UTC as `YYYY-MM-DDTHH:MM:SS.ffffffZ`. Durations take `0` or an integer and a unit: `ms`, `s`, `m`, `h`, `d`.
- **Actor:** `^(human|auto):[A-Za-z0-9._@-]{1,64}$`. A command that takes `--actor` defaults to `human:<me.name>` on a TTY (`me.name` defaults to the OS username) and `auto:unknown` otherwise. Human-only actions are listed under Human-only actions.

### Human-only actions

Human-only commands are `accept`, `edit`, `reject`, `rerun`, `resume`, and the flag `--force`. They need a TTY or an explicit `--actor human:<name>`; otherwise they exit 13 with `code: confirmation_required` and `reason: human_required` (design guide 4.4). Commands that ask (`accept`, `reject`, `rerun`, `resume`) ask once on a TTY; without a TTY and without `--yes` they exit 13 with `reason: confirmation_required`. The human checks are advisory against a same-user process that claims `--actor human:<name>` (a hook or script can run `accept --yes`); the audit records `actor_source` and `stdin_tty` for every such action.

### Path matching

One matcher serves every path glob (`off_limits`, `tiers.sensitive_globs`, `auto_approve.paths`). It is not `fnmatch`.

- Patterns are split on `/`. `*` and `?` match within one segment and never cross `/`. A `**` segment matches zero or more whole path segments wherever it stands (except in `auto_approve.paths`, see below), so `.github/**` matches `.github/workflows/ci.yml` and also a file named `.github`, which over-matches harmlessly.
- A pattern without `/` matches the last path segment at any depth. A pattern with `/` is anchored at the repo root.
- The vetoes (`off_limits`, `tiers.sensitive_globs`) compare after ASCII case folding. `auto_approve.paths` compares exactly (no folding) and every entry must contain a `/`. In an `auto_approve.paths` entry every `**` segment matches one or more whole segments (not zero), so `docs/**` does not cover a file named `docs` and `x/**/y` does not cover `x/y`; the vetoes keep the zero-segment rule. Every changed file's `path` and, for a rename, its `previous_path` are tested.
- Repo-id globs (Scope) use the same segment rules without the any-depth rule, and compare after ASCII case folding.
- Validation at load (exit 2 `config_invalid` with the key): no empty segment, no leading `/`, no `.` or `..` segment, `**` only as a whole segment, at most three `*` in a segment and three `**` in a pattern, at most 256 characters, and only the characters `A-Z a-z 0-9 . _ * ? / : @ + -`. So `[`, `]`, `{`, `}` and `\` are refused: there is no bracket class or alternation, and a pattern never means something different under `fnmatch`.
- Matching uses `files[].path` and `previous_path` as forgectl returns them. A path fails the raw-path check, and then fails closed (`input_missing` in the tier, `facts_unbound` in the hard rules), when it is not a string, is empty, starts with `"`, contains a backslash, a control character (including NUL, newline and DEL) or a lone surrogate, starts or ends with `/`, has an empty segment, has a `.` or `..` segment, or is longer than 4096 characters. The limit counts characters, not bytes. forgectl checks length before sanitizing, so a path with controls that it prints as `<U+XXXX>` marks can exceed 4096 and fails closed. A check never quietly answers "no match".
- `*` matches a leading dot (`*` matches `.env`). The matcher is not a sanitizer: bidirectional marks pass, and there is no Unicode normalization (`?` is one code point, so a decomposed `é` is two). A rename has two paths; a `renamed` file with a null `previous_path` cannot be told from a plain change by the matcher, so the caller treats it as a failed raw-path check.
- Each kind of glob has one fixed constructor in `pathmatch`: `compile_veto` (folded, any depth), `compile_allowlist` (exact, anchored, needs a `/`) and `compile_repo_id` (folded, no any-depth rule).

| Pattern | Path | Matches |
|---|---|---|
| `.github/**` | `.github/workflows/ci.yml` | yes |
| `.github/**` | `docs/.github/x.yml` | no (anchored) |
| `.github/**` | `.github` | yes (`**` matches zero segments; over-matches harmlessly) |
| `CODEOWNERS` | `docs/CODEOWNERS` | yes (any depth) |
| `**/auth/**` | `src/Auth/login.py` | yes (veto: case folded) |
| `docs/**` | `Docs/x.md` | veto: yes; `auto_approve.paths`: no (exact) |
| `*.pem` | `certs/server.pem` | yes |
| `Dockerfile*` | `services/api/Dockerfile.prod` | yes |
| `.env.*` | `config/.env.local` | yes |
| `a/*.txt` | `a/b.txt` | yes |
| `a/*.txt` | `a/c/b.txt` | no |
| `a/**/b.txt` | `a/b.txt` | yes (`**` matches zero segments) |
| `a/**` | `a/b` | yes |
| `a/**` | `a` | veto: yes; `auto_approve.paths`: no (a `**` there needs at least one segment) |
| `a/**/b.txt` | `a/b.txt` | veto: yes; `auto_approve.paths`: no |
| `**/docs/*.md` | `docs/a.md` | veto: yes; `auto_approve.paths`: no (the leading `**` needs at least one segment) |

### Untrusted text

Everything that comes from a host (titles, bodies, branch names, paths, comments) and everything a model wrote (the draft's text, `meta.review_run.summary`, `risk_reasons`) is untrusted. review-watch stores PR ids, shas, counts, enum values and the draft itself; it stores no PR title or body. It never puts untrusted text in argv or env, and never in a hook payload. Human output prints every untrusted string through one sanitizer: control characters, bidirectional marks and other invisible characters become visible `<U+XXXX>` marks and the text is capped at 256 input characters per string. The cap counts input characters; the marks and the ellipsis are added after it, so the printed text can be up to about nine times longer. Besides the Unicode categories Cc, Cf, Cs, Co, Cn, Zl and Zp and every space other than the ASCII space, the sanitizer marks U+034F, U+115F, U+1160, U+17B4, U+17B5, U+180B to U+180F, U+2800, U+3164, U+FE00 to U+FE0D, U+FFA0, U+FFFC and U+E0100 to U+E01EF. The emoji presentation selectors U+FE0E and U+FE0F stay as they are, and other combining marks (Mn, Mc, Me) and symbols print as is. The unassigned (Cn) check follows the running interpreter's Unicode version, so a newer Python may print code points raw that an older one marks. A `<U+202E>` typed literally by an attacker looks the same as a real mark; the only effect is a false positive for the reader. Byte counts and the `surrogateescape` round trip never fail: a lone surrogate outside U+DC80 to U+DCFF encodes as `?`. The cap applies only to `list`, `status`, `logs`, `show` without `--draft` and the TUI's list and detail panes outside the accept dialog. The plan view of `accept` (the CLI and the TUI dialog) prints every string that will be posted in full: sanitized (control and bidirectional marks visible), never truncated, with each string's byte count; on a TTY the CLI pages it through `$PAGER` (split with `shlex`, run without a shell, default `less`) and the TUI dialog scrolls. The TUI and, when it uses Rich, the human output of `logs` render every untrusted string as plain text (markup off or escaped). Stored revisions, `show --draft`, `--json` output and the edit file are serialized with ASCII escapes, so bidirectional and C1 characters appear as `\uXXXX`. `--json` output carries untrusted strings verbatim, marked `x-untrusted` in the schemas. Identifiers read from siblings and hooks (`decision_id`, `run_id`, `job_id`, `review_id`, `instance`, `pr_id`) are validated against their `defs.json` grammars (`instance` and `pr_id` capped at 128 characters); a mismatch is `lower_contract_mismatch` (a hook's bad `decision_id` is dropped with a warning). Every SQL statement binds its values.

## Items, rounds and states

### Item states

- `open`: eligible; no round yet, or its latest round is not terminal, or ended `failed` or `rejected`.
- `skipped`: a direct request that fails a skip rule (Skip rules). It carries `skip_reason`; `skip_reason` is non-null exactly when `state` is `skipped`.
- `posted`: its latest round is `posted` and no round is in progress.
- `rejected`: a human rejected it (`reject <item id>`); no round starts automatically. `rerun` reopens it.
- `closed`: the PR is merged or closed. Rounds that were not terminal become `closed`.

### Item transitions

| From | To | Cause |
|---|---|---|
| `open` | `skipped` | a skip rule applies (including `hook_veto`) |
| `skipped` | `open` | the rule is cleared (Skip rules), or `rerun` |
| `open` | `posted` | the latest round is `posted` |
| `posted` | `open` | a new round: a re-request (trigger `re_request`) or `rerun` |
| `open`, `posted`, `skipped` (not a permanent skip) | `rejected` | `reject <item id>` (Human actions by state); an item skipped for `bot_author`, `bot_unknown` or `own_pr` cannot be rejected |
| `rejected` | `open` | `rerun` |
| any state | `closed` | the PR is merged or closed (also for a `failed` or `rejected` item) |
| `closed` | `open` | the PR is open again and listed (a null instance matches the closed item, Identifiers): no automatic round, `rerun` is available |

Closure is detected for every item that is not `closed`. An item with a non-terminal round is checked by the cycle's own PR read (Detection step 8). For an item the host listing did not return in this cycle and that has no non-terminal round, one `forgectl show` runs: for an `open` item with no round at most once per `poll.recheck_interval` (default `1h`), and for any other such item (all its rounds terminal: `posted`, `rejected`, `skipped`, `failed`) at most once per 24 hours, since such items only need to close for `prune`. `not_found` or `permission_denied` three times in a row sets the item flag `unreachable` (shown by `list` and `show`, never a state change); any successful read of the PR clears it. Nothing is closed on a failed read.

### Round states

`queued → running → drafted → posting → posted`, plus `escalated`, `failed`, `stale`, `rejected` and `closed`.

| State | Meaning | Terminal |
|---|---|---|
| `queued` | recorded, no run yet; `queue_reason` says why (`waiting_slot`, `daily_limit`, `held`, `submit_failed`, `retry_wait`); `not_before` holds a retry until its time | no |
| `running` | a job (or an inline `review-run run --no-wait`) started a run; `phase` mirrors review-run's when known | no |
| `escalated` | a run escalated (its agent is kept, a held job waits), or review-run's `pre-run` hook escalated before any run existed (`escalation_kind: pre_run`) | no |
| `drafted` | the run is `done`; the draft is stored and waits for a human or a gate | no |
| `stale` | the draft's head or base is no longer the PR's; `stale_reason` is `stale_head` or `retargeted` | no |
| `posting` | a post was started and its outcome is not known yet; `post_intent` is stored (Post intent and recovery) | no |
| `posted` | pr-comment posted the review (the result is stored) | yes |
| `failed` | the last attempt failed, or a failure that is not retryable; `failure` carries the reason | yes |
| `rejected` | a human rejected the round | yes |
| `closed` | the PR merged or closed before the round ended, or the round was superseded (`closed_reason`: `pr_closed`, `pr_merged`, `superseded`) | yes |

A round's `head_sha` is the PR head at creation, refreshed (with `base_ref`) from the cycle's `forgectl show` while the round is `queued`, set to `anchor.head_sha` (and `base_ref` to `anchor.base_ref`, when the draft's is a usable ref; otherwise the stored one stays) when the draft is stored and moved to the new head after a re-anchor. `revision` is null before `drafted`. `run_id` is null while the round is `queued`.

`queue_reason` is recomputed each cycle with the precedence `held`, `submit_failed`, `retry_wait` (while `not_before` is in the future), `daily_limit`, `waiting_slot`.

### Transitions

- `queued → running`: a job is added (jobsctl, and not canceled for `pass_env_undefined`), `review-run run --no-wait` returned a run (Launch), or a run found by the round's labels is adopted (Run outcomes). A round stays `queued` when the daily limit, a `pre-round` hold, a retry wait or a blocked launch applies.
- `running → drafted`: finalize read the run as `done` and stored the draft. `running → queued` (`retry_wait`) covers every retry row of Run outcomes; `running → failed` otherwise (the run is `failed` with a failure that is not retryable or the launches are used up, or no run came out of the launch: Run outcomes). `running → escalated`: the run is `escalated`, or the launch ended with a `pre-run` hook escalation and no run (`escalation_kind: pre_run`). `escalated → running`: `resume` of a session escalation. `escalated → queued`: `resume` of a `pre_run` escalation (it stores `launch_override`; `poll` launches). `escalated → failed`: the run expired or was canceled, or the launch was lost (the job ended or is gone and no run exists). An inline launch (without jobsctl) observed with no run moves a `queued` round straight to `escalated` or `failed` per Run outcomes.
- A retry never passes through `failed`: the failed run's id stays in `run_ids`, its failure is stored as `last_failure`, `retry_after_s` (null means 0) becomes `not_before`, `attempt` counts launches (Run outcomes) and `run_id` is null while `queued`. Only `poll` submits.
- `drafted → stale` when the head or base moved. `stale → drafted`: a `stale_head` round whose PR head equals its anchor again (base unchanged) returns to `drafted` on the next poll, and a `retargeted` round likewise when the base is back. `drafted → posting → posted` through `accept` or an automatic post. `stale → posting` only through `accept --reanchor` for `stale_head`; `accept --reanchor` on a `drafted` round whose live head moved marks it `stale` in the same compare-and-set and proceeds. A `retargeted` round cannot be re-anchored.
- `posting → posted`, `posting → drafted` or `posting → stale` (nothing landed, only on the intent's first attempt), `posting → rejected` (a human, the round's lease not held), `posting → closed` with `post_unconfirmed: true`: all in Post intent and recovery. Once a `posting` round is uncertain it can only end `posted`, `rejected` or `closed`.
- `drafted | stale | escalated | queued | running | posting → rejected` through `reject` (Human actions by state). Any non-terminal state `→ closed` when the PR is merged or closed. A stale round becomes `closed` (`superseded`) when `rerun` starts a newer round.
- Terminal states are immutable. Every transition is a compare-and-set on the round's stored state and `rev`, so two processes cannot both apply it. A command that fails to take a round's lease or loses a compare-and-set re-reads the round once and re-evaluates its preconditions; if it is still blocked it exits 20 `round_busy` (with `details.state`), except `show`, which prints the stored row with `finalize: busy`. Nothing waits for a lease. An item has at most one non-terminal round (`round_active` enforces it).

The cause of every transition is the `reason` of its `round_state` log record. One table lists them; the writer refuses a cause on an edge it does not belong to:

| From | To | Causes |
|---|---|---|
| `queued` | `running` | `launched` (a job was added or an inline run returned), `run_adopted` (a run found by its labels) |
| `queued` | `escalated` | `pre_run_escalated` (an inline launch observed a `pre-run` escalation) |
| `queued` | `failed` | `launch_failed` (an inline launch observed no run and a failure) |
| `running` | `drafted` | `draft_stored` |
| `running` | `queued` | `retry` |
| `running` | `failed` | `run_failed` |
| `running` | `escalated` | `run_escalated` (the run escalated), `pre_run_escalated` (the launch ended with a `pre-run` escalation and no run) |
| `escalated` | `running` | `resumed` |
| `escalated` | `queued` | `resumed_pre_run` |
| `escalated` | `failed` | `run_ended` (the run expired or was canceled, or no run exists and the job ended or is gone: a lost launch) |
| `drafted` | `stale` | `head_moved`, `base_moved` (also when both moved) |
| `stale` | `drafted` | `anchor_restored` |
| `drafted` | `posting` | `post_started` |
| `stale` | `posting` | `reanchored` |
| `posting` | `posted` | `post_landed` |
| `posting` | `drafted` | `post_refused` |
| `posting` | `stale` | `post_refused_stale` |
| `queued`, `running`, `escalated`, `drafted`, `stale`, `posting` | `rejected` | `reject` |
| `queued`, `running`, `escalated`, `drafted`, `posting` | `closed` | `pr_closed`, `pr_merged` |
| `stale` | `closed` | `pr_closed`, `pr_merged`, `superseded` |

A round's creation is logged as a `round_state` record with `from` null, `to` `queued` and `reason` the trigger: `first_sight`, `new_request`, `re_request`, `skip_cleared` or `rerun`. `schemas/log.json` deliberately keeps the open pattern for `reason` (a lowercase identifier), so a new cause is not a schema change; the tables above and in Creating a round are the list a reader can rely on.

A cause fixes the columns that name it, and a transition whose columns say otherwise is refused: `pr_closed`, `pr_merged` and `superseded` set `closed_reason` to the same name; `run_escalated` sets `escalation_kind` to `session` and `pre_run_escalated` to `pre_run`; `head_moved` sets `stale_reason` to `stale_head` and `base_moved` to `retargeted`; `retry` sets `queue_reason` to `retry_wait`. Columns bound to a state are cleared when the round leaves it: `run_id` and `job_id` are null while `queued`; `escalation_kind` is set only while `escalated`; `stale_reason`, `stale_head_sha` and `stale_since` only while `stale`; `post_intent` is cleared when a refused post returns the round to `drafted` or `stale`, and stays on a round that ends from `posting` (`posted`, `rejected`, `closed`), where a `rejected` or `closed` round also gets `post_unconfirmed: true`. A `queued` round with `queue_reason: held` never moves to `running`: only `resume` releases the hold. Stored timestamps of one item never move backwards, whatever the wall clock does.

### Skip rules

A direct request in scope (Scope) that fails a rule is stored as an item in state `skipped` with a `skip_reason`. Rules are evaluated in table order and the first that applies is the reason:

| `skip_reason` | Rule | Cleared by |
|---|---|---|
| `draft` | the PR is a draft | the PR becomes ready |
| `bot_author` | `author.is_bot` is true | never |
| `bot_unknown` | `author.is_bot` is null (counts as a bot) | never |
| `own_pr` | the author's account id equals your own (forgectl `whoami`) | never |
| `author_rule` | the global `authors` map has an entry with `start: skip` for the author's `<host>:<account id>`, or the map is not empty and the author's id or host is unknown or outside the key grammar (Per-author rules) | the entry or its `start: skip` is removed (one snapshot at the next poll, from the listing's author id), or `rerun` (no hourly recheck) |
| `author_external` | `start.external_authors` is `skip` and the author is not known to belong (below) | a membership change seen in a snapshot taken because the listing values changed, a new `tiers.trusted_authors` or `auto_approve.trusted_author_ids` entry, `start.external_authors: review`, or `rerun` (no hourly recheck, Snapshot selection) |
| `already_reviewed` | you reviewed it yourself (below) | the condition no longer holds |
| `hook_veto` | a `pre-round` hook vetoed the round (Hooks) | a new head or `rerun` |

- **Per-author rules (`authors`, D-23, #46).** A global map keyed `<host>:<account id>` (the grammar of `auto_approve.trusted_author_ids`: the configured host of the PR and the author's account id as forgectl reports it, both compared exactly; a login is never a key). An entry can only restrict and never grants trust or loosens a global or per-repo value. It is global only: a `repos.<id>.authors` key, a flag on `authors` and any `REVIEW_WATCH_AUTHORS` variable are `config_invalid`. `author_rule` is evaluated after `own_pr` and before `author_external`, in both `start.external_authors` modes, and needs no complete snapshot. It is not a permanent skip: `reject` and `rerun` work as for `author_external` (a human `rerun` creates the round; the entry still governs its automatic actions). It is not in the recheck class; the listing carries `author.id` every cycle, so when the author's entry no longer has `start: skip` `poll` takes one snapshot of the item at the next poll (no author id is stored). A re-request of a `posted` item, or a cleared skip, whose author has `start: skip` creates no round: the item keeps its state and `round_not_created` is logged with reason `author_rule` (Round creation). **Fail closed, only while `authors` is not empty:** a request whose author id or host is unknown or cannot be compared with `<host>:<account id>` (a host with a port can have no key; config refuses a non-empty `authors` while any `hosts` entry has a port, so this is a defensive path) is skipped `author_rule`; an id or host outside the key grammar (leading or trailing whitespace, fullwidth digits, a leading `_`, an uppercase host) is unknown, so the same grammar decides what a key may be, what the skip rule matches and what the hard rules bind. With a non-empty map a null author id is `author_rule` in both modes (never `undecided` `identity_unknown`, even in `review` mode). An empty or missing `authors` changes nothing. **Caller contract for clearing:** `author_rule_cleared` is a pure check that is true on every call for an item skipped only because its stored snapshot id was unknown while the listed id has no entry; the caller calls it only for an item whose stored skip reason is `author_rule` AND only when the stored skip-config fingerprint differs from the current one, then records the current fingerprint after the re-decision, so the item is flagged at most once per fingerprint.
- Team-level requests are not requests for you by name: a PR whose only request is to a team is not listed by `forgectl prs --review-requested-from me`, so it is never seen. When a snapshot shows your direct request next to a team request, only the direct one counts.
- **Author known to belong:** a round starts automatically only when the author belongs. On GitHub `author_association` is `OWNER`, `MEMBER` or `COLLABORATOR`. On GitLab (`author_association` null) the head is not a fork, since pushing a branch to the project needs developer access. On either host the author's login is in `tiers.trusted_authors` or their account id (`<host>:<account id>`) is in `auto_approve.trusted_author_ids`. Anyone else, and any author whose facts are unknown, is stored `skipped` (`author_external`); a human `rerun` starts it (subject to the round cap; the daily limit only delays it). The global safety key `start.external_authors: review` (default `skip`, never from the environment, no per-repo loosening) removes the rule. This bounds how many sessions an outside account can cause, since CODEOWNERS can request you by name on every PR that touches owned paths, including fork PRs.
- **Already reviewed, GitHub:** a listed request is always outstanding (a submitted review clears it), so the rule applies only when `requested_at` is null and a review by your account (compared by id) exists. **GitLab:** `review_requests[].state` is `reviewed`; a comment-only review leaves the request `outstanding`, and an unpublished draft reads `outstanding`.
- `already_reviewed` is decided only for an item that has no round, and any review of yours counts. For an item with a round, the snapshot's request state feeds only the re-request rule (Identifiers), and a review posted by hand while a round runs changes nothing (Consumer notes). There is no `posted` item without a round.
- A snapshot whose `incomplete` names `review_requests` creates no item and changes no item's skip decision; one that names `reviews` (GitHub) makes no `already_reviewed` decision (the item is left as it was).
- **Outcomes: `skip`, `open` or `undecided`.** Only `open` lets a round start. `undecided` changes no item and creates none, and the request is read again the next cycle. This deliberately differs from "leave the item `open`" (an earlier note): an `open` item would let a round start for a PR whose bot or author facts are unknown. `why` is one of `facts_invalid`, `snapshot_not_current`, `review_requests_incomplete`, `draft_unknown`, `identity_unknown`, `incomplete_snapshot`, `already_reviewed_unknown`, `request_not_in_snapshot` and `internal_error`.
- **When a decision is not made.** A snapshot that is not current (`Taken.current` false), an unreadable draft flag or an unknown own identity is `undecided`. `bot_author`, `bot_unknown` and `own_pr` are permanent, so they are decided only from a snapshot with `complete: true` and an empty `incomplete`; when one would apply but the snapshot is incomplete, the later non-permanent rules (`author_external`, `already_reviewed`) are still evaluated and a skip from them is returned, and only if none applies is the result `undecided` (`incomplete_snapshot`, or `identity_unknown` for an unknown own identity). Requiring completeness for a permanent skip is the decision: a partial read must never make a skip that is never read again. Starvation by repeated undecided reads is handled by the caller recording the attempt (below) and by the continued evaluation above.
- **Author id.** A null author id is `author_external` in skip mode (no route to belonging works without a known id). A listing id and a snapshot id that are unreadable, empty, or disagree (including a listing null against a snapshot value) make the id unknown: `undecided` (`identity_unknown`) in both modes. In `review` mode a null author id is also `undecided` (`identity_unknown`), since an own PR cannot be excluded; `review` mode removes the `author_external` rule and nothing else.
- **Flags read from two sources.** A flag the listing and the snapshot both show (`author.is_bot`, the head fork flag) is `true` when either is true and unknown when either is unknown, otherwise `false`. A null `is_bot` counts as a bot (`bot_unknown`) as the table says; this is intended.
- **Request entry.** The entry is mine when it is a `user` reviewer with my account id and the item's `instance` (pass the item's or candidate's instance exactly). `team` entries are skipped. An entry whose `kind` or reviewer id cannot be read, or two entries of mine for one instance, make the request unreadable (`already_reviewed_unknown`). For an item with no round: on GitHub a listed request is outstanding (`requested_at` set, so `reviews` being incomplete does not matter); a snapshot with no entry of mine for the instance, while the listing showed one (withdrawn, cleared by a review in between, or an instance mismatch), is `undecided` (`request_not_in_snapshot`).
- **Caller duties (the store, `poll`).** For an `undecided` result on an existing item, record the snapshot attempt (`last_snapshot_at`), so the item leaves the changed and recheck classes until due and does not starve `poll.max_snapshots`; for a brand-new candidate, record a failure-like marker so it sorts behind never-attempted candidates, as a snapshot failure does. The poll report and `status` count undecided results per `why`. When the trust inputs change (`start.external_authors`, `tiers.trusted_authors`, `auto_approve.trusted_author_ids`, `authors`), set `needs_snapshot` on every `author_external` and `author_rule` item whenever the stored trust fingerprint differs from the current one (an addition cannot be told from a removal, and a superset of snapshots is harmless, bounded by `poll.max_snapshots`). `needs_snapshot` is stored per item and cleared only when that item's own snapshot is stored, never globally, so an item deferred past the budget keeps it; the new fingerprint is stored only after every item is flagged, in the same transaction.
- `list` hides `skipped` items unless `--all` is given. `status` shows the count per `skip_reason`.
- A skipped item is re-evaluated from a fresh snapshot by the Snapshot selection rules. A condition cleared makes the item `open`, and the first round is created (trigger `skip_cleared`) if the round cap allows. GitLab lists finished requests too; their `state` decides. Items skipped for `bot_author`, `bot_unknown` or `own_pr` are never snapshotted again.

### Scope

- Config `hosts` (required, no default) is a list of the host names to poll; `include` and `exclude` are global lists of repo-id globs (Path matching segment rules; `exclude` wins; default `include: ["**"]`). A request outside the scope is not recorded; `status` counts how many were seen in the last poll.
- `me` keeps only `me.name` (the actor; default the OS username, design guide section 5). The review account is always forgectl's: its login and account id come from `forgectl whoami` (Detection step 3).

### Risk tiers

The tier of a round is the maximum over independent rules, computed from the forgectl snapshot, `files` and the config. An unknown fact gives tier 3.

| Tier | Rules (any one) |
|---|---|
| 3 | `off_limits`, `size_unknown`, `files_incomplete`, `author_untrusted`, `ci_not_passing`, `base_not_default`, `fork_not_allowed`, `input_missing`, `model_risk_high` (codes and triggers in Rule codes) |
| 2 | `lines_high`, `files_high`, `sensitive_path`, `model_risk_medium` |
| 1 | `lines_medium`, `files_medium` |
| 0 | otherwise |

- Lines are the larger of the PR's `additions` plus `deletions` and the sum over `files` when both are available; when the totals are null (GitLab) they are the file sum, which needs `files_complete` true and counts on every file, else unknown. The file count is the larger of `changed_files` and the listed length.
- A complete list whose length differs from `changed_files`, a duplicate `path` among the listed files, and a file `status` other than `added`, `modified`, `deleted` or `renamed` (forgectl maps copied and removed) are `input_missing`.
- Compute-time caps: more than 2000 listed files or `changed_files` above 2000, or more than 100000 characters in total over the listed `path` and `previous_path` values, match no path and give tier 3 with `size_unknown` and `files_incomplete`. Exactly 2000 files or 100000 characters is processed normally.
- The tier is monotone only for consistent facts: the PR totals equal the file sums, and `author_association` is null only on a platform that has none. Facts that contradict each other (for example removed totals that disagree with the file sum) can lower the tier; this is accepted.
- **Model output can only raise the tier:** `meta.review_run.risk` `high` makes tier 3, `medium` at least 2; `low` changes nothing. `author_association` can only make a tier stricter.
- The tier is computed at round creation, for the `pre-round` payload and display, and stored as the round's `tier` (the creation tier also stays in the `pre-round` payload and the `round_state` log record). When an automatic action is enabled for the repo it is computed again at `drafted` from facts bound to the draft's head (Fact binding); that bound tier replaces the stored one and is the only tier the gate and `max_*_tier` see. Each tier is stored with its reasons (`tier_reasons`).
- The tier decides only two things: the declared `risk_tier` input of a gate policy, and the built-in limits `max_post_tier` (default 1) and `max_approve_tier` (default 0) beyond which an automatic action is not even considered. An approval is posted with a review, so the approve limit is the lower of the two (`max_approve_tier` never exceeds what `max_post_tier` allows). An automatic action is never allowed at tier 3, whatever the configured limits (a limit of 3 acts as 2).
- `tiers.trusted_authors` entries are logins compared case-insensitively. For the tier they apply only where `author_association` is null (GitLab); on either host they also let the author start a round (`author_external`, Skip rules). With defaults every GitLab PR is tier 3 (`author_untrusted`), so GitLab is never automatic unless `tiers.trusted_authors` names the author.

### Hard rules

Applied before any automatic action, whatever a gate says. Any failing rule means the draft waits for a human, and `show` lists the failing rule codes in `auto_blocked_by`:

- `own_pr` (account ids are compared, else logins case-insensitively, as forgectl does), `bot_author` (including unknown, and `is_bot` null): never automatic.
- `ci_not_passing`: forgectl `ci.state` is not `passing` on the PR's current head at the time of the check, or `blocked_by` holds a `checks_*` or `other` code.
- `off_limits`: the PR touches a configured off-limits path (Path matching). Default list (`off_limits`): CI and build definitions (`.github/**`, `.gitlab-ci.yml`, `.gitlab/**`, `.circleci/**`, `Jenkinsfile`, `azure-pipelines.yml`, `Dockerfile*`, `docker-compose*`, `Makefile`, `GNUmakefile`), hooks and submodules (`**/.husky/**`, `.pre-commit-config.yaml`, `.gitmodules`), agent configuration and instruction files (`**/.claude/**`, `**/.cursor/**`, `**/.gemini/**`, `**/.codex/**`, `.mcp.json`, `CLAUDE*.md`, `AGENTS.md`, `GEMINI.md`, `.cursorrules`, `.windsurfrules`, `.clinerules`), editor and environment files (`**/.vscode/**`, `**/.devcontainer/**`, `**/.zed/**`, `.envrc`, `.gitattributes`), review ownership (`CODEOWNERS`), and security-sensitive code and secrets (`**/auth/**`, `**/security/**`, `**/secrets/**`, `**/crypto/**`, `*.pem`, `*.key`, `.env`, `.env.*`). The nested editor, agent and hook directories are any-depth because those tools read nested copies (workspace folders, per-package hooks); the CI definitions that only the host reads at the repository root stay anchored. A per-repo `off_limits` list adds to the global list and never removes from it. The list is the veto for both actions.
- `tier_too_high`: the tier is above `max_post_tier` (post) or above the lower of `max_post_tier` and `max_approve_tier` (approve: an approval is posted with a review), or is 3: an automatic action is never allowed at tier 3, so a configured limit of 3 acts as 2. The tier's model risk is the higher of the round's stored risk and `meta.review_run.risk`; a missing or unknown `meta.review_run.risk` is `facts_unbound`.
- `author_rule`: the global `authors` map has an entry for the PR author's exact `<host>:<account id>`, and for post and approve the entry has `auto_post: false` or the bound tier is above its `max_post_tier`, and for approve the entry has `auto_approve: false` or the tier is above its `max_approve_tier`. It is checked independently of `tier_too_high`, so both can be listed in `auto_blocked_by`. It runs at every hard-rule check (both checks of Automatic actions), so a new entry also blocks a round that is already `drafted`; a round it blocks gets no gate call. While `authors` is not empty, an author account id or host that is not bound to the draft's head, fails the token checks of Fact binding, or contains `:` is `facts_unbound` for post and approve; so is a host or id outside the `<host>:<account id>` key grammar (it could never match a key). An empty or missing `authors` changes nothing. A host with a port can have no key: config refuses a non-empty `authors` next to one, and at runtime such a host stays the defensive `facts_unbound` path.
- `meta_signal`: the round's `meta`, copied from revision 1's `meta.review_run` (review-run's stored `review.json`, checked against the run; not from the run `summary`, which lacks the session fields), shows `coverage.status: partial`, `code_run.status: skipped` (review-run uses `skipped` only when a code run was configured; `not_configured` and `failed` do not fail the rule), `head_moved: true` or null, `session.sandbox` other than `required`, `session.tools_checked: false`, a non-zero `session.tools_unexpected`, or any of these fields missing.
- `head_moved_since_draft`: the head or base is not the draft's anchor (staleness).
- `reanchored`: the draft was re-anchored (never auto-posted and never auto-approved).
- `edited`: a round with a human revision is never posted or approved automatically.
- `facts_unbound`: a fact the rules need is not bound to the draft's head (Fact binding), or a changed path fails the raw-path check (Path matching). Fails closed.
- `repo_changed`: the item's `repo` changed after the round was created (a per-repo override or a gatectl row may no longer match).
- `findings_block_approve` (approve only): `meta.review_run.verdict` is not `approve`, `severity_counts` has any `blocker` or `major`, `severity_counts.unspecified` is above 0, or `coverage.skipped` is not empty.
- `automatic_request_changes`: an automatic post requires the draft's `event` to be `comment`. `event` and `verdict` both go into the gate input.
- `approve_path_not_allowed` (approve only): an automatic approve requires every changed path (and every `previous_path`) to match the repo's `auto_approve.paths` (anchored, case-sensitive); empty means no automatic approve in that repo.
- `approve_author_not_trusted` (approve only): an automatic approve requires the PR author's `<host>:<account id>` in the global `auto_approve.trusted_author_ids`. `author_association` and logins never suffice for approve (they still feed the tier for posts).
- `gate_warning` and `gate_error` are recorded by the gate flow (Automatic actions).
- A rule that cannot be evaluated because a fact is unknown fails closed.

### Rule codes

One vocabulary serves `tier_reasons`, `auto_blocked_by` and `skip_reason`. The prose lists and the schema enums are the same sets.

| Code | Appears in | Trigger |
|---|---|---|
| `off_limits` | tier 3, `auto_blocked_by` | a changed path matches `off_limits` |
| `size_unknown` | tier 3 | `additions` or `deletions` null with the file list incomplete or without counts, or `changed_files` null, or the compute-time caps exceeded (Risk tiers) |
| `files_incomplete` | tier 3 | the file list is incomplete (`files_complete: false`) or too large to match (compute-time caps); size is unknown |
| `author_untrusted` | tier 3 | `author_association` is neither a member nor a collaborator (GitHub: not `OWNER`, `MEMBER` or `COLLABORATOR`); null (GitLab) unless `tiers.trusted_authors` names the author |
| `ci_not_passing` | tier 3, `auto_blocked_by` | `ci.state` is not `passing`, or `blocked_by` holds a `checks_*` or `other` code |
| `base_not_default` | tier 3 | `base.is_default` is false or null |
| `fork_not_allowed` | tier 3 | the head repo is a fork and `tiers.allow_forks` is false |
| `input_missing` | tier 3 | any rule input is missing (also a failed `files` read at creation, a path that fails the raw-path check, a duplicate path, an unknown `status`, a malformed count, or a complete list whose length differs from `changed_files`) |
| `model_risk_high` | tier 3 | `meta.review_run.risk` is `high` |
| `lines_high` | tier 2 | more than `tiers.lines[1]` changed lines (default 300) |
| `files_high` | tier 2 | more than `tiers.files[1]` files (default 15) |
| `sensitive_path` | tier 2 | a path matches `tiers.sensitive_globs` (default none) |
| `model_risk_medium` | tier 2 | `risk` is `medium` |
| `lines_medium` | tier 1 | more than `tiers.lines[0]` lines (default 50) |
| `files_medium` | tier 1 | more than `tiers.files[0]` files (default 3) |
| `own_pr`, `bot_author` | `auto_blocked_by`; `skip_reason` | as in Skip rules and Hard rules |
| `author_rule` | `auto_blocked_by`; `skip_reason` | as in Skip rules and Hard rules |
| `tier_too_high`, `meta_signal`, `head_moved_since_draft`, `reanchored`, `edited`, `facts_unbound`, `repo_changed`, `findings_block_approve`, `automatic_request_changes`, `approve_path_not_allowed`, `approve_author_not_trusted`, `gate_warning`, `gate_error` | `auto_blocked_by` | as in Hard rules and Automatic actions |
| `draft`, `bot_unknown`, `already_reviewed`, `hook_veto`, `author_external` | `skip_reason` | as in Skip rules |

## Detection and the poll cycle

`poll` is the only command that looks for review requests and the only one that submits reviews. A cycle:

1. Take the poll lease (Timeouts and leases). A second `poll` exits 0 with `already_running: true` (zero counts, `started_at` equal to `finished_at`).
2. Preflight: config valid, `forgectl` found at a compatible version (`tool_missing` or `tool_too_old`, exit 12), the state database usable. `review-run --version` (and `pr-comment --version` when an automatic action is enabled) is checked too; a missing or too old tool there blocks every launch for the cycle the same way (Run outcomes), and `poll` still discovers, finalizes and gates.
3. Identity: `forgectl whoami --host <h> --json` once per host per cycle; its `me` and `id` are your login and account id, and `prs --review-requested-from me` uses forgectl's own `me` resolution, so the listing and the key use one account. When `me_matches_login` is false (forgectl's `me` is pinned to a login other than the token's) the host is skipped for the cycle with `config_invalid` in `errors[]` (`details.key: forgectl me`), because the account id would describe another account. The reviewer key is the account id. Account ids are per instance, so the identity key is host-prefixed, `<host>/<account id>` (a host never contains `/`, so the first `/` splits it). The host is skipped when `me` differs from `login` after ASCII case folding (no Unicode folding) even when forgectl reports `me_matches_login: true`; this fails closed. A login is display text: any non-empty string is accepted and printed through the sanitizer; only a non-string or an empty one is a contract mismatch.
4. Per host: `forgectl prs --host <h> --review-requested-from me --state open --limit 1000 --json`. Drafts are included (so they can be recorded as skipped). `complete: false` or `errors` for the host is recorded; nothing is inferred from an absence in an incomplete listing. A reply for a host that breaks the contract (a bad item, document, backend or error entry) fails that host with code `lower_contract_mismatch` (no items, reported in `errors[]`) and the other hosts continue; the cycle itself exits 12 `lower_contract_mismatch` only from the version check, or `all_hosts_failed` when every host failed. An unknown but well-formed forgectl error code is that host's failure with the code as given. A host failure code is one of forgectl's error codes or review-watch's own: `timeout`, `output_too_large`, `spawn_failed`, `lower_failed`, `partial_results` (another host's error or an incomplete reply) and `lower_contract_mismatch`. A cancelled call (the cancel event) is not a host failure: the cycle stops and the rest of the hosts are left unvisited.
5. Match each listed candidate to the stored items by `pr_id`, choose the snapshots (Snapshot selection) and take them (`forgectl snapshot <pr> --json`). The snapshot gives the `instance`, request state, draft, bot, size, ci, `blocked_by`, `author_association` and `head.is_fork`.
6. Match the item (Identifiers). A new key creates an item; the skip rules decide `open` or `skipped`.
7. Finalize: for every `running` or `escalated` round, read its run (Finalize). Finalize runs before any head comparison, so a draft whose anchor is already behind becomes `stale` in the same cycle before any gate runs.
8. PR reads and staleness: for every item with a round in `queued`, `running`, `escalated`, `drafted`, `stale` or `posting`, `forgectl show <pr> --json` once (head, base, state). A merged or closed PR closes the item and its non-terminal rounds (`closed`); a head change marks a `drafted` round `stale` (`stale_head`), a base ref change `retargeted`; when both moved the reason is `retargeted`; a `stale` round whose head and base are back returns to `drafted`. Also check the items the listing did not return (Item transitions).
9. Posting retries: retry automatic `posting` rounds (Post intent and recovery).
10. Gates for every `drafted` round that has no recorded gate result for the policy, whoever finalized it (Automatic actions).
11. Start: create a round for each `open` item with no round, and for each re-request (Identifiers), that this cycle's listing returned, when the cap allows; submit queued rounds in `created_at` order while capacity remains and the daily limit allows (Launch, Daily limit). A withdrawn request (an `open` item with no round that the listing did not return) never starts a review and stays `open` until it closes or is listed again.
12. Fire hooks, append the cycle record to `log.jsonl`, release the lease.

- **Pacing:** `rate_limited` from forgectl pauses that host for the rest of the cycle and honors `retry_after` within the cycle (the host error exposes it; persisting a `not_before` across cycles belongs to the poll command's state, not to discovery). The poll command stores the pause (a `rate_limited` from a snapshot or a closure read earns it, and a cycle that is not allowed to ask the host leaves it as it was); a stored pause further ahead than the longest `retry_after` (24 hours) is treated as damaged and dropped. review-watch has no limiter of its own beyond `poll.max_snapshots`. `forgectl` reads retry inside it.
- **Failures:** a failure on one PR, host or round never stops the others, each of which runs in its own transaction. A host failure (`auth_required`, `permission_denied`, `rate_limited`, `upstream_error`, `network_error`, an unknown or unsupported host) skips the host for the cycle and leaves its items untouched. Within a host's snapshots only `rate_limited`, a second `timeout` and `auth_required`, `upstream_error` or `network_error` pause the host for the rest of the cycle; any other code (`not_found`, `permission_denied` on one PR, `invalid_pr`, `lower_contract_mismatch`, `lower_failed`, `partial_results`) fails that PR only, however many fail in a row (there is no failure streak). A failed per-PR read leaves that item as it was; any failed closure read (`show`) of a pull request counts as an attempt, so the item is not read again before its next interval and a pull request that always fails cannot starve the later ones. Nothing is marked stale, closed, skipped or expired because a listing or a read failed. A round whose lease another process holds is skipped, silently and without an `errors[]` entry.
- **Repeated failures:** each host keeps a count of consecutive cycles with an error. A host that was not asked because a stored `retry_after` pause has not ended (Pacing) is a failed cycle for that host: its count goes up, `host_failed` is logged and the poll report shows the error. When it reaches `poll.failure_alert_after` (default 3), `post-attention` fires once with reason `poll_failed`; it fires again only after a successful cycle.
- **Deadline:** `poll.deadline` (default `20m`, 5 m to 2 h) bounds the whole cycle. Once it passes, the cycle starts no new snapshot, finalize, gate or launch, lets the call in flight finish, then fires hooks, writes the cycle record (`deadline_hit: true`) and releases the lease. The deadline also bounds how many inline starts one cycle makes.
- **Exit codes of `poll`:** 0 when the cycle completed, also when some hosts or items failed (the result lists them in `errors[]`); 12 when it could not run (`tool_missing`, `tool_too_old`, `state_unsafe` for forgectl and the store, or every configured host failed with `reason: all_hosts_failed`, printing only the error envelope with `details.hosts: [{host, code}]`); 2 for usage and for invalid config (`config_invalid`, like every command).
- `poll --no-start` discovers and finalizes and checks staleness but creates, submits and gates nothing and fires no hook (the outbox is delivered by the next full `poll`); it is the preview. It records the closure of rounds (a closed PR closes its rounds and lists them in `closure_cancel_pending`) but cancels no job and no run: the pending cancels are settled by the full cycle (Staleness, closure). `poll --repo <id>` limits the cycle to one repo; it filters the host listing after it is fetched (forgectl's `prs` is per host).

- **Order inside the cycle and failures:** finalize runs after the snapshots and before any pull request read (step 7 before step 8); the start step creates the rounds, recomputes `queue_reason` (a `retry_wait` or `submit_failed` round whose `not_before` passed waits for a slot again; the daily limit then switches `waiting_slot` and `daily_limit`; `held` is never released) and only then submits. A failure of one step is an `errors[]` entry (`store_error` or `internal_error`, never the underlying text) and never skips a later step; only a lost lease, a cancellation or a missing `forgectl` ends the cycle. A round created from a pull request whose snapshot is not current (moved head, closed) waits for the next cycle. The `log.jsonl` records of items and rounds are copied from the store's `events` after the cycle persisted (at least once: a crash can repeat the record in flight); the first cycle on an older store starts at the newest event. A mirrored record carries the time it was copied as its `ts` (the log writer stamps it; the event's own time stays in the store and in `logs`), and an event the log schema refuses is dropped from `log.jsonl` (counted, never repaired). The copy runs only while the `poll` lease is held and its cursor never moves back, so the next copy does not replay; a poller that lost its lease mid-copy may still write a few duplicate records of that one batch (the copy is at-least-once). A copy that stopped early (the log or the store failed) is an `errors[]` entry (`internal_error` or `store_error`); the cursor stays and the next cycle resumes. The `post-attention` rows of a failed, escalated or blocked launch are queued in the launch's own transaction, so a crash after the launch loses none of them. The discovery, listing and snapshot-recording steps (2 to 6) are not wrapped like the later steps: a store failure there ends the cycle with nothing to persist. A start that finds `forgectl` missing mid-cycle is an `errors[]` entry (`tool_missing`); the items not yet started wait for the next cycle and the later steps still run. A failed `forgectl files` read is tier 3 `input_missing` and a `warning` log record `files_read_failed` (`key`: the failure code). An item whose start was refused (`round_limit`, `author_rule`) is read afresh by the start step at most once per `poll.recheck_interval`; a changed listing starts it again at once. A config change that lifts a refusal (for example raising the round limit or changing an author rule) is also only noticed after the interval.

### Snapshot selection

Per host and cycle, at most `poll.max_snapshots` (default 30) snapshots are taken, in this order. Listing values (`head.sha`, `draft`, `updated_at`) are stored once per PR (`pr_id`), not per item:

1. candidates with no item, newest `updated_at` first (forgectl's own order), then `pr`;
2. listed items whose PR's listed `head.sha`, `draft` or `updated_at` differs from the values stored for that `pr_id`, every listed item whose stored state is `closed` (a reopen), and every item whose round reached `posted` since its last snapshot (one snapshot after each post, so a re-request can be compared with a fresh state), ordered oldest last snapshot first (never snapshotted first), then `pr`, not by `updated_at`, so an account that keeps bumping `updated_at` cannot hold the front;
3. the recheck class, oldest last snapshot first: `skipped` items with reason `draft` only when the listing's `draft` is now false (then due at once when the listing's `updated_at` is newer than the last snapshot; when the last snapshot is at or after it, the snapshot already contradicted the listing, as a lagging replica can, and the normal recheck interval applies), `already_reviewed` and `hook_veto` items, and `open` or `posted` items without a non-terminal round, whose last snapshot is older than `poll.recheck_interval` (default `1h`).

An `author_external` or `author_rule` item is not in the recheck class, since an outside account can open any number of PRs that request you by name: it is re-evaluated only when its listing values change (class 2), a new `tiers.trusted_authors` or `auto_approve.trusted_author_ids` entry or `start.external_authors: review` applies, or, for `author_rule`, the author's entry no longer has `start: skip` (one snapshot at the next poll), or a human runs `rerun`. Candidates beyond the budget wait; the poll report and `status` show `snapshots_deferred` per host, and `status` also shows each host's `complete` flag, so a listing that was cut off at 1000 items is visible (nothing is inferred from it). `updated_at` is only one trigger among several, and the recheck interval covers missed changes.

Rules that fix the order and the budget:

- **Budget slots and failures.** Every attempted snapshot, failed or not, uses one budget slot. A failed one is reported in `failed`, not in `snapshots_deferred`, which counts only due candidates that were not attempted (beyond the budget, or not reached through the deadline, a paused host or a cancellation). Within its class a PR whose last snapshot failed sorts after the PRs that never failed (or whose failure time is unknown), oldest failure first, so a PR that always fails cannot hold the front of the queue; the class order does not change. The time of the last failure is stored with the listing values (`pr_id`).
- **Reserved share.** The three classes have no reserved shares: new first, then changed, then recheck.
- **Clocks.** `now` for selection and the stored snapshot and failure times are wall-clock epoch seconds; the deadline runs on a monotonic clock.
- **Unknown times.** A last snapshot that is unknown, not a finite number, or in the future counts as due (a clock that moved must not suppress a recheck for ever); unknown sorts as the oldest.
- **Comparing listing values.** `head.sha` is compared exactly. `updated_at` is compared as an instant (`Z` and `+00:00` spell one instant); a stored value that is NULL, not a timestamp or without an offset counts as differing, like a NULL stored `head.sha` or `draft`.
- **Binding.** A snapshot is bound to its candidate by `pr_id` (exact), the number (an integer, not a boolean or a float) and the host. The snapshot's `repo` and `pr` may differ from the listing's when the repository was renamed or moved: they must still follow the identifier grammar with `pr` equal to `repo#number`; the caller records the rename (`item_renamed`). Snapshot selection does not scope-check a renamed snapshot's `repo`: the poll must re-apply scope to `snapshot.repo` before logging `item_renamed` and treat an out-of-scope repo as filtered. A snapshot with another `pr_id`, number or host fails that PR with `lower_contract_mismatch`. The fields `poll` reads (`author`, `review_requests`, `labels`, `author_association`, `head.is_fork`, `blocked_by`, `ci`, `reviews` and the size counts) are type-checked; a wrong type fails that PR with `lower_contract_mismatch`. A candidate whose reference is not a valid pull request reference is never passed to forgectl: it fails that PR with `invalid_pr`.
- **Current state.** A snapshot is the PR's current state only when it is open, at the listed head and its `updated_at` is not earlier than the listing's (as instants); otherwise (a push after the listing, a merge or close, a lagging replica) it is information about a different moment and nothing acts on it as the listing's state.

## Timeouts and leases

Each call to a sibling has a fixed timeout, and a timeout kills the exact child's process group:

| Call | Timeout |
|---|---|
| forgectl reads | 120 s |
| `review-run list`, `show`, `cancel` | 300 s |
| `review-run run --no-wait` | 30 min |
| `review-run resume --no-wait` | 300 s |
| `pr-comment draft check` | 300 s |
| `pr-comment review` | 600 s |
| `gatectl check` | `gate.timeout` plus 30 s |
| `gatectl outcome`, `stats` | 60 s |
| jobsctl | 60 s |
| `crontab -l`, `crontab -` (the fixed crontab argv) | 30 s |
| hooks | per config |

A call ends when its leader exits: descendants that outlive the leader and hold its output pipes are not waited for or killed (`review-run run --no-wait` leaves its agent running on purpose); the gateway drains what is readable for about a second and closes the pipes. Process start times are read from `/proc` (Linux); on other platforms a holder's start time cannot be verified, so a lease is freed by its expiry alone. A holder that loses its lease cancels an in-flight call through the call's cancel event (the same kill as a timeout, outcome `cancelled`). Every call may take a working directory (`<state dir>/jobs` for sibling calls). The gateway refuses a timeout above 86400 s and a `gatectl check` whose `--timeout` differs from `gate.timeout` rounded up to whole seconds.

A launch (Launch) also holds the `launch-slot` lease, taken after the round's own lease and never waited for, from its capacity check to its commit. Inline, that spans the `review-run run --no-wait` call (up to its 30-minute timeout), so another process's launches are `busy` meanwhile and try again next cycle: launches are serialized by design, and a slow start delays the others rather than starving them for good. The lease is checked again just before the commit; a launch that lost it writes nothing and the run it started is found by its labels at the next launch.

A timed-out call is a failure of that object only. Child stdout is capped at 32 MiB. Every lease (the `poll` lease and each round's) records the holder's PID plus process start time and an expiry. The holder renews it from a heartbeat every 60 s for as long as the process lives, including while a sibling call or a hook runs; the expiry is 5 minutes after the last renewal and is what lets another process take over the lease of a holder that died. A holder whose renewal fails (the lease was taken over after it stalled) stops at once: it kills the process group of a `pr-comment` write in flight (the same kill as a timeout), discards the result of any other call in flight and writes nothing more, and normal recovery picks up whatever the call did (a run is found by its labels, Run outcomes; a post is resolved through its intent, Post intent and recovery). A lease taker never starts a `pr-comment` write while the previous holder's write may still be running (Post intent and recovery), because two simultaneous runs of the same post can both land. A host with two timed-out calls in one cycle is skipped for the rest of the cycle and counts as a failed host for `poll_failed`. The whole cycle has the deadline `poll.deadline` (Detection and the poll cycle).

## Rounds

### Creating a round

A round is created when an `open` item has no round (its first), when a human runs `rerun`, or when a `re_request` adds a new round (a fresh instance is a new item with its own first round). Rounds are created without regard to the daily limit. Round creation reads `forgectl files <pr> --json` once for the creation tier; a failed read gives tier 3 with reason `input_missing`. The caller computes the tier and its reasons with the tier rules (Risk tiers) and the writer rejects a pair that disagrees (the tier must equal the highest tier of its reasons, 0 for none). Creation checks, in order, and a failed check leaves the round uncreated and reports it (automatic starts record the reason in the log, and `post-attention` for `round_limit`; `rerun` exits 20):

1. **Author rule** (before the cap: an item an author rule skips never gets a round, so at the cap the author rule wins and a cap record with its attention would be only noise): a re-request of a `posted` item, or a cleared skip, whose author has `start: skip` in `authors` creates no round (the item keeps its state; `round_not_created`, reason `author_rule`, logged once per instance, no `post-attention`). A human `rerun` is not refused for it.
2. **Round cap:** `max_rounds` per PR across instances, default 3 (`repos.<id>.max_rounds`). A round counts when `session_launched` is true (a run of the round has a non-null `agent_id`) or when it is non-terminal and has not failed before a session; a round that ends `failed` before any session (a `pre-run` veto, `tool_missing`, `tool_too_old`, an unusable host) stops counting. This bounds two items of one PR created in one cycle. At the cap an automatic start is not made (`round_limit`, `post-attention` once per item, reset when a round is created) and `rerun` exits 20 `reason: round_limit`; a human passes `rerun --force` or raises `max_rounds`; automation never does. A refusal is logged once per item until a round is created or any of its rounds changes state, however other refusals alternate in between (`round_limit`, then `author_rule`, then `round_limit` fires the attention once). The attention is returned with the record: the caller enqueues it in the same call that gets `logged` (a crash between the record and the enqueue loses it, because the next cycle sees the record; the hook runner closes that gap).
3. **`pre-round` hooks** (Hooks), run exactly once per round, here, after the scope, skip and cap checks and before the round is queued: a veto records the item `skipped` with `skip_reason: hook_veto` and no round is created (logged as `round_not_created` with reason `hook_veto`; no `post-attention`); an escalation creates the round `queued` with `queue_reason: held` and fires `post-attention`. The creator holds the item's `create:<item id>` lease across the hook and renews it every 60 s while the hook runs (a hook may run for up to its configured timeout, longer than the 5-minute lease), and checks before it commits that the lease is still its own. A lease or compare-and-set lost after the hook returned is final: the call exits 20 `round_busy` and never runs the hook a second time.
4. **Queue:** the round is created `queued`. Capacity and the daily limit are not creation checks; they apply at submission (Launch, Daily limit), and `queue_reason` is recomputed each cycle (Round states).

`trigger` values: `first_sight` (an item created by the first poll that saw this PR and reviewer), `new_request` (a new instance for a PR and reviewer already known), `re_request` (a `posted` item whose request is outstanding again, Identifiers), `skip_cleared`, `rerun`. `n` in the payload is the number the round will get.

An automatic start is made from what its caller read (the item's state and `rev`): when the item changed since, the call exits `round_busy` and the caller re-reads in its next cycle (a repeat of the same expectation could only fail again). A human `rerun` re-reads the item once and decides again from what it finds, and only then reports `round_busy`. A started round and its item move are one transaction (the round first, then the item), so a crash leaves both or neither.

### Launch

- **Argv:** `review-run run <pr> --json --mode headless [--skill <repos.<id>.review.skill or review.skill>] --label rw-item=<id> --label rw-round=<n> [--previous <run>] --actor auto:review-watch`, plus `--no-wait` when review-watch calls it itself (without jobsctl). Every launch passes `--json`. While the round's `launch_override` is set, `--override-escalation` is added and `--actor` is the stored human actor instead of `auto:review-watch`.
- **With jobsctl** (`jobs.use_jobsctl: auto` finds a `jobsctl` binary; `true` requires it; `false` never uses it): `jobsctl add --queue <jobs.queue> --unique-key review:<round id>:<attempt> --label owner=review-watch --label rw-item=<id> --label rw-round=<n> --label pr=<pr> --max-retries 0 --kill-grace 125s --cwd <state dir>/jobs --json --actor auto:review-watch [--pass-env VAR]... -- <absolute review-run> run <pr> --json ...`. `<absolute review-run>` is `review_run_cmd` with its first element resolved to an absolute path. `<state dir>/jobs` is an empty private directory created at startup. The key is under 40 characters, inside jobsctl's 256-character limit and its grammar; it is per launch, so recovery with `show --unique-key` can only return this launch's job. `--pass-env` names come from `jobs.pass_env` (default empty); jobs get only jobsctl's inherited variables (by default `HOME`, so `gh` and `glab` logins work) and `jobs.pass_env` for token variables. The job's argv holds only ids and shas, never untrusted text. The `reviews` queue is created by jobsctl on first use; review-watch creates nothing in jobsctl.
- The job id is stored in the same transaction as the submission result and every later read is `jobsctl show <job id> --json`; `show --unique-key` is used only to recover a job whose id was not stored after a crash. `created: false` adopts the job. A `pass_env_undefined` warning means the job was already created: review-watch cancels it (`jobsctl cancel <job id>`) and the launch is blocked (Run outcomes). A cancel that did not land keeps the round blocked and is retried before anything else at the next launch, so the live job is never adopted as the launch. A job that already `failed` with reason `missing_env` (`add` triggers a pass) is treated the same way, with nothing to cancel, and is never adopted when found by its key. `existing_job_held` links to the held job. An `add` that exits 2, 10, 11, 13 or 20 stored no job and fails the round (Run outcomes); exit 1 (`busy`, `internal`), a timeout or an unreadable answer is transient: the key is looked up and the next cycle tries again.
- **Capacity** is one count: this tool's rounds in `running` (including resumed sessions, whose job may be `held`) are bounded by `max_concurrent`. With jobsctl the free slots are the lower of `max_concurrent` minus that count and jobsctl's `effective_free` (`jobsctl capacity --queue <jobs.queue>`, re-read before each submission; null means unbounded). Each cycle submits at most the free slots. One launch runs at a time across processes: it holds the `launch-slot` lease (taken after the round's own lease, never waited for) from its capacity check to its commit, so two processes cannot both take the last slot; a launch that finds the lease held reports `busy` and the next cycle tries again.
- **Without jobsctl:** `poll` runs `review-run run <pr> --no-wait --json ...` itself as a bounded synchronous call (30-minute timeout). review-run returns once the session's agent is stored, with the run object (exit 0, `state: running`) or, before any run exists, the error envelope (exits 2, 10, 11, 12, 13, 20). From then on the session is supervised by agent-spawn and finalized by review-watch's refreshing `review-run show` (Finalize). `max_concurrent` (default 2) alone bounds the running rounds (no PIDs are stored). `poll` blocks for each start during review-run's pre-fetch and optional code run; starts per cycle are bounded by free capacity and by `poll.deadline`. The launch child runs with working directory `<state dir>/jobs` and only `HOME`, `PATH`, `LANG`, `LC_ALL`, `TZ`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` (each when set) and the names in `jobs.pass_env`, taken from `poll`'s own environment, so a review has the same exposure with and without jobsctl. Other sibling calls inherit `poll`'s environment (forgectl, gatectl and pr-comment need their own credentials). No launch is detached.
- There is no wrapper command: a dead job or `poll` leaves review-run's own run record as the truth.
- **`--previous`:** when `review.previous` is true and the PR has a `done` run of this tool (any item, found with `review-run list --pr <pr> --state done --label rw-round --json`, newest first), its id is passed as `--previous`, after `review-run show <run> --no-refresh --json` confirms it still exists; exit 10 drops the flag and logs a `warning` with code `previous_unavailable`. review-run's retention (30 days by default) bounds how far back `--previous` reaches.
- review-run does not dedupe `run`: review-watch finds the round's run (the newest run with the round's labels that is not a failed run already in `run_ids`) with `review-run list --label rw-item=<id> --label rw-round=<n> --json` before it submits, and never submits a second launch for a round that has one.

### Run outcomes

A **launch** is one submission of a round: a job added, or an inline call made. review-watch learns the outcome of a launch from three sources: the run found by its labels, the inline envelope (without jobsctl), and, with jobsctl, the job read by its stored `job_id` (`jobsctl show <job id> --json`: `status`, `hold_reason`, the current attempt's `exit.code`). The round's run is always the newest run with the round's labels that is not a failed run already in `run_ids`; `run_id` is set to null when the round moves to `queued` and set again when such a run is found. `attempt` is the number of launches of the round, except blocked launches. One table maps the observation to the round:

| Observation | Round | Launch counted |
|---|---|---|
| the round's run exists | follow the run (Finalize); a `queued` round becomes `running` with it (this covers a launch whose result was lost to a crash, a timeout or a lost lease) | yes |
| no run; job `queued`, `starting` or `running` | no change | yes |
| no run; exit 13 (envelope with `hook`, or job `held` with `exit_13`) | `escalated`, `escalation_kind: pre_run` | yes |
| no run; exit 11 (envelope, or job ended with exit 11) | `failed`, `pre_run_vetoed` | yes |
| launch blocked: review-run's `tool_missing`, `tool_too_old`, `no_tmux`, `schema_newer`, `state_unsafe`, `plugin_changed`, or jobsctl's `pass_env_undefined` (the created job is canceled) | stays `queued` (`submit_failed`); no further launch this cycle; the next try is after `poll.recheck_interval` | no |
| no run; exit 12 envelope with `details.retryable: true` | `queued` (`retry_wait`) while launches are below `max_attempts`, else `failed` with that reason | yes |
| no run; exit 12 envelope, not retryable (other than the blocked reasons) | `failed`, that reason | yes |
| no run; exit 20 envelope | `failed`, that reason (`not_open` also triggers the closure check) | yes |
| no run; exit 2 or 10 envelope | `failed`, `launch_usage` | yes |
| launch lost: job ended with another exit or gone, inline call timed out or its process died | `queued` (`retry_wait`) while launches are below `max_attempts`, else `failed`, `no_run` with `failure.exit_code` | yes |

A `jobsctl add` that exits with a permanent refusal stored no job and ends the launch like the envelope rows above: exit 2 (usage, secret) or 10 (`unknown_queue` with `strict_queues`) is `failed`, `launch_usage`; exit 11 (a `pre-add` veto) is `failed`, `pre_run_vetoed`; exit 13 (a `pre-add` escalation: nothing is stored, so there is no `resume`) and exit 20 (refused, with no job holding the key) are `failed`, `lower_refused`, with `lower_reason` the error's code. An exit-13 envelope whose `decision_ids` are malformed still escalates, with the ids dropped; a `pre-run` escalation merges its ids into the round's `hook_decision_ids` (no duplicates, at most 16). A terminal `failed` after the launches are used up stores `failure.retryable: false`. An inline launch whose run object comes back `failed` is committed as launched (the round is `running`); the failure is the finalize's (#23). A run that review-watch itself canceled because its round moved on is never adopted by its labels. A launch's number is `attempt + 1` (the number in the jobsctl key).

`not_before` comes from the run's `retry_after_s` or the envelope's `retry_after` (null means now). The exit-code rows apply once, when the launch is observed. A missing or too old tool found by the poll preflight blocks every launch for the cycle the same way, and `poll` still discovers, finalizes and gates. The `submit_failed` attention fires once per blocking code and resets after a successful launch; the fired codes are kept in the state store's `launch_blocked` key (and the jobs whose cancel is pending in `launch_cancel_pending`). A cancel that exits 20 (`live`: the job is already running) is not settled unless `jobsctl show` finds the job canceled or failed `missing_env`; the round stays blocked and the job is never adopted. The pending cancel is settled only by the round's next launch; closing the round cancels any job id left in `launch_cancel_pending` (Staleness, closure). A blocked launch, a retry wait and a launch that decided nothing are logged as `warning` events with the codes `launch_blocked`, `launch_retry_wait` and `launch_deferred` (`key`: the blocking code, the failure reason, the cause). A retry wait changes `queue_reason`, `attempt`, `not_before` and `last_failure` of the round in place (`queued` to `queued`): it writes the `warning`, not a `round_state` event.

`session_launched` is a stored round flag, set when finalize first sees a run of the round with a non-null `agent_id` (review-run keeps `phase` only while running). With jobsctl the job status alone tells gone (terminal), held and running; nothing is read by PID. A job's exit code is read only when no run exists; with a run, the run is the truth. The `failure.reason` set is review-run's failed reasons (`prefetch_failed`, `stale_head`, `too_large`, `launch_failed`, `canceled`, `session_failed`, `unreported`, `killed`, `timeout`, `lost`, `runner_lost`, `agent_gone`, `expired`, `implicit_done`, `artifact_missing`, `artifact_mismatch`, `skill_missing`, `artifact_invalid`, `internal`), its no-run reasons (`tool_missing`, `tool_too_old`, `no_tmux`, `state_unsafe`, `schema_newer`, `plugin_changed`, `lower_failed`, `not_open`, `unknown_host`, `lower_refused`), pinned to review-run's schema version, and review-watch's own `no_run`, `draft_invalid`, `pre_run_vetoed`, `launch_usage` and `lower_contract_mismatch`. The failure object also carries `exit_code` and `lower_reason`.

### Finalize

For each `running` or `escalated` round, `poll`, `show` and `accept` run one idempotent finalize step under the round's own lease. A round with `escalation_kind: pre_run` and no job is skipped (only `resume` or `reject` ends it); with a job, `held` keeps it escalated and any other job status maps through the Run outcomes table.

1. Find the run: the stored run id, else `review-run list --label rw-item=<id> --label rw-round=<n>` (the round's run, Run outcomes). Read it with plain `review-run show <run> --json` (it refreshes). review-run's own lease makes a concurrent refresh safe. This also finalizes a run whose session ended, including one a human answered through `agent-spawn resume --mode interactive`. Expiry by `escalation_ttl` is a review-run `reconcile` step, so run `review-run cron install` alongside review-watch's cron.
2. No run found: the table in Run outcomes decides the round.
3. Run `done`: read `review-run show <run> --draft` (the stored `review.json`), verify `draft_id`, `pr` and `anchor.head_sha` against the run object, validate it with `pr-comment draft check -`, store it as revision 1 (kind `draft`) with its sha256, copy the round's `meta` from revision 1's `meta.review_run`, set the state `drafted` and queue `post-draft`. A run whose draft fails these checks makes the round `failed` (`draft_invalid`).
4. Run `escalated`: the round becomes `escalated` (`escalation_kind: session`) and its `escalations` count rises by one; `post-attention` fires once per escalation episode with reason `escalated`. A held job is left for `resume` or `reject`. New-episode detection compares the run's `escalated_at` with review-watch's own recording time of the previous escalation (`escalated_since`); a timestamp without an offset is read as UTC. A run that escalated again after the round's recorded `escalated_since` (an answer and a new escalation fell between two polls) is a new episode: the round passes through `running` (cause `resumed`) back to `escalated`, `escalations` rises and `post-attention` fires again.
5. A held jobsctl job (exit 13) is resolved (`done`, `failed` or `canceled` by `jobsctl resolve <job> --as ...`) in this same step and before the round leaves `running` or `escalated`: when the run ends or the round is rejected or closed. The `jobsctl` refusal `not_held` is success.
6. Run `failed`: when `retryable` is true and the round's launches are below `max_attempts` (default 2), the round moves `running → queued` (`queue_reason: retry_wait`), the failure is stored as `last_failure` and `retry_after_s` becomes `not_before`; otherwise the round becomes `failed` with `failure` copied from the run, `retryable` set to false (the launches are used up, or the failure never was retryable). `retry_after_s` above 86400 is clamped to 86400. A round still `escalated` whose run then fails retryably (the resumed session answered and failed between two polls) first returns to `running` (cause `resumed`) and retries in the same transaction, its held job resolved first. `post-attention` (`failed`) fires only when the round enters `failed`.
7. A round that becomes `rejected` or `closed` (also `superseded`) and has a job in `queued` or `starting` gets `jobsctl cancel <job>`; a job in `running` with no run yet is left until its run exists, which then gets `review-run cancel <run> --actor auto:review-watch` (or the human's actor for `reject`). A round with a `running` or `escalated` run gets that cancel directly; a run already terminal is a no-op. A side effect that fails is retried by the next finalize.

Details of the step that the list leaves open:

- A job decides only when no run exists, and only by its status and its current attempt's exit code (never by its output tail): `held` with hold reason `exit_13` escalates (`pre_run`, no decision ids), an end with exit 11 is `failed` (`pre_run_vetoed`), any other end or a gone job is a lost launch (`no_run`, retried while launches are below `max_attempts`, else `failed` with `failure.exit_code`), and `queued`, `starting`, `running` or a job held for another reason change nothing. A lost launch of an `escalated` round is `failed` (`run_ended`): that table has no `escalated → queued` retry edge. A `running` round with neither a run nor a job decides nothing.
- A run that review-run no longer has (`show` exits 10) counts as no run. A `show` that cannot be read, a tool that is missing or a call that times out never fails a round: the step is deferred (a `warning` event `finalize_deferred`, `key` the cause) and the next cycle repeats it. A run object that is not the round's (another `pr`, the round's labels missing, another `run_id`) or whose `reason` is not one of the 19 failure reasons of review-run's run schema (`prefetch_failed` to `internal`), or is not a string, fails the round with `lower_contract_mismatch`; so does a `review-run show`, `review-run list` or `jobsctl show` answer over the output cap (it would recur, so it is not deferred). A run `state`, a job `status` or any other enum that is not a known string is treated as unreadable (deferred) or, in a draft's `meta`, as `draft_invalid`. A repeated deferral with the same `key` as the round's newest event logs one `finalize_deferred` warning, not one per poll; a step that raises unexpectedly is deferred with `key` `internal_error` and the other rounds still run.
- The draft is checked before anything is stored: valid UTF-8 JSON without duplicate keys or `NaN`, at most 8 MiB, the run's `draft_id`, the item's `pr`, the run's `anchor.head_sha`, and a `meta` object holding exactly `review_run`, whose fields are checked for type, enum and bound (`version` 1, `run_id` the run's, `verdict`, `risk`, the six `severity_counts` (each 0 to 10^9), `coverage.status`, `coverage.skipped` (a list of at most 9999 `{file, reason}` entries), `session`, `code_run.status`, `head_at_end`, `head_moved`, at most 64 KiB). Any failure, or `pr-comment draft check -` answering invalid, is `failed` with `draft_invalid`. A `draft check` that cannot answer (missing, timed out, unreadable) defers the step: nothing unchecked is stored. The revision, the `drafted` transition and the `post-draft` outbox row are one transaction.
- An `escalated` round whose run goes on (a human answered it through `agent-spawn resume`) returns to `running` (cause `resumed`) when the run is `running` again, and passes through `running` in the same transaction when the run is already `done`, because the transition table has no `escalated → drafted` edge.
- The held job is resolved with `--as done` for a `done` run, `--as canceled` for a run `failed` with `canceled` and `--as failed` otherwise, before the round leaves its state; a resolve that cannot be done leaves the round where it is.

### Daily limit

`limits.rounds_per_day` (default 50, `null` is off) is checked only at submission, over this tool's rounds counted on the current local day (`limits.timezone`, default the machine's zone). A round counts once, at its first launch: a retry of a launch that reached `running` and a `resume` relaunch do not count (a retry of a launch that never reached `running` is still the round's first counted launch), and a round with `limit_exempt: true` (set by `rerun --force`) neither counts nor waits. At the limit the round keeps `queue_reason: daily_limit` and submission order is `created_at`, oldest first; started runs finish. `post-attention` fires once per local day (`daily_limit`) and carries `details.waiting`, the number of rounds waiting on the limit. `rerun` is never refused for the limit; the round is created and waits. It is a flood bound against request spam, not spend accounting; with `author_external` on, the backlog can only come from members and trusted authors. A dollar cap is deferred to a 1.x release that follows review-run reporting a `cost_usd`.

### Staleness

- Finalize runs before heads are compared. Each `poll` reads every non-terminal round's PR with one `forgectl show`. A head sha different from the draft's `anchor.head_sha` marks a `drafted` round `stale` (`stale_head`, with `stale_head_sha` and `stale_since`); a base ref different from `anchor.base_ref` marks it `retargeted`; when both moved, `retargeted`. `post-attention` fires once per round with reason `stale`. A `stale_head` round whose PR head equals its anchor again (base unchanged) returns to `drafted` on the next poll; a `retargeted` round likewise when the base is back. A round returns to `drafted` only when the head and the base both equal the anchor, so a `retargeted` label can outlive its cause when the head also moved meanwhile: the round stays `stale` and needs `rerun`.
- `accept` always re-reads the PR live and passes `--expected-head` to pr-comment (which has no `--expected-base`). Base protection is pr-comment's pin on `anchor.base_ref` (exit 20 `stale_base`), which review-watch maps to the round's `retargeted` handling (round `stale`, `stale_reason: retargeted`), plus its own `forgectl show` check. A stale flag that is out of date can never cause a wrong post. An `accept` without `--reanchor` that sees a moved head marks the round `stale` before it exits 20.
- On a stale round: `accept --reanchor` (`stale_head` only) re-anchors through pr-comment (below), `rerun` starts a newer round (the stale one becomes `closed`, `superseded`), `reject` ends it. `accept --reanchor` is accepted on `drafted` and `stale_head` rounds; on a `drafted` round whose live head moved it marks the round `stale` in the same compare-and-set and proceeds; with the head unchanged `--reanchor` is ignored (a plain accept).
- A `retargeted` round cannot be re-anchored (pr-comment needs a new draft). `accept` exits 20 with `reason: retargeted`.
- An unknown fact never acts: a `show` reply without a usable head or base marks nothing stale and restores nothing, and a failed read changes nothing. A `stale` round is not relabelled in place (a `stale_head` round whose base moved too stays `stale_head`; `accept` re-reads live and pr-comment pins the base). A `queued` round's `head_sha` and `base_ref` follow the PR's in place (same lease and compare-and-set, no event). The anchor is the round's `head_sha` and `base_ref`; an unknown anchor base is not compared, a damaged anchor head counts as moved.
- **Closure.** A merged or closed PR closes the item and its non-terminal rounds in one transaction; a `posting` round closes with `post_unconfirmed: true`. Every closed `queued`, `running` or `escalated` round is recorded in the state store's `closure_cancel_pending` key in that transaction, and each full `poll` (not `--no-start`, which only records the list) settles the list under the round's lease (never waited for), limited to the rounds of `--repo` when given and stopped between rounds by the poll deadline: the round's jobs (the stored job, a job id left in `launch_cancel_pending`, and the job its next launch's key would name when it carries this round's labels) in `queued` or `starting` are canceled, a `held` one is resolved `canceled`, a `running` one is left to its run, and every `running` or `escalated` run found by the round's two labels gets `review-run cancel --actor auto:review-watch`. Only what this tool created is touched; `--force` is never used. A round leaves the list only when every step landed; a failed, lost or ambiguous answer, a job running with no run yet, or an unreadable listing keeps it for the next cycle (the calls are idempotent). A `review-run cancel --json` answer counts only when the run ended, carries `cancel_requested_at`, or is in `finalize`; an exit 0 with any other answer keeps the round pending (`run_cancel_unconfirmed`). A run found by its labels is cancelled only when its `pr` is the item's, and a job found by its key only when it also carries the `pr=<item pr>` label. A round that stays pending or busy is logged as a `warning` event with the code `closure_pending` or `closure_busy` (`key`: the cause). A damaged `closure_cancel_pending` value is `store_corrupt`; it is never read as an empty list.

## Review drafts

- The draft is a pr-comment review draft. Revision 1 is the stored copy of review-run's artifact; it keeps its `draft_id`, so a draft that already posted is never posted again and a new review is a new draft.
- Revisions are kept in `state.db` as `{n, kind, sha256, size, author, created_at}`. `kind` is `draft` (revision 1, review-run's artifact), `edit` (a human edit) or `reanchor` (the stored `reanchored_draft`); `author` is null for `draft` and the human actor for `edit` and `reanchor`. The round's `edited` flag becomes true when an `edit` revision whose sha256 differs from the revision it was based on is stored, and is never cleared; a `reanchor` revision never sets it.
- **`edit`:** see Commands. Edits to `draft_id`, `anchor`, `pr`, `schema_version` and `meta` are refused; the result must pass `pr-comment draft check -`. Only `drafted` and `stale` rounds are editable.
- **Re-anchoring:** `accept --reanchor` runs `pr-comment review <pr> --draft-file F --reanchor-to <current head> ...`. The result's `reanchored_draft` is stored as a new revision of kind `reanchor` (findings pr-comment could not map are in its `unanchored`); the round's anchor head moves to the new head and the round records `reanchored: true`. A re-anchored round is never gated again, never auto-posted and never auto-approved, and files no gate outcome.

### Post intent and recovery

`posting` means a post was started and its outcome is not known yet. A round enters it by the compare-and-set that also stores its `post_intent`: `{revision, revision_sha256, approve, reanchor_to, actor, decision_ids, plan_sha256, automatic, uncertain, attempts, call_started_at, started_at}`. A live holder is the round's lease holder (Timeouts and leases), and `round_busy` is that check plus the 630 s wait below. The fixed intent fields are `revision`, `revision_sha256`, `approve` and the draft id; `actor`, `decision_ids`, `reanchor_to`, `plan_sha256` and `automatic` are rewritten only in the same compare-and-set that takes the round's lease for a new attempt (a human completing the post, below). `poll`'s automatic retry keeps the stored actor and decision ids. `attempts` counts the `pr-comment review` write calls started for the intent (dry runs do not count) and `call_started_at` is the start of the latest. Every write call, whoever makes it, increments `attempts` and sets `call_started_at` in the compare-and-set that takes the round's lease, before the child is spawned; the compare-and-set that enters `posting` is the first call and sets `attempts: 1`. A holder re-checks that it still owns the lease immediately before it spawns the child. No caller starts a write while the previous one may still be running: when `attempts` is 1 or more it needs `call_started_at` plus 630 s (the call's 600 s timeout and 30 s of margin) to have passed, otherwise it exits 20 `round_busy` (`poll` skips the round silently). A round found `posting` with no live holder and `attempts` of 1 or more is `uncertain` whatever the stored flag says, because the call may have landed and its result was lost: the finder sets `uncertain: true` in a compare-and-set before anything else.

Every `pr-comment review` call uses the same flags except the last ones:

| Call | Argv |
|---|---|
| dry run | `pr-comment review <pr> --draft-file <revision file> --dry-run [--reanchor-to <head>] [--approve] --actor <actor> [--decision-id=<id>]... --expected-head <head> --json` |
| post | `pr-comment review <pr> --draft-file <revision file> [--reanchor-to <head>] [--approve] --actor <actor> [--decision-id=<id>]... --expected-head <head> --yes --expect-plan <sha256> --json` |

`--expected-head` is the anchor head or the re-anchor target, always passed. There is no `--expected-base`. The pr-comment result maps to the round as follows; everything not listed keeps the round `posting`:

| pr-comment result | Round |
|---|---|
| exit 0 (including `already_posted: true`) | `posted`; store the result |
| exit 12 with `landed: true` and `retry: none` (`quick_action_ran`, `approved_stale_head`, forgectl's `audit_failed`) | `posted`; store `post.warnings: [<code>]`; when the intent is `automatic`, fire `post-attention` `post_failed` with `details.code` the warning (an `approved_stale_head` approval stays on the host: review-watch alerts and does not revoke) |
| exit 2 or 20, or exit 12 with `landed: false` and `retry: same_command`, returned by the intent's first call (`attempts` is 1, and the process that made the call saw the result itself) | back to `drafted` (to `stale` for `stale_head`, and `stale_reason: retargeted` for `stale_base`); `post_error` stored; the intent is cleared |
| anything else: exit 12 with `landed: true` and `same_command` (GitLab `outcome_partial`), `landed: null`, `retry: new_key`, or `retry: none` with `landed: false`; exits 1, 10, 11, 13; any result of a call with `attempts` above 1, or of a round found `uncertain` | stays `posting`; `post_error` stored; `post_intent.uncertain: true` |

Once `uncertain` is true, only `posted`, `rejected` (a human) or `closed` can follow. Exits 11 and 13 stay `posting` because pr-comment can veto or escalate a later write after an earlier one landed; a retry re-runs the hooks and forgectl's dedupe posts nothing twice. Exit 10 also triggers the item's closure check. `retry: new_key` sets `next_actions: [reject]`, and `accept` on it exits 20 `needs_new_draft` (a new draft is `rerun`). The stored success result has no `landed` (pr-comment's success result has none).

`post_error` is `{exit_code, code, reason, landed, retry, at}`: the last pr-comment failure of this intent. `code` is pr-comment's `error.code` (`defs.json#pr_comment_error_code`, pinned to pr-comment's version) and `reason` is pr-comment's `error.reason`, a free string checked against pr-comment's refusal grammar `^[a-z][a-z0-9_]{0,63}$`. review-watch's own envelope for an `accept` that ends in pr-comment's exit 12 is `code: failed`, `reason: lower_failed`, `lower_tool: pr-comment` and `lower_code` set; the audit `result` carries `lower_code` and `lower_reason`.

Resolving a `posting` round:

1. A caller that finds the round's lease held exits 20 `round_busy`. Without a live holder and once the 630 s wait of the rule above has passed, `poll` retries a round whose intent is `automatic` with the identical command while the stored `post_error.retry` is `same_command` (a round found uncertain after a crash has no stored result and is not retried), at most `max_attempts` times counted by `attempts`. Before it retries, `poll` checks that the automatic action is still enabled for the repo, the stored gate records are still `enforced: true` and `allow`, and fact binding and the hard rules still pass for `anchor.head_sha`. Any failure, or any other `retry`, a refusal or a head that moved, leaves the round `posting` for a human with `post-attention` `post_failed` (once per round). `post_failed` also fires once per round whenever `poll` finds a `posting` round whose lease is not held (human or automatic intent) and does not complete it in that cycle.
2. `accept` on a `posting` round (after the 630 s wait of the rule above, else `round_busy`): the head check of step 2 does not apply (this recovery replaces it), and `--approve` and `--reanchor` exit 2 `usage`. The actor is the human (`human:<name>`) and no `--decision-id` is passed (an approve by a human needs none); the intent's decision ids go only into the audit `inputs.intent_decision_ids`. It reads the PR live and runs the normal dry-run, confirm and post flow from the intent's revision and `approve`. When the head moved and the intent has no `approve`, it adds `--reanchor-to <current head>` (the `review` dedupe key ignores the anchor, so a landed review reports `already_posted` and nothing posts twice). When the head moved and the intent has `approve`, it exits 20 `stale_head` with `next_actions: [reject]` (an approval key includes the head, so a retry would approve a head no one reviewed). A completion by a human files no gate outcome. When the intent has `approve`, this completion is an approve that the human did not request and that automation started: the plan view (CLI and TUI dialog) states `approve: yes` and `origin: automatic intent` on its first line, and the completion ignores `--yes`, so it needs the interactive prompt (without a TTY, exit 13 `confirmation_required`; the TUI suspends itself and runs `accept` on its terminal, as it does for `edit`). Every call of an intent, including each `poll` retry and each completion, writes its own audit pair (Audit and log).
3. `reject` of a `posting` round without a live holder ends it `rejected` with `post_unconfirmed: true`. A PR that closes or merges under a `posting` round makes it `closed` with `post_unconfirmed: true` (pr-comment refuses `not_open` before any lookup, so no answer is possible); no `post-post` fires.

## Automatic actions

Defaults: all off. `auto_post.enabled` and `auto_approve.enabled` are per repo (`repos.<id>`) or global (the default for every repo that does not set its own), each with a `policy` (defaults `review-post` and `review-approve`; names use gatectl's pattern `^[a-z0-9][a-z0-9_-]{0,63}$`, which is also valid inside the actor `auto:<policy>`). `auto_approve.enabled` without `auto_post.enabled` for the same repo is a config error. The whole flow below runs as one sequence in one cycle, right after the gate call.

For a `drafted` round with an automatic action enabled, in this order:

1. **Fact binding and hard rules** (Fact binding, Hard rules). A failing rule stops here (the draft waits; `auto_blocked_by` lists the codes).
2. **Post gate:** `gatectl check <policy> --repo <repo> --input - --timeout <gate.timeout in whole seconds, rounded up> --actor auto:review-watch --json`; gatectl's `--timeout` is a plain number of seconds, so `60s` would exit 2. review-watch's own wait for the call is `gate.timeout` plus 30 s (a caller that wires `poll` into a hook should allow at least `poll.deadline` plus 30 minutes). The input is a JSON object of declared fields only: `repo`, `object_type: "pr"`, `object_id` (the `pr`), `action` (`review` or `approve`), `head_sha` (the anchor head), `base_ref`, `risk_tier`, `tier_reasons`, `event`, `verdict`, `severity_counts`, `coverage_status`, `additions`, `deletions`, `changed_files`, `author_association`, `ci_state`, `round`, `edited`. The policy should list `repo` and `head_sha` in `input.require`. No PR text and no model text is in it.
3. **Approve gate:** called when the post gate's `decision` is `allow`, whatever its `state` (shadow included, so the approve policy builds a track record), auto-approve is enabled and the approve hard rules pass. `--approve` is added only when both gates are `enforced: true` with `allow` and no warnings.
4. Fact binding and the hard rules run again; a failure stops here with the codes in `auto_blocked_by`. Then one `pr-comment review --dry-run` with the final flags (`--approve` per step 3; the actor is `auto:<post policy>`; `--decision-id` is passed only for a gate whose result was `enforced: true`, `allow` and without warnings and that the post uses, post first, approve second: a shadow gate's id, and the approve gate's id when `--approve` is not added, appear only in review-watch's own gate record and log and are never given to pr-comment), reads `plan.plan_sha256`, then the same call with `--yes --expect-plan <sha>`. The post uses revision 1 and its stored sha256, recorded in `post_intent` by the same compare-and-set that moves `drafted → posting`; an `edit` racing it loses with `round_busy` or `not_editable`. pr-comment itself requires `allow_auto_approve: true` for the repo in its own config. If only the post gate allowed, the review is posted without `--approve`.
5. A round whose sequence stops before the `drafted → posting` compare-and-set for any reason (a refusal, a hard rule on the second check, an interruption, the deadline) waits for a human; the gate record stays and the gate is not called again, so there is no automatic second attempt and no flag is stored. A pr-comment refusal or failure after that compare-and-set (`auto_approve_disabled`, `auto_approve_reanchored`, `plan_changed`, a veto, an escalation) is resolved by the table in Post intent and recovery and fires `post-attention` `post_failed`.

Rules for the gate results:

- Only `enforced: true`, `decision: allow`, a `decision_id` and an empty `warnings` act (necessary, not sufficient: step 4 re-runs the hard rules and needs an empty `auto_blocked_by`, the same head and an unedited draft). Any warning (`definition_changed`, `repo_mismatch`, `repo_invalid`, `config_problem`, `output_truncated`) means no action (`auto_blocked_by: gate_warning`). `shadow`, `off`, `not_applicable`, an exit 11 or 13 (deny or escalate), and a missing `decision_id` leave the draft for a human; an `off` answer is a final answer too (never called again for that record). An exit 1, 2 or 12, a parse failure or a missing gatectl is `gate_error` (no decision recorded, `auto_blocked_by: gate_error`).
- A gate runs in `poll` only, for every `drafted` round that has no recorded gate result for that policy, whoever finalized it. A `gate_error` allows at most 3 calls in total per round and policy (`attempts` counts calls), on successive cycles, then the round is left for the human.
- Gate records store `{policy, decision_id, decision, enforced, state, warnings, error, attempts, checked_at, outcome}`; a `gate_error` record has a null `state`, since nothing was reported. The declared input is `schemas/gate-input.json`. A record is written before each call with `attempts` already counted and `error: gate_error`, and the answer replaces it, so a crash between the call and the record still spends the call (at most three in all); a record with an answer is never called again. A round with a failing hard rule gets no gate call: its `tier` and `auto_blocked_by` are stored from the bound facts and re-evaluated on the next cycle (a moved head or unbound facts store `auto_blocked_by` but never replace the stored `tier`). A record whose `policy` is not the one configured now counts as absent (its attempts restart at 1), and a corrupt `attempts` counts as spent. An `edited` or `re-anchored` round is never read or gated (`auto_blocked_by` is `edited` or `reanchored`). The approve gate has its own record and its own three calls; `auto_blocked_by` lists the post action's codes (the approve rules are checked before the approve call and a failure there only leaves `approve_gate` absent). `state` is `enforced`, `shadow`, `off` or `not_applicable` (what the call reported); the last three are stored with `enforced: false` (and `decision: null` for `off`).
- A re-anchored round is not gated again; a `rerun` creates a new round with a new gate call.
- To approve an already posted draft, a human uses `pr-comment approve` directly; review-watch never calls `review --approve` for a draft that was posted, and never approves from a `request_changes` draft (`approve_conflicts_event`).
- A revert detector is not review-watch's concern: a revert or incident is filed by whoever detects it with `gatectl outcome <id> disagree --signal revert`.

### Fact binding

Both bindings make their own `forgectl show`, `snapshot` and `files` calls at the time of the check; no stored value, no listing value and no read made earlier in the cycle is reused, so a CI result is never older than the binding. The gate's tier and the hard rules use facts bound to `anchor.head_sha`: `forgectl show` (head, base, `is_default`, fork), `forgectl snapshot` (`ci` with `ci.head_sha` equal to the anchor, association, bot, request state) and `forgectl files <pr> --json` (its `head_sha` equal to the anchor). A show head or base that differs from the anchor gives both `head_moved_since_draft` and `facts_unbound`. A fact read twice (the author login in the tier facts and in the snapshot) must agree. Ids, logins, refs and repos must be non-empty without whitespace, control or format characters, and a head sha must be 40 or 64 lowercase hex digits. A host or account id containing `:` cannot be compared with `<host>:<account id>` and is `facts_unbound` (a plain and a host-qualified account id of the two parties also cannot be compared). Any mismatch, `complete: false` on a part used, `files_complete: false`, a path that fails the raw-path check (Path matching) or a failed read fails closed with the hard rule `facts_unbound` (an incomplete file list is "size unknown" for the tier and fails `off_limits`). The file list is used in memory and not stored (no host text is kept). The gate input's `head_sha` is `anchor.head_sha`. Binding runs twice in the automatic flow, before the gate call and again immediately before the dry run.

### Gate outcomes

Outcomes are filed per gate record that has a `decision_id`, as `gatectl outcome <id> agree|disagree --actor human:<name> --signal human`, once per decision id (`changed: false` is success):

| Gate | Human action | Gate's decision | Outcome filed |
|---|---|---|---|
| post | `accept` of an unedited round | `allow` | `agree` |
| post | `accept` of an edited round, or `reject` | `allow` | `disagree` |
| post | `accept` of an unedited round | `deny` or `escalate` | `disagree` (over-strict, counted only) |
| post | `accept` of an edited round, or `reject` | `deny` or `escalate` | `agree` (a human was needed) |
| approve | `accept --approve` (unedited) | `allow` | `agree` |
| approve | `reject` (unedited) | `allow` | `disagree` |
| approve | `accept --approve` (unedited) | `deny` or `escalate` | `disagree` |
| approve | `reject` (unedited) | `deny` or `escalate` | `agree` |

The approve gate's outcome is filed for unedited rounds only, and only when the human's `accept` carried `--approve` or the human rejected; nothing is filed for an edited round or for `accept` without `--approve`. Nothing is filed for a round that was ever `stale` (stale rejects are about the head, not the decision), re-anchored, completed from an automatic intent, superseded or closed, for `rerun`, or for a record without a `decision_id`. The round's `edited` flag at that time decides. When gatectl is not installed or the call fails, the failure is logged and the human action still proceeds.

## Commands

### Flags

| Command | Flags |
|---|---|
| `poll` | `[--repo <id>] [--no-start]` |
| `list` | `[--state S]... [--repo <id>] [--pr <pr>] [--all] [--limit N]` |
| `show` | `<item id \| round id> [--round N] [--draft] [--no-refresh]` |
| `edit` | `<round id \| item id> [--draft-file <path>\|-] [--base-revision N]` |
| `accept` | `<round id \| item id> [--reanchor] [--dry-run] [--approve] [--override-escalation=<scope>] [--yes] [--expect-plan <sha256>]` |
| `reject` | `<round id \| item id> [--reason-file <path>\|-] [--dry-run] [--yes]` |
| `rerun` | `<item id> [--force] [--dry-run] [--yes]` |
| `resume` | `<round id \| item id> [--prompt-file <path>\|-] [--dry-run] [--yes]` |
| `status` | none |
| `logs` | `<item id \| round id> [--round N] [--run] [--limit N]` |
| `cron` | `install\|uninstall [--schedule "<cron fields>"] [--dry-run]` |
| `export` | `[--log] [--since <time>]` |
| `prune` | `[--older-than <duration>] [--dry-run]` |
| `browse` | `[--focus <item id \| round id>] [--result-file <path>] [--all]` |

Every command takes `--json`, `--config <path>`, `--verbose`, `--quiet`, `--actor`, `--decision-id` (repeatable, at most 16, `^[A-Za-z0-9._:@/-]{1,128}$`) and `--version`. `--hook <name>=<cmd>` (repeatable) is taken by `poll`, `accept`, `reject`, `rerun` and `resume`. `--dry-run` is taken only by the commands that change external state: `accept`, `reject`, `rerun`, `resume`, `cron`, `prune` (not `poll` and not `edit`). `--yes` skips a confirmation that review-watch itself would ask for; it never overrides a refusal. `--expect-plan` requires `--yes` (exit 2 otherwise). A flag given twice exits 2, also once before and once after the command (a global flag counts as given twice there); repeatable flags (`--decision-id`, `--hook`, `--state`) merge across both positions and the `--decision-id` cap applies to the total. `--quiet` together with `--verbose` exits 2. `--version` prints plain text, also with `--json`. Ids: an item id or, where noted, a round id. Every command checks in this order: parse and flag usage (exit 2), config (2), id resolution (10, 21), human-only (13), state preconditions (20), confirmation (13).

### Human actions by state

`reject` and `rerun` act on an item or a round by the table below. An item has at most one non-terminal round (`round_active` enforces it).

| Target | State | `reject` | `rerun` |
|---|---|---|---|
| item | `open`, no round | item `rejected` | creates round 1 (trigger `rerun`) |
| item | `open` or `posted`, latest round terminal | item `rejected` | creates round n+1 |
| item | any, latest round non-terminal | ends that round `rejected`, item `rejected` | 20 `round_active` |
| item | `skipped` (`draft`, `already_reviewed`, `hook_veto`, `author_rule`, `author_external`) | item `rejected` | item `open`, creates a round |
| item | `skipped` (`bot_author`, `bot_unknown`, `own_pr`) | 20 `not_rejectable` | 20 `not_rerunnable` |
| item | `rejected` | `changed: false` | item `open`, creates a round |
| item | `closed`, or PR not open | 20 `item_closed` | 20 `item_closed` |
| round | non-terminal | ends it `rejected` (the item stays `open`; only `rerun` starts another round) | n/a |
| round | terminal | 20 `not_rejectable` | n/a |

A permanent skip is final in both columns: `reject` would otherwise turn it into `rejected`, which `rerun` reopens. `rerun` still runs the round cap (unless `--force`), `pre-round` (exit 11 or 13) and creates the round `queued`; a `stale` latest round becomes `closed` (`superseded`). A side effect of `reject` that fails (the cancel or the job resolve) leaves the round `rejected`, is reported in `warnings` and is retried by `poll`'s finalize.

### `poll`

`review-watch poll [--repo <id>] [--no-start] [--json]`

Runs the cycle in Detection and the poll cycle. Exit 0 or 12. `--json` prints the poll report: `{started_at, finished_at, hosts:[{host, listed, complete, snapshots, snapshots_deferred, error}], discovered, new_items, skipped, out_of_scope, finalized, stale, closed, started, queued, errors:[{host, pr, code, message, details?}], already_running, deadline_hit}`. Every counter is for this cycle: `discovered` (listed candidates in scope), `new_items`, `skipped` (items that became skipped), `out_of_scope`, `finalized`, `stale`, `closed`, `started`, `queued` (rounds left queued). `deadline_hit` is true when `poll.deadline` ended the cycle. With `already_running: true` the counts are zero and `started_at` equals `finished_at`. The undecided results per cause (Skip rules) are printed in the human output of `poll` and `status`; they are not in the `--json` documents.

### `list`

`review-watch list [--state S]... [--repo <id>] [--pr <pr>] [--all] [--limit N] [--json]`

Lists items with their latest round: `{items:[...], truncated}`. `--state S` matches the item state or the latest round's state (either; `open` also matches an item with no round). Order: `drafted`, `escalated`, `posting`, `stale`, `failed`, `running`, `queued`, `open` with no round, `posted`, `rejected`, `closed`, `skipped`; then the latest round's last change, newest first, then item id. `skipped` items appear only with `--all` or `--state skipped`. Default limit 100. Does not contact a host.

### `show`

`review-watch show <item id | round id> [--round N] [--draft] [--no-refresh] [--json]`

Prints the item and the selected round (the latest by default): states, tier and reasons, gate decisions, `auto_blocked_by`, run id and phase, staleness, revisions, failure, attempts, hook records and the commands now possible (`next_actions`). Without `--no-refresh` a `running` or `escalated` round is finalized first (idempotent); a round whose lease is held, whose finalize was deferred (a tool decided nothing) or whose store is busy is printed as stored, with `finalize: busy`. `--draft` finalizes first too (unless `--no-refresh`). `--draft` prints the latest stored draft revision as pr-comment's JSON (untrusted, no envelope, ASCII escapes); history is in `logs`. Does not contact a host except through finalize.

### `edit`

`review-watch edit <round id | item id> [--draft-file <path>|-] [--base-revision N]`

Human-only. Without `--draft-file`, writes the latest revision to a private temporary file (mode 0600 in the state directory, created with `O_CREAT|O_EXCL|O_NOFOLLOW`, ASCII escapes), opens `$VISUAL`, else `$EDITOR` (split with `shlex`, run without a shell; neither set exits 12 `tool_missing` with `details.tool: editor`), reads it back, deletes it, and stores a valid change as a new revision of kind `edit`. Without `--draft-file` and without a TTY it exits 2 `usage` (the editor needs a terminal). A non-zero editor exit stores nothing. An invalid result keeps the private temporary file, prints its path and exits 2 `invalid_draft`. With `--draft-file` the file or stdin is the new draft (stdin on a TTY exits 2). The result must pass `pr-comment draft check -`, keep `draft_id`, `anchor`, `pr` and `schema_version` unchanged and keep `meta` byte-identical to revision 1 (a changed `meta` is refused with `invalid_draft`). At most 50 revisions per round and 8 MiB per revision. `--base-revision` refuses (exit 20 `revision_changed`) when the latest revision is not N. Applies to `drafted` and `stale` rounds only (an `escalated` round has no draft): exit 20 `reason: not_editable` otherwise. The revision is stored under a compare-and-set that bumps the round's `rev`. `edit` has no `--dry-run`. An unchanged draft stores nothing (`changed: false`).

### `accept`

`review-watch accept <round id | item id> [--reanchor] [--dry-run] [--approve] [--override-escalation=<scope>] [--yes] [--expect-plan <sha256>]`

Human-only. Posts the latest revision of the round's draft through pr-comment.

1. The round must be `drafted` (or `stale` with `--reanchor`, or `posting` to finish an interrupted post, see Post intent and recovery); otherwise exit 20 (`not_drafted` with `details.state`, `stale_head`, `retargeted`, `round_busy`, `needs_new_draft`). An `escalated` round exits 20 `not_drafted`.
2. Finalize first if needed. Read the PR live (`forgectl show`); this head check does not apply to a `posting` round (recovery replaces it). A head different from `anchor.head_sha` without `--reanchor` marks the round `stale` and exits 20 `stale_head` (`details.head_sha`); a different base exits 20 `retargeted`. With `--reanchor` on a `drafted` round whose head moved, the round is marked `stale` in the same compare-and-set and the flow proceeds; with the head unchanged `--reanchor` is ignored.
3. Run the dry run of the Post intent and recovery table (`--expected-head`, no `--expected-base`; `--reanchor-to <head>` and `--approve` when requested; actor `human:<name>`). Print the plan with every string that will be posted in full, never truncated (Untrusted text); when the round is `posting` with an `approve` intent, the first line states `approve: yes` and `origin: automatic intent` (also in the `--dry-run --json` result as `approve` and `origin`): findings, moved and unanchored findings with reasons, neutralized text counts, the footer, and `plan_sha256`. `--dry-run` stops here, exit 0. A refused dry run prints only the error envelope.
4. Ask once on a TTY (`Post? [y/N]`); completing an automatic `approve` intent always asks and ignores `--yes` (Post intent and recovery). Without a TTY, without `--yes`, exit 13 `confirmation_required`; nothing is recorded (there is no pending store: the caller re-runs after a human decision). A TUI confirms in its own dialog and passes `--yes`.
5. Mark the round `posting` with its `post_intent` (compare-and-set), run the post call with `--yes --expect-plan <sha>`, store its result (`review_id`, `posted_inline`, `moved`, `already_posted`, `plan_sha256`) and mark `posted`. A `reanchored_draft` in the result is stored as a new revision of kind `reanchor` first.
6. pr-comment's result maps to the round by the table in Post intent and recovery. Among the exits: 11 vetoed and 13 `escalated` (`escalated_by` in the envelope; a human re-runs with `--override-escalation=<scope>`) keep the round `posting`; 20 refusals (`stale_head`, `stale_base` (round `stale`, `retargeted`), `plan_changed`, `auto_approve_disabled`, `not_open`, `self_approval`, `drafts_present`, `pending_review_exists`) return it to `drafted` on the intent's first attempt; 12 failures keep their `landed` and `retry` fields in the envelope. A post whose outcome is unknown leaves the round `posting`.
7. `--approve` passes through only for a `comment` draft (a `request_changes` draft exits 2 `approve_conflicts_event`).
8. After a successful post, file the gate outcomes (Gate outcomes) and fire `post-post`.

Exit codes: 0 posted (or `already_posted`), 2, 10, 11, 12, 13, 20 (`not_drafted`, `stale_head`, `retargeted`, `revision_changed`, `round_active`, `round_busy`, `needs_new_draft`, plus pr-comment's reasons).

### `reject`

`review-watch reject <round id | item id> [--reason-file <path>|-] [--dry-run] [--yes]`

Human-only. Acts by the table in Human actions by state: given an item id it rejects the item (state `rejected`, no automatic round) and ends the item's non-terminal round, if any; given a round id it ends that round only. A live run is canceled with `review-run cancel`; a job in `queued` or `starting` is canceled and a held job is resolved `canceled` (Finalize). A `posting` round without a live holder ends `rejected` with `post_unconfirmed: true`. Confirms on a TTY unless `--yes`. Files the gate outcomes (Gate outcomes). `--reason-file` is stored (untrusted, capped at 1 KiB). Every `reject` is audited.

### `rerun`

`review-watch rerun <item id> [--force] [--dry-run] [--yes]`

Human-only. Creates a round for the item at the PR's current head, by the table in Human actions by state (a `stale` latest round becomes `closed`, `superseded`; a `skipped` or `rejected` item becomes `open`). Exit 20 `round_active` while a round is non-terminal, `not_rerunnable` for a permanent skip, `item_closed` for a closed item or a PR that is not open, and `round_limit` at the cap; exit 11 `vetoed` when a `pre-round` hook vetoes; exit 13 `escalated` when a `pre-round` hook escalates (the round is created `held`). `--force` skips the round cap, marks the round `limit_exempt` (it neither counts toward the daily limit nor waits for it) and is human-only; `pre-round` hooks still run. `rerun` is never refused for the daily limit: the round is created and waits.

### `resume`

`review-watch resume <round id | item id> [--prompt-file <path>|-] [--dry-run] [--yes]`

Human-only. One continuation for every hold and escalation; the result carries `kind: session|pre_run|pre_round`. `resume` never launches; `poll` does.

- A session escalation: calls `review-run resume <run> --prompt-file F --no-wait --json --actor human:<name>`; `--prompt-file` is required (exit 2 `usage` before any call otherwise) and the answer is untrusted and travels in a file. The round returns to `running` and `poll` finalizes it. `resume` never blocks for a session. review-run's `live` (the agent is being answered elsewhere) and `lower_refused` (agent-spawn refused) pass through as exit 20.
- A `pre_run` escalation (no run exists): in one compare-and-set the round stores `launch_override: {actor, at}` (the human actor) and moves `escalated → queued` (`queue_reason: waiting_slot`); a held job is resolved `canceled` first. `poll` launches it like any queued round, adding `--override-escalation` and replacing `--actor auto:review-watch` with the stored actor; the override stays for every launch of that round until a run of it exists, then it is cleared. The resumed launch does not count toward the daily limit; capacity applies.
- A `held` round (a `pre-round` escalation, `kind: pre_round`): re-runs every `pre-round` hook with the override (an escalation counts as allow, design guide 4.4); all allow moves the round to `queue_reason: waiting_slot` and stores nothing else; a veto exits 11 `vetoed` and an unrecognized failure counts as a veto, leaving the round `held` (no skip, no state change; the human can `reject`).
- `--prompt-file` with `pre_run` or `pre_round` exits 2 `usage`. The audit records `override_escalation: true` and the actor.

Exit 20 `not_escalated` for any other round. A run that escalates again stays `escalated`; there is never an automatic resume.

### `status`

`review-watch status [--json]`

Counts per item and round state; `skipped` per reason; `today` (`rounds_started` and the `limit`); rounds waiting (`waiting_slot`, `daily_limit`, `held`, `submit_failed`, `retry_wait`); the last poll (`started_at`, `finished_at`, per host `complete`, error, consecutive failure count and `snapshots_deferred`); out-of-scope requests seen; `unmatched_repo_keys` (the `repos.<id>` keys that matched no seen repo in the last 30 days); and, when gatectl is configured, `gatectl stats --policy <p> --repo <r> --json` for each enabled policy (`recommend`, `upper_bound`, decision and outcome counts), or `gatectl: not_configured`. At most 20 (policy, repo) pairs are read, no new `stats` call starts after 30 s in all, and a pair that could not be read (a failed call, an unreadable answer, no current record, or not reached) has no entry, so an empty array means no stats are available. Does not contact a host.

### `logs`

`review-watch logs <item id | round id> [--round N] [--run] [--limit N]`

Prints the item's events from the `events` table in `state.db` (the per-item mirror of `log.jsonl`, which stays the public export): state changes, gate calls, hook results, errors. `--limit N` (1 to 10000, default 200) returns the newest N events, shown oldest first. A stored event that fails log-record validation is not shown: the human output ends with a line counting them, `--json` does not. With `--run`, passes through `review-run show <run> --no-refresh` for each of the round's runs (sanitized), at most 20 runs; the human output says how many runs were not shown (`--json` has no field for it). Human output only unless `--json`.

### `cron`

`review-watch cron install|uninstall [--schedule "<cron fields>"] [--dry-run] [--json]`

Writes or removes one managed block, following pr-watch's convention. The block is these lines: `# review-watch managed v1`; `PATH=<dirs>`; `XDG_CONFIG_HOME=<dir>` and `XDG_STATE_HOME=<dir>` when those variables are set at install; `<schedule> . '<env_file>' && '<absolute review-watch>' poll --quiet` (the `. '<env_file>' &&` part only with `cron.env_file`); `# review-watch managed end`.

Output `{action, dry_run, changed, replaced, block, warnings}` (install) with `block` a list of lines, and `{action, dry_run, changed, block}` (uninstall). Install is idempotent. `warnings` holds `stray_poll_line` when a poll line exists outside the block (see Stray poll lines). No `crontab` binary exits 12 `tool_missing`.

**Values.**

- The default schedule is `*/5 * * * *`; `cron.schedule` or `--schedule` overrides it. A schedule is five space-separated fields of numbers, `*`, ranges, lists and steps, at most 128 characters; letters are allowed only as three-letter month names (`jan` to `dec`) in the month field and day names (`sun` to `sat`) in the weekday field, in either case. `--schedule` violations exit 2 `usage`; `cron.schedule` violations exit 2 `config_invalid`. (Validation of `cron.schedule` in the config loader itself is looser and is tightened under #6; `cron install` enforces the full grammar.)
- `PATH` is the de-duplicated directories of the resolved absolute `*_cmd[0]` values (a bare name is looked up in the absolute entries of the install-time `PATH`), then `~/.local/bin`, `/usr/local/bin`, `/usr/bin` and `/bin`. `XDG_*` values are copied from the install-time environment when set and non-empty.
- The `review-watch` executable is looked up in the directory of the running interpreter, then in the absolute, non-empty entries of `PATH`; relative and empty entries (`.`, ``, `bin2`) are ignored, so the current directory is never trusted. These directories are trusted: `~/.local/bin` is always added to the cron `PATH` ahead of `/usr/local/bin`, and anything writable in any of these directories runs with the job's privileges.
- The executable path, `cron.env_file` and every `PATH` and `XDG_*` entry must be absolute paths (`cron.env_file` may also start with `~/`, expanded to the home directory). Each is refused (exit 2 `config_invalid`) when it holds a control, format or line-separator character (Unicode categories Cc, Cf, Zl, Zp, so also U+2028, U+0085 and U+202E), is not valid UTF-8, or holds `'`, `%`, `$`, a backtick or a backslash. `PATH` and `XDG_*` values also refuse `"` and leading or trailing whitespace, and a `PATH` directory also refuses `:`. A generated block line over 1000 characters is refused (`config_invalid`). The generated block is parsed back and compared before it is written.

**Reading the crontab.**

- Only exit 1 with `no crontab for <user>` on stderr and empty stdout counts as an empty crontab; any other read failure exits 12 `failed`.
- A reader matches the start line only as the whole line `# review-watch managed v1` and the end line only as the whole line `# review-watch managed end` (each after removing trailing spaces, tabs and carriage returns). Anything else is refused for both commands with exit 2 `usage`, a hint to remove it by hand with `crontab -e` and nothing written: a block without an end line, an end line without a start, a nested start, two blocks, and any other line beginning `# review-watch managed v`. For a version suffix of digits only (for example `v2`) the message says the block is of a different or newer version; for anything else (for example the comment `# review-watch managed vacation`) it says the line starts with the reserved prefix and the comment must be reworded or removed by hand. This refusal of a lookalike comment is deliberate.
- A block whose lines are not the lines this tool writes (for example edited by hand, or holding a job of your own) is refused like a block without an end line (`details.cause` `edited_block`), because install would replace and uninstall delete it.
- An existing block over 16 lines or with a line over 4096 characters is refused as a block problem (`block_too_large`).
- A crontab over 1 MiB, or holding a NUL byte, is refused with exit 12 `failed` and `details.cause` `too_large` or `nul` (the fault is the table, not the arguments). Install also refuses, before writing, a result over 1 MiB (`too_large`), so it never creates a table that later commands would refuse.

**Writing the crontab.**

- Everything outside the block is preserved byte for byte, except two normalizations: a final newline is added when missing, and the header that old Vixie and Debian crontabs print on `crontab -l` is dropped when a write happens. That header is exactly the first three lines `# DO NOT EDIT THIS FILE - edit the master and reinstall.`, `# (<file> installed on <date>)` and `# (Cron version <...>)`, all three or none and only at the top, because `crontab -` adds its own and the table would otherwise grow by three lines per write. When nothing is written (idempotent install, uninstall without a block), nothing changes.
- Install appends the block at the end of the table; a replaced block stays where it is. The `PATH=` and `XDG_*=` lines of the block apply to every later line of the table, so a foreign job below the block sees them, and a foreign `SHELL=` above the block can break the `. '<env_file>' &&` form.
- The table is re-read right before the write and the command exits 12 `failed` (`details.cause` `changed_during_edit`) when it changed. The re-read and the `crontab -` write are two calls: a change made by another process in the window between them is overwritten, because crontab has no compare-and-swap. Run `cron install` and `cron uninstall` one at a time.

**Stray poll lines.** A line outside the block counts as a stray poll line when, after replacing quotes with spaces, some word has the basename `review-watch` (or the words `-m review_watch`) and the first following word that is not an option (the values of `--config`, `--actor`, `--decision-id` and `--hook` are skipped) is `poll`. A commented line is not stray. Known limit: any command word named `review-watch` followed by `poll`, such as `echo review-watch poll`, is flagged. The scan is linear, so a very long foreign line is preserved and checked quickly.

### `export`

`review-watch export [--log] [--since <time>] [--json]`

Prints `audit.jsonl` (or `log.jsonl` with `--log`) records as JSON lines, or one array with `--json`. `--since` takes an RFC 3339 time or a duration.

### `prune`

`review-watch prune [--older-than <duration>] [--dry-run] [--json]`

Deletes an item with its rounds and events only when the item is `closed` (PR merged or closed) and its last change is older than `retention.closed` (default 90 days); an item's last change is the later of its own `updated_at` and its latest round's `updated_at`. For `posted`, `rejected` and `skipped` items older than the retention it deletes draft revision blobs other than revision 1's hash record and keeps the item and round rows, so the request key, the round count for `max_rounds` and a rejection survive. `--older-than` overrides both `retention.closed` and the revision-trim age. It drops `log.jsonl` records and `events` rows of terminal or deleted items older than `retention.log` (default `180d`), rewriting `log.jsonl` through a temp file and a rename while holding the log lock (below); `audit.jsonl` is never pruned. It removes `tmp/` files only when their round is terminal or they are older than 24 hours. Never touches a non-terminal round. Output `{older_than, results:[{item, result, reason}], warnings, dry_run}` with `result` one of `deleted`, `trimmed`, `would_delete`, `would_trim`, `skipped`. Exit 0.

### `browse`

See TUI.

## Exit codes

| Exit | Meaning |
|---|---|
| 0 | success (`poll` cycle completed, also with some errors; `accept` posted or `already_posted`) |
| 1 | internal error |
| 2 | usage (including `usage`, `approve_conflicts_event`, `invalid_draft`, `invalid_record`, `record_too_large` and `config_invalid`) |
| 10 | not found (item, round, revision, draft; `store_missing`) |
| 11 | vetoed (a `pre-round` hook, or pr-comment's or forgectl's veto passed through by `accept`) |
| 12 | failed for a reportable reason (`tool_missing`, `tool_too_old`, `state_unsafe`, `all_hosts_failed`, `lower_contract_mismatch`, `lower_failed`, and the store reasons `store_corrupt`, `store_outdated`, `migration_failed`, `store_busy`, `store_read_only`, `store_disk_full`, `store_io`, `symlink`, `not_owner`, `writable_by_others`, `not_a_directory`, `not_a_file`, `newer_schema`, `inaccessible`, `lease_row_invalid`; the log and audit reasons `hardlinked`, `log_busy`, `log_io`, `log_disk_full`) |
| 13 | needs a human (`confirmation_required` with `human_required` or `confirmation_required`, an escalation of a lower tool or a `pre-round` hook) |
| 20 | refused, with a `reason` |
| 21 | ambiguous id prefix |

Three signal exits are the only codes outside the table: 129 (SIGHUP), 130 (SIGINT) and 143 (SIGTERM). The command unwinds first (so child process groups are stopped), then SIGINT and SIGHUP print one line on stderr and SIGTERM prints nothing. They are exempt from the stdout-envelope rule: no envelope is printed. A failed output stream (closed reader, full disk, closed descriptor) is silent and never changes the exit code.

There are no tool-specific codes above 21. Refusal reasons (exit 20): `not_drafted`, `not_editable`, `not_escalated`, `round_active`, `round_busy`, `round_limit`, `stale_head`, `retargeted`, `revision_changed`, `item_closed`, `needs_new_draft`, `not_rerunnable`, `not_rejectable`, and the reasons passed through from pr-comment (`stale_base`, `plan_changed`, `auto_approve_disabled`, `auto_approve_reanchored`, `not_open`, `self_approval`, `drafts_present`, `pending_review_exists`, `not_resolvable`, `too_large`, `unknown_host`) and from review-run's `resume` (`live`, `lower_refused`), and the store-raised refusals `lease_held`, `lease_lost` and `cas_lost` (see Store error reasons below; commands re-read once and then report a busy round). `human_required` is an exit 13 reason, not an exit 20 refusal. `round_limit` is both a refusal reason and an attention reason; the daily limit is an attention reason only (a round waits for it).

### Store error reasons

The state store raises the reasons below. The `error_reason` enum in `schemas/` lists them.

| Exit | `code` | `reason` | When |
|---|---|---|---|
| 10 | `not_found` | `store_missing` | a read-only command found no state directory or no `state.db` (nothing is created) |
| 12 | `failed` | `store_corrupt` | the file is not a review-watch database: not SQLite, empty or foreign (no review-watch schema version), a missing table, column or index, a damaged ledger, a revision whose bytes do not match its hash |
| 12 | `failed` | `store_outdated` | a read-only command found a store older than the code; it exits until a writing command (such as `poll`) migrates it |
| 12 | `failed` | `migration_failed` | a migration failed and was rolled back completely |
| 12 | `failed` | `store_busy` | another process held the write lock past the busy timeout |
| 12 | `failed` | `store_read_only` | a write was attempted through a read-only open |
| 12 | `failed` | `store_io`, `store_disk_full` | the operating system or SQLite could not read or write the store; a full disk or quota is `store_disk_full` |
| 12 | `state_unsafe` | `symlink`, `not_owner`, `writable_by_others`, `not_a_directory`, `not_a_file`, `inaccessible` | the state root, `tmp/` or `state.db` is unsafe or cannot be reached (`inaccessible` is a permission error); a read-only open also refuses a group or other writable `state.db` |
| 12 | `state_unsafe` | `newer_schema` | the store was written by a newer review-watch; it is never downgraded |
| 20 | `refused` | `lease_held` | a lease (`poll` or a round's) is held by a live holder and has not expired; taking it never waits |
| 20 | `refused` | `lease_lost` | the caller's lease was taken over, released or not renewed within its ttl; the holder stops and writes nothing more |
| 20 | `refused` | `cas_lost` | a round's stored `state` or `rev` is not what the caller read, or the round is terminal; `details`: `round_id`, `state`, `rev`, `terminal` |
| 12 | `failed` | `lease_row_invalid` | a `leases` row is malformed (token, timestamp or holder columns); a finer reason of `store_corrupt`, reported under its own reason |
| 2 | `usage` | `invalid_draft` | a revision is over the bounds; `details.cause` is `revision_limit` (50 per round) or `revision_too_large` (8 MiB) |

`lease_held`, `lease_lost` and `cas_lost` are exit 20 refusals with `code: refused`: a command that meets one re-reads once and then maps it to `round_busy`. The `error_reason` enum lists all four, and `refusal_reason` lists the first three.

The store raises finer reasons for logs and tests (`not_a_database`, `unrecognized_database`, `schema_mismatch`, `bad_version`, `open_failed`, `corrupt`, `no_wal`, `revision_hash_mismatch`); a command reports every one of them as `store_corrupt` (a malformed `leases` row keeps its own reason `lease_row_invalid`, in the table above). `tmp_name_collision` and a closed store are exit 1 `internal`. A read-only command (`list`, `status`, `show`, `logs`) on a missing store, or on a zero-byte `state.db` (a first writer's file before its migration commits), exits 10 `store_missing`; `list` and `status` do not print an empty result instead (an empty answer would hide a wrong state directory), so a first `poll` creates the store. On an older store they exit 12 `store_outdated` until a writing command has migrated it.

## Output by exit code

- `--json` prints at most one document on stdout. Exit 0 prints the command's result object. Any non-zero exit prints only the error envelope (a refused `accept --dry-run` prints no plan; `poll` exit 12 prints no report).
- Errors go to stderr in human mode. Without `--json`, `poll` prints one line per notable event and a summary line.

### Error envelope

`{"error": {"code", "message", "reason", "details", "retry_after", "lower_tool", "lower_code", "lower_reason", "escalated_by", "hook", "landed", "retry", "decision_ids"}}`. `code` is one of `usage`, `config_invalid`, `not_found`, `ambiguous`, `vetoed`, `escalated`, `confirmation_required`, `refused`, `failed`, `tool_missing`, `tool_too_old`, `state_unsafe`, `internal`. Only `code` and `message` are required; `reason` is required when `code` is `refused`. `lower_contract_mismatch` is `code: failed`, `reason: lower_contract_mismatch`, with `lower_tool`. `lower_tool`, `lower_code` and `lower_reason` identify a sibling's failure that passed through (an `accept` that ends in pr-comment's exit 12 is `code: failed`, `reason: lower_failed`, `lower_tool: pr-comment`, `lower_code` set); `escalated_by`, `hook`, `landed` and `retry` are copied from pr-comment's or review-run's envelope unchanged. `details` is an open object (`head_sha`, `key`, `required`, `found`, `install`, `state`, `tool`, `path`, `hosts`).

### Result objects

A **round** carries: `id`, `item`, `n`, `state`, `queue_reason`, `head_sha`, `base_ref`, `tier` (the creation tier until `drafted` when an automatic action is enabled, then the bound tier), `tier_reasons`, `run_id`, `run_ids`, `phase` (review-run's `prefetch`, `code_run`, `session`, `finalize`, or null), `attempt` (launches), `session_launched`, `job_id`, `draft_id`, `revision` (latest, null before `drafted`), `edited`, `reanchored`, `stale_reason`, `stale_head_sha`, `stale_since`, `escalated_since`, `escalation_kind`, `escalations` (the number of escalation episodes), `launch_override` (`{actor, at}` or null), `limit_exempt`, `not_before`, `last_failure`, `failure` (`reason`, `retryable`, `retry_after_s`, `exit_code`, `lower_reason`), `post_gate`, `approve_gate` (gate records, Automatic actions), `auto_blocked_by`, `meta` (the full `meta.review_run` object as stored, validated by review-run's pinned schema; the fields the hard rules read are `verdict`, `severity_counts` including `unspecified`, `coverage.status`, `coverage.skipped`, `code_run.status`, `head_moved` and `session.*`, as named under `meta_signal` and `findings_block_approve`), `post` (the stored pr-comment result: `review_id`, `posted_inline`, `moved`, `already_posted`, `plan_sha256`, `warnings`), `post_intent`, `post_error`, `post_unconfirmed`, `hook_decision_ids`, `reject_reason`, `closed_reason`, `created_at`, `updated_at`, `drafted_at`, `posted_at`. An **item** carries: `id`, `pr`, `pr_id`, `repo`, `instance`, `state`, `skip_reason`, `vetoed_head_sha`, `hook_decision_ids`, `unreachable`, `rounds` (count), `latest_round` (the round object or null), `first_seen_at`, `last_seen_at`, `updated_at`. A **revision** is `{n, kind, sha256, size, author, created_at}`. A **hook record** is `{hook, ts, exit_code, duration_ms, timed_out, decision_ids}`. `next_actions` is a list of `accept`, `accept_reanchor`, `edit`, `reject`, `rerun`, `rerun_force`, `resume`.

Per-command results (shapes in `schemas/cli/`):

| Command | Result |
|---|---|
| `poll` | the poll report |
| `list` | `{items, truncated}` |
| `show` | `{item, round, revisions, hooks, next_actions, finalize}` (`finalize`: `done`, `busy`, `skipped` or null) |
| `edit` | `{round, revision, changed, sha256, size}` |
| `accept` | `{round, post, automatic: false, reanchored, outcomes}`; with `--dry-run` `{dry_run, round, approve, origin, plan, plan_sha256}` (`origin` is `human`, or `automatic_intent` for a `posting` round whose intent is automatic) |
| `reject` | `{target, item, round, run_canceled, job_resolved, job_canceled, outcomes, warnings, dry_run, changed}` (`round` is the non-terminal round that was ended, or null) |
| `rerun` | `{item, round, superseded, reopened, forced, dry_run}` |
| `resume` | `{round, run_id, kind, dry_run}` |
| `status` | `{items, rounds, skipped, today, waiting, last_poll, out_of_scope, unmatched_repo_keys, gatectl}` |
| `logs` | `{item, events, runs}` |
| `cron` | as in `cron` |
| `export` | an audit record, a log record, or an array of either |
| `prune` | `{older_than, results, warnings, dry_run}` |
| `browse` | the result file (TUI) |

## Hooks

Hooks follow design guide section 8: `sh -c` in their own process group, JSON on stdin, `REVIEW_WATCH_HOOK`, `REVIEW_WATCH_ID`, `REVIEW_WATCH_OBJECT_TYPE` in the environment, a 30-second default timeout per hook (configurable; a duration, a bare integer means seconds), no template substitution in commands. `async` is refused on `pre-round` by the config loader. Payloads (`schemas/hooks/<hook>.json`) carry `tool`, `hook`, `object_type`, `object_id`, `repo`, `labels` (`key=value` strings: `rw-item`, `rw-round`, `pr`) and the fields below. `object_type` is `round` (also for a `pre-round` payload and its veto record), `item` (for `post-attention` `round_limit` and `daily_limit`) or `host` (`poll_failed`), with `object_id` and `REVIEW_WATCH_OBJECT_TYPE` and `REVIEW_WATCH_ID` set to match; `daily_limit` uses `object_type: item` with `object_id` the item of the first round it held that day. They never carry PR text, a title, a draft body, a summary or any model text; the optional `text` of a post hook (Notification templates) is built from their fields only. A tool that stores no pending confirmations has no `post-pending`.

The gateway refuses a hook command that names `tmux`, `crontab`, `ssh-add` or `launchctl` in command position (a backslash-newline continuation does not hide one; two backslashes before a newline are a literal backslash, and the next line is a new command). A command word that is a bare variable expansion such as `"$@"` or `$X` is refused too, so an `exec "$@"` wrapper is not accepted.

- **`pre-round`**: runs exactly once per round, at creation, after the scope, skip and cap checks and before the round is queued (a held or waiting round is never re-asked at creation). Payload: `pr`, `item`, `n` (the number the round will get), `head_sha`, `tier`, `tier_reasons`, `trigger` (`first_sight`, `new_request`, `re_request`, `skip_cleared`, `rerun`), `forced`. A hook may veto (exit other than 0 and 13): the item is recorded `skipped` with `skip_reason: hook_veto` and the hook's `decision_id` on the item (`hook_decision_ids`); the veto is logged (`round_not_created`, reason `hook_veto`) and fires no `post-attention`; it is re-asked only when the listed head differs from the vetoed head (`vetoed_head_sha`) or a human runs `rerun` (exit 11 `vetoed`). The veto of an item that already has a round (a re-request) leaves the item as it is, so the vetoed head and the hook's decision ids are remembered per item in the store's `meta` table (key `veto:<item id>`); the memory is cleared when a round is created for the item, when a human runs `rerun`, and in the transaction that moves the item to a terminal state (`closed` with its PR, or `rejected`), and the decision ids go into the `round_not_created` record (`decision_ids`). A hook may escalate (exit 13): the round is created `queued` with `queue_reason: held`, `post-attention` fires (`escalated`, `details.kind: pre_round`), and `poll` never submits a `held` round. A human continues it with `resume <round>`, which re-runs the hook with the override (`resume`). A printed `decision_id` is recorded. A timeout counts as a veto. `pre-round` is not delivered later and has no `event_id`.
- **`post-draft`**: a round reached `drafted`. Payload: `event_id`, `pr`, `item`, `n`, `head_sha`, `draft_id`, `tier`, `verdict`, `severity_counts`, `coverage_status`, `text` (optional; Notification templates). It fires from the `drafted` transition's outbox, whoever finalized; gate decisions are read with `show`.
- **`post-attention`**: something needs a human; one hook with a closed `reason` (Attention reasons). Payload: `event_id`, `pr`, `item`, `n`, `head_sha` (null where there is no round), `reason`, `details` (`kind`, `failure_reason`, `retryable`, `stale_reason`, `host`, `consecutive_failures`, `code`, `waiting`; never text), `text` (optional; Notification templates).
- **`post-post`**: a round reached `posted`. Payload: `event_id`, `pr`, `item`, `n`, `actor`, `decision_ids`, `review_id`, `head_sha`, `automatic`, `reanchored`, `edited`, `text` (optional; Notification templates).
- Post hooks run after the transition committed, in the committing process, synchronously within their timeout unless the entry is `async: true` (then it runs on a worker thread beside the other entries, still supervised by its timeout, and the delivery pass waits for it before it returns); a hook's failure or timeout is logged and never changes the command's exit code. They are delivered at least once through the outbox, deduplicated by `event_id` (`<object id>-<hook>-<n>`, where `n` is a per-(object, hook) counter stored with the outbox row); every post hook carries `event_id`. A failed delivery (a non-zero exit, a timeout, a refusal or output over 32 MiB) is retried by a later pass with exponential backoff (60 s doubling to 1 h) for at most 12 attempts (about seven hours); the row is then marked delivered and dead, and a `hook_delivery_dead` warning is logged. When no hook is configured for an event's hook name, the row is marked delivered without running anything, so a later invocation that has a hook does not see it. An escalation episode is each entry of the round into `escalated` (and each `held` creation), counted per round (`escalations`); a new episode fires `escalated` again. No review-run field is read for it.
- `--hook <name>=<cmd>` adds a hook for one invocation (timeout 30 s, synchronous for post hooks).

### Attention reasons

One table lists every `post-attention` reason with its dedupe key and reset:

| Reason | Dedupe key | Reset | Notes |
|---|---|---|---|
| `escalated` | the round plus its escalation count | a new episode fires again | `details.kind` is `session`, `pre_run` or `pre_round` |
| `stale` | the round | none | |
| `failed` | the round | none | `details.failure_reason` includes `expired` |
| `round_limit` | the item | when a round is created | object type `item` |
| `daily_limit` | the day | the next local day | object type `item` (the item of the first round held that day); `details.waiting` is the number of rounds waiting on the limit |
| `poll_failed` | the host | after a successful cycle | object type `host` |
| `submit_failed` | the blocking code | after a successful launch | a launch is blocked (Run outcomes); `details.code` is the blocking code |
| `post_failed` | the round and `details.code` | none | a post stopped or was interrupted (`posting` with no live holder), or a refusal returned the round to `drafted` in the automatic flow; also fires, with `details.code` set to the warning (`quick_action_ran`, `approved_stale_head` or `audit_failed`), when an automatic post landed with a non-empty `post.warnings`: the review or approval stands on the host and no human read it |

### Notification templates

A notification template turns a post hook's payload into one line (or a few lines) of plain text that a simple notifier can show. The text is built only from the payload's own fields, which are ids, shas, counts, booleans and enum values; it never holds PR text or model text. With no template configured, every payload is exactly what it is without this feature: no `text` field appears (a receiver that validates payloads strictly sees a `text` field only after the user configured a template). The design is D-25 (#47).

- **Config.** `templates` (a Config key, `schemas/config.json`) is a global map from a post hook name (`post-draft`, `post-attention`, `post-post`) to a template string. `pre-round` is refused: it is a decision hook, not a notification. The map is global only: `repos.<id>.templates`, a flag on `templates` and any `REVIEW_WATCH_TEMPLATES` variable (nor a nested `REVIEW_WATCH_TEMPLATES__<HOOK>`) are `config_invalid` (there is nothing stricter or looser about a template, so no per-repo layer is offered). Drop-ins merge per hook name: a later file's template replaces an earlier one's. `config_sha256` covers the map.
- **Template grammar.** A template is 1 to 1024 characters. Literal text may hold any character except one the sanitizer of Untrusted text would mark (control, format, line and paragraph separators, non-ASCII spaces and the listed invisible code points), with two exceptions: a tab and a newline (LF) are allowed. A token is `{{name}}` with no whitespace inside; a template has at most 32 tokens. `name` is one of the fields listed below for that hook. A `{{` that does not start a valid token, an unknown name, a name of another hook, a list field, an object field, more than 32 tokens or a template that is too long or empty is `config_invalid` with `details.key` `templates.<hook>`; the message names the problem, never the template text. A `}}` outside a token is literal. There are no filters, conditionals, loops, defaults, includes, escapes or expressions. Rendering is a single pass: a value is never scanned for tokens.
- **Fields.** Every scalar field of the hook's payload, and the scalar leaves of its one-level objects:

| Hook | Field names |
|---|---|
| `post-draft` | `tool`, `hook`, `object_type`, `object_id`, `event_id`, `repo`, `pr`, `item`, `n`, `head_sha`, `draft_id`, `tier`, `verdict`, `coverage_status`, `severity_counts.blocker`, `severity_counts.major`, `severity_counts.minor`, `severity_counts.nit`, `severity_counts.info`, `severity_counts.unspecified` |
| `post-attention` | `tool`, `hook`, `object_type`, `object_id`, `event_id`, `repo`, `pr`, `item`, `n`, `head_sha`, `reason`, `details.kind`, `details.failure_reason`, `details.retryable`, `details.stale_reason`, `details.host`, `details.consecutive_failures`, `details.code`, `details.waiting` |
| `post-post` | `tool`, `hook`, `object_type`, `object_id`, `event_id`, `repo`, `pr`, `item`, `n`, `head_sha`, `actor`, `review_id`, `automatic`, `reanchored`, `edited` |

- **Values.** A token renders its value after the payload passed the delivery checks (the closed key set; the renderer re-checks the character set of every string value). A string renders as is, an integer in decimal, a boolean as `true` or `false`, and a null (a null object's leaves too) as the empty string. Every string field has a closed grammar whose characters are within `A-Z a-z 0-9 . _ : @ / = + # -`; the renderer checks each value against that set again, so no whitespace, quote, angle bracket, backtick, `$`, `&`, `*`, `[` or `]` can come from a value.
- **Escaping.** None is applied, and none is needed for the payload: the text travels inside the JSON document, whose encoding escapes it. The text is plain text: review-watch does not know the destination's markup, so a receiver that renders Markdown or HTML must treat `text` as plain text (a value can contain `_`, `#` or `+`). The literal parts are the config owner's own text.
- **Output checks.** The rendered text is at most 4096 characters and contains no character the sanitizer would mark other than a tab or a newline. A value outside the character set, a longer text or any error while rendering is a render failure.
- **Delivery.** The text is rendered in the delivery pass, at each delivery attempt, from the stored payload plus its `event_id`, using the config of the delivering process. It is added to the payload as one top-level field, `text` (optional in `schemas/hooks/<hook>.json`: a string of at most 4096 characters, or null), on the stdin of every entry of that hook, `--hook` entries included. It is never put in argv or the environment (there is no `REVIEW_WATCH_TEXT`), never stored (the outbox keeps the payload without it) and never written to `log.jsonl` or `audit.jsonl`. A hook without a template gets no `text` field. Hook commands have no template substitution (the `text` field is the only place a template acts), and `event_id`, the outbox, retries and deduplication are unchanged: two attempts of one event can carry different text when the config changed between them.
- **Fail closed.** A bad template is refused at load, so every command exits 2 `config_invalid` (as for any invalid config); a template is never skipped silently. A render failure never blocks or delays a notification and never counts as a failed delivery: the payload gets the hook's default text below instead, and one `warning` record with code `template_fallback` and key `<hook>:<cause>` (`charset`, `too_long` or `internal`) is logged per event and attempt. If the default text fails too, `text` is null and the warning's cause is `default_failed`.

| Hook | Default text (used only after a render failure) |
|---|---|
| `post-draft` | `review-watch: draft ready on {{pr}} (round {{n}}, tier {{tier}}, verdict {{verdict}})` |
| `post-attention` | `review-watch: attention {{reason}} on {{object_type}} {{object_id}}` |
| `post-post` | `review-watch: review posted on {{pr}} (round {{n}}, {{actor}})` |

## Config

Location and precedence follow design guide section 5 (`~/.config/review-watch/config.yaml`, drop-ins in `config.d/`, flags > `repos.<id>` > environment > global > defaults). Schema: `schemas/config.json`; every key with its default is in `config.example.yaml`. Invalid config fails fast with the key and the problem (exit 2 `config_invalid`, `details.key`), for every command.

How the loader reads files and layers (the contract the tests pin):

- **Files.** A config file or drop-in must be a regular file, owned by the current user and not writable by others; a world-writable file, a file owned by someone else, a FIFO or a device is refused. Group-writable is allowed: a umask of 002 (the Debian and Ubuntu default for a user-private group) makes it the default for files in a home directory, and refusing it would break normal setups. Symlinks are followed and the target is checked (its owner and mode, and its real parent directory, which must not be world-writable unless sticky). The directory checks (owner, not world-writable) apply only to the default location (`~/.config/review-watch` and `config.d`). A file is at most 1 MiB of UTF-8.
- **Drop-ins and `--config`.** Drop-ins are the visible `*.yaml` files in `config.d/` (symlinks followed), read in lexical order after `config.yaml`, at most 256. `--config <file>` reads only that file and skips `config.d/`; an empty path is refused. Problems with a file or directory carry `details.path`; problems with a config key carry `details.key`. A message names the key or path and the problem, never the value.
- **YAML.** Aliases, merge keys (`<<`), duplicate keys, non-string keys, several documents and very deep nesting are refused; a syntax error reports the problem with its line and column, not the source text. Values that cannot be built (an invalid date, an oversized integer) are refused the same way.
- **Merging.** Global lists replace the default or an earlier file's list; `hooks.<name>` lists append across files (an error blames the file that holds the entry); a per-repo `off_limits` and `tiers.sensitive_globs` add to the global list. A per-repo `null` means inherit, except `review.skill: null`, which overrides the global skill with none.
- **Environment layer.** Only `REVIEW_WATCH_<top-level key>` names are read (nesting with `__`); an unknown top-level suffix is ignored by design, so `REVIEW_WATCH_HOOK`, `_ID` and `_OBJECT_TYPE` never collide. A known key that cannot be set from the environment, or an unknown nested key, is `config_invalid`. Names match case-insensitively. An empty string means `null` for the keys that allow `null` (`review.skill`, `cron.env_file`); booleans are `true` or `false`; `jobs.use_jobsctl` also takes `auto`. An environment variable cannot replace a section that the file set to something other than a mapping (that is `config_invalid`).
- **Flags.** Flags are the top layer, above `repos.<id>`: a flag value is validated like a file value and replaces the repo's own value; a flag on a global-only key (`tiers.trusted_authors`, `auto_approve.trusted_author_ids`, `authors`) or on a whole section is refused. A flag on `off_limits` or `tiers.sensitive_globs` sets the global base and a repo's additions still add. Flags that leave `auto_approve.enabled` on without `auto_post.enabled` for any repo are refused, naming the flag.
- **`config_sha256`** is the SHA-256 of the merged global settings after the environment and flags, with the default `me.name` filled in, together with the fields each `repos.<id>` sets (so an explicit `review.skill: null` differs from inheriting); it is not a hash of the file bytes. Adding a config key (the `templates` map, for one) changes the hash once for every config on upgrade; nothing compares stored hashes, so this only shows as a new value in `audit.jsonl` `inputs.config_sha256`.
- **`me.name`.** When unset, the OS username is used; if that is not a valid actor name every command fails with `config_invalid` naming `me.name`.
- **Hook timeouts.** More than 0 and at most 600 seconds: an integer 1 to 600 is seconds, a string is a duration; a zero must be the string `"0"` and is refused. `gate.timeout` is `Ns` (1 to 600, no leading zero) or `Nm` (1 to 10); `poll.deadline` is 5 m to 2 h in `m`, `h` or `s` form (no `ms`).
- **Time zone.** `limits.timezone` needs the system tz database (`tzdata`); an unknown zone is `config_invalid`.

| Key | Default | Notes |
|---|---|---|
| `hosts` | none (required) | a list of host names; a missing or empty value exits 2 |
| `include`, `exclude` | `["**"]`, `[]` | repo-id globs (Path matching); `exclude` wins; global only |
| `me` | `{name: <OS username>}` | only `name` (the actor); the review account is forgectl's (`forgectl whoami`) |
| `max_rounds` | 3 | per PR, across instances; per repo override (free) |
| `max_concurrent` | 2 | rounds with a running session, always; with jobsctl the lower of this and jobsctl's free slots; per repo free |
| `max_attempts` | 2 | launches per round; per repo free |
| `jobs.use_jobsctl` | `auto` | `auto`, `true`, `false` |
| `jobs.queue` | `reviews` | jobsctl queue; review-watch passes `--kill-grace 125s` and `--max-retries 0` |
| `jobs.pass_env` | `[]` | names passed to the review job, through jobsctl's env file or, without jobsctl, from `poll`'s environment; valid variable names only (at most 128 characters), and never a name (matched case-insensitively) that changes what a child loads or runs: `GIT_CONFIG*`, `LD_*`, `DYLD_*`, `PYTHON*`, `BASH_FUNC_*`, `MALLOC_*`, `OPENSSL_*`, `DOTNET_*`, `GIT_TRACE*`, `BASH_ENV`, `ENV`, `IFS`, `SHELLOPTS`, `PS4`, `PROMPT_COMMAND`, `NODE_OPTIONS`, `PERL5OPT`, `PERL5LIB`, `RUBYOPT`, `RUBYLIB`, `JAVA_TOOL_OPTIONS`, `GIT_SSH`, `GIT_SSH_COMMAND`, `GIT_EXEC_PATH`, `GIT_PROXY_COMMAND`, `GIT_DIR`, `GIT_WORK_TREE`, `GCONV_PATH`, `NLSPATH`, `LOCPATH`, `NODE_PATH`, `GLIBC_TUNABLES`, `PERL5DB`, `PERLLIB`, `RUBYGEMS_GEMDEPS`, `CLASSPATH`, `JDK_JAVA_OPTIONS`, `_JAVA_OPTIONS`, `BASH_XTRACEFD`, `GIT_EXTERNAL_DIFF`, `GIT_PAGER`, `GIT_EDITOR`, `GIT_SEQUENCE_EDITOR`, `GIT_TEMPLATE_DIR`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_COMMON_DIR`, `SSLKEYLOGFILE`; names are matched with ASCII-only case folding. The launch-environment names `HOME`, `PATH`, `LANG`, `LC_ALL`, `TZ`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` are always passed to the child, so they are rejected in both modes (with jobsctl too: one rule) (`GIT_ASKPASS`, `SSH_ASKPASS` and token names are allowed); config validation rejects the same names as the gateway, and a refusal message echoes the name ASCII-escaped and cut at 64 characters |
| `review.skill` | `null` | review-run's default skill; per repo override |
| `review.previous` | `true` | pass the PR's newest done review as `--previous` |
| `tiers.lines` | `[50, 300]` | per-repo override may only be lower or equal elementwise |
| `tiers.files` | `[3, 15]` | per-repo override may only be lower or equal elementwise |
| `tiers.sensitive_globs` | `[]` | per-repo values add to the global list |
| `tiers.trusted_authors` | `[]` | logins compared case-insensitively; for the tier they apply only where `author_association` is null; on either host they also let the author start a round (`author_external`); global only; a login can be released and registered by someone else, so remove an entry when the account is retired (Residual risks); `auto_approve.trusted_author_ids` has no such weakness |
| `tiers.allow_forks` | `true` | `false` makes a fork PR tier 3; a per-repo value may only be `false` |
| `off_limits` | the list in Hard rules | per-repo values add to the global list |
| `max_post_tier`, `max_approve_tier` | 1, 0 | per-repo override may only be lower or equal; the approve limit is the lower of the two, and tier 3 is never automatic (a limit of 3 acts as 2) |
| `auto_post.enabled`, `auto_post.policy` | `false`, `review-post` | global (the default for every repo) or per repo |
| `auto_approve.enabled`, `auto_approve.policy` | `false`, `review-approve` | global or per repo; needs `auto_post.enabled` for the same repo; pr-comment needs `allow_auto_approve` too |
| `auto_approve.paths` | `[]` | per repo only; path globs (Path matching), anchored and case-sensitive, every entry must contain a `/`; an automatic approve needs every changed path to match; empty means no automatic approve in that repo |
| `auto_approve.trusted_author_ids` | `[]` | global only; entries are `<host>:<account id>` and compare both parts; an automatic approve needs the PR author's entry here |
| `start.external_authors` | `skip` | `skip` or `review`; `skip` stores a request whose author does not belong as `skipped` (`author_external`); a safety key, global only, never from the environment |
| `authors.<id>` | `{}` | global only, at most 1000 entries; keys are `<host>:<account id>` compared exactly (never a login; the host part must be one of `hosts`, and a non-empty map is refused while any `hosts` entry has a port, since no key can name it); an entry sets at least one of `start`, `auto_post`, `auto_approve`, `max_post_tier`, `max_approve_tier`: `start` only `skip`, `auto_post` and `auto_approve` only `false`, the tiers 0 to 3 and at most the global value; entries only restrict (Skip rules, Hard rules) and never grant trust (that is `auto_approve.trusted_author_ids`); an entry applies as the strictest of the global, repo, flag and author values |
| `gate.timeout` | `60s` | a duration of 1 s to 600 s, passed to `gatectl check --timeout` in whole seconds |
| `limits.rounds_per_day` | `50` | rounds counted per local day at their first launch; `null` is off |
| `limits.timezone` | `null` (local) | an IANA zone name |
| `poll.max_snapshots` | 30 | per host and cycle |
| `poll.recheck_interval` | `1h` | the recheck interval of Snapshot selection and closure checks |
| `poll.deadline` | `20m` | the whole-cycle deadline, 5 m to 2 h |
| `poll.failure_alert_after` | 3 | consecutive failing cycles per host |
| `retention.closed` | `90d` | `prune`; closed items; other items lose old revisions only |
| `retention.log` | `180d` | `prune`; `log.jsonl` records and `events` rows of terminal or deleted items; `audit.jsonl` is never pruned; the daily limit counts from the event log, so keep it longer than a day |
| `cron.schedule`, `cron.env_file` | `*/5 * * * *`, `null` | |
| `forgectl_cmd`, `review_run_cmd`, `pr_comment_cmd`, `gatectl_cmd`, `jobsctl_cmd` | the tool names | binding A; the value is an argv list run without a shell, absolute paths recommended under cron |
| `hooks.<name>` | `{}` | lists of `{cmd, timeout, async}`; `async` is refused on `pre-round` |
| `templates.<hook>` | unset | global only; a template (1 to 1024 characters of literal text and `{{field}}` tokens) for `post-draft`, `post-attention` or `post-post`, rendered at delivery into the optional `text` field of that hook's payload (Notification templates); `pre-round` has none; not from flags or the environment; drop-ins replace per hook name |
| `repos.<id>` | `{}` | keys are canonical repo ids (exact, as forgectl returns them); per-repo overrides of `max_rounds`, `max_attempts`, `max_concurrent`, `tiers` (`lines`, `files`, `sensitive_globs`, `allow_forks`), `max_post_tier`, `max_approve_tier`, `off_limits`, `auto_post`, `auto_approve` (`enabled`, `policy`, `paths`), `review.skill` |

There is no `token_env`: credentials belong to forgectl and the lower tools.

### Config validation

Cross-field checks the config loader makes beyond the schema (ranges are the schema's):

- A per-repo `tiers.lines`, `tiers.files`, `max_post_tier` or `max_approve_tier` that is looser than the global value (elementwise) is invalid; `tiers.lines[0]` and `tiers.files[0]` may not exceed their `[1]`.
- A per-repo `tiers.allow_forks` may only be `false`. `include`, `exclude`, `tiers.trusted_authors`, `auto_approve.trusted_author_ids`, `authors`, `templates` and `start.external_authors` are global only. `off_limits` and `tiers.sensitive_globs` add.
- Per-author entries (`authors.<id>`, `config_invalid` with `details.key` such as `authors.<id>.start`): a key that is not `<host>:<account id>`, a host part not in `hosts`, a non-empty `authors` while a `hosts` entry has a port (`details.key` is `hosts[<i>]`), an empty entry, an unknown entry key, `start` other than `skip`, `auto_post` or `auto_approve` other than `false` (a loosening value names `auto_approve.trusted_author_ids` as the way to trust an author), a null value, a tier above the global `max_post_tier` or `max_approve_tier` (a tier above a repo's own value is valid and has no effect in that repo), and more than 1000 entries are invalid. Drop-ins merge per entry like `repos.<id>`: a later file's field replaces an earlier one's (fields merge one by one, so an empty `{}` entry in a later file changes nothing). `config_sha256` covers the map.
- Templates (`templates.<hook>`, `config_invalid` with `details.key` `templates.<hook>`): a hook other than the three post hooks (`pre-round` included), a value that is not a string, and every refusal of the template grammar (Notification templates: empty, over 1024 characters, more than 32 tokens, an unterminated or unknown token, a refused character) are invalid; the message names the problem and never quotes the template. `config_sha256` covers the map.
- `auto_approve.enabled` without `auto_post.enabled` for the same repo is invalid.
- Every path glob follows the validation rules of Path matching, and every `auto_approve.paths` entry contains a `/`. `gate.timeout` above 600 s is invalid. `poll.deadline` outside 5 m to 2 h is invalid. `async` on a `pre-round` hook is invalid.
- Safety keys (`max_*_tier`, `tiers.*`, `off_limits`, `auto_*`, `gate.*`, `limits.*`, `start.*`) cannot be set from the environment. `max_rounds`, `max_attempts` and `max_concurrent` per repo are free (cost, not safety).
- `repos.<id>` keys that match no seen repo in the last 30 days are listed by `status` (`unmatched_repo_keys`), not refused.

## Environment variables

Scalar config keys read `REVIEW_WATCH_<KEY>` (dashes and nesting joined with `__`, for example `REVIEW_WATCH_POLL__MAX_SNAPSHOTS`), except the safety keys listed in Config validation. Lists, `hooks`, `templates`, `repos`, `authors` and the tool commands cannot be set from the environment. Hook variables: `REVIEW_WATCH_HOOK`, `REVIEW_WATCH_ID`, `REVIEW_WATCH_OBJECT_TYPE`.

## Audit and log

- **`audit.jsonl`** (`schemas/audit.json`; public, append-only, never pruned): one record pair, `attempted` then the outcome sharing an `attempt_id` (`phase: attempted|outcome`), for each external action, and for each call attempt of a `pr-comment` write (an `accept`, a human completion of a `posting` round and every automatic post call, `poll` retries included, each with its own pair; an `attempted` record with no outcome is a call whose result was lost): an `accept` or an automatic post (`auto_post`), every `reject` (a human decision that feeds the track record), a `rerun`, a `resume` (with `override_escalation`), and each `gatectl outcome` filed (`gate_outcome`). Fields: `ts`, `phase`, `actor`, `decision_id` (a list when several), `target` (the canonical `pr`; the round id is in `inputs.round`), `action` (`accept`, `auto_post`, `reject`, `rerun`, `resume`, `gate_outcome`), `inputs` (`head_sha`, `draft_id`, `draft_sha256`, `plan_sha256`, `config_sha256`, `round`, `override_escalation`, `intent_decision_ids`, `actor_source`, `stdin_tty`), `result` (null for `attempted`; for an `accept` or `auto_post` outcome it carries `lower_code` and `lower_reason` when pr-comment failed), `attempt_id`. `poll`, discovery, finalizing and state changes go to the log only. `awkit audit` pairs these records with pr-comment's and forgectl's by target, action and time.
- **`log.jsonl`** (`schemas/log.json`): events `poll_cycle`, `item_state`, `round_state` (with the reason and the round's `tier`), `round_not_created` (reasons `round_limit`, `hook_veto` and `author_rule`), `gate_call`, `hook_result`, `finalize`, `host_failed`, `gate_outcome`, `item_renamed`, `warning`. No text from a host or a model. Records of terminal or deleted items are pruned after `retention.log`.

### Writer contract

Both files are written by one module each (`log`, `audit`) and share these rules.

- **Validated, never repaired.** A record is built from known fields only and every field is checked against the grammar of its schema (enum, pattern, integer range, nullability, array length) before anything is written. A value outside it is refused (`invalid_record`, exit 2) and nothing is written; a pattern or enum field is never sanitized or cut to fit. Free text (`forgectl_version`, `override_escalation`) is sanitized and its length is checked afterwards.
- **Line caps, refuse never truncate.** One `log.jsonl` line is at most 64 KiB and one `audit.jsonl` line at most 16 KiB, newline included, ASCII-escaped. A longer record is refused (`record_too_large`). An `attempted` record is also refused when its line plus 2 KiB would pass the audit cap, so the outcome of an accepted attempt always fits.
- **Lock.** Every `log.jsonl` append takes `log.lock` (an exclusive `flock`) for at most 10 seconds; after that the write fails with `log_busy` (exit 12). The lock is not re-entrant: a writer called while its own process holds the lock waits out the 10 seconds. `audit.jsonl` appends do not take the lock.
- **Durability.** Each `audit.jsonl` append is `fsync`-ed (and the directory when the file is created), so an `attempted` record is on disk before the external action it announces. `log.jsonl` appends are not `fsync`-ed. A failed write is rolled back (`log.jsonl`) or closed with a newline (`audit.jsonl`); a torn last line is never extended.
- **Modes.** The state directory is 0700 and every file is 0600 (a looser mode is tightened; a symlink, a non-regular file such as a FIFO, a foreign owner or a hard-linked file is refused with `state_unsafe`).
- **`ts`.** The clock's UTC time. A `log.jsonl` record is never earlier than the last record when that record is no more than 24 hours ahead of the clock; a last `ts` further ahead is not trusted and the clock is used. `audit.jsonl` is not clamped to the file's last line (`awkit` pairs records by `attempt_id`); an `outcome` is never earlier than its own `attempted`.
- **The outcome is total.** `attempt` is strict: it refuses any invalid field, and the action must not run. `finish` runs after the action happened and never refuses: an invalid `status` is written as `failed`, an invalid nullable result field as `null`, and an invalid non-nullable or unknown field is dropped (the schema has no place to flag the coercion). Only a real write failure (`log_io`, `log_disk_full`) raises, and the attempt stays open so the caller can retry. A `reason` outside the schema's `error_reason` enum is written as `null`. A failed `fsync` after an outcome line reached the disk raises and leaves the attempt open, so a retry can write a second outcome for the same `attempt_id`. Duplicate outcomes are possible and harmless: consumers pair by `attempt_id` and treat the first outcome as authoritative.
- **Decision ids.** An audit record's `decision_id` is a single id or a non-empty list (an empty list is refused with `invalid_record`), while a hook result's `decision_ids` may be empty.
- **Readers.** They read the last 64 MiB, skip torn, oversize, non-object, deeply nested lines and lines holding `NaN` or `Infinity`, and count them as `skipped`.

### Log and audit error reasons

The writers raise the reasons below. The `error_reason` enum in `schemas/` lists them, and an audit outcome's `result.reason` keeps each one.

| Exit | `code` | `reason` | When |
|---|---|---|---|
| 12 | `failed` | `log_busy` | `log.lock` was held past the 10 second wait |
| 12 | `failed` | `log_io`, `log_disk_full` | the operating system could not read or write a log file; a full disk or quota is `log_disk_full` |
| 12 | `state_unsafe` | `hardlinked`, `symlink`, `not_owner`, `not_a_file`, `inaccessible` | a log, audit or lock file (or the state directory) is unsafe |
| 2 | `usage` | `invalid_record` | a record, field or argument is outside its schema grammar |
| 2 | `usage` | `record_too_large` | the encoded record is over the line cap |
| 1 | `internal` | `lock_not_held`, `attempt_finished` | a programmer error (a locked-log handle used after release; a second outcome for one attempt) |

## Files

State directory `~/.local/state/review-watch/` (respecting `XDG_STATE_HOME`): `state.db` (SQLite, WAL, private; tables `items`, `prs` (the listing values stored once per PR), `rounds`, `revisions`, `runs`, `events`, `leases`, `hosts`, `meta` (one-row facts such as the skip rules' trust fingerprint); additive migrations only), `audit.jsonl`, `log.jsonl`, `jobs/` (the empty working directory of every sibling child, and of jobsctl jobs), `log.lock` (the empty lock file: every append to `log.jsonl` opens the file by path and takes an exclusive `flock` on it for the write, and `prune` holds the same lock for its whole rewrite, so no record is lost and no writer keeps an unlinked file), `tmp/` (private files for editing, mode 0700, files 0600 created with `O_CREAT|O_EXCL|O_NOFOLLOW`; `prune` removes them when their round is terminal or they are older than 24 hours). `state_unsafe` is review-run's rule: a state root or `tmp/` that is a symlink, not owned by the user, or group or other writable. The store carries a schema version; a newer one exits 12 `state_unsafe` with a hint, and it never downgrades. A read-only open of a live WAL store may create the `state.db-shm` and `state.db-wal` sidecars; a refused store (newer, foreign or damaged) is left exactly as found.

The stored round keeps the documented round object's fields as columns, with these mappings: `item` is `item_id`; `post` is `post_result`; `post_gate`, `approve_gate` and `auto_blocked_by` live together in `gate_records` (JSON); `meta` is the JSON of `meta.review_run`; `base_ref` is the documented base, and `base_sha` is an extra column for a pinned base commit that is not part of the round object. Log events carry the `level` of `log.jsonl`; hook outbox rows of a host (`poll_failed`) have no item.

## Labels

review-watch has no labels of its own. It passes `rw-item` and `rw-round` to review-run, and those two plus `owner=review-watch` and `pr=<pr>` to jobsctl. No other tool may give those keys meaning.

## TUI

`review-watch browse [--focus <item id | round id>] [--result-file <path>] [--all]`. A Textual TUI over the CLI actions; it needs the `tui` extra (`uv tool install 'review-watch[tui]'`); without it, exit 12 `tool_missing`. Without a TTY it exits 2. It runs as a foreground child of another TUI, takes no lease and refreshes with `list` and `show --no-refresh`.

- **Layout:** the left pane lists items sorted by need (`drafted` and `escalated`, then `posting`, `stale`, `failed`, `running`, `queued`, the rest; `skipped` only with `--all` or the `a` key). The right pane shows the selected round: tier and reasons, verdict, severity counts, the gate decision, `auto_blocked_by`, staleness and the draft's findings by file, all through the sanitizer and rendered as plain text (no markup). Gate decisions, tier, verdict and state are shown in widgets that never hold untrusted text.
- **Keys:** `q` quit, `?` help, `/` filter, `enter` open a finding, `r` refresh, `a` accept (a scrollable dialog shows the `--dry-run` plan with every posted string in full and `plan_sha256`, then runs `accept --yes --expect-plan`; a round that is `posting` with an automatic `approve` intent is the exception: the TUI suspends and runs `accept` on its terminal, which asks itself), `A` accept with `--reanchor`, `e` edit (suspends the TUI and runs `edit`), `x` reject, `R` rerun, `u` resume, `l` logs.
- **Result file:** `--result-file` writes `{"intent": "open|back|done", "selected": ["rw-abcd2345#2"], "done": [{"action", "target", "exit_code"}]}` on exit 0 only (`schemas/cli/browse-result.json`). `intent` is `open` (the parent should open `selected`), `back` (the user left without choosing) or `done` (the user quit after acting). `target` is an item or round id. Actions taken in the TUI are listed in `done`. Without the flag nothing is written. Every action is also a command.

## Consumer notes

- A run is read with `review-run show` (refreshing, so it finalizes finished runs) and `list --label`; review-watch never reads another tool's `state.db` and never imports it.
- review-run's exit 13 has two shapes: an error envelope with `code: escalated` and `hook` (a `pre-run` hook escalation: no run exists) and a run object with `state: escalated` (the session escalated). review-watch tells them apart with `--json`, which every launch passes.
- `meta.review_run` fields other than the closed enums are claims. A model claim never authorizes an action by itself; an enforced gate and the hard rules do, and `verdict` and the severity counts are gate and hard-rule inputs. `risk` can only raise the tier.
- The draft's `body`, finding titles and bodies are untrusted: they reach the host only through pr-comment, which neutralizes them.
- A review posted by hand after review-watch started its round is not detected until the next poll's snapshot; the posted review through pr-comment still succeeds, and the earlier hand review does not cancel the round.

## Upgrades

- The state database migrates forward with additive changes only; an older tool refuses a newer store. A read-only command on an older store exits 12 `store_outdated` until a writing command migrates it (Store error reasons).
- Added `--json` fields are not breaking; a consumer ignores unknown fields. A change to a field's meaning, a removed field, an exit code or a hook payload key is a breaking change and follows the versioning rule in design guide section 13.
- Pinned sibling versions: forgectl and review-run and pr-comment must be the same major and minor as the schemas copied into review-watch's tests; a mismatch exits 12 `tool_too_old` (or `lower_contract_mismatch` when a field is missing). Any patch of the pinned minor is accepted (the patch releases share the schemas), so a version below the pin's patch passes; an older or newer minor, even one that might work, is unsupported and reported as `tool_too_old` (the name means "unsupported version"; `details.required` is `<major>.<minor>.x`). The schemas carry no version field; the pin is by the siblings' repository versions.

## Residual risks

- A prompt-injected review session can steer its own draft; the draft is untrusted, reviewed by a human or an enforced gate before it is posted, and neutralized by pr-comment.
- A gate's `allow` is a decision about the declared input, not proof that the revision was judged; the head is pinned by `--expected-head` and the declared input.
- `forgectl` `ci.state: passing` does not say every expected check registered; `blocked_by` and the hard rules reduce but do not remove that.
- `poll` sees a PR again only while forgectl lists the request as outstanding, so a request that is cleared before the next poll and re-requested within the same interval can look like one request. On GitLab a re-sent request after a comment-only review keeps the state `outstanding` and is not detectable; run `rerun`.
- The human-only checks are advisory against a same-user process that claims `--actor human:<name>`; the audit records `actor_source` and `stdin_tty`.
- A human cancel of a `queued` jobsctl job, or of a run, in the window before review-watch recorded the launch (a crash between `add` and the commit) looks like review-watch's own withdrawal (jobsctl records the same reason for both) and the launch is submitted again. After the round records it the finalize owns the outcome (#23).
- The job record shows a job's `--pass-env` names but not whether they were defined, so a job found by its key after a lost `add` answer is adopted as it stands: if a name was undefined it fails `missing_env` at its start, which is a lost launch (retried), and the next `add` warns and blocks the launch.
- The daily limit is a count of rounds at their first launch, not spend accounting.
- An automatic post publishes model-chosen text that no human read; the sandbox and pr-comment's neutralization are the filters.
- An automatic approve rests on the model's verdict inside the allowlist, the trusted authors and tier 0.
- A login in `tiers.trusted_authors` is not an identity: if the account is renamed or deleted and the login is registered again, the new owner is trusted to start sessions and, on GitLab, to lift `author_untrusted` (tier 3) until the entry is removed; an automatic approve is unaffected, since it needs the account id. A user who wants no such window lists the author in `auto_approve.trusted_author_ids` (`<host>:<account id>`), which also lets the author start a round.
- `pr-comment`'s dedupe key covers sequential retries only: two simultaneous runs of one post can both land. review-watch bounds that window (a lease taker waits 630 s after the last call started and a holder kills its own child when it loses its lease), but a child that outlives its timeout on a host that was suspended can still overlap a later call; the duplicate text is then suppressed by the dedupe marker, a duplicate approval is not.
- An automatic post that lands with `quick_action_ran`, `approved_stale_head` or `audit_failed` stays on the host; review-watch fires `post-attention` and does not revoke it.
- A per-author rule keyed by an account id that is mistyped restricts no one (a wrong host is refused at load, a wrong id cannot be detected); `show` lists `author_rule` where it applies.
- A notification template's `text` is plain text built from ids, shas, counts and enums, but a value can hold `_`, `#` or `+`: a receiver that renders Markdown or HTML must treat `text` as plain text. The literal parts of a template are the config owner's own text.
- `start.external_authors: review` removes the gate on outside authors; with the default `skip` an outside account cannot start sessions without a human `rerun`.

## Platform notes

Linux, WSL and macOS. review-watch needs no tmux and no notifier. Cron has a minimal environment: use `cron install`, which writes `PATH` (and `XDG_CONFIG_HOME` and `XDG_STATE_HOME` when set), and keep the sibling tools' directories on it. Also run `review-run cron install`, so review-run's `reconcile` applies `escalation_ttl` expiry. A review needs bubblewrap and socat on Linux and WSL (review-run's sandbox); review-watch itself runs no sandboxed process. Without jobsctl, `poll` blocks for each start while review-run fetches the PR and runs the optional code run.
