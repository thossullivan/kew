"""Zero-mock Layer 2 Hypothesis invariants for custom runner and sandbox egress."""

from __future__ import annotations

import json
import math
import string

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kew.config import AgentConfig, CustomAgentConfig, DispatchConfig, SandboxConfig
from kew.credential_surface import issued_secret_redaction
from kew.runners.custom import CustomRunner
from kew.runners.protocol import RUN_TOTALS_KEY, RunTotals
from kew.sandbox import (
    REFUSAL_OPEN_EGRESS_UNACKNOWLEDGED,
    SandboxRuntimeUnavailable,
    require_open_egress_acknowledgement,
)

_RUNNER = CustomRunner()
_SAFE_CHARS = string.ascii_letters + string.digits + "_-/:."
_EVENT_TYPES = st.sampled_from(["init", "tool_use", "usage", "step", "result", "other"])
_WEIRD_NUMS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10_000, max_value=10_000_000),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=12),
)
_ALNUM = string.ascii_letters + string.digits
_PATTERN_SECRETS = st.one_of(
    st.text(alphabet=_ALNUM, min_size=24, max_size=40).map(lambda s: f"sk-ant-{s}"),
    st.text(alphabet=_ALNUM, min_size=24, max_size=40).map(lambda s: f"sk-or-v1-{s}"),
)
_ISSUED_SECRETS = st.text(alphabet=_ALNUM, min_size=16, max_size=40).map(
    lambda s: f"kew_tok_{s}"
)
_CRED_NAMES = st.lists(
    st.sampled_from(
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KEW_CUSTOM_API_KEY", "KEW_FX_API_KEY"]
    ),
    min_size=1,
    max_size=4,
    unique=True,
)


@settings(max_examples=120, deadline=None)
@given(
    etype=_EVENT_TYPES,
    cost=_WEIRD_NUMS,
    in_tok=_WEIRD_NUMS,
    out_tok=_WEIRD_NUMS,
    cache_create=_WEIRD_NUMS,
    cache_read=_WEIRD_NUMS,
    message=st.text(max_size=60),
)
def test_custom_runner_parse_line_never_raises_and_coerces_non_negative_numbers(
    etype: str,
    cost: object,
    in_tok: object,
    out_tok: object,
    cache_create: object,
    cache_read: object,
    message: str,
) -> None:
    """Any JSONL payload parses cleanly with finite non-negative tokens and cost."""
    payload = {
        "type": etype,
        "cost_usd": cost,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_creation_tokens": cache_create,
        "cache_read_tokens": cache_read,
        "message": message,
        "tool": "shell",
    }
    raw = json.dumps(payload, allow_nan=True)
    events = _RUNNER.parse_line(raw)
    assert len(events) == 1
    ev = events[0]
    assert ev.input_tokens >= 0
    assert ev.output_tokens >= 0
    assert ev.cache_creation_tokens >= 0
    assert ev.cache_read_tokens >= 0
    totals = ev.metadata.get(RUN_TOTALS_KEY)
    if isinstance(totals, RunTotals):
        assert totals.input_tokens >= 0
        assert totals.output_tokens >= 0
        assert totals.cache_creation_tokens >= 0
        assert totals.cache_read_tokens >= 0
        if totals.cost_usd is not None:
            assert math.isfinite(totals.cost_usd) and totals.cost_usd >= 0.0


@settings(max_examples=100, deadline=None)
@given(
    pattern_secret=_PATTERN_SECRETS,
    issued_secret=_ISSUED_SECRETS,
    etype=st.sampled_from(["tool_use", "result", "activity", "plain"]),
    prefix=st.text(alphabet=_SAFE_CHARS, max_size=16),
    suffix=st.text(alphabet=_SAFE_CHARS, max_size=16),
)
def test_custom_runner_parse_line_redacts_embedded_secrets(
    pattern_secret: str,
    issued_secret: str,
    etype: str,
    prefix: str,
    suffix: str,
) -> None:
    """Stream messages never leak pattern-matched or registered run credentials."""
    body = f"{prefix} {pattern_secret} {issued_secret} {suffix}".strip()
    if etype == "plain":
        raw = body
    else:
        raw = json.dumps({"type": etype, "tool": "bash", "message": body})
    with issued_secret_redaction(issued_secret):
        events = _RUNNER.parse_line(raw)
    assert len(events) == 1
    assert pattern_secret not in events[0].message
    assert issued_secret not in events[0].message


@settings(max_examples=100, deadline=None)
@given(
    cmd=st.lists(
        st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=16), min_size=0, max_size=3
    ),
    extra_args=st.lists(
        st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=16), min_size=0, max_size=3
    ),
    model=st.text(alphabet=_SAFE_CHARS, min_size=0, max_size=24),
    prompt=st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=40),
    prompt_mode=st.sampled_from(["stdin", "arg"]),
    base_url=st.one_of(
        st.just(""), st.just("http://127.0.0.1:4000/v1"), st.just("https://proxy.local")
    ),
)
def test_custom_runner_build_command_and_base_url_forwarding(
    cmd: list[str],
    extra_args: list[str],
    model: str,
    prompt: str,
    prompt_mode: str,
    base_url: str,
) -> None:
    """Validate command presence, preserve extra args, and forward base_url."""
    cfg = DispatchConfig(
        agent=AgentConfig(
            custom=CustomAgentConfig(
                command=cmd,
                extra_args=extra_args,
                prompt_mode=prompt_mode,  # type: ignore[arg-type]
                base_url=base_url,
            )
        )
    )
    env: dict[str, str] = {}
    if not cmd:
        with pytest.raises(ValueError, match="agent.custom.command"):
            _RUNNER.build_command(prompt=prompt, config=cfg, env=env, model=model)
        return
    built = _RUNNER.build_command(prompt=prompt, config=cfg, env=env, model=model)
    assert built[: len(cmd)] == cmd
    if base_url:
        assert env.get("OPENAI_BASE_URL") == base_url
    else:
        assert "OPENAI_BASE_URL" not in env
    if prompt_mode == "arg":
        assert built[-1] == prompt
    else:
        assert built[len(built) - len(extra_args) :] == extra_args


@settings(max_examples=100, deadline=None)
@given(
    network=st.sampled_from(
        ["open", "allowlist", "bridge", "container:sidecar-1", "custom-net"]
    ),
    driver=st.sampled_from(["bridge", "macvlan", "overlay"]),
    inspect_corrupt=st.booleans(),
    credentials=_CRED_NAMES,
    ack=st.booleans(),
)
def test_open_egress_gate_fails_closed_for_credentialed_non_internal_networks(
    network: str,
    driver: str,
    inspect_corrupt: bool,
    credentials: list[str],
    ack: bool,
) -> None:
    """Credentialed non-internal routes refuse unless explicitly acknowledged."""
    cfg = SandboxConfig(network=network, acknowledge_open_egress=ack)

    def _inspect(_name: str) -> str:
        if inspect_corrupt:
            return "not-json"
        return json.dumps([{"Driver": driver, "Internal": False}])

    if not ack:
        with pytest.raises(SandboxRuntimeUnavailable) as exc_info:
            require_open_egress_acknowledgement(
                cfg,
                runner="claude-code",
                runtime="docker",
                inspect=_inspect,
                credentials=credentials,
            )
        assert exc_info.value.reason == REFUSAL_OPEN_EGRESS_UNACKNOWLEDGED
    else:
        warning = require_open_egress_acknowledgement(
            cfg,
            runner="claude-code",
            runtime="docker",
            inspect=_inspect,
            credentials=credentials,
        )
        assert warning is not None
        assert "acknowledge_open_egress = true" in warning


@settings(max_examples=100, deadline=None)
@given(
    mode=st.sampled_from(
        ["none_net", "internal_true", "null_driver", "sidecar", "no_creds"]
    ),
    ack=st.booleans(),
    credentials=_CRED_NAMES,
)
def test_closed_or_credential_free_routes_never_raise_egress_refusal(
    mode: str,
    ack: bool,
    credentials: list[str],
) -> None:
    """Closed networks, sidecars, and credential-free runs never trigger refusal."""
    network = "none" if mode == "none_net" else "allowlist"
    cfg = SandboxConfig(network=network, acknowledge_open_egress=ack)
    creds: list[str] = [] if mode == "no_creds" else credentials

    def _inspect(_name: str) -> str:
        if mode == "internal_true":
            return json.dumps([{"Driver": "bridge", "Internal": True}])
        if mode == "null_driver":
            return json.dumps([{"Driver": "none", "Internal": False}])
        return json.dumps([{"Driver": "bridge", "Internal": False}])

    result = require_open_egress_acknowledgement(
        cfg,
        runner="claude-code",
        runtime="docker",
        sidecar=(mode == "sidecar"),
        inspect=_inspect,
        credentials=creds,
    )
    assert result is None


def test_custom_runner_route_resolution_and_classification() -> None:
    """Custom route resolves cleanly and classifies exits as permanent."""
    from kew.runners.registry import resolve_runner

    cfg = DispatchConfig(
        agent=AgentConfig(
            runner="custom",
            model="local/qwen-coder",
            custom=CustomAgentConfig(command=["my-harness", "run"]),
        )
    )
    route = resolve_runner(cfg)
    assert route.runner.name == "custom"
    assert route.model == "local/qwen-coder"
    assert route.runner.supports_resume() is False
    assert route.runner.containment_posture() is None
    assert (
        route.runner.classify_result(exit_code=0, last_output="", config=cfg).category
        == ""
    )
    assert (
        route.runner.classify_result(
            exit_code=1, last_output="boom", config=cfg
        ).category
        == "permanent"
    )
