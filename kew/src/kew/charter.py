"""Parse and enforce the path, risk and proof limits of a work charter."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from kew.risk_tier import _glob_regex, _normalize

VALID_RISK_TIERS = ("routine", "elevated", "critical")
_FENCE = re.compile(r"^\s*(```+|~~~+)(.*)$")
_CHARTER = "kew-charter"
_REQUIRED = {"allowed_paths", "max_risk_tier"}
_FIELDS = _REQUIRED | {"required_proofs"}


class CharterParseError(ValueError):
    """A work charter or its recorded plan is invalid."""


def tier_rank(tier: str) -> int:
    """Return the risk order, rejecting unknown tiers."""
    if not isinstance(tier, str) or tier not in VALID_RISK_TIERS:
        raise CharterParseError(f"Unknown risk tier {tier!r}")
    return VALID_RISK_TIERS.index(tier)


def _strings(values: object, name: str) -> tuple[str, ...]:
    if isinstance(values, str | bytes | bytearray) or not isinstance(values, Sequence):
        raise CharterParseError(f"{name} must be a sequence of strings")
    items = tuple(values)
    for item in items:
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            raise CharterParseError(f"Invalid string in {name}")
    return items


def _unsafe(path: str) -> bool:
    return path.startswith("/") or ".." in path.split("/")


def _valid_pattern(pattern: str) -> bool:
    return (
        isinstance(pattern, str)
        and "\0" not in pattern
        and "\\" not in pattern
        and not _unsafe(pattern)
        and not _unsafe(pattern.strip())
        and bool(_normalize(pattern))
    )


@dataclass(frozen=True)
class WorkCharter:
    """The limits bound to an item at dispatch."""

    allowed_paths: tuple[str, ...]
    max_risk_tier: str
    required_proofs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        paths = _strings(self.allowed_paths, "allowed_paths")
        if not paths or not all(map(_valid_pattern, paths)):
            raise CharterParseError("allowed_paths must contain valid relative globs")
        tier_rank(self.max_risk_tier)
        proofs = _strings(self.required_proofs, "required_proofs")
        names = tuple(dict.fromkeys(proof.strip() for proof in proofs))
        if any(len(name.split()) != 1 for name in names):
            raise CharterParseError("Proof names cannot contain whitespace")
        object.__setattr__(self, "allowed_paths", paths)
        object.__setattr__(self, "required_proofs", names)


@dataclass(frozen=True)
class CharterVerdict:
    """The limits a change violates and the proofs it lacks."""

    out_of_scope_paths: tuple[str, ...]
    tier_exceeded: bool
    missing_proofs: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return (
            not self.out_of_scope_paths
            and not self.tier_exceeded
            and not self.missing_proofs
        )


def _fenced_text(lines: Iterator[str], marker: str) -> str | None:
    """Consume an entire fence, including apparent openers inside it."""
    payload: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(marker) and not stripped.lstrip(marker[0]):
            return "\n".join(payload)
        payload.append(line)
    return None


def _charter_payload(body: str) -> str | None:
    lines = iter(body.splitlines())
    payload = None
    for line in lines:
        fence = _FENCE.match(line)
        if fence is None:
            continue
        marker, info = fence.groups()
        if marker[0] == "`" and "`" in info:
            continue
        info = info.strip()
        text = _fenced_text(lines, marker)
        if not info.casefold().startswith(_CHARTER):
            continue
        if info != _CHARTER:
            raise CharterParseError("Expected exactly kew-charter as the fence label")
        if payload is not None:
            raise CharterParseError("Duplicate kew-charter block")
        if text is None:
            raise CharterParseError("Unclosed kew-charter block")
        payload = text
    return payload


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise CharterParseError("Duplicate JSON key in kew-charter")
    return result


def _parse_payload(payload: str) -> dict[str, object]:
    try:
        if payload.lstrip().startswith("{"):
            data = json.loads(payload, object_pairs_hook=_unique_keys)
        else:
            data = tomllib.loads(payload)
    except CharterParseError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CharterParseError("Invalid JSON or TOML in kew-charter") from exc
    if not isinstance(data, dict) or not _REQUIRED <= data.keys() <= _FIELDS:
        raise CharterParseError("Missing or unknown kew-charter fields")
    return data


def extract_charter(issue_body: str | None) -> WorkCharter | None:
    """Read the single top-level charter, rejecting ambiguous or malformed input."""
    payload = _charter_payload(issue_body or "")
    if payload is None:
        return None
    data = _parse_payload(payload)
    paths = data["allowed_paths"]
    tier = data["max_risk_tier"]
    proofs = data.get("required_proofs", [])
    if not isinstance(paths, list) or not isinstance(proofs, list):
        raise CharterParseError("allowed_paths and required_proofs must be arrays")
    if not isinstance(tier, str):
        raise CharterParseError("max_risk_tier must be a string")
    return WorkCharter(tuple(paths), tier, tuple(proofs))


def path_matches_charter(path: str, allowed_paths: Sequence[str]) -> bool:
    """Match a safe repository path with the risk classifier's glob rules."""
    if not isinstance(path, str) or "\0" in path:
        return False
    normalized = _normalize(path)
    if not normalized or _unsafe(normalized) or _unsafe(path.replace("\\", "/")):
        return False
    return any(
        _valid_pattern(pattern) and _glob_regex(pattern).match(normalized)
        for pattern in allowed_paths
    )


def _touched_path(path: str) -> str:
    """Keep absolute and traversal paths visible even under a catch-all glob."""
    cleaned = path.strip().replace("\\", "/")
    return cleaned if _unsafe(cleaned) else _normalize(path)


def evaluate_charter(
    charter: WorkCharter,
    touched_paths: Sequence[str],
    classified_tier: str,
    *,
    satisfied_proofs: Sequence[str] | None = None,
) -> CharterVerdict:
    """Check scope and risk. Check proofs only when the caller supplies evidence."""
    paths = dict.fromkeys(_touched_path(p) for p in touched_paths if p.strip())
    outside = tuple(
        p for p in paths if not path_matches_charter(p, charter.allowed_paths)
    )
    exceeded = tier_rank(classified_tier) > tier_rank(charter.max_risk_tier)
    missing: tuple[str, ...] = ()
    if satisfied_proofs is not None:
        satisfied = {s.strip() for s in satisfied_proofs if s.strip()}
        missing = tuple(p for p in charter.required_proofs if p not in satisfied)
    return CharterVerdict(outside, exceeded, missing)
