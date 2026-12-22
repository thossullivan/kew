"""Host-side risk-tier classifier and proof-bundle merge eligibility.

Store-free and pure: computes a change's risk tier solely from its net paths,
integrity flags, protected paths, and operator policy. Never trusts issue
labels, PR body prose, or agent self-assessment.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from kew.config import PolicyTierRuleConfig, PolicyTiersConfig
from kew.publication_filter import protected_path_reason
from kew.test_integrity import is_formal_spec_path

TIER_ROUTINE = "routine"
TIER_ELEVATED = "elevated"
TIER_CRITICAL = "critical"

MERGE_MODE_STANDING = "standing_rule"
MERGE_MODE_HUMAN = "human_required"

_GATE_CLASS_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("workflows", (".github/workflows/**", ".github/actions/**")),
    ("scripts", ("scripts/**", "**/scripts/**")),
    (
        "docker",
        (
            "docker/**",
            "**/docker/**",
            "**/Dockerfile*",
            "**/*.dockerfile",
            "**/docker-compose*",
            "**/compose.y*ml",
            "**/.dockerignore",
        ),
    ),
    ("provisioning", ("**/provision/**", "**/provisioning*")),
    (
        "lockfiles",
        (
            "**/uv.lock",
            "**/*.lock",
            "**/package-lock.json",
            "**/pnpm-lock.yaml",
            "**/npm-shrinkwrap.json",
        ),
    ),
    ("pyproject", ("**/pyproject.toml",)),
    ("conftest", ("**/conftest.py",)),
    ("kew.toml", ("**/kew.toml",)),
)


@dataclass(frozen=True)
class RiskClassification:
    """Deterministic host-computed risk tier and escalation reasons."""

    tier: str
    touched_paths: tuple[str, ...]
    escalation_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProofBundleVerdict:
    """Whether a change's proof bundle satisfies its tier's merge policy."""

    tier: str
    merge_mode: str
    required_proofs: tuple[str, ...]
    satisfied_proofs: tuple[str, ...]
    missing_proofs: tuple[str, ...]
    escalation_reasons: tuple[str, ...]
    eligible_for_auto_merge: bool


def _normalize(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _glob_regex(pattern: str) -> re.Pattern[str]:
    norm = _normalize(pattern)
    out: list[str] = []
    i = 0
    while i < len(norm):
        if norm.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif norm.startswith("**", i):
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _matches_any(path: str, patterns: Sequence[str]) -> bool:
    return any(_glob_regex(p).match(path) for p in patterns if p.strip())


def _gate_class_reason(path: str) -> str | None:
    for name, globs in _GATE_CLASS_PREFIXES:
        if _matches_any(path, globs):
            return f"gate_class:{name}:{path}"
    return None


def _critical_reason_for_path(
    path: str,
    *,
    tiers: PolicyTiersConfig,
    extra_gate_paths: Sequence[str],
    acceptance_set: frozenset[str],
) -> str | None:
    if path in acceptance_set:
        return f"acceptance_contract:{path}"
    if is_formal_spec_path(path) or _matches_any(path, tiers.formal_spec_paths):
        return f"formal_spec:{path}"
    gate_reason = _gate_class_reason(path)
    if gate_reason is not None:
        return gate_reason
    if _matches_any(path, tiers.critical.paths):
        return f"critical_path:{path}"
    if extra_gate_paths and _matches_any(path, extra_gate_paths):
        return f"merge_gate_path:{path}"
    protected = protected_path_reason(path)
    if protected is not None:
        return f"protected_path:{protected}:{path}"
    return None


def _critical_path_reasons(
    paths: Sequence[str],
    *,
    tiers: PolicyTiersConfig,
    extra_gate_paths: Sequence[str],
    acceptance_set: frozenset[str],
) -> list[str]:
    reasons: list[str] = []
    for path in paths:
        reason = _critical_reason_for_path(
            path,
            tiers=tiers,
            extra_gate_paths=extra_gate_paths,
            acceptance_set=acceptance_set,
        )
        if reason is not None:
            reasons.append(reason)
    return reasons


def _normalize_paths(paths: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_normalize(p) for p in paths if p.strip()))


def _elevated_reasons(paths: Sequence[str], patterns: Sequence[str]) -> tuple[str, ...]:
    return tuple(f"elevated_path:{p}" for p in paths if _matches_any(p, patterns))


def classify_change(
    touched_paths: Sequence[str],
    *,
    integrity_flags: Sequence[str] = (),
    policy_tiers: PolicyTiersConfig | None = None,
    extra_gate_paths: Sequence[str] = (),
    acceptance_contract_paths: Sequence[str] = (),
) -> RiskClassification:
    """Classify a change's risk tier deterministically from its diff facts."""
    tiers = policy_tiers or PolicyTiersConfig()
    norm_paths = _normalize_paths(touched_paths)
    acceptance_set = frozenset(_normalize_paths(acceptance_contract_paths))

    reasons = _critical_path_reasons(
        norm_paths,
        tiers=tiers,
        extra_gate_paths=extra_gate_paths,
        acceptance_set=acceptance_set,
    )
    reasons.extend(f"integrity_flag:{flag}" for flag in integrity_flags if flag.strip())
    if reasons:
        return RiskClassification(
            tier=TIER_CRITICAL,
            touched_paths=norm_paths,
            escalation_reasons=tuple(dict.fromkeys(reasons)),
        )

    elevated_hits = _elevated_reasons(norm_paths, tiers.elevated.paths)
    if elevated_hits:
        return RiskClassification(
            tier=TIER_ELEVATED,
            touched_paths=norm_paths,
            escalation_reasons=elevated_hits,
        )

    return RiskClassification(
        tier=TIER_ROUTINE,
        touched_paths=norm_paths,
        escalation_reasons=(),
    )


def _rule_for_tier(tiers: PolicyTiersConfig, tier: str) -> PolicyTierRuleConfig:
    if tier == TIER_CRITICAL:
        return tiers.critical
    if tier == TIER_ELEVATED:
        return tiers.elevated
    return tiers.routine


def evaluate_proof_bundle(
    classification: RiskClassification,
    *,
    satisfied_proofs: Collection[str],
    policy_tiers: PolicyTiersConfig | None = None,
) -> ProofBundleVerdict:
    """Compare satisfied proofs against the tier's required proofs and merge mode."""
    tiers = policy_tiers or PolicyTiersConfig()
    rule = _rule_for_tier(tiers, classification.tier)
    merge_mode = (
        MERGE_MODE_HUMAN if classification.tier == TIER_CRITICAL else rule.merge_mode
    )
    required = tuple(dict.fromkeys(rule.required_proofs))
    satisfied = tuple(dict.fromkeys(p for p in satisfied_proofs if p.strip()))
    satisfied_set = frozenset(satisfied)
    missing = tuple(p for p in required if p not in satisfied_set)
    eligible = merge_mode == MERGE_MODE_STANDING and not missing
    return ProofBundleVerdict(
        tier=classification.tier,
        merge_mode=merge_mode,
        required_proofs=required,
        satisfied_proofs=satisfied,
        missing_proofs=missing,
        escalation_reasons=classification.escalation_reasons,
        eligible_for_auto_merge=eligible,
    )
