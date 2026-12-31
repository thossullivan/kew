"""Limit concurrent workers across ledgers that share a work root.

Delivery workers can only take delivery slots. Review and repair workers
prefer reserved review slots and can borrow idle delivery slots.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from kew import work_dirs
from kew.run_store import PR_SUBJECT_RUN_KINDS, REVIEW_STAGE_RUN_KIND

if TYPE_CHECKING:
    from kew.config import DispatchConfig

_ACQUIRE_PATIENCE_S = 0.1
_ACQUIRE_PAUSE_S = 0.005
_Lanes = tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class MachineSlotLease:
    """An exclusive lock on one numbered machine slot."""

    lane: str
    slot: int
    path: Path
    fd: int


class MachineSlotBusy(RuntimeError):
    """No machine slot can admit this worker."""


_HELD: ContextVar[MachineSlotLease | None] = ContextVar("machine_slot", default=None)


def held_machine_slot() -> MachineSlotLease | None:
    """Return the slot that covers the current action and its nested calls."""
    return _HELD.get()


def _slot_count(variable: str, configured: int | None) -> int | None:
    raw = os.environ.get(variable)
    if raw is None:
        return configured
    try:
        count = int(raw)
    except ValueError:
        raise ValueError(f"{variable} must be a nonnegative integer") from None
    if count < 0:
        raise ValueError(f"{variable} must be a nonnegative integer")
    return count


def _slot_counts(config: DispatchConfig | None) -> tuple[int | None, int | None]:
    parallel = config.parallel if config is not None else None
    delivery = _slot_count(
        "KEW_MACHINE_DELIVERY_SLOTS",
        parallel.machine_delivery_slots if parallel is not None else None,
    )
    review = _slot_count(
        "KEW_MACHINE_REVIEW_SLOTS",
        parallel.machine_review_slots if parallel is not None else None,
    )
    return delivery, review


def _lanes(run_kind: str, config: DispatchConfig | None) -> _Lanes | None:
    """Return eligible lanes in preference order. None bypasses admission."""
    from kew.graph.driver.review_detach import held_reservation

    if run_kind != REVIEW_STAGE_RUN_KIND and held_reservation() is not None:
        return None
    delivery, review = _slot_counts(config)
    if delivery is None and review is None:
        return None
    lanes = []
    if review and run_kind in PR_SUBJECT_RUN_KINDS:
        lanes.append(("review", review))
    if delivery:
        lanes.append(("delivery", delivery))
    return tuple(lanes)


def _candidates(lanes: _Lanes) -> Iterator[tuple[str, int, str]]:
    for lane, count in lanes:
        for slot in range(count):
            yield lane, slot, f"machine-{lane}-{slot}.lease"


def _try_acquire(lanes: _Lanes) -> MachineSlotLease | None:
    for lane, slot, name in _candidates(lanes):
        path = work_dirs.lock_path(name)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise
        else:
            return MachineSlotLease(lane, slot, path, fd)
    return None


def _busy_reason(run_kind: str) -> str:
    return f"deferred: machine has no available slot for {run_kind}"


def _acquire(lanes: _Lanes, run_kind: str) -> MachineSlotLease:
    """Scan all slots before retrying brief conflicts with shared probes."""
    deadline = time.monotonic() + _ACQUIRE_PATIENCE_S
    while lanes:
        lease = _try_acquire(lanes)
        if lease is not None:
            return lease
        if time.monotonic() >= deadline:
            break
        time.sleep(_ACQUIRE_PAUSE_S)
    raise MachineSlotBusy(_busy_reason(run_kind))


def _write_record(
    target: Path, lease: MachineSlotLease, run_kind: str, repo: str | None, run_id: str
) -> None:
    record = {
        "pid": os.getpid(),
        "lane": lease.lane,
        "slot": lease.slot,
        "run_kind": run_kind,
        "repo": repo,
        "run_id": run_id,
        "started_at": datetime.now(UTC).isoformat(),
    }
    partial = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


@contextmanager
def hold_machine_slot(
    run_kind: str,
    *,
    config: DispatchConfig | None = None,
    repo: str | None = "",
    run_id: str = "",
) -> Iterator[MachineSlotLease | None]:
    """Hold one slot for the action or raise MachineSlotBusy before admission."""
    held = held_machine_slot()
    if held is not None:
        yield held
        return
    lanes = _lanes(run_kind, config)
    if lanes is None:
        yield None
        return
    lease = _acquire(lanes, run_kind)
    try:
        record = lease.path.with_suffix(".lease.json")
        _write_record(record, lease, run_kind, repo, run_id)
        token = _HELD.set(lease)
        try:
            yield lease
        finally:
            _HELD.reset(token)
            with suppress(OSError):
                record.unlink()
    finally:
        os.close(lease.fd)


def _available(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return True
    try:
        free = False
        with suppress(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            free = True
        return free
    finally:
        os.close(fd)


def machine_slot_available(
    run_kind: str, *, config: DispatchConfig | None = None
) -> bool:
    """Probe eligible slots without creating the work root or taking a slot."""
    if held_machine_slot() is not None:
        return True
    lanes = _lanes(run_kind, config)
    if lanes is None:
        return True
    locks = work_dirs.configured_root() / work_dirs.LOCKS_DIR
    return any(_available(locks / name) for _, _, name in _candidates(lanes))


def machine_slot_deferral(
    run_kind: str, *, config: DispatchConfig | None = None
) -> str | None:
    """Return the reason to defer a launch when all eligible slots are busy."""
    if machine_slot_available(run_kind, config=config):
        return None
    return _busy_reason(run_kind)
