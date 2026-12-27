"""Standing-rule auto-merge decisions against real git repositories and ledgers."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from typer.testing import CliRunner

from kew.cli import app
from kew.config import DispatchConfig, PolicyConfig
from kew.govern_publish import open_publish_ledger
from kew.standing_merge import (
    STANDING_RULE_MERGED_EVENT,
    STANDING_RULE_REFUSED_EVENT,
    StandingMergeRefused,
    evaluate_standing_merge,
    record_standing_merge_decision,
)
from kew.subprocess_utils import preflight_tools

runner = CliRunner()

ROUTINE_PROOFS = ("static", "held_out_base", "invariants", "adversarial_review")
EVERY_PROOF = (
    *ROUTINE_PROOFS,
    "behavioral_ui",
    "security_gate",
    "adversarial_review_x2",
)
PROPERTY_TEST = (
    "from hypothesis import given, settings, strategies as st\n\n\n"
    "@settings(max_examples=200)\n"
    "@given(st.integers())\n"
    "def test_double(n):\n"
    "    assert n + n == 2 * n\n"
    "    assert (n + n) % 2 == 0\n"
)
CHANGES = {
    "routine": {"app.py": "x = 2\n"},
    "elevated": {"frontend/app.ts": "export const x = 2;\n"},
    "critical": {"Makefile": "all:\n"},
    "weakened": {
        "tests/test_app.py": PROPERTY_TEST.replace("    assert (n + n) % 2 == 0\n", "")
    },
}
ENABLED_TOML = (
    '[project]\nname = "demo"\n[logging]\ndir = "./ledger"\n'
    "[policy]\nenforce = true\nstanding_rule_auto_merge = true\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "change")


def _repository(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _commit(
        root,
        {
            "app.py": "x = 1\n",
            "tests/test_app.py": PROPERTY_TEST,
            "kew.toml": ENABLED_TOML,
        },
    )
    for name, files in CHANGES.items():
        _git(root, "checkout", "-q", "-b", name, "main")
        _commit(root, files)
    _git(root, "checkout", "-q", "main")
    return root


@pytest.fixture(autouse=True)
def _git_registered() -> None:
    preflight_tools(required=("git",))


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _repository(tmp_path_factory.mktemp("standing") / "repo")


def _config(
    *,
    enforce: bool = True,
    standing: bool = True,
    tiers: tuple[str, ...] = ("routine",),
) -> DispatchConfig:
    return DispatchConfig(
        policy=PolicyConfig.model_validate(
            {
                "enforce": enforce,
                "standing_rule_auto_merge": standing,
                "auto_merge_tiers": list(tiers),
            }
        )
    )


@dataclass(frozen=True)
class Case:
    """One drawn combination of policy switches, change, CI result and proofs."""

    enforce: bool
    standing: bool
    tiers: tuple[str, ...]
    change: str
    ci_passed: bool
    proofs: tuple[str, ...]


CASES = st.builds(
    Case,
    enforce=st.booleans(),
    standing=st.booleans(),
    tiers=st.sampled_from([("routine",), ("elevated",), ("routine", "elevated")]),
    change=st.sampled_from(sorted(CHANGES)),
    ci_passed=st.booleans(),
    proofs=st.sampled_from([(), ROUTINE_PROOFS[:2], ROUTINE_PROOFS, EVERY_PROOF]),
)


@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(case=CASES)
@example(case=Case(True, True, ("routine",), "routine", True, ROUTINE_PROOFS))
@example(case=Case(True, True, ("elevated",), "elevated", True, EVERY_PROOF))
@example(case=Case(True, True, ("routine",), "elevated", True, EVERY_PROOF))
@example(case=Case(True, True, ("routine", "elevated"), "critical", True, EVERY_PROOF))
def test_only_a_clean_enabled_allowed_tier_with_passing_ci_is_eligible(
    repo: Path, case: Case
) -> None:
    decision = evaluate_standing_merge(
        repo,
        "main",
        case.change,
        _config(enforce=case.enforce, standing=case.standing, tiers=case.tiers),
        satisfied_proofs=case.proofs,
        ci_passed=case.ci_passed,
    )

    clean = (
        decision.integrity_flags == ()
        and decision.missing_proofs == ()
        and decision.verdict == "READY"
    )
    requires_human = (
        decision.tier == "critical" or decision.merge_mode != "standing_rule"
    )
    allowed = decision.tier in case.tiers and not requires_human
    expected = case.enforce and case.standing and case.ci_passed and allowed and clean
    assert decision.eligible is expected
    assert (decision.reasons == ()) is expected
    assert ("policy_enforce_disabled" in decision.reasons) is not case.enforce
    assert ("standing_rule_disabled" in decision.reasons) is not case.standing
    assert ("ci_not_passed" in decision.reasons) is not case.ci_passed
    assert ("tier_requires_human_review" in decision.reasons) is requires_human
    assert ("tier_not_in_auto_merge_tiers" in decision.reasons) is (
        not requires_human and decision.tier not in case.tiers
    )
    assert decision.head_sha == _git(repo, "rev-parse", case.change)
    if case.change in ("critical", "weakened"):
        assert decision.eligible is False


def test_human_review_takes_precedence_over_exclusion_from_auto_merge(
    repo: Path,
) -> None:
    config = _config()
    config.policy.tiers.elevated.merge_mode = "human_required"
    decision = evaluate_standing_merge(
        repo, "main", "elevated", config, satisfied_proofs=EVERY_PROOF, ci_passed=True
    )

    assert decision.tier == "elevated"
    assert decision.eligible is False
    assert "tier_requires_human_review" in decision.reasons
    assert "tier_not_in_auto_merge_tiers" not in decision.reasons


def test_the_policy_admits_only_routine_and_elevated_tiers_once_each() -> None:
    assert PolicyConfig().standing_rule_auto_merge is False
    assert PolicyConfig().auto_merge_tiers == ["routine"]
    deduped = PolicyConfig.model_validate(
        {"auto_merge_tiers": ["elevated", "routine", "elevated"]}
    )
    assert deduped.auto_merge_tiers == ["elevated", "routine"]
    for refused in (["critical"], ["routine", "critical"], ["nightly"], []):
        with pytest.raises(ValidationError):
            PolicyConfig.model_validate({"auto_merge_tiers": refused})


def _ledger_events(root: Path) -> list[tuple[str, str | None, dict[str, Any]]]:
    with sqlite3.connect(root / "ledger" / "dispatch.db") as db:
        rows = db.execute(
            "SELECT event, item_id, payload FROM audit_events"
            " WHERE event LIKE 'standing_rule_%' ORDER BY id"
        ).fetchall()
    return [(event, item, json.loads(raw)) for event, item, raw in rows]


def test_decisions_join_the_audit_chain_and_a_refused_one_cannot_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    eligible = evaluate_standing_merge(
        root,
        "main",
        "routine",
        _config(),
        satisfied_proofs=ROUTINE_PROOFS,
        ci_passed=True,
    )
    refused = evaluate_standing_merge(
        root, "main", "critical", _config(), satisfied_proofs=EVERY_PROOF
    )
    assert eligible.eligible is True
    assert refused.eligible is False

    store = open_publish_ledger(root, "./ledger")
    try:
        with pytest.raises(StandingMergeRefused):
            record_standing_merge_decision(
                store, refused, item_id="ENG-8", pr_url=None, merged=True
            )
        record_standing_merge_decision(
            store, refused, item_id="ENG-8", pr_url=None, merged=False
        )
        record_standing_merge_decision(
            store,
            eligible,
            item_id="ENG-7",
            pr_url="https://github.com/example/demo/pull/7",
            merged=True,
        )
    finally:
        store.close()

    first, second = _ledger_events(root)
    assert first[:2] == (STANDING_RULE_REFUSED_EVENT, "ENG-8")
    assert first[2]["tier"] == "critical"
    assert "tier_requires_human_review" in first[2]["reasons"]
    assert second[:2] == (STANDING_RULE_MERGED_EVENT, "ENG-7")
    assert second[2]["head_sha"] == eligible.head_sha
    assert second[2]["pr_url"] == "https://github.com/example/demo/pull/7"
    monkeypatch.chdir(root)
    verified = runner.invoke(app, ["audit", "verify", "--json"])
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.stdout)["ok"] is True


def _merge_check(root: Path, *options: str) -> tuple[int, dict[str, Any] | None]:
    result = runner.invoke(
        app, ["govern", "merge-check", "--repo-dir", str(root), "--json", *options]
    )
    document = json.loads(result.stdout) if result.stdout.strip() else None
    return result.exit_code, document


def test_merge_check_exits_by_eligibility_and_two_without_a_decision(
    repo: Path,
) -> None:
    proofs = ("--satisfied", ",".join(ROUTINE_PROOFS))

    merged = _merge_check(repo, "--head", "routine", *proofs, "--ci-passed")
    no_ci = _merge_check(repo, "--head", "routine", *proofs, "--no-ci-passed")
    unknown = _merge_check(repo, "--head", "no-such-ref", *proofs, "--ci-passed")

    assert merged[0] == 0
    assert merged[1] is not None
    assert merged[1]["eligible"] is True
    assert merged[1]["reasons"] == []
    assert no_ci[0] == 1
    assert no_ci[1] is not None
    assert no_ci[1]["reasons"] == ["ci_not_passed"]
    assert unknown == (2, None)
