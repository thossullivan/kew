"""Command results retain execution state and raw internal exit codes."""

from dataclasses import dataclass
from typing import Literal

SUCCESS_EXIT_CODE = 0
FINDINGS_EXIT_CODE = 1
COULD_NOT_RUN_EXIT_CODE = 2

PR_HEAD_MOVED = "pr_head_moved"


@dataclass(frozen=True)
class CommandOutcome:
    """The CLI translates this result; runner records retain the raw exit code."""

    kind: Literal["executed", "not_run"]
    exit_code: int
    reason: str = ""
    run_id: str | None = None
    category: str = ""
