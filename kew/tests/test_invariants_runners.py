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


def _feed_clean_terminal_event(name: str, runner: object) -> None:
    if name == "codex":
        runner.parse_line(  # type: ignore[attr-defined]
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            )
        )
    elif name == "fx":
        runner.parse_line(  # type: ignore[attr-defined]
            json.dumps(
                {
                    "type": "result",
                    "exit_code": 0,
                    "final_output": "ok",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            )
        )


@settings(max_examples=80, deadline=None)
@given(
    name=st.sampled_from(sorted(KNOWN_RUNNER_NAMES)),
    output=st.one_of(
        st.text(max_size=60),
        st.sampled_from(
            [
                "timeout while reading",
                "429 rate limit discussed in docs",
                "overloaded example",
                "connection reset test passed",
            ]
        ),
    ),
)
def test_every_runner_classifies_clean_zero_exit_as_success(
    name: str, output: str
) -> None:
    """Exit code 0 after a clean terminal stream never classifies as a failure."""
    runner = get_runner(name)
    cfg = _runner_config(name)
    _feed_clean_terminal_event(name, runner)
    classification = runner.classify_result(exit_code=0, last_output=output, config=cfg)
    assert classification.category == ""


def test_fx_runner_classifies_error_result_event_as_failure_even_on_zero_exit() -> None:
    """An fx JSONL result error forces failure classification even if exit_code == 0."""
    runner = get_runner("fx")
    cfg = _runner_config("fx")
    runner.parse_line(
        json.dumps(
            {
                "type": "result",
                "output": "",
                "final_output": "",
                "exit_code": 1,
                "error": "InsecureBaseUrl",
            }
        )
    )
    assert (
        runner.classify_result(exit_code=0, last_output="", config=cfg).category
        == "permanent"
    )


@settings(max_examples=50, deadline=None)
@given(
    nested=st.lists(
        st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8),
        min_size=1,
        max_size=3,
    ),
    forbidden=st.sampled_from([".MCP.json", ".FX.json", ".FX", ".mcp.json"]),
)
def test_fx_preflight_refuses_nested_and_casefolded_configs(
    nested: list[str], forbidden: str
) -> None:
    """Recursive casefolded fx preflight catches nested and APFS-folded configs."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target_dir = root.joinpath(*nested)
        target_dir.mkdir(parents=True, exist_ok=True)
        bad = target_dir / forbidden
        if forbidden.lower() == ".fx":
            bad.mkdir()
        else:
            bad.write_text("{}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="fx"):
            preflight_runner_workspace("fx", root)


def test_excluded_launch_environment_scrubs_every_runners_declared_credentials() -> (
    None
):
    """Excluded launch environments never leak any registered runner credential."""
    from kew.run_credentials import launch_environment

    env = {
        cred: f"secret-value-for-{cred.lower()}-0123456789"
        for name in sorted(KNOWN_RUNNER_NAMES)
        for cred in runner_required_credentials(name)
    }
    scrubbed = launch_environment(env, None, excluded=True)
    for cred in env:
        assert cred not in scrubbed


def test_publication_filter_holds_agent_config_files_for_review() -> None:
    """Agent config files (.mcp.json, .fx, .claude, .codex) require human review."""
    from kew.publication_filter import ManifestEntry, ReviewRequired, filter_manifest

    for path in (
        ".mcp.json",
        "packages/app/.MCP.json",
        ".fx.json",
        ".fx/settings.json",
        ".claude/settings.json",
        ".codex/config.toml",
    ):
        verdict = filter_manifest(
            [ManifestEntry(path=path, mode="100644", sha256="a" * 64)],
            deletions=(),
            existing_modes={},
            destination_paths=(),
        )
        with pytest.raises(ReviewRequired):
            verdict.approved()


def test_fx_base_url_validation_rejects_remote_http_and_userinfo() -> None:
    """FxAgentConfig enforces https:// or loopback http:// with no embedded creds."""
    assert FxAgentConfig(base_url="").base_url == ""
    assert FxAgentConfig(base_url="https://openrouter.ai/api/v1").base_url.startswith(
        "https://"
    )
    assert FxAgentConfig(base_url="http://127.0.0.1:4000/v1").base_url.startswith(
        "http://127.0.0.1"
    )
    assert FxAgentConfig(base_url="http://localhost:8000/v1").base_url.startswith(
        "http://localhost"
    )
    for bad in (
        "http://example.com/v1",
        "http://host.docker.internal:8000/v1",
        "https://user:pass@openrouter.ai/api/v1",
        "ftp://127.0.0.1/v1",
    ):
        with pytest.raises(ValueError, match="agent.fx.base_url"):
            FxAgentConfig(base_url=bad)


def test_fx_bounded_openrouter_route_keeps_and_binds_fx_api_key() -> None:
    """Direct openrouter/* routes on fx retain and bind KEW_FX_API_KEY."""
    from datetime import UTC, datetime

    from kew.credential_handoff import credential_route
    from kew.credential_issuer import BoundedRunKey
    from kew.inference_transport import resolve_inference_transport
    from kew.run_credentials import launch_environment

    runner = get_runner("fx")
    cfg = _runner_config("fx")
    transport = resolve_inference_transport(
        cfg, runner, "openrouter/anthropic/claude-haiku-4.5"
    )
    decision = credential_route(runner, transport)
    assert decision.bounded_key is True
    assert "KEW_FX_API_KEY" in decision.required_credential_names

    key = BoundedRunKey(
        secret="sk-or-v1-" + "a" * 40,
        key_hash="h" * 64,
        limit_usd=5.0,
        expires_at=datetime(2027, 1, 1, tzinfo=UTC),
    )
    env = launch_environment(
        {"KEW_FX_API_KEY": "static-operator-key-0123456789"},
        key,
        excluded=True,
        keep=decision.required_credential_names,
        contained=True,
    )
    assert env["KEW_FX_API_KEY"] == key.secret


def test_fx_preflight_refuses_short_unscannable_key_before_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short <16-char KEW_FX_API_KEY fails fast at sandbox preflight."""
    from kew.sandbox import (
        REFUSAL_CREDENTIAL_MISSING,
        SandboxRuntimeUnavailable,
        _require_scannable_runner_credentials,
    )

    monkeypatch.setenv("KEW_FX_API_KEY", "ollama")
    with pytest.raises(SandboxRuntimeUnavailable) as exc_info:
        _require_scannable_runner_credentials(
            "fx",
            ("KEW_FX_API_KEY",),
            None,
            runtime="docker",
            image="kew-agent-fx:docker-0123456789ab",
        )
    assert exc_info.value.reason == REFUSAL_CREDENTIAL_MISSING

    monkeypatch.setenv("KEW_FX_API_KEY", "local-proxy-placeholder-012345")
    _require_scannable_runner_credentials(
        "fx",
        ("KEW_FX_API_KEY",),
        None,
        runtime="docker",
        image="kew-agent-fx:docker-0123456789ab",
    )


def test_every_buildable_runner_resolves_a_packaged_image_by_default() -> None:
    from kew.config import SandboxConfig
    from kew.sandbox import (
        BUILDABLE_RUNNERS,
        SandboxImageUnmapped,
        resolve_runner_image,
    )

    default_cfg = SandboxConfig()
    for runner in BUILDABLE_RUNNERS:
        image = resolve_runner_image(default_cfg, runner)
        assert image
    assert resolve_runner_image(default_cfg, "fx").startswith("kew-agent-fx:docker-")
    with pytest.raises(SandboxImageUnmapped):
        resolve_runner_image(default_cfg, "opencode")


def test_orchestrator_folds_fx_run_totals_and_writes_derived_evidence(
    tmp_path: Path,
) -> None:
    import io
    import json

    from kew.orchestrator import _handle_stream_event, _record_derivation_totals
    from kew.runners.fx import FxRunner
    from kew.tracking import DispatchResult
    from kew.transcript_metrics import StreamDerivation

    runner = FxRunner()
    events = runner.parse_line(
        json.dumps(
            {
                "type": "result",
                "exit_code": 0,
                "model": "anthropic/claude-haiku-4.5",
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 340,
                    "cache_read_tokens": 500,
                    "cache_write_tokens": 100,
                },
            }
        )
    )
    assert len(events) == 1
    result = DispatchResult(exit_code=0, issue_num=1, log_file=tmp_path / "run.log")
    ef = io.StringIO()
    _handle_stream_event(
        events[0],
        result,
        ef,
        "anthropic/claude-haiku-4.5",
        None,
        runner_name="fx",
    )
    assert (result.input_tokens, result.output_tokens) == (1200, 340)
    assert (result.cache_read_tokens, result.cache_creation_tokens) == (500, 100)
    emitted = [json.loads(line) for line in ef.getvalue().splitlines() if line.strip()]
    assert any(
        e["type"] == "tokens" and e["input"] == 1200 and e["output"] == 340
        for e in emitted
    )

    derivation = StreamDerivation()
    _record_derivation_totals(derivation, result)
    totals = derivation.evidence().totals
    assert totals.input_tokens == 1200
    assert totals.output_tokens == 340
    assert totals.cache_read_tokens == 500
    assert totals.cache_creation_tokens == 100
    assert totals.from_result_event is True


def test_gated_popen_delivers_host_prompt_via_stdin_fd() -> None:
    import fcntl
    import os

    from kew import subprocess_utils
    from kew.orchestrator import _host_prompt_stdin_fd

    subprocess_utils._register_optional_tool("cat")
    payload = "Fix issue #42 without leaking prompt to argv\n"
    with _host_prompt_stdin_fd(payload, active=True) as stdin_fd:
        high_fd = fcntl.fcntl(stdin_fd, fcntl.F_DUPFD, 12)
        try:
            proc = subprocess_utils.popen(
                ["cat"],
                stdin=high_fd,
                start_new_session=True,
                gate=True,
            )
            subprocess_utils.release_spawn(proc, registered=True)
            stdout, _ = proc.communicate(timeout=10)
        finally:
            os.close(high_fd)
    assert proc.returncode == 0
    assert stdout == payload

    with _host_prompt_stdin_fd(payload, active=True) as denied_fd:
        denied = subprocess_utils.popen(
            ["cat"],
            stdin=denied_fd,
            start_new_session=True,
            gate=True,
        )
        subprocess_utils.release_spawn(denied, registered=False)
        denied_stdout, _ = denied.communicate(timeout=10)
    assert denied.returncode == 125
    assert denied_stdout == ""


def test_fx_openrouter_route_defaults_endpoint_strips_prefix_and_gates_provisioning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kew.config import DispatchConfig
    from kew.inference_transport import resolve_inference_transport
    from kew.runners.fx import OPENROUTER_BASE_URL, FxRunner
    from kew.sandbox import _runner_credential_available, build_run_argv

    runner = FxRunner()
    cfg = DispatchConfig()
    args = runner.container_args(
        config=cfg, model="openrouter/anthropic/claude-haiku-4.5"
    )
    assert args[args.index("--model") + 1] == "anthropic/claude-haiku-4.5"
    transport = resolve_inference_transport(
        cfg, runner, "openrouter/anthropic/claude-haiku-4.5"
    )
    argv = build_run_argv(
        runtime="docker",
        image="kew-agent-fx:docker-0123456789ab",
        checkout_dir=tmp_path,
        slug="issue-1",
        network="kew-allowlist",
        runner="fx",
        inference_transport=transport,
        command=args,
        fx_api_format="openai-responses",
    )
    assert f"KEW_FX_BASE_URL={OPENROUTER_BASE_URL}" in argv
    assert "KEW_FX_API_FORMAT=openai-responses" in argv

    from kew.dispatch_sandbox import _attempt_auth_path
    from kew.sandbox import _injected_credentials

    monkeypatch.delenv("KEW_FX_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "p" * 24)
    assert _injected_credentials(
        ("KEW_FX_API_KEY",), direct=True, model="openrouter/anthropic/claude-haiku-4.5"
    ) == ("KEW_FX_API_KEY",)
    assert _injected_credentials(("KEW_FX_API_KEY",), direct=True, model="gpt-5") == ()
    monkeypatch.setenv("KEW_FX_API_KEY", "k" * 24)
    assert _injected_credentials(("KEW_FX_API_KEY",), direct=False) == ()

    sw_transport = resolve_inference_transport(
        DispatchConfig.model_validate(
            {
                "inference_transport": {
                    "mode": "switchyard",
                    "switchyard": {
                        "endpoint": "http://127.0.0.1:4000",
                        "route": "switchyard/passthrough",
                        "expected_version": "0.3.0",
                    },
                }
            }
        ),
        runner,
        "local/qwen3",
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a" * 24)
    assert _attempt_auth_path("fx", sw_transport, None) == "transport:switchyard"
    assert (
        _attempt_auth_path("claude-code", sw_transport, None) == "env:ANTHROPIC_API_KEY"
    )
    monkeypatch.delenv("KEW_FX_API_KEY", raising=False)
    assert _runner_credential_available(
        ("KEW_FX_API_KEY",),
        None,
        direct=True,
        model="openrouter/anthropic/claude-haiku-4.5",
    )
    assert not _runner_credential_available(
        ("KEW_FX_API_KEY",), None, direct=True, model="gpt-5"
    )
    assert _runner_credential_available(
        ("KEW_FX_API_KEY",), None, direct=False, model="local/qwen3"
    )


def test_fx_sidecar_refuses_plain_http_non_loopback_endpoint(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from kew.config import DispatchConfig
    from kew.dispatch_sandbox import prepare_sidecar_worker
    from kew.inference_transport import ResolvedInferenceTransport

    transport = ResolvedInferenceTransport(
        mode="switchyard",
        requested_model="local/qwen3",
        model="switchyard/passthrough",
        config_sha256="a" * 64,
        endpoint="http://172.18.0.2:4000",
        route="switchyard/passthrough",
        sidecar=True,
        worker_credential_env_name="KEW_FX_API_KEY",
    )
    supervisor = SimpleNamespace(
        worker_environment=lambda _name: {},
        network_name="kew-sidecar",
        worker_name="kew-worker",
        owner="owner",
    )
    with pytest.raises(ValueError, match="plain-HTTP non-loopback"):
        prepare_sidecar_worker(
            DispatchConfig(),
            store=None,
            run_id="r-1",
            image_id="sha256:" + "0" * 64,
            runner="fx",
            checkout_dir=tmp_path,
            slug="issue-1",
            model="local/qwen3",
            inference_transport=transport,
            supervisor=supervisor,
        )
