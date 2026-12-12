"""Two-phase pytest execution contract (parallel non-serial, then serial)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

KEW_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = KEW_DIR.parent
TESTS_DIR = KEW_DIR / "tests"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
VERIFY_SH = KEW_DIR / "scripts" / "verify.sh"

_PILOT_CALL = re.compile(r"\." + "run_" + "test" + r"\b")


def _test_step_run(workflow_path: Path, job_name: str) -> str:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = data["jobs"][job_name]["steps"]
    return "\n".join(str(step.get("run", "")) for step in steps)


@pytest.mark.policy
def test_ci_runs_parallel_phase_then_serial_phase_with_coverage_floor() -> None:
    import tomllib

    data = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    shard_run = _test_step_run(CI_YML, "test-shard")
    merge_run = _test_step_run(CI_YML, "test")
    parallel = (
        'uv run pytest -n auto -m "not serial" --shard="${TEST_SHARD}/4" --cov=src/kew'
    )
    serial = "uv run pytest -m serial --cov=src/kew --cov-append"
    assert parallel in shard_run
    assert serial in shard_run
    assert shard_run.index(parallel) < shard_run.index(serial)
    assert data["jobs"]["test"]["needs"] == ["test-shard"]
    test_if = str(data["jobs"]["test"].get("if", ""))
    assert "always()" not in test_if and "failure()" not in test_if
    for shard_num in data["jobs"]["test-shard"]["strategy"]["matrix"]["shard"]:
        assert f"coverage.shard-{shard_num}" in merge_run
    assert "uv run coverage combine" in merge_run
    assert "uv run coverage report --fail-under=85" in merge_run
    pyproject = tomllib.loads((KEW_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["coverage"]["run"].get("relative_files") is True


@pytest.mark.policy
def test_release_and_verify_sh_run_both_phases() -> None:
    release_serial = _test_step_run(RELEASE_YML, "serial-tests")
    release_parallel = _test_step_run(RELEASE_YML, "release")
    assert "uv run pytest -m serial" in release_serial
    assert 'uv run pytest -n auto -m "not serial"' in release_parallel

    verify = VERIFY_SH.read_text(encoding="utf-8")
    assert 'pytest -n auto -m "not serial"' in verify
    assert "pytest -m serial" in verify


@pytest.mark.policy
def test_no_retired_tui_pilot_modules_remain() -> None:
    pilot_files = [
        p.relative_to(TESTS_DIR).as_posix()
        for p in sorted(TESTS_DIR.rglob("test_*.py"))
        if p.name != Path(__file__).name
        and _PILOT_CALL.search(p.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert pilot_files == []
