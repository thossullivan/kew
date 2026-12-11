"""Scripted-timeline tests for the tick orchestrator `advance()`.

Every seam is a fake except the run-store (a real `SqliteRunStore` on a tmp
db) and `remote_branch_exists`, which is monkeypatched
to avoid a real `git ls-remote` network call.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from support import driver_fakes as _fx
from support.checkout_generations import (
    fixture_checkout_generation,
    fixture_claim_evidence,
)
from support.driver_fakes import (
    EPIC,
    NOW,
    REPO,
    FakeFactsReader,
    FakeSink,
    FakeSource,
    _advance,
    _config,
    _facts,
    _node,
)
from support.pr_batch import is_pr_batch, pr_batch_result

from kew.audit_chain import verify_chain
from kew.config import (
    DispatchConfig,
    EpicConfig,
    HumanReviewConfig,
    ParallelConfig,
)
from kew.graph.adapters.linear_facts import LinearFactsReader
from kew.graph.build import build_graph
from kew.graph.domain import Edge, NodeStatus
from kew.graph.driver.attention import AttentionKind, attention_events
from kew.graph.driver.facts import GitHubFactsReader, NodeFacts
from kew.graph.driver.lock import single_driver_lock
from kew.graph.driver.merge import (
    CI_PENDING_VERDICT_PREFIX,
    MERGEABILITY_UNKNOWN_REASON,
    MergeVerdict,
)
from kew.graph.driver.merge_queue import MERGE_VERIFY_NO_BRANCH
from kew.graph.driver.overlay import DriverStatus, overlay_status
from kew.graph.driver.result import TerminalSignal
from kew.graph.driver.tick import (
    EmptyEpicGraphError,
    _awaiting_publication_reason,
    _classify_verdicts,
    _pending_implementation_owners,
    _PreexistingWorktreeRefusal,
    _publication_identity,
    _register_preexisting_dirty_worktree,
    _repair_closes_markers,
    _review_live,
    advance,
    summarize,
)
from kew.ids import branch_slug
from kew.no_change import (
    ALREADY_SATISFIED_CONTRACT_VERSION,
    CLOSE_IF_HOST_VERIFIED,
    COMPLETED,
    EFFECT_ACKED,
    EFFECT_INTENT,
    AlreadySatisfiedContract,
    NamedCheck,
    NoChangeEvidence,
    NoChangeIntent,
)
from kew.publication_job import (
    REVIEW_REMOTE_AVAILABLE,
    RemoteReviewObservation,
    ReviewObligation,
    unavailable_review_observation,
)
from kew.run_store import (
    ADVERSARIAL_REVIEW_RUN_KIND,
    CI_FIX_RUN_KIND,
    EpicHold,
    RunRecord,
    SqliteRunStore,
)
from kew.service.verbs import epic_retry

# Re-exported by assignment (not `from x import y`) so ruff's F811 doesn't
# mistake the pytest-fixture-as-parameter pattern for a real redefinition.
store = _fx.store
_no_real_git = _fx._no_real_git
_isolate_tool_paths = _fx._isolate_tool_paths


class _BodyRepairFacts:
    def __init__(self, body: str | None) -> None:
        self.body = body
        self.calls: list[list[str]] = []

    def run(self, command: list[str], **_kwargs: Any) -> Any:
        self.calls.append(command)
        if command[3] == "GET":
            return type(
                "Result",
                (),
                {"returncode": 0, "stdout": json.dumps({"body": self.body})},
            )()
        self.body = command[-1].removeprefix("body=")
        return type("Result", (), {"returncode": 0, "stdout": ""})()


def test_an_unreadable_pr_body_says_why(caplog: pytest.LogCaptureFixture) -> None:
    # The None return is "not observable"; it must not be a silent default.
    from kew.graph.driver.tick import _read_pr_body

    def boom(cmd: list[str], **kwargs: object) -> None:
        raise OSError("gh vanished")

    with caplog.at_level("WARNING"):
        assert _read_pr_body("o/r", 7, boom) is None
        assert _read_pr_body("o/r", 8, lambda *a, **k: _NoBody()) is None
    messages = [r.getMessage() for r in caplog.records]
    assert any("PR #7 body unreadable: gh vanished" in m for m in messages)
    assert any("PR #8 body missing" in m for m in messages)


class _NoBody:
    returncode = 0
    stdout = "{}"


def test_tick_repairs_a_missing_marker_once(caplog: pytest.LogCaptureFixture) -> None:
    facts = _BodyRepairFacts("Details")
    node_facts = {
        "42": NodeFacts(
            issue_num=42,
            state="OPEN",
            state_reason=None,
            labels=frozenset(),
            pr_number=7,
            pr_url="https://github.com/o/r/pull/7",
            review_decision=None,
            merge_state_status=None,
            head_oid="head",
            pr_pushed_at=None,
            pr_state="OPEN",
            pr_link_source="ledger",
            pr_has_closing_ref=False,
        )
    }

    _repair_closes_markers(node_facts, facts=facts, repo="o/r")

    assert facts.body == "Details\n\nCloses #42"
    assert len(facts.calls) == 2
    assert "#42: PR #7 lacked a closing keyword; re-appended" in caplog.text


def test_tick_repairs_a_null_body() -> None:
    facts = _BodyRepairFacts(None)
    node_facts = {
        "42": NodeFacts(
            issue_num=42,
            state="OPEN",
            state_reason=None,
            labels=frozenset(),
            pr_number=7,
            pr_url="https://github.com/o/r/pull/7",
            review_decision=None,
            merge_state_status=None,
            head_oid="head",
            pr_pushed_at=None,
            pr_state="OPEN",
            pr_link_source="ledger",
            pr_has_closing_ref=False,
        )
    }

    _repair_closes_markers(node_facts, facts=facts, repo="o/r")

    assert facts.body == "\n\nCloses #42"


@pytest.mark.parametrize(
    ("source", "body"),
    [("closing-ref", "Details"), ("ledger", "Details\n\n<!-- kew:no-autoclose -->")],
)
def test_tick_does_not_repair_hand_made_or_opted_out_prs(
    source: str, body: str
) -> None:
    facts = _BodyRepairFacts(body)
    node_facts = {
        "42": NodeFacts(
            issue_num=42,
            state="OPEN",
            state_reason=None,
            labels=frozenset(),
            pr_number=7,
            pr_url="https://github.com/o/r/pull/7",
            review_decision=None,
            merge_state_status=None,
            head_oid="head",
            pr_pushed_at=None,
            pr_state="OPEN",
            pr_link_source=source,
            pr_has_closing_ref=False,
        )
    }

    _repair_closes_markers(node_facts, facts=facts, repo="o/r")

    expected_calls = 0 if source == "closing-ref" else 1
    assert len(facts.calls) == expected_calls
    assert facts.body == body


def test_tick_skips_body_read_when_closing_reference_is_present(
    caplog: pytest.LogCaptureFixture,
) -> None:
    facts = _BodyRepairFacts("Closes #42")
    node_facts = {
        "42": NodeFacts(
            issue_num=42,
            state="OPEN",
            state_reason=None,
            labels=frozenset(),
            pr_number=7,
            pr_url="https://github.com/o/r/pull/7",
            review_decision=None,
            merge_state_status=None,
            head_oid="head",
            pr_pushed_at=None,
            pr_state="OPEN",
            pr_link_source="ledger",
            pr_has_closing_ref=True,
        )
    }

    _repair_closes_markers(node_facts, facts=facts, repo="o/r")

    assert facts.calls == []
    assert "lacked a closing keyword" not in caplog.text


# 1. Full lifecycle across ticks


def test_full_lifecycle_root_dispatches_then_dependent_unblocks(
    tmp_path: Path, store: Any
) -> None:
    deps = FakeSource(
        nodes=[_node("1"), _node("2")],
        edges=[Edge("1", "2")],
    )
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN"),
            2: _facts(2, state="OPEN"),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result1 = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )
    assert result1.dispatched == ("1",)
    assert sink.calls == ["1"]
    assert result1.signal == TerminalSignal.PROGRESSING

    # `reserve_epic_node_item` stamps `reserved_at` with real wall-clock time,
    # but this scripted timeline pins every run row to the frozen `NOW`.
    # Pin the reservation into the same clock domain so the reconciler's fallback
    # filter (`started_at >= reserved_at`) admits the terminal `run-1` row.
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (NOW.isoformat(), "1"),
    )
    store._conn.commit()

    store.save(
        RunRecord(
            run_id="run-1",
            issue_num=1,
            branch="agent/issue-1",
            status="pending",
            exit_code=0,
            started_at=NOW,
        )
    )
    result2 = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )
    assert result2.dispatched == ()
    assert result2.in_flight == ("1",)
    assert sink.calls == ["1"]
    assert result2.signal == TerminalSignal.PROGRESSING

    store.save(
        RunRecord(
            run_id="run-1",
            issue_num=1,
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    facts.issue_facts_by_num[1] = _facts(1, state="CLOSED", state_reason="COMPLETED")
    result3 = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )
    assert result3.done == ("1",)
    assert result3.dispatched == ("2",)
    assert sink.calls == ["1", "2"]


# 2. Idempotency


def test_second_tick_with_no_external_change_is_a_no_op(
    tmp_path: Path, store: Any
) -> None:
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result1 = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )
    assert result1.dispatched == ("1",)
    assert sink.calls == ["1"]

    # No run row written, no facts change -- the atomic reservation alone
    # must block a second dispatch attempt.
    result2 = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )
    assert result2.dispatched == ()
    assert result2.merged == ()
    assert sink.calls == ["1"]


def test_observed_in_review_node_enters_adversarial_stage_without_round(
    tmp_path: Path, store: Any
) -> None:
    """A provider-observed review state enrolls work with no review bookkeeping."""
    config = _config()
    config.review.adversarial = True
    config.review.blocking = True
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: NodeFacts(
                issue_num=1,
                state="OPEN",
                state_reason=None,
                labels=frozenset(),
                pr_number=7,
                pr_url=None,
                review_decision="APPROVED",
                merge_state_status="CLEAN",
                head_oid="head1",
                pr_pushed_at=None,
            )
        }
    )
    result = _advance(
        deps=FakeSource(
            nodes=[_node("1", status=NodeStatus.IN_REVIEW)],
            edges=[],
        ),
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    assert result.waiting[0].reason == (
        "adversarial_review — fresh-context reviewer in flight"
    )


def test_unread_pr_preserves_ready_verdict_without_new_review_round(
    tmp_path: Path, store: Any
) -> None:
    config = _config()
    config.review.adversarial = True
    config.review.blocking = True
    store.record_review_round(
        EPIC,
        "1",
        head_sha="head1",
        verdict="READY",
        sidecar_digest="digest",
    )
    node_facts = NodeFacts(
        issue_num=1,
        state="OPEN",
        state_reason=None,
        labels=frozenset(),
        pr_number=77,
        pr_url="https://github.com/o/r/pull/77",
        review_decision=None,
        merge_state_status=None,
        head_oid=None,
        pr_pushed_at=None,
        pr_state="UNKNOWN",
        pr_link_source="ledger",
        pr_has_closing_ref=False,
    )
    facts = FakeFactsReader(issue_facts_by_num={1: node_facts})
    deps = FakeSource(nodes=[_node("1", status=NodeStatus.IN_REVIEW)], edges=[])
    graph = build_graph(deps, EPIC)

    summary = summarize(EPIC, graph, config=config, store=store, facts=facts, now=NOW)
    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    assert summary.counts == {"in_review": 1}
    assert store.review_round_count("1") == 1
    latest = store.latest_review_round("1")
    assert latest is not None
    assert latest.verdict == "READY"
    assert latest.head_sha == "head1"
    assert [(stuck.node_id, stuck.reason) for stuck in result.stuck] == [
        ("1", "pr-state-unknown")
    ]


def test_external_pr_reconciles_publication_and_continuation_before_overlay(
    tmp_path: Path, store: Any
) -> None:
    now = NOW
    store.save(
        RunRecord(
            run_id="run-publication",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="awaiting_publication",
            exit_code=0,
            started_at=now,
            finished_at=now,
            error_category="publication_unavailable",
        )
    )
    store.record_continuation(
        EPIC,
        "1",
        "run-publication",
        "agent/issue-1",
        tmp_path / "preserved",
        checkout_generation=fixture_checkout_generation(tmp_path / "preserved"),
    )

    def run(command: list[str], **_kwargs: Any) -> Any:
        prs: list[Any] = [
            {
                "number": 77,
                "url": "https://github.com/o/r/pull/77",
                "state": "OPEN",
                "headRefName": "agent/issue-1",
                "reviewDecision": None,
                "mergeStateStatus": "BLOCKED",
                "headRefOid": "abc",
                "commits": [],
                "latestReviews": [],
                "author": {"login": "agent"},
            }
        ]
        if is_pr_batch(command):
            return pr_batch_result(command, prs)
        if command[:3] == ["gh", "pr", "list"]:
            payload: Any = prs
        elif command[:3] == ["gh", "issue", "view"]:
            payload = {
                "number": 1,
                "state": "OPEN",
                "stateReason": None,
                "labels": [],
                "closedByPullRequestsReferences": [],
            }
        elif command[:4] == ["gh", "api", "--method", "GET"]:
            payload = {"body": "Closes #1"}
        else:
            raise AssertionError(f"unexpected command: {command}")
        return type("Result", (), {"returncode": 0, "stdout": json.dumps(payload)})()

    result = _advance(
        deps=FakeSource(nodes=[_node("1")], edges=[]),
        facts=GitHubFactsReader("o/r", store=store, run=run),
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert result.dispatched == ()
    assert result.waiting[0].reason == "in_review — awaiting merge (PR #77)"
    assert store.get("run-publication").status == "success"
    assert store.list_continuations(EPIC)[0].state == "terminal"


def test_keywordless_branch_link_writes_only_the_implementation_run(
    tmp_path: Path, store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[list[str]] = []
    issue = {
        "number": 1,
        "state": "OPEN",
        "stateReason": None,
        "labels": [],
        "closedByPullRequestsReferences": [],
    }
    pr = {
        "number": 77,
        "url": "https://github.com/o/r/pull/77",
        "state": "OPEN",
        "headRefName": "agent/issue-1",
        "reviewDecision": None,
        "mergeStateStatus": "BLOCKED",
        "headRefOid": "head1",
        "commits": [],
        "latestReviews": [],
        "author": {"login": "agent"},
    }

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            payload: Any = issue
        elif is_pr_batch(command):
            return pr_batch_result(command, [pr])
        elif command[:3] == ["gh", "pr", "list"]:
            payload = [pr]
        elif command[:3] == ["gh", "pr", "view"]:
            payload = pr
        elif command[:4] == ["gh", "api", "--method", "GET"]:
            payload = {"body": "Details"}
        elif command[:4] == ["gh", "api", "--method", "PATCH"]:
            payload = {}
        else:
            raise AssertionError(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    store.save(
        RunRecord(
            run_id="implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    store.save(
        RunRecord(
            run_id="reviewer",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW + timedelta(seconds=1),
            finished_at=NOW + timedelta(seconds=1),
            run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
        )
    )
    store.save(
        RunRecord(
            run_id="ci-fix",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="failure",
            exit_code=1,
            started_at=NOW + timedelta(seconds=2),
            finished_at=NOW + timedelta(seconds=2),
            run_kind=CI_FIX_RUN_KIND,
        )
    )
    reader = GitHubFactsReader("o/r", store=store, host="github.com", run=run)
    reader.prepare(["1"])
    observed = reader.issue_facts(1)

    assert observed.pr_number == 77
    assert observed.pr_link_source == "branch"
    assert observed.pr_state == "OPEN"
    assert (
        overlay_status(observed, [], reserved=False, held_reason=None)
        is DriverStatus.IN_REVIEW
    )

    result = _advance(
        deps=FakeSource(nodes=[_node("1")], edges=[]),
        facts=reader,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert result.dispatched == ()
    assert store.get("implementation").pr_url == pr["url"]
    assert store.get("reviewer").pr_url is None
    assert store.get("ci-fix").pr_url is None
    api_calls = [
        command
        for command in calls
        if command[:2] == ["gh", "api"] and not is_pr_batch(command)
    ]
    assert api_calls == [
        ["gh", "api", "--method", "GET", "repos/o/r/pulls/77"],
        [
            "gh",
            "api",
            "--method",
            "PATCH",
            "repos/o/r/pulls/77",
            "-f",
            "body=Details\n\nCloses #1",
        ],
    ]
    assert "#1: PR #77 lacked a closing keyword; re-appended" in caplog.text


def test_ci_fix_does_not_replace_awaiting_publication_reason(store: Any) -> None:
    store.save(
        RunRecord(
            run_id="implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="awaiting_publication",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
            error_category="implementation-publish-failed",
        )
    )
    store.save(
        RunRecord(
            run_id="ci-fix",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="failure",
            exit_code=1,
            started_at=NOW + timedelta(seconds=1),
            finished_at=NOW + timedelta(seconds=1),
            run_kind=CI_FIX_RUN_KIND,
        )
    )

    reason = _awaiting_publication_reason("1", store, None)

    assert "implementation-publish-failed" in reason
    assert "implementation" in reason


def test_pending_ci_fix_is_not_an_implementation_owner(store: Any) -> None:
    store.save(
        RunRecord(
            run_id="ci-fix",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="pending",
            exit_code=-1,
            started_at=NOW,
            run_kind=CI_FIX_RUN_KIND,
        )
    )

    owners = _pending_implementation_owners(
        store,
        _config(),
        item_id="1",
        expected_branch="agent/issue-1",
        liveness=lambda _run: True,
    )

    assert owners == []


@pytest.mark.parametrize(
    ("hold_reason", "expected_hold", "expected_stuck"),
    [
        ("ci_pending", None, {"1": "closed-unmerged: PR #77 closed without merging"}),
        ("review_pr_closed", "review_pr_closed", {"1": "closed-unmerged"}),
    ],
)
def test_closed_ledger_pr_reconciles_only_ci_pending(
    tmp_path: Path,
    store: Any,
    hold_reason: str,
    expected_hold: str | None,
    expected_stuck: dict[str, str],
) -> None:
    calls: list[list[str]] = []
    issue = {
        "number": 1,
        "state": "OPEN",
        "stateReason": None,
        "labels": [{"name": "pr-pending-review"}],
        "closedByPullRequestsReferences": [],
    }
    pr = {
        "number": 77,
        "url": "https://github.com/o/r/pull/77",
        "state": "CLOSED",
        "headRefName": "agent/issue-1",
        "reviewDecision": None,
        "mergeStateStatus": "CLEAN",
        "headRefOid": "head1",
        "commits": [],
        "latestReviews": [],
        "author": {"login": "agent"},
    }

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            payload: Any = issue
        elif is_pr_batch(command):
            return pr_batch_result(command, [pr])
        elif command[:3] == ["gh", "pr", "list"]:
            payload = [pr]
        elif command[:3] == ["gh", "pr", "view"]:
            payload = pr
        elif command[:3] == ["gh", "issue", "edit"]:
            payload = {}
        else:
            raise AssertionError(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    store.save(
        RunRecord(
            run_id="implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            pr_url=pr["url"],
        )
    )
    store.hold_epic_node(EPIC, 1, hold_reason)
    reader = GitHubFactsReader("o/r", store=store, host="github.com", run=run)

    result = _advance(
        deps=FakeSource(nodes=[_node("1")], edges=[]),
        facts=reader,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    holds = {hold.item_id: hold.reason for hold in store.list_epic_holds(EPIC)}
    assert holds.get("1") == expected_hold
    assert result.dispatched == ()
    assert {s.node_id: s.reason for s in result.stuck} == expected_stuck
    assert any(command[:3] == ["gh", "issue", "edit"] for command in calls)
    if expected_hold is not None:
        tick = store.latest_epic_tick(EPIC)
        assert tick is not None
        statuses = {node["id"]: node["status"] for node in tick.snapshot["nodes"]}
        assert statuses["1"] == "held"


def test_merged_live_run_closes_issue_then_reads_done_next_tick(
    tmp_path: Path, store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[list[str]] = []
    issue_state = "OPEN"
    current_pr = 70
    prs = {
        70: {
            "number": 70,
            "url": "https://github.com/o/r/pull/70",
            "state": "MERGED",
            "headRefName": "agent/issue-1",
            "reviewDecision": None,
            "mergeStateStatus": "CLEAN",
            "headRefOid": "merged-head",
            "commits": [],
            "latestReviews": [],
            "author": {"login": "agent"},
        },
        77: {
            "number": 77,
            "url": "https://github.com/o/r/pull/77",
            "state": "OPEN",
            "headRefName": "agent/issue-1",
            "reviewDecision": None,
            "mergeStateStatus": "BLOCKED",
            "headRefOid": "orphan-head",
            "commits": [],
            "latestReviews": [],
            "author": {"login": "agent"},
        },
    }

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal issue_state
        calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            payload: Any = {
                "number": 1,
                "state": issue_state,
                "stateReason": "COMPLETED" if issue_state == "CLOSED" else None,
                "labels": [],
                "closedByPullRequestsReferences": [],
            }
        elif is_pr_batch(command):
            return pr_batch_result(command, [prs[current_pr]])
        elif command[:3] == ["gh", "pr", "list"]:
            payload = [prs[current_pr]]
        elif command[:3] == ["gh", "pr", "view"]:
            payload = prs[int(command[3])]
        elif command[:3] == ["gh", "issue", "edit"]:
            payload = {}
        elif command[:3] == ["gh", "issue", "close"]:
            issue_state = "CLOSED"
            payload = {}
        elif command[:4] == ["gh", "api", "--method", "GET"]:
            payload = {"body": "Closes #1"}
        else:
            raise AssertionError(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    store.save(
        RunRecord(
            run_id="live-implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="pending",
            exit_code=0,
            started_at=NOW,
        )
    )
    reader = GitHubFactsReader("o/r", store=store, host="github.com", run=run)
    deps = FakeSource(nodes=[_node("1")], edges=[])

    first = _advance(
        deps=deps,
        facts=reader,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "first.lock",
    )

    assert issue_state == "CLOSED"
    assert first.closed == ("1",)
    assert first.done == ()
    assert first.waiting[0].reason == (
        "merged_unclosed — the merge pass closes the issue on this tick"
    )
    assert "unhold" not in first.waiting[0].reason
    assert any(command[:3] == ["gh", "issue", "close"] for command in calls)

    current_pr = 77
    second = _advance(
        deps=deps,
        facts=reader,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "second.lock",
    )

    assert second.done == ("1",)
    assert "orphaned-pr #77 is open after the issue closed" in caplog.text


def test_open_pr_and_success_override_stale_publication_continuation(
    tmp_path: Path, store: Any
) -> None:
    """The overlay remains live-safe if legacy writes left a split pair."""
    store.save(
        RunRecord(
            run_id="run-publication",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="awaiting_publication",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            error_category="publication_unavailable",
        )
    )
    store.record_continuation(
        EPIC,
        "1",
        "run-publication",
        "agent/issue-1",
        tmp_path / "preserved",
        checkout_generation=fixture_checkout_generation(tmp_path / "preserved"),
    )
    assert store.transition_run_status(
        "run-publication",
        expected_status="awaiting_publication",
        new_status="success",
        error_category="",
        pr_url="https://github.com/o/r/pull/77",
    )

    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)
    summary = summarize(
        EPIC,
        graph,
        config=_config(),
        facts=FakeFactsReader(
            issue_facts_by_num={
                1: _facts(
                    1,
                    state="OPEN",
                    pr_number=77,
                    pr_url="https://github.com/o/r/pull/77",
                )
            }
        ),
        store=store,
        now=NOW,
    )

    assert summary.frontier == ()
    assert summary.counts == {"in_review": 1}
    assert summary.waiting[0].reason == "in_review — awaiting merge (PR #77)"
    assert store.list_continuations(EPIC)[0].state == "awaiting_continuation"


def test_awaiting_publication_frontier_hint_beats_continuation_marker(
    tmp_path: Path, store: Any
) -> None:
    """Publication state is authoritative over its preserved-work handle."""
    store.save(
        RunRecord(
            run_id="run-publication",
            issue_num=1089,
            item_id="1089",
            branch="agent/issue-1089",
            status="awaiting_publication",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            error_category="publication_unavailable",
        )
    )
    store.record_continuation(
        EPIC,
        "1089",
        "run-publication",
        "agent/issue-1089",
        tmp_path / "preserved",
        checkout_generation=fixture_checkout_generation(tmp_path / "preserved"),
    )

    result = _advance(
        deps=FakeSource(nodes=[_node("1089")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1089: _facts(1089, state="OPEN")}),
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert result.dispatched == ()
    assert len(result.waiting) == 1
    reason = result.waiting[0].reason
    assert reason.startswith("awaiting_publication")
    assert "publication_unavailable" in reason
    assert "kew finalize" in reason
    assert "recovery of last resort" in reason
    assert "kew epic continue" in reason


def test_external_merged_pr_finalizes_run_and_closes_linear_item(
    tmp_path: Path, store: Any
) -> None:
    class Client:
        completed = False

        def execute(self, _query: str, variables: Any = None) -> dict[str, Any]:
            assert variables is not None
            state_type = "completed" if self.completed else "started"
            return {
                "issue": {
                    "identifier": "SFD-1",
                    "state": {"name": "Done", "type": state_type},
                    "labels": {"nodes": []},
                }
            }

    class Tracker:
        def __init__(self, client: Client) -> None:
            self.client = client
            self.closed: list[str] = []

        def close(self, item_id: str) -> None:
            self.closed.append(item_id)
            self.client.completed = True

    client = Client()
    tracker = Tracker(client)
    store.save(
        RunRecord(
            run_id="run-publication",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="awaiting_publication",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            error_category="publication_unavailable",
        )
    )
    store.record_continuation(
        EPIC,
        "SFD-1",
        "run-publication",
        "agent/issue-sfd-1",
        tmp_path / "preserved",
        checkout_generation=fixture_checkout_generation(tmp_path / "preserved"),
    )

    pr = {
        "number": 77,
        "url": "https://github.com/o/r/pull/77",
        "state": "MERGED",
        "headRefName": "agent/issue-sfd-1",
        "reviewDecision": None,
        "mergeStateStatus": "CLEAN",
        "headRefOid": "abc",
        "commits": [],
        "latestReviews": [],
        "author": {"login": "agent"},
    }

    def run(command: list[str], **_kwargs: Any) -> Any:
        assert command[:3] == ["gh", "pr", "list"]
        return type("Result", (), {"returncode": 0, "stdout": json.dumps([pr])})()

    config = _config()
    config.tracker.type = "linear"
    result = _fx.advance(
        EPIC,
        config=config,
        store=store,
        deps=FakeSource(nodes=[_node("SFD-1")], edges=[]),
        facts=LinearFactsReader(client, store, "o/r", run=run),
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )

    assert tracker.closed == ["SFD-1"]
    assert result.closed == ("SFD-1",)
    assert result.done == ("SFD-1",)
    assert store.get("run-publication").status == "success"
    assert store.list_continuations(EPIC)[0].state == "terminal"


# 3. HELD-on-ci_pending excluded from frontier, signal PROGRESSING


def test_held_ci_pending_excluded_from_frontier_signal_progressing(
    tmp_path: Path, store: Any
) -> None:
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    store.hold_epic_node(EPIC, 1, "ci_pending")
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=42),
            2: _facts(2, state="OPEN"),
        },
        pr_facts_by_num={
            42: {
                "number": 42,
                "state": "OPEN",
                "reviewDecision": "APPROVED",
                "mergeStateStatus": "BLOCKED",
                "headRefOid": "deadbeef",
                "author": {"login": "carol"},
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "submittedAt": "2026-07-01T00:00:00Z",
                        "author": {
                            "login": "alice",
                            "is_bot": False,
                            "__typename": "User",
                        },
                    }
                ],
            }
        },
        permissions_by_login={"alice": "write"},
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert "1" not in result.dispatched
    assert "2" not in result.dispatched
    assert result.dispatched == ()
    assert "1" in result.held
    assert result.signal == TerminalSignal.PROGRESSING
    assert sink.calls == []


# 4. CANCELLED does not satisfy dependents


def test_cancelled_close_does_not_satisfy_dependent(tmp_path: Path, store: Any) -> None:
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="CLOSED", state_reason="NOT_PLANNED"),
            2: _facts(2, state="OPEN"),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.cancelled == ("1",)
    assert "2" not in result.dispatched
    assert result.dispatched == ()
    assert result.done == ()
    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert "1" in stuck_by_id
    assert stuck_by_id["1"].blast_radius == ("2",)
    assert result.signal == TerminalSignal.STALLED


# 5. FAILED terminal, not re-dispatched, blast radius reported


def test_failed_terminal_not_redispatched_blast_radius_reported(
    tmp_path: Path, store: Any
) -> None:
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    store.save(
        RunRecord(
            run_id="run-1",
            issue_num=1,
            branch="agent/issue-1",
            status="failure",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN"),
            2: _facts(2, state="OPEN"),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.failed == ("1",)
    assert result.dispatched == ()
    assert sink.calls == []
    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert stuck_by_id["1"].blast_radius == ("2",)


def test_stale_pending_review_label_after_retry_reenters_frontier(
    tmp_path: Path, store: Any
) -> None:
    # Node "1" failed, was retried, and its PR was closed unmerged.
    # The closed PR dropped out of `closedByPullRequestsReferences`
    # (pr_number None) but left a stale `pr-pending-review` label behind.
    deps = FakeSource(nodes=[_node("1")], edges=[])
    store.save(
        RunRecord(
            run_id="run-1",
            issue_num=1,
            branch="agent/issue-1",
            status="failure",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    store.mark_epic_retry(EPIC, 1)  # retried_at > NOW supersedes the failure
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(
                1,
                state="OPEN",
                pr_number=None,
                labels=frozenset({"pr-pending-review"}),
            ),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.dispatched == ("1",)
    assert sink.calls == ["1"]


def test_retry_then_advance_preserves_dirty_preexisting_worktree(
    tmp_path: Path, store: Any
) -> None:
    """A retry must not let the next tick destroy an existing dirty checkout."""
    config = _config()
    config.project.repo = "o/r"
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    subprocess.run(
        ["git", "-C", str(worktree), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(worktree), "config", "user.name", "test"],
        check=True,
        capture_output=True,
    )
    (worktree / "tracked.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(worktree), "add", "tracked.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(worktree), "commit", "-m", "base"],
        check=True,
        capture_output=True,
    )
    (worktree / "tracked.txt").write_text("modified\n", encoding="utf-8")
    (worktree / "untracked.txt").write_bytes(b"untracked bytes\x00\n")
    before = {
        "tracked": (worktree / "tracked.txt").read_bytes(),
        "untracked": (worktree / "untracked.txt").read_bytes(),
    }
    config.branches.worktree_base = str(tmp_path / "worktrees")
    store.save(
        RunRecord(
            run_id="failed-1010",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="failure",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    _bind_checkout_base(store, config, worktree, "failed-1010", "1010")

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "kew.service.verbs.mark_ready_from_failed",
            lambda *args, **kwargs: None,
        )
        epic_retry(store, epic_ref=EPIC, item_id="1010", config=config)

    class DestructiveChild(FakeSink):
        def dispatch(self, item_id: str) -> bool:
            super().dispatch(item_id)
            shutil.rmtree(worktree)
            return True

    sink = DestructiveChild()
    result = _advance(
        deps=FakeSource(nodes=[_node("1010")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")}),
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    assert result.dispatched == ()
    assert sink.calls == []
    rows = store.list_by_item("1010")
    assert [row.run_id for row in rows] == ["failed-1010"]
    assert (worktree / "tracked.txt").read_bytes() == before["tracked"]
    assert (worktree / "untracked.txt").read_bytes() == before["untracked"]
    continuation = store.list_continuations(EPIC)
    assert len(continuation) == 1
    assert continuation[0].state == "awaiting_continuation"
    evidence = store.list_audit_events(event="continuation_detected")
    assert len(evidence) == 1
    assert evidence[0].payload["worktree_identity"].startswith("sha256:")
    assert str(worktree) not in str(evidence[0].payload)


def test_retry_then_advance_refuses_mismatched_preexisting_worktree(
    tmp_path: Path, store: Any
) -> None:
    config = _config()
    config.project.repo = "o/r"
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1011")
    subprocess.run(
        ["git", "-C", str(worktree), "branch", "-m", "agent/issue-other"],
        check=True,
        capture_output=True,
    )
    marker = worktree / "untrusted.bin"
    marker.write_bytes(b"keep me\x00\n")
    config.branches.worktree_base = str(tmp_path / "worktrees")
    store.save(
        RunRecord(
            run_id="failed-1011",
            issue_num=1011,
            item_id="1011",
            branch="agent/issue-1011",
            status="failure",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
        )
    )

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "kew.service.verbs.mark_ready_from_failed",
            lambda *args, **kwargs: None,
        )
        epic_retry(store, epic_ref=EPIC, item_id="1011", config=config)

    sink = FakeSink()
    result = _advance(
        deps=FakeSource(nodes=[_node("1011")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1011: _facts(1011, state="OPEN")}),
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    assert sink.calls == []
    assert any("untrusted identity" in stuck.reason for stuck in result.stuck)
    assert marker.read_bytes() == b"keep me\x00\n"
    assert store.list_epic_reservations(EPIC) == []


def test_marker_reload_reloads_retry_and_continuation_between_ticks(
    tmp_path: Path, store: Any
) -> None:
    """A poller tick sees operator markers written after the prior tick."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN"),
            2: _facts(2, state="OPEN"),
        }
    )
    for item_id in (1, 2):
        store.save(
            RunRecord(
                run_id=f"run-{item_id}",
                issue_num=item_id,
                branch=f"agent/issue-{item_id}",
                status="failure",
                exit_code=1,
                started_at=NOW,
                finished_at=NOW,
            )
        )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    before = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )
    assert before.failed == ("1", "2")
    assert before.dispatched == ()

    store.mark_epic_retry_item(EPIC, "1")
    store.record_continuation(
        EPIC,
        "2",
        "run-2",
        "agent/issue-2",
        tmp_path / "preserved-2",
        checkout_generation=fixture_checkout_generation(tmp_path / "preserved-2"),
    )

    after = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert after.dispatched == ("1",)
    assert after.failed == ()
    assert sink.calls == ["1"]
    waiting = {node.node_id: node.reason for node in after.waiting}
    assert waiting["2"].startswith("awaiting_continuation")


# 6. STALLED


def test_stalled_when_frontier_empty_and_nothing_in_flight(
    tmp_path: Path, store: Any
) -> None:
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", labels=frozenset({"blocked"}))}
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.dispatched == ()
    assert result.in_flight == ()
    assert result.held == ()
    assert result.remaining == 1
    assert result.signal == TerminalSignal.STALLED


# 6b. AWAITING_MERGES — PRs awaiting a human merge, distinct from STALLED


def test_awaiting_merges_not_stalled(tmp_path: Path, store: Any) -> None:
    """An epic whose only remaining work is a PR open in review awaiting a
    human's merge reports AWAITING_MERGES, not STALLED."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=100),
            2: _facts(2, state="OPEN"),
        },
        pr_facts_by_num={100: {"state": "OPEN"}},
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.dispatched == ()
    assert result.in_flight == ()
    assert result.merged == ()
    assert result.stuck == ()
    assert result.remaining == 2
    assert result.signal == TerminalSignal.AWAITING_MERGES


_APPROVED_CLEAN_PR = {
    "number": 100,
    "state": "OPEN",
    "reviewDecision": "APPROVED",
    "mergeStateStatus": "CLEAN",
    "headRefOid": "head100",
    "commits": [],
    "latestReviews": [
        {
            "state": "APPROVED",
            "submittedAt": "2026-07-01T00:00:00Z",
            "author": {"login": "alice", "is_bot": False, "__typename": "User"},
        }
    ],
    "author": {"login": "carol"},
}


@pytest.mark.parametrize(
    "checks",
    [
        (
            "awaiting_approval",
            "awaiting ci-approved: tests did not run (test skipped)",
        ),
        ("no_evidence", "no CI evidence on head: merge by hand"),
        ("no_evidence", "commit statuses green but no check runs: merge by hand"),
    ],
)
def test_a_human_ci_gate_is_awaiting_merges_not_stalled(
    tmp_path: Path, store: Any, checks: tuple[str, str]
) -> None:
    """An approved CLEAN PR whose tests await ci-approved, or whose head
    carries no CI evidence at all, waits for a human. The epic reports
    AWAITING_MERGES with the reason on its line, never STALLED, and nothing is
    held."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", pr_number=100)},
        pr_facts_by_num={100: dict(_APPROVED_CLEAN_PR)},
        permissions_by_login={"alice": "write"},
        checks=checks,
    )

    for _tick in range(2):
        result = _advance(
            deps=deps,
            facts=facts,
            store=store,
            sink=FakeSink(),
            lock_path=tmp_path / "epic.lock",
        )
        assert result.merged == ()
        assert result.stuck == ()
        assert result.held == ()
        assert result.signal == TerminalSignal.AWAITING_MERGES
        [line] = [w for w in result.waiting if w.node_id == "1"]
        assert line.reason.startswith("in_review")
        assert checks[1] in line.reason
        assert "PR #100" in line.reason
        assert store.list_epic_holds(EPIC) == []


def test_the_tick_that_releases_a_ci_hold_names_the_gate(
    tmp_path: Path, store: Any
) -> None:
    """A node an earlier tick held on ci_pending, whose head now awaits
    ci-approved: this tick releases the hold AND reports the gate reason on
    the node's line, not a bare `held`."""
    gated = "awaiting ci-approved: tests did not run (test skipped)"
    store.hold_epic_node(EPIC, 1, "ci_pending")
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", pr_number=100)},
        pr_facts_by_num={100: dict(_APPROVED_CLEAN_PR)},
        permissions_by_login={"alice": "write"},
        checks=("awaiting_approval", gated),
    )

    result = _advance(
        deps=FakeSource(nodes=[_node("1")], edges=[]),
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert store.list_epic_holds(EPIC) == []
    assert result.held == ()
    assert result.signal == TerminalSignal.AWAITING_MERGES
    [line] = [w for w in result.waiting if w.node_id == "1"]
    assert line.reason == f"in_review — {gated} (PR #100)"


def test_epic_status_names_the_ci_approval_gate(store: Any) -> None:
    """`kew epic status` never merges, but it reads the head checks of an
    approved CLEAN PR and shows the same human gate the merge pass would."""
    import dataclasses

    gated = "awaiting ci-approved: tests did not run (test skipped)"
    node = dataclasses.replace(
        _facts(1, state="OPEN", pr_number=100),
        review_decision="APPROVED",
        merge_state_status="CLEAN",
        head_oid="head100",
    )
    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)
    summary = summarize(
        EPIC,
        graph,
        config=_config(),
        facts=FakeFactsReader(
            issue_facts_by_num={1: node},
            pr_facts_by_num={100: dict(_APPROVED_CLEAN_PR)},
            checks=("awaiting_approval", gated),
        ),
        store=store,
        now=NOW,
    )
    [line] = [w for w in summary.waiting if w.node_id == "1"]
    assert line.reason == f"in_review — {gated} (PR #100)"


def test_true_stall_still_stalled(tmp_path: Path, store: Any) -> None:
    """A genuinely blocked frontier — no dispatch, nothing in-flight, and no PR
    awaiting merge (a blocked-label node that needs an operator) — still
    reports STALLED, never AWAITING_MERGES."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", labels=frozenset({"blocked"}))}
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.dispatched == ()
    assert result.in_flight == ()
    assert result.remaining == 1
    assert result.signal == TerminalSignal.STALLED


# 7. COMPLETE


def test_complete_when_every_node_done(tmp_path: Path, store: Any) -> None:
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="CLOSED", state_reason="COMPLETED"),
            2: _facts(2, state="CLOSED", state_reason="COMPLETED"),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert set(result.done) == {"1", "2"}
    assert result.remaining == 0
    assert result.signal == TerminalSignal.COMPLETE
    assert result.dispatched == ()


# 7b. EMPTY graph errors — never COMPLETE 0/0


def test_empty_graph_raises_and_journals_no_complete(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracker query that resolves ZERO nodes must error, not report
    `COMPLETE done=0 remaining=0`: `advance` raises `EmptyEpicGraphError`
    BEFORE any tick is begun, so no COMPLETE journal row (nor heartbeat state)
    is recorded for work that never existed."""
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    deps = FakeSource(nodes=[], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    with pytest.raises(EmptyEpicGraphError) as exc:
        _advance(deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path)

    assert exc.value.name == EPIC
    assert sink.calls == []
    assert store.count_epic_ticks(EPIC) == 0
    assert store.latest_epic_tick(EPIC) is None
    assert store.get_epic_driver_state(EPIC) is None


# 8. non-int node id never crashes


def test_non_int_node_id_is_stuck_never_crashes(tmp_path: Path, store: Any) -> None:
    deps = FakeSource(nodes=[_node("ENG-7")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert sink.calls == []
    assert result.dispatched == ()
    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert stuck_by_id["ENG-7"].reason == "non-int-id"


# 9. locked_out


def test_locked_out_when_another_driver_holds_the_lock(
    tmp_path: Path, store: Any
) -> None:
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    with single_driver_lock(lock_path) as got:
        assert got is True
        result = _advance(
            deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
        )

    assert result.locked_out is True
    assert result.dispatched == ()
    assert sink.calls == []
    assert result.signal == TerminalSignal.PROGRESSING


# 10. External (out-of-epic) boundary nodes are never dispatched


def test_external_dep_closed_not_planned_does_not_satisfy_dependent(
    tmp_path: Path, store: Any
) -> None:
    """This test simulates the `NodeStatus.BLOCKED` result flowing through
    `status_of` and asserts the driver refuses to let it satisfy dependent "2".
    """
    deps = FakeSource(
        nodes=[_node("2")],
        edges=[Edge("1", "2")],
        statuses={"1": NodeStatus.BLOCKED},
    )
    facts = FakeFactsReader(issue_facts_by_num={2: _facts(2, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert "2" not in result.dispatched
    assert result.dispatched == ()
    assert sink.calls == []


def test_external_out_of_epic_node_is_never_dispatched(
    tmp_path: Path, store: Any
) -> None:
    """ "2" is the only epic member; it depends on "1", an out-of-epic
    issue. The driver must observe "1" for dependency-
    satisfaction only -- it must NEVER spawn a
    `kew epic _dispatch-node <this-epic> 1` for an issue that isn't part
    of this epic.
    """
    deps = FakeSource(
        nodes=[_node("2")],
        edges=[Edge("1", "2")],
        statuses={"1": NodeStatus.TODO},
    )
    facts = FakeFactsReader(issue_facts_by_num={2: _facts(2, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert "1" not in result.dispatched
    assert 1 not in sink.calls
    assert "2" not in result.dispatched
    assert result.remaining == 1


# 11. HELD ci_pending past stall_days degrades to stuck (aged-hold clock)


def test_held_ci_pending_past_stall_days_degrades_to_stuck(
    tmp_path: Path, store: Any
) -> None:
    """A HELD ci_pending node whose hold has aged past
    `config.epic.stall_days` must degrade to a `StuckNode("...",
    "ci-stalled", ...)` rather than being reported as live/PROGRESSING
    forever.
    """
    stall_days = 3
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])

    store.hold_epic_node(EPIC, 1, "ci_pending")
    old_held_at = (NOW - timedelta(days=stall_days + 7)).isoformat()
    store._conn.execute(
        "UPDATE epic_holds SET held_at = ? WHERE item_id = ?", (old_held_at, "1")
    )
    store._conn.commit()

    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=42),
            2: _facts(2, state="OPEN"),
        },
        pr_facts_by_num={
            42: {
                "number": 42,
                "state": "OPEN",
                "reviewDecision": "APPROVED",
                "mergeStateStatus": "BLOCKED",
                "headRefOid": "deadbeef",
                "author": {"login": "carol"},
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "submittedAt": "2026-07-01T00:00:00Z",
                        "author": {
                            "login": "alice",
                            "is_bot": False,
                            "__typename": "User",
                        },
                    }
                ],
            }
        },
        permissions_by_login={"alice": "write"},
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_config(stall_days=stall_days),
    )

    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert "1" in stuck_by_id
    assert stuck_by_id["1"].reason == "ci-stalled"
    assert "1" not in result.held
    assert sink.calls == []


# 12. Dead-spawn reservation reclaim


def test_dead_spawn_reservation_with_no_run_rows_past_grace_is_reclaimed(
    tmp_path: Path, store: Any
) -> None:
    """A reservation for issue 42 with NO run rows at all, whose
    `reserved_at` is older than `_RESERVATION_STARTUP_GRACE_SECONDS`, must
    be reclaimed: released from the reservation table, excluded from
    `in_flight`/IN_PROGRESS this tick, and failed with a terminal
    `dispatch_child_died` diagnostic keyed to the reservation's run_id,
    so the node surfaces as FAILED and the terminal signal reaches STALLED
    instead of polling forever.
    """
    deps = FakeSource(nodes=[_node("42")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={42: _facts(42, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    assert store.reserve_epic_node(EPIC, 42, "run-dead") is True
    old_reserved_at = (NOW - timedelta(minutes=20)).isoformat()
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (old_reserved_at, "42"),
    )
    store._conn.commit()

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert store.list_epic_reservations(EPIC) == []
    assert "42" not in result.in_flight
    assert "42" in result.failed
    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert "42" in stuck_by_id
    assert stuck_by_id["42"].reason.startswith("failed-terminal")
    assert "dispatch_child_died" in stuck_by_id["42"].reason
    assert result.signal == TerminalSignal.STALLED

    rows = store.list_by_item("42")
    assert len(rows) == 1
    assert rows[0].run_id == "run-dead"
    assert rows[0].status == "failure"
    assert rows[0].error_category == "dispatch_child_died"
    assert "spawned" in rows[0].title


def test_budget_refused_child_records_refusal_row_not_dead_corpse(
    tmp_path: Path, store: Any
) -> None:
    """A dispatch child that refuses on the budget preflight writes a
    terminal *refusal* run row (status/category distinct from `failure` AND from
    `dispatch_child_died`) against the driver's reservation before exiting.
    """
    from kew.budget import BudgetExceeded, BudgetStatus
    from kew.config import BudgetConfig, DispatchConfig, EpicConfig
    from kew.dispatch_core import _refuse_budget

    deps = FakeSource(nodes=[_node("42")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={42: _facts(42, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    # The over-cap spend is durable so the driver's
    # un-hold re-check keeps the hold across the tick.
    config = DispatchConfig(
        epic=EpicConfig(stall_days=3), budget=BudgetConfig(weekly_usd=15.0)
    )
    store.save(
        RunRecord(
            run_id="run-99",
            issue_num=99,
            item_id="99",
            branch="agent/issue-99",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            estimated_cost_usd=20.0,
        )
    )

    assert store.reserve_epic_node(EPIC, 42, "run-refused") is True
    # Age the reservation well past the startup grace: with NO run row the
    # dead-child reconciler WOULD fire here — the refusal row is what stops it.
    old_reserved_at = (NOW - timedelta(minutes=20)).isoformat()
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (old_reserved_at, "42"),
    )
    store._conn.commit()

    bstatus = BudgetStatus(
        issue_spent_usd=0,
        issue_limit_usd=15.0,
        daily_spent_usd=20.0,
        daily_limit_usd=50.0,
        weekly_spent_usd=20.0,
        weekly_limit_usd=15.0,
    )
    _refuse_budget(
        store,
        config,
        42,
        EPIC,
        "medium",
        BudgetExceeded("weekly", 15.0, 20.0, bstatus),
        0.0,
        item_id="42",
        expected_reservation_run_id="run-refused",
        expected_reservation_generation="run-refused",
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=config,
    )

    assert result.dispatched == ()
    assert "42" not in result.failed
    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert "42" not in stuck_by_id
    assert any(
        w.node_id == "42" and w.reason.startswith("budget_preflight")
        for w in result.waiting
    )

    assert store.list_epic_reservations(EPIC) == []

    rows = store.list_by_item("42")
    assert all(r.error_category != "dispatch_child_died" for r in rows)
    assert len(rows) == 1
    assert rows[0].run_id == "run-refused"
    assert rows[0].status == "refused"
    assert rows[0].status != "failure"
    assert rows[0].error_category == "budget_refused"


def test_containment_refused_child_frees_the_slot_and_holds(
    tmp_path: Path, store: Any
) -> None:
    """A containment refusal must free the reserved fleet slot."""
    from kew.config import DispatchConfig, EpicConfig
    from kew.dispatch_core import _refuse_containment
    from kew.sandbox import SandboxImageUnmapped

    deps = FakeSource(nodes=[_node("42")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={42: _facts(42, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    config = DispatchConfig(epic=EpicConfig(stall_days=3))

    assert store.reserve_epic_node(EPIC, 42, "run-refused") is True
    old_reserved_at = (NOW - timedelta(minutes=20)).isoformat()
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (old_reserved_at, "42"),
    )
    store._conn.commit()

    _refuse_containment(
        store,
        config,
        42,
        EPIC,
        "simple",
        "opencode",
        SandboxImageUnmapped("Sandbox: runner 'opencode' has no image mapped"),
        0.0,
        item_id="42",
        expected_reservation_run_id="run-refused",
        expected_reservation_generation="run-refused",
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=config,
    )

    assert store.list_epic_reservations(EPIC) == []
    assert result.dispatched == ()
    assert "42" not in result.failed
    assert any(
        w.node_id == "42" and w.reason.startswith("sandbox_containment")
        for w in result.waiting
    )

    rows = store.list_by_item("42")
    assert all(r.error_category != "dispatch_child_died" for r in rows)
    assert len(rows) == 1
    assert rows[0].run_id == "run-refused"
    assert rows[0].status == "refused"
    assert rows[0].error_category == "containment_refused"


def test_fresh_reservation_with_no_run_rows_is_not_reclaimed(
    tmp_path: Path, store: Any
) -> None:
    """A reservation that is fresh (`reserved_at == now`) with no run rows
    yet is a legitimately just-spawned child -- it must NOT be reclaimed."""
    deps = FakeSource(nodes=[_node("42")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={42: _facts(42, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    assert store.reserve_epic_node(EPIC, 42, "run-fresh") is True
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (NOW.isoformat(), "42"),
    )
    store._conn.commit()

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert len(store.list_epic_reservations(EPIC)) == 1
    assert result.in_flight == ("42",)
    assert result.signal == TerminalSignal.PROGRESSING
    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert "42" not in stuck_by_id


# 12b. Orphaned pending-run liveness reaping


_EXITED_OWNER_BIRTHS: dict[int, str] = {}


def _spawn_then_kill_pgid() -> int:
    """A fake dispatch child in its own session (pid == pgid), SIGKILL'd.
    Returns the now-dead pgid the pending run row carries."""
    import os
    import signal
    import subprocess

    proc = subprocess.Popen(["sleep", "100"], start_new_session=True)  # noqa: S607
    from kew.process_groups import process_start_time

    dead_pgid = os.getpgid(proc.pid)
    try:
        birth = process_start_time(proc.pid)
        assert birth is not None, "real owner birth requires host ps access"
        _EXITED_OWNER_BIRTHS[dead_pgid] = birth
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait()
    return dead_pgid


def test_retry_backoff_is_never_reaped(store):
    import os

    from kew.graph.driver.tick import (
        _pending_run_is_dead,
        _reap_orphaned_run,
        _reconcile_dead_pending,
        _reconcile_reservations,
        default_run_liveness,
    )

    _seed_pending_run(store, "1010", "retry", pgid=os.getpgrp())
    store.set_attempt_pgid("retry", 2**31 - 1)
    run = store.get("retry")
    reservation = store.list_epic_reservations(EPIC)[0]
    assert not _pending_run_is_dead(run, default_run_liveness(_config()), now=NOW)
    assert not _reap_orphaned_run(store, _config(), reservation, run, now=NOW)
    _reconcile_dead_pending(store, _config(), reservation, run, now=NOW)
    _reconcile_reservations(EPIC, store, _config(), now=NOW)
    assert store.get("retry").status == "pending"
    assert store.list_epic_reservations(EPIC) == [reservation]
    assert store.list_audit_events(event="orphaned_run_reaped") == []


def _seed_pending_run(
    store: Any,
    item_id: str,
    run_id: str,
    *,
    pgid: int,
    estimated_cost_usd: float = 0.0,
    record: RunRecord | None = None,
    epic_ref: str = EPIC,
) -> None:
    """Reserve the node and write its child's pending run row carrying *pgid*,
    pinned into the frozen `NOW` clock domain.

    ``record`` replaces that row for a dispatch shaped differently — the
    container columns are written on INSERT and preserved by the upsert, so a
    contained run has to arrive as the row rather than be saved over one.
    """
    assert store.reserve_epic_node_item(epic_ref, item_id, run_id) is True
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (NOW.isoformat(), item_id),
    )
    store._conn.commit()
    if record is not None:
        store.save(record)
        return
    store.save(
        RunRecord(
            run_id=run_id,
            issue_num=int(item_id),
            item_id=item_id,
            branch=f"agent/issue-{item_id}",
            status="pending",
            exit_code=-1,
            started_at=NOW,
            pgid=pgid,
            owner_pid=pgid,
            owner_start_time=_EXITED_OWNER_BIRTHS.get(pgid),
            # The attempt exited before this fixture's owner liveness probe.
            attempt_pgid=2**31 - 1,
            estimated_cost_usd=estimated_cost_usd,
        )
    )


# Real child process; a pgid reused by a foreign process under churn reads
# as alive.
@pytest.mark.serial
def test_orphaned_pending_run_reaped_release_and_starved_node_dispatches(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending run whose owning process died with the epic driver is
    reaped (marked killed + attested), its reservation released, and a ready
    node the stale run's worker slot was starving dispatches within the SAME
    reconcile pass.

    Exercises the DEFAULT pgid liveness probe (no injection) so the fix is
    proven on the production path."""
    # 1010: orphaned in-flight. 2020: ready, dep-free, starved by the fleet cap.
    deps = FakeSource(nodes=[_node("1010"), _node("2020")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1010: _facts(1010, state="OPEN"),
            2020: _facts(2020, state="OPEN"),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)

    _seed_pending_run(
        store,
        "1010",
        "run-1010",
        pgid=_spawn_then_kill_pgid(),
        estimated_cost_usd=2.50,
    )

    # Fleet cap = 1 (default): the lone stale pending run consumes the only slot.
    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    rows = store.list_by_item("1010")
    assert len(rows) == 1
    assert rows[0].status == "killed"
    assert rows[0].error_category == "orphaned_pending_reaped"
    assert "1010" in result.failed
    assert "1010" not in {r.item_id for r in store.list_epic_reservations(EPIC)}
    assert "2020" in result.dispatched
    assert "2020" in sink.calls
    events = store.list_audit_events(event="orphaned_run_reaped")
    assert len(events) == 1
    assert events[0].item_id == "1010"
    assert events[0].payload["epic_ref"] == EPIC


def _make_dirty_worktree(base: Path, item_id: str) -> Path:
    """Create the configured worktree shape with an uncommitted WIP file."""
    from kew.worktree import write_checkout_generation

    worktree = base / "agent" / f"issue-{item_id}"
    worktree.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--initial-branch", f"agent/issue-{item_id}", str(worktree)],
        check=True,
        capture_output=True,
    )
    write_checkout_generation(worktree)
    (worktree / "wip.txt").write_text("preserve me\n", encoding="utf-8")
    return worktree


def _bind_checkout_base(
    store: Any,
    config: DispatchConfig,
    worktree: Path,
    run_id: str,
    item_id: str,
    *,
    base: str = "a" * 40,
) -> None:
    from kew.dispatch_core import _bind_publication_base

    slug = branch_slug(item_id)

    _bind_publication_base(
        store,
        publish=config.publication.publish,
        base=base,
        run_id=run_id,
        issue_num=int(item_id) if item_id.isdigit() else 0,
        item_id=item_id,
        branch=f"agent/issue-{slug}",
        checkout=worktree,
    )


def _save_terminal_run(
    store: Any,
    item_id: str,
    run_id: str,
    *,
    started_at=NOW,
    run_kind: str = "dispatch",
) -> None:
    store.save(
        RunRecord(
            run_id=run_id,
            issue_num=int(item_id),
            item_id=item_id,
            branch=f"agent/issue-{item_id}",
            status="failure",
            exit_code=1,
            run_kind=run_kind,
            started_at=started_at,
            finished_at=started_at,
        )
    )


def _register_bound_candidate(
    store: Any,
    config: DispatchConfig,
    worktree: Path,
    *,
    item_id: str,
    reservation_run_id: str = "reservation",
) -> str:
    from kew.graph.driver.tick import _register_preexisting_dirty_worktree

    assert worktree.is_dir()
    assert store.reserve_epic_node_item(EPIC, item_id, reservation_run_id) is True
    return _register_preexisting_dirty_worktree(
        store,
        config,
        epic_ref=EPIC,
        item_id=item_id,
        provider="github",
        reservation_run_id=reservation_run_id,
        liveness=lambda _run: False,
    )


def _orphan_recovery_case(
    store: Any, tmp_path: Path, *, reopen: bool = False
) -> tuple[DispatchConfig, Path, Any, RunRecord]:
    """Create one canonical dead-run recovery case with real stored identity."""
    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    run_id = "orphan-run"
    if reopen:
        worktree = _claim_continuation(store, tmp_path, run_id=run_id)
        store.save(
            RunRecord(
                run_id=run_id,
                issue_num=1010,
                item_id="1010",
                branch="agent/issue-1010",
                status="pending",
                exit_code=-1,
                started_at=NOW,
                pgid=0,
                attempt_pgid=2**31 - 1,
            )
        )
    else:
        worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
        _seed_pending_run(store, "1010", run_id, pgid=0)
        _bind_checkout_base(store, config, worktree, run_id, "1010")
    [reservation] = store.list_epic_reservations(EPIC)
    run = store.get(run_id)
    assert run is not None
    return config, worktree, reservation, run


@pytest.mark.parametrize("corruption", ["head", "run_branch"])
def test_dirty_orphan_refuses_present_untrusted_candidate_before_reap(
    tmp_path: Path, store: Any, corruption: str
) -> None:
    """A present checkout with malformed identity is not an absent checkout."""
    from kew.graph.driver import tick

    config, worktree, reservation, run = _orphan_recovery_case(store, tmp_path)
    if corruption == "head":
        worktree.joinpath(".git", "HEAD").write_text(
            "ref: refs/heads/unrelated\n", encoding="utf-8"
        )
    else:
        run.branch = "agent/issue-unrelated"
        store.save(run)

    with pytest.raises(_PreexistingWorktreeRefusal, match="untrusted identity"):
        tick._reconcile_dead_pending(store, config, reservation, run, now=NOW)

    current = store.get(run.run_id)
    assert current is not None
    assert current.status == "pending"
    assert [row.run_id for row in store.list_epic_reservations(EPIC)] == [
        reservation.run_id
    ]
    assert worktree.joinpath("wip.txt").read_text() == "preserve me\n"
    assert store.list_audit_events(event="orphaned_run_reaped") == []


def test_orphan_terminal_selection_rejects_duplicate_producers_control(
    tmp_path: Path, store: Any
) -> None:
    """The shared terminal selector retains its duplicate-producer refusal."""
    from kew.graph.driver import tick

    config, worktree, _reservation, run = _orphan_recovery_case(
        store, tmp_path, reopen=True
    )
    _save_terminal_run(store, "1010", "second-producer")
    _bind_checkout_base(store, config, worktree, "second-producer", "1010")

    with pytest.raises(_PreexistingWorktreeRefusal, match="multiple"):
        tick._terminal_run_for_preexisting_work(
            store, "1010", run.branch, worktree, config
        )


def test_dirty_detection_never_selects_a_noncanonical_producer_by_recency(
    tmp_path: Path, store: Any
) -> None:
    from kew.graph.driver import tick

    config = _config()
    config.publication.publish = "checkout"
    config.sandbox.dangerously_skip_containment = True
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    _save_terminal_run(store, "1010", "older", started_at=NOW - timedelta(days=1))
    _save_terminal_run(store, "1010", "newer", started_at=NOW)

    with pytest.raises(_PreexistingWorktreeRefusal, match="multiple terminal"):
        tick._terminal_run_for_preexisting_work(
            store, "1010", "agent/issue-1010", worktree, config
        )


def test_dirty_detection_rejects_conflicting_checkout_generation(
    tmp_path: Path, store: Any
) -> None:
    from kew.worktree import write_checkout_generation

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    _save_terminal_run(store, "1010", "old-generation")
    _bind_checkout_base(store, config, worktree, "old-generation", "1010")
    write_checkout_generation(worktree)

    with pytest.raises(_PreexistingWorktreeRefusal, match="no terminal.*producer"):
        _register_bound_candidate(store, config, worktree, item_id="1010")

    assert worktree.joinpath("wip.txt").is_file()
    assert store.list_continuations(EPIC) == []


def test_dirty_detection_rejects_conflicting_recorded_bases(
    tmp_path: Path, store: Any
) -> None:
    from kew.publication import PublicationError

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    _save_terminal_run(store, "1010", "conflicted")
    _bind_checkout_base(store, config, worktree, "conflicted", "1010")
    with pytest.raises(PublicationError, match="conflicting publication bases"):
        _bind_checkout_base(
            store,
            config,
            worktree,
            "conflicted",
            "1010",
            base="b" * 40,
        )

    with pytest.raises(_PreexistingWorktreeRefusal, match="conflicting or unreadable"):
        _register_bound_candidate(store, config, worktree, item_id="1010")

    assert worktree.joinpath("wip.txt").is_file()
    assert store.list_continuations(EPIC) == []


def test_dirty_detection_rejects_multiple_matching_producers(
    tmp_path: Path, store: Any
) -> None:
    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    for run_id in ("producer-a", "producer-b"):
        _save_terminal_run(store, "1010", run_id)
        _bind_checkout_base(store, config, worktree, run_id, "1010")

    with pytest.raises(
        _PreexistingWorktreeRefusal, match="multiple terminal.*producer"
    ):
        _register_bound_candidate(store, config, worktree, item_id="1010")

    assert worktree.joinpath("wip.txt").is_file()
    assert store.list_continuations(EPIC) == []


@pytest.mark.parametrize("conflicting", [False, True])
def test_dirty_orphan_recovery_rejects_missing_or_conflicting_base(
    tmp_path: Path, store: Any, conflicting: bool
) -> None:
    from kew.graph.driver import tick
    from kew.publication import PublicationError

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    _seed_pending_run(store, "1010", "orphan-run", pgid=0)
    if conflicting:
        _bind_checkout_base(store, config, worktree, "orphan-run", "1010")
        with pytest.raises(PublicationError, match="conflicting publication bases"):
            _bind_checkout_base(
                store,
                config,
                worktree,
                "orphan-run",
                "1010",
                base="b" * 40,
            )
    [reservation] = store.list_epic_reservations(EPIC)
    run = store.get("orphan-run")
    assert run is not None

    message = "conflicting or unreadable" if conflicting else "no immutable"
    with pytest.raises(_PreexistingWorktreeRefusal, match=message):
        tick._preserve_dirty_orphan(store, config, reservation, run, now=NOW)

    assert store.get("orphan-run").status == "pending"
    assert store.list_continuations(EPIC) == []
    assert worktree.joinpath("wip.txt").read_text() == "preserve me\n"


@pytest.mark.parametrize("conflicting", [False, True])
def test_existing_continuation_rejects_missing_or_conflicting_base(
    tmp_path: Path, store: Any, conflicting: bool
) -> None:
    from kew.publication import PublicationError

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    _save_terminal_run(store, "1010", "original-run")
    if conflicting:
        _bind_checkout_base(store, config, worktree, "original-run", "1010")
        with pytest.raises(PublicationError, match="conflicting publication bases"):
            _bind_checkout_base(
                store,
                config,
                worktree,
                "original-run",
                "1010",
                base="b" * 40,
            )
    store.record_continuation(
        EPIC,
        "1010",
        "original-run",
        "agent/issue-1010",
        worktree,
        checkout_generation=fixture_checkout_generation(worktree),
    )
    assert store.reserve_epic_node_item(EPIC, "1010", "reservation") is True

    message = "conflicting or unreadable" if conflicting else "no terminal"
    with pytest.raises(_PreexistingWorktreeRefusal, match=message):
        _register_preexisting_dirty_worktree(
            store,
            config,
            epic_ref=EPIC,
            item_id="1010",
            provider="github",
            reservation_run_id="reservation",
            liveness=lambda _run: False,
        )

    [record] = store.list_continuations(EPIC)
    assert record.original_run_id == "original-run"
    assert record.state == "awaiting_continuation"
    assert worktree.joinpath("wip.txt").is_file()


def test_refusal_preserves_every_candidate_checkout(tmp_path: Path, store: Any) -> None:
    from kew.publication import PublicationError

    config = _config()
    config.branches.worktree_base = str(tmp_path / "selected" / "worktrees")
    selected = _make_dirty_worktree(tmp_path / "selected" / "worktrees", "1010")
    other = _make_dirty_worktree(tmp_path / "other" / "worktrees", "1010")
    _save_terminal_run(store, "1010", "conflicted")
    _bind_checkout_base(store, config, selected, "conflicted", "1010")
    with pytest.raises(PublicationError, match="conflicting publication bases"):
        _bind_checkout_base(
            store,
            config,
            selected,
            "conflicted",
            "1010",
            base="b" * 40,
        )

    with pytest.raises(_PreexistingWorktreeRefusal, match="conflicting or unreadable"):
        _register_bound_candidate(store, config, selected, item_id="1010")

    assert selected.joinpath("wip.txt").read_text() == "preserve me\n"
    assert other.joinpath("wip.txt").read_text() == "preserve me\n"


# Real child process; a pgid reused by a foreign process under churn reads
# as alive.
@pytest.mark.serial
def test_dead_pending_dirty_worktree_becomes_awaiting_continuation(
    tmp_path: Path, store: Any
) -> None:
    """A dead owner must preserve dirty WIP and create one continuation record."""
    config = _config()
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    config.branches.worktree_base = str(tmp_path / "worktrees")
    deps = FakeSource(nodes=[_node("1010")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")})
    sink = FakeSink()

    _seed_pending_run(
        store,
        "1010",
        "run-1010",
        pgid=_spawn_then_kill_pgid(),
        estimated_cost_usd=2.50,
    )
    _bind_checkout_base(store, config, worktree, "run-1010", "1010")
    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    row = store.list_by_item("1010")[0]
    assert row.status == "killed"
    assert row.error_category == "orphaned_pending_preserved"
    from kew.budget import check_budget

    budget = check_budget(store, config.budget, 1010, item_id="1010", now=NOW)
    assert budget.issue_spent_usd == 2.50
    assert store.list_epic_reservations(EPIC) == []
    continuation = store.list_continuations(EPIC)
    assert len(continuation) == 1
    assert continuation[0].item_id == "1010"
    assert continuation[0].original_run_id == "run-1010"
    assert continuation[0].branch == "agent/issue-1010"
    assert continuation[0].worktree_identity == str(worktree.resolve())
    assert continuation[0].state == "awaiting_continuation"
    assert result.failed == ()
    assert result.in_flight == ()
    assert result.waiting[0].reason.startswith("awaiting_continuation")
    assert result.signal == TerminalSignal.STALLED
    assert sink.calls == []
    assert store.list_audit_events(event="orphaned_run_reaped") == []
    evidence = store.list_audit_events(event="continuation_detected")
    assert len(evidence) == 1
    assert evidence[0].payload["original_run_id"] == "run-1010"
    assert evidence[0].payload["continuation_run_id"] is None
    assert evidence[0].payload["item_id"] == "1010"
    assert evidence[0].payload["branch"] == "agent/issue-1010"
    assert evidence[0].payload["worktree_identity"].startswith("sha256:")
    assert str(worktree) not in str(evidence[0].payload)
    assert verify_chain(store.read_chain_rows()).ok


def _claim_continuation(
    store: Any,
    tmp_path: Path,
    *,
    item_id: str = "1010",
    run_id: str = "continuation-1010",
    bind_base: bool = True,
) -> Path:
    slug = branch_slug(item_id)
    worktree = _make_dirty_worktree(tmp_path / "worktrees", slug)
    original_run_id = f"original-{item_id}"
    store.save(
        RunRecord(
            run_id=original_run_id,
            issue_num=int(item_id) if item_id.isdigit() else 0,
            item_id=item_id,
            branch=f"agent/issue-{slug}",
            status="failure",
            exit_code=137,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    if bind_base:
        _bind_checkout_base(store, DispatchConfig(), worktree, original_run_id, item_id)
    record = store.record_continuation(
        EPIC,
        item_id,
        original_run_id,
        f"agent/issue-{slug}",
        worktree,
        checkout_generation=fixture_checkout_generation(worktree),
    )
    assert (
        store.claim_continuation_under_cap(
            record.epic_ref,
            record.item_id,
            record.original_run_id,
            record.branch,
            record.worktree_identity,
            run_id,
            5,
            claim_evidence=fixture_claim_evidence(
                store,
                record.epic_ref,
                record.item_id,
                record.original_run_id,
                record.branch,
                record.worktree_identity,
                run_id,
            ),
        )
        == "claimed"
    )
    return worktree


def _claim_owned_recovery(
    store: Any,
    *,
    epic_ref: str,
    item_id: str,
    original_run_id: str,
    branch: str,
    worktree: Path,
    child_run_id: str = "child",
) -> None:
    record = store.record_continuation(
        epic_ref,
        item_id,
        original_run_id,
        branch,
        worktree,
        checkout_generation=fixture_checkout_generation(worktree),
    )
    assert (
        store.claim_continuation_under_cap(
            record.epic_ref,
            record.item_id,
            record.original_run_id,
            record.branch,
            record.worktree_identity,
            child_run_id,
            10,
            claim_evidence=fixture_claim_evidence(
                store,
                record.epic_ref,
                record.item_id,
                record.original_run_id,
                record.branch,
                record.worktree_identity,
                child_run_id,
            ),
        )
        == "claimed"
    )


def _owned_orphan_identity_case(
    store: Any,
    tmp_path: Path,
    mismatch: str,
) -> tuple[DispatchConfig, Path, Path, Any, RunRecord]:
    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    _save_terminal_run(store, "1010", "producer-1010")
    _bind_checkout_base(store, config, worktree, "producer-1010", "1010")
    record_epic = "other-epic" if mismatch == "epic" else EPIC
    record_item = "2020" if mismatch == "item" else "1010"
    record_branch = (
        "agent/issue-unrelated" if mismatch == "branch" else "agent/issue-1010"
    )
    record_path = worktree
    if mismatch == "path":
        record_path = tmp_path / "other-preserved-checkout"
        record_path.mkdir()
        record_path.joinpath("candidate.txt").write_text(
            "other preserved bytes\n", encoding="utf-8"
        )
    elif mismatch == "alias":
        record_path = tmp_path / "checkout-alias"
        record_path.symlink_to(worktree, target_is_directory=True)
    producer = "wrong-producer" if mismatch == "producer" else "producer-1010"
    owner = "other-child" if mismatch == "child" else "child"
    _claim_owned_recovery(
        store,
        epic_ref=record_epic,
        item_id=record_item,
        original_run_id=producer,
        branch=record_branch,
        worktree=record_path,
        child_run_id=owner,
    )
    if mismatch in {"epic", "child"}:
        store.release_epic_node_item("1010", run_id=owner)
        assert store.reserve_epic_node_item(EPIC, "1010", "child")
    elif mismatch == "item":
        assert store.reserve_epic_node_item(EPIC, "1010", "child")
    run = RunRecord(
        run_id="child",
        issue_num=1010,
        item_id="2020" if mismatch == "child_item" else "1010",
        branch="agent/issue-1010",
        status="pending",
        exit_code=-1,
        started_at=NOW,
        pgid=0,
        attempt_pgid=2**31 - 1,  # This attempt already exited.
    )
    store.save(run)
    reservation = next(
        row for row in store.list_epic_reservations(EPIC) if row.item_id == "1010"
    )
    return config, worktree, record_path, reservation, run


def _replace_during_precommit(
    store: Any,
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    worktree: Path,
) -> None:
    from kew.worktree import write_checkout_generation

    original = getattr(store, method_name)

    def replace_before_check(
        *args: Any,
        precommit_check: Any = None,
        **kwargs: Any,
    ) -> Any:
        assert precommit_check is not None

        def check_replacement() -> None:
            write_checkout_generation(worktree)
            precommit_check()

        return original(
            *args,
            precommit_check=check_replacement,
            **kwargs,
        )

    monkeypatch.setattr(store, method_name, replace_before_check)


@pytest.mark.parametrize("replaced", [False, True])
def test_terminal_settlement_validates_checkout_before_reopening(
    tmp_path: Path, store: Any, replaced: bool
) -> None:
    from kew.graph.driver import tick
    from kew.worktree import read_checkout_generation, write_checkout_generation

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _claim_continuation(store, tmp_path, run_id="child")
    [record] = store.list_continuations(EPIC)
    [reservation] = store.list_epic_reservations(EPIC)
    original_generation = read_checkout_generation(worktree)
    run = RunRecord(
        run_id="child",
        issue_num=1010,
        item_id="1010",
        branch="agent/issue-1010",
        status="failure",
        exit_code=1,
        started_at=NOW,
        finished_at=NOW,
    )
    store.save(run)
    if replaced:
        write_checkout_generation(worktree)

    if replaced:
        with pytest.raises(_PreexistingWorktreeRefusal, match="identity changed"):
            tick._settle_terminal_continuation(store, config, record, run)
    else:
        tick._settle_terminal_continuation(store, config, record, run)

    [after] = store.list_continuations(EPIC)
    assert worktree.joinpath("wip.txt").read_text() == "preserve me\n"
    if replaced:
        assert read_checkout_generation(worktree) != original_generation
        assert after.state == "continuing"
        assert [row.run_id for row in store.list_epic_reservations(EPIC)] == [
            reservation.run_id
        ]
        assert store.list_audit_events(event="continuation_terminal") == []
    else:
        assert after.state == "awaiting_continuation"


@pytest.mark.parametrize("replaced", [False, True])
def test_missing_run_reconciliation_validates_checkout_before_reopening(
    tmp_path: Path, store: Any, replaced: bool
) -> None:
    from kew.graph.driver import tick
    from kew.worktree import read_checkout_generation, write_checkout_generation

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _claim_continuation(store, tmp_path, run_id="child")
    [record] = store.list_continuations(EPIC)
    original_generation = read_checkout_generation(worktree)
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        ((NOW - timedelta(minutes=20)).isoformat(), "1010"),
    )
    store._conn.commit()
    [reservation] = store.list_epic_reservations(EPIC)
    if replaced:
        write_checkout_generation(worktree)

    if replaced:
        with pytest.raises(_PreexistingWorktreeRefusal, match="identity changed"):
            tick._reconcile_missing_run(store, config, reservation, now=NOW)
    else:
        tick._reconcile_missing_run(store, config, reservation, now=NOW)

    [after] = store.list_continuations(EPIC)
    assert worktree.joinpath("wip.txt").read_text() == "preserve me\n"
    if replaced:
        assert read_checkout_generation(worktree) != original_generation
        assert after.state == "continuing"
        assert [row.run_id for row in store.list_epic_reservations(EPIC)] == [
            reservation.run_id
        ]
        assert store.list_audit_events(event="continuation_terminal") == []
    else:
        assert after.state == "awaiting_continuation"
        assert store.list_epic_reservations(EPIC) == []


@pytest.mark.parametrize("route", ["settlement", "missing_run", "dead_pending"])
@pytest.mark.parametrize("evidence", ["missing", "conflicting"])
def test_alternate_reopening_rejects_missing_or_conflicting_base(
    tmp_path: Path,
    store: Any,
    route: str,
    evidence: str,
) -> None:
    """Alternate reopen paths require the original immutable producer binding."""
    from kew.graph.driver import tick
    from kew.publication import PublicationError

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _claim_continuation(
        store,
        tmp_path,
        run_id="child",
        bind_base=evidence != "missing",
    )
    if evidence == "conflicting":
        with pytest.raises(PublicationError, match="conflicting publication bases"):
            _bind_checkout_base(
                store,
                config,
                worktree,
                "original-1010",
                "1010",
                base="b" * 40,
            )
    [record] = store.list_continuations(EPIC)
    if route == "settlement":
        run = RunRecord(
            run_id="child",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="failure",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
        )
        store.save(run)

        def action() -> None:
            tick._settle_terminal_continuation(store, config, record, run)

    elif route == "missing_run":
        store._conn.execute(
            "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
            ((NOW - timedelta(minutes=20)).isoformat(), "1010"),
        )
        store._conn.commit()
        [reservation] = store.list_epic_reservations(EPIC)

        def action() -> None:
            tick._reconcile_missing_run(store, config, reservation, now=NOW)

    else:
        run = RunRecord(
            run_id="child",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="pending",
            exit_code=-1,
            started_at=NOW,
            pgid=0,
        )
        store.save(run)
        [reservation] = store.list_epic_reservations(EPIC)

        def action() -> None:
            tick._reconcile_dead_pending(store, config, reservation, run, now=NOW)

    continuations_before = store.list_continuations(EPIC)
    reservations_before = store.list_epic_reservations(EPIC)
    if evidence == "conflicting":
        message = "conflicting or unreadable"
    elif route == "dead_pending":
        message = "no immutable"
    else:
        message = "no terminal"
    with pytest.raises(_PreexistingWorktreeRefusal, match=message):
        action()

    assert store.list_continuations(EPIC) == continuations_before
    assert store.list_epic_reservations(EPIC) == reservations_before
    assert worktree.joinpath("wip.txt").read_text() == "preserve me\n"
    assert store.list_audit_events(event="continuation_terminal") == []
    if route == "missing_run":
        assert store.get("child") is None


# Real child process; a pgid reused by a foreign process under churn reads
# as alive.
@pytest.mark.serial
def test_continuation_crash_with_dirty_work_reopens_same_record(
    tmp_path: Path, store: Any
) -> None:
    config = _config()
    worktree = _claim_continuation(store, tmp_path)
    config.branches.worktree_base = str(tmp_path / "worktrees")
    dead_pgid = _spawn_then_kill_pgid()
    store.save(
        RunRecord(
            run_id="continuation-1010",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="pending",
            exit_code=-1,
            started_at=NOW,
            pgid=dead_pgid,
            attempt_pgid=2**31 - 1,  # This attempt already exited.
            owner_pid=dead_pgid,
            owner_start_time=_EXITED_OWNER_BIRTHS[dead_pgid],
        )
    )
    result = _advance(
        deps=FakeSource(nodes=[_node("1010")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")}),
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    records = store.list_continuations(EPIC)
    assert len(records) == 1
    assert records[0].original_run_id == "original-1010"
    assert records[0].state == "awaiting_continuation"
    assert records[0].continuation_run_id is None
    assert any(row.status == "killed" for row in store.list_by_item("1010"))
    assert store.list_epic_reservations(EPIC) == []
    assert result.waiting[0].node_id == "1010"
    assert worktree.joinpath("wip.txt").read_text(encoding="utf-8") == "preserve me\n"
    evidence = store.list_audit_events(event="continuation_detected")
    assert len(evidence) == 2
    dirty_crash = next(
        event
        for event in evidence
        if event.payload["continuation_run_id"] == "continuation-1010"
    )
    assert dirty_crash.payload["original_run_id"] == "original-1010"
    assert dirty_crash.payload["outcome"] == "crash_with_dirty_work"


def test_continuation_crash_before_run_row_returns_to_awaiting(
    tmp_path: Path, store: Any
) -> None:
    config = _config()
    _claim_continuation(store, tmp_path, run_id="continuation-before-row")
    config.branches.worktree_base = str(tmp_path / "worktrees")
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? "
        "WHERE epic_ref = ? AND item_id = ?",
        ((NOW - timedelta(seconds=601)).isoformat(), EPIC, "1010"),
    )
    store._conn.commit()

    result = _advance(
        deps=FakeSource(nodes=[_node("1010")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")}),
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    record = store.list_continuations(EPIC)[0]
    assert record.state == "awaiting_continuation"
    assert record.continuation_run_id is None
    assert store.list_epic_reservations(EPIC) == []
    assert any(
        row.error_category == "dispatch_child_died"
        for row in store.list_by_item("1010")
    )
    assert result.waiting[0].node_id == "1010"
    evidence = store.list_audit_events(event="continuation_terminal")
    assert len(evidence) == 1
    assert evidence[0].payload["original_run_id"] == "original-1010"
    assert evidence[0].payload["continuation_run_id"] == "continuation-before-row"
    assert evidence[0].payload["outcome"] == "crash_before_run_row"


def test_successful_continuation_waits_for_resume_finalizer(
    tmp_path: Path, store: Any
) -> None:
    """A terminal agent row does not prove host publication is complete."""
    config = _config()
    _claim_continuation(store, tmp_path, run_id="continuation-success")
    config.branches.worktree_base = str(tmp_path / "worktrees")
    store.save(
        RunRecord(
            run_id="continuation-success",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
        )
    )

    _advance(
        deps=FakeSource(nodes=[_node("1010")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")}),
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    current = store.list_continuations(EPIC)[0]
    assert current.state == "continuing"
    assert current.continuation_run_id == "continuation-success"
    assert [row.run_id for row in store.list_epic_reservations(EPIC)] == [
        "continuation-success"
    ]


def test_terminal_refresh_does_not_reopen_continuation_after_probe(
    tmp_path: Path, store: Any
) -> None:
    """A terminal row observed during the reap refresh is not a dead owner."""
    from kew.graph.driver.tick import _reconcile_dead_pending

    worktree = tmp_path / "missing-worktree"
    record = store.record_continuation(
        EPIC,
        "SFD-1010",
        "original-1010",
        "agent/issue-sfd-1010",
        worktree,
        checkout_generation=fixture_checkout_generation(worktree),
    )
    assert (
        store.claim_continuation_under_cap(
            record.epic_ref,
            record.item_id,
            record.original_run_id,
            record.branch,
            record.worktree_identity,
            "continuation-1010",
            5,
            claim_evidence=fixture_claim_evidence(
                store,
                record.epic_ref,
                record.item_id,
                record.original_run_id,
                record.branch,
                record.worktree_identity,
                "continuation-1010",
            ),
        )
        == "claimed"
    )
    store.save(
        RunRecord(
            run_id="continuation-1010",
            issue_num=0,
            item_id="SFD-1010",
            branch="agent/issue-sfd-1010",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    reservation = store.list_epic_reservations(EPIC)[0]
    stale_pending = RunRecord(
        run_id="continuation-1010",
        issue_num=0,
        item_id="SFD-1010",
        branch="agent/issue-sfd-1010",
        status="pending",
        exit_code=-1,
        started_at=NOW,
    )

    _reconcile_dead_pending(
        store,
        _config(),
        reservation,
        stale_pending,
        now=NOW,
    )

    current = store.list_continuations(EPIC)[0]
    assert current.state == "continuing"
    assert current.continuation_run_id == "continuation-1010"
    assert store.list_epic_reservations(EPIC) == [reservation]
    assert store.list_audit_events(event="continuation_terminal") == []


@pytest.mark.parametrize(
    "success_during_probe",
    [False, True],
    ids=["stable_live", "publisher_wins"],
)
def test_pending_reconcile_preserves_successful_publication_reservation(
    tmp_path: Path,
    success_during_probe: bool,
) -> None:
    """A probe's stale pending view cannot release a successful child claim."""
    from kew import worktree as worktree_module
    from kew.graph.driver import tick

    database = tmp_path / "pending-success.db"
    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    with SqliteRunStore(str(database)) as store:
        checkout = _claim_continuation(store, tmp_path, run_id="child")
        store.save(
            RunRecord(
                run_id="child",
                issue_num=1010,
                item_id="1010",
                branch="agent/issue-1010",
                status="pending",
                exit_code=-1,
                started_at=NOW,
                pgid=0,
                total_tokens=123,
                estimated_cost_usd=0.25,
            )
        )
        [reservation] = store.list_epic_reservations(EPIC)
        continuations_before = store.list_continuations(EPIC)
        reservations_before = store.list_epic_reservations(EPIC)
        successful_rows: list[RunRecord] = []
        failures: list[BaseException] = []

        def finish() -> None:
            try:
                worktree_module.claim_checkout(checkout)
                try:
                    with SqliteRunStore(str(database)) as writer:
                        assert writer.transition_run_status(
                            "child",
                            expected_status="pending",
                            new_status="success",
                            error_category="publisher-success",
                        )
                        current = writer.get("child")
                        assert current is not None
                        successful_rows.append(current)
                finally:
                    worktree_module.release_checkout_claim(checkout)
            except BaseException as exc:  # noqa: BLE001 - assertion captures actor
                failures.append(exc)

        def probe(_run: RunRecord) -> bool:
            if not success_during_probe:
                return True
            actor = threading.Thread(target=finish)
            actor.start()
            actor.join(timeout=5)
            assert not actor.is_alive()
            assert failures == []
            return False

        try:
            tick._reconcile_one_reservation(
                store,
                config,
                reservation,
                now=max(NOW, reservation.reserved_at) + timedelta(minutes=20),
                probe=probe,
            )
        finally:
            worktree_module.release_checkout_claims()

        if success_during_probe:
            assert store.get("child") == successful_rows[0]
        else:
            assert store.get("child").status == "pending"
        assert store.list_continuations(EPIC) == continuations_before
        assert store.list_epic_reservations(EPIC) == reservations_before
        assert checkout.joinpath("wip.txt").read_text(encoding="utf-8") == (
            "preserve me\n"
        )


def test_linear_continuation_evidence_uses_zero_issue_sentinel(
    tmp_path: Path, store: Any
) -> None:
    from kew.graph.driver.tick import _settle_terminal_continuation

    config = _config()
    config.tracker.type = "linear"
    config.branches.worktree_base = str(tmp_path / "worktrees")
    _claim_continuation(
        store,
        tmp_path,
        item_id="SFD-1010",
        run_id="continuation-failure",
    )
    [claimed] = store.list_continuations(EPIC)

    run = RunRecord(
        run_id="continuation-failure",
        issue_num=0,
        item_id="SFD-1010",
        branch=claimed.branch,
        status="failure",
        exit_code=1,
        started_at=NOW,
        finished_at=NOW,
    )
    store.save(run)

    _settle_terminal_continuation(
        store,
        config,
        claimed,
        run,
    )

    [event] = store.list_audit_events(event="continuation_terminal")
    assert event.issue_num == 0


def test_continuation_claim_and_start_are_attested_once_per_generation(
    tmp_path: Path, store: Any
) -> None:
    config = _config()
    worktree = _claim_continuation(store, tmp_path, run_id="continuation-live")
    config.branches.worktree_base = str(tmp_path / "worktrees")
    store.save(
        RunRecord(
            run_id="continuation-live",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="pending",
            exit_code=-1,
            started_at=NOW,
            pgid=0,
        )
    )

    for _ in range(2):
        _advance(
            deps=FakeSource(nodes=[_node("1010")], edges=[]),
            facts=FakeFactsReader(
                issue_facts_by_num={1010: _facts(1010, state="OPEN")}
            ),
            store=store,
            sink=FakeSink(),
            lock_path=tmp_path / "epic.lock",
            config=config,
        )

    claimed = store.list_audit_events(event="continuation_claimed")
    started = store.list_audit_events(event="continuation_started")
    assert len(claimed) == 1
    assert len(started) == 1
    for event in (*claimed, *started):
        assert event.payload["original_run_id"] == "original-1010"
        assert event.payload["continuation_run_id"] == "continuation-live"
        assert event.payload["worktree_identity"].startswith("sha256:")
    assert worktree.is_dir()


def test_dirty_worktree_with_live_owner_is_not_classified_as_continuation(
    tmp_path: Path, store: Any
) -> None:
    """A dirty worktree alone is not evidence that a pending owner is dead."""
    config = _config()
    _make_dirty_worktree(tmp_path / "worktrees", "1010")
    config.branches.worktree_base = str(tmp_path / "worktrees")
    deps = FakeSource(nodes=[_node("1010")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")})
    sink = FakeSink()

    import os

    _seed_pending_run(store, "1010", "run-1010", pgid=os.getpgrp())
    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    assert store.list_continuations(EPIC) == []
    assert store.list_epic_reservations(EPIC)[0].item_id == "1010"
    assert store.list_by_item("1010")[0].status == "pending"
    assert result.in_flight == ("1010",)
    assert result.signal == TerminalSignal.PROGRESSING


def test_live_pending_run_is_not_reaped(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending run whose process group is still alive survives the reconcile:
    the reap fires only on a PROVEN-dead probe, never on a live/mid-startup run."""
    import os

    deps = FakeSource(nodes=[_node("1010")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1010: _facts(1010, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)

    # This test process's own (live) process group stands in for a healthy child.
    _seed_pending_run(store, "1010", "run-1010", pgid=os.getpgrp())

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    rows = store.list_by_item("1010")
    assert len(rows) == 1
    assert rows[0].status == "pending"
    assert "1010" in {r.item_id for r in store.list_epic_reservations(EPIC)}
    assert result.in_flight == ("1010",)
    assert result.signal == TerminalSignal.PROGRESSING
    assert store.list_audit_events(event="orphaned_run_reaped") == []


def test_ready_node_held_by_full_cap_surfaced_in_waiting(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the worker cap is fully consumed by a live run, a
    ready dep-free node that can't be admitted this tick is reported as a
    'waiting: admission-held' line naming the cap — not silently skipped."""
    import os

    deps = FakeSource(nodes=[_node("1010"), _node("2020")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1010: _facts(1010, state="OPEN"),
            2020: _facts(2020, state="OPEN"),
        }
    )
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)

    # 1010 is a LIVE in-flight run (its own pgid), consuming the single slot.
    _seed_pending_run(store, "1010", "run-1010", pgid=os.getpgrp())

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.dispatched == ()
    assert "2020" not in sink.calls
    waiting = {w.node_id: w.reason for w in result.waiting}
    assert "2020" in waiting
    assert "admission-held" in waiting["2020"]
    assert "worker cap 1" in waiting["2020"]


def test_fleet_filled_between_budget_and_admission_reports_fleet_cap(
    store: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    """A ready node refused fleet_full at admission must surface as
    admission-held with the fleet-cap reason, not vanish through the quiet-skip
    branch."""
    deps = FakeSource(nodes=[_node("2020")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={2020: _facts(2020, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)

    # No live runs at budget computation time (budget is positive); another
    # process takes the last slot before this tick's atomic reservation.
    monkeypatch.setattr(
        store,
        "reserve_epic_node_item_under_cap",
        lambda *args, **kwargs: "fleet_full",
    )

    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert result.dispatched == ()
    assert "2020" not in sink.calls
    waiting = {w.node_id: w.reason for w in result.waiting}
    assert "2020" in waiting
    assert "admission-held" in waiting["2020"]
    assert "worker cap" in waiting["2020"]


def test_admission_hold_reason_names_fair_share_limiter(store: Any) -> None:
    """A node held because THIS epic hit its fair share (while the
    fleet cap still has free slots) must report the fair-share limiter, not the
    worker cap."""
    from kew.graph.driver.tick import _compute_dispatch_budget

    store.register_epic(EPIC)
    store.register_epic("beta")  # a second contender halves the cap (fair share 2)
    store.reserve_epic_node_item(EPIC, "1", "r1")
    store.reserve_epic_node_item(EPIC, "2", "r2")  # this epic now AT its fair share

    budget = _compute_dispatch_budget(
        store, epic_ref=EPIC, fleet_cap=4, per_epic_budget=5
    )

    assert budget.budget == 0
    reason = budget.admission_hold_reason()
    assert "admission-held" in reason
    assert "fair share 2 of 2 active epic(s)" in reason
    assert "worker cap" not in reason


def test_admission_hold_reason_names_per_epic_limiter(store: Any) -> None:
    """A node held because the per-epic in-flight budget is spent
    (``max_parallel - in_flight == 0``) while the fleet cap is wide open must
    name the per-epic budget, not the worker cap."""
    from kew.graph.driver.tick import _compute_dispatch_budget

    budget = _compute_dispatch_budget(
        store, epic_ref=EPIC, fleet_cap=10, per_epic_budget=0
    )

    assert budget.budget == 0
    reason = budget.admission_hold_reason()
    assert "per-epic worker budget" in reason
    assert "worker cap" not in reason


def test_dispatch_budget_frees_slot_of_provably_dead_orphan(store: Any) -> None:
    """The fleet cap check drops a ``pending`` row whose owner is provably
    dead so a reservation-less orphan (a run that crashed before its in-process
    ``finally``) cannot permanently shrink the fleet."""
    from kew.graph.driver.tick import _compute_dispatch_budget

    # A dead orphan pending row with NO reservation (the reconciler above only
    # sweeps reservation-backed rows) — the case only the count can reclaim.
    store.save(
        RunRecord(
            run_id="dead-orphan",
            issue_num=77,
            item_id="77",
            branch="agent/issue-77",
            status="pending",
            exit_code=-1,
            started_at=NOW,
            pgid=999999,  # a dead process group
        )
    )
    dead_probe = lambda run: False  # noqa: E731

    blind = _compute_dispatch_budget(
        store, epic_ref=EPIC, fleet_cap=1, per_epic_budget=5
    )
    assert blind.budget == 0

    live = _compute_dispatch_budget(
        store, epic_ref=EPIC, fleet_cap=1, per_epic_budget=5, liveness=dead_probe
    )
    assert live.budget == 1


def test_reap_does_not_clobber_concurrent_terminal_row(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run`` handed to the reaper is a snapshot taken before the
    liveness probe. If the dispatch child wrote its OWN terminal row in that
    window (normal finish → process group gone → probe reads dead), the reaper
    must leave that fresh outcome untouched — never overwrite a ``success`` row
    with a bogus ``killed``/137 that mis-reports the node as FAILED.

    The publication lands AFTER the re-read here, so the re-read returns a
    stale ``pending`` snapshot on purpose: the guard actually under test is the
    ``status = 'pending'`` CAS predicate inside ``finalize_orphaned_pending``,
    which is what holds when the row turns terminal in the window the re-read
    cannot cover."""
    from kew.graph.driver.tick import _reap_orphaned_run

    assert store.reserve_epic_node(EPIC, 1010, "run-1010") is True
    store.save(
        RunRecord(
            run_id="run-1010",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="pending",
            exit_code=-1,
            started_at=NOW,
        )
    )
    stale = RunRecord(
        run_id="run-1010",
        issue_num=1010,
        item_id="1010",
        branch="agent/issue-1010",
        status="pending",
        exit_code=-1,
        started_at=NOW,
    )
    reservation = store.list_epic_reservations(EPIC)[0]
    original_get = store.get

    def finish_after_refresh(run_id: str) -> RunRecord | None:
        fresh = original_get(run_id)
        current = original_get(run_id)
        assert fresh is not None
        assert current is not None
        current.status = "success"
        current.exit_code = 0
        current.finished_at = NOW
        store.save(current)
        return fresh

    monkeypatch.setattr(store, "get", finish_after_refresh)

    _reap_orphaned_run(store, _config(), reservation, stale, now=NOW)

    row = store.list_by_item("1010")[0]
    assert row.status == "success"
    assert row.exit_code == 0
    assert store.list_audit_events(event="orphaned_run_reaped") == []


# Driver tick sweeps delegation pseudo-epic reservations


def test_driver_tick_sweeps_pinned_delegation_reservation(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A driver tick releases delegation reservations whose run has terminated."""
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    from kew.delegate.claim import DELEGATION_EPIC_REF

    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    assert (
        store.reserve_epic_node_item(DELEGATION_EPIC_REF, "SFD-42", "run-deleg") is True
    )
    store.save(
        RunRecord(
            run_id="run-deleg",
            issue_num=0,
            item_id="SFD-42",
            branch="SFD-42",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    assert len(store.list_epic_reservations(DELEGATION_EPIC_REF)) == 1

    # A driver tick for a DIFFERENT epic must also sweep the delegation pseudo-epic.
    _advance(deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path)

    assert store.list_epic_reservations(DELEGATION_EPIC_REF) == []


# Governed-review pseudo-epic reservations


def test_overlay_unaffected_by_live_review_reservation(store: Any) -> None:
    """A live reviewer's reservation on the node's item must NOT flip the node
    IN_PROGRESS — it parks under the review pseudo-epic, never the node's epic,
    so it stays out of this epic's reserved_item_ids.
    """
    from kew.graph.driver.tick import REVIEW_EPIC_REF

    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", pr_number=7)}
    )
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "1", "run-rev") is True

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )
    assert summary.counts == {"in_review": 1}
    assert "in_progress" not in summary.counts


def test_review_reservation_mid_startup_survives_reconcile(store: Any) -> None:
    """A reviewer mid-startup — reservation written, run row not yet — must
    survive every reconcile pass until the startup grace elapses.
    """
    from kew.config import DispatchConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, reconcile_epic_reservations

    config = DispatchConfig()
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "42", "run-rev") is True
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (NOW.isoformat(), "42"),
    )
    store._conn.commit()

    # 60s in: no run row yet, but well within the 600s startup grace — the
    # reviewer is starting, not stranded.
    still = reconcile_epic_reservations(
        REVIEW_EPIC_REF, store, config, now=NOW + timedelta(seconds=60)
    )
    assert "42" in still
    assert len(store.list_epic_reservations(REVIEW_EPIC_REF)) == 1


def test_review_reservation_released_on_terminal_run(store: Any) -> None:
    """Terminal-path release: once the reviewer run terminates, the sweep
    releases its reservation — matched by run_id."""
    from kew.config import DispatchConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, reconcile_epic_reservations

    config = DispatchConfig()
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "42", "run-rev") is True
    store.save(
        RunRecord(
            run_id="run-rev",
            issue_num=0,
            item_id="42",
            branch="agent/issue-42",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            run_kind="adversarial_review",
        )
    )
    still = reconcile_epic_reservations(REVIEW_EPIC_REF, store, config, now=NOW)
    assert "42" not in still
    assert store.list_epic_reservations(REVIEW_EPIC_REF) == []


def test_live_remediation_survives_reconcile_past_600s(store: Any) -> None:
    """A review_remediation run that is still PENDING with the node's item_id
    must survive the 600s startup-grace reconcile pass — the reconciler finds
    the run via the item_id fallback and sees it is still live.
    """
    from kew.config import DispatchConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, reconcile_epic_reservations

    config = DispatchConfig()
    # Reservation run_id differs from the actual run_id — dispatch_review makes a
    # reservation before spawning run_tracked_agent, which generates its own run_id.
    reservation_run_id = "res-run-id"
    actual_run_id = "actual-run-id"

    assert (
        store.reserve_epic_node_item(REVIEW_EPIC_REF, "42", reservation_run_id) is True
    )
    store._conn.execute(
        "UPDATE epic_reservations SET reserved_at = ? WHERE item_id = ?",
        (NOW.isoformat(), "42"),
    )
    store._conn.commit()

    store.save(
        RunRecord(
            run_id=actual_run_id,
            issue_num=42,
            item_id="42",
            branch="agent/issue-42",
            status="pending",
            exit_code=0,
            started_at=NOW,
            finished_at=None,
            run_kind="review_remediation",
        )
    )

    # Reconcile at 700s — past the 600s startup grace.
    still = reconcile_epic_reservations(
        REVIEW_EPIC_REF, store, config, now=NOW + timedelta(seconds=700)
    )
    assert "42" in still, "live remediation run was wrongly killed by the reconciler"
    assert len(store.list_epic_reservations(REVIEW_EPIC_REF)) == 1


@pytest.mark.parametrize(
    ("run_kind", "status", "category"),
    [
        ("dispatch", "refused", "budget_refused"),
        ("review_remediation", "refused", "credential_publication_refused"),
        ("dispatch", "refused", "future_refusal_category"),
        ("resolve", "success", ""),
        ("resolve", "failure", "runner_failed"),
        ("review", "success", ""),
        ("review", "failure", "runner_failed"),
        ("delegation", "failure", "delegation_item_gone"),
    ],
)
def test_unowned_terminal_row_cannot_release_reservation(
    store: Any, run_kind: str, status: Any, category: str
) -> None:
    from datetime import UTC, datetime

    from kew.delegate.run import _mark_item_gone
    from kew.graph.driver.tick import (
        REVIEW_EPIC_REF,
        reconcile_epic_reservations,
        resolve_reservation_run,
    )

    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "42", "owner")
    live = RunRecord(
        run_id="live-child",
        issue_num=42,
        item_id="42",
        branch="agent/issue-42",
        status="pending",
        exit_code=0,
        started_at=datetime.now(UTC),
        run_kind="review_remediation",
    )
    store.save(live)
    if category == "delegation_item_gone":
        _mark_item_gone(store, "42")
        unrelated = store.list_by_item("42")[-1]
    else:
        unrelated = RunRecord(
            run_id="unrelated",
            issue_num=42,
            item_id="42",
            branch=live.branch,
            status=status,
            exit_code=1,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            run_kind=run_kind,
            error_category=category,
        )
        store.save(unrelated)

    [reservation] = store.list_epic_reservations(REVIEW_EPIC_REF)
    assert resolve_reservation_run(store, reservation) == live
    assert reconcile_epic_reservations(
        REVIEW_EPIC_REF, store, DispatchConfig(), now=datetime.now(UTC)
    ) == {"42"}
    assert not store.reserve_epic_node_item(REVIEW_EPIC_REF, "42", "second")
    assert store.get(live.run_id).status == "pending"
    assert store.get(unrelated.run_id) == unrelated

    # Explicit ownership still releases terminal rows, independent of category.
    store.release_epic_node_item("42", run_id="owner")
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "42", unrelated.run_id)
    assert (
        reconcile_epic_reservations(
            REVIEW_EPIC_REF, store, DispatchConfig(), now=datetime.now(UTC)
        )
        == set()
    )


@pytest.mark.parametrize("foreign_field", ["reservation_run_id", "epic_ref", "item_id"])
def test_foreign_dispatch_binding_cannot_override_legacy_child(store, foreign_field):
    from dataclasses import replace
    from datetime import UTC, datetime

    from kew.graph.driver.tick import (
        reconcile_epic_reservations,
        resolve_reservation_run,
    )

    assert store.reserve_epic_node_item(EPIC, "42", "owner")
    [reservation] = store.list_epic_reservations(EPIC)
    legacy = RunRecord(
        run_id="legacy-child",
        issue_num=42,
        item_id="42",
        branch="agent/issue-42",
        status="pending",
        exit_code=-1,
        started_at=reservation.reserved_at + timedelta(seconds=1),
    )
    store.save(legacy)
    foreign = replace(
        legacy,
        run_id="foreign-child",
        status="success",
        exit_code=0,
        started_at=reservation.reserved_at + timedelta(seconds=2),
        finished_at=reservation.reserved_at + timedelta(seconds=3),
    )
    store.save(foreign)
    payload = {"reservation_run_id": "owner", "epic_ref": EPIC, "item_id": "42"}
    payload[foreign_field] = "another-owner"
    store.append_audit_event(
        timestamp=datetime.now(UTC).isoformat(),
        event="dispatch_reservation_bound",
        run_id=foreign.run_id,
        item_id="42",
        payload=payload,
    )
    assert resolve_reservation_run(store, reservation) == legacy
    assert reconcile_epic_reservations(
        EPIC, store, _config(), now=reservation.reserved_at + timedelta(seconds=4)
    ) == {"42"}
    # A legacy terminal may start before reservation time if its finish is current.
    legacy = replace(
        legacy,
        status="failure",
        exit_code=1,
        started_at=reservation.reserved_at - timedelta(seconds=1),
        finished_at=reservation.reserved_at + timedelta(seconds=1),
        error_category="runner_failed",
    )
    store.save(legacy)
    assert resolve_reservation_run(store, reservation) == legacy
    assert (
        reconcile_epic_reservations(
            EPIC, store, _config(), now=reservation.reserved_at + timedelta(seconds=5)
        )
        == set()
    )
    assert store.get(foreign.run_id) == foreign
    assert store.get(reservation.run_id) is None


@pytest.mark.parametrize("status", ["pending", "refused", "success"])
def test_owned_dispatch_binding_precedes_timestamp_fallback(store, status):
    from dataclasses import replace
    from datetime import UTC, datetime

    from kew.graph.driver.tick import (
        reconcile_epic_reservations,
        resolve_reservation_run,
    )

    assert store.reserve_epic_node_item(EPIC, "42", "owner")
    [reservation] = store.list_epic_reservations(EPIC)
    child = RunRecord(
        run_id="bound-child",
        issue_num=42,
        item_id="42",
        branch="agent/issue-42",
        status=status,
        exit_code=1 if status == "refused" else 0,
        started_at=reservation.reserved_at - timedelta(seconds=2),
        finished_at=None
        if status == "pending"
        else reservation.reserved_at - timedelta(seconds=1),
    )
    store.save(child)
    store.append_audit_event(
        timestamp=datetime.now(UTC).isoformat(),
        event="dispatch_reservation_bound",
        run_id=child.run_id,
        item_id="42",
        payload={"reservation_run_id": "owner", "epic_ref": EPIC, "item_id": "42"},
    )
    # Explicit ownership wins despite clock skew and newer unbound item rows.
    store.save(
        replace(
            child,
            run_id="newer-unbound",
            status="success",
            started_at=reservation.reserved_at + timedelta(seconds=1),
            finished_at=reservation.reserved_at + timedelta(seconds=2),
        )
    )
    assert resolve_reservation_run(store, reservation) == child
    assert reconcile_epic_reservations(
        EPIC, store, _config(), now=reservation.reserved_at + timedelta(seconds=3)
    ) == ({"42"} if status == "pending" else set())
    assert store.get(child.run_id) == child
    assert store.get(reservation.run_id) is None


def test_driver_tick_sweeps_pinned_review_reservation(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A driver tick for a DIFFERENT epic also sweeps a pinned review
    reservation whose run has terminated.
    """
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    from kew.graph.driver.tick import REVIEW_EPIC_REF

    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "99", "run-rev") is True
    store.save(
        RunRecord(
            run_id="run-rev",
            issue_num=0,
            item_id="99",
            branch="agent/issue-99",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            run_kind="adversarial_review",
        )
    )
    assert len(store.list_epic_reservations(REVIEW_EPIC_REF)) == 1

    _advance(deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path)

    assert store.list_epic_reservations(REVIEW_EPIC_REF) == []


# summarize() — read-only status snapshot for `kew epic status`


def test_summarize_reports_frontier_counts_and_signal_without_mutating_store(
    store: Any,
) -> None:
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN"),
            2: _facts(2, state="OPEN"),
        }
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.frontier == ("1",)
    assert summary.counts == {"todo": 2}
    assert summary.signal == TerminalSignal.PROGRESSING
    assert summary.done == ()
    assert summary.remaining == 2
    assert store.list_epic_reservations(EPIC) == []


def test_summarize_reports_a_ready_node_awaiting_merge_as_awaiting_merges(
    store: Any,
) -> None:
    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", pr_number=7)}
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.counts == {"in_review": 1}
    assert [w.reason for w in summary.waiting] == ["in_review — awaiting merge (PR #7)"]
    assert summary.stuck == ()
    assert summary.signal == TerminalSignal.AWAITING_MERGES


def test_summarize_keeps_a_stuck_node_stalled_even_beside_an_awaiting_merge(
    store: Any,
) -> None:
    """A stuck node still needs an operator, so it outranks the benign merge
    wait — the same reading a tick gives it."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=7),
            2: _facts(2, state="OPEN", labels=frozenset({"agent-failed"})),
        }
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert [s.node_id for s in summary.stuck] == ["2"]
    assert summary.signal == TerminalSignal.STALLED


def test_summarize_stays_stalled_when_a_node_also_needs_a_publish(
    store: Any,
) -> None:
    """AWAITING_MERGES means a human MERGE is the only thing left. A node stuck
    at `awaiting_publication` is not stuck in the `stuck` sense."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[])
    graph = build_graph(deps, EPIC)
    store.save(
        RunRecord(
            run_id="run-publication",
            issue_num=2,
            item_id="2",
            branch="agent/issue-2",
            status="awaiting_publication",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            error_category="publication_unavailable",
        )
    )
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=7),
            2: _facts(2, state="OPEN"),
        }
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.stuck == ()
    reasons = sorted(w.reason.split(" ")[0] for w in summary.waiting)
    assert reasons == ["awaiting_publication", "in_review"]
    assert summary.signal == TerminalSignal.STALLED


def test_summarize_awaiting_merges_survives_a_node_blocked_behind_the_pr(
    store: Any,
) -> None:
    """The nodes waiting BEHIND the open PR are part of the merge wait, not a
    second thing an operator owes — merging clears them too."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[Edge("1", "2")])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=7),
            2: _facts(2, state="OPEN"),
        }
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.frontier == ()
    assert [w.reason for w in summary.waiting] == [
        "in_review — awaiting merge (PR #7)",
        "blocked on #1",
    ]
    assert summary.signal == TerminalSignal.AWAITING_MERGES


def test_summarize_stays_stalled_when_a_node_waits_on_an_out_of_epic_dep(
    store: Any,
) -> None:
    """A TODO node blocked on a dependency OUTSIDE the epic is not behind the
    PR: merging it cannot unblock that node."""
    deps = FakeSource(
        nodes=[_node("1"), _node("2")],
        edges=[Edge("9", "2")],
        statuses={"9": NodeStatus.TODO},
    )
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=7),
            2: _facts(2, state="OPEN"),
        }
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert [w.reason for w in summary.waiting] == [
        "in_review — awaiting merge (PR #7)",
        "blocked on #9",
    ]
    assert summary.signal == TerminalSignal.STALLED


def test_advance_and_summarize_agree_an_epic_owing_a_publish_is_stalled(
    tmp_path: Path, store: Any
) -> None:
    """One epic state, one signal."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[])
    facts_by_num = {
        1: _facts(1, state="OPEN", pr_number=100),
        2: _facts(2, state="OPEN"),
    }
    store.save(
        RunRecord(
            run_id="run-publication",
            issue_num=2,
            item_id="2",
            branch="agent/issue-2",
            status="awaiting_publication",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            error_category="publication_unavailable",
        )
    )
    facts = FakeFactsReader(
        issue_facts_by_num=facts_by_num,
        pr_facts_by_num={100: {"state": "OPEN"}},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert sorted(w.reason.split(" ")[0] for w in result.waiting) == [
        "awaiting_publication",
        "in_review",
    ]
    assert result.signal == TerminalSignal.STALLED
    assert summary.signal == result.signal


_UNKNOWN_MERGEABILITY_PR = {
    "number": 200,
    "state": "OPEN",
    "reviewDecision": "APPROVED",
    # GitHub has not finished computing mergeability yet: the merge pass HOLDs
    # the node transiently — no hold row, no stall clock — and re-polls next tick.
    "mergeStateStatus": "UNKNOWN",
    "headRefOid": "head200",
    "commits": [],
    "latestReviews": [
        {
            "state": "APPROVED",
            "submittedAt": "2026-07-01T00:00:00Z",
            "author": {"login": "alice", "is_bot": False, "__typename": "User"},
        }
    ],
    "author": {"login": "carol"},
}


def test_a_transient_merge_hold_does_not_stall_an_awaiting_merges_epic(
    tmp_path: Path, store: Any
) -> None:
    """A transient `mergeability-unknown` HOLD is still a PR awaiting a merge."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=100),
            2: _facts(2, state="OPEN", pr_number=200),
        },
        pr_facts_by_num={100: {"state": "OPEN"}, 200: dict(_UNKNOWN_MERGEABILITY_PR)},
        permissions_by_login={"alice": "write"},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert result.held == ("2",)
    assert result.stuck == ()
    assert store.list_epic_holds(EPIC) == []
    assert result.signal == TerminalSignal.AWAITING_MERGES


def test_advance_and_summarize_agree_through_a_transient_merge_hold(
    tmp_path: Path, store: Any
) -> None:
    """One epic state, one signal."""
    deps = FakeSource(nodes=[_node("1"), _node("2")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=100),
            2: _facts(2, state="OPEN", pr_number=200),
        },
        pr_facts_by_num={100: {"state": "OPEN"}, 200: dict(_UNKNOWN_MERGEABILITY_PR)},
        permissions_by_login={"alice": "write"},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert summary.signal == result.signal == TerminalSignal.AWAITING_MERGES


def test_a_lone_transient_merge_hold_polls_rather_than_stalling(
    tmp_path: Path, store: Any
) -> None:
    """The self-healing hold is itself a PR awaiting a merge, so it satisfies
    the awaiting-merge gate on its own: an epic whose last node waits only for
    GitHub to finish computing mergeability polls, and reads the same signal
    from `kew epic status` and `kew epic advance`."""
    deps = FakeSource(nodes=[_node("2")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={2: _facts(2, state="OPEN", pr_number=200)},
        pr_facts_by_num={200: dict(_UNKNOWN_MERGEABILITY_PR)},
        permissions_by_login={"alice": "write"},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert store.list_epic_holds(EPIC) == []
    assert summary.signal == result.signal == TerminalSignal.AWAITING_MERGES


_CI_PENDING_PR = {
    "number": 300,
    "state": "OPEN",
    "reviewDecision": "APPROVED",
    # Mergeable and approved: the merge gate gets all the way to the head's own
    # check runs, which are still in progress.
    "mergeStateStatus": "CLEAN",
    "headRefOid": "head300",
    "commits": [],
    "latestReviews": [
        {
            "state": "APPROVED",
            "submittedAt": "2026-07-01T00:00:00Z",
            "author": {"login": "alice", "is_bot": False, "__typename": "User"},
        }
    ],
    "author": {"login": "carol"},
}


def test_pending_head_checks_do_not_stall_an_awaiting_merges_epic(
    tmp_path: Path, store: Any
) -> None:
    """Head checks still running is a transient hold, not a stall."""
    deps = FakeSource(nodes=[_node("1"), _node("3")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=100),
            3: _facts(3, state="OPEN", pr_number=300),
        },
        pr_facts_by_num={100: {"state": "OPEN"}, 300: dict(_CI_PENDING_PR)},
        permissions_by_login={"alice": "write"},
        checks=("pending", "2 checks running"),
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert result.held == ("3",)
    assert result.stuck == ()
    assert store.list_epic_holds(EPIC) == []
    assert result.signal == TerminalSignal.AWAITING_MERGES


def test_advance_and_summarize_agree_through_pending_head_checks(
    tmp_path: Path, store: Any
) -> None:
    """One epic state, one signal."""
    deps = FakeSource(nodes=[_node("3")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={3: _facts(3, state="OPEN", pr_number=300)},
        pr_facts_by_num={300: dict(_CI_PENDING_PR)},
        permissions_by_login={"alice": "write"},
        checks=("pending", "2 checks running"),
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert store.list_epic_holds(EPIC) == []
    assert summary.signal == result.signal == TerminalSignal.AWAITING_MERGES


def _backdate_hold(store: Any, item_id: str, *, days: int) -> str:
    """Make *item_id*'s hold row look *days* old, as a later re-poll of an
    already-running stall clock would."""
    held_at = (NOW - timedelta(days=days)).isoformat()
    store._conn.execute(
        "UPDATE epic_holds SET held_at = ? WHERE item_id = ?", (held_at, item_id)
    )
    store._conn.commit()
    return held_at


def test_pending_head_checks_over_an_expired_red_ci_hold_still_stall(
    tmp_path: Path, store: Any
) -> None:
    """An unreadable `gh` read must not turn an expired red-CI stall into a
    merge wait.
    """
    stall_days = 3
    deps = FakeSource(nodes=[_node("3")], edges=[])
    store.hold_epic_node(EPIC, 3, "ci_pending")
    _backdate_hold(store, "3", days=stall_days + 7)
    facts = FakeFactsReader(
        issue_facts_by_num={3: _facts(3, state="OPEN", pr_number=300)},
        pr_facts_by_num={300: dict(_CI_PENDING_PR)},
        permissions_by_login={"alice": "write"},
        checks=("pending", "check runs unreadable: gh failed"),
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_config(stall_days=stall_days),
    )

    stuck_by_id = {s.node_id: s for s in result.stuck}
    assert stuck_by_id["3"].reason == "ci-stalled"
    assert result.held == ()
    assert result.signal == TerminalSignal.STALLED


def test_a_stale_review_under_a_transient_merge_hold_still_stalls(
    tmp_path: Path, store: Any
) -> None:
    """A self-healing hold must not restart a review stall clock it never owned."""
    stall_days = 3
    deps = FakeSource(nodes=[_node("2")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            2: _facts(
                2,
                state="OPEN",
                pr_number=200,
                pr_pushed_at=(NOW - timedelta(days=stall_days + 7)).isoformat(),
            )
        },
        pr_facts_by_num={200: dict(_UNKNOWN_MERGEABILITY_PR)},
        permissions_by_login={"alice": "write"},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_config(stall_days=stall_days),
    )

    assert [(s.node_id, s.reason) for s in result.stuck] == [("2", "review-stalled")]
    assert store.list_epic_holds(EPIC) == []
    assert result.signal == TerminalSignal.STALLED


def test_advance_and_summarize_agree_on_a_stale_review_held_transiently(
    tmp_path: Path, store: Any
) -> None:
    """One epic state, one signal, for the head-check hold shape too.

    Both must name the same stalled node.
    """
    stall_days = 3
    deps = FakeSource(nodes=[_node("3")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            3: _facts(
                3,
                state="OPEN",
                pr_number=300,
                pr_pushed_at=(NOW - timedelta(days=stall_days + 7)).isoformat(),
            )
        },
        pr_facts_by_num={300: dict(_CI_PENDING_PR)},
        permissions_by_login={"alice": "write"},
        checks=("pending", "2 checks running"),
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_config(stall_days=stall_days),
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(stall_days=stall_days),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert (
        [(s.node_id, s.reason) for s in summary.stuck]
        == [(s.node_id, s.reason) for s in result.stuck]
        == [("3", "review-stalled")]
    )
    assert summary.signal == result.signal == TerminalSignal.STALLED


def test_a_fresh_review_under_a_transient_merge_hold_still_awaits_a_merge(
    tmp_path: Path, store: Any
) -> None:
    """The guard is the stall clock, not the hold: a transiently-held PR pushed
    to inside `stall_days` is still a PR awaiting a human's merge, and both
    readings keep saying so."""
    stall_days = 3
    deps = FakeSource(nodes=[_node("2")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            2: _facts(
                2,
                state="OPEN",
                pr_number=200,
                pr_pushed_at=(NOW - timedelta(days=stall_days - 1)).isoformat(),
            )
        },
        pr_facts_by_num={200: dict(_UNKNOWN_MERGEABILITY_PR)},
        permissions_by_login={"alice": "write"},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_config(stall_days=stall_days),
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(stall_days=stall_days),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert result.held == ("2",)
    assert result.stuck == summary.stuck == ()
    assert summary.signal == result.signal == TerminalSignal.AWAITING_MERGES


def test_pending_head_checks_keep_a_live_red_ci_hold_and_its_clock(
    tmp_path: Path, store: Any
) -> None:
    """The same read inside the stall clock: the row (and the `held_at` the
    clock reads) survives untouched, so the clock keeps running toward the
    stall instead of restarting on every unreadable read — and the node reads
    HELD on CI, which is PROGRESSING, not a PR awaiting a human's merge."""
    stall_days = 3
    deps = FakeSource(nodes=[_node("3")], edges=[])
    store.hold_epic_node(EPIC, 3, "ci_pending")
    held_at = _backdate_hold(store, "3", days=stall_days - 1)
    facts = FakeFactsReader(
        issue_facts_by_num={3: _facts(3, state="OPEN", pr_number=300)},
        pr_facts_by_num={300: dict(_CI_PENDING_PR)},
        permissions_by_login={"alice": "write"},
        checks=("pending", "check runs unreadable: gh failed"),
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_config(stall_days=stall_days),
    )

    holds = store.list_epic_holds(EPIC)
    assert [(h.item_id, h.reason) for h in holds] == [("3", "ci_pending")]
    assert holds[0].held_at.isoformat() == held_at
    assert result.held == ("3",)
    assert result.stuck == ()
    assert result.signal == TerminalSignal.PROGRESSING


def test_only_the_self_healing_holds_count_as_awaiting_a_merge(store: Any) -> None:
    """Only the holds GitHub clears by itself — mergeability still being
    computed, and the head's own checks still running — join the merge wait.
    Every other non-`ci_pending` hold (an unverifiable head, a refused
    containment posture, a gate that could not run) is a broken pipeline an
    operator must fix, so it stays out and the epic stays STALLED."""
    nodes = [_node("1"), _node("2"), _node("3")]
    graph = build_graph(FakeSource(nodes=nodes, edges=[]), EPIC)

    outcome = _classify_verdicts(
        [
            MergeVerdict("1", "held", MERGEABILITY_UNKNOWN_REASON),
            MergeVerdict("2", "held", MERGE_VERIFY_NO_BRANCH),
            MergeVerdict("3", "held", f"{CI_PENDING_VERDICT_PREFIX}2 checks running"),
        ],
        graph=graph,
        holds_after={},
        now=NOW,
        stall_days=3,
    )

    assert outcome.held == ["1", "2", "3"]
    assert outcome.held_live is False
    assert outcome.held_transient == ["1", "3"]


def test_a_red_ci_hold_is_not_self_healing(store: Any) -> None:
    """The sticky `ci_pending` hold a FAILED head writes shares the `ci-`
    verdict vocabulary with the transient pending one, but it carries a hold
    row and a stall clock: it is red CI an operator must fix, so it must never
    be read as a PR merely awaiting a merge."""
    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)

    outcome = _classify_verdicts(
        [MergeVerdict("1", "held", "ci-failure: tests failed", "ci_pending")],
        graph=graph,
        holds_after={},
        now=NOW,
        stall_days=3,
    )

    assert outcome.held == ["1"]
    assert outcome.held_transient == []


def test_an_honored_hold_row_is_never_a_self_healing_hold(store: Any) -> None:
    """The self-healing claim is about the NODE, not the verdict word."""
    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)
    hold = EpicHold(1, EPIC, "sandbox_containment: no image mapped", NOW, "1")

    outcome = _classify_verdicts(
        [MergeVerdict("1", "held", MERGEABILITY_UNKNOWN_REASON)],
        graph=graph,
        holds_after={"1": hold},
        now=NOW,
        stall_days=3,
    )

    assert outcome.held == ["1"]
    assert outcome.held_transient == []
    assert outcome.held_live is True


def test_an_expired_honored_hold_row_stalls_under_a_transient_verdict(
    store: Any,
) -> None:
    """And once that live clock runs out, the node is STALLED under its OWN
    reason — the same word `_held_signal` gives `kew epic status` for the same
    row (`_aged_hold_reason`), not `ci-stalled` and not a merge wait."""
    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)
    reason = "sandbox_containment: no image mapped"
    hold = EpicHold(1, EPIC, reason, NOW - timedelta(days=10), "1")

    outcome = _classify_verdicts(
        [MergeVerdict("1", "held", MERGEABILITY_UNKNOWN_REASON)],
        graph=graph,
        holds_after={"1": hold},
        now=NOW,
        stall_days=3,
    )

    assert outcome.held == []
    assert outcome.held_transient == []
    assert outcome.held_live is False
    assert outcome.stuck_by_id["1"].reason == reason


def test_advance_and_summarize_agree_over_an_expired_containment_hold(
    tmp_path: Path, store: Any
) -> None:
    """One epic state, one signal."""
    stall_days = 3
    deps = FakeSource(nodes=[_node("2")], edges=[])
    store.hold_epic_node(EPIC, 2, "sandbox_containment: no image mapped")
    _backdate_hold(store, "2", days=stall_days + 7)
    facts = FakeFactsReader(
        issue_facts_by_num={2: _facts(2, state="OPEN", pr_number=200)},
        pr_facts_by_num={200: dict(_UNKNOWN_MERGEABILITY_PR)},
        permissions_by_login={"alice": "write"},
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_config(stall_days=stall_days),
    )
    summary = summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(stall_days=stall_days),
        store=store,
        facts=facts,
        now=NOW,
    )

    assert {s.node_id: s.reason for s in result.stuck} == {
        s.node_id: s.reason for s in summary.stuck
    }
    assert summary.signal == result.signal == TerminalSignal.STALLED


def _summarize_review(store: Any, *, pr_head: str, reviewed: list[str]) -> Any:
    """One in-review node with an open PR on *pr_head* and a READY round per
    entry of *reviewed*, in order — the last is the newest round."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    for head in reviewed:
        store.record_review_round(EPIC, "1", head_sha=head, verdict="READY")
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", pr_number=7, head_oid=pr_head)}
    )
    return summarize(
        EPIC,
        build_graph(deps, EPIC),
        config=_config(),
        store=store,
        facts=facts,
        now=NOW,
    )


def _needs_you_rows(summary: Any) -> list[Any]:
    """The console's needs-you rows for this summary's journaled waits — the
    reason the tick writes into the snapshot's ``stuck`` field
    (``tick._write_journal``) read back through the service layer."""
    from kew.service.needs_you import _epic_wait_rows

    nodes = [
        {"id": w.node_id, "status": "in_review", "stuck": w.reason}
        for w in summary.waiting
    ]
    return _epic_wait_rows([(EPIC, {"nodes": nodes})], None)


def test_summarize_identifies_a_review_state_by_its_head_and_round(
    store: Any,
) -> None:
    """Two READY verdicts on different heads are two states."""
    summary = _summarize_review(store, pr_head="7a40744b", reviewed=["7a40744b"])

    assert summary.identity == {"1": "head:7a40744b round:1"}
    events = attention_events(EPIC, summary)
    assert [(e.kind, e.identity) for e in events] == [
        (AttentionKind.MERGE_READY, "head:7a40744b round:1")
    ]
    assert [r.attention_kind for r in _needs_you_rows(summary)] == ["merge_ready"]


def test_a_round_on_another_head_than_the_pr_s_is_not_merge_ready(
    store: Any,
) -> None:
    """The PR head the facts read is A while the newest round (2) was
    READY on B. Nothing approved A, so no merge_ready event and no merge-ready
    needs-you row — and the identity names both heads, never pairing round 2
    with a commit it did not review."""
    summary = _summarize_review(
        store, pr_head="dd020669", reviewed=["c0404f4d", "a62a42fd"]
    )

    assert summary.identity == {"1": "head:dd020669 reviewed:a62a42fd round:2"}
    assert [w.reason for w in summary.waiting] == ["review pending on dd020669 (PR #7)"]
    events = attention_events(EPIC, summary)
    assert all(e.kind is not AttentionKind.MERGE_READY for e in events)
    assert _needs_you_rows(summary) == []


def test_publication_identity_names_the_run_its_reason_names(store: Any) -> None:
    """The identity of a publication hold is the run kew could not publish —
    the same authoritative run the operator-facing reason names."""
    store.save(
        RunRecord(
            run_id="implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="awaiting_publication",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
            error_category="implementation-publish-failed",
        )
    )

    assert _publication_identity("1", store) == "run:implementation"
    assert "implementation" in _awaiting_publication_reason("1", store, None)


def test_summarize_all_done_is_complete_signal(store: Any) -> None:
    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="CLOSED", state_reason="COMPLETED")}
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.done == ("1",)
    assert summary.remaining == 0
    assert summary.signal == TerminalSignal.COMPLETE


def test_summarize_reports_unarmed_linear_work_without_calling_it_blocked(
    store: Any,
) -> None:
    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", admission_status=NodeStatus.QUEUED)
        }
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.frontier == ()
    assert summary.counts == {"queued": 1}
    assert [(item.node_id, item.reason) for item in summary.waiting] == [
        ("1", "waiting for human arm")
    ]
    assert summary.signal == TerminalSignal.STALLED


def test_summarize_remediating_and_blocked_is_progressing_not_stalled(
    store: Any,
) -> None:
    """A remediating node is live compute, so status must not read STALLED."""
    config = _config()
    config.review.adversarial = True
    config.review.blocking = True
    store.record_review_round(
        EPIC,
        "1",
        head_sha="head1",
        verdict="NEEDS_CHANGES",
        sidecar_digest="digest",
    )
    node_facts = NodeFacts(
        issue_num=1,
        state="OPEN",
        state_reason=None,
        labels=frozenset(),
        pr_number=77,
        pr_url="https://github.com/o/r/pull/77",
        review_decision=None,
        merge_state_status=None,
        head_oid="head1",
        pr_pushed_at=None,
    )
    facts = FakeFactsReader(
        issue_facts_by_num={1: node_facts, 2: _facts(2, state="OPEN")}
    )
    deps = FakeSource(
        nodes=[_node("1", status=NodeStatus.IN_REVIEW), _node("2")],
        edges=[Edge("1", "2")],
    )
    graph = build_graph(deps, EPIC)

    summary = summarize(EPIC, graph, config=config, store=store, facts=facts, now=NOW)

    # Nothing dispatchable, nothing in flight, no hold.
    assert summary.frontier == ()
    assert summary.in_flight == ()
    assert summary.held == ()
    assert summary.counts == {"remediating": 1, "todo": 1}
    assert summary.signal == TerminalSignal.PROGRESSING


def test_a_remediation_launched_this_tick_counts_as_live_review() -> None:
    """A tick that just launched a remediation is progressing."""
    assert _review_live({"1": DriverStatus.REMEDIATING}) is True
    assert _review_live({"1": DriverStatus.ADVERSARIAL_REVIEW}) is True
    assert _review_live({"1": DriverStatus.IN_REVIEW}) is False
    assert _review_live({"1": DriverStatus.IN_REVIEW}, ["1"]) is True


def test_summarize_invalid_graph_is_all_nodes_stuck(store: Any) -> None:
    # Node "1" depends on "999", which is not a known node (dangling).
    deps = FakeSource(nodes=[_node("1")], edges=[Edge("999", "1")])
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.frontier == ()
    assert summary.signal == TerminalSignal.STALLED
    assert {s.node_id for s in summary.stuck} == {"1"}


def test_summarize_keeps_an_aged_out_non_ci_hold_reason(store: Any) -> None:
    """An honored hold that ages past `stall_days` keeps its OWN reason."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    reason = "sandbox_containment: runner 'claude' has no container image mapped"
    store.hold_epic_node(EPIC, 1, reason)
    store._conn.execute(
        "UPDATE epic_holds SET held_at = ? WHERE item_id = ?",
        ((NOW - timedelta(days=10)).isoformat(), "1"),
    )
    store._conn.commit()
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})

    summary = summarize(
        EPIC, graph, config=_config(stall_days=3), store=store, facts=facts, now=NOW
    )

    assert {s.node_id: s.reason for s in summary.stuck} == {"1": reason}
    assert summary.signal is TerminalSignal.STALLED
    [event] = attention_events(EPIC, summary)
    assert event.kind is AttentionKind.SANDBOX_REFUSED
    assert event.item == "1"


def test_summarize_still_calls_an_aged_out_ci_gate_ci_stalled(store: Any) -> None:
    """The CI gate is the one hold that ages into a diagnosis of its own —
    the vocabulary `_classify_held_verdict` writes on the `advance` path."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    store.hold_epic_node(EPIC, 1, "ci_pending")
    store._conn.execute(
        "UPDATE epic_holds SET held_at = ? WHERE item_id = ?",
        ((NOW - timedelta(days=10)).isoformat(), "1"),
    )
    store._conn.commit()
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})

    summary = summarize(
        EPIC, graph, config=_config(stall_days=3), store=store, facts=facts, now=NOW
    )

    assert {s.node_id: s.reason for s in summary.stuck} == {"1": "ci-stalled"}
    assert summary.held == ()
    assert summary.signal is TerminalSignal.STALLED


def test_summarize_never_calls_merge_pass(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status snapshot must never (re-)evaluate the merge gate — that
    would mean a `gh` write from a read-only call."""
    from kew.graph.driver import tick as tick_module

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("summarize must never call merge_pass")

    monkeypatch.setattr(tick_module, "merge_pass", _boom)

    deps = FakeSource(nodes=[_node("1")], edges=[])
    graph = build_graph(deps, EPIC)
    store.hold_epic_node(EPIC, 1, "ci_pending")
    facts = FakeFactsReader(
        issue_facts_by_num={1: _facts(1, state="OPEN", pr_number=42)},
        pr_facts_by_num={42: {"mergeStateStatus": "BLOCKED"}},
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert "1" in summary.held
    assert summary.signal == TerminalSignal.PROGRESSING


def test_summarize_merged_unclosed_performs_no_github_write(
    store: Any,
) -> None:
    calls: list[list[str]] = []
    pr = {
        "number": 77,
        "url": "https://github.com/o/r/pull/77",
        "state": "CLOSED",
        "headRefName": "agent/issue-1",
        "reviewDecision": None,
        "mergeStateStatus": "CLEAN",
        "headRefOid": "head1",
        "commits": [],
        "latestReviews": [],
        "author": {"login": "agent"},
    }

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if is_pr_batch(command):
            return pr_batch_result(command, [pr])
        elif command[:3] == ["gh", "pr", "list"]:
            payload: Any = [pr]
        elif command[:3] == ["gh", "issue", "view"]:
            payload = {
                "number": 1,
                "state": "OPEN",
                "stateReason": None,
                "labels": [{"name": "pr-pending-review"}],
                "closedByPullRequestsReferences": [],
            }
        else:
            raise AssertionError(f"status performed an unexpected call: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    store.save(
        RunRecord(
            run_id="implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    store.hold_epic_node(EPIC, 1, "ci_pending")
    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)
    summary = summarize(
        EPIC,
        graph,
        config=_config(),
        store=store,
        facts=GitHubFactsReader("o/r", store=store, host="github.com", run=run),
        now=NOW,
    )

    assert summary.counts == {"held": 1}
    assert not any(command[:3] == ["gh", "issue", "edit"] for command in calls)
    holds = {hold.item_id: hold.reason for hold in store.list_epic_holds(EPIC)}
    assert holds == {"1": "ci_pending"}
    assert store.get("implementation").pr_url is None


def test_summarize_never_reads_or_repairs_a_missing_closing_marker(
    store: Any,
) -> None:
    pr = {
        "number": 77,
        "url": "https://github.com/o/r/pull/77",
        "state": "OPEN",
        "headRefName": "agent/issue-1",
        "reviewDecision": None,
        "mergeStateStatus": "BLOCKED",
        "headRefOid": "head1",
        "commits": [],
        "latestReviews": [],
        "author": {"login": "agent"},
    }

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["gh", "api"] and not is_pr_batch(command):
            raise AssertionError(f"status performed an API call: {command}")
        if is_pr_batch(command):
            return pr_batch_result(command, [pr])
        elif command[:3] == ["gh", "pr", "list"]:
            payload: Any = [pr]
        elif command[:3] == ["gh", "pr", "view"]:
            payload = pr
        elif command[:3] == ["gh", "issue", "view"]:
            payload = {
                "number": 1,
                "state": "OPEN",
                "stateReason": None,
                "labels": [],
                "closedByPullRequestsReferences": [],
            }
        else:
            raise AssertionError(f"status performed an unexpected call: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    store.save(
        RunRecord(
            run_id="implementation",
            issue_num=1,
            item_id="1",
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            pr_url=pr["url"],
        )
    )
    graph = build_graph(FakeSource(nodes=[_node("1")], edges=[]), EPIC)

    summary = summarize(
        EPIC,
        graph,
        config=_config(),
        store=store,
        facts=GitHubFactsReader("o/r", store=store, host="github.com", run=run),
        now=NOW,
    )

    assert summary.counts == {"in_review": 1}
    assert summary.pr_links[0].has_closing_ref is False


# Per-node stall reasons + budget-preflight HOLD un-hold on cap raise


def _budget_config(*, per_issue_usd: float) -> Any:
    from kew.config import BudgetConfig, DispatchConfig, EpicConfig

    return DispatchConfig(
        epic=EpicConfig(stall_days=3),
        budget=BudgetConfig(per_issue_usd=per_issue_usd),
    )


def test_summarize_surfaces_per_node_stall_reasons(store: Any) -> None:
    """A STALLED snapshot names WHY each node is stuck/waiting: an in_review
    node awaiting merge, a failed-terminal node with its exit/category, and a
    dependency-blocked node naming its upstream."""
    deps = FakeSource(
        nodes=[_node("1"), _node("2"), _node("3")],
        edges=[Edge("1", "3"), Edge("2", "3")],
    )
    graph = build_graph(deps, EPIC)
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="OPEN", pr_number=662),
            2: _facts(2, state="OPEN", labels=frozenset({"agent-failed"})),
            3: _facts(3, state="OPEN"),
        }
    )
    store.save(
        RunRecord(
            run_id="r2",
            issue_num=2,
            branch="agent/issue-2",
            status="failure",
            exit_code=143,
            started_at=NOW,
            finished_at=NOW,
            error_category="circuit_breaker",
        )
    )

    summary = summarize(
        EPIC, graph, config=_config(), store=store, facts=facts, now=NOW
    )

    assert summary.signal == TerminalSignal.STALLED
    waiting = {w.node_id: w.reason for w in summary.waiting}
    stuck = {s.node_id: s.reason for s in summary.stuck}
    assert waiting["1"] == "in_review — awaiting merge (PR #662)"
    assert stuck["2"] == "failed-terminal (exit 143, circuit_breaker)"
    assert waiting["3"] == "blocked on #1, #2"
    assert "2" not in waiting


def test_blocked_on_reason_bare_for_linear_hashed_for_github() -> None:
    """The blocked-on waiting line routes every upstream id through item_ref:
    a Linear id renders BARE (no GitHub-ism ``#``), while a GitHub-numeric id
    stays ``#N`` byte-identically."""
    from kew.graph.domain import Graph
    from kew.graph.driver.tick import _blocked_todo_reason

    linear = Graph(
        [_node("SFD-133"), _node("SFD-134")],
        [Edge("SFD-133", "SFD-134")],
    )
    assert (
        _blocked_todo_reason("SFD-134", linear, {"SFD-133": NodeStatus.TODO})
        == "blocked on SFD-133"
    )

    github = Graph([_node("1"), _node("2")], [Edge("1", "2")])
    assert _blocked_todo_reason("2", github, {"1": NodeStatus.TODO}) == "blocked on #1"


def test_advance_holds_budget_node_then_unholds_when_cap_raised(
    tmp_path: Path, store: Any
) -> None:
    """A budget_preflight HOLD keeps the node out of the frontier and surfaces
    its reason; raising the per-issue cap un-holds it on the very next tick,
    without ever relabelling the node."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    # A prior run cost $17.08 — over a $15 cap, under a $25 cap.
    store.save(
        RunRecord(
            run_id="r1",
            issue_num=1,
            branch="agent/issue-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            estimated_cost_usd=17.08,
        )
    )
    store.hold_epic_node(
        EPIC,
        1,
        "budget_preflight: spent $17.08 > per_issue cap $15.00 — "
        "raise budget.per_issue_usd in kew.toml",
    )

    res1 = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_budget_config(per_issue_usd=15.0),
    )
    assert res1.dispatched == ()
    assert sink.calls == []
    assert [h.issue_num for h in store.list_epic_holds(EPIC)] == [1]
    assert any(
        w.node_id == "1" and w.reason.startswith("budget_preflight")
        for w in res1.waiting
    )

    res2 = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_budget_config(per_issue_usd=25.0),
    )
    assert store.list_epic_holds(EPIC) == []
    assert res2.dispatched == ("1",)
    assert sink.calls == ["1"]


def _review_pool_config(*, max_remediation_usd: float) -> Any:
    from kew.config import DispatchConfig, EpicConfig, ReviewConfig

    return DispatchConfig(
        epic=EpicConfig(stall_days=3),
        review=ReviewConfig(adversarial=True, max_remediation_usd=max_remediation_usd),
    )


def test_advance_surfaces_a_review_budget_hold_then_unholds_on_a_raised_cap(
    tmp_path: Path, store: Any
) -> None:
    """An exhausted remediation pool is a needs-a-person state, not a
    silent one. The node stays out of the frontier, the tick NAMES the pool and
    the key to raise instead of reading `progressing`, and raising that key
    un-holds it on the very next tick — no `kew epic unhold` required."""
    deps = FakeSource(nodes=[_node("1")], edges=[])
    facts = FakeFactsReader(issue_facts_by_num={1: _facts(1, state="OPEN")})
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    store.save(
        RunRecord(
            run_id="rem-1",
            issue_num=1,
            item_id="1",
            branch="agent/review-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            estimated_cost_usd=43.97,
            run_kind="review_remediation",
        )
    )
    store.hold_epic_node(
        EPIC,
        1,
        "review_budget: remediation pool $40.00 exhausted (spent $43.97) — "
        "raise [review].max_remediation_usd",
    )

    res1 = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_review_pool_config(max_remediation_usd=40.0),
    )
    assert res1.dispatched == ()
    assert sink.calls == []
    assert [h.issue_num for h in store.list_epic_holds(EPIC)] == [1]
    assert res1.signal is not TerminalSignal.PROGRESSING
    [waiting] = [w for w in res1.waiting if w.node_id == "1"]
    assert waiting.reason.startswith("review_budget: ")
    assert "spent $43.97" in waiting.reason
    assert "raise [review].max_remediation_usd" in waiting.reason

    res2 = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_review_pool_config(max_remediation_usd=60.0),
    )
    assert store.list_epic_holds(EPIC) == []
    assert res2.dispatched == ("1",)


# 12. Post-action summary: a merge/close done THIS tick shows in THIS tick's
#     output, not on the next one.


class _LinearReader:
    """Str-keyed facts reader whose item state flips CLOSED after a close."""

    def __init__(self) -> None:
        self.item_state = "OPEN"

    def issue_facts(self, item_id: str) -> NodeFacts:
        # "SFD-1" carries a merged PR; "SFD-2" is a bare dependent.
        if item_id == "SFD-1":
            return _facts(0, state=self.item_state, pr_number=42)
        return _facts(0, state="OPEN")

    def pr_facts(self, pr_number: int) -> dict[str, Any]:
        # The PR merged out-of-band (Linear PRs carry no `Closes #N`).
        return {"number": pr_number, "state": "MERGED", "author": {"login": "carol"}}

    def required_checks_green(self, base: str, pr: dict[str, Any]) -> bool:
        return True

    def head_checks(self, sha: str, gated_checks: Any) -> tuple[str, str]:
        return "success", "CI green"


class _CloseFlipTracker:
    """FakeTracker whose `close` flips its reader's item to CLOSED."""

    def __init__(self, reader: _LinearReader) -> None:
        self.reader = reader
        self.closed: list[str] = []

    def close(self, item_id: str) -> None:
        self.closed.append(item_id)
        self.reader.item_state = "CLOSED"


class _MergedLinearFacts(_LinearReader):
    """Linear facts seam with the persisted-PR REST reconciliation hook."""

    def __init__(
        self,
        *,
        reconciled: dict[str, dict[str, Any]] | None,
        item_state: str = "OPEN",
    ) -> None:
        super().__init__()
        self.item_state = item_state
        self.reconciled = reconciled
        self.rest_urls: list[str] = []

    def issue_facts(self, item_id: str) -> NodeFacts:
        if item_id == "SFD-1":
            return _facts(
                0,
                state=self.item_state,
                state_reason="COMPLETED" if self.item_state == "CLOSED" else None,
                pr_number=42,
            )
        return _facts(0, state="OPEN")

    def pr_facts_for_urls(self, urls: list[str]) -> dict[str, dict[str, Any]] | None:
        self.rest_urls.extend(urls)
        return self.reconciled


class _RecordingLinearTracker:
    def __init__(self) -> None:
        self.closed: list[str] = []

    def close(self, item_id: str) -> None:
        self.closed.append(item_id)


def test_merged_linear_rest_batch_resolves_persisted_url_and_normalizes_state():
    responses = iter(
        [
            type(
                "Result",
                (),
                {
                    "returncode": 0,
                    "stdout": '{"number": 77, "state": "closed", '
                    '"merged_at": "2026-07-31T12:00:00Z", '
                    '"html_url": "https://github.com/o/r/pull/77"}',
                },
            )()
        ]
    )
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> Any:
        calls.append(command)
        return next(responses)

    reader = GitHubFactsReader("o/r", run=run)
    resolved = reader.pr_facts_for_urls(["https://github.com/o/r/pull/77"])

    assert resolved is not None
    assert resolved["https://github.com/o/r/pull/77"]["state"] == "MERGED"
    assert calls == [["gh", "api", "--method", "GET", "repos/o/r/pulls/77"]]


def test_merged_linear_item_is_reconciled_before_review_overlay(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merged PR absent from the active PR listing still closes Linear."""
    from kew.config import DispatchConfig, EpicConfig, TrackerConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, advance

    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    deps = FakeSource(
        nodes=[_node("SFD-1"), _node("SFD-2"), _node("SFD-3")],
        edges=[Edge("SFD-1", "SFD-2"), Edge("SFD-2", "SFD-3")],
    )
    url = "https://github.com/o/r/pull/42"
    facts = _MergedLinearFacts(reconciled={url: {"state": "MERGED"}})
    tracker = _RecordingLinearTracker()
    config = DispatchConfig(
        tracker=TrackerConfig(type="linear"), epic=EpicConfig(stall_days=3)
    )
    config.review.adversarial = True
    store.save(
        RunRecord(
            run_id="implementation-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            pr_url=url,
        )
    )
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "SFD-1", "review-1") is True
    store.save(
        RunRecord(
            run_id="review-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="pending",
            exit_code=0,
            started_at=NOW,
            run_kind="adversarial_review",
        )
    )

    result = advance(
        EPIC,
        config=config,
        store=store,
        deps=deps,
        facts=facts,
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )

    assert facts.rest_urls == [url]
    assert tracker.closed == ["SFD-1"]
    assert store.list_epic_reservations(REVIEW_EPIC_REF) == []
    assert store.get("review-1").status == "killed"
    assert result.closed == ("SFD-1",)
    assert result.done == ("SFD-1",)
    assert result.dispatched == ("SFD-2",)
    assert result.signal == TerminalSignal.PROGRESSING


@pytest.mark.parametrize("reconciled", [None, {}])
def test_merged_linear_reconciliation_failure_keeps_live_reviewer_and_fails_closed(
    tmp_path: Path,
    store: Any,
    monkeypatch: pytest.MonkeyPatch,
    reconciled: dict[str, dict[str, Any]] | None,
) -> None:
    from kew.config import DispatchConfig, EpicConfig, TrackerConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, advance

    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    deps = FakeSource(nodes=[_node("SFD-1")], edges=[])
    url = "https://github.com/o/r/pull/42"
    facts = _MergedLinearFacts(reconciled=reconciled)
    tracker = _RecordingLinearTracker()
    config = DispatchConfig(
        tracker=TrackerConfig(type="linear"),
        epic=EpicConfig(stall_days=3),
    )
    config.review.adversarial = True
    store.save(
        RunRecord(
            run_id="implementation-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            pr_url=url,
        )
    )
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "SFD-1", "review-1") is True
    store.save(
        RunRecord(
            run_id="review-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="pending",
            exit_code=0,
            started_at=NOW,
            run_kind="adversarial_review",
        )
    )

    result = advance(
        EPIC,
        config=config,
        store=store,
        deps=deps,
        facts=facts,
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )

    assert tracker.closed == []
    assert len(store.list_epic_reservations(REVIEW_EPIC_REF)) == 1
    assert store.get("review-1").status == "pending"
    assert result.done == ()
    assert result.signal == TerminalSignal.PROGRESSING


@pytest.mark.parametrize("run_kind", ["adversarial_review", "review_remediation"])
def test_provider_completed_linear_item_cleans_review_generation_before_overlay(
    tmp_path: Path,
    store: Any,
    monkeypatch: pytest.MonkeyPatch,
    run_kind: str,
) -> None:
    """A Completed Linear node must still reconcile its persisted merged PR."""
    from kew.config import DispatchConfig, EpicConfig, TrackerConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, advance

    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    deps = FakeSource(
        nodes=[
            _node("SFD-1", status=NodeStatus.DONE),
            _node("SFD-2"),
            _node("SFD-3"),
        ],
        edges=[Edge("SFD-1", "SFD-2"), Edge("SFD-2", "SFD-3")],
    )
    url = "https://github.com/o/r/pull/42"
    facts = _MergedLinearFacts(
        reconciled={url: {"state": "MERGED"}}, item_state="CLOSED"
    )
    tracker = _RecordingLinearTracker()
    config = DispatchConfig(
        tracker=TrackerConfig(type="linear"), epic=EpicConfig(stall_days=3)
    )
    config.review.adversarial = True
    store.save(
        RunRecord(
            run_id="implementation-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="success",
            exit_code=0,
            started_at=NOW,
            finished_at=NOW,
            pr_url=url,
        )
    )
    store.hold_epic_node_item(EPIC, "SFD-1", "review_pending")
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "SFD-1", "review-1") is True
    store.save(
        RunRecord(
            run_id="review-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="pending",
            exit_code=0,
            started_at=NOW,
            run_kind=run_kind,
        )
    )

    result1 = advance(
        EPIC,
        config=config,
        store=store,
        deps=deps,
        facts=facts,
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )

    assert tracker.closed == []  # Linear already reported Completed.
    assert store.list_epic_holds(EPIC) == []
    assert store.list_epic_reservations(REVIEW_EPIC_REF) == []
    assert store.get("review-1").status == "killed"
    assert result1.done == ("SFD-1",)
    assert result1.dispatched == ("SFD-2",)
    assert "SFD-1" not in result1.dispatched

    result2 = advance(
        EPIC,
        config=config,
        store=store,
        deps=deps,
        facts=facts,
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic-2.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )
    assert tracker.closed == []
    assert result2.done == ("SFD-1",)
    assert result2.dispatched == ()


def test_merged_linear_partial_rest_batch_fails_closed(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial persisted-PR batch cannot settle even its merged subset."""
    from kew.config import DispatchConfig, EpicConfig, TrackerConfig
    from kew.graph.driver.tick import REVIEW_EPIC_REF, advance

    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)
    deps = FakeSource(
        nodes=[_node("SFD-1"), _node("SFD-2")],
        edges=[Edge("SFD-1", "SFD-2")],
    )
    url1 = "https://github.com/o/r/pull/41"
    url2 = "https://github.com/o/r/pull/42"
    facts = _MergedLinearFacts(
        reconciled={url1: {"state": "MERGED"}},
    )
    tracker = _RecordingLinearTracker()
    config = DispatchConfig(
        tracker=TrackerConfig(type="linear"), epic=EpicConfig(stall_days=3)
    )
    config.review.adversarial = True
    for item_id, url in (("SFD-1", url1), ("SFD-2", url2)):
        store.save(
            RunRecord(
                run_id=f"implementation-{item_id}",
                issue_num=0,
                item_id=item_id,
                branch=f"agent/issue-{item_id.lower()}",
                status="success",
                exit_code=0,
                started_at=NOW,
                finished_at=NOW,
                pr_url=url,
            )
        )
    store.hold_epic_node_item(EPIC, "SFD-1", "review_pending")
    assert store.reserve_epic_node_item(REVIEW_EPIC_REF, "SFD-1", "review-1") is True
    store.save(
        RunRecord(
            run_id="review-1",
            issue_num=0,
            item_id="SFD-1",
            branch="agent/issue-sfd-1",
            status="pending",
            exit_code=0,
            started_at=NOW,
            run_kind="adversarial_review",
        )
    )

    result = advance(
        EPIC,
        config=config,
        store=store,
        deps=deps,
        facts=facts,
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )

    assert facts.rest_urls == [url1, url2]
    assert tracker.closed == []
    assert store.list_epic_holds(EPIC)[0].item_id == "SFD-1"
    assert len(store.list_epic_reservations(REVIEW_EPIC_REF)) == 1
    assert store.get("review-1").status == "pending"
    assert result.done == ()


def test_tick_summary_reflects_own_close_not_stale_in_review(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick whose merge pass closes SFD-1 (Linear went Done
    mid-tick) must report SFD-1 as done — not `in_review — awaiting merge` —
    and must NOT report STALLED when that close unblocks its dependent SFD-2.
    """
    from kew.config import DispatchConfig, EpicConfig, TrackerConfig
    from kew.graph.driver.tick import advance

    # No `gh` in this container; the Linear happy path shells out to nothing.
    monkeypatch.setattr("kew.graph.driver.tick.preflight_tools", lambda: None)

    deps = FakeSource(
        nodes=[_node("SFD-1"), _node("SFD-2")],
        edges=[Edge("SFD-1", "SFD-2")],
    )
    reader = _LinearReader()
    tracker = _CloseFlipTracker(reader)
    config = DispatchConfig(
        tracker=TrackerConfig(type="linear"), epic=EpicConfig(stall_days=3)
    )

    result = advance(
        EPIC,
        config=config,
        store=store,
        deps=deps,
        facts=reader,
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic.lock",
        approvers=[],
        repo="o/r",
        tracker=tracker,
    )

    assert tracker.closed == ["SFD-1"]
    assert result.closed == ("SFD-1",)
    assert result.done == ("SFD-1",)
    assert result.remaining == 1
    assert all(w.node_id != "SFD-1" for w in result.waiting)
    assert result.signal == TerminalSignal.PROGRESSING

    tick = store.latest_epic_tick(EPIC)
    assert tick is not None
    by_id = {n["id"]: n for n in tick.snapshot["nodes"]}
    assert by_id["SFD-1"]["status"] == "done"
    assert tick.snapshot["frontier"] == ["SFD-2"]
    assert tick.snapshot["signal"] == "progressing"


# 14. Human-review backpressure: saturation stops fresh independent
#     launches without evicting, stalling, or throttling anything else.


def _review_config(*, cap: int = 1, workers: int = 2) -> DispatchConfig:
    """A driver with room for two workers, so the review cap is the only brake."""
    return DispatchConfig(
        epic=EpicConfig(stall_days=3),
        parallel=ParallelConfig(max_workers=workers),
        human_review=HumanReviewConfig(max_pending_reviews=cap),
    )


def _observe_reviews(
    store: Any, *, refs: tuple[str, ...] = (), generation: int = 0
) -> None:
    """Persist what the delivery repository was last seen holding."""
    store.record_review_observation(
        RemoteReviewObservation(
            delivery_repo=REPO,
            availability=REVIEW_REMOTE_AVAILABLE,
            observed_at=NOW.isoformat(),
            generation=generation,
            obligations=tuple(ReviewObligation(ref=ref) for ref in refs),
        )
    )


def _two_ready_nodes() -> tuple[FakeSource, FakeFactsReader]:
    return (
        FakeSource(nodes=[_node("1"), _node("2")], edges=[]),
        FakeFactsReader(
            issue_facts_by_num={1: _facts(1, state="OPEN"), 2: _facts(2, state="OPEN")}
        ),
    )


def _waiting_reasons(result: Any) -> dict[str, str]:
    return {node.node_id: node.reason for node in result.waiting}


def test_saturated_review_capacity_withholds_fresh_frontier_work(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    sink = FakeSink()
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=1),
    )

    assert result.dispatched == ()
    assert sink.calls == []
    reasons = _waiting_reasons(result)
    assert set(reasons) == {"1", "2"}
    assert "review-backpressure" in reasons["1"]
    assert "holding 1 of 1" in reasons["1"]
    assert result.signal is TerminalSignal.PROGRESSING


def test_backpressure_reserves_nothing_and_evicts_nothing(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=1),
    )

    assert store.list_epic_reservations(EPIC) == []
    assert store.list_by_item("1") == []
    assert (
        store.review_capacity_occupancy(
            delivery_repo=REPO, observation=store.review_observation(REPO)
        )
        == 1
    )


def test_below_capacity_dispatches_the_whole_ready_frontier(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    sink = FakeSink()
    _observe_reviews(store)

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=1),
    )

    assert result.dispatched == ("1", "2")
    assert result.waiting == ()


def test_one_slot_goes_to_the_p1_node_not_the_lower_numbered_p2(
    tmp_path: Path, store: Any
) -> None:
    """A frontier of p2 #100 and p1 #200 dispatches #200 first."""
    deps = FakeSource(nodes=[_node("100"), _node("200")], edges=[])
    facts = FakeFactsReader(
        issue_facts_by_num={
            100: _facts(100, state="OPEN", labels=frozenset({"p2-medium"})),
            200: _facts(200, state="OPEN", labels=frozenset({"p1-high"})),
        }
    )
    sink = FakeSink()

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        max_parallel=1,
    )

    assert sink.calls == ["200"]
    assert result.dispatched == ("200",)
    [rank] = result.dispatch_ranks
    assert (rank.node_id, rank.priority, rank.blast) == ("200", 1, 0)


def test_falling_below_the_cap_restores_the_frontier_without_a_throttle(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    held = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_review_config(cap=1),
    )
    _observe_reviews(store, generation=1)
    freed = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_review_config(cap=1),
    )

    assert held.dispatched == ()
    assert freed.dispatched == ("1", "2")
    assert sink.calls == ["1", "2"]


def test_saturation_never_withholds_work_this_host_already_started(
    tmp_path: Path, store: Any
) -> None:
    # Node "1" failed and was retried: dispatching it RESUMES work, it does
    # not start new work.
    deps, facts = _two_ready_nodes()
    sink = FakeSink()
    store.save(
        RunRecord(
            run_id="run-1",
            issue_num=1,
            branch="agent/issue-1",
            status="failure",
            exit_code=1,
            started_at=NOW,
            finished_at=NOW,
        )
    )
    store.mark_epic_retry(EPIC, 1)
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=1),
    )

    assert result.dispatched == ("1",)
    assert sink.calls == ["1"]
    assert set(_waiting_reasons(result)) == {"2"}


def test_saturation_leaves_in_flight_completion_alone(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    store.save(
        RunRecord(
            run_id="run-1",
            issue_num=1,
            branch="agent/issue-1",
            status="pending",
            exit_code=-1,
            started_at=NOW,
        )
    )
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=1),
    )

    assert result.in_flight == ("1",)
    assert "1" not in _waiting_reasons(result)


def test_an_unreadable_delivery_repository_holds_fresh_work(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    sink = FakeSink()
    store.record_review_observation(
        unavailable_review_observation(
            delivery_repo=REPO, generation=0, observed_at=NOW.isoformat()
        )
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=5),
    )

    assert sink.calls == []
    assert "not an empty one" in _waiting_reasons(result)["1"]


def test_a_never_reconciled_repository_dispatches_as_before(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    sink = FakeSink()

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=0),
    )

    assert result.dispatched == ("1", "2")


def test_a_restarted_driver_reconstructs_the_same_backpressure(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _two_ready_nodes()
    lock_path = tmp_path / "epic.lock"
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    first = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=lock_path,
        config=_review_config(cap=1),
    )

    restarted = SqliteRunStore(str(tmp_path / "run.db"))
    try:
        second = _advance(
            deps=deps,
            facts=facts,
            store=restarted,
            sink=FakeSink(),
            lock_path=lock_path,
            config=_review_config(cap=1),
        )
    finally:
        restarted.close()

    assert _waiting_reasons(first) == _waiting_reasons(second)
    assert second.dispatched == ()


def test_a_second_driver_cannot_out_race_the_cap(tmp_path: Path, store: Any) -> None:
    # Two epics over the same delivery repository.
    deps, facts = _two_ready_nodes()
    _observe_reviews(store, refs=("https://github.com/o/r/pull/9",))

    other = advance(
        "epic/dag-2",
        config=_review_config(cap=1),
        store=store,
        deps=FakeSource(nodes=[_node("3")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={3: _facts(3, state="OPEN")}),
        dispatch_sink=FakeSink(),
        max_parallel=5,
        now=NOW,
        lock_path=tmp_path / "epic-2.lock",
        approvers=[],
        repo=REPO,
    )
    mine = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
        config=_review_config(cap=1),
    )

    assert other.dispatched == ()
    assert mine.dispatched == ()


# An authorized no-change advances a dependency exactly once.

# Every test here uses two dependents on purpose: the property under test is
# never "the dependent moved" — it is "the second one did not move with it,
# and a restart did not move the first one twice".

NC_BASE = "a" * 40
NC_DIGEST = "sha256:" + "b" * 64
NC_CHECK_DIGEST = "sha256:" + "c" * 64


def _nc_fan_out() -> tuple[FakeSource, FakeFactsReader]:
    """Node "1" is the no-change; "2" and "3" both depend on it."""
    deps = FakeSource(
        nodes=[_node("1"), _node("2"), _node("3")],
        edges=[Edge("1", "2"), Edge("1", "3")],
    )
    facts = FakeFactsReader(
        issue_facts_by_num={
            1: _facts(1, state="CLOSED", state_reason="COMPLETED"),
            2: _facts(2, state="OPEN"),
            3: _facts(3, state="OPEN"),
        }
    )
    return deps, facts


def _nc_config() -> DispatchConfig:
    """Two dependents may both be in flight: the cap is not what is under test."""
    return DispatchConfig(
        epic=EpicConfig(stall_days=3), parallel=ParallelConfig(max_workers=5)
    )


def _nc_authorize(store: Any, *, item: str = "1", run_id: str = "run-nc") -> Any:
    """Carry one zero-diff exit for *item* all the way to ``authorized``."""
    intent = NoChangeIntent(
        source_kind="github",
        source_id=item,
        run_id=run_id,
        attempt_number=1,
        base_sha=NC_BASE,
        item_id=f"gh:{item}",
    )
    judgment = store.open_no_change_judgment(
        intent=intent, policy=CLOSE_IF_HOST_VERIFIED, now=NOW
    )
    store.attest_no_change(
        judgment_id=judgment.judgment_id,
        evidence=NoChangeEvidence(
            trusted_base_sha=NC_BASE,
            observed_base_sha=NC_BASE,
            package_digest=NC_DIGEST,
            package_scope="workspace",
            package_entry_count=0,
            package_deletion_count=0,
            checks=(
                NamedCheck(name="pytest", outcome="passed", digest=NC_CHECK_DIGEST),
            ),
            attempted_changes=(),
        ),
        now=NOW,
    )
    store.decide_no_change(
        judgment_id=judgment.judgment_id,
        contract=AlreadySatisfiedContract(
            contract_version=ALREADY_SATISFIED_CONTRACT_VERSION,
            item_id=f"gh:{item}",
            satisfied=True,
            producer_kind="host",
            verifier="kew.host_verifier",
            digest=NC_DIGEST,
        ),
        now=NOW,
    )
    return store.enqueue_outcome_sync(
        judgment_id=judgment.judgment_id, targets=(("github", item),), now=NOW
    )[0]


def _nc_ack_sync(store: Any, job: Any) -> None:
    """What one authority acknowledging the outcome looks like."""
    store.observe_outcome_sync(
        sync_job_id=job.sync_job_id,
        observation_kind="closed_by_kew",
        observation_ref=f"{REPO}#1",
        now=NOW,
    )
    store.ack_outcome_sync(sync_job_id=job.sync_job_id, now=NOW)


def _nc_effects(store: Any, judgment_id: str) -> list[tuple[str, str]]:
    return [
        (e.dependent_id, e.state) for e in store.list_dependency_effects(judgment_id)
    ]


def test_provider_closed_no_change_alone_satisfies_no_dependent(
    tmp_path: Path, store: Any
) -> None:
    """The provider says CLOSED/COMPLETED and a person has authorized the
    no-change — and neither dependent moves, because no authority has
    acknowledged the outcome yet."""
    deps, facts = _nc_fan_out()
    job = _nc_authorize(store)
    sink = FakeSink()

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
    )

    assert result.dispatched == ()
    assert sink.calls == []
    assert result.done == ()
    assert _nc_effects(store, job.judgment_id) == [
        ("2", EFFECT_INTENT),
        ("3", EFFECT_INTENT),
    ]


def test_an_observed_warning_is_no_change_synchronization_a_dependent_may_use(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _nc_fan_out()
    job = _nc_authorize(store)
    store.observe_outcome_sync(
        sync_job_id=job.sync_job_id,
        observation_kind="conflicting_remote_state",
        observation_ref=f"{REPO}#1",
        now=NOW,
    )

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=tmp_path / "epic.lock",
    )

    assert result.dispatched == ()
    assert {state for _, state in _nc_effects(store, job.judgment_id)} == {
        EFFECT_INTENT
    }


def test_no_change_dependency_effects_advance_one_dependent_per_tick(
    tmp_path: Path, store: Any
) -> None:
    deps, facts = _nc_fan_out()
    job = _nc_authorize(store)
    sink = FakeSink()
    lock_path = tmp_path / "epic.lock"

    assert (
        _advance(
            deps=deps,
            facts=facts,
            store=store,
            sink=sink,
            lock_path=lock_path,
            config=_nc_config(),
        ).dispatched
        == ()
    )

    _nc_ack_sync(store, job)

    second = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_nc_config(),
    )
    assert second.dispatched == ("2",)
    assert _nc_effects(store, job.judgment_id) == [
        ("2", EFFECT_ACKED),
        ("3", EFFECT_INTENT),
    ]
    assert (second.merged, second.done) == ((), ())

    third = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=sink,
        lock_path=lock_path,
        config=_nc_config(),
    )
    assert third.dispatched == ("3",)
    assert _nc_effects(store, job.judgment_id) == [
        ("2", EFFECT_ACKED),
        ("3", EFFECT_ACKED),
    ]
    assert store.get_no_change_judgment(job.judgment_id).state == COMPLETED
    assert sink.calls == ["2", "3"]
    assert third.done == ("1",)
    assert third.merged == ()


def test_a_crash_after_the_first_dependency_effect_never_repeats_it(
    tmp_path: Path, store: Any
) -> None:
    """Restart between the two dependents: the first is not applied twice, and
    the second was never exposed early by the crash."""
    deps, facts = _nc_fan_out()
    job = _nc_authorize(store)
    lock_path = tmp_path / "epic.lock"

    _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=lock_path,
        config=_nc_config(),
    )
    _nc_ack_sync(store, job)
    first_tick = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=lock_path,
        config=_nc_config(),
    )
    assert first_tick.dispatched == ("2",)
    applied = store.list_dependency_effects(job.judgment_id)[0]

    # The host dies here. A new driver reopens the same database.
    with SqliteRunStore(str(tmp_path / "run.db")) as restarted:
        after = _advance(
            deps=deps,
            facts=facts,
            store=restarted,
            sink=FakeSink(),
            lock_path=lock_path,
            config=_nc_config(),
        )
        effects = restarted.list_dependency_effects(job.judgment_id)

    assert after.dispatched == ("3",)
    replayed = effects[0]
    assert replayed.state == EFFECT_ACKED
    assert (replayed.acked_at, replayed.applied_at, replayed.updated_at) == (
        applied.acked_at,
        applied.applied_at,
        applied.updated_at,
    )
    assert replayed.audit_event_id == applied.audit_event_id
    assert [e.dependent_id for e in effects] == ["2", "3"]


def test_a_rejected_no_change_advances_no_dependent(tmp_path: Path, store: Any) -> None:
    deps, facts = _nc_fan_out()
    job = _nc_authorize(store)
    lock_path = tmp_path / "epic.lock"
    _advance(deps=deps, facts=facts, store=store, sink=FakeSink(), lock_path=lock_path)
    _nc_ack_sync(store, job)
    _advance(deps=deps, facts=facts, store=store, sink=FakeSink(), lock_path=lock_path)
    store.reject_no_change(
        judgment_id=job.judgment_id,
        actor_id="reviewer",
        reason="the absence was not the answer",
        now=NOW,
    )

    sink = FakeSink()
    result = _advance(
        deps=deps, facts=facts, store=store, sink=sink, lock_path=lock_path
    )

    assert "3" not in result.dispatched
    assert "3" not in sink.calls
    assert _nc_effects(store, job.judgment_id)[1] == ("3", EFFECT_INTENT)


def test_a_dependency_effect_left_applying_is_acknowledged_not_reapplied(
    tmp_path: Path, store: Any
) -> None:
    """A host that died mid-apply left ``applying`` behind. The only safe next
    move is to acknowledge that dependent — never to claim it a second time,
    and never to skip past it to the one behind it."""
    deps, facts = _nc_fan_out()
    job = _nc_authorize(store)
    lock_path = tmp_path / "epic.lock"
    _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=lock_path,
        config=_nc_config(),
    )
    _nc_ack_sync(store, job)
    interrupted = store.list_dependency_effects(job.judgment_id)[0]
    store.begin_dependency_effect(effect_id=interrupted.effect_id, now=NOW)
    claimed = store.list_dependency_effects(job.judgment_id)[0]

    result = _advance(
        deps=deps,
        facts=facts,
        store=store,
        sink=FakeSink(),
        lock_path=lock_path,
        config=_nc_config(),
    )

    assert result.dispatched == ("2",)
    resumed = store.list_dependency_effects(job.judgment_id)[0]
    assert resumed.state == EFFECT_ACKED
    assert resumed.applied_at == claimed.applied_at
    assert _nc_effects(store, job.judgment_id)[1] == ("3", EFFECT_INTENT)


def test_repair_skips_merged_prs_and_unobservable_facts() -> None:
    """A merged PR and a PR whose closing-reference fact is not observable
    (None) produce zero gh calls; only an observed False on an open PR does."""
    from kew.graph.driver.tick import _needs_closing_marker

    base = dict(
        issue_num=1,
        state="OPEN",
        state_reason=None,
        labels=frozenset(),
        pr_number=77,
        pr_url="https://github.com/o/r/pull/77",
        review_decision=None,
        merge_state_status=None,
        head_oid="h",
        pr_pushed_at=None,
        pr_link_source="ledger",
    )
    assert not _needs_closing_marker(
        NodeFacts(**base, pr_state="MERGED", pr_has_closing_ref=False)
    )
    assert not _needs_closing_marker(
        NodeFacts(**base, pr_state="OPEN", pr_has_closing_ref=None)
    )
    assert not _needs_closing_marker(
        NodeFacts(**base, pr_state="OPEN", pr_has_closing_ref=True)
    )
    assert _needs_closing_marker(
        NodeFacts(**base, pr_state="OPEN", pr_has_closing_ref=False)
    )


def test_advance_classifies_a_retained_replacement_refusal_as_stuck(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retained replacement whose run history retention removed refuses the
    fresh dispatch as a stuck node naming that run; the tick does not abort."""
    from kew.continuation_recovery import RetainedReplacementRefusal

    def refuse(store: Any, *, epic_ref: str, item_id: str) -> None:
        raise RetainedReplacementRefusal(
            f"{item_id} preserves checkout ck-b from replacement run 'replacement';"
            " its run history is unavailable after retention; fresh dispatch is refused"
        )

    monkeypatch.setattr(
        "kew.graph.driver.dispatch.require_retained_replacement", refuse
    )
    config = _config()
    config.project.repo = "o/r"
    sink = FakeSink()
    result = _advance(
        deps=FakeSource(nodes=[_node("1012")], edges=[]),
        facts=FakeFactsReader(issue_facts_by_num={1012: _facts(1012, state="OPEN")}),
        store=store,
        sink=sink,
        lock_path=tmp_path / "epic.lock",
        config=config,
    )

    assert sink.calls == []
    assert [stuck.node_id for stuck in result.stuck] == ["1012"]
    assert "replacement run 'replacement'" in result.stuck[0].reason
    assert store.list_epic_reservations(EPIC) == []


def _issued_driver_event(
    store, run_id, *, expiry="2099-01-01T00:00:00Z", key_hash="a" * 64
):
    store.append_audit_event(
        timestamp=NOW.isoformat(),
        event="sandbox_resolved",
        run_id=run_id,
        actor_type="policy",
        actor_id="credential-issuer",
        payload={
            "phase": "issuance",
            "issued_by": "driver",
            "credential_issuer": {
                "issuer": "openrouter",
                "key_hash": key_hash,
                "limit_usd": 7,
                "expires_at": expiry,
            },
        },
    )


def test_credential_scan_seeks_the_issuance_index(store):
    queries = []
    store._conn.set_trace_callback(queries.append)
    store.list_driver_key_issuances(after_id=17, limit=100)
    store._conn.set_trace_callback(None)
    query = next(sql for sql in queries if sql.startswith("SELECT * FROM audit_events"))
    plan = [row[3] for row in store._conn.execute("EXPLAIN QUERY PLAN " + query)]
    assert any("idx_audit_driver_issuance (id>?)" in step for step in plan)
    assert all("TEMP B-TREE" not in step for step in plan)


@pytest.mark.parametrize("route", ["reap", "preserve", "claimed"])
def test_round8_cleanup_paths_pass_store(tmp_path, store, monkeypatch, route):
    """Every repeated cleanup route passes its durable store before returning."""
    from kew.graph.driver import tick

    _seed_pending_run(store, "1010", "orphan", pgid=0)
    run = store.get("orphan")
    reservation = store.list_epic_reservations(EPIC)[0]
    cleanup = MagicMock(return_value=False)
    monkeypatch.setattr("kew.fleet.stop_orphaned_attempt", cleanup)
    args = (store, _config(), reservation, run)
    if route == "reap":
        result = tick._reap_orphaned_run(*args, now=NOW)
    elif route == "preserve":
        result = tick._preserve_dirty_orphan(*args, now=NOW)
    else:
        result = tick._preserve_claimed_dirty_orphan(
            *args, tmp_path, "generation", None, now=NOW
        )
    assert not result
    cleanup.assert_called_once_with(run, store)
    assert store.get(run.run_id).status == "pending"
    assert store.list_epic_reservations(EPIC) == [reservation]


# ── the OpenShell runtime: liveness and gateway-restart recovery ───────

_SANDBOX = "kew-issue-1010"
_SANDBOX_ID = "sbx_01HN4Q8ZJ2WME5T"


class _FakeGateway:
    """The gateway calls recovery makes, with the sandbox's own lifecycle.

    Installed over :class:`kew.openshell.OpenShellClient`'s methods rather than
    over the backend or the launch module, so the real client construction,
    the real backend mapping and the real driver branch all run.
    """

    def sandbox_delete(self, name: str) -> None:
        self.deleted = True


def _install_gateway(monkeypatch: pytest.MonkeyPatch, gateway: _FakeGateway) -> None:
    for call in ("sandbox_get", "sandbox_delete", "sandbox_download", "sandbox_run"):
        monkeypatch.setattr(
            f"kew.openshell.OpenShellClient.{call}",
            lambda _client, *args, _call=call, **kwargs: getattr(gateway, _call)(
                *args, **kwargs
            ),
        )


def _openshell_pending_run(
    *, exec_over: bool = True, started_at: Any = None
) -> RunRecord:
    """A pending row shaped the way ``openshell_launch`` records one.

    The sandbox NAME is the container identity, and the container-id column
    carries the GATEWAY id the create read back — the evidence recovery
    compares before it touches the sandbox.
    """
    return RunRecord(
        run_id="orphan-run",
        issue_num=1010,
        item_id="1010",
        branch="agent/issue-1010",
        status="pending",
        exit_code=-1,
        started_at=NOW if started_at is None else started_at,
        container_name=_SANDBOX,
        container_id=_SANDBOX_ID,
        container_runtime="openshell",
        attempt_pgid=2**31 - 1 if exec_over else 1,
    )


def _make_contained_checkout(base: Path, item_id: str) -> Path:
    """The checkout shape a CONTAINED dispatch records for itself.

    ``dispatch_core._materialize_checkout`` clones into a
    ``kew-sandbox-<slug>-<random>`` temp directory and that clone is what gets
    uploaded to the sandbox, so it — not ``<worktree_base>/agent/issue-<slug>``
    — is the directory a recovery has to bring the sandbox's bytes back into.
    """
    from kew.worktree import write_checkout_generation

    checkout = base / f"kew-sandbox-{item_id}-ab12cd"
    checkout.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch", f"agent/issue-{item_id}", str(checkout)],
        check=True,
        capture_output=True,
    )
    write_checkout_generation(checkout)
    return checkout


def _openshell_restart_case(
    store: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway: _FakeGateway,
    *,
    bind: bool = True,
    publish: str = "checkout",
    nodes: Sequence[str] = ("1010",),
) -> tuple[DispatchConfig, Path, Any]:
    """One contained dispatch whose sandbox outlived its agent.

    The run LAUNCHED from a temp-directory clone, nowhere under
    ``branches.worktree_base``: that is the shape every OpenShell dispatch
    actually has, because the sandbox is created from the standalone clone
    ``_materialize_checkout`` makes.

    ``bind`` writes the run's durable launch binding for that clone, which is
    what makes it a dispatch with an attested checkout; ``publish`` picks which
    of the two events carries it. The returned path is the clone, not the
    recovery destination: :func:`_host_checkout` is where the work comes back
    to.
    """
    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    config.publication.publish = publish
    checkout = _make_contained_checkout(tmp_path / "containers", "1010")
    _seed_pending_run(
        store,
        "1010",
        "orphan-run",
        pgid=0,
        record=_openshell_pending_run(started_at=NOW - timedelta(hours=1)),
    )
    if bind:
        _bind_checkout_base(store, config, checkout, "orphan-run", "1010")
    _install_gateway(monkeypatch, gateway)
    # The recovery asks for room for a cap-sized checkout (4 GiB) above the
    # 1 GiB floor before it downloads; the test device is not obliged
    # to have it, so the probe is faked rather than made an input.
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=0, used=0, free=64 * 1024**3),
    )
    env = _fx.DriverEnv(
        store=store,
        lock_path=tmp_path / "epic.lock",
        config=config,
        deps=FakeSource(nodes=[_node(nid) for nid in nodes], edges=[]),
        facts=FakeFactsReader(
            issue_facts_by_num={
                int(nid): _facts(int(nid), state="OPEN") for nid in nodes
            }
        ),
        sink=FakeSink(),
    )
    return config, checkout, env


def _host_checkout(tmp_path: Path, item_id: str = "1010") -> Path:
    """Where a gateway-restart recovery brings the sandbox's work back to."""
    return tmp_path / "worktrees" / "agent" / f"issue-{item_id}"


def _wrote_wip(destination: Path) -> None:
    """A download that hands back the sandbox's checkout, work and all.

    What ``openshell sandbox download /work`` returns is the directory that
    was uploaded: a standalone clone with its own ``.git``, on the agent
    branch, carrying whatever the agent wrote.
    """
    subprocess.run(
        ["git", "init", "--initial-branch", "agent/issue-1010", str(destination)],
        check=True,
        capture_output=True,
    )
    (destination / "wip.txt").write_text("agent work\n", encoding="utf-8")


def _lands_one_entry_of_two(destination: Path) -> None:
    """A download whose merge gets one entry in and cannot carry the other.

    A named pipe is the entry no copy can carry whatever uid the tests run as
    — ``shutil.copy2`` refuses a special file outright — while the ordinary
    file beside it is copied first and stays.
    """
    (destination / "landed.txt").write_text("agent work\n", encoding="utf-8")
    os.mkfifo(destination / "pipe")


def _wrote_detached_wip(destination: Path) -> None:
    """A sandbox handed back on a DETACHED HEAD, which is a state agents reach."""
    _wrote_wip(destination)
    for argv in (
        ["add", "-A"],
        [
            "-c",
            "user.email=kew@example.invalid",
            "-c",
            "user.name=kew",
            "commit",
            "-m",
            "wip",
        ],
        ["checkout", "--detach"],
    ):
        subprocess.run(
            ["git", "-C", str(destination), *argv], check=True, capture_output=True
        )
    (destination / "wip.txt").write_text("agent work\n", encoding="utf-8")


def test_a_reservation_whose_checkout_refuses_holds_its_node_not_the_tick(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One unidentifiable checkout must not take the reconciler down with it."""
    from kew.graph.driver.tick import _reconcile_reservations

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    (worktree / ".git" / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
    _seed_pending_run(store, "1010", "host-run", pgid=0)
    store.save(
        RunRecord(
            run_id="host-run",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="pending",
            exit_code=-1,
            started_at=NOW - timedelta(hours=1),
        )
    )

    assert _reconcile_reservations(
        EPIC, store, config, now=NOW, liveness=lambda _run: False
    ) == {"1010"}

    [hold] = store.list_epic_holds(EPIC)
    assert hold.item_id == "1010"
    assert hold.reason.startswith("preexisting_worktree_refused: ")
    assert (worktree / "wip.txt").read_text(encoding="utf-8") == "preserve me\n"


def test_a_pseudo_epic_reservation_refusal_is_logged_and_never_held(
    tmp_path: Path,
    store: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hold row is per item; a pseudo-epic must not take the item's only one."""
    from kew.graph.driver.tick import _reconcile_reservations
    from kew.pseudo_epics import DELEGATION_EPIC_REF

    config = _config()
    config.branches.worktree_base = str(tmp_path / "worktrees")
    worktree = _make_dirty_worktree(tmp_path / "worktrees", "1010")
    (worktree / ".git" / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
    # The run has to be provably dead for the reconciler to reach its checkout
    # at all.
    _seed_pending_run(store, "1010", "host-run", pgid=0, epic_ref=DELEGATION_EPIC_REF)
    store.save(
        RunRecord(
            run_id="host-run",
            issue_num=1010,
            item_id="1010",
            branch="agent/issue-1010",
            status="pending",
            exit_code=-1,
            started_at=NOW - timedelta(hours=1),
        )
    )

    with caplog.at_level(logging.ERROR, logger="kew.graph.driver.tick"):
        assert _reconcile_reservations(
            DELEGATION_EPIC_REF, store, config, now=NOW, liveness=lambda _run: False
        ) == {"1010"}

    assert "could not be reconciled" in caplog.text
    assert store.list_all_epic_holds() == []
    assert (worktree / "wip.txt").read_text(encoding="utf-8") == "preserve me\n"


class _DriverCrash(BaseException):
    """The driver dying between two writes: nothing after it runs."""


@pytest.mark.parametrize("change", ["deleted", "replaced", "cleaned"])
def test_a_checkout_changed_between_finalize_and_recovery_keeps_the_reservation(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The driver dies after finalizing a dirty orphan and before recording its
    continuation. If the checkout is then deleted, replaced or
    cleaned, recovery can no longer prove what the run left: the reservation
    is kept and the node is held, never released over unaccounted work."""
    from kew.graph.driver import tick
    from kew.worktree import write_checkout_generation

    config, worktree, reservation, run = _orphan_recovery_case(store, tmp_path)
    # The canonical walker fetches the remote base; the fake reads the bytes.
    monkeypatch.setattr(
        "kew.dispatch_core.publication_remote", lambda _repo: "/host/origin.git"
    )
    monkeypatch.setattr(
        "kew.dispatch_core.checkout_changed_paths",
        lambda checkout, **_k: ("wip.txt",) if (checkout / "wip.txt").exists() else (),
    )
    record = store.record_continuation

    def crash(*_args: Any, **_kwargs: Any) -> Any:
        raise _DriverCrash

    monkeypatch.setattr(store, "record_continuation", crash)
    with pytest.raises(_DriverCrash):
        tick._reconcile_dead_pending(store, config, reservation, run, now=NOW)
    monkeypatch.setattr(store, "record_continuation", record)
    finalized = store.get(run.run_id)
    assert finalized is not None
    assert finalized.error_category == "orphaned_pending_preserved"
    assert store.list_continuations(EPIC) == []

    if change == "deleted":
        shutil.rmtree(worktree)
    elif change == "replaced":
        write_checkout_generation(worktree)
    else:
        worktree.joinpath("wip.txt").unlink()

    reserved = tick._reconcile_reservations(
        EPIC, store, config, now=NOW, liveness=lambda _run: False
    )

    assert reserved == {"1010"}
    assert store.list_epic_reservations(EPIC) == [reservation]
    assert store.list_continuations(EPIC) == []
    assert [h.item_id for h in store.list_epic_holds(EPIC)] == ["1010"]
