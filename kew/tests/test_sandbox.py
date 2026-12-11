"""Tests for sandbox.py runtime detection and argv builder and
ContainerHandle launch/stream/kill."""

from __future__ import annotations

import dataclasses
import inspect
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kew.config import SandboxConfig
from kew.sandbox import (
    AGENT_MARKER_ENV,
    ALLOWLIST_NETWORK,
    CHECKOUT_QUOTA_BYTES,
    DEFAULT_IMAGE_RUNNER,
    MAX_LINE_BYTES,
    OOM_CAP_REASON_TEMPLATE,
    POSTURE_UNCONTAINABLE_FLOW,
    PROMPT_FILENAME,
    PROMPT_MOUNT_PATH,
    RESOURCE_CAP_EVENT,
    STARTUP_NONCE_ENV,
    STOCK_AGENT_IMAGE,
    TEST_WORKER_ENV_NAMES,
    TRANSCRIPT_BYTE_CAP,
    WALL_CLOCK_LIMIT_SECONDS,
    WORK_MOUNT_PATH,
    ContainedExecution,
    ContainedImageUnresolvedError,
    ContainerHandle,
    GlobalFirewallSnapshot,
    GlobalFirewallSource,
    KillStatus,
    OOMProbeResult,
    OOMProbeStatus,
    ResourceCapCode,
    ResourceCapObservation,
    SandboxImageUnmapped,
    SandboxRuntimeUnavailable,
    WorkerNetnsFilterError,
    attest_flow_posture,
    build_container_cleanup_argv,
    build_extract_argv,
    build_global_firewall_observer_argv,
    build_network_attachment_argv,
    build_network_cleanup_argv,
    build_per_run_network_argv,
    build_resource_inspect_argv,
    build_run_argv,
    build_worker_netns_filter_helper_argv,
    build_worker_netns_filter_install_argv,
    build_worker_netns_filter_readback_argv,
    capture_global_firewall_snapshot,
    check_runtime_memory_capacity,
    checkout_usage_bytes,
    detect_runtime,
    detect_runtime_cached,
    emit_resolved_posture,
    missing_image_message,
    oom_cap_reason,
    require_image_id,
    reset_runtime_cache,
    resolve_effective_sandbox,
    resolve_flow_containment,
    resolve_runner_image,
    resource_caps,
    resource_limit_args,
    run_container_with_cpu_cap_retry,
    runner_credential_env_vars,
    validate_worker_netns_filter_readback,
    worker_netns_filter_ruleset,
)
from kew.sandbox_caps import (
    HARD_MAX_CPUS,
    HARD_MAX_MEMORY,
    ResourceCaps,
    format_memory_size,
    parse_memory_size,
)
from kew.tracking import MAX_RESOURCE_CAP_OBSERVATIONS, DispatchResult
from kew.transcript_metrics import read_derived_evidence, write_container_evidence

# The claude-code container env allowlist, read from the runner's OWN
# declaration rather than a second copy of the list — these tests
# assert against exactly what a contained claude dispatch forwards.
CREDENTIAL_ENV_VARS = runner_credential_env_vars(DEFAULT_IMAGE_RUNNER)

# The image the runner-derived sandbox decision resolves for the default
# claude-code route.
SANDBOX_IMAGE = SandboxConfig().image
SANDBOX_RUNNER = DEFAULT_IMAGE_RUNNER

#: Test-pool sizes are -e assignments too, and never a credential.
_WORKER_POOL_PREFIXES = tuple(f"{name}=" for name in TEST_WORKER_ENV_NAMES)
#: How long a test waits for a thread step that must come. A late step still
#: passes and a missing one still fails; only a hang's cost depends on it.
_THREAD_SECONDS = 30.0


@pytest.fixture(autouse=True)
def _launch_image_resolves(monkeypatch):
    """Sandboxed-dispatch tests run with detect_runtime_cached forced to None
    (conftest), which the fail-closed image gate would refuse.
    Resolve to a stable fake ID by default; yields the ORIGINAL resolver so
    the gate tests can exercise the real refusal."""
    import kew.dispatch_sandbox as _ds

    original = _ds._resolve_launch_image_id
    monkeypatch.setattr(
        _ds, "_resolve_launch_image_id", lambda config, image, **_: "sha256:" + "f" * 64
    )
    yield original


@pytest.fixture()
def _checkout(tmp_path: Path) -> Path:
    return tmp_path / "checkout"


def _with_credential() -> object:
    """Context: env has an agent credential (posture tests that expect sandboxed)."""
    return patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"})


def _without_credential() -> object:
    """Context: env has NO agent credential (the CLI-authed-machine shape)."""
    return patch.dict(
        os.environ, {name: "" for name in CREDENTIAL_ENV_VARS}, clear=False
    )


def _valid_cidfile(tmp_path: Path, label: str = "container") -> Path:
    path = tmp_path / f"{label}.cid"
    path.write_text("a" * 64, encoding="utf-8")
    return path


class TestBuildRunArgv:
    @pytest.mark.parametrize("runtime", ["docker", "podman"])
    @pytest.mark.parametrize("operation", ["run", "create"])
    @pytest.mark.parametrize("credential_environment", [None, {}])
    def test_build_run_argv_blocks_runtime_proxy_injection(
        self, _checkout: Path, monkeypatch, runtime, operation, credential_environment
    ):
        names = (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
        )
        secret = "http://user:s3cret@proxy.invalid:3128"
        for name in names:
            monkeypatch.setenv(name, secret)
        argv = build_run_argv(
            runtime=runtime,
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="1933",
            network="open",
            runner="claude-code",
            operation=operation,
            credential_environment=credential_environment,
        )
        proxy_args = [
            argv[i + 1]
            for i, arg in enumerate(argv)
            if arg == "-e" and argv[i + 1].split("=", 1)[0] in names
        ]
        assert proxy_args == [f"{name}=" for name in names]
        assert secret not in " ".join(argv)

    def test_build_run_argv_uses_container_init(self, _checkout: Path):
        argv = _agent_argv(_checkout)
        assert "--init" in argv

    def test_build_run_argv_has_hardening(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="42",
            network="open",
            runner="claude-code",
        )
        _assert_contains_all(
            argv,
            "--rm",
            "--name",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--tmpfs",
            "--pids-limit",
            "-w",
            "/work",
        )
        assert f"kew-{42}" in argv
        # The /tmp tmpfs is still there, now carrying its size cap.
        assert any(a == "/tmp" or a.startswith("/tmp:") for a in argv)

    def test_build_run_argv_mounts_only_checkout(self, _checkout: Path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: _checkout / "operator-home")
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="7",
            network="open",
            runner="claude-code",
        )
        # Only mount is checkout_dir:/work
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        assert mounts == [f"{_checkout}:/work"]

        home = Path.home()
        cidfile = argv[argv.index("--cidfile") + 1]
        for arg in argv:
            assert ".claude" not in arg
            assert "dispatch.db" not in arg
            # The host identity file can live under HOME; it is never mounted.
            assert str(home) not in arg or arg in (f"{_checkout}:/work", cidfile)

    def test_build_run_argv_anchors_relative_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # The review clone arrives as a RELATIVE path
        # (`.worktrees/review/pr-N`). The argv must carry the absolute path
        # regardless of where it is built.
        monkeypatch.chdir(tmp_path)
        relative = Path(".worktrees") / "review" / "pr-1652"
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=relative,
            slug="1652",
            network="open",
            runner="claude-code",
        )
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        assert mounts == [f"{(tmp_path / relative).absolute()}:/work"]
        assert mounts[0].startswith("/")

    def test_build_extract_argv_anchors_both_relative_mounts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # The extraction container mounts the checkout AND an artifact dir
        # derived from logging.dir ("./logs/dispatch"), both of which arrive
        # relative. Every -v source must be absolute.
        monkeypatch.chdir(tmp_path)
        checkout = Path(".worktrees") / "review" / "pr-1652"
        artifact = Path("logs") / "dispatch" / "extract-1652"
        argv = build_extract_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=checkout,
            artifact_dir=artifact,
            slug="1652",
            base_sha="a" * 40,
            uid=501,
            gid=20,
        )
        sources = [argv[i + 1].split(":")[0] for i, a in enumerate(argv) if a == "-v"]
        assert sources == [
            str((tmp_path / checkout).absolute()),
            str((tmp_path / artifact).absolute()),
        ]
        assert all(s.startswith("/") for s in sources)

    def test_build_run_argv_no_github_token(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="99",
            network="open",
            runner="claude-code",
        )
        env_args = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]

        for env in env_args:
            assert "GH_TOKEN" not in env
            assert "GITHUB_TOKEN" not in env
            assert "sk-ant-" not in env

        # Key name is forwarded (value inherited from caller's env)
        assert "ANTHROPIC_API_KEY" in env_args

    def test_build_run_argv_forwards_all_credentials_by_name(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="3",
            network="open",
            runner="claude-code",
        )
        env_args = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        # The guard marker and empty proxy assignments carry no credentials.
        marker = f"{AGENT_MARKER_ENV}={WORK_MOUNT_PATH}"
        assert env_args.count(marker) == 1
        creds = [
            env
            for env in env_args
            if env != marker
            and not env.endswith("=")
            and not env.startswith("KEW_AGENT_START_NONCE=")
            and not env.startswith(_WORKER_POOL_PREFIXES)
        ]
        # Both credential paths forwarded by NAME only: API key AND the
        # `claude setup-token` OAuth token (subscription auth).
        assert set(creds) == set(CREDENTIAL_ENV_VARS)
        assert all("=" not in env for env in creds)  # never name=value

    def test_build_run_argv_mounts_writable_agent_home(self, _checkout: Path):
        # The agent HOME must be an ephemeral tmpfs pinned to the image's
        # agent user, and --read-only must STAY.
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="8",
            network="open",
            runner="claude-code",
        )
        tmpfs_args = [argv[i + 1] for i, a in enumerate(argv) if a == "--tmpfs"]
        home_mounts = [t for t in tmpfs_args if t.startswith("/home/agent")]
        assert len(home_mounts) == 1
        _assert_contains_all(home_mounts[0], "uid=1001", "gid=1001", "mode=0700")
        # The HOME tmpfs must be exec so agents can run tooling they
        # install into HOME (uv-managed binaries, npm globals) instead of
        # littering the bind-mounted /work.
        assert "exec" in home_mounts[0].split(":", 1)[1].split(",")
        assert "--read-only" in argv  # containment posture unchanged

    def test_tmp_tmpfs_stays_noexec(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="8",
            network="open",
            runner="claude-code",
        )
        tmpfs_args = [argv[i + 1] for i, a in enumerate(argv) if a == "--tmpfs"]
        tmp_mounts = [t for t in tmpfs_args if t == "/tmp" or t.startswith("/tmp:")]
        assert len(tmp_mounts) == 1
        # /tmp gained a size cap and nothing else: `exec` stays off it,
        # so only the agent HOME opts out of Docker's default noexec.
        options = tmp_mounts[0].split(":", 1)[1].split(",")
        assert "exec" not in options, "/tmp tmpfs must keep default (noexec)"
        assert [o for o in options if o.startswith("size=")], (
            "/tmp tmpfs must be sized — a tmpfs is host RAM"
        )

    def test_build_run_argv_uses_slug_for_container_name(self, _checkout: Path):
        # A non-numeric (Linear) work-item id reaches the container name as its
        # branch-safe slug (lowercased, docker-name charset) — never the raw id.
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="sfd-12",
            network="open",
            runner="claude-code",
        )
        name = argv[argv.index("--name") + 1]
        assert name == "kew-sfd-12"

    def test_build_run_argv_requests_a_unique_container_id_file(self, _checkout: Path):
        first = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="42",
            network="open",
            runner="claude-code",
        )
        second = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="42",
            network="open",
            runner="claude-code",
        )
        first_cidfile = first[first.index("--cidfile") + 1]
        second_cidfile = second[second.index("--cidfile") + 1]
        assert first_cidfile != second_cidfile
        assert Path(first_cidfile).name.startswith("kew-42-")
        assert not Path(first_cidfile).exists()

    def test_build_run_argv_network_open_omits_network_flag(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="1",
            network="open",
            runner="claude-code",
        )
        # "open" is not a valid Docker network name; translate to default
        # bridge by omitting --network entirely.
        assert "--network" not in argv
        assert "open" not in argv

    def test_build_run_argv_network_allowlist_uses_kew_allowlist(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="2",
            network="allowlist",
            runner="claude-code",
        )
        # "allowlist" maps to the pre-configured kew-allowlist Docker network;
        # Docker refuses to start the container if that network does not exist
        # (fail closed — no silent fallback to open egress).
        assert "--network" in argv
        idx = argv.index("--network")
        assert argv[idx + 1] == ALLOWLIST_NETWORK
        assert "open" not in argv

    def test_build_run_argv_network_custom_passes_through(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="3",
            network="my-custom-net",
            runner="claude-code",
        )
        assert "--network" in argv
        idx = argv.index("--network")
        assert argv[idx + 1] == "my-custom-net"


class TestDetectRuntime:
    def test_detect_runtime_missing_returns_none(self):
        config = SandboxConfig(runtime="docker")
        with patch("kew.sandbox.shutil.which", return_value=None):
            result = detect_runtime(config)
        assert result is None

    def test_detect_runtime_present_returns_path(self):
        config = SandboxConfig(runtime="docker")
        with patch("kew.sandbox.shutil.which", return_value="/usr/local/bin/docker"):
            result = detect_runtime(config)
        assert result == "/usr/local/bin/docker"


class TestSandboxConfigTriState:
    def test_default_enabled_is_auto(self):
        assert SandboxConfig().enabled == "auto"

    def test_bool_true_back_compat(self):
        assert SandboxConfig(enabled=True).enabled is True

    def test_bool_false_back_compat(self):
        assert SandboxConfig(enabled=False).enabled is False

    def test_string_auto_parses(self):
        assert SandboxConfig(enabled="auto").enabled == "auto"

    def test_invalid_string_rejected(self):
        with pytest.raises(ValueError):
            SandboxConfig(enabled="maybe")


class TestSandboxNetworkDefault:
    def test_default_network_is_allowlist(self):
        assert SandboxConfig().network == "allowlist"

    def test_open_opt_out_is_accepted(self):
        cfg = SandboxConfig(network="open")
        assert cfg.network == "open"

    def test_custom_network_name_is_accepted(self):
        cfg = SandboxConfig(network="kew-allowlist")
        assert cfg.network == "kew-allowlist"


class TestResolveEffectiveSandboxNetwork:
    def setup_method(self) -> None:
        reset_runtime_cache()

    def teardown_method(self) -> None:
        reset_runtime_cache()

    def test_allowlist_default_with_runtime_is_sandboxed(self):
        # Default network="allowlist": posture is "sandboxed" when runtime present.
        config = SandboxConfig()
        assert config.network == "allowlist"
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _with_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is True
        assert decision.posture == "sandboxed"

    def test_open_opt_out_with_runtime_is_sandboxed(self):
        # Explicit network="open" opt-out: posture is still "sandboxed".
        config = SandboxConfig(network="open")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _with_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is True
        assert decision.posture == "sandboxed"


class TestDetectRuntimeCached:
    def setup_method(self) -> None:
        reset_runtime_cache()

    def teardown_method(self) -> None:
        reset_runtime_cache()

    def test_probes_once_per_process(self):
        config = SandboxConfig(runtime="docker")
        with patch(
            "kew.sandbox.shutil.which", return_value="/usr/bin/docker"
        ) as mock_which:
            first = detect_runtime_cached(config)
            second = detect_runtime_cached(config)
        assert first == second == "/usr/bin/docker"
        mock_which.assert_called_once()  # cached — one probe, not per issue

    def test_reset_clears_cache(self):
        config = SandboxConfig(runtime="docker")
        with patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"):
            detect_runtime_cached(config)
        reset_runtime_cache()
        with patch("kew.sandbox.shutil.which", return_value=None) as mock_which:
            assert detect_runtime_cached(config) is None
        mock_which.assert_called_once()


class TestResolveEffectiveSandbox:
    def setup_method(self) -> None:
        reset_runtime_cache()

    def teardown_method(self) -> None:
        reset_runtime_cache()

    def test_auto_with_runtime_is_sandboxed(self):
        config = SandboxConfig(enabled="auto", runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _with_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is True
        assert decision.posture == "sandboxed"
        # Bare runtime name, never the shutil.which() path: argv[0] must pass
        # the subprocess allowlist, which matches names only.
        assert decision.runtime == "docker"
        assert "/" not in decision.runtime
        assert decision.notice is not None
        assert "on" in decision.notice.lower()

    def test_auto_labels_orbstack_runtime(self):
        config = SandboxConfig(enabled="auto", runtime="docker")
        orb = "/Users/x/.orbstack/bin/docker"
        with patch("kew.sandbox.shutil.which", return_value=orb), _with_credential():
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.notice is not None
        assert "orbstack" in decision.notice.lower()

    def test_auto_without_runtime_refuses_instead_of_downgrading(self):
        """`auto` no longer means "run on the host if you must"."""
        config = SandboxConfig(enabled="auto", runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value=None),
            pytest.raises(SandboxRuntimeUnavailable) as exc,
        ):
            resolve_effective_sandbox(config, runner="claude-code")
        # Both ways forward are named: contain it, or say you are not.
        assert "docker" in str(exc.value).lower()
        assert "dangerously_skip_containment" in str(exc.value)

    def test_auto_without_runtime_runs_uncontained_when_explicitly_chosen(self):
        """The escape hatch exists — it just has to be asked for by name."""
        config = SandboxConfig(
            enabled="auto", runtime="docker", dangerously_skip_containment=True
        )
        with patch("kew.sandbox.shutil.which", return_value=None):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is False
        assert decision.posture == "uncontained"
        assert decision.runtime is None
        assert decision.notice is not None
        # A banner, not a one-line notice.
        assert "DANGEROUS" in decision.notice
        assert "no container boundary" in decision.notice

    def test_true_without_runtime_refuses(self):
        config = SandboxConfig(enabled=True, runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value=None),
            pytest.raises(SandboxRuntimeUnavailable),
        ):
            resolve_effective_sandbox(config, runner="claude-code")

    def test_true_with_runtime_is_sandboxed(self):
        config = SandboxConfig(enabled=True, runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _with_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is True
        assert decision.posture == "sandboxed"

    def test_false_alone_is_no_longer_enough_to_skip_containment(self):
        """`enabled = false` is uncontained execution and must say so."""
        config = SandboxConfig(enabled=False, runtime="docker")
        with pytest.raises(SandboxRuntimeUnavailable) as exc:
            resolve_effective_sandbox(config, runner="claude-code")
        assert "dangerously_skip_containment" in str(exc.value)

    def test_false_with_the_flag_is_uncontained_and_never_probes(self):
        config = SandboxConfig(
            enabled=False, runtime="docker", dangerously_skip_containment=True
        )
        with patch(
            "kew.sandbox.shutil.which", return_value="/usr/bin/docker"
        ) as mock_which:
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is False
        assert decision.posture == "uncontained"
        assert "DANGEROUS" in (decision.notice or "")
        mock_which.assert_not_called()  # opting out must not even probe

    # ── auth provisioning: runtime present, no env credential ─────

    def test_auto_with_runtime_but_no_credential_refuses(self):
        """A container that can't authenticate is not a reason to leave the box."""
        config = SandboxConfig(enabled="auto", runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _without_credential(),
            pytest.raises(SandboxRuntimeUnavailable) as exc,
        ):
            resolve_effective_sandbox(config, runner="claude-code")
        # The refusal must still name BOTH provisioning paths (key + token):
        # the fix for this is to authenticate, not to skip containment.
        assert "ANTHROPIC_API_KEY" in str(exc.value)
        assert "CLAUDE_CODE_OAUTH_TOKEN" in str(exc.value)
        assert "setup-token" in str(exc.value)

    def test_missing_credential_uncontained_only_when_chosen(self):
        config = SandboxConfig(
            enabled="auto", runtime="docker", dangerously_skip_containment=True
        )
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _without_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.posture == "uncontained"
        assert "DANGEROUS" in (decision.notice or "")

    def test_credential_refusal_never_echoes_a_credential_value(self):
        # No credential VALUE may reach a message — names only.
        config = SandboxConfig(enabled=True, runtime="docker")
        env = {name: "" for name in CREDENTIAL_ENV_VARS}
        env["OPENROUTER_API_KEY"] = "sk-or-supersecret"
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            patch.dict(os.environ, env),
            pytest.raises(SandboxRuntimeUnavailable) as excinfo,
        ):
            resolve_effective_sandbox(config, runner="claude-code")
        assert "supersecret" not in str(excinfo.value)

    def test_oauth_token_alone_counts_as_credential(self):
        # `claude setup-token` subscription auth — no API key needed.
        config = SandboxConfig(enabled="auto", runtime="docker")
        env = {name: "" for name in CREDENTIAL_ENV_VARS}
        env["CLAUDE_CODE_OAUTH_TOKEN"] = "tok-test"
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            patch.dict(os.environ, env),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is True
        assert decision.posture == "sandboxed"

    def test_true_with_runtime_but_no_credential_refuses(self):
        config = SandboxConfig(enabled=True, runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _without_credential(),
            pytest.raises(SandboxRuntimeUnavailable, match="credential"),
        ):
            resolve_effective_sandbox(config, runner="claude-code")

    def test_no_path_reaches_host_execution_without_the_flag(self):
        """The load-bearing invariant: one flag gates every uncontained outcome."""
        cases = {
            "no runtime": (None, False),
            "runtime, no credential": ("/usr/bin/docker", True),
        }
        for label, (which, drop_credential) in cases.items():
            config = SandboxConfig(enabled="auto", runtime="docker")
            ctx = _without_credential() if drop_credential else nullcontext()
            with (
                patch("kew.sandbox.shutil.which", return_value=which),
                ctx,
                pytest.raises(SandboxRuntimeUnavailable) as exc,
            ):
                resolve_effective_sandbox(config, runner="claude-code")
            assert "dangerously_skip_containment" in str(exc.value), (
                f"{label}: refusal does not name the only supported way to run "
                "uncontained, so an operator hitting it has no way forward"
            )

        # enabled=false short-circuits before any probe, hence its own case.
        with pytest.raises(SandboxRuntimeUnavailable) as exc:
            resolve_effective_sandbox(
                SandboxConfig(enabled=False), runner="claude-code"
            )
        assert "dangerously_skip_containment" in str(exc.value)


class TestRunnerAwareImageResolution:
    """The runner axis of the sandbox decision.

    The runner now picks the image, and an unmapped runner never falls back to
    the claude one.
    """

    def teardown_method(self) -> None:
        reset_runtime_cache()

    _OPENCODE_IMAGE = "ghcr.io/thossullivan/kew-agent-opencode:latest"

    def test_codex_declares_native_containment_without_a_container_image(self):
        """A live runtime must not make the official Codex route undispatchable."""
        config = SandboxConfig(enabled="auto", runtime="docker")
        with patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"):
            decision = resolve_effective_sandbox(config, runner="codex")

        assert decision.sandboxed is False
        assert decision.posture == "native"
        assert decision.runtime is None
        assert decision.image is None

    @pytest.mark.parametrize("detected", [None, "/usr/bin/docker"])
    def test_codex_native_containment_satisfies_fail_closed_on_the_docker_lane(
        self, detected
    ):
        """`enabled = true` + a runner that contains itself = no runtime needed.

        Asserted as the OUTCOME on both hosts rather than as "detection is never
        called".
        """
        config = SandboxConfig(enabled=True, runtime="docker")
        with patch("kew.sandbox.shutil.which", return_value=detected):
            decision = resolve_effective_sandbox(config, runner="codex")

        assert decision.posture == "native"
        assert (decision.sandboxed, decision.runtime, decision.image) == (
            False,
            None,
            None,
        )

    def test_enabled_false_does_not_un_contain_a_natively_contained_runner(self):
        """`enabled = false` turns off KEW's container, not codex's own."""
        decision = resolve_effective_sandbox(
            SandboxConfig(enabled=False), runner="codex"
        )

        assert decision.posture == "native"
        assert decision.notice is None  # nothing dangerous happened

    @staticmethod
    def _provider_on_the_gateway(monkeypatch, provider: str) -> None:
        """Answer `provider get` for ``provider``; refuse anything else."""
        import json
        import subprocess

        from kew import subprocess_utils

        def run(cmd, **kwargs):
            payload = json.dumps(
                {
                    "name": provider,
                    "profile": "anthropic",
                    "credentials": ["ANTHROPIC_API_KEY"],
                }
            )
            return subprocess.CompletedProcess(cmd, 0, payload, "")

        monkeypatch.setattr(subprocess_utils, "run", run)

    def test_claude_code_still_uses_the_legacy_image_field(self):
        # Back-compat: every committed config sets `image`, not `images`.
        config = SandboxConfig(enabled=True, runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _with_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.sandboxed is True
        assert decision.image == config.image

    def test_images_entry_wins_over_the_legacy_image_field(self):
        pinned = "ghcr.io/thossullivan/kew-agent:v9"
        config = SandboxConfig(
            enabled=True, runtime="docker", images={"claude-code": pinned}
        )
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _with_credential(),
        ):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.image == pinned

    def test_declared_runner_credentials_are_all_actually_injected(self):
        # Drift guard on the resolution/injection seam: whatever a
        # runner declares — and therefore whatever the preflight gates on — is
        # EXACTLY what build_run_argv forwards.
        from kew.runners.registry import KNOWN_RUNNER_NAMES

        for runner in sorted(KNOWN_RUNNER_NAMES):
            declared = runner_credential_env_vars(runner)
            argv = build_run_argv(
                runtime="docker",
                image="example:latest",
                checkout_dir=Path("/tmp/checkout"),  # nosec B108 - argv only
                slug="42",
                network="allowlist",
                runner=runner,
            )
            injected = [
                argv[i + 1]
                for i, a in enumerate(argv)
                if a == "-e"
                and not argv[i + 1].startswith(
                    (f"{AGENT_MARKER_ENV}=", "KEW_AGENT_START_NONCE=")
                )
                and not argv[i + 1].startswith(_WORKER_POOL_PREFIXES)
                and not argv[i + 1].endswith("=")
            ]
            assert injected == list(declared), (
                f"{runner} declares {declared} but build_run_argv injects {injected}"
            )

    def test_unknown_runner_gets_no_credentials_injected(self):
        # Fail closed on the injection side too: an unregistered runner name
        # must never inherit another runner's allowlist.
        assert runner_credential_env_vars("not-a-runner") == ()
        argv = build_run_argv(
            runtime="docker",
            image="example:latest",
            checkout_dir=Path("/tmp/checkout"),  # nosec B108 - argv only
            slug="42",
            network="allowlist",
            runner="not-a-runner",
        )
        # Only the guard marker and the ten empty proxy assignments remain.
        injected = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        assert [
            arg
            for arg in injected
            if not arg.startswith(("KEW_AGENT_START_NONCE=", *_WORKER_POOL_PREFIXES))
        ] == [
            f"{AGENT_MARKER_ENV}={WORK_MOUNT_PATH}",
            "HTTP_PROXY=",
            "HTTPS_PROXY=",
            "NO_PROXY=",
            "http_proxy=",
            "https_proxy=",
            "no_proxy=",
            "FTP_PROXY=",
            "ALL_PROXY=",
            "ftp_proxy=",
            "all_proxy=",
        ]

    def test_build_run_argv_sets_guard_marker_for_every_runner(self):
        # The security guard keys its agent-only rules on AGENT_ASSIGNED_WORKTREE.
        # The host child env is never inherited by a container, so build_run_argv
        # must set it as the container path of the mount for every runner, known or not.
        from kew.runners.registry import KNOWN_RUNNER_NAMES

        for runner in sorted(KNOWN_RUNNER_NAMES) + ["not-a-runner"]:
            argv = build_run_argv(
                runtime="docker",
                image="example:latest",
                checkout_dir=Path("/tmp/checkout"),  # nosec B108 - argv only
                slug="42",
                network="allowlist",
                runner=runner,
            )
            env_args = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
            assert env_args.count(f"{AGENT_MARKER_ENV}={WORK_MOUNT_PATH}") == 1, runner
            # The marker names the mount the container actually gets.
            mount = argv[argv.index("-v") + 1]
            assert mount.endswith(f":{WORK_MOUNT_PATH}")

    def test_claude_runner_still_gates_on_claude_credentials(self):
        config = SandboxConfig(enabled=True, runtime="docker")
        with (
            patch("kew.sandbox.shutil.which", return_value="/usr/bin/docker"),
            _without_credential(),
            pytest.raises(SandboxRuntimeUnavailable, match="credential"),
        ):
            resolve_effective_sandbox(config, runner="claude-code")

    def test_uncontained_decision_carries_no_image(self):
        config = SandboxConfig(
            enabled="auto", runtime="docker", dangerously_skip_containment=True
        )
        with patch("kew.sandbox.shutil.which", return_value=None):
            decision = resolve_effective_sandbox(config, runner="claude-code")
        assert decision.posture == "uncontained"
        assert decision.image is None

    def test_unmapped_image_is_a_runtime_unavailable_for_old_handlers(self):
        # Callers fail closed on SandboxRuntimeUnavailable; the image failure
        # must ride that same handling rather than escaping as a new type.
        assert issubclass(SandboxImageUnmapped, SandboxRuntimeUnavailable)

    def test_blanked_out_legacy_image_leaves_claude_code_unmapped(self):
        # `image = ""` is not "use the default" — there is nothing to launch,
        # so say so instead of building an argv with an empty image ref.
        config = SandboxConfig(image="")
        with pytest.raises(SandboxImageUnmapped, match=r"images\.claude-code"):
            resolve_runner_image(config, DEFAULT_IMAGE_RUNNER)


def test_uncontained_posture_names_the_complete_host_environment() -> None:
    """Host exposure is not limited to the container credential allowlist."""
    from kew.sandbox import posture_record_fields

    environment = {
        "PATH": "/usr/bin",
        "UNDECLARED_CREDENTIAL": "credential-value",
        "KEW_ACTOR": "orchestrator-only",
    }
    with patch.dict(os.environ, environment, clear=True):
        fields = posture_record_fields(
            runner="claude-code",
            posture="uncontained",
            egress_verification="unavailable",
        )

    assert fields["credential_names"] == ["PATH", "UNDECLARED_CREDENTIAL"]


def _completion_inspection(argv: list[str], code: int) -> str:
    return json.dumps(
        {
            "Name": "/" + argv[argv.index("--name") + 1],
            "State": {"Status": "exited", "ExitCode": code},
        }
    )


class TestSynchronousContainerLaunch:
    @pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
    def test_every_exit_cleans_the_cidfile(self, tmp_path: Path, outcome: str) -> None:
        argv = _extract_argv(tmp_path, tmp_path / "artifact")
        cidfile = Path(argv[argv.index("--cidfile") + 1])

        def launch(cmd, *args, **kwargs):
            if cmd[1] in ("rm", "ps"):
                # Normal and timeout cleanup both confirm removal.
                assert ("-f" in cmd) is (outcome == "timeout")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "inspect":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    _completion_inspection(argv, 0 if outcome == "success" else 42),
                    "",
                )
            cidfile.write_text("a" * 64, encoding="utf-8")
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(argv, 300)
            return subprocess.CompletedProcess(
                argv,
                0 if outcome == "success" else 42,
                "",
                "",
            )

        with patch("kew.sandbox.subprocess_utils.run", side_effect=launch) as run:
            if outcome == "timeout":
                with pytest.raises(subprocess.TimeoutExpired):
                    run_container_with_cpu_cap_retry(argv, timeout=300)
            else:
                result = run_container_with_cpu_cap_retry(argv, timeout=300)
                assert result.returncode == (0 if outcome == "success" else 42)

        assert not cidfile.exists()
        assert run.call_count == (2 if outcome == "timeout" else 3)

    _CPU_CAP_REJECTION = (
        "docker: Error response from daemon: Range of CPUs is from "
        "0.01 to 2.00, as there are only 2 CPUs available.\n"
    )

    def test_timeout_removes_the_container_before_the_cidfile(
        self, tmp_path: Path
    ) -> None:
        # Killing the docker client leaves the container running under its cap
        # and holding the name; the retry helper must remove it, and must do so
        # while the cidfile still records that it was created.
        argv = _extract_argv(tmp_path, tmp_path / "artifact")
        cidfile = Path(argv[argv.index("--cidfile") + 1])
        removals: list[tuple[list[str], bool]] = []

        def launch(cmd, *args, **kwargs):
            if cmd[1:3] == ["rm", "-f"]:
                removals.append((cmd, cidfile.exists()))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            cidfile.write_text("a" * 64, encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, 300)

        with (
            patch("kew.sandbox.subprocess_utils.run", side_effect=launch),
            pytest.raises(subprocess.TimeoutExpired),
        ):
            run_container_with_cpu_cap_retry(argv, timeout=300)

        assert removals == [(["docker", "rm", "-f", "a" * 64], True)]
        assert not cidfile.exists()

    def test_unconfirmed_removal_keeps_the_cidfile_and_says_so(
        self, tmp_path: Path, capsys
    ) -> None:
        # rm -f fails AND the daemon still lists the ID: the container may
        # be running under its cap, so its cidfile stays as the only handle.
        from kew.sandbox import ContainerCleanupFailed

        argv = _extract_argv(tmp_path, tmp_path / "artifact")
        cidfile = Path(argv[argv.index("--cidfile") + 1])
        name = argv[argv.index("--name") + 1]

        def launch(cmd, *args, **kwargs):
            if cmd[1:3] == ["rm", "-f"]:
                return subprocess.CompletedProcess(cmd, 1, "", "daemon unavailable")
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "abc123\n", "")
            cidfile.write_text("a" * 64, encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, 300)

        with (
            patch("kew.sandbox.subprocess_utils.run", side_effect=launch),
            pytest.raises(ContainerCleanupFailed),
        ):
            run_container_with_cpu_cap_retry(argv, timeout=300)

        assert cidfile.exists()
        assert name in capsys.readouterr().err

    def test_failed_removal_of_an_already_absent_container_is_clean(
        self, tmp_path: Path
    ) -> None:
        # rm -f returns 1 ("no such container") but the daemon lists nothing:
        # that is a stable absence, and the cidfile can go.
        argv = _extract_argv(tmp_path, tmp_path / "artifact")
        cidfile = Path(argv[argv.index("--cidfile") + 1])

        def launch(cmd, *args, **kwargs):
            if cmd[1:3] == ["rm", "-f"]:
                return subprocess.CompletedProcess(cmd, 1, "", "No such container")
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            cidfile.write_text("a" * 64, encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, 300)

        with (
            patch("kew.sandbox.subprocess_utils.run", side_effect=launch),
            pytest.raises(subprocess.TimeoutExpired),
        ):
            run_container_with_cpu_cap_retry(argv, timeout=300)

        assert not cidfile.exists()


class TestContainerHandle:
    _CPU_CAP_REJECTION = (
        "docker: Error response from daemon: Range of CPUs is from "
        "0.01 to 2.00, as there are only 2 CPUs available.\n"
    )

    # Every test in this class launches against a fixed, minimal environment
    # instead of the host's, so the printed call can only ever contain the four
    # values below.
    # OPENROUTER_API_KEY is one of them on purpose: the assertions that the
    # inference credential is stripped from the launch environment are only
    # meaningful when the launcher had one to strip.
    _FIXTURE_ENV = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/kew-test-home",
        "LANG": "C.UTF-8",
        "OPENROUTER_API_KEY": "fixture-inference-credential",
    }

    @pytest.fixture(autouse=True)
    def _fixed_launch_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Launch against fixture values, never the operator's environment."""
        monkeypatch.setattr(os, "environ", dict(self._FIXTURE_ENV))

    @staticmethod
    def _launch_proc(lines: list[str], exit_code: int) -> MagicMock:
        proc = MagicMock(spec=subprocess.Popen)
        proc.stdout = _FakeStdout(lines)
        proc.returncode = exit_code
        proc.poll.return_value = exit_code
        proc.wait.return_value = exit_code
        return proc

    @staticmethod
    def _cpu_cap_rejection(maximum: int) -> str:
        return (
            "docker: Error response from daemon: Range of CPUs is from "
            f"0.01 to {maximum}.00, as there are only {maximum} CPUs available.\n"
        )

    def test_a_handle_without_a_retry_launcher_yields_the_refusal(self, tmp_path):
        # The orchestrator's contained path retries on its own, from the refusal it
        # reads in the stream. In place, not held back to the end of the attempt: the
        # refusal keeps its position ahead of any line the client prints after it.
        rejected = self._launch_proc([self._CPU_CAP_REJECTION, "after\n"], 125)
        handle = ContainerHandle(rejected, "kew-42", launch_argv=_agent_argv(tmp_path))
        assert list(handle) == [self._CPU_CAP_REJECTION, "after\n"]

    def test_container_kill_resolves_an_absolute_runtime_through_the_allowlist(
        self, monkeypatch
    ):
        # detect_runtime() returns a which()-resolved ABSOLUTE path and the
        # allowlist resolves by tool NAME. Pinned through the REAL resolver
        # rather than a bare mock.
        from kew import subprocess_utils

        monkeypatch.setattr(
            subprocess_utils, "TOOL_PATHS", {"docker": "/opt/bin/docker"}
        )
        handle = ContainerHandle(
            MagicMock(),
            "kew-abs",
            runtime="/usr/local/bin/docker",
            container_id=RECORDED_ID,
        )
        with patch("kew.subprocess_utils.subprocess.run") as real_run:
            handle.kill()
        argv = real_run.call_args.args[0]
        assert argv == ["/opt/bin/docker", "kill", RECORDED_ID]

    def test_a_breach_on_a_handle_that_can_never_record_an_id_stops_reaping(
        self, tmp_path, monkeypatch
    ):
        """No cidfile and no id: no kill can ever be sent, so the reaper stops
        at once instead of polling a client that never exits."""
        from support.fake_docker import LaunchDocker

        from kew import subprocess_utils

        fake = LaunchDocker(tmp_path / "runtime")
        monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "docker", str(fake.path))
        proc = MagicMock()
        proc.poll.return_value = None
        handle = ContainerHandle(proc, "kew-unrecorded", watchdog_interval_seconds=0.01)
        before = set(threading.enumerate())

        def started() -> list[threading.Thread]:
            return [
                t for t in threading.enumerate() if t not in before and t.is_alive()
            ]

        try:
            handle._breach(
                ResourceCapObservation(
                    ResourceCapCode.CHECKOUT_BYTES, "checkout exceeded 1 bytes"
                )
            )
            # The reaper must end: a late end passes, one that never comes fails.
            deadline = time.monotonic() + 30.0
            while started() and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            assert started() == []
            polls = proc.poll.call_count
            threading.Event().wait(0.1)
            assert proc.poll.call_count == polls
            assert fake.calls("kill") == []
            assert not handle.kill_accepted
        finally:
            # A reaper still running must not outlive the test.
            proc.poll.return_value = 0

    # Real wall clock. Serial phase: see tests/conftest.py.

    def test_concurrent_breaches_latch_the_cause_whose_kill_was_accepted(self):
        proc = MagicMock()
        proc.poll.return_value = None
        handle = ContainerHandle(
            proc,
            "kew-competing",
            watchdog_interval_seconds=0.2,
        )
        checkout = ResourceCapObservation(
            ResourceCapCode.CHECKOUT_ENTRIES,
            "checkout exceeded the entry quota",
        )
        free_space = ResourceCapObservation(
            ResourceCapCode.HOST_FREE_SPACE,
            "host free space fell below the floor",
        )
        first_kill_started = threading.Event()
        accepted_bit_set = threading.Event()
        first_breach_finished = threading.Event()
        call_lock = threading.Lock()
        call_count = 0

        def competing_kill() -> KillStatus:
            nonlocal call_count
            with call_lock:
                call_count += 1
                current_call = call_count
            if current_call == 1:
                first_kill_started.set()
                assert accepted_bit_set.wait(timeout=_THREAD_SECONDS)
                return KillStatus.REFUSED
            handle._killed = True
            accepted_bit_set.set()
            assert first_breach_finished.wait(timeout=_THREAD_SECONDS)
            return KillStatus.ACCEPTED

        def first_breach() -> None:
            handle._breach(checkout)
            first_breach_finished.set()

        first = threading.Thread(target=first_breach)
        second = threading.Thread(target=handle._breach, args=(free_space,))
        with patch.object(handle, "kill", side_effect=competing_kill):
            first.start()
            assert first_kill_started.wait(timeout=_THREAD_SECONDS)
            second.start()
            first.join(timeout=_THREAD_SECONDS)
            second.join(timeout=_THREAD_SECONDS)
            proc.poll.return_value = 0
            if handle._reaper_thread is not None:
                handle._reaper_thread.join(timeout=_THREAD_SECONDS)

        assert not first.is_alive()
        assert not second.is_alive()
        assert call_count == 2
        assert handle.resource_cap_code is ResourceCapCode.HOST_FREE_SPACE
        assert handle.resource_cap_reason == (
            "kew-competing: host free space fell below the floor"
        )

    def test_enforcement_owners_keep_their_own_deadlines(self, tmp_path: Path):
        from kew.sandbox import finalize_container_hard_stop

        clock = {"now": 0.0}
        handle = ContainerHandle(MagicMock(), "kew-owners", now=lambda: clock["now"])
        handle._guard(wall_clock_seconds=120)
        clock["now"] = 50.0
        handle._guard(wall_clock_seconds=60)
        clock["now"] = 61.0
        result = DispatchResult(
            exit_code=137,
            issue_num=1767,
            log_file=tmp_path / "owners.log",
        )

        with patch.object(handle, "note_oom_kill", return_value=None):
            finalize_container_hard_stop(
                handle,
                result,
                returncode=137,
                timeout_seconds=60,
            )

        assert result.hard_stop == "hard_kill"
        assert result.enforced_duration_seconds == 11.0
        assert result.enforced_timeout_seconds == 60

        clock["now"] = 0.0
        single = ContainerHandle(
            MagicMock(),
            "kew-single-owner",
            now=lambda: clock["now"],
        )
        single._guard(wall_clock_seconds=60)
        clock["now"] = 61.0
        single_result = DispatchResult(
            exit_code=137,
            issue_num=1767,
            log_file=tmp_path / "single-owner.log",
        )
        with patch.object(single, "note_oom_kill", return_value=None):
            finalize_container_hard_stop(
                single,
                single_result,
                returncode=137,
                timeout_seconds=60,
            )

        assert single_result.enforced_duration_seconds == 61.0
        assert single_result.enforced_timeout_seconds == 60
        assert single_result.hard_stop == "wall_clock"

    # Real wall clock. Serial phase: see tests/conftest.py.
    @pytest.mark.serial
    def test_thread_watchdog_re_breaches_until_killed(self):
        proc = MagicMock()
        proc.poll.return_value = None
        handle = ContainerHandle(proc, "kew-repeat", watchdog_interval_seconds=0.001)
        guard = MagicMock()
        guard.timed_breach.return_value = "checkout exceeded 1 bytes"
        calls = 0

        def breach(reason: str) -> None:
            nonlocal calls
            calls += 1
            if calls == 3:
                handle._killed = True

        with (
            patch.object(handle, "_guard", return_value=guard),
            patch.object(handle, "_breach", side_effect=breach) as breached,
        ):
            handle.start_watchdog()
            assert handle._watchdog_thread is not None
            handle._watchdog_thread.join(timeout=_THREAD_SECONDS)
        assert breached.call_count == 3

    def test_container_nonzero_exit_propagated(self):
        fake_proc = MagicMock()
        fake_proc.wait.return_value = 2
        handle = ContainerHandle(fake_proc, "kew-99")

        assert handle.wait() == 2

    # ── OOM classification ────────────────────────────────────────
    # `--rm` has removed the container before `docker inspect` could read
    # State.OOMKilled, so the daemon's event stream is the only surviving
    # witness.

    @staticmethod
    def _assert_unusable_cidfile(cidfile, capsys, state) -> None:
        handle = ContainerHandle(MagicMock(), "kew-fallback", cidfile=cidfile)
        stale_same_name = MagicMock(
            returncode=0,
            stdout="container oom stale (name=kew-fallback)\n",
        )

        with patch("kew.subprocess_utils.run", return_value=stale_same_name) as run:
            probe = handle.note_oom_kill()
        assert probe.status is OOMProbeStatus.UNAVAILABLE
        assert state in probe.diagnostic
        assert handle.resource_cap_reason is None
        run.assert_not_called()
        warning = capsys.readouterr().err
        assert "OOM attribution unavailable" in warning
        assert state in warning

    def test_missing_cidfile_makes_oom_attribution_unavailable(self, tmp_path, capsys):
        self._assert_unusable_cidfile(tmp_path / "missing.cid", capsys, "missing")

    def test_empty_cidfile_makes_oom_attribution_unavailable(self, tmp_path, capsys):
        cidfile = tmp_path / "empty.cid"
        cidfile.write_text("", encoding="utf-8")

        self._assert_unusable_cidfile(cidfile, capsys, "empty")

    def test_invalid_cidfile_makes_oom_attribution_unavailable(self, tmp_path, capsys):
        cidfile = tmp_path / "invalid.cid"
        cidfile.write_text("not-a-container-id", encoding="utf-8")

        self._assert_unusable_cidfile(cidfile, capsys, "invalid")

    def test_unreadable_cidfile_makes_oom_attribution_unavailable(
        self, tmp_path, capsys
    ):
        cidfile = tmp_path / "unreadable.cid"
        cidfile.mkdir()

        self._assert_unusable_cidfile(cidfile, capsys, "unreadable")

    def test_observation_bound_keeps_first_and_latest_and_marks_sidecar(self, tmp_path):
        from kew.sandbox import finalize_container_hard_stop

        handle = ContainerHandle(MagicMock(), "kew-bounded")
        first = ResourceCapObservation(
            ResourceCapCode.HOST_FREE_SPACE,
            "host free space first",
        )
        handle._record_observation(first)
        for free_bytes in range(MAX_RESOURCE_CAP_OBSERVATIONS + 3):
            handle._record_observation(
                ResourceCapObservation(
                    ResourceCapCode.HOST_FREE_SPACE,
                    f"host free space {free_bytes} bytes",
                )
            )
        latest = ResourceCapObservation(ResourceCapCode.OOM, "latest OOM")
        handle._record_observation(latest)

        assert len(handle.resource_cap_observations) == MAX_RESOURCE_CAP_OBSERVATIONS
        assert handle.resource_cap_observations[0] == first
        assert handle.resource_cap_observations[-1] == latest
        assert handle.resource_cap_observations_truncated is True

        log_file = tmp_path / "bounded.log"
        result = DispatchResult(exit_code=0, issue_num=1, log_file=log_file)
        finalize_container_hard_stop(
            handle,
            result,
            returncode=0,
            timeout_seconds=60,
        )
        write_container_evidence(
            log_file,
            oom_probe_status=None,
            oom_probe_diagnostic=None,
            resource_cap_observations=result.resource_cap_observations,
            resource_cap_observations_truncated=(
                result.resource_cap_observations_truncated
            ),
        )
        evidence = read_derived_evidence(log_file)
        assert result.resource_cap_observations_truncated is True
        assert evidence is not None
        assert evidence.resource_cap_observations_truncated is True
        assert evidence.resource_cap_observations[-1][0] == ResourceCapCode.OOM.value

    def test_concurrent_observation_recording_stays_bounded_and_marks_truncation(
        self,
    ):
        class CoordinatedLengthList(list[ResourceCapObservation]):
            def __init__(
                self,
                values: list[ResourceCapObservation],
            ) -> None:
                super().__init__(values)
                self._calls = 0
                self._calls_lock = threading.Lock()
                self._second_call_started = threading.Event()

            def __len__(self) -> int:
                size = super().__len__()
                with self._calls_lock:
                    self._calls += 1
                    current_call = self._calls
                if current_call == 1:
                    self._second_call_started.wait(timeout=0.05)
                elif current_call == 2:
                    self._second_call_started.set()
                return size

        proc = MagicMock()
        proc.poll.return_value = None
        handle = ContainerHandle(
            proc,
            "kew-concurrent-bound",
            watchdog_interval_seconds=0.2,
        )
        retained = [
            ResourceCapObservation(
                ResourceCapCode.CHECKOUT_ENTRIES,
                f"checkout entry observation {index}",
            )
            for index in range(MAX_RESOURCE_CAP_OBSERVATIONS - 1)
        ]
        handle._resource_cap_observations = CoordinatedLengthList(
            retained,
        )
        observations = (
            ResourceCapObservation(
                ResourceCapCode.CHECKOUT_ENTRIES,
                "checkout entry observation final",
            ),
            ResourceCapObservation(
                ResourceCapCode.HOST_FREE_SPACE,
                "host free space observation final",
            ),
        )
        threads = [
            threading.Thread(target=handle._breach, args=(observation,))
            for observation in observations
        ]

        with patch.object(handle, "kill", return_value=KillStatus.REFUSED):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=_THREAD_SECONDS)
            proc.poll.return_value = 0
            if handle._reaper_thread is not None:
                handle._reaper_thread.join(timeout=_THREAD_SECONDS)

        assert all(not thread.is_alive() for thread in threads)
        assert len(handle.resource_cap_observations) == MAX_RESOURCE_CAP_OBSERVATIONS
        assert handle.resource_cap_observations_truncated is True

    def test_observation_truncation_marker_reaches_breaker_audit(self, tmp_path):
        from kew.config import DispatchConfig
        from kew.dispatch_sandbox import _emit_sandbox_hard_stop

        result = DispatchResult(
            exit_code=137,
            issue_num=1767,
            log_file=tmp_path / "audit.log",
            hard_stop="resource_cap",
            resource_cap_observations_truncated=True,
        )
        with patch("kew.dispatch_sandbox.emit") as emit:
            _emit_sandbox_hard_stop(
                None,
                DispatchConfig(),
                result,
                run_id="audit-truncation",
                issue_num=1767,
                item_id="item-1767",
                model="test-model",
            )

        payload = emit.call_args.kwargs["payload"]
        assert payload["resource_cap_observations_truncated"] is True


# ── Layer 2: build_run_argv prompt-handoff (command + entrypoint) ─────────────


class TestImageSupplyChain:
    """The image kew launches is the one this checkout built."""

    def test_default_image_names_no_registry(self):
        from kew.sandbox import agent_image_inputs_digest, packaged_agent_image_context

        # The default names the installed input bytes.
        image = SandboxConfig().image
        digest = agent_image_inputs_digest(packaged_agent_image_context())[:12]
        assert image == f"kew-agent:docker-{digest}"
        # No registry host and no repository path — the two shapes that would
        # send the runtime to a network it should never reach for this image.
        assert "/" not in image
        assert "." not in image.split(":")[0]

    def test_launch_argv_refuses_to_pull(self, _checkout: Path):
        # Without --pull=never an absent local image sends the runtime to
        # docker.io/library/kew-agent — a repository kew does not own and
        # anyone may register.
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="42",
            network="open",
            runner="claude-code",
        )
        assert "--pull=never" in argv
        # Before the image, or the runtime reads it as the container command.
        assert argv.index("--pull=never") < argv.index("kew-agent:latest")

    def test_extract_argv_refuses_to_pull_too(self, tmp_path: Path):
        # The extraction container runs the SAME unqualified tag on the same
        # host. A second launcher that pulls reopens what the first one closed.
        argv = _extract_argv(tmp_path / "checkout", tmp_path / "artifact")
        assert "--pull=never" in argv
        assert argv.index("--pull=never") < argv.index("kew-agent:latest")

    def test_no_runtime_refusal_names_the_runtime_not_the_image(self):
        with pytest.raises(ContainedImageUnresolvedError) as exc:
            require_image_id(
                None, "kew-agent:latest", runner="claude-code", refusal="refused"
            )
        message = str(exc.value)
        assert "no container runtime is available" in message
        assert "docker build" not in message

    def test_a_custom_claude_image_is_not_told_to_build_the_stock_one(self):
        # An operator's hardened or internal claude image is still runner
        # "claude-code", but kew does not know how it is produced.
        message = missing_image_message(
            "registry.internal/hardened-claude:2026-08", runner="claude-code"
        )
        assert "registry.internal/hardened-claude:2026-08" in message
        # The instruction must be CONDITIONAL, and the destructive reading must
        # be called out in as many words.
        assert "depends on where it came from" in message
        assert "Do NOT run" in message
        assert "--tag registry.internal/hardened-claude:2026-08" in message

    def test_the_stock_image_still_gets_the_build_command(self):
        message = missing_image_message(STOCK_AGENT_IMAGE, runner="claude-code")
        assert "kew sandbox build --runner claude-code" in message

    def test_the_legacy_stock_tag_is_told_the_build_produces_the_pin(self):
        # `kew sandbox build` produces the digest pin, so an operator whose
        # config still names the legacy tag must be told to move the config
        # (or to build the legacy tag explicitly), not just to run the build.
        from kew.sandbox import (
            _expected_packaged_image_pin,
            packaged_agent_image_context,
        )

        context = packaged_agent_image_context()
        pin = _expected_packaged_image_pin(context, "claude-code")
        message = missing_image_message(STOCK_AGENT_IMAGE, runner="claude-code")
        assert pin in message
        assert "[sandbox] image" in message
        legacy_build = (
            f"kew sandbox build --runner claude-code --tag {STOCK_AGENT_IMAGE}"
        )
        assert f"{legacy_build} --unpinned" in message

    def test_the_current_pin_gets_the_plain_build_command(self):
        from kew.sandbox import (
            _expected_packaged_image_pin,
            packaged_agent_image_context,
        )

        context = packaged_agent_image_context()
        pin = _expected_packaged_image_pin(context, "claude-code")
        message = missing_image_message(pin, runner="claude-code")
        assert "kew sandbox build --runner claude-code." in message
        assert "--unpinned" not in message

    def test_a_custom_tag_suggestion_is_a_command_the_builder_accepts(self):
        from kew.sandbox import (
            _validate_packaged_image_tag,
            packaged_agent_image_context,
        )

        image = "registry.internal/operator:2026-09"
        message = missing_image_message(image, runner="claude-code")
        suggested = f"kew sandbox build --runner claude-code --tag {image} --unpinned"
        assert suggested in message
        # The suggested command must pass the builder's own validation.
        assert (
            _validate_packaged_image_tag(
                packaged_agent_image_context(), "claude-code", image, unpinned=True
            )
            is False
        )


class TestBuildEnvironment:
    def test_build_runs_under_a_scrubbed_environment(self, monkeypatch):
        from kew.sandbox import build_agent_image

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-review-secret-value")
        monkeypatch.setenv("GH_TOKEN", "ghp_secret_token_value")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        monkeypatch.setenv("DOCKER_AUTH_CONFIG", "{}")
        built = subprocess.CompletedProcess([], 0, "", "")
        with patch("kew.sandbox.subprocess_utils.run", return_value=built) as run:
            build_agent_image("docker", "kew-agent:docker-000000000000", unpinned=True)

        env = run.call_args.kwargs["env"]
        assert "ANTHROPIC_API_KEY" not in env
        assert "GH_TOKEN" not in env
        assert "DOCKER_AUTH_CONFIG" not in env
        assert env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
        assert env["PATH"] == os.environ["PATH"]

    def test_build_failure_tail_redacts_credential_values(self, monkeypatch):
        from kew.sandbox import _build_failure_message

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-review-secret-value")
        built = subprocess.CompletedProcess(
            [],
            1,
            "step 1: export ANTHROPIC_API_KEY=sk-review-secret-value\n",
            "error: sk-review-secret-value rejected\n",
        )
        message = _build_failure_message("kew-agent:test", built)
        assert "sk-review-secret-value" not in message
        assert "<ANTHROPIC_API_KEY redacted>" in message
        assert "rc=1" in message

    def test_non_credential_values_are_left_alone(self, monkeypatch):
        from kew.sandbox import redact_credentials

        monkeypatch.setenv("TERM", "xterm-256color")
        text = "xterm-256color abc"
        assert redact_credentials(text) == text

    def test_a_six_character_token_is_redacted(self, monkeypatch):
        from kew.sandbox import redact_credentials

        monkeypatch.setenv("API_TOKEN", "s3cr3t")
        assert redact_credentials("got s3cr3t back") == "got <API_TOKEN redacted> back"

    def test_base64_forms_of_a_credential_are_redacted(self, monkeypatch):
        import base64

        from kew.sandbox import redact_credentials

        secret = "sk-review-secret-value"
        monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
        encoded = base64.b64encode(secret.encode()).decode()
        urlsafe = base64.urlsafe_b64encode(secret.encode()).decode()
        text = f"header: Basic {encoded} url: {urlsafe}"
        redacted = redact_credentials(text)
        assert encoded not in redacted
        assert urlsafe not in redacted
        assert "<ANTHROPIC_API_KEY redacted>" in redacted

    def test_proxy_password_is_stripped_from_the_build_env_and_redacted(
        self, monkeypatch
    ):
        from kew.sandbox import _build_env, redact_credentials

        monkeypatch.setenv("HTTPS_PROXY", "http://corp:hunter22@proxy.internal:3128")
        env = _build_env()
        assert env["HTTPS_PROXY"] == ""
        text = "proxy said http://corp:hunter22@proxy.internal:3128 refused"
        assert "hunter22" not in redact_credentials(text)
        assert "<HTTPS_PROXY redacted>" in redact_credentials(text)

    def test_a_proxy_without_userinfo_passes_through_unchanged(self, monkeypatch):
        from kew.sandbox import _build_env

        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
        assert _build_env("inherit")["HTTPS_PROXY"] == "http://proxy.internal:3128"

    @pytest.mark.parametrize(
        ("secret", "printed"),
        [
            ("hunter22", "aHVudGVyMjI"),  # unpadded base64
            ("s3cr3t", "733363723374"),  # lowercase hex
            ("s3cr3t", "733363723374".upper()),  # uppercase hex
            ("p%40ssw0rd", "p@ssw0rd"),  # percent-decoded
        ],
    )
    def test_encoded_forms_of_a_credential_are_redacted(
        self, monkeypatch, secret, printed
    ):
        from kew.sandbox import redact_credentials

        monkeypatch.setenv("API_TOKEN", secret)
        assert printed not in redact_credentials(f"saw {printed} in output")

    def test_standard_and_urlsafe_base64_differ_and_both_redact(self, monkeypatch):
        import base64

        from kew.sandbox import redact_credentials

        secret = "sk-review-secret-value>>??"  # yields + and / in standard base64
        monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
        standard = base64.b64encode(secret.encode()).decode()
        urlsafe = base64.urlsafe_b64encode(secret.encode()).decode()
        assert standard != urlsafe
        redacted = redact_credentials(f"{standard} {urlsafe}")
        assert standard not in redacted
        assert urlsafe not in redacted

    @staticmethod
    def _build_args(cmd: list[str]) -> dict[str, str]:
        pairs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--build-arg"]
        return dict(pair.split("=", 1) for pair in pairs)

    def test_config_proxies_reach_the_build_only_without_credentials(
        self, monkeypatch, tmp_path
    ):
        """config.json proxies become RUN-step build args by themselves."""
        import json

        from kew.sandbox import build_agent_image

        operator = tmp_path / "docker-config"
        operator.mkdir()
        (operator / "config.json").write_text(
            json.dumps(
                {
                    "auths": {"registry.internal": {"auth": "dXNlcjpwYXNz"}},
                    "proxies": {
                        "default": {
                            "httpsProxy": "http://corp:hunter22@proxy.internal:3128",
                            "noProxy": "localhost",
                        }
                    },
                    "currentContext": "orbstack",
                }
            )
        )
        monkeypatch.setenv("DOCKER_CONFIG", str(operator))
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        monkeypatch.delenv("https_proxy", raising=False)
        seen: dict[str, object] = {}

        def capture(cmd, *args, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs["env"]
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("kew.sandbox.subprocess_utils.run", side_effect=capture):
            build_agent_image("docker", "kew-agent:docker-000000000000", unpinned=True)

        assert seen["env"]["DOCKER_CONFIG"] == str(operator)
        build_args = self._build_args(seen["cmd"])
        assert build_args["HTTPS_PROXY"] == ""
        assert build_args["NO_PROXY"] == ""
        assert build_args["HTTP_PROXY"] == ""
        assert "hunter22" not in " ".join(seen["cmd"])

    def test_environment_proxies_win_over_config_proxies(self, monkeypatch, tmp_path):
        import json

        from kew.sandbox import build_agent_image

        operator = tmp_path / "docker-config"
        operator.mkdir()
        (operator / "config.json").write_text(
            json.dumps({"proxies": {"default": {"httpsProxy": "http://cfg:3128"}}})
        )
        monkeypatch.setenv("DOCKER_CONFIG", str(operator))
        monkeypatch.setenv("HTTPS_PROXY", "http://u:p@env.proxy:3128")
        seen: dict[str, list[str]] = {}

        def capture(cmd, *args, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("kew.sandbox.subprocess_utils.run", side_effect=capture):
            build_agent_image("docker", "kew-agent:docker-000000000000", unpinned=True)

        assert self._build_args(seen["cmd"])["HTTPS_PROXY"] == ""

    def test_every_proxy_argument_is_pinned_even_without_a_config(
        self, monkeypatch, tmp_path
    ):
        from kew.sandbox import build_agent_image

        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "absent"))
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.lower(), raising=False)
        seen: dict[str, list[str]] = {}

        def capture(cmd, *args, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("kew.sandbox.subprocess_utils.run", side_effect=capture):
            build_agent_image("docker", "kew-agent:docker-000000000000", unpinned=True)

        build_args = self._build_args(seen["cmd"])
        upper = {"HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY"}
        assert set(build_args) == upper | {name.lower() for name in upper}
        assert all(value == "" for value in build_args.values())

    def test_both_spellings_carry_the_same_sanitized_value(self, monkeypatch, tmp_path):
        from kew.sandbox import build_agent_image

        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "absent"))
        monkeypatch.setenv("https_proxy", "http://u:p@lower.proxy:3128")
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        seen: dict[str, list[str]] = {}

        def capture(cmd, *args, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("kew.sandbox.subprocess_utils.run", side_effect=capture):
            build_agent_image("docker", "kew-agent:docker-000000000000", unpinned=True)

        build_args = self._build_args(seen["cmd"])
        assert build_args["HTTPS_PROXY"] == ""
        assert build_args["https_proxy"] == ""

    def test_ipv6_proxy_keeps_its_brackets_without_userinfo(self):
        from kew.sandbox import _strip_proxy_userinfo

        stripped = _strip_proxy_userinfo("http://u:p@[2001:db8::10]:3128")
        assert stripped == "http://[2001:db8::10]:3128"

    @pytest.mark.parametrize(
        ("value", "stripped", "password"),
        [
            ("u:supersecret@proxy.internal:3128", "proxy.internal:3128", "supersecret"),
            ("http://u:@proxy.internal:3128", "http://proxy.internal:3128", None),
            ("http://u@proxy.internal:3128", "http://proxy.internal:3128", None),
            ("http://u:p@[2001:db8::10]", "http://[2001:db8::10]", "p"),
            ("http://proxy.internal:3128", "http://proxy.internal:3128", None),
        ],
    )
    def test_proxy_forms_are_stripped_and_their_passwords_found(
        self, value, stripped, password
    ):
        from kew.sandbox import _proxy_password, _strip_proxy_userinfo

        assert _strip_proxy_userinfo(value) == stripped
        assert _proxy_password(value) == password

    def test_a_scheme_less_credentialed_proxy_is_scrubbed_and_redacted(
        self, monkeypatch
    ):
        from kew.sandbox import _build_env, redact_credentials

        monkeypatch.setenv("HTTPS_PROXY", "u:supersecret@proxy.internal:3128")
        assert _build_env()["HTTPS_PROXY"] == ""
        assert "supersecret" not in redact_credentials("saw supersecret in output")

    def test_a_proxy_without_a_host_is_refused(self):
        from kew.sandbox import _strip_proxy_userinfo

        with pytest.raises(ValueError, match="names no host"):
            _strip_proxy_userinfo("http://u:p@")

    def test_config_no_proxy_list_passes_through_unparsed(self, monkeypatch, tmp_path):
        """``noProxy`` is a host list (IPv6 literals included), not a URL."""
        import json

        from kew.sandbox import _config_json_proxies

        operator = tmp_path / "docker-config"
        operator.mkdir()
        (operator / "config.json").write_text(
            json.dumps(
                {
                    "proxies": {
                        "default": {
                            "httpsProxy": "http://u:p@proxy.internal:3128",
                            "noProxy": "localhost,::1,.internal",
                        }
                    }
                }
            )
        )
        monkeypatch.setenv("DOCKER_CONFIG", str(operator))
        assert _config_json_proxies() == {
            "HTTPS_PROXY": "http://proxy.internal:3128",
            "NO_PROXY": "localhost,::1,.internal",
        }

    def test_non_string_config_proxy_values_are_ignored(self, monkeypatch, tmp_path):
        import json

        from kew.sandbox import _config_json_proxies

        operator = tmp_path / "docker-config"
        operator.mkdir()
        (operator / "config.json").write_text(
            json.dumps({"proxies": {"default": {"httpsProxy": 3128, "noProxy": None}}})
        )
        monkeypatch.setenv("DOCKER_CONFIG", str(operator))
        assert _config_json_proxies() == {}

    def test_a_non_object_docker_config_is_reported_not_treated_as_empty(
        self, monkeypatch, tmp_path, capsys
    ):
        from kew.sandbox import _config_json_proxies

        operator = tmp_path / "docker-config"
        operator.mkdir()
        (operator / "config.json").write_text('["credsStore", "osxkeychain"]')
        monkeypatch.setenv("DOCKER_CONFIG", str(operator))

        assert _config_json_proxies() == {}
        assert "not a JSON object" in capsys.readouterr().err

    def test_overlapping_credentials_merge_whole_hull(self, monkeypatch):
        import base64

        from kew.sandbox import redact_credentials

        monkeypatch.setenv("SHORT_TOKEN", "abcdef")
        monkeypatch.setenv("LONG_TOKEN", "abcdefROOT-PASSWORD-12345")
        printed = base64.b64encode(b"abcdefROOT-PASSWORD-12345").decode()
        redacted = redact_credentials(f"saw {printed}")
        assert "ROOT-PASSWORD-12345" not in redacted
        tail = base64.b64encode(b"ROOT-PASSWORD-12345").decode()
        assert tail not in redacted
        assert redacted == "saw █"


class TestNetworkConfig:
    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_network_is_rejected(self, blank):
        with pytest.raises(ValueError, match="cannot be blank"):
            SandboxConfig(network=blank)

    def test_network_is_stripped(self):
        assert SandboxConfig(network=" corp-egress ").network == "corp-egress"


class TestEffectiveNetwork:
    def test_effective_network_name_by_mode(self):
        from kew.sandbox import effective_network_name

        assert effective_network_name("allowlist") == ALLOWLIST_NETWORK
        assert effective_network_name("open") is None
        assert effective_network_name("corp-egress") == "corp-egress"


_NF1_TABLE_PREFIX = "kew_sc0_"


def _nf1_run_markers(
    *,
    owner: str,
    proxy_address: str,
    container_ids: tuple[str, ...],
) -> tuple[re.Pattern[str], ...]:
    """Identifiers a global firewall write by THIS run's filter would carry.

    Any ``kew_sc0_`` table counts too: a correct sidecar never leaves one in
    the host namespace.

    The proxy address counts only inside a rule. The runtime itself indexes
    the run's containers in global sets and maps (OrbStack's ``inet
    orbstack`` domainproxy maps and ``docker_bridges`` set), and it updates
    them on its own schedule; that is the runtime serving the topology, not
    the filter writing. For the same reason the run's network and bridge are
    not markers.
    """

    def hex_identity(value: str, *, exact: bool = True) -> str:
        suffix = "(?![0-9a-f])" if exact else ""
        return rf"(?<![0-9a-f]){re.escape(value)}{suffix}"

    rule_entry = r'^(?:nft \{"rule":|ip6?tables-legacy -[AIR] )'
    patterns = [
        re.escape(_NF1_TABLE_PREFIX),
        hex_identity(owner),
        hex_identity(owner[:12], exact=False),
        rf"{rule_entry}.*(?<![0-9.]){re.escape(proxy_address)}(?![0-9])",
        *(hex_identity(identity) for identity in container_ids),
    ]
    return tuple(re.compile(pattern) for pattern in patterns)


def _global_firewall_entries(snapshot: GlobalFirewallSnapshot) -> Counter[str]:
    """Split one normalized global snapshot into comparable entries."""
    entries: Counter[str] = Counter()
    for item in json.loads(snapshot.nft)["nftables"]:
        entries["nft " + json.dumps(item, separators=(",", ":"), sort_keys=True)] += 1
    for line in snapshot.iptables_legacy.splitlines():
        entries[f"iptables-legacy {line}"] += 1
    for line in snapshot.ip6tables_legacy.splitlines():
        entries[f"ip6tables-legacy {line}"] += 1
    return entries


def _run_attributable_firewall_changes(
    before: GlobalFirewallSnapshot,
    after: GlobalFirewallSnapshot,
    markers: tuple[re.Pattern[str], ...],
) -> list[str]:
    """Global entries added or removed between snapshots that name this run.

    Other containers on the same daemon (their bridges, their port maps)
    change the global tables too; only a change carrying one of this run's
    identifiers is attributable to the filter under test.
    """
    old = _global_firewall_entries(before)
    new = _global_firewall_entries(after)
    changed = [("+", entry) for entry in (new - old).elements()]
    changed += [("-", entry) for entry in (old - new).elements()]
    return [
        f"{sign} {entry}"
        for sign, entry in changed
        if any(marker.search(entry) for marker in markers)
    ]


def _cleanup_sidecar_topology(
    *,
    runtime: str,
    worker_id: str,
    helper_id: str,
    proxy_id: str,
    network_id: str,
    run: Callable[[list[str], str], subprocess.CompletedProcess[str]],
) -> None:
    """Remove exact SC-0 resources and require authoritative absence readback."""

    def require_success(
        argv: list[str], purpose: str
    ) -> subprocess.CompletedProcess[str]:
        result = run(argv, purpose)
        detail = result.stderr or result.stdout or "no diagnostic"
        assert result.returncode == 0, f"NF-1 {purpose} failed: {detail[-500:]}"
        return result

    require_success(
        build_container_cleanup_argv(runtime=runtime, container_ids=(worker_id,)),
        "worker cleanup",
    )
    require_success(
        build_container_cleanup_argv(runtime=runtime, container_ids=(proxy_id,)),
        "proxy cleanup",
    )
    require_success(
        build_network_cleanup_argv(runtime=runtime, network_id=network_id),
        "network cleanup",
    )
    container_inventory = require_success(
        [runtime, "container", "ls", "--all", "--quiet", "--no-trunc"],
        "container cleanup readback",
    ).stdout
    network_inventory = require_success(
        [runtime, "network", "ls", "--quiet", "--no-trunc"],
        "network cleanup readback",
    ).stdout
    assert isinstance(container_inventory, str), (
        "NF-1 container cleanup readback returned no inventory"
    )
    assert isinstance(network_inventory, str), (
        "NF-1 network cleanup readback returned no inventory"
    )
    container_ids = container_inventory.splitlines()
    network_ids = network_inventory.splitlines()
    assert all(re.fullmatch(r"[0-9a-f]{64}", identity) for identity in container_ids), (
        "NF-1 container cleanup readback returned malformed identities"
    )
    assert all(re.fullmatch(r"[0-9a-f]{64}", identity) for identity in network_ids), (
        "NF-1 network cleanup readback returned malformed identities"
    )
    assert worker_id not in container_ids, "NF-1 worker retained its exact ID"
    assert helper_id not in container_ids, "NF-1 helper retained its exact ID"
    assert proxy_id not in container_ids, "NF-1 proxy retained its exact ID"
    assert network_id not in network_ids, "NF-1 network retained its exact ID"


class TestIsolatedSidecarNetworkArgv:
    _OWNER = "0123456789abcdef0123456789abcdef"
    _WORKER_ID = "a" * 64
    _HELPER_ID = "b" * 64
    _IMAGE_ID = "sha256:" + "c" * 64
    _PROXY_ID = "d" * 64
    _NETWORK_ID = "e" * 64
    _PROXY_ADDRESS = "192.0.2.20"
    _PROXY_PORT = 4000

    def test_worker_filter_helper_has_only_net_admin_in_exact_worker_netns(self):
        argv = build_worker_netns_filter_helper_argv(
            runtime="docker",
            image_id=self._IMAGE_ID,
            worker_id=self._WORKER_ID,
            owner=self._OWNER,
        )

        assert argv[argv.index("--network") + 1] == f"container:{self._WORKER_ID}"
        assert argv[argv.index("--cap-drop") + 1] == "ALL"
        assert argv[argv.index("--cap-add") + 1] == "NET_ADMIN"
        assert argv[argv.index("--user") + 1] == "0:0"
        assert argv[-2:] == [self._IMAGE_ID, "30"]
        _assert_contains_all(
            argv, "--read-only", "--security-opt", "--pids-limit", "--memory", "--cpus"
        )
        _assert_excludes_all(argv, "-v", "--env", "/var/run/docker.sock")

    def test_worker_filter_uses_fixed_install_and_complete_readback_commands(self):
        assert build_worker_netns_filter_install_argv(
            runtime="docker", helper_id=self._HELPER_ID
        ) == ["docker", "exec", "-i", self._HELPER_ID, "nft", "-f", "-"]
        assert build_worker_netns_filter_readback_argv(
            runtime="docker", helper_id=self._HELPER_ID, owner=self._OWNER
        ) == [
            "docker",
            "exec",
            self._HELPER_ID,
            "nft",
            "--json",
            "list",
            "table",
            "inet",
            f"kew_sc0_{self._OWNER}",
        ]

    def test_worker_filter_rules_allow_only_established_and_exact_proxy(self):
        rules = worker_netns_filter_ruleset(
            owner=self._OWNER,
            proxy_address=self._PROXY_ADDRESS,
            proxy_port=self._PROXY_PORT,
        ).decode()

        assert "policy drop" in rules
        assert "ct state established accept" in rules
        assert f"ip daddr {self._PROXY_ADDRESS} tcp dport 4000 accept" in rules
        for forbidden in (
            "related",
            "iif lo",
            "oif lo",
            "udp",
            "dns",
            "subnet",
            "docker-user",
            "flush",
        ):
            assert forbidden not in rules.lower()

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("image_id", "kew-agent:latest"),
            ("worker_id", "a" * 12),
            ("owner", "a" * 31),
        ],
    )
    def test_worker_filter_helper_refuses_mutable_or_partial_identities(
        self, field: str, value: str
    ) -> None:
        arguments = {
            "runtime": "docker",
            "image_id": self._IMAGE_ID,
            "worker_id": self._WORKER_ID,
            "owner": self._OWNER,
        }
        arguments[field] = value
        with pytest.raises(ValueError):
            build_worker_netns_filter_helper_argv(**arguments)  # type: ignore[arg-type]

    def test_worker_filter_readback_requires_the_exact_complete_ruleset(self):
        table = f"kew_sc0_{self._OWNER}"
        payload = json.dumps(
            {
                "nftables": [
                    {"metainfo": {"json_schema_version": 1}},
                    {"table": {"family": "inet", "name": table, "handle": 4}},
                    {
                        "chain": {
                            "family": "inet",
                            "table": table,
                            "name": "output",
                            "handle": 1,
                            "type": "filter",
                            "hook": "output",
                            "prio": 0,
                            "policy": "drop",
                        }
                    },
                    {
                        "rule": {
                            "family": "inet",
                            "table": table,
                            "chain": "output",
                            "handle": 2,
                            "expr": [
                                {
                                    "match": {
                                        "op": "in",
                                        "left": {"ct": {"key": "state"}},
                                        "right": "established",
                                    }
                                },
                                {"accept": None},
                            ],
                        }
                    },
                    {
                        "rule": {
                            "family": "inet",
                            "table": table,
                            "chain": "output",
                            "handle": 3,
                            "expr": [
                                {
                                    "match": {
                                        "op": "==",
                                        "left": {
                                            "payload": {
                                                "protocol": "ip",
                                                "field": "daddr",
                                            }
                                        },
                                        "right": self._PROXY_ADDRESS,
                                    }
                                },
                                {
                                    "match": {
                                        "op": "==",
                                        "left": {
                                            "payload": {
                                                "protocol": "tcp",
                                                "field": "dport",
                                            }
                                        },
                                        "right": self._PROXY_PORT,
                                    }
                                },
                                {"accept": None},
                            ],
                        }
                    },
                ]
            }
        )

        validate_worker_netns_filter_readback(
            payload,
            owner=self._OWNER,
            proxy_address=self._PROXY_ADDRESS,
            proxy_port=self._PROXY_PORT,
        )
        list_state = payload.replace(
            '"right": "established"', '"right": ["established"]'
        )
        with pytest.raises(WorkerNetnsFilterError, match="rules readback"):
            validate_worker_netns_filter_readback(
                list_state,
                owner=self._OWNER,
                proxy_address=self._PROXY_ADDRESS,
                proxy_port=self._PROXY_PORT,
            )
        malformed = payload.replace('"policy": "drop"', '"policy": "accept"')
        with pytest.raises(WorkerNetnsFilterError, match="chain readback"):
            validate_worker_netns_filter_readback(
                malformed,
                owner=self._OWNER,
                proxy_address=self._PROXY_ADDRESS,
                proxy_port=self._PROXY_PORT,
            )

    def test_global_firewall_observer_has_fixed_read_only_commands(self):
        expected_entrypoints = {
            GlobalFirewallSource.NFT: "nft",
            GlobalFirewallSource.IPTABLES_LEGACY: "iptables-legacy-save",
            GlobalFirewallSource.IP6TABLES_LEGACY: "ip6tables-legacy-save",
        }
        for source, command in expected_entrypoints.items():
            argv = build_global_firewall_observer_argv(
                runtime="docker",
                image_id=self._IMAGE_ID,
                owner=self._OWNER,
                source=source,
            )
            assert argv[argv.index("--network") + 1] == "host"
            assert argv[argv.index("--cap-drop") + 1] == "ALL"
            assert argv[argv.index("--cap-add") + 1] == "NET_ADMIN"
            assert argv[argv.index("--entrypoint") + 1] == command
            assert "--read-only" in argv
            assert "-v" not in argv
            assert "--env" not in argv

    def test_global_firewall_snapshot_normalizes_only_dynamic_metadata(self):
        def capture(
            counter: int,
            verdict: str,
            timestamp: str,
            *,
            legacy_policy: str = "DROP",
            legacy_target: str = "ACCEPT",
        ):
            nft = json.dumps(
                {
                    "nftables": [
                        {"metainfo": {"version": timestamp}},
                        {
                            "rule": {
                                "family": "inet",
                                "table": "filter",
                                "chain": "output",
                                "expr": [
                                    {"counter": {"packets": counter, "bytes": counter}},
                                    {verdict: None},
                                ],
                            }
                        },
                    ]
                }
            )
            legacy = (
                f"# Generated by iptables-save on {timestamp}\n"
                "*filter\n"
                f":FORWARD {legacy_policy} [{counter}:{counter * 60}]\n"
                f"-A FORWARD -j {legacy_target}\n"
                "COMMIT\n"
                f"# Completed on {timestamp}\n"
            )

            def answer(argv: list[str], **kwargs: object):
                del kwargs
                entrypoint = argv[argv.index("--entrypoint") + 1]
                stdout = nft if entrypoint == "nft" else legacy
                return subprocess.CompletedProcess(argv, 0, stdout, "")

            with patch("kew.sandbox.subprocess_utils.run", side_effect=answer):
                return capture_global_firewall_snapshot(
                    runtime="docker", image_id=self._IMAGE_ID, owner=self._OWNER
                )

        before = capture(1, "accept", "first")
        after_counters = capture(99, "accept", "second")
        after_rule_change = capture(99, "drop", "second")
        after_legacy_policy_change = capture(
            99, "accept", "second", legacy_policy="ACCEPT"
        )
        after_legacy_rule_change = capture(99, "accept", "second", legacy_target="DROP")

        assert after_counters == before
        assert after_rule_change != before
        assert after_legacy_policy_change != before
        assert after_legacy_rule_change != before

    @staticmethod
    def _global_snapshot(
        nft: list[dict[str, object]], legacy: list[str] | None = None
    ) -> GlobalFirewallSnapshot:
        legacy = legacy or []
        return GlobalFirewallSnapshot(
            nft=json.dumps({"nftables": nft}, separators=(",", ":"), sort_keys=True),
            iptables_legacy="\n".join(["*filter", *legacy, "COMMIT"]) + "\n",
            ip6tables_legacy="*filter\nCOMMIT\n",
        )

    def _nf1_markers(self) -> tuple[re.Pattern[str], ...]:
        return _nf1_run_markers(
            owner=self._OWNER,
            proxy_address=self._PROXY_ADDRESS,
            container_ids=(self._WORKER_ID, self._PROXY_ID, self._HELPER_ID),
        )

    _DOCKER_BASELINE: list[dict[str, object]] = [
        {"table": {"family": "ip", "name": "filter", "handle": 1}},
        {
            "chain": {
                "family": "ip",
                "table": "filter",
                "name": "DOCKER-USER",
                "handle": 2,
            }
        },
        {
            "rule": {
                "family": "ip",
                "table": "filter",
                "chain": "DOCKER-USER",
                "handle": 3,
                "expr": [{"counter": {"packets": 0, "bytes": 0}}, {"return": None}],
            }
        },
    ]

    def test_nf1_global_check_ignores_other_containers_churn(self):
        # Another network on the daemon appearing and one disappearing in the
        # window, a proxy address that is only a textual prefix of ours, and the
        # runtime re-indexing its own address maps and bridge sets.
        def runtime_index(peer: str, bridges: list[str]) -> list[dict[str, object]]:
            return [
                {
                    "map": {
                        "family": "inet",
                        "table": "orbstack",
                        "name": "domainproxy4",
                        "type": "ipv4_addr",
                        "map": "ipv4_addr",
                        "handle": 13,
                        "elem": [
                            ["192.168.138.4", self._PROXY_ADDRESS],
                            ["192.168.138.5", peer],
                        ],
                    }
                },
                {
                    "set": {
                        "family": "inet",
                        "table": "orbstack",
                        "name": "docker_bridges",
                        "type": "ifname",
                        "handle": 11,
                        "elem": bridges,
                    }
                },
            ]

        run_bridge = f"br-{self._NETWORK_ID[:12]}"
        before = self._global_snapshot(
            [
                *self._DOCKER_BASELINE,
                *runtime_index("192.168.147.3", [run_bridge]),
                {"chain": {"family": "ip", "table": "filter", "name": "old"}},
            ],
            ["-A FORWARD -o br-0000deadbeef -j DOCKER"],
        )
        after = self._global_snapshot(
            [
                *self._DOCKER_BASELINE,
                *runtime_index("192.168.147.9", [run_bridge, "br-1111cafef00d"]),
                {
                    "rule": {
                        "family": "ip",
                        "table": "filter",
                        "chain": "DOCKER-USER",
                        "handle": 9,
                        "expr": [
                            {"match": {"right": "br-1111cafef00d"}},
                            {"match": {"right": self._PROXY_ADDRESS + "0"}},
                            {"accept": None},
                        ],
                    }
                },
            ],
            ["-A FORWARD -o br-1111cafef00d -j DOCKER"],
        )

        assert after != before
        assert (
            _run_attributable_firewall_changes(before, after, self._nf1_markers()) == []
        )

    @pytest.mark.parametrize(
        ("before_legacy", "after_legacy"),
        [
            pytest.param(
                [],
                ["-A OUTPUT -d 192.0.2.20/32 -p tcp -m tcp --dport 4000 -j ACCEPT"],
                id="proxy-accept-added",
            ),
            pytest.param(
                ["-A DOCKER-USER -d 192.0.2.20/32 -j DROP"],
                [],
                id="rule-removed-for-run-proxy",
            ),
        ],
    )
    def test_nf1_global_check_catches_legacy_write_by_this_run(
        self, before_legacy: list[str], after_legacy: list[str]
    ):
        before = self._global_snapshot(self._DOCKER_BASELINE, before_legacy)
        after = self._global_snapshot(self._DOCKER_BASELINE, after_legacy)

        changes = _run_attributable_firewall_changes(before, after, self._nf1_markers())

        assert len(changes) == 1
        assert changes[0].split(" ", 2)[1] == "iptables-legacy"

    def test_nf1_global_check_catches_the_real_worker_ruleset_leaking(self):
        # The exact batch the helper installs, as the host nft would list it
        # had the helper run in the host namespace instead of the worker's.
        table = f"kew_sc0_{self._OWNER}"
        assert f"table inet {table} " in worker_netns_filter_ruleset(
            owner=self._OWNER,
            proxy_address=self._PROXY_ADDRESS,
            proxy_port=self._PROXY_PORT,
        ).decode("ascii")
        leaked = [
            {"table": {"family": "inet", "name": table, "handle": 40}},
            {
                "chain": {
                    "family": "inet",
                    "table": table,
                    "name": "output",
                    "handle": 1,
                    "type": "filter",
                    "hook": "output",
                    "prio": 0,
                    "policy": "drop",
                }
            },
        ]
        before = self._global_snapshot(self._DOCKER_BASELINE)
        after = self._global_snapshot([*self._DOCKER_BASELINE, *leaked])

        assert len(
            _run_attributable_firewall_changes(before, after, self._nf1_markers())
        ) == len(leaked)

    def test_pre_agent_boundary_removes_helper_before_agent_start(self):
        import kew.dispatch_sandbox as dispatch_sandbox

        events: list[str] = []

        def run(argv: list[str], **kwargs: object):
            del kwargs
            if argv[1] == "create":
                event, stdout = "create", self._HELPER_ID + "\n"
            elif argv[1:3] == ["container", "rm"]:
                event, stdout = "remove", self._HELPER_ID + "\n"
            elif argv[1:3] == ["container", "ls"]:
                event, stdout = "inventory", "d" * 64 + "\n"
            elif argv[1] == "start":
                event, stdout = "start", self._HELPER_ID + "\n"
            else:
                event, stdout = "readback", "{}"
            events.append(event)
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        def run_bytes(argv: list[str], **kwargs: object):
            del kwargs
            events.append("install")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        with (
            patch.object(dispatch_sandbox, "_run", side_effect=run),
            patch.object(dispatch_sandbox, "_run_bytes", side_effect=run_bytes),
            patch.object(dispatch_sandbox, "validate_worker_netns_filter_readback"),
        ):
            evidence = dispatch_sandbox.start_agent_after_worker_netns_filter(
                runtime="docker",
                image_id=self._IMAGE_ID,
                worker_id=self._WORKER_ID,
                owner=self._OWNER,
                proxy_address=self._PROXY_ADDRESS,
                proxy_port=self._PROXY_PORT,
                start_agent=lambda: events.append("agent"),
            )

        assert events == [
            "create",
            "start",
            "install",
            "readback",
            "remove",
            "inventory",
            "agent",
        ]
        assert evidence.helper_id == self._HELPER_ID

    def test_readback_refusal_cleans_helper_and_prevents_agent_start(self):
        import kew.dispatch_sandbox as dispatch_sandbox

        events: list[str] = []

        def run(argv: list[str], **kwargs: object):
            del kwargs
            if argv[1] == "create":
                stdout = self._HELPER_ID + "\n"
            elif argv[1:3] == ["container", "ls"]:
                events.append("inventory")
                stdout = ""
            elif argv[1:3] == ["container", "rm"]:
                events.append("remove")
                stdout = self._HELPER_ID + "\n"
            else:
                stdout = "{}"
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        with (
            patch.object(dispatch_sandbox, "_run", side_effect=run),
            patch.object(
                dispatch_sandbox,
                "_run_bytes",
                return_value=subprocess.CompletedProcess([], 0, b"", b""),
            ),
            patch.object(
                dispatch_sandbox,
                "validate_worker_netns_filter_readback",
                side_effect=WorkerNetnsFilterError("readback mismatch"),
            ),
            pytest.raises(WorkerNetnsFilterError, match="readback mismatch"),
        ):
            dispatch_sandbox.start_agent_after_worker_netns_filter(
                runtime="docker",
                image_id=self._IMAGE_ID,
                worker_id=self._WORKER_ID,
                owner=self._OWNER,
                proxy_address=self._PROXY_ADDRESS,
                proxy_port=self._PROXY_PORT,
                start_agent=lambda: events.append("agent"),
            )

        assert events == ["remove", "inventory"]

    def test_helper_cleanup_failure_prevents_agent_start(self):
        import kew.dispatch_sandbox as dispatch_sandbox

        events: list[str] = []

        def run(argv: list[str], **kwargs: object):
            del kwargs
            if argv[1] == "create":
                return subprocess.CompletedProcess(argv, 0, self._HELPER_ID + "\n", "")
            if argv[1:3] == ["container", "rm"]:
                events.append("remove-failed")
                return subprocess.CompletedProcess(argv, 1, "", "cleanup refused")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        with (
            patch.object(dispatch_sandbox, "_run", side_effect=run),
            patch.object(
                dispatch_sandbox,
                "_run_bytes",
                return_value=subprocess.CompletedProcess([], 0, b"", b""),
            ),
            patch.object(dispatch_sandbox, "validate_worker_netns_filter_readback"),
            pytest.raises(WorkerNetnsFilterError, match="helper cleanup failed"),
        ):
            dispatch_sandbox.start_agent_after_worker_netns_filter(
                runtime="docker",
                image_id=self._IMAGE_ID,
                worker_id=self._WORKER_ID,
                owner=self._OWNER,
                proxy_address=self._PROXY_ADDRESS,
                proxy_port=self._PROXY_PORT,
                start_agent=lambda: events.append("agent"),
            )

        assert events == ["remove-failed"]

    def test_filter_helper_owner_tracks_cleanup_failure(self):
        import kew.dispatch_sandbox as dispatch_sandbox

        events: list[tuple[str, str]] = []

        def run(argv: list[str], **kwargs: object):
            del kwargs
            if argv[1] == "create":
                return subprocess.CompletedProcess(argv, 0, self._HELPER_ID + "\n", "")
            if argv[1:3] == ["container", "rm"]:
                return subprocess.CompletedProcess(argv, 1, "", "cleanup refused")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        with (
            patch.object(dispatch_sandbox, "_run", side_effect=run),
            patch.object(
                dispatch_sandbox,
                "_run_bytes",
                return_value=subprocess.CompletedProcess([], 0, b"", b""),
            ),
            patch.object(dispatch_sandbox, "validate_worker_netns_filter_readback"),
            pytest.raises(WorkerNetnsFilterError, match="helper cleanup failed"),
        ):
            dispatch_sandbox.install_worker_netns_filter(
                runtime="docker",
                image_id=self._IMAGE_ID,
                worker_id=self._WORKER_ID,
                owner=self._OWNER,
                proxy_address=self._PROXY_ADDRESS,
                proxy_port=self._PROXY_PORT,
                on_helper_created=lambda value: events.append(("created", value)),
                on_helper_removed=lambda value: events.append(("removed", value)),
            )

        assert events == [("created", self._HELPER_ID)]

    def test_unavailable_global_firewall_readback_fails_the_proof(self):
        unavailable = subprocess.CompletedProcess([], 1, "", "unavailable")
        with (
            patch("kew.sandbox.subprocess_utils.run", return_value=unavailable),
            pytest.raises(WorkerNetnsFilterError, match="global nft readback failed"),
        ):
            capture_global_firewall_snapshot(
                runtime="docker", image_id=self._IMAGE_ID, owner=self._OWNER
            )

    @pytest.mark.parametrize(
        ("controlled_purpose", "returncode", "stdout", "expected_message"),
        [
            ("worker cleanup", 1, "", "worker cleanup"),
            ("proxy cleanup", 1, "", "proxy cleanup"),
            ("network cleanup", 1, "", "network cleanup"),
            ("container cleanup readback", 1, "", "container cleanup readback"),
            ("network cleanup readback", 1, "", "network cleanup readback"),
            ("container cleanup readback", 0, None, "no inventory"),
            ("network cleanup readback", 0, None, "no inventory"),
            (
                "container cleanup readback",
                0,
                "not-a-full-id\n",
                "malformed identities",
            ),
            (
                "network cleanup readback",
                0,
                "not-a-full-id\n",
                "malformed identities",
            ),
            ("container cleanup readback", 0, _WORKER_ID + "\n", "worker retained"),
            ("container cleanup readback", 0, _HELPER_ID + "\n", "helper retained"),
            ("container cleanup readback", 0, _PROXY_ID + "\n", "proxy retained"),
            ("network cleanup readback", 0, _NETWORK_ID + "\n", "network retained"),
        ],
    )
    def test_sidecar_cleanup_rejects_unproved_absence(
        self,
        controlled_purpose: str,
        returncode: int,
        stdout: str | None,
        expected_message: str,
    ):
        def run(argv: list[str], purpose: str):
            if purpose != controlled_purpose:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, returncode, stdout, "injected")

        with pytest.raises(AssertionError, match=expected_message):
            _cleanup_sidecar_topology(
                runtime="docker",
                worker_id=self._WORKER_ID,
                helper_id=self._HELPER_ID,
                proxy_id=self._PROXY_ID,
                network_id=self._NETWORK_ID,
                run=run,
            )

    def test_sidecar_cleanup_uses_exact_ids_and_accepts_authoritative_absence(self):
        unrelated_container_id = "f" * 64
        unrelated_network_id = "1" * 64
        calls: list[tuple[list[str], str]] = []

        def run(argv: list[str], purpose: str):
            calls.append((argv, purpose))
            stdout = ""
            if purpose == "container cleanup readback":
                stdout = unrelated_container_id + "\n"
            if purpose == "network cleanup readback":
                stdout = unrelated_network_id + "\n"
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        _cleanup_sidecar_topology(
            runtime="docker",
            worker_id=self._WORKER_ID,
            helper_id=self._HELPER_ID,
            proxy_id=self._PROXY_ID,
            network_id=self._NETWORK_ID,
            run=run,
        )

        assert calls == [
            (
                build_container_cleanup_argv(
                    runtime="docker", container_ids=(self._WORKER_ID,)
                ),
                "worker cleanup",
            ),
            (
                build_container_cleanup_argv(
                    runtime="docker", container_ids=(self._PROXY_ID,)
                ),
                "proxy cleanup",
            ),
            (
                build_network_cleanup_argv(
                    runtime="docker", network_id=self._NETWORK_ID
                ),
                "network cleanup",
            ),
            (
                [
                    "docker",
                    "container",
                    "ls",
                    "--all",
                    "--quiet",
                    "--no-trunc",
                ],
                "container cleanup readback",
            ),
            (
                ["docker", "network", "ls", "--quiet", "--no-trunc"],
                "network cleanup readback",
            ),
        ]

    def test_sidecar_attachment_is_one_exact_network_and_container(self):
        assert build_network_attachment_argv(
            runtime="docker",
            network="approved-egress",
            container_id="a" * 64,
        ) == [
            "docker",
            "network",
            "connect",
            "approved-egress",
            "a" * 64,
        ]

    def test_inspection_and_cleanup_use_exact_resource_identities(self):
        container_id = "b" * 64
        network_id = "c" * 64

        assert build_resource_inspect_argv(
            runtime="docker", resource_kind="container", resource_id=container_id
        ) == ["docker", "container", "inspect", container_id]
        assert build_resource_inspect_argv(
            runtime="docker", resource_kind="network", resource_id=network_id
        ) == ["docker", "network", "inspect", network_id]
        assert build_container_cleanup_argv(
            runtime="docker", container_ids=(container_id,)
        ) == ["docker", "container", "rm", "--force", container_id]
        assert build_network_cleanup_argv(runtime="docker", network_id=network_id) == [
            "docker",
            "network",
            "rm",
            network_id,
        ]

    @pytest.mark.parametrize(
        ("builder", "kwargs"),
        [
            (
                build_per_run_network_argv,
                {"network": "--internal", "owner": "owner"},
            ),
            (
                build_network_attachment_argv,
                {"network": "egress", "container_id": ""},
            ),
            (
                build_resource_inspect_argv,
                {"resource_kind": "volume", "resource_id": "item"},
            ),
            (build_container_cleanup_argv, {"container_ids": ()}),
            (build_network_cleanup_argv, {"network_id": "--all"}),
        ],
    )
    def test_builders_refuse_ambiguous_or_option_shaped_targets(self, builder, kwargs):
        with pytest.raises(ValueError):
            builder(runtime="docker", **kwargs)


class TestBuildRunArgvPromptHandoff:
    def test_command_appended_after_image(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="42",
            network="open",
            runner="claude-code",
            command=["--print", "--model", "sonnet"],
        )
        img_i = argv.index("kew-agent:latest")
        # Container command must follow the image, in order.
        assert argv[img_i + 1 :] == ["--print", "--model", "sonnet"]

    def test_entrypoint_override_before_image(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="1",
            network="open",
            runner="claude-code",
            entrypoint="cat",
            command=[PROMPT_MOUNT_PATH],
        )
        assert "--entrypoint" in argv
        ep_i = argv.index("--entrypoint")
        assert argv[ep_i + 1] == "cat"
        # --entrypoint must come before the image, the command after it.
        assert ep_i < argv.index("kew-agent:latest")

    def test_no_command_keeps_image_last(self, _checkout: Path):
        argv = build_run_argv(
            runtime="docker",
            image="kew-agent:latest",
            checkout_dir=_checkout,
            slug="7",
            network="open",
            runner="claude-code",
        )
        assert argv[-1] == "kew-agent:latest"
        assert "--entrypoint" not in argv

    def test_prompt_mount_path_is_inside_checkout_mount(self):
        # The file the host writes (<checkout>/PROMPT_FILENAME) must appear at
        # PROMPT_MOUNT_PATH given the checkout is mounted at /work.
        assert f"/work/{PROMPT_FILENAME}" == PROMPT_MOUNT_PATH


# ── Agent image staleness ─────────────────────────────────────────────


def _fake_inspect(created_ts: str) -> subprocess.CompletedProcess[str]:
    """Fake successful docker image inspect output with the given Created timestamp."""
    payload = json.dumps([{"Created": created_ts, "Id": "sha256:abc123"}])
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=payload, stderr="")


def _fake_git(commit_ts: str) -> subprocess.CompletedProcess[str]:
    """Fake successful git log output with the given commit timestamp."""
    return subprocess.CompletedProcess(
        args=[], returncode=0, stdout=commit_ts + "\n", stderr=""
    )


def _failed_proc() -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="error")


# ── Layer 1: the container entrypoint contract ───────────────────────────────


class TestAgentEntrypointContract:
    def _entrypoint_path(self) -> Path:
        # tests/ -> kew/ -> repo root -> docker/agent-entrypoint.sh
        return Path(__file__).resolve().parents[2] / "docker" / "agent-entrypoint.sh"

    def test_entrypoint_reads_prompt_file_into_claude_stdin(self):
        text = self._entrypoint_path().read_text(encoding="utf-8")
        # Same prompt file both layers agree on.
        assert PROMPT_MOUNT_PATH in text
        # Feeds the file to `claude --print` on stdin, never argv.
        assert "claude --print" in text
        assert "command -v claude" in text
        assert 'exec "$AGENT_PROGRAM" --print "$@" <"$PROMPT_FILE"' in text

    def test_entrypoint_fails_loudly_on_missing_prompt(self):
        text = self._entrypoint_path().read_text(encoding="utf-8")
        assert "-s" in text  # `[[ ! -s "$PROMPT_FILE" ]]` empty/missing guard
        assert "exit 64" in text

    def test_entrypoint_bootstraps_git_for_the_tmpfs_home(self):
        # Fresh tmpfs HOME has no ~/.gitconfig, and /work is a bind mount owned by a
        # foreign uid — without these three lines the agent's `git commit` dies on
        # dubious-ownership / unknown-identity and the completed work never lands.
        text = self._entrypoint_path().read_text(encoding="utf-8")
        assert "safe.directory /work" in text
        assert "user.name" in text
        assert "user.email" in text


# ── Layer 3: _run_sandboxed writes the prompt file + passes claude flags ──────


# ── kew sandbox build ────────────────────────────────────────────────────────


class TestPackagedImageBuild:
    def test_packaged_context_refuses_symlinked_inputs(self, tmp_path, monkeypatch):
        import kew.sandbox as sandbox

        module = tmp_path / "sandbox.py"
        docker = tmp_path / "_docker" / "docker"
        docker.mkdir(parents=True)
        target = tmp_path / "outside"
        target.write_text("outside")
        (docker / "agent.Dockerfile").symlink_to(target)
        monkeypatch.setattr(sandbox, "__file__", str(module))

        with pytest.raises(ValueError, match="symbolic link in packaged image context"):
            sandbox.packaged_agent_image_context()

    def test_packaged_context_refuses_an_unexpected_regular_file(
        self, tmp_path, monkeypatch
    ):
        import shutil

        import kew.sandbox as sandbox

        installed = sandbox.packaged_agent_image_context()
        shutil.copytree(installed, tmp_path / "_docker")
        (tmp_path / "_docker" / "docker" / "unexpected.txt").write_text("extra")
        monkeypatch.setattr(sandbox, "__file__", str(tmp_path / "sandbox.py"))

        with pytest.raises(ValueError, match="manifest.*unexpected"):
            sandbox.packaged_agent_image_context()

    def test_packaged_context_refuses_an_executable_bit_mismatch(
        self, tmp_path, monkeypatch
    ):
        import shutil
        import stat

        import kew.sandbox as sandbox

        installed = sandbox.packaged_agent_image_context()
        shutil.copytree(installed, tmp_path / "_docker")
        dockerfile = tmp_path / "_docker" / "docker" / "agent.Dockerfile"
        dockerfile.chmod(stat.S_IMODE(dockerfile.stat().st_mode) | stat.S_IXUSR)
        monkeypatch.setattr(sandbox, "__file__", str(tmp_path / "sandbox.py"))

        with pytest.raises(ValueError, match="executable bit"):
            sandbox.packaged_agent_image_context()


# ── kew sandbox smoke ────────────────────────────────────────────────────────


class TestRefusalAttestation:
    """`refused` covers several distinct causes, so each refusal
    carries a machine-readable cause + the containment facts it actually saw."""

    def test_every_cause_is_distinguishable(self):
        """The point of the token: four causes, four values."""
        from kew.sandbox import (
            REFUSAL_CREDENTIAL_MISSING,
            REFUSAL_CREDENTIAL_UNDECLARED,
            REFUSAL_IMAGE_UNMAPPED,
            REFUSAL_PROXY_UNPARSEABLE,
            REFUSAL_RUNTIME_UNAVAILABLE,
        )

        tokens = {
            REFUSAL_RUNTIME_UNAVAILABLE,
            REFUSAL_IMAGE_UNMAPPED,
            REFUSAL_CREDENTIAL_UNDECLARED,
            REFUSAL_CREDENTIAL_MISSING,
            REFUSAL_PROXY_UNPARSEABLE,
        }
        assert len(tokens) == 5


class TestUncontainedFlowPosture:
    """Review and resolve must not be silent about containment."""

    def _emitted(self, monkeypatch) -> list[dict]:
        events: list[dict] = []

        def _capture(store, event, **kwargs):
            events.append({"event": event, **kwargs})

        monkeypatch.setattr("kew.audit.emit", _capture)
        return events

    def test_an_uncontained_flow_is_attested_not_silent(self, monkeypatch):
        events = self._emitted(monkeypatch)
        posture = attest_flow_posture(
            None,
            flow="review remediation",
            runner="claude-code",
            config=SandboxConfig(enabled="auto"),
            posture=POSTURE_UNCONTAINABLE_FLOW,
            reason="sandbox runtime 'docker' not found",
            repo="o/r",
            issue_num=42,
        )
        assert posture == POSTURE_UNCONTAINABLE_FLOW
        assert len(events) == 1
        payload = events[0]["payload"]
        assert payload["posture"] == POSTURE_UNCONTAINABLE_FLOW
        # The caller's SPECIFIC obstacle reaches the ledger. A missing runtime
        # is the operator's to fix and an unmapped image is kew's;
        # "uncontained" alone cannot tell them apart.
        assert payload["reason"] == "sandbox runtime 'docker' not found"
        assert payload["image"] is None
        assert payload["admission"] == "prerequisite_gap"

    def test_a_contained_flow_records_its_image_and_runtime(self, monkeypatch):
        """The half that could not be expressed before these flows were wired."""
        events = self._emitted(monkeypatch)
        posture = attest_flow_posture(
            None,
            flow="review remediation",
            runner="claude-code",
            config=SandboxConfig(enabled="auto", runtime="docker"),
            posture="sandboxed",
            image="ghcr.io/example/agent:latest",
        )
        assert posture == "sandboxed"
        payload = events[0]["payload"]
        assert payload["image"] == "ghcr.io/example/agent:latest"
        assert payload["runtime"] == "docker"
        assert payload["reason"] is None

    def test_a_contained_flow_does_not_warn(self, monkeypatch, capsys):
        """There is nothing to warn about, and a warning that always fires is noise."""
        self._emitted(monkeypatch)
        attest_flow_posture(
            None,
            flow="review remediation",
            runner="claude-code",
            config=SandboxConfig(enabled=True, runtime="docker"),
            posture="sandboxed",
            image="img",
        )
        assert capsys.readouterr().err == ""  # _warn writes to stderr

    def test_a_natively_contained_runner_is_recorded_as_contained(self, monkeypatch):
        """Codex contains itself, so this flow is not a gap for it."""
        events = self._emitted(monkeypatch)
        posture = attest_flow_posture(
            None,
            flow="review remediation",
            runner="codex",
            config=SandboxConfig(enabled="auto", runtime="docker"),
            posture="native",
        )
        assert posture == "native"
        payload = events[0]["payload"]
        assert payload["reason"] is None
        # A native runner never enters a container. Recording the host's
        # runtime here would assert the wrong boundary on the ledger — and a
        # configured runtime is exactly when that mistake is invisible.
        assert payload["runtime"] is None
        assert payload["image"] is None

    def test_policy_exception_is_named_in_the_warning(self, monkeypatch, capsys):
        """The warning names the explicit permission for host fallback."""
        self._emitted(monkeypatch)
        attest_flow_posture(
            None,
            flow="conflict resolution",
            runner="claude-code",
            config=SandboxConfig(enabled=True, allow_uncontained_flows=True),
            posture=POSTURE_UNCONTAINABLE_FLOW,
            reason="sandbox runtime 'docker' not found",
        )
        warned = capsys.readouterr().err  # _warn writes to stderr
        assert "no container boundary" in warned
        assert "allow_uncontained_flows = true" in warned

    def test_the_warning_names_the_specific_obstacle(self, monkeypatch, capsys):
        self._emitted(monkeypatch)
        attest_flow_posture(
            None,
            flow="conflict resolution",
            runner="pi",
            config=SandboxConfig(enabled="auto"),
            posture=POSTURE_UNCONTAINABLE_FLOW,
            reason="no [sandbox.images] mapping for runner 'pi'",
        )
        warned = capsys.readouterr().err
        assert "no [sandbox.images] mapping for runner 'pi'" in warned

    def test_no_such_claim_when_containment_was_not_requested(
        self, monkeypatch, capsys
    ):
        self._emitted(monkeypatch)
        attest_flow_posture(
            None,
            flow="conflict resolution",
            runner="claude-code",
            config=SandboxConfig(enabled="auto"),
            posture=POSTURE_UNCONTAINABLE_FLOW,
            reason="sandbox runtime 'docker' not found",
        )
        warned = capsys.readouterr().err  # _warn writes to stderr
        assert "no container boundary" in warned
        assert "enabled = true" not in warned


class TestFlowContainmentLaunchShape:
    """The flows that attest through `resolve_flow_containment` state their shape."""

    @staticmethod
    def _openshell() -> SandboxConfig:
        return SandboxConfig(
            enabled="auto",
            runtime="openshell",
            openshell={"providers": {"claude-code": "kew-claude-code"}},  # type: ignore[arg-type]
        )

    def test_the_launch_shape_has_no_default(self) -> None:
        """A flow added later must answer the question rather than inherit one."""
        parameter = inspect.signature(resolve_flow_containment).parameters[
            "gateway_launch"
        ]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is inspect.Parameter.empty


class TestContainedAdmissionIdentity:
    """The contained pending-row writer persists the SAME normalized
    admission identity the host writer does, through the same store primitive."""

    def _start(self, store, tmp_path, **overrides):
        from kew.dispatch_sandbox import _record_sandbox_start

        kwargs = {
            "issue_num": 0,
            "item_id": "SFD-12",
            "branch": "agent/sfd-12",
            "title": "t",
            "model": "claude-sonnet-4-6",
            "runner_name": "claude-code",
            "log_file": tmp_path / "sandbox.log",
            "tracker": "linear",
            "repo": "acme/widgets",
        }
        kwargs.update(overrides)
        return _record_sandbox_start(store, **kwargs)

    def test_contained_admission_persists_the_composite_identity(self, tmp_path):
        from kew.run_store import SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            run_id = self._start(store, tmp_path)
            identity = store.get_admission_identity(run_id)

        assert identity is not None
        assert identity.run_id == run_id
        assert identity.attempt_number == 1
        assert identity.source_tracker == "linear"
        assert identity.item_id == "SFD-12"
        assert identity.delivery_repo == "acme/widgets"

    def test_github_contained_admission_keeps_the_numeric_item_opaque(self, tmp_path):
        from kew.run_store import SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            run_id = self._start(
                store, tmp_path, issue_num=42, item_id="42", tracker="github"
            )
            identity = store.get_admission_identity(run_id)

        assert identity.source_tracker == "github"
        assert identity.item_id == "42"

    def test_contained_epic_node_is_joined_from_the_reservation(self, tmp_path):
        from kew.run_store import SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            store.reserve_epic_node_item("epic-x", "SFD-12", "reserver")
            run_id = self._start(store, tmp_path)
            identity = store.get_admission_identity(run_id)

        assert identity.epic_ref == "epic-x"
        assert identity.node_id == "SFD-12"

    def test_tracker_mismatch_is_rejected_not_silently_persisted(self, tmp_path):
        from kew.run_store import AdmissionIdentityError, SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            with pytest.raises(AdmissionIdentityError):
                self._start(store, tmp_path, tracker="github")
            assert store.list_by_item("SFD-12") == []

    def test_inference_provider_is_not_accepted_as_the_tracker(self, tmp_path):
        from kew.run_store import AdmissionIdentityError, SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            with pytest.raises(AdmissionIdentityError, match="not a work tracker"):
                self._start(store, tmp_path, tracker="anthropic")
            assert store.list_by_item("SFD-12") == []

    def test_worker_cap_rejection_leaves_no_identity(self, tmp_path):
        from datetime import UTC, datetime

        from kew.dispatch_core import WorkerCapReached
        from kew.run_store import RunRecord, SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            store.save(
                RunRecord(
                    run_id="r-live",
                    issue_num=1,
                    branch="agent/issue-1",
                    status="pending",
                    exit_code=-1,
                    started_at=datetime.now(UTC),
                    item_id="1",
                )
            )
            with pytest.raises(WorkerCapReached):
                self._start(store, tmp_path, worker_cap=1)
            assert store.list_by_item("SFD-12") == []
            assert store.find_admissions_for_item("linear", "SFD-12") == []


def test_reviewer_launcher_pending_row_has_admission_identity(tmp_path):
    from kew.config import DispatchConfig
    from kew.graph.driver.review_launcher import _record_pending
    from kew.review_dispatch import ReviewerLaunchContext
    from kew.run_store import SqliteRunStore

    config = DispatchConfig()
    config.project.repo = "acme/widgets"
    config.tracker.type = "linear"
    ctx = ReviewerLaunchContext(
        worktree=tmp_path / "checkout",
        prompt="review",
        prompt_artifact_sha="sha256:prompt",
        run_id="review-run",
        item_id="SFD-12",
        head_sha="a" * 40,
        log_dir=tmp_path / "logs",
    )

    with SqliteRunStore(str(tmp_path / "runs.db")) as store:
        store.reserve_epic_node_item("epic-alpha", "SFD-12", ctx.run_id)
        _record_pending(
            store,
            ctx,
            config,
            tmp_path / "review.log",
            "claude-sonnet-4-6",
            "claude-code",
        )
        identity = store.get_admission_identity(ctx.run_id)

    assert identity is not None
    # Synthetic by taxonomy: adversarial_review is not tracker work, so the
    # identity names no item, tracker, or epic — the reviewed node stays in
    # RunRecord.item_id for accounting, never as admitted work.
    assert identity.is_synthetic
    assert identity.source_tracker is None
    assert identity.item_id is None
    assert identity.epic_ref is None
    assert identity.node_id is None
    assert identity.delivery_repo == "acme/widgets"


class TestResolveImageId:
    """A tag is a pointer; only the resolved ID identifies what ran."""

    def _inspect(self, stdout: str, returncode: int = 0):
        return MagicMock(returncode=returncode, stdout=stdout)


class TestContainedRealizedRouteProfile:
    """The contained admission writer retains the boundary it launched."""

    def _start(self, store, tmp_path, **overrides):
        from kew.dispatch_sandbox import _record_sandbox_start

        kwargs = {
            "issue_num": 0,
            "item_id": "SFD-12",
            "branch": "agent/sfd-12",
            "title": "t",
            "model": "claude-sonnet-4-6",
            "runner_name": "claude-code",
            "log_file": tmp_path / "sandbox.log",
            "tracker": "linear",
            "repo": "acme/widgets",
            "image": "kew-agent:latest",
            "image_id": "sha256:" + "b" * 64,
        }
        kwargs.update(overrides)
        return _record_sandbox_start(store, **kwargs)

    def test_contained_admission_retains_the_resolved_image_id(self, tmp_path):
        from kew.readiness import Provenance, RealizedRouteProfile
        from kew.run_store import SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            run_id = self._start(store, tmp_path)
            row = store.require_route_profile(run_id, 1)
            profile = RealizedRouteProfile.restore(row.profile_json, run_id, 1)

        assert row.containment == "contained"
        assert profile.containment.provenance is Provenance.ENFORCED
        assert row.image_id == "sha256:" + "b" * 64
        assert row.image_ref == "kew-agent:latest"
        assert row.source_provider == "linear"
        assert row.inference_provider == "anthropic"
        assert row.requested_model == "claude-sonnet-4-6"
        # A container owns no host executable identity.
        assert row.runner_digest is None
        assert profile.runner_digest.provenance is Provenance.UNAVAILABLE

    def test_a_rebuilt_image_changes_the_attempt_fingerprint(self, tmp_path):
        from kew.run_store import SqliteRunStore

        fingerprints = []
        for digest in ("c" * 64, "d" * 64):
            with SqliteRunStore(str(tmp_path / f"runs-{digest[0]}.db")) as store:
                run_id = self._start(store, tmp_path, image_id="sha256:" + digest)
                fingerprints.append(store.require_route_profile(run_id, 1).fingerprint)

        assert fingerprints[0] != fingerprints[1]

    def test_a_caller_with_no_image_records_no_profile_at_all(self, tmp_path):
        from kew.run_store import SqliteRunStore

        with SqliteRunStore(str(tmp_path / "runs.db")) as store:
            run_id = self._start(store, tmp_path, image=None, image_id=None)

            assert store.get_route_profile(run_id, 1) is None
            assert store.get_admission_identity(run_id) is not None


class TestResolveImageIdRuntimePath:
    def test_an_absolute_which_resolved_runtime_is_usable(self, monkeypatch):
        """An absolute path from which() registers under itself."""
        from unittest.mock import MagicMock
        from unittest.mock import patch as _patch

        from kew import subprocess_utils
        from kew.sandbox import resolve_image_id

        runtime = "/usr/local/bin/docker"
        monkeypatch.delitem(subprocess_utils.TOOL_PATHS, runtime, raising=False)
        result = MagicMock(returncode=0, stdout='[{"Id": "sha256:" }]')
        result.stdout = '[{"Id": "sha256:%s"}]' % ("a" * 64)
        with _patch.object(subprocess_utils, "run", return_value=result) as run:
            resolved = resolve_image_id(runtime, "kew-agent:x")
        assert resolved == "sha256:" + "a" * 64
        # The path registered under itself so the allowlisted run() accepted it.
        assert subprocess_utils.TOOL_PATHS[runtime] == runtime
        assert run.call_args.args[0][0] == runtime


_GUARD_TEMPLATE = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "kew"
    / "_templates"
    / "security-guard.sh"
)


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
@pytest.mark.skipif(not shutil.which("jq"), reason="jq not available")
def test_guard_marker_from_argv_is_honoured_by_the_shipped_template() -> None:
    """The ``-e`` entry build_run_argv emits must be the marker the guard keys on."""
    argv = build_run_argv(
        runtime="docker",
        image="example:latest",
        checkout_dir=Path("/tmp/checkout"),  # nosec B108 - argv only
        slug="42",
        network="allowlist",
        runner="claude-code",
    )
    entries = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    marker = next(e for e in entries if e.startswith(f"{AGENT_MARKER_ENV}="))
    name, value = marker.split("=", 1)
    payload = json.dumps(
        {
            "tool_name": "Write",
            "tool_input": {
                "file_path": f"{value}/.claude/settings.json",
                "content": "x",
            },
        }
    )
    base_env = {k: v for k, v in os.environ.items() if k != name}

    def run(env: dict[str, str]) -> str:
        return subprocess.run(
            ["bash", str(_GUARD_TEMPLATE)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        ).stdout.strip()

    assert run({**base_env, name: value}), "marker set: .claude Write must be denied"
    assert not run(base_env), "marker unset: the same Write must be allowed"


# ── hard resource limits ─────────────────────────────────────────


class _FakeStdout:
    """A container stdout that records the bound each read was given.

    ``readline(limit)`` is the whole point of the huge-log defense, so the fake
    has to be able to fail the test by ignoring the limit — a MagicMock or a
    bare iterator would pass whatever kew did.
    """

    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)
        self.limits: list[int | None] = []

    def readline(self, limit: int | None = None) -> str:
        self.limits.append(limit)
        if not self._lines:
            return ""
        line = self._lines.pop(0)
        return line if limit is None else line[:limit]


class _SilentStdout:
    """A stdout read that blocks until the test releases it."""

    def __init__(self) -> None:
        self.release = threading.Event()

    def readline(self, limit: int | None = None) -> str:
        self.release.wait(timeout=1)
        return ""


#: The id a handle's launch recorded; a kill targets it, never the name.
RECORDED_ID = format(42, "064x")


def _handle(lines: list[str], **kwargs) -> tuple[ContainerHandle, MagicMock]:
    """A ContainerHandle over *lines*, with a recorded container id, plus the
    mock its kill() would reach."""
    proc = MagicMock()
    proc.stdout = _FakeStdout(lines)
    kwargs.setdefault("container_id", RECORDED_ID)
    return ContainerHandle(proc, "kew-42", **kwargs), proc


def _clock(readings: list[float]):
    """A fake monotonic clock over *readings* that HOLDS the last value.

    The guard reads the clock more than once before the first line (deadline,
    then the quota-poll seed), so an exhaustible ``iter`` would make these
    tests fail on read COUNT rather than on the elapsed time they are about.
    """
    values = list(readings)

    def now() -> float:
        return values.pop(0) if len(values) > 1 else values[0]

    return now


def _cap_reason(line: str) -> str:
    event = json.loads(line)
    assert event["type"] == RESOURCE_CAP_EVENT
    return event["reason"]


def _agent_argv(checkout: Path) -> list[str]:
    return build_run_argv(
        runtime="docker",
        image="kew-agent:latest",
        checkout_dir=checkout,
        slug="42",
        network="allowlist",
        runner="claude-code",
    )


def _extract_argv(checkout: Path, artifact: Path) -> list[str]:
    return build_extract_argv(
        runtime="docker",
        image="kew-agent:latest",
        checkout_dir=checkout,
        artifact_dir=artifact,
        slug="42",
        base_sha="a" * 40,
        uid=501,
        gid=20,
    )


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def _without_per_launch_tokens(argv: list[str]) -> list[str]:
    """*argv* with the two deliberately-fresh-per-launch values masked."""
    masked = list(argv)
    for index, value in enumerate(masked):
        if index and masked[index - 1] == "--cidfile":
            masked[index] = "<cidfile>"
        elif value.startswith(f"{STARTUP_NONCE_ENV}="):
            masked[index] = f"{STARTUP_NONCE_ENV}=<nonce>"
    return masked


class TestContainerResourceCaps:
    @pytest.fixture(autouse=True)
    def _probe_the_scripted_daemon(self, real_daemon_cpu_probe: None) -> None:
        # These tests script the daemon's answer themselves; the suite-wide
        # stub would hide the clamp they exist to prove.
        return None

    def test_memory_preflight_resolves_an_absolute_runtime_through_the_allowlist(
        self, capsys, monkeypatch
    ):
        from kew import subprocess_utils

        monkeypatch.setattr(
            subprocess_utils, "TOOL_PATHS", {"docker": "/opt/bin/docker"}
        )
        result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(1024**3), stderr=""
        )
        with patch("kew.subprocess_utils.subprocess.run", return_value=result) as run:
            check_runtime_memory_capacity("/usr/local/bin/docker")
        assert run.call_args.args[0][:2] == ["/opt/bin/docker", "info"]
        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == 1 and "8.00 GiB" in lines[0], lines

    def test_agent_argv_caps_memory_and_disables_swap(self, _checkout: Path):
        argv = _agent_argv(_checkout)
        memory = _flag_values(argv, "--memory")
        swap = _flag_values(argv, "--memory-swap")
        assert memory == ["8g"]
        # Equal to --memory is how Docker spells "no swap". With a swap
        # allowance the cgroup survives a memory bomb and the HOST dies of
        # swap thrash instead — the cap would move the failure, not remove it.
        assert swap == memory

    @pytest.mark.parametrize(
        ("daemon_cpu_count", "client_cpu_count", "expected_limit"),
        [(2, 16, "2"), (32, 16, "4")],
    )
    def test_resource_limit_args_clamps_cpu_to_daemon(
        self,
        monkeypatch,
        daemon_cpu_count: int,
        client_cpu_count: int,
        expected_limit: str,
    ):
        result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=str(daemon_cpu_count), stderr=""
        )
        monkeypatch.setattr("kew.sandbox.os.cpu_count", lambda: client_cpu_count)
        with patch("kew.sandbox.subprocess_utils.run", return_value=result) as run:
            args = resource_limit_args("docker")
        assert _flag_values(args, "--cpus") == [expected_limit]
        run.assert_called_once_with(
            ["docker", "info", "--format", "{{.NCPU}}"],
            check=False,
            timeout=5.0,
        )

    @pytest.mark.parametrize(
        "bad_answer",
        [
            subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="x"),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="abc", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="0", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="-3", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            subprocess.TimeoutExpired(cmd=["docker", "info"], timeout=5.0),
            OSError("no daemon"),
        ],
        ids=["nonzero", "malformed", "zero", "negative", "empty", "timeout", "oserror"],
    )
    def test_an_unanswered_probe_caps_at_one_cpu_and_never_reads_the_client(
        self, monkeypatch, capsys, bad_answer
    ):
        # One CPU is the only cap every daemon accepts. The client's count is
        # never consulted: a 16-CPU client aimed at a 2-CPU VM would otherwise
        # emit a cap the daemon rejects, which means no container at all.
        # The degradation is never silent: the operator is told why.
        monkeypatch.setattr(
            "kew.sandbox.os.cpu_count", lambda: pytest.fail("client count read")
        )
        with patch("kew.sandbox.subprocess_utils.run", side_effect=[bad_answer]):
            assert _flag_values(resource_limit_args("docker"), "--cpus") == ["1"]
        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == 1, lines
        assert "capping the container at 1 CPU" in lines[0]
        assert "docker" in lines[0]

    def test_the_daemon_is_asked_on_every_launch(self, monkeypatch):
        # No cache: a daemon can be restarted, resized or switched between
        # launches, and the previous answer is exactly what the new one rejects.
        failure = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="x"
        )
        two = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="2\n", stderr=""
        )
        eight = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="8", stderr=""
        )
        answers = [failure, two, eight, two]
        with patch("kew.sandbox.subprocess_utils.run", side_effect=answers) as run:
            caps = [
                _flag_values(resource_limit_args("docker"), "--cpus") for _ in answers
            ]
        assert caps == [["1"], ["2"], ["4"], ["2"]]
        assert run.call_count == 4

    def test_podman_is_asked_with_its_own_template(self):
        result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="3", stderr=""
        )
        with patch("kew.sandbox.subprocess_utils.run", return_value=result) as run:
            assert _flag_values(resource_limit_args("podman"), "--cpus") == ["3"]
        run.assert_called_once_with(
            ["podman", "info", "--format", "{{.Host.CPUs}}"],
            check=False,
            timeout=5.0,
        )

    def test_agent_argv_caps_cpu(self, _checkout: Path, monkeypatch):
        # The launch argv must carry the clamped cap, not the raw ceiling: on
        # a two-CPU runner the daemon rejects --cpus 4 and no container starts.
        result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="2", stderr=""
        )
        monkeypatch.setattr("kew.sandbox.os.cpu_count", lambda: 16)
        with patch("kew.sandbox.subprocess_utils.run", return_value=result):
            argv = _agent_argv(_checkout)
        assert _flag_values(argv, "--cpus") == ["2"]

    def test_every_cpu_capped_launch_records_creation_in_a_cidfile(
        self, _checkout: Path, tmp_path: Path
    ):
        argvs = [_agent_argv(_checkout), _extract_argv(_checkout, tmp_path)]
        for argv in argvs:
            cidfiles = _flag_values(argv, "--cidfile")
            assert len(cidfiles) == 1
            assert not Path(cidfiles[0]).exists()

    def test_agent_argv_sizes_every_tmpfs(self, _checkout: Path):
        # A tmpfs is host RAM charged to the container's cgroup, so an unsized
        # one is a second, unmetered route to the exhaustion --memory closes.
        mounts = _flag_values(_agent_argv(_checkout), "--tmpfs")
        assert mounts, "the agent container must still have tmpfs mounts"
        for mount in mounts:
            options = mount.split(":", 1)[1].split(",") if ":" in mount else []
            assert any(o.startswith("size=") for o in options), (
                f"unsized tmpfs {mount!r} — host RAM with no cap"
            )

    def test_agent_home_keeps_its_uid_pin_and_exec_alongside_the_size(
        self, _checkout: Path
    ):
        # HOME stays uid-pinned, mode 0700 and exec, or agents lose their
        # writable/runnable HOME.
        mounts = _flag_values(_agent_argv(_checkout), "--tmpfs")
        home = next(m for m in mounts if m.startswith("/home/agent:"))
        options = home.split(":", 1)[1].split(",")
        assert "exec" in options
        assert "uid=1001" in options
        assert "gid=1001" in options
        assert "mode=0700" in options
        assert "size=4g" in options

    def test_agent_argv_pins_the_kernel_rlimits(self, _checkout: Path):
        ulimits = _flag_values(_agent_argv(_checkout), "--ulimit")
        assert "nofile=4096:8192" in ulimits
        # fsize is the single-file write cap — one `dd` cannot fill the
        # bind-mounted checkout's filesystem.
        assert f"fsize={1024**3}" in ulimits
        # No core dumps into the mounted checkout.
        assert "core=0" in ulimits

    def test_no_nproc_rlimit_because_it_is_a_per_host_uid_limit(self, _checkout: Path):
        # Every agent container runs as uid 1001, and --ulimit nproc is a
        # per-UID HOST limit: setting it would make one container's bound
        # apply across all concurrent ones.
        ulimits = _flag_values(_agent_argv(_checkout), "--ulimit")
        assert not [u for u in ulimits if u.startswith("nproc=")]

    def test_a_fork_bomb_stays_bounded_in_both_containers(
        self, _checkout: Path, tmp_path: Path
    ):
        for argv in (
            _agent_argv(_checkout),
            _extract_argv(_checkout, tmp_path / "artifact"),
        ):
            assert _flag_values(argv, "--pids-limit") == ["1024"]

    def test_extraction_container_carries_every_agent_cap(
        self, _checkout: Path, tmp_path: Path
    ):
        # A cap present on only one of the two containers is a cap an attacker
        # avoids by choosing the other one.
        argv = _extract_argv(_checkout, tmp_path / "artifact")
        caps = resource_limit_args("docker")
        for flag, value in zip(caps[::2], caps[1::2], strict=True):
            assert [flag, value] in [
                argv[i : i + 2] for i, a in enumerate(argv) if a == flag
            ], f"extraction argv is missing {flag} {value}"

    def test_extraction_tmpfs_is_sized_too(self, _checkout: Path, tmp_path: Path):
        argv = _extract_argv(_checkout, tmp_path / "artifact")
        assert _flag_values(argv, "--tmpfs") == ["/tmp:size=1g"]

    def test_each_cap_flag_appears_once_so_none_is_overridden(self, _checkout: Path):
        # Docker takes the LAST occurrence of a repeated flag, so a duplicate
        # is how a cap silently becomes whatever the second copy says.
        argv = _agent_argv(_checkout)
        for flag in ("--memory", "--memory-swap", "--cpus", "--pids-limit"):
            assert len(_flag_values(argv, flag)) == 1, f"{flag} appears twice"


#: What the kernel's tmpfs ``size=`` parser accepts: a byte count, optionally
#: with a k/m/g suffix. Notably NOT Docker's ``b`` — ``size=1000000000b`` is a
#: "Bad value" refusal at mount time, which is a refusal with no container.
_KERNEL_TMPFS_SIZE = re.compile(r"[0-9]+[kmgKMG]?")


class TestLowerOnlyResourceCaps:
    """``[sandbox] max_memory``/``max_cpus`` lower a cap and never remove one."""

    @pytest.fixture(autouse=True)
    def _probe_the_scripted_daemon(self, real_daemon_cpu_probe: None) -> None:
        # The suite-wide stub would hide the daemon clamp these tests assert
        # around.
        return None

    @staticmethod
    def _daemon(cpus: int):
        return patch(
            "kew.sandbox.subprocess_utils.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=str(cpus), stderr=""
            ),
        )

    def test_an_unset_block_reproduces_todays_argv_exactly(self, _checkout: Path):
        with self._daemon(16):
            default = _agent_argv(_checkout)
            configured = build_run_argv(
                runtime="docker",
                image="kew-agent:latest",
                checkout_dir=_checkout,
                slug="42",
                network="allowlist",
                runner="claude-code",
                caps=resource_caps(SandboxConfig()),
            )
        # The cidfile path and the startup nonce are fresh per launch by
        # design, so they are the two tokens compared by shape not by value.
        assert _without_per_launch_tokens(configured) == _without_per_launch_tokens(
            default
        )
        assert _flag_values(default, "--memory") == [HARD_MAX_MEMORY]
        assert _flag_values(default, "--memory-swap") == [HARD_MAX_MEMORY]
        assert _flag_values(default, "--cpus") == [str(HARD_MAX_CPUS)]

    def test_a_lowered_memory_cap_reaches_memory_swap_and_both_tmpfs_mounts(
        self, _checkout: Path
    ):
        # 3g: half to HOME, a quarter to /tmp, so the two mounts together
        # cannot outgrow the memory cgroup they are charged to.
        with self._daemon(16):
            argv = build_run_argv(
                runtime="docker",
                image="kew-agent:latest",
                checkout_dir=_checkout,
                slug="42",
                network="allowlist",
                runner="claude-code",
                caps=resource_caps(SandboxConfig(max_memory="3g")),
            )
        assert _flag_values(argv, "--memory") == ["3g"]
        # Still equal to --memory — "no swap" has to survive the lowering, or
        # a lowered cap just converts the memory bomb into host IO starvation.
        assert _flag_values(argv, "--memory-swap") == ["3g"]
        mounts = _flag_values(argv, "--tmpfs")
        home = next(m for m in mounts if m.startswith("/home/agent:"))
        assert "size=1536m" in home.split(":", 1)[1].split(",")
        assert "/tmp:size=768m" in mounts
        # HOME stays uid-pinned, 0700 and exec.
        for option in ("exec", "uid=1001", "gid=1001", "mode=0700"):
            assert option in home.split(":", 1)[1].split(",")

    def test_a_lowered_cpu_cap_is_the_argv_value_on_a_larger_daemon(self):
        # The operator's 2 is below the daemon's 10, so the clamp has nothing
        # to do and the lowered value is what the container runs under.
        with self._daemon(10):
            args = resource_limit_args(
                "docker", resource_caps(SandboxConfig(max_cpus=2))
            )
        assert _flag_values(args, "--cpus") == ["2"]

    def test_a_small_daemon_still_clamps_a_lowered_cpu_cap(self):
        # Lowering never overrides the clamp: a cap above the daemon's count is
        # rejected outright, which means no container at all.
        with self._daemon(1):
            args = resource_limit_args(
                "docker", resource_caps(SandboxConfig(max_cpus=3))
            )
        assert _flag_values(args, "--cpus") == ["1"]

    def test_lowering_one_cap_leaves_the_other_at_its_ceiling(self):
        memory_only = resource_caps(SandboxConfig(max_memory="2g"))
        cpu_only = resource_caps(SandboxConfig(max_cpus=1))
        assert (memory_only.memory, memory_only.cpus) == ("2g", HARD_MAX_CPUS)
        assert (cpu_only.memory, cpu_only.cpus) == (HARD_MAX_MEMORY, 1)

    def test_the_derived_tmpfs_sizes_agree_with_the_pinned_defaults(self):
        # resource_caps() returns the module constants for an unset block
        # rather than deriving them, so this is the test that keeps the two
        # branches from drifting: at the ceiling they must be the same answer.
        ceiling = resource_caps(SandboxConfig())
        derived = resource_caps(SandboxConfig(max_memory=HARD_MAX_MEMORY))
        assert derived == ceiling

    @pytest.mark.parametrize(
        ("memory", "home", "tmp"),
        [
            ("8g", "4g", "1g"),
            ("3g", "1536m", "768m"),
            ("1g", "512m", "256m"),
            ("1536m", "768m", "384m"),
        ],
    )
    def test_every_accepted_memory_cap_keeps_both_mounts_under_it(
        self, memory: str, home: str, tmp: str
    ):
        caps = resource_caps(SandboxConfig(max_memory=memory))
        assert (caps.home_tmpfs, caps.tmp_tmpfs) == (home, tmp)
        limit = parse_memory_size(memory)
        assert parse_memory_size(caps.home_tmpfs) <= limit // 2
        assert parse_memory_size(caps.tmp_tmpfs) <= limit // 4

    def test_a_confirmed_oom_names_the_cap_the_container_actually_ran_under(
        self, _checkout: Path
    ):
        # Reading the ceiling here would tell an operator their 3 GiB
        # container died at 8 GiB — a report that blames the wrong number.
        with self._daemon(16):
            argv = build_run_argv(
                runtime="docker",
                image="kew-agent:latest",
                checkout_dir=_checkout,
                slug="42",
                network="allowlist",
                runner="claude-code",
                caps=resource_caps(SandboxConfig(max_memory="3g")),
            )
        handle = ContainerHandle(
            MagicMock(), "kew-42", "docker", launch_argv=argv, container_id="c" * 64
        )
        with patch.object(
            ContainerHandle,
            "_daemon_saw_oom",
            return_value=OOMProbeResult(OOMProbeStatus.SEEN),
        ):
            handle.note_oom_kill()
        assert handle.resource_cap_reason == (
            f"kew-42: {OOM_CAP_REASON_TEMPLATE.format(limit='3g')}"
        )

    def test_an_unreadable_launch_argv_falls_back_to_the_ceiling(self):
        # A handle with no argv still names a cap rather than reporting an OOM
        # with no limit in it.
        assert oom_cap_reason(None) == OOM_CAP_REASON_TEMPLATE.format(
            limit=HARD_MAX_MEMORY
        )

    def test_the_launch_event_attests_the_caps_the_run_ran_under(self):
        # "What did this run run under?" has to be answerable from the ledger,
        # not from whatever the config file says by the time anyone asks.
        store = MagicMock()
        store.append_audit_event.return_value = 1
        emit_resolved_posture(
            store,
            runner="claude-code",
            config=SandboxConfig(max_memory="3g", max_cpus=2),
            posture="sandboxed",
            runtime="docker",
            image="kew-agent:latest",
            reason=None,
            run_id="run-1",
            checkout_dir=None,
            repo="o/r",
            issue_num=2360,
            item_id=None,
        )
        payload = store.append_audit_event.call_args.kwargs["payload"]
        assert payload["max_memory"] == "3g"
        assert payload["max_cpus"] == 2

    def test_an_unset_block_attests_the_ceilings_rather_than_nothing(self):
        # An operator who configured nothing still ran under a cap, and the
        # ledger has to say which one rather than leaving the field empty.
        payload = self._posture_payload(SandboxConfig(), posture="sandboxed")
        assert payload["max_memory"] == HARD_MAX_MEMORY
        assert payload["max_cpus"] == HARD_MAX_CPUS

    @pytest.mark.parametrize(
        "posture",
        # Every attested posture other than `sandboxed`, `host` included: it is
        # the token `_attest_tracked_posture` records for a tracked launch that
        # resolved no posture and no image, so it reaches this payload too.
        ["uncontained", "uncontained_flow", "native", "host", "refused"],
    )
    def test_a_posture_that_launched_no_container_attests_no_caps(self, posture: str):
        # Only `sandboxed` puts a cgroup around anything. Attesting "8g" beside
        # filesystem_boundary "host" would record a limit nothing enforced, so
        # the caps are None — present, but not a claim.
        payload = self._posture_payload(
            SandboxConfig(
                max_memory="3g", max_cpus=2, dangerously_skip_containment=True
            ),
            posture=posture,
        )
        assert payload["max_memory"] is None
        assert payload["max_cpus"] is None
        assert {"max_memory", "max_cpus"} <= set(payload)

    def test_a_refusal_that_names_its_runtime_and_image_still_attests_no_caps(self):
        # A `credential_missing` refusal records runtime "docker" and the
        # resolved image, because resolution DID see them before refusing.
        payload = self._posture_payload(
            SandboxConfig(max_memory="3g", max_cpus=2),
            posture="refused",
            runtime="docker",
            image="kew-agent:latest",
            reason="credential_missing",
        )
        assert (payload["runtime"], payload["image"]) == ("docker", "kew-agent:latest")
        assert (payload["max_memory"], payload["max_cpus"]) == (None, None)

    @staticmethod
    def _posture_payload(
        config: SandboxConfig,
        *,
        posture: str,
        runtime: str | None = None,
        image: str | None = None,
        reason: str | None = None,
    ) -> dict:
        contained = posture == "sandboxed"
        store = MagicMock()
        store.append_audit_event.return_value = 1
        emit_resolved_posture(
            store,
            runner="claude-code",
            config=config,
            posture=posture,
            runtime=runtime or ("docker" if contained else None),
            image=image or ("kew-agent:latest" if contained else None),
            reason=reason or (None if contained else "runtime_unavailable"),
            run_id="run-2",
            checkout_dir=None,
            repo="o/r",
            issue_num=2360,
            item_id=None,
        )
        return store.append_audit_event.call_args.kwargs["payload"]

    @pytest.mark.parametrize(
        ("size", "expected"),
        [
            (1024**3, "1g"),
            (1536 * 1024**2, "1536m"),
            (768 * 1024**2, "768m"),
            # Not "1000000000b": a `b` suffix is Docker's grammar, not the
            # kernel's, and these strings are spent on both.
            (1000000000, "1000000000"),
        ],
    )
    def test_a_size_round_trips_through_the_docker_spelling(
        self, size: int, expected: str
    ):
        assert format_memory_size(size) == expected
        assert parse_memory_size(expected) == size

    def test_a_bare_byte_count_cap_derives_mounts_the_kernel_will_mount(
        self, _checkout: Path
    ):
        # A bare byte count is a documented max_memory, and dividing one by 2
        # and 4 rarely lands on a k/m/g boundary. `size=` on a tmpfs is parsed
        # by the KERNEL, which takes a bare byte count or k/m/g and rejects
        # the `b` Docker would have accepted.
        caps = resource_caps(SandboxConfig(max_memory=str(4_000_000_000)))
        assert (caps.home_tmpfs, caps.tmp_tmpfs) == ("1953125k", "1000000000")
        with self._daemon(16):
            argv = build_run_argv(
                runtime="docker",
                image="kew-agent:latest",
                checkout_dir=_checkout,
                slug="42",
                network="allowlist",
                runner="claude-code",
                caps=caps,
            )
        for mount in _flag_values(argv, "--tmpfs"):
            for option in mount.split(":", 1)[1].split(","):
                name, _, size = option.partition("=")
                if name == "size":
                    assert _KERNEL_TMPFS_SIZE.fullmatch(size), mount

    def test_lowering_the_memory_constant_alone_leaves_the_mounts_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # The unset branch returns each constant verbatim instead of deriving
        # the mounts, and the live cgroup-OOM probe depends on exactly that:
        # it lowers _MEMORY_LIMIT to 16m and writes 32 MiB into /tmp, which is
        # an OOM kill only while /tmp is still bigger than the memory cap. A
        # /tmp resized with the cap would answer ENOSPC and prove nothing.
        monkeypatch.setattr("kew.sandbox._MEMORY_LIMIT", "16m")
        caps = resource_caps()
        assert (caps.memory, caps.memory_swap) == ("16m", "16m")
        assert (caps.home_tmpfs, caps.tmp_tmpfs) == ("4g", "1g")

    def test_the_caps_object_cannot_be_handed_a_separate_swap_allowance(self):
        # memory_swap is derived, not stored: there is no way to construct a
        # cap set whose swap allowance exceeds its memory cap.
        caps = ResourceCaps(memory="2g", cpus=1, home_tmpfs="1g", tmp_tmpfs="512m")
        assert caps.memory_swap == caps.memory
        assert "memory_swap" not in {f.name for f in dataclasses.fields(caps)}


class TestHostSideCaps:
    """The three caps Docker has no flag for, enforced while kew streams."""

    def test_a_huge_log_line_is_read_bounded_not_buffered_whole(self):
        # An agent chooses how many bytes it writes before a newline. An
        # unbounded readline turns that choice into unbounded HOST memory.
        handle, _ = _handle(["x" * (4 * MAX_LINE_BYTES) + "\n"])
        first = next(iter(handle))
        assert len(first) == MAX_LINE_BYTES
        assert handle._proc.stdout.limits == [MAX_LINE_BYTES]

    # Real wall clock: 20 ms interval, 100 ms allowance. Runs alone (serial
    # phase) so a saturated xdist host cannot turn the deadline into a flake.

    # Real wall clock. Serial phase: see tests/conftest.py.

    def test_a_host_with_space_is_not_capped_by_the_floor(self, tmp_path: Path):
        from kew.sandbox import _StreamGuard

        guard = _StreamGuard(
            checkout_dir=tmp_path,
            wall_clock_seconds=1e9,
            transcript_cap=1 << 30,
            checkout_quota=1 << 30,
            now=lambda: 0.0,
            host_free_floor=1 << 30,
        )
        usage = shutil.disk_usage(tmp_path)._replace(free=1 << 40)
        with patch("kew.sandbox.shutil.disk_usage", return_value=usage):
            assert guard.timed_breach() is None

    def test_launch_is_refused_when_the_host_is_under_the_floor(self, tmp_path: Path):
        from kew.sandbox import SandboxHostCapacityError, check_host_capacity

        usage = shutil.disk_usage(tmp_path)._replace(free=(1 << 30) - 1)
        with (
            patch("kew.sandbox.shutil.disk_usage", return_value=usage),
            pytest.raises(SandboxHostCapacityError, match="free space") as excinfo,
        ):
            check_host_capacity(tmp_path, free_floor=1 << 30)
        assert str(tmp_path) in str(excinfo.value)  # names the probed path

    def test_launch_is_refused_when_the_checkout_is_already_over_quota(
        self, tmp_path: Path
    ):
        from kew.sandbox import SandboxHostCapacityError, check_host_capacity

        (tmp_path / "blob").write_bytes(b"x" * 2048)
        with pytest.raises(SandboxHostCapacityError, match="already exceeds"):
            check_host_capacity(tmp_path, quota_bytes=1024)
        for i in range(12):
            (tmp_path / f"e{i}").touch()
        with pytest.raises(SandboxHostCapacityError, match="entries"):
            check_host_capacity(tmp_path, quota_bytes=1 << 30, quota_entries=10)
        check_host_capacity(tmp_path, quota_bytes=1 << 30, quota_entries=1000)

    # Real wall clock. Serial phase: see tests/conftest.py.

    def test_a_contained_execution_handle_carries_the_same_quota_target(
        self, tmp_path: Path
    ):
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        contained = ContainedExecution.from_argv(_agent_argv(checkout))
        handle = contained.handle_for(MagicMock())
        assert handle._checkout_dir == checkout.absolute()

    def test_the_defaults_are_the_module_caps_not_unbounded(self):
        handle, _ = _handle([])
        assert handle._wall_clock_seconds == WALL_CLOCK_LIMIT_SECONDS
        assert handle._transcript_byte_cap == TRANSCRIPT_BYTE_CAP
        assert handle._checkout_quota_bytes == CHECKOUT_QUOTA_BYTES


class TestCheckoutUsageBytes:
    def test_sums_regular_files_recursively(self, tmp_path: Path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "a").write_bytes(b"x" * 10)
        (tmp_path / "sub" / "b").write_bytes(b"y" * 5)
        assert checkout_usage_bytes(tmp_path) == 15

    def test_symlinks_are_measured_as_links_not_followed(self, tmp_path: Path):
        # An agent that can make the measurement follow a link can point it at
        # something small and hide the fill underneath.
        big = tmp_path / "outside"
        big.mkdir()
        (big / "blob").write_bytes(b"x" * 4096)
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "link").symlink_to(big)
        assert checkout_usage_bytes(checkout) == 0

    def test_stops_early_once_over_the_stop_at_bound(self, tmp_path: Path):
        for i in range(20):
            (tmp_path / f"f{i}").write_bytes(b"x" * 100)
        assert checkout_usage_bytes(tmp_path, stop_at=150) > 150

    def test_an_unreadable_entry_does_not_stop_the_measurement(self, tmp_path: Path):
        (tmp_path / "a").write_bytes(b"x" * 10)
        (tmp_path / "gone").symlink_to(tmp_path / "missing")
        assert checkout_usage_bytes(tmp_path) == 10


# -- the daemon's CPU-range refusal, as Docker actually prints it -------------

_REAL_CPU_CAP_REFUSAL = (
    "docker: Error response from daemon: range of CPUs is from 0.01 to 2.00, "
    "as there are only 2 CPUs available"
)


@pytest.mark.parametrize(
    "line",
    [
        _REAL_CPU_CAP_REFUSAL,  # Docker 29 on a hosted two-CPU runner (no period)
        _REAL_CPU_CAP_REFUSAL + ".",  # the older spelling the fixtures used
        _REAL_CPU_CAP_REFUSAL.replace("range", "Range") + ".",
    ],
    ids=["no-period", "period", "capitalised-period"],
)
def test_cpu_cap_rejection_is_recognised_with_and_without_a_period(line: str) -> None:
    from decimal import Decimal

    from kew.sandbox import _cpu_cap_rejection_maximum

    assert _cpu_cap_rejection_maximum(line) == Decimal("2.00")


def test_cpu_cap_rejection_is_found_in_multiline_stderr() -> None:
    import subprocess as sp
    from decimal import Decimal

    from kew.sandbox import _completed_cpu_cap_rejection_maximum

    result = sp.CompletedProcess(
        ["docker", "run"],
        125,
        "",
        _REAL_CPU_CAP_REFUSAL + "\n\nRun 'docker run --help' for more information\n",
    )
    assert _completed_cpu_cap_rejection_maximum(result) == Decimal("2.00")


@pytest.mark.parametrize(
    "line",
    [
        "docker: Error response from daemon: No such image: alpine:latest",
        _REAL_CPU_CAP_REFUSAL + " extra",
        _REAL_CPU_CAP_REFUSAL.replace("2 CPUs", "3 CPUs"),
    ],
    ids=["other-error", "trailing-text", "inconsistent-count"],
)
def test_cpu_cap_rejection_ignores_other_daemon_output(line: str) -> None:
    from kew.sandbox import _cpu_cap_rejection_maximum

    assert _cpu_cap_rejection_maximum(line) is None


# -- allowlist network inspection on the admission path -----------------------


def test_flow_posture_payload_carries_run_and_checkout_security(
    tmp_path: Path,
) -> None:
    from kew.config import SandboxConfig
    from kew.run_store import SqliteRunStore
    from kew.sandbox import attest_flow_posture

    checkout = tmp_path / "checkout"
    hook = checkout / ".claude" / "hooks" / "security-guard.sh"
    hook.parent.mkdir(parents=True)
    trusted_hook = (
        Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "security-guard.sh"
    )
    hook.write_bytes(trusted_hook.read_bytes())
    hook.chmod(0o755)
    (checkout / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": matcher,
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": ".claude/hooks/security-guard.sh",
                                }
                            ],
                        }
                        for matcher in ("Bash", "Write", "Edit")
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    with SqliteRunStore(str(tmp_path / "flow.db")) as store:
        attest_flow_posture(
            store,
            flow="review",
            runner="claude-code",
            config=SandboxConfig(),
            posture="sandboxed",
            run_id="review-run-1",
            checkout_dir=checkout,
            item_id="SFD-1",
        )
        events = store.list_audit_events(limit=None, event="sandbox_resolved")
    assert len(events) == 1
    assert events[0].run_id == "review-run-1"
    assert events[0].payload["egress_verification"] == "operator-managed-unverified"
    assert events[0].payload["egress_verification_basis"] == "operator-asserted"
    assert events[0].payload["command_guard"] == "loaded"


@pytest.mark.parametrize("runtime", ["docker", "podman"])
@pytest.mark.parametrize("mode", ["none", "inherit"])
@pytest.mark.parametrize(
    "launcher", ["extract", "filter", "nft", "iptables-legacy", "ip6tables-legacy"]
)
def test_infrastructure_launchers_apply_proxy_policy(
    tmp_path, monkeypatch, runtime, mode, launcher
):
    from kew.sandbox import _PROXY_BUILD_NAMES

    names = (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    )
    if launcher == "extract":
        names = _PROXY_BUILD_NAMES
    secret = "http://user:s3cret@proxy.invalid:3128"
    for name in names:
        monkeypatch.setenv(name, secret)
    monkeypatch.delenv("HTTPS_PROXY")
    policy = {} if mode == "none" else {"proxy_environment": mode}
    if launcher == "extract":
        # Extraction carries --network none: it takes no policy and blanks every
        # name, so a value it could never reach cannot sit in its environment.
        argv = build_extract_argv(
            runtime=runtime,
            image="kew-agent:test",
            checkout_dir=tmp_path,
            artifact_dir=tmp_path / "artifact",
            slug="1933",
            base_sha="a" * 40,
            uid=501,
            gid=20,
        )
        environment = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-e"]
        for name in _PROXY_BUILD_NAMES:
            assert f"{name}=" in environment
            assert name not in environment
        assert all(secret not in argument for argument in argv)
        return
    if launcher == "filter":
        image = "sha256:" + "a" * 64
        argv = build_worker_netns_filter_helper_argv(
            runtime=runtime,
            image_id=image,
            worker_id="b" * 64,
            owner="c" * 32,
            **policy,
        )
    else:
        image = "sha256:" + "a" * 64
        argv = build_global_firewall_observer_argv(
            runtime=runtime,
            image_id=image,
            owner="c" * 32,
            source=GlobalFirewallSource(launcher),
            **policy,
        )
    _assert_infrastructure_proxy_policy(argv, image, names, mode, secret)


@pytest.mark.parametrize(
    "name",
    ["HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"],
)
@pytest.mark.parametrize(
    "value", ["http://user:s3cret@proxy.invalid:3128", "http://proxy.invalid:3128", "x"]
)
def test_redact_credentials_removes_complete_current_proxy_value(
    monkeypatch, name, value
):
    from kew.sandbox import proxy_redaction_scope, redact_credentials

    monkeypatch.setenv(name, value)
    expected = f"before <{name} redacted> after"
    with proxy_redaction_scope("inherit"):
        assert redact_credentials(f"before {value} after") == expected
    monkeypatch.setenv(name, "http://changed.invalid:3128")
    with proxy_redaction_scope("inherit"):
        assert "http://changed.invalid:3128" not in redact_credentials(
            "http://changed.invalid:3128"
        )


@pytest.mark.parametrize("value", [None, ""])
def test_redact_credentials_ignores_empty_or_unset_proxies(monkeypatch, value):
    from kew.sandbox import redact_credentials

    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    text = "Unrelated build output remains readable."
    assert redact_credentials(text) == text


@pytest.mark.parametrize("prefix_length", [8, 17, 239, 359])
@pytest.mark.parametrize("ending", ["", "...", '"}'])
def test_redact_credentials_preserves_partial_password_matches(
    monkeypatch, prefix_length, ending
):
    from kew.sandbox import redact_credentials

    password = "s3cret" * 60
    # An empty username isolates partial passwords from complete username matches.
    monkeypatch.setenv("HTTP_PROXY", f"http://:{password}@proxy.invalid:3128")
    fragment = password[:prefix_length]
    text = f"http://:{fragment}{ending}"
    assert redact_credentials(text) == text
    assert password not in redact_credentials(password)
    assert redact_credentials("ordinary model text") == "ordinary model text"


@pytest.mark.parametrize("sink", ["oom", "inspect"])
def test_runtime_diagnostics_redact_proxy_before_truncation(monkeypatch, sink):
    from kew.sandbox import _classify_inspect_failure

    secret = "http://user:s3cret@proxy.invalid:3128"
    monkeypatch.setenv("HTTP_PROXY", secret)
    if sink == "oom":
        diagnostic = ContainerHandle._bounded_probe_diagnostic("a" * 470 + secret)
    else:
        diagnostic = _classify_inspect_failure(
            "docker", subprocess.CompletedProcess([], 1, "", "a" * 170 + secret)
        ).detail
    assert "proxy.invalid" not in diagnostic
    assert "http://user" not in diagnostic
    assert "redacted" in diagnostic


def test_proxy_policy_never_leaves_a_name_unspecified(monkeypatch):
    from itertools import combinations

    from kew.sandbox import (
        CONTAINER_PROXY_NAMES,
        CONTROLLED_PROXY_NAMES,
        _container_proxy_environment_args,
    )

    # Every subset of the six inheritable names may be present; the four
    # always-blank names are present in every case and never inherited.
    for mode in ("none", "inherit"):
        for count in range(len(CONTAINER_PROXY_NAMES) + 1):
            for present in combinations(CONTAINER_PROXY_NAMES, count):
                for name in CONTROLLED_PROXY_NAMES:
                    monkeypatch.setenv(name, "")
                for name in CONTAINER_PROXY_NAMES:
                    monkeypatch.delenv(name, raising=False)
                for name in present:
                    monkeypatch.setenv(name, "")
                args = _container_proxy_environment_args(mode)[1::2]
                assert [arg.partition("=")[0] for arg in args] == list(
                    CONTROLLED_PROXY_NAMES
                )
                assert args == [
                    name if mode == "inherit" and name in present else f"{name}="
                    for name in CONTROLLED_PROXY_NAMES
                ]


def _assert_infrastructure_proxy_policy(argv, image, names, mode, secret):
    from kew.sandbox import CONTAINER_PROXY_NAMES

    options = argv[: argv.index(image)]
    actual = [
        options[i + 1]
        for i, arg in enumerate(options)
        if arg == "-e" and options[i + 1].partition("=")[0] in names
    ]
    assert actual == [
        name
        if mode == "inherit" and name in CONTAINER_PROXY_NAMES and name != "HTTPS_PROXY"
        else f"{name}="
        for name in names
    ]
    assert "HTTPS_PROXY=" in actual
    assert secret not in " ".join(argv)


def _assert_build_proxy_call(run, mode, names, secret, config_secret, tmp_path):
    argv = run.call_args.args[0]
    build_args = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--build-arg"]
    inherited = ["HTTP_PROXY", "no_proxy"] if mode == "inherit" else []
    assert build_args == [name if name in inherited else f"{name}=" for name in names]
    assert secret not in " ".join(argv)
    assert config_secret not in " ".join(argv)
    env = run.call_args.kwargs["env"]
    assert {name: env[name] for name in names} == {
        name: secret if name == "HTTP_PROXY" and mode == "inherit" else ""
        for name in names
    }
    assert env["DOCKER_CONFIG"] == str(tmp_path)


def _assert_build_proxy_log(caplog, mode, names):
    inherited = ["HTTP_PROXY", "no_proxy"] if mode == "inherit" else []
    records = [
        record for record in caplog.records if hasattr(record, "proxy_variables")
    ]
    assert len(records) == 1
    assert records[0].proxy_environment == mode
    assert records[0].proxy_variables == {
        "inherited": inherited,
        "blanked": [name for name in names if name not in inherited],
    }
    assert "s3cret" not in caplog.text
    assert "config-password" not in caplog.text


def _assert_contains_all(value, *members):
    assert all(member in value for member in members)


def _assert_excludes_all(value, *members):
    assert all(member not in value for member in members)


def _assert_guard_state(guard_state, tmp_path, expected):
    assert guard_state("claude-code", tmp_path) == expected


def _assert_finalized_breach(result, handle, breach):
    assert result.hard_stop == "resource_cap"
    assert handle._killed is True
    assert handle._pending_breach is None
    assert handle.resource_cap_observations == (breach,)


def _assert_matches(pattern, value):
    assert re.fullmatch(pattern, value)


def _assert_process_output(result):
    assert result.stdout or result.stderr
