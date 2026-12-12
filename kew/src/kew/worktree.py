"""Git worktree lifecycle management.

Creates isolated worktrees for each dispatched issue and cleans them
up on success or preserves them on failure for debugging.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO, TYPE_CHECKING, Any, Literal, TypeGuard
from urllib.parse import quote, unquote
from uuid import uuid4

from kew.config import DispatchConfig
from kew.continuation_recovery import (
    CheckoutAdmissionRefusal as CheckoutAdmissionRefusal,
)
from kew.continuation_recovery import CheckoutGenerationRefusal
from kew.credential_surface import exception_text
from kew.ids import branch_slug, validate_item_id
from kew.progress import _warn
from kew.publication import (
    PublicationError,
    publication_git_env,
    sanitize_publication_error,
    select_publication_mode,
)
from kew.publication_apply import inert_git_env, trusted_git_env
from kew.publication_canonical import (
    PUSH_ATTEMPTS,
    PUSH_DELAYS,
    CanonicalNoChange,
    CanonicalPublication,
    CopySync,
    PublicationHeld,
    acceptance_contracts,
    host_commit_identity,
    publication_remote,
    publish_checkout,
    remote_branch_sha,
    remote_commit_is_ancestor,
)
from kew.publication_canonical import (
    republish_agent_head as _republish_agent_head_canonical,
)
from kew.publication_checkout import commit_checkout_worktree, filter_checkout_range
from kew.publication_scan import OutputScanTarget
from kew.subprocess_utils import run

if TYPE_CHECKING:
    from kew.continuation_recovery import CheckoutAbandonment
    from kew.run_store import RunStore

_GIT_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

_logger = logging.getLogger(__name__)


def _item_slug(issue_num: int, item_id: str | None, provider: str) -> str:
    """Path/branch-safe slug for the work item.

    When *item_id* is supplied it is validated at this boundary — a
    non-canonical id (one that could escape into a parent path or an illegal
    branch name) raises ``InvalidItemIdError`` rather than being sanitized —
    then lowercased via :func:`branch_slug`.
    """
    if item_id is None:
        return str(issue_num)
    return branch_slug(validate_item_id(item_id, provider))


@dataclass
class ConflictInfo:
    """Information about unresolved merge conflicts in a worktree."""

    strategy_used: str
    conflicted_files: list[str]
    base_branch: str
    base_sha: str = ""


class BaseIntegrationError(RuntimeError):
    """git could not perform the base integration at all — not a conflict."""

    def __init__(self, base_branch: str, detail: str) -> None:
        self.base_branch = base_branch
        self.detail = detail
        super().__init__(f"could not integrate origin/{base_branch}: {detail}")


class PublicationHeadMovedError(RuntimeError):
    """The publication target moved to a commit outside the review work."""

    def __init__(self, expected_sha: str, actual_sha: str, branch: str = "") -> None:
        self.expected_sha = expected_sha
        self.actual_sha = actual_sha
        branch_detail = f" to branch {branch!r}" if branch else ""
        super().__init__(
            f"refusing to publish{branch_detail}: PR head moved "
            f"({expected_sha[:12]} -> {actual_sha[:12]})"
        )


def _origin_url(repo_root: Path) -> str:
    """*repo_root*'s ``origin`` remote URL (the true GitHub remote), or ``""``
    when it has none."""
    result = run(
        ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
        check=False,
    )
    return result.stdout.removesuffix("\n") if result.returncode == 0 else ""


_ORIGIN_SCHEME_URL = re.compile(
    r"([a-z][a-z0-9+.-]*://)([^/?#]*)(.*)", re.IGNORECASE | re.DOTALL
)
_ORIGIN_SSH_URL = re.compile(
    r"([a-z][a-z0-9+.-]*://)([^/]*)(.*)", re.IGNORECASE | re.DOTALL
)
_ORIGIN_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})
_ORIGIN_NATIVE_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git", "git", "file"})
_ORIGIN_CURL_AUTHORITY = re.compile(r"([^/?#]*)(.*)", re.DOTALL)
_ORIGIN_HELPER_PREFIX = re.compile(r"([^:/?#@\s]+::)(.+)", re.DOTALL)
_ORIGIN_SCP_STYLE = re.compile(r"[^/@:\s]+@(?:\[[^\]\s]+\]|[^/@:\s]+):.*", re.DOTALL)
_ORIGIN_HOST_SAFE = "[]:.-_~"


def _is_filesystem_origin(url: str) -> bool:
    """An explicit filesystem path (the only non-URL form allowed to carry '@')."""
    return (
        url.startswith(("/", "./", "../", "~/"))
        or re.match(r"^[A-Za-z]:[\\/]", url) is not None
    )


def _agent_visible_origin(url: str) -> str:
    """Remove URL credentials from an origin, or refuse an origin that cannot be
    parsed well enough to prove it carries none.
    """
    url = url.strip()
    helper_match = _ORIGIN_HELPER_PREFIX.fullmatch(url)
    if helper_match:
        helper, address = helper_match.groups()
        return f"{helper}{_agent_visible_origin(address)}"
    match = _ORIGIN_SCHEME_URL.fullmatch(url)
    if match is None:
        return _non_url_origin(url)
    return _scheme_origin(url, match.group(1))


def _non_url_origin(url: str) -> str:
    """A value without a scheme: scp-style and explicit filesystem paths pass
    through; anything else carrying "@" is refused without echoing it."""
    if "@" not in url or _ORIGIN_SCP_STYLE.fullmatch(url) or _is_filesystem_origin(url):
        return url
    raise RuntimeError("cannot prepare checkout: unparseable origin userinfo")


def _split_native_authority(rest: str) -> tuple[str, str]:
    """Split a native-transport URL body at the first literal or encoded slash."""
    i = 0
    while i < len(rest):
        if rest[i] == "/" or (rest[i] == "%" and rest[i + 1 : i + 3].lower() == "2f"):
            break
        i += 1
    return rest[:i], rest[i:]


def _split_authority(name: str, rest: str) -> tuple[str, str]:
    """Raw authority and suffix of a scheme URL body, per transport family."""
    if name in _ORIGIN_NATIVE_SCHEMES:
        return _split_native_authority(rest)
    curl_match = _ORIGIN_CURL_AUTHORITY.fullmatch(rest)
    assert curl_match is not None
    raw_authority, suffix = curl_match.groups()
    if not raw_authority and "@" in suffix:
        raise RuntimeError("cannot prepare checkout: unparseable origin userinfo")
    return raw_authority, suffix


def _decode_authority(raw_authority: str) -> str:
    """Percent-decode an authority strictly; refuse what cannot be rebuilt."""
    try:
        return unquote(raw_authority, errors="strict")
    except UnicodeDecodeError:
        raise RuntimeError(
            "cannot prepare checkout: unparseable origin userinfo"
        ) from None


def _check_host(name: str, host: str) -> None:
    """Refuse a decoded host that is empty or, on a curl transport, carries a
    delimiter."""
    ambiguous = name not in _ORIGIN_NATIVE_SCHEMES and any(ch in host for ch in "/?#")
    if not host or ambiguous:
        raise RuntimeError("cannot prepare checkout: unparseable origin userinfo")


_ORIGIN_BRACKET_PORT = re.compile(r"(:[0-9]*)?")
_ORIGIN_IPV6_LITERAL = re.compile(
    r"\[[0-9A-Fa-f:.]+(?:%(?:25)?(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+)?\]"
)


def _split_bracketed_curl_authority(raw_authority: str) -> tuple[str, str, str]:
    """Userinfo, separator and final host of a curl authority holding ``[…]``."""
    refuse = RuntimeError("cannot prepare checkout: unparseable origin userinfo")
    start = raw_authority.rfind("[")
    end = raw_authority.find("]", start)
    if end < 0 or "[" in raw_authority[:start] or "]" in raw_authority[:start]:
        raise refuse
    literal, port = raw_authority[start : end + 1], raw_authority[end + 1 :]
    if (
        _ORIGIN_IPV6_LITERAL.fullmatch(literal) is None
        or _ORIGIN_BRACKET_PORT.fullmatch(port) is None
    ):
        raise refuse
    userinfo, separator, tail = _decode_authority(raw_authority[:start]).rpartition("@")
    if tail:
        raise refuse
    return userinfo, separator, f"{literal}{port}"


def _split_userinfo(name: str, raw_authority: str) -> tuple[str, str, str]:
    """Userinfo, separator and the re-encoded host of a decoded authority."""
    if name not in _ORIGIN_NATIVE_SCHEMES and "[" in raw_authority:
        userinfo, separator, host = _split_bracketed_curl_authority(raw_authority)
    else:
        userinfo, separator, host = _decode_authority(raw_authority).rpartition("@")
        if separator:
            _check_host(name, host)
            host = quote(host, safe=_ORIGIN_HOST_SAFE)
    return userinfo, separator, host


def _strip_scheme_userinfo(url: str, scheme: str) -> str:
    """One pass of userinfo removal; SSH transports keep their username."""
    name = scheme[:-3].lower()
    raw_authority, suffix = _split_authority(name, url[len(scheme) :])
    userinfo, separator, host = _split_userinfo(name, raw_authority)
    if not separator:
        return url
    if name in _ORIGIN_SSH_SCHEMES:
        username = quote(userinfo.partition(":")[0], safe="")
        host = f"{username}@{host}"
    return f"{scheme}{host}{suffix}"


def _scheme_origin(url: str, scheme: str) -> str:
    """Strip userinfo from a scheme URL and prove the result is stable."""
    rebuilt = _strip_scheme_userinfo(url, scheme)
    if rebuilt != url and _strip_scheme_userinfo(rebuilt, scheme) != rebuilt:
        raise RuntimeError("cannot prepare checkout: unparseable origin userinfo")
    return rebuilt


def _has_commit(repo: Path, ref: str) -> bool:
    """True if *ref* resolves to a commit object present in *repo*."""
    return (
        run(
            ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
            cwd=repo,
            check=False,
        ).returncode
        == 0
    )


def _resolve_commit(repo: Path, ref: str) -> str:
    """Resolve and peel *ref* to a commit, or return an empty string."""
    resolved = run(
        [
            "git",
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{ref}^{{commit}}",
        ],
        cwd=repo,
        check=False,
    )
    oid = (resolved.stdout or "").strip() if resolved.returncode == 0 else ""
    return oid if _GIT_OID.fullmatch(oid) else ""


def _fetch_commit_from_origin(repo: Path, ref: str) -> str:
    """Fetch *ref* from origin and return its peeled commit."""
    landing = f"refs/kew/bootstrap/{uuid4().hex}"
    try:
        run(
            [
                "git",
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "origin",
                f"{ref}:{landing}",
            ],
            cwd=repo,
            check=True,
        )
        oid = _resolve_commit(repo, landing)
    finally:
        raw = run(
            ["git", "rev-parse", "--verify", "--quiet", landing],
            cwd=repo,
            check=False,
        ).stdout.strip()
        if raw:
            _delete_temporary_ref(repo, landing, raw)
    if not oid:
        raise RuntimeError(f"fetched ref {ref!r} did not resolve to a commit")
    return oid


def _create_temporary_ref(repo: Path, ref: str, oid: str) -> None:
    """Create an operator transfer ref without replacing an existing ref."""
    run(
        ["git", "update-ref", ref, oid, "0" * len(oid)],
        cwd=repo,
        check=True,
    )


def _delete_temporary_ref(repo: Path, ref: str, oid: str) -> None:
    """Delete an operator transfer ref only while it still has *oid*."""
    run(["git", "update-ref", "-d", ref, oid], cwd=repo, check=False)


def _required_commit(repo_root: Path, ref: str, *, has_origin: bool) -> str:
    """The commit *ref* names for a narrow clone."""
    if _GIT_OID.fullmatch(ref) or not has_origin:
        oid = _resolve_commit(repo_root, ref)
        if oid:
            return oid
        if not has_origin:
            raise RuntimeError(f"local ref {ref!r} did not resolve to a commit")
    return _fetch_commit_from_origin(repo_root, ref)


def resolve_base_commit(repo_root: Path, ref: str) -> str:
    """The commit a checkout of *repo_root* pinned at *ref* would hold."""
    return _required_commit(repo_root, ref, has_origin=bool(_origin_url(repo_root)))


def _pin_required_commits(
    repo_root: Path,
    required_refs: tuple[str, ...],
    transfer_prefix: str,
    transfer_refs: list[tuple[str, str]],
) -> None:
    """Resolve required commits and pin each under an operator transfer ref."""
    has_origin = bool(_origin_url(repo_root))
    for index, ref in enumerate(required_refs):
        oid = _required_commit(repo_root, ref, has_origin=has_origin)
        branch = transfer_prefix if index == 0 else f"{transfer_prefix}-{index}"
        transfer_ref = f"refs/heads/{branch}"
        _create_temporary_ref(repo_root, transfer_ref, oid)
        transfer_refs.append((transfer_ref, oid))


def _clone_pinned_commits(
    repo_root: Path,
    checkout_dir: Path,
    transfer_refs: list[tuple[str, str]],
) -> str:
    """Clone the first pin and transfer any remaining pinned commits."""
    transfer_branch = transfer_refs[0][0].removeprefix("refs/heads/")
    git_env = untrusted_checkout_git_env()
    run(
        [
            "git",
            "clone",
            "--quiet",
            "--no-local",
            "--no-hardlinks",
            "--no-tags",
            "--single-branch",
            "--branch",
            transfer_branch,
            str(repo_root),
            str(checkout_dir),
        ],
        check=True,
        env=git_env,
    )
    if len(transfer_refs) > 1:
        run(
            [
                "git",
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                str(repo_root),
                *(ref for ref, _oid in transfer_refs[1:]),
            ],
            cwd=checkout_dir,
            check=True,
            env=git_env,
        )
    return transfer_branch


def _require_pinned_commits_transferred(
    checkout_dir: Path, transfer_refs: list[tuple[str, str]]
) -> None:
    """Require every operator pin to exist in the new checkout."""
    for _ref, oid in transfer_refs:
        if not _has_commit(checkout_dir, oid):
            raise RuntimeError(
                f"required commit {oid} was not transferred to {checkout_dir}"
            )


def _scrub_clone_bootstrap(checkout_dir: Path, transfer_branch: str) -> None:
    """Remove the clone's temporary branch, tracking ref, and fetch config."""
    git_env = untrusted_checkout_git_env()
    run(
        ["git", "checkout", "--detach", "--quiet", "HEAD"],
        cwd=checkout_dir,
        check=True,
        env=git_env,
    )
    run(
        ["git", "update-ref", "-d", f"refs/heads/{transfer_branch}"],
        cwd=checkout_dir,
        check=True,
        env=git_env,
    )
    run(
        ["git", "update-ref", "-d", f"refs/remotes/origin/{transfer_branch}"],
        cwd=checkout_dir,
        check=True,
        env=git_env,
    )
    run(
        ["git", "config", "--remove-section", f"branch.{transfer_branch}"],
        cwd=checkout_dir,
        check=True,
        env=git_env,
    )
    run(
        ["git", "config", "--unset-all", "remote.origin.fetch"],
        cwd=checkout_dir,
        check=True,
        env=git_env,
    )


def clone_local_checkout(
    repo_root: Path, checkout_dir: Path, required_ref: str | Iterable[str]
) -> tuple[str, ...]:
    """Clone only the required refs into *checkout_dir* and sanitize ``origin``.

    The checkout remains self-contained, with its own ``.git`` and object store.
    A *repo_root* without an origin keeps the clone-source origin, which supports
    local-only repositories. Return the peeled commits in the caller's requested
    order.
    """
    required_refs = (
        (required_ref,) if isinstance(required_ref, str) else tuple(required_ref)
    )
    if not required_refs:
        raise ValueError("clone_local_checkout requires at least one ref")

    operator_origin = _origin_url(repo_root)
    upstream = _agent_visible_origin(operator_origin)
    transfer_prefix = f"kew-bootstrap-{uuid4().hex}"
    transfer_refs: list[tuple[str, str]] = []
    try:
        _pin_required_commits(repo_root, required_refs, transfer_prefix, transfer_refs)
        transfer_branch = _clone_pinned_commits(repo_root, checkout_dir, transfer_refs)
        _require_pinned_commits_transferred(checkout_dir, transfer_refs)
        _scrub_clone_bootstrap(checkout_dir, transfer_branch)
    finally:
        for transfer_ref, oid in transfer_refs:
            _delete_temporary_ref(repo_root, transfer_ref, oid)
    if upstream:
        run(
            ["git", "remote", "set-url", "origin", upstream],
            cwd=checkout_dir,
            check=True,
        )
    _inherit_committer_identity(repo_root, checkout_dir)
    return tuple(oid for _ref, oid in transfer_refs)


def _inherit_committer_identity(repo_root: Path, checkout_dir: Path) -> None:
    """Carry *repo_root*'s effective committer identity into the clone.

    Read effectively (local, then global, then system), so a clone commits as
    whoever the source repository commits as. Absent identity stays absent.
    """
    for key in ("user.name", "user.email"):
        found = run(["git", "-C", str(repo_root), "config", "--get", key], check=False)
        value = found.stdout.strip() if found.returncode == 0 else ""
        if value:
            run(["git", "config", key, value], cwd=checkout_dir, check=False)


def fetch_ref(checkout_dir: Path, ref: str, *, repo_root: Path | None = None) -> None:
    """Fetch upstream through operator-owned authentication, then transfer locally.

    The checkout receives a local path and ref, so its config and FETCH_HEAD
    contain no upstream credentials. Branch fetches also refresh the checkout's
    origin tracking ref.
    """
    operator = (repo_root if repo_root is not None else _repo_root()).resolve()
    transfer_ref = f"refs/kew/bootstrap/{uuid4().hex}"
    transfer_oid = ""
    created = False
    try:
        if _origin_url(operator):
            transfer_oid = _fetch_commit_from_origin(operator, ref)
        else:
            transfer_oid = _resolve_commit(operator, ref)
            if not transfer_oid:
                raise RuntimeError(f"local ref {ref!r} did not resolve to a commit")
        _create_temporary_ref(operator, transfer_ref, transfer_oid)
        created = True
        refspec = transfer_ref
        if not _GIT_OID.fullmatch(ref):
            branch = ref.removeprefix("refs/heads/")
            refspec = f"+{transfer_ref}:refs/remotes/origin/{branch}"
        run(
            ["git", "fetch", "--no-tags", str(operator), refspec],
            cwd=checkout_dir,
            check=True,
            env=untrusted_checkout_git_env(),
        )
    finally:
        if created:
            _delete_temporary_ref(operator, transfer_ref, transfer_oid)


def fetch_missing_head(
    checkout_dir: Path, ref: str, *, repo_root: Path | None = None
) -> None:
    """Ensure *ref* is present through an operator-owned upstream fetch.

    A no-op when *ref* is already local.
    """
    if _has_commit(checkout_dir, ref):
        return
    fetch_ref(checkout_dir, ref, repo_root=repo_root)


def remote_branch_exists(branch_name: str) -> bool:
    """Check if a branch exists on the remote (origin)."""
    result = run(
        ["git", "ls-remote", "--heads", "origin", branch_name],
        check=False,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def detect_base_branch(config_base: str, *, repo_root: Path | None = None) -> str:
    """Determine the default branch from origin.

    If config_base is set, uses that. Otherwise auto-detects from
    git symbolic-ref, falling back to 'main'.

    *repo_root* names the repository to detect in. Without it the detection
    answers for the process's working directory. A host-side read *about the
    operator repository* must name it.
    """
    if config_base:
        return config_base

    origin_head = "refs/remotes/origin/HEAD"
    if repo_root is None:
        result = run(["git", "symbolic-ref", origin_head], check=False)
    else:
        result = run(
            _checkout_read_command(repo_root, "symbolic-ref", origin_head),
            check=False,
            env=_checkout_read_env(),
        )
    if result.returncode == 0:
        return result.stdout.strip().replace("refs/remotes/origin/", "")
    return "main"


def _generation_sidecar(checkout_dir: Path) -> Path:
    resolved = Path(checkout_dir).expanduser().resolve()
    return resolved.parent / f"{resolved.name}.generation"


def write_checkout_generation(checkout_dir: Path) -> str:
    """Capture complete evidence from kernel identity before worker writes."""
    identity = os.stat(checkout_dir)
    if not stat.S_ISDIR(identity.st_mode):
        raise _generation_refusal("has no checkout directory")
    birth_field, birth_time = _checkout_birth_identity(identity)
    token = uuid4().hex
    nonce = _checkout_generation_nonce(checkout_dir)
    nonce.unlink(missing_ok=True)
    with nonce.open("x", encoding="utf-8") as stream:
        stream.write(token + "\n")
    sidecar = _generation_sidecar(checkout_dir)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    binding = {
        "token": token,
        "nonce": token,
        "device": identity.st_dev,
        "inode": identity.st_ino,
        "birth_field": birth_field,
    }
    if birth_time is not None:
        binding["birth_time"] = birth_time
    evidence = json.dumps(binding, sort_keys=True, separators=(",", ":"))
    sidecar.write_text(evidence + "\n", encoding="utf-8")
    return evidence


def _generation_refusal(reason: str) -> CheckoutGenerationRefusal:
    """Keep binding failures static and provide the supported recovery paths."""
    return CheckoutGenerationRefusal(
        f"checkout generation {reason}; checkout directory binding mismatch; "
        "remove the stale sidecar through kew's revocation helper "
        "or run `kew epic abandon`",
        cause=f"checkout generation {reason}",
    )


def _generation_time_valid(value: object) -> TypeGuard[int | float]:
    """Reject missing, boolean, nonfinite, and negative timestamp identities."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError as exc:
        raise _generation_refusal("has no readable birth identity") from exc


def _checkout_birth_identity(identity: os.stat_result) -> tuple[str, float | None]:
    """Use immutable creation time when available; never bind mutable timestamps."""
    value = getattr(identity, "st_birthtime", None)
    if value is None:
        return "none", None
    if not _generation_time_valid(value):
        raise _generation_refusal("has no readable birth identity")
    return "st_birthtime", float(value)


def _checkout_generation_nonce(checkout_dir: Path) -> Path:
    """Keep the nonce inside real checkout metadata; never follow a gitfile or link."""
    metadata = checkout_dir / ".git"
    if not stat.S_ISDIR(os.lstat(metadata).st_mode):
        raise _generation_refusal("has no contained checkout metadata")
    return metadata / "kew-generation"


def _parse_checkout_generation(
    contents: str,
) -> dict[str, str | int | float]:
    """Decode complete evidence; identifier-only historical bindings refuse."""
    try:
        binding = json.loads(contents)
    except ValueError as exc:
        raise _generation_refusal("is malformed") from exc
    if not isinstance(binding, dict):
        raise _generation_refusal("is malformed")
    token = binding.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise _generation_refusal("is malformed")
    nonce = binding.get("nonce")
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise _generation_refusal("has no readable nonce binding")
    for key in ("device", "inode"):
        if type(binding.get(key)) is not int or binding[key] < 0:
            raise _generation_refusal("has no readable directory binding")
    _parse_checkout_birth(binding)
    return binding


def _parse_checkout_birth(binding: dict[str, object]) -> tuple[str, float | None]:
    """Require an immutable birth identity or an explicit absent birth field."""
    field = binding.get("birth_field")
    birth = binding.get("birth_time")
    if field == "none" and "birth_time" not in binding:
        return "none", None
    if field != "st_birthtime" or not _generation_time_valid(birth):
        raise _generation_refusal("has no readable birth identity")
    return "st_birthtime", birth


def _bound_checkout_generation(checkout_dir: Path, contents: str) -> str:
    """Read a complete initial snapshot; later boundaries require stored evidence."""
    binding = _parse_checkout_generation(contents)
    _validate_checkout_identity(_checkout_stat(checkout_dir), binding)
    if _read_checkout_nonce(checkout_dir) != binding["nonce"]:
        raise _generation_refusal("does not match the in-checkout nonce")
    return json.dumps(binding, sort_keys=True, separators=(",", ":"))


def _checkout_stat(checkout_dir: Path) -> os.stat_result:
    """Read live identity without invoking checkout Git."""
    try:
        return os.stat(checkout_dir)
    except OSError as exc:
        raise _generation_refusal("is unreadable") from exc


def _validate_checkout_identity(
    identity: os.stat_result, binding: dict[str, str | int | float]
) -> None:
    """Compare kernel identity with evidence captured before the run."""
    if not stat.S_ISDIR(identity.st_mode) or (binding["device"], binding["inode"]) != (
        identity.st_dev,
        identity.st_ino,
    ):
        raise _generation_refusal("does not match the checkout directory")
    field = str(binding["birth_field"])
    if field != "none" and hasattr(identity, field):
        current_birth = getattr(identity, field)
        if (
            not _generation_time_valid(current_birth)
            or binding["birth_time"] != current_birth
        ):
            raise _generation_refusal("does not match the checkout birth identity")


@dataclass(frozen=True)
class CheckoutDirectoryBinding:
    """A lease owns this descriptor and closes it when its run ends."""

    evidence: str
    descriptor: int


def hold_checkout_generation(
    checkout_dir: Path, expected: str
) -> CheckoutDirectoryBinding:
    """Attach one directory descriptor to the run's checkout admission lease."""
    require_checkout_claim(checkout_dir)
    held = _checkout_claims[checkout_dir.absolute()]
    if held.binding is None:
        try:
            descriptor = os.open(
                checkout_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            )
        except OSError as exc:
            raise _generation_refusal("cannot hold the checkout directory") from exc
        held.binding = CheckoutDirectoryBinding(expected, descriptor)
        try:
            require_checkout_generation(checkout_dir, expected)
        except BaseException:
            os.close(descriptor)
            held.binding = None
            raise
    require_checkout_generation(checkout_dir, expected)
    return held.binding


def require_checkout_generation(checkout_dir: Path, expected: str) -> None:
    """Validate live path and held descriptor against persisted evidence first."""
    binding = _parse_checkout_generation(expected)
    current = _checkout_stat(checkout_dir)
    _validate_checkout_identity(current, binding)
    _validate_checkout_descriptor(checkout_dir, expected, current, binding)
    try:
        contents = _read_generation_sidecar(checkout_dir)
        observed = (
            _parse_checkout_generation(contents) if contents is not None else None
        )
    except CheckoutGenerationRefusal as exc:
        raise _generation_refusal("sidecar is tampered") from exc
    if observed != binding:
        raise _generation_refusal("sidecar is tampered")
    if _read_checkout_nonce(checkout_dir) != binding["nonce"]:
        raise _generation_refusal("does not match the in-checkout nonce")


def _validate_checkout_descriptor(
    checkout_dir: Path,
    expected: str,
    current: os.stat_result,
    binding: dict[str, str | int | float],
) -> None:
    """The held object and path must both retain the captured kernel identity."""
    held = _checkout_claims.get(checkout_dir.absolute())
    if held is None or held.owner != threading.get_ident() or held.binding is None:
        return
    if held.binding.evidence != expected:
        raise _generation_refusal("does not match the held checkout binding")
    try:
        opened = os.fstat(held.binding.descriptor)
    except OSError as exc:
        raise _generation_refusal("has no readable checkout descriptor") from exc
    _validate_checkout_identity(opened, binding)
    if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
        raise _generation_refusal("does not match the held checkout directory")


def _read_checkout_nonce(checkout_dir: Path) -> str:
    """Require a readable regular nonce file inside contained checkout metadata."""
    try:
        nonce = _checkout_generation_nonce(checkout_dir)
        if not stat.S_ISREG(os.lstat(nonce).st_mode):
            raise _generation_refusal("has no regular in-checkout nonce")
        return nonce.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise _generation_refusal("has no readable in-checkout nonce") from exc


def _legacy_generation_identifier(contents: str) -> bool:
    """A sidecar from a build before complete evidence holds one bare token."""
    return re.fullmatch(r"[0-9a-f]{32}", contents.strip()) is not None


def read_checkout_generation(checkout_dir: Path) -> str:
    """Read complete evidence; return "" when no complete identity is bound."""
    contents = _read_generation_sidecar(checkout_dir)
    if contents is None:
        return ""
    if _legacy_generation_identifier(contents):
        _warn(
            "checkout generation sidecar holds a legacy identifier only; the "
            "identity is bound when the checkout is next captured under its claim"
        )
        return ""
    return _bound_checkout_generation(checkout_dir, contents)


def _read_generation_sidecar(checkout_dir: Path) -> str | None:
    """Read convenience metadata without treating it as persisted identity."""
    sidecar = _generation_sidecar(checkout_dir)
    try:
        mode = os.lstat(sidecar).st_mode
    except FileNotFoundError:
        _warn("checkout generation sidecar is absent; no checkout identity is bound")
        return None
    except OSError as exc:
        raise _generation_refusal("is unreadable") from exc
    if not stat.S_ISREG(mode):
        raise _generation_refusal("is malformed")
    try:
        return sidecar.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise _generation_refusal("is unreadable") from exc


def capture_checkout_generation(checkout_dir: Path) -> str:
    """Capture complete evidence; mint only an absent sidecar under the claim.

    A legacy one-token sidecar refuses here: this path prepares a checkout a
    run is about to own, and a token that names no directory cannot authorize
    taking one over.
    """
    _require_checkout_generation_claim(checkout_dir)
    contents = _read_generation_sidecar(checkout_dir)
    if contents is not None:
        return _bound_checkout_generation(checkout_dir, contents)
    return _mint_checkout_generation(checkout_dir)


def adopt_legacy_checkout_generation(checkout_dir: Path) -> str:
    """Bind a checkout that predates complete generation evidence.

    Complete evidence is returned unchanged. This is the only path that rewrites
    a legacy identifier without abandonment authority: it adopts a checkout,
    never replaces one.
    """
    _require_checkout_generation_claim(checkout_dir)
    contents = _read_generation_sidecar(checkout_dir)
    if contents is not None and not _legacy_generation_identifier(contents):
        return _bound_checkout_generation(checkout_dir, contents)
    evidence = _mint_checkout_generation(checkout_dir)
    if evidence and contents is not None:
        _warn(
            "checkout generation sidecar held a legacy identifier only; the "
            "resumed checkout is now bound by complete evidence"
        )
    return evidence


def _mint_checkout_generation(checkout_dir: Path) -> str:
    """Write fresh evidence for a present directory; "" when it is absent."""
    try:
        os.stat(checkout_dir)
    except FileNotFoundError:
        _warn("checkout directory is absent; generation minting waits for creation")
        return ""
    except OSError as exc:
        raise _generation_refusal("is unreadable") from exc
    try:
        return write_checkout_generation(checkout_dir)
    except OSError as exc:
        raise _generation_refusal("migration failed") from exc


def _require_checkout_generation_claim(checkout_dir: Path) -> None:
    """Require the calling thread to own the checkout before changing its binding."""
    held = _checkout_claims.get(checkout_dir.absolute())
    if held is None or held.owner != threading.get_ident():
        raise CheckoutGenerationRefusal(
            "checkout generation capture requires its claim"
        )


def retire_legacy_checkout_generation(checkout_dir: Path) -> bool:
    """Retire a token-only sidecar after the caller validates abandonment authority."""
    _require_checkout_generation_claim(checkout_dir)
    sidecar = _generation_sidecar(checkout_dir)
    try:
        if not stat.S_ISREG(os.lstat(sidecar).st_mode):
            raise _generation_refusal("is malformed")
        contents = sidecar.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        _warn("checkout generation sidecar is absent; no legacy identity to retire")
        return False
    except (OSError, UnicodeError) as exc:
        raise _generation_refusal("is unreadable") from exc
    if re.fullmatch(r"[0-9a-f]{32}", contents) is None:
        return False
    revoke_checkout_generation(checkout_dir)
    return True


def revoke_checkout_generation(checkout_dir: Path) -> None:
    """Remove the authority sidecar and contained nonce without reading the binding."""
    sidecar = _generation_sidecar(checkout_dir)
    try:
        sidecar.unlink(missing_ok=True)
        with contextlib.suppress(FileNotFoundError):
            metadata = checkout_dir / ".git"
            if stat.S_ISDIR(os.lstat(metadata).st_mode):
                (metadata / "kew-generation").unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"could not retire the checkout identity {sidecar} ({exc}); the "
            "checkout is left in place"
        ) from exc


def remove_checkout_tree(checkout_dir: Path) -> None:
    """Remove a checkout directory kew created, identity first."""
    try:
        revoke_checkout_generation(checkout_dir)
        shutil.rmtree(checkout_dir, ignore_errors=True)
    finally:
        _remove_held_checkout_lock(checkout_dir)
        release_checkout_claim(checkout_dir)


def _remove_held_checkout_lock(checkout_dir: Path) -> None:
    """Remove the lock file of a checkout this thread currently claims."""
    key = checkout_dir.absolute()
    held = _checkout_claims.get(key)
    if held is None or held.owner != threading.get_ident():
        return
    with contextlib.suppress(OSError):
        (key.parent / f"{key.name}.lock").unlink(missing_ok=True)


def quarantine_agent_checkout(
    worktree_dir: Path, config: DispatchConfig, *, reason: str
) -> Path | None:
    """Under canonical publication an existing agent checkout is never reused
    through git: it is moved aside with its bytes intact and the caller starts
    from trusted remote state.

    Returns the preserved path, or None when nothing was there or the escape
    hatch is in use. A failure to move the directory is an error, never a reason
    to run git inside it.
    """
    if config.publication.publish != "canonical" or not worktree_dir.exists():
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    preserved = worktree_dir.with_name(f"{worktree_dir.name}.preserved-{stamp}")
    revoke_checkout_generation(worktree_dir)
    try:
        worktree_dir.rename(preserved)
    except OSError as exc:
        raise RuntimeError(
            f"could not move the existing checkout {worktree_dir} aside ({exc}); "
            "canonical publication does not run git inside it, so move or remove "
            "it and retry"
        ) from exc
    _warn(
        f"Canonical publication: {reason}; the existing checkout was moved to "
        f"{preserved} untouched and a fresh clone replaces it"
    )
    return preserved


class CheckoutBusy(RuntimeError):
    """Another run holds the claim on this agent checkout path."""


class CheckoutUnclaimed(CheckoutBusy):
    """The calling thread does not hold the required checkout claim."""


@dataclass
class _CheckoutLease:
    """Run admission owns the flock and its bound checkout descriptor."""

    handle: IO[str]
    owner: int
    binding: CheckoutDirectoryBinding | None = None


_checkout_claims: dict[Path, _CheckoutLease] = {}


def require_checkout_claim(worktree_dir: Path) -> None:
    """Refuse checkout inspection unless this thread owns its lease."""
    held = _checkout_claims.get(worktree_dir.absolute())
    if held is None or held.owner != threading.get_ident():
        raise CheckoutUnclaimed(
            f"{worktree_dir} requires a checkout claim owned by the calling thread"
        )


def claim_checkout(worktree_dir: Path) -> None:
    """One run owns an agent checkout before inspection until the run ends.

    Re-entrant for the owning thread only.
    """
    key = worktree_dir.absolute()
    held = _checkout_claims.get(key)
    if held is not None:
        if held.owner == threading.get_ident():
            return
        raise CheckoutBusy(f"{worktree_dir} is claimed by another run in this process")
    key.parent.mkdir(parents=True, exist_ok=True)
    handle = _locked_claim_file(key.parent / f"{key.name}.lock", worktree_dir)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    _checkout_claims[key] = _CheckoutLease(handle, threading.get_ident())


_CLAIM_ATTEMPTS = 3


def _locked_claim_file(lock: Path, worktree_dir: Path) -> IO[str]:
    """The claim lock at *lock*, opened and ``flock``-ed by this process."""
    for _attempt in range(_CLAIM_ATTEMPTS):
        handle = open(  # noqa: SIM115 — held until the checkout is discarded
            lock, "a+", encoding="utf-8"
        )
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise CheckoutBusy(
                f"{worktree_dir} is claimed by another kew process; wait for that "
                "run to finish before retrying"
            ) from exc
        if _holds_the_file_at(handle, lock):
            return handle
        handle.close()
    raise CheckoutBusy(
        f"{worktree_dir}'s claim lock was replaced {_CLAIM_ATTEMPTS} times while "
        "it was being claimed; retry"
    )


def _holds_the_file_at(handle: IO[str], path: Path) -> bool:
    """Whether *handle* is the file *path* names now (same device and inode)."""
    held = os.stat(handle.fileno())
    try:
        on_disk = os.stat(path)
    except FileNotFoundError:
        _logger.warning("claim lock %s was removed while it was claimed", path)
        return False
    return (held.st_dev, held.st_ino) == (on_disk.st_dev, on_disk.st_ino)


def release_checkout_binding(worktree_dir: Path) -> None:
    """Drop the directory this thread pinned, before replacing that directory.

    The caller re-pins the restored checkout through its own binding record.
    """
    held = _checkout_claims.get(worktree_dir.absolute())
    if held is None or held.owner != threading.get_ident() or held.binding is None:
        return
    descriptor = held.binding.descriptor
    held.binding = None
    os.close(descriptor)


def release_checkout_claim(worktree_dir: Path) -> None:
    """Drop the calling thread's claim, without releasing a successor's lease."""
    key = worktree_dir.absolute()
    held = _checkout_claims.get(key)
    if held is None or held.owner != threading.get_ident():
        return
    del _checkout_claims[key]
    try:
        if held.binding is not None:
            os.close(held.binding.descriptor)
    finally:
        held.handle.close()


@contextlib.contextmanager
def checkout_claim_guard(worktree_dir: Path) -> Iterator[None]:
    """Hold a checkout lease for the service's abandonment transaction."""
    claim_checkout(worktree_dir)
    try:
        yield
    finally:
        release_checkout_claim(worktree_dir)


def release_checkout_claims() -> None:
    """Drop every claim the calling thread holds."""
    me = threading.get_ident()
    for key in [k for k, lease in _checkout_claims.items() if lease.owner == me]:
        release_checkout_claim(key)


def dispatch_checkout_path(
    config: DispatchConfig,
    *,
    issue_num: int,
    item_id: str | None = None,
    provider: str = "github",
) -> Path:
    """Where a host dispatch of this item keeps its checkout."""
    slug = _item_slug(issue_num, item_id, provider)
    return Path(config.branches.worktree_base) / "agent" / f"issue-{slug}"


def setup_worktree(
    *,
    issue_num: int,
    config: DispatchConfig,
    item_id: str | None = None,
    provider: str = "github",
    base_sha: str = "",
    abandonment: CheckoutAbandonment | None = None,
) -> Path:
    """Create an isolated checkout for the issue. Returns its path.

    A standalone CLONE, not ``git worktree add``. A linked worktree's ``.git``
    points into the operator's repository, so an agent working here writes the
    operator's config and hooks.

    *item_id* threads the opaque work-item id: when given, the branch name and
    worktree directory derive from ``branch_slug(item_id)`` instead of the
    numeric issue number.
    """
    slug = _item_slug(issue_num, item_id, provider)
    branch_name = f"{config.branches.prefix}{slug}"
    worktree_dir = dispatch_checkout_path(
        config, issue_num=issue_num, item_id=item_id, provider=provider
    )
    claim_checkout(worktree_dir)

    if worktree_dir.exists() and is_linked_worktree(worktree_dir):
        raise RuntimeError(
            f"refusing to replace linked worktree at {worktree_dir}; push "
            "the branch or copy the directory, then remove it and retry"
        )
    _quarantine_abandoned_checkout(worktree_dir, branch_name, abandonment)
    if worktree_dir.exists() and (
        quarantine_agent_checkout(
            worktree_dir, config, reason="a previous dispatch left a checkout here"
        )
        is None
    ):
        if not is_safe_standalone_clone(worktree_dir):
            raise RuntimeError(
                f"refusing to replace unsafe checkout at {worktree_dir}; expected "
                "a standalone clone with contained git metadata. Copy any needed "
                "work elsewhere, then remove the checkout and retry"
            )
        if has_uncommitted_changes(worktree_dir):
            raise RuntimeError(
                f"refusing to replace dirty worktree for branch {branch_name!r}"
            )
        repo_root = _repo_root()
        try:
            ahead = unpushed_commit_count(worktree_dir, repo_root, branch_name)
        except Exception as exc:
            raise RuntimeError(
                f"refusing to replace the checkout for branch {branch_name!r}: "
                f"could not verify whether HEAD is on origin ({exc}). Preserve "
                f"or repair the checkout first ({worktree_dir})."
            ) from exc
        if ahead:
            raise RuntimeError(
                f"refusing to replace the checkout for branch {branch_name!r}: "
                f"it has {ahead} commit(s) not on origin. Push or discard them "
                f"first ({worktree_dir})."
            )
        _quarantine_checkout(worktree_dir)

    base_branch = detect_base_branch(config.branches.base)
    run(["git", "fetch", "origin", base_branch, "--quiet"])

    _clone_checkout_on(
        worktree_dir, branch_name, start_point=base_branch, exact_sha=base_sha
    )
    return worktree_dir


def _quarantine_abandoned_checkout(
    checkout: Path, branch: str, authority: CheckoutAbandonment | None
) -> None:
    """Preserve abandoned bytes only with exact, scoped operator authority."""
    if authority is None:
        return
    if (
        not authority.evidence_identity
        or authority.checkout != checkout.resolve()
        or authority.branch != branch
        or not _abandonment_generation_matches(checkout, authority)
    ):
        raise CheckoutGenerationRefusal(
            "abandonment authority does not match the replacement checkout"
        )
    if checkout.exists():
        if not is_safe_standalone_clone(checkout):
            raise RuntimeError(
                f"refusing to replace unsafe abandoned checkout at {checkout}"
            )
        _quarantine_checkout(checkout)


def _abandonment_generation_matches(
    checkout: Path, authority: CheckoutAbandonment
) -> bool:
    """Absent-path authority can create a candidate, never replace an occupant."""
    if authority.checkout_id:
        return authority.checkout_id == read_checkout_generation(checkout)
    return (
        bool(authority.rebound_from)
        and not os.path.lexists(checkout)
        and not os.path.lexists(_generation_sidecar(checkout))
    )


def _git_failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    """Return bounded Git stderr, or its exit status when stderr is empty."""
    stderr = getattr(result, "stderr", "") or ""
    if stderr.strip():
        return sanitize_publication_error(stderr)
    return f"git exited with status {result.returncode}"


def _operator_origin_url(repo_root: Path) -> str:
    """Return the operator repository's configured origin URL."""
    configured = run(
        [
            "git",
            "-C",
            str(repo_root),
            "config",
            "--local",
            "--get",
            "remote.origin.url",
        ],
        check=False,
        env=trusted_git_env(),
    )
    origin_url = (configured.stdout or "").strip()
    if configured.returncode != 0:
        raise RuntimeError("operator origin URL is unavailable")
    if not origin_url or "\n" in origin_url:
        raise RuntimeError("operator origin URL is invalid")
    return origin_url


def _parse_remote_branch_head(output: str, remote_ref: str) -> str:
    """Parse the one exact branch record expected from ``git ls-remote``."""
    lines = output.splitlines()
    if len(lines) != 1:
        raise RuntimeError(f"operator origin branch {remote_ref!r} is unavailable")
    fields = lines[0].split("\t")
    if len(fields) != 2 or fields[1] != remote_ref:
        raise RuntimeError("operator origin query returned invalid output")
    if _GIT_OID.fullmatch(fields[0]) is None:
        raise RuntimeError("operator origin query returned an invalid object ID")
    return fields[0]


_URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_LIKE_ORIGIN = re.compile(r"^[^/\s]+:")
_OPERATOR_ORIGIN_QUERY_TIMEOUT = 60.0


def _anchor_operator_origin(repo_root: Path, origin_url: str) -> str:
    """Resolve a relative filesystem origin against the operator repository."""
    if _URL_SCHEME.match(origin_url) or _SCP_LIKE_ORIGIN.match(origin_url):
        return origin_url
    path = Path(origin_url).expanduser()
    if path.is_absolute():
        return origin_url
    return str((repo_root / path).resolve())


def _wants_kew_https_auth(origin_url: str) -> bool:
    """Whether the query for *origin_url* should carry kew's own auth header."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(origin_url)
    except ValueError as exc:
        _warn(f"origin URL could not be parsed; kew auth not attached: {exc}")
        return False
    if parts.scheme.lower() != "https":
        return False
    return parts.username is None and parts.password is None


def _operator_origin_query_env(query_dir: str, origin_url: str) -> dict[str, str]:
    """The sanitized query environment, carrying only kew's own HTTPS auth."""
    env = trusted_git_env(
        GIT_CEILING_DIRECTORIES=query_dir,
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    env.pop("SSH_ASKPASS", None)
    env.pop("SSH_ASKPASS_REQUIRE", None)
    _append_git_config(env, "http.followRedirects", "false")
    if not _wants_kew_https_auth(origin_url):
        return env
    auth = publication_git_env()
    if auth is None:
        return env
    last = int(auth.get("GIT_CONFIG_COUNT", "0")) - 1
    key = auth.get(f"GIT_CONFIG_KEY_{last}", "")
    value = auth.get(f"GIT_CONFIG_VALUE_{last}", "")
    if last < 0 or not key.startswith("http.") or not key.endswith(".extraHeader"):
        return env
    scoped_key = _auth_key_for_origin(key, origin_url)
    if scoped_key is None:
        return env
    _append_git_config(env, scoped_key, value)
    return env


def _append_git_config(env: dict[str, str], key: str, value: str) -> None:
    """Add one ``GIT_CONFIG_KEY_n``/``VALUE_n`` pair to *env*'s own list."""
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{count}"] = key
    env[f"GIT_CONFIG_VALUE_{count}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + 1)


def _auth_key_for_origin(key: str, origin_url: str) -> str | None:
    """Re-scope kew's ``http.<url>.extraHeader`` key to the origin's authority.

    The key is rebuilt from the origin's own ``host[:port]`` — but only when the
    origin's hostname IS the project host the header was issued for.
    """
    from urllib.parse import urlsplit

    issued_for = key[len("http.https://") : -len("/.extraHeader")].lower()
    parts = urlsplit(origin_url)
    hostname = (parts.hostname or "").lower()
    if not issued_for or hostname != issued_for.strip("[]"):
        return None
    authority = parts.netloc.rsplit("@", 1)[-1]
    return f"http.https://{authority}/.extraHeader"


def _operator_remote_branch_head(repo_root: Path, branch_name: str) -> str:
    """Read *branch_name* from the operator repository's configured origin."""
    return _parse_remote_branch_head(
        _list_operator_remote_branch(repo_root, branch_name),
        f"refs/heads/{branch_name}",
    )


def _operator_branch_published(repo_root: Path, branch_name: str) -> bool:
    """Does the operator repository's origin hold *branch_name* at all?

    ``False`` only when origin answered with no such branch; a query that
    fails, or an answer that is not the one exact record, is raised.
    """
    listed = _list_operator_remote_branch(repo_root, branch_name)
    if not listed.strip():
        return False
    _parse_remote_branch_head(listed, f"refs/heads/{branch_name}")
    return True


def _list_operator_remote_branch(repo_root: Path, branch_name: str) -> str:
    """``git ls-remote`` *branch_name* on the operator's origin; raises on failure."""
    origin_url = _anchor_operator_origin(repo_root, _operator_origin_url(repo_root))
    remote_ref = f"refs/heads/{branch_name}"
    with TemporaryDirectory(prefix="kew-ls-remote-") as query_dir:
        try:
            listed = run(
                ["git", "ls-remote", "--heads", origin_url, remote_ref],
                cwd=Path(query_dir),
                check=False,
                timeout=_OPERATOR_ORIGIN_QUERY_TIMEOUT,
                env=_operator_origin_query_env(query_dir, origin_url),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("operator origin query timed out") from None
    if listed.returncode != 0:
        raise RuntimeError(
            f"operator origin query failed: {_git_failure_detail(listed)}"
        )
    return listed.stdout or ""


def operator_base_branch(config_base: str) -> str:
    """The base branch as the OPERATOR repository names it."""
    if config_base:
        return config_base
    return detect_base_branch(config_base, repo_root=_repo_root())


def operator_commit_parents(repo_root: Path, commit_sha: str) -> tuple[str, ...]:
    """The parents of *commit_sha*, in order, as the operator repository holds it.

    Only a root commit has nothing to bind through, and that is reported as such
    rather than silently read as unparented.
    """
    listed = run(
        _checkout_read_command(
            repo_root, "rev-list", "--parents", "-n", "1", commit_sha
        ),
        check=False,
        env=_checkout_read_env(),
    )
    if listed.returncode != 0:
        raise RuntimeError(
            f"commit {commit_sha} is not in the operator repository: "
            + _git_failure_detail(listed)
        )
    fields = (listed.stdout or "").split()
    if not fields or fields[0] != commit_sha:
        raise RuntimeError(
            f"commit {commit_sha} was not the commit the operator repository "
            "reported parents for"
        )
    parents = tuple(fields[1:])
    if not parents:
        raise RuntimeError(
            f"commit {commit_sha} is a root commit, no parent to bind to"
        )
    if any(_GIT_OID.fullmatch(parent) is None for parent in parents):
        raise RuntimeError(
            f"the parents of commit {commit_sha} could not be read as commit ids"
        )
    return parents


def operator_commit_on_base(repo_root: Path, commit_sha: str, base_branch: str) -> bool:
    """Whether *commit_sha* is reachable from the freshly fetched upstream base.

    A base that cannot be fetched, or a reachability read that fails, is
    raised: "not on the base" is only ever returned when git answered.
    """
    operator = repo_root.resolve()
    probe_ref = f"refs/kew/attest-base/{uuid4().hex}"
    try:
        fetched = _fetch_operator_base(operator, base_branch, probe_ref)
        if fetched.returncode != 0 and not _probe_ref_holds_a_commit(
            operator, probe_ref
        ):
            raise RuntimeError(
                f"the base branch {base_branch!r} could not be fetched from "
                "origin: " + _git_failure_detail(fetched)
            )
        reached = run(
            _checkout_read_command(
                operator, "merge-base", "--is-ancestor", commit_sha, probe_ref
            ),
            check=False,
            env=_checkout_read_env(),
        )
        if reached.returncode not in (0, 1):
            raise RuntimeError(
                f"whether {commit_sha} is on {base_branch!r} could not be read: "
                + _git_failure_detail(reached)
            )
        return reached.returncode == 0
    finally:
        run(
            _checkout_read_command(operator, "update-ref", "-d", probe_ref),
            check=False,
            env=_checkout_read_env(),
        )


def _probe_ref_holds_a_commit(operator: Path, probe_ref: str) -> bool:
    """Whether the probe fetch actually landed the base in *probe_ref*.

    *probe_ref* is freshly named per call and dropped again, so a ref that
    resolves here was written by this fetch and nothing else.
    """
    resolved = run(
        _checkout_read_command(
            operator, "rev-parse", "--verify", "--quiet", f"{probe_ref}^{{commit}}"
        ),
        check=False,
        env=_checkout_read_env(),
    )
    if resolved.returncode != 0:
        return False
    return _GIT_OID.fullmatch((resolved.stdout or "").strip()) is not None


def _fetch_operator_base(
    operator: Path, base_branch: str, probe_ref: str
) -> subprocess.CompletedProcess[str]:
    """Fetch *base_branch* from the operator repository's origin into *probe_ref*."""
    env = trusted_git_env(GIT_TERMINAL_PROMPT="0")
    env.pop("SSH_ASKPASS", None)
    env.pop("SSH_ASKPASS_REQUIRE", None)
    try:
        return run(
            _checkout_read_command(
                operator,
                "fetch",
                "--no-tags",
                "--refmap=",
                "origin",
                f"refs/heads/{base_branch}:{probe_ref}",
            ),
            check=False,
            timeout=_OPERATOR_ORIGIN_QUERY_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"the base branch {base_branch!r} could not be fetched from origin: "
            f"the fetch did not finish within {_OPERATOR_ORIGIN_QUERY_TIMEOUT:.0f}s"
        ) from None


def _checkout_read_command(checkout_dir: Path, *args: str) -> list[str]:
    """Build read-only Git plumbing with executable checkout features disabled.

    A partial-clone fetch is forbidden by the environment the caller passes
    (:func:`checkout_no_fetch_env`).
    """
    return [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(checkout_dir),
        *args,
    ]


def _checkout_read_env() -> dict[str, str]:
    """Remove ambient Git redirects and disable system configuration."""
    return checkout_no_fetch_env(
        trusted_git_env(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
        )
    )


_FILTER_DRIVER_KEY = re.compile(r"filter\.(.+)\.[^.]+", re.DOTALL)
_DIFF_PROGRAM_KEY = re.compile(r"diff\..+\.(?:textconv|command)", re.DOTALL)


_UNTRUSTED_CHECKOUT_GIT_CONFIG = (
    ("init.templateDir", ""),
    ("diff.external", ""),
    ("filter.lfs.smudge", ""),
    ("filter.lfs.clean", ""),
    ("filter.lfs.process", ""),
    ("filter.lfs.required", "false"),
    ("protocol.ext.allow", "never"),
)


def untrusted_checkout_git_env(
    *, include_identity: bool = False, **overrides: str
) -> dict[str, str]:
    """Inert git environment for materializing or diffing untrusted PR trees."""
    env = inert_git_env(
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TEMPLATE_DIR="",
        **overrides,
    )
    for key, value in _UNTRUSTED_CHECKOUT_GIT_CONFIG:
        _append_git_config(env, key, value)
    if include_identity:
        identity = host_commit_identity()
        env.setdefault("GIT_AUTHOR_NAME", identity.name)
        env.setdefault("GIT_AUTHOR_EMAIL", identity.email)
        env.setdefault("GIT_COMMITTER_NAME", identity.name)
        env.setdefault("GIT_COMMITTER_EMAIL", identity.email)
    return env


def _fetch_bare_scan_ref(
    bare_dir: Path,
    origin_url: str,
    refspec: str,
    *,
    env: dict[str, str],
    label: str,
) -> None:
    """Fetch one ref into an isolated bare scan repository, raising on failure."""
    fetched = run(
        ["git", "fetch", "--quiet", "--no-tags", origin_url, refspec],
        cwd=bare_dir,
        check=False,
        timeout=_OPERATOR_ORIGIN_QUERY_TIMEOUT,
        env=env,
    )
    if fetched.returncode != 0:
        raise RuntimeError(
            f"could not fetch {label} from operator origin for output scan: "
            + _git_failure_detail(fetched)
        )


def _bare_scan_commit(bare_dir: Path, ref: str, *, label: str) -> str:
    """Resolve one commit id inside the isolated bare scan repository."""
    resolved = run(
        _checkout_read_command(bare_dir, "rev-parse", "--verify", f"{ref}^{{commit}}"),
        check=False,
        env=checkout_object_env(),
    )
    sha = (resolved.stdout or "").strip()
    if resolved.returncode != 0 or _GIT_OID.fullmatch(sha) is None:
        raise RuntimeError(f"could not resolve {label} commit for output scan")
    return sha


def scan_operator_published_head(
    store: RunStore,
    *,
    run_id: str,
    branch: str,
    head_sha: str,
    base_branch: str,
    repo_root: Path | None = None,
    producer_run_id: str | None = None,
) -> None:
    """Fetch *head_sha* and *base_branch* into an isolated bare repo and scan them.

    Runs :func:`publication_output_guard` with ``already_published=True`` so
    credentials on an operator-pushed or held head refuse before any head
    attestation is recorded.
    """
    from kew.publication_credentials import publication_output_guard

    operator = (repo_root if repo_root is not None else _repo_root()).resolve()
    origin_url = _anchor_operator_origin(operator, _operator_origin_url(operator))
    with TemporaryDirectory(prefix="kew-attest-scan-") as temp:
        bare_dir = Path(temp) / "scan.git"
        run(
            ["git", "init", "--bare", "--quiet", str(bare_dir)],
            check=True,
            env=untrusted_checkout_git_env(),
        )
        fetch_env = _operator_origin_query_env(temp, origin_url)
        _fetch_bare_scan_ref(
            bare_dir,
            origin_url,
            f"+refs/heads/{base_branch}:refs/kew/base",
            env=fetch_env,
            label=f"base branch {base_branch!r}",
        )
        _fetch_bare_scan_ref(
            bare_dir,
            origin_url,
            f"+refs/heads/{branch}:refs/kew/head",
            env=fetch_env,
            label=f"branch {branch!r}",
        )
        fetched_head = _bare_scan_commit(bare_dir, "refs/kew/head", label="head")
        if fetched_head != head_sha:
            raise RuntimeError(
                f"remote head of {branch!r} moved to {fetched_head[:12]} "
                "before output scan"
            )
        base_tip = _bare_scan_commit(bare_dir, "refs/kew/base", label="base")
        fork = run(
            _checkout_read_command(
                bare_dir, "merge-base", "refs/kew/base", "refs/kew/head"
            ),
            check=False,
            env=checkout_object_env(),
        )
        fork_sha = (fork.stdout or "").strip()
        if fork.returncode != 0 or _GIT_OID.fullmatch(fork_sha) is None:
            raise RuntimeError(
                f"head {head_sha[:12]} on {branch!r} has no merge-base "
                f"with {base_branch!r}"
            )
        other_parents = (base_tip,) if base_tip != fork_sha else ()
        guard = publication_output_guard(
            store, run_id=run_id, producer_run_id=producer_run_id
        )
        guard(
            OutputScanTarget(
                repository=bare_dir,
                base_sha=fork_sha,
                head_sha=head_sha,
                other_parents=other_parents,
                env=checkout_object_env(),
                already_published=True,
            )
        )


def checkout_no_fetch_env(base: Mapping[str, str]) -> dict[str, str]:
    """*base*, with git forbidden to fetch a missing object."""
    env = dict(base)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def checkout_content_read_env(
    checkout_dir: Path, base: Mapping[str, str] | None = None
) -> dict[str, str] | None:
    """:func:`_checkout_read_env` for a read that hashes working-tree files.

    Use with :func:`_checkout_read_command`, which turns off hooks and fsmonitor.

    ``base`` is the environment to extend (the caller's own, when the read
    must see the operator's global configuration); without one, the sanitized
    read environment. ``None`` when the configuration cannot be listed: the
    caller cannot then know which drivers to switch off and must not run the
    read.
    """
    env = _checkout_read_env() if base is None else checkout_no_fetch_env(base)
    try:
        listed = run(
            _checkout_read_command(
                checkout_dir, "config", "--list", "--name-only", "-z"
            ),
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        _logger.warning(
            "cannot list %s's git configuration: %s", checkout_dir, type(exc).__name__
        )
        return None
    if listed.returncode != 0:
        return None
    _append_git_config(env, "diff.external", "")
    drivers: set[str] = set()
    for name in (listed.stdout or "").split("\0"):
        filter_key = _FILTER_DRIVER_KEY.fullmatch(name)
        if filter_key is not None:
            drivers.add(filter_key.group(1))
        elif _DIFF_PROGRAM_KEY.fullmatch(name):
            _append_git_config(env, name, "")
    for driver in sorted(drivers):
        for key in ("clean", "smudge", "process"):
            _append_git_config(env, f"filter.{driver}.{key}", "")
        _append_git_config(env, f"filter.{driver}.required", "false")
    return env


_CHECKOUT_OBJECT_CONFIG = (
    ("core.useReplaceRefs", "false"),
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("advice.graftFileDeprecated", "false"),
)


def checkout_object_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Git environment that reads an agent checkout's real objects.

    Used for the pre-push scan and for the push itself, so what is scanned is
    what is sent. ``base`` is the push's own environment (its auth); without
    one, the sanitized read environment.
    """
    env = _checkout_read_env() if base is None else dict(base)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_GRAFT_FILE"] = os.devnull
    for key, value in _CHECKOUT_OBJECT_CONFIG:
        _append_git_config(env, key, value)
    return env


def unpushed_commit_count(checkout_dir: Path, repo_root: Path, branch_name: str) -> int:
    """Count commits beyond the operator origin's authoritative branch head.

    Never consult the agent checkout's remote configuration.
    """
    remote_head = _operator_remote_branch_head(repo_root, branch_name)
    read_env = _checkout_read_env()
    exists = run(
        _checkout_read_command(
            checkout_dir, "cat-file", "-e", f"{remote_head}^{{commit}}"
        ),
        check=False,
        env=read_env,
    )
    if exists.returncode != 0:
        detail = _git_failure_detail(exists)
        raise RuntimeError(f"operator origin head is absent from checkout: {detail}")

    reachable = run(
        _checkout_read_command(
            checkout_dir, "merge-base", "--is-ancestor", remote_head, "HEAD"
        ),
        check=False,
        env=read_env,
    )
    if reachable.returncode != 0:
        raise RuntimeError(
            "operator origin head is not an ancestor of checkout HEAD: "
            f"{_git_failure_detail(reachable)}"
        )

    counted = run(
        _checkout_read_command(
            checkout_dir, "rev-list", "--count", f"{remote_head}..HEAD"
        ),
        check=False,
        env=read_env,
    )
    value = (counted.stdout or "").strip()
    if counted.returncode != 0 or not value.isdigit():
        raise RuntimeError(
            f"checkout commit count failed: {_git_failure_detail(counted)}"
        )
    return int(value)


def _quarantine_checkout(checkout_dir: Path) -> Path:
    """Atomically preserve a replaced checkout beside its original path."""
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    quarantine = checkout_dir.with_name(
        f"{checkout_dir.name}.replaced-{timestamp}-{uuid4().hex[:12]}"
    )
    revoke_checkout_generation(checkout_dir)
    try:
        checkout_dir.rename(quarantine)
    except OSError as exc:
        raise RuntimeError(
            f"could not preserve checkout at {checkout_dir} before replacement: {exc}"
        ) from exc
    _warn(f"Preserved replaced checkout at {quarantine}.")
    return quarantine


def _clone_checkout_on(
    checkout_dir: Path,
    branch_name: str,
    *,
    start_point: str,
    exact_sha: str = "",
    fetch_exact_sha: bool = False,
) -> None:
    """Clone an isolated checkout and put *branch_name* on ``origin/<start_point>``.

    With *exact_sha* the branch starts at that commit, not at whatever
    ``origin/<start_point>`` resolves to after the fetch. A commit the fetch did
    not bring is a refusal.

    With *fetch_exact_sha*, fetch that SHA directly. The caller must verify the
    remote branch still equals it before launching the agent.
    """
    if checkout_dir.exists():
        _quarantine_checkout(checkout_dir)
    revoke_checkout_generation(checkout_dir)
    try:
        repo_root = _repo_root()
        bootstrap_ref = exact_sha if fetch_exact_sha else start_point
        clone_local_checkout(repo_root, checkout_dir, bootstrap_ref)
        fetch_ref(
            checkout_dir,
            exact_sha if fetch_exact_sha else start_point,
            repo_root=repo_root,
        )
        target = f"origin/{start_point}"
        if exact_sha:
            if not fetch_exact_sha:
                require_base_fetched(checkout_dir, exact_sha, start_point)
            target = exact_sha
        run(
            ["git", "checkout", "-B", branch_name, target, "--quiet"],
            cwd=checkout_dir,
            check=True,
            env=untrusted_checkout_git_env(),
        )
        write_checkout_generation(checkout_dir)
    except BaseException:
        remove_checkout_tree(checkout_dir)
        raise


def require_base_fetched(checkout_dir: Path, base_sha: str, base_branch: str) -> None:
    """Refuse a trusted base that the freshly fetched ``origin/<base_branch>``
    does not descend from.

    Presence is not enough: the operator's local repository can still hold a
    base the remote has rewritten away, and a checkout cut there would start
    on divergent history and publish its rollback as agent work. Runs in a
    host-created clone before any agent touches it.
    """
    reachable = run(
        [
            "git",
            "merge-base",
            "--is-ancestor",
            base_sha,
            f"origin/{base_branch}",
        ],
        cwd=checkout_dir,
        check=False,
    )
    if reachable.returncode != 0:
        raise RuntimeError(
            f"the trusted base {base_sha[:12]} is not reachable from "
            f"origin/{base_branch} as fetched; the remote moved away from it, "
            "retry the dispatch"
        )


def checkout_existing_worktree(
    *,
    issue_num: int,
    branch_name: str,
    config: DispatchConfig,
    base_branch: str = "",
    expected_head_sha: str = "",
    pinned_head_sha: str | None = None,
    item_id: str | None = None,
    provider: str = "github",
) -> tuple[Path, ConflictInfo | None]:
    """Check out an existing remote branch into a worktree.

    If the worktree directory already exists (preserved from a failed
    dispatch), it is reused after fetching the latest changes.

    Once the worktree is materialized — on **both** the reused and the
    freshly-created path — the configured resolve strategy (merge or rebase)
    integrates *base_branch* when it is provided. A returned ``ConflictInfo``
    means "base genuinely conflicts with this branch"; ``None`` means
    "base integrated with zero conflicts".

    Args:
        issue_num: The issue number (for directory naming).
        branch_name: The remote branch name to check out.
        config: Dispatch configuration.
        base_branch: The base branch to integrate (e.g. ``"main"``).
        expected_head_sha: The recorded PR head that reused work must descend from.
        pinned_head_sha: Materialize exactly this validated SHA in a fresh clone.
            Refuse local or remote head drift before integrating the base.
        item_id: Opaque work-item id; when given the worktree directory
            derives from ``branch_slug(item_id)`` instead of *issue_num*.
        provider: Tracker provider used to validate *item_id*.

    Returns:
        Tuple of (worktree path, ConflictInfo or None).
    """
    worktree_dir = dispatch_checkout_path(
        config, issue_num=issue_num, item_id=item_id, provider=provider
    )
    claim_checkout(worktree_dir)

    if pinned_head_sha is not None:
        conflict = _checkout_pinned_pr_head(
            worktree_dir,
            branch_name,
            pinned_head_sha,
            base_branch=base_branch,
            strategy=config.resolve.strategy,
        )
        return worktree_dir, conflict

    run(["git", "fetch", "origin", branch_name, "--quiet"])
    if base_branch:
        run(["git", "fetch", "origin", base_branch, "--quiet"])

    if not _reuse_existing_worktree(
        worktree_dir, branch_name, base_branch, config=config
    ):
        _create_fresh_worktree(worktree_dir, branch_name)
        if base_branch:
            fetch_ref(worktree_dir, base_branch)

    if expected_head_sha:
        lineage = run(
            [
                "git",
                "-C",
                str(worktree_dir),
                "merge-base",
                "--is-ancestor",
                expected_head_sha,
                "HEAD",
            ],
            check=False,
        )
        if lineage.returncode != 0:
            raise RuntimeError(
                f"checkout at {worktree_dir} does not descend from the recorded "
                f"PR head {expected_head_sha[:12]}"
            )

    if base_branch:
        conflict = _apply_resolve_strategy(
            worktree_dir=worktree_dir,
            base_branch=base_branch,
            strategy=config.resolve.strategy,
        )
        return worktree_dir, conflict
    return worktree_dir, None


def _checkout_pinned_pr_head(
    worktree_dir: Path,
    branch_name: str,
    head_sha: str,
    *,
    base_branch: str = "",
    strategy: str = "merge",
) -> ConflictInfo | None:
    """Materialize the validated head and refuse drift before base integration."""
    if not _GIT_OID.fullmatch(head_sha):
        raise ValueError("PR checkout requires a full validated PR head SHA")
    _clone_checkout_on(
        worktree_dir,
        branch_name,
        start_point=branch_name,
        exact_sha=head_sha,
        fetch_exact_sha=True,
    )
    if base_branch:
        fetch_ref(worktree_dir, base_branch)
    require_pinned_pr_head(worktree_dir, branch_name, head_sha)
    if base_branch:
        return _apply_resolve_strategy(
            worktree_dir=worktree_dir,
            base_branch=base_branch,
            strategy=strategy,
        )
    return None


def _checkout_head_via_transport(checkout_dir: Path) -> str:
    """Read a checkout's HEAD through the file transport from a scratch directory.

    Host Git never runs inside an agent checkout, read or write.
    """
    with TemporaryDirectory(prefix="kew-checkout-head-") as query_dir:
        listed = run(
            ["git", "ls-remote", str(checkout_dir), "HEAD"],
            cwd=Path(query_dir),
            env={**_checkout_read_env(), "GIT_ALLOW_PROTOCOL": "file"},
            check=False,
        )
    if listed.returncode != 0:
        raise RuntimeError(
            "cannot run: PR checkout HEAD could not be read: "
            + _git_failure_detail(listed)
        )
    for line in (listed.stdout or "").splitlines():
        sha, _, ref = line.partition("\t")
        if ref == "HEAD" and _GIT_OID.fullmatch(sha):
            return sha
    raise RuntimeError("cannot run: PR checkout HEAD could not be read")


def require_pinned_pr_head(worktree_dir: Path, branch_name: str, head_sha: str) -> None:
    """Require exact checkout and remote heads before integration or agent launch."""
    actual_head = _checkout_head_via_transport(worktree_dir)
    if actual_head != head_sha:
        raise RuntimeError(
            f"cannot run: PR checkout HEAD {actual_head} "
            f"differs from validated SHA {head_sha}"
        )
    remote_head = _operator_remote_branch_head(_repo_root(), branch_name)
    if remote_head != head_sha:
        raise RuntimeError(
            f"cannot run: PR branch {branch_name!r} moved from validated SHA "
            f"{head_sha} "
            f"to {remote_head} before launch"
        )


def _reuse_existing_worktree(
    worktree_dir: Path,
    branch_name: str,
    base_branch: str,
    *,
    config: DispatchConfig | None = None,
) -> bool:
    """Reuse a preserved worktree when it exists and is on the expected branch.

    Returns ``True`` when the worktree was materialized in place (the caller
    should integrate base into it); ``False`` when no usable worktree exists and
    the caller must create one fresh.

    A branch that diverged from its remote (``git pull --ff-only`` fails) is
    still reused: with *base_branch* provided, the base integration that follows
    reconciles it; with no base to integrate, there is nothing left to try, so
    the divergence is a hard error.
    """
    if not worktree_dir.exists():
        return False
    if config is not None and _canonical_never_reuses(worktree_dir, config):
        return False

    if _replace_legacy_linked_worktree(worktree_dir):
        return False

    branch_check = run(
        ["git", "-C", str(worktree_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        check=False,
    )
    current_branch = branch_check.stdout.strip() if branch_check.returncode == 0 else ""

    if current_branch != branch_name:
        _warn(
            f"Worktree at {worktree_dir} is on branch '{current_branch}', "
            f"expected '{branch_name}'. Recreating."
        )
        run(
            ["git", "worktree", "remove", str(worktree_dir), "--force"],
            check=False,
        )
        return False

    pull_result = run(
        ["git", "-C", str(worktree_dir), "pull", "--ff-only", "--quiet"],
        check=False,
    )
    if pull_result.returncode != 0 and not base_branch:
        raise RuntimeError(
            f"git pull --ff-only failed in {worktree_dir} for branch "
            f"{branch_name} (exit {pull_result.returncode})"
        )
    return True


def _replace_legacy_linked_worktree(worktree_dir: Path) -> bool:
    """Replace a clean linked worktree, or refuse one with pending work."""
    if not is_linked_worktree(worktree_dir):
        return False
    if has_uncommitted_changes(worktree_dir):
        raise RuntimeError(
            f"{worktree_dir} is a legacy linked worktree sharing the "
            "operator's .git and has uncommitted changes. Commit, stash, "
            "or remove it; kew will then replace it with an isolated clone."
        )
    _warn(
        f"Replacing legacy linked worktree at {worktree_dir} with an "
        "isolated clone (it shared the operator's .git)."
    )
    discard_checkout(worktree_dir, release_claim=False)
    return True


def _canonical_never_reuses(worktree_dir: Path, config: DispatchConfig) -> bool:
    """Canonical mode never runs git in an existing agent checkout: a ``.git``
    file (a linked worktree, or a pointer an agent wrote) is refused from its
    mode alone, anything else is moved aside intact. False
    only on the escape hatch, whose git-based reuse follows."""
    if config.publication.publish != "canonical":
        return False
    if is_linked_worktree(worktree_dir):
        raise RuntimeError(
            f"{worktree_dir} carries a .git file (a linked worktree or an "
            "agent-written pointer); canonical publication runs no git inside "
            "it. Move or remove the directory and retry"
        )
    quarantine_agent_checkout(
        worktree_dir, config, reason="a previous run left this checkout"
    )
    return True


def is_linked_worktree(path: Path) -> bool:
    """True when *path* is a linked worktree sharing another repository's ``.git``.

    A linked worktree's ``.git`` is a FILE (``gitdir: <elsewhere>``); a
    standalone clone's is a directory.
    """
    mode = _lstat_mode(path / ".git")
    return mode is not None and stat.S_ISREG(mode)


def _lstat_mode(path: Path) -> int | None:
    """Return *path*'s own mode without following links."""
    if not os.path.lexists(path):
        return None
    try:
        return path.lstat().st_mode
    except OSError as exc:
        _warn(f"Could not inspect checkout metadata at {path}: {exc}")
        return None


def _has_own_git_metadata(dot_git: Path) -> bool:
    """True when HEAD and objects belong directly to this ``.git`` directory."""
    head_mode = _lstat_mode(dot_git / "HEAD")
    objects_mode = _lstat_mode(dot_git / "objects")
    return (
        head_mode is not None
        and stat.S_ISREG(head_mode)
        and objects_mode is not None
        and stat.S_ISDIR(objects_mode)
    )


def _alternates_stay_inside_checkout(path: Path, dot_git: Path) -> bool:
    """Reject an alternate object store that resolves outside *path*."""
    alternates = dot_git / "objects" / "info" / "alternates"
    if not os.path.lexists(alternates):
        return True
    mode = _lstat_mode(alternates)
    checkout_root = path.resolve()
    if (
        mode is None
        or not stat.S_ISREG(mode)
        or not alternates.resolve().is_relative_to(checkout_root)
    ):
        return False
    try:
        entries = alternates.read_text().splitlines()
    except (OSError, UnicodeError) as exc:
        _warn(f"Could not inspect git object alternates at {alternates}: {exc}")
        return False
    base = alternates.parent
    for entry in entries:
        raw_path = Path(entry.strip())
        if not entry.strip():
            continue
        alternate = raw_path if raw_path.is_absolute() else base / raw_path
        if not alternate.resolve().is_relative_to(checkout_root):
            return False
    return True


def is_safe_standalone_clone(path: Path) -> bool:
    """True only for a clone whose git metadata is contained in *path*."""
    path_mode = _lstat_mode(path)
    dot_git = path / ".git"
    dot_git_mode = _lstat_mode(dot_git)
    if (
        path_mode is None
        or not stat.S_ISDIR(path_mode)
        or dot_git_mode is None
        or not stat.S_ISDIR(dot_git_mode)
    ):
        return False
    if not _has_own_git_metadata(dot_git):
        return False
    if os.path.lexists(dot_git / "commondir"):
        return False
    return _alternates_stay_inside_checkout(path, dot_git)


def linked_worktree_resume_message(path: Path) -> str:
    """Migration guidance for a linked checkout that cannot be resumed."""
    return (
        f"refusing to resume linked worktree at {path}; push the branch or copy "
        "the directory, then remove it and resume"
    )


def unsafe_clone_resume_message(path: Path) -> str:
    """Guidance for a checkout that is not a contained standalone clone."""
    return (
        f"refusing to resume unsafe checkout at {path}; expected a standalone "
        "clone with contained git metadata. Copy any needed work elsewhere, "
        "then remove the checkout and restore it from its pushed branch"
    )


def discard_checkout(checkout_dir: Path, *, release_claim: bool = True) -> None:
    """Remove *checkout_dir* whether it is a linked worktree or a clone."""
    revoke_checkout_generation(checkout_dir)
    root = _repo_root_or_none()
    if root is not None:
        run(
            [
                "git",
                "-C",
                str(root),
                "worktree",
                "remove",
                str(checkout_dir),
                "--force",
            ],
            check=False,
        )
    shutil.rmtree(checkout_dir, ignore_errors=True)
    if root is not None:
        run(["git", "-C", str(root), "worktree", "prune"], check=False)
    if release_claim:
        release_checkout_claim(checkout_dir)


def _create_fresh_worktree(worktree_dir: Path, branch_name: str) -> None:
    """Clone a standalone checkout and place it on ``origin/<branch_name>``.

    A CLONE, not ``git worktree add``.
    """
    _clone_checkout_on(worktree_dir, branch_name, start_point=branch_name)


def _repo_root() -> Path:
    """The repository agent checkouts are cloned from — the operator's own."""
    root = _repo_root_or_none()
    if root is None:
        raise RuntimeError("cannot locate the repository root to clone from")
    return root


def operator_repo_root() -> Path | None:
    """The operator's own checkout, or ``None`` outside a repository.

    Public seam for host-side reads that must land on a root the dispatched
    run cannot write.
    """
    try:
        start = Path.cwd()
    except OSError as exc:
        _warn(
            "cannot locate the operator repository root "
            f"({exception_text(exc)}); prompts fall back to packaged artifacts"
        )
        return None
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _repo_root_or_none() -> Path | None:
    """:func:`_repo_root` for cleanup paths, which must not raise."""
    result = run(
        ["git", "rev-parse", "--show-toplevel"],
        check=False,
        env=trusted_git_env(),
    )
    root = result.stdout.strip() if result.returncode == 0 else ""
    return Path(root) if root else None


def integrate_base_branch(
    *,
    worktree_dir: Path,
    base_branch: str,
    strategy: str,
) -> ConflictInfo | None:
    """Public seam over :func:`_apply_resolve_strategy`."""
    return _apply_resolve_strategy(
        worktree_dir=worktree_dir,
        base_branch=base_branch,
        strategy=strategy,
    )


_MAX_GIT_DETAIL_CHARS = 500


def _truncate_git_detail(text: str) -> str:
    """Keep git's own diagnosis, bounded — it lands in a status_reason."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= _MAX_GIT_DETAIL_CHARS:
        return collapsed
    return collapsed[: _MAX_GIT_DETAIL_CHARS - 1] + "…"


def _fetched_base_sha(worktree_dir: Path, base_branch: str) -> str:
    """Return the fetched base commit or fail before agent dispatch."""
    result = run(
        [
            "git",
            "-C",
            str(worktree_dir),
            "rev-parse",
            "--verify",
            f"origin/{base_branch}^{{commit}}",
        ],
        check=False,
    )
    base_sha = result.stdout.strip() if result.returncode == 0 else ""
    if not base_sha:
        raise BaseIntegrationError(
            base_branch, "cannot resolve the fetched base commit"
        )
    return base_sha


def _apply_resolve_strategy(
    *,
    worktree_dir: Path,
    base_branch: str,
    strategy: str,
) -> ConflictInfo | None:
    """Apply merge or rebase strategy to integrate base branch changes.

    Returns ConflictInfo if conflicts remain, None if resolved cleanly.
    """
    git_env = untrusted_checkout_git_env(include_identity=True)
    if strategy == "rebase":
        rebase_result = run(
            ["git", "-C", str(worktree_dir), "rebase", f"origin/{base_branch}"],
            check=False,
            env=git_env,
        )
        if rebase_result.returncode == 0:
            return None
        run(
            ["git", "-C", str(worktree_dir), "rebase", "--abort"],
            check=False,
            env=git_env,
        )

    merge_result = run(
        ["git", "-C", str(worktree_dir), "merge", f"origin/{base_branch}"],
        check=False,
        env=git_env,
    )
    if merge_result.returncode == 0:
        return None

    diff_result = run(
        [
            "git",
            "-C",
            str(worktree_dir),
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "--diff-filter=U",
        ],
        check=False,
        env=git_env,
    )
    conflicted = [f for f in diff_result.stdout.strip().split("\n") if f]
    if not conflicted:
        detail = (merge_result.stderr or merge_result.stdout or "").strip()
        raise BaseIntegrationError(
            base_branch,
            _truncate_git_detail(detail)
            or f"git merge exited {merge_result.returncode} with no output",
        )
    return ConflictInfo(
        strategy_used="merge",
        conflicted_files=conflicted,
        base_branch=base_branch,
        base_sha=_fetched_base_sha(worktree_dir, base_branch),
    )


def reuse_or_restore_worktree(
    *,
    issue_num: int,
    config: DispatchConfig,
    item_id: str | None = None,
    provider: str = "github",
    expected_generation: str = "",
    on_restore: Callable[[Path], None] | None = None,
    replace_existing: bool = True,
) -> Path:
    """Return the loop's EXISTING worktree, or restore it from the pushed branch.

    A wrong-branch / detached-HEAD dir is removed and restored. Fail-closed: no
    usable worktree AND no pushed branch -> raise.

    *item_id* threads the opaque work-item id; when given, the branch
    name and worktree directory derive from ``branch_slug(item_id)``.
    *expected_generation* refuses a replaced existing checkout before Git.
    *on_restore* durably binds the fresh host generation before it is returned.
    *replace_existing* False refuses, before any Git write, to remove an
    existing checkout that sits on another branch.
    The calling thread must hold the checkout claim through the resumed session.
    """
    slug = _item_slug(issue_num, item_id, provider)
    branch_name = f"{config.branches.prefix}{slug}"
    worktree_dir = dispatch_checkout_path(
        config, issue_num=issue_num, item_id=item_id, provider=provider
    )
    require_checkout_claim(worktree_dir)
    if not expected_generation:
        raise RuntimeError(
            "loop has no recorded checkout generation; start a fresh loop with "
            "kew dispatch <issue> --loop"
        )
    if worktree_dir.exists():
        hold_checkout_generation(worktree_dir, expected_generation)
        if not is_safe_standalone_clone(worktree_dir):
            message = (
                linked_worktree_resume_message(worktree_dir)
                if is_linked_worktree(worktree_dir)
                else unsafe_clone_resume_message(worktree_dir)
            )
            raise RuntimeError(message)
        head = run(
            ["git", "-C", str(worktree_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            check=False,
            capture=True,
        )
        if head.returncode == 0 and head.stdout.strip() == branch_name:
            return worktree_dir
        if not replace_existing:
            raise RuntimeError(
                f"loop checkout at {worktree_dir} is not on {branch_name}; its "
                "commits may exist nowhere else and its recorded checkout "
                "binding cannot be rebound, so the checkout is preserved; "
                "start a fresh loop with kew dispatch <issue> --loop"
            )
        release_checkout_binding(worktree_dir)
        run(
            ["git", "worktree", "remove", str(worktree_dir), "--force"],
            check=False,
            capture=True,
        )
    restored = _restore_worktree(worktree_dir, branch_name)
    revoke_checkout_generation(restored)
    write_checkout_generation(restored)
    if on_restore is not None:
        on_restore(restored)
    return restored


def _restore_worktree(worktree_dir: Path, branch_name: str) -> Path:
    """Recreate a worktree from the pushed branch (fail-closed if absent)."""
    require_checkout_claim(worktree_dir)
    if not remote_branch_exists(branch_name):
        raise RuntimeError(
            f"cannot restore worktree for branch {branch_name!r}: no usable local "
            "worktree and no pushed branch on origin"
        )
    run(["git", "fetch", "origin", branch_name, "--quiet"], check=False, capture=True)
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        _clone_checkout_on(worktree_dir, branch_name, start_point=branch_name)
    except Exception as exc:
        raise RuntimeError(
            f"failed to restore worktree for branch {branch_name!r}: {exc}"
        ) from exc
    return worktree_dir


def has_commits_ahead_of_base(
    checkout_dir: Path, base_branch: str, *, operator_repo: Path, branch: str = ""
) -> bool:
    """Does the checkout's HEAD carry commits no published branch holds?

    The base is never read from the checkout: an agent that commits and then
    runs ``git update-ref refs/remotes/origin/<base> HEAD`` in its own clone
    makes any count against that ref zero.

    A HEAD the base lacks is asked of the item branch on the operator's origin
    as well, fetched the same way; only a commit neither holds is work.

    A branch with no commit yet has none to lose; any other answer that
    cannot be read — an unreadable HEAD, a base or item branch that cannot
    be fetched — reads as commits to preserve (safe default).
    """
    env = checkout_object_env()
    head = run(
        _checkout_read_command(checkout_dir, "rev-parse", "-q", "--verify", "HEAD"),
        check=False,
        env=env,
    )
    sha = (head.stdout or "").strip()
    if head.returncode == 1 and not sha:
        return False
    if head.returncode != 0 or _GIT_OID.fullmatch(sha) is None:
        return True
    if _operator_branch_holds(operator_repo, sha, base_branch):
        return False
    if not branch or branch == base_branch:
        return True
    return not _operator_branch_holds(operator_repo, sha, branch, ask_origin_first=True)


def _operator_branch_holds(
    operator_repo: Path, sha: str, branch: str, *, ask_origin_first: bool = False
) -> bool:
    """Is *sha* on *branch* as the operator's origin holds it now?

    Every answer git could not give reads ``False``.
    """
    try:
        if ask_origin_first and not _operator_branch_published(operator_repo, branch):
            return False
        return operator_commit_on_base(operator_repo, sha, branch)
    except RuntimeError as exc:
        _warn(f"{sha} counts as unpublished: {branch!r} on origin: {exc}")
        return False


def has_uncommitted_changes(worktree_dir: Path) -> bool:
    """Check if a worktree has uncommitted changes (staged, unstaged, or untracked).

    Returns True if there are changes or if git status fails (safe default).

    Untracked files are listed unconditionally. Ignored paths stay excluded.

    An index entry flagged assume-unchanged or skip-worktree is excluded from
    the status scan by design, so a checkout that carries either flag is
    reported dirty outright.
    """
    env = checkout_content_read_env(worktree_dir)
    if env is None:
        return True
    result = run(_hardened_status_command(worktree_dir), check=False, env=env)
    if result.returncode != 0:
        return True
    if result.stdout.strip():
        return True
    if _index_hides_tracked_paths(worktree_dir):
        return True
    return _submodules_dirty(worktree_dir)


def _submodules_dirty(worktree_dir: Path) -> bool:
    """Whether any submodule of the checkout holds uncommitted content."""
    checked_out = _checked_out_submodules(worktree_dir)
    if checked_out is None or _unlisted_submodule_checkout(worktree_dir, checked_out):
        return True
    for path in checked_out:
        inner_env = checkout_content_read_env(worktree_dir / path)
        if inner_env is None:
            return True
        inner = run(
            _hardened_status_command(worktree_dir / path), check=False, env=inner_env
        )
        if inner.returncode != 0 or inner.stdout.strip():
            return True
    return False


def _unlisted_submodule_checkout(worktree_dir: Path, checked_out: list[str]) -> bool:
    """Whether a gitlink holds a repository ``git submodule status`` skipped.

    A gitlink whose directory still holds a ``.git`` is a repository whose
    content nothing here inspected, so it counts as dirty. Unreadable index
    state counts as dirty, the safe default.
    """
    listed_paths = set(checked_out)
    for parent in ("", *checked_out):
        listed = run(
            _checkout_read_command(worktree_dir / parent, "ls-files", "-s", "-z"),
            check=False,
            env=_checkout_read_env(),
        )
        if listed.returncode != 0:
            return True
        for entry in listed.stdout.split("\0"):
            meta, _, path = entry.partition("\t")
            if not meta.startswith("160000 "):
                continue
            gitlink = f"{parent}/{path}" if parent else path
            if gitlink not in listed_paths and os.path.lexists(
                worktree_dir / gitlink / ".git"
            ):
                return True
    return False


def _hardened_status_command(directory: Path) -> list[str]:
    """``git status --porcelain`` with every hiding knob forced off.

    A submodule's recorded commit is compared, but not its dirt (``dirty``),
    so the caller runs this command inside each submodule instead.
    """
    return _checkout_read_command(
        directory,
        "--no-optional-locks",
        "-c",
        "status.showUntrackedFiles=all",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignore-submodules=dirty",
    )


def _index_hides_tracked_paths(worktree_dir: Path) -> bool:
    """Whether any index entry is flagged assume-unchanged (lowercase tag) or
    skip-worktree (``S``), which ``git status`` silently skips. Every
    initialized submodule is inspected too. Unreadable index state counts as
    hidden, the safe default."""
    listings = (
        _checkout_read_command(worktree_dir, "ls-files", "-v", "-z"),
        _checkout_read_command(
            worktree_dir,
            "submodule",
            "--quiet",
            "foreach",
            "--recursive",
            "git -c core.fsmonitor=false ls-files -v -z",
        ),
    )
    for argv in listings:
        listed = run(argv, check=False, env=_checkout_read_env())
        if listed.returncode != 0:
            return True
        if _any_flagged_index_entry(listed.stdout):
            return True
    return _retained_submodule_state(worktree_dir)


def _retained_submodule_state(worktree_dir: Path) -> bool:
    """Whether a submodule without a checked-out worktree still has a module."""
    stored = _stored_module_repositories(worktree_dir)
    if stored is None:
        return True
    checked_out = _checked_out_submodules(worktree_dir)
    if checked_out is None:
        return True
    if not stored and not checked_out:
        return False
    live_git_dirs = {_submodule_git_dir(worktree_dir / path) for path in checked_out}
    if None in live_git_dirs:
        return True
    if any(repo.resolve() not in live_git_dirs for repo in stored):
        return True
    return any(_submodule_head_unpublished(worktree_dir / path) for path in checked_out)


def _checked_out_submodules(worktree_dir: Path) -> list[str] | None:
    """Paths of every initialized, checked-out submodule, recursively."""
    status = run(
        _checkout_read_command(worktree_dir, "submodule", "status", "--recursive"),
        check=False,
        env=_checkout_read_env(),
    )
    if status.returncode != 0:
        return None
    return [
        line[1:].split(" ", 2)[1]
        for line in status.stdout.splitlines()
        if line and not line.startswith("-") and len(line.split(" ", 2)) >= 2
    ]


def _submodule_git_dir(path: Path) -> Path | None:
    located = run(
        _checkout_read_command(path, "rev-parse", "--absolute-git-dir"),
        check=False,
        env=_checkout_read_env(),
    )
    if located.returncode != 0 or not located.stdout.strip():
        return None
    return Path(located.stdout.strip()).resolve()


def _submodule_head_unpublished(path: Path) -> bool:
    """Whether no remote-tracking ref of *path* contains its HEAD (local proof)."""
    read_env = _checkout_read_env()
    head = run(
        _checkout_read_command(path, "rev-parse", "HEAD"), check=False, env=read_env
    )
    if head.returncode != 0:
        return True
    containing = run(
        _checkout_read_command(
            path,
            "for-each-ref",
            "--contains",
            head.stdout.strip(),
            "--format=%(refname)",
            "refs/remotes/",
        ),
        check=False,
        env=read_env,
    )
    if containing.returncode != 0:
        return True
    return not containing.stdout.strip()


def _stored_module_repositories(worktree_dir: Path) -> list[Path] | None:
    """Every submodule repository git keeps under this checkout's git dir.

    ``None`` when git cannot say where the store is: the safe answer.
    """
    located = run(
        _checkout_read_command(worktree_dir, "rev-parse", "--git-path", "modules"),
        check=False,
        env=_checkout_read_env(),
    )
    if located.returncode != 0:
        return None
    if not located.stdout.strip():
        return []
    root = Path(located.stdout.strip())
    if not root.is_absolute():
        root = worktree_dir / root
    if not root.is_dir():
        return []
    found: list[Path] = []
    _walk_module_store(root, found)
    return found


def _walk_module_store(store: Path, found: list[Path]) -> None:
    for child in sorted(store.iterdir()):
        if not child.is_dir():
            continue
        if (child / "HEAD").exists() and (child / "config").exists():
            found.append(child)
            nested = child / "modules"
            if nested.is_dir():
                _walk_module_store(nested, found)
        else:
            _walk_module_store(child, found)


def _any_flagged_index_entry(listing: str) -> bool:
    for entry in listing.split("\0"):
        if not entry:
            continue
        tag = entry[0]
        if tag == "S" or tag.islower():
            return True
    return False


def _publication_push_command(
    branch: str,
    *,
    force_with_lease: bool,
    expected_remote_sha: str | None,
    repo: str | None,
    head_sha: str,
) -> tuple[list[str], dict[str, str]]:
    """Build a non-interactive detached push of exactly the scanned commit."""
    remote, publication_env = _publication_remote(repo)
    command = ["git", "push", "--no-follow-tags"]
    if expected_remote_sha is not None:
        command.append(f"--force-with-lease={branch}:{expected_remote_sha}")
    elif force_with_lease:
        command.append("--force-with-lease")
    command.extend([remote, f"{head_sha}:refs/heads/{branch}"])
    push_env = checkout_object_env(
        publication_env if publication_env is not None else os.environ
    )
    return command, push_env


def _publication_remote(repo: str | None) -> tuple[str, dict[str, str] | None]:
    """Return the remote and environment used for host publication."""
    publication_env = publication_git_env()
    from kew.repo_host import repo_host

    remote = (
        f"https://{repo_host()}/{repo}.git"
        if publication_env is not None and repo
        else "origin"
    )
    return remote, publication_env


def publication_remote_sha(
    worktree_dir: Path, branch: str, *, repo: str | None = None
) -> str:
    """Resolve a branch tip without asking git to inspect *worktree_dir*."""
    del worktree_dir
    remote = publication_remote(repo)
    with TemporaryDirectory(prefix="kew-publication-query-") as temp:
        return remote_branch_sha(remote, branch, scratch=Path(temp))


def republish_agent_head(
    worktree_dir: Path,
    branch: str,
    *,
    expected_sha: str,
    observed_sha: str,
    commit_message: str,
    repo: str | None = None,
    store: RunStore | None = None,
    run_id: str | None = None,
    producer_run_id: str | None = None,
    item_id: str | None = None,
) -> CanonicalPublication:
    """Replace an agent-pushed head with a host-built commit of its tree.

    The node's acceptance contracts are read for the run's own item; *item_id*
    is the fallback when the ledger holds no row for the run.
    """
    remote = publication_remote(repo)
    item = _intent_item_id(store, run_id=run_id, item_id=item_id, branch=branch)
    with TemporaryDirectory(prefix="kew-publication-republish-") as temp:
        return _republish_agent_head_canonical(
            worktree_dir,
            remote=remote,
            branch=branch,
            expected_sha=expected_sha,
            observed_sha=observed_sha,
            message=commit_message,
            identity=host_commit_identity(),
            output_guard=_output_guard(
                store, run_id=run_id, producer_run_id=producer_run_id
            ),
            scratch=Path(temp),
            acceptance=acceptance_contracts(store, item),
        )


def _output_guard(
    store: RunStore | None,
    *,
    run_id: str | None,
    producer_run_id: str | None,
) -> Callable[[OutputScanTarget], None]:
    """The credential scan every host push of agent output runs first."""
    from kew.publication_credentials import publication_output_guard

    return publication_output_guard(
        store, run_id=run_id, producer_run_id=producer_run_id
    )


def _guard_checkout_output(
    worktree_dir: Path,
    branch: str,
    *,
    expected_remote_sha: str | None,
    store: RunStore | None,
    run_id: str | None,
    producer_run_id: str | None,
    repo: str | None,
    merged_base_sha: str | None = None,
) -> str:
    """Scan every object the escape hatch will push; return the scanned head.

    The excluded tip is the remote head, asked of the remote, never the
    checkout's own agent-writable ``origin/<branch>`` ref.
    """
    base = expected_remote_sha or publication_remote_sha(
        worktree_dir, branch, repo=repo
    )
    head = _local_commit(worktree_dir, "HEAD")
    if not base or not head:
        raise PublicationError(
            "push", f"cannot resolve the commits to scan for branch {branch!r}"
        )
    _output_guard(store, run_id=run_id, producer_run_id=producer_run_id)(
        OutputScanTarget(
            repository=worktree_dir,
            base_sha=base,
            head_sha=head,
            env=checkout_object_env(),
        )
    )
    filter_checkout_range(
        worktree_dir,
        base_sha=base,
        head_sha=head,
        env=checkout_object_env(),
        merged_base_sha=merged_base_sha,
    )
    return head


def _checkout_merged_base_head(
    worktree_dir: Path, merged_base_branch: str | None, *, repo: str | None
) -> str | None:
    """The base branch's remote head for the checkout filter, or None.

    Asked of the publication remote. Best effort: no answer only takes the
    exemption away.
    """
    if not merged_base_branch:
        return None
    try:
        return (
            publication_remote_sha(worktree_dir, merged_base_branch, repo=repo) or None
        )
    except Exception as exc:  # noqa: BLE001 — losing the exemption is the cost
        _warn(f"base branch {merged_base_branch!r} could not be resolved: {exc}")
        return None


def _local_commit(worktree_dir: Path, ref: str) -> str:
    result = run(
        _checkout_read_command(
            worktree_dir, "rev-parse", "--verify", f"{ref}^{{commit}}"
        ),
        check=False,
        env=checkout_object_env(),
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _remote_branch_sha(
    worktree_dir: Path, branch: str, *, repo: str | None = None
) -> str:
    """Resolve the current remote branch tip without trusting *worktree_dir*."""
    return publication_remote_sha(worktree_dir, branch, repo=repo)


def _assert_publication_target(
    worktree_dir: Path,
    branch: str,
    expected_sha: str,
    *,
    repo: str | None = None,
) -> bool:
    """Refuse to publish unless *branch* still points at *expected_sha*.

    Identity mismatch is a hard refusal, not a merge.
    Returns ``True`` when the review commit is already present remotely.
    """
    actual = _remote_branch_sha(worktree_dir, branch, repo=repo)
    if not actual:
        raise RuntimeError(
            f"cannot bind publication for branch {branch!r}: origin/{branch} "
            f"is unresolvable"
        )
    if actual == expected_sha:
        return False

    obj_env = checkout_object_env()
    local = run(
        _checkout_read_command(worktree_dir, "rev-parse", "--verify", "HEAD^{commit}"),
        check=False,
        env=obj_env,
    )
    local_sha = local.stdout.strip() if local.returncode == 0 else ""
    if (
        local_sha
        and local_sha != expected_sha
        and not has_uncommitted_changes(worktree_dir)
        and run(
            _checkout_read_command(
                worktree_dir, "merge-base", "--is-ancestor", expected_sha, local_sha
            ),
            check=False,
            env=obj_env,
        ).returncode
        == 0
        and run(
            _checkout_read_command(
                worktree_dir, "merge-base", "--is-ancestor", local_sha, actual
            ),
            check=False,
            env=obj_env,
        ).returncode
        == 0
    ):
        return True

    raise PublicationHeadMovedError(expected_sha, actual, branch)


def _commit_publication_worktree(worktree_dir: Path, commit_message: str) -> None:
    """Commit the runner's edits, preserving typed publication failures.

    Built by plumbing under an inert git environment, so no hook, fsmonitor,
    filter or signing program the checkout names runs on the host.
    """
    try:
        commit_checkout_worktree(worktree_dir, commit_message)
    except PublicationError:
        raise
    except Exception as exc:
        raise PublicationError("commit", exc) from exc


def _publication_ahead_count(
    worktree_dir: Path,
    branch: str,
    *,
    remote_sha: str | None = None,
    repo: str | None = None,
) -> int:
    """Prove how many commits the local review is ahead of the remote."""
    obj_env = checkout_object_env()
    base_ref = remote_sha or _remote_branch_sha(worktree_dir, branch, repo=repo)
    if (
        not base_ref
        or run(
            _checkout_read_command(
                worktree_dir, "cat-file", "-e", f"{base_ref}^{{commit}}"
            ),
            check=False,
            env=obj_env,
        ).returncode
        != 0
    ):
        base_ref = f"origin/{branch}"
    ahead = run(
        _checkout_read_command(
            worktree_dir, "rev-list", "--count", f"{base_ref}..HEAD"
        ),
        check=False,
        env=obj_env,
    )
    if ahead.returncode != 0 or not ahead.stdout.strip().isdigit():
        raise PublicationError(
            "push", f"cannot prove publication state for branch {branch!r}"
        )
    return int(ahead.stdout.strip())


def _push_publication(
    worktree_dir: Path,
    branch: str,
    *,
    force_with_lease: bool,
    expected_remote_sha: str | None,
    repo: str | None,
    head_sha: str,
) -> None:
    """Push a proven-ahead review worktree and classify transport failures."""
    command, push_env = _publication_push_command(
        branch,
        force_with_lease=force_with_lease,
        expected_remote_sha=expected_remote_sha,
        repo=repo,
        head_sha=head_sha,
    )
    pushed = run(command, cwd=worktree_dir, check=False, env=push_env)
    if pushed.returncode != 0:
        detail = (pushed.stderr or pushed.stdout or "").strip()[:200]
        if expected_remote_sha is not None:
            actual = _remote_branch_sha(worktree_dir, branch, repo=repo)
            if actual != expected_remote_sha or "stale info" in detail.lower():
                raise PublicationHeadMovedError(
                    expected_remote_sha, actual or "unresolved", branch
                )
        raise PublicationError(
            "push", f"host publication failed for branch {branch!r}: {detail}"
        )


def publish_existing_pr_branch(
    worktree_dir: Path,
    branch: str,
    *,
    commit_message: str,
    force_with_lease: bool = False,
    expected_remote_sha: str | None = None,
    repo: str | None = None,
    publish: Literal["canonical", "checkout"] = "canonical",
    dangerously_skip_containment: bool = False,
    store: RunStore | None = None,
    run_id: str | None = None,
    item_id: str | None = None,
    producer_run_id: str | None = None,
    merged_base_branch: str | None = None,
    integrated_base_sha: str | None = None,
    before_push: Callable[[], object] | None = None,
) -> bool | CanonicalPublication | CanonicalNoChange:
    """Publish runner edits onto an existing PR branch from the host.

    Canonical mode returns explicit publication or no-change evidence.
    Checkout mode returns a boolean. Indeterminate publication raises.

    *expected_remote_sha* binds the push to the PR head the caller intends to
    update. ``before_push`` runs only when a new head will be pushed.

    *merged_base_branch* names the branch this checkout may have merged — the
    PR's own base. Omitted, every protected path in the publication diff stops
    for a person, base merge included.

    *integrated_base_sha* is the base commit kew's OWN base integration merged
    into this checkout before the agent ran. Canonical mode publishes it as the
    commit's SECOND parent, so the merge the host really made is recorded
    instead of flattened.
    """
    if store is not None and (run_id or producer_run_id):
        from kew.publication_credentials import ensure_publication_credentials

        ensure_publication_credentials(
            store,
            run_id=run_id or producer_run_id or "",
            producer_run_id=producer_run_id,
        )
    mode = select_publication_mode(
        publish,
        dangerously_skip_containment=dangerously_skip_containment,
        store=store,
        run_id=run_id,
        item_id=item_id,
        branch=branch,
        repo=repo,
    )
    if mode == "canonical":
        return _publish_existing_pr_branch_canonical(
            worktree_dir,
            branch,
            commit_message=commit_message,
            expected_remote_sha=expected_remote_sha,
            repo=repo,
            store=store,
            run_id=run_id,
            item_id=_intent_item_id(
                store, run_id=run_id, item_id=item_id, branch=branch
            ),
            producer_run_id=producer_run_id,
            merged_base_branch=merged_base_branch,
            integrated_base_sha=integrated_base_sha,
            before_push=before_push,
        )
    return _publish_existing_pr_branch_checkout(
        worktree_dir,
        branch,
        commit_message=commit_message,
        force_with_lease=force_with_lease,
        expected_remote_sha=expected_remote_sha,
        repo=repo,
        store=store,
        run_id=run_id,
        item_id=item_id,
        producer_run_id=producer_run_id,
        merged_base_branch=merged_base_branch,
        integrated_base_sha=integrated_base_sha,
        before_push=before_push,
    )


def _publish_existing_pr_branch_checkout(
    worktree_dir: Path,
    branch: str,
    *,
    commit_message: str,
    force_with_lease: bool,
    expected_remote_sha: str | None,
    repo: str | None,
    store: RunStore | None,
    run_id: str | None,
    item_id: str | None,
    producer_run_id: str | None,
    merged_base_branch: str | None,
    integrated_base_sha: str | None,
    before_push: Callable[[], object] | None,
) -> bool:
    """The checkout escape hatch: commit, scan, then push only a new head.

    The merged base is judged as canonically: kew's own integration, else the
    base branch's remote head, never the checkout's refs.
    """
    if expected_remote_sha is not None and _assert_publication_target(
        worktree_dir, branch, expected_remote_sha, repo=repo
    ):
        return False

    _commit_publication_worktree(worktree_dir, commit_message)
    if (
        _publication_ahead_count(
            worktree_dir, branch, remote_sha=expected_remote_sha, repo=repo
        )
        == 0
    ):
        return False
    scanned_head = _guard_checkout_output(
        worktree_dir,
        branch,
        expected_remote_sha=expected_remote_sha,
        store=store,
        run_id=run_id,
        producer_run_id=producer_run_id,
        repo=repo,
        merged_base_sha=integrated_base_sha
        or _checkout_merged_base_head(worktree_dir, merged_base_branch, repo=repo),
    )
    if before_push is not None:
        before_push()
    _record_checkout_intent(
        worktree_dir,
        store=store,
        run_id=run_id,
        item_id=item_id,
        branch=branch,
        expected_remote_sha=expected_remote_sha,
    )
    _push_publication(
        worktree_dir,
        branch,
        force_with_lease=force_with_lease,
        expected_remote_sha=expected_remote_sha,
        repo=repo,
        head_sha=scanned_head,
    )
    return True


def _record_checkout_intent(
    worktree_dir: Path,
    *,
    store: RunStore | None,
    run_id: str | None,
    item_id: str | None,
    branch: str,
    expected_remote_sha: str | None,
) -> None:
    """Record the checkout escape hatch's commit before its push."""
    on_intent = _intent_recorder(
        store,
        run_id=run_id,
        item_id=item_id,
        branch=branch,
        parent_sha=expected_remote_sha or "",
    )
    if on_intent is not None:
        obj_env = checkout_object_env()
        head = run(
            _checkout_read_command(worktree_dir, "rev-parse", "HEAD"),
            env=obj_env,
        ).stdout.strip()
        tree = run(
            _checkout_read_command(worktree_dir, "rev-parse", "HEAD^{tree}"),
            env=obj_env,
        ).stdout.strip()
        on_intent(head, tree)


def _intent_item_id(
    store: RunStore | None,
    *,
    run_id: str | None,
    item_id: str | None,
    branch: str | None = None,
) -> str | None:
    """Return the run's tracker item, or None for branch scope.

    Standalone review PR numbers are accounting keys, not tracker items.
    A retained run's identity takes precedence over caller fallbacks.
    A standalone review's row names no item of its own, so the item comes from
    the branch it publishes.
    """
    if store is not None and run_id:
        from kew.publication_credentials import publication_run_item

        record = store.get(run_id)
        if record is not None:
            return publication_run_item(record) or _branch_owner_intent_item(
                store, record, branch
            )
    return item_id


def _branch_owner_intent_item(
    store: RunStore, record: Any, branch: str | None
) -> str | None:
    """The item owning *branch*, for a row whose own ``item_id`` cannot say.

    Only a row that abstains from its branch's ownership is resolved this way,
    and only against the branch it is publishing. An unreadable or ambiguously
    owned branch keeps branch scope, so a read that cannot name an owner never
    costs the push itself.
    """
    from kew.publication_credentials import (
        _single_branch_item,
        abstains_from_branch_ownership,
        branch_owner_beside_its_prs,
    )

    if not branch or not abstains_from_branch_ownership(record):
        return None
    try:
        return _single_branch_item(store, branch=branch) or branch_owner_beside_its_prs(
            store, branch=branch
        )
    except Exception as exc:  # noqa: BLE001 — branch scope is the safe fallback
        _warn(
            f"Publication intent for {branch!r}: cannot resolve the branch's "
            f"owning item ({exc}); recording branch scope instead."
        )
        return None


def _intent_recorder(
    store: RunStore | None,
    *,
    run_id: str | None,
    item_id: str | None,
    branch: str,
    parent_sha: str,
) -> Callable[[str, str], None] | None:
    """The ``on_intent`` hook that binds a remediation head to its run.

    Written before the push, so the producer lookup for the next round binds
    the head through ``publication_intent``. An intent is recorded only for a
    run that durably owns it (``_run_owns_branch``): a run without a row, or
    whose row names no branch, records none; a run that names another branch,
    or a kind that never publishes, refuses the publication outright.
    """
    if store is None:
        return None
    if not _run_owns_branch(store, run_id=run_id, branch=branch):
        return None
    item_id = _intent_item_id(store, run_id=run_id, item_id=item_id, branch=branch)

    def on_intent(commit_sha: str, tree_sha: str) -> None:
        from kew.dispatch_core import _record_publication_intent

        _record_publication_intent(
            store,
            run_id=run_id,
            item_id=item_id,
            branch=branch,
            commit_sha=commit_sha,
            tree_sha=tree_sha,
            parent_sha=parent_sha,
        )

    return on_intent


def _run_owns_branch(store: RunStore, *, run_id: str | None, branch: str) -> bool:
    """Whether *run_id*'s row durably names *branch* as the branch it worked on."""
    from kew.publication_credentials import _NON_PUBLICATION_RUN_KINDS

    record = store.get(run_id) if run_id else None
    if record is None:
        _warn(
            f"Publication of {branch!r} records no intent: run {run_id!r} has "
            "no row, so the next round cannot bind the head to it."
        )
        return False
    kind = getattr(record, "run_kind", None)
    if kind in _NON_PUBLICATION_RUN_KINDS:
        raise PublicationError(
            "push",
            f"run {run_id} is a {kind} run and publishes nothing; refusing to "
            f"publish {branch!r} under it",
        )
    recorded = getattr(record, "branch", None)
    if recorded == branch:
        return True
    if not recorded:
        _warn(
            f"Publication of {branch!r} records no intent: run {run_id} names "
            "no branch, so the next round cannot bind the head to it."
        )
        return False
    raise PublicationError(
        "push",
        f"run {run_id} belongs to branch {recorded!r}, not {branch!r}; "
        "refusing to publish",
    )


def _merged_base_head(
    remote: str, merged_base_branch: str | None, *, scratch: Path
) -> str | None:
    """The remote head of the branch this checkout may have merged, or None.

    Resolved from the REMOTE, never from the checkout, and read only by the
    copy-sync rule as the base head to judge against. It never earns the
    protected-path exemption: no parent of the published commit is this head.
    Best effort — an unresolvable branch leaves the rule unarmed.
    """
    if not merged_base_branch:
        return None
    try:
        return remote_branch_sha(remote, merged_base_branch, scratch=scratch) or None
    except Exception as exc:  # noqa: BLE001 — losing the copy-sync rule is the cost
        _warn(f"base branch {merged_base_branch!r} could not be resolved: {exc}")
        return None


def _copy_sync_guard(
    *,
    integrated_base_sha: str | None,
    upstream_head: str | None,
    merged_base_branch: str | None,
) -> CopySync | None:
    """The base head this publication must not introduce by copy, or None."""
    if not integrated_base_sha or not upstream_head or not merged_base_branch:
        return None
    return CopySync(
        sha=upstream_head,
        label=f"origin/{merged_base_branch}",
        integrated=integrated_base_sha,
    )


def _merge_is_in_checkout_history(worktree_dir: Path, integrated_base_sha: str) -> bool:
    """Whether the checkout's git state still carries the host's merge."""
    read_env = checkout_object_env()
    for revision in ("HEAD", "MERGE_HEAD"):
        held = run(
            _checkout_read_command(
                worktree_dir,
                "merge-base",
                "--is-ancestor",
                integrated_base_sha,
                revision,
            ),
            check=False,
            env=read_env,
        )
        if held.returncode == 0:
            return True
    return False


def _checkout_merge_base(worktree_dir: Path, left: str, right: str) -> str | None:
    """Where the two commits forked, or None when the checkout cannot say."""
    forked = run(
        _checkout_read_command(worktree_dir, "merge-base", left, right),
        check=False,
        env=checkout_object_env(),
    )
    sha = (forked.stdout or "").strip()
    return sha if forked.returncode == 0 and sha else None


def _checkout_changed_paths(
    worktree_dir: Path, *revisions: str
) -> frozenset[str] | None:
    """Paths a diff touches, or None when the checkout will not answer.

    One *revisions* entry diffs that commit against the WORKING TREE and
    must use :func:`checkout_content_read_env` so container-modified filter or
    diff drivers never execute on the host.
    """
    env: dict[str, str] | None
    if len(revisions) == 1:
        env = checkout_content_read_env(worktree_dir)
        if env is None:
            return None
        for key, value in _UNTRUSTED_CHECKOUT_GIT_CONFIG:
            _append_git_config(env, key, value)
    else:
        env = checkout_object_env()
    listed = run(
        _checkout_read_command(
            worktree_dir,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "-z",
            *revisions,
        ),
        check=False,
        env=env,
    )
    if listed.returncode != 0:
        return None
    return frozenset(path for path in (listed.stdout or "").split("\0") if path)


def _merge_content_in_published_tree(
    worktree_dir: Path, integrated_base_sha: str, head_sha: str
) -> bool:
    """Whether the tree being published still holds what the merge brought in.

    The pre-integration content is the PR head's, so every path the merge
    changed has to differ from the PR head in the published tree. The guarantee
    is one direction — a path put back to its pre-integration content cannot be
    declared.
    """
    fork_point = _checkout_merge_base(worktree_dir, integrated_base_sha, head_sha)
    if fork_point is None:
        return False
    advanced = _checkout_changed_paths(worktree_dir, fork_point, integrated_base_sha)
    differs = _checkout_changed_paths(worktree_dir, head_sha, integrated_base_sha)
    edited = _checkout_changed_paths(worktree_dir, fork_point, head_sha)
    published = _checkout_changed_paths(worktree_dir, head_sha)
    if advanced is None or differs is None or edited is None or published is None:
        return False
    revisions = (head_sha, fork_point, integrated_base_sha)
    brought_in = {
        path
        for path in advanced & differs
        if path not in edited or not _merge_keeps_head(worktree_dir, revisions, path)
    }
    return not brought_in - published


def _merge_keeps_head(
    worktree_dir: Path, revisions: tuple[str, str, str], path: str
) -> bool:
    """Whether a clean three-way merge of *path* is the PR head's own bytes.

    Merged in memory — ``-p`` prints the result instead of writing it into the
    agent-writable object store — and a conflict, a missing side or an
    unreadable answer all say "brought in", so the only path excused is one git
    itself would have left untouched.
    """
    objects = tuple(f"{revision}:{path}" for revision in revisions)
    try:
        merged = run(
            _checkout_read_command(
                worktree_dir, "merge-file", "-p", "--object-id", *objects
            ),
            check=False,
            env=checkout_object_env(),
        )
        if merged.returncode != 0:
            return False
        current = run(
            _checkout_read_command(worktree_dir, "cat-file", "blob", objects[0]),
            check=False,
            env=checkout_object_env(),
        )
    except UnicodeDecodeError as exc:
        _warn(f"{path!r} could not be merged as text, read as brought in: {exc}")
        return False
    return current.returncode == 0 and current.stdout == merged.stdout


def _integration_not_held(
    worktree_dir: Path, integrated_base_sha: str, head_sha: str
) -> str | None:
    """Why the tree about to be published does not carry the host's merge.

    ``None`` when it does carry it.

    The checkout is read only to VETO the host's record, never to source it: a
    yes adds nothing kew did not already know, so no answer here can promote an
    agent's claim into a parent.
    """
    if not _merge_is_in_checkout_history(worktree_dir, integrated_base_sha):
        return "the base integration was abandoned"
    if not _merge_content_in_published_tree(
        worktree_dir, integrated_base_sha, head_sha
    ):
        return "the content the base integration brought in was undone"
    return None


def _integration_parent(
    remote: str,
    *,
    integrated_base_sha: str | None,
    head_sha: str,
    worktree_dir: Path,
    scratch: Path,
) -> tuple[str, ...]:
    """The second parent that records kew's own base integration, or ``()``.

    The sha is the host's own record of what IT merged — never a value read
    back out of the agent's checkout, where a second parent would be the
    agent's claim rather than kew's fact.

    Nothing is declared unless there is a real integration to declare:

    * No recorded commit.
    * A commit the branch already contains.
    * A merge the published tree no longer holds, in git state or in content.

    An unprovable ancestry answer is none of these, and it HOLDS the
    publication rather than drop the parent.
    """
    if not integrated_base_sha:
        return ()
    not_held = _integration_not_held(
        worktree_dir, integrated_base_sha, head_sha=head_sha
    )
    if not_held:
        _warn(
            f"integrated base {integrated_base_sha[:12]} is not held by the "
            f"checkout being published, publishing without it: {not_held}"
        )
        return ()
    try:
        already_integrated = remote_commit_is_ancestor(
            remote, integrated_base_sha, head_sha, scratch=scratch
        )
    except Exception as exc:  # noqa: BLE001 — every unproven answer holds
        raise PublicationHeld(
            (
                f"integrated base {integrated_base_sha[:12]} could not be proven "
                f"against {head_sha[:12]}, and publishing without it would "
                f"flatten the host's base integration: {exc}",
            )
        ) from exc
    return () if already_integrated else (integrated_base_sha,)


def _publish_existing_pr_branch_canonical(
    worktree_dir: Path,
    branch: str,
    *,
    commit_message: str,
    expected_remote_sha: str | None,
    repo: str | None,
    store: RunStore | None = None,
    run_id: str | None = None,
    item_id: str | None = None,
    producer_run_id: str | None = None,
    merged_base_branch: str | None = None,
    integrated_base_sha: str | None = None,
    before_push: Callable[[], object] | None = None,
) -> CanonicalPublication | CanonicalNoChange:
    remote = publication_remote(repo)
    with TemporaryDirectory(prefix="kew-canonical-publication-") as temp:
        scratch = Path(temp)
        actual = remote_branch_sha(remote, branch, scratch=scratch / "query")
        if not actual:
            raise PublicationError(
                "push", f"cannot resolve publication branch {branch!r}"
            )
        if expected_remote_sha is not None and actual != expected_remote_sha:
            raise PublicationHeadMovedError(expected_remote_sha, actual, branch)
        on_intent = _intent_recorder(
            store, run_id=run_id, item_id=item_id, branch=branch, parent_sha=actual
        )
        upstream_head = _merged_base_head(
            remote, merged_base_branch, scratch=scratch / "merged-base-query"
        )
        try:
            integration = _integration_parent(
                remote,
                integrated_base_sha=integrated_base_sha,
                head_sha=actual,
                worktree_dir=worktree_dir,
                scratch=scratch / "integration-ancestry",
            )
            publication = publish_checkout(
                worktree_dir,
                remote=remote,
                branch=branch,
                parents=(actual, *integration),
                base_sha=actual,
                merged_base_sha=integration[0] if integration else None,
                copy_sync=_copy_sync_guard(
                    integrated_base_sha=integrated_base_sha,
                    upstream_head=upstream_head,
                    merged_base_branch=merged_base_branch,
                ),
                acceptance=acceptance_contracts(store, item_id),
                message=commit_message,
                identity=host_commit_identity(),
                force_with_lease=f"{branch}:{actual}",
                on_intent=on_intent,
                before_push=before_push,
                output_guard=_output_guard(
                    store, run_id=run_id, producer_run_id=producer_run_id
                ),
                push_attempts=PUSH_ATTEMPTS,
                push_delays=PUSH_DELAYS,
                scratch=scratch / "publish",
            )
        except PublicationHeld as exc:
            raise PublicationError("push", exc) from exc
        except PublicationError as exc:
            latest = remote_branch_sha(
                remote, branch, scratch=scratch / "failed-push-query"
            )
            if latest and latest != actual:
                raise PublicationHeadMovedError(actual, latest, branch) from exc
            raise
    return publication


def cleanup_worktree(worktree_dir: Path, branch: str) -> None:
    """Remove a checkout and the branch **kew** created for it."""
    if not worktree_dir.exists():
        return

    discard_checkout(worktree_dir)
    if not branch:
        return
    root = _repo_root_or_none()
    prefix = ["git", "-C", str(root)] if root is not None else ["git"]
    run([*prefix, "branch", "-D", branch], check=False, capture=True)
