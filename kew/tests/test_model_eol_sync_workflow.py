"""The weekly lifecycle refresh verifies each release before proposing changes."""

import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.policy

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/model-eol-sync.yml"
ARCHIVE = "model-eol-feeds-1.2.3.tar.gz"
CHECKSUMS = "model-eol-feeds-1.2.3-SHA256SUMS.txt"


def _workflow() -> dict:
    assert WORKFLOW.is_file(), "The model-eol sync workflow is missing"
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _run_step(tmp_path: Path, script: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={"RUNNER_TEMP": str(tmp_path), "PATH": "/usr/bin:/bin:/sbin", **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_only_the_weekly_and_manual_sync_can_propose_a_human_merge() -> None:
    data = _workflow()
    triggers = data.get("on", data.get(True))
    assert triggers == {"schedule": [{"cron": "0 14 * * 1"}], "workflow_dispatch": None}
    assert data["permissions"] == {}
    assert set(data["jobs"]) == {"sync"}
    sync = data["jobs"]["sync"]
    assert sync["permissions"] == {"contents": "write", "pull-requests": "write"}
    actions = [step["uses"] for step in sync["steps"] if "uses" in step]
    assert actions and all(
        re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", ref) for ref in actions
    )
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--accept-large-change" not in text
    assert not re.search(
        r"\bpr\s+merge\b|auto[-_]?merge|/merge\b|pulls\.merge", text, re.I
    )


@pytest.mark.parametrize(
    "case",
    ["valid", "no archive", "no checksums", "mismatch", "unrelated", "duplicate"],
)
def test_only_a_verified_archive_reaches_extraction(tmp_path: Path, case: str) -> None:
    steps = _workflow()["jobs"]["sync"]["steps"]
    script = next(step["run"] for step in steps if "SHA256SUMS" in step.get("run", ""))
    assert script.index("sha256sum -c") < script.index("tar -xzf")
    release = tmp_path / "release"
    release.mkdir()
    (release / "feeds").mkdir()
    index = release / "publication.json"
    index.write_text('{"schema":"model-eol/publication@0.1"}')
    with tarfile.open(release / ARCHIVE, "w:gz") as bundle:
        bundle.add(index, arcname=index.name)
        bundle.add(release / "feeds", arcname="feeds")
    digest = hashlib.sha256((release / ARCHIVE).read_bytes()).hexdigest()
    line = f"{digest}  {ARCHIVE}\n"
    if case == "mismatch":
        line = f"{'0' * 64}  {ARCHIVE}\n"
    if case == "no archive":
        (release / ARCHIVE).unlink()
    if case != "no checksums":
        (release / CHECKSUMS).write_text(
            f"{'1' * 64}  model-eol-publication-1.2.3.json\n"
            + line * {"duplicate": 2, "unrelated": 0}.get(case, 1)
        )
    assets = [{"name": path.name} for path in release.glob("model-eol-*")]
    (release / "latest").write_text(json.dumps({"tag_name": "1.2.3", "assets": assets}))
    result = _run_step(
        tmp_path,
        'curl() { local url=${!#}; cat "$RUNNER_TEMP/release/${url##*/}"; }\n' + script,
    )
    extracted = tmp_path / "model-eol/publication.json"
    if case == "valid":
        assert result.returncode == 0, result.stderr
        assert extracted.read_bytes() == index.read_bytes()
    else:
        assert result.returncode != 0
        assert not extracted.exists()


def test_refresh_and_check_both_mirrors_before_publishing_the_report() -> None:
    steps = _workflow()["jobs"]["sync"]["steps"]
    refresh = next(s for s in steps if "kew models refresh" in s.get("run", ""))
    verify = next(s for s in steps if "SHA256SUMS" in s.get("run", ""))
    assert steps.index(verify) < steps.index(refresh) < len(steps) - 1
    assert refresh["working-directory"] == "kew"
    script = refresh["run"]
    command = (
        "uv run kew models refresh --eol-only "
        '--eol-index "$RUNNER_TEMP/model-eol/publication.json"'
    )
    assert command + ' --write --report "$RUNNER_TEMP/refresh.md"' in script
    generate = "uv run python scripts/model_catalog_docs.py"
    assert (
        script.index(command)
        < script.index(generate + "\n")
        < script.index(generate + " --check")
    )


@pytest.mark.parametrize(
    "changes,pr",
    [("", ""), (" M docs/cli/model-eol.md", ""), (" M kew/src/kew/models.json", "42")],
)
def test_only_catalog_changes_publish_one_review_request(
    tmp_path: Path, changes: str, pr: str
) -> None:
    publish = _workflow()["jobs"]["sync"]["steps"][-1]["run"]
    commands = """
    git() {
        echo "git $*" >> operations
        if [[ $1 == status ]]; then echo "$CHANGES"; fi
    }
    gh() {
        echo "gh $*" >> operations
        if [[ $* == *"/pulls?"* ]]; then echo "$PR"; fi
    }
    """
    result = _run_step(
        tmp_path,
        commands + publish,
        CHANGES=changes,
        PR=pr,
        GITHUB_REPOSITORY="thossullivan/kew",
        GITHUB_REPOSITORY_OWNER="thossullivan",
    )
    assert result.returncode == 0, result.stderr
    operations = (tmp_path / "operations").read_text().splitlines()
    paths = (
        "kew/src/kew/models.json docs/cli/model-eol.md "
        "www/src/lib/data/model-lifecycle.json"
    )
    assert operations[0] == f"git status --porcelain -- {paths}"
    if not changes:
        assert len(operations) == 1
        return
    assert f"git add -- {paths}" in operations
    branch = "models-refresh/eol-weekly"
    assert [op for op in operations if op.startswith("git push")] == [
        f"git push --force origin HEAD:refs/heads/{branch}"
    ]
    (request,) = [op for op in operations if op.startswith("gh pr ")]
    expected = f"edit {pr}" if pr else f"create --base main --head {branch}"
    assert request.startswith(f"gh pr {expected} ")
    assert f"--body-file {tmp_path}/refresh.md" in request
    assert "model-catalog-refresh,needs-human-merge" in request
