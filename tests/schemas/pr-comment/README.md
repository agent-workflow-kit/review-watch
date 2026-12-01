# Pinned pr-comment contract

Copies of the sibling `pr-comment` repository's schemas and golden outputs, taken from the
release tag `v0.39.1` (commit `80b83ab33c7580ab8ece2305cc3df5bae7b3b780`) with
`git show <tag>:<path>`, never from a working tree. They are test data: nothing imports them at
run time.

- `defs.json`, `review-draft.json`, `cli/{review,approve,draft-check,error}.json`: the schemas of the
  commands review-watch runs (`review`, `approve`, `draft check`), the review draft and the error
  envelope.
- `golden/`: pr-comment's own outputs (`tests/golden/...` at the tag): the `review` and `approve` results, their dry
  runs, `draft check` results, the draft rule errors and one envelope per exit code. Volatile
  fields are scrubbed in them (`<plan>`, `<key>`); the fake must reproduce them from an
  equivalent scenario.
- `PIN.json`: the tag, the commit, and for each file its source path and SHA-256.

Checks (`tests/test_pr_comment_pinned.py`): the files match `PIN.json` (an accidental edit fails);
when a sibling checkout is reachable (`../pr-comment`, `../../pr-comment` or `PR_COMMENT_REPO`) the
files also equal the sibling's objects at the pinned tag; offline the drift test skips.

To move the pin: re-copy every file from the new tag, regenerate `PIN.json`, update the version in
`tests/fakes_pr_comment.py` and re-run the fidelity tests. A minor-version change of pr-comment is a
contract change (interface.md, pinned sibling versions).
