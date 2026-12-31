"""Work charters bind recorded plans, offline reviews and verified merges."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from support import driver_fakes
from support.gate_path_repo import make_pr_repo

from kew.audit import Actor, emit
from kew.charter import (
    VALID_RISK_TIERS,
    CharterParseError,
    WorkCharter,
    evaluate_charter,
    extract_charter,
    path_matches_charter,
    tier_rank,
)
from kew.config import DispatchConfig, DriveMergeConfig
from kew.drive_merge import DECLINED_EVENT, DriveMerger
from kew.govern_review import NEEDS_CHANGES, ReviewRequest, review_range
from kew.graph.driver import pre_review_gate as gate
from kew.graph.driver.facts import GitHubFactsReader, NodeFacts
from kew.graph.driver.review_stage import drive_review_node
from kew.item_plan import (
    ItemPlan,
    canonical_plan_json,
    extract_plan,
    plan_sha,
    record_extracted_plan,
    recorded_item_charter,
)
from kew.merge_verify import VERIFY_EVENT, VerifyResult
from kew.outcomes import ForgeIdentity
from kew.publication_apply import inert_git_env
from kew.review_delta import REVIEW_MODE_PRE_REVIEW_GATE
from kew.risk_tier import _glob_regex, _normalize
from kew.run_store import SqliteRunStore
from kew.standing_merge import STANDING_RULE_REFUSED_EVENT
from kew.subprocess_utils import ensure_tool, run

store = driver_fakes.store
ITEM = "42"
EPIC = "epic/widgets"
REPO = "example/widgets"
SOURCE = "src/widget.py"
PROOFS = ("static", "adversarial_review", "held_out_base")
TOML = 'allowed_paths = ["src/**"]\nmax_risk_tier = "routine"'
PATHS = st.sampled_from(
    [SOURCE, "./src/widget.py", "src/sub/a.py", "docs/a", "test", "../a", "/a"]
)
GLOBS = st.sampled_from(["src/*", "src/**", "**/*.py", "docs/**", "test", "**"])
TIERS = st.sampled_from(VALID_RISK_TIERS)


def _block(payload: str) -> str:
    return f"```kew-charter\n{payload}\n```"


def _body(
    path: str = "src/**", tier: str = "routine", proofs: tuple[str, ...] = ()
) -> str:
    return _block(
        json.dumps(
            {"allowed_paths": [path], "max_risk_tier": tier, "required_proofs": proofs}
        )
    )


@given(
    st.lists(PATHS),
    PATHS,
    GLOBS,
    GLOBS,
    TIERS,
    TIERS,
    TIERS,
    st.lists(st.sampled_from(PROOFS)),
    st.sampled_from(PROOFS),
)
def test_charter_constraints_are_monotone(
    paths, extra, pattern, wider, ceiling, first, second, proofs, proof
):
    charter = WorkCharter((pattern,), ceiling, PROOFS)
    low, high = sorted((first, second), key=tier_rank)
    before = evaluate_charter(charter, paths, low, satisfied_proofs=proofs)
    more_paths = evaluate_charter(charter, [*paths, extra], low)
    more_scope = evaluate_charter(
        replace(charter, allowed_paths=(pattern, wider)), paths, low
    )
    more_proofs = evaluate_charter(
        charter, paths, low, satisfied_proofs=[*proofs, proof]
    )
    assert set(more_scope.out_of_scope_paths) <= set(before.out_of_scope_paths)
    assert set(before.out_of_scope_paths) <= set(more_paths.out_of_scope_paths)
    assert before.tier_exceeded <= evaluate_charter(charter, paths, high).tier_exceeded
    assert set(more_proofs.missing_proofs) <= set(before.missing_proofs)


def test_only_top_level_charters_bind_the_item():
    assert extract_charter(None) is extract_charter("plain prose") is None
    for marker in ("````", "~~~~"):
        nested = f"  {marker}text\n{marker}info\n{marker[:3]}\n{_body()}\n{marker}"
        assert extract_charter(nested) is None
        assert extract_charter(nested + "\n" + _block(TOML)) == WorkCharter(
            ("src/**",), "routine"
        )
    expected = WorkCharter(("src/**",), "routine", PROOFS)
    assert (
        extract_charter(f"```python``` inline code\n{_body(proofs=PROOFS)}") == expected
    )
    assert extract_charter(_body(proofs=(*PROOFS, "static"))) == expected
    payload = f"{TOML}\nrequired_proofs = {json.dumps(PROOFS)}"
    assert extract_charter(f"  ~~~ kew-charter \n{payload}\n~~~~ ") == expected
    assert [tier_rank(t) for t in ("routine", "elevated", "critical")] == [0, 1, 2]
    with pytest.raises(CharterParseError):
        tier_rank("unknown")


@pytest.mark.parametrize(
    "body",
    [
        _body() + "\n" + _body(),
        f"````kew-charter\n{TOML}\n```",
        f"~~~kew-charter\n{TOML}\n~~~ trailing",
        _body().replace("kew-charter", "Kew-charter"),
        _body().replace("kew-charter", "kew-charter toml"),
        _block(""),
        _block("{"),
        _block("[]"),
        _block(
            '{"allowed_paths":["a"],"allowed_paths":["b"],"max_risk_tier":"routine"}'
        ),
        _block(TOML + "\nother = true"),
        _block(TOML + "\n[required_proofs]\nstatic = true"),
        _block('allowed_paths = ["src/**"]'),
        _block(TOML.replace('["src/**"]', "[]")),
        _block(TOML.replace('["src/**"]', '"src/**"')),
        _block(TOML.replace('["src/**"]', "[1]")),
        pytest.param(_block(TOML.replace('"routine"', "9" * 5000)), id="oversized-int"),
        _block(TOML + '\nrequired_proofs = "static"'),
        _body(tier="urgent"),
    ],
)
def test_malformed_charter_cannot_be_ignored(body):
    with pytest.raises(CharterParseError):
        extract_charter(body)


@pytest.mark.parametrize(
    "pattern",
    ["", " ", "./", "/src", " /src", "src\\*", "a\0b", "src/../b", " ../b", "a/.. "],
)
def test_unsafe_patterns_never_grant_scope(pattern):
    with pytest.raises(CharterParseError):
        extract_charter(_body(pattern))
    assert not path_matches_charter("src/b", [pattern])


def test_direct_construction_validates_both_sequences():
    charter = WorkCharter(["src/**"], "routine", ["static", "static"])
    assert charter == WorkCharter(("src/**",), "routine", ("static",))
    for invalid in ("abc", b"abc", None, True, [1], [""], ["  "], ["a\0b"]):
        with pytest.raises(CharterParseError):
            WorkCharter(invalid, "routine")
        with pytest.raises(CharterParseError):
            WorkCharter(("**",), "routine", invalid)
    with pytest.raises(CharterParseError):
        WorkCharter(("**",), 1)


@given(
    GLOBS, st.sampled_from([SOURCE, "./src\\sub/a.py", "docs/a", "src/a.py/b", "test"])
)
def test_safe_paths_use_risk_tier_glob_semantics(pattern, path):
    expected = bool(_glob_regex(pattern).match(_normalize(path)))
    assert path_matches_charter(path, [pattern]) == expected


def test_unsafe_paths_stay_distinct_and_proof_checks_are_explicit():
    unsafe = ["/src/a", "\\src\\a", "src/../secret.py", "src\\..\\secret.py"]
    for path in [*unsafe, "", " ", "./", "a\0b", None]:
        assert not path_matches_charter(path, ["**"])
    charter = WorkCharter(("**",), "elevated", PROOFS)
    verdict = evaluate_charter(charter, [*unsafe, " ", "./src/a"], "critical")
    assert verdict.out_of_scope_paths == ("/src/a", "src/../secret.py")
    assert verdict.tier_exceeded and not verdict.passed
    assert evaluate_charter(charter, [SOURCE], "routine").passed
    checked = evaluate_charter(charter, [], "routine", satisfied_proofs=[" static "])
    assert checked.missing_proofs == PROOFS[1:] and not checked.passed


def test_canonical_plan_preserves_unchartered_bytes_and_binds_the_first_charter(store):
    legacy = (
        '{"acceptance_criteria":[],"affected_surfaces":[],"approach":null,'
        '"open_questions":[],"out_of_scope":[],"problem":null,"risks":[],"summary":null}'
    )
    plain = extract_plan("prose")
    assert canonical_plan_json(plain) == legacy
    assert plan_sha(plain) == hashlib.sha256(legacy.encode()).hexdigest()
    record_extracted_plan(store, item_id=ITEM, body="prose")
    expected = extract_plan(_body(proofs=PROOFS))
    assert expected.charter == WorkCharter(("src/**",), "routine", PROOFS)
    assert plan_sha(expected) != plan_sha(plain)
    for body in (_body(proofs=PROOFS), _body("**"), _body(tier="critical"), "removed"):
        write = record_extracted_plan(store, item_id=ITEM, body=body)
        assert write is not None and write.recorded
        assert ItemPlan.model_validate_json(write.current.plan_json) == expected
        assert write.current.plan_sha == plan_sha(expected)
    store.record_item_plan(
        ITEM,
        body_digest="replacement",
        plan_sha=plan_sha(plain),
        source="human",
        plan_json=legacy,
        criteria_count=0,
    )
    assert recorded_item_charter(store, ITEM) == expected.charter
    assert recorded_item_charter(store, "other") is None


def test_invalid_dispatch_body_never_records_a_plan(store):
    for ledger in (None, store):
        with pytest.raises(CharterParseError):
            record_extracted_plan(ledger, item_id=ITEM, body=_block("invalid"))
    assert store.list_item_plans(ITEM) == []


def _corrupt_plan(store):
    store.record_item_plan(
        ITEM,
        body_digest="invalid",
        plan_sha="invalid",
        source="extracted",
        plan_json="{",
        criteria_count=0,
    )


def test_unreadable_plan_or_range_fails_the_charter_gate(store, tmp_path):
    assert ensure_tool("git")
    repo, _ = make_pr_repo(tmp_path, SOURCE)
    _corrupt_plan(store)
    with pytest.raises(CharterParseError):
        recorded_item_charter(store, ITEM)
    record_extracted_plan(store, item_id="other", body=_body())
    for item in (ITEM, "other"):
        outcome = gate.run_pre_review_gate(
            DispatchConfig(),
            repo_root=repo,
            base="main",
            head="missing",
            store=store,
            item_id=item,
        )
        assert outcome.kind == "failed"
        assert outcome.findings[0].check == gate.CHARTER_GATE_GATE


def test_review_and_gate_apply_scope_and_tier_without_policy(tmp_path, store):
    assert ensure_tool("git")
    repo, head = make_pr_repo(tmp_path, "docs/a", "frontend/b")
    config = DispatchConfig()
    config.policy.tiers.elevated.required_proofs = []
    assert not gate.gate_configured(config)
    record_extracted_plan(store, item_id=ITEM, body=_body())
    request = ReviewRequest(
        repo, config, head=head, charter=recorded_item_charter(store, ITEM)
    )
    report = review_range(request)
    assert report.verdict == NEEDS_CHANGES and not report.eligible_for_auto_merge
    assert {(f.code, f.path) for f in report.findings if f.severity == "high"} == {
        ("charter_path_violation", "docs/a"),
        ("charter_path_violation", "frontend/b"),
        ("charter_tier_exceeded", None),
    }
    result = gate.run_pre_review_gate(
        config, repo_root=repo, base="main", head=head, store=store, item_id=ITEM
    )
    assert result.kind == "failed" and result.ran == ("charter",)
    assert all(f.check == "charter" for f in result.findings)
    details = "\n".join(f.summary for f in result.findings)
    assert details.count("charter_path_violation") == 2
    assert "charter_tier_exceeded" in details


def test_gate_defers_proofs_and_remembers_a_pass(store, tmp_path):
    assert ensure_tool("git")
    repo, head = make_pr_repo(tmp_path, SOURCE)
    config = DispatchConfig()
    record_extracted_plan(store, item_id=ITEM, body=_body(proofs=PROOFS[1:]))
    result = gate.run_pre_review_gate(
        config, repo_root=repo, base="main", head=head, store=store, item_id=ITEM
    )
    assert result.kind == "passed" and result.settled == (gate.CHARTER_GATE_HALF,)
    gate.record_settled(store, ITEM, head, result.settled)
    settled = gate.settled_halves(store, ITEM, head)
    assert gate.CHARTER_GATE_HALF in settled
    assert not gate.run_pre_review_gate(
        config,
        repo_root=repo,
        base="main",
        head=head,
        store=store,
        item_id=ITEM,
        settled=settled,
    ).ran


@pytest.mark.parametrize("mode", ["violation", "corrupt", "clean"])
def test_drive_review_node_blocks_charter_violations_before_reviewer_launch(
    tmp_path, store, mode
):
    assert ensure_tool("git")
    touched = ("docs/a", "frontend/b") if mode == "violation" else (SOURCE,)
    repo, head = make_pr_repo(tmp_path, *touched)
    config = DispatchConfig()
    config.logging.dir = str(tmp_path / "logs")
    config.review.adversarial = True
    config.review.publish_status = False
    assert not gate.gate_configured(config)
    if mode == "corrupt":
        _corrupt_plan(store)
    else:
        record_extracted_plan(store, item_id=ITEM, body=_body(proofs=PROOFS[1:]))
    assert gate.CHARTER_GATE_HALF in gate.configured_halves(
        config, store=store, item_id=ITEM
    )
    gate.record_settled(store, ITEM, head, [gate.STATIC_HALF])
    launched: list[str] = []

    def launcher(request):
        launched.append(request.head_sha)
        return None

    facts = NodeFacts(
        issue_num=int(ITEM),
        state="OPEN",
        state_reason=None,
        labels=frozenset(),
        pr_number=7,
        pr_url=f"https://github.com/{REPO}/pull/7",
        review_decision=None,
        merge_state_status=None,
        head_oid=head,
        pr_pushed_at=None,
    )
    drive_review_node(
        ITEM,
        facts,
        epic_ref=EPIC,
        config=config,
        store=store,
        repo=REPO,
        repo_root=repo,
        base="main",
        reviewer_launcher=launcher,
    )
    latest = store.latest_review_round(ITEM)
    if mode == "clean":
        assert launched == [head]
        assert latest is None
        assert gate.CHARTER_GATE_HALF in gate.settled_halves(store, ITEM, head)
    else:
        assert launched == []
        assert latest is not None
        assert latest.verdict == NEEDS_CHANGES
        assert latest.review_mode == REVIEW_MODE_PRE_REVIEW_GATE


@dataclass
class _Forge:
    origin: Path
    head: str

    def __call__(self, cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
        if cmd[0] == "git":
            return run(cmd, env=inert_git_env(GIT_ALLOW_PROTOCOL="file"), **kwargs)
        pr = {
            "number": 7,
            "url": f"https://github.com/{REPO}/pull/7",
            "state": "OPEN",
            "headRefName": "pr",
            "headRefOid": self.head,
            "baseRefName": "main",
            "title": "Change widget",
        }
        if cmd[:3] == ["gh", "issue", "view"]:
            data = {"state": "OPEN", "closedByPullRequestsReferences": [pr]}
        elif cmd[:3] == ["gh", "pr", "view"]:
            data = pr
        elif cmd[:3] == ["gh", "pr", "merge"]:
            run(["git", "update-ref", "refs/heads/main", self.head], cwd=self.origin)
            data = {}
        else:
            raise AssertionError(cmd)
        return CompletedProcess(cmd, 0, json.dumps(data), "")


@dataclass
class _Verify:
    head: str
    ran: bool = False
    revoke_static: bool = False
    exit_code: int = 0

    def __call__(self, config, *, store, **kwargs):
        self.ran = True
        if self.revoke_static:
            gate.record_skips(store, ITEM, self.head, [(gate.STATIC_HALF, "skipped")])
        return None, VerifyResult(
            host="local", exit_code=self.exit_code, seconds=1, log=""
        )


@pytest.fixture
def drive(tmp_path, store):
    assert ensure_tool("git")
    origin, head = make_pr_repo(tmp_path, SOURCE)
    clone = tmp_path / "clone"
    run(["git", "update-ref", "refs/pull/7/head", head], cwd=origin)
    run(["git", "clone", str(origin), str(clone)], cwd=tmp_path)
    store.append_epic_tick(
        epic_ref=EPIC,
        tick_ts=datetime.now(UTC).isoformat(),
        snapshot={"nodes": [{"id": ITEM, "status": "in_review"}]},
        actions={},
        snapshot_hash=head,
    )
    store.record_review_round(
        EPIC, ITEM, head_sha=head, verdict="READY", review_mode="full"
    )
    config = DispatchConfig()
    config.logging.dir = str(tmp_path / "logs")
    config.drive.merge = DriveMergeConfig(
        enabled=True, signer="operator", gate="verify"
    )
    assert not config.policy.enforce and not config.policy.standing_rule_auto_merge
    forge = _Forge(origin, head)
    verify = _Verify(head)
    merger = DriveMerger(
        config,
        store,
        repo=REPO,
        repo_root=clone,
        reader=lambda: GitHubFactsReader(REPO, run=forge, host="github.com"),
        provider="github",
        identity=lambda: ForgeIdentity(login="operator"),
        run=forge,
        verify=verify,
    )
    return merger, verify


def _decline(store: SqliteRunStore) -> str:
    (event,) = store.list_audit_events(event=DECLINED_EVENT)
    assert event.payload and event.item_id == ITEM
    return event.payload["reason"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (_body("docs/**", tier="critical"), SOURCE),
        (_body(), "elevated"),
        (_body(tier="elevated", proofs=PROOFS), "static"),
        (None, "charter"),
    ],
)
def test_drive_declines_before_verify_for_charter_violations(
    drive, store, body, reason
):
    merger, verify = drive
    merger.config.policy.tiers.elevated.paths = ["src/**"]
    if body is None:
        _corrupt_plan(store)
    else:
        record_extracted_plan(store, item_id=ITEM, body=body)
    merger([EPIC])
    assert not verify.ran and not merger.merged
    refusal = _decline(store)
    assert "charter" in refusal and reason in refusal


@pytest.mark.parametrize("outcome", ["revoked", "failed", "passed"])
def test_drive_requires_current_proofs_and_successful_verification(
    drive, store, outcome
):
    merger, verify = drive
    record_extracted_plan(store, item_id=ITEM, body=_body(proofs=PROOFS))
    gate.record_settled(store, ITEM, verify.head, [gate.STATIC_HALF])
    verify.revoke_static = outcome == "revoked"
    verify.exit_code = int(outcome == "failed")
    merger([EPIC])
    assert verify.ran
    assert bool(merger.merged) == (outcome == "passed")
    if verify.revoke_static:
        assert "static" in _decline(store)


def test_missing_browser_proof_can_be_supplied_on_the_same_head(drive, store):
    merger, verify = drive
    body = _body(proofs=("behavioral_ui", "held_out_base"))
    record_extracted_plan(store, item_id=ITEM, body=body)
    merger([EPIC])
    assert not verify.ran and not merger.merged
    assert "behavioral_ui" in _decline(store)
    emit(
        store,
        VERIFY_EVENT,
        actor=Actor("policy", "test"),
        payload={"outcome": "passed", "ref_sha": verify.head, "ui_check": True},
        strict=True,
    )
    merger([EPIC])
    assert verify.ran and len(merger.merged) == 1


def test_passing_charter_does_not_waive_standing_policy(drive, store):
    merger, verify = drive
    merger.config.policy.enforce = True
    merger.config.policy.standing_rule_auto_merge = True
    record_extracted_plan(store, item_id=ITEM, body=_body())
    merger([EPIC])
    assert not verify.ran and not merger.merged
    assert store.list_audit_events(event=STANDING_RULE_REFUSED_EVENT)
