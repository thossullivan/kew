"""`kew govern` command group: standalone governance primitives for any orchestrator.

Exposes kew's risk-tier classification, test/invariant/formal-spec integrity
analysis, offline proof-receipt verification, counterfactual shadow policy
evaluation, credential-safe publication of untrusted workspaces, and offline
review of a branch or pull request without requiring ``kew run`` or
``kew epic`` to have orchestrated the coding loop.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer

from kew import cli as _c
from kew._boundary import boundary_status
from kew.cli._apps import govern_app
from kew.command_outcome import (
    COULD_NOT_RUN_EXIT_CODE,
    FINDINGS_EXIT_CODE,
    SUCCESS_EXIT_CODE,
)
from kew.config import DispatchConfig, project_root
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
from kew.proof_gate import evaluate_proof_gate_bytes
from kew.risk_tier import classify_change, evaluate_proof_bundle
from kew.security_gate import compute_git_tree_sha256
from kew.shadow import (
    append_shadow_observation,
    evaluate_policy_shadow,
    shadow_journal_path,
)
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
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Verify an offline proof-receipt/0.1 artifact against [verify.proof_gate]."""
    root = repo_dir.resolve()
    config = _c.load_config(_repo_config_path(root))
    gate = config.verify.proof_gate
    if gate is None:
        _error("kew govern verify: [verify.proof_gate] is not configured in kew.toml.")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE)

    target = receipt.resolve() if receipt is not None else (root / gate.receipt_path)
    raw = target.read_bytes() if target.is_file() else None
    try:
        expected_tree = _resolve_tree_sha(
            tree_sha=tree_sha,
            require_tree_match=gate.require_tree_match,
            repo_dir=root,
            receipt_rel=gate.receipt_path,
        )
    except RuntimeError as exc:
        _error(f"kew govern verify: {exc}")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE) from None

    verdict = evaluate_proof_gate_bytes(raw, gate, expected_tree_sha256=expected_tree)
    if json_output:
        typer.echo(verdict.model_dump_json(indent=2))
    else:
        status = "PASS" if verdict.passed else "FAIL"
        reasons = ", ".join(verdict.reasons) or "clean"
        typer.echo(
            f"Proof gate: {status} ({verdict.prover or 'unknown'}: {reasons}) "
            f"[verifier={_verifier_label()}]"
        )
    raise typer.Exit(SUCCESS_EXIT_CODE if verdict.passed else FINDINGS_EXIT_CODE)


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


def _own_config_path(repo_dir: Path) -> Path:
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
    config_path = _own_config_path(repo_dir.resolve())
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
    config = _c.load_config(_own_config_path(repo_dir.resolve()))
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
