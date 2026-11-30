# Live tests

How a human runs the `live` suite (issue #37): tests against a dedicated sandbox on real hosts, real
sibling tools and, in a few marked tests, a real model session. The suite is deselected by default,
never part of `make verify`, never run in CI, and run only by a person.

The issue stays open until a supervised run has passed on both hosts. This page and the suite are
the code half; the macOS checklist is issue #38 and is not duplicated here.

## Rules

- **A dedicated sandbox only.** Every test names its target in a settings file you write: the host,
  the repo (its last path segment must contain `sandbox`) and the accounts. Nothing is inferred
  from your shell, your git remotes or your forge login.
- **Two keys to start.** `REVIEW_WATCH_LIVE=1` opts in. The settings file path comes from
  `REVIEW_WATCH_LIVE_CONFIG`. `REVIEW_WATCH_LIVE_CONFIRM_REPOS` must list each configured repo as
  `<host>/<owner>/<repo>`: a second statement of the same target. A missing or mismatched key stops
  the whole session before any process starts.
- **Never in CI.** A CI variable (`CI`, `GITHUB_ACTIONS`, `GITLAB_CI`, ...) stops the session.
  `make verify` and `make test` deselect the `live` marker, and `tests/conftest.py` skips a live
  test without `REVIEW_WATCH_LIVE=1` even when `-m live` or `PYTEST_ADDOPTS` selects it.
- **Your state is never touched.** Every child process gets an environment built from scratch: a
  private `HOME` and XDG tree in a temporary directory, a private `TMUX_TMPDIR`, a filtered
  `PATH`, and only the token of the role that child needs. review-watch's state directory is that
  private tree's `review-watch/` directory. The suite never runs `crontab`, `tmux`, `ssh-add` or
  `launchctl` itself (the exec guard in `tests/conftest.py` applies to live tests too), and it
  never installs a cron block: the cron checks stay on the macOS checklist.
- **Spend is capped, and a model credential only exists inside a billed step.** See Budget.
- **Everything created is removed.** See Cleanup.

## Accounts and settings

You need, per host: a sandbox repository where the reviewer account can read, comment and approve,
and a second account (the author) that can push branches and open pull requests there. GitLab
projects work the same way. The author account must be different from the reviewer, because a host
does not let you request a review from yourself. Use tokens with the shortest expiry you can live
with and revoke them afterwards.

Write the settings file outside this repository (it is refused inside it), readable by you only:

```yaml
version: 1
hosts:
  github:                                  # the key must equal the backend; add gitlab the same way
    backend: github
    host: github.com
    repo: your-account/review-watch-sandbox   # the last segment must contain "sandbox"
    login: your-reviewer-login               # the account the reviewer token resolves to
    token_env: RW_LIVE_GITHUB_TOKEN          # names of variables in YOUR shell, never values
    author_login: your-author-login
    author_token_env: RW_LIVE_GITHUB_AUTHOR_TOKEN
budget:
  max_billed_runs: 5       # real model sessions, at most 10
  max_usd: 20              # at most 50
  est_usd_per_run: 4       # your estimate of one headless review; the cap is a count, not an invoice
  max_seconds: 7200        # wall clock for the whole session, at most 4 hours
tools:                     # absolute paths, never inferred from PATH
  forgectl: /home/you/.local/bin/forgectl
  review_run: /home/you/.local/bin/review-run
  pr_comment: /home/you/.local/bin/pr-comment
  jobsctl: /home/you/.local/bin/jobsctl
  gatectl: /home/you/.local/bin/gatectl
  gh: /usr/bin/gh
  glab: /usr/bin/glab
llm_key_env: RW_LIVE_ANTHROPIC_KEY   # optional; without it every billed test skips
```

A host without an entry skips its tests; a tool without an entry skips the tests that need it
(`forgectl` is required). Put the tokens in the environment of the one command that runs the
suite, from your password manager, and keep them out of shell history.

## Running

```sh
REVIEW_WATCH_LIVE=1 \
REVIEW_WATCH_LIVE_CONFIG=/home/you/.config/review-watch-live.yaml \
REVIEW_WATCH_LIVE_CONFIRM_REPOS=github.com/your-account/review-watch-sandbox \
RW_LIVE_GITHUB_TOKEN=... RW_LIVE_GITHUB_AUTHOR_TOKEN=... RW_LIVE_ANTHROPIC_KEY=... \
make live
```

`make live` is `pytest -m live tests/live -rs -v`. Run one test with
`uv run --locked pytest -m live tests/live -k test_name`. Without the opt-in every live test
skips; with it and no settings the session stops with a message naming what is missing. The first
run on a new setup should be supervised: watch the sandbox repository while it runs and check it
afterwards. Tests that look up a host's index (review requests, search) retry for up to 90 seconds
in ten-second steps; a host that is slow beyond that fails the test and is worth rerunning.

A hard stop with `Ctrl-C` runs the finalizers; a `SIGKILL` cannot. Sandbox branches and PRs the
suite creates are named `rw-live-<hex>-...`: after a killed run, close and delete those by hand.

## Budget

- Every step that can start a model session happens inside `LiveWorld.billed_scope(label)`. The
  scope reserves one step first. Over `max_billed_runs`, over `max_usd` (steps times
  `est_usd_per_run`) or past `max_seconds`, the whole session stops (`pytest.exit`, return code 3)
  and the finalizers still run. The summary line `live budget:` names what was used.
- The model credential (`llm_key_env`) is in a child's environment only inside that scope. A test
  that does not use the scope cannot spend: the hook tests (`pre-run` veto and escalation, the
  unknown `--previous`) start no session by construction, and a misconfigured hook would fail at
  the missing credential, not bill.
- Billed tests: `test_a_real_review_is_drafted_validated_and_posted` (one per configured host),
  `test_reject_cancels_a_live_run`, `test_run_no_wait_returns_a_running_run_and_cancel_ends_it`
  and `test_sigterm_during_a_blocking_run_ends_it_143` (one each, on one host). With two hosts
  that is five steps: set `max_billed_runs` to at least that.

## Cleanup

Every PR and branch registers its undo the moment it exists (`tests/live/cleanup.py`): the PR is
closed and the branch deleted, newest first, even when the test failed, and one failing undo never
stops the others. A started review-run run is cancelled in the same way. What could not be removed
is listed at the end of the run under `live cleanup left these for manual removal`. The private
home and state directory are deleted with the test.

## What the suite checks

Each row is one test, run on every configured host unless it says otherwise ("tool" tests need no
host, "one host" tests use the first configured host). The last column names the issue comment the
test answers.

| Test | What it verifies | Answers |
|---|---|---|
| `test_version_is_one_line_tool_x_y_z` | `--version` of review-run, pr-comment, forgectl, jobsctl and gatectl prints one line `<tool> X.Y.Z`, exit 0, at most 4 KiB, not `0.0.0`, the pinned minor (tool) | PR #99 |
| `test_preflight_accepts_the_installed_tools` | `poll --no-start` passes the version preflight against the installed tools | PR #99, PR #92 |
| `test_signals_end_a_read_command_as_128_plus_n_with_no_output` | SIGINT, SIGTERM and SIGHUP end a forgectl read as 130, 143, 129 with no stdout, using a sleeping stub for `gh` and `glab` | PR #11 |
| `test_review_requested_listing_follows_the_request_state` | `prs --review-requested-from me` lists an outstanding request; GitHub stops listing it after a review, GitLab keeps listing a finished one | PR #11 |
| `test_prs_order_is_updated_desc_then_pr_asc` | the real ordering of `prs` | PR #11 |
| `test_no_host_in_scope_gives_empty_listing_and_null_rate_limit` | no host in scope: `hosts_queried` empty, `rate_limit` all null (tool) | PR #11 |
| `test_whoami_lists_every_host_sorted_and_failures_are_partial_results` | `whoami` lists built-in and declared hosts sorted, a failing host is exit 12 with the normal document also with `--host`, an unknown host is exit 20 `unknown_host` | PR #11 |
| `test_missing_config_file_is_config_invalid` | a missing `--config` is `config_invalid`, exit 2, with a `details` object (tool) | PR #11 |
| `test_usage_edges_and_help` | `--timeout 0` and an out-of-range `--updated-since` exit 2, `--help` exits 0 | PR #11 |
| `test_closed_stdout_pipe_is_silent` | a closed stdout pipe causes no traceback | PR #11 |
| `test_hidden_repos_are_not_listed` | `hidden_repos` lists nothing and is complete | PR #11 |
| `test_read_commands_match_the_pinned_schemas_and_ids_are_host_global` | `show`, `snapshot`, `files` against the pinned schemas, `pr_id` grammar and equality across commands and distinctness across PRs, `head.sha`, `base.ref`, the closed state, GitLab MR numbers | PR #79, PR #86, PR #11 |
| `test_a_review_request_becomes_one_open_item_and_a_push_is_not_a_new_instance` | one item per request, a push adds none, a GitLab re-request adds none; the GitHub re-request outcome is reported | CF-2, PR #11 |
| `test_closing_the_pr_closes_the_item_and_starts_nothing` | the closure read closes an item whose PR left the listing, with no round | PR #79, PR #92 |
| `test_dry_run_then_expect_plan_posts_exactly_the_plan_and_a_rerun_is_already_posted` | the real `pr-comment review` post, `--expect-plan` binding, a rerun as `already_posted`, one audit pair per write | PR #101, PR #29 |
| `test_accept_with_approve_posts_and_approves` | `accept --approve` posts and approves on both hosts | PR #101 |
| `test_accept_without_yes_and_without_a_tty_exits_13_and_records_nothing` | no TTY and no `--yes` is exit 13 and nothing is posted | PR #101 |
| `test_a_failing_pager_falls_back_to_printing_the_plan_on_a_tty` | `$PAGER` exiting non-zero prints the plan; the TTY prompt works | PR #101 |
| `test_a_terminated_accept_then_a_rerun_posts_exactly_once` | SIGTERM during the write, then a rerun leaves exactly one post on the host | PR #101 |
| `test_a_stale_head_is_refused_on_the_real_host` | a push after the draft is `stale_head`, exit 20, nothing posted | PR #101 |
| `test_enforced_gate_posts_automatically_through_dry_run_and_expect_plan` | an enforced gate decision leads to the automatic dry run, `--expect-plan` post, the `auto:` actor, the audit pair and the gatectl decision | PR #103 |
| `test_shadow_gate_never_posts_automatically` | a shadow answer never acts and leaves the draft | PR #103 |
| `test_automatic_approve_is_blocked_while_pr_comment_allow_auto_approve_is_false` | `allow_auto_approve` defaults to false: `auto_approve_disabled`, one `auto_post_dry_run_failed` warning, no approval on the host | PR #103 |
| `test_shadow_never_blocks_and_enforced_denies_with_the_documented_exits` | shadow versus enforced exits, one stderr line, decision id grammar and uniqueness, `--timeout` as whole seconds (tool) | gatectl fake |
| `test_outcomes_are_idempotent_and_a_disagree_drops_the_gate_to_shadow` | outcome filing, `changed: false` on a repeat, an automatic `agree` never counts, the automatic drop to shadow, exits 10 and 21 (tool) | gatectl fake, PR #103 |
| `test_a_usage_error_before_reading_stdin_is_a_clean_exit` | gatectl exiting before it reads stdin does not hang the writer (tool) | gatectl fake |
| `test_signals_exit_128_plus_n_with_no_json_and_record_nothing` | SIGTERM, SIGINT, SIGHUP give 143, 130, 129, no JSON, no decision (tool) | gatectl fake |
| `test_a_deadline_answers_escalate_timeout_within_the_budget` | a timeout answers `escalate` and `timeout` within the deadline and the record reserve (tool) | gatectl fake |
| `test_a_locked_state_db_is_a_shadow_failure_and_an_enforced_exit_1` | a held write lock: exit 0 with `error` in shadow, exit 1 enforced (tool) | gatectl fake |
| `test_a_missing_state_db_with_an_audit_history_refuses_to_start_over` | `state_db_missing` (tool) | gatectl fake |
| `test_an_invalid_sibling_policy_adds_the_config_problem_warning` | `config_problem` appears while another policy is invalid (tool) | gatectl fake |
| `test_concurrent_checks_share_one_state_db` | four concurrent checks, four decision ids, stats readable (tool) | gatectl fake |
| `test_a_job_that_exits_13_is_held_and_resolve_ends_it` | `add` auto-starts, exit 13 is `held` with `exit_13`, `resolve --as canceled` is `changed: true` then `false`, `not_held` is exit 20 with `details.status` (tool) | PR #20, #83, #85, #86, #102 |
| `test_cancel_of_a_running_job_is_refused_live_and_force_needs_a_human` | cancel of a running job is exit 20 `live`, `--force` without a human is exit 13 (tool) | PR #83, #86 |
| `test_a_repeated_unique_key_returns_the_live_job_and_show_finds_the_newest` | `created: false` on a live key, `show --unique-key` on a terminal and the newest job (tool) | PR #83 |
| `test_an_undefined_pass_env_warns_and_the_job_fails_missing_env` | `pass_env_undefined` with the variable, then `missing_env` (tool) | PR #20, #83 |
| `test_add_options_review_watch_passes_are_honored` | `--cwd`, `--max-retries 0`, `--kill-grace 125s`, labels, `--actor` (tool) | PR #83 |
| `test_capacity_reports_a_known_queue_and_an_unknown_one` | `capacity --queue` for a known queue with a null cap and an unknown queue (tool) | PR #83 |
| `test_pr_forms_are_canonicalized_by_forgectl` | host, URL and `host/owner/repo#N` forms name one PR | PR #20 |
| `test_previous_run_that_does_not_exist_is_refused_before_any_run` | unknown `--previous` is exit 10, no run, `show --no-refresh` of an unknown run is exit 10 | PR #83 |
| `test_a_pre_run_hook_veto_or_escalation_maps_in_the_round` | a `pre-run` veto is a failed round `pre_run_vetoed`, an escalation is `escalated` with kind `pre_run`, with the real envelopes (inline) | design table, PR #20 |
| `test_a_pre_run_escalation_under_jobsctl_holds_the_job_until_reject_resolves_it` | the held `exit_13` job from a pre-run escalation, resolved by `reject` (one host) | PR #85, #102 |
| `test_run_no_wait_returns_a_running_run_and_cancel_ends_it` | the real `--no-wait` run object, `list` by label pairs and key only, `cancel` (billed, one host) | PR #20, #83, #86 |
| `test_sigterm_during_a_blocking_run_ends_it_143` | exit code and stored state after SIGTERM of a blocking `run` (billed, one host) | PR #20 |
| `test_a_real_review_is_drafted_validated_and_posted` | a real headless review end to end: launch environment, finalize, `pr-comment draft check` on the real draft, accept, one post, `already_posted` on rerun (billed, each host) | PR #83, #85, #92, #101 |
| `test_reject_cancels_a_live_run` | `reject` of a live round cancels the real run through the closer (billed, one host) | PR #102 |
| `test_prune_during_a_real_poll_loses_no_log_record` | three prunes during a real poll lose no record | PR #95 |
| `test_a_live_round_still_accepts_after_prune` | a live round's plan still builds after `prune --older-than 0` | PR #95 |
| `test_edit_with_a_real_vim_stores_a_new_revision` | a real editor on a real TTY stores revision 2 (skips without vim) | PR #96 |
| `test_a_non_blocking_editor_stores_nothing_and_the_message_says_so` | an editor that returns at once stores nothing | PR #96 |
| `test_the_editors_stdout_goes_to_stderr_when_stdout_is_a_pipe` | the editor's stdout goes to stderr when stdout is piped | PR #96 |
| `test_browse_exits_and_restores_the_terminal` | `q` and ctrl+q exit 0, SIGTERM 143, SIGHUP 129, the alternate screen is left (Linux pty) | TUI PR #36 |
| `test_browse_hands_the_terminal_to_a_real_editor_and_takes_it_back` | `e` suspends the TUI for a real editor and restores it (Linux pty, skips without vim) | TUI PR #36 |

## Every issue-comment item, and what covers it

Rows that say "not automated" are not covered by a test, with the reason. Those that need a Mac
or a person at a terminal are for the #38 checklist or the manual steps below.

| Comment | Item | Covered by |
|---|---|---|
| PR #11 forgectl | signals 130, 143, 129 | `test_signals_end_a_read_command_as_128_plus_n_with_no_output` |
| PR #11 forgectl | `review-requested-from` GitHub versus GitLab | `test_review_requested_listing_follows_the_request_state` |
| PR #11 forgectl | `prs` order | `test_prs_order_is_updated_desc_then_pr_asc` |
| PR #11 forgectl | `rate_limit` nulls | `test_no_host_in_scope_gives_empty_listing_and_null_rate_limit` (the all-null half; the one-host half needs a call that makes no host request and is not automated) |
| PR #11 forgectl | `whoami` hosts and partial results | `test_whoami_lists_every_host_sorted_and_failures_are_partial_results` |
| PR #11 forgectl | missing `--config`, real `details.key` | `test_missing_config_file_is_config_invalid` |
| PR #11 forgectl | commands the fake does not model | not automated except the ones review-watch uses (`show`, `snapshot`, `files`, `prs`, `whoami`), covered above |
| PR #11 forgectl | `--timeout` budgets, retries | `test_usage_edges_and_help` for the usage edges; budget exhaustion on a slow host is not automated |
| PR #11 forgectl | `hidden_repos` and archived repos | `test_hidden_repos_are_not_listed`; `hide_archived_repos` is not automated (needs an archived sandbox repo) |
| PR #11 additions | `whoami` failure entry fields, unknown host exit 20 | `test_whoami_lists_every_host_sorted_and_failures_are_partial_results` |
| PR #11 additions | real `files` for a PR with no changes | not automated: a net-empty PR is host specific; manual step 3 |
| PR #11 additions | GitLab `show` and `snapshot` for MR numbers | `test_read_commands_match_the_pinned_schemas_and_ids_are_host_global` on the GitLab host |
| PR #11 additions | `--timeout 0`, out-of-range `--updated-since` | `test_usage_edges_and_help` |
| PR #11 additions | closed pipe, `--help` exit 0 | `test_closed_stdout_pipe_is_silent`, `test_usage_edges_and_help` |
| PR #11 additions | human output sanitizing and the `body` block | not automated: review-watch only reads `--json` |
| PR #20 review-run and jobsctl | `run --no-wait --json` object | `test_run_no_wait_returns_a_running_run_and_cancel_ends_it` |
| PR #20 review-run and jobsctl | launch envelopes `tool_missing`, `no_tmux`, `schema_newer`, `plugin_changed`, `lower_failed` with `retry_after` | not automated: each needs a host or install condition that cannot be produced safely (a rate limit, a newer schema); the pre-run envelopes are covered by `test_a_pre_run_hook_veto_or_escalation_maps_in_the_round` |
| PR #20 review-run and jobsctl | `show` refresh finalizing, `cancel` actions per state | `test_a_real_review_is_drafted_validated_and_posted`, `test_run_no_wait_returns_a_running_run_and_cancel_ends_it`; the escalated-run and no-agent cancel variants are manual steps 1 and 2 |
| PR #20 review-run and jobsctl | `resume`, real refusals `live` and `lower_refused` | not automated: needs a real escalated session; manual step 1 |
| PR #20 review-run and jobsctl | signals during a blocking `run` | `test_sigterm_during_a_blocking_run_ends_it_143` (SIGINT and SIGHUP would cost a session each: manual step 2) |
| PR #20 review-run and jobsctl | `--previous` checks | `test_previous_run_that_does_not_exist_is_refused_before_any_run` (unknown id); "not done" and "other PR" need a finished run: manual step 2 |
| PR #20 review-run and jobsctl | PR canonicalization | `test_pr_forms_are_canonicalized_by_forgectl` |
| PR #20 review-run and jobsctl | `--version`, `--help` text | `test_version_is_one_line_tool_x_y_z`; the help text is not asserted |
| PR #20 review-run and jobsctl | `--prompt-file -` with a closed or TTY stdin | not automated: needs an escalated run; manual step 1 |
| PR #20 review-run and jobsctl | jobsctl `add` triggers a detached pass | `test_a_job_that_exits_13_is_held_and_resolve_ends_it` (the job starts without a second command) |
| PR #20 review-run and jobsctl | jobsctl signals, `tui_missing`, `version_skew`, `needs_human` | `needs_human` by `test_cancel_of_a_running_job_is_refused_live_and_force_needs_a_human`; jobsctl signal exit codes, `tui_missing` and `version_skew` are not automated |
| PR #20 review-run and jobsctl | `output`, `blocked_by`, `effective`, `rank`, cap-0 queue, env-file errors | `test_add_options_review_watch_passes_are_honored` for `effective`; cap-0 queues and unavailable env files are not automated |
| PR #20 review-run and jobsctl | `pass_env_undefined` text | `test_an_undefined_pass_env_warns_and_the_job_fails_missing_env` |
| PR #20 review-run and jobsctl | `unknown_queue`, `cancel_pending`, `not_held` | `not_held` by `test_a_job_that_exits_13_is_held_and_resolve_ends_it`; `unknown_queue` needs `strict_queues` and `cancel_pending` a live runner outliving the wait: not automated |
| PR #79 | real forgectl ids for `prs`, `snapshot`, `show`; `pr_id` host-global | `test_read_commands_match_the_pinned_schemas_and_ids_are_host_global` |
| PR #79 | closure reads, merged and closed states, `retry_after` on `rate_limited` | `test_closing_the_pr_closes_the_item_and_starts_nothing`, the closed state in the read-commands test; merged and `rate_limited` are not automated (a merge is irreversible in the sandbox, a rate limit cannot be forced) |
| PR #83 launch | `jobsctl add` auto-start, warning then cancel race, `missing_env`, cancel of a running job `live` | `test_an_undefined_pass_env_warns_and_the_job_fails_missing_env`, `test_cancel_of_a_running_job_is_refused_live_and_force_needs_a_human` |
| PR #83 launch | `add` exits 1, 2, 10, 11, 13, 20 and their mapping | exit 13 and 20 in the jobsctl tests; `strict_queues` (10) and the `pre-add` hook (11) are not automated |
| PR #83 launch | `show --unique-key`, `--no-output` | `test_a_repeated_unique_key_returns_the_live_job_and_show_finds_the_newest` |
| PR #83 launch | `capacity --queue` | `test_capacity_reports_a_known_queue_and_an_unknown_one` (a global cap is not automated) |
| PR #83 launch | `--pass-env` names from the env file, `HOME` and the logins reaching the job | `test_a_pre_run_escalation_under_jobsctl_holds_the_job_until_reject_resolves_it` (env file), `test_a_real_review_is_drafted_validated_and_posted` (the logins reach the session) |
| PR #83 launch | `--cwd`, `--max-retries 0`, `--kill-grace 125s`, `--actor` | `test_add_options_review_watch_passes_are_honored` |
| PR #83 launch | `run --no-wait --json` shapes for each failure | the pre-run shapes by `test_a_pre_run_hook_veto_or_escalation_maps_in_the_round`; the rest as in PR #20 |
| PR #83 launch | the 30-minute inline kill, the `launch-slot` lease under a long call | not automated: needs a half-hour run and a lease loss; manual step 4 |
| PR #83 launch | `list --label` filters, `--pr --state done` | `test_run_no_wait_returns_a_running_run_and_cancel_ends_it` (label pairs and key only); `--state done` is covered by the end-to-end test's `show` |
| PR #83 launch | `cancel <run> --actor` on a live run | `test_run_no_wait_returns_a_running_run_and_cancel_ends_it`, `test_reject_cancels_a_live_run` |
| PR #83 launch | human `--actor` with `--override-escalation` inside a job without a TTY | not automated: needs an escalated run; manual step 1 |
| PR #83 launch | restricted launch environment against real tools | `test_a_real_review_is_drafted_validated_and_posted` |
| PR #83 launch | `submit_failed` attention reset across processes | not automated: needs a persistent launch failure; manual step 5 |
| PR #85 finalize | `show` refresh finalizing a finished run, including a human-answered one | `test_a_real_review_is_drafted_validated_and_posted` (the human-answered variant: manual step 1) |
| PR #85 finalize | a held `exit_13` job, then `resume` or `--override-escalation` | `test_a_pre_run_escalation_under_jobsctl_holds_the_job_until_reject_resolves_it` (hold and resolve; the resume half is manual step 1) |
| PR #85 finalize | `jobsctl resolve` `changed` and `not_held` | `test_a_job_that_exits_13_is_held_and_resolve_ends_it` |
| PR #85 finalize | a resumed session's job held while running | not automated: needs an escalated session; manual step 1 |
| PR #85 finalize | `show --draft` bytes and `pr-comment draft check -` on a real draft | `test_a_real_review_is_drafted_validated_and_posted` |
| PR #85 finalize | `retry_after_s` against a real rate limit | not automated: a rate limit cannot be forced |
| PR #85 finalize | retention pruning a run mid-round | not automated: needs a 30-day-old run |
| PR #86 | `review-run cancel` answer, `resolve --as canceled`, cancel race exit 20 | `test_run_no_wait_returns_a_running_run_and_cancel_ends_it`, `test_a_job_that_exits_13_is_held_and_resolve_ends_it`; the start-between-show-and-cancel race is not automated |
| PR #86 | forgectl `show` `head.sha` and `base.ref` | `test_read_commands_match_the_pinned_schemas_and_ids_are_host_global` |
| PR #92 poll cycle | `forgectl files` fallback, fresh snapshot path | exercised by every seeded and end-to-end test; the failed-read fallback (tier 3) is not automated (a read failure cannot be forced) |
| PR #92 poll cycle | `refused_not_open`, closure settlement | `test_closing_the_pr_closes_the_item_and_starts_nothing`; the same-cycle refusal race is not automated |
| PR #92 poll cycle | outbox hook relay cancel on lease loss | not automated: needs a lease loss mid-delivery |
| PR #92 poll cycle | `--version` preflight | `test_version_is_one_line_tool_x_y_z`, `test_preflight_accepts_the_installed_tools` |
| PR #93 templates | how a real notifier consumes `text` | not automated: needs your notifier; manual step 6 |
| PR #95 prune | `prune` during a real poll | `test_prune_during_a_real_poll_loses_no_log_record` |
| PR #95 prune | accept after a prune of an older sibling round | `test_a_live_round_still_accepts_after_prune` covers the live round; the sibling-round variant needs a second drafted round: manual step 7 |
| PR #95 prune | `tmp/` cleanup ownership and `O_NOFOLLOW` on macOS | not automated: the macOS checklist (#38) |
| PR #96 edit | real editors, TTY handoff, stdout redirect | `test_edit_with_a_real_vim_stores_a_new_revision`, `test_a_non_blocking_editor_stores_nothing_and_the_message_says_so`, `test_the_editors_stdout_goes_to_stderr_when_stdout_is_a_pipe`; nano and `code --wait` need an interactive session: manual step 8 |
| gatectl fake | deadline and timeout semantics, worst case against `gate.timeout` plus 30 s | `test_a_deadline_answers_escalate_timeout_within_the_budget` |
| gatectl fake | signals | `test_signals_exit_128_plus_n_with_no_json_and_record_nothing` |
| gatectl fake | `state.db` locking, `state_db_missing` | `test_a_locked_state_db_is_a_shadow_failure_and_an_enforced_exit_1`, `test_a_missing_state_db_with_an_audit_history_refuses_to_start_over` |
| gatectl fake | config and state discovery from `HOME` and XDG, policy evaluation | every gatectl test runs only on the private home's config |
| gatectl fake | decision id grammar | `test_shadow_never_blocks_and_enforced_denies_with_the_documented_exits` |
| gatectl fake | detached post-decision hooks and descriptors | not automated: needs a configured hook; manual step 9 |
| gatectl fake | stderr formats for exits 1, 2, 11, 13 | exits 2 and 11 in `test_shadow_never_blocks_and_enforced_denies_with_the_documented_exits`; exits 1 in the state database tests; exit 13 is not asserted |
| gatectl fake | automatic drop to shadow, `--actor` rules, prefix ambiguity | `test_outcomes_are_idempotent_and_a_disagree_drops_the_gate_to_shadow` |
| gatectl fake | a gatectl that exits before reading stdin | `test_a_usage_error_before_reading_stdin_is_a_clean_exit` (gatectl alone; the review-watch `gate_error` mapping is covered by the fakes) |
| gatectl fake | agent and script checks with claude-session, slot and rate limits | script checks by the deadline test; agent checks and `busy`, `budget_exhausted` are not automated (they bill a session; manual step 10) |
| gatectl fake | `config_problem` warning | `test_an_invalid_sibling_policy_adds_the_config_problem_warning` |
| gatectl fake | `stats` fingerprint, `current`, `--since`; concurrent checks | `test_concurrent_checks_share_one_state_db` (`stats` reads; the fingerprint and `--since` are not asserted) |
| PR #99 | `--version` format and the `0.0.0` fallback | `test_version_is_one_line_tool_x_y_z` |
| PR #101 accept | a real `pr-comment review` post, rerun as `already_posted` | `test_dry_run_then_expect_plan_posts_exactly_the_plan_and_a_rerun_is_already_posted` |
| PR #101 accept | GitLab `outcome_partial` with `--approve` | not automated: needs the host to refuse the state step after the note landed; manual step 11 |
| PR #101 accept | SIGTERM forwarding, the 10 s grace, no orphan | `test_a_terminated_accept_then_a_rerun_posts_exactly_once` |
| PR #101 accept | `$PAGER` on a TTY | `test_a_failing_pager_falls_back_to_printing_the_plan_on_a_tty` |
| PR #101 accept | the approve-completion TTY prompt, `--yes` without a TTY | `--yes` and no-TTY exit 13 by `test_accept_without_yes_and_without_a_tty_exits_13_and_records_nothing`; the approve-completion prompt needs an automatic approve intent left `posting`: manual step 12 |
| PR #102 reject and resume | real `resume --no-wait` answer through a 0600 file | not automated: needs a real escalated session; manual step 1 |
| PR #102 reject and resume | `resolve --as canceled` on a held job, `not_held` handling | `test_a_job_that_exits_13_is_held_and_resolve_ends_it`, `test_a_pre_run_escalation_under_jobsctl_holds_the_job_until_reject_resolves_it` |
| PR #102 reject and resume | `reject` cancels a live job and run through the closer | `test_reject_cancels_a_live_run` |
| PR #103 auto post | dry run, `--expect-plan`, decision ids, `auto:` actor guard, `allow_auto_approve` | `test_enforced_gate_posts_automatically_through_dry_run_and_expect_plan`, `test_automatic_approve_is_blocked_while_pr_comment_allow_auto_approve_is_false` (the post-then-approve decision id order needs `allow_auto_approve: true` in pr-comment's config: manual step 13) |
| PR #103 auto post | gatectl live: enforced versus shadow, outcome filing, `changed: false` | `test_shadow_gate_never_posts_automatically`, `test_outcomes_are_idempotent_and_a_disagree_drops_the_gate_to_shadow` |
| TUI PR #36 | suspend and resume, SIGTERM 143, SIGHUP 129, ctrl+q, on macOS iTerm and Terminal | not automated: the macOS checklist (#38); the Linux pty half is `test_browse_exits_and_restores_the_terminal` and `test_browse_hands_the_terminal_to_a_real_editor_and_takes_it_back` |

## Manual steps for what the suite does not automate

Run these once per release candidate, supervised, and note the result on #37.

1. A real session escalation: run `review-run run <pr> --mode headless` on a sandbox PR with a
   skill that asks a question, then `review-watch resume <round> --prompt-file <file>`; also the
   human-answered finalize, `resume` refusals `live` and `lower_refused`, `--prompt-file -` with a
   closed stdin, and `--override-escalation` inside a jobsctl job.
2. `review-run run` with `--previous` pointing at a run that is not done and at another PR's run;
   SIGINT and SIGHUP during a blocking `run`; `cancel` of an escalated run and of a run with no agent.
3. `forgectl files` on a PR whose net diff is empty (push a commit, then revert it).
4. A 30-minute inline launch and a lease loss during it.
5. A persistent `submit_failed` across two processes.
6. Your notifier as a `post-attention` hook with a `templates` entry: it should use `text`, and
   treat `null` as the default text.
7. Reject a drafted round, `rerun`, let the second round draft, `prune --older-than 0`, then
   `accept` the second round.
8. `EDITOR='code --wait'` and `EDITOR=nano` on `review-watch edit`.
9. A gatectl `post-decision` hook that detaches and closes its descriptors.
10. A gatectl agent check (claude-session): `busy` and `budget_exhausted`.
11. GitLab `accept --approve` with approval blocked after the note: expect `outcome_partial`.
12. An automatic approve intent left `posting`, then `accept` on a terminal: the prompt appears and
    `--yes` is ignored.
13. pr-comment's `allow_auto_approve: true` for the sandbox, then an automatic post then approve:
    check that the post decision id comes first and the approve id second in pr-comment's audit.

## First supervised run

The suite was written against the interfaces and the siblings' sources and has never been run
against a host: the agent that wrote it is not allowed to run it. Until a supervised run records otherwise, treat these as unverified
assumptions in the harness; each fails loudly rather than writing elsewhere:

- `gh api` and `glab api` take `--hostname`, `-X`, `--input -` and `-H`, and print the JSON body.
- A GitLab MR can be given `reviewer_ids` at creation, and approving it finishes the request.
- GitHub's `DELETE` then `POST` of `requested_reviewers` is a re-request; GitLab's `PUT` of the
  same `reviewer_ids` is one.
- `gatectl set <policy> enforced` asks a yes/no question on a TTY that `y` answers.
- review-run reads `hooks.pre-run` from `$XDG_CONFIG_HOME/review-run/config.yaml`, jobsctl reads
  `env_file` from its own config, and a `cmd` of `exit 11` or `exit 13` is run by a shell.
- Text and key names asserted from the interfaces (an `unchanged` message from `edit`, the
  `Post?` prompt, the alternate-screen sequences of Textual) may differ in detail.
