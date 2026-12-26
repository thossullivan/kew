"""Invariant proof receipts produced from real Hypothesis runs over real Git repos."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import hypothesis
import pytest
from support.boundary_receipt import rust_accepts

from kew.config import ProofGateConfig
from kew.invariant_proof import (
    INVARIANT_LOG_NAME,
    TIER_A_INVARIANT_SUITES,
    EmittedInvariantReceipt,
    InvariantProofRequest,
    emit_invariant_receipt,
)
from kew.proof_emission import EmitRefused
from kew.proof_gate import (
    ProofGateVerdict,
    evaluate_proof_gate_bytes,
    proof_signing_public_key_hex,
)
from kew.security_gate import compute_git_tree_sha256

PROJECT = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT / "scripts" / "emit_invariant_receipt.py"
SEED = bytes(range(32))
SEED_ENV = "KEW_PROOF_SEED"
KEY_ID = "hypothesis-ci-v1"
PUBLIC_KEY = proof_signing_public_key_hex(SEED)
SUITE = "tests/test_invariants_sum.py"

HOLDS = """
from hypothesis import given, strategies as st

@given(st.integers(), st.integers())
def test_addition_commutes(a, b):
    assert a + b == b + a

@given(st.lists(st.integers()))
def test_reversing_twice_is_identity(xs):
    assert xs[::-1][::-1] == xs

def test_an_example_is_not_an_invariant():
    assert True
"""

BREAKS = """
from hypothesis import given, strategies as st

def teardown_function():
    raise RuntimeError("teardown")

@given(st.integers())
def test_every_integer_is_small(n):
    assert n < 100
"""

SKIPPED = """
import pytest
from hypothesis import given, strategies as st

@given(st.integers())
def test_holds(n):
    assert n == n

@pytest.mark.skip
@given(st.integers())
def test_skipped(n):
    assert n == n
"""

ONLY_EXAMPLES = "def test_example():\n    assert True\n"

SEES_NO_SECRET = f"""
import os
from hypothesis import given, strategies as st

@given(st.integers())
def test_environment_is_clean(n):
    assert {SEED_ENV!r} not in os.environ
    assert "GH_TOKEN" not in os.environ
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path, suites: dict[str, str]) -> Path:
    """A committed repository whose project directory ``kew/`` holds *suites*."""
    root = tmp_path / "repo"
    for relpath, source in suites.items():
        path = root / "kew" / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "remote", "add", "origin", "git@github.com:example/demo.git")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return root


def _one_suite_repo(tmp_path: Path, source: str) -> Path:
    return _repo(tmp_path, {SUITE: source})


def _emit(tmp_path: Path, repo: Path, *suites: str) -> EmittedInvariantReceipt:
    return emit_invariant_receipt(
        InvariantProofRequest(
            project_dir=repo / "kew",
            out=tmp_path / "proof" / "receipt.json",
            artifacts_dir=tmp_path / "proof" / "artifacts",
            signing_key_env=SEED_ENV,
            key_id=KEY_ID,
            suites=suites or (SUITE,),
        )
    )


def _log_text(emitted: EmittedInvariantReceipt) -> str:
    """The pytest log the receipt names."""
    return emitted.log_path.read_text(encoding="utf-8")


def _verdict(repo: Path, emitted: EmittedInvariantReceipt) -> ProofGateVerdict:
    policy = ProofGateConfig.model_validate(
        {
            "receipt_path": ".kew/invariant-receipt.json",
            "allowed_provers": ["hypothesis"],
            "expected_target_repo": "example/demo",
            "require_artifacts_present": True,
            "required_artifact_kinds": ["log"],
            "verifying_keys": {KEY_ID: PUBLIC_KEY},
        }
    )
    return evaluate_proof_gate_bytes(
        emitted.out.read_bytes(),
        policy,
        expected_tree_sha256=compute_git_tree_sha256(
            repo, exclude_paths=(policy.receipt_path,)
        ),
        artifacts_root=emitted.log_path.parent,
    )


@pytest.fixture(autouse=True)
def _signing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SEED_ENV, SEED.hex())


def test_signed_receipt_passes_both_verifiers_until_its_log_is_edited(
    tmp_path: Path,
) -> None:
    repo = _one_suite_repo(tmp_path, HOLDS)

    emitted = _emit(tmp_path, repo)

    raw = emitted.out.read_bytes()
    receipt = json.loads(raw)
    assert (receipt["kind"], receipt["prover"]) == ("invariant", "hypothesis")
    assert receipt["prover_version"] == hypothesis.__version__
    assert (receipt["checks_executed"], receipt["failed_checks"]) == (2, 0)
    assert receipt["target_commit_sha"] == _git(repo, "rev-parse", "HEAD")
    assert "test_addition_commutes" in _log_text(emitted)
    verdict = _verdict(repo, emitted)
    assert (verdict.passed, verdict.reasons) == (True, ())
    assert rust_accepts(raw, pubkey_hex=PUBLIC_KEY, key_id=KEY_ID) in (True, None)

    forged = raw.replace(b'"checks_executed":2', b'"checks_executed":9')
    assert forged != raw
    assert rust_accepts(forged, pubkey_hex=PUBLIC_KEY, key_id=KEY_ID) in (False, None)
    emitted.log_path.write_bytes(emitted.log_path.read_bytes() + b"edited\n")
    assert _verdict(repo, emitted).reasons == ("artifact_sha256_mismatch",)


def test_failing_invariant_yields_a_receipt_the_gate_refuses(tmp_path: Path) -> None:
    other = "tests/test_invariants_other.py"
    repo = _repo(tmp_path, {SUITE: HOLDS, other: BREAKS})

    emitted = _emit(tmp_path, repo, SUITE, other)

    assert emitted.receipt.checks_executed == 3
    assert emitted.receipt.failed_checks == 1
    assert "n=100" in _log_text(emitted)
    assert _verdict(repo, emitted).reasons == ("checks_failed",)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (SKIPPED, "test_skipped was skipped"),
        (ONLY_EXAMPLES, "no verdict"),
        ("def broken(:\n", "no verdict"),
        (None, "is not a file in commit"),
    ],
)
def test_a_suite_without_a_full_result_leaves_no_receipt(
    tmp_path: Path, source: str | None, message: str
) -> None:
    other = "tests/test_invariants_other.py"
    repo = _repo(tmp_path, {other: HOLDS} | ({SUITE: source} if source else {}))

    with pytest.raises(EmitRefused, match=message):
        _emit(tmp_path, repo)

    assert not (tmp_path / "proof").exists()


def test_every_named_suite_must_run_an_invariant(tmp_path: Path) -> None:
    empty = "tests/test_invariants_sum_empty.py"
    repo = _repo(tmp_path, {SUITE: HOLDS, empty: ONLY_EXAMPLES})

    with pytest.raises(EmitRefused, match=f"{empty} ran no Hypothesis invariant"):
        _emit(tmp_path, repo, SUITE, empty)


def test_uncommitted_and_ignored_files_do_not_reach_the_proof(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {SUITE: BREAKS, "../.gitignore": "conftest.py\n"})
    (repo / "kew" / SUITE).write_text(HOLDS)
    (repo / "kew" / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n    items.clear()\n"
    )

    emitted = _emit(tmp_path, repo)

    assert emitted.receipt.failed_checks == 1


def test_suites_run_without_the_signing_key_or_the_callers_pytest_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "not-a-token")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    repo = _one_suite_repo(tmp_path, SEES_NO_SECRET)

    emitted = _emit(tmp_path, repo)

    assert emitted.receipt.checks_executed == 1
    assert emitted.receipt.failed_checks == 0


def _script(tmp_path: Path, repo: Path, key_env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--project-dir",
            str(repo / "kew"),
            "--out",
            str(tmp_path / "receipt.json"),
            "--artifacts-dir",
            str(tmp_path / "artifacts"),
            "--signing-key-env",
            key_env,
            "--key-id",
            KEY_ID,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=dict(os.environ),
        timeout=120,
    )


def test_script_proves_the_curated_suites_and_never_takes_a_key_argument(
    tmp_path: Path,
) -> None:
    assert all((PROJECT / suite).is_file() for suite in TIER_A_INVARIANT_SUITES)
    repo = _repo(tmp_path, dict.fromkeys(TIER_A_INVARIANT_SUITES, HOLDS))

    refused = _script(tmp_path, repo, SEED.hex())
    assert refused.returncode == 2
    assert SEED.hex() not in refused.stdout + refused.stderr
    assert not (tmp_path / "receipt.json").exists()

    passed = _script(tmp_path, repo, SEED_ENV)
    assert passed.returncode == 0, passed.stderr
    assert "Checks: 8 executed, 0 failed" in passed.stdout
    assert PUBLIC_KEY in passed.stdout
    raw = (tmp_path / "receipt.json").read_bytes()
    assert rust_accepts(raw, pubkey_hex=PUBLIC_KEY, key_id=KEY_ID) in (True, None)
    assert (tmp_path / "artifacts" / INVARIANT_LOG_NAME).is_file()

    (repo / "kew" / TIER_A_INVARIANT_SUITES[0]).write_text(BREAKS)
    _git(repo, "commit", "-am", "break an invariant")
    failed = _script(tmp_path, repo, SEED_ENV)
    assert failed.returncode == 1, failed.stderr
    assert "Checks: 7 executed, 1 failed" in failed.stdout
