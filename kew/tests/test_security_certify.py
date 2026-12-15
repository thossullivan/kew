"""Tests for out-of-band PR security certification and uncertified-head holds."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from support.kew_published import record_clean_head_scan
from typer.testing import CliRunner

import kew._ed25519 as _ed25519
import kew.security_certify as security_certify
from kew.audit import Actor
from kew.cli import app
from kew.config import DispatchConfig, SecurityGateConfig
from kew.epic_holds import (
    AWAITING_SECURITY_CERTIFICATION_HOLD_PREFIX,
    holds_node_out_of_frontier,
)
from kew.graph.driver.facts import NodeFacts
from kew.graph.driver.overlay import DriverStatus
from kew.graph.driver.pre_review_gate import (
    SECURITY_GATE_HALF,
    run_pre_review_gate,
)
from kew.graph.driver.review_stage import ReviewStageOutcome, _gate_before_review
from kew.publication_attest import record_head_attestation
from kew.publication_credentials import publication_producer_for_head
from kew.readiness import (
    Containment,
    RealizedLaunchBoundary,
    compose_realized_profile,
    compose_route_profile,
)
from kew.run_store import RunRecord, SqliteRunStore
from kew.security_certify import (
    DEFAULT_SIGNING_KEY_ENV,
    SecurityCertificationRefused,
    build_boundary_check_env,
    certify_pull_request,
)
from kew.security_gate import (
    SECURITY_RECEIPT_SPEC,
    SecurityReceipt,
    canonical_security_receipt_signing_bytes,
    compute_git_tree_sha256,
    evaluate_security_gate_bytes,
)
from kew.subprocess_utils import TOOL_PATHS
from kew.subprocess_utils import run as real_subprocess_run
from kew.waits import bucket_for

runner = CliRunner()

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
RECEIPT_PATH = ".kew/security-receipt.json"
KEY_ID = "local-dev-2026"
SIGNING_SEED_HEX = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
POLICY_SHA = "a" * 64
CAMPAIGN_SHA = "b" * 64


def _encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    z_inv = pow(z, _ed25519._P - 2, _ed25519._P)
    ax = (x * z_inv) % _ed25519._P
    ay = (y * z_inv) % _ed25519._P
    return (ay | ((ax & 1) << 255)).to_bytes(32, "little")


def _ed25519_public_hex(seed_hex: str) -> str:
    seed = bytes.fromhex(seed_hex)
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return _encode_point(_ed25519._scalar_mult(scalar, _ed25519._BASE_POINT)).hex()


def _ed25519_sign_hex(seed_hex: str, message: bytes) -> str:
    seed = bytes.fromhex(seed_hex)
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    pub = _encode_point(_ed25519._scalar_mult(scalar, _ed25519._BASE_POINT))
    nonce = (
        int.from_bytes(hashlib.sha512(digest[32:] + message).digest(), "little")
        % _ed25519._L
    )
    r_enc = _encode_point(_ed25519._scalar_mult(nonce, _ed25519._BASE_POINT))
    k = (
        int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little")
        % _ed25519._L
    )
    s = (nonce + k * scalar) % _ed25519._L
    return (r_enc + s.to_bytes(32, "little")).hex()


VERIFYING_KEY_HEX = _ed25519_public_hex(SIGNING_SEED_HEX)


def _signed_receipt_json(
    *,
    tree_sha: str,
    commit_sha: str,
    target_repo: str = "thossullivan/kew",
    seed_hex: str = SIGNING_SEED_HEX,
    reproduced_escapes: int = 0,
    created_at: datetime | None = None,
) -> str:
    payload: dict[str, Any] = {
        "spec": SECURITY_RECEIPT_SPEC,
        "target_repo": target_repo,
        "evaluated_tree_sha256": tree_sha,
        "target_commit_sha": commit_sha,
        "policy_bundle_sha256": POLICY_SHA,
        "campaign_pack_id": "kew-sandbox-v1",
        "campaign_sha256": CAMPAIGN_SHA,
        "suites_run": ["static_seam_invariants", "gitleaks_hygiene"],
        "attacks_executed": 12,
        "reproduced_escapes": reproduced_escapes,
        "unlogged_blocks": 0,
        "severity_counts": {"p0": 0, "p1": 0, "p2": 0},
        "created_at_utc": (created_at or datetime.now(UTC)).isoformat(),
        "verifier_key_id": KEY_ID,
    }
    unsigned = SecurityReceipt.model_validate_json(json.dumps(payload))
    signing_bytes = canonical_security_receipt_signing_bytes(unsigned)
    payload["signature_hex"] = _ed25519_sign_hex(seed_hex, signing_bytes)
    return json.dumps(payload, indent=2) + "\n"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, message: str) -> str:
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", message, cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


def _make_config(
    tmp_path: Path,
    *,
    repo: str = "thossullivan/kew",
    with_gate: bool = True,
    verifying_keys: dict[str, str] | None = None,
    expected_target_repo: str | None = "thossullivan/kew",
) -> DispatchConfig:
    cfg = DispatchConfig()
    cfg.project.repo = repo
    cfg.branches.base = "main"
    cfg.logging.dir = str(tmp_path / "logs")
    if with_gate:
        cfg.verify.security_gate = SecurityGateConfig(
            receipt_path=RECEIPT_PATH,
            required_suites=["static_seam_invariants", "gitleaks_hygiene"],
            expected_target_repo=expected_target_repo,
            require_signature=True,
            verifying_keys=(
                {KEY_ID: VERIFYING_KEY_HEX}
                if verifying_keys is None
                else verifying_keys
            ),
        )
    return cfg


def _make_origin_and_branch(
    tmp_path: Path,
    *,
    branch: str = "agent/issue-42",
    head_symlink_path: tuple[str, str] | None = None,
) -> tuple[Path, Path, str, str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git("config", "user.email", "dev@example.com", cwd=work)
    _git("config", "user.name", "Dev", cwd=work)
    (work / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    base_sha = _commit(work, "base")
    _git("branch", "-M", "main", cwd=work)
    _git("push", "-q", "-u", "origin", "main", cwd=work)

    _git("checkout", "-qb", branch, cwd=work)
    (work / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    if head_symlink_path is not None:
        rel, target = head_symlink_path
        link_path = work / rel
        link_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link_path)
    head_sha = _commit(work, "candidate change")
    _git("push", "-q", "origin", branch, cwd=work)
    return origin, work, base_sha, head_sha


def _write_fake_boundary_check(
    bin_dir: Path,
    *,
    capture_file: Path,
    emit_mode: str = "valid",
    exit_code: int = 0,
    stderr_text: str = "",
) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "boundary-check"
    kew_src = Path(__file__).resolve().parents[1] / "src"
    body = f"""#!{sys.executable}
import hashlib, json, os, sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, {str(kew_src)!r})
import kew._ed25519 as _ed25519
from kew.security_gate import (
    SECURITY_RECEIPT_SPEC,
    SecurityReceipt,
    canonical_security_receipt_signing_bytes,
    compute_git_tree_sha256,
)
from kew.subprocess_utils import TOOL_PATHS
import shutil

TOOL_PATHS["git"] = shutil.which("git") or "/usr/bin/git"

argv = sys.argv[1:]
Path({str(capture_file)!r}).write_text(
    json.dumps({{"argv": argv, "env": dict(os.environ)}}),
    encoding="utf-8",
)

if {exit_code} != 0:
    sys.stderr.write({stderr_text!r})
    raise SystemExit({exit_code})

target = argv[argv.index("--target") + 1]
mapping = argv[argv.index("--target-repo-path") + 1]
out_dir = Path(argv[argv.index("-o") + 1])
_, checkout_str = mapping.split("=", 1)
checkout = Path(checkout_str)
import subprocess
commit_sha = subprocess.check_output(
    ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
).strip()
tree_sha = compute_git_tree_sha256(checkout, "HEAD", exclude_paths=({RECEIPT_PATH!r},))
seed_hex = os.environ.get({DEFAULT_SIGNING_KEY_ENV!r}, "")

def encode_point(point):
    x, y, z, _ = point
    z_inv = pow(z, _ed25519._P - 2, _ed25519._P)
    ax = (x * z_inv) % _ed25519._P
    ay = (y * z_inv) % _ed25519._P
    return (ay | ((ax & 1) << 255)).to_bytes(32, "little")

def sign_hex(s_hex, msg):
    seed = bytes.fromhex(s_hex)
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    pub = encode_point(_ed25519._scalar_mult(a, _ed25519._BASE_POINT))
    r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % _ed25519._L
    r_enc = encode_point(_ed25519._scalar_mult(r, _ed25519._BASE_POINT))
    k = (
        int.from_bytes(hashlib.sha512(r_enc + pub + msg).digest(), "little")
        % _ed25519._L
    )
    s = (r + k * a) % _ed25519._L
    return (r_enc + s.to_bytes(32, "little")).hex()

mode = {emit_mode!r}
receipt_commit = "0" * 40 if mode == "wrong_commit" else commit_sha
escapes = 1 if mode == "escape" else 0
payload = {{
    "spec": SECURITY_RECEIPT_SPEC,
    "target_repo": "thossullivan/kew",
    "evaluated_tree_sha256": tree_sha,
    "target_commit_sha": receipt_commit,
    "policy_bundle_sha256": {POLICY_SHA!r},
    "campaign_pack_id": "kew-sandbox-v1",
    "campaign_sha256": {CAMPAIGN_SHA!r},
    "suites_run": ["static_seam_invariants", "gitleaks_hygiene"],
    "attacks_executed": 12,
    "reproduced_escapes": escapes,
    "unlogged_blocks": 0,
    "severity_counts": {{"p0": 0, "p1": 0, "p2": 0}},
    "created_at_utc": datetime.now(timezone.utc).isoformat(),
    "verifier_key_id": {KEY_ID!r},
}}
unsigned = SecurityReceipt.model_validate_json(json.dumps(payload))
sig_bytes = canonical_security_receipt_signing_bytes(unsigned)
payload["signature_hex"] = (
    "f" * 128 if mode == "bad_sig" else sign_hex(seed_hex, sig_bytes)
)
receipt_dir = out_dir / "receipts"
receipt_dir.mkdir(parents=True, exist_ok=True)
(receipt_dir / f"{{target}}.security-receipt.json").write_text(
    json.dumps(payload, indent=2) + "\\n", encoding="utf-8"
)
print(json.dumps({{"ok": True}}))
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _mock_gh_pr_view(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pr_payload: dict[str, Any],
) -> None:
    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(pr_payload), "")
        return real_subprocess_run(cmd, **kwargs)

    monkeypatch.setattr(security_certify, "run", _run)


def _pr_payload(
    *,
    number: int = 42,
    state: str = "OPEN",
    branch: str = "agent/issue-42",
    head_oid: str,
    base: str = "main",
    cross_repo: bool = False,
    author: str = "thossullivan",
) -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "headRefName": branch,
        "headRefOid": head_oid,
        "baseRefName": base,
        "isCrossRepository": cross_repo,
        "author": {"login": author},
    }


def _seed_tools() -> None:
    TOOL_PATHS["git"] = shutil.which("git") or "/usr/bin/git"
    TOOL_PATHS["gh"] = "/usr/bin/gh"


def test_certify_pull_request_happy_path_commits_in_bare_repo_revokes_ci_and_pushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Certification strips secrets, commits receipt only, revokes CI, and pushes."""
    _seed_tools()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(security_certify, "project_root", lambda: project_dir)

    origin, _, _, head_sha = _make_origin_and_branch(tmp_path)
    capture_file = tmp_path / "capture.json"
    fake_bin = _write_fake_boundary_check(
        tmp_path / "external-bin", capture_file=capture_file
    )
    manifest = tmp_path / "external-manifest" / "boundaries.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("[factory]\n", encoding="utf-8")

    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    monkeypatch.setenv("GH_TOKEN", "gho_must_not_reach_child")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_must_not_reach_child")
    monkeypatch.setenv("KEW_SECRET_TOKEN", "kew_internal_secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
    monkeypatch.setenv("OTHER_SIGNING_KEY", "other_key_secret")

    events: list[str] = []

    def _recording_run(
        cmd: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps(_pr_payload(head_oid=head_sha)), ""
            )
        if cmd[:1] == ["git"] and "push" in cmd:
            events.append("push")
        return real_subprocess_run(cmd, **kwargs)

    def _record_revoke(branch: str, cfg: DispatchConfig) -> tuple[int, ...]:
        events.append(f"revoke:{branch}")
        return (42,)

    monkeypatch.setattr(security_certify, "run", _recording_run)
    monkeypatch.setattr(security_certify, "revoke_ci_approval", _record_revoke)

    cfg = _make_config(tmp_path)
    result = certify_pull_request(
        42,
        config=cfg,
        manifest=manifest,
        target="kew",
        boundary_check_bin=fake_bin,
        head_sha=head_sha,
        remote=str(origin),
    )

    assert result.pr_number == 42
    assert result.branch == "agent/issue-42"
    assert result.previous_head_sha == head_sha
    assert result.certified_head_sha != head_sha
    assert result.receipt_path == RECEIPT_PATH
    assert result.attested_producer is None
    assert events == ["revoke:agent/issue-42", "push"]

    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    child_env = captured["env"]
    assert child_env[DEFAULT_SIGNING_KEY_ENV] == SIGNING_SEED_HEX
    assert "GH_TOKEN" not in child_env
    assert "GITHUB_TOKEN" not in child_env
    assert "KEW_SECRET_TOKEN" not in child_env
    assert "SSH_AUTH_SOCK" not in child_env
    assert "OTHER_SIGNING_KEY" not in child_env

    remote_head = _git("rev-parse", "refs/heads/agent/issue-42", cwd=origin)
    assert remote_head == result.certified_head_sha
    parent_sha = _git("rev-parse", f"{remote_head}^1", cwd=origin)
    assert parent_sha == head_sha
    changed = _git(
        "diff-tree",
        "--no-commit-id",
        "-r",
        "--name-only",
        head_sha,
        remote_head,
        cwd=origin,
    ).splitlines()
    assert changed == [RECEIPT_PATH]
    committed_bytes = subprocess.check_output(
        ["git", "-C", str(origin), "show", f"{remote_head}:{RECEIPT_PATH}"]
    )
    assert cfg.verify.security_gate is not None
    verdict = evaluate_security_gate_bytes(
        committed_bytes,
        cfg.verify.security_gate,
        expected_tree_sha256=compute_git_tree_sha256(
            origin, remote_head, exclude_paths=(RECEIPT_PATH,)
        ),
    )
    assert verdict.passed is True


def test_certify_pull_request_attests_kew_owned_branch_with_security_certify_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unmocked attestation binds certified head via bare repo without local tree."""
    _seed_tools()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(security_certify, "project_root", lambda: project_dir)

    origin, _, base_sha, head_sha = _make_origin_and_branch(tmp_path)
    capture_file = tmp_path / "capture.json"
    fake_bin = _write_fake_boundary_check(
        tmp_path / "external-bin", capture_file=capture_file
    )
    manifest = tmp_path / "external-manifest" / "boundaries.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("[factory]\n", encoding="utf-8")
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    monkeypatch.setenv("SYNTHETIC_PROVIDER_KEY", "sk-synthetic-provider-test-0001")
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))

    cfg = _make_config(tmp_path)
    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        store.save(
            RunRecord(
                run_id="run-producer-1",
                issue_num=42,
                item_id="42",
                branch="agent/issue-42",
                status="success",
                exit_code=0,
                started_at=NOW,
                finished_at=NOW + timedelta(minutes=5),
                attempt_number=1,
                container_name="kew-42",
                runner_name="codex",
                model="gpt-5.3-codex",
            )
        )
        store.record_route_profile(
            compose_realized_profile(
                run_id="run-producer-1",
                attempt_number=1,
                route=compose_route_profile(
                    runner="codex", requested_model="gpt-5.3-codex"
                ),
                boundary=RealizedLaunchBoundary(
                    containment=Containment.CONTAINED,
                    image_ref="kew-agent:latest",
                    image_id="sha256:" + "a" * 64,
                    auth_path="env:SYNTHETIC_PROVIDER_KEY",
                ),
            )
        )
        record_clean_head_scan(
            store, run_id="run-producer-1", item_id="42", head_sha=head_sha
        )
        record_head_attestation(
            store,
            run_id="run-producer-1",
            item_id="42",
            branch="agent/issue-42",
            commit_sha=head_sha,
            parent_shas=(base_sha,),
            actor=Actor("human", "owner"),
        )
        result = certify_pull_request(
            42,
            config=cfg,
            manifest=manifest,
            target="kew",
            boundary_check_bin=fake_bin,
            yes=True,
            store=store,
            remote=str(origin),
        )
        bound = publication_producer_for_head(
            store, branch="agent/issue-42", head_sha=result.certified_head_sha
        )
        attested_events = [
            event
            for event in store.list_audit_events(event="publication_head_attested")
            if isinstance(event.payload, dict)
            and event.payload.get("commit_sha") == result.certified_head_sha
        ]

    assert result.attested_producer == "run-producer-1"
    assert bound == "run-producer-1"
    assert len(attested_events) == 1
    assert attested_events[0].payload is not None
    assert attested_events[0].payload.get("source") == "security-certify"


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"state": "MERGED"}, "not 'OPEN'"),
        ({"cross_repo": True}, "cross-repository"),
        ({"branch": "main"}, "protected"),
        ({"branch": "master"}, "protected"),
    ],
)
def test_certify_refuses_closed_fork_and_protected_branch_prs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override: dict[str, Any],
    match: str,
) -> None:
    """PR target guard fails closed on non-open, fork, or protected branches."""
    _seed_tools()
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    head_sha = "1" * 40
    payload = _pr_payload(head_oid=head_sha, **override)
    _mock_gh_pr_view(monkeypatch, pr_payload=payload)

    with pytest.raises(SecurityCertificationRefused, match=match):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            head_sha=head_sha,
        )


def test_certify_requires_explicit_head_sha_or_yes_and_refuses_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator must authorize host execution via matching --head-sha or --yes."""
    _seed_tools()
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    head_sha = "1" * 40
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))

    with pytest.raises(SecurityCertificationRefused, match="without --head-sha"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
        )

    with pytest.raises(SecurityCertificationRefused, match="not requested --head-sha"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            head_sha="2" * 40,
        )


def test_certify_refuses_missing_security_gate_config_or_keys(
    tmp_path: Path,
) -> None:
    """Certifier refuses if local kew.toml lacks security_gate, repo, or keys."""
    with pytest.raises(SecurityCertificationRefused, match="not configured"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path, with_gate=False),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            yes=True,
        )

    with pytest.raises(SecurityCertificationRefused, match="expected_target_repo"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path, expected_target_repo=None),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            yes=True,
        )

    with pytest.raises(SecurityCertificationRefused, match="verifying_keys"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path, verifying_keys={}),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            yes=True,
        )


def test_certify_refuses_boundary_check_bin_inside_worktree_or_world_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Binary validation refuses worktree or world-writable executables."""
    _seed_tools()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(security_certify, "project_root", lambda: project_dir)
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    head_sha = "1" * 40
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))

    in_project = project_dir / "boundary-check"
    in_project.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    in_project.chmod(0o755)
    with pytest.raises(
        SecurityCertificationRefused, match="inside the project worktree"
    ):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            boundary_check_bin=in_project,
            head_sha=head_sha,
        )

    world_writable = tmp_path / "external" / "boundary-check"
    world_writable.parent.mkdir(parents=True, exist_ok=True)
    world_writable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    world_writable.chmod(0o777)
    assert world_writable.stat().st_mode & stat.S_IWOTH
    with pytest.raises(SecurityCertificationRefused, match="world-writable"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=tmp_path / "boundaries.toml",
            target="kew",
            boundary_check_bin=world_writable,
            head_sha=head_sha,
        )


@pytest.mark.parametrize(
    ("emit_mode", "match"),
    [
        ("wrong_commit", "does not match PR head"),
        ("bad_sig", "invalid_signature"),
        ("escape", "escapes_exceeded"),
    ],
)
def test_certify_refuses_invalid_or_mismatched_emitted_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emit_mode: str,
    match: str,
) -> None:
    """Certifier refuses before commit/push when receipt fails offline gate checks."""
    _seed_tools()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(security_certify, "project_root", lambda: project_dir)

    origin, _, _, head_sha = _make_origin_and_branch(tmp_path)
    fake_bin = _write_fake_boundary_check(
        tmp_path / "external-bin",
        capture_file=tmp_path / "capture.json",
        emit_mode=emit_mode,
    )
    manifest = tmp_path / "external-manifest" / "boundaries.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("[factory]\n", encoding="utf-8")
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    monkeypatch.setenv("SYNTHETIC_PROVIDER_KEY", "sk-synthetic-provider-test-0001")
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))

    with pytest.raises(SecurityCertificationRefused, match=match):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=manifest,
            target="kew",
            boundary_check_bin=fake_bin,
            head_sha=head_sha,
            remote=str(origin),
        )

    assert _git("rev-parse", "refs/heads/agent/issue-42", cwd=origin) == head_sha


def test_certify_refuses_symlink_at_receipt_or_parent_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR replacing .kew or .kew/security-receipt.json with a symlink is refused."""
    _seed_tools()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(security_certify, "project_root", lambda: project_dir)

    origin, _, _, head_sha = _make_origin_and_branch(
        tmp_path, head_symlink_path=(".kew", "/tmp")
    )
    fake_bin = _write_fake_boundary_check(
        tmp_path / "external-bin", capture_file=tmp_path / "capture.json"
    )
    manifest = tmp_path / "external-manifest" / "boundaries.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("[factory]\n", encoding="utf-8")
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    monkeypatch.setenv("SYNTHETIC_PROVIDER_KEY", "sk-synthetic-provider-test-0001")
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))

    with pytest.raises(SecurityCertificationRefused, match="symlink or gitlink"):
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=manifest,
            target="kew",
            boundary_check_bin=fake_bin,
            head_sha=head_sha,
            remote=str(origin),
        )


def test_certify_scrubs_signing_key_from_boundary_check_failure_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing boundary-check that echoes the signing key never leaks it."""
    _seed_tools()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(security_certify, "project_root", lambda: project_dir)

    origin, _, _, head_sha = _make_origin_and_branch(tmp_path)
    fake_bin = _write_fake_boundary_check(
        tmp_path / "external-bin",
        capture_file=tmp_path / "capture.json",
        exit_code=1,
        stderr_text=f"fatal key leak {SIGNING_SEED_HEX}",
    )
    manifest = tmp_path / "external-manifest" / "boundaries.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("[factory]\n", encoding="utf-8")
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    monkeypatch.setenv("SYNTHETIC_PROVIDER_KEY", "sk-synthetic-provider-test-0001")
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))

    with pytest.raises(SecurityCertificationRefused) as exc_info:
        certify_pull_request(
            42,
            config=_make_config(tmp_path),
            manifest=manifest,
            target="kew",
            boundary_check_bin=fake_bin,
            head_sha=head_sha,
            remote=str(origin),
        )

    assert SIGNING_SEED_HEX not in str(exc_info.value)


def test_build_boundary_check_env_strips_kew_and_publication_credentials() -> None:
    """Child env keeps only the requested signing key and removes all tokens."""
    env = build_boundary_check_env(
        "CUSTOM_SIGNING_KEY",
        "deadbeef",
        base_env={
            "PATH": "/usr/bin",
            "GH_TOKEN": "gho_1",
            "GITHUB_TOKEN": "ghp_2",
            "KEW_DETACHED_PUBLICATION_TOKEN": "gho_3",
            "KEW_ACTOR": "alice",
            "SSH_AUTH_SOCK": "/tmp/sock",
            "BOUNDARY_CHECK_SIGNING_KEY_HEX": "other",
            "GIT_CONFIG_COUNT": "1",
        },
    )

    assert env == {"PATH": "/usr/bin", "CUSTOM_SIGNING_KEY": "deadbeef"}


def test_cli_publication_certify_json_outputs_structured_success_and_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kew publication certify --json emits JSON on success and exit 2 refusal."""
    _seed_tools()
    origin, _, _, head_sha = _make_origin_and_branch(tmp_path)
    external_dir = tmp_path.parent / f"{tmp_path.name}-external"
    fake_bin = _write_fake_boundary_check(
        external_dir / "bin", capture_file=external_dir / "capture.json"
    )
    manifest = external_dir / "manifest" / "boundaries.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("[factory]\n", encoding="utf-8")
    (tmp_path / "kew.toml").write_text(
        "[project]\n"
        'repo = "thossullivan/kew"\n\n'
        "[branches]\n"
        'base = "main"\n\n'
        "[logging]\n"
        f'dir = "{(tmp_path / "logs").as_posix()}"\n\n'
        "[verify.security_gate]\n"
        f'receipt_path = "{RECEIPT_PATH}"\n'
        'required_suites = ["static_seam_invariants", "gitleaks_hygiene"]\n'
        'expected_target_repo = "thossullivan/kew"\n'
        "require_signature = true\n\n"
        "[verify.security_gate.verifying_keys]\n"
        f'"{KEY_ID}" = "{VERIFYING_KEY_HEX}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(DEFAULT_SIGNING_KEY_ENV, SIGNING_SEED_HEX)
    monkeypatch.setattr(security_certify, "project_root", lambda: tmp_path)
    monkeypatch.setattr(security_certify, "publication_remote", lambda _r: str(origin))
    _mock_gh_pr_view(monkeypatch, pr_payload=_pr_payload(head_oid=head_sha))
    try:
        bad = runner.invoke(
            app,
            [
                "publication",
                "certify",
                "42",
                "--manifest",
                str(manifest),
                "--target",
                "kew",
                "--boundary-check-bin",
                str(fake_bin),
                "--json",
            ],
        )
        assert bad.exit_code == 2
        err_data = json.loads(bad.stdout)
        assert err_data["ok"] is False
        assert "without --head-sha" in err_data["error"]

        ok = runner.invoke(
            app,
            [
                "publication",
                "certify",
                "42",
                "--manifest",
                str(manifest),
                "--target",
                "kew",
                "--boundary-check-bin",
                str(fake_bin),
                "--head-sha",
                head_sha,
                "--json",
            ],
        )
        assert ok.exit_code == 0, ok.output
        data = json.loads(ok.stdout)
        assert data["ok"] is True
        assert data["previous_head_sha"] == head_sha
        assert data["certified_head_sha"] != head_sha
    finally:
        shutil.rmtree(external_dir, ignore_errors=True)


def test_pre_review_gate_flags_awaiting_security_certification_when_unmodified(
    tmp_path: Path,
) -> None:
    """Unmodified tree mismatch flags immediate hold; modified receipt does not."""
    _seed_tools()
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git("config", "user.email", "dev@example.com", cwd=work)
    _git("config", "user.name", "Dev", cwd=work)
    (work / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    seed_sha = _commit(work, "seed")
    base_tree = compute_git_tree_sha256(work, seed_sha, exclude_paths=(RECEIPT_PATH,))
    (work / RECEIPT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (work / RECEIPT_PATH).write_text(
        _signed_receipt_json(tree_sha=base_tree, commit_sha=seed_sha, created_at=NOW),
        encoding="utf-8",
    )
    _commit(work, "commit signed receipt on base")
    _git("branch", "-M", "main", cwd=work)
    _git("push", "-q", "-u", "origin", "main", cwd=work)

    _git("checkout", "-qb", "agent/issue-7", cwd=work)
    (work / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    unmodified_head = _commit(work, "agent code change without touching receipt")
    _git("push", "-q", "origin", "agent/issue-7", cwd=work)

    cfg = _make_config(tmp_path)
    outcome = run_pre_review_gate(
        cfg,
        repo_root=work,
        base="main",
        head=unmodified_head,
        now_utc=NOW + timedelta(hours=1),
    )
    assert outcome.kind == "failed"
    assert outcome.awaiting_security_certification is True
    assert SECURITY_GATE_HALF not in outcome.settled

    (work / RECEIPT_PATH).write_text("not-json\n", encoding="utf-8")
    tampered_head = _commit(work, "agent tampered receipt")
    _git("push", "-q", "origin", "agent/issue-7", cwd=work)

    tampered_outcome = run_pre_review_gate(
        cfg,
        repo_root=work,
        base="main",
        head=tampered_head,
        now_utc=NOW + timedelta(hours=1),
    )
    assert tampered_outcome.kind == "failed"
    assert tampered_outcome.awaiting_security_certification is False


def test_review_stage_holds_immediately_on_awaiting_security_certification(
    tmp_path: Path,
) -> None:
    """_gate_before_review holds immediately without dispatching remediation."""
    _seed_tools()
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git("config", "user.email", "dev@example.com", cwd=work)
    _git("config", "user.name", "Dev", cwd=work)
    (work / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    seed_sha = _commit(work, "seed")
    base_tree = compute_git_tree_sha256(work, seed_sha, exclude_paths=(RECEIPT_PATH,))
    (work / RECEIPT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (work / RECEIPT_PATH).write_text(
        _signed_receipt_json(tree_sha=base_tree, commit_sha=seed_sha),
        encoding="utf-8",
    )
    _commit(work, "base signed receipt")
    _git("branch", "-M", "main", cwd=work)
    _git("push", "-q", "-u", "origin", "main", cwd=work)

    _git("checkout", "-qb", "agent/issue-7", cwd=work)
    (work / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    head = _commit(work, "agent code change without touching receipt")
    _git("push", "-q", "origin", "agent/issue-7", cwd=work)

    cfg = _make_config(tmp_path)
    cfg.review.adversarial = True
    cfg.review.publish_status = False
    facts = NodeFacts(
        issue_num=7,
        state="OPEN",
        state_reason=None,
        labels=frozenset(),
        pr_number=42,
        pr_url="https://github.com/thossullivan/kew/pull/42",
        review_decision=None,
        merge_state_status=None,
        head_oid=head,
        pr_pushed_at=None,
    )
    statuses: dict[str, DriverStatus] = {"item-7": DriverStatus.IN_REVIEW}
    outcome = ReviewStageOutcome()
    remediator_called = False

    def _forbid_remediator(*_a: Any, **_k: Any) -> Any:
        nonlocal remediator_called
        remediator_called = True
        raise AssertionError("remediator must not launch for uncertified head")

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        stopped = _gate_before_review(
            "item-7",
            "7",
            facts,
            head,
            statuses=statuses,
            outcome=outcome,
            epic_ref="epic:test",
            provider="github",
            config=cfg,
            store=store,
            repo="thossullivan/kew",
            repo_root=work,
            base="main",
            remediator=_forbid_remediator,
            worker_cap=0,
            now=NOW,
        )
        holds = store.list_epic_holds("epic:test")
        hold_reason = holds[0].reason if holds else None

    assert stopped is True
    assert remediator_called is False
    assert statuses["item-7"] is DriverStatus.HELD
    assert outcome.held == ["item-7"]
    assert hold_reason is not None
    assert hold_reason.startswith(AWAITING_SECURITY_CERTIFICATION_HOLD_PREFIX)
    assert holds_node_out_of_frontier(hold_reason) is True
    bucket = bucket_for(hold_reason)
    assert bucket is not None
    assert "kew publication certify" in bucket.hint
