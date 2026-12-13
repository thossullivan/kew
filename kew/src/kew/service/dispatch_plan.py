"""The dispatch launchpad's read — the resolved route, with provenance.

Every field comes back with its own ``source`` string.

Three rules this module is written to:

* **No tracker call.** The complexity comes from the caller; absent, it is the
  tier label the ready queue's last read found on the item, and absent there
  too it is ``unknown`` with ``known: false`` and the route for the default tier.
* **It writes nothing.** No audit row, no reservation, no probe lease.
* **No secret value.** Credentials travel as ``{name, set}``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kew.budget import effective_budget_view
from kew.config import env_source
from kew.probe_route import resolve_probe_route
from kew.runners.registry import (
    ResolvedRoute,
    explain_runner_route,
    get_runner,
    runner_required_credentials,
)
from kew.sandbox import REFUSAL_OPENSHELL_UNCERTIFIED
from kew.service.dashboard import ready_queue_tier
from kew.service.health import HealthProbes, ProbeCache, review_lane_runner

if TYPE_CHECKING:
    from kew.config import DispatchConfig

_logger = logging.getLogger(__name__)

LANES = ("implement", "review", "remediation")

TIERS = ("simple", "medium", "complex")

ROUTE_TTL_S = 60.0

_UNKNOWN = "unknown"

_CONFIRMED = "confirmed"
_REFUTED = "refuted"
_UNVERIFIED = "unverified"

_ROUTE_REFUSALS = (RuntimeError, ValueError, KeyError, OSError)

_LEDGER_REFUSALS = frozenset({REFUSAL_OPENSHELL_UNCERTIFIED})


REFUSAL_MAX_CHARS = 600

REFUSAL_TAIL_CHARS = 300

_REFUSAL_ELLIPSIS = "..."


def _refusal_line(exc: Exception) -> str:
    """A refusal as one printable line: short enough for a row, whole enough to act on.

    An over-long one keeps its head and its tail and loses the middle, and both
    cuts land on a space.
    """
    flat = "".join(char for char in " ".join(str(exc).split()) if char.isprintable())
    if len(flat) <= REFUSAL_MAX_CHARS:
        return flat
    head = flat[: REFUSAL_MAX_CHARS - len(_REFUSAL_ELLIPSIS) - REFUSAL_TAIL_CHARS]
    head = head[: head.rfind(" ") + 1].rstrip() or head.rstrip()
    tail = flat[-REFUSAL_TAIL_CHARS:]
    tail = tail[tail.find(" ") + 1 :] or tail
    return f"{head}{_REFUSAL_ELLIPSIS}{tail}"


def _sourced(value: Any, source: str) -> dict[str, Any]:
    return {"value": value, "source": source}


@dataclass
class _Lane:
    """One lane's route, already resolved, and where each half came from.

    ``field`` / ``model_field`` are the dotted config fields the DB override
    table is keyed by, one per half.

    ``route`` is ``None`` when the config names a runner this build does not
    have, so ``refusal`` carries the resolver's own message.
    """

    route: ResolvedRoute | None
    runner_source: str
    model_source: str
    field: str
    model_field: str = ""
    refusal: str = ""

    @property
    def runner(self) -> str:
        """The runner's name, or ``''`` when the route could not be resolved."""
        return "" if self.route is None else self.route.runner.name

    @property
    def model(self) -> str:
        return "" if self.route is None else self.route.model


def _review_model(config: DispatchConfig, runner_name: str) -> tuple[str, str, str]:
    """``(model, source, field)`` for the review lane, as the launcher resolves it."""
    if config.review.model:
        return config.review.model, "kew.toml [review].model", "review.model"
    from kew.runners.registry import effective_agent_runner

    if config.agent.model and effective_agent_runner(config) == runner_name:
        return config.agent.model, "kew.toml [agent].model", "agent.model"
    return "", f"{runner_name}'s own default", ""


def _review_lane(config: DispatchConfig) -> _Lane:
    """The reviewer's own route: the ``[review]`` pins, not the node routing."""
    runner_name = review_lane_runner(config)
    model, model_source, model_field = _review_model(config, runner_name)
    return _Lane(
        route=ResolvedRoute(runner=get_runner(runner_name), model=model),
        runner_source=(
            "kew.toml [review].runner"
            if config.review.runner
            else "default (claude-code)"
        ),
        model_source=model_source,
        field="review.runner",
        model_field=model_field,
    )


def _refused_lane(exc: Exception) -> _Lane:
    """A lane whose RUNNER could not be resolved, as a reading."""
    return _Lane(
        route=None,
        runner_source="the configured runner could not be resolved",
        model_source="no runner resolved, so no model was",
        field="",
        refusal=_refusal_line(exc),
    )


def _lane_route(config: DispatchConfig, lane: str, complexity: str | None) -> _Lane:
    try:
        if lane == "implement":
            explained = explain_runner_route(config, complexity)
            return _Lane(
                route=explained.route,
                runner_source=explained.runner_source,
                model_source=explained.model_source,
                field=explained.field,
                model_field=explained.model_field,
            )
        return _review_lane(config)
    except _ROUTE_REFUSALS as exc:
        return _refused_lane(exc)


def _override_source(store: Any, config_field: str, source: str) -> str:
    """Name the layer above the file steering a field: the env, or a DB override."""
    if not config_field:
        return source
    env_var = env_source(config_field)
    if env_var is not None:
        return f"env ({env_var})"
    try:
        override = store.get_config_override(config_field)
    except Exception as exc:  # noqa: BLE001 — a provenance read is never fatal
        _logger.warning("dispatch plan: override %r unreadable: %s", config_field, exc)
        return source
    if not override:
        return source
    by = override.get("set_by") or "?"
    return f"DB override ({config_field}, set by {by})"


@dataclass(frozen=True)
class _Resolved:
    """What one resolution attempt produced: a probe route, or a refusal.

    ``ledger_mark`` is set only for a refusal in ``_LEDGER_REFUSALS`` and
    carries the ledger's newest certification at the moment it was derived.
    ``cacheable`` is false only when that mark could not be taken.
    """

    probe: Any | None = None
    refusal: str = ""
    cacheable: bool = True
    ledger_mark: int | None = None


def _ledger_mark(store: Any) -> int | None:
    """The ledger's newest egress certification, or ``None`` if unreadable."""
    from kew.audit import runtime_egress_certification_mark

    try:
        return runtime_egress_certification_mark(store)
    except Exception as exc:  # noqa: BLE001 — a cache guard is never fatal
        _logger.warning("dispatch plan: certification mark unreadable: %s", exc)
        return None


def _unchanged(store: Any, resolved: _Resolved) -> bool:
    """May this cached resolution still be served?

    A ledger refusal: only while no certification has been appended since it was
    derived — an unreadable mark re-derives, because "I could not check" is
    not "nothing changed".
    """
    if resolved.ledger_mark is None:
        return True
    return _ledger_mark(store) == resolved.ledger_mark


@dataclass
class RouteResolver:
    """``resolve_probe_route`` behind a TTL, with the health node's probe cache.

    Held by the API across requests.
    """

    cache: ProbeCache = field(
        default_factory=lambda: ProbeCache(HealthProbes(), ttl_s=ROUTE_TTL_S)
    )
    ttl_s: float = ROUTE_TTL_S
    _routes: dict[tuple[str, str, str], tuple[float, _Resolved]] = field(
        default_factory=dict
    )

    def resolve(
        self, store: Any, config: DispatchConfig, lane: _Lane, complexity: str | None
    ) -> _Resolved:
        route = lane.route
        if route is None:
            return _Resolved(refusal=lane.refusal)
        key = (route.runner.name, route.model, complexity or "")
        now = datetime.now(UTC).timestamp()
        hit = self._routes.get(key)
        if hit is not None and now - hit[0] < self.ttl_s and _unchanged(store, hit[1]):
            return hit[1]
        resolved = self._resolve(store, config, route, complexity)
        if resolved.cacheable:
            self._routes[key] = (now, resolved)
        else:
            self._routes.pop(key, None)
        return resolved

    def _resolve(
        self,
        store: Any,
        config: DispatchConfig,
        route: ResolvedRoute,
        complexity: str | None,
    ) -> _Resolved:
        try:
            probe = resolve_probe_route(
                config, complexity=complexity, store=store, resolved=route
            )
        except _ROUTE_REFUSALS as exc:
            ledger = getattr(exc, "reason", "") in _LEDGER_REFUSALS
            mark = _ledger_mark(store) if ledger else None
            return _Resolved(
                refusal=_refusal_line(exc),
                cacheable=not ledger or mark is not None,
                ledger_mark=mark,
            )
        return _Resolved(probe=probe)


def _containment(
    resolved: _Resolved,
    config: DispatchConfig,
    runner: str,
    cache: ProbeCache,
    *,
    model: str = "",
) -> dict[str, Any]:
    """The posture this lane would launch under, plus the two host facts."""
    from kew.sandbox import is_provisionable_credential

    probe = resolved.probe
    runtime = config.sandbox.runtime
    image = None if probe is None else probe.image
    if probe is not None:
        runtime = probe.sandbox.runtime or runtime
    direct = config.inference_transport.mode != "switchyard"
    required = runner_required_credentials(runner)
    creds = [{"name": name, "set": cache.env_set(name)} for name in required]
    if any(
        is_provisionable_credential(name, direct=direct, model=model)
        for name in required
    ):
        creds.append(
            {
                "name": "OPENROUTER_PROVISIONING_KEY",
                "set": cache.env_set("OPENROUTER_PROVISIONING_KEY"),
            }
        )
    return {
        "posture": "refused" if probe is None else probe.sandbox.posture,
        "refusal_reason": resolved.refusal or None,
        "runtime": runtime,
        "image": image,
        "image_present": None if image is None else cache.image_present(runtime, image),
        "credential_names_present": creds,
        "source": "resolve_effective_sandbox, as dispatch resolves it",
    }


def _transport(resolved: _Resolved, config: DispatchConfig) -> dict[str, Any]:
    """The inference transport, as the launch would resolve it."""
    probe = resolved.probe
    configured = config.inference_transport.mode
    source = (
        "kew.toml [inference_transport].mode"
        if "mode" in config.inference_transport.model_fields_set
        else f"default ({configured})"
    )
    if probe is None or probe.transport is None:
        return _sourced(configured, source)
    return _sourced(probe.transport.mode, source)


def _cap_source(config: DispatchConfig, store: Any, name: str) -> str:
    """Which layer set one budget cap: a DB override, ``kew.toml``, or neither."""
    file_source = (
        f"kew.toml [budget].{name}"
        if name in config.budget.model_fields_set
        else "default"
    )
    return _override_source(store, f"budget.{name}", file_source)


def _budget(
    config: DispatchConfig, store: Any, issue: int | None, item_id: str | None
) -> dict[str, Any]:
    """The effective money picture, each cap carrying the layer that set it."""
    view = effective_budget_view(config, store, issue, item_id=item_id)
    return {
        "runtime_cap_usd": view.runtime_cap_usd,
        "runtime_cap_source": view.runtime_cap_source,
        "per_issue_cap_usd": view.per_issue_cap_usd,
        "per_issue_cap_source": _cap_source(config, store, "per_issue_usd"),
        "issue_spent_usd": view.issue_spent_usd,
        "daily_cap_usd": view.daily_cap_usd,
        "daily_cap_source": _cap_source(config, store, "daily_usd"),
        "daily_spent_usd": view.daily_spent_usd,
        "per_issue_remaining_usd": view.per_issue_remaining_usd,
        "daily_remaining_usd": view.daily_remaining_usd,
        "runtime_cap_exceeds_issue_headroom": view.runtime_cap_exceeds_issue_headroom,
        "source": "budget.effective_budget_view over recorded spend",
    }


def _warm_prefixes(store: Any, now: datetime) -> dict[str, set[str]]:
    warm: dict[str, set[str]] = {}
    for provider in ("anthropic", "openai", "google"):
        try:
            prefixes = store.warm_prefixes(provider, now)
        except Exception as exc:  # noqa: BLE001 — a cold read is a cold cache
            _logger.warning("dispatch plan: warm prefixes unreadable: %s", exc)
            continue
        if prefixes:
            warm[provider] = set(prefixes)
    return warm


def _no_advice(lane: _Lane, reason: str, source: str) -> dict[str, Any]:
    """The governor row when the governor had nothing to say about this route."""
    return {
        "would_swap": False,
        "reason": reason,
        "recommended_runner": lane.runner,
        "recommended_model": lane.model,
        "est_savings_usd": 0.0,
        "source": source,
    }


def _governor(
    config: DispatchConfig,
    store: Any,
    lane: _Lane,
    complexity: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Would the cache governor move this route, and why.

    Advice only: this endpoint writes no ``routing_decision`` row.
    """
    from kew.runners.governor import PrefixKeyContext, cache_governor

    if lane.route is None:
        return _no_advice(lane, "no_route", "no route resolved, so no advice")
    try:
        _route, decision = cache_governor(
            proposed=lane.route,
            complexity=complexity,
            config=config,
            ctx=PrefixKeyContext(repo=config.project.repo or ""),
            warm_prefixes_by_provider=_warm_prefixes(store, now),
        )
    except Exception as exc:  # noqa: BLE001 — advice must never fail a reading
        _logger.warning("dispatch plan: governor unavailable: %s", exc)
        return _no_advice(lane, "governor_error", "the governor could not be evaluated")
    return {
        "would_swap": decision.applied,
        "reason": decision.reason,
        "recommended_runner": decision.recommended_runner,
        "recommended_model": decision.recommended_model,
        "est_savings_usd": decision.est_savings_usd,
        "source": "runners.governor.cache_governor (advice only, nothing written)",
    }


def _open_hold(store: Any, issue: int | None) -> bool | None:
    """Is an approval hold open on this item? ``None`` when it cannot be read."""
    if issue is None:
        return None
    from kew.report import open_approval_holds

    try:
        return len(open_approval_holds(store, issue_nums=[issue])) > 0
    except Exception as exc:  # noqa: BLE001 — an unreadable hold is not "no hold"
        _logger.warning("dispatch plan: approval holds unreadable: %s", exc)
        return None


def _headroom(budget: dict[str, Any]) -> dict[str, Any]:
    """The tightest money gate between here and a launch.

    ``None`` where spend is unknown — a dash, never a reassuring number.
    """
    per_issue = budget["per_issue_remaining_usd"]
    daily = budget["daily_remaining_usd"]
    known = [v for v in (per_issue, daily) if v is not None]
    if not known:
        return {"usd": None, "binds": None, "source": "spend could not be read"}
    binds = (
        "per_issue" if per_issue is not None and per_issue == min(known) else "daily"
    )
    return {
        "usd": min(known),
        "binds": binds,
        "source": f"[budget].{'per_issue_usd' if binds == 'per_issue' else 'daily_usd'}"
        " less recorded spend",
    }


def _admission(store: Any, issue: int | None, budget: dict[str, Any]) -> dict[str, Any]:
    """The three gates between a planned route and a real dispatch."""
    try:
        stopped = store.get_fleet_stopped()
    except Exception as exc:  # noqa: BLE001 — the latch read is never fatal
        _logger.warning("dispatch plan: fleet latch unreadable: %s", exc)
        stopped = None
    return {
        "fleet_stopped": stopped is not None,
        "fleet_stopped_reason": (stopped or {}).get("reason", "") if stopped else "",
        "open_hold": _open_hold(store, issue),
        "headroom": _headroom(budget),
        "source": "the fleet latch, the approval log and recorded spend",
    }


def _complexity(complexity: str | None, source: str) -> dict[str, Any]:
    """The tier and who named it, or an honest unknown."""
    if complexity in TIERS:
        return {"value": complexity, "source": source, "known": True}
    return {
        "value": _UNKNOWN,
        "source": "no complexity given — the default tier is resolved",
        "known": False,
    }


def _tier(
    config: DispatchConfig, item_id: str | None, complexity: str | None
) -> tuple[str | None, str]:
    """``(tier, source)``: the caller's choice, else the ready queue's label."""
    if complexity in TIERS:
        return complexity, "the caller"
    queued = ready_queue_tier(config, item_id)
    if queued in TIERS:
        return queued, f"the ready queue's `{queued}` label"
    if queued == "":
        return (
            "medium",
            "the ready queue holds it with no tier label — dispatch reads that"
            " as `medium`",
        )
    return None, ""


def _item_keys(item: str | None) -> tuple[int | None, str | None]:
    """``(issue_num, item_id)`` from one item reference.

    A numeric reference is a GitHub issue and keys both dimensions; a tracker
    key (``SFD-12``) keys the per-item one only.

    "Numeric" is ASCII decimal and nothing else.
    """
    if not item:
        return None, None
    text = item.strip().lstrip("#")
    if not text:
        return None, None
    if text.isascii() and text.isdigit():
        return int(text), text
    return None, text


def resolve_dispatch_plan(
    store: Any,
    config: DispatchConfig,
    *,
    item: str | None = None,
    complexity: str | None = None,
    lane: str = "implement",
    resolver: RouteResolver | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One plan reading: what would run, and which rule decided each field.

    Reads only — no audit row, no reservation, no tracker call, no probe spend.
    An unresolvable route is reported through ``containment.refusal_reason``
    with ``posture: refused``; nothing here raises at a reader.
    """
    moment = now or datetime.now(UTC)
    route_cache = resolver if resolver is not None else RouteResolver()
    lane_name = lane if lane in LANES else "implement"
    issue, item_id = _item_keys(item)
    tier, tier_source = _tier(config, item_id, complexity)

    resolved_lane = _lane_route(config, lane_name, tier)
    resolved = route_cache.resolve(store, config, resolved_lane, tier)
    runner = resolved_lane.runner
    budget = _budget(config, store, issue, item_id)
    probe = resolved.probe
    return {
        "checked_at": moment.isoformat(),
        "item": item_id,
        "issue_num": issue,
        "lane": _sourced(lane_name, "the caller"),
        "complexity": _complexity(tier, tier_source),
        "runner": _sourced(
            runner,
            _override_source(store, resolved_lane.field, resolved_lane.runner_source),
        ),
        "model": _sourced(
            resolved_lane.model,
            _override_source(
                store, resolved_lane.model_field, resolved_lane.model_source
            ),
        ),
        "transport": _transport(resolved, config),
        "containment": _containment(
            resolved, config, runner, route_cache.cache, model=resolved_lane.model
        ),
        "budget": budget,
        "governor": _governor(config, store, resolved_lane, tier, moment),
        "route_fingerprint": _sourced(
            None if probe is None else probe.fingerprint,
            "probe_route.resolve_probe_route (spends nothing)",
        ),
        "live_status": _live_status(store, probe, moment),
        "admission": _admission(store, issue, budget),
        "command": _dispatch_command(lane_name, issue),
        "model_override_allowed": _model_override_allowed(config),
    }


def _model_override_allowed(config: DispatchConfig) -> bool:
    """Whether ``POST /api/run-requests`` accepts a ``--model`` override."""
    from kew.runners.registry import resolve_runner

    runners: set[str] = set()
    for tier in (None, *TIERS):
        try:
            runners.add(resolve_runner(config, tier).runner.name)
        except (ValueError, KeyError) as exc:
            _logger.warning(
                "dispatch plan: tier %r does not resolve for model override: %s",
                tier,
                exc,
            )
            return False
    return len(runners) == 1


def _dispatch_command(lane: str, issue: int | None) -> str | None:
    """The terminal command that dispatches this item, or ``None`` when none does."""
    if lane != "implement" or issue is None:
        return None
    return f"kew dispatch {issue}"


def _unverified(source: str) -> dict[str, Any]:
    return {"value": _UNVERIFIED, "source": source, "probed_at": None}


def _probe_verdict(stored: Any, verdict: str) -> str:
    """``route_live_status``'s rule, over the strings the store persists.

    Fresh evidence answers ``confirmed`` or ``refuted`` by the probe's own
    settled state; anything else — expired, missed, a state this build has no
    word for — is ``unverified``.
    """
    if verdict != "hit" or stored is None:
        return _UNVERIFIED
    state = str(getattr(stored.state, "value", stored.state))
    return _CONFIRMED if state == "succeeded" else _REFUTED


def _live_status(store: Any, probe: Any | None, now: datetime) -> dict[str, Any]:
    """Stored live evidence for this exact boundary, and never a fresh probe.

    ``unverified`` covers both "nobody confirmed this boundary" and
    "the evidence expired".
    """
    if probe is None:
        return _unverified("no route to look evidence up for")
    lookup = getattr(store, "lookup_readiness_probe", None)
    if lookup is None:
        return _unverified("this ledger records no readiness probes")
    try:
        result = lookup(probe.fingerprint, now=now)
    except Exception as exc:  # noqa: BLE001 — unreadable evidence is unverified
        _logger.warning("dispatch plan: probe evidence unreadable: %s", exc)
        return _unverified("stored probe evidence could not be read")
    verdict = str(getattr(result.verdict, "value", result.verdict))
    stored = result.probe
    value = _probe_verdict(stored, verdict)
    settled = getattr(stored, "settled_at", None) if stored is not None else None
    return {
        "value": value,
        "source": (
            "stored readiness-probe evidence"
            if value != _UNVERIFIED
            else "no stored readiness probe for this boundary"
        ),
        "probed_at": None if settled is None else settled.isoformat(),
    }


__all__ = [
    "LANES",
    "ROUTE_TTL_S",
    "TIERS",
    "RouteResolver",
    "resolve_dispatch_plan",
]
