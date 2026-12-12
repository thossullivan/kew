"""Vercel Labs fx coding agent runner with ephemeral FX_HOME isolation."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from kew.credential_surface import redact_credentials
from kew.inference_transport import RunnerTransportCapability
from kew.runners.protocol import (
    RUN_TOTALS_KEY,
    ContainmentPosture,
    LoopStyle,
    PublicationStyle,
    ResultClassification,
    RunTotals,
    StreamEvent,
)
from kew.work_dirs import make_work_dir

if TYPE_CHECKING:
    from kew.config import DispatchConfig
    from kew.tracking import DispatchResult

FX_API_KEY_ENV = "KEW_FX_API_KEY"
FX_PROXY_PROVIDER = "kew-proxy"
_FORBIDDEN_PROJECT_ENTRIES = frozenset({".mcp.json", ".fx.json", ".fx"})
_TRANSIENT_ERRORS = (
    "rate limit",
    "429",
    "503",
    "network",
    "timeout",
    "timed out",
    "overloaded",
    "temporarily unavailable",
    "connection reset",
)


class FxProjectConfigError(ValueError):
    """Project checkout contains untrusted fx or MCP configuration."""


def _is_forbidden_fx_name(raw_name: str) -> bool:
    from kew.publication_filter import _normalize

    return _normalize(raw_name) in _FORBIDDEN_PROJECT_ENTRIES


def _check_fx_directory(directory: Path, root: Path) -> None:
    try:
        entries = sorted(os.scandir(directory), key=lambda item: item.name)
    except OSError as exc:
        raise FxProjectConfigError(
            f"fx preflight cannot inspect checkout {directory}: {exc}"
        ) from exc
    for entry in entries:
        if entry.name == ".git":
            continue
        rel = Path(entry.path).relative_to(root).as_posix()
        if entry.is_symlink():
            if _is_forbidden_fx_name(entry.name):
                raise FxProjectConfigError(
                    f"fx preflight refused untrusted symlink {rel!r} in checkout"
                )
            continue
        if _is_forbidden_fx_name(entry.name):
            raise FxProjectConfigError(
                f"fx preflight refused untrusted project config {rel!r} in checkout"
            )
        if entry.is_dir(follow_symlinks=False):
            _check_fx_directory(Path(entry.path), root)


def validate_fx_project_tree(checkout_dir: Path) -> None:
    """Recursively refuse untrusted ``.mcp.json``, ``.fx.json``, or ``.fx`` configs."""
    _check_fx_directory(checkout_dir, checkout_dir)


def build_fx_proxy_settings(
    *,
    base_url: str,
    api_format: str,
    has_api_key: bool,
) -> dict[str, Any]:
    """Build an ephemeral ``FX_HOME/settings.json`` document for a proxy endpoint."""
    auth: dict[str, str] = (
        {"type": "bearer", "env": FX_API_KEY_ENV} if has_api_key else {"type": "none"}
    )
    provider_def: dict[str, Any] = {
        "protocol": api_format,
        "base_url": base_url,
        "auth": auth,
    }
    return {"providers": {FX_PROXY_PROVIDER: provider_def}}


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def _extract_usage(payload: dict[str, Any]) -> tuple[int, int, int, int]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0, 0
    return (
        _non_negative_int(usage.get("input_tokens")),
        _non_negative_int(usage.get("output_tokens")),
        _non_negative_int(usage.get("cache_write_tokens")),
        _non_negative_int(usage.get("cache_read_tokens")),
    )


def _resolved_model_name(payload: dict[str, Any]) -> str | None:
    for key in ("served_model", "model"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _parse_turn_start(raw: str, payload: dict[str, Any]) -> StreamEvent:
    meta: dict[str, object] = {}
    for key in ("session_id", "model", "provider"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            meta[key] = val
    return StreamEvent(raw_line=raw, event_type="init", metadata=meta)


def _parse_tool_start(raw: str, payload: dict[str, Any]) -> StreamEvent:
    tool = str(payload.get("name") or "")
    target = str(payload.get("target") or "")
    summary = f"{tool}: {target}" if target else tool
    meta: dict[str, object] = {}
    if tool:
        meta["tool"] = tool
    call_id = payload.get("call_id")
    if isinstance(call_id, str) and call_id:
        meta["call_id"] = call_id
    return StreamEvent(
        raw_line=raw,
        event_type="tool_use",
        message=redact_credentials(summary),
        tool_uses=1,
        metadata=meta,
    )


def _parse_tool_end(raw: str, payload: dict[str, Any]) -> StreamEvent:
    tool = str(payload.get("name") or "")
    status = str(payload.get("status") or "")
    err = str(payload.get("error") or "")
    detail = f"{tool} ({status}): {err}" if err else f"{tool} ({status})"
    meta: dict[str, object] = {}
    if tool:
        meta["tool"] = tool
    if status:
        meta["status"] = status
    return StreamEvent(
        raw_line=raw,
        event_type="activity",
        message=redact_credentials(detail.strip()),
        metadata=meta,
    )


def _result_message(payload: dict[str, Any]) -> str:
    for key in ("final_output", "output", "error"):
        val = payload.get(key)
        if val:
            return str(val)
    return ""


def _parse_result(raw: str, payload: dict[str, Any]) -> StreamEvent:
    inp, out, cache_create, cache_read = _extract_usage(payload)
    model = _resolved_model_name(payload)
    meta: dict[str, object] = {}
    sid = payload.get("session_id")
    if isinstance(sid, str) and sid:
        meta["session_id"] = sid
    has_signal = (
        inp > 0 or out > 0 or cache_create > 0 or cache_read > 0 or model is not None
    )
    if has_signal:
        meta[RUN_TOTALS_KEY] = RunTotals(
            cost_usd=None,
            input_tokens=inp,
            output_tokens=out,
            cache_creation_tokens=cache_create,
            cache_read_tokens=cache_read,
            model=model,
        )
    text = _result_message(payload)
    return StreamEvent(
        raw_line=raw,
        event_type="result",
        message=redact_credentials(text),
        input_tokens=inp,
        output_tokens=out,
        cache_creation_tokens=cache_create,
        cache_read_tokens=cache_read,
        metadata=meta,
    )


def _parse_json_event(raw: str, payload: dict[str, Any]) -> StreamEvent:
    etype = str(payload.get("type") or "")
    if etype == "turn_start":
        return _parse_turn_start(raw, payload)
    if etype == "tool_start":
        return _parse_tool_start(raw, payload)
    if etype == "tool_end":
        return _parse_tool_end(raw, payload)
    if etype == "result":
        return _parse_result(raw, payload)
    msg = redact_credentials(str(payload.get("message") or payload.get("error") or raw))
    return StreamEvent(raw_line=raw, event_type="activity", message=msg)


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def normalize_fx_switchyard_endpoint(endpoint: str) -> str:
    """Append ``/v1`` to a pathless Switchyard origin for ``fx``."""
    stripped = endpoint.rstrip("/")
    if not stripped:
        return ""
    parts = urlsplit(stripped)
    if parts.path in ("", "/"):
        return f"{stripped}/v1"
    return stripped


def _resolve_fx_route(config: DispatchConfig, model: str) -> tuple[str, str]:
    """Return ``(endpoint, effective_model)`` for direct or Switchyard ``fx`` runs."""
    if config.inference_transport.mode == "switchyard":
        return (
            normalize_fx_switchyard_endpoint(
                config.inference_transport.switchyard.endpoint
            ),
            model,
        )
    if model.startswith("openrouter/"):
        base = config.agent.fx.base_url or OPENROUTER_BASE_URL
        return base, model.removeprefix("openrouter/")
    return config.agent.fx.base_url, model


def _append_fx_flags(
    args: list[str],
    *,
    provider: str,
    model: str,
    reasoning_effort: str,
) -> list[str]:
    if provider:
        args.extend(["--provider", provider])
    if model:
        args.extend(["--model", model])
    if reasoning_effort:
        args.extend(["--effort", reasoning_effort])
    return args


class FxRunner:
    """Adapter for Vercel Labs ``fx`` running headless with ephemeral ``FX_HOME``."""

    def __init__(self) -> None:
        self._saw_result = False
        self._result_ok = False

    transport_capability = RunnerTransportCapability(
        incoming_api_formats=(
            "chat-completions",
            "anthropic-messages",
            "openai-responses",
        ),
        endpoint_override=True,
        model_override=True,
    )

    @property
    def name(self) -> str:
        return "fx"

    @property
    def loop_style(self) -> LoopStyle:
        return "native"

    @property
    def publication_style(self) -> PublicationStyle:
        return "host"

    def containment_posture(
        self, *, runtime: str | None = None
    ) -> ContainmentPosture | None:
        return None

    @property
    def uncontainable_reason(self) -> str | None:
        return None

    @property
    def required_credentials(self) -> tuple[str, ...]:
        return (FX_API_KEY_ENV,)

    def build_command(
        self,
        *,
        prompt: str,
        config: DispatchConfig,
        env: dict[str, str],
        model: str = "",
    ) -> list[str]:
        self._saw_result = False
        self._result_ok = False
        fx_cfg = config.agent.fx
        fx_home = make_work_dir("fx-home")
        env["FX_HOME"] = str(fx_home)
        endpoint, effective_model = _resolve_fx_route(config, model)
        provider = fx_cfg.provider
        if endpoint:
            settings = build_fx_proxy_settings(
                base_url=endpoint,
                api_format=fx_cfg.api_format,
                has_api_key=bool(env.get(FX_API_KEY_ENV)),
            )
            (fx_home / "settings.json").write_text(
                json.dumps(settings, indent=2) + "\n", encoding="utf-8"
            )
            provider = FX_PROXY_PROVIDER
        cmd = [
            fx_cfg.binary,
            "ask",
            "--full-access",
            "--stream-events",
            "--no-save",
        ]
        return _append_fx_flags(
            cmd,
            provider=provider,
            model=effective_model,
            reasoning_effort=fx_cfg.reasoning_effort,
        )

    def container_args(
        self,
        *,
        config: DispatchConfig,
        model: str = "",
    ) -> list[str]:
        self._saw_result = False
        self._result_ok = False
        fx_cfg = config.agent.fx
        endpoint, effective_model = _resolve_fx_route(config, model)
        is_switchyard = config.inference_transport.mode == "switchyard"
        args: list[str] = []
        if fx_cfg.base_url and not is_switchyard:
            args.extend(["--kew-base-url", fx_cfg.base_url])
        if fx_cfg.base_url or is_switchyard:
            args.extend(["--kew-api-format", fx_cfg.api_format])
        args.extend(["--full-access", "--stream-events", "--no-save"])
        provider = "" if (endpoint or is_switchyard) else fx_cfg.provider
        return _append_fx_flags(
            args,
            provider=provider,
            model=effective_model,
            reasoning_effort=fx_cfg.reasoning_effort,
        )

    def parse_line(self, line: str) -> list[StreamEvent]:
        stripped = line.strip()
        if not stripped:
            return []
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            return [
                StreamEvent(
                    raw_line=line,
                    event_type="activity",
                    message=redact_credentials(stripped),
                )
            ]
        if isinstance(payload, dict):
            if str(payload.get("type") or "") == "result":
                self._saw_result = True
                exit_val = payload.get("exit_code", 0)
                self._result_ok = exit_val == 0 and not payload.get("error")
            return [_parse_json_event(line, payload)]
        return [
            StreamEvent(
                raw_line=line,
                event_type="activity",
                message=redact_credentials(stripped),
            )
        ]

    def classify_result(
        self,
        *,
        exit_code: int,
        last_output: str | None,
        config: DispatchConfig,
    ) -> ResultClassification:
        if exit_code == 0 and (not self._saw_result or self._result_ok):
            return ResultClassification(category="")
        lower = (last_output or "").lower()
        if any(token in lower for token in _TRANSIENT_ERRORS):
            return ResultClassification(category="transient")
        return ResultClassification(category="permanent")

    def supports_resume(self) -> bool:
        return False

    def build_resume_command(
        self,
        *,
        session_id: str,
        prompt: str,
        config: DispatchConfig,
        env: dict[str, str],
        model: str = "",
    ) -> list[str]:
        raise NotImplementedError("fx runner disables saved sessions (--no-save)")

    def enrich_result(
        self,
        result: DispatchResult,
        config: DispatchConfig,
    ) -> None:
        return None
