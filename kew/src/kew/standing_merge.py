"""Decide, fail-closed, whether a change may merge under the standing rule.

A change merges without a person only when the operator turned on both
``[policy] enforce`` and ``[policy] standing_rule_auto_merge``, the host-computed
tier is one ``[policy] auto_merge_tiers`` names and merges by standing rule, CI
passed on the head, and the offline review of ``base...head`` is ``READY`` with
no integrity flag and no missing proof. Anything else is a refusal that names
every condition it failed. ``critical`` never merges this way.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from kew.audit import Actor, emit, resolve_actor
from kew.config import DispatchConfig
from kew.govern_review import READY, ReviewReport, ReviewRequest, review_range
from kew.proof_gate import ProofGateVerdict
from kew.risk_tier import MERGE_MODE_STANDING, TIER_CRITICAL
from kew.run_store import RunStore

__all__ = [
    "CI_NOT_PASSED",
    "INTEGRITY_FLAGS_PRESENT",
    "POLICY_ENFORCE_DISABLED",
    "PROOFS_MISSING",
    "STANDING_RULE_DISABLED",
    "STANDING_RULE_MERGED_EVENT",
    "STANDING_RULE_REFUSED_EVENT",
    "TIER_NOT_IN_AUTO_MERGE_TIERS",
    "TIER_REQUIRES_HUMAN_REVIEW",
    "VERDICT_NOT_READY",
    "StandingMergeDecision",
    "StandingMergeRefused",
    "evaluate_standing_merge",
    "proof_names_for_verdict",
    "record_standing_merge_decision",
]

STANDING_RULE_MERGED_EVENT = "standing_rule_merged"
STANDING_RULE_REFUSED_EVENT = "standing_rule_refused"

POLICY_ENFORCE_DISABLED = "policy_enforce_disabled"
STANDING_RULE_DISABLED = "standing_rule_disabled"
TIER_REQUIRES_HUMAN_REVIEW = "tier_requires_human_review"
TIER_NOT_IN_AUTO_MERGE_TIERS = "tier_not_in_auto_merge_tiers"
CI_NOT_PASSED = "ci_not_passed"
INTEGRITY_FLAGS_PRESENT = "integrity_flags_present"
PROOFS_MISSING = "proofs_missing"
VERDICT_NOT_READY = "verdict_not_ready"


def proof_names_for_verdict(verdict: ProofGateVerdict) -> tuple[str, ...]:
    """Return the policy names a passing receipt satisfies, in priority order."""
    if not verdict.passed:
        return ()
    names = {
        "invariant": ("invariants", "invariant"),
        "formal": ("formal",),
        "behavioral": ("behavioral_ui", "behavioral"),
    }.get(verdict.kind or "", ())
    prover = verdict.prover.strip() if isinstance(verdict.prover, str) else ""
    return tuple(dict.fromkeys((*names, prover))) if prover else names


class StandingMergeRefused(RuntimeError):
    """A merge was asked to be recorded for a decision that refused it."""


@dataclass(frozen=True)
class StandingMergeDecision:
    """One standing-rule verdict on ``base...head``.

    ``eligible`` is true exactly when ``reasons`` is empty. ``reasons`` lists
    every failed condition in a fixed order, from the policy switches through
    the tier and CI to the review.
    """

    eligible: bool
    tier: str
    merge_mode: str
    verdict: str
    reasons: tuple[str, ...]
    integrity_flags: tuple[str, ...]
    missing_proofs: tuple[str, ...]
    base_sha: str
    head_sha: str

    def payload(self) -> dict[str, Any]:
        """The schema-1 document, with tuples as lists."""
        return {"schema": 1} | {
            name: list(value) if isinstance(value, tuple) else value
            for name, value in asdict(self).items()
        }


def _refusal_reasons(
    report: ReviewReport, config: DispatchConfig, *, ci_passed: bool
) -> tuple[str, ...]:
    policy = config.policy
    requires_human = (
        report.tier == TIER_CRITICAL or report.merge_mode != MERGE_MODE_STANDING
    )
    failed = (
        (policy.enforce is not True, POLICY_ENFORCE_DISABLED),
        (policy.standing_rule_auto_merge is not True, STANDING_RULE_DISABLED),
        (requires_human, TIER_REQUIRES_HUMAN_REVIEW),
        (
            not requires_human and report.tier not in policy.auto_merge_tiers,
            TIER_NOT_IN_AUTO_MERGE_TIERS,
        ),
        (ci_passed is not True, CI_NOT_PASSED),
        (report.integrity_flags != (), INTEGRITY_FLAGS_PRESENT),
        (report.missing_proofs != (), PROOFS_MISSING),
        (report.verdict != READY, VERDICT_NOT_READY),
    )
    return tuple(reason for refused, reason in failed if refused)


def evaluate_standing_merge(
    repo_dir: Path,
    base: str,
    head: str,
    config: DispatchConfig,
    *,
    satisfied_proofs: tuple[str, ...] | list[str] = (),
    ci_passed: bool = False,
    item_id: str | None = None,
    pr_url: str | None = None,
) -> StandingMergeDecision:
    """Review ``base...head`` offline and decide whether it may merge unattended.

    Reads the repository and writes nothing; no model runs and nothing is
    fetched. ``satisfied_proofs`` are taken as given. Raises
    :class:`kew.govern_review.CouldNotReview` when the repository or a ref is
    unreadable, so no decision is ever made without a review.
    """
    report = review_range(
        ReviewRequest(
            repo_dir=repo_dir,
            config=config,
            base=base,
            head=head,
            item_id=item_id,
            pr_url=pr_url,
            satisfied=tuple(satisfied_proofs),
            shadow=False,
        )
    )
    reasons = _refusal_reasons(report, config, ci_passed=ci_passed)
    return StandingMergeDecision(
        eligible=not reasons,
        tier=report.tier,
        merge_mode=report.merge_mode,
        verdict=report.verdict,
        reasons=reasons,
        integrity_flags=report.integrity_flags,
        missing_proofs=report.missing_proofs,
        base_sha=report.base_sha,
        head_sha=report.head_sha,
    )


def _append_decision(
    store: RunStore,
    event: str,
    decision: StandingMergeDecision,
    *,
    item_id: str | None,
    pr_url: str | None,
) -> None:
    emit(
        store,
        event,
        actor=Actor("operator", resolve_actor().id),
        item_id=item_id,
        payload=decision.payload() | {"pr_url": pr_url},
        strict=True,
    )


def record_standing_merge_decision(
    store: RunStore,
    decision: StandingMergeDecision,
    *,
    item_id: str | None,
    pr_url: str | None,
    merged: bool = False,
) -> None:
    """Append the decision to the hash-chained audit ledger.

    ``merged=True`` writes ``standing_rule_merged`` and is allowed only for an
    eligible decision: for any other it raises :class:`StandingMergeRefused`
    and writes nothing. ``merged=False`` writes ``standing_rule_refused``. A
    write the ledger does not confirm raises.
    """
    if not merged:
        _append_decision(
            store,
            STANDING_RULE_REFUSED_EVENT,
            decision,
            item_id=item_id,
            pr_url=pr_url,
        )
        return
    if not decision.eligible:
        raise StandingMergeRefused(
            "a refused decision cannot be recorded as merged: "
            + ", ".join(decision.reasons)
        )
    _append_decision(
        store, STANDING_RULE_MERGED_EVENT, decision, item_id=item_id, pr_url=pr_url
    )
