"""Local placement coordination for contained dispatches."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kew.config import PLACEMENT_LOCAL, DispatchConfig
from kew.fleet_placement import LOCAL_SITE, Placement, resolved_policy
from kew.sandbox import REFUSAL_PLACEMENT_UNAVAILABLE, SandboxRuntimeUnavailable

if TYPE_CHECKING:  # pragma: no cover - imports for typing only
    from kew.credential_issuer import BoundedRunKey
    from kew.hosts.provider import HostProvider
    from kew.inference_transport import ResolvedInferenceTransport
    from kew.tracking import DispatchResult

DISPATCH_RUN_KIND = "dispatch"


class DispatchPlacementRefused(SandboxRuntimeUnavailable):
    """Raised before admission when a dispatch has no valid placement."""

    _DEFAULT_REASON = REFUSAL_PLACEMENT_UNAVAILABLE


@dataclass(frozen=True)
class HeldPlacement:
    """A resolved placement and optional host provider claim."""

    placement: Placement
    provider: HostProvider | None = None


@dataclass(frozen=True)
class RemoteInputs:
    """Launch metadata passed through :func:`run_placed_dispatch`."""

    run_id: str
    runner: str
    slug: str
    model: str
    image_tag: str
    checkout_dir: Path
    base_sha: str
    log_file: Path
    scratch: Path
    run_kind: str
    transport: ResolvedInferenceTransport | None = None
    credential: BoundedRunKey | None = None
    issue_num: int | None = None
    item_id: str | None = None
    repo: str | None = None


def place_contained_dispatch(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 - RunStore protocol
    *,
    runner: str,
    run_kind: str,
    transport: ResolvedInferenceTransport | None = None,
) -> Placement:
    """Resolve placement for a contained dispatch (local-only)."""
    del store, runner, transport
    policy = resolved_policy(config, run_kind)
    if policy == PLACEMENT_LOCAL:
        return Placement(LOCAL_SITE, policy, "placement is local")
    raise DispatchPlacementRefused(
        f"this dispatch was not started: {policy!r} is not a supported placement"
    )


@contextmanager
def hold_contained_placement(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 - RunStore protocol
    *,
    runner: str,
    run_kind: str,
    transport: ResolvedInferenceTransport | None = None,
) -> Iterator[HeldPlacement]:
    """Yield the resolved local placement for the duration of the block."""
    yield HeldPlacement(
        place_contained_dispatch(
            config, store, runner=runner, run_kind=run_kind, transport=transport
        )
    )


def require_local_placement(config: DispatchConfig, *, run_kind: str) -> Placement:
    """Verify that *run_kind* resolves to local placement."""
    policy = resolved_policy(config, run_kind)
    if policy == PLACEMENT_LOCAL:
        return Placement(LOCAL_SITE, policy, "placement is local")
    raise DispatchPlacementRefused(
        f"this dispatch was not started: {policy!r} is not a supported placement"
    )


def placed_remotely(placement: Placement) -> bool:
    """Return whether *placement* targets a non-local site."""
    return not (placement.site or LOCAL_SITE).is_local


def run_placed_dispatch(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 - RunStore protocol
    *,
    placement: Placement,
    inputs: RemoteInputs,
    result: DispatchResult,
    local_launch: Callable[[], int],
    on_launch: Callable[[], None] | None = None,
    attest_launch: Callable[[str], None] | None = None,
    provider: HostProvider | None = None,
) -> int:
    """Execute the dispatch locally via *local_launch*."""
    del config, store, placement, inputs, result, on_launch, attest_launch, provider
    return local_launch()
