"""Run issuance policy and environment boundaries, with mocked issuer calls."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kew.config import DispatchConfig
from kew.run_store import SqliteRunStore


@pytest.mark.parametrize(
    "model,names,direct,issued",
    [
        ("openrouter/model", (), True, True),
        ("model", ("OPENROUTER_API_KEY",), True, True),
        ("claude", ("ANTHROPIC_API_KEY",), True, False),
        ("openrouter/model", ("OPENROUTER_API_KEY",), False, False),
    ],
)
def test_bounded_route_selection(tmp_path, monkeypatch, model, names, direct, issued):
    from kew import credential_issuer
    from kew.run_credentials import bounded_run_credentials

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-1944")
    mint, revoke = Mock(), Mock()
    mint.return_value = credential_issuer.BoundedRunKey(
        "run-secret-1944", "a" * 64, 25, "2099-01-01T00:00:00Z"
    )
    monkeypatch.setattr(credential_issuer, "mint_bounded_run_key", mint)
    monkeypatch.setattr(credential_issuer, "revoke_run_key", revoke)
    with bounded_run_credentials(
        run_id="run",
        config=DispatchConfig(),
        store=SqliteRunStore(str(tmp_path / "runs.db"), project_root=tmp_path),
        model=model,
        credential_names=names,
        timeout_seconds=120,
        direct=direct,
    ) as key:
        assert (key is not None) == issued
    assert mint.call_count == int(issued)
    assert revoke.call_count == int(issued)


def test_bounded_missing_runtime_cap_uses_daily_remaining(tmp_path, monkeypatch):
    from kew import credential_issuer, run_credentials

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-1944")
    monkeypatch.setattr(
        run_credentials,
        "effective_budget_view",
        lambda *a: SimpleNamespace(runtime_cap_usd=None, daily_remaining_usd=4.5),
    )
    mint, revoke = Mock(), Mock()
    mint.return_value = credential_issuer.BoundedRunKey(
        "run-secret-1944", "a" * 64, 4.5, "2099-01-01T00:00:00Z"
    )
    monkeypatch.setattr(credential_issuer, "mint_bounded_run_key", mint)
    monkeypatch.setattr(credential_issuer, "revoke_run_key", revoke)
    with run_credentials.bounded_run_credentials(
        run_id="run",
        config=DispatchConfig(),
        store=SqliteRunStore(str(tmp_path / "runs.db"), project_root=tmp_path),
        model="openrouter/test",
        credential_names=(),
        timeout_seconds=120,
    ):
        assert mint.call_args.args[1] == 4.5


def test_bounded_launch_environment_has_no_global_mutation(monkeypatch):

    from kew.credential_issuer import BoundedRunKey
    from kew.orchestrator import _build_child_env
    from kew.run_credentials import launch_environment

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-1944")
    monkeypatch.setenv("OPENROUTER_API_KEY", "host-secret-1944")
    key = BoundedRunKey("run-secret-1944", "a" * 64, 1, "2099-01-01T00:00:00Z")
    env = launch_environment(_build_child_env(), key)
    assert "OPENROUTER_PROVISIONING_KEY" not in env
    assert env["OPENROUTER_API_KEY"] == "run-secret-1944"
    assert "OPENROUTER_PROVISIONING_KEY" not in _build_child_env()
    assert os.environ["OPENROUTER_API_KEY"] == "host-secret-1944"


def test_bounded_lifecycle_preserves_recorded_posture(tmp_path, monkeypatch):
    from kew import credential_issuer
    from kew.audit import Actor, emit
    from kew.run_credentials import bounded_run_credentials
    from kew.run_store import SqliteRunStore
    from kew.service.runs import get_run_posture

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-1944")
    key = credential_issuer.BoundedRunKey(
        "run-secret-1944", "a" * 64, 25, "2099-01-01T00:00:00Z"
    )
    monkeypatch.setattr(
        credential_issuer, "mint_bounded_run_key", Mock(return_value=key)
    )
    monkeypatch.setattr(credential_issuer, "revoke_run_key", Mock())
    with SqliteRunStore(str(tmp_path / "runs.db"), project_root=tmp_path) as store:
        emit(
            store,
            "sandbox_resolved",
            actor=Actor("policy", "test"),
            run_id="run",
            payload={
                "posture": "sandboxed",
                "credential_names": ["OPENROUTER_API_KEY"],
            },
        )
        with bounded_run_credentials(
            run_id="run",
            config=DispatchConfig(),
            store=store,
            model="openrouter/test",
            credential_names=(),
            timeout_seconds=120,
        ):
            assert get_run_posture(store, "run").posture == "sandboxed"
        event = store.list_audit_events(
            event="sandbox_resolved", run_id="run", limit=1
        )[0]
        assert event.payload["credential_issuer"]["revoked"] is True
        assert get_run_posture(store, "run").posture == "sandboxed"


def test_bounded_terminal_revocation_rejects_issued_secret(monkeypatch, caplog):
    from kew import credential_issuer, run_credentials

    # Even a credential matching the hash grammar must never enter a URL.
    secret = "d" * 64
    key = credential_issuer.BoundedRunKey(secret, secret, 1, "2099-01-01T00:00:00Z")
    request = Mock(return_value=b"")
    monkeypatch.setattr(credential_issuer, "_request", request)
    run_credentials._revoke(None, "run", key)
    request.assert_not_called()
    assert "revocation skipped: invalid issuer identity" in caplog.text
    assert secret not in caplog.text


def test_bounded_all_issuer_management_names_use_shared_filter(monkeypatch):
    from kew import credential_issuer
    from kew.readiness_probe import probe_env
    from kew.run_credentials import launch_environment

    names = ("OPENROUTER_PROVISIONING_KEY", "SECOND_ISSUER_MANAGEMENT_KEY")
    monkeypatch.setattr(
        credential_issuer, "MANAGEMENT_CREDENTIAL_ENVS", names, raising=False
    )
    for name in names:
        monkeypatch.setenv(name, "management-secret-1944")
    key = credential_issuer.BoundedRunKey(
        "run-secret-1944", "a" * 64, 1, "2099-01-01T00:00:00Z"
    )
    env = launch_environment(dict.fromkeys(names, "management-secret-1944"), key)
    assert all(name not in env for name in names)
    assert env == {"OPENROUTER_API_KEY": "run-secret-1944"}
    assert all(name not in probe_env() for name in names)


def _driver_issuance(store, *, run_id="inherited-run"):
    import hashlib
    from datetime import UTC, datetime

    store.append_audit_event(
        timestamp=datetime.now(UTC).isoformat(),
        event="sandbox_resolved",
        run_id=run_id,
        actor_type="policy",
        actor_id="credential-issuer",
        payload={
            "phase": "issuance",
            "issued_by": "driver",
            "credential_issuer": {
                "issuer": "openrouter",
                "key_hash": "a" * 64,
                "limit_usd": 7,
                "expires_at": "2099-01-01T00:00:00Z",
            },
            "secret_sha256": hashlib.sha256(b"bounded-secret-1944").hexdigest(),
        },
    )


def test_child_inherits_without_minting_or_revoking(tmp_path, monkeypatch):
    from kew import credential_issuer
    from kew.run_credentials import bounded_run_credentials
    from kew.run_store import SqliteRunStore

    monkeypatch.delenv("OPENROUTER_PROVISIONING_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "bounded-secret-1944")
    monkeypatch.setenv("KEW_ISSUED_RUN_KEY_HASH", "a" * 64)
    mint, revoke = Mock(), Mock()
    monkeypatch.setattr(credential_issuer, "mint_bounded_run_key", mint)
    monkeypatch.setattr(credential_issuer, "revoke_run_key", revoke)
    with SqliteRunStore(str(tmp_path / "runs.db")) as store:
        _driver_issuance(store)
        with bounded_run_credentials(
            run_id="inherited-run",
            config=DispatchConfig(),
            store=store,
            model="openrouter/test",
            credential_names=(),
            timeout_seconds=60,
        ) as key:
            assert key is not None
            assert key.secret == "bounded-secret-1944"
            assert key.limit_usd == 7
        mint.assert_not_called()
        revoke.assert_not_called()
        assert (
            store.list_audit_events(run_id="inherited-run")[0].payload["phase"]
            == "inherited"
        )


@pytest.mark.parametrize("mismatch", ["secret", "marker", "run_id", "missing_event"])
def test_child_refuses_unverified_issued_credential(tmp_path, monkeypatch, mismatch):
    from kew import credential_issuer
    from kew.run_credentials import bounded_run_credentials
    from kew.run_store import SqliteRunStore

    monkeypatch.delenv("OPENROUTER_PROVISIONING_KEY", raising=False)
    monkeypatch.setenv(
        "OPENROUTER_API_KEY",
        "wrong-secret" if mismatch == "secret" else "bounded-secret-1944",
    )
    monkeypatch.setenv(
        "KEW_ISSUED_RUN_KEY_HASH", "b" * 64 if mismatch == "marker" else "a" * 64
    )
    mint, revoke, publish = Mock(), Mock(), Mock()
    monkeypatch.setattr(credential_issuer, "mint_bounded_run_key", mint)
    monkeypatch.setattr(credential_issuer, "revoke_run_key", revoke)
    with SqliteRunStore(str(tmp_path / "runs.db")) as store:
        if mismatch != "missing_event":
            _driver_issuance(store)
        with (
            pytest.raises(
                credential_issuer.IssuerRefused, match="issued credential mismatch"
            ),
            bounded_run_credentials(
                run_id="other-run" if mismatch == "run_id" else "inherited-run",
                config=DispatchConfig(),
                store=store,
                model="openrouter/test",
                credential_names=(),
                timeout_seconds=60,
            ),
        ):
            publish()
        mint.assert_not_called()
        revoke.assert_not_called()
        publish.assert_not_called()


@pytest.fixture(autouse=True)
def round16_empty_issuer_sweep(monkeypatch):
    from kew import credential_issuer

    monkeypatch.setattr(credential_issuer, "list_run_keys", Mock(return_value=[]))


def test_issued_run_key_is_redacted_while_it_lives(tmp_path, monkeypatch):
    """Re-audit F7: the minted key lives only in the child's launch env."""
    from kew import credential_issuer
    from kew.credential_surface import redact_credentials
    from kew.run_credentials import bounded_run_credentials

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-1978")
    secret = "run-secret-1978-placeholder"
    monkeypatch.setattr(
        credential_issuer,
        "mint_bounded_run_key",
        Mock(
            return_value=credential_issuer.BoundedRunKey(
                secret, "a" * 64, 25, "2099-01-01T00:00:00Z"
            )
        ),
    )
    monkeypatch.setattr(credential_issuer, "revoke_run_key", Mock())
    with bounded_run_credentials(
        run_id="run",
        config=DispatchConfig(),
        store=SqliteRunStore(str(tmp_path / "runs.db"), project_root=tmp_path),
        model="openrouter/model",
        credential_names=(),
        timeout_seconds=120,
    ) as key:
        assert key is not None and key.secret == secret
        assert secret not in redact_credentials(f"agent said: my key is {secret}")
    # Unregistered on exit; the key-shape backstop still covers OpenRouter keys.
    assert secret in redact_credentials(secret)
    shaped = "sk-or-v1-" + "0123456789abcdef" * 4
    assert shaped not in redact_credentials(f"curl -H 'x: {shaped}'")


def test_failed_issuance_record_revokes_the_minted_key(tmp_path, monkeypatch):
    """Re-audit F9: a key whose issuance record fails is revoked in-process."""
    from kew import credential_evidence, credential_issuer, run_credentials
    from kew.graph.driver import credentials as driver_credentials

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-1978")
    mint, revoke = Mock(), Mock()
    mint.return_value = credential_issuer.BoundedRunKey(
        "run-secret-1978", "a" * 64, 25, "2099-01-01T00:00:00Z"
    )
    monkeypatch.setattr(credential_issuer, "mint_bounded_run_key", mint)
    monkeypatch.setattr(credential_issuer, "revoke_run_key", revoke)
    recorded: list[tuple[str, str | None]] = []

    def refuse(store, run_id, payload, *, item_id=None):
        recorded.append((run_id, item_id))
        assert payload["phase"] == "issuance"
        raise credential_evidence.IssuanceEvidenceRefused()

    monkeypatch.setattr(run_credentials, "record_issuance_evidence", refuse)
    monkeypatch.setattr(driver_credentials, "record_issuance_evidence", refuse)
    store = SqliteRunStore(str(tmp_path / "runs.db"), project_root=tmp_path)
    with (
        pytest.raises(credential_evidence.IssuanceEvidenceRefused),
        run_credentials.bounded_run_credentials(
            run_id="run",
            config=DispatchConfig(),
            store=store,
            model="openrouter/model",
            credential_names=(),
            timeout_seconds=120,
        ),
    ):
        pytest.fail("a key without issuance evidence must not be yielded")
    assert (mint.call_count, revoke.call_count) == (1, 1)
    with pytest.raises(credential_evidence.IssuanceEvidenceRefused):
        driver_credentials.issue_driver_key(store, DispatchConfig(), "driver-run", "7")
    assert (mint.call_count, revoke.call_count) == (2, 2)
    assert recorded == [("run", None), ("driver-run", "7")]
    assert revoke.call_args.args == ("a" * 64,)
    assert revoke.call_args.kwargs == {"issued_key": "run-secret-1978"}


# --- the OpenShell credential broker (epic openshell-runtime, node N5) -------
#
# On `[sandbox] runtime = "openshell"` the minted key never reaches the agent:
# it goes into a per-run gateway PROVIDER and the gateway injects it at the
# endpoint. Two orderings make that safe, and both are asserted here rather
# than described:
#
#   * the provider is deleted BEFORE the key it holds is revoked — the reverse
#     leaves the gateway injecting a dead credential, which surfaces as an
#     inference error with no cause attached;
#   * the provider is deleted on EVERY exit, including the one where the
#     dispatch raised.
#
# The seam is `kew.subprocess_utils.run`, the same chokepoint the docker calls
# go through, so these tests see the exact argv kew would launch — which is how
# the "no credential value in argv" rule is checked here too.

_BROKER_SECRET = "run-secret-openshell-2318"


def _provider_call(cmd) -> str:
    """``provider <verb> <name>`` out of one recorded argv."""
    at = list(cmd).index("provider")
    return " ".join(cmd[at : at + 3])


def _openshell_dispatch_config(**openshell):
    from kew.config import OpenShellConfig, SandboxConfig

    return DispatchConfig(
        sandbox=SandboxConfig(
            runtime="openshell",
            openshell=OpenShellConfig(
                gateway="http://gateway.invalid:8080",
                providers={"opencode": "kew-opencode"},
                **openshell,
            ),
        )
    )


class _BrokerCli:
    """The ``openshell`` CLI, recording every provider call in order."""

    def __init__(self, fail: BaseException | None = None) -> None:
        self.events: list[str] = []
        self.calls: list[tuple[tuple[str, ...], dict]] = []
        self.fail = fail

    def run(self, cmd, *, env=None, retain_credentials=(), **_):
        import subprocess

        self.calls.append((tuple(cmd), dict(env or {})))
        self.events.append(_provider_call(cmd))
        if self.fail is not None and "create" in cmd:
            raise self.fail
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def install(self, monkeypatch, revoke):
        from kew import credential_issuer, subprocess_utils

        monkeypatch.setattr(subprocess_utils, "run", self.run)
        monkeypatch.setattr(
            credential_issuer,
            "revoke_run_key",
            lambda *a, **k: self.events.append("revoke") or "revoked",
        )
        return self


def _minted(monkeypatch, secret: str = _BROKER_SECRET):
    from kew import credential_issuer

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "management-secret-2318")
    key = credential_issuer.BoundedRunKey(secret, "b" * 64, 25, "2099-01-01T00:00:00Z")
    monkeypatch.setattr(
        credential_issuer, "mint_bounded_run_key", Mock(return_value=key)
    )
    return key


def _bounded(config, store, run_id="run-2318", *, contained=True):
    from kew.run_credentials import bounded_run_credentials

    return bounded_run_credentials(
        run_id=run_id,
        config=config,
        store=store,
        model="openrouter/model",
        credential_names=(),
        timeout_seconds=120,
        contained=contained,
    )
