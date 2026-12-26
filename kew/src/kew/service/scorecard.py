"""Read the local quality scorecard and routing advice without syncing outcomes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel

from kew.config import DispatchConfig
from kew.report import load_pr_quality
from kew.routing_advisor import RoutingRecommendation, recommend_routing
from kew.scorecard import build_scorecard, scorecard_rows

if TYPE_CHECKING:
    from kew.run_store import SqliteRunStore


class QualityMetrics(BaseModel):
    runs: int
    opened: int
    merged: int
    merge_rate: float | None
    reviews_avg: float | None
    spend: float
    cost_per_merged_pr: float | None
    planned_spend: float
    paired_spend: float
    planned_runs: int
    planning_ratio: float | None
    clean_merged: int
    reverted: int
    integrity_flagged: int
    revert_rate: float | None
    cost_per_clean_merge: float | None
    review_recommendation: str


class ComplexityQuality(QualityMetrics):
    complexity: str


class ModelQuality(QualityMetrics):
    model: str
    by_complexity: list[ComplexityQuality]


class RoutingScorecard(BaseModel):
    days: int
    min_prs: int
    quality_observed: bool
    rows: list[ModelQuality]
    recommendations: list[RoutingRecommendation]


def routing_scorecard(
    store: SqliteRunStore | None,
    config: DispatchConfig,
    *,
    days: int,
    min_prs: int,
    now: datetime | None = None,
) -> RoutingScorecard:
    """Use one window of stored outcomes for both scorecard rows and advice."""
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    records = store.list_since(since) if store is not None else []
    quality = load_pr_quality(store, config, records) if store is not None else {}
    card = build_scorecard(records, quality_by_pr=quality)
    return RoutingScorecard(
        days=days,
        min_prs=min_prs,
        quality_observed=card.quality_observed,
        rows=[ModelQuality.model_validate(row) for row in scorecard_rows(card)],
        recommendations=recommend_routing(
            card,
            config.routing,
            min_prs=min_prs,
            fallback_model=config.agent.model,
        ),
    )
