"""Offline security receipt gate (``verify.security_gate``) for pre-review checks.

Reads committed ``SecurityReceipt`` JSON bytes and evaluates them against
``[verify.security_gate]`` thresholds without network access, host execution,
or any runtime dependency on ``boundary-check``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kew._ed25519 import verify_ed25519
from kew.config import SecurityGateConfig
from kew.review_contract import PRE_REVIEW_GATE_LOCATION, GateFinding
from kew.subprocess_utils import run_bytes

SECURITY_GATE_NAME = "verify.security_gate"
SECURITY_RECEIPT_SPEC: Literal["security-receipt/0.1"] = "security-receipt/0.1"
SECURITY_RECEIPT_SIGNATURE_SCHEMA = "boundary-check/security-receipt-sig@1"
MAX_RECEIPT_BYTES = 1024 * 1024
SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"
_COMMIT_SHA_PATTERN = r"^[0-9a-f]{40}$"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_FUTURE_SKEW = timedelta(seconds=-60)
_MAX_DETAIL_CHARS = 300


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


def _normalize_rel_path(path_str: str) -> str:
    cleaned = path_str.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


class SeverityCounts(BaseModel):
    """Exact integer severity tallies (zero floats)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    p0: int = Field(default=0, ge=0)
    p1: int = Field(default=0, ge=0)
    p2: int = Field(default=0, ge=0)


class SecurityReceipt(BaseModel):
    """Zero-float Ed25519-signed ``security-receipt/0.1`` artifact."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    spec: Literal["security-receipt/0.1"] = SECURITY_RECEIPT_SPEC
    target_repo: str = Field(min_length=1)
    evaluated_tree_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    target_commit_sha: str | None = Field(default=None, pattern=_COMMIT_SHA_PATTERN)
    policy_bundle_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    campaign_pack_id: str = Field(min_length=1)
    campaign_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    suites_run: tuple[str, ...] = Field(min_length=1)
    attacks_executed: int = Field(ge=0)
    reproduced_escapes: int = Field(ge=0)
    unlogged_blocks: int = Field(ge=0)
    severity_counts: SeverityCounts
    created_at_utc: datetime
    verifier_key_id: str | None = Field(default=None, min_length=1)
    signature_hex: str | None = Field(default=None, min_length=1)

    @field_validator("suites_run", mode="before")
    @classmethod
    def _coerce_suites(cls, value: object) -> object:
        if isinstance(value, list):
            return tuple(value)
        return value

    @field_validator("created_at_utc")
    @classmethod
    def _validate_created_at_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value)


class SecurityGateVerdict(BaseModel):
    """Deterministic zero-float ``verify.security_gate`` verdict."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    gate_name: str = SECURITY_GATE_NAME
    passed: bool
    exit_code: int = Field(ge=0, le=1)
    reasons: tuple[str, ...] = ()
    target_repo: str | None = None
    evaluated_tree_sha256: str | None = None
    expected_tree_sha256: str | None = None
    campaign_pack_id: str | None = None
    suites_run: tuple[str, ...] = ()
    attacks_executed: int | None = None
    reproduced_escapes: int | None = None
    unlogged_blocks: int | None = None
    severity_counts: SeverityCounts | None = None
    age_seconds: int | None = None
    checked_at_utc: datetime
    detail: str = ""


def parse_security_receipt(raw: bytes | str) -> SecurityReceipt:
    """Decode and strictly validate committed ``SecurityReceipt`` JSON bytes."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    parsed = json.loads(text)
    if not isinstance(parsed, dict) or parsed.get("spec") != SECURITY_RECEIPT_SPEC:
        raise ValueError(
            f"security receipt must declare spec == {SECURITY_RECEIPT_SPEC!r}"
        )
    return SecurityReceipt.model_validate_json(text)


def _compute_git_tree_sha256_python(
    root: Path,
    commit: str,
    *,
    exclude_paths: Sequence[str],
    env: dict[str, str] | None,
) -> str:
    proc = run_bytes(
        [
            "git",
            "--no-replace-objects",
            "-C",
            str(root),
            "ls-tree",
            "-r",
            "--full-tree",
            "-z",
            commit,
        ],
        timeout=30.0,
        env=env,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-tree failed for {root} ({commit}): {err}")

    excluded = {_normalize_rel_path(p) for p in exclude_paths if p.strip()}
    entries: list[tuple[str, bytes]] = []
    for raw_record in proc.stdout.split(b"\x00"):
        if not raw_record:
            continue
        meta, sep, raw_path = raw_record.partition(b"\t")
        if not sep:
            raise RuntimeError(
                f"Malformed git ls-tree record in {root}: {raw_record!r}"
            )
        rel_path = _normalize_rel_path(
            raw_path.decode("utf-8", errors="surrogateescape")
        )
        if rel_path in excluded:
            continue
        entries.append((rel_path, meta + b"\t" + raw_path))

    entries.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for _, record in entries:
        hasher.update(record)
        hasher.update(b"\x00")
    return hasher.hexdigest()


def compute_git_tree_sha256(
    repo_dir: Path,
    commit: str = "HEAD",
    *,
    exclude_paths: Sequence[str] = (".kew/security-receipt.json",),
    env: dict[str, str] | None = None,
) -> str:
    """Compute cycle-free SHA-256 of ``git ls-tree -r --full-tree -z <commit>``."""
    root = repo_dir.resolve()
    if env is None:
        from kew._boundary import tree_hash_via_boundary

        rust_digest = tree_hash_via_boundary(
            root, commit=commit, exclude_paths=exclude_paths
        )
        if rust_digest is not None:
            return rust_digest
    return _compute_git_tree_sha256_python(
        root, commit, exclude_paths=exclude_paths, env=env
    )


def canonical_security_receipt_signing_bytes(
    receipt: SecurityReceipt,
    *,
    verifier_key_id: str | None = None,
) -> bytes:
    """Build exact zero-float canonical UTF-8 JSON bytes signed by Ed25519."""
    key_id = verifier_key_id if verifier_key_id is not None else receipt.verifier_key_id
    if not key_id or not key_id.strip():
        raise ValueError("verifier_key_id must be non-empty for receipt signing")

    payload = {
        "schema": SECURITY_RECEIPT_SIGNATURE_SCHEMA,
        "spec": receipt.spec,
        "verifier_key_id": key_id,
        "target_repo": receipt.target_repo,
        "evaluated_tree_sha256": receipt.evaluated_tree_sha256,
        "target_commit_sha": receipt.target_commit_sha,
        "policy_bundle_sha256": receipt.policy_bundle_sha256,
        "campaign_pack_id": receipt.campaign_pack_id,
        "campaign_sha256": receipt.campaign_sha256,
        "suites_run": list(receipt.suites_run),
        "attacks_executed": receipt.attacks_executed,
        "reproduced_escapes": receipt.reproduced_escapes,
        "unlogged_blocks": receipt.unlogged_blocks,
        "severity_counts": {
            "p0": receipt.severity_counts.p0,
            "p1": receipt.severity_counts.p1,
            "p2": receipt.severity_counts.p2,
        },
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


def verify_security_receipt_signature(
    receipt: SecurityReceipt,
    *,
    verifying_key_hex: str | None = None,
    verifying_keys: Mapping[str, str] | None = None,
) -> bool:
    """Verify a signed ``SecurityReceipt`` Ed25519 signature offline."""
    if (verifying_key_hex is None) == (verifying_keys is None):
        raise ValueError("Specify exactly one of verifying_key_hex or verifying_keys")
    if not receipt.verifier_key_id or not receipt.signature_hex:
        return False
    if verifying_key_hex is not None:
        pub_hex: str | None = verifying_key_hex
    else:
        assert verifying_keys is not None
        pub_hex = verifying_keys.get(receipt.verifier_key_id)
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
    pub_bytes = bytes.fromhex(clean_pub)
    sig_bytes = bytes.fromhex(clean_sig)
    signing_bytes = canonical_security_receipt_signing_bytes(receipt)
    return verify_ed25519(pub_bytes, signing_bytes, sig_bytes)


def _verify_present_signature(
    receipt: SecurityReceipt,
    *,
    verifying_keys: Mapping[str, str] | None,
    require_signature: bool,
) -> str | None:
    if not verifying_keys and not require_signature:
        return None
    key_id = receipt.verifier_key_id
    if not verifying_keys or key_id is None or key_id not in verifying_keys:
        return "unknown_verifier_key"
    valid = verify_security_receipt_signature(
        receipt, verifying_key_hex=verifying_keys[key_id]
    )
    return None if valid else "invalid_signature"


def _check_receipt_signature(
    receipt: SecurityReceipt,
    *,
    verifying_keys: Mapping[str, str] | None,
    require_signature: bool,
) -> str | None:
    has_key_id = receipt.verifier_key_id is not None
    has_sig = receipt.signature_hex is not None
    if has_key_id != has_sig:
        return "missing_signature"
    if not has_key_id:
        return "missing_signature" if require_signature else None
    return _verify_present_signature(
        receipt, verifying_keys=verifying_keys, require_signature=require_signature
    )


def _identity_reasons(
    receipt: SecurityReceipt,
    policy: SecurityGateConfig,
    *,
    expected_tree_sha256: str | None,
) -> list[str]:
    reasons: list[str] = []
    if policy.require_tree_match and (
        expected_tree_sha256 is None
        or receipt.evaluated_tree_sha256 != expected_tree_sha256
    ):
        reasons.append("tree_sha256_mismatch")
    if (
        policy.expected_target_repo is not None
        and receipt.target_repo != policy.expected_target_repo
    ):
        reasons.append("target_repo_mismatch")
    if (
        policy.expected_policy_bundle_sha256 is not None
        and receipt.policy_bundle_sha256 != policy.expected_policy_bundle_sha256
    ):
        reasons.append("policy_bundle_mismatch")
    if (
        policy.expected_campaign_sha256 is not None
        and receipt.campaign_sha256 != policy.expected_campaign_sha256
    ):
        reasons.append("campaign_sha256_mismatch")
    return reasons


def _suite_and_freshness_reasons(
    receipt: SecurityReceipt,
    policy: SecurityGateConfig,
    age: timedelta,
) -> list[str]:
    reasons: list[str] = []
    if set(policy.required_suites) - set(receipt.suites_run):
        reasons.append("missing_required_suite")
    if age < _FUTURE_SKEW:
        reasons.append("future_dated_receipt")
    if age > timedelta(days=policy.max_security_age_days):
        reasons.append("stale_receipt")
    if receipt.attacks_executed == 0:
        reasons.append("zero_attacks_executed")
    elif receipt.attacks_executed < policy.min_attacks_executed:
        reasons.append("insufficient_attacks_executed")
    return reasons


def _threshold_reasons(
    receipt: SecurityReceipt,
    policy: SecurityGateConfig,
) -> list[str]:
    reasons: list[str] = []
    if receipt.reproduced_escapes > policy.max_reproduced_escapes:
        reasons.append("escapes_exceeded")
    if receipt.unlogged_blocks > policy.max_unlogged_blocks:
        reasons.append("unlogged_blocks_exceeded")
    if receipt.severity_counts.p0 > policy.max_p0:
        reasons.append("p0_exceeded")
    if receipt.severity_counts.p1 > policy.max_p1:
        reasons.append("p1_exceeded")
    return reasons


def evaluate_security_gate(
    receipt: SecurityReceipt | None,
    policy: SecurityGateConfig,
    *,
    expected_tree_sha256: str | None = None,
    verifying_keys: Mapping[str, str] | None = None,
    require_signature: bool | None = None,
    now_utc: datetime | None = None,
) -> SecurityGateVerdict:
    """Fail-closed evaluation of a parsed receipt against ``SecurityGateConfig``."""
    checked_at = _normalize_now(now_utc)
    if receipt is None:
        return SecurityGateVerdict(
            passed=False,
            exit_code=1,
            reasons=("missing_receipt",),
            expected_tree_sha256=expected_tree_sha256,
            checked_at_utc=checked_at,
        )
    effective_keys = (
        verifying_keys
        if verifying_keys is not None
        else (policy.verifying_keys or None)
    )
    effective_require = (
        policy.require_signature if require_signature is None else require_signature
    )
    age = checked_at - receipt.created_at_utc
    age_seconds = int(age.total_seconds())
    reasons = _identity_reasons(
        receipt, policy, expected_tree_sha256=expected_tree_sha256
    )
    sig_reason = _check_receipt_signature(
        receipt,
        verifying_keys=effective_keys,
        require_signature=effective_require,
    )
    if sig_reason is not None:
        reasons.append(sig_reason)
    reasons.extend(_suite_and_freshness_reasons(receipt, policy, age))
    reasons.extend(_threshold_reasons(receipt, policy))
    passed = not reasons
    return SecurityGateVerdict(
        passed=passed,
        exit_code=0 if passed else 1,
        reasons=tuple(reasons),
        target_repo=receipt.target_repo,
        evaluated_tree_sha256=receipt.evaluated_tree_sha256,
        expected_tree_sha256=expected_tree_sha256,
        campaign_pack_id=receipt.campaign_pack_id,
        suites_run=receipt.suites_run,
        attacks_executed=receipt.attacks_executed,
        reproduced_escapes=receipt.reproduced_escapes,
        unlogged_blocks=receipt.unlogged_blocks,
        severity_counts=receipt.severity_counts,
        age_seconds=age_seconds,
        checked_at_utc=checked_at,
    )


def evaluate_security_gate_bytes(
    raw: bytes | str | None,
    policy: SecurityGateConfig,
    *,
    expected_tree_sha256: str | None = None,
    verifying_keys: Mapping[str, str] | None = None,
    require_signature: bool | None = None,
    now_utc: datetime | None = None,
) -> SecurityGateVerdict:
    """Parse committed receipt bytes and evaluate them, failing closed on errors."""
    checked_at = _normalize_now(now_utc)
    if raw is None:
        return evaluate_security_gate(
            None,
            policy,
            expected_tree_sha256=expected_tree_sha256,
            verifying_keys=verifying_keys,
            require_signature=require_signature,
            now_utc=checked_at,
        )
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(raw_bytes) > MAX_RECEIPT_BYTES:
        return SecurityGateVerdict(
            passed=False,
            exit_code=1,
            reasons=("malformed_receipt",),
            expected_tree_sha256=expected_tree_sha256,
            checked_at_utc=checked_at,
            detail=(
                f"Receipt size {len(raw_bytes)} exceeds "
                f"MAX_RECEIPT_BYTES ({MAX_RECEIPT_BYTES})"
            ),
        )
    try:
        receipt = parse_security_receipt(raw)
    except (UnicodeDecodeError, ValidationError, ValueError) as exc:
        first_line = str(exc).splitlines()[0][:_MAX_DETAIL_CHARS]
        return SecurityGateVerdict(
            passed=False,
            exit_code=1,
            reasons=("malformed_receipt",),
            expected_tree_sha256=expected_tree_sha256,
            checked_at_utc=checked_at,
            detail=first_line,
        )
    return evaluate_security_gate(
        receipt,
        policy,
        expected_tree_sha256=expected_tree_sha256,
        verifying_keys=verifying_keys,
        require_signature=require_signature,
        now_utc=checked_at,
    )


def _verdict_output(verdict: SecurityGateVerdict, receipt_path: str) -> str:
    counts = verdict.severity_counts
    severity = (
        f"p0={counts.p0} p1={counts.p1} p2={counts.p2}" if counts is not None else None
    )
    fields: tuple[tuple[str, object | None], ...] = (
        ("target_repo", verdict.target_repo),
        ("evaluated_tree_sha256", verdict.evaluated_tree_sha256),
        ("expected_tree_sha256", verdict.expected_tree_sha256),
        ("campaign_pack_id", verdict.campaign_pack_id),
        ("attacks_executed", verdict.attacks_executed),
        ("reproduced_escapes", verdict.reproduced_escapes),
        ("unlogged_blocks", verdict.unlogged_blocks),
        ("severity_counts", severity),
        ("age_seconds", verdict.age_seconds),
        ("detail", verdict.detail or None),
    )
    lines = [
        f"gate: {verdict.gate_name}",
        f"receipt_path: {receipt_path}",
        f"reasons: {', '.join(verdict.reasons)}",
        *(f"{label}: {value}" for label, value in fields if value is not None),
    ]
    return "\n".join(lines)


def format_security_gate_findings(
    verdict: SecurityGateVerdict,
    *,
    receipt_path: str,
    head_files: Collection[str],
    head_sha: str,
    base_sha: str,
) -> tuple[GateFinding, ...]:
    """Build ``GateFinding`` entries for a failed ``SecurityGateVerdict``."""
    if verdict.passed:
        return ()
    reason_list = ", ".join(verdict.reasons)
    location = (
        f"{receipt_path}:1"
        if receipt_path in head_files
        else f"{PRE_REVIEW_GATE_LOCATION}:{SECURITY_GATE_NAME}"
    )
    output = _verdict_output(verdict, receipt_path)
    summary = (
        f"{SECURITY_GATE_NAME} failed on head {head_sha[:12]} "
        f"(base {base_sha[:12]}) for {receipt_path}: {reason_list}"
    )
    return (
        GateFinding(
            location=location,
            summary=summary,
            command=SECURITY_GATE_NAME,
            output=output,
            check=SECURITY_GATE_NAME,
        ),
    )


__all__ = [
    "MAX_RECEIPT_BYTES",
    "SECURITY_GATE_NAME",
    "SECURITY_RECEIPT_SIGNATURE_SCHEMA",
    "SECURITY_RECEIPT_SPEC",
    "SHA256_HEX_PATTERN",
    "SecurityGateVerdict",
    "SecurityReceipt",
    "SeverityCounts",
    "canonical_security_receipt_signing_bytes",
    "compute_git_tree_sha256",
    "evaluate_security_gate",
    "evaluate_security_gate_bytes",
    "format_security_gate_findings",
    "parse_security_receipt",
    "verify_security_receipt_signature",
]
