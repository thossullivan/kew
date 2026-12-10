"""ONE query for the needs-you set.

Fail-soft per source: a reader that raises is named in ``unavailable`` and
contributes no entries, so a count is a floor.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kew.epic_archive import archived_epic_refs, epic_is_retired
from kew.epic_holds import TEST_DECLARATIONS_HOLD_PREFIX
from kew.ids import item_ref
from kew.report import open_approval_holds
from kew.service.attention import (
    PR_REVIEW_EXCEPTIONS,
    approval_reason,
    closing_item,
    done_node_ids,
    epic_hold_attention,
    exception_kind,
    executing_items,
    hold_item_id,
    merge_items,
    merge_verify_failures,
    merged_pr_waits,
    needs_a_person,
    node_wait,
    pr_wait_merged,
    rec_item_id,
    say_wait,
    stale_hold_wait,
    wait_reason,
    work_projection,
    work_reason,
)
from kew.service.epics import driver_liveness, reconciled_epic_snapshots
from kew.service.models import DashboardRowDTO, WorkProjectionDTO, WorkViewDTO
from kew.waits import (
    EPIC_RUN_COMMAND,
    UNBUCKETED_HELD_COMMAND,
    bucket_for,
    fill_command,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from kew.config import DispatchConfig

# Urgency class per row type (money -> epic -> review -> wait -> hygiene). New
# types are added here; a row whose type is absent falls to the lowest priority.
CONSEQUENCE = {
    "approval_hold": "money",
    "budget_hold": "money",
    "stalled_epic": "epic",
    "pr_review": "review",
    "work_exception": "review",
    "epic_wait": "wait",
    "orphan_pr": "hygiene",
    "work_unreadable": "hygiene",
    "triage_proposal": "review",
    "merge_queue_suspect": "epic",
}
CONSEQUENCE_ORDER = {"money": 0, "epic": 1, "review": 2, "wait": 3, "hygiene": 4}

_logger = logging.getLogger(__name__)


def _iso(value: Any) -> str:
    """Best-effort ISO-8601 string from a datetime | str | None ("" for None)."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _humanize_age(seconds: int) -> str:
    """Format a duration in seconds as a short human string (e.g. '6d 8h')."""
    if seconds >= 86400:
        d, rem = divmod(seconds, 86400)
        return f"{d}d {rem // 3600}h"
    if seconds >= 3600:
        h, rem = divmod(seconds, 3600)
        return f"{h}h {rem // 60}m"
    if seconds >= 60:
        m, s = divmod(seconds, 60)
        return f"{m}m {s}s"
    return f"{seconds}s"


@dataclass(frozen=True)
class NeedsYouSet:
    """Everything waiting on a person, and what could not be read to say so.

    ``projection`` is the work projection the entries were composed from, handed
    back so a caller needing the review-pressure reading takes it from THIS
    snapshot rather than reading the store a second time.
    """

    entries: list[DashboardRowDTO] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    as_of: dict[str, str] = field(default_factory=dict)
    projection: WorkProjectionDTO | None = None


def needs_you_set(
    store: Any, config: DispatchConfig, *, now: datetime | None = None
) -> NeedsYouSet:
    """The needs-you set: one entry per thing waiting on a person.

    Every source is fail-soft and named in ``unavailable`` when it raises, so
    one flaky reader degrades the set instead of sinking the payload it feeds.
    """
    now = now or datetime.now(UTC)
    now_iso = now.isoformat()
    unavailable: list[str] = []
    as_of: dict[str, str] = {}

    def source(name: str, fn: Callable[[], Any], default: Any) -> Any:
        """Run a reader; on any error, mark it unavailable and degrade."""
        try:
            value = fn()
        except Exception:  # noqa: BLE001 — fail-soft: one source never sinks the set
            unavailable.append(name)
            return default
        as_of[name] = now_iso
        return value

    projection: WorkProjectionDTO | None = source(
        "pr_reviews", lambda: work_projection(store, config, now=now), None
    )
    # Memoized rather than hoisted so a failure still reaches each source's own
    # `source()` and is named there.
    roster = _epic_roster_reader(store)
    epic_holds = _memoize(lambda: list(store.list_all_epic_holds()))

    def held_nodes() -> dict[str, frozenset[str]] | None:
        """The live hold table for the stale-hold check, or ``None`` for unread."""
        if "budget_holds" in unavailable:
            return None
        return _held_by_epic(epic_holds())

    entries: list[DashboardRowDTO] = []
    entries.extend(source("approval_holds", lambda: _approval_rows(store), []))
    entries.extend(
        source("budget_holds", lambda: _budget_rows(epic_holds(), roster, store), [])
    )
    entries.extend(
        source("stalled_epics", lambda: _stalled_rows(store, now, roster().live), [])
    )
    entries.extend(
        source(
            "work_rows",
            lambda: _work_rows(projection, store, config.branches.prefix),
            [],
        )
    )
    entries.extend(
        source(
            "epic_waits",
            lambda: _epic_wait_rows(
                roster().live, held_nodes(), _merged_waits(store, roster().live)
            ),
            [],
        )
    )
    entries.extend(source("orphan_prs", lambda: _orphan_rows(store), []))
    entries.extend(source("triage_proposals", lambda: _triage_rows(store), []))
    entries.extend(
        source(
            "merge_queue",
            lambda: _merge_queue_rows(store, config.project.repo, now),
            [],
        )
    )
    if not config.project.repo and any(
        entry.type == "merge_queue_suspect" for entry in entries
    ):
        # Stops this console cannot place in a project are served, not
        # hidden, and the source is named so no count reads as complete.
        unavailable.append("merge_queue")
        as_of.pop("merge_queue", None)

    collapsed = _without_executing(
        _collapse(entries),
        source(
            "executing_runs",
            lambda: executing_items(store, config, now),
            frozenset(),
        ),
    )
    _place_in_epics(
        collapsed, source("node_epics", lambda: _epic_by_item(roster()), {})
    )
    failures = merge_verify_failures(
        store,
        merge_items((e.item_id or "", e, e.epic_ref) for e in collapsed),
    )
    for entry in collapsed:
        item = entry.item_id or ""
        say_wait(
            entry,
            entry.attention_kind,
            item_id=item,
            failure=failures.get(item, ""),
        )

    return NeedsYouSet(
        entries=collapsed,
        unavailable=unavailable,
        as_of=as_of,
        projection=projection,
    )


def epic_entries(
    entries: Iterable[DashboardRowDTO], epic_ref: str
) -> list[DashboardRowDTO]:
    """The set, narrowed to one epic — the ENTRIES behind that epic's count."""
    return [e for e in entries if (e.epic_ref or "") == epic_ref]


def needs_you_by_epic(entries: Iterable[DashboardRowDTO]) -> dict[str, int]:
    """How many of the set each epic owns — one number per epic, from the set.

    An entry naming no epic is in no bucket.
    """
    counts: dict[str, int] = {}
    for entry in entries:
        ref = entry.epic_ref or ""
        if ref:
            counts[ref] = counts.get(ref, 0) + 1
    return counts


def needs_you_without_epic(entries: Iterable[DashboardRowDTO]) -> int:
    """How many of the set name no epic — the "no epic" bucket's size."""
    return sum(1 for entry in entries if not entry.epic_ref)


def _without_executing(
    entries: list[DashboardRowDTO], executing: frozenset[str]
) -> list[DashboardRowDTO]:
    """The set less every entry on an item a run is executing on."""
    return [e for e in entries if not (e.item_id and e.item_id in executing)]


def _epic_by_item(roster: _EpicRoster) -> dict[str, str]:
    """Which live epic each node belongs to."""
    by_item: dict[str, str] = {}
    for epic_ref, snapshot in roster.live:
        for node in (snapshot or {}).get("nodes") or ():
            if not isinstance(node, dict) or node.get("external"):
                continue
            node_id = str(node.get("id", ""))
            if node_id:
                by_item.setdefault(node_id, epic_ref)
    return by_item


def _place_in_epics(entries: list[DashboardRowDTO], by_item: dict[str, str]) -> None:
    """Fill in the epic an entry belongs to, where its own reader knew none.

    Never overwrites.
    """
    for entry in entries:
        if not entry.epic_ref and entry.item_id:
            entry.epic_ref = by_item.get(entry.item_id) or None


# One entry per waiting thing


def _collapse(entries: list[DashboardRowDTO]) -> list[DashboardRowDTO]:
    """One entry per item, in consequence order, with the others folded in.

    The highest-consequence entry wins (money before epic before review before a
    bare wait). What the losers know that the winner does not is folded into it
    rather than dropped.

    An entry naming no item is never collapsed.
    """
    entries.sort(key=lambda r: CONSEQUENCE_ORDER.get(r.consequence, 99))
    kept: dict[str, DashboardRowDTO] = {}
    out: list[DashboardRowDTO] = []
    for entry in entries:
        key = entry.item_id or ""
        if key == "":
            out.append(entry)
            continue
        winner = kept.get(key)
        if winner is None:
            kept[key] = entry
            out.append(entry)
            continue
        _fold_into(winner, entry)
    return out


#: The fields a collapsed entry donates to the one that outranked it, each only
#: when the winner has nothing of its own there.
_FOLDED_FIELDS = ("epic_ref", "issue_num", "url", "pr_number", "age", "work_unread")


def _fold_into(winner: DashboardRowDTO, loser: DashboardRowDTO) -> None:
    for name in _FOLDED_FIELDS:
        if not getattr(winner, name, None) and getattr(loser, name, None):
            setattr(winner, name, getattr(loser, name))


def _approval_rows(store: Any) -> list[DashboardRowDTO]:
    return [
        DashboardRowDTO(
            type="approval_hold",
            consequence=CONSEQUENCE["approval_hold"],
            reason=approval_reason(hold),
            primary_action="approve",
            issue_num=hold.issue_num,
            item_id=str(hold.issue_num) if hold.issue_num else "",
            estimate_usd=hold.estimate_usd,
            attention_kind="approval",
            # `kew approve <issue>` exists, but the console decides a spend
            # approval with its own button against `/api/approvals`.
            command="",
        )
        for hold in open_approval_holds(store)
    ]


def _budget_rows(
    holds: list[Any], roster: Callable[[], _EpicRoster], store: Any
) -> list[DashboardRowDTO]:
    """One entry per open epic hold a PERSON can clear, on an epic still live.

    *roster* is the shared walk (:func:`_epic_roster`), asked only when there
    is a hold to judge. When there IS a hold, a failed archive read propagates
    to :func:`needs_you_set`'s wrapper, which names this source and serves none
    of them.
    """
    rows = []
    epics = roster() if holds else _EpicRoster([], frozenset(), {})
    for hold in holds:
        attention = epic_hold_attention(hold)
        if attention is None or _hold_is_settled(hold, epics):
            continue
        # EpicHold carries the durable id (backfilled str of issue_num for
        # GitHub); a Linear node's real key rides here, not #0.
        item_id = getattr(hold, "item_id", "") or ""
        label, command = _hold_words(hold, item_id)
        rows.append(
            DashboardRowDTO(
                type="budget_hold",
                consequence=CONSEQUENCE["budget_hold"],
                age=_iso(hold.held_at),
                reason=attention.reason,
                # The console's own verbs read it. It is not the move: an
                # approve answers `not_held` on an `epic_holds` row, which is
                # what `command` is for.
                primary_action="approve",
                issue_num=hold.issue_num,
                item_id=item_id,
                epic_ref=hold.epic_ref,
                attention_kind=attention.kind,
                label=label,
                command=command,
                title=_node_title(epics, str(hold.epic_ref or ""), item_id),
                node_ids=_declaration_node_ids(store, hold, item_id),
            )
        )
    return rows


def _declaration_node_ids(store: Any, hold: Any, item_id: str) -> list[str]:
    """Every id a ``test_declarations_missing`` hold names, in full."""
    if not str(hold.reason or "").startswith(TEST_DECLARATIONS_HOLD_PREFIX):
        return []
    return list(store.epic_hold_node_ids(item_id))


def _node_title(epics: _EpicRoster, epic_ref: str, item_id: str) -> str:
    """The title a live epic's snapshot gives *item_id*, or ""."""
    for ref, snapshot in epics.live:
        if ref != epic_ref:
            continue
        for node in (snapshot or {}).get("nodes") or ():
            if isinstance(node, dict) and str(node.get("id", "")) == item_id:
                return str(node.get("title") or "")
    return ""


def _hold_is_settled(hold: Any, epics: _EpicRoster) -> bool:
    """Is there nothing left for a person to decide behind this hold?"""
    epic_ref = str(getattr(hold, "epic_ref", "") or "")
    if epic_ref in epics.retired:
        return True
    return hold_item_id(hold) in epics.done.get(epic_ref, frozenset())


def _hold_words(hold: Any, item_id: str) -> tuple[str, str]:
    """One hold's operator label and the command that clears it, filled in."""
    bucket = bucket_for(str(getattr(hold, "reason", "") or ""))
    label = bucket.label if bucket is not None else ""
    template = bucket.command if bucket is not None else UNBUCKETED_HELD_COMMAND
    return label, fill_command(
        template, epic=str(getattr(hold, "epic_ref", "") or ""), item=item_id
    )


@dataclass(frozen=True)
class _EpicRoster:
    """The epics split by whether a person still has work on them.

    ``live`` pairs each epic nobody has retired with its latest SNAPSHOT.
    ``retired`` is every ref on the other side of the line — the sources that
    start from a ROW rather than from the walk (an open epic hold) need the
    exclusion, not the inclusion, and a hold can name an epic the walk never
    reached.

    ``done`` is the per-NODE form of that exclusion: which nodes of each live
    epic the reconciled snapshot reads as ``done``.
    """

    live: list[tuple[str, dict[str, Any] | None]]
    retired: frozenset[str]
    done: dict[str, frozenset[str]]


def _epic_roster(store: Any) -> _EpicRoster:
    """Each epic, sorted into the live ones and the retired ones.

    An epic with no tick at all is LIVE.

    The snapshot each live entry carries is the RECONCILED one
    (:func:`kew.service.epics.reconciled_epic_snapshots`), which is also what
    decides the retirement.
    """
    archived = archived_epic_refs(store)
    # Seeded with the archived refs rather than collected from the walk: a hold
    # can name an epic that `list_epic_refs` no longer returns.
    retired = set(archived)
    refs = [ref for ref in store.list_epic_refs() if ref not in archived]
    snapshots = reconciled_epic_snapshots(
        store, {r: store.latest_epic_tick(r) for r in refs}
    )
    live: list[tuple[str, dict[str, Any] | None]] = []
    for epic_ref in refs:
        snapshot = snapshots.get(epic_ref)
        signal = snapshot.get("signal") if snapshot else None
        if epic_is_retired(signal, archived=False):
            retired.add(epic_ref)
            continue
        live.append((epic_ref, snapshot))
    return _EpicRoster(
        live=live,
        retired=frozenset(retired),
        done={
            ref: done_node_ids((snapshot or {}).get("nodes")) for ref, snapshot in live
        },
    )


def _memoize[T](read: Callable[[], T]) -> Callable[[], T]:
    """*read*, run at most once — and only if somebody asks.

    Only a SUCCESS is cached: a read that raised is re-run by the next caller.
    """
    held: list[T] = []

    def once() -> T:
        if not held:
            held.append(read())
        return held[0]

    return once


def _epic_roster_reader(store: Any) -> Callable[[], _EpicRoster]:
    """:func:`_epic_roster`, memoized — see :func:`_memoize`."""
    return _memoize(lambda: _epic_roster(store))


def _stalled_rows(
    store: Any, now: datetime, live: list[tuple[str, dict[str, Any] | None]]
) -> list[DashboardRowDTO]:
    rows = []
    for epic_ref, _snapshot in live:
        liveness = driver_liveness(store, epic_ref, now=now)
        if not liveness.driver_gone:
            continue
        age_s = int(liveness.age_s or 0)
        rows.append(
            DashboardRowDTO(
                type="stalled_epic",
                consequence=CONSEQUENCE["stalled_epic"],
                age=liveness.last_heartbeat_at or "",
                reason=f"driver gone — {epic_ref} — no tick in {_humanize_age(age_s)}",
                primary_action="resume",
                epic_ref=epic_ref,
                # `primary_action` says "resume", which is the console's verb
                # and not a command: `kew resume` clears the fleet-stop latch.
                # What restarts a driver nobody is ticking is `kew epic run`.
                command=fill_command(EPIC_RUN_COMMAND, epic=epic_ref),
            )
        )
    return rows


def _held_by_epic(holds: list[Any]) -> dict[str, frozenset[str]]:
    """Which node each epic still holds."""
    by_epic: dict[str, set[str]] = {}
    for hold in holds:
        ref = str(getattr(hold, "epic_ref", "") or "")
        by_epic.setdefault(ref, set()).add(hold_item_id(hold))
    return {ref: frozenset(ids) for ref, ids in by_epic.items()}


def _merged_waits(
    store: Any, live: list[tuple[str, dict[str, Any] | None]]
) -> frozenset[tuple[str, str]]:
    """Every live epic's journaled PR waits whose PR has merged, in one read."""
    nodes = [n for _, snapshot in live for n in (snapshot or {}).get("nodes") or ()]
    return merged_pr_waits(store, nodes)


def _epic_wait_rows(
    live: list[tuple[str, dict[str, Any] | None]],
    held: dict[str, frozenset[str]] | None,
    merged: frozenset[tuple[str, str]] = frozenset(),
) -> list[DashboardRowDTO]:
    """One entry per epic node whose journaled state waits on a person.

    The snapshot is a JOURNAL, not live state, so a journaled HOLD is checked
    against the live hold table (*held*, see
    :func:`kew.service.attention.stale_hold_wait`).

    A wait on a pull request is checked the same way, against the PR state the
    run row records (*merged*, see :func:`kew.service.attention.merged_pr_waits`).
    """
    rows = []
    for epic_ref, snapshot in live:
        epic_held = None if held is None else held.get(epic_ref, frozenset())
        for node in (snapshot or {}).get("nodes") or ():
            if pr_wait_merged(node, merged):
                continue
            row = _epic_wait_row(
                epic_ref, node, epic_held, (snapshot or {}).get("signal")
            )
            if row is not None:
                rows.append(row)
    return rows


def _epic_wait_row(
    epic_ref: str, node: Any, held: frozenset[str] | None, signal: Any = None
) -> DashboardRowDTO | None:
    if not isinstance(node, dict) or node.get("external"):
        return None
    node_id = str(node.get("id", ""))
    status = str(node.get("status") or "")
    stuck = node.get("stuck")
    if stale_hold_wait(stuck, node_id, held):
        return None
    wait = node_wait(status, stuck, signal=signal)
    if wait is None or not node_id:
        return None
    command = fill_command(wait.command, epic=epic_ref, item=node_id)
    return DashboardRowDTO(
        type="epic_wait",
        consequence=CONSEQUENCE["epic_wait"],
        age=_iso(node.get("status_since")),
        reason=f"{item_ref(node_id)} — {wait_reason(wait, status, stuck, command)}",
        primary_action=wait.action,
        issue_num=int(node_id) if node_id.isdecimal() else None,
        item_id=node_id,
        epic_ref=epic_ref,
        url=node.get("pr_url") or node.get("url"),
        attention_kind=wait.kind.value,
        label=wait.label,
        title=str(node.get("title") or ""),
        command=command,
    )


# One safest action -> one console verb. The action is derived ONCE, in
# kew.service.work; this table only names it for a button.
PRIMARY_ACTION = {
    "await_human_decision": "review",
    "address_review_feedback": "revise",
    "fix_checks": "fix-ci",
    "resolve_conflict": "resolve",
    "synchronize_tracker": "sync",
    "synchronize_source": "sync",
    "confirm_no_change": "confirm",
    "confirm_publication_risk": "confirm",
    "finalize_publication": "publish",
    "observe_remote": "refresh",
    "dispatch": "dispatch",
    "wait": "wait",
    "none": "inspect",
}


#: One safest action -> the command that performs it, as a template over the
#: facts the row already carries. A command is here only when this projection
#: holds every argument it needs. An action with no entry serves "".
SAFEST_COMMAND = {
    "finalize_publication": "kew finalize {run}",
    "observe_remote": "kew report sync",
}


def _work_rows(
    projection: WorkProjectionDTO | None, store: Any, prefix: str = ""
) -> list[DashboardRowDTO]:
    """One row per item the projection found waiting on a PERSON, plus the ones
    it could not read at all.

    Every row is keyed by the item its pull request CLOSES, never by
    the pull request's own number.

    Only the item's CURRENT pull request is judged (:func:`_current_prs`).
    """
    if projection is None:
        return []
    by_item = {rec_item_id(rec): rec for rec in store.list_syncable_runs()}
    own = {
        (view.identity.item_id or "", view.artifact.pr_url)
        for view in projection.views
        if view.artifact.pr_url
    }
    current = _current_prs(projection.views, by_item, prefix)
    rows = [
        row
        for view in projection.views
        if (row := _keyed_work_row(view, by_item, own, current, prefix)) is not None
    ]
    rows.extend(_unreadable_row(item_id) for item_id in projection.unreadable)
    return rows


def _keyed_work_row(
    view: WorkViewDTO,
    by_item: dict[str, Any],
    own: set[tuple[str, str]],
    current: dict[str, str],
    prefix: str,
) -> DashboardRowDTO | None:
    """*view*'s row keyed by the item it closes, or ``None`` when it has none:
    nobody is asked, the view is about a pull request its item has moved past,
    or the closed item's own view of the same pull request answers for it."""
    item_id = view.identity.item_id or ""
    closes = _closes(view, by_item, prefix)
    url = view.artifact.pr_url
    stale = bool(url) and current.get(closes, url) != url
    answered = closes != item_id and (closes, url) in own
    if stale or answered or not needs_a_person(view):
        return None
    return _work_row(view, by_item.get(item_id), closes)


def _current_prs(
    views: list[WorkViewDTO], by_item: dict[str, Any], prefix: str
) -> dict[str, str]:
    """Each item's CURRENT pull request, over every view that closes it.

    An open pull request outranks a closed or merged one — a branch has at most
    one open — and otherwise the latest-started run's does.
    """
    best: dict[str, tuple[tuple[bool, str], str]] = {}
    for view in views:
        url = view.artifact.pr_url
        if not url:
            continue
        rec = by_item.get(view.identity.item_id or "")
        is_open = str(getattr(rec, "pr_state", "") or "").lower() == "open"
        rank = (is_open, _iso(getattr(rec, "started_at", None)))
        closes = _closes(view, by_item, prefix)
        if closes not in best or rank > best[closes][0]:
            best[closes] = (rank, url)
    return {item: url for item, (_rank, url) in best.items()}


def _closes(view: WorkViewDTO, by_item: dict[str, Any], prefix: str) -> str:
    item_id = view.identity.item_id or ""
    rec = by_item.get(item_id)
    return closing_item(item_id, getattr(rec, "branch", "") or "", prefix)


def _work_row(view: WorkViewDTO, rec: Any, item_id: str = "") -> DashboardRowDTO:
    own = view.identity.item_id or ""
    item_id = item_id or own
    # A row re-keyed to the item its pull request closes names THAT issue, not
    # the PR number the run was recorded under.
    issue_num = int(item_id) if item_id != own else getattr(rec, "issue_num", None)
    kind = (
        "pr_review"
        if view.exception.state in PR_REVIEW_EXCEPTIONS
        else "work_exception"
    )
    return DashboardRowDTO(
        type=kind,
        consequence=CONSEQUENCE[kind],
        age=_iso(getattr(rec, "finished_at", None))
        or _iso(getattr(rec, "started_at", None)),
        reason=work_reason(view, item_id),
        primary_action=PRIMARY_ACTION.get(view.safest_action.action, "inspect"),
        issue_num=issue_num,
        item_id=item_id,
        url=view.artifact.pr_url,
        attention_kind=exception_kind(view),
        command=fill_command(
            SAFEST_COMMAND.get(view.safest_action.action, ""),
            run=view.identity.run_id or "",
        ),
    )


def _unreadable_row(item_id: str) -> DashboardRowDTO:
    return DashboardRowDTO(
        type="work_unreadable",
        consequence=CONSEQUENCE["work_unreadable"],
        reason=f"{item_ref(item_id)} — its work facts could not be read; this is"
        " not an item with nothing wrong",
        primary_action="inspect",
        item_id=item_id,
        # Survives :func:`_collapse` even when a higher-consequence entry on the
        # same item takes this one's place.
        work_unread=True,
    )


def _orphan_rows(store: Any) -> list[DashboardRowDTO]:
    return [
        DashboardRowDTO(
            type="orphan_pr",
            consequence=CONSEQUENCE["orphan_pr"],
            age=_iso(orphan.detected_at),
            reason=f"orphan PR — {orphan.reason}",
            primary_action="ack",
            pr_number=orphan.pr_number,
            url=orphan.url,
        )
        for orphan in store.list_orphan_prs()
    ]


MERGE_QUEUE_RUN_COMMAND = "kew merge queue run"
"""The command that resumes a stopped merge queue."""


def _merge_queue_rows(store: Any, repo: str, now: datetime) -> list[DashboardRowDTO]:
    """The rows for this project's merge queue, while it is stopped.

    Only the configured repo: ``kew merge queue run`` and ``list`` act on the
    project they are run in. With no repo every stop is served, each naming the
    checkout its command runs in.
    """
    reader = getattr(store, "list_merge_queue_suspects", None)
    if reader is None:
        # A fake store with no merge queue has no stopped queue to serve. A
        # FAILED read raises and is named in ``unavailable``.
        return []
    stops = [s for s in reader() if not repo or s.repo == repo]
    rows = []
    for suspect in stops:
        age_s = max(0, int((now - suspect.since).total_seconds()))
        where = "" if repo else f" in {suspect.repo}'s checkout"
        rows.append(
            DashboardRowDTO(
                type="merge_queue_suspect",
                consequence=CONSEQUENCE["merge_queue_suspect"],
                age=_iso(suspect.since),
                reason=(
                    f"merge queue stopped for {_humanize_age(age_s)} — "
                    f"{suspect.repo} — {suspect.state()} after {suspect.reason}; "
                    f"inspect with `kew merge queue list`{where}, repair main, "
                    "then resume"
                ),
                primary_action="resume",
                command=MERGE_QUEUE_RUN_COMMAND,
                attention_kind="merge_queue_suspect",
                # The row's name on Work; ``repo`` is its identity (`rowKey`).
                title=f"merge queue stopped — {suspect.repo}",
                repo=suspect.repo,
            )
        )
    return rows


TRIAGE_DECIDE_COMMAND = "kew triage decide {item}"
"""The command that resolves a triage proposal, filled with the row's item.

This is the ONLY thing that acts on a proposal: the station records what it
proposed and stops.
"""

#: What each outcome asks a person to do, in the words the row prints. Keyed on
#: the ``triage_decisions.outcome`` vocabulary.
_TRIAGE_WORDS = {
    "propose_dispatch": "dispatch",
    "ask": "ask",
    "duplicate_candidate": "close as duplicate",
    "human_decision": "decide",
    "split": "split",
    "unavailable": "triage unavailable",
}


def _triage_rows(store: Any) -> list[DashboardRowDTO]:
    """One row per unresolved triage proposal. Fail-soft via its own source."""
    reader = getattr(store, "list_unresolved_triage_decisions", None)
    if reader is None:
        # A fake or legacy store predating the station has no proposals to
        # serve. Distinguished from a FAILED read, which raises and is named.
        return []
    return [_triage_row(row) for row in reader()]


def _triage_row(row: Any) -> DashboardRowDTO:
    item_id = str(getattr(row, "item_id", "") or "")
    issue_num = getattr(row, "issue_num", None)
    command = fill_command(TRIAGE_DECIDE_COMMAND, item=item_id)
    return DashboardRowDTO(
        type="triage_proposal",
        consequence=CONSEQUENCE["triage_proposal"],
        age=_iso(getattr(row, "recorded_at", None)),
        reason=_triage_reason(row),
        # The exact command, not a verb: a proposal has no console button, so
        # the one thing a surface can print is what to run.
        primary_action=command,
        command=command,
        attention_kind="triage_proposal",
        label=_TRIAGE_WORDS.get(str(getattr(row, "outcome", "")), "decide"),
        item_id=item_id,
        issue_num=issue_num if isinstance(issue_num, int) and issue_num else None,
    )


def _triage_reason(row: Any) -> str:
    """The sentence an operator reads: what triage proposed, and off what.

    Taken from the stored ``decision_json`` reason the policy wrote. A row
    whose JSON cannot be read says so instead of printing a bare outcome name.
    """
    outcome = str(getattr(row, "outcome", "") or "")
    stored = _triage_decision_reason(row)
    if stored:
        return stored
    words = _TRIAGE_WORDS.get(outcome, outcome or "decide")
    return f"triage proposes: {words} (its recorded reason could not be read)"


def _triage_decision_reason(row: Any) -> str:
    try:
        decision = json.loads(getattr(row, "decision_json", "") or "{}")
    except (TypeError, ValueError):
        _logger.warning(
            "Triage proposal %s has unreadable decision JSON; the needs-you row"
            " falls back to its outcome name",
            getattr(row, "id", "?"),
        )
        return ""
    reason = decision.get("reason") if isinstance(decision, dict) else None
    return str(reason) if isinstance(reason, str) and reason else ""
