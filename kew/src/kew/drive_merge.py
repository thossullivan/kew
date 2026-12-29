"""The operator-signed standing merge rule, and ``kew drive``'s merge executor.

``[drive.merge]`` names what the drive may merge without a person: a READY PR
whose NET paths avoid every gate class (:data:`GATE_CLASSES`) and every
protected publication class
(:func:`kew.publication_filter.protected_path_reason`), and that is not a UI
change unless a browser check of its own head is on record. Everything else is
left where it already is, and the drive records why it declined
(``drive_merge_declined``, once per head).

**The signature.** The rule names its signer, the operator's GitHub login. A
new or changed rule is signed — recorded on the chain under the login ``gh``
runs as — only when that login is the signer of record (the rule's own
``signer`` for a first rule, the previous rule's signer for an edit, so a
signer can hand over but nobody else can take over).

**The merge.** One at a time, and never two verifications at once: each runs
under the repo-wide merge-queue lock (:func:`merge_queue_lock`) that ``kew epic
merge`` and the driver's own queue take, held until the merge has landed.
Under ``[drive.merge] gate = "verify"`` both CI gates are skipped.

**The mutation report** is off the merge's critical path: the
gating ``kew verify`` reports ``mutation=deferred``, and each merge queues a
report job for the commit it verified, against the main it was verified on.

**A verify host that cannot be reached** (an expired cloud login, an instance
gone) pauses merges and nothing else. The suite runs on the
operator machine instead only when ``[drive.merge] local_fallback`` says so.

TRUST BOUNDARY: the rule is operator config; its authority is the signer's
login, read from the forge, never a label or anything an agent can write.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from kew.audit import Actor, emit
from kew.charter import CharterParseError, evaluate_charter
from kew.config import DispatchConfig, DriveMergeConfig, EpicConfig, ProofGateConfig
from kew.govern_review import CouldNotReview, ReviewRequest, review_range
from kew.graph.driver import pre_review_gate
from kew.graph.driver.base_integration import DIRTY_MERGE_STATE
from kew.graph.driver.excluded_conflict import (
    excluded_by_rule,
    excluded_epics,
    hold_conflict,
    release_conflict,
)
from kew.graph.driver.facts import GitHubFactsReader, RunFn
from kew.graph.driver.merge_queue import (
    MERGE_VERIFY_BASE_MOVED,
    MERGE_VERIFY_BASE_UNMERGEABLE,
    MERGE_VERIFY_BASE_UNREADABLE,
    MERGE_VERIFY_FAILED,
    MERGE_VERIFY_HEAD_MOVED,
    MERGE_VERIFY_LEASE_BUSY,
    MERGE_VERIFY_UNRUNNABLE,
    UNCHECKED_BROWSER,
    UNCHECKED_FULL_SUITE,
    MergeVerifyResult,
    acceptance_contract_versions,
    browser_checked,
    merge_queue_lock,
    merge_queue_lock_path,
    review_unchecked_kinds,
    touched_gate_paths,
)
from kew.graph.driver.operator_merge import OperatorMergeRefused, operator_merge
from kew.hosts import HostError, provider_named
from kew.ids import GITHUB_ID_RE
from kew.item_plan import recorded_item_charter
from kew.merge_verify import (
    MUTATION_EVENT,
    VERIFY_EVENT,
    VerifyLeaseRefused,
    VerifyRefused,
    mutation_comment,
    run_mutation_report,
    run_verify,
    verify_answers_browser,
)
from kew.notifier import NotificationEvent, build_notifier
from kew.outcomes import ForgeIdentity, observe_forge_identity
from kew.proof_gate import evaluate_proof_gate_bytes
from kew.publication_filter import protected_path_reason
from kew.run_store import RunStore
from kew.run_store_acceptance import AcceptanceContractRow
from kew.security_gate import compute_git_tree_sha256
from kew.standing_merge import (
    PROOFS_MISSING,
    VERDICT_NOT_READY,
    StandingMergeDecision,
    evaluate_standing_merge,
    proof_names_for_verdict,
    record_standing_merge_decision,
)
from kew.subprocess_utils import run as _default_run
from kew.worktree import checkout_object_env

_logger = logging.getLogger(__name__)

RULE_SIGNED_EVENT = "drive_merge_rule_signed"
HOST_UNREACHABLE_EVENT = "drive_verify_host_unreachable"
DECLINED_EVENT = "drive_merge_declined"
REPORT_QUEUED_EVENT = "mutation_report_queued"
REPORT_DROPPED_EVENT = "mutation_report_dropped"
MERGE_TRIGGER = "drive"

RULE_VERSION = 2

GATE_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("workflows", (".github/workflows/", ".github/actions/")),
    ("scripts", ("scripts/", "**/scripts/**")),
    ("docker", ("docker/", "**/docker/**", "**/Dockerfile*", "**/*.dockerfile")),
    ("docker", ("**/docker-compose*", "**/compose.y*ml", "**/.dockerignore")),
    ("provisioning", ("**/provision/**", "**/provisioning*")),
    ("lockfiles", ("**/uv.lock", "**/*.lock", "**/package-lock.json")),
    ("lockfiles", ("**/pnpm-lock.yaml", "**/npm-shrinkwrap.json")),
    ("pyproject", ("**/pyproject.toml",)),
    ("conftest", ("**/conftest.py",)),
    ("kew.toml", ("**/kew.toml",)),
    ("frontend/scripts", ("frontend/scripts/",)),
    (
        "gate definitions",
        tuple(EpicConfig.model_fields["merge_gate_paths"].default),
    ),
)

DECLINED = "drive-merge-declined"

_VERDICT_READY = "READY"
_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z")

_BASE_REF = "refs/kew/drive-merge/base"
_HEAD_REF = "refs/kew/drive-merge/head"
_UI_DECLINE = "is a UI change"
_VERIFY_RUNS_UNCHECKED = frozenset({UNCHECKED_BROWSER, UNCHECKED_FULL_SUITE})


def rule_fingerprint(rule: DriveMergeConfig) -> str:
    """The rule as signed: every field that changes what the drive merges."""
    body = {
        "version": RULE_VERSION,
        "signer": rule.signer.lower(),
        "ui_paths": sorted(rule.ui_paths),
        "gate_classes": [[name, list(globs)] for name, globs in GATE_CLASSES],
    }
    if rule.local_fallback:
        body["local_fallback"] = True
    if rule.exclude_epics:
        body["exclude_epics"] = excluded_epics(rule)
    if rule.gate != "github":
        body["gate"] = rule.gate
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class SignedRule:
    signer: str
    fingerprint: str
    signed_now: bool = False


@dataclass(frozen=True)
class RuleRefused:
    detail: str


def _last_signed(store: RunStore) -> tuple[str, str] | None:
    """The ``(signer, fingerprint)`` of the rule last signed on the chain."""
    events = store.list_audit_events(limit=1, event=RULE_SIGNED_EVENT)
    if not events or not events[0].payload:
        return None
    payload = events[0].payload
    return str(payload.get("signer") or ""), str(payload.get("fingerprint") or "")


def authorize_rule(
    store: RunStore,
    rule: DriveMergeConfig,
    identity: Callable[[], ForgeIdentity] = observe_forge_identity,
) -> SignedRule | RuleRefused:
    """The rule's signature, signing a new or changed rule when the login
    ``gh`` runs as is the signer of record; a refusal otherwise."""
    fingerprint = rule_fingerprint(rule)
    last = _last_signed(store)
    if last is not None and last[1] == fingerprint:
        return SignedRule(signer=last[0], fingerprint=fingerprint)
    required = rule.signer if last is None else last[0]
    changed = "is new" if last is None else "changed since it was last signed"
    who = identity()
    if not who.available:
        return RuleRefused(
            f"the standing merge rule {changed}, and the login that would sign "
            f"it could not be read ({who.detail}); nothing merges until it can"
        )
    if who.login.lower() != required.lower():
        return RuleRefused(
            f"the standing merge rule {changed} under {who.login}, but only "
            f"{required} may sign it; nothing merges until {required} runs the "
            "drive or the rule is put back"
        )
    emit(
        store,
        RULE_SIGNED_EVENT,
        actor=Actor(type="human", id=who.login),
        payload={
            "signer": rule.signer,
            "signed_by": who.login,
            "fingerprint": fingerprint,
            "previous_signer": None if last is None else last[0],
            "previous_fingerprint": None if last is None else last[1],
            "version": RULE_VERSION,
            "ui_paths": sorted(rule.ui_paths),
            "gate_classes": sorted({name for name, _ in GATE_CLASSES}),
            "exclude_epics": excluded_epics(rule),
            "gate": rule.gate,
        },
        strict=True,
    )
    return SignedRule(signer=rule.signer, fingerprint=fingerprint, signed_now=True)


def decline_reason(
    paths: Sequence[str],
    *,
    ui_paths: Sequence[str],
    browser_checked: bool,
    gate_paths: Sequence[str] = (),
    unchecked: Sequence[str] = (),
) -> str | None:
    """Why the rule does not cover a PR with these net *paths*, or None.

    *gate_paths* is the configured ``[epic] merge_gate_paths``: it can only add
    to :data:`GATE_CLASSES`. *unchecked* is the ``not_checked`` kinds of the
    head's READY.
    """
    for name, globs in (*GATE_CLASSES, ("gate definitions", tuple(gate_paths))):
        touched = touched_gate_paths(paths, globs)
        if touched:
            return f"touches the {name} gate class ({_named(touched)})"
    protected = [(p, r) for p in paths if (r := protected_path_reason(p))]
    if protected:
        path, reason = protected[0]
        return f"touches a protected publication path ({path}: {reason})"
    return _unchecked_decline(
        paths, ui_paths=ui_paths, browser_checked=browser_checked, unchecked=unchecked
    )


def _unchecked_decline(
    paths: Sequence[str],
    *,
    ui_paths: Sequence[str],
    browser_checked: bool,
    unchecked: Sequence[str],
) -> str | None:
    """The declines a check nobody has run yet answers: a person's, or a
    browser check's — the UI paths' and the READY's own alike."""
    person = {k for k in unchecked if k not in _VERIFY_RUNS_UNCHECKED}
    if UNCHECKED_BROWSER in unchecked and not verify_answers_browser(paths):
        person.add(UNCHECKED_BROWSER)
    if person:
        return (
            "its READY review could not run the "
            f"{', '.join(sorted(person))} checks; a person merges"
        )
    if browser_checked:
        return None
    ui = touched_gate_paths(paths, ui_paths)
    if ui:
        return _ui_decline(_named(ui))
    if UNCHECKED_BROWSER in unchecked:
        return _ui_decline("its READY review could not run the browser check")
    return None


def _ui_decline(what: str) -> str:
    """The decline a later browser check of the head lifts (`_settled_decline`)."""
    return (
        f"{_UI_DECLINE} ({what}) with no browser check of its head on "
        "record — a passing `kew verify` of that head that ran the UI check"
    )


_RETRIED_EXCLUSION_FAILURES = (
    OSError,
    RuntimeError,
    ValueError,
    subprocess.SubprocessError,
    sqlite3.Error,
)


def excluded_reason(epic: str, rule: DriveMergeConfig) -> str | None:
    """Why the rule leaves every PR of *epic* to a person, or None."""
    if excluded_by_rule(epic, rule):
        return (
            f"epic {epic} is excluded from the standing merge rule "
            "([drive.merge] exclude_epics); a person merges it"
        )
    return None


def _named(paths: Sequence[str]) -> str:
    shown = ", ".join(paths[:3])
    return shown if len(paths) <= 3 else f"{shown} and {len(paths) - 3} more"


@dataclass(frozen=True)
class Candidate:
    epic: str
    item_id: str
    head: str


_FINISHED = frozenset({"done", "cancelled"})


def _finished_nodes(store: RunStore, epic: str) -> tuple[set[str], datetime] | None:
    """The ids the epic's latest journaled tick shows finished, and when it
    ran; None when the epic never ticked or the tick time does not parse."""
    tick = store.latest_epic_tick(epic)
    if tick is None:
        return None
    try:
        at = _aware(datetime.fromisoformat(tick.tick_ts))
    except (TypeError, ValueError):
        _logger.warning(
            "kew drive: epic %s tick time %r does not parse; finished nodes "
            "stay merge candidates this round",
            epic,
            tick.tick_ts,
        )
        return None
    nodes = tick.snapshot.get("nodes") if isinstance(tick.snapshot, dict) else None
    finished = {
        str(node.get("id"))
        for node in nodes or ()
        if isinstance(node, dict) and node.get("status") in _FINISHED
    }
    return finished, at


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def ready_candidates(store: RunStore, epic: str) -> list[Candidate]:
    """The epic's nodes whose latest review round is READY, with its head.

    A node the epic's latest tick shows finished (done, cancelled) is skipped.
    A READY round recorded AFTER that tick is never hidden by it (a tie fails
    open).
    """
    finished = _finished_nodes(store, epic)
    seen: dict[str, None] = {}
    for review in store.list_review_rounds_for_epic(epic):
        seen.setdefault(review.item_id)
    found = []
    for item_id in seen:
        latest = store.latest_review_round(item_id)
        if latest is None or latest.verdict != _VERDICT_READY:
            continue
        if (
            finished is not None
            and item_id in finished[0]
            and _aware(latest.recorded_at) < finished[1]
        ):
            continue
        found.append(Candidate(epic, item_id, latest.head_sha.lower()))
    return found


def probe_verify_host(config: DispatchConfig) -> str | None:
    """Why ``[verify] host`` cannot be reached right now — naming the fix — or
    None when it answers. Starts, claims and ships nothing."""
    try:
        provider = provider_named(config, config.verify.host)
    except HostError as exc:
        return str(exc)
    try:
        provider.probe()
    except HostError as exc:
        fix = provider.unreachable_fix
        return f"{exc}; {fix}" if fix else str(exc)
    return None


class _GitError(RuntimeError):
    pass


def _static_settled(store: RunStore, item_id: str, head: str) -> bool:
    """A settled static check counts only when the skip record rules out a skip."""
    if pre_review_gate.STATIC_HALF not in pre_review_gate.settled_halves(
        store, item_id, head
    ):
        return False
    raw = store.get_meta("pre_review_gate_skipped:" + item_id)
    if not raw:
        return True
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        _logger.warning(
            "kew drive: unreadable pre-review gate skip record for %s: %s",
            item_id,
            exc,
        )
        return False
    if not isinstance(record, dict) or record.get("head") != head:
        return False
    skips = record.get("skips")
    return isinstance(skips, dict) and {"static", "contained", "gate"}.isdisjoint(skips)


def _verified_head(payload: dict[str, Any], head: str) -> bool:
    parents = payload.get("ref_parents")
    return payload.get("outcome") == "passed" and (
        payload.get("ref_sha") == head
        or (isinstance(parents, list) and head in parents)
    )


def _merge_verified_static(payload: dict[str, Any], head: str) -> bool:
    skipped = payload.get("skipped_gates") or ()
    return (
        payload.get("result") == "pass"
        and payload.get("sha") == head
        and isinstance(skipped, (list, tuple))
        and "static" not in skipped
    )


def _static_verified(store: RunStore, head: str) -> bool:
    return any(
        _verified_head(event.payload or {}, head)
        for event in store.list_audit_events(limit=500, event=VERIFY_EVENT)
    ) or any(
        _merge_verified_static(event.payload or {}, head)
        for event in store.list_audit_events(limit=500, event="merge_verify")
    )


def _review_attested(store: RunStore, item_id: str, head: str) -> bool:
    latest = store.latest_review_round(item_id)
    if (
        latest is None
        or latest.verdict != _VERDICT_READY
        or latest.head_sha.lower() != head
    ):
        return False
    if not latest.sidecar_path:
        return True
    try:
        raw = Path(latest.sidecar_path).read_bytes()
        return hashlib.sha256(raw).hexdigest() == latest.sidecar_digest and isinstance(
            json.loads(raw), dict
        )
    except (OSError, ValueError, RecursionError) as exc:
        _logger.warning(
            "kew drive: unreadable review sidecar for %s at %s: %s",
            item_id,
            head[:12],
            exc,
        )
        return False


def _receipt_proofs(
    tree: Path, head: str, proof_cfg: ProofGateConfig
) -> tuple[str, ...]:
    """Use the pre-review gate's bounded Git blob read and isolated artifact index."""
    _, raw = pre_review_gate._committed_receipt_bytes(
        tree, head, proof_cfg.receipt_path
    )
    if not raw:
        return ()
    expected_tree = None
    if proof_cfg.require_tree_match:
        expected_tree = compute_git_tree_sha256(
            tree,
            commit=head,
            exclude_paths=(proof_cfg.receipt_path,),
            env=checkout_object_env(),
        )
    with ExitStack() as stack:
        artifacts_root = None
        if proof_cfg.require_artifacts_present:
            artifacts_root = pre_review_gate._proof_artifacts_root(
                tree, head, pre_review_gate._Dirs(stack)
            )
        verdict = evaluate_proof_gate_bytes(
            raw,
            proof_cfg,
            expected_tree_sha256=expected_tree,
            artifacts_root=artifacts_root,
        )
    return proof_names_for_verdict(verdict)


def _attested_proofs(
    config: DispatchConfig,
    store: RunStore,
    *,
    tree: Path,
    item_id: str,
    head_oid: str,
    held_out_verified: bool = False,
) -> tuple[str, ...]:
    """Collect host evidence for the reviewed head and the combined verification."""
    head = head_oid.lower()
    proofs = []
    if _static_settled(store, item_id, head) or _static_verified(store, head):
        proofs.append("static")
    if _review_attested(store, item_id, head):
        proofs.append("adversarial_review")
    if browser_checked(store, head):
        proofs.append("behavioral_ui")
    if held_out_verified is True:
        proofs.append("held_out_base")
    proof_cfg = config.verify.proof_gate
    if proof_cfg is not None:
        try:
            proofs.extend(_receipt_proofs(tree, head, proof_cfg))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            _logger.warning("Cannot verify proof receipt for %s: %s", head, exc)
    return tuple(dict.fromkeys(proofs))


def _blocking_proofs(
    missing: tuple[str, ...], *, held_out_verified: bool
) -> tuple[str, ...]:
    """Only combined verification can supply the held-out proof."""
    if held_out_verified:
        return missing
    return tuple(proof for proof in missing if proof != "held_out_base")


@dataclass
class _CombinedVerify:
    """The verifier :func:`operator_merge` runs inside: serial, fresh, current.

    ``declined`` carries the rule's refusal out to the executor, which records
    it; every other refusal is retried next round.
    """

    rule: DriveMergeConfig
    run: RunFn
    verify: Callable[..., Any]
    host: str | None = None
    probe: Callable[[DispatchConfig], str | None] = probe_verify_host
    declined: str | None = None
    paths: tuple[str, ...] = ()
    failed_on: str | None = None
    pr_body: str | None = None
    contract: AcceptanceContractRow | None = None
    verified: tuple[str, str] | None = None
    pr: int | None = None
    force_full: bool = False
    pr_url: str | None = None
    standing_decision: StandingMergeDecision | None = None
    awaiting_browser_proof: bool = False

    def _git(self, *args: str, cwd: Path, strip: bool = True) -> str:
        result = self.run(["git", "-C", str(cwd), *args], check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise _GitError(f"git {args[0]} exited {result.returncode}: {detail}")
        out = result.stdout or ""
        return out.strip() if strip else out

    def _remote_base(self, repo_root: Path, base: str) -> str:
        out = self._git("ls-remote", "origin", f"refs/heads/{base}", cwd=repo_root)
        sha = out.split()[0] if out else ""
        if not _SHA_RE.match(sha):
            raise _GitError(f"origin has no {base} branch to read")
        return sha.lower()

    @contextmanager
    def __call__(
        self, config: DispatchConfig, store: RunStore, **kw: Any
    ) -> Iterator[MergeVerifyResult]:
        with merge_queue_lock(merge_queue_lock_path(config)) as lease:
            if not lease.acquired:
                yield MergeVerifyResult(False, "held", lease.reason)
                return
            with tempfile.TemporaryDirectory(prefix="kew-drive-merge-") as scratch:
                tree = Path(scratch) / "tree"
                try:
                    yield self._verify(config, store, tree=tree, **kw)
                finally:
                    self._drop_tree(kw["repo_root"], tree)

    def _drop_tree(self, repo_root: Path, tree: Path) -> None:
        if not tree.exists():
            return
        try:
            self._git("worktree", "remove", "--force", str(tree), cwd=repo_root)
        except _GitError as exc:
            _logger.warning("kew drive: could not remove %s: %s", tree, exc)

    def _verify(
        self,
        config: DispatchConfig,
        store: RunStore,
        *,
        tree: Path,
        repo_root: Path,
        base: str,
        item_id: str,
        pr_number: int,
        head_oid: str,
        **_: Any,
    ) -> MergeVerifyResult:
        try:
            base_sha, merged, candidate_tree = self._combine(
                repo_root, tree, base, pr_number, head_oid
            )
        except _MoveError as exc:
            return MergeVerifyResult(False, "skip", f"{exc.reason}: {exc}")
        except _GitError as exc:
            return MergeVerifyResult(False, "held", f"{MERGE_VERIFY_UNRUNNABLE}: {exc}")
        unchecked = review_unchecked_kinds(store, item_id, head_oid)
        self.force_full = UNCHECKED_FULL_SUITE in unchecked
        check_policy = partial(
            self._check_policy, config, store, tree, base_sha, head_oid, item_id
        )
        refusal = check_policy(held_out_verified=False)
        if refusal is not None:
            return refusal
        legacy_decline = decline_reason(
            self.paths,
            ui_paths=self.rule.ui_paths,
            browser_checked=browser_checked(store, head_oid),
            gate_paths=config.epic.merge_gate_paths,
            unchecked=unchecked,
        )
        if legacy_decline is not None:
            return self._decline(legacy_decline)
        result = self._run_verify(
            config, store, repo_root, base, base_sha, merged, candidate_tree
        )
        if not result.ok:
            return result
        return check_policy(held_out_verified=True) or result

    def _decline(self, reason: str) -> MergeVerifyResult:
        self.declined = reason
        return MergeVerifyResult(False, "held", f"{DECLINED}: {reason}")

    def _check_policy(
        self,
        config: DispatchConfig,
        store: RunStore,
        tree: Path,
        base_sha: str,
        head_oid: str,
        item_id: str,
        *,
        held_out_verified: bool,
    ) -> MergeVerifyResult | None:
        """Defer only the combined verification proof until verification succeeds."""
        try:
            charter = recorded_item_charter(store, item_id)
        except CharterParseError as exc:
            return self._decline(f"cannot read item charter: {exc}")
        policy = config.policy.enforce or config.policy.standing_rule_auto_merge
        if charter is None and not policy:
            return None
        proofs = _attested_proofs(
            config,
            store,
            tree=tree,
            item_id=item_id,
            head_oid=head_oid,
            held_out_verified=held_out_verified,
        )
        request = ReviewRequest(
            repo_dir=tree,
            config=config,
            base=base_sha,
            head=head_oid,
            item_id=item_id,
            pr_url=self.pr_url,
            satisfied=proofs,
            charter=charter,
            shadow=False,
        )
        refusal = self._check_charter(request, held_out_verified=held_out_verified)
        if not policy or (refusal is not None and not self.awaiting_browser_proof):
            return refusal
        return (
            self._check_standing(
                store, item_id, request, held_out_verified=held_out_verified
            )
            or refusal
        )

    def _check_charter(
        self, request: ReviewRequest, *, held_out_verified: bool
    ) -> MergeVerifyResult | None:
        """Require the recorded limits and fresh proof attestations on this head."""
        charter = request.charter
        if charter is None:
            return None
        try:
            report = review_range(request)
        except CouldNotReview as exc:
            return self._decline(f"charter review failed: {exc}")
        verdict = evaluate_charter(
            charter,
            report.touched_paths,
            report.tier,
            satisfied_proofs=request.satisfied,
        )
        missing = _blocking_proofs(
            verdict.missing_proofs, held_out_verified=held_out_verified
        )
        details = []
        if verdict.out_of_scope_paths:
            details.append(f"out of scope: {_named(verdict.out_of_scope_paths)}")
        if verdict.tier_exceeded:
            details.append(f"tier {report.tier} exceeds {charter.max_risk_tier}")
        if missing:
            self.awaiting_browser_proof = (
                not held_out_verified and not details and missing == ("behavioral_ui",)
            )
            details.append(f"missing proofs: {', '.join(missing)}")
        if details:
            return self._decline("charter: " + " — ".join(details))
        return None

    def _check_standing(
        self,
        store: RunStore,
        item_id: str,
        request: ReviewRequest,
        *,
        held_out_verified: bool,
    ) -> MergeVerifyResult | None:
        try:
            decision = evaluate_standing_merge(
                request.repo_dir,
                request.base,
                request.head,
                request.config,
                satisfied_proofs=request.satisfied,
                ci_passed=True,
                item_id=item_id,
                pr_url=self.pr_url,
            )
        except CouldNotReview as exc:
            self.awaiting_browser_proof = False
            return self._decline(f"policy review failed: {exc}")
        if decision.eligible:
            if held_out_verified:
                self.standing_decision = decision
            return None
        return self._policy_refusal(
            store, item_id, decision, held_out_verified=held_out_verified
        )

    def _policy_refusal(
        self,
        store: RunStore,
        item_id: str,
        decision: StandingMergeDecision,
        *,
        held_out_verified: bool,
    ) -> MergeVerifyResult | None:
        """Allow verification to resolve a refusal only for the held-out proof."""
        missing = _blocking_proofs(
            decision.missing_proofs, held_out_verified=held_out_verified
        )
        blocking = set(decision.reasons) - {PROOFS_MISSING, VERDICT_NOT_READY}
        if not (held_out_verified or blocking or missing):
            return None
        self.awaiting_browser_proof = not blocking and missing == ("behavioral_ui",)
        record_standing_merge_decision(
            store, decision, item_id=item_id, pr_url=self.pr_url, merged=False
        )
        details = [f"policy tier {decision.tier}: {', '.join(decision.reasons)}"]
        if missing:
            details.append(f"missing proofs: {', '.join(missing)}")
        if decision.integrity_flags:
            details.append(f"integrity flags: {', '.join(decision.integrity_flags)}")
        return self._decline(" — ".join(details))

    def _combine(
        self, repo_root: Path, tree: Path, base: str, pr_number: int, head: str
    ) -> tuple[str, str, str]:
        """Merge the fetched main into the PR head in *tree*; read net paths."""
        self._git(
            "fetch",
            "--no-tags",
            "origin",
            f"+refs/heads/{base}:{_BASE_REF}",
            f"+refs/pull/{pr_number}/head:{_HEAD_REF}",
            cwd=repo_root,
        )
        base_sha = self._git("rev-parse", f"{_BASE_REF}^{{commit}}", cwd=repo_root)
        fetched = self._git("rev-parse", f"{_HEAD_REF}^{{commit}}", cwd=repo_root)
        if fetched.lower() != head:
            raise _MoveError(
                MERGE_VERIFY_HEAD_MOVED,
                f"PR #{pr_number} is at {fetched[:12]}, not {head[:12]}",
            )
        self._git("worktree", "add", "--detach", str(tree), head, cwd=repo_root)
        names = self._git(
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            f"{base_sha}...{head}",
            cwd=tree,
            strip=False,
        )
        self.paths = tuple(sorted(p for p in names.split("\0") if p))
        identity = ("-c", "user.name=kew", "-c", "user.email=kew@invalid.local")
        try:
            self._git(*identity, "merge", "--no-ff", "--no-edit", base_sha, cwd=tree)
        except _GitError as exc:
            raise _MoveError(MERGE_VERIFY_BASE_UNMERGEABLE, str(exc)) from exc
        return (
            base_sha.lower(),
            self._git("rev-parse", "HEAD", cwd=tree),
            self._git("rev-parse", "HEAD^{tree}", cwd=tree).lower(),
        )

    def _host_went_away(self, config: DispatchConfig) -> bool:
        """Whether the host the verify ran on cannot be reached now."""
        if self.host is not None:
            return False
        return self.probe(config) is not None

    def _run_verify(
        self,
        config: DispatchConfig,
        store: RunStore,
        repo_root: Path,
        base: str,
        base_sha: str,
        merged: str,
        candidate_tree: str,
    ) -> MergeVerifyResult:
        where: dict[str, Any] = {} if self.host is None else {"host": self.host}
        if self.contract is not None:
            where["contract"] = self.contract
        if self.force_full:
            where["force_full"] = True
        try:
            _candidate, result = self.verify(
                config,
                store=store,
                ref=merged,
                repo_root=repo_root,
                pr_body=self.pr_body,
                base_sha=base_sha,
                pr=self.pr,
                **where,
            )
        except VerifyLeaseRefused as exc:
            return MergeVerifyResult(False, "held", f"{MERGE_VERIFY_LEASE_BUSY}: {exc}")
        except VerifyRefused as exc:
            return MergeVerifyResult(False, "held", f"{MERGE_VERIFY_UNRUNNABLE}: {exc}")
        refused = self._verdict_refusal(config, result, base_sha)
        if refused is not None:
            return refused
        self.verified = (base_sha, merged)
        return self._base_still_current(repo_root, base, base_sha, candidate_tree)

    def _verdict_refusal(
        self, config: DispatchConfig, result: Any, base_sha: str
    ) -> MergeVerifyResult | None:
        """Why ``kew verify``'s result does not let the merge go on, or None."""
        if result.outcome == "incomplete" and self._host_went_away(config):
            return MergeVerifyResult(
                False,
                "held",
                f"{MERGE_VERIFY_UNRUNNABLE}: kew verify reached no verdict on "
                f"{result.host} ({result.error or 'no exit code'})",
            )
        if result.outcome != "passed":
            self.failed_on = base_sha
            code = result.exit_code
            detail = result.error or (
                "no exit code" if code is None else f"exit {code}"
            )
            red = getattr(result, "main_red_refusal", None)
            if callable(red) and red():
                detail = f"{detail}; {red()}"
            return MergeVerifyResult(
                False,
                "held",
                f"{MERGE_VERIFY_FAILED}: kew verify {result.outcome}"
                f" on {result.host} ({detail})",
            )
        return None

    def _base_still_current(
        self, repo_root: Path, base: str, base_sha: str, candidate_tree: str
    ) -> MergeVerifyResult:
        """VERIFIED while main is still the one verified; else why not."""
        try:
            now = self._remote_base(repo_root, base)
        except _GitError as exc:
            return MergeVerifyResult(
                False, "held", f"{MERGE_VERIFY_BASE_UNREADABLE}: {exc}"
            )
        if now != base_sha:
            return MergeVerifyResult(
                False,
                "skip",
                f"{MERGE_VERIFY_BASE_MOVED}: {base} moved from {base_sha[:12]} to "
                f"{now[:12]} while the verification ran; retried next round",
            )
        return MergeVerifyResult(
            True,
            base_sha=base_sha,
            tree_sha=candidate_tree,
            contracts=acceptance_contract_versions((self.contract,)),
        )


class _MoveError(_GitError):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


@dataclass(frozen=True)
class PendingReport:
    """A merge whose mutation report has not run yet."""

    item_id: str
    pr_number: int
    base_sha: str
    merged_sha: str


_REPORT_WINDOW = 200


def _queued(event: Any) -> PendingReport | None:
    """The report a :data:`REPORT_QUEUED_EVENT` owes, or None if malformed."""
    payload = event.payload or {}
    pr, base_sha, merged_sha = (
        payload.get("pr"),
        payload.get("base_sha"),
        payload.get("ref_sha"),
    )
    if not isinstance(pr, int) or not isinstance(base_sha, str):
        return None
    if not isinstance(merged_sha, str) or not _SHA_RE.match(merged_sha):
        return None
    return PendingReport(event.item_id or "", pr, base_sha, merged_sha)


def pending_reports(store: RunStore) -> list[PendingReport]:
    """The queued mutation reports no event has answered yet, oldest first."""
    queued = store.list_audit_events(limit=_REPORT_WINDOW, event=REPORT_QUEUED_EVENT)
    if not queued:
        return []
    since = datetime.fromisoformat(min(event.timestamp for event in queued))
    answered = {
        (event.payload or {}).get("ref_sha")
        for name in (MUTATION_EVENT, REPORT_DROPPED_EVENT)
        for event in store.list_audit_events(limit=None, event=name, since=since)
    }
    pending: list[PendingReport] = []
    for event in reversed(queued):
        report = _queued(event)
        if report is None or report.merged_sha in answered:
            continue
        answered.add(report.merged_sha)
        pending.append(report)
    return pending


@dataclass
class DriveMerger:
    """Merge what the signed rule covers, one PR at a time, once per round."""

    config: DispatchConfig
    store: RunStore
    repo: str
    repo_root: Path
    reader: Callable[[], GitHubFactsReader]
    provider: str
    base: str = "main"
    identity: Callable[[], ForgeIdentity] = observe_forge_identity
    run: RunFn = _default_run
    verify: Callable[..., Any] = run_verify
    report: Callable[..., Any] = run_mutation_report
    say: Callable[[str], None] = _logger.info
    probe: Callable[[DispatchConfig], str | None] = probe_verify_host
    notify: Callable[[NotificationEvent], None] | None = None
    merged: list[Candidate] = field(default_factory=list)
    host_down: str | None = None
    _said: dict[str, str] = field(default_factory=dict)
    _declined: dict[str, str] = field(default_factory=dict)
    _excluded: dict[str, str] = field(default_factory=dict)
    _failed: dict[str, str] = field(default_factory=dict)

    def _report_once(self, key: str, message: str) -> None:
        """Say *message* the first time *key* reads it, so rounds stay quiet."""
        if self._said.get(key) != message:
            self._said[key] = message
            self.say(message)

    def __call__(self, epics: Sequence[str]) -> None:
        if not self.config.drive.merge.enabled:
            return
        self._merge_pass(epics)
        self._run_reports()

    def _merge_pass(self, epics: Sequence[str]) -> None:
        rule = self.config.drive.merge
        signed = authorize_rule(self.store, rule, self.identity)
        if isinstance(signed, RuleRefused):
            self._report_once("rule", f"kew drive: merging nothing — {signed.detail}.")
            return
        if signed.signed_now:
            self.say(f"kew drive: standing merge rule signed by {signed.signer}.")
        candidates = [c for epic in epics for c in ready_candidates(self.store, epic)]
        if not candidates:
            return
        reader = self.reader()
        eligible = self._eligible(signed, candidates, reader)
        if not eligible:
            return
        host = self._verify_host()
        if host is None:
            return
        for candidate in eligible:
            self._attempt(signed, candidate, reader, host)

    def _eligible(
        self,
        signed: SignedRule,
        candidates: Sequence[Candidate],
        reader: GitHubFactsReader,
    ) -> list[Candidate]:
        """The candidates the rule may merge; an excluded epic's are declined
        here, before any git fetch or verify."""
        eligible = []
        for candidate in candidates:
            reason = excluded_reason(candidate.epic, self.config.drive.merge)
            if reason is None:
                eligible.append(candidate)
            else:
                self._exclude(signed, candidate, reader, reason)
        return eligible

    def _exclude(
        self,
        signed: SignedRule,
        candidate: Candidate,
        reader: GitHubFactsReader,
        reason: str,
    ) -> None:
        """Decline an excluded epic's PR once per head, with *reason*."""
        key = f"{candidate.item_id}@{candidate.head}"
        facts_key: Any = (
            int(candidate.item_id) if self.provider == "github" else candidate.item_id
        )
        try:
            pr_number = reader.issue_facts(facts_key).pr_number
            if pr_number is None:
                return
            self._read_conflict(candidate, pr_number)
            if self._excluded.get(key) == reason:
                return
            self._record_decline(
                signed, candidate, pr_number, reason, (), kind="excluded", strict=True
            )
        except _RETRIED_EXCLUSION_FAILURES as exc:
            self._report_once(
                key,
                f"kew drive: {candidate.item_id} is excluded; recording it "
                f"failed ({exc}); retried.",
            )
            return
        self._excluded[key] = reason
        self._report_once(key, f"kew drive: not merging {candidate.item_id}: {reason}.")

    def _read_conflict(self, candidate: Candidate, pr_number: int) -> None:
        """Hold an excluded epic's READY PR that stopped merging into the base.

        Nothing here merges.
        """
        pr = self._mergeability(pr_number)
        if pr is None:
            return
        key = f"{candidate.item_id}@{candidate.head}:conflict"
        mergeable = str(pr.get("mergeable") or "").upper()
        state = str(pr.get("mergeStateStatus") or "").upper()
        if mergeable == "CONFLICTING" or state == DIRTY_MERGE_STATE:
            if str(pr.get("headRefOid") or "").lower() == candidate.head:
                self._hold_conflict(candidate, pr_number, key)
        elif mergeable == "MERGEABLE" and release_conflict(
            self.store, candidate.epic, candidate.item_id
        ):
            self._said.pop(key, None)

    def _mergeability(self, pr_number: int) -> dict[str, Any] | None:
        """The PR's ``mergeable``, ``mergeStateStatus`` and head, or None."""
        result = self.run(
            ["gh", "pr", "view", str(pr_number), "--repo", self.repo]
            + ["--json", "mergeable,mergeStateStatus,headRefOid"],
            check=False,
        )
        try:
            pr = json.loads(result.stdout or "") if result.returncode == 0 else None
        except ValueError as exc:
            _logger.warning(
                "kew drive: PR #%s merge state is not JSON: %s", pr_number, exc
            )
            return None
        return pr if isinstance(pr, dict) else None

    def _hold_conflict(self, candidate: Candidate, pr_number: int, key: str) -> None:
        """Hold the node ``ci_pending:dirty`` (never over another writer's
        hold) and say once that its PR conflicts with the base."""
        if not hold_conflict(self.store, candidate.epic, candidate.item_id):
            return
        self._report_once(
            key,
            f"kew drive: {candidate.item_id}'s PR #{pr_number} conflicts with "
            f"{self.base} — not merge-ready; the epic's tick resolves it, and "
            "a person still merges it.",
        )

    def _verify_host(self) -> str | None:
        """The host this pass verifies on, or None while merges are paused."""
        host = self.config.verify.host
        down = self.probe(self.config)
        if down is None:
            if self.host_down is not None:
                self.host_down = None
                self.say(f"kew drive: verify host {host} answers again; merges resume.")
            return host
        if self.host_down is None:
            self._outage(host, down)
        self.host_down = down
        if self.config.drive.merge.local_fallback and host != "local":
            return "local"
        return None

    def _outage(self, host: str, detail: str) -> None:
        """Say once per outage that merges are paused, and how to resume them."""
        fallback = self.config.drive.merge.local_fallback and host != "local"
        paused = (
            "Merges verify on the operator machine instead (local_fallback)"
            if fallback
            else "Merges are paused — epics keep dispatching and reviewing — "
            "and resume on their own once the host answers"
        )
        message = (
            f"kew drive: verify host {host} cannot be reached ({detail}). {paused}."
        )
        self.say(message)
        emit(
            self.store,
            HOST_UNREACHABLE_EVENT,
            actor=Actor(type="policy", id="drive"),
            repo=self.repo,
            payload={"host": host, "detail": detail, "local_fallback": fallback},
        )
        notify = self.notify or build_notifier(self.config).notify
        try:
            notify(
                NotificationEvent(
                    event_type=HOST_UNREACHABLE_EVENT,
                    severity="warning",
                    message=message,
                    metadata={"host": host, "detail": detail},
                )
            )
        except (OSError, RuntimeError) as exc:
            _logger.warning("kew drive: outage notice not delivered: %s", exc)

    def _message(self, pr_number: int) -> tuple[str, str] | None:
        result = self.run(
            ["gh", "pr", "view", str(pr_number), "--repo", self.repo]
            + ["--json", "title,body"],
            check=False,
        )
        try:
            data = json.loads(result.stdout or "") if result.returncode == 0 else None
        except ValueError as exc:
            _logger.warning("kew drive: PR #%s view is not JSON: %s", pr_number, exc)
            data = None
        if not isinstance(data, dict) or not str(data.get("title") or "").strip():
            return None
        title = str(data["title"]).strip()
        return f"{title} (#{pr_number})", str(data.get("body") or "")

    def _settled_decline(self, key: str, head: str) -> bool:
        """A head the rule already declined, and still declines: its paths
        cannot change, so only a browser check recorded since can lift it."""
        reason = self._declined.get(key)
        if reason is None:
            return False
        return not (
            reason.startswith(_UI_DECLINE) and browser_checked(self.store, head)
        )

    def _failed_on_this_main(self, key: str, verifier: _CombinedVerify) -> bool:
        """A head whose verify failed on the main still current. A push (a new
        head) or a new main retries it."""
        failed = self._failed.get(key)
        if failed is None:
            return False
        try:
            return verifier._remote_base(self.repo_root, self.base) == failed
        except _GitError as exc:
            self._report_once(key, f"kew drive: cannot read {self.base}: {exc}")
            return True

    def _attempt(
        self,
        signed: SignedRule,
        candidate: Candidate,
        reader: GitHubFactsReader,
        host: str,
    ) -> None:
        key = f"{candidate.item_id}@{candidate.head}"
        verifier = _CombinedVerify(
            self.config.drive.merge,
            self.run,
            self.verify,
            host=None if host == self.config.verify.host else host,
            probe=self.probe,
        )
        if self._settled_decline(key, candidate.head):
            return
        if self._failed_on_this_main(key, verifier):
            return
        facts_key: Any = (
            int(candidate.item_id) if self.provider == "github" else candidate.item_id
        )
        facts = reader.issue_facts(facts_key)
        verifier.pr_url = facts.pr_url
        pr_number = facts.pr_number
        if pr_number is None:
            return
        message = self._message(pr_number)
        if message is None:
            self._report_once(
                key, f"kew drive: PR #{pr_number}: title unreadable; retried."
            )
            return
        verifier.pr_body = message[1]
        verifier.pr = pr_number
        verifier.contract = self.store.current_acceptance_contract(
            candidate.epic, candidate.item_id
        )
        try:
            outcome = operator_merge(
                self.config,
                self.store,
                epic_ref=candidate.epic,
                item_id=candidate.item_id,
                head=candidate.head,
                repo=self.repo,
                base=self.base,
                repo_root=self.repo_root,
                reader=reader,
                actor=Actor(type="policy", id=f"drive-merge-rule:{signed.signer}"),
                provider=self.provider,
                run=self.run,
                verify=verifier,
                message=message,
                trigger=MERGE_TRIGGER,
                require_merge_queue=False,
                checks=self.config.drive.merge.gate == "github",
            )
        except OperatorMergeRefused as exc:
            self._remember_refusal(key, signed, candidate, pr_number, verifier)
            self._report_once(key, f"kew drive: not merging {candidate.item_id}: {exc}")
            return
        if verifier.standing_decision is not None:
            record_standing_merge_decision(
                self.store,
                verifier.standing_decision,
                item_id=candidate.item_id,
                pr_url=verifier.pr_url,
                merged=True,
            )
        self.merged.append(candidate)
        self._queue_report(candidate, pr_number, verifier)
        self.say(
            f"kew drive: merged PR #{outcome.pr_number} for {candidate.item_id} "
            f"at {outcome.head[:12]} under {signed.signer}'s standing rule."
        )

    def _remember_refusal(
        self,
        key: str,
        signed: SignedRule,
        candidate: Candidate,
        pr_number: int,
        verifier: _CombinedVerify,
    ) -> None:
        if verifier.declined is not None:
            self._declined[key] = (
                _UI_DECLINE if verifier.awaiting_browser_proof else verifier.declined
            )
            self._record_decline(
                signed, candidate, pr_number, verifier.declined, verifier.paths
            )
        if verifier.failed_on is not None:
            self._failed[key] = verifier.failed_on

    def _record_decline(
        self,
        signed: SignedRule,
        candidate: Candidate,
        pr_number: int,
        reason: str,
        paths: Sequence[str],
        *,
        kind: str = "",
        strict: bool = False,
    ) -> None:
        emit(
            self.store,
            DECLINED_EVENT,
            actor=Actor(type="policy", id=f"drive-merge-rule:{signed.signer}"),
            issue_num=(
                int(candidate.item_id)
                if GITHUB_ID_RE.fullmatch(candidate.item_id)
                else 0
            ),
            item_id=candidate.item_id,
            repo=self.repo,
            payload={
                "epic": candidate.epic,
                "pr": pr_number,
                "sha": candidate.head,
                "reason": reason,
                "paths": list(paths[:50]),
                "rule": signed.fingerprint,
            },
            dedup_key=(
                f"{DECLINED_EVENT}:{candidate.item_id}:{candidate.head}"
                + (f":{kind}" if kind else "")
            ),
            strict=strict,
        )

    @property
    def reports(self) -> list[PendingReport]:
        """Merges whose mutation report is still to run, oldest first."""
        return pending_reports(self.store)

    def _report_queue(self) -> ReportQueue:
        return ReportQueue(
            self.config,
            self.store,
            repo=self.repo,
            repo_root=self.repo_root,
            report=self.report,
            run=self.run,
            say=self.say,
        )

    def _queue_report(
        self, candidate: Candidate, pr_number: int, verifier: _CombinedVerify
    ) -> None:
        """Queue the merged PR's mutation report, against what was verified."""
        from kew.merge_verify import uses_monorepo_verify

        if verifier.verified is None or not uses_monorepo_verify(
            self.config, self.repo_root
        ):
            return
        base_sha, merged_sha = verifier.verified
        self._report_queue().add(
            PendingReport(candidate.item_id, pr_number, base_sha, merged_sha)
        )

    def _run_reports(self) -> None:
        """Run the queued mutation reports unless the verify host is down."""
        if self.host_down is None:
            self._report_queue().run_owed()


@dataclass
class ReportQueue:
    """The post-merge mutation reports the store owes, and the job that runs them."""

    config: DispatchConfig
    store: RunStore
    repo: str
    repo_root: Path
    report: Callable[..., Any] = run_mutation_report
    run: RunFn = _default_run
    say: Callable[[str], None] = _logger.info

    def owed(self) -> list[PendingReport]:
        """Merges whose mutation report is still to run, oldest first."""
        return pending_reports(self.store)

    def add(self, pending: PendingReport) -> None:
        """Queue *pending*'s report: the store holds the queue."""
        from kew.merge_verify import uses_monorepo_verify

        if not uses_monorepo_verify(self.config, self.repo_root):
            return
        self._record(REPORT_QUEUED_EVENT, pending, strict=True)

    def _record(
        self, event: str, pending: PendingReport, *, strict: bool = False, **extra: Any
    ) -> None:
        """Record *event* for *pending*'s commit."""
        emit(
            self.store,
            event,
            actor=Actor(type="policy", id="drive"),
            item_id=pending.item_id or None,
            repo=self.repo,
            payload={
                "pr": pending.pr_number,
                "ref_sha": pending.merged_sha,
                "base_sha": pending.base_sha,
                **extra,
            },
            dedup_key=f"{event}:{pending.merged_sha}",
            strict=strict,
        )

    def run_owed(self) -> None:
        """Run the queued mutation reports, yielding to any gating verify."""
        ran: set[str] = set()
        while True:
            with merge_queue_lock(merge_queue_lock_path(self.config)) as lease:
                if not lease.acquired:
                    return
                if not self._run_next(ran):
                    return

    def _run_next(self, ran: set[str]) -> bool:
        """Run the oldest owed report; False when none is owed or it yields.

        *ran* is this pass's: a report whose answer the store failed to keep is
        not re-run until the next.
        """
        owed = (p for p in self.owed() if p.merged_sha not in ran)
        pending = next(owed, None)
        if pending is None:
            return False
        ran.add(pending.merged_sha)
        from kew.merge_verify import uses_monorepo_verify

        if not uses_monorepo_verify(self.config, self.repo_root):
            reason = (
                "custom verify commands configured"
                if self.config.verify.commands
                else "not a kew monorepo"
            )
            self._record(REPORT_DROPPED_EVENT, pending, reason=reason)
            return True
        try:
            report = self.report(
                self.config,
                store=self.store,
                merged_sha=pending.merged_sha,
                base_sha=pending.base_sha,
                pr_number=pending.pr_number,
                repo_root=self.repo_root,
            )
        except VerifyRefused as exc:
            self._record(REPORT_DROPPED_EVENT, pending, reason=str(exc))
            self.say(
                f"kew drive: mutation report for PR #{pending.pr_number} "
                f"could not run: {exc}"
            )
            return True
        if report is None:
            return False
        self._post(pending, report)
        return True

    def _post(self, pending: PendingReport, report: Any) -> None:
        """Post *report* to the merged PR's thread; it is already recorded."""
        result = self.run(
            ["gh", "pr", "comment", str(pending.pr_number), "--repo", self.repo]
            + ["--body", mutation_comment(pending.merged_sha, report)],
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            _logger.warning(
                "kew drive: mutation report not posted to PR #%s: %s",
                pending.pr_number,
                detail,
            )
