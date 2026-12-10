"""``gcp`` — the drive's remote-verify scripts, as a host provider.

``gcloud`` is an optional external tool like ``docker`` and
``gh``: probed at use, reported by ``kew doctor``, never a Python dependency.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from math import ceil
from pathlib import Path
from typing import NamedTuple, NoReturn

from kew import subprocess_utils
from kew.config import GcpHostConfig
from kew.credential_surface import is_opaque_credential_key
from kew.hosts.environment import (
    credential_shape,
    refuse_credentials,
    remote_path_prefix,
)
from kew.hosts.errors import (
    HostBusy,
    HostConnectionLost,
    HostError,
    HostInterrupted,
    HostJobDeadlineExceeded,
    HostTimeout,
)
from kew.hosts.provider import HostProvider, Job, PendingTakeover, TakeoverLedger
from kew.hosts.provisioning import PIN_FILE, pin_path
from kew.process_groups import LINUX_BOOT_ID, normalized_boot_id, read_raw_boot_id

logger = logging.getLogger(__name__)

#: Where the bundle and its checkout live, relative to the SSH login's home.
REMOTE_WORKSPACE = "kew-host"
REMOTE_CHECKOUT = f"{REMOTE_WORKSPACE}/checkout"

#: Where the shipped bundle waits for its clone: a directory of this login's
#: own on the instance's tmpfs, never its disk.
_REMOTE_BUNDLE_DIR = "/dev/shm/kew-host"  # nosec B108 - instance tmpfs, by design
_REMOTE_BUNDLE = f"{_REMOTE_BUNDLE_DIR}/repo.bundle"

_LEGACY_REMOTE_BUNDLE = f"{REMOTE_WORKSPACE}/repo.bundle"

#: ``rm -rf`` of a
#: directory another login owns in the sticky ``/dev/shm`` fails, and so does
#: the step, rather than copying into a directory someone else controls.
_PREPARE_SHIP = (
    f"rm -rf {REMOTE_CHECKOUT} {_LEGACY_REMOTE_BUNDLE} {_REMOTE_BUNDLE_DIR} && "
    f"mkdir -p {REMOTE_WORKSPACE} && mkdir -m 700 {_REMOTE_BUNDLE_DIR}"
)

#: Bundle refs under this prefix name a shallow boundary, not a branch: a
#: commit whose parents were deliberately left out of the bundle.
SHALLOW_REF_PREFIX = "refs/kew/shallow/"


#: ``git`` as the instance runs it on its host: an emptied environment, no
#: system or global config, the LFS driver emptied and no hooks.
_INERT_GIT = (
    'env -i PATH="$PATH" HOME="$HOME" '
    "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_LFS_SKIP_SMUDGE=1 "
    "git -c filter.lfs.process= -c filter.lfs.smudge= -c filter.lfs.required=false "
    "-c core.hooksPath=/dev/null"
)


def clone_command(bundle: str = _REMOTE_BUNDLE) -> str:
    """The remote step that clones the shipped bundle, then deletes it.

    *bundle* is the instance's path; a test names another one rather than
    writing into this machine's ``/dev/shm``.
    """
    checkout = REMOTE_CHECKOUT
    prefix = SHALLOW_REF_PREFIX.replace("/", "\\/")
    return (
        f"trap 'rm -f {bundle}' EXIT; "
        f"{_INERT_GIT} clone --quiet {bundle} {checkout} && "
        f"boundaries=$({_INERT_GIT} bundle list-heads {bundle} | "
        f"sed -n 's/ {prefix}.*$//p') && "
        f'{{ [ -z "$boundaries" ] || '
        f"printf '%s\\n' $boundaries > {checkout}/.git/shallow; }}"
    )


#: Where a provisioning recipe is copied before it is run. A host holds code
#: and recipes, never a credential.
_REMOTE_RECIPE = f"{REMOTE_WORKSPACE}/provision.sh"

#: Where the recipe's tool pins are copied: beside the recipe, under the name
#: the recipe looks for next to itself (:func:`kew.hosts.provisioning.pin_path`).
_REMOTE_PIN = f"{REMOTE_WORKSPACE}/{PIN_FILE}"

#: Statuses an instance passes through on its way down. Starting one is
#: refused by the API, so ``ensure_up()`` waits them out.
STOPPING_STATUSES = frozenset({"STOPPING", "SUSPENDING"})

#: Statuses ``instances start`` is the right verb from.
STOPPED_STATUSES = frozenset({"TERMINATED", "STOPPED"})

#: Statuses ``instances resume`` is the right verb from. GCE refuses
#: ``instances start`` on a suspended instance, and ``SUSPENDING`` is waited
#: out into this, so the verb is chosen from the status rather than fixed.
SUSPENDED_STATUSES = frozenset({"SUSPENDED"})

#: Every status the instance can be brought up from, by one verb or the other.
STARTABLE_STATUSES = STOPPED_STATUSES | SUSPENDED_STATUSES

_RUNNING = "RUNNING"
EXIT_MARKER = "KEW_HOST_EXIT"
_EXIT_PATTERN = re.compile(rf"^{EXIT_MARKER}=(-?\d+)$", re.MULTILINE)

#: ``systemd`` records a scheduled shutdown here; its absence is the proof
#: ``shutdown -c`` actually cancelled one.
_SHUTDOWN_SENTINEL = "/run/systemd/shutdown/scheduled"

#: The transient ``systemd`` timer the host's idle stop rides on. One named
#: unit so the next job has one thing to cancel rather than a deadline to
#: guess at, and — the point of it — a timer closes no logins while it waits.
IDLE_STOP_UNIT = "kew-idle-stop"

#: The instance's own record of which kew process holds it, and until when.
#: On ``/run`` so a reboot, which ends every job, also clears it.
LEASE_FILE = "/run/kew-host.lease"

#: Serialises the lease's read-then-write on the instance.
_LEASE_LOCK = "/run/kew-host.lease.lock"

#: The last takeover of the instance's lease: its id, the dead holder and the
#: process that took over, written with the lease it gave.
TAKEOVER_FILE = "/run/kew-host.lease.takeover"

#: Takeover ids a later hold settled as not confirmed, one per line.
#: On ``/run``, like the marker it fences.
TAKEOVER_FENCE_FILE = "/run/kew-host.lease.fenced"

#: The lease commands' one answer for "another kew process holds this
#: instance". Not 1 (a command that failed) and not 255 (ssh itself).
LEASE_HELD_EXIT = 3

#: A job's answer for "this job's session could not be recorded, so it never
#: started". So is a job whose lease a stop removed before the job took the
#: lease lock.
JOB_UNRECORDED_EXIT = 4

#: A release's answer for "the job this process ran is not proved stopped":
#: the lease and its backstop are kept, so the next ship cannot
#: delete the checkout under a job that outlived its ssh session.
JOB_SURVIVES_EXIT = 5

#: A takeover's answer for "the lease no longer names the holder this process
#: saw lapse": it expired, was released or was taken between the hold
#: that read it and the takeover.
LEASE_CHANGED_EXIT = 6

#: A takeover's answer for "a later hold already settled this takeover as not
#: confirmed": its id is in :data:`TAKEOVER_FENCE_FILE`, so nothing is
#: stopped, written or marked.
TAKEOVER_FENCED_EXIT = 7

#: How many times a hold reads the lease again after a takeover found it
#: changed (:data:`LEASE_CHANGED_EXIT`) before it gives up.
_LEASE_CHANGED_RETRIES = 3

#: A takeover's answers that take nothing and send the hold to read the lease
#: again: it changed, or another hold fenced this takeover off.
_READ_AGAIN_EXITS = (LEASE_CHANGED_EXIT, TAKEOVER_FENCED_EXIT)

#: The instance's own backstop for a held lease: a power-off armed on the
#: instance when a job takes the host, for the lease's deadline plus the idle
#: grace.
DEADLINE_STOP_UNIT = "kew-host-deadline"

#: Slack past a job's own ceiling before its lease lapses, so the operator's
#: kill — which keeps the verdict — always gets there first.
_LEASE_GRACE_SECONDS = 300.0

#: What ``systemctl is-active`` *says* about a timer that will not fire. An
#: answer this list does not contain, the empty answer included, is read as a
#: stop still armed.
_DISARMED_STATES = ("inactive", "failed", "dead", "unknown")

#: Disarm both stops kew can find and prove neither is left: the timer this
#: host's own ``release()`` arms, and a ``shutdown -h`` armed by an operator's
#: hand.
_CANCEL_SHUTDOWN = (
    f"sudo systemctl stop {IDLE_STOP_UNIT}.timer >/dev/null 2>&1 || true; "
    "sudo shutdown -c >/dev/null 2>&1 || true; "
    f"test -e {_SHUTDOWN_SENTINEL} && exit 1; "
    f"state=$(systemctl is-active {IDLE_STOP_UNIT}.timer 2>/dev/null); "
    f'case "$state" in {"|".join(_DISARMED_STATES)}) exit 0 ;; *) exit 1 ;; esac'
)

#: pam refuses every unprivileged login once ``shutdown`` has written
#: ``/run/nologin``, which it does five minutes before the stop fires.
_NOLOGIN_PATTERN = re.compile(
    r"system is going down|not permitted to log ?in|/run/nologin",
    re.IGNORECASE,
)

#: ``ssh``'s own failure status, as ``gcloud compute ssh`` passes it back. The
#: cancel command exits 0 or 1 and nothing else, so a 255 is the connection
#: failing and not a sentinel still present.
_SSH_FAILURE = 255

_POLL_SECONDS = 5.0
_POLL_ATTEMPTS = 60
_GCLOUD_TIMEOUT = 300.0

#: How often the local ssh probes a silent peer, and how many probes go
#: unanswered before it gives up: a dead connection is detected in about a
#: minute.
_KEEPALIVE_INTERVAL = 15
_KEEPALIVE_COUNT = 4

#: The keepalive options as ``gcloud compute ssh`` takes them: ``--ssh-flag``
#: is forwarded verbatim to ``ssh``. One tuple so no session can be opened with
#: half of them.
SSH_KEEPALIVE_FLAGS = (
    f"--ssh-flag=-oServerAliveInterval={_KEEPALIVE_INTERVAL}",
    f"--ssh-flag=-oServerAliveCountMax={_KEEPALIVE_COUNT}",
)

#: The same options for ``gcloud compute scp``, which spells its passthrough
#: ``--scp-flag`` and REFUSES ``--ssh-flag`` outright.
SCP_KEEPALIVE_FLAGS = tuple(
    flag.replace("--ssh-flag=", "--scp-flag=", 1) for flag in SSH_KEEPALIVE_FLAGS
)

#: What no session to an instance may carry back with it. An operator's
#: own ``~/.ssh/config`` can say ``ForwardAgent yes``, ``SendEnv GH_*`` or
#: ``SetEnv``, and a VM holding a live agent socket can use every key in it.
SSH_CONFIG_FILE = os.devnull

_SSH_BOUNDARY_OPTIONS = (
    f"-F{SSH_CONFIG_FILE}",
    "-oForwardAgent=no",
    "-oForwardX11=no",
    "-oClearAllForwardings=yes",
    "-oSendEnv=-*",
)

#: The boundary options as ``gcloud compute ssh`` passes them through.
SSH_BOUNDARY_FLAGS = tuple(f"--ssh-flag={option}" for option in _SSH_BOUNDARY_OPTIONS)

#: The same options in the spelling ``gcloud compute scp`` takes.
SCP_BOUNDARY_FLAGS = tuple(f"--scp-flag={option}" for option in _SSH_BOUNDARY_OPTIONS)

#: The agent's own variables: a socket the session could forward and the pid
#: that owns it.
_SSH_AGENT_ENVS = frozenset({"SSH_AUTH_SOCK", "SSH_AGENT_PID"})


def remote_session_environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment every ``gcloud`` call to an instance runs in.

    Without the ssh agent and without any credential-shaped name: ``GH_TOKEN``,
    ``GITHUB_TOKEN``, ``LINEAR_API_KEY`` and every model key stay on this
    machine, so no ``SendEnv`` in an operator's ssh config has anything to send.

    Two classifiers, and a name either one claims is dropped:
    the host namespace rule
    (:func:`~kew.hosts.environment.credential_shape`) and kew's own credential
    word classifier (:func:`~kew.credential_surface.is_opaque_credential_key`),
    which is what catches a name like ``LC_AUTH`` — the ``LC_*`` namespace a
    stock ``SendEnv`` forwards — that no prefix rule names.

    ``CLOUDSDK_*`` is gcloud's own configuration, read here and never
    forwarded, and is exempt from both classifiers.
    """
    source = os.environ if env is None else env
    return {
        name: value
        for name, value in source.items()
        if name not in _SSH_AGENT_ENVS and not _session_credential(name)
    }


def _session_credential(name: str) -> bool:
    """Whether *name* reads as a credential to either of kew's classifiers."""
    if name.upper().startswith("CLOUDSDK_"):
        return False
    return is_opaque_credential_key(name) or credential_shape(name) is not None


#: How long a killed session is waited for before the verdict is raised without
#: it. The group has already taken a ``SIGKILL``, so this is only the kernel
#: reaping what it held.
_KILL_DRAIN_SECONDS = 10.0

_MINUTE = 60.0

#: How wide the pre-shutdown nologin window is: ``shutdown`` writes
#: ``/run/nologin`` five minutes before the stop fires. A wait that has to
#: outlast the window has to outlast *this*, and then the stop itself.
_NOLOGIN_WINDOW_SECONDS = 300.0

#: The budget for waiting out a stop no login of kew's can cancel: the whole
#: nologin window, and then the ordinary poll budget for the ``STOPPING`` ->
#: ``TERMINATED`` transition that follows it.
_STOP_BUDGET_SECONDS = _NOLOGIN_WINDOW_SECONDS + _POLL_SECONDS * _POLL_ATTEMPTS

#: How many times a bare ssh refusal is retried before it is reported as an
#: unreachable host. A just-started instance reads ``RUNNING`` before sshd
#: answers, so the first contact after a cold start is expected to fail.
_SSH_READY_ATTEMPTS = 12


_LEASE_TOKENS: dict[int, str] = {}

#: Serialises :func:`lease_token`'s get-then-create.
_LEASE_TOKENS_LOCK = threading.Lock()

#: The takeovers this process has asked an instance for and not yet settled,
#: by takeover id.
_IN_FLIGHT_TAKEOVERS: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()


@contextlib.contextmanager
def _in_flight(takeover: str) -> Iterator[None]:
    """Mark *takeover* as being asked for and settled, for as long as this is held."""
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT_TAKEOVERS.add(takeover)
    try:
        yield
    finally:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT_TAKEOVERS.discard(takeover)


def _is_in_flight(takeover: str) -> bool:
    with _IN_FLIGHT_LOCK:
        return takeover in _IN_FLIGHT_TAKEOVERS


#: How many times the takeover checks a lapsed holder's scope for a process
#: left alive after ``SIGKILL``, a fifth of a second apart, before it refuses.
_SCOPE_KILL_CHECKS = 15

#: How many times a job waits, a fifth of a second apart, for the scope it
#: asked systemd for to read active with the job's shell inside it.
_SCOPE_START_CHECKS = 25

#: How long a stop waits between the two empty container listings it needs
#: before it calls the job's containers gone: a container the daemon accepted
#: from a ``docker run`` still in flight is listed only a moment later.
_CONTAINER_SETTLE = "0.5"

#: Where the instance records which root-owned scope carries each job, one
#: ``<token> <unit> <start>`` line per job under the token of the lease it ran
#: under, and a ``<token> - <start>`` line per lease newly taken.
JOB_SESSION_FILE = "/run/kew-job.scopes"

#: The name every job scope starts with; the rest is a fresh nonce.
_SCOPE_PREFIX = "kew-job-"

_LINUX_BOOT_ID = LINUX_BOOT_ID

#: The boot ids this operator machine has leased an instance under, one per
#: line, beside its host locks.
BOOTS_FILE = "boots"

#: ``<machine>-<pid>-<boot>-<nonce>``. The machine part may itself hold ``-``,
#: so the token is read from the right.
_TOKEN_PATTERN = re.compile(
    r"^(?P<machine>.+)-(?P<pid>[0-9]+)-(?P<boot>[0-9a-f]{32})-[0-9a-f]{12}$"
)

#: ``<machine>-<pid>-<nonce>``: a token from a machine whose boot id could not
#: be read. It names no boot, so it can never be proved lapsed, but its pid can
#: still be proved live.
_BOOTLESS_TOKEN_PATTERN = re.compile(r"^(?P<machine>.+)-(?P<pid>[0-9]+)-[0-9a-f]{12}$")

#: What :func:`_lease_guard` prints for a live lease: the holder comes first.
_HELD_BY_PATTERN = re.compile(r"held by (\S+) for ")

#: What :func:`_lease_guard` prints for an expired foreign lease.
_EXPIRED_HOLDER_PATTERN = re.compile(r"expired lease held by (\S+)")

#: What :func:`hold_command` prints of :data:`TAKEOVER_FILE` before anything.
_LAST_TAKEOVER_PATTERN = re.compile(r"^last takeover (\S+) ", re.MULTILINE)


class LeaseHolder(NamedTuple):
    """Who a lease token names: the operator machine, its pid, its boot."""

    machine: str
    pid: int
    boot: str


def _machine() -> str:
    """This operator machine's name as a lease token carries it."""
    machine = re.sub(r"[^A-Za-z0-9_.-]+", "-", socket.gethostname()).strip("-")
    return machine or "operator"


def _read_boot_id() -> str:
    """This machine's raw boot id; :class:`OSError` when it will not say."""
    return read_raw_boot_id(_LINUX_BOOT_ID)


def boot_id() -> str | None:
    """This operator machine's boot id, as 32 hex digits, or ``None``.

    Linux's ``/proc/sys/kernel/random/boot_id``, macOS's
    ``kern.bootsessionuuid``.
    """
    try:
        raw = _read_boot_id()
    except OSError as exc:
        logger.warning(
            "cannot read this machine's boot id (%s): no lease it holds can "
            "be proved lapsed before its deadline",
            exc,
        )
        return None
    return normalized_boot_id(raw)


def lease_token() -> str:
    """This process's name on an instance's lease, fresh in every process.

    Keyed by pid so a forked child does not inherit its parent's claim. A
    machine whose boot id cannot be read names no boot, and its leases are
    then never judged lapsed before their deadline.
    """
    pid = os.getpid()
    with _LEASE_TOKENS_LOCK:
        token = _LEASE_TOKENS.get(pid)
        if token is None:
            boot = boot_id()
            booted = "" if boot is None else f"-{boot}"
            token = f"{_machine()}-{pid}{booted}-{uuid.uuid4().hex[:12]}"
            _LEASE_TOKENS[pid] = token
    return token


def parse_lease_token(token: str) -> LeaseHolder | None:
    """The machine, pid and boot *token* names, or ``None`` for any other shape."""
    match = _TOKEN_PATTERN.match(token)
    if match is None:
        return None
    return LeaseHolder(match["machine"], int(match["pid"]), match["boot"])


def _recorded_boots(lock_dir: Path) -> set[str]:
    """Every boot id :func:`remember_boot` recorded under *lock_dir*.

    An unreadable record is said and read as no boots: no lease is then judged
    an earlier boot's, and each holds to its deadline.
    """
    boots = lock_dir / BOOTS_FILE
    text = ""
    if boots.exists():
        try:
            text = boots.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("cannot read this machine's boot record: %s", exc)
    return {line.strip() for line in text.splitlines() if line.strip()}


def remember_boot(lock_dir: Path) -> None:
    """Record this boot as one of this machine's, before any lease names it.

    Never fatal: a boot that could not be recorded only means a lease taken
    in it can never be judged an earlier boot's, and holds to its deadline.
    """
    boot = boot_id()
    if boot is None or boot in _recorded_boots(lock_dir):
        return
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        with (lock_dir / BOOTS_FILE).open("a", encoding="ascii") as boots:
            boots.write(boot + "\n")
    except OSError as exc:
        logger.warning("cannot record this machine's boot id: %s", exc)


def _pid_running(pid: int) -> bool:
    """Whether *pid* names a process on this machine right now."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # Someone else's process, or one this machine will not say about.
        return True
    return True


def lease_lapsed(token: str, *, lock_dir: Path) -> bool:
    """Whether *token* names a holder on THIS machine that is provably gone.

    Gone means it was taken in an earlier boot of this machine — one
    :func:`remember_boot` recorded under *lock_dir* — or in this boot by a pid
    that is not running. A holder on another machine, a token with no boot in
    it, or a machine whose own boot id is unreadable proves nothing, and its
    lease holds until its deadline.
    """
    holder = parse_lease_token(token)
    if holder is None or holder.machine != _machine():
        return False
    own = boot_id()
    if own is None:
        return False
    if holder.boot != own:
        return holder.boot in _recorded_boots(lock_dir)
    return not _pid_running(holder.pid)


def _of_this_boot(token: str) -> bool:
    """Whether *token* names a process of this machine's current boot."""
    holder = parse_lease_token(token)
    if holder is None or holder.machine != _machine():
        return False
    own = boot_id()
    return own is not None and holder.boot == own


def live_holder_pid(token: str) -> int | None:
    """The pid of a process on THIS machine *token* may name, or ``None``.

    A token with no boot in it still names a pid, and a live one is taken at
    its word. So is a live pid this machine cannot tell from its own boot,
    because its boot id is unreadable.
    """
    holder = parse_lease_token(token)
    if holder is None:
        bootless = _BOOTLESS_TOKEN_PATTERN.match(token)
        if bootless is None:
            return None
        holder = LeaseHolder(bootless["machine"], int(bootless["pid"]), "")
    if holder.machine != _machine() or not _pid_running(holder.pid):
        return None
    own = boot_id()
    return holder.pid if not holder.boot or own is None or holder.boot == own else None


def _lease_guard(
    token: str, *, lapsed: str | None = None, report_expired: bool = False
) -> str:
    """Exit :data:`LEASE_HELD_EXIT`, naming the holder, while another live lease
    holds the instance; fall through when the lease is this process's,
    *lapsed*, unreadable or absent. Runs as root, under :data:`_LEASE_LOCK`.

    *lapsed* names the holder an audited takeover will stop. Its lease falls
    through too, and nobody else's does.

    *report_expired* also exits on an expired foreign lease, naming it,
    without changing the host, so :func:`hold_command` takes it over only
    through the audited takeover. Without it an expired lease falls
    through to the caller's own refusal (:func:`_refuse_another_holder`).
    """
    others = f'[ "$tok" != {shlex.quote(token)} ] '
    if lapsed is not None:
        others += f'&& [ "$tok" != {shlex.quote(lapsed)} ] '
    held = 'echo "held by $tok for $((exp - now))s more"; '
    if report_expired:
        check = (
            f'if [ -n "$tok" ] && {others}; then '
            f'if [ "$exp" -gt "$now" ]; then {held}'
            'else echo "expired lease held by $tok"; fi; '
            f"exit {LEASE_HELD_EXIT}; fi; "
        )
    else:
        check = (
            f'if [ -n "$tok" ] && {others}&& [ "$exp" -gt "$now" ]; then '
            f"{held}exit {LEASE_HELD_EXIT}; fi; "
        )
    return (
        "now=$(date +%s) || exit 1; tok=; exp=0; "
        f"if [ -r {LEASE_FILE} ]; then read -r tok exp < {LEASE_FILE}; fi; "
        'case "$exp" in ""|*[!0-9]*) exp=0 ;; esac; ' + check
    )


def _still_held_by(holder: str, *, expired: bool = False) -> str:
    """Exit :data:`LEASE_CHANGED_EXIT` unless the observed lease is unchanged.

    Runs after :func:`_lease_guard`, under :data:`_LEASE_LOCK`, so the lease a
    takeover stops a job for and replaces is the very one the operator saw
    lapse or expire.
    """
    deadline_changed = '[ "$exp" -gt "$now" ]' if expired else '[ "$exp" -le "$now" ]'
    return (
        f'if [ "$tok" != {shlex.quote(holder)} ] || {deadline_changed}; then '
        'echo "the lease changed since it was read: it names ${tok:-nobody}"; '
        f"exit {LEASE_CHANGED_EXIT}; fi; "
    )


def _stop_and_drop(
    holder: str,
    *,
    require_record: bool = True,
    refuse_exit: int = LEASE_HELD_EXIT,
    hint: str = "",
) -> str:
    """Stop *holder*'s work, then remove its lease: the one way a lease goes.

    Runs after :func:`_lease_guard`, under the same hold of the lease lock,
    and does nothing unless the lease names *holder* exactly — live or past
    its deadline alike, since a job can outrun its lease. *holder* is a shell
    word.

    Gone means proved gone: the command exits *refuse_exit*, the lease left in
    place, while any job scope reads anything but ended after ``systemctl
    kill``, or ``systemctl`` is missing, or a container started since the
    holder's recorded start is still running or created (:func:`_kill_scopes`).

    A holder no record names with a start time gives
    no start to stop containers from, so its lease is kept unless
    *require_record* is off (a process dropping its own lease that ran no
    job). *hint* ends that refusal and the others, naming the way out.
    """
    keep = f'its lease is kept until it is stopped{hint}"; exit {refuse_exit}; '
    unrecorded = (
        'if [ -z "$since" ]; then echo "no scope record with a start time '
        f"names holder $tok, so its job cannot be stopped: {keep}fi; "
        if require_record
        else ""
    )
    return (
        f'if [ "$tok" = {holder} ]; then '
        + _read_scope_record(holder)
        + unrecorded
        + _kill_scopes(keep)
        + f"rm -f {LEASE_FILE} || exit 1; fi; "
    )


def _refuse_another_holder(holder: str) -> str:
    """Exit :data:`LEASE_HELD_EXIT` while the lease names anyone but *holder*."""
    return (
        f'if [ -n "$tok" ] && [ "$tok" != {shlex.quote(holder)} ]; then '
        'echo "the lease names $tok, whose deadline has passed: it is not '
        'the holder this command drops, so it and its job are left alone"; '
        f"exit {LEASE_HELD_EXIT}; fi; "
    )


def _read_scope_record(holder: str) -> str:
    """Set ``$units`` and ``$since`` from the record lines naming *holder*.

    *holder* is a shell word. ``$units`` lists the scopes recorded under it,
    ``$since`` the earliest start time recorded with them, in epoch seconds.
    ``$ran`` is set when any line names a job of it — a unit field other than
    a lease's ``-``, well formed or not — and empty for a holder that only
    took the lease.
    """
    return (
        f"units=; since=; ran=; if [ -r {JOB_SESSION_FILE} ]; then "
        "while read -r jtok unit start; do "
        f'if [ "$jtok" = {holder} ]; then case "$unit" in -) ;; *) ran=1 ;; esac; '
        'case "$unit" in '
        f"{_SCOPE_PREFIX}*[!0-9a-f]*) ;; "
        f'{_SCOPE_PREFIX}?*) units="$units $unit" ;; esac; '
        'case "$start" in ""|*[!0-9]*) ;; *) '
        '{ [ -n "$since" ] && [ "$since" -le "$start" ]; } || since=$start ;; '
        f"esac; fi; done < {JOB_SESSION_FILE}; fi; "
    )


#: Sets ``$gone`` when ``$unit``'s scope is proved ended: it reads inactive
#: or failed, or systemd no longer has it loaded. Any other answer, or a failure
#: to answer, leaves ``$gone`` empty.
_SCOPE_GONE = (
    "gone=; st=$(systemctl show --property=LoadState --property=ActiveState "
    '"$unit.scope" 2>&1) && case "$st" in *LoadState=not-found*|'
    "*ActiveState=inactive*|*ActiveState=failed*) gone=1 ;; esac || "
    'case "$st" in *" could not be found."*|*" not loaded."*) gone=1 ;; esac; '
)


def _kill_scopes(keep: str) -> str:
    """Kill every job scope on the instance, then the job's containers.

    *keep* ends a refusal: the rest of the ``echo`` and the ``exit``.
    """
    return (
        "if ! command -v systemctl >/dev/null; then "
        f'echo "systemctl is missing, so the job of holder $tok cannot be '
        f"stopped: {keep}fi; "
        "loaded=$(systemctl list-units --all --plain --no-legend --type=scope "
        f"'{_SCOPE_PREFIX}*' 2>/dev/null) || {{ "
        f'echo "the scopes on this instance cannot be listed, so the job of '
        f"holder $tok cannot be stopped: {keep}}}; "
        'for unit in $loaded; do case "$unit" in '
        f"{_SCOPE_PREFIX}*[!0-9a-f]*.scope) ;; "
        f'{_SCOPE_PREFIX}?*.scope) units="$units ${{unit%.scope}}" ;; esac; done; '
        "for unit in $units; do n=0; while " + _SCOPE_GONE + '[ -z "$gone" ]; do '
        f'if [ "$n" -ge {_SCOPE_KILL_CHECKS} ]; then '
        'echo "the job of holder $tok (scope $unit) is still running '
        f"after SIGKILL: {keep}fi; "
        'systemctl kill --signal=KILL "$unit.scope" >/dev/null 2>&1; '
        "n=$((n + 1)); sleep 0.2; done; done; "
        + _kill_containers(keep)
        + 'echo "no process is left of holder $tok (scopes:$units)"; '
    )


def _kill_containers(keep: str) -> str:
    """Remove every live container created or started at or after ``$since``.

    An exited or dead one runs nothing and is left. A daemon that cannot list
    its containers proves nothing and refuses, and so does a listed
    container it cannot inspect, unless a second listing shows it gone: its
    start is unknown, so it may be the job's.
    """
    inspect = (
        "docker inspect --format "
        "'{{.State.Status}} {{.Created}} {{.State.StartedAt}}' \"$id\" 2>/dev/null"
    )
    return (
        'if [ -n "$ran" ] && ! command -v docker >/dev/null; then '
        'echo "the docker client is missing on this instance, so whether the '
        f"job of holder $tok left a container running is unknown: {keep}"
        'elif [ -n "$since" ] && command -v docker >/dev/null; then n=0; quiet=0; '
        'while [ "$quiet" -lt 2 ]; do '
        "ids=$(docker ps -aq --no-trunc) || { "
        'echo "the containers on this instance cannot be listed, so the job '
        f"of holder $tok cannot be stopped: {keep}}}; late=; for id in $ids; do "
        f"info=$({inspect}) || {{ listed=$(docker ps -aq --no-trunc 2>/dev/null) "
        '&& ! printf \'%s\\n\' "$listed" | grep -qx -- "$id" || { '
        'echo "container $id cannot be inspected, so whether the job of holder '
        f"$tok started it is unknown: {keep}}}; continue; }}; "
        'set -- $info; case "$1" in exited|dead) continue ;; esac; '
        'made=$(date -d "$2" +%s 2>/dev/null) || made=; '
        'began=$(date -d "$3" +%s 2>/dev/null) || began=; '
        'if [ -z "$made" ] || [ "$made" -ge "$since" ] || '
        '{ [ -n "$began" ] && [ "$began" -ge "$since" ]; }; then '
        'late="$late $id"; fi; done; '
        'if [ -z "$late" ]; then quiet=$((quiet + 1)); '
        f'if [ "$quiet" -lt 2 ]; then sleep {_CONTAINER_SETTLE}; fi; continue; fi; '
        f'quiet=0; if [ "$n" -ge {_SCOPE_KILL_CHECKS} ]; then '
        'echo "a container the job of holder $tok started is still there '
        f"after docker rm -f:$late: {keep}fi; "
        "docker rm -f $late >/dev/null 2>&1; n=$((n + 1)); sleep 0.2; done; fi; "
    )


def job_session_record(token: str) -> str:
    """Move this job's shell into a root-owned scope recorded under *token*.

    Only ``sudo`` can move a process out, and the ssh login has it: a job that
    turns it on its own scope is root on the instance, and nothing here
    contains that.

    Fatal: a job whose lease is gone, or whose scope cannot be recorded and
    started, exits :data:`JOB_UNRECORDED_EXIT` without starting, because a
    takeover of its lease would find nothing to stop and refuse
    (:func:`_stop_and_drop`).
    """
    unit = f"{_SCOPE_PREFIX}{uuid.uuid4().hex[:12]}"
    quoted = shlex.quote(token)
    contain = (
        f"tok=; if [ -r {LEASE_FILE} ]; then read -r tok exp < {LEASE_FILE}; fi; "
        f'if [ "$tok" != {quoted} ]; then '
        'echo "kew: the lease on this instance names ${tok:-nobody}, not this '
        "job's holder: it was released or taken\" >&2; exit 1; fi; "
        f"umask 022; printf '%s %s %s\\n' {quoted} {unit} "
        f'"$(date +%s)" >> {JOB_SESSION_FILE} || exit 1; '
        "busctl call --quiet org.freedesktop.systemd1 /org/freedesktop/systemd1 "
        "org.freedesktop.systemd1.Manager StartTransientUnit 'ssa(sv)a(sa(sv))' "
        f'{unit}.scope fail 2 PIDs au 1 "$1" CollectMode s inactive-or-failed 0 '
        "|| exit 1; n=0; "
        f"until systemctl is-active --quiet {unit}.scope; do "
        f'[ "$n" -ge {_SCOPE_START_CHECKS} ] && exit 1; '
        "n=$((n + 1)); sleep 0.2; done"
    )
    return (
        f"sudo -n flock {_LEASE_LOCK} sh -c {shlex.quote(contain)} kew-job $$ || "
        "{ echo 'kew: cannot contain this job in a scope recorded in "
        f"{JOB_SESSION_FILE}, so it was not started' >&2; "
        f"exit {JOB_UNRECORDED_EXIT}; }}; "
    )


def _last_takeover_id(result: subprocess.CompletedProcess[str]) -> str | None:
    """The takeover id a hold read back from :data:`TAKEOVER_FILE`, or ``None``."""
    match = _LAST_TAKEOVER_PATTERN.search(result.stdout or "")
    return None if match is None else match[1]


def _held_by(result: subprocess.CompletedProcess[str]) -> str | None:
    """The holder a refused lease command named, or ``None``."""
    match = _HELD_BY_PATTERN.search(result.stdout or "")
    return None if match is None else match[1]


def _expired_holder(result: subprocess.CompletedProcess[str]) -> str | None:
    """The expired foreign holder a lease command named, or ``None``."""
    match = _EXPIRED_HOLDER_PATTERN.search(result.stdout or "")
    return None if match is None else match[1]


def _arm_unit(unit: str, delay: str) -> str:
    """Re-arm *unit* as a power-off after *delay* and prove it is waiting."""
    return (
        f"systemctl stop {unit}.timer >/dev/null 2>&1 || true; "
        f"systemd-run --quiet --on-active={delay} --unit={unit} "
        f"systemctl poweroff && systemctl is-active --quiet {unit}.timer"
    )


def _under_lease_lock(script: str) -> str:
    """Run *script* as root with the instance's lease lock held."""
    return f"sudo flock {_LEASE_LOCK} sh -c {shlex.quote(script)}"


def _last_takeover() -> str:
    """Print the takeover :data:`TAKEOVER_FILE` records, if there is one."""
    return (
        f"if [ -r {TAKEOVER_FILE} ]; then "
        f"read -r ktk kgone kby < {TAKEOVER_FILE}; "
        'echo "last takeover $ktk of $kgone by $kby"; fi; '
    )


def _fence_takeovers(takeovers: Sequence[str]) -> str:
    """Append *takeovers* to :data:`TAKEOVER_FENCE_FILE`, so none can run later."""
    if not takeovers:
        return ""
    ids = " ".join(shlex.quote(takeover) for takeover in takeovers)
    return f"printf '%s\\n' {ids} >> {TAKEOVER_FENCE_FILE} || exit 1; "


def _refuse_fenced(takeover: str) -> str:
    """Exit :data:`TAKEOVER_FENCED_EXIT` when *takeover* was fenced off."""
    quoted = shlex.quote(takeover)
    return (
        f"if grep -qxF -e {quoted} {TAKEOVER_FENCE_FILE} 2>/dev/null; then "
        f"echo kew: takeover {quoted} was settled as not confirmed by a later "
        f"hold, so it was not taken; exit {TAKEOVER_FENCED_EXIT}; fi; "
    )


def _mark_takeover(token: str, *, lapsed: str, takeover: str | None) -> str:
    """Write :data:`TAKEOVER_FILE` for the lease just taken from *lapsed*."""
    if takeover is None:
        return ""
    return (
        f"printf '%s %s %s\\n' {shlex.quote(takeover)} {shlex.quote(lapsed)} "
        f"{shlex.quote(token)} > {TAKEOVER_FILE} || exit 1; "
    )


#: Ends a refusal to stop another holder's job: the operator's way out.
_FORCE_HINT = "; kew hosts release NAME --holder $tok --force drops it"


def hold_command(
    token: str,
    *,
    seconds: int,
    idle_minutes: int,
    lapsed: str | None = None,
    takeover: str | None = None,
    expired: bool = False,
    fence: Sequence[str] = (),
) -> str:
    """Take or extend the instance's lease for *seconds*, and arm its backstop.

    Refused with :data:`LEASE_HELD_EXIT` while another process's lease is
    live.

    A foreign holder always returns before the host changes. The operator can
    then record a pending takeover and ask again with that holder as *lapsed*.

    *lapsed* is taken over only while the lease still names it and its observed
    deadline state is unchanged, else :data:`LEASE_CHANGED_EXIT`. *expired*
    states that the first command observed its deadline passed. *takeover*
    names that takeover in :data:`TAKEOVER_FILE`, written once the job is proved
    stopped and the lease given; the last takeover recorded there is printed
    first, whatever the hold answers.

    *fence* names pending takeovers the operator is about to settle by that
    printed record: they are fenced under the same lock hold, so a command of
    theirs still in flight refuses with :data:`TAKEOVER_FENCED_EXIT` rather
    than taking the lease after the record was read.
    """
    backstop = seconds + idle_minutes * 60
    quoted = shlex.quote(token)
    stop, mark, refuse = "", "", ""
    if lapsed is not None:
        stop = _still_held_by(lapsed, expired=expired) + _stop_and_drop(
            shlex.quote(lapsed), hint=_FORCE_HINT
        )
        mark = _mark_takeover(token, lapsed=lapsed, takeover=takeover)
    if takeover is not None:
        refuse = _refuse_fenced(takeover)
    return _under_lease_lock(
        _last_takeover()
        + _fence_takeovers(fence)
        + refuse
        + _lease_guard(token, lapsed=lapsed, report_expired=True)
        + stop
        + f'if [ "$tok" != {quoted} ]; then '
        f"(umask 022; printf '%s - %s\\n' {quoted} \"$now\" >> {JOB_SESSION_FILE}) "
        "|| exit 1; fi; " + f"printf '%s %s\\n' {quoted} $((now + {seconds})) "
        f"> {LEASE_FILE} || exit 1; "
        + mark
        + _arm_unit(DEADLINE_STOP_UNIT, f"{backstop}s")
    )


def drop_command(token: str) -> str:
    """Drop this process's lease once its work is stopped, arming nothing.

    Another's lease is left alone, live or not. The work is stopped first
    (:func:`_stop_and_drop`): a placed run that lost its session may leave a
    container running in the checkout the next ship deletes, so one that
    cannot be proved stopped keeps the lease, exiting
    :data:`JOB_SURVIVES_EXIT`. The backstop stays armed.
    """
    return _under_lease_lock(
        _lease_guard(token)
        + _refuse_another_holder(token)
        + _stop_and_drop(
            shlex.quote(token), require_record=False, refuse_exit=JOB_SURVIVES_EXIT
        )
    )


def drop_holder_command(holder: str, *, force: bool = False) -> str:
    """Drop *holder*'s lease by hand, stopping the job it left running first.

    A lease no scope record names is refused with :data:`JOB_SURVIVES_EXIT`
    like one whose job survives the kill, since nothing proves its job gone.
    Another holder's lease is left alone, and so is its job.

    *force* drops the lease and stops nothing: the operator's explicit call,
    for a job they know is gone or accept may run on.
    """
    quoted = shlex.quote(holder)
    drop = (
        f'if [ "$tok" = {quoted} ]; then rm -f {LEASE_FILE} || exit 1; fi; '
        if force
        else _stop_and_drop(quoted, refuse_exit=JOB_SURVIVES_EXIT)
    )
    return _under_lease_lock(
        _lease_guard(holder) + _refuse_another_holder(holder) + drop
    )


def release_command(token: str, *, idle_minutes: int, ran_job: bool = False) -> str:
    """Drop this process's lease and arm the idle stop in place of the backstop.

    Refused with :data:`LEASE_HELD_EXIT` while another process's lease is
    there, live or past its deadline.

    A job not proved stopped — or, when *ran_job*, a job no record names —
    exits :data:`JOB_SURVIVES_EXIT` with the lease and its backstop left in
    place.
    """
    return _under_lease_lock(
        _lease_guard(token)
        + _refuse_another_holder(token)
        + _stop_and_drop(
            shlex.quote(token),
            require_record=ran_job,
            refuse_exit=JOB_SURVIVES_EXIT,
        )
        + f"systemctl stop {DEADLINE_STOP_UNIT}.timer >/dev/null 2>&1 || true; "
        + _arm_unit(IDLE_STOP_UNIT, f"{idle_minutes}m")
    )


def _refused_by_nologin(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether *result* is pam refusing a login because a stop is pending."""
    if result.returncode == 0:
        return False
    return bool(_NOLOGIN_PATTERN.search((result.stderr or "") + (result.stdout or "")))


def marker_command(inner: str) -> str:
    """Wrap *inner* so the remote shell reports its own exit status."""
    return f"{inner}; printf '\\n{EXIT_MARKER}=%s\\n' \"$?\""


def _environment_prefix(environment: Mapping[str, str]) -> str:
    """``env NAME=value ...`` for the job's declared, credential-checked vars."""
    declared = refuse_credentials(environment)
    if not declared:
        return ""
    pairs = " ".join(
        f"{name}={shlex.quote(declared[name])}" for name in sorted(declared)
    )
    return f"env {pairs} "


#: The line between a job's stdout and its stderr in the log this host
#: returns.
STDERR_FOLLOWS = "KEW_HOST_STDERR follows (all of the job's stderr, after its stdout)"


def with_stderr(stdout: str, stderr: str) -> str:
    """The job's log: *stdout*, then — marked — *stderr*, when there is any."""
    if not stderr:
        return stdout
    joint = "" if not stdout or stdout.endswith("\n") else "\n"
    return f"{stdout}{joint}{STDERR_FOLLOWS}\n{stderr}"


def job_stdout(log: str) -> str:
    """The stdout part of a job's log, as :func:`with_stderr` composed it.

    Split at the first marker: a stdout that carried the marker text itself is
    cut short there, which can only make it less readable, never more.
    """
    stdout, found, _stderr = log.partition(STDERR_FOLLOWS)
    return stdout if found else log


def parse_exit_marker(output: str) -> tuple[int, str]:
    """Split the remote exit marker off *output*, the host's **stdout**.

    Raises :class:`~kew.hosts.errors.HostConnectionLost` when no marker is
    present. An interruption, retryable, and never a test failure.

    Pass stdout alone.
    """
    matches = list(_EXIT_PATTERN.finditer(output))
    if not matches:
        raise HostConnectionLost(
            "the connection to the gcp host was lost: the session ended with "
            "no exit marker, so the job's outcome is unknown (this is NOT a "
            f"success and NOT a test failure). Output: {output[-2000:]!r}"
        )
    last = matches[-1]
    log = output[: last.start()] + output[last.end() :]
    return int(last.group(1)), log


def require_gcloud() -> None:
    """Raise unless ``gcloud`` is on PATH, naming how to install it."""
    if subprocess_utils.ensure_tool("gcloud") is None:
        raise HostError(
            "gcloud is not on PATH, so the gcp host cannot be reached. "
            "Install it: https://cloud.google.com/sdk/docs/install"
        )


def _kill_session_group(session: subprocess.Popen[str]) -> None:
    """Kill the session's whole process GROUP, not just the pid kew holds.

    The group is the session's own, because it was started in a new one, so
    nothing of kew's is in it. Best effort: a group that has already gone is the
    outcome asked for, and one this process may not signal is not a reason to
    lose the verdict the caller is on its way to raising.
    """
    with contextlib.suppress(OSError):
        os.killpg(os.getpgid(session.pid), signal.SIGKILL)
    with contextlib.suppress(OSError, ValueError):
        session.kill()


def _end_session(session: subprocess.Popen[str]) -> None:
    """End a session still running, then close its pipes."""
    if session.poll() is None:
        _kill_session_group(session)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            session.wait(timeout=_KILL_DRAIN_SECONDS)
    for stream in (session.stdout, session.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()


def _collect_session(
    session: subprocess.Popen[str], *, timeout: float | None
) -> subprocess.CompletedProcess[str]:
    """Read *session* to its end under *timeout*, leaving nothing of it alive.

    The ceiling is reported as a :class:`~kew.hosts.errors.HostTimeout` and the
    session is ended on the way out.
    """
    try:
        stdout, stderr = session.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise HostTimeout(
            f"the ssh session was killed after {timeout}s, so it has no exit code"
        ) from exc
    finally:
        _end_session(session)
    return subprocess.CompletedProcess(session.args, session.returncode, stdout, stderr)


class GcpProvider(HostProvider):
    """A Compute Engine instance, driven through the ``gcloud`` CLI."""

    name = "gcp"
    takes_over_holds = True
    unreachable_fix = (
        "for gcloud: run `gcloud auth login`, and check that the [hosts.gcp] "
        "instance exists"
    )

    def __init__(
        self,
        settings: GcpHostConfig,
        *,
        lock_dir: Path,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: float = _POLL_SECONDS,
        job_deadline_seconds: float | None = None,
    ) -> None:
        super().__init__(lock_dir=lock_dir)
        if not settings.configured():
            raise HostError(
                "the gcp host needs [hosts.gcp] project, zone and instance: "
                "without all three there is no instance to address"
            )
        self._settings = settings
        self._deadline_seconds = (
            settings.job_timeout_minutes * _MINUTE
            if job_deadline_seconds is None
            else job_deadline_seconds
        )
        self._sleep = sleep
        self._poll_seconds = poll_seconds
        self._lapsed_holders: list[str] = []
        self._ledger: TakeoverLedger | None = None
        self._ran_job = False
        self._interrupted = threading.Event()
        self._sessions: set[subprocess.Popen[str]] = set()
        self._sessions_lock = threading.Lock()

    @property
    def address(self) -> str:
        """The instance this provider addresses, which a pool makes plural."""
        return self._settings.instance

    @property
    def resource_key(self) -> str:
        """The instance by project, zone and name: one name, in two, is two."""
        settings = self._settings
        return f"gcp/{settings.project}/{settings.zone}/{settings.instance}"

    @property
    def lock_key(self) -> str:
        """One instance is one host, whichever kew process addresses it."""
        settings = self._settings
        return f"gcp-{settings.project}-{settings.zone}-{settings.instance}"

    def _gcloud(
        self,
        args: list[str],
        *,
        timeout: float | None = _GCLOUD_TIMEOUT,
        interruptible: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run one ``gcloud`` command, or say plainly that gcloud is absent.

        The release path itself passes *interruptible* off, since it is what the
        interruption unwinds to.
        """
        require_gcloud()
        try:
            return self._session(
                ["gcloud", *args], timeout=timeout, interruptible=interruptible
            )
        except HostTimeout as exc:
            raise HostTimeout(
                f"gcloud {' '.join(args)} did not finish within {timeout}s, so "
                "it has no exit code"
            ) from exc

    def _instance_args(self) -> list[str]:
        settings = self._settings
        return [
            f"--project={settings.project}",
            f"--zone={settings.zone}",
            "--quiet",
        ]

    def _compute(
        self,
        verb: list[str],
        *,
        timeout: float | None = _GCLOUD_TIMEOUT,
        interruptible: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return self._gcloud(
            ["compute", *verb, *self._instance_args()],
            timeout=timeout,
            interruptible=interruptible,
        )

    def ssh_argv(self, command: str) -> list[str]:
        """The argv for one ssh session to this instance running *command*.

        ``gcloud`` stays the BARE name for the subprocess allowlist, which
        matches names and not resolved paths.
        """
        require_gcloud()
        return [
            "gcloud",
            "compute",
            "ssh",
            self._settings.instance,
            "--command",
            remote_path_prefix() + command,
            *SSH_KEEPALIVE_FLAGS,
            *SSH_BOUNDARY_FLAGS,
            *self._instance_args(),
        ]

    def _ssh(
        self,
        command: str,
        *,
        timeout: float | None = _GCLOUD_TIMEOUT,
        interruptible: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run *command* on the instance, under a known PATH."""
        return self._compute(
            [
                "ssh",
                self._settings.instance,
                "--command",
                remote_path_prefix() + command,
                *SSH_KEEPALIVE_FLAGS,
                *SSH_BOUNDARY_FLAGS,
            ],
            timeout=timeout,
            interruptible=interruptible,
        )

    def status(self) -> str:
        """The instance's current status, as ``gcloud`` reports it."""
        result = self._compute(
            [
                "instances",
                "describe",
                self._settings.instance,
                "--format=value(status)",
            ],
            timeout=60.0,
        )
        if result.returncode != 0:
            raise HostError(
                f"cannot read the status of instance {self._settings.instance}: "
                f"{(result.stderr or '').strip()}"
            )
        return (result.stdout or "").strip().upper()

    def probe(self) -> None:
        """Read the instance's status: an expired login or a missing instance
        fails here, a stopped one does not (``ensure_up`` starts it)."""
        self.status()

    def _await_status(
        self,
        *,
        leaving: frozenset[str] | None,
        until: frozenset[str] | None,
        attempts: int = _POLL_ATTEMPTS,
        because: str = "",
    ) -> str:
        """Poll until the status leaves *leaving* or reaches one of *until*.

        *because* is appended to the error a spent budget raises.
        """
        status = self.status()
        for _ in range(attempts):
            if leaving is not None and status not in leaving:
                return status
            if until is not None and status in until:
                return status
            self._sleep(self._poll_seconds)
            status = self.status()
        wanted = " or ".join(sorted(until)) if until else "startable"
        raise HostError(
            f"instance {self._settings.instance} is still {status} after "
            f"{attempts} polls; it never became {wanted}{because}"
        )

    def _start(self, status: str) -> None:
        """Bring the instance up with the verb its *status* allows."""
        verb = "resume" if status in SUSPENDED_STATUSES else "start"
        result = self._compute(
            ["instances", verb, self._settings.instance], timeout=_GCLOUD_TIMEOUT
        )
        if result.returncode != 0:
            raise HostError(
                f"cannot {verb} instance {self._settings.instance} from "
                f"{status}: {(result.stderr or '').strip()}"
            )

    def _ssh_when_ready(self, command: str) -> subprocess.CompletedProcess[str]:
        """Run *command* over ssh, waiting out an instance whose sshd is not up.

        Bounded, so a host that really is unreachable is still named.

        A refusal carrying the pre-shutdown nologin message is handed straight
        back: that window is pam's, not sshd's, and it ends when the stop
        fires rather than when the retries run out.
        """
        result = self._ssh(command)
        for _ in range(_SSH_READY_ATTEMPTS):
            if result.returncode != _SSH_FAILURE or _refused_by_nologin(result):
                return result
            self._sleep(self._poll_seconds)
            result = self._ssh(command)
        return result

    def cancel_pending_shutdown(self) -> None:
        """Cancel the idle stop a previous ``release()`` armed, and prove it.

        Either failure refuses the job, and each is named for what it is: an
        instance kew cannot reach at all, or one whose stop is still armed.

        One refusal is neither: a pending ``shutdown -h`` closes unprivileged
        logins five minutes before it fires, so the login that would cancel it
        is itself refused. There is nothing to retry — the window ends when
        the stop does — so the stop is waited out and the instance started
        again.
        """
        result = self._ssh_when_ready(_CANCEL_SHUTDOWN)
        if result.returncode == 0:
            return
        if _refused_by_nologin(result):
            self._restart_through_the_stop()
            result = self._ssh_when_ready(_CANCEL_SHUTDOWN)
            if result.returncode == 0:
                return
        self._refuse_to_ship(result)

    def _refuse_to_ship(self, result: subprocess.CompletedProcess[str]) -> NoReturn:
        """Name why this instance will not be shipped a job, by what refused."""
        instance = self._settings.instance
        detail = (result.stderr or "").strip()
        if _refused_by_nologin(result):
            raise HostError(
                f"instance {instance} is still inside a pre-shutdown nologin "
                "window after kew waited its stop out and started it again, "
                "so kew cannot disarm the stop and will not ship a job it may "
                f"lose mid-run: {detail}"
            )
        if result.returncode == _SSH_FAILURE:
            raise HostError(
                f"instance {instance} cannot be reached over ssh, so kew "
                f"could not disarm its idle stop and will not ship a job it "
                f"may lose mid-run: {detail}"
            )
        raise HostError(
            f"instance {instance} still has a stop pending "
            f"({_SHUTDOWN_SENTINEL} or the {IDLE_STOP_UNIT} timer), so a job "
            f"shipped now could be stopped mid-run: {detail}"
        )

    def _stop_wait_attempts(self) -> int:
        """Polls enough to outlast the nologin window *and* the stop after it."""
        if self._poll_seconds <= 0.0:
            return _POLL_ATTEMPTS
        wanted = ceil(_STOP_BUDGET_SECONDS / self._poll_seconds)
        return max(_POLL_ATTEMPTS, wanted)

    def _restart_through_the_stop(self) -> None:
        """Let a stop kew cannot log in to cancel finish, then start again.

        The wait outlasts the nologin window and the stop behind it.
        """
        self._await_status(
            leaving=None,
            until=STOPPED_STATUSES,
            attempts=self._stop_wait_attempts(),
            because=(
                ", so kew cannot start it again: it is inside a pre-shutdown "
                "nologin window no login of kew's can cancel, and the stop "
                "behind that window has not finished"
            ),
        )
        self._bring_up()

    def _bring_up(self) -> None:
        """Wait out a stop and start the instance, without touching its stops."""
        status = self.status()
        if status in STOPPING_STATUSES:
            status = self._await_status(leaving=STOPPING_STATUSES, until=None)
        if status in STARTABLE_STATUSES:
            self._start(status)
        if status != _RUNNING:
            self._await_status(leaving=None, until=frozenset({_RUNNING}))

    def _ensure_up(self) -> None:
        """Wait out a stop, start a stopped instance, disarm its idle stop, and
        take its lease.
        """
        self._bring_up()
        self.cancel_pending_shutdown()
        self._hold(self._deadline_seconds)

    def _hold(self, seconds: float) -> None:
        """Take or extend this instance's lease for *seconds*.

        :class:`HostBusy` while another kew process's lease is live: its
        operator may be gone, but the job it shipped is still running in the
        checkout a ship here would delete. A holder this machine can prove
        gone — an earlier boot of it, or a pid no longer running — is one
        exception. An expired foreign holder is the other.
        """
        lease_seconds = max(1, ceil(seconds))
        remember_boot(self._lock_dir)
        for _ in range(_LEASE_CHANGED_RETRIES):
            result = self._try_hold(lease_seconds)
            if result.returncode not in _READ_AGAIN_EXITS:
                break
        if result.returncode == 0:
            return
        detail = ((result.stdout or "") + (result.stderr or "")).strip()
        instance = self._settings.instance
        if result.returncode == LEASE_HELD_EXIT:
            raise HostBusy(
                f"instance {instance} is still leased to another kew job "
                f"({detail}): its operator may have exited, but the job it "
                "shipped runs until its deadline, so kew will not ship over it"
            )
        if result.returncode in _READ_AGAIN_EXITS:
            raise HostBusy(
                f"the lease of instance {instance} changed under every takeover "
                f"kew tried ({detail}), so it was not taken"
            )
        raise HostError(
            f"cannot take the lease and arm the {DEADLINE_STOP_UNIT} backstop "
            f"on instance {instance}, so a job shipped now would leave it "
            f"running if this process died: {detail}"
        )

    def _try_hold(self, seconds: int) -> subprocess.CompletedProcess[str]:
        """Take the lease once, taking a reported holder's over if permitted.

        A reported live holder must be provably lapsed. An expired holder can
        be foreign. :data:`LEASE_CHANGED_EXIT` means its lease changed before
        the takeover reached it, so the caller reads the lease again.
        """
        fenced = self._abandoned_takeovers()
        result = self._ssh(self._hold_command(seconds, fence=fenced))
        if result.returncode in (0, LEASE_HELD_EXIT):
            # Only a hold that ran has read the instance's takeover record,
            # and fenced the takeovers it settles by it.
            self._settle_dead_takeovers(_last_takeover_id(result), fenced)
        if result.returncode == LEASE_HELD_EXIT:
            expired = _expired_holder(result)
            if expired is not None:
                result = self._take_over(expired, seconds, expired=True)
            else:
                holder = _held_by(result)
                if holder is not None and lease_lapsed(holder, lock_dir=self._lock_dir):
                    result = self._take_over(holder, seconds)
        return result

    def _hold_command(
        self,
        seconds: int,
        *,
        lapsed: str | None = None,
        takeover: str | None = None,
        expired: bool = False,
        fence: Sequence[str] = (),
    ) -> str:
        return hold_command(
            lease_token(),
            seconds=seconds,
            idle_minutes=self._settings.idle_stop_minutes,
            lapsed=lapsed,
            takeover=takeover,
            expired=expired,
            fence=fence,
        )

    def _take_over(
        self, holder: str, seconds: int, *, expired: bool = False
    ) -> subprocess.CompletedProcess[str]:
        """Stop *holder*'s whole job and take its lease, and say so.

        With no ledger installed it is refused before the instance is asked:
        a takeover nobody can read about is not taken.
        """
        instance = self._settings.instance
        if self._ledger is None:
            raise HostError(
                f"instance {instance} is leased to {holder}, whose lease can "
                "be taken over, but nothing is installed to record "
                "a takeover of its lease, so it was not taken"
            )
        takeover = uuid.uuid4().hex
        with _in_flight(takeover):
            self._write_ledger(
                lambda ledger: ledger.pending(holder, takeover),
                f"cannot record the takeover of the lease of {holder} on instance "
                f"{instance}, so it was not taken",
            )
            try:
                result = self._ssh(
                    self._hold_command(
                        seconds,
                        lapsed=holder,
                        takeover=takeover,
                        expired=expired,
                    )
                )
            except HostError:
                # No answer at all: the instance's marker is the only word.
                self._settle_from_marker(holder, takeover)
                raise
            self._settle_own_takeover(holder, takeover, result)
        return result

    def _settle_own_takeover(
        self, holder: str, takeover: str, result: subprocess.CompletedProcess[str]
    ) -> None:
        """Write down what the instance answered *takeover*."""
        instance = self._settings.instance
        if result.returncode == 0:
            self._lapsed_holders.append(holder)
            logger.warning(
                "instance %s was leased to %s; its whole job was stopped and "
                "the lease taken over: %s",
                instance,
                holder,
                (result.stdout or "").strip(),
            )
            self._write_ledger(
                lambda ledger: ledger.settled(
                    holder, takeover, taken_by=lease_token(), confirmed=True
                ),
                f"took over the lease of {holder} on instance {instance} but "
                "could not record it",
            )
        elif result.returncode in (
            LEASE_HELD_EXIT,
            LEASE_CHANGED_EXIT,
            TAKEOVER_FENCED_EXIT,
        ):
            # Refused before the lease was written: nothing was taken. A fenced
            # one was already settled by the hold that fenced it, so this answer
            # is the same one.
            changed = result.returncode == LEASE_CHANGED_EXIT
            self._write_ledger(
                lambda ledger: ledger.refused(holder, takeover, lease_changed=changed),
                f"could not record that instance {instance} refused the "
                f"takeover of the lease of {holder}",
            )
        else:
            # Failed somewhere — before the lease, or after it and the marker
            # (a ``systemd-run`` that could not arm the backstop), or in ssh
            # itself — so the hold's own exit cannot say which.
            self._settle_from_marker(holder, takeover)

    def _settle_from_marker(self, holder: str, takeover: str) -> None:
        """Settle *takeover* by what the instance's :data:`TAKEOVER_FILE` says.

        Taken when the marker names it; otherwise not confirmed. A read that
        failed fenced nothing, so the takeover is left pending: a session still
        running may yet take the lease, and the next hold fences it before
        settling it (:meth:`_settle_dead_takeovers`).
        """
        fenced, marker = self._read_takeover_marker(takeover)
        if not fenced:
            return
        confirmed = marker == takeover
        if confirmed:
            self._lapsed_holders.append(holder)
        self._write_ledger(
            lambda ledger: ledger.settled(
                holder, takeover, taken_by=lease_token(), confirmed=confirmed
            ),
            f"could not record how the takeover of the lease of {holder} on "
            f"instance {self._settings.instance} ended",
        )

    def _read_takeover_marker(self, fence: str) -> tuple[bool, str | None]:
        """Whether *fence* was fenced off, and the id :data:`TAKEOVER_FILE` names.

        Both come from one lock hold (:func:`_fence_takeovers`); only a
        command that succeeded proves the fence was written.
        """
        try:
            result = self._ssh(
                _under_lease_lock(_last_takeover() + _fence_takeovers([fence]))
            )
        except HostError as exc:
            self._warn_unfenced(fence, str(exc))
            return False, None
        if result.returncode != 0:
            self._warn_unfenced(
                fence, ((result.stdout or "") + (result.stderr or "")).strip()
            )
            return False, None
        return True, _last_takeover_id(result)

    def _warn_unfenced(self, fence: str, detail: str) -> None:
        logger.warning(
            "could not fence takeover %s on instance %s, so it stays pending "
            "until a later hold fences it: %s",
            fence,
            self._settings.instance,
            detail,
        )

    def _abandoned_takeovers(self) -> list[str]:
        """The pending takeovers nobody is settling now, for a hold to fence."""
        abandoned: list[str] = []
        if self._ledger is None:
            return abandoned
        self._write_ledger(
            lambda ledger: abandoned.extend(
                row.takeover for row in ledger.unsettled() if self._abandoned(row)
            ),
            f"cannot read the lease takeovers pending on instance "
            f"{self._settings.instance}",
        )
        return abandoned

    def _settle_dead_takeovers(self, seen: str | None, fenced: Sequence[str]) -> None:
        """Settle every pending takeover the hold that read *seen* fenced.

        Its operator died, or its settle failed, between asking the instance
        and writing the answer down, so the instance's own
        :data:`TAKEOVER_FILE` — *seen*, the last takeover id there — says
        whether it went through. A takeover the file no longer names (a stop
        clears ``/run``) is settled unconfirmed rather than dropped. Only the
        *fenced* ones are.
        """
        ledger = self._ledger
        if ledger is None or not fenced:
            return

        def settle(ledger: TakeoverLedger) -> None:
            for row in ledger.unsettled():
                if row.takeover not in fenced:
                    continue
                ledger.settled(
                    row.holder,
                    row.takeover,
                    taken_by=row.taken_by,
                    confirmed=row.takeover == seen,
                )

        self._write_ledger(
            settle,
            f"cannot settle the lease takeovers pending on instance "
            f"{self._settings.instance}",
        )

    def _abandoned(self, row: PendingTakeover) -> bool:
        """Whether nobody alive is settling the pending takeover *row*.

        With this host's exclusive claim held, every takeover of this machine's
        boot is. Another machine's is settled only once its holder is proved
        gone.
        """
        if _is_in_flight(row.takeover):
            return False
        if row.taken_by == lease_token():
            return True
        if self._held and _of_this_boot(row.taken_by):
            return True
        return lease_lapsed(row.taken_by, lock_dir=self._lock_dir)

    def _write_ledger(
        self, write: Callable[[TakeoverLedger], None], failure: str
    ) -> None:
        """Run *write* on the ledger; a failure fails the step.

        A takeover nobody can read about is refused: the step fails with this
        provider holding whatever lease it has, which its release then drops.
        """
        if self._ledger is None:
            return
        try:
            write(self._ledger)
        except Exception as exc:
            raise HostError(f"{failure}: {exc}") from exc

    def lapsed_holders(self) -> tuple[str, ...]:
        """Every dead holder whose lease this provider took over."""
        return tuple(self._lapsed_holders)

    def record_takeovers_in(self, ledger: TakeoverLedger) -> None:
        """Put each takeover on *ledger*, pending then settled."""
        self._ledger = ledger

    def release_holder(self, holder: str, *, force: bool = False) -> None:
        """Drop *holder*'s lease by hand, refusing a live holder on this machine.

        A holder on another machine cannot be checked from here, so dropping
        it is the operator's call; one of this machine whose pid is running is
        refused, because its job may be live and the lease is what keeps the
        next ship off its checkout — unless it names an earlier boot, which
        only a readable boot id of this one can show. The job the dropped holder
        left running on the instance is stopped with it, and a job that survives
        the kill, or that no scope record names, keeps its lease unless *force*
        drops it without stopping anything. Only a stopped instance has no lease
        left to drop; one suspended, or in any other state but running, is
        refused, because a suspend keeps the lease.
        """
        pid = live_holder_pid(holder)
        if pid is not None:
            raise HostBusy(
                f"{holder} may be a live kew process on this machine (pid {pid}); "
                f"its lease on instance {self._settings.instance} stays"
            )
        with self.claim():
            status = self.status()
            if status in STOPPED_STATUSES:
                # The lease is on the instance's /run, which a stop clears.
                return
            if status != _RUNNING:
                # A suspend keeps memory, /run and its lease with it.
                raise HostError(
                    f"instance {self._settings.instance} is {status}, not "
                    f"stopped, so the lease of {holder} is still on it and "
                    "cannot be dropped over ssh; resume it, or stop it, and "
                    "run this again"
                )
            result = self._ssh(drop_holder_command(holder, force=force))
        if result.returncode != 0:
            detail = ((result.stdout or "") + (result.stderr or "")).strip()
            hint = (
                "; --force drops it anyway and stops nothing"
                if result.returncode == JOB_SURVIVES_EXIT
                else ""
            )
            raise HostError(
                f"cannot drop the lease of {holder} on instance "
                f"{self._settings.instance}: {detail}{hint}"
            )

    def _copy(self, source: Path, destination: str) -> None:
        """Copy one file up, retrying once — a scp that fails once usually works."""
        attempts: list[str] = []
        for _ in range(2):
            result = self._compute(
                [
                    "scp",
                    str(source),
                    f"{self._settings.instance}:{destination}",
                    *SCP_KEEPALIVE_FLAGS,
                    *SCP_BOUNDARY_FLAGS,
                ]
            )
            if result.returncode == 0:
                return
            attempts.append((result.stderr or "").strip())
        raise HostError(
            f"cannot copy {source} to instance {self._settings.instance} after "
            f"2 attempts: {' | '.join(attempts)}"
        )

    def _ship(self, bundle_path: Path) -> None:
        """Copy the git bundle to the instance and clone it there."""
        bundle = Path(bundle_path)
        if not bundle.is_file():
            raise HostError(f"git bundle not found: {bundle}")
        # Before anything is deleted: the checkout removed here may be the one
        # a job of a dead operator's is still running in.
        self._hold(self._deadline_seconds)
        self._remote_step(_PREPARE_SHIP, "prepare the remote workspace on")
        self._copy(bundle, _REMOTE_BUNDLE)
        self._remote_step(clone_command(), "clone the shipped bundle on")

    def run_recipe(
        self, recipe: Path, *, timeout_seconds: float | None
    ) -> tuple[int, str]:
        """Copy a provisioning recipe to the instance and run it as root.

        The recipe is handed ``KEW_JOB_PATH``: the PATH this provider gives a
        *job*, already expanded by the login's own shell, so the recipe's
        self-check looks for the tools where a job will look for them rather
        than wherever ``sudo`` happens to point root.

        The ceiling runs the session a job's does (:meth:`_ssh_bounded`), under
        the same deadline when the caller named none.
        """
        script = Path(recipe)
        if not script.is_file():
            raise HostError(f"provisioning recipe not found: {script}")
        ceiling = self._job_ceiling(timeout_seconds)
        with self.claim():
            self._hold(ceiling + _LEASE_GRACE_SECONDS)
            self._remote_step(
                f"mkdir -p {REMOTE_WORKSPACE}", "prepare the remote workspace on"
            )
            self._copy(script, _REMOTE_RECIPE)
            self._copy(pin_path(), _REMOTE_PIN)
            self._ran_job = True
            try:
                result = self._ssh_bounded(
                    marker_command(
                        job_session_record(lease_token())
                        + f'sudo -n env KEW_JOB_PATH="$PATH" bash {_REMOTE_RECIPE}'
                    ),
                    timeout=ceiling,
                )
            except HostTimeout as exc:
                raise HostTimeout(
                    f"the recipe {script.name} exceeded its {ceiling}s "
                    f"ceiling on instance {self._settings.instance}, so the "
                    "host is half-provisioned and reports no exit code"
                ) from exc
        self._refuse_unrecorded(result)
        exit_code, log = parse_exit_marker(result.stdout or "")
        return exit_code, log + (result.stderr or "")

    def _refuse_unrecorded(self, result: subprocess.CompletedProcess[str]) -> None:
        """Raise when the job never started because its scope went unrecorded."""
        if result.returncode != JOB_UNRECORDED_EXIT or EXIT_MARKER in (
            result.stdout or ""
        ):
            return
        # Nothing ran, so the release has no scope of this job to find.
        self._ran_job = False
        raise HostError(
            f"the job was not started on instance {self._settings.instance}: "
            f"{(result.stderr or '').strip()}"
        )

    def _remote_step(self, command: str, description: str) -> None:
        result = self._ssh(command)
        if result.returncode != 0:
            raise HostError(
                f"cannot {description} instance {self._settings.instance}: "
                f"{(result.stderr or '').strip()}"
            )

    def _job_ceiling(self, requested: float | None) -> float:
        """The ceiling a job really runs under: the caller's, or this host's.

        A caller that named a ceiling gets exactly it, however long.
        """
        return self._deadline_seconds if requested is None else requested

    def _outran(self, job: Job, ceiling: float) -> HostError:
        """Which ceiling *job* outran, and therefore what its outcome is.

        This host's deadline is a verdict about the *session*: it bounds only a job
        that named no ceiling, and it sits well above a full verification, so
        reaching it means the session stopped making progress — an interruption,
        retryable, and never a test failure.
        """
        if job.timeout_seconds is not None:
            return HostTimeout(
                f"{job.name!r} exceeded its {job.timeout_seconds}s ceiling on "
                f"instance {self._settings.instance}, so it has no exit code"
            )
        return HostJobDeadlineExceeded(
            f"{job.name!r} was still running after the {ceiling}s deadline of "
            f"instance {self._settings.instance} "
            "([hosts.gcp] job_timeout_minutes), so its session was killed and "
            "the host released. The connection is presumed lost and the job "
            "reached no verdict: this is NOT a test failure"
        )

    def _ssh_bounded(
        self, command: str, *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Run *command* over ssh under a ceiling that ends the whole session."""
        return self._session(self.ssh_argv(command), timeout=timeout)

    def _session(
        self, argv: list[str], *, timeout: float | None, interruptible: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Run *argv* in a process group of its own, read to its end.

        An *interruptible* session is tracked while it runs, so
        :meth:`interrupt` can kill it from another thread, and none is opened
        once an interruption has begun.
        """
        if interruptible:
            self._refuse_if_interrupted()
        try:
            session = subprocess_utils.popen(
                argv,
                env=remote_session_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise HostError(
                f"cannot open a gcloud session to instance "
                f"{self._settings.instance}: {exc}"
            ) from exc
        if not interruptible:
            return _collect_session(session, timeout=timeout)
        with self._sessions_lock:
            self._sessions.add(session)
        try:
            if self._interrupted.is_set():
                _kill_session_group(session)
            result = _collect_session(session, timeout=timeout)
        finally:
            with self._sessions_lock:
                self._sessions.discard(session)
        self._refuse_if_interrupted()
        return result

    def _refuse_if_interrupted(self) -> None:
        if self._interrupted.is_set():
            raise HostInterrupted(
                f"the job on instance {self._settings.instance} was interrupted: "
                "kew is exiting, so its session was ended and the host released"
            )

    def interrupt(self) -> None:
        """Kill every gcloud session in flight here, and refuse any after it."""
        self._interrupted.set()
        with self._sessions_lock:
            live = list(self._sessions)
        for session in live:
            _kill_session_group(session)

    def _execute(self, job: Job) -> tuple[int, str]:
        """Run the job over SSH and read its exit code off the remote marker."""
        inner = (
            f"{job_session_record(lease_token())}"
            f"cd {REMOTE_CHECKOUT} && "
            f"{_environment_prefix(job.environment)}"
            f"sh -c {shlex.quote(job.command)}"
        )
        ceiling = self._job_ceiling(job.timeout_seconds)
        self._hold(ceiling + _LEASE_GRACE_SECONDS)
        self._ran_job = True
        try:
            result = self._ssh_bounded(marker_command(inner), timeout=ceiling)
        except HostTimeout as exc:
            raise self._outran(job, ceiling) from exc
        self._refuse_unrecorded(result)
        exit_code, log = parse_exit_marker(result.stdout or "")
        return exit_code, with_stderr(log, result.stderr or "")

    def _drop_hold(self) -> None:
        """Drop this process's lease on the instance, arming nothing.

        :data:`LEASE_HELD_EXIT` means the lease is already another process's,
        which is nothing to drop. Any other failure leaves the lease to lapse at
        its deadline, so it is said rather than raised.
        """
        result = self._ssh(drop_command(lease_token()), interruptible=False)
        if result.returncode not in (0, LEASE_HELD_EXIT):
            logger.warning(
                "could not drop the lease on instance %s; it lapses at its "
                "deadline: %s",
                self._settings.instance,
                ((result.stdout or "") + (result.stderr or "")).strip(),
            )

    def _release(self) -> None:
        """Arm the host's own idle stop, so no job can leave it billing.

        The lease is dropped in the same command, and both are left alone while
        another process's lease is live. The job this process ran there is
        stopped first, and one that cannot be proved stopped keeps the lease and
        its backstop.
        """
        minutes = self._settings.idle_stop_minutes
        result = self._ssh(
            release_command(lease_token(), idle_minutes=minutes, ran_job=self._ran_job),
            interruptible=False,
        )
        if result.returncode == JOB_SURVIVES_EXIT:
            # Raised, not logged: a release that leaves the job running is a
            # host left leased, and a verify that passed must say so beside
            # its verdict rather than read as a clean run.
            raise HostError(
                f"not releasing instance {self._settings.instance}: the job "
                "this process ran there is not proved stopped "
                f"({(result.stdout or '').strip()}), so its lease holds until "
                f"its deadline and the {DEADLINE_STOP_UNIT} backstop stays armed"
            )
        if result.returncode == LEASE_HELD_EXIT:
            logger.warning(
                "not releasing instance %s: another kew job holds its lease "
                "and owns its shutdown (%s)",
                self._settings.instance,
                (result.stdout or "").strip(),
            )
            return
        if result.returncode != 0:
            raise HostError(
                f"cannot schedule the idle stop on instance "
                f"{self._settings.instance}; it may keep running and billing: "
                f"{(result.stderr or '').strip()}"
            )
        self._ran_job = False
