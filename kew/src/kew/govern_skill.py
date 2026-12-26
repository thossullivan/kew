"""Packaged ``kew-govern`` skill loader, safe installer, and live tool manifest."""

from __future__ import annotations

import errno
import hashlib
import importlib.resources
import logging
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

_logger = logging.getLogger(__name__)

GOVERN_SKILL_NAME = "kew-govern"
GOVERN_SKILL_SCHEMA_VERSION = 1
GOVERN_MANIFEST_GROUPS: tuple[str, ...] = ("govern", "boundary", "shadow")
GOVERN_EXIT_CODES: dict[str, str] = {
    "0": "Ran cleanly; no findings or action required.",
    "1": "Ran; findings, hold, refusal, or missing proofs require attention.",
    "2": (
        "Did not run; operational failure, invalid arguments, or missing prerequisite."
    ),
}

SkillTarget = Literal["agents", "claude", "custom"]

_TARGET_SUBPATHS: dict[str, tuple[str, ...]] = {
    "agents": (".agents", "skills", GOVERN_SKILL_NAME, "SKILL.md"),
    "claude": (".claude", "skills", GOVERN_SKILL_NAME, "SKILL.md"),
}
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_TEMP_OPEN_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_SKILL_FILE_MODE = 0o644


class SkillInstallError(Exception):
    """The skill install could not run due to invalid input or I/O failure."""

    exit_code = 2


class SkillInstallRefused(SkillInstallError):
    """The skill install ran and refused to overwrite or traverse a symlink."""

    exit_code = 1


@dataclass(frozen=True)
class SkillInstallResult:
    """Metadata describing a completed ``kew-govern`` skill installation."""

    path: Path
    sha256: str
    bytes_written: int
    overwrote: bool

    def to_dict(self, *, target: SkillTarget) -> dict[str, object]:
        """Serialize the install result as a schema-versioned JSON payload."""
        return {
            "schema": GOVERN_SKILL_SCHEMA_VERSION,
            "ok": True,
            "skill": GOVERN_SKILL_NAME,
            "target": target,
            "path": str(self.path),
            "sha256": self.sha256,
            "bytes_written": self.bytes_written,
            "overwrote": self.overwrote,
        }


def load_govern_skill_markdown() -> str:
    """Load the packaged ``kew-govern`` SKILL.md markdown from package resources."""
    resource = importlib.resources.files("kew").joinpath(
        "_templates", "skills", GOVERN_SKILL_NAME, "SKILL.md"
    )
    return resource.read_text(encoding="utf-8")


def _manifest_command_entry(entry: dict[str, Any]) -> dict[str, Any]:
    group = str(entry["path"][0])
    exit_info = dict(entry["exit_codes"])
    exit_info["codes"] = [0, 1, 2]
    return {
        "command": entry["command"],
        "path": list(entry["path"]),
        "group": group,
        "help": entry["help"],
        "arguments": list(entry["arguments"]),
        "options": list(entry["options"]),
        "json": bool(entry["json"]),
        "exit_codes": exit_info,
    }


def build_govern_manifest() -> dict[str, Any]:
    """Build a deterministic JSON manifest of standalone governance commands.

    Introspects the live Typer command tree through :mod:`kew.cli.schema` so
    commands, flags, choices, and ``--json`` support never drift from what ships.
    """
    from typer.main import get_command

    from kew.cli import app
    from kew.cli.schema import command_schema

    live = command_schema(get_command(app))
    allowed = set(GOVERN_MANIFEST_GROUPS)
    commands = [
        _manifest_command_entry(entry)
        for entry in live["commands"]
        if entry["path"] and entry["path"][0] in allowed
    ]
    skill_bytes = load_govern_skill_markdown().encode("utf-8")
    return {
        "schema": GOVERN_SKILL_SCHEMA_VERSION,
        "skill": GOVERN_SKILL_NAME,
        "skill_sha256": hashlib.sha256(skill_bytes).hexdigest(),
        "groups": list(GOVERN_MANIFEST_GROUPS),
        "exit_codes": dict(GOVERN_EXIT_CODES),
        "commands": commands,
    }


def _resolve_target_path(target: SkillTarget, root: Path, dest: Path | None) -> Path:
    if target == "custom":
        if dest is None:
            raise SkillInstallError("--dest is required when --target is custom")
        expanded = dest.expanduser()
        return expanded if expanded.is_absolute() else root.expanduser() / expanded
    if target not in _TARGET_SUBPATHS:
        raise SkillInstallError(
            f"unsupported target {target!r}; choose agents, claude, or custom"
        )
    if dest is not None:
        raise SkillInstallError("--dest is only valid with --target custom")
    return root.expanduser().joinpath(*_TARGET_SUBPATHS[target])


def _refuse_symlinks_on_path(path: Path) -> None:
    parts = path.parts
    if not parts:
        raise SkillInstallError("destination path cannot be empty")
    start = 3 if path.is_absolute() else 1
    for end in range(start, len(parts) + 1):
        prefix = Path(*parts[:end])
        if prefix.is_symlink():
            raise SkillInstallRefused(
                f"refusing symlink along destination path: {prefix}"
            )


def _deepest_existing_ancestor(parent: Path) -> tuple[Path, tuple[str, ...]]:
    missing: list[str] = []
    current = parent
    while not current.exists() and not current.is_symlink():
        if current.parent == current:
            raise SkillInstallError(f"base directory does not exist: {parent}")
        missing.append(current.name)
        current = current.parent
    if current.is_symlink():
        raise SkillInstallRefused(f"refusing symlink along destination path: {current}")
    missing.reverse()
    return current, tuple(missing)


def _step_dir_fd(dir_fd: int, segment: str, current_path: Path) -> int:
    try:
        return os.open(segment, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkillInstallRefused(
                f"refusing symlink along destination path: {current_path}"
            ) from None
        if exc.errno != errno.ENOENT:
            raise SkillInstallError(
                f"cannot open directory {current_path}: {exc.strerror}"
            ) from None
    try:
        os.mkdir(segment, 0o755, dir_fd=dir_fd)
    except FileExistsError:
        pass
    except OSError as exc:
        raise SkillInstallError(
            f"cannot create directory {current_path}: {exc.strerror}"
        ) from None
    try:
        return os.open(segment, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkillInstallRefused(
                f"refusing symlink along destination path: {current_path}"
            ) from None
        raise SkillInstallError(
            f"cannot open directory {current_path}: {exc.strerror}"
        ) from None


def _open_parent_dir_fd(dest: Path) -> tuple[int, Path, str]:
    _refuse_symlinks_on_path(dest)
    abs_dest = Path(os.path.abspath(dest))
    _refuse_symlinks_on_path(abs_dest)
    leaf = abs_dest.name
    if not leaf:
        raise SkillInstallError(f"invalid destination path: {abs_dest}")
    anchor, dir_segments = _deepest_existing_ancestor(abs_dest.parent)
    try:
        dir_fd = os.open(anchor, _DIR_OPEN_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkillInstallRefused(
                f"refusing symlink along destination path: {anchor}"
            ) from None
        raise SkillInstallError(
            f"cannot open base directory {anchor}: {exc.strerror}"
        ) from None
    current = anchor.resolve()
    try:
        for segment in dir_segments:
            current = current / segment
            next_fd = _step_dir_fd(dir_fd, segment, current)
            os.close(dir_fd)
            dir_fd = next_fd
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd, current, leaf


def _inspect_existing_leaf(
    parent_fd: int, leaf: str, dest: Path, *, force: bool
) -> bool:
    try:
        st = os.lstat(leaf, dir_fd=parent_fd)
    except FileNotFoundError:
        _logger.log(logging.DEBUG, "govern_skill: %s does not exist yet", dest)
        return False
    except OSError as exc:
        raise SkillInstallError(f"cannot inspect {dest}: {exc.strerror}") from None
    if stat.S_ISLNK(st.st_mode):
        raise SkillInstallRefused(f"refusing symlink at destination: {dest}")
    if stat.S_ISDIR(st.st_mode):
        raise SkillInstallError(f"{dest} is a directory; pass a file path")
    if not force:
        raise SkillInstallRefused(f"{dest} already exists; pass --force to overwrite")
    return True


def _unlink_temp_quietly(parent_fd: int, tmp_name: str, parent_dir: Path) -> None:
    try:
        os.unlink(tmp_name, dir_fd=parent_fd)
    except OSError as exc:
        _logger.warning(
            "govern_skill: could not remove temporary file %s: %s",
            parent_dir / tmp_name,
            exc,
        )


def _atomic_write_in_dir(
    parent_fd: int, parent_dir: Path, leaf: str, raw: bytes, *, force: bool
) -> bool:
    dest = parent_dir / leaf
    overwrote = _inspect_existing_leaf(parent_fd, leaf, dest, force=force)
    tmp_name = f".{leaf}.{secrets.token_hex(8)}.tmp"
    try:
        tmp_fd = os.open(tmp_name, _TEMP_OPEN_FLAGS, _SKILL_FILE_MODE, dir_fd=parent_fd)
    except OSError as exc:
        raise SkillInstallError(
            f"cannot create temporary file in {parent_dir}: {exc.strerror}"
        ) from None
    try:
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), _SKILL_FILE_MODE)
        overwrote = _inspect_existing_leaf(parent_fd, leaf, dest, force=force)
        os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except SkillInstallError:
        _unlink_temp_quietly(parent_fd, tmp_name, parent_dir)
        raise
    except OSError as exc:
        _unlink_temp_quietly(parent_fd, tmp_name, parent_dir)
        raise SkillInstallError(f"cannot write {dest}: {exc.strerror}") from None
    return overwrote


def install_govern_skill(
    *,
    target: SkillTarget = "agents",
    root: Path = Path("."),
    dest: Path | None = None,
    force: bool = False,
) -> SkillInstallResult:
    """Install the packaged ``kew-govern`` SKILL.md atomically and without symlinks.

    Maps ``agents`` to ``<root>/.agents/skills/kew-govern/SKILL.md``,
    ``claude`` to ``<root>/.claude/skills/kew-govern/SKILL.md``, and ``custom``
    to ``dest``. Refuses symlinks along the destination path and refuses to
    overwrite an existing file unless ``force=True``.
    """
    raw = load_govern_skill_markdown().encode("utf-8")
    target_path = _resolve_target_path(target, root, dest)
    parent_fd, parent_dir, leaf = _open_parent_dir_fd(target_path)
    try:
        overwrote = _atomic_write_in_dir(parent_fd, parent_dir, leaf, raw, force=force)
    finally:
        os.close(parent_fd)
    return SkillInstallResult(
        path=parent_dir / leaf,
        sha256=hashlib.sha256(raw).hexdigest(),
        bytes_written=len(raw),
        overwrote=overwrote,
    )
