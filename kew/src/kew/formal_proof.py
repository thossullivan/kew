"""Kani harness results and signed formal receipts for kew-boundary."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kew.proof_emission import (
    EmitRefused,
    EmittedProofReceipt,
    export_commit,
    resolve_target,
    signing_seed,
    write_proof_log,
    write_proof_receipt,
)
from kew.proof_gate import build_proof_receipt
from kew.subprocess_utils import ensure_tool, run_bytes, strip_publication_credentials
from kew.work_dirs import work_tempdir

FORMAL_LOG_NAME = "formal-kani.log"
_VERSION = re.compile(r"Kani Rust Verifier\s+v?(\d+\.\d+\.\d+[-+.\w]*)(?:\s+.*)?")
_NAME = r"\w+(?:::\w+)*"
_CHECK = re.compile(rf"Checking harness\s+({_NAME})(?:\.\.\.)?")
_VERDICT = re.compile(r"VERIFICATION:\s*-\s*(SUCCESSFUL|FAILED)")
_COMPLETE = re.compile(
    r"Complete - (\d+) successfully verified harness(?:es)?, "
    r"(\d+) failures?, (\d+) total\.?"
)
_ANSI_COLOR = re.compile(r"\x1b\[[\d;]*m")


@dataclass(frozen=True)
class FormalProofRequest:
    """Run in the committed crate or attest a trusted recording of that run."""

    project_dir: Path
    out: Path
    artifacts_dir: Path
    kani_output: Path | None = None
    target_repo: str | None = None
    toolchain_image_digest: str | None = None
    signing_key_env: str | None = None
    key_id: str | None = None
    timeout_seconds: float = 3600.0


class KaniTally(BaseModel):
    """One check per distinct harness with a final verdict."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    checks_executed: int = Field(gt=0)
    failed_checks: int = Field(ge=0)
    harness_names: tuple[str, ...] = Field(strict=False)
    prover_version: str = Field(pattern=r"^\d+\.\d+\.\d+[-+.\w]*$")


_REPORT_LINE = re.compile(
    r"Kani\s+Rust\s+Verifier|Checking\s+harness|VERIFICATION\s*:|"
    r"Complete\s*-|^error(?:\[\w+\])?:|^fatal:",
    re.IGNORECASE,
)
_FAILED_DETAIL = re.compile(r"^Failed Checks:|^\*\*\s*[1-9]\d* of \d+ failed", re.I)


def _report_records(output: str) -> Iterator[str]:
    failure_pending = False
    for raw in output.splitlines():
        line = _ANSI_COLOR.sub("", raw).strip()
        if "\x00" in line or "\x1b" in line:
            raise EmitRefused("unexpected control character in Kani output")
        if _FAILED_DETAIL.match(line):
            failure_pending = True
        if failure_pending and (verdict := _VERDICT.fullmatch(line)):
            if verdict[1] != "FAILED":
                raise EmitRefused("Kani reported failed checks in a passing harness")
            failure_pending = False
        if _REPORT_LINE.search(line):
            yield line
    if failure_pending:
        raise EmitRefused("incomplete Kani failure report")


def _text_tally(output: str) -> KaniTally:
    records = _report_records(output)
    banner = _VERSION.fullmatch(next(records, ""))
    if not banner:
        raise EmitRefused("missing Kani version banner")
    names: list[str] = []
    failed = 0
    for line in records:
        if summary := _COMPLETE.fullmatch(line):
            expected = (len(names) - failed, failed, len(names))
            if tuple(map(int, summary.groups())) != expected or next(records, None):
                raise EmitRefused("conflicting Kani totals")
            break
        check = _CHECK.fullmatch(line)
        verdict = _VERDICT.fullmatch(next(records, ""))
        if not check or not verdict:
            raise EmitRefused("expected a Kani harness and its final verdict")
        names.append(check[1])
        failed += verdict[1] == "FAILED"
    return KaniTally(
        checks_executed=len(names),
        failed_checks=failed,
        harness_names=tuple(names),
        prover_version=banner[1],
    )


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise EmitRefused("duplicate Kani summary field")
    return fields


def parse_kani_output(output: str) -> KaniTally:
    """Parse a Kani text report or a JSON summary with the four tally fields."""
    try:
        tally = (
            KaniTally.model_validate(
                json.loads(output, object_pairs_hook=_unique_fields)
            )
            if output.lstrip().startswith("{")
            else _text_tally(output)
        )
    except (ValueError, RecursionError):
        raise EmitRefused("invalid Kani report or no harnesses executed") from None
    names = tally.harness_names
    if (
        len(names) != tally.checks_executed
        or len(set(names)) != len(names)
        or any(not re.fullmatch(_NAME, name) for name in names)
        or tally.failed_checks > len(names)
    ):
        raise EmitRefused("inconsistent Kani harness names or counts")
    return tally


_RUST_LITERAL = re.compile(
    r'//[^\n]*|/\*|(?:br|r|cr)(#*)".*?"\1|"(?:[^"\\]|\\.)*"'
    r"|'(?:[^'\\]|\\.)'",
    re.DOTALL,
)
_COMMENT_DELIMITER = re.compile(r"/\*|\*/")
_ESCAPE = re.compile(r"\b(?:unsafe\b|assume\b|(?:unimplemented|todo)\s*!)")


def _comment_end(source: str, start: int) -> int:
    depth = 1
    for token in _COMMENT_DELIMITER.finditer(source, start):
        depth += 1 if token[0] == "/*" else -1
        if depth == 0:
            return token.end()
    raise EmitRefused("unterminated Rust block comment")


def _rust_code(path: Path) -> str:
    source = path.read_text(encoding="utf-8")
    parts = []
    start = 0
    while token := _RUST_LITERAL.search(source, start):
        parts.append(source[start : token.start()])
        start = token.end()
        if token[0] == "/*":
            start = _comment_end(source, start)
    parts.append(source[start:])
    return " ".join(parts)


def gated_harnesses(path: Path) -> tuple[str, ...]:
    """List proof functions in the crate's cfg(kani) modules."""
    code = _rust_code(path)
    return tuple(
        f"{path.stem}::{module}::{name}"
        for module, body in re.findall(
            r"#\[cfg\(kani\)\]\s*mod\s+(\w+)\s*\{(.*?)^\}", code, re.S | re.M
        )
        for name in re.findall(
            r"#\[kani::proof\]\s*(?:#\[[^\]]+\]\s*)*fn\s+(\w+)\s*\(", body
        )
    )


def scan_harness_sources(src: Path) -> int:
    """Count Rust escape tokens throughout the crate, including helper functions."""
    if not src.is_dir() or src.is_symlink():
        raise EmitRefused("missing or unsafe Rust source directory")
    count = 0
    files = 0
    for path in src.rglob("*"):
        if path.is_symlink():
            raise EmitRefused("symlink in Rust sources")
        if path.suffix == ".rs":
            count += len(_ESCAPE.findall(_rust_code(path)))
            files += 1
    if not files:
        raise EmitRefused("no Rust sources to check")
    return count


def _run_kani(request: FormalProofRequest, crate: Path) -> tuple[str, int]:
    if ensure_tool("cargo") is None:
        raise EmitRefused("cargo is not installed")
    env = strip_publication_credentials()
    if request.signing_key_env:
        env.pop(request.signing_key_env, None)
    env["CARGO_TERM_COLOR"] = "never"
    env["CARGO_TARGET_DIR"] = str(crate / "target")
    try:
        proc = run_bytes(
            ["cargo", "kani", "--features", "sha2/force-soft"],
            cwd=crate,
            env=env,
            timeout=request.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        raise EmitRefused("cargo kani timed out") from None
    output = (proc.stdout + b"\n" + proc.stderr).decode("utf-8")
    if proc.returncode not in (0, 1):
        raise EmitRefused(
            f"cargo kani failed (exit {proc.returncode}). "
            "Check the Kani installation or provide --kani-output."
        )
    return output, proc.returncode


def _evidence(request: FormalProofRequest, crate: Path) -> tuple[str, KaniTally]:
    if request.kani_output is not None:
        output = request.kani_output.read_bytes().decode("utf-8")
        return output, parse_kani_output(output)
    expected = {
        name for path in (crate / "src").rglob("*.rs") for name in gated_harnesses(path)
    }
    output, code = _run_kani(request, crate)
    tally = parse_kani_output(output)
    if bool(code) != bool(tally.failed_checks):
        raise EmitRefused("cargo kani exit code disagrees with the verdicts")
    for name in expected:
        if not any(n == name or n.endswith("::" + name) for n in tally.harness_names):
            raise EmitRefused(f"cargo kani omitted {name}")
    return output, tally


def emit_kani_receipt(request: FormalProofRequest) -> EmittedProofReceipt:
    """Bind the report and the committed Rust sources to the same Git snapshot."""
    seed = signing_seed(request.signing_key_env, request.key_id)
    log_path = request.artifacts_dir.resolve() / FORMAL_LOG_NAME
    if request.out.resolve() == log_path:
        raise EmitRefused("the receipt and Kani log need different paths")
    target = resolve_target(request.project_dir, request.out, request.target_repo)
    try:
        with work_tempdir("kew-formal-proof-") as tmp:
            crate = export_commit(target, Path(tmp).resolve())
            manifest = crate / "Cargo.toml"
            if manifest.resolve() != manifest or not manifest.is_file():
                raise EmitRefused("missing or symlinked Cargo manifest at HEAD")
            unsafe = scan_harness_sources(crate / "src")
            output, tally = _evidence(request, crate)
    except (OSError, UnicodeError) as exc:
        raise EmitRefused(f"cannot read Kani evidence: {exc}") from None
    log = write_proof_log(log_path, output.encode("utf-8"))
    source = "recorded" if request.kani_output is not None else "local"
    try:
        receipt = build_proof_receipt(
            kind="formal",
            prover="kani",
            prover_version=tally.prover_version,
            toolchain_image_digest=request.toolchain_image_digest
            or f"{source}:kani-{tally.prover_version}",
            target_repo=target.repo,
            target_commit_sha=target.commit,
            evaluated_tree_sha256=target.tree_sha256,
            checks_executed=tally.checks_executed,
            failed_checks=tally.failed_checks,
            unsafe_or_partial_count=unsafe,
            artifacts=(log,),
        )
    except ValidationError as exc:
        raise EmitRefused("invalid formal receipt fields") from exc
    return write_proof_receipt(
        receipt, request.out, log_path, seed=seed, key_id=request.key_id
    )
