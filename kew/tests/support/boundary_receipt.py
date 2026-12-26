"""Ask the native ``kew-boundary`` binary to verify a proof receipt."""

from __future__ import annotations

import json
import shutil
import subprocess


def rust_accepts(raw: bytes, *, pubkey_hex: str, key_id: str) -> bool | None:
    """Whether native ``kew-boundary verify-receipt`` accepts *raw*.

    ``None`` when ``kew-boundary`` is not on ``PATH``; the Python verdict in the
    same test still decides it.
    """
    binary = shutil.which("kew-boundary")
    if binary is None:
        return None
    proc = subprocess.run(
        [
            binary,
            "verify-receipt",
            "--kind",
            "proof",
            "--pubkey-hex",
            pubkey_hex,
            "--key-id",
            key_id,
        ],
        input=raw,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode in (0, 1), proc.stderr
    outcome: dict[str, object] = json.loads(proc.stdout)
    assert outcome["ok"] is (proc.returncode == 0)
    return proc.returncode == 0
