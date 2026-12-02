# review-watch

Run reviews on incoming review requests unattended, as drafts you accept.

review-watch finds the pull requests (GitHub) and merge requests (GitLab) that ask you to review them, runs a review on each through [review-run](https://github.com/agent-workflow-kit/review-run), and holds the result as a draft. You read it, edit it if you like, and `accept` it; accepting posts it through [pr-comment](https://github.com/agent-workflow-kit/pr-comment). Nothing is posted without your acceptance unless you switch on automatic posting, which is off by default and is limited by hard rules (see [Automatic posting](#automatic-posting)).

## Status

Pre-1.0 (0.x). The interface in [`docs/interface.md`](docs/interface.md) is normative: this README summarizes it, and where the two differ, the interface wins. The `live` suite (real hosts, real models) exists and is run by hand only; see [`docs/live-tests.md`](docs/live-tests.md).

## Layer

L3 (workflow). It works fully standalone at a terminal; Linux, WSL and macOS.

## What it does

- Finds the PRs that ask you to review them by name (team-level requests are ignored) on the hosts you list, and records each request as an item. It skips draft PRs, bot-authored PRs, your own PRs, PRs you already reviewed, and PRs whose author is not a member, collaborator or trusted author (unless `start.external_authors: review`). Skipped items are kept with their reason (`draft`, `already_reviewed`, `author_external`, `author_rule` for a per-author rule, `hook_veto` for a `pre-round` veto, and the permanent `bot_author`, `bot_unknown` and `own_pr`), and a human `rerun` starts one, except the permanent skips: `rerun` refuses those with exit 20 `not_rerunnable`.
- Starts a review for each new request through review-run (a jobsctl job, or `review-run run --no-wait` under an internal cap). `poll` never waits for a review.
- Copies each finished review into an editable draft (`edit` keeps revisions), marks it stale when the PR head moves, and posts it through pr-comment when you `accept` (with `--reanchor` for a moved head). Every post shows pr-comment's exact plan first.
- Computes a deterministic risk tier from PR facts; model output can only raise it.
- Bounds the work: at most `max_rounds` reviews per PR (default 3) and `limits.rounds_per_day` reviews started per day (default 50).

## Requirements

| Tool | Needed for | Supported version |
|---|---|---|
| Python | review-watch itself | 3.12 or newer |
| `forgectl` | listing review requests, PR facts, credentials (required) | 0.57.x |
| `review-run` | running the reviews (required) | 0.33.x |
| `pr-comment` | validating drafts and posting (required) | 0.39.x |
| `jobsctl` | the review job queue (optional) | 0.36.x |
| `gatectl` | policies for automatic posting (optional; without it nothing is automatic) | 0.34.x |

Only `forgectl`, `review-run` and `pr-comment` are checked at run time, and review-watch accepts any patch release of the minor listed. An older or newer minor is refused (`tool_too_old`) even if it might work, because the schemas it was tested against are pinned to those minors. A missing or too-old `forgectl` makes `poll` exit 12 (`tool_missing`, naming the tool, or `tool_too_old`). A missing or too-old `review-run` blocks every launch of that cycle. When automatic posting is enabled for a repo, a missing or too-old `pr-comment` blocks every launch of that cycle too (`tool_missing` or `tool_too_old`), and `jobsctl` missing from `PATH` blocks launches when `jobsctl` is in use. In these cases `poll` still discovers, finalizes and gates, and exits 0. `jobsctl` has no version check, and `gatectl` is not checked at all: the listed minors are the releases the tests ran against. On Linux and WSL, review-run needs bubblewrap and socat for its sandbox. Credentials belong to forgectl; review-watch reads none.

## Install

```sh
uv tool install git+https://github.com/agent-workflow-kit/review-watch
```

The terminal browser (`review-watch browse`) is an optional extra that adds [Textual](https://textual.textualize.io/) 3.1 or newer:

```sh
uv tool install 'review-watch[tui]'
# or, with pip:
pip install 'review-watch[tui]'
```

Without a terminal on stdin and stdout, `browse` exits 2 `usage` (checked first); without the extra it exits 12 with `tool_missing`; every other command works.

## Quickstart

1. Log in to your hosts with the sibling tools (for example `forgectl whoami` shows the account review-watch will act as). review-watch takes the review account from forgectl, never from its own config.
2. Write a config. The one required key is `hosts`, a list of host names:

   ```sh
   mkdir -p ~/.config/review-watch
   cp examples/config.minimal.yaml ~/.config/review-watch/config.yaml
   ```

   <!-- check: config -->

   ```yaml
   hosts:
     - git.example.com
   ```

   Every key, with its default, is documented in [`config.example.yaml`](config.example.yaml). A config file must be owned by you and not writable by others.
3. Check your setup. `validate` is read-only: it writes nothing and runs only each sibling's `--version` and `crontab -l`; `--probe` also asks forgectl who it is on each host. A problem that stops `poll` or `accept` ends it with the usual error and a non-zero exit; anything else is a closed-code entry in `warnings` (something configured will not happen) or `notes` (valid, easy to misread) with exit 0:

   ```sh
   review-watch validate --probe --json
   ```

   `--probe` asks at most 50 hosts and takes at most 300 s; `complete` in its result says whether every host was asked. Run before the first `poll`, `validate` legitimately shows a `store_missing` warning and a `cron_block_absent` note and still exits 0.

4. Preview a cycle, then run one. `--no-start` discovers and finalizes but starts nothing:

   ```sh
   review-watch poll --no-start
   review-watch poll
   ```

5. Look at what it found and what is waiting for you. The ids below are placeholders; use the ones `list` prints:

   ```sh
   review-watch status
   review-watch list
   review-watch show rw-abcd2345
   review-watch show rw-abcd2345 --draft
   review-watch logs rw-abcd2345
   ```

6. Read the draft, change it if needed, and post it. `accept --dry-run` prints the plan (every string that would be posted, in full) and posts nothing:

   ```sh
   review-watch edit rw-abcd2345
   review-watch accept rw-abcd2345 --dry-run
   review-watch accept rw-abcd2345
   ```

   If the head moved since the draft was made, `accept` exits 20 `stale_head`. `accept --reanchor` re-anchors the draft to the new head and posts that.

7. Other human actions:

   ```sh
   review-watch reject rw-abcd2345 --reason-file reason.txt
   review-watch rerun rw-abcd2345
   review-watch resume rw-abcd2345 --prompt-file answer.txt
   ```

   `reject` ends the round (and rejects the item). `rerun` creates another round at the PR's current head (`--force` skips the per-PR round cap); it refuses a bot's or your own PR (exit 20 `not_rerunnable`). `resume` answers an escalation: a review session that asked a question needs `--prompt-file`; a held round is released without one. `rerun` and `resume` only change state: `poll` is the only command that launches a review.
8. Approve a review that was posted without its approval. `approve` runs `pr-comment approve` at the head and base the review was posted on, after showing the plan; it never changes the posted review, and only a `comment` review of the item's latest round can be approved (a moved head or base exits 20 `stale_head` or `retargeted`: `rerun` instead):

   ```sh
   review-watch approve rw-abcd2345 --dry-run
   review-watch approve rw-abcd2345
   ```

   A review posted with `accept --approve` is approved already (the command exits 0 with `changed: false`). An approval that was cut short is finished by running the same command again, after the 630-second wait. `approve` files no gate outcome and fires no hook, and `poll` never approves anything on its own.
9. Run `poll` on a schedule (next section).

`accept`, `approve`, `edit`, `reject`, `rerun` and `resume` are human-only: without a terminal they need an explicit `--actor human:<name>`, and the ones that ask for confirmation need `--yes` or a terminal (otherwise exit 13). Every command that prints data takes `--json`. `--dry-run` previews `accept`, `approve`, `reject`, `rerun`, `resume`, `cron` and `prune`.

### Browse

`review-watch browse` is a terminal UI over the same actions: a list of items sorted by need on the left, the selected round (tier and reasons, verdict, severity counts, gate decision, findings by file) on the right. It needs the `tui` extra (see [Install](#install)) and a terminal on stdin and stdout (without one it exits 2 `usage`, before the extra is even looked for).

| Key | Action |
|---|---|
| `q` | quit |
| `?` | help |
| `/` | filter |
| `enter` | open a finding |
| `r` | refresh |
| `s` | show or hide skipped items |
| `o` | open the selected round in the parent (see `--result-file`) |
| `tab` | switch between the list and the findings |
| `a` | accept (a dialog shows the dry-run plan in full first) |
| `A` | accept with `--reanchor` |
| `p` | approve a posted review (a dialog shows the dry-run plan in full first) |
| `e` | edit (suspends the UI and runs `edit`) |
| `x` | reject |
| `R` | rerun |
| `u` | resume |
| `l` | logs |

```sh
review-watch browse
review-watch browse --focus rw-abcd2345
review-watch browse --all --result-file ./browse-result.json
```

`--focus` starts on an item or round, `--all` includes skipped items, and `--result-file` writes `{"intent": "open|back|done", "selected": [...], "done": [...]}` on a normal exit, for a parent program that launched the browser. While an action (or a synchronous hook it triggers) runs, the UI shows a working screen that ignores keys until it ends. Untrusted text is always shown as plain text.

## Run on a schedule

```sh
review-watch cron install --dry-run
review-watch cron install
review-run cron install
```

`cron install` writes one managed block into your crontab and is idempotent; `--dry-run` prints the block without writing it. `cron uninstall` removes it. The default is every five minutes (`--schedule "<five fields>"` or `cron.schedule` overrides it). The block looks like this, with absolute paths filled in from your environment:

<!-- check: cron-block -->

```text
# review-watch managed v1
PATH=/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
*/5 * * * * '/home/you/.local/bin/review-watch' poll --quiet
# review-watch managed end
```

Notes:

- Cron has a minimal environment. The block carries a `PATH` (the directories of your configured sibling tools, then `~/.local/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`) and `XDG_CONFIG_HOME` and `XDG_STATE_HOME` when they are set at install time. Keep the sibling tools on that `PATH`, or set absolute `forgectl_cmd`, `review_run_cmd`, `pr_comment_cmd`, `gatectl_cmd` and `jobsctl_cmd` in the config.
- Tokens that `gh` or `glab` need are not in cron's environment. Set `cron.env_file` to a file (absolute path, or starting with `~/`) that exports them; the cron lines source it before `poll`. It holds secrets and is run as shell: it must be owned by you, mode 0600, and writable by nobody else.
- Run `review-run cron install` too: review-run's `reconcile` applies the expiry of escalated runs.
- Do not hand-edit the block. A block that was edited, nested or lacks its end line is refused, and nothing is written; fix it with `crontab -e`.
- Run `cron install` and `cron uninstall` one at a time: crontab has no compare-and-swap.
- If you wire `poll` into a hook of another program, give that hook at least `poll.deadline` (default 20 minutes) plus 30 minutes. A second `poll` while one runs reports `already_running` and does nothing.

### An early poll from another trigger

`review-watch nudge` asks for a poll sooner than the next cron tick. It records one request in the state store and returns at once: it makes no network call, takes no lease, runs no hook and reads no input, so it is safe to call from any trigger, and any number of calls before the next cycle count as one. The poll itself still runs under cron, with cron's environment and tokens, the poll lease, the deadline and every other bound.

First, turn the second cron line on. With `cron.nudge: true` in the config, `cron install` adds a minute line that runs `poll --if-nudged`. That run does a full cycle only when a request is pending and at least `poll.nudge_gap` (default 2 minutes) has passed since the last full cycle started; otherwise it exits 0 at once and says nothing:

<!-- check: cron-block-nudge -->

```text
# review-watch managed v1
PATH=/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
*/5 * * * * '/home/you/.local/bin/review-watch' poll --quiet
* * * * * '/home/you/.local/bin/review-watch' poll --if-nudged --quiet
# review-watch managed end
```

Then wire a trigger. For [pr-watch](https://github.com/agent-workflow-kit/pr-watch), watch the pull requests you review and call `nudge` from the hooks that mean "look again" (`on-pushed`, `on-retargeted`, `on-merged`, `on-closed`). The default timeout (30 seconds) is plenty, and no env file or token is needed because `nudge` never talks to a host:

<!-- check: pr-watch-hooks -->

```yaml
# ~/.config/pr-watch/config.yaml
hooks:
  on-pushed: [{cmd: "/home/you/.local/bin/review-watch nudge --quiet"}]
  on-retargeted: [{cmd: "/home/you/.local/bin/review-watch nudge --quiet"}]
  on-merged: [{cmd: "/home/you/.local/bin/review-watch nudge --quiet"}]
  on-closed: [{cmd: "/home/you/.local/bin/review-watch nudge --quiet"}]
```

A few things to know:

- The hook runs in pr-watch's clean environment, and `nudge` loads your config, so the hook must see the same `HOME` and `XDG_CONFIG_HOME` as cron (and the same `XDG_STATE_HOME`, if you set one). A different state directory fails visibly with exit 10 `store_missing` (pr-watch logs the exit code); a different config directory fails with `config_invalid` or reads another config.
- The payload on the hook's stdin is never read, and no value from it reaches review-watch.
- The latency is up to one minute plus the gap, not immediate. Nudges add at most one extra cycle per `poll.nudge_gap` (30 an hour with the default), whatever their number; each is an ordinary cycle, so it also counts toward the failed-cycle alerts of a host that keeps failing. Raise `poll.nudge_gap` (1 minute to 1 hour) to trade latency for forge reads.
- Every pr-watch hook holds pr-watch's own poll until its hook pool drains, whatever `async` says (`async: false` only runs the hooks one after another); `nudge` takes well under a second, so that is harmless.
- `review-watch status` shows whether a request is pending. Keep the regular cron line: it is the fallback for every failure.
- Before downgrading review-watch, first set `cron.nudge: false` and run `cron install` with the new binary (this removes the minute line), then delete the `cron.nudge` and `poll.nudge_gap` keys from the config before running the older binary. An older binary refuses unknown config keys (`config_invalid`), which would fail every command, the regular cron poll included.

## Configuration

The config is `~/.config/review-watch/config.yaml` plus drop-ins in `config.d/*.yaml` (`--config <file>` reads only that file). Precedence: flags, then `repos.<id>`, then `REVIEW_WATCH_<KEY>` environment variables, then the global file, then defaults. Unknown keys are refused, and an invalid config fails every command with exit 2 `config_invalid` and the key. A per-repo setting can only be stricter than the global one for the safety keys. The shipped schema is [`schemas/config.json`](schemas/config.json).

The examples in [`examples/`](examples/) are checked by the test suite against that schema and the real loader, so they do not drift:

- [`examples/config.minimal.yaml`](examples/config.minimal.yaml): one host.
- [`examples/config.notifications.yaml`](examples/config.notifications.yaml): hooks and notification templates.
- [`examples/config.auto-post.yaml`](examples/config.auto-post.yaml): automatic posting for one repo.

## Hooks and notifications

Four hooks, run with `sh -c`, the JSON payload on stdin, and a 30 second default timeout:

| Hook | When | Can it decide? |
|---|---|---|
| `pre-round` | before a round is queued | exit 13 escalates (the round is held until `resume`); any other non-zero exit vetoes (the request is skipped as `hook_veto`); a timeout counts as a veto |
| `post-draft` | a draft is ready | no |
| `post-attention` | something needs a human; one hook with a `reason`: `escalated`, `stale`, `failed`, `round_limit`, `daily_limit`, `poll_failed`, `submit_failed`, `post_failed` | no |
| `post-post` | a review was posted | no |

Payloads carry ids, shas, counts and enums, never PR text, titles, draft bodies or model text. Post hooks are delivered at least once: deduplicate by `event_id`. A post hook's failure never changes a command's exit code, and a failed delivery is retried with backoff. The schemas are in [`schemas/hooks/`](schemas/hooks/). A `post-attention` payload looks like this:

<!-- check: hook post-attention -->

```json
{
  "tool": "review-watch",
  "hook": "post-attention",
  "object_type": "round",
  "object_id": "rw-abcd2345#2",
  "repo": "git.example.com/team/service",
  "labels": ["rw-item=rw-abcd2345", "rw-round=2", "pr=git.example.com/team/service#17"],
  "event_id": "rw-abcd2345#2-post-attention-1",
  "pr": "git.example.com/team/service#17",
  "item": "rw-abcd2345",
  "n": 2,
  "head_sha": "0123456789abcdef0123456789abcdef01234567",
  "reason": "stale",
  "details": {
    "kind": null,
    "failure_reason": null,
    "retryable": null,
    "stale_reason": "stale_head",
    "host": null,
    "consecutive_failures": null,
    "code": null,
    "waiting": null
  }
}
```

A `pre-round` payload (it has no `event_id` and is never delivered later):

<!-- check: hook pre-round -->

```json
{
  "tool": "review-watch",
  "hook": "pre-round",
  "object_type": "round",
  "object_id": "rw-abcd2345#2",
  "repo": "git.example.com/team/service",
  "labels": ["rw-item=rw-abcd2345", "rw-round=2", "pr=git.example.com/team/service#17"],
  "pr": "git.example.com/team/service#17",
  "item": "rw-abcd2345",
  "n": 2,
  "head_sha": "0123456789abcdef0123456789abcdef01234567",
  "tier": 3,
  "tier_reasons": ["ci_not_passing"],
  "trigger": "first_sight",
  "forced": false
}
```

### Notification templates

A global `templates.<hook>` entry (`post-draft`, `post-attention` or `post-post`; there is none for `pre-round`) is a line of literal text with `{{field}}` tokens. With one set, every entry of that hook gets an extra `text` field in the JSON on stdin, built only from the payload's own fields. It is plain text: treat it as plain text if your notifier renders Markdown or HTML. Without a template there is no `text` field. The allowed fields are listed in [`docs/interface.md`](docs/interface.md#notification-templates).

This config (also [`examples/config.notifications.yaml`](examples/config.notifications.yaml)) wires the templates to a desktop notifier and holds tier 3 rounds for a human:

<!-- check: config -->

```yaml
hosts:
  - git.example.com

templates:
  post-draft: "review-watch: draft ready on {{pr}} (round {{n}}, tier {{tier}})"
  post-attention: "review-watch: {{reason}} on {{pr}}"
  post-post: "review-watch: review posted on {{pr}} by {{actor}}"

hooks:
  post-draft:
    - cmd: "sh /home/you/.config/review-watch/hooks/notify.sh"
      timeout: 30
  post-attention:
    - cmd: "sh /home/you/.config/review-watch/hooks/notify.sh"
      timeout: 30
  pre-round:
    - cmd: "sh /home/you/.config/review-watch/hooks/pre-round-escalate-tier3.sh"
      timeout: 30
```

Replace `/home/you` with your home directory: a hook command is run by `sh -c`, and the interface does not promise that `~` expands. The two scripts are in [`examples/hooks/`](examples/hooks/): [`notify.sh`](examples/hooks/notify.sh) shows the `text` field with `notify-send` (or prints it to stderr), and [`pre-round-escalate-tier3.sh`](examples/hooks/pre-round-escalate-tier3.sh) exits 13 for tier 3. They are examples: read them before you use them. They need `jq`, and they are exercised by the test suite with a fake `notify-send`.

A hook command may not name `tmux`, `crontab`, `ssh-add` or `launchctl` in command position, and a command word that is a bare variable expansion (`"$@"`, `$X`) is refused. To add a hook for a single call, use `--hook <name>=<cmd>` (`poll`, `accept`, `reject`, `rerun`, `resume`; before or after the command): it runs once, in that call only, synchronously, for the rows that call queued, together with the configured entries:

```sh
review-watch accept rw-abcd2345 --hook post-post='sh /home/you/.config/review-watch/hooks/notify.sh'
```

## Risk tiers

Every round has a tier from 0 to 3, computed from the PR's facts: the larger of the changed-line and changed-file counts against `tiers.lines` and `tiers.files`, sensitive paths, the author's association, CI state, the base branch, forks, and a list of off-limits paths (CI and build definitions, agent and editor configuration, `CODEOWNERS`, secrets and similar; see `off_limits` in [`config.example.yaml`](config.example.yaml)). Any unknown fact is tier 3. The review model's own risk claim can only raise the tier, never lower it. On GitLab, with the defaults, every merge request is tier 3 unless `tiers.trusted_authors` names the author, so GitLab is never automatic by default.

The tier decides two things: the input a gatectl policy sees, and the limits `max_post_tier` (default 1) and `max_approve_tier` (default 0) beyond which an automatic action is not even considered. An automatic action is never allowed at tier 3.

## Automatic posting

Off by default. Turn it on per repo (or globally as the default) with `auto_post.enabled`; `auto_approve.enabled` additionally needs `auto_post.enabled` for the same repo. See [`examples/config.auto-post.yaml`](examples/config.auto-post.yaml):

<!-- check: config -->

```yaml
hosts:
  - git.example.com

max_post_tier: 1
max_approve_tier: 0

repos:
  git.example.com/team/service:
    auto_post:
      enabled: true
      policy: review-post
```

The safety model has three independent layers, and every one must say yes:

1. **Hard rules**, built in, applied before any gate and whatever a gate says. A failing rule leaves the draft for a human, and `show` lists the failing codes in `auto_blocked_by`. Among them: never your own PR or a bot's; CI must be passing on the current head; no off-limits path; the tier within the limit; the review's own signals clean (full coverage, sandbox required, head not moved); the draft never edited or re-anchored; the draft's event must be `comment`. Anything that cannot be checked fails closed.
2. **A gatectl policy**, called through `gatectl check`. Only an *enforced* `allow` with a decision id acts. A policy in `shadow` state never acts: it records what it would have decided so you can judge the policy first. Start there. Your accepts and rejects are filed back to gatectl as outcomes (agree or disagree), and, when the revert detector is on, so are reverts of approved PRs (disagree), which builds the track record; `review-watch status` shows gatectl's recommendation per policy.
3. **pr-comment's own plan check.** The automatic post runs pr-comment's dry run first and then posts with `--expect-plan <sha>`, so what is posted is what was planned, at the head the gate decided on.

Automatic approval is stricter still, and is off unless you also set `auto_approve.enabled`. It needs the PR author's `<host>:<account id>` in the global `auto_approve.trusted_author_ids`, every changed path to match the repo's `auto_approve.paths` (anchored globs, each containing a `/`; empty means never), a review verdict of `approve` with no blocker or major findings, tier 0, and enforced `allow` from both the post and the approve gate.

**pr-comment must allow it too.** An approving action by an automatic actor is refused by pr-comment unless its own config sets `allow_auto_approve: true` for the repo (global or `repos.<id>`; the default is `false`, and it cannot be set from the environment). review-watch adds `--approve` only when both gates are enforced `allow`; with `allow_auto_approve` still `false`, pr-comment's dry run exits 20 (`auto_approve_disabled`), so that automatic post does not happen at all: nothing is posted or approved, the draft waits for you, and one `auto_post_dry_run_failed` warning is logged. If automatic approval never seems to trigger, check this setting first. Set it deliberately, per repo, in pr-comment's config:

```yaml
# ~/.config/pr-comment/config.yaml (pr-comment's file, not review-watch's)
repos:
  git.example.com/team/service:
    allow_auto_approve: true
```

Other things to know:

- An automatic post publishes text that no human read. The sandbox, the hard rules and pr-comment's neutralization are the filters. An automatic post that lands with a warning raises a `post-attention` alert with reason `post_failed`.
- A human `edit` of a draft makes it ineligible for automatic action.
- `poll` and the automatic actors never approve a posted draft; a human runs `review-watch approve rw-abcd2345` (see the approve section above).
- The per-author `authors` rules (keyed `<host>:<account id>`, never a login) can only restrict: never start, never auto-post, never auto-approve, or lower tier limits.
- By default only authors who belong (GitHub `OWNER`, `MEMBER` or `COLLABORATOR`, a GitLab non-fork head, or a login in `tiers.trusted_authors`) start a review automatically; others are kept as skipped and a human `rerun` starts them. `start.external_authors: review` removes that gate.

## Revert detector

Off by default. With `revert.enabled: true`, a full `poll` also looks at merged PRs whose approve gate said `allow` and checks whether a revert PR undid them. When it finds strong evidence it files one `gatectl outcome <decision id> disagree --signal revert` for the decision, so the approve policy's track record counts the miss. gatectl may then drop an enforced approve policy to `shadow` for that repo (announced through gatectl's own `post-state-change` hook); review-watch fires no hook of its own for it. The settings are global only and cannot come from the environment or a flag:

```yaml
revert:
  enabled: true
  window: 14d      # a revert must merge within this time after the reviewed PR
  settle: 1d       # and must have been merged this long before anything is filed
  interval: 6h     # time between two checks of one PR
  max_checks: 3    # PRs checked per poll cycle
```

What counts as evidence, all read live from forgectl in one check: a merged PR titled `Revert "<the PR's title>"` in the same repository and base branch, merged after the original and within the window; its merge commit descends from the original's (`forgectl compare` says `ahead`); and its diff is exactly the inverse of the original's. Titles only select candidates and never prove anything. Nothing is filed for the post gate, for `deny` or `escalate` decisions, or when the gated head is not the head that merged, and every doubt (a failed or cut read, an unparsable diff, a missing gatectl, a revert that was itself reverted) files nothing. Titles and diffs are compared in memory and are never stored, logged or passed to another tool. A revert pushed straight to the base branch is not detected. `show` lists the result as `revert_outcome` on the approve gate record, and `status` counts the watches. See [Revert detector](docs/interface.md#revert-detector).

## State, files and housekeeping

The state directory is `~/.local/state/review-watch/` (`XDG_STATE_HOME` is respected). It must be owned by you and not group or world writable; a symlink or a writable-by-others directory is refused with `state_unsafe`.

| Path | What it is |
|---|---|
| `state.db` | SQLite store: items, rounds, draft revisions, events, leases, outbox, approvals, revert watches |
| `audit.jsonl` | one record pair per state-changing action; never pruned |
| `log.jsonl` | the public event log, pruned by `retention.log` |
| `jobs/` | the empty working directory of every sibling child process |
| `tmp/` | private files for `edit` (mode 0600 in a 0700 directory) |
| `log.lock` | the empty lock file for appends to `log.jsonl` |

```sh
review-watch export --since 7d
review-watch export --log --json
review-watch prune --dry-run
review-watch prune
```

`export` prints `audit.jsonl` (or `log.jsonl` with `--log`) records, validated and ASCII-escaped, and changes nothing. `prune` deletes closed items older than `retention.closed` (default 90 days), trims old draft revisions, drops old log records (`retention.log`, default 180 days), and removes stale temporary files. It never touches an open round, never deletes anything younger than two days, and never prunes the audit file. `review-watch logs <id>` shows one item's events, and `logs <id> --run` adds the review-run records.

## Troubleshooting

Start with `review-watch status` (counts, the last poll, rounds waiting and why) and `review-watch logs <id>`. Every command's failure is an exit code plus, with `--json`, an error envelope with a `code` and often a `reason`.

| Exit | Meaning | Usual cause |
|---|---|---|
| 0 | success | a `poll` cycle completed (possibly with per-PR errors listed) |
| 2 | usage or `config_invalid` | a bad flag or a config key; the message names the key |
| 10 | not found | an unknown item, round or draft; `store_missing` from `prune` or `nudge` before the first `poll` |
| 11 | vetoed | a `pre-round` hook said no, or pr-comment vetoed the post |
| 12 | failed for a reportable reason | `tool_missing` (install the named tool, or the `tui` extra), `tool_too_old` (version outside the supported minor), `state_unsafe`, `all_hosts_failed` |
| 13 | needs a human | no terminal and no `--yes`, a non-human `--actor`, or an escalation |
| 20 | refused, with a `reason` | `stale_head` (use `--reanchor`), `round_active`, `round_limit` (use `rerun --force`), `not_drafted`, `item_closed` |
| 21 | ambiguous id prefix | give more of the id |

The full table and the error reasons are in [`docs/interface.md`](docs/interface.md#exit-codes).

- **Nothing happens on `poll`.** `hosts` must name the hosts to watch, and forgectl must be logged in to them. `poll --no-start` and `status` show what was discovered and why items were skipped (`draft`, `already_reviewed`, `own_pr`, `bot_author`, `author_rule`, `author_external`, `hook_veto`, and others). Skipped items appear in `list` only with `--all`.
- **A review is started but nothing is drafted.** `show <id>` prints the round's state, run id and failure. A round that asked a question is `escalated`: answer with `resume <id> --prompt-file F`.
- **`accept` exits 13.** There is no terminal and no `--yes`. Run it in a terminal, or pass `--yes --actor human:<name>` after reading `--dry-run`.
- **`accept` exits 20 `stale_head`.** The PR moved after the draft. Use `accept --reanchor`, or `rerun`.
- **`approve` exits 20 `not_posted` or `base_ref_unsupported`.** Only the latest round of a posted item, in state `posted`, can be approved. A base branch name outside the plain characters review-watch passes to pr-comment (letters, digits, `.`, `_`, `-`, `/`) is refused: approve that PR with `pr-comment approve` directly.
- **`edit` exits 12 `tool_missing`.** Neither `$VISUAL` nor `$EDITOR` is set. The editor must stay in the foreground: use `code --wait`, not `code`.
- **A cron `poll` cannot find a tool or a login.** Cron's environment is minimal: see [Run on a schedule](#run-on-a-schedule).
- **Rounds wait and never start.** `status` shows `waiting_slot` (capacity), `daily_limit` (the day's `limits.rounds_per_day`), `held` (a `pre-round` escalation: `resume`), `submit_failed` or `retry_wait`.
- **Automatic posting never fires.** Read `auto_blocked_by` in `show`, check the gatectl policy's state (shadow does not act), and for approval check pr-comment's `allow_auto_approve`.

## Security notes

- Hosts, PR titles and bodies, and the review model's output are untrusted. Text from them travels only in files or on stdin, never in argv or the environment, and everything a terminal or the TUI shows is sanitized.
- Hook payloads never hold PR text or model text. A hook command is your own text; do not paste untrusted values into it.
- review-watch never runs a sandboxed process itself: reviews run in review-run's sandbox, and the review account's credentials stay with forgectl.
- The human-only checks (`accept`, `approve`, `edit`, `reject`, `rerun`, `resume`) are advisory against another process of the same user that claims `--actor human:<name>`; the audit records how the actor was determined.
- A login in `tiers.trusted_authors` is not an identity: if an account is renamed or deleted and the login is registered again, the new owner inherits the trust. Prefer `auto_approve.trusted_author_ids` (account ids), and prune the login list.
- The residual risks, such as a prompt-injected review session steering its own draft, are listed in [`docs/interface.md`](docs/interface.md#residual-risks).
- Never put a token, a password or a real host you are not willing to publish into an example or an issue. The examples here use `example.com` names.

## Documentation

- Interface (normative: commands, exit codes, states, hooks, config, files): [`docs/interface.md`](docs/interface.md)
- Design and decisions: [`docs/design.md`](docs/design.md)
- Implementation plan: [`docs/plan.md`](docs/plan.md)
- Live tests (human-run, against a sandbox repository): [`docs/live-tests.md`](docs/live-tests.md)
- Every config key with its default: [`config.example.yaml`](config.example.yaml)
- Schemas for config, hook payloads and `--json` output: [`schemas/`](schemas/)
- System architecture and the tool design guide: [published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md) in [awkit-docs](https://github.com/agent-workflow-kit/awkit-docs)

## License

MIT, see [LICENSE](LICENSE).
