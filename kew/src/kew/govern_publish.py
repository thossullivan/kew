"""Certify an untrusted workspace against a trusted base, and publish it.

The workspace supplies regular-file bytes and nothing else: no git process runs
inside it and its own metadata is never read. The base is resolved in the
operator's repository, and the commit is built, scanned, and classified in a
fresh host-owned bare repository. Only a publication that asks to push reaches
the code that can.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from kew.audit import DEFAULT_ANCHORS_PATH, Actor, emit, resolve_actor
from kew.config import DispatchConfig
from kew.ledger_identity import canonical_project_root, open_managed_store
from kew.publication import (
    foreground_publication_token,
    sanitize_publication_error,
)
from kew.publication_apply import ApplyFailed, inert_git_env, trusted_git_env
from kew.publication_artifact import ArtifactRejected
from kew.publication_canonical import (
    PUSH_ATTEMPTS,
    PUSH_DELAYS,
    CanonicalNoChange,
    CanonicalPublication,
    PublicationHeld,
    _require_branch,
    build_checkout_commit,
    first_conflicted_path,
    host_commit_identity,
    operator_origin,
    publish_checkout,
)
from kew.publication_extract import ExtractionFailed
from kew.publication_filter import PublicationRefused
from kew.publication_repository import _is_remote_url
from kew.publication_scan import (
    OutputScanOversize,
    OutputScanTarget,
    credential_matcher,
    output_scan_values,
    scan_output,
)
from kew.repo_host import repo_host
from kew.risk_tier import classify_change, evaluate_proof_bundle
from kew.run_store import SqliteRunStore
from kew.subprocess_utils import run, run_bytes
from kew.test_integrity import build_report
from kew.work_dirs import work_tempdir

__all__ = [
    "GOVERN_PUBLISH_EVENT",
    "WITHHELD",
    "CouldNotPublish",
    "PublishReport",
    "PublishRequest",
    "RecordFailed",
    "open_publish_ledger",
    "publish_workspace",
    "record_publish",
]

GOVERN_PUBLISH_EVENT = "govern_publish"
WITHHELD = "[withheld: holds a credential]"
CONFLICT_MARKERS = "conflict-markers"

_GIT_TIMEOUT_SECONDS = 300
_OID = re.compile(r"[0-9a-f]{40}")
_LINE_SEPARATORS = str.maketrans(dict.fromkeys("\r\v\f\x1c\x1d\x1e\x85  ", " "))
_OPERATIONAL = (
    RuntimeError,
    ValueError,
    OSError,
    ApplyFailed,
    subprocess.SubprocessError,
)

Status = Literal["published", "certified", "no_change", "held", "refused"]


class CouldNotPublish(RuntimeError):
    """The command could not reach a verdict. The message holds no credential."""


class RecordFailed(CouldNotPublish):
    """The verdict in ``report`` was reached but its audit event was not written."""

    def __init__(self, message: str, report: PublishReport) -> None:
        super().__init__(message)
        self.report = report


class _CredentialFound(Exception):
    """The output scan refused the commit. The message names sources only."""


@dataclass(frozen=True)
class PublishRequest:
    """What the operator asked for. ``config`` supplies tiers and gate paths."""

    workspace: Path
    repo_dir: Path
    config: DispatchConfig
    base: str = "main"
    branch: str | None = None
    remote: str | None = None
    message: str = ""
    item_id: str | None = None
    satisfied: tuple[str, ...] = ()
    push: bool = False


@dataclass(frozen=True)
class PublishReport:
    """One verdict, in the field order of the command's JSON document.

    ``scan_clean`` is false until the output scan has passed, so a tree held or
    refused before the scan reports false. ``tier`` and the fields after it are
    empty when the change was not classified.
    """

    status: Status
    pushed: bool
    base: str
    base_sha: str
    branch: str | None
    remote: str | None
    commit_sha: str | None = None
    tree_sha: str | None = None
    changed_paths: tuple[str, ...] = ()
    scan_clean: bool = False
    tier: str | None = None
    merge_mode: str | None = None
    integrity_flags: tuple[str, ...] = ()
    escalation_reasons: tuple[str, ...] = ()
    required_proofs: tuple[str, ...] = ()
    missing_proofs: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    item_id: str | None = None
    recorded: bool = False

    def payload(self) -> dict[str, Any]:
        """The schema-1 document."""
        values = {spec.name: getattr(self, spec.name) for spec in fields(self)}
        return {"schema": 1} | {
            name: list(value) if isinstance(value, tuple) else value
            for name, value in values.items()
        }

    def withholding(self, carries: Callable[[str], bool]) -> PublishReport:
        """This report with every string *carries* matches replaced whole."""

        def clean(value: Any) -> Any:
            if isinstance(value, tuple):
                return tuple(clean(entry) for entry in value)
            return WITHHELD if isinstance(value, str) and carries(value) else value

        return replace(
            self,
            **{spec.name: clean(getattr(self, spec.name)) for spec in fields(self)},
        )


@dataclass(frozen=True)
class _Source:
    """Trusted inputs resolved outside the workspace."""

    base_sha: str
    remote: str
    shown_remote: str


@dataclass
class _OutputGate:
    """The guard on the exact commit: scan it, classify it, then hold conflicts.

    ``facts`` holds the report fields the commit earned. It stays empty for a
    commit the scan refused, whose paths are not reported.
    """

    request: PublishRequest
    values: tuple[tuple[str, str], ...]
    carries: Callable[[str], bool]
    facts: dict[str, Any] = field(default_factory=dict)

    def __call__(self, target: OutputScanTarget) -> None:
        scan = scan_output(target, self.values)
        if scan.verdict != "clean":
            raise _CredentialFound(f"credential scan: {scan.describe()}")
        paths, diff = _commit_diff(target)
        if any(self.carries(path) for path in paths):
            raise _CredentialFound("credential scan: a changed path holds a credential")
        self.facts = {
            "changed_paths": paths,
            "scan_clean": True,
            **_classification(self.request, paths, diff),
        }
        conflicted = first_conflicted_path(target, frozenset(paths))
        if conflicted is not None:
            raise PublicationHeld((f"{conflicted}: {CONFLICT_MARKERS}",))


def _commit_diff(target: OutputScanTarget) -> tuple[tuple[str, ...], str]:
    """The changed paths and full text diff of the target's commit.

    Every blob is diffed as text and no rename is folded, so neither a NUL byte
    nor an attribute file in the tree can drop a file from the diff.
    """
    names = _diff(target, "--name-only", "-z")
    text = _diff(
        target,
        *("--text", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"),
    )
    paths = tuple(
        name.decode("utf-8", errors="surrogateescape")
        for name in names.split(b"\0")
        if name
    )
    decoded = text.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return paths, decoded.translate(_LINE_SEPARATORS)


def _diff(target: OutputScanTarget, *options: str) -> bytes:
    result = run_bytes(
        [
            *("git", "-C", str(target.repository), "-c", "core.quotePath=false"),
            *("diff", "--no-ext-diff", "--no-textconv", "--no-renames"),
            *options,
            *(target.base_sha, target.head_sha, "--"),
        ],
        env=inert_git_env(),
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeError("could not diff the canonical commit against its base")
    return result.stdout


def _classification(
    request: PublishRequest, paths: tuple[str, ...], diff: str
) -> dict[str, Any]:
    integrity = build_report(diff)
    tiers = request.config.policy.tiers
    verdict = evaluate_proof_bundle(
        classify_change(
            paths,
            integrity_flags=integrity.flags,
            policy_tiers=tiers,
            extra_gate_paths=request.config.epic.merge_gate_paths,
        ),
        satisfied_proofs=request.satisfied,
        policy_tiers=tiers,
    )
    return {
        "tier": verdict.tier,
        "merge_mode": verdict.merge_mode,
        "integrity_flags": tuple(integrity.flags),
        "escalation_reasons": tuple(verdict.escalation_reasons),
        "required_proofs": tuple(verdict.required_proofs),
        "missing_proofs": tuple(verdict.missing_proofs),
    }


def _git(directory: Path, *args: str) -> str | None:
    """One line git answers about an operator repository, or ``None``."""
    result = run(
        ["git", "-C", str(directory), *args],
        check=False,
        env=trusted_git_env(GIT_TERMINAL_PROMPT="0"),
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    answer = (result.stdout or "").removesuffix("\n")
    return answer if result.returncode == 0 and answer else None


def _host_git_dir(directory: Path, workspace: Path, label: str) -> Path:
    """The shared git directory behind *directory*, proven outside *workspace*."""
    answer = _git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if answer is None:
        raise CouldNotPublish(f"{label} {directory} is not a readable git repository")
    common_dir = Path(answer).resolve()
    if any(path.is_relative_to(workspace) for path in (directory, common_dir)):
        raise CouldNotPublish(f"{label} {directory} is inside the workspace")
    return common_dir


def _base_commit(repo: Path, base: str) -> str:
    answer = _git(
        repo,
        *("rev-parse", "--verify", "--quiet", "--end-of-options"),
        f"{base}^{{commit}}",
    )
    if answer is None or not _OID.fullmatch(answer):
        raise CouldNotPublish(f"base {base!r} does not name a commit in {repo}")
    return answer


def _shown_url(remote: str) -> str:
    """*remote* without the user, password, query or fragment a URL may carry."""
    if "://" not in remote:
        return remote
    parts = urlsplit(remote)
    return urlunsplit(
        (parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", "")
    )


def _remote_source(remote: str, workspace: Path) -> tuple[str, str]:
    """The remote git is given and the one reported, a local one absolute."""
    if remote.lower().startswith("file://"):
        remote = unquote(urlsplit(remote).path)
    if _is_remote_url(remote):
        return remote, _shown_url(remote)
    path = Path(remote).expanduser().resolve()
    _host_git_dir(path, workspace, "remote")
    return str(path), str(path)


def _resolve_source(request: PublishRequest) -> _Source:
    if not request.workspace.is_dir():
        raise CouldNotPublish(f"workspace {request.workspace} is not a directory")
    workspace = request.workspace.resolve()
    repo = request.repo_dir.resolve()
    if not repo.is_dir():
        raise CouldNotPublish(f"repository {repo} is not a directory")
    common_dir = _host_git_dir(repo, workspace, "repository")
    base_sha = _base_commit(repo, request.base)
    if request.remote is None and not request.push:
        return _Source(base_sha, str(common_dir), str(repo))
    raw = operator_origin(repo) if request.remote is None else request.remote
    return _Source(base_sha, *_remote_source(raw, workspace))


@contextmanager
def _scratch(workspace: Path) -> Iterator[Path]:
    with work_tempdir("kew-govern-publish-") as directory:
        scratch = Path(directory).resolve()
        if scratch.is_relative_to(workspace.resolve()):
            raise CouldNotPublish("kew's work root is inside the workspace")
        yield scratch


@contextmanager
def _remote_token(source: _Source, repo: Path) -> Iterator[str | None]:
    """Hold the project host's token while an HTTPS remote is in use."""
    https = source.remote.lower().startswith("https://")
    with (
        foreground_publication_token(host=repo_host(repo)) if https else nullcontext()
    ) as token:
        yield token


def _message(request: PublishRequest) -> str:
    if request.message.strip():
        return request.message
    subject = f" for {request.item_id}" if request.item_id else ""
    return f"Publish workspace changes{subject}"


def _build(
    request: PublishRequest, source: _Source, gate: _OutputGate, scratch: Path
) -> CanonicalPublication | CanonicalNoChange:
    if not request.push:
        return build_checkout_commit(
            request.workspace.absolute(),
            remote=source.remote,
            base_sha=source.base_sha,
            message=_message(request),
            identity=host_commit_identity(),
            output_guard=gate,
            scratch=scratch,
        )
    return publish_checkout(
        request.workspace.absolute(),
        remote=source.remote,
        branch=request.branch or "",
        parents=(source.base_sha,),
        base_sha=source.base_sha,
        message=_message(request),
        identity=host_commit_identity(),
        output_guard=gate,
        push_attempts=PUSH_ATTEMPTS,
        push_delays=PUSH_DELAYS,
        scratch=scratch,
    )


def _refusal_reasons(exc: Exception) -> tuple[str, ...]:
    if isinstance(exc, PublicationRefused):
        return tuple(f"{r.path}: {r.rule}: {r.detail}" for r in exc.rejections)
    if isinstance(exc, OutputScanOversize):
        return (exc.reason,)
    return (str(exc),)


def _verdict(
    request: PublishRequest, source: _Source, gate: _OutputGate, scratch: Path
) -> PublishReport:
    report = PublishReport(
        status="refused",
        pushed=False,
        base=request.base,
        base_sha=source.base_sha,
        branch=request.branch,
        remote=source.shown_remote,
        item_id=request.item_id,
    )
    try:
        built = _build(request, source, gate, scratch)
    except PublicationHeld as exc:
        return replace(report, status="held", reasons=exc.flags, **gate.facts)
    except (
        _CredentialFound,
        OutputScanOversize,
        PublicationRefused,
        ExtractionFailed,
        ArtifactRejected,
    ) as exc:
        return replace(report, reasons=_refusal_reasons(exc))
    if isinstance(built, CanonicalNoChange):
        return replace(
            report, status="no_change", tree_sha=built.tree_sha, scan_clean=True
        )
    return replace(
        report,
        status="published" if request.push else "certified",
        pushed=request.push,
        commit_sha=built.commit_sha,
        tree_sha=built.tree_sha,
        **gate.facts,
    )


def _require_branch_option(request: PublishRequest, scratch: Path) -> None:
    if request.branch is None:
        if request.push:
            raise CouldNotPublish("--push requires --branch")
        return
    _require_branch(request.branch, cwd=scratch)


def _publish(
    request: PublishRequest, values: tuple[tuple[str, str], ...]
) -> PublishReport:
    source = _resolve_source(request)
    with (
        _scratch(request.workspace) as scratch,
        _remote_token(source, request.repo_dir.resolve()) as token,
    ):
        _require_branch_option(request, scratch)
        held = (*values, ("GH_TOKEN", token)) if token else values
        carries = credential_matcher(held)
        if request.branch is not None and carries(request.branch):
            raise CouldNotPublish("the branch name holds a credential")
        gate = _OutputGate(request, held, carries)
        return _verdict(request, source, gate, scratch).withholding(carries)


def _failure(exc: Exception, carries: Callable[[str], bool]) -> CouldNotPublish:
    detail = str(exc)
    if carries(detail):
        return CouldNotPublish(f"{type(exc).__name__}: {WITHHELD}")
    return CouldNotPublish(sanitize_publication_error(detail))


def publish_workspace(request: PublishRequest) -> PublishReport:
    """Certify the workspace, and push its commit when the request says so.

    A held or refused tree is a verdict and returns; nothing was pushed for it.
    Raises :class:`CouldNotPublish` when no verdict was reached: an unusable
    input, an unreadable repository, or a failed fetch or push.
    """
    carries = credential_matcher(())
    try:
        values = output_scan_values()
        carries = credential_matcher(values)
        return _publish(request, values)
    except _OPERATIONAL as exc:
        raise _failure(exc, carries) from None


def open_publish_ledger(project: Path, log_dir: str) -> SqliteRunStore:
    """The project's ledger, proven able to take an audit row now.

    Raises :class:`CouldNotPublish` when it is not.
    """
    try:
        root = canonical_project_root(project)
        store = open_managed_store(
            project_root=root,
            db_path=(root / Path(log_dir).expanduser() / "dispatch.db").resolve(),
            anchors_path=root / DEFAULT_ANCHORS_PATH,
        )
    except (*_OPERATIONAL, sqlite3.Error) as exc:
        raise _failure(exc, credential_matcher(())) from None
    try:
        store.probe_audit_write()
    except (*_OPERATIONAL, sqlite3.Error) as exc:
        store.close()
        raise _failure(exc, credential_matcher(())) from None
    return store


def record_publish(store: SqliteRunStore, report: PublishReport) -> PublishReport:
    """Append the verdict to the audit chain and return it marked recorded.

    Raises :class:`RecordFailed`, which carries the verdict, when the event
    could not be written.
    """
    payload = report.payload()
    del payload["recorded"]
    try:
        emit(
            store,
            GOVERN_PUBLISH_EVENT,
            actor=Actor("operator", resolve_actor().id),
            item_id=report.item_id,
            payload=payload,
            strict=True,
        )
    except _OPERATIONAL as exc:
        failure = _failure(exc, credential_matcher(()))
        raise RecordFailed(str(failure), report) from None
    return replace(report, recorded=True)
