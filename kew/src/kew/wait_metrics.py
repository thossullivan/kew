"""Stage-by-stage wait-time decomposition and bottleneck identification.

Store-free by contract: this module never imports ``kew.run_store``. Callers
pass duck-typed run records and review-round records; every function is pure.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

_logger = logging.getLogger(__name__)

_Record = Any
_Round = Any

STAGE_CODING = "coding"
STAGE_REVIEW_VERIFY = "review_and_verify"
STAGE_HUMAN_WAIT = "human_wait"
STAGE_PENDING_HUMAN_WAIT = "pending_human_wait"

_STAGE_LABELS: dict[str, str] = {
    STAGE_CODING: "Active coding",
    STAGE_REVIEW_VERIFY: "Review & verification",
    STAGE_HUMAN_WAIT: "Human approval & merge wait",
    STAGE_PENDING_HUMAN_WAIT: "Open PR human wait (live)",
}

_NON_AUTHORING_RUN_KINDS = frozenset(
    {
        "review",
        "adversarial_review",
        "review_remediation",
        "review_stage",
        "ci_fix",
        "resolve",
        "acceptance_author",
        "triage",
    }
)
_EXCLUDED_RUN_KINDS = frozenset({"readiness_probe"})
_READY_VERDICTS = frozenset({"READY", "READY_WITH_RESIDUALS"})


@dataclass(frozen=True)
class ItemWait:
    """Wait-time decomposition for one work item."""

    item_id: str
    pr_url: str | None
    pr_state: str | None
    coding_seconds: float
    review_and_verify_seconds: float
    human_wait_seconds: float | None
    pending_human_wait_seconds: float | None
    total_cycle_seconds: float | None


@dataclass(frozen=True)
class StageWaitStats:
    """Aggregate wait metrics for one delivery stage."""

    stage: str
    label: str
    samples: int
    median_seconds: float
    p90_seconds: float
    total_seconds: float
    share_of_total_pct: float


@dataclass(frozen=True)
class WaitReport:
    """Window wait-time breakdown and headline bottleneck."""

    items_analyzed: int
    merged_items: int
    pending_items: int
    bottleneck_stage: str | None
    stages: tuple[StageWaitStats, ...]
    item_waits: tuple[ItemWait, ...]


def _parse_ts(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            _logger.warning("wait_metrics: unparseable timestamp %r: %s", value, exc)
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _item_key(rec: _Record) -> str:
    item_id = getattr(rec, "item_id", None)
    if item_id:
        return str(item_id)
    issue_num = getattr(rec, "issue_num", None)
    if issue_num:
        return str(issue_num)
    return str(getattr(rec, "pr_url", None) or getattr(rec, "run_id", "unknown"))


def _is_killed_or_reaped(rec: _Record) -> bool:
    return (
        getattr(rec, "status", None) == "killed"
        or getattr(rec, "error_category", None) == "orphaned_pending_reaped"
    )


def _run_duration(rec: _Record) -> float:
    dur = getattr(rec, "duration_seconds", None)
    if isinstance(dur, (int, float)) and dur > 0:
        return float(dur)
    if _is_killed_or_reaped(rec):
        return 0.0
    start = _parse_ts(getattr(rec, "started_at", None))
    end = _parse_ts(getattr(rec, "finished_at", None))
    if start is not None and end is not None:
        return max(0.0, (end - start).total_seconds())
    return 0.0


def _first_ready_at(rounds: Sequence[_Round]) -> datetime | None:
    ready_times = [
        ts
        for rnd in rounds
        if (getattr(rnd, "effective_verdict", None) or getattr(rnd, "verdict", None))
        in _READY_VERDICTS
        and (ts := _parse_ts(getattr(rnd, "recorded_at", None))) is not None
    ]
    return min(ready_times) if ready_times else None


def _merged_timestamp(runs: Sequence[_Record]) -> datetime | None:
    stamps = [
        ts
        for r in runs
        if (ts := _parse_ts(getattr(r, "pr_merged_at", None))) is not None
    ]
    return max(stamps) if stamps else None


def _latest_pr_info(runs: Sequence[_Record]) -> tuple[str | None, str | None]:
    pr_runs = [r for r in runs if getattr(r, "pr_url", None)]
    if not pr_runs:
        return None, None
    ordered = sorted(
        pr_runs,
        key=lambda r: (
            _parse_ts(getattr(r, "started_at", None))
            or datetime.min.replace(tzinfo=UTC)
        ),
    )
    states = [
        str(getattr(r, "pr_state", "")) for r in ordered if getattr(r, "pr_state", None)
    ]
    pr_state = "MERGED" if "MERGED" in states else (states[-1] if states else None)
    return str(ordered[-1].pr_url), pr_state


def _earliest_ts(runs: Sequence[_Record], attr: str) -> datetime | None:
    stamps = [ts for r in runs if (ts := _parse_ts(getattr(r, attr, None))) is not None]
    return min(stamps) if stamps else None


def _latest_ts(runs: Sequence[_Record], attr: str) -> datetime | None:
    stamps = [ts for r in runs if (ts := _parse_ts(getattr(r, attr, None))) is not None]
    return max(stamps) if stamps else None


def _elapsed(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def _is_authoring(rec: _Record) -> bool:
    return (
        getattr(rec, "run_kind", None) or "dispatch"
    ) not in _NON_AUTHORING_RUN_KINDS


def _human_waits(
    handoff_at: datetime | None,
    first_start: datetime | None,
    merged_at: datetime | None,
    pr_state: str | None,
    now: datetime | None,
) -> tuple[float | None, float | None, float | None]:
    human_wait = _elapsed(handoff_at, merged_at)
    if human_wait is not None:
        return human_wait, None, _elapsed(first_start, merged_at)
    pending_wait = _elapsed(handoff_at, now) if pr_state == "OPEN" else None
    return None, pending_wait, None


def _review_duration(
    author_end: datetime | None,
    ready_at: datetime | None,
    non_authoring: Sequence[_Record],
) -> float:
    review_elapsed = _elapsed(author_end, ready_at)
    if review_elapsed is not None:
        return review_elapsed
    return sum(_run_duration(r) for r in non_authoring)


def _split_runs(
    runs: Sequence[_Record],
) -> tuple[list[_Record], list[_Record]]:
    authoring: list[_Record] = []
    non_authoring: list[_Record] = []
    for rec in runs:
        (authoring if _is_authoring(rec) else non_authoring).append(rec)
    return authoring, non_authoring


def _build_item_wait(
    item_id: str,
    runs: Sequence[_Record],
    rounds: Sequence[_Round],
    now: datetime | None,
) -> ItemWait:
    authoring, non_authoring = _split_runs(runs)
    coding_sec = sum(_run_duration(r) for r in authoring)
    active_authoring = [
        r for r in authoring if not _is_killed_or_reaped(r)
    ] or authoring
    first_start = _earliest_ts(active_authoring or runs, "started_at")
    author_end = _latest_ts(active_authoring, "finished_at") or first_start
    ready_at = _first_ready_at(rounds)
    review_sec = _review_duration(author_end, ready_at, non_authoring)
    pr_url, pr_state = _latest_pr_info(runs)
    human_wait, pending_wait, total_cycle = _human_waits(
        ready_at or author_end, first_start, _merged_timestamp(runs), pr_state, now
    )
    return ItemWait(
        item_id=item_id,
        pr_url=pr_url,
        pr_state=pr_state,
        coding_seconds=coding_sec,
        review_and_verify_seconds=review_sec,
        human_wait_seconds=human_wait,
        pending_human_wait_seconds=pending_wait,
        total_cycle_seconds=total_cycle,
    )


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (rank - lo)


def _stage_stats(
    stage: str, values: Sequence[float], grand_total: float
) -> StageWaitStats:
    ordered = sorted(values)
    total = sum(ordered)
    share = (100.0 * total / grand_total) if grand_total > 0 else 0.0
    return StageWaitStats(
        stage=stage,
        label=_STAGE_LABELS[stage],
        samples=len(ordered),
        median_seconds=_percentile(ordered, 50.0),
        p90_seconds=_percentile(ordered, 90.0),
        total_seconds=total,
        share_of_total_pct=share,
    )


def _group_runs(records: Sequence[_Record]) -> dict[str, list[_Record]]:
    by_item: dict[str, list[_Record]] = {}
    for rec in records:
        if (getattr(rec, "run_kind", None) or "dispatch") not in _EXCLUDED_RUN_KINDS:
            by_item.setdefault(_item_key(rec), []).append(rec)
    return by_item


def _group_rounds(review_rounds: Sequence[_Round]) -> dict[str, list[_Round]]:
    rounds_by_item: dict[str, list[_Round]] = {}
    for rnd in review_rounds:
        key = str(getattr(rnd, "item_id", ""))
        if key:
            rounds_by_item.setdefault(key, []).append(rnd)
    return rounds_by_item


def _positive_attr(waits: Sequence[ItemWait], attr: str) -> list[float]:
    return [float(val) for w in waits if (val := getattr(w, attr)) > 0]


def _present_attr(waits: Sequence[ItemWait], attr: str) -> list[float]:
    return [float(val) for w in waits if (val := getattr(w, attr)) is not None]


def _summarize_stages(waits: Sequence[ItemWait]) -> tuple[StageWaitStats, ...]:
    stage_pairs = (
        (STAGE_CODING, _positive_attr(waits, "coding_seconds")),
        (STAGE_REVIEW_VERIFY, _positive_attr(waits, "review_and_verify_seconds")),
        (STAGE_HUMAN_WAIT, _present_attr(waits, "human_wait_seconds")),
        (STAGE_PENDING_HUMAN_WAIT, _present_attr(waits, "pending_human_wait_seconds")),
    )
    grand_total = sum(sum(vals) for _, vals in stage_pairs)
    return tuple(
        _stage_stats(name, vals, grand_total) for name, vals in stage_pairs if vals
    )


def compute_wait_report(
    records: Sequence[_Record],
    review_rounds: Sequence[_Round] = (),
    *,
    now: datetime | None = None,
) -> WaitReport:
    """Compute per-stage wait statistics and identify the primary bottleneck."""
    by_item = _group_runs(records)
    rounds_by_item = _group_rounds(review_rounds)
    waits = tuple(
        _build_item_wait(item_id, item_runs, rounds_by_item.get(item_id, ()), now)
        for item_id, item_runs in sorted(by_item.items())
    )
    stages = _summarize_stages(waits)
    non_zero = [s for s in stages if s.total_seconds > 0]
    bottleneck = (
        max(non_zero, key=lambda s: s.total_seconds).stage if non_zero else None
    )
    return WaitReport(
        items_analyzed=len(waits),
        merged_items=sum(1 for w in waits if w.total_cycle_seconds is not None),
        pending_items=sum(1 for w in waits if w.pending_human_wait_seconds is not None),
        bottleneck_stage=bottleneck,
        stages=stages,
        item_waits=waits,
    )


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60.0:.1f}m"
    if seconds < 86400:
        return f"{seconds / 3600.0:.1f}h"
    return f"{seconds / 86400.0:.1f}d"


def render_wait_report(
    report: WaitReport, *, repo: str, days: int, now: datetime
) -> str:
    """Render the stage wait-time breakdown as markdown. Pure — no I/O."""
    if report.items_analyzed == 0:
        return (
            f"# Wait-time report — {repo}\n\n"
            f"No work activity in the last {days} days.\n"
        )
    since = now - timedelta(days=days)
    bottleneck_label = (
        _STAGE_LABELS.get(report.bottleneck_stage, report.bottleneck_stage)
        if report.bottleneck_stage
        else "none"
    )
    lines = [
        f"# Wait-time report — {repo}",
        "",
        f"- **Period:** {since:%Y-%m-%d} → {now:%Y-%m-%d} ({days} days)",
        f"- **Generated:** {now:%Y-%m-%d %H:%M} UTC",
        f"- **Items analyzed:** {report.items_analyzed}"
        f" ({report.merged_items} merged, {report.pending_items} open)",
        f"- **Primary bottleneck:** {bottleneck_label}",
        "",
        "| Stage | Items | Median | p90 | Total | Share |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for st_row in report.stages:
        lines.append(
            f"| {st_row.label} | {st_row.samples}"
            f" | {_format_duration(st_row.median_seconds)}"
            f" | {_format_duration(st_row.p90_seconds)}"
            f" | {_format_duration(st_row.total_seconds)}"
            f" | {st_row.share_of_total_pct:.1f}% |"
        )
    return "\n".join(lines) + "\n"


def wait_report_to_dict(
    report: WaitReport, *, repo: str, days: int, now: datetime
) -> dict[str, Any]:
    """Serialize a :class:`WaitReport` to a stable JSON-ready dictionary."""
    return {
        "schema": 1,
        "repo": repo,
        "days": days,
        "generated_at": now.isoformat(),
        "items_analyzed": report.items_analyzed,
        "merged_items": report.merged_items,
        "pending_items": report.pending_items,
        "bottleneck_stage": report.bottleneck_stage,
        "stages": [
            {
                "stage": s.stage,
                "label": s.label,
                "samples": s.samples,
                "median_seconds": round(s.median_seconds, 2),
                "p90_seconds": round(s.p90_seconds, 2),
                "total_seconds": round(s.total_seconds, 2),
                "share_of_total_pct": round(s.share_of_total_pct, 2),
            }
            for s in report.stages
        ],
    }
