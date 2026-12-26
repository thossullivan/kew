"""Routing advice from the same local ledger through the CLI and Console."""

from __future__ import annotations

import json
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kew.audit import DEFAULT_ANCHORS_PATH
from kew.cli import app
from kew.config import RouteEntry, RoutingConfig, load_config
from kew.ledger_identity import open_managed_store
from kew.pr_states import PrOutcomeQuality
from kew.routing_advisor import recommend_routing, routing_toml
from kew.run_store import RunRecord, SqliteRunStore
from kew.scorecard import ModelRow, ModelScorecard
from kew.serve.app import create_app

_REPO = "owner/repo"
_CURRENT = "ollama/current"
_BEST = "ollama/best"


def test_quality_thresholds_and_candidate_ties_are_independent_of_row_order() -> None:
    routing = RoutingConfig(default=RouteEntry(model=_CURRENT))
    active = ModelRow(
        model=_CURRENT,
        runs=20,
        opened=20,
        merged=20,
        clean_merged=15,
        reverted=1,
        integrity_flagged=4,
        spend=30,
    )
    assert recommend_routing(ModelScorecard([active]), routing)[0].action == "HOLD"
    unsafe = replace(active, reverted=2, clean_merged=14)
    winner = ModelRow(
        model='ollama/a"b',
        runs=10,
        opened=10,
        merged=10,
        clean_merged=10,
        spend=20,
        review_recommendation="PROMOTE_CANDIDATE",
    )
    second = replace(winner, model="ollama/z")
    flagged = replace(
        winner, model="ollama/cheap", clean_merged=9, integrity_flagged=1, spend=0
    )
    rows = [unsafe, second, winner, flagged]
    advice = recommend_routing(ModelScorecard(rows), routing)
    assert advice == recommend_routing(ModelScorecard(rows[::-1]), routing)
    assert advice[0].action == "DEMOTE"
    assert (
        tomllib.loads(routing_toml(advice))["routing"]["default"]["model"]
        == winner.model
    )
    assert recommend_routing(ModelScorecard([flagged]), routing)[0].action == "HOLD"
    unnamed = replace(winner, model=" ")
    assert recommend_routing(ModelScorecard([unnamed]), routing)[0].action == "HOLD"
    equal = replace(
        winner,
        model=_CURRENT,
        runs=3,
        opened=3,
        merged=3,
        clean_merged=3,
        spend=6,
        review_recommendation="HOLD",
    )
    assert (
        recommend_routing(ModelScorecard([equal, winner]), routing)[0].action
        == "PROMOTE"
    )


def _run(number: int, model: str, lane: str, cost: float) -> RunRecord:
    return RunRecord(
        run_id=f"run-{number}",
        issue_num=number,
        branch=f"agent/issue-{number}",
        status="success",
        exit_code=0,
        model=model,
        runner_name="custom",
        repo=_REPO,
        complexity=lane,
        estimated_cost_usd=cost,
        started_at=datetime.now(UTC) - timedelta(days=4),
        pr_url=f"https://github.com/{_REPO}/pull/{number}",
        pr_state="MERGED",
    )


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "{_REPO}"\n[logging]\ndir = "{tmp_path}"\n'
        f'[agent]\nmodel = "{_CURRENT}"\n[routing]\ndefault = "custom"\n'
        f'simple = {{ runner = "custom", model = "{_CURRENT}" }}\n'
        'medium = { model = "ollama/reverted" }\n'
        'complex = { model = "ollama/flagged" }\n'
        f'[run_reports]\nenabled = true\nsink_path = "{tmp_path}/reports"\n'
    )
    corpus = tmp_path / "reports" / "repo"
    corpus.mkdir(parents=True)
    (corpus / "run-10.md").write_text(
        '---\nrun_id: "run-10"\nintegrity_flags: ["skip_added"]\n---\n'
    )
    path = tmp_path / "dispatch.db"
    with open_managed_store(
        project_root=tmp_path,
        db_path=path,
        anchors_path=tmp_path / DEFAULT_ANCHORS_PATH,
    ) as store:
        for n in range(1, 4):
            store.save(_run(n, _CURRENT, "simple", 4))
            store.save(_run(n + 3, _BEST, "simple", 2))
            store.save(_run(n + 6, "ollama/reverted", "medium", 1))
            store.save(_run(n + 9, "ollama/flagged", "complex", 1))
        now = datetime.now(UTC).isoformat()
        store.upsert_pr_outcome_quality(
            PrOutcomeQuality(
                repo=_REPO,
                pr_url=f"https://github.com/{_REPO}/pull/7",
                checked_at=now,
                reverted_at=now,
            )
        )
        thin = _run(13, "ollama/thin", "simple", 0)
        store.save(thin)
        store.save(replace(thin, run_id="retry"))
        store.save(_run(14, thin.model, "simple", 0))
        store.save(replace(_run(15, thin.model, "simple", 0), pr_state="OPEN"))
        store.save(
            replace(
                _run(16, _BEST, "simple", 0),
                pr_state="OPEN",
                runner_name="codex",
                started_at=datetime.now(UTC) - timedelta(days=3),
            )
        )
    return path


def test_cli_proposes_only_supported_changes_without_editing_config(
    ledger: Path,
) -> None:
    config = ledger.with_name("kew.toml")
    before = config.read_bytes()
    runner = CliRunner()
    args = ["report", "recommend"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    table, header, entries = result.stdout.partition("[routing]")
    assert "PROMOTE" in table and "DEMOTE" in table
    assert tomllib.loads(header + entries)["routing"] == {
        lane: {"runner": "custom", "model": _BEST} for lane in ("simple", "default")
    }
    first = runner.invoke(app, [*args, "--json"])
    assert first.exit_code == 0, first.output
    assert first.stdout == runner.invoke(app, [*args, "--json"]).stdout
    advice = json.loads(first.stdout)["recommendations"]
    assert [
        (item["lane"], item["action"], item["recommended_model"]) for item in advice
    ] == [
        ("simple", "PROMOTE", _BEST),
        ("medium", "DEMOTE", None),
        ("complex", "DEMOTE", None),
        ("default", "PROMOTE", _BEST),
    ]
    assert advice[-1]["current_model"] == _CURRENT
    assert config.read_bytes() == before


def test_guarded_scorecard_shares_advice_and_honors_window_and_sample(
    ledger: Path, inbox_client
) -> None:
    api = create_app(
        lambda: SqliteRunStore(str(ledger), read_only=True),
        repo_dir=ledger.parent,
        config=load_config(),
    )
    url = "/api/scorecard"
    assert inbox_client(api).get(url).status_code == 401
    client: TestClient = inbox_client(api, loopback_peer=True)
    assert client.post(url).status_code == 405
    response = client.get(url)
    assert response.status_code == 200
    body = response.json()
    assert body["days"] == 30 and body["min_prs"] == 3
    cli = CliRunner().invoke(app, ["report", "recommend", "--json"])
    assert cli.exit_code == 0, cli.output
    assert body == json.loads(cli.stdout)
    rows = {row["model"]: row for row in body["rows"]}
    assert rows["ollama/thin"]["opened"] == 3
    assert rows["ollama/reverted"]["reverted"] == 1
    assert rows["ollama/flagged"]["by_complexity"][0]["integrity_flagged"] == 1
    assert rows[_BEST]["cost_per_clean_merge"] == 2
    assert client.get(url, params={"days": 2}).json()["rows"] == []
    strict = client.get(url, params={"min_prs": 4}).json()
    assert [r["action"] for r in strict["recommendations"]] == ["HOLD"] * 4
    assert client.get(url, params={"min_prs": 0}).status_code == 422
    assert client.get(url, params={"days": 0}).status_code == 422


def test_missing_ledger_and_routing_yield_an_empty_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    (tmp_path / "kew.toml").write_text(f'[logging]\ndir = "{tmp_path}"\n')
    runner = CliRunner()
    args = ["report", "recommend", "--days", "7", "--min-prs", "2", "--json"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["rows"] == body["recommendations"] == []
    assert (body["days"], body["min_prs"]) == (7, 2)
    assert not (tmp_path / "dispatch.db").exists()
    assert runner.invoke(app, ["report", "recommend", "--min-prs", "0"]).exit_code == 2


def test_console_reads_new_routing_overrides_without_a_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inbox_client
) -> None:
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    path = str(tmp_path / "dispatch.db")
    api = create_app(
        lambda: SqliteRunStore(path, read_only=True),
        repo_dir=tmp_path,
        config=load_config(),
    )
    client: TestClient = inbox_client(api, loopback_peer=True)
    with SqliteRunStore(path) as store:
        assert client.get("/api/scorecard").json()["recommendations"] == []
        store.set_config_override(
            field="routing.default",
            value_json=json.dumps({"runner": "custom", "model": _CURRENT}),
            file_value_json=None,
            set_by="operator",
            set_at=datetime.now(UTC).isoformat(),
        )
        advice = client.get("/api/scorecard").json()["recommendations"]
    assert [(r["current_model"], r["action"]) for r in advice] == [(_CURRENT, "HOLD")]
