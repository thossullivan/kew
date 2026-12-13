"""Boundary tests for serve Host allowlist, pseudo-epic holds, fx health, and SSE."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from kew.config import DispatchConfig
from kew.run_store import RunRecord, SqliteRunStore
from kew.serve.app import create_app
from kew.serve.security import allowed_hosts
from kew.serve.sse import _drain, event_stream
from kew.service.dispatch_plan import RouteResolver, resolve_dispatch_plan
from kew.service.health import (
    ENV_SURFACE,
    HealthProbes,
    ProbeCache,
    assemble_health,
)
from kew.service.models import DashboardRowDTO
from kew.service.needs_you import needs_you_by_epic, needs_you_without_epic


def test_allowed_hosts_admits_extra_origins_for_tls_proxy(tmp_path: Path) -> None:
    hosts = allowed_hosts(
        "127.0.0.1",
        8765,
        True,
        extra_origins=[
            "https://kew.example.com",
            "https://alt.example.com:8443",
            "https://default443.example.com:443",
            "http://default80.example.com:80",
        ],
    )
    assert "kew.example.com" in hosts
    assert "alt.example.com:8443" in hosts
    assert "alt.example.com" not in hosts
    assert "default443.example.com" in hosts
    assert "default443.example.com:443" in hosts
    assert "default80.example.com" in hosts

    db = tmp_path / "dispatch.db"
    SqliteRunStore(str(db)).close()

    @contextmanager
    def store_factory():
        with SqliteRunStore(str(db)) as store:
            yield store

    app = create_app(
        store_factory,
        tmp_path,
        config=DispatchConfig(),
        token="test-token-value",
        bind_host="127.0.0.1",
        bind_port=8765,
        expose=True,
        extra_origins=["https://kew.example.com"],
    )
    client = TestClient(app)
    ok_resp = client.get("/api/auth/me", headers={"Host": "kew.example.com"})
    assert ok_resp.status_code != 403
    bad_resp = client.get("/api/auth/me", headers={"Host": "evil.example.com"})
    assert bad_resp.status_code == 403


def test_standalone_review_holds_count_in_no_epic_bucket() -> None:
    rows = [
        DashboardRowDTO(
            type="budget_hold",
            consequence="waiting",
            reason="review_rounds_exhausted",
            primary_action="approve",
            item_id="external-pr-412",
            epic_ref="standalone-review",
            command="kew epic unhold standalone-review external-pr-412",
        ),
        DashboardRowDTO(
            type="budget_hold",
            consequence="waiting",
            reason="budget_exceeded",
            primary_action="approve",
            item_id="12",
            epic_ref="epic-real",
            command="kew epic unhold epic-real 12",
        ),
    ]
    assert needs_you_by_epic(rows) == {"epic-real": 1}
    assert needs_you_without_epic(rows) == 1
    assert rows[0].command == "kew epic unhold standalone-review external-pr-412"


def test_health_and_dispatch_plan_agree_on_fx_switchyard_openrouter_and_mixed_runners(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    assert any(name == "OPENROUTER_PROVISIONING_KEY" for name, _, _ in ENV_SURFACE)

    monkeypatch.delenv("KEW_FX_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_PROVISIONING_KEY", raising=False)
    monkeypatch.setattr("kew.sandbox.detect_runtime_cached", lambda _sb: "docker")

    switchyard_cfg = DispatchConfig.model_validate(
        {
            "agent": {"runner": "fx", "model": "openrouter/openai/gpt-5"},
            "inference_transport": {
                "mode": "switchyard",
                "switchyard": {
                    "endpoint": "http://127.0.0.1:8790",
                    "route": "default",
                    "expected_version": "0.1.0",
                },
            },
            "sandbox": {"enabled": True, "runtime": "docker"},
        }
    )
    probes_empty = ProbeCache(
        HealthProbes(
            runtime_present=lambda name: name == "docker",
            image_present=lambda _rt, _ref: True,
            env_set=lambda _name: False,
        )
    )
    with SqliteRunStore(str(tmp_path / "sw.db")) as store:
        health_sw = assemble_health(store, switchyard_cfg, cache=probes_empty)
    default_lane = next(
        lane for lane in health_sw["posture"] if lane["lane"] == "default"
    )
    assert default_lane["contained"] is True
    assert default_lane["posture"] == "sandboxed"
    assert default_lane["console_refusal"] is None
    fx_img = next(i for i in health_sw["images"] if i["runner"] == "fx")
    assert fx_img["source"] == "default"

    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "or-prov-" + "q" * 20)
    direct_fx_cfg = DispatchConfig.model_validate(
        {
            "agent": {"runner": "fx", "model": "openrouter/openai/gpt-5"},
            "sandbox": {"enabled": True, "runtime": "docker"},
        }
    )
    probes_prov = ProbeCache(
        HealthProbes(
            runtime_present=lambda name: name == "docker",
            image_present=lambda _rt, _ref: True,
            env_set=lambda name: name == "OPENROUTER_PROVISIONING_KEY",
        )
    )
    with SqliteRunStore(str(tmp_path / "or.db")) as store:
        health_or = assemble_health(store, direct_fx_cfg, cache=probes_prov)
        plan_or = resolve_dispatch_plan(
            store,
            direct_fx_cfg,
            item="12",
            resolver=RouteResolver(cache=probes_prov),
        )
    or_lane = next(lane for lane in health_or["posture"] if lane["lane"] == "default")
    assert or_lane["credential_mode"] == "real"
    fx_runner = next(r for r in health_or["runners"] if r["name"] == "fx")
    assert {"name": "OPENROUTER_PROVISIONING_KEY", "set": True} in fx_runner[
        "credential_names"
    ]
    assert {"name": "OPENROUTER_PROVISIONING_KEY", "set": True} in plan_or[
        "containment"
    ]["credential_names_present"]
    assert plan_or["model_override_allowed"] is True

    mixed_cfg = DispatchConfig.model_validate(
        {
            "routing": {
                "default": {"runner": "claude-code", "model": "claude-sonnet-4-6"},
                "simple": {"runner": "fx", "model": "openrouter/openai/gpt-5"},
            },
            "sandbox": {"enabled": True, "runtime": "docker"},
        }
    )
    with SqliteRunStore(str(tmp_path / "mix.db")) as store:
        plan_mixed = resolve_dispatch_plan(
            store,
            mixed_cfg,
            item="12",
            resolver=RouteResolver(cache=probes_prov),
        )
    assert plan_mixed["model_override_allowed"] is False


def test_sse_event_stream_rewinds_partial_lines_and_closes_on_settled_run(
    tmp_path: Path,
) -> None:
    events_path = tmp_path / "run.events.jsonl"
    events_path.write_text('{"type": "finish', encoding="utf-8")

    frames, pos, terminal = _drain(events_path, 0)
    assert frames == []
    assert pos == 0
    assert terminal is False

    with events_path.open("a", encoding="utf-8") as fh:
        fh.write('ed", "exit_code": 0}\n')
    frames, pos, terminal = _drain(events_path, pos)
    assert terminal is True
    assert len(frames) == 1
    assert json.loads(frames[0].removeprefix("data: ").strip()) == {
        "type": "finished",
        "exit_code": 0,
    }

    killed_path = tmp_path / "killed.events.jsonl"
    killed_path.write_text('{"type": "started"}\n', encoding="utf-8")

    async def _collect() -> list[str]:
        out: list[str] = []
        async for frame in event_stream(
            killed_path,
            replay=True,
            poll_s=0.01,
            max_seconds=60.0,
            run_settled=lambda: True,
        ):
            out.append(frame)
        return out

    collected = asyncio.run(_collect())
    assert len(collected) == 1
    assert json.loads(collected[0].removeprefix("data: ").strip()) == {
        "type": "started"
    }

    db = tmp_path / "sse.db"
    now = datetime.now(UTC)
    with SqliteRunStore(str(db)) as store:
        store.save(
            RunRecord(
                run_id="killed-run",
                issue_num=0,
                item_id="external-pr-412",
                branch="feat/ext",
                status="killed",
                exit_code=137,
                started_at=now,
                finished_at=now,
                log_file=str(tmp_path / "killed.log"),
            )
        )

    @contextmanager
    def store_factory():
        with SqliteRunStore(str(db)) as store:
            yield store

    app = create_app(store_factory, tmp_path, config=DispatchConfig(), token="tok")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    login = client.post(
        "/api/auth/login",
        json={"token": "tok"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert login.status_code == 200
    resp = client.get("/api/runs/killed-run/events")
    assert resp.status_code == 200
    assert '"type": "started"' in resp.text
