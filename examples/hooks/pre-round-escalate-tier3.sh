#!/bin/sh
# EXAMPLE pre-round hook: hold every tier 3 round for a human. Exit 13 escalates (the round is
# created held and a post-attention alert fires; `review-watch resume <id>` releases it), exit 0
# allows, any other non-zero exit vetoes (the request is skipped as hook_veto).
#
# The payload is JSON on stdin (schemas/hooks/pre-round.json). Needs `jq`.
set -eu

tier=$(jq -r '.tier')
case "$tier" in
    3) exit 13 ;;
    0 | 1 | 2) exit 0 ;;
    *) exit 1 ;; # an unknown shape is a veto: fail closed
esac
