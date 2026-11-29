"""Printing: one place that writes to stdout and stderr.

Discipline: ``--json`` prints at most one document, on stdout, built completely before the first
byte is written; every human line is sanitized with :func:`sanitize.sanitize_text`; errors go to
stderr in human mode and to stdout (as the envelope) with ``--json``. A closed reader (EPIPE) is
silent: the stream is pointed at ``/dev/null`` and later writes are dropped, so the command's own
exit code still decides the status. So is every other output failure (a full disk, ``/dev/full``,
a closed descriptor, which leaves the stream ``None``). Colour never applies to external text
(it is sanitized and the frame only colours its own fixed words).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any, TextIO

from .errors import CliError
from .sanitize import dumps_ascii, encode_utf8, sanitize_text

PROG = "review-watch"
_MAX_PROBLEM_LINES = 10


def use_color(stream: TextIO | None, env: Mapping[str, str], *, json_mode: bool = False) -> bool:
    """Colour only on a terminal, never with ``--json``, ``TERM=dumb`` or a non-empty NO_COLOR."""
    if json_mode or env.get("NO_COLOR"):
        return False
    if env.get("TERM") == "dumb":
        return False
    try:
        return bool(stream.isatty())  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        return False


def dump_document(data: Any) -> str:
    """The one ``--json`` document as ASCII text; refuses non-JSON values and NaN."""
    if not isinstance(data, (dict, list)):
        raise TypeError("a result must be a JSON object or array")

    def refuse(constant: str) -> Any:
        raise ValueError("NaN and Infinity are not JSON")

    text = dumps_ascii(data)
    json.loads(text, parse_constant=refuse)
    return text


class Output:
    def __init__(
        self, stdout: TextIO | None, stderr: TextIO | None, env: Mapping[str, str] | None = None
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.json_mode = False
        self.quiet = False
        self.verbose = False
        self._broken: set[int] = set()

    def configure(self, *, json_mode: bool, quiet: bool, verbose: bool) -> None:
        self.json_mode, self.quiet, self.verbose = json_mode, quiet, verbose

    # --- low level ---------------------------------------------------------------------

    def write(self, stream: TextIO | None, text: str) -> None:
        """Write and flush ``text`` (UTF-8, whatever the locale); a failed stream is silent."""
        if stream is None or id(stream) in self._broken:
            return
        try:
            buffer = getattr(stream, "buffer", None)
            if buffer is not None:
                stream.flush()
                buffer.write(encode_utf8(text))
                buffer.flush()
            else:
                encoding = getattr(stream, "encoding", None) or "utf-8"
                stream.write(text.encode(encoding, "replace").decode(encoding))
                stream.flush()
        except OSError:  # EPIPE, ENOSPC, EIO: all the same to us
            self._break(stream)
        except ValueError as exc:
            if "closed file" in str(exc):
                self._break(stream)

    def _break(self, stream: TextIO) -> None:
        self._broken.add(id(stream))
        try:  # keep the interpreter's exit-time flush from failing too
            fd = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(fd, stream.fileno())
            finally:
                os.close(fd)
        except (OSError, ValueError, AttributeError):
            pass

    def finish(self) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is None or id(stream) in self._broken:
                continue
            try:
                stream.flush()
            except (OSError, ValueError):
                self._break(stream)

    # --- lines -------------------------------------------------------------------------

    @staticmethod
    def _line(text: str) -> str:
        return sanitize_text(str(text), limit=None) + "\n"

    def raw_stdout(self, text: str) -> None:
        self.write(self.stdout, text)

    def raw_stderr(self, text: str) -> None:
        self.write(self.stderr, text)

    def note(self, line: str) -> None:
        """A human progress line on stdout (not with ``--json`` or ``--quiet``)."""
        if not self.json_mode and not self.quiet:
            self.write(self.stdout, self._line(line))

    def debug(self, line: str) -> None:
        """A diagnostic line on stderr, only with ``--verbose``."""
        if self.verbose:
            self.write(self.stderr, self._line(line))

    # --- results and errors ------------------------------------------------------------

    def result(self, data: Any, lines: Sequence[str]) -> None:
        if self.json_mode:
            self.write(self.stdout, dump_document(data) + "\n")
        elif not self.quiet:
            self.write(self.stdout, "".join(self._line(line) for line in lines))

    def error(self, err: CliError) -> None:
        if self.json_mode:
            self.write(self.stdout, dump_document(err.envelope()) + "\n")
            return
        self.write(self.stderr, self._human_error(err))

    def _human_error(self, err: CliError) -> str:
        label = err.code if err.reason in (None, err.code) else f"{err.code} ({err.reason})"
        if use_color(self.stderr, self.env):
            label = f"\x1b[31m{label}\x1b[0m"
        lines = [f"{PROG}: {label}: {err.message}\n"]
        problems = err.details.get("problems") if isinstance(err.details, dict) else None
        if err.code == "config_invalid" and isinstance(problems, list):
            for problem in problems[:_MAX_PROBLEM_LINES]:
                if isinstance(problem, dict):
                    where = problem.get("key") or problem.get("path") or "?"
                    lines.append(self._line(f"  {where}: {problem.get('message', '')}"))
        return "".join(lines)
