"""Differential Hypothesis parity checks between Rust `kew-boundary` and Python.

Set KEW_BOUNDARY_BIN to the built binary. From kew/ run
`uv run python ../crates/kew-boundary/scripts/check_parity.py`.
Use --eol-only, --guard-only or --scan-only to isolate one set of checks.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus

from hypothesis import given, settings
from hypothesis import strategies as st

from kew import _ed25519, publication_scan
from kew._boundary import (
    eval_eol_feed_via_boundary,
    scan_bytes_via_boundary,
    tree_hash_via_boundary,
    verify_audit_chain_via_boundary,
    verify_ed25519_via_boundary,
    verify_receipt_via_boundary,
)
from kew.audit_chain import (
    CHAIN_FORMAT_ITEM_KEYS,
    CHAIN_FORMAT_LEGACY,
    GENESIS_PREV,
    ChainRow,
    entry_hash,
    verify_chain,
)
from kew.config import DispatchConfig
from kew.model_eol_feed import FeedError, feed_to_registry_rows, parse_model_eol_feed
from kew.proof_gate import (
    ProofArtifactRef,
    ProofReceipt,
    canonical_proof_receipt_signing_bytes,
    verify_proof_receipt_signature,
)
from kew.publication_artifact import MANIFEST_NAME, WORKSPACE_SCOPE, read_artifact
from kew.publication_filter import filter_artifact
from kew.security import render_security_hook
from kew.security_gate import (
    SecurityReceipt,
    SeverityCounts,
    _compute_git_tree_sha256_python,
    canonical_security_receipt_signing_bytes,
    verify_security_receipt_signature,
)
from kew.subprocess_utils import TOOL_PATHS, preflight_tools, run_bytes

REPO_ROOT = Path(__file__).resolve().parents[3]


def _encode_point(pt: _ed25519._Point) -> bytes:
    x, y, z, _ = pt
    z_inv = pow(z, _ed25519._P - 2, _ed25519._P)
    ax = (x * z_inv) % _ed25519._P
    ay = (y * z_inv) % _ed25519._P
    encoded = ay | ((ax & 1) << 255)
    return encoded.to_bytes(32, "little")


def _rfc8032_sign(seed: bytes, message: bytes) -> tuple[bytes, bytes]:
    digest = hashlib.sha512(seed).digest()
    a = int.from_bytes(digest[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = digest[32:]
    pub = _encode_point(_ed25519._scalar_mult(a, _ed25519._BASE_POINT))
    r = (
        int.from_bytes(hashlib.sha512(prefix + message).digest(), "little")
        % _ed25519._L
    )
    r_enc = _encode_point(_ed25519._scalar_mult(r, _ed25519._BASE_POINT))
    k = (
        int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little")
        % _ed25519._L
    )
    s = (r + k * a) % _ed25519._L
    return pub, r_enc + s.to_bytes(32, "little")


def _configure_boundary_binary() -> Path:
    raw = os.environ.get("KEW_BOUNDARY_BIN")
    if raw:
        path = Path(raw).resolve()
    else:
        target_dir = Path(
            os.environ.get(
                "CARGO_TARGET_DIR", REPO_ROOT / "crates" / "kew-boundary" / "target"
            )
        )
        path = target_dir / "release" / "kew-boundary"
    if not path.is_file():
        raise SystemExit(f"kew-boundary binary not found at {path}")
    preflight_tools(required=("git",))
    TOOL_PATHS["kew-boundary"] = str(path)
    return path


@settings(max_examples=25, deadline=None)
@given(
    seed=st.binary(min_size=32, max_size=32),
    message=st.binary(min_size=0, max_size=256),
)
def _check_ed25519_parity(seed: bytes, message: bytes) -> None:
    pub, sig = _rfc8032_sign(seed, message)
    py_ok = _ed25519.verify_ed25519_python(pub, message, sig)
    rs_ok = verify_ed25519_via_boundary(pub, message, sig)
    assert py_ok is True
    assert rs_ok is True

    tampered = message + b"\x00"
    assert _ed25519.verify_ed25519_python(pub, tampered, sig) is False
    assert verify_ed25519_via_boundary(pub, tampered, sig) is False


@settings(max_examples=20, deadline=None)
@given(
    seed=st.binary(min_size=32, max_size=32),
    payload_text=st.text(min_size=0, max_size=60),
    offset_minutes=st.integers(min_value=-720, max_value=720),
    micros=st.integers(min_value=0, max_value=999_999),
)
def _check_receipt_parity(
    seed: bytes, payload_text: str, offset_minutes: int, micros: int
) -> None:
    tz = timezone(timedelta(minutes=offset_minutes))
    created = datetime(2026, 12, 22, 12, 34, 56, micros, tzinfo=tz)
    key_id = "kew-parity-key"

    proof_unsigned = ProofReceipt(
        kind="formal",
        prover="lean4",
        prover_version="4.18.0",
        toolchain_image_digest="sha256:" + "a" * 64,
        target_repo="thossullivan/kew",
        target_commit_sha="b" * 40,
        evaluated_tree_sha256="c" * 64,
        spec_tree_sha256="d" * 64,
        checks_executed=3,
        sorry_count=0,
        admit_count=0,
        unapproved_axioms=(),
        unsafe_or_partial_count=0,
        failed_checks=0,
        artifacts=(
            ProofArtifactRef(
                name=f"cert-{payload_text[:12]}" or "cert",
                kind="certificate",
                sha256="e" * 64,
                path="proofs/out.olean",
            ),
        ),
        created_at_utc=created,
        verifier_key_id=key_id,
    )
    proof_bytes = canonical_proof_receipt_signing_bytes(proof_unsigned)
    pub, sig = _rfc8032_sign(seed, proof_bytes)
    proof_signed = proof_unsigned.model_copy(update={"signature_hex": sig.hex()})
    assert verify_proof_receipt_signature(proof_signed, verifying_key_hex=pub.hex())
    rs_proof = verify_receipt_via_boundary(
        "proof",
        proof_signed.model_dump_json().encode("utf-8"),
        pub.hex(),
        key_id=key_id,
    )
    assert rs_proof is not None and rs_proof["ok"] is True, rs_proof
    assert rs_proof["canonical_sha256"] == hashlib.sha256(proof_bytes).hexdigest()

    sec_unsigned = SecurityReceipt(
        target_repo="thossullivan/kew",
        evaluated_tree_sha256="1" * 64,
        target_commit_sha="2" * 40,
        policy_bundle_sha256="3" * 64,
        campaign_pack_id=f"pack-{payload_text[:12]}" or "pack",
        campaign_sha256="4" * 64,
        suites_run=("seam_contracts", "gitleaks_hygiene"),
        attacks_executed=12,
        reproduced_escapes=0,
        unlogged_blocks=0,
        severity_counts=SeverityCounts(p0=0, p1=0, p2=1),
        created_at_utc=created,
        verifier_key_id=key_id,
    )
    sec_bytes = canonical_security_receipt_signing_bytes(sec_unsigned)
    pub2, sig2 = _rfc8032_sign(seed, sec_bytes)
    sec_signed = sec_unsigned.model_copy(update={"signature_hex": sig2.hex()})
    assert verify_security_receipt_signature(sec_signed, verifying_key_hex=pub2.hex())
    rs_sec = verify_receipt_via_boundary(
        "security",
        sec_signed.model_dump_json().encode("utf-8"),
        pub2.hex(),
        key_id=key_id,
    )
    assert rs_sec is not None and rs_sec["ok"] is True, rs_sec
    assert rs_sec["canonical_sha256"] == hashlib.sha256(sec_bytes).hexdigest()


@settings(max_examples=25, deadline=None)
@given(
    payloads=st.lists(st.text(min_size=0, max_size=80), min_size=1, max_size=6),
    upgrade_at=st.integers(min_value=0, max_value=6),
    break_link=st.booleans(),
)
def _check_audit_chain_parity(
    payloads: list[str], upgrade_at: int, break_link: bool
) -> None:
    rows: list[ChainRow] = []
    prev = GENESIS_PREV
    for idx, text in enumerate(payloads, start=1):
        fmt = CHAIN_FORMAT_ITEM_KEYS if idx > upgrade_at else CHAIN_FORMAT_LEGACY
        row_prev = "f" * 64 if (break_link and idx == len(payloads)) else prev
        row = ChainRow(
            id=idx,
            timestamp=datetime(2026, 12, 22, 0, 0, idx, tzinfo=UTC).isoformat(),
            event="dispatch.event",
            run_id=f"run-{idx}",
            issue_num=idx,
            repo="thossullivan/kew",
            actor_type="host",
            actor_id="kew",
            endpoint=None,
            policy_hash="a" * 64,
            payload=json.dumps({"note": text}),
            prev_hash=row_prev,
            item_id=f"item-{idx}" if fmt == CHAIN_FORMAT_ITEM_KEYS else None,
            dedup_key=None,
            chain_format=fmt,
        )
        rows.append(row)
        prev = entry_hash(row)

    py_res = verify_chain(rows)
    rs_res = verify_audit_chain_via_boundary(rows)
    assert rs_res == {
        "ok": py_res.ok,
        "broken_at_id": py_res.broken_at_id,
        "head_hash": py_res.head_hash,
        "count": py_res.count,
    }, (py_res, rs_res)


def _check_tree_hash_parity() -> None:
    excludes = (".kew/security-receipt.json",)
    py_hash = _compute_git_tree_sha256_python(
        REPO_ROOT.resolve(), commit="HEAD", exclude_paths=excludes, env=None
    )
    rs_hash = tree_hash_via_boundary(REPO_ROOT, commit="HEAD", exclude_paths=excludes)
    assert rs_hash == py_hash, f"tree-hash mismatch: py={py_hash} rs={rs_hash}"


def _git_exec(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_git_repo(root: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git_exec(repo, "init", "-q", ".")
    _git_exec(repo, "config", "user.email", "t@example.com")
    _git_exec(repo, "config", "user.name", "T")
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git_exec(repo, "add", "-A")
    _git_exec(repo, "commit", "-qm", "base")
    return repo, _git_exec(repo, "rev-parse", "HEAD")


def _compare_extractors(
    binary: Path,
    repo: Path,
    base: str,
    out_root: Path,
    *,
    expect_code: int,
    extra_env: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    bash_script = REPO_ROOT / "docker" / "extract-artifact.sh"
    out_rs = out_root / "rs-artifact"
    out_sh = out_root / "sh-artifact"
    env = {**os.environ, **(extra_env or {})}
    res_rs = subprocess.run(
        [str(binary), "extract-artifact", base, str(out_rs)],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res_rs.returncode == expect_code, (
        f"rust extract-artifact exited {res_rs.returncode} != {expect_code}: "
        f"{res_rs.stderr}"
    )
    if shutil.which("jq") and shutil.which("sha256sum"):
        res_sh = subprocess.run(
            ["bash", str(bash_script), base, str(out_sh)],
            cwd=repo,
            capture_output=True,
            text=True,
            env={**env, "KEW_EXTRACT_FORCE_BASH": "1"},
            check=False,
        )
        assert res_sh.returncode == expect_code, (
            f"bash extract-artifact exited {res_sh.returncode} != {expect_code}: "
            f"{res_sh.stderr}"
        )
        if expect_code == 0:
            doc_rs = json.loads((out_rs / MANIFEST_NAME).read_text(encoding="utf-8"))
            doc_sh = json.loads((out_sh / MANIFEST_NAME).read_text(encoding="utf-8"))
            assert doc_rs == doc_sh, (doc_rs, doc_sh)
            blobs_rs = {p.name: p.read_bytes() for p in (out_rs / "blobs").iterdir()}
            blobs_sh = {p.name: p.read_bytes() for p in (out_sh / "blobs").iterdir()}
            assert blobs_rs == blobs_sh
    if expect_code != 0:
        assert not (out_rs / MANIFEST_NAME).exists()
    return out_rs, out_sh


def _check_extract_artifact_parity(binary: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="kew-extract-parity-") as td:
        tmp = Path(td)

        # 1. Mixed workspace: committed, staged, unstaged, untracked, exec, rename,
        # unusual names (spaces, quotes, non-ASCII, newline, pathspec magic),
        # dedup blobs.
        s1 = tmp / "mixed"
        s1.mkdir()
        repo, base = _make_git_repo(
            s1,
            {
                "keep.txt": "k\n",
                "committed.txt": "before\n",
                "staged.txt": "before\n",
                "unstaged.txt": "before\n",
                "removed.txt": "doomed\n",
                "before.txt": "moved\n",
                "uncached.txt": "still-here\n",
            },
        )
        (repo / ".git" / "info" / "exclude").write_text(
            "ignored.out\n", encoding="utf-8"
        )
        (repo / "committed.txt").write_text("same\n", encoding="utf-8")
        (repo / "with space.txt").write_text("same\n", encoding="utf-8")
        (repo / 'quote".txt').write_text("q\n", encoding="utf-8")
        (repo / "café.txt").write_text("c\n", encoding="utf-8")
        (repo / ":(top)").write_text("own\n", encoding="utf-8")
        _git_exec(repo, "mv", "before.txt", "after.txt")
        _git_exec(repo, "add", "-A")
        _git_exec(repo, "commit", "-qm", "work")
        (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
        _git_exec(repo, "add", "staged.txt")
        (repo / "unstaged.txt").write_text("worktree\n", encoding="utf-8")
        (repo / "removed.txt").unlink()
        _git_exec(repo, "rm", "-q", "--cached", "uncached.txt")
        (repo / "ignored.out").write_text("skip\n", encoding="utf-8")
        script = repo / "bin.sh"
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        script.chmod(0o755)

        out_rs, _ = _compare_extractors(binary, repo, base, s1, expect_code=0)
        artifact = read_artifact(out_rs)
        assert artifact.scope == WORKSPACE_SCOPE
        assert artifact.deletions == ("before.txt", "removed.txt")
        entry_map = {e.path: e for e in artifact.entries}
        assert entry_map["bin.sh"].mode == "100755"
        assert artifact.content(entry_map[":(top)"]) == b"own\n"
        assert artifact.content(entry_map["uncached.txt"]) == b"still-here\n"
        assert entry_map["committed.txt"].sha256 == entry_map["with space.txt"].sha256
        verdict = filter_artifact(artifact, existing_modes={}, destination_paths=[])
        assert {r.rule for r in verdict.rejections} == {"colon"}

        # 2. Non-empty output dir, bad base and output inside the checkout.
        res_nonempty = subprocess.run(
            [str(binary), "extract-artifact", base, str(out_rs)],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_nonempty.returncode == 7
        _compare_extractors(
            binary, repo, "not-a-commit", s1 / "bad-base", expect_code=4
        )
        res_inside = subprocess.run(
            [str(binary), "extract-artifact", base, str(repo / "nested-out")],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_inside.returncode == 11

        # 3. Symlink directory component -> exit 8, never reads outside target.
        s2 = tmp / "symlink-dir"
        s2.mkdir()
        outside = s2 / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("never-leak\n", encoding="utf-8")
        repo2, base2 = _make_git_repo(s2, {"a.txt": "1\n"})
        (repo2 / "d").symlink_to(outside, target_is_directory=True)
        out_s2, _ = _compare_extractors(binary, repo2, base2, s2 / "out", expect_code=8)
        assert all(
            b"never-leak" not in b.read_bytes() for b in (out_s2 / "blobs").iterdir()
        )

        # 4. Gitlink with no worktree dir -> exit 8.
        s3 = tmp / "gitlink"
        s3.mkdir()
        repo3, base3 = _make_git_repo(s3, {"a.txt": "1\n"})
        _git_exec(repo3, "update-index", "--add", "--cacheinfo", f"160000,{base3},sub")
        _compare_extractors(binary, repo3, base3, s3 / "out", expect_code=8)

        # 5. Tracked file replaced by FIFO -> exit 10 without hanging.
        s4 = tmp / "fifo"
        s4.mkdir()
        repo4, base4 = _make_git_repo(s4, {"a.txt": "1\n"})
        (repo4 / "a.txt").unlink()
        os.mkfifo(repo4 / "a.txt")
        _compare_extractors(binary, repo4, base4, s4 / "out", expect_code=10)

        # 6. --assume-unchanged -> exit 9; unmerged path -> exit 6.
        s5 = tmp / "assume"
        s5.mkdir()
        repo5, base5 = _make_git_repo(s5, {"a.txt": "1\n"})
        _git_exec(repo5, "update-index", "--assume-unchanged", "a.txt")
        _compare_extractors(binary, repo5, base5, s5 / "out", expect_code=9)

        s6 = tmp / "unmerged"
        s6.mkdir()
        repo6, base6 = _make_git_repo(s6, {"a.txt": "one\n"})
        trunk = _git_exec(repo6, "rev-parse", "--abbrev-ref", "HEAD")
        _git_exec(repo6, "checkout", "-qb", "side")
        (repo6 / "a.txt").write_text("side\n", encoding="utf-8")
        _git_exec(repo6, "commit", "-am", "side")
        _git_exec(repo6, "checkout", "-q", trunk)
        (repo6 / "a.txt").write_text("trunk\n", encoding="utf-8")
        _git_exec(repo6, "commit", "-am", "trunk")
        subprocess.run(
            ["git", "-C", str(repo6), "merge", "side"], capture_output=True, text=True
        )
        _compare_extractors(binary, repo6, base6, s6 / "out", expect_code=6)


def _compare_eol(
    payload: dict,
    *,
    via: str | None = None,
    days: int = 90,
    allow_http: bool = False,
    invalid: bool = False,
) -> None:
    now = datetime.fromisoformat("2026-03-01T01:30:00.123456+02:00")
    args = ["kew-boundary", "eval-eol-feed", "--now", now.isoformat()]
    if days != 90:
        args.extend(["--days", str(days)])
    if via is not None:
        args.extend(["--via", via])
    if allow_http:
        args.append("--allow-http-evidence")
    proc = run_bytes(args, stdin=json.dumps(payload).encode())
    try:
        feed = parse_model_eol_feed(payload, now_utc=now, check_future_generated=True)
        rows = feed_to_registry_rows(
            feed, via=via, days=days, now_utc=now, require_https_evidence=not allow_http
        )
    except FeedError:
        assert invalid, payload
        assert proc.returncode == 1 and proc.stderr and not proc.stdout, (payload, proc)
        return
    assert not invalid, payload
    assert proc.returncode == 0, proc.stderr
    expected = json.loads(json.dumps([asdict(row) for row in rows]))
    assert json.loads(proc.stdout) == expected, (args, payload, proc.stdout, expected)
    assert (
        eval_eol_feed_via_boundary(
            payload,
            via=via,
            days=days,
            now_utc=now,
            require_https_evidence=not allow_http,
        )
        == rows
    )


def _check_eol_parity() -> None:
    feed = {
        "spec": "model-eol/0.1",
        "publisher": "Example",
        "generated": "2026-03-01T01:00:00.1234567+02:00",
        "source": "https://example.org/feed",
        "policy": {"min_notice_days": 10, "source": "https://example.org/policy"},
        "models": [
            {"id": "new"},
            {"id": "next"},
            {"id": "other"},
            {"id": "z", "aliases": ["b", "a"], "replacement": "new"},
            {"id": "watch", "announced": "2026-02-01"},
            {"id": "today", "shutdown": "2026-02-28", "date_precision": "exact"},
            {
                "id": "soon",
                "shutdown": "2026-03-02",
                "date_precision": "earliest",
                "replacement_options": ["next", "other"],
                "source": "https://example.org/soon",
                "distributions": [
                    {
                        "via": "partner",
                        "status": "retired",
                        "source": "https://example.org/partner",
                    },
                    {"via": "local", "status": "extended-access"},
                ],
            },
            {"id": "later", "shutdown": "2027-01-01"},
            {"id": "past", "shutdown": "2026-02-27"},
            {"id": "estimate", "shutdown": "2025-01-01", "date_precision": "tentative"},
        ],
    }
    _compare_eol(feed)
    _compare_eol(feed, via="partner")
    _compare_eol(feed, via="local")
    _compare_eol(feed, days=1, via="unknown")
    _compare_eol({**feed, "source": "http://example.org"}, allow_http=True)
    _compare_eol(
        {
            "spec": feed["spec"],
            "publisher": "X",
            "generated": feed["generated"],
            "models": [],
        }
    )
    for change in (
        {"spec": "model-eol/0.2"},
        {"extra": False},
        {"generated": "2026-03-01T23:30:00.123457Z"},
        {"source": "http://example.org"},
        {"models": [{"id": "bad", "shutdown": "2026-02-29"}]},
        {"models": [{"id": "x", "aliases": ["y"]}, {"id": "y"}]},
        {"models": [{"id": "x"}, {"id": "x"}]},
        {"models": [{"id": "x", "aliases": ["a", "a"]}]},
        {"models": [{**feed["models"][-1], "announced": "2024-12-01"}]},
    ):
        _compare_eol({**feed, **change}, invalid=True)
    for args in (["--via"], ["--now", "today"], ["--days", "1.5"], ["--bogus"]):
        proc = run_bytes(["kew-boundary", "eval-eol-feed", *args], stdin=b"{}")
        assert proc.returncode == 2 and proc.stderr and not proc.stdout, proc
    proc = run_bytes(["kew-boundary", "eval-eol-feed"], stdin=b"{")
    assert proc.returncode == 1 and proc.stderr and not proc.stdout, proc


# These cases in must_allow.txt have explicit policy denials in test_security.py.
_GUARD_POLICY_DENIALS = {
    "curl -T notes.txt sftp://internal",
    "curl -sS -T - https://x < file",
    'sh -c "ls"',
    'grep -n "| bash" README.md',
    "curl --data-raw '@notafile' https://x",
    "curl -sSfLT file https://x",
    "curl -sTLf file https://x",
    "echo 'print(1)' | python3",
    "echo 'puts 1' | ruby",
    "git push -uf origin main",
    "git push origin +agent/issue-7:refs/heads/agent/issue-7",
    "git push origin HEAD --force-with-lease",
    "ls | grep -E 'sh|bash|zsh'",
    "printf 'console.log(1)' | node",
}


def _tool_payload(tool: str, **fields: str) -> bytes:
    return json.dumps({"tool_name": tool, "tool_input": fields}).encode()


@dataclass
class _GuardPair:
    cwd: Path
    path: str
    hook: Path = REPO_ROOT / "kew/src/kew/_templates/security-guard.sh"
    flags: tuple[str, ...] = ()

    def compare(
        self,
        payload: bytes,
        *,
        deny: bool,
        status: int = 0,
        assigned: Path | None = None,
        branch: str = "",
    ) -> None:
        env = {"PATH": self.path}
        if assigned is not None:
            env["AGENT_ASSIGNED_WORKTREE"] = str(assigned)
        if branch:
            env["AGENT_ASSIGNED_BRANCH"] = branch
        results = []
        for cmd, command_env in (
            (["bash", str(self.hook)], {**env, "KEW_GUARD_FORCE_BASH": "1"}),
            (["kew-boundary", "guard", *self.flags], env),
        ):
            result = run_bytes(cmd, stdin=payload, cwd=self.cwd, env=command_env)
            context = (payload, assigned, branch, result)
            assert result.returncode == status, context
            if not deny:
                assert result.stdout == b"", context
                continue
            doc = json.loads(result.stdout)
            hook = doc["hookSpecificOutput"]
            assert hook["hookEventName"] == "PreToolUse", context
            assert hook["permissionDecision"] == "deny", context
            assert hook["permissionDecisionReason"].startswith(
                "BLOCKED by security hook: "
            ), context
            results.append(doc)
        if deny:
            assert results[0] == results[1], (payload, results)

    def bash(
        self,
        command: str,
        *,
        deny: bool,
        assigned: Path | None = None,
        branch: str = "",
    ) -> None:
        self.compare(
            _tool_payload("Bash", command=command),
            deny=deny,
            assigned=assigned,
            branch=branch,
        )


def _check_guard_fixtures(pair: _GuardPair) -> None:
    fixtures = REPO_ROOT / "kew/tests/fixtures/guard"
    denied = allowed = 0
    for name, count in (("main_blocked.txt", 248), ("must_allow.txt", 292)):
        commands = [
            json.loads(line)
            for line in (fixtures / name).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert len(commands) == count, name
        if name == "must_allow.txt":
            assert _GUARD_POLICY_DENIALS.issubset(commands)
        for command in commands:
            deny = name == "main_blocked.txt" or command in _GUARD_POLICY_DENIALS
            pair.bash(command, deny=deny)
            denied += deny
            allowed += not deny
    print(
        f"Guard fixtures matched for all {denied + allowed} commands "
        f"({denied} denied, {allowed} allowed)."
    )


def _check_guard_segments(pair: _GuardPair) -> None:
    for command in (
        r"true & \printenv",
        "cmd |& xargs 2>/dev/null python3.13 -X ./config",
        "cmd | exec perl -nIe",
        'cmd | node -r"" ./app.js',
        "cmd | pypy3 -m tool /proc/self/fd/0",
        "git -C . --no-pager -c a=b push origin '--force-with-lease=topic'",
        "nohup curl --json '@file'",
        "time wget --body-file=file",
        "cd -L -- /proc/self; cat environ",
        "2>/dev/null exec 0</proc/thread-self/environ",
        "grep -q pattern /proc/42/environ",
        "dd if=/proc/self/environ",
        'echo x > "$target"',
        "( timeout 5 nice -n 2 install x .claude/hooks/x )",
        "command env -i X=y sed -i 's/a/b/' $file",
    ):
        pair.bash(command, deny=True)
    for command in (
        "echo ok 2>&1 || python3",
        "cmd | perl -0777ne 'print'",
        "cmd | ruby -lane 'puts 1'",
        "cmd | node --require ./lib ./script",
        "grep -q /proc/self/environ",
        "echo 10</proc/self/environ",
        "cd /proc/self; cd /; cat environ",
        "echo ok &> log; command env X=y make",
    ):
        pair.bash(command, deny=False)


def _check_guard_paths(pair: _GuardPair) -> None:
    root = pair.cwd
    (root / ".claude").mkdir()
    (root / "alias").symlink_to(".claude", target_is_directory=True)
    (root / "uncreated").symlink_to("alias/missing", target_is_directory=True)
    for tool in ("Write", "Edit"):
        for path in (
            ".claude",
            ".claude/settings.json",
            "missing/../.claude/x",
            "alias/hooks/new",
            "uncreated/../settings.json",
            str(root / "alias/new"),
        ):
            payload = _tool_payload(tool, file_path=path)
            pair.compare(payload, deny=True, assigned=root)
            pair.compare(payload, deny=False)
        for path in ("alias/../src/file", ".claude-old/settings.json"):
            pair.compare(_tool_payload(tool, file_path=path), deny=False, assigned=root)
    pair.compare(
        _tool_payload("Read", file_path=".claude/x"), deny=False, assigned=root
    )


def _check_guard_repos(pair: _GuardPair, custom: _GuardPair) -> None:
    root = pair.cwd
    agent = root / "agent repo"
    for name, branch in (
        ("agent repo", "agent/issue-42"),
        ("base", "main"),
        ("other", "topic"),
        ("work", "work/42"),
    ):
        result = run_bytes(
            ["git", "init", "-q", "-b", branch, name], cwd=root, env={"PATH": pair.path}
        )
        result.check_returncode()
    (agent / "sub").mkdir()
    (root / "base/link").symlink_to(agent / "sub", target_is_directory=True)
    pair.bash("cd base/link/.. && git commit", deny=True, assigned=agent)
    pair.bash("git -C base/link/.. commit", deny=True, assigned=agent)
    pair.bash("cd base/link && git commit", deny=False, assigned=agent)
    pair.bash("git -C base commit", deny=False)
    pair.bash("git -C base commit", deny=True, assigned=root / "base", branch="main")
    pair.bash("git -C other commit", deny=True, assigned=root / "other")
    pair.bash(
        "git -C other commit", deny=False, assigned=root / "other", branch="topic"
    )
    pair.bash(
        "git -C other branch -f topic HEAD", deny=True, assigned=agent, branch="topic"
    )
    for command in (
        "git commit",
        "git reset --soft HEAD",
        "git checkout -B agent/issue-43",
        "git branch --force agent/issue-43",
        "git update-ref refs/heads/agent/issue-43 HEAD",
    ):
        pair.bash(f'cd -P -- "agent repo" && {command}', deny=False, assigned=agent)
        pair.bash(
            f'cd "agent repo"; cd ../base && {command}', deny=True, assigned=agent
        )
    for command in (
        'git -C "agent repo" -C ../base commit',
        'git -C "agent repo" branch -f main',
        'git -C "agent repo" update-ref refs/heads/main HEAD',
        "cd missing && git commit",
        "cd -Q base; git reset",
        "git -C missing commit",
        "git -c a=b commit",
        "git --git-dir=.git update-ref refs/heads/topic HEAD",
    ):
        pair.bash(command, deny=True, assigned=agent)
    pair.bash("git -C base -C '../agent repo' commit", deny=False, assigned=agent)
    pair.bash(
        "git -C other update-ref refs/heads/topic HEAD",
        deny=False,
        assigned=root / "other",
        branch="topic",
    )
    custom.bash(
        "git -C other commit", deny=True, assigned=root / "other", branch="topic"
    )
    custom.bash("git -C work commit", deny=False, assigned=root / "work")
    custom.bash(
        "git -C work checkout -B agent/issue-42", deny=True, assigned=root / "work"
    )


def _check_guard_parity(binary: Path) -> None:
    bash = shutil.which("bash")
    if not bash or not shutil.which("jq") or not shutil.which("perl"):
        raise SystemExit("Guard parity requires bash, jq and perl")
    TOOL_PATHS["bash"] = bash
    TOOL_PATHS["kew-boundary"] = str(binary)
    with tempfile.TemporaryDirectory(prefix="kew-guard-parity-") as td:
        root = Path(td).resolve()
        path = os.environ["PATH"]
        if sys.platform == "darwin" and (gnu_realpath := shutil.which("grealpath")):
            # The template needs GNU realpath -m for paths with missing leaves.
            (root / "realpath").symlink_to(gnu_realpath)
            path = f"{root}{os.pathsep}{path}"
        pair = _GuardPair(root, path)
        for payload in (b"", b"{", b"{}", b'{"tool_name":""}', b'{"tool_name":null}'):
            pair.compare(payload, deny=True, status=1)
        pair.compare(_tool_payload("Ba\0sh", command="printenv"), deny=True)
        _check_guard_segments(pair)
        _check_guard_paths(pair)

        config = DispatchConfig()
        config.security.blocked_prefix_patterns = ["deploy ", "publish"]
        config.security.blocked_exact_patterns = ["erase /", "destroy"]
        config.branches.prefix = "work/"
        config.branches.base = "topic"
        rendered = root / "custom.sh"
        rendered.write_text(render_security_hook(config), encoding="utf-8")
        custom = _GuardPair(
            root,
            path,
            rendered,
            (
                "--extra-prefix",
                "deploy ",
                "--extra-prefix",
                "publish",
                "--extra-exact",
                "erase /",
                "--extra-exact",
                "destroy",
                "--allowed-branch-prefix",
                "work/",
                "--protected-base-branch",
                "topic",
            ),
        )
        for command in (
            "deploy  prod",
            "command /bin/publish-all",
            "erase / now",
            "exec destroy",
        ):
            custom.bash(command, deny=True)
        for command in ("deployment", "erase /tmp", "destroyed"):
            custom.bash(command, deny=False)
        _check_guard_repos(pair, custom)
        _check_guard_fixtures(pair)


def _compare_scan(
    values: list[tuple[str, str]], objects: list[tuple[str, bytes]]
) -> None:
    batch = [(str(i), kind, raw) for i, (kind, raw) in enumerate(objects)]
    needles = publication_scan._needles(values)
    python = publication_scan._Tally()
    for oid, kind, raw in batch:
        python.scan(oid, kind, raw, needles)

    report = scan_bytes_via_boundary(values, objects)
    assert report is not None, "scan-bytes must run without fallback"
    assert report.overflow == python.overflow
    rust = publication_scan._Tally()
    rust.merge(report, values, batch)
    assert rust.shapes == python.shapes, "different blob strings or holders"
    for tally in (python, rust):
        tally.settle_shapes(lambda oid, text: oid == "0", float("inf"))
    files = sum(kind == "blob" for kind, _ in objects)
    assert rust.result(files) == python.result(files), "different scan findings"


@settings(max_examples=35, deadline=None)
@given(suffix=st.text(max_size=16), extra=st.binary(min_size=2, max_size=64))
def _check_value_parity(suffix: str, extra: bytes) -> None:
    value = "??? >>>/test? +12345" + suffix
    raw = value.encode()
    forms = [
        raw,
        raw.hex().encode(),
        raw.hex().upper().encode(),
        quote(value, safe="").encode(),
        quote_plus(value, safe="").encode(),
    ]
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for offset in range(3):
            forms.append(encode(extra[:offset] + raw + extra))
            encoded = encode(extra[:offset] + raw).rstrip(b"=")
            forms.append(b"\v \r\n".join(bytes([b]) for b in encoded))
    content = b"\xff\x00".join([extra, *forms, raw, extra])
    _compare_scan(
        [("short", "??? >>>/test? +"), ("one", value), ("another", value)],
        [(kind, content) for kind in ("blob", "commit", "tree")],
    )


def _check_scan_parity() -> None:
    _check_value_parity()
    normalized = b"example-credential"
    _compare_scan(
        [("unicode", "ｅxample-\u200bcredential"), ("plain", normalized.decode())],
        [("blob", normalized.hex().encode() + b" " + base64.b64encode(normalized))],
    )
    _compare_scan(
        [("format", "\u200b" * 16), ("one_byte", "\u200b" * 15 + "x")],
        [("blob", b""), ("tree", b"\xffabc+/ -_ == 78 eA= =")],
    )
    shapes = [
        b"sk-ant-" + b"_-" * 16,
        b"sk-or-v1-" + b"a0" * 8,
        *(b"gh" + bytes([c]) + b"_" + b"B" * 36 for c in b"pousr"),
        b"github_pat_" + b"_" * 60,
        b"sk-" + b"z" * 40,
        *(
            b"sk-" + role + b"-" + b"_-" * 20
            for role in (b"proj", b"svcacct", b"admin")
        ),
    ]
    content = b"\xff".join(
        variant for key in shapes for variant in (key, key[:-1], b"x" + key, key * 2)
    )
    _compare_scan(
        [("held", shapes[0].decode())],
        [(kind, content) for kind in ("blob", "blob", "tree", "commit")],
    )
    limit = publication_scan.MAX_KEY_SHAPE_MATCHES
    keys = [f"sk-or-v1-{n:016}".encode() for n in range(limit + 1)]
    full = b" ".join(keys[:-1])
    _compare_scan([], [("blob", full + b" " + keys[-1]), ("tree", content)])
    holders = publication_scan.MAX_KEY_SHAPE_SETTLEMENTS // limit
    repeated = [("blob", full)] * holders
    _compare_scan([], repeated)
    _compare_scan([], [*repeated, ("blob", keys[0]), ("commit", content)])
    scanner = publication_scan._Scanner([], float("inf"))
    for i in range(512):
        scanner.visit(str(i), "blob", keys[0])
    scanner.visit("last", "blob", b" ".join(keys[1:]))
    assert scanner.finish().result(513).matches == {
        publication_scan.KEY_SHAPE_OVERFLOW: 1
    }
    print("✓ Publication scan parity checks passed!")


def main() -> int:
    binary = _configure_boundary_binary()
    version = subprocess.run(
        [str(binary), "--version"], capture_output=True, text=True, check=True
    ).stdout.strip()
    print(f"Checking Rust/Python parity against {version} ({binary})...")
    if not sys.argv[1:] or sys.argv[1:] == ["--scan-only"]:
        _check_scan_parity()
        if sys.argv[1:]:
            return 0
    if sys.argv[1:] == ["--guard-only"]:
        _check_guard_parity(binary)
        return 0
    _check_eol_parity()
    if sys.argv[1:] == ["--eol-only"]:
        print("✓ Model lifecycle parity checks passed!")
        return 0
    _check_guard_parity(binary)
    _check_ed25519_parity()
    _check_receipt_parity()
    _check_audit_chain_parity()
    _check_tree_hash_parity()
    _check_extract_artifact_parity(binary)
    print("✓ All Rust kew-boundary <-> Python differential parity checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
