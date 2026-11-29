# Pinned jobsctl contract

Copies of the sibling `jobsctl` repository's schemas and golden outputs, taken from the release
tag `v0.36.2` (commit `0be3f6355fd669cdad3329d0c61e30d77e1f38e3`) with
`git show <tag>:<path>`, never from a working tree. They are test data: nothing imports them at
run time.

- `defs.json`, `cli/{add,show,cancel,capacity,change,error,list}.json`: the schemas of the
  commands review-watch calls (`add`, `show`, `cancel`, `resolve` (which prints `change.json`)
  and `capacity`) and the error envelope.
- `golden/`: jobsctl's own golden outputs (`tests/golden/...` at the tag, produced by its tests
  and validated against these schemas there). The fake must reproduce them from an equivalent
  scenario.
- `PIN.json`: the tag, the commit, and for each file its source path and SHA-256.

Checks (`tests/test_jobsctl_pinned.py`): the files match `PIN.json` (an accidental edit fails);
when a sibling checkout is reachable (`../jobsctl`, `../../jobsctl` or `JOBSCTL_REPO`) the files
also equal the sibling's objects at the pinned tag, and the sibling's newest release tag is
reported when it differs; offline the drift test skips.

To move the pin: re-copy every file from the new tag, regenerate `PIN.json`, update the version
in `tests/fakes_jobsctl.py` and re-run the fidelity tests. A minor-version change of jobsctl is
a contract change (interface.md, pinned sibling versions).
