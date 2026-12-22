"""Generalized passive shadow-mode evaluation and counterfactual scoring.

Core invariant (shared with :mod:`kew.publication_shadow`): shadow evaluation
never mutates live forge/dispatch state and never raises into the caller
(except ``KeyboardInterrupt`` and ``SystemExit``).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kew.config import PolicyTiersConfig
from kew.risk_tier import MERGE_MODE_HUMAN, classify_change, evaluate_proof_bundle

_logger = logging.getLogger(__name__)

SHADOW_JOURNAL_NAME = "shadow-observations.jsonl"

KIND_POLICY = "policy"
KIND_REVIEW = "review"
KIND_ROUTE = "route"
VALID_SHADOW_KINDS = frozenset({KIND_POLICY, KIND_REVIEW, KIND_ROUTE})

AGREE = "agree"
STRICTER = "stricter"
LOOSER = "looser"
DIVERGENT = "divergent"

OUTCOME_CLEAN_MERGE = "clean_merge"
OUTCOME_REVERTED = "reverted"
OUTCOME_CLOSED = "closed"
VALID_SHADOW_OUTCOMES = frozenset(
    {OUTCOME_CLEAN_MERGE, OUTCOME_REVERTED, OUTCOME_CLOSED}
)

DECISION_WOULD_AUTO_MERGE = "WOULD_AUTO_MERGE"


@dataclass(frozen=True)
class ShadowObservation:
    """One recorded counterfactual shadow evaluation."""

    observation_id: str
    shadow_kind: str
    candidate_id: str
    item_id: str
    pr_url: str | None
    head_sha: str
    live_decision: str
    shadow_decision: str
    agreement: str
    cost_usd: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    settled_outcome: str | None = None
    settled_at: str | None = None


@dataclass(frozen=True)
class ShadowReport:
    """Counterfactual summary across shadow observations."""

    kind_filter: str | None
    total_observations: int
    settled_observations: int
    agree_count: int
    stricter_count: int
    looser_count: int
    divergent_count: int
    would_auto_merge_count: int
    clean_merge_count: int
    false_passes: int
    total_cost_usd: float
    promotion_ready: bool
    promotion_reasons: tuple[str, ...]


def shadow_journal_path(logging_dir: str | Path) -> Path:
    """Canonical path to the append-only shadow observations journal."""
    return Path(logging_dir).resolve() / SHADOW_JOURNAL_NAME


def _classify_policy_agreement(live_decision: str, eligible_auto: bool) -> str:
    live_upper = live_decision.upper()
    if live_upper.startswith("AUTO_MERGE") or live_upper == "MERGED_AUTO":
        return AGREE if eligible_auto else STRICTER
    if live_upper.startswith("HELD") or live_upper.startswith("HUMAN"):
        return LOOSER if eligible_auto else AGREE
    return DIVERGENT


def _hold_decision_label(
    tier: str,
    merge_mode: str,
    missing: Sequence[str],
    reasons: Sequence[str],
) -> str:
    if merge_mode == MERGE_MODE_HUMAN:
        if missing:
            return f"WOULD_HOLD:human_required+missing:{','.join(missing)}"
        detail = reasons[0] if reasons else tier
        return f"WOULD_HOLD:human_required:{detail}"
    if missing:
        return f"WOULD_HOLD:missing:{','.join(missing)}"
    if reasons:
        return f"WOULD_HOLD:{tier}:{reasons[0]}"
    return f"WOULD_HOLD:{tier}"


def evaluate_policy_shadow(
    *,
    candidate_id: str,
    candidate_tiers: PolicyTiersConfig,
    item_id: str,
    pr_url: str | None,
    head_sha: str,
    live_decision: str,
    touched_paths: Sequence[str],
    integrity_flags: Sequence[str] = (),
    satisfied_proofs: Collection[str] = (),
    extra_gate_paths: Sequence[str] = (),
    acceptance_contract_paths: Sequence[str] = (),
    now: datetime | None = None,
) -> ShadowObservation:
    """Evaluate one change against a candidate risk-tier policy without side effects."""
    ts = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    obs_id = uuid.uuid4().hex[:16]
    try:
        classification = classify_change(
            touched_paths,
            integrity_flags=integrity_flags,
            policy_tiers=candidate_tiers,
            extra_gate_paths=extra_gate_paths,
            acceptance_contract_paths=acceptance_contract_paths,
        )
        verdict = evaluate_proof_bundle(
            classification,
            satisfied_proofs=satisfied_proofs,
            policy_tiers=candidate_tiers,
        )
        shadow_decision = (
            DECISION_WOULD_AUTO_MERGE
            if verdict.eligible_for_auto_merge
            else _hold_decision_label(
                verdict.tier,
                verdict.merge_mode,
                verdict.missing_proofs,
                verdict.escalation_reasons,
            )
        )
        agreement = _classify_policy_agreement(
            live_decision, verdict.eligible_for_auto_merge
        )
        detail: dict[str, Any] = {
            "tier": verdict.tier,
            "merge_mode": verdict.merge_mode,
            "missing_proofs": list(verdict.missing_proofs),
            "escalation_reasons": list(verdict.escalation_reasons),
        }
        return ShadowObservation(
            observation_id=obs_id,
            shadow_kind=KIND_POLICY,
            candidate_id=candidate_id,
            item_id=item_id,
            pr_url=pr_url,
            head_sha=head_sha,
            live_decision=live_decision,
            shadow_decision=shadow_decision,
            agreement=agreement,
            cost_usd=0.0,
            detail=detail,
            created_at=ts,
        )
    except Exception as exc:  # noqa: BLE001 - shadow observation never breaks live path
        _logger.warning("shadow.policy evaluation failed for %s: %s", item_id, exc)
        return ShadowObservation(
            observation_id=obs_id,
            shadow_kind=KIND_POLICY,
            candidate_id=candidate_id,
            item_id=item_id,
            pr_url=pr_url,
            head_sha=head_sha,
            live_decision=live_decision,
            shadow_decision=f"ERROR:{type(exc).__name__}",
            agreement=DIVERGENT,
            cost_usd=0.0,
            detail={"error": str(exc)},
            created_at=ts,
        )


def _observation_from_dict(raw: dict[str, Any]) -> ShadowObservation:
    return ShadowObservation(
        observation_id=str(raw["observation_id"]),
        shadow_kind=str(raw["shadow_kind"]),
        candidate_id=str(raw["candidate_id"]),
        item_id=str(raw["item_id"]),
        pr_url=raw.get("pr_url"),
        head_sha=str(raw["head_sha"]),
        live_decision=str(raw["live_decision"]),
        shadow_decision=str(raw["shadow_decision"]),
        agreement=str(raw["agreement"]),
        cost_usd=float(raw.get("cost_usd", 0.0)),
        detail=dict(raw.get("detail") or {}),
        created_at=str(raw.get("created_at", "")),
        settled_outcome=raw.get("settled_outcome"),
        settled_at=raw.get("settled_at"),
    )


def append_shadow_observation(journal_path: Path, obs: ShadowObservation) -> None:
    """Append one observation as a single JSON line to *journal_path*."""
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(asdict(obs), sort_keys=True, separators=(",", ":")) + "\n"
    with journal_path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def load_shadow_observations(
    journal_path: Path, *, since: datetime | None = None
) -> list[ShadowObservation]:
    """Read persisted observations from *journal_path*, logging malformed lines."""
    if not journal_path.is_file():
        return []
    out: list[ShadowObservation] = []
    for lineno, raw_line in enumerate(
        journal_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not raw_line.strip():
            continue
        try:
            obs = _observation_from_dict(json.loads(raw_line))
        except (ValueError, KeyError, TypeError) as exc:
            _logger.warning(
                "shadow journal %s:%d skipped malformed line: %s",
                journal_path.name,
                lineno,
                exc,
            )
            continue
        if since is not None and not _on_or_after(obs.created_at, since):
            continue
        out.append(obs)
    return out


def _on_or_after(stamp: str, since: datetime) -> bool:
    if not stamp:
        return True
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError as exc:
        _logger.warning("shadow journal: unparseable created_at %r: %s", stamp, exc)
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed >= since


def settle_shadow_observations(
    journal_path: Path,
    *,
    outcomes_by_pr: Mapping[str, str],
    now: datetime | None = None,
) -> int:
    """Atomically stamp settled outcomes onto unsettled matching observations."""
    existing = load_shadow_observations(journal_path)
    if not existing:
        return 0
    settled_ts = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    updated = 0
    rewritten: list[ShadowObservation] = []
    for obs in existing:
        outcome = outcomes_by_pr.get(obs.pr_url) if obs.pr_url else None
        if obs.settled_outcome is None and outcome is not None:
            updated += 1
            rewritten.append(
                ShadowObservation(
                    **{
                        **asdict(obs),
                        "settled_outcome": outcome,
                        "settled_at": settled_ts,
                    }
                )
            )
        else:
            rewritten.append(obs)
    if updated == 0:
        return 0
    fd, tmp_name = tempfile.mkstemp(dir=journal_path.parent, suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for item in rewritten:
                fh.write(
                    json.dumps(asdict(item), sort_keys=True, separators=(",", ":"))
                    + "\n"
                )
        os.replace(tmp_path, journal_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return updated


def _is_false_pass(obs: ShadowObservation) -> bool:
    return obs.shadow_decision == DECISION_WOULD_AUTO_MERGE and obs.settled_outcome in (
        OUTCOME_REVERTED,
        OUTCOME_CLOSED,
    )


def _promotion_gate(
    settled: int, false_passes: int, min_samples: int
) -> tuple[bool, tuple[str, ...]]:
    reasons: list[str] = []
    if settled < min_samples:
        reasons.append(f"insufficient_settled_samples:{settled}<{min_samples}")
    if false_passes > 0:
        reasons.append(f"false_passes_detected:{false_passes}")
    return not reasons, tuple(reasons)


def _count_agreements(rows: Sequence[ShadowObservation]) -> dict[str, int]:
    counts = {AGREE: 0, STRICTER: 0, LOOSER: 0, DIVERGENT: 0}
    for obs in rows:
        if obs.agreement in counts:
            counts[obs.agreement] += 1
    return counts


def _tally_outcomes(
    rows: Sequence[ShadowObservation],
    settled: Sequence[ShadowObservation],
) -> tuple[int, int, int, float]:
    would_auto = sum(1 for o in rows if o.shadow_decision == DECISION_WOULD_AUTO_MERGE)
    clean_merges = sum(1 for o in settled if o.settled_outcome == OUTCOME_CLEAN_MERGE)
    false_passes = sum(1 for o in settled if _is_false_pass(o))
    total_cost = sum(o.cost_usd for o in rows)
    return would_auto, clean_merges, false_passes, total_cost


def compute_shadow_report(
    observations: Sequence[ShadowObservation],
    *,
    kind: str | None = None,
    min_samples: int = 10,
) -> ShadowReport:
    """Score counterfactual shadow observations against settled real outcomes."""
    rows = [o for o in observations if kind is None or o.shadow_kind == kind]
    settled = [o for o in rows if o.settled_outcome is not None]
    would_auto, clean_merges, false_passes, total_cost = _tally_outcomes(rows, settled)
    ready, reasons = _promotion_gate(len(settled), false_passes, min_samples)
    counts = _count_agreements(rows)
    return ShadowReport(
        kind_filter=kind,
        total_observations=len(rows),
        settled_observations=len(settled),
        agree_count=counts[AGREE],
        stricter_count=counts[STRICTER],
        looser_count=counts[LOOSER],
        divergent_count=counts[DIVERGENT],
        would_auto_merge_count=would_auto,
        clean_merge_count=clean_merges,
        false_passes=false_passes,
        total_cost_usd=total_cost,
        promotion_ready=ready,
        promotion_reasons=reasons,
    )


def render_shadow_report(report: ShadowReport, *, days: int, now: datetime) -> str:
    """Render a counterfactual :class:`ShadowReport` as markdown."""
    since = now - timedelta(days=days)
    scope = report.kind_filter or "all"
    status_word = "READY" if report.promotion_ready else "NOT READY"
    lines = [
        f"# Shadow report ({scope})",
        "",
        f"- **Period:** {since:%Y-%m-%d} → {now:%Y-%m-%d} ({days} days)",
        f"- **Generated:** {now:%Y-%m-%d %H:%M} UTC",
        f"- **Observations:** {report.total_observations}"
        f" ({report.settled_observations} settled)",
        f"- **Promotion readiness:** {status_word}",
        f"- **Shadow spend:** ${report.total_cost_usd:.2f}",
        "",
        "| Metric | Count |",
        "| --- | --- |",
        f"| Agree | {report.agree_count} |",
        f"| Stricter | {report.stricter_count} |",
        f"| Looser | {report.looser_count} |",
        f"| Divergent | {report.divergent_count} |",
        f"| Would auto-merge | {report.would_auto_merge_count} |",
        f"| Settled clean merges | {report.clean_merge_count} |",
        f"| False passes | {report.false_passes} |",
    ]
    if report.promotion_reasons:
        lines.extend(["", f"- **Hold reasons:** {', '.join(report.promotion_reasons)}"])
    return "\n".join(lines) + "\n"


def shadow_report_to_dict(
    report: ShadowReport, *, days: int, now: datetime
) -> dict[str, Any]:
    """Serialize a :class:`ShadowReport` to JSON-ready dict."""
    return {
        "schema": 1,
        "kind": report.kind_filter or "all",
        "days": days,
        "generated_at": now.isoformat(),
        "total_observations": report.total_observations,
        "settled_observations": report.settled_observations,
        "agree_count": report.agree_count,
        "stricter_count": report.stricter_count,
        "looser_count": report.looser_count,
        "divergent_count": report.divergent_count,
        "would_auto_merge_count": report.would_auto_merge_count,
        "clean_merge_count": report.clean_merge_count,
        "false_passes": report.false_passes,
        "total_cost_usd": round(report.total_cost_usd, 6),
        "promotion_ready": report.promotion_ready,
        "promotion_reasons": list(report.promotion_reasons),
    }
