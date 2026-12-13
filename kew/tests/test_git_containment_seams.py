"""Boundary tests for host Git containment, untrusted checkouts, and output scans."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kew import subprocess_utils
from kew.audit import Actor
from kew.config import DispatchConfig
from kew.graph.driver.merge_queue import _changed_paths
from kew.publication_attest import attest_published_head, record_head_attestation
from kew.publication_credentials import (
    CredentialPublicationRefused,
    recorded_head_producer_with_credentials,
)
from kew.publication_filter import protected_path_reason
from kew.publication_scan import (
    OutputScan,
    OutputScanTarget,
    ScanFinding,
    record_output_scan,
)
from kew.readiness import (
    Containment,
    RealizedLaunchBoundary,
    compose_realized_profile,
    compose_route_profile,
)
from kew.review_dispatch import materialize_reviewer_worktree, read_gate_paths
from kew.run_store import RunRecord, SqliteRunStore
from kew.service.verbs import finalize_publication_run
from kew.worktree import (
    _apply_resolve_strategy,
    _checkout_changed_paths,
    _publication_ahead_count,
    _record_checkout_intent,
    clone_local_checkout,
    operator_commit_on_base,
    operator_commit_parents,
    scan_operator_published_head,
)


@pytest.fixture(autouse=True)
def _allow_git_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    git_path = shutil.which("git")
    assert git_path is not None
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "git", git_path)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = dict(os.environ if env is None else env)
    merged_env.setdefault("GIT_AUTHOR_NAME", "test")
    merged_env.setdefault("GIT_AUTHOR_EMAIL", "test@invalid.local")
    merged_env.setdefault("GIT_COMMITTER_NAME", "test")
    merged_env.setdefault("GIT_COMMITTER_EMAIL", "test@invalid.local")
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=merged_env,
    )
    return proc.stdout.strip()


def _init_repo(
    path: Path, *, initial_file: str = "a.txt", content: str = "one\n"
) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main", "--quiet")
    (path / initial_file).write_text(content, encoding="utf-8")
    _git(path, "add", initial_file)
    _git(path, "commit", "-m", "init", "--quiet")
    return _git(path, "rev-parse", "HEAD")


def _make_poison_script(path: Path, marker: Path) -> Path:
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_checkout_changed_paths_blocks_poisoned_working_tree_drivers_and_fails_closed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "worktree"
    head_sha = _init_repo(repo)
    marker = tmp_path / "executed.marker"
    poison = _make_poison_script(tmp_path / "poison.sh", marker)

    (repo / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-m", "attrs", "--quiet")
    head_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "a.txt").write_text("modified\n", encoding="utf-8")
    _git(repo, "config", "filter.evil.clean", str(poison))
    _git(repo, "config", "diff.external", str(poison))

    changed = _checkout_changed_paths(repo, head_sha)

    assert changed == frozenset({"a.txt"})
    assert not marker.exists()

    (repo / ".git" / "config").write_text("[broken\n", encoding="utf-8")
    assert _checkout_changed_paths(repo, head_sha) is None


def test_untrusted_checkout_materialization_ignores_ambient_global_config_and_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ambient.marker"
    poison = _make_poison_script(tmp_path / "ambient-poison.sh", marker)
    template_dir = tmp_path / "templates"
    hooks_dir = template_dir / "hooks"
    hooks_dir.mkdir(parents=True)
    _make_poison_script(hooks_dir / "post-checkout", marker)

    source = tmp_path / "source"
    base_sha = _init_repo(source)
    _git(source, "checkout", "-b", "pr-branch", "--quiet")
    (source / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
    (source / "payload.bin").write_text("binary-like\n", encoding="utf-8")
    _git(source, "add", ".gitattributes", "payload.bin")
    _git(source, "commit", "-m", "pr change", "--quiet")
    head_sha = _git(source, "rev-parse", "HEAD")

    _git(source, "checkout", "main", "--quiet")
    (source / "main_only.txt").write_text("main update\n", encoding="utf-8")
    _git(source, "add", "main_only.txt")
    _git(source, "commit", "-m", "advance main", "--quiet")
    new_base_sha = _git(source, "rev-parse", "HEAD")

    global_cfg = tmp_path / "global.gitconfig"
    global_cfg.write_text(
        f"[init]\n\ttemplateDir = {template_dir}\n"
        f"[diff]\n\texternal = {poison}\n"
        f'[filter "lfs"]\n\tsmudge = {poison}\n\tclean = {poison}\n\trequired = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    monkeypatch.setenv("KEW_WORK_DIR", str(tmp_path / "kew-work"))

    cloned = tmp_path / "cloned"
    clone_local_checkout(source, cloned, (new_base_sha, head_sha))
    assert not marker.exists()

    reviewer_dir = materialize_reviewer_worktree(source, head_sha, base_sha)
    cfg = DispatchConfig.model_validate({"epic": {"merge_gate_paths": ["payload.bin"]}})
    assert read_gate_paths(reviewer_dir, cfg) == ("payload.bin",)
    assert _changed_paths(reviewer_dir, base_sha=base_sha, head_oid=head_sha) == [
        ".gitattributes",
        "payload.bin",
    ]
    assert not marker.exists()

    _git(
        cloned,
        "checkout",
        "-B",
        "pr-branch",
        head_sha,
        "--quiet",
        env={k: v for k, v in os.environ.items() if k != "GIT_CONFIG_GLOBAL"}
        | {"GIT_CONFIG_GLOBAL": os.devnull},
    )
    _git(cloned, "update-ref", "refs/remotes/origin/main", new_base_sha)
    assert not marker.exists()
    conflict = _apply_resolve_strategy(
        worktree_dir=cloned, base_branch="main", strategy="merge"
    )
    assert conflict is None
    assert not marker.exists()


def test_legacy_checkout_intent_and_ahead_count_ignore_poisoned_worktree_config(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "wt"
    base_sha = _init_repo(repo)
    _git(repo, "checkout", "-b", "agent/issue-7", "--quiet")
    (repo / "b.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-m", "agent work", "--quiet")
    head_sha = _git(repo, "rev-parse", "HEAD")

    marker = tmp_path / "legacy.marker"
    poison = _make_poison_script(tmp_path / "legacy-poison.sh", marker)
    _git(repo, "config", "core.fsmonitor", str(poison))
    _git(repo, "config", "remote.origin.uploadpack", str(poison))

    assert _publication_ahead_count(repo, "agent/issue-7", remote_sha=base_sha) == 1

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        _seed_contained_run(
            store, run_id="run-legacy", branch="agent/issue-7", status="running"
        )
        _record_checkout_intent(
            repo,
            store=store,
            run_id="run-legacy",
            item_id="7",
            branch="agent/issue-7",
            expected_remote_sha=base_sha,
        )
        intents = store.list_audit_events(event="publication_intent")
        assert len(intents) == 1
        assert intents[0].payload["commit_sha"] == head_sha
    assert not marker.exists()


def test_gitmodules_is_protected_and_flagged_for_review() -> None:
    assert protected_path_reason(".gitmodules") is not None
    assert protected_path_reason("nested/.gitmodules") is not None


def _seed_contained_run(
    store: SqliteRunStore,
    *,
    run_id: str,
    branch: str,
    status: str = "awaiting_publication",
) -> None:
    store.save(
        RunRecord(
            run_id=run_id,
            issue_num=7,
            item_id="7",
            branch=branch,
            status=status,  # type: ignore[arg-type]
            exit_code=0,
            started_at=datetime(2026, 12, 12, 1, tzinfo=UTC),
            finished_at=datetime(2026, 12, 12, 2, tzinfo=UTC),
            attempt_number=1,
            container_name="kew-7",
            runner_name="claude-code",
            model="claude-opus-5",
        )
    )
    store.record_route_profile(
        compose_realized_profile(
            run_id=run_id,
            attempt_number=1,
            route=compose_route_profile(
                runner="claude-code", requested_model="claude-opus-5"
            ),
            boundary=RealizedLaunchBoundary(
                containment=Containment.CONTAINED,
                image_ref="kew-agent:latest",
                image_id="sha256:" + "a" * 64,
                auth_path="env:ANTHROPIC_API_KEY",
            ),
        )
    )


def test_published_head_attestation_and_finalize_enforce_output_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_val = "q" * 24
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret_val)

    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main", "--quiet")

    operator = tmp_path / "operator"
    base_sha = _init_repo(operator)
    _git(operator, "remote", "add", "origin", str(origin))
    _git(operator, "push", "-u", "origin", "main", "--quiet")

    _git(operator, "checkout", "-b", "agent/issue-7", "--quiet")
    (operator / "clean.txt").write_text("clean content\n", encoding="utf-8")
    _git(operator, "add", "clean.txt")
    _git(operator, "commit", "-m", "clean change", "--quiet")
    clean_sha = _git(operator, "rev-parse", "HEAD")
    _git(operator, "push", "-u", "origin", "agent/issue-7", "--quiet")

    (operator / "leak.txt").write_text(f"token={secret_val}\n", encoding="utf-8")
    _git(operator, "add", "leak.txt")
    _git(operator, "commit", "-m", "leaked secret", "--quiet")
    leaked_sha = _git(operator, "rev-parse", "HEAD")

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        _seed_contained_run(store, run_id="run-clean", branch="agent/issue-7")

        record_head_attestation(
            store,
            run_id="run-clean",
            item_id="7",
            branch="agent/issue-7",
            commit_sha=clean_sha,
            parent_shas=(base_sha,),
            actor=Actor("human", "owner"),
        )
        with pytest.raises(CredentialPublicationRefused) as missing:
            recorded_head_producer_with_credentials(
                store, branch="agent/issue-7", head_sha=clean_sha
            )
        assert missing.value.reason == "credential_scan_missing"

        finalized = finalize_publication_run(
            store,
            run_id="run-clean",
            config=DispatchConfig(),
            remote_head=lambda branch: clean_sha,
            scan_head=lambda branch, sha: scan_operator_published_head(
                store,
                run_id="run-clean",
                branch=branch,
                head_sha=sha,
                base_branch="main",
                repo_root=operator,
            ),
        )
        assert finalized.status == "success"
        assert (
            recorded_head_producer_with_credentials(
                store, branch="agent/issue-7", head_sha=clean_sha
            )
            == "run-clean"
        )

        _git(operator, "push", "origin", "agent/issue-7", "--quiet")
        with pytest.raises(CredentialPublicationRefused) as leaked_attest:
            attest_published_head(
                store,
                branch="agent/issue-7",
                head_sha=leaked_sha,
                item_id="7",
                base_branch="main",
                remote_head=lambda branch: leaked_sha,
                commit_parents=lambda commit: operator_commit_parents(operator, commit),
                commit_on_base=lambda commit, base: operator_commit_on_base(
                    operator, commit, base
                ),
                scan_head=lambda prod, branch, sha, base: scan_operator_published_head(
                    store,
                    run_id=prod,
                    producer_run_id=prod,
                    branch=branch,
                    head_sha=sha,
                    base_branch=base,
                    repo_root=operator,
                ),
            )
        assert leaked_attest.value.reason == "credential_already_published"
        assert not [
            e
            for e in store.list_audit_events(event="publication_head_attested")
            if e.payload.get("commit_sha") == leaked_sha
        ]

        _seed_contained_run(store, run_id="run-leaked", branch="agent/issue-7")
        with pytest.raises(CredentialPublicationRefused) as leaked_finalize:
            finalize_publication_run(
                store,
                run_id="run-leaked",
                config=DispatchConfig(),
                remote_head=lambda branch: leaked_sha,
                scan_head=lambda branch, sha: scan_operator_published_head(
                    store,
                    run_id="run-leaked",
                    branch=branch,
                    head_sha=sha,
                    base_branch="main",
                    repo_root=operator,
                ),
            )
        assert leaked_finalize.value.reason == "credential_already_published"
        assert store.get("run-leaked").status == "awaiting_publication"

        record_output_scan(
            store,
            run_id="run-clean",
            attempt_number=1,
            item_id="7",
            target=OutputScanTarget(
                repository=operator, base_sha=base_sha, head_sha=leaked_sha
            ),
            result=OutputScan(
                verdict="found",
                files_scanned=1,
                matches={"ANTHROPIC_API_KEY": 1},
                findings=(ScanFinding("ANTHROPIC_API_KEY", "blob", "value_raw", 1),),
            ),
            already_published=True,
        )
        record_head_attestation(
            store,
            run_id="run-clean",
            item_id="7",
            branch="agent/issue-7",
            commit_sha=leaked_sha,
            parent_shas=(clean_sha,),
            actor=Actor("human", "owner"),
        )
        with pytest.raises(CredentialPublicationRefused) as found_head:
            recorded_head_producer_with_credentials(
                store, branch="agent/issue-7", head_sha=leaked_sha
            )
        assert found_head.value.reason == "credential_in_output"
