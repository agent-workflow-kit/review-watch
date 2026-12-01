# Pinned forgectl contract

Copies of the sibling `forgectl` repository's schemas and golden outputs, taken from the
release tag `v0.56.2` (commit `d7746e8d0d702f07c068a4cab9782614a02f6e8f`) with
`git show <tag>:<path>`, never from a working tree. They are test data: nothing imports them at
run time.

- `defs.json`, `cli/{prs,show,snapshot,files,whoami,diff,compare,error}.json`: the schemas of the
  commands review-watch calls (`prs`, `show`, `snapshot`, `files`, `whoami` and, for the revert
  detector, `diff` and `compare`) and the error envelope.
- `golden/`: real forgectl outputs (`tests/golden/...` at the tag, GitHub and GitLab) that the
  fake must reproduce from an equivalent scenario.
- `PIN.json`: the tag, the commit, and for each file its source path and SHA-256.

Checks (`tests/test_forgectl_pinned.py`): the files match `PIN.json` (an accidental edit fails);
when a sibling checkout is reachable (`../forgectl`, `../../forgectl` or `FORGECTL_REPO`) the
files also equal the sibling's objects at the pinned tag, and the sibling's newest release
tag is reported when it differs; offline the drift test skips.

To move the pin: re-copy every file from the new tag, regenerate `PIN.json`, update the version
in `tests/fakes_forgectl.py` and re-run the fidelity tests. A minor-version change of forgectl
is a contract change (interface.md, pinned sibling versions).
