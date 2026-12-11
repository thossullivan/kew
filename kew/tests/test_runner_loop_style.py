"""Each runner declares native loop style and transport capability."""

from kew.inference_transport import RunnerTransportCapability
from kew.runners.claude_code import ClaudeCodeRunner
from kew.runners.codex import CodexRunner
from kew.runners.custom import CustomRunner
from kew.runners.fx import FxRunner
from kew.runners.registry import KNOWN_RUNNER_NAMES, get_runner


def test_all_runners_declare_native_loop_style():
    assert ClaudeCodeRunner().loop_style == "native"
    assert CodexRunner().loop_style == "native"
    assert CustomRunner().loop_style == "native"
    assert FxRunner().loop_style == "native"


def test_registered_runners_publicly_declare_transport_capability():
    for name in KNOWN_RUNNER_NAMES:
        capability = get_runner(name).transport_capability
        if name == "claude-code":
            assert capability.incoming_api_formats == ("anthropic-messages",)
            assert capability.endpoint_override is True
            assert capability.model_override is True
        elif name == "codex":
            assert capability == RunnerTransportCapability(
                incoming_api_formats=("openai-responses",),
                endpoint_override=True,
                model_override=True,
            )
        elif name == "fx":
            assert capability == RunnerTransportCapability(
                incoming_api_formats=(
                    "chat-completions",
                    "anthropic-messages",
                    "openai-responses",
                ),
                endpoint_override=True,
                model_override=True,
            )
        else:
            assert capability == RunnerTransportCapability()
