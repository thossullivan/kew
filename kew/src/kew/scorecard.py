"""Pure model-scorecard aggregation + rendering.

Store-free by contract: this module must NOT import kew.run_store (or anything
that does), so kew.service (and thus kew.serve) can import it without violating
the import-linter "serve reads runs only through service" contract. Records are
duck-typed (the same RunRecord attributes report.py reads); we alias the record
type to Any rather than importing RunRecord.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from kew.pr_states import MERGED, PrOutcomeQuality, pr_states_by_url

_Record = Any

GRADE_PROMOTE = "PROMOTE"
GRADE_HOLD = "HOLD"
GRADE_DEMOTE = "DEMOTE"
GRADE_INSUFFICIENT = "INSUFFICIENT"

_MIN_GRADE_SAMPLE = 10
_MAX_PROMOTE_INTEGRITY_RATE = 0.05
_MIN_PROMOTE_CLEAN_RATE = 0.80
_MAX_DEMOTE_REVERT_RATE = 0.05
_MAX_DEMOTE_INTEGRITY_RATE = 0.20


@dataclass(frozen=True)
class PrQuality:
    """Post-merge and integrity quality signals attached to one PR URL."""

    reverted: bool = False
    integrity_flags: tuple[str, ...] = ()


_Quality = PrQuality | PrOutcomeQuality


class _QualityMetrics:
    opened: int
    merged: int
    reverted: int
    clean_merged: int
    spend: float
    unsettled: int
    unsettled_flagged: int

    @property
    def settled(self) -> int:
        return self.opened - self.unsettled

    @property
    def revert_rate(self) -> float | None:
        return self.reverted / self.merged if self.merged else None

    @property
    def cost_per_clean_merge(self) -> float | None:
        return self.spend / self.clean_merged if self.clean_merged else None


@dataclass
class ComplexityRow(_QualityMetrics):
    """One (model, complexity) bucket of scorecard metrics."""

    complexity: str
    runs: int = 0
    opened: int = 0
    merged: int = 0
    clean_merged: int = 0
    reverted: int = 0
    integrity_flagged: int = 0
    review_total: int = 0
    review_n: int = 0
    spend: float = 0.0
    planned_spend: float = 0.0
    paired_spend: float = 0.0
    planned_n: int = 0
    review_recommendation: str = GRADE_HOLD
    unsettled: int = 0
    unsettled_flagged: int = 0
    merged_runner: str = ""


@dataclass
class ModelRow(_QualityMetrics):
    """One model's scorecard aggregate, with a complexity drill-down."""

    model: str
    runs: int = 0
    opened: int = 0
    merged: int = 0
    clean_merged: int = 0
    reverted: int = 0
    integrity_flagged: int = 0
    review_total: int = 0
    review_n: int = 0
    spend: float = 0.0
    planned_spend: float = 0.0
    paired_spend: float = 0.0
    planned_n: int = 0
    by_complexity: dict[str, ComplexityRow] = field(default_factory=dict)
    review_recommendation: str = GRADE_HOLD
    unsettled: int = 0
    unsettled_flagged: int = 0
    merged_runner: str = ""


@dataclass
class ModelScorecard:
    rows: list[ModelRow]
    quality_observed: bool = False


_NON_AUTHORING_RUN_KINDS = frozenset(
    {
        "review",
        "adversarial_review",
        "review_remediation",
        "review_stage",
        "ci_fix",
        "resolve",
        "acceptance_author",
    }
)

_EXCLUDED_RUN_KINDS = frozenset({"readiness_probe"})


def _representative_run(runs: list[_Record]) -> _Record:
    """The latest-started_at run among those carrying a shared pr_url.

    Sorts the started_at datetime (tz-aware), not list order. Used only as the
    fallback when no authoring run exists for the PR.
    """
    return max(runs, key=lambda r: r.started_at)


def _authoring_run(runs: list[_Record]) -> _Record:
    """The run that wrote the PR: the earliest non-review run, and the
    earliest one that succeeded when any did.

    Reviews start after the dispatch they review and carry the same pr_url, so
    latest-started_at attribution credited the outcome to the reviewing model.
    A failed attempt on the branch (a dispatch that died in two seconds) can
    carry the pr_url too; the run that succeeded is the one that wrote the PR,
    so it takes the credit. A PR whose authoring runs all failed (an "orphan
    failure" merged out-of-band) is credited to the earliest of them.
    Falls back to the representative run when a PR has review runs only — an
    out-of-band PR reviewed by kew is still worth counting somewhere.
    ``run_kind`` and ``status`` are read defensively: records are duck-typed,
    and the store's run_kind column defaults to 'dispatch'.
    """
    authored = [
        r
        for r in runs
        if (getattr(r, "run_kind", None) or "dispatch") not in _NON_AUTHORING_RUN_KINDS
    ]
    if not authored:
        return _representative_run(runs)
    succeeded = [r for r in authored if getattr(r, "status", None) == "success"]
    return min(succeeded or authored, key=lambda r: r.started_at)


def _attribute_prs(records: Sequence[_Record]) -> list[_Record]:
    """One authoring run per distinct truthy pr_url.

    The authoring run decides only WHO gets the credit (model, complexity,
    review_cycles). Whether the PR merged is read across all of its runs by
    :func:`kew.pr_states.pr_states_by_url`, because the authoring run's own
    ``pr_state`` can be a snapshot the outcome sync no longer refreshes.
    """
    by_pr: dict[str, list[_Record]] = {}
    for r in records:
        if r.pr_url:
            by_pr.setdefault(r.pr_url, []).append(r)
    return [_authoring_run(group) for group in by_pr.values()]


def _fold_quality(
    rows: tuple[ModelRow, ComplexityRow],
    *,
    state: str,
    quality: _Quality | None,
) -> None:
    merged = state == MERGED
    flagged = quality is not None and bool(quality.integrity_flags)
    reverted = merged and quality is not None and quality.reverted
    clean = merged and not reverted and not flagged
    for row in rows:
        if state not in (MERGED, "CLOSED"):
            row.unsettled += 1
            row.unsettled_flagged += int(flagged)
        row.integrity_flagged += int(flagged)
        row.reverted += int(reverted)
        row.clean_merged += int(clean)


def _add_pr(
    model_row: ModelRow,
    cx_row: ComplexityRow,
    rep: _Record,
    *,
    state: str,
    quality: _Quality | None = None,
) -> None:
    """Fold one attributed PR's outcome into its author's model + complexity rows.

    ``review_cycles`` rides along with opened/merged deliberately: it counts the
    PR's GitHub review submissions (bots included), a fact about the authored PR
    rather than about whichever model kew ran as reviewer.
    """
    for row in (model_row, cx_row):
        row.opened += 1
        if state == MERGED:
            row.merged += 1
            row.merged_runner = getattr(rep, "runner_name", "") or row.merged_runner
        if rep.review_cycles is not None:
            row.review_total += rep.review_cycles
            row.review_n += 1
    _fold_quality((model_row, cx_row), state=state, quality=quality)


def _aggregate_rows(
    records: Sequence[_Record],
    pr_reps: Sequence[_Record],
    quality_by_pr: Mapping[str, _Quality] | None = None,
) -> tuple[list[ModelRow], bool]:
    rows: dict[str, ModelRow] = {}

    def buckets(model: str, complexity: str) -> tuple[ModelRow, ComplexityRow]:
        mr = rows.setdefault(model or "unknown", ModelRow(model=model or "unknown"))
        cx = complexity or "unknown"
        cr = mr.by_complexity.setdefault(cx, ComplexityRow(complexity=cx))
        return mr, cr

    for r in records:
        mr, cr = buckets(r.model, r.complexity)
        mr.runs += 1
        mr.spend += r.estimated_cost_usd
        cr.runs += 1
        cr.spend += r.estimated_cost_usd
        planned = getattr(r, "planned_cost_usd", None)
        if planned is not None:
            for row in (mr, cr):
                row.planned_spend += planned
                row.paired_spend += r.estimated_cost_usd
                row.planned_n += 1
    states = pr_states_by_url(records)
    quality_map = quality_by_pr or {}
    quality_observed = False
    for rep in pr_reps:
        mr, cr = buckets(rep.model, rep.complexity)
        quality = quality_map.get(rep.pr_url)
        if quality is not None:
            quality_observed = True
        _add_pr(
            mr,
            cr,
            rep,
            state=states.get(rep.pr_url, "").upper(),
            quality=quality,
        )
    return sorted(rows.values(), key=lambda mr: mr.model), quality_observed


def build_scorecard(
    records: Sequence[_Record],
    *,
    quality_by_pr: Mapping[str, _Quality] | None = None,
    min_samples: int = _MIN_GRADE_SAMPLE,
    baseline_cost_per_clean: float | None = None,
) -> ModelScorecard:
    """Aggregate window runs into a per-model, per-complexity outcome scorecard.

    Operational kinds (:data:`_EXCLUDED_RUN_KINDS`) are dropped before anything
    is counted, so they can neither add rows nor move an existing model's runs,
    spend or merge rate.
    """
    scored = [
        r
        for r in records
        if (getattr(r, "run_kind", None) or "dispatch") not in _EXCLUDED_RUN_KINDS
    ]
    rows, quality_observed = _aggregate_rows(
        scored, _attribute_prs(scored), quality_by_pr=quality_by_pr
    )
    if baseline_cost_per_clean is None:
        baseline_cost_per_clean = _baseline_cost_per_clean(rows)
    for model in rows:
        buckets: tuple[ModelRow | ComplexityRow, ...] = (
            model,
            *model.by_complexity.values(),
        )
        for row in buckets:
            row.review_recommendation = review_recommendation(
                row,
                min_samples=min_samples,
                baseline_cost_per_clean=baseline_cost_per_clean,
            )
    return ModelScorecard(rows=rows, quality_observed=quality_observed)


compute_model_scorecard = build_scorecard


def review_recommendation(
    row: ModelRow | ComplexityRow,
    *,
    min_samples: int = _MIN_GRADE_SAMPLE,
    baseline_cost_per_clean: float | None = None,
) -> str:
    """Recommend a review action without modifying the row or model routing."""
    if row.runs < min_samples or row.revert_rate is None:
        return GRADE_HOLD
    cost = row.cost_per_clean_merge
    expensive = (
        cost is not None
        and baseline_cost_per_clean is not None
        and cost > 2 * baseline_cost_per_clean
    )
    if row.revert_rate > _MAX_DEMOTE_REVERT_RATE or expensive:
        return "DEMOTE_CANDIDATE"
    if (
        row.revert_rate == 0
        and row.opened
        and row.clean_merged / row.opened >= _MIN_PROMOTE_CLEAN_RATE
    ):
        return "PROMOTE_CANDIDATE"
    return GRADE_HOLD


def _cost_demotes(
    row: ModelRow | ComplexityRow, baseline_cost_per_clean: float | None
) -> bool:
    if baseline_cost_per_clean is None or baseline_cost_per_clean <= 0:
        return False
    if row.clean_merged <= 0:
        return row.merged > 0
    return (row.spend / row.clean_merged) > (2.0 * baseline_cost_per_clean)


def _cost_promotes(
    row: ModelRow | ComplexityRow, baseline_cost_per_clean: float | None
) -> bool:
    if baseline_cost_per_clean is None or baseline_cost_per_clean <= 0:
        return True
    return row.clean_merged > 0 and (row.spend / row.clean_merged) <= (
        baseline_cost_per_clean
    )


def quality_demotion_reason(row: ModelRow | ComplexityRow) -> str | None:
    """Return the first quality threshold exceeded by the PR sample."""
    if (row.revert_rate or 0.0) > _MAX_DEMOTE_REVERT_RATE:
        return f"Reverts exceed {_MAX_DEMOTE_REVERT_RATE:.0%} of merges"
    if row.opened and row.integrity_flagged / row.opened > _MAX_DEMOTE_INTEGRITY_RATE:
        return f"Integrity flags exceed {_MAX_DEMOTE_INTEGRITY_RATE:.0%} of PRs"
    return None


def _should_demote(
    row: ModelRow | ComplexityRow, baseline_cost_per_clean: float | None
) -> bool:
    if quality_demotion_reason(row):
        return True
    if row.merged > 0 and row.clean_merged == 0:
        return True
    return _cost_demotes(row, baseline_cost_per_clean)


def _should_promote(
    row: ModelRow | ComplexityRow, baseline_cost_per_clean: float | None
) -> bool:
    integrity_rate = row.integrity_flagged / row.opened
    clean_rate = row.clean_merged / row.opened
    return (
        row.reverted == 0
        and clean_rate >= _MIN_PROMOTE_CLEAN_RATE
        and integrity_rate <= _MAX_PROMOTE_INTEGRITY_RATE
        and _cost_promotes(row, baseline_cost_per_clean)
    )


def grade_model_row(
    row: ModelRow | ComplexityRow,
    *,
    baseline_cost_per_clean: float | None = None,
    min_samples: int = _MIN_GRADE_SAMPLE,
) -> str:
    """Deterministic performance-review grade for one model row."""
    if row.opened < min_samples:
        return GRADE_INSUFFICIENT
    if _should_demote(row, baseline_cost_per_clean):
        return GRADE_DEMOTE
    if _should_promote(row, baseline_cost_per_clean):
        return GRADE_PROMOTE
    return GRADE_HOLD


_MIN_SCORECARD_SAMPLE = 3
_COMPLEXITY_ORDER = {"simple": 0, "medium": 1, "complex": 2}
_SCORECARD_FOOTNOTE = (
    "\\* low sample (<3 PRs) · PRs are credited to the model that authored them,"
    " not the one that reviewed them · Reviews = PR review submissions (incl."
    " bots) · $/merged PR = all of that model's run spend (failed, abandoned and"
    " review runs included) ÷ the PRs it authored that merged"
    " · Planned vs actual = recorded actual ÷ planned bound over the runs"
    " carrying both (1.00x = the token×pricing-bound estimate predicted spend"
    " exactly; below 1.00x = the bound over-records)"
)


def _merge_rate_cell(merged: int, opened: int) -> str:
    if opened == 0:
        return "—"
    star = "*" if opened < _MIN_SCORECARD_SAMPLE else ""
    return f"{round(100 * merged / opened)}%{star} ({merged}/{opened})"


def _reviews_cell(review_total: int, review_n: int) -> str:
    return f"{review_total / review_n:.1f}" if review_n else "—"


def _per_merged_cell(spend: float, merged: int) -> str:
    return f"${spend / merged:.2f}" if merged else "—"


def _planning_ratio_cell(row: _Record) -> str:
    """Planning accuracy: actual ÷ planned bound. ``1.00x`` means
    the bound predicted spend exactly; ``0.10x`` means it over-recorded 10x.
    ``—`` when no run in the bucket recorded a bound — a missing bound is never
    read as $0 planned, which would render a meaningless infinite ratio."""
    if not row.planned_n or row.planned_spend <= 0:
        return "—"
    return f"{row.paired_spend / row.planned_spend:.2f}x"


def _escape_cell(text: str) -> str:
    """Escape pipes so issue titles cannot break markdown tables."""
    return text.replace("|", "\\|")


def _scorecard_line(
    label: str,
    row: _Record,
    *,
    include_quality: bool = False,
    baseline_cost_per_clean: float | None = None,
) -> str:
    """One table row. ``row`` is a ModelRow or ComplexityRow — duck-typed, they
    carry the same metric fields."""
    base = (
        f"| {label} | {row.runs} | {_merge_rate_cell(row.merged, row.opened)}"
        f" | {_reviews_cell(row.review_total, row.review_n)}"
        f" | {_per_merged_cell(row.spend, row.merged)}"
        f" | {_planning_ratio_cell(row)} |"
    )
    if not include_quality:
        return base
    grade = (
        grade_model_row(row, baseline_cost_per_clean=baseline_cost_per_clean)
        if isinstance(row, ModelRow)
        else "—"
    )
    return (
        f"{base}"
        f" {_merge_rate_cell(row.clean_merged, row.opened)}"
        f" | {row.reverted}"
        f" | {row.integrity_flagged}"
        f" | {_per_merged_cell(row.spend, row.clean_merged)}"
        f" | {grade}"
        f" | {_merge_rate_cell(row.reverted, row.merged)}"
        f" | {row.review_recommendation} |"
    )


def _baseline_cost_per_clean(rows: Sequence[ModelRow]) -> float | None:
    values = sorted(r.spend / r.clean_merged for r in rows if r.clean_merged > 0)
    if not values:
        return None
    mid = len(values) // 2
    return (
        values[mid] if len(values) % 2 == 1 else (values[mid - 1] + values[mid]) / 2.0
    )


def render_model_scorecard(
    scorecard: ModelScorecard, *, repo: str, days: int, now: datetime
) -> str:
    """Render the per-model outcome scorecard as markdown. Pure — no I/O."""
    if not scorecard.rows:
        return (
            f"# Model scorecard — {repo}\n\n"
            f"No model activity in the last {days} days.\n"
        )
    since = now - timedelta(days=days)
    include_quality = scorecard.quality_observed
    baseline_clean = (
        _baseline_cost_per_clean(scorecard.rows) if include_quality else None
    )
    header = (
        "| Model | Runs | Merge rate | Reviews | $/merged PR | Planned vs actual"
        " | Clean merge | Reverts | Integrity | $/clean PR | Grade"
        " | Revert rate | Review recommendation |"
        if include_quality
        else "| Model | Runs | Merge rate | Reviews | $/merged PR | Planned vs actual |"
    )
    sep = "| --- " * (header.count("|") - 1) + "|"
    lines = [
        f"# Model scorecard — {repo}",
        "",
        f"- **Period:** {since:%Y-%m-%d} → {now:%Y-%m-%d} ({days} days)",
        f"- **Generated:** {now:%Y-%m-%d %H:%M} UTC",
        "",
        header,
        sep,
    ]
    for mr in scorecard.rows:
        lines.append(
            _scorecard_line(
                _escape_cell(mr.model),
                mr,
                include_quality=include_quality,
                baseline_cost_per_clean=baseline_clean,
            )
        )
        for cr in sorted(
            mr.by_complexity.values(),
            key=lambda c: _COMPLEXITY_ORDER.get(c.complexity, 99),
        ):
            lines.append(
                _scorecard_line(
                    f"· {_escape_cell(cr.complexity)}",
                    cr,
                    include_quality=include_quality,
                )
            )
    lines += ["", _SCORECARD_FOOTNOTE]
    return "\n".join(lines) + "\n"


def _scorecard_metrics(o: Any) -> dict[str, Any]:
    """Numeric projection shared by a model row and its complexity cells.

    ``None`` where the denominator is zero so consumers don't divide by it.
    """
    return {
        "runs": o.runs,
        "opened": o.opened,
        "merged": o.merged,
        "merge_rate": None if o.opened == 0 else round(o.merged / o.opened, 4),
        "reviews_avg": (
            None if o.review_n == 0 else round(o.review_total / o.review_n, 4)
        ),
        "spend": round(o.spend, 6),
        "cost_per_merged_pr": (None if o.merged == 0 else round(o.spend / o.merged, 6)),
        "planned_spend": round(o.planned_spend, 6),
        "paired_spend": round(o.paired_spend, 6),
        "planned_runs": o.planned_n,
        "planning_ratio": (
            None
            if o.planned_n == 0 or o.planned_spend <= 0
            else round(o.paired_spend / o.planned_spend, 4)
        ),
    }


def _model_metrics(row: ModelRow | ComplexityRow) -> dict[str, Any]:
    return {
        **_scorecard_metrics(row),
        "clean_merged": row.clean_merged,
        "reverted": row.reverted,
        "integrity_flagged": row.integrity_flagged,
        "revert_rate": row.revert_rate,
        "cost_per_clean_merge": row.cost_per_clean_merge,
        "review_recommendation": row.review_recommendation,
    }


def scorecard_to_dict(
    card: ModelScorecard, *, repo: str, days: int, now: datetime
) -> dict[str, Any]:
    """Use the evidence pack's row layout and include quality for both levels."""
    return {
        "repo": repo,
        "days": days,
        "generated_at": now.isoformat(),
        "quality_observed": card.quality_observed,
        "rows": scorecard_rows(card),
    }


def scorecard_rows(card: ModelScorecard) -> list[dict[str, Any]]:
    """Return the quality metrics for each model and its complexity rows."""
    return [
        {
            "model": row.model,
            **_model_metrics(row),
            "by_complexity": [
                {"complexity": cell.complexity, **_model_metrics(cell)}
                for cell in sorted(
                    row.by_complexity.values(),
                    key=lambda c: _COMPLEXITY_ORDER.get(c.complexity, 99),
                )
            ],
        }
        for row in card.rows
    ]
