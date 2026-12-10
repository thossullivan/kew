"""One backend per container runtime — the seam a third runtime plugs into."""

from __future__ import annotations

import logging
import os
import shutil
from typing import TYPE_CHECKING, Protocol

from kew.runtime_names import (
    BACKED_RUNTIMES as BACKED_RUNTIMES,
)
from kew.runtime_names import (
    DOCKER_COMPATIBLE_RUNTIMES as DOCKER_COMPATIBLE_RUNTIMES,
)
from kew.runtime_names import (
    LAUNCHABLE_RUNTIMES as LAUNCHABLE_RUNTIMES,
)
from kew.runtime_names import (
    OPENSHELL_RUNTIME as OPENSHELL_RUNTIME,
)
from kew.runtime_names import (
    SUPPORTED_RUNTIMES as SUPPORTED_RUNTIMES,
)
from kew.runtime_names import (
    RuntimeBackendUnavailable as RuntimeBackendUnavailable,
)
from kew.runtime_names import (
    require_backed_runtime as require_backed_runtime,
)
from kew.runtime_names import (
    require_launchable_runtime as require_launchable_runtime,
)

if TYPE_CHECKING:
    from kew.openshell import OpenShellClient, OpenShellSettings

_logger = logging.getLogger(__name__)

#: Bounded wait for a control call on an existing container.
CONTROL_TIMEOUT_SECONDS = 10


class RuntimeBackend(Protocol):
    """The questions kew asks a container boundary it did not just launch.

    ``probe`` answers "can this host use the runtime at all"; ``state`` answers
    "is this exact container still running"; ``kill`` and ``cleanup`` end it.
    The last three take the immutable container identity, never a name: names
    are reusable, so a name collision would signal the wrong container.
    """

    runtime: str

    def probe(self) -> str | None:
        """Absolute path to the runtime's control surface, or ``None``."""
        ...

    def state(self, identity: str, name: str = "") -> str:
        """``running``, ``stopped``, ``absent``, ``mismatch`` or ``unknown``."""
        ...

    def kill(self, identity: str) -> None:
        """Signal the container identified by ``identity``."""
        ...

    def cleanup(self, identity: str) -> None:
        """Force-remove the container identified by ``identity``."""
        ...


class DockerBackend:
    """``docker`` and ``podman``: one CLI contract, the calls kew already makes."""

    def __init__(self, runtime: str) -> None:
        self.runtime = runtime

    def probe(self) -> str | None:
        """Resolve the runtime binary; ``None`` when this host lacks it."""
        return shutil.which(self.runtime)

    def state(self, identity: str, name: str = "") -> str:
        """Inspect one immutable id, with its recorded name as evidence."""
        from kew.stop_recovery import container_state

        return container_state(self.runtime, identity, name)

    def kill(self, identity: str) -> None:
        self._control(["kill", identity])

    def cleanup(self, identity: str) -> None:
        self._control(["container", "rm", "--force", identity])

    def _control(self, arguments: list[str]) -> None:
        from kew.subprocess_utils import run

        run([self.runtime, *arguments], check=False, timeout=CONTROL_TIMEOUT_SECONDS)


class OpenShellBackend:
    """``openshell``: the same four questions, asked through the gateway.

    The identity this backend is given is the sandbox NAME, because that is the
    identity a run row carries on this runtime.

    ``settings`` is ``[sandbox.openshell]`` when the caller holds the
    configuration. ``None`` means "whatever ``OPENSHELL_GATEWAY`` or the CLI's
    own default names".
    """

    runtime: str = OPENSHELL_RUNTIME

    def __init__(self, settings: OpenShellSettings | None = None) -> None:
        self._settings = settings

    def probe(self) -> str | None:
        """Resolve the ``openshell`` CLI; ``None`` when this host lacks it."""
        from kew.openshell import CLI

        return shutil.which(CLI)

    def state(self, identity: str, name: str = "") -> str:
        """Map ``sandbox get`` onto ``running`` / ``stopped`` / ``absent``.

        Every failure that is not an explicit "no such sandbox" reads
        ``unknown``.

        ``name`` is the protocol's evidence slot, and on this runtime the
        evidence is the gateway sandbox id the run row recorded. An empty id is
        not compared.
        """
        from kew.openshell import (
            TERMINAL_STATUSES,
            OpenShellError,
            OpenShellNotFound,
        )

        if not identity.strip():
            return "unknown"
        try:
            sandbox = self._client().sandbox_get(identity)
        except OpenShellNotFound:
            return "absent"
        except (OpenShellError, ValueError) as exc:
            _logger.warning("openshell sandbox %s is unreadable: %s", identity, exc)
            return "unknown"
        if sandbox.name != identity:
            _logger.warning(
                "openshell_sandbox_identity_mismatch: asked for %s, got %s",
                identity,
                sandbox.name,
            )
            return "unknown"
        if name and sandbox.identity != name:
            _logger.warning(
                "openshell_sandbox_identity_mismatch: %s is %s, the run recorded %s",
                identity,
                sandbox.identity,
                name,
            )
            return "unknown"
        status = sandbox.status.strip().casefold()
        if status == "running":
            return "running"
        return "stopped" if status in TERMINAL_STATUSES else "unknown"

    def kill(self, identity: str) -> None:
        """Delete the sandbox: ending the workload and removing it are one call."""
        self.cleanup(identity)

    def cleanup(self, identity: str) -> None:
        """Delete the sandbox, idempotently and without raising.

        An already-absent sandbox is the outcome being asked for. Anything else
        is logged as itself: the caller's next ``state`` call is what decides
        whether the boundary is gone, so a failed delete must not be reported
        as a container fact here.
        """
        from kew.openshell import OpenShellError, OpenShellNotFound

        try:
            self._client().sandbox_delete(identity)
        except OpenShellNotFound:
            _logger.info(
                "openshell sandbox %s was already absent at cleanup; the delete "
                "it was asked for has happened",
                identity,
            )
        except (OpenShellError, ValueError) as exc:
            _logger.warning("openshell sandbox %s was not deleted: %s", identity, exc)

    def _client(self) -> OpenShellClient:
        from kew.openshell import OpenShellClient, resolve_gateway

        if self._settings is not None:
            return OpenShellClient.from_settings(self._settings)
        return OpenShellClient(
            gateway=resolve_gateway("", os.environ),
            # No version pin to compare against: a sweep holding a run row has
            # no `[sandbox.openshell] version`, and `state` runs no argv the
            # pin governs. `check_version` is the launch path's gate.
            expected_version="",
        )


def backend_for(
    runtime: str, *, openshell: OpenShellSettings | None = None
) -> RuntimeBackend:
    """Return the backend for ``runtime``, or raise naming what is missing.

    ``openshell`` is the ``[sandbox.openshell]`` block, for the callers that
    hold one; it is ignored by every other runtime, so a caller with a config
    can pass it unconditionally.
    """
    if require_backed_runtime(runtime) == OPENSHELL_RUNTIME:
        return OpenShellBackend(openshell)
    return DockerBackend(runtime)
