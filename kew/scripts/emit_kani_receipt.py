"""Emit a proof-receipt/0.1 for the Kani harnesses in kew-boundary."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kew.formal_proof import FormalProofRequest, emit_kani_receipt
from kew.proof_emission import EmitRefused


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--out", type=Path, required=True, help="Receipt path.")
    parser.add_argument(
        "--artifacts-dir", type=Path, required=True, help="Log directory."
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "crates" / "kew-boundary",
        help="Rust crate directory (defaults to crates/kew-boundary).",
    )
    parser.add_argument(
        "--kani-output",
        type=Path,
        help="Read a trusted Kani report for HEAD instead of running cargo kani.",
    )
    parser.add_argument("--target-repo", help="owner/name (defaults to origin).")
    parser.add_argument("--toolchain-image-digest", help="Prover image digest.")
    parser.add_argument(
        "--signing-key-env", help="Environment variable with the 64-hex Ed25519 seed."
    )
    parser.add_argument("--key-id", help="Verifier key ID for the signature.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        emitted = emit_kani_receipt(FormalProofRequest(**vars(args)))
    except EmitRefused as exc:
        print(f"emit_kani_receipt: {exc}", file=sys.stderr)
        return 2
    receipt = emitted.receipt
    print(
        f"Receipt: {emitted.out}\n"
        f"Log: {emitted.log_path}\n"
        f"Checks: {receipt.checks_executed} executed, {receipt.failed_checks} failed\n"
        f"Unsafe or partial: {receipt.unsafe_or_partial_count}\n"
        f"Signed: {receipt.signature_hex is not None} "
        f"(key {receipt.verifier_key_id or 'none'}, "
        f"public key {emitted.public_key_hex or 'none'})\n"
        f"Receipt sha256: {emitted.receipt_sha256}"
    )
    return int(bool(receipt.failed_checks or receipt.unsafe_or_partial_count))


if __name__ == "__main__":
    raise SystemExit(main())
