"""A contained dispatch is recorded under the complexity its issue resolved to.

``execute_dispatch`` runs for real over a real project repository and a real
run store. Only what lies outside kew is stood in for: the container (at
the launch boundary, by a handle that streams the agent's own stream-json), the
runtime's image lookup, the host's free disk space, and ``gh``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from support.container_launch import ContainerLaunchCapture
from support.container_runtime import image_resolves_to, runtime_present
from support.gh_fakes import GhProcessBoundary

from kew import dispatch_core, dispatch_sandbox, subprocess_utils
from kew.config import DispatchConfig
from kew.pricing import compute_cost_from_tokens
from kew.report import build_model_scorecard
from kew.run_store import RunRecord, SqliteRunStore
from kew.sandbox import KillStatus
from kew.subprocess_utils import TOOL_PATHS

_MODEL = "claude-sonnet-4-6"
_TOKENS_PER_TURN = 250_000
_TURNS = 6
_ISSUE = 65
_HISTORY = 5


def _turn_cost() -> float:
    return compute_cost_from_tokens(
        model=_MODEL, input_tokens=_TOKENS_PER_TURN, output_tokens=0
    )


class _RunawayAgent:
    """A container whose agent bills turn after turn until kew kills it."""

    def __init__(self) -> None:
        self.killed = False

    def __iter__(self) -> Iterator[str]:
        yield json.dumps({"type": "system", "subtype": "init", "model": _MODEL}) + "\n"
        usage = {"input_tokens": _TOKENS_PER_TURN, "output_tokens": 0}
        message = {"model": _MODEL, "content": [], "usage": usage}
        for _ in range(_TURNS):
            if self.killed:
                return
            yield json.dumps({"type": "assistant", "message": message}) + "\n"

    def kill(self) -> KillStatus:
        self.killed = True
        return KillStatus.ACCEPTED

    def wait(self) -> int:
        return 137 if self.killed else 1


def _reachable_forge(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """GitHub, reachable and holding no pull request for the issue."""
    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(
        [TOOL_PATHS["git"], "-C", str(repo), *identity, *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DispatchConfig:
    """A project cloned from its origin, on a host with a container runtime."""
    monkeypatch.setitem(TOOL_PATHS, "git", shutil.which("git") or "git")
    monkeypatch.setitem(TOOL_PATHS, "gh", "gh")
    monkeypatch.setattr(
        subprocess_utils,
        "subprocess",
        GhProcessBoundary(_reachable_forge, tool_paths=TOOL_PATHS),
    )
    origin, project = tmp_path / "origin.git", tmp_path / "project"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(project))
    (project / "app.py").write_text("print('hello')\n", encoding="utf-8")
    _git(project, "add", "app.py")
    _git(project, "commit", "-qm", "base")
    _git(project, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("KEW_PROJECT", str(project))
    monkeypatch.chdir(project)

    runtime_present(monkeypatch, "/usr/bin/docker")
    for module, probe in (
        (dispatch_core, "_detect_sandbox_runtime"),
        (dispatch_sandbox, "detect_runtime_cached"),
    ):
        monkeypatch.setattr(module, probe, lambda _config: "/usr/bin/docker")
    roomy = shutil.disk_usage(project)._replace(free=1 << 40)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: roomy)
    image_resolves_to(monkeypatch, "sha256:" + "f" * 64)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-oauth-token")

    config = DispatchConfig()
    config.project.repo = "o/r"
    config.agent.model = _MODEL
    config.sandbox.enabled = True
    config.sandbox.network = "open"
    config.sandbox.acknowledge_open_egress = True
    config.breaker.compaction_allowance_factor = 0.0
    config.logging.dir = str(tmp_path / "logs")
    return config


def _seed_history(store: SqliteRunStore, complexity: str) -> None:
    """Enough finished runs of *complexity* to arm its cost-anomaly bucket."""
    for number in range(1, _HISTORY + 1):
        store.save(
            RunRecord(
                run_id=f"history-{number}",
                issue_num=number,
                branch=f"agent/issue-{number}",
                status="success",
                exit_code=0,
                started_at=datetime.now(UTC),
                model=_MODEL,
                complexity=complexity,
                estimated_cost_usd=_turn_cost() * 0.9,
            )
        )


@pytest.mark.parametrize(
    ("labels", "complexity"),
    [(["simple"], "simple"), ([], "medium"), (["bug", "complex"], "complex")],
)
def test_a_contained_dispatch_is_recorded_under_its_issue_complexity(
    config: DispatchConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: list[str],
    complexity: str,
) -> None:
    """The run row, its breaker event and the scorecard all name the bucket."""
    agent = _RunawayAgent()
    launch = ContainerLaunchCapture(handle=agent)
    monkeypatch.setattr(dispatch_core, "_launch_container", launch)
    Path(config.logging.dir).mkdir()

    with SqliteRunStore(str(Path(config.logging.dir) / "dispatch.db")) as store:
        _seed_history(store, complexity)
        outcome = dispatch_core.execute_dispatch(
            issue={
                "number": _ISSUE,
                "title": "Fix the greeting",
                "body": "",
                "labels": [{"name": name} for name in labels],
            },
            config=config,
            store=store,
            approved=True,
        )
        rows = store.list_by_issue(_ISSUE)
        breakers = store.list_audit_events(event="circuit_breaker")

    assert len(launch.argvs) == 1, outcome
    assert agent.killed
    assert [(row.runner_name, row.complexity) for row in rows] == [
        ("claude-code", complexity)
    ]
    assert [event.payload["complexity"] for event in breakers] == [complexity]

    report = build_model_scorecard(config=config, days=7)
    drill_down = [
        [cell.strip() for cell in line.split("|")[1:3]]
        for line in report.splitlines()
        if line.startswith("| ·")
    ]
    assert drill_down == [[f"· {complexity}", str(_HISTORY + 1)]]
