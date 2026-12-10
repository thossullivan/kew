"""Node-addressable "needs you" attention, in the judgment queue's own rules.

Only *node-addressable* attention is composed — an item's artifact awaiting a
human decision, an item's other judgment-queue exception, and an open spend
approval hold.

Silence on failure: a node's ``attention`` of ``None`` means "no person is
waited on" ONLY when the returned ``unavailable`` names nothing.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from kew.approval_basis import approval_sentence
from kew.epic_archive import epic_is_retired, is_archived
from kew.epic_holds import holds_node_out_of_frontier, safe_hold_reason
from kew.epic_node_states import DONE
from kew.ids import GITHUB_ID_RE, MAX_ISSUE_NUM_DIGITS, item_ref
from kew.pr_states import MERGED, pr_states_by_url
from kew.report import open_approval_holds
from kew.service.merge_verify_reading import (
    VerifyUnreadable,
    failed_verify_sentence,
    item_merge_verify,
    read_verify_rows,
)
from kew.service.models import (
    DashboardRowDTO,
    NodeAttentionDTO,
    WaitLinkDTO,
    WorkProjectionDTO,
    WorkViewDTO,
)
from kew.service.work import (
    PullRequestFact,
    cached_pull_request,
    compose_work_projection,
    pending_run_max_age_s,
    run_executing,
)
from kew.waits import (
    WaitClassification,
    bucket_for,
    classify_epic_wait,
    classify_wait,
    fill_command,
    wait_label,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kew.config import DispatchConfig

_logger = logging.getLogger(__name__)

#: One item's journaled tree state and the instant it was read at.
_MergeStates = dict[str, tuple[str | None, str | None]]

# The canonical work projection's exceptions that are an ARTIFACT awaiting a
# person. Everything here keeps the shipped ``pr_review`` row type; everything
# else the projection can name gets the ``work_exception`` type.
PR_REVIEW_EXCEPTIONS = frozenset(
    {
        "awaiting_human_decision",
        "changes_requested",
        "checks_failing",
        "merge_conflict",
        "declined",
        "judgment_unknown",
        "source_desynchronized",
    }
)

#: Projection exceptions that are kew's OWN clock rather than a person's move.
QUIET_EXCEPTIONS = frozenset(
    {
        "none",
        "in_flight",
        "review_in_flight",
        "review_remediation_due",
        "review_round_due",
        "terminal_failure",
        "remote_unavailable",
    }
)


def needs_a_person(view: WorkViewDTO) -> bool:
    """Whether this projection view is a thing a PERSON has to do."""
    return view.exception.state not in QUIET_EXCEPTIONS


# Named entries in ``AttentionJoin.unavailable``. ``UNREADABLE_PROJECTION`` also
# covers "the join was never attempted" (no config passed).
UNREADABLE_PROJECTION = "attention"
UNREADABLE_HOLDS = "attention:approval_holds"
UNREADABLE_EPIC_HOLDS = "attention:epic_holds"
UNREADABLE_ARCHIVE = "attention:epic_archive"


def unreadable_item(item_id: str) -> str:
    """The ``unavailable`` entry naming ONE item whose work facts failed."""
    return f"attention:{item_id}"


@dataclass(frozen=True)
class AttentionJoin:
    """Attention by node id, plus what could not be read to compose it."""

    by_node: dict[str, NodeAttentionDTO] = field(default_factory=dict)
    unavailable: list[str] = field(default_factory=list)


def rec_item_id(rec: Any) -> str:
    """The record's durable item id, falling back to the stringified issue
    number for a pre-item_id row."""
    item_id = getattr(rec, "item_id", None)
    if item_id:
        return str(item_id)
    return str(getattr(rec, "issue_num", "") or "")


def work_projection(
    store: Any,
    config: DispatchConfig,
    *,
    item_ids: Iterable[str] | None = None,
    now: datetime | None = None,
) -> WorkProjectionDTO:
    """The snapshot-bound projection every judgment surface is read from.

    One held read snapshot over every item with a live delivery artifact, plus
    ONE human-review pressure reading shared by all of them.

    ``item_ids`` narrows the projection to those items; ``None`` keeps every
    syncable item.
    """
    scope = None if item_ids is None else sorted({str(n) for n in item_ids if n})
    syncable = list(
        store.list_syncable_runs()
        if scope is None
        else store.list_syncable_runs(item_ids=scope)
    )
    merge_states = _journaled_merge_states(store, scope)
    cached = {
        rec_item_id(rec): _cached_artifact(rec, merge_states, now=now)
        for rec in syncable
        if rec.pr_url
    }
    return compose_work_projection(
        store,
        list(cached),
        pull_requests=cached,
        delivery_repo=config.project.repo or None,
        composed_at=now,
        pending_max_age_s=pending_run_max_age_s(config),
        # A governed epic node with no round yet is kew's move, not a merge
        # decision — but only where this host runs the review stage.
        review_governed=config.review.adversarial,
    )


#: What an item with nothing journaled about its tree answers: no state, and no
#: instant to age one by.
_NO_MERGE_STATE: tuple[str | None, str | None] = (None, None)


#: Rows asked for per page of the journaled-fact read, and how many pages one
#: projection follows before it stops.
_MERGE_STATE_PAGE = 1000
_MERGE_STATE_MAX_PAGES = 20

_NO_JOURNAL_READER = "this store does not journal the driver's pull-request facts"
_REFUSED_JOURNAL_READ = "the journaled merge-state read refused: "
_TRUNCATED_JOURNAL_READ = (
    "the journaled merge-state read stopped after "
    f"{_MERGE_STATE_PAGE * _MERGE_STATE_MAX_PAGES} rows"
)


@dataclass(frozen=True)
class _JournaledMergeStates:
    """The journaled tree states one projection read, and what it did NOT read."""

    by_item: _MergeStates = field(default_factory=dict)
    unread: str | None = None
    #: ``item_id -> head commit`` off the same rows: the head a review
    #: round is held against.
    heads: dict[str, str] = field(default_factory=dict)


def _cached_artifact(
    record: Any, journaled: _JournaledMergeStates, *, now: datetime | None
) -> PullRequestFact:
    """One syncable run's cached artifact, with its journaled tree state."""
    item_id = rec_item_id(record)
    merge_state, read_at = journaled.by_item.get(item_id, _NO_MERGE_STATE)
    return cached_pull_request(
        record,
        merge_state=merge_state,
        merge_state_at=read_at,
        merge_state_unread=None if merge_state is not None else journaled.unread,
        head_sha=journaled.heads.get(item_id),
        now=now,
    )


def _journaled_merge_states(
    store: Any, scope: list[str] | None
) -> _JournaledMergeStates:
    """``item_id -> (mergeStateStatus, when it was read)``.

    The reading instant travels WITH the state, and it is the snapshot's
    ``merge_state_at`` rather than its tick.

    A store too old to answer, a read that refuses, and a walk that hit the page
    cap all leave the states they did not reach ``unknown`` and NAME why in
    ``unread``. An empty map is never a claim that nothing conflicts.
    """
    reader = getattr(store, "latest_node_pr_facts", None)
    if not callable(reader):
        return _JournaledMergeStates(unread=_NO_JOURNAL_READER)
    wanted = None if scope is None else set(scope)
    states: _MergeStates = {}
    heads: dict[str, str] = {}
    after: tuple[str, str] | None = None
    for _page in range(_MERGE_STATE_MAX_PAGES):
        try:
            rows = list(reader(limit=_MERGE_STATE_PAGE, after=after))
        except Exception as exc:  # noqa: BLE001 - a refused read is NAMED
            _logger.warning("could not read journaled merge states", exc_info=True)
            unread = f"{_REFUSED_JOURNAL_READ}{exc}"
            return _JournaledMergeStates(states, unread, heads)
        states.update(_merge_states_of(rows, wanted))
        heads.update(_heads_of(rows, wanted))
        if len(rows) < _MERGE_STATE_PAGE or _every_item_answered(wanted, states):
            return _JournaledMergeStates(states, heads=heads)
        after = (str(rows[-1].epic_ref), str(rows[-1].item_id))
    return _JournaledMergeStates(states, _TRUNCATED_JOURNAL_READ, heads)


def _merge_states_of(rows: Iterable[Any], wanted: set[str] | None) -> _MergeStates:
    """One page's rows as merge states, narrowed to the projection's items."""
    out: _MergeStates = {}
    for row in rows:
        item = str(row.item_id)
        if not getattr(row, "merge_state", None):
            continue
        if wanted is not None and item not in wanted:
            continue
        out[item] = (
            str(row.merge_state),
            _opt_text(getattr(row, "merge_state_at", None)),
        )
    return out


def _heads_of(rows: Iterable[Any], wanted: set[str] | None) -> dict[str, str]:
    """One page's rows as journaled heads, narrowed to the projection's items."""
    return {
        str(row.item_id): str(row.head_oid)
        for row in rows
        if getattr(row, "head_oid", None)
        and (wanted is None or str(row.item_id) in wanted)
    }


def _every_item_answered(wanted: set[str] | None, states: _MergeStates) -> bool:
    """Whether a scoped walk can stop: every item it was asked about answered."""
    return wanted is not None and wanted <= states.keys()


def _opt_text(value: Any) -> str | None:
    """A non-empty string, or None — the shape an absent snapshot key takes."""
    text = str(value or "").strip()
    return text or None


def work_reason(view: WorkViewDTO, item_id: str) -> str:
    """One item's judgment-queue line: the shipped wording for the ordinary
    case, the exception's own detail for everything else."""
    ref = item_ref(item_id)
    if view.exception.state == "awaiting_human_decision":
        return f"PR open for {ref} — awaiting review"
    detail = view.exception.detail or view.safest_action.reason
    return f"{ref} — {view.exception.state.replace('_', ' ')}: {detail}"


#: An approval hold's reason, before its basis (:func:`approval_reason`).
_APPROVAL_LEAD = "awaiting approval"
_APPROVAL_SEP = " — "


def approval_reason(hold: Any) -> str:
    """One approval hold's reason line: the lead, then the estimate's basis."""
    basis = getattr(hold, "basis", "")
    return f"{_APPROVAL_LEAD}{_APPROVAL_SEP}{basis}" if basis else _APPROVAL_LEAD


def _approval_sentence(reason: str, estimate_usd: float | None) -> str:
    """An approval hold as the action it waits on, from the reason above."""
    text = str(reason or "").strip()
    if text == _APPROVAL_LEAD:
        basis = ""
    elif text.startswith(_APPROVAL_LEAD + _APPROVAL_SEP):
        basis = text[len(_APPROVAL_LEAD + _APPROVAL_SEP) :]
    else:
        basis = text
    return approval_sentence(basis, estimate_usd)


# One sentence per wait

#: The kinds whose move is a merge on the forge.
MERGE_KINDS = frozenset({"merge_decision", "merge_ready"})

_LEADING_REF = re.compile(r"^\S+ — ")

#: A driver's machine token at the head of a reason (``review_rounds_exhausted:``,
#: ``merge_gate_touched@a1b2c3``): it needs an underscore or a hyphen, which is
#: what tells it apart from the first word of a sentence somebody wrote.
_MACHINE_TOKEN = re.compile(r"^[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+(?:@[^\s:]*)?\s*:?\s*")

#: A reason's ``— raise <key>`` clause: an action, kept only when no command on
#: the row already says the move.
_RAISE_CLAUSE = re.compile(r"\s*[—-]\s*raise\s.*$")
_DETAIL_EDGE = " :—-"

#: A pull request's URL and its number. Stricter than :data:`_PR_NUMBER_IN_URL`
#: on purpose: an epic wait's ``url`` falls back to the node's ISSUE when it has
#: no pull request.
_PR_URL = re.compile(r"/(?:pull|pulls|pr|merge_requests)/(\d+)/?$")


def _merge_pr(kind: str, url: Any) -> str:
    """The PR number a merge wait is made on, or "" for any other wait."""
    if kind not in MERGE_KINDS:
        return ""
    found = _PR_URL.search(str(url or "").strip())
    return found.group(1) if found else ""


def _is_bare_key(body: str) -> bool:
    """Whether *body* is its bucket's whole machine key and nothing else."""
    bucket = bucket_for(body)
    return bucket is not None and body == bucket.prefix


def _merge_sentence(number: str, failure: str) -> str:
    """A merge's sentence: the decision, led by its head's failure when it has one."""
    if failure:
        return f"{failure} — the merge decision is yours"
    return f"PR #{number} is open — the merge decision is yours"


def wait_sentence(
    kind: str,
    reason: str,
    command: str = "",
    url: Any = None,
    failure: str = "",
    estimate_usd: float | None = None,
) -> str:
    """One wait in one sentence — the words every console surface prints.

    *failure* is the merge verify's failure at the PR's current head
    (:func:`merge_verify_failures`).
    """
    if kind == "approval":
        return _approval_sentence(reason, estimate_usd)
    number = _merge_pr(kind, url)
    if number:
        return _merge_sentence(number, failure)
    body = _LEADING_REF.sub("", str(reason or "").strip(), count=1)
    label = wait_label(body)
    if not label:
        return body
    if _is_bare_key(body):
        return label
    if body.startswith(label):
        detail = body[len(label) :]
    else:
        detail = _MACHINE_TOKEN.sub("", body, count=1)
    detail = detail.strip(_DETAIL_EDGE)
    if detail.startswith(label):
        # A bucket whose prefix spells its label out after a machine token
        # says the label once.
        detail = detail[len(label) :].strip(_DETAIL_EDGE + ";")
    if command:
        detail = _RAISE_CLAUSE.sub("", detail).strip()
    return f"{label}: {detail}" if detail else label


def wait_link(kind: str, url: Any) -> WaitLinkDTO | None:
    """A merge's move, as the link to the pull request it is made on."""
    number = _merge_pr(kind, url)
    if not number:
        return None
    return WaitLinkDTO(label=f"Open PR #{number} to merge", href=str(url).strip())


#: Where the Work screen draws an item's MERGE VERIFY section.
MERGE_VERIFY_ANCHOR = "merge-verify"


def verify_link(kind: str, url: Any, item_id: str, failure: str) -> WaitLinkDTO | None:
    """A merge over a failed verify's first move: read the failure.

    The item's MERGE VERIFY section on Work, which names the failing tests.
    ``None`` for any wait that is not a merge over a failure at its head.
    """
    if not failure or not item_id or not _merge_pr(kind, url):
        return None
    return WaitLinkDTO(
        label="See the failed merge verify",
        href=f"/work?item={quote(item_id, safe='')}#{MERGE_VERIFY_ANCHOR}",
    )


#: The unreadable-verify reasons already warned about, so a store that cannot
#: answer warns once rather than on every poll that composes the set.
_unreadable_warned: set[tuple[str, str]] = set()
_UNREADABLE_WARNED_MAX = 256


def _warn_unreadable(subject: str, exc: VerifyUnreadable) -> None:
    """Say why *subject*'s merge keeps today's sentence: its verify was not read."""
    key = (subject, str(exc))
    if key in _unreadable_warned:
        return
    if len(_unreadable_warned) >= _UNREADABLE_WARNED_MAX:
        _unreadable_warned.clear()
    _unreadable_warned.add(key)
    _logger.warning(
        "merge verify unreadable for %s, so its merge keeps today's sentence: %s",
        subject,
        exc,
    )


def merge_verify_failures(
    store: Any, items: Mapping[str, str | None]
) -> dict[str, str]:
    """Each of *items* whose merge verify failed at its PR's current head.

    *items* maps an item id to the epic it was read under (``None`` for none).
    The value is :func:`failed_verify_sentence`'s. Fail-soft: an item whose
    verify cannot be read is left out.
    """
    if not items:
        return {}
    try:
        rows = read_verify_rows(store)
    except VerifyUnreadable as exc:
        _warn_unreadable("the needs-you set", exc)
        return {}
    failures: dict[str, str] = {}
    for item_id, epic_ref in items.items():
        try:
            verify = item_merge_verify(store, item_id, epic_ref=epic_ref, rows=rows)
        except VerifyUnreadable as exc:
            _warn_unreadable(item_id, exc)
            continue
        failure = failed_verify_sentence(verify)
        if failure:
            failures[item_id] = failure
    return failures


def merge_items(
    waits: Iterable[tuple[str, NodeAttentionDTO | DashboardRowDTO, str | None]],
) -> dict[str, str | None]:
    """The item and epic of every merge wait among *waits* (id, dto, epic)."""
    return {
        item_id: epic_ref
        for item_id, dto, epic_ref in waits
        if item_id and _merge_pr(_kind_of(dto), dto.url)
    }


def _kind_of(dto: NodeAttentionDTO | DashboardRowDTO) -> str:
    return dto.kind if isinstance(dto, NodeAttentionDTO) else dto.attention_kind


def say_wait(
    dto: NodeAttentionDTO | DashboardRowDTO,
    kind: str,
    *,
    item_id: str = "",
    failure: str = "",
) -> NodeAttentionDTO | DashboardRowDTO:
    """Write *dto*'s ``sentence`` and links — the only writer of any of them.

    *failure* is the merge verify's failure at the PR's head, from
    :func:`merge_verify_failures`, for the item *item_id* names.
    """
    dto.sentence = wait_sentence(
        kind,
        dto.reason,
        dto.command,
        dto.url,
        failure,
        getattr(dto, "estimate_usd", None),
    )
    dto.link = wait_link(kind, dto.url)
    dto.verify_link = verify_link(kind, dto.url, item_id, failure)
    return dto


def compose_node_attention(
    store: Any,
    config: DispatchConfig | None,
    node_ids: Iterable[str],
    *,
    nodes: Iterable[Mapping[str, Any]] | None = None,
    epic_ref: str | None = None,
    signal: Any = None,
    now: datetime | None = None,
) -> AttentionJoin:
    """Join the needs-you set onto *node_ids* (each a durable item id).

    ``config`` is the dispatch config the projection needs; ``None`` means the
    caller is not asking for the join, which is reported as unavailable rather
    than as an epic where nobody is waiting.

    ``nodes`` is the journaled snapshot's own node dicts — the ones *node_ids*
    was read off. Passing none composes the projection and the holds alone.

    ``epic_ref`` is the epic *node_ids* was read off, and it scopes the
    epic-hold read to that epic. Passing none falls back to the cross-epic
    read.

    ``signal`` is that snapshot's driver signal, and with *epic_ref* it decides
    whether the epic is RETIRED — in which case the join is EMPTY. The gate
    lives here rather than in each caller so every surface composed through
    this function is gated identically: a detail read and the live stream that
    overwrites it may not disagree about one epic.

    A node this snapshot only holds a boundary copy of leaves the join too.
    Both gates exist to keep ONE invariant: a node carries attention here
    exactly when the needs-you set files a row for this epic about it.
    """
    ids = {str(n) for n in node_ids if n}
    if not ids:
        return AttentionJoin()
    if config is None:
        return AttentionJoin({}, [UNREADABLE_PROJECTION])
    retired, retired_unreadable = _retirement(store, epic_ref, signal)
    if retired:
        return AttentionJoin({}, retired_unreadable)
    ids -= boundary_ids(nodes)
    if not ids:
        return AttentionJoin()
    holds, epic_unreadable = _read_epic_holds(store, epic_ref)
    waits = _wait_attention_by_node(
        nodes,
        ids,
        held_items(holds),
        epic_ref,
        merged_pr_waits(store, nodes),
        signal=signal,
    )
    projected, unreadable = _projection_attention(store, config, ids, now)
    # A hold on a node this snapshot reads DONE is not a decision anybody can
    # make.
    epic_holds = _epic_hold_attention(holds, ids - done_node_ids(nodes))
    approvals, holds_unreadable = _approval_attention(store, ids)
    # Later sources overwrite earlier ones, in the console's own consequence
    # order: money (an approval, then an epic hold) outranks review, which
    # outranks a bare wait.
    joined = {**waits, **projected, **epic_holds, **approvals}
    joined, unread_runs = _without_running(joined, store, config, now)
    unreadable = [*unreadable, *unread_runs]
    failures = merge_verify_failures(
        store, merge_items((node, dto, epic_ref) for node, dto in joined.items())
    )
    for node, attention in joined.items():
        say_wait(
            attention, attention.kind, item_id=node, failure=failures.get(node, "")
        )
    return AttentionJoin(joined, [*unreadable, *epic_unreadable, *holds_unreadable])


def _without_running(
    joined: dict[str, NodeAttentionDTO],
    store: Any,
    config: DispatchConfig | None,
    now: datetime | None,
) -> tuple[dict[str, NodeAttentionDTO], list[str]]:
    """*joined* less every node a run is executing on."""
    try:
        running = executing_items(store, config, now or datetime.now(UTC))
    except Exception:  # noqa: BLE001 — fail-soft: confess, never sink the join
        return joined, [UNREADABLE_PROJECTION]
    return {k: v for k, v in joined.items() if k not in running}, []


def executing_items(
    store: Any, config: DispatchConfig | None, now: datetime
) -> frozenset[str]:
    """Every item a run is executing on right now.

    "Executing" is a ``pending`` run row inside the projection's own in-flight
    bound (:func:`kew.service.work.run_executing`).
    """
    reader = getattr(store, "list_pending", None)
    if reader is None:
        # A fake or legacy store with no run rows has nothing executing. A
        # FAILED read is different: it raises, and the caller names it.
        return frozenset()
    bound = pending_run_max_age_s(config)
    prefix = config.branches.prefix if config is not None else ""
    items: set[str] = set()
    for rec in reader():
        if not run_executing(rec, now=now, max_age_s=bound):
            continue
        own = rec_item_id(rec)
        branch = str(getattr(rec, "branch", "") or "")
        items.update((own, closing_item(own, branch, prefix)))
    items.discard("")
    return frozenset(items)


def closing_item(item_id: str, branch: str, prefix: str) -> str:
    """The item a pull request on *branch* closes — *item_id* unless the branch
    is kew's own ``<prefix><n>`` for a different GitHub item *n*."""
    if not prefix or not branch.startswith(prefix):
        return item_id
    tail = branch[len(prefix) :]
    return tail if GITHUB_ID_RE.fullmatch(tail) else item_id


def boundary_ids(nodes: Iterable[Mapping[str, Any]] | None) -> frozenset[str]:
    """The node ids this snapshot only holds a BOUNDARY COPY of.

    ``build_graph`` copies a resolved out-of-epic dependency into every epic
    that depends on it, flagged ``external``, and the epic that OWNS the node is
    the one where a person can act.

    ``None`` nodes (a caller that passed no snapshot) names no boundary.
    """
    return frozenset(
        str(node.get("id", ""))
        for node in nodes or ()
        if isinstance(node, Mapping) and node.get("external")
    )


def done_node_ids(nodes: Iterable[Mapping[str, Any]] | None) -> frozenset[str]:
    """The node ids this snapshot reads as ``done``.

    ``done`` and not every terminal state: the driver's own hold precedence
    exempts a LANDED node and nothing else (``overlay._hold_stands``), so a
    ``cancelled`` node's hold still stands there and must still stand here.

    ``None`` nodes names nothing settled.
    """
    return frozenset(
        str(node.get("id", ""))
        for node in nodes or ()
        if isinstance(node, Mapping) and str(node.get("status") or "") == DONE
    )


def _retirement(
    store: Any, epic_ref: str | None, signal: Any
) -> tuple[bool, list[str]]:
    """Whether this epic is retired, and what could not be read to say so.

    An UNREADABLE ledger degrades to retired and is NAMED, never swallowed.
    """
    terminal = epic_is_retired(signal, archived=False)
    if terminal or epic_ref is None:
        return terminal, []
    try:
        archived = is_archived(store, epic_ref)
    except Exception:  # noqa: BLE001 — named as unavailable, never a clean None
        return True, [UNREADABLE_ARCHIVE]
    return epic_is_retired(signal, archived=archived), []


def _projection_attention(
    store: Any, config: DispatchConfig, ids: set[str], now: datetime | None
) -> tuple[dict[str, NodeAttentionDTO], list[str]]:
    try:
        projection = work_projection(store, config, item_ids=ids, now=now)
    except Exception:  # noqa: BLE001 — named as unavailable, never a clean None
        return {}, [UNREADABLE_PROJECTION]
    by_node = {
        view.identity.item_id or "": _exception_attention(view)
        for view in projection.views
        if (view.identity.item_id or "") in ids and needs_a_person(view)
    }
    return by_node, [
        unreadable_item(item_id)
        for item_id in sorted(projection.unreadable)
        if item_id in ids
    ]


def exception_kind(view: WorkViewDTO) -> str:
    """The attention kind one projection exception is, in the join's words."""
    if view.exception.state == "awaiting_human_decision":
        return "merge_decision"
    return "work_exception"


def _exception_attention(view: WorkViewDTO) -> NodeAttentionDTO:
    item_id = view.identity.item_id or ""
    return NodeAttentionDTO(
        kind=exception_kind(view),
        reason=work_reason(view, item_id),
        url=view.artifact.pr_url,
    )


def _approval_attention(
    store: Any, ids: set[str]
) -> tuple[dict[str, NodeAttentionDTO], list[str]]:
    # Holds are keyed by issue number, so only an id that IS one can ever match
    # a hold below. The digit bound is the int64 bind limit
    # (:data:`MAX_ISSUE_NUM_DIGITS`).
    issue_nums = [
        int(node_id)
        for node_id in ids
        if node_id.isdecimal() and len(node_id) <= MAX_ISSUE_NUM_DIGITS
    ]
    if not issue_nums:
        return {}, []
    try:
        holds = open_approval_holds(store, issue_nums=issue_nums)
    except Exception:  # noqa: BLE001 — named as unavailable, never a clean None
        return {}, [UNREADABLE_HOLDS]
    return {
        str(hold.issue_num): NodeAttentionDTO(
            kind="approval", reason=approval_reason(hold)
        )
        for hold in holds
        if str(hold.issue_num) in ids
    }, []


# The epic's own waits

# Statuses that are a wait on a PERSON when the driver recorded no reason for
# them. The status word doubles as the lookup key because `STALL_BUCKETS` is
# prefixed on exactly these words.
_WAIT_STATUSES = frozenset(
    {
        "in_review",
        "awaiting_continuation",
        "awaiting_publication",
        "awaiting_no_change",
        "held",
    }
)
# The one status that is held by definition, so an unbucketed reason on it still
# earns the generic "clear the hold" attention rather than going silent.
_HELD_STATUS = "held"


def node_wait(
    status: str, stuck: Any, *, signal: Any = None
) -> WaitClassification | None:
    """What this journaled node state asks of a person, or None for nobody.

    ``stuck`` is the driver's recorded reason (snapshot ``nodes[].stuck``) and
    is preferred when present.

    *signal* is the snapshot's driver signal: an unarmed node is a person's
    move only on a STALLED epic (``kew.waits.classify_epic_wait``).
    """
    state = str(status or "")
    reason = str(stuck or "")
    if not reason and state not in _WAIT_STATUSES:
        return None
    held = state == _HELD_STATUS or holds_node_out_of_frontier(reason)
    return classify_epic_wait(reason or state, held=held, signal=signal)


#: A command quoted in a stored reason, with the clause that introduces it AND
#: every alternative chained onto it. Commands are computed
#: (``kew.waits.fill_command``), never read out of text.
_QUOTED_COMMAND = re.compile(
    r"[;,]?\s*(?:\b(?:or|and)\s+)?(?:\b[\w-]+\s+){0,3}?`kew\b[^`]*`"
)

#: What may be left dangling at either end once a command clause is lifted out:
#: the separator that introduced it and the dash the driver writes before a
#: remedy.
_CLAUSE_EDGE = " ;,:—–-"


def wait_reason(
    wait: WaitClassification, status: str, stuck: Any, command: str = ""
) -> str:
    """One wait's line: the driver's own reason when it recorded one, else the
    bucket's operator label, else the bare status word.

    *command* is the row's OWN command, already filled
    (``kew.waits.fill_command``), and a ``kew`` command quoted in the driver's
    text is dropped only when it is there to replace it.
    """
    reason = str(stuck or "")
    if command:
        reason = _QUOTED_COMMAND.sub("", reason).strip(_CLAUSE_EDGE)
    if reason:
        return safe_hold_reason(reason)
    return wait.label or str(status or "")


def stale_hold_wait(stuck: Any, node_id: str, held: frozenset[str] | None) -> bool:
    """Whether this journaled wait quotes a hold the live table no longer has.

    Only HOLD-backed waits are checked.

    ``held`` of ``None`` is an UNREADABLE hold table, not an empty one, and
    suppresses nothing.
    """
    if held is None:
        return False
    return holds_node_out_of_frontier(str(stuck or "")) and node_id not in held


#: The waits whose subject is the node's open PULL REQUEST: a merge decision
#: (``in_review`` and its aged-out form) and a PR whose checks stopped moving.
#: Once that pull request has merged, none of them is anybody's move.
PR_WAIT_PREFIXES = frozenset({"in_review", "review-stalled", "ci-stalled"})

#: A pull request's number is the last path segment of its URL — a URL shape
#: this cannot read answers "no number", which suppresses nothing.
_PR_NUMBER_IN_URL = re.compile(r"/(\d+)/?$")


def _pr_number(pr_url: Any) -> str:
    found = _PR_NUMBER_IN_URL.search(str(pr_url or "").strip())
    return found.group(1) if found else ""


def _pr_wait(node: Any) -> tuple[str, str] | None:
    """``(node id, PR number)`` when this journaled node waits on its own PR."""
    if not isinstance(node, Mapping) or node.get("external"):
        return None
    node_id = str(node.get("id", ""))
    number = _pr_number(node.get("pr_url"))
    if not node_id or not number:
        return None
    reason = str(node.get("stuck") or "") or str(node.get("status") or "")
    bucket = bucket_for(reason)
    if bucket is None or bucket.prefix not in PR_WAIT_PREFIXES:
        return None
    return node_id, number


def _runs_by_item(store: Any, item_ids: list[str]) -> dict[str, list[Any]]:
    """Every run of *item_ids* — one query where the store can batch it."""
    batched = getattr(store, "list_by_items", None)
    if callable(batched):
        return dict(batched(item_ids))
    return {item_id: list(store.list_by_item(item_id)) for item_id in item_ids}


def merged_pr_waits(
    store: Any, nodes: Iterable[Mapping[str, Any]] | None
) -> frozenset[tuple[str, str]]:
    """The journaled PR waits whose pull request the store records MERGED.

    Keyed on ``(node id, PR number)`` and matched against the PR the JOURNAL
    names, not any PR the item ever had.

    A refused run read suppresses nothing and says so in the log.
    """
    wanted = {pair for node in nodes or () if (pair := _pr_wait(node))}
    if not wanted:
        return frozenset()
    try:
        runs = _runs_by_item(store, sorted({node_id for node_id, _ in wanted}))
    except Exception:  # noqa: BLE001 — fail soft, logged
        _logger.warning(
            "could not read run PR states; journaled merge waits stand",
            exc_info=True,
        )
        return frozenset()
    return frozenset(
        (node_id, number)
        for node_id, number in wanted
        if number in _merged_numbers(runs.get(node_id, ()))
    )


def _merged_numbers(runs: Iterable[Any]) -> set[str]:
    """The numbers of the PRs *runs* record merged."""
    return {
        _pr_number(url)
        for url, state in pr_states_by_url(runs).items()
        if state == MERGED
    }


def pr_wait_merged(node: Any, merged: frozenset[tuple[str, str]]) -> bool:
    """Whether this node's journaled wait is on a PR :func:`merged_pr_waits`
    found merged."""
    pair = _pr_wait(node)
    return pair is not None and pair in merged


def hold_item_id(hold: Any) -> str:
    """The node id one epic hold is keyed on (durable id, legacy number)."""
    return str(getattr(hold, "item_id", "") or getattr(hold, "issue_num", ""))


def held_items(holds: list[Any] | None) -> frozenset[str] | None:
    """The node ids *holds* currently holds — ``None`` for an unreadable read."""
    if holds is None:
        return None
    return frozenset(hold_item_id(hold) for hold in holds)


def wait_attention(
    status: str,
    stuck: Any,
    url: str | None,
    *,
    epic_ref: str = "",
    node_id: str = "",
    signal: Any = None,
) -> NodeAttentionDTO | None:
    """One node's wait as attention, or None when nobody is waited on.

    *epic_ref* and *node_id* are what turn the bucket's command TEMPLATE into a
    line an operator can paste; without both, ``fill_command`` serves "" rather
    than a half-filled one.
    """
    wait = node_wait(status, stuck, signal=signal)
    if wait is None:
        return None
    command = fill_command(wait.command, epic=epic_ref, item=node_id)
    return NodeAttentionDTO(
        kind=wait.kind.value,
        reason=wait_reason(wait, status, stuck, command),
        url=url,
        action=wait.action,
        command=command,
    )


def epic_hold_reason(hold: Any) -> str:
    """One epic hold's line, shared by the node column and the needs-you set."""
    return safe_hold_reason(str(getattr(hold, "reason", "") or "")) or "held"


def epic_hold_attention(hold: Any) -> NodeAttentionDTO | None:
    """One open epic hold as the held node's attention, or None for nobody."""
    wait = classify_wait(str(getattr(hold, "reason", "") or ""), held=True)
    if wait is None:
        return None
    return NodeAttentionDTO(
        kind=wait.kind.value,
        reason=epic_hold_reason(hold),
        action=wait.action,
        command=fill_command(
            wait.command,
            epic=str(getattr(hold, "epic_ref", "") or ""),
            item=hold_item_id(hold),
        ),
    )


def _wait_attention_by_node(
    nodes: Iterable[Mapping[str, Any]] | None,
    ids: set[str],
    held: frozenset[str] | None,
    epic_ref: str | None,
    merged: frozenset[tuple[str, str]] = frozenset(),
    *,
    signal: Any = None,
) -> dict[str, NodeAttentionDTO]:
    """The snapshot's own waits, keyed by node id.

    *held* is the live hold table's node ids, against which a journaled hold the
    operator has already cleared drops out.

    *epic_ref* is one half of the command each wait names; ``None`` (a
    cross-epic caller that named no epic) fills nothing.

    *merged* drops a wait on a pull request that has since merged. *signal* is
    the snapshot's driver signal, which decides whether an arm wait is
    anybody's.
    """
    by_node: dict[str, NodeAttentionDTO] = {}
    for node in nodes or ():
        node_id = _journaled_wait_id(node, ids, held, merged)
        if node_id is None:
            continue
        attention = wait_attention(
            str(node.get("status") or ""),
            node.get("stuck"),
            node.get("pr_url"),
            epic_ref=epic_ref or "",
            node_id=node_id,
            signal=signal,
        )
        if attention is not None:
            by_node[node_id] = attention
    return by_node


def _journaled_wait_id(
    node: Any,
    ids: set[str],
    held: frozenset[str] | None,
    merged: frozenset[tuple[str, str]],
) -> str | None:
    """This node's id, when its journaled wait is still one to read — else None:
    a boundary copy, a node outside the join, a hold the live table cleared, or
    a wait on a pull request that has since merged."""
    if not isinstance(node, Mapping) or node.get("external"):
        return None
    node_id = str(node.get("id", ""))
    if node_id not in ids or stale_hold_wait(node.get("stuck"), node_id, held):
        return None
    return None if pr_wait_merged(node, merged) else node_id


def _read_epic_holds(
    store: Any, epic_ref: str | None
) -> tuple[list[Any] | None, list[str]]:
    """The open epic holds and what to name, ``None`` for a read that failed.

    Scoped to *epic_ref* when the caller named one.
    """
    try:
        holds = (
            store.list_all_epic_holds()
            if epic_ref is None
            else store.list_epic_holds(epic_ref)
        )
    except Exception:  # noqa: BLE001 — named as unavailable, never a clean None
        return None, [UNREADABLE_EPIC_HOLDS]
    return list(holds), []


def _epic_hold_attention(
    holds: list[Any] | None, ids: set[str]
) -> dict[str, NodeAttentionDTO]:
    """Every open epic hold whose node is in *ids*, as that node's attention.

    ``None`` holds is the unreadable read its own caller has already named.
    """
    by_node: dict[str, NodeAttentionDTO] = {}
    for hold in holds or ():
        node_id = hold_item_id(hold)
        attention = epic_hold_attention(hold) if node_id in ids else None
        if attention is not None:
            by_node[node_id] = attention
    return by_node
