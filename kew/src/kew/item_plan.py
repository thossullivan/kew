"""Extract and record an item's acceptance criteria from its issue body.

No model, no extra network call, no tracker read of its own. The host hands in
the issue body it already fetched for the dispatch prompt and gets back the
criteria the body states, in body order, verbatim.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from kew import audit
from kew.charter import CharterParseError, WorkCharter, extract_charter

if TYPE_CHECKING:
    from kew.run_store import ItemPlanRow, ItemPlanWrite, RunStore

_logger = logging.getLogger(__name__)

CriterionKind = Literal["test", "behavior", "static"]
"""How a criterion is meant to be checked: ``test``, ``static``, or ``behavior``."""


class AcceptanceCriterion(BaseModel):
    """One criterion an item's output is judged against."""

    model_config = {"extra": "forbid"}

    id: str
    statement: str
    check: str | None = None
    kind: CriterionKind = "behavior"


class ItemPlan(BaseModel):
    """The host's record of what one item asks for."""

    model_config = {"extra": "forbid"}

    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    summary: str | None = None
    problem: str | None = None
    approach: str | None = None
    affected_surfaces: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    charter: WorkCharter | None = None


_ACCEPTANCE_HEADING = re.compile(r"^(#{2,4})\s*acceptance( criteria)?\b", re.IGNORECASE)
_HEADING = re.compile(r"^(#{1,6})\s+\S")
_FENCE = re.compile(r"^\s*(```+|~~~+)")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?P<statement>\S.*?)\s*$")
_CHECKBOX = re.compile(r"^\[[ xX]\]\s+(?P<statement>\S.*)$")
_KIND_MARKER = re.compile(
    r"^(?P<statement>\S.*?)\s*\(kind:\s*(?P<kind>test|behavior|static)\)$"
)
_KINDS: dict[str, CriterionKind] = {
    "test": "test",
    "behavior": "behavior",
    "static": "static",
}

PLAN_RECORDED_EVENT = "plan_recorded"
PLAN_SUPERSEDED_EVENT = "plan_superseded"
_ACTOR = audit.Actor("policy", "triage-plan")


def _unfenced_lines(body: str) -> list[tuple[str, bool]]:
    """Return each line paired with whether it sits inside a fenced code block."""
    paired: list[tuple[str, bool]] = []
    open_marker: str | None = None
    for line in body.splitlines():
        fence = _FENCE.match(line)
        if open_marker is None and fence is not None:
            open_marker = fence.group(1)[:3]
            paired.append((line, True))
            continue
        if open_marker is not None:
            paired.append((line, True))
            if fence is not None and fence.group(1).startswith(open_marker):
                open_marker = None
            continue
        paired.append((line, False))
    return paired


def _section_lines(body: str) -> list[str]:
    """Return the prose lines of the first acceptance section, fenced code excluded."""
    lines = _unfenced_lines(body)
    level: int | None = None
    collected: list[str] = []
    for line, fenced in lines:
        if fenced:
            continue
        heading = _HEADING.match(line)
        if level is None:
            opener = _ACCEPTANCE_HEADING.match(line)
            if opener is not None:
                level = len(opener.group(1))
            continue
        if heading is not None and len(heading.group(1)) <= level:
            break
        collected.append(line)
    return collected


def _opening_statement(line: str) -> str | None:
    """Return the statement *line* opens as a list item, or None if it opens none."""
    item = _BULLET.match(line)
    if item is None:
        return None
    statement = item.group("statement")
    checkbox = _CHECKBOX.match(statement)
    return checkbox.group("statement") if checkbox is not None else statement


def _folded_statements(lines: list[str]) -> list[str]:
    """Return one statement per item, folding soft-wrapped continuation lines."""
    statements: list[str] = []
    open_item = False
    for line in lines:
        opening = _opening_statement(line)
        continuation = line.strip()
        if opening is not None:
            statements.append(opening)
            open_item = True
        elif not continuation or _HEADING.match(line) is not None:
            open_item = False
        elif open_item:
            statements[-1] = f"{statements[-1]} {continuation}"
    return statements


def _criterion(criterion_id: str, statement: str) -> AcceptanceCriterion:
    """Build one criterion, reading an optional trailing ``(kind: ...)`` marker."""
    marker = _KIND_MARKER.match(statement)
    if marker is None:
        return AcceptanceCriterion(id=criterion_id, statement=statement)
    return AcceptanceCriterion(
        id=criterion_id,
        statement=marker.group("statement"),
        kind=_KINDS[marker.group("kind")],
    )


def extract_criteria(body: str | None) -> list[AcceptanceCriterion]:
    """Return the criteria *body* states as ``AC1``..``ACn`` in body order."""
    statements = _folded_statements(_section_lines(body or ""))
    return [
        _criterion(f"AC{index}", statement)
        for index, statement in enumerate(statements, start=1)
    ]


def extract_plan(body: str | None) -> ItemPlan:
    """Extract the acceptance criteria and any work charter from the issue body."""
    return ItemPlan(
        acceptance_criteria=extract_criteria(body), charter=extract_charter(body)
    )


def canonical_plan_json(plan: ItemPlan) -> str:
    """Return canonical sorted-key JSON digested by :func:`plan_sha`."""
    data = plan.model_dump(mode="json")
    if plan.charter is None:
        del data["charter"]
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def plan_sha(plan: ItemPlan) -> str:
    """Return the sha256 hex digest of :func:`canonical_plan_json`."""
    return hashlib.sha256(canonical_plan_json(plan).encode("utf-8")).hexdigest()


def body_digest(body: str | None) -> str:
    """Return the sha256 hex digest of the raw issue body."""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def _recorded_plans(store: RunStore, item_id: str) -> list[ItemPlanRow]:
    """Read oldest first or use the current plan if history is unavailable."""
    list_plans = getattr(store, "list_item_plans", None)
    rows = list_plans(item_id) if callable(list_plans) else []
    if rows:
        return list(rows)
    current_plan = getattr(store, "current_item_plan", None)
    current = current_plan(item_id) if callable(current_plan) else None
    return [current] if current is not None else []


def recorded_item_charter(
    store: RunStore | None, item_id: str | None
) -> WorkCharter | None:
    """Return the first charter recorded for this item. Reject unreadable plans."""
    if store is None or not item_id:
        return None
    bound = None
    for row in _recorded_plans(store, item_id):
        try:
            plan = ItemPlan.model_validate_json(row.plan_json)
        except ValueError as exc:
            raise CharterParseError(f"Invalid recorded plan for {item_id}") from exc
        if bound is None:
            bound = plan.charter
    return bound


def record_extracted_plan(
    store: RunStore | None,
    *,
    item_id: str,
    body: str | None,
    run_id: str | None = None,
    issue_num: int | None = None,
    repo: str | None = None,
) -> ItemPlanWrite | None:
    """Record the criteria *body* states for *item_id*, and attest the write."""
    plan = extract_plan(body)
    if store is None:
        return None
    bound = recorded_item_charter(store, item_id)
    if bound is not None:
        plan = plan.model_copy(update={"charter": bound})
    try:
        write = store.record_item_plan(
            item_id,
            body_digest=body_digest(body),
            source="extracted",
            plan_sha=plan_sha(plan),
            plan_json=canonical_plan_json(plan),
            criteria_count=len(plan.acceptance_criteria),
            run_id=run_id,
        )
    except Exception:
        _logger.warning(
            "Could not record the acceptance criteria for %s; the ledger has no"
            " plan for this body",
            item_id,
            exc_info=True,
        )
        return None
    _attest(store, write, issue_num=issue_num, repo=repo)
    return write


def _attest(
    store: RunStore,
    write: ItemPlanWrite,
    *,
    issue_num: int | None,
    repo: str | None,
) -> None:
    """Append any missing chain events for the item's recorded plan history."""
    if not callable(getattr(store, "append_audit_event_once", None)):
        _attest_this_write(store, write, issue_num=issue_num, repo=repo)
        return
    history = _plan_history(store, write.current)
    displacers: list[ItemPlanRow | None] = [*history[1:], None]
    for row, displacer in zip(history, displacers, strict=True):
        _emit_recorded(store, row, issue_num=issue_num, repo=repo)
        if row.superseded_at is not None and displacer is not None:
            _emit_superseded(store, row, displacer, issue_num=issue_num, repo=repo)


def _attest_this_write(
    store: RunStore,
    write: ItemPlanWrite,
    *,
    issue_num: int | None,
    repo: str | None,
) -> None:
    """Attest just this write for a store that does not support atomic dedup appends."""
    if not write.recorded:
        return
    if write.superseded is not None:
        _emit_superseded(
            store, write.superseded, write.current, issue_num=issue_num, repo=repo
        )
    _emit_recorded(store, write.current, issue_num=issue_num, repo=repo)


def _plan_history(store: RunStore, current: ItemPlanRow) -> list[ItemPlanRow]:
    """Return the item's plan rows up to and including *current*, oldest first."""
    try:
        history = store.list_item_plans(current.item_id)
    except Exception:
        _logger.warning(
            "Could not read %s's plan history to re-check its attestation",
            current.item_id,
            exc_info=True,
        )
        return [current]
    rows = [row for row in history if row.id <= current.id]
    return rows or [current]


def _emit_recorded(
    store: RunStore,
    row: ItemPlanRow,
    *,
    issue_num: int | None,
    repo: str | None,
) -> None:
    """Attest that *row* became its item's current plan."""
    audit.emit(
        store,
        PLAN_RECORDED_EVENT,
        actor=_ACTOR,
        run_id=row.run_id,
        issue_num=issue_num,
        item_id=row.item_id,
        repo=repo,
        payload={
            "item_id": row.item_id,
            "item_plan_id": row.id,
            "body_digest": row.body_digest,
            "plan_sha": row.plan_sha,
            "criteria_count": row.criteria_count,
            "source": row.source,
            "criteria_ids": [
                f"AC{index}" for index in range(1, row.criteria_count + 1)
            ],
        },
        dedup_key=f"{PLAN_RECORDED_EVENT}:item_plan:{row.id}",
    )


def _emit_superseded(
    store: RunStore,
    row: ItemPlanRow,
    displacer: ItemPlanRow,
    *,
    issue_num: int | None,
    repo: str | None,
) -> None:
    """Attest that *displacer*'s body displaced the plan *row* holds."""
    audit.emit(
        store,
        PLAN_SUPERSEDED_EVENT,
        actor=_ACTOR,
        run_id=displacer.run_id,
        issue_num=issue_num,
        item_id=row.item_id,
        repo=repo,
        payload={
            "item_id": row.item_id,
            "item_plan_id": row.id,
            "body_digest": row.body_digest,
            "plan_sha": row.plan_sha,
            "criteria_count": row.criteria_count,
            "source": row.source,
            "superseded_by_body_digest": displacer.body_digest,
        },
        dedup_key=f"{PLAN_SUPERSEDED_EVENT}:item_plan:{row.id}",
    )
