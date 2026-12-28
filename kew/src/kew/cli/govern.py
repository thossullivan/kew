"""`kew govern` command group: standalone governance primitives for any orchestrator.

Exposes kew's risk-tier classification, test/invariant/formal-spec integrity
analysis, offline proof-receipt emission and verification, counterfactual
shadow policy evaluation, credential-safe publication of untrusted workspaces,
and offline review of a branch or pull request without requiring ``kew run`` or
``kew epic`` to have orchestrated the coding loop.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
import subprocess
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, cast, get_args

import typer
from pydantic import ValidationError

from kew import cli as _c
from kew._boundary import boundary_status
from kew.cli._apps import govern_app
from kew.command_outcome import (
    COULD_NOT_RUN_EXIT_CODE,
    FINDINGS_EXIT_CODE,
    SUCCESS_EXIT_CODE,
)
from kew.config import DispatchConfig, ProofGateConfig, project_root
from kew.govern_publish import (
    CouldNotPublish,
    PublishReport,
    PublishRequest,
    RecordFailed,
    open_publish_ledger,
    publish_workspace,
    record_publish,
)
from kew.govern_review import (
    DEFAULT_CANDIDATE_ID,
    READY,
    CouldNotReview,
    ReviewReport,
    ReviewRequest,
    record_review,
    review_range,
)
from kew.progress import _error
from kew.proof_emission import (
    EmitRefused,
    check_key_id,
    create_signing_key,
    receipt_exclusion,
    signing_seed,
    write_atomic,
)
from kew.proof_gate import (
    MAX_RECEIPT_BYTES,
    ArtifactKind,
    ArtifactRefused,
    ProofArtifactRef,
    ProofGateVerdict,
    ProofKind,
    ProofReceipt,
    ProverName,
    artifact_ref_for_file,
    build_proof_receipt,
    evaluate_proof_gate_bytes,
    proof_receipt_bytes,
    proof_signing_public_key_hex,
    sign_proof_receipt,
)
from kew.risk_tier import classify_change, evaluate_proof_bundle
from kew.security_gate import compute_git_tree_sha256
from kew.shadow import (
    append_shadow_observation,
    evaluate_policy_shadow,
    shadow_journal_path,
)
from kew.standing_merge import StandingMergeDecision, evaluate_standing_merge
from kew.subprocess_utils import preflight_tools, run
from kew.test_integrity import build_report

_logger = logging.getLogger(__name__)


def _git_output(repo_dir: Path, args: list[str]) -> str:
    try:
        preflight_tools(required=("git",))
        proc = run(
            ["git", "-C", str(repo_dir), *args],
            check=False,
            timeout=30,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git command failed: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(detail or f"git exited {proc.returncode}")
    return proc.stdout


def _read_branch_diff(
    repo_dir: Path, base: str, head: str
) -> tuple[list[str], str, str]:
    rev_range = f"{base}...{head}"
    names_raw = _git_output(repo_dir, ["diff", "--name-only", rev_range])
    paths = [line.strip() for line in names_raw.splitlines() if line.strip()]
    diff_text = _git_output(repo_dir, ["diff", rev_range])
    head_sha = _git_output(repo_dir, ["rev-parse", head]).strip()
    return paths, diff_text, head_sha


def _parse_satisfied(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def _repo_config_path(repo_dir: Path) -> Path | None:
    candidate = repo_dir.resolve() / "kew.toml"
    return candidate if candidate.is_file() else None


def _safe_load_config(repo_dir: Path) -> DispatchConfig:
    try:
        return _c.load_config(_repo_config_path(repo_dir))
    except SystemExit as exc:
        _logger.warning(
            "govern: using default DispatchConfig because kew.toml was unavailable "
            "(exit %s)",
            exc.code,
        )
        return DispatchConfig()


def _resolve_logging_dir(repo_dir: Path, raw_dir: str) -> Path:
    configured = Path(raw_dir)
    if configured.is_absolute():
        return configured
    if _repo_config_path(repo_dir) is not None:
        return repo_dir.resolve() / configured
    return configured


@govern_app.command("classify")
def govern_classify(
    base: Annotated[
        str,
        typer.Option("--base", help="Base git ref for the merge-base diff."),
    ] = "main",
    head: Annotated[
        str,
        typer.Option("--head", help="Candidate git ref to classify."),
    ] = "HEAD",
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Repository directory to inspect."),
    ] = Path("."),
    satisfied: Annotated[
        str,
        typer.Option(
            "--satisfied",
            help="Comma-separated proof names already verified for this head.",
        ),
    ] = "",
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Classify a branch's risk tier, integrity flags, and proof-bundle eligibility."""
    root = repo_dir.resolve()
    config = _safe_load_config(root)
    try:
        paths, diff_text, head_sha = _read_branch_diff(root, base, head)
    except RuntimeError as exc:
        _error(f"kew govern classify: {exc}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None

    integrity = build_report(diff_text)
    classification = classify_change(
        paths,
        integrity_flags=integrity.flags,
        policy_tiers=config.policy.tiers,
        extra_gate_paths=config.epic.merge_gate_paths,
    )
    verdict = evaluate_proof_bundle(
        classification,
        satisfied_proofs=_parse_satisfied(satisfied),
        policy_tiers=config.policy.tiers,
    )
    payload = {
        "schema": 1,
        "base": base,
        "head": head,
        "head_sha": head_sha,
        "touched_paths": list(classification.touched_paths),
        "integrity_flags": list(integrity.flags),
        "tier": verdict.tier,
        "merge_mode": verdict.merge_mode,
        "required_proofs": list(verdict.required_proofs),
        "satisfied_proofs": list(verdict.satisfied_proofs),
        "missing_proofs": list(verdict.missing_proofs),
        "escalation_reasons": list(verdict.escalation_reasons),
        "eligible_for_auto_merge": verdict.eligible_for_auto_merge,
        "verifier_backend": boundary_status()["backend"],
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(
            f"Tier: {verdict.tier} ({verdict.merge_mode})\n"
            f"Head: {head_sha[:12]} ({len(paths)} files)\n"
            f"Integrity flags: {', '.join(integrity.flags) or 'none'}\n"
            f"Missing proofs: {', '.join(verdict.missing_proofs) or 'none'}\n"
            f"Auto-merge eligible: {verdict.eligible_for_auto_merge}"
        )
    if not verdict.eligible_for_auto_merge:
        raise typer.Exit(FINDINGS_EXIT_CODE)
    raise typer.Exit(SUCCESS_EXIT_CODE)


def _verifier_label() -> str:
    info = boundary_status()
    return str(info["version"] or info["backend"])


def _resolve_tree_sha(
    *,
    tree_sha: str | None,
    require_tree_match: bool,
    repo_dir: Path,
    receipt_rel: str,
) -> str | None:
    if tree_sha is not None:
        return tree_sha
    if not require_tree_match:
        return None
    preflight_tools(required=("git",))
    return compute_git_tree_sha256(
        repo_dir, commit="HEAD", exclude_paths=(receipt_rel,)
    )


_PUBKEY_HEX_RE = re.compile(r"[0-9a-f]{64}")
_STANDALONE_KEY_ID = "standalone"
_STANDALONE_RECEIPT_NAME = "proof-receipt.json"


def _configured_gate(root: Path) -> ProofGateConfig | None:
    return _c.load_config(_repo_config_path(root)).verify.proof_gate


def _read_receipt(path: Path) -> bytes | None:
    """The receipt's bytes, cut one past the size limit so the gate refuses it."""
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        return handle.read(MAX_RECEIPT_BYTES + 1)


def _receipt_key_id(raw: bytes | None) -> str:
    if raw is not None and len(raw) <= MAX_RECEIPT_BYTES:
        with suppress(ValidationError):
            key_id = ProofReceipt.model_validate_json(raw).verifier_key_id
            if key_id and key_id.strip():
                return key_id
    return _STANDALONE_KEY_ID


def _gate_from_config(
    root: Path, receipt: Path | None, key_id: str | None
) -> tuple[ProofGateConfig, bytes | None]:
    if key_id is not None:
        raise EmitRefused("--key-id only applies together with --pubkey-hex")
    gate = _configured_gate(root)
    if gate is None:
        raise EmitRefused(
            "[verify.proof_gate] is not configured in kew.toml; pass --receipt and "
            "--pubkey-hex to verify without it."
        )
    target = receipt.resolve() if receipt is not None else root / gate.receipt_path
    return gate, _read_receipt(target)


def _gate_from_pubkey(
    root: Path,
    receipt: Path | None,
    pubkey_hex: str,
    key_id: str | None,
    *,
    match_tree: bool,
    check_artifacts: bool,
) -> tuple[ProofGateConfig, bytes | None]:
    clean_key = pubkey_hex.strip().lower()
    if not _PUBKEY_HEX_RE.fullmatch(clean_key):
        raise EmitRefused("--pubkey-hex must be a 64-hex Ed25519 public key")
    if key_id is not None:
        check_key_id(key_id)
    if receipt is None:
        configured = _configured_gate(root)
        if configured is None:
            raise EmitRefused(
                "--pubkey-hex needs --receipt when [verify.proof_gate] is not "
                "configured in kew.toml"
            )
        receipt = root / configured.receipt_path
    raw = _read_receipt(receipt)
    gate = ProofGateConfig(
        receipt_path=_STANDALONE_RECEIPT_NAME,
        require_signature=True,
        verifying_keys={key_id or _receipt_key_id(raw): clean_key},
        require_tree_match=match_tree,
        require_artifacts_present=check_artifacts,
    )
    return gate, raw


def verify_receipt(
    root: Path,
    receipt: Path | None,
    *,
    tree_sha: str | None = None,
    artifacts_dir: Path | None = None,
    pubkey_hex: str | None = None,
    key_id: str | None = None,
) -> ProofGateVerdict:
    """Verify a receipt offline against ``pubkey_hex``, or ``verify.proof_gate``.

    Reads files and writes nothing. Raises :class:`EmitRefused` for arguments
    that cannot be used and ``RuntimeError`` when the tree cannot be hashed.
    """
    if pubkey_hex is None:
        gate, raw = _gate_from_config(root, receipt, key_id)
    else:
        gate, raw = _gate_from_pubkey(
            root,
            receipt,
            pubkey_hex,
            key_id,
            match_tree=tree_sha is not None,
            check_artifacts=artifacts_dir is not None,
        )
    expected_tree = _resolve_tree_sha(
        tree_sha=tree_sha,
        require_tree_match=gate.require_tree_match,
        repo_dir=root,
        receipt_rel=gate.receipt_path,
    )
    if artifacts_dir is None and gate.require_artifacts_present:
        artifacts_dir = root
    return evaluate_proof_gate_bytes(
        raw,
        gate,
        expected_tree_sha256=expected_tree,
        artifacts_root=artifacts_dir.resolve() if artifacts_dir else None,
    )


@govern_app.command("verify-receipt", hidden=True)
@govern_app.command("verify")
def govern_verify(
    receipt: Annotated[
        Path | None,
        typer.Option(
            "--receipt",
            help=(
                "Path to a proof-receipt/0.1 JSON file "
                "(defaults to verify.proof_gate.receipt_path)."
            ),
        ),
    ] = None,
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Repository directory for tree-hash binding."),
    ] = Path("."),
    tree_sha: Annotated[
        str | None,
        typer.Option("--tree-sha", help="Explicit expected 64-hex tree sha256."),
    ] = None,
    artifacts_dir: Annotated[
        Path | None,
        typer.Option(
            "--artifacts-dir",
            help=(
                "Directory the receipt's artifact paths resolve under; each must "
                "match its sha256 (defaults to --repo-dir when "
                "require_artifacts_present is set)."
            ),
        ),
    ] = None,
    pubkey_hex: Annotated[
        str | None,
        typer.Option(
            "--pubkey-hex",
            help=(
                "Verify against this 64-hex Ed25519 public key instead of "
                "verify.proof_gate; the tree and artifacts are then checked only "
                "with --tree-sha and --artifacts-dir."
            ),
        ),
    ] = None,
    key_id: Annotated[
        str | None,
        typer.Option(
            "--key-id",
            help=(
                "verifier_key_id that --pubkey-hex belongs to "
                "(defaults to the one the receipt names)."
            ),
        ),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Verify an offline proof-receipt/0.1 against verify.proof_gate or --pubkey-hex."""
    try:
        verdict = verify_receipt(
            repo_dir.resolve(),
            receipt,
            tree_sha=tree_sha,
            artifacts_dir=artifacts_dir,
            pubkey_hex=pubkey_hex,
            key_id=key_id,
        )
    except (EmitRefused, RuntimeError) as exc:
        _error(f"kew govern verify: {exc}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None
    _print_proof_verdict(verdict, json_output=json_output)
    raise typer.Exit(SUCCESS_EXIT_CODE if verdict.passed else FINDINGS_EXIT_CODE)


def _print_proof_verdict(verdict: ProofGateVerdict, *, json_output: bool) -> None:
    if json_output:
        typer.echo(verdict.model_dump_json(indent=2))
        return
    status = "PASS" if verdict.passed else "FAIL"
    reasons = ", ".join(verdict.reasons) or "clean"
    typer.echo(
        f"Proof gate: {status} ({verdict.prover or 'unknown'}: {reasons}) "
        f"[verifier={_verifier_label()}]"
    )
    for failure in verdict.artifact_failures:
        typer.echo(f"Artifact refused: {_printable(failure)}")


def _print_generated_key(payload: dict[str, object]) -> None:
    key_id = str(payload["key_id"])
    seed_path = str(payload["seed_path"])
    typer.echo(
        f"Key id: {key_id}\n"
        f"Public key: {payload['public_key_hex']}\n"
        f"Private seed: {_printable(seed_path)} (mode 0600; keep it out of git)\n"
        "\n"
        "Trust the key in kew.toml, next to a [verify.proof_gate] receipt_path:\n"
        "\n"
        "[verify.proof_gate.verifying_keys]\n"
        f'{json.dumps(key_id, ensure_ascii=False)} = "{payload["public_key_hex"]}"\n'
        "\n"
        "Sign with kew govern emit-receipt --signing-key-env KEW_PROOF_SEED "
        f"--key-id {shlex.quote(key_id)} after:\n"
        "\n"
        f'export KEW_PROOF_SEED="$(cat {shlex.quote(seed_path)})"'
    )


@govern_app.command("keygen")
def govern_keygen(
    seed_out: Annotated[
        Path,
        typer.Option(
            "--seed-out",
            help="File the 64-hex Ed25519 private seed is written to, mode 0600.",
        ),
    ],
    key_id: Annotated[
        str,
        typer.Option("--key-id", help="verifier_key_id to publish the key under."),
    ] = "ci-verifier",
    force: Annotated[
        bool,
        typer.Option("--force", help="Replace an existing regular file at --seed-out."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Generate an Ed25519 key for signing receipts; only the public half is printed."""
    target = seed_out.absolute()
    try:
        check_key_id(key_id)
        public_key_hex = create_signing_key(target, force=force)
    except EmitRefused as exc:
        _error(f"kew govern keygen: {_printable(str(exc))}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None
    payload: dict[str, object] = {
        "schema": 1,
        "key_id": key_id,
        "public_key_hex": public_key_hex,
        "seed_path": str(target),
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        _print_generated_key(payload)
    raise typer.Exit(SUCCESS_EXIT_CODE)


_ARTIFACT_KINDS: tuple[str, ...] = get_args(ArtifactKind)


@dataclass(frozen=True)
class _EmitRequest:
    """Everything ``kew govern emit-receipt`` needs to build one receipt."""

    root: Path
    ref: str
    kind: ProofKind
    prover: ProverName
    prover_version: str
    toolchain_image_digest: str
    target_repo: str
    checks_executed: int
    failed_checks: int
    artifact_specs: tuple[str, ...]
    artifacts_root: Path
    output: Path | None


def _parse_artifact(root: Path, spec: str) -> ProofArtifactRef:
    kind, sep, relpath = spec.partition(":")
    if not sep or kind not in _ARTIFACT_KINDS or not relpath:
        raise EmitRefused(
            f"--artifact {spec!r} must be kind:relpath with kind one of "
            f"{', '.join(_ARTIFACT_KINDS)}"
        )
    try:
        return artifact_ref_for_file(root, cast(ArtifactKind, kind), relpath)
    except ArtifactRefused as exc:
        raise EmitRefused(f"--artifact {spec!r} refused: {exc.reason}") from None


def _evaluated_commit(request: _EmitRequest) -> tuple[str, str]:
    gate = _safe_load_config(request.root).verify.proof_gate
    excluded = receipt_exclusion(gate, request.root, request.output)
    try:
        commit = _git_output(
            request.root, ["rev-parse", "--verify", f"{request.ref}^{{commit}}"]
        ).strip()
        tree = compute_git_tree_sha256(
            request.root, commit=commit, exclude_paths=excluded
        )
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise EmitRefused(f"cannot hash {request.ref}: {exc}") from None
    return commit, tree


def _build_receipt(request: _EmitRequest) -> ProofReceipt:
    artifacts = [
        _parse_artifact(request.artifacts_root, spec) for spec in request.artifact_specs
    ]
    commit, tree = _evaluated_commit(request)
    try:
        return build_proof_receipt(
            kind=request.kind,
            prover=request.prover,
            prover_version=request.prover_version,
            toolchain_image_digest=request.toolchain_image_digest,
            target_repo=request.target_repo,
            evaluated_tree_sha256=tree,
            target_commit_sha=commit,
            checks_executed=request.checks_executed,
            failed_checks=request.failed_checks,
            artifacts=artifacts,
        )
    except ValidationError as exc:
        fields = ", ".join(str(err["loc"][0]) for err in exc.errors() if err["loc"])
        raise EmitRefused(f"invalid receipt fields: {fields}") from None


def _emit_payload(
    receipt: ProofReceipt, raw: bytes, *, output: Path | None, seed: bytes | None
) -> dict[str, object]:
    return {
        "schema": 1,
        "output": str(output) if output is not None else None,
        "signed": receipt.signature_hex is not None,
        "verifier_key_id": receipt.verifier_key_id,
        "public_key_hex": proof_signing_public_key_hex(seed) if seed else None,
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        "receipt": json.loads(raw),
    }


def _print_emitted(
    payload: dict[str, object], raw: bytes, *, json_output: bool
) -> None:
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    elif payload["output"] is None:
        typer.echo(raw.decode("utf-8").rstrip("\n"))
    else:
        typer.echo(
            f"Receipt: {payload['output']}\n"
            f"Signed: {payload['signed']} "
            f"(key {payload['verifier_key_id'] or 'none'}, "
            f"public key {payload['public_key_hex'] or 'none'})\n"
            f"Receipt sha256: {payload['receipt_sha256']}"
        )


@govern_app.command("emit-receipt")
def govern_emit_receipt(
    kind: Annotated[
        ProofKind,
        typer.Option("--kind", help="What the proof establishes."),
    ],
    prover: Annotated[
        ProverName,
        typer.Option("--prover", help="Prover or test runner that produced it."),
    ],
    prover_version: Annotated[
        str,
        typer.Option("--prover-version", help="Version of the prover."),
    ],
    toolchain_image_digest: Annotated[
        str,
        typer.Option(
            "--toolchain-image-digest",
            help="Digest of the container image the prover ran in.",
        ),
    ],
    target_repo: Annotated[
        str,
        typer.Option("--target-repo", help="owner/name of the proven repository."),
    ],
    checks_executed: Annotated[
        int,
        typer.Option("--checks-executed", min=0, help="Checks the prover ran."),
    ],
    failed_checks: Annotated[
        int,
        typer.Option("--failed-checks", min=0, help="Checks that failed."),
    ] = 0,
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Repository whose tree the receipt binds."),
    ] = Path("."),
    ref: Annotated[
        str,
        typer.Option("--ref", help="Commit the receipt binds."),
    ] = "HEAD",
    artifact: Annotated[
        list[str] | None,
        typer.Option(
            "--artifact",
            help=(
                "kind:relpath of a video, screenshot, trace, log or certificate "
                "under --artifacts-dir; repeatable."
            ),
        ),
    ] = None,
    artifacts_dir: Annotated[
        Path | None,
        typer.Option(
            "--artifacts-dir",
            help="Directory --artifact paths resolve under (defaults to --repo-dir).",
        ),
    ] = None,
    signing_key_env: Annotated[
        str | None,
        typer.Option(
            "--signing-key-env",
            help="Environment variable holding the 64-hex Ed25519 private seed.",
        ),
    ] = None,
    key_id: Annotated[
        str | None,
        typer.Option("--key-id", help="verifier_key_id the signature is bound to."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Write the receipt here instead of stdout."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Emit a proof-receipt/0.1 bound to a commit, optionally Ed25519-signed."""
    root = repo_dir.resolve()
    request = _EmitRequest(
        root=root,
        ref=ref,
        kind=kind,
        prover=prover,
        prover_version=prover_version,
        toolchain_image_digest=toolchain_image_digest,
        target_repo=target_repo,
        checks_executed=checks_executed,
        failed_checks=failed_checks,
        artifact_specs=tuple(artifact or ()),
        artifacts_root=(artifacts_dir or root).resolve(),
        output=output,
    )
    try:
        seed = signing_seed(signing_key_env, key_id)
        receipt = _build_receipt(request)
        if seed is not None and key_id is not None:
            receipt = sign_proof_receipt(receipt, seed=seed, key_id=key_id)
        raw = proof_receipt_bytes(receipt)
        if output is not None:
            write_atomic(output, raw)
    except EmitRefused as exc:
        _error(f"kew govern emit-receipt: {_printable(str(exc))}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None
    payload = _emit_payload(receipt, raw, output=output, seed=seed)
    _print_emitted(payload, raw, json_output=json_output)
    raise typer.Exit(SUCCESS_EXIT_CODE)


@govern_app.command("shadow-policy")
def govern_shadow_policy(
    item: Annotated[
        str,
        typer.Option("--item", help="Work item identifier for the shadow observation."),
    ],
    base: Annotated[
        str,
        typer.Option("--base", help="Base git ref for the merge-base diff."),
    ] = "main",
    head: Annotated[
        str,
        typer.Option("--head", help="Candidate git ref to evaluate in shadow mode."),
    ] = "HEAD",
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Repository directory to inspect."),
    ] = Path("."),
    live_decision: Annotated[
        str,
        typer.Option("--live-decision", help="Live decision to compare against."),
    ] = "HELD:human_review",
    pr_url: Annotated[
        str | None,
        typer.Option("--pr-url", help="Optional PR URL for later outcome settlement."),
    ] = None,
    candidate_id: Annotated[
        str,
        typer.Option("--candidate-id", help="Identifier for the candidate policy."),
    ] = "policy-tiers",
    satisfied: Annotated[
        str,
        typer.Option(
            "--satisfied",
            help="Comma-separated proof names already verified for this head.",
        ),
    ] = "",
    record: Annotated[
        bool,
        typer.Option("--record", help="Append observation to the shadow journal."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Evaluate a branch against candidate policy tiers passively in shadow mode."""
    root = repo_dir.resolve()
    config = _safe_load_config(root)
    try:
        paths, diff_text, head_sha = _read_branch_diff(root, base, head)
    except RuntimeError as exc:
        _error(f"kew govern shadow-policy: {exc}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None

    integrity = build_report(diff_text)
    obs = evaluate_policy_shadow(
        candidate_id=candidate_id,
        candidate_tiers=config.policy.tiers,
        item_id=item,
        pr_url=pr_url,
        head_sha=head_sha,
        live_decision=live_decision,
        touched_paths=paths,
        integrity_flags=integrity.flags,
        satisfied_proofs=_parse_satisfied(satisfied),
        extra_gate_paths=config.epic.merge_gate_paths,
    )
    if record:
        log_dir = _resolve_logging_dir(root, config.logging.dir)
        append_shadow_observation(shadow_journal_path(log_dir), obs)
    if json_output:
        typer.echo(json.dumps(asdict(obs), indent=2))
        return
    typer.echo(
        f"Shadow policy ({obs.candidate_id}): {obs.shadow_decision} "
        f"[agreement={obs.agreement}, recorded={record}]"
    )


def own_config_path(repo_dir: Path) -> Path:
    """The repository's own ``kew.toml``, present or not.

    Never discovered from the working directory, which may be another
    repository or the untrusted workspace.
    """
    for directory in (repo_dir, *repo_dir.parents):
        if (directory / "kew.toml").is_file():
            return directory / "kew.toml"
        if (directory / ".git").exists() or (directory / "HEAD").is_file():
            break
    return repo_dir / "kew.toml"


def _publish_and_record(
    request: PublishRequest, config_path: Path, *, record: bool
) -> PublishReport:
    if not record:
        return publish_workspace(request)
    log_dir = request.config.logging.dir
    with open_publish_ledger(project_root(config_path), log_dir) as store:
        return record_publish(store, publish_workspace(request))


def _printable(text: str) -> str:
    """*text* with control and undecodable characters escaped for a terminal."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode()
        for char in text
    )


def _publish_summary(report: PublishReport) -> str:
    rows = [
        ("Status", report.status),
        ("Base", f"{report.base} ({report.base_sha[:12]})"),
        ("Commit", (report.commit_sha or "none")[:12]),
        ("Remote", f"{report.remote} (pushed: {report.pushed})"),
        ("Branch", report.branch or "none"),
        ("Changed paths", ", ".join(report.changed_paths) or "none"),
        ("Credential scan clean", str(report.scan_clean)),
        ("Tier", f"{report.tier or 'unclassified'} ({report.merge_mode or 'none'})"),
        ("Integrity flags", ", ".join(report.integrity_flags) or "none"),
        ("Missing proofs", ", ".join(report.missing_proofs) or "none"),
        ("Recorded", str(report.recorded)),
        *(("Reason", reason) for reason in report.reasons),
    ]
    return "\n".join(f"{label}: {_printable(value)}" for label, value in rows)


def _print_publish_report(report: PublishReport, *, json_output: bool) -> None:
    typer.echo(
        json.dumps(report.payload(), indent=2)
        if json_output
        else _publish_summary(report)
    )


@govern_app.command("publish")
def govern_publish(
    workspace_dir: Annotated[
        Path,
        typer.Argument(
            metavar="WORKSPACE_DIR",
            help="Untrusted workspace whose regular files are certified.",
        ),
    ],
    base: Annotated[
        str,
        typer.Option("--base", help="Base git ref, resolved only in --repo-dir."),
    ] = "main",
    branch: Annotated[
        str | None,
        typer.Option("--branch", help="Remote branch to push; required with --push."),
    ] = None,
    remote: Annotated[
        str | None,
        typer.Option(
            "--remote",
            help=(
                "Remote URL or path the base is fetched from and --push writes "
                "to (defaults to --repo-dir, or its origin with --push)."
            ),
        ),
    ] = None,
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Trusted operator repository."),
    ] = Path("."),
    message: Annotated[
        str,
        typer.Option("--message", help="Commit message for the published commit."),
    ] = "",
    item: Annotated[
        str | None,
        typer.Option("--item", help="Work item identifier for the report and event."),
    ] = None,
    satisfied: Annotated[
        str,
        typer.Option(
            "--satisfied",
            help="Comma-separated proof names already verified for this change.",
        ),
    ] = "",
    push: Annotated[
        bool,
        typer.Option("--push", help="Push the certified commit (default: dry run)."),
    ] = False,
    record: Annotated[
        bool,
        typer.Option(
            "--record", help="Append a govern_publish event to the audit ledger."
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Certify an untrusted workspace against a trusted base; push it with --push."""
    preflight_tools(required=("git",))
    config_path = own_config_path(repo_dir.resolve())
    request = PublishRequest(
        workspace=workspace_dir,
        repo_dir=repo_dir,
        config=_c.load_config(config_path),
        base=base,
        branch=branch,
        remote=remote,
        message=message,
        item_id=item,
        satisfied=_parse_satisfied(satisfied),
        push=push,
    )
    try:
        report = _publish_and_record(request, config_path, record=record)
    except CouldNotPublish as exc:
        if isinstance(exc, RecordFailed):
            _print_publish_report(exc.report, json_output=json_output)
        _error(f"kew govern publish: {_printable(str(exc))}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None
    _print_publish_report(report, json_output=json_output)
    if report.status in ("held", "refused"):
        raise typer.Exit(FINDINGS_EXIT_CODE)
    raise typer.Exit(SUCCESS_EXIT_CODE)


def _review_summary(report: ReviewReport) -> str:
    rows = [
        ("Verdict", report.verdict),
        ("Head", f"{report.head_sha[:12]} ({len(report.touched_paths)} files)"),
        ("Tier", f"{report.tier} ({report.merge_mode})"),
        ("Integrity flags", ", ".join(report.integrity_flags) or "none"),
        ("Missing proofs", ", ".join(report.missing_proofs) or "none"),
        ("Shadow", str(report.shadow)),
        ("Recorded", str(report.recorded)),
        *(
            (f"Finding [{found.severity}] {found.code}", found.describe())
            for found in report.findings
        ),
    ]
    return "\n".join(f"{label}: {_printable(value)}" for label, value in rows)


@govern_app.command("review")
def govern_review(
    base: Annotated[
        str,
        typer.Option("--base", help="Base git ref for the merge-base diff."),
    ] = "main",
    head: Annotated[
        str,
        typer.Option("--head", help="Candidate git ref to review."),
    ] = "HEAD",
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Trusted host repository to inspect."),
    ] = Path("."),
    item: Annotated[
        str | None,
        typer.Option("--item", help="Work item or PR identifier for the report."),
    ] = None,
    pr_url: Annotated[
        str | None,
        typer.Option("--pr-url", help="PR URL for later outcome settlement."),
    ] = None,
    candidate_id: Annotated[
        str,
        typer.Option("--candidate-id", help="Shadow candidate identifier."),
    ] = DEFAULT_CANDIDATE_ID,
    satisfied: Annotated[
        str,
        typer.Option(
            "--satisfied",
            help="Comma-separated proof names already verified for this head.",
        ),
    ] = "",
    shadow: Annotated[
        bool,
        typer.Option(
            "--shadow/--no-shadow",
            help="Report only and exit 0, or exit 1 unless the verdict is READY.",
        ),
    ] = True,
    record: Annotated[
        bool,
        typer.Option("--record", help="Append observation to the shadow journal."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Review a branch or pull request offline; block on findings with --no-shadow."""
    preflight_tools(required=("git",))
    config = _c.load_config(own_config_path(repo_dir.resolve()))
    request = ReviewRequest(
        repo_dir=repo_dir,
        config=config,
        base=base,
        head=head,
        item_id=item,
        pr_url=pr_url,
        candidate_id=candidate_id,
        satisfied=_parse_satisfied(satisfied),
        shadow=shadow,
    )
    try:
        report = review_range(request)
        if record:
            report = record_review(report, shadow_journal_path(config.logging.dir))
    except CouldNotReview as exc:
        _error(f"kew govern review: {_printable(str(exc))}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None
    typer.echo(
        json.dumps(report.payload(), indent=2)
        if json_output
        else _review_summary(report)
    )
    if not shadow and report.verdict != READY:
        raise typer.Exit(FINDINGS_EXIT_CODE)
    raise typer.Exit(SUCCESS_EXIT_CODE)


def _merge_check_summary(decision: StandingMergeDecision) -> str:
    rows = [
        ("Eligible", str(decision.eligible)),
        ("Head", decision.head_sha[:12]),
        ("Tier", f"{decision.tier} ({decision.merge_mode})"),
        ("Verdict", decision.verdict),
        ("Integrity flags", ", ".join(decision.integrity_flags) or "none"),
        ("Missing proofs", ", ".join(decision.missing_proofs) or "none"),
        ("Reasons", ", ".join(decision.reasons) or "none"),
    ]
    return "\n".join(f"{label}: {_printable(value)}" for label, value in rows)


@govern_app.command("merge-check")
def govern_merge_check(
    base: Annotated[
        str,
        typer.Option("--base", help="Base git ref for the merge-base diff."),
    ] = "main",
    head: Annotated[
        str,
        typer.Option("--head", help="Candidate git ref to check."),
    ] = "HEAD",
    repo_dir: Annotated[
        Path,
        typer.Option("--repo-dir", help="Trusted host repository to inspect."),
    ] = Path("."),
    satisfied: Annotated[
        str,
        typer.Option(
            "--satisfied",
            help="Comma-separated proof names already verified for this head.",
        ),
    ] = "",
    ci_passed: Annotated[
        bool,
        typer.Option(
            "--ci-passed/--no-ci-passed",
            help="Whether required CI passed on the head.",
        ),
    ] = False,
    item: Annotated[
        str | None,
        typer.Option("--item", help="Work item or PR identifier for the review."),
    ] = None,
    pr_url: Annotated[
        str | None,
        typer.Option("--pr-url", help="PR URL for the review."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Decide whether a branch may auto-merge under the standing rule; fail closed."""
    preflight_tools(required=("git",))
    config = _c.load_config(own_config_path(repo_dir.resolve()))
    try:
        decision = evaluate_standing_merge(
            repo_dir,
            base,
            head,
            config,
            satisfied_proofs=_parse_satisfied(satisfied),
            ci_passed=ci_passed,
            item_id=item,
            pr_url=pr_url,
        )
    except CouldNotReview as exc:
        _error(f"kew govern merge-check: {_printable(str(exc))}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None
    typer.echo(
        json.dumps(decision.payload(), indent=2)
        if json_output
        else _merge_check_summary(decision)
    )
    raise typer.Exit(SUCCESS_EXIT_CODE if decision.eligible else FINDINGS_EXIT_CODE)
