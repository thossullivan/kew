"""Release workflow security and fail-closed boundary invariants."""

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

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
BOUNDARY_STEP = "Runner boundary — self-hosted requires a private repository"


def _workflow() -> dict:
    return yaml.safe_load(RELEASE_YML.read_text(encoding="utf-8"))


def test_release_serial_gate_is_complete_and_fail_closed() -> None:
    wf = _workflow()
    jobs = wf["jobs"]
    serial = jobs["serial-tests"]
    assert routed_visibility_source(serial["runs-on"]) == (
        "github.event.repository.visibility"
    )
    for visibility in NON_PRIVATE_VISIBILITIES:
        assert resolve_runner(serial, visibility) == {HOSTED_RUNNER}
    assert serial["steps"][0]["name"] == BOUNDARY_STEP
    assert any("pytest -m serial" in str(s.get("run", "")) for s in serial["steps"])
    assert "serial-tests" in jobs["release"]["needs"]


def test_tag_release_runs_no_repository_code() -> None:
    jobs = _workflow()["jobs"]
    tag_job = jobs["tag-release"]
    assert tag_job["runs-on"] == HOSTED_RUNNER
    assert tag_job["permissions"] == {"contents": "write"}
    assert "inputs.release_version != ''" in str(tag_job.get("if", ""))
    for step in tag_job["steps"]:
        uses = str(step.get("uses", ""))
        assert not uses.startswith("actions/checkout@"), (
            "tag-release holds contents:write and must never check out repo code"
        )


def test_publish_jobs_require_release_version_env_and_oidc() -> None:
    jobs = _workflow()["jobs"]
    for name, env_name in (
        ("publish-pypi", "pypi"),
        ("publish-testpypi", "testpypi"),
        ("publish-npm", "npm"),
    ):
        job = jobs[name]
        assert job["runs-on"] == HOSTED_RUNNER
        assert "inputs.release_version != ''" in str(job.get("if", ""))
        assert job["environment"]["name"] == env_name
        assert job["permissions"].get("id-token") == "write"
        assert "tag-release" in job["needs"]


def test_release_job_runs_only_in_canonical_repository() -> None:
    jobs = _workflow()["jobs"]
    assert "canonical" in jobs["release"]["needs"]
    assert "needs.canonical.outputs.canonical == 'true'" in str(
        jobs["release"].get("if", "")
    )
    assert jobs["release"]["permissions"] == {"contents": "read"}


@pytest.mark.policy
def test_release_workflow_has_no_wildcard_permissions() -> None:
    wf = _workflow()
    top_perms = wf.get("permissions", {})
    assert top_perms == {"contents": "read"}


def test_boundary_release_builds_stay_hosted_and_feed_tag_release() -> None:
    jobs = _workflow()["jobs"]
    for name, expected_runner in (
        ("build-boundary-linux", HOSTED_RUNNER),
        ("build-boundary-macos", "macos-15"),
    ):
        job = jobs[name]
        assert job["runs-on"] == expected_runner
        assert job["permissions"] == {"contents": "read"}
        checkout = job["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"]["persist-credentials"] is False
        assert name in jobs["tag-release"]["needs"]
    tag_script = next(
        str(step.get("run", ""))
        for step in jobs["tag-release"]["steps"]
        if "gh release" in str(step.get("run", ""))
    )
    assert "kew-boundary-SHA256SUMS.txt" in tag_script
    assert "boundary/kew-boundary-*.tar.gz" in tag_script
