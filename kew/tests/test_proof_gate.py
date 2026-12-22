"""Offline proof-receipt gate (`verify.proof_gate`) contract and invariant tests."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from kew import _ed25519
from kew.config import DispatchConfig, ProofGateConfig, load_config
from kew.proof_gate import (
    PROOF_RECEIPT_SPEC,
    ProofArtifactRef,
    ProofReceipt,
    canonical_proof_receipt_signing_bytes,
    evaluate_proof_gate_bytes,
    format_proof_gate_findings,
    verify_proof_receipt_signature,
)

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
TREE_SHA = "a" * 64
SPEC_SHA = "b" * 64
COMMIT_SHA = "c" * 40
IMAGE_DIGEST = "sha256:" + "d" * 64


def _encode_point(pt: _ed25519._Point) -> bytes:
    x, y, z, _ = pt
    z_inv = pow(z, _ed25519._P - 2, _ed25519._P)
    ax = (x * z_inv) % _ed25519._P
    ay = (y * z_inv) % _ed25519._P
    encoded = ay | ((ax & 1) << 255)
    return encoded.to_bytes(32, "little")


def _make_keypair(seed_byte: int = 7) -> tuple[bytes, str]:
    seed = bytes([seed_byte]) * 32
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    pub_bytes = _encode_point(_ed25519._scalar_mult(scalar, _ed25519._BASE_POINT))
    return seed, pub_bytes.hex()


def _sign_ed25519(seed: bytes, message: bytes) -> str:
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    prefix = digest[32:]
    pub_bytes = _encode_point(_ed25519._scalar_mult(scalar, _ed25519._BASE_POINT))
    r = (
        int.from_bytes(hashlib.sha512(prefix + message).digest(), "little")
        % _ed25519._L
    )
    r_bytes = _encode_point(_ed25519._scalar_mult(r, _ed25519._BASE_POINT))
    k = (
        int.from_bytes(hashlib.sha512(r_bytes + pub_bytes + message).digest(), "little")
        % _ed25519._L
    )
    s = (r + k * scalar) % _ed25519._L
    return (r_bytes + s.to_bytes(32, "little")).hex()


def _signed_receipt_bytes(
    seed: bytes,
    *,
    key_id: str = "lean-local-v1",
    **overrides: object,
) -> bytes:
    base: dict[str, object] = {
        "spec": PROOF_RECEIPT_SPEC,
        "kind": "formal",
        "prover": "lean4",
        "prover_version": "4.18.0",
        "toolchain_image_digest": IMAGE_DIGEST,
        "target_repo": "thossullivan/kew",
        "target_commit_sha": COMMIT_SHA,
        "evaluated_tree_sha256": TREE_SHA,
        "spec_tree_sha256": SPEC_SHA,
        "checks_executed": 18,
        "sorry_count": 0,
        "admit_count": 0,
        "unapproved_axioms": (),
        "unsafe_or_partial_count": 0,
        "failed_checks": 0,
        "artifacts": (),
        "created_at_utc": NOW - timedelta(hours=1),
        "verifier_key_id": key_id,
    }
    base.update(overrides)
    unsigned = ProofReceipt.model_validate(base)
    sig_hex = _sign_ed25519(seed, canonical_proof_receipt_signing_bytes(unsigned))
    signed = unsigned.model_copy(update={"signature_hex": sig_hex})
    return signed.model_dump_json().encode("utf-8")


def test_signed_lean4_proof_receipt_passes_offline_gate() -> None:
    seed, pub_hex = _make_keypair(1)
    policy = ProofGateConfig(
        receipt_path=".kew/proof-receipt.json",
        allowed_provers=["lean4", "rattle", "hypothesis", "playwright"],
        expected_target_repo="thossullivan/kew",
        expected_spec_tree_sha256=SPEC_SHA,
        require_signature=True,
        verifying_keys={"lean-local-v1": pub_hex},
    )
    raw = _signed_receipt_bytes(seed)

    verdict = evaluate_proof_gate_bytes(
        raw,
        policy,
        expected_tree_sha256=TREE_SHA,
        now_utc=NOW,
    )
    assert verdict.passed is True
    assert verdict.exit_code == 0
    assert verdict.reasons == ()
    assert verdict.prover == "lean4"
    assert format_proof_gate_findings(verdict, receipt_path=policy.receipt_path) == ()


def test_behavioral_playwright_receipt_with_video_artifact_passes() -> None:
    seed, pub_hex = _make_keypair(2)
    policy = ProofGateConfig(
        receipt_path=".kew/behavioral-receipt.json",
        allowed_provers=["playwright"],
        require_signature=True,
        verifying_keys={"pw-v1": pub_hex},
    )
    raw = _signed_receipt_bytes(
        seed,
        key_id="pw-v1",
        kind="behavioral",
        prover="playwright",
        prover_version="1.52.0",
        checks_executed=6,
        artifacts=(
            ProofArtifactRef(
                name="approval-flow",
                kind="video",
                sha256="e" * 64,
                path="artifacts/approval-flow.webm",
            ),
        ),
    )

    verdict = evaluate_proof_gate_bytes(
        raw, policy, expected_tree_sha256=TREE_SHA, now_utc=NOW
    )
    assert verdict.passed is True
    assert verdict.artifact_count == 1


def test_tampered_signature_stale_receipt_and_tree_mismatch_fail_closed() -> None:
    seed, pub_hex = _make_keypair(3)
    policy = ProofGateConfig(
        receipt_path=".kew/proof-receipt.json",
        max_proof_age_days=7,
        require_tree_match=True,
        require_signature=True,
        verifying_keys={"lean-local-v1": pub_hex},
    )
    raw = _signed_receipt_bytes(seed, created_at_utc=NOW - timedelta(days=10))
    payload = json.loads(raw)
    payload["checks_executed"] = 999
    tampered = json.dumps(payload).encode("utf-8")

    verdict = evaluate_proof_gate_bytes(
        tampered, policy, expected_tree_sha256="f" * 64, now_utc=NOW
    )
    assert verdict.passed is False
    assert verdict.exit_code == 1
    assert "signature_invalid" in verdict.reasons
    assert "receipt_expired" in verdict.reasons
    assert "tree_sha256_mismatch" in verdict.reasons
    assert format_proof_gate_findings(verdict, receipt_path=policy.receipt_path)


def test_signature_verifier_rejects_wrong_key() -> None:
    seed, _ = _make_keypair(4)
    _, other_pub = _make_keypair(5)
    raw = _signed_receipt_bytes(seed)
    receipt = ProofReceipt.model_validate_json(raw)
    assert verify_proof_receipt_signature(receipt, verifying_key_hex=other_pub) is False


def test_verify_proof_gate_config_loads_and_protects_receipt_path(
    tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "kew.toml"
    cfg_file.write_text(
        "[verify.proof_gate]\n"
        'receipt_path = ".kew/proof-receipt.json"\n'
        'allowed_provers = ["lean4", "hypothesis"]\n'
        "max_proof_age_days = 7\n"
        "require_signature = false\n"
    )
    assert DispatchConfig().verify.proof_gate is None
    loaded = load_config(config_path=cfg_file)
    assert loaded.verify.proof_gate is not None
    assert loaded.verify.proof_gate.receipt_path == ".kew/proof-receipt.json"
    assert ".kew/proof-receipt.json" in loaded.epic.merge_gate_paths


@settings(max_examples=40)
@given(
    sorry_count=st.integers(min_value=0, max_value=3),
    admit_count=st.integers(min_value=0, max_value=3),
    unsafe_count=st.integers(min_value=0, max_value=3),
    failed_checks=st.integers(min_value=0, max_value=3),
    extra_axioms=st.lists(
        st.sampled_from(["Classical.choice", "evilAxiom"]), max_size=2
    ),
)
def test_any_soundness_escape_or_failed_check_refuses_proof_gate(
    sorry_count: int,
    admit_count: int,
    unsafe_count: int,
    failed_checks: int,
    extra_axioms: list[str],
) -> None:
    seed, pub_hex = _make_keypair(6)
    policy = ProofGateConfig(
        receipt_path=".kew/proof-receipt.json",
        require_signature=True,
        require_tree_match=False,
        verifying_keys={"lean-local-v1": pub_hex},
    )
    raw = _signed_receipt_bytes(
        seed,
        sorry_count=sorry_count,
        admit_count=admit_count,
        unsafe_or_partial_count=unsafe_count,
        failed_checks=failed_checks,
        unapproved_axioms=tuple(extra_axioms),
    )
    verdict = evaluate_proof_gate_bytes(raw, policy, now_utc=NOW)
    has_escape = bool(
        sorry_count or admit_count or unsafe_count or failed_checks or extra_axioms
    )
    assert verdict.passed is (not has_escape)
    assert verdict.exit_code == (1 if has_escape else 0)
