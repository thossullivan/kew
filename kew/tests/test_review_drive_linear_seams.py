"""Boundary tests for mixed-runner review, external verify, occupancy, and Linear."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from support.kew_published import published_by_kew

from kew.config import DispatchConfig
from kew.drive_merge import Candidate, DriveMerger, _CombinedVerify
from kew.graph.adapters.linear_facts import LinearFactsReader
from kew.graph.adapters.linear_native import ReconcilingSource
from kew.graph.build import build_graph
from kew.graph.domain import Graph, Node, NodeStatus
from kew.graph.driver.facts import GitHubFactsReader
from kew.graph.driver.merge import _do_merge
from kew.graph.driver.pre_review_gate import HELD_OUT_HALF, _Half, _runnable_halves
from kew.graph.driver.review_launcher import review_model
from kew.graph.driver.tick import _reconcile_merged_linear
from kew.graph.port import DependencySource
from kew.linear.tracker import LinearTracker
from kew.merge_verify import effective_verify_commands, run_mutation_report
from kew.pseudo_epics import REVIEW_EPIC_REF, external_pr_item_id
from kew.review_contract import _result_event_refusal
from kew.review_occupancy import review_container_names, review_occupant
from kew.review_stream import (
    STREAM_VERDICT_RUNNERS,
    VERDICT_BEGIN,
    VERDICT_END,
    ReviewResultCapture,
)
from kew.run_store import RunRecord, SqliteRunStore
from kew.service.dispatch_plan import _review_model
from kew.standalone_review import run_standalone_review


def test_mixed_runner_review_model_and_fx_verdict_stream() -> None:
    mixed = DispatchConfig.model_validate(
        {
            "agent": {"runner": "fx", "model": "openrouter/openai/gpt-5"},
            "review": {"adversarial": True},
        }
    )
    assert review_model(mixed) == ""
    assert _review_model(mixed, "claude-code")[0] == ""

    inferred_codex = DispatchConfig.model_validate(
        {
            "agent": {"model": "gpt-5"},
            "review": {"adversarial": True},
        }
    )
    assert review_model(inferred_codex) == ""
    assert _review_model(inferred_codex, "claude-code")[0] == ""

    inferred_claude = DispatchConfig.model_validate(
        {
            "agent": {"model": "claude-opus-4-6"},
            "review": {"adversarial": True, "runner": "fx"},
        }
    )
    assert review_model(inferred_claude) == ""
    assert _review_model(inferred_claude, "fx")[0] == ""

    matched = DispatchConfig.model_validate(
        {
            "agent": {"runner": "fx", "model": "openrouter/openai/gpt-5"},
            "review": {"adversarial": True, "runner": "fx"},
        }
    )
    assert "fx" in STREAM_VERDICT_RUNNERS
    assert review_model(matched) == "openrouter/openai/gpt-5"
    assert _review_model(matched, "fx")[0] == "openrouter/openai/gpt-5"

    verdict_json = json.dumps({"verdict": "READY", "findings": []})
    fx_ok = json.dumps(
        {
            "type": "result",
            "exit_code": 0,
            "final_output": f"{VERDICT_BEGIN}\n{verdict_json}\n{VERDICT_END}",
        }
    )
    capture = ReviewResultCapture()
    capture.observe(fx_ok + "\n")
    payload = capture.as_json()
    assert payload["is_error"] is False
    assert payload["subtype"] == "success"
    assert payload["verdict_block"] == verdict_json
    assert _result_event_refusal(payload) is None

    fx_err = json.dumps(
        {"type": "result", "exit_code": 1, "error": "boom", "final_output": ""}
    )
    err_capture = ReviewResultCapture()
    err_capture.observe(fx_err + "\n")
    err_payload = err_capture.as_json()
    assert err_payload["is_error"] is True
    assert err_payload["subtype"] == "error"
    assert _result_event_refusal(err_payload) is not None


def test_sandboxed_remediation_preflight_skips_host_binary_and_threads_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kew.graph.driver.review_launcher import _remediation_preflight_failure
    from kew.runners import resolve_runner

    cfg = DispatchConfig.model_validate(
        {
            "agent": {"runner": "fx", "model": "openrouter/openai/gpt-5"},
            "inference_transport": {
                "mode": "switchyard",
                "switchyard": {
                    "endpoint": "http://127.0.0.1:8790",
                    "route": "default",
                    "expected_version": "0.1.0",
                },
            },
            "sandbox": {"enabled": True, "runtime": "docker"},
        }
    )
    resolved = resolve_runner(cfg)
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    monkeypatch.setattr("kew.sandbox.detect_runtime_cached", lambda _sb: "docker")
    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        assert (
            _remediation_preflight_failure(
                cfg,
                runner=resolved.runner.name,
                store=store,
                runner_obj=resolved.runner,
                model=resolved.model,
            )
            is None
        )


def test_standalone_review_reconciles_dead_reservations_and_guards_external_ownership(
    tmp_path: Path,
) -> None:
    cfg = DispatchConfig.model_validate(
        {
            "review": {"adversarial": True, "blocking": True},
            "logging": {"dir": str(tmp_path / "logs")},
        }
    )
    base_now = datetime.now(UTC)
    now = base_now + timedelta(hours=5)
    head = "a" * 40
    item_ext = external_pr_item_id(412)

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        assert store.reserve_epic_node_item(REVIEW_EPIC_REF, item_ext, "live-rev")
        store.save(
            RunRecord(
                run_id="live-rev",
                issue_num=0,
                item_id=item_ext,
                branch="feat/external-change",
                status="pending",
                exit_code=0,
                started_at=base_now,
                run_kind="adversarial_review",
            )
        )
        assert "kew-external-pr-412" in review_container_names(412, (item_ext,))
        assert (
            review_occupant(
                412,
                items=(),
                config=cfg,
                store=store,
                now=base_now + timedelta(seconds=10),
            )
            is not None
        )
        store.save(
            RunRecord(
                run_id="live-rev",
                issue_num=0,
                item_id=item_ext,
                branch="feat/external-change",
                status="failed",
                exit_code=1,
                started_at=base_now,
                finished_at=base_now + timedelta(seconds=20),
                run_kind="adversarial_review",
            )
        )

        published_by_kew(store, item="7", branch="agent/issue-7", head=head)
        owned_pr = {
            "state": "OPEN",
            "headRefName": "agent/issue-7",
            "headRefOid": head,
            "baseRefName": "main",
            "url": "https://github.com/o/r/pull/70",
        }
        refused = run_standalone_review(
            70,
            config=cfg,
            store=store,
            repo="o/r",
            repo_root=tmp_path,
            reviewer_launcher=None,
            remediator=None,
            pr_reader=lambda _n, _r: owned_pr,
            labels_reader=lambda _i, _r: [],
            external=True,
            now=now,
        )
        assert refused.exit_code == 2
        assert "already owned by kew" in refused.message
        assert store.list_epic_reservations(REVIEW_EPIC_REF) == []


def test_external_repo_verify_skips_monorepo_mutation_and_held_out(
    tmp_path: Path,
) -> None:
    (tmp_path / "kew").mkdir()
    cfg = DispatchConfig.model_validate(
        {
            "commands": {"ci": "pytest -q"},
            "verify": {"held_out_before_review": True},
        }
    )
    cfg.verify.host = "gcp"
    assert effective_verify_commands(cfg, tmp_path) == ("pytest -q",)

    report = run_mutation_report(
        cfg,
        store=None,
        merged_sha="a" * 40,
        base_sha="b" * 40,
        pr_number=12,
        repo_root=tmp_path,
    )
    assert report is not None
    assert report.outcome == "skipped"

    results: list[_Half] = []
    halves = _runnable_halves(cfg, tmp_path, (), results)
    assert HELD_OUT_HALF not in halves
    assert any(h.name == HELD_OUT_HALF and h.kind == "skipped" for h in results)

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        gh_calls: list[list[str]] = []

        def record_gh(cmd: list[str], **_kwargs: Any) -> Any:
            gh_calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        merger = DriveMerger(
            config=cfg,
            store=store,
            repo="o/r",
            repo_root=tmp_path,
            reader=lambda: None,  # type: ignore[arg-type, return-value]
            provider="github",
            run=record_gh,
        )
        verifier = _CombinedVerify(
            rule=cfg.drive.merge,
            run=record_gh,
            verify=lambda *_args, **_kwargs: None,
            verified=("b" * 40, "a" * 40),
        )
        merger._queue_report(Candidate("1", "e", "a" * 40), 12, verifier)
        assert merger.reports == []

        from kew.drive_merge import (
            REPORT_DROPPED_EVENT,
            REPORT_QUEUED_EVENT,
            PendingReport,
        )

        queue = merger._report_queue()
        queue.add(PendingReport("1", 12, "b" * 40, "a" * 40))
        assert queue.owed() == []

        queue._record(
            REPORT_QUEUED_EVENT,
            PendingReport("1", 12, "b" * 40, "a" * 40),
            strict=True,
        )
        assert len(queue.owed()) == 1
        queue.run_owed()
        assert queue.owed() == []
        assert gh_calls == []
        assert len(store.list_audit_events(event=REPORT_DROPPED_EVENT)) == 1

    bare_ext = DispatchConfig.model_validate(
        {"commands": {"ci": ""}, "verify": {"held_out_before_review": True}}
    )
    bare_ext.verify.host = "gcp"
    bare_results: list[_Half] = []
    assert HELD_OUT_HALF not in _runnable_halves(bare_ext, tmp_path, (), bare_results)
    assert any(h.name == HELD_OUT_HALF and h.kind == "skipped" for h in bare_results)


class _FakeLinearClient:
    def __init__(self) -> None:
        self.mutation_outcome_ambiguous = False
        self.updates: list[dict[str, Any]] = []
        self.closed: set[str] = set()

    def execute(self, query: str, variables: dict[str, Any] | None = None) -> Any:
        if "teams(" in query:
            return {
                "teams": {
                    "nodes": [
                        {
                            "states": {
                                "nodes": [
                                    {
                                        "id": "st-done",
                                        "name": "Done",
                                        "type": "completed",
                                    },
                                    {
                                        "id": "st-wip",
                                        "name": "In Progress",
                                        "type": "started",
                                    },
                                ]
                            }
                        }
                    ]
                }
            }
        if "issueUpdate" in query:
            self.updates.append(dict(variables or {}))
            return {"issueUpdate": {"success": True, "issue": {"id": "SFD-1"}}}
        if "issue(" in query:
            item = str((variables or {}).get("id") or "")
            if item in self.closed:
                return {
                    "issue": {
                        "state": {"name": "Done", "type": "completed"},
                        "labels": {"nodes": []},
                    }
                }
            return {
                "issue": {
                    "state": {"name": "In Progress", "type": "started"},
                    "labels": {"nodes": []},
                }
            }
        return {}


class _CountingSource(DependencySource):
    def __init__(self) -> None:
        self.calls = 0

    def list_epic_nodes(self, epic_ref: str) -> list[Node]:
        self.calls += 1
        return [
            Node(id="SFD-1", title="One", status=NodeStatus.TODO, epic_ref=epic_ref)
        ]

    def list_edges(self, nodes: list[Node]) -> list[Any]:
        return []

    def status_of(self, node_id: str) -> NodeStatus | None:
        return NodeStatus.TODO


def test_linear_facts_fallback_merge_settlement_and_reconciling_source_liveness(
    tmp_path: Path,
) -> None:
    fresh_calls: list[int] = []

    def fake_gh(cmd: list[str], **_kwargs: Any) -> Any:
        if cmd[:3] == ["gh", "pr", "view"]:
            fresh_calls.append(int(cmd[3]))
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"number": int(cmd[3]), "state": "MERGED"}),
                stderr="",
            )
        if cmd[:3] == ["gh", "pr", "merge"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="already merged")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        linear_client = _FakeLinearClient()
        reader = LinearFactsReader(
            linear_client,  # type: ignore[arg-type]
            store,
            "o/r",
            run=fake_gh,
        )
        reader._prepared = True
        reader._pr_by_number[99] = {"number": 99, "state": "OPEN"}

        missed = reader.pr_facts(77)
        assert missed["state"] == "MERGED"
        assert fresh_calls == [77]

        def partial_rest_gh(cmd: list[str], **_kwargs: Any) -> Any:
            if cmd[:4] == ["gh", "api", "--method", "GET"]:
                if cmd[4].endswith("/pulls/101"):
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps(
                            {
                                "number": 101,
                                "state": "closed",
                                "merged_at": "2026-12-12T12:00:00Z",
                            }
                        ),
                        stderr="",
                    )
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")

        real_gh_reader = GitHubFactsReader("o/r", run=partial_rest_gh)
        partial_resolved = real_gh_reader.pr_facts_for_urls(
            [
                "https://github.com/o/r/pull/101",
                "https://github.com/o/r/pull/404",
                "https://github.com/other/repo/pull/999",
            ]
        )
        assert partial_resolved is not None
        assert list(partial_resolved) == ["https://github.com/o/r/pull/101"]
        assert partial_resolved["https://github.com/o/r/pull/101"]["state"] == "MERGED"

        closed_items: list[str] = []

        def _close_item(item_id: str) -> None:
            closed_items.append(item_id)
            linear_client.closed.add(item_id)

        tracker_stub = SimpleNamespace(close=_close_item)
        verdict = _do_merge(
            "SFD-1",
            item_id="SFD-1",
            facts_key="SFD-1",
            pr_number=99,
            head_oid="a" * 40,
            reviewer="alice",
            actor_type="human",
            permission="ADMIN",
            provider="linear",
            tracker=tracker_stub,  # type: ignore[arg-type]
            reader=reader,  # type: ignore[arg-type]
            store=store,
            run=fake_gh,
            repo="o/r",
            pending_review_label="pending-review",
        )
        assert verdict.action == "skip"
        assert verdict.reason == "already-merged-out-of-band"
        assert closed_items == ["SFD-1"]
        assert 99 in fresh_calls

        now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        graph = Graph(
            nodes=[
                Node(
                    id="SFD-1",
                    title="Persisted",
                    status=NodeStatus.TODO,
                    epic_ref="epic:test",
                ),
                Node(
                    id="SFD-2",
                    title="Unresolved",
                    status=NodeStatus.TODO,
                    epic_ref="epic:test",
                ),
                Node(
                    id="SFD-3",
                    title="BranchLinked",
                    status=NodeStatus.TODO,
                    epic_ref="epic:test",
                ),
            ],
            edges=[],
        )
        store.save(
            RunRecord(
                run_id="r1",
                issue_num=0,
                item_id="SFD-1",
                branch="agent/issue-sfd-1",
                status="success",
                exit_code=0,
                started_at=now,
                finished_at=now,
                pr_url="https://github.com/o/r/pull/101",
            )
        )
        store.save(
            RunRecord(
                run_id="r2",
                issue_num=0,
                item_id="SFD-2",
                branch="agent/issue-sfd-2",
                status="success",
                exit_code=0,
                started_at=now,
                finished_at=now,
                pr_url="https://github.com/o/r/pull/102",
            )
        )

        class _PartialFacts(GitHubFactsReader):
            def pr_facts_for_urls(self, urls: list[str]) -> dict[str, dict[str, Any]]:
                return {"https://github.com/o/r/pull/101": {"state": "MERGED"}}

            def pr_candidates_for_branch(self, branch: str) -> list[dict[str, Any]]:
                if branch == "agent/issue-sfd-3":
                    return [{"number": 103, "state": "MERGED"}]
                return []

        reconciled_closed: list[str] = []
        settled = _reconcile_merged_linear(
            graph,
            provider="linear",
            facts=_PartialFacts("o/r"),
            store=store,
            tracker=SimpleNamespace(close=reconciled_closed.append),  # type: ignore[arg-type]
            config=DispatchConfig.model_validate({"tracker": {"type": "linear"}}),
            now=now,
        )
        assert set(settled) == {"SFD-1", "SFD-3"}
        assert set(reconciled_closed) == {"SFD-1", "SFD-3"}

        from kew.run_store import TrackerEvent

        store.record_tracker_event(
            TrackerEvent(
                delivery_id="old-wh",
                source="linear",
                event_type="Issue",
                action="update",
                entity_id="SFD-1",
                webhook_timestamp=None,
                payload="{}",
            )
        )
        inner = _CountingSource()
        clock_now = [datetime.now(UTC) + timedelta(days=2)]
        src = ReconcilingSource(
            inner,
            store=store,
            reconcile_interval_seconds=600,
            clock=lambda: clock_now[0],
            webhook_liveness_seconds=3600,
        )
        build_graph(src, "E")
        build_graph(src, "E")
        assert inner.calls == 2

        store.record_tracker_event(
            TrackerEvent(
                delivery_id="fresh-wh",
                source="linear",
                event_type="Issue",
                action="update",
                entity_id="SFD-1",
                webhook_timestamp=None,
                payload="{}",
            )
        )
        clock_now[0] = datetime.now(UTC) + timedelta(seconds=5)
        build_graph(src, "E")
        calls_cached = inner.calls
        build_graph(src, "E")
        assert inner.calls == calls_cached

        linear_cfg = DispatchConfig.model_validate(
            {"tracker": {"type": "linear", "linear": {"team": "SFD"}}}
        )
        tracker = LinearTracker(
            linear_cfg,
            _FakeLinearClient(),  # type: ignore[arg-type]
            on_write=store.invalidate_epic_graph_cache,
        )
        tracker.close("SFD-1")
        build_graph(src, "E")
        assert inner.calls == calls_cached + 1
