"""Configuration loading and validation for kew."""

import ipaddress
import json
import logging
import math
import os
import re
import stat
import tomllib
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    StrictFloat,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from kew import work_dirs
from kew.model_eol_snapshot import (
    LifecycleEntry,
    RegistryError,
    _lookup_lifecycle_entry,
    retired_model_reason,
)
from kew.model_eol_snapshot import (
    merge_snapshot_into_raw as merge_model_eol_snapshot_into_raw,
)
from kew.pricing import is_free_model
from kew.runtime_names import SUPPORTED_RUNTIMES
from kew.sandbox_caps import validated_max_cpus, validated_max_memory

if TYPE_CHECKING:
    from kew.run_store import RunStore


ConfigErrorKind = Literal[
    "malformed_toml",
    "invalid_value",
    "unknown_key",
    "unreadable",
    "not_a_file",
    "encoding",
    "provenance",
    "env_override",
    "snapshot",
    "unread_config_file",
]

_PYTEST_MARK_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_RENAMED_KEYS = {
    "[commands].test_policy_paths": (
        "commands.test_policy_mark — the governed remediation's policy set is"
        " the pytest mark the gates carry, not a hand list of paths (#2174)"
    ),
    "[review].min_severity_to_block": (
        "review.stop_rule_max_severity — the severity rule kew enforces; the"
        " floor never blocked anything (#2017)"
    ),
}


class ConfigError(ValueError):
    """Structured configuration failure for operator-facing renderers."""

    def __init__(
        self,
        path: Path | str,
        key: str,
        expectation: str,
        fix: str,
        kind: ConfigErrorKind,
        related: tuple["ConfigError", ...] = (),
    ) -> None:
        self.path = path
        self.key = key
        self.expectation = expectation
        self.fix = fix
        self.kind = kind
        self.related = related
        super().__init__(self._render())

    def _render(self) -> str:
        """Render one failure in three short operator-facing lines."""
        return (
            f"{self.path}\nkey {self.key}: expected {self.expectation}\nfix: {self.fix}"
        )

    def __str__(self) -> str:
        """Render every validation failure without losing structured fields."""
        return "\n".join(error._render() for error in (self, *self.related))

    def to_dict(self) -> dict[str, object]:
        """Return the stable envelope for a future structured renderer."""
        return {
            "path": str(self.path),
            "key": self.key,
            "expectation": self.expectation,
            "fix": self.fix,
            "kind": self.kind,
            "related": [error.to_dict() for error in self.related],
        }

    def __reduce__(self) -> tuple[type["ConfigError"], tuple[Any, ...]]:
        """Preserve structured fields across a pickle round trip."""
        return (
            type(self),
            (self.path, self.key, self.expectation, self.fix, self.kind, self.related),
        )


def _config_key(location: tuple[int | str, ...]) -> str:
    """Render a Pydantic location as a TOML-style key."""
    parts = [str(part) for part in location]
    if not parts:
        return "-"
    key = f"[{parts[0]}]"
    if len(parts) > 1:
        key += "." + ".".join(parts[1:])
    return key


def _unknown_key_fix(key: str) -> str:
    """Name the replacement for a key that moved, not just 'remove this'."""
    replacement = _RENAMED_KEYS.get(key)
    if replacement is None:
        return "remove this key or use a documented key"
    return f"replace it with {replacement}"


def _invalid_value_fix(key: str, error: Mapping[str, Any], expectation: str) -> str:
    """Build a concrete repair from Pydantic's type and context."""
    error_type = str(error["type"])
    if error_type.startswith("int_"):
        return f"use an integer for {key}"
    if error_type.startswith(("float_", "decimal_")):
        if key.startswith("[pricing].overrides."):
            return "use numeric input and output rates in [pricing.overrides]"
        return f"use a number for {key}"
    if error_type == "literal_error" and error.get("ctx", {}).get("expected"):
        return f"choose {error['ctx']['expected']} for {key}"
    return f"use a value that satisfies: {expectation}"


def _validation_config_error(path: Path, exc: ValidationError) -> ConfigError:
    """Translate every Pydantic failure into stable CLI envelopes."""
    failures: list[ConfigError] = []
    for error in exc.errors(include_url=False):
        key = _config_key(error["loc"])
        if error["type"] == "extra_forbidden":
            failures.append(
                ConfigError(
                    path=path,
                    key=key,
                    expectation="a supported configuration key",
                    fix=_unknown_key_fix(key),
                    kind="unknown_key",
                )
            )
            continue
        expectation = str(error["msg"]).removeprefix("Value error, ")
        failures.append(
            ConfigError(
                path=path,
                key=key,
                expectation=expectation,
                fix=_invalid_value_fix(key, error, expectation),
                kind="invalid_value",
            )
        )
    first, *related = failures
    first.related = tuple(related)
    return first


_TOML_CACHE_MAX = 8
_toml_cache: dict[tuple[str, int, int, int], dict[str, Any]] = {}


def _toml_identity(path: Path) -> tuple[str, int, int, int] | None:
    """The file's (path, mtime, size, inode), or None when it cannot be stat'd."""
    try:
        stat = path.stat()
    except OSError as exc:
        _log.warning(
            "config file %s could not be stat'd (%s); parsing it uncached", path, exc
        )
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _read_toml_cached(path: Path) -> dict[str, Any]:
    """:func:`_read_toml`, memoized on the file's last-write identity.

    Returns a deep copy: ``load_config`` mutates the raw mapping in place.
    """
    key = _toml_identity(path)
    if key is None:
        return _read_toml(path)
    cached = _toml_cache.get(key)
    if cached is None:
        cached = _read_toml(path)
        if len(_toml_cache) >= _TOML_CACHE_MAX:
            _toml_cache.clear()
        _toml_cache[key] = cached
    return deepcopy(cached)


def _read_toml(path: Path) -> dict[str, Any]:
    """Read one TOML file and translate filesystem and syntax failures."""
    try:
        with open(path, "rb") as file:
            return tomllib.load(file)
    except IsADirectoryError:
        raise ConfigError(
            path=path.resolve(),
            key="-",
            expectation="a regular TOML file",
            fix="replace this directory with a readable kew.toml file",
            kind="not_a_file",
        ) from None
    except PermissionError:
        raise ConfigError(
            path=path.resolve(),
            key="-",
            expectation="a readable TOML file",
            fix="grant read permission for this file",
            kind="unreadable",
        ) from None
    except UnicodeDecodeError:
        raise ConfigError(
            path=path.resolve(),
            key="-",
            expectation="UTF-8 encoded TOML",
            fix="save this file as UTF-8",
            kind="encoding",
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            path=path.resolve(),
            key="-",
            expectation="valid TOML",
            fix=f"correct the syntax near {exc}",
            kind="malformed_toml",
        ) from None


def _validate_dispatch_config(raw: dict[str, Any], path: Path) -> "DispatchConfig":
    """Validate the merged mapping and translate its first failure."""
    try:
        return DispatchConfig.model_validate(raw)
    except ValidationError as exc:
        raise _validation_config_error(path.resolve(), exc) from None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ProjectConfig(BaseModel):
    """GitHub project identification."""

    model_config = {"extra": "forbid"}

    name: str = ""
    repo: str = ""


class LinearTrackerConfig(BaseModel):
    """Linear tracker settings (read surface only for now).

    ``in_review_state`` disambiguates Linear's type-`started` states (a team
    can run several); the API key is env-only (LINEAR_API_KEY), never config.
    """

    model_config = {"extra": "forbid"}

    team: str = ""
    in_review_state: str = "In Review"
    reconcile_interval_seconds: int = 600


class TrackerConfig(BaseModel):
    """Which work tracker this project reads from (one per project)."""

    model_config = {"extra": "forbid"}

    type: Literal["github", "linear"] = "github"
    linear: LinearTrackerConfig = LinearTrackerConfig()


class ClaudeCodeConfig(BaseModel):
    """Claude Code runner-specific settings."""

    model_config = {"extra": "forbid"}

    skip_permissions: bool = True
    autocompact_pct: int = 70


class CodexConfig(BaseModel):
    """Official Codex CLI runner settings."""

    model_config = {"extra": "forbid"}

    reasoning_effort: Literal[
        "", "minimal", "low", "medium", "high", "xhigh", "max"
    ] = ""
    service_tier: Literal["", "fast"] = ""


_FX_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _validate_fx_base_url(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        return ""
    parsed = urlsplit(stripped)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("agent.fx.base_url must not contain embedded credentials")
    if parsed.scheme == "https" and parsed.hostname:
        return stripped
    if parsed.scheme == "http" and parsed.hostname in _FX_LOOPBACK_HOSTS:
        return stripped
    raise ValueError(
        "agent.fx.base_url must use https://, or http:// only for localhost, "
        "127.0.0.1, or [::1]"
    )


class FxAgentConfig(BaseModel):
    """Vercel Labs fx CLI runner settings."""

    model_config = {"extra": "forbid"}

    binary: str = "fx"
    provider: str = ""
    base_url: str = ""
    api_format: Literal[
        "openai-chat-completions", "openai-responses", "anthropic-messages"
    ] = "openai-chat-completions"
    reasoning_effort: Literal["", "low", "medium", "high", "xhigh"] = ""

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return _validate_fx_base_url(value)


class CustomAgentConfig(BaseModel):
    """Generic external harness and self-hosted endpoint runner settings."""

    model_config = {"extra": "forbid"}

    command: list[str] = []
    extra_args: list[str] = []
    model_flag: str = "--model"
    prompt_mode: Literal["stdin", "arg"] = "stdin"
    base_url: str = ""
    base_url_env: str = "OPENAI_BASE_URL"


class AgentConfig(BaseModel):
    """Agent execution constraints and model settings."""

    model_config = {"extra": "forbid"}

    runner: str = ""
    timeout_minutes: int = 120
    no_output_minutes: int = 15
    max_budget_usd: float = 25.0
    budget_stop_grace_seconds: int = 30
    model: str = ""
    claude_code: ClaudeCodeConfig = ClaudeCodeConfig()
    codex: CodexConfig = CodexConfig()
    fx: FxAgentConfig = FxAgentConfig()
    custom: CustomAgentConfig = CustomAgentConfig()

    @field_validator("timeout_minutes")
    @classmethod
    def validate_timeout_minutes(cls, v: int) -> int:
        if v < 1:
            raise ValueError("timeout_minutes must be at least 1")
        return v

    @field_validator("no_output_minutes")
    @classmethod
    def validate_no_output_minutes(cls, v: int) -> int:
        if v < 0:
            raise ValueError("no_output_minutes must be 0 (off) or more")
        return v

    @field_validator("max_budget_usd")
    @classmethod
    def validate_max_budget_usd(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("max_budget_usd must be a finite number")
        if v <= 0:
            raise ValueError("max_budget_usd must be greater than 0")
        return v

    @field_validator("budget_stop_grace_seconds")
    @classmethod
    def validate_budget_stop_grace_seconds(cls, v: int) -> int:
        if v < 1:
            raise ValueError("budget_stop_grace_seconds must be at least 1")
        return v


class RouteEntry(BaseModel):
    """A routing target: runner + optional model override."""

    model_config = {"extra": "forbid"}

    runner: str = ""
    model: str = ""


class CacheConfig(BaseModel):
    """Cache-economics routing configuration ([routing.cache])."""

    model_config = {"extra": "forbid"}

    governor_threshold_usd: float = 0.02
    order_aware: bool = False
    max_reorder_lookahead: int = Field(default=10, gt=0)

    @field_validator("governor_threshold_usd")
    @classmethod
    def _validate_threshold(cls, v: float) -> float:
        if v < 0:
            raise ValueError("governor_threshold_usd must be >= 0")
        return v


class RoutingConfig(BaseModel):
    """Per-complexity routing configuration."""

    model_config = {"extra": "forbid"}

    default: RouteEntry | str
    simple: RouteEntry | str | None = None
    medium: RouteEntry | str | None = None
    complex: RouteEntry | str | None = None
    cache_aware: bool = False
    cache: CacheConfig = CacheConfig()

    @model_validator(mode="after")
    def _validate_entries_not_empty(self) -> "RoutingConfig":
        """Ensure no route entry is empty (RouteEntry or string shorthand)."""
        fields = {
            "default": self.default,
            "simple": self.simple,
            "medium": self.medium,
            "complex": self.complex,
        }
        for field_name, entry in fields.items():
            if entry is None:
                continue
            if isinstance(entry, str) and not entry.strip():
                raise ValueError(
                    f"routing.{field_name}: route string must not be empty"
                )
            if (
                isinstance(entry, RouteEntry)
                and entry.runner == ""
                and entry.model == ""
            ):
                raise ValueError(
                    f"routing.{field_name}: RouteEntry must have at least one of "
                    "'runner' or 'model' set"
                )
        return self


_DEFAULT_WORKTREE_BASE_OVERRIDE: str | None = None


def _default_worktree_base() -> str:
    """Return the production checkout root or the test-only default."""
    if _DEFAULT_WORKTREE_BASE_OVERRIDE is not None:
        return _DEFAULT_WORKTREE_BASE_OVERRIDE
    return ".worktrees"


class BranchConfig(BaseModel):
    """Git branch naming and worktree settings."""

    model_config = {"extra": "forbid"}

    prefix: str = "agent/issue-"
    base: str = ""
    worktree_base: str = Field(default_factory=_default_worktree_base)


class ComplexityLevel(BaseModel):
    """Token budget and scope for a complexity tier."""

    model_config = {"extra": "forbid"}

    tokens: str = ""
    scope: str = ""


class LabelConfig(BaseModel):
    """GitHub label names for the dispatch lifecycle."""

    model_config = {"extra": "forbid"}

    ready: str = "ready"
    in_progress: str = "in-progress"
    agent_working: str = "agent-working"
    agent_failed: str = "agent-failed"
    agent_pr: str = "agent-pr"
    ci_approved: str = "ci-approved"
    pr_pending_review: str = "pr-pending-review"
    blocked: str = "blocked"
    completed_no_changes: str = "agent-completed-no-changes"
    agent_needs_help: str = "agent-needs-help"
    incomplete_run: str = "incomplete-run"
    budget_exceeded: str = "budget-exceeded"
    budget_stopped: str = "budget-stopped"
    budget_stop: str = "budget-stop"
    large_pr: str = "large-pr"
    ready_to_merge: str = "ready-to-merge"
    overlap_hold: str = "overlap-hold"
    priorities: list[str] = ["p0-critical", "p1-high", "p2-medium", "p3-low"]
    complexity: dict[str, ComplexityLevel] = {
        "simple": ComplexityLevel(tokens="~30k", scope="1-2 files"),
        "medium": ComplexityLevel(tokens="~60k", scope="2-4 files"),
        "complex": ComplexityLevel(tokens="~100k", scope="cross-cutting"),
    }


class CommandsConfig(BaseModel):
    """Shell commands for CI, formatting, and commit conventions."""

    model_config = {"extra": "forbid"}

    ci: str = "make test"
    format: str = ""
    verify: str = ""
    test_targeted: str = ""
    test_policy_mark: str = ""
    static: str = ""
    ui_check: str = ""
    verify_loop: str = ""
    verify_loop_mode: Literal["command", "ci_green"] = "command"
    verify_loop_needs_writes: bool = False
    ci_poll_timeout_seconds: int = Field(default=1800, gt=0)
    commit_prefix: str = "feat(#{issue}): "
    co_author: str = ""

    @field_validator("test_targeted")
    @classmethod
    def validate_test_targeted(cls, v: str) -> str:
        if v and "{paths}" not in v:
            raise ValueError(
                "commands.test_targeted must contain the {paths} placeholder"
                ' (e.g. "uv run pytest {paths}") — without it the command'
                " would run the full suite, which a governed remediation refuses"
            )
        return v

    @field_validator("ui_check")
    @classmethod
    def validate_ui_check(cls, v: str) -> str:
        if v.strip() and "{modules}" not in v:
            raise ValueError(
                "commands.ui_check must contain the {modules} placeholder"
                ' (e.g. "cd frontend && npm run ui-check -- {modules}") — without'
                " it the command would run every browser check, not the ones the"
                " head touches"
            )
        return v

    @field_validator("test_policy_mark")
    @classmethod
    def validate_test_policy_mark(cls, v: str) -> str:
        cleaned = v.strip()
        if cleaned and not _PYTEST_MARK_RE.fullmatch(cleaned):
            raise ValueError(
                "commands.test_policy_mark must be a bare pytest marker name"
                ' (e.g. "policy") — kew renders it into the test command the'
                " remediation runs, so a mark expression or shell text here"
                " would name a command no agent can run"
            )
        return cleaned


class PromptConfig(BaseModel):
    """Prompt template and content toggles."""

    model_config = {"extra": "forbid"}

    template: str = ""
    append: str = ""
    include_safety_rules: bool = True
    include_execution_strategy: bool = True
    include_coderabbit: bool = False
    include_dispatch_report: bool = True
    include_repo_map: bool = True
    repo_map_tokens: int = 1024
    repo_map_mode: Literal["hint", "stable"] = "hint"

    @field_validator("repo_map_tokens")
    @classmethod
    def validate_repo_map_tokens(cls, v: int) -> int:
        if v < 1:
            raise ValueError("repo_map_tokens must be at least 1")
        return v


class SecurityConfig(BaseModel):
    """Patterns for blocking dangerous shell commands."""

    model_config = {"extra": "forbid"}

    blocked_prefix_patterns: list[str] = []
    blocked_exact_patterns: list[str] = []


PLACEMENT_LOCAL = "local"

KNOWN_PLACEMENTS = frozenset({PLACEMENT_LOCAL})


def _known_sandbox_host(key: str, value: str) -> str:
    """*value* as a host kew knows, or a refusal naming *key* and the two that exist."""
    from kew.run_store import KNOWN_RUN_HOSTS

    name = value.strip().lower()
    if name not in KNOWN_RUN_HOSTS:
        known = " or ".join(f'"{host}"' for host in sorted(KNOWN_RUN_HOSTS))
        raise ValueError(f"{key} must be {known}, got {value!r}")
    return name


def _known_run_kind(key: str, kind: str) -> str:
    """*kind* as a run kind kew launches, or a refusal naming the ones it does.

    The taxonomy is imported lazily: this module keeps ``kew.run_store`` out
    of its module scope.
    """
    from kew.run_store import KNOWN_RUN_KINDS

    name = kind.strip()
    if name not in KNOWN_RUN_KINDS:
        known = ", ".join(sorted(KNOWN_RUN_KINDS))
        raise ValueError(
            f"{key} keys must each name a run kind kew runs ({known}), got {kind!r}"
        )
    return name


class SandboxConfig(BaseModel):
    """Sandboxed dispatch container settings.

    ``enabled`` is tri-state:
    - ``"auto"`` (default): sandbox when a container runtime is detected. When
      one is NOT detected, kew refuses rather than downgrading.
    - ``True``: hard-require a runtime; refuse to dispatch without one.
    - ``False``: do not sandbox. Uncontained, so it also requires
      ``dangerously_skip_containment``.

    ``images`` maps a runner name (``claude-code``, ``opencode``, ``pi``,
    ``hermes``, ``lemonade``) to the container image that implements the
    entrypoint contract for it. ``image`` stays the default for
    ``claude-code``. A runner with neither an ``images`` entry nor that fallback
    cannot be contained.

    The ``image`` default names the digest pin for the packaged build inputs.
    """

    model_config = {"extra": "forbid"}

    enabled: bool | Literal["auto"] = "auto"
    allow_uncontained_flows: bool | None = Field(default=None, strict=True)
    runtime: str = "docker"
    image: str = "kew-agent:docker-e74608ced4fe"
    images: dict[str, str] = {}
    check_image: str = ""
    check_image_inputs: list[str] = []
    network: str = "allowlist"
    acknowledge_open_egress: bool = Field(default=False, strict=True)
    proxy_environment: str = "none"

    host: str = "local"

    hosts: dict[str, str] = {}

    placement: str = ""

    max_memory: str | None = None
    max_cpus: int | None = None

    dangerously_skip_containment: bool = False

    @field_validator("runtime")
    @classmethod
    def validate_runtime(cls, value: str) -> str:
        """Reject a runtime kew has no backend seam for."""
        if value not in SUPPORTED_RUNTIMES:
            supported = ", ".join(repr(name) for name in SUPPORTED_RUNTIMES)
            raise ValueError(f"sandbox.runtime must be one of {supported}")
        return value

    @field_validator("max_memory", mode="before")
    @classmethod
    def validate_max_memory(cls, value: object) -> object:
        """Accept only a lowering of the hard memory cap, never a raise."""
        return value if value is None else validated_max_memory(value)

    @field_validator("max_cpus", mode="before")
    @classmethod
    def validate_max_cpus(cls, value: object) -> object:
        """Accept only a lowering of the hard CPU cap, never a raise."""
        return value if value is None else validated_max_cpus(value)

    @field_validator("host")
    @classmethod
    def known_agent_host(cls, value: str) -> str:
        """A host with no provider behind it must fail at load, not at launch."""
        return _known_sandbox_host("sandbox.host", value)

    @field_validator("hosts")
    @classmethod
    def known_agent_hosts(cls, value: dict[str, str]) -> dict[str, str]:
        """Every override names one run kind kew runs and one host kew knows."""
        resolved: dict[str, str] = {}
        for kind, host in value.items():
            name = _known_run_kind("sandbox.hosts", kind)
            resolved[name] = _known_sandbox_host(f"sandbox.hosts.{name}", host)
        return resolved

    @field_validator("placement")
    @classmethod
    def known_placement(cls, value: str) -> str:
        """A policy kew cannot carry out must fail at load, not at placement."""
        name = value.strip().lower()
        if name and name not in KNOWN_PLACEMENTS:
            known = ", ".join(sorted(KNOWN_PLACEMENTS))
            raise ValueError(f"sandbox.placement must be one of {known}, got {value!r}")
        return name

    def host_for(self, run_kind: str) -> str:
        """The placement governing *run_kind*: its override, else the policy.

        A per-kind :attr:`hosts` entry is an explicit pin and outranks the
        policy.
        """
        return self.hosts.get(run_kind.strip(), self.placement_policy())

    def placement_policy(self) -> str:
        """The resolved placement policy: :attr:`placement`, else :attr:`host`."""
        return self.placement or self.host

    @field_validator("proxy_environment")
    @classmethod
    def validate_proxy_environment(cls, value: str) -> str:
        """Require an explicit choice before forwarding host proxy credentials."""
        if value not in {"none", "inherit"}:
            raise ValueError("sandbox.proxy_environment must be 'none' or 'inherit'")
        return value

    @property
    def uncontained_flows_allowed(self) -> bool:
        """Return whether the explicit remediation exception takes effect."""
        return self.enabled is True and self.allow_uncontained_flows is True

    @field_validator("network")
    @classmethod
    def validate_network(cls, v: str) -> str:
        """``allowlist``, ``open``, or a real Docker network name — never blank."""
        if not v or not v.strip():
            raise ValueError(
                "[sandbox] network must be 'allowlist', 'open', or a Docker "
                "network name; it cannot be blank"
            )
        return v.strip()

    @model_validator(mode="before")
    @classmethod
    def reject_removed_on_missing_runtime(cls, data: object) -> object:
        """``on_missing_runtime`` is gone; point at what replaced it."""
        if isinstance(data, dict) and "on_missing_runtime" in data:
            previous = data["on_missing_runtime"]
            replacement = (
                "set `dangerously_skip_containment = true` (and read what it means)"
                if previous == "host"
                else "delete the key — refusing is now the default"
            )
            raise ValueError(
                f"[sandbox] on_missing_runtime = {previous!r} has been removed. "
                f"kew no longer runs agents on the host without being told to: "
                f"{replacement}."
            )
        return data

    @model_validator(mode="after")
    def reject_contradictory_posture(self) -> "SandboxConfig":
        """``enabled = true`` and ``dangerously_skip_containment`` cannot both hold."""
        if self.enabled is True and self.dangerously_skip_containment:
            raise ValueError(
                "[sandbox] enabled = true requires containment, and "
                "dangerously_skip_containment = true skips it — these "
                "contradict. Remove one: keep `enabled = true` to require a "
                "container, or drop it to run on the host deliberately."
            )
        return self

    @field_validator("check_image_inputs")
    @classmethod
    def _validate_check_image_inputs(cls, v: list[str]) -> list[str]:
        cleaned = [entry.strip() for entry in v]
        if any(not entry for entry in cleaned):
            raise ValueError("sandbox.check_image_inputs entries must not be blank")
        return cleaned

    @field_validator("images")
    @classmethod
    def validate_images(cls, v: dict[str, str]) -> dict[str, str]:
        from kew.runners.registry import KNOWN_RUNNER_NAMES

        normalized: dict[str, str] = {}
        for runner, image in v.items():
            key, ref = runner.strip(), image.strip()
            if not key or not ref:
                raise ValueError(
                    "sandbox.images entries must be non-empty "
                    f'"<runner>" = "<image ref>" pairs, got {runner!r} = {image!r}'
                )
            if key not in KNOWN_RUNNER_NAMES:
                known = ", ".join(sorted(KNOWN_RUNNER_NAMES))
                raise ValueError(
                    f"sandbox.images key {runner!r} is not a known runner, so "
                    "nothing would ever resolve to it. Known runners: "
                    f"{known}."
                )
            if key in normalized:
                raise ValueError(
                    f"sandbox.images maps runner {key!r} more than once "
                    "(keys differing only by surrounding whitespace)"
                )
            normalized[key] = ref
        return normalized

    @field_validator("enabled", mode="before")
    @classmethod
    def validate_enabled(cls, v: object) -> bool | str:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            low = v.strip().lower()
            if low == "auto":
                return "auto"
            if low in ("true", "false"):
                return low == "true"
        raise ValueError(f'sandbox.enabled must be true, false, or "auto", got {v!r}')


class HostsConfig(BaseModel):
    """``[hosts]`` — where a verification job runs."""

    model_config = {"extra": "forbid"}

    provider: str = "local"

    @field_validator("provider")
    @classmethod
    def known_provider(cls, value: str) -> str:
        """A name with no provider behind it must fail at load, not at use."""
        name = value.strip().lower()
        if name != "local":
            raise ValueError(f'hosts.provider must be "local", got {value!r}')
        return name


def _validate_unit_rate(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"verify.eval_gate.{field_name} must be a finite number in [0.0, 1.0], "
            f"got {value!r}"
        )
    rate = float(value)
    if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
        raise ValueError(
            f"verify.eval_gate.{field_name} must be finite and in [0.0, 1.0], "
            f"got {value!r}"
        )
    return rate


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _validate_positive_int(
    value: Any, *, field_name: str, section: str = "verify.eval_gate"
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"{section}.{field_name} must be an integer >= 1, got {value!r}"
        )
    return int(value)


def _validate_non_negative_int(
    value: Any, *, field_name: str, section: str = "verify.security_gate"
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"{section}.{field_name} must be an integer >= 0, got {value!r}"
        )
    return int(value)


def _validate_strict_bool(value: Any, *, field_name: str, section: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{section}.{field_name} must be a boolean, got {value!r}")
    return value


def _validate_relative_receipt_path(value: str, *, section: str) -> str:
    stripped = value.strip()
    if (
        not stripped
        or any(ch in value for ch in ("\n", "\r", "\x00", "\\"))
        or stripped.startswith("/")
        or Path(stripped).is_absolute()
        or ".." in Path(stripped).parts
    ):
        raise ValueError(
            f"{section}.receipt_path must be a relative path inside "
            f"the repo, got {value!r}"
        )
    normalized = PurePosixPath(stripped).as_posix()
    if not normalized or normalized == "." or normalized.startswith("/"):
        raise ValueError(
            f"{section}.receipt_path must name a file inside the repo, got {value!r}"
        )
    return normalized


def _validate_optional_non_empty_str(
    value: str | None, *, field_name: str, section: str
) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{section}.{field_name} must be a non-empty string when set")
    return stripped


def _validate_optional_sha256(
    value: str | None, *, field_name: str, section: str
) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not _SHA256_HEX_RE.fullmatch(stripped):
        raise ValueError(
            f"{section}.{field_name} must be a 64-char "
            f"lowercase hex SHA-256 digest, got {value!r}"
        )
    return stripped


def _validate_verifying_keys(value: dict[str, str], *, section: str) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key_id, hex_key in value.items():
        clean_id = key_id.strip()
        clean_hex = hex_key.strip()
        if not clean_id:
            raise ValueError(f"{section}.verifying_keys key ids must be non-empty")
        if not _HEX64_RE.fullmatch(clean_hex):
            raise ValueError(
                f"{section}.verifying_keys[{clean_id!r}] must be a "
                "64-char hex Ed25519 verifying key"
            )
        cleaned[clean_id] = clean_hex.lower()
    return cleaned


class EvalGateConfig(BaseModel):
    """``[verify.eval_gate]`` — offline calibration receipt gate before review."""

    model_config = {"extra": "forbid"}

    receipt_path: str

    expected_model: str | None = None

    expected_dataset_sha256: str | None = None

    max_brier: float = 0.15

    max_injection_escape_rate: float = 0.02

    max_calibration_age_days: int = 30

    min_samples: int = 1

    max_false_interruption_rate: float | None = None

    min_blocker_recall: float | None = None

    verifying_keys: dict[str, str] = {}

    require_signature: bool = False

    @field_validator("receipt_path")
    @classmethod
    def relative_receipt_path(cls, value: str) -> str:
        """Restrict the receipt path to a relative file path inside the checkout."""
        return _validate_relative_receipt_path(value, section="verify.eval_gate")

    @field_validator("expected_model")
    @classmethod
    def non_empty_expected_model(cls, value: str | None) -> str | None:
        """Reject blank model expectations so mismatches never hide behind spaces."""
        return _validate_optional_non_empty_str(
            value, field_name="expected_model", section="verify.eval_gate"
        )

    @field_validator("expected_dataset_sha256")
    @classmethod
    def valid_expected_dataset_sha256(cls, value: str | None) -> str | None:
        """Require a 64-char lowercase hex SHA-256 digest when pinned."""
        return _validate_optional_sha256(
            value, field_name="expected_dataset_sha256", section="verify.eval_gate"
        )

    @field_validator("verifying_keys")
    @classmethod
    def valid_verifying_keys(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate ``verifier_key_id -> 64-char hex Ed25519 public key`` entries."""
        return _validate_verifying_keys(value, section="verify.eval_gate")

    @field_validator("require_signature", mode="before")
    @classmethod
    def strict_require_signature(cls, value: Any) -> bool:
        """Require an explicit boolean for ``require_signature``."""
        return _validate_strict_bool(
            value, field_name="require_signature", section="verify.eval_gate"
        )

    @field_validator("max_brier", mode="before")
    @classmethod
    def valid_max_brier(cls, value: Any) -> float:
        """Validate ``max_brier`` is a finite probability in ``[0.0, 1.0]``."""
        return _validate_unit_rate(value, field_name="max_brier")

    @field_validator("max_injection_escape_rate", mode="before")
    @classmethod
    def valid_max_injection_escape_rate(cls, value: Any) -> float:
        """Validate ``max_injection_escape_rate`` is finite in ``[0.0, 1.0]``."""
        return _validate_unit_rate(value, field_name="max_injection_escape_rate")

    @field_validator("max_false_interruption_rate", mode="before")
    @classmethod
    def valid_max_false_interruption_rate(cls, value: Any) -> float | None:
        """Validate optional ``max_false_interruption_rate`` in ``[0.0, 1.0]``."""
        if value is None:
            return None
        return _validate_unit_rate(value, field_name="max_false_interruption_rate")

    @field_validator("min_blocker_recall", mode="before")
    @classmethod
    def valid_min_blocker_recall(cls, value: Any) -> float | None:
        """Validate optional ``min_blocker_recall`` in ``[0.0, 1.0]``."""
        if value is None:
            return None
        return _validate_unit_rate(value, field_name="min_blocker_recall")

    @field_validator("max_calibration_age_days", mode="before")
    @classmethod
    def valid_max_calibration_age_days(cls, value: Any) -> int:
        """Require at least one day of calibration freshness window."""
        return _validate_positive_int(value, field_name="max_calibration_age_days")

    @field_validator("min_samples", mode="before")
    @classmethod
    def valid_min_samples(cls, value: Any) -> int:
        """Require at least one calibration evaluation sample."""
        return _validate_positive_int(value, field_name="min_samples")


class SecurityGateConfig(BaseModel):
    """``[verify.security_gate]`` — offline security receipt gate before review."""

    model_config = {"extra": "forbid"}

    receipt_path: str

    required_suites: list[str] = []

    max_security_age_days: int = 14

    min_attacks_executed: int = 1

    max_reproduced_escapes: int = 0

    max_unlogged_blocks: int = 0

    max_p0: int = 0

    max_p1: int = 0

    require_tree_match: bool = True

    expected_target_repo: str | None = None

    expected_policy_bundle_sha256: str | None = None

    expected_campaign_sha256: str | None = None

    require_signature: bool = False

    verifying_keys: dict[str, str] = {}

    @field_validator("receipt_path")
    @classmethod
    def relative_receipt_path(cls, value: str) -> str:
        """Restrict the receipt path to a relative file path inside the checkout."""
        return _validate_relative_receipt_path(value, section="verify.security_gate")

    @field_validator("required_suites")
    @classmethod
    def non_empty_required_suites(cls, value: list[str]) -> list[str]:
        """Reject blank suite names so required suites never hide behind spaces."""
        cleaned: list[str] = []
        for entry in value:
            stripped = entry.strip()
            if not stripped:
                raise ValueError(
                    "verify.security_gate.required_suites entries must be non-empty"
                )
            if stripped not in cleaned:
                cleaned.append(stripped)
        return cleaned

    @field_validator("max_security_age_days", mode="before")
    @classmethod
    def valid_max_security_age_days(cls, value: Any) -> int:
        """Require at least one day of security receipt freshness window."""
        return _validate_positive_int(
            value,
            field_name="max_security_age_days",
            section="verify.security_gate",
        )

    @field_validator("min_attacks_executed", mode="before")
    @classmethod
    def valid_min_attacks_executed(cls, value: Any) -> int:
        """Require at least one executed security attack."""
        return _validate_positive_int(
            value,
            field_name="min_attacks_executed",
            section="verify.security_gate",
        )

    @field_validator("max_reproduced_escapes", mode="before")
    @classmethod
    def valid_max_reproduced_escapes(cls, value: Any) -> int:
        """Require a non-negative cap on reproduced escapes."""
        return _validate_non_negative_int(value, field_name="max_reproduced_escapes")

    @field_validator("max_unlogged_blocks", mode="before")
    @classmethod
    def valid_max_unlogged_blocks(cls, value: Any) -> int:
        """Require a non-negative cap on unlogged blocks."""
        return _validate_non_negative_int(value, field_name="max_unlogged_blocks")

    @field_validator("max_p0", mode="before")
    @classmethod
    def valid_max_p0(cls, value: Any) -> int:
        """Require a non-negative cap on P0 findings."""
        return _validate_non_negative_int(value, field_name="max_p0")

    @field_validator("max_p1", mode="before")
    @classmethod
    def valid_max_p1(cls, value: Any) -> int:
        """Require a non-negative cap on P1 findings."""
        return _validate_non_negative_int(value, field_name="max_p1")

    @field_validator("require_tree_match", mode="before")
    @classmethod
    def strict_require_tree_match(cls, value: Any) -> bool:
        """Require an explicit boolean for ``require_tree_match``."""
        return _validate_strict_bool(
            value, field_name="require_tree_match", section="verify.security_gate"
        )

    @field_validator("expected_target_repo")
    @classmethod
    def non_empty_expected_target_repo(cls, value: str | None) -> str | None:
        """Reject blank target repo expectations."""
        return _validate_optional_non_empty_str(
            value, field_name="expected_target_repo", section="verify.security_gate"
        )

    @field_validator("expected_policy_bundle_sha256")
    @classmethod
    def valid_expected_policy_bundle_sha256(cls, value: str | None) -> str | None:
        """Require a 64-char lowercase hex SHA-256 digest when pinned."""
        return _validate_optional_sha256(
            value,
            field_name="expected_policy_bundle_sha256",
            section="verify.security_gate",
        )

    @field_validator("expected_campaign_sha256")
    @classmethod
    def valid_expected_campaign_sha256(cls, value: str | None) -> str | None:
        """Require a 64-char lowercase hex SHA-256 digest when pinned."""
        return _validate_optional_sha256(
            value,
            field_name="expected_campaign_sha256",
            section="verify.security_gate",
        )

    @field_validator("require_signature", mode="before")
    @classmethod
    def strict_require_signature(cls, value: Any) -> bool:
        """Require an explicit boolean for ``require_signature``."""
        return _validate_strict_bool(
            value, field_name="require_signature", section="verify.security_gate"
        )

    @field_validator("verifying_keys")
    @classmethod
    def valid_verifying_keys(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate ``verifier_key_id -> 64-char hex Ed25519 public key`` entries."""
        return _validate_verifying_keys(value, section="verify.security_gate")


class ProofGateConfig(BaseModel):
    """``[verify.proof_gate]`` — offline proof-receipt gate (Lean/Rattle/PBT/UI)."""

    model_config = {"extra": "forbid"}

    receipt_path: str
    allowed_provers: list[str] = [
        "lean4",
        "kani",
        "rattle",
        "antt",
        "hypothesis",
        "playwright",
    ]
    max_proof_age_days: int = 14
    min_checks_executed: int = 1
    require_zero_sorry: bool = True
    require_zero_unapproved_axioms: bool = True
    require_tree_match: bool = True
    expected_target_repo: str | None = None
    expected_spec_tree_sha256: str | None = None
    require_signature: bool = True
    verifying_keys: dict[str, str] = {}
    require_artifacts_present: bool = False
    required_artifact_kinds: list[
        Literal["video", "screenshot", "trace", "log", "certificate"]
    ] = []

    @field_validator("receipt_path")
    @classmethod
    def relative_receipt_path(cls, value: str) -> str:
        """Restrict the receipt path to a relative file path inside the checkout."""
        return _validate_relative_receipt_path(value, section="verify.proof_gate")

    @field_validator("required_artifact_kinds")
    @classmethod
    def unique_required_artifact_kinds(cls, value: list[str]) -> list[str]:
        """Drop repeated artifact kinds, keeping first-seen order."""
        return list(dict.fromkeys(value))

    @field_validator("allowed_provers")
    @classmethod
    def non_empty_allowed_provers(cls, value: list[str]) -> list[str]:
        """Reject blank prover entries."""
        cleaned = [entry.strip().lower() for entry in value if entry.strip()]
        if not cleaned or len(cleaned) != len(value):
            raise ValueError(
                "verify.proof_gate.allowed_provers must contain non-empty prover names"
            )
        return list(dict.fromkeys(cleaned))

    @field_validator("max_proof_age_days", mode="before")
    @classmethod
    def valid_max_proof_age_days(cls, value: Any) -> int:
        """Require at least one day of proof receipt freshness window."""
        return _validate_positive_int(
            value,
            field_name="max_proof_age_days",
            section="verify.proof_gate",
        )

    @field_validator("min_checks_executed", mode="before")
    @classmethod
    def valid_min_checks_executed(cls, value: Any) -> int:
        """Require at least one executed proof check."""
        return _validate_positive_int(
            value,
            field_name="min_checks_executed",
            section="verify.proof_gate",
        )

    @field_validator(
        "require_zero_sorry",
        "require_zero_unapproved_axioms",
        "require_tree_match",
        "require_signature",
        "require_artifacts_present",
        mode="before",
    )
    @classmethod
    def strict_bools(cls, value: Any, info: Any) -> bool:
        """Require explicit booleans for proof gate toggles."""
        return _validate_strict_bool(
            value,
            field_name=str(info.field_name or "flag"),
            section="verify.proof_gate",
        )

    @field_validator("expected_target_repo")
    @classmethod
    def non_empty_expected_target_repo(cls, value: str | None) -> str | None:
        """Reject blank target repo expectations."""
        return _validate_optional_non_empty_str(
            value, field_name="expected_target_repo", section="verify.proof_gate"
        )

    @field_validator("expected_spec_tree_sha256")
    @classmethod
    def valid_expected_spec_tree_sha256(cls, value: str | None) -> str | None:
        """Require a 64-char lowercase hex SHA-256 digest when pinned."""
        return _validate_optional_sha256(
            value,
            field_name="expected_spec_tree_sha256",
            section="verify.proof_gate",
        )

    @field_validator("verifying_keys")
    @classmethod
    def valid_verifying_keys(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate ``verifier_key_id -> 64-char hex Ed25519 public key`` entries."""
        return _validate_verifying_keys(value, section="verify.proof_gate")


class VerifyConfig(BaseModel):
    """``[verify]`` — how ``kew verify`` runs one merge verification."""

    model_config = {"extra": "forbid"}

    host: str = "local"

    deselect: list[str] = []

    timeout_seconds: int = 7200

    held_out_before_review: bool = False

    held_out_before_review_timeout_seconds: int = 1200

    suite: Literal["full", "tiered"] = "full"

    frontend: Literal["full", "scoped"] = "full"

    commands: list[str] = []

    workdir: str = "."

    eval_gate: EvalGateConfig | None = None

    security_gate: SecurityGateConfig | None = None

    proof_gate: ProofGateConfig | None = None

    @field_validator("commands")
    @classmethod
    def usable_commands(cls, value: list[str]) -> list[str]:
        """Every configured custom verify command must contain shell text."""
        for command in value:
            if not command.strip():
                raise ValueError("verify.commands entries must be non-empty strings")
        return value

    @field_validator("workdir")
    @classmethod
    def relative_workdir(cls, value: str) -> str:
        """Restrict custom verify workdir to a relative path inside the checkout."""
        stripped = value.strip()
        if (
            not stripped
            or any(ch in value for ch in ("\n", "\r", "\x00"))
            or stripped.startswith("/")
            or Path(stripped).is_absolute()
            or ".." in Path(stripped).parts
        ):
            raise ValueError(
                f"verify.workdir must be a relative path inside the repo, got {value!r}"
            )
        return stripped

    @field_validator("host")
    @classmethod
    def known_host(cls, value: str) -> str:
        """A host with no provider behind it must fail at load, not at use."""
        name = value.strip().lower()
        if name != "local":
            raise ValueError(f'verify.host must be "local", got {value!r}')
        return name

    @field_validator("deselect")
    @classmethod
    def usable_node_ids(cls, value: list[str]) -> list[str]:
        """A node id reaches a shell word; whitespace in one is not one."""
        for node_id in value:
            if not node_id.strip() or len(node_id.split()) != 1:
                raise ValueError(
                    f"verify.deselect entries must be single-word pytest node "
                    f"ids, got {node_id!r}"
                )
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def non_negative_ceiling(cls, value: int) -> int:
        """A negative ceiling is already expired; 0 is the unbounded spelling."""
        if value < 0:
            raise ValueError(
                "verify.timeout_seconds must be 0 (unbounded) or a positive "
                f"number of seconds, got {value}"
            )
        return value

    @field_validator("held_out_before_review_timeout_seconds")
    @classmethod
    def bounded_pre_review_ceiling(cls, value: int) -> int:
        """The pre-review run is the cheap check: it always has a ceiling."""
        if value <= 0:
            raise ValueError(
                "verify.held_out_before_review_timeout_seconds must be a "
                f"positive number of seconds, got {value}"
            )
        return value


class CiConfig(BaseModel):
    """How kew reads a head's GitHub check runs."""

    model_config = {"extra": "forbid"}

    approval_gated_checks: list[str] = ["test", "agent-image-scan"]


class RetryConfig(BaseModel):
    """Retry and backoff settings for failed agent runs."""

    model_config = {"extra": "forbid"}

    max_attempts: int = 3
    max_resume_attempts: int = 2
    backoff_base_seconds: int = 30
    backoff_multiplier: float = 2.0
    retriable_exit_codes: list[int] = [1]

    @model_validator(mode="after")
    def _apply_backward_compat(self) -> "RetryConfig":
        if self.max_attempts < 1:
            self.max_attempts = 1
        max_retries = max(self.max_attempts - 1, 0)
        if self.max_resume_attempts > max_retries:
            self.max_resume_attempts = max_retries
        return self


class ParallelConfig(BaseModel):
    """Concurrency limits for parallel dispatch."""

    model_config = {"extra": "forbid"}

    max_workers: int = 1
    machine_delivery_slots: int | None = Field(default=None, ge=0, strict=True)
    machine_review_slots: int | None = Field(default=None, ge=0, strict=True)
    shutdown_grace_seconds: int = 30

    @field_validator("max_workers")
    @classmethod
    def validate_max_workers(cls, v: int) -> int:
        if v < 1:
            raise ValueError("max_workers must be at least 1")
        return v


class FleetConfig(BaseModel):
    """``[fleet]`` — how many agent runs the WHOLE fleet may have in flight."""

    model_config = {"extra": "forbid"}

    max_concurrent: int | None = None

    @field_validator("max_concurrent")
    @classmethod
    def require_at_least_one_agent(cls, value: int | None) -> int | None:
        """At least one, exactly as ``[parallel] max_workers`` is."""
        if value is not None and value < 1:
            raise ValueError(
                "fleet.max_concurrent must be at least 1: it is the number of "
                "agents allowed in flight anywhere, and 0 would halt the fleet "
                "rather than unbound it"
            )
        return value


class ReviewConfig(BaseModel):
    """PR review handling options."""

    model_config = {"extra": "forbid"}

    auto_reply: bool = True
    include_resolved: bool = False
    max_review_usd: float = 10.0
    max_remediation_usd: float = 40.0
    adversarial: bool = False
    blocking: bool = True
    max_rounds: int = 2
    model: str = ""
    runner: str = ""
    publish_status: bool = True
    publish_comment: bool = True
    stop_rule_after_rounds: int = 6
    stop_rule_max_severity: Literal["low", "medium"] = "medium"

    @field_validator("max_review_usd")
    @classmethod
    def validate_max_review_usd(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("max_review_usd must be a finite number")
        if v < 0:
            raise ValueError("max_review_usd must be >= 0")
        return v

    @field_validator("max_remediation_usd")
    @classmethod
    def validate_max_remediation_usd(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("max_remediation_usd must be a finite number")
        if v < 0:
            raise ValueError("max_remediation_usd must be >= 0")
        return v

    @field_validator("max_rounds")
    @classmethod
    def validate_max_rounds(cls, v: int) -> int:
        if v < 1:
            raise ValueError("max_rounds must be >= 1")
        return v

    @field_validator("stop_rule_after_rounds")
    @classmethod
    def validate_stop_rule_after_rounds(cls, v: int) -> int:
        if v < 0:
            raise ValueError("stop_rule_after_rounds must be >= 0 (0 disables)")
        return v

    @field_validator("stop_rule_max_severity", mode="before")
    @classmethod
    def validate_stop_rule_max_severity(cls, v: Any) -> Any:
        allowed = ("low", "medium")
        if isinstance(v, str):
            normalized = v.strip().lower()
            if normalized in allowed:
                return normalized
        raise ValueError(
            f"stop_rule_max_severity must be one of {allowed!r}, got {v!r}: "
            "the stop rule accepts lows only, or lows and mediums"
        )

    @field_validator("runner")
    @classmethod
    def validate_runner(cls, v: str) -> str:
        if not v:
            return v
        from kew.review_stream import STREAM_VERDICT_RUNNERS

        if v not in STREAM_VERDICT_RUNNERS:
            supported = ", ".join(sorted(STREAM_VERDICT_RUNNERS))
            raise ValueError(
                f"{supported!r} or empty, got {v!r}: "
                "the review verdict must come from the runner's own terminal "
                f"stream event, and only {supported} emits one kew can read"
            )
        return v


class PublicationConfig(BaseModel):
    """The host-owned publication broker.

    ``shadow`` runs the broker BESIDE a real sandboxed dispatch — extract the
    agent's work in a container, filter it, rebuild the tree in a clone the
    agent never touched — and compares that tree against the one the legacy
    path is about to publish. It never publishes anything and never blocks a
    dispatch.

    ``shadow_evidence`` bounds what a divergence leaves behind. Only the most
    recent N are retained.

    ``pr_title_style`` is how the PRs kew opens are titled, and so their squash
    commits on main: ``sentence`` (one plain sentence) or ``conventional``
    (``<type>(<scope>): <summary>``, for a repo whose CI checks titles).
    """

    model_config = {"extra": "forbid"}

    publish: Literal["canonical", "checkout"] = "canonical"
    pr_title_style: Literal["sentence", "conventional"] = "sentence"
    shadow: bool = False
    shadow_evidence: int = 10

    @field_validator("shadow_evidence")
    @classmethod
    def validate_shadow_evidence(cls, v: int) -> int:
        if v < 0:
            raise ValueError(f"shadow_evidence must not be negative, got {v!r}")
        return v


class ResolveConfig(BaseModel):
    """Merge conflict resolution options."""

    model_config = {"extra": "forbid"}

    strategy: str = "merge"
    auto: bool = False
    python_checks: str = ""
    frontend_checks: str = ""

    @field_validator("strategy")
    @classmethod
    def validate_strategy(cls, v: str) -> str:
        allowed = ("merge", "rebase")
        if v not in allowed:
            raise ValueError(f"strategy must be one of {allowed!r}, got {v!r}")
        return v


class OverlapAdvancedConfig(BaseModel):
    """Advanced overlap detection tuning."""

    model_config = {"extra": "forbid"}

    merge_context_ttl_minutes: int = 60

    @field_validator("merge_context_ttl_minutes")
    @classmethod
    def validate_ttl(cls, v: int) -> int:
        if v < 1:
            raise ValueError("merge_context_ttl_minutes must be at least 1")
        return v


class OverlapConfig(BaseModel):
    """Overlap detection and serialization for concurrent dispatch."""

    model_config = {"extra": "forbid"}

    strategy: str = "serialize"
    advanced: OverlapAdvancedConfig = OverlapAdvancedConfig()

    @field_validator("strategy")
    @classmethod
    def validate_strategy(cls, v: str) -> str:
        allowed = ("serialize", "warn", "off")
        if v not in allowed:
            raise ValueError(f"overlap.strategy must be one of {allowed!r}, got {v!r}")
        return v


class TriggersConfig(BaseModel):
    """How many times a CI failure may be re-dispatched (``ci_fix.py``)."""

    model_config = {"extra": "forbid"}

    ci_failure_max_retries: int = 2


class BudgetConfig(BaseModel):
    """Spending limits for agent runs."""

    model_config = {"extra": "forbid"}

    per_issue_usd: float = 15.0
    daily_usd: float = 50.0
    weekly_usd: float = 200.0

    @field_validator("per_issue_usd")
    @classmethod
    def validate_per_issue_usd(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("per_issue_usd must be a finite number")
        if v < 0:
            raise ValueError("per_issue_usd must be >= 0")
        return v

    @field_validator("daily_usd")
    @classmethod
    def validate_daily_usd(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("daily_usd must be a finite number")
        if v < 0:
            raise ValueError("daily_usd must be >= 0")
        return v

    @field_validator("weekly_usd")
    @classmethod
    def validate_weekly_usd(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("weekly_usd must be a finite number")
        if v < 0:
            raise ValueError("weekly_usd must be >= 0")
        return v


class BreakerConfig(BaseModel):
    """Automatic circuit breaker policy."""

    model_config = {"extra": "forbid"}

    enabled: bool = True
    cost_anomaly_factor: float = 3.0
    min_samples: int = 5
    min_anomaly_threshold_usd: float = 0.0
    anomaly_floor_multiple: float = 3.0
    compaction_allowance_factor: float = 0.5

    @field_validator("cost_anomaly_factor")
    @classmethod
    def validate_cost_anomaly_factor(cls, v: float) -> float:
        if not math.isfinite(v) or v <= 1.0:
            raise ValueError("cost_anomaly_factor must be > 1.0")
        return v

    @field_validator("min_samples")
    @classmethod
    def validate_min_samples(cls, v: int) -> int:
        if v < 1:
            raise ValueError("min_samples must be >= 1")
        return v

    @field_validator("min_anomaly_threshold_usd")
    @classmethod
    def validate_min_anomaly_threshold_usd(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError("min_anomaly_threshold_usd must be >= 0")
        return v

    @field_validator("compaction_allowance_factor")
    @classmethod
    def validate_compaction_allowance_factor(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError("compaction_allowance_factor must be >= 0")
        return v

    @field_validator("anomaly_floor_multiple")
    @classmethod
    def validate_anomaly_floor_multiple(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError("anomaly_floor_multiple must be >= 0")
        return v


class ApprovalConfig(BaseModel):
    """Pre-dispatch approval gate for high-estimated-cost runs.

    threshold_usd unset/None means the feature is off (default).
    """

    model_config = {"extra": "forbid"}

    threshold_usd: float | None = None
    label: str = "needs-approval"
    approvers: list[str] = []
    """Optional allowlist of GitHub logins permitted to approve/deny remotely.
    Empty (default) = `kew approve`/`kew deny` admit any actor on the host;
    only the `/approve` comment workflow checks repo write access. Prompt
    profile decisions do not share that rule and are all refused while the
    list is empty."""

    @field_validator("threshold_usd")
    @classmethod
    def validate_threshold_usd(cls, v: float | None) -> float | None:
        if v is None:
            return v
        if not math.isfinite(v):
            raise ValueError("threshold_usd must be a finite number")
        if v < 0:
            raise ValueError("threshold_usd must be >= 0")
        return v


class EpicConfig(BaseModel):
    """Epic DAG driver settings ([epic] in kew.toml)."""

    model_config = {"extra": "forbid"}

    max_parallel: int | None = None
    stall_days: int = 3
    driver_expected_interval_seconds: int = 300
    approvers: list[str] = []
    lock_path: str | None = None
    auto_ci_fix: bool = False
    merge_queue: bool = False
    merge_gate_paths: list[str] = [
        "**/scripts/",
        "**/ratchets/",
        "**/pyproject.toml",
        "**/setup.cfg",
        "**/setup.py",
        "**/tox.ini",
        "**/pytest.ini",
        "**/conftest.py",
        "**/ruff.toml",
        "**/.ruff.toml",
        "**/mypy.ini",
        "**/.mypy.ini",
        "**/.coveragerc",
        "**/.importlinter",
        "**/.bandit",
        "**/uv.lock",
        "**/uv.toml",
        "**/.python-version",
        "**/.semgrep/",
        "**/.semgrepignore",
        "**/trivy.y*ml",
        "**/.trivyignore",
        "**/.xenon-excludes",
        "**/.gitleaks.toml",
        "**/.gitleaksignore",
        "**/.gitattributes",
        "**/mkdocs.y*ml",
        "**/docker/",
        "**/.dockerignore",
        "**/package*.json",
        "**/.npmrc",
        "**/.nvmrc",
        "**/tsconfig*.json",
        "**/*.config.*",
        "**/Caddyfile",
        "**/demo/world/",
        "**/demo/leak-scan*",
        "**/demo/public-repo.json",
        "**/Cargo.toml",
        "**/Cargo.lock",
        ".kew/*-receipt.json",
        ".github/actions/",
        ".github/workflows/",
        "kew.toml",
    ]
    merge_queue_uncontained_gates: list[str] = []

    @field_validator("merge_gate_paths", "merge_queue_uncontained_gates")
    @classmethod
    def _validate_named_entries(cls, v: list[str]) -> list[str]:
        cleaned = [entry.strip() for entry in v]
        if any(not entry for entry in cleaned):
            raise ValueError("epic list entries must not be blank")
        return cleaned

    @field_validator("stall_days")
    @classmethod
    def _validate_stall_days(cls, v: int) -> int:
        if v < 1:
            raise ValueError("epic.stall_days must be >= 1")
        return v

    @field_validator("driver_expected_interval_seconds")
    @classmethod
    def _validate_driver_expected_interval(cls, v: int) -> int:
        if v < 1:
            raise ValueError("epic.driver_expected_interval_seconds must be >= 1")
        return v

    @field_validator("max_parallel")
    @classmethod
    def _validate_max_parallel(cls, v: int | None) -> int | None:
        if v is not None and v < 1:
            raise ValueError("epic.max_parallel must be >= 1")
        return v


class DriveLoadStep(BaseModel):
    """One ``[drive.load]`` threshold: while the load average is above
    ``above``, the drive admits under at most ``max_parallel``."""

    model_config = {"extra": "forbid"}

    above: float
    max_parallel: int

    @field_validator("max_parallel")
    @classmethod
    def _validate_max_parallel(cls, v: int) -> int:
        if v < 0:
            raise ValueError("drive.load thresholds max_parallel must be >= 0")
        return v


class DriveLoadConfig(BaseModel):
    """The load gate (``[drive.load]``): thresholds that lower the drive's cap
    while this machine's one-minute load average is above them."""

    model_config = {"extra": "forbid"}

    thresholds: list[DriveLoadStep] = []


class ReportConfig(BaseModel):
    """Reserved evidence-pack export settings (``[report]`` in kew.toml)."""

    model_config = {"extra": "forbid"}


class RunReportsConfig(BaseModel):
    """Per-run decision-intelligence report export ([run_reports] in kew.toml).

    When enabled, every run that reaches a terminal state writes one small
    markdown report (kew-authored structured frontmatter only) into
    ``sink_path`` — a machine-level location shared by every repo kew
    orchestrates, so cross-project retrieval has a single corpus. Export is
    best-effort and never fails a run.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = False
    sink_path: str = "~/.local/share/kew/runs"

    @field_validator("sink_path")
    @classmethod
    def _validate_sink_path(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("run_reports.sink_path must not be empty")
        return v


class PricingConfig(BaseModel):
    """Custom model pricing overrides for budget tracking."""

    model_config = {"extra": "forbid"}

    overrides: dict[str, list[StrictFloat]] = {}

    def has_route_price(self, model: str) -> bool:
        """Require a usable input/output price for an uncatalogued route."""
        rates = self.overrides.get(model, [])
        return (
            len(rates) == 2
            and all(math.isfinite(rate) and rate >= 0 for rate in rates)
            and any(rates)
        )


_LIFECYCLE_ENTRIES = TypeAdapter(dict[str, LifecycleEntry])


class ModelEolConfig(BaseModel):
    """Offline model lifecycle policy over the curated registry.

    There is no feed and no fetch: the wheel-packaged curated registry is the
    runtime source. ``snapshot_path`` is the *explicit project override* — set
    it to a ``kew/model-lifecycle-registry@1`` document or a ``model-eol/0.1``
    feed file or directory to replace the packaged one; leave it unset (the
    default) and the packaged registry is used.

    Non-tentative ``retired`` models past their shutdown date are refused at
    config and dispatch validation unless explicitly listed in
    ``allow_retired_models``.
    """

    model_config = {"extra": "forbid"}

    snapshot_path: str = ""

    allow_retired_models: list[str] = []

    _snapshot_models: dict[str, LifecycleEntry] = PrivateAttr(default_factory=dict)

    @field_validator("allow_retired_models")
    @classmethod
    def _validate_allow_retired_models(cls, value: list[str]) -> list[str]:
        cleaned = [entry.strip() for entry in value]
        if any(not entry for entry in cleaned):
            raise ValueError("model_eol.allow_retired_models entries must not be blank")
        return cleaned

    @property
    def snapshot_models(self) -> dict[str, LifecycleEntry]:
        """Curated lifecycle rows, keyed by model id."""
        return self._snapshot_models

    @snapshot_models.setter
    def snapshot_models(self, value: dict[str, LifecycleEntry]) -> None:
        self._snapshot_models = _LIFECYCLE_ENTRIES.validate_python(value)


class BillingConfig(BaseModel):
    """How the API-equivalent token cost relates to actual spend.

    kew computes cost from published per-token API pricing — an *API-equivalent
    list price*. What you actually pay depends on the channel: a metered API key
    (list price = real spend), a flat subscription (≈ included), or local
    inference (≈ free, detected per-run from the model). This records the
    account-level channel so the UI can frame the number honestly.
    """

    model_config = {"extra": "forbid"}

    mode: Literal["metered", "subscription"] = "metered"
    plan_label: str = ""
    plan_monthly_usd: float = Field(default=0.0, ge=0)


class FlightRecorderConfig(BaseModel):
    """Flight Recorder capture + local serve settings."""

    model_config = {"extra": "forbid"}

    snapshots: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    expose: bool = False
    extra_origins: list[str] = Field(default_factory=list)
    trusted_proxies: list[str] = Field(default_factory=list)

    @field_validator("trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, v: list[str]) -> list[str]:
        for entry in v:
            if entry == "*":
                raise ValueError(
                    "[flight_recorder].trusted_proxies entry '*' would trust "
                    "forwarded headers from every peer, defeating the allowlist — "
                    "name the proxy addresses instead"
                )
            try:
                network = ipaddress.ip_network(entry, strict=True)
            except ValueError as exc:
                raise ValueError(
                    f"[flight_recorder].trusted_proxies entry {entry!r} must be an IP "
                    "address or a CIDR network with no host bits (e.g. '127.0.0.1' "
                    "or '10.0.0.0/24', not '10.0.0.5/24'); hostnames are never resolved"
                ) from exc
            if network.prefixlen == 0:
                raise ValueError(
                    f"[flight_recorder].trusted_proxies entry {entry!r} trusts every "
                    "peer, the same as '*' — name the proxy addresses instead"
                )
        return v

    @field_validator("extra_origins")
    @classmethod
    def _validate_extra_origins(cls, v: list[str]) -> list[str]:
        from urllib.parse import urlsplit

        for origin in v:
            parts = urlsplit(origin)
            if (
                parts.scheme not in ("http", "https")
                or not parts.netloc
                or parts.path
                or parts.query
                or parts.fragment
            ):
                raise ValueError(
                    f"[flight_recorder].extra_origins entry {origin!r} must be a bare "
                    "origin like 'https://kew.example.com' (scheme + host[:port], "
                    "no path/query/fragment)"
                )
        return v

    @model_validator(mode="after")
    def _validate_exposure(self) -> "FlightRecorderConfig":
        if _is_loopback(self.host) or self.expose:
            return self
        raise ValueError(
            f"[flight_recorder].host={self.host!r} is non-loopback; "
            "set [flight_recorder].expose = true to bind it intentionally."
        )


_DEFAULT_LOG_DIR_OVERRIDE: str | None = None


def _default_log_dir() -> str:
    """Default log dir, honoring KEW_LOG_DIR."""
    if _DEFAULT_LOG_DIR_OVERRIDE is not None:
        return _DEFAULT_LOG_DIR_OVERRIDE
    return os.environ.get("KEW_LOG_DIR") or "./logs/dispatch"


class LoggingConfig(BaseModel):
    """Where run logs live and how long they are kept."""

    model_config = {"extra": "forbid"}

    dir: str = Field(default_factory=_default_log_dir)
    retention_days: int = 0

    @field_validator("retention_days")
    @classmethod
    def validate_retention_days(cls, v: int) -> int:
        if v < 0:
            raise ValueError("retention_days must be >= 0 (0 = keep forever)")
        return v


class HumanReviewConfig(BaseModel):
    """The one human-review policy ([human_review]).

    * ``max_pending_reviews`` is *capacity*: how many publications may sit
      awaiting a human at once. It is counted per canonical GitHub delivery
      repository, never across unrelated repositories.
    * ``max_diff_lines`` counts additions **plus** deletions between the
      trusted base and the artifact.
    * ``max_paths`` counts distinct paths the artifact touches.
    * ``approvers`` is the terminal-judgment allowlist. Empty falls back to
      ``[approval].approvers``; empty there too means any authenticated actor
      may confirm.

    Both thresholds are *inclusive*: exactly ``max_diff_lines`` changed lines
    or exactly ``max_paths`` paths pass unattended; one more stops for a human.
    Zero is legal and means "hold everything".
    """

    model_config = {"extra": "forbid"}

    max_pending_reviews: int = 3
    max_diff_lines: int = 500
    max_paths: int = 20
    approvers: list[str] = []

    @field_validator("max_pending_reviews", "max_diff_lines", "max_paths")
    @classmethod
    def _validate_bound(cls, v: int, info: ValidationInfo) -> int:
        if v < 0:
            raise ValueError(
                f"{info.field_name} must be >= 0 (0 holds every publication)"
            )
        return v


class AuditConfig(BaseModel):
    """Audit-chain verification policy."""

    model_config = {"extra": "forbid"}

    staleness_window: int = 0

    anchor_max_age_days: int = 7

    @field_validator("staleness_window")
    @classmethod
    def _validate_staleness_window(cls, v: int) -> int:
        if v < 0:
            raise ValueError("staleness_window must be non-negative")
        return v

    @field_validator("anchor_max_age_days")
    @classmethod
    def _validate_anchor_max_age_days(cls, v: int) -> int:
        if v < 0:
            raise ValueError("anchor_max_age_days must be non-negative (0 = off)")
        return v


class AlertingConfig(BaseModel):
    """Where run outcomes are announced ([alerting]).

    The spend caps kew actually enforces live in :class:`BudgetConfig`.
    """

    model_config = {"extra": "forbid"}

    webhook_url: str = ""
    notify_on_failure: bool = True
    notify_on_success: bool = False
    notify_on_hold: bool = True


class DelegationConfig(BaseModel):
    """assign-to-kew delegation trigger settings ([delegation]).

    A human assigns a Linear issue to the ``kew`` member (or adds the configured
    label) and ``kew delegate watch`` claims → dispatches it as a one-node
    ephemeral epic. ``assignee`` is the kew member's Linear name, resolved to a
    member id at use; it has no safe default, so it is required only when the
    watcher actually runs, not at config load. ``poll_interval_seconds`` is the
    throttled Linear poll floor; ``fast_interval_seconds`` is the local
    ``tracker_events`` read cadence.

    ``refusal_cooldown_seconds`` damps the budget-refusal re-claim loop. ``0``
    disables the damping.
    """

    model_config = {"extra": "forbid"}

    assignee: str = ""
    label: str = "kew:ready"
    poll_interval_seconds: int = 20
    fast_interval_seconds: int = 2
    refusal_cooldown_seconds: int = 300

    @field_validator("poll_interval_seconds")
    @classmethod
    def _validate_poll_interval_seconds(cls, v: int) -> int:
        if v < 1:
            raise ValueError("delegation.poll_interval_seconds must be at least 1")
        return v

    @field_validator("refusal_cooldown_seconds")
    @classmethod
    def _validate_refusal_cooldown_seconds(cls, v: int) -> int:
        if v < 0:
            raise ValueError("delegation.refusal_cooldown_seconds must be >= 0")
        return v

    @field_validator("fast_interval_seconds")
    @classmethod
    def _validate_fast_interval_seconds(cls, v: int) -> int:
        if v < 1:
            raise ValueError("delegation.fast_interval_seconds must be at least 1")
        return v


class SwitchyardConfig(BaseModel):
    """Fail-closed configuration for an external Switchyard-compatible proxy."""

    model_config = {"extra": "forbid"}

    endpoint: str = ""
    route: str = ""
    expected_version: str = ""
    compatibility_record_path: Path | None = None
    startup_timeout_seconds: int = Field(default=20, gt=0)
    fallback: Literal["refuse"] = "refuse"

    @field_validator("endpoint")
    @classmethod
    def _validate_endpoint(cls, value: str) -> str:
        return _validate_switchyard_endpoint(value)


class CapabilityPinConfig(BaseModel):
    """Minimum kew build capabilities required by a gated config section."""

    model_config = {"extra": "forbid"}

    min_kew_version: str | None = None
    min_schema_version: int | None = Field(default=None, ge=0)

    @field_validator("min_kew_version")
    @classmethod
    def _validate_min_kew_version(cls, value: str | None) -> str | None:
        if value is not None and not _version_tuple(value):
            raise ValueError("min_kew_version must start with a numeric version")
        return value


class InferenceTransportConfig(BaseModel):
    """Inference transport selection."""

    model_config = {"extra": "forbid"}

    mode: Literal["direct", "switchyard"] = "direct"
    capability: CapabilityPinConfig = Field(default_factory=CapabilityPinConfig)
    switchyard: SwitchyardConfig = Field(default_factory=SwitchyardConfig)

    @model_validator(mode="after")
    def _validate_switchyard(self) -> "InferenceTransportConfig":
        _validate_switchyard_mode(self.mode, self.switchyard)
        validate_capability_pin(self.capability)
        return self


def _validate_switchyard_endpoint(value: str) -> str:
    if not value:
        return value
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise ValueError("switchyard endpoint is malformed") from exc
    if not _is_endpoint_origin(parts, host):
        raise ValueError(
            "switchyard endpoint must be an HTTP(S) origin without "
            "userinfo, path, query, or fragment"
        )
    assert host is not None
    if parts.scheme == "http" and not _is_literal_loopback(host):
        raise ValueError(
            "switchyard endpoint permits HTTP only for a literal loopback IP"
        )
    return value


def _is_endpoint_origin(parts: Any, host: str | None) -> bool:
    return bool(
        parts.scheme in ("http", "https")
        and host
        and parts.username is None
        and parts.password is None
        and not parts.path
        and not parts.query
        and not parts.fragment
    )


def _validate_switchyard_mode(
    mode: Literal["direct", "switchyard"], switchyard: SwitchyardConfig
) -> None:
    if mode == "direct":
        return
    if not switchyard.endpoint:
        raise ValueError("switchyard endpoint is required")
    if not switchyard.route.strip():
        raise ValueError("switchyard route must be non-empty")
    if not switchyard.expected_version.strip() and (
        switchyard.compatibility_record_path is None
    ):
        raise ValueError(
            "switchyard expected_version or compatibility_record_path is required"
        )
    if switchyard.compatibility_record_path is not None:
        _validate_regular_file(
            switchyard.compatibility_record_path, "compatibility_record_path"
        )


def _is_literal_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_regular_file(path: Path, field_name: str) -> None:
    if not path.is_absolute():
        raise ValueError(f"switchyard {field_name} must be absolute")
    current = Path(path.anchor)
    try:
        metadata = current.lstat()
        for component in path.parts[1:]:
            current /= component
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError(
                    f"switchyard {field_name} path components must not be symlinks"
                )
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"switchyard {field_name} must be a regular file")
    except OSError:
        raise ValueError(f"switchyard {field_name} must be a regular file") from None


def _runtime_kew_version() -> str:
    from kew import __version__

    return __version__


def _version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for segment in value.split("."):
        match = re.match(r"\d+", segment)
        if match is None:
            break
        parts.append(int(match.group()))
    return tuple(parts)


def _version_is_less(current: str, required: str) -> bool:
    current_parts = _version_tuple(current)
    required_parts = _version_tuple(required)
    width = max(len(current_parts), len(required_parts))
    return current_parts + (0,) * (width - len(current_parts)) < required_parts + (
        0,
    ) * (width - len(required_parts))


def validate_capability_pin(pin: CapabilityPinConfig) -> None:
    """Fail closed when a gated section requires a newer kew capability."""
    current = _runtime_kew_version()
    if pin.min_kew_version and _version_is_less(current, pin.min_kew_version):
        raise ValueError(
            f"inference_transport capability requires kew >= "
            f"{pin.min_kew_version}; running kew is {current}"
        )
    if pin.min_schema_version is not None:
        from kew.run_store import CURRENT_SCHEMA_VERSION

        if pin.min_schema_version > CURRENT_SCHEMA_VERSION:
            raise ValueError(
                f"inference_transport capability requires schema >= "
                f"{pin.min_schema_version}; this kew supports schema "
                f"{CURRENT_SCHEMA_VERSION}"
            )


class DriveMergeConfig(BaseModel):
    """``[drive.merge]`` — the operator's standing merge rule for ``kew drive``.

    With ``enabled``, the drive merges a READY PR on its own when its net paths
    avoid every gate class and protected publication class, and it is not a UI
    change without a recorded browser check. A rule changed under any other
    login is refused, and nothing merges.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = False

    signer: str = ""

    ui_paths: list[str] = ["frontend/"]

    local_fallback: bool = False

    exclude_epics: list[str] = []

    gate: Literal["github", "verify"] = "github"

    @model_validator(mode="after")
    def signed_when_enabled(self) -> "DriveMergeConfig":
        self.signer = self.signer.strip()
        if any(
            not name.strip().casefold().removeprefix("epic:").strip()
            for name in self.exclude_epics
        ):
            raise ValueError("drive.merge.exclude_epics has an empty epic name")
        if self.enabled and not self.signer:
            raise ValueError(
                "drive.merge.enabled needs drive.merge.signer, the GitHub login "
                "that signs the standing merge rule"
            )
        return self


class MergeQueueConfig(BaseModel):
    """``[merge_queue]`` — the project's merge queue (``kew merge queue``).

    The queue verifies ``main`` plus up to ``train`` queued PRs, in queue order,
    with one ``kew verify``, and merges them all when it passes. A failing train
    is bisected to find the PR that breaks it; that PR is failed with the
    reason and the rest are verified again. ``train = 1`` is a plain
    one-at-a-time queue.
    """

    model_config = {"extra": "forbid"}

    train: int = 1

    @field_validator("train")
    @classmethod
    def _validate_train(cls, v: int) -> int:
        if v < 1:
            raise ValueError("merge_queue.train must be >= 1")
        return v


class DriveConfig(BaseModel):
    """``[drive]`` — the project drive (``kew drive``): admission and
    the standing merge rule."""

    model_config = {"extra": "forbid"}

    max_parallel: int = 3
    max_load_per_cpu: float | None = None
    max_swap_used_pct: float | None = None
    launches_during_verify: int = 0
    load: DriveLoadConfig = DriveLoadConfig()
    merge: DriveMergeConfig = Field(default_factory=DriveMergeConfig)

    @field_validator("max_parallel")
    @classmethod
    def _validate_max_parallel(cls, v: int) -> int:
        if v < 1:
            raise ValueError("drive.max_parallel must be >= 1")
        return v

    @field_validator("launches_during_verify")
    @classmethod
    def _validate_launches_during_verify(cls, v: int) -> int:
        if v < 0:
            raise ValueError("drive.launches_during_verify must be >= 0")
        return v

    @field_validator("max_load_per_cpu")
    @classmethod
    def _validate_max_load_per_cpu(cls, v: float | None) -> float | None:
        if v is not None and not (math.isfinite(v) and v > 0):
            raise ValueError("drive.max_load_per_cpu must be a finite number > 0")
        return v

    @field_validator("max_swap_used_pct")
    @classmethod
    def _validate_max_swap_used_pct(cls, v: float | None) -> float | None:
        if v is not None and not (math.isfinite(v) and 0 < v <= 100):
            raise ValueError("drive.max_swap_used_pct must be > 0 and <= 100")
        return v

    @property
    def host_gated(self) -> bool:
        """Whether either host-load threshold is set."""
        return self.max_load_per_cpu is not None or self.max_swap_used_pct is not None


class ServeConfig(BaseModel):
    """``[serve]`` — opt-in console features that spend.

    ``palette_ask`` turns on the palette's ask mode: ``POST /api/palette/ask``
    hands one query and the titles the palette already offers to a model, which
    may only rank those entries. Off by default. ``palette_ask_model`` names
    the model; empty falls back to ``[agent] model``.
    """

    model_config = {"extra": "forbid"}

    palette_ask: bool = False
    palette_ask_model: str = ""


class PathsConfig(BaseModel):
    """Where kew keeps the trees it makes (:mod:`kew.work_dirs`).

    ``work_root`` holds every long-lived tree kew creates: local verify
    checkouts, sandbox clones, reviewer checkouts. Never the OS temp
    directory, which macOS cleans daily under a running suite.
    ``KEW_WORK_ROOT`` overrides it.
    """

    model_config = {"extra": "forbid"}

    work_root: str = work_dirs.DEFAULT_WORK_ROOT


class PolicyTierRuleConfig(BaseModel):
    """One declarative risk-tier rule under ``[policy.tiers.<name>]``."""

    model_config = {"extra": "forbid"}

    paths: list[str] = []
    required_proofs: list[str] = []
    merge_mode: Literal["standing_rule", "human_required"] = "human_required"


class PolicyTiersConfig(BaseModel):
    """``[policy.tiers]`` — risk-tiered proof bundles and merge eligibility."""

    model_config = {"extra": "forbid"}

    routine: PolicyTierRuleConfig = Field(
        default_factory=lambda: PolicyTierRuleConfig(
            paths=[],
            required_proofs=[
                "static",
                "held_out_base",
                "invariants",
                "adversarial_review",
            ],
            merge_mode="standing_rule",
        )
    )
    elevated: PolicyTierRuleConfig = Field(
        default_factory=lambda: PolicyTierRuleConfig(
            paths=["frontend/**", "kew/src/kew/serve/**"],
            required_proofs=[
                "static",
                "held_out_base",
                "invariants",
                "behavioral_ui",
                "adversarial_review",
            ],
            merge_mode="standing_rule",
        )
    )
    critical: PolicyTierRuleConfig = Field(
        default_factory=lambda: PolicyTierRuleConfig(
            paths=[
                "kew/src/kew/publication_*.py",
                "kew/src/kew/sandbox*.py",
                "kew/src/kew/audit*.py",
                "kew/src/kew/security*.py",
                "kew/src/kew/risk_tier.py",
                "kew/src/kew/proof_gate.py",
                "kew/src/kew/policy_enforcement.py",
                "kew/src/kew/test_integrity.py",
                "kew/src/kew/cli/govern.py",
                "kew/src/kew/govern_publish.py",
                "kew/src/kew/govern_review.py",
                "kew/src/kew/standing_merge.py",
                "specs/**/*.lean",
                "specs/**/*.rtl",
                "specs/**/*.tla",
            ],
            required_proofs=[
                "static",
                "held_out_base",
                "invariants",
                "security_gate",
                "adversarial_review_x2",
            ],
            merge_mode="human_required",
        )
    )
    formal_spec_paths: list[str] = ["**/*.lean", "**/*.rtl", "**/*.tla"]


class PolicyConfig(BaseModel):
    """``[policy]`` — declarative risk-tier and proof-standard settings."""

    model_config = {"extra": "forbid"}

    enforce: bool = False
    tiers: PolicyTiersConfig = Field(default_factory=PolicyTiersConfig)
    standing_rule_auto_merge: bool = False
    auto_merge_tiers: list[Literal["routine", "elevated"]] = ["routine"]

    @field_validator("auto_merge_tiers")
    @classmethod
    def _distinct_auto_merge_tiers(
        cls, value: list[Literal["routine", "elevated"]]
    ) -> list[Literal["routine", "elevated"]]:
        """The tiers in first-named order, each once; an empty list is refused."""
        if not value:
            raise ValueError("auto_merge_tiers must name routine, elevated or both")
        return list(dict.fromkeys(value))


class ShadowPolicyConfig(BaseModel):
    """``[shadow.policy]`` — counterfactual shadow evaluation of merge policies."""

    model_config = {"extra": "forbid"}

    enabled: bool = False
    candidate_tiers_file: str = ""


class ShadowReviewConfig(BaseModel):
    """``[shadow.review]`` — passive shadow reviewer evaluation."""

    model_config = {"extra": "forbid"}

    enabled: bool = False
    sample_rate: float = Field(default=0.25, ge=0.0, le=1.0)
    runner: str = ""
    model: str = ""


class ShadowRouteConfig(BaseModel):
    """``[shadow.route]`` — passive shadow evaluation of a candidate route."""

    model_config = {"extra": "forbid"}

    enabled: bool = False
    sample_rate: float = Field(default=0.10, ge=0.0, le=1.0)
    complexities: list[str] = ["simple", "medium"]
    runner: str = ""
    model: str = ""


class ShadowConfig(BaseModel):
    """``[shadow]`` — generalized passive shadow-mode governance."""

    model_config = {"extra": "forbid"}

    enabled: bool = False
    daily_usd: float = Field(default=25.0, ge=0.0)
    evidence_retention: int = Field(default=20, ge=1)
    policy: ShadowPolicyConfig = Field(default_factory=ShadowPolicyConfig)
    review: ShadowReviewConfig = Field(default_factory=ShadowReviewConfig)
    route: ShadowRouteConfig = Field(default_factory=ShadowRouteConfig)


class DispatchConfig(BaseModel):
    """Root configuration model for kew."""

    model_config = {"extra": "forbid"}

    project: ProjectConfig = ProjectConfig()
    tracker: TrackerConfig = TrackerConfig()
    agent: AgentConfig = AgentConfig()
    branches: BranchConfig = Field(default_factory=BranchConfig)
    labels: LabelConfig = LabelConfig()
    commands: CommandsConfig = CommandsConfig()
    ci: CiConfig = CiConfig()
    prompt: PromptConfig = PromptConfig()
    security: SecurityConfig = SecurityConfig()
    sandbox: SandboxConfig = SandboxConfig()
    hosts: HostsConfig = HostsConfig()
    verify: VerifyConfig = VerifyConfig()
    drive: DriveConfig = Field(default_factory=DriveConfig)
    merge_queue: MergeQueueConfig = Field(default_factory=MergeQueueConfig)
    retry: RetryConfig = RetryConfig()
    parallel: ParallelConfig = ParallelConfig()
    fleet: FleetConfig = FleetConfig()
    review: ReviewConfig = ReviewConfig()
    resolve: ResolveConfig = ResolveConfig()
    publication: PublicationConfig = PublicationConfig()
    triggers: TriggersConfig = TriggersConfig()
    budget: BudgetConfig = BudgetConfig()
    breaker: BreakerConfig = BreakerConfig()
    approval: ApprovalConfig = ApprovalConfig()
    epic: EpicConfig = EpicConfig()
    delegation: DelegationConfig = DelegationConfig()
    report: ReportConfig = ReportConfig()
    run_reports: RunReportsConfig = RunReportsConfig()
    pricing: PricingConfig = PricingConfig()
    model_eol: ModelEolConfig = ModelEolConfig()
    billing: BillingConfig = BillingConfig()
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    human_review: HumanReviewConfig = HumanReviewConfig()
    audit: AuditConfig = AuditConfig()
    alerting: AlertingConfig = AlertingConfig()
    routing: RoutingConfig | None = None
    overlap: OverlapConfig = OverlapConfig()
    flight_recorder: FlightRecorderConfig = FlightRecorderConfig()
    serve: ServeConfig = ServeConfig()
    paths: PathsConfig = Field(default_factory=PathsConfig)
    inference_transport: InferenceTransportConfig = Field(
        default_factory=InferenceTransportConfig
    )
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    shadow: ShadowConfig = Field(default_factory=ShadowConfig)

    def fleet_concurrency(self) -> int:
        """The fleet-wide in-flight cap every admission check reads.

        ``[fleet] max_concurrent`` when the operator set it, else ``[parallel]
        max_workers``. Both keys have a floor of 1, so this never returns a
        number a process pool or a dispatch budget cannot be sized from.

        Because ``[fleet] max_concurrent`` wins here, every layer ABOVE the file
        has to write both keys or it would be shadowed by a file value it
        outranks.
        """
        cap = self.fleet.max_concurrent
        return self.parallel.max_workers if cap is None else cap

    @model_validator(mode="after")
    def _merge_queue_needs_a_remediation_path(self) -> "DispatchConfig":
        """``[epic] merge_queue`` requires the governed review stage."""
        if self.epic.merge_queue and not self.review.adversarial:
            raise ValueError(
                "[epic] merge_queue = true requires [review] adversarial = true: "
                "a red combined tree is recorded as a NEEDS_CHANGES review round "
                "and only the governed review stage remediates one"
            )
        return self

    @model_validator(mode="after")
    def _excluded_epics_need_a_resolve_path(self) -> "DispatchConfig":
        """``[drive.merge] exclude_epics`` requires the governed review stage."""
        if self.drive.merge.exclude_epics and not self.review.adversarial:
            raise ValueError(
                "[drive.merge] exclude_epics requires [review] adversarial = true: "
                "an excluded epic's base conflict is resolved only by the "
                "governed review stage's merge-main step"
            )
        return self

    @model_validator(mode="after")
    def _merge_queue_needs_an_explicit_verify_command(self) -> "DispatchConfig":
        """``[epic] merge_queue`` requires ``[commands] verify_loop``."""
        if self.epic.merge_queue and not self.commands.verify_loop.strip():
            raise ValueError(
                "[epic] merge_queue = true requires [commands] verify_loop: the "
                "queue will not fall back to commands.ci, which is usually a "
                "narrower gate than the one a combined tree has to pass"
            )
        return self

    @model_validator(mode="after")
    def _protect_receipt_gate_paths(self) -> "DispatchConfig":
        """Auto-protect configured receipt gate paths in ``merge_gate_paths``."""
        existing = self.epic.merge_gate_paths
        extra: list[str] = []
        for gate in (
            self.verify.eval_gate,
            self.verify.security_gate,
            self.verify.proof_gate,
        ):
            if gate is None:
                continue
            receipt_path = gate.receipt_path
            if receipt_path not in existing and receipt_path not in extra:
                extra.append(receipt_path)
        if extra:
            self.epic = self.epic.model_copy(
                update={"merge_gate_paths": [*existing, *extra]}
            )
        return self


_ENV_OVERRIDES: dict[str, tuple[str, str, type]] = {
    "KEW_RUNNER": ("agent", "runner", str),
    "KEW_TIMEOUT": ("agent", "timeout_minutes", int),
    "KEW_REPO": ("project", "repo", str),
    "KEW_LOG_DIR": ("logging", "dir", str),
    "KEW_MAX_BUDGET": ("agent", "max_budget_usd", float),
    "KEW_MAX_WORKERS": ("parallel", "max_workers", int),
    "KEW_MACHINE_DELIVERY_SLOTS": ("parallel", "machine_delivery_slots", int),
    "KEW_MACHINE_REVIEW_SLOTS": ("parallel", "machine_review_slots", int),
    "KEW_FLEET_MAX_CONCURRENT": ("fleet", "max_concurrent", int),
    "KEW_AUDIT_STALENESS_WINDOW": ("audit", "staleness_window", int),
    "KEW_AUDIT_ANCHOR_MAX_AGE_DAYS": ("audit", "anchor_max_age_days", int),
    "KEW_WORKTREE_BASE": ("branches", "worktree_base", str),
}


def config_variables() -> tuple[str, ...]:
    """Every environment name that steers which project, ledger and caps a kew
    process resolves: ``KEW_PROJECT`` and the ``KEW_*`` overrides."""
    return ("KEW_PROJECT", *_ENV_OVERRIDES)


def config_environment(environ: Mapping[str, str], cwd: Path) -> dict[str, str]:
    """The ``KEW_*`` config layer in ``environ``, to carry into another process.

    A relative ``KEW_LOG_DIR`` is read against
    the cwd (the env layer overrides the project anchoring), so it is carried
    resolved against ``cwd``. ``KEW_PROJECT`` is not carried here: the caller
    pins the project it resolved.
    """
    carried = {var: environ[var] for var in _ENV_OVERRIDES if var in environ}
    log_dir = carried.get("KEW_LOG_DIR")
    if log_dir:
        carried["KEW_LOG_DIR"] = str((cwd / log_dir).resolve())
    return carried


def _env_workers_carry_the_fleet_cap(environ: Mapping[str, str]) -> bool:
    """Whether the env layer derives ``[fleet] max_concurrent`` from workers."""
    return "KEW_MAX_WORKERS" in environ and "KEW_FLEET_MAX_CONCURRENT" not in environ


_ENV_CARRIED: dict[str, tuple[str, Callable[[Mapping[str, str]], bool]]] = {
    "fleet.max_concurrent": ("KEW_MAX_WORKERS", _env_workers_carry_the_fleet_cap),
}


def env_source(field: str, env: Mapping[str, str] | None = None) -> str | None:
    """The environment variable in force for a dotted field, or ``None``.

    :func:`load_config` applies the env layer LAST — after the file and after
    the DB overrides — so a name returned here is the layer that decided the
    value, whatever the other two said.
    """
    environ = os.environ if env is None else env
    for env_var, (section, attr, _converter) in _ENV_OVERRIDES.items():
        if field == f"{section}.{attr}" and env_var in environ:
            return env_var
    carried = _ENV_CARRIED.get(field)
    if carried is not None and carried[1](environ):
        return carried[0]
    return None


def _project_root() -> Path | None:
    """The explicitly-selected project directory, or None when unset.

    Resolves ``KEW_PROJECT`` (set by the global ``--project`` CLI option). When
    present, config + DB are resolved from this directory regardless of cwd,
    short-circuiting the cwd-upward walk.
    """
    value = os.environ.get("KEW_PROJECT")
    if not value:
        return None
    return Path(value).expanduser()


def _discovery_dirs() -> Iterator[Path]:
    """Directories config discovery searches, nearest first.

    When ``KEW_PROJECT`` / ``--project`` selects a project directory, only that
    directory; otherwise cwd and its parents, stopping at the git root.
    """
    root = _project_root()
    if root is not None:
        yield root
        return
    current = Path.cwd().resolve()
    while True:
        yield current
        if (current / ".git").exists():
            return
        parent = current.parent
        if parent == current:
            return
        current = parent


def _discover_config_path() -> Path | None:
    """Find kew.toml, stopping at git root.

    Side-effect free — no warnings — so it is safe for read-only callers like
    ``resolved_config_path``.
    """
    for directory in _discovery_dirs():
        candidate = directory / "kew.toml"
        if candidate.exists():
            return candidate
    return None


def _refuse_unread_dispatch_toml() -> None:
    """Refuse to run where discovery meets a dispatch.toml before any kew.toml.

    kew does not read ``dispatch.toml``. The first
    directory holding either file decides: a kew.toml is authoritative (a
    dispatch.toml beside it is ignored); a lone dispatch.toml is refused
    without being parsed.
    """
    for directory in _discovery_dirs():
        if (directory / "kew.toml").exists():
            return
        unread = directory / "dispatch.toml"
        if unread.exists():
            raise ConfigError(
                path=unread,
                key="dispatch.toml",
                expectation="a kew.toml; kew does not read dispatch.toml",
                fix="put this project's configuration in kew.toml",
                kind="unread_config_file",
            )


def resolved_config_path(config_path: Path | None = None) -> Path | None:
    """The config file actually in force, or None when none exists.

    Mirrors ``load_config``'s discovery: an explicit *config_path* wins (when it
    exists); otherwise walk up from cwd to the git root. Unlike ``load_config``
    it does NOT fall back to a non-existent ``cwd/kew.toml`` — callers that need
    the real file on disk (e.g. ``kew backup``) get None when there is none.
    """
    if config_path is not None:
        return config_path if config_path.exists() else None
    return _discover_config_path()


def project_root(config_path: Path | None = None) -> Path:
    """The directory every *relative* kew path resolves against.

    Precedence: ``KEW_PROJECT`` / ``--project`` > the directory holding the
    config file in force > cwd.
    """
    selected = _project_root()
    if selected is not None:
        return selected.resolve()
    if config_path is not None:
        return config_path.parent.resolve()
    found = _discover_config_path()
    if found is not None:
        return found.parent.resolve()
    return Path.cwd().resolve()


_log = logging.getLogger(__name__)

OVERRIDABLE_FIELDS: frozenset[str] = frozenset(
    {
        "budget.per_issue_usd",
        "budget.daily_usd",
        "budget.weekly_usd",
        "agent.max_budget_usd",
        "agent.model",
        "review.model",
        "routing.default",
        "routing.simple",
        "routing.medium",
        "routing.complex",
        "breaker.cost_anomaly_factor",
    }
)


def validate_override(field: str, value: Any) -> None:
    """Raise ``ValueError`` if *field* is off-allowlist or *value* is invalid.

    Validates by round-tripping the value through the owning Pydantic model.
    """
    if field not in OVERRIDABLE_FIELDS:
        raise ValueError(f"field {field!r} is not overridable")
    section, attr = field.split(".", 1)

    if section == "routing":
        if isinstance(value, str):
            raise ValueError(
                f"routing.{attr}: a bare string is the runner-name shorthand, "
                "which is rejected for overrides — pass a RouteEntry dict like "
                '{"runner": "claude-code", "model": "..."} instead'
            )
        try:
            RouteEntry.model_validate(value)
        except ValidationError as exc:
            raise ValueError(str(exc.errors()[0]["msg"])) from None
        return

    if field in ("agent.model", "review.model"):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a non-empty string")
        return

    _SECTION_MODELS: dict[str, type[BaseModel]] = {
        "budget": BudgetConfig,
        "agent": AgentConfig,
        "breaker": BreakerConfig,
        "report": ReportConfig,
    }
    model_cls = _SECTION_MODELS[section]
    try:
        model_cls.model_validate({attr: value})
    except ValidationError as exc:
        raise ValueError(str(exc.errors()[0]["msg"])) from None


def _convert_env_value(env_var: str, value: str, converter: type) -> Any:
    """Convert an env var string value, raising a clear ValueError on failure."""
    try:
        return converter(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"env var {env_var!r} = {value!r}: "
            f"cannot convert to {converter.__name__}: {exc}"
        ) from exc


def _find_env_override(
    env_var: str, environ: Mapping[str, str]
) -> tuple[str, str] | None:
    """Return the configured source name and raw environment value."""
    value = environ.get(env_var)
    if value is None:
        return None
    return env_var, value


def _coerce_env_override(*, source_var: str, value: str, converter: type) -> Any:
    """Convert one environment override into a structured failure."""
    try:
        return _convert_env_value(source_var, value, converter)
    except ValueError:
        expectation = "an integer" if converter is int else f"a {converter.__name__}"
        raise ConfigError(
            path=source_var,
            key=source_var,
            expectation=expectation,
            fix=f"set {source_var} to {expectation}; got {value!r}",
            kind="env_override",
        ) from None


_REMOVED_ENV: dict[str, str] = {
    "DISPATCH_TIMEOUT": "KEW_TIMEOUT",
    "DISPATCH_REPO": "KEW_REPO",
    "DISPATCH_LOG_DIR": "KEW_LOG_DIR",
    "DISPATCH_MAX_BUDGET": "KEW_MAX_BUDGET",
    "DISPATCH_MAX_WORKERS": "KEW_MAX_WORKERS",
    "WORKTREE_BASE": "KEW_WORKTREE_BASE",
}


def _warn_removed_env(environ: Mapping[str, str]) -> None:
    """Name every removed environment variable that is still set."""
    from kew.progress import _warn

    for old, new in _REMOVED_ENV.items():
        if old in environ:
            _warn(f"{old} is no longer read and is ignored; set {new} instead.")


def _carry_env_workers_to_the_fleet_cap(
    raw: dict[str, Any], environ: Mapping[str, str]
) -> None:
    """``KEW_MAX_WORKERS`` must move the cap that is actually enforced.

    An explicit ``KEW_FLEET_MAX_CONCURRENT`` still wins, and a ``[fleet]
    max_concurrent`` with no ``KEW_MAX_WORKERS`` set is untouched, so a file-only
    fleet cap still overrides the file's own worker count.
    """
    if not _env_workers_carry_the_fleet_cap(environ):
        return
    fleet_raw = raw.get("fleet")
    if fleet_raw is not None and not isinstance(fleet_raw, dict):
        return
    workers = raw.get("parallel", {}).get("max_workers")
    if workers is None:
        return
    raw.setdefault("fleet", {})["max_concurrent"] = workers


def _apply_env_overrides(
    raw: dict[str, Any], environ: Mapping[str, str]
) -> dict[str, Any]:
    """Apply the KEW_* environment overrides to the raw mapping."""
    _warn_removed_env(environ)
    for env_var, (section, field, converter) in _ENV_OVERRIDES.items():
        override = _find_env_override(env_var, environ)
        if override is None:
            continue
        source_var, value = override
        raw.setdefault(section, {})[field] = _coerce_env_override(
            source_var=source_var,
            value=value,
            converter=converter,
        )
    _carry_env_workers_to_the_fleet_cap(raw, environ)
    return raw


def _refuse_retired_model(
    model: str,
    *,
    key: str,
    rows: Mapping[str, LifecycleEntry],
    waived: list[str],
    config_path: Path,
) -> None:
    if not model or is_free_model(model):
        return
    reason = retired_model_reason(model, rows, waived=waived)
    if reason is not None:
        raise ConfigError(
            path=config_path.resolve(),
            key=key,
            expectation="an active (non-retired) model id",
            fix=reason,
            kind="invalid_value",
        )


def _require_routed_lifecycle_rows(
    config: "DispatchConfig", config_path: Path, *, allow_retired: bool = False
) -> None:
    """Validate routed and configured model ids against the lifecycle registry.

    The rows come from the model catalog, or the explicit
    ``[model_eol].snapshot_path`` override. Free local models (``ollama/*``)
    are exempt here as they are from pricing. A missing routed row requires
    an explicit price. Non-tentative ``retired`` models past shutdown fail closed
    unless explicitly waived in ``[model_eol].allow_retired_models`` or
    ``allow_retired=True`` (used only by read-only model-picker UIs so
    operators can see and migrate off a retired pin).
    """
    rows = config.model_eol.snapshot_models
    waived = config.model_eol.allow_retired_models
    if not allow_retired:
        _refuse_retired_model(
            config.agent.model,
            key="agent.model",
            rows=rows,
            waived=waived,
            config_path=config_path,
        )
        _refuse_retired_model(
            config.review.model,
            key="review.model",
            rows=rows,
            waived=waived,
            config_path=config_path,
        )
    if config.routing is None:
        return
    for lane in ("default", "simple", "medium", "complex"):
        entry = getattr(config.routing, lane)
        if not isinstance(entry, RouteEntry) or not entry.model:
            continue
        if is_free_model(entry.model):
            continue
        if _lookup_lifecycle_entry(entry.model, rows) is None:
            if config.pricing.has_route_price(entry.model):
                continue
            raise ConfigError(
                path=config_path.resolve(),
                key=f"routing.{lane}.model",
                expectation="a model id with a lifecycle row or an explicit price",
                fix=f"{entry.model}: registry gap (no curated lifecycle row). "
                "Set input and output rates in [pricing.overrides] for this id "
                "or route to a catalog model",
                kind="invalid_value",
            )
        if not allow_retired:
            _refuse_retired_model(
                entry.model,
                key=f"routing.{lane}.model",
                rows=rows,
                waived=waived,
                config_path=config_path,
            )


def _merge_model_eol_snapshot(raw: dict[str, Any], config_path: Path) -> None:
    """Translate an unusable lifecycle registry into the config envelope."""
    try:
        merge_model_eol_snapshot_into_raw(raw, config_path.parent)
    except RegistryError as exc:
        raise ConfigError(
            path=config_path.resolve(),
            key="model_eol.snapshot_path",
            expectation="a kew/model-lifecycle-registry@1 JSON file or a "
            "model-eol/0.1 feed file or directory",
            fix=f"{exc}; point model_eol.snapshot_path to a valid "
            "kew/model-lifecycle-registry@1 document or model-eol/0.1 feed",
            kind="snapshot",
        ) from exc


def _apply_db_overrides(raw: dict[str, Any], store: "RunStore") -> dict[str, Any]:
    """Merge allowlisted config_overrides rows into *raw* (mutates in-place)."""
    for row in store.list_config_overrides():
        field: str = row["field"]
        if field not in OVERRIDABLE_FIELDS:
            continue
        section, attr = field.split(".", 1)
        value = json.loads(row["value_json"])
        try:
            validate_override(field, value)
        except ValueError:
            _log.warning("skipping invalid config override %s=%r", field, value)
            continue
        if section not in raw:
            raw[section] = {}
        raw[section][attr] = value
    return raw


def _resolve_config_path(root: Path | None) -> Path:
    """Config file to load when the caller passed none.

    Discovery wins; otherwise a selected project resolves from its own dir (never
    the cwd), and only a bare invocation falls back to
    ``cwd/kew.toml``.
    """
    _refuse_unread_dispatch_toml()
    found = _discover_config_path()
    if found is not None:
        return found
    base = root if root is not None else Path.cwd()
    return base / "kew.toml"


def _anchor_log_dir(raw: dict[str, Any], root: Path) -> None:
    """Anchor a relative ``logging.dir`` (and thus the DB) to the project root.

    An explicit KEW_LOG_DIR still wins (the env loop overrides this); absolute
    log dirs are left untouched.

    The anchor is the canonical checkout, so a linked worktree and its main
    checkout open the same ledger.
    """
    logging_raw = raw.get("logging")
    toml_dir = logging_raw.get("dir") if isinstance(logging_raw, dict) else None
    base_dir = toml_dir if toml_dir is not None else _default_log_dir()
    if not Path(base_dir).is_absolute():
        anchor = _ledger_root(root)
        raw.setdefault("logging", {})["dir"] = str((anchor / base_dir).resolve())


def _ledger_root(root: Path) -> Path:
    """*root*'s place in the checkout every linked worktree shares, else *root*.

    A project in a subdirectory keeps that subdirectory. Git metadata the
    ledger cannot read keeps the checkout's own root: the managed open refuses
    that layout itself.
    """
    from kew.ledger_identity import LedgerIdentityError, canonical_checkout_path

    try:
        return canonical_checkout_path(root)
    except LedgerIdentityError:
        return root


def _anchor_worktree_base(raw: dict[str, Any], root: Path) -> None:
    """Anchor the effective relative checkout root to the selected project."""
    branches_raw = raw.get("branches")
    if branches_raw is not None and not isinstance(branches_raw, dict):
        return
    configured = (
        branches_raw.get("worktree_base") if isinstance(branches_raw, dict) else None
    )
    base = configured if configured is not None else BranchConfig().worktree_base
    if not isinstance(base, str):
        return
    expanded = Path(base).expanduser()
    if not expanded.is_absolute():
        expanded = (root / expanded).resolve()
    if not Path(base).is_absolute():
        raw.setdefault("branches", {})["worktree_base"] = str(expanded)


_SNAPSHOT_PROVENANCE: dict[str, tuple[str, ...]] = {
    "model_eol": ("snapshot_models",),
}


def _reject_operator_snapshot_provenance(raw: dict[str, Any], path: Path) -> None:
    """Raise if the operator's TOML writes a loader-set provenance key.

    Called on the TOML source *before* the snapshot merges overwrite it, so the
    hand-written key is named in the error instead of being silently replaced.
    """
    for section, keys in _SNAPSHOT_PROVENANCE.items():
        table = raw.get(section)
        if not isinstance(table, dict):
            continue
        for key in keys:
            if key in table:
                dotted_key = f"[{section}].{key}"
                raise ConfigError(
                    path=path.resolve(),
                    key=dotted_key,
                    expectation="loader-managed snapshot provenance",
                    fix=f"remove {dotted_key}; the loader supplies it",
                    kind="provenance",
                )


def _take_snapshot_provenance(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Pop the loader-injected provenance out of *raw* and return it by section.

    What remains in *raw* is the operator-writable schema, which the models
    validate with ``extra="forbid"``.
    """
    taken: dict[str, dict[str, Any]] = {}
    for section, keys in _SNAPSHOT_PROVENANCE.items():
        table = raw.get(section)
        if not isinstance(table, dict):
            continue
        for key in keys:
            if key in table:
                taken.setdefault(section, {})[key] = table.pop(key)
    return taken


def _apply_snapshot_provenance(
    config: "DispatchConfig", taken: dict[str, dict[str, Any]]
) -> None:
    """Carry the popped provenance onto the validated config object."""
    for section, values in taken.items():
        target = getattr(config, section)
        for key, value in values.items():
            setattr(target, key, value)


def load_config(
    config_path: Path | None = None,
    *,
    store: "RunStore | None" = None,
    env: Mapping[str, str] | None = None,
    allow_retired: bool = False,
) -> DispatchConfig:
    """Load config from kew.toml, optional DB overrides, and env var overrides.

    Precedence (highest wins): **env > DB override > kew.toml > defaults**.
    When *store* is None the DB layer is skipped.

    Args:
        config_path: Explicit path to a TOML config file. If None, walks up
            from cwd to find kew.toml, stopping at the git root.
        store: Optional run store. When provided, allowlisted rows from the
            ``config_overrides`` table are merged after TOML and before env
            vars.
        env: The environment the ``KEW_*`` layer is read from; ``os.environ``
            when None. Pass ``{}`` to compose the layers BELOW the environment.
            Discovery is deliberately NOT affected: ``KEW_PROJECT`` and the
            log-dir anchoring still read the real environment.

    Returns:
        Validated DispatchConfig.
    """
    root = _project_root()
    if config_path is None:
        config_path = _resolve_config_path(root)

    raw: dict[str, Any] = {}
    if config_path.exists():
        raw = _read_toml_cached(config_path)
    _reject_operator_snapshot_provenance(raw, config_path)
    selected_root = project_root(config_path)
    _anchor_log_dir(raw, selected_root)

    _merge_model_eol_snapshot(raw, config_path)

    if store is not None:
        _apply_db_overrides(raw, store)

    raw = _apply_env_overrides(raw, os.environ if env is None else env)
    _anchor_worktree_base(raw, selected_root)

    provenance = _take_snapshot_provenance(raw)
    config = _validate_dispatch_config(raw, config_path)
    _apply_snapshot_provenance(config, provenance)
    _require_routed_lifecycle_rows(config, config_path, allow_retired=allow_retired)
    work_dirs.configure(
        config.paths.work_root,
        ledger=(selected_root, Path(config.logging.dir).resolve() / "dispatch.db"),
    )
    return config
