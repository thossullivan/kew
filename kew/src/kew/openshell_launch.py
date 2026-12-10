"""The OpenShell launch lifecycle: create, upload, exec, delete."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from kew import work_dirs
from kew.openshell import (
    TERMINAL_STATUSES,
    OpenShellClient,
    OpenShellError,
    OpenShellExec,
    OpenShellNotFound,
    OpenShellOutcomeUnknown,
)
from kew.openshell_egress import (
    DISPATCH_FLOW,
    LAUNCHER_PATH,
    REVIEW_FLOW,
    PinnedPolicy,
    materialized_policy,
)
from kew.runtime_names import OPENSHELL_RUNTIME
from kew.sandbox import (
    CHECKOUT_QUOTA_BYTES,
    CHECKOUT_QUOTA_ENTRIES,
    HOST_FREE_SPACE_FLOOR_BYTES,
    TRANSCRIPT_BYTE_CAP,
    WALL_CLOCK_LIMIT_SECONDS,
    WATCHDOG_INTERVAL_SECONDS,
    ContainerHandle,
    KillStatus,
    checkout_usage,
)

if TYPE_CHECKING:
    from kew.config import DispatchConfig, SandboxConfig
    from kew.credential_issuer import BoundedRunKey
    from kew.dispatch_admission import PendingAdmission
    from kew.openshell_checkout import CheckoutRealization
    from kew.run_store import RunStore

logger = logging.getLogger(__name__)

#: Where the checkout is uploaded, and the exec's working directory. Fixed by
#: the in-sandbox launcher's contract, not by preference.
CHECKOUT_PATH = "/work"

#: What a recovery download did to the HOST checkout:
#:
#: ``"merged"``
#:     The sandbox's checkout is on the host. The only verdict that deletes the
#:     sandbox and attests ``checkout_recovered``.
#: ``"unmerged"``
#:     Nothing arrived; the host checkout is exactly as it was. The sandbox is
#:     kept so the work can be fetched by hand.
#: ``"part_merged"``
#:     The merge failed part-way: the host checkout holds some of the sandbox's
#:     files and not the rest. The sandbox is kept — it still has the whole
#:     copy.
CheckoutMerge = Literal["merged", "unmerged", "part_merged"]

#: Sandbox names are ``kew-<run slug>-<run token>``.
SANDBOX_NAME_PREFIX = "kew-"

#: Hex digits of :func:`sandbox_run_token` a sandbox name carries.
SANDBOX_RUN_TOKEN_LENGTH = 12

#: The attribute a launch unwind sets on its in-flight error when the sandbox
#: it created could not be confirmed deleted. Its value is the sandbox name.
UNRELEASED_SANDBOX_ATTR = "openshell_unreleased_sandbox"

#: Labels carried on every sandbox kew creates.
RUN_LABEL = "kew.run"
RUNNER_LABEL = "kew.runner"
#: Which boundary this sandbox is — ``dispatch`` or ``review``.
FLOW_LABEL = "kew.flow"

#: The program the launcher execs, per runner.
RUNNER_PROGRAMS: dict[str, str] = {
    "claude-code": "claude",
    "codex": "codex",
    "opencode": "opencode",
}

#: Where every governed runner shim lives in the agent images.
RUNNER_PROGRAM_DIR = "/usr/bin"

#: Every spelling of "which model" the runners' ``container_args`` produce. One
#: of them MUST be in the exec argv.
MODEL_FLAGS = ("--model", "-m")


class OpenShellLaunchRefused(RuntimeError):
    """kew refuses to launch this dispatch into an OpenShell sandbox.

    Raised before any sandbox exists.
    """


#: Why a sidecar Switchyard topology has no launch path on this runtime.
SIDECAR_LAUNCH_REFUSAL = (
    "a sidecar Switchyard worker is a docker topology; the OpenShell runtime "
    "has no launch path for it. Route this dispatch through "
    '[inference_transport] mode = "direct", or set [sandbox] runtime = '
    '"docker" to keep the sidecar.'
)

#: Why a caller that launches its agent as a container argv has no launch path
#: on this runtime.
ARGV_LAUNCH_REFUSAL = (
    "this flow runs its agent as a container command line, and an OpenShell "
    "sandbox is reached through the gateway rather than a command line. Set "
    '[sandbox] runtime = "docker" (or "podman") to contain this flow — the '
    "one remedy that clears this refusal for every flow. [sandbox] "
    "allow_uncontained_flows = true admits a host run for kew review and kew "
    "resolve only; kew ci-fix and an epic's plan run resolve through the "
    "dispatch admission, which has no host fallback, and refuse whatever it "
    "says."
)


#: Why a Switchyard transport WITHOUT a sidecar has no launch path here
#: either.
SWITCHYARD_LAUNCH_REFUSAL = (
    "a Switchyard transport routes the agent through an endpoint this runtime "
    "cannot deliver: the OpenShell exec carries no endpoint override, and the "
    "packaged egress policy permits the runner's upstream host only. Route "
    'this dispatch through [inference_transport] mode = "direct", or set '
    '[sandbox] runtime = "docker" (or "podman") to keep Switchyard.'
)


def is_openshell(config: SandboxConfig) -> bool:
    """Whether this sandbox configuration launches through the gateway."""
    return config.runtime == OPENSHELL_RUNTIME


def gateway_launch_refusal(
    *, sidecar: bool, gateway_launch: bool, direct: bool
) -> str | None:
    """Why the gateway cannot launch THIS dispatch shape, or ``None`` when it can.

    ``direct`` is :func:`kew.inference_transport.direct_route` — false for
    every Switchyard transport, sidecar or not.
    """
    if sidecar:
        return SIDECAR_LAUNCH_REFUSAL
    if not gateway_launch:
        return ARGV_LAUNCH_REFUSAL
    if not direct:
        return SWITCHYARD_LAUNCH_REFUSAL
    return None


#: Where the in-sandbox launcher records the agent's pid and kernel start time
#: before it execs the agent (``kew-openshell-launch``).
AGENT_EXEC_MARKER = "/tmp/kew-agent.exec"  # nosec B108 - a path inside the sandbox

#: The line :data:`AGENT_EXEC_PROBE` answers with: ``running``, ``ended`` or
#: ``absent`` (no marker was ever written).
AGENT_EXEC_STATE_PREFIX = "KEW_AGENT_EXEC"

#: Asks the sandbox whether the agent the marker names is still that process.
#: Field 22 of ``/proc/<pid>/stat`` is the start time; the fields are counted
#: after the ``comm`` field's closing parenthesis, which may contain spaces.
AGENT_EXEC_PROBE = (
    f"m={AGENT_EXEC_MARKER}; p={AGENT_EXEC_STATE_PREFIX}; "
    'if ! read -r pid start < "$m" 2>/dev/null; then echo "$p absent"; exit 0; fi; '
    'if ! read -r stat < "/proc/$pid/stat" 2>/dev/null; then '
    'echo "$p ended"; exit 0; fi; '
    "rest=${stat##*) }; set -- $rest; state=$1; shift 19; "
    'if [ "$state" != Z ] && [ -n "$start" ] && [ "$1" = "$start" ]; '
    'then echo "$p running"; else echo "$p ended"; fi'
)

AgentExecState = Literal["running", "ended", "unknown"]


def agent_exec_state(client: OpenShellClient, name: str) -> AgentExecState:
    """Is the agent this sandbox's launcher exec'd still running in it?

    Only ``ended`` licenses a recovery; anything the sandbox could not state is
    ``unknown``. A sandbox with no marker at all reads ``ended``.
    """
    try:
        output = client.sandbox_run(
            name, workdir="/", argv=("/bin/sh", "-c", AGENT_EXEC_PROBE)
        )
    except (OpenShellError, ValueError) as exc:
        logger.warning(
            "openshell sandbox %s could not say whether its agent is running (%s)",
            name,
            exc,
        )
        return "unknown"
    for line in output.splitlines():
        words = line.split()
        if len(words) == 2 and words[0] == AGENT_EXEC_STATE_PREFIX:
            if words[1] == "running":
                return "running"
            if words[1] in {"ended", "absent"}:
                return "ended"
    logger.warning("openshell sandbox %s answered its exec probe with nothing", name)
    return "unknown"


def sandbox_run_token(project: str, run_id: str) -> str:
    """A short digest binding a sandbox name to one project's one run."""
    digest = hashlib.sha256(f"{project}\0{run_id}".encode()).hexdigest()
    return digest[:SANDBOX_RUN_TOKEN_LENGTH]


def sandbox_name(slug: str, *, project: str, run_id: str) -> str:
    """The gateway name for one run's sandbox."""
    if not run_id.strip():
        raise ValueError("an openshell sandbox name needs the run id it belongs to")
    token = sandbox_run_token(project, run_id)
    return f"{SANDBOX_NAME_PREFIX}{slug}-{token}"


def runner_program(runner: str) -> str:
    """The absolute governed path the in-sandbox launcher execs for ``runner``."""
    try:
        return f"{RUNNER_PROGRAM_DIR}/{RUNNER_PROGRAMS[runner]}"
    except KeyError:
        raise OpenShellLaunchRefused(
            f"runner {runner!r} has no program on the OpenShell runtime; "
            f"this build launches {', '.join(sorted(RUNNER_PROGRAMS))}"
        ) from None


def require_launchable_runner(runner: str, *, flow: str = DISPATCH_FLOW) -> str:
    """Return ``runner`` once this build can launch it through the gateway.

    ``flow`` selects WHICH policy must be packaged.
    """
    runner_program(runner)
    runner_policy_path(runner, flow=flow)
    return runner


def launchable_runner_refusal(runner: str) -> str | None:
    """Why this build cannot launch ``runner`` here, or ``None`` when it can."""
    try:
        require_launchable_runner(runner)
    except OpenShellLaunchRefused as exc:
        return str(exc)
    return None


def policy_flow_for_run_kind(run_kind: str) -> str:
    """Which OpenShell boundary one run KIND launches into."""
    from kew.run_store import ADVERSARIAL_REVIEW_RUN_KIND

    return REVIEW_FLOW if run_kind == ADVERSARIAL_REVIEW_RUN_KIND else DISPATCH_FLOW


def runner_policy_path(runner: str, *, flow: str = DISPATCH_FLOW) -> Path:
    """The packaged OpenShell policy governing ``runner``'s egress on ``flow``.

    Refused rather than defaulted when absent: a sandbox created with no policy
    is a sandbox with no egress enforcement, which reads like containment and
    governs nothing.

    ``flow`` is the launch this sandbox is for, not a property of the runner.
    """
    from kew.openshell_egress import EgressProbeError, openshell_policy_path

    try:
        return openshell_policy_path(runner, flow=flow)
    except EgressProbeError as exc:
        raise OpenShellLaunchRefused(
            f"no OpenShell {flow} policy for runner {runner!r} ({exc}); a "
            "sandbox created without one would enforce no egress rule at all"
        ) from exc


def pin_runner_policy(runner: str, *, flow: str = DISPATCH_FLOW) -> PinnedPolicy:
    """Read the policy a launch is created under, once, refusing an absent one."""
    path = runner_policy_path(runner, flow=flow)
    try:
        return PinnedPolicy(path=path, data=path.read_bytes())
    except OSError as exc:
        raise OpenShellLaunchRefused(
            f"the OpenShell {flow} policy at {path} could not be read ({exc})"
        ) from exc


def require_launch_certification(
    store: RunStore | None,
    *,
    gateway: OpenShellClient,
    image: str,
    runner: str,
    policy: PinnedPolicy,
    flow: str,
) -> None:
    """Refuse a create unless a certification matches what it will launch."""
    from kew.credential_surface import exception_text
    from kew.sandbox import require_openshell_boundary_match

    remedy = (
        f"Run `kew sandbox certify --runtime {OPENSHELL_RUNTIME} --runner "
        f"{runner} --flow {flow}` against this gateway, then dispatch again."
    )
    if store is None:
        raise OpenShellLaunchRefused(
            f"no ledger is available to match the {OPENSHELL_RUNTIME} {flow} "
            f"egress certification against the policy this launch would run. "
            f"{remedy}"
        )
    try:
        require_openshell_boundary_match(
            store, image_id=image, policy_sha256=policy.sha256, client=gateway
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise OpenShellLaunchRefused(
            f"{exception_text(exc)} — the {flow} policy this launch would run "
            f"(sha256:{policy.sha256}) on this gateway is not a boundary a "
            f"certification proved. {remedy}"
        ) from exc


def require_model_flag(argv: Sequence[str], runner: str) -> tuple[str, ...]:
    """Return ``argv`` once it is proven to name a model, else refuse."""
    named = {part.partition("=")[0] for part in argv}
    if named.isdisjoint(MODEL_FLAGS):
        raise OpenShellLaunchRefused(
            f"the OpenShell exec for runner {runner!r} names no model "
            f"({' / '.join(MODEL_FLAGS)}); the routed model would be replaced "
            "by the runner CLI's own default"
        )
    return tuple(argv)


def exec_argv(runner: str, nonce: str, agent_args: Sequence[str]) -> tuple[str, ...]:
    """The full ``sandbox exec`` command: launcher, nonce, program, agent args."""
    return (
        LAUNCHER_PATH,
        nonce,
        runner_program(runner),
        *require_model_flag(agent_args, runner),
    )


class OpenShellSandboxHandle(ContainerHandle):
    """A :class:`~kew.sandbox.ContainerHandle` whose container is a sandbox.

    The calls that name a container are replaced by their gateway spelling, and
    they all funnel into ONE idempotent delete.
    """

    def __init__(
        self,
        exec_handle: OpenShellExec,
        *,
        client: OpenShellClient,
        name: str,
        identity: str,
        startup_nonce: str,
        host_checkout_dir: Path | None = None,
        wall_clock_seconds: float = WALL_CLOCK_LIMIT_SECONDS,
        transcript_byte_cap: int = TRANSCRIPT_BYTE_CAP,
        now: Callable[[], float] = time.monotonic,
        watchdog_interval_seconds: float = WATCHDOG_INTERVAL_SECONDS,
    ) -> None:
        super().__init__(
            exec_handle.process,
            name,
            OPENSHELL_RUNTIME,
            # None, deliberately: the checkout quota walks a HOST directory,
            # and on this runtime the agent writes to an uploaded copy inside
            # the sandbox, so that walk would report a figure which cannot move.
            checkout_dir=None,
            wall_clock_seconds=wall_clock_seconds,
            transcript_byte_cap=transcript_byte_cap,
            now=now,
            watchdog_interval_seconds=watchdog_interval_seconds,
            startup_nonce=startup_nonce,
        )
        self._client = client
        self._sandbox_identity = identity
        self._delete_lock = threading.Lock()
        self._deleted = False
        # The HOST checkout this sandbox was uploaded from — kept so the work
        # can be brought back beside it.
        self._host_checkout_dir = host_checkout_dir
        self._realize_lock = threading.Lock()
        self._realization: CheckoutRealization | None = None
        # The denial log, read once. A separate lock from the realization's
        # because the realization READS it while holding its own, and the
        # delete reads it while holding the delete lock.
        self._denial_lock = threading.Lock()
        self._denials: tuple[str, ...] | None = None

    @property
    def sandbox_identity(self) -> str:
        """The gateway's own id for this sandbox, as ``sandbox get`` gave it."""
        return self._sandbox_identity

    @property
    def realization(self) -> CheckoutRealization | None:
        """This run's realized checkout, or None before anything realized it."""
        return self._realization

    def realize_checkout(self) -> CheckoutRealization | None:
        """Bring the agent's work back to the host, once.

        None when this handle was given no host checkout to realize beside.
        Never raises: the refusal travels on the returned
        :class:`~kew.openshell_checkout.CheckoutRealization`.
        """
        from kew.openshell_checkout import (
            realize_sandbox_checkout,
            released_realization,
        )

        with self._realize_lock:
            if self._host_checkout_dir is None or self._realization is not None:
                return self._realization
            denials = self._preserve_denials()
            if self._deleted:
                # A path that ended the workload by DELETING the sandbox got
                # here: there is nothing left to download from.
                self._realization = released_realization(self._name, denials)
                return self._realization
            self._realization = realize_sandbox_checkout(
                self._client,
                self._name,
                checkout_dir=self._host_checkout_dir,
                denials=denials,
            )
            return self._realization

    def _preserve_denials(self) -> tuple[str, ...]:
        """Read the sandbox's denial log once, while it still exists.

        Nothing is read for a handle with no host checkout to realize beside.
        """
        from kew.openshell_checkout import collect_denials

        with self._denial_lock:
            if self._host_checkout_dir is None:
                return ()
            if self._denials is None:
                self._denials = collect_denials(self._client, self._name)
            return self._denials

    def kill(self) -> KillStatus:
        """Delete the sandbox, which is how a workload is ended here."""
        return self._delete()

    def remove(self) -> bool:
        """Already done by :meth:`kill`: one gateway call ends and removes."""
        return self._delete() is KillStatus.ACCEPTED

    def cleanup_identity(self) -> None:
        """The hook the normal path runs — here it realizes, then releases.

        A delete that could not be confirmed is NOT swallowed into a finished
        run: :attr:`released` stays false.
        """
        try:
            self.realize_checkout()
        finally:
            status = self._delete()
            if status is not KillStatus.ACCEPTED:
                logger.error(
                    "openshell sandbox %s was not confirmed deleted (%s); its "
                    "run is kept pending until it is",
                    self._name,
                    status.value,
                )

    def _cache_container_id(self) -> None:
        """Say why there is no daemon container id, rather than looking for one."""
        self._container_identity_diagnostic = (
            f"openshell sandbox {self._name} ({self._sandbox_identity}) "
            "exposes no daemon container id"
        )
        if self._admission is not None:
            self._admission.take_ownership()

    def _resolve_unknown_kill(self) -> KillStatus:
        """Settle a delete of unknown outcome by READING the sandbox."""
        return settle_unknown_delete(self._client, self._name)

    def _delete(self) -> KillStatus:
        """Delete, settle an unknown outcome, report it, and never raise."""
        with self._delete_lock:
            if self._deleted:
                return KillStatus.ACCEPTED
            self._preserve_denials()
            outcome = release_sandbox(self._client, self._name)
            self._deleted = outcome is KillStatus.ACCEPTED
            return outcome

    @property
    def sandbox_name(self) -> str:
        """The gateway name of this handle's sandbox."""
        return self._name

    @property
    def released(self) -> bool:
        """Whether a delete of this handle's sandbox has been confirmed."""
        with self._delete_lock:
            return self._deleted


def launch_openshell_container(
    config: DispatchConfig,
    store: RunStore | None,
    *,
    run_id: str,
    image: str,
    runner: str,
    checkout_dir: Path,
    slug: str,
    model: str,
    admission: PendingAdmission | None = None,
    credential: BoundedRunKey | None = None,
    on_spawn: Callable[[subprocess.Popen[str], str, str], None] | None = None,
    permit: Callable[[], None] | None = None,
    client: OpenShellClient | None = None,
    policy_flow: str = DISPATCH_FLOW,
) -> OpenShellSandboxHandle:
    """Create the sandbox, upload the checkout, start the agent, stream it.

    The returned handle keeps :class:`~kew.sandbox.ContainerHandle`'s contract,
    so the caller streams, waits and finalizes exactly as it does on docker.

    ``image`` is the immutable image ID this dispatch was admitted for, never a
    tag.

    ``permit`` is re-asked after the sandbox exists and before the agent is
    exec'd into it.

    Every failure between the create and the exec deletes the sandbox before it
    propagates, including a create whose own outcome is unknown. The original
    error is still what the caller sees.

    ``policy_flow`` is which boundary this launch is: a dispatch, or the
    adversarial reviewer's narrower one.
    """
    from kew.openshell_checkout import retire_realized_checkout
    from kew.run_credentials import openshell_launch_environment
    from kew.sandbox import runner_credential_env_vars

    name = sandbox_name(
        slug,
        project=config.project.repo or config.project.name,
        run_id=run_id,
    )
    gateway = client or OpenShellClient.from_settings(config.sandbox.openshell)
    nonce = uuid.uuid4().hex
    argv = exec_argv(runner, nonce, _agent_args(config, runner, model))
    # The retry ladder hands every attempt the SAME host checkout, and the
    # realization this launch ends in refuses an occupied destination.
    retire_realized_checkout(checkout_dir)
    # The name reaches the row BEFORE the create: a create whose outcome is
    # unknown and whose delete cannot be confirmed leaves a sandbox only the row
    # can lead a recovery back to.
    _record_identity(store, run_id, name, None)
    identity = _create_sandbox(
        gateway,
        name,
        store=store,
        image=image,
        runner=runner,
        run_id=run_id,
        config=config,
        credential=credential,
        policy_flow=policy_flow,
    )
    try:
        _record_identity(store, run_id, name, identity)
        gateway.sandbox_upload(name, checkout_dir, CHECKOUT_PATH)
        if permit is not None:
            permit()
        exec_handle = gateway.sandbox_exec(
            name,
            workdir=CHECKOUT_PATH,
            argv=argv,
            env=openshell_launch_environment(os.environ, runner),
            retain=runner_credential_env_vars(runner),
        )
    except BaseException as exc:
        _unwind_sandbox(gateway, name, exc)
        raise
    return _attach_handle(
        exec_handle,
        client=gateway,
        name=name,
        identity=identity,
        startup_nonce=nonce,
        host_checkout_dir=checkout_dir,
        admission=admission,
        credential=credential,
        on_spawn=on_spawn,
    )


def _agent_args(config: DispatchConfig, runner: str, model: str) -> list[str]:
    """The runner's own flags — the same ``"$@"`` the docker entrypoint gets."""
    from kew.runners.registry import get_runner

    return get_runner(runner).container_args(config=config, model=model)


def _create_sandbox(
    gateway: OpenShellClient,
    name: str,
    *,
    store: RunStore | None,
    image: str,
    runner: str,
    run_id: str,
    config: DispatchConfig,
    credential: BoundedRunKey | None,
    policy_flow: str = DISPATCH_FLOW,
) -> str:
    """Create the sandbox and return the gateway's own id for it."""
    from kew.openshell_broker import launch_provider

    policy = pin_runner_policy(runner, flow=policy_flow)
    require_launch_certification(
        store,
        gateway=gateway,
        image=image,
        runner=runner,
        policy=policy,
        flow=policy_flow,
    )
    provider = launch_provider(
        config.sandbox, runner, run_id=run_id, issued=credential is not None
    )
    try:
        with materialized_policy(policy.data) as policy_path:
            gateway.sandbox_create(
                name,
                image=image,
                providers=(provider,) if provider else (),
                policy_path=policy_path,
                labels={
                    RUN_LABEL: run_id,
                    RUNNER_LABEL: runner,
                    FLOW_LABEL: policy_flow,
                },
            )
    except OpenShellOutcomeUnknown as exc:
        _unwind_sandbox(gateway, name, exc)
        raise
    try:
        return gateway.sandbox_get(name).identity
    except BaseException as exc:
        _unwind_sandbox(gateway, name, exc)
        raise


def _record_identity(
    store: RunStore | None, run_id: str, name: str, identity: str | None
) -> None:
    """Record the sandbox NAME, and once it exists its gateway id, on the run."""
    if store is not None:
        store.set_container_identity(run_id, name, identity, runtime=OPENSHELL_RUNTIME)


def _attach_handle(
    exec_handle: OpenShellExec,
    *,
    client: OpenShellClient,
    name: str,
    identity: str,
    startup_nonce: str,
    host_checkout_dir: Path,
    admission: PendingAdmission | None,
    credential: BoundedRunKey | None,
    on_spawn: Callable[[subprocess.Popen[str], str, str], None] | None,
) -> OpenShellSandboxHandle:
    """Wrap the running exec, deleting the sandbox if anything here fails."""
    from kew.run_credentials import require_credential_lifetime

    handle = OpenShellSandboxHandle(
        exec_handle,
        client=client,
        name=name,
        identity=identity,
        startup_nonce=startup_nonce,
        host_checkout_dir=host_checkout_dir,
    )
    try:
        require_credential_lifetime(credential, WALL_CLOCK_LIMIT_SECONDS)
        if on_spawn is not None:
            on_spawn(exec_handle.process, name, identity)
        if admission is not None:
            handle.accept_admission(admission)
    except BaseException:
        handle.cancel_launch()
        raise
    return handle


def download_checkout(
    gateway: OpenShellClient,
    name: str,
    destination: Path,
    *,
    quota_bytes: int = CHECKOUT_QUOTA_BYTES,
    quota_entries: int = CHECKOUT_QUOTA_ENTRIES,
    free_floor: int = HOST_FREE_SPACE_FLOOR_BYTES,
) -> CheckoutMerge:
    """Copy the sandbox's checkout back over the host checkout at ``destination``.

    The copy is a MERGE, never a replacement. A verdict (with the reason
    logged) rather than a raise on failure. Neither failing verdict deletes the
    sandbox.

    A download that exits 0 having written nothing is a failure too.

    The checkout caps the realization applies hold here too. A breach is
    ``"unmerged"``.
    """
    with work_dirs.work_tempdir("kew-openshell-recover-") as staging:
        shortfall = _host_room_shortfall(Path(staging), quota_bytes, free_floor)
        if shortfall is not None:
            logger.error(
                "openshell sandbox %s was not asked for %s, so its work stays "
                "in the sandbox: %s",
                name,
                CHECKOUT_PATH,
                shortfall,
            )
            return "unmerged"
        try:
            gateway.sandbox_download(name, CHECKOUT_PATH, Path(staging))
            root = _downloaded_root(Path(staging))
        except (OpenShellError, OSError) as exc:
            logger.error(
                "openshell sandbox %s did not hand back %s, so its work stays "
                "in the sandbox (%s)",
                name,
                CHECKOUT_PATH,
                exc,
            )
            return "unmerged"
        if root is None:
            logger.error(
                "openshell sandbox %s reported %s handed back but left no "
                "files behind, so its work is treated as still in the "
                "sandbox rather than as recovered",
                name,
                CHECKOUT_PATH,
            )
            return "unmerged"
        breach = _recovery_cap_breach(
            root,
            destination,
            quota_bytes=quota_bytes,
            quota_entries=quota_entries,
            free_floor=free_floor,
        )
        if breach is not None:
            logger.error(
                "the checkout downloaded from openshell sandbox %s is not "
                "merged into %s, so the host checkout is as it was and the "
                "work stays in the sandbox: %s",
                name,
                destination,
                breach,
            )
            return "unmerged"
        return _merge_recovered_checkout(root, destination, name)


def _recovery_cap_breach(
    root: Path,
    destination: Path,
    *,
    quota_bytes: int,
    quota_entries: int,
    free_floor: int,
) -> str | None:
    """Why a downloaded checkout may not be merged, or ``None`` if it may."""
    used, entries = checkout_usage(
        root, stop_at_bytes=quota_bytes, stop_at_entries=quota_entries
    )
    if used > quota_bytes or entries > quota_entries:
        return (
            f"it breaches the checkout caps ({used} bytes / {entries} entries "
            f"vs {quota_bytes} bytes / {quota_entries} entries)"
        )
    return _host_room_shortfall(_nearest_existing(destination), used, free_floor)


def _nearest_existing(path: Path) -> Path:
    """*path*, or its closest existing ancestor: the device a write there lands on."""
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def _host_room_shortfall(path: Path, needed: int, free_floor: int) -> str | None:
    """Why *path*'s device cannot take *needed* bytes above the floor, or ``None``.

    A failed probe is not read as a shortfall.
    """
    try:
        free = shutil.disk_usage(path).free
    except OSError as exc:
        logger.warning(
            "the free space of %s could not be probed (%s); the recovery's "
            "host-room floor is not checked",
            path,
            exc,
        )
        return None
    if free - needed >= free_floor:
        return None
    return (
        f"the host has {free} bytes free at {path}, which cannot take "
        f"{needed} bytes and still leave the {free_floor} byte free-space floor"
    )


def _merge_recovered_checkout(
    root: Path, destination: Path, name: str
) -> CheckoutMerge:
    """Merge a downloaded checkout into the host checkout, reporting what landed."""
    try:
        _merge_tree(root, destination)
    except OSError as exc:
        if _any_entry_landed(root, destination):
            logger.error(
                "the checkout downloaded from openshell sandbox %s merged only "
                "part-way into %s (%s), so the host checkout now holds some of "
                "the sandbox's files and not the rest; the sandbox keeps the "
                "whole copy and any continuation starts from the mixed tree",
                name,
                destination,
                exc,
            )
            return "part_merged"
        logger.error(
            "the checkout downloaded from openshell sandbox %s could not be "
            "merged into %s (%s), so the host checkout is as it was and the "
            "work stays in the sandbox",
            name,
            destination,
            exc,
        )
        return "unmerged"
    return "merged"


def _merge_tree(root: Path, destination: Path) -> None:
    """Merge *root* into *destination* without writing through a symlink.

    Here a destination entry that is a symlink is never written THROUGH: where
    the sandbox has something of that name, the link itself is removed and
    replaced, and its target is never touched. Files are created with
    ``O_EXCL | O_NOFOLLOW`` after the old entry is unlinked, so a link that
    appears between the check and the write fails the write rather than
    redirecting it, and a hard link's other names keep their bytes.

    Otherwise copytree's contract: every entry that can be copied is, and the
    ones that could not are raised together as :class:`shutil.Error`. A
    destination root that is a symlink, or not a directory, is refused whole;
    one that does not exist yet is created.
    """
    if not os.path.lexists(destination):
        os.makedirs(destination)
    if not stat.S_ISDIR(os.lstat(destination).st_mode):
        raise NotADirectoryError(
            f"{destination} is not a directory (a symlink is refused, never followed)"
        )
    errors: list[tuple[str, str, str]] = []
    _merge_directory(root, destination, errors)
    if errors:
        raise shutil.Error(errors)


def _merge_directory(
    source: Path, destination: Path, errors: list[tuple[str, str, str]]
) -> None:
    """Merge one directory level, recording each entry that could not land."""
    with os.scandir(source) as listing:
        entries = sorted(listing, key=lambda entry: entry.name)
    for entry in entries:
        item, target = Path(entry.path), destination / entry.name
        try:
            mode = item.lstat().st_mode
            if stat.S_ISDIR(mode):
                _real_directory(target, mode)
                _merge_directory(item, target, errors)
            elif stat.S_ISLNK(mode):
                _clear_non_directory(target)
                os.symlink(os.readlink(item), target)
            elif stat.S_ISREG(mode):
                _clear_non_directory(target)
                _copy_file_exclusive(item, target)
            else:
                raise OSError(f"{item} is neither a file, a directory nor a symlink")
        except OSError as exc:
            errors.append((str(item), str(target), str(exc)))


def _real_directory(target: Path, mode: int) -> None:
    """Make *target* a real directory, replacing a symlink rather than following it."""
    if os.path.lexists(target):
        existing = os.lstat(target).st_mode
        if stat.S_ISDIR(existing):
            return
        if not stat.S_ISLNK(existing):
            raise FileExistsError(f"{target} exists and is not a directory")
        os.unlink(target)
    os.mkdir(target, stat.S_IMODE(mode) | stat.S_IRWXU)


def _clear_non_directory(target: Path) -> None:
    """Unlink whatever non-directory sits at *target*; a directory is an error."""
    if not os.path.lexists(target):
        return
    if stat.S_ISDIR(os.lstat(target).st_mode):
        raise IsADirectoryError(f"{target} is a directory on the host")
    os.unlink(target)


def _copy_file_exclusive(item: Path, target: Path) -> None:
    """Copy one regular file to a *target* that must not exist, keeping its stat."""
    source_stat = item.lstat()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with open(item, "rb") as reader:
        descriptor = os.open(target, flags, 0o600)
        with os.fdopen(descriptor, "wb") as writer:
            shutil.copyfileobj(reader, writer)
            os.fchmod(writer.fileno(), stat.S_IMODE(source_stat.st_mode))
    os.utime(
        target,
        ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
        follow_symlinks=False,
    )


def _any_entry_landed(root: Path, destination: Path) -> bool:
    """Whether any of the downloaded tree's entries is now in the checkout.

    Asked of paths, not of contents: a file the host already had under the
    same name reads as landed even if the merge never reached it.
    """
    return any(
        (destination / item.relative_to(root)).exists(follow_symlinks=False)
        for item in _recovered_entries(root)
    )


def _downloaded_root(staging: Path) -> Path | None:
    """The checkout inside a download, or ``None`` if none of it came back."""
    nested = staging / PurePosixPath(CHECKOUT_PATH).name
    root = _download_shape(staging, nested)
    return root if _holds_recovered_bytes(root) else None


def _download_shape(staging: Path, nested: Path) -> Path:
    """Which level of the download the checkout is at."""
    if (staging / ".git").is_dir():
        return staging
    if (nested / ".git").is_dir():
        return nested
    unaccompanied = list(staging.iterdir()) == [nested]
    return nested if nested.is_dir() and unaccompanied else staging


def _holds_recovered_bytes(root: Path) -> bool:
    """Whether a downloaded tree carries files, not just empty directories."""
    return next(_recovered_entries(root), None) is not None


def _recovered_entries(root: Path) -> Iterator[Path]:
    """The entries of a downloaded tree that make it a recovery."""
    return (item for item in root.rglob("*") if item.is_file() or item.is_symlink())


def _unwind_sandbox(gateway: OpenShellClient, name: str, exc: BaseException) -> None:
    """Delete a sandbox during an unwind without replacing the real failure.

    An unconfirmed delete is attached to the in-flight error as
    :data:`UNRELEASED_SANDBOX_ATTR` rather than raised: the dispatch reads it as
    cleanup evidence and keeps the run pending, because a terminal run is one
    no recovery ever comes back for, and this sandbox may still hold the run's
    provider.
    """
    status = release_sandbox(gateway, name)
    if status is KillStatus.ACCEPTED:
        return
    logger.error(
        "openshell sandbox %s was left on the gateway after a failed launch "
        "(delete %s); the run stays pending until it is gone",
        name,
        status.value,
    )
    setattr(exc, UNRELEASED_SANDBOX_ATTR, name)


def release_sandbox(gateway: OpenShellClient, name: str) -> KillStatus:
    """Delete a sandbox and settle the outcome; never raise.

    ``accepted`` means the sandbox is proven gone or terminal.
    """
    status = _delete_once(gateway, name)
    if status is KillStatus.UNKNOWN:
        status = settle_unknown_delete(gateway, name)
    if status is KillStatus.ACCEPTED:
        return status
    status = _delete_once(gateway, name)
    if status is KillStatus.UNKNOWN:
        status = settle_unknown_delete(gateway, name)
    return status


def _delete_once(gateway: OpenShellClient, name: str) -> KillStatus:
    """One ``sandbox delete``, as accepted / refused / unknown."""
    try:
        gateway.sandbox_delete(name)
    except OpenShellNotFound:
        # Created by this run and now absent: the thing being asked for has
        # happened.
        return KillStatus.ACCEPTED
    except OpenShellOutcomeUnknown:
        return KillStatus.UNKNOWN
    except OpenShellError as exc:
        logger.warning("openshell refused to delete sandbox %s (%s)", name, exc)
        return KillStatus.REFUSED
    except ValueError as exc:
        logger.warning("openshell sandbox %s cannot be deleted (%s)", name, exc)
        return KillStatus.REFUSED
    return KillStatus.ACCEPTED


def settle_unknown_delete(gateway: OpenShellClient, name: str) -> KillStatus:
    """Settle a delete of unknown outcome by READING the sandbox."""
    try:
        sandbox = gateway.sandbox_get(name)
    except OpenShellNotFound:
        return KillStatus.ACCEPTED
    except (OpenShellError, ValueError) as exc:
        logger.warning(
            "openshell sandbox %s could not be read to settle its delete "
            "(%s); the outcome stays unknown",
            name,
            exc,
        )
        return KillStatus.UNKNOWN
    if sandbox.status.strip().casefold() in TERMINAL_STATUSES:
        return KillStatus.ACCEPTED
    return KillStatus.REFUSED
