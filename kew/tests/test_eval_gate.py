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
    CalibrationReceipt,
    evaluate_eval_gate_bytes,
    format_eval_gate_findings,
)
from kew.graph.driver.pre_review_gate import (
    EVAL_GATE_HALF,
    configured_halves,
    gate_configured,
    run_pre_review_gate,
)
from kew.subprocess_utils import TOOL_PATHS

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
RECEIPT_PATH = "evals/calibration_receipt.json"
BRANCH = "agent/issue-77"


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
