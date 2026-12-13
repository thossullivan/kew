"""Operator attestation of a head kew did not push itself.

The claim is a chained ``publication_head_attested`` audit event, which
:func:`kew.publication_credentials.publication_producer_for_head` accepts
alongside the host's intent, under the same one-claim-per-head rule and the
same requirement that the bound run has a row on the branch.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from kew.audit import Actor, emit, resolve_actor
from kew.publication import PublicationError
from kew.publication_canonical import PublicationHeld
from kew.publication_credentials import (
    HEAD_ATTESTATION_EVENT,
    CredentialPublicationRefused,
    ensure_publication_credentials,
    recorded_head_claim_scopes,
    recorded_head_claims,
    recorded_head_producer_with_credentials,
)

if TYPE_CHECKING:
    from kew.run_store import RunStore

_SHA_RE = re.compile(r"[0-9a-f]{40}")


class HeadAttestationRefused(ValueError):
    """The head claim was not recorded, and nothing was bound."""


def _require_sha(value: str, *, what: str) -> str:
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        raise HeadAttestationRefused(f"{what} must be a full 40-character commit sha")
    return value


def _head_claim_identity(*, branch: str, commit_sha: str) -> str:
    """The durable identity of a head claim: the head, not the claimant."""
    return f"publication-head-claim:v1:{branch}:{commit_sha}"


def record_head_attestation(
    store: RunStore | None,
    *,
    run_id: str,
    item_id: str | None,
    branch: str,
    commit_sha: str,
    parent_shas: Sequence[str],
    chain_shas: Sequence[str] = (),
    bound_parent_sha: str | None = None,
    actor: Actor | None = None,
    source: str = "cli",
) -> None:
    """Claim one head for one run, atomically, then read the claim back."""
    actor = actor or resolve_actor()
    if actor.type != "human":
        raise HeadAttestationRefused(
            f"a head attestation names a human actor, not {actor.type!r}"
        )
    if not branch:
        raise HeadAttestationRefused("a head attestation names a branch")
    _require_sha(commit_sha, what="the attested head")
    scope = "item" if item_id else "branch"
    scope_key = item_id or branch
    payload: dict[str, Any] = {
        "branch": branch,
        "commit_sha": commit_sha,
        "parent_sha": parent_shas[0] if parent_shas else None,
        "parent_shas": list(parent_shas),
        "chain_shas": list(chain_shas) or [commit_sha],
        "bound_parent_sha": bound_parent_sha,
        "run_id": run_id,
        "scope": scope,
        "source": source,
    }
    emit(
        store,
        HEAD_ATTESTATION_EVENT,
        actor=actor,
        run_id=run_id,
        item_id=scope_key,
        payload=payload,
        dedup_key=_head_claim_identity(branch=branch, commit_sha=commit_sha),
    )
    recorded = _recorded_claimants(
        store, item_id=scope_key, branch=branch, commit_sha=commit_sha
    )
    others = sorted(recorded - {run_id})
    if others:
        raise HeadAttestationRefused(_already_claimed(branch, commit_sha, others))
    if run_id not in recorded:
        raise HeadAttestationRefused(
            f"the head attestation for {branch!r} ({commit_sha[:12]}) was not "
            "durably recorded; the branch remains unbound"
        )


def _already_claimed(branch: str, commit_sha: str, others: list[str]) -> str:
    """The one wording for "this head is not yours to claim"."""
    return (
        f"{commit_sha[:12]} on {branch!r} is already claimed by "
        f"{', '.join(others)}; a second claim would refuse the branch as "
        "ambiguous"
    )


def _recorded_claimants(
    store: RunStore | None,
    *,
    item_id: str,
    branch: str,
    commit_sha: str,
) -> set[str]:
    """The runs whose durably stored human claim names this exact head."""
    if store is None or getattr(store, "list_audit_events", None) is None:
        return set()
    events = store.list_audit_events(
        limit=None, event=HEAD_ATTESTATION_EVENT, item_id=item_id
    )
    return {
        str(event.run_id)
        for event in events
        if event.actor_type == "human"
        and isinstance(event.payload, dict)
        and event.payload.get("branch") == branch
        and event.payload.get("commit_sha") == commit_sha
    }


def _scan_attested_head(
    store: RunStore,
    *,
    producer: str,
    branch: str,
    head_sha: str,
    base_branch: str,
    scan_head: Callable[[str, str, str, str], None] | None,
) -> None:
    """Run output scan (when injected) and credential checks before attesting."""
    if scan_head is not None:
        try:
            scan_head(producer, branch, head_sha, base_branch)
        except (HeadAttestationRefused, PublicationError, PublicationHeld):
            raise
        except Exception as exc:
            raise HeadAttestationRefused(
                f"the output scan of {head_sha[:12]} on {branch!r} failed: {exc}"
            ) from None
    ensure_publication_credentials(
        store,
        run_id=producer,
        producer_run_id=producer,
        published_head=head_sha,
    )


def attest_published_head(
    store: RunStore,
    *,
    branch: str,
    head_sha: str,
    item_id: str,
    base_branch: str,
    remote_head: Callable[[str], str],
    commit_parents: Callable[[str], Sequence[str]],
    commit_on_base: Callable[[str, str], bool],
    scan_head: Callable[[str, str, str, str], None] | None = None,
    source: str = "cli",
) -> str:
    """Bind an operator-pushed head to the producer its first parents reach.

    Every git read is injected: this module is policy over recorded evidence,
    and the host layer owns the hardened operator-origin reads (``kew.cli``
    passes ``kew.worktree``'s).

    Returns the run id the head is now bound to.
    """
    head_sha = _require_sha(head_sha, what="the attested head")
    if not branch:
        raise HeadAttestationRefused("a head attestation names a branch")
    if not item_id:
        raise HeadAttestationRefused("a head attestation names a tracker item")
    if not base_branch:
        raise HeadAttestationRefused("a head attestation names a base branch")
    _require_scope_the_lookup_reads(store, branch=branch, item_id=item_id)
    observed = _observed_remote_head(remote_head, branch)
    if observed != head_sha:
        raise HeadAttestationRefused(
            f"{head_sha[:12]} is not the remote head of {branch!r} "
            f"({observed[:12]} is); attest the head a remediation would check out"
        )
    chain = _bindable_chain(
        store,
        branch=branch,
        head_sha=head_sha,
        base_branch=base_branch,
        commit_parents=commit_parents,
        commit_on_base=commit_on_base,
    )
    unclaimable = head_unclaimable_for_run(
        store,
        branch=branch,
        head_sha=head_sha,
        run_id=chain.producer,
        item_id=item_id,
    )
    if unclaimable is not None:
        raise HeadAttestationRefused(unclaimable)
    _scan_attested_head(
        store,
        producer=chain.producer,
        branch=branch,
        head_sha=head_sha,
        base_branch=base_branch,
        scan_head=scan_head,
    )
    record_head_attestation(
        store,
        run_id=chain.producer,
        item_id=item_id,
        branch=branch,
        commit_sha=head_sha,
        parent_shas=chain.head_parents,
        chain_shas=chain.shas,
        bound_parent_sha=chain.bound_parent,
        source=source,
    )
    return chain.producer


def _observed_remote_head(remote_head: Callable[[str], str], branch: str) -> str:
    try:
        observed = remote_head(branch)
    except Exception as exc:
        raise HeadAttestationRefused(
            f"the remote head of {branch!r} could not be read, so no head can "
            f"be attested: {exc}"
        ) from None
    return _require_sha(observed, what="the observed remote head")


_MAX_ATTEST_CHAIN = 10
"""How far the first-parent walk follows a chain of operator commits."""

_BINDABLE_SHAPES = (
    "only a single-parent commit, or a two-parent merge of the base branch "
    "into the bound head, can be attested"
)


def _observed_parents(
    commit_parents: Callable[[str], Sequence[str]], head_sha: str
) -> tuple[str, ...]:
    """The head's parents, refused by count when no bindable shape fits."""
    try:
        parents = tuple(commit_parents(head_sha))
    except Exception as exc:
        raise HeadAttestationRefused(
            f"the parents of {head_sha[:12]} could not be read, so it cannot "
            f"be bound through them: {exc}"
        ) from None
    for parent in parents:
        _require_sha(parent, what="the attested head's parent")
    if not 1 <= len(parents) <= 2:
        raise HeadAttestationRefused(
            f"{head_sha[:12]} has {len(parents)} parents; {_BINDABLE_SHAPES}"
        )
    return parents


def _require_bindable_shape(
    commit_on_base: Callable[[str, str], bool],
    *,
    commit_sha: str,
    parents: tuple[str, ...],
    base_branch: str,
    unbound: str,
) -> None:
    """Refuse a commit on the path the chain cannot legitimately pass through.

    *unbound* is why the first parent binds to no producer, or empty when it
    does.
    """
    if len(parents) < 2:
        return
    try:
        on_base = commit_on_base(parents[1], base_branch)
    except Exception as exc:
        raise HeadAttestationRefused(
            f"whether the second parent {parents[1][:12]} of {commit_sha[:12]} "
            f"is on {base_branch!r} could not be read, so the head is not "
            f"bound: {exc}"
        ) from None
    if on_base:
        return
    off_base = (
        f"its second parent {parents[1][:12]} is not reachable from the "
        f"fetched {base_branch!r}"
    )
    if unbound:
        raise HeadAttestationRefused(
            f"the first parent {parents[0][:12]} of {commit_sha[:12]} is not "
            f"bound to a producer, and {off_base}, so the chain stops there; "
            f"{_BINDABLE_SHAPES}"
        )
    raise HeadAttestationRefused(
        f"the second parent {parents[1][:12]} of the merge {commit_sha[:12]} "
        f"is not reachable from the fetched {base_branch!r}; {_BINDABLE_SHAPES}"
    )


def _require_scope_the_lookup_reads(
    store: RunStore, *, branch: str, item_id: str
) -> None:
    """Refuse an item the head lookup would never page this branch's claims under."""
    scoped = _branch_item_the_lookup_reads(store, branch=branch)
    if scoped is None and _owner_beside_its_prs(store, branch=branch) == item_id:
        return
    if scoped is None and not _branch_has_runs(store, branch=branch):
        raise HeadAttestationRefused(
            f"kew has no run on {branch!r}, so no tracker item owns the branch "
            "to attest under; for work published by hand on another branch, "
            "record it on its run with `kew finalize <run-id>`"
        )
    if scoped is None:
        raise HeadAttestationRefused(
            f"the runs on {branch!r} name more than one tracker item, so no one "
            "item owns the branch to attest under; the host publisher's own "
            "claim for the head is what binds it"
        )
    if scoped != item_id:
        raise HeadAttestationRefused(
            f"{branch!r} belongs to item {scoped or '(none)'}, not {item_id!r}; "
            "a claim under another item would never be read"
        )


def _branch_has_runs(store: RunStore, *, branch: str) -> bool:
    """Whether kew retains any run on *branch*."""
    from kew.publication_credentials import publication_branch_runs

    try:
        return bool(publication_branch_runs(store, branch=branch))
    except (CredentialPublicationRefused, PublicationHeld) as exc:
        raise HeadAttestationRefused(
            f"the runs on {branch!r} could not be read, so no claim on it can "
            f"be read back: {exc}"
        ) from None


def _owner_beside_its_prs(store: RunStore, *, branch: str) -> str | None:
    """The item owning a branch whose other runs only served its PR, or None."""
    from kew.publication_credentials import branch_owner_beside_its_prs

    try:
        return branch_owner_beside_its_prs(store, branch=branch)
    except (CredentialPublicationRefused, PublicationHeld) as exc:
        raise HeadAttestationRefused(
            f"the runs on {branch!r} could not be read for the item owning the "
            f"branch beside its PR runs, so no claim on it can be read back: {exc}"
        ) from None


def _branch_item_the_lookup_reads(store: RunStore, *, branch: str) -> str | None:
    """The tracker item the head lookup pages this branch's claims under."""
    from kew.publication_credentials import _single_branch_item

    try:
        return _single_branch_item(store, branch=branch)
    except (CredentialPublicationRefused, PublicationHeld) as exc:
        raise HeadAttestationRefused(
            f"the runs on {branch!r} could not be read as one tracker item, so "
            f"no claim on it can be read back: {exc}"
        ) from None


def head_unclaimable_for_run(
    store: RunStore,
    *,
    branch: str,
    head_sha: str,
    run_id: str,
    item_id: str | None,
) -> str | None:
    """Why *run_id* may not claim this head, or ``None`` when it may.

    Asking is the readable refusal, not the enforcement: between this answer
    and the append another writer may claim the same head, so the append
    itself is serialized on the head's identity and this same question is put
    again once it has run (:func:`record_head_attestation`).

    A claim this same run already recorded under the scope this claim would be
    written under is no obstacle: re-attesting the same head for the same
    producer and item is idempotent.
    """
    try:
        _require_sha(head_sha, what="the head to claim")
        _require_scope_the_lookup_reads(store, branch=branch, item_id=item_id or "")
        claims = recorded_head_claim_scopes(store, branch=branch, head_sha=head_sha)
    except HeadAttestationRefused as exc:
        return str(exc)
    except (CredentialPublicationRefused, PublicationHeld) as exc:
        return (
            f"the claims already recorded for {branch!r} could not be read, so "
            f"{head_sha[:12]} cannot be claimed for run {run_id}: {exc}"
        )
    return _claim_obstacle(
        claims, branch=branch, head_sha=head_sha, run_id=run_id, item_id=item_id
    )


def _claim_obstacle(
    claims: set[tuple[Any, str]],
    *,
    branch: str,
    head_sha: str,
    run_id: str,
    item_id: str | None,
) -> str | None:
    """Why the recorded (run, scope) *claims* leave no room for this one."""
    others = sorted({str(claim) for claim, _scope_key in claims if claim != run_id})
    if others:
        return _already_claimed(branch, head_sha, others)
    scope_key = item_id or branch
    elsewhere = sorted({key for _claim, key in claims if key != scope_key})
    if elsewhere:
        return (
            f"{head_sha[:12]} on {branch!r} is already claimed by {run_id} under "
            f"{', '.join(map(repr, elsewhere))}; a second claim under "
            f"{scope_key!r} would refuse the branch as ambiguous"
        )
    return None


class _BoundChain(NamedTuple):
    """The first-parent path from an attested head to an already-bound commit."""

    shas: tuple[str, ...]
    """The operator commits the claim binds through, head first."""

    head_parents: tuple[str, ...]
    """The attested head's own parents, as the claim records them."""

    bound_parent: str
    """The already-bound commit the path reached."""

    producer: str
    """The run that bound commit binds to."""


class _ChainStep(NamedTuple):
    """One commit on the first-parent path, and what its first parent binds to."""

    sha: str

    parents: tuple[str, ...]
    """Its observed parents, first parent first."""

    unbound: str
    """Why its first parent binds to no producer; empty when one is bound."""


def _bindable_chain(
    store: RunStore,
    *,
    branch: str,
    head_sha: str,
    base_branch: str,
    commit_parents: Callable[[str], Sequence[str]],
    commit_on_base: Callable[[str, str], bool],
) -> _BoundChain:
    """Walk the head's first-parent path to the first commit already bound."""
    steps: list[_ChainStep] = []
    sha = head_sha
    while len(steps) < _MAX_ATTEST_CHAIN:
        parents = _observed_parents(commit_parents, sha)
        producer, unbound = _bound_producer(store, branch=branch, commit_sha=parents[0])
        step = _ChainStep(sha, parents, unbound)
        if not steps:
            _require_bindable_shape(
                commit_on_base,
                commit_sha=step.sha,
                parents=step.parents,
                base_branch=base_branch,
                unbound=step.unbound,
            )
        steps.append(step)
        if producer:
            _require_bindable_path(
                commit_on_base, steps=steps[1:], base_branch=base_branch
            )
            return _BoundChain(
                tuple(walked.sha for walked in steps),
                steps[0].parents,
                parents[0],
                producer,
            )
        sha = parents[0]
    raise HeadAttestationRefused(_nothing_bound_within_the_cap(head_sha, steps[0]))


def _require_bindable_path(
    commit_on_base: Callable[[str, str], bool],
    *,
    steps: Sequence[_ChainStep],
    base_branch: str,
) -> None:
    """Check the shapes of the path below the head, in the walk's own order."""
    for step in steps:
        _require_bindable_shape(
            commit_on_base,
            commit_sha=step.sha,
            parents=step.parents,
            base_branch=base_branch,
            unbound=step.unbound,
        )


def _nothing_bound_within_the_cap(head_sha: str, head_step: _ChainStep) -> str:
    """The refusal for a path the cap ended, reported against the head."""
    return (
        f"the first parent {head_step.parents[0][:12]} of {head_sha[:12]} is "
        "not bound to a producer, and the first-parent path from it was not "
        f"followed past {_MAX_ATTEST_CHAIN} commits; an attestation extends a "
        "bound history, it never invents a producer for one: "
        f"{head_step.unbound}"
    )


def _bound_producer(
    store: RunStore, *, branch: str, commit_sha: str
) -> tuple[str, str]:
    """The producer this commit already binds to, or why it binds to none.

    Exactly one of the two strings is filled. Only recorded evidence binds: a
    normalized publication job or a head claim naming this exact commit.
    """
    try:
        producer = recorded_head_producer_with_credentials(
            store, branch=branch, head_sha=commit_sha
        )
    except (CredentialPublicationRefused, PublicationHeld) as exc:
        _require_steppable(store, branch=branch, commit_sha=commit_sha, refusal=exc)
        return "", str(exc)
    if not producer:
        return "", "it names no producer run"
    return producer, ""


def _require_steppable(
    store: RunStore,
    *,
    branch: str,
    commit_sha: str,
    refusal: Exception,
) -> None:
    """Refuse a walk that would step over a claimed commit's own refusal."""
    try:
        claimants = _claimants_of(store, branch=branch, commit_sha=commit_sha)
    except Exception as exc:
        raise HeadAttestationRefused(
            f"whether {commit_sha[:12]} on {branch!r} is itself claimed could "
            "not be read, so the first-parent path is not walked past it: "
            f"{exc}"
        ) from None
    if not claimants:
        return
    raise HeadAttestationRefused(
        f"{commit_sha[:12]} on {branch!r} is claimed by {', '.join(claimants)}, "
        f"and that claim does not bind: {refusal}; the path is not walked past "
        "a claimed commit to bind an older producer"
    )


def _claimants_of(store: RunStore, *, branch: str, commit_sha: str) -> list[str]:
    """Every run whose recorded evidence claims this exact commit as a head."""
    claims = {
        str(run_id)
        for run_id in recorded_head_claims(store, branch=branch, head_sha=commit_sha)
    }
    jobs = store.normalized_jobs_for_head(branch=branch, head_sha=commit_sha, limit=2)
    return sorted(claims | {str(job.run_id) for job in jobs})
