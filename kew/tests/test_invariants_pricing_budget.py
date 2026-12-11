"""Zero-mock Layer 2 Hypothesis invariants for pricing and budget enforcement."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kew.budget import BudgetExceeded, check_budget
from kew.config import BudgetConfig
from kew.pricing import (
    catalog_pricing,
    compute_cost_from_tokens,
    estimate_cost,
    is_free_model,
    is_priced_model,
)
from kew.run_store import RunRecord, SqliteRunStore

_CATALOG_MODELS = sorted(catalog_pricing().keys())
_TOKENS = st.integers(min_value=0, max_value=5_000_000)
_FREE_PREFIXES = st.sampled_from(["local/", "custom/", "ollama/"])
_BUDGET_STORE = SqliteRunStore(":memory:")


@settings(max_examples=100, deadline=None)
@given(
    model=st.sampled_from(_CATALOG_MODELS),
    in_tok=_TOKENS,
    out_tok=_TOKENS,
    cache_write=_TOKENS,
    cache_read=_TOKENS,
    delta=st.integers(min_value=0, max_value=1_000_000),
)
def test_pricing_is_non_negative_finite_and_monotonic(
    model: str,
    in_tok: int,
    out_tok: int,
    cache_write: int,
    cache_read: int,
    delta: int,
) -> None:
    """Adding tokens never decreases estimated cost, and cost is always finite >= 0."""
    base = compute_cost_from_tokens(
        model=model,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cache_creation_tokens=cache_write,
        cache_read_tokens=cache_read,
    )
    more_in = compute_cost_from_tokens(
        model=model,
        input_tokens=in_tok + delta,
        output_tokens=out_tok,
        cache_creation_tokens=cache_write,
        cache_read_tokens=cache_read,
    )
    more_out = compute_cost_from_tokens(
        model=model,
        input_tokens=in_tok,
        output_tokens=out_tok + delta,
        cache_creation_tokens=cache_write,
        cache_read_tokens=cache_read,
    )
    assert math.isfinite(base) and base >= 0.0
    assert more_in >= base - 1e-12
    assert more_out >= base - 1e-12


@settings(max_examples=80, deadline=None)
@given(
    prefix=_FREE_PREFIXES,
    name=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-:",
        min_size=1,
        max_size=32,
    ),
    in_tok=_TOKENS,
    out_tok=_TOKENS,
)
def test_local_and_custom_prefixed_models_always_price_at_zero(
    prefix: str, name: str, in_tok: int, out_tok: int
) -> None:
    """Local/custom prefixes are always priced models with exact $0.0 cost."""
    model = f"{prefix}{name}"
    assert is_free_model(model) is True
    assert is_priced_model(model) is True
    assert estimate_cost(model, input_tokens=in_tok, output_tokens=out_tok) == 0.0


@settings(max_examples=80, deadline=None)
@given(
    cap=st.floats(
        min_value=0.01, max_value=50.0, allow_nan=False, allow_infinity=False
    ),
    recorded_spends=st.lists(
        st.floats(min_value=0.0, max_value=20.0, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=6,
    ),
)
def test_budget_gate_refuses_whenever_recorded_spend_exceeds_cap(
    cap: float, recorded_spends: list[float]
) -> None:
    """check_budget always raises BudgetExceeded when recorded spend exceeds any cap."""
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    budget = BudgetConfig(
        per_issue_usd=cap,
        daily_usd=cap * 10.0,
        weekly_usd=cap * 20.0,
    )
    store = _BUDGET_STORE
    store._conn.execute("DELETE FROM runs")
    store._conn.commit()
    for idx, spend in enumerate(recorded_spends):
        store.save(
            RunRecord(
                run_id=f"run-{idx}",
                issue_num=42,
                branch="agent/issue-42",
                status="success",
                exit_code=0,
                started_at=now - timedelta(minutes=idx + 1),
                estimated_cost_usd=spend,
            )
        )
    total = sum(recorded_spends)
    if total > cap + 1e-9:
        with pytest.raises(BudgetExceeded) as exc_info:
            check_budget(store, budget, 42, now=now)
        assert exc_info.value.which_limit in {"per_issue", "daily", "weekly"}
    elif total < cap - 1e-9:
        status = check_budget(store, budget, 42, now=now)
        assert status.issue_spent_usd <= cap + 1e-9
