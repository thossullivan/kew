"""Reading the container's artifact as opaque bytes.

The broker's rule is that **the host never points git at an agent-writable
directory**, and never lets an agent-chosen name decide where the host writes.
Extraction therefore happens inside the container, which produces an artifact;
this module is the host's reader for it.

## Layout

    <artifact>/manifest.json      {"scope": "workspace", "base": "<sha>",
                                   "entries": [...], "deletions": [...]}
    <artifact>/blobs/<sha256>     file content, addressed by its own hash
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat as stat_module
from dataclasses import dataclass
from pathlib import Path

from kew.publication_filter import ALLOWED_MODES, ManifestEntry

__all__ = [
    "PACKAGE_DIGEST_VERSION",
    "Artifact",
    "ArtifactRejected",
    "package_digest",
    "read_artifact",
]

MANIFEST_NAME = "manifest.json"
BLOBS_DIR = "blobs"

#: What a package digest COVERS. Bump it whenever the preimage changes shape,
#: so a digest computed under the old rules can never be read as one computed
#: under the new ones.
PACKAGE_DIGEST_VERSION = 1
_DIGEST_PREFIX = "sha256:"

#: The scope a producer declares when the package spans the whole workspace —
#: committed, staged, unstaged and untracked work as one state.
WORKSPACE_SCOPE = "workspace"
KNOWN_SCOPES = frozenset({WORKSPACE_SCOPE})

# The only filename shape this module will open inside blobs/.
_BLOB_NAME = re.compile(r"[0-9a-f]{64}")
_SHA1_OR_SHA256 = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_BLOB_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
_HASH_CHUNK = 1024 * 1024


class ArtifactRejected(Exception):
    """The artifact is not well-formed. Never a partial read — always total."""


@dataclass(frozen=True)
class Artifact:
    """A verified artifact. Every blob's digest has been recomputed by the host."""

    base_sha: str
    entries: tuple[ManifestEntry, ...]
    blobs_dir: Path
    #: Paths the agent REMOVED. These paths are still attacker-controlled and
    #: get exactly the same path rules as an entry.
    deletions: tuple[str, ...] = ()
    #: What the producer says the package covers, or ``None`` from a producer
    #: that declares nothing. An EMPTY package must declare
    #: :data:`WORKSPACE_SCOPE`.
    scope: str | None = None
    #: Untracked dependency-install directories (``node_modules``, ``.venv``)
    #: the host walker did not enter. Not part of the manifest: only the host
    #: walker sets it.
    omitted_dependency_directories: tuple[str, ...] = ()
    #: Untracked paths the BASE commit's ``.gitignore`` files ignore, which the
    #: host walker left out: a directory it did not enter, or a single file.
    #: Not part of the manifest: only the host walker sets it.
    omitted_ignored_paths: tuple[str, ...] = ()
    #: Untracked directories that are themselves a git worktree or repository
    #: — they hold a ``.git`` git would open as one — which the host walker did
    #: not enter. Not part of the manifest: only the host walker sets it.
    omitted_nested_repositories: tuple[str, ...] = ()

    def content(self, entry: ManifestEntry) -> bytes:
        """The bytes for *entry*, opened by DIGEST — never by its path."""
        return _read_blob(self.blobs_dir, entry.sha256)

    def text_for(self, path: str) -> str:
        """UTF-8 text for the entry at *path*, for the filter's content checks."""
        for entry in self.entries:
            if entry.path == path:
                return self.content(entry).decode("utf-8", errors="strict")
        raise ArtifactRejected(f"no artifact entry for {path!r}")


def _open_regular(path: Path, what: str, *, dir_fd: int | None = None) -> int:
    """Open *path* and prove from the DESCRIPTOR that it is a regular file.

    Checking the path with ``lstat`` and then opening it separately decides on
    one object and reads another.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        raise ArtifactRejected(f"{what} could not be opened: {exc}") from exc
    try:
        if not stat_module.S_ISREG(os.fstat(fd).st_mode):
            raise ArtifactRejected(f"{what} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_manifest_bytes(artifact_dir: Path) -> bytes:
    """The manifest's bytes, size-bounded from the descriptor that is read."""
    fd = _open_regular(artifact_dir / MANIFEST_NAME, MANIFEST_NAME)
    try:
        size = os.fstat(fd).st_size
        if size > MAX_MANIFEST_BYTES:
            raise ArtifactRejected(
                f"{MANIFEST_NAME} is {size} bytes (limit {MAX_MANIFEST_BYTES})"
            )
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        return fh.read(MAX_MANIFEST_BYTES + 1)


def _open_blobs_dir(artifact_dir: Path) -> int:
    """A descriptor for ``blobs/``, so later opens cannot be re-routed."""
    try:
        fd = os.open(
            artifact_dir / BLOBS_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError as exc:
        raise ArtifactRejected(f"{BLOBS_DIR}/ could not be opened: {exc}") from exc
    return fd


def _open_blob(blobs_dir: Path | int, digest: str) -> tuple[int, int]:
    """Open one blob and prove it is a bounded regular file. Returns (fd, size)."""
    if not _BLOB_NAME.fullmatch(digest):
        raise ArtifactRejected(f"blob name {digest!r} is not a sha256 digest")
    if isinstance(blobs_dir, int):
        fd = _open_regular(Path(digest), f"blob {digest}", dir_fd=blobs_dir)
    else:
        fd = _open_regular(blobs_dir / digest, f"blob {digest}")
    size = os.fstat(fd).st_size
    if size > MAX_BLOB_BYTES:
        os.close(fd)
        raise ArtifactRejected(
            f"blob {digest} is {size} bytes (limit {MAX_BLOB_BYTES})"
        )
    return fd, size


def _read_blob(blobs_dir: Path, digest: str) -> bytes:
    """The blob's bytes, re-verified against *digest* on every read."""
    fd, _size = _open_blob(blobs_dir, digest)
    with os.fdopen(fd, "rb") as fh:
        payload = fh.read(MAX_BLOB_BYTES + 1)
    if len(payload) > MAX_BLOB_BYTES:
        raise ArtifactRejected(f"blob {digest} grew past {MAX_BLOB_BYTES} bytes")
    actual = hashlib.sha256(payload).hexdigest()
    if actual != digest:
        raise ArtifactRejected(f"blob {digest!r} now hashes to {actual!r}")
    return payload


def _digest_of(blobs_dir: Path | int, digest: str) -> tuple[str, int]:
    """Recompute a blob's digest, streaming and BOUNDED."""
    fd, _size = _open_blob(blobs_dir, digest)
    hasher = hashlib.sha256()
    read = 0
    with os.fdopen(fd, "rb") as fh:
        while chunk := fh.read(_HASH_CHUNK):
            read += len(chunk)
            if read > MAX_BLOB_BYTES:
                raise ArtifactRejected(
                    f"blob {digest} exceeded {MAX_BLOB_BYTES} bytes while being read"
                )
            hasher.update(chunk)
    return hasher.hexdigest(), read


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ArtifactRejected(message)


def _parse_entry(raw: object, index: int) -> ManifestEntry:
    """One manifest row, with every field's TYPE checked."""
    _require(isinstance(raw, dict), f"entry {index} is not an object")
    assert isinstance(raw, dict)
    path, mode, sha256 = raw.get("path"), raw.get("mode"), raw.get("sha256")
    _require(isinstance(path, str) and path != "", f"entry {index} has no path")
    _require(
        isinstance(mode, str) and mode in ALLOWED_MODES,
        f"entry {index} has mode {mode!r}",
    )
    _require(
        isinstance(sha256, str) and bool(_BLOB_NAME.fullmatch(sha256)),
        f"entry {index} has no sha256 digest",
    )
    assert isinstance(path, str) and isinstance(mode, str) and isinstance(sha256, str)
    return ManifestEntry(path=path, mode=mode, sha256=sha256)


def _parse_deletions(document: dict[str, object]) -> tuple[str, ...]:
    """The removed paths, absent-means-empty for artifacts that delete nothing."""
    raw = document.get("deletions", [])
    _require(isinstance(raw, list), "manifest 'deletions' is not a list")
    assert isinstance(raw, list)
    _require(len(raw) <= MAX_ENTRIES, f"manifest deletes more than {MAX_ENTRIES} paths")
    for index, path in enumerate(raw):
        _require(
            isinstance(path, str) and path != "",
            f"deletion {index} is not a path",
        )
    return tuple(raw)


def _parse_scope(
    document: dict[str, object],
    entries: tuple[ManifestEntry, ...],
    deletions: tuple[str, ...],
) -> str | None:
    """What the producer says it covered, and whether silence is admissible."""
    raw = document.get("scope")
    if raw is not None:
        _require(
            isinstance(raw, str) and raw in KNOWN_SCOPES,
            f"manifest 'scope' is {raw!r}",
        )
    if not entries and not deletions:
        _require(
            raw == WORKSPACE_SCOPE,
            "an empty package must declare that it covers the whole workspace; "
            f"this one declares {raw!r}, so it cannot be read as a no-change",
        )
    assert raw is None or isinstance(raw, str)
    return raw


def _parse_manifest(
    payload: bytes,
) -> tuple[str, tuple[ManifestEntry, ...], tuple[str, ...], str | None]:
    _require(
        len(payload) <= MAX_MANIFEST_BYTES, f"{MANIFEST_NAME} exceeds the size limit"
    )
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ArtifactRejected(
            f"{MANIFEST_NAME} is not valid UTF-8 JSON: {exc}"
        ) from exc

    _require(isinstance(document, dict), f"{MANIFEST_NAME} is not an object")
    assert isinstance(document, dict)
    base = document.get("base")
    _require(
        isinstance(base, str) and bool(_SHA1_OR_SHA256.fullmatch(base)),
        "manifest 'base' is not a commit id",
    )
    rows = document.get("entries")
    _require(isinstance(rows, list), "manifest 'entries' is not a list")
    assert isinstance(rows, list) and isinstance(base, str)
    _require(len(rows) <= MAX_ENTRIES, f"manifest has more than {MAX_ENTRIES} entries")

    entries = tuple(_parse_entry(row, i) for i, row in enumerate(rows))
    deletions = _parse_deletions(document)
    return base, entries, deletions, _parse_scope(document, entries, deletions)


def _verify_blobs(artifact_dir: Path, entries: tuple[ManifestEntry, ...]) -> None:
    """Every entry has a blob whose ACTUAL digest matches, and nothing is spare."""
    blobs_fd = _open_blobs_dir(artifact_dir)
    try:
        referenced = {e.sha256 for e in entries}
        _reject_spare_blobs(blobs_fd, referenced)
        sizes = _verify_referenced(blobs_fd, referenced)
    finally:
        os.close(blobs_fd)
    total = sum(sizes[e.sha256] for e in entries)
    _require(
        total <= MAX_TOTAL_BYTES,
        f"artifact expands to {total} bytes of content (limit {MAX_TOTAL_BYTES})",
    )


def _reject_spare_blobs(blobs_fd: int, referenced: set[str]) -> None:
    """Refuse the first unreferenced name, without listing the directory first."""
    try:
        with os.scandir(blobs_fd) as listing:
            for count, item in enumerate(listing, start=1):
                if item.name not in referenced:
                    raise ArtifactRejected(
                        f"blob {item.name!r} is not referenced by the manifest"
                    )
                _require(
                    count <= MAX_ENTRIES,
                    f"{BLOBS_DIR}/ holds more than {MAX_ENTRIES} files",
                )
    except OSError as exc:
        raise ArtifactRejected(f"{BLOBS_DIR}/ could not be read: {exc}") from exc


def _verify_referenced(blobs_fd: int, referenced: set[str]) -> dict[str, int]:
    """Hash each referenced blob ONCE and keep its verified size."""
    sizes: dict[str, int] = {}
    for digest in sorted(referenced):
        actual, size = _digest_of(blobs_fd, digest)
        _require(actual == digest, f"blob {digest!r} hashes to {actual!r}")
        sizes[digest] = size
    return sizes


def package_digest(artifact: Artifact) -> str:
    """A ``sha256:<hex>`` name for exactly the work *artifact* carries."""
    preimage = json.dumps(
        [
            PACKAGE_DIGEST_VERSION,
            artifact.scope,
            artifact.base_sha,
            sorted([e.path, e.mode, e.sha256] for e in artifact.entries),
            sorted(artifact.deletions),
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return _DIGEST_PREFIX + hashlib.sha256(preimage.encode("utf-8")).hexdigest()


def read_artifact(artifact_dir: Path) -> Artifact:
    """Read and verify the container's artifact. Raises on anything malformed.

    Verification is TOTAL: a single bad entry refuses the artifact rather than
    yielding a usable subset. The result still has to go through
    :func:`kew.publication_filter.filter_manifest` — this establishes that the
    artifact is well-formed and internally honest, not that its paths are safe
    to write.
    """
    base, entries, deletions, scope = _parse_manifest(
        _read_manifest_bytes(artifact_dir)
    )
    blobs_dir = artifact_dir / BLOBS_DIR
    _verify_blobs(artifact_dir, entries)
    return Artifact(
        base_sha=base,
        entries=entries,
        blobs_dir=blobs_dir,
        deletions=deletions,
        scope=scope,
    )
