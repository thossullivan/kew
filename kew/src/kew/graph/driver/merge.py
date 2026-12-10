"""Approval-gated, CI-green merge pass.

NON-NEGOTIABLE #4: the only trigger for a merge is a *verified human PR
approval* — GitHub's own `reviewDecision`/`latestReviews` computation. A
label (``ready-to-merge``, ``auto-mergeable``, or any other) NEVER
contributes to that decision. There is no autonomous, no-human merge path in
this module, and none should be added.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from kew.audit import Actor, emit
from kew.ci_checks import AWAITING_APPROVAL_EVIDENCE, HUMAN_MERGE_EVIDENCE
from kew.claim_retention import LINEAR_CLAIM_RECOVERY, record_retained_claim
from kew.epic_holds import (
    CI_PENDING_HOLD_REASON,
    ci_pending_hold_reason,
    holds_node_out_of_frontier,
    is_ci_pending_hold,
)
from kew.epic_node_states import MERGED_NOT_CLOSED_REASON
from kew.graph.driver.facts import (
    GitHubFactsReader,
    NodeFacts,
    RepositoryPermission,
    RunFn,
)
from kew.graph.driver.merge_queue import (
    MERGE_VERIFY_HEAD_MOVED,
    MERGE_VERIFY_HEAD_UNREADABLE,
    MERGE_VERIFY_NO_BRANCH,
    MergeVerifier,
    MergeVerifyResult,
    _unchecked_refusal,
)
from kew.ids import GITHUB_ID_RE, InvalidItemIdError, validate_item_id
from kew.merge_verdict import (
    MERGE_VERDICT_REFUSED,
    OVERRIDABLE_REFUSALS,
    REFUSED_NEEDS_CHANGES,
    judge_head,
)
from kew.pr_text import break_closing_references
from kew.review_residuals import acceptance_on_record
from kew.run_store import RunStore
from kew.subprocess_utils import run as _default_run

if TYPE_CHECKING:
    from kew.linear.tracker import LinearTracker
    from kew.run_store import ReviewRound

_logger = logging.getLogger(__name__)

MergeAction = Literal["merged", "held", "stuck", "skip"]

_VERDICT_READY = "READY"

# Skip reasons the blocking-mode governed-review invariant returns when a
# policy-covered candidate must NOT merge.
REVIEW_SKIP_NOT_READY = "review-not-ready"
REVIEW_SKIP_HEAD_MOVED = "review-head-moved"
REVIEW_SKIP_STALE_APPROVAL = "review-stale-approval"

#: The one merge verdict rule's standing-verdict skips: a NEEDS_CHANGES
#: or NEEDS_FULL attested on the head awaits re-review, exactly like a
#: non-READY round.
MERGE_VERDICT_SKIPS = frozenset(
    f"{MERGE_VERDICT_REFUSED}-{code}" for code in OVERRIDABLE_REFUSALS
)

REVIEW_BLOCK_REASONS = (
    frozenset(
        {REVIEW_SKIP_NOT_READY, REVIEW_SKIP_HEAD_MOVED, REVIEW_SKIP_STALE_APPROVAL}
    )
    | MERGE_VERDICT_SKIPS
)

# The issue label the dispatcher adds when a node's PR opens for review
# (`config.labels.pr_pending_review`).
_PENDING_REVIEW_LABEL = "pr-pending-review"

# The verdict reason `_handle_merged` returns once it has done the terminal
# bookkeeping for a PR that merged out-of-band.
MERGED_OUT_OF_BAND_REASON = "already-merged-out-of-band"

#: GitHub has not finished computing the PR's mergeability. A held verdict that
#: clears itself: no hold row is written, so there is no stall clock, and the
#: next pass re-polls a fresh answer.
MERGEABILITY_UNKNOWN_REASON = "mergeability-unknown"

#: The held verdict `_head_checks_hold` writes while the head's own check runs
#: are still in progress — or while `gh` could not be read, which
#: `GitHubFactsReader.head_checks` reports as ``pending`` too.
CI_PENDING_VERDICT_PREFIX = "ci-pending: "

#: The same still-pending read over a node an earlier red-CI pass already holds
#: on a sticky ``ci_pending`` row. NOT self-healing — the row, and the stall
#: clock that reads it, are live.
STICKY_CI_PENDING_VERDICT_PREFIX = "ci-pending-held: "


def is_self_healing_hold(reason: str) -> bool:
    """Whether a ``held`` reason is one GitHub clears by itself."""
    return reason == MERGEABILITY_UNKNOWN_REASON or reason.startswith(
        CI_PENDING_VERDICT_PREFIX
    )


@dataclass(frozen=True)
class MergeVerdict:
    """The outcome of classifying/acting on one graph node in a merge pass."""

    node_id: str
    action: MergeAction
    reason: str
    held_reason: str | None = None


def _author_login(pr: dict[str, Any]) -> str | None:
    author = pr.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    return login if isinstance(login, str) and login else None


@dataclass(frozen=True)
class ApprovalDecision:
    """Evidence resolved once for a single merge decision."""

    review: dict[str, Any]
    reviewer: str
    actor_type: str
    permission: str


PermissionResolver = Callable[[str], RepositoryPermission | None]
_MERGE_PERMISSIONS = frozenset({"write", "maintain", "admin"})


def _latest_approval(pr: dict[str, Any]) -> dict[str, Any] | None:
    approvals = [
        review
        for review in pr.get("latestReviews") or []
        if isinstance(review, dict) and review.get("state") == "APPROVED"
    ]
    if not approvals:
        return None

    def submitted_at(review: dict[str, Any]) -> str:
        value = review.get("submittedAt")
        return value if isinstance(value, str) else ""

    return max(approvals, key=submitted_at)


def _human_reviewer_login(review: dict[str, Any], pr_author: str) -> str | None:
    login = _author_login(review)
    review_author = review.get("author")
    if login is None or login == pr_author or not isinstance(review_author, dict):
        return None
    typename = review_author.get("__typename")
    is_bot = review_author.get("is_bot")
    if typename == "Bot" or is_bot is True:
        return None
    return login if typename == "User" or is_bot is False else None


def _authorized_permission(
    login: str, resolve_permission: PermissionResolver
) -> RepositoryPermission | None:
    try:
        evidence = resolve_permission(login)
    except Exception:
        return None
    if evidence is None or evidence.login != login or evidence.actor_type != "User":
        return None
    return evidence if evidence.permission in _MERGE_PERMISSIONS else None


def _approval_decision(
    pr: dict[str, Any],
    approvers: list[str],
    resolve_permission: PermissionResolver,
) -> ApprovalDecision | None:
    """Resolve one fail-closed human approval and its current authority.

    A verified approval requires ALL of:
      - GitHub's current review decision is APPROVED.
      - The newest latest approving review has a present, non-author User.
      - A fresh permission read grants write, maintain, or admin.
      - A configured allowlist additionally contains the reviewer.
    """
    if pr.get("reviewDecision") != "APPROVED":
        return None
    author = _author_login(pr)
    review = _latest_approval(pr)
    if author is None or review is None:
        return None
    login = _human_reviewer_login(review, author)
    if login is None:
        return None
    if approvers and login not in approvers:
        return None
    evidence = _authorized_permission(login, resolve_permission)
    if evidence is None:
        return None
    return ApprovalDecision(review, login, evidence.actor_type, evidence.permission)


def is_verified_approval(
    pr: dict[str, Any],
    approvers: list[str],
    resolve_permission: PermissionResolver | None = None,
) -> bool:
    """True iff `pr` carries a genuine, non-author, human-verified approval.

    Missing permission resolution fails closed. A label never contributes.
    """
    if resolve_permission is None:
        return False
    return _approval_decision(pr, approvers, resolve_permission) is not None


def _strip_pending_review_label(
    issue_num: int, *, repo: str, run: RunFn, label: str
) -> None:
    """Remove a stale `pr-pending-review` label after a closed-unmerged PR."""
    run(
        [
            "gh",
            "issue",
            "edit",
            str(issue_num),
            "--repo",
            repo,
            "--remove-label",
            label,
        ],
        check=False,
    )


def _clear_hold_and_strip_label(
    item_id: str,
    *,
    provider: str,
    repo: str,
    run: RunFn,
    store: RunStore,
    pending_review_label: str,
) -> None:
    """Post-terminal bookkeeping for a PR that's already MERGED or CLOSED."""
    _clear_hold(store, item_id, provider=provider)
    if provider == "github":
        _strip_pending_review_label(
            int(item_id), repo=repo, run=run, label=pending_review_label
        )


def _handle_merged(
    node_id: str,
    *,
    item_id: str,
    facts_key: int | str,
    provider: str,
    tracker: LinearTracker | None,
    reader: GitHubFactsReader,
    repo: str,
    run: RunFn,
    store: RunStore,
    pending_review_label: str,
) -> MergeVerdict:
    """Terminal bookkeeping for a PR kew observes already MERGED (out-of-band).

    A failed close returns ``stuck / merged-not-closed``.
    """
    _clear_hold_and_strip_label(
        item_id,
        provider=provider,
        repo=repo,
        run=run,
        store=store,
        pending_review_label=pending_review_label,
    )
    if not _verify_closed(
        item_id,
        facts_key,
        repo=repo,
        reader=reader,
        run=run,
        tracker=tracker,
    ):
        return MergeVerdict(node_id, "stuck", MERGED_NOT_CLOSED_REASON)
    return MergeVerdict(node_id, "skip", MERGED_OUT_OF_BAND_REASON)


def _handle_closed_unmerged(
    node_id: str,
    *,
    item_id: str,
    provider: str,
    tracker: LinearTracker | None,
    repo: str,
    run: RunFn,
    store: RunStore,
    pending_review_label: str,
) -> MergeVerdict:
    """Clear stale holds for a closed PR and retain the Linear claim."""
    if tracker is not None:
        _clear_hold_and_strip_label(
            item_id,
            provider=provider,
            repo=repo,
            run=run,
            store=store,
            pending_review_label=pending_review_label,
        )
        record_retained_claim(store, item_id, reason="closed-unmerged")
        _logger.warning(
            "Linear claim retained for %s: %s", item_id, LINEAR_CLAIM_RECOVERY
        )
    return MergeVerdict(node_id, "stuck", "closed-unmerged")


def _verify_closed(
    item_id: str,
    facts_key: int | str,
    *,
    repo: str,
    reader: GitHubFactsReader,
    run: RunFn,
    tracker: LinearTracker | None,
) -> bool:
    """Ensure the work item is CLOSED after a successful merge."""
    # The reader is provider-dispatched: the GitHub reader takes an int key,
    # the Linear reader a str item id. facts_key is the matching type at
    # runtime; the shared param is typed GitHubFactsReader (int) for both.
    if reader.issue_facts(facts_key).state == "CLOSED":  # type: ignore[arg-type]
        return True
    if tracker is not None:
        tracker.close(item_id)
    else:
        run(
            [
                "gh",
                "issue",
                "close",
                str(facts_key),
                "--repo",
                repo,
                "--reason",
                "completed",
            ],
            check=False,
        )
    return reader.issue_facts(facts_key).state == "CLOSED"  # type: ignore[arg-type]


def _attest(
    store: RunStore,
    *,
    issue_num: int,
    item_id: str,
    repo: str,
    reviewer: str,
    actor_type: str,
    permission: str,
    pr_number: int,
    sha: str,
) -> None:
    """Write the merge attestation. `trigger` is always "approval".

    ``item_id`` addresses the event by durable work-item key; ``issue_num``
    stays the 0-sentinel for a non-numeric tracker.
    """
    emit(
        store,
        "epic_merge",
        actor=Actor("human", reviewer),
        issue_num=issue_num,
        item_id=item_id,
        repo=repo,
        payload={
            "trigger": "approval",
            "actor": reviewer,
            "actor_type": actor_type,
            "permission": permission,
            "sha": sha,
            "pr": pr_number,
        },
    )


def _hold_node(
    store: RunStore, epic_ref: str, item_id: str, reason: str, *, provider: str
) -> None:
    """Hold via the item-id façade for GitHub (issue number rides as its str)
    or the item-keyed method for a non-numeric tracker."""
    if provider == "github":
        store.hold_epic_node(epic_ref, item_id, reason)
    else:
        store.hold_epic_node_item(epic_ref, item_id, reason)


def _hold_ci_pending(
    store: RunStore,
    epic_ref: str,
    item_id: str,
    *,
    provider: str,
    merge_state: str | None = None,
) -> None:
    """Write the merge pass's own ``ci_pending`` hold — never over someone else's.

    ``merge_state`` is GitHub's ``mergeStateStatus`` when this pass read one, and
    it rides along on the reason (``ci_pending:dirty``, ``ci_pending:behind``).
    """
    existing = next(
        (h.reason for h in store.list_epic_holds(epic_ref) if h.item_id == item_id),
        None,
    )
    if not is_ci_pending_hold(existing) and holds_node_out_of_frontier(existing):
        _logger.info(
            "epic %s: not downgrading hold %r to %s — the node is already held "
            "for a reason this pass does not own",
            item_id,
            existing,
            CI_PENDING_HOLD_REASON,
        )
        return
    _hold_node(
        store,
        epic_ref,
        item_id,
        ci_pending_hold_reason(merge_state),
        provider=provider,
    )


def _clear_hold(store: RunStore, item_id: str, *, provider: str) -> None:
    if provider == "github":
        store.clear_epic_hold(item_id)
    else:
        store.clear_epic_hold_item(item_id)


def _squash_argv(pr_number: int, repo: str, head_oid: str, title: object) -> list[str]:
    """The squash merge, its subject the PR's title when the PR facts carry one."""
    argv = ["gh", "pr", "merge", str(pr_number), "--repo", repo, "--squash"]
    argv += ["--match-head-commit", head_oid]
    folded = " ".join(title.split()) if isinstance(title, str) else ""
    if not folded:
        _logger.warning(
            "merge: PR #%s has no title in its facts; squashing under GitHub's "
            "default subject",
            pr_number,
        )
        return argv
    return [*argv, "--subject", f"{break_closing_references(folded)} (#{pr_number})"]


def _do_merge(
    node_id: str,
    *,
    item_id: str,
    facts_key: int | str,
    provider: str,
    tracker: LinearTracker | None,
    pr_number: int,
    head_oid: str,
    reviewer: str,
    actor_type: str,
    permission: str,
    reader: GitHubFactsReader,
    store: RunStore,
    run: RunFn,
    repo: str,
    pending_review_label: str,
    title: object = None,
) -> MergeVerdict:
    result = run(_squash_argv(pr_number, repo, head_oid, title), check=False)
    if result.returncode != 0:
        if reader.pr_facts(pr_number).get("state") == "MERGED":
            return _handle_merged(
                node_id,
                item_id=item_id,
                facts_key=facts_key,
                provider=provider,
                tracker=tracker,
                reader=reader,
                repo=repo,
                run=run,
                store=store,
                pending_review_label=pending_review_label,
            )
        return MergeVerdict(node_id, "stuck", "merge-failed")

    _clear_hold_and_strip_label(
        item_id,
        provider=provider,
        repo=repo,
        run=run,
        store=store,
        pending_review_label=pending_review_label,
    )

    if not _verify_closed(
        item_id, facts_key, repo=repo, reader=reader, run=run, tracker=tracker
    ):
        return MergeVerdict(node_id, "stuck", MERGED_NOT_CLOSED_REASON)

    _attest(
        store,
        issue_num=int(item_id) if GITHUB_ID_RE.fullmatch(item_id) else 0,
        item_id=item_id,
        repo=repo,
        reviewer=reviewer,
        actor_type=actor_type,
        permission=permission,
        pr_number=pr_number,
        sha=head_oid,
    )
    return MergeVerdict(node_id, "merged", "approved+ci-green")


def _approval_submitted_at(decision: ApprovalDecision) -> str | None:
    """The `submittedAt` of the verified approving review, or None.

    A missing/empty `submittedAt` reads as "no timestamp" → the approval
    cannot be proven fresh, so the gate blocks (fail closed).
    """
    submitted = decision.review.get("submittedAt")
    return submitted if isinstance(submitted, str) and submitted else None


def _approval_postdates(approved_at_iso: str, verdict_at: datetime) -> bool:
    """True iff the approval timestamp is strictly after the verdict's.

    An unparseable or naive approval timestamp fails closed (never postdates) —
    the gate would rather ask for a re-approval than merge on an unprovable one.
    """
    try:
        approved = datetime.fromisoformat(approved_at_iso.replace("Z", "+00:00"))
    except ValueError:
        return False
    if approved.tzinfo is None:
        return False
    return approved > verdict_at


def _review_block_reason(
    latest: ReviewRound | None,
    *,
    head_oid: str,
    decision: ApprovalDecision,
    residuals_accepted: bool = False,
) -> str | None:
    """The governed-review invariant, as a single reason string or None (pass).

    merge only if latest verdict READY ∧ verdict.head_sha == current head SHA ∧
    the approval postdates the verdict. The checks run in that order so the most
    specific "why not" wins: not-ready before head-moved before stale-approval.
    ``residuals_accepted`` is the stop rule's attested acceptance of the latest
    NEEDS_CHANGES round, which reads as READY; the head and approval
    checks still apply to it unchanged.
    """
    ready = latest is not None and (
        latest.verdict == _VERDICT_READY or residuals_accepted
    )
    if latest is None or not ready:
        return REVIEW_SKIP_NOT_READY
    if latest.head_sha != head_oid:
        return REVIEW_SKIP_HEAD_MOVED
    approved_at = _approval_submitted_at(decision)
    if approved_at is None or not _approval_postdates(approved_at, latest.recorded_at):
        return REVIEW_SKIP_STALE_APPROVAL
    return None


def _attest_review_skip(
    store: RunStore,
    *,
    item_id: str,
    repo: str,
    reason: str,
    pr_number: int,
    head_sha: str,
) -> None:
    """Attest a governed-review merge block."""
    emit(
        store,
        "review_merge_blocked",
        actor=Actor("policy", "epic-driver"),
        issue_num=int(item_id) if GITHUB_ID_RE.fullmatch(item_id) else 0,
        item_id=item_id,
        repo=repo,
        payload={"reason": reason, "pr": pr_number, "head_sha": head_sha},
    )


def _node_has_review_hold(store: RunStore, epic_ref: str, item_id: str) -> bool:
    """True iff *item_id* carries a ``review_*`` hold under *epic_ref*."""
    return any(
        h.item_id == item_id and h.reason.startswith("review_")
        for h in store.list_epic_holds(epic_ref)
    )


def _node_has_review_run(store: RunStore, item_id: str) -> bool:
    """True iff a governed-review run was ever recorded for *item_id*."""
    from kew.run_store import REVIEW_RUN_KINDS

    return any(r.run_kind in REVIEW_RUN_KINDS for r in store.list_by_item(item_id))


def _merge_verdict_refusal(store: RunStore, item_id: str, head_oid: str) -> str | None:
    """The one merge verdict rule for *head_oid*, as a skip reason or None."""
    check = judge_head(store, head_oid)
    if check.refusal == REFUSED_NEEDS_CHANGES and _accepted_round_at(
        store, item_id, head_oid
    ):
        check = judge_head(store, head_oid, accepted=True)
    return None if check.refusal is None else f"{MERGE_VERDICT_REFUSED}-{check.refusal}"


def _accepted_round_at(store: RunStore, item_id: str, head_oid: str) -> bool:
    """Whether the node's latest round is an accepted NEEDS_CHANGES on *head_oid*."""
    latest = store.latest_review_round(item_id)
    return (
        latest is not None
        and latest.head_sha == head_oid
        and latest.verdict != _VERDICT_READY
        and acceptance_on_record(store, item_id, latest)
    )


def _is_pre_policy(store: RunStore, epic_ref: str, item_id: str) -> bool:
    """Zero rounds, no review hold and no review run: the PRE_POLICY grandfather."""
    return (
        store.review_round_count(item_id) == 0
        and not _node_has_review_hold(store, epic_ref, item_id)
        and not _node_has_review_run(store, item_id)
    )


def _blocked_merge(
    node_id: str,
    reason: str | None,
    *,
    item_id: str,
    head_oid: str,
    pr_number: int,
    store: RunStore,
    repo: str,
) -> MergeVerdict | None:
    """The attested ``skip`` for a merge gate's *reason*, or None when it passed."""
    if reason is None:
        return None
    _logger.warning(
        "epic %s: merge BLOCKED by the merge gate for %s (PR #%s): %s",
        item_id,
        item_id,
        pr_number,
        reason,
    )
    _attest_review_skip(
        store,
        item_id=item_id,
        repo=repo,
        reason=reason,
        pr_number=pr_number,
        head_sha=head_oid,
    )
    return MergeVerdict(node_id, "skip", reason)


def _verdict_gate(
    node_id: str,
    *,
    item_id: str,
    head_oid: str,
    pr_number: int,
    store: RunStore,
    repo: str,
) -> MergeVerdict | None:
    """The merge gate of an epic whose review is not blocking: the one merge
    verdict rule alone, with no READY round required."""
    return _blocked_merge(
        node_id,
        _merge_verdict_refusal(store, item_id, head_oid),
        item_id=item_id,
        head_oid=head_oid,
        pr_number=pr_number,
        store=store,
        repo=repo,
    )


def _review_gate(
    node_id: str,
    *,
    item_id: str,
    decision: ApprovalDecision,
    head_oid: str,
    pr_number: int,
    store: RunStore,
    repo: str,
    epic_ref: str,
) -> MergeVerdict | None:
    """Blocking-mode governed-review invariant.

    Returns a loud, attested `skip` verdict when a policy-covered candidate must
    NOT merge, or None when the invariant passes OR the node is PRE_POLICY
    grandfathered (no verdict recorded — the flag flipped after it was already in
    review), in which case merge proceeds under the pre-existing approval+CI
    rules.
    """
    reason = None
    if not _is_pre_policy(store, epic_ref, item_id):
        latest = store.latest_review_round(item_id)
        reason = _review_block_reason(
            latest,
            head_oid=head_oid,
            decision=decision,
            # Both the chain event and the round's own mark, never one alone: a
            # half-written acceptance is a state this gate's readers disagree
            # about, so it waits for the review stage to finish it.
            residuals_accepted=acceptance_on_record(store, item_id, latest),
        )
    if reason is None:
        reason = _merge_verdict_refusal(store, item_id, head_oid)
    return _blocked_merge(
        node_id,
        reason,
        item_id=item_id,
        head_oid=head_oid,
        pr_number=pr_number,
        store=store,
        repo=repo,
    )


def _merge_if_still_ready(
    review_gate: Callable[[], MergeVerdict | None],
    merge: Callable[..., MergeVerdict],
    **fresh: Any,
) -> MergeVerdict:
    """Re-run the governed-review gate at the moment of merging, then merge.

    *fresh* overrides what the merge was bound with at classification, such as
    the PR title a verification re-read.
    """
    refusal = review_gate()
    return refusal if refusal is not None else merge(**fresh)


# Head-check states that wait on a human, not on CI.
_HUMAN_CI_GATES = frozenset({"awaiting_approval", "no_evidence"})


def is_human_ci_gate(reason: str) -> bool:
    """Whether a ``skip`` reason is a head-check human gate."""
    return reason.startswith(AWAITING_APPROVAL_EVIDENCE) or (
        reason in HUMAN_MERGE_EVIDENCE
    )


def _has_ci_pending_hold(store: RunStore, epic_ref: str, item_id: str) -> bool:
    """Whether *item_id* already carries a ``ci_pending`` hold ROW."""
    return any(
        hold.item_id == item_id and is_ci_pending_hold(hold.reason)
        for hold in store.list_epic_holds(epic_ref)
    )


def _release_ci_hold(
    store: RunStore, epic_ref: str, item_id: str, *, provider: str
) -> None:
    """Clear only a ``ci_pending`` hold this node carries; others stay."""
    if _has_ci_pending_hold(store, epic_ref, item_id):
        _clear_hold(store, item_id, provider=provider)


def _pending_checks_verdict(
    node_id: str,
    evidence: str,
    *,
    store: RunStore,
    epic_ref: str,
    item_id: str,
) -> MergeVerdict:
    """The held verdict for a head whose own checks are still in progress — or
    whose checks could not be read at all, which ``head_checks`` reports as
    ``pending`` too.
    """
    if _has_ci_pending_hold(store, epic_ref, item_id):
        return MergeVerdict(
            node_id,
            "held",
            f"{STICKY_CI_PENDING_VERDICT_PREFIX}{evidence}",
            CI_PENDING_HOLD_REASON,
        )
    return MergeVerdict(node_id, "held", f"{CI_PENDING_VERDICT_PREFIX}{evidence}")


def _head_checks_hold(
    node_id: str,
    checks: tuple[str, str],
    *,
    store: RunStore,
    epic_ref: str,
    item_id: str,
    provider: str,
) -> MergeVerdict | None:
    """Hold a CLEAN PR whose head's own checks are not green."""
    state, evidence = checks
    if state == "success":
        return None
    if state in _HUMAN_CI_GATES:
        _release_ci_hold(store, epic_ref, item_id, provider=provider)
        return MergeVerdict(node_id, "skip", evidence)
    if state == "pending":
        return _pending_checks_verdict(
            node_id, evidence, store=store, epic_ref=epic_ref, item_id=item_id
        )
    _hold_ci_pending(store, epic_ref, item_id, provider=provider)
    return MergeVerdict(
        node_id, "held", f"ci-{state}: {evidence}", CI_PENDING_HOLD_REASON
    )


def _verified_merge(
    node_id: str,
    *,
    item_id: str,
    pr_number: int,
    pr: dict[str, Any],
    head_oid: str,
    reader: GitHubFactsReader,
    merge_verify: MergeVerifier,
    merge: Callable[..., MergeVerdict],
) -> MergeVerdict:
    """Merge *inside* the merge queue's lease, or refuse."""
    branch = pr.get("headRefName")
    if not isinstance(branch, str) or not branch:
        _logger.error(
            "merge queue: %s has no headRefName on PR #%s — not merging",
            item_id,
            pr_number,
        )
        return MergeVerdict(node_id, "held", MERGE_VERIFY_NO_BRANCH)
    with merge_verify(
        item_id=item_id, pr_number=pr_number, head_oid=head_oid, branch=branch
    ) as verified:
        refusal, fresh = _merge_verify_gate(
            node_id,
            item_id=item_id,
            pr_number=pr_number,
            head_oid=head_oid,
            reader=reader,
            verified=verified,
        )
        if refusal is not None:
            return refusal
        title = fresh.get("title")
        return (
            merge(title=title) if isinstance(title, str) and title.strip() else merge()
        )


def _unrun_checks_gate(
    node_id: str,
    *,
    store: RunStore,
    provider: str,
    epic_ref: str,
    item_id: str,
    head_oid: str,
) -> MergeVerdict | None:
    """Refuse a no-queue merge of a READY that names checks nobody ran."""
    refusal = _unchecked_refusal(
        store,
        provider=provider,
        epic_ref=epic_ref,
        item_id=item_id,
        head_oid=head_oid,
        verify_gate=False,
        ui_checkable=False,
    )
    if refusal is None:
        return None
    return MergeVerdict(node_id, refusal.action, refusal.reason)


def _merge_verify_gate(
    node_id: str,
    *,
    item_id: str,
    pr_number: int,
    head_oid: str,
    reader: GitHubFactsReader,
    verified: MergeVerifyResult,
) -> tuple[MergeVerdict | None, dict[str, Any]]:
    """The serial merge queue's verdict: merge, or refuse to, with the
    PR facts re-read after the verification (empty when it never got there).
    """
    if not verified.ok:
        return MergeVerdict(node_id, verified.action, verified.reason), {}
    fresh = reader.fresh_pr_facts(pr_number)
    current = fresh.get("headRefOid")
    if not isinstance(current, str) or not current:
        _logger.error(
            "merge queue: %s verified but PR #%s's head is unreadable — not merging",
            item_id,
            pr_number,
        )
        return MergeVerdict(node_id, "held", MERGE_VERIFY_HEAD_UNREADABLE), fresh
    if current != head_oid:
        _logger.warning(
            "merge queue: %s head moved from %s to %s during verification — "
            "not merging",
            item_id,
            head_oid[:12],
            current[:12],
        )
        return MergeVerdict(node_id, "skip", MERGE_VERIFY_HEAD_MOVED), fresh
    return None, fresh


def _classify_open(
    node_id: str,
    *,
    item_id: str,
    facts_key: int | str,
    provider: str,
    tracker: LinearTracker | None,
    pr_number: int,
    pr: dict[str, Any],
    base: str,
    epic_ref: str,
    reader: GitHubFactsReader,
    approvers: list[str],
    store: RunStore,
    run: RunFn,
    repo: str,
    blocking_review: bool,
    pending_review_label: str,
    gated_checks: Sequence[str],
    merge_verify: MergeVerifier | None,
) -> MergeVerdict:
    decision = _approval_decision(pr, approvers, reader.repository_permission)
    if decision is None:
        return MergeVerdict(node_id, "skip", "awaiting-approval")

    # Governed-review invariant: in blocking mode a policy-covered candidate
    # merges only against a current, evidenced READY verdict with a fresh
    # approval. In every mode the one merge verdict rule applies too.
    gate_facts: dict[str, Any] = {
        "item_id": item_id,
        "head_oid": str(pr.get("headRefOid")),
        "pr_number": pr_number,
        "store": store,
        "repo": repo,
    }
    review_gate: Callable[[], MergeVerdict | None] = (
        partial(
            _review_gate, node_id, decision=decision, epic_ref=epic_ref, **gate_facts
        )
        if blocking_review
        else partial(_verdict_gate, node_id, **gate_facts)
    )
    blocked = review_gate()
    if blocked is not None:
        return blocked

    if reader.required_checks_green(base, pr):
        not_ran = _head_checks_hold(
            node_id,
            reader.head_checks(str(pr.get("headRefOid")), gated_checks),
            store=store,
            epic_ref=epic_ref,
            item_id=item_id,
            provider=provider,
        )
        if not_ran is not None:
            return not_ran
        merge = partial(
            _merge_if_still_ready,
            review_gate,
            partial(
                _do_merge,
                node_id,
                item_id=item_id,
                facts_key=facts_key,
                provider=provider,
                tracker=tracker,
                pr_number=pr_number,
                head_oid=str(pr.get("headRefOid")),
                reviewer=decision.reviewer,
                actor_type=decision.actor_type,
                permission=decision.permission,
                reader=reader,
                store=store,
                run=run,
                repo=repo,
                pending_review_label=pending_review_label,
                title=pr.get("title"),
            ),
        )
        if merge_verify is None:
            unrun = _unrun_checks_gate(
                node_id,
                store=store,
                provider=provider,
                epic_ref=epic_ref,
                item_id=item_id,
                head_oid=str(pr.get("headRefOid")),
            )
            return unrun if unrun is not None else merge()
        return _verified_merge(
            node_id,
            item_id=item_id,
            pr_number=pr_number,
            pr=pr,
            head_oid=str(pr.get("headRefOid")),
            reader=reader,
            merge_verify=merge_verify,
            merge=merge,
        )

    merge_state = pr.get("mergeStateStatus")
    if merge_state == "UNKNOWN":
        return MergeVerdict(node_id, "held", MERGEABILITY_UNKNOWN_REASON)

    _hold_ci_pending(
        store, epic_ref, item_id, provider=provider, merge_state=str(merge_state)
    )
    return MergeVerdict(
        node_id,
        "held",
        f"ci-{str(merge_state).lower()}",
        ci_pending_hold_reason(str(merge_state)),
    )


def _classify_node(
    node_id: str,
    *,
    repo: str,
    base: str,
    epic_ref: str,
    provider: str,
    tracker: LinearTracker | None,
    reader: GitHubFactsReader,
    approvers: list[str],
    store: RunStore,
    run: RunFn,
    blocking_review: bool,
    pending_review_label: str,
    gated_checks: Sequence[str],
    merge_verify: MergeVerifier | None,
    observed: NodeFacts | None = None,
) -> MergeVerdict:
    try:
        item_id = validate_item_id(node_id, provider)
    except InvalidItemIdError:
        return MergeVerdict(node_id, "stuck", "non-int-id")

    facts_key: int | str = int(item_id) if provider == "github" else item_id

    # Provider-dispatched key (int for GitHub, str item id for Linear). The
    # shared reader param is typed as the GitHub one.
    facts = (
        observed if observed is not None else reader.issue_facts(facts_key)  # type: ignore[arg-type]
    )
    if facts.pr_number is None:
        return MergeVerdict(node_id, "skip", "no-pr")

    pr = reader.pr_facts(facts.pr_number)  # fetched exactly once per node
    state = pr.get("state")

    if state == "MERGED":
        return _handle_merged(
            node_id,
            item_id=item_id,
            facts_key=facts_key,
            provider=provider,
            tracker=tracker,
            reader=reader,
            repo=repo,
            run=run,
            store=store,
            pending_review_label=pending_review_label,
        )
    if state == "CLOSED":
        return _handle_closed_unmerged(
            node_id,
            item_id=item_id,
            provider=provider,
            tracker=tracker,
            repo=repo,
            run=run,
            store=store,
            pending_review_label=pending_review_label,
        )
    if state != "OPEN":
        return MergeVerdict(node_id, "stuck", "pr-state-unknown")

    return _classify_open(
        node_id,
        item_id=item_id,
        facts_key=facts_key,
        provider=provider,
        tracker=tracker,
        pr_number=facts.pr_number,
        pr=pr,
        base=base,
        epic_ref=epic_ref,
        reader=reader,
        approvers=approvers,
        store=store,
        run=run,
        repo=repo,
        blocking_review=blocking_review,
        pending_review_label=pending_review_label,
        gated_checks=gated_checks,
        merge_verify=merge_verify,
    )


def merge_pass(
    nodes: list[str],
    *,
    repo: str,
    base: str,
    epic_ref: str,
    reader: GitHubFactsReader,
    approvers: list[str],
    store: RunStore,
    run: RunFn | None = None,
    tracker: LinearTracker | None = None,
    blocking_review: bool = False,
    pending_review_label: str = _PENDING_REVIEW_LABEL,
    gated_checks: Sequence[str],
    merge_verify: MergeVerifier | None = None,
    observed: Mapping[str, NodeFacts] | None = None,
) -> list[MergeVerdict]:
    """Classify (and act on) each node id in `nodes` for this merge pass.

    One `MergeVerdict` per node, in input order. When *tracker* is a
    ``LinearTracker`` the node ids are validated as Linear item ids and the
    post-merge close goes through ``tracker.close``; otherwise the GitHub path
    (numeric ids, ``gh issue close``) runs unchanged.

    When *blocking_review* is True (a review-enabled BLOCKING epic), every
    policy-covered OPEN candidate is additionally gated by the governed-review
    invariant: merge only against a current, evidenced READY verdict with a
    fresh approval. PRE_POLICY nodes (no verdict) are unaffected. Every OPEN
    candidate, in any mode and grandfathered or not, is gated by the one merge
    verdict rule: no merge while the newest real verdict attested for its head
    is NEEDS_CHANGES or NEEDS_FULL.

    When *merge_verify* is wired (``[epic] merge_queue``), the last gate before
    each merge is the serial merge queue: the base merged into this head must
    pass the project's verify command, one candidate at a time, and the merge
    itself runs while the queue's lease is still held.
    Candidates are classified in input order, which the tick sorts, so the
    queue's order is the epic's node order.

    *observed* is the tick's own facts per node id, read once by its overlay;
    a node in it is classified on those rather than re-reading its issue.
    """
    provider = "linear" if tracker is not None else "github"
    run_fn = run or getattr(reader, "run", _default_run)
    return [
        _classify_node(
            node_id,
            repo=repo,
            base=base,
            epic_ref=epic_ref,
            provider=provider,
            tracker=tracker,
            reader=reader,
            approvers=approvers,
            store=store,
            run=run_fn,
            blocking_review=blocking_review,
            pending_review_label=pending_review_label,
            gated_checks=gated_checks,
            merge_verify=merge_verify,
            observed=(observed or {}).get(node_id),
        )
        for node_id in nodes
    ]
