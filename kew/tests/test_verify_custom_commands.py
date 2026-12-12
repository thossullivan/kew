"""Repo-agnostic ``kew verify`` via ``[verify] commands`` and ``[verify] workdir``.

Runs real git bundles through :class:`~kew.hosts.LocalProvider` and a real
:class:`~kew.run_store.SqliteRunStore` with zero internal mocks.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from kew import subprocess_utils
from kew.config import CommandsConfig, DispatchConfig, VerifyConfig
from kew.merge_verify import (
    VERIFY_EVENT,
    VerifyRefused,
    custom_verify_script,
    effective_verify_commands,
    run_verify,
)
from kew.run_store import SqliteRunStore

_GIT = ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test"]


@pytest.fixture(autouse=True)
def _register_git_and_sh() -> None:
    for tool in ("git", "sh"):
        subprocess_utils._register_optional_tool(tool)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [*_GIT, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _minimal_external_repo(root: Path) -> Path:
    """A standalone git repository with none of kew's own monorepo layout."""
    repo = root / "external-app"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "marker.txt").write_text("inside-pkg\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


class TestVerifyConfigCustomFields:
    def test_defaults_preserve_builtin_mode(self) -> None:
        cfg = VerifyConfig()
        assert cfg.commands == []
        assert cfg.workdir == "."

    @pytest.mark.parametrize("bad_command", ["", "   ", "\t\n"])
    def test_rejects_blank_commands(self, bad_command: str) -> None:
        with pytest.raises(ValidationError, match="verify.commands"):
            VerifyConfig(commands=[bad_command])

    @pytest.mark.parametrize(
        "bad_workdir",
        ["", "   ", "/etc", "../outside", "a/../../b", "sub\ndir"],
    )
    def test_rejects_unsafe_workdir(self, bad_workdir: str) -> None:
        with pytest.raises(ValidationError, match="verify.workdir"):
            VerifyConfig(workdir=bad_workdir)

    @pytest.mark.parametrize("good_workdir", [".", "backend", "apps/web"])
    def test_accepts_relative_workdir(self, good_workdir: str) -> None:
        cfg = VerifyConfig(workdir=good_workdir)
        assert cfg.workdir == good_workdir


class TestCustomVerifyScript:
    def test_renders_portable_script_without_kew_monorepo_paths(self) -> None:
        script = custom_verify_script(
            ["ruff check .", "pytest -q"],
            workdir="backend",
        )
        assert "set -eu" in script
        assert "cd backend" in script
        assert "ruff check ." in script
        assert "pytest -q" in script
        assert "cd kew" not in script
        assert "scripts/verify.sh" not in script
        assert "cd ../frontend" not in script
        assert "scan-agent-image.sh" not in script


class TestCustomVerifyEndToEnd:
    def test_passes_on_non_kew_repo_and_records_audit_receipt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _minimal_external_repo(tmp_path)
        py = sys.executable
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_not_leak_to_verify")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
        cfg = DispatchConfig(
            verify=VerifyConfig(
                host="local",
                commands=[
                    f"{py} -c 'import os, pathlib; "
                    'assert pathlib.Path("app.py").is_file(); '
                    'assert "GITHUB_TOKEN" not in os.environ; '
                    'assert "ANTHROPIC_API_KEY" not in os.environ; '
                    'print("EXTERNAL_OK")\''
                ],
            )
        )
        cfg.logging.dir = str(tmp_path / "logs")
        (tmp_path / "logs").mkdir()
        with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")) as store:
            _, result = run_verify(cfg, store=store, repo_root=repo)
            events = store.list_audit_events(event=VERIFY_EVENT)

        assert result.outcome == "passed", result.log
        assert result.exit_code == 0
        assert "EXTERNAL_OK" in result.log
        assert result.receipt is not None
        assert len(events) == 1
        assert events[0].payload["outcome"] == "passed"

    def test_stops_on_failing_command_and_records_failure(self, tmp_path: Path) -> None:
        repo = _minimal_external_repo(tmp_path)
        py = sys.executable
        cfg = DispatchConfig(
            verify=VerifyConfig(
                host="local",
                commands=[
                    f"{py} -c 'print(\"STEP_ONE\")'",
                    f"{py} -c 'import sys; sys.exit(3)'",
                    f"{py} -c 'print(\"NEVER_RUNS\")'",
                ],
            )
        )
        cfg.logging.dir = str(tmp_path / "logs")
        (tmp_path / "logs").mkdir()
        with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")) as store:
            _, result = run_verify(cfg, store=store, repo_root=repo)
            events = store.list_audit_events(event=VERIFY_EVENT)

        assert result.outcome == "failed"
        assert result.exit_code == 3
        assert "STEP_ONE" in result.log
        assert "NEVER_RUNS" not in result.log
        assert len(events) == 1
        assert events[0].payload["outcome"] == "failed"

    def test_runs_inside_configured_workdir(self, tmp_path: Path) -> None:
        repo = _minimal_external_repo(tmp_path)
        py = sys.executable
        cfg = DispatchConfig(
            verify=VerifyConfig(
                host="local",
                workdir="pkg",
                commands=[
                    f"{py} -c 'import pathlib; "
                    'text = pathlib.Path("marker.txt").read_text().strip(); '
                    'assert text == "inside-pkg"; '
                    'print("WORKDIR_OK")\''
                ],
            )
        )
        cfg.logging.dir = str(tmp_path / "logs")
        (tmp_path / "logs").mkdir()
        with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")) as store:
            _, result = run_verify(cfg, store=store, repo_root=repo)

        assert result.outcome == "passed", result.log
        assert "WORKDIR_OK" in result.log

    def test_falls_back_to_commands_ci_in_external_repo_without_verify_commands(
        self, tmp_path: Path
    ) -> None:
        repo = _minimal_external_repo(tmp_path)
        py = sys.executable
        cfg = DispatchConfig(
            commands=CommandsConfig(ci=f"{py} -c 'print(\"FALLBACK_CI_OK\")'"),
            verify=VerifyConfig(host="local"),
        )
        cfg.logging.dir = str(tmp_path / "logs")
        (tmp_path / "logs").mkdir()
        assert effective_verify_commands(cfg, repo) == (cfg.commands.ci,)
        with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")) as store:
            _, result = run_verify(cfg, store=store, repo_root=repo)
            events = store.list_audit_events(event=VERIFY_EVENT)

        assert result.outcome == "passed", result.log
        assert "FALLBACK_CI_OK" in result.log
        assert len(events) == 1
        assert events[0].payload["outcome"] == "passed"

    def test_refuses_external_repo_with_neither_verify_commands_nor_ci(
        self, tmp_path: Path
    ) -> None:
        repo = _minimal_external_repo(tmp_path)
        cfg = DispatchConfig(
            commands=CommandsConfig(ci=""),
            verify=VerifyConfig(host="local"),
        )
        cfg.logging.dir = str(tmp_path / "logs")
        (tmp_path / "logs").mkdir()
        with pytest.raises(VerifyRefused, match=r"\[verify\] commands"):
            run_verify(cfg, store=None, repo_root=repo)
