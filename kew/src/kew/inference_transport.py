"""Pure, fail-closed inference transport resolution."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from kew.switchyard import SwitchyardProbeResult

if TYPE_CHECKING:
    from kew.config import DispatchConfig
    from kew.runners.protocol import AgentRunner

TransportMode = Literal["direct", "switchyard"]
IncomingAPIFormat = Literal[
    "openai-responses", "anthropic-messages", "chat-completions"
]


@dataclass(frozen=True)
class RunnerTransportCapability:
    """A runner's proven ability to accept an isolated transport override."""

    incoming_api_formats: tuple[IncomingAPIFormat, ...] = ()
    endpoint_override: bool = False
    model_override: bool = False


@dataclass(frozen=True)
class ResolvedInferenceTransport:
    """Validated, non-secret transport values bound to one runner launch."""

    mode: TransportMode
    requested_model: str
    model: str
    config_sha256: str
    endpoint: str | None = None
    route: str | None = None
    api_format: IncomingAPIFormat | None = None
    managed: bool = False
    sidecar: bool = False
    sidecar_image: str | None = None
    sidecar_egress_network: str | None = None
    worker_credential_env_name: str | None = None
    expected_version: str = ""
    binary_sha256: str | None = None
    credential_env_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppliedInferenceTransport:
    """Pure result of applying a resolved transport to launch inputs."""

    model: str
    argv: tuple[str, ...]
    environment: Mapping[str, str]


@dataclass(frozen=True)
class AdmittedInferenceTransport:
    """Immutable transport identity and the evidence that admitted its launch."""

    resolved: ResolvedInferenceTransport
    observed_version: str | None
    preflight_verdict: str


class TransportResolutionError(ValueError):
    """The selected runner cannot safely use the configured transport."""


class TransportAdmissionError(RuntimeError):
    """The configured transport was not healthy enough to launch a runner."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


TransportPreflight = Callable[[ResolvedInferenceTransport], SwitchyardProbeResult]


def admit_inference_transport(
    resolved: ResolvedInferenceTransport,
    *,
    preflight: TransportPreflight | None = None,
    config: DispatchConfig | None = None,
) -> AdmittedInferenceTransport:
    """Preflight an external proxy once, keeping direct admission free of I/O."""
    if config is not None:
        from kew.config import validate_capability_pin

        validate_capability_pin(config.inference_transport.capability)
    if resolved.mode == "direct":
        return AdmittedInferenceTransport(
            resolved=resolved,
            observed_version=None,
            preflight_verdict="not_required",
        )
    if preflight is None:
        raise TransportAdmissionError("Switchyard preflight is unavailable")
    result = preflight(resolved)
    if not result.admitted:
        raise TransportAdmissionError(f"Switchyard preflight refused: {result.reason}")
    if result.endpoint != resolved.endpoint or result.route != resolved.route:
        raise TransportAdmissionError("Switchyard preflight identity mismatch")
    return AdmittedInferenceTransport(
        resolved=resolved,
        observed_version=result.observed_version,
        preflight_verdict=result.reason,
    )


def _config_digest(config: DispatchConfig) -> str:
    canonical = json.dumps(
        config.inference_transport.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


def direct_route(resolved: ResolvedInferenceTransport | None) -> bool:
    """Whether the worker on this transport talks straight to its upstream."""
    return resolved is None or resolved.mode == "direct"


def resolve_inference_transport(
    config: DispatchConfig, runner: AgentRunner, model: str
) -> ResolvedInferenceTransport:
    """Resolve validated config for ``runner`` without I/O or mutation."""
    transport = config.inference_transport
    digest = _config_digest(config)
    if transport.mode == "direct":
        return ResolvedInferenceTransport(
            mode="direct",
            requested_model=model,
            model=model,
            config_sha256=digest,
        )

    capability = _require_transport_capability(runner)
    switchyard = transport.switchyard
    return ResolvedInferenceTransport(
        mode="switchyard",
        requested_model=model,
        model=switchyard.route,
        config_sha256=digest,
        endpoint=switchyard.endpoint,
        route=switchyard.route,
        api_format=capability.incoming_api_formats[0],
        expected_version=switchyard.expected_version,
    )


def _require_transport_capability(runner: AgentRunner) -> RunnerTransportCapability:
    capability = getattr(runner, "transport_capability", RunnerTransportCapability())
    runner_name = getattr(runner, "name", "selected runner")
    if not capability.incoming_api_formats:
        raise TransportResolutionError(
            f"{runner_name} has no proven Switchyard incoming API capability"
        )
    if not capability.endpoint_override:
        raise TransportResolutionError(
            f"{runner_name} cannot safely receive an endpoint override"
        )
    if not capability.model_override:
        raise TransportResolutionError(
            f"{runner_name} cannot safely receive a model override"
        )
    return capability


def apply_inference_transport(
    resolved: ResolvedInferenceTransport,
    *,
    argv: list[str] | tuple[str, ...],
    env: Mapping[str, str],
    endpoint_environment_variable: str | None = None,
) -> AppliedInferenceTransport:
    """Return isolated launch values without mutating caller or process state."""
    environment = dict(env)
    if resolved.mode == "switchyard":
        if not endpoint_environment_variable:
            raise TransportResolutionError(
                "Switchyard application requires an endpoint environment variable"
            )
        assert resolved.endpoint is not None
        environment[endpoint_environment_variable] = resolved.endpoint
    return AppliedInferenceTransport(
        model=resolved.model,
        argv=tuple(argv),
        environment=MappingProxyType(environment),
    )
