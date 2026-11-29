"""The round state machine: caps, the daily limit, retries and staleness."""

# todo(#21): per-author rules (D-23, #46). Round creation must not create a round for a
# re-request of a `posted` item, or a cleared skip, whose author has `start: skip` in `authors`
# (`SkipConfig.authors`, `skiprules.author_rule_cleared`): the item keeps its state and
# `round_not_created` is logged with reason `author_rule` (schemas/log.json already allows it),
# once per instance, no post-attention. Check it with the round cap, before the pre-round hooks.
# The author rule must be evaluated at round creation for EVERY item about to get a round,
# including `open` ones (not only a `posted` re-request or a cleared skip): a new `start: skip`
# entry must also stop a round that was not yet created.
