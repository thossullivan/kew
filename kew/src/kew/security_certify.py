"""Out-of-band host PR security certifier for ``verify.security_gate``.

Fetches an open same-repository PR head into an isolated bare repository, runs
``boundary-check run`` against a throwaway detached checkout with publication
credentials stripped, verifies the emitted receipt offline against the trusted
local ``kew.toml`` policy, constructs a single-file receipt commit strictly in
the bare repository, revokes any standing CI approval label, pushes with a
compare-and-swap lease, and attests the certified head when kew owns runs on
the branch.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from kew import work_dirs
from kew.config import DispatchConfig, SecurityGateConfig, project_root
from kew.dispatch_core import revoke_ci_approval
from kew.publication import (
    PublicationError,
    publication_subprocess_env,
    sanitize_publication_error,
)
from kew.publication_attest import (
    HeadAttestationRefused,
    _branch_has_runs,
    _branch_item_the_lookup_reads,
    _owner_beside_its_prs,
    attest_published_head,
)
from kew.publication_canonical import (
    PublicationHeld,
    publication_remote,
    remote_branch_sha,
)
from kew.publication_credentials import publication_output_guard
from kew.publication_repository import _read_env, publication_write_env
from kew.publication_scan import OutputScanTarget
from kew.security_gate import (
    MAX_RECEIPT_BYTES,
    SecurityGateVerdict,
    SecurityReceipt,
    compute_git_tree_sha256,
    evaluate_security_gate_bytes,
    parse_security_receipt,
)
from kew.subprocess_utils import (
    TOOL_PATHS,
    run,
    run_bytes,
    strip_publication_credentials,
)
from kew.worktree import (
    checkout_object_env,
    operator_commit_parents,
)

if TYPE_CHECKING:
    from kew.run_store import RunStore

DEFAULT_SIGNING_KEY_ENV = "BOUNDARY_CHECK_SIGNING_KEY_HEX"

_OID_RE = re.compile(r"^[0-9a-f]{40}$")
_TARGET_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROTECTED_BRANCHES = frozenset({"main", "master"})
_UNSAFE_GIT_MODES = frozenset({"120000", "160000"})
_REGULAR_BLOB_MODES = frozenset({"100644", "100755"})
_EXTRA_STRIPPED_ENVS = frozenset({"GIT_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"})
_SAFE_CHECKOUT_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "protocol.allow=never",
)


class SecurityCertificationRefused(RuntimeError):
    """Raised whenever any certification precondition or invariant fails."""


@dataclass(frozen=True)
class PullRequestTarget:
    """Validated metadata for the pull request being certified."""

    pr_number: int
    state: str
    head_ref_name: str
    head_ref_oid: str
    base_ref_name: str
    is_cross_repository: bool
    author_login: str


@dataclass(frozen=True)
class SecurityCertificationResult:
    """Structured outcome of a successful PR security certification."""

    pr_number: int
    repo: str
    branch: str
    previous_head_sha: str
    certified_head_sha: str
    receipt_path: str
    evaluated_tree_sha256: str
    target: str
    attested_producer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a JSON-compatible dictionary."""
        return {
            "pr_number": self.pr_number,
            "repo": self.repo,
            "branch": self.branch,
            "previous_head_sha": self.previous_head_sha,
            "certified_head_sha": self.certified_head_sha,
            "receipt_path": self.receipt_path,
            "evaluated_tree_sha256": self.evaluated_tree_sha256,
            "target": self.target,
            "attested_producer": self.attested_producer,
        }


def _normalize_receipt_path(raw: str) -> str:
    cleaned = raw.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned:
        raise SecurityCertificationRefused(
            f"invalid [verify.security_gate] receipt_path {raw!r}"
        )
    parts = cleaned.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise SecurityCertificationRefused(
            f"unsafe [verify.security_gate] receipt_path {raw!r}"
        )
    return "/".join(parts)


def _require_security_config(config: DispatchConfig) -> tuple[SecurityGateConfig, str]:
    security_cfg = config.verify.security_gate
    if security_cfg is None:
        raise SecurityCertificationRefused(
            "[verify.security_gate] is not configured in the local kew.toml"
        )
    if not (security_cfg.expected_target_repo or "").strip():
        raise SecurityCertificationRefused(
            "[verify.security_gate] must set expected_target_repo"
        )
    if not security_cfg.verifying_keys:
        raise SecurityCertificationRefused(
            "[verify.security_gate] must configure verifying_keys"
        )
    return security_cfg, _normalize_receipt_path(security_cfg.receipt_path)


def _validate_target_name(target: str) -> str:
    cleaned = target.strip()
    if not cleaned or cleaned in (".", "..") or _TARGET_RE.fullmatch(cleaned) is None:
        raise SecurityCertificationRefused(f"invalid --target name {target!r}")
    return cleaned


def _require_signing_key(env_name: str) -> tuple[str, str]:
    cleaned = env_name.strip()
    if _ENV_NAME_RE.fullmatch(cleaned) is None:
        raise SecurityCertificationRefused(
            f"invalid --signing-key-env variable name {env_name!r}"
        )
    value = os.environ.get(cleaned, "").strip()
    if not value:
        raise SecurityCertificationRefused(
            f"signing key environment variable {cleaned} is unset or empty"
        )
    return cleaned, value


def _https_remote_host(remote: str) -> str | None:
    parsed = urlsplit(remote)
    if parsed.scheme.lower() == "https" and parsed.hostname:
        return parsed.hostname
    return None


def _remote_write_env(remote: str) -> dict[str, str]:
    host = _https_remote_host(remote)
    return publication_write_env() if host is None else publication_write_env(host=host)


def _scrub_secret(detail: str, secret: str) -> str:
    cleaned = detail.replace(secret, "<redacted>") if secret else detail
    return sanitize_publication_error(cleaned)


def _fetch_pr_metadata(repo: str, pr_number: int) -> PullRequestTarget:
    result = run(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,author",
        ],
        check=False,
        env=publication_subprocess_env(),
    )
    if result.returncode != 0:
        detail = sanitize_publication_error(result.stderr or result.stdout)
        raise SecurityCertificationRefused(
            f"could not inspect pull request {pr_number} in {repo}: {detail}"
        )
    try:
        payload = json.loads(result.stdout or "")
    except ValueError as exc:
        raise SecurityCertificationRefused(
            f"pull request {pr_number} metadata was malformed JSON: {exc}"
        ) from None
    if not isinstance(payload, dict):
        raise SecurityCertificationRefused(
            f"pull request {pr_number} metadata must be a JSON object"
        )
    return _parse_pr_payload(pr_number, payload)


def _require_pr_text(payload: dict[str, Any], key: str, pr_number: int) -> str:
    value = str(payload.get(key) or "").strip()
    if not value:
        raise SecurityCertificationRefused(
            f"pull request {pr_number} metadata missing {key}"
        )
    return value


def _parse_pr_payload(pr_number: int, payload: dict[str, Any]) -> PullRequestTarget:
    cross_repo = payload.get("isCrossRepository")
    if not isinstance(cross_repo, bool):
        raise SecurityCertificationRefused(
            f"pull request {pr_number} metadata missing boolean isCrossRepository"
        )
    head_ref_oid = _require_pr_text(payload, "headRefOid", pr_number).lower()
    if _OID_RE.fullmatch(head_ref_oid) is None:
        raise SecurityCertificationRefused(
            f"pull request {pr_number} headRefOid is not a 40-hex commit sha"
        )
    author = payload.get("author")
    login = str(author.get("login") or "") if isinstance(author, dict) else ""
    return PullRequestTarget(
        pr_number=pr_number,
        state=str(payload.get("state") or "").strip().upper(),
        head_ref_name=_require_pr_text(payload, "headRefName", pr_number),
        head_ref_oid=head_ref_oid,
        base_ref_name=_require_pr_text(payload, "baseRefName", pr_number),
        is_cross_repository=cross_repo,
        author_login=login,
    )


def _authorize_pr_target(
    pr: PullRequestTarget,
    config: DispatchConfig,
    *,
    head_sha: str | None,
    yes: bool,
) -> None:
    if pr.state != "OPEN":
        raise SecurityCertificationRefused(
            f"refusing pull request {pr.pr_number}: state is {pr.state!r}, not 'OPEN'"
        )
    if pr.is_cross_repository:
        raise SecurityCertificationRefused(
            f"refusing pull request {pr.pr_number}: cross-repository fork PRs "
            "are not permitted for host certification"
        )
    protected = set(_PROTECTED_BRANCHES) | {pr.base_ref_name}
    if config.branches.base.strip():
        protected.add(config.branches.base.strip())
    if pr.head_ref_name in protected:
        raise SecurityCertificationRefused(
            f"refusing pull request {pr.pr_number}: head branch "
            f"{pr.head_ref_name!r} is protected"
        )
    if head_sha is not None:
        expected = head_sha.strip().lower()
        if _OID_RE.fullmatch(expected) is None:
            raise SecurityCertificationRefused(
                "--head-sha must be a full 40-character lowercase hex commit sha"
            )
        if expected != pr.head_ref_oid:
            raise SecurityCertificationRefused(
                f"pull request {pr.pr_number} head is {pr.head_ref_oid}, "
                f"not requested --head-sha {expected}"
            )
        return
    if not yes:
        raise SecurityCertificationRefused(
            f"refusing to execute candidate code for pull request {pr.pr_number} "
            f"(branch {pr.head_ref_name!r}, head {pr.head_ref_oid[:12]}, "
            f"author {pr.author_login or 'unknown'}) on this host without "
            f"--head-sha {pr.head_ref_oid} or --yes"
        )


def _is_inside_any(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _validate_boundary_check_bin(
    candidate: Path | None,
    *,
    forbidden_roots: Sequence[Path],
) -> Path:
    if candidate is None:
        found = shutil.which("boundary-check")
        if found is None:
            raise SecurityCertificationRefused(
                "boundary-check executable not found on PATH; pass --boundary-check-bin"
            )
        raw_path = Path(found)
    else:
        raw_path = candidate.expanduser()
    abs_raw = Path(os.path.abspath(raw_path))
    resolved = raw_path.resolve()
    normalized_roots = tuple(root.resolve() for root in forbidden_roots)
    if _is_inside_any(abs_raw, normalized_roots) or _is_inside_any(
        resolved, normalized_roots
    ):
        raise SecurityCertificationRefused(
            "refusing --boundary-check-bin inside the project worktree or PR checkout"
        )
    try:
        info = os.stat(resolved)
    except OSError as exc:
        raise SecurityCertificationRefused(
            f"boundary-check executable {resolved} is unreadable: {exc}"
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise SecurityCertificationRefused(
            f"boundary-check executable {resolved} must be a regular file"
        )
    if info.st_mode & 0o111 == 0:
        raise SecurityCertificationRefused(
            f"boundary-check executable {resolved} is not executable"
        )
    if info.st_mode & stat.S_IWOTH:
        raise SecurityCertificationRefused(
            f"boundary-check executable {resolved} must not be world-writable"
        )
    return resolved


def _validate_manifest(manifest: Path, *, forbidden_roots: Sequence[Path]) -> Path:
    resolved = manifest.expanduser().resolve()
    normalized_roots = tuple(root.resolve() for root in forbidden_roots)
    if _is_inside_any(resolved, normalized_roots):
        raise SecurityCertificationRefused(
            "refusing --manifest inside the PR checkout or scratch directory"
        )
    if not resolved.is_file():
        raise SecurityCertificationRefused(
            f"manifest file {resolved} does not exist or is not a regular file"
        )
    return resolved


def build_boundary_check_env(
    signing_key_env: str,
    signing_key_value: str,
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Strip publication and kew credentials, passing only the requested signing key."""
    cleaned = strip_publication_credentials(base_env)
    filtered = {
        key: value
        for key, value in cleaned.items()
        if not key.startswith("KEW_")
        and not key.startswith("GIT_CONFIG_")
        and "SIGNING_KEY" not in key.upper()
        and key not in _EXTRA_STRIPPED_ENVS
    }
    filtered[signing_key_env] = signing_key_value
    return filtered


def _run_git_checked(args: list[str], *, env: dict[str, str], context: str) -> str:
    result = run(["git", *args], check=False, env=env)
    if result.returncode != 0:
        detail = sanitize_publication_error(result.stderr or result.stdout)
        raise SecurityCertificationRefused(f"{context}: {detail}")
    return (result.stdout or "").strip()


def _fetch_bare_and_checkout(
    *,
    bare_dir: Path,
    checkout_dir: Path,
    remote: str,
    branch: str,
    expected_oid: str,
) -> None:
    obj_env = checkout_object_env()
    _run_git_checked(
        ["init", "--bare", "-q", str(bare_dir)],
        env=obj_env,
        context="failed to initialize isolated bare repository",
    )
    _run_git_checked(
        [
            "-C",
            str(bare_dir),
            "fetch",
            "--no-tags",
            "--",
            remote,
            f"refs/heads/{branch}:refs/heads/{branch}",
        ],
        env=_remote_write_env(remote),
        context=f"failed to fetch branch {branch!r} from remote",
    )
    fetched = _run_git_checked(
        [
            "--no-replace-objects",
            "-C",
            str(bare_dir),
            "rev-parse",
            f"refs/heads/{branch}",
        ],
        env=obj_env,
        context=f"failed to resolve fetched head of {branch!r}",
    )
    if fetched != expected_oid:
        raise SecurityCertificationRefused(
            f"remote branch {branch!r} moved to {fetched} (expected {expected_oid})"
        )
    _run_git_checked(
        [
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "init",
            "-q",
            str(checkout_dir),
        ],
        env=obj_env,
        context="failed to initialize throwaway checkout",
    )
    _run_git_checked(
        [
            "-C",
            str(checkout_dir),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--no-tags",
            "--",
            str(bare_dir),
            expected_oid,
        ],
        env=_read_env(),
        context="failed to populate throwaway checkout from bare repository",
    )
    _run_git_checked(
        [
            "-C",
            str(checkout_dir),
            *_SAFE_CHECKOUT_CONFIG,
            "checkout",
            "--detach",
            "--force",
            "FETCH_HEAD",
        ],
        env=obj_env,
        context="failed to check out candidate commit into throwaway tree",
    )
    checked_out = _run_git_checked(
        [
            "--no-replace-objects",
            "-C",
            str(checkout_dir),
            *_SAFE_CHECKOUT_CONFIG,
            "rev-parse",
            "HEAD",
        ],
        env=obj_env,
        context="failed to verify throwaway checkout HEAD",
    )
    if checked_out != expected_oid:
        raise SecurityCertificationRefused(
            f"throwaway checkout HEAD is {checked_out}, expected {expected_oid}"
        )


def _run_boundary_check(
    *,
    binary: Path,
    manifest: Path,
    target: str,
    checkout_dir: Path,
    out_dir: Path,
    signing_key_env: str,
    signing_key_value: str,
) -> None:
    out_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    child_env = build_boundary_check_env(signing_key_env, signing_key_value)
    previous = TOOL_PATHS.get("boundary-check")
    TOOL_PATHS["boundary-check"] = str(binary)
    try:
        result = run(
            [
                "boundary-check",
                "run",
                "--manifest",
                str(manifest),
                "--target",
                target,
                "--target-repo-path",
                f"{target}={checkout_dir}",
                "-o",
                str(out_dir),
                "--json",
            ],
            check=False,
            env=child_env,
        )
    finally:
        if previous is None:
            TOOL_PATHS.pop("boundary-check", None)
        else:
            TOOL_PATHS["boundary-check"] = previous
    if result.returncode != 0:
        detail = _scrub_secret(
            result.stderr or result.stdout or f"exit {result.returncode}",
            signing_key_value,
        )
        raise SecurityCertificationRefused(f"boundary-check run failed: {detail}")


def _read_and_verify_receipt(
    *,
    out_dir: Path,
    target: str,
    bare_dir: Path,
    expected_oid: str,
    receipt_rel_path: str,
    security_cfg: SecurityGateConfig,
) -> tuple[bytes, SecurityReceipt, SecurityGateVerdict, str]:
    receipt_file = out_dir / "receipts" / f"{target}.security-receipt.json"
    if receipt_file.is_symlink() or not receipt_file.is_file():
        raise SecurityCertificationRefused(
            f"expected security receipt at {receipt_file} is not a regular file"
        )
    size = receipt_file.stat().st_size
    if size > MAX_RECEIPT_BYTES:
        raise SecurityCertificationRefused(
            f"emitted security receipt size {size} exceeds MAX_RECEIPT_BYTES"
        )
    raw_bytes = receipt_file.read_bytes()
    try:
        receipt = parse_security_receipt(raw_bytes)
    except Exception as exc:
        raise SecurityCertificationRefused(
            f"emitted security receipt failed schema validation: {exc}"
        ) from None
    if receipt.target_commit_sha != expected_oid:
        raise SecurityCertificationRefused(
            f"emitted receipt target_commit_sha {receipt.target_commit_sha!r} "
            f"does not match PR head {expected_oid}"
        )
    expected_tree = compute_git_tree_sha256(
        bare_dir,
        expected_oid,
        exclude_paths=(receipt_rel_path,),
        env=checkout_object_env(),
    )
    verdict = evaluate_security_gate_bytes(
        raw_bytes,
        security_cfg,
        expected_tree_sha256=expected_tree,
    )
    if not verdict.passed:
        reasons = ", ".join(verdict.reasons) or "unknown"
        detail = f" ({verdict.detail})" if verdict.detail else ""
        raise SecurityCertificationRefused(
            f"emitted security receipt failed local verify.security_gate: "
            f"{reasons}{detail}"
        )
    return raw_bytes, receipt, verdict, expected_tree


def _check_receipt_tree_safety(
    bare_dir: Path, head_oid: str, receipt_rel_path: str
) -> None:
    obj_env = checkout_object_env()
    parts = receipt_rel_path.split("/")
    for depth in range(1, len(parts) + 1):
        prefix = "/".join(parts[:depth])
        proc = run_bytes(
            [
                "git",
                "--no-replace-objects",
                "-C",
                str(bare_dir),
                "ls-tree",
                "-z",
                head_oid,
                "--",
                prefix,
            ],
            env=obj_env,
        )
        if proc.returncode != 0:
            detail = sanitize_publication_error(
                proc.stderr.decode("utf-8", errors="replace")
            )
            raise SecurityCertificationRefused(
                f"could not inspect {prefix!r} on {head_oid[:12]}: {detail}"
            )
        is_leaf = depth == len(parts)
        _validate_ls_tree_entries(proc.stdout, prefix=prefix, is_leaf=is_leaf)


def _validate_ls_tree_record(record: bytes, *, prefix: str, is_leaf: bool) -> None:
    meta_bytes, sep, _ = record.partition(b"\t")
    fields = meta_bytes.decode("ascii", errors="replace").split() if sep else []
    if len(fields) != 3:
        raise SecurityCertificationRefused(
            f"malformed git ls-tree metadata for {prefix!r}"
        )
    mode, kind, _ = fields
    if mode in _UNSAFE_GIT_MODES:
        raise SecurityCertificationRefused(
            f"refusing receipt commit: {prefix!r} has mode {mode} (symlink or gitlink)"
        )
    if not is_leaf and kind != "tree":
        raise SecurityCertificationRefused(
            f"refusing receipt commit: parent {prefix!r} is {kind!r}, "
            "not a directory tree"
        )
    if is_leaf and (kind != "blob" or mode not in _REGULAR_BLOB_MODES):
        raise SecurityCertificationRefused(
            f"refusing receipt commit: {prefix!r} is {mode} {kind!r}, "
            "not a regular file blob"
        )


def _validate_ls_tree_entries(raw: bytes, *, prefix: str, is_leaf: bool) -> None:
    for record in raw.split(b"\x00"):
        if record:
            _validate_ls_tree_record(record, prefix=prefix, is_leaf=is_leaf)


def _git_identity_value(key: str, default: str) -> str:
    result = run(["git", "config", key], check=False)
    value = (result.stdout or "").strip() if result.returncode == 0 else ""
    return value or default


def _commit_receipt_in_bare_repo(
    *,
    bare_dir: Path,
    work_dir: Path,
    head_oid: str,
    receipt_rel_path: str,
    receipt_bytes: bytes,
    target: str,
) -> str:
    index_file = work_dir / "certify.index"
    author_name = _git_identity_value("user.name", "kew-certifier")
    author_email = _git_identity_value("user.email", "kew-certifier@local")
    bare_env = {
        **checkout_object_env(),
        "GIT_INDEX_FILE": str(index_file),
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    blob_proc = run_bytes(
        ["git", "-C", str(bare_dir), "hash-object", "-w", "--stdin"],
        stdin=receipt_bytes,
        env=bare_env,
    )
    if blob_proc.returncode != 0:
        detail = sanitize_publication_error(
            blob_proc.stderr.decode("utf-8", errors="replace")
        )
        raise SecurityCertificationRefused(f"git hash-object failed: {detail}")
    blob_sha = blob_proc.stdout.decode("ascii", errors="replace").strip()
    if _OID_RE.fullmatch(blob_sha) is None:
        raise SecurityCertificationRefused(
            f"git hash-object returned unexpected oid {blob_sha!r}"
        )
    _run_git_checked(
        ["-C", str(bare_dir), "read-tree", head_oid],
        env=bare_env,
        context="git read-tree failed in bare repository",
    )
    _run_git_checked(
        [
            "-C",
            str(bare_dir),
            "update-index",
            "--add",
            "--cacheinfo",
            f"100644,{blob_sha},{receipt_rel_path}",
        ],
        env=bare_env,
        context="git update-index failed in bare repository",
    )
    tree_sha = _run_git_checked(
        ["-C", str(bare_dir), "write-tree"],
        env=bare_env,
        context="git write-tree failed in bare repository",
    )
    message = (
        f"Commit signed security receipt for {target}\n\nCertified head: {head_oid}\n"
    )
    commit_proc = run_bytes(
        [
            "git",
            "-C",
            str(bare_dir),
            "commit-tree",
            tree_sha,
            "-p",
            head_oid,
            "-F",
            "-",
        ],
        stdin=message.encode("utf-8"),
        env=bare_env,
    )
    if commit_proc.returncode != 0:
        detail = sanitize_publication_error(
            commit_proc.stderr.decode("utf-8", errors="replace")
        )
        raise SecurityCertificationRefused(f"git commit-tree failed: {detail}")
    new_sha = commit_proc.stdout.decode("ascii", errors="replace").strip()
    if _OID_RE.fullmatch(new_sha) is None:
        raise SecurityCertificationRefused(
            f"git commit-tree returned unexpected oid {new_sha!r}"
        )
    _assert_receipt_only_diff(bare_dir, head_oid, new_sha, receipt_rel_path)
    return new_sha


def _assert_receipt_only_diff(
    bare_dir: Path, parent_sha: str, new_sha: str, receipt_rel_path: str
) -> None:
    proc = run_bytes(
        [
            "git",
            "--no-replace-objects",
            "-C",
            str(bare_dir),
            "diff-tree",
            "--no-commit-id",
            "-r",
            "--name-only",
            "-z",
            parent_sha,
            new_sha,
        ],
        env=checkout_object_env(),
    )
    if proc.returncode != 0:
        detail = sanitize_publication_error(
            proc.stderr.decode("utf-8", errors="replace")
        )
        raise SecurityCertificationRefused(f"git diff-tree check failed: {detail}")
    changed = [
        entry.decode("utf-8", errors="surrogateescape")
        for entry in proc.stdout.split(b"\x00")
        if entry
    ]
    if changed != [receipt_rel_path]:
        raise SecurityCertificationRefused(
            f"receipt commit diff must touch only {receipt_rel_path!r}, got {changed!r}"
        )


def _push_certified_head(
    *,
    bare_dir: Path,
    remote: str,
    branch: str,
    expected_oid: str,
    new_sha: str,
) -> None:
    result = run(
        [
            "git",
            "-C",
            str(bare_dir),
            "push",
            f"--force-with-lease=refs/heads/{branch}:{expected_oid}",
            "--",
            remote,
            f"{new_sha}:refs/heads/{branch}",
        ],
        check=False,
        env=_remote_write_env(remote),
    )
    if result.returncode != 0:
        detail = sanitize_publication_error(result.stderr or result.stdout)
        raise SecurityCertificationRefused(
            f"pushing certified receipt commit to {branch!r} failed: {detail}"
        )


def _resolve_attestation_base(
    config: DispatchConfig,
    pr_base_ref_name: str,
    branch: str,
    new_sha: str,
    base_branch_fn: Callable[[str], str] | None,
) -> str:
    if base_branch_fn is None:
        return config.branches.base.strip() or pr_base_ref_name
    try:
        return base_branch_fn(config.branches.base)
    except RuntimeError as exc:
        raise SecurityCertificationRefused(
            f"certified head {new_sha[:12]} was pushed to {branch!r}, but the "
            f"base branch could not be read for attestation: {exc}"
        ) from None


def _fetch_bare_base_ref(bare_dir: Path, remote: str, base_branch: str) -> str:
    base_ref = "refs/kew/base"
    _run_git_checked(
        [
            "-C",
            str(bare_dir),
            "fetch",
            "--no-tags",
            "--",
            remote,
            f"+refs/heads/{base_branch}:{base_ref}",
        ],
        env=_remote_write_env(remote),
        context=f"failed to fetch base branch {base_branch!r} for attestation",
    )
    base_tip = _run_git_checked(
        ["--no-replace-objects", "-C", str(bare_dir), "rev-parse", base_ref],
        env=checkout_object_env(),
        context=f"failed to resolve base branch {base_branch!r} for attestation",
    )
    if _OID_RE.fullmatch(base_tip) is None:
        raise RuntimeError(f"base branch {base_branch!r} did not resolve to a commit")
    return base_tip


def _bare_commit_on_base(
    bare_dir: Path, remote: str, commit_sha: str, base_branch: str
) -> bool:
    _fetch_bare_base_ref(bare_dir, remote, base_branch)
    result = run(
        [
            "git",
            "--no-replace-objects",
            "-C",
            str(bare_dir),
            "merge-base",
            "--is-ancestor",
            commit_sha,
            "refs/kew/base",
        ],
        check=False,
        env=checkout_object_env(),
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    detail = sanitize_publication_error(result.stderr or result.stdout)
    raise RuntimeError(f"merge-base check failed in bare repository: {detail}")


def _bare_scan_head(
    store: RunStore,
    *,
    bare_dir: Path,
    remote: str,
) -> Callable[[str, str, str, str], None]:
    def _scan(producer_id: str, branch_name: str, commit_sha: str, base: str) -> None:
        base_tip = _fetch_bare_base_ref(bare_dir, remote, base)
        fork = run(
            [
                "git",
                "--no-replace-objects",
                "-C",
                str(bare_dir),
                "merge-base",
                "refs/kew/base",
                commit_sha,
            ],
            check=False,
            env=checkout_object_env(),
        )
        fork_sha = (fork.stdout or "").strip()
        if fork.returncode != 0 or _OID_RE.fullmatch(fork_sha) is None:
            raise RuntimeError(
                f"head {commit_sha[:12]} on {branch_name!r} has no merge-base "
                f"with {base!r}"
            )
        other_parents = (base_tip,) if base_tip != fork_sha else ()
        guard = publication_output_guard(
            store, run_id=producer_id, producer_run_id=producer_id
        )
        guard(
            OutputScanTarget(
                repository=bare_dir,
                base_sha=fork_sha,
                head_sha=commit_sha,
                other_parents=other_parents,
                env=checkout_object_env(),
                already_published=True,
            )
        )

    return _scan


def _maybe_attest_certified_head(
    store: RunStore | None,
    *,
    config: DispatchConfig,
    branch: str,
    pr_base_ref_name: str,
    new_sha: str,
    bare_dir: Path,
    work_dir: Path,
    remote: str,
    remote_head: Callable[[str], str] | None = None,
    commit_parents: Callable[[str], Sequence[str]] | None = None,
    commit_on_base: Callable[[str, str], bool] | None = None,
    scan_head: Callable[[str, str, str, str], None] | None = None,
    base_branch_fn: Callable[[str], str] | None = None,
) -> str | None:
    if store is None or not _branch_has_runs(store, branch=branch):
        return None
    item_id = _branch_item_the_lookup_reads(
        store, branch=branch
    ) or _owner_beside_its_prs(store, branch=branch)
    if not item_id:
        raise SecurityCertificationRefused(
            f"certified head {new_sha[:12]} was pushed to {branch!r}, but the "
            "branch's runs do not resolve to a single tracker item for attestation"
        )
    base_branch = _resolve_attestation_base(
        config, pr_base_ref_name, branch, new_sha, base_branch_fn
    )
    ls_scratch = work_dir / "attest-ls-remote"
    try:
        return attest_published_head(
            store,
            branch=branch,
            head_sha=new_sha,
            item_id=item_id,
            base_branch=base_branch,
            remote_head=remote_head
            or (lambda name: remote_branch_sha(remote, name, scratch=ls_scratch)),
            commit_parents=commit_parents
            or (lambda commit: operator_commit_parents(bare_dir, commit)),
            commit_on_base=commit_on_base
            or (
                lambda commit, base: _bare_commit_on_base(
                    bare_dir, remote, commit, base
                )
            ),
            scan_head=scan_head
            or _bare_scan_head(store, bare_dir=bare_dir, remote=remote),
            source="security-certify",
        )
    except (HeadAttestationRefused, PublicationError, PublicationHeld) as exc:
        raise SecurityCertificationRefused(
            f"certified head {new_sha[:12]} was pushed to {branch!r}, "
            f"but head attestation failed: {exc}"
        ) from None


def certify_pull_request(
    pr_number: int,
    *,
    config: DispatchConfig,
    manifest: Path,
    target: str,
    boundary_check_bin: Path | None = None,
    head_sha: str | None = None,
    signing_key_env: str = DEFAULT_SIGNING_KEY_ENV,
    yes: bool = False,
    store: RunStore | None = None,
    remote: str | None = None,
    remote_head: Callable[[str], str] | None = None,
    commit_parents: Callable[[str], Sequence[str]] | None = None,
    commit_on_base: Callable[[str, str], bool] | None = None,
    scan_head: Callable[[str, str, str, str], None] | None = None,
    base_branch_fn: Callable[[str], str] | None = None,
) -> SecurityCertificationResult:
    """Certify an open same-repo PR with a signed ``boundary-check`` receipt."""
    security_cfg, receipt_rel_path = _require_security_config(config)
    clean_target = _validate_target_name(target)
    key_env_name, key_value = _require_signing_key(signing_key_env)
    repo = (config.project.repo or "").strip()
    if not repo:
        raise SecurityCertificationRefused(
            "project repository could not be resolved; configure [project] repo"
        )
    pr = _fetch_pr_metadata(repo, pr_number)
    _authorize_pr_target(pr, config, head_sha=head_sha, yes=yes)
    trusted_root = project_root().resolve()
    work_dir = work_dirs.make_work_dir("kew-certify-")
    try:
        bare_dir = work_dir / "bare.git"
        checkout_dir = work_dir / "checkout"
        out_dir = work_dir / "out"
        resolved_bin = _validate_boundary_check_bin(
            boundary_check_bin,
            forbidden_roots=(trusted_root, work_dir, checkout_dir),
        )
        resolved_manifest = _validate_manifest(
            manifest, forbidden_roots=(work_dir, checkout_dir)
        )
        effective_remote = remote or publication_remote(repo)
        _fetch_bare_and_checkout(
            bare_dir=bare_dir,
            checkout_dir=checkout_dir,
            remote=effective_remote,
            branch=pr.head_ref_name,
            expected_oid=pr.head_ref_oid,
        )
        _run_boundary_check(
            binary=resolved_bin,
            manifest=resolved_manifest,
            target=clean_target,
            checkout_dir=checkout_dir,
            out_dir=out_dir,
            signing_key_env=key_env_name,
            signing_key_value=key_value,
        )
        receipt_bytes, _, _, evaluated_tree = _read_and_verify_receipt(
            out_dir=out_dir,
            target=clean_target,
            bare_dir=bare_dir,
            expected_oid=pr.head_ref_oid,
            receipt_rel_path=receipt_rel_path,
            security_cfg=security_cfg,
        )
        _check_receipt_tree_safety(bare_dir, pr.head_ref_oid, receipt_rel_path)
        new_sha = _commit_receipt_in_bare_repo(
            bare_dir=bare_dir,
            work_dir=work_dir,
            head_oid=pr.head_ref_oid,
            receipt_rel_path=receipt_rel_path,
            receipt_bytes=receipt_bytes,
            target=clean_target,
        )
        try:
            revoke_ci_approval(pr.head_ref_name, config)
        except PublicationError as exc:
            raise SecurityCertificationRefused(str(exc)) from None
        _push_certified_head(
            bare_dir=bare_dir,
            remote=effective_remote,
            branch=pr.head_ref_name,
            expected_oid=pr.head_ref_oid,
            new_sha=new_sha,
        )
        producer = _maybe_attest_certified_head(
            store,
            config=config,
            branch=pr.head_ref_name,
            pr_base_ref_name=pr.base_ref_name,
            new_sha=new_sha,
            bare_dir=bare_dir,
            work_dir=work_dir,
            remote=effective_remote,
            remote_head=remote_head,
            commit_parents=commit_parents,
            commit_on_base=commit_on_base,
            scan_head=scan_head,
            base_branch_fn=base_branch_fn,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return SecurityCertificationResult(
        pr_number=pr.pr_number,
        repo=repo,
        branch=pr.head_ref_name,
        previous_head_sha=pr.head_ref_oid,
        certified_head_sha=new_sha,
        receipt_path=receipt_rel_path,
        evaluated_tree_sha256=evaluated_tree,
        target=clean_target,
        attested_producer=producer,
    )
