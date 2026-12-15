"""`kew publication` command group: operator evidence about published heads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from kew import cli as _c
from kew.cli._apps import publication_app
from kew.progress import _error, _success
from kew.publication import PublicationError, activate_foreground_publication_token
from kew.publication_attest import HeadAttestationRefused, attest_published_head
from kew.publication_canonical import PublicationHeld
from kew.runner_fields import exception_text
from kew.security_certify import (
    DEFAULT_SIGNING_KEY_ENV,
    SecurityCertificationRefused,
    certify_pull_request,
)
from kew.worktree import (
    _operator_remote_branch_head,
    _repo_root,
    operator_base_branch,
    operator_commit_on_base,
    operator_commit_parents,
    scan_operator_published_head,
)


def _attestation_base_branch(config_base: str) -> str:
    """The base branch as the operator repository names it, or a refusal.

    With ``branches.base`` unset the name comes from a git read of the operator
    repository, and that read can fail — a repository root git cannot answer
    for raises. Every other read this command makes is injected and turned into
    a refusal by the policy layer; this one is eager, so it is turned into one
    here, which keeps an unreadable repository inside this family's documented
    exit codes instead of an exit-1 traceback.
    """
    try:
        return operator_base_branch(config_base)
    except RuntimeError as exc:
        raise HeadAttestationRefused(
            "the base branch of the operator repository could not be read, so "
            f"no head can be attested: {exc}"
        ) from None


@publication_app.command("attest")
def publication_attest(
    branch: Annotated[str, typer.Argument(help="Branch whose head was published.")],
    sha: Annotated[
        str, typer.Argument(help="Full 40-character sha of that branch's remote head.")
    ],
    item: Annotated[
        str,
        typer.Option("--item", help="Tracker item the branch's runs belong to."),
    ],
) -> None:
    """Name an operator-pushed head as the published output of its producer.

    For commits an operator pushed by hand onto a branch kew already owns: the
    owner approved protected output, or a NEEDS_CHANGES finding was fixed
    locally. kew did not push them, so it recorded no intent and the governed
    remediation leg refuses the branch as unbound.

    The head must be the branch's current remote head, and its first-parent
    path must reach a commit that already binds to a producer — this extends a
    bound history, it never invents a producer for one. A hand-resolved merge
    of the base branch into that bound head binds too, when the base is its
    second parent, and so does a bounded chain of such commits, which
    is what an operator who cannot force-push leaves behind.
    """
    _c.preflight_tools()
    activate_foreground_publication_token()
    config = _c.load_config()
    log_dir = Path(config.logging.dir).resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    with _c._open_run_store(str(log_dir / "dispatch.db")) as store:
        config = _c.load_config(store=store)
        _c._detect_repo(config)
        try:
            producer = attest_published_head(
                store,
                branch=branch,
                head_sha=sha,
                item_id=item,
                base_branch=_attestation_base_branch(config.branches.base),
                remote_head=lambda name: _operator_remote_branch_head(
                    _repo_root(), name
                ),
                commit_parents=lambda commit: operator_commit_parents(
                    _repo_root(), commit
                ),
                commit_on_base=lambda commit, base: operator_commit_on_base(
                    _repo_root(), commit, base
                ),
                scan_head=lambda producer_id, branch_name, commit_sha, base: (
                    scan_operator_published_head(
                        store,
                        run_id=producer_id,
                        producer_run_id=producer_id,
                        branch=branch_name,
                        head_sha=commit_sha,
                        base_branch=base,
                    )
                ),
            )
        except HeadAttestationRefused as exc:
            _error(f"kew publication attest: {exception_text(exc)}")
            raise typer.Exit(2) from None
        except (PublicationError, PublicationHeld) as exc:
            _error(f"kew publication attest: {exception_text(exc)}")
            raise typer.Exit(2) from None
    _success(f"Attested {sha[:12]} on {branch} as the output of run {producer}.")


@publication_app.command("certify")
def publication_certify(
    pr_number: Annotated[
        int,
        typer.Argument(help="Open pull request to certify with a security receipt."),
    ],
    manifest: Annotated[
        Path,
        typer.Option(
            "--manifest",
            help="Path to the trusted boundary-check boundaries.toml manifest.",
        ),
    ],
    target: Annotated[
        str,
        typer.Option(
            "--target",
            help="Target name in the boundary-check manifest.",
        ),
    ],
    boundary_check_bin: Annotated[
        Path | None,
        typer.Option(
            "--boundary-check-bin",
            help="Explicit path to the boundary-check executable outside the worktree.",
        ),
    ] = None,
    head_sha: Annotated[
        str | None,
        typer.Option(
            "--head-sha",
            help="Expected 40-character PR head commit sha authorizing host execution.",
        ),
    ] = None,
    signing_key_env: Annotated[
        str,
        typer.Option(
            "--signing-key-env",
            help="Environment variable holding the Ed25519 signing key.",
        ),
    ] = DEFAULT_SIGNING_KEY_ENV,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help=(
                "Authorize executing candidate PR code on this host without --head-sha."
            ),
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Print one JSON result summary on stdout.",
        ),
    ] = False,
) -> None:
    """Certify an open same-repo PR out of band with a signed security receipt.

    Fetches the PR head into an isolated bare repository, runs
    ``boundary-check`` against a throwaway detached checkout with publication
    credentials stripped, verifies the emitted receipt offline against the
    trusted local ``[verify.security_gate]`` policy, commits only the receipt
    in the bare repository, revokes any standing CI approval label, pushes with
    a compare-and-swap lease, and attests the certified head when kew owns runs
    on the branch.
    """
    _c.preflight_tools()
    activate_foreground_publication_token()
    config = _c.load_config()
    log_dir = Path(config.logging.dir).resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    with _c._open_run_store(str(log_dir / "dispatch.db")) as store:
        config = _c.load_config(store=store)
        _c._detect_repo(config)
        try:
            result = certify_pull_request(
                pr_number,
                config=config,
                manifest=manifest,
                target=target,
                boundary_check_bin=boundary_check_bin,
                head_sha=head_sha,
                signing_key_env=signing_key_env,
                yes=yes,
                store=store,
            )
        except (
            SecurityCertificationRefused,
            PublicationError,
            PublicationHeld,
        ) as exc:
            detail = exception_text(exc)
            if json_output:
                typer.echo(json.dumps({"ok": False, "error": detail}))
            else:
                _error(f"kew publication certify: {detail}")
            raise typer.Exit(2) from None
    if json_output:
        typer.echo(json.dumps({"ok": True, **result.to_dict()}))
        return
    attested = (
        f" and attested for run {result.attested_producer}"
        if result.attested_producer
        else ""
    )
    _success(
        f"Certified PR {result.pr_number} on {result.branch}: "
        f"{result.previous_head_sha[:12]} -> "
        f"{result.certified_head_sha[:12]}{attested}."
    )
