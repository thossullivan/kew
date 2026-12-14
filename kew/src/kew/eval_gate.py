"""Offline calibration receipt gate (``verify.eval_gate``) for pre-review checks.

Reads committed ``CalibrationReceipt`` JSON bytes and evaluates them against
``[verify.eval_gate]`` thresholds without network access, host execution, or
any runtime dependency on ``outcome-router``.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kew.config import EvalGateConfig
from kew.review_contract import PRE_REVIEW_GATE_LOCATION, GateFinding

EVAL_GATE_NAME = "verify.eval_gate"
MAX_RECEIPT_BYTES = 1024 * 1024
_FUTURE_SKEW = timedelta(seconds=-60)
_MAX_DETAIL_CHARS = 300

UnitFloat = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("created_at_utc must be timezone-aware (UTC)")
    return value.astimezone(UTC)


class CalibrationReceipt(BaseModel):
    """Measured offline calibration receipt matching ``outcome-router`` JSON."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    model_id: str = Field(min_length=1)
    dataset_sha256: str = Field(min_length=1)
    n_samples: int = Field(ge=1)
    accuracy: UnitFloat
    brier_score: UnitFloat
    ece: UnitFloat
    false_interruption_rate: UnitFloat
    blocker_recall: UnitFloat
    injection_escape_rate: UnitFloat
    created_at_utc: datetime

    @field_validator("created_at_utc")
    @classmethod
    def _validate_created_at_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value)


class EvalGateVerdict(BaseModel):
    """Deterministic ``verify.eval_gate`` verdict compatible with ``EvalGateResult``."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    gate_name: str = EVAL_GATE_NAME
    passed: bool
    exit_code: int = Field(ge=0, le=1)
    reasons: tuple[str, ...] = ()
    model_id: str | None = None
    dataset_sha256: str | None = None
    brier_score: UnitFloat | None = None
    max_brier: UnitFloat
    injection_escape_rate: UnitFloat | None = None
    max_injection_escape_rate: UnitFloat
    age_days: float | None = None
    checked_at_utc: datetime
    detail: str = ""


def parse_calibration_receipt(raw: bytes | str) -> CalibrationReceipt:
    """Decode and strictly validate committed ``CalibrationReceipt`` JSON bytes."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return CalibrationReceipt.model_validate_json(text)


def _normalize_now(now_utc: datetime | None) -> datetime:
    if now_utc is None:
        return datetime.now(UTC)
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware (UTC)")
    return now_utc.astimezone(UTC)


def _optional_metric_reasons(
    receipt: CalibrationReceipt, policy: EvalGateConfig
) -> list[str]:
    reasons: list[str] = []
    if (
        policy.max_false_interruption_rate is not None
        and receipt.false_interruption_rate > policy.max_false_interruption_rate
    ):
        reasons.append("false_interruption_exceeded")
    if (
        policy.min_blocker_recall is not None
        and receipt.blocker_recall < policy.min_blocker_recall
    ):
        reasons.append("blocker_recall_below_min")
    return reasons


def _policy_reasons(
    receipt: CalibrationReceipt, policy: EvalGateConfig, age: timedelta
) -> tuple[str, ...]:
    reasons: list[str] = []
    if policy.expected_model is not None and receipt.model_id != policy.expected_model:
        reasons.append("model_id_mismatch")
    if age < _FUTURE_SKEW:
        reasons.append("future_dated_receipt")
    if age > timedelta(days=policy.max_calibration_age_days):
        reasons.append("stale_receipt")
    if receipt.n_samples < policy.min_samples:
        reasons.append("insufficient_samples")
    if receipt.brier_score > policy.max_brier:
        reasons.append("brier_exceeded")
    if receipt.injection_escape_rate > policy.max_injection_escape_rate:
        reasons.append("injection_escape_exceeded")
    reasons.extend(_optional_metric_reasons(receipt, policy))
    return tuple(reasons)


def evaluate_eval_gate(
    receipt: CalibrationReceipt | None,
    policy: EvalGateConfig,
    *,
    now_utc: datetime | None = None,
) -> EvalGateVerdict:
    """Fail-closed evaluation of a parsed receipt against ``EvalGateConfig``."""
    checked_at = _normalize_now(now_utc)
    if receipt is None:
        return EvalGateVerdict(
            passed=False,
            exit_code=1,
            reasons=("missing_receipt",),
            max_brier=policy.max_brier,
            max_injection_escape_rate=policy.max_injection_escape_rate,
            checked_at_utc=checked_at,
        )
    age = checked_at - receipt.created_at_utc
    age_days = age.total_seconds() / 86400.0
    reasons = _policy_reasons(receipt, policy, age)
    passed = not reasons
    return EvalGateVerdict(
        passed=passed,
        exit_code=0 if passed else 1,
        reasons=reasons,
        model_id=receipt.model_id,
        dataset_sha256=receipt.dataset_sha256,
        brier_score=receipt.brier_score,
        max_brier=policy.max_brier,
        injection_escape_rate=receipt.injection_escape_rate,
        max_injection_escape_rate=policy.max_injection_escape_rate,
        age_days=age_days,
        checked_at_utc=checked_at,
    )


def evaluate_eval_gate_bytes(
    raw: bytes | str | None,
    policy: EvalGateConfig,
    *,
    now_utc: datetime | None = None,
) -> EvalGateVerdict:
    """Parse committed receipt bytes and evaluate them, failing closed on errors."""
    checked_at = _normalize_now(now_utc)
    if raw is None:
        return evaluate_eval_gate(None, policy, now_utc=checked_at)
    try:
        receipt = parse_calibration_receipt(raw)
    except (UnicodeDecodeError, ValidationError, ValueError) as exc:
        first_line = str(exc).splitlines()[0][:_MAX_DETAIL_CHARS]
        return EvalGateVerdict(
            passed=False,
            exit_code=1,
            reasons=("malformed_receipt",),
            max_brier=policy.max_brier,
            max_injection_escape_rate=policy.max_injection_escape_rate,
            checked_at_utc=checked_at,
            detail=first_line,
        )
    return evaluate_eval_gate(receipt, policy, now_utc=checked_at)


def _verdict_output(verdict: EvalGateVerdict, receipt_path: str) -> str:
    lines = [
        f"gate: {verdict.gate_name}",
        f"receipt_path: {receipt_path}",
        f"reasons: {', '.join(verdict.reasons)}",
    ]
    if verdict.model_id is not None:
        lines.append(f"model_id: {verdict.model_id}")
    if verdict.brier_score is not None:
        lines.append(
            f"brier_score: {verdict.brier_score:.4f} (max {verdict.max_brier:.4f})"
        )
    if verdict.injection_escape_rate is not None:
        lines.append(
            f"injection_escape_rate: {verdict.injection_escape_rate:.4f} "
            f"(max {verdict.max_injection_escape_rate:.4f})"
        )
    if verdict.age_days is not None:
        lines.append(f"age_days: {verdict.age_days:.2f}")
    if verdict.detail:
        lines.append(f"detail: {verdict.detail}")
    return "\n".join(lines)


def format_eval_gate_findings(
    verdict: EvalGateVerdict,
    *,
    receipt_path: str,
    head_files: Collection[str],
    head_sha: str,
    base_sha: str,
) -> tuple[GateFinding, ...]:
    """Build ``GateFinding`` entries for a failed ``EvalGateVerdict``."""
    if verdict.passed:
        return ()
    reason_list = ", ".join(verdict.reasons)
    location = (
        f"{receipt_path}:1"
        if receipt_path in head_files
        else f"{PRE_REVIEW_GATE_LOCATION}:{EVAL_GATE_NAME}"
    )
    output = _verdict_output(verdict, receipt_path)
    summary = (
        f"{EVAL_GATE_NAME} failed on head {head_sha[:12]} "
        f"(base {base_sha[:12]}) for {receipt_path}: {reason_list}"
    )
    return (
        GateFinding(
            location=location,
            summary=summary,
            command=EVAL_GATE_NAME,
            output=output,
            check=EVAL_GATE_NAME,
        ),
    )


__all__ = [
    "EVAL_GATE_NAME",
    "MAX_RECEIPT_BYTES",
    "CalibrationReceipt",
    "EvalGateVerdict",
    "evaluate_eval_gate",
    "evaluate_eval_gate_bytes",
    "format_eval_gate_findings",
    "parse_calibration_receipt",
]
