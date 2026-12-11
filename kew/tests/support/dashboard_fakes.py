"""The dashboard aggregator's duck-typed store and its rows.

The needs-you and dashboard suites compose over these: a store exposing exactly
the readers ``assemble`` and the needs-you set call, answered as narrowly as
the real store answers them.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from kew.run_store import EpicHold, OrphanPRRecord


@dataclass
class FakeRun:
    run_id: str
    issue_num: int
    status: str = "success"
    pr_state: str | None = None
    pr_url: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    estimated_cost_usd: float = 0.0
    title: str = ""
    model: str = ""
    item_id: str = ""
    branch: str = ""
    runner_name: str = ""
    reported_model: str | None = None
    container_name: str | None = None
    attempt_number: int = 1
    error_category: str = ""
    run_kind: str = "dispatch"
    run_host: str = "local"
    run_host_instance: str | None = None


@dataclass
class FakeDriverState:
    epic_ref: str
    last_tick_started_at: str | None
    last_tick_ts: str | None = None
    interval_s: float | None = 60.0


@dataclass
class FakeEpicTick:
    snapshot: dict[str, Any]


class FakeStore:
    """Duck-typed store exposing exactly the readers ``assemble`` calls."""

    def __init__(
        self,
        *,
        audit_events: list[Any] | None = None,
        epic_holds: list[EpicHold] | None = None,
        orphan_prs: list[OrphanPRRecord] | None = None,
        syncable: list[FakeRun] | None = None,
        all_runs: list[FakeRun] | None = None,
        epic_refs: list[str] | None = None,
        driver_states: dict[str, FakeDriverState] | None = None,
        epic_ticks: dict[str, FakeEpicTick] | None = None,
        fleet_stopped: Any = None,
        pending: list[Any] | None = None,
        review_rounds: list[Any] | None = None,
    ) -> None:
        self._audit = audit_events or []
        self._epic_holds = epic_holds or []
        self._orphans = orphan_prs or []
        self._syncable = syncable or []
        self._all = all_runs or []
        self._refs = epic_refs or []
        self._driver_states = driver_states or {}
        self._epic_ticks = epic_ticks or {}
        self._fleet_stopped = fleet_stopped
        self._pending = pending or []
        self._review_rounds = review_rounds or []

    def list_audit_events(
        self,
        *,
        limit=None,
        event_prefix=None,
        event=None,
        issue_nums=None,
        item_ids=None,
    ):
        rows = [ev for ev in self._audit if event is None or ev.event == event]
        if issue_nums is not None:
            rows = [ev for ev in rows if ev.issue_num in set(issue_nums)]
        if item_ids is not None:
            scope = {str(i) for i in item_ids}
            rows = [
                ev
                for ev in rows
                if str(getattr(ev, "item_id", "") or "") in scope
                or str(ev.issue_num) in scope
            ]
        return rows

    def list_all_epic_holds(self):
        return list(self._epic_holds)

    def list_epic_holds(self, epic_ref):
        return [h for h in self._epic_holds if h.epic_ref == epic_ref]

    def list_orphan_prs(self, include_acked: bool = False):
        return list(self._orphans)

    def list_syncable_runs(self, *, item_ids=None):
        scope = None if item_ids is None else {str(i) for i in item_ids}
        return [
            r
            for r in self._syncable
            if scope is None or (r.item_id or str(r.issue_num)) in scope
        ]

    def read_snapshot(self):
        return nullcontext()

    def list_by_item(self, item_id: str):
        return [
            r
            for r in (*self._syncable, *self._all)
            if (r.item_id or str(r.issue_num)) == item_id
        ]

    def get_admission_identity(self, run_id: str):
        return None

    def latest_review_round(self, item_id: str):
        rounds = [r for r in self._review_rounds if r.item_id == item_id]
        return rounds[-1] if rounds else None

    def list_all(self):
        return list(self._all)

    def list_epic_refs(self):
        return list(self._refs)

    def get_epic_driver_state(self, epic_ref):
        return self._driver_states.get(epic_ref)

    def latest_epic_tick(self, epic_ref):
        return self._epic_ticks.get(epic_ref)

    def get_fleet_stopped(self):
        return self._fleet_stopped

    def list_pending(self):
        return list(self._pending)

    def list_since(self, since):
        return [r for r in self._all if r.finished_at and r.finished_at >= since]

    def list_interactive_usage_since(self, since):
        return []


@dataclass
class FakeAuditEvent:
    event: str
    issue_num: int | None
    payload: dict[str, Any]
    id: int = 0
    timestamp: str = ""
    actor_id: str | None = None
