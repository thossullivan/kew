"""Offline proof-receipt gate (``verify.proof_gate``) for formal/PBT/UI proofs.

Reads committed ``proof-receipt/0.1`` JSON bytes (produced by Lean 4, Kani,
Rattle/AnTT, Hypothesis, or Playwright verify containers) and evaluates them
offline against ``[verify.proof_gate]`` thresholds without network access or
host execution of candidate code. Artifacts a receipt names (videos,
screenshots, traces, logs, certificates) are checked by content: each must be a
regular, non-symlinked file under the artifacts root whose SHA-256 matches the
receipt. :func:`build_proof_receipt` and :func:`sign_proof_receipt` produce
receipts that both this module and ``kew-boundary verify-receipt`` accept.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kew._ed25519 import ed25519_public_key, sign_ed25519, verify_ed25519
from kew.config import ProofGateConfig
from kew.review_contract import PRE_REVIEW_GATE_LOCATION, GateFinding

_logger = logging.getLogger(__name__)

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
_HASH_CHUNK_BYTES = 1024 * 1024

ProofKind = Literal["formal", "invariant", "behavioral"]
ProverName = Literal["lean4", "kani", "rattle", "antt", "hypothesis", "playwright"]
ArtifactKind = Literal["video", "screenshot", "trace", "log", "certificate"]
ArtifactRefusal = Literal[
    "artifact_missing", "artifact_path_unsafe", "artifact_sha256_mismatch"
]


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
    kind: ArtifactKind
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
    artifact_failures: tuple[str, ...] = ()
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


def build_proof_receipt(
    *,
    kind: ProofKind,
    prover: ProverName,
    prover_version: str,
    toolchain_image_digest: str,
    target_repo: str,
    evaluated_tree_sha256: str,
    checks_executed: int,
    failed_checks: int = 0,
    unsafe_or_partial_count: int = 0,
    target_commit_sha: str | None = None,
    spec_tree_sha256: str | None = None,
    artifacts: Iterable[ProofArtifactRef] = (),
    created_at_utc: datetime | None = None,
) -> ProofReceipt:
    """Return an unsigned ``proof-receipt/0.1`` with the given facts.

    ``created_at_utc`` defaults to the current UTC second. Raises
    ``pydantic.ValidationError`` when a field breaks the receipt schema.
    """
    created = (
        datetime.now(UTC).replace(microsecond=0)
        if created_at_utc is None
        else created_at_utc
    )
    return ProofReceipt.model_validate(
        {
            "kind": kind,
            "prover": prover,
            "prover_version": prover_version,
            "toolchain_image_digest": toolchain_image_digest,
            "target_repo": target_repo,
            "target_commit_sha": target_commit_sha,
            "evaluated_tree_sha256": evaluated_tree_sha256,
            "spec_tree_sha256": spec_tree_sha256,
            "checks_executed": checks_executed,
            "failed_checks": failed_checks,
            "unsafe_or_partial_count": unsafe_or_partial_count,
            "artifacts": tuple(artifacts),
            "created_at_utc": created,
        }
    )


def proof_signing_public_key_hex(seed: bytes) -> str:
    """Return the hex Ed25519 public key that verifies receipts signed by *seed*."""
    return ed25519_public_key(seed).hex()


def sign_proof_receipt(
    receipt: ProofReceipt, *, seed: bytes, key_id: str
) -> ProofReceipt:
    """Return *receipt* bound to *key_id* and signed with the Ed25519 *seed*.

    The signature covers :func:`canonical_proof_receipt_signing_bytes`, so the
    result verifies with :func:`verify_proof_receipt_signature` and with
    ``kew-boundary verify-receipt --kind proof``. Raises ``ValueError`` when
    *key_id* is blank or padded with whitespace, or *seed* is not 32 bytes.
    """
    if not key_id or key_id != key_id.strip():
        raise ValueError("key_id must be non-empty without surrounding whitespace")
    bound = receipt.model_copy(
        update={"verifier_key_id": key_id, "signature_hex": None}
    )
    signature = sign_ed25519(seed, canonical_proof_receipt_signing_bytes(bound))
    return bound.model_copy(update={"signature_hex": signature.hex()})


def proof_receipt_bytes(receipt: ProofReceipt) -> bytes:
    """Return the newline-terminated UTF-8 JSON bytes a receipt file holds."""
    return receipt.model_dump_json().encode("utf-8") + b"\n"


class ArtifactRefused(ValueError):
    """An artifact path is unsafe, missing, or its bytes differ from the receipt.

    ``reason`` is the verdict reason code and ``path`` the receipt-relative path.
    """

    def __init__(self, reason: ArtifactRefusal, path: str) -> None:
        super().__init__(f"{reason}: {path}")
        self.reason: ArtifactRefusal = reason
        self.path = path


_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _artifact_parts(relpath: str) -> tuple[str, ...]:
    unsafe = (
        not relpath
        or "\x00" in relpath
        or "\\" in relpath
        or PurePosixPath(relpath).is_absolute()
        or _DRIVE_PREFIX_RE.match(relpath) is not None
    )
    parts = tuple(part for part in relpath.split("/") if part not in ("", "."))
    if unsafe or not parts or ".." in parts:
        _logger.warning("proof artifact path %r refused as unsafe", relpath)
        raise ArtifactRefused("artifact_path_unsafe", relpath)
    return parts


def _open_refusal(exc: OSError, relpath: str) -> ArtifactRefused:
    reason: ArtifactRefusal = (
        "artifact_missing" if exc.errno == errno.ENOENT else "artifact_path_unsafe"
    )
    _logger.warning(
        "proof artifact %r refused as %s: %s", relpath, reason, exc.strerror
    )
    return ArtifactRefused(reason, relpath)


def _open_artifact(root: Path, relpath: str) -> int:
    parts = _artifact_parts(relpath)
    try:
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise _open_refusal(exc, relpath) from None
    try:
        for part in parts[:-1]:
            child_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        return os.open(parts[-1], _FILE_OPEN_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        raise _open_refusal(exc, relpath) from None
    finally:
        os.close(dir_fd)


def artifact_sha256(root: Path, relpath: str) -> str:
    """Return the SHA-256 hex digest of the artifact at *relpath* under *root*.

    *relpath* must be a relative POSIX path without ``..`` segments; every
    component below *root* is opened without following symlinks and the final
    one must be a regular file. Raises :class:`ArtifactRefused` otherwise.
    """
    fd = _open_artifact(root, relpath)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            _logger.warning("proof artifact %r is not a regular file", relpath)
            raise ArtifactRefused("artifact_path_unsafe", relpath)
        digest = hashlib.sha256()
        while chunk := os.read(fd, _HASH_CHUNK_BYTES):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def artifact_ref_for_file(
    root: Path, kind: ArtifactKind, relpath: str, *, name: str | None = None
) -> ProofArtifactRef:
    """Return a content-addressed reference to the artifact *relpath* under *root*.

    The stored path is *relpath* normalised to ``/``-joined segments; *name*
    defaults to that path. Raises :class:`ArtifactRefused` when the file cannot
    be read safely.
    """
    normalized = "/".join(_artifact_parts(relpath))
    digest = artifact_sha256(root, normalized)
    return ProofArtifactRef(
        name=name or normalized, kind=kind, sha256=digest, path=normalized
    )


def verify_artifact_ref(root: Path, ref: ProofArtifactRef) -> ArtifactRefusal | None:
    """Return why *ref* fails content verification under *root*, or ``None``."""
    try:
        actual = artifact_sha256(root, ref.path)
    except ArtifactRefused as exc:
        _logger.warning("proof artifact %r failed verification: %s", ref.name, exc)
        return exc.reason
    if actual != ref.sha256:
        _logger.warning("proof artifact %r sha256 differs from receipt", ref.name)
        return "artifact_sha256_mismatch"
    return None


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


def _artifact_kind_reasons(receipt: ProofReceipt, policy: ProofGateConfig) -> list[str]:
    present = {artifact.kind for artifact in receipt.artifacts}
    if any(kind not in present for kind in policy.required_artifact_kinds):
        return ["required_artifact_kind_missing"]
    return []


def _artifact_checks(
    receipt: ProofReceipt,
    policy: ProofGateConfig,
    artifacts_root: Path | None,
) -> tuple[list[str], tuple[str, ...]]:
    reasons = _artifact_kind_reasons(receipt, policy)
    if artifacts_root is None:
        if policy.require_artifacts_present:
            reasons.append("artifacts_root_missing")
        return reasons, ()
    failures = [
        (reason, ref.path)
        for ref in receipt.artifacts
        if (reason := verify_artifact_ref(artifacts_root, ref)) is not None
    ]
    reasons.extend(dict.fromkeys(reason for reason, _ in failures))
    return reasons, tuple(f"{reason}:{path}" for reason, path in failures)


def _failure_verdict(*reasons: str) -> ProofGateVerdict:
    return ProofGateVerdict(passed=False, exit_code=1, reasons=reasons)


def evaluate_proof_gate_bytes(
    raw: bytes | None,
    policy: ProofGateConfig,
    *,
    expected_tree_sha256: str | None = None,
    now_utc: datetime | None = None,
    artifacts_root: Path | None = None,
) -> ProofGateVerdict:
    """Evaluate raw ``proof-receipt/0.1`` JSON bytes against *policy* offline.

    When *artifacts_root* is given every artifact the receipt names must be a
    regular, non-symlinked file under it whose SHA-256 matches the receipt;
    ``policy.require_artifacts_present`` refuses a receipt evaluated without
    one. ``policy.required_artifact_kinds`` must each appear in the receipt.
    """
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
    artifact_reasons, artifact_failures = _artifact_checks(
        receipt, policy, artifacts_root
    )
    reasons = [
        *_soundness_reasons(receipt, policy),
        *_binding_reasons(
            receipt, policy, expected_tree_sha256=expected_tree_sha256, age=age
        ),
        *artifact_reasons,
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
        artifact_failures=artifact_failures,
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
