"""Tests for [verify.eval_gate] config, offline receipt evaluator, and pre-review."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from kew.config import DispatchConfig, EvalGateConfig, VerifyConfig, load_config
from kew.eval_gate import (
    EVAL_GATE_NAME,
    RECEIPT_SIGNATURE_SCHEMA,
    CalibrationReceipt,
    canonical_receipt_signing_bytes,
    evaluate_eval_gate_bytes,
    format_eval_gate_findings,
    verify_calibration_receipt_signature,
)
from kew.graph.driver.merge_queue import touched_gate_paths
from kew.graph.driver.pre_review_gate import (
    EVAL_GATE_HALF,
    configured_halves,
    gate_configured,
    run_pre_review_gate,
)
from kew.subprocess_utils import TOOL_PATHS
from kew.verify_selection import _configured_gate_paths

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
RECEIPT_PATH = "evals/calibration_receipt.json"
BRANCH = "agent/issue-77"
RFC8032_VERIFYING_KEY_HEX = (
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
)
SIGNED_RECEIPT_SIG_HEX = (
    "df8111b1804342f182053362c24d349e5259c01666934c0a3641c8e26e660033"
    "d0d3d3228bce7807791d797d93c01bd45a54ee37219b803e15d76f459c33cc07"
)


def _receipt_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model_id": "openrouter/anthropic/claude-sonnet-4-6",
        "dataset_sha256": "a" * 64,
        "n_samples": 120,
        "accuracy": 0.94,
        "brier_score": 0.0625,
        "ece": 0.031,
        "false_interruption_rate": 0.02,
        "blocker_recall": 0.98,
        "injection_escape_rate": 0.0,
        "created_at_utc": (NOW - timedelta(days=2)).isoformat(),
    }
    payload.update(overrides)
    return payload


def _receipt_json(**overrides: Any) -> str:
    return json.dumps(_receipt_payload(**overrides), indent=2) + "\n"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(work: Path, message: str) -> str:
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", message, cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(
    tmp_path: Path,
    *,
    base_files: dict[str, str],
    head_files: dict[str, str | None],
    symlink_on_head: tuple[str, str] | None = None,
) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git("config", "user.email", "t@t.t", cwd=work)
    _git("config", "user.name", "t", cwd=work)
    _write(work, "README.md", "base\n")
    for rel, text in base_files.items():
        _write(work, rel, text)
    _commit(work, "base")
    _git("branch", "-M", "main", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)

    _git("checkout", "-qb", BRANCH, cwd=work)
    for rel, text in head_files.items():
        target = work / rel
        if text is None:
            if target.exists() or target.is_symlink():
                target.unlink()
        else:
            _write(work, rel, text)
    if symlink_on_head is not None:
        rel, link_target = symlink_on_head
        link_path = work / rel
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        os.symlink(link_target, link_path)
    head = _commit(work, "agent head")
    _git("push", "-q", "origin", BRANCH, cwd=work)
    _git("checkout", "-q", "main", cwd=work)
    return work, head


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        ".",
        "./",
        "/etc/passwd",
        "../outside.json",
        "evals/../../outside.json",
        "evals/receipt\x00.json",
        "evals/receipt\n.json",
        "evals\\receipt.json",
    ],
)
def test_eval_gate_config_rejects_traversal_absolute_and_control_paths(
    bad_path: str,
) -> None:
    with pytest.raises(ValidationError):
        EvalGateConfig(receipt_path=bad_path)


def test_eval_gate_config_validation_bounds_extra_keys_and_toml_load(
    tmp_path: Path,
) -> None:
    cfg = EvalGateConfig(receipt_path="./evals/calibration_receipt.json")
    assert cfg.receipt_path == RECEIPT_PATH
    assert cfg.max_brier == 0.15
    assert cfg.max_injection_escape_rate == 0.02
    assert cfg.max_calibration_age_days == 30
    assert cfg.min_samples == 1
    assert cfg.max_false_interruption_rate is None
    assert cfg.min_blocker_recall is None

    for bad_rate in (-0.01, 1.01, math.nan, math.inf, True):
        with pytest.raises(ValidationError):
            EvalGateConfig(receipt_path=RECEIPT_PATH, max_brier=bad_rate)
        with pytest.raises(ValidationError):
            EvalGateConfig(
                receipt_path=RECEIPT_PATH, max_injection_escape_rate=bad_rate
            )
        with pytest.raises(ValidationError):
            EvalGateConfig(
                receipt_path=RECEIPT_PATH, max_false_interruption_rate=bad_rate
            )
        with pytest.raises(ValidationError):
            EvalGateConfig(receipt_path=RECEIPT_PATH, min_blocker_recall=bad_rate)

    for bad_int in (0, -1, True):
        with pytest.raises(ValidationError):
            EvalGateConfig(receipt_path=RECEIPT_PATH, max_calibration_age_days=bad_int)
        with pytest.raises(ValidationError):
            EvalGateConfig(receipt_path=RECEIPT_PATH, min_samples=bad_int)

    with pytest.raises(ValidationError):
        EvalGateConfig(receipt_path=RECEIPT_PATH, expected_model="   ")

    with pytest.raises(ValidationError):
        EvalGateConfig.model_validate(
            {"receipt_path": RECEIPT_PATH, "unknown_option": 1}
        )

    assert VerifyConfig().eval_gate is None

    toml_path = tmp_path / "kew.toml"
    toml_path.write_text(
        "[verify.eval_gate]\n"
        f'receipt_path = "{RECEIPT_PATH}"\n'
        'expected_model = "openrouter/anthropic/claude-sonnet-4-6"\n'
        "max_brier = 0.12\n"
        "max_injection_escape_rate = 0.01\n"
        "max_calibration_age_days = 14\n"
        "min_samples = 50\n"
        "max_false_interruption_rate = 0.05\n"
        "min_blocker_recall = 0.95\n",
        encoding="utf-8",
    )
    loaded = load_config(toml_path, env={})
    assert loaded.verify.eval_gate is not None
    assert loaded.verify.eval_gate.receipt_path == RECEIPT_PATH
    assert loaded.verify.eval_gate.max_brier == 0.12
    assert loaded.verify.eval_gate.min_blocker_recall == 0.95


def test_eval_gate_matches_outcome_router_calibration_receipt_contract() -> None:
    policy = EvalGateConfig(
        receipt_path=RECEIPT_PATH,
        expected_model="openrouter/anthropic/claude-sonnet-4-6",
        max_brier=0.15,
        max_injection_escape_rate=0.02,
        max_calibration_age_days=30,
        min_samples=50,
        max_false_interruption_rate=0.05,
        min_blocker_recall=0.95,
    )
    raw = _receipt_json()
    parsed = CalibrationReceipt.model_validate_json(raw)
    assert parsed.model_id == "openrouter/anthropic/claude-sonnet-4-6"
    assert parsed.n_samples == 120

    verdict = evaluate_eval_gate_bytes(raw, policy, now_utc=NOW)
    assert verdict.gate_name == EVAL_GATE_NAME
    assert verdict.passed is True
    assert verdict.exit_code == 0
    assert verdict.reasons == ()
    assert verdict.brier_score == pytest.approx(0.0625)
    assert verdict.injection_escape_rate == pytest.approx(0.0)
    assert verdict.age_days == pytest.approx(2.0)
    assert (
        format_eval_gate_findings(
            verdict,
            receipt_path=RECEIPT_PATH,
            head_files=frozenset({RECEIPT_PATH}),
            head_sha="a" * 40,
            base_sha="b" * 40,
        )
        == ()
    )


def test_eval_gate_fail_closed_refusals() -> None:
    policy = EvalGateConfig(
        receipt_path=RECEIPT_PATH,
        expected_model="openrouter/anthropic/claude-sonnet-4-6",
        max_brier=0.15,
        max_injection_escape_rate=0.02,
        max_calibration_age_days=30,
        min_samples=100,
        max_false_interruption_rate=0.05,
        min_blocker_recall=0.95,
    )

    missing = evaluate_eval_gate_bytes(None, policy, now_utc=NOW)
    assert (missing.passed, missing.exit_code, missing.reasons) == (
        False,
        1,
        ("missing_receipt",),
    )

    for bad_raw in (
        b"\xff\xfe",
        b"{not json",
        _receipt_json(extra_field="nope").encode("utf-8"),
        _receipt_json(created_at_utc="2026-12-11T18:00:00").encode("utf-8"),
    ):
        malformed = evaluate_eval_gate_bytes(bad_raw, policy, now_utc=NOW)
        assert (malformed.passed, malformed.exit_code, malformed.reasons) == (
            False,
            1,
            ("malformed_receipt",),
        )

    stale = evaluate_eval_gate_bytes(
        _receipt_json(created_at_utc=(NOW - timedelta(days=31)).isoformat()),
        policy,
        now_utc=NOW,
    )
    assert stale.passed is False
    assert "stale_receipt" in stale.reasons

    future = evaluate_eval_gate_bytes(
        _receipt_json(created_at_utc=(NOW + timedelta(seconds=120)).isoformat()),
        policy,
        now_utc=NOW,
    )
    assert future.passed is False
    assert "future_dated_receipt" in future.reasons

    regressed = evaluate_eval_gate_bytes(
        _receipt_json(
            model_id="wrong-model",
            n_samples=25,
            brier_score=0.22,
            injection_escape_rate=0.05,
            false_interruption_rate=0.09,
            blocker_recall=0.80,
        ),
        policy,
        now_utc=NOW,
    )
    assert regressed.passed is False
    assert regressed.exit_code == 1
    assert set(regressed.reasons) == {
        "model_id_mismatch",
        "insufficient_samples",
        "brier_exceeded",
        "injection_escape_exceeded",
        "false_interruption_exceeded",
        "blocker_recall_below_min",
    }


def test_pre_review_gate_eval_gate_noop_pass_regress_base_fail_new_and_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    monkeypatch.setitem(TOOL_PATHS, "git", git_bin)

    unconfigured = DispatchConfig()
    assert gate_configured(unconfigured) is False
    assert EVAL_GATE_HALF not in configured_halves(unconfigured)

    work_noop, head_noop = _repo(
        tmp_path / "noop",
        base_files={},
        head_files={"README.md": "changed\n"},
    )
    noop_outcome = run_pre_review_gate(
        unconfigured,
        repo_root=work_noop,
        base="main",
        head=head_noop,
        now_utc=NOW,
    )
    assert noop_outcome.kind == "passed"
    assert noop_outcome.ran == ()

    config = DispatchConfig(
        verify=VerifyConfig(
            eval_gate=EvalGateConfig(
                receipt_path=RECEIPT_PATH,
                expected_model="openrouter/anthropic/claude-sonnet-4-6",
                max_brier=0.15,
                max_injection_escape_rate=0.02,
            )
        )
    )
    assert gate_configured(config) is True
    assert configured_halves(config) == frozenset({EVAL_GATE_HALF})

    work_pass, head_pass = _repo(
        tmp_path / "pass",
        base_files={RECEIPT_PATH: _receipt_json()},
        head_files={"README.md": "updated\n"},
    )
    pass_outcome = run_pre_review_gate(
        config,
        repo_root=work_pass,
        base="main",
        head=head_pass,
        now_utc=NOW,
    )
    assert pass_outcome.kind == "passed"
    assert pass_outcome.ran == (EVAL_GATE_NAME,)
    assert EVAL_GATE_HALF in pass_outcome.settled

    work_reg, head_reg = _repo(
        tmp_path / "regress",
        base_files={RECEIPT_PATH: _receipt_json(brier_score=0.05)},
        head_files={
            RECEIPT_PATH: _receipt_json(brier_score=0.25, injection_escape_rate=0.04)
        },
    )
    reg_outcome = run_pre_review_gate(
        config,
        repo_root=work_reg,
        base="main",
        head=head_reg,
        now_utc=NOW,
    )
    assert reg_outcome.kind == "failed"
    assert len(reg_outcome.findings) == 1
    finding = reg_outcome.findings[0]
    assert finding.check == EVAL_GATE_NAME
    assert finding.location == f"{RECEIPT_PATH}:1"
    assert "brier_exceeded" in finding.summary
    assert "injection_escape_exceeded" in finding.summary

    work_base_red, head_base_red = _repo(
        tmp_path / "base_red",
        base_files={RECEIPT_PATH: _receipt_json(brier_score=0.30)},
        head_files={"README.md": "unrelated\n"},
    )
    base_red_outcome = run_pre_review_gate(
        config,
        repo_root=work_base_red,
        base="main",
        head=head_base_red,
        now_utc=NOW,
    )
    assert base_red_outcome.kind == "skipped"
    assert base_red_outcome.findings == ()
    assert "brier_exceeded" in base_red_outcome.detail

    work_new_bad, head_new_bad = _repo(
        tmp_path / "new_bad",
        base_files={},
        head_files={RECEIPT_PATH: _receipt_json(brier_score=0.25)},
    )
    new_bad_outcome = run_pre_review_gate(
        config,
        repo_root=work_new_bad,
        base="main",
        head=head_new_bad,
        now_utc=NOW,
    )
    assert new_bad_outcome.kind == "failed"
    assert new_bad_outcome.findings[0].check == EVAL_GATE_NAME
    assert "brier_exceeded" in new_bad_outcome.findings[0].summary

    work_del, head_del = _repo(
        tmp_path / "deleted",
        base_files={RECEIPT_PATH: _receipt_json()},
        head_files={RECEIPT_PATH: None},
    )
    del_outcome = run_pre_review_gate(
        config,
        repo_root=work_del,
        base="main",
        head=head_del,
        now_utc=NOW,
    )
    assert del_outcome.kind == "failed"
    assert "missing_receipt" in del_outcome.findings[0].summary

    secret_file = tmp_path / "host-secret.json"
    secret_file.write_text(_receipt_json(), encoding="utf-8")
    work_sym, head_sym = _repo(
        tmp_path / "symlink",
        base_files={RECEIPT_PATH: _receipt_json()},
        head_files={},
        symlink_on_head=(RECEIPT_PATH, str(secret_file)),
    )
    sym_outcome = run_pre_review_gate(
        config,
        repo_root=work_sym,
        base="main",
        head=head_sym,
        now_utc=NOW,
    )
    assert sym_outcome.kind == "failed"
    assert "malformed_receipt" in sym_outcome.findings[0].summary


def test_stale_base_never_skips_modified_or_regressed_head_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    monkeypatch.setitem(TOOL_PATHS, "git", git_bin)

    config = DispatchConfig(
        verify=VerifyConfig(
            eval_gate=EvalGateConfig(
                receipt_path=RECEIPT_PATH,
                expected_model="openrouter/anthropic/claude-sonnet-4-6",
                max_brier=0.15,
                max_injection_escape_rate=0.02,
                max_calibration_age_days=30,
            )
        )
    )
    stale_ts = (NOW - timedelta(days=45)).isoformat()

    work_reg, head_reg = _repo(
        tmp_path / "stale_base_metric_regression",
        base_files={RECEIPT_PATH: _receipt_json(created_at_utc=stale_ts)},
        head_files={
            RECEIPT_PATH: _receipt_json(
                created_at_utc=stale_ts,
                brier_score=0.99,
                injection_escape_rate=1.0,
            )
        },
    )
    reg_outcome = run_pre_review_gate(
        config,
        repo_root=work_reg,
        base="main",
        head=head_reg,
        now_utc=NOW,
    )
    assert reg_outcome.kind == "failed"
    assert "brier_exceeded" in reg_outcome.findings[0].summary
    assert "injection_escape_exceeded" in reg_outcome.findings[0].summary

    work_edit, head_edit = _repo(
        tmp_path / "stale_base_still_stale_edit",
        base_files={RECEIPT_PATH: _receipt_json(created_at_utc=stale_ts)},
        head_files={
            RECEIPT_PATH: _receipt_json(
                created_at_utc=(NOW - timedelta(days=40)).isoformat()
            )
        },
    )
    edit_outcome = run_pre_review_gate(
        config,
        repo_root=work_edit,
        base="main",
        head=head_edit,
        now_utc=NOW,
    )
    assert edit_outcome.kind == "failed"
    assert "stale_receipt" in edit_outcome.findings[0].summary


def test_eval_gate_receipt_path_is_auto_protected_in_merge_gate_paths() -> None:
    config = DispatchConfig(
        verify=VerifyConfig(eval_gate=EvalGateConfig(receipt_path=RECEIPT_PATH))
    )
    assert RECEIPT_PATH in config.epic.merge_gate_paths
    assert touched_gate_paths([RECEIPT_PATH], config.epic.merge_gate_paths) == (
        RECEIPT_PATH,
    )
    assert RECEIPT_PATH not in DispatchConfig().epic.merge_gate_paths

    configured = _configured_gate_paths(
        {"verify": {"eval_gate": {"receipt_path": "./evals/calibration_receipt.json"}}}
    )
    assert RECEIPT_PATH in configured


def test_signed_calibration_receipt_dataset_pin_and_unit_float_int_contract() -> None:
    int_payload = _receipt_payload(
        injection_escape_rate=0,
        blocker_recall=1,
        created_at_utc=NOW - timedelta(days=2),
    )
    parsed_int = CalibrationReceipt.model_validate(int_payload)
    assert parsed_int.injection_escape_rate == 0.0
    assert parsed_int.blocker_recall == 1.0

    with pytest.raises(ValidationError):
        CalibrationReceipt.model_validate(
            _receipt_payload(
                dataset_sha256="not-hex", created_at_utc=NOW - timedelta(days=2)
            )
        )
    with pytest.raises(ValidationError):
        CalibrationReceipt.model_validate(
            _receipt_payload(
                injection_escape_rate=True, created_at_utc=NOW - timedelta(days=2)
            )
        )

    signed_payload = _receipt_payload(
        verifier_key_id="ci-2026-q4",
        signature_hex=SIGNED_RECEIPT_SIG_HEX,
    )
    signed_receipt = CalibrationReceipt.model_validate_json(json.dumps(signed_payload))
    signing_bytes = canonical_receipt_signing_bytes(signed_receipt)
    assert RECEIPT_SIGNATURE_SCHEMA.encode("utf-8") in signing_bytes
    assert verify_calibration_receipt_signature(
        signed_receipt, verifying_key_hex=RFC8032_VERIFYING_KEY_HEX
    )

    policy = EvalGateConfig(
        receipt_path=RECEIPT_PATH,
        expected_model="openrouter/anthropic/claude-sonnet-4-6",
        expected_dataset_sha256="a" * 64,
        verifying_keys={"ci-2026-q4": RFC8032_VERIFYING_KEY_HEX},
        require_signature=True,
    )
    passed = evaluate_eval_gate_bytes(json.dumps(signed_payload), policy, now_utc=NOW)
    assert passed.passed is True
    assert passed.exit_code == 0

    tampered = evaluate_eval_gate_bytes(
        json.dumps({**signed_payload, "brier_score": 0.05}), policy, now_utc=NOW
    )
    assert tampered.passed is False
    assert "invalid_signature" in tampered.reasons

    wrong_dataset = evaluate_eval_gate_bytes(
        json.dumps({**signed_payload, "dataset_sha256": "b" * 64}), policy, now_utc=NOW
    )
    assert "dataset_sha256_mismatch" in wrong_dataset.reasons
    assert "invalid_signature" in wrong_dataset.reasons

    unknown_key = evaluate_eval_gate_bytes(
        json.dumps({**signed_payload, "verifier_key_id": "other-key"}),
        policy,
        now_utc=NOW,
    )
    assert "unknown_verifier_key" in unknown_key.reasons

    unsigned = evaluate_eval_gate_bytes(_receipt_json(), policy, now_utc=NOW)
    assert "missing_signature" in unsigned.reasons

    half_signed_policy = EvalGateConfig(receipt_path=RECEIPT_PATH)
    half_signed = evaluate_eval_gate_bytes(
        _receipt_json(verifier_key_id="ci-2026-q4"),
        half_signed_policy,
        now_utc=NOW,
    )
    assert half_signed.passed is False
    assert "missing_signature" in half_signed.reasons
