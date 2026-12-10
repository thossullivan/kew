"""ONE needs-you set, and the three things that are not in it."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_service_dashboard import (
    FakeAuditEvent,
    FakeEpicTick,
    FakeRun,
    FakeStore,
    _config,
)

from kew.epic_archive import EPIC_ARCHIVED_EVENT
from kew.run_store import ADVERSARIAL_REVIEW_RUN_KIND, OrphanPRRecord
from kew.service import dashboard, needs_you
from kew.service.attention import (
    QUIET_EXCEPTIONS,
    compose_node_attention,
    needs_a_person,
    work_projection,
)
from kew.service.work import (
    PENDING_RUN_MAX_AGE_S,
    RemoteObservation,
    TrackerItemFact,
    cached_pull_request,
    collect_work_facts,
    compose_work_view,
    pending_run_max_age_s,
    review_in_flight,
)

NOW = datetime(2026, 10, 3, 12, 0, 0, tzinfo=UTC)
EPIC = "launch-fixes"
OTHER = "go-live"
PR = "https://example.invalid/pr/2059"


@dataclass
class _DriverState:
    """A live heartbeat, so no epic in the fixture reads as stalled."""

    epic_ref: str
    last_tick_started_at: str | None
    last_tick_ts: str | None = None
    last_tick_duration_s: float | None = 1.0
    tick_count: int = 12
    interval_s: float | None = 60.0
    last_signal: str = "progressing"


def _node(node_id: str, status: str, **extra: Any) -> dict[str, Any]:
    node = {
        "id": node_id,
        "title": f"node {node_id}",
        "status": status,
        "status_since": "2026-10-02T09:00:00+00:00",
        "url": None,
        "pr_url": None,
        "external": False,
        "stuck": None,
    }
    node.update(extra)
    return node


def _snapshot(epic_ref: str, *nodes: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": 1,
        "epic_ref": epic_ref,
        "signal": "progressing",
        "counts": {},
        "frontier": [],
        "nodes": list(nodes),
        "edges": [],
    }


def _run(item_id: str, **extra: Any) -> FakeRun:
    defaults: dict[str, Any] = {
        "run_id": f"r-{item_id}",
        "issue_num": int(item_id),
        "item_id": item_id,
        "status": "success",
        "started_at": datetime(2026, 10, 2, 8, 0, 0, tzinfo=UTC),
        "finished_at": datetime(2026, 10, 2, 9, 0, 0, tzinfo=UTC),
    }
    defaults.update(extra)
    return FakeRun(**defaults)


def _review_run(item_id: str, *, started_at: datetime | None = None) -> FakeRun:
    """A governed review round kew is reading the artifact with RIGHT NOW.

    Started after the implementation run, which is what makes it the newest row
    on the item, and two hours before ``NOW``: the predicate has an age in it, so
    a round that is still being read has to be a YOUNG pending row and not merely
    a pending one.
    """
    return FakeRun(
        run_id=f"rev-{item_id}",
        issue_num=int(item_id),
        item_id=item_id,
        status="pending",
        run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
        started_at=started_at or (NOW - timedelta(hours=2)),
    )


def _store(
    *,
    nodes: tuple[dict[str, Any], ...] = (),
    other_nodes: tuple[dict[str, Any], ...] = (),
    syncable: tuple[FakeRun, ...] = (),
    runs: tuple[FakeRun, ...] = (),
    orphans: bool = False,
    approval: bool = False,
    holds: tuple[Any, ...] = (),
    rounds: tuple[Any, ...] = (),
) -> FakeStore:
    """Two live epics, plus the waits that belong to no epic at all."""
    return FakeStore(
        audit_events=(
            [
                FakeAuditEvent(
                    event="approval_hold",
                    issue_num=2090,
                    payload={"estimate_usd": 12.5, "basis": "over the per-issue cap"},
                    id=1,
                    timestamp="2026-10-03T10:00:00+00:00",
                )
            ]
            if approval
            else []
        ),
        orphan_prs=(
            [
                OrphanPRRecord(
                    77,
                    "https://example.invalid/pr/77",
                    "agent/77",
                    "branch has no run",
                    datetime(2026, 10, 2, 9, 0, 0, tzinfo=UTC),
                    None,
                )
            ]
            if orphans
            else []
        ),
        syncable=list(syncable),
        all_runs=list(runs),
        epic_holds=list(holds),
        review_rounds=list(rounds),
        epic_refs=[EPIC, OTHER],
        driver_states={
            ref: _DriverState(
                epic_ref=ref,
                last_tick_started_at=NOW.isoformat(),
                last_tick_ts=NOW.isoformat(),
            )
            for ref in (EPIC, OTHER)
        },
        epic_ticks={
            EPIC: FakeEpicTick(snapshot=_snapshot(EPIC, *nodes)),
            OTHER: FakeEpicTick(snapshot=_snapshot(OTHER, *other_nodes)),
        },
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the gh-backed ready queue so nothing here shells out."""
    monkeypatch.setattr(dashboard, "_ready_issues", lambda config: [])
    dashboard._ready_cache.clear()
    dashboard._candidates_cache.clear()
    dashboard._read_failures.clear()


def _join(
    store: FakeStore,
    epic_ref: str,
    nodes: tuple[dict[str, Any], ...],
    *,
    config: Any = None,
) -> Any:
    """The node join the epic's own legend and DAG diamonds are drawn from."""
    return compose_node_attention(
        store,
        config or _config(),
        [str(n["id"]) for n in nodes],
        nodes=nodes,
        epic_ref=epic_ref,
        signal="progressing",
        now=NOW,
    )


def _observed_item(state: str = "open") -> TrackerItemFact:
    """A tracker item somebody actually read. Without one, every verdict that
    would recommend a dispatch degrades to ``remote_unavailable`` first
    (``_source_blocker``), which is a different — and perfectly real —
    exception, and not the one these tests are about."""
    return TrackerItemFact(
        observation=RemoteObservation(
            dimension="tracker_item",
            availability="available",
            provenance="observed",
            observed_at=NOW,
        ),
        state=state,
    )


def _facts(store: FakeStore, item_id: str, **overrides: Any) -> Any:
    """One item's facts, with its own run's cached pull request bound in.

    The projection reads the PR off the run row (``cached_pull_request``), so a
    fact set composed without it has an UNOBSERVED artifact and every judgment
    verdict degrades to "go and look" — honest, and not the state under test.
    """
    pr = next(
        (cached_pull_request(r) for r in store.list_by_item(item_id) if r.pr_url), None
    )
    facts = collect_work_facts(
        store, item_id, pull_request=pr, tracker_item=_observed_item(), now=NOW
    )
    return replace(facts, **overrides) if overrides else facts


def _view(store: FakeStore, item_id: str) -> Any:
    """One item's canonical work view, composed the way every surface reads it.

    Through ``work_projection`` rather than ``compose_work_projection``: that
    is the snapshot-bound reader the needs-you set and the node join both go
    through, and it is what binds the run's cached pull request into the view.
    """
    projection = work_projection(store, _config(), item_ids=[item_id], now=NOW)
    return next(v for v in projection.views if v.identity.item_id == item_id)


# One set, filtered once


def test_the_header_count_is_the_sum_of_the_per_epic_counts() -> None:
    """The acceptance: on one seeded store, the three readings are arithmetic."""
    nodes = (
        _node("2001", "in_review", pr_url=PR),
        _node("2002", "awaiting_continuation"),
    )
    other = (_node("2003", "awaiting_publication"),)
    store = _store(
        nodes=nodes,
        other_nodes=other,
        syncable=(_run("2001", pr_state="open", pr_url=PR),),
        orphans=True,
        approval=True,
    )

    payload = dashboard.assemble(store, _config(), now=NOW)

    assert payload.unavailable == []
    by_epic = payload.needs_you_by_epic
    fleet = [row for row in payload.rows if not row.epic_ref]
    assert len(payload.rows) == sum(by_epic.values()) + len(fleet)
    assert by_epic == {EPIC: 2, OTHER: 1}
    for ref, count in by_epic.items():
        assert len(needs_you.epic_entries(payload.rows, ref)) == count
    assert sorted(row.type for row in fleet) == ["approval_hold", "orphan_pr"]


def test_each_epic_legend_counts_what_its_bucket_counts() -> None:
    """The legend's diamonds and the epic's bucket are one number."""
    nodes = (
        _node("2001", "in_review", pr_url=PR),
        _node("2002", "awaiting_continuation"),
        _node("2010", "in_progress"),
        _node("2011", "done"),
    )
    store = _store(nodes=nodes, syncable=(_run("2001", pr_state="open", pr_url=PR),))

    payload = dashboard.assemble(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert join.unavailable == []
    assert len(join.by_node) == payload.needs_you_by_epic[EPIC] == 2
    assert set(join.by_node) == {"2001", "2002"}


def test_a_work_exception_reaches_the_set_carrying_its_node_s_epic() -> None:
    """The entry an epic legend could not show.

    The epic walk places it, and ``_collapse``'s fold is not what does it: this
    node carries no journaled wait of its own to inherit one from.
    """
    nodes = (_node("2001", "in_progress", pr_url=PR),)
    store = _store(
        nodes=nodes,
        syncable=(_run("2001", pr_state="open", pr_url=PR),),
        approval=True,
    )

    composed = needs_you.needs_you_set(store, _config(), now=NOW)

    merge = next(e for e in composed.entries if e.item_id == "2001")
    assert (merge.type, merge.epic_ref) == ("pr_review", EPIC)
    approval = next(e for e in composed.entries if e.type == "approval_hold")
    assert approval.epic_ref is None


def test_an_unreadable_walk_leaves_every_entry_where_its_source_put_it() -> None:
    """The placement is fail-soft, and in the direction that keeps the count."""

    class Broken(FakeStore):
        def latest_epic_tick(self, epic_ref: str) -> Any:
            raise RuntimeError("ticks unreadable")

    store = Broken(
        syncable=[_run("2001", pr_state="open", pr_url=PR)],
        epic_refs=[EPIC],
        driver_states={
            EPIC: _DriverState(
                epic_ref=EPIC,
                last_tick_started_at=NOW.isoformat(),
                last_tick_ts=NOW.isoformat(),
            )
        },
    )

    composed = needs_you.needs_you_set(store, _config(), now=NOW)

    assert "node_epics" in composed.unavailable
    merge = next(e for e in composed.entries if e.item_id == "2001")
    assert merge.epic_ref is None


# A run kew is executing


def test_an_in_flight_run_is_never_a_needs_you() -> None:
    """Both readers of the projection are asserted: the node shows as working,
    with no diamond and no judgment row.
    """
    nodes = (_node("2272", "in_progress"),)
    # Started two hours ago, because every pending row has an age bound on it
    # (``PENDING_RUN_MAX_AGE_S``): a run kew is executing is a YOUNG pending row.
    store = _store(
        nodes=nodes,
        syncable=(_run("2272", pr_state="open", pr_url=PR),),
        runs=(
            _run(
                "2272",
                run_id="r-2272-b",
                status="pending",
                branch="agent/2272",
                pr_url=None,
                started_at=NOW - timedelta(hours=2),
                finished_at=None,
            ),
        ),
    )

    view = _view(store, "2272")
    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert (view.execution.state, view.exception.state) == ("in_flight", "in_flight")
    assert view.exception.state in QUIET_EXCEPTIONS
    assert [e for e in composed.entries if e.item_id == "2272"] == []
    assert join.by_node == {}


# A review round kew is running


def test_a_running_review_round_is_not_a_merge_decision() -> None:
    # `adversarial_review`, which is what the driver journals while its own
    # reviewer runs (``DriverStatus`` in graph/driver/overlay.py) — and which
    # `_WAIT_STATUSES` deliberately leaves out, so the journal already agrees
    # that nobody is waited on. `in_review` is the status AFTER the verdict.
    nodes = (_node("2055", "adversarial_review", pr_url=PR),)
    store = _store(
        nodes=nodes,
        syncable=(_run("2055", pr_state="open", pr_url=PR),),
        runs=(_review_run("2055"),),
    )

    view = _view(store, "2055")
    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert view.exception.state == "review_in_flight"
    assert view.safest_action.action == "wait"
    assert not needs_a_person(view)
    assert [e for e in composed.entries if e.item_id == "2055"] == []
    assert join.by_node == {}


def test_a_published_artifact_under_review_is_not_awaiting_a_person() -> None:
    """The judgment half, where the artifact is published either way.

    Composed from facts rather than from a store because this is about one
    field's rule and not about which run row happens to be newest.
    """
    store = _store(syncable=(_run("2055", pr_state="open", pr_url=PR),))
    facts = _facts(store, "2055")
    assert facts.pull_request.state == "open"

    reviewing = replace(facts, runs=(*facts.runs, _review_run("2055")))
    view = compose_work_view(reviewing, composed_at=NOW)

    assert view.artifact.state == "published"
    assert view.judgment.state == "under_review"
    assert view.outcome.state == "in_progress"
    assert view.exception.state == "review_in_flight"
    assert not needs_a_person(view)


def test_the_verdict_landing_is_what_raises_the_needs_you() -> None:
    """The same store with the round finished: the decision is a person's."""
    nodes = (_node("2055", "in_review", pr_url=PR),)
    store = _store(
        nodes=nodes,
        syncable=(_run("2055", pr_state="open", pr_url=PR),),
    )

    view = _view(store, "2055")
    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert view.judgment.state == "awaiting_human_decision"
    assert view.exception.state == "awaiting_human_decision"
    merge = next(e for e in composed.entries if e.item_id == "2055")
    assert (merge.type, merge.attention_kind) == ("pr_review", "merge_decision")
    assert join.by_node["2055"].kind == "merge_decision"


def test_a_review_round_that_will_never_report_stops_hiding_the_decision() -> None:
    """The bound: a pending review row is in flight only while it is young."""
    store = _store(syncable=(_run("2055", pr_state="open", pr_url=PR),))
    facts = _facts(store, "2055")
    stale = _review_run(
        "2055", started_at=NOW - timedelta(seconds=PENDING_RUN_MAX_AGE_S + 1)
    )

    abandoned = compose_work_view(
        replace(facts, runs=(*facts.runs, stale)), composed_at=NOW
    )

    assert abandoned.artifact.state == "published"
    assert abandoned.judgment.state == "awaiting_human_decision"
    assert not review_in_flight((stale,), now=NOW)
    # The other half, so the bound cannot be "never in flight": the same row
    # inside the window is still a round being read.
    fresh = replace(facts, runs=(*facts.runs, _review_run("2055")))
    assert compose_work_view(fresh, composed_at=NOW).judgment.state == "under_review"
    assert review_in_flight((_review_run("2055"),), now=NOW)


def test_an_abandoned_round_is_on_the_needs_you_surfaces_again() -> None:
    """The bound's whole purpose, read off the surfaces it was added for.

    The test above composes the facts by hand, which puts the implementation
    run first and leaves the judgment door open. Production does not: the
    store's own order is newest-first, so the pending review row IS the latest
    run — the artifact reads ``absent`` off a row that never had a pull request
    and the judgment is never consulted at all.

    ``review_abandoned`` is the answer, and it is not quiet: a row nothing will
    finalize is not a run kew is executing, and the next move — another round,
    or the decision as the artifact stands — is a person's.
    """
    nodes = (_node("2055", "adversarial_review", pr_url=PR),)
    stale = _review_run(
        "2055", started_at=NOW - timedelta(seconds=PENDING_RUN_MAX_AGE_S + 1)
    )
    store = _store(
        nodes=nodes,
        syncable=(_run("2055", pr_state="open", pr_url=PR),),
        runs=(stale,),
    )

    view = _view(store, "2055")
    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert view.execution.state == "in_flight"
    assert view.exception.state == "review_abandoned"
    assert view.exception.state not in QUIET_EXCEPTIONS
    assert needs_a_person(view)
    assert view.safest_action.action == "inspect"
    entry = next(e for e in composed.entries if e.item_id == "2055")
    assert entry.type == "work_exception"
    assert entry.epic_ref == EPIC
    assert needs_you.needs_you_by_epic(composed.entries)[EPIC] >= 1
    assert join.by_node["2055"].kind == "work_exception"
    # And the same store inside the window is still kew's own move, so this is
    # the bound talking and not a new reading of a pending review row.
    fresh = _store(
        nodes=nodes,
        syncable=(_run("2055", pr_state="open", pr_url=PR),),
        runs=(_review_run("2055"),),
    )
    assert _view(fresh, "2055").exception.state == "review_in_flight"


def test_an_age_that_cannot_be_read_leaves_the_round_in_flight() -> None:
    """A row with no readable start is not evidence of a stale one."""
    store = _store(syncable=(_run("2055", pr_state="open", pr_url=PR),))
    facts = _facts(store, "2055")
    undated = replace(_review_run("2055"), started_at=None)

    assert review_in_flight((undated,), now=NOW)
    reviewing = replace(facts, runs=(*facts.runs, undated))
    view = compose_work_view(reviewing, composed_at=NOW)
    assert view.judgment.state == "under_review"


def test_the_view_measures_the_round_against_its_own_snapshot() -> None:
    """``as_of`` and not the wall clock, which is what keeps the view pure."""
    store = _store(syncable=(_run("2055", pr_state="open", pr_url=PR),))
    facts = _facts(store, "2055")
    assert facts.as_of == NOW

    reviewed = replace(facts, runs=(*facts.runs, _review_run("2055")))
    later = replace(reviewed, as_of=NOW + timedelta(days=1))

    assert compose_work_view(reviewed, composed_at=NOW).judgment.state == "under_review"
    assert (
        compose_work_view(later, composed_at=NOW).judgment.state
        == "awaiting_human_decision"
    )


def test_a_remediation_in_flight_is_kew_s_move_not_the_reviewer_s() -> None:
    """The round-trip leg counts as the cycle too."""
    from kew.run_store import REVIEW_REMEDIATION_RUN_KIND

    remediation = FakeRun(
        run_id="rem-2055",
        issue_num=2055,
        item_id="2055",
        status="pending",
        run_kind=REVIEW_REMEDIATION_RUN_KIND,
        started_at=NOW - timedelta(hours=2),
    )
    store = _store(syncable=(_run("2055", pr_state="open", pr_url=PR),))
    facts = _facts(store, "2055")
    # A reviewer who asked for changes AND a remediation in flight: the reading
    # that must NOT win here is `changes_requested`, whose action is a person's.
    flagged = replace(
        facts,
        runs=(*facts.runs, remediation),
        pull_request=replace(facts.pull_request, review_decision="changes_requested"),
    )

    view = compose_work_view(flagged, composed_at=NOW)

    assert view.judgment.state == "under_review"
    assert view.exception.state == "review_in_flight"
    assert not needs_a_person(view)


# The bound is the OPERATOR's, and it is on every pending row


def _dead_run(item_id: str, **extra: Any) -> FakeRun:
    """A pending IMPLEMENTATION row no host is behind any more.

    Started a day before ``NOW``, which is past any bound this host could set,
    and carrying no pull request — the shape a run leaves when its host dies
    mid-attempt.
    """
    defaults: dict[str, Any] = {
        "run_id": f"dead-{item_id}",
        "issue_num": int(item_id),
        "item_id": item_id,
        "status": "pending",
        "pr_url": None,
        "started_at": NOW - timedelta(days=1),
        "finished_at": None,
    }
    defaults.update(extra)
    return FakeRun(**defaults)


def test_an_abandoned_run_is_on_the_needs_you_surfaces_again() -> None:
    """The bound is on EVERY pending row, not only a review one."""
    nodes = (_node("2272", "in_progress"),)
    store = _store(
        nodes=nodes,
        syncable=(_run("2272", pr_state="open", pr_url=PR),),
        runs=(_dead_run("2272"),),
    )

    view = _view(store, "2272")
    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert view.execution.state == "in_flight"
    assert view.exception.state == "run_abandoned"
    assert view.exception.state not in QUIET_EXCEPTIONS
    assert needs_a_person(view)
    assert view.safest_action.action == "inspect"
    entry = next(e for e in composed.entries if e.item_id == "2272")
    assert entry.type == "work_exception"
    assert entry.epic_ref == EPIC
    assert needs_you.needs_you_by_epic(composed.entries)[EPIC] >= 1
    assert join.by_node["2272"].kind == "work_exception"


def _budget(minutes: int) -> Any:
    """``_config()`` with an operator-set agent budget."""
    from kew.config import AgentConfig

    return _config().model_copy(update={"agent": AgentConfig(timeout_minutes=minutes)})


def test_the_bound_follows_the_operator_s_agent_budget() -> None:
    """A raised ``agent.timeout_minutes`` raises the bound with it."""
    nodes = (_node("2055", "adversarial_review", pr_url=PR),)
    running = _review_run("2055", started_at=NOW - timedelta(hours=5))
    store = _store(
        nodes=nodes,
        syncable=(_run("2055", pr_state="open", pr_url=PR),),
        runs=(running,),
    )

    assert pending_run_max_age_s(_config()) == PENDING_RUN_MAX_AGE_S
    projection = work_projection(store, _config(), item_ids=["2055"], now=NOW)
    assert projection.views[0].exception.state == "review_abandoned"

    raised = _budget(360)
    assert pending_run_max_age_s(raised) == 12 * 60 * 60
    live = work_projection(store, raised, item_ids=["2055"], now=NOW)
    assert live.views[0].exception.state == "review_in_flight"
    assert not needs_a_person(live.views[0])
    assert needs_you.needs_you_set(store, raised, now=NOW).entries == []
    assert _join(store, EPIC, nodes, config=raised).by_node == {}


def test_a_lowered_budget_never_shortens_the_bound() -> None:
    """The constant is a FLOOR."""
    assert pending_run_max_age_s(_budget(10)) == PENDING_RUN_MAX_AGE_S
    assert pending_run_max_age_s(None) == PENDING_RUN_MAX_AGE_S


# One epic's legend and its own DAG


def test_a_boundary_copy_raises_no_diamond_on_the_epic_that_borrowed_it() -> None:
    """An external node is the OWNER's to ask about, on both surfaces."""
    owner_nodes = (_node("2055", "in_review", pr_url=PR),)
    borrowed = (_node("2055", "in_review", pr_url=PR, external=True),)
    store = _store(
        nodes=owner_nodes,
        other_nodes=borrowed,
        syncable=(_run("2055", pr_state="open", pr_url=PR),),
    )

    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    counts = needs_you.needs_you_by_epic(composed.entries)

    assert counts.get(EPIC) == 1
    assert counts.get(OTHER) is None
    assert set(_join(store, EPIC, owner_nodes).by_node) == {"2055"}
    assert _join(store, OTHER, borrowed).by_node == {}


def test_a_retired_epic_s_legend_and_dag_both_read_nobody() -> None:
    """An archived epic asks nobody for anything — on every one of its surfaces."""
    nodes = (_node("2055", "in_review", pr_url=PR),)
    store = _store(nodes=nodes, syncable=(_run("2055", pr_state="open", pr_url=PR),))
    store._audit = [
        FakeAuditEvent(
            event=EPIC_ARCHIVED_EVENT,
            issue_num=None,
            payload={"epic_ref": EPIC, "reason": "abandoned"},
            id=9,
            timestamp="2026-10-03T09:00:00+00:00",
        )
    ]

    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert needs_you.epic_entries(composed.entries, EPIC) == []
    assert needs_you.needs_you_by_epic(composed.entries).get(EPIC, 0) == 0
    assert join.by_node == {}
    assert join.unavailable == []
    assert len(join.by_node) == len(needs_you.epic_entries(composed.entries, EPIC))
    assert "2055" in {e.item_id for e in composed.entries}


# A failure, read as a failure


def test_a_terminal_failure_is_not_a_needs_you_on_any_surface() -> None:
    """The failure keeps its own mark, not the magenta."""
    nodes = (_node("2053", "blocked", stuck="needs a design decision"),)
    store = _store(
        nodes=nodes,
        syncable=(_run("2053", status="failure", branch="agent/2053"),),
    )
    view = compose_work_view(_facts(store, "2053"), composed_at=NOW)

    assert (view.execution.state, view.exception.state) == (
        "terminal",
        "terminal_failure",
    )
    assert not needs_a_person(view)
    join = _join(store, EPIC, nodes)
    assert join.unavailable == []
    assert join.by_node == {}


def test_a_read_failure_is_not_a_needs_you_on_any_surface() -> None:
    """A merged item whose tracker could not be read is kew's outage."""
    pr = "https://example.invalid/pr/2870"
    nodes = (_node("2870", "in_review", pr_url=pr),)
    store = _store(
        nodes=nodes,
        syncable=(_run("2870", pr_state="merged", pr_url=pr),),
    )

    view = _view(store, "2870")
    composed = needs_you.needs_you_set(store, _config(), now=NOW)
    join = _join(store, EPIC, nodes)

    assert (view.exception.state, view.safest_action.action) == (
        "remote_unavailable",
        "observe_remote",
    )
    assert [e.reason for e in composed.entries if e.item_id == "2870"] == []
    assert join.by_node == {}


def test_the_quiet_exceptions_are_the_only_ones_both_readers_drop() -> None:
    """One table, two readers — the invariant the four-surface defect needs."""
    assert set(QUIET_EXCEPTIONS) == {
        "none",
        "in_flight",
        "review_in_flight",
        "review_remediation_due",
        "review_round_due",
        "terminal_failure",
        "remote_unavailable",
    }
