"""Optional bridge to the constant-time Rust ``kew-boundary`` binary.

All invocations go through :mod:`kew.subprocess_utils` (executable allowlist).
When ``kew-boundary`` is not installed on ``PATH``, each helper returns ``None``
so Python callers fall back transparently without silent error suppression.
"""

from __future__ import annotations

import base64
import json
import logging
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, NonNegativeInt, PositiveInt

from kew.subprocess_utils import TOOL_PATHS, preflight_tools, run_bytes

if TYPE_CHECKING:
    from kew.audit_chain import ChainResult, ChainRow
    from kew.model_eol_snapshot import RegistryRow

_logger = logging.getLogger(__name__)
_BOUNDARY_TIMEOUT = 15.0


def _ensure_boundary_tool() -> bool:
    if "kew-boundary" in TOOL_PATHS:
        return True
    if shutil.which("kew-boundary") is None:
        return False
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


def boundary_status() -> dict[str, Any]:
    """Report whether the constant-time Rust ``kew-boundary`` verifier is active."""
    if not _ensure_boundary_tool():
        return {"backend": "python", "path": None, "version": None}
    path = TOOL_PATHS.get("kew-boundary")
    proc = _invoke_boundary(["--version"])
    version: str | None = None
    if proc is not None and proc.returncode == 0:
        version = proc.stdout.decode("utf-8", errors="replace").strip() or None
    return {"backend": "rust", "path": path, "version": version}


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


def verify_audit_chain_preferred(rows: Sequence[ChainRow]) -> ChainResult:
    """Verify *rows* via ``kew-boundary`` when available, else pure Python."""
    from kew.audit_chain import ChainResult, verify_chain

    boundary = verify_audit_chain_via_boundary(rows)
    if boundary is not None and isinstance(boundary.get("ok"), bool):
        broken_raw = boundary.get("broken_at_id")
        head_raw = boundary.get("head_hash")
        count_raw = boundary.get("count")
        return ChainResult(
            ok=boundary["ok"],
            broken_at_id=int(broken_raw) if isinstance(broken_raw, int) else None,
            head_hash=str(head_raw) if isinstance(head_raw, str) else None,
            count=int(count_raw) if isinstance(count_raw, int) else len(rows),
        )
    return verify_chain(list(rows))


def _decode_eol_rows(raw: bytes, payload: Any) -> tuple[RegistryRow, ...]:
    """Require one sorted row per input id or alias before trusting the response."""
    from pydantic import TypeAdapter

    from kew.model_eol_snapshot import RegistryRow

    rows = TypeAdapter(tuple[RegistryRow, ...]).validate_json(raw, strict=True)
    names = sorted(
        name
        for model in payload["models"]
        for name in (model["id"], *model.get("aliases", ()))
    )
    if [row.id for row in rows] != names or len(set(names)) != len(names):
        raise ValueError("unexpected model ids or aliases")
    statuses = {"ok", "watch", "scheduled", "retiring", "retired"}
    if any(row.status not in statuses for row in rows):
        raise ValueError("invalid lifecycle status")
    return rows


def eval_eol_feed_via_boundary(
    payload: Any,
    *,
    via: str | None = None,
    days: int = 90,
    now_utc: datetime | None = None,
    require_https_evidence: bool = True,
) -> tuple[RegistryRow, ...] | None:
    """Return evaluated rows, raise FeedError on rejection, or signal fallback."""
    from kew.model_eol_feed import FeedError

    args = ["eval-eol-feed", "--days", str(days)]
    if via is not None:
        args.extend(["--via", via])
    if now_utc is not None:
        args.extend(["--now", now_utc.astimezone(UTC).isoformat()])
    if not require_https_evidence:
        args.append("--allow-http-evidence")
    try:
        data = json.dumps(payload, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        _logger.warning("kew-boundary eval-eol-feed input encoding failed: %s", exc)
        return None
    proc = _invoke_boundary(args, stdin=data)
    if proc is None:
        return None
    if proc.returncode == 1:
        raise FeedError(proc.stderr.decode(errors="replace").strip() or "invalid feed")
    if proc.returncode != 0:
        _logger.warning(
            "kew-boundary eval-eol-feed exited %d: %s",
            proc.returncode,
            proc.stderr.decode(errors="replace").strip(),
        )
        return None
    try:
        return _decode_eol_rows(proc.stdout, payload)
    except (ValueError, TypeError, KeyError) as exc:
        _logger.warning("kew-boundary eval-eol-feed returned invalid rows: %s", exc)
        return None


_ShapeName = Literal[
    "anthropic_key_shape",
    "openrouter_key_shape",
    "github_token_shape",
    "openai_key_shape",
]


class _Hit(BaseModel, extra="forbid"):
    source: NonNegativeInt
    encoding: Literal[
        "value_raw", "value_hex", "value_base64", "value_base64url", "value_percent"
    ]
    count: PositiveInt


class _Span(BaseModel, extra="forbid"):
    class_name: _ShapeName
    start: NonNegativeInt
    end: PositiveInt


class _ObjectMatches(BaseModel, extra="forbid"):
    object_type: Literal["blob", "tree", "commit"]
    hits: list[_Hit]
    shapes: list[_Span]
    counts: dict[_ShapeName, PositiveInt]

    def check(self, kind: str, size: int, sources: int) -> None:
        if self.object_type != kind:
            raise ValueError("mismatched object type")
        misplaced = self.counts if kind == "blob" else self.shapes
        if misplaced:
            raise ValueError("misplaced shape results")
        if any(hit.source >= sources for hit in self.hits):
            raise ValueError("unknown source")
        if any(not span.start < span.end <= size for span in self.shapes):
            raise ValueError("invalid shape span")


class ScanReport(BaseModel, extra="forbid"):
    """One result per input object in request order, with no matched text."""

    objects: list[_ObjectMatches]
    overflow: Literal["key_shape_overflow", "key_shape_settle_overflow"] | None


def _scan_value(name: str, value: str) -> dict[str, str]:
    from kew.credential_redaction import _normalized_view

    record = {"name": name, "value": value}
    if not value.isascii():
        normalized = _normalized_view(value).text
        if normalized != value:
            record["block_value"] = normalized
    return record


def scan_bytes_via_boundary(
    values: Sequence[tuple[str, str]],
    objects: Sequence[tuple[str, bytes]],
    *,
    timeout: float = _BOUNDARY_TIMEOUT,
) -> ScanReport | None:
    """Send one batch over stdin. Any unavailable or invalid result needs Python."""
    if not _ensure_boundary_tool():
        return None
    payload = {
        "values": [_scan_value(name, value) for name, value in values],
        "objects": [
            {"object_type": kind, "content_b64": base64.b64encode(raw).decode("ascii")}
            for kind, raw in objects
        ],
    }
    try:
        proc = run_bytes(
            ["kew-boundary", "scan-bytes"],
            stdin=json.dumps(payload, separators=(",", ":")).encode(),
            env={},
            timeout=min(timeout, _BOUNDARY_TIMEOUT),
        )
        if proc.returncode != 0:
            _logger.warning("kew-boundary scan-bytes exited %d", proc.returncode)
            return None
        report = ScanReport.model_validate_json(proc.stdout, strict=True)
        for result, (kind, raw) in zip(report.objects, objects, strict=True):
            result.check(kind, len(raw), len(values))
        return report
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _logger.warning("kew-boundary scan-bytes failed (%s)", type(exc).__name__)
        return None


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
