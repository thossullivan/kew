"""Boundary tests for onboarding, resolve/ci-fix, redaction, and guard hooks."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kew import (
    ci_fix,
    drive_requests,
    onboarding,
    resolve,
    resolve_checks,
    run_requests,
    sandbox,
    security,
    subprocess_utils,
)
from kew.config import DispatchConfig
from kew.graph.driver import pre_review_gate
from kew.run_store import RunRecord, SqliteRunStore


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_branch(tmp_path: Path, branch: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_kew_init_fx_writes_default_openrouter_model_for_doctor_and_runner() -> None:
    detection = onboarding.Detection(
        repo="owner/repo",
        runtime="docker",
        runners=("fx",),
        ci="pytest",
        format=None,
    )
    chosen = onboarding.choose(detection, {onboarding.RUNNER_FIELD: "fx"})
    assert chosen[onboarding.RUNNER_FIELD] == "fx"
    assert chosen[onboarding.MODEL_FIELD] == onboarding.DEFAULT_FX_MODEL
    rendered = onboarding.render_toml(onboarding.minimal_values(chosen))
    config = onboarding.validate_toml(rendered)
    assert config.agent.runner == "fx"
    assert config.agent.model.startswith("openrouter/")

    explicit = onboarding.choose(
        detection,
        {
            onboarding.RUNNER_FIELD: "fx",
            onboarding.MODEL_FIELD: "openrouter/openai/gpt-5.4",
        },
    )
    assert explicit[onboarding.MODEL_FIELD] == "openrouter/openai/gpt-5.4"


def test_resolve_identity_and_budget_respect_linear_and_custom_branch_prefix(
    tmp_path: Path,
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        linear_config = DispatchConfig()
        linear_config.tracker.type = "linear"
        linear_config.branches.prefix = "agent/issue-"
        linear_config.budget.per_issue_usd = 1.0
        linear_ctx = resolve._ResolveContext(
            branch_name="agent/issue-sfd-12",
            base_branch="main",
            head_sha="a" * 40,
            pr_title="Fix SFD-12",
            pr_body="Linear PR",
            pr_state="OPEN",
            mergeable="CONFLICTING",
        )
        assert (
            resolve._resolve_item_id(store, linear_ctx, None, config=linear_config)
            == "SFD-12"
        )

        spent = RunRecord(
            run_id="run-sfd-12",
            issue_num=0,
            item_id="SFD-12",
            branch="agent/issue-sfd-12",
            status="success",
            exit_code=0,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            estimated_cost_usd=2.5,
        )
        store.save(spent)

        from kew.budget import BudgetExceeded, check_budget

        with pytest.raises(BudgetExceeded):
            check_budget(store, linear_config.budget, 77, item_id="SFD-12")

        gh_config = DispatchConfig()
        gh_config.tracker.type = "github"
        gh_config.branches.prefix = "kew/"
        gh_ctx = resolve._ResolveContext(
            branch_name="kew/42",
            base_branch="main",
            head_sha="b" * 40,
            pr_title="Custom prefix PR",
            pr_body="No closes marker",
            pr_state="OPEN",
            mergeable="CONFLICTING",
        )
        issue_num, _ = resolve._resolve_source_identity(
            store, gh_ctx, 99, config=gh_config
        )
        assert issue_num == 42
        assert resolve._resolve_item_id(store, gh_ctx, None, config=gh_config) == "42"
    finally:
        store.close()


def test_ci_fix_resolves_custom_github_prefix_and_redacts_ci_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_num, item_id = ci_fix._resolve_ci_fix_work(
        pr_body="Fixes failure",
        branch_name="kew/42",
        store=None,
        fallback_issue_number=999,
        provider="github",
        branch_prefix="kew/",
    )
    assert issue_num == 42
    assert item_id == "42"

    token = "Bearer " + "x" * 32
    url_secret = "https://alice:" + "s" * 24 + "@github.com/org/repo.git"
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"#!/bin/sh\nprintf 'Authorization: {token}\\nfatal: {url_secret}\\n'\n"
    )
    fake_gh.chmod(0o755)
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "gh", str(fake_gh))

    extracted = ci_fix.extract_ci_log(run_id="12345", repo="owner/repo")
    assert "x" * 32 not in extracted
    assert "s" * 24 not in extracted

    failed_logs = ci_fix.extract_failed_logs(run_id="12345", repo="owner/repo")
    assert "x" * 32 not in failed_logs
    assert "s" * 24 not in failed_logs

    prompt = ci_fix.build_ci_fix_prompt(
        pr_number=12,
        issue_number=42,
        issue_title="Fix build",
        branch_name="kew/42",
        ci_log=f"Authorization: {token}\nfatal: {url_secret}\n",
        attempt=1,
        max_attempts=3,
        config=DispatchConfig(),
    )
    assert "x" * 32 not in prompt
    assert "s" * 24 not in prompt


def test_resolve_checks_and_pre_review_gate_honor_routed_runner() -> None:
    config = DispatchConfig.model_validate(
        {
            "agent": {"runner": ""},
            "routing": {
                "default": {
                    "runner": "fx",
                    "model": "openrouter/anthropic/claude-sonnet-4-6",
                }
            },
        }
    )
    assert resolve_checks._check_image_runner(config) == "fx"
    assert pre_review_gate._check_image_runner(config) == "fx"


def test_drive_and_run_requests_redact_credentials_before_persisting(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "logs"
    req_dir = log_dir / drive_requests.REQUEST_LOG_DIR
    req_dir.mkdir(parents=True)
    log_file = req_dir / "req-1.log"
    secret = "x" * 32
    url_secret = "s" * 24
    log_file.write_text(
        f"Authorization: Bearer {secret}\n"
        f"clone https://bot:{url_secret}@github.com/org/repo.git failed\n"
    )

    tail = drive_requests._tail(str(log_file), log_dir)
    assert secret not in tail
    assert url_secret not in tail

    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        queued, _ = run_requests.queue(
            store,
            "kew dispatch 10",
            item_id="10",
            operator="operator",
            source="web",
        )
        claimed = run_requests.claim(
            store, queued, drive="drive-1", host="host-1", log=str(log_file)
        )
        assert claimed is not None
        finished = run_requests.finish(
            store,
            claimed,
            exit_code=1,
            detail=f"Authorization: Bearer {secret}",
        )
        assert finished is not None
        assert finished.detail is not None
        assert secret not in finished.detail
        raw_meta = store.get_meta(f"{run_requests.REQUEST_PREFIX}{queued.id}")
        assert raw_meta is not None
        assert secret not in raw_meta
    finally:
        store.close()


def test_security_guard_admits_custom_prefix_and_assigned_branch_but_blocks_main(
    tmp_path: Path,
) -> None:
    config = DispatchConfig()
    config.branches.prefix = "kew/"
    hook = tmp_path / "security-guard.sh"
    security.generate_security_hook(hook, config)

    custom_repo = _init_repo_with_branch(tmp_path / "custom", "kew/42")
    assert sandbox.checked_out_branch(custom_repo) == "kew/42"

    payload = json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "git commit --allow-empty -m test"},
        }
    )

    def _run_guard(cwd: Path, env_extra: dict[str, str]) -> str:
        env = {**os.environ, **env_extra}
        res = subprocess.run(
            ["bash", str(hook)],
            input=payload,
            text=True,
            capture_output=True,
            cwd=str(cwd),
            env=env,
            check=False,
        )
        return res.stdout

    custom_out = _run_guard(
        custom_repo,
        {"AGENT_ASSIGNED_WORKTREE": str(custom_repo.resolve())},
    )
    assert "deny" not in custom_out

    ext_repo = _init_repo_with_branch(tmp_path / "ext", "feature/external-pr")
    assert sandbox.checked_out_branch(ext_repo) == "feature/external-pr"
    ext_denied = _run_guard(
        ext_repo,
        {"AGENT_ASSIGNED_WORKTREE": str(ext_repo.resolve())},
    )
    assert "deny" in ext_denied
    ext_allowed = _run_guard(
        ext_repo,
        {
            "AGENT_ASSIGNED_WORKTREE": str(ext_repo.resolve()),
            "AGENT_ASSIGNED_BRANCH": "feature/external-pr",
        },
    )
    assert "deny" not in ext_allowed

    main_repo = _init_repo_with_branch(tmp_path / "main-box", "main")
    main_denied = _run_guard(
        main_repo,
        {
            "AGENT_ASSIGNED_WORKTREE": str(main_repo.resolve()),
            "AGENT_ASSIGNED_BRANCH": "main",
        },
    )
    assert "deny" in main_denied

    custom_base_config = DispatchConfig()
    custom_base_config.branches.prefix = "kew/"
    custom_base_config.branches.base = "develop"
    custom_base_hook = tmp_path / "security-guard-develop.sh"
    security.generate_security_hook(custom_base_hook, custom_base_config)
    develop_repo = _init_repo_with_branch(tmp_path / "dev-box", "develop")
    dev_res = subprocess.run(
        ["bash", str(custom_base_hook)],
        input=payload,
        text=True,
        capture_output=True,
        cwd=str(develop_repo),
        env={
            **os.environ,
            "AGENT_ASSIGNED_WORKTREE": str(develop_repo.resolve()),
            "AGENT_ASSIGNED_BRANCH": "develop",
        },
        check=False,
    )
    assert "deny" in dev_res.stdout


def test_checked_out_branch_refuses_symlinks_and_forged_gitdir(tmp_path: Path) -> None:
    real_repo = _init_repo_with_branch(tmp_path / "real", "feature/real")
    sym_dir = tmp_path / "sym-checkout"
    sym_dir.mkdir()
    (sym_dir / ".git").symlink_to(real_repo / ".git")
    assert sandbox.checked_out_branch(sym_dir) is None

    forged = tmp_path / "forged-checkout"
    forged.mkdir()
    fake_gitdir = tmp_path / "fake-gitdir"
    fake_gitdir.mkdir()
    (fake_gitdir / "HEAD").write_text("ref: refs/heads/feature/spoofed\n")
    (forged / ".git").write_text(f"gitdir: {fake_gitdir}\n")
    assert sandbox.checked_out_branch(forged) is None


def test_remediation_auto_fallback_admits_openrouter_provisioning_key_for_fx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kew.inference_transport import resolve_inference_transport
    from kew.remediation_containment import _resolve_remediation_credential
    from kew.runners.fx import FxRunner

    monkeypatch.delenv("KEW_FX_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "or-prov-" + "p" * 24)
    config = DispatchConfig()
    config.sandbox.enabled = "auto"
    transport = resolve_inference_transport(
        config, FxRunner(), "openrouter/anthropic/claude-sonnet-4-6"
    )
    result = _resolve_remediation_credential(
        config,
        "fx",
        "kew-agent-fx:latest",
        store=None,
        inference_transport=transport,
    )
    assert "no fx credential" not in (result.reason or "")
