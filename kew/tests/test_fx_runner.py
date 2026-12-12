"""Boundary wiring tests for the fx runner and its packaged container inputs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kew.config import DispatchConfig
from kew.inference_transport import resolve_inference_transport
from kew.runners.registry import get_runner
from kew.sandbox import (
    _AGENT_IMAGE_BUILD_INPUTS,
    _PACKAGED_IMAGE_DOCKERFILES,
    AGENT_IMAGE_PIN_TAG_RE,
    build_run_argv,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FX_DOCKERFILE = _REPO_ROOT / "docker" / "agent-fx.Dockerfile"
_FX_ENTRYPOINT = _REPO_ROOT / "docker" / "agent-fx-entrypoint.sh"
_PACKAGED_FX_DOCKERFILE = (
    _REPO_ROOT / "kew" / "src" / "kew" / "_docker" / "docker" / "agent-fx.Dockerfile"
)
_PACKAGED_FX_ENTRYPOINT = (
    _REPO_ROOT / "kew" / "src" / "kew" / "_docker" / "docker" / "agent-fx-entrypoint.sh"
)


def test_build_command_uses_ephemeral_fx_home_for_direct_and_proxy_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct routes omit settings.json; proxy routes write secret-free kew-proxy."""
    direct_dir = tmp_path / "direct"
    direct_dir.mkdir()
    monkeypatch.setattr("kew.runners.fx.make_work_dir", lambda prefix: direct_dir)
    runner = get_runner("fx")
    direct_cfg = DispatchConfig.model_validate(
        {
            "agent": {
                "runner": "fx",
                "fx": {"provider": "gateway", "reasoning_effort": "high"},
            }
        }
    )
    direct_env: dict[str, str] = {}
    direct_cmd = runner.build_command(
        prompt="fix the bug", config=direct_cfg, env=direct_env, model="openai/gpt-5"
    )
    assert direct_cmd == [
        "fx",
        "ask",
        "--full-access",
        "--stream-events",
        "--no-save",
        "--provider",
        "gateway",
        "--model",
        "openai/gpt-5",
        "--effort",
        "high",
    ]
    assert "fix the bug" not in direct_cmd
    assert direct_env["FX_HOME"] == str(direct_dir)
    assert not (direct_dir / "settings.json").exists()

    proxy_dir = tmp_path / "proxy"
    proxy_dir.mkdir()
    monkeypatch.setattr("kew.runners.fx.make_work_dir", lambda prefix: proxy_dir)
    proxy_cfg = DispatchConfig.model_validate(
        {
            "agent": {
                "runner": "fx",
                "fx": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "api_format": "openai-chat-completions",
                },
            }
        }
    )
    secret = "sk-test-secret-never-written-to-disk"
    proxy_env = {"KEW_FX_API_KEY": secret}
    proxy_cmd = runner.build_command(
        prompt="hello", config=proxy_cfg, env=proxy_env, model="local/qwen3-coder"
    )
    assert proxy_cmd[proxy_cmd.index("--provider") + 1] == "kew-proxy"
    raw = (proxy_dir / "settings.json").read_text(encoding="utf-8")
    assert secret not in raw
    assert json.loads(raw)["providers"]["kew-proxy"] == {
        "protocol": "openai-chat-completions",
        "base_url": "http://127.0.0.1:8000/v1",
        "auth": {"type": "bearer", "env": "KEW_FX_API_KEY"},
    }


def test_switchyard_transport_admits_fx_and_propagates_to_container_argv(
    tmp_path: Path,
) -> None:
    """Switchyard transport resolves fx and wires KEW_FX_BASE_URL into docker argv."""
    runner = get_runner("fx")
    cfg = DispatchConfig.model_validate(
        {
            "agent": {"runner": "fx", "model": "local/qwen3"},
            "inference_transport": {
                "mode": "switchyard",
                "switchyard": {
                    "endpoint": "http://127.0.0.1:4000",
                    "route": "switchyard/passthrough",
                    "expected_version": "0.3.0",
                },
            },
        }
    )
    resolved = resolve_inference_transport(cfg, runner, "local/qwen3")
    assert resolved.mode == "switchyard"
    assert resolved.endpoint == "http://127.0.0.1:4000"
    assert resolved.model == "switchyard/passthrough"

    argv = build_run_argv(
        runtime="docker",
        image="kew-agent-fx:docker-0123456789ab",
        checkout_dir=tmp_path,
        slug="issue-42",
        network="kew-allowlist",
        runner="fx",
        inference_transport=resolved,
        command=runner.container_args(config=cfg, model=resolved.model),
    )
    assert "KEW_FX_API_KEY" not in argv
    assert "KEW_FX_BASE_URL=http://127.0.0.1:4000/v1" in argv

    from kew.sandbox import build_worker_agent_exec_argv, switchyard_endpoint_env_var

    assert switchyard_endpoint_env_var("fx") == "KEW_FX_BASE_URL"
    exec_argv = build_worker_agent_exec_argv(
        runtime="docker",
        worker_id="0" * 64,
        command=runner.container_args(config=cfg, model=resolved.model),
        runner="fx",
    )
    assert "/usr/local/bin/kew-fx-entrypoint" in exec_argv


def test_packaged_fx_inputs_match_repo_root_and_manifest() -> None:
    """Packaged wheel copies of agent-fx Dockerfile and entrypoint stay in sync."""
    assert _PACKAGED_FX_DOCKERFILE.read_bytes() == _FX_DOCKERFILE.read_bytes()
    assert _PACKAGED_FX_ENTRYPOINT.read_bytes() == _FX_ENTRYPOINT.read_bytes()
    assert _PACKAGED_IMAGE_DOCKERFILES["fx"] == "agent-fx.Dockerfile"
    assert "docker/agent-fx.Dockerfile" in _AGENT_IMAGE_BUILD_INPUTS
    assert "docker/agent-fx-entrypoint.sh" in _AGENT_IMAGE_BUILD_INPUTS
    assert AGENT_IMAGE_PIN_TAG_RE.fullmatch("kew-agent-fx:docker-0123456789ab")
