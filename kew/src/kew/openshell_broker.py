"""The OpenShell credential broker: providers instead of env credentials.

Under ``[sandbox] runtime = "openshell"`` no credential VALUE passes through
the agent's environment. The gateway holds the credential in a named *provider*
and injects it at the TLS boundary the policy governs; the sandbox sees the
variable NAME bound to :data:`PLACEHOLDER_CREDENTIAL_VALUE`.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kew.credential_issuer import INFERENCE_ENV
from kew.runtime_names import OPENSHELL_RUNTIME

if TYPE_CHECKING:
    from kew.config import SandboxConfig
    from kew.openshell import OpenShellClient

logger = logging.getLogger(__name__)

#: The value every credential variable is bound to inside an OpenShell
#: sandbox. It is deliberately self-describing: a copy of it in a log or an
#: issue body reads as the placeholder it is rather than as a leaked token.
PLACEHOLDER_CREDENTIAL_VALUE = "kew-openshell-broker-placeholder"

#: Prefix of the per-run provider holding one bounded OpenRouter key.
RUN_PROVIDER_PREFIX = "kew-run-"

#: The upstream service a per-run OpenRouter key authenticates against.
RUN_PROVIDER_PROFILE = "openrouter"

#: Prefix of the ``auth_path`` recorded for a brokered launch. Its own form,
#: not ``env:``: ``env:NAME`` means "this launch was handed the value in NAME",
#: which is the one thing a brokered launch never is.
AUTH_PATH_PREFIX = f"broker:{OPENSHELL_RUNTIME}:"

#: Attestation prefixes.
PROVIDER_NAME_PREFIX = "provider:"
PLACEHOLDER_NAME_PREFIX = "placeholder:"

#: Provider names kew will carry.
PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_brokered(config: SandboxConfig) -> bool:
    """Whether ``config`` selects the runtime where credentials are brokered."""
    return config.runtime == OPENSHELL_RUNTIME


def brokers_launch(config: SandboxConfig, *, contained: bool) -> bool:
    """Whether ONE launch's credentials are brokered by the gateway."""
    return contained and is_brokered(config)


def configured_provider(config: SandboxConfig, runner: str) -> str | None:
    """The provider ``[sandbox.openshell] providers`` maps ``runner`` to."""
    if not is_brokered(config):
        return None
    return config.openshell.providers.get(runner)


def run_provider_name(run_id: str) -> str:
    """The provider holding this run's own bounded key."""
    return f"{RUN_PROVIDER_PREFIX}{run_id}"


def broker_auth_path(provider: str) -> str:
    """The ``auth_path`` naming WHICH provider authenticated a launch."""
    return f"{AUTH_PATH_PREFIX}{provider}"


def launch_provider(
    config: SandboxConfig,
    runner: str,
    *,
    run_id: str,
    issued: bool,
    sidecar: bool = False,
) -> str | None:
    """The provider one launch authenticates through, or ``None`` off-broker.

    ``issued`` is the REALIZED fact — a key in hand.
    """
    if not is_brokered(config) or sidecar:
        return None
    return run_provider_name(run_id) if issued else configured_provider(config, runner)


#: The three credential paths one brokered launch can take.
SIDECAR_ROUTE = "sidecar"
MINTED_ROUTE = "minted"
MAPPED_ROUTE = "mapped"


def _holds_bounded_key() -> bool:
    """Whether this process has a bounded per-run key to put in a provider."""
    from kew.credential_issuer import has_provisioning_key
    from kew.run_credentials import ISSUED_KEY_HASH_ENV

    return ISSUED_KEY_HASH_ENV in os.environ or has_provisioning_key()


def broker_route(runner: str, *, direct: bool, sidecar: bool = False) -> str:
    """WHICH of three credential paths one brokered launch takes.

    **Sidecar** (:data:`SIDECAR_ROUTE`). The worker authenticates to the
    in-network sidecar with the per-attempt synthetic credential
    ``kew.dispatch_sandbox.prepare_sidecar_worker`` hands it out of the
    supervisor's own environment.

    **Minted** (:data:`MINTED_ROUTE`). A direct OpenRouter route whose process
    holds a bounded per-run key (:func:`_holds_bounded_key`). ``direct`` is the
    half of that decision this module cannot see for itself —
    ``kew.credential_handoff.direct_openrouter_route`` takes it, and a
    switchyard route holds no key.

    **Mapped** (:data:`MAPPED_ROUTE`). Everything else: the long-lived provider
    the operator mapped to the runner under ``[sandbox.openshell] providers``.
    """
    from kew.sandbox import runner_credential_env_vars

    if sidecar:
        return SIDECAR_ROUTE
    declared = runner_credential_env_vars(runner)
    if direct and INFERENCE_ENV in declared and _holds_bounded_key():
        return MINTED_ROUTE
    return MAPPED_ROUTE


def attested_provider(
    config: SandboxConfig,
    runner: str,
    *,
    run_id: str | None,
    direct: bool,
    sidecar: bool = False,
) -> str | None:
    """The provider the POSTURE record names for one brokered launch.

    Posture is attested before any key is minted, so the realized ``issued``
    flag :func:`launch_provider` takes does not exist yet — this derives the
    same answer from the route.
    """
    if not is_brokered(config):
        return None
    route = broker_route(runner, direct=direct, sidecar=sidecar)
    if route == SIDECAR_ROUTE:
        return None
    if route == MINTED_ROUTE and run_id is not None:
        return run_provider_name(run_id)
    return configured_provider(config, runner)


def credential_placeholders(runner: str) -> dict[str, str]:
    """Every credential NAME ``runner`` declares, bound to the placeholder."""
    from kew.sandbox import runner_credential_env_vars

    return {
        name: PLACEHOLDER_CREDENTIAL_VALUE
        for name in runner_credential_env_vars(runner)
    }


def attested_credential_names(provider: str, declared: tuple[str, ...]) -> list[str]:
    """The names-only credential exposure of one brokered launch.

    The provider that holds the credential, and the variables the sandbox sees
    holding a placeholder. Both are prefixed: an unprefixed name in this field
    means an injected value everywhere else kew writes it.
    """
    return [
        f"{PROVIDER_NAME_PREFIX}{provider}",
        *(f"{PLACEHOLDER_NAME_PREFIX}{name}" for name in declared),
    ]


@dataclass(frozen=True)
class ProviderAdmission:
    """Whether a brokered runner can authenticate, and why not when it cannot.

    ``detail`` is a sentence fragment naming the ONE thing that is wrong.
    """

    provider: str | None
    available: bool
    detail: str


def provider_admission(config: SandboxConfig, runner: str) -> ProviderAdmission:
    """Ask the gateway whether ``runner``'s mapped provider is really there."""
    from kew.openshell import OpenShellClient, OpenShellError, OpenShellNotFound

    provider = configured_provider(config, runner)
    if not provider:
        return ProviderAdmission(
            None,
            False,
            f"[sandbox.openshell] providers maps no provider for {runner!r}",
        )
    try:
        found = OpenShellClient.from_settings(config.openshell).provider_get(provider)
    except OpenShellNotFound:
        return ProviderAdmission(
            provider, False, f"the OpenShell gateway has no provider {provider!r}"
        )
    except OpenShellError as exc:
        return ProviderAdmission(
            provider,
            False,
            f"the OpenShell gateway could not confirm provider {provider!r}: {exc}",
        )
    return ProviderAdmission(
        found.name, True, f"the OpenShell gateway holds provider {found.name!r}"
    )


def brokered_admission(
    config: SandboxConfig, runner: str, *, direct: bool, sidecar: bool = False
) -> ProviderAdmission | None:
    """The gateway's answer for ``runner``, or ``None`` when it has none to give.

    Asked ONCE per launch resolution, because admission and the refusal that
    explains it must describe the same gateway state.

    ``None`` means the gateway is not in this launch's credential path, and two
    routes are there: every launch off this runtime, and a sidecar launch
    (:func:`broker_route`), whose worker credential the supervisor mints and no
    provider holds.

    A route holding a bounded key of its own is admitted without consulting the
    gateway at all. The provider is ``None`` there because its name needs a run
    id, which does not exist until the dispatch is admitted.
    """
    if not is_brokered(config):
        return None
    route = broker_route(runner, direct=direct, sidecar=sidecar)
    if route == SIDECAR_ROUTE:
        return None
    if route == MINTED_ROUTE:
        return ProviderAdmission(
            None,
            True,
            f"{runner} holds a bounded key for its own per-run provider",
        )
    return provider_admission(config, runner)


@contextmanager
def run_credential_provider(
    config: SandboxConfig, run_id: str, secret: str, *, contained: bool
) -> Iterator[str | None]:
    """Hold one bounded key in ``kew-run-<run_id>`` for the life of the run.

    Yields ``None`` for every launch this runtime does not broker — another
    runtime, or an uncontained run on this one (:func:`brokers_launch`). The
    provider is deleted on EVERY exit: the minting caller's own ``finally``
    revokes the key, and nesting this inside it is what makes the provider gone
    before the key it holds is revoked.
    """
    if not brokers_launch(config, contained=contained):
        yield None
        return
    name = run_provider_name(run_id)
    client = _run_provider_client(config, secret)
    _create_run_provider(client, name)
    try:
        yield name
    finally:
        _delete_run_provider(client, name)


def _create_run_provider(client: OpenShellClient, name: str) -> None:
    """Create the per-run provider, cleaning up a create of unknown outcome.

    The delete runs first and the original failure is still raised.
    """
    from kew.openshell import OpenShellOutcomeUnknown

    try:
        client.provider_create(
            name, profile=RUN_PROVIDER_PROFILE, env_names=(INFERENCE_ENV,)
        )
    except OpenShellOutcomeUnknown:
        _delete_run_provider(client, name)
        raise


def _run_provider_client(config: SandboxConfig, secret: str) -> OpenShellClient:
    """A client whose environment carries the minted value — never argv.

    The minted key was never in ``os.environ``, so the one place it is bound to
    its name is here, in a mapping that lives for the duration of that single
    call.
    """
    from kew.openshell import OpenShellClient

    return OpenShellClient.from_settings(
        config.openshell, {**os.environ, INFERENCE_ENV: secret}
    )


def _delete_run_provider(client: OpenShellClient, name: str) -> None:
    """Delete the per-run provider, loudly, without masking the run's failure."""
    from kew.openshell import OpenShellError, OpenShellNotFound

    try:
        client.provider_delete(name)
    except OpenShellNotFound:
        logger.warning("openshell provider %s was already gone at cleanup", name)
    except OpenShellError as exc:
        logger.error(
            "openshell provider %s could not be deleted (%s); its key is "
            "revoked next and authenticates nothing, but the provider remains "
            "on the gateway",
            name,
            exc,
        )
