"""Pre-review proof decisions over committed receipts and Git trees."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from kew.config import DispatchConfig, ProofGateConfig, VerifyConfig
from kew.graph.driver import pre_review_gate as gate
from kew.proof_gate import (
    PROOF_GATE_NAME,
    ProofReceipt,
    artifact_ref_for_file,
    build_proof_receipt,
    evaluate_proof_gate_bytes,
    format_proof_gate_findings,
    proof_receipt_bytes,
    proof_signing_public_key_hex,
    sign_proof_receipt,
)
from kew.run_store import SqliteRunStore
from kew.security_gate import compute_git_tree_sha256
from kew.subprocess_utils import ensure_tool, run
from kew.worktree import checkout_object_env

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SEED = bytes(range(32))
RECEIPT = "evidence/proof.json"
POLICY = ProofGateConfig(
    receipt_path=RECEIPT, verifying_keys={"ci": proof_signing_public_key_hex(SEED)}
)


def _git(repo: Path, *args: str) -> str:
    return run(["git", *args], cwd=repo, env=checkout_object_env()).stdout.strip()


def _commit(repo: Path) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Update proof inputs")
    return _git(repo, "rev-parse", "HEAD")


def _tree(repo: Path, commit: str) -> str:
    return compute_git_tree_sha256(
        repo, commit, exclude_paths=(RECEIPT,), env=checkout_object_env()
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    assert ensure_tool("git")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "agent/issue-test")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.org")
    (root / RECEIPT).parent.mkdir()
    (root / "result.log").write_text("verified")
    _commit(root)
    return root


@pytest.fixture
def receipt(repo: Path) -> ProofReceipt:
    return build_proof_receipt(
        kind="formal",
        prover="lean4",
        prover_version="4.18.0",
        toolchain_image_digest="sha256:" + "a" * 64,
        target_repo="example/project",
        evaluated_tree_sha256=_tree(repo, "HEAD"),
        checks_executed=1,
        created_at_utc=NOW,
        artifacts=[artifact_ref_for_file(repo, "log", "result.log")],
    )


def _signed(receipt: ProofReceipt, seed: bytes = SEED) -> bytes:
    return proof_receipt_bytes(sign_proof_receipt(receipt, seed=seed, key_id="ci"))


def _check(
    repo: Path, base: str, head: str, policy: ProofGateConfig = POLICY
) -> gate.GateOutcome:
    return gate.run_pre_review_gate(
        DispatchConfig(verify=VerifyConfig(proof_gate=policy)),
        repo_root=repo,
        base=base,
        head=head,
        now_utc=NOW,
    )


def test_signed_proof_alone_runs_and_settles_for_the_committed_head(
    repo: Path, receipt: ProofReceipt, tmp_path: Path
) -> None:
    config = DispatchConfig(verify=VerifyConfig(proof_gate=POLICY))
    assert not gate.gate_configured(DispatchConfig())
    assert gate.gate_configured(config)
    assert gate.configured_halves(config) == {"proof_gate"}

    base = _git(repo, "rev-parse", "HEAD")
    (repo / RECEIPT).write_bytes(_signed(receipt))
    head = _commit(repo)
    (repo / RECEIPT).write_bytes(b"uncommitted")
    (repo / "result.log").write_text("uncommitted")
    outcome = _check(repo, base, head)
    assert outcome == gate.GateOutcome(
        "passed", ran=(PROOF_GATE_NAME,), settled=("proof_gate",)
    )
    with SqliteRunStore(str(tmp_path / "runs.db")) as store:
        gate.record_settled(store, "1", head, outcome.settled)
        assert gate.settled_halves(store, "1", head) == {"proof_gate"}
        assert gate.settled_halves(store, "1", base) == set()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("delete", "receipt_missing"),
        ("malformed", "receipt_invalid"),
        ("wrong_key", "signature_invalid"),
        ("edit_tree", "tree_sha256_mismatch"),
    ],
)
def test_regressions_report_the_proof_verifier_findings(
    repo: Path, receipt: ProofReceipt, change: str, reason: str
) -> None:
    path = repo / RECEIPT
    path.write_bytes(_signed(receipt))
    base = _commit(repo)
    if change == "delete":
        path.unlink()
    elif change == "malformed":
        path.write_bytes(b"{")
    elif change == "wrong_key":
        path.write_bytes(_signed(receipt, seed=bytes(32)))
    else:
        (repo / "source").write_text("changed")
    head = _commit(repo)
    raw = path.read_bytes() if path.exists() else None
    verdict = evaluate_proof_gate_bytes(
        raw, POLICY, expected_tree_sha256=_tree(repo, head), now_utc=NOW
    )
    assert verdict.reasons == (reason,)
    assert _check(repo, base, head) == gate.GateOutcome(
        "failed",
        findings=format_proof_gate_findings(verdict, receipt_path=RECEIPT),
        ran=(PROOF_GATE_NAME,),
    )


def test_only_unchanged_inherited_proof_failures_skip(
    repo: Path, receipt: ProofReceipt
) -> None:
    unsigned = proof_receipt_bytes(receipt)
    (repo / RECEIPT).write_bytes(unsigned)
    base = _commit(repo)
    (repo / "source").write_text("changed")
    drift = _commit(repo)
    regression = _check(repo, base, drift)
    assert regression.kind == "failed"
    assert "tree_sha256_mismatch, signature_invalid" in regression.findings[0].summary

    (repo / "source").write_text("unrelated change")
    unrelated = _commit(repo)
    inherited = _check(repo, drift, unrelated)
    assert inherited.kind == "skipped"
    assert inherited.settled == ("proof_gate",)
    assert inherited.findings == ()
    assert drift[:12] in inherited.detail
    assert "tree_sha256_mismatch, signature_invalid" in inherited.detail

    (repo / RECEIPT).write_bytes(unsigned + b"\n")
    edited = _check(repo, unrelated, _commit(repo))
    assert edited.kind == "failed"
    assert edited.findings == regression.findings


def test_required_artifacts_are_checked_against_each_commit(
    repo: Path, receipt: ProofReceipt
) -> None:
    policy = POLICY.model_copy(
        update={"require_artifacts_present": True, "require_tree_match": False}
    )
    original = _git(repo, "rev-parse", "HEAD")
    (repo / RECEIPT).write_bytes(_signed(receipt))
    base = _commit(repo)
    (repo / "result.log").write_text("other result")
    head = _commit(repo)
    assert _check(repo, original, base, policy).kind == "passed"
    outcome = _check(repo, base, head, policy)
    assert outcome.kind == "failed"
    assert "artifact_sha256_mismatch" in outcome.findings[0].summary
