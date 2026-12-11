"""One backend per container runtime."""

from __future__ import annotations

import shutil
from typing import Protocol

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

#: Bounded wait for a control call on an existing container.
CONTROL_TIMEOUT_SECONDS = 10


class RuntimeBackend(Protocol):
    """The questions kew asks a container boundary it did not just launch."""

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
    """``docker`` and ``podman``: one CLI contract."""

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


def backend_for(runtime: str, *, openshell: object = None) -> RuntimeBackend:
    """Return the backend for ``runtime``, or raise naming what is missing."""
    _ = openshell
    require_backed_runtime(runtime)
    return DockerBackend(runtime)
