"""Host providers: ship a git bundle to a machine and run one job on it.

:class:`~kew.hosts.local.LocalProvider` runs verification jobs on this machine
using an allowlisted environment (:mod:`kew.hosts.environment`) so credentials
never leak into job subprocesses.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from kew.config import DispatchConfig
from kew.hosts.environment import (
    AMBIENT_ALLOWLIST,
    CREDENTIAL_PREFIXES,
    CREDENTIAL_SUBSTRINGS,
    VARIABLE_NAME,
    credential_shape,
    job_environment,
    refuse_credentials,
    refuse_unusable_name,
)
from kew.hosts.errors import (
    CredentialVariableRefused,
    HostBusy,
    HostConnectionLost,
    HostError,
    HostInterrupted,
    HostJobDeadlineExceeded,
    HostNotProvisioned,
    HostTimeout,
    VariableNameRefused,
)
from kew.hosts.local import LocalProvider
from kew.hosts.lock import host_lock, lock_path
from kew.hosts.provider import HostProvider, Job, JobResult

RECIPE_DIR = Path(__file__).resolve().parent / "provision"
PIN_FILE = "trivy.pin"
TRIVY_PIN_KEY = "TRIVY_VERSION"

__all__ = [
    "AMBIENT_ALLOWLIST",
    "CREDENTIAL_PREFIXES",
    "CREDENTIAL_SUBSTRINGS",
    "CredentialVariableRefused",
    "HOST_LOCK_DIR_ENV",
    "HostBusy",
    "HostConnectionLost",
    "HostError",
    "HostInterrupted",
    "HostJobDeadlineExceeded",
    "HostNotProvisioned",
    "HostProvider",
    "HostTimeout",
    "Job",
    "JobResult",
    "LocalProvider",
    "PIN_FILE",
    "PROVIDER_NAMES",
    "RECIPE_DIR",
    "VARIABLE_NAME",
    "VariableNameRefused",
    "credential_shape",
    "host_lock",
    "host_lock_dir",
    "job_environment",
    "known_provider",
    "lock_path",
    "pin_path",
    "pinned_trivy_version",
    "provider_named",
    "provider_on_instance",
    "provider_pool",
    "read_pins",
    "refuse_credentials",
    "refuse_unusable_name",
    "resolve_provider",
]


HOST_LOCK_DIR_ENV = "KEW_HOST_LOCK_DIR"
PROVIDER_NAMES: tuple[str, ...] = ("local",)


def pin_path() -> Path:
    """Return the checked-in tool pin file used by the agent image scanner."""
    return RECIPE_DIR / PIN_FILE


def read_pins() -> Mapping[str, str]:
    """Parse ``KEY=VALUE`` assignments from :func:`pin_path`."""
    pins: dict[str, str] = {}
    for raw in pin_path().read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        pins[key.strip()] = value.strip()
    return pins


def pinned_trivy_version() -> str:
    """Return the pinned Trivy version from :func:`pin_path`."""
    version = read_pins().get(TRIVY_PIN_KEY, "")
    if not version:
        raise HostError(f"{pin_path()} does not define {TRIVY_PIN_KEY}")
    return version


def host_lock_dir() -> Path:
    """Return the per-operator directory where kew keeps host lock files."""
    override = os.environ.get(HOST_LOCK_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    state = os.environ.get("XDG_STATE_HOME", "").strip() or "~/.local/state"
    return Path(state).expanduser().resolve() / "kew" / "hosts"


def known_provider(name: str) -> str:
    """Validate *name* as a supported host provider."""
    requested = name.strip().lower()
    if requested not in PROVIDER_NAMES:
        raise HostNotProvisioned(f'unknown host {name!r}: expected "local"')
    return requested


def provider_named(config: DispatchConfig, name: str) -> HostProvider:
    """Build the host provider named *name*."""
    del config
    known_provider(name)
    return LocalProvider(lock_dir=host_lock_dir())


def provider_on_instance(
    config: DispatchConfig, *, provider: str, instance: str
) -> HostProvider:
    """Build the provider for *provider* (ignoring *instance* for local runs)."""
    del instance
    return provider_named(config, provider)


def provider_pool(
    config: DispatchConfig, *, provider: str, count: int
) -> list[HostProvider]:
    """Return *count* providers for verification (local supports 1 shard)."""
    if count < 1:
        raise HostNotProvisioned(
            f"a verification needs at least one shard, got {count}"
        )
    requested = known_provider(provider)
    if count == 1:
        return [provider_named(config, requested)]
    raise HostNotProvisioned(
        f"the local host runs one job at a time, so it cannot run {count} "
        "shards at once"
    )


def resolve_provider(
    config: DispatchConfig, *, provider: str | None = None
) -> HostProvider:
    """Build the configured default provider, or *provider* when given."""
    return provider_named(
        config, config.hosts.provider if provider is None else provider
    )
