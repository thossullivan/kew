"""Executable-bit probe for temporary test directories."""

from __future__ import annotations

import os
from pathlib import Path


def launchable(directory: Path) -> bool:
    """Whether a chmod +x file under *directory* can actually be launched."""
    probe = directory / ".exec-probe"
    probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    probe.chmod(0o755)
    can_exec = os.access(probe, os.X_OK)
    probe.unlink()
    return can_exec
