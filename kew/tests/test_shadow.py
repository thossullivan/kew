"""Generalized passive shadow-mode evaluation, journal persistence, and scoring."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from kew.config import PolicyTiersConfig
from kew.shadow import (
    AGREE,
    DIVERGENT,
    KIND_POLICY,
    LOOSER,
    OUTCOME_CLEAN_MERGE,
    OUTCOME_REVERTED,
    STRICTER,
    ShadowObservation,
    append_shadow_observation,
    compute_shadow_report,
    evaluate_policy_shadow,
    load_shadow_observations,
    render_shadow_report,
    settle_shadow_observations,
    shadow_report_to_dict,
)

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def test_policy_shadow_records_looser_when_candidate_would_auto_merge_held_pr() -> None:
    obs = evaluate_policy_shadow(
        candidate_id="tiers-v2",
        candidate_tiers=PolicyTiersConfig(),
        item_id="42",
        pr_url="https://github.com/o/r/pull/42",
        head_sha="a" * 40,
        live_decision="HELD:human_review",
        touched_paths=["kew/src/kew/wait_metrics.py"],
        integrity_flags=(),
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ),
        now=NOW,
    )
    assert obs.shadow_kind == KIND_POLICY
    assert obs.shadow_decision == "WOULD_AUTO_MERGE"
    assert obs.agreement == LOOSER
    assert obs.cost_usd == 0.0


def test_policy_shadow_holds_critical_change_and_agrees_with_live_hold() -> None:
    obs = evaluate_policy_shadow(
        candidate_id="tiers-v2",
        candidate_tiers=PolicyTiersConfig(),
        item_id="43",
        pr_url="https://github.com/o/r/pull/43",
        head_sha="b" * 40,
        live_decision="HELD:human_review",
        touched_paths=["specs/Budget.lean"],
        integrity_flags=(),
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ),
        now=NOW,
    )
    assert obs.shadow_decision.startswith("WOULD_HOLD:human_required+missing:")
    assert obs.agreement == AGREE

    all_proofs = evaluate_policy_shadow(
        candidate_id="tiers-v2",
        candidate_tiers=PolicyTiersConfig(),
        item_id="44",
        pr_url="https://github.com/o/r/pull/44",
        head_sha="c" * 40,
        live_decision="HELD:human_review",
        touched_paths=["specs/Budget.lean"],
        integrity_flags=(),
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "security_gate",
            "adversarial_review_x2",
        ),
        now=NOW,
    )
    assert (
        all_proofs.shadow_decision
        == "WOULD_HOLD:human_required:formal_spec:specs/Budget.lean"
    )
    assert all_proofs.agreement == AGREE


def test_shadow_journal_roundtrip_and_settlement(tmp_path: Path) -> None:
    journal = tmp_path / "shadow-observations.jsonl"
    obs = evaluate_policy_shadow(
        candidate_id="tiers-v2",
        candidate_tiers=PolicyTiersConfig(),
        item_id="42",
        pr_url="https://github.com/o/r/pull/42",
        head_sha="a" * 40,
        live_decision="HELD:human_review",
        touched_paths=["kew/src/kew/wait_metrics.py"],
        integrity_flags=(),
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ),
        now=NOW,
    )
    append_shadow_observation(journal, obs)
    loaded = load_shadow_observations(journal)
    assert len(loaded) == 1
    assert loaded[0].item_id == "42"

    updated = settle_shadow_observations(
        journal,
        outcomes_by_pr={"https://github.com/o/r/pull/42": OUTCOME_CLEAN_MERGE},
        now=NOW,
    )
    assert updated == 1
    settled = load_shadow_observations(journal)
    assert settled[0].settled_outcome == OUTCOME_CLEAN_MERGE


def test_shadow_report_blocks_promotion_on_false_pass_and_renders_json() -> None:
    clean_obs = [
        ShadowObservation(
            observation_id=f"obs-{i}",
            shadow_kind=KIND_POLICY,
            candidate_id="tiers-v2",
            item_id=str(i),
            pr_url=f"https://github.com/o/r/pull/{i}",
            head_sha="a" * 40,
            live_decision="HELD:human_review",
            shadow_decision="WOULD_AUTO_MERGE",
            agreement=LOOSER,
            cost_usd=0.0,
            created_at=NOW.isoformat(),
            settled_outcome=OUTCOME_CLEAN_MERGE,
            settled_at=NOW.isoformat(),
        )
        for i in range(10)
    ]
    clean_report = compute_shadow_report(clean_obs, kind=KIND_POLICY, min_samples=10)
    assert clean_report.promotion_ready is True
    assert clean_report.false_passes == 0

    reverted_obs = [
        *clean_obs[:9],
        ShadowObservation(
            observation_id="obs-bad",
            shadow_kind=KIND_POLICY,
            candidate_id="tiers-v2",
            item_id="99",
            pr_url="https://github.com/o/r/pull/99",
            head_sha="b" * 40,
            live_decision="HELD:human_review",
            shadow_decision="WOULD_AUTO_MERGE",
            agreement=LOOSER,
            cost_usd=0.0,
            created_at=NOW.isoformat(),
            settled_outcome=OUTCOME_REVERTED,
            settled_at=NOW.isoformat(),
        ),
    ]
    bad_report = compute_shadow_report(reverted_obs, kind=KIND_POLICY, min_samples=10)
    assert bad_report.promotion_ready is False
    assert bad_report.false_passes == 1

    md = render_shadow_report(bad_report, days=30, now=NOW)
    payload = shadow_report_to_dict(bad_report, days=30, now=NOW)
    assert "Shadow report" in md
    assert payload["promotion_ready"] is False
    json.dumps(payload)


@settings(max_examples=40)
@given(
    agreements=st.lists(
        st.sampled_from([AGREE, STRICTER, LOOSER, DIVERGENT]),
        min_size=1,
        max_size=15,
    ),
    reverted_flags=st.lists(st.booleans(), min_size=1, max_size=15),
)
def test_shadow_report_counts_reconcile_and_false_pass_never_promotes(
    agreements: list[str],
    reverted_flags: list[bool],
) -> None:
    count = min(len(agreements), len(reverted_flags))
    obs = [
        ShadowObservation(
            observation_id=f"id-{i}",
            shadow_kind=KIND_POLICY,
            candidate_id="cand",
            item_id=str(i),
            pr_url=f"https://github.com/o/r/pull/{i}",
            head_sha="a" * 40,
            live_decision="HELD",
            shadow_decision="WOULD_AUTO_MERGE"
            if agreements[i] == LOOSER
            else "WOULD_HOLD",
            agreement=agreements[i],
            cost_usd=0.0,
            created_at=NOW.isoformat(),
            settled_outcome=OUTCOME_REVERTED
            if reverted_flags[i]
            else OUTCOME_CLEAN_MERGE,
            settled_at=NOW.isoformat(),
        )
        for i in range(count)
    ]
    report = compute_shadow_report(obs, kind=KIND_POLICY, min_samples=5)
    assert (
        report.agree_count
        + report.stricter_count
        + report.looser_count
        + report.divergent_count
    ) == report.total_observations
    if report.false_passes > 0 or report.settled_observations < 5:
        assert report.promotion_ready is False
