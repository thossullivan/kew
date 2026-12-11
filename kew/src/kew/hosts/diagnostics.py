"""What ``kew doctor`` reports about the configured host provider."""

from __future__ import annotations

from dataclasses import dataclass

from kew.config import DispatchConfig

OK = "ok"
FAIL = "failed"
SKIP = "skipped"


@dataclass(frozen=True)
class HostCheck:
    """One host diagnostic: what was probed, how it went, and optional guidance."""

    name: str
    status: str
    detail: str
    fix: str = ""
    hint: str = ""

    @property
    def failed(self) -> bool:
        """True iff this check observed a problem (a skip is not a pass)."""
        return self.status == FAIL


def check_hosts(config: DispatchConfig) -> list[HostCheck]:
    """Probe the configured host provider."""
    del config
    return [HostCheck("local", OK, "available; no cloud account needed")]
