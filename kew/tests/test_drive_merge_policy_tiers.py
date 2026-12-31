"""Drive merge policy requires evidence bound to the reviewed head."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest
from support import driver_fakes

from kew import drive_merge
from kew.audit import Actor, emit
from kew.audit_chain import verify_chain
from kew.config import DispatchConfig, DriveMergeConfig, PolicyConfig, ProofGateConfig
from kew.drive_merge import DECLINED_EVENT, DriveMerger
from kew.graph.driver.facts import GitHubFactsReader
from kew.graph.driver.pre_review_gate import STATIC_HALF, record_settled, record_skips
from kew.merge_verify import VERIFY_EVENT, VerifyResult
from kew.outcomes import ForgeIdentity
from kew.proof_gate import (
    ProofKind,
    ProverName,
    artifact_ref_for_file,
    build_proof_receipt,
    proof_receipt_bytes,
    proof_signing_public_key_hex,
    sign_proof_receipt,
)
from kew.publication_apply import inert_git_env
from kew.run_store import SqliteRunStore
from kew.security_gate import compute_git_tree_sha256
from kew.standing_merge import STANDING_RULE_MERGED_EVENT, STANDING_RULE_REFUSED_EVENT
from kew.subprocess_utils import ensure_tool, run
from kew.worktree import checkout_object_env

store = driver_fakes.store
ITEM = "42"
EPIC = "epic/widgets"
REPO = "example/widgets"
PR = 7
URL = f"https://github.com/{REPO}/pull/{PR}"
ROUTINE = "widget.py"
UI = "frontend/src/App.tsx"
TEST = "tests/test_widget.py"
RECEIPT = "evidence/proof.json"
SEED = bytes(range(32))


def _git(repo: Path, *args: str) -> str:
    env = inert_git_env(GIT_ALLOW_PROTOCOL="file")
    return run(["git", *args], cwd=repo, env=env).stdout.strip()


def _commit(repo: Path, path: str, data: bytes) -> str:
    target = repo / path
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_bytes(data)
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", path)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    assert ensure_tool("git")
    root = tmp_path / "author"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.org")
    _commit(root, "result.log", b"verified")
    _commit(root, TEST, b"def test_widget():\n    assert widget()\n")
    _git(root, "checkout", "-qb", "feature")
    return root


@pytest.fixture
def config(tmp_path: Path) -> DispatchConfig:
    cfg = DispatchConfig(
        policy=PolicyConfig(enforce=True, standing_rule_auto_merge=True)
    )
    cfg.logging.dir = str(tmp_path / "logs")
    cfg.drive.merge = DriveMergeConfig(enabled=True, signer="operator", gate="verify")
    cfg.verify.proof_gate = ProofGateConfig(
        receipt_path=RECEIPT,
        verifying_keys={"ci": proof_signing_public_key_hex(SEED)},
        require_artifacts_present=True,
    )
    return cfg


def _receipt(
    repo: Path,
    kind: ProofKind = "invariant",
    prover: ProverName = "hypothesis",
    *,
    expired: bool = False,
) -> bytes:
    receipt = build_proof_receipt(
        kind=kind,
        prover=prover,
        prover_version="1.0.0",
        target_repo=REPO,
        toolchain_image_digest="sha256:" + "a" * 64,
        evaluated_tree_sha256=compute_git_tree_sha256(
            repo, "HEAD", exclude_paths=(RECEIPT,), env=checkout_object_env()
        ),
        checks_executed=1,
        artifacts=[artifact_ref_for_file(repo, "log", "result.log")],
        created_at_utc=datetime.now(UTC) - timedelta(days=30) if expired else None,
    )
    return proof_receipt_bytes(sign_proof_receipt(receipt, seed=SEED, key_id="ci"))


def _record(store: SqliteRunStore, event: str, **payload: Any) -> None:
    emit(store, event, actor=Actor("policy", "test"), payload=payload, strict=True)


def test_only_a_settled_unskipped_check_attests_static(
    repo: Path, store: SqliteRunStore
) -> None:
    older = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, ROUTINE, b"value = 1\n")

    def proofs() -> tuple[str, ...]:
        return drive_merge._attested_proofs(
            DispatchConfig(), store, tree=repo, item_id=ITEM, head_oid=head.upper()
        )

    record_settled(store, ITEM, older, [STATIC_HALF])
    assert proofs() == ()
    record_settled(store, ITEM, head, [STATIC_HALF])
    assert proofs() == ("static",)
    record_skips(store, ITEM, head, [("ui", "unavailable")])
    assert proofs() == ("static",)
    for half in ("static", "contained", "gate"):
        record_skips(store, ITEM, head, [(half, "unavailable")])
        assert proofs() == ()
    record_skips(store, ITEM, older, [])
    assert proofs() == ()
    for invalid in ("{", "[]", json.dumps({"head": head, "skips": []})):
        store.set_meta("pre_review_gate_skipped:" + ITEM, invalid)
        assert proofs() == ()


def test_static_and_browser_evidence_is_bound_to_a_passing_head(
    repo: Path, store: SqliteRunStore
) -> None:
    older = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, ROUTINE, b"value = 1\n")

    def proofs(*, verified: bool = False) -> tuple[str, ...]:
        return drive_merge._attested_proofs(
            DispatchConfig(),
            store,
            tree=repo,
            item_id=ITEM,
            head_oid=head,
            held_out_verified=verified,
        )

    record_settled(store, ITEM, head, [STATIC_HALF])
    record_skips(store, ITEM, head, [(STATIC_HALF, "unavailable")])
    _record(store, VERIFY_EVENT, outcome="passed", ref_sha=older, ui_check=True)
    _record(store, VERIFY_EVENT, outcome="failed", ref_sha=head, ui_check=True)
    _record(store, "merge_verify", result="pass", sha=head, skipped_gates=["static"])
    assert proofs() == ()
    _record(store, VERIFY_EVENT, outcome="passed", ref_sha=head)
    assert proofs() == ("static",)
    _record(store, VERIFY_EVENT, outcome="passed", ref_parents=[head], ui_check=True)
    assert proofs() == ("static", "behavioral_ui")
    assert proofs(verified=True) == ("static", "behavioral_ui", "held_out_base")


def test_static_accepts_verified_parent_and_unskipped_merge_check(
    repo: Path, store: SqliteRunStore
) -> None:
    parent = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, ROUTINE, b"value = 1\n")
    _record(store, VERIFY_EVENT, outcome="passed", ref_parents=[parent])
    _record(store, "merge_verify", result="pass", sha=head)
    for commit in (head, parent):
        assert drive_merge._attested_proofs(
            DispatchConfig(), store, tree=repo, item_id=ITEM, head_oid=commit
        ) == ("static",)


def test_review_requires_current_ready_round_and_intact_sidecar(
    repo: Path, store: SqliteRunStore, tmp_path: Path
) -> None:
    older = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, ROUTINE, b"value = 1\n")
    sidecar = tmp_path / "review.json"

    def proofs() -> tuple[str, ...]:
        return drive_merge._attested_proofs(
            DispatchConfig(), store, tree=repo, item_id=ITEM, head_oid=head
        )

    for sha, verdict in ((older, "READY"), (head, "NEEDS_CHANGES")):
        store.record_review_round(
            EPIC, ITEM, head_sha=sha, verdict=verdict, review_mode="full"
        )
        assert proofs() == ()
    for raw in (b"{", b'{"verdict":"READY"}'):
        sidecar.write_bytes(raw)
        store.record_review_round(
            EPIC,
            ITEM,
            head_sha=head,
            verdict="READY",
            review_mode="full",
            sidecar_path=str(sidecar),
            sidecar_digest=hashlib.sha256(raw).hexdigest(),
        )
        assert proofs() == (() if raw == b"{" else ("adversarial_review",))
    sidecar.write_text("{}")
    assert proofs() == ()
    sidecar.unlink()
    assert proofs() == ()


@pytest.mark.parametrize(
    ("kind", "prover", "names"),
    [
        ("invariant", "hypothesis", ("invariants", "invariant", "hypothesis")),
        ("formal", "kani", ("formal", "kani")),
        ("formal", "lean4", ("formal", "lean4")),
        ("behavioral", "playwright", ("behavioral_ui", "behavioral", "playwright")),
    ],
)
def test_only_the_committed_receipt_and_artifacts_supply_proofs(
    repo: Path,
    config: DispatchConfig,
    store: SqliteRunStore,
    kind: ProofKind,
    prover: ProverName,
    names: tuple[str, ...],
) -> None:
    head = _commit(repo, RECEIPT, _receipt(repo, kind, prover))
    (repo / RECEIPT).write_text("invalid")
    (repo / "result.log").write_text("changed")
    (repo / "kew.toml").write_text("[")
    assert (
        drive_merge._attested_proofs(
            config, store, tree=repo, item_id=ITEM, head_oid=head
        )
        == names
    )


def test_invalid_receipts_and_changed_artifacts_grant_nothing(
    repo: Path, config: DispatchConfig, store: SqliteRunStore
) -> None:
    def proofs(head: str) -> tuple[str, ...]:
        return drive_merge._attested_proofs(
            config, store, tree=repo, item_id=ITEM, head_oid=head
        )

    raw = _receipt(repo)
    tampered = raw.replace(b"1.0.0", b"1.0.1")
    assert tampered != raw
    assert proofs(_commit(repo, RECEIPT, tampered)) == ()
    assert proofs(_commit(repo, RECEIPT, _receipt(repo, expired=True))) == ()
    _commit(repo, RECEIPT, raw)
    changed = _commit(repo, ROUTINE, b"value = 1\n")
    assert proofs(changed) == ()
    assert config.verify.proof_gate is not None
    config.verify.proof_gate.require_tree_match = False
    assert "invariants" in proofs(changed)
    assert proofs(_commit(repo, "result.log", b"different")) == ()


@dataclass
class _Forge:
    author: Path
    head: str
    merges: list[list[str]] = field(default_factory=list)
    refuse_merge: bool = False

    def __call__(self, cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
        if cmd[0] == "git":
            return run(cmd, env=inert_git_env(GIT_ALLOW_PROTOCOL="file"), **kwargs)
        pr = {
            "number": PR,
            "url": URL,
            "state": "OPEN",
            "headRefName": "feature",
            "headRefOid": self.head,
            "baseRefName": "main",
            "title": "Change widget",
        }
        if cmd[:3] == ["gh", "issue", "view"]:
            data = {"state": "OPEN", "closedByPullRequestsReferences": [pr]}
        elif cmd[:3] == ["gh", "pr", "view"]:
            data = pr
        elif cmd[:3] == ["gh", "pr", "merge"]:
            self.merges.append(cmd)
            if self.refuse_merge:
                return CompletedProcess(cmd, 1, "", "Branch protection refused merge")
            _git(self.author, "merge", "--squash", "feature")
            _git(self.author, "commit", "-qm", "Land widget")
            _git(self.author, "push", "origin", "main")
            data = {}
        else:
            raise AssertionError(cmd)
        return CompletedProcess(cmd, 0, json.dumps(data), "")


@dataclass
class _Verify:
    outcome_code: int = 0
    refs: list[str] = field(default_factory=list)
    revoke_static: bool = False

    def __call__(
        self, config: DispatchConfig, *, ref: str, store: SqliteRunStore, **kwargs: Any
    ) -> tuple[None, VerifyResult]:
        self.refs.append(ref)
        if self.revoke_static:
            store.set_meta("pre_review_gate_skipped:" + ITEM, "{")
        return None, VerifyResult(
            host="local", exit_code=self.outcome_code, seconds=1, log=""
        )


def _drive(
    repo: Path,
    config: DispatchConfig,
    store: SqliteRunStore,
    path: str = ROUTINE,
    *,
    static: bool = True,
    receipt: bool = True,
) -> tuple[DriveMerger, _Forge, _Verify]:
    change = b"def test_widget():\n    widget()\n" if path == TEST else b"value = 1\n"
    head = _commit(repo, path, change)
    if receipt:
        head = _commit(repo, RECEIPT, _receipt(repo))
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "result.log", b"new base artifact")
    origin = repo.parent / "origin.git"
    clone = repo.parent / "clone"
    _git(repo, "init", "--bare", "-b", "main", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "origin", "main", f"feature:refs/pull/{PR}/head")
    _git(repo, "clone", str(origin), str(clone))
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
    if static:
        record_settled(store, ITEM, head, [STATIC_HALF])
    forge = _Forge(repo, head)
    verify = _Verify()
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
    return merger, forge, verify


def _decision(store: SqliteRunStore, event: str) -> dict[str, Any]:
    (decision,) = store.list_audit_events(limit=None, event=event)
    assert decision.item_id == ITEM and decision.payload
    assert decision.payload["pr_url"] == URL
    assert verify_chain(store.read_chain_rows()).ok
    return decision.payload


def test_routine_merge_checks_the_combined_tree_and_attests_the_head(
    repo: Path, config: DispatchConfig, store: SqliteRunStore
) -> None:
    merger, forge, verify = _drive(repo, config, store)
    base = _git(repo, "rev-parse", "main")
    merger([EPIC])
    assert len(forge.merges) == len(verify.refs) == 1
    assert _git(merger.repo_root, "show", "-s", "--format=%P", verify.refs[0]) == (
        f"{forge.head} {base}"
    )
    decision = _decision(store, STANDING_RULE_MERGED_EVENT)
    assert decision["tier"] == "routine" and decision["eligible"]
    assert decision["base_sha"] == base and decision["head_sha"] == forge.head
    assert not decision["missing_proofs"]


def test_a_forge_refusal_after_verify_records_no_merge(
    repo: Path, config: DispatchConfig, store: SqliteRunStore
) -> None:
    merger, forge, verify = _drive(repo, config, store)
    forge.refuse_merge = True
    merger([EPIC])
    assert len(verify.refs) == len(forge.merges) == 1
    assert not merger.merged
    assert not store.list_audit_events(event=STANDING_RULE_MERGED_EVENT)


def test_disabled_policy_leaves_drive_merges_out_of_the_policy_ledger(
    repo: Path, config: DispatchConfig, store: SqliteRunStore
) -> None:
    config.policy = PolicyConfig()
    merger, forge, verify = _drive(repo, config, store, static=False, receipt=False)
    merger([EPIC])
    assert len(verify.refs) == len(forge.merges) == len(merger.merged) == 1
    assert not store.list_audit_events(event_prefix="standing_rule_")


@pytest.mark.parametrize(
    ("path", "condition", "reason"),
    [
        ("kew/src/kew/security.py", "critical", "tier_requires_human_review"),
        (ROUTINE, "human", "tier_requires_human_review"),
        (UI, "routine_only", "tier_not_in_auto_merge_tiers"),
        (ROUTINE, "disabled", "standing_rule_disabled"),
        (ROUTINE, "unenforced", "policy_enforce_disabled"),
        (TEST, "weakened", "integrity_flags_present"),
        (ROUTINE, "static", "proofs_missing"),
        (ROUTINE, "invariants", "proofs_missing"),
    ],
)
def test_policy_refuses_before_verify(
    repo: Path,
    config: DispatchConfig,
    store: SqliteRunStore,
    path: str,
    condition: str,
    reason: str,
) -> None:
    config.policy.enforce = condition != "unenforced"
    config.policy.standing_rule_auto_merge = condition != "disabled"
    if condition == "human":
        config.policy.tiers.routine.merge_mode = "human_required"
    merger, forge, verify = _drive(
        repo,
        config,
        store,
        path,
        static=condition != "static",
        receipt=condition != "invariants",
    )
    if path == UI:
        _record(
            store, VERIFY_EVENT, outcome="passed", ref_sha=forge.head, ui_check=True
        )
    merger([EPIC])
    assert verify.refs == [] and forge.merges == []
    decision = _decision(store, STANDING_RULE_REFUSED_EVENT)
    assert reason in decision["reasons"]
    if reason == "proofs_missing":
        assert condition in decision["missing_proofs"]
    if condition == "weakened":
        assert "asserts_removed" in decision["integrity_flags"]
    assert not store.list_audit_events(event=STANDING_RULE_MERGED_EVENT)


@pytest.mark.parametrize("outcome_code", [0, 1])
def test_browser_evidence_reopens_elevated_merge_but_verify_must_pass(
    repo: Path, config: DispatchConfig, store: SqliteRunStore, outcome_code: int
) -> None:
    config.policy.auto_merge_tiers = ["routine", "elevated"]
    config.drive.merge.ui_paths = []
    merger, forge, verify = _drive(repo, config, store, UI)
    verify.outcome_code = outcome_code
    merger([EPIC])
    merger([EPIC])
    assert verify.refs == [] and forge.merges == []
    refusal = _decision(store, STANDING_RULE_REFUSED_EVENT)
    assert set(refusal["missing_proofs"]) == {"behavioral_ui", "held_out_base"}
    _record(store, VERIFY_EVENT, outcome="passed", ref_sha=forge.head, ui_check=True)
    merger([EPIC])
    assert len(verify.refs) == 1
    if outcome_code:
        assert not forge.merges
        assert not store.list_audit_events(event=STANDING_RULE_MERGED_EVENT)
    else:
        assert len(forge.merges) == 1
        assert _decision(store, STANDING_RULE_MERGED_EVENT)["tier"] == "elevated"


def test_evidence_lost_during_verify_blocks_the_merge(
    repo: Path, config: DispatchConfig, store: SqliteRunStore
) -> None:
    merger, forge, verify = _drive(repo, config, store)
    verify.revoke_static = True
    merger([EPIC])
    assert len(verify.refs) == 1 and not forge.merges
    assert _decision(store, STANDING_RULE_REFUSED_EVENT)["missing_proofs"] == ["static"]


def test_policy_preserves_the_drive_browser_rule(
    repo: Path, config: DispatchConfig, store: SqliteRunStore
) -> None:
    config.drive.merge.ui_paths = [ROUTINE]
    merger, forge, verify = _drive(repo, config, store)
    merger([EPIC])
    assert verify.refs == [] and forge.merges == []
    assert store.list_audit_events(event=DECLINED_EVENT)
    assert not store.list_audit_events(event=STANDING_RULE_MERGED_EVENT)
