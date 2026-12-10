"""What may be applied into a host-owned clone, and what must not.

**Reject loudly, never silently drop.** That rule is enforced structurally
rather than by convention: a verdict with any rejection has no readable set of
approved entries — :meth:`FilterVerdict.approved` raises.

**Publication scope** is the one place an entry leaves without a rejection:
untracked writes beneath a generated-cache directory (``__pycache__``,
``.mypy_cache`` and similar), and untracked dependency installs (a
``node_modules`` or ``.venv`` directory the destination tracks nothing in) are
not work and are not published.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

__all__ = [
    "FilterVerdict",
    "Flag",
    "ManifestEntry",
    "PublicationRefused",
    "ReviewRequired",
    "Rejection",
    "filter_artifact",
    "filter_manifest",
    "collision_refusals",
    "is_untracked_dependency_directory",
    "path_shape_refusal",
    "tracked_path_keys",
]

# The only two things a publication may contain: a regular file, executable or
# not.
MODE_FILE = "100644"
MODE_EXECUTABLE = "100755"
ALLOWED_MODES = frozenset({MODE_FILE, MODE_EXECUTABLE})

# git's own name for a mode we recognise, used only to make the refusal legible.
_MODE_NAMES = {
    "120000": "a symlink",
    "160000": "a gitlink (submodule)",
    "040000": "a directory entry",
    "100664": "a file with a non-canonical mode",
}

# The 8.3 short-name alias for ``.git`` on Windows filesystems (``GIT~1``).
_SHORT_NAME_GIT = re.compile(r"^git~[0-9]+$")

# Code points HFS+ IGNORES when comparing filenames — so on macOS every one of
# these spellings of ".git" opens the real .git directory. Taken from git's own
# `next_hfs_char` (utf8.c), which backs `core.protectHFS`.
_HFS_IGNORABLE = dict.fromkeys(
    [
        0x200C,  # zero width non-joiner
        0x200D,  # zero width joiner
        0x200E,  # left-to-right mark
        0x200F,  # right-to-left mark
        0x202A,  # left-to-right embedding
        0x202B,  # right-to-left embedding
        0x202C,  # pop directional formatting
        0x202D,  # left-to-right override
        0x202E,  # right-to-left override
        0x206A,  # inhibit symmetric swapping
        0x206B,  # activate symmetric swapping
        0x206C,  # inhibit arabic form shaping
        0x206D,  # activate arabic form shaping
        0x206E,  # national digit shapes
        0x206F,  # nominal digit shapes
        0xFEFF,  # zero width no-break space / BOM
    ]
)

# Paths that are not attacks but ARE code the repository executes later, with
# the repository's own credentials. This list is POLICY, not a boundary.
_REVIEW_PREFIXES = (
    ".github/workflows/",
    ".github/actions/",
    ".circleci/",
    ".gitlab/",
    ".buildkite/",
)
# Editor and dev-container config, which the editor runs when the checkout is
# opened. Matched as whole path components at ANY depth.
_EDITOR_DIRS = frozenset({".vscode", ".idea", ".devcontainer"})
# The single-file form of `.devcontainer/devcontainer.json`.
_EDITOR_BASENAMES = frozenset({".devcontainer.json"})
_EDITOR_SUFFIXES = (".code-workspace",)
# Git hook directories, at any depth: husky's, and the `.githooks/` a
# `core.hooksPath` commonly names. A subproject keeps its own.
_HOOK_DIRS = frozenset({".husky", ".githooks"})
# Cargo's config, which every build reads for runners, rustc wrappers and
# linkers, in every ancestor of the build directory — so at any depth, under
# the legacy name and the current one.
_REVIEW_TOOL_TAILS = frozenset({(".cargo", "config.toml"), (".cargo", "config")})
# Makefile fragments an `include` pulls into every make run.
_REVIEW_SUFFIXES = (".mk",)
# `Dockerfile.dev`, `Dockerfile-dev`, `Dockerfile_prod`, `api.Dockerfile`,
# `Containerfile` — the same image recipe under the names docker and podman
# both accept. A source module or document named for one is not a recipe.
_IMAGE_RECIPE = re.compile(
    r"^(?:docker|container)file(?:[-_.].+)?$|\.(?:docker|container)file$"
)
_NOT_AN_IMAGE_RECIPE = re.compile(r"\.(?:py|md|rst|txt|ts|js|json)$")
_REVIEW_BASENAMES = frozenset(
    {
        ".pre-commit-config.yaml",
        ".pre-commit-config.yml",
        ".gitlab-ci.yml",
        "azure-pipelines.yml",
        "jenkinsfile",
        ".travis.yml",
        "bitbucket-pipelines.yml",
        "conftest.py",
        "makefile",
        "package.json",
        "setup.py",
        "setup.cfg",
        # An in-tree build backend runs at install time.
        "pyproject.toml",
        ".envrc",
        # Build scripts, task runners and image recipes. An `.npmrc`
        # can name the registry and the scripts' shell for every install.
        "build.rs",
        "noxfile.py",
        "tox.ini",
        "justfile",
        ".justfile",
        ".npmrc",
        "gnumakefile",
        "bsdmakefile",
        "taskfile.yml",
        "taskfile.yaml",
        # Package-manager config read on every install: yarn's can name a
        # `yarnPath` binary or plugins, pnpm's runs hooks on resolution.
        ".yarnrc.yml",
        ".yarnrc",
        ".pnpmfile.cjs",
        "bunfig.toml",
        # Git hook managers, whose config IS the hook commands.
        "lefthook.yml",
        "lefthook.yaml",
        ".lefthook.yml",
        ".lefthook.yaml",
        ".overcommit.yml",
        # Toolchain pins and tasks an activated shell or a build resolves.
        ".mise.toml",
        "mise.toml",
        ".tool-versions",
        "rust-toolchain.toml",
        "rust-toolchain",
        # pytest's `addopts` can load a plugin or a conftest from anywhere.
        "pytest.ini",
        # Compose builds images and mounts the host into containers.
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
    }
)

# The verification hosts' provisioning: the recipe that installs the toolchain
# on a fresh host, and the scanner pins that CI, the image gate and
# that recipe all read from one file.
_REVIEW_PROVISION_PREFIXES = ("kew/src/kew/hosts/provision/",)

# Win32 resolves these stems to DEVICES, with or without an extension, so a
# file named CON or NUL.txt is not a regular file there at all.
_DOS_DEVICES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{n}" for n in range(1, 10)}
    | {f"lpt{n}" for n in range(1, 10)}
)

_DRIVER_ATTRIBUTE = re.compile(r"(?:^|\s)(?:filter|diff|merge)\s*=", re.MULTILINE)

# git ignores a line whose first non-blank character is '#'.
_GITATTRIBUTES_COMMENT = re.compile(r"^\s*#.*$", re.MULTILINE)

# These directories contain local analysis output, not source work.
_GENERATED_CACHE_DIRECTORIES = frozenset(
    {
        ".mypy_cache",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
        ".import_linter_cache",
    }
)

# Directories a package manager fills from a lockfile (`npm ci`, `uv sync`).
_DEPENDENCY_INSTALL_DIRECTORIES = frozenset({"node_modules", ".venv"})


@dataclass(frozen=True)
class ManifestEntry:
    """One file the container claims the agent produced.

    ``sha256`` is the host's hash over the artifact bytes, not the container's
    claim about them — this module never verifies it.
    """

    path: str
    mode: str
    sha256: str = ""


@dataclass(frozen=True)
class Rejection:
    """A refusal. ``rule`` is stable and machine-readable; ``detail`` is prose."""

    path: str
    rule: str
    detail: str


@dataclass(frozen=True)
class Flag:
    """Not a refusal — a stop for human judgement."""

    path: str
    reason: str


class ReviewRequired(Exception):
    """Raised when a flagged publication is read without acknowledging the flags."""

    def __init__(self, flags: tuple[Flag, ...]) -> None:
        self.flags = flags
        listed = "; ".join(f"{f.path}: {f.reason}" for f in flags[:5])
        more = "" if len(flags) <= 5 else f" (and {len(flags) - 5} more)"
        super().__init__(f"publication needs human review — {listed}{more}")


class PublicationRefused(Exception):
    """Raised when approved entries are read from a verdict that refused."""

    def __init__(self, rejections: tuple[Rejection, ...]) -> None:
        self.rejections = rejections
        listed = "; ".join(f"{r.path}: {r.detail}" for r in rejections[:5])
        more = "" if len(rejections) <= 5 else f" (and {len(rejections) - 5} more)"
        super().__init__(f"publication refused — {listed}{more}")


@dataclass(frozen=True)
class FilterVerdict:
    """The outcome of filtering one manifest.

    There is no attribute holding "the entries that passed". The only way to read
    them is :meth:`approved`, which refuses when anything was rejected.
    """

    _approved: tuple[ManifestEntry, ...] = field(default_factory=tuple)
    _deletions: tuple[str, ...] = field(default_factory=tuple)
    rejections: tuple[Rejection, ...] = field(default_factory=tuple)
    flags: tuple[Flag, ...] = field(default_factory=tuple)

    @property
    def refused(self) -> bool:
        return bool(self.rejections)

    @property
    def needs_human(self) -> bool:
        """Nothing is wrong, but something here executes later. Ask a person."""
        return bool(self.flags)

    @property
    def review_required(self) -> bool:
        """Work a person can clear — never a refusal, which nobody can."""
        return bool(self.flags) and not self.rejections

    def review_reasons(self) -> tuple[str, ...]:
        """One stable ``path: reason`` line per flag, oldest-first."""
        return tuple(f"{flag.path}: {flag.reason}" for flag in self.flags)

    def refusal_reasons(self) -> tuple[str, ...]:
        """One stable ``path: detail`` line per rejection, oldest-first."""
        return tuple(f"{r.path}: {r.detail}" for r in self.rejections)

    def _gate(self, *, reviewed: bool) -> None:
        """The one place either hold is enforced, for both accessors."""
        if self.rejections:
            raise PublicationRefused(self.rejections)
        if self.flags and not reviewed:
            raise ReviewRequired(self.flags)

    def approved(self, *, reviewed: bool = False) -> tuple[ManifestEntry, ...]:
        """The entries safe to apply. Raises if ANY entry was rejected.

        Also raises :class:`ReviewRequired` while anything is flagged. Passing
        ``reviewed=True`` is the caller stating that a person looked.
        """
        self._gate(reviewed=reviewed)
        return self._approved

    def deletions(self, *, reviewed: bool = False) -> tuple[str, ...]:
        """The paths safe to remove. Raises on the same terms as :meth:`approved`."""
        self._gate(reviewed=reviewed)
        return self._deletions


def _normalize(component: str) -> str:
    """A path component reduced to what a filesystem will actually match."""
    folded = unicodedata.normalize("NFKC", component)
    stripped = folded.translate(_HFS_IGNORABLE)
    # Normalize AGAIN: deleting an ignorable can leave characters adjacent that
    # were not before, and those may now compose.
    recomposed = unicodedata.normalize("NFKC", stripped)
    return recomposed.casefold().rstrip(". ")


def _is_git_component(component: str) -> bool:
    normalized = _normalize(component)
    return normalized == ".git" or bool(_SHORT_NAME_GIT.match(normalized))


def _control_characters(path: str) -> bool:
    return any(ch < " " or ch == "\x7f" for ch in path)


def _unencodable(path: str) -> bool:
    """True if the path cannot be encoded as UTF-8."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _check_path_text(path: str) -> Rejection | None:
    """Refusals decided by the path as a STRING, before it means anything."""
    if not path or path != path.strip():
        return Rejection(path, "empty_or_padded_path", "path is empty or padded")
    if _control_characters(path):
        return Rejection(path, "control_characters", "path contains control characters")
    if _unencodable(path):
        return Rejection(path, "unencodable", "path is not valid UTF-8")
    if path.startswith("/"):
        return Rejection(path, "absolute_path", "path is absolute")
    if "\\" in path:
        # A backslash is a legal character in a POSIX filename and a separator
        # on Windows, so the same manifest would mean two different trees.
        return Rejection(path, "backslash", "path contains a backslash separator")
    if ":" in path:
        # A colon is legal in a POSIX name, so refusing it outright is what
        # keeps one manifest from meaning two different trees.
        return Rejection(path, "colon", "path contains a colon")
    return None


_TRAVERSAL_COMPONENTS = frozenset({"", ".", ".."})


def _traverses(component: str) -> bool:
    """True if this component is a traversal, RAW or after normalization."""
    return component in _TRAVERSAL_COMPONENTS or _normalize(component) in (
        _TRAVERSAL_COMPONENTS
    )


def _hides_a_separator(component: str) -> bool:
    """True if normalization turns this single component into several."""
    folded = unicodedata.normalize("NFKC", component)
    return "/" in folded or "\\" in folded


def _check_path_components(path: str) -> Rejection | None:
    """Refusals decided by what the path's components NAME."""
    components = path.split("/")
    if any(_traverses(c) for c in components):
        return Rejection(path, "traversal", "path has an empty, '.' or '..' component")
    if any(_hides_a_separator(c) for c in components):
        return Rejection(
            path, "hidden_separator", "a component becomes a separator when normalized"
        )
    if any(_is_git_component(c) for c in components):
        return Rejection(path, "dot_git", "path reaches a .git component at some depth")
    return None


def _check_shape(path: str) -> Rejection | None:
    """Refusals that depend only on the path string.

    Split in two because the component rules are meaningless until the string
    rules have passed.
    """
    return _check_path_text(path) or _check_path_components(path)


def path_shape_refusal(path: str) -> Rejection | None:
    """The filter's string and component rules for one path, as a writer asks."""
    return _check_shape(path)


def _check_mode(
    entry: ManifestEntry, *, existing_modes: Mapping[str, str]
) -> Rejection | None:
    """Refusals that depend on the entry's mode."""
    if entry.mode not in ALLOWED_MODES:
        named = _MODE_NAMES.get(entry.mode, "not a regular file")
        return Rejection(
            entry.path, "mode_not_allowed", f"mode {entry.mode} is {named}"
        )
    # Keyed the SAME way collisions are.
    was = existing_modes.get(_collision_key(entry.path))
    if was == MODE_FILE and entry.mode == MODE_EXECUTABLE:
        # Making an existing tracked file executable is how a repo's own script
        # becomes runnable without the diff showing any content change.
        return Rejection(
            entry.path,
            "mode_escalation",
            "file became executable (100644 -> 100755)",
        )
    return None


def _check_gitattributes(
    entry: ManifestEntry, read_text: Callable[[str], str] | None
) -> Rejection | None:
    """A ``.gitattributes`` may not introduce a ``filter`` or ``diff`` driver.

    With no reader supplied the content cannot be inspected — so the entry is
    REFUSED rather than assumed innocent.
    """
    if posixpath.basename(_normalize(entry.path)) != ".gitattributes":
        return None
    if read_text is None:
        return Rejection(
            entry.path,
            "gitattributes_unreadable",
            "cannot inspect .gitattributes for filter/diff drivers",
        )
    try:
        content = read_text(entry.path)
    except Exception as exc:  # noqa: BLE001 — any read failure is a refusal
        return Rejection(
            entry.path, "gitattributes_unreadable", f"could not be read: {exc}"
        )
    if _DRIVER_ATTRIBUTE.search(_GITATTRIBUTES_COMMENT.sub("", content)):
        return Rejection(
            entry.path,
            "gitattributes_driver",
            "introduces a filter/diff driver (runs a command on checkout)",
        )
    return None


def _collision_key(path: str) -> str:
    return "/".join(_normalize(c) for c in path.split("/"))


def _within_manifest_collision(path: str, prior: str) -> Rejection:
    """Two manifest entries that resolve to one file. Which one wins is undecided."""
    if prior == path:
        return Rejection(path, "duplicate_path", "appears more than once")
    return Rejection(
        path, "name_collision", f"collides with {prior!r} on a case-folding filesystem"
    )


def _ancestor_keys(path: str) -> list[str]:
    """Every proper directory prefix of *path*, folded."""
    parts = _collision_key(path).split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _check_prefix_conflicts(
    paths: Iterable[str], file_keys: set[str]
) -> list[Rejection]:
    """An entry whose PARENT is already a file, not a directory."""
    rejections: list[Rejection] = []
    for path in paths:
        for ancestor in _ancestor_keys(path):
            if ancestor in file_keys:
                rejections.append(
                    Rejection(
                        path,
                        "prefix_is_a_file",
                        f"{ancestor!r} is a file, so this path writes THROUGH it",
                    )
                )
                break
    return rejections


def _check_collisions(
    operations: Iterable[tuple[str, bool]], destination_paths: Iterable[str]
) -> list[Rejection]:
    """Two names that a filesystem cannot tell apart."""
    destination = {_collision_key(p): p for p in destination_paths}
    seen: dict[str, tuple[str, bool]] = {}
    rejections: list[Rejection] = []
    for path, writes in operations:
        key = _collision_key(path)
        prior = seen.get(key)
        if prior is not None:
            prior_path, prior_writes = prior
            if prior_writes != writes:
                # One manifest both writing and removing a path: which lands
                # depends on the order the applier happens to use, and the
                # manifest does not say.
                rejections.append(
                    Rejection(
                        path,
                        "written_and_deleted",
                        f"is also {'written' if prior_writes else 'deleted'} "
                        "by this manifest",
                    )
                )
            else:
                rejections.append(_within_manifest_collision(path, prior_path))
            continue
        seen[key] = (path, writes)
        existing = destination.get(key)
        if existing is not None and existing != path:
            rejections.append(
                Rejection(
                    path,
                    "name_collision",
                    f"collides with existing {existing!r} on a case-folding filesystem",
                )
            )
    return rejections


def collision_refusals(
    operations: Iterable[tuple[str, bool]], destination_paths: Iterable[str]
) -> list[Rejection]:
    """:func:`_check_collisions` for a caller outside the filter.

    *operations* are ``(path, writes)`` pairs; *destination_paths* is every path
    the destination already tracks.
    """
    return _check_collisions(operations, destination_paths)


def _fold_destination_modes(existing_modes: Mapping[str, str]) -> dict[str, str]:
    """Re-key the destination's modes by folded name, once per call.

    Where two destination paths fold together (a case-sensitive checkout can
    track both ``README.md`` and ``readme.md``), the NON-executable mode wins:
    it is the one that makes an escalation detectable.
    """
    folded: dict[str, str] = {}
    for path, mode in existing_modes.items():
        key = _collision_key(path)
        if folded.get(key) != MODE_FILE:
            folded[key] = mode
    return folded


def _destination_keys(
    existing_modes: Mapping[str, str], destination_paths: Iterable[str]
) -> set[str]:
    """Return normalized destination names from both trusted inputs."""
    return {_collision_key(path) for path in destination_paths} | set(existing_modes)


def _is_untracked_generated_cache(path: str, destination_keys: set[str]) -> bool:
    """Return true only for an untracked write beneath one reserved cache."""
    return _collision_key(path) not in destination_keys and any(
        part in _GENERATED_CACHE_DIRECTORIES for part in path.split("/")[:-1]
    )


def tracked_path_keys(paths: Iterable[str]) -> frozenset[str]:
    """Folded keys of every tracked path and of every directory above one.

    A directory is tracked when anything at or beneath it is.
    """
    return _with_ancestor_keys(_collision_key(path) for path in paths)


def _with_ancestor_keys(keys: Iterable[str]) -> frozenset[str]:
    """Already-folded *keys* plus every directory key above each one."""
    expanded: set[str] = set()
    for key in keys:
        parts = key.split("/")
        expanded.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    return frozenset(expanded)


def is_untracked_dependency_directory(path: str, tracked: frozenset[str]) -> bool:
    """True when *path* names a dependency install the base tracks nothing in.

    Whether *path* is really a directory is the caller's question.
    """
    return (
        path.rsplit("/", 1)[-1] in _DEPENDENCY_INSTALL_DIRECTORIES
        and _collision_key(path) not in tracked
    )


def _is_beneath_untracked_dependency_directory(
    path: str, tracked: frozenset[str]
) -> bool:
    parts = path.split("/")
    return any(
        is_untracked_dependency_directory("/".join(parts[:depth]), tracked)
        for depth in range(1, len(parts))
    )


def _is_untracked_worktree_state(path: str, destination_keys: set[str]) -> bool:
    """Return true for an untracked write beneath any .worktrees segment."""
    return _collision_key(path) not in destination_keys and any(
        _normalize(part) == ".worktrees" for part in path.split("/")[:-1]
    )


def _reject_untracked_worktree_state(
    entries: Iterable[ManifestEntry], destination_keys: set[str]
) -> list[Rejection]:
    """Refuse untracked writes beneath any .worktrees segment."""
    return [
        Rejection(
            entry.path,
            "untracked_worktree_state",
            "untracked write reaches a .worktrees directory",
        )
        for entry in entries
        if _is_untracked_worktree_state(entry.path, destination_keys)
    ]


def _remove_untracked_installs(
    entries: Iterable[ManifestEntry], destination_keys: set[str]
) -> list[ManifestEntry]:
    """Remove entries beneath a dependency install the destination tracks nothing in.

    A tracked install directory stays ordinary content, untracked additions
    included.
    """
    tracked = _with_ancestor_keys(destination_keys)
    return [
        entry
        for entry in entries
        if not _is_beneath_untracked_dependency_directory(entry.path, tracked)
    ]


def _remove_untracked_caches(
    entries: Iterable[ManifestEntry], destination_keys: set[str]
) -> list[ManifestEntry]:
    """Remove untracked writes beneath a reserved generated-cache directory.

    Dropped when the ENTRY itself is untracked, and last of all.
    """
    return [
        entry
        for entry in entries
        if not _is_untracked_generated_cache(entry.path, destination_keys)
    ]


def _flag_for(path: str, *, writes: bool) -> Flag | None:
    normalized = _collision_key(path)
    basename = posixpath.basename(normalized)
    if not writes and basename == ".gitattributes":
        # REMOVING one can activate a driver rather than introduce it.
        return Flag(path, "removing it can activate an inherited attribute driver")
    if _DOS_DEVICES & {basename, basename.split(".", 1)[0]}:
        return Flag(path, "a Windows reserved device name, not a file on Win32")
    reason = _protected_class(normalized)
    return None if reason is None else Flag(path, reason)


def _protected_class(normalized: str) -> str | None:
    """Why a folded path is code something runs later, or None."""
    parts = normalized.split("/")
    if normalized.startswith(_REVIEW_PREFIXES):
        return "CI workflow code, which runs with repository secrets"
    if normalized.startswith(_REVIEW_PROVISION_PREFIXES):
        return "verification-host provisioning and scanner pins"
    if not _HOOK_DIRS.isdisjoint(parts[:-1]):
        return "git hook, which runs on the next local git command"
    if _is_editor_config(parts):
        return (
            "runs when the checkout is opened in an editor; review it with "
            "`git show` before opening the checkout"
        )
    if _is_executed_tool_config(parts):
        return "executed by common local or build tooling"
    return None


def _is_editor_config(parts: list[str]) -> bool:
    """Whether folded path components are editor or dev-container config."""
    name = parts[-1]
    if name in _EDITOR_BASENAMES or name.endswith(_EDITOR_SUFFIXES):
        return True
    return not _EDITOR_DIRS.isdisjoint(parts[:-1])


def _is_executed_tool_config(parts: list[str]) -> bool:
    """Whether folded path components are build or tool config, at any depth."""
    name = parts[-1]
    if name in _REVIEW_BASENAMES or name.endswith(_REVIEW_SUFFIXES):
        return True
    if tuple(parts[-2:]) in _REVIEW_TOOL_TAILS:
        return True
    return bool(_IMAGE_RECIPE.search(name)) and not _NOT_AN_IMAGE_RECIPE.search(name)


def protected_path_reason(path: str) -> str | None:
    """Why writing *path* is in a protected publication class, or None."""
    flag = _flag_for(path, writes=True)
    return None if flag is None else flag.reason


def _already_in_merged_base(
    entry: ManifestEntry | None,
    merged_base_digest: Callable[[str], str | None] | None,
) -> bool:
    """Whether this write is byte-identical to the merged base's own version.

    An entry with no digest (a caller that builds :class:`ManifestEntry` without
    one) is never exempt.
    """
    if entry is None or merged_base_digest is None or not entry.sha256:
        return False
    return merged_base_digest(entry.path) == entry.sha256


def _review_flags(
    operations: Sequence[tuple[str, bool]],
    writes_by_path: Mapping[str, ManifestEntry],
    merged_base_digest: Callable[[str], str | None] | None,
) -> list[Flag]:
    """The human-review stops this operation set earns.

    A write the merged base already carries is skipped. A REMOVAL never is.
    """
    flags: list[Flag] = []
    for path, writes in operations:
        flag = _flag_for(path, writes=writes)
        if flag is None:
            continue
        if writes and _already_in_merged_base(
            writes_by_path.get(path), merged_base_digest
        ):
            continue
        flags.append(flag)
    return flags


def _screen_writes(
    entries: Iterable[ManifestEntry],
    *,
    existing_modes: Mapping[str, str],
    read_text: Callable[[str], str] | None,
) -> tuple[list[ManifestEntry], list[Rejection]]:
    """Per-entry rules for written files: path shape, mode, and content."""
    approved: list[ManifestEntry] = []
    rejections: list[Rejection] = []
    for entry in entries:
        rejection = (
            _check_shape(entry.path)
            or _check_mode(entry, existing_modes=existing_modes)
            or _check_gitattributes(entry, read_text)
        )
        if rejection is None:
            approved.append(entry)
        else:
            rejections.append(rejection)
    return approved, rejections


def _screen_deletions(deletions: Iterable[str]) -> tuple[list[str], list[Rejection]]:
    """Per-operation rules for removals."""
    approved: list[str] = []
    rejections: list[Rejection] = []
    for path in deletions:
        rejection = _check_shape(path)
        if rejection is None:
            approved.append(path)
        else:
            rejections.append(rejection)
    return approved, rejections


def filter_manifest(
    entries: Iterable[ManifestEntry],
    *,
    deletions: Iterable[str],
    existing_modes: Mapping[str, str],
    destination_paths: Iterable[str],
    read_text: Callable[[str], str] | None = None,
    merged_base_digest: Callable[[str], str | None] | None = None,
) -> FilterVerdict:
    """Decide which operations may reach a host-owned clone.

    *existing_modes* and *destination_paths* describe the DESTINATION and must
    come from the host's own clone, never from anything the agent could write,
    or it would be answering its own question.

    *merged_base_digest* answers "what does the base this checkout merged hold
    at this path?", and only the REVIEW FLAGS consult it. It must likewise come
    from the host's clone of the remote.

    *read_text* supplies artifact content for the few entries whose bytes must
    be inspected. Its absence is not permissive: an entry that cannot be
    inspected is refused.

    Writes and deletions share every SET-level rule.
    """
    entries = list(entries)
    deletions = list(deletions)
    destination_paths = list(destination_paths)
    modes = _fold_destination_modes(existing_modes)

    approved, rejections = _screen_writes(
        entries, existing_modes=modes, read_text=read_text
    )
    approved_deletions, deletion_rejections = _screen_deletions(deletions)
    rejections.extend(deletion_rejections)

    destination_keys = _destination_keys(modes, destination_paths)
    rejections.extend(_reject_untracked_worktree_state(approved, destination_keys))

    # An untracked dependency install leaves scope HERE, before the flags and
    # the set-level rules, because those hold or refuse the WHOLE publication
    # and none of these paths reaches the destination anyway.
    approved = _remove_untracked_installs(approved, destination_keys)

    operations = [(e.path, True) for e in approved]
    operations += [(path, False) for path in approved_deletions]
    flags = _review_flags(
        operations, {entry.path: entry for entry in approved}, merged_base_digest
    )

    # Collisions and prefix conflicts are properties of the SET, so they run
    # over every surviving operation — writes and removals alike.
    rejections.extend(_check_collisions(operations, destination_paths))
    # A destination file this same artifact deletes is no longer a file for the
    # writes beneath it (a file replaced by a directory), and a deletion beneath a
    # path this artifact now writes as a file is the inverse replacement.
    deleted_keys = {_collision_key(p) for p in approved_deletions}
    base_file_keys = (
        {_collision_key(p) for p in destination_paths} | set(modes)
    ) - deleted_keys
    write_keys = {_collision_key(e.path) for e in approved}
    rejections.extend(
        _check_prefix_conflicts([e.path for e in approved], base_file_keys | write_keys)
    )
    rejections.extend(_check_prefix_conflicts(list(approved_deletions), base_file_keys))

    # Cache exclusion comes last. Deletions are tracked by definition and are
    # never excluded.
    scoped_approved = _remove_untracked_caches(approved, destination_keys)

    return FilterVerdict(
        _approved=tuple(scoped_approved),
        _deletions=tuple(approved_deletions),
        rejections=tuple(rejections),
        flags=tuple(flags),
    )


class _ArtifactLike(Protocol):
    """The three things an artifact must offer, checked rather than asserted.

    Declared as read-only PROPERTIES rather than attributes. A bare
    ``entries: Sequence[...]`` in a Protocol means a *settable* variable, which
    a frozen dataclass can never satisfy.
    """

    @property
    def entries(self) -> Sequence[ManifestEntry]: ...

    @property
    def deletions(self) -> Sequence[str]: ...

    def text_for(self, path: str, /) -> str: ...


def filter_artifact(
    artifact: _ArtifactLike,
    *,
    existing_modes: Mapping[str, str],
    destination_paths: Iterable[str],
    merged_base_digest: Callable[[str], str | None] | None = None,
) -> FilterVerdict:
    """Filter a whole :class:`kew.publication_artifact.Artifact`."""
    return filter_manifest(
        artifact.entries,
        deletions=artifact.deletions,
        existing_modes=existing_modes,
        destination_paths=destination_paths,
        read_text=artifact.text_for,
        merged_base_digest=merged_base_digest,
    )
