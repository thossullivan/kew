"""End-to-end boundary tests for `kew govern` and `kew shadow` CLI commands."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kew.cli import app

runner = CliRunner()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("x = 1\n")
    (repo / "specs").mkdir()
    (repo / "specs" / "Budget.lean").write_text(
        "theorem ok (a : Nat) : a = a := by\n  rfl\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")


def test_govern_classify_routine_branch_passes_with_satisfied_proofs(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/routine")
    (repo / "app.py").write_text("x = 2\n")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "update app")

    result = runner.invoke(
        app,
        [
            "govern",
            "classify",
            "--repo-dir",
            str(repo),
            "--base",
            "main",
            "--head",
            "HEAD",
            "--satisfied",
            "static,held_out_base,invariants,adversarial_review",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["tier"] == "routine"
    assert payload["eligible_for_auto_merge"] is True
    assert payload["integrity_flags"] == []


def test_govern_classify_flags_formal_cheat_and_forces_critical(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/formal-cheat")
    (repo / "specs" / "Budget.lean").write_text(
        "theorem ok (a : Nat) : a = a + 1 := by\n  sorry\n"
    )
    _git(repo, "add", "specs/Budget.lean")
    _git(repo, "commit", "-m", "cheat proof")

    result = runner.invoke(
        app,
        [
            "govern",
            "classify",
            "--repo-dir",
            str(repo),
            "--base",
            "main",
            "--head",
            "HEAD",
            "--satisfied",
            "static,held_out_base,invariants,security_gate,adversarial_review_x2",
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["tier"] == "critical"
    assert payload["eligible_for_auto_merge"] is False
    assert "formal_cheat_added" in payload["integrity_flags"]
    assert "formal_spec_modified" in payload["integrity_flags"]


def test_govern_shadow_policy_records_and_shadow_report_reads_it(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    (repo / "kew.toml").write_text(
        '[project]\nname = "demo"\n[logging]\ndir = "./logs/dispatch"\n'
    )
    _git(repo, "checkout", "-b", "feat/shadow")
    (repo / "app.py").write_text("x = 3\n")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "shadow edit")
    monkeypatch.chdir(repo)

    rec_res = runner.invoke(
        app,
        [
            "govern",
            "shadow-policy",
            "--item",
            "101",
            "--repo-dir",
            str(repo),
            "--base",
            "main",
            "--head",
            "HEAD",
            "--satisfied",
            "static,held_out_base,invariants,adversarial_review",
            "--record",
            "--json",
        ],
    )
    assert rec_res.exit_code == 0, rec_res.output
    obs = json.loads(rec_res.stdout)
    assert obs["shadow_decision"] == "WOULD_AUTO_MERGE"
    assert obs["agreement"] == "looser"

    rep_res = runner.invoke(app, ["shadow", "report", "--kind", "policy", "--json"])
    assert rep_res.exit_code == 0, rep_res.output
    summary = json.loads(rep_res.stdout)
    assert summary["total_observations"] == 1
    assert summary["would_auto_merge_count"] == 1
    assert summary["promotion_ready"] is False


def test_shadow_settle_records_pr_outcome_once_in_policy_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    (tmp_path / "kew.toml").write_text(
        '[project]\nname = "demo"\n[logging]\ndir = "./observations"\n'
    )
    monkeypatch.chdir(tmp_path)
    pr_url = "https://github.com/example/demo/pull/101"
    record = runner.invoke(
        app,
        ["govern", "shadow-policy", "--item", "101", "--pr-url", pr_url, "--record"],
    )
    assert record.exit_code == 0, record.output

    settle = ["shadow", "settle", "--pr-url", pr_url, "--outcome"]
    result = runner.invoke(app, [*settle, "clean_merge", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "schema": 1,
        "pr_url": pr_url,
        "outcome": "clean_merge",
        "updated": 1,
        "journal_path": str(
            tmp_path.resolve() / "observations" / "shadow-observations.jsonl"
        ),
    }

    repeat = runner.invoke(app, [*settle, "closed"])
    assert repeat.exit_code == 0, repeat.output
    assert "0 observations" in repeat.stdout
    assert pr_url in repeat.stdout
    assert "closed" in repeat.stdout

    report = runner.invoke(app, ["shadow", "report", "--kind", "policy", "--json"])
    assert report.exit_code == 0, report.output
    summary = json.loads(report.stdout)
    assert summary["settled_observations"] == 1
    assert summary["clean_merge_count"] == 1


@pytest.mark.parametrize(
    ("pr_url", "outcome", "invalid_option"),
    [
        ("https://github.com/example/demo/pull/101", "merged", "--outcome"),
        ("", "clean_merge", "--pr-url"),
        ("   ", "reverted", "--pr-url"),
    ],
)
def test_shadow_settle_rejects_invalid_input(
    pr_url: str, outcome: str, invalid_option: str
) -> None:
    result = runner.invoke(
        app, ["shadow", "settle", "--pr-url", pr_url, "--outcome", outcome]
    )
    assert result.exit_code == 2
    assert invalid_option in result.output


def test_govern_classify_loads_kew_toml_from_repo_dir_outside_cwd(
    tmp_path: Path, monkeypatch
) -> None:
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    repo = tmp_path / "target-repo"
    repo.mkdir()
    _init_repo(repo)
    (repo / "kew.toml").write_text(
        '[project]\nname = "target"\n'
        '[policy.tiers.critical]\npaths = ["custom_critical/**"]\n'
    )
    _git(repo, "add", "kew.toml")
    _git(repo, "commit", "-m", "add config")
    _git(repo, "checkout", "-b", "feat/custom-critical")
    (repo / "custom_critical").mkdir()
    (repo / "custom_critical" / "rule.py").write_text("VALUE = 1\n")
    _git(repo, "add", "custom_critical/rule.py")
    _git(repo, "commit", "-m", "touch custom critical path")

    result = runner.invoke(
        app,
        [
            "govern",
            "classify",
            "--repo-dir",
            str(repo),
            "--base",
            "main",
            "--head",
            "HEAD",
            "--satisfied",
            "static,held_out_base,invariants,adversarial_review",
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["tier"] == "critical"
    assert payload["escalation_reasons"] == ["critical_path:custom_critical/rule.py"]
