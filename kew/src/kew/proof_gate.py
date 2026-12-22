"""Offline proof-receipt gate (``verify.proof_gate``) for formal/PBT/UI proofs.

Reads committed ``proof-receipt/0.1`` JSON bytes (produced by Lean 4, Kani,
Rattle/AnTT, Hypothesis, or Playwright verify containers) and evaluates them
offline against ``[verify.proof_gate]`` thresholds without network access or
host execution of candidate code.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kew._ed25519 import verify_ed25519
from kew.config import ProofGateConfig
from kew.review_contract import PRE_REVIEW_GATE_LOCATION, GateFinding

PROOF_GATE_NAME = "verify.proof_gate"
PROOF_RECEIPT_SPEC: Literal["proof-receipt/0.1"] = "proof-receipt/0.1"
PROOF_RECEIPT_SIGNATURE_SCHEMA = "kew/proof-receipt-sig@1"
MAX_RECEIPT_BYTES = 1024 * 1024
SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"
_COMMIT_SHA_PATTERN = r"^[0-9a-f]{40}$"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_FUTURE_SKEW = timedelta(seconds=-60)
_MAX_DETAIL_CHARS = 300

ProofKind = Literal["formal", "invariant", "behavioral"]
ProverName = Literal["lean4", "kani", "rattle", "antt", "hypothesis", "playwright"]


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("created_at_utc must be timezone-aware (UTC)")
    return value.astimezone(UTC)


def _normalize_now(now_utc: datetime | None) -> datetime:
    if now_utc is None:
        return datetime.now(UTC)
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware (UTC)")
    return now_utc.astimezone(UTC)


class ProofArtifactRef(BaseModel):
    """Content-addressed media or trace artifact bound to a proof receipt."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    kind: Literal["video", "screenshot", "trace", "log", "certificate"]
    sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    path: str = Field(min_length=1)


class ProofReceipt(BaseModel):
    """Zero-float Ed25519-verifiable ``proof-receipt/0.1`` artifact."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    spec: Literal["proof-receipt/0.1"] = PROOF_RECEIPT_SPEC
    kind: ProofKind
    prover: ProverName
    prover_version: str = Field(min_length=1)
    toolchain_image_digest: str = Field(min_length=1)
    target_repo: str = Field(min_length=1)
    target_commit_sha: str | None = Field(default=None, pattern=_COMMIT_SHA_PATTERN)
    evaluated_tree_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    spec_tree_sha256: str | None = Field(default=None, pattern=SHA256_HEX_PATTERN)
    checks_executed: int = Field(ge=0)
    sorry_count: int = Field(default=0, ge=0)
    admit_count: int = Field(default=0, ge=0)
    unapproved_axioms: tuple[str, ...] = ()
    unsafe_or_partial_count: int = Field(default=0, ge=0)
    failed_checks: int = Field(default=0, ge=0)
    artifacts: tuple[ProofArtifactRef, ...] = ()
    created_at_utc: datetime
    verifier_key_id: str | None = Field(default=None, min_length=1)
    signature_hex: str | None = Field(default=None, min_length=1)

    @field_validator("unapproved_axioms", "artifacts", mode="before")
    @classmethod
    def _coerce_tuples(cls, value: object) -> object:
        if isinstance(value, list):
            return tuple(value)
        return value

    @field_validator("created_at_utc")
    @classmethod
    def _validate_created_at_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value)


class ProofGateVerdict(BaseModel):
    """Deterministic zero-float ``verify.proof_gate`` verdict."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    gate_name: str = PROOF_GATE_NAME
    passed: bool
    exit_code: int = Field(ge=0, le=1)
    reasons: tuple[str, ...] = ()
    kind: str | None = None
    prover: str | None = None
    checks_executed: int | None = None
    sorry_count: int | None = None
    admit_count: int | None = None
    unapproved_axioms: tuple[str, ...] = ()
    unsafe_or_partial_count: int | None = None
    failed_checks: int | None = None
    artifact_count: int = 0
    age_seconds: int | None = None


def canonical_proof_receipt_signing_bytes(
    receipt: ProofReceipt,
    *,
    verifier_key_id: str | None = None,
) -> bytes:
    """Build exact zero-float canonical UTF-8 JSON bytes signed by Ed25519."""
    key_id = verifier_key_id if verifier_key_id is not None else receipt.verifier_key_id
    if not key_id or not key_id.strip():
        raise ValueError("verifier_key_id must be non-empty for receipt signing")

    payload = {
        "schema": PROOF_RECEIPT_SIGNATURE_SCHEMA,
        "spec": receipt.spec,
        "verifier_key_id": key_id,
        "kind": receipt.kind,
        "prover": receipt.prover,
        "prover_version": receipt.prover_version,
        "toolchain_image_digest": receipt.toolchain_image_digest,
        "target_repo": receipt.target_repo,
        "target_commit_sha": receipt.target_commit_sha,
        "evaluated_tree_sha256": receipt.evaluated_tree_sha256,
        "spec_tree_sha256": receipt.spec_tree_sha256,
        "checks_executed": receipt.checks_executed,
        "sorry_count": receipt.sorry_count,
        "admit_count": receipt.admit_count,
        "unapproved_axioms": list(receipt.unapproved_axioms),
        "unsafe_or_partial_count": receipt.unsafe_or_partial_count,
        "failed_checks": receipt.failed_checks,
        "artifacts": [
            {
                "name": a.name,
                "kind": a.kind,
                "sha256": a.sha256,
                "path": a.path,
            }
            for a in receipt.artifacts
        ],
        "created_at_utc": receipt.created_at_utc.astimezone(UTC).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        ),
    }
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def verify_proof_receipt_signature(
    receipt: ProofReceipt,
    *,
    verifying_key_hex: str | None = None,
    verifying_keys: Mapping[str, str] | None = None,
) -> bool:
    """Verify a signed ``ProofReceipt`` Ed25519 signature offline."""
    if (verifying_key_hex is None) == (verifying_keys is None):
        raise ValueError("Specify exactly one of verifying_key_hex or verifying_keys")
    if not receipt.verifier_key_id or not receipt.signature_hex:
        return False
    pub_hex = (
        verifying_key_hex
        if verifying_key_hex is not None
        else (verifying_keys or {}).get(receipt.verifier_key_id)
    )
    if not pub_hex:
        return False
    clean_pub = pub_hex.strip().lower()
    clean_sig = receipt.signature_hex.strip().lower()
    if (
        not receipt.verifier_key_id.strip()
        or not _HEX64_RE.fullmatch(clean_pub)
        or not _HEX128_RE.fullmatch(clean_sig)
    ):
        return False
    signing_bytes = canonical_proof_receipt_signing_bytes(receipt)
    return verify_ed25519(
        bytes.fromhex(clean_pub), signing_bytes, bytes.fromhex(clean_sig)
    )


def _soundness_reasons(receipt: ProofReceipt, policy: ProofGateConfig) -> list[str]:
    reasons: list[str] = []
    if receipt.prover not in policy.allowed_provers:
        reasons.append("prover_not_allowed")
    if receipt.checks_executed < policy.min_checks_executed:
        reasons.append("checks_below_min")
    if receipt.failed_checks > 0:
        reasons.append("checks_failed")
    if policy.require_zero_sorry and (
        receipt.sorry_count > 0 or receipt.admit_count > 0
    ):
        reasons.append("sorry_or_admit_present")
    if policy.require_zero_unapproved_axioms and receipt.unapproved_axioms:
        reasons.append("unapproved_axioms_present")
    if receipt.unsafe_or_partial_count > 0:
        reasons.append("unsafe_or_partial_present")
    return reasons


def _freshness_reasons(age: timedelta, max_age_days: int) -> list[str]:
    reasons: list[str] = []
    if age < _FUTURE_SKEW:
        reasons.append("receipt_in_future")
    if age > timedelta(days=max_age_days):
        reasons.append("receipt_expired")
    return reasons


def _tree_reasons(
    receipt: ProofReceipt,
    policy: ProofGateConfig,
    expected_tree_sha256: str | None,
) -> list[str]:
    if not policy.require_tree_match:
        return []
    if not expected_tree_sha256:
        return ["expected_tree_sha256_missing"]
    if receipt.evaluated_tree_sha256 != expected_tree_sha256:
        return ["tree_sha256_mismatch"]
    return []


def _binding_reasons(
    receipt: ProofReceipt,
    policy: ProofGateConfig,
    *,
    expected_tree_sha256: str | None,
    age: timedelta,
) -> list[str]:
    reasons = [
        *_freshness_reasons(age, policy.max_proof_age_days),
        *_tree_reasons(receipt, policy, expected_tree_sha256),
    ]
    if (
        policy.expected_target_repo
        and receipt.target_repo != policy.expected_target_repo
    ):
        reasons.append("target_repo_mismatch")
    if (
        policy.expected_spec_tree_sha256
        and receipt.spec_tree_sha256 != policy.expected_spec_tree_sha256
    ):
        reasons.append("spec_tree_sha256_mismatch")
    if policy.require_signature and not verify_proof_receipt_signature(
        receipt, verifying_keys=policy.verifying_keys
    ):
        reasons.append("signature_invalid")
    return reasons


def _failure_verdict(*reasons: str) -> ProofGateVerdict:
    return ProofGateVerdict(passed=False, exit_code=1, reasons=reasons)


def evaluate_proof_gate_bytes(
    raw: bytes | None,
    policy: ProofGateConfig,
    *,
    expected_tree_sha256: str | None = None,
    now_utc: datetime | None = None,
) -> ProofGateVerdict:
    """Evaluate raw ``proof-receipt/0.1`` JSON bytes against *policy* offline."""
    if raw is None:
        return _failure_verdict("receipt_missing")
    if len(raw) > MAX_RECEIPT_BYTES:
        return _failure_verdict("receipt_too_large")
    try:
        receipt = ProofReceipt.model_validate_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValidationError, ValueError):
        return _failure_verdict("receipt_invalid")

    now = _normalize_now(now_utc)
    age = now - receipt.created_at_utc
    reasons = [
        *_soundness_reasons(receipt, policy),
        *_binding_reasons(
            receipt, policy, expected_tree_sha256=expected_tree_sha256, age=age
        ),
    ]
    passed = not reasons
    return ProofGateVerdict(
        passed=passed,
        exit_code=0 if passed else 1,
        reasons=tuple(reasons),
        kind=receipt.kind,
        prover=receipt.prover,
        checks_executed=receipt.checks_executed,
        sorry_count=receipt.sorry_count,
        admit_count=receipt.admit_count,
        unapproved_axioms=receipt.unapproved_axioms,
        unsafe_or_partial_count=receipt.unsafe_or_partial_count,
        failed_checks=receipt.failed_checks,
        artifact_count=len(receipt.artifacts),
        age_seconds=int(age.total_seconds()),
    )


def format_proof_gate_findings(
    verdict: ProofGateVerdict, *, receipt_path: str
) -> tuple[GateFinding, ...]:
    """Turn a failing :class:`ProofGateVerdict` into pre-review gate findings."""
    if verdict.passed:
        return ()
    summary = (
        f"{PROOF_GATE_NAME} refused {receipt_path}: {', '.join(verdict.reasons)}"
    )[:_MAX_DETAIL_CHARS]
    return (
        GateFinding(
            location=f"{PRE_REVIEW_GATE_LOCATION}:{PROOF_GATE_NAME}",
            summary=summary,
            command=PROOF_GATE_NAME,
            output=verdict.model_dump_json(),
            check=PROOF_GATE_NAME,
        ),
    )
