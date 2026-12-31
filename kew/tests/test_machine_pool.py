"""Exercise machine admission across processes, launch boundaries and ledgers."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from dispatch_owner_fixture import admission_owner as admission_owner
from pydantic import ValidationError
from support.checkout_generations import fixture_checkout_generation
from support.driver_fakes import (
    EPIC,
    NOW,
    REPO,
    FakeFactsReader,
    FakeSink,
    FakeSource,
    _facts,
    _node,
)
from support.gate_path_repo import make_pr_repo
from support.gh_fakes import FakeGh, GhProcessBoundary
from support.host_stream import StreamRunner
from support.verify_lease_holder import probe_in_progress

from kew import subprocess_utils, work_dirs
from kew.config import DispatchConfig, ParallelConfig, ProjectConfig, load_config
from kew.dispatch_core import execute_dispatch, run_tracked_agent
from kew.graph.driver.facts import NodeFacts
from kew.graph.driver.review_detach import (
    DetachedReview,
    held_reservation,
    holding_reservation,
    launch_detached,
    run_detached_review,
)
from kew.graph.driver.review_stage import ReviewStageOutcome, _DueNode
from kew.graph.driver.tick import _yielding_to_verify, advance
from kew.machine_pool import (
    MachineSlotBusy,
    held_machine_slot,
    hold_machine_slot,
    machine_slot_available,
    machine_slot_deferral,
)
from kew.pseudo_epics import REVIEW_EPIC_REF
from kew.run_store import REVIEW_STAGE_RUN_KIND, SqliteRunStore
from kew.tracking import DispatchResult
from kew.waits import HOST_RESTART_CONTINUE, HOST_RESTART_DIRTY_EVENT

DELIVERY = "KEW_MACHINE_DELIVERY_SLOTS"
REVIEW = "KEW_MACHINE_REVIEW_SLOTS"

_HOLDER = """
import os
import sys
from kew.machine_pool import hold_machine_slot

with hold_machine_slot(sys.argv[1]):
    print("held", flush=True)
    if sys.stdin.readline() == "exec\\n":
        code = 'import sys; print("execed", flush=True); sys.stdin.read()'
        os.execv(sys.executable, [sys.executable, "-c", code])
"""


@pytest.fixture(autouse=True)
def _isolate_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DELIVERY, raising=False)
    monkeypatch.delenv(REVIEW, raising=False)
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "python", sys.executable)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SqliteRunStore]:
    with SqliteRunStore(str(tmp_path / "runs.db"), project_root=tmp_path) as ledger:
        yield ledger


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> DispatchConfig:
    tools = subprocess_utils.TOOL_PATHS
    subprocess_utils.ensure_tool("git")
    monkeypatch.setitem(tools, "gh", "gh")
    monkeypatch.setattr(
        subprocess_utils, "subprocess", GhProcessBoundary(FakeGh(), tool_paths=tools)
    )
    return DispatchConfig(
        project=ProjectConfig(repo=REPO),
        parallel=ParallelConfig(
            max_workers=4, machine_delivery_slots=0, machine_review_slots=1
        ),
    )


@contextmanager
def _held(kind: str = "dispatch") -> Iterator[subprocess.Popen[str]]:
    with subprocess_utils.popen(
        ["python", "-c", _HOLDER, kind],
        stdin=subprocess.PIPE,
        start_new_session=True,
    ) as child:
        assert child.stdout is not None and child.stdin is not None
        try:
            assert child.stdout.readline() == "held\n"
            yield child
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                raise


def _lease(lane: str, slot: int = 0) -> Path:
    return work_dirs.configured_root() / "locks" / f"machine-{lane}-{slot}.lease"


def test_unconfigured_pool_is_inert() -> None:
    config = DispatchConfig()
    assert config.parallel.machine_delivery_slots is None
    assert config.parallel.machine_review_slots is None
    with hold_machine_slot("dispatch", config=config) as slot:
        assert slot is held_machine_slot() is None
        assert machine_slot_available("review_stage")
        assert machine_slot_deferral("dispatch", config=config) is None
    assert not work_dirs.configured_root().exists()


@pytest.mark.parametrize("lane", ["delivery", "review"])
def test_slot_counts_require_nonnegative_integers(
    lane: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    field = f"machine_{lane}_slots"
    variable = f"KEW_{field.upper()}"
    for value in (-1, True, False):
        with pytest.raises(ValidationError):
            ParallelConfig.model_validate({field: value})
    for raw in ("-1", "true"):
        monkeypatch.setenv(variable, raw)
        with pytest.raises(ValueError, match=variable):
            machine_slot_available("review")


def test_environment_overrides_both_configured_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "kew.toml"
    path.write_text("[parallel]\nmachine_delivery_slots=1\nmachine_review_slots=0\n")
    config = load_config(path, env={})
    assert machine_slot_available("dispatch", config=config)
    monkeypatch.setenv(DELIVERY, "0")
    monkeypatch.setenv(REVIEW, "1")
    loaded = load_config(path).parallel
    assert (loaded.machine_delivery_slots, loaded.machine_review_slots) == (0, 1)
    assert not machine_slot_available("dispatch", config=config)
    assert machine_slot_available("review_stage", config=config)
    with pytest.raises(MachineSlotBusy), hold_machine_slot("dispatch", config=config):
        pytest.fail("zero delivery slots admitted a dispatch")
    monkeypatch.delenv(DELIVERY)
    assert not machine_slot_available("dispatch")
    assert not work_dirs.configured_root().exists()


def test_delivery_lease_survives_kill_and_stale_metadata_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DELIVERY, "1")
    path = _lease("delivery")
    record = path.with_suffix(".lease.json")
    with _held() as child:
        inode = path.stat().st_ino
        assert json.loads(record.read_text())["pid"] == child.pid
        assert not machine_slot_available("dispatch")
        with pytest.raises(MachineSlotBusy), hold_machine_slot("dispatch"):
            pytest.fail("two workers took one slot")
        child.kill()
        child.wait()
        assert record.exists()
        assert machine_slot_available("dispatch")
    with hold_machine_slot("dispatch"):
        assert json.loads(record.read_text())["pid"] == os.getpid()
    assert path.stat().st_ino == inode
    with probe_in_progress(path):
        assert machine_slot_available("dispatch")


def test_slot_records_its_owner_until_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DELIVERY, "1")
    record = _lease("delivery").with_suffix(".lease.json")
    with hold_machine_slot("dispatch", repo=REPO, run_id="run") as slot:
        assert slot is not None
        assert fcntl.fcntl(slot.fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC
        data = json.loads(record.read_text())
        assert data.pop("started_at")
        assert data == dict(
            pid=os.getpid(),
            lane="delivery",
            slot=0,
            run_kind="dispatch",
            repo=REPO,
            run_id="run",
        )
    assert not record.exists()


def test_exec_releases_the_slot_while_the_replacement_process_lives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DELIVERY, "1")
    with _held() as child:
        assert not machine_slot_available("dispatch")
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write("exec\n")
        child.stdin.flush()
        assert child.stdout.readline() == "execed\n"
        assert machine_slot_available("dispatch")
        with hold_machine_slot("dispatch") as slot:
            assert slot is not None and child.poll() is None


def test_full_delivery_lane_preserves_review_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DELIVERY, "2")
    monkeypatch.setenv(REVIEW, "1")
    with _held() as first, _held() as second:
        for index, child in enumerate((first, second)):
            record = _lease("delivery", index).with_suffix(".lease.json")
            assert json.loads(record.read_text())["pid"] == child.pid
        assert not machine_slot_available("dispatch")
        assert not machine_slot_available("acceptance_author")
        for kind in (
            "review_stage",
            "adversarial_review",
            "review_remediation",
            "ci_fix",
            "resolve",
            "review",
        ):
            with hold_machine_slot(kind) as slot:
                assert slot is not None and (slot.lane, slot.slot) == ("review", 0)
                assert _lease("review").with_suffix(".lease.json").exists()
        with _held("review_stage"):
            assert not machine_slot_available("resolve")
            with pytest.raises(MachineSlotBusy), hold_machine_slot("ci_fix"):
                pytest.fail("a repair exceeded both limits")


def test_review_prefers_its_lane_then_borrows_free_delivery_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DELIVERY, "1")
    monkeypatch.setenv(REVIEW, "1")
    with _held("review"):
        assert machine_slot_available("dispatch")
        with hold_machine_slot("review_remediation") as slot:
            assert slot is not None and (slot.lane, slot.slot) == ("delivery", 0)


def _tracked(tmp_path: Path, config: DispatchConfig, store: SqliteRunStore) -> None:
    success = DispatchResult(exit_code=0, issue_num=42, log_file=tmp_path / "run.log")
    with patch("kew.dispatch_core.run_agent", return_value=success):
        result = run_tracked_agent(
            prompt="test",
            worktree_dir=tmp_path,
            config=config,
            issue_num=42,
            store=store,
            runner=StreamRunner("claude-code"),
            model="claude-sonnet-4-6",
            branch="agent/issue-42",
        )
    assert result.exit_code == 0


@pytest.mark.usefixtures("admission_owner")
def test_lost_dispatch_race_writes_no_tracked_run_and_requeues_the_workspace(
    tmp_path: Path,
    config: DispatchConfig,
    store: SqliteRunStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DELIVERY, "1")
    with _held():
        with pytest.raises(MachineSlotBusy):
            _tracked(tmp_path, config, store)
        assert store.list_all() == []
        store.reserve_epic_node(EPIC, 42, "reserved")
        outcome = execute_dispatch(
            issue={"number": 42, "title": "Fix widget", "labels": []},
            config=config,
            store=store,
            epic_ref=EPIC,
            expected_reservation_run_id="reserved",
            expected_reservation_generation="reserved",
        )
    assert outcome.launched is False and outcome.exit_code == 1
    assert outcome.changed_files == [] and outcome.category == "requeued_over_cap"
    assert "machine" in outcome.reason
    assert store.list_epic_reservations(EPIC) == []


def _stage(config: DispatchConfig, store: SqliteRunStore) -> DetachedReview:
    spawned: list[DetachedReview] = []
    launch_detached(
        [_DueNode("41", "41", _facts(41, pr_number=7))],
        spawned.append,
        outcome=ReviewStageOutcome(),
        epic_ref=EPIC,
        config=config,
        store=store,
        worker_cap=4,
        max_concurrent=1,
    )
    [review] = spawned
    return review


@pytest.mark.usefixtures("admission_owner")
def test_detached_action_and_nested_agents_share_one_reserved_slot(
    tmp_path: Path,
    config: DispatchConfig,
    store: SqliteRunStore,
) -> None:
    review = _stage(config, store)

    def drive(*args: object, config: DispatchConfig, **kwargs: object) -> None:
        assert held_reservation() == review.run_id
        slot = held_machine_slot()
        assert slot is not None and slot.lane == "review"
        record = json.loads(slot.path.with_suffix(".lease.json").read_text())
        assert (record["run_id"], record["repo"]) == (review.run_id, REPO)
        assert machine_slot_available("dispatch", config=config)
        with hold_machine_slot("dispatch", config=config) as nested:
            assert nested is slot
        _tracked(tmp_path, config, store)

    assert run_detached_review(review, drive=partial(drive, config=config), store=store)
    assert held_machine_slot() is None and held_reservation() is None
    assert store.get(review.run_id).status == "success"
    assert store.list_epic_reservations(REVIEW_EPIC_REF) == []
    with holding_reservation("outer"):
        with hold_machine_slot("dispatch", config=config) as slot:
            assert slot is None
        _tracked(tmp_path, config, store)
        with hold_machine_slot("review_stage", config=config) as stage:
            assert stage is not None
    assert len(store.list_by_issue(42)) == 2


@pytest.mark.usefixtures("admission_owner")
def test_lost_review_race_frees_reservation_without_failing_the_node(
    config: DispatchConfig,
    store: SqliteRunStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REVIEW, "1")
    review = _stage(config, store)
    with _held("review_stage"):
        assert not run_detached_review(
            review,
            drive=lambda *a, **kw: pytest.fail("ran without a slot"),
            config=config,
            store=store,
        )
    [row] = store.list_all()
    assert (row.status, row.exit_code, row.error_category) == (
        "refused",
        2,
        "requeued_over_cap",
    )
    assert row.finished_at is not None
    assert store.list_epic_reservations(REVIEW_EPIC_REF) == []
    assert store.list_epic_holds(EPIC) == []
    assert store.list_epic_retries(EPIC) == []


def _arm_continuation(store: SqliteRunStore, checkout: Path) -> None:
    store.record_continuation(
        EPIC,
        "43",
        "interrupted",
        "agent/issue-43",
        checkout,
        checkout_generation=fixture_checkout_generation(checkout),
    )
    store.append_audit_event(
        timestamp=NOW.isoformat(),
        event=HOST_RESTART_DIRTY_EVENT,
        item_id="43",
        run_id="interrupted",
        payload={
            "epic_ref": EPIC,
            "outcome": HOST_RESTART_CONTINUE,
            "original_run_id": "interrupted",
        },
    )


def test_tick_withholds_dispatch_and_launches_review_when_its_lane_opens(
    tmp_path: Path,
    config: DispatchConfig,
    store: SqliteRunStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DELIVERY, "2")
    monkeypatch.setenv(REVIEW, "1")
    repo, head = make_pr_repo(tmp_path, "widget.py")
    monkeypatch.chdir(repo)
    _arm_continuation(store, repo)
    config.review.adversarial = True
    sink = FakeSink()
    spawned: list[DetachedReview] = []

    def tick() -> dict[str, str]:
        result = advance(
            EPIC,
            config=config,
            store=store,
            deps=FakeSource([_node("41"), _node("42"), _node("43")], []),
            facts=FakeFactsReader(
                issue_facts_by_num={
                    41: _facts(41, pr_number=7, head_oid=head),
                    42: _facts(42),
                    43: _facts(43),
                },
                pr_facts_by_num={
                    7: {
                        "number": 7,
                        "state": "OPEN",
                        "headRefOid": head,
                        "mergeStateStatus": "CLEAN",
                    },
                },
            ),
            dispatch_sink=sink,
            max_parallel=4,
            now=NOW,
            lock_path=tmp_path / "epic.lock",
            approvers=["human"],
            repo=REPO,
            review_detacher=spawned.append,
        )
        assert result.dispatched == () and sink.calls == [] and sink.continued == []
        assert store.list_epic_reservations(EPIC) == []
        waiting = {w.node_id: w.reason for w in result.waiting}
        assert "deferred: machine " in waiting["42"]
        assert "deferred: machine " in waiting["43"]
        assert store.list_audit_events(event="continuation_claimed") == []
        return waiting

    with _held(), _held():
        with _held("review_stage"):
            assert tick()["41"].startswith("deferred: machine ")
            assert not spawned
            assert store.list_epic_reservations(REVIEW_EPIC_REF) == []
            assert store.list_all() == []
        tick()
        [review] = spawned
        assert review.item_id == "41"
        [reservation] = store.list_epic_reservations(REVIEW_EPIC_REF)
        [stage] = store.list_all()
        assert stage.run_kind == REVIEW_STAGE_RUN_KIND
        assert reservation.run_id == stage.run_id == review.run_id


def test_ci_fix_waits_for_capacity_and_tolerates_a_lost_race(
    config: DispatchConfig,
    store: SqliteRunStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REVIEW, "1")
    facts = _facts(41)

    def race(node: NodeFacts) -> bool:
        with _held("review"), hold_machine_slot("ci_fix", config=config):
            pytest.fail("a repair launched after another worker took the last slot")

    dispatch = _yielding_to_verify(race, {"41": facts}, store, config)
    with _held("review"):
        assert not _yielding_to_verify(
            lambda node: pytest.fail("spawned without capacity"), {}, store, config
        )(facts)
    assert not dispatch(facts)
    assert _yielding_to_verify(lambda node: True, {}, store, config)(facts)
