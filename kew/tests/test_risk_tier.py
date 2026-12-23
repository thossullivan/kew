"""Host-side risk-tier classification and proof-bundle eligibility tests."""

from __future__ import annotations

import importlib
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kew.config import PolicyTiersConfig
from kew.risk_tier import (
    MERGE_MODE_HUMAN,
    MERGE_MODE_STANDING,
    TIER_CRITICAL,
    TIER_ELEVATED,
    TIER_ROUTINE,
    classify_change,
    evaluate_proof_bundle,
)


def test_risk_tier_module_does_not_import_run_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for mod in ("kew.risk_tier", "kew.run_store"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    importlib.import_module("kew.risk_tier")
    assert "kew.run_store" not in sys.modules


def test_routine_change_with_required_proofs_is_auto_merge_eligible() -> None:
    classification = classify_change(["kew/src/kew/wait_metrics.py"])
    assert classification.tier == TIER_ROUTINE
    assert classification.escalation_reasons == ()

    verdict = evaluate_proof_bundle(
        classification,
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ),
    )
    assert verdict.merge_mode == MERGE_MODE_STANDING
    assert verdict.missing_proofs == ()
    assert verdict.eligible_for_auto_merge is True


def test_missing_required_proof_blocks_auto_merge_even_for_routine() -> None:
    classification = classify_change(["kew/src/kew/wait_metrics.py"])
    verdict = evaluate_proof_bundle(
        classification,
        satisfied_proofs=("static",),
    )
    assert verdict.eligible_for_auto_merge is False
    assert "held_out_base" in verdict.missing_proofs
    assert "invariants" in verdict.missing_proofs


def test_frontend_change_classifies_elevated_and_requires_behavioral_ui_proof() -> None:
    classification = classify_change(["frontend/src/routes/+page.svelte"])
    assert classification.tier == TIER_ELEVATED

    without_ui = evaluate_proof_bundle(
        classification,
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ),
    )
    assert without_ui.eligible_for_auto_merge is False
    assert "behavioral_ui" in without_ui.missing_proofs

    with_ui = evaluate_proof_bundle(
        classification,
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "behavioral_ui",
            "adversarial_review",
        ),
    )
    assert with_ui.eligible_for_auto_merge is True


@pytest.mark.parametrize(
    ("paths", "flags", "expected_reason_fragment"),
    [
        ([".github/workflows/ci.yml"], (), "gate_class"),
        (["specs/Budget.lean"], (), "formal_spec"),
        (["contracts/meter.rtl"], (), "formal_spec"),
        (["kew/src/kew/sandbox.py"], (), "critical_path"),
        (["kew/src/kew/security_gate.py"], (), "critical_path"),
        (["kew/src/kew/risk_tier.py"], (), "critical_path"),
        (["kew/src/kew/proof_gate.py"], (), "critical_path"),
        (["kew/src/kew/test_integrity.py"], (), "critical_path"),
        (["kew/src/kew/cli/govern.py"], (), "critical_path"),
        (["kew/src/kew/govern_publish.py"], (), "critical_path"),
        (["kew/src/kew/govern_review.py"], (), "critical_path"),
        (
            ["kew/src/kew/wait_metrics.py"],
            ("hypothesis_examples_lowered",),
            "integrity",
        ),
    ],
)
def test_critical_paths_formal_specs_and_integrity_flags_force_human_gate(
    paths: list[str],
    flags: tuple[str, ...],
    expected_reason_fragment: str,
) -> None:
    classification = classify_change(paths, integrity_flags=flags)
    assert classification.tier == TIER_CRITICAL
    assert any(expected_reason_fragment in r for r in classification.escalation_reasons)

    verdict = evaluate_proof_bundle(
        classification,
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "security_gate",
            "formal_proof",
            "adversarial_review_x2",
        ),
    )
    assert verdict.merge_mode == MERGE_MODE_HUMAN
    assert verdict.eligible_for_auto_merge is False


def test_acceptance_contract_modification_forces_critical() -> None:
    classification = classify_change(
        ["kew/tests/test_ac_42.py"],
        acceptance_contract_paths=("kew/tests/test_ac_42.py",),
    )
    assert classification.tier == TIER_CRITICAL
    assert any("acceptance_contract" in r for r in classification.escalation_reasons)


def test_overlapping_critical_rules_emit_one_reason_per_path() -> None:
    classification = classify_change(
        ["kew.toml", "docker/agent.Dockerfile", "kew/pyproject.toml"],
        extra_gate_paths=("kew.toml", "kew/pyproject.toml"),
    )
    assert classification.tier == TIER_CRITICAL
    assert classification.escalation_reasons == (
        "gate_class:kew.toml:kew.toml",
        "gate_class:docker:docker/agent.Dockerfile",
        "gate_class:pyproject:kew/pyproject.toml",
    )


@settings(max_examples=40)
@given(
    extra_paths=st.lists(
        st.sampled_from(
            [
                "kew/src/kew/wait_metrics.py",
                "frontend/src/lib/Card.svelte",
                "docs/proof.md",
            ]
        ),
        max_size=5,
    ),
    critical_trigger=st.sampled_from(
        [
            ("specs/Audit.lean", ()),
            (".github/workflows/ci.yml", ()),
            ("kew.toml", ()),
            ("kew/src/kew/wait_metrics.py", ("formal_cheat_added",)),
            ("kew/src/kew/wait_metrics.py", ("asserts_removed",)),
        ]
    ),
)
def test_critical_escalation_is_monotone_and_never_auto_merges(
    extra_paths: list[str],
    critical_trigger: tuple[str, tuple[str, ...]],
) -> None:
    trigger_path, flags = critical_trigger
    classification = classify_change(
        [*extra_paths, trigger_path],
        integrity_flags=flags,
        policy_tiers=PolicyTiersConfig(),
    )
    assert classification.tier == TIER_CRITICAL
    verdict = evaluate_proof_bundle(
        classification,
        satisfied_proofs=(
            "static",
            "held_out_base",
            "invariants",
            "behavioral_ui",
            "security_gate",
            "formal_proof",
            "adversarial_review",
            "adversarial_review_x2",
        ),
    )
    assert verdict.merge_mode == MERGE_MODE_HUMAN
    assert verdict.eligible_for_auto_merge is False
