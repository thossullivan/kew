"""``GET /api/health`` reports the boundary verifier, policy mode and shadow readiness.

Every reading comes through the real route over a real ledger, a real shadow
journal and, for the native verifier, a real executable. Only the container
runtime probes are answered from constants.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kew.config import DispatchConfig, LoggingConfig, PolicyConfig
from kew.run_store import SqliteRunStore
from kew.serve.app import create_app
from kew.service.health import HealthProbes, HealthReader
from kew.shadow import (
    AGREE,
    DECISION_WOULD_AUTO_MERGE,
    KIND_POLICY,
    KIND_REVIEW,
    OUTCOME_CLEAN_MERGE,
    OUTCOME_CLOSED,
    OUTCOME_REVERTED,
    ShadowObservation,
    append_shadow_observation,
    shadow_journal_path,
)
from kew.subprocess_utils import TOOL_PATHS

SENTINEL = "kew-sentinel-secret-41d7c0"

NO_EVIDENCE = {
    "settled_observations": 0,
    "false_passes": 0,
    "promotion_ready": False,
}

ReadHealth = Callable[..., dict[str, Any]]


@pytest.fixture
def journal(tmp_path: Path) -> Path:
    return shadow_journal_path(tmp_path / "logs")


@pytest.fixture
def read_health(tmp_path: Path, journal: Path, inbox_client) -> ReadHealth:
    def read(*, enforce: bool = False) -> dict[str, Any]:
        app = create_app(
            lambda: SqliteRunStore(str(tmp_path / "dispatch.db")),
            repo_dir=tmp_path,
            config=DispatchConfig(
                logging=LoggingConfig(dir=str(journal.parent)),
                policy=PolicyConfig(enforce=enforce),
            ),
            health_reader=HealthReader(
                probes=HealthProbes(
                    runtime_present=lambda _name: None,
                    image_present=lambda _runtime, _ref: None,
                )
            ),
        )
        response = inbox_client(app, loopback_peer=True).get("/api/health")
        assert response.status_code == 200, response.text
        assert SENTINEL not in response.text
        body: dict[str, Any] = response.json()
        return body

    return read


def _record(
    journal: Path,
    count: int,
    outcome: str | None,
    *,
    kind: str = KIND_POLICY,
    decision: str = DECISION_WOULD_AUTO_MERGE,
) -> None:
    for index in range(count):
        append_shadow_observation(
            journal,
            ShadowObservation(
                observation_id=f"{kind}-{outcome}-{index}",
                shadow_kind=kind,
                candidate_id="candidate",
                item_id=str(index),
                pr_url=None,
                head_sha="a" * 40,
                live_decision="HELD",
                shadow_decision=decision,
                agreement=AGREE,
                detail={"note": SENTINEL},
                settled_outcome=outcome,
            ),
        )


@pytest.mark.parametrize("enforce", [False, True])
def test_governance_joins_the_existing_fields_and_reports_the_policy_mode(
    read_health: ReadHealth,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enforce: bool,
) -> None:
    monkeypatch.delitem(TOOL_PATHS, "kew-boundary", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)

    body = read_health(enforce=enforce)

    assert {
        "checked_at",
        "posture",
        "runners",
        "runtimes",
        "images",
        "governance",
    } <= set(body)
    assert bool(body["checked_at"])
    assert isinstance(body["posture"], list) and bool(body["posture"])
    assert isinstance(body["runners"], list)
    assert body["governance"] == {
        "boundary_backend": "python",
        "boundary_version": None,
        "policy_enforce": enforce,
        "shadow_policy": NO_EVIDENCE,
    }


@pytest.mark.parametrize(
    ("script", "version"),
    [('echo "kew-boundary 9.8.7"', "kew-boundary 9.8.7"), ("exit 3", None)],
)
def test_an_installed_verifier_reports_the_rust_backend_and_its_version(
    read_health: ReadHealth,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    version: str | None,
) -> None:
    shim = tmp_path / "kew-boundary"
    shim.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setitem(TOOL_PATHS, "kew-boundary", str(shim))

    governance = read_health()["governance"]

    assert governance["boundary_backend"] == "rust"
    assert governance["boundary_version"] == version


def test_shadow_readiness_follows_the_settled_policy_observations(
    read_health: ReadHealth, journal: Path
) -> None:
    _record(journal, 9, OUTCOME_CLEAN_MERGE)
    _record(journal, 4, None)
    _record(journal, 5, OUTCOME_REVERTED, kind=KIND_REVIEW)
    assert read_health()["governance"]["shadow_policy"] == {
        "settled_observations": 9,
        "false_passes": 0,
        "promotion_ready": False,
    }

    _record(journal, 1, OUTCOME_REVERTED, decision="WOULD_HOLD:high")
    assert read_health()["governance"]["shadow_policy"] == {
        "settled_observations": 10,
        "false_passes": 0,
        "promotion_ready": True,
    }

    _record(journal, 1, OUTCOME_REVERTED)
    _record(journal, 1, OUTCOME_CLOSED)
    assert read_health()["governance"]["shadow_policy"] == {
        "settled_observations": 12,
        "false_passes": 2,
        "promotion_ready": False,
    }


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(b"\xff\xfe\n", id="not-utf8"),
        pytest.param(b"[" * 200_000 + b"\n", id="nested-past-the-parser"),
        pytest.param(
            b'{"observation_id":"1","shadow_kind":"policy","candidate_id":"c",'
            b'"item_id":"1","head_sha":"a","live_decision":"HELD",'
            b'"shadow_decision":"x","agreement":"agree","cost_usd":1'
            + b"0" * 400
            + b"}\n",
            id="number-past-a-float",
        ),
    ],
)
def test_an_unreadable_journal_reads_as_no_evidence(
    read_health: ReadHealth, journal: Path, tail: bytes
) -> None:
    _record(journal, 10, OUTCOME_CLEAN_MERGE)
    with journal.open("ab") as handle:
        handle.write(tail)

    assert read_health()["governance"]["shadow_policy"] == NO_EVIDENCE
