"""Where a contained dispatch's agent actually runs."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import CalledProcessError
from typing import TYPE_CHECKING, Any, NoReturn

from kew import subprocess_utils
from kew.config import PLACEMENT_LOCAL, PLACEMENT_PREFER_GCP, DispatchConfig
from kew.fleet_placement import (
    LOCAL_SITE,
    FleetOccupancy,
    Placement,
    RunSite,
    gcp_sites,
    place_run,
    read_occupancy,
    resolved_policy,
)
from kew.hosts.errors import HostBusy, HostError
from kew.hosts.remote_dispatch import DISPATCH_RUN_KIND, REMOTE_ARTIFACT_DIR
from kew.run_credentials import launch_environment
from kew.runtime_backend import OPENSHELL_RUNTIME
from kew.sandbox import (
    REFUSAL_PLACEMENT_UNAVAILABLE,
    WALL_CLOCK_LIMIT_SECONDS,
    SandboxRuntimeUnavailable,
    runner_credential_env_vars,
)

if TYPE_CHECKING:  # pragma: no cover - imports for typing only
    from collections.abc import Callable, Iterator

    from kew.credential_issuer import BoundedRunKey
    from kew.dispatch_sandbox import RunnerBudgetLatch
    from kew.hosts.provider import HostProvider
    from kew.hosts.remote_dispatch import RemoteLaunch
    from kew.inference_transport import ResolvedInferenceTransport
    from kew.publication_artifact import Artifact
    from kew.publication_filter import FilterVerdict
    from kew.tracking import DispatchResult

logger = logging.getLogger(__name__)

#: How much of a placement's own explanation is kept as the finalized row's
#: reason.
_REASON_CHARS = 2000


class DispatchPlacementRefused(SandboxRuntimeUnavailable):
    """This dispatch has nowhere to run, so it was never started.

    Raised BEFORE admission: the run has no row, no reservation and no spend.
    Subclasses :class:`~kew.sandbox.SandboxRuntimeUnavailable` so it lands in
    the dispatch's existing **prerequisite-refusal** arm rather than its
    failure arm.
    """

    _DEFAULT_REASON = REFUSAL_PLACEMENT_UNAVAILABLE


class PlacedRunKindRefused(RuntimeError):
    """The admitted run this placement is for is not a dispatch run."""

    #: Recorded on the run row.
    error_category = "remote_host_run_kind_refused"


class RemoteWorkRefused(RuntimeError):
    """A remote placement's work is not a tree kew will publish."""

    #: Recorded on the run row.
    error_category = "remote_host_artifact_refused"


def host_model_credentials(
    runner: str, credential: BoundedRunKey | None = None
) -> dict[str, str]:
    """What a LOCAL contained launch of *runner* would put in its container."""
    environment = launch_environment(os.environ, credential, contained=True)
    return {
        name: value
        for name in runner_credential_env_vars(runner)
        if (value := environment.get(name, ""))
    }


def _bounded_inference_route(
    runner: str, transport: ResolvedInferenceTransport | None
) -> bool:
    """Whether this launch's inference credential is minted per run."""
    from kew.credential_handoff import direct_openrouter_route
    from kew.credential_issuer import INFERENCE_ENV

    declared = runner_credential_env_vars(runner)
    if INFERENCE_ENV not in declared:
        return False
    model = "" if transport is None else transport.model
    direct = transport is None or transport.mode == "direct"
    return direct_openrouter_route(model, declared, direct=direct)


def _unplaceable_remotely(
    config: DispatchConfig,
    runner: str,
    transport: ResolvedInferenceTransport | None,
    run_kind: str,
) -> str | None:
    """Why this launch cannot run on a VM at all, or None when it can."""
    if run_kind != DISPATCH_RUN_KIND:
        return _not_a_dispatch(run_kind)
    if config.sandbox.runtime == OPENSHELL_RUNTIME:
        return (
            f"the sandbox runtime is {OPENSHELL_RUNTIME!r}, whose sandboxes are "
            "created through the gateway on this machine and which has no "
            "container argv an instance's daemon could be handed"
        )
    if transport is not None and transport.sidecar:
        return (
            "this run's inference transport runs a sidecar beside its container "
            "on this machine, which a container on an instance cannot reach"
        )
    if not host_model_credentials(runner) and not _bounded_inference_route(
        runner, transport
    ):
        return (
            f"no {runner} model credential is set in this machine's environment, "
            "and nothing else may carry one to an instance"
        )
    return None


def _not_a_dispatch(run_kind: str) -> str:
    """Why a run of *run_kind* is never placed on an instance."""
    return (
        f"a {run_kind!r} run is never placed on an instance: only a "
        f"{DISPATCH_RUN_KIND!r} run may carry a model credential to one"
    )


def place_contained_dispatch(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    runner: str,
    run_kind: str,
    transport: ResolvedInferenceTransport | None = None,
) -> Placement:
    """Where this dispatch goes, decided before anything is admitted.

    *run_kind* is required and has no default, for the reason
    :func:`~kew.hosts.remote_dispatch.place_dispatch_on_host`'s is: a default
    would resolve the ``dispatch`` policy for whatever launch forgot to say what
    it is. Anything but a dispatch is never placed remotely. A run that cannot be
    placed remotely *at all* (:func:`_unplaceable_remotely`) is sent to this
    machine under ``prefer-gcp`` and refused under a ``gcp`` pin.
    """
    policy = resolved_policy(config, run_kind)
    if policy == PLACEMENT_LOCAL:
        return Placement(LOCAL_SITE, policy, "placement is local")
    blocked = _unplaceable_remotely(config, runner, transport, run_kind)
    if blocked is not None:
        return _here_or_refused(policy, blocked)
    placement, held = _place_on_ledger(config, store, run_kind=run_kind)
    if placement.waits and _swept_dead_rows(store):
        placement, held = _place_on_ledger(config, store, run_kind=run_kind)
    if held and not placed_remotely(placement):
        placement = replace(
            placement,
            reason=f"{placement.reason}; held by another kew job: {', '.join(held)}",
        )
    if placement.waits:
        return _refuse(placement)
    return placement


def _place_on_ledger(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    run_kind: str,
) -> tuple[Placement, list[str]]:
    """One occupancy read, and where it places the run."""
    occupancy, held = _with_held_instances(config, read_occupancy(store))
    return place_run(config, occupancy, run_kind=run_kind), held


def _swept_dead_rows(store: Any) -> bool:  # noqa: ANN401 — RunStore protocol
    """Finalize provably dead ``pending`` rows; whether any were."""
    sweep = getattr(store, "sweep_dead_pending", None)
    if sweep is None:
        return False
    return bool(sweep())


@dataclass(frozen=True)
class HeldPlacement:
    """A placement, and the claim that keeps its instance this run's.

    *provider* is the one whose host lock is held for the instance the
    placement names, and None for a run placed on this machine. The launch has
    to go through THAT object: the claim is re-entrant only for the provider
    and thread holding it.
    """

    placement: Placement
    provider: HostProvider | None = None


@contextmanager
def hold_contained_placement(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    runner: str,
    run_kind: str,
    transport: ResolvedInferenceTransport | None = None,
) -> Iterator[HeldPlacement]:
    """:func:`place_contained_dispatch`, with its instance claimed for the block.

    The chosen instance's host lock is TAKEN here, before admission, and
    held until the block ends.
    """
    with ExitStack() as claims:
        yield _claimed_placement(
            claims,
            config,
            store,
            runner=runner,
            run_kind=run_kind,
            transport=transport,
        )


def _claimed_placement(
    claims: ExitStack,
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    runner: str,
    run_kind: str,
    transport: ResolvedInferenceTransport | None,
) -> HeldPlacement:
    """Decide, and claim what was decided; decide again over a lost claim."""
    lost: list[str] = []
    for _ in range(len(gcp_sites(config)) + 1):
        placement = place_contained_dispatch(
            config, store, runner=runner, run_kind=run_kind, transport=transport
        )
        if not placed_remotely(placement):
            return HeldPlacement(placement)
        site = placement.site or LOCAL_SITE
        provider = provider_for(config, site)
        try:
            claims.enter_context(provider.claim())
        except HostBusy:
            lost.append(site.label())
            continue
        return HeldPlacement(placement, provider)
    reason = f"every claimed instance was taken by another kew job: {', '.join(lost)}"
    return HeldPlacement(_here_or_refused(resolved_policy(config, run_kind), reason))


def _here_or_refused(policy: str, reason: str) -> Placement:
    """This machine under ``prefer-gcp``; the pre-admission refusal under a pin."""
    if policy == PLACEMENT_PREFER_GCP:
        return Placement(LOCAL_SITE, policy, reason)
    return _refuse(Placement(None, policy, reason))


def require_local_placement(config: DispatchConfig, *, run_kind: str) -> Placement:
    """The placement of a contained launch that can only ever run HERE.

    Asked before admission, so a pin is refused with no row written, and a
    ``prefer-gcp`` policy runs here.
    """
    policy = resolved_policy(config, run_kind)
    if policy == PLACEMENT_LOCAL:
        return Placement(LOCAL_SITE, policy, "placement is local")
    reason = (
        _not_a_dispatch(run_kind)
        if run_kind != DISPATCH_RUN_KIND
        else "this launch path runs its container on this machine only"
    )
    return _here_or_refused(policy, reason)


def _with_held_instances(
    config: DispatchConfig, occupancy: FleetOccupancy
) -> tuple[FleetOccupancy, list[str]]:
    """*occupancy*, with every instance another kew job holds counted full.

    Returns the held instances' labels too, so the reason names them.
    """
    cap = config.hosts.gcp.max_runs
    held = [
        site
        for site in gcp_sites(config)
        if occupancy.on(site) < cap and provider_for(config, site).held_by_a_job()
    ]
    if not held:
        return occupancy, []
    per_site = {**occupancy.per_site, **dict.fromkeys(held, cap)}
    return FleetOccupancy(per_site), [site.label() for site in held]


def placed_remotely(placement: Placement) -> bool:
    """Whether this placement puts the agent on an instance rather than here."""
    return not (placement.site or LOCAL_SITE).is_local


def _refuse(placement: Placement) -> NoReturn:
    """Raise the pre-admission refusal for a placement that found nowhere."""
    raise DispatchPlacementRefused(
        f"this dispatch was not started: {placement.reason} "
        f"(placement policy {placement.policy!r})"
    )


def provider_for(config: DispatchConfig, site: RunSite) -> HostProvider:
    """The host provider bound to the instance *site* names."""
    from kew.hosts import provider_on_instance

    return provider_on_instance(config, provider=site.host, instance=site.instance)


class _Relayed:
    """The local stream fold, plus whether the agent itself ever spoke.

    Everything runs on the CALLING thread. The ledger is one SQLite connection
    owned by the dispatch, and a relay on a worker thread would have the
    placement write its own run row from the wrong one.

    :attr:`observed` is the remote equivalent of the daemon's launch signal: a
    line the agent wrote is proof its container ran, and silence is UNKNOWN
    rather than "it never started".

    The claim-launch marker rides on that same proof. The first relayed line is
    the earliest moment an instance's container is known to be running, and
    :meth:`deliver` is idempotent so the caller can fire it for a container
    that ran silently without firing it twice.
    """

    def __init__(
        self,
        fold: Callable[[str], None],
        on_launch: Callable[[], None] | None = None,
        budget: RunnerBudgetLatch | None = None,
    ) -> None:
        self._fold = fold
        self._on_launch = on_launch
        self.observed = False
        self.launched = False
        # Reads every protocol line for the runner's own budget stop.
        self.budget = budget

    def deliver(self) -> None:
        """Deliver the claim-launch marker, once, for a container that ran."""
        from kew.dispatch_core import _invoke_launch

        if self.launched:
            return
        self.launched = True
        _invoke_launch(self._on_launch)

    def __call__(self, line: str) -> None:
        self.observed = True
        # Before the fold, not after: the marker is the claim's, and a line
        # the agent wrote is the proof its container is running.
        self.deliver()
        if self.budget is not None and line.lstrip().startswith("{"):
            self.budget.observe(line)
        # Newline-stripped, as a local container's pipe gives it: the relay
        # reads whole lines off the ssh session and keeps their terminator.
        self._fold(line.rstrip("\n"))


def _materialize_remote_work(
    checkout_dir: Path, *, base_sha: str, artifact_dir: Path, index_file: Path
) -> str:
    """Write the instance's finished work into the OPERATOR's run checkout.

    Untracked files the artifact does not name are left alone.
    """
    from kew.publication_apply import ApplyFailed, apply_to_tree
    from kew.publication_artifact import ArtifactRejected, read_artifact
    from kew.publication_materialize import MaterializeRefused, write_tree_bytes

    try:
        artifact = read_artifact(artifact_dir)
        if artifact.base_sha != base_sha:
            raise RemoteWorkRefused(
                f"the instance returned work against base {artifact.base_sha!r} "
                f"but this run was cut from {base_sha!r}, so applying it would "
                "publish a tree the agent never produced"
            )
        verdict = _filter_remote_work(
            checkout_dir, base_sha=base_sha, artifact=artifact
        )
        # A flagged entry IS written — ``reviewed=True`` is not a person's
        # approval here but the local publication's own filter holding it for
        # one, downstream.
        tree = apply_to_tree(
            checkout_dir,
            base_sha=base_sha,
            approved=verdict.approved(reviewed=True),
            deletions=verdict.deletions(reviewed=True),
            content=artifact.content,
            index_file=index_file,
        )
        _scan_remote_work(checkout_dir, base_sha=base_sha, tree=tree)
        write_tree_bytes(checkout_dir, base_sha=base_sha, tree=tree)
    except (
        ArtifactRejected,
        ApplyFailed,
        MaterializeRefused,
        OSError,
        CalledProcessError,
    ) as exc:
        raise RemoteWorkRefused(
            f"the work returned by the instance could not be written into "
            f"{checkout_dir}: {exc}"
        ) from exc
    return tree


def _filter_remote_work(
    checkout_dir: Path, *, base_sha: str, artifact: Artifact
) -> FilterVerdict:
    """Refuse placed work the publication filter refuses, before any write.

    Review flags are NOT refusals: that work is written.

    Returns the verdict, whose entries and deletions — not the artifact's —
    are what gets written.
    """
    from kew.publication_filter import filter_artifact

    existing = _base_modes(checkout_dir, base_sha)
    verdict = filter_artifact(
        artifact, existing_modes=existing, destination_paths=existing.keys()
    )
    if verdict.refused:
        reasons = "; ".join(
            f"{r.path}: {r.rule} ({r.detail})" for r in verdict.rejections
        )
        raise RemoteWorkRefused(
            "refusing the work returned by the instance: the publication "
            f"filter refused {reasons}"
        )
    return verdict


def _base_modes(checkout_dir: Path, base_sha: str) -> dict[str, str]:
    """Every path in *base_sha*'s tree with its mode, read with no driver."""
    from kew.publication_apply import inert_git_env

    listing = subprocess_utils.run(
        ["git", "ls-tree", "-r", "-z", f"{base_sha}^{{tree}}"],
        cwd=checkout_dir,
        check=True,
        env=inert_git_env(),
    ).stdout
    modes: dict[str, str] = {}
    for record in listing.split("\0"):
        meta, _, path = record.partition("\t")
        if meta and path:
            modes[path] = meta.split()[0]
    return modes


#: The identity of the throwaway commit the placed work is scanned as.
_SCAN_IDENTITY = {
    "GIT_AUTHOR_NAME": "kew",
    "GIT_AUTHOR_EMAIL": "kew@invalid.local",
    "GIT_COMMITTER_NAME": "kew",
    "GIT_COMMITTER_EMAIL": "kew@invalid.local",
}


def _scan_remote_work(checkout_dir: Path, *, base_sha: str, tree: str) -> None:
    """Refuse placed work that carries a credential, before the checkout sees it."""
    from kew.publication_apply import inert_git_env
    from kew.publication_scan import (
        OutputScanError,
        OutputScanTarget,
        output_scan_values,
        scan_output,
    )

    # Unsigned: ``commit.gpgSign`` would run ``gpg.program`` (or wait on a
    # pinentry prompt) for a commit nothing ever publishes.
    head = subprocess_utils.run(
        [
            "git",
            "commit-tree",
            "--no-gpg-sign",
            tree,
            "-p",
            base_sha,
            "-m",
            "kew placed-work scan",
        ],
        cwd=checkout_dir,
        check=True,
        env=inert_git_env(**_SCAN_IDENTITY),
    ).stdout.strip()
    target = OutputScanTarget(
        repository=checkout_dir, base_sha=base_sha, head_sha=head, env=inert_git_env()
    )
    try:
        scan = scan_output(target, output_scan_values())
    except OutputScanError as exc:
        raise RemoteWorkRefused(
            "the work returned by the instance could not be secret-scanned, so "
            f"it is not written into {checkout_dir}: {exc}"
        ) from exc
    if scan.verdict != "clean":
        raise RemoteWorkRefused(
            "refusing the work returned by the instance: the output secret "
            f"scan found {scan.describe()}"
        )


@dataclass(frozen=True)
class RemoteInputs:
    """Everything a remote placement needs that is not the config or the store."""

    run_id: str
    runner: str
    slug: str
    model: str
    #: The image TAG, never this machine's immutable id.
    image_tag: str
    checkout_dir: Path
    #: The commit the operator machine observed in that checkout before launch.
    #: What the instance extracts against and what the artifact must name.
    base_sha: str
    log_file: Path
    #: Host-owned directory the bundle and the returned artifact live under.
    #: Never inside the checkout, which is what gets bundled.
    scratch: Path
    #: The kind the caller admitted this run as.
    run_kind: str
    transport: ResolvedInferenceTransport | None = None
    #: This run's bounded, per-run, spend-capped inference key, or None when
    #: the route mints none.
    credential: BoundedRunKey | None = None
    #: What the ``dispatch_remote_launch`` audit event files this launch under.
    issue_num: int | None = None
    item_id: str | None = None
    repo: str | None = None


def _remote_arguments(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    inputs: RemoteInputs,
    on_line: Callable[[str], None],
    workspace: Path,
    attest_launch: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """The standing arguments one remote placement is made with."""
    return {
        "config": config,
        "checkout_dir": inputs.checkout_dir,
        "workspace": workspace,
        "image": inputs.image_tag,
        "runner": inputs.runner,
        "slug": inputs.slug,
        "model": inputs.model,
        "base_sha": inputs.base_sha,
        "run_kind": inputs.run_kind,
        "transport": inputs.transport,
        "credentials": host_model_credentials(inputs.runner, inputs.credential),
        "timeout_seconds": WALL_CLOCK_LIMIT_SECONDS,
        "on_line": on_line,
        "store": store,
        "run_id": inputs.run_id,
        "attest_launch": _launch_attestation(store, inputs, attest_launch),
    }


def _launch_attestation(
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    inputs: RemoteInputs,
    attest_launch: Callable[[str], None] | None,
) -> Callable[[RemoteLaunch], None]:
    """What a placement attests once its launch is resolved and not yet run.

    Two records, in this order. The caller's containment boundary first, from
    the instance's image ID and nothing else of the launch record.

    Then the ``dispatch_remote_launch`` audit event
    (:func:`~kew.hosts.remote_dispatch.record_remote_launch`).
    """
    from kew.hosts.remote_dispatch import record_remote_launch

    def attest(launch: RemoteLaunch) -> None:
        if attest_launch is not None:
            attest_launch(launch.image_id)
        record_remote_launch(
            store,
            launch,
            run_id=inputs.run_id,
            issue_num=inputs.issue_num,
            item_id=inputs.item_id,
            repo=inputs.repo,
        )

    return attest


def run_placed_dispatch(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    placement: Placement,
    inputs: RemoteInputs,
    result: DispatchResult,
    local_launch: Callable[[], int],
    on_launch: Callable[[], None] | None = None,
    attest_launch: Callable[[str], None] | None = None,
    provider: HostProvider | None = None,
) -> int:
    """Run this dispatch's agent where *placement* put it, and return its exit.

    A local placement is *local_launch* and nothing else. Neither callback
    fires on that path: *local_launch* owns both.

    *on_launch* is the claim-launch marker and fires only once the instance's
    container is known to be running — the first relayed line, or a clean
    outcome for a container that relayed nothing. *attest_launch* receives the
    instance's immutable image ID before the container is launched.

    Every way a remote placement ends without a verdict — an unreachable
    instance, a lost session, a pre-emption, work that could not be written
    back — becomes a non-zero exit carrying its own ``error_category`` on
    *result*.

    *provider* is the one :func:`hold_contained_placement` claimed the
    instance with, so the launch re-enters that claim rather than contending
    with it; omitted, one is built for the placement's site.
    """
    site = placement.site or LOCAL_SITE
    if site.is_local:
        return local_launch()
    logger.info(
        "placing dispatch %s on %s: %s", inputs.run_id, site.label(), placement.reason
    )
    try:
        _require_dispatch_row(store, inputs)
        return _run_on_host(
            config,
            store,
            site=site,
            inputs=inputs,
            result=result,
            on_launch=on_launch,
            attest_launch=attest_launch,
            provider=provider,
        )
    except (HostError, RemoteWorkRefused, PlacedRunKindRefused) as exc:
        return _failed_placement(result, site, exc)


def _require_dispatch_row(
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    inputs: RemoteInputs,
) -> None:
    """Refuse a placement whose admitted row is not a dispatch run."""
    row = store.get(inputs.run_id)
    admitted = None if row is None else row.run_kind
    if admitted == inputs.run_kind == DISPATCH_RUN_KIND:
        return
    raise PlacedRunKindRefused(
        f"run {inputs.run_id} was admitted as {admitted!r} and launched as "
        f"{inputs.run_kind!r}; only a {DISPATCH_RUN_KIND!r} run may carry a "
        "model credential to an instance, so nothing was placed"
    )


def _failed_placement(result: DispatchResult, site: RunSite, exc: Exception) -> int:
    """Record a placement that reached no verdict, as a failed execution."""
    result.error_category = getattr(exc, "error_category", "") or "remote_host_failed"
    result.containment_refusal = getattr(exc, "containment_refusal", "")
    result.stop_reason = f"{site.label()}: {exc}"[:_REASON_CHARS]
    result.exit_code = 1
    logger.warning("the dispatch placed on %s did not finish: %s", site.label(), exc)
    return 1


def _run_on_host(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    site: RunSite,
    inputs: RemoteInputs,
    result: DispatchResult,
    on_launch: Callable[[], None] | None,
    attest_launch: Callable[[str], None] | None = None,
    provider: HostProvider | None = None,
) -> int:
    """One placed dispatch: relay it, then bring its work onto this machine."""
    provider = provider or provider_for(config, site)
    inputs.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    workspace = Path(
        tempfile.mkdtemp(prefix=f"placed-{inputs.slug}-", dir=inputs.scratch)
    )
    try:
        exit_code = _relay_placed_dispatch(
            config,
            store,
            inputs=inputs,
            provider=provider,
            result=result,
            workspace=workspace,
            on_launch=on_launch,
            attest_launch=attest_launch,
        )
        if exit_code == 0:
            tree = _materialize_remote_work(
                inputs.checkout_dir,
                base_sha=inputs.base_sha,
                artifact_dir=workspace / REMOTE_ARTIFACT_DIR,
                index_file=workspace / "apply-index",
            )
            logger.info(
                "the work placed on %s is now tree %s in %s",
                site.label(),
                tree,
                inputs.checkout_dir,
            )
        return exit_code
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _relay_placed_dispatch(
    config: DispatchConfig,
    store: Any,  # noqa: ANN401 — the RunStore protocol; kept loose for fakes
    *,
    inputs: RemoteInputs,
    provider: HostProvider,
    result: DispatchResult,
    workspace: Path,
    on_launch: Callable[[], None] | None = None,
    attest_launch: Callable[[str], None] | None = None,
) -> int:
    """Place the dispatch, folding its stream through the LOCAL consumer.

    The claim-launch marker is delivered from the relay, never ahead of it.
    """
    from kew.dispatch_sandbox import (
        RunnerBudgetLatch,
        classify_runner_budget_stop,
        sandbox_log_fold,
    )
    from kew.hosts.remote_dispatch import place_dispatch_on_host
    from kew.pricing import build_pricing_overrides

    inputs.log_file.parent.mkdir(parents=True, exist_ok=True)
    with sandbox_log_fold(
        inputs.log_file,
        store,
        inputs.run_id,
        model=inputs.model,
        overrides=build_pricing_overrides(config.pricing.overrides),
        runner=inputs.runner,
    ) as fold:
        relayed = _Relayed(fold, on_launch, RunnerBudgetLatch(inputs.runner, config))
        try:
            placed = place_dispatch_on_host(
                provider,
                **_remote_arguments(
                    config,
                    store,
                    inputs=inputs,
                    on_line=relayed,
                    workspace=workspace,
                    attest_launch=attest_launch,
                ),
            )
        finally:
            result.launched = True if relayed.observed else None
    relayed.deliver()
    if placed.release_error:
        # The verdict stands; the VM that may still be billing is said where
        # the operator reads this run, not only in a logger.
        logger.error("run %s: %s", inputs.run_id, placed.release_error)
        with inputs.log_file.open("a", encoding="utf-8") as log:
            log.write(f"kew: {placed.release_error}\n")
    result.exit_code = placed.exit_code
    # No governor watches a placed run; its own run cap is the only stop.
    classify_runner_budget_stop(relayed.budget, result)
    return placed.exit_code
