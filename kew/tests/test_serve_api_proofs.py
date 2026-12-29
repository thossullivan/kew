"""Serve coverage for ``GET /api/proofs`` and ``GET /api/proofs/artifact/{name}``.

Every receipt here is real: built by :func:`build_proof_receipt`, bound to real
PNG and log files by their SHA-256, and Ed25519-signed with a fixed seed. The
negative arms change the bytes on disk after signing, swap a file for a symlink
or leave the gate unconfigured, and read what the real app answers.
"""

from __future__ import annotations

import struct
import subprocess
import zlib
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from kew.config import DispatchConfig, ProofGateConfig, VerifyConfig
from kew.proof_gate import (
    ArtifactKind,
    artifact_ref_for_file,
    build_proof_receipt,
    proof_receipt_bytes,
    proof_signing_public_key_hex,
    sign_proof_receipt,
)
from kew.security_gate import compute_git_tree_sha256
from kew.serve.app import create_app
from kew.subprocess_utils import ensure_tool

SEED = bytes([7]) * 32
KEY_ID = "ci-playwright"
RECEIPT_PATH = ".kew/proofs/receipt.json"
SHOT = ".kew/proofs/playwright/health.png"
LOG = ".kew/proofs/playwright/ui-check.log"
TREE = "a" * 64


def _png(width: int = 2, height: int = 2) -> bytes:
    """A valid RGB PNG of the given size."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\x00" + b"\x20\x80\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _write(root: Path, relpath: str, data: bytes) -> None:
    target = root / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _gate(**overrides: Any) -> ProofGateConfig:
    settings: dict[str, Any] = {
        "receipt_path": RECEIPT_PATH,
        "require_tree_match": False,
        "verifying_keys": {KEY_ID: proof_signing_public_key_hex(SEED)},
        "require_artifacts_present": True,
        "required_artifact_kinds": ["screenshot"],
        **overrides,
    }
    return ProofGateConfig(**settings)


def _emit(
    root: Path,
    artifacts: list[tuple[ArtifactKind, str]],
    *,
    signed: bool = True,
    tree: str = TREE,
    commit: str | None = None,
) -> None:
    refs = [artifact_ref_for_file(root, kind, path) for kind, path in artifacts]
    receipt = build_proof_receipt(
        kind="behavioral",
        prover="playwright",
        prover_version="1.63.0",
        toolchain_image_digest="local:node",
        target_repo="kew-dev/kew",
        evaluated_tree_sha256=tree,
        target_commit_sha=commit,
        checks_executed=6,
        artifacts=refs,
        created_at_utc=datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1),
    )
    if signed:
        receipt = sign_proof_receipt(receipt, seed=SEED, key_id=KEY_ID)
    _write(root, RECEIPT_PATH, proof_receipt_bytes(receipt))


def _bundle(root: Path, *, signed: bool = True) -> bytes:
    shot = _png()
    _write(root, SHOT, shot)
    _write(root, LOG, b"ui-check: 6/6 checks passed\n")
    _emit(root, [("screenshot", SHOT), ("log", LOG)], signed=signed)
    return shot


def _client(root: Path, inbox_client: Any, gate: ProofGateConfig | None) -> Any:
    config = DispatchConfig(verify=VerifyConfig(proof_gate=gate))
    app = create_app(lambda: nullcontext(object()), repo_dir=root, config=config)
    return inbox_client(app, loopback_peer=True)


def _summary(client: Any) -> dict[str, Any]:
    response = client.get("/api/proofs")
    assert response.status_code == 200, response.text
    return response.json()


def _by_name(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {artifact["name"]: artifact for artifact in summary["artifacts"]}


def test_unconfigured_gate_reports_configured_false(
    tmp_path: Path, inbox_client: Any
) -> None:
    summary = _summary(_client(tmp_path, inbox_client, None))

    assert summary["configured"] is False
    assert summary["artifacts"] == []
    assert summary["passed"] is None
    response = _client(tmp_path, inbox_client, None).get(f"/api/proofs/artifact/{SHOT}")
    assert response.status_code == 404


def test_summary_identifies_the_signed_receipt_target(
    tmp_path: Path, inbox_client: Any
) -> None:
    head = "a" * 40
    _write(tmp_path, SHOT, _png())
    _emit(tmp_path, [("screenshot", SHOT)], commit=head)
    summary = _summary(_client(tmp_path, inbox_client, _gate()))

    assert summary["passed"] and summary["signed"]
    assert summary["spec"] == "proof-receipt/0.1"
    assert summary["target_commit_sha"] == head


def test_signed_receipt_verifies_and_serves_its_screenshot(
    tmp_path: Path, inbox_client: Any
) -> None:
    shot = _bundle(tmp_path)
    client = _client(tmp_path, inbox_client, _gate())

    summary = _summary(client)

    assert summary["configured"] is True
    assert summary["passed"] is True, summary["reasons"]
    assert summary["receipt_path"] == RECEIPT_PATH
    assert (summary["kind"], summary["prover"]) == ("behavioral", "playwright")
    assert summary["prover_version"] == "1.63.0"
    assert (summary["checks_executed"], summary["failed_checks"]) == (6, 0)
    assert summary["signed"] is True
    assert summary["verifier_key_id"] == KEY_ID
    assert 3500 <= summary["age_seconds"] <= 3700
    artifacts = _by_name(summary)
    assert artifacts[SHOT]["verified"] and artifacts[LOG]["verified"]
    response = client.get(artifacts[SHOT]["url"])
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == shot
    log = client.get(artifacts[LOG]["url"])
    assert log.headers["content-type"].startswith("text/plain")
    assert log.content == b"ui-check: 6/6 checks passed\n"


def test_tampered_screenshot_refuses_the_receipt_and_is_never_served(
    tmp_path: Path, inbox_client: Any
) -> None:
    _bundle(tmp_path)
    _write(tmp_path, SHOT, _png(3, 3))
    client = _client(tmp_path, inbox_client, _gate())

    summary = _summary(client)

    assert summary["passed"] is False
    assert "artifact_sha256_mismatch" in summary["reasons"]
    artifacts = _by_name(summary)
    assert artifacts[SHOT]["verified"] is False
    assert all(artifact["url"] is None for artifact in artifacts.values())
    assert client.get(f"/api/proofs/artifact/{SHOT}").status_code == 404
    assert client.get(f"/api/proofs/artifact/{LOG}").status_code == 404


def test_symlinked_artifact_escaping_the_checkout_is_refused(
    tmp_path: Path, inbox_client: Any
) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside.png"
    shot = _bundle(root)
    outside.write_bytes(shot)
    (root / SHOT).unlink()
    (root / SHOT).symlink_to(outside)
    client = _client(root, inbox_client, _gate())

    summary = _summary(client)

    assert summary["passed"] is False
    assert "artifact_path_unsafe" in summary["reasons"]
    assert client.get(f"/api/proofs/artifact/{SHOT}").status_code == 404


def test_symlinked_receipt_is_read_as_missing(
    tmp_path: Path, inbox_client: Any
) -> None:
    root = tmp_path / "repo"
    _bundle(root)
    elsewhere = tmp_path / "receipt.json"
    elsewhere.write_bytes((root / RECEIPT_PATH).read_bytes())
    (root / RECEIPT_PATH).unlink()
    (root / RECEIPT_PATH).symlink_to(elsewhere)

    summary = _summary(_client(root, inbox_client, _gate()))

    assert summary["passed"] is False
    assert summary["reasons"] == ["receipt_missing"]
    assert summary["artifacts"] == []


def test_unsigned_receipt_is_refused_when_a_signature_is_required(
    tmp_path: Path, inbox_client: Any
) -> None:
    _bundle(tmp_path, signed=False)
    client = _client(tmp_path, inbox_client, _gate())

    summary = _summary(client)

    assert summary["passed"] is False
    assert "signature_invalid" in summary["reasons"]
    assert summary["signed"] is False
    assert client.get(f"/api/proofs/artifact/{SHOT}").status_code == 404


@pytest.mark.parametrize(
    "name",
    ["../../etc/passwd", RECEIPT_PATH, "kew.toml", "%2e%2e%2fkew.toml", "unknown.png"],
)
def test_names_the_receipt_does_not_list_answer_404(
    tmp_path: Path, inbox_client: Any, name: str
) -> None:
    _bundle(tmp_path)
    _write(tmp_path, "kew.toml", b"[verify]\n")
    client = _client(tmp_path, inbox_client, _gate())

    assert _summary(client)["passed"] is True
    assert client.get(f"/api/proofs/artifact/{name}").status_code == 404


def test_artifact_off_the_content_type_allowlist_is_listed_but_not_served(
    tmp_path: Path, inbox_client: Any
) -> None:
    page = ".kew/proofs/playwright/report.html"
    _write(tmp_path, SHOT, _png())
    _write(tmp_path, page, b"<script>alert(1)</script>")
    _emit(tmp_path, [("screenshot", SHOT), ("log", page)])
    client = _client(tmp_path, inbox_client, _gate())

    summary = _summary(client)

    assert summary["passed"] is True, summary["reasons"]
    artifacts = _by_name(summary)
    assert artifacts[page]["verified"] is True
    assert artifacts[page]["url"] is None
    assert artifacts[SHOT]["url"] is not None
    assert client.get(f"/api/proofs/artifact/{page}").status_code == 404


def test_receipt_bound_to_the_checkout_head_tree_verifies(
    tmp_path: Path, inbox_client: Any
) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    assert ensure_tool("git")
    git("init", "-q")
    _write(tmp_path, "README.md", b"proof target\n")
    git("add", "README.md")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")
    tree = compute_git_tree_sha256(tmp_path, "HEAD", exclude_paths=(RECEIPT_PATH,))
    _write(tmp_path, SHOT, _png())
    _emit(tmp_path, [("screenshot", SHOT)], tree=tree, commit=git("rev-parse", "HEAD"))

    matched = _summary(_client(tmp_path, inbox_client, _gate(require_tree_match=True)))
    _write(tmp_path, "README.md", b"changed\n")
    git(
        "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qam", "y"
    )
    moved = _summary(_client(tmp_path, inbox_client, _gate(require_tree_match=True)))

    assert matched["passed"] is True, matched["reasons"]
    assert moved["passed"] is False
    assert "tree_sha256_mismatch" in moved["reasons"]
