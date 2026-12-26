"""Compare configured routes against settled model outcomes without I/O."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from kew._table import render_table
from kew.config import RouteEntry, RoutingConfig
from kew.scorecard import (
    ComplexityRow,
    ModelRow,
    ModelScorecard,
    quality_demotion_reason,
)

DEFAULT_DAYS = 30
DEFAULT_MIN_PRS = 3
_LANES = ("simple", "medium", "complex", "default")
type _Row = ModelRow | ComplexityRow


@dataclass(frozen=True)
class RoutingRecommendation:
    """One lane decision. A demotion can lack a qualified replacement."""

    lane: str
    action: Literal["PROMOTE", "DEMOTE", "HOLD"]
    current_model: str
    current_prs: int
    recommended_model: str | None
    recommended_runner: str | None
    candidate_prs: int
    reason: str


def _settled(row: _Row) -> _Row:
    """Keep all spend but remove open and unknown outcomes from the sample."""
    return replace(
        row,
        opened=row.settled,
        integrity_flagged=row.integrity_flagged - row.unsettled_flagged,
        unsettled=0,
        unsettled_flagged=0,
    )


def _lane_rows(card: ModelScorecard, lane: str) -> dict[str, _Row]:
    if lane == "default":
        return {row.model: _settled(row) for row in card.rows}
    return {
        row.model: _settled(row.by_complexity[lane])
        for row in card.rows
        if lane in row.by_complexity
    }


def _rank(row: _Row) -> tuple[float, float]:
    """Prefer more clean merges per settled PR, then lower cost per clean merge."""
    cost = row.cost_per_clean_merge
    return -row.clean_merged / row.opened, cost if cost is not None else float("inf")


def _promotion_reason(candidate: _Row, active: _Row | None, min_prs: int) -> str | None:
    promoted = candidate.review_recommendation == "PROMOTE_CANDIDATE"
    if active is None or active.opened < min_prs:
        return "Scorecard promotion candidate" if promoted else None
    candidate_rank, active_rank = _rank(candidate), _rank(active)
    if candidate_rank[0] < active_rank[0]:
        return "Higher clean merge rate"
    if candidate_rank < active_rank:
        return "Lower cost per clean PR"
    if (
        candidate_rank == active_rank
        and promoted
        and active.review_recommendation != "PROMOTE_CANDIDATE"
    ):
        return "Scorecard promotion candidate"
    return None


def _best_candidate(
    rows: dict[str, _Row], current: str, min_prs: int
) -> tuple[str | None, str | None]:
    eligible = [
        name
        for name, row in rows.items()
        if name != current
        and name.strip().casefold() not in ("unknown", "")
        and row.opened >= min_prs
        and row.clean_merged
        and not row.reverted
        and not row.integrity_flagged
    ]
    for name in sorted(eligible, key=lambda name: (_rank(rows[name]), name)):
        reason = _promotion_reason(rows[name], rows.get(current), min_prs)
        if reason:
            return name, reason
    return None, None


def _recommend_lane(
    lane: str,
    rows: dict[str, _Row],
    route: RouteEntry,
    min_prs: int,
) -> RoutingRecommendation:
    active = rows.get(route.model, ModelRow(model=route.model))
    demotion = quality_demotion_reason(active) if active.opened >= min_prs else None
    candidate, promotion = _best_candidate(rows, route.model, min_prs)
    hold = "Too few settled PRs" if active.opened < min_prs else "No stronger candidate"
    runner = None
    candidate_prs = 0
    if candidate:
        runner = rows[candidate].merged_runner or route.runner or None
        candidate_prs = rows[candidate].opened
    return RoutingRecommendation(
        lane=lane,
        action="DEMOTE" if demotion else "PROMOTE" if promotion else "HOLD",
        current_model=route.model,
        current_prs=active.opened,
        recommended_model=candidate,
        recommended_runner=runner,
        candidate_prs=candidate_prs,
        reason=demotion or promotion or hold,
    )


def recommend_routing(
    card: ModelScorecard,
    routing: RoutingConfig | None,
    *,
    min_prs: int = DEFAULT_MIN_PRS,
    fallback_model: str = "",
) -> list[RoutingRecommendation]:
    """Use lane-specific evidence for explicit tiers and all evidence for default."""
    if min_prs < 1:
        raise ValueError("min_prs must be positive")
    if routing is None:
        return []
    decisions = []
    for lane in _LANES:
        entry = getattr(routing, lane)
        if entry is None:
            continue
        if isinstance(entry, str):
            entry = RouteEntry(runner=entry)
        route = RouteEntry(runner=entry.runner, model=entry.model or fallback_model)
        decisions.append(_recommend_lane(lane, _lane_rows(card, lane), route, min_prs))
    return decisions


def _quote(value: str) -> str:
    """Quote a TOML basic string, including controls and Unicode model ids."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def routing_toml(advice: Sequence[RoutingRecommendation]) -> str:
    """Render only lane assignments with a concrete replacement."""
    lines = ["[routing]"]
    for item in advice:
        if not item.recommended_model:
            continue
        fields = []
        if item.recommended_runner:
            fields.append(f"runner = {_quote(item.recommended_runner)}")
        fields.append(f"model = {_quote(item.recommended_model)}")
        lines.append(f"{item.lane} = {{ {', '.join(fields)} }}")
    return "\n".join(lines) if len(lines) > 1 else ""


def render_recommendations(advice: Sequence[RoutingRecommendation]) -> str:
    """Render a plain table and an optional TOML patch for manual application."""
    if not advice:
        return "No configured routing lanes."
    table = render_table(
        title="Routing advice (settled PRs)",
        columns=["Lane", "Action", "Current", "PRs", "Candidate", "PRs", "Reason"],
        rows=[
            [
                item.lane,
                item.action,
                _quote(item.current_model)[1:-1] or "-",
                str(item.current_prs),
                _quote(item.recommended_model or "-")[1:-1],
                str(item.candidate_prs) if item.recommended_model else "-",
                item.reason,
            ]
            for item in advice
        ],
    )
    snippet = routing_toml(advice)
    return f"{table}\n\n{snippet}" if snippet else table
