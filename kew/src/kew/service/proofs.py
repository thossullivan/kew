"""Read-only proof receipts for the console: ``/api/proofs`` and its artifacts.

The receipt ``[verify.proof_gate]`` names is read from the checkout with every
path component opened ``O_NOFOLLOW`` and evaluated offline by
:func:`kew.proof_gate.evaluate_proof_gate_bytes`, with the checkout as the
artifacts root. Nothing a receipt names is ever executed: an artifact is only
read and hashed, and it is served only while the receipt verifies, only when its
bytes still match the receipt's SHA-256, and only under a fixed content-type
allowlist chosen by the artifact path's extension.
"""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ValidationError

from kew.config import ProofGateConfig
from kew.proof_gate import (
    MAX_RECEIPT_BYTES,
    ProofArtifactRef,
    ProofGateVerdict,
    ProofReceipt,
    evaluate_proof_gate_bytes,
    verify_proof_receipt_signature,
)
from kew.security_gate import compute_git_tree_sha256

_logger = logging.getLogger(__name__)

ARTIFACT_URL_PREFIX = "/api/proofs/artifact/"
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
ARTIFACT_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".json": "application/json",
    ".txt": "text/plain",
    ".log": "text/plain",
}
_READ_CHUNK_BYTES = 1024 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class ProofArtifactDTO(BaseModel):
    """One artifact the receipt names, and whether its bytes still match.

    ``url`` is set only when the receipt verifies, this artifact's bytes match,
    and its extension is on the served content-type allowlist.
    """

    name: str
    kind: str
    path: str
    sha256: str
    verified: bool
    url: str | None = None


class ProofsDTO(BaseModel):
    """``GET /api/proofs``: the configured proof gate's verdict on its receipt.

    ``configured`` is false, with every other field empty, when ``kew.toml``
    has no ``[verify.proof_gate]``. ``signed`` is true only when the receipt's
    Ed25519 signature verifies against one of the gate's ``verifying_keys``.
    """

    configured: bool
    receipt_path: str | None = None
    spec: str | None = None
    target_commit_sha: str | None = None
    passed: bool | None = None
    reasons: list[str] = []
    kind: str | None = None
    prover: str | None = None
    prover_version: str | None = None
    checks_executed: int | None = None
    failed_checks: int | None = None
    signed: bool = False
    verifier_key_id: str | None = None
    created_at_utc: datetime | None = None
    age_seconds: int | None = None
    artifacts: list[ProofArtifactDTO] = []


@dataclass(frozen=True)
class ServedArtifact:
    """Artifact bytes that matched the verified receipt, and their media type."""

    body: bytes
    media_type: str


@dataclass(frozen=True)
class ProofReading:
    """One evaluation of the configured receipt against its gate."""

    gate: ProofGateConfig
    root: Path
    receipt: ProofReceipt | None
    verdict: ProofGateVerdict


def _safe_parts(relpath: str) -> tuple[str, ...] | None:
    parts = tuple(part for part in relpath.split("/") if part not in ("", "."))
    unsafe = (
        "\x00" in relpath
        or "\\" in relpath
        or relpath.startswith("/")
        or ".." in parts
        or not parts
    )
    return None if unsafe else parts


def _open_beneath(root: Path, parts: tuple[str, ...]) -> int:
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child_fd = os.open(part, _DIR_FLAGS, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        return os.open(parts[-1], _FILE_FLAGS, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _read_regular(fd: int, relpath: str, limit: int) -> bytes | None:
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        _logger.warning("proof file %r is not a regular file", relpath)
        return None
    chunks: list[bytes] = []
    total = 0
    while total <= limit and (chunk := os.read(fd, _READ_CHUNK_BYTES)):
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)[: limit + 1]


def read_checkout_file(root: Path, relpath: str, *, limit: int) -> bytes | None:
    """Return up to ``limit + 1`` bytes of the regular file *relpath* under *root*.

    Every component below *root* is opened without following symlinks, so a
    link anywhere on the path refuses the read. Returns ``None`` when the path
    is absolute, holds ``..``, is missing, crosses a symlink or is not a regular
    file. A result longer than *limit* means the file is larger than *limit*.
    """
    parts = _safe_parts(relpath)
    if parts is None:
        _logger.warning("proof file path %r refused as unsafe", relpath)
        return None
    try:
        fd = _open_beneath(root, parts)
    except OSError as exc:
        _logger.warning("proof file %r not readable: %s", relpath, exc.strerror)
        return None
    try:
        return _read_regular(fd, relpath, limit)
    finally:
        os.close(fd)


def _proof_gate(config: Any) -> ProofGateConfig | None:
    gate = getattr(getattr(config, "verify", None), "proof_gate", None)
    return gate if isinstance(gate, ProofGateConfig) else None


def _expected_tree(gate: ProofGateConfig, root: Path) -> str | None:
    if not gate.require_tree_match:
        return None
    try:
        return compute_git_tree_sha256(root, "HEAD", exclude_paths=(gate.receipt_path,))
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        _logger.warning("proof gate cannot hash the checkout's HEAD tree: %s", exc)
        return None


def _parsed_receipt(raw: bytes | None) -> ProofReceipt | None:
    if raw is None or len(raw) > MAX_RECEIPT_BYTES:
        return None
    try:
        return ProofReceipt.model_validate_json(raw)
    except (ValidationError, ValueError) as exc:
        _logger.warning("proof receipt does not parse: %s", exc)
        return None


def read_proof_gate(
    config: Any, repo_dir: Path, *, now_utc: datetime | None = None
) -> ProofReading | None:
    """Evaluate the configured receipt, or return ``None`` when none is configured."""
    gate = _proof_gate(config)
    if gate is None:
        return None
    root = repo_dir.resolve()
    raw = read_checkout_file(root, gate.receipt_path, limit=MAX_RECEIPT_BYTES)
    verdict = evaluate_proof_gate_bytes(
        raw,
        gate,
        expected_tree_sha256=_expected_tree(gate, root),
        now_utc=now_utc,
        artifacts_root=root,
    )
    return ProofReading(
        gate=gate, root=root, receipt=_parsed_receipt(raw), verdict=verdict
    )


def _content_type(ref: ProofArtifactRef) -> str | None:
    return ARTIFACT_CONTENT_TYPES.get(PurePosixPath(ref.path).suffix.lower())


def _artifact_dtos(
    artifacts: Iterable[ProofArtifactRef], failed_paths: set[str], *, servable: bool
) -> list[ProofArtifactDTO]:
    dtos: list[ProofArtifactDTO] = []
    for ref in artifacts:
        verified = ref.path not in failed_paths
        shown = servable and verified and _content_type(ref) is not None
        dtos.append(
            ProofArtifactDTO(
                name=ref.name,
                kind=ref.kind,
                path=ref.path,
                sha256=ref.sha256,
                verified=verified,
                url=ARTIFACT_URL_PREFIX + quote(ref.name, safe="") if shown else None,
            )
        )
    return dtos


def _signature_verifies(receipt: ProofReceipt, gate: ProofGateConfig) -> bool:
    if receipt.signature_hex is None:
        return False
    return verify_proof_receipt_signature(receipt, verifying_keys=gate.verifying_keys)


def _receipt_facts(reading: ProofReading) -> dict[str, Any]:
    receipt = reading.receipt
    if receipt is None:
        return {}
    failed_paths = {
        failure.partition(":")[2] for failure in reading.verdict.artifact_failures
    }
    return {
        "spec": receipt.spec,
        "target_commit_sha": receipt.target_commit_sha,
        "prover_version": receipt.prover_version,
        "signed": _signature_verifies(receipt, reading.gate),
        "verifier_key_id": receipt.verifier_key_id,
        "created_at_utc": receipt.created_at_utc,
        "artifacts": _artifact_dtos(
            receipt.artifacts, failed_paths, servable=reading.verdict.passed
        ),
    }


def proofs_summary(
    config: Any, repo_dir: Path, *, now_utc: datetime | None = None
) -> ProofsDTO:
    """The ``GET /api/proofs`` document for *config*'s proof gate under *repo_dir*."""
    reading = read_proof_gate(config, repo_dir, now_utc=now_utc)
    if reading is None:
        return ProofsDTO(configured=False)
    verdict = reading.verdict
    return ProofsDTO(
        configured=True,
        receipt_path=reading.gate.receipt_path,
        passed=verdict.passed,
        reasons=list(verdict.reasons),
        kind=verdict.kind,
        prover=verdict.prover,
        checks_executed=verdict.checks_executed,
        failed_checks=verdict.failed_checks,
        age_seconds=verdict.age_seconds,
        **_receipt_facts(reading),
    )


def _servable_bytes(root: Path, ref: ProofArtifactRef) -> ServedArtifact | None:
    media_type = _content_type(ref)
    if media_type is None:
        _logger.info("proof artifact %r has no servable content type", ref.name)
        return None
    body = read_checkout_file(root, ref.path, limit=MAX_ARTIFACT_BYTES)
    if body is None or len(body) > MAX_ARTIFACT_BYTES:
        _logger.info("proof artifact %r is unreadable or too large", ref.name)
        return None
    if hashlib.sha256(body).hexdigest() != ref.sha256:
        _logger.warning("proof artifact %r no longer matches its receipt", ref.name)
        return None
    return ServedArtifact(body=body, media_type=media_type)


def verified_artifact(
    config: Any, repo_dir: Path, name: str, *, now_utc: datetime | None = None
) -> ServedArtifact | None:
    """The bytes of the artifact *name* in the verified receipt, or ``None``.

    ``None`` when no gate is configured, the receipt does not verify, it names
    no artifact *name*, the artifact's extension is off the allowlist, or the
    bytes read now differ from the receipt's SHA-256. The bytes returned are the
    exact bytes that were hashed.
    """
    reading = read_proof_gate(config, repo_dir, now_utc=now_utc)
    if reading is None or reading.receipt is None or not reading.verdict.passed:
        _logger.info("proof artifact %r refused: no verified receipt", name)
        return None
    ref = next((a for a in reading.receipt.artifacts if a.name == name), None)
    if ref is None:
        _logger.info("proof artifact %r is not named by the receipt", name)
        return None
    return _servable_bytes(reading.root, ref)
