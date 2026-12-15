"""Which ``epic_holds`` reasons actually take a node out of the frontier.

``kew.service`` may not import ``kew.graph`` (import-linter contract), so the
shared vocabulary lives here rather than in the overlay that reads it.
"""

from __future__ import annotations

from collections.abc import Iterable

CI_PENDING_HOLD_REASON = "ci_pending"

CI_PENDING_HOLD_PREFIX = CI_PENDING_HOLD_REASON


def ci_pending_hold_reason(merge_state: str | None) -> str:
    """``ci_pending``, with *merge_state* on it when GitHub named one.

    The suffix is lower-cased GitHub ``mergeStateStatus`` (``dirty``,
    ``behind``, ``blocked``, …). ``None``/``UNKNOWN`` adds nothing.
    """
    state = (merge_state or "").strip().lower()
    if state in ("", "unknown"):
        return CI_PENDING_HOLD_REASON
    return f"{CI_PENDING_HOLD_PREFIX}:{state}"


def is_ci_pending_hold(reason: str | None) -> bool:
    """Whether this hold reason is the merge pass's own self-clearing CI gate."""
    if reason is None:
        return False
    return reason == CI_PENDING_HOLD_REASON or reason.startswith(
        f"{CI_PENDING_HOLD_PREFIX}:"
    )


def ci_pending_merge_state(reason: str | None) -> str | None:
    """The merge state carried by a ``ci_pending:<state>`` reason, else None."""
    if not is_ci_pending_hold(reason) or reason == CI_PENDING_HOLD_REASON:
        return None
    return str(reason).split(":", 1)[1] or None


BUDGET_HOLD_PREFIX = "budget_preflight"

WINDOW_BUDGET_HOLD_PREFIX = "budget:"

CONTAINMENT_HOLD_PREFIX = "sandbox_containment"

ADMISSION_REFUSED_HOLD_PREFIX = "admission_refused"

ADMISSION_REFUSED_HEAD_LEN = 12
ADMISSION_REFUSED_HEAD_HOLD_PREFIX = f"{ADMISSION_REFUSED_HOLD_PREFIX}@"


def admission_refused_reason_prefix(head: str | None) -> str:
    """The prefix an ``admission_refused`` reason starts with, head-scoped or not."""
    if not head:
        return ADMISSION_REFUSED_HOLD_PREFIX
    return f"{ADMISSION_REFUSED_HEAD_HOLD_PREFIX}{head[:ADMISSION_REFUSED_HEAD_LEN]}"


def admission_refused_head(reason: str | None) -> str | None:
    """The abbreviated head an ``admission_refused`` reason was written for.

    ``None`` for any other reason and for a reason that carries no head.
    """
    if reason is None or not reason.startswith(ADMISSION_REFUSED_HEAD_HOLD_PREFIX):
        return None
    head = reason[len(ADMISSION_REFUSED_HEAD_HOLD_PREFIX) :].split(":", 1)[0].strip()
    return head or None


CREDENTIAL_ISSUER_REFUSED_HOLD_PREFIX = "credential_issuer_refused"
PREEXISTING_WORKTREE_REFUSED_HOLD_PREFIX = "preexisting_worktree_refused"

DISPATCH_REFUSAL_HOLD_PREFIXES = (
    CREDENTIAL_ISSUER_REFUSED_HOLD_PREFIX,
    PREEXISTING_WORKTREE_REFUSED_HOLD_PREFIX,
)


def is_dispatch_refusal_hold(reason: str | None) -> bool:
    """Whether this hold reason is one of the driver's own dispatch refusals."""
    if reason is None:
        return False
    return reason.startswith(DISPATCH_REFUSAL_HOLD_PREFIXES)


ROUNDS_EXHAUSTED_HOLD_REASON = "review_rounds_exhausted"


REVIEW_SANDBOX_REFUSED_HOLD_PREFIX = "review_sandbox_refused"
REVIEW_LAUNCH_FAILED_HOLD_PREFIX = "review_launch_failed"

REVIEW_MULTIPLE_RESULTS_HOLD_PREFIX = "review_multiple_results"
REVIEW_FAILED_NO_VERDICT_HOLD_PREFIX = "review_failed_no_verdict"

REVIEW_UNPARSEABLE_HOLD_PREFIX = "review_unparseable"

REVIEW_RATE_LIMITED_WAIT_PREFIX = "review_rate_limited"

REVIEW_RETRYING_WAIT_PREFIX = "review_retrying"

MERGE_CLAIMED_WAIT_PREFIX = "merge_claimed"

REVIEW_RATE_LIMIT_EXHAUSTED_HOLD_PREFIX = "review_rate_limit_exhausted"

REVIEW_GATE_PATHS_UNREAD_HOLD_PREFIX = "review_gate_paths_unread"


def review_gate_paths_unread_hold_reason(head_sha: str, reads: int, error: str) -> str:
    """The ``review_gate_paths_unread`` reason: the head, the count, the read."""
    return safe_hold_reason(
        f"{REVIEW_GATE_PATHS_UNREAD_HOLD_PREFIX}: the merge gate paths at "
        f"{head_sha[:12]} went unread on {reads} ticks in a row, so whether its "
        "residuals need a confirming review is unknown — fix the checkout the "
        f"read names, then kew epic unhold ({error})"
    )


PRE_REVIEW_GATE_EXHAUSTED_HOLD_PREFIX = "pre_review_gate_exhausted"

AWAITING_SECURITY_CERTIFICATION_HOLD_PREFIX = "awaiting_security_certification"


def awaiting_security_certification_hold_reason(
    head_sha: str, pr_number: int | None = None
) -> str:
    """The ``awaiting_security_certification`` reason for an uncertified head."""
    target = f"PR {pr_number}" if pr_number is not None else "this PR"
    return safe_hold_reason(
        f"{AWAITING_SECURITY_CERTIFICATION_HOLD_PREFIX}: head {head_sha[:12]} "
        f"changed code without a fresh security receipt — certify {target} "
        "with kew publication certify, then kew epic unhold"
    )


def pre_review_gate_exhausted_hold_reason(check: str, rounds: int, line: str) -> str:
    """The ``pre_review_gate_exhausted`` reason for a head that failed *check*."""
    head = (
        f"{PRE_REVIEW_GATE_EXHAUSTED_HOLD_PREFIX}: {check} still fail after "
        f"{rounds} rounds: "
    )
    shown = " ".join((line or "no output").split())
    room = HOLD_REASON_MAX_CHARS - len(head)
    if len(shown) > room:
        shown = shown[: room - len(_HOLD_REASON_ELLIPSIS)] + _HOLD_REASON_ELLIPSIS
    return safe_hold_reason(head + shown)


REVIEW_HOLD_REASONS = frozenset(
    {
        "review_crash",
        "review_budget",
        "review_unparseable",
        ROUNDS_EXHAUSTED_HOLD_REASON,
        "review_pr_closed",
        "review_residuals_unfiled",
        REVIEW_SANDBOX_REFUSED_HOLD_PREFIX,
        REVIEW_LAUNCH_FAILED_HOLD_PREFIX,
        REVIEW_MULTIPLE_RESULTS_HOLD_PREFIX,
        REVIEW_FAILED_NO_VERDICT_HOLD_PREFIX,
        REVIEW_RATE_LIMIT_EXHAUSTED_HOLD_PREFIX,
        REVIEW_GATE_PATHS_UNREAD_HOLD_PREFIX,
    }
)

BASE_INTEGRATION_CONFLICT_HOLD_PREFIX = "base_integration_conflict"
BASE_INTEGRATION_FAILED_HOLD_PREFIX = "base_integration_failed"

MERGE_GATE_TOUCHED_HOLD_PREFIX = "merge_gate_touched"

_MERGE_GATE_HEAD_SEP = "@"


def merge_gate_hold_reason(head_oid: str, named_paths: str) -> str:
    """The ``merge_gate_touched`` reason for one head and its touched paths."""
    return (
        f"{MERGE_GATE_TOUCHED_HOLD_PREFIX}{_MERGE_GATE_HEAD_SEP}{head_oid}"
        f": {named_paths}"
    )


def merge_gate_reviewed_head(reason: str | None) -> str | None:
    """The head OID a ``merge_gate_touched`` reason was written against.

    ``None`` for any other reason, and for a reason written before the head was
    carried.
    """
    prefix = f"{MERGE_GATE_TOUCHED_HOLD_PREFIX}{_MERGE_GATE_HEAD_SEP}"
    if reason is None or not reason.startswith(prefix):
        return None
    head = reason[len(prefix) :].split(":", 1)[0].strip()
    return head or None


MERGE_GATE_PARTS_SEP = "; "
MERGE_GATE_INTEGRITY_PART = "unanswered test-integrity flags "
MERGE_GATE_UNCHECKED_PART = "review sandbox could not run: "


def merge_gate_parts(reason: str | None) -> tuple[str, ...]:
    """The risks a ``merge_gate_touched`` reason names, in order; ``()`` for any
    other reason, or one that names its head and nothing else."""
    if reason is None or merge_gate_reviewed_head(reason) is None:
        return ()
    named = reason.split(":", 1)[1].strip()
    return tuple(part for part in named.split(MERGE_GATE_PARTS_SEP) if part)


MERGE_GATE_ACK_META_PREFIX = "merge_gate_reviewed:"


def merge_gate_ack_key(epic_ref: str, item_id: str) -> str:
    """The ``meta`` key one epic node's gate-release receipt lives under."""
    return f"{MERGE_GATE_ACK_META_PREFIX}{epic_ref}:{item_id}"


PUBLICATION_HELD_HOLD_PREFIX = "publication_held"


def publication_held_hold_reason(detail: str) -> str:
    """The ``publication_held`` reason naming what a person has to look at."""
    return safe_hold_reason(f"{PUBLICATION_HELD_HOLD_PREFIX}: {detail}")


DEFERRED_PUBLICATION_META_PREFIX = "review_publication_deferred:"


def deferred_publication_key(run_id: str) -> str:
    """The ``meta`` key one run's deferred-publication evidence lives under."""
    return f"{DEFERRED_PUBLICATION_META_PREFIX}{run_id}"


TEST_DECLARATIONS_HOLD_PREFIX = "test_declarations_missing"


def declarations_missing_hold_reason(node_ids: tuple[str, ...]) -> str:
    """The ``test_declarations_missing`` reason naming the tests to declare.

    It names the ids that fit under the cap in full and counts the rest.
    """
    shown: list[str] = []
    for node_id in node_ids:
        candidate = _declarations_reason([*shown, node_id], len(node_ids))
        if len(candidate) > HOLD_REASON_MAX_CHARS:
            break
        shown.append(node_id)
    return safe_hold_reason(_declarations_reason(shown, len(node_ids)))


def _declarations_reason(shown: list[str], total: int) -> str:
    head = f"{TEST_DECLARATIONS_HOLD_PREFIX}: {total} undeclared"
    if not shown:
        return f"{head}, named in the round's flagged-test record"
    rest = total - len(shown)
    return f"{head}: {', '.join(shown)}" + (f" +{rest} more" if rest else "")


REMEDIATION_NO_CHANGE_HOLD_PREFIX = "remediation_no_change"


def remediation_no_change_hold_reason(
    summaries: tuple[str, ...], *, moved_to: str | None = None
) -> str:
    """The ``remediation_no_change`` reason: how many findings stand, and the first.

    *moved_to* is the PR's head when it is no longer the one the no-op
    published.
    """
    head = f"{REMEDIATION_NO_CHANGE_HOLD_PREFIX}: a remediation changed nothing"
    if moved_to:
        head += f" and the head has moved since, to {moved_to[:12]}"
    if not summaries:
        return safe_hold_reason(f"{head}; the round's findings still stand")
    noun = "finding stands" if len(summaries) == 1 else "findings stand"
    lead = f"{head}; {len(summaries)} {noun}: "
    summary = " ".join(summaries[0].split())
    room = HOLD_REASON_MAX_CHARS - len(lead)
    if len(summary) > room:
        width = room - len(_HOLD_REASON_ELLIPSIS)
        summary = _head_at_word(summary, width) + _HOLD_REASON_ELLIPSIS
    return safe_hold_reason(lead + summary)


REMEDIATION_NO_PROGRESS_HOLD_PREFIX = "remediation_no_progress"


def remediation_no_progress_hold_reason(head: str, round_num: int) -> str:
    """The ``remediation_no_progress`` reason: the stale verdict's head and round."""
    return safe_hold_reason(
        f"{REMEDIATION_NO_PROGRESS_HOLD_PREFIX}: round {round_num} at "
        f"{head[:12]} stands, its remediation pushed nothing — push a fix or "
        "propose lines in the PR body, then kew epic unhold"
    )


DECLARATION_RECORD_FAILED_HOLD_PREFIX = "declaration_record_failed"
PR_BODY_UNREADABLE_HOLD_PREFIX = "pr_body_unreadable"


def declaration_record_failed_hold_reason(error: str) -> str:
    """The ``declaration_record_failed`` reason: the failure and the recovery."""
    return safe_hold_reason(
        f"{DECLARATION_RECORD_FAILED_HOLD_PREFIX}: flagged-test record not "
        f"written ({error}), so the round was not recorded — fix the log "
        "directory, then kew epic unhold to review the head again"
    )


def declarations_not_written_hold_reason(pr_number: int | None) -> str:
    """The ``declaration_record_failed`` reason for a verdict whose accepted
    Behavior changes lines did not land in the PR body: the verdict
    is not recorded, so a READY stands only with its lines in place."""
    return safe_hold_reason(
        f"{DECLARATION_RECORD_FAILED_HOLD_PREFIX}: accepted Behavior changes "
        f"lines not written to PR #{pr_number}, so the round was not recorded "
        "— check gh auth, then kew epic unhold"
    )


def pr_body_unreadable_hold_reason(pr_number: int | None, reads: int) -> str:
    """The ``pr_body_unreadable`` reason: the failed read and its recovery."""
    return safe_hold_reason(
        f"{PR_BODY_UNREADABLE_HOLD_PREFIX}: PR #{pr_number} body unread on "
        f"{reads} passes in a row, so whether its Behavior changes lines "
        "landed is unknown — check gh auth and the network; the hold clears "
        "itself on the first read that succeeds"
    )


def is_pr_body_unreadable_hold(reason: str | None) -> bool:
    """True for the one declaration hold the review stage clears itself."""
    return bool(reason) and str(reason).startswith(PR_BODY_UNREADABLE_HOLD_PREFIX)


REVIEW_BUDGET_HOLD_PREFIX = "review_budget"


ACCEPTANCE_DISPUTED_HOLD_REASON = "acceptance-disputed"


RESOURCE_RETRIES_SPENT_HOLD_PREFIX = "resource_retries_spent"

RESOURCE_RETRY_HEAD_LEN = 12

_RESOURCE_RETRY_RECOVERY = "find the cause, then kew epic unhold and kew epic retry"


def resource_retry_head_hold_reason(head: str) -> str:
    """The reason for a second ``resource`` failure from one head."""
    where = head[:RESOURCE_RETRY_HEAD_LEN] if head else "an unrecorded head"
    return safe_hold_reason(
        f"{RESOURCE_RETRIES_SPENT_HOLD_PREFIX}: ran out of a resource again "
        f"at {where}, after its automatic retry there; {_RESOURCE_RETRY_RECOVERY}"
    )


def resource_retry_cap_hold_reason(retries: int) -> str:
    """The reason for a ``resource`` failure once the node's cap is spent."""
    return safe_hold_reason(
        f"{RESOURCE_RETRIES_SPENT_HOLD_PREFIX}: ran out of a resource again "
        f"after {retries} automatic retries; {_RESOURCE_RETRY_RECOVERY}"
    )


FRONTIER_HOLD_PREFIXES: tuple[str, ...] = (
    BUDGET_HOLD_PREFIX,
    WINDOW_BUDGET_HOLD_PREFIX,
    CONTAINMENT_HOLD_PREFIX,
    ADMISSION_REFUSED_HOLD_PREFIX,
    REVIEW_BUDGET_HOLD_PREFIX,
    REVIEW_SANDBOX_REFUSED_HOLD_PREFIX,
    REVIEW_LAUNCH_FAILED_HOLD_PREFIX,
    REVIEW_MULTIPLE_RESULTS_HOLD_PREFIX,
    REVIEW_FAILED_NO_VERDICT_HOLD_PREFIX,
    REVIEW_UNPARSEABLE_HOLD_PREFIX,
    REVIEW_RATE_LIMIT_EXHAUSTED_HOLD_PREFIX,
    REVIEW_GATE_PATHS_UNREAD_HOLD_PREFIX,
    PRE_REVIEW_GATE_EXHAUSTED_HOLD_PREFIX,
    AWAITING_SECURITY_CERTIFICATION_HOLD_PREFIX,
    BASE_INTEGRATION_CONFLICT_HOLD_PREFIX,
    BASE_INTEGRATION_FAILED_HOLD_PREFIX,
    MERGE_GATE_TOUCHED_HOLD_PREFIX,
    PUBLICATION_HELD_HOLD_PREFIX,
    TEST_DECLARATIONS_HOLD_PREFIX,
    DECLARATION_RECORD_FAILED_HOLD_PREFIX,
    PR_BODY_UNREADABLE_HOLD_PREFIX,
    REMEDIATION_NO_CHANGE_HOLD_PREFIX,
    REMEDIATION_NO_PROGRESS_HOLD_PREFIX,
    RESOURCE_RETRIES_SPENT_HOLD_PREFIX,
)


def holds_node_out_of_frontier(reason: str | None) -> bool:
    """Whether this hold reason takes the node out of the lifecycle entirely.

    One predicate for every hold the driver *honors*.
    """
    if reason is None:
        return False
    return (
        is_ci_pending_hold(reason)
        or reason == ACCEPTANCE_DISPUTED_HOLD_REASON
        or reason in REVIEW_HOLD_REASONS
        or reason.startswith(FRONTIER_HOLD_PREFIXES)
    )


def is_another_writers_hold(reason: str | None) -> bool:
    """Whether this honored hold belongs to a writer other than the merge pass."""
    return not is_ci_pending_hold(reason) and holds_node_out_of_frontier(reason)


REVIEW_CYCLE_RESET_HOLD_REASONS = frozenset(
    {ROUNDS_EXHAUSTED_HOLD_REASON, PRE_REVIEW_GATE_EXHAUSTED_HOLD_PREFIX}
)


def reason_in(reason: str, reasons: Iterable[str]) -> bool:
    """Whether *reason* is one of *reasons*, bare or carrying ``: <detail>``."""
    return any(reason == name or reason.startswith(f"{name}:") for name in reasons)


def restarts_review_cycle(reason: str) -> bool:
    """Whether releasing a hold for *reason* restarts the node's review cycle."""
    return reason_in(reason, REVIEW_CYCLE_RESET_HOLD_REASONS)


HOLD_REASON_MAX_CHARS = 160


HOLD_REASON_TAIL_CHARS = 72

_HOLD_REASON_ELLIPSIS = "..."

_CUT_BOUNDARIES = " /"


def _head_at_word(flat: str, width: int) -> str:
    """The first *width* characters, cut back to the last word that fits whole.

    A path keeps the ``/`` it is cut after. A share with no boundary in it (one
    long token) is cut where it falls.
    """
    head = flat[:width]
    if flat[width] not in _CUT_BOUNDARIES:
        at = max(head.rfind(" "), head.rfind("/"))
        if at > 0:
            head = head[: at + 1] if head[at] == "/" else head[:at]
    return head.rstrip()


def _tail_at_word(flat: str, width: int) -> str:
    """The last *width* characters, from the first word or path segment whole.

    A path keeps its ``/`` so the segment the cut starts on still reads as a path.
    """
    tail = flat[-width:]
    if flat[-width - 1] in _CUT_BOUNDARIES:
        return tail
    starts = [at for at in (tail.find(" "), tail.find("/")) if at >= 0]
    if not starts:
        return tail
    at = min(starts)
    return tail[at + 1 :] if tail[at] == " " else tail[at:]


def safe_hold_reason(reason: str) -> str:
    """Flatten an untrusted hold reason into one short printable line.

    Idempotent. The cut lands between words on both sides of the ellipsis,
    never inside one.
    """
    flat = "".join(char for char in " ".join(reason.split()) if char.isprintable())
    if len(flat) > HOLD_REASON_MAX_CHARS:
        head = (
            HOLD_REASON_MAX_CHARS - len(_HOLD_REASON_ELLIPSIS) - HOLD_REASON_TAIL_CHARS
        )
        flat = (
            _head_at_word(flat, head)
            + _HOLD_REASON_ELLIPSIS
            + _tail_at_word(flat, HOLD_REASON_TAIL_CHARS)
        )
    return flat or "unknown"
