"""Review a ``base...head`` range offline, without a model or a kew run.

The verdict comes from the merge-base diff alone: test- and spec-integrity
flags, the host-computed risk tier, and the proofs the caller names. The refs
are resolved to commits once, no git hook, filter or diff driver of the
repository runs, and nothing is written unless the caller records the verdict
in the shadow journal.
"""

from __future__ import annotations

import re
import subprocess
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from kew.charter import WorkCharter, evaluate_charter
from kew.config import DispatchConfig
from kew.publication_apply import trusted_git_env
from kew.risk_tier import (
    MERGE_MODE_HUMAN,
    TIER_CRITICAL,
    ProofBundleVerdict,
    RiskClassification,
    classify_change,
    evaluate_proof_bundle,
)
from kew.shadow import (
    AGREE,
    DECISION_WOULD_AUTO_MERGE,
    KIND_REVIEW,
    LOOSER,
    ShadowObservation,
    append_shadow_observation,
)
from kew.subprocess_utils import run_bytes
from kew.test_integrity import (
    Evidence,
    TestIntegrityReport,
    build_report,
    decode_diff,
)

__all__ = [
    "DEFAULT_CANDIDATE_ID",
    "LIVE_DECISION",
    "NEEDS_CHANGES",
    "NEEDS_HUMAN_REVIEW",
    "READY",
    "CouldNotReview",
    "ReviewFinding",
    "ReviewReport",
    "ReviewRequest",
    "record_review",
    "review_range",
]

DEFAULT_CANDIDATE_ID = "govern-review"
LIVE_DECISION = "HELD:human_review"

Verdict = Literal["READY", "NEEDS_HUMAN_REVIEW", "NEEDS_CHANGES"]
Severity = Literal["high", "medium", "low"]

READY: Verdict = "READY"
NEEDS_HUMAN_REVIEW: Verdict = "NEEDS_HUMAN_REVIEW"
NEEDS_CHANGES: Verdict = "NEEDS_CHANGES"

_INTEGRITY_REASON = "integrity_flag:"
_GIT_TIMEOUT_SECONDS = 300
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_DIFF = (
    *("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color"),
    *("--no-relative", "--ignore-submodules=none"),
)


class CouldNotReview(RuntimeError):
    """The command could not reach a verdict or could not record one."""


@dataclass(frozen=True)
class ReviewRequest:
    """What to review. ``config`` supplies the tiers and merge-gate paths."""

    repo_dir: Path
    config: DispatchConfig
    base: str = "main"
    head: str = "HEAD"
    item_id: str | None = None
    pr_url: str | None = None
    candidate_id: str = DEFAULT_CANDIDATE_ID
    satisfied: tuple[str, ...] = ()
    shadow: bool = True
    charter: WorkCharter | None = None


@dataclass(frozen=True)
class ReviewFinding:
    """One reason behind a verdict.

    ``line`` is the head line for text the change added and the base line for
    text it removed.
    """

    severity: Severity
    code: str
    detail: str
    path: str | None = None
    line: int | None = None

    def describe(self) -> str:
        """The location, when there is one, followed by the detail."""
        if self.path is None:
            return self.detail
        location = self.path if self.line is None else f"{self.path}:{self.line}"
        return f"{location}: {self.detail}"


@dataclass(frozen=True)
class ReviewReport:
    """One verdict, in the field order of the command's JSON document."""

    verdict: Verdict
    shadow: bool
    base: str
    base_sha: str
    head: str
    head_sha: str
    item_id: str | None
    pr_url: str | None
    candidate_id: str
    findings: tuple[ReviewFinding, ...]
    touched_paths: tuple[str, ...]
    integrity_flags: tuple[str, ...]
    tier: str
    merge_mode: str
    required_proofs: tuple[str, ...]
    satisfied_proofs: tuple[str, ...]
    missing_proofs: tuple[str, ...]
    escalation_reasons: tuple[str, ...]
    eligible_for_auto_merge: bool
    recorded: bool = False

    def payload(self) -> dict[str, Any]:
        """The schema-1 document."""
        return {"schema": 1} | asdict(self)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return run_bytes(
            ["git", "-C", str(repo), "-c", "core.quotePath=false", *args],
            env=trusted_git_env(GIT_TERMINAL_PROMPT="0"),
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise CouldNotReview(f"git could not run: {exc}") from None


def _commit(repo: Path, label: str, ref: str) -> str:
    result = _git(
        repo,
        *("rev-parse", "--verify", "--quiet", "--end-of-options"),
        f"{ref}^{{commit}}",
    )
    answer = result.stdout.decode("ascii", errors="replace").strip()
    if result.returncode != 0 or not _OID.fullmatch(answer):
        raise CouldNotReview(f"{label} {ref!r} does not name a commit in {repo}")
    return answer


def _diff(repo: Path, revisions: str, *options: str) -> bytes:
    result = _git(repo, *_DIFF, *options, revisions, "--")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise CouldNotReview(f"could not diff {revisions}: {detail}")
    return result.stdout


def _range_diff(
    repo: Path, base_sha: str, head_sha: str
) -> tuple[tuple[str, ...], str]:
    """The paths and full text diff of the merge-base range.

    Every blob is diffed as text, no rename is folded and no submodule change
    is ignored, so neither the tree's attributes nor the repository's config
    can drop a change from the review.
    """
    revisions = f"{base_sha}...{head_sha}"
    names = _diff(repo, revisions, "--name-only", "-z")
    text = _diff(
        repo, revisions, "--text", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/"
    )
    paths = tuple(
        name.decode("utf-8", errors="surrogateescape")
        for name in names.split(b"\0")
        if name
    )
    return paths, decode_diff(text)


def _integrity_finding(flag: str, evidence: Evidence) -> ReviewFinding:
    return ReviewFinding("high", flag, evidence.text, evidence.path, evidence.line)


def _escalation_finding(
    reason: str, tier: str, touched_paths: Sequence[str]
) -> ReviewFinding:
    """A finding for one path-based escalation reason, ``code:[rule:]path``."""
    named = [path for path in touched_paths if reason.endswith(f":{path}")]
    return ReviewFinding(
        severity="high" if tier == TIER_CRITICAL else "low",
        code=reason.partition(":")[0],
        detail=f"changes a path the {tier} tier covers ({reason})",
        path=max(named, key=len, default=None),
    )


def _policy_findings(
    bundle: ProofBundleVerdict, touched_paths: Sequence[str]
) -> list[ReviewFinding]:
    findings = [
        _escalation_finding(reason, bundle.tier, touched_paths)
        for reason in bundle.escalation_reasons
        if not reason.startswith(_INTEGRITY_REASON)
    ]
    if bundle.merge_mode == MERGE_MODE_HUMAN:
        detail = f"the {bundle.tier} tier requires a human review"
        findings.append(ReviewFinding("medium", "human_review_required", detail))
    findings.extend(
        ReviewFinding(
            "medium", "proof_missing", f"{proof} is required and not satisfied"
        )
        for proof in bundle.missing_proofs
    )
    return findings


def _charter_findings(
    charter: WorkCharter | None, classification: RiskClassification
) -> list[ReviewFinding]:
    """Report scope and tier violations. Merge verification checks the proofs."""
    if charter is None:
        return []
    verdict = evaluate_charter(
        charter,
        classification.touched_paths,
        classification.tier,
        satisfied_proofs=None,
    )
    findings = [
        ReviewFinding(
            "high",
            "charter_path_violation",
            "outside the charter's allowed paths",
            path=path,
        )
        for path in verdict.out_of_scope_paths
    ]
    if verdict.tier_exceeded:
        findings.append(
            ReviewFinding(
                "high",
                "charter_tier_exceeded",
                f"risk tier {classification.tier} exceeds the charter limit "
                f"of {charter.max_risk_tier}",
            )
        )
    return findings


def _verdict(
    integrity: TestIntegrityReport,
    bundle: ProofBundleVerdict,
    charter_findings: Sequence[ReviewFinding],
) -> Verdict:
    if integrity.flags or charter_findings:
        return NEEDS_CHANGES
    return READY if bundle.eligible_for_auto_merge else NEEDS_HUMAN_REVIEW


def _optional(value: str | None) -> str | None:
    return (value or "").strip() or None


def review_range(request: ReviewRequest) -> ReviewReport:
    """Review the commits ``head`` adds since its merge base with ``base``.

    Reads the repository and writes nothing. Raises :class:`CouldNotReview`
    when the repository, a ref or the range between them is unreadable.
    """
    repo = request.repo_dir.resolve()
    if _git(repo, "rev-parse", "--git-dir").returncode != 0:
        raise CouldNotReview(f"{repo} is not a readable git repository")
    base_sha = _commit(repo, "base", request.base)
    head_sha = _commit(repo, "head", request.head)
    paths, diff = _range_diff(repo, base_sha, head_sha)

    integrity = build_report(diff)
    tiers = request.config.policy.tiers
    classification = classify_change(
        paths,
        integrity_flags=integrity.flags,
        policy_tiers=tiers,
        extra_gate_paths=request.config.epic.merge_gate_paths,
    )
    bundle = evaluate_proof_bundle(
        classification, satisfied_proofs=request.satisfied, policy_tiers=tiers
    )
    charter_findings = _charter_findings(request.charter, classification)
    return ReviewReport(
        verdict=_verdict(integrity, bundle, charter_findings),
        shadow=request.shadow,
        base=request.base,
        base_sha=base_sha,
        head=request.head,
        head_sha=head_sha,
        item_id=_optional(request.item_id),
        pr_url=_optional(request.pr_url),
        candidate_id=request.candidate_id,
        findings=(
            *(
                _integrity_finding(flag, evidence)
                for flag in integrity.flags
                for evidence in integrity.evidence_for(flag)
            ),
            *_policy_findings(bundle, classification.touched_paths),
            *charter_findings,
        ),
        touched_paths=classification.touched_paths,
        integrity_flags=integrity.flags,
        tier=bundle.tier,
        merge_mode=bundle.merge_mode,
        required_proofs=bundle.required_proofs,
        satisfied_proofs=bundle.satisfied_proofs,
        missing_proofs=bundle.missing_proofs,
        escalation_reasons=bundle.escalation_reasons,
        eligible_for_auto_merge=bundle.eligible_for_auto_merge and not charter_findings,
    )


def _shadow_decision(report: ReviewReport) -> str:
    if report.verdict == READY:
        return DECISION_WOULD_AUTO_MERGE
    codes = dict.fromkeys(
        found.code for found in report.findings if found.severity != "low"
    )
    return f"WOULD_HOLD:{report.verdict}:{','.join(codes)}"


def _observation(report: ReviewReport) -> ShadowObservation:
    """The report as a counterfactual against a person reviewing the change."""
    return ShadowObservation(
        observation_id=uuid.uuid4().hex[:16],
        shadow_kind=KIND_REVIEW,
        candidate_id=report.candidate_id,
        item_id=report.item_id or report.pr_url or report.head_sha,
        pr_url=report.pr_url,
        head_sha=report.head_sha,
        live_decision=LIVE_DECISION,
        shadow_decision=_shadow_decision(report),
        agreement=LOOSER if report.verdict == READY else AGREE,
        detail={
            "verdict": report.verdict,
            "base_sha": report.base_sha,
            "tier": report.tier,
            "merge_mode": report.merge_mode,
            "integrity_flags": list(report.integrity_flags),
            "missing_proofs": list(report.missing_proofs),
            "escalation_reasons": list(report.escalation_reasons),
        },
        created_at=datetime.now(UTC).isoformat(),
    )


def record_review(report: ReviewReport, journal: Path) -> ReviewReport:
    """Append the verdict to the shadow journal and return it marked recorded.

    Raises :class:`CouldNotReview` when the journal cannot be written.
    """
    try:
        append_shadow_observation(journal, _observation(report))
    except OSError as exc:
        raise CouldNotReview(f"cannot record in {journal}: {exc}") from None
    return replace(report, recorded=True)
