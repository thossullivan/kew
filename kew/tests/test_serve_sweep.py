"""Tests for the serve-side outcome sweep worker (Group 6, Task 1/3).

The sweep is a fail-soft background thread run inside the serve lifecycle
that periodically drives `sync_outcomes` + `reconcile_orphan_prs`. These
tests inject a deterministic clock (a fake `sleep`) so scheduling is exact
with no real threads or wall-clock waits, and prove the three contract
points: it runs on a schedule, a cycle error skips (never crashes) and the
worker keeps going, and it never runs per-request (disabled by default).
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from kew.run_store import SqliteRunStore
from kew.serve.app import create_app
from kew.serve.sweep import SweepCycleResult, SweepWorker


def _stop_after(worker: SweepWorker, n: int, sink: list[float]) -> Any:
    """A fake sleep that records the interval and stops the worker after n
    scheduled sleeps — the injectable clock that makes scheduling deterministic."""

    def _sleep(interval: float) -> None:
        sink.append(interval)
        if len(sink) >= n:
            worker.request_stop()

    return _sleep


def test_sweep_runs_on_schedule() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def sweep_once() -> None:
        calls.append(1)

    worker = SweepWorker(sweep_once, interval_s=60.0)
    worker._sleep = _stop_after(worker, 3, sleeps)  # inject the clock

    worker.run_until_stopped()

    assert len(calls) == 3  # one cycle per scheduled tick
    assert sleeps == [60.0, 60.0, 60.0]  # slept the configured interval each time
    assert worker.last_sweep_at is not None  # "as of" stamp is set


def test_last_sweep_at_uses_injected_now() -> None:
    # One stamp per clock read: each cycle reads it twice (the attempt, then the
    # completion), so the second cycle completes at 00:03.
    stamps = [datetime(2026, 7, 16, 0, minute, tzinfo=UTC) for minute in (0, 1, 2, 3)]

    def now() -> datetime:
        return stamps.pop(0)

    worker = SweepWorker(lambda: None, interval_s=1.0, now=now)
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 2, sleeps)

    worker.run_until_stopped()

    # Last successful cycle stamped its completion time from the injected clock.
    assert worker.last_sweep_at == datetime(2026, 7, 16, 0, 3, tzinfo=UTC)
    assert worker.last_attempt_at == datetime(2026, 7, 16, 0, 2, tzinfo=UTC)


def test_sweep_is_fail_soft_on_error() -> None:
    calls: list[int] = []

    def flaky() -> None:
        calls.append(1)
        raise RuntimeError("gh boom")  # simulate a gh outage mid-cycle

    worker = SweepWorker(flaky, interval_s=5.0)
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 3, sleeps)

    # A raising cycle must never propagate out of the worker loop.
    worker.run_until_stopped()

    assert len(calls) == 3  # kept sweeping across failures
    assert worker.last_sweep_at is None  # a failed cycle does not stamp "as of"


def _mk_app(tmp_path: Path, *, sweep: SweepWorker | None = None) -> Any:
    db = tmp_path / "dispatch.db"
    SqliteRunStore(str(db)).close()
    return create_app(
        lambda: SqliteRunStore(str(db)),
        repo_dir=tmp_path,
        sweep=sweep,
    )


def test_nonpositive_interval_rejected() -> None:
    with pytest.raises(ValueError, match="interval_s"):
        SweepWorker(lambda: None, interval_s=0)
    with pytest.raises(ValueError, match="interval_s"):
        SweepWorker(lambda: None, interval_s=-5.0)


def test_restart_after_stop_launches_a_live_worker() -> None:
    # stop() leaves the stop event set; start() must clear it or the
    # restarted worker exits on its first loop check without cycling.
    first = threading.Event()
    second = threading.Event()

    def sweep_once() -> None:
        if not first.is_set():
            first.set()
        else:
            second.set()

    worker = SweepWorker(sweep_once, interval_s=60.0)
    worker.start()
    assert first.wait(5.0)
    worker.stop()

    worker.start()
    assert second.wait(5.0)  # a dead restarted worker never cycles again
    worker.stop()


def test_stop_preserves_thread_ref_when_join_times_out() -> None:
    release = threading.Event()
    started = threading.Event()

    def sweep_once() -> None:
        started.set()
        release.wait(10.0)  # hold the worker mid-cycle past the join timeout

    worker = SweepWorker(sweep_once, interval_s=60.0)
    worker.start()
    assert started.wait(5.0)
    worker.stop(timeout=0.05)
    # Worker is still terminating: the reference must survive so a
    # subsequent start() can't stack an overlapping worker.
    assert worker._thread is not None
    release.set()
    worker.stop()
    assert worker._thread is None


def test_sweep_disabled_by_default(tmp_path: Path) -> None:
    app = _mk_app(tmp_path)
    assert app.state.sweep is None  # tests get no sweep unless one is injected


def test_sweep_never_runs_per_request(tmp_path: Path) -> None:
    calls: list[int] = []
    worker = SweepWorker(lambda: calls.append(1), interval_s=60.0)
    app = _mk_app(tmp_path, sweep=worker)
    assert app.state.sweep is worker

    # No lifespan context => the worker thread is never started; a burst of
    # requests must not drive a single sweep cycle (it is scheduled, not
    # request-triggered).
    client = TestClient(app)
    for _ in range(5):
        client.get("/api/meta")

    assert calls == []


def test_lifespan_starts_and_stops_worker(tmp_path: Path) -> None:
    events: list[str] = []

    class _SpyWorker(SweepWorker):
        def start(self) -> None:
            events.append("start")

        def stop(self, timeout: float = 5.0) -> None:
            events.append("stop")

    worker = _SpyWorker(lambda: None)
    app = _mk_app(tmp_path, sweep=worker)

    with TestClient(app):
        assert events == ["start"]
    assert events == ["start", "stop"]


# --- #2297: a sweep cycle that can actually report a problem ----------------


def test_sweep_records_partial_when_the_sync_had_query_failures() -> None:
    worker = SweepWorker(
        lambda: SweepCycleResult(synced=2, query_failures=1), interval_s=5.0
    )
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 1, sleeps)

    worker.run_until_stopped()

    assert worker.last_result == "partial"  # some gh calls failed, some worked
    assert worker.query_failures == 1
    assert worker.last_attempt_at is not None
    assert worker.last_ok_at is None  # a partial cycle is not an ok cycle


def test_sweep_records_failed_when_every_query_failed() -> None:
    worker = SweepWorker(
        lambda: SweepCycleResult(synced=0, no_pr=0, query_failures=3), interval_s=5.0
    )
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 1, sleeps)

    worker.run_until_stopped()

    assert worker.last_result == "failed"
    assert worker.query_failures == 3


def test_sweep_records_failed_when_the_cycle_raised() -> None:
    def boom() -> SweepCycleResult:
        raise RuntimeError("gh boom")

    worker = SweepWorker(boom, interval_s=5.0)
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 1, sleeps)

    worker.run_until_stopped()

    assert worker.last_result == "failed"
    assert worker.last_attempt_at is not None  # the attempt is recorded
    assert worker.last_ok_at is None


def test_sweep_records_ok_and_keeps_the_rate_limit_reading() -> None:
    reading = {"core": {"limit": 5000, "remaining": 4999, "reset_at": None}}
    worker = SweepWorker(
        lambda: SweepCycleResult(synced=1, rate_limit=reading),
        interval_s=5.0,
        now=lambda: datetime(2026, 10, 6, tzinfo=UTC),
    )
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 1, sleeps)

    worker.run_until_stopped()

    assert worker.last_result == "ok"
    assert worker.query_failures == 0
    assert worker.last_ok_at == datetime(2026, 10, 6, tzinfo=UTC)
    assert worker.rate_limit == reading
    assert worker.health()["last_result"] == "ok"


def test_the_health_reading_shows_the_cycles_graphql_spend() -> None:
    worker = SweepWorker(
        lambda: SweepCycleResult(synced=3, graphql_calls=1),
        interval_s=5.0,
        now=lambda: datetime(2026, 10, 6, tzinfo=UTC),
    )
    worker._sleep = _stop_after(worker, 1, [])

    worker.run_until_stopped()

    assert worker.health()["graphql_calls"] == 1


def test_a_401_rate_limit_reading_is_never_a_clean_cycle() -> None:
    # The review regression: the auth probe failing used to read `ok` and stamp
    # last_ok_at, so the one call that proves the credential is broken proved
    # nothing at all.
    reading = {"ok": False, "status": 401, "reason": "unauthorized"}
    worker = SweepWorker(
        lambda: SweepCycleResult(rate_limit=reading),
        interval_s=5.0,
        now=lambda: datetime(2026, 10, 6, tzinfo=UTC),
    )
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 1, sleeps)

    worker.run_until_stopped()

    assert worker.last_result == "failed"
    assert worker.last_ok_at is None
    assert worker.last_attempt_at == datetime(2026, 10, 6, tzinfo=UTC)
    assert worker.health()["rate_limit"] == reading


def test_a_401_alongside_resolved_outcome_work_reads_partial() -> None:
    cycle = SweepCycleResult(
        synced=2, rate_limit={"ok": False, "status": 401, "reason": "unauthorized"}
    )
    assert cycle.result == "partial"
    assert cycle.rate_limit_ok is False
    assert cycle.rate_limit_reason == "unauthorized"


def test_a_cycle_that_took_no_rate_limit_reading_is_unaffected() -> None:
    cycle = SweepCycleResult(synced=1)
    assert cycle.result == "ok"
    assert cycle.rate_limit_ok is None
    assert cycle.rate_limit_reason == ""


def test_a_sweep_callable_that_returns_none_still_reads_ok() -> None:
    # The legacy shape (a callable returning None) must keep working.
    worker = SweepWorker(lambda: None, interval_s=5.0)
    sleeps: list[float] = []
    worker._sleep = _stop_after(worker, 1, sleeps)

    worker.run_until_stopped()

    assert worker.last_result == "ok"


def _reading() -> Any:
    from kew.github_rate_limit import RateLimitBucket, RateLimitReading

    return RateLimitReading(
        observed_at="2026-10-06T12:00:00+00:00",
        core=RateLimitBucket(limit=5000, remaining=4987, reset_at=None),
        ok=True,
        status=200,
    )
