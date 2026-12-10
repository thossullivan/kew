"""One operator-attention event stream for the epic driver.

Scope: the stream reports nodes that are *waiting* on a person. Terminally
failed and cancelled nodes are deliberately not in it.

It reads ``stuck`` as well as ``waiting``, because a stall clock expiring moves
a row between them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from kew.epic_holds import (
    holds_node_out_of_frontier,
    safe_hold_reason,
)
from kew.graph.driver.result import TerminalSignal
from kew.waits import (
    STALL_BUCKETS,
    UNBUCKETED_HELD_HINT,
    USAGE_LIMIT_WARNING_HINT,
    AttentionKind,
    StallBucket,
    WaitClassification,
    bucket_for,
    classify_wait,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kew.graph.driver.result import StuckNode, TickSummary
    from kew.runner_quota import RunnerQuotaWarning

__all__ = [
    "DRIVER_LOCK_ITEM",
    "EPIC_COMPLETE_HINT",
    "EPIC_COMPLETE_REASON",
    "STALL_BUCKETS",
    "UNBUCKETED_HELD_HINT",
    "AttentionEvent",
    "AttentionKind",
    "StallBucket",
    "WaitClassification",
    "attention_events",
    "bucket_for",
    "classify_wait",
    "driver_lock_stalled_action",
    "driver_lock_stalled_event",
    "token_warning_events",
]


#: What a finished epic asks of its operator.
EPIC_COMPLETE_REASON = "complete — every node is DONE"
EPIC_COMPLETE_HINT = "nothing is left to drive; close the epic out"

#: The item a stalled driver-lock holder's event names: the lock, not
#: a node — every node of the epic waits on it.
DRIVER_LOCK_ITEM = "driver-lock"


@dataclass(frozen=True)
class AttentionEvent:
    """One state that needs a person, naming the item and the action."""

    kind: AttentionKind
    epic: str
    item: str
    reason: str
    action: str
    blast_radius: tuple[str, ...] = ()
    #: What changes when this item's state does — the review head and round, or
    #: the run awaiting publication. Empty when the state carries no such
    #: evidence.
    identity: str = ""

    def as_dict(self) -> dict[str, Any]:
        """The JSON-ready wire form (one object per event)."""
        return {
            "kind": self.kind.value,
            "epic": self.epic,
            "item": self.item,
            "reason": self.reason,
            "action": self.action,
            "blast_radius": list(self.blast_radius),
            "identity": self.identity,
        }

    def as_line(self) -> str:
        """One human line; the reason is already flattened to stay on it."""
        line = f"{self.kind.value} {self.item} — {self.reason} → {self.action}"
        return f"{line} [{self.identity}]" if self.identity else line

    @property
    def state_key(self) -> tuple[str, str, str, str]:
        """What makes this event a DISTINCT state, for a watcher's de-dup."""
        return (self.kind.value, self.item, self.reason, self.identity)


def _is_held(node: StuckNode, held: frozenset[str]) -> bool:
    """Whether this row is a hold an operator still has to clear."""
    return node.node_id in held or holds_node_out_of_frontier(node.reason)


def attention_events(epic: str, summary: TickSummary) -> tuple[AttentionEvent, ...]:
    """Every state of this epic that needs a person, at most one per item.

    A COMPLETE epic reports its completion and nothing else. Otherwise each
    agent token near a usage limit is one more event, after the nodes'.
    """
    if summary.signal is TerminalSignal.COMPLETE:
        return (
            AttentionEvent(
                kind=AttentionKind.EPIC_COMPLETE,
                epic=epic,
                item=epic,
                reason=EPIC_COMPLETE_REASON,
                action=EPIC_COMPLETE_HINT,
            ),
        )
    held = frozenset(summary.held)
    events: dict[str, AttentionEvent] = {}
    # `waiting` first: its reason is the richer one (it names the PR, the cap,
    # the runner), so a stall relabel in `stuck` never overwrites it.
    for node in (*summary.waiting, *summary.stuck):
        classified = classify_wait(node.reason, held=_is_held(node, held))
        if classified is None or node.node_id in events:
            continue
        kind, action = classified.kind, classified.action
        events[node.node_id] = AttentionEvent(
            kind=kind,
            epic=epic,
            item=node.node_id,
            reason=safe_hold_reason(node.reason),
            action=action,
            blast_radius=node.blast_radius,
            identity=summary.identity.get(node.node_id, ""),
        )
    return (*events.values(), *token_warning_events(epic, summary.token_warnings))


def token_warning_events(
    epic: str, warnings: Iterable[RunnerQuotaWarning]
) -> tuple[AttentionEvent, ...]:
    """One event per agent token and limit it is near."""
    return tuple(
        AttentionEvent(
            kind=AttentionKind.USAGE_LIMIT_WARNING,
            epic=epic,
            item=warning.item,
            reason=warning.reason(usage=False),
            action=USAGE_LIMIT_WARNING_HINT,
            identity=warning.identity,
        )
        for warning in warnings
    )


def driver_lock_stalled_action(pid: int) -> str:
    """What clears a stalled holder. A stopped process acts on a plain ``kill``
    only once it is continued, so the kill named is ``-9``."""
    return (
        f"kill pid {pid} (`kill -9 {pid}`) and the next tick reclaims the lock; "
        f"if it was only stopped (Ctrl-Z), `kill -CONT {pid}` resumes it instead"
    )


def driver_lock_stalled_event(epic: str, *, pid: int, started: str) -> AttentionEvent:
    """The event for an epic whose driver lock is held by a live process that
    stopped beating its heartbeat."""
    return AttentionEvent(
        kind=AttentionKind.HELD,
        epic=epic,
        item=DRIVER_LOCK_ITEM,
        reason=(
            f"driver lock held by pid {pid}, which is alive but has stopped "
            "beating its heartbeat (stopped, suspended or hung); kew never "
            "takes the lock from a live process"
        ),
        action=driver_lock_stalled_action(pid),
        identity=f"pid {pid} started {started}",
    )
