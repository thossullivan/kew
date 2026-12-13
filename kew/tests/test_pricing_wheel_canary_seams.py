"""Boundary tests for pricing, budgets, key clamping, wheel diagnostics, and canary."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from kew import (
    approval,
    budget,
    canary,
    canary_live,
    cli,
    credential_issuer,
    dispatch_core,
    dispatch_sandbox,
    model_catalog,
    model_eol_snapshot,
    pricing,
    provenance,
    report_export,
    run_credentials,
    sandbox,
    subprocess_utils,
)
from kew.cli import doctor
from kew.config import DispatchConfig
from kew.run_store import RunRecord, SqliteRunStore
from kew.runners.protocol import (
    RUN_TOTALS_KEY,
    ResultClassification,
    RunTotals,
    StreamEvent,
)


def _run_record(
    run_id: str,
    *,
    issue_num: int = 10,
    item_id: str | None = None,
    model: str = "openrouter/anthropic/claude-sonnet-4-6",
    complexity: str = "medium",
    status: str = "success",
    accounting_status: str | None = None,
    estimated_cost_usd: float = 0.0,
) -> RunRecord:
    now = datetime.now(UTC)
    return RunRecord(
        run_id=run_id,
        issue_num=issue_num,
        item_id=item_id,
        branch=f"agent/issue-{issue_num}",
        model=model,
        complexity=complexity,
        status=status,
        exit_code=0 if status == "success" else 1,
        error_category="",
        started_at=now,
        finished_at=now,
        accounting_status=accounting_status,
        estimated_cost_usd=estimated_cost_usd,
    )


def test_fx_openrouter_pricing_cache_multipliers_and_switchyard_reported_model() -> (
    None
):
    assert "fx" in model_catalog.RUNNERS
    model = "openrouter/anthropic/claude-sonnet-4-6"
    assert pricing.infer_provider(model) == "anthropic"
    assert pricing.is_priced_model(model) is True

    cost = pricing.estimate_cost(
        model,
        input_tokens=100_000,
        output_tokens=10_000,
        cache_read_tokens=1_000_000,
        overrides={model: (3.0, 15.0)},
    )
    assert cost == pytest.approx(0.75, rel=1e-4)

    entries = {
        row.id: model_eol_snapshot.LifecycleEntry(
            status=row.status,
            provider=row.provider,
            shutdown=row.shutdown,
            replacement=row.replacement,
        )
        for row in model_eol_snapshot.catalog_lifecycle_rows()
    }
    assert model_eol_snapshot.missing_registry_rows([model], entries) == []

    telemetry = dispatch_sandbox._SandboxTelemetry(
        input_tokens=100_000,
        output_tokens=10_000,
        reported_model="claude-sonnet-4-6",
        from_result_event=False,
    )
    stored = _run_record("run-sw-1", model="switchyard/general")
    dispatch_sandbox._apply_terminal_telemetry(
        stored, telemetry, "switchyard/general", None
    )
    assert stored.estimated_cost_usd > 0.0
    assert stored.accounting_status != "unreconciled"


def test_approval_and_breaker_ignore_unreconciled_killed_and_zero_cost_rows(
    tmp_path: Path,
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        model = "openrouter/anthropic/claude-sonnet-4-6"
        for i in range(4):
            store.save(
                _run_record(
                    f"run-unrec-{i}",
                    model=model,
                    status="success",
                    accounting_status="unreconciled",
                    estimated_cost_usd=0.05,
                )
            )
            store.save(
                _run_record(
                    f"run-killed-{i}",
                    model=model,
                    status="killed",
                    estimated_cost_usd=0.0,
                )
            )
        config = DispatchConfig()
        config.budget.per_issue_usd = 15.0
        est = approval.estimate_dispatch_cost(
            store, complexity="medium", model=model, budget=config.budget
        )
        assert est.usd == pytest.approx(15.0)
        assert store.median_cost_for_bucket(model, "medium", "dispatch") == (None, 0)

        for i in range(3):
            store.save(
                _run_record(
                    f"run-real-{i}",
                    model=model,
                    status="success",
                    estimated_cost_usd=2.0 + i,
                )
            )
        est2 = approval.estimate_dispatch_cost(
            store, complexity="medium", model=model, budget=config.budget
        )
        assert est2.usd == pytest.approx(3.0)
    finally:
        store.close()


def test_mint_run_credential_clamps_to_item_daily_and_weekly_remaining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db", project_root=tmp_path)
    try:
        store.save(
            _run_record(
                "run-spent-item",
                issue_num=0,
                item_id="SFD-9",
                estimated_cost_usd=1.4,
            )
        )
        config = DispatchConfig()
        config.agent.max_budget_usd = 25.0
        config.budget.per_issue_usd = 2.0
        config.budget.daily_usd = 50.0
        config.budget.weekly_usd = 200.0

        limit = run_credentials._clamped_credential_limit(
            config, store, limit_usd=None, issue_num=None, item_id="SFD-9"
        )
        assert limit == pytest.approx(0.6)

        config.budget.daily_usd = 1.6
        limit_daily = run_credentials._clamped_credential_limit(
            config, store, limit_usd=None, issue_num=None, item_id="SFD-9"
        )
        assert limit_daily == pytest.approx(0.2)

        config.budget.weekly_usd = 1.5
        limit_weekly = run_credentials._clamped_credential_limit(
            config, store, limit_usd=None, issue_num=None, item_id="SFD-9"
        )
        assert limit_weekly == pytest.approx(0.1)

        config.budget.per_issue_usd = 1.0
        with pytest.raises(credential_issuer.IssuerRefused):
            run_credentials._clamped_credential_limit(
                config, store, limit_usd=None, issue_num=None, item_id="SFD-9"
            )
    finally:
        store.close()


def test_openrouter_direct_fx_rejects_raw_fx_key_and_requires_provisioning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_PROVISIONING_KEY", raising=False)
    monkeypatch.setenv("KEW_FX_API_KEY", "fx-key-" + "k" * 24)
    model = "openrouter/anthropic/claude-sonnet-4-6"

    assert (
        sandbox._injected_credentials(("KEW_FX_API_KEY",), direct=True, model=model)
        == ()
    )
    assert sandbox._injected_credentials(
        ("KEW_FX_API_KEY",), direct=True, model="custom-model"
    ) == ("KEW_FX_API_KEY",)

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "or-prov-" + "p" * 24)
    assert sandbox._injected_credentials(
        ("KEW_FX_API_KEY",), direct=True, model=model
    ) == ("KEW_FX_API_KEY",)


def test_wheel_provenance_image_diagnostics_and_logo_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_pkg = (
        tmp_path
        / ".venv"
        / "lib"
        / "python3.13"
        / "site-packages"
        / "kew"
        / "provenance.py"
    )
    site_pkg.parent.mkdir(parents=True)
    site_pkg.write_text("")
    monkeypatch.setattr(provenance, "__file__", str(site_pkg))
    info = provenance.orchestrator_provenance()
    assert info["orchestrator_commit"] is None
    assert info["orchestrator_dirty"] is None

    pinned_fx = "kew-agent-fx:docker-" + "a" * 12
    assert (
        doctor._image_fix("docker", pinned_fx, "fx") == "kew sandbox build --runner fx"
    )
    assert (
        sandbox._stale_image_remediation("docker", pinned_fx, "fx")
        == "Rebuild: kew sandbox build --runner fx"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        '#!/bin/sh\nprintf \'[{"Id":"sha256:'
        + "1" * 64
        + '","Config":{"Labels":{}}}]\\n\'\n'
    )
    fake_docker.chmod(0o755)
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "docker", str(fake_docker))
    problem = doctor._check_route_image(
        DispatchConfig().sandbox, "fx", pinned_fx, "docker"
    )
    assert problem is not None and "pinned-inputs" in problem

    assert report_export._default_logo_path().name == "favicon.svg"


def test_canary_record_enforces_private_dir_and_reduce_run_folds_run_totals(
    tmp_path: Path,
) -> None:
    assert "fx" in canary.CONTRACTS
    assert cli._canary_runner("fx").name == "fx"

    world_dir = tmp_path / "open-dir"
    world_dir.mkdir(mode=0o755)
    os.chmod(world_dir, 0o755)
    with pytest.raises(canary_live.CanaryRecordError):
        cli._canary_record(str(world_dir), "fx", ["{}"])
    with pytest.raises(canary_live.CanaryRecordError):
        canary_live._write_resume_record(str(world_dir), ["{}"])

    private_dir = tmp_path / "private-dir"
    private_dir.mkdir(mode=0o700)
    os.chmod(private_dir, 0o700)
    cli._canary_record(str(private_dir), "fx", ['{"type":"result"}'])
    canary_live._write_resume_record(str(private_dir), ['{"type":"result"}'])
    assert stat.S_IMODE((private_dir / "fx.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((private_dir / "codex-resume.jsonl").stat().st_mode) == 0o600

    totals = RunTotals(
        input_tokens=1200,
        output_tokens=300,
        cache_creation_tokens=50,
        cache_read_tokens=400,
        cost_usd=0.42,
        model="claude-sonnet-4-6",
    )
    events = [
        StreamEvent(
            event_type="result", raw_line="{}", metadata={RUN_TOTALS_KEY: totals}
        ),
    ]
    fields = canary.reduce_run(events, ResultClassification(category=""))
    assert fields.input_tokens == 1200
    assert fields.output_tokens == 300
    assert fields.cache_creation_tokens == 50
    assert fields.cache_read_tokens == 400
    assert fields.native_cost_usd == pytest.approx(0.42)
    assert fields.model == "claude-sonnet-4-6"


def test_dotted_openrouter_slug_cache_multipliers_and_switchyard_override() -> None:
    dotted = "openrouter/anthropic/claude-sonnet-4.6"
    assert (
        pricing.resolve_pricing_key(dotted, pricing.catalog_pricing())
        == "claude-sonnet-4-6"
    )
    entries = {
        row.id: model_eol_snapshot.LifecycleEntry(
            status=row.status,
            provider=row.provider,
            shutdown=row.shutdown,
            replacement=row.replacement,
        )
        for row in model_eol_snapshot.catalog_lifecycle_rows()
    }
    assert model_eol_snapshot.missing_registry_rows([dotted], entries) == []

    opus_dotted = "openrouter/anthropic/claude-opus-5.5"
    params = pricing.get_model_cache_params(opus_dotted, "anthropic")
    assert params.read_mult == pytest.approx(0.05)
    assert pricing.estimate_cost(
        opus_dotted,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=1_000_000,
    ) == pytest.approx(0.20)

    override = {"switchyard/general": (1.0, 2.0)}
    assert (
        dispatch_sandbox._pricing_model_for_telemetry(
            "switchyard/general", "claude-sonnet-4-6", override
        )
        == "switchyard/general"
    )

    telemetry = dispatch_sandbox._SandboxTelemetry(
        input_tokens=100_000,
        output_tokens=10_000,
        reported_model="claude-sonnet-4-6",
        from_result_event=False,
    )
    planned = dispatch_sandbox._planned_bound_usd(telemetry, "switchyard/general", None)
    assert planned is not None and planned > 0.0


def test_pr_subject_budget_isolation_force_budget_and_duck_typed_approval(
    tmp_path: Path,
) -> None:
    model = "openrouter/anthropic/claude-sonnet-4-6"

    class _DuckStore:
        def list_all(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    complexity="medium",
                    model=model,
                    status="success",
                    estimated_cost_usd=2.0 + i,
                )
                for i in range(3)
            ]

    config = DispatchConfig()
    config.budget.per_issue_usd = 15.0
    duck_est = approval.estimate_dispatch_cost(
        _DuckStore(),  # type: ignore[arg-type]
        complexity="medium",
        model=model,
        budget=config.budget,
    )
    assert duck_est.usd == pytest.approx(3.0)

    assert dispatch_core._credential_budget_scope("adversarial_review", 42, "42") == (
        None,
        None,
    )
    assert dispatch_sandbox._sandbox_credential_scope(
        "review_remediation", 42, "42"
    ) == (None, None)
    assert dispatch_sandbox._sandbox_credential_scope("dispatch", 42, "42") == (
        42,
        "42",
    )

    store = SqliteRunStore(tmp_path / "runs.db", project_root=tmp_path)
    try:
        store.save(
            _run_record(
                "run-disp-1",
                issue_num=0,
                item_id="SFD-9",
                estimated_cost_usd=1.4,
            )
        )
        review_row = _run_record(
            "run-rev-1",
            issue_num=0,
            item_id="SFD-9",
            estimated_cost_usd=5.0,
        )
        review_row.run_kind = "adversarial_review"
        store.save(review_row)

        view = budget.effective_budget_view(config, store, None, item_id="SFD-9")
        assert view.issue_spent_usd == pytest.approx(1.4)
        assert view.daily_spent_usd == pytest.approx(6.4)

        config.agent.max_budget_usd = 25.0
        config.budget.per_issue_usd = 1.0
        config.budget.daily_usd = 5.0
        config.budget.weekly_usd = 20.0
        with pytest.raises(credential_issuer.IssuerRefused):
            run_credentials._clamped_credential_limit(
                config,
                store,
                limit_usd=None,
                issue_num=None,
                item_id="SFD-9",
                force_budget=False,
            )
        forced = run_credentials._clamped_credential_limit(
            config,
            store,
            limit_usd=None,
            issue_num=None,
            item_id="SFD-9",
            force_budget=True,
        )
        assert forced == pytest.approx(1.0)
    finally:
        store.close()


def test_canary_upfront_record_validation_fx_stdin_cleanup_and_switchyard_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world_dir = tmp_path / "open-dir"
    world_dir.mkdir(mode=0o755)
    os.chmod(world_dir, 0o755)

    with pytest.raises(typer.Exit) as exc_info:
        cli.canary(
            runners=["fx"],
            json_output=False,
            record=str(world_dir),
            model="",
            exercise_resume=False,
        )
    assert exc_info.value.exit_code == 2

    resume_outcome = canary_live.run_codex_resume_canary(
        "gpt-5", DispatchConfig(), record_dir=str(world_dir)
    )
    assert resume_outcome.ran is False
    assert "0700" in resume_outcome.reason

    sw_config = DispatchConfig()
    sw_config.inference_transport.mode = "switchyard"
    sw_outcome = cli._run_requested_canary(
        "fx",
        sw_config,
        model_override="",
        exercise_resume=False,
        record_dir=None,
    )
    assert sw_outcome.ran is False
    assert "resume" in sw_outcome.reason.lower()

    stdin_capture = tmp_path / "stdin.txt"
    fx_home_capture = tmp_path / "fx_home.txt"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_fx = bin_dir / "fx"
    fake_fx.write_text(
        "#!/bin/sh\n"
        f'cat > "{stdin_capture}"\n'
        f'printf "%s" "$FX_HOME" > "{fx_home_capture}"\n'
        'printf \'{"type":"run_done","usage":{"input_tokens":12,'
        '"output_tokens":4},"model":"claude-sonnet-4-6"}\\n\'\n'
    )
    fake_fx.chmod(0o755)
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "fx", str(fake_fx))
    monkeypatch.setenv("KEW_FX_API_KEY", "fx-key-" + "k" * 24)

    fx_runner = cli._canary_runner("fx")
    outcome, couldnt = cli._run_one_canary(
        fx_runner,
        "openrouter/anthropic/claude-sonnet-4-6",
        DispatchConfig(),
        record_dir=None,
    )
    assert couldnt is False
    assert outcome.ran is True
    assert stdin_capture.read_text().strip() == cli._CANARY_PROMPT
    recorded_fx_home = Path(fx_home_capture.read_text())
    assert recorded_fx_home.name.startswith("kew-fx-home-") or recorded_fx_home != Path(
        ""
    )
    assert not recorded_fx_home.exists()
