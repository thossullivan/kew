"""Signed proof-receipt emission and content-addressed artifact verification."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from kew._ed25519 import ed25519_public_key, sign_ed25519, verify_ed25519_python
from kew.cli import app
from kew.config import ProofGateConfig, load_config
from kew.proof_gate import (
    ArtifactRefused,
    ProofArtifactRef,
    artifact_ref_for_file,
    build_proof_receipt,
    evaluate_proof_gate_bytes,
    proof_receipt_bytes,
    proof_signing_public_key_hex,
    sign_proof_receipt,
)

runner = CliRunner()

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
TREE_SHA = "a" * 64
COMMIT_SHA = "c" * 40
IMAGE_DIGEST = "sha256:" + "d" * 64
SEED = bytes(range(32))
SEED_HEX = SEED.hex()
KEY_ID = "pw-ci-v1"


def _policy(**overrides: object) -> ProofGateConfig:
    base: dict[str, object] = {
        "receipt_path": ".kew/behavioral-receipt.json",
        "allowed_provers": ["playwright"],
        "require_tree_match": False,
        "verifying_keys": {KEY_ID: proof_signing_public_key_hex(SEED)},
    }
    base.update(overrides)
    return ProofGateConfig.model_validate(base)


def _artifacts(root: Path) -> list[ProofArtifactRef]:
    (root / "videos").mkdir(parents=True)
    (root / "videos" / "approval-flow.webm").write_bytes(b"\x1a\x45\xdf\xa3webm")
    (root / "shots").mkdir()
    (root / "shots" / "done.png").write_bytes(b"\x89PNG\r\n")
    return [
        artifact_ref_for_file(root, "video", "videos/approval-flow.webm"),
        artifact_ref_for_file(root, "screenshot", "./shots/done.png"),
    ]


def _signed_bytes(artifacts: list[ProofArtifactRef]) -> bytes:
    receipt = build_proof_receipt(
        kind="behavioral",
        prover="playwright",
        prover_version="1.52.0",
        toolchain_image_digest=IMAGE_DIGEST,
        target_repo="thossullivan/kew",
        evaluated_tree_sha256=TREE_SHA,
        target_commit_sha=COMMIT_SHA,
        checks_executed=6,
        artifacts=artifacts,
        created_at_utc=NOW - timedelta(hours=1),
    )
    return proof_receipt_bytes(sign_proof_receipt(receipt, seed=SEED, key_id=KEY_ID))


def _rust_accepts(raw: bytes) -> bool | None:
    """Whether native ``kew-boundary verify-receipt`` accepts *raw*.

    ``None`` when ``kew-boundary`` is not on ``PATH``; the Python verdict in the
    same test still decides it.
    """
    binary = shutil.which("kew-boundary")
    if binary is None:
        return None
    proc = subprocess.run(
        [
            binary,
            "verify-receipt",
            "--kind",
            "proof",
            "--pubkey-hex",
            proof_signing_public_key_hex(SEED),
            "--key-id",
            KEY_ID,
        ],
        input=raw,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode in (0, 1), proc.stderr
    outcome: dict[str, object] = json.loads(proc.stdout)
    assert outcome["ok"] is (proc.returncode == 0)
    return proc.returncode == 0


def test_signer_matches_rfc8032_vector_and_verifies() -> None:
    seed = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    )
    public_key = ed25519_public_key(seed)
    signature = sign_ed25519(seed, b"")
    assert public_key.hex() == (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    )
    assert signature.hex() == (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert verify_ed25519_python(public_key, b"", signature) is True
    with pytest.raises(ValueError):
        sign_ed25519(b"short", b"")


def test_signed_receipt_with_artifacts_passes_python_and_rust_verifiers(
    tmp_path: Path,
) -> None:
    raw = _signed_bytes(_artifacts(tmp_path))
    policy = _policy(
        require_artifacts_present=True,
        required_artifact_kinds=["video", "screenshot"],
    )

    verdict = evaluate_proof_gate_bytes(
        raw, policy, now_utc=NOW, artifacts_root=tmp_path
    )

    assert verdict.reasons == ()
    assert verdict.passed is True
    assert verdict.artifact_count == 2
    assert _rust_accepts(raw) in (True, None)


def test_tampered_receipt_bytes_fail_python_and_rust_verifiers(
    tmp_path: Path,
) -> None:
    payload = json.loads(_signed_bytes(_artifacts(tmp_path)))
    payload["failed_checks"] = 0
    payload["checks_executed"] = 60
    tampered = json.dumps(payload).encode("utf-8")

    verdict = evaluate_proof_gate_bytes(
        tampered, _policy(), now_utc=NOW, artifacts_root=tmp_path
    )

    assert verdict.reasons == ("signature_invalid",)
    assert _rust_accepts(tampered) in (False, None)


def _symlinked_file(root: Path) -> str:
    (root / "outside.webm").write_bytes(b"secret")
    (root / "art").mkdir()
    (root / "art" / "clip.webm").symlink_to(root / "outside.webm")
    return "art/clip.webm"


def _symlinked_dir(root: Path) -> str:
    (root / "real").mkdir()
    (root / "real" / "clip.webm").write_bytes(b"clip")
    (root / "art").symlink_to(root / "real", target_is_directory=True)
    return "art/clip.webm"


def _directory(root: Path) -> str:
    (root / "art" / "clip.webm").mkdir(parents=True)
    return "art/clip.webm"


@pytest.mark.parametrize(
    ("make_path", "reason"),
    [
        (lambda root: "art/missing.webm", "artifact_missing"),
        (lambda root: "../escape.webm", "artifact_path_unsafe"),
        (lambda root: "art/../../escape.webm", "artifact_path_unsafe"),
        (lambda root: str(root / "abs.webm"), "artifact_path_unsafe"),
        (_symlinked_file, "artifact_path_unsafe"),
        (_symlinked_dir, "artifact_path_unsafe"),
        (_directory, "artifact_path_unsafe"),
    ],
)
def test_artifact_verification_refuses_unsafe_or_missing_paths(
    tmp_path: Path, make_path: Callable[[Path], str], reason: str
) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    (tmp_path / "escape.webm").write_bytes(b"clip")
    (root / "abs.webm").write_bytes(b"clip")
    relpath = make_path(root)
    ref = ProofArtifactRef(name="clip", kind="video", sha256="0" * 64, path=relpath)
    raw = _signed_bytes([ref])

    verdict = evaluate_proof_gate_bytes(
        raw, _policy(), now_utc=NOW, artifacts_root=root
    )

    assert verdict.passed is False
    assert verdict.reasons == (reason,)
    assert verdict.artifact_failures == (f"{reason}:{relpath}",)
    with pytest.raises(ArtifactRefused):
        artifact_ref_for_file(root, "video", relpath)


def test_required_artifact_kind_and_missing_root_refuse_receipt(
    tmp_path: Path,
) -> None:
    raw = _signed_bytes(_artifacts(tmp_path))

    missing_kind = evaluate_proof_gate_bytes(
        raw, _policy(required_artifact_kinds=["trace"]), now_utc=NOW
    )
    no_root = evaluate_proof_gate_bytes(
        raw, _policy(require_artifacts_present=True), now_utc=NOW
    )

    assert missing_kind.reasons == ("required_artifact_kind_missing",)
    assert no_root.reasons == ("artifacts_root_missing",)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(content=st.binary(max_size=256), extra=st.binary(min_size=1, max_size=16))
def test_any_change_to_artifact_bytes_refuses_the_receipt(
    tmp_path_factory: pytest.TempPathFactory, content: bytes, extra: bytes
) -> None:
    root = tmp_path_factory.mktemp("art")
    (root / "run.log").write_bytes(content)
    raw = _signed_bytes([artifact_ref_for_file(root, "log", "run.log")])
    policy = _policy()

    clean = evaluate_proof_gate_bytes(raw, policy, now_utc=NOW, artifacts_root=root)
    (root / "run.log").write_bytes(content + extra)
    changed = evaluate_proof_gate_bytes(raw, policy, now_utc=NOW, artifacts_root=root)

    assert clean.passed is True
    assert changed.reasons == ("artifact_sha256_mismatch",)


def test_required_artifact_kinds_load_from_toml_and_reject_unknown_kinds(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "kew.toml"
    cfg.write_text(
        "[verify.proof_gate]\n"
        'receipt_path = ".kew/proof-receipt.json"\n'
        "require_artifacts_present = true\n"
        'required_artifact_kinds = ["video", "video", "trace"]\n'
    )
    gate = load_config(config_path=cfg).verify.proof_gate
    assert gate is not None
    assert gate.require_artifacts_present is True
    assert gate.required_artifact_kinds == ["video", "trace"]
    with pytest.raises(ValueError):
        _policy(required_artifact_kinds=["gif"])


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _gated_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("x = 1\n")
    (repo / "kew.toml").write_text(
        "[verify.proof_gate]\n"
        'receipt_path = ".kew/behavioral-receipt.json"\n'
        'allowed_provers = ["playwright"]\n'
        "require_artifacts_present = true\n"
        'required_artifact_kinds = ["video"]\n'
        'expected_target_repo = "thossullivan/kew"\n'
        "[verify.proof_gate.verifying_keys]\n"
        f'{KEY_ID} = "{proof_signing_public_key_hex(SEED)}"\n'
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _emit_args(repo: Path, artifacts: Path, *extra: str) -> list[str]:
    return [
        "govern",
        "emit-receipt",
        "--repo-dir",
        str(repo),
        "--kind",
        "behavioral",
        "--prover",
        "playwright",
        "--prover-version",
        "1.52.0",
        "--toolchain-image-digest",
        IMAGE_DIGEST,
        "--target-repo",
        "thossullivan/kew",
        "--checks-executed",
        "6",
        "--artifacts-dir",
        str(artifacts),
        "--artifact",
        "video:videos/approval-flow.webm",
        "--artifact",
        "screenshot:shots/done.png",
        *extra,
    ]


def test_emit_receipt_cli_signs_a_receipt_that_govern_verify_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _gated_repo(tmp_path)
    artifacts = tmp_path / "artifacts"
    _artifacts(artifacts)
    receipt_path = repo / ".kew" / "behavioral-receipt.json"
    monkeypatch.setenv("KEW_PROOF_SEED", SEED_HEX)

    emitted = runner.invoke(
        app,
        _emit_args(
            repo,
            artifacts,
            "--signing-key-env",
            "KEW_PROOF_SEED",
            "--key-id",
            KEY_ID,
            "--output",
            str(receipt_path),
            "--json",
        ),
    )
    assert emitted.exit_code == 0, emitted.output
    payload = json.loads(emitted.stdout)
    assert payload["signed"] is True
    assert payload["public_key_hex"] == proof_signing_public_key_hex(SEED)
    assert payload["receipt"]["target_commit_sha"] == _git(repo, "rev-parse", "HEAD")
    assert SEED_HEX not in emitted.output
    assert _rust_accepts(receipt_path.read_bytes()) in (True, None)

    verify_args = ["--repo-dir", str(repo), "--artifacts-dir", str(artifacts)]
    passed = runner.invoke(app, ["govern", "verify", *verify_args, "--json"])
    assert passed.exit_code == 0, passed.output
    assert json.loads(passed.stdout)["passed"] is True

    (artifacts / "videos" / "approval-flow.webm").write_bytes(b"edited")
    refused = runner.invoke(app, ["govern", "verify-receipt", *verify_args, "--json"])
    assert refused.exit_code == 1, refused.output
    assert json.loads(refused.stdout)["reasons"] == ["artifact_sha256_mismatch"]


@pytest.mark.parametrize(
    ("env_value", "extra"),
    [
        (None, ("--signing-key-env", "KEW_PROOF_SEED", "--key-id", KEY_ID)),
        ("zz" * 32, ("--signing-key-env", "KEW_PROOF_SEED", "--key-id", KEY_ID)),
        (SEED_HEX[:-2], ("--signing-key-env", "KEW_PROOF_SEED", "--key-id", KEY_ID)),
        (SEED_HEX, ("--signing-key-env", "KEW_PROOF_SEED")),
        (SEED_HEX, ("--artifact", "video:../escape.webm")),
        (SEED_HEX, ("--artifact", "gif:videos/approval-flow.webm")),
    ],
)
def test_emit_receipt_cli_refuses_bad_keys_and_artifacts_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    extra: tuple[str, ...],
) -> None:
    repo = _gated_repo(tmp_path)
    artifacts = tmp_path / "artifacts"
    _artifacts(artifacts)
    (tmp_path / "escape.webm").write_bytes(b"clip")
    receipt_path = repo / ".kew" / "behavioral-receipt.json"
    if env_value is None:
        monkeypatch.delenv("KEW_PROOF_SEED", raising=False)
    else:
        monkeypatch.setenv("KEW_PROOF_SEED", env_value)

    result = runner.invoke(
        app, _emit_args(repo, artifacts, "--output", str(receipt_path), *extra)
    )

    assert result.exit_code == 2, result.output
    assert not receipt_path.exists()
    if env_value:
        assert env_value not in result.output
    assert sorted(os.listdir(repo)) == [".git", "app.py", "kew.toml"]
