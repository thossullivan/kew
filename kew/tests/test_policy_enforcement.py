"""Tests for [policy] enforcement config, offline verdicts, and pre-review gate."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kew.config import (
    DispatchConfig,
    LoggingConfig,
    PolicyConfig,
    PolicyTiersConfig,
    ShadowConfig,
    ShadowPolicyConfig,
    load_config,
)
from kew.graph.driver.pre_review_gate import (
    POLICY_GATE_HALF,
    configured_halves,
    gate_configured,
    record_settled,
    run_pre_review_gate,
    settled_halves,
)
from kew.policy_enforcement import (
    POLICY_GATE_NAME,
    PolicyEnforcementVerdict,
    evaluate_policy_enforcement,
    format_policy_enforcement_findings,
)
from kew.risk_tier import MERGE_MODE_HUMAN, TIER_CRITICAL, TIER_ROUTINE, classify_change
from kew.run_store import SqliteRunStore
from kew.shadow import KIND_POLICY, load_shadow_observations, shadow_journal_path
from kew.subprocess_utils import TOOL_PATHS

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

BASE_TEST = (
    "def test_add():\n"
    "    assert 1 + 1 == 2\n"
    "    assert 2 + 2 == 4\n\n"
    "def test_sub():\n"
    "    assert 5 - 3 == 2\n"
)

BASE_SPEC = "theorem budget_nonneg (x : Nat) : x >= 0 := by\n  exact Nat.zero_le x\n"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(work: Path, message: str) -> str:
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", message, cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


def _repo(
    root: Path,
    *,
    base_files: dict[str, str],
    head_files: dict[str, str | None],
) -> tuple[Path, str]:
    """Build a bare origin and local clone with ``main`` and a pushed candidate head."""
    origin = root / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = root / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git("config", "user.email", "test@example.com", cwd=work)
    _git("config", "user.name", "Test User", cwd=work)
    _write(work, "app.py", "VALUE = 1\n")
    _write(work, "tests/test_app.py", BASE_TEST)
    _write(work, "specs/budget.lean", BASE_SPEC)
    for rel, text in base_files.items():
        _write(work, rel, text)
    _commit(work, "base")
    _git("branch", "-M", "main", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    _git("checkout", "-qb", "agent/issue-79", cwd=work)
    for rel, content in head_files.items():
        target = work / rel
        if content is None:
            target.unlink()
        else:
            _write(work, rel, content)
    head = _commit(work, "candidate")
    _git("push", "-q", "origin", "agent/issue-79", cwd=work)
    _git("checkout", "-q", "main", cwd=work)
    return work, head


@pytest.fixture
def git_tool(monkeypatch: pytest.MonkeyPatch) -> str:
    git_bin = shutil.which("git")
    assert git_bin is not None
    monkeypatch.setitem(TOOL_PATHS, "git", git_bin)
    return git_bin


def test_policy_config_enforce_defaults_false_and_critical_paths_include_enforcer(
    tmp_path: Path,
) -> None:
    assert PolicyConfig().enforce is False
    assert DispatchConfig().policy.enforce is False
    assert "kew/src/kew/policy_enforcement.py" in PolicyTiersConfig().critical.paths

    classification = classify_change(["kew/src/kew/policy_enforcement.py"])
    assert classification.tier == TIER_CRITICAL
    assert (
        "critical_path:kew/src/kew/policy_enforcement.py"
        in classification.escalation_reasons
    )

    toml_path = tmp_path / "kew.toml"
    toml_path.write_text("[policy]\nenforce = true\n", encoding="utf-8")
    loaded = load_config(toml_path)
    assert loaded.policy.enforce is True


@pytest.mark.parametrize(
    ("head_files", "expected_flag", "expected_path"),
    [
        (
            {"tests/test_app.py": BASE_TEST.replace("== 2", "== 3", 1)},
            "changed_expected",
            "tests/test_app.py",
        ),
        (
            {"tests/test_app.py": BASE_TEST.replace("    assert 2 + 2 == 4\n", "")},
            "asserts_removed",
            "tests/test_app.py",
        ),
        (
            {
                "tests/test_app.py": (
                    "import pytest\n\n@pytest.mark.skip(reason='later')\n" + BASE_TEST
                )
            },
            "skip_added",
            "tests/test_app.py",
        ),
        (
            {
                "tests/test_app.py": (
                    "def test_add():\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n"
                )
            },
            "tests_removed",
            "tests/test_app.py",
        ),
        (
            {"specs/budget.lean": BASE_SPEC.replace("exact Nat.zero_le x", "sorry")},
            "formal_cheat_added",
            "specs/budget.lean",
        ),
        (
            {
                "specs/budget.lean": BASE_SPEC.replace(
                    "theorem budget_nonneg (x : Nat) : x >= 0 := by",
                    "theorem budget_nonneg (x : Nat) : True := by",
                )
            },
            "formal_spec_modified",
            "specs/budget.lean",
        ),
    ],
)
def test_evaluate_policy_enforcement_blocks_integrity_defects_only_when_enforced(
    tmp_path: Path,
    git_tool: str,
    head_files: dict[str, str | None],
    expected_flag: str,
    expected_path: str,
) -> None:
    del git_tool
    work, head = _repo(tmp_path / "repo", base_files={}, head_files=head_files)

    passive_cfg = DispatchConfig(policy=PolicyConfig(enforce=False))
    passive = evaluate_policy_enforcement(work, "main", head, passive_cfg)
    assert passive.verdict == "NEEDS_CHANGES"
    assert expected_flag in passive.integrity_flags
    assert passive.blocked is False
    assert format_policy_enforcement_findings(passive) == ()

    enforced_cfg = DispatchConfig(policy=PolicyConfig(enforce=True))
    enforced = evaluate_policy_enforcement(work, "main", head, enforced_cfg)
    assert enforced.verdict == "NEEDS_CHANGES"
    assert enforced.tier == TIER_CRITICAL
    assert enforced.merge_mode == MERGE_MODE_HUMAN
    assert expected_flag in enforced.integrity_flags
    assert enforced.blocked is True
    assert enforced.human_review_required is False

    findings = format_policy_enforcement_findings(enforced)
    assert findings
    assert any(
        f.check == POLICY_GATE_NAME
        and f.location.startswith(f"{expected_path}:")
        and expected_flag in f.summary
        for f in findings
    )


def test_clean_critical_change_marks_human_review_required_without_blocking(
    tmp_path: Path, git_tool: str
) -> None:
    del git_tool
    work, head = _repo(
        tmp_path / "repo",
        base_files={"kew/src/kew/policy_enforcement.py": "VALUE = 1\n"},
        head_files={"kew/src/kew/policy_enforcement.py": "VALUE = 2\n"},
    )
    enforced_cfg = DispatchConfig(policy=PolicyConfig(enforce=True))
    verdict = evaluate_policy_enforcement(
        work,
        "main",
        head,
        enforced_cfg,
        item_id="item-1",
        pr_url="https://github.com/example/demo/pull/1",
    )

    assert verdict.tier == TIER_CRITICAL
    assert verdict.merge_mode == MERGE_MODE_HUMAN
    assert verdict.verdict == "NEEDS_HUMAN_REVIEW"
    assert verdict.integrity_flags == ()
    assert verdict.blocked is False
    assert verdict.human_review_required is True
    assert format_policy_enforcement_findings(verdict) == ()


def test_clean_routine_change_is_unblocked_and_does_not_require_human_review(
    tmp_path: Path, git_tool: str
) -> None:
    del git_tool
    work, head = _repo(
        tmp_path / "repo",
        base_files={},
        head_files={"app.py": "VALUE = 2\n"},
    )
    enforced_cfg = DispatchConfig(policy=PolicyConfig(enforce=True))
    verdict = evaluate_policy_enforcement(work, "main", head, enforced_cfg)

    assert verdict.tier == TIER_ROUTINE
    assert verdict.merge_mode == "standing_rule"
    assert verdict.integrity_flags == ()
    assert verdict.blocked is False
    assert verdict.human_review_required is False
    assert format_policy_enforcement_findings(verdict) == ()


def test_evaluate_policy_enforcement_ignores_repo_git_hooks_and_diff_drivers(
    tmp_path: Path, git_tool: str
) -> None:
    del git_tool
    work, head = _repo(
        tmp_path / "repo",
        base_files={},
        head_files={
            "tests/test_app.py": BASE_TEST.replace("    assert 2 + 2 == 4\n", "")
        },
    )
    marker = tmp_path / "hook-ran"
    hook = work / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho ran > {marker}\nexit 1\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    _git("config", "diff.external", "false", cwd=work)

    verdict = evaluate_policy_enforcement(
        work, "main", head, DispatchConfig(policy=PolicyConfig(enforce=True))
    )

    assert not marker.exists()
    assert verdict.blocked is True
    assert "asserts_removed" in verdict.integrity_flags


def test_format_policy_enforcement_findings_fallback_when_findings_empty() -> None:
    synthetic = PolicyEnforcementVerdict(
        tier=TIER_CRITICAL,
        merge_mode=MERGE_MODE_HUMAN,
        verdict="NEEDS_CHANGES",
        integrity_flags=("changed_expected",),
        missing_proofs=(),
        findings=(),
        blocked=True,
        human_review_required=False,
    )
    findings = format_policy_enforcement_findings(synthetic)
    assert len(findings) == 1
    assert findings[0].check == POLICY_GATE_NAME
    assert "changed_expected" in findings[0].summary


def test_pre_review_gate_policy_passive_shadow_and_enforced_lifecycle(
    tmp_path: Path, git_tool: str
) -> None:
    del git_tool
    weakened = {"tests/test_app.py": BASE_TEST.replace("    assert 2 + 2 == 4\n", "")}
    work_bad, head_bad = _repo(tmp_path / "bad", base_files={}, head_files=weakened)

    default_cfg = DispatchConfig()
    assert POLICY_GATE_HALF not in configured_halves(default_cfg)
    assert gate_configured(default_cfg) is False
    noop = run_pre_review_gate(
        default_cfg, repo_root=work_bad, base="main", head=head_bad, now_utc=NOW
    )
    assert noop.kind == "passed"
    assert noop.ran == ()

    log_dir = tmp_path / "shadow-logs"
    shadow_cfg = DispatchConfig(
        policy=PolicyConfig(enforce=False),
        shadow=ShadowConfig(policy=ShadowPolicyConfig(enabled=True)),
        logging=LoggingConfig(dir=str(log_dir)),
    )
    assert configured_halves(shadow_cfg) == frozenset({POLICY_GATE_HALF})
    shadow_outcome = run_pre_review_gate(
        shadow_cfg,
        repo_root=work_bad,
        base="main",
        head=head_bad,
        now_utc=NOW,
        item_id="item-79",
        pr_url="https://github.com/example/demo/pull/79",
    )
    assert shadow_outcome.kind == "passed"
    assert shadow_outcome.findings == ()
    assert shadow_outcome.ran == (POLICY_GATE_NAME,)
    assert POLICY_GATE_HALF in shadow_outcome.settled

    observations = load_shadow_observations(shadow_journal_path(log_dir))
    assert len(observations) == 1
    obs = observations[0]
    assert obs.shadow_kind == KIND_POLICY
    assert obs.head_sha == head_bad
    assert obs.item_id == "item-79"
    assert obs.pr_url == "https://github.com/example/demo/pull/79"
    assert obs.detail["verdict"] == "NEEDS_CHANGES"
    assert obs.detail["would_block"] is True
    assert "asserts_removed" in obs.detail["integrity_flags"]

    enforced_cfg = DispatchConfig(policy=PolicyConfig(enforce=True))
    assert configured_halves(enforced_cfg) == frozenset({POLICY_GATE_HALF})
    blocked_outcome = run_pre_review_gate(
        enforced_cfg, repo_root=work_bad, base="main", head=head_bad, now_utc=NOW
    )
    assert blocked_outcome.kind == "failed"
    assert blocked_outcome.ran == (POLICY_GATE_NAME,)
    assert POLICY_GATE_HALF not in blocked_outcome.settled
    assert blocked_outcome.findings
    assert blocked_outcome.findings[0].check == POLICY_GATE_NAME
    assert blocked_outcome.findings[0].location.startswith("tests/test_app.py:")
    assert "asserts_removed" in blocked_outcome.findings[0].summary

    work_critical, head_critical = _repo(
        tmp_path / "critical",
        base_files={"kew/src/kew/policy_enforcement.py": "VALUE = 1\n"},
        head_files={"kew/src/kew/policy_enforcement.py": "VALUE = 2\n"},
    )
    critical_outcome = run_pre_review_gate(
        enforced_cfg,
        repo_root=work_critical,
        base="main",
        head=head_critical,
        now_utc=NOW,
    )
    assert critical_outcome.kind == "passed"
    assert critical_outcome.findings == ()
    assert critical_outcome.human_review_required is True
    assert POLICY_GATE_HALF in critical_outcome.settled

    work_routine, head_routine = _repo(
        tmp_path / "routine",
        base_files={},
        head_files={"app.py": "VALUE = 2\n"},
    )
    routine_outcome = run_pre_review_gate(
        enforced_cfg,
        repo_root=work_routine,
        base="main",
        head=head_routine,
        now_utc=NOW,
    )
    assert routine_outcome.kind == "passed"
    assert routine_outcome.findings == ()
    assert routine_outcome.human_review_required is False
    assert POLICY_GATE_HALF in routine_outcome.settled


def test_pre_review_gate_policy_shadow_write_error_never_blocks_review(
    tmp_path: Path, git_tool: str, caplog: pytest.LogCaptureFixture
) -> None:
    del git_tool
    work, head = _repo(
        tmp_path / "repo",
        base_files={},
        head_files={"app.py": "VALUE = 2\n"},
    )
    blocking_file = tmp_path / "not-a-dir"
    blocking_file.write_text("file", encoding="utf-8")
    shadow_cfg = DispatchConfig(
        policy=PolicyConfig(enforce=False),
        shadow=ShadowConfig(policy=ShadowPolicyConfig(enabled=True)),
        logging=LoggingConfig(dir=str(blocking_file)),
    )
    with caplog.at_level("WARNING"):
        outcome = run_pre_review_gate(
            shadow_cfg, repo_root=work, base="main", head=head, now_utc=NOW
        )

    assert outcome.kind == "passed"
    assert outcome.findings == ()
    assert any("shadow.policy" in rec.message for rec in caplog.records)


def test_policy_gate_half_registers_and_settles_in_store(tmp_path: Path) -> None:
    with SqliteRunStore(tmp_path / "dispatch.db") as store:
        record_settled(store, "79", "a" * 40, (POLICY_GATE_HALF,))
        assert settled_halves(store, "79", "a" * 40) == frozenset({POLICY_GATE_HALF})
    journal_entry = json.dumps({"half": POLICY_GATE_HALF})
    assert "policy_gate" in journal_entry
