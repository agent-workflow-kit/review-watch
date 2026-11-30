#!/bin/sh
# EXAMPLE post hook: show the `text` field of a review-watch hook payload as a desktop
# notification. Use it with a `templates.<hook>` entry (see examples/config.notifications.yaml);
# without a template there is no `text` field and this script does nothing.
#
# The payload is JSON on stdin and holds ids, shas, counts and enums, never PR or model text.
# Needs `jq`. `notify-send` is optional: without it the text goes to stderr.
set -eu

text=$(jq -r '.text // empty')
[ -n "$text" ] || exit 0

if command -v notify-send >/dev/null 2>&1; then
    # `--` so a text that starts with a dash is never read as an option.
    exec notify-send -- "review-watch" "$text"
fi
printf '%s\n' "$text" >&2
