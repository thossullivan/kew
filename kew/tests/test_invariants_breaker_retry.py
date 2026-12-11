"""Zero-mock Layer 2 Hypothesis invariants for circuit breaker and spend rules."""

from __future__ import annotations

import math

from hypothesis import given, settings
from hypothesis import strategies as st

from kew.breaker import (
    MAX_DISCOUNTED_COMPACTIONS,
    RunBaseline,
    anomaly_threshold,
    compaction_adjusted_cost,
    evaluate_fleet,
    evaluate_run_live,
)

_NON_NEG_USD = st.floats(
    min_value=0.0, max_value=10_000.0, allow_nan=False, allow_infinity=False
)
_POS_USD = st.floats(
    min_value=0.01, max_value=10_000.0, allow_nan=False, allow_infinity=False
)
_ANY_USD = st.floats(
    min_value=-1_000.0, max_value=10_000.0, allow_nan=False, allow_infinity=False
)


@settings(max_examples=120, deadline=None)
@given(
    median_usd=st.one_of(st.none(), _NON_NEG_USD),
    sample_count=st.integers(min_value=0, max_value=20),
    min_samples=st.integers(min_value=5, max_value=25),
    reference_cost_usd=st.one_of(st.none(), _ANY_USD),
    factor=st.floats(
        min_value=0.5, max_value=20.0, allow_nan=False, allow_infinity=False
    ),
    abs_floor_usd=_NON_NEG_USD,
    floor_multiple=st.floats(
        min_value=0.0, max_value=20.0, allow_nan=False, allow_infinity=False
    ),
)
def test_anomaly_threshold_under_sampled_gate_fails_closed(
    median_usd: float | None,
    sample_count: int,
    min_samples: int,
    reference_cost_usd: float | None,
    factor: float,
    abs_floor_usd: float,
    floor_multiple: float,
) -> None:
    """Under-sampled buckets stay dormant unless every admissibility check clears."""
    threshold, source = anomaly_threshold(
        median_usd=median_usd,
        sample_count=sample_count,
        reference_cost_usd=reference_cost_usd,
        factor=factor,
        min_samples=min_samples,
        abs_floor_usd=abs_floor_usd,
        floor_multiple=floor_multiple,
    )
    established = median_usd is not None and sample_count >= min_samples
    if not established:
        thin = (
            median_usd is None
            or reference_cost_usd is None
            or sample_count < 3
            or reference_cost_usd <= 0
            or median_usd < reference_cost_usd
            or median_usd * floor_multiple <= 0
        )
        if thin:
            assert threshold is None
            assert source == "dormant"
        else:
            assert threshold is not None
            assert threshold >= max(median_usd * floor_multiple, abs_floor_usd)
            assert source in ("relative_floor", "abs_floor")


@settings(max_examples=120, deadline=None)
@given(
    median_usd=_POS_USD,
    delta_median=_NON_NEG_USD,
    sample_count=st.integers(min_value=10, max_value=100),
    factor=st.floats(
        min_value=0.5, max_value=20.0, allow_nan=False, allow_infinity=False
    ),
    abs_floor_usd=_NON_NEG_USD,
    floor_multiple=st.floats(
        min_value=0.0, max_value=20.0, allow_nan=False, allow_infinity=False
    ),
)
def test_anomaly_threshold_established_is_monotonic_and_respects_floors(
    median_usd: float,
    delta_median: float,
    sample_count: int,
    factor: float,
    abs_floor_usd: float,
    floor_multiple: float,
) -> None:
    """Established thresholds never drop below any floor or when median increases."""
    base, source = anomaly_threshold(
        median_usd=median_usd,
        sample_count=sample_count,
        reference_cost_usd=None,
        factor=factor,
        min_samples=10,
        abs_floor_usd=abs_floor_usd,
        floor_multiple=floor_multiple,
    )
    higher, _ = anomaly_threshold(
        median_usd=median_usd + delta_median,
        sample_count=sample_count,
        reference_cost_usd=None,
        factor=factor,
        min_samples=10,
        abs_floor_usd=abs_floor_usd,
        floor_multiple=floor_multiple,
    )
    assert base is not None and higher is not None
    assert math.isfinite(base) and math.isfinite(higher)
    assert source in ("median_factor", "relative_floor", "abs_floor")
    assert base >= max(median_usd * factor, median_usd * floor_multiple, abs_floor_usd)
    assert higher >= base


@settings(max_examples=120, deadline=None)
@given(
    live_cost_usd=_NON_NEG_USD,
    compaction_count=st.integers(min_value=-50, max_value=500),
    allowance_usd=_ANY_USD,
)
def test_compaction_adjusted_cost_never_inflates_and_caps_forged_compactions(
    live_cost_usd: float,
    compaction_count: int,
    allowance_usd: float,
) -> None:
    """Compaction discounts never inflate spend, go negative, or bypass the cap."""
    uncapped = compaction_adjusted_cost(live_cost_usd, compaction_count, allowance_usd)
    assert 0.0 <= uncapped <= live_cost_usd

    capped = compaction_adjusted_cost(
        live_cost_usd,
        compaction_count,
        allowance_usd,
        max_compactions=MAX_DISCOUNTED_COMPACTIONS,
    )
    max_discount = MAX_DISCOUNTED_COMPACTIONS * max(0.0, allowance_usd)
    assert capped >= max(0.0, live_cost_usd - max_discount) - 1e-9
    assert capped <= live_cost_usd


@settings(max_examples=120, deadline=None)
@given(
    threshold=st.one_of(st.none(), _POS_USD),
    live_cost_usd=_NON_NEG_USD,
    delta_cost=_NON_NEG_USD,
    compaction_count=st.integers(min_value=0, max_value=10),
    allowance_usd=_NON_NEG_USD,
)
def test_evaluate_run_live_is_monotonic_in_cost_and_dormant_safe(
    threshold: float | None,
    live_cost_usd: float,
    delta_cost: float,
    compaction_count: int,
    allowance_usd: float,
) -> None:
    """Higher live cost never clears a trip, and a dormant baseline never trips."""
    baseline = RunBaseline(
        median_usd=1.0 if threshold is not None else None,
        sample_count=10 if threshold is not None else 0,
        anomaly_threshold_usd=threshold,
        factor=3.0,
        model="claude-sonnet-4-6",
        complexity="medium",
        threshold_source="median_factor" if threshold is not None else "dormant",
    )
    first = evaluate_run_live(
        live_cost_usd,
        baseline,
        compaction_count=compaction_count,
        compaction_allowance_usd=allowance_usd,
    )
    second = evaluate_run_live(
        live_cost_usd + delta_cost,
        baseline,
        compaction_count=compaction_count,
        compaction_allowance_usd=allowance_usd,
    )
    if threshold is None:
        assert first is None and second is None
        return
    if first is not None:
        assert second is not None
        assert first.rule == "cost_anomaly"
        assert first.scope == "run"
        assert first.observed_usd is not None and first.threshold_usd is not None
        assert first.observed_usd > first.threshold_usd


@settings(max_examples=120, deadline=None)
@given(
    daily_spent=_NON_NEG_USD,
    daily_limit=_ANY_USD,
    weekly_spent=_NON_NEG_USD,
    weekly_limit=_ANY_USD,
)
def test_evaluate_fleet_daily_precedes_weekly_and_non_positive_limits_stay_dormant(
    daily_spent: float,
    daily_limit: float,
    weekly_spent: float,
    weekly_limit: float,
) -> None:
    """Daily breach always takes precedence over weekly; non-positive limits are off."""
    trip = evaluate_fleet(daily_spent, daily_limit, weekly_spent, weekly_limit)
    daily_breached = daily_limit > 0 and daily_spent > daily_limit
    weekly_breached = weekly_limit > 0 and weekly_spent > weekly_limit
    if daily_breached:
        assert trip is not None and trip.rule == "daily_breach"
        assert trip.scope == "fleet"
    elif weekly_breached:
        assert trip is not None and trip.rule == "weekly_breach"
        assert trip.scope == "fleet"
    else:
        assert trip is None
