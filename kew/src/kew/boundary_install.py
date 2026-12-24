"""Install the native ``kew-boundary`` verifier from a GitHub release or a directory.

The installer resolves the host's release target, reads the release's
``kew-boundary-SHA256SUMS.txt`` and the target's ``kew-boundary-<target>.tar.gz``
(downloaded, or read from an offline directory), and refuses anything it cannot
verify: an unsupported platform, a malformed checksum file, a missing entry, a
digest mismatch, an oversized archive, or a tarball holding anything other than
one regular ``kew-boundary`` file. The binary is written next to its destination,
made ``0755``, answered ``--version`` through :mod:`kew.subprocess_utils`, and only
then moved into place with ``os.replace``.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import logging
import os
import platform
import re
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO

import kew
from kew.subprocess_utils import pin_current_executable, run_pinned

_logger = logging.getLogger(__name__)

BINARY_NAME = "kew-boundary"
SUMS_NAME = "kew-boundary-SHA256SUMS.txt"
RELEASE_BASE_URL = "https://github.com/thossullivan/kew/releases/download"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_BINARY_BYTES = 128 * 1024 * 1024
MAX_SUMS_BYTES = 64 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60.0
VERSION_TIMEOUT_SECONDS = 15.0

_TARGETS: dict[tuple[str, str], str] = {
    ("darwin", "arm64"): "darwin-arm64",
    ("darwin", "aarch64"): "darwin-arm64",
    ("linux", "x86_64"): "linux-x86_64",
    ("linux", "amd64"): "linux-x86_64",
    ("linux", "aarch64"): "linux-aarch64",
    ("linux", "arm64"): "linux-aarch64",
}
_SUMS_LINE = re.compile(r"([0-9a-f]{64}) [ *]([A-Za-z0-9][A-Za-z0-9._-]*)")
_RELEASE_VERSION = re.compile(r"\d+\.\d+\.\d+")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_APPLEDOUBLE_NAME = f"._{BINARY_NAME}"


class BoundaryInstallError(Exception):
    """The install could not run: a platform, input, network or file problem."""

    exit_code = 2


class BoundaryInstallRefused(BoundaryInstallError):
    """The install ran and refused what it was given: it failed verification."""

    exit_code = 1


@dataclass(frozen=True)
class BoundaryInstall:
    """What one successful install placed, where it came from, and its digest."""

    path: Path
    version: str
    target: str
    archive_sha256: str
    source: str

    def to_dict(self) -> dict[str, str]:
        """The install as JSON-ready strings."""
        return {
            "path": str(self.path),
            "version": self.version,
            "target": self.target,
            "archive_sha256": self.archive_sha256,
            "source": self.source,
        }


def default_dest() -> Path:
    """The default install path, ``~/.local/bin/kew-boundary``."""
    return Path.home() / ".local" / "bin" / BINARY_NAME


def host_target(system: str | None = None, machine: str | None = None) -> str:
    """The release target for this host (or the given ``system``/``machine``).

    Raises :class:`BoundaryInstallError` for any platform no release is built for.
    """
    os_name = (platform.system() if system is None else system).lower()
    arch = (platform.machine() if machine is None else machine).lower()
    target = _TARGETS.get((os_name, arch))
    if target is None:
        supported = ", ".join(sorted(set(_TARGETS.values())))
        raise BoundaryInstallError(
            f"no kew-boundary release for {os_name or '?'}/{arch or '?'}; "
            f"published targets: {supported}"
        )
    return target


def archive_name(target: str) -> str:
    """The release asset name of ``target``'s archive."""
    return f"{BINARY_NAME}-{target}.tar.gz"


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``sha256sum`` output into ``{file name: lowercase hex digest}``.

    Every line must be a 64-character lowercase digest, a space, a text (space)
    or binary (``*``) marker and a bare file name. Raises
    :class:`BoundaryInstallRefused` on an empty file, any other line, or a name
    listed twice.
    """
    sums: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        match = _SUMS_LINE.fullmatch(line)
        if match is None:
            raise BoundaryInstallRefused(f"{SUMS_NAME} line {number} is malformed")
        digest, name = match.groups()
        if name in sums:
            raise BoundaryInstallRefused(f"{SUMS_NAME} lists {name} twice")
        sums[name] = digest
    if not sums:
        raise BoundaryInstallRefused(f"{SUMS_NAME} is empty")
    return sums


def _bounded_read(stream: IO[bytes], limit: int, what: str) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise BoundaryInstallRefused(f"{what} is larger than {limit} bytes")
    return data


def _read_local(path: Path, limit: int) -> bytes:
    try:
        if path.stat().st_size > limit:
            raise BoundaryInstallRefused(f"{path} is larger than {limit} bytes")
        with path.open("rb") as handle:
            return _bounded_read(handle, limit, str(path))
    except OSError as exc:
        raise BoundaryInstallError(f"cannot read {path}: {exc}") from exc


def _is_loopback(host: str) -> bool:
    return host in _LOOPBACK_HOSTS


def _check_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and _is_loopback(parts.hostname or ""):
        return
    raise BoundaryInstallError(f"refusing to download over {parts.scheme!r}: {url}")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to a URL :func:`_check_url` accepts."""

    def redirect_request(  # type: ignore[no-untyped-def]
        self, req, fp, code, msg, headers, newurl
    ):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str, limit: int) -> bytes:
    _check_url(url)
    opener = urllib.request.build_opener(_CheckedRedirects)
    try:
        with opener.open(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:  # nosec B310 — scheme checked by _check_url
            declared = response.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and int(declared) > limit:
                raise BoundaryInstallRefused(f"{url} is larger than {limit} bytes")
            return _bounded_read(response, limit, url)
    except (urllib.error.URLError, OSError) as exc:
        raise BoundaryInstallError(f"cannot download {url}: {exc}") from exc


def _verify_digest(data: bytes, expected: str, name: str) -> str:
    observed = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(observed, expected):
        raise BoundaryInstallRefused(
            f"SHA-256 mismatch for {name}: expected {expected}, got {observed}"
        )
    return observed


def _check_member(member: tarfile.TarInfo) -> None:
    path = PurePosixPath(member.name)
    if path.is_absolute() or ".." in path.parts:
        raise BoundaryInstallRefused(
            f"archive member has an unsafe path: {member.name}"
        )
    if member.issym():
        raise BoundaryInstallRefused(f"archive member is a symlink: {member.name}")
    if member.islnk():
        raise BoundaryInstallRefused(f"archive member is a hardlink: {member.name}")
    if not member.isreg():
        raise BoundaryInstallRefused(f"archive member is non-regular: {member.name}")
    if path.parts not in ((BINARY_NAME,), (_APPLEDOUBLE_NAME,)):
        raise BoundaryInstallRefused(
            f"archive holds an unexpected member: {member.name}"
        )
    if member.size > MAX_BINARY_BYTES:
        raise BoundaryInstallRefused(
            f"{BINARY_NAME} is larger than {MAX_BINARY_BYTES} bytes"
        )


def extract_binary(archive: bytes) -> bytes:
    """Return the bytes of the single regular ``kew-boundary`` file in ``archive``.

    A regular ``._kew-boundary`` member (macOS ``tar`` metadata) is skipped,
    never extracted. Raises :class:`BoundaryInstallRefused` for an unreadable
    tarball, any other member that is not that one regular file, or a tarball
    without it.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
            return _read_single_binary(bundle)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BoundaryInstallRefused(
            f"archive is not a readable tar.gz: {exc}"
        ) from exc


def _read_single_binary(bundle: tarfile.TarFile) -> bytes:
    found: tarfile.TarInfo | None = None
    for member in bundle:
        _check_member(member)
        if PurePosixPath(member.name).name == _APPLEDOUBLE_NAME:
            continue
        if found is not None:
            raise BoundaryInstallRefused(f"archive holds {BINARY_NAME} twice")
        found = member
    if found is None:
        raise BoundaryInstallRefused(f"archive does not hold {BINARY_NAME}")
    handle = bundle.extractfile(found)
    if handle is None:
        raise BoundaryInstallRefused(f"archive member {BINARY_NAME} is unreadable")
    return _bounded_read(handle, MAX_BINARY_BYTES, BINARY_NAME)


def _probe_version(path: Path) -> str:
    try:
        proc = run_pinned(
            pin_current_executable(path),
            ["--version"],
            check=False,
            timeout=VERSION_TIMEOUT_SECONDS,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise BoundaryInstallRefused(
            f"{BINARY_NAME} --version could not run: {exc}"
        ) from exc
    version = proc.stdout.strip()
    if proc.returncode != 0 or not version:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise BoundaryInstallRefused(f"{BINARY_NAME} --version failed: {detail}")
    return version.splitlines()[0]


def _check_dest(dest: Path, *, force: bool) -> None:
    if dest.is_dir():
        raise BoundaryInstallError(f"{dest} is a directory")
    if (dest.exists() or dest.is_symlink()) and not force:
        raise BoundaryInstallError(f"{dest} already exists; pass --force to replace it")


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _logger.warning("could not remove temporary %s: %s", path, exc)


def _place_binary(binary: bytes, dest: Path, *, force: bool) -> str:
    """Write, probe and atomically move ``binary`` to ``dest``; return its version."""
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{BINARY_NAME}-", dir=dest.parent)
    except OSError as exc:
        raise BoundaryInstallError(f"cannot write into {dest.parent}: {exc}") from exc
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(binary)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o755)  # noqa: E501  # nosec B103  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions — an installed executable
        version = _probe_version(temp)
        _check_dest(dest, force=force)
        os.replace(temp, dest)
    except OSError as exc:
        _discard(temp)
        raise BoundaryInstallError(f"cannot install {dest}: {exc}") from exc
    except BaseException:
        _discard(temp)
        raise
    return version


def _release_inputs(
    version: str, name: str, base_url: str, limit: int
) -> tuple[bytes, bytes, str]:
    if _RELEASE_VERSION.fullmatch(version) is None:
        raise BoundaryInstallError(
            f"kew {version} has no matching release; pass --version X.Y.Z"
        )
    root = f"{base_url.rstrip('/')}/v{version}"
    archive_url = f"{root}/{name}"
    sums = _download(f"{root}/{SUMS_NAME}", MAX_SUMS_BYTES)
    return sums, _download(archive_url, limit), archive_url


def _local_inputs(from_dir: Path, name: str, limit: int) -> tuple[bytes, bytes, str]:
    sums = _read_local(from_dir / SUMS_NAME, MAX_SUMS_BYTES)
    return sums, _read_local(from_dir / name, limit), str(from_dir)


def _decode_sums(raw: bytes) -> dict[str, str]:
    try:
        return parse_sha256sums(raw.decode("ascii"))
    except UnicodeDecodeError as exc:
        raise BoundaryInstallRefused(f"{SUMS_NAME} is not ASCII text") from exc


def install_boundary(
    *,
    version: str | None = None,
    dest: Path | None = None,
    from_dir: Path | None = None,
    force: bool = False,
    base_url: str = RELEASE_BASE_URL,
    target: str | None = None,
    max_archive_bytes: int = MAX_ARCHIVE_BYTES,
) -> BoundaryInstall:
    """Install a verified ``kew-boundary`` and return what was installed.

    Reads from ``from_dir`` when given, otherwise downloads release ``version``
    (default: this kew's version) from ``base_url``. ``dest`` defaults to
    :func:`default_dest` and is replaced only with ``force``. Raises
    :class:`BoundaryInstallRefused` when verification fails and
    :class:`BoundaryInstallError` when the install cannot run; nothing is left
    at ``dest`` in either case.
    """
    resolved_target = target or host_target()
    destination = (dest or default_dest()).expanduser()
    _check_dest(destination, force=force)
    name = archive_name(resolved_target)
    if from_dir is not None:
        raw_sums, archive, source = _local_inputs(from_dir, name, max_archive_bytes)
    else:
        raw_sums, archive, source = _release_inputs(
            version or kew.__version__, name, base_url, max_archive_bytes
        )
    expected = _decode_sums(raw_sums).get(name)
    if expected is None:
        raise BoundaryInstallRefused(f"{SUMS_NAME} has no checksum entry for {name}")
    digest = _verify_digest(archive, expected, name)
    installed_version = _place_binary(extract_binary(archive), destination, force=force)
    return BoundaryInstall(
        path=destination,
        version=installed_version,
        target=resolved_target,
        archive_sha256=digest,
        source=source,
    )
