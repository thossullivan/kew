"""Bring a reviewed branch current with its base when it stops merging cleanly.

This module is the driver's own merge-main step.

``integrated``
    The base is in and the head moved (or ``kew resolve`` found the PR already
    mergeable, i.e. the ``DIRTY`` fact was stale). The node keeps its review
    status, so the next tick reads the new head and acts on it.
``conflicted``
    The integration left conflicts nothing could resolve. The node is HELD with
    the conflicting paths named. The branch is untouched.
``failed``
    The step could not run at all: no PR number, a refused checkout, a rejected
    push, a raised seam. Also HELD, naming what failed.
``head_moved``
    The PR's head is no longer the one the stage checked for an operator,
    so ``kew resolve`` ran nothing. Not a hold and not a step: the
    node waits, and the next tick re-reads the new head and decides again.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from kew.epic_holds import (
    BASE_INTEGRATION_CONFLICT_HOLD_PREFIX,
    BASE_INTEGRATION_FAILED_HOLD_PREFIX,
)

if TYPE_CHECKING:
    from kew.config import DispatchConfig
    from kew.graph.driver.facts import NodeFacts
    from kew.run_store import RunRecord, RunStore

_logger = logging.getLogger(__name__)

#: GitHub's ``mergeStateStatus`` for a head that no longer merges into its base.
#: The ONLY state this step acts on.
DIRTY_MERGE_STATE = "DIRTY"

#: Hold reasons. Both are operator-facing and sticky: the node is not re-tried
#: every tick.
INTEGRATION_CONFLICT_HOLD = BASE_INTEGRATION_CONFLICT_HOLD_PREFIX
INTEGRATION_FAILED_HOLD = BASE_INTEGRATION_FAILED_HOLD_PREFIX

#: How many conflicting paths a hold reason names before it summarizes the rest.
MAX_NAMED_PATHS = 10


#: How many merge-main steps in a row the driver spends on one node WITHOUT the
#: head moving before it stops and HOLDs.
MAX_CONSECUTIVE_STEPS = 3

#: ``RunRecord.error_category`` of the marker row an integrated step leaves.
STEP_MARKER_CATEGORY = "base_integration_step"

#: Prefix of a marker row's ``title``; the head the step READ follows it.
MARKER_TITLE_PREFIX = "merge-main step at "
MARKER_HEAD_CHARS = 12

#: ``RunRecord.error_category`` of the row written when the bound is spent. It
#: ENDS the streak as well as recording it.
STEP_EXHAUSTED_CATEGORY = "base_integration_exhausted"


#: What the merge-main step records instead of running on a branch an
#: operator owns: the outcome's ``refused`` reason, and the ``reason``
#: of the :data:`INTEGRATION_SKIPPED_EVENT` audit row.
OPERATOR_OWNED_SKIP = "operator-owned: integration skipped"

#: What the step records when the PR's head moved between the stage's
#: ownership check and the resolve.
HEAD_MOVED_SKIP = "head moved: integration skipped"

#: Audit event of a merge-main step skipped on an operator-owned head, one per
#: head.
INTEGRATION_SKIPPED_EVENT = "base_integration_skipped"

_PUBLICATION_INTENT_EVENT = "publication_intent"
_HEAD_ATTESTATION_EVENT = "publication_head_attested"


def operator_commit_at_head(
    store: RunStore, *, item_id: str, branch: str, head_sha: str
) -> bool:
    """Whether *head_sha* is an operator's commit, newer than kew's last push.

    Two readings, both from kew's own publication record. An operator ran
    ``kew publication attest`` on this head: they pushed their own commits on
    top of a bound head and bound them through that parent chain. Or kew has
    published onto *branch* and none of those publications is this head:
    someone else pushed on top.

    A branch kew never recorded a publication on reads False.
    """
    scopes = {item_id, branch}
    operator_heads: set[str] = set()
    published: set[str] = set()
    for payload in _branch_claims(
        store, _HEAD_ATTESTATION_EVENT, "human", scopes=scopes, branch=branch
    ):
        target = operator_heads if _binds_through_parents(payload) else published
        target.add(payload["commit_sha"])
    if head_sha in operator_heads:
        return True
    published |= {
        payload["commit_sha"]
        for payload in _branch_claims(
            store, _PUBLICATION_INTENT_EVENT, "policy", scopes=scopes, branch=branch
        )
    }
    return bool(published) and head_sha not in published


def _binds_through_parents(payload: dict[str, Any]) -> bool:
    """Whether an attestation binds its head through a parent chain."""
    parents = payload.get("parent_shas")
    if isinstance(parents, list) and any(isinstance(p, str) for p in parents):
        return True
    return isinstance(payload.get("parent_sha"), str)


def _branch_claims(
    store: RunStore, event: str, actor_type: str, *, scopes: set[str], branch: str
) -> list[dict[str, Any]]:
    """The payloads of *actor_type*'s *event* rows under *scopes* that name a
    commit on *branch*."""
    claims: list[dict[str, Any]] = []
    for scope in sorted(scopes):
        rows = store.list_audit_events(
            limit=None, event=event, actor_type=actor_type, item_id=scope
        )
        for row in rows:
            payload = row.payload if isinstance(row.payload, dict) else {}
            commit = payload.get("commit_sha")
            if payload.get("branch") == branch and isinstance(commit, str):
                claims.append(payload)
    return claims


@dataclass(frozen=True)
class BaseIntegrationContext:
    """Everything the merge-main seam needs to bring one PR head current."""

    item_id: str
    issue_num: int
    pr_number: int
    head_sha: str
    base: str


@dataclass(frozen=True)
class BaseIntegrationOutcome:
    """What the merge-main step did."""

    kind: Literal["integrated", "conflicted", "failed", "head_moved"]
    detail: str = ""
    conflicted_paths: tuple[str, ...] = field(default=())


BaseIntegrator = Callable[[BaseIntegrationContext], BaseIntegrationOutcome]


def base_integration_due(facts: NodeFacts) -> bool:
    """True when *facts* say this node's head no longer merges into its base."""
    return (
        (facts.merge_state_status or "").upper() == DIRTY_MERGE_STATE
        and facts.pr_number is not None
        and bool(facts.head_oid)
    )


def run_base_integration(
    item_id: str,
    facts: NodeFacts,
    *,
    base: str,
    integrator: BaseIntegrator,
) -> BaseIntegrationOutcome:
    """Call the merge-main seam for one node, fail-closed."""
    assert facts.pr_number is not None  # guarded by `base_integration_due`
    assert facts.head_oid is not None  # guarded by `base_integration_due`
    ctx = BaseIntegrationContext(
        item_id=item_id,
        issue_num=facts.issue_num,
        pr_number=facts.pr_number,
        head_sha=facts.head_oid,
        base=base,
    )
    try:
        return integrator(ctx)
    except Exception as exc:
        _logger.exception(
            "review: merge-main step for %s raised — node held, nothing published",
            item_id,
        )
        return BaseIntegrationOutcome(
            "failed", detail=f"{type(exc).__name__}: {exc}"[:200]
        )


def _named_paths(paths: tuple[str, ...]) -> str:
    named = ", ".join(paths[:MAX_NAMED_PATHS])
    extra = len(paths) - MAX_NAMED_PATHS
    return f"{named} (+{extra} more)" if extra > 0 else named


def base_integration_hold_reason(outcome: BaseIntegrationOutcome, *, base: str) -> str:
    """The durable reason a merge-main step that did not integrate is held under."""
    if outcome.kind == "conflicted":
        where = (
            f" in {_named_paths(outcome.conflicted_paths)}"
            if outcome.conflicted_paths
            else ""
        )
        detail = f" ({outcome.detail})" if outcome.detail else ""
        return (
            f"{INTEGRATION_CONFLICT_HOLD}: {base} no longer merges into this PR "
            f"branch and the conflicts{where} were not resolved{detail}. Resolve "
            "them on the branch, then unhold the node."
        )
    return (
        f"{INTEGRATION_FAILED_HOLD}: merging {base} into this PR branch could "
        f"not be completed ({outcome.detail or 'no detail reported'}). The "
        "branch is unchanged."
    )


def base_integration_exhausted_hold_reason(
    *, base: str, attempts: int, head_sha: str
) -> str:
    """The reason a node is held once the step's bound is spent."""
    return (
        f"{INTEGRATION_FAILED_HOLD}: the merge-main step ran {attempts} times in "
        f"a row for this PR and reported success each time, but the head never "
        f"moved off {head_sha[:MARKER_HEAD_CHARS]} and the branch still "
        f"does not merge into {base}. Nothing further is retried automatically. "
        "Integrate the base on the branch yourself, then unhold the node."
    )


def marker_head(record: RunRecord) -> str:
    """The head a marker row was written at, or ``""`` for any other row."""
    if record.error_category != STEP_MARKER_CATEGORY:
        return ""
    if not record.title.startswith(MARKER_TITLE_PREFIX):
        return ""
    return record.title[len(MARKER_TITLE_PREFIX) :].strip().lower()


def consecutive_base_integrations(
    store: RunStore, item_id: str, *, head_sha: str
) -> int:
    """Merge-main steps at the END of this node's history that never moved it."""
    from kew.run_store import RESOLVE_RUN_KIND

    wanted = head_sha[:MARKER_HEAD_CHARS].lower()
    streak = 0
    for record in reversed(store.list_by_item(item_id)):
        if record.error_category == STEP_EXHAUSTED_CATEGORY:
            break
        if record.error_category == STEP_MARKER_CATEGORY:
            if marker_head(record) != wanted:
                break
            streak += 1
            continue
        if record.run_kind == RESOLVE_RUN_KIND:
            continue
        break
    return streak


def record_base_integration_step(
    store: RunStore,
    config: DispatchConfig,
    *,
    item_id: str,
    issue_num: int,
    head_sha: str,
    exhausted: bool = False,
) -> None:
    """Leave the durable row that bounds the step — it has no other trace."""
    from kew.ids import branch_slug
    from kew.run_store import RESOLVE_RUN_KIND, RunRecord

    now = datetime.now(UTC)
    category = STEP_EXHAUSTED_CATEGORY if exhausted else STEP_MARKER_CATEGORY
    store.save(
        RunRecord(
            run_id=str(uuid.uuid4()),
            issue_num=issue_num,
            item_id=item_id,
            branch=f"{config.branches.prefix}{branch_slug(item_id)}",
            status="failure" if exhausted else "success",
            exit_code=1 if exhausted else 0,
            started_at=now,
            finished_at=now,
            error_category=category,
            run_kind=RESOLVE_RUN_KIND,
            repo=config.project.repo or None,
            title=f"{MARKER_TITLE_PREFIX}{head_sha[:MARKER_HEAD_CHARS].lower()}",
        )
    )
