"""Place one agent run on a host: the container runs there, the work comes back.

The credential exception, which is the whole security surface of this module:
an instance holds no GitHub, Linear, Google or cloud credential, and
:mod:`kew.hosts.environment` refuses every credential-shaped *job* variable by
name. The ONE exception is the runner's own declared model credential.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import io
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import ceil
from pathlib import Path, PurePosixPath
from typing import IO, Any, Protocol

from kew import subprocess_utils
from kew.config import DispatchConfig
from kew.credential_surface import exception_text, redact_credentials
from kew.fleet_placement import (
    abandoned_after_seconds,
    instance_is_occupied,
    record_placement,
)
from kew.hosts.environment import credential_shape, refuse_unusable_name
from kew.hosts.errors import CredentialVariableRefused, HostError, HostTimeout
from kew.hosts.gcp import (
    EXIT_MARKER,
    SHALLOW_REF_PREFIX,
    GcpProvider,
    job_stdout,
    marker_command,
    remote_session_environment,
)
from kew.hosts.provider import HostProvider, Job, JobResult
from kew.image_inputs import AGENT_IMAGE_INPUTS_LABEL

logger = logging.getLogger(__name__)

#: The transient ``systemd`` unit that removes a placed container at its
#: deadline is this prefix and the container's name.
REAPER_UNIT_PREFIX = "kew-reap-"

#: How far past its operator-side ceiling a placed container may run before the
#: instance removes it: room for the operator's own stop, which keeps the
#: verdict, to go first.
REAPER_GRACE_SECONDS = 300.0

#: The deadline a placed run with no ceiling of its own still gets.
REMOTE_DEADLINE_SECONDS = 4 * 3600.0

#: A full commit id, SHA-1 or SHA-256: the only base a shallow ship can cut at.
_GIT_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

#: The ONE run kind a model credential may reach.
DISPATCH_RUN_KIND = "dispatch"

#: The audit event one remote launch writes. Its payload names the host, the
#: instance and the credential NAMES — never a value.
REMOTE_LAUNCH_EVENT = "dispatch_remote_launch"

#: What the instance's extraction writes, beside the shipped checkout.
REMOTE_ARTIFACT_DIR = "artifact"

#: Bounds for the plumbing around the agent: probing the image, extracting the
#: artifact, reading it back, stopping a container a lost session left behind.
#: The agent's own ceiling is the caller's.
IMAGE_PROBE_TIMEOUT = 120.0
IMAGE_BUILD_TIMEOUT = 3600.0
EXTRACT_TIMEOUT = 900.0
FETCH_TIMEOUT = 900.0
CONTAINER_STOP_TIMEOUT = 120.0

#: How many of the session's last stderr lines are kept as a diagnostic.
STDERR_TAIL_LINES = 40

#: How much of that tail is retained in a message that reports it.
STDERR_TAIL_CHARS = 2000

#: Networks every container runtime already has, so a probe for one would ask
#: the daemon about something that cannot be missing: ``none`` is the
#: extraction container's, and the rest are the runtime's own defaults.
BUILT_IN_NETWORKS = frozenset({"none", "host", "bridge", "default"})

#: How long a finished session waits for its stderr drain to reach EOF. Both
#: pipes close when ssh exits, so the drain is normally already there; a
#: session that somehow holds one open must not hold the relay instead.
STDERR_SETTLE_SECONDS = 5.0

#: What the remote prelude prints on **stdout** when the session's stdin ended
#: before it had read every handoff line it was told to expect.
HANDOFF_FAILURE_MARKER = "KEW_HOST_HANDOFF_FAILED"

#: The status the prelude exits with after printing that marker. It makes the
#: prelude's own exit non-zero and nothing else reads it — the marker above is
#: the signal, and it is read before any exit code the session reports.
HANDOFF_FAILURE_EXIT = 78

#: The shell variable the prelude reads one handoff line into before using it.
#: Never a file, never an argument.
_HANDOFF_VARIABLE = "__kew_handoff"

#: Printed, then exited: what every handoff step does when its line is absent.
_HANDOFF_FAILED = (
    f"{{ printf '%s\\n' {HANDOFF_FAILURE_MARKER}; exit {HANDOFF_FAILURE_EXIT}; }}"
)

#: The read that takes exactly ONE base64 line off the session's stdin.
_HANDOFF_READ = f"IFS= read -r {_HANDOFF_VARIABLE} || {_HANDOFF_FAILED}; "

#: Dropped once the handoff has been consumed, by every prelude that reads one.
_HANDOFF_DONE = f"unset {_HANDOFF_VARIABLE}; "

#: The marker line the host contract's wrapper prints after the job. Anchored
#: at both ends: a line the agent itself emitted that merely *contains* the
#: marker is an event line, not an outcome.
_MARKER_LINE = re.compile(rf"\A{EXIT_MARKER}=(-?\d+)\Z")

#: Errors that closing a pipe onto a child that has already gone raises.
_DEAD_PIPE = (BrokenPipeError, OSError, ValueError)

#: A full content-addressed image ID as a runtime prints it.
_REMOTE_IMAGE_ID = re.compile(r"\bsha256:([0-9a-f]{64})\b")

#: What the instance's image probe prints: the ID, then the image's inputs
#: label behind a marker, so the label is read off the same answer as the ID.
_REMOTE_IMAGE_PROBE_FORMAT = (
    '{{.Id}} inputs={{with index .Config "Labels"}}'
    f'{{{{with index . "{AGENT_IMAGE_INPUTS_LABEL}"}}}}{{{{.}}}}{{{{end}}}}'
    "{{end}}"
)
_REMOTE_IMAGE_PROBE = re.compile(r"\bsha256:([0-9a-f]{64}) inputs=(<no value>|\S*)")
#: What a runtime prints for a label it does not have. Read as no label, never
#: as the label's value, whichever format produced it.
_NO_LABEL_ANSWERS = frozenset({"", "<no value>"})


class AuditLedger(Protocol):
    """The one store capability a remote launch needs: one chained append."""

    def append_audit_event(self, **kwargs: Any) -> int | None: ...


class RemoteDispatchError(HostError):
    """A remote placement could not be carried out."""


class InstanceEgressRefused(RemoteDispatchError):
    """The instance's network is not shown closed and egress is unacknowledged.

    A containment refusal, not a host failure: the row and the hold carry the
    resolver's cause token, so the remedy shown is the egress one.
    """

    #: The category every other containment refusal records.
    error_category = "containment_refused"

    def __init__(self, message: str, *, containment_refusal: str) -> None:
        super().__init__(f"[{containment_refusal}] {message}")
        #: The ledger-stable cause token (``kew.sandbox.REFUSAL_*``).
        self.containment_refusal = containment_refusal


class RemoteRunInterrupted(RemoteDispatchError):
    """The run ended without an outcome: the host or its session went away."""

    #: Recorded on the run row, so a remote interruption is distinguishable
    #: from a local container that exited non-zero.
    error_category = "remote_host_interrupted"

    def __init__(self, message: str, *, relayed: Sequence[str] = ()) -> None:
        super().__init__(message)
        #: The event lines that DID arrive before the session went away.
        self.relayed: tuple[str, ...] = tuple(relayed)


@dataclass(frozen=True)
class ModelCredential:
    """One model credential bound for a remote container's environment.

    The name is evidence and is recorded; the value is neither compared nor
    repr'd, so no accidental log line, run row or ledger payload can carry it.
    """

    name: str
    value: str = field(repr=False, compare=False)

    def __str__(self) -> str:
        """The NAME."""
        return self.name


@dataclass(frozen=True)
class RemoteSite:
    """What the shipped instance says about itself, read once per placement."""

    #: The shipped checkout, as an absolute path on the instance.
    checkout: str

    #: The ssh login's uid and gid, so the artifact is written for the login
    #: that has to read it back rather than for root.
    uid: int
    gid: int

    @property
    def artifact(self) -> str:
        """Where extraction writes on the instance: beside the checkout."""
        return str(PurePosixPath(self.checkout).parent / REMOTE_ARTIFACT_DIR)


@dataclass(frozen=True)
class RemoteImage:
    """The bytes the instance will launch, and whether it had to build them.

    ``image_id`` is read off the INSTANCE's own image store.
    """

    image_id: str
    built: bool


@dataclass(frozen=True)
class RemoteLaunch:
    """The attested facts of one remote launch. Names only, never values."""

    host: str
    instance: str
    image: str
    runner: str
    credential_names: tuple[str, ...] = ()
    image_built: bool = False
    #: The immutable ID the INSTANCE resolved :attr:`image` to. Empty only for
    #: a launch record built by hand; every placement resolves one.
    image_id: str = ""

    def audit_payload(self) -> dict[str, Any]:
        """What the launch audit event records about where this run went."""
        return {
            "host": self.host,
            "instance": self.instance,
            "image": self.image,
            "runner": self.runner,
            # By NAME.
            "credentials": list(self.credential_names),
            "image_built": self.image_built,
            "image_id": self.image_id,
        }


@dataclass(frozen=True)
class RemoteDispatchResult:
    """What a finished remote placement hands back, as data."""

    launch: RemoteLaunch
    exit_code: int
    relayed: tuple[str, ...]
    artifact_dir: Path

    #: The tail of what the session wrote to stderr, redacted and bounded.
    stderr: str = ""

    #: Why the instance's idle stop could not be armed when the placement let
    #: the host go, or empty when it was armed or rightly left to another run.
    #: The run's verdict stands either way.
    release_error: str = ""

    @property
    def ok(self) -> bool:
        """True iff the remote container exited zero."""
        return self.exit_code == 0


def permit_model_credentials(
    requested: Mapping[str, str], *, runner: str, run_kind: str
) -> tuple[ModelCredential, ...]:
    """The credentials that may reach *runner*'s container on a remote host.

    Every name is checked as a *name* first: it is interpolated into the
    remote shell's prelude, where — unlike a value — it cannot be quoted.
    """
    if not requested:
        return ()
    if run_kind.strip() != DISPATCH_RUN_KIND:
        name = sorted(requested)[0]
        raise CredentialVariableRefused(
            name,
            f"the run kind is {run_kind!r} and only a {DISPATCH_RUN_KIND!r} run "
            "may carry the runner's model credential to a host",
        )
    from kew.sandbox import runner_credential_env_vars

    declared = frozenset(runner_credential_env_vars(runner))
    permitted: list[ModelCredential] = []
    for name in sorted(requested):
        refuse_unusable_name(name)
        if name not in declared:
            raise CredentialVariableRefused(name, _not_declared(name, runner, declared))
        if not requested[name]:
            raise CredentialVariableRefused(
                name,
                "it was requested with an empty value, which authenticates nothing",
            )
        permitted.append(ModelCredential(name=name, value=requested[name]))
    return tuple(permitted)


def _not_declared(name: str, runner: str, declared: frozenset[str]) -> str:
    """Why *name* is not a credential *runner*'s container may receive."""
    shape = credential_shape(name)
    known = ", ".join(sorted(declared)) or "none"
    return f"{runner} declares no such credential (it declares: {known})" + (
        f" and {shape}" if shape else ""
    )


def bundle_checkout(checkout_dir: Path, workspace: Path, *, base_sha: str) -> Path:
    """Bundle the run's checkout into *workspace*: *base_sha* up to ``HEAD`` only.

    The operator's checkout is only ever READ. A bundle an earlier ship left in
    *workspace* is deleted before anything else.
    """
    source = Path(checkout_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    bundle = workspace / "repo.bundle"
    bundle.unlink(missing_ok=True)
    if not (source / ".git").exists():
        raise RemoteDispatchError(
            f"cannot ship {source}: it is not a git checkout, so there is "
            "nothing to bundle"
        )
    if subprocess_utils.ensure_tool("git") is None:
        raise RemoteDispatchError(
            "a run cannot be placed on a host without git on PATH: the"
            " checkout travels as a git bundle"
        )
    head = _shipped_head(source, base_sha)
    objects = _shipped_objects(source, base_sha, head)
    _scan_shipped(source, base_sha, head, objects)
    shallow = workspace / "shallow-ship"
    shutil.rmtree(shallow, ignore_errors=True)
    try:
        _git(shallow.parent, "init", "--quiet", str(shallow), what=source)
        _pack_into(source, shallow, objects)
        boundaries = _shipped_boundaries(source, base_sha, head)
        (shallow / ".git" / "shallow").write_text(
            "".join(f"{sha}\n" for sha in boundaries), encoding="ascii"
        )
        _git(shallow, "update-ref", "refs/heads/kew-ship", head, what=source)
        _git(shallow, "symbolic-ref", "HEAD", "refs/heads/kew-ship", what=source)
        refs = [f"{SHALLOW_REF_PREFIX}{index}" for index in range(len(boundaries))]
        for ref, sha in zip(refs, boundaries, strict=True):
            _git(shallow, "update-ref", ref, sha, what=source)
        _git(shallow, "bundle", "create", str(bundle), "HEAD", *refs, what=source)
    except BaseException:
        bundle.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(shallow, ignore_errors=True)
    return bundle


def _git(cwd: Path, *args: str, what: Path) -> str:
    """Run one git command for the bundle, or refuse naming *what* is shipped."""
    try:
        result = subprocess_utils.run(["git", *args], cwd=cwd, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteDispatchError(f"cannot bundle {what}: {exc}") from exc
    if result.returncode != 0:
        raise RemoteDispatchError(
            f"cannot bundle {what}: git {args[0]}: {(result.stderr or '').strip()}"
        )
    return (result.stdout or "").strip()


def _shipped_head(source: Path, base_sha: str) -> str:
    """The ONE commit this ship carries: ``HEAD``, resolved once, over *base_sha*.

    A base ``HEAD`` does not descend from has no bounded history to ship:
    shipping it would mean shipping everything, so it is refused.
    """
    if not _GIT_OID.fullmatch(base_sha):
        raise RemoteDispatchError(
            f"cannot ship {source}: the base {base_sha!r} is not a commit id"
        )
    head = _git(source, "rev-parse", "--verify", "HEAD^{commit}", what=source)
    if not _GIT_OID.fullmatch(head):
        raise RemoteDispatchError(f"cannot ship {source}: HEAD is not a commit")
    _git(source, "merge-base", "--is-ancestor", base_sha, head, what=source)
    return head


def _object_ids(listing: str) -> list[str]:
    """The object ids of a ``rev-list --objects`` listing, paths dropped."""
    return [line.split(" ", 1)[0] for line in listing.splitlines() if line]


def _shipped_objects(source: Path, base_sha: str, head: str) -> list[str]:
    """Every object the bundle may hold: the whole tree of every shipped commit.

    The shipped commits are ``base..head``'s and the base itself.
    """
    commits = _git(source, "rev-list", f"{base_sha}..{head}", what=source).split()
    return _commit_objects(source, [*commits, base_sha])


def _commit_objects(source: Path, commits: Sequence[str]) -> list[str]:
    """Each of *commits* and every object of its whole tree, deduplicated."""
    result = subprocess_utils.run_bytes(
        ["git", "rev-list", "--objects", "--no-walk", "--stdin"],
        stdin="".join(f"{oid}\n" for oid in commits).encode("ascii"),
        cwd=source,
    )
    if result.returncode != 0:
        raise RemoteDispatchError(
            f"cannot bundle {source}: git rev-list: "
            f"{result.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return list(dict.fromkeys(_object_ids(result.stdout.decode("utf-8", "replace"))))


def _pack_into(source: Path, shallow: Path, objects: Sequence[str]) -> None:
    """Pack exactly *objects* out of *source* into *shallow*'s object store."""
    pack_base = shallow / ".git" / "objects" / "pack" / "pack"
    result = subprocess_utils.run_bytes(
        ["git", "pack-objects", "--quiet", str(pack_base)],
        stdin="".join(f"{oid}\n" for oid in objects).encode("ascii"),
        cwd=source,
    )
    if result.returncode != 0:
        raise RemoteDispatchError(
            f"cannot bundle {source}: git pack-objects: "
            f"{result.stderr.decode('utf-8', errors='replace').strip()}"
        )


def _shipped_boundaries(source: Path, base_sha: str, head: str) -> list[str]:
    """The shipped commits whose parents were not shipped: the shallow boundary.

    The base always, and any commit above it with a parent outside
    ``base..head`` — the first commit of a branch that forked behind the base
    and was merged in.
    """
    listing = _git(
        source, "rev-list", "--parents", f"{base_sha}..{head}", what=source
    ).splitlines()
    shipped = {line.split()[0] for line in listing if line} | {base_sha}
    boundaries = [base_sha]
    for line in listing:
        commit, *parents = line.split()
        if any(parent not in shipped for parent in parents):
            boundaries.append(commit)
    return boundaries


def _scan_shipped(
    source: Path, base_sha: str, head: str, objects: Sequence[str]
) -> None:
    """Refuse to ship objects that carry a credential this machine holds.

    The publication scan (:func:`kew.publication_scan.scan_output`), over
    EXACTLY the *objects* the bundle packs, less the base commit and its own
    tree — the published state a push's scan trusts too.
    """
    from kew.publication_scan import (
        OutputScanError,
        OutputScanTarget,
        output_scan_values,
        scan_output,
    )

    trusted = frozenset(_commit_objects(source, [base_sha]))
    target = OutputScanTarget(
        repository=source,
        base_sha=base_sha,
        head_sha=head,
        objects=tuple(oid for oid in objects if oid not in trusted),
    )
    try:
        scan = scan_output(target, output_scan_values())
    except OutputScanError as exc:
        raise RemoteDispatchError(
            f"cannot ship {source}: the secret scan could not complete: {exc}"
        ) from exc
    if scan.verdict != "clean":
        raise RemoteDispatchError(
            f"refusing to ship {source} to a host: the secret scan found "
            f"{scan.describe()}"
        )


def read_prompt_handoff(checkout_dir: Path) -> str:
    """The prompt the local path wrote into *checkout_dir*, read to carry it up.

    A missing prompt refuses the placement HERE.
    """
    from kew.sandbox import PROMPT_FILENAME

    path = Path(checkout_dir) / PROMPT_FILENAME
    try:
        prompt = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RemoteDispatchError(
            f"cannot place a dispatch without its prompt handoff ({path}): "
            f"{exc}. A git bundle carries committed objects and that file is "
            "deliberately untracked, so it is read here and handed to the "
            "instance on the session's stdin"
        ) from exc
    if not prompt.strip():
        raise RemoteDispatchError(
            f"the prompt handoff {path} is empty, and an agent with no prompt "
            "does no work: the container's entrypoint would exit 64 on the "
            "instance, so the placement is refused here"
        )
    return prompt


def prompt_prelude(site: RemoteSite) -> str:
    """The remote shell that takes the prompt off stdin into the clone.

    The instance's clone gets the SAME worktree-local exclude the local
    path writes.
    """
    from kew.sandbox import PROMPT_FILENAME

    checkout = PurePosixPath(site.checkout)
    target = shlex.quote(str(checkout / PROMPT_FILENAME))
    info = shlex.quote(str(checkout / ".git" / "info"))
    exclude = shlex.quote(str(checkout / ".git" / "info" / "exclude"))
    write = (
        f"rm -f {target} && (umask 077; set -C; "
        f'printf %s "${_HANDOFF_VARIABLE}" | base64 -d > {target})'
    )
    ignore = f"printf '%s\\n' {shlex.quote(PROMPT_FILENAME)} >> {exclude}"
    return (
        _HANDOFF_READ
        + f"{{ mkdir -p {info} && {write} && {ignore}; }} || {_HANDOFF_FAILED}; "
        + _HANDOFF_DONE
    )


def prompt_handoff(prompt: str) -> str:
    """The prompt as the one base64 line :func:`prompt_prelude` reads first."""
    return base64.b64encode(prompt.encode("utf-8")).decode("ascii") + "\n"


def read_remote_site(provider: HostProvider) -> RemoteSite:
    """Ask the shipped instance for the absolute checkout path and login ids."""
    result = provider.run(
        Job(
            name="remote-site",
            command='printf "%s %s %s" "$(id -u)" "$(id -g)" "$PWD"',
            timeout_seconds=IMAGE_PROBE_TIMEOUT,
        )
    )
    fields = result.log.split()
    if not result.ok or len(fields) < 3:
        raise RemoteDispatchError(
            f"instance {provider.address} did not report its checkout path and "
            f"login ids, so the container's mounts cannot be addressed: "
            f"{result.log.strip()[:500]!r}"
        )
    uid, gid, checkout = fields[0], fields[1], fields[-1]
    if not uid.isdigit() or not gid.isdigit() or not checkout.startswith("/"):
        raise RemoteDispatchError(
            f"instance {provider.address} reported an unusable site "
            f"({uid!r}, {gid!r}, {checkout!r})"
        )
    return RemoteSite(checkout=checkout, uid=int(uid), gid=int(gid))


@dataclass(frozen=True)
class _InstanceImage:
    """What the instance's image store says about a tag: its ID and label."""

    image_id: str
    #: The image's :data:`~kew.image_inputs.AGENT_IMAGE_INPUTS_LABEL`, or
    #: ``None`` when it carries none.
    inputs_digest: str | None


def _inspect_remote_image(
    provider: HostProvider, *, image: str, runtime: str
) -> _InstanceImage | None:
    """The immutable ID the instance resolves *image* to, and the inputs label
    that image carries, or None when absent.

    A probe that succeeded and still produced no single ID is a daemon
    saying something kew cannot attest, so it refuses here.
    """
    probe = provider.run(
        Job(
            name="image-probe",
            command=(
                f"{shlex.quote(runtime)} image inspect --format "
                f"{shlex.quote(_REMOTE_IMAGE_PROBE_FORMAT)} {shlex.quote(image)}"
            ),
            timeout_seconds=IMAGE_PROBE_TIMEOUT,
        )
    )
    if not probe.ok:
        return None
    found = set(_REMOTE_IMAGE_ID.findall(probe.log))
    if len(found) != 1:
        raise RemoteDispatchError(
            f"instance {provider.address} holds image {image} but named "
            f"{len(found)} immutable IDs for it, so what a container there "
            "would run cannot be attested and the placement is refused"
        )
    labels = {
        label
        for _id, label in _REMOTE_IMAGE_PROBE.findall(probe.log)
        if label not in _NO_LABEL_ANSWERS
    }
    return _InstanceImage(
        image_id=f"sha256:{found.pop()}",
        inputs_digest=labels.pop() if len(labels) == 1 else None,
    )


def _stale_pin(image: str, found: _InstanceImage) -> str | None:
    """Why the instance's *image* is not the build its pin tag names, or None."""
    from kew.sandbox import pinned_inputs_label_problem

    return pinned_inputs_label_problem(image, found.inputs_digest)


def ensure_agent_image(
    provider: HostProvider, *, image: str, runner: str, runtime: str
) -> RemoteImage:
    """Make the pinned agent image exist on the instance, and name its bytes.

    What it builds from is THIS machine's packaged image inputs. A build that
    fails refuses the placement here. What comes back is the INSTANCE's
    immutable ID for that tag. A probe that answers ``ok`` without producing one
    ID refuses the placement here, before the agent runs. A rebuild whose image
    still does not carry the inputs label refuses the placement.
    """
    found = _inspect_remote_image(provider, image=image, runtime=runtime)
    if found is not None and _stale_pin(image, found) is None:
        return RemoteImage(image_id=found.image_id, built=False)
    dockerfile, context, label = packaged_build_context(runner, image)
    build = relay_remote_session(
        provider,
        image_build_command(runtime, image=image, dockerfile=dockerfile, label=label),
        handoff=context,
        timeout=IMAGE_BUILD_TIMEOUT,
    )
    if not build.ok:
        tail = "\n".join(line.rstrip("\n") for line in build.lines)[-2000:]
        raise RemoteDispatchError(
            f"instance {provider.address} has no usable image {image} and could "
            f"not build one for {runner} (exit {build.exit_code}): "
            f"{redact_credentials(tail)}{_because(build.stderr)}"
        )
    built = _inspect_remote_image(provider, image=image, runtime=runtime)
    if built is None:
        raise RemoteDispatchError(
            f"instance {provider.address} reported a successful build of "
            f"{image} for {runner} but still holds no such image, so the "
            "placement is refused rather than launched against nothing"
        )
    stale = _stale_pin(image, built)
    if stale is not None:
        raise RemoteDispatchError(
            f"instance {provider.address} rebuilt {image} for {runner}, but the "
            f"image it now holds {stale}, so the placement is refused"
        )
    return RemoteImage(image_id=built.image_id, built=True)


def packaged_build_context(runner: str, image: str) -> tuple[str, str, str]:
    """*runner*'s packaged image context as a base64 tar, its Dockerfile, and
    the inputs label an image built from it carries.

    *image* must be the tag those inputs pin. An unreadable context is a
    placement refused, never a stray exception.
    """
    from kew.image_inputs import inputs_label
    from kew.sandbox import (
        _validate_packaged_image_tag,
        packaged_agent_image_context,
        packaged_image_dockerfile,
    )

    try:
        context = packaged_agent_image_context()
        _validate_packaged_image_tag(context, runner, image)
        dockerfile = packaged_image_dockerfile(runner)
        label = inputs_label(context)
    except (ValueError, OSError) as exc:
        raise RemoteDispatchError(
            f"cannot build {image} for {runner} on a host from kew's packaged "
            f"image inputs: {exc}"
        ) from exc
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(context / "docker", arcname="docker", filter=_portable_member)
    encoded = base64.encodebytes(buffer.getvalue()).decode("ascii")
    return dockerfile.relative_to(context).as_posix(), encoded, label


def _portable_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """A context member owned by nobody in particular: the build sets owners."""
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


def image_build_command(
    runtime: str, *, image: str, dockerfile: str, label: str
) -> str:
    """The remote build: the context off stdin, into the runtime's ``build -``.

    *label* is the image's inputs label, the one a launch of the pin tag reads
    back.
    """
    build = (
        f"{shlex.quote(runtime)} build -f {shlex.quote(dockerfile)} "
        f"--label {shlex.quote(label)} -t {shlex.quote(image)} -"
    )
    return f"bash -c {shlex.quote(f'set -o pipefail; base64 -d | {build}')}"


def container_network(argv: Sequence[str]) -> str | None:
    """The network *argv* attaches its container to, when kew has to ask for it.

    ``None`` when there is nothing to probe: ``network = "open"`` omits the flag
    altogether, and a built-in network cannot be absent.
    """
    words = list(argv)
    if "--network" not in words[:-1]:
        return None
    name = words[words.index("--network") + 1]
    return None if name in BUILT_IN_NETWORKS else name


#: The metadata server's entry for the instance's DEFAULT service account.
#: Link-local and answered only on the instance itself.
_SERVICE_ACCOUNTS_URL = (
    "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/"
)

#: Exit codes of :func:`_identity_probe`: an attached account, and an answer
#: the probe could not read.
_IDENTITY_ATTACHED = 3
_IDENTITY_UNKNOWN = 4

#: How long the identity probe may take: one request to a link-local server.
IDENTITY_PROBE_TIMEOUT = 60.0


#: The marker the probe prints after the response headers: the status curl
#: read, on a line of its own, so a header can never be mistaken for it.
_IDENTITY_STATUS = "KEW_METADATA_STATUS="


def _identity_probe() -> str:
    """The remote check that the instance has no cloud identity to lend.

    Exactly one answer is clean: a ``404`` that carries the metadata
    server's own ``Metadata-Flavor: Google`` response header — the server
    saying the instance has no default service account. Every other answer
    is not. No ``-L``: a redirect is not the server's answer.
    """
    request = (
        "curl -q --noproxy '*' -s -m 5 -H 'Metadata-Flavor: Google' "
        f"-o /dev/null -D - -w '\\n{_IDENTITY_STATUS}%{{http_code}}\\n' "
        f"{_SERVICE_ACCOUNTS_URL}"
    )
    return (
        f"command -v curl >/dev/null 2>&1 || exit {_IDENTITY_UNKNOWN}; "
        f"answer=$({request}) || exit {_IDENTITY_UNKNOWN}; "
        f"status=$(printf '%s\\n' \"$answer\" | sed -n 's/^{_IDENTITY_STATUS}//p'); "
        "printf '%s\\n' \"$answer\" | tr -d '\\r' | "
        f"grep -qix 'metadata-flavor: google' || exit {_IDENTITY_UNKNOWN}; "
        f'case "$status" in 404) exit 0 ;; 200) exit {_IDENTITY_ATTACHED} ;; '
        f"*) exit {_IDENTITY_UNKNOWN} ;; esac"
    )


def refuse_instance_identity(provider: HostProvider) -> None:
    """Refuse to start a run on an instance that could hand out a cloud token.

    An instance with a service account attached serves a token to anything
    that asks its metadata server — including a container on its network — so
    the run is refused before any credential is handed over.
    """
    outcome = relay_remote_session(
        provider,
        f"sh -c {shlex.quote(_identity_probe())}",
        timeout=IDENTITY_PROBE_TIMEOUT,
    )
    if outcome.ok:
        return
    reason = (
        "has a service account attached, so its metadata server hands a cloud "
        "token to anything on it"
        if outcome.exit_code == _IDENTITY_ATTACHED
        else f"could not prove it has no service account (exit {outcome.exit_code})"
    )
    raise RemoteDispatchError(
        f"refusing to place a run on instance {provider.address}: it {reason}. "
        "Remove the instance's service account (gcloud compute instances "
        "set-service-account --no-service-account --no-scopes) and retry"
    )


def admit_instance_egress(
    provider: HostProvider,
    *,
    config: DispatchConfig,
    runner: str,
    handed_over: Sequence[str],
    probed: tuple[str, JobResult] | None,
) -> None:
    """Apply the open-egress rule to the network on the instance, not this one.

    *probed* is :func:`ensure_agent_network`'s answer for the network the argv
    names; any other network is asked for here.
    """
    from kew.progress import _warn
    from kew.sandbox import (
        NetworkShapeUnreadable,
        SandboxRuntimeUnavailable,
        require_open_egress_acknowledgement,
    )

    runtime = config.sandbox.runtime

    def inspect(name: str) -> str:
        if probed is not None and probed[0] == name:
            found = probed[1]
        else:
            found = _probe_instance_network(provider, name=name, runtime=runtime)
        if not found.ok:
            raise NetworkShapeUnreadable(
                f"{runtime} network inspect on {provider.address} exited "
                f"{found.exit_code}"
            )
        # ssh and the daemon may add stderr to the log; only stdout is JSON.
        return job_stdout(found.log)

    try:
        warning = require_open_egress_acknowledgement(
            config.sandbox,
            runner=runner,
            runtime=runtime,
            inspect=inspect,
            credentials=handed_over,
        )
    except SandboxRuntimeUnavailable as exc:
        raise InstanceEgressRefused(
            f"refusing to place a run on instance {provider.address}: {exc}",
            containment_refusal=exc.reason,
        ) from exc
    if warning:
        _warn(f"Instance {provider.address}: {warning}")


def _probe_instance_network(
    provider: HostProvider, *, name: str, runtime: str
) -> JobResult:
    """Ask the instance's daemon about one network."""
    return provider.run(
        Job(
            name="network-probe",
            command=f"{shlex.quote(runtime)} network inspect {shlex.quote(name)}",
            timeout_seconds=IMAGE_PROBE_TIMEOUT,
        )
    )


def ensure_agent_network(
    provider: HostProvider, *, argv: Sequence[str], runtime: str
) -> tuple[str, JobResult] | None:
    """Refuse the placement when the launch's network is absent on the instance."""
    name = container_network(argv)
    if name is None:
        return None
    probe = _probe_instance_network(provider, name=name, runtime=runtime)
    if probe.ok:
        return name, probe
    raise RemoteDispatchError(
        _network_refusal(provider, name=name, runtime=runtime, probe=probe)
    )


def _network_refusal(
    provider: HostProvider, *, name: str, runtime: str, probe: JobResult
) -> str:
    """Why the placement is refused, after asking why the probe did not answer."""
    reached = provider.run(
        Job(
            name="daemon-probe",
            command=f"{shlex.quote(runtime)} info",
            timeout_seconds=IMAGE_PROBE_TIMEOUT,
        )
    )
    client = PurePosixPath(runtime).name
    said = probe.log.strip()[-2000:] or reached.log.strip()[-2000:]
    if not reached.ok:
        return (
            f"instance {provider.address} could not be asked whether its "
            f"{name!r} network exists, because {client} there reached no "
            f"daemon, so the placement is refused knowing nothing about the "
            f"network{_because(said)}"
        )
    return (
        f"instance {provider.address} has no {name!r} network, so its daemon "
        f"would refuse the agent container before it ran: create one there "
        f"({client} network create --driver bridge {name}) and restrict its "
        f"egress — kew installs no rules on it — or set "
        f'[sandbox] network = "open" to dispatch with full egress'
        f"{_because(said)}"
    )


#: The remote shell variable credential *index* waits in, still base64.
_CREDENTIAL_VARIABLE = "__kew_credential_{index}"

#: ``$0`` of the in-container handoff shell, so ``ps`` inside it names it.
_CONTAINER_HANDOFF_NAME = "kew-credential-handoff"

#: The shell the in-container handoff runs under. Every packaged agent image
#: is Debian-based, so it has one, and ``base64`` beside it.
_CONTAINER_SHELL = "/bin/sh"


def credential_prelude(credentials: Sequence[ModelCredential]) -> str:
    """The remote shell that takes each credential off stdin and HOLDS it.

    The value reaches the instance on the ssh session's **stdin** and lives
    only in the login shell's memory, still base64-encoded, in a variable
    that is never exported: it is never written to the instance's disk, never
    appears on a command line, and is never in the environment the container
    runtime's client reads.
    """
    if not credentials:
        return ""
    steps = [
        _HANDOFF_READ
        + f'{_CREDENTIAL_VARIABLE.format(index=index)}="${_HANDOFF_VARIABLE}"; '
        for index, _credential in enumerate(credentials)
    ]
    return "".join(steps) + _HANDOFF_DONE


def credential_handoff(credentials: Sequence[ModelCredential]) -> str:
    """What is written to the ssh session's stdin: one base64 line per name.

    In the same order :func:`credential_prelude` reads them.
    """
    return "".join(
        base64.b64encode(credential.value.encode("utf-8")).decode("ascii") + "\n"
        for credential in credentials
    )


def credential_launch(credentials: Sequence[ModelCredential]) -> str:
    """The pipe that hands the held credentials to the container's stdin."""
    if not credentials:
        return ""
    held = " ".join(
        f'"${_CREDENTIAL_VARIABLE.format(index=index)}"'
        for index, _credential in enumerate(credentials)
    )
    return f"printf '%s\\n' {held} | "


def container_handoff_script(names: Sequence[str]) -> str:
    """The shell the container runs first: credentials off stdin, then the agent."""
    steps = []
    for name in names:
        refuse_unusable_name(name)
        steps.append(
            _HANDOFF_READ
            + f'{name}="$(printf %s "${_HANDOFF_VARIABLE}" | base64 -d)" '
            + f"|| {_HANDOFF_FAILED}; export {name}; "
        )
    return "".join(steps) + _HANDOFF_DONE + 'exec "$@" </dev/null'


def credential_stdin_argv(
    argv: Sequence[str],
    *,
    image: str,
    command: Sequence[str],
    handed_over: Sequence[str],
    entrypoint: Sequence[str],
) -> list[str]:
    """*argv* taking its handed-over credentials on stdin, not from ``--env``.

    An argv with nothing to hand over is returned as it is.
    """
    words = list(argv)
    if not handed_over:
        return words
    kept = frozenset(handed_over)
    options, command = _split_at_image(words, image=image, command=command)
    original = list(entrypoint)
    filtered: list[str] = []
    stream = iter(options)
    for word in stream:
        if word in ("-e", "--env"):
            name = next(stream, "")
            if name not in kept:
                filtered.extend((word, name))
        elif word == "--entrypoint":
            original = [next(stream, "")]
        else:
            filtered.append(word)
    if not original or not original[0]:
        raise RemoteDispatchError(
            f"the image {image!r} names no entrypoint, so the credential "
            "handoff has nothing to hand the agent on to"
        )
    return [
        *filtered,
        "-i",
        "--entrypoint",
        _CONTAINER_SHELL,
        image,
        "-c",
        container_handoff_script(list(handed_over)),
        _CONTAINER_HANDOFF_NAME,
        *original,
        *command,
    ]


def _split_at_image(
    words: Sequence[str], *, image: str, command: Sequence[str]
) -> tuple[list[str], list[str]]:
    """*words* split around the image: the run options, and the *command*.

    The argv builder ends every container argv with the image and then the
    command, so the image is the word ``len(command)`` from the end. Anything
    else is an argv this does not understand and is refused.
    """
    at = len(words) - len(command) - 1
    if at < 0 or words[at] != image or list(words[at + 1 :]) != list(command):
        raise RemoteDispatchError(
            f"the agent argv does not end with its image {image!r} and the "
            "runner's command, so the credential cannot be handed to the "
            "container"
        )
    return list(words[:at]), list(words[at + 1 :])


def withheld_prelude(names: Sequence[str]) -> str:
    """The remote shell that drops every name this launch did NOT hand over."""
    for name in names:
        refuse_unusable_name(name)
    return f"unset {' '.join(names)}; " if names else ""


def placed_environment_argv(
    argv: Sequence[str], *, handed_over: Sequence[str]
) -> list[str]:
    """*argv* importing from the remote shell ONLY the names handed over."""
    from kew.sandbox import CONTROLLED_PROXY_NAMES

    kept = frozenset(handed_over)
    placed: list[str] = []
    words = iter(argv)
    for word in words:
        if word not in ("-e", "--env"):
            placed.append(word)
            continue
        name = next(words, "")
        if "=" in name or name in kept:
            placed.extend((word, name))
        elif name in CONTROLLED_PROXY_NAMES:
            placed.extend((word, f"{name}="))
    return placed


def withheld_names(runner: str, handed_over: Sequence[str]) -> list[str]:
    """Every declared and proxy name a placed launch must not import."""
    from kew.sandbox import CONTROLLED_PROXY_NAMES, runner_credential_env_vars

    kept = frozenset(handed_over)
    candidates = (*runner_credential_env_vars(runner), *CONTROLLED_PROXY_NAMES)
    return [name for name in dict.fromkeys(candidates) if name not in kept]


def host_side_paths_relocated(argv: Sequence[str], *, site: RemoteSite) -> list[str]:
    """*argv* with its HOST-side scratch paths pointed at the running host.

    Every other word, including every mount, cap and environment name, crosses
    unchanged.
    """
    relocated = list(argv)
    workspace = PurePosixPath(site.checkout).parent
    for index, word in enumerate(relocated[:-1]):
        if word == "--cidfile":
            name = PurePosixPath(relocated[index + 1]).name
            relocated[index + 1] = str(workspace / name)
    return relocated


def reaper_prelude(
    container: RemoteContainer | None, *, deadline_seconds: float
) -> str:
    """Arm the instance's own removal of *container* once its budget is spent.

    A launch whose argv names no container cannot be reaped by name, so it is
    refused rather than started without a deadline.
    """
    if container is None:
        raise RemoteDispatchError(
            "the agent argv names no container, so the instance could not "
            "remove it at its deadline; a credential-bearing container is never "
            "started without one"
        )
    unit = _reaper_unit(container)
    seconds = max(1, ceil(deadline_seconds))
    return (
        f"{_disarm_reaper(unit)} && "
        f"sudo systemd-run --quiet --collect --on-active={seconds}s --unit={unit} "
        f"{_container_removal(container)}"
    )


def _reaper_unit(container: RemoteContainer) -> str:
    """The quoted name of the transient unit that reaps *container*."""
    return shlex.quote(f"{REAPER_UNIT_PREFIX}{container.name}")


def _container_removal(container: RemoteContainer) -> str:
    """The instance command that forgets *container* by name."""
    return f"{shlex.quote(container.runtime)} rm -f {shlex.quote(container.name)}"


def _disarm_reaper(unit: str) -> str:
    """Stop the reaper *unit* and clear its failed state; never fails itself."""
    return (
        f"{{ sudo systemctl stop {unit}.timer {unit}.service >/dev/null 2>&1; "
        f"sudo systemctl reset-failed {unit}.timer {unit}.service "
        ">/dev/null 2>&1 || true; }"
    )


def remote_deadline(timeout_seconds: float | None) -> float:
    """How long the instance lets a placed container live: its budget plus grace.

    A run with no ceiling still gets :data:`REMOTE_DEADLINE_SECONDS`.
    """
    budget = REMOTE_DEADLINE_SECONDS if timeout_seconds is None else timeout_seconds
    return budget + REAPER_GRACE_SECONDS


def remote_agent_command(
    argv: Sequence[str],
    *,
    site: RemoteSite,
    credentials: Sequence[ModelCredential],
    deadline_seconds: float,
    withheld: Sequence[str] = (),
) -> str:
    """The remote line that runs kew's own container argv on the instance."""
    script = remote_agent_script(
        argv,
        site=site,
        credentials=credentials,
        deadline_seconds=deadline_seconds,
        withheld=withheld,
    )
    return f"sh -c {shlex.quote(script)}"


def remote_agent_script(
    argv: Sequence[str],
    *,
    site: RemoteSite,
    credentials: Sequence[ModelCredential],
    deadline_seconds: float,
    withheld: Sequence[str] = (),
) -> str:
    """The shell script that runs kew's own container argv on the instance.

    *withheld* names are unset before anything is exported.
    """
    if not argv:
        raise RemoteDispatchError("a remote launch needs a container argv")
    quoted = " ".join(
        shlex.quote(word) for word in host_side_paths_relocated(argv, site=site)
    )
    # The prompt is read off stdin FIRST, so the handoff payload is written in
    # this order too: the prelude reads positionally and never names a value.
    prelude = (
        withheld_prelude(withheld)
        + prompt_prelude(site)
        + credential_prelude(credentials)
    )
    reaper = reaper_prelude(
        launched_container(argv, site=site), deadline_seconds=deadline_seconds
    )
    launch = credential_launch(credentials)
    return (
        f"set +x; cd {shlex.quote(site.checkout)} && {reaper} && "
        f"{{ {prelude}}} && {launch}{quoted}"
    )


def remote_agent_handoff(prompt: str, credentials: Sequence[ModelCredential]) -> str:
    """Every base64 line one launch's prelude reads, in the order it reads them."""
    return prompt_handoff(prompt) + credential_handoff(credentials)


@dataclass(frozen=True)
class RemoteContainer:
    """What has to be reached ON the instance to stop a launched container."""

    runtime: str
    name: str
    cidfile: str | None = None


def launched_container(
    argv: Sequence[str], *, site: RemoteSite
) -> RemoteContainer | None:
    """The runtime, name and id file of the container *argv* launches there.

    ``None`` when the argv names no container to stop.
    """
    from kew.sandbox import _argv_runtime_and_name

    relocated = host_side_paths_relocated(argv, site=site)
    try:
        runtime, name = _argv_runtime_and_name(relocated)
    except (ValueError, IndexError):
        logger.warning(
            "a remote launch argv names no --name, so a container it leaves "
            "running on the instance cannot be stopped by kew"
        )
        return None
    cidfile = None
    if "--cidfile" in relocated[:-1]:
        cidfile = relocated[relocated.index("--cidfile") + 1]
    return RemoteContainer(runtime=runtime, name=name, cidfile=cidfile)


def _remove_on_instance(
    provider: HostProvider, *, command: str, name: str, job: str
) -> JobResult | None:
    """Run one removal on the instance; ``None`` when it could not be asked."""
    try:
        return provider.run(
            Job(name=job, command=command, timeout_seconds=CONTAINER_STOP_TIMEOUT)
        )
    except HostError as exc:
        logger.warning(
            "could not remove container %s on %s, so its name may still be "
            "taken there: %s",
            name,
            provider.address,
            exc,
        )
        return None


def sweep_remote_container(
    provider: HostProvider, container: RemoteContainer | None
) -> None:
    """Free the per-item container name on the instance BEFORE the launch.

    Only the NAME is removed, not the id file.
    """
    if container is None:
        return
    result = _remove_on_instance(
        provider,
        command=f"{shlex.quote(container.runtime)} rm -f {shlex.quote(container.name)}",
        name=container.name,
        job="sweep-container",
    )
    if result is not None and not result.ok:
        # Usually "no such container", which is the expected case and costs
        # nothing. It can also be "removal already in progress", and then the
        # launch below fails 125 on the name — so the reason is on record.
        logger.debug(
            "pre-launch removal of container %s on %s exited %d: %s",
            container.name,
            provider.address,
            result.exit_code,
            result.log.strip()[-500:],
        )


def stop_remote_container(
    provider: HostProvider, container: RemoteContainer | None
) -> None:
    """Stop and remove the container a session that did not survive left running.

    Best effort, and loud only in the log.
    """
    if container is None:
        return
    command = f"{shlex.quote(container.runtime)} rm -f {shlex.quote(container.name)}"
    if container.cidfile is not None:
        command += f"; rm -f {shlex.quote(container.cidfile)}"
    result = _remove_on_instance(
        provider, command=command, name=container.name, job="stop-container"
    )
    if result is None:
        return
    if not result.ok:
        # Ordinary, and not a problem: a container that had already exited was
        # removed by its own ``--rm``, and a removal of a name the daemon no
        # longer knows exits non-zero.
        logger.debug(
            "nothing to stop for container %s on %s: %s",
            container.name,
            provider.address,
            result.log.strip()[-500:],
        )


def clear_finished_run(
    provider: HostProvider, container: RemoteContainer | None, *, site: RemoteSite
) -> None:
    """Leave nothing of a finished placed run on the instance.

    The last step of a placement whose artifact is already on this machine.
    Runs under the placement's claim. Best effort, and loud only in the log.
    """
    paths = [site.checkout, site.artifact]
    steps = []
    if container is not None:
        steps.append(f"{_container_removal(container)} >/dev/null 2>&1")
        steps.append(_disarm_reaper(_reaper_unit(container)))
        if container.cidfile is not None:
            paths.append(container.cidfile)
    # The step's own status: a timer still armed, or a path still there, is a
    # failure worth naming rather than a clean exit of the last ``rm``.
    # The files go whatever the timer says; the timer is asked last.
    verdict = "rm -rf -- " + " ".join(shlex.quote(path) for path in paths)
    if container is not None:
        verdict += f" && ! systemctl is-active --quiet {_reaper_unit(container)}.timer"
    command = "; ".join([*steps, verdict])
    try:
        result = provider.run(
            Job(
                name="clear-finished-run",
                command=command,
                timeout_seconds=CONTAINER_STOP_TIMEOUT,
            )
        )
    except HostError as exc:
        logger.warning(
            "could not clear the finished run off instance %s; the next ship "
            "clears its checkout: %s",
            provider.address,
            exc,
        )
        return
    if not result.ok:
        logger.warning(
            "clearing the finished run off instance %s exited %d, so its reaper "
            "timer or its checkout may still be there until the next ship: %s",
            provider.address,
            result.exit_code,
            result.log.strip()[-500:],
        )


class _SessionStderr:
    """The session's stderr, drained on a thread and kept as a bounded tail.

    The pipe must be READ.
    """

    def __init__(self) -> None:
        self._lines: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def drain(self, stream: IO[str] | None) -> None:
        """Start pulling lines off *stream* (``None``: nothing to drain)."""
        if stream is None:
            return
        self._thread = threading.Thread(
            target=self._pump, args=(stream,), name="kew-remote-stderr", daemon=True
        )
        self._thread.start()

    def settle(self, timeout: float = STDERR_SETTLE_SECONDS) -> None:
        """Wait, bounded, for the drain to reach EOF before its tail is read."""
        if self._thread is not None:
            self._thread.join(timeout)

    @property
    def tail(self) -> str:
        """The last lines the session wrote to stderr, as one block of text."""
        with self._lock:
            return "".join(self._lines).strip()

    def _pump(self, stream: IO[str]) -> None:
        try:
            for line in stream:
                with self._lock:
                    self._lines.append(line)
        except _DEAD_PIPE:
            logger.debug("remote session stderr drain ended early", exc_info=True)


def _tail(stderr: _SessionStderr) -> str:
    """The session's stderr tail, as anything that reports it may hold it.

    Redaction runs BEFORE the truncation, because a tail cut mid-secret is
    still a secret.
    """
    return redact_credentials(stderr.tail)[-STDERR_TAIL_CHARS:]


def _because(tail: str) -> str:
    """*tail* as a trailing clause, when the session wrote to stderr at all."""
    return f": {tail}" if tail else ""


def _ssh_session(provider: HostProvider, command: str) -> subprocess.Popen[str]:
    """One ssh session to the instance whose stdout this process reads live."""
    if not isinstance(provider, GcpProvider):
        raise RemoteDispatchError(
            f"host {provider.name!r} cannot stream a remote container: remote "
            'dispatch needs a provider that addresses a machine ("gcp")'
        )
    return subprocess_utils.popen(
        provider.ssh_argv(marker_command(command)),
        env=remote_session_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def _write_handoff(session: subprocess.Popen[str], handoff: str) -> None:
    """Write the handoff lines to the session's stdin, then close it.

    Closed either way, including when there is nothing to hand off. A broken
    pipe is swallowed on purpose: it means the session had already gone away.
    """
    stdin = session.stdin
    if stdin is None:
        return
    try:
        if handoff:
            stdin.write(handoff)
            stdin.flush()
    except _DEAD_PIPE:
        logger.debug("ssh session closed before the handoff completed")
    finally:
        with contextlib.suppress(*_DEAD_PIPE):
            stdin.close()


@contextlib.contextmanager
def _ceiling(
    session: subprocess.Popen[str], *, timeout: float | None
) -> Iterator[Callable[[], bool]]:
    """End *session* if it outlives *timeout*; yield whether that happened.

    ``None`` leaves the session unbounded. What it ends is the session's whole
    process GROUP — the pid alone is not the session.
    """
    if timeout is None:
        yield lambda: False
        return
    expired = threading.Event()

    def end_it() -> None:
        expired.set()
        _end_session_group(session)

    timer = threading.Timer(timeout, end_it)
    timer.daemon = True
    timer.start()
    try:
        yield expired.is_set
    finally:
        timer.cancel()


def _marker_exit(line: str) -> int | None:
    """The exit code *line* carries, or ``None`` when it is not the marker."""
    found = _MARKER_LINE.match(line.strip())
    return None if found is None else int(found.group(1))


@dataclass
class _RelayedSession:
    """What one relayed ssh session produced."""

    lines: list[str] = field(default_factory=list)
    exit_code: int | None = None
    handoff_failed: bool = False


def _read_relayed(
    session: subprocess.Popen[str], on_line: Callable[[str], None] | None
) -> _RelayedSession:
    """Read the session's stdout, relaying every line that is not the marker."""
    relayed = _RelayedSession()
    if session.stdout is None:
        return relayed
    for line in session.stdout:
        code = _marker_exit(line)
        if code is not None:
            relayed.exit_code = code
            continue
        if line.strip() == HANDOFF_FAILURE_MARKER and not relayed.lines:
            # kew's own prelude, before any container was launched.
            relayed.handoff_failed = True
            continue
        if not line.strip():
            # The host contract's wrapper prints a newline ahead of the
            # marker, and a JSON event stream has no meaningful empty line.
            continue
        relayed.lines.append(line)
        if on_line is not None:
            on_line(line)
    return relayed


@dataclass(frozen=True)
class RelayedOutcome:
    """What one relayed session produced: its outcome and its explanation.

    The stderr tail: already redacted and bounded, so a caller may put it
    straight in a message.
    """

    #: What the exit marker carried: the remote step's own status.
    exit_code: int

    #: Every line the session relayed on stdout, the marker excluded.
    lines: tuple[str, ...]

    #: The tail of what it wrote to stderr, or ``""`` if it wrote none.
    stderr: str = ""

    @property
    def ok(self) -> bool:
        """True iff the remote step exited zero."""
        return self.exit_code == 0


def relay_remote_session(
    provider: HostProvider,
    command: str,
    *,
    handoff: str = "",
    timeout: float | None = None,
    on_line: Callable[[str], None] | None = None,
) -> RelayedOutcome:
    """Run *command* on the instance, relaying its stdout as it arrives.

    Returns the session's :class:`RelayedOutcome` — its exit code, every
    relayed line, and the tail of what it wrote to stderr. A session that ends
    without the marker is an :class:`RemoteRunInterrupted`.
    """
    session = _ssh_session(provider, command)
    stderr = _SessionStderr()
    try:
        stderr.drain(session.stderr)
        with _ceiling(session, timeout=timeout) as expired:
            _write_handoff(session, handoff)
            relayed = _read_relayed(session, on_line)
            status = session.wait()
        stderr.settle()
        tail = _tail(stderr)
        if expired():
            raise HostTimeout(
                f"a remote container on {provider.address} outran its "
                f"{timeout}s ceiling, so it has no exit code{_because(tail)}"
            )
    finally:
        _close_session(session)
    if relayed.handoff_failed:
        raise RemoteRunInterrupted(
            f"the session to {provider.address} ended before the prompt and "
            f"credential handoff completed, so the container never "
            f"started{_because(tail)}",
            relayed=relayed.lines,
        )
    if relayed.exit_code is None:
        raise RemoteRunInterrupted(
            f"the session to {provider.address} ended with no exit marker after "
            f"{len(relayed.lines)} relayed event line(s) (ssh exit {status}), so "
            f"the run was interrupted and is NOT a success{_because(tail)}",
            relayed=relayed.lines,
        )
    return RelayedOutcome(
        exit_code=relayed.exit_code, lines=tuple(relayed.lines), stderr=tail
    )


def _end_session_group(session: subprocess.Popen[str]) -> None:
    """Kill the session's whole process group, not just the pid kew holds.

    Best effort.
    """
    with contextlib.suppress(OSError):
        os.killpg(os.getpgid(session.pid), signal.SIGKILL)
    with contextlib.suppress(*_DEAD_PIPE):
        session.kill()


def _close_session(session: subprocess.Popen[str]) -> None:
    """End a session still running, then close its pipes."""
    if session.poll() is None:
        _end_session_group(session)
    for stream in (session.stdout, session.stderr, session.stdin):
        if stream is not None:
            with contextlib.suppress(*_DEAD_PIPE):
                stream.close()


def extract_artifact_on_host(
    provider: HostProvider,
    *,
    config: DispatchConfig,
    site: RemoteSite,
    image: str,
    slug: str,
    base_sha: str,
) -> None:
    """Extract the finished checkout ON the instance, with the image's producer."""
    from kew.sandbox import build_extract_argv

    argv = host_side_paths_relocated(
        build_extract_argv(
            runtime=config.sandbox.runtime,
            image=image,
            checkout_dir=Path(site.checkout),
            artifact_dir=Path(site.artifact),
            slug=slug,
            base_sha=base_sha,
            uid=site.uid,
            gid=site.gid,
        ),
        site=site,
    )
    quoted = " ".join(shlex.quote(word) for word in argv)
    artifact = shlex.quote(site.artifact)
    result = provider.run(
        Job(
            name="extract-artifact",
            command=f"rm -rf {artifact} && mkdir -m 700 {artifact} && {quoted}",
            timeout_seconds=EXTRACT_TIMEOUT,
        )
    )
    if not result.ok:
        raise RemoteDispatchError(
            f"the work on instance {provider.address} could not be extracted "
            f"(exit {result.exit_code}): {result.log.strip()[-2000:]}"
        )


def _artifact_fetch_command(site: RemoteSite) -> str:
    """The remote command that writes the artifact directory as base64 bytes."""
    pipeline = f"set -o pipefail; tar -C {shlex.quote(site.artifact)} -cf - . | base64"
    return f"bash -c {shlex.quote(pipeline)}"


def fetch_artifact(
    provider: HostProvider, *, site: RemoteSite, destination: Path
) -> Path:
    """Bring the instance's artifact directory back as data, and unpack it.

    Unpacked with tar's ``data`` filter, so a member naming an absolute path, a
    link out of the directory or a device is refused before
    :func:`kew.publication_artifact.read_artifact` ever reads it — the
    artifact is data from another machine, and this is the boundary.
    """
    outcome = relay_remote_session(
        provider,
        _artifact_fetch_command(site),
        timeout=FETCH_TIMEOUT,
    )
    if not outcome.ok:
        raise RemoteDispatchError(
            f"cannot read the artifact back from instance {provider.address} "
            f"(exit {outcome.exit_code}){_because(outcome.stderr)}"
        )
    try:
        payload = base64.b64decode(
            "".join(line.strip() for line in outcome.lines), validate=True
        )
    except (binascii.Error, ValueError) as exc:
        raise RemoteDispatchError(
            f"instance {provider.address} returned an artifact kew cannot decode: {exc}"
        ) from exc
    if destination.exists() and any(destination.iterdir()):
        # The producer's own rule, kept on this side of the wire: a directory
        # that already has content would leave blobs the new manifest does not
        # reference, and a re-run that mixed two artifacts is unreadable.
        raise RemoteDispatchError(
            f"refusing to unpack an artifact into {destination}: it already "
            "has content, so the two would be mixed"
        )
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.chmod(0o700)
    archive = destination.parent / f"{destination.name}.tar"
    archive.write_bytes(payload)
    try:
        with tarfile.open(archive) as bundle:
            bundle.extractall(destination, filter="data")  # nosec B202 — data filter
    except (tarfile.TarError, OSError) as exc:
        raise RemoteDispatchError(
            f"the artifact returned by instance {provider.address} could not be "
            f"unpacked: {exc}"
        ) from exc
    finally:
        archive.unlink(missing_ok=True)
    return destination


def record_remote_launch(
    store: AuditLedger,
    launch: RemoteLaunch,
    *,
    run_id: str,
    issue_num: int | None = None,
    item_id: str | None = None,
    repo: str | None = None,
    now: datetime | None = None,
) -> int | None:
    """Append the launch audit event for a run placed on a remote host.

    A new attested fact rides in the ``payload`` dict, never as a column or a
    hash preimage slot.
    """
    moment = now or datetime.now(UTC)
    return store.append_audit_event(
        timestamp=moment.isoformat(),
        event=REMOTE_LAUNCH_EVENT,
        run_id=run_id,
        issue_num=issue_num,
        item_id=item_id,
        repo=repo,
        actor_type="host",
        actor_id=launch.instance,
        payload=launch.audit_payload(),
    )


def _release(
    provider: HostProvider,
    *,
    store: Any = None,
    run_id: str | None = None,
    config: DispatchConfig | None = None,
) -> str:
    """Release the host, returning a failure rather than raising over the run.

    The failure is RETURNED — empty when the stop was armed or rightly skipped.
    A release ARMS the instance's idle stop, so it is skipped entirely while the
    ledger still shows another run on that instance. Without a *store* the
    question cannot be asked and the stop is armed. With a *config* the question
    is also age-bounded, so a run killed on the instance cannot pin it up for good.
    """
    if store is not None and instance_is_occupied(
        store,
        instance=provider.address,
        host=provider.name,
        exclude_run_id=run_id,
        abandoned_after=(None if config is None else abandoned_after_seconds(config)),
    ):
        logger.info(
            "not arming the idle stop on host %s: another run is still in "
            "flight on that instance",
            provider.address,
        )
        # The stop is that run's to arm, but this run's lease on the instance
        # would refuse it the host until this run's deadline.
        try:
            provider.drop_hold()
        except HostError as exc:
            logger.warning("could not drop the hold on %s: %s", provider.address, exc)
        return ""
    try:
        provider.release()
    except HostError as exc:
        logger.error("could not release host %s: %s", provider.address, exc)
        return (
            f"could not arm the idle stop on {provider.name} instance "
            f"{provider.address}; it may keep running and billing: "
            f"{exception_text(exc)}"
        )
    return ""


def _refused_launch(outcome: RelayedOutcome) -> str | None:
    """What the runtime's exit says, when it says no container ever ran.

    Narrowed to a session that relayed NOTHING, which a refused launch always
    is.
    """
    from kew.sandbox import container_client_failure

    if outcome.lines:
        return None
    return container_client_failure(
        subprocess.CompletedProcess([], outcome.exit_code, "", outcome.stderr)
    )


def _relay_placed_agent(
    provider: HostProvider,
    argv: Sequence[str],
    *,
    site: RemoteSite,
    prompt: str,
    credentials: Sequence[ModelCredential],
    timeout_seconds: float | None,
    on_line: Callable[[str], None] | None,
    withheld: Sequence[str] = (),
) -> RelayedOutcome:
    """Relay the agent container's stream, and stop it if the session does not."""
    container = launched_container(argv, site=site)
    sweep_remote_container(provider, container)
    # After the sweep, never before it: the sweep is a job, and a job re-takes
    # the lease for its own short ceiling.
    provider.hold(remote_deadline(timeout_seconds))
    try:
        outcome = relay_remote_session(
            provider,
            remote_agent_command(
                argv,
                site=site,
                credentials=credentials,
                deadline_seconds=remote_deadline(timeout_seconds),
                withheld=withheld,
            ),
            handoff=remote_agent_handoff(prompt, credentials),
            timeout=timeout_seconds,
            on_line=on_line,
        )
    except BaseException:
        # Every escape, not only the ceiling and the interruption: an exception
        # raised while the container is still running has to end it here too.
        stop_remote_container(provider, container)
        raise
    refused = _refused_launch(outcome)
    if refused is not None:
        # No container to stop: the daemon never made one.
        raise RemoteDispatchError(
            f"the daemon on instance {provider.address} refused the agent "
            f"container ({refused}), so no agent ran and the placement reached "
            f"no verdict{_because(outcome.stderr)}"
        )
    return outcome


def refuse_unpackaged_image(runner: str, image: str) -> None:
    """Refuse a placement whose image is not the tag kew's packaged inputs pin."""
    from kew.sandbox import _expected_packaged_image_pin, packaged_agent_image_context

    try:
        expected = _expected_packaged_image_pin(packaged_agent_image_context(), runner)
    except (ValueError, OSError) as exc:
        raise RemoteDispatchError(
            f"cannot place {runner} on a host: kew's packaged image inputs "
            f"could not be read: {exc}"
        ) from exc
    if image != expected:
        raise RemoteDispatchError(
            f"cannot place {runner} on a host with image {image!r}: only kew's "
            f"packaged image ({expected}) runs there, because the entrypoint a "
            "placed container starts is read from kew's packaged inputs, not "
            "from the image"
        )


def _image_entrypoint(runner: str) -> tuple[str, ...]:
    """The entrypoint *runner*'s packaged image runs, or a refused placement."""
    from kew.sandbox import packaged_image_entrypoint

    try:
        return packaged_image_entrypoint(runner)
    except (ValueError, OSError) as exc:
        raise RemoteDispatchError(
            f"cannot hand a credential to a placed {runner} container: {exc}"
        ) from exc


def _attest_launch(
    attest: Callable[[RemoteLaunch], None] | None, launch: RemoteLaunch
) -> None:
    """Hand the resolved launch to the caller's attestation, if it has one."""
    if attest is not None:
        attest(launch)


def _run_placed_agent(
    provider: HostProvider,
    *,
    config: DispatchConfig,
    bundle: Path,
    image: str,
    runner: str,
    slug: str,
    model: str,
    base_sha: str,
    transport: Any,
    prompt: str,
    credentials: Sequence[ModelCredential],
    destination: Path,
    timeout_seconds: float | None,
    on_line: Callable[[str], None] | None,
    attest_launch: Callable[[RemoteLaunch], None] | None = None,
) -> RemoteDispatchResult:
    """One placement, from a brought-up instance to an artifact on this machine."""
    from kew.dispatch_sandbox import build_agent_container_argv
    from kew.runners import get_runner

    provider.ensure_up()
    refuse_instance_identity(provider)
    provider.ship(bundle)
    site = read_remote_site(provider)
    handed_over = [credential.name for credential in credentials]
    # The container imports exactly the names this launch handed over, which
    # are exactly the names the launch audit records — never one the VM's own
    # login environment would have supplied.
    argv = placed_environment_argv(
        build_agent_container_argv(
            config,
            image=image,
            runner=runner,
            checkout_dir=Path(site.checkout),
            slug=slug,
            model=model,
            inference_transport=transport,
        ),
        handed_over=handed_over,
    )
    # The credential goes to the container's stdin, never ``--env``: the
    # daemon writes an ``--env`` value into the container's config on the
    # instance's disk.
    argv = credential_stdin_argv(
        argv,
        image=image,
        command=get_runner(runner).container_args(config=config, model=model),
        handed_over=handed_over,
        entrypoint=_image_entrypoint(runner) if handed_over else (),
    )
    # Both prerequisites first, and the network before the image: the network
    # is the instance's own and kew cannot make it, so a gap there is refused
    # before a build that may take an hour is paid for.
    probed = ensure_agent_network(provider, argv=argv, runtime=config.sandbox.runtime)
    admit_instance_egress(
        provider,
        config=config,
        runner=runner,
        handed_over=handed_over,
        probed=probed,
    )
    remote_image = ensure_agent_image(
        provider, image=image, runner=runner, runtime=config.sandbox.runtime
    )
    launch = RemoteLaunch(
        host=provider.name,
        instance=provider.address,
        image=image,
        runner=runner,
        credential_names=tuple(handed_over),
        image_built=remote_image.built,
        image_id=remote_image.image_id,
    )
    # Here and nowhere else: every fact about where this agent runs — the
    # instance, the credential names and the immutable bytes of its image — is
    # resolved, and nothing has been launched yet.
    _attest_launch(attest_launch, launch)
    outcome = _relay_placed_agent(
        provider,
        argv,
        site=site,
        prompt=prompt,
        credentials=credentials,
        timeout_seconds=timeout_seconds,
        on_line=on_line,
        withheld=withheld_names(runner, handed_over),
    )
    extract_artifact_on_host(
        provider, config=config, site=site, image=image, slug=slug, base_sha=base_sha
    )
    artifact_dir = fetch_artifact(provider, site=site, destination=destination)
    clear_finished_run(provider, launched_container(argv, site=site), site=site)
    return RemoteDispatchResult(
        launch=launch,
        exit_code=outcome.exit_code,
        relayed=outcome.lines,
        artifact_dir=artifact_dir,
        stderr=outcome.stderr,
    )


def place_dispatch_on_host(
    provider: HostProvider,
    *,
    config: DispatchConfig,
    checkout_dir: Path,
    workspace: Path,
    image: str,
    runner: str,
    slug: str,
    model: str,
    base_sha: str,
    run_kind: str,
    transport: Any = None,
    credentials: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    on_line: Callable[[str], None] | None = None,
    store: Any = None,
    run_id: str | None = None,
    attest_launch: Callable[[RemoteLaunch], None] | None = None,
) -> RemoteDispatchResult:
    """Run one agent container on *provider* and bring its work back as data.

    *checkout_dir* is only ever READ. *run_kind* is required and has no
    default: nothing but a ``dispatch`` run may carry the runner's model
    credential to a host.

    Credentials are permitted and the prompt handoff is read BEFORE the
    instance is touched, so a :class:`CredentialVariableRefused` reaches the
    caller as itself rather than as an interruption.

    *store* and *run_id* are the fleet ledger and this run's id. Given both,
    this placement RECORDS itself on the ledger. Omitted, nothing is recorded.
    Given both but with no row to write, the placement raises
    :class:`~kew.fleet_placement.PlacementNotRecorded` before the instance is
    touched. Given a *store*, a takeover of a dead holder's lease on the
    instance goes on its audit trail before anything ships; without one, a
    provider that can take a lease over is refused before the instance is
    touched.

    *attest_launch* is called with the resolved :class:`RemoteLaunch` once the
    instance holds the image and before any container is launched. Raising from
    it refuses the placement before the agent runs.
    """
    refuse_unpackaged_image(runner, image)
    permitted = permit_model_credentials(
        credentials or {}, runner=runner, run_kind=run_kind
    )
    prompt = read_prompt_handoff(Path(checkout_dir))
    bundle = bundle_checkout(Path(checkout_dir), Path(workspace), base_sha=base_sha)
    if store is not None and run_id:
        # Before the claim, not after it: a run queued behind another holder is
        # already attached to this instance, and the holder's release must see
        # it.
        record_placement(
            store, run_id=run_id, host=provider.name, instance=provider.address
        )
    # A dead holder's lease is taken over only with the takeover on the
    # dispatch ledger's audit trail before anything ships.
    from kew.host_takeovers import record_lapsed_leases

    record_lapsed_leases(store, [provider], config=config)
    try:
        with provider.claim():
            release_error = ""
            try:
                placed = _run_placed_agent(
                    provider,
                    config=config,
                    bundle=bundle,
                    image=image,
                    runner=runner,
                    slug=slug,
                    model=model,
                    base_sha=base_sha,
                    transport=transport,
                    prompt=prompt,
                    credentials=permitted,
                    destination=Path(workspace) / REMOTE_ARTIFACT_DIR,
                    timeout_seconds=timeout_seconds,
                    on_line=on_line,
                    attest_launch=attest_launch,
                )
            finally:
                release_error = _release(
                    provider, store=store, run_id=run_id, config=config
                )
            return replace(placed, release_error=release_error)
    except (RemoteDispatchError, HostTimeout, CredentialVariableRefused):
        # Only the provider's own failures (an instance kew could not bring up,
        # reach or ship to) become interruptions here.
        raise
    except HostError as exc:
        raise RemoteRunInterrupted(
            f"the run placed on {provider.name} instance {provider.address} was "
            f"interrupted and reached no outcome: {exc}"
        ) from exc
