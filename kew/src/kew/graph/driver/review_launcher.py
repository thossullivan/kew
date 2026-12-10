"""The concrete production ``ReviewerLauncher`` — the container-backed,
NON-PUSHING reviewer of the adversarial-review stage.

Fail-closed, never a tick-crashing raise: any infrastructure failure (no sandbox
runtime, a launch/stream error) is logged loudly and yields the crash-path
sidecar (no verdict written).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from kew.budget import run_ceiling_usd, window_admission_gate
from kew.command_outcome import PR_HEAD_MOVED
from kew.credential_surface import exception_text
from kew.epic_holds import safe_hold_reason
from kew.graph.driver.base_integration import (
    BaseIntegrationContext,
    BaseIntegrationOutcome,
    BaseIntegrator,
)
from kew.graph.driver.overlay import admission_refused_hold_reason
from kew.ids import branch_slug, provider_from_config
from kew.model_eol_snapshot import check_lifecycle
from kew.openshell_launch import is_openshell
from kew.prompt_addendum import PROMPT_CONFIGURATION_REFUSAL
from kew.review_contract import (
    RATE_LIMITED_CATEGORY,
    STREAM_LAYER,
    CollectedSidecar,
    Finding,
    collect_stream_verdict,
    credential_refusal_sidecar,
    criteria_contract_in_force,
    infrastructure_failure_sidecar,
    parse_verdict_sidecar,
    stored_declared_tests,
)
from kew.review_dispatch import (
    ReviewerLaunchContext,
    ReviewerLauncher,
    reviewer_received_prompt,
)
from kew.review_outcome import ReviewOutcome
from kew.review_stream import (
    STREAM_VERDICT_RUNNERS,
    discard_capture,
    read_capture,
)
from kew.run_store import ADVERSARIAL_REVIEW_RUN_KIND, RunRecord
from kew.runners.registry import runner_required_credentials
from kew.sandbox import (
    DEFAULT_IMAGE_RUNNER,
    POSTURE_SANDBOXED,
    REFUSAL_IMAGE_UNMAPPED,
    REFUSAL_RUNTIME_UNAVAILABLE,
    RUNTIME_TIMEOUT,
    ContainedImageUnresolvedError,
    ContainerStartFailed,
    SandboxImageUnmapped,
    SandboxRuntimeUnavailable,
    attest_flow_posture,
    detect_runtime_cached,
    emit_resolved_posture,
    remove_prompt_handoff,
    require_certified_boundary,
    require_open_egress_acknowledgement,
    resolve_runner_image,
    write_prompt_handoff,
)
from kew.tracking import (
    CONTAINER_NEVER_STARTED_CATEGORIES,
    STREAM_SILENT_CATEGORY,
    DispatchResult,
)

if TYPE_CHECKING:
    from kew.command_outcome import CommandOutcome
    from kew.config import DispatchConfig
    from kew.graph.driver.review_stage import RemediationContext, Remediator
    from kew.run_store import RunStore
    from kew.worktree import ConflictInfo

_logger = logging.getLogger(__name__)

#: The governed resolve the merge-main step runs: ``kew.resolve.dispatch_resolve``
#: unless a caller hands another (keyword arguments ``pr_number``, ``config``,
#: ``store``, ``on_conflict`` and ``expected_head_sha``).
ResolveFn = Callable[..., "CommandOutcome"]


def review_runner(config: DispatchConfig) -> str:
    """The runner the reviewer actually runs as.

    The ``[review] runner`` pin when set, else the default image runner.
    """
    return config.review.runner or DEFAULT_IMAGE_RUNNER


def review_model(config: DispatchConfig) -> str:
    """The model the reviewer actually runs on.

    The ``[review] model`` pin when set, else ``[agent] model``, else nothing
    and the runner's own default.
    """
    return config.review.model or config.agent.model or ""


#: The flow name the reviewer's own posture records carry.
REVIEW_POSTURE_FLOW = "adversarial review"

#: Why an OpenShell reviewer launch was refused when the refusal came from the
#: launch layer rather than the egress gate (which carries its own token).
REFUSAL_OPENSHELL_REVIEW_UNLAUNCHABLE = "openshell-review-unlaunchable"


def _attest_review_refusal(
    store: RunStore,
    ctx: ReviewerLaunchContext,
    config: DispatchConfig,
    *,
    runner: str,
    reason: str,
) -> None:
    """Record a reviewer launch that resolved no container boundary at all."""
    emit_resolved_posture(
        store,
        runner=runner,
        config=config.sandbox,
        posture="refused",
        runtime=None,
        # No image either: a refusal that never resolved one must not name the
        # tag it would have resolved, and a refusal that did has already told
        # the operator which one in its own sentence.
        image=None,
        reason=reason,
        run_id=ctx.run_id,
        checkout_dir=None,
        repo=config.project.repo or None,
        issue_num=int(ctx.item_id) if ctx.item_id.isdigit() else None,
        item_id=ctx.item_id,
    )


def _review_egress_refusal(
    store: RunStore,
    ctx: ReviewerLaunchContext,
    config: DispatchConfig,
    *,
    runner: str,
    model: str,
    image: str,
) -> CollectedSidecar | None:
    """Refuse the reviewer on unacknowledged open egress.

    ``None`` admits the launch.
    """
    try:
        warning = require_open_egress_acknowledgement(
            config.sandbox,
            runner=runner,
            runtime=config.sandbox.runtime,
            image=image,
        )
    except SandboxRuntimeUnavailable as exc:
        _logger.error("review: %s (for %s)", exc, ctx.item_id)
        _attest_review_refusal(store, ctx, config, runner=runner, reason=exc.reason)
        _record_review_failure(
            store,
            ctx,
            config,
            model=model,
            runner=runner,
            error_category="sandbox_refused",
        )
        return infrastructure_failure_sidecar(
            ctx.log_dir,
            ctx.run_id,
            failure_layer="network",
            error_category="sandbox_refused",
            reason=str(exc),
        )
    if warning:
        _logger.warning("review: %s (for %s)", warning, ctx.item_id)
    return None


def _openshell_review_refusal(
    config: DispatchConfig, *, runner: str, store: RunStore
) -> tuple[str, str] | None:
    """Why this host cannot give the reviewer an OpenShell sandbox, or ``None``."""
    from kew.openshell_egress import REVIEW_FLOW
    from kew.openshell_launch import OpenShellLaunchRefused, require_launchable_runner

    try:
        require_launchable_runner(runner, flow=REVIEW_FLOW)
    except OpenShellLaunchRefused as exc:
        return exception_text(exc), REFUSAL_OPENSHELL_REVIEW_UNLAUNCHABLE
    try:
        require_certified_boundary(
            config.sandbox, runner=runner, store=store, flow=REVIEW_FLOW
        )
    except SandboxRuntimeUnavailable as exc:
        return exception_text(exc), exc.reason or (
            REFUSAL_OPENSHELL_REVIEW_UNLAUNCHABLE
        )
    return None


def _reviewer_prompt(ctx: ReviewerLaunchContext) -> str:
    """The pinned prompt plus the host-owned verdict channel instructions."""
    return reviewer_received_prompt(ctx.prompt, ctx.head_sha)


def _record_pending(
    store: RunStore,
    ctx: ReviewerLaunchContext,
    config: DispatchConfig,
    log_file: Path,
    model: str,
    runner: str,
) -> None:
    """Write the ``pending`` reviewer run row (keyed to the reservation
    ``run_id``, ``adversarial_review`` kind) so ``_finalize_sandbox_run`` can
    fold the streamed telemetry into it."""
    from kew.process_groups import exclusive_owner_pid, identity_at_admission

    owner = exclusive_owner_pid()
    record = RunRecord(
        run_id=ctx.run_id,
        pgid=owner,
        owner_pid=owner,
        **identity_at_admission(owner),
        container_runtime=config.sandbox.runtime,
        issue_num=int(ctx.item_id) if ctx.item_id.isdigit() else 0,
        item_id=ctx.item_id,
        branch=f"{config.branches.prefix}{branch_slug(ctx.item_id)}",
        status="pending",
        exit_code=0,
        started_at=datetime.now(UTC),
        run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
        log_file=log_file,
        model=model,
        runner_name=runner,
        repo=config.project.repo or None,
        container_name=f"kew-{branch_slug(ctx.item_id)}",
        # Callers that launch a reviewer for liveness bookkeeping hand in a
        # context carrying only run and item.
        prompt_profile_version_id=getattr(ctx, "prompt_profile_version_id", None),
    )
    store.admit_run_with_identity(
        record,
        # Synthetic by taxonomy: adversarial_review is not tracker work, so
        # its identity records no item.
        store.build_admission_identity(
            ctx.run_id,
            tracker=config.tracker.type,
            item_id=None,
            repo=config.project.repo or None,
        ),
        # The daily and weekly caps, in the transaction that inserts this row:
        # a raise rolls the row back.
        on_admit=window_admission_gate(
            store,
            config.budget,
            run_ceiling_usd(config, ADVERSARIAL_REVIEW_RUN_KIND),
            run_id=ctx.run_id,
        ),
    )


def _record_review_failure(
    store: RunStore,
    ctx: ReviewerLaunchContext,
    config: DispatchConfig,
    *,
    model: str,
    runner: str,
    error_category: str,
) -> None:
    """Persist a terminal row when review setup fails before ``pending``."""
    now = datetime.now(UTC)
    record = RunRecord(
        run_id=ctx.run_id,
        issue_num=int(ctx.item_id) if ctx.item_id.isdigit() else 0,
        item_id=ctx.item_id,
        branch=f"{config.branches.prefix}{branch_slug(ctx.item_id)}",
        status="failure",
        exit_code=-1,
        started_at=now,
        finished_at=now,
        error_category=error_category,
        run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
        log_file=Path(config.logging.dir).resolve() / f"review-{ctx.run_id}.log",
        model=model,
        runner_name=runner,
        repo=config.project.repo or None,
    )
    store.admit_run_with_identity(
        record,
        # Synthetic by taxonomy: adversarial_review is not tracker work, so
        # its identity records no item.
        store.build_admission_identity(
            ctx.run_id,
            tracker=config.tracker.type,
            item_id=None,
            repo=config.project.repo or None,
        ),
    )


class StoreBound[Ctx, Out]:
    """A production seam built over one ``RunStore`` handle.

    SQLite handles are thread-affine, so a driver that runs several reviews or
    remediations at once gives each worker thread its own handle. ``bind_store``
    rebuilds the same seam over that handle.
    """

    def __init__(
        self, build: Callable[[RunStore], Callable[[Ctx], Out]], store: RunStore
    ) -> None:
        self._build = build
        self._call = build(store)

    def __call__(self, ctx: Ctx) -> Out:
        return self._call(ctx)

    def bind_store(self, store: RunStore) -> StoreBound[Ctx, Out]:
        return StoreBound(self._build, store)


def sandbox_reviewer_launcher(
    config: DispatchConfig,
    store: RunStore,
) -> StoreBound[ReviewerLaunchContext, CollectedSidecar]:
    """Build the production reviewer launcher."""
    return StoreBound(partial(_reviewer_launch, config), store)


def _reviewer_launch(config: DispatchConfig, store: RunStore) -> ReviewerLauncher:
    def _launch(ctx: ReviewerLaunchContext) -> CollectedSidecar:
        runner = review_runner(config)
        model = review_model(config)
        if not runner_required_credentials(runner):
            _logger.error(
                "review: runner %r declares no approved container credential; "
                "reviewer refuses before worktree or container access for %s",
                runner,
                ctx.item_id,
            )
            _record_review_failure(
                store,
                ctx,
                config,
                model=model,
                runner=runner,
                error_category="credential_missing",
            )
            return credential_refusal_sidecar(ctx.log_dir, ctx.run_id, runner)
        if runner not in STREAM_VERDICT_RUNNERS:
            _logger.error(
                "review: runner %r has no typed final result kew can bind a "
                "verdict to; reviewer refuses for %s",
                runner,
                ctx.item_id,
            )
            _record_review_failure(
                store,
                ctx,
                config,
                model=model,
                runner=runner,
                error_category="sandbox_refused",
            )
            return infrastructure_failure_sidecar(
                ctx.log_dir,
                ctx.run_id,
                failure_layer="runner",
                error_category="sandbox_refused",
                reason=(
                    f"review runner {runner!r} has no verdict channel; "
                    f"supported: {', '.join(sorted(STREAM_VERDICT_RUNNERS))}"
                ),
            )
        if is_openshell(config.sandbox):
            refused = _openshell_review_refusal(config, runner=runner, store=store)
            if refused is not None:
                reason, token = refused
                _logger.error(
                    "review: the openshell reviewer boundary is refused for %s — %s",
                    ctx.item_id,
                    reason,
                )
                _attest_review_refusal(store, ctx, config, runner=runner, reason=token)
                _record_review_failure(
                    store,
                    ctx,
                    config,
                    model=model,
                    runner=runner,
                    error_category="sandbox_refused",
                )
                return infrastructure_failure_sidecar(
                    ctx.log_dir,
                    ctx.run_id,
                    failure_layer="runtime",
                    error_category="sandbox_refused",
                    reason=reason,
                )
        resolved = detect_runtime_cached(config.sandbox)
        if resolved is None:
            _logger.error(
                "review: sandbox runtime %r unavailable — reviewer cannot run; "
                "verdict is fail-closed (no sidecar written) for %s",
                config.sandbox.runtime,
                ctx.item_id,
            )
            _attest_review_refusal(
                store, ctx, config, runner=runner, reason=REFUSAL_RUNTIME_UNAVAILABLE
            )
            _record_review_failure(
                store,
                ctx,
                config,
                model=model,
                runner=runner,
                error_category="launch_failed",
            )
            return infrastructure_failure_sidecar(
                ctx.log_dir,
                ctx.run_id,
                failure_layer="runtime",
                error_category="launch_failed",
                reason=f"sandbox runtime {config.sandbox.runtime!r} unavailable",
            )
        # This IS the fail-closed gate for a pinned non-claude reviewer: an
        # unmapped runner refuses rather than silently reviewing with claude.
        try:
            image = resolve_runner_image(config.sandbox, runner)
            # The reviewer launches by the same resolved immutable ID as
            # dispatch: the parity invariant is about IDENTITY, and two tag
            # reads can diverge across a retag.
            from kew.dispatch_sandbox import _resolve_launch_image_id

            # Pass the REVIEWER's runner, not the default: the refusal names a
            # build command.
            image = _resolve_launch_image_id(config, image, runner=runner)
        except SandboxImageUnmapped as exc:
            _logger.error(
                "review: no [sandbox.images] mapping for review.runner %r (%s) "
                "— reviewer cannot run; verdict is fail-closed (no sidecar "
                "written) for %s",
                runner,
                exc,
                ctx.item_id,
            )
            _attest_review_refusal(
                store, ctx, config, runner=runner, reason=REFUSAL_IMAGE_UNMAPPED
            )
            _record_review_failure(
                store,
                ctx,
                config,
                model=model,
                runner=runner,
                error_category="sandbox_refused",
            )
            return infrastructure_failure_sidecar(
                ctx.log_dir,
                ctx.run_id,
                failure_layer="image",
                error_category="sandbox_refused",
                reason=f"no sandbox image mapped for review runner {runner!r}",
            )
        except ContainedImageUnresolvedError as exc:
            _logger.error("review: %s (for %s)", exc, ctx.item_id)
            _attest_review_refusal(
                store, ctx, config, runner=runner, reason=REFUSAL_IMAGE_UNMAPPED
            )
            _record_review_failure(
                store,
                ctx,
                config,
                model=model,
                runner=runner,
                error_category="sandbox_refused",
            )
            return infrastructure_failure_sidecar(
                ctx.log_dir,
                ctx.run_id,
                failure_layer="image",
                error_category="sandbox_refused",
                reason=str(exc),
            )

        egress_refusal = _review_egress_refusal(
            store, ctx, config, runner=runner, model=model, image=image
        )
        if egress_refusal is not None:
            return egress_refusal

        # The boundary this review resolved, on the ledger, before anything is
        # written into the reviewed checkout.
        attest_flow_posture(
            store,
            flow=REVIEW_POSTURE_FLOW,
            runner=runner,
            config=config.sandbox,
            posture=POSTURE_SANDBOXED,
            image=image,
            run_id=ctx.run_id,
            checkout_dir=ctx.worktree,
            repo=config.project.repo or None,
            issue_num=int(ctx.item_id) if ctx.item_id.isdigit() else None,
            item_id=ctx.item_id,
        )

        # Deliver the pinned prompt into the mounted checkout; the container
        # entrypoint feeds the prompt file to the runner on stdin.
        write_prompt_handoff(ctx.worktree, _reviewer_prompt(ctx))

        lifecycle = getattr(config, "model_eol", None)
        entries = getattr(lifecycle, "snapshot_models", {}) if lifecycle else {}
        for warning in check_lifecycle([model], entries):
            _logger.warning("model-eol: %s", warning)
        log_dir = Path(config.logging.dir).resolve()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"review-{ctx.run_id}.log"
        # Only this launch's stream may produce the capture collected below.
        discard_capture(log_file)

        _record_pending(store, ctx, config, log_file, model, runner)
        from kew.dispatch_sandbox import (
            _emit_sandbox_hard_stop,
            config_with_run_cap,
            run_container_and_stream,
        )

        exit_code = -1
        failure_layer: str | None = None
        issue_num = int(ctx.item_id) if ctx.item_id.isdigit() else 0
        result = DispatchResult(
            exit_code=exit_code,
            issue_num=issue_num,
            log_file=log_file,
            run_id=ctx.run_id,
        )
        try:
            from kew.review_environment import (
                ProvisioningUnconfirmed,
                provision_review_environment,
            )

            try:
                environment_ready = provision_review_environment(
                    config,
                    image=image,
                    runner=runner,
                    checkout_dir=ctx.worktree,
                    slug=branch_slug(ctx.item_id),
                )
            except ProvisioningUnconfirmed as exc:
                _logger.error(
                    "review: %s for %s — reviewer not launched", exc, ctx.item_id
                )
                if exc.timed_out:
                    result.error_category = RUNTIME_TIMEOUT
                raise
            _logger.info(
                "review: acceptance environment for %s %s",
                ctx.item_id,
                "provisioned" if environment_ready else "not provisioned",
            )
            from kew.review_dispatch import _REVIEW_BASE_REF
            from kew.review_frontend import prepare_frontend_mount

            frontend_mounts = prepare_frontend_mount(
                config,
                image=image,
                runner=runner,
                checkout_dir=ctx.worktree,
                slug=branch_slug(ctx.item_id),
                lock_sha256=ctx.frontend_lock_sha256,
                base_ref=_REVIEW_BASE_REF,
            )
            exit_code = run_container_and_stream(
                config_with_run_cap(
                    config, run_ceiling_usd(config, ADVERSARIAL_REVIEW_RUN_KIND)
                ),
                store,
                image=image,
                runner=runner,
                checkout_dir=ctx.worktree,
                slug=branch_slug(ctx.item_id),
                run_id=ctx.run_id,
                model=model,
                log_file=log_file,
                run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
                result=result,
                read_only_mounts=frontend_mounts,
            )
            _emit_sandbox_hard_stop(
                store,
                config,
                result,
                run_id=ctx.run_id,
                issue_num=issue_num,
                item_id=ctx.item_id,
                model=model,
            )
        except Exception as exc:
            _logger.exception(
                "review: reviewer container failed for %s — fail-closed verdict",
                ctx.item_id,
            )
            failure_layer = "launch"
            if isinstance(exc, ContainerStartFailed):
                result.error_category = exc.category
        finally:
            _finalize_review_run(
                store,
                ctx.run_id,
                exit_code,
                model=model,
                config=config,
                runner=runner,
            )
            # Never let the mounted prompt file survive into the collected diff.
            remove_prompt_handoff(ctx.worktree)
        if (
            result.launched is not True
            and result.error_category in CONTAINER_NEVER_STARTED_CATEGORIES
        ):
            failure_layer = _CONTAINER_LAYER
        collected = collect_stream_verdict(
            read_capture(log_file),
            head_sha=ctx.head_sha,
            exit_code=exit_code,
            dest_dir=ctx.log_dir,
            run_id=ctx.run_id,
            plan_criterion_ids=ctx.criterion_ids,
            integrity_flags=ctx.integrity_flags,
            contract_test_ids=ctx.contract_test_ids,
            declared_tests=ctx.declared_tests,
            require_coverage=criteria_contract_in_force(ctx.prompt_artifact_sha),
        )
        if (
            failure_layer is None
            and result.error_category == STREAM_SILENT_CATEGORY
            and collected.error_category != RATE_LIMITED_CATEGORY
        ):
            collected = replace(
                collected,
                failure_layer=STREAM_LAYER,
                error_category=STREAM_SILENT_CATEGORY,
            )
        if failure_layer is not None:
            stored = store.get(ctx.run_id)
            category, failure_layer = _review_launch_failure(stored, result)
            if stored is not None:
                stored.error_category = category
                store.save(stored)
            collected = replace(
                collected,
                failure_layer=failure_layer,
                error_category=category,
            )
        return collected

    return _launch


def _load_sidecar_findings(
    sidecar_path: str | None, criterion_ids: tuple[str, ...] = ()
) -> list[Finding]:
    """Load the evidenced findings from a round's host-stored sidecar.

    Returns ``[]`` when the path is unrecorded or the stored file is
    missing/unparseable.

    *criterion_ids* are the recorded criteria that round was judged against,
    off its own ``review_rounds`` row.
    """
    if not sidecar_path:
        return []
    path = Path(sidecar_path)
    if not path.is_file():
        return []
    return parse_verdict_sidecar(
        path.read_bytes(),
        plan_criterion_ids=criterion_ids,
        declared_tests=stored_declared_tests(path),
    ).findings


def _remediation_preflight_failure(
    config: DispatchConfig, *, runner: str, store: RunStore
) -> str | None:
    """Defer containment refusals to review's terminal record before credentials."""
    from kew.remediation_containment import resolve_remediation_containment
    from kew.runner_preflight import runner_preflight_failure
    from kew.sandbox import SandboxRuntimeUnavailable

    try:
        resolve_remediation_containment(config, runner=runner, store=store)
    except SandboxRuntimeUnavailable as exc:
        # Not a silent default: dispatch_review records the refusal and its
        # classified outcome, and the review stage consumes that outcome to
        # hold the node.
        _logger.warning(
            "review remediation: containment refusal for runner %r deferred to "
            "review dispatch; its outcome will hold the node (%s)",
            runner,
            exc,
        )
        return None
    return runner_preflight_failure(config, runner_name=runner)


def sandbox_remediator(
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
) -> StoreBound[RemediationContext, ReviewOutcome | None]:
    """Build the production remediator.

    The returned callable dispatches the adapted ``kew review`` remediation path
    in governed mode, feeding it the HOST-STORED sidecar findings.

    Fail-closed. A runner preflight refusal creates an operator hold. The
    returned outcome lets the driver hold other admission refusals even when
    audit writes fail. Other failures remain retryable.
    """
    return StoreBound(partial(_remediator, config, epic_ref=epic_ref), store)


def _remediator(
    config: DispatchConfig, store: RunStore, *, epic_ref: str
) -> Remediator:
    def _remediate(ctx: RemediationContext) -> ReviewOutcome | None:
        standing = next(
            (
                h.reason
                for h in store.list_epic_holds(epic_ref)
                if h.item_id == ctx.item_id
            ),
            None,
        )
        if standing is not None:
            _logger.warning(
                "review: %s is remediating but a hold stands on it — no "
                "remediation dispatched: %s",
                ctx.item_id,
                safe_hold_reason(standing),
            )
            return None
        if ctx.pr_number is None:
            _logger.error(
                "review: %s is remediating but has no PR number — cannot dispatch "
                "remediation; node stays remediating",
                ctx.item_id,
            )
            return None
        # Fail-closed for the WHOLE body: a sidecar read/parse error or a
        # dispatch failure must never crash the driver tick.
        outcomes: list[ReviewOutcome] = []
        try:
            findings = _load_sidecar_findings(ctx.sidecar_path, ctx.criterion_ids)
            if not findings:
                _logger.error(
                    "review: %s is remediating but no evidenced findings could be "
                    "loaded from sidecar %r — node stays remediating",
                    ctx.item_id,
                    ctx.sidecar_path,
                )
                return None
            from kew.runners import resolve_runner

            resolved = resolve_runner(config)
            failure = _remediation_preflight_failure(
                config, runner=resolved.runner.name, store=store
            )
            if failure is not None:
                reason = admission_refused_hold_reason(failure, ctx.item_id)
                if provider_from_config(config) == "github":
                    store.hold_epic_node(epic_ref, ctx.item_id, reason)
                else:
                    store.hold_epic_node_item(epic_ref, ctx.item_id, reason)
                _logger.error(
                    "review: remediation dispatch refused for %s — %s "
                    "(node held for operator)",
                    ctx.item_id,
                    failure,
                )
                return None
            from kew.review import dispatch_review

            command = dispatch_review(
                pr_number=ctx.pr_number,
                config=config,
                store=store,
                item_id=ctx.item_id,
                findings=findings,
                on_outcome=outcomes.append,
                reservation_held=ctx.reservation_held,
                declaration=ctx.declaration,
                proposal=ctx.proposal,
            )
            if not outcomes and command.exit_code != 0:
                _logger.error(
                    "review: remediation for %s exited %s (%s) without a "
                    "classified outcome",
                    ctx.item_id,
                    command.exit_code,
                    command.kind,
                )
        except Exception:
            _logger.exception(
                "review: remediation dispatch failed for %s — fail-closed "
                "(retained outcome governs admission; otherwise retries next tick)",
                ctx.item_id,
            )
        return outcomes[-1] if outcomes else None

    return _remediate


def sandbox_base_integrator(
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    resolve: ResolveFn | None = None,
) -> StoreBound[BaseIntegrationContext, BaseIntegrationOutcome]:
    """Build the production merge-main step for the review stage.

    Fail-closed: any raise, and any non-zero exit, is an integration that did
    NOT land, never a branch reported as current.

    *resolve* replaces ``kew.resolve.dispatch_resolve`` as the resolve the step
    runs; None is the governed path.
    """
    return StoreBound(
        partial(_base_integrator, config, epic_ref=epic_ref, resolve=resolve), store
    )


def _base_integrator(
    config: DispatchConfig,
    store: RunStore,
    *,
    epic_ref: str,
    resolve: ResolveFn | None = None,
) -> BaseIntegrator:
    def _integrate(ctx: BaseIntegrationContext) -> BaseIntegrationOutcome:
        if resolve is None:
            from kew.resolve import dispatch_resolve as governed
        else:
            governed = resolve

        conflicts: list[ConflictInfo] = []
        command = governed(
            pr_number=ctx.pr_number,
            config=config,
            store=store,
            on_conflict=conflicts.append,
            # Pinned to the head the stage checked for an operator.
            expected_head_sha=ctx.head_sha,
        )
        if command.exit_code == 0:
            return BaseIntegrationOutcome("integrated")
        if command.category == PR_HEAD_MOVED:
            return BaseIntegrationOutcome("head_moved", detail=command.reason)
        if command.category == PROMPT_CONFIGURATION_REFUSAL:
            return BaseIntegrationOutcome(
                "failed", detail=f"{PROMPT_CONFIGURATION_REFUSAL}: {command.reason}"
            )
        paths = tuple(conflicts[-1].conflicted_files) if conflicts else ()
        detail = f"kew resolve {command.kind}, exit {command.exit_code}"
        if command.reason:
            detail = f"{detail}: {command.reason}"
        if paths:
            return BaseIntegrationOutcome(
                "conflicted", detail=detail, conflicted_paths=paths
            )
        return BaseIntegrationOutcome("failed", detail=detail)

    return _integrate


#: The category for a reviewer container that DID start — or whose start was
#: never acknowledged — and then died. Deliberately NOT ``launch_failed``.
_REVIEW_STREAM_FAILED = "review_stream_failed"


#: The layer of a reviewer whose container kew could not create or start.
_CONTAINER_LAYER = "container"


def _review_launch_failure(
    stored: RunRecord | None, result: DispatchResult
) -> tuple[str, str]:
    """The ``(error_category, failure_layer)`` a reviewer run that raised earns."""
    if stored is not None and stored.status == "refused":
        return stored.error_category, "launch"
    recorded = stored.error_category if stored is not None else ""
    for category in (recorded, result.error_category):
        if (
            category in CONTAINER_NEVER_STARTED_CATEGORIES
            and result.launched is not True
        ):
            return category, _CONTAINER_LAYER
    if result.launched is False:
        return "launch_failed", "launch"
    return recorded or _REVIEW_STREAM_FAILED, "stream"


def _finalize_review_run(
    store: RunStore,
    run_id: str,
    exit_code: int,
    *,
    model: str,
    config: DispatchConfig,
    runner: str,
) -> None:
    """Terminal-update the reviewer run row with parsed cost/token telemetry.

    *runner* is the resolved review runner. A cost-blind
    reviewer would silently uncap ``max_review_usd``, which sums these rows, so
    this must move with the ``[review] runner`` pin."""
    from kew.dispatch_core import _finalize_sandbox_run
    from kew.pricing import build_pricing_overrides

    stored = store.get(run_id)
    if stored is not None and stored.status == "refused":
        return
    _finalize_sandbox_run(
        store,
        run_id,
        exit_code=exit_code,
        model=model,
        overrides=build_pricing_overrides(config.pricing.overrides),
        runner=runner,
    )
