"""The containment DECISION for the remediation flows.

Required containment fails closed unless ``allow_uncontained_flows = true``.
Auto mode retains host fallback and records the prerequisite gap.

Sidecar routes use the dispatch credential gate.
Direct routes require host credentials when containment is available.
Other remediation resolution preserves the historical host fallback.

``store`` is the ledger the OpenShell egress gate reads its certification
from, and it is REQUIRED rather than defaulted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from kew.inference_transport import direct_route
from kew.progress import _warn
from kew.sandbox import (
    CONTAINED_POSTURES,
    POSTURE_SANDBOXED,
    SandboxImageUnmapped,
    SandboxRuntimeUnavailable,
    _injected_credentials,
    detect_runtime_cached,
    emit_resolved_posture,
    require_certified_boundary,
    require_open_egress_acknowledgement,
    resolve_effective_sandbox,
    resolve_runner_image,
    resolve_transport_sandbox,
    runner_credential_env_vars,
    runner_native_containment,
    runner_uncontainable,
)

if TYPE_CHECKING:
    from kew.config import DispatchConfig
    from kew.inference_transport import ResolvedInferenceTransport
    from kew.run_store import RunStore

__all__ = [
    "RemediationContainment",
    "resolve_remediation_containment",
]


@dataclass(frozen=True)
class RemediationContainment:
    """Whether one remediation run can be contained, and why not when it cannot.

    ``image`` is set only for ``posture="sandboxed"``. ``reason`` is set only
    when containment did NOT happen, and it names the specific obstacle rather
    than the category.
    """

    posture: str
    image: str | None = None
    reason: str | None = None

    @property
    def contained(self) -> bool:
        """True when the agent will not run directly on the operator's machine."""
        return self.posture in CONTAINED_POSTURES


def resolve_remediation_containment(
    config: DispatchConfig,
    *,
    runner: str,
    store: object | None,
    inference_transport: ResolvedInferenceTransport | None = None,
) -> RemediationContainment:
    """Decide containment using the selected route's worker credentials.

    A selected sidecar route and required containment both resolve
    through the dispatch admission, which RAISES the specific refusal; anything
    else falls through to :func:`_resolve_permitted_host_fallback`, which
    answers with a posture and a reason instead.

    Pass ``None`` only where there genuinely is no ledger.

    Every arm that contains the run in a container answers to the open-egress
    rule, which raises its refusal the same way.
    """
    containment = _resolve_remediation_route(
        config, runner=runner, store=store, inference_transport=inference_transport
    )
    if containment.posture == POSTURE_SANDBOXED:
        warning = require_open_egress_acknowledgement(
            config.sandbox,
            runner=runner,
            runtime=config.sandbox.runtime,
            sidecar=inference_transport is not None and inference_transport.sidecar,
            image=containment.image,
            direct=inference_transport is None
            or inference_transport.mode != "switchyard",
            model=(
                inference_transport.requested_model
                if inference_transport is not None
                else ""
            ),
        )
        if warning:
            _warn(warning)
    return containment


def _resolve_remediation_route(
    config: DispatchConfig,
    *,
    runner: str,
    store: object | None,
    inference_transport: ResolvedInferenceTransport | None,
) -> RemediationContainment:
    """The containment arm this remediation run resolves to, before egress."""
    if inference_transport is not None and inference_transport.sidecar:
        decision = resolve_transport_sandbox(
            config.sandbox,
            runner=runner,
            inference_transport=inference_transport,
            gateway_launch=False,
            store=store,
        )
        return RemediationContainment(posture=decision.posture, image=decision.image)

    if config.sandbox.enabled is True and not config.sandbox.uncontained_flows_allowed:
        decision = resolve_effective_sandbox(
            config.sandbox,
            runner=runner,
            store=store,
            direct=direct_route(inference_transport),
            gateway_launch=False,
            model=(
                inference_transport.requested_model
                if inference_transport is not None
                else ""
            ),
        )
        return RemediationContainment(posture=decision.posture, image=decision.image)

    return _resolve_permitted_host_fallback(
        config, runner, store, inference_transport=inference_transport
    )


def _resolve_permitted_host_fallback(
    config: DispatchConfig,
    runner: str,
    store: object | None,
    *,
    inference_transport: ResolvedInferenceTransport | None = None,
) -> RemediationContainment:
    """Contain this run if every prerequisite is there, else name the one missing.

    The arm host execution is permitted on — ``enabled = "auto"``, or
    ``allow_uncontained_flows = true``.
    """
    native = runner_native_containment(runner)
    if native is not None:
        return RemediationContainment(posture=native)

    uncontainable = runner_uncontainable(runner)
    if uncontainable is not None:
        return RemediationContainment(posture="uncontained_flow", reason=uncontainable)

    if config.sandbox.enabled is False:
        return RemediationContainment(
            posture="uncontained_flow", reason="[sandbox] enabled = false"
        )

    if detect_runtime_cached(config.sandbox) is None:
        return RemediationContainment(
            posture="uncontained_flow",
            reason=f"sandbox runtime {config.sandbox.runtime!r} not found",
        )

    try:
        image = resolve_runner_image(config.sandbox, runner)
    except SandboxImageUnmapped:
        return RemediationContainment(
            posture="uncontained_flow",
            reason=f"no [sandbox.images] mapping for runner {runner!r}",
        )

    return _resolve_remediation_credential(
        config, runner, image, store, inference_transport=inference_transport
    )


def _resolve_remediation_credential(
    config: DispatchConfig,
    runner: str,
    image: str,
    store: object | None,
    *,
    inference_transport: ResolvedInferenceTransport | None = None,
) -> RemediationContainment:
    required = runner_credential_env_vars(runner)
    if not required:
        return RemediationContainment(
            posture="uncontained_flow",
            reason=f"runner {runner!r} declares no in-container credential",
        )
    model = (
        inference_transport.requested_model if inference_transport is not None else ""
    )
    if not _injected_credentials(
        required, direct=direct_route(inference_transport), model=model
    ):
        resolve_transport_sandbox(
            config.sandbox, runner=runner, store=store, gateway_launch=False
        )
        return RemediationContainment(
            posture="uncontained_flow",
            reason=(
                f"no {runner} credential in the environment "
                "(containers cannot inherit CLI login)"
            ),
        )

    return _certified_remediation_posture(config, runner, image, store)


def _certified_remediation_posture(
    config: DispatchConfig, runner: str, image: str, store: object | None
) -> RemediationContainment:
    """Contain only a boundary kew has seen hold, else record the gap."""
    try:
        require_certified_boundary(config.sandbox, runner=runner, store=store)
    except SandboxRuntimeUnavailable as exc:
        return RemediationContainment(posture="uncontained_flow", reason=str(exc))
    return RemediationContainment(posture=POSTURE_SANDBOXED, image=image)


def _any_env_set(names: tuple[str, ...]) -> bool:
    import os

    return any(os.environ.get(name) for name in names)


def record_remediation_refusal(
    store: RunStore | None,
    config: DispatchConfig,
    exc: SandboxRuntimeUnavailable,
    *,
    runner: str,
    run_id: str,
    run_kind: str,
    issue_num: int,
    branch: str,
    item_id: str | None = None,
) -> None:
    """Save the refusal and both audit events without inspecting a checkout.

    Both audit writes require confirmation. Any failure raises to the caller,
    which reports it and finalizes the refusal. Partial recording is possible.
    """
    from kew.dispatch_core import _emit_early_exit
    from kew.run_store import RunRecord

    if store is not None:
        now = datetime.now(UTC)
        store.save(
            RunRecord(
                run_id=run_id,
                issue_num=issue_num,
                item_id=item_id if item_id is not None else str(issue_num),
                branch=branch,
                runner_name=runner,
                run_kind=run_kind,
                status="refused",
                exit_code=2,
                started_at=now,
                finished_at=now,
                error_category="containment_refused",
                repo=config.project.repo or None,
            )
        )
    emit_resolved_posture(
        store,
        runner=runner,
        config=config.sandbox,
        posture="refused",
        runtime=exc.runtime,
        image=exc.image,
        reason=exc.reason,
        run_id=run_id,
        checkout_dir=None,
        repo=config.project.repo or None,
        issue_num=issue_num,
        item_id=item_id,
        strict=True,
    )
    _emit_early_exit(
        store,
        issue_num=issue_num,
        item_id=item_id,
        complexity="medium",
        runner=runner,
        model="",
        exit_code=2,
        duration_seconds=0.0,
        error_category="containment_refused",
        repo=config.project.repo or None,
        run_id=run_id,
        reason=exc.reason,
        strict=True,
    )
