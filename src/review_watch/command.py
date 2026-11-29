"""What a command handler receives and returns.

A handler is ``Callable[[Context], CommandResult]``. It never prints and never exits: it returns
its result object (and, for human mode, already-composed lines) or raises
:class:`review_watch.errors.CliError`; the frame prints once, sanitized, and maps every other
exception to the ``internal`` envelope. See the registration block in ``cli.py``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .config import LoadedConfig
from .render import Output


@dataclass(frozen=True)
class CommandResult:
    """A successful result: ``data`` is the ``--json`` document (a dict or list, schema in
    ``schemas/cli/``); ``lines`` are the human lines (the frame sanitizes each again and
    prints none of them with ``--json`` or ``--quiet``)."""

    data: Any
    lines: Sequence[str] = ()


@dataclass(frozen=True)
class Context:
    command: str
    args: argparse.Namespace  # the command's own flags and positionals
    config: LoadedConfig
    out: Output  # progress notes (``note``) and verbose diagnostics (``debug``) only
    json: bool
    quiet: bool
    verbose: bool
    actor: str  # ``human:<name>`` or ``auto:<name>``
    actor_source: str  # ``flag`` or ``default`` (for the audit's ``actor_source``)
    decision_ids: tuple[str, ...]
    hooks: tuple[tuple[str, str], ...]  # (hook name, command) from ``--hook``
    stdin_tty: bool


Handler = Callable[[Context], CommandResult]
