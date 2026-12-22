"""Differential Hypothesis parity checks between Rust `kew-boundary` and Python.

Run via:
    KEW_BOUNDARY_BIN=/path/to/kew-boundary uv run python ../crates/kew-boundary/scripts/check_parity.py
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from kew import _ed25519
from kew._boundary import (
    tree_hash_via_boundary,
    verify_audit_chain_via_boundary,
    verify_ed25519_via_boundary,
    verify_receipt_via_boundary,
)
from kew.audit_chain import (
    CHAIN_FORMAT_ITEM_KEYS,
    CHAIN_FORMAT_LEGACY,
    GENESIS_PREV,
    ChainRow,
    entry_hash,
    verify_chain,
)
from kew.proof_gate import (
    ProofArtifactRef,
    ProofReceipt,
    canonical_proof_receipt_signing_bytes,
    verify_proof_receipt_signature,
)
from kew.security_gate import (
    SecurityReceipt,
    SeverityCounts,
    canonical_security_receipt_signing_bytes,
    compute_git_tree_sha256,
    verify_security_receipt_signature,
)
from kew.subprocess_utils import TOOL_PATHS, preflight_tools

REPO_ROOT = Path(__file__).resolve().parents[3]


def _encode_point(pt: _ed25519._Point) -> bytes:
    x, y, z, _ = pt
    z_inv = pow(z, _ed25519._P - 2, _ed25519._P)
    ax = (x * z_inv) % _ed25519._P
    ay = (y * z_inv) % _ed25519._P
    encoded = ay | ((ax & 1) << 255)
    return encoded.to_bytes(32, "little")


def _rfc8032_sign(seed: bytes, message: bytes) -> tuple[bytes, bytes]:
    digest = hashlib.sha512(seed).digest()
    a = int.from_bytes(digest[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = digest[32:]
    pub = _encode_point(_ed25519._scalar_mult(a, _ed25519._BASE_POINT))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ed25519._L
    r_enc = _encode_point(_ed25519._scalar_mult(r, _ed25519._BASE_POINT))
    k = (
        int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little")
        % _ed25519._L
    )
    s = (r + k * a) % _ed25519._L
    return pub, r_enc + s.to_bytes(32, "little")


def _configure_boundary_binary() -> Path:
    raw = os.environ.get("KEW_BOUNDARY_BIN")
    if raw:
        path = Path(raw).resolve()
    else:
        target_dir = Path(
            os.environ.get("CARGO_TARGET_DIR", REPO_ROOT / "crates" / "kew-boundary" / "target")
        )
        path = target_dir / "release" / "kew-boundary"
    if not path.is_file():
        raise SystemExit(f"kew-boundary binary not found at {path}")
    preflight_tools(required=("git",))
    TOOL_PATHS["kew-boundary"] = str(path)
    return path


@settings(max_examples=25, deadline=None)
@given(
    seed=st.binary(min_size=32, max_size=32),
    message=st.binary(min_size=0, max_size=256),
)
def _check_ed25519_parity(seed: bytes, message: bytes) -> None:
    pub, sig = _rfc8032_sign(seed, message)
    py_ok = _ed25519.verify_ed25519(pub, message, sig)
    rs_ok = verify_ed25519_via_boundary(pub, message, sig)
    assert py_ok is True
    assert rs_ok is True

    tampered = message + b"\x00"
    assert _ed25519.verify_ed25519(pub, tampered, sig) is False
    assert verify_ed25519_via_boundary(pub, tampered, sig) is False


@settings(max_examples=20, deadline=None)
@given(
    seed=st.binary(min_size=32, max_size=32),
    payload_text=st.text(min_size=0, max_size=60),
    offset_minutes=st.integers(min_value=-720, max_value=720),
    micros=st.integers(min_value=0, max_value=999_999),
)
def _check_receipt_parity(
    seed: bytes, payload_text: str, offset_minutes: int, micros: int
) -> None:
    tz = timezone(timedelta(minutes=offset_minutes))
    created = datetime(2026, 12, 22, 12, 34, 56, micros, tzinfo=tz)
    key_id = "kew-parity-key"

    proof_unsigned = ProofReceipt(
        kind="formal",
        prover="lean4",
        prover_version="4.18.0",
        toolchain_image_digest="sha256:" + "a" * 64,
        target_repo="thossullivan/kew",
        target_commit_sha="b" * 40,
        evaluated_tree_sha256="c" * 64,
        spec_tree_sha256="d" * 64,
        checks_executed=3,
        sorry_count=0,
        admit_count=0,
        unapproved_axioms=(),
        unsafe_or_partial_count=0,
        failed_checks=0,
        artifacts=(
            ProofArtifactRef(
                name=f"cert-{payload_text[:12]}" or "cert",
                kind="certificate",
                sha256="e" * 64,
                path="proofs/out.olean",
            ),
        ),
        created_at_utc=created,
        verifier_key_id=key_id,
    )
    proof_bytes = canonical_proof_receipt_signing_bytes(proof_unsigned)
    pub, sig = _rfc8032_sign(seed, proof_bytes)
    proof_signed = proof_unsigned.model_copy(update={"signature_hex": sig.hex()})
    assert verify_proof_receipt_signature(proof_signed, verifying_key_hex=pub.hex())
    rs_proof = verify_receipt_via_boundary(
        "proof",
        proof_signed.model_dump_json().encode("utf-8"),
        pub.hex(),
        key_id=key_id,
    )
    assert rs_proof is not None and rs_proof["ok"] is True, rs_proof
    assert rs_proof["canonical_sha256"] == hashlib.sha256(proof_bytes).hexdigest()

    sec_unsigned = SecurityReceipt(
        target_repo="thossullivan/kew",
        evaluated_tree_sha256="1" * 64,
        target_commit_sha="2" * 40,
        policy_bundle_sha256="3" * 64,
        campaign_pack_id=f"pack-{payload_text[:12]}" or "pack",
        campaign_sha256="4" * 64,
        suites_run=("seam_contracts", "gitleaks_hygiene"),
        attacks_executed=12,
        reproduced_escapes=0,
        unlogged_blocks=0,
        severity_counts=SeverityCounts(p0=0, p1=0, p2=1),
        created_at_utc=created,
        verifier_key_id=key_id,
    )
    sec_bytes = canonical_security_receipt_signing_bytes(sec_unsigned)
    pub2, sig2 = _rfc8032_sign(seed, sec_bytes)
    sec_signed = sec_unsigned.model_copy(update={"signature_hex": sig2.hex()})
    assert verify_security_receipt_signature(sec_signed, verifying_key_hex=pub2.hex())
    rs_sec = verify_receipt_via_boundary(
        "security",
        sec_signed.model_dump_json().encode("utf-8"),
        pub2.hex(),
        key_id=key_id,
    )
    assert rs_sec is not None and rs_sec["ok"] is True, rs_sec
    assert rs_sec["canonical_sha256"] == hashlib.sha256(sec_bytes).hexdigest()


@settings(max_examples=25, deadline=None)
@given(
    payloads=st.lists(st.text(min_size=0, max_size=80), min_size=1, max_size=6),
    upgrade_at=st.integers(min_value=0, max_value=6),
    break_link=st.booleans(),
)
def _check_audit_chain_parity(
    payloads: list[str], upgrade_at: int, break_link: bool
) -> None:
    rows: list[ChainRow] = []
    prev = GENESIS_PREV
    for idx, text in enumerate(payloads, start=1):
        fmt = CHAIN_FORMAT_ITEM_KEYS if idx > upgrade_at else CHAIN_FORMAT_LEGACY
        row_prev = "f" * 64 if (break_link and idx == len(payloads)) else prev
        row = ChainRow(
            id=idx,
            timestamp=datetime(2026, 12, 22, 0, 0, idx, tzinfo=UTC).isoformat(),
            event="dispatch.event",
            run_id=f"run-{idx}",
            issue_num=idx,
            repo="thossullivan/kew",
            actor_type="host",
            actor_id="kew",
            endpoint=None,
            policy_hash="a" * 64,
            payload=json.dumps({"note": text}),
            prev_hash=row_prev,
            item_id=f"item-{idx}" if fmt == CHAIN_FORMAT_ITEM_KEYS else None,
            dedup_key=None,
            chain_format=fmt,
        )
        rows.append(row)
        prev = entry_hash(row)

    py_res = verify_chain(rows)
    rs_res = verify_audit_chain_via_boundary(rows)
    assert rs_res == {
        "ok": py_res.ok,
        "broken_at_id": py_res.broken_at_id,
        "head_hash": py_res.head_hash,
        "count": py_res.count,
    }, (py_res, rs_res)


def _check_tree_hash_parity() -> None:
    excludes = (".kew/security-receipt.json",)
    py_hash = compute_git_tree_sha256(REPO_ROOT, commit="HEAD", exclude_paths=excludes)
    rs_hash = tree_hash_via_boundary(REPO_ROOT, commit="HEAD", exclude_paths=excludes)
    assert rs_hash == py_hash, f"tree-hash mismatch: py={py_hash} rs={rs_hash}"


def main() -> int:
    binary = _configure_boundary_binary()
    version = subprocess.run(
        [str(binary), "--version"], capture_output=True, text=True, check=True
    ).stdout.strip()
    print(f"Checking Rust/Python parity against {version} ({binary})...")
    _check_ed25519_parity()
    _check_receipt_parity()
    _check_audit_chain_parity()
    _check_tree_hash_parity()
    print("✓ All Rust kew-boundary <-> Python differential parity checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
