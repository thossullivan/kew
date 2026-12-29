"""Signed proof receipts for kew's Tier-A Hypothesis invariant suites.

:func:`emit_invariant_receipt` runs :data:`TIER_A_INVARIANT_SUITES` with pytest,
writes the run's log, and writes a ``proof-receipt/0.1`` (``kind="invariant"``,
``prover="hypothesis"``) that names the log by SHA-256. ``kew govern verify`` and
``kew-boundary verify-receipt --kind proof`` both check the result.

The suites run in a temporary export of the commit the receipt names, never in
the checkout, so uncommitted, untracked and ignored files cannot affect a result
the receipt attributes to that commit's tree. A check is one Hypothesis test;
other tests in the same files are not run.
"""

from __future__ import annotations

import importlib.metadata
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from kew.proof_emission import (
    EmitRefused,
    ProofTarget,
    export_commit,
    resolve_target,
    signing_seed,
    write_proof_log,
    write_proof_receipt,
)
from kew.proof_emission import (
    EmittedProofReceipt as EmittedInvariantReceipt,
)
from kew.proof_gate import ProofArtifactRef, ProofReceipt, build_proof_receipt
from kew.subprocess_utils import (
    TOOL_PATHS,
    run_bytes,
    strip_publication_credentials,
)
from kew.work_dirs import work_tempdir

TIER_A_INVARIANT_SUITES: tuple[str, ...] = (
    "tests/test_invariants_security.py",
    "tests/test_invariants_pricing_budget.py",
    "tests/test_invariants_epic_dag.py",
    "tests/test_invariants_run_store_stateful.py",
)
INVARIANT_LOG_NAME = "invariant-hypothesis.log"
DEFAULT_TIMEOUT_SECONDS = 600.0

_REFUSAL_OUTPUT_LINES = 20
_PYTEST_VERDICT_EXIT_CODES = (0, 1)
_DROPPED_ENV_NAMES = frozenset({"PYTHONPATH", "PYTHONOPTIMIZE"})
_DROPPED_ENV_PREFIX = "PYTEST_"


@dataclass(frozen=True)
class InvariantProofRequest:
    """What to prove, and where the receipt and its log go.

    *project_dir* is the directory pytest runs from, inside the repository the
    receipt binds; *suites* are test files relative to it. *target_repo*
    defaults to the origin remote's ``owner/name``.
    """

    project_dir: Path
    out: Path
    artifacts_dir: Path
    target_repo: str | None = None
    toolchain_image_digest: str | None = None
    signing_key_env: str | None = None
    key_id: str | None = None
    suites: tuple[str, ...] = TIER_A_INVARIANT_SUITES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


@dataclass(frozen=True)
class InvariantTally:
    """How many Hypothesis tests ran, and how many of them failed."""

    executed: int
    failed: int


def _case_failures(junit: str) -> dict[tuple[str, str], bool]:
    try:
        cases = list(ET.fromstring(junit).iter("testcase"))  # nosec B314
    except ET.ParseError as exc:
        raise EmitRefused(f"pytest wrote an unreadable report: {exc}") from None
    failed: dict[tuple[str, str], bool] = {}
    for case in cases:
        key = (case.get("classname", ""), case.get("name", ""))
        if case.find("skipped") is not None:
            raise EmitRefused(f"invariant {'.'.join(key)} was skipped, not proven")
        broke = case.find("failure") is not None or case.find("error") is not None
        failed[key] = failed.get(key, False) or broke
    return failed


def tally_junit(junit: str, suites: Iterable[str]) -> InvariantTally:
    """Count the test cases in a pytest junit report.

    A test that fails and then errors in teardown counts once. Raises
    :class:`EmitRefused` when the report does not parse, a test was skipped or
    expected to fail, or a file in *suites* ran no test.
    """
    failed = _case_failures(junit)
    for suite in suites:
        module = suite.removesuffix(".py").replace("/", ".")
        if not any(f"{name}.".startswith(f"{module}.") for name, _ in failed):
            raise EmitRefused(f"{suite} ran no Hypothesis invariant")
    return InvariantTally(executed=len(failed), failed=sum(failed.values()))


def _child_environment(signing_key_env: str | None) -> dict[str, str]:
    """The suites' environment: no signing key, no publication credential.

    Variables that would change which tests run, or which code they import, are
    left out too.
    """
    return {
        name: value
        for name, value in strip_publication_credentials().items()
        if name != signing_key_env
        and name not in _DROPPED_ENV_NAMES
        and not name.startswith(_DROPPED_ENV_PREFIX)
    }


def _run_pytest(
    request: InvariantProofRequest, project: Path, report: Path
) -> tuple[int, str]:
    TOOL_PATHS["python"] = sys.executable
    try:
        proc = run_bytes(
            [
                "python",
                "-m",
                "pytest",
                f"--rootdir={project}",
                "--color=no",
                "--hypothesis-show-statistics",
                f"--junitxml={report}",
                "-m",
                "hypothesis",
                *request.suites,
            ],
            cwd=project,
            timeout=request.timeout_seconds,
            env=_child_environment(request.signing_key_env),
        )
    except subprocess.TimeoutExpired:
        raise EmitRefused(
            f"the invariant suites did not finish in {request.timeout_seconds:g}s"
        ) from None
    except OSError as exc:
        raise EmitRefused(f"cannot run pytest: {exc}") from None
    output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    return proc.returncode, output


def _prove(
    request: InvariantProofRequest, target: ProofTarget
) -> tuple[InvariantTally, str]:
    """Run the suites on the target commit; return the counts and pytest's output."""
    with work_tempdir("kew-invariant-proof-") as tmp:
        scratch = Path(tmp).resolve()
        project = export_commit(target, scratch)
        for suite in request.suites:
            if not (project / suite).is_file():
                raise EmitRefused(f"{suite} is not a file in commit {target.commit}")
        report = scratch / "junit.xml"
        code, output = _run_pytest(request, project, report)
        if code not in _PYTEST_VERDICT_EXIT_CODES or not report.is_file():
            tail = "\n".join(output.splitlines()[-_REFUSAL_OUTPUT_LINES:])
            raise EmitRefused(f"pytest reached no verdict (exit {code}):\n{tail}")
        tally = tally_junit(report.read_text(encoding="utf-8"), request.suites)
    if (tally.failed > 0) != (code == 1):
        raise EmitRefused(f"pytest exited {code} but reported {tally.failed} failures")
    return tally, output


def _hypothesis_version() -> str:
    try:
        return importlib.metadata.version("hypothesis")
    except importlib.metadata.PackageNotFoundError:
        raise EmitRefused(
            "hypothesis is not installed; run from kew's dev environment"
        ) from None


def _log_bytes(
    request: InvariantProofRequest,
    target: ProofTarget,
    tally: InvariantTally,
    *,
    prover_version: str,
    output: str,
) -> bytes:
    header = [
        "kew invariant proof log",
        f"commit: {target.commit}",
        f"evaluated_tree_sha256: {target.tree_sha256}",
        f"prover: hypothesis {prover_version}",
        f"suites: {' '.join(request.suites)}",
        f"checks_executed: {tally.executed}",
        f"failed_checks: {tally.failed}",
    ]
    return ("\n".join(header) + "\n\n" + output).encode("utf-8")


def _build_receipt(
    request: InvariantProofRequest,
    target: ProofTarget,
    tally: InvariantTally,
    *,
    prover_version: str,
    log: ProofArtifactRef,
) -> ProofReceipt:
    toolchain = request.toolchain_image_digest
    if toolchain is None:
        toolchain = f"local:python-{platform.python_version()}"
    try:
        return build_proof_receipt(
            kind="invariant",
            prover="hypothesis",
            prover_version=prover_version,
            toolchain_image_digest=toolchain,
            target_repo=target.repo,
            evaluated_tree_sha256=target.tree_sha256,
            target_commit_sha=target.commit,
            checks_executed=tally.executed,
            failed_checks=tally.failed,
            artifacts=(log,),
        )
    except ValidationError as exc:
        fields = ", ".join(str(err["loc"][0]) for err in exc.errors() if err["loc"])
        raise EmitRefused(f"invalid receipt fields: {fields}") from None


def emit_invariant_receipt(request: InvariantProofRequest) -> EmittedInvariantReceipt:
    """Prove *request*'s suites at HEAD, then write the log and the receipt.

    A run with failing invariants still writes its receipt; the proof gate
    refuses it for its ``failed_checks``. The receipt is signed when both
    ``signing_key_env`` and ``key_id`` are given. Raises :class:`EmitRefused`
    when there is no result to attest: a bad key, a suite that is missing,
    skipped or empty, or a pytest run without a verdict.
    """
    seed = signing_seed(request.signing_key_env, request.key_id)
    artifacts_dir = request.artifacts_dir.resolve()
    log_path = artifacts_dir / INVARIANT_LOG_NAME
    if request.out.resolve() == log_path:
        raise EmitRefused("the receipt and the invariant log need different paths")
    prover_version = _hypothesis_version()
    target = resolve_target(request.project_dir, request.out, request.target_repo)
    tally, output = _prove(request, target)
    raw_log = _log_bytes(
        request, target, tally, prover_version=prover_version, output=output
    )
    receipt = _build_receipt(
        request,
        target,
        tally,
        prover_version=prover_version,
        log=write_proof_log(log_path, raw_log),
    )
    return write_proof_receipt(
        receipt, request.out, log_path, seed=seed, key_id=request.key_id
    )
