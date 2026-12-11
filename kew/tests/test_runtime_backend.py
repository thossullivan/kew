"""The container-runtime seam: one backend per runtime, or a named refusal.

``[sandbox] runtime`` used to be a free string read directly by launch,
monitoring and recovery, each carrying its own ``{"docker", "podman"}``
literal. These tests pin the two halves of the replacement: every supported
runtime resolves to exactly one backend, and a supported runtime with no
backend raises instead of being quietly treated as drivable.
"""

from unittest.mock import patch

import pytest

from kew.runtime_backend import (
    BACKED_RUNTIMES,
    DOCKER_COMPATIBLE_RUNTIMES,
    SUPPORTED_RUNTIMES,
    DockerBackend,
    RuntimeBackendUnavailable,
    backend_for,
)


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_backend_for_returns_the_docker_backend_for_both_cli_runtimes(runtime: str):
    """Podman is a drop-in for every call in the backend, so one class serves both."""
    backend = backend_for(runtime)

    assert isinstance(backend, DockerBackend)
    assert backend.runtime == runtime


def test_the_refusal_is_the_valueerror_existing_callers_fail_closed_on():
    """Callers already answer "unknown" on ValueError; the seam reuses that."""
    assert issubclass(RuntimeBackendUnavailable, ValueError)


def test_an_unvalidated_runtime_name_is_refused_too():
    """Recorded runtimes predate validation, so backend_for cannot trust them."""
    with pytest.raises(RuntimeBackendUnavailable) as raised:
        backend_for("/usr/local/bin/docker")

    assert "docker, podman" in str(raised.value)


def test_every_supported_runtime_has_a_backend():
    """The lists are the contract: config validates one, this build serves one."""
    assert set(DOCKER_COMPATIBLE_RUNTIMES) == set(BACKED_RUNTIMES)
    assert set(SUPPORTED_RUNTIMES) == set(BACKED_RUNTIMES)


class TestDockerBackendWrapsTheExistingCalls:
    """The backend must not invent a second way to talk to docker."""

    _IDENTITY = "a" * 64

    def test_probe_resolves_the_runtime_binary(self):
        with patch("shutil.which", return_value="/usr/bin/podman") as which:
            assert backend_for("podman").probe() == "/usr/bin/podman"
        which.assert_called_once_with("podman")

    def test_probe_is_none_when_the_host_lacks_the_runtime(self):
        with patch("shutil.which", return_value=None):
            assert backend_for("docker").probe() is None

    def test_state_delegates_to_the_recorded_identity_inspection(self):
        with patch(
            "kew.stop_recovery.container_state", return_value="running"
        ) as inspect:
            assert backend_for("docker").state(self._IDENTITY, "kew-agent-1") == (
                "running"
            )
        inspect.assert_called_once_with("docker", self._IDENTITY, "kew-agent-1")

    def test_kill_signals_the_identity_through_the_subprocess_allowlist(self):
        with patch("kew.subprocess_utils.run") as run:
            backend_for("docker").kill(self._IDENTITY)
        run.assert_called_once_with(
            ["docker", "kill", self._IDENTITY], check=False, timeout=10
        )

    def test_cleanup_force_removes_the_identity(self):
        with patch("kew.subprocess_utils.run") as run:
            backend_for("podman").cleanup(self._IDENTITY)
        run.assert_called_once_with(
            ["podman", "container", "rm", "--force", self._IDENTITY],
            check=False,
            timeout=10,
        )
