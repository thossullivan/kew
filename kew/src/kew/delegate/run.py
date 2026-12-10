"""Foreground delegation watch-loop assembly."""

from __future__ import annotations

import enum
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from kew.claim_retention import (
    LINEAR_CLAIM_RECOVERY,
    record_retained_claim,
    retained_claim_lines,
)
from kew.delegate.claim import (
    ClaimOutcome,
    DelegationTracker,
    claim_and_dispatch,
    clear_stranded_rollback,
    is_recoverable_orphan,
    load_stranded_rollbacks,
)
from kew.delegate.errors import FatalTrackerError, ItemGone, TransientTrackerError
from kew.delegate.recognize import is_delegated_and_actionable, is_delegated_to_kew
from kew.pseudo_epics import DELEGATION_EPIC_REF

if TYPE_CHECKING:
    from kew.config import DispatchConfig
    from kew.delegate.recognize import CandidateIssue
    from kew.delegate.watch import Candidate, DelegationWatcher
    from kew.graph.driver.dispatch import DispatchSink
    from kew.run_store import RunStore

_logger = logging.getLogger(__name__)

# Non-zero exit code the watch loop terminates with on a fatal tracker error.
_FATAL_TRACKER_EXIT_CODE = 2


class WatchOutcome(enum.Enum):
    """The terminal decision for one candidate in a single tick."""

    #: Recognized, under the cap, and handed to :func:`claim_and_dispatch`.
    DISPATCHED = "dispatched"
    #: Live fields say it is not delegated-to-kew or not in a claimable state.
    SKIPPED_NOT_RECOGNIZED = "skipped_not_recognized"
    RETAINED_CLAIM = "retained_claim"
    #: Recognized, but the shared fleet cap is full — retried next tick.
    QUEUED_FLEET_FULL = "queued_fleet_full"
    #: ``--dry-run``: logged intent without reserving or spending.
    DRY_RUN = "dry_run"
    #: Lost the reservation race to another surface (a clean no-op).
    SKIPPED_LOST_CLAIM = "skipped_lost_claim"
    #: Won the claim but the live assignee was no longer the kew member.
    SKIPPED_REASSIGNED = "skipped_reassigned"
    #: The item became admitted to an epic before claim-time re-verification.
    SKIPPED_EPIC_ADMITTED = "skipped_epic_admitted"
    #: Budget/preflight refused: a refusal row + comment were written.
    REFUSED = "refused"
    #: The item is permanently gone (deleted / not found): a terminal decision
    #: was recorded so the cursor advances past it.
    SKIPPED_ITEM_GONE = "skipped_item_gone"
    #: A transient tracker error (rate-limit / blip): backed off and deferred to
    #: a later tick, leaving the candidate undecided so it retries.
    DEFERRED_TRANSIENT = "deferred_transient"
    #: Recognized, but a budget refusal for this item is still inside the
    #: ``refusal_cooldown_seconds`` window — skipped without re-claiming.
    SKIPPED_RECENT_REFUSAL = "skipped_recent_refusal"


_CLAIM_OUTCOME_MAP = {
    ClaimOutcome.DISPATCHED: WatchOutcome.DISPATCHED,
    ClaimOutcome.SKIPPED_LOST_CLAIM: WatchOutcome.SKIPPED_LOST_CLAIM,
    ClaimOutcome.SKIPPED_REASSIGNED: WatchOutcome.SKIPPED_REASSIGNED,
    ClaimOutcome.SKIPPED_EPIC_ADMITTED: WatchOutcome.SKIPPED_EPIC_ADMITTED,
    ClaimOutcome.REFUSED: WatchOutcome.REFUSED,
    ClaimOutcome.QUEUED_FLEET_FULL: WatchOutcome.QUEUED_FLEET_FULL,
}

ClaimFn = Callable[..., ClaimOutcome]


def make_is_terminally_decided(
    store: RunStore, epic_ref: str = DELEGATION_EPIC_REF
) -> Callable[[str], bool]:
    """Build the watcher's ``is_terminally_decided`` predicate.

    An item is decided once kew has committed to it: it either holds a live
    delegation reservation (claimed → dispatched) or has a run row (a dispatch
    child or a terminal refusal).
    """

    def _decided(item_id: str) -> bool:
        reserved = any(
            r.item_id == item_id for r in store.list_epic_reservations(epic_ref)
        )
        return reserved or bool(store.list_by_item(item_id))

    return _decided


def reconcile_delegation_reservations(
    store: RunStore,
    config: DispatchConfig,
    *,
    now: datetime,
    epic_ref: str = DELEGATION_EPIC_REF,
) -> set[str]:
    """Release delegation reservations whose run has terminated.

    Returns the item ids still reserved after the pass.
    """
    from kew.graph.driver.tick import reconcile_epic_reservations

    return reconcile_epic_reservations(epic_ref, store, config, now=now)


def reconcile_stranded_rollbacks(
    store: RunStore,
    tracker: DelegationTracker,
) -> set[str]:
    """Retire legacy automatic rollback requests without mutating Linear."""
    for item_id in load_stranded_rollbacks(store):
        record_retained_claim(
            store, item_id, reason="legacy delegation rollback retired"
        )
        _logger.warning(
            "delegation: claim retained for %s: %s", item_id, LINEAR_CLAIM_RECOVERY
        )
        clear_stranded_rollback(store, item_id)
    return set()


def _recently_refused(
    store: RunStore,
    item_id: str,
    *,
    cooldown_s: float,
    now: Callable[[], datetime],
) -> bool:
    """True while a budget refusal for ``item_id`` is inside its cooldown.

    ``0`` disables the check.
    """
    from kew.dispatch_core import _BUDGET_REFUSAL_CATEGORY

    if cooldown_s <= 0:
        return False
    rows = store.list_by_item(item_id)
    if not rows:
        return False
    # list_by_item orders by started_at ASC, so the last row is the newest.
    newest = rows[-1]
    if newest.error_category != _BUDGET_REFUSAL_CATEGORY or newest.finished_at is None:
        return False
    return (now() - newest.finished_at).total_seconds() < cooldown_s


def _mark_item_gone(store: RunStore, item_id: str) -> None:
    """Record a terminal decision for a permanently-gone item."""
    from kew.run_store import RunRecord

    now = datetime.now(UTC)
    store.save(
        RunRecord(
            run_id=str(uuid.uuid4()),
            issue_num=0,
            item_id=item_id,
            branch=item_id,
            status="failure",
            exit_code=1,
            started_at=now,
            finished_at=now,
            error_category="delegation_item_gone",
            run_kind="delegation",
        )
    )


def _retained_candidate(
    store: RunStore, item_id: str, live: CandidateIssue, member_id: str, label: str
) -> bool:
    """Surface an unresolved retained claim before the starting-state filter."""
    if live.state in ("Todo", "Backlog") or not is_delegated_to_kew(
        live, member_id, label
    ):
        return False
    retained = retained_claim_lines(store, [item_id])
    if not retained:
        return False
    _logger.warning("delegation: %s", retained[0].strip())
    return True


def _recognize_candidate(
    store: RunStore,
    candidate: Candidate,
    live: CandidateIssue,
    member_id: str,
    label: str,
    epic_ref: str = DELEGATION_EPIC_REF,
) -> WatchOutcome | None:
    item_id = candidate.item_id
    if is_recoverable_orphan(store, item_id, live, member_id, epic_ref):
        return None
    if _retained_candidate(store, item_id, live, member_id, label):
        return WatchOutcome.RETAINED_CLAIM
    if not is_delegated_and_actionable(live, member_id, label):
        _logger.info(
            "delegation: %s (%s) not delegated-to-kew or not actionable — skipping",
            item_id,
            candidate.source,
        )
        return WatchOutcome.SKIPPED_NOT_RECOGNIZED
    return None


def process_candidate(
    candidate: Candidate,
    *,
    member_id: str,
    label: str,
    store: RunStore,
    tracker: DelegationTracker,
    sink: DispatchSink,
    fleet_cap: int,
    dry_run: bool,
    config_path: Path | None = None,
    epic_ref: str = DELEGATION_EPIC_REF,
    claim: ClaimFn = claim_and_dispatch,
    backoff: Callable[[], None] = lambda: None,
    refusal_cooldown_seconds: float = 0.0,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> WatchOutcome:
    """Recognize, then claim/dispatch (or dry-run) one candidate.

    Dry runs return before reservation or spend.

    Hard tracker errors are handled per-candidate so the loop never crash-loops:
    a permanently-gone item records a terminal decision (cursor advances,
    no re-fetch), and a transient failure backs off and defers to a later tick.
    """
    item_id = candidate.item_id
    try:
        live = tracker.fetch_live(item_id)
    except ItemGone:
        _logger.warning(
            "delegation: %s (%s) is gone (deleted / not found) — recording "
            "terminal decision and advancing past it",
            item_id,
            candidate.source,
        )
        _mark_item_gone(store, item_id)
        return WatchOutcome.SKIPPED_ITEM_GONE
    except TransientTrackerError:
        _logger.warning(
            "delegation: transient tracker error on %s (%s) — backing off, "
            "will retry next tick",
            item_id,
            candidate.source,
            exc_info=True,
        )
        backoff()
        return WatchOutcome.DEFERRED_TRANSIENT
    recognition = _recognize_candidate(
        store, candidate, live, member_id, label, epic_ref
    )
    if recognition is not None:
        return recognition

    if _recently_refused(store, item_id, cooldown_s=refusal_cooldown_seconds, now=now):
        _logger.info(
            "delegation: %s (%s) refused within the last %ss — skipping re-claim "
            "to avoid churn (retries after cooldown)",
            item_id,
            candidate.source,
            refusal_cooldown_seconds,
        )
        return WatchOutcome.SKIPPED_RECENT_REFUSAL

    if dry_run:
        _logger.info(
            "delegation: [dry-run] would claim / would dispatch %s (no reserve/spend)",
            item_id,
        )
        return WatchOutcome.DRY_RUN

    try:
        outcome = claim(
            item_id,
            member_id=member_id,
            label=label,
            store=store,
            tracker=tracker,
            sink=sink,
            config_path=config_path,
            epic_ref=epic_ref,
            fleet_cap=fleet_cap,
        )
    except ItemGone:
        _logger.warning(
            "delegation: %s went gone during claim — recording terminal decision",
            item_id,
        )
        _mark_item_gone(store, item_id)
        return WatchOutcome.SKIPPED_ITEM_GONE
    except TransientTrackerError:
        _logger.warning(
            "delegation: transient tracker error claiming %s — backing off, "
            "will retry next tick",
            item_id,
            exc_info=True,
        )
        backoff()
        return WatchOutcome.DEFERRED_TRANSIENT
    return _CLAIM_OUTCOME_MAP[outcome]


def run_watch_loop(
    *,
    watcher: DelegationWatcher,
    process_one: Callable[[Candidate], WatchOutcome],
    sleep: Callable[[float], None],
    fast_interval_seconds: float,
    reconcile: Callable[[], None] = lambda: None,
    reap: Callable[[], None] = lambda: None,
) -> None:
    """Drive the watcher at ``fast_interval_seconds``, processing each candidate.

    Foreground and unbounded by design: it ticks until a ``KeyboardInterrupt``
    propagates out of ``watcher.tick()`` or ``sleep``.

    ``reconcile`` runs once at the head of every tick.

    A :class:`FatalTrackerError` (an expired/revoked key) — from
    the poll leg inside ``watcher.tick()`` or the per-candidate fetch — is NOT
    survivable: it terminates the loop with a loud, actionable message and a
    non-zero exit.
    """
    while True:
        reap()
        reconcile()
        try:
            candidates = watcher.tick()
        except FatalTrackerError as exc:
            _fatal_tracker_exit(exc)
        for candidate in candidates:
            try:
                process_one(candidate)
            except KeyboardInterrupt:
                raise
            except FatalTrackerError as exc:
                _fatal_tracker_exit(exc)
            except Exception:
                # Last-resort guard: the classified tracker errors are handled
                # inside ``process_candidate``; this catches anything else so a
                # single bad candidate can never crash-loop the foreground watch.
                _logger.exception(
                    "delegation: unhandled error processing %s — skipping this "
                    "candidate, loop continues",
                    candidate.item_id,
                )
        sleep(fast_interval_seconds)


def _fatal_tracker_exit(exc: FatalTrackerError) -> NoReturn:
    """Terminate the watch loop on a fatal tracker error.

    Logs a loud, actionable message and exits non-zero.
    """
    _logger.error(
        "kew delegate watch: fatal tracker error — %s. Linear authentication "
        "failed (expired/revoked LINEAR_API_KEY); the watcher cannot continue "
        "and is exiting. Fix the key and restart.",
        exc,
    )
    raise SystemExit(_FATAL_TRACKER_EXIT_CODE)
