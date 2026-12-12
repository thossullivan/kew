"""Generic external harness runner implementing the kew-events/v1 contract."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any

from kew.credential_surface import redact_credentials
from kew.runners.protocol import (
    RUN_TOTALS_KEY,
    ContainmentPosture,
    LoopStyle,
    PublicationStyle,
    ResultClassification,
    RunTotals,
    StreamEvent,
)

if TYPE_CHECKING:
    from kew.config import DispatchConfig
    from kew.tracking import DispatchResult


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def _non_negative_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0:
        return None
    return val


def _parse_result_totals(payload: dict[str, Any]) -> RunTotals | None:
    cost = _non_negative_float(payload.get("cost_usd"))
    inp = _non_negative_int(payload.get("input_tokens"))
    out = _non_negative_int(payload.get("output_tokens"))
    cache_create = _non_negative_int(payload.get("cache_creation_tokens"))
    cache_read = _non_negative_int(payload.get("cache_read_tokens"))
    raw_model = payload.get("model")
    model = str(raw_model) if isinstance(raw_model, str) and raw_model else None
    has_signal = (
        cost is not None
        or inp > 0
        or out > 0
        or cache_create > 0
        or cache_read > 0
        or model is not None
    )
    if not has_signal:
        return None
    return RunTotals(
        cost_usd=cost,
        input_tokens=inp,
        output_tokens=out,
        cache_creation_tokens=cache_create,
        cache_read_tokens=cache_read,
        model=model,
    )


def _parse_init_event(raw: str, payload: dict[str, Any]) -> StreamEvent:
    sid = payload.get("session_id")
    meta: dict[str, object] = {"session_id": str(sid)} if sid else {}
    return StreamEvent(raw_line=raw, event_type="init", metadata=meta)


def _parse_tool_event(raw: str, payload: dict[str, Any]) -> StreamEvent:
    tool = str(payload.get("tool") or "")
    msg = redact_credentials(str(payload.get("message") or tool))
    return StreamEvent(
        raw_line=raw,
        event_type="tool_use",
        message=msg,
        tool_uses=1,
        metadata={"tool": tool} if tool else {},
    )


def _parse_usage_event(raw: str, payload: dict[str, Any], etype: str) -> StreamEvent:
    return StreamEvent(
        raw_line=raw,
        event_type=etype,
        input_tokens=_non_negative_int(payload.get("input_tokens")),
        output_tokens=_non_negative_int(payload.get("output_tokens")),
        cache_creation_tokens=_non_negative_int(payload.get("cache_creation_tokens")),
        cache_read_tokens=_non_negative_int(payload.get("cache_read_tokens")),
    )


def _parse_result_event(raw: str, payload: dict[str, Any]) -> StreamEvent:
    totals = _parse_result_totals(payload)
    meta: dict[str, object] = {RUN_TOTALS_KEY: totals} if totals is not None else {}
    return StreamEvent(
        raw_line=raw,
        event_type="result",
        message=redact_credentials(str(payload.get("message") or "")),
        metadata=meta,
    )


def _parse_json_event(raw: str, payload: dict[str, Any]) -> StreamEvent:
    etype = str(payload.get("type") or "")
    if etype == "init":
        return _parse_init_event(raw, payload)
    if etype == "tool_use":
        return _parse_tool_event(raw, payload)
    if etype in ("usage", "step"):
        return _parse_usage_event(raw, payload, etype)
    if etype == "result":
        return _parse_result_event(raw, payload)
    msg = redact_credentials(str(payload.get("message") or raw))
    return StreamEvent(raw_line=raw, event_type="activity", message=msg)


class CustomRunner:
    """Adapter for operator-configured external harnesses and local agents.

    Reads ``[agent.custom]`` for command/args and optional self-hosted endpoint
    forwarding. Parses ``kew-events/v1`` JSONL lines when emitted and treats
    plain stdout lines as activity events.
    """

    @property
    def name(self) -> str:
        return "custom"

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
        return ("KEW_CUSTOM_API_KEY",)

    def build_command(
        self,
        *,
        prompt: str,
        config: DispatchConfig,
        env: dict[str, str],
        model: str = "",
    ) -> list[str]:
        custom = config.agent.custom
        if not custom.command:
            raise ValueError(
                "agent.custom.command must be set to use the 'custom' runner"
            )
        if custom.base_url:
            env[custom.base_url_env] = custom.base_url
        cmd = list(custom.command)
        if model and custom.model_flag:
            cmd.extend([custom.model_flag, model])
        cmd.extend(custom.extra_args)
        if custom.prompt_mode == "arg":
            cmd.append(prompt)
        return cmd

    def container_args(
        self,
        *,
        config: DispatchConfig,
        model: str = "",
    ) -> list[str]:
        custom = config.agent.custom
        args: list[str] = []
        if model and custom.model_flag:
            args.extend([custom.model_flag, model])
        args.extend(custom.extra_args)
        return args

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
        if exit_code == 0:
            return ResultClassification(category="")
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
        raise NotImplementedError("custom runner does not support session resume")

    def enrich_result(
        self,
        result: DispatchResult,
        config: DispatchConfig,
    ) -> None:
        return None
