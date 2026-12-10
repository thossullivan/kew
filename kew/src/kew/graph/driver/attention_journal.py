"""Operator-attention events read off the driver's JOURNALED observations.

Each tick journals a snapshot (``epic_ticks``) carrying each node's overlay
``DriverStatus``, its recorded stuck reason, its PR URL and the PR facts — head
oid, merge state, last push. This module reads that snapshot back and composes
the SAME attention events from it, with no subprocess and no driver lock in the
path: a watch is read-only, so it must never wait on a tick that is holding
either.

The waiting-reason wording, the identity and the classification are the
driver's own functions, imported from :mod:`kew.graph.driver.tick` and
:mod:`kew.waits` and handed journaled facts instead of live ones.

Two snapshots are refused outright, both for the one reason — a snapshot this
module cannot read ALL of would report a frozen epic as quiet, and quiet is the
answer an operator stops polling on:

* The one an INVALID-GRAPH tick wrote (:func:`_is_invalid_graph_snapshot`).
* One carrying a status word this build has no ``DriverStatus`` member for
  (:func:`_unreadable_status`), which a ledger a NEWER kew wrote can.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kew.continuation_recovery import ContinuationHistory, preserved_host_death_reason
from kew.epic_holds import holds_node_out_of_frontier, safe_hold_reason
from kew.graph.driver.attention import (
    EPIC_COMPLETE_HINT,
    EPIC_COMPLETE_REASON,
    AttentionEvent,
    token_warning_events,
)
from kew.graph.driver.facts import NodeFacts
from kew.graph.driver.overlay import DriverStatus
from kew.graph.driver.result import TerminalSignal
from kew.graph.driver.tick import (
    _FIXED_WAITING_REASONS,
    INVALID_GRAPH_REASON_PREFIX,
    MERGED_UNCLOSED_WAIT_REASON,
    _awaiting_publication_reason,
    _continuation_histories,
    _continuation_reason_map,
    _holds_by_item,
    _in_review_reason,
    _publication_identity,
    _review_identity,
)
from kew.runners.registry import active_runner_token_warnings
from kew.waits import AttentionKind, classify_wait

if TYPE_CHECKING:
    from collections.abc import Mapping

    from kew.run_store import EpicDriverState, EpicTick, RunStore

_logger = logging.getLogger(__name__)

__all__ = [
    "JournaledObservations",
    "journaled_attention_events",
    "read_journaled_observations",
]

#: The PR number in a canonical pull-request URL. Repo-agnostic on purpose: the
#: URL being read back is one kew itself journaled for this node.
_PR_URL_NUMBER = re.compile(r"/pull/(\d+)/?$")

#: Statuses no attention event can be about, so their nodes are never read.
_QUIET_STATUSES = frozenset(
    {
        DriverStatus.TODO.value,
        DriverStatus.IN_PROGRESS.value,
        DriverStatus.DONE.value,
    }
)


@dataclass(frozen=True)
class JournaledObservations:
    """One tick's recorded per-node observations, read back off the journal.

    ``recorded_at`` is the instant these observations were LAST recorded.

    ``reasons`` is every reason the driver recorded against a node, and it is
    NOT a live summary's ``stuck``.
    """

    recorded_at: str
    signal: str
    statuses: dict[str, DriverStatus] = field(default_factory=dict)
    node_facts: dict[str, NodeFacts] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    dependents: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _pr_number(pr_url: Any) -> int | None:
    """The PR number a journaled URL names, or None when it names none."""
    if not isinstance(pr_url, str):
        return None
    found = _PR_URL_NUMBER.search(pr_url)
    return int(found.group(1)) if found else None


#: Every overlay status word THIS build can read, by its journaled spelling.
_STATUS_WORDS = {status.value: status for status in DriverStatus}


def _driver_status(status: Any) -> DriverStatus | None:
    """The journaled status word as a ``DriverStatus``, or None for a word this
    build has no member for."""
    return _STATUS_WORDS.get(str(status))


def _journaled_facts(node: dict[str, Any], nid: str) -> NodeFacts:
    """The node's journaled GitHub facts, as the ``NodeFacts`` readers expect.

    Only the fields the driver actually wrote are filled.
    """
    pr_url = node.get("pr_url")
    return NodeFacts(
        issue_num=int(nid) if nid.isdigit() else 0,
        state="",
        state_reason=None,
        labels=frozenset(),
        pr_number=_pr_number(pr_url),
        pr_url=pr_url if isinstance(pr_url, str) and pr_url else None,
        review_decision=None,
        merge_state_status=node.get("merge_state"),
        head_oid=node.get("head_oid"),
        pr_pushed_at=node.get("pr_pushed_at"),
    )


def _dependents(edges: Any, node_ids: set[str]) -> dict[str, tuple[str, ...]]:
    """Each node's transitive dependents, off the journaled edge list."""
    direct: dict[str, set[str]] = {}
    for edge in edges if isinstance(edges, list) else []:
        if not isinstance(edge, list) or len(edge) != 2:
            continue
        src, dst = str(edge[0]), str(edge[1])
        if src != dst:
            direct.setdefault(src, set()).add(dst)
    out: dict[str, tuple[str, ...]] = {}
    for nid in node_ids:
        seen: set[str] = set()
        stack = [nid]
        while stack:
            for dep in direct.get(stack.pop(), ()):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        out[nid] = tuple(sorted(seen))
    return out


def _is_invalid_graph_snapshot(nodes: list[Any]) -> bool:
    """Whether this snapshot is the one an INVALID-GRAPH tick wrote."""
    return any(
        isinstance(node, dict)
        and str(node.get("stuck") or "").startswith(INVALID_GRAPH_REASON_PREFIX)
        for node in nodes
    )


def _unreadable_status(nodes: list[Any]) -> str | None:
    """The first journaled status word no ``DriverStatus`` member names, or
    None when every node row carries one this build can read."""
    for node in nodes:
        if not isinstance(node, dict) or node.get("external"):
            continue
        if _driver_status(node.get("status")) is None:
            return str(node.get("status"))
    return None


def _is_refused(nodes: list[Any]) -> bool:
    """Whether no attention at all may be composed off this snapshot."""
    if _is_invalid_graph_snapshot(nodes):
        _logger.debug(
            "the last journaled tick of this epic reports an invalid graph, "
            "so it recorded no per-node observations; reading live instead"
        )
        return True
    unreadable = _unreadable_status(nodes)
    if unreadable is None:
        return False
    _logger.warning(
        "the last journaled tick of this epic records node status %r, which "
        "this kew has no member for, so no attention event can be composed "
        "for that node; reading live instead",
        unreadable,
    )
    return True


def _instant(value: str) -> datetime | None:
    """One journaled ISO-8601 stamp as a datetime, or None when it is not one."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        _logger.warning(
            "journaled epic instant %r is not ISO-8601, so it cannot date "
            "these observations",
            value,
        )
        return None
    return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=UTC)


def _last_recorded_at(tick_ts: str, driver_state: EpicDriverState | None) -> str:
    """When these observations were last RECORDED, not when they first were."""
    heartbeat = driver_state.last_tick_ts if driver_state is not None else None
    if not heartbeat:
        return tick_ts
    recorded, beat = _instant(tick_ts), _instant(heartbeat)
    if recorded is None or beat is None or beat <= recorded:
        return tick_ts
    return heartbeat


def _read_nodes(
    nodes: list[Any],
) -> tuple[dict[str, DriverStatus], dict[str, NodeFacts], dict[str, str]]:
    """Every readable node row as statuses, facts and recorded reasons."""
    statuses: dict[str, DriverStatus] = {}
    node_facts: dict[str, NodeFacts] = {}
    reasons: dict[str, str] = {}
    for node in nodes:
        read = _read_node(node)
        if read is None:
            continue
        nid, status, facts, reason = read
        statuses[nid] = status
        node_facts[nid] = facts
        if reason:
            reasons[nid] = reason
    return statuses, node_facts, reasons


def read_journaled_observations(
    tick: EpicTick | None, *, driver_state: EpicDriverState | None = None
) -> JournaledObservations | None:
    """Read one journaled tick into the observations it recorded.

    ``driver_state`` is this epic's heartbeat row, and it only dates the
    result. Omitting it dates the result by the journal row.

    ``None`` when there is nothing to read — no tick, a snapshot whose shape
    this build does not recognize, or one of the two refusals.
    """
    if tick is None:
        return None
    snapshot = tick.snapshot
    if not isinstance(snapshot, dict):
        return None
    nodes = snapshot.get("nodes")
    if not isinstance(nodes, list) or _is_refused(nodes):
        return None
    statuses, node_facts, reasons = _read_nodes(nodes)
    return JournaledObservations(
        recorded_at=_last_recorded_at(str(tick.tick_ts or ""), driver_state),
        signal=str(snapshot.get("signal") or ""),
        statuses=statuses,
        node_facts=node_facts,
        reasons=reasons,
        dependents=_dependents(snapshot.get("edges"), set(statuses)),
    )


def _read_node(node: Any) -> tuple[str, DriverStatus, NodeFacts, str] | None:
    """One journaled node as id, status, facts and recorded stuck reason.

    ``None`` for a row no event can be about: a malformed entry or an external
    boundary node (not an epic member, and carrying no facts of its own).
    """
    if not isinstance(node, dict) or node.get("external"):
        return None
    nid = str(node.get("id") or "")
    status = _driver_status(node.get("status"))
    if not nid or status is None:
        return None
    reason = node.get("stuck")
    return (
        nid,
        status,
        _journaled_facts(node, nid),
        reason if isinstance(reason, str) else "",
    )


def _journaled_waiting_reason(
    nid: str,
    status: DriverStatus,
    observations: JournaledObservations,
    *,
    store: RunStore,
    holds_by_item: dict[str, Any],
    continuation_reason_by_item: dict[str, str],
) -> str | None:
    """The waiting line this journaled node earns, in the driver's own words."""
    if status is DriverStatus.IN_REVIEW:
        return _in_review_reason(nid, observations.node_facts, store)
    if status is DriverStatus.AWAITING_PUBLICATION:
        return _awaiting_publication_reason(
            nid, store, continuation_reason_by_item.get(nid)
        )
    if status in _FIXED_WAITING_REASONS:
        return _FIXED_WAITING_REASONS[status]
    if status is DriverStatus.HELD:
        return _journaled_held_reason(
            nid,
            holds_by_item=holds_by_item,
            continuation_reason_by_item=continuation_reason_by_item,
        )
    return None


def _journaled_held_reason(
    nid: str,
    *,
    holds_by_item: dict[str, Any],
    continuation_reason_by_item: dict[str, str],
) -> str:
    """Why this journaled ``held`` node is held, in ``tick._held_wait_reason``'s
    own order — with its merged-unclosed test reached by elimination.

    That test is on the PR's own state, which the snapshot does not carry. It
    does not have to: the overlay reaches HELD through a hold row, a wedged
    remediation (which also has one) or ``merged_unclosed``, and nothing else
    (``overlay._provider_or_hold_status``). A ``held`` node with no row in
    ``epic_holds`` and no continuation marker is therefore that third case —
    the merge pass closes its issue on the next tick, so nobody is waited on.
    """
    continuation = continuation_reason_by_item.get(nid)
    if continuation:
        return continuation
    hold = holds_by_item.get(nid)
    return hold.reason if hold is not None else MERGED_UNCLOSED_WAIT_REASON


def _journaled_identity(
    nid: str, status: DriverStatus, observations: JournaledObservations, store: RunStore
) -> str:
    """The identity that makes this node's state distinct."""
    if status is DriverStatus.AWAITING_PUBLICATION:
        return _publication_identity(nid, store)
    return _review_identity(nid, observations.node_facts, store)


def journaled_attention_events(
    epic: str, observations: JournaledObservations, *, store: RunStore
) -> tuple[AttentionEvent, ...]:
    """Every state these recorded observations say needs a person.

    A COMPLETE epic reports its completion and nothing else, and each item
    earns at most one event.
    """
    if observations.signal == TerminalSignal.COMPLETE.value:
        return (
            AttentionEvent(
                kind=AttentionKind.EPIC_COMPLETE,
                epic=epic,
                item=epic,
                reason=EPIC_COMPLETE_REASON,
                action=EPIC_COMPLETE_HINT,
            ),
        )
    holds_by_item = _holds_by_item(store, epic)
    histories = _continuation_histories(store, epic)
    continuation_reason_by_item = _continuation_reason_map(store, epic, histories)
    events: dict[str, AttentionEvent] = {}
    # Plain string order: the key `tick._waiting_nodes` and the stuck rows
    # are sorted with, so the two reads cannot disagree about event order.
    for nid in sorted(observations.statuses):
        event = _node_event(
            epic,
            nid,
            observations,
            store=store,
            holds_by_item=holds_by_item,
            continuation_reason_by_item=continuation_reason_by_item,
            histories=histories,
        )
        if event is not None:
            events[nid] = event
    # Read now, not journaled: the warning is about the agent's token, which
    # the snapshot never recorded. The store alone decides, so a
    # watcher's own environment cannot hide it.
    warnings = active_runner_token_warnings(store)
    return (*events.values(), *token_warning_events(epic, warnings))


def _node_event(
    epic: str,
    nid: str,
    observations: JournaledObservations,
    *,
    store: RunStore,
    holds_by_item: dict[str, Any],
    continuation_reason_by_item: dict[str, str],
    histories: Mapping[str, ContinuationHistory],
) -> AttentionEvent | None:
    """The one event this journaled node earns, or None for nobody waited on."""
    status = observations.statuses[nid]
    recorded = preserved_host_death_reason(
        observations.reasons.get(nid, ""), histories.get(nid)
    )
    if not recorded and status.value in _QUIET_STATUSES:
        return None
    reason = recorded or _journaled_waiting_reason(
        nid,
        status,
        observations,
        store=store,
        holds_by_item=holds_by_item,
        continuation_reason_by_item=continuation_reason_by_item,
    )
    if reason is None:
        return None
    # The reason test is what carries an aged hold that has left
    # ``summary.held``, and NOT a substitute for the status test: every waiting
    # reason is in ``reasons`` too.
    held = status is DriverStatus.HELD or holds_node_out_of_frontier(reason)
    classified = classify_wait(reason, held=held)
    if classified is None:
        return None
    return AttentionEvent(
        kind=classified.kind,
        epic=epic,
        item=nid,
        reason=safe_hold_reason(reason),
        action=classified.action,
        blast_radius=observations.dependents.get(nid, ()),
        identity=_journaled_identity(nid, status, observations, store),
    )
