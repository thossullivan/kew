"""Zero-mock Layer 2 Hypothesis invariants across all registered runners."""

from __future__ import annotations

import json
import string
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kew.config import AgentConfig, CustomAgentConfig, DispatchConfig, FxAgentConfig
from kew.credential_surface import issued_secret_redaction
from kew.publication_scan import output_scan_names
from kew.runners.capabilities import RUNNER_CAPABILITIES
from kew.runners.fx import FX_API_KEY_ENV, FX_PROXY_PROVIDER, build_fx_proxy_settings
from kew.runners.protocol import RUN_TOTALS_KEY, RunTotals
from kew.runners.registry import (
    KNOWN_RUNNER_NAMES,
    get_runner,
    preflight_runner_workspace,
    runner_required_credentials,
)

_ALNUM = string.ascii_letters + string.digits
_SAFE_CHARS = _ALNUM + "_-/:."
_WEIRD_NUMS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10_000, max_value=10_000_000),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=12),
)
_PATTERN_SECRETS = st.one_of(
    st.text(alphabet=_ALNUM, min_size=32, max_size=40).map(lambda s: f"sk-ant-{s}"),
    st.text(alphabet=_ALNUM, min_size=32, max_size=40).map(lambda s: f"sk-or-v1-{s}"),
)
_ISSUED_SECRETS = st.text(alphabet=_ALNUM, min_size=16, max_size=40).map(
    lambda s: f"kew_tok_{s}"
)
_FX_API_FORMATS = st.sampled_from(
    ["openai-chat-completions", "anthropic-messages", "openai-responses"]
)
_FX_BASE_URLS = st.sampled_from(
    [
        "http://127.0.0.1:4000/v1",
        "http://localhost:8000/v1",
        "https://openrouter.ai/api/v1",
        "https://api.openai.com/v1",
    ]
)
_FORBIDDEN_FX_ENTRIES = st.sampled_from([".mcp.json", ".fx.json", ".fx"])


def _runner_config(name: str) -> DispatchConfig:
    if name == "custom":
        return DispatchConfig(
            agent=AgentConfig(
                runner="custom",
                custom=CustomAgentConfig(command=["custom-agent", "run"]),
            )
        )
    if name == "fx":
        return DispatchConfig(
            agent=AgentConfig(
                runner="fx",
                fx=FxAgentConfig(base_url="http://127.0.0.1:4000/v1"),
            )
        )
    return DispatchConfig(agent=AgentConfig(runner=name))


def test_every_registered_runner_capabilities_and_credential_scan_invariants() -> None:
    """Every runner declares matching capabilities and pre-push credential coverage."""
    scanned = set(output_scan_names())
    assert set(RUNNER_CAPABILITIES) == set(KNOWN_RUNNER_NAMES)
    for name in sorted(KNOWN_RUNNER_NAMES):
        runner = get_runner(name)
        caps = RUNNER_CAPABILITIES[name]
        assert runner.name == name
        assert caps.runner == name
        assert runner.publication_style in {"agent", "host"}
        for cred_env in runner_required_credentials(name):
            assert cred_env in scanned, (
                f"runner {name!r} credential {cred_env!r} missing from output_scan"
            )
        cfg = _runner_config(name)
        c_args = runner.container_args(config=cfg, model="test-model")
        assert isinstance(c_args, list)
        if c_args:
            assert c_args[0] != name


@settings(max_examples=100, deadline=None)
@given(
    base_url=_FX_BASE_URLS,
    api_format=_FX_API_FORMATS,
    has_api_key=st.booleans(),
    secret=_PATTERN_SECRETS,
)
def test_fx_proxy_settings_schema_forbids_unknown_fields_and_secret_values(
    base_url: str,
    api_format: str,
    has_api_key: bool,
    secret: str,
) -> None:
    """Synthesized FX_HOME/settings.json matches fx schema without secret leaks."""
    doc = build_fx_proxy_settings(
        base_url=base_url,
        api_format=api_format,
        has_api_key=has_api_key,
    )
    assert set(doc) == {"providers"}
    proxy = doc["providers"][FX_PROXY_PROVIDER]
    assert set(proxy) == {"protocol", "base_url", "auth"}
    assert "models" not in proxy
    assert proxy["protocol"] == api_format
    assert proxy["base_url"] == base_url
    expected_auth = (
        {"type": "bearer", "env": FX_API_KEY_ENV} if has_api_key else {"type": "none"}
    )
    assert proxy["auth"] == expected_auth
    assert secret not in json.dumps(doc)


@settings(max_examples=120, deadline=None)
@given(
    etype=st.sampled_from(["turn_start", "tool_start", "tool_end", "result", "other"]),
    in_tok=_WEIRD_NUMS,
    out_tok=_WEIRD_NUMS,
    cache_read=_WEIRD_NUMS,
    cache_write=_WEIRD_NUMS,
    text=st.text(max_size=60),
    err=st.text(max_size=40),
    model=st.text(alphabet=_SAFE_CHARS, max_size=30),
)
def test_fx_parse_line_never_raises_and_coerces_non_negative_usage(
    etype: str,
    in_tok: object,
    out_tok: object,
    cache_read: object,
    cache_write: object,
    text: str,
    err: str,
    model: str,
) -> None:
    """Any fx --stream-events JSONL payload parses safely with non-negative totals."""
    runner = get_runner("fx")
    payload = {
        "type": etype,
        "name": "read_file",
        "target": text,
        "status": "completed",
        "error": err,
        "output": "",
        "final_output": text,
        "model": model,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
        },
    }
    raw = json.dumps(payload, allow_nan=True)
    events = runner.parse_line(raw)
    assert len(events) == 1
    ev = events[0]
    assert ev.input_tokens >= 0
    assert ev.output_tokens >= 0
    assert ev.cache_creation_tokens >= 0
    assert ev.cache_read_tokens >= 0
    totals = ev.metadata.get(RUN_TOTALS_KEY)
    if isinstance(totals, RunTotals):
        assert totals.cost_usd is None
        assert totals.input_tokens >= 0
        assert totals.output_tokens >= 0
        assert totals.cache_creation_tokens >= 0
        assert totals.cache_read_tokens >= 0
    if etype == "result" and not text and err:
        assert ev.message != ""


@settings(max_examples=100, deadline=None)
@given(
    pattern_secret=_PATTERN_SECRETS,
    issued_secret=_ISSUED_SECRETS,
    etype=st.sampled_from(["tool_start", "tool_end", "result", "plain"]),
    prefix=st.text(alphabet=_SAFE_CHARS, max_size=12),
)
def test_fx_parse_line_redacts_pattern_and_issued_secrets(
    pattern_secret: str,
    issued_secret: str,
    etype: str,
    prefix: str,
) -> None:
    """fx stream parsing redacts pattern-matched and run-issued secrets."""
    runner = get_runner("fx")
    body = f"{prefix} {pattern_secret} {issued_secret}".strip()
    if etype == "plain":
        raw = body
    elif etype == "tool_start":
        raw = json.dumps({"type": "tool_start", "name": "shell", "target": body})
    elif etype == "tool_end":
        raw = json.dumps(
            {"type": "tool_end", "name": "shell", "status": "failed", "error": body}
        )
    else:
        raw = json.dumps({"type": "result", "final_output": body, "exit_code": 0})
    with issued_secret_redaction(issued_secret):
        events = runner.parse_line(raw)
    assert len(events) == 1
    assert pattern_secret not in events[0].message
    assert issued_secret not in events[0].message


@settings(max_examples=40, deadline=None)
@given(
    forbidden=_FORBIDDEN_FX_ENTRIES,
    ordinary=st.lists(
        st.text(
            alphabet=string.ascii_lowercase + string.digits, min_size=1, max_size=10
        ).map(lambda s: f"{s}.py"),
        max_size=4,
        unique=True,
    ),
)
def test_fx_preflight_accepts_ordinary_trees_and_refuses_forbidden_configs(
    forbidden: str,
    ordinary: list[str],
) -> None:
    """Clean trees pass fx preflight; untrusted .mcp.json/.fx.json/.fx are refused."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ordinary:
            (root / name).write_text("x = 1\n", encoding="utf-8")
        preflight_runner_workspace("fx", root)

        bad = root / forbidden
        if forbidden == ".fx":
            bad.mkdir()
            (bad / "hooks.json").write_text("{}\n", encoding="utf-8")
        else:
            bad.write_text("{}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="fx"):
            preflight_runner_workspace("fx", root)
