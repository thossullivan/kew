"""Bringing the agent's work back off the gateway."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess  # nosec B404 — only for TimeoutExpired from run_bytes
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from kew.credential_surface import redact_credentials
from kew.openshell import OpenShellClient, OpenShellError
from kew.openshell_launch import CHECKOUT_PATH
from kew.publication_apply import trusted_git_env
from kew.sandbox import (
    CHECKOUT_QUOTA_BYTES,
    CHECKOUT_QUOTA_ENTRIES,
    HOST_FREE_SPACE_FLOOR_BYTES,
    checkout_usage,
    remove_prompt_handoff,
)

logger = logging.getLogger(__name__)

#: Suffix of the host directory the realized checkout lands in, beside the
#: original.
REALIZED_SUFFIX = "-realized"

#: The two index modes this module restores.
EXECUTABLE_INDEX_MODE = "100755"
PLAIN_INDEX_MODE = "100644"
_RESTORABLE_INDEX_MODES = frozenset({EXECUTABLE_INDEX_MODE, PLAIN_INDEX_MODE})

#: How many indexed files one side of the index has to hold before "every one
#: of them contradicts the index" reads as a flattened transfer.
_MIN_FLATTEN_EVIDENCE = 2

_EXECUTE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
_READ_BITS = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH

_INDEX_READ_TIMEOUT_SECONDS = 60.0

#: Substrings that mark a sandbox log line as the gateway refusing the agent
#: something.
DENIAL_MARKERS: tuple[str, ...] = (
    "denied",
    "deny",
    "blocked",
    "refused",
    "forbidden",
    "not allowed",
)

#: Bounds on the retained denial evidence. The log is another process's
#: untrusted output, and it lands in a host evidence file.
MAX_DENIAL_EVENTS = 200
MAX_DENIAL_LINE_CHARS = 500

MAX_RECORDED_MODE_REPAIRS = 200

#: Ledger-stable tokens naming WHY a realization refused publication.
REFUSAL_DESTINATION_OCCUPIED = "realized_checkout_destination_occupied"
REFUSAL_NO_GIT = "realized_checkout_no_git"
REFUSAL_OVER_QUOTA = "realized_checkout_over_quota"
REFUSAL_INDEX_UNREADABLE = "realized_checkout_index_unreadable"
REFUSAL_DOWNLOAD_FAILED = "realized_checkout_download_failed"
REFUSAL_NO_HOST_ROOM = "realized_checkout_no_host_room"
REFUSAL_SANDBOX_RELEASED = "realized_checkout_sandbox_released"


class RealizedCheckoutRefused(RuntimeError):
    """This download is not a tree kew will publish.

    ``code`` is the stable token naming which check refused.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RealizedCheckout:
    """One downloaded, verified checkout, ready to be published."""

    path: Path
    used_bytes: int
    entries: int
    #: Whether the download kept the index's file modes. False means they were
    #: restored from the index, which ``mode_repairs`` names.
    modes_preserved: bool
    mode_repairs: tuple[str, ...]


@dataclass(frozen=True)
class CheckoutRealization:
    """What one realization attempt produced: a checkout, or why there is none.

    ``denials`` is collected before the download and survives a refusal.
    """

    checkout: RealizedCheckout | None
    refusal: str
    refusal_code: str
    denials: tuple[str, ...]

    def as_event(self) -> dict[str, object]:
        """The run-evidence event for this realization."""
        checkout = self.checkout
        return {
            "type": "openshell_realized_checkout",
            "path": str(checkout.path) if checkout is not None else None,
            "bytes": checkout.used_bytes if checkout is not None else 0,
            "entries": checkout.entries if checkout is not None else 0,
            "modes_preserved": checkout.modes_preserved if checkout else False,
            "mode_repairs": list(checkout.mode_repairs) if checkout else [],
            "denials": list(self.denials),
            "refusal": self.refusal,
            "refusal_code": self.refusal_code,
        }


def realized_checkout_dir(checkout_dir: Path) -> Path:
    """The host directory one run's realized checkout lands in."""
    resolved = Path(checkout_dir).expanduser().resolve()
    return resolved.parent / f"{resolved.name}{REALIZED_SUFFIX}"


def retire_realized_checkout(checkout_dir: Path) -> None:
    """Remove the realization beside *checkout_dir* a new launch supersedes.

    Fail-soft.
    """
    destination = realized_checkout_dir(checkout_dir)
    if not destination.exists():
        return
    logger.info(
        "the realized checkout at %s is from an earlier attempt on this "
        "checkout and is removed before this launch realizes its own",
        destination,
    )
    try:
        shutil.rmtree(destination)
    except OSError as exc:
        logger.warning(
            "the superseded realized checkout at %s could not be removed "
            "(%s); this attempt's realization will refuse rather than download "
            "onto it",
            destination,
            exc,
        )


def released_realization(name: str, denials: tuple[str, ...]) -> CheckoutRealization:
    """The realization of a sandbox that was already released.

    The denials the kill read while the sandbox still existed travel on this
    refusal.
    """
    return CheckoutRealization(
        None,
        f"openshell sandbox {name} was released before its checkout was "
        "downloaded, so the agent's work is not on this host",
        REFUSAL_SANDBOX_RELEASED,
        denials,
    )


def realize_sandbox_checkout(
    client: OpenShellClient,
    name: str,
    *,
    checkout_dir: Path,
    source: str = CHECKOUT_PATH,
    quota_bytes: int = CHECKOUT_QUOTA_BYTES,
    quota_entries: int = CHECKOUT_QUOTA_ENTRIES,
    free_floor: int = HOST_FREE_SPACE_FLOOR_BYTES,
    denials: tuple[str, ...] | None = None,
) -> CheckoutRealization:
    """Download, verify and bind one sandbox's checkout. Never raises.

    A realization that refused yields no checkout, and the caller refuses
    publication rather than falling back to the uploaded tree.

    ``denials`` is the log the CALLER already read, for the paths where the
    sandbox had to be released before this ran. Left ``None``, the read happens
    here, first.
    """
    if denials is None:
        denials = collect_denials(client, name)
    destination = realized_checkout_dir(checkout_dir)
    try:
        checkout = _realize(
            client,
            name,
            source=source,
            destination=destination,
            quota_bytes=quota_bytes,
            quota_entries=quota_entries,
            free_floor=free_floor,
        )
    except RealizedCheckoutRefused as exc:
        logger.error("openshell sandbox %s: %s", name, exc)
        if exc.code != REFUSAL_DESTINATION_OCCUPIED:
            _discard_refused_download(destination)
        return CheckoutRealization(None, str(exc), exc.code, denials)
    except (OpenShellError, OSError, ValueError) as exc:
        # ValueError is the subprocess chokepoint's "git is not on the
        # allowlist", which means this host never ran its tool preflight.
        message = (
            f"the checkout of openshell sandbox {name} could not be realized "
            f"at {destination} ({exc})"
        )
        logger.error("%s", message)
        _discard_refused_download(destination)
        return CheckoutRealization(None, message, REFUSAL_DOWNLOAD_FAILED, denials)
    return CheckoutRealization(checkout, "", "", denials)


#: Token naming a subtree download that brought nothing back.
REFUSAL_SUBTREE_ABSENT = "realized_subtree_absent"


def realize_sandbox_subtree(
    client: OpenShellClient,
    name: str,
    *,
    source: str,
    destination: Path,
    marker: str,
    quota_bytes: int = CHECKOUT_QUOTA_BYTES,
    quota_entries: int = CHECKOUT_QUOTA_ENTRIES,
    free_floor: int = HOST_FREE_SPACE_FLOOR_BYTES,
) -> Path:
    """Download ONE directory out of a sandbox, under the same caps as a checkout.

    ``marker`` is the relative path the download HAS to bring back for its root
    to be identifiable.

    Raises :class:`RealizedCheckoutRefused` — never returns a path that is not
    there.
    """
    _download_into_empty(
        client,
        name,
        source=source,
        destination=destination,
        quota_bytes=quota_bytes,
        free_floor=free_floor,
    )
    root = _landed_root(
        destination, source, lambda candidate: (candidate / marker).exists()
    )
    if root is None:
        raise RealizedCheckoutRefused(
            f"the download of {source} out of openshell sandbox {name} left no "
            f"directory holding {marker} at or under {destination}",
            code=REFUSAL_SUBTREE_ABSENT,
        )
    _require_within_caps(root, quota_bytes, quota_entries)
    return root


def _discard_refused_download(destination: Path) -> None:
    """Remove a download kew refused, so the refusal costs no host disk.

    The removal only ever touches a destination this realization created: the
    one refusal that finds a tree already there
    (:data:`REFUSAL_DESTINATION_OCCUPIED`) happens before the download and is
    excluded by its caller.
    """
    if not destination.exists():
        return
    try:
        shutil.rmtree(destination)
    except OSError as exc:
        logger.warning(
            "the refused download at %s could not be removed (%s); it is left "
            "for the dispatch cleanup",
            destination,
            exc,
        )


def _realize(
    client: OpenShellClient,
    name: str,
    *,
    source: str,
    destination: Path,
    quota_bytes: int,
    quota_entries: int,
    free_floor: int,
) -> RealizedCheckout:
    """The realization itself, in the order the checks have to happen."""
    _download_into_empty(
        client,
        name,
        source=source,
        destination=destination,
        quota_bytes=quota_bytes,
        free_floor=free_floor,
    )
    root = _download_root(destination, source)
    used, entries = _require_within_caps(root, quota_bytes, quota_entries)
    preserved, repairs = restore_index_modes(root)
    remove_prompt_handoff(root)
    return RealizedCheckout(
        path=root,
        used_bytes=used,
        entries=entries,
        modes_preserved=preserved,
        mode_repairs=repairs,
    )


def _download_into_empty(
    client: OpenShellClient,
    name: str,
    *,
    source: str,
    destination: Path,
    quota_bytes: int,
    free_floor: int,
) -> None:
    """Refuse anything already at *destination*, then download into it."""
    if _destination_is_occupied(destination):
        raise RealizedCheckoutRefused(
            f"{destination} already exists and is not an empty directory; a "
            "download into an existing tree keeps the files the agent deleted",
            code=REFUSAL_DESTINATION_OCCUPIED,
        )
    destination.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        # mkdir(exist_ok=True) accepts a link to a directory, so one planted
        # since the probe above is refused here rather than downloaded into.
        raise RealizedCheckoutRefused(
            f"{destination} became a symlink before the download; kew never "
            "downloads through one",
            code=REFUSAL_DESTINATION_OCCUPIED,
        )
    _require_host_room(destination, quota_bytes, free_floor)
    client.sandbox_download(name, source, destination)


def _destination_is_occupied(destination: Path) -> bool:
    """Whether anything already sits at *destination* — unreadable counts as yes."""
    try:
        if not destination.exists(follow_symlinks=False):
            return False
        return (
            destination.is_symlink()
            or not destination.is_dir()
            or any(destination.iterdir())
        )
    except OSError as exc:
        logger.warning(
            "%s could not be inspected (%s); it is treated as occupied, so "
            "this realization refuses rather than downloading onto it",
            destination,
            exc,
        )
        return True


def _require_host_room(destination: Path, quota_bytes: int, free_floor: int) -> None:
    """Refuse a download the host has no room for, before it starts."""
    try:
        free = shutil.disk_usage(destination).free
    except OSError as exc:
        logger.warning(
            "the free space of %s could not be probed (%s); the download's "
            "host-room floor is not checked for this realization",
            destination,
            exc,
        )
        return
    if free - quota_bytes < free_floor:
        raise RealizedCheckoutRefused(
            f"the host has {free} bytes free at {destination}, which cannot "
            f"hold a checkout at the {quota_bytes} byte cap and still leave "
            f"the {free_floor} byte free-space floor; the transfer cannot be "
            "stopped halfway, so the room has to be there before it starts",
            code=REFUSAL_NO_HOST_ROOM,
        )


def _landed_root(
    destination: Path, source: str, found: Callable[[Path], bool]
) -> Path | None:
    """Which of the CLI's two copy semantics this download used, or None.

    ``sandbox download`` may write the source's CONTENTS into the destination,
    or the source directory itself beneath it.
    """
    for candidate in (destination, destination / PurePosixPath(source).name):
        if found(candidate):
            return candidate
    return None


def _download_root(destination: Path, source: str) -> Path:
    """Where the downloaded checkout landed, proven by its ``.git``."""
    root = _landed_root(destination, source, lambda c: (c / ".git").is_dir())
    if root is not None:
        return root
    raise RealizedCheckoutRefused(
        f"the download of {source} into {destination} kept no .git directory; "
        "a checkout without one cannot be published and is evidence of a "
        "partial transfer",
        code=REFUSAL_NO_GIT,
    )


def _require_within_caps(
    root: Path, quota_bytes: int, quota_entries: int
) -> tuple[int, int]:
    """The realized tree's size, refused when it breaches the checkout caps."""
    used, entries = checkout_usage(
        root, stop_at_bytes=quota_bytes, stop_at_entries=quota_entries
    )
    if used > quota_bytes or entries > quota_entries:
        raise RealizedCheckoutRefused(
            f"the realized checkout {root} breaches the checkout caps "
            f"({used} bytes / {entries} entries vs {quota_bytes} bytes / "
            f"{quota_entries} entries)",
            code=REFUSAL_OVER_QUOTA,
        )
    return used, entries


def restore_index_modes(root: Path) -> tuple[bool, tuple[str, ...]]:
    """Whether the download kept the index's modes, and what was restored.

    ``(True, ())`` is "nothing restored". ``(False, paths)`` is a transfer
    that dropped mode information, and the paths are the ones chmodded back to
    their index mode.
    """
    indexed = _indexed_file_modes(root)
    if not _modes_were_flattened(indexed):
        return True, ()
    return False, _apply_index_modes(root, indexed)


def _modes_were_flattened(indexed: dict[str, tuple[str, int]]) -> bool:
    """Whether this download lost the index's modes rather than an edit did."""
    executables = _disk_modes(indexed, EXECUTABLE_INDEX_MODE)
    plain = _disk_modes(indexed, PLAIN_INDEX_MODE)
    lost_every_bit = _is_evidence(executables) and not any(
        mode & _EXECUTE_BITS for mode in executables
    )
    gained_every_bit = _is_evidence(plain) and all(
        mode & _EXECUTE_BITS for mode in plain
    )
    return lost_every_bit or gained_every_bit


def _is_evidence(side: list[int]) -> bool:
    """Whether one side of the index holds enough files to read a flatten off."""
    return len(side) >= _MIN_FLATTEN_EVIDENCE


def _disk_modes(indexed: dict[str, tuple[str, int]], index_mode: str) -> list[int]:
    """The on-disk modes of the entries the index records as *index_mode*."""
    return [disk for recorded, disk in indexed.values() if recorded == index_mode]


def _indexed_file_modes(root: Path) -> dict[str, tuple[str, int]]:
    """Each regular file of *root*, as (index mode, mode on disk).

    Absent paths are left out. Symlinks and gitlinks are left out because
    they have no mode to restore — and because ``chmod`` follows a symlink, so
    repairing one would change its target instead.
    """
    from kew.subprocess_utils import run_bytes

    try:
        listed = run_bytes(
            _index_read_command(root),
            env=_index_read_env(),
            timeout=_INDEX_READ_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RealizedCheckoutRefused(
            f"the index of the realized checkout {root} did not come back "
            f"within {_INDEX_READ_TIMEOUT_SECONDS:g}s; its file modes are "
            "unverifiable",
            code=REFUSAL_INDEX_UNREADABLE,
        ) from exc
    if listed.returncode != 0:
        raise RealizedCheckoutRefused(
            f"the index of the realized checkout {root} could not be read "
            f"({_bounded_text(listed.stderr)}); its file modes are unverifiable",
            code=REFUSAL_INDEX_UNREADABLE,
        )
    modes: dict[str, tuple[str, int]] = {}
    for record in listed.stdout.split(b"\0"):
        entry = _index_entry(root, record)
        if entry is not None:
            modes[entry[0]] = entry[1]
    return modes


def _index_read_command(root: Path) -> list[str]:
    """``ls-files --stage`` with every checkout-supplied program disabled.

    The same hardening ``kew.worktree`` applies to its own reads of an
    agent-written tree, spelled here rather than imported from it: that module
    sits above the dispatch layer this one is reached from, and importing it
    would route the sandbox stack back up through it (``lint-imports``). What
    cannot be duplicated is the git ENVIRONMENT, so that is shared
    (:func:`kew.publication_apply.trusted_git_env`) — an inherited ``GIT_DIR``
    would answer about an entirely different repository.
    """
    return [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(root),
        "ls-files",
        "--stage",
        "-z",
    ]


def _index_read_env() -> dict[str, str]:
    """The git environment the index read runs under: no ambient redirects."""
    return trusted_git_env(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
    )


def _index_entry(root: Path, record: bytes) -> tuple[str, tuple[str, int]] | None:
    """One ``ls-files --stage`` record as (path, (index mode, disk mode)).

    None covers every record this module has nothing to do with: the trailing
    empty one, a mode it does not restore, a path that does not stay inside
    the tree, and an entry whose file is absent or is not a regular file.
    """
    if not record:
        return None
    meta, _, raw_path = record.partition(b"\t")
    mode = meta.split(b" ")[0].decode("ascii", "replace")
    if mode not in _RESTORABLE_INDEX_MODES or not raw_path:
        return None
    relative = os.fsdecode(raw_path)
    if _escapes_tree(root, relative):
        return None
    try:
        on_disk = (root / relative).lstat().st_mode
    except OSError:
        return None
    if not stat.S_ISREG(on_disk):
        return None
    return relative, (mode, stat.S_IMODE(on_disk))


def _escapes_tree(root: Path, relative: str) -> bool:
    """Whether ``root / relative`` names something outside the realized tree.

    Deliberately conservative: a symlink that points back INSIDE the tree is
    refused too. The cost of refusing one is the mode of one file not being
    restored; the cost of allowing one is a chmod anywhere the gateway's
    transfer could aim a link.
    """
    parts = PurePosixPath(relative).parts
    if os.path.isabs(relative) or ".." in parts:
        return True
    walked = root
    for part in parts[:-1]:
        walked = walked / part
        if walked.is_symlink():
            return True
    return False


def _apply_index_modes(
    root: Path, indexed: dict[str, tuple[str, int]]
) -> tuple[str, ...]:
    """Chmod every entry to its index mode; return the paths actually changed.

    Every key here came through :func:`_escapes_tree`, so the ``chmod`` — which
    does follow symlinks — is applied to a path whose parents are real
    directories under *root* and whose last component was ``lstat``\\ ed as a
    regular file.
    """
    repaired: list[str] = []
    for relative, (index_mode, current) in sorted(indexed.items()):
        wanted = _mode_for_index(current, index_mode)
        if wanted == current:
            continue
        try:
            (root / relative).chmod(wanted)
        except OSError as exc:
            logger.warning(
                "the mode of %s could not be restored (%s); it keeps the one "
                "the download gave it",
                root / relative,
                exc,
            )
            continue
        if len(repaired) < MAX_RECORDED_MODE_REPAIRS:
            repaired.append(relative)
    return tuple(repaired)


def _mode_for_index(current: int, index_mode: str) -> int:
    """*current* with its execute bits set to what *index_mode* says.

    Execute follows READ, which is how git spells a mode change: a file
    readable only by its owner stays that way and gains ``u+x`` alone, rather
    than being widened to ``0o755`` by a repair nobody asked for.
    """
    if index_mode == EXECUTABLE_INDEX_MODE:
        return current | ((current & _READ_BITS) >> 2)
    return current & ~_EXECUTE_BITS


def collect_denials(client: OpenShellClient, name: str) -> tuple[str, ...]:
    """The sandbox's denial events, read while the sandbox still exists."""
    try:
        text = client.logs(name)
    except OpenShellError as exc:
        logger.warning(
            "openshell sandbox %s logs could not be read (%s); this run keeps "
            "no record of what the gateway denied it",
            name,
            exc,
        )
        return ()
    return denial_events(text)


def denial_events(text: str) -> tuple[str, ...]:
    """The lines of a sandbox log that read as the gateway denying something.

    Credentials are redacted on the way out.
    """
    found: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or not any(marker in line.casefold() for marker in DENIAL_MARKERS):
            continue
        found.append(redact_credentials(line)[:MAX_DENIAL_LINE_CHARS])
        if len(found) == MAX_DENIAL_EVENTS:
            break
    return tuple(found)


def _bounded_text(stderr: bytes) -> str:
    """A short, redacted rendering of a failed plumbing call's stderr."""
    return redact_credentials(
        stderr.decode("utf-8", "replace").strip()[:MAX_DENIAL_LINE_CHARS]
    )
