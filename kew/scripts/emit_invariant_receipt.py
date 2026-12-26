"""Emit a ``proof-receipt/0.1`` for kew's Tier-A Hypothesis invariant suites.

Usage, from ``kew/``:

    uv run python scripts/emit_invariant_receipt.py \\
        --out /tmp/proof/receipt.json --artifacts-dir /tmp/proof \\
        --signing-key-env KEW_PROOF_SEED --key-id hypothesis-ci-v1

The private key is read from the environment variable ``--signing-key-env``
names and is never an argument. Exits 0 when every invariant held, 1 when the
receipt was written and records failed checks, and 2 when no receipt was written.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kew.invariant_proof import (
    EmittedInvariantReceipt,
    InvariantProofRequest,
    emit_invariant_receipt,
)
from kew.proof_emission import EmitRefused


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prove kew's Tier-A Hypothesis invariants and emit a receipt.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="Where the receipt is written."
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        required=True,
        help="Directory the invariant log is written to and verified under.",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Directory holding tests/ (default: this checkout's kew/).",
    )
    parser.add_argument(
        "--target-repo", help="owner/name (default: read from the origin remote)."
    )
    parser.add_argument(
        "--toolchain-image-digest",
        help="Digest of the image the suites ran in (default: local:python-<version>).",
    )
    parser.add_argument(
        "--signing-key-env",
        help="Environment variable holding the 64-hex Ed25519 private seed.",
    )
    parser.add_argument("--key-id", help="verifier_key_id the signature is bound to.")
    return parser


def _report(emitted: EmittedInvariantReceipt) -> None:
    receipt = emitted.receipt
    print(
        f"Receipt: {emitted.out}\n"
        f"Log: {emitted.log_path}\n"
        f"Checks: {receipt.checks_executed} executed, {receipt.failed_checks} failed\n"
        f"Signed: {receipt.signature_hex is not None} "
        f"(key {receipt.verifier_key_id or 'none'}, "
        f"public key {emitted.public_key_hex or 'none'})\n"
        f"Receipt sha256: {emitted.receipt_sha256}"
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        emitted = emit_invariant_receipt(InvariantProofRequest(**vars(args)))
    except EmitRefused as exc:
        print(f"emit_invariant_receipt: {exc}", file=sys.stderr)
        return 2
    _report(emitted)
    return 1 if emitted.receipt.failed_checks else 0


if __name__ == "__main__":
    raise SystemExit(main())
