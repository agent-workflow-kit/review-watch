# Pinned gatectl contract

Copies of the sibling `gatectl` repository's schemas and golden outputs, taken from the release
tag `v0.34.0` (commit `3799f062b0743cb4aa8d10a5457235e136570410`) with `git show <tag>:<path>`,
never from a working tree. They are test data: nothing imports them at run time.

- `defs.json`, `cli/{check,outcome,stats,error}.json`: the schemas of the three commands
  review-watch runs (`check`, `outcome`, `stats`) and the error envelope.
- `golden/`: gatectl's own outputs (`tests/golden/...` at the tag): the `check` results (a shadow
  allow, an enforced deny, a shadow failure, `off`, `not_applicable`), `outcome`, `stats` and two
  error envelopes. The fake must reproduce them from an equivalent scenario (the whole document, but `input_sha256`, whose input is not part of the golden).
- `PIN.json`: the tag, the commit, and for each file its source path and SHA-256.

Checks (`tests/test_gatectl_pinned.py`): the files match `PIN.json` (an accidental edit fails);
when a sibling checkout is reachable (`../gatectl`, `../../gatectl` or `GATECTL_REPO`) the files
also equal the sibling's objects at the pinned tag; offline the drift test skips.

To move the pin: re-copy every file from the new tag, regenerate `PIN.json`, update the version in
`tests/fakes_gatectl.py` and re-run the fidelity tests.
