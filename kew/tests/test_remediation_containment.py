"""W1.1 node 3d: the contained-execution seam for the remediation flows.

Built and tested before it has callers, so moving review and resolve onto it is
a wiring change against a tested surface rather than a rewrite and a wiring
change at once.
"""

from __future__ import annotations

from unittest.mock import PropertyMock, patch

import pytest
from support.attachment_network import PLAIN_BRIDGE, attachment_network
from support.container_runtime import runtime_present

from kew.config import DispatchConfig, SandboxConfig
from kew.remediation_containment import (
    RemediationContainment,
    resolve_remediation_containment,
)

# The stock claude-code image, read from the config default rather than
# copied — a second copy of the default is a second thing to update.
CLAUDE_IMAGE = SandboxConfig().image

# These cases are all `runtime = "docker"`, which has no certification contract
# (:func:`kew.sandbox.require_certified_boundary`), so there is no ledger for
# the decision to read. `store` is still passed explicitly: it is keyword-only
# and has no default, so a new caller cannot omit it by accident.


def _config(**sandbox: object) -> DispatchConfig:
    return DispatchConfig(sandbox=SandboxConfig(**sandbox))  # type: ignore[arg-type]


def _with_runtime(present: bool = True):
    return patch(
        "kew.remediation_containment.detect_runtime_cached",
        return_value="/usr/bin/docker" if present else None,
    )


def _with_credential(value: str = "sk-test"):
    return patch.dict("os.environ", {"ANTHROPIC_API_KEY": value})


class TestResolution:
    """Contain when possible; enforce policy and direct credential gates."""

    def test_contains_when_the_host_can(self):
        with _with_runtime(), _with_credential(), attachment_network():
            decision = resolve_remediation_containment(
                _config(enabled="auto", runtime="docker"),
                runner="claude-code",
                store=None,
            )
        assert decision.posture == "sandboxed"
        assert decision.image == CLAUDE_IMAGE
        assert decision.contained
        assert decision.reason is None

    def test_a_native_runner_is_already_contained(self):
        """Codex's own boundary applies here as much as on dispatch."""
        with _with_runtime(present=False):
            decision = resolve_remediation_containment(
                _config(enabled="auto", runtime="docker"), runner="codex", store=None
            )
        assert decision.posture == "native"
        assert decision.contained
        assert decision.image is None

    @pytest.mark.parametrize(
        ("label", "kwargs", "runtime", "fragment"),
        [
            ("no runtime", {"enabled": "auto"}, False, "not found"),
            ("opted out", {"enabled": False}, True, "enabled = false"),
        ],
    )
    def test_host_execution_names_its_specific_obstacle(
        self, label, kwargs, runtime, fragment
    ):
        """ "Uncontained" alone is not an answer an operator can act on.

        A missing runtime is theirs to fix; an unmapped image is kew's. The
        ledger has to tell them apart.
        """
        with _with_runtime(present=runtime), _with_credential():
            decision = resolve_remediation_containment(
                _config(runtime="docker", **kwargs), runner="claude-code", store=None
            )
        assert not decision.contained, label
        assert fragment in (decision.reason or ""), label

    def test_an_unmapped_image_does_not_refuse_here(self):
        """Auto mode retains host fallback for an unmapped runner."""
        with _with_runtime(), patch.dict("os.environ", {"OPENROUTER_API_KEY": "k"}):
            decision = resolve_remediation_containment(
                _config(enabled="auto", runtime="docker"), runner="pi", store=None
            )
        assert not decision.contained
        assert "[sandbox.images]" in (decision.reason or "")

    @pytest.mark.parametrize("enabled", ["auto", True])
    def test_round8_missing_direct_credential_refuses(self, enabled):
        from kew.sandbox import SandboxRuntimeUnavailable, _resolve_effective_sandbox

        with (
            _with_runtime(),
            patch("kew.sandbox.detect_runtime_cached", return_value="/fake/docker"),
            patch("kew.sandbox.resolve_effective_sandbox", _resolve_effective_sandbox),
            patch.dict("os.environ", {}, clear=True),
            pytest.raises(SandboxRuntimeUnavailable) as refusal,
        ):
            resolve_remediation_containment(
                _config(enabled=enabled, runtime="docker"),
                runner="claude-code",
                store=None,
            )
        assert refusal.value.reason == "credential_missing"

    def test_auto_and_disabled_resolution_do_not_refuse(self):
        """Preserve the historical auto and disabled behavior."""
        for runner in ("claude-code", "codex", "lemonade", "pi", "not-a-runner"):
            for enabled in ("auto", False):
                with _with_runtime(present=False):
                    decision = resolve_remediation_containment(
                        _config(enabled=enabled, runtime="docker"),
                        runner=runner,
                        store=None,
                    )
                assert isinstance(decision, RemediationContainment)


@pytest.mark.parametrize("enabled", [True, "auto"])
def test_unacknowledged_open_egress_refuses_remediation_on_the_chain(
    tmp_path, monkeypatch, enabled
):
    """Review remediation and ``kew resolve`` answer to the dispatch rule.

    Both resolve through here and record the refusal the same way, so the
    strict arm and the auto arm each refuse rather than launch or fall back.
    """
    from kew.remediation_containment import record_remediation_refusal
    from kew.run_store import SqliteRunStore
    from kew.sandbox import SandboxRuntimeUnavailable

    config = _config(enabled=enabled, runtime="docker")
    runtime_present(monkeypatch)
    with (
        _with_runtime(),
        _with_credential("credential-never-printed"),
        attachment_network(PLAIN_BRIDGE),
        pytest.raises(SandboxRuntimeUnavailable) as refused,
    ):
        resolve_remediation_containment(config, runner="claude-code", store=None)

    assert refused.value.reason == "open_egress_unacknowledged"
    assert "credential-never-printed" not in str(refused.value)
    with SqliteRunStore(str(tmp_path / "runs.db")) as store:
        record_remediation_refusal(
            store,
            config,
            refused.value,
            runner="claude-code",
            run_id="r-egress",
            run_kind="resolve",
            issue_num=7,
            branch="agent/issue-7",
        )
        [event] = store.list_audit_events(event="sandbox_resolved")
    assert event.payload["posture"] == "refused"
    assert event.payload["reason"] == "open_egress_unacknowledged"


def test_required_containment_refuses_undeclared_credential():
    from kew.sandbox import SandboxCredentialUndeclared

    with (
        _with_runtime(),
        patch("kew.sandbox.detect_runtime_cached", return_value="docker"),
        patch("kew.sandbox.runner_credential_env_vars", return_value=()),
        patch(
            "kew.remediation_containment.runner_credential_env_vars", return_value=()
        ),
        pytest.raises(SandboxCredentialUndeclared) as refused,
    ):
        resolve_remediation_containment(
            _config(enabled=True), runner="claude-code", store=None
        )
    assert refused.value.reason == "credential_undeclared"
    assert refused.value.runtime == "docker"
    assert refused.value.image == CLAUDE_IMAGE


@pytest.mark.parametrize("runner", ["claude-code", "pi", "lemonade"])
def test_required_containment_explicit_exception_retains_host_fallback(runner):
    with _with_runtime(present=False):
        decision = resolve_remediation_containment(
            _config(enabled=True, allow_uncontained_flows=True),
            runner=runner,
            store=None,
        )
    assert decision.posture == "uncontained_flow"
    assert not decision.contained
    assert decision.reason


@pytest.mark.parametrize("posture", ["host", "uncontained", "native", "sandboxed"])
@pytest.mark.parametrize("flow", ["dispatch", "loop command verification"])
def test_shared_posture_writer_does_not_consult_remediation_policy(posture, flow):
    from kew.sandbox import attest_flow_posture

    with (
        patch.object(
            SandboxConfig,
            "uncontained_flows_allowed",
            new_callable=PropertyMock,
            side_effect=AssertionError(
                "ordinary routes must not read remediation policy"
            ),
        ),
        patch("kew.audit.emit") as emit,
    ):
        attest_flow_posture(
            None,
            flow=flow,
            runner="claude-code",
            config=SandboxConfig(enabled=False),
            posture=posture,
        )
    assert emit.call_args.kwargs["payload"]["admission"] == (
        "dangerously_skip_containment" if posture == "uncontained" else "policy"
    )


def _egress_gate_open(module: str):
    """Pass the OpenShell egress-certification gate where ``module`` reads it.

    It runs in front of the launch-path gate these tests assert, and has its
    own refusal tests in ``tests/test_openshell_certification.py``.
    """
    return patch(
        f"{module}.require_certified_boundary",
        lambda config, *, runner, store: None,
    )
