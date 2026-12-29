"""Kani verdicts, committed source checks and offline proof verification."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from support.boundary_receipt import rust_accepts

from kew.config import ProofGateConfig
from kew.formal_proof import (
    FormalProofRequest,
    emit_kani_receipt,
    gated_harnesses,
    parse_kani_output,
    scan_harness_sources,
)
from kew.proof_emission import EmitRefused
from kew.proof_gate import evaluate_proof_gate_bytes, proof_signing_public_key_hex
from kew.security_gate import compute_git_tree_sha256
from kew.subprocess_utils import TOOL_PATHS, ensure_tool, run

ROOT = Path(__file__).resolve().parents[2]
CRATE = ROOT / "crates" / "kew-boundary"
SCRIPT = ROOT / "kew" / "scripts" / "emit_kani_receipt.py"
VERSION = "Kani Rust Verifier 0.65.0 (cargo plugin)\n"
FIRST = "canonical::proofs::canonical_round_trip"
SECOND = "audit_chain::proofs::rejects_tampered_chain"
PASS = f"Checking harness {FIRST}...\nVERIFICATION:- SUCCESSFUL\n"
FAIL = f"Checking harness {SECOND}...\nVERIFICATION:- FAILED\n"
SUMMARY = "Complete - 1 successfully verified harnesses, 1 failures, 2 total.\n"


def test_verdicts_count_named_harnesses_and_reject_incomplete_reports() -> None:
    result = parse_kani_output(VERSION + PASS + FAIL + SUMMARY)
    assert (result.checks_executed, result.failed_checks) == (2, 1)
    assert result.harness_names == (FIRST, SECOND)
    assert result.prover_version == "0.65.0"
    summary = result.model_dump_json()
    assert parse_kani_output(summary) == result
    for invalid in (
        summary.replace('"failed_checks":1', '"failed_checks":1,"failed_checks":0'),
        summary.replace('"failed_checks":1', '"failed_checks":3'),
        summary.replace('"checks_executed":2', '"checks_executed":0'),
    ):
        with pytest.raises(EmitRefused):
            parse_kani_output(invalid)
    assert parse_kani_output(VERSION + PASS).failed_checks == 0
    for report in (
        "no harnesses found",
        "VERIFICATION:- SUCCESSFUL\n",
        PASS + "Checking harness second...\n",
        PASS + "VERIFICATION:- FAILED\n",
        PASS + "\x00VERIFICATION:- FAILED\n",
        PASS + "Failed Checks: 1\n",
        PASS + "ignored VERIFICATION:- FAILED\n",
        PASS + "verification:- FAILED\n",
        PASS + "error: verification aborted\n",
        PASS + PASS,
        PASS + SUMMARY,
        PASS + "Checking harness second...\nVERIFICATION:- UNKNOWN\n",
    ):
        with pytest.raises(EmitRefused):
            parse_kani_output(VERSION + report)


def test_source_scan_counts_escape_tokens_in_code_only(tmp_path: Path) -> None:
    (tmp_path / "proof.rs").write_text(
        """
        #[cfg(kani)]
        mod proofs {
            #[kani::proof]
            fn demo() {
                // unsafe todo!()
                /* nested /* ignore */ unsafe todo!() */
                let s = r#"kani::assume(false); unimplemented!()"#;
                kani /* guard */ :: assume(false);
                unsafe { todo !() }
                unimplemented!()
            }
        }
        """
    )
    assert scan_harness_sources(tmp_path) == 4


@pytest.mark.policy
def test_boundary_ships_gated_harnesses_for_each_invariant() -> None:
    for module in ("canonical", "timestamp", "tree_hash", "audit_chain"):
        assert gated_harnesses(CRATE / "src" / f"{module}.rs"), module


@pytest.mark.policy
def test_live_proof_excludes_credentials_and_requires_consistent_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cargo = tmp_path / "cargo"
    cargo.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "assert sys.argv[1] == 'kani'\n"
        "assert pathlib.Path('Cargo.toml').is_file()\n"
        f"assert pathlib.Path.cwd() != pathlib.Path({str(CRATE)!r})\n"
        "assert 'KEW_PROOF_SEED' not in os.environ and 'GH_TOKEN' not in os.environ\n"
        "print(os.environ['RECORDING'])\n"
        "sys.exit(int(os.environ['RESULT']))\n"
    )
    cargo.chmod(0o700)
    TOOL_PATHS["cargo"] = str(cargo)
    monkeypatch.setenv("KEW_PROOF_SEED", bytes(range(32)).hex())
    monkeypatch.setenv("GH_TOKEN", "test")
    recording = VERSION + "".join(
        f"Checking harness {name}...\nVERIFICATION:- SUCCESSFUL\n"
        for path in (CRATE / "src").glob("*.rs")
        for name in gated_harnesses(path)
    )
    monkeypatch.setenv("RECORDING", recording)
    request = FormalProofRequest(
        project_dir=CRATE,
        out=tmp_path / "proof.json",
        artifacts_dir=tmp_path,
        target_repo="example/demo",
        signing_key_env="KEW_PROOF_SEED",
        key_id="kani-ci",
    )
    monkeypatch.setenv("RESULT", "1")
    with pytest.raises(EmitRefused, match="exit code"):
        emit_kani_receipt(request)
    assert not request.out.exists()
    monkeypatch.setenv("RESULT", "0")
    assert emit_kani_receipt(request).receipt.signature_hex


def _recorded_command(report: Path, out: Path) -> list[str]:
    TOOL_PATHS["python"] = sys.executable
    return [
        "python",
        str(SCRIPT),
        "--kani-output",
        str(report),
        "--target-repo",
        "example/demo",
        "--out",
        str(out),
        "--artifacts-dir",
        str(out.parent),
    ]


def test_recorded_proof_binds_commit_log_and_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = bytes(range(32))
    public_key = proof_signing_public_key_hex(seed)
    key_id = "kani-ci"
    monkeypatch.setenv("KEW_PROOF_SEED", seed.hex())
    report = tmp_path / "record.txt"
    out = tmp_path / "proof.json"
    assert ensure_tool("git")
    command = _recorded_command(report, out)
    policy = ProofGateConfig(
        receipt_path=".kew/kani.json",
        allowed_provers=["kani"],
        expected_target_repo="example/demo",
        verifying_keys={key_id: public_key},
        required_artifact_kinds=["log"],
        require_artifacts_present=True,
    )
    tree = compute_git_tree_sha256(ROOT, exclude_paths=(policy.receipt_path,))

    def reasons(raw: bytes) -> tuple[str, ...]:
        return evaluate_proof_gate_bytes(
            raw, policy, expected_tree_sha256=tree, artifacts_root=tmp_path
        ).reasons

    report.write_text("no harnesses")
    refused = run(command, check=False, timeout=120)
    assert refused.returncode == 2 and not out.exists()
    report.write_text(VERSION + PASS)
    unsigned = run(command, check=False, timeout=120)
    assert unsigned.returncode == 0, unsigned.stderr
    assert json.loads(out.read_bytes()).get("signature_hex") is None
    command.extend(["--signing-key-env", "KEW_PROOF_SEED", "--key-id", key_id])
    passed = run(command, check=False, timeout=120)
    assert passed.returncode == 0, passed.stderr
    raw = out.read_bytes()
    receipt = json.loads(raw)
    assert (receipt["kind"], receipt["prover"]) == ("formal", "kani")
    assert (
        receipt["target_commit_sha"]
        == run(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip()
    )
    assert receipt["checks_executed"] == 1
    assert reasons(raw) == ()
    assert rust_accepts(raw, pubkey_hex=public_key, key_id=key_id) in (True, None)
    forged = json.dumps(receipt | {"checks_executed": 2}).encode()
    assert reasons(forged) == ("signature_invalid",)
    assert rust_accepts(forged, pubkey_hex=public_key, key_id=key_id) in (False, None)
    log = tmp_path / receipt["artifacts"][0]["path"]
    assert FIRST in log.read_text()
    log.write_text("altered")
    assert reasons(raw) == ("artifact_sha256_mismatch",)
    report.write_text(VERSION + PASS + FAIL + SUMMARY)
    failed = run(command, check=False, timeout=120)
    assert failed.returncode == 1, failed.stderr
    assert reasons(out.read_bytes()) == ("checks_failed",)
