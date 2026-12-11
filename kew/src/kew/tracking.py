"""Dispatch result tracking and cost accumulation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from kew.command_outcome import CommandOutcome

if TYPE_CHECKING:
    from kew.publication_canonical import CanonicalNoChange
    from kew.runner_quota import QuotaRejection, QuotaWarning

MAX_RESOURCE_CAP_OBSERVATIONS = 8
"""Maximum resource-cap observations retained for one container."""


def merge_launch_evidence(first: bool | None, second: bool | None) -> bool | None:
    """Confirmed startup wins; unknown telemetry cannot become a refusal."""
    if first is True or second is True:
        return True
    return None if first is None or second is None else False


@dataclass
class LaunchState:
    """Share cumulative launch evidence with callers when execution raises."""

    launched: bool | None = False

    @property
    def kind(self) -> Literal["executed", "not_run"]:
        """Classify exceptions from confirmed execution evidence."""
        return "executed" if self.launched is not False else "not_run"

    def observe(self, result: DispatchResult) -> None:
        """Retain evidence from a returned attempt before later work can fail."""
        self.launched = merge_launch_evidence(self.launched, result.launched)


def partial_dispatch_result(exc: Exception) -> DispatchResult | None:
    """Read evidence attached before a container exception crossed a boundary."""
    result = getattr(exc, "dispatch_result", None)
    return result if isinstance(result, DispatchResult) else None


@contextmanager
def preserve_dispatch_result(result: DispatchResult | None) -> Iterator[None]:
    """Carry workload evidence through every later lifecycle exception."""
    try:
        yield
    except Exception as exc:
        if result is not None:
            result.exit_code = -1
            exc.dispatch_result = result  # type: ignore[attr-defined]
        raise


STREAM_SILENT_CATEGORY = "stream_silent"


CONTAINER_NEVER_STARTED_CATEGORIES = frozenset(
    {"sandbox_startup_refused", "container_start_failed", "runtime_timeout"}
)

STARTUP_REFUSED_CATEGORIES = CONTAINER_NEVER_STARTED_CATEGORIES | frozenset(
    {
        "sandbox_refused",
        "launch_failed",
        "credential_missing",
        "prompt_configuration_refused",
    }
)


def startup_refused(result: DispatchResult) -> bool:
    """The final attempt's refusal stands even when earlier attempts ran."""
    return getattr(result, "error_category", "") in STARTUP_REFUSED_CATEGORIES


def command_outcome(result: DispatchResult) -> CommandOutcome:
    """Separate terminal failure from cumulative evidence of execution."""
    reason = result.stop_reason
    return CommandOutcome(
        "executed" if result.launched is not False else "not_run",
        (result.exit_code or 1) if startup_refused(result) else result.exit_code,
        reason if isinstance(reason, str) else "",
    )


@dataclass
class DispatchResult:
    """Structured result from a dispatch run."""

    exit_code: int
    issue_num: int
    log_file: Path
    duration_seconds: float = 0.0
    enforced_duration_seconds: float | None = None
    enforced_timeout_seconds: float | None = None
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    tool_uses: int = 0
    estimated_cost_usd: float = 0.0
    reported_cost_usd: float | None = None
    planned_cost_usd: float | None = None
    resolved_model: str = ""
    resolved_model_source: str = ""
    configured_model: str = ""
    pricing_model: str = ""
    selected_tier: str = ""
    requested_service_tier: str = ""
    reported_service_tier: str = ""
    classifier_overhead_model: str = ""
    classifier_overhead_input_tokens: int = 0
    classifier_overhead_output_tokens: int = 0
    classifier_overhead_cost_usd: float = 0.0
    classifier_evidence: list[dict[str, object]] | None = None
    switchyard_proxy_observation: dict[str, object] | None = None
    published_pr_url: str = ""
    dispatch_report_posted: bool = False
    accounting_status: str = ""
    accounting_unreconciled_reasons: list[str] | None = None
    session_id: str | None = None
    session_id_rejection: str = ""
    session_id_warning: str = ""
    error_category: str = ""
    containment_refusal: str = ""
    subtype: str = ""
    stop_reason: str = ""
    diagnostic_tail: list[str] = field(default_factory=list, repr=False)
    event_file: Path | None = None
    run_id: str = ""
    paused: bool = False
    budget_exceeded: bool = False
    breaker_rule: str = ""
    breaker_threshold_usd: float | None = None
    breaker_after_terminal: bool = False
    terminal_observed: bool = False
    cost_stop_kill: str = ""
    quota_rejection: QuotaRejection | None = None
    quota_warning: QuotaWarning | None = None
    resource_cap_reason: str = ""
    resource_cap_code: str = ""
    resource_cap_observations: list[dict[str, str]] | None = None
    resource_cap_observations_truncated: bool = False
    oom_probe_status: str = ""
    oom_probe_diagnostic: str = ""
    hard_stop: str = ""
    compaction_count: int = 0
    attempt_number: int = 0
    canonical_no_change: CanonicalNoChange | None = None
    launched: bool | None = False
    container_id: str | None = None
    realized_checkout: Path | None = None
    realized_checkout_generation: str = ""
    realized_checkout_refusal: str = ""

    @property
    def breaker_stopped(self) -> bool:
        """A breaker rule stopped this run, rather than flagging a finished one."""
        return bool(self.breaker_rule) and not self.breaker_after_terminal

    def accumulate_usage(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_creation_tokens: int = 0,
        cache_read_tokens: int = 0,
        tool_uses: int = 0,
    ) -> None:
        """Add usage data from a stream event."""
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_creation_tokens += cache_creation_tokens
        self.cache_read_tokens += cache_read_tokens
        self.total_tokens = (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens
        )
        self.tool_uses += tool_uses

    def merge_usage(self, other: DispatchResult) -> None:
        """Merge usage data from another attempt into this result."""
        self.launched = merge_launch_evidence(self.launched, other.launched)
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_creation_tokens += other.cache_creation_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.total_tokens = (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens
        )
        self.tool_uses += other.tool_uses

        if self.reported_cost_usd is not None and other.reported_cost_usd is not None:
            self.reported_cost_usd += other.reported_cost_usd
        elif other.reported_cost_usd is not None:
            self.reported_cost_usd = other.reported_cost_usd

        self._merge_routing_identity(other)
        self._merge_classifier_evidence(other)

    def _merge_routing_identity(self, other: DispatchResult) -> None:
        """Adopt the later attempt's model/tier identity when it evidenced one."""
        if other.configured_model:
            self.configured_model = other.configured_model
        if other.pricing_model:
            self.pricing_model = other.pricing_model
        if other.resolved_model:
            self.resolved_model = other.resolved_model
            if other.resolved_model_source:
                self.resolved_model_source = other.resolved_model_source
        if other.selected_tier:
            self.selected_tier = other.selected_tier
        if other.requested_service_tier:
            self.requested_service_tier = other.requested_service_tier
        if other.reported_service_tier:
            self.reported_service_tier = other.reported_service_tier

    def _merge_classifier_evidence(self, other: DispatchResult) -> None:
        """Adopt the later attempt's classifier overhead and proxy evidence."""
        if other.classifier_overhead_model:
            self.classifier_overhead_model = other.classifier_overhead_model
            self.classifier_overhead_input_tokens = (
                other.classifier_overhead_input_tokens
            )
            self.classifier_overhead_output_tokens = (
                other.classifier_overhead_output_tokens
            )
        if other.classifier_evidence is not None:
            self.classifier_evidence = other.classifier_evidence
        if other.switchyard_proxy_observation is not None:
            self.switchyard_proxy_observation = other.switchyard_proxy_observation
        if other.accounting_status:
            self.accounting_status = other.accounting_status
            self.accounting_unreconciled_reasons = (
                list(other.accounting_unreconciled_reasons)
                if other.accounting_unreconciled_reasons is not None
                else None
            )

    def compute_cost(
        self,
        model: str | None,
        overrides: dict[str, tuple[float, float]] | None = None,
        *,
        classifier_model: str | None = None,
        classifier_input_tokens: int = 0,
        classifier_output_tokens: int = 0,
    ) -> None:
        """Compute and store the run's planned/actual cost pair.

        ``planned_cost_usd`` is the token-bound figure — this run's realized
        usage priced at the snapshot/override bound. ``estimated_cost_usd`` is
        the authoritative spend: the runner-reported native cost when there is
        one, else the same token bound.

        A model with no usable rate (or none at all — the runner ran on its own
        default) records NO bound.
        """
        from kew.pricing import is_priced_model

        priced = model is not None and is_priced_model(model, overrides)
        self.classifier_overhead_input_tokens = max(0, classifier_input_tokens)
        self.classifier_overhead_output_tokens = max(0, classifier_output_tokens)
        self.classifier_overhead_model = classifier_model or ""
        self.classifier_overhead_cost_usd = self._classifier_overhead_cost(
            classifier_model,
            classifier_input_tokens,
            classifier_output_tokens,
            overrides,
        )
        overhead = self.classifier_overhead_cost_usd
        if self.reported_cost_usd is None:
            task_cost = self._token_bound_cost(model, overrides)
            self.estimated_cost_usd = task_cost + overhead
            self.planned_cost_usd = task_cost + overhead if priced or overhead else None
            return
        self.estimated_cost_usd = self.reported_cost_usd + overhead
        self.planned_cost_usd = (
            self._token_bound_cost(model, overrides) + overhead
            if priced or overhead
            else None
        )

    @staticmethod
    def _classifier_overhead_cost(
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        overrides: dict[str, tuple[float, float]] | None,
    ) -> float:
        """Price only separately evidenced classifier traffic.

        The classifier model is never inferred from the task model.
        """
        if not model or not (input_tokens or output_tokens):
            return 0.0
        from kew.pricing import estimate_cost

        return estimate_cost(
            model=model,
            input_tokens=max(0, input_tokens),
            output_tokens=max(0, output_tokens),
            overrides=overrides,
        )

    def _token_bound_cost(
        self,
        model: str | None,
        overrides: dict[str, tuple[float, float]] | None,
    ) -> float:
        """Accumulated tokens priced at the model's bound; 0.0 when the runner
        used its own default model (nothing to price against)."""
        if model is None:
            return 0.0

        from kew.pricing import estimate_cost

        return estimate_cost(
            model=model,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_creation_tokens=self.cache_creation_tokens,
            cache_read_tokens=self.cache_read_tokens,
            overrides=overrides,
        )
