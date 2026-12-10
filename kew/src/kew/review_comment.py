"""Publish the adversarial-review verdict as an edit-in-place PR comment.

One machine comment per PR per verdict: kew searches for its sentinel comment,
patches it when found, and creates it when not.

GitHub comments are DISPLAY only — kew parses only host-stored sidecar
artifacts.

Best-effort: any ``gh`` or GitHub failure is logged and swallowed so a comment
hiccup never crashes the driver tick.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from kew import subprocess_utils
from kew.publication_credentials import BRANCH_RUNS_CAP, BRANCH_RUNS_WARNING
from kew.review_contract import (
    CoverageEntry,
    CriterionResult,
    Finding,
    NotCheckedEntry,
)
from kew.review_criteria import UnjudgedCriteria

_logger = logging.getLogger(__name__)

NO_CRITERIA_NOTE = "no acceptance criteria recorded for this item"
"""What the comment says when the item has no recorded plan."""

UNJUDGED_CRITERIA_NOTE = (
    "⚠ **{count} recorded acceptance criteri{plural} for this item "
    "(plan `{plan_sha}`) {verb} NOT judged in this round** — {reason}. This "
    "verdict covers the diff only; it says nothing about whether the item does "
    "what the issue asked for."
)
"""What the comment says when the LEDGER records criteria this round skipped."""

OMITTED_CRITERIA_NOTE = (
    "⚠ **{count} further criteri{plural} of plan `{plan_sha}` {verb} not judged** "
    "— {ids} did not fit the reviewer prompt, so the table above is not the whole "
    "plan."
)
"""What the comment says when the plan section could not carry every criterion."""

GATE_SKIPPED_NOTE = (
    "> ⚠ **The pre-review gate did not check this head** — {reason}. The merge "
    "gate's static checks were not run on it before this review."
)
"""What the comment says when the pre-review gate skipped the reviewed head:
a refused launch, a timeout, a tool the check image lacks, a red base."""

_CRITERION_ICONS = {"pass": "✓", "fail": "✗", "unverifiable": "?"}  # nosec B105 — criterion outcomes, not a password

_COMMENT_SENTINEL = "<!-- kew-review-verdict -->"

_VERDICT_READY = "READY"
_VERDICT_NEEDS_CHANGES = "NEEDS_CHANGES"
_VERDICT_NEEDS_FULL = "NEEDS_FULL"

_GATE_PATHS_NAMED = 20
"""The most touched gate paths the second-review note names."""

_GATE_PATH_CHARS = 200
"""The most characters of one named gate path: a file name is the PR's to
choose, and this note sits in the part of the comment that is never cut."""

_BACKTICK_RUN = re.compile(r"`+")

COMMENT_BODY_CAP = 60_000
"""The most UTF-8 bytes a verdict comment body carries."""

_COMMENT_LINE_CAP = 4_000
"""The most characters one reviewer-derived line keeps, so one oversized
finding cannot push every row after it out of the comment."""

_TRUNCATED_NOTE = (
    "> ⚠ **comment truncated** — {omitted} more line{plural} did not fit "
    "GitHub's comment size limit; the full verdict is in the host-stored "
    "sidecar."
)


def _append_acceptance_status(
    lines: list[str],
    acceptance_evidence: list[dict[str, str]],
    acceptance_executed: bool | None,
    acceptance_reason: str | None,
) -> None:
    """Render executed acceptance evidence or an explicit unavailable result."""
    if acceptance_evidence:
        lines.append("")
        lines.append("<details><summary>Acceptance evidence</summary>")
        lines.append("")
        for ev in acceptance_evidence:
            cmd = ev.get("command", "")
            digest = ev.get("output_digest", "")
            digest_short = digest[:20] + "…" if len(digest) > 20 else digest
            lines.append(f"- `{cmd}` → `{digest_short}`")
        lines.append("")
        lines.append("</details>")
    elif acceptance_executed is False:
        lines.append("")
        lines.append("**Acceptance execution: not executed** — degraded confidence")
        if acceptance_reason:
            lines.append(f"> {acceptance_reason}")


COVERAGE_LIST_CAP = 30
"""The most coverage or not-checked entries the comment lists; the rest are
counted as ``(+N more)`` — the full lists stay in the stored sidecar."""


def _more_line(lines: list[str], total: int) -> None:
    if total > COVERAGE_LIST_CAP:
        lines.append(f"- (+{total - COVERAGE_LIST_CAP} more)")


def _inline(text: str) -> str:
    """Reviewer-authored text as ONE line of a list item, outside any table."""
    return " ".join(text.split()) or "—"


def _code(text: str) -> str:
    """Reviewer-authored text as ONE inline code span, outside any table."""
    inner = _inline(text)
    longest = max((len(run) for run in _BACKTICK_RUN.findall(inner)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if inner.startswith("`") or inner.endswith("`") else ""
    return f"{fence}{pad}{inner}{pad}{fence}"


def _coverage_line(entry: CoverageEntry) -> str:
    line = f"- {_code(entry.target)} — {entry.how}: {_inline(entry.tried)}"
    if entry.evidence_command:
        line += f" ({_code(entry.evidence_command)})"
    return line


def _dropped_line(dropped: int) -> str:
    noun = "entry" if dropped == 1 else "entries"
    return (
        f"- ⚠ {dropped} malformed not-checked {noun} dropped (no check, reason "
        "or kind) — the stored sidecar has them"
    )


def _append_coverage(
    lines: list[str],
    verdict: str,
    coverage: list[CoverageEntry],
    not_checked: list[NotCheckedEntry] | None,
    not_checked_dropped: int = 0,
) -> None:
    """What the reviewer checked and cleared, and what it could not check."""
    if verdict == _VERDICT_READY and coverage:
        lines.append("")
        lines.append("### Checked and cleared")
        lines.append("")
        lines.extend(_coverage_line(e) for e in coverage[:COVERAGE_LIST_CAP])
        _more_line(lines, len(coverage))
    if not_checked is None:
        return
    lines.append("")
    lines.append("### Not checked in the review sandbox")
    lines.append("")
    if not not_checked and not not_checked_dropped:
        lines.append("- none reported")
    lines.extend(
        f"- **{_inline(e.kind)}** — {_inline(e.check)}: {_inline(e.reason)}"
        for e in not_checked[:COVERAGE_LIST_CAP]
    )
    _more_line(lines, len(not_checked))
    if not_checked_dropped:
        lines.append(_dropped_line(not_checked_dropped))


def _cell(text: str) -> str:
    """Reviewer-authored text as ONE markdown table cell."""
    return " ".join(text.replace("|", "\\|").split()) or "—"


def _criterion_row(result: CriterionResult) -> str:
    """One per-criterion table row: id, outcome, evidence, the stated reason."""
    icon = _CRITERION_ICONS.get(result.result, "")
    digest = result.evidence_output_digest
    short = f"{digest[:20]}…" if len(digest) > 20 else digest
    evidence = (
        f"`{_cell(result.evidence_command)}` → `{_cell(short)}`"
        if result.evidence_command
        else "—"
    )
    return (
        f"| {result.id} | {result.result} {icon} | {evidence} "
        f"| {_cell(result.reason)} |"
    )


def _plural(count: int) -> tuple[str, str]:
    """``(criteri-suffix, verb)`` so one criterion never reads "1 criteria were"."""
    return ("on", "was") if count == 1 else ("a", "were")


def _no_plan_note(unjudged: UnjudgedCriteria | None) -> str:
    """The sentence that stands in for a table there was no plan section for."""
    if unjudged is None:
        return f"_{NO_CRITERIA_NOTE}._"
    plural, verb = _plural(unjudged.criteria_count)
    return UNJUDGED_CRITERIA_NOTE.format(
        count=unjudged.criteria_count,
        plural=plural,
        verb=verb,
        plan_sha=unjudged.plan_sha[:12],
        reason=_cell(unjudged.reason),
    )


def _omitted_note(plan_sha: str, omitted: tuple[str, ...]) -> str:
    """The sentence that keeps a partial table from reading as the whole plan."""
    plural, verb = _plural(len(omitted))
    return OMITTED_CRITERIA_NOTE.format(
        count=len(omitted),
        plural=plural,
        verb=verb,
        plan_sha=plan_sha[:12],
        ids=_cell(", ".join(omitted)),
    )


def _append_criteria_table(
    lines: list[str],
    plan_sha: str | None,
    criteria_results: list[CriterionResult],
    omitted_criterion_ids: tuple[str, ...] = (),
    unjudged: UnjudgedCriteria | None = None,
) -> None:
    """Render the per-criterion verdict, and whatever it does NOT cover.

    ``plan_sha`` is the host's fact about whether a plan section was rendered
    at all — never the length of *criteria_results*, which a reviewer could
    make empty.
    """
    lines.append("")
    if plan_sha is None:
        lines.append(_no_plan_note(unjudged))
        return
    lines.append(f"### Acceptance criteria — plan `{plan_sha[:12]}`")
    lines.append("")
    lines.append("| Criterion | Result | Evidence | Reason |")
    lines.append("|---|---|---|---|")
    lines.extend(_criterion_row(result) for result in criteria_results)
    if omitted_criterion_ids:
        lines.append("")
        lines.append(_omitted_note(plan_sha, omitted_criterion_ids))


def _append_run_cap_warning(lines: list[str], branch_runs: int) -> None:
    """Warn before the branch reaches the producer guard's run cap."""
    if branch_runs < BRANCH_RUNS_WARNING:
        return
    lines.append("")
    lines.append(
        f"> ⚠ **Run cap** — this branch carries {branch_runs} of the "
        f"{BRANCH_RUNS_CAP} runs kew's publication guard reads. At "
        f"{BRANCH_RUNS_CAP} kew cannot bind another head it pushes here, and "
        "the next send-back is held for you: finish this PR soon."
    )


def _append_gate_paths_note(
    lines: list[str], verdict: str, gate_paths: tuple[str, ...], *, residuals: bool
) -> None:
    """Say why a full round awaits a second full review."""
    if verdict != _VERDICT_NEEDS_FULL or not gate_paths:
        return
    returned = "only findings kew would accept as residuals" if residuals else "READY"
    lines.append("")
    lines.append(
        f"> **Second review required** — the reviewer returned {returned}, but "
        "this diff touches merge gate paths, so a second, independent full "
        "review must confirm it on this head before it stands. Gate paths "
        "touched:"
    )
    for path in gate_paths[:_GATE_PATHS_NAMED]:
        shown = path if len(path) <= _GATE_PATH_CHARS else path[:_GATE_PATH_CHARS] + "…"
        lines.append(f"> - {_code(shown)}")
    if len(gate_paths) > _GATE_PATHS_NAMED:
        lines.append(f"> - (+{len(gate_paths) - _GATE_PATHS_NAMED} more)")


def _append_excused(lines: list[str], excused_tests: tuple[str, ...]) -> None:
    """The tests kew took off the reviewer's declaration findings: the
    verdict can read READY over a sidecar that says NEEDS_CHANGES, and this
    line is why."""
    if excused_tests:
        lines.append("")
        lines.append(
            "excused as declared: " + ", ".join(_code(t) for t in excused_tests)
        )


def _build_body(
    *,
    verdict: str,
    head_sha: str,
    current_head_sha: str,
    review_round: int,
    sidecar_id: str | None,
    findings: list[Finding],
    acceptance_evidence: list[dict[str, str]],
    acceptance_executed: bool | None = None,
    acceptance_reason: str | None = None,
    plan_sha: str | None = None,
    criteria_results: list[CriterionResult] | None = None,
    omitted_criterion_ids: tuple[str, ...] = (),
    unjudged_criteria: UnjudgedCriteria | None = None,
    coverage: list[CoverageEntry] | None = None,
    not_checked: list[NotCheckedEntry] | None = None,
    not_checked_dropped: int = 0,
    blocking: bool,
    branch_runs: int = 0,
    gate_skipped: str | None = None,
    gate_paths: tuple[str, ...] = (),
    excused_tests: tuple[str, ...] = (),
) -> str:
    """Build the comment body for the given verdict."""
    lines: list[str] = [_COMMENT_SENTINEL]

    sidecar_note = f"sidecar: `{sidecar_id[:16]}…`" if sidecar_id else "no sidecar"
    lines.append(
        f"**kew adversarial review** — machine-posted · {sidecar_note} "
        f"(host-stored; source of truth)"
    )
    lines.append("")

    icon = "✓" if verdict == _VERDICT_READY else "✗"
    lines.append(
        f"**Verdict: {verdict} {icon}** — round {review_round} · head `{head_sha[:12]}`"
    )

    if head_sha != current_head_sha:
        lines.append("")
        lines.append(
            f"> ⚠ **Stale** — head has since moved to `{current_head_sha[:12]}` "
            f"(this verdict no longer applies to the current code)"
        )

    _append_run_cap_warning(lines, branch_runs)
    _append_gate_paths_note(lines, verdict, gate_paths, residuals=bool(findings))
    # Everything above is host-written and short; everything below carries
    # reviewer text and is what ``_bounded`` may cut.
    head_end = len(lines)

    if gate_skipped:
        lines.append("")
        lines.append(GATE_SKIPPED_NOTE.format(reason=_inline(gate_skipped)))

    _append_criteria_table(
        lines,
        plan_sha,
        criteria_results or [],
        omitted_criterion_ids,
        unjudged_criteria,
    )

    if findings:
        lines.append("")
        lines.append("### Findings")
        lines.append("")
        lines.append("| Severity | Location | Summary |")
        lines.append("|---|---|---|")
        for finding in findings:
            lines.append(
                f"| {_cell(finding.severity)} | `{_cell(finding.location)}` "
                f"| {_cell(finding.summary)} |"
            )

    _append_excused(lines, excused_tests)

    _append_acceptance_status(
        lines, acceptance_evidence, acceptance_executed, acceptance_reason
    )

    _append_coverage(lines, verdict, coverage or [], not_checked, not_checked_dropped)

    foot: list[str] = []
    if blocking:
        foot.append("")
        foot.append(
            "_Blocking: merge requires a READY verdict bound to the current head SHA "
            "— this is the kew merge-pass invariant_"
        )

    return _bounded(lines[:head_end], lines[head_end:], foot)


def _size(lines: list[str]) -> int:
    """UTF-8 bytes of *lines* joined by newlines, counting a trailing one."""
    return sum(len(line.encode()) + 1 for line in lines)


def _bounded(head: list[str], content: list[str], foot: list[str]) -> str:
    """The comment body, cut to :data:`COMMENT_BODY_CAP` bytes.

    *content* comes in priority order — criteria, findings, acceptance, then
    the coverage lists — so cutting its tail drops the lowest-value sections
    first.
    """
    content = [
        line if len(line) <= _COMMENT_LINE_CAP else line[: _COMMENT_LINE_CAP - 1] + "…"
        for line in content
    ]
    if _size(head) + _size(content) + _size(foot) <= COMMENT_BODY_CAP:
        return "\n".join(head + content + foot)
    budget = COMMENT_BODY_CAP - _size(head) - _size(foot) - 512
    kept: list[str] = []
    for line in content:
        budget -= len(line.encode()) + 1
        if budget < 0:
            break
        kept.append(line)
    omitted = len(content) - len(kept)
    if kept.count("</details>") < sum(line.startswith("<details>") for line in kept):
        kept.append("</details>")
    note = _TRUNCATED_NOTE.format(omitted=omitted, plural="" if omitted == 1 else "s")
    return "\n".join([*head, *kept, "", note, *foot])


def _find_existing_comment(repo: str, pr_number: int) -> int | None:
    """Return the GitHub comment ID of the existing kew verdict comment, or None.

    Returns None on any ``gh`` failure — the caller will POST a new comment
    instead.
    """
    try:
        result = subprocess_utils.run(
            [
                "gh",
                "api",
                f"repos/{repo}/issues/{pr_number}/comments",
                "--paginate",
                "--slurp",
            ],
            capture=True,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort; failure → create new
        _logger.warning(
            "review-comment: could not list comments for PR #%d: %s", pr_number, exc
        )
        return None
    if result.returncode != 0:
        return None
    return _scan_comments_for_sentinel(result.stdout, pr_number)


def _flatten_comment_pages(data: Any) -> list[dict[str, Any]]:
    """``--paginate --slurp`` emits a list of pages; flatten to comment dicts."""
    comments: list[dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, list):
                comments.extend(c for c in item if isinstance(c, dict))
            elif isinstance(item, dict):
                comments.append(item)
    return comments


def _scan_comments_for_sentinel(stdout: str, pr_number: int) -> int | None:
    """Comment ID of the sentinel-bearing comment in a gh api payload, or None."""
    try:
        for comment in _flatten_comment_pages(json.loads(stdout)):
            body: str = comment.get("body", "") or ""
            if _COMMENT_SENTINEL in body:
                return int(comment["id"])
    except Exception as exc:  # noqa: BLE001
        _logger.warning(
            "review-comment: could not parse comment list for PR #%d: %s",
            pr_number,
            exc,
        )
    return None


def post_verdict_comment(
    repo: str,
    pr_number: int | None,
    *,
    verdict: str,
    head_sha: str,
    current_head_sha: str,
    review_round: int,
    sidecar_id: str | None,
    findings: list[Finding],
    acceptance_evidence: list[dict[str, str]],
    acceptance_executed: bool | None = None,
    acceptance_reason: str | None = None,
    plan_sha: str | None = None,
    criteria_results: list[CriterionResult] | None = None,
    omitted_criterion_ids: tuple[str, ...] = (),
    unjudged_criteria: UnjudgedCriteria | None = None,
    coverage: list[CoverageEntry] | None = None,
    not_checked: list[NotCheckedEntry] | None = None,
    not_checked_dropped: int = 0,
    blocking: bool,
    branch_runs: int = 0,
    gate_skipped: str | None = None,
    gate_paths: tuple[str, ...] = (),
    excused_tests: tuple[str, ...] = (),
) -> None:
    """Post or update the machine verdict comment on the PR — best-effort.

    A no-op when ``pr_number`` is None (no PR to comment on).  Any ``gh`` or
    GitHub failure is logged and swallowed so a comment hiccup never crashes
    the driver tick.
    """
    if pr_number is None:
        return
    body = _build_body(
        verdict=verdict,
        head_sha=head_sha,
        current_head_sha=current_head_sha,
        review_round=review_round,
        sidecar_id=sidecar_id,
        findings=findings,
        acceptance_evidence=acceptance_evidence,
        acceptance_executed=acceptance_executed,
        acceptance_reason=acceptance_reason,
        plan_sha=plan_sha,
        criteria_results=criteria_results,
        omitted_criterion_ids=omitted_criterion_ids,
        unjudged_criteria=unjudged_criteria,
        coverage=coverage,
        not_checked=not_checked,
        not_checked_dropped=not_checked_dropped,
        blocking=blocking,
        branch_runs=branch_runs,
        gate_skipped=gate_skipped,
        gate_paths=gate_paths,
        excused_tests=excused_tests,
    )
    existing_id = _find_existing_comment(repo, pr_number)
    try:
        if existing_id is not None:
            result = subprocess_utils.run(
                [
                    "gh",
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{repo}/issues/comments/{existing_id}",
                    "-f",
                    f"body={body}",
                ],
                capture=True,
                check=False,
            )
        else:
            result = subprocess_utils.run(
                [
                    "gh",
                    "api",
                    "-X",
                    "POST",
                    f"repos/{repo}/issues/{pr_number}/comments",
                    "-f",
                    f"body={body}",
                ],
                capture=True,
                check=False,
            )
    except Exception as exc:  # noqa: BLE001 — best-effort; a publish failure never crashes the tick
        _logger.warning(
            "review-comment: could not post verdict comment for PR #%d: %s",
            pr_number,
            exc,
        )
        return
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()[:200]
        _logger.warning(
            "review-comment: gh POST/PATCH for PR #%d failed (rc=%d): %s",
            pr_number,
            result.returncode,
            stderr,
        )
