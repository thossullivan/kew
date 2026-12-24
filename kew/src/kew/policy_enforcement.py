"""Offline pre-review policy enforcement over risk tiers and test/spec integrity.

Evaluates a ``base...head`` commit range through :func:`kew.govern_review.review_range`
without network calls, model calls, or repository git hooks, and turns blocking
integrity defects into :class:`~kew.review_contract.GateFinding` entries when
``[policy] enforce = true`` is enabled.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from kew.config import DispatchConfig
from kew.govern_review import (
    LIVE_DECISION,
    NEEDS_CHANGES,
    ReviewFinding,
    ReviewRequest,
    Verdict,
    review_range,
)
from kew.review_contract import PRE_REVIEW_GATE_LOCATION, GateFinding
from kew.risk_tier import MERGE_MODE_HUMAN
from kew.shadow import (
    ShadowObservation,
    append_shadow_observation,
    evaluate_policy_shadow,
    shadow_journal_path,
)

__all__ = [
    "POLICY_GATE_NAME",
    "PolicyEnforcementVerdict",
    "evaluate_policy_enforcement",
    "format_policy_enforcement_findings",
    "record_policy_shadow_observation",
]

POLICY_GATE_NAME = "policy.enforce"
_MAX_POLICY_FINDINGS = 20

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PolicyEnforcementVerdict:
    """Deterministic pre-review policy verdict computed offline from a commit range."""

    tier: str
    merge_mode: str
    verdict: Verdict
    integrity_flags: tuple[str, ...]
    missing_proofs: tuple[str, ...]
    findings: tuple[ReviewFinding, ...]
    blocked: bool
    human_review_required: bool
    base_sha: str = ""
    head_sha: str = ""
    touched_paths: tuple[str, ...] = ()
    escalation_reasons: tuple[str, ...] = ()


def evaluate_policy_enforcement(
    repo_dir: Path,
    base: str,
    head: str,
    config: DispatchConfig,
    *,
    satisfied: Iterable[str] = (),
    item_id: str | None = None,
    pr_url: str | None = None,
) -> PolicyEnforcementVerdict:
    """Evaluate ``base...head`` offline against ``[policy]`` tiers and integrity."""
    request = ReviewRequest(
        repo_dir=repo_dir,
        config=config,
        base=base,
        head=head,
        item_id=item_id,
        pr_url=pr_url,
        satisfied=tuple(satisfied),
        shadow=not config.policy.enforce,
    )
    report = review_range(request)
    has_integrity_defects = report.verdict == NEEDS_CHANGES
    blocked = config.policy.enforce and has_integrity_defects
    human_review_required = (
        report.merge_mode == MERGE_MODE_HUMAN and not has_integrity_defects
    )
    return PolicyEnforcementVerdict(
        tier=report.tier,
        merge_mode=report.merge_mode,
        verdict=report.verdict,
        integrity_flags=report.integrity_flags,
        missing_proofs=report.missing_proofs,
        findings=report.findings,
        blocked=blocked,
        human_review_required=human_review_required,
        base_sha=report.base_sha,
        head_sha=report.head_sha,
        touched_paths=report.touched_paths,
        escalation_reasons=report.escalation_reasons,
    )


def _finding_location(finding: ReviewFinding) -> str:
    if finding.path is None:
        return f"{PRE_REVIEW_GATE_LOCATION}:{POLICY_GATE_NAME}"
    line = finding.line if finding.line is not None else 1
    return f"{finding.path}:{line}"


def _blocking_review_findings(
    verdict: PolicyEnforcementVerdict,
) -> tuple[ReviewFinding, ...]:
    flag_set = frozenset(verdict.integrity_flags)
    if flag_set:
        matched = tuple(f for f in verdict.findings if f.code in flag_set)
        if matched:
            return matched[:_MAX_POLICY_FINDINGS]
    high = tuple(f for f in verdict.findings if f.severity == "high")
    return high[:_MAX_POLICY_FINDINGS]


def _verdict_output(
    verdict: PolicyEnforcementVerdict, finding: ReviewFinding | None = None
) -> str:
    lines = [
        f"gate: {POLICY_GATE_NAME}",
        f"tier: {verdict.tier}",
        f"merge_mode: {verdict.merge_mode}",
        f"verdict: {verdict.verdict}",
    ]
    if verdict.integrity_flags:
        lines.append(f"integrity_flags: {', '.join(verdict.integrity_flags)}")
    if verdict.missing_proofs:
        lines.append(f"missing_proofs: {', '.join(verdict.missing_proofs)}")
    if finding is not None:
        lines.append(f"finding: [{finding.code}] {finding.describe()}")
    return "\n".join(lines)


def format_policy_enforcement_findings(
    verdict: PolicyEnforcementVerdict,
) -> tuple[GateFinding, ...]:
    """Build ``GateFinding`` entries for a blocked ``PolicyEnforcementVerdict``."""
    if not verdict.blocked:
        return ()
    selected = _blocking_review_findings(verdict)
    if not selected:
        reasons = ", ".join(verdict.integrity_flags) or verdict.verdict
        summary = (
            f"{POLICY_GATE_NAME} blocked change in {verdict.tier} tier "
            f"({verdict.verdict}): {reasons}"
        )
        return (
            GateFinding(
                location=f"{PRE_REVIEW_GATE_LOCATION}:{POLICY_GATE_NAME}",
                summary=summary,
                command=POLICY_GATE_NAME,
                output=_verdict_output(verdict),
                check=POLICY_GATE_NAME,
            ),
        )
    return tuple(
        GateFinding(
            location=_finding_location(finding),
            summary=(
                f"{POLICY_GATE_NAME} blocked {finding.code} in {verdict.tier} tier: "
                f"{finding.describe()}"
            ),
            command=POLICY_GATE_NAME,
            output=_verdict_output(verdict, finding),
            check=POLICY_GATE_NAME,
        )
        for finding in selected
    )


def _shadow_journal_for(repo_root: Path, logging_dir: str) -> Path:
    configured = Path(logging_dir)
    base_dir = configured if configured.is_absolute() else repo_root / configured
    return shadow_journal_path(base_dir)


def record_policy_shadow_observation(
    verdict: PolicyEnforcementVerdict,
    config: DispatchConfig,
    *,
    repo_root: Path,
    item_id: str | None = None,
    pr_url: str | None = None,
    now_utc: datetime | None = None,
) -> ShadowObservation | None:
    """Append one passive policy shadow observation without raising on I/O errors."""
    obs = evaluate_policy_shadow(
        candidate_id=POLICY_GATE_NAME,
        candidate_tiers=config.policy.tiers,
        item_id=item_id or verdict.head_sha,
        pr_url=pr_url,
        head_sha=verdict.head_sha,
        live_decision=LIVE_DECISION,
        touched_paths=verdict.touched_paths,
        integrity_flags=verdict.integrity_flags,
        satisfied_proofs=(),
        extra_gate_paths=config.epic.merge_gate_paths,
        now=now_utc,
    )
    enriched = replace(
        obs,
        detail={
            **obs.detail,
            "verdict": verdict.verdict,
            "base_sha": verdict.base_sha,
            "integrity_flags": list(verdict.integrity_flags),
            "would_block": verdict.verdict == NEEDS_CHANGES,
            "human_review_required": verdict.human_review_required,
        },
    )
    journal = _shadow_journal_for(repo_root, config.logging.dir)
    try:
        append_shadow_observation(journal, enriched)
    except OSError as exc:
        _logger.warning(
            "shadow.policy observation could not be recorded at %s: %s",
            journal,
            exc,
        )
        return None
    return enriched
