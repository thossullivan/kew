"""Validate the scopes, dependency graph and risk ceilings of draft issues."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from enum import IntEnum
from itertools import combinations, product
from pathlib import Path
from typing import Literal, Never

from pydantic import BaseModel, ConfigDict

from kew.charter import (
    WorkCharter,
    _valid_pattern,
    extract_charter,
    path_matches_charter,
    tier_rank,
)
from kew.config import DispatchConfig, EpicConfig, PolicyTiersConfig
from kew.graph.domain import Edge, Graph, Node, NodeStatus
from kew.graph.validate import ValidationReport, validate
from kew.risk_tier import _GATE_CLASS_PREFIXES, _normalize, classify_change
from kew.subprocess_utils import ensure_tool, run

type _Tokens = tuple[str, ...]


def _tokens(pattern: str) -> _Tokens:
    """Use the same longest-first tokens as risk_tier._glob_regex."""
    return tuple(re.findall(r"\*\*/|\*\*|\*|.", _normalize(pattern), re.DOTALL))


def _probes(pattern: str) -> tuple[str, ...]:
    tokens = _tokens(pattern)
    short = {"**/": "", "**": "__probe__", "*": "__probe__"}
    deep = {"**/": "__probe_dir__/", "**": "__probe_dir__/__probe__", "*": "__probe__"}
    return tuple("".join(rule.get(t, t) for t in tokens) for rule in (short, deep))


class _Segment(IntEnum):
    EMPTY = 0
    DOT = 1
    DOT_DOT = 2
    NAME = 3


def _step(segment: _Segment, char: str) -> _Segment | None:
    """Only complete file names can end a segment or the entire path."""
    if char == "/":
        return _Segment.EMPTY if segment == _Segment.NAME else None
    if char == "." and segment < _Segment.DOT_DOT:
        return _Segment(segment + 1)
    return _Segment.NAME


def _nfa(pattern: str) -> _Tokens:
    """Expand **/ into an optional group whose nonempty branch must end in /."""
    parts: list[str] = []
    for atom in _tokens(pattern):
        parts.extend(("**/", "**", "/") if atom == "**/" else (atom,))
    return tuple(parts)


def _epsilon(tokens: _Tokens, pos: int) -> tuple[int, ...]:
    """Enter or bypass the optional group, or finish a wildcard."""
    if pos == len(tokens):
        return ()
    if tokens[pos] == "**/":
        return (pos + 1, pos + 3)
    if tokens[pos] in ("*", "**"):
        return (pos + 1,)
    return ()


def _consume(atom: str, pos: int, char: str) -> int | None:
    if atom == "*":
        return pos if char != "/" else None
    if atom == "**":
        return pos if char != "\n" else None
    return pos + 1 if atom == char else None


def _alphabet(left: _Tokens, right: _Tokens) -> tuple[str, ...]:
    literals = {"/", ".", *left, *right} - {"*", "**", "**/"}
    fresh = ord("x")
    while chr(fresh) in literals or chr(fresh).isspace():
        fresh += 1
    return (chr(fresh), *sorted(literals))


type _State = tuple[int, int, _Segment]


def _moves(
    left: _Tokens, right: _Tokens, state: _State, alphabet: tuple[str, ...]
) -> Iterator[tuple[_State, str]]:
    i, j, segment = state
    for dest in _epsilon(left, i):
        yield (dest, j, segment), ""
    for dest in _epsilon(right, j):
        yield (i, dest, segment), ""
    if i == len(left) or j == len(right):
        return
    for char in alphabet:
        a = _consume(left[i], i, char)
        b = _consume(right[j], j, char)
        after = _step(segment, char)
        if a is not None and b is not None and after is not None:
            yield (a, b, after), char


def _intersection(left: _Tokens, right: _Tokens) -> str | None:
    """Track trailing whitespace separately because normalization strips it."""
    alphabet = _alphabet(left, right)
    start = (0, 0, _Segment.EMPTY)
    end = (len(left), len(right), _Segment.NAME)
    queue = deque([(start, "")])
    seen = {(start, False)}
    while queue:
        state, path = queue.popleft()
        if state == end and not path[-1].isspace():
            return path
        for dest, char in _moves(left, right, state, alphabet):
            if not path and char.isspace():
                continue
            candidate = path + char
            key = dest, candidate[-1:].isspace()
            if key not in seen:
                seen.add(key)
                queue.append((dest, candidate))
    return None


def glob_overlap_witness(first: str, second: str) -> str | None:
    """Search both glob NFAs and the relative-path DFA for a common file."""
    if not _valid_pattern(first) or not _valid_pattern(second):
        return None
    path = _intersection(_nfa(first), _nfa(second))
    if path is not None and all(
        path_matches_charter(path, [p]) for p in (first, second)
    ):
        return path
    return None


class Violation(BaseModel):
    """One failed check with the nodes and evidence needed to fix it."""

    kind: str
    nodes: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    path: str | None = None
    tier: str | None = None
    detail: str = ""


class ManifestReport(BaseModel):
    """The dependency levels and all validation failures for one manifest."""

    nodes: list[str] = []
    levels: list[list[str]] = []
    violations: list[Violation] = []

    @property
    def ok(self) -> bool:
        return not self.violations

    @classmethod
    def error(cls, kind: str, detail: str) -> ManifestReport:
        return cls(violations=[Violation(kind=kind, detail=detail)])


@dataclass(frozen=True)
class _Scope:
    id: str
    depends_on: tuple[str, ...]
    patterns: tuple[str, ...]
    ceiling: str | None


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Charter(_Fields):
    allowed_paths: list[str]
    max_risk_tier: str
    required_proofs: list[str] = []

    def resolve(self) -> WorkCharter:
        return WorkCharter(
            tuple(self.allowed_paths), self.max_risk_tier, tuple(self.required_proofs)
        )


class _Draft(_Fields):
    id: str = ""
    local_id: str = ""
    depends_on: list[str] = []
    target_files: list[str] = []
    charter: _Charter | None = None
    body: str = ""
    title: str = ""
    priority: str = ""
    complexity: str = ""
    type: str = ""
    risk_tier: Literal["routine", "elevated", "critical"] | None = None

    def identifier(self) -> str:
        if {"id", "local_id"} <= self.model_fields_set and self.id != self.local_id:
            raise ValueError("id and local_id disagree")
        name = (self.id or self.local_id).strip()
        if not name:
            raise ValueError("Expected a non-empty id or local_id")
        return name

    def resolve_charter(self) -> WorkCharter | None:
        body = extract_charter(self.body)
        if "charter" not in self.model_fields_set:
            if body is None:
                raise ValueError("Missing charter or kew-charter block")
            return body
        declared = self.charter.resolve() if self.charter else None
        if body is not None and body != declared:
            raise ValueError("charter disagrees with body kew-charter block")
        return declared

    def scope(self, name: str) -> _Scope:
        deps = tuple(dep.strip() for dep in self.depends_on)
        targets = tuple(self.target_files)
        if not all(map(_valid_pattern, targets)):
            raise ValueError("target_files must contain safe relative patterns")
        charter = self.resolve_charter()
        if charter is None:
            if not targets:
                raise ValueError("A seam with null charter requires target_files")
            if "risk_tier" in self.model_fields_set and self.risk_tier not in (
                "elevated",
                "critical",
            ):
                raise ValueError("A seam requires elevated or critical risk_tier")
            return _Scope(name, deps, targets, self.risk_tier)
        for pattern in targets:
            _check_target(pattern, charter)
        patterns = tuple(dict.fromkeys((*charter.allowed_paths, *targets)))
        return _Scope(name, deps, patterns, charter.max_risk_tier)


def _check_target(pattern: str, charter: WorkCharter) -> None:
    for path in _probes(pattern):
        if not path_matches_charter(path, charter.allowed_paths):
            raise ValueError(
                f"target_files pattern {pattern!r} exceeds allowed_paths at {path!r}"
            )


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON key in manifest")
    return data


def _records(data: object) -> list[object]:
    if isinstance(data, dict):
        extra = data.keys() - {"nodes", "issues", "epic", "plan_path", "schema"}
        if extra:
            raise ValueError(f"Unknown manifest fields {sorted(extra)}")
        if ("nodes" in data) == ("issues" in data):
            raise ValueError("Specify exactly one of nodes or issues")
        data = data.get("nodes", data.get("issues"))
    if not isinstance(data, list) or not data:
        raise ValueError("Expected a non-empty node list")
    return data


def _invalid_number(value: str) -> Never:
    raise ValueError(f"Invalid JSON number {value}")


def _read_manifest(path: Path) -> object:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".toml":
        return tomllib.loads(text)
    try:
        return json.loads(
            text, object_pairs_hook=_unique_keys, parse_constant=_invalid_number
        )
    except json.JSONDecodeError:
        if path.suffix.lower() == ".json":
            raise
        return tomllib.loads(text)


def _load_manifest(path: Path) -> list[_Scope]:
    scopes: dict[str, _Scope] = {}
    for index, record in enumerate(_records(_read_manifest(path)), 1):
        name = str(index)
        try:
            draft = _Draft.model_validate(record)
            name = draft.identifier()
            if name in scopes:
                raise ValueError("Duplicate node ID")
            scopes[name] = draft.scope(name)
        except ValueError as exc:
            raise ValueError(f"Node {name!r} — {exc}") from exc
    return sorted(scopes.values(), key=lambda scope: scope.id)


def _graph(scopes: list[_Scope]) -> Graph:
    nodes = [Node(s.id, s.id, NodeStatus.TODO, "") for s in scopes]
    edges = [Edge(dep, s.id) for s in scopes for dep in s.depends_on]
    return Graph(nodes, edges)


def _graph_errors(graph: Graph, report: ValidationReport) -> Iterator[Violation]:
    for name in report.self_edges:
        yield Violation(kind="self_edge", nodes=(name,), detail="Self dependency")
    for name in report.dangling:
        yield Violation(
            kind="dangling",
            nodes=(name, *graph.dependents_of(name)),
            detail=f"Unknown dependency {name!r}",
        )
    for cycle in report.cycles:
        yield Violation(kind="cycle", nodes=tuple(cycle), detail="Dependency cycle")


def _concurrent(graph: Graph, scopes: list[_Scope]) -> Iterator[tuple[_Scope, _Scope]]:
    reachable = {s.id: graph.transitive_dependents(s.id) for s in scopes}
    for left, right in combinations(scopes, 2):
        if right.id not in reachable[left.id] and left.id not in reachable[right.id]:
            yield left, right


_SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".kew",
}
_ROOT_GATES = (
    "pyproject.toml",
    "kew.toml",
    "uv.lock",
    "conftest.py",
    "Dockerfile",
    ".dockerignore",
)


def _walk_error(error: OSError) -> None:
    raise error


def _repo_files(repo: Path) -> list[str]:
    if not repo.is_dir():
        raise ValueError(f"Expected a repository directory at {repo}")
    if not ensure_tool("git"):
        raise ValueError("Cannot enumerate tracked files without git")
    result = run(["git", "-C", str(repo), "ls-files", "-z"], check=False, timeout=30)
    if result.returncode == 0:
        return list(filter(None, result.stdout.split("\0")))
    paths: list[str] = []
    for base, dirs, files in repo.walk(on_error=_walk_error):
        dirs[:] = [name for name in dirs if name not in _SKIP_DIRS]
        paths.extend((base / f).relative_to(repo).as_posix() for f in files)
    return paths


@dataclass(frozen=True)
class _Policy:
    tiers: PolicyTiersConfig
    gates: tuple[str, ...]

    def anchors(self) -> tuple[str, ...]:
        patterns = (
            *self.tiers.critical.paths,
            *self.tiers.elevated.paths,
            *self.tiers.formal_spec_paths,
            *self.gates,
            *(p for _, group in _GATE_CLASS_PREFIXES for p in group),
            *_ROOT_GATES,
        )
        return tuple(
            sorted(
                {p for p in map(_normalize, patterns) if p and not p.startswith("*")}
            )
        )

    def classify(self, path: str) -> str:
        return classify_change(
            [path], policy_tiers=self.tiers, extra_gate_paths=self.gates
        ).tier


def _policy(path: Path) -> _Policy:
    if not path.exists():
        return _Policy(PolicyTiersConfig(), ())
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    policy = raw.get("policy", {})
    if not isinstance(policy, dict):
        raise ValueError("Expected a [policy] table")
    tiers = PolicyTiersConfig.model_validate(policy.get("tiers", {}))
    epic = EpicConfig.model_validate(raw.get("epic", {}))
    config = DispatchConfig.model_validate(
        {**raw, "policy": {**policy, "tiers": tiers}, "epic": epic}
    )
    return _Policy(config.policy.tiers, tuple(config.epic.merge_gate_paths))


type _Matches = dict[str, set[str]]


def _matches(scopes: list[_Scope], files: list[str]) -> _Matches:
    patterns = {p for s in scopes for p in s.patterns}
    return {
        p: {path for path in files if path_matches_charter(path, [p])} for p in patterns
    }


def _overlaps(left: _Scope, right: _Scope, matches: _Matches) -> Iterator[Violation]:
    for a, b in product(left.patterns, right.patterns):
        shared = matches[a] & matches[b]
        witness = glob_overlap_witness(a, b)
        if witness is not None:
            shared.add(witness)
        for path in sorted(shared):
            yield Violation(
                kind="overlap", nodes=(left.id, right.id), patterns=(a, b), path=path
            )


def _risk_paths(pattern: str, existing: set[str], anchors: tuple[str, ...]) -> set[str]:
    paths = existing.union(_probes(pattern))
    for anchor in anchors:
        witness = glob_overlap_witness(pattern, anchor)
        if witness is not None:
            paths.add(witness)
    return paths


def _risks(
    scopes: list[_Scope], matches: _Matches, policy: _Policy
) -> Iterator[Violation]:
    anchors = policy.anchors()
    for scope in scopes:
        if scope.ceiling is None:
            continue
        for pattern in scope.patterns:
            paths = _risk_paths(pattern, matches[pattern], anchors)
            for path in sorted(paths):
                tier = policy.classify(path)
                if tier_rank(tier) > tier_rank(scope.ceiling):
                    yield Violation(
                        kind="risk",
                        nodes=(scope.id,),
                        patterns=(pattern,),
                        path=path,
                        tier=tier,
                        detail=f"exceeds {scope.ceiling} ceiling",
                    )


def _validate(scopes: list[_Scope], repo: Path) -> ManifestReport:
    graph = _graph(scopes)
    dag = validate(graph)
    report = ManifestReport(
        nodes=sorted(graph.nodes),
        levels=dag.levels,
        violations=list(_graph_errors(graph, dag)),
    )
    config = repo / "kew.toml"
    try:
        policy = _policy(config)
    except (OSError, ValueError) as exc:
        report.violations.append(Violation(kind="config", detail=f"{config} — {exc}"))
        return report
    matches = _matches(scopes, _repo_files(repo))
    if not dag.cycles:
        for left, right in _concurrent(graph, scopes):
            report.violations.extend(_overlaps(left, right, matches))
    report.violations.extend(_risks(scopes, matches, policy))
    return report


def validate_manifest(path: Path, repo_dir: Path = Path(".")) -> ManifestReport:
    """Check a JSON or TOML manifest against the repository at repo_dir."""
    try:
        scopes = _load_manifest(path)
    except (OSError, ValueError, RecursionError) as exc:
        return ManifestReport.error("manifest", f"{path} — {exc}")
    try:
        return _validate(scopes, repo_dir)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        return ManifestReport.error("repository", str(exc))
