# Pinned review-run contract

Copies of the sibling `review-run` repository's schemas and golden outputs, taken from the
release tag `v0.23.0` (commit `cf38dfe3946fd4a381a6766d27154186c3bf3997`) with
`git show <tag>:<path>`, never from a working tree. They are test data: nothing imports them at
run time.

- `defs.json`, `meta.json`, `cli/{run,show,list,cancel,resume,error}.json`: the schemas of the
  commands review-watch calls (`run --no-wait`, `show`, `list`, `cancel`, `resume --no-wait`)
  and the error envelope. `meta.json` describes `meta.review_run` of a stored draft
  (`show --draft`).
- `golden/`: review-run's own golden outputs (`tests/golden/...` at the tag, produced by its
  tests and validated against these schemas there): one run object per failure and escalation
  reason, the error envelope of every code and reason, `show` and `list` documents. The fake
  must reproduce them from an equivalent scenario.
- `PIN.json`: the tag, the commit, and for each file its source path and SHA-256.

Checks (`tests/test_review_run_pinned.py`): the files match `PIN.json` (an accidental edit fails);
when a sibling checkout is reachable (`../review-run`, `../../review-run` or `REVIEW_RUN_REPO`)
the files also equal the sibling's objects at the pinned tag, and the sibling's newest release
tag is reported when it differs; offline the drift test skips.

To move the pin: re-copy every file from the new tag, regenerate `PIN.json`, update the version
in `tests/fakes_review_run.py` and re-run the fidelity tests. A minor-version change of
review-run is a contract change (interface.md, pinned sibling versions).
