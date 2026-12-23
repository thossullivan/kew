"""``kew govern review`` against real git repositories, through the command itself."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from kew.cli import app

runner = CliRunner()

PROOFS = (
    "static,held_out_base,invariants,behavioral_ui,"
    "security_gate,adversarial_review,adversarial_review_x2"
)
PR_URL = "https://github.com/example/demo/pull/7"
PROPERTY_TEST = (
    "from hypothesis import given, settings, strategies as st\n\n\n"
    "@settings(max_examples=200)\n"
    "@given(st.integers())\n"
    "def test_double(n):\n"
    "    assert n + n == 2 * n\n"
    "    assert (n + n) % 2 == 0\n"
)
WITHOUT_ONE_ASSERT = PROPERTY_TEST.replace("    assert (n + n) % 2 == 0\n", "")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@dataclass(frozen=True)
class Project:
    """An operator repository checked out on a candidate branch off ``main``."""

    root: Path

    def commit(self, files: dict[str, str]) -> None:
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-m", "change")

    def review(self, *options: str) -> Result:
        return runner.invoke(
            app, ["govern", "review", "--repo-dir", str(self.root), *options]
        )

    def report(self, *options: str, exit_code: int = 0) -> dict[str, Any]:
        result = self.review("--satisfied", PROOFS, "--json", *options)
        assert result.exit_code == exit_code, result.output
        document = json.loads(result.stdout)
        assert isinstance(document, dict)
        return document

    def observations(self) -> list[dict[str, Any]]:
        journal = self.root / "logs" / "shadow-observations.jsonl"
        return [json.loads(line) for line in journal.read_text().splitlines()]

    def state(self) -> tuple[str, str, list[Path]]:
        return (
            _git(self.root, "for-each-ref"),
            _git(self.root, "status", "--porcelain", "--ignored"),
            sorted(self.root.rglob("*")),
        )


@pytest.fixture
def project(tmp_path: Path) -> Project:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    project = Project(root)
    project.commit(
        {
            "app.py": "x = 1\n",
            "tests/test_app.py": PROPERTY_TEST,
            "kew.toml": '[project]\nname = "demo"\n[logging]\ndir = "logs"\n',
        }
    )
    _git(root, "checkout", "-b", "feat/candidate")
    return project


def test_a_routine_change_with_every_proof_is_ready_in_both_modes(
    project: Project,
) -> None:
    project.commit({"app.py": "x = 2\n"})
    before = project.state()

    shadow = project.report("--item", "ENG-7", "--pr-url", PR_URL)
    blocking = project.report("--no-shadow")

    assert project.state() == before
    assert [shadow["verdict"], blocking["verdict"]] == ["READY", "READY"]
    assert [shadow["shadow"], blocking["shadow"]] == [True, False]
    assert (shadow["item_id"], shadow["pr_url"]) == ("ENG-7", PR_URL)
    assert shadow["head_sha"] == _git(project.root, "rev-parse", "HEAD")
    assert shadow["touched_paths"] == ["app.py"]
    assert shadow["findings"] == []
    assert shadow["recorded"] is False


def test_the_range_starts_at_the_merge_base(project: Project) -> None:
    project.commit({"app.py": "x = 2\n"})
    _git(project.root, "checkout", "main")
    project.commit({"scripts/release.sh": "true\n"})

    report = project.report("--head", "feat/candidate", "--no-shadow")

    assert report["touched_paths"] == ["app.py"]


@pytest.mark.parametrize(
    ("weakened", "flag", "line"),
    [
        (WITHOUT_ONE_ASSERT, "asserts_removed", 8),
        (
            PROPERTY_TEST.replace("@settings", "@pytest.mark.skip\n@settings"),
            "skip_added",
            4,
        ),
        (
            PROPERTY_TEST.replace("max_examples=200", "max_examples=5"),
            "hypothesis_examples_lowered",
            4,
        ),
    ],
)
def test_a_weakened_test_needs_changes_and_blocks_only_without_shadow(
    project: Project, weakened: str, flag: str, line: int
) -> None:
    project.commit({"tests/test_app.py": weakened})

    shadow = project.report()
    blocking = project.report("--no-shadow", exit_code=1)

    for report in (shadow, blocking):
        assert report["verdict"] == "NEEDS_CHANGES"
        assert report["integrity_flags"] == [flag]
        finding = report["findings"][0]
        assert (finding["severity"], finding["code"]) == ("high", flag)
        assert (finding["path"], finding["line"]) == ("tests/test_app.py", line)


@pytest.mark.parametrize(
    ("path", "code"),
    [
        (".github/workflows/ci.yml", "gate_class"),
        ("specs/budget.lean", "formal_spec"),
        ("kew/src/kew/govern_review.py", "critical_path"),
        ("Makefile", "protected_path"),
    ],
)
def test_a_critical_path_needs_a_human_and_blocks_only_without_shadow(
    project: Project, path: str, code: str
) -> None:
    project.commit({path: "text\n"})

    shadow = project.report()
    blocking = project.report("--no-shadow", exit_code=1)

    for report in (shadow, blocking):
        assert report["verdict"] == "NEEDS_HUMAN_REVIEW"
        assert report["integrity_flags"] == []
        assert report["missing_proofs"] == []
        located = [(f["code"], f["path"]) for f in report["findings"]]
        assert located == [(code, path), ("human_review_required", None)]


def test_moving_a_file_out_of_a_critical_path_needs_a_human(project: Project) -> None:
    _git(project.root, "checkout", "main")
    project.commit({"scripts/release.py": PROPERTY_TEST})
    _git(project.root, "checkout", "-b", "feat/move")
    _git(project.root, "mv", "scripts/release.py", "release.py")
    project.commit({})

    report = project.report("--no-shadow", exit_code=1)

    assert report["verdict"] == "NEEDS_HUMAN_REVIEW"
    assert report["touched_paths"] == ["release.py", "scripts/release.py"]


def test_a_missing_proof_needs_a_human_and_is_named(project: Project) -> None:
    project.commit({"app.py": "x = 2\n"})

    result = project.review("--no-shadow", "--satisfied", "static,held_out_base")

    assert result.exit_code == 1, result.output
    assert "Verdict: NEEDS_HUMAN_REVIEW" in result.stdout
    assert "Missing proofs: invariants, adversarial_review\n" in result.stdout


@pytest.mark.parametrize(
    "settings",
    [
        {"color.ui": "always"},
        {"diff.dstPrefix": "x/"},
        {"diff.external": "true"},
        {"diff.python.textconv": "true", "diff.python.binary": "true"},
    ],
    ids=["color", "prefix", "external", "driver"],
)
def test_attributes_and_git_config_cannot_hide_a_weakened_test(
    project: Project, settings: dict[str, str]
) -> None:
    """The branch marks its tests binary and the repository's config agrees."""
    for key, value in settings.items():
        _git(project.root, "config", key, value)
    marker = "diff=python" if "diff.python.binary" in settings else "binary"
    project.commit(
        {
            ".gitattributes": f"tests/** {marker}\n",
            "tests/test_app.py": WITHOUT_ONE_ASSERT + 'NUL = "\0"\n',
        }
    )

    report = project.report("--no-shadow", exit_code=1)

    assert report["integrity_flags"] == ["asserts_removed"]
    assert report["findings"][0]["path"] == "tests/test_app.py"


def test_a_line_separator_inside_a_line_cannot_hide_a_weakened_test(
    project: Project,
) -> None:
    padded = PROPERTY_TEST.replace("import given", "import given  # \x1e\x0c ")
    project.commit(
        {"tests/test_app.py": padded.replace("    assert (n + n) % 2 == 0\n", "")}
    )

    report = project.report("--no-shadow", exit_code=1)

    assert report["integrity_flags"] == ["asserts_removed"]


def test_a_subdirectory_and_ignored_submodule_changes_are_still_reviewed(
    project: Project,
) -> None:
    """The range covers the whole tree, wherever the command is pointed."""
    _git(project.root, "config", "diff.relative", "true")
    _git(project.root, "config", "diff.ignoreSubmodules", "all")
    commit = _git(project.root, "rev-parse", "HEAD")
    _git(
        project.root,
        *("update-index", "--add", "--cacheinfo", f"160000,{commit},vendor/lib"),
    )
    _git(project.root, "commit", "-m", "pin a submodule")

    result = runner.invoke(
        app,
        ["govern", "review", "--json", "--repo-dir", str(project.root / "tests")],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["touched_paths"] == ["vendor/lib"]


def test_recorded_reviews_are_scored_and_settled_by_kew_shadow(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.commit({"app.py": "x = 2\n"})
    ready = project.report("--record", "--item", "ENG-7", "--pr-url", f" {PR_URL} ")
    project.commit({"tests/test_app.py": WITHOUT_ONE_ASSERT})
    held = project.report("--record", "--no-shadow", exit_code=1)
    assert [ready["recorded"], held["recorded"]] == [True, True]

    first, second = project.observations()
    assert (first["shadow_kind"], first["candidate_id"]) == ("review", "govern-review")
    assert (first["item_id"], first["pr_url"]) == ("ENG-7", PR_URL)
    assert first["shadow_decision"] == "WOULD_AUTO_MERGE"
    assert second["item_id"] == second["head_sha"] == held["head_sha"]
    assert second["shadow_decision"].startswith(
        "WOULD_HOLD:NEEDS_CHANGES:asserts_removed"
    )

    monkeypatch.chdir(project.root)
    settled = runner.invoke(
        app,
        ["shadow", "settle", "--pr-url", PR_URL, "--outcome", "reverted", "--json"],
    )
    scored = runner.invoke(app, ["shadow", "report", "--kind", "review", "--json"])
    assert json.loads(settled.stdout)["updated"] == 1
    score = json.loads(scored.stdout)
    assert score["total_observations"] == 2
    assert (score["looser_count"], score["agree_count"]) == (1, 1)
    assert (score["would_auto_merge_count"], score["false_passes"]) == (1, 1)


def test_no_verdict_exits_two_with_an_empty_stdout(
    project: Project, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    _git(project.root, "checkout", "--orphan", "unrelated")
    project.commit({"app.py": "x = 3\n"})
    (tmp_path / "file").write_text("")

    unusable = [
        ("--repo-dir", str(tmp_path / "gone")),
        ("--repo-dir", str(plain)),
        ("--base", "no-such-ref"),
        ("--base", "--output=escaped"),
        ("--head", "no-such-ref"),
        ("--head", "unrelated"),
    ]
    for options in unusable:
        result = project.review("--json", *options)
        assert (result.exit_code, result.stdout) == (2, ""), options
        assert "kew govern review:" in result.stderr

    (project.root / "logs").write_text("not a directory")
    unrecorded = project.review("--json", "--record", "--base", "HEAD")
    (project.root / "kew.toml").write_text("[policy]\nnot_a_field = 1\n")
    misconfigured = project.review("--json")
    for result in (unrecorded, misconfigured):
        assert (result.exit_code, result.stdout) == (2, ""), result.output
        assert result.stderr
