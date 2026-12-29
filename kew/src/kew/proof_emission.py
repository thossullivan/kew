"""Steps every ``proof-receipt/0.1`` producer shares.

Creates the Ed25519 signing seed ``kew govern keygen`` stores, reads it back out
of a named environment variable, decides which path the tree hash leaves out, and
writes receipt and artifact files atomically.
The proof runners use the same commit export and log integrity checks.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import stat
import subprocess
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from kew._ed25519 import ed25519_public_key
from kew.config import ProofGateConfig, load_config
from kew.proof_gate import (
    ArtifactRefused,
    ProofArtifactRef,
    ProofReceipt,
    artifact_ref_for_file,
    proof_receipt_bytes,
    proof_signing_public_key_hex,
    sign_proof_receipt,
)
from kew.security_gate import compute_git_tree_sha256
from kew.subprocess_utils import ensure_tool, run

_logger = logging.getLogger(__name__)
_GIT_TIMEOUT_SECONDS = 120.0
_REMOTE_SLUG_RE = re.compile(r"[/:]([^/:\s]+/[^/\s]+?)(?:\.git)?/?$")

_SEED_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SEED_BYTES = 32
_SEED_MODE = 0o600
_SEED_OPEN_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class EmitRefused(Exception):
    """A proof receipt or signing key could not be produced; the message says why."""


def check_key_id(key_id: str) -> None:
    """Raise :class:`EmitRefused` unless *key_id* is usable as a verifier key id.

    A key id is non-empty printable text without surrounding spaces.
    """
    if not key_id or key_id != key_id.strip() or not key_id.isprintable():
        raise EmitRefused(
            "--key-id must be non-empty printable text without surrounding spaces"
        )


def _refuse_unwritable_seed_target(path: Path, *, force: bool) -> None:
    with suppress(FileNotFoundError):
        if not stat.S_ISREG(path.lstat().st_mode):
            raise EmitRefused(f"{path} exists and is not a regular file")
        if not force:
            raise EmitRefused(f"{path} already exists; pass --force to replace it")


def _write_seed_file(path: Path, raw: bytes, *, force: bool) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = path.parent / f".kew-seed-{secrets.token_hex(8)}" if force else path
    fd = os.open(staged, _SEED_OPEN_FLAGS, _SEED_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), _SEED_MODE)
            handle.write(raw)
        if force:
            os.replace(staged, path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def create_signing_key(path: Path, *, force: bool = False) -> str:
    """Write a new Ed25519 seed to *path* and return its hex public key.

    The file holds the seed as 64 hex characters and is readable by its owner
    only. Raises :class:`EmitRefused` when *path* is a symlink or anything else
    but a regular file, exists without *force*, or cannot be written. With
    *force* a new file takes the old one's place, so neither its mode nor its
    other hard links reach the new seed.
    """
    seed = secrets.token_bytes(_SEED_BYTES)
    try:
        _refuse_unwritable_seed_target(path, force=force)
        _write_seed_file(path, seed.hex().encode("ascii") + b"\n", force=force)
    except OSError as exc:
        raise EmitRefused(f"cannot write {path}: {exc.strerror}") from None
    return ed25519_public_key(seed).hex()


def signing_seed(env_name: str | None, key_id: str | None) -> bytes | None:
    """The Ed25519 seed named by *env_name*, or ``None`` when signing is off.

    Raises :class:`EmitRefused` without echoing key material when the variable
    is unset or not 64 hex characters, *env_name* is itself a key, or only one
    argument is given.
    """
    if env_name is None and key_id is None:
        return None
    if env_name is None or key_id is None:
        raise EmitRefused("--signing-key-env and --key-id must be given together")
    if not key_id or key_id != key_id.strip():
        raise EmitRefused("--key-id must be non-empty without surrounding spaces")
    if _SEED_HEX_RE.fullmatch(env_name.strip().lower()):
        raise EmitRefused(
            "--signing-key-env takes the name of an environment variable, not a key"
        )
    value = os.environ.get(env_name, "").strip().lower()
    if not value:
        raise EmitRefused(f"signing key variable {env_name} is unset or empty")
    if not _SEED_HEX_RE.fullmatch(value):
        raise EmitRefused(
            f"signing key variable {env_name} must hold a 64-hex Ed25519 seed"
        )
    return bytes.fromhex(value)


def receipt_exclusion(
    gate: ProofGateConfig | None, root: Path, output: Path | None
) -> tuple[str, ...]:
    """The receipt path left out of the tree hash, matching ``kew govern verify``.

    That is *gate*'s ``receipt_path``, or without a gate the *output* path when
    it is inside the repository *root*.
    """
    if gate is not None:
        return (gate.receipt_path,)
    if output is not None:
        target = output.resolve()
        if target.is_relative_to(root):
            return (target.relative_to(root).as_posix(),)
    return ()


def write_atomic(path: Path, raw: bytes) -> None:
    """Atomically replace *path* with *raw*; raises :class:`EmitRefused`."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    except OSError as exc:
        raise EmitRefused(f"cannot write {path}: {exc.strerror}") from None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except OSError as exc:
        Path(tmp_name).unlink(missing_ok=True)
        raise EmitRefused(f"cannot write {path}: {exc.strerror}") from None


@dataclass(frozen=True)
class EmittedProofReceipt:
    """A receipt on disk, the log it names, and the key that verifies it."""

    receipt: ProofReceipt
    receipt_sha256: str
    out: Path
    log_path: Path
    public_key_hex: str | None


@dataclass(frozen=True)
class ProofTarget:
    """The repository, project directory and Git snapshot named by a proof."""

    repo: str
    root: Path
    project_rel: str
    commit: str
    tree_sha256: str


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    try:
        proc = run(
            ["git", "--no-replace-objects", "-C", str(root), *args],
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            env=env,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise EmitRefused(f"git {args[0]} failed: {exc}") from None
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise EmitRefused(f"git {args[0]} failed: {detail}")
    return proc.stdout


def _proof_gate(root: Path) -> ProofGateConfig | None:
    try:
        return load_config(root / "kew.toml").verify.proof_gate
    except (SystemExit, OSError, ValueError):
        _logger.warning("proof: %s/kew.toml does not load", root)
        raise EmitRefused(f"{root / 'kew.toml'} does not load") from None


def resolve_target(
    project_dir: Path, out: Path, target_repo: str | None
) -> ProofTarget:
    """Resolve HEAD once and hash its tree with the proof gate's exclusions."""
    if ensure_tool("git") is None:
        raise EmitRefused("git is not installed")
    project = project_dir.resolve()
    root = Path(_git(project, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    commit = _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    excluded = receipt_exclusion(_proof_gate(root), root, out)
    try:
        tree = compute_git_tree_sha256(root, commit=commit, exclude_paths=excluded)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise EmitRefused(f"cannot hash {commit}: {exc}") from None
    return ProofTarget(
        repo=target_repo if target_repo is not None else _target_repo(root),
        root=root,
        project_rel=project.relative_to(root).as_posix(),
        commit=commit,
        tree_sha256=tree,
    )


def _target_repo(root: Path) -> str:
    try:
        remote = _git(root, "remote", "get-url", "origin").strip()
    except EmitRefused as exc:
        _logger.warning("proof: cannot read origin remote for %s: %s", root, exc)
        remote = ""
    match = _REMOTE_SLUG_RE.search(remote)
    if match is None:
        raise EmitRefused("no --target-repo given and no origin remote names one")
    return match.group(1)


def export_commit(target: ProofTarget, scratch: Path) -> Path:
    """Write the target commit's files under *scratch*; return the project there."""
    env = {**os.environ, "GIT_INDEX_FILE": str(scratch / "index")}
    export = scratch / "tree"
    _git(target.root, "read-tree", target.commit, env=env)
    _git(target.root, "checkout-index", "--all", f"--prefix={export}/", env=env)
    return export / target.project_rel


def write_proof_log(path: Path, raw: bytes) -> ProofArtifactRef:
    """Write a log and check its artifact digest against the supplied bytes."""
    write_atomic(path, raw)
    try:
        ref = artifact_ref_for_file(path.parent, "log", path.name)
    except ArtifactRefused as exc:
        raise EmitRefused(f"the proof log was refused: {exc}") from None
    if ref.sha256 != hashlib.sha256(raw).hexdigest():
        raise EmitRefused("the proof log changed while it was being written")
    return ref


def write_proof_receipt(
    receipt: ProofReceipt,
    out: Path,
    log_path: Path,
    *,
    seed: bytes | None,
    key_id: str | None,
) -> EmittedProofReceipt:
    """Sign when requested and atomically write the receipt."""
    if seed is not None and key_id is not None:
        receipt = sign_proof_receipt(receipt, seed=seed, key_id=key_id)
    raw = proof_receipt_bytes(receipt)
    write_atomic(out, raw)
    return EmittedProofReceipt(
        receipt=receipt,
        receipt_sha256=hashlib.sha256(raw).hexdigest(),
        out=out,
        log_path=log_path,
        public_key_hex=proof_signing_public_key_hex(seed) if seed else None,
    )
