"""The composite action contract and its standalone Proof Packet renderer."""

import json
import os
import re
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
import yaml

from kew import __version__
from kew.govern_review import ReviewFinding, ReviewReport, Verdict
from kew.proof_gate import ProofGateVerdict
from kew.risk_tier import classify_change, evaluate_proof_bundle
from kew.subprocess_utils import TOOL_PATHS, run

GITHUB = Path(__file__).resolve().parents[2] / ".github"
ACTION = GITHUB / "actions" / "kew-govern"
MARKER = "<!-- kew-govern-proof-packet -->"


@pytest.fixture
def action() -> dict[str, Any]:
    return yaml.safe_load((ACTION / "action.yml").read_text())


@pytest.fixture
def review_step(action: dict[str, Any]) -> dict[str, Any]:
    return next(step for step in action["runs"]["steps"] if step.get("id") == "review")


def test_composite_declares_the_contract_and_keeps_expressions_out_of_shell(
    action: dict[str, Any],
    review_step: dict[str, Any],
) -> None:
    assert action["runs"]["using"] == "composite"
    assert {
        name: spec.get("default", "") for name, spec in action["inputs"].items()
    } == {
        "base-ref": "${{ github.base_ref }}",
        "head-ref": "HEAD",
        "kew-version": __version__,
        "install-boundary": "true",
        "receipt-path": "",
        "satisfied-proofs": "",
        "pubkey-hex": "",
        "artifacts-dir": "",
        "fail-on-needs-changes": "true",
        "post-comment": "true",
        "github-token": "${{ github.token }}",
    }
    assert review_step["env"]["SATISFIED_PROOFS"] == "${{ inputs.satisfied-proofs }}"
    assert "run" in review_step
    for step in action["runs"]["steps"]:
        if "run" in step:
            assert step["shell"] == "bash"
            assert "${{" not in step["run"]


def test_composite_exports_the_review_outputs(action: dict[str, Any]) -> None:
    assert set(action["outputs"]) == {
        "verdict",
        "tier",
        "eligible-for-auto-merge",
        "receipt-passed",
    }
    for name, spec in action["outputs"].items():
        assert spec["value"] == "${{ steps.review.outputs." + name + " }}"


def test_composite_uses_audited_action_pins(action: dict[str, Any]) -> None:
    steps = action["runs"]["steps"]
    pins = {step["uses"] for step in steps if "uses" in step}
    assert {pin.split("@")[0] for pin in pins} == {
        "astral-sh/setup-uv",
        "actions/github-script",
    }
    workflows = yaml.safe_load((GITHUB / "workflows/scheduled-audits.yml").read_text())
    assert pins <= {
        step["uses"]
        for job in workflows["jobs"].values()
        for step in job.get("steps", [])
        if "uses" in step
    }
    for pin in pins:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", pin)


def _report(
    verdict: Verdict, path: str, findings: tuple[ReviewFinding, ...] = ()
) -> ReviewReport:
    flags = ("asserts_removed",) if verdict == "NEEDS_CHANGES" else ()
    risk = classify_change([path], integrity_flags=flags)
    proofs = ("static", "held_out_base", "invariants", "adversarial_review")
    bundle = evaluate_proof_bundle(risk, satisfied_proofs=proofs)
    return ReviewReport(
        verdict=verdict,
        shadow=True,
        base="origin/main",
        base_sha="a" * 40,
        head="HEAD",
        head_sha="0123456789" * 4,
        item_id=None,
        pr_url=None,
        candidate_id="govern-review",
        findings=findings,
        touched_paths=risk.touched_paths,
        integrity_flags=flags,
        **asdict(bundle),
    )


@pytest.mark.parametrize(
    ("status", "passed", "kind", "prover", "expected"),
    [
        (0, True, "invariant", "hypothesis", "static,invariants,invariant,hypothesis"),
        (0, True, "formal", "lean4", "static,invariants,formal,lean4"),
        (
            0,
            True,
            "behavioral",
            "playwright",
            "static,invariants,behavioral_ui,behavioral,playwright",
        ),
        (1, False, "formal", "kani", "static,invariants"),
        (1, True, "formal", "kani", "static,invariants"),
        (0, False, "invariant", "hypothesis", "static,invariants"),
    ],
)
def test_review_combines_declared_proofs_with_only_verified_receipts(
    review_step: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    passed: bool,
    kind: str,
    prover: str,
    expected: str,
) -> None:
    bash = shutil.which("bash")
    assert bash
    monkeypatch.setitem(TOOL_PATHS, "bash", bash)
    shim = tmp_path / "uvx"
    shim.write_text(
        """while [[ "$1" != govern ]]; do shift || exit 2; done
shift
echo "$@" >> calls
case "$1" in
    verify) echo "$RECEIPT_JSON"; exit "$VERIFY_STATUS" ;;
    review) echo "$REVIEW_JSON" ;;
    *) exit 2 ;;
esac
"""
    )
    shim.chmod(0o755)
    receipt = ProofGateVerdict(
        passed=passed, exit_code=int(not passed), kind=kind, prover=prover
    )
    output = tmp_path / "outputs"
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_ACTION_PATH": str(ACTION),
        "KEW_VERSION": __version__,
        "INSTALL_BOUNDARY": "false",
        "BASE_REF": "main",
        "GITHUB_BASE_REF": "main",
        "PR_BASE_SHA": "a" * 40,
        "HEAD_REF": "HEAD",
        "RECEIPT_PATH": "proof.json",
        "ARTIFACTS_DIR": "",
        "PUBKEY_HEX": "",
        "SATISFIED_PROOFS": " static, ,invariants,static ",
        "VERIFY_STATUS": str(status),
        "RECEIPT_JSON": receipt.model_dump_json(),
        "REVIEW_JSON": json.dumps(_report("READY", "widget.ts").payload()),
    }
    result = run(["bash", "-c", review_step["run"]], cwd=tmp_path, env=env, check=False)
    assert result.returncode == 0, result.stderr
    verify_call, review_call = (tmp_path / "calls").read_text().splitlines()
    assert verify_call == "verify --receipt proof.json --json"
    assert review_call.split() == [
        "review",
        "--base",
        env["PR_BASE_SHA"],
        "--head",
        "HEAD",
        "--shadow",
        "--json",
        "--satisfied",
        expected,
    ]
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert outputs["receipt-passed"] == str(status == 0 and passed).lower()
    assert Path(outputs["packet-path"]).read_text().startswith(MARKER)


@pytest.fixture
def python(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TOOL_PATHS, "python", sys.executable)


def _packet(
    root: Path, report: ReviewReport, receipt: ProofGateVerdict | None = None
) -> str:
    review_file = root / "review.json"
    review_file.write_text(json.dumps(report.payload()))
    out = root / "proof packet.md"
    args = ["python", "-I", "-S", str(ACTION / "format_packet.py")]
    args.extend(["--review-json", str(review_file), "--out", str(out)])
    outputs = root / "github-output"
    outputs.write_text("previous=retained\n")
    args.extend(["--github-output", str(outputs)])
    if receipt is not None:
        receipt_file = root / "verified.json"
        receipt_file.write_text(receipt.model_dump_json())
        args.extend(["--receipt-json", str(receipt_file)])
    result = run(args, cwd=root, check=False)
    assert result.returncode == 0, result.stderr
    assert set(outputs.read_text().splitlines()) == {
        "previous=retained",
        f"verdict={report.verdict}",
        f"tier={report.tier}",
        f"eligible-for-auto-merge={str(report.eligible_for_auto_merge).lower()}",
        "receipt-passed=" + (str(receipt.passed).lower() if receipt else "skipped"),
    }
    packet = out.read_text()
    assert packet.startswith(MARKER + "\n")
    assert packet.count("<!--") == 1
    assert "012345678901" in packet and report.head_sha not in packet
    assert report.verdict in packet and report.tier in packet
    assert report.merge_mode in packet
    return packet


@pytest.mark.usefixtures("python")
def test_ready_and_elevated_packets_distinguish_missing_proofs(tmp_path: Path) -> None:
    clean = _packet(tmp_path, _report("READY", "app.py"))
    assert "[x] static" in clean and "[ ]" not in clean
    assert "Receipt" not in clean

    elevated = _packet(tmp_path, _report("NEEDS_HUMAN_REVIEW", "frontend/app.js"))
    assert "[x] static" in elevated and "[ ] behavioral_ui" in elevated
    assert "elevated_path" in elevated


@pytest.mark.usefixtures("python")
def test_critical_packet_escapes_evidence_and_counts_omitted_findings(
    tmp_path: Path,
) -> None:
    detail = "a|b\n<!-- forged --> [click](url) @team " + "🔥" * 4000
    findings = tuple(
        ReviewFinding("high", "asserts_removed", detail, "a|b.py", line)
        for line in range(1, 32)
    )
    packet = _packet(tmp_path, _report("NEEDS_CHANGES", "tests/test_app.py", findings))
    assert "Integrity" in packet and "integrity_flag:asserts_removed" in packet
    assert "a&#124;b.py:25" in packet and "a&#124;b.py:26" not in packet
    assert "6 more" in packet
    assert "a&#124;b &lt;!-- forged --&gt;" in packet
    assert "[click](url)" not in packet and "@team" not in packet
    assert len(packet.encode()) < 65536


@pytest.mark.usefixtures("python")
@pytest.mark.parametrize("passed", [True, False])
def test_receipt_reports_checks_artifacts_and_refusals(
    tmp_path: Path, passed: bool
) -> None:
    receipt = ProofGateVerdict(
        passed=passed,
        exit_code=int(not passed),
        kind="invariant",
        prover="hypothesis",
        checks_executed=123,
        artifact_count=2,
        reasons=() if passed else ("artifact_sha256_mismatch",),
        artifact_failures=() if passed else ("log|file <!-- bogus -->",),
    )
    packet = _packet(tmp_path, _report("READY", "app.py"), receipt)
    assert ("PASS" if passed else "FAIL") in packet
    assert "hypothesis" in packet and "invariant" in packet
    assert "Checks executed: 123" in packet and "Artifacts: 2" in packet
    assert ("artifact_sha256_mismatch" in packet) is not passed
    assert ("log&#124;file" in packet) is not passed
