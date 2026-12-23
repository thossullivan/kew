"""Parity contract between PR-gating CI workflows and scripts/verify.sh."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from support.workflow_runners import (
    HOSTED_RUNNER,
    NON_PRIVATE_VISIBILITIES,
    resolve_runner,
    routed_visibility_source,
)

KEW_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = KEW_DIR.parent
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_CHECKS_YML = REPO_ROOT / ".github" / "workflows" / "ci-checks.yml"
PR_GATING_WORKFLOWS = (CI_YML, CI_CHECKS_YML)
VERIFY_SH = KEW_DIR / "scripts" / "verify.sh"

_REQUIRED_CI_GATES: tuple[tuple[str, str], ...] = (
    ("ruff check .", "ruff check ."),
    ("ruff format --check .", "ruff format --check ."),
    ("mypy src/", "mypy src/"),
    ("bandit -r src/ -c pyproject.toml", "bandit -r src/ -c pyproject.toml"),
    ("lint-imports", "lint-imports"),
    ("xenon", "xenon"),
    ('pytest -n auto -m "not serial"', 'pytest -n auto -m "not serial"'),
    ("pytest -m serial", "pytest -m serial"),
    ("test_sandbox_containment.py", "test_sandbox_containment.py"),
    ("check_memory_channel.py", "check_memory_channel.py"),
    ("export_openapi.py --check", "export_openapi.py --check"),
    ("scan-agent-image.sh", "scan-agent-image.sh"),
    ("verify-fx-container-contract.py", "verify-fx-container-contract.py"),
    ("npm run gates", "npm run gates"),
)


def _ci_data() -> dict:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))


@pytest.mark.policy
def test_ci_and_verify_sh_share_every_required_gate() -> None:
    ci_text = "\n".join(
        path.read_text(encoding="utf-8") for path in PR_GATING_WORKFLOWS
    )
    verify_text = VERIFY_SH.read_text(encoding="utf-8")
    for ci_needle, verify_needle in _REQUIRED_CI_GATES:
        assert ci_needle in ci_text, f"PR CI workflows missing gate: {ci_needle}"
        assert verify_needle in verify_text, f"verify.sh missing gate: {verify_needle}"


@pytest.mark.policy
def test_kew_require_tools_is_enforced_in_both_ci_and_verify_sh() -> None:
    for path in PR_GATING_WORKFLOWS:
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert str(wf.get("env", {}).get("KEW_REQUIRE_TOOLS")) == "1", path.name
    assert "KEW_REQUIRE_TOOLS=1" in VERIFY_SH.read_text(encoding="utf-8")


@pytest.mark.policy
def test_every_ci_job_resolves_to_hosted_outside_private() -> None:
    for path in PR_GATING_WORKFLOWS:
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in wf["jobs"].items():
            runs_on = job.get("runs-on")
            assert (
                runs_on == HOSTED_RUNNER
                or routed_visibility_source(runs_on) is not None
            ), f"{path.name} job {job_name!r} uses unsupported runs-on: {runs_on!r}"
            for visibility in NON_PRIVATE_VISIBILITIES:
                assert resolve_runner(job, visibility) == {HOSTED_RUNNER}


@pytest.mark.policy
def test_ci_cancels_superseded_runs_and_pins_python_313() -> None:
    for path in PR_GATING_WORKFLOWS:
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert wf["concurrency"]["cancel-in-progress"] is True, path.name
    ci = _ci_data()
    assert ci["jobs"]["test"]["strategy"]["matrix"]["python-version"] == ["3.13"]
