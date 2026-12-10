"""The job environment is an allowlist, and credential names never pass it.

Three rules, all enforced here so every provider inherits them:

* Nothing is inherited from kew's own environment except the fixed, named,
  non-credential variables in :data:`AMBIENT_ALLOWLIST`. A job gets what it
  declared and what a shell needs to run at all.
* A declared variable whose NAME looks like a credential is refused, with the
  name in the message — even when the caller asks for it.
* A declared variable must be *named* like a variable.

What a job *does* get on a remote host is a PATH: :data:`REMOTE_PATH`, the
recipe's own install locations plus the system directories, prepended by
:func:`remote_path_prefix`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from kew.hosts.errors import CredentialVariableRefused, VariableNameRefused

#: Names kew forwards from its own environment when present. None of them is a
#: credential. This is a *local*-host allowlist.
AMBIENT_ALLOWLIST: tuple[str, ...] = ("PATH", "HOME", "LANG", "LC_ALL", "TZ")

#: The PATH a job runs under on a *remote* host, in order. ``$HOME`` is expanded
#: by the *host's* shell, not here: it is the job's own home, which kew does not
#: know and must not guess.
REMOTE_PATH_ENTRIES: tuple[str, ...] = (
    "$HOME/.local/bin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/bin",
    "/sbin",
)

#: :data:`REMOTE_PATH_ENTRIES` as a shell PATH value.
REMOTE_PATH = ":".join(REMOTE_PATH_ENTRIES)

#: Anything containing one of these is credential-shaped (`*TOKEN*`, `*KEY*`,
#: `*SECRET*`), whatever it is prefixed or suffixed with.
CREDENTIAL_SUBSTRINGS: tuple[str, ...] = ("TOKEN", "KEY", "SECRET", "PASSWORD")

#: Whole credential namespaces: a host gets nothing from the forge, the
#: tracker, the cloud SDK, or any model provider.
CREDENTIAL_PREFIXES: tuple[str, ...] = (
    "GH_",
    "GITHUB_",
    "LINEAR_",
    "ANTHROPIC_",
    "OPENAI_",
    "OPENROUTER_",
    "GOOGLE_",
    "CLOUDSDK_",
)


#: What a job variable may be named: the portable character set, which is
#: also the set every shell accepts in an assignment.
VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def remote_path_prefix() -> str:
    """A shell prefix that gives a remote command a known PATH."""
    return f'PATH="{REMOTE_PATH}${{PATH:+:$PATH}}"; export PATH; '


def refuse_unusable_name(name: str) -> None:
    """Raise unless *name* is a name a shell would accept in an assignment."""
    if not VARIABLE_NAME.match(name):
        raise VariableNameRefused(name)


def credential_shape(name: str) -> str | None:
    """Why *name* reads as a credential, or ``None`` when it does not."""
    upper = name.upper()
    for prefix in CREDENTIAL_PREFIXES:
        if upper.startswith(prefix):
            return f"its name is in the {prefix}* credential namespace"
    for fragment in CREDENTIAL_SUBSTRINGS:
        if fragment in upper:
            return f"its name contains {fragment}"
    return None


def refuse_credentials(requested: Mapping[str, str]) -> dict[str, str]:
    """Return *requested* unchanged, or raise naming the first refused variable."""
    for name in sorted(requested):
        refuse_unusable_name(name)
        reason = credential_shape(name)
        if reason is not None:
            raise CredentialVariableRefused(name, reason)
    return dict(requested)


def job_environment(
    requested: Mapping[str, str],
    *,
    ambient: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The complete environment a job runs under: allowlist plus declarations.

    *ambient* defaults to ``os.environ`` and contributes only the
    :data:`AMBIENT_ALLOWLIST` names it actually has. Declared variables are
    credential-checked first, so a refusal happens before anything is built.
    """
    declared = refuse_credentials(requested)
    source = os.environ if ambient is None else ambient
    environment = {name: source[name] for name in AMBIENT_ALLOWLIST if name in source}
    environment.update(declared)
    return environment
