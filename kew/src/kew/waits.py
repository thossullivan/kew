"""The "what is this epic waiting on, and who moves it" vocabulary.

One table owns the mapping from a waiting reason — or, where the driver wrote
none down, a node's own status word — to an operator label, an action, the kind
of attention it is, and the command template that clears it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from kew.epic_holds import (
    ACCEPTANCE_DISPUTED_HOLD_REASON,
    ADMISSION_REFUSED_HEAD_HOLD_PREFIX,
    ADMISSION_REFUSED_HOLD_PREFIX,
    BUDGET_HOLD_PREFIX,
    CONTAINMENT_HOLD_PREFIX,
    CREDENTIAL_ISSUER_REFUSED_HOLD_PREFIX,
    DECLARATION_RECORD_FAILED_HOLD_PREFIX,
    MERGE_CLAIMED_WAIT_PREFIX,
    MERGE_GATE_INTEGRITY_PART,
    MERGE_GATE_TOUCHED_HOLD_PREFIX,
    MERGE_GATE_UNCHECKED_PART,
    PR_BODY_UNREADABLE_HOLD_PREFIX,
    PRE_REVIEW_GATE_EXHAUSTED_HOLD_PREFIX,
    PREEXISTING_WORKTREE_REFUSED_HOLD_PREFIX,
    PUBLICATION_HELD_HOLD_PREFIX,
    REMEDIATION_NO_CHANGE_HOLD_PREFIX,
    REMEDIATION_NO_PROGRESS_HOLD_PREFIX,
    RESOURCE_RETRIES_SPENT_HOLD_PREFIX,
    REVIEW_BUDGET_HOLD_PREFIX,
    REVIEW_FAILED_NO_VERDICT_HOLD_PREFIX,
    REVIEW_GATE_PATHS_UNREAD_HOLD_PREFIX,
    REVIEW_LAUNCH_FAILED_HOLD_PREFIX,
    REVIEW_MULTIPLE_RESULTS_HOLD_PREFIX,
    REVIEW_RATE_LIMIT_EXHAUSTED_HOLD_PREFIX,
    REVIEW_RATE_LIMITED_WAIT_PREFIX,
    REVIEW_RETRYING_WAIT_PREFIX,
    REVIEW_SANDBOX_REFUSED_HOLD_PREFIX,
    ROUNDS_EXHAUSTED_HOLD_REASON,
    TEST_DECLARATIONS_HOLD_PREFIX,
    WINDOW_BUDGET_HOLD_PREFIX,
    admission_refused_head,
    is_ci_pending_hold,
    merge_gate_parts,
)


class AttentionKind(StrEnum):
    """The states that need a person, in the stream's own vocabulary.

    Readers must tolerate an unknown kind: the vocabulary is additive.
    """

    MERGE_READY = "merge_ready"
    HELD = "held"
    BUDGET_EXHAUSTED = "budget_exhausted"
    PUBLICATION_HELD = "publication_held"
    SANDBOX_REFUSED = "sandbox_refused"
    #: A node the host restarted under twice.
    HOST_RESTART_REPEATED = "host_restart_repeated"
    #: An agent token near a provider usage limit.
    USAGE_LIMIT_WARNING = "usage_limit_warning"
    EPIC_COMPLETE = "epic_complete"


USAGE_LIMIT_WARNING_HINT = (
    "replace the token before the limit refuses it, "
    "or dispatches and reviews wait for the reset"
)


#: The commands a bucket can name, as templates over the two tokens a row
#: fills: ``{epic}`` (an ``epic_ref``) and ``{item}`` (a durable node id).
EPIC_UNHOLD_COMMAND = "kew epic unhold {epic} {item}"
EPIC_CONTINUE_COMMAND = "kew epic continue {epic} {item}"
EPIC_ABANDON_COMMAND = "kew epic abandon {epic} {item}"
EPIC_RETRY_COMMAND = "kew epic retry {epic} {item}"
EPIC_RUN_COMMAND = "kew epic run {epic}"

#: Why a run was reaped when the host restarted under it: the reason
#: on its reap and on the retry marker that re-admits its node once.
HOST_RESTART_REASON = "host_restart"
#: The reaped run's category the first time the host dies under a node — the
#: node is re-admitted, and the run never counts as its failure.
HOST_RESTART_REAPED = "host_restart_reaped"
#: The category the second time: the node fails, and a person is asked.
HOST_RESTART_REPEATED = "host_restart_repeated"
#: The failed-terminal reason that run leaves.
HOST_RESTART_REPEATED_REASON = f"failed-terminal (exit 137, {HOST_RESTART_REPEATED})"
#: The same failure when the node still keeps a preserved continuation that
#: ``kew epic continue`` can resume.
HOST_RESTART_REPEATED_PRESERVED_REASON = (
    f"failed-terminal (exit 137, {HOST_RESTART_REPEATED}, preserved work)"
)
#: The same failure when the node keeps more than one such continuation and
#: the continue selector refuses the history as ambiguous.
HOST_RESTART_REPEATED_AMBIGUOUS_REASON = (
    f"failed-terminal (exit 137, {HOST_RESTART_REPEATED}, ambiguous preserved work)"
)
#: The same failure once its preserved work was taken up after the tick that
#: journaled it: a continuation owns it, or abandon re-admitted the node, or
#: the continuation completed.
HOST_RESTART_REPEATED_TAKEN_UP_REASON = (
    f"failed-terminal (exit 137, {HOST_RESTART_REPEATED}, preserved work taken up)"
)
#: Every reason a node the host died under twice can read, whichever history
#: the tick that journaled it saw.
HOST_RESTART_REPEATED_REASONS = frozenset(
    {
        HOST_RESTART_REPEATED_REASON,
        HOST_RESTART_REPEATED_PRESERVED_REASON,
        HOST_RESTART_REPEATED_AMBIGUOUS_REASON,
        HOST_RESTART_REPEATED_TAKEN_UP_REASON,
    }
)

#: The waiting reason of a node whose continuation history the continue
#: selector refuses as ambiguous. It does not start with
#: ``awaiting_continuation``, whose bucket offers continue.
CONTINUATION_AMBIGUOUS_REASON = (
    "ambiguous_continuation — more than one preserved continuation is recorded; "
    "continue and abandon refuse it until the history is resolved"
)
#: The audit event a host death under DIRTY work leaves. Its ``outcome`` says what
#: the driver did with the preserved checkout: :data:`HOST_RESTART_CONTINUE` arms
#: one automatic continuation, :data:`HOST_RESTART_REPEATED` leaves it for a person.
HOST_RESTART_DIRTY_EVENT = "epic_node_host_restart"
HOST_RESTART_CONTINUE = "continue"
#: The waiting reason of preserved work the host restarted under twice: a
#: person continues it.
HOST_RESTART_REPEATED_CONTINUATION_REASON = (
    "awaiting_continuation — the host restarted under this node twice"
)

#: The driver's whole waiting reason for a node no person has armed
#: (``DriverStatus.QUEUED``).
ARM_WAIT_REASON = "waiting for human arm"
#: The arm marker Linear admission requires.
ARM_LABEL = "kew:ready"
#: ``TerminalSignal.STALLED`` by value.
STALLED_SIGNAL = "stalled"


@dataclass(frozen=True)
class StallBucket:
    """One waiting-reason prefix, its operator label, and what to do about it.

    ``kind`` is the attention kind the reason maps to, or ``None`` when no
    person is waited on.

    ``command`` is the template above that clears this reason, and ``""`` where
    no kew command does.
    """

    prefix: str
    label: str
    hint: str
    kind: AttentionKind | None
    command: str = ""


#: Order is significant: the first matching prefix wins.
STALL_BUCKETS: tuple[StallBucket, ...] = (
    StallBucket(
        "in_review",
        "in_review awaiting merge",
        "merge to resume",
        AttentionKind.MERGE_READY,
    ),
    StallBucket(
        "review pending",
        "review pending on a new head",
        "kew reviews the new head on a coming tick",
        None,
    ),
    StallBucket(
        "merged_unclosed",
        "merged PR with an open issue",
        "the merge pass closes the issue on this tick",
        None,
    ),
    StallBucket(
        HOST_RESTART_REPEATED_CONTINUATION_REASON,
        "the host restarted under this node twice",
        "check why the host keeps going down, then kew epic continue the node",
        AttentionKind.HELD,
        command=EPIC_CONTINUE_COMMAND,
    ),
    StallBucket(
        "awaiting_continuation",
        "awaiting preserved-work continuation",
        "kew epic continue <name> <node>",
        AttentionKind.HELD,
        command=EPIC_CONTINUE_COMMAND,
    ),
    StallBucket(
        CONTINUATION_AMBIGUOUS_REASON,
        "preserved-work history is ambiguous",
        "resolve the continuation history before continuing or abandoning it",
        AttentionKind.HELD,
    ),
    StallBucket(
        "awaiting_publication",
        "awaiting host publication",
        "restore GitHub access or open the preserved branch PR",
        AttentionKind.PUBLICATION_HELD,
    ),
    StallBucket(
        PUBLICATION_HELD_HOLD_PREFIX,
        "held on a deferred remediation publication",
        "review the preserved checkout its reason names, then kew epic unhold",
        AttentionKind.PUBLICATION_HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        TEST_DECLARATIONS_HOLD_PREFIX,
        "held until the edited tests are declared",
        "add a Behavior changes line per named test to the PR body, then "
        "kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REMEDIATION_NO_CHANGE_HOLD_PREFIX,
        "held: a remediation changed nothing and the findings still stand",
        "read the findings, fix the branch or answer them, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REMEDIATION_NO_PROGRESS_HOLD_PREFIX,
        "held: a remediation pushed nothing and the verdict still stands",
        "read the round its reason names, fix the branch or the PR body, then "
        "kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        DECLARATION_RECORD_FAILED_HOLD_PREFIX,
        "held: a review round's flagged-test record was not written",
        "fix the log directory the reason names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        PR_BODY_UNREADABLE_HOLD_PREFIX,
        "held until the PR body can be read again",
        "check gh auth and the network; the hold clears itself once the body reads",
        AttentionKind.HELD,
    ),
    StallBucket(
        ACCEPTANCE_DISPUTED_HOLD_REASON,
        "implementer disputes its acceptance contract",
        "kew epic acceptance amend <name> <node> --reason TEXT (or --author)",
        AttentionKind.HELD,
    ),
    StallBucket(
        RESOURCE_RETRIES_SPENT_HOLD_PREFIX,
        "held after an automatic resource retry",
        "find why it runs out of a resource, then kew epic unhold and kew epic retry",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        "awaiting_no_change",
        "awaiting a no-change decision",
        "confirm or reject the recorded no-change outcome",
        AttentionKind.HELD,
    ),
    StallBucket(
        ARM_WAIT_REASON,
        "awaiting a human arm",
        f"arm it: add the {ARM_LABEL} label to the item in its tracker",
        None,
    ),
    # Before the plain ``failed-terminal`` bucket, which it is a case of.
    StallBucket(
        HOST_RESTART_REPEATED_REASON,
        "the host restarted under this node twice",
        "check why the host keeps going down, then kew epic retry the node",
        AttentionKind.HOST_RESTART_REPEATED,
        command=EPIC_RETRY_COMMAND,
    ),
    # Its reason does not start with the one above, so order between
    # the two does not matter; both precede plain ``failed-terminal``.
    StallBucket(
        HOST_RESTART_REPEATED_PRESERVED_REASON,
        "the host restarted under this node twice; its work is preserved",
        "check why the host keeps going down, then kew epic continue the node",
        AttentionKind.HELD,
        command=EPIC_CONTINUE_COMMAND,
    ),
    StallBucket(
        HOST_RESTART_REPEATED_AMBIGUOUS_REASON,
        "the host restarted under this node twice; its preserved work is ambiguous",
        "more than one preserved continuation is recorded; resolve the history "
        "before continuing or abandoning it",
        AttentionKind.HELD,
    ),
    StallBucket(
        HOST_RESTART_REPEATED_TAKEN_UP_REASON,
        "the host restarted under this node twice; its preserved work was taken up",
        "a continuation owns the preserved work, or the node was re-admitted",
        None,
    ),
    StallBucket(
        "failed-terminal", "failed-terminal", "kew epic retry the node(s)", None
    ),
    StallBucket(
        BUDGET_HOLD_PREFIX,
        "held on budget",
        "raise the budget cap",
        AttentionKind.BUDGET_EXHAUSTED,
    ),
    StallBucket(
        WINDOW_BUDGET_HOLD_PREFIX,
        "held on the daily or weekly cap",
        "wait for the window to move on, or raise the cap its reason names",
        AttentionKind.BUDGET_EXHAUSTED,
    ),
    StallBucket(
        REVIEW_BUDGET_HOLD_PREFIX,
        "held on the review budget",
        "raise the [review] cap its reason names",
        AttentionKind.BUDGET_EXHAUSTED,
    ),
    # Before the bare admission prefix, which it extends.
    StallBucket(
        ADMISSION_REFUSED_HEAD_HOLD_PREFIX,
        "held on a refused PR head",
        "push a fix (the hold clears when the PR head moves), or kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        ADMISSION_REFUSED_HOLD_PREFIX,
        "held on admission refusal",
        "fix the cause, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        CONTAINMENT_HOLD_PREFIX,
        "held on containment",
        "map [sandbox] images.<runner>, then kew epic unhold",
        AttentionKind.SANDBOX_REFUSED,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        CREDENTIAL_ISSUER_REFUSED_HOLD_PREFIX,
        "held on a credential-issuer refusal",
        "re-check the issuer its reason names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        PREEXISTING_WORKTREE_REFUSED_HOLD_PREFIX,
        "held on a pre-existing-worktree refusal",
        "re-check the worktree its reason names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        ROUNDS_EXHAUSTED_HOLD_REASON,
        "the review round cap was reached",
        "kew epic unhold, which also restarts the review cycle",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        PRE_REVIEW_GATE_EXHAUSTED_HOLD_PREFIX,
        "the head kept failing the merge gate's checks before review",
        "fix the check its reason names on the branch, then kew epic unhold, "
        "which also restarts the review cycle",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REVIEW_SANDBOX_REFUSED_HOLD_PREFIX,
        "held on a refused review sandbox",
        "run the build or mapping its reason names, then kew epic unhold",
        AttentionKind.SANDBOX_REFUSED,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REVIEW_GATE_PATHS_UNREAD_HOLD_PREFIX,
        "held: the merge gate paths of the head could not be read",
        "fix the checkout or git failure its reason names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REVIEW_RATE_LIMIT_EXHAUSTED_HOLD_PREFIX,
        "held on a reviewer usage limit that is not resetting",
        "raise the provider usage limit, or pin [review] runner to another provider",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REVIEW_RATE_LIMITED_WAIT_PREFIX,
        "waiting out a reviewer usage limit",
        "the round runs again once the limit resets",
        None,
    ),
    StallBucket(
        REVIEW_RETRYING_WAIT_PREFIX,
        "re-reviewing a round that took no verdict",
        "the round runs again on the next tick",
        None,
    ),
    StallBucket(
        MERGE_CLAIMED_WAIT_PREFIX,
        "waiting on an operator's merge verify of its head",
        "the step runs once the verify ends (kew merge claim list)",
        None,
    ),
    StallBucket(
        REVIEW_LAUNCH_FAILED_HOLD_PREFIX,
        "held on a reviewer that never started",
        "fix what its reason names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REVIEW_MULTIPLE_RESULTS_HOLD_PREFIX,
        "held on a reviewer that answered more than once",
        "read the reviewer log its run names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        REVIEW_FAILED_NO_VERDICT_HOLD_PREFIX,
        "held on a reviewer run that failed without a verdict",
        "read the exit and reviewer log its reason names, then kew epic unhold",
        AttentionKind.HELD,
        command=EPIC_UNHOLD_COMMAND,
    ),
    StallBucket(
        "blocked", "blocked on an upstream node", "resolve the upstream node", None
    ),
    # Both aged-out forms of "waiting on a PR" (`stall_days`): the node is
    # still one open PR and one person, so neither may map to nobody.
    StallBucket(
        "review-stalled", "review-stalled", "check the PR", AttentionKind.MERGE_READY
    ),
    StallBucket("ci-stalled", "ci-stalled", "check the PR", AttentionKind.HELD),
    StallBucket("cancelled", "cancelled", "reopen or drop the node", None),
)

#: The fallback for a HELD node whose reason no bucket names.
UNBUCKETED_HELD_HINT = "fix the cause, then kew epic unhold"
#: And the command that hint names, for a surface that prints one.
UNBUCKETED_HELD_COMMAND = EPIC_UNHOLD_COMMAND


@dataclass(frozen=True)
class WaitClassification:
    """What one waiting reason earns: the kind, the operator label, the action.

    ``label`` is the bucket's operator wording and is ``""`` for the unbucketed
    HELD fallback.

    ``command`` is the bucket's template, still unfilled.
    """

    kind: AttentionKind
    label: str
    action: str
    command: str = ""


def bucket_for(reason: str) -> StallBucket | None:
    """The first bucket whose prefix the reason carries, or None."""
    return next((b for b in STALL_BUCKETS if reason.startswith(b.prefix)), None)


#: Operator words for the hold reasons no bucket claims. WORDS only: these
#: reasons stay unbucketed (the generic HELD fallback classifies them).
UNBUCKETED_HOLD_LABELS: tuple[tuple[str, str], ...] = (
    ("ci_pending", "CI checks are still running"),
    ("review_crash", "the reviewer crashed"),
    ("review_unparseable", "the reviewer verdict could not be read"),
    ("review_pr_closed", "the PR under review was closed"),
    ("review_residuals_unfiled", "the review left residuals nobody filed"),
    (
        "base_integration_conflict",
        "the base branch no longer merges into the branch",
    ),
    ("base_integration_failed", "the base-integration step could not run"),
)


#: What each part of a ``merge_gate_touched`` reason holds the head for. A part
#: neither prefix claims is gate paths.
_MERGE_GATE_PART_LABELS: tuple[tuple[str, str], ...] = (
    (MERGE_GATE_INTEGRITY_PART, "its review left test-integrity flags unanswered"),
    (MERGE_GATE_UNCHECKED_PART, "its review could not run some checks"),
)


def _merge_gate_label(reason: str) -> str:
    """The words for a ``merge_gate_touched`` reason, from the parts it names."""
    default = "the PR edits the merge gate's own definition"
    labels: list[str] = []
    for part in merge_gate_parts(reason) or ("",):
        said = next((w for p, w in _MERGE_GATE_PART_LABELS if part.startswith(p)), "")
        label = said or default
        if label not in labels:
            labels.append(label)
    return " and ".join(labels)


def wait_label(reason: str) -> str:
    """The operator words for a waiting reason: its bucket's label, else the
    unbucketed hold's (:data:`UNBUCKETED_HOLD_LABELS`, or a
    ``merge_gate_touched`` reason's own parts), else ``""``."""
    bucket = bucket_for(reason)
    if bucket is not None:
        return bucket.label
    if reason.startswith(MERGE_GATE_TOUCHED_HOLD_PREFIX):
        return _merge_gate_label(reason)
    return next((w for p, w in UNBUCKETED_HOLD_LABELS if reason.startswith(p)), "")


#: The publication category a deferral records when the publication filter held
#: the diff for a person, and the words the driver's waiting reason carries the
#: first held path in.
PUBLICATION_REVIEW_REQUIRED = "publication_review_required"
PROTECTED_PATH_MARK = "protected path "
#: How much of a recorded path a hint repeats: it is diff text, so bounded.
_HINT_PATH_LEN = 160


#: The resolver's cause token a containment hold leads with:
#: ``sandbox_containment: [credential_missing] Sandbox: ...``.
_CONTAINMENT_CAUSE = re.compile(re.escape(CONTAINMENT_HOLD_PREFIX) + r": \[([\w-]+)\]")

#: What clears each containment refusal, keyed on the ledger-stable token the
#: resolver raises it with (``kew.sandbox.REFUSAL_*``; a token missing here
#: gets the generic hint, never the image one).
_CONTAINMENT_HINTS: dict[str, str | None] = {
    "image_unmapped": None,
    "credential_missing": (
        "export the runner's credential the reason names in the host "
        "environment (or route the node to a runner that holds one), then "
        "kew epic unhold"
    ),
    "credential_undeclared": (
        "declare the runner's required_credentials, or route the node to a "
        "runner that declares one, then kew epic unhold"
    ),
    "proxy_unparseable": (
        "fix the proxy variable the reason names, or set [sandbox] "
        'proxy_environment = "none", then kew epic unhold'
    ),
    "open_egress_unacknowledged": (
        "route inference through the Switchyard sidecar, attach an internal "
        "network, or set [sandbox] acknowledge_open_egress = true, then kew "
        "epic unhold"
    ),
    "host_free_space": "free disk space on the host, then kew epic unhold",
    "checkout_over_quota": (
        "shrink the checkout below the quota the reason names, then kew epic unhold"
    ),
    "runtime_unavailable": (
        "start the container runtime (Docker or OrbStack), then kew epic unhold"
    ),
    "placement_unavailable": (
        "wait for or free a [sandbox] placement instance, or change the "
        "placement policy, then kew epic unhold"
    ),
    "openshell-runtime-unavailable": (
        "set [sandbox] runtime to one this build can launch, then kew epic unhold"
    ),
    "openshell-egress-uncertified": "run kew sandbox certify, then kew epic unhold",
    "openshell-policy-unpackaged": (
        "route the node to a runner kew ships an OpenShell policy for, then "
        "kew epic unhold"
    ),
    "broker_provider_missing": (
        "create the runner's provider on the OpenShell gateway and map it under "
        "[sandbox.openshell] providers, then kew epic unhold"
    ),
}
#: A token this build has no hint for: the reason itself names the remedy.
_CONTAINMENT_UNKNOWN_HINT = "fix what the reason names, then kew epic unhold"


def containment_cause(reason: str) -> str:
    """The resolver's cause token a containment hold carries, or ``""``."""
    match = _CONTAINMENT_CAUSE.match(reason)
    return match.group(1) if match else ""


def _containment_hint(reason: str) -> str | None:
    """The remedy for this containment refusal's own cause.

    A hold that carries no cause token keeps the bucket's hint.
    """
    cause = containment_cause(reason)
    if not cause:
        return None
    return _CONTAINMENT_HINTS.get(cause, _CONTAINMENT_UNKNOWN_HINT)


def protected_path(reason: str) -> str:
    """The held path a publication waiting reason names, or ``""``."""
    _, mark, rest = reason.partition(PROTECTED_PATH_MARK)
    if not mark:
        return ""
    return rest.split(";", 1)[0].strip()[:_HINT_PATH_LEN]


def _publication_hint(reason: str) -> str | None:
    """A protected-path hold names the path; GitHub access is not the cause."""
    if PUBLICATION_REVIEW_REQUIRED not in reason:
        return None
    path = protected_path(reason)
    where = f"the protected path {path}" if path else "the held paths"
    return (
        f"review {where} in the preserved branch, then open its PR by hand and "
        "reconcile, or kew finalize the run"
    )


def _refused_head_hint(reason: str) -> str | None:
    """The refused head is named, so the operator knows which push clears it."""
    head = admission_refused_head(reason)
    if head is None:
        return None
    return (
        f"push a fix over head {head} (the hold clears when the PR head moves), "
        "or kew epic unhold"
    )


#: Each entry reads the recorded reason and answers its own cause, or None to
#: leave the bucket's hint in force. First matching prefix wins, like the buckets.
_CAUSE_HINTS = (
    (CONTAINMENT_HOLD_PREFIX, _containment_hint),
    ("awaiting_publication", _publication_hint),
    (ADMISSION_REFUSED_HEAD_HOLD_PREFIX, _refused_head_hint),
)


def cause_hint(reason: str) -> str | None:
    """The hint the reason's recorded cause earns, or None for the bucket's."""
    return next(
        (hint(reason) for prefix, hint in _CAUSE_HINTS if reason.startswith(prefix)),
        None,
    )


def classify_wait(reason: str, *, held: bool) -> WaitClassification | None:
    """The kind, label and action one waiting reason earns, or None for nobody.

    An unbucketed reason on a HELD node still needs an operator to clear the
    hold, so it falls back to the generic kind rather than going silent; the
    CI gate is the one hold that is a wait, not a person.
    """
    if is_ci_pending_hold(reason):
        return None
    bucket = bucket_for(reason)
    if bucket is None:
        if not held:
            return None
        return WaitClassification(
            AttentionKind.HELD, "", UNBUCKETED_HELD_HINT, UNBUCKETED_HELD_COMMAND
        )
    if bucket.kind is None:
        return None
    action = cause_hint(reason) or bucket.hint
    return WaitClassification(bucket.kind, bucket.label, action, bucket.command)


#: What may stand in a filled command's argument slot.
_RUNNABLE_ARG = re.compile(r"[A-Za-z0-9._:/@][A-Za-z0-9._:/@-]*")


def fill_command(template: str, /, **values: str) -> str:
    """*template* with its ``{token}``s filled from *values* — or ``""``.

    Empty — meaning "this row has no command to print" — when the template is
    empty, when a token it names has no usable value here, or when any token
    survives the fill. A command is served only when it is runnable as printed.
    """
    if not template:
        return ""
    filled = template
    for token, value in values.items():
        placeholder = "{" + token + "}"
        if placeholder not in filled:
            continue
        if not _RUNNABLE_ARG.fullmatch(value or ""):
            return ""
        filled = filled.replace(placeholder, value)
    return "" if "{" in filled else filled


def failed_node_command(reason: str | None, *, epic: str, item: str) -> str:
    """The command that recovers a FAILED node whose stuck reason is *reason*.

    Its bucket's own command when it has one (continue for preserved work),
    retry for a plain terminal failure, and ``""`` when no command recovers it.
    Filled by :func:`fill_command`, so an unsafe argument serves ``""`` too.
    """
    bucket = bucket_for(reason or "failed-terminal")
    if bucket is None:
        return ""
    template = bucket.command
    if not template and bucket.prefix == "failed-terminal":
        template = EPIC_RETRY_COMMAND
    return fill_command(template, epic=epic, item=item)


#: An arm wait on a STALLED epic: a person's move, and the command after it.
STALLED_ARM_WAIT = WaitClassification(
    AttentionKind.HELD,
    "awaiting a human arm",
    f"arm it: add the {ARM_LABEL} label to the item in its tracker,"
    " then restart the stalled driver",
    EPIC_RUN_COMMAND,
)


def classify_epic_wait(
    reason: str, *, held: bool, signal: object = None
) -> WaitClassification | None:
    """:func:`classify_wait`, read on an epic whose driver signal is *signal*.

    The one wait whose answer depends on the epic is an arm. On a STALLED epic
    an arm wait is a person's move, with ``kew epic run`` — the restart that
    picks the armed node up — as its command. Anywhere else it is nobody's,
    exactly as the table says.
    """
    classified = classify_wait(reason, held=held)
    if (
        classified is None
        and str(signal or "") == STALLED_SIGNAL
        and reason.startswith(ARM_WAIT_REASON)
    ):
        return STALLED_ARM_WAIT
    return classified
