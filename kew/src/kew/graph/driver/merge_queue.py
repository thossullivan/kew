"""Serial merge queue: the combined tree must be green before a merge.

No path here can produce a silent green.

TRUST BOUNDARY: the verify command is OPERATOR-CONFIG-ONLY — never issue- or
agent-sourced, exactly like ``commands.verify_loop`` for the loop gate.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any, Literal, Protocol

from kew.audit import Actor, emit
from kew.config import DispatchConfig
from kew.epic_holds import (
    MERGE_GATE_INTEGRITY_PART,
    MERGE_GATE_PARTS_SEP,
    MERGE_GATE_TOUCHED_HOLD_PREFIX,
    MERGE_GATE_UNCHECKED_PART,
    holds_node_out_of_frontier,
    merge_gate_ack_key,
    merge_gate_hold_reason,
    merge_gate_parts,
    merge_gate_reviewed_head,
)
from kew.graph.driver.base_integration import MAX_NAMED_PATHS
from kew.ids import GITHUB_ID_RE, provider_from_config
from kew.loops.verification import (
    CommandCondition,
    ConditionResult,
    HostVerificationAdmission,
    resolve_command_verification_admission,
)
from kew.merge_verify import VERIFY_EVENT, verify_answers_browser
from kew.review_checkout import (
    CHECKOUT_BUSY,
    HEAD_MISMATCH,
    ReviewCheckoutError,
    materialize_review_checkout,
)
from kew.review_contract import (
    NOT_CHECKED_KINDS,
    merge_verify_failure_sidecar,
    unanswered_test_flags,
)
from kew.review_delta import REVIEW_MODE_MERGE_VERIFY
from kew.review_integrity import read_integrity_report
from kew.review_residuals import acceptance_on_record
from kew.run_store import RunStore
from kew.run_store_acceptance import AcceptanceContractRow
from kew.sandbox import DEFAULT_IMAGE_RUNNER
from kew.subprocess_utils import run
from kew.test_integrity import TestIntegrityReport
from kew.worktree import (
    BaseIntegrationError,
    _fetched_base_sha,
    discard_checkout,
    fetch_ref,
    integrate_base_branch,
)

_logger = logging.getLogger(__name__)

MERGE_QUEUE_LOCK_NAME = "merge-queue.lock"

#: Wall-clock budget for one combined-tree verification.
MERGE_VERIFY_TIMEOUT_SECONDS = 1800.0

#: How often the epic driver's lock heartbeat is refreshed while a verification
#: runs. Must stay well under ``lock.HEARTBEAT_STALE_SECONDS`` (300s).
MERGE_VERIFY_HEARTBEAT_SECONDS = 30.0

#: ``review_mode`` recorded on a merge-queue round.
MERGE_VERIFY_REVIEW_MODE = REVIEW_MODE_MERGE_VERIFY

# Verdict reasons. Every one withholds the merge; the FAILED family is the only
# one that also records a round for the driver to remediate.
MERGE_QUEUE_BUSY = "merge-queue-busy"
#: A queue lock the kernel would not give us for a reason that is NOT contention
#: — a filesystem without locking, a permission error.
MERGE_QUEUE_LOCK_UNUSABLE = "merge-queue-lock-unusable"
MERGE_VERIFY_UNCONFIGURED = "merge-verify-unconfigured"
MERGE_VERIFY_UNCONTAINED = "merge-verify-uncontained"
MERGE_VERIFY_CHECKOUT_REFUSED = "merge-verify-checkout-refused"
MERGE_VERIFY_BASE_UNMERGEABLE = "merge-verify-base-unmergeable"
MERGE_VERIFY_TIMEOUT = "merge-verify-timeout"
MERGE_VERIFY_UNRUNNABLE = "merge-verify-unrunnable"
#: Another local merge verify holds the machine-wide verify lease.
MERGE_VERIFY_LEASE_BUSY = "merge-verify-lease-busy"
MERGE_VERIFY_FAILED = "merge-verify-failed"
MERGE_VERIFY_HEAD_MOVED = "merge-verify-head-moved"
MERGE_VERIFY_HEAD_UNREADABLE = "merge-verify-head-unreadable"
#: A READY whose reviewer could not run the browser check, with no passing
#: browser-checked verify of the head on record yet. Re-read every
#: pass: the verify host recording one lifts it, with no hold to release.
MERGE_VERIFY_BROWSER_UNCHECKED = "merge-verify-browser-unchecked"
MERGE_VERIFY_NO_BRANCH = "merge-verify-no-branch"
#: The base branch moved between the tree being verified and the merge.
MERGE_VERIFY_BASE_MOVED = "merge-verify-base-moved"
#: The base OID could not be read, so the tree cannot be BOUND to a base at all.
#: A verification whose base is unknown proves nothing about the merge it would
#: release, so it withholds one.
MERGE_VERIFY_BASE_UNREADABLE = "merge-verify-base-unreadable"
#: The PR's own diff could not be read, so the gate-definition check below
#: cannot run. Fails closed: an unread diff is not an empty diff.
MERGE_VERIFY_DIFF_UNREADABLE = "merge-verify-diff-unreadable"

#: The hold a PR that edits its own gate definitions earns.
MERGE_GATE_TOUCHED = MERGE_GATE_TOUCHED_HOLD_PREFIX

#: Environment variable the contained verify child carries, naming the gates
#: ``[epic] merge_queue_uncontained_gates`` declares unrunnable there.
UNCONTAINED_GATES_ENV = "KEW_MERGE_QUEUE_UNCONTAINED_GATES"

#: Why a named gate did not run. Recorded verbatim on every attestation.
UNCONTAINED_GATES_REASON = (
    "declared unrunnable under contained verification; covered by CI"
)

_VERDICT_NEEDS_CHANGES = "NEEDS_CHANGES"
_VERDICT_READY = "READY"

#: The ``held`` reasons that mean "another process is doing this work right now",
#: never "an operator must repair something".
_QUEUE_CONTENTION_REASONS = (
    MERGE_QUEUE_BUSY,
    f"{MERGE_VERIFY_CHECKOUT_REFUSED}: {CHECKOUT_BUSY}",
    MERGE_VERIFY_LEASE_BUSY,
)


def is_queue_contention(reason: str) -> bool:
    """Whether a ``held`` queue reason is live contention (see above)."""
    return reason.startswith(_QUEUE_CONTENTION_REASONS)


@dataclass(frozen=True)
class MergeVerifyResult:
    """Whether the combined tree cleared the queue, and if not, how to report it.

    ``action`` mirrors ``MergeAction``: ``held`` for a queue that could not
    decide (busy, unconfigured, unrunnable — re-evaluated every pass), ``skip``
    for a decided refusal the review stage now owns (a recorded round, or a head
    that moved out from under the verification).
    """

    ok: bool
    action: Literal["held", "skip"] = "held"
    reason: str = ""
    #: The base commit and candidate tree this passing result verified.
    base_sha: str = ""
    tree_sha: str = ""
    #: Acceptance-contract row ids and versions the verifier ran. ``None``
    #: means this verifier does not run acceptance contracts.
    contracts: tuple[tuple[int, int], ...] | None = None


VERIFIED = MergeVerifyResult(True)


def acceptance_contract_versions(
    contracts: Sequence[AcceptanceContractRow | None],
) -> tuple[tuple[int, int], ...]:
    """Bind each present acceptance contract by durable row id and version."""
    return tuple((row.id, row.version) for row in contracts if row is not None)


def acceptance_contract_change(
    verified: tuple[tuple[int, int], ...],
    current: tuple[tuple[int, int], ...],
) -> str | None:
    """Describe changed contract identities, or None when they still match."""
    if current == verified:
        return None

    def describe(rows: tuple[tuple[int, int], ...]) -> str:
        return ", ".join(f"id {row_id} v{version}" for row_id, version in rows) or (
            "none"
        )

    return f"verified {describe(verified)}; current {describe(current)}"


class MergeVerifier(Protocol):
    """The merge pass's seam onto this module (None disables the queue).

    A context manager, NOT a plain call: the queue lock must still be held while
    the caller performs the merge. The merge belongs INSIDE the ``with`` body.
    """

    def __call__(
        self, *, item_id: str, pr_number: int, head_oid: str, branch: str
    ) -> AbstractContextManager[MergeVerifyResult]: ...


def merge_queue_lock_path(config: DispatchConfig) -> Path:
    """The REPO-WIDE merge-queue lock path.

    Not per epic, unlike ``_epic_lock_path``: two epics tick concurrently on
    purpose, but they merge into the same base branch, so their verifications
    must queue behind one another or each verifies a tree the other invalidates.
    """
    base = (
        Path(config.epic.lock_path)
        if config.epic.lock_path
        else Path(config.logging.dir).resolve() / "epic-driver.lock"
    )
    return base.with_name(MERGE_QUEUE_LOCK_NAME)


@dataclass(frozen=True)
class QueueLease:
    """Whether the queue lock is ours, and if not, the refusal to report."""

    acquired: bool
    reason: str = ""


#: The errnos a non-blocking ``flock`` denial uses for "held by someone else".
#: POSIX specifies EWOULDBLOCK; EACCES is the documented alternative spelling.
_CONTENTION_ERRNOS = frozenset({errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES})


def _denied_lease(lock_path: Path, exc: OSError) -> QueueLease:
    """Classify a denied ``flock``: contention, or a lock that cannot be used."""
    if exc.errno in _CONTENTION_ERRNOS:
        _logger.warning("merge queue: %s is held elsewhere: %s", lock_path, exc)
        return QueueLease(False, f"{MERGE_QUEUE_BUSY}: {lock_path} is held")
    _logger.error(
        "merge queue: %s cannot be locked at all — no candidate can be verified "
        "until an operator fixes it: %s",
        lock_path,
        exc,
    )
    return QueueLease(False, f"{MERGE_QUEUE_LOCK_UNUSABLE}: {lock_path}: {exc}")


def _take_queue_lock(handle: IO[str], lock_path: Path) -> QueueLease:
    """Take the queue lock for this process, or classify why we could not."""
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        return _denied_lease(lock_path, exc)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return QueueLease(True)


@contextmanager
def merge_queue_lock(lock_path: Path) -> Iterator[QueueLease]:
    """Non-blocking ``flock`` over the queue. Yields a classified refusal or ours.

    Deliberately NOT :func:`kew.graph.driver.lock.single_driver_lock`: that lock
    reclaims a holder whose heartbeat is older than ``HEARTBEAT_STALE_SECONDS``
    (300s), and one combined-tree verification can legitimately run longer than
    that — the steal would put two verifications, and then two merges, on the
    same base at once.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle: IO[str] = open(lock_path, "a+", encoding="utf-8")  # noqa: SIM115
    try:
        lease = _take_queue_lock(handle, lock_path)
        if not lease.acquired:
            yield lease
            return
        try:
            yield lease
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextmanager
def keep_driver_lock_alive(keepalive: Callable[[], None] | None) -> Iterator[None]:
    """Beat *keepalive* every ``MERGE_VERIFY_HEARTBEAT_SECONDS`` for the body."""
    if keepalive is None:
        yield
        return
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(MERGE_VERIFY_HEARTBEAT_SECONDS):
            keepalive()

    thread = threading.Thread(
        target=_beat, name="kew-merge-queue-heartbeat", daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=MERGE_VERIFY_HEARTBEAT_SECONDS)


def merge_queue_verifier(
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    repo: str,
    base: str,
    repo_root: Path,
    keepalive: Callable[[], None] | None = None,
) -> MergeVerifier:
    """Bind the queue to one epic's tick, as the merge pass's verifier seam.

    *keepalive* refreshes the epic driver's lock heartbeat; see
    :func:`keep_driver_lock_alive`. None (the default) leaves the tick's own
    tick-end refresh as the only one, which is correct only for a caller that
    holds no heartbeat-reclaimable lock.
    """

    @contextmanager
    def _verify(
        *, item_id: str, pr_number: int, head_oid: str, branch: str
    ) -> Iterator[MergeVerifyResult]:
        with verify_combined_tree(
            config,
            store,
            epic_ref=epic_ref,
            repo=repo,
            base=base,
            repo_root=repo_root,
            item_id=item_id,
            pr_number=pr_number,
            head_oid=head_oid,
            branch=branch,
            keepalive=keepalive,
        ) as result:
            yield result

    return _verify


@contextmanager
def verify_combined_tree(
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    repo: str,
    base: str,
    repo_root: Path,
    item_id: str,
    pr_number: int,
    head_oid: str,
    branch: str,
    keepalive: Callable[[], None] | None = None,
) -> Iterator[MergeVerifyResult]:
    """Verify ``base`` merged into ``head_oid``, holding the queue lock for the body.

    A context manager because the lock must outlive the verdict: the caller
    merges inside the body, and only releasing the lock after that merge keeps
    the next verification — this driver's or another epic driver's — on a base
    that already contains it. A verdict reached before the lock (a standing
    refusal, a preflight refusal) is yielded without one.
    """
    standing = _standing_refusal(store, item_id=item_id, head_oid=head_oid)
    if standing is not None:
        yield standing
        return
    command = config.commands.verify_loop.strip()
    preflight = _preflight(config, item_id=item_id, command=command)
    if preflight.refusal is not None:
        yield preflight.refusal
        return
    assert preflight.admission is not None
    lock_path = merge_queue_lock_path(config)
    with merge_queue_lock(lock_path) as lease:
        if not lease.acquired:
            _logger.warning(
                "merge queue: %s is not merged on this tick — %s",
                item_id,
                lease.reason,
            )
            yield MergeVerifyResult(False, "held", lease.reason)
            return
        with keep_driver_lock_alive(keepalive):
            # The heartbeat covers the merge too: it is the same blocked tick.
            yield _verify_locked(
                config,
                store,
                epic_ref=epic_ref,
                repo=repo,
                base=base,
                repo_root=repo_root,
                item_id=item_id,
                pr_number=pr_number,
                head_oid=head_oid,
                branch=branch,
                command=command,
                admission=preflight.admission,
            )


@dataclass(frozen=True)
class _Preflight:
    """Either the posture the verify command may run under, or the refusal."""

    admission: HostVerificationAdmission | None = None
    refusal: MergeVerifyResult | None = None


def _preflight(config: DispatchConfig, *, item_id: str, command: str) -> _Preflight:
    """Refuse before any clone: nothing to run, or no authority to run it.

    The image is the one mapped for this epic's runner, falling back to the
    stock image runner when ``[agent] runner`` is unset — verification needs no
    runner credentials, only the project's toolchain, and an unset runner must
    not be a reason to reach for the host instead.
    """
    if not command:
        # Unreachable through a loaded config (the model validator refuses the
        # combination), so this is the guard for a hand-built one.
        _logger.error(
            "merge queue: %s is not merged — no verify command is configured; "
            "set commands.verify_loop",
            item_id,
        )
        return _Preflight(
            refusal=MergeVerifyResult(
                False,
                "held",
                f"{MERGE_VERIFY_UNCONFIGURED}: set commands.verify_loop",
            )
        )
    admission = resolve_command_verification_admission(
        config.sandbox, runner=config.agent.runner or DEFAULT_IMAGE_RUNNER
    )
    if admission.refusal is not None:
        _logger.error(
            "merge queue: %s is not merged — the verify command has no admitted "
            "posture to run the agent-written combined tree under: %s",
            item_id,
            admission.refusal,
        )
        return _Preflight(
            refusal=MergeVerifyResult(
                False, "held", f"{MERGE_VERIFY_UNCONTAINED}: {admission.refusal}"
            )
        )
    return _Preflight(admission=admission)


def _standing_refusal(
    store: RunStore, *, item_id: str, head_oid: str
) -> MergeVerifyResult | None:
    """The refusal this queue already recorded against this exact head, if any."""
    latest = store.latest_review_round(item_id)
    if (
        latest is None
        or latest.head_sha != head_oid
        or latest.verdict != _VERDICT_NEEDS_CHANGES
        or latest.review_mode != MERGE_VERIFY_REVIEW_MODE
    ):
        return None
    _logger.warning(
        "merge queue: %s still carries the round %d merge-verify failure against "
        "head %s — not re-verifying and not merging",
        item_id,
        latest.round,
        head_oid[:12],
    )
    return MergeVerifyResult(
        False,
        "skip",
        f"{MERGE_VERIFY_FAILED}: round {latest.round} stands against this head",
    )


def _verify_locked(
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    repo: str,
    base: str,
    repo_root: Path,
    item_id: str,
    pr_number: int,
    head_oid: str,
    branch: str,
    command: str,
    admission: HostVerificationAdmission,
) -> MergeVerifyResult:
    """Materialize the combined tree, verify it, and always discard it."""
    try:
        checkout = materialize_review_checkout(
            pr_number=pr_number,
            branch_name=branch,
            config=config,
            expected_head_sha=head_oid,
            store=store,
        )
    except ReviewCheckoutError as exc:
        return _refused_checkout(exc, item_id=item_id)
    try:
        return _verify_in_tree(
            checkout.path,
            config,
            store,
            epic_ref=epic_ref,
            repo=repo,
            base=base,
            repo_root=repo_root,
            item_id=item_id,
            pr_number=pr_number,
            head_oid=head_oid,
            command=command,
            admission=admission,
        )
    finally:
        discard_checkout(checkout.path)
        checkout.release()


def _refused_checkout(exc: ReviewCheckoutError, *, item_id: str) -> MergeVerifyResult:
    """Report a checkout the queue could not materialize as what it actually is."""
    if exc.classification == HEAD_MISMATCH:
        _logger.warning(
            "merge queue: %s head moved before the verification tree was cut — "
            "not merging: %s",
            item_id,
            exc,
        )
        return MergeVerifyResult(False, "skip", MERGE_VERIFY_HEAD_MOVED)
    _logger.error(
        "merge queue: %s is not merged — no verification tree (%s): %s",
        item_id,
        exc.classification,
        exc,
    )
    return MergeVerifyResult(
        False, "held", f"{MERGE_VERIFY_CHECKOUT_REFUSED}: {exc.classification}"
    )


@dataclass(frozen=True)
class _BaseIntegration:
    """Outcome of merging the fetched base into the head."""

    conflicted: tuple[str, ...] = ()
    error: str | None = None


def _fetch_base(worktree: Path, *, base: str, repo_root: Path) -> str | None:
    """Fetch the REAL upstream ``base`` and return the OID it now points at.

    None means the fetch or the read failed; the caller withholds the merge,
    because a combined tree with no base OID is a tree bound to nothing.
    """
    try:
        fetch_ref(worktree, base, repo_root=repo_root)
        return _fetched_base_sha(worktree, base)
    except Exception as exc:  # noqa: BLE001 — classified by the caller, never a green
        _logger.error("merge queue: cannot read %s in the scratch clone: %s", base, exc)
        return None


def _integrate_base(worktree: Path, *, base: str) -> _BaseIntegration:
    """Merge the already-fetched ``origin/<base>`` into the checked-out head.

    ``strategy="merge"`` is fixed rather than read from ``[resolve]``: the queue
    verifies the tree a squash-merge onto the current base produces, and a rebase
    would verify a rewritten head instead.
    """
    try:
        conflict = integrate_base_branch(
            worktree_dir=worktree, base_branch=base, strategy="merge"
        )
    except BaseIntegrationError as exc:
        return _BaseIntegration(error=str(exc))
    return _BaseIntegration(
        conflicted=tuple(conflict.conflicted_files) if conflict is not None else ()
    )


def _changed_paths(worktree: Path, *, base_sha: str, head_oid: str) -> list[str] | None:
    """The PR's own files: ``git diff --name-only <base>...<head>``.

    None means git could not answer, and an unread diff is never an empty one.
    """
    try:
        result = run(
            [
                "git",
                "-C",
                str(worktree),
                "diff",
                "--no-renames",
                "--ignore-submodules=none",
                "--name-only",
                "-z",
                f"{base_sha}...{head_oid}",
                "--",
            ],
            check=False,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        _logger.error("merge queue: git diff could not run: %s", exc)
        return None
    if result.returncode != 0:
        _logger.error(
            "merge queue: git diff exited %s: %s",
            result.returncode,
            (result.stderr or result.stdout or "").strip(),
        )
        return None
    return sorted(path for path in (result.stdout or "").split("\0") if path)


def _matches_gate_path(path: str, pattern: str) -> bool:
    """Whether one changed path is one of the configured gate definitions."""
    if pattern.endswith("/"):
        pattern = f"{pattern}**"
    try:
        return PurePosixPath(path).full_match(pattern)
    except ValueError:
        _logger.error("merge queue: ignoring unusable merge_gate_paths %r", pattern)
        return False


def touched_gate_paths(
    paths: Sequence[str], patterns: Sequence[str]
) -> tuple[str, ...]:
    """The changed paths that DEFINE the gates."""
    return tuple(
        path
        for path in paths
        if any(_matches_gate_path(path, pattern) for pattern in patterns)
    )


def _named_paths(paths: tuple[str, ...]) -> str:
    """Name the touched gate paths, bounded."""
    named = ", ".join(paths[:MAX_NAMED_PATHS])
    extra = len(paths) - MAX_NAMED_PATHS
    return f"{named} (+{extra} more)" if extra > 0 else named


def _hold_merge_gate(
    store: RunStore, provider: str, *, epic_ref: str, item_id: str, reason: str
) -> None:
    """Persist the gate hold, never over an honored hold we do not own."""
    existing = next(
        (h.reason for h in store.list_epic_holds(epic_ref) if h.item_id == item_id),
        None,
    )
    if (
        existing is not None
        and not existing.startswith(MERGE_GATE_TOUCHED_HOLD_PREFIX)
        and holds_node_out_of_frontier(existing)
    ):
        _logger.info(
            "epic %s: not replacing hold %r with %s — the node is already held "
            "for a reason this pass does not own",
            item_id,
            existing,
            MERGE_GATE_TOUCHED,
        )
        return
    if provider == "github":
        store.hold_epic_node(epic_ref, item_id, reason)
    else:
        store.hold_epic_node_item(epic_ref, item_id, reason)


def _unreleased(
    store: RunStore,
    *,
    epic_ref: str,
    item_id: str,
    head_oid: str,
    named: Sequence[str],
) -> tuple[str, ...]:
    """The risks in *named* no ``kew epic unhold`` of *head_oid* released."""
    receipt = store.get_meta(merge_gate_ack_key(epic_ref, item_id))
    if merge_gate_reviewed_head(receipt) != head_oid:
        return tuple(named)
    released = merge_gate_parts(receipt)
    return tuple(part for part in named if not _released_part(part, released))


def _released_part(part: str, released: Sequence[str]) -> bool:
    """Whether one named risk is among the *released* parts of a receipt."""
    if part in released:
        return True
    for kind in (MERGE_GATE_INTEGRITY_PART, MERGE_GATE_UNCHECKED_PART):
        if part.startswith(kind):
            wanted = set(part[len(kind) :].split(", "))
            return any(
                was.startswith(kind) and wanted <= set(was[len(kind) :].split(", "))
                for was in released
            )
    return False


def _gate_paths_named(paths: Sequence[str], config: DispatchConfig) -> str | None:
    """The gate definitions a PR's net *paths* edit, named; None for none."""
    patterns = config.epic.merge_gate_paths
    if not patterns:
        return None
    touched = touched_gate_paths(paths, patterns)
    return _named_paths(touched) if touched else None


def _stored_verdict(
    store: RunStore, item_id: str, head_oid: str, *, accepted: bool = False
) -> dict[str, Any] | None:
    """The verdict this head was reviewed with, as stored.

    The latest round on *head_oid* when it is READY — or, with *accepted*, a
    NEEDS_CHANGES whose residuals the stop rule accepted on both of its records,
    the other round a merge path merges on. ``{}`` when the
    head has no such round with a sidecar; None when it has one kew cannot
    stand behind — unreadable, or no longer matching the digest the round
    recorded — so each rule decides how such a verdict fails closed.
    """
    latest = store.latest_review_round(item_id)
    if latest is None or latest.head_sha != head_oid or not latest.sidecar_path:
        return {}
    if latest.verdict != _VERDICT_READY and not (
        accepted and acceptance_on_record(store, item_id, latest)
    ):
        return {}
    try:
        data = Path(latest.sidecar_path).read_bytes()
        parsed = json.loads(data)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        _logger.warning(
            "merge queue: %s round %d verdict unreadable, so it answers nothing: %s",
            item_id,
            latest.round,
            exc,
        )
        return None
    if hashlib.sha256(data).hexdigest() != latest.sidecar_digest:
        _logger.warning(
            "merge queue: %s round %d verdict no longer matches its digest, so "
            "it answers nothing",
            item_id,
            latest.round,
        )
        return None
    return parsed if isinstance(parsed, dict) else None


def _verdict_answers(store: RunStore, item_id: str, head_oid: str) -> dict[str, Any]:
    """The READY verdict this head was reviewed with, as stored; ``{}`` if none."""
    return _stored_verdict(store, item_id, head_oid) or {}


def _integrity_named(
    report: TestIntegrityReport, store: RunStore, *, item_id: str, head_oid: str
) -> str | None:
    """The test-integrity flags its READY verdict did not answer, named."""
    open_flags = unanswered_test_flags(
        _verdict_answers(store, item_id, head_oid), report.flags
    )
    if not open_flags:
        return None
    return MERGE_GATE_INTEGRITY_PART + ", ".join(open_flags)


#: The ``not_checked`` kinds the merge path treats on their own: a
#: browser check a later verify of the head can record, and the full suite a
#: ``kew verify`` merge gate runs itself. Every other kind waits for a person.
UNCHECKED_BROWSER = "browser"
UNCHECKED_FULL_SUITE = "full_suite"
_UNCHECKED_OTHER = "other"


def unchecked_kinds(answers: Mapping[str, Any]) -> tuple[str, ...]:
    """The kinds a stored verdict's ``not_checked`` names, sorted, once each.

    Read off the raw sidecar, never a re-parsed verdict: every re-parser runs
    without the coverage contract and leaves ``not_checked`` empty.
    """
    raw = answers.get("not_checked")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        return (_UNCHECKED_OTHER,)
    kinds: set[str] = set()
    for entry in raw:
        kind = entry.get("kind") if isinstance(entry, dict) else None
        named = kind.strip().lower() if isinstance(kind, str) else ""
        kinds.add(named if named in NOT_CHECKED_KINDS else _UNCHECKED_OTHER)
    return tuple(sorted(kinds))


def review_unchecked_kinds(
    store: RunStore, item_id: str, head_oid: str
) -> tuple[str, ...]:
    """The :func:`unchecked_kinds` of the round *head_oid* merges on, as stored:
    its latest READY, or the accepted NEEDS_CHANGES every merge path takes as
    READY.
    """
    stored = _stored_verdict(store, item_id, head_oid, accepted=True)
    return (_UNCHECKED_OTHER,) if stored is None else unchecked_kinds(stored)


def ran_a_browser_module(payload: Mapping[str, Any]) -> bool:
    """Whether a verify that ran ``ui-check`` ran any module of it: its
    ``ui_check_modules`` is ``None`` (or absent) for every module, else the
    list a scoped run ran."""
    modules = payload.get("ui_check_modules")
    if modules is None:
        return True
    return isinstance(modules, list) and len(modules) > 0


def browser_checked(store: RunStore, head: str) -> bool:
    """Whether a passing ``kew verify`` that ran the UI check verified *head*:
    the head itself, or a merge whose ``ref_parents`` carry it (the drive's
    combined tree of main merged into the head, an operator's merge)."""
    for event in store.list_audit_events(limit=500, event=VERIFY_EVENT):
        payload = event.payload or {}
        parents = payload.get("ref_parents")
        verified = payload.get("ref_sha") == head or (
            isinstance(parents, list) and head in parents
        )
        if (
            verified
            and payload.get("ui_check") is True
            and payload.get("outcome") == "passed"
            and ran_a_browser_module(payload)
        ):
            return True
    return False


@dataclass(frozen=True)
class UnrunChecks:
    """What a head's reviewed verdict could not check, as a merge path acts on it."""

    #: The kinds only a person can stand behind, sorted: held, and released by
    #: the head's ``kew epic unhold`` receipt.
    person: tuple[str, ...] = ()
    #: A browser check a later ``kew verify`` of the head can still record.
    browser_wait: bool = False


def unrun_checks(
    store: RunStore,
    *,
    item_id: str,
    head_oid: str,
    verify_gate: bool,
    ui_checkable: bool,
) -> UnrunChecks:
    """Sort what the merged-on verdict of *head_oid* could not check.

    *verify_gate* says the path's own merge gate runs the full suite — the epic
    queue's ``[commands] verify_loop``, or a ``kew verify`` its caller forces
    full for a head that names one, whatever ``[verify] suite`` says — so a
    ``full_suite`` entry adds nothing there; where it does not, the full suite
    is as unrun as Docker. A browser check waits for a passing browser-checked
    verify of the head — but only while *ui_checkable*, a ui-check verify of the
    head's diff answering every browser check it needs
    (:func:`verify_answers_browser`): for any other diff no verify record
    answers it, so the browser check is a person's.
    """
    kinds = [
        kind
        for kind in review_unchecked_kinds(store, item_id, head_oid)
        if not (kind == UNCHECKED_FULL_SUITE and verify_gate)
    ]
    person = [kind for kind in kinds if kind != UNCHECKED_BROWSER]
    if UNCHECKED_BROWSER not in kinds:
        return UnrunChecks(person=tuple(sorted(person)))
    if not ui_checkable:
        # No verify record answers it, however the UI check went.
        return UnrunChecks(person=tuple(sorted([*person, UNCHECKED_BROWSER])))
    return UnrunChecks(
        person=tuple(sorted(person)),
        browser_wait=not browser_checked(store, head_oid),
    )


def _merge_gate_refusal(
    store: RunStore,
    provider: str,
    *,
    epic_ref: str,
    item_id: str,
    head_oid: str,
    named: Sequence[str],
    browser_wait: bool,
) -> MergeVerifyResult | None:
    """Hold *head_oid* for every risk in *named* at once, or wait for a browser
    check of it; None when nothing is left to answer.
    """
    if named:
        what = MERGE_GATE_PARTS_SEP.join(named)
        new = _unreleased(
            store, epic_ref=epic_ref, item_id=item_id, head_oid=head_oid, named=named
        )
        if not new:
            _logger.info(
                "merge queue: %s carries %s, and a human released that exact "
                "head with `kew epic unhold` — verifying it",
                item_id,
                what,
            )
        else:
            reason = merge_gate_hold_reason(head_oid, what)
            _logger.error(
                "merge queue: %s is HELD — %s (not released for this head: %s); "
                "a human reads the diff, runs what the review could not, and "
                "`kew epic unhold`s it",
                item_id,
                what,
                MERGE_GATE_PARTS_SEP.join(new),
            )
            _hold_merge_gate(
                store, provider, epic_ref=epic_ref, item_id=item_id, reason=reason
            )
            return MergeVerifyResult(False, "held", reason)
    if not browser_wait:
        return None
    _logger.warning(
        "merge queue: %s waits — its READY verdict could not run the browser "
        "check, and no passing browser-checked verify of %s is on record",
        item_id,
        head_oid[:12],
    )
    return MergeVerifyResult(False, "skip", MERGE_VERIFY_BROWSER_UNCHECKED)


def merge_gate_refusal(
    paths: Sequence[str] | None,
    integrity_root: Path,
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    item_id: str,
    base_sha: str,
    head_oid: str,
) -> MergeVerifyResult | None:
    """Refuse a head the queue's verify cannot prove, before it runs.

    *paths* is the PR's net diff against *base_sha* (None: git could not read
    it, and an unread diff is never an empty one); *integrity_root* is a
    checkout holding both commits, which the test-integrity report reads.
    """
    report = (
        None
        if paths is None
        else read_integrity_report(integrity_root, base_sha, head_oid)
    )
    if paths is None or report is None:
        span = f"{base_sha[:12]}...{head_oid[:12]}"
        return MergeVerifyResult(
            False, "held", f"{MERGE_VERIFY_DIFF_UNREADABLE}: cannot read {span}"
        )
    unrun = unrun_checks(
        store,
        item_id=item_id,
        head_oid=head_oid,
        verify_gate=True,
        ui_checkable=verify_answers_browser(paths),
    )
    named = [
        what
        for what in (
            _gate_paths_named(paths, config),
            _integrity_named(report, store, item_id=item_id, head_oid=head_oid),
            (
                MERGE_GATE_UNCHECKED_PART + ", ".join(unrun.person)
                if unrun.person
                else None
            ),
        )
        if what is not None
    ]
    return _merge_gate_refusal(
        store,
        provider_from_config(config),
        epic_ref=epic_ref,
        item_id=item_id,
        head_oid=head_oid,
        named=named,
        browser_wait=unrun.browser_wait,
    )


def _unchecked_refusal(
    store: RunStore,
    *,
    provider: str,
    epic_ref: str,
    item_id: str,
    head_oid: str,
    verify_gate: bool = True,
    ui_checkable: bool,
) -> MergeVerifyResult | None:
    """:func:`_merge_gate_refusal` of the unrun checks alone, for a path that
    reads no diff of its own (the merge with no queue)."""
    unrun = unrun_checks(
        store,
        item_id=item_id,
        head_oid=head_oid,
        verify_gate=verify_gate,
        ui_checkable=ui_checkable,
    )
    return _merge_gate_refusal(
        store,
        provider,
        epic_ref=epic_ref,
        item_id=item_id,
        head_oid=head_oid,
        named=(
            [MERGE_GATE_UNCHECKED_PART + ", ".join(unrun.person)]
            if unrun.person
            else []
        ),
        browser_wait=unrun.browser_wait,
    )


@dataclass(frozen=True)
class _CombinedTree:
    """A tree ready to verify, or the refusal that stopped it being built."""

    base_sha: str = ""
    refusal: MergeVerifyResult | None = None


def _prepare_combined_tree(
    worktree: Path,
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    repo: str,
    base: str,
    repo_root: Path,
    item_id: str,
    pr_number: int,
    head_oid: str,
    posture: str | None,
) -> _CombinedTree:
    """Bind a base OID, check the gate definitions, then merge the base in.

    *posture* is the admission the verify command WOULD have run under.
    """
    base_sha = _fetch_base(worktree, base=base, repo_root=repo_root)
    if base_sha is None:
        return _CombinedTree(
            refusal=MergeVerifyResult(
                False, "held", f"{MERGE_VERIFY_BASE_UNREADABLE}: {base}"
            )
        )
    gate_refusal = merge_gate_refusal(
        _changed_paths(worktree, base_sha=base_sha, head_oid=head_oid),
        worktree,
        config,
        store,
        epic_ref=epic_ref,
        item_id=item_id,
        base_sha=base_sha,
        head_oid=head_oid,
    )
    if gate_refusal is not None:
        return _CombinedTree(refusal=gate_refusal)
    integration = _integrate_base(worktree, base=base)
    if integration.error is not None:
        _logger.error(
            "merge queue: %s is not merged — the base integration could not run: %s",
            item_id,
            integration.error,
        )
        return _CombinedTree(
            refusal=MergeVerifyResult(
                False, "held", f"{MERGE_VERIFY_BASE_UNMERGEABLE}: {integration.error}"
            )
        )
    if integration.conflicted:
        files = ", ".join(integration.conflicted)
        return _CombinedTree(
            refusal=_failed(
                store,
                config,
                epic_ref=epic_ref,
                repo=repo,
                base=base,
                base_sha=base_sha,
                item_id=item_id,
                pr_number=pr_number,
                head_oid=head_oid,
                command=f"git merge origin/{base}",
                gate=f"merge with {base}",
                evidence=f"conflicted files: {files}",
                posture=posture,
            )
        )
    return _CombinedTree(base_sha=base_sha)


def _uncontained_gates(config: DispatchConfig) -> tuple[str, ...]:
    """Gates the operator declares the contained verification cannot run."""
    return tuple(config.epic.merge_queue_uncontained_gates)


def _executed_command(command: str, gates: Sequence[str]) -> str:
    """The verify command with the declared-unrunnable gates named in its env.

    ``shlex.quote`` keeps a gate name a value and never a second command. The
    clean command is what gets reported and attested; this string only ever runs.
    """
    if not gates:
        return command
    value = shlex.quote(",".join(gates))
    return f"{UNCONTAINED_GATES_ENV}={value}; export {UNCONTAINED_GATES_ENV}; {command}"


def _run_verify(
    worktree: Path,
    config: DispatchConfig,
    *,
    command: str,
    admission: HostVerificationAdmission,
) -> ConditionResult:
    """Run the verify command over the combined tree under *admission*."""
    return CommandCondition(
        _executed_command(command, _uncontained_gates(config)),
        timeout=MERGE_VERIFY_TIMEOUT_SECONDS,
        needs_writes=config.commands.verify_loop_needs_writes,
    ).check_admitted_directory(worktree, admission)


def _base_binding_refusal(
    worktree: Path,
    *,
    base: str,
    base_sha: str,
    repo_root: Path,
    item_id: str,
) -> MergeVerifyResult | None:
    """Refuse ANY verdict whose base moved while the verification was running."""
    current = _fetch_base(worktree, base=base, repo_root=repo_root)
    if current is None:
        return MergeVerifyResult(
            False, "held", f"{MERGE_VERIFY_BASE_UNREADABLE}: {base}"
        )
    if current == base_sha:
        return None
    _logger.warning(
        "merge queue: %s verified against %s at %s but it moved to %s — not "
        "merging; the next tick verifies the new combined tree",
        item_id,
        base,
        base_sha[:12],
        current[:12],
    )
    return MergeVerifyResult(False, "skip", MERGE_VERIFY_BASE_MOVED)


def _candidate_tree_sha(worktree: Path) -> tuple[str | None, str | None]:
    """The candidate's tree id, or the process failure detail."""
    result = run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD^{tree}"],
        check=False,
    )
    tree_sha = (result.stdout or "").strip().lower()
    if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        return tree_sha, None
    detail = (result.stderr or result.stdout or "").strip() or "no tree id"
    return None, detail


def _verify_in_tree(
    worktree: Path,
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    repo: str,
    base: str,
    repo_root: Path,
    item_id: str,
    pr_number: int,
    head_oid: str,
    command: str,
    admission: HostVerificationAdmission,
) -> MergeVerifyResult:
    """Build the combined tree, verify it, and report the outcome."""
    prepared = _prepare_combined_tree(
        worktree,
        config,
        store,
        epic_ref=epic_ref,
        repo=repo,
        base=base,
        repo_root=repo_root,
        item_id=item_id,
        pr_number=pr_number,
        head_oid=head_oid,
        posture=admission.posture,
    )
    if prepared.refusal is not None:
        return prepared.refusal

    result = _run_verify(worktree, config, command=command, admission=admission)
    if result.timed_out or result.unrunnable:
        reason = MERGE_VERIFY_TIMEOUT if result.timed_out else MERGE_VERIFY_UNRUNNABLE
        _logger.error(
            "merge queue: %s is not merged — the verify command did not complete: %s",
            item_id,
            result.evidence,
        )
        return MergeVerifyResult(False, "held", f"{reason}: {result.evidence}")
    moved = _base_binding_refusal(
        worktree,
        base=base,
        base_sha=prepared.base_sha,
        repo_root=repo_root,
        item_id=item_id,
    )
    if moved is not None:
        return moved
    if not result.met:
        return _failed(
            store,
            config,
            epic_ref=epic_ref,
            repo=repo,
            base=base,
            base_sha=prepared.base_sha,
            item_id=item_id,
            pr_number=pr_number,
            head_oid=head_oid,
            command=command,
            gate=command,
            evidence=result.evidence,
            posture=admission.posture,
        )

    tree_sha, tree_error = _candidate_tree_sha(worktree)
    if tree_sha is None:
        return MergeVerifyResult(
            False,
            "held",
            f"{MERGE_VERIFY_UNRUNNABLE}: verified candidate tree unreadable: "
            f"{tree_error}",
        )

    _attest(
        store,
        repo=repo,
        item_id=item_id,
        payload={
            "result": "pass",
            "base": base,
            "base_sha": prepared.base_sha,
            "tree_sha": tree_sha,
            "sha": head_oid,
            "pr": pr_number,
            "command": command,
            "posture": admission.posture,
            **_unproven_payload(config),
        },
    )
    _logger.info(
        "merge queue: %s verified against %s at %s with `%s` (%s) — merging",
        item_id,
        base,
        prepared.base_sha[:12],
        command,
        admission.posture,
    )
    return MergeVerifyResult(True, base_sha=prepared.base_sha, tree_sha=tree_sha)


def _unproven_payload(config: DispatchConfig) -> dict[str, Any]:
    """What this verification did NOT prove, on the record with the green."""
    gates = _uncontained_gates(config)
    if not gates:
        return {}
    return {"skipped_gates": list(gates), "skipped_reason": UNCONTAINED_GATES_REASON}


def _failed(
    store: RunStore,
    config: DispatchConfig,
    *,
    epic_ref: str,
    repo: str,
    base: str,
    base_sha: str,
    item_id: str,
    pr_number: int,
    head_oid: str,
    command: str,
    gate: str,
    evidence: str,
    posture: str | None,
) -> MergeVerifyResult:
    """Send the failure back to the item as a round the driver can remediate."""
    sidecar = merge_verify_failure_sidecar(
        Path(config.logging.dir).resolve(),
        f"merge-verify-{item_id.replace('/', '-')}-{head_oid[:12]}",
        base=base,
        head_sha=head_oid,
        command=command,
        evidence=evidence,
    )
    store.record_review_round(
        epic_ref,
        item_id,
        head_sha=head_oid,
        verdict=_VERDICT_NEEDS_CHANGES,
        sidecar_digest=sidecar.digest,
        sidecar_path=str(sidecar.stored_path),
        review_mode=MERGE_VERIFY_REVIEW_MODE,
    )
    _attest(
        store,
        repo=repo,
        item_id=item_id,
        payload={
            "result": "fail",
            "base": base,
            "base_sha": base_sha,
            "sha": head_oid,
            "pr": pr_number,
            "command": command,
            "gate": gate,
            "posture": posture,
            "sidecar_digest": sidecar.digest,
            **_unproven_payload(config),
        },
    )
    _logger.error(
        "merge queue: %s NOT merged — the combined tree (%s + %s) fails %s: %s",
        item_id,
        base,
        head_oid[:12],
        gate,
        evidence,
    )
    return MergeVerifyResult(False, "skip", f"{MERGE_VERIFY_FAILED}: {gate}")


def _attest(
    store: RunStore, *, repo: str, item_id: str, payload: dict[str, Any]
) -> None:
    """Record one queue decision. Facts ride in ``payload`` (never new columns).

    A non-numeric tracker item attests under the chained 0 sentinel and stays
    addressable by ``item_id``.
    """
    emit(
        store,
        "merge_verify",
        actor=Actor("policy", "epic-driver"),
        issue_num=int(item_id) if GITHUB_ID_RE.fullmatch(item_id) else 0,
        item_id=item_id,
        repo=repo,
        payload=payload,
    )
