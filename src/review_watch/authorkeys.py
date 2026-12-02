"""The ``<host>:<account id>`` key grammar and per-author entry keys, shared by ``config``,
``hardrules`` and ``skiprules`` (a neutral module, so none imports another for it).

The grammar equals ``schemas/defs.json`` / ``schemas/config.json`` ``host_account_id``: a
lowercase host name without a port, a colon, and the account id as forgectl reports it (ASCII;
no whitespace, no control or format character). One definition keeps the skip rule, the hard
rules and the config loader from disagreeing about which keys and ids can ever match.
"""

from __future__ import annotations

import re
from typing import Final

MAX_AUTHORS: Final = 1000
# schemas/config.json host_account_id maxLength.
MAX_ACCOUNT_KEY_CHARS: Final = 300
AUTHOR_KEYS: Final = ("start", "auto_post", "auto_approve", "max_post_tier", "max_approve_tier")

_HOST_PART: Final = r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?"
_ID_PART: Final = r"[A-Za-z0-9][A-Za-z0-9:/_=.+-]{0,127}"
KEY_HOST: Final = re.compile(_HOST_PART)
KEY_ID: Final = re.compile(_ID_PART)
ACCOUNT_KEY: Final = re.compile(f"{_HOST_PART}:{_ID_PART}")


def valid_host(host: object) -> bool:
    """A host that can be the host part of a key (never has a port or a colon)."""
    return type(host) is str and KEY_HOST.fullmatch(host) is not None


def valid_id(account_id: object) -> bool:
    """An account id that can be the id part of a key (exact: no folding, no trimming)."""
    return type(account_id) is str and KEY_ID.fullmatch(account_id) is not None


def is_account_key(key: object) -> bool:
    """A ``<host>:<account id>`` key: the grammar and the schema's 300-character cap."""
    return (
        type(key) is str
        and len(key) <= MAX_ACCOUNT_KEY_CHARS
        and ACCOUNT_KEY.fullmatch(key) is not None
    )
