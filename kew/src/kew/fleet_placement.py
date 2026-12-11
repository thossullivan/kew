"""Where each agent run goes, and how many may be in flight anywhere.

The placement decision is deliberately best-effort: two dispatchers could read
the same free-slot count. The AUTHORITATIVE last-slot guard stays where it
already is — the atomic cap-count-then-insert in ``RunStore.try_admit_run``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from kew.config import PLACEMENT_LOCAL, DispatchConfig
from kew.run_store import LOCAL_RUN_HOST, RunRecord

#: Probes one pending run's owner, three-state: True alive, False *provably*
#: dead, None unprobeable.
RunLiveness = Callable[[RunRecord], bool | None]


class PlacementNotRecorded(RuntimeError):
    """A placement could not be written to the ledger, so it was not made."""


@dataclass(frozen=True)
class RunSite:
    """One place an agent run can be: a host, and the machine within it."""

    host: str = LOCAL_RUN_HOST
    instance: str = ""

    @property
    def is_local(self) -> bool:
        """True for the operator machine, which is the one host with no pool."""
        return self.host == LOCAL_RUN_HOST

    def label(self) -> str:
        """How this site reads to an operator: ``local`` or ``gcp/instance-1``."""
        return f"{self.host}/{self.instance}" if self.instance else self.host


#: The operator machine.
LOCAL_SITE = RunSite(LOCAL_RUN_HOST)


def run_site(record: RunRecord) -> RunSite:
    """The site *record* is placed on, as the ledger recorded it."""
    return RunSite(record.run_host or LOCAL_RUN_HOST, record.run_host_instance or "")


def is_remote(record: RunRecord) -> bool:
    """True when this run's agent is NOT on the machine asking.

    What local probes must consult before they conclude anything.
    """
    return not run_site(record).is_local


def _live_pending(
    runs: Sequence[RunRecord], liveness: RunLiveness | None
) -> list[RunRecord]:
    """*runs*, minus the ones a probe says are PROVABLY dead."""
    if liveness is None:
        return list(runs)
    return [run for run in runs if liveness(run) is not False]


@dataclass(frozen=True)
class FleetOccupancy:
    """How many in-flight runs sit on each site, read off the ledger."""

    per_site: Mapping[RunSite, int]

    @property
    def total(self) -> int:
        """In-flight runs anywhere: the fleet-wide number the cap bounds."""
        return sum(self.per_site.values())

    def on(self, site: RunSite) -> int:
        """In-flight runs on exactly *site*."""
        return self.per_site.get(site, 0)


def abandoned_after_seconds(config: DispatchConfig) -> float:
    """How old a ``pending`` row may get before it is a corpse, not a run.

    Deliberately NOT used by the fleet cap.
    """
    return 2.0 * 60.0 * config.agent.timeout_minutes


def _younger_than(
    runs: Sequence[RunRecord], bound: float | None, now: datetime
) -> list[RunRecord]:
    """*runs*, minus rows that started longer than *bound* seconds ago."""
    if bound is None:
        return list(runs)
    kept = []
    for run in runs:
        started = run.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        if (now - started).total_seconds() <= bound:
            kept.append(run)
    return kept


def read_occupancy(
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    exclude_run_id: str | None = None,
    liveness: RunLiveness | None = None,
    abandoned_after: float | None = None,
    now: datetime | None = None,
) -> FleetOccupancy:
    """Count the fleet's in-flight runs per site, off ``runs`` alone.

    Epic reservations are deliberately NOT counted here.

    *exclude_run_id* drops one run so a caller can ask "is anything ELSE on
    this instance". *abandoned_after* drops rows too old to describe a
    running agent (:func:`abandoned_after_seconds`); omitted, every row counts.
    """
    runs = [
        run
        for run in store.list_pending()
        if exclude_run_id is None or run.run_id != exclude_run_id
    ]
    live = _younger_than(
        _live_pending(runs, liveness), abandoned_after, now or datetime.now(UTC)
    )
    return FleetOccupancy(dict(Counter(run_site(run) for run in live)))


@dataclass(frozen=True)
class Placement:
    """Where one run goes, and why — or that it has to wait.

    ``site is None`` means WAIT: the policy named a host and that host is full.
    It never means "fall back to the Mac".
    """

    site: RunSite | None
    policy: str
    reason: str

    @property
    def waits(self) -> bool:
        """True when no host could take this run now."""
        return self.site is None


def resolved_policy(config: DispatchConfig, run_kind: str | None = None) -> str:
    """The placement policy that governs *run_kind*.

    *run_kind* of ``None`` asks the fleet question instead: the policy
    with no kind to pin against.
    """
    sandbox = config.sandbox
    if run_kind is None:
        return sandbox.placement_policy()
    return sandbox.host_for(run_kind)


def placed_here(config: DispatchConfig, run_kind: str) -> bool:
    """Whether every *run_kind* run runs on this machine, known before placement."""
    return resolved_policy(config, run_kind) == PLACEMENT_LOCAL


def place_run(
    config: DispatchConfig,
    occupancy: FleetOccupancy,
    *,
    run_kind: str | None = None,
) -> Placement:
    """Decide which site *run_kind*'s next run goes to under the fleet policy.

    This answers WHERE, never WHETHER: the fleet cap is a separate question,
    checked against the ledger by the admission path, and a placement is only
    asked for once a run has a slot.
    """
    del occupancy
    policy = resolved_policy(config, run_kind)
    if policy == PLACEMENT_LOCAL:
        return Placement(LOCAL_SITE, policy, "placement is local")
    return Placement(None, policy, f"{policy!r} is not a placement kew makes")


def record_placement(
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    run_id: str,
    host: str,
    instance: str,
) -> None:
    """Write WHERE this run went onto the ledger.

    Written BEFORE the container starts, and before the host claim it waits on.

    Raises :class:`PlacementNotRecorded` when the write matched no run row —
    the run was never admitted, or its row is already gone.
    """
    if not store.set_run_site(run_id, host or LOCAL_RUN_HOST, instance or None):
        raise PlacementNotRecorded(
            f"no run row for {run_id!r}: the placement on "
            f"{RunSite(host or LOCAL_RUN_HOST, instance).label()} was not recorded, "
            "so nothing would hold that instance against an idle stop"
        )


def instance_is_occupied(
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    instance: str,
    host: str = LOCAL_RUN_HOST,
    exclude_run_id: str | None = None,
    liveness: RunLiveness | None = None,
    abandoned_after: float | None = None,
    now: datetime | None = None,
) -> bool:
    """True when *instance* still has an in-flight run on it.

    *host* is the provider the instance belongs to, defaulting to the one host
    that is a pool. It is a parameter rather than a constant so the caller can
    pass the SAME provider name :func:`record_placement` stored — a reader
    asking about ``gcp/vm-one`` while the writer recorded some other host's
    ``vm-one`` would find the instance free with a run on it.

    An unidentifiable instance (empty name) is reported occupied: it is the
    answer that cannot stop a running agent.

    *abandoned_after* bounds how long a stranded row may hold the machine up
    (:func:`abandoned_after_seconds`).
    """
    if not instance.strip():
        return True
    occupancy = read_occupancy(
        store,
        exclude_run_id=exclude_run_id,
        liveness=liveness,
        abandoned_after=abandoned_after,
        now=now,
    )
    return occupancy.on(RunSite(host or LOCAL_RUN_HOST, instance.strip())) > 0


def placement_lines(runs: Sequence[RunRecord]) -> list[str]:
    """One ``#123  dispatch  gcp/instance-1`` line per in-flight run."""
    return [
        f"  #{run.issue_num:<5} {run.run_kind:<10} {run_site(run).label()}"
        for run in runs
    ]
