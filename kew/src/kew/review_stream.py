"""The governed reviewer's verdict channel: its own final result event.

The contained reviewer runs the code under review (its tests, as acceptance
evidence) in the same container, as the same user, over the same ``/work``
mount. Any file in that checkout is therefore writable by the thing being
reviewed, and a verdict read from one can be forged with the right head SHA.

The verdict is instead taken from the runner's event stream as the HOST reads
it: the container's stdout, folded line by line in
``dispatch_sandbox.run_container_and_stream``. Only the runner's typed terminal
record counts — for claude-code the top-level ``{"type": "result"}`` event —
never free text, a tool result, or an assistant turn. A child process's
ordinary stdout reaches the stream only as the content of a ``tool_result``
inside a ``user`` event, which is never read here.

That stream is the container's stdout ALONE: a review launch gives the runtime
client a second pipe for the container's stderr.

A same-user child can still write a raw line into the agent's own stdout
through ``/proc/<pid>/fd/1``. That line cannot displace the agent's genuine
result: the capture requires EXACTLY ONE result event and requires it to be the
stream's last event other than the runner's own routine notices (``system``,
``rate_limit_event``). See ``docs/security.md`` for the residual boundary (an
agent stopped by a catchable signal).

What persists is a closed capture beside the host log: counts, the terminal
flags, and the text between the verdict delimiters — not the reviewer's prose.
It is written owner-only with ``O_NOFOLLOW`` into the host log directory, which
is never mounted into the container.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kew.sandbox import MAX_LINE_BYTES

_logger = logging.getLogger(__name__)

VERDICT_BEGIN = "<<<KEW-REVIEW-VERDICT-BEGIN>>>"
"""Opening delimiter of the verdict block in the reviewer's final message."""

VERDICT_END = "<<<KEW-REVIEW-VERDICT-END>>>"
"""Closing delimiter of the verdict block in the reviewer's final message."""

STREAM_VERDICT_RUNNERS: frozenset[str] = frozenset({"claude-code", "fx"})
"""Review runners whose typed terminal record kew can bind a verdict to.

claude-code ends ``--print --output-format stream-json`` with one top-level
``result`` event; fx ends ``fx ask --stream-events`` with one typed terminal
``result`` event carrying ``exit_code`` and ``final_output``.
"""

VERDICT_BYTE_CAP = MAX_LINE_BYTES - 64 * 1024
"""Largest reviewer final message kew will hold.

Over-cap is REFUSED, never truncated-and-parsed.
"""

CAPTURE_SUFFIX = ".review-result.json"
"""Capture file suffix, keyed off the reviewer run's host log path."""

_RESULT_EVENT_TYPE = "result"
_SYSTEM_EVENT_TYPE = "system"

_RATE_LIMIT_EVENT_TYPE = "rate_limit_event"

_REJECTED_STATUS = "rejected"


def _at_reader_limit(line: str) -> bool:
    """True for a newline-free line as long as the host reader's cut."""
    if line.endswith("\n"):
        return False
    return len(line.encode("utf-8", "surrogatepass")) >= MAX_LINE_BYTES


def capture_path_for(log_file: Path) -> Path:
    """The host capture path beside the reviewer run's log file."""
    return log_file.with_name(log_file.stem + CAPTURE_SUFFIX)


def _strip_fence(text: str) -> str:
    """Drop one wrapping Markdown code fence, if the block is fenced."""
    lines = text.strip().splitlines()
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    return "\n".join(lines).strip()


def extract_verdict_block(text: str) -> tuple[str | None, str | None]:
    """Return ``(block, None)`` or ``(None, reason)`` for one final message.

    Strict: exactly one opening and one closing delimiter, opening first.
    """
    begins = text.count(VERDICT_BEGIN)
    ends = text.count(VERDICT_END)
    if begins == 0 and ends == 0:
        return None, "the reviewer's final result carries no verdict block"
    if begins != 1 or ends != 1:
        return None, (
            f"the reviewer's final result carries {begins} verdict opening and "
            f"{ends} closing delimiters; exactly one block is required"
        )
    start = text.index(VERDICT_BEGIN) + len(VERDICT_BEGIN)
    end = text.index(VERDICT_END)
    if end < start:
        return None, "the verdict block closes before it opens"
    return _strip_fence(text[start:end]), None


@dataclass
class ReviewResultCapture:
    """Folds a reviewer's raw stream lines into the facts the verdict needs.

    Never raises on a line: the container's stdout is untrusted output. A
    result counts only as the
    stream's last event other than the runner's own routine notices —
    ``system`` and ``rate_limit_event``: every line that is not a typed event
    (blank lines aside), and every typed event that is none of those three,
    clears ``terminal_is_result``.

    Lines arrive as the host reader returns them (``sandbox._readline_bytes``):
    newline-terminated except the final line at EOF, and cut at
    ``MAX_LINE_BYTES``. A newline-free line followed by another line was either
    cut by the reader or was a newline-free write the next line got glued onto.
    Both pieces count in ``split_lines`` and are treated as unparseable.
    """

    result_events: int = 0
    terminal_is_result: bool = False
    is_error: bool | None = None
    subtype: str | None = None
    text: str | None = None
    oversize: bool = False
    unparsed_lines: int = 0
    split_lines: int = 0
    rate_limit_rejections: int = 0
    _open_line: bool = False
    _verdict_blocks: set[str] = field(default_factory=set)

    def observe(self, line: str) -> None:
        continues_open_line = self._open_line
        self._open_line = bool(line) and not line.endswith("\n")
        if continues_open_line or _at_reader_limit(line):
            self.split_lines += 1
            self._record_unparseable()
            return
        if not line.strip():
            return
        event = self._parse_event(line)
        if event is None:
            return
        if event["type"] == _SYSTEM_EVENT_TYPE:
            return
        if event["type"] == _RATE_LIMIT_EVENT_TYPE:
            self._record_rate_limit(event)
            return
        self.terminal_is_result = event["type"] == _RESULT_EVENT_TYPE
        if self.terminal_is_result:
            self._record_result(event)

    def _record_rate_limit(self, event: dict[str, Any]) -> None:
        """Count one notice, and only where the provider REFUSED the request."""
        info = event.get("rate_limit_info")
        if isinstance(info, dict) and info.get("status") == _REJECTED_STATUS:
            self.rate_limit_rejections += 1

    def _result_outcome(self, event: dict[str, Any]) -> tuple[bool, str | None]:
        """Normalize claude-code and fx result fields to ``(is_error, subtype)``."""
        if "is_error" in event or "subtype" in event:
            subtype = event.get("subtype")
            return event.get("is_error") is True, (
                subtype if isinstance(subtype, str) else None
            )
        if "exit_code" in event:
            exit_code = event.get("exit_code")
            succeeded = (
                type(exit_code) is int and exit_code == 0 and not event.get("error")
            )
            return not succeeded, "success" if succeeded else "error"
        return False, None

    def _result_text(self, event: dict[str, Any]) -> str | None:
        """Extract final text from claude-code ``result`` or fx ``final_output``."""
        for key in ("result", "final_output", "output"):
            candidate = event.get(key)
            if isinstance(candidate, str):
                return candidate
        return None

    def _record_result(self, event: dict[str, Any]) -> None:
        """Fold one result event; the count, not this record, decides ambiguity."""
        self.result_events += 1
        self.is_error, self.subtype = self._result_outcome(event)
        text = self._result_text(event)
        self.text = None
        self.oversize = False
        if text is None:
            return
        if len(text.encode("utf-8", "surrogatepass")) > VERDICT_BYTE_CAP:
            self.oversize = True
            return
        self.text = text
        block, _ = extract_verdict_block(text)
        if block is not None:
            self._verdict_blocks.add(block)

    def _parse_event(self, line: str) -> dict[str, Any] | None:
        """One typed JSON event (an object with a string ``type``), or None.

        Every None is first recorded as an unparseable line, so a line that is
        not a typed event is counted and is never the terminal.
        """
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            self._record_unparseable()
            return None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            self._record_unparseable()
            return None
        return event

    def _record_unparseable(self) -> None:
        """A line that is not a typed event: counted, and never the terminal."""
        self.unparsed_lines += 1
        self.terminal_is_result = False

    def tap(self, stream: Any) -> ReviewResultTap:
        """Wrap *stream* so every line it yields is observed first."""
        return ReviewResultTap(stream, self)

    def as_json(self) -> dict[str, Any]:
        """The closed record kew persists — the block, never the prose."""
        block: str | None = None
        block_error: str | None = None
        if self.text is not None:
            block, block_error = extract_verdict_block(self.text)
        return {
            "result_events": self.result_events,
            "terminal_is_result": self.terminal_is_result,
            "is_error": self.is_error,
            "subtype": self.subtype,
            "oversize": self.oversize,
            "unparsed_lines": self.unparsed_lines,
            "split_lines": self.split_lines,
            "rate_limit_rejections": self.rate_limit_rejections,
            "distinct_verdict_blocks": len(self._verdict_blocks),
            "verdict_block": block,
            "block_error": block_error,
        }

    def write(self, log_file: Path) -> Path:
        """Persist the capture owner-only, refusing to follow a planted link."""
        path = capture_path_for(log_file)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self.as_json(), handle, sort_keys=True)
        return path


@dataclass
class ReviewResultTap:
    """A stream wrapper feeding each line to a capture before the consumer.

    Keeps the stream consumer's contract (iterate, then ``wait``) unchanged.
    """

    stream: Any
    capture: ReviewResultCapture

    def __iter__(self) -> Iterator[str]:
        for line in self.stream:
            self.capture.observe(line)
            yield line

    def wait(self) -> int:
        return int(self.stream.wait())


def discard_capture(log_file: Path) -> None:
    """Remove any capture left at this run's path before a new launch."""
    capture_path_for(log_file).unlink(missing_ok=True)


def read_capture(log_file: Path) -> Mapping[str, Any] | None:
    """The host capture for *log_file*, or None when none was written."""
    path = capture_path_for(log_file)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        _logger.warning("review: no stream capture at %s (%s)", path, exc)
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read()
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        _logger.warning("review: unreadable stream capture at %s (%s)", path, exc)
        return None
    return data if isinstance(data, dict) else None
