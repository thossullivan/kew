"""Behavioral tests for the generic ``custom`` harness adapter."""

from __future__ import annotations

import json

import pytest

from kew.config import CustomAgentConfig, DispatchConfig
from kew.runners.capabilities import ContainmentRequirement, CostSignal
from kew.runners.custom import CustomRunner
from kew.runners.protocol import RUN_TOTALS_KEY, RunTotals
from kew.runners.registry import (
    KNOWN_RUNNER_NAMES,
    resolve_runner,
    runner_capabilities,
    runner_required_credentials,
)


def _config_with_custom(**kwargs: object) -> DispatchConfig:
    cfg = DispatchConfig()
    cfg.agent.runner = "custom"
    cfg.agent.custom = CustomAgentConfig(**kwargs)  # type: ignore[arg-type]
    return cfg


def test_custom_runner_is_registered_with_dedicated_credential_allowlist() -> None:
    assert "custom" in KNOWN_RUNNER_NAMES
    assert runner_required_credentials("custom") == ("KEW_CUSTOM_API_KEY",)
    caps = runner_capabilities("custom")
    assert caps.runner == "custom"
    assert caps.resume == "none"
    assert caps.containment is ContainmentRequirement.EXTERNAL
    assert caps.cost is CostSignal.ESTIMATED_TOTAL


def test_resolve_runner_resolves_custom_route() -> None:
    cfg = _config_with_custom(command=["my-harness", "run"])
    cfg.agent.model = "local/qwen-coder"
    route = resolve_runner(cfg)
    assert route.runner.name == "custom"
    assert route.model == "local/qwen-coder"


def test_build_command_requires_configured_command() -> None:
    runner = CustomRunner()
    cfg = _config_with_custom(command=[])
    with pytest.raises(ValueError, match="agent.custom.command"):
        runner.build_command(prompt="fix it", config=cfg, env={})


def test_build_command_applies_model_flag_prompt_mode_and_base_url() -> None:
    runner = CustomRunner()
    cfg = _config_with_custom(
        command=["herdr", "run"],
        extra_args=["--json"],
        model_flag="--model",
        prompt_mode="arg",
        base_url="http://127.0.0.1:4000/v1",
        base_url_env="OPENAI_BASE_URL",
    )
    env: dict[str, str] = {}
    cmd = runner.build_command(
        prompt="implement feature",
        config=cfg,
        env=env,
        model="qwen3-coder",
    )
    assert cmd == [
        "herdr",
        "run",
        "--model",
        "qwen3-coder",
        "--json",
        "implement feature",
    ]
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:4000/v1"


def test_build_command_stdin_mode_omits_prompt_from_argv() -> None:
    runner = CustomRunner()
    cfg = _config_with_custom(command=["my-agent"], prompt_mode="stdin")
    cmd = runner.build_command(prompt="secret prompt", config=cfg, env={})
    assert cmd == ["my-agent"]
    assert "secret prompt" not in cmd


def test_container_args_never_include_binary_or_prompt() -> None:
    runner = CustomRunner()
    cfg = _config_with_custom(
        command=["my-agent"],
        extra_args=["--strict"],
        model_flag="--model",
    )
    args = runner.container_args(config=cfg, model="local/llama")
    assert args == ["--model", "local/llama", "--strict"]


def test_parse_line_handles_kew_events_v1_jsonl() -> None:
    runner = CustomRunner()

    init_events = runner.parse_line(
        json.dumps({"type": "init", "session_id": "sess-1"})
    )
    assert len(init_events) == 1
    assert init_events[0].event_type == "init"
    assert init_events[0].metadata["session_id"] == "sess-1"

    tool_events = runner.parse_line(
        json.dumps({"type": "tool_use", "tool": "bash", "message": "pytest"})
    )
    assert len(tool_events) == 1
    assert tool_events[0].event_type == "tool_use"
    assert tool_events[0].tool_uses == 1
    assert "pytest" in tool_events[0].message

    usage_events = runner.parse_line(
        json.dumps(
            {
                "type": "usage",
                "input_tokens": 1200,
                "output_tokens": 300,
                "cache_read_tokens": 500,
            }
        )
    )
    assert len(usage_events) == 1
    assert usage_events[0].input_tokens == 1200
    assert usage_events[0].output_tokens == 300
    assert usage_events[0].cache_read_tokens == 500

    result_events = runner.parse_line(
        json.dumps(
            {
                "type": "result",
                "cost_usd": 0.42,
                "input_tokens": 1200,
                "output_tokens": 300,
                "model": "local/qwen",
            }
        )
    )
    assert len(result_events) == 1
    totals = result_events[0].metadata[RUN_TOTALS_KEY]
    assert isinstance(totals, RunTotals)
    assert totals.cost_usd == pytest.approx(0.42)
    assert totals.input_tokens == 1200
    assert totals.output_tokens == 300
    assert totals.model == "local/qwen"


def test_parse_line_keeps_unpriced_result_cost_none_and_rejects_negative_cost() -> None:
    runner = CustomRunner()

    unpriced = runner.parse_line(
        json.dumps({"type": "result", "input_tokens": 100, "output_tokens": 50})
    )
    totals = unpriced[0].metadata[RUN_TOTALS_KEY]
    assert isinstance(totals, RunTotals)
    assert totals.cost_usd is None

    negative = runner.parse_line(
        json.dumps({"type": "result", "cost_usd": -1.5, "input_tokens": 100})
    )
    neg_totals = negative[0].metadata[RUN_TOTALS_KEY]
    assert isinstance(neg_totals, RunTotals)
    assert neg_totals.cost_usd is None


def test_parse_line_falls_back_to_activity_for_plain_output() -> None:
    runner = CustomRunner()
    assert runner.parse_line("") == []
    events = runner.parse_line("Running tests in checkout...")
    assert len(events) == 1
    assert events[0].event_type == "activity"
    assert events[0].message == "Running tests in checkout..."


def test_classify_result_and_no_resume() -> None:
    runner = CustomRunner()
    cfg = _config_with_custom(command=["my-agent"])
    assert runner.supports_resume() is False
    assert runner.containment_posture() is None
    assert runner.publication_style == "host"
    assert (
        runner.classify_result(exit_code=0, last_output="", config=cfg).category
        == "permanent"
    )
    assert (
        runner.classify_result(exit_code=1, last_output="boom", config=cfg).category
        == "permanent"
    )
