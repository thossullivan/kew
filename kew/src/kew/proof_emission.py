"""Steps every ``proof-receipt/0.1`` producer shares.

Reads the Ed25519 signing seed out of a named environment variable, decides which
path the tree hash leaves out, and writes receipt and artifact files atomically.
``kew govern emit-receipt`` and :mod:`kew.invariant_proof` both go through here.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from kew.config import ProofGateConfig

_SEED_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class EmitRefused(Exception):
    """A proof receipt could not be produced; the message says why."""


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
