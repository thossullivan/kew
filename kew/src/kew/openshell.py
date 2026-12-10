"""A typed client over the ``openshell`` CLI (v0.1.2)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Protocol

from kew import subprocess_utils
from kew.credential_environment import child_environment
from kew.credential_surface import redact_credentials

#: The allowlisted executable name. Resolved to an absolute path by
#: ``subprocess_utils.resolve_cmd``, exactly like the docker calls, so a path
#: in config can never become the thing kew launches.
CLI = "openshell"

#: Gateway selection.
GATEWAY_ENV = "OPENSHELL_GATEWAY"
GATEWAY_FLAG = "--gateway-endpoint"

GATEWAY_FROM_ENVIRONMENT = "environment"
GATEWAY_FROM_CONFIG = "config"
GATEWAY_FROM_CLI_DEFAULT = "cli-default"

#: Machine-readable output.
JSON_OUTPUT_FLAGS = ("-o", "json")

#: Uploads are never filtered by ``.gitignore``.
NO_GIT_IGNORE_FLAG = "--no-git-ignore"

#: Names a credential environment variable to read in the child. The value
#: never appears on the command line.
CREDENTIAL_ENV_FLAG = "--credential-env"

#: Read-only questions: version, status, logs.
PROBE_TIMEOUT_SECONDS = 10.0
#: Calls that create or delete a sandbox or provider through the gateway.
CONTROL_TIMEOUT_SECONDS = 60.0
#: Whole-checkout copies in or out of a sandbox.
TRANSFER_TIMEOUT_SECONDS = 600.0
#: How long a SIGKILLed exec is waited on, so it is reaped rather than left a
#: zombie holding its pipe.
KILL_REAP_TIMEOUT_SECONDS = 5.0

#: Upper bound on the stderr an error carries, so a CLI that prints a stack
#: trace cannot flood a run row or an audit payload.
MAX_STDERR_CHARS = 500

#: Sandbox statuses that mean the workload is over.
TERMINAL_STATUSES = frozenset({"stopped", "exited", "deleted", "terminated", "failed"})

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

#: stderr substrings that mean the dial itself failed, so not one byte of the
#: request reached the gateway and nothing on it moved.
_UNREACHABLE_MARKERS = (
    "connection refused",
    "dial tcp",
    "no route to host",
    "no such host",
)

#: stderr substrings that place the break *after* the request went on the wire.
_INDETERMINATE_MARKERS = (
    "connection reset",
    "context deadline exceeded",
    "i/o timeout",
    "broken pipe",
    "server closed idle connection",
    "use of closed network connection",
    "goaway",
)

#: Go's bare ``EOF`` and ``unexpected EOF``, matched on word boundaries.
_EOF_RE = re.compile(r"\beof\b")

#: stderr substrings that mean the gateway answered "that object is not here".
_ABSENT_MARKERS = (
    "not found",
    "no such sandbox",
    "no such provider",
    "does not exist",
    "unknown sandbox",
    "unknown provider",
)


#: The ONLY names an ``openshell sandbox exec`` forwards into a sandbox,
#: besides the credential names its caller declares as carried.
SANDBOX_EXEC_ENV_NAMES: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
)

#: The fixed ``PATH`` every sandbox exec runs under.
SANDBOX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def sandbox_exec_environment(
    environment: Mapping[str, str], *, carried: Sequence[str] = ()
) -> dict[str, str]:
    """Narrow one exec's environment to the names that may cross the boundary.

    ``carried`` names the variables this exec deliberately takes in besides
    :data:`SANDBOX_EXEC_ENV_NAMES` — the runner's credential variables, which
    hold :data:`kew.openshell_broker.PLACEHOLDER_CREDENTIAL_VALUE` and not a
    credential. A name absent from both lists does not cross, whatever the
    caller put in ``environment``. ``PATH`` is the one admitted name whose
    VALUE is not the caller's: it is always :data:`SANDBOX_PATH`.
    """
    admitted = (*SANDBOX_EXEC_ENV_NAMES, *carried)
    crossing = {name: environment[name] for name in admitted if name in environment}
    crossing["PATH"] = SANDBOX_PATH
    return crossing


def _trim(text: str) -> str:
    """Collapse, redact and bound text before it is carried in an error."""
    collapsed = " ".join(redact_credentials(text).split())
    if len(collapsed) <= MAX_STDERR_CHARS:
        return collapsed
    return collapsed[:MAX_STDERR_CHARS] + "…"


class OpenShellError(RuntimeError):
    """One failed ``openshell`` call: what ran, how it failed, what it said.

    ``command`` is the resolved argv with credential forms redacted. It is safe
    to log because the client never puts a credential value in an argument in
    the first place.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        reason: str,
        exit_code: int | None = None,
        stderr: str = "",
    ) -> None:
        self.command = tuple(redact_credentials(part) for part in command)
        self.exit_code = exit_code
        self.stderr = _trim(stderr)
        code = "no exit code" if exit_code is None else f"exit {exit_code}"
        said = f": {self.stderr}" if self.stderr else ""
        super().__init__(f"{reason}: `{' '.join(self.command)}` ({code}){said}")


class OpenShellMissing(OpenShellError):
    """The CLI is not installed, not allowlisted, or could not be launched."""


class OpenShellOutcomeUnknown(OpenShellError):
    """The call broke after it was sent; whether the gateway acted is unknown.

    A mutating call — create, delete, upload — may have committed on the gateway
    before the connection broke or the deadline passed, so the state has to be
    re-read (:meth:`OpenShellClient.sandbox_get`) rather than assumed.
    """


class OpenShellTimeout(OpenShellOutcomeUnknown):
    """The call exceeded its deadline, so its outcome is unknown."""


class OpenShellGatewayUnreachable(OpenShellError):
    """The gateway was never reached, so nothing is known about the sandbox."""


class OpenShellNotFound(OpenShellError):
    """The gateway answered that the named sandbox or provider is not there."""


class OpenShellVersionMismatch(OpenShellError):
    """The installed CLI is not the version this client was written against."""


def _is_indeterminate(lowered: str) -> bool:
    """True when casefolded stderr places the break after the request was sent."""
    if _EOF_RE.search(lowered):
        return True
    return any(marker in lowered for marker in _INDETERMINATE_MARKERS)


def _classify(command: Sequence[str], exit_code: int, stderr: str) -> OpenShellError:
    """Map a non-zero exit to the narrowest error its stderr supports.

    An unrecognised failure stays the base class rather than being guessed into
    a specific one.
    """
    lowered = stderr.casefold()
    if any(marker in lowered for marker in _UNREACHABLE_MARKERS):
        return OpenShellGatewayUnreachable(
            command,
            reason="the openshell gateway is unreachable",
            exit_code=exit_code,
            stderr=stderr,
        )
    if _is_indeterminate(lowered):
        return OpenShellOutcomeUnknown(
            command,
            reason=(
                "the openshell call broke after it was sent, so whether the "
                "gateway acted is unknown"
            ),
            exit_code=exit_code,
            stderr=stderr,
        )
    if any(marker in lowered for marker in _ABSENT_MARKERS):
        return OpenShellNotFound(
            command,
            reason="openshell has no such sandbox or provider",
            exit_code=exit_code,
            stderr=stderr,
        )
    return OpenShellError(
        command,
        reason="openshell refused the call",
        exit_code=exit_code,
        stderr=stderr,
    )


def _argument(value: str, field: str) -> str:
    """Refuse an argument that is blank or would be read as a flag."""
    if not value.strip():
        raise ValueError(f"openshell {field} cannot be blank")
    if value.startswith("-"):
        raise ValueError(
            f"openshell {field} cannot start with '-': {value!r} reads as a flag"
        )
    return value


def _credential_env_name(name: str) -> str:
    """Refuse anything that is not a plain environment variable name."""
    if not _ENV_NAME_RE.match(name):
        raise ValueError(
            f"openshell credential must be an environment variable NAME, "
            f"not {name!r} — values never travel in argv"
        )
    return name


def _label_pair(key: str, value: str) -> str:
    """One ``key=value`` label, with the key proven not to be a flag."""
    if "=" in key:
        raise ValueError(f"openshell label key cannot contain '=': {key!r}")
    return f"{_argument(key, 'label key')}={value}"


@dataclass(frozen=True)
class Gateway:
    """Which gateway the client talks to, and which input decided that."""

    #: Empty when neither input supplied one, leaving the CLI's own default.
    endpoint: str
    #: ``environment``, ``config`` or ``cli-default``.
    source: str


@dataclass(frozen=True)
class GatewayStatus:
    """A gateway that answered, with the first line of what it said."""

    gateway: Gateway
    detail: str


@dataclass(frozen=True)
class Sandbox:
    """One sandbox as the gateway reports it under ``-o json``.

    ``status`` is whatever the CLI said, never a value this client invented: an
    unparseable payload raises instead of reporting an "unknown" sandbox.
    """

    name: str
    status: str
    identity: str
    image: str
    labels: Mapping[str, str]
    raw: Mapping[str, object]


@dataclass(frozen=True)
class Provider:
    """One credential provider: its profile and the env names it reads."""

    name: str
    profile: str
    credential_names: tuple[str, ...]
    raw: Mapping[str, object]


@dataclass(frozen=True)
class OpenShellExec:
    """A streaming ``sandbox exec`` in flight.

    ``wait`` requires a deadline, because this is the one call the client
    cannot bound itself — the caller owns how long the command may run.
    """

    command: tuple[str, ...]
    process: subprocess.Popen[str]
    #: Output ``wait`` had to take off the pipe because the caller had not read
    #: it. Empty for a caller that streams :attr:`stdout` itself.
    drained: list[str] = field(default_factory=list, compare=False)

    @property
    def stdout(self) -> IO[str]:
        """The merged stdout/stderr stream of the exec."""
        stream = self.process.stdout
        if stream is None:
            raise OpenShellError(
                self.command, reason="openshell exec produced no output stream"
            )
        return stream

    def wait(self, timeout: float) -> int:
        """Wait for the exec, killing it when it overruns ``timeout``."""
        try:
            leftover = self._wait_draining(timeout)
        except subprocess.TimeoutExpired as exc:
            raise self._killed(timeout, exc) from exc
        if leftover:
            self.drained.append(leftover)
        return self.process.wait()

    def _wait_draining(self, timeout: float) -> str:
        """Wait with the pipe kept empty, returning whatever was still unread."""
        stream = self.process.stdout
        if stream is None or stream.closed:
            self.process.wait(timeout=timeout)
            return ""
        stdout, _ = self.process.communicate(timeout=timeout)
        return stdout or ""

    def _killed(
        self, timeout: float, expired: subprocess.TimeoutExpired
    ) -> OpenShellTimeout:
        """Kill the overrunning exec, reap it, and name the deadline it blew."""
        self.process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=KILL_REAP_TIMEOUT_SECONDS)
        return OpenShellTimeout(
            self.command,
            reason=f"openshell exec exceeded {timeout:g}s and was killed",
            stderr=_stream_text(expired.stdout),
        )


@dataclass(frozen=True)
class _Completed:
    """A successful call: the argv that ran, and what it printed."""

    command: tuple[str, ...]
    stdout: str


class OpenShellSettings(Protocol):
    """The ``[sandbox.openshell]`` shape, structurally."""

    gateway: str
    version: str


def resolve_gateway(configured: str, environment: Mapping[str, str]) -> Gateway:
    """Pick the gateway endpoint and record which input supplied it."""
    from_environment = environment.get(GATEWAY_ENV, "").strip()
    if from_environment:
        return Gateway(from_environment, GATEWAY_FROM_ENVIRONMENT)
    from_config = configured.strip()
    if from_config:
        return Gateway(from_config, GATEWAY_FROM_CONFIG)
    return Gateway("", GATEWAY_FROM_CLI_DEFAULT)


def _stream_text(stream: object) -> str:
    """Best-effort text for the partial output a timeout left behind."""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", "replace")
    return stream if isinstance(stream, str) else ""


def _parse_json_object(completed: _Completed) -> dict[str, object]:
    """Parse ``-o json`` output, refusing anything that is not an object."""
    try:
        parsed = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise OpenShellError(
            completed.command,
            reason=f"openshell did not return JSON ({exc.msg})",
            stderr=completed.stdout,
        ) from exc
    if not isinstance(parsed, dict):
        raise OpenShellError(
            completed.command,
            reason=(
                f"openshell returned a JSON {type(parsed).__name__}, not an object"
            ),
            stderr=completed.stdout,
        )
    return parsed


def _required_text(
    completed: _Completed, payload: Mapping[str, object], *names: str
) -> str:
    """The first non-empty string among ``names``, or a raise naming them all."""
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise OpenShellError(
        completed.command,
        reason=f"openshell JSON has no {' / '.join(names)} field",
        stderr=completed.stdout,
    )


def _labels(completed: _Completed, payload: Mapping[str, object]) -> dict[str, str]:
    """Labels as strings. ``null`` or absent means none were set."""
    raw = payload.get("labels")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise OpenShellError(
            completed.command,
            reason="openshell JSON labels are not an object",
            stderr=completed.stdout,
        )
    return {str(key): str(value) for key, value in raw.items()}


def _credential_names(
    completed: _Completed, payload: Mapping[str, object]
) -> tuple[str, ...]:
    """The env names a provider reads, required rather than defaulted to none."""
    for name in ("credentials", "credential_names"):
        raw = payload.get(name)
        if isinstance(raw, list):
            return tuple(str(entry) for entry in raw)
    raise OpenShellError(
        completed.command,
        reason="openshell JSON has no credentials list",
        stderr=completed.stdout,
    )


def _nested(completed: _Completed, payload: Mapping[str, object], *path: str) -> object:
    """The value at ``path`` in a report, or a raise naming the whole path."""
    cursor: object = payload
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            raise OpenShellError(
                completed.command,
                reason=f"openshell JSON has no {'.'.join(path)} field",
                stderr=completed.stdout,
            )
        cursor = cursor[key]
    return cursor


def _required_flag(
    completed: _Completed, payload: Mapping[str, object], *path: str
) -> bool:
    """A boolean setting, refusing a truthy string that only looks like one."""
    value = _nested(completed, payload, *path)
    if not isinstance(value, bool):
        raise OpenShellError(
            completed.command,
            reason=f"openshell JSON {'.'.join(path)} is not a boolean",
            stderr=completed.stdout,
        )
    return value


def _required_count(
    completed: _Completed, payload: Mapping[str, object], *path: str
) -> int:
    """A non-negative integer. ``bool`` is not an integer here on purpose."""
    value = _nested(completed, payload, *path)
    if type(value) is not int or value < 0:
        raise OpenShellError(
            completed.command,
            reason=f"openshell JSON {'.'.join(path)} is not a count",
            stderr=completed.stdout,
        )
    return value


def _required_nested_text(
    completed: _Completed, payload: Mapping[str, object], *path: str
) -> str:
    """A non-empty string at ``path``."""
    value = _nested(completed, payload, *path)
    if not isinstance(value, str) or not value.strip():
        raise OpenShellError(
            completed.command,
            reason=f"openshell JSON {'.'.join(path)} is not a name",
            stderr=completed.stdout,
        )
    return value.strip()


@dataclass(frozen=True)
class GatewayReport:
    """The gateway's own account of itself, under ``status -o json``.

    kew reads the running gateway rather than a config file because the two can
    disagree: a gateway started by somebody else's service manager never read
    this host's shell settings, so a file saying "telemetry off" proves nothing
    about the process.
    """

    gateway: Gateway
    version: str
    tls: bool
    telemetry: bool
    agent_proposals: bool
    agent_approval: str
    supervisor_image: str
    sandbox_image: str
    landlock_abi: int
    raw: Mapping[str, object]


class OpenShellClient:
    """Every ``openshell`` call kew makes, with gateway and deadlines bound."""

    def __init__(
        self,
        *,
        gateway: Gateway,
        expected_version: str,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self.gateway = gateway
        self.expected_version = expected_version
        self._environment = environment

    @classmethod
    def from_settings(
        cls,
        settings: OpenShellSettings,
        environment: Mapping[str, str] | None = None,
    ) -> OpenShellClient:
        """Build a client from ``[sandbox.openshell]``."""
        source = os.environ if environment is None else environment
        return cls(
            gateway=resolve_gateway(settings.gateway, source),
            expected_version=settings.version,
            environment=environment,
        )

    # -- the one place argv is assembled and the one place it is run --------

    def _argv(self, arguments: Sequence[str]) -> list[str]:
        """Prefix the subcommand with the CLI name and the chosen gateway."""
        endpoint = self.gateway.endpoint
        gateway = [GATEWAY_FLAG, endpoint] if endpoint else []
        return [CLI, *gateway, *arguments]

    def _environ(self) -> Mapping[str, str]:
        return os.environ if self._environment is None else self._environment

    def _run(
        self,
        arguments: Sequence[str],
        *,
        timeout: float,
        env: dict[str, str] | None = None,
        retain: Sequence[str] = (),
    ) -> _Completed:
        """Run one bounded call, turning every failure into a typed error."""
        command = self._argv(arguments)
        try:
            completed = subprocess_utils.run(
                command,
                check=False,
                timeout=timeout,
                env=env,
                retain_credentials=retain,
            )
        except subprocess.TimeoutExpired as exc:
            raise OpenShellTimeout(
                command,
                reason=f"openshell exceeded {timeout:g}s, so its outcome is unknown",
                stderr=_stream_text(exc.stderr),
            ) from exc
        except ValueError as exc:
            raise OpenShellMissing(
                command,
                reason=f"the {CLI} CLI is not installed or not on the allowlist",
            ) from exc
        except OSError as exc:
            raise OpenShellMissing(
                command, reason=f"the {CLI} CLI could not be launched ({exc.strerror})"
            ) from exc
        if completed.returncode != 0:
            raise _classify(command, completed.returncode, completed.stderr)
        return _Completed(tuple(command), completed.stdout)

    # -- the CLI and the gateway itself -------------------------------------

    def version(self) -> str:
        """The installed CLI version, read from ``openshell --version``."""
        completed = self._run(["--version"], timeout=PROBE_TIMEOUT_SECONDS)
        match = _VERSION_RE.search(completed.stdout)
        if match is None:
            raise OpenShellError(
                completed.command,
                reason="openshell printed no version number",
                stderr=completed.stdout,
            )
        return match.group(0)

    def check_version(self) -> str:
        """Return the installed version, refusing one kew was not written for."""
        installed = self.version()
        if installed != self.expected_version:
            raise OpenShellVersionMismatch(
                self._argv(["--version"]),
                reason=(
                    f"openshell {installed} is installed; this client is written "
                    f"against {self.expected_version} "
                    f"(set [sandbox.openshell] version to accept it)"
                ),
            )
        return installed

    def status(self) -> GatewayStatus:
        """Prove the gateway answers, and carry the first line it said."""
        completed = self._run(["status"], timeout=PROBE_TIMEOUT_SECONDS)
        detail = next(
            (line.strip() for line in completed.stdout.splitlines() if line.strip()),
            "",
        )
        if not detail:
            raise OpenShellError(
                completed.command,
                reason="openshell status printed nothing, so the gateway is unproven",
            )
        return GatewayStatus(self.gateway, _trim(detail))

    def report(self) -> GatewayReport:
        """The gateway's self-report, as :class:`GatewayReport`."""
        completed = self._run(
            ["status", *JSON_OUTPUT_FLAGS], timeout=PROBE_TIMEOUT_SECONDS
        )
        payload = _parse_json_object(completed)
        return GatewayReport(
            gateway=self.gateway,
            version=_required_text(completed, payload, "version"),
            tls=_required_flag(completed, payload, "tls", "enabled"),
            telemetry=_required_flag(completed, payload, "telemetry", "enabled"),
            agent_proposals=_required_flag(completed, payload, "agent", "proposals"),
            agent_approval=_required_nested_text(
                completed, payload, "agent", "approval"
            ),
            supervisor_image=_required_nested_text(
                completed, payload, "images", "supervisor"
            ),
            sandbox_image=_required_nested_text(
                completed, payload, "images", "sandbox"
            ),
            landlock_abi=_required_count(completed, payload, "kernel", "landlock_abi"),
            raw=payload,
        )

    # -- sandboxes ----------------------------------------------------------

    def sandbox_create(
        self,
        name: str,
        *,
        image: str,
        providers: Iterable[str] = (),
        policy_path: Path | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        """Create a sandbox from an image, its providers and its policy file."""
        arguments = [
            "sandbox",
            "create",
            _argument(name, "sandbox name"),
            "--image",
            _argument(image, "image"),
        ]
        for provider in providers:
            arguments += ["--provider", _argument(provider, "provider name")]
        if policy_path is not None:
            arguments += ["--policy", _argument(str(policy_path), "policy path")]
        for key, value in (labels or {}).items():
            arguments += ["--label", _label_pair(key, value)]
        self._run(arguments, timeout=CONTROL_TIMEOUT_SECONDS)

    def sandbox_get(self, name: str) -> Sandbox:
        """Read one sandbox's state from ``sandbox get -o json``."""
        completed = self._run(
            [
                "sandbox",
                "get",
                _argument(name, "sandbox name"),
                *JSON_OUTPUT_FLAGS,
            ],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        payload = _parse_json_object(completed)
        return Sandbox(
            name=_required_text(completed, payload, "name"),
            status=_required_text(completed, payload, "status", "state"),
            identity=_required_text(completed, payload, "id", "sandbox_id"),
            image=_required_text(completed, payload, "image"),
            labels=_labels(completed, payload),
            raw=payload,
        )

    def sandbox_delete(self, name: str) -> None:
        """Delete a sandbox. An absent one raises :class:`OpenShellNotFound`."""
        self._run(
            ["sandbox", "delete", _argument(name, "sandbox name")],
            timeout=CONTROL_TIMEOUT_SECONDS,
        )

    def sandbox_upload(self, name: str, source: Path, destination: str) -> None:
        """Copy a host path into the sandbox, ignoring ``.gitignore``."""
        self._run(
            [
                "sandbox",
                "upload",
                _argument(name, "sandbox name"),
                _argument(str(source), "upload source"),
                _argument(destination, "upload destination"),
                NO_GIT_IGNORE_FLAG,
            ],
            timeout=TRANSFER_TIMEOUT_SECONDS,
        )

    def sandbox_download(self, name: str, source: str, destination: Path) -> None:
        """Copy a sandbox path back out to the host."""
        self._run(
            [
                "sandbox",
                "download",
                _argument(name, "sandbox name"),
                _argument(source, "download source"),
                _argument(str(destination), "download destination"),
            ],
            timeout=TRANSFER_TIMEOUT_SECONDS,
        )

    def sandbox_exec(
        self,
        name: str,
        *,
        workdir: str,
        argv: Sequence[str],
        env: dict[str, str] | None = None,
        retain: Sequence[str] = (),
    ) -> OpenShellExec:
        """Start a command in the sandbox and stream its merged output.

        ``env`` is the CLIENT's environment, which v0.1.2 forwards into the
        sandbox. ``None`` means "nothing but the baseline". Whatever the caller
        supplies, only :data:`SANDBOX_EXEC_ENV_NAMES` and the names in
        ``retain`` cross.

        ``start_new_session=True`` makes this child its own process-group
        leader, so its pid IS a pgid.

        ``retain`` names the variables that default scrubbing would otherwise
        drop out of ``env`` — ``OPENROUTER_API_KEY`` above all, which every
        boundary strips because it normally carries inference authority. The
        caller is responsible for the value being a placeholder.
        """
        if not argv:
            raise ValueError("openshell sandbox exec needs a command to run")
        command = self._argv(
            [
                "sandbox",
                "exec",
                _argument(name, "sandbox name"),
                "--workdir",
                _argument(workdir, "workdir"),
                "--",
                *argv,
            ]
        )
        try:
            process = subprocess_utils.popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=sandbox_exec_environment(
                    self._environ() if env is None else env, carried=retain
                ),
                start_new_session=True,
                retain_credentials=retain,
            )
        except ValueError as exc:
            raise OpenShellMissing(
                command,
                reason=f"the {CLI} CLI is not installed or not on the allowlist",
            ) from exc
        except OSError as exc:
            raise OpenShellMissing(
                command, reason=f"the {CLI} CLI could not be launched ({exc.strerror})"
            ) from exc
        return OpenShellExec(
            tuple(redact_credentials(part) for part in command), process
        )

    def sandbox_run(self, name: str, *, workdir: str, argv: Sequence[str]) -> str:
        """Run one short command in the sandbox and return what it printed.

        The bounded sibling of :meth:`sandbox_exec`, for a probe rather than a
        workload: it waits under :data:`PROBE_TIMEOUT_SECONDS`, and a deadline
        raises :class:`OpenShellTimeout` like every other bounded call. The
        environment goes through :func:`sandbox_exec_environment` for the same
        reason the workload's does — nothing but the baseline crosses.
        """
        if not argv:
            raise ValueError("openshell sandbox exec needs a command to run")
        return self._run(
            [
                "sandbox",
                "exec",
                _argument(name, "sandbox name"),
                "--workdir",
                _argument(workdir, "workdir"),
                "--",
                *argv,
            ],
            timeout=PROBE_TIMEOUT_SECONDS,
            env=sandbox_exec_environment(self._environ()),
        ).stdout

    def logs(self, name: str, *, since: str = "") -> str:
        """The sandbox's logs, optionally only those newer than ``since``."""
        arguments = ["logs", _argument(name, "sandbox name")]
        if since:
            arguments += ["--since", _argument(since, "logs since")]
        return self._run(arguments, timeout=PROBE_TIMEOUT_SECONDS).stdout

    # -- credential providers ----------------------------------------------

    def provider_create(
        self, name: str, *, profile: str, env_names: Sequence[str]
    ) -> None:
        """Create a provider that reads its credentials from the environment.

        ``env_names`` are names, and only names. The values reach the CLI
        through the child environment this method builds, never through argv.
        """
        credentials = tuple(_credential_env_name(entry) for entry in env_names)
        if not credentials:
            raise ValueError(
                "openshell provider needs at least one credential "
                "environment variable name"
            )
        arguments = [
            "provider",
            "create",
            _argument(name, "provider name"),
            "--profile",
            _argument(profile, "provider profile"),
        ]
        for credential in credentials:
            arguments += [CREDENTIAL_ENV_FLAG, credential]
        self._run(
            arguments,
            timeout=CONTROL_TIMEOUT_SECONDS,
            env=self._credential_environment(credentials),
            retain=credentials,
        )

    def _credential_environment(self, names: Sequence[str]) -> dict[str, str]:
        """The child environment carrying the values, proven to still hold them.

        Values are never echoed.
        """
        source = self._environ()
        unset = [name for name in names if not source.get(name, "").strip()]
        if unset:
            raise ValueError(
                "openshell provider credentials are unset in this environment: "
                + ", ".join(unset)
            )
        environment = child_environment(source, retain=names)
        stripped = [name for name in names if name not in environment]
        if stripped:
            raise ValueError(
                "openshell provider credentials cannot be forwarded to a child: "
                + ", ".join(stripped)
                + " — management authority never crosses an execution boundary"
            )
        return environment

    def provider_delete(self, name: str) -> None:
        """Delete a provider. An absent one raises :class:`OpenShellNotFound`."""
        self._run(
            ["provider", "delete", _argument(name, "provider name")],
            timeout=CONTROL_TIMEOUT_SECONDS,
        )

    def provider_get(self, name: str) -> Provider:
        """Read one provider from ``provider get -o json``."""
        completed = self._run(
            [
                "provider",
                "get",
                _argument(name, "provider name"),
                *JSON_OUTPUT_FLAGS,
            ],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        payload = _parse_json_object(completed)
        return Provider(
            name=_required_text(completed, payload, "name"),
            profile=_required_text(completed, payload, "profile"),
            credential_names=_credential_names(completed, payload),
            raw=payload,
        )
