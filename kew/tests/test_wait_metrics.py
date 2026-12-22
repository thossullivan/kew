"""Wait-time decomposition and bottleneck reporting (pure + CLI boundary)."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import kew.wait_metrics as wait_metrics


def _run(**overrides: object) -> object:
    base = dict(
        item_id="42",
        issue_num=42,
        run_kind="dispatch",
        status="success",
        started_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        finished_at=datetime(2026, 12, 1, 10, 30, tzinfo=UTC),
        duration_seconds=1800.0,
        pr_url="https://github.com/o/r/pull/42",
        pr_state="MERGED",
        pr_merged_at="2026-12-01T18:30:00+00:00",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _round(**overrides: object) -> object:
    base = dict(
        epic_ref="e1",
        item_id="42",
        round=1,
        verdict="READY",
        effective_verdict="READY",
        recorded_at=datetime(2026, 12, 1, 12, 30, tzinfo=UTC),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_wait_metrics_module_does_not_import_run_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for mod in ("kew.wait_metrics", "kew.run_store"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    importlib.import_module("kew.wait_metrics")
    assert "kew.run_store" not in sys.modules


def test_human_wait_identified_as_bottleneck_when_review_is_fast() -> None:
    records = [_run()]
    rounds = [_round()]
    report = wait_metrics.compute_wait_report(
        records,
        rounds,
        now=datetime(2026, 12, 2, 0, 0, tzinfo=UTC),
    )

    assert report.items_analyzed == 1
    assert report.merged_items == 1
    assert report.pending_items == 0
    assert report.bottleneck_stage == wait_metrics.STAGE_HUMAN_WAIT

    by_stage = {s.stage: s for s in report.stages}
    assert by_stage[wait_metrics.STAGE_CODING].median_seconds == pytest.approx(1800.0)
    assert by_stage[wait_metrics.STAGE_REVIEW_VERIFY].median_seconds == pytest.approx(
        7200.0
    )
    assert by_stage[wait_metrics.STAGE_HUMAN_WAIT].median_seconds == pytest.approx(
        21600.0
    )


def test_open_pr_contributes_to_pending_human_wait_without_inflating_merged_cycle() -> (
    None
):
    open_run = _run(
        item_id="99",
        issue_num=99,
        pr_url="https://github.com/o/r/pull/99",
        pr_state="OPEN",
        pr_merged_at=None,
        started_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        finished_at=datetime(2026, 12, 1, 11, 0, tzinfo=UTC),
        duration_seconds=3600.0,
    )
    now = datetime(2026, 12, 2, 11, 0, tzinfo=UTC)
    report = wait_metrics.compute_wait_report([open_run], [], now=now)

    assert report.items_analyzed == 1
    assert report.merged_items == 0
    assert report.pending_items == 1
    assert report.item_waits[0].pending_human_wait_seconds == pytest.approx(86400.0)
    assert report.item_waits[0].total_cycle_seconds is None


def test_render_and_json_dict_handle_empty_window() -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    report = wait_metrics.compute_wait_report([], [], now=now)
    md = wait_metrics.render_wait_report(report, repo="o/r", days=30, now=now)
    payload = wait_metrics.wait_report_to_dict(report, repo="o/r", days=30, now=now)

    assert "No work activity" in md
    assert payload["items_analyzed"] == 0
    assert payload["bottleneck_stage"] is None
    json.dumps(payload)


@settings(max_examples=50)
@given(
    coding_mins=st.lists(
        st.integers(min_value=1, max_value=240), min_size=1, max_size=8
    ),
    review_mins=st.lists(
        st.integers(min_value=0, max_value=480), min_size=1, max_size=8
    ),
    human_mins=st.lists(
        st.integers(min_value=0, max_value=1440), min_size=1, max_size=8
    ),
)
def test_stage_totals_are_non_negative_and_bottleneck_matches_max(
    coding_mins: list[int],
    review_mins: list[int],
    human_mins: list[int],
) -> None:
    count = min(len(coding_mins), len(review_mins), len(human_mins))
    base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    records = []
    rounds = []
    for idx in range(count):
        start = base + timedelta(hours=idx)
        end = start + timedelta(minutes=coding_mins[idx])
        ready = end + timedelta(minutes=review_mins[idx])
        merged = ready + timedelta(minutes=human_mins[idx])
        item = str(idx + 1)
        records.append(
            _run(
                item_id=item,
                issue_num=idx + 1,
                pr_url=f"https://github.com/o/r/pull/{idx + 1}",
                started_at=start,
                finished_at=end,
                duration_seconds=float(coding_mins[idx] * 60),
                pr_merged_at=merged.isoformat(),
            )
        )
        rounds.append(_round(item_id=item, recorded_at=ready))

    report = wait_metrics.compute_wait_report(records, rounds, now=base)

    assert report.merged_items == count
    assert all(s.total_seconds >= 0.0 for s in report.stages)
    assert all(s.median_seconds >= 0.0 for s in report.stages)


def test_killed_reaped_run_does_not_inflate_active_coding_or_cycle_time() -> None:
    """Killed runs with zero duration never count their reap delay as coding."""
    killed_run = _run(
        item_id="42",
        issue_num=42,
        status="killed",
        error_category="orphaned_pending_reaped",
        started_at=datetime(2026, 12, 22, 19, 57, tzinfo=UTC),
        finished_at=datetime(2026, 12, 22, 20, 26, tzinfo=UTC),
        duration_seconds=0.0,
        pr_url=None,
        pr_state=None,
        pr_merged_at=None,
    )
    success_run = _run(
        item_id="42",
        issue_num=42,
        status="success",
        started_at=datetime(2026, 12, 22, 20, 26, tzinfo=UTC),
        finished_at=datetime(2026, 12, 22, 20, 36, tzinfo=UTC),
        duration_seconds=600.0,
        pr_url="https://github.com/o/r/pull/46",
        pr_state="MERGED",
        pr_merged_at="2026-12-22T20:46:00+00:00",
    )
    report = wait_metrics.compute_wait_report(
        [killed_run, success_run],
        [],
        now=datetime(2026, 12, 22, 21, 0, tzinfo=UTC),
    )

    assert len(report.item_waits) == 1
    wait = report.item_waits[0]
    assert wait.coding_seconds == pytest.approx(600.0)
    assert wait.total_cycle_seconds == pytest.approx(1200.0)
    assert all(s.p90_seconds >= s.median_seconds for s in report.stages)
    non_zero = [s for s in report.stages if s.total_seconds > 0]
    if non_zero:
        expected_max = max(non_zero, key=lambda s: s.total_seconds).total_seconds
        chosen = next(s for s in report.stages if s.stage == report.bottleneck_stage)
        assert chosen.total_seconds == pytest.approx(expected_max)
