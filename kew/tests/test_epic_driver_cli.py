"""CLI wiring tests: `kew epic advance|run|retry` + enriched `epic status`.

`advance()`/`summarize()` themselves are exercised at the tick-orchestrator
level; these tests only verify the CLI wires the right
config/store/deps/facts/sink into those seams and prints/exits correctly. Every
seam that would otherwise shell out (`advance`, `summarize`, `preflight_tools`,
`load_config`, the allowlisted `run`) is patched or given a config that makes
it a no-op.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from support import source_ast
from support.checkout_generations import (
    fixture_checkout_generation,
    fixture_claim_evidence,
)
from typer.testing import CliRunner

from kew.cli import epic_app
from kew.cli.epic import _epic_lock_path, watch_memory_path
from kew.config import DispatchConfig
from kew.drive import DriveLease, acquire_drive
from kew.drive_heartbeat import DRIVE_HEARTBEAT_KEY, DriveHeartbeat
from kew.graph.adapters.github_native import GitHubNativeSource
from kew.graph.domain import Graph, Node, NodeStatus
from kew.graph.driver.attention_stream import MEMORY_VERSION
from kew.graph.driver.frontier import FrontierRank
from kew.graph.driver.result import (
    StuckNode,
    TerminalSignal,
    TickResult,
    TickSummary,
)
from kew.run_store import RunRecord, SqliteRunStore

runner = CliRunner()
EPIC = "dag-1"
REPO = "o/r"


@pytest.fixture(autouse=True)
def _round14_fixture_ledger_discovery(tmp_path, monkeypatch):
    """Keep each CLI test's ledger discovery within its own fixture."""
    from kew import ledger_identity

    find_git_entry = ledger_identity._find_git_entry

    def fixture_git_entry(start):
        entry = find_git_entry(start)
        return entry if entry is not None and entry.is_relative_to(tmp_path) else None

    monkeypatch.setattr(ledger_identity, "_find_git_entry", fixture_git_entry)


@pytest.fixture(autouse=True)
def _isolated_ledger_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep CLI ledger registries inside each test's project."""
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr("kew.cli.project_root", lambda: tmp_path)


class _StoreCtx:
    def __init__(self, store: SqliteRunStore) -> None:
        self.store = store

    def __enter__(self) -> SqliteRunStore:
        return self.store

    def __exit__(self, *exc: Any) -> bool:
        return False


def _config(tmp_path: Path) -> DispatchConfig:
    # Keep this test project's ledger out of any enclosing worktree metadata.
    (tmp_path / ".git").mkdir(exist_ok=True)
    cfg = DispatchConfig()
    cfg.project.repo = REPO
    cfg.logging.dir = str(tmp_path)
    return cfg


def _tick_result(**overrides: Any) -> TickResult:
    base: dict[str, Any] = dict(
        dispatched=(),
        merged=(),
        held=(),
        in_flight=(),
        failed=(),
        cancelled=(),
        stuck=(),
        done=(),
        remaining=0,
        signal=TerminalSignal.PROGRESSING,
        locked_out=False,
    )
    base.update(overrides)
    return TickResult(**base)


# `kew epic advance`


def test_epic_lock_path_is_distinct_per_epic(tmp_path: Path) -> None:
    """Two epics resolve to distinct lock files so they can tick concurrently."""
    from kew.cli import _epic_lock_path

    cfg = _config(tmp_path)
    a = _epic_lock_path(cfg, "alpha")
    b = _epic_lock_path(cfg, "beta")
    assert a != b
    assert "alpha" in a.name and "beta" in b.name


# `kew epic run` (poll wrapper)


def _run_single(tmp_path: Path, result: TickResult) -> Any:
    """Invoke `kew epic run <EPIC>` with `advance` stubbed to return `result`."""
    cfg = _config(tmp_path)
    with (
        patch("kew.cli.load_config", return_value=cfg),
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.advance", return_value=result),
        patch("kew.cli._sleep"),
    ):
        return runner.invoke(epic_app, ["run", EPIC])


def test_run_stalled_all_in_review_exits_1(tmp_path: Path) -> None:
    """A STALLED tick whose only non-done nodes are IN_REVIEW awaiting merge
    ran and needs an operator: exit **1**. Code 2 means the driver could not
    run."""
    waiting = (
        StuckNode(
            node_id="2", reason="in_review — awaiting merge (PR #10)", blast_radius=()
        ),
        StuckNode(
            node_id="3", reason="in_review — awaiting merge (PR #11)", blast_radius=()
        ),
    )
    result = _tick_result(remaining=2, waiting=waiting, signal=TerminalSignal.STALLED)
    invoked = _run_single(tmp_path, result)
    assert invoked.exit_code == 1, invoked.output


def test_run_stalled_failed_terminal_exits_1(tmp_path: Path) -> None:
    """A STALLED tick with a failed-terminal node needs operator repair: exit
    **1**, the conservative "needs repair" code."""
    stuck = (StuckNode(node_id="2", reason="failed-terminal", blast_radius=("3",)),)
    result = _tick_result(remaining=2, stuck=stuck, signal=TerminalSignal.STALLED)
    invoked = _run_single(tmp_path, result)
    assert invoked.exit_code == 1, invoked.output


def test_run_stalled_in_review_plus_downstream_blocked_exits_1(tmp_path: Path) -> None:
    """IN_REVIEW awaiting merge with a downstream TODO blocked only on it is a
    STALLED tick that ran — exit **1**."""
    waiting = (
        StuckNode(
            node_id="2",
            reason="in_review — awaiting merge (PR #10)",
            blast_radius=("3",),
        ),
        StuckNode(node_id="3", reason="blocked on #2", blast_radius=()),
    )
    result = _tick_result(remaining=2, waiting=waiting, signal=TerminalSignal.STALLED)
    invoked = _run_single(tmp_path, result)
    assert invoked.exit_code == 1, invoked.output


def test_run_stalled_held_node_exits_1(tmp_path: Path) -> None:
    """A held (budget/review-stalled) node needs an operator, not a merge — a
    STALLED tick with one that has no IN_REVIEW node exits **1**."""
    waiting = (
        StuckNode(node_id="2", reason="budget_preflight (cap $5.00)", blast_radius=()),
    )
    result = _tick_result(remaining=1, waiting=waiting, signal=TerminalSignal.STALLED)
    invoked = _run_single(tmp_path, result)
    assert invoked.exit_code == 1, invoked.output


def test_run_stalled_awaiting_no_change_names_the_decision_and_exits_1(
    tmp_path: Path,
) -> None:
    """A recorded zero-change outcome needs a person, not a merge.

    Nothing was published, so there is no PR to merge and no node to retry —
    the epic resumes only when somebody says what the empty diff meant.
    """
    waiting = (
        StuckNode(
            node_id="2",
            reason=(
                "awaiting_no_change — the run changed nothing; confirm or"
                " reject the recorded no-change outcome"
            ),
            blast_radius=(),
        ),
    )
    result = _tick_result(remaining=1, waiting=waiting, signal=TerminalSignal.STALLED)
    invoked = _run_single(tmp_path, result)
    assert invoked.exit_code == 1, invoked.output
    assert "awaiting a no-change decision" in invoked.output


def _seed_resume_store(
    tmp_path: Path, *, state: str = "awaiting_continuation", in_memory: bool = False
) -> Any:
    store = SqliteRunStore(":memory:" if in_memory else str(tmp_path / "dispatch.db"))
    now = datetime.now(UTC)
    store.save(
        RunRecord(
            run_id="original-run",
            issue_num=42,
            item_id="42",
            branch="agent/issue-42",
            status="failure",
            exit_code=1,
            started_at=now,
            finished_at=now,
        )
    )
    worktree = tmp_path / "worktrees" / "agent" / "issue-42"
    store.record_continuation(
        "dag-1",
        "42",
        "original-run",
        "agent/issue-42",
        worktree,
        checkout_generation=fixture_checkout_generation(worktree),
    )
    if state == "continuing":
        assert (
            store.claim_continuation_under_cap(
                "dag-1",
                "42",
                "original-run",
                "agent/issue-42",
                worktree,
                "other-continuation",
                1,
                claim_evidence=fixture_claim_evidence(
                    store,
                    "dag-1",
                    "42",
                    "original-run",
                    "agent/issue-42",
                    worktree,
                    "other-continuation",
                ),
            )
            == "claimed"
        )
    return store


def _make_safe_resume_checkout(worktree: Path) -> None:
    worktree.mkdir(parents=True)
    dot_git = worktree / ".git"
    dot_git.mkdir()
    (dot_git / "HEAD").write_text("ref: refs/heads/agent/issue-42\n")
    (dot_git / "objects").mkdir()

    from kew.worktree import write_checkout_generation

    write_checkout_generation(worktree)


def test_validate_resume_worktree_rejects_wrong_branch(tmp_path: Path) -> None:
    from kew.cli.epic import _validate_resume_worktree

    cfg = _config(tmp_path)
    cfg.branches.worktree_base = str(tmp_path / "worktrees")
    # The escape hatch's git-based checks; canonical mode reads HEAD as data
    # and asks the host walker (tests/test_publication_round3.py).
    cfg.publication.publish = "checkout"
    cfg.sandbox.dangerously_skip_containment = True
    worktree = tmp_path / "worktrees" / "agent" / "issue-42"
    _make_safe_resume_checkout(worktree)
    store = _seed_resume_store(tmp_path)
    record = store.get_continuation(
        EPIC,
        "42",
        "original-run",
        "agent/issue-42",
        worktree,
    )
    assert record is not None

    try:
        with (
            patch(
                "kew.cli.epic.run",
                return_value=SimpleNamespace(returncode=0, stdout="agent/other\n"),
            ),
            pytest.raises(ValueError, match="not on recorded branch"),
        ):
            _validate_resume_worktree(record, cfg, store)
    finally:
        store.close()


def test_validate_resume_worktree_rejects_linked_checkout_without_deleting_it(
    tmp_path: Path,
) -> None:
    from kew.cli.epic import _validate_resume_worktree

    cfg = _config(tmp_path)
    cfg.branches.worktree_base = str(tmp_path / "worktrees")
    store = _seed_resume_store(tmp_path)
    worktree = tmp_path / "worktrees" / "agent" / "issue-42"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: ../../../operator/.git/worktrees/issue-42")
    marker = worktree / "dirty.txt"
    marker.write_text("preserve me")
    record = store.get_continuation(
        EPIC,
        "42",
        "original-run",
        "agent/issue-42",
        worktree,
    )
    assert record is not None

    try:
        with (
            patch("kew.cli.epic.run") as git_run,
            pytest.raises(ValueError) as raised,
        ):
            _validate_resume_worktree(record, cfg, store)

        message = str(raised.value)
        assert str(worktree) in message
        assert (
            "push the branch or copy the directory, then remove it and resume"
            in message
        )
        git_run.assert_not_called()
        assert worktree.is_dir()
        assert (worktree / ".git").is_file()
        assert marker.read_text() == "preserve me"
    finally:
        store.close()


def test_validate_resume_worktree_rejects_git_directory_symlink(
    tmp_path: Path,
) -> None:
    from kew.cli.epic import _validate_resume_worktree

    cfg = _config(tmp_path)
    cfg.branches.worktree_base = str(tmp_path / "worktrees")
    store = _seed_resume_store(tmp_path)
    worktree = tmp_path / "worktrees" / "agent" / "issue-42"
    worktree.mkdir(parents=True)
    operator_git = tmp_path / "operator.git"
    operator_git.mkdir()
    (operator_git / "HEAD").write_text("ref: refs/heads/main\n")
    (operator_git / "objects").mkdir()
    (worktree / ".git").symlink_to(operator_git, target_is_directory=True)
    marker = worktree / "dirty.txt"
    marker.write_text("preserve me")
    record = store.get_continuation(
        EPIC,
        "42",
        "original-run",
        "agent/issue-42",
        worktree,
    )
    assert record is not None

    try:
        with (
            patch("kew.cli.epic.run") as git_run,
            pytest.raises(ValueError, match="standalone clone"),
        ):
            _validate_resume_worktree(record, cfg, store)

        git_run.assert_not_called()
        assert (worktree / ".git").is_symlink()
        assert marker.read_text() == "preserve me"
    finally:
        store.close()


def test_validate_resume_worktree_rejects_clean_checkout(tmp_path: Path) -> None:
    from kew.cli.epic import _validate_resume_worktree

    cfg = _config(tmp_path)
    cfg.branches.worktree_base = str(tmp_path / "worktrees")
    # The escape hatch's git-based checks; canonical mode reads HEAD as data
    # and asks the host walker (tests/test_publication_round3.py).
    cfg.publication.publish = "checkout"
    cfg.sandbox.dangerously_skip_containment = True
    worktree = tmp_path / "worktrees" / "agent" / "issue-42"
    _make_safe_resume_checkout(worktree)
    store = _seed_resume_store(tmp_path)
    record = store.get_continuation(
        EPIC,
        "42",
        "original-run",
        "agent/issue-42",
        worktree,
    )
    assert record is not None

    try:
        with (
            patch(
                "kew.cli.epic.run",
                side_effect=[
                    SimpleNamespace(returncode=0, stdout="agent/issue-42\n"),
                    SimpleNamespace(returncode=0, stdout=""),
                ],
            ),
            pytest.raises(ValueError, match="is clean"),
        ):
            _validate_resume_worktree(record, cfg, store)
    finally:
        store.close()


def test_validate_resume_worktree_rejects_unreadable_checkout(tmp_path: Path) -> None:
    from kew.cli.epic import _validate_resume_worktree

    cfg = _config(tmp_path)
    cfg.branches.worktree_base = str(tmp_path / "worktrees")
    # The escape hatch's git-based checks; canonical mode reads HEAD as data
    # and asks the host walker (tests/test_publication_round3.py).
    cfg.publication.publish = "checkout"
    cfg.sandbox.dangerously_skip_containment = True
    worktree = tmp_path / "worktrees" / "agent" / "issue-42"
    _make_safe_resume_checkout(worktree)
    store = _seed_resume_store(tmp_path)
    record = store.get_continuation(
        EPIC,
        "42",
        "original-run",
        "agent/issue-42",
        worktree,
    )
    assert record is not None

    try:
        with (
            patch(
                "kew.cli.epic.run",
                side_effect=[
                    SimpleNamespace(returncode=0, stdout="agent/issue-42\n"),
                    SimpleNamespace(returncode=128, stdout=""),
                ],
            ),
            pytest.raises(ValueError, match="cannot inspect"),
        ):
            _validate_resume_worktree(record, cfg, store)
    finally:
        store.close()


def _run_all(tmp_path: Path, results: dict[str, TickResult]) -> Any:
    """Invoke `kew epic run --all` over `results` (epic name -> terminal tick)."""
    cfg = _config(tmp_path)

    def _advance(name: str, **_kw: Any) -> TickResult:
        return results[name]

    with (
        patch("kew.cli.load_config", return_value=cfg),
        patch("kew.cli.preflight_tools"),
        patch(
            "kew.run_store.SqliteRunStore.list_epic_refs",
            return_value=sorted(results),
        ),
        patch("kew.cli.advance", side_effect=_advance),
        patch("kew.cli._sleep"),
    ):
        return runner.invoke(epic_app, ["run", "--all"])


def test_run_all_aggregate_is_worst_repair_beats_awaiting(tmp_path: Path) -> None:
    """`--all` aggregate exit code is the worst per-epic code: one repair epic
    plus one awaiting-merge epic exits **1**."""
    invoked = _run_all(
        tmp_path,
        {
            "a": _tick_result(
                remaining=1,
                stuck=(
                    StuckNode(node_id="1", reason="failed-terminal", blast_radius=()),
                ),
                signal=TerminalSignal.STALLED,
            ),
            "b": _tick_result(
                remaining=1,
                waiting=(
                    StuckNode(
                        node_id="2",
                        reason="in_review — awaiting merge",
                        blast_radius=(),
                    ),
                ),
                signal=TerminalSignal.STALLED,
            ),
        },
    )
    assert invoked.exit_code == 1, invoked.output


def test_run_all_stalled_awaiting_merge_exits_1(tmp_path: Path) -> None:
    """`--all` with a STALLED epic whose nodes await merge exits **1**: the
    driver ran and an operator must act."""
    invoked = _run_all(
        tmp_path,
        {
            "a": _tick_result(
                remaining=1,
                waiting=(
                    StuckNode(
                        node_id="1",
                        reason="in_review — awaiting merge",
                        blast_radius=(),
                    ),
                ),
                signal=TerminalSignal.STALLED,
            ),
            "b": _tick_result(done=("2",), remaining=0, signal=TerminalSignal.COMPLETE),
        },
    )
    assert invoked.exit_code == 1, invoked.output


def test_run_all_all_complete_exits_0(tmp_path: Path) -> None:
    """`--all` with every epic COMPLETE exits **0**."""
    invoked = _run_all(
        tmp_path,
        {
            "a": _tick_result(done=("1",), remaining=0, signal=TerminalSignal.COMPLETE),
            "b": _tick_result(done=("2",), remaining=0, signal=TerminalSignal.COMPLETE),
        },
    )
    assert invoked.exit_code == 0, invoked.output


def test_run_all_prints_combined_per_epic_classification_summary(
    tmp_path: Path,
) -> None:
    """`--all` ends with ONE combined fleet summary naming every driven epic
    under its exit classification (complete / locked-out / stalled), so a
    mixed-outcome fleet is legible even when the aggregate exit is a repair
    stall — the COMPLETE and awaiting epics are still named, not hidden behind
    the worst-wins exit line."""
    invoked = _run_all(
        tmp_path,
        {
            "alpha": _tick_result(
                done=("1",), remaining=0, signal=TerminalSignal.COMPLETE
            ),
            "beta": _tick_result(
                remaining=1,
                waiting=(
                    StuckNode(
                        node_id="2",
                        reason="in_review — awaiting merge",
                        blast_radius=(),
                    ),
                ),
                signal=TerminalSignal.STALLED,
            ),
            "gamma": _tick_result(
                remaining=1,
                stuck=(
                    StuckNode(node_id="3", reason="failed-terminal", blast_radius=()),
                ),
                signal=TerminalSignal.STALLED,
            ),
        },
    )
    out = invoked.output
    assert "fleet summary" in out
    assert "3 epic(s)" in out
    assert "complete: ['alpha']" in out
    assert "stalled: ['beta', 'gamma']" in out
    # Worst-wins aggregate is still the repair stall.
    assert invoked.exit_code == 1, out


def test_run_all_fleet_summary_labels_locked_out_distinctly(tmp_path: Path) -> None:
    """An epic held by another live driver exits 0 like a complete one, as a
    single locked-out run does, but is labelled `locked-out` in the fleet
    summary — the operator sees it is driven elsewhere."""
    invoked = _run_all(
        tmp_path,
        {
            "held": _tick_result(remaining=1, locked_out=True),
            "done": _tick_result(
                done=("1",), remaining=0, signal=TerminalSignal.COMPLETE
            ),
        },
    )
    out = invoked.output
    assert "locked-out: ['held']" in out
    assert "complete: ['done']" in out
    assert "1 epic(s) COMPLETE; ['held'] driven elsewhere." in out
    assert "all 2 epic(s) COMPLETE" not in out
    assert invoked.exit_code == 0, out


def test_run_all_logs_discovered_epics_and_source(tmp_path: Path) -> None:
    """`--all` logs the discovered roster + discovery source so a missing epic
    is diagnosable from output alone."""
    invoked = _run_all(
        tmp_path,
        {
            "a": _tick_result(done=("1",), remaining=0, signal=TerminalSignal.COMPLETE),
            "b": _tick_result(done=("2",), remaining=0, signal=TerminalSignal.COMPLETE),
        },
    )
    out = invoked.output
    assert "2 epic(s) discovered" in out
    assert "source: local" in out
    assert "a, b" in out


def test_run_all_empty_names_names_source(tmp_path: Path) -> None:
    """`--all` with no known epics names the local store as the source so an
    operator knows where a planned epic should have registered."""
    invoked = _run_all(tmp_path, {})
    assert "no known epics" in invoked.output
    assert "source: local" in invoked.output


def _run_all_scoped(
    tmp_path: Path,
    results: dict[str, TickResult],
    trackers: dict[str, str | None],
) -> Any:
    """Invoke `kew epic run --all` with an explicit per-epic tracker mapping so
    tracker-scoping can be exercised without seeding item rows."""
    cfg = _config(tmp_path)

    def _advance(name: str, **_kw: Any) -> TickResult:
        return results[name]

    with (
        patch("kew.cli.load_config", return_value=cfg),
        patch("kew.cli.preflight_tools"),
        patch(
            "kew.run_store.SqliteRunStore.list_epic_refs",
            return_value=sorted(trackers),
        ),
        patch(
            "kew.run_store.SqliteRunStore.epic_trackers",
            return_value=trackers,
        ),
        patch("kew.cli.advance", side_effect=_advance),
        patch("kew.cli._sleep"),
    ):
        return runner.invoke(epic_app, ["run", "--all"])


def test_run_all_skips_other_tracker_epics_with_note(tmp_path: Path) -> None:
    """`--all` on a GitHub project skips a Linear epic (different tracker) with
    a one-line note and never drives it — driving it would KeyError here since
    only the GitHub epic has a tick result."""
    invoked = _run_all_scoped(
        tmp_path,
        {
            "gh-done": _tick_result(
                done=("1",), remaining=0, signal=TerminalSignal.COMPLETE
            )
        },
        {"gh-done": "github", "lin-epic": "linear"},
    )
    assert invoked.exit_code == 0, invoked.output
    assert "lin-epic" in invoked.output
    assert "(skipped: tracker=linear)" in invoked.output


def _archive(tmp_path: Path, *refs: str) -> None:
    """Record a real `epic_archived` event per ref in the ledger `--all` reads."""
    from kew.epic_archive import EPIC_ARCHIVED_EVENT
    from kew.run_store import SqliteRunStore

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        for ref in refs:
            store.append_audit_event(
                timestamp="2026-09-29T00:00:00+00:00",
                event=EPIC_ARCHIVED_EVENT,
                actor_type="human",
                actor_id="owner",
                payload={"epic_ref": ref, "reason": "retired"},
            )


def test_run_all_skips_archived_epics_with_a_note(tmp_path: Path) -> None:
    """`--all` never drives an epic an operator retired — driving it
    would KeyError here, since only the live epic has a tick result — and it
    says so, so a missing epic stays diagnosable from the output alone."""
    _archive(tmp_path, "retired")
    invoked = _run_all_scoped(
        tmp_path,
        {
            "live": _tick_result(
                done=("1",), remaining=0, signal=TerminalSignal.COMPLETE
            )
        },
        {"live": "github", "retired": "github"},
    )
    assert invoked.exit_code == 0, invoked.output
    assert "retired" in invoked.output
    assert "(skipped: archived)" in invoked.output


def test_run_all_with_every_epic_archived_drives_nothing(tmp_path: Path) -> None:
    """An all-archived roster is a deliberate empty, not a silent success with
    nothing said: name the count and the verb that reverses it."""
    _archive(tmp_path, "a", "b")
    invoked = _run_all_scoped(tmp_path, {}, {"a": "github", "b": "github"})
    assert invoked.exit_code == 0, invoked.output
    assert "kew epic unarchive" in invoked.output


def test_run_all_drives_an_unarchived_epic(tmp_path: Path) -> None:
    """Unarchive outranks the archive, so `--all` picks the epic back up."""
    from kew.epic_archive import EPIC_UNARCHIVED_EVENT
    from kew.run_store import SqliteRunStore

    _archive(tmp_path, "live")
    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        store.append_audit_event(
            timestamp="2026-09-30T00:00:00+00:00",
            event=EPIC_UNARCHIVED_EVENT,
            actor_type="human",
            actor_id="owner",
            payload={"epic_ref": "live"},
        )
    invoked = _run_all_scoped(
        tmp_path,
        {
            "live": _tick_result(
                done=("1",), remaining=0, signal=TerminalSignal.COMPLETE
            )
        },
        {"live": "github"},
    )
    assert invoked.exit_code == 0, invoked.output
    assert "(skipped: archived)" not in invoked.output


def test_run_all_honest_exit_excludes_skipped_epics(tmp_path: Path) -> None:
    """A complete GitHub epic exits **0** even though undriven Linear epics
    remain in the store — skipped epics contribute to neither STALLED
    classification nor the aggregate exit code."""
    invoked = _run_all_scoped(
        tmp_path,
        {
            "gh-done": _tick_result(
                done=("1",), remaining=0, signal=TerminalSignal.COMPLETE
            )
        },
        {"gh-done": "github", "lin-1": "linear", "lin-2": "linear"},
    )
    assert invoked.exit_code == 0, invoked.output
    assert "all 1 epic(s) COMPLETE" in invoked.output
    # The fleet summary names only the driven epic, not the skipped Linear ones.
    assert "lin-1" not in invoked.output.split("fleet summary")[-1]


def _seed_pre_recording_linear_epic(
    store: SqliteRunStore, *, name: str, issue_num: int, key: str
) -> None:
    """Seed one Linear-era epic whose only work-item id lives in a pre-v25
    reservation row (item_id NULL) + the run it points at (runs.item_id)."""
    store.register_epic(name)
    store.save(
        RunRecord(
            run_id=f"run-{key}",
            issue_num=0,
            branch=f"agent/{key}",
            status="success",
            exit_code=0,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            item_id=key,
        )
    )
    store._conn.execute(
        "INSERT INTO epic_reservations (issue_num, epic_ref, run_id, reserved_at)"
        " VALUES (?, ?, ?, ?)",
        (issue_num, name, f"run-{key}", datetime.now(UTC).isoformat()),
    )
    store._conn.commit()


def _seed_numeric_twin_linear_epic(
    store: SqliteRunStore, *, name: str, item_id: str
) -> None:
    """Seed a complete Linear epic whose only recorded work-item id is a NUMERIC
    GitHub-twin (a pre-SFD recording era). Shape inference reads a
    numeric id as a GitHub issue number, so WITHOUT the durable tracker this
    epic classifies ``github``, gets probed against GitHub labels, and
    false-STALLS. The driver recorded the active tracker (``linear``) at drive
    time — that is what must win."""
    store.register_epic(name)
    store.reserve_epic_node_item(name, item_id, f"run-{item_id}")
    store.record_epic_tracker(name, "linear")


def test_run_all_all_epics_other_tracker_exits_clean(tmp_path: Path) -> None:
    """`--all` where every discovered epic belongs to another tracker drives
    nothing and exits **0** — an all-Linear roster is not a GitHub stall.
    """
    invoked = _run_all_scoped(
        tmp_path,
        {},
        {"lin-1": "linear", "lin-2": "linear"},
    )
    assert invoked.exit_code == 0, invoked.output
    assert "(skipped: tracker=linear)" in invoked.output


# `kew epic retry`


def _seed_drive(db_path: Path, *, rotation: tuple[str, ...], age_s: float) -> None:
    """A `kew drive` holding the ledger's drive lock, sleeping between ticks
    with no per-epic driver lock, whose last heartbeat is ``age_s`` old."""
    store = SqliteRunStore(str(db_path))
    lease = acquire_drive(store)
    assert isinstance(lease, DriveLease)
    beat = DriveHeartbeat(
        token=lease.holder.token,
        pid=lease.holder.pid,
        host=lease.holder.host,
        at=datetime.now(UTC) - timedelta(seconds=age_s),
        every_s=10.0,
        stage="sleeping",
        rotation=rotation,
    )
    store.set_meta(DRIVE_HEARTBEAT_KEY, beat.encode())
    store.close()


def _retry_under_drive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rotation: tuple[str, ...],
    age_s: float,
) -> Any:
    """Run `kew epic retry` from a project whose kew.toml points the ledger at
    *tmp_path*. A stub `gh` on PATH satisfies the tool preflight; the label
    call it would make is faked."""
    (tmp_path / ".git").mkdir(exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "{REPO}"\n\n[logging]\ndir = "{tmp_path}"\n'
    )
    monkeypatch.chdir(tmp_path)
    _seed_failed_reservation(tmp_path / "dispatch.db")
    _seed_drive(tmp_path / "dispatch.db", rotation=rotation, age_s=age_s)
    with (
        # Preflight registers the stub; put the real tool paths back after.
        patch.dict("kew.subprocess_utils.TOOL_PATHS"),
        patch("kew.labels.run") as run_mock,
    ):
        run_mock.return_value = MagicMock(returncode=0, stdout="", stderr="")
        return runner.invoke(epic_app, ["retry", EPIC, "42"])


def test_retry_under_a_live_drive_that_rotates_the_epic_names_no_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sleeping `kew drive` holds no per-epic lock between ticks; the retry
    must say the drive picks the item up, never send the operator to start a
    second driver beside it."""
    invoked = _retry_under_drive(
        tmp_path, monkeypatch, rotation=("other", EPIC), age_s=5
    )

    assert invoked.exit_code == 0, invoked.output
    assert "relaunch required" not in invoked.output
    assert "kew epic run" not in invoked.output
    assert "next tick" in invoked.output
    store = SqliteRunStore(str(tmp_path / "dispatch.db"))
    retries = store.list_epic_retries(EPIC)
    store.close()
    assert [r.issue_num for r in retries] == [42]


@pytest.mark.parametrize(
    ("rotation", "age_s"),
    [
        pytest.param(("other",), 5, id="epic-outside-the-rotation"),
        pytest.param((EPIC,), 3600, id="drive-heartbeat-stalled"),
    ],
)
def test_retry_under_a_drive_that_does_not_drive_the_epic_still_relaunches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rotation: tuple[str, ...],
    age_s: float,
) -> None:
    invoked = _retry_under_drive(tmp_path, monkeypatch, rotation=rotation, age_s=age_s)

    assert invoked.exit_code == 1, invoked.output
    assert f"no live driver — relaunch required: kew epic run {EPIC}" in invoked.output


def _seed_failed_reservation(db_path: Path) -> None:
    store = SqliteRunStore(str(db_path))
    store.reserve_epic_node(EPIC, 42, "run-fail-1")
    store.save(
        RunRecord(
            run_id="run-fail-1",
            issue_num=42,
            branch="agent/issue-42",
            status="failure",
            exit_code=1,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
    )
    store.close()


def test_retry_non_int_node_exits_2() -> None:
    invoked = runner.invoke(epic_app, ["retry", EPIC, "not-a-number"])
    assert invoked.exit_code == 2


# enriched `kew epic status` — read-only


def _linkage_summary() -> TickSummary:
    return TickSummary(
        counts={"todo": 1},
        frontier=("1",),
        in_flight=(),
        held=(),
        failed=(),
        cancelled=(),
        stuck=(),
        done=(),
        remaining=1,
        signal=TerminalSignal.PROGRESSING,
    )


def _invoke_status(tmp_path: Path, *, native_fields: bool) -> Any:
    cfg = _config(tmp_path)

    node = {
        "number": 1,
        "title": "t1",
        "url": "https://github.com/o/r/issues/1",
        "state": "OPEN",
        "stateReason": None,
        "body": "",
        "repository": {"nameWithOwner": REPO},
        "labels": {"nodes": []},
        "blockedBy": {"nodes": []},
        "closedByPullRequestsReferences": {"nodes": []},
        "parent": None,
        "subIssues": {"totalCount": 0},
    }

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if cmd[:3] == ["gh", "issue", "list"]:
            issue = dict(node)
            issue["labels"] = []
            return SimpleNamespace(returncode=0, stdout=json.dumps([issue]), stderr="")
        query = next((arg[6:] for arg in cmd if arg.startswith("query=")), "")
        if "blockedBy(first: 1)" in query:
            if native_fields:
                payload = {
                    "data": {
                        "repository": {
                            "issue": {
                                "blockedBy": {"totalCount": 0},
                                "subIssues": {"totalCount": 0},
                            }
                        }
                    }
                }
            else:
                payload = {
                    "errors": [
                        {"message": ("Field 'subIssues' doesn't exist on type 'Issue'")}
                    ]
                }
        elif "subIssues(first: 100" in query:
            payload = {
                "data": {
                    "repository": {
                        "issue": {
                            "subIssues": {
                                "nodes": [node],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            }
        else:
            parent = dict(node)
            parent["number"] = 7
            parent["subIssues"] = {"totalCount": 1}
            payload = {
                "data": {
                    "repository": {
                        "issues": {
                            "nodes": [parent],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            }
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    source = GitHubNativeSource(repo=REPO, run=fake_run, probe_on_read=True)
    with (
        patch(
            "kew.cli._epic_driver_sources",
            return_value=(source, MagicMock(), None),
        ),
        patch("kew.cli.load_config", return_value=cfg),
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.summarize", return_value=_linkage_summary()),
    ):
        return runner.invoke(epic_app, ["status", EPIC])


def test_status_names_the_native_linkage_key_it_read(tmp_path: Path) -> None:
    """`epic status` says which key the epic was read from."""
    invoked = _invoke_status(tmp_path, native_fields=True)
    assert invoked.exit_code == 0, invoked.output
    assert "[dispatch] Linkage: sub-issues of #7" in invoked.output


def test_status_says_why_it_fell_back_to_the_label_and_marker(
    tmp_path: Path,
) -> None:
    """A fallback that printed nothing would look like a repo with no epics."""
    invoked = _invoke_status(tmp_path, native_fields=False)
    assert invoked.exit_code == 0, invoked.output
    assert "[dispatch] Linkage: label epic:dag-1" in invoked.output
    assert "does not expose subIssues" in invoked.output


def test_blast_radius_str_renders_ids_via_item_ref() -> None:
    """Status-printer blast radii route ids through item_ref: GitHub numbers get
    ``#N``, Linear ids stay bare."""
    from kew.cli import _blast_radius_str

    assert _blast_radius_str(("1", "2")) == "[#1, #2]"
    assert _blast_radius_str(("SFD-133", "SFD-134")) == "[SFD-133, SFD-134]"
    assert _blast_radius_str(()) == "[]"


@pytest.fixture(autouse=True)
def _isolate_tool_paths(monkeypatch: pytest.MonkeyPatch) -> Any:
    from kew import subprocess_utils

    saved = subprocess_utils.TOOL_PATHS.copy()
    monkeypatch.setattr("kew.cli._preflight_runner", lambda _config: None)
    yield
    subprocess_utils.TOOL_PATHS.clear()
    subprocess_utils.TOOL_PATHS.update(saved)


# The CLI must construct a REAL reviewer launcher when the governed
# adversarial-review stage is on: the production-wiring tests inject their OWN
# launcher into advance(), so ONLY this test fails if the CLI construction is removed.
def _review_seams_passed_by_advance_epic(
    tmp_path: Path, *, adversarial: bool
) -> dict[str, Any]:
    from kew.cli import epic as _epic

    cfg = _config(tmp_path)
    cfg.review.adversarial = adversarial
    captured: dict[str, Any] = {}

    def _fake_advance(_name: str, **kwargs: Any) -> TickResult:
        captured["reviewer_launcher"] = kwargs.get("reviewer_launcher")
        captured["remediator"] = kwargs.get("remediator")
        return _tick_result()

    with (
        SqliteRunStore(str(tmp_path / "dispatch.db")) as store,
        patch.object(_epic._c, "advance", _fake_advance),
    ):
        _epic._advance_epic(
            "epic/x",
            config=cfg,
            store=store,
            deps=MagicMock(),
            facts=MagicMock(),
            repo=REPO,
            max_parallel=1,
            approvers=[],
            interval=0,
        )
    return captured


def _launcher_passed_by_advance_epic(tmp_path: Path, *, adversarial: bool) -> Any:
    return _review_seams_passed_by_advance_epic(tmp_path, adversarial=adversarial)[
        "reviewer_launcher"
    ]


def test_advance_epic_wires_a_real_launcher_when_adversarial_enabled(
    tmp_path: Path,
) -> None:
    launcher = _launcher_passed_by_advance_epic(tmp_path, adversarial=True)
    assert launcher is not None  # production path gets a live launcher, not None
    assert callable(launcher)


def test_advance_epic_passes_no_launcher_when_review_disabled(
    tmp_path: Path,
) -> None:
    assert _launcher_passed_by_advance_epic(tmp_path, adversarial=False) is None


def test_advance_epic_wires_a_real_remediator_when_adversarial_enabled(
    tmp_path: Path,
) -> None:
    """With the governed stage on, the CLI must pass a live remediator so a
    NEEDS_CHANGES node dispatches remediation instead of stalling in remediating
    forever. Guards against reverting the epic.py wiring back to ``None``."""
    remediator = _review_seams_passed_by_advance_epic(tmp_path, adversarial=True)[
        "remediator"
    ]
    assert remediator is not None
    assert callable(remediator)


def test_advance_epic_passes_no_remediator_when_review_disabled(
    tmp_path: Path,
) -> None:
    assert (
        _review_seams_passed_by_advance_epic(tmp_path, adversarial=False)["remediator"]
        is None
    )


# No shadow dispatch.db at CWD after an epic tick


# --- Linear zero-change outcomes ---------------------------


@pytest.mark.policy
def test_the_linear_dispatch_child_wires_no_no_change_callback() -> None:
    """The legacy hook commented "no code changes required" on the item and
    closed it. It is gone: the zero-change outcome is a durable local
    candidate, and nothing reaches Linear until a person authorizes it.

    Read off the syntax tree: the child must not name the hook in code, and the
    dispatch it calls must not accept one.
    """
    import inspect

    from kew.cli import epic as epic_cli
    from kew.dispatch_core import execute_dispatch

    assert not hasattr(epic_cli, "_close_linear_no_changes")
    child = source_ast.definition(epic_cli, "_dispatch_linear_node")
    assert "on_complete_no_changes" not in source_ast.identifiers(child)
    assert (
        "on_complete_no_changes" not in inspect.signature(execute_dispatch).parameters
    )


# `kew epic watch` — one operator-attention event stream


def _watch_summary(**overrides: Any) -> TickSummary:
    base: dict[str, Any] = dict(
        counts={},
        frontier=(),
        in_flight=(),
        held=(),
        failed=(),
        cancelled=(),
        stuck=(),
        done=(),
        remaining=1,
        signal=TerminalSignal.STALLED,
        waiting=(),
    )
    base.update(overrides)
    return TickSummary(**base)


def _invoke_watch(
    tmp_path: Path,
    summaries: list[TickSummary],
    *args: str,
    sleeps: list[Any] | None = None,
) -> Any:
    """Drive `kew epic watch` over scripted summaries.

    `sleeps` scripts the patched inter-poll sleep, which is how a test ends a
    `--follow` watch that no longer exits on its first event: the last entry
    raises `KeyboardInterrupt`, standing in for the operator's Ctrl-C.
    """
    cfg = _config(tmp_path)
    graph = Graph([Node(id="1", title="t1", status=NodeStatus.TODO, epic_ref=EPIC)], [])
    with (
        patch("kew.cli._load_epic_graph", return_value=graph),
        patch("kew.cli.load_config", return_value=cfg),
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.summarize", side_effect=summaries),
        patch("kew.cli.advance") as advance_mock,
        patch("kew.cli._sleep", side_effect=sleeps) as sleep_mock,
    ):
        invoked = runner.invoke(epic_app, ["watch", EPIC, *args])
    advance_mock.assert_not_called()
    invoked.sleep_mock = sleep_mock  # type: ignore[attr-defined]
    return invoked


def test_watch_json_emits_one_event_per_waiting_item(tmp_path: Path) -> None:
    """The five scattered stalls become one stream: one JSON object per line,
    each naming the item and the action."""
    summary = _watch_summary(
        held=("2", "3"),
        waiting=(
            StuckNode("1", "in_review — awaiting merge (PR #7)", ()),
            StuckNode("2", "review_budget: pool spent", ()),
            StuckNode("3", "ci_pending", ()),
        ),
    )
    invoked = _invoke_watch(tmp_path, [summary], "--json")

    assert invoked.exit_code == 1, invoked.output
    events = [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]
    assert [e["kind"] for e in events] == ["merge_ready", "budget_exhausted"]
    assert [e["item"] for e in events] == ["1", "2"]
    assert all(e["action"] and e["epic"] == EPIC for e in events)


def test_watch_exits_zero_and_says_so_when_nobody_is_waited_on(
    tmp_path: Path,
) -> None:
    """An empty stream must SAY it is empty, never print nothing."""
    summary = _watch_summary(signal=TerminalSignal.PROGRESSING)
    invoked = _invoke_watch(tmp_path, [summary])

    assert invoked.exit_code == 0, invoked.output
    assert "nothing is waiting on a person" in invoked.output


def test_watch_reports_a_complete_epic_as_one_event(tmp_path: Path) -> None:
    summary = _watch_summary(signal=TerminalSignal.COMPLETE, remaining=0)
    invoked = _invoke_watch(tmp_path, [summary], "--json")

    assert invoked.exit_code == 1, invoked.output
    events = [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]
    assert [e["kind"] for e in events] == ["epic_complete"]
    assert events[0]["item"] == EPIC


def test_watch_follow_keeps_running_after_the_event_it_emits(tmp_path: Path) -> None:
    """`--follow` polls on past the event."""
    quiet = _watch_summary(signal=TerminalSignal.PROGRESSING)
    holding = _watch_summary(
        held=("1",),
        waiting=(StuckNode("1", "sandbox_containment: no image mapped", ()),),
    )
    invoked = _invoke_watch(
        tmp_path,
        [quiet, holding, quiet],
        "--json",
        "--follow",
        sleeps=[None, None, KeyboardInterrupt()],
    )

    assert invoked.exit_code == 1, invoked.output
    events = [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]
    assert [e["kind"] for e in events] == ["sandbox_refused"]
    assert invoked.sleep_mock.call_count == 3
    assert invoked.sleep_mock.call_args_list[0].args == (30.0,)


def test_watch_follow_emits_each_state_once_and_a_new_head_again(
    tmp_path: Path,
) -> None:
    """One process emits the unchanged state once, and the new head as its own
    event."""
    reason = "in_review — awaiting merge (PR #2177)"

    def ready_at(head: str) -> TickSummary:
        return _watch_summary(
            waiting=(StuckNode("77", reason, ()),),
            identity={"77": f"head:{head} round:1"},
        )

    invoked = _invoke_watch(
        tmp_path,
        [ready_at("c0404f4d"), ready_at("c0404f4d"), ready_at("7a40744b")],
        "--json",
        "--follow",
        sleeps=[None, None, KeyboardInterrupt()],
    )

    assert invoked.exit_code == 1, invoked.output
    events = [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]
    assert [e["kind"] for e in events] == ["merge_ready", "merge_ready"]
    assert [e["identity"] for e in events] == [
        "head:c0404f4d round:1",
        "head:7a40744b round:1",
    ]


def test_watch_follow_re_emits_a_state_that_cleared_and_came_back(
    tmp_path: Path,
) -> None:
    """A recurrence is a second thing for a person. `sandbox_containment` carries
    no identity, so an accumulating memory of every state ever seen silenced the
    refusal that came back after the operator unheld the node — for the whole
    life of the watch."""
    refused = _watch_summary(
        held=("1",),
        waiting=(StuckNode("1", "sandbox_containment: no image mapped", ()),),
    )
    quiet = _watch_summary(signal=TerminalSignal.PROGRESSING)

    invoked = _invoke_watch(
        tmp_path,
        [refused, quiet, refused],
        "--json",
        "--follow",
        sleeps=[None, None, KeyboardInterrupt()],
    )

    assert invoked.exit_code == 1, invoked.output
    events = [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]
    assert [e["kind"] for e in events] == ["sandbox_refused", "sandbox_refused"]
    assert [e["identity"] for e in events] == ["", ""]


def test_watch_follow_says_nothing_is_waiting_once_not_every_poll(
    tmp_path: Path,
) -> None:
    """The empty-stream line is operator feedback that the watch is live, not a
    per-interval refrain that would bury the events it exists to show."""
    quiet = _watch_summary(signal=TerminalSignal.PROGRESSING)
    invoked = _invoke_watch(
        tmp_path, [quiet, quiet], "--follow", sleeps=[None, KeyboardInterrupt()]
    )

    assert invoked.exit_code == 0, invoked.output
    assert invoked.output.count("nothing is waiting on a person") == 1


def test_watch_follow_says_why_it_gave_up_at_the_timeout(tmp_path: Path) -> None:
    """A timed-out watch names the timeout rather than exiting clean-silent."""
    quiet = _watch_summary(signal=TerminalSignal.PROGRESSING)
    invoked = _invoke_watch(
        tmp_path, [quiet], "--follow", "--timeout", "0.0001", "--interval", "0"
    )

    assert invoked.exit_code == 0, invoked.output
    assert "no operator-attention event within" in invoked.output


def test_watch_reports_an_aged_out_stall_instead_of_exiting_clean(
    tmp_path: Path,
) -> None:
    """A stall clock that expires moves the row from `waiting` into `stuck`
    (`review-stalled`, `ci-stalled`, an aged hold). The epic is *more* stuck
    than before, so `watch` must not answer "nothing is waiting on a person"
    with exit 0.
    """
    summary = _watch_summary(
        stuck=(
            StuckNode("1", "review-stalled", ()),
            StuckNode("2", "sandbox_containment: no image mapped", ()),
        ),
    )
    invoked = _invoke_watch(tmp_path, [summary], "--json")

    assert invoked.exit_code == 1, invoked.output
    events = [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]
    assert [e["kind"] for e in events] == ["merge_ready", "sandbox_refused"]
    assert [e["item"] for e in events] == ["1", "2"]


def test_watch_never_dispatches_or_merges(tmp_path: Path) -> None:
    """`watch` is a read, exactly like `status` — it shares the same reader."""
    summary = _watch_summary(held=("1",), waiting=(StuckNode("1", "review_crash", ()),))
    invoked = _invoke_watch(tmp_path, [summary])

    assert invoked.exit_code == 1, invoked.output
    assert "held 1" in invoked.output
    assert "kew epic unhold" in invoked.output


# `kew epic watch --follow` — memory that survives a restart

WATCH_MERGE_REASON = "in_review — awaiting merge (PR #2177)"


def _ready_at(identity: str) -> TickSummary:
    """A merge-ready node whose state identity is `identity`."""
    return _watch_summary(
        waiting=(StuckNode("77", WATCH_MERGE_REASON, ()),),
        identity={"77": identity},
    )


def _follow_once(tmp_path: Path, summary: TickSummary, *args: str) -> Any:
    """One `--follow` process that polls once and takes the operator's Ctrl-C."""
    return _invoke_watch(
        tmp_path, [summary], "--json", "--follow", *args, sleeps=[KeyboardInterrupt()]
    )


def _watch_events(invoked: Any) -> list[dict[str, Any]]:
    return [json.loads(line) for line in invoked.stdout.splitlines() if line.strip()]


@pytest.mark.parametrize("changed", ["head:7a40744b round:1", "head:c0404f4d round:2"])
def test_watch_follow_remembers_emitted_identities_across_restarts(
    tmp_path: Path, changed: str
) -> None:
    """`--follow` records the identity it emitted per item under the epic's
    state directory: the same state on the next process is silent, a new head
    or round is a new event."""
    first = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))
    again = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))
    moved = _follow_once(tmp_path, _ready_at(changed))

    assert [e["identity"] for e in _watch_events(first)] == ["head:c0404f4d round:1"]
    assert first.exit_code == 1, first.output
    assert _watch_events(again) == []
    assert again.exit_code == 0, again.output
    assert [e["identity"] for e in _watch_events(moved)] == [changed]
    assert moved.exit_code == 1, moved.output


def test_watch_follow_says_it_is_watching_states_it_already_reported(
    tmp_path: Path,
) -> None:
    """A restart into a fully-remembered epic prints no event — so it must say
    WHY it is quiet, or an operator reads a live watch as a broken one."""
    _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))
    again = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert "1 open state already reported" in again.output
    assert "nothing is waiting on a person" not in again.output


def test_watch_follow_forgets_a_cleared_state_so_its_return_is_a_new_event(
    tmp_path: Path,
) -> None:
    """The in-process rule holds across restarts: a state that CLEARS and later
    RECURS is a second thing for a person, and a `sandbox_containment` refusal
    carries no identity to tell the two apart."""
    refused = _watch_summary(
        held=("1",),
        waiting=(StuckNode("1", "sandbox_containment: no image mapped", ()),),
    )
    quiet = _watch_summary(signal=TerminalSignal.PROGRESSING)

    _follow_once(tmp_path, refused)
    cleared = _follow_once(tmp_path, quiet)
    returned = _follow_once(tmp_path, refused)

    assert cleared.exit_code == 0, cleared.output
    assert [e["kind"] for e in _watch_events(returned)] == ["sandbox_refused"]
    assert returned.exit_code == 1, returned.output


def test_watch_follow_replay_emits_every_open_state_again(tmp_path: Path) -> None:
    """`--replay` is the escape hatch from the memory: every open state once,
    exactly as a watch with no memory behaved."""
    _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))
    replayed = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"), "--replay")
    after = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert [e["identity"] for e in _watch_events(replayed)] == ["head:c0404f4d round:1"]
    assert replayed.exit_code == 1, replayed.output
    # A replay still records what it said: the next plain watch is quiet again.
    assert _watch_events(after) == []
    assert after.exit_code == 0, after.output


def test_watch_snapshot_neither_reads_nor_writes_the_follow_memory(
    tmp_path: Path,
) -> None:
    """A snapshot `kew epic watch` is a probe an operator (or a cron) reads on
    every run — the memory is `--follow`'s, so a snapshot never goes silent and
    never silences the follow that comes after it."""
    snapshot = _invoke_watch(tmp_path, [_ready_at("head:c0404f4d round:1")], "--json")
    again = _invoke_watch(tmp_path, [_ready_at("head:c0404f4d round:1")], "--json")
    followed = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert len(_watch_events(snapshot)) == 1
    assert len(_watch_events(again)) == 1
    assert len(_watch_events(followed)) == 1


def test_watch_follow_replays_an_unreadable_memory_and_says_so(
    tmp_path: Path,
) -> None:
    """A corrupt state file must not crash the watch or silence an open state:
    it is read as NO memory, out loud."""
    _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))
    path = watch_memory_path(_config(tmp_path), EPIC)
    path.write_text("{not json", encoding="utf-8")

    invoked = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert invoked.exit_code == 1, invoked.output
    assert len(_watch_events(invoked)) == 1
    assert "unreadable watch memory" in invoked.output


def _write_memory(tmp_path: Path, document: Any) -> Path:
    """Put `document` where the next `--follow` watch will read its memory."""
    path = watch_memory_path(_config(tmp_path), EPIC)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("document", "said"),
    [
        (
            {"version": MEMORY_VERSION + 1, "epic": EPIC, "items": {}},
            "memory version",
        ),
        (
            {"version": MEMORY_VERSION, "epic": "another-epic", "items": {}},
            "belongs to epic",
        ),
        (
            {"version": MEMORY_VERSION, "epic": EPIC, "items": ["77"]},
            "records are missing or not a table",
        ),
        (["not", "a", "document"], "not a memory document"),
        # A file holding JSON `null` parsed to None, which read as "absent" —
        # so it replayed every open state with nothing on stderr to say why.
        (None, "not a memory document"),
    ],
)
def test_watch_follow_says_why_it_rejected_the_memory_it_replays(
    tmp_path: Path, document: Any, said: str
) -> None:
    _write_memory(tmp_path, document)

    invoked = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert len(_watch_events(invoked)) == 1
    assert invoked.exit_code == 1, invoked.output
    assert "ignoring the watch memory" in invoked.output
    assert said in invoked.output


def test_watch_follow_says_which_memory_records_it_could_not_read(
    tmp_path: Path,
) -> None:
    """A record missing a field replays its own item — out loud, or that item's
    open state repeats on every restart with nothing to explain it."""
    _write_memory(
        tmp_path,
        {
            "version": MEMORY_VERSION,
            "epic": EPIC,
            "items": {"77": {"kind": "merge_ready"}},
        },
    )

    invoked = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert len(_watch_events(invoked)) == 1
    assert invoked.exit_code == 1, invoked.output
    assert "1 unreadable watch memory record" in invoked.output


def test_watch_follow_reads_a_whole_memory_without_a_word(tmp_path: Path) -> None:
    """The loud paths must stay rare: a memory this watch CAN read is silent
    about itself, or every quiet restart carries a warning an operator learns to
    ignore."""
    _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    again = _follow_once(tmp_path, _ready_at("head:c0404f4d round:1"))

    assert _watch_events(again) == []
    assert "watch memory" not in again.output


@pytest.mark.parametrize("lock_path", [None, "epic-driver.lock", "epic-watch.json"])
def test_watch_memory_lives_beside_the_epic_lock_and_is_never_the_lock(
    tmp_path: Path, lock_path: str | None
) -> None:
    """One per-epic state directory: the memory sits next to the epic's driver
    lock and is keyed by the same per-epic filename, so two epics never share a
    memory — and it is never the lock FILE. A fixed `epic-watch-<slug>.json`
    made `[epic] lock_path = ".../epic-watch.json"` name the very same path, and
    every poll's `os.replace` then swapped the held lock's directory entry out
    from under a live driver."""
    config = _config(tmp_path)
    if lock_path is not None:
        config.epic.lock_path = str(tmp_path / lock_path)
    lock = _epic_lock_path(config, EPIC)
    path = watch_memory_path(config, EPIC)

    assert path.parent == lock.parent
    assert path != lock
    assert path.name.startswith(lock.name)
    assert watch_memory_path(config, "other") != path


def test_tick_log_names_priority_and_blast_for_each_dispatched_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dispatched line says why the frontier chose what it did."""
    from kew.cli import epic as epic_cmds

    lines: list[str] = []
    monkeypatch.setattr(epic_cmds, "_log", lines.append)
    result = TickResult(
        dispatched=("2540", "2570"),
        merged=(),
        held=(),
        in_flight=(),
        failed=(),
        cancelled=(),
        stuck=(),
        done=(),
        remaining=2,
        signal=TerminalSignal.PROGRESSING,
        dispatch_ranks=(
            FrontierRank(node_id="2570", priority=1, blast=0),
            FrontierRank(node_id="2540", priority=2, blast=2),
        ),
    )

    epic_cmds._print_tick_categories(result)

    assert lines == [
        "  dispatched: ['2540', '2570'] (#2570 p1, blast 0; #2540 p2, blast 2)"
    ]
