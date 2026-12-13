"""Tail a run's .events.jsonl as a Server-Sent Events stream.

Follows appends until the run emits a terminal (finished/failed) event, a safety
cap elapses, or the client disconnects (CancelledError). It does NOT give up on
idle — live agents routinely pause several seconds between tool calls.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any


def _always_authorized() -> bool:
    return True


def _is_terminal(line: str) -> bool:
    try:
        return json.loads(line).get("type") in ("finished", "failed")
    except (json.JSONDecodeError, AttributeError):
        return False


def _drain(path: Path, pos: int) -> tuple[list[str], int, bool]:
    """Read new newline-terminated lines from `pos`.

    Trailing bytes without a newline are left unread until flushed so a
    partial JSONL write never splits into corrupted SSE frames.
    """
    frames: list[str] = []
    terminal = False
    with path.open("rb") as fh:
        fh.seek(pos)
        chunk = fh.read()
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return frames, pos, False
    complete = chunk[: last_nl + 1]
    new_pos = pos + last_nl + 1
    for raw in complete.decode("utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        frames.append(f"data: {line}\n\n")
        if _is_terminal(line):
            terminal = True
            break
    return frames, new_pos, terminal


def _drain_if_grown(path: Path, pos: int) -> tuple[list[str], int, bool]:
    """Drain complete lines when *path* has bytes beyond *pos*."""
    if not path.exists() or path.stat().st_size <= pos:
        return [], pos, False
    return _drain(path, pos)


def _initial_pos(path: Path, replay: bool) -> int:
    if not replay and path.exists():
        return path.stat().st_size
    return 0


async def _run_is_settled(run_settled: Callable[[], bool] | None) -> bool:
    return run_settled is not None and await asyncio.to_thread(run_settled)


async def _stream_frames(
    path: Path,
    *,
    replay: bool,
    poll_s: float,
    max_seconds: float,
    is_authorized: Callable[[], bool],
    run_settled: Callable[[], bool] | None,
) -> AsyncIterator[str]:
    pos = _initial_pos(path, replay)
    waited = 0.0
    while waited <= max_seconds and is_authorized():
        frames, new_pos, terminal = _drain_if_grown(path, pos)
        drained = new_pos > pos
        pos = new_pos
        for frame in frames:
            yield frame
        if terminal:
            return
        if drained:
            waited = 0.0
            continue
        if await _run_is_settled(run_settled):
            final_frames, pos, _ = _drain_if_grown(path, pos)
            for frame in final_frames:
                yield frame
            return
        await asyncio.sleep(poll_s)
        waited += poll_s


async def event_stream(
    event_file: Path,
    *,
    replay: bool = True,
    poll_s: float = 0.5,
    max_seconds: float = 1800.0,
    is_authorized: Callable[[], bool] = _always_authorized,
    run_settled: Callable[[], bool] | None = None,
) -> AsyncIterator[str]:
    try:
        async for frame in _stream_frames(
            Path(event_file),
            replay=replay,
            poll_s=poll_s,
            max_seconds=max_seconds,
            is_authorized=is_authorized,
            run_settled=run_settled,
        ):
            yield frame
    except asyncio.CancelledError:
        return


def _journal_frame(event: Mapping[str, Any]) -> str:
    """One SSE frame, with the ledger position as the SSE event id.

    The id is what a browser sends back as ``Last-Event-ID`` after a dropped
    connection, so making it the ``audit_events`` row id is what lets a
    reconnect — or a reconnect across a server restart — resume at the next
    fact instead of replaying the run from the beginning.
    """
    return f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n"


async def journal_stream(
    fetch: Callable[[int], Sequence[Mapping[str, Any]]],
    *,
    after_seq: int = 0,
    poll_s: float = 0.5,
    max_seconds: float = 1800.0,
    is_authorized: Callable[[], bool] = _always_authorized,
) -> AsyncIterator[str]:
    """Tail one run's evidence journal as SSE, resuming after *after_seq*.

    ``fetch`` is a blocking read of durable rows after a cursor; it runs in a
    worker thread so a poll never blocks the event loop, and it opens and
    closes its own store there rather than sharing a connection across threads.

    The stream ends when the run's evidence is closed by a terminal
    attestation, when the safety cap elapses, when the client disconnects, or
    — as with :func:`event_stream` — the moment authorization stops holding:
    a session can expire or be revoked during a connection that may last half
    an hour, so every poll re-checks rather than trusting the opening gate.
    """
    cursor = after_seq
    waited = 0.0
    try:
        while waited <= max_seconds:
            if not is_authorized():
                return
            reached = cursor
            for event in await asyncio.to_thread(fetch, cursor):
                reached = max(reached, int(event["seq"]))
                yield _journal_frame(event)
                if event.get("terminal"):
                    return
            if reached > cursor:
                cursor, waited = reached, 0.0
                continue
            await asyncio.sleep(poll_s)
            waited += poll_s
    except asyncio.CancelledError:
        return
