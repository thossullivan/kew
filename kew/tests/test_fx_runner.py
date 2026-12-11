"""Behavioral and security boundary tests for the fx runner and its container image."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from kew.config import DispatchConfig
from kew.inference_transport import resolve_inference_transport
from kew.runners.capabilities import (
    RUNNER_CAPABILITIES,
    ContainmentRequirement,
    CostSignal,
)
from kew.runners.protocol import RUN_TOTALS_KEY, RunTotals
from kew.runners.registry import (
    KNOWN_RUNNER_NAMES,
    get_runner,
    preflight_runner_workspace,
)
from kew.sandbox import (
    _AGENT_IMAGE_BUILD_INPUTS,
    _PACKAGED_IMAGE_DOCKERFILES,
    AGENT_IMAGE_PIN_TAG_RE,
    build_run_argv,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENT_DOCKERFILE = _REPO_ROOT / "docker" / "agent.Dockerfile"
_FX_DOCKERFILE = _REPO_ROOT / "docker" / "agent-fx.Dockerfile"
_FX_ENTRYPOINT = _REPO_ROOT / "docker" / "agent-fx-entrypoint.sh"
_PACKAGED_FX_DOCKERFILE = (
    _REPO_ROOT / "kew" / "src" / "kew" / "_docker" / "docker" / "agent-fx.Dockerfile"
)
_PACKAGED_FX_ENTRYPOINT = (
    _REPO_ROOT / "kew" / "src" / "kew" / "_docker" / "docker" / "agent-fx-entrypoint.sh"
)


class TestFxRegistrationAndCapabilities:
    """fx is registered as an external-containment runner with honest capabilities."""

    def test_fx_is_registered_with_external_containment_and_narrow_credential(
        self,
    ) -> None:
        assert "fx" in KNOWN_RUNNER_NAMES
        runner = get_runner("fx")
        assert runner.name == "fx"
        assert runner.loop_style == "native"
        assert runner.publication_style == "host"
        assert runner.containment_posture() is None
        assert runner.containment_posture(runtime="docker") is None
        assert runner.uncontainable_reason is None
        assert runner.required_credentials == ("KEW_FX_API_KEY",)
        assert runner.supports_resume() is False

    def test_fx_capability_manifest_is_accurate(self) -> None:
        caps = RUNNER_CAPABILITIES["fx"]
        assert caps.runner == "fx"
        assert caps.resume == "none"
        assert caps.cost == CostSignal.ESTIMATED_TOTAL
        assert caps.loop == "native"
        assert caps.containment == ContainmentRequirement.EXTERNAL
        assert caps.telemetry == ("activity", "tool_use", "tokens", "terminal")


class TestFxCommandAndSettings:
    """Launches isolate FX_HOME and never leak secrets into config."""

    def test_build_command_uses_ephemeral_fx_home_and_direct_flags(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kew.runners.fx.make_work_dir", lambda prefix: tmp_path)
        runner = get_runner("fx")
        cfg = DispatchConfig.model_validate(
            {
                "agent": {
                    "runner": "fx",
                    "fx": {"provider": "gateway", "reasoning_effort": "high"},
                }
            }
        )
        env: dict[str, str] = {}
        cmd = runner.build_command(
            prompt="fix the bug", config=cfg, env=env, model="openai/gpt-5"
        )
        assert cmd == [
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
        assert "fix the bug" not in cmd
        assert env["FX_HOME"] == str(tmp_path)
        assert not (tmp_path / "settings.json").exists()

    def test_build_command_synthesizes_proxy_settings_without_secret_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kew.runners.fx.make_work_dir", lambda prefix: tmp_path)
        runner = get_runner("fx")
        cfg = DispatchConfig.model_validate(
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
        secret_value = "sk-test-secret-never-written-to-disk"
        env = {"KEW_FX_API_KEY": secret_value}
        cmd = runner.build_command(
            prompt="hello", config=cfg, env=env, model="local/qwen3-coder"
        )
        assert "--provider" in cmd
        assert cmd[cmd.index("--provider") + 1] == "kew-proxy"
        assert cmd[cmd.index("--model") + 1] == "local/qwen3-coder"

        settings_path = tmp_path / "settings.json"
        raw = settings_path.read_text(encoding="utf-8")
        assert secret_value not in raw
        parsed = json.loads(raw)
        proxy = parsed["providers"]["kew-proxy"]
        assert proxy == {
            "protocol": "openai-chat-completions",
            "base_url": "http://127.0.0.1:8000/v1",
            "auth": {"type": "bearer", "env": "KEW_FX_API_KEY"},
        }
        assert "models" not in proxy

    def test_build_command_uses_none_auth_when_key_absent_on_local_proxy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kew.runners.fx.make_work_dir", lambda prefix: tmp_path)
        runner = get_runner("fx")
        cfg = DispatchConfig.model_validate(
            {
                "agent": {
                    "runner": "fx",
                    "fx": {"base_url": "http://127.0.0.1:11434/v1"},
                }
            }
        )
        env: dict[str, str] = {}
        runner.build_command(prompt="hi", config=cfg, env=env, model="local/qwen3")
        parsed = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert parsed["providers"]["kew-proxy"]["auth"] == {"type": "none"}

    def test_switchyard_transport_admits_fx_and_propagates_to_container_argv(
        self, tmp_path: Path
    ) -> None:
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
        assert "-e" in argv
        assert "KEW_FX_API_KEY" in argv
        assert "KEW_FX_BASE_URL=http://127.0.0.1:4000" in argv

    def test_container_args_never_include_binary_or_prompt(self) -> None:
        runner = get_runner("fx")
        cfg = DispatchConfig.model_validate(
            {
                "agent": {
                    "runner": "fx",
                    "fx": {
                        "base_url": "http://127.0.0.1:8000/v1",
                        "api_format": "anthropic-messages",
                        "reasoning_effort": "medium",
                    },
                }
            }
        )
        args = runner.container_args(config=cfg, model="local/coder")
        assert args[0] != "fx"
        assert "--kew-base-url" in args
        assert args[args.index("--kew-base-url") + 1] == "http://127.0.0.1:8000/v1"
        assert "--kew-api-format" in args
        assert args[args.index("--kew-api-format") + 1] == "anthropic-messages"
        assert "--full-access" in args
        assert "--stream-events" in args
        assert "--no-save" in args
        assert "--model" in args
        assert args[args.index("--model") + 1] == "local/coder"
        assert "--effort" in args
        assert args[args.index("--effort") + 1] == "medium"


class TestFxStreamParsing:
    """FxRunner parses real fx v0.0.20 --stream-events JSONL into StreamEvents."""

    def test_parses_turn_start_tool_lifecycle_and_result_usage(self) -> None:
        runner = get_runner("fx")

        init_events = runner.parse_line(
            json.dumps(
                {
                    "type": "turn_start",
                    "session_id": "sess-123",
                    "model": "openai/gpt-5",
                    "provider": "gateway",
                }
            )
        )
        assert len(init_events) == 1
        assert init_events[0].event_type == "init"
        assert init_events[0].metadata["session_id"] == "sess-123"
        assert init_events[0].metadata["model"] == "openai/gpt-5"

        start_events = runner.parse_line(
            json.dumps(
                {
                    "type": "tool_start",
                    "call_id": "call-1",
                    "name": "bash",
                    "target": "pytest -q",
                }
            )
        )
        assert len(start_events) == 1
        assert start_events[0].event_type == "tool_use"
        assert start_events[0].tool_uses == 1
        assert start_events[0].metadata["tool"] == "bash"

        end_events = runner.parse_line(
            json.dumps(
                {
                    "type": "tool_end",
                    "call_id": "call-1",
                    "name": "bash",
                    "status": "ok",
                }
            )
        )
        assert len(end_events) == 1
        assert end_events[0].event_type == "activity"

        result_events = runner.parse_line(
            json.dumps(
                {
                    "type": "result",
                    "output": "Done.",
                    "final_output": "All tests pass.",
                    "exit_code": 0,
                    "model": "local/qwen3",
                    "served_model": "qwen3-coder-30b",
                    "resolved_provider": "kew-proxy",
                    "session_id": "sess-123",
                    "steps": 4,
                    "tool_calls": [],
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 350,
                        "cache_read_tokens": 800,
                        "cache_write_tokens": 100,
                    },
                }
            )
        )
        assert len(result_events) == 1
        ev = result_events[0]
        assert ev.event_type == "result"
        assert ev.message == "All tests pass."
        assert ev.input_tokens == 1200
        assert ev.output_tokens == 350
        assert ev.cache_read_tokens == 800
        assert ev.cache_creation_tokens == 100
        totals = ev.metadata[RUN_TOTALS_KEY]
        assert isinstance(totals, RunTotals)
        assert totals.cost_usd is None
        assert totals.input_tokens == 1200
        assert totals.output_tokens == 350
        assert totals.cache_read_tokens == 800
        assert totals.cache_creation_tokens == 100
        assert totals.model == "qwen3-coder-30b"

        err_events = runner.parse_line(
            json.dumps(
                {
                    "type": "result",
                    "output": "",
                    "final_output": "",
                    "exit_code": 1,
                    "error": "InsecureBaseUrl",
                    "usage": {"input_tokens": None, "output_tokens": None},
                }
            )
        )
        assert len(err_events) == 1
        assert err_events[0].event_type == "result"
        assert err_events[0].message == "InsecureBaseUrl"

    def test_redacts_secrets_in_plain_and_tool_lines(self) -> None:
        runner = get_runner("fx")
        secret = "sk-ant-api03-secretvalue1234567890"
        events = runner.parse_line(f"failed with key={secret}")
        assert len(events) == 1
        assert secret not in events[0].message


class TestFxWorkspacePreflight:
    """Untrusted checkout fx/MCP config surfaces are refused before launch."""

    def test_clean_workspace_passes(self, tmp_path: Path) -> None:
        (tmp_path / "README.md").write_text("hello\n")
        preflight_runner_workspace("fx", tmp_path)

    @pytest.mark.parametrize("rel_path", [".mcp.json", ".fx.json", ".fx/hooks.json"])
    def test_untrusted_project_config_is_refused(
        self, tmp_path: Path, rel_path: str
    ) -> None:
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}\n")
        with pytest.raises(ValueError, match="fx"):
            preflight_runner_workspace("fx", tmp_path)


class TestFxContainerImage:
    """docker/agent-fx.Dockerfile is Node-free, digest-pinned, and packaged in sync."""

    def test_fx_dockerfile_is_node_free_pinned_and_non_root(self) -> None:
        assert _FX_DOCKERFILE.exists()
        assert _FX_ENTRYPOINT.exists()
        fx_text = _FX_DOCKERFILE.read_text(encoding="utf-8")
        claude_text = _AGENT_DOCKERFILE.read_text(encoding="utf-8")

        fx_from = re.search(r"^FROM\s+(\S+)", fx_text, re.MULTILINE)
        claude_from = re.search(r"^FROM\s+(\S+)", claude_text, re.MULTILINE)
        assert fx_from is not None and claude_from is not None
        assert fx_from.group(1) == claude_from.group(1)

        assert "nodesource" not in fx_text.lower()
        assert "npm " not in fx_text.lower()
        assert "nodejs" not in fx_text.lower()
        assert "sha256sum --check" in fx_text
        assert "USER agent" in fx_text
        assert 'ENTRYPOINT ["/usr/local/bin/kew-fx-entrypoint"]' in fx_text
        assert "KEW_AGENT_START" in _FX_ENTRYPOINT.read_text(encoding="utf-8")

    def test_packaged_fx_inputs_match_repo_root_and_manifest(self) -> None:
        assert _PACKAGED_FX_DOCKERFILE.read_bytes() == _FX_DOCKERFILE.read_bytes()
        assert _PACKAGED_FX_ENTRYPOINT.read_bytes() == _FX_ENTRYPOINT.read_bytes()
        assert _PACKAGED_IMAGE_DOCKERFILES["fx"] == "agent-fx.Dockerfile"
        assert "docker/agent-fx.Dockerfile" in _AGENT_IMAGE_BUILD_INPUTS
        assert "docker/agent-fx-entrypoint.sh" in _AGENT_IMAGE_BUILD_INPUTS
        assert AGENT_IMAGE_PIN_TAG_RE.fullmatch("kew-agent-fx:docker-0123456789ab")
