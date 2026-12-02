# Pinned pr-watch hook contract

Copies of the sibling `pr-watch` repository's `on-pushed` hook payload schema and golden payload,
taken from the release tag `v0.34.2` (commit `9f261a62286816887d933be33c2d0b89a5567124`) with
`git show <tag>:<path>`, never from a working tree. They are test data: nothing imports them at
run time, and review-watch does not depend on pr-watch.

- `defs.json`, `event.json`, `hooks/on-pushed.json`: the schema of the `on-pushed` hook payload (the
  stdin pr-watch writes to a hook) and the definitions it references.
- `golden/on-pushed.json`: pr-watch's own golden payload (`tests/golden/hooks/on-pushed.json`).
- `PIN.json`: the tag, the commit, and for each file its source path and SHA-256.

Used by the acceptance test of `review-watch nudge` (`tests/test_nudge.py`): `nudge` is run as
pr-watch would run a hook, with this payload on stdin, and must ignore it.

Checks (`tests/test_nudge.py`): the files match `PIN.json` (an accidental edit fails); when a sibling
checkout is reachable (`../pr-watch`, `../../pr-watch` or `PR_WATCH_REPO`) the files also equal the
sibling's objects at the pinned tag; offline the drift test skips.
