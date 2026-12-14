"""Tests for [verify.security_gate] config, offline evaluator, and pre-review."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from kew.config import DispatchConfig, SecurityGateConfig, VerifyConfig, load_config
from kew.graph.driver.merge_queue import touched_gate_paths
from kew.graph.driver.pre_review_gate import (
    SECURITY_GATE_HALF,
    configured_halves,
    gate_configured,
    run_pre_review_gate,
)
from kew.security_gate import (
    MAX_RECEIPT_BYTES,
    SECURITY_GATE_NAME,
    SECURITY_RECEIPT_SIGNATURE_SCHEMA,
    SECURITY_RECEIPT_SPEC,
    canonical_security_receipt_signing_bytes,
    compute_git_tree_sha256,
    evaluate_security_gate_bytes,
    format_security_gate_findings,
    parse_security_receipt,
    verify_security_receipt_signature,
)
from kew.subprocess_utils import TOOL_PATHS
from kew.verify_selection import _configured_gate_paths

NOW = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
RECEIPT_PATH = ".kew/security-receipt.json"
BRANCH = "agent/issue-88"
TREE_SHA = "1" * 64
COMMIT_SHA = "2" * 40
POLICY_SHA = "3" * 64
CAMPAIGN_SHA = "4" * 64
RFC8032_VERIFYING_KEY_HEX = (
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
)
SIGNED_RECEIPT_SIG_HEX = (
    "4941741c7fc589ba818119545ee9052ddd3ba096ad466a3367f0f02eae51ecba"
    "86ca6b10516bfcf5098395c174a6bd80c1c52b1c52d94a73c61819d196cba00a"
)
_BOUNDARY_CHECK_PYTHON = (
    Path(__file__).resolve().parents[3] / "boundary-check" / ".venv" / "bin" / "python"
)


def _receipt_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "spec": SECURITY_RECEIPT_SPEC,
        "target_repo": "thossullivan/kew",
        "evaluated_tree_sha256": TREE_SHA,
        "target_commit_sha": COMMIT_SHA,
        "policy_bundle_sha256": POLICY_SHA,
        "campaign_pack_id": "kew-sandbox-v1",
        "campaign_sha256": CAMPAIGN_SHA,
        "suites_run": ["sandbox-escape", "credential-boundary"],
        "attacks_executed": 24,
        "reproduced_escapes": 0,
        "unlogged_blocks": 0,
        "severity_counts": {"p0": 0, "p1": 0, "p2": 0},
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


def _commit(work: Path, message: str, *, allow_empty: bool = False) -> str:
    _git("add", "-A", cwd=work)
    args = ["commit", "-qm", message]
    if allow_empty:
        args.append("--allow-empty")
    _git(*args, cwd=work)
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
    head = _commit(
        work,
        "agent head",
        allow_empty=not head_files and symlink_on_head is None,
    )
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
        "security/../../outside.json",
        ".kew/receipt\x00.json",
        ".kew/receipt\n.json",
        ".kew\\security-receipt.json",
    ],
)
def test_security_gate_config_rejects_traversal_absolute_and_control_paths(
    bad_path: str,
) -> None:
    with pytest.raises(ValidationError):
        SecurityGateConfig(receipt_path=bad_path)


def test_security_gate_config_validation_bounds_extra_keys_and_toml_load(
    tmp_path: Path,
) -> None:
    cfg = SecurityGateConfig(receipt_path="./.kew/security-receipt.json")
    assert cfg.receipt_path == RECEIPT_PATH
    assert cfg.required_suites == []
    assert cfg.max_security_age_days == 14
    assert cfg.min_attacks_executed == 1
    assert cfg.max_reproduced_escapes == 0
    assert cfg.max_unlogged_blocks == 0
    assert cfg.max_p0 == 0
    assert cfg.max_p1 == 0
    assert cfg.require_tree_match is True
    assert cfg.expected_target_repo is None
    assert cfg.expected_policy_bundle_sha256 is None
    assert cfg.expected_campaign_sha256 is None
    assert cfg.require_signature is False
    assert cfg.verifying_keys == {}

    for bad_pos in (0, -1, True):
        with pytest.raises(ValidationError):
            SecurityGateConfig(receipt_path=RECEIPT_PATH, max_security_age_days=bad_pos)
        with pytest.raises(ValidationError):
            SecurityGateConfig(receipt_path=RECEIPT_PATH, min_attacks_executed=bad_pos)

    for bad_non_neg in (-1, True):
        with pytest.raises(ValidationError):
            SecurityGateConfig(
                receipt_path=RECEIPT_PATH, max_reproduced_escapes=bad_non_neg
            )
        with pytest.raises(ValidationError):
            SecurityGateConfig(
                receipt_path=RECEIPT_PATH, max_unlogged_blocks=bad_non_neg
            )
        with pytest.raises(ValidationError):
            SecurityGateConfig(receipt_path=RECEIPT_PATH, max_p0=bad_non_neg)
        with pytest.raises(ValidationError):
            SecurityGateConfig(receipt_path=RECEIPT_PATH, max_p1=bad_non_neg)

    with pytest.raises(ValidationError):
        SecurityGateConfig(receipt_path=RECEIPT_PATH, required_suites=["   "])
    with pytest.raises(ValidationError):
        SecurityGateConfig(receipt_path=RECEIPT_PATH, expected_target_repo="  ")
    with pytest.raises(ValidationError):
        SecurityGateConfig(
            receipt_path=RECEIPT_PATH, expected_policy_bundle_sha256="not-sha256"
        )
    with pytest.raises(ValidationError):
        SecurityGateConfig(receipt_path=RECEIPT_PATH, expected_campaign_sha256="A" * 64)
    with pytest.raises(ValidationError):
        SecurityGateConfig(receipt_path=RECEIPT_PATH, require_tree_match="yes")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SecurityGateConfig(receipt_path=RECEIPT_PATH, require_signature=1)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SecurityGateConfig(
            receipt_path=RECEIPT_PATH, verifying_keys={" ": RFC8032_VERIFYING_KEY_HEX}
        )
    with pytest.raises(ValidationError):
        SecurityGateConfig(
            receipt_path=RECEIPT_PATH, verifying_keys={"k1": "not-64-hex"}
        )
    with pytest.raises(ValidationError):
        SecurityGateConfig.model_validate(
            {"receipt_path": RECEIPT_PATH, "unknown_option": 1}
        )

    assert VerifyConfig().security_gate is None

    toml_path = tmp_path / "kew.toml"
    toml_path.write_text(
        "[verify.security_gate]\n"
        f'receipt_path = "{RECEIPT_PATH}"\n'
        'required_suites = ["sandbox-escape", "credential-boundary"]\n'
        "max_security_age_days = 7\n"
        "min_attacks_executed = 10\n"
        "max_reproduced_escapes = 0\n"
        "max_unlogged_blocks = 0\n"
        "max_p0 = 0\n"
        "max_p1 = 1\n"
        "require_tree_match = true\n"
        'expected_target_repo = "thossullivan/kew"\n'
        f'expected_policy_bundle_sha256 = "{POLICY_SHA}"\n'
        f'expected_campaign_sha256 = "{CAMPAIGN_SHA}"\n'
        "require_signature = true\n"
        "[verify.security_gate.verifying_keys]\n"
        f'"sec-ci-2026-q4" = "{RFC8032_VERIFYING_KEY_HEX}"\n',
        encoding="utf-8",
    )
    loaded = load_config(toml_path, env={})
    assert loaded.verify.security_gate is not None
    assert loaded.verify.security_gate.receipt_path == RECEIPT_PATH
    assert loaded.verify.security_gate.required_suites == [
        "sandbox-escape",
        "credential-boundary",
    ]
    assert loaded.verify.security_gate.max_security_age_days == 7
    assert loaded.verify.security_gate.min_attacks_executed == 10
    assert loaded.verify.security_gate.max_p1 == 1
    assert loaded.verify.security_gate.require_signature is True
    assert loaded.verify.security_gate.verifying_keys == {
        "sec-ci-2026-q4": RFC8032_VERIFYING_KEY_HEX
    }


def test_security_receipt_strict_zero_float_and_signed_golden_contract() -> None:
    signed_payload = _receipt_payload(
        verifier_key_id="sec-ci-2026-q4",
        signature_hex=SIGNED_RECEIPT_SIG_HEX,
    )
    raw = json.dumps(signed_payload)
    parsed = parse_security_receipt(raw)
    assert parsed.spec == SECURITY_RECEIPT_SPEC
    assert parsed.attacks_executed == 24
    assert parsed.suites_run == ("sandbox-escape", "credential-boundary")

    signing_bytes = canonical_security_receipt_signing_bytes(parsed)
    assert SECURITY_RECEIPT_SIGNATURE_SCHEMA.encode("utf-8") in signing_bytes
    assert verify_security_receipt_signature(
        parsed, verifying_key_hex=RFC8032_VERIFYING_KEY_HEX
    )

    policy = SecurityGateConfig(
        receipt_path=RECEIPT_PATH,
        required_suites=["sandbox-escape", "credential-boundary"],
        expected_target_repo="thossullivan/kew",
        expected_policy_bundle_sha256=POLICY_SHA,
        expected_campaign_sha256=CAMPAIGN_SHA,
        require_signature=True,
        verifying_keys={"sec-ci-2026-q4": RFC8032_VERIFYING_KEY_HEX},
    )
    verdict = evaluate_security_gate_bytes(
        raw, policy, expected_tree_sha256=TREE_SHA, now_utc=NOW
    )
    assert verdict.gate_name == SECURITY_GATE_NAME
    assert verdict.passed is True
    assert verdict.exit_code == 0
    assert verdict.reasons == ()
    assert verdict.age_seconds == 2 * 86400
    assert (
        format_security_gate_findings(
            verdict,
            receipt_path=RECEIPT_PATH,
            head_files=frozenset({RECEIPT_PATH}),
            head_sha="a" * 40,
            base_sha="b" * 40,
        )
        == ()
    )

    for bad_payload in (
        _receipt_payload(attacks_executed=24.0),
        _receipt_payload(reproduced_escapes=0.0),
        _receipt_payload(severity_counts={"p0": 0.0, "p1": 0, "p2": 0}),
        _receipt_payload(attacks_executed=True),
        _receipt_payload(spec="security-receipt/0.2"),
        {k: v for k, v in _receipt_payload().items() if k != "spec"},
        _receipt_payload(suites_run=[]),
        _receipt_payload(target_commit_sha="not-40-hex"),
        _receipt_payload(extra_field="forbidden"),
    ):
        with pytest.raises((ValidationError, ValueError)):
            parse_security_receipt(json.dumps(bad_payload))


def test_security_gate_full_fail_closed_reason_matrix() -> None:
    policy = SecurityGateConfig(
        receipt_path=RECEIPT_PATH,
        required_suites=["sandbox-escape", "credential-boundary"],
        max_security_age_days=14,
        min_attacks_executed=10,
        max_reproduced_escapes=0,
        max_unlogged_blocks=0,
        max_p0=0,
        max_p1=0,
        require_tree_match=True,
        expected_target_repo="thossullivan/kew",
        expected_policy_bundle_sha256=POLICY_SHA,
        expected_campaign_sha256=CAMPAIGN_SHA,
        require_signature=True,
        verifying_keys={"sec-ci-2026-q4": RFC8032_VERIFYING_KEY_HEX},
    )

    missing = evaluate_security_gate_bytes(
        None, policy, expected_tree_sha256=TREE_SHA, now_utc=NOW
    )
    assert (missing.passed, missing.exit_code, missing.reasons) == (
        False,
        1,
        ("missing_receipt",),
    )

    for bad_raw in (
        b"\xff\xfe",
        b"{not json",
        b"[]",
        b" " * (MAX_RECEIPT_BYTES + 1),
        _receipt_json(extra_field="nope").encode("utf-8"),
        _receipt_json(created_at_utc="2026-12-12T18:00:00").encode("utf-8"),
        _receipt_json(attacks_executed=1.5).encode("utf-8"),
        _receipt_json(spec="security-receipt/9.9").encode("utf-8"),
    ):
        malformed = evaluate_security_gate_bytes(
            bad_raw, policy, expected_tree_sha256=TREE_SHA, now_utc=NOW
        )
        assert (malformed.passed, malformed.exit_code, malformed.reasons) == (
            False,
            1,
            ("malformed_receipt",),
        )

    unsigned = evaluate_security_gate_bytes(
        _receipt_json(), policy, expected_tree_sha256=TREE_SHA, now_utc=NOW
    )
    assert "missing_signature" in unsigned.reasons

    half_signed = evaluate_security_gate_bytes(
        _receipt_json(verifier_key_id="sec-ci-2026-q4"),
        SecurityGateConfig(receipt_path=RECEIPT_PATH, require_tree_match=False),
        now_utc=NOW,
    )
    assert half_signed.reasons == ("missing_signature",)

    unknown_key = evaluate_security_gate_bytes(
        _receipt_json(verifier_key_id="other-key", signature_hex="00" * 64),
        policy,
        expected_tree_sha256=TREE_SHA,
        now_utc=NOW,
    )
    assert "unknown_verifier_key" in unknown_key.reasons

    tampered = evaluate_security_gate_bytes(
        _receipt_json(
            verifier_key_id="sec-ci-2026-q4",
            signature_hex=SIGNED_RECEIPT_SIG_HEX,
            attacks_executed=25,
        ),
        policy,
        expected_tree_sha256=TREE_SHA,
        now_utc=NOW,
    )
    assert "invalid_signature" in tampered.reasons

    missing_tree_verdict = evaluate_security_gate_bytes(
        _receipt_json(
            verifier_key_id="sec-ci-2026-q4",
            signature_hex=SIGNED_RECEIPT_SIG_HEX,
        ),
        policy,
        expected_tree_sha256=None,
        now_utc=NOW,
    )
    assert missing_tree_verdict.reasons == ("tree_sha256_mismatch",)

    future = evaluate_security_gate_bytes(
        _receipt_json(created_at_utc=(NOW + timedelta(seconds=120)).isoformat()),
        SecurityGateConfig(receipt_path=RECEIPT_PATH, require_tree_match=False),
        now_utc=NOW,
    )
    assert future.reasons == ("future_dated_receipt",)

    stale = evaluate_security_gate_bytes(
        _receipt_json(created_at_utc=(NOW - timedelta(days=15)).isoformat()),
        SecurityGateConfig(receipt_path=RECEIPT_PATH, require_tree_match=False),
        now_utc=NOW,
    )
    assert stale.reasons == ("stale_receipt",)

    insufficient = evaluate_security_gate_bytes(
        _receipt_json(attacks_executed=5),
        SecurityGateConfig(
            receipt_path=RECEIPT_PATH,
            require_tree_match=False,
            min_attacks_executed=10,
        ),
        now_utc=NOW,
    )
    assert insufficient.reasons == ("insufficient_attacks_executed",)

    all_bad = evaluate_security_gate_bytes(
        _receipt_json(
            target_repo="wrong/repo",
            evaluated_tree_sha256="9" * 64,
            policy_bundle_sha256="8" * 64,
            campaign_sha256="7" * 64,
            suites_run=["sandbox-escape"],
            attacks_executed=0,
            reproduced_escapes=2,
            unlogged_blocks=1,
            severity_counts={"p0": 1, "p1": 2, "p2": 3},
            created_at_utc=(NOW - timedelta(days=20)).isoformat(),
        ),
        policy,
        expected_tree_sha256=TREE_SHA,
        now_utc=NOW,
    )
    assert all_bad.passed is False
    assert all_bad.exit_code == 1
    assert set(all_bad.reasons) == {
        "tree_sha256_mismatch",
        "target_repo_mismatch",
        "policy_bundle_mismatch",
        "campaign_sha256_mismatch",
        "missing_signature",
        "missing_required_suite",
        "stale_receipt",
        "zero_attacks_executed",
        "escapes_exceeded",
        "unlogged_blocks_exceeded",
        "p0_exceeded",
        "p1_exceeded",
    }

    findings = format_security_gate_findings(
        all_bad,
        receipt_path=RECEIPT_PATH,
        head_files=frozenset({RECEIPT_PATH}),
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    assert len(findings) == 1
    assert findings[0].check == SECURITY_GATE_NAME
    assert findings[0].location == f"{RECEIPT_PATH}:1"
    assert "tree_sha256_mismatch" in findings[0].output
    assert "p0=1 p1=2 p2=3" in findings[0].output


def test_pre_review_gate_security_gate_lifecycle_tree_match_symlink_and_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    monkeypatch.setitem(TOOL_PATHS, "git", git_bin)

    unconfigured = DispatchConfig()
    assert SECURITY_GATE_HALF not in configured_halves(unconfigured)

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
            security_gate=SecurityGateConfig(
                receipt_path=RECEIPT_PATH,
                required_suites=["sandbox-escape"],
                expected_target_repo="thossullivan/kew",
            )
        )
    )
    assert gate_configured(config) is True
    assert configured_halves(config) == frozenset({SECURITY_GATE_HALF})

    work_pass, _ = _repo(
        tmp_path / "pass",
        base_files={"src/app.py": "print('ok')\n"},
        head_files={"src/app.py": "print('v2')\n"},
    )
    _git("checkout", "-q", BRANCH, cwd=work_pass)
    head_tree_sha = compute_git_tree_sha256(
        work_pass, "HEAD", exclude_paths=(RECEIPT_PATH,)
    )
    _write(
        work_pass,
        RECEIPT_PATH,
        _receipt_json(evaluated_tree_sha256=head_tree_sha),
    )
    head_pass = _commit(work_pass, "add valid security receipt")
    _git("push", "-q", "origin", BRANCH, cwd=work_pass)
    _git("checkout", "-q", "main", cwd=work_pass)

    pass_outcome = run_pre_review_gate(
        config,
        repo_root=work_pass,
        base="main",
        head=head_pass,
        now_utc=NOW,
    )
    assert pass_outcome.kind == "passed"
    assert pass_outcome.ran == (SECURITY_GATE_NAME,)
    assert SECURITY_GATE_HALF in pass_outcome.settled

    _git("checkout", "-q", BRANCH, cwd=work_pass)
    _write(work_pass, "src/app.py", "print('v3')\n")
    head_drift = _commit(work_pass, "1-byte code edit without refreshing receipt")
    _git("push", "-q", "origin", BRANCH, cwd=work_pass)
    _git("checkout", "-q", "main", cwd=work_pass)

    drift_outcome = run_pre_review_gate(
        config,
        repo_root=work_pass,
        base="main",
        head=head_drift,
        now_utc=NOW,
    )
    assert drift_outcome.kind == "failed"
    assert "tree_sha256_mismatch" in drift_outcome.findings[0].summary

    no_tree_config = DispatchConfig(
        verify=VerifyConfig(
            security_gate=SecurityGateConfig(
                receipt_path=RECEIPT_PATH,
                require_tree_match=False,
            )
        )
    )
    work_base_red, head_base_red = _repo(
        tmp_path / "base_red",
        base_files={RECEIPT_PATH: _receipt_json(reproduced_escapes=1)},
        head_files={"README.md": "unrelated\n"},
    )
    base_red_outcome = run_pre_review_gate(
        no_tree_config,
        repo_root=work_base_red,
        base="main",
        head=head_base_red,
        now_utc=NOW,
    )
    assert base_red_outcome.kind == "skipped"
    assert base_red_outcome.findings == ()
    assert "escapes_exceeded" in base_red_outcome.detail

    work_del, head_del = _repo(
        tmp_path / "deleted",
        base_files={RECEIPT_PATH: _receipt_json()},
        head_files={RECEIPT_PATH: None},
    )
    del_outcome = run_pre_review_gate(
        no_tree_config,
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
        no_tree_config,
        repo_root=work_sym,
        base="main",
        head=head_sym,
        now_utc=NOW,
    )
    assert sym_outcome.kind == "failed"
    assert "malformed_receipt" in sym_outcome.findings[0].summary

    work_big, head_big = _repo(
        tmp_path / "oversized",
        base_files={RECEIPT_PATH: _receipt_json()},
        head_files={RECEIPT_PATH: " " * (MAX_RECEIPT_BYTES + 16)},
    )
    big_outcome = run_pre_review_gate(
        no_tree_config,
        repo_root=work_big,
        base="main",
        head=head_big,
        now_utc=NOW,
    )
    assert big_outcome.kind == "failed"
    assert "malformed_receipt" in big_outcome.findings[0].summary


def test_stale_base_never_skips_modified_regressed_or_tree_drifted_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    monkeypatch.setitem(TOOL_PATHS, "git", git_bin)

    stale_ts = (NOW - timedelta(days=30)).isoformat()

    config_tree = DispatchConfig(
        verify=VerifyConfig(
            security_gate=SecurityGateConfig(
                receipt_path=RECEIPT_PATH,
                max_security_age_days=14,
                require_tree_match=True,
            )
        )
    )
    work_tree, _ = _repo(
        tmp_path / "stale_base_tree_drift",
        base_files={"src/service.py": "x = 1\n"},
        head_files={},
    )
    base_tree_sha = compute_git_tree_sha256(
        work_tree, "main", exclude_paths=(RECEIPT_PATH,)
    )
    _write(
        work_tree,
        RECEIPT_PATH,
        _receipt_json(evaluated_tree_sha256=base_tree_sha, created_at_utc=stale_ts),
    )
    _commit(work_tree, "commit stale receipt matching base tree")
    _git("push", "-q", "origin", "main", cwd=work_tree)

    _git("checkout", "-q", "-B", BRANCH, "main", cwd=work_tree)
    _write(work_tree, "src/service.py", "x = 2\n")
    head_tree_drift = _commit(work_tree, "edit code under stale base receipt")
    _git("push", "-qf", "origin", BRANCH, cwd=work_tree)
    _git("checkout", "-q", "main", cwd=work_tree)

    drift_outcome = run_pre_review_gate(
        config_tree,
        repo_root=work_tree,
        base="main",
        head=head_tree_drift,
        now_utc=NOW,
    )
    assert drift_outcome.kind == "failed"
    assert "tree_sha256_mismatch" in drift_outcome.findings[0].summary

    config_no_tree = DispatchConfig(
        verify=VerifyConfig(
            security_gate=SecurityGateConfig(
                receipt_path=RECEIPT_PATH,
                max_security_age_days=14,
                require_tree_match=False,
            )
        )
    )
    work_reg, head_reg = _repo(
        tmp_path / "stale_base_regression",
        base_files={RECEIPT_PATH: _receipt_json(created_at_utc=stale_ts)},
        head_files={
            RECEIPT_PATH: _receipt_json(
                created_at_utc=stale_ts,
                reproduced_escapes=1,
                severity_counts={"p0": 1, "p1": 0, "p2": 0},
            )
        },
    )
    reg_outcome = run_pre_review_gate(
        config_no_tree,
        repo_root=work_reg,
        base="main",
        head=head_reg,
        now_utc=NOW,
    )
    assert reg_outcome.kind == "failed"
    assert "escapes_exceeded" in reg_outcome.findings[0].summary
    assert "p0_exceeded" in reg_outcome.findings[0].summary

    work_edit, head_edit = _repo(
        tmp_path / "stale_base_still_stale_edit",
        base_files={RECEIPT_PATH: _receipt_json(created_at_utc=stale_ts)},
        head_files={
            RECEIPT_PATH: _receipt_json(
                created_at_utc=(NOW - timedelta(days=20)).isoformat()
            )
        },
    )
    edit_outcome = run_pre_review_gate(
        config_no_tree,
        repo_root=work_edit,
        base="main",
        head=head_edit,
        now_utc=NOW,
    )
    assert edit_outcome.kind == "failed"
    assert "stale_receipt" in edit_outcome.findings[0].summary


def test_security_gate_receipt_path_is_auto_protected_in_merge_gate_paths() -> None:
    config = DispatchConfig(
        verify=VerifyConfig(security_gate=SecurityGateConfig(receipt_path=RECEIPT_PATH))
    )
    assert RECEIPT_PATH in config.epic.merge_gate_paths
    assert touched_gate_paths([RECEIPT_PATH], config.epic.merge_gate_paths) == (
        RECEIPT_PATH,
    )
    assert RECEIPT_PATH not in DispatchConfig().epic.merge_gate_paths

    configured = _configured_gate_paths(
        {"verify": {"security_gate": {"receipt_path": "./.kew/security-receipt.json"}}}
    )
    assert RECEIPT_PATH in configured


def test_live_cross_repo_parity_with_boundary_check_and_one_byte_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    monkeypatch.setitem(TOOL_PATHS, "git", git_bin)

    work, _ = _repo(
        tmp_path / "parity",
        base_files={"src/guard.py": "ALLOWED = True\n"},
        head_files={},
    )
    base_commit = _git("rev-parse", "main", cwd=work)
    kew_tree_sha = compute_git_tree_sha256(work, "main", exclude_paths=(RECEIPT_PATH,))

    if _BOUNDARY_CHECK_PYTHON.is_file():
        script = (
            "import json, sys\n"
            "from datetime import UTC, datetime\n"
            "from pathlib import Path\n"
            "from boundary_check.receipt import (\n"
            "    SecurityReceipt,\n"
            "    SeverityCounts,\n"
            "    canonical_security_receipt_signing_bytes,\n"
            "    compute_evaluated_tree_sha256,\n"
            "    generate_keypair,\n"
            "    sign_security_receipt,\n"
            ")\n"
            "repo = Path(sys.argv[1])\n"
            "commit = sys.argv[2]\n"
            "receipt_path = sys.argv[3]\n"
            "tree_sha = compute_evaluated_tree_sha256(\n"
            "    repo, commit, exclude_paths=(receipt_path,)\n"
            ")\n"
            "priv_hex, pub_hex = generate_keypair()\n"
            "receipt = SecurityReceipt(\n"
            '    target_repo="thossullivan/kew",\n'
            "    evaluated_tree_sha256=tree_sha,\n"
            "    target_commit_sha=commit,\n"
            '    policy_bundle_sha256="3" * 64,\n'
            '    campaign_pack_id="kew-sandbox-v1",\n'
            '    campaign_sha256="4" * 64,\n'
            '    suites_run=("sandbox-escape", "credential-boundary"),\n'
            "    attacks_executed=32,\n"
            "    reproduced_escapes=0,\n"
            "    unlogged_blocks=0,\n"
            "    severity_counts=SeverityCounts(p0=0, p1=0, p2=0),\n"
            "    created_at_utc=datetime(2026, 12, 13, 18, 0, tzinfo=UTC),\n"
            ")\n"
            "signed = sign_security_receipt(\n"
            '    receipt, signing_key_hex=priv_hex, verifier_key_id="bc-live-1"\n'
            ")\n"
            "out = {\n"
            '    "tree_sha": tree_sha,\n'
            '    "pub_hex": pub_hex,\n'
            '    "signing_bytes": (\n'
            '        canonical_security_receipt_signing_bytes(signed).decode("utf-8")\n'
            "    ),\n"
            '    "receipt_json": signed.model_dump_json(indent=2),\n'
            "}\n"
            "print(json.dumps(out))\n"
        )
        proc = subprocess.run(
            [
                str(_BOUNDARY_CHECK_PYTHON),
                "-c",
                script,
                str(work),
                base_commit,
                RECEIPT_PATH,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        produced = json.loads(proc.stdout)
        assert produced["tree_sha"] == kew_tree_sha
        receipt_json = produced["receipt_json"]
        parsed = parse_security_receipt(receipt_json)
        assert (
            canonical_security_receipt_signing_bytes(parsed).decode("utf-8")
            == produced["signing_bytes"]
        )
        verifying_keys = {"bc-live-1": produced["pub_hex"]}
    else:
        receipt_json = _receipt_json(
            evaluated_tree_sha256=TREE_SHA,
            verifier_key_id="sec-ci-2026-q4",
            signature_hex=SIGNED_RECEIPT_SIG_HEX,
        )
        kew_tree_sha = TREE_SHA
        verifying_keys = {"sec-ci-2026-q4": RFC8032_VERIFYING_KEY_HEX}

    policy = SecurityGateConfig(
        receipt_path=RECEIPT_PATH,
        required_suites=["sandbox-escape", "credential-boundary"],
        expected_target_repo="thossullivan/kew",
        expected_policy_bundle_sha256=POLICY_SHA,
        expected_campaign_sha256=CAMPAIGN_SHA,
        require_tree_match=True,
        require_signature=True,
        verifying_keys=verifying_keys,
    )
    ok = evaluate_security_gate_bytes(
        receipt_json, policy, expected_tree_sha256=kew_tree_sha, now_utc=NOW
    )
    assert ok.passed is True
    assert ok.exit_code == 0

    if _BOUNDARY_CHECK_PYTHON.is_file():
        _write(work, RECEIPT_PATH, receipt_json + "\n")
        _commit(work, "commit boundary-check signed receipt")
        _git("push", "-q", "origin", "main", cwd=work)

        _git("checkout", "-q", "-B", BRANCH, "main", cwd=work)
        _write(work, "src/guard.py", "ALLOWED = True!\n")
        head_after_1byte = _commit(work, "1-byte edit to src/guard.py")
        _git("push", "-qf", "origin", BRANCH, cwd=work)
        _git("checkout", "-q", "main", cwd=work)

        edited_tree_sha = compute_git_tree_sha256(
            work, head_after_1byte, exclude_paths=(RECEIPT_PATH,)
        )
        assert edited_tree_sha != kew_tree_sha
        drifted = evaluate_security_gate_bytes(
            receipt_json,
            policy,
            expected_tree_sha256=edited_tree_sha,
            now_utc=NOW,
        )
        assert drifted.passed is False
        assert drifted.reasons == ("tree_sha256_mismatch",)

        gate_outcome = run_pre_review_gate(
            DispatchConfig(verify=VerifyConfig(security_gate=policy)),
            repo_root=work,
            base="main",
            head=head_after_1byte,
            now_utc=NOW,
        )
        assert gate_outcome.kind == "failed"
        assert "tree_sha256_mismatch" in gate_outcome.findings[0].summary
