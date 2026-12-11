"""Tick result types for the Epic DAG Phase 2a driver.

`advance()` (see `kew.graph.driver.tick`) returns one `TickResult` per tick.
The tri-state `TerminalSignal` is the answer to "should the poll wrapper
(`kew epic run`) keep looping?" — see the spec's "Termination" section.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from kew.graph.driver.frontier import FrontierRank
from kew.runner_quota import RUNNER_QUOTA_HELD_PREFIX, RunnerQuotaWarning

ADMISSION_HELD_PREFIX = "admission-held"

REVIEW_BACKPRESSURE_PREFIX = "review-backpressure"

WITHHELD_REASON_PREFIXES = (
    ADMISSION_HELD_PREFIX,
    REVIEW_BACKPRESSURE_PREFIX,
    RUNNER_QUOTA_HELD_PREFIX,
)


class TerminalSignal(StrEnum):
    """The tick's tri-state verdict on whether the epic is making progress.

    COMPLETE: every node is DONE.
    PROGRESSING: something moved (a dispatch, a live in-flight run) or a
      HELD-on-`ci_pending` node is still within its stall clock — an
      approved PR waiting on CI is legitimate progress, not a stall.
    AWAITING_MERGES: the frontier is empty and nothing is in-flight, but the
      remaining work is one or more PRs open in review awaiting a human's
      merge (and nothing else is stuck) — the normal human-gate end state,
      NOT a broken pipeline. A human merging the pending PRs resumes the epic
      with no operator repair. Distinct from STALLED so wrappers can tell a
      benign merge-wait from a genuine no-progress-possible frontier (Node I7).
    STALLED: the frontier is empty, nothing is in-flight, no hold is
      "live", and not everything is DONE — remaining work is
      FAILED/CANCELLED/stuck and needs an operator.
    """

    COMPLETE = "complete"
    PROGRESSING = "progressing"
    AWAITING_MERGES = "awaiting_merges"
    STALLED = "stalled"


@dataclass(frozen=True)
class StuckNode:
    """One node the tick could not make progress on, with its blast radius."""

    node_id: str
    reason: str
    blast_radius: tuple[str, ...]


@dataclass(frozen=True)
class TickResult:
    """The full report of one `advance()` tick."""

    dispatched: tuple[str, ...]
    merged: tuple[str, ...]
    held: tuple[str, ...]
    in_flight: tuple[str, ...]
    failed: tuple[str, ...]
    cancelled: tuple[str, ...]
    stuck: tuple[StuckNode, ...]
    done: tuple[str, ...]
    remaining: int
    signal: TerminalSignal
    locked_out: bool = False
    waiting: tuple[StuckNode, ...] = ()
    closed: tuple[str, ...] = ()
    graphql_points: int | None = None
    dispatch_ranks: tuple[FrontierRank, ...] = ()
    gate_skipped: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PrLink:
    """How one node was linked to its PR.

    `source` is "ledger" (the PR URL kew persisted at publication),
    "closing-ref" (GitHub's `Closes #N` keyword reference), or "branch" (an
    open or merged PR on the node's branch). `has_closing_ref` separately
    reports whether GitHub observed a closing keyword for the chosen PR.
    """

    node_id: str
    pr_number: int
    source: str
    has_closing_ref: bool | None


@dataclass(frozen=True)
class TickSummary:
    """A read-only per-node status snapshot (see `kew.graph.driver.tick.summarize`).

    `kew epic status` uses this instead of `TickResult` — it shares the same
    overlay/frontier/stuck-detection logic as one `advance()` tick, but never
    dispatches, merges, or mutates the run-store: `dispatched`/`merged` have
    no equivalent here on purpose.
    """

    counts: dict[str, int]
    frontier: tuple[str, ...]
    in_flight: tuple[str, ...]
    held: tuple[str, ...]
    failed: tuple[str, ...]
    cancelled: tuple[str, ...]
    stuck: tuple[StuckNode, ...]
    done: tuple[str, ...]
    remaining: int
    signal: TerminalSignal
    waiting: tuple[StuckNode, ...] = ()
    pr_links: tuple[PrLink, ...] = ()
    identity: dict[str, str] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    token_warnings: tuple[RunnerQuotaWarning, ...] = ()
