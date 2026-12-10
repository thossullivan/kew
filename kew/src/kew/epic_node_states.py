"""One source of truth for an epic's node states.

The rule neither surface may re-interpret lives here:

    A node whose tracker item is CLOSED with a MERGED pull request has
    LANDED, and a landed node is ``done`` — whatever per-node row a tick left
    behind on it.

Pure by design — no kew imports at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from collections.abc import Set as AbstractSet

#: The journaled node status a landed node reads as.
DONE = "done"

#: Node states no further observation can move. ``cancelled`` is terminal but
#: NOT done: it still counts against ``remaining``.
TERMINAL_NODE_STATES = frozenset({DONE, "cancelled"})

#: The tick signal for an epic with nothing remaining — ``TerminalSignal.COMPLETE``
#: by value.
COMPLETE_SIGNAL = "complete"

_CLOSED = "CLOSED"
_MERGED = "MERGED"

#: Prefix of the journaled ``stuck`` reason a tick writes on a node whose pull
#: request MERGED while its tracker item is still OPEN.
MERGED_UNCLOSED_REASON = "merged_unclosed"

#: The merge pass's own word for the same condition.
MERGED_NOT_CLOSED_REASON = "merged-not-closed"

#: Every journaled ``stuck`` reason that says "PR merged, tracker item still
#: OPEN". Matched as prefixes: both are written with trailing prose.
MERGED_UNCLOSED_REASONS = (MERGED_UNCLOSED_REASON, MERGED_NOT_CLOSED_REASON)


def _upper(value: str | None) -> str:
    return str(value).strip().upper() if value else ""


def is_closed_with_merged_pr(item_state: str | None, pr_state: str | None) -> bool:
    """Has this node LANDED — tracker item closed, linked pull request merged?"""
    return _upper(item_state) == _CLOSED and _upper(pr_state) == _MERGED


def journaled_merged_unclosed(stuck: str | None) -> bool:
    """Did the driver journal this node as "PR merged, tracker item still OPEN"?

    True for EITHER vocabulary the driver writes it in
    (:data:`MERGED_UNCLOSED_REASONS`).
    """
    reason = _upper(stuck)
    return any(reason.startswith(r.upper()) for r in MERGED_UNCLOSED_REASONS)


def settle_landed(
    states: Mapping[str, str], landed: AbstractSet[str]
) -> dict[str, str]:
    """*states* with every non-terminal node in *landed* read as ``done``.

    Node ids absent from *states* are ignored rather than added. An
    already-terminal state is left exactly as journaled, ``cancelled``
    included.
    """
    return {
        node_id: (
            DONE if node_id in landed and status not in TERMINAL_NODE_STATES else status
        )
        for node_id, status in states.items()
    }


def node_counts(states: Mapping[str, str]) -> dict[str, int]:
    """``status -> how many nodes hold it``.

    Counted over every node *states* carries, including the external boundary
    copies of another epic's nodes.
    """
    counts: dict[str, int] = {}
    for status in states.values():
        counts[status] = counts.get(status, 0) + 1
    return counts


def member_states(
    states: Mapping[str, str], external: Iterable[str] = ()
) -> dict[str, str]:
    """*states* without the boundary nodes.

    *external* names out-of-epic dependencies, observed for dependency
    satisfaction only.
    """
    excluded = set(external)
    return {nid: st for nid, st in states.items() if nid not in excluded}


def remaining_count(states: Mapping[str, str], external: Iterable[str] = ()) -> int:
    """How many of this epic's OWN nodes are not ``done``."""
    return sum(
        1 for status in member_states(states, external).values() if status != DONE
    )


def epic_signal(
    states: Mapping[str, str],
    journaled: str | None,
    *,
    external: Iterable[str] = (),
) -> str | None:
    """The signal these states call for, or *journaled* when they call for none.

    Only the COMPLETE arm is derived. An epic with no MEMBER states — no
    nodes at all, or nothing but boundary copies of another epic's — gets the
    journaled reading too.
    """
    members = member_states(states, external)
    if not members:
        return journaled
    if remaining_count(members) == 0:
        return COMPLETE_SIGNAL
    return journaled
