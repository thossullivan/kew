"""Optional bridge to the constant-time Rust ``kew-boundary`` binary.

All invocations go through :mod:`kew.subprocess_utils` (executable allowlist).
When ``kew-boundary`` is not installed on ``PATH``, each helper returns ``None``
so Python callers fall back transparently without silent error suppression.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from kew.audit_chain import ChainRow
from kew.subprocess_utils import TOOL_PATHS, preflight_tools, run_bytes

_logger = logging.getLogger(__name__)
_BOUNDARY_TIMEOUT = 15.0


def _ensure_boundary_tool() -> bool:
    if "kew-boundary" in TOOL_PATHS:
        return True
    try:
        preflight_tools(required=())
    except (OSError, RuntimeError, ValueError) as exc:
        _logger.warning("kew-boundary preflight failed: %s", exc)
        return False
    return "kew-boundary" in TOOL_PATHS


def _invoke_boundary(
    args: list[str], *, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes] | None:
    if not _ensure_boundary_tool():
        return None
    try:
        return run_bytes(
            ["kew-boundary", *args],
            stdin=stdin,
            timeout=_BOUNDARY_TIMEOUT,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _logger.warning("kew-boundary invocation failed (%s): %s", args[0], exc)
        return None


def verify_ed25519_via_boundary(
    public_key: bytes, message: bytes, signature: bytes
) -> bool | None:
    """Verify an Ed25519 signature via ``kew-boundary`` when installed."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    proc = _invoke_boundary(
        [
            "verify-ed25519",
            "--pubkey-hex",
            public_key.hex(),
            "--sig-hex",
            signature.hex(),
        ],
        stdin=message,
    )
    if proc is None:
        return None
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    _logger.warning(
        "kew-boundary verify-ed25519 exited %d: %s",
        proc.returncode,
        proc.stderr.decode("utf-8", errors="replace").strip(),
    )
    return None


def verify_receipt_via_boundary(
    kind: Literal["proof", "security"],
    raw: bytes,
    pubkey_hex: str,
    *,
    key_id: str | None = None,
) -> dict[str, Any] | None:
    """Verify a proof or security receipt via ``kew-boundary`` when installed."""
    args = ["verify-receipt", "--kind", kind, "--pubkey-hex", pubkey_hex]
    if key_id is not None:
        args.extend(["--key-id", key_id])
    proc = _invoke_boundary(args, stdin=raw)
    if proc is None:
        return None
    if proc.returncode not in (0, 1):
        _logger.warning(
            "kew-boundary verify-receipt exited %d: %s",
            proc.returncode,
            proc.stderr.decode("utf-8", errors="replace").strip(),
        )
        return None
    try:
        parsed = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _logger.warning("kew-boundary verify-receipt returned invalid JSON: %s", exc)
        return None
    return parsed if isinstance(parsed, dict) else None


def verify_audit_chain_via_boundary(
    rows: Sequence[ChainRow],
) -> dict[str, Any] | None:
    """Verify an audit chain via ``kew-boundary`` when installed."""
    payload = json.dumps([asdict(r) for r in rows]).encode("utf-8")
    proc = _invoke_boundary(["verify-audit-chain"], stdin=payload)
    if proc is None:
        return None
    if proc.returncode not in (0, 1):
        _logger.warning(
            "kew-boundary verify-audit-chain exited %d: %s",
            proc.returncode,
            proc.stderr.decode("utf-8", errors="replace").strip(),
        )
        return None
    try:
        parsed = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _logger.warning(
            "kew-boundary verify-audit-chain returned invalid JSON: %s", exc
        )
        return None
    return parsed if isinstance(parsed, dict) else None


def tree_hash_via_boundary(
    repo_dir: Path,
    *,
    commit: str = "HEAD",
    exclude_paths: Sequence[str] = (),
) -> str | None:
    """Compute a git tree SHA-256 via ``kew-boundary`` when installed."""
    args = ["tree-hash", "--repo-dir", str(repo_dir), "--commit", commit]
    for path in exclude_paths:
        args.extend(["--exclude", path])
    proc = _invoke_boundary(args)
    if proc is None:
        return None
    if proc.returncode != 0:
        _logger.warning(
            "kew-boundary tree-hash exited %d: %s",
            proc.returncode,
            proc.stderr.decode("utf-8", errors="replace").strip(),
        )
        return None
    digest = proc.stdout.decode("utf-8", errors="replace").strip()
    return digest if len(digest) == 64 else None
