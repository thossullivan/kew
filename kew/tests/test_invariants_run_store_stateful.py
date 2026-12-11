"""Zero-mock Layer 2 stateful Hypothesis invariants over real SQLite RunStore."""

from __future__ import annotations

from datetime import UTC, datetime

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from kew import audit
from kew.audit_chain import verify_chain
from kew.item_plan import record_extracted_plan
from kew.run_store import RunRecord, SqliteRunStore


class RunStoreGovernanceMachine(RuleBasedStateMachine):
    """Stateful model checking fleet cap, item-plan ledger, and audit hash chain."""

    def __init__(self) -> None:
        super().__init__()
        self.store = SqliteRunStore(":memory:")
        self.cap = 3
        self.seq = 0
        self.pending_ids: set[str] = set()
        self.plan_bodies: dict[str, str] = {}

    def teardown(self) -> None:
        self.store.close()

    @rule(issue_num=st.integers(min_value=1, max_value=20))
    def admit_run(self, issue_num: int) -> None:
        self.seq += 1
        run_id = f"run-{self.seq}"
        rec = RunRecord(
            run_id=run_id,
            issue_num=issue_num,
            branch=f"agent/issue-{issue_num}",
            status="pending",
            exit_code=-1,
            started_at=datetime(2026, 6, 15, 12, 0, tzinfo=UTC),
        )
        admitted = self.store.try_admit_run(rec, cap=self.cap)
        if len(self.pending_ids) >= self.cap:
            assert admitted is False
        else:
            assert admitted is True
            self.pending_ids.add(run_id)

    @rule(
        status=st.sampled_from(["success", "failed"]),
        cost=st.floats(
            min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False
        ),
    )
    def finish_a_pending_run(self, status: str, cost: float) -> None:
        if not self.pending_ids:
            return
        run_id = sorted(self.pending_ids)[0]
        row = self.store.get(run_id)
        assert row is not None
        self.store.save(
            RunRecord(
                run_id=row.run_id,
                issue_num=row.issue_num,
                branch=row.branch,
                status=status,
                exit_code=0 if status == "success" else 1,
                started_at=row.started_at,
                estimated_cost_usd=cost,
            )
        )
        self.pending_ids.remove(run_id)

    @rule(
        item_id=st.sampled_from(["1", "2", "3"]),
        criteria=st.lists(
            st.text(
                alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ",
                min_size=3,
                max_size=24,
            ),
            min_size=0,
            max_size=4,
        ),
    )
    def record_plan(self, item_id: str, criteria: list[str]) -> None:
        bullets = "\n".join(f"- {c.strip() or 'item'}" for c in criteria)
        body = f"## Acceptance\n\n{bullets}\n" if criteria else "No criteria."
        write = record_extracted_plan(
            self.store, item_id=item_id, body=body, issue_num=int(item_id)
        )
        assert write is not None
        if self.plan_bodies.get(item_id) == body:
            assert write.recorded is False
        else:
            assert write.recorded is True
            self.plan_bodies[item_id] = body

    @rule(event_name=st.sampled_from(["dispatch_started", "approval_granted"]))
    def emit_audit(self, event_name: str) -> None:
        audit.emit(
            self.store,
            event_name,
            actor=audit.Actor("policy", "stateful-test"),
            payload={"seq": self.seq},
        )

    @invariant()
    def fleet_cap_never_exceeded(self) -> None:
        live = self.store.list_pending()
        assert len(live) <= self.cap
        assert {r.run_id for r in live} == self.pending_ids

    @invariant()
    def audit_chain_always_verifies(self) -> None:
        rows = list(self.store.read_chain_rows())
        if not rows:
            return
        result = verify_chain(rows)
        assert result.ok is True, result.error


TestRunStoreGovernance = RunStoreGovernanceMachine.TestCase
TestRunStoreGovernance.settings = settings(
    max_examples=15, stateful_step_count=15, deadline=None
)
