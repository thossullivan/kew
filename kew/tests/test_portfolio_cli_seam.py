"""Check the portfolio commands through the public CLI and its schema."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kew.audit import DEFAULT_ANCHORS_PATH
from kew.cli import app
from kew.ledger_identity import open_managed_store
from kew.run_store import RunRecord

runner = CliRunner()


@pytest.mark.policy
def test_portfolio_commands_appear_in_schema_and_translate_errors_to_exit_2(
    tmp_path: Path,
) -> None:
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0, result.output
    commands = {
        entry["command"]: entry for entry in json.loads(result.stdout)["commands"]
    }
    config = tmp_path / "broken-portfolio.toml"
    config.write_text("repos = [", encoding="utf-8")
    common = {"--repo", "-r", "--portfolio-config", "--json"}
    for name, flags in (
        ("inbox", common),
        ("scorecard", common | {"--days", "--min-prs"}),
    ):
        command = f"kew portfolio {name}"
        assert command in commands
        entry = commands[command]
        assert entry["exit_codes"]["family"] == "portfolio"
        assert {
            flag for option in entry["options"] for flag in option["flags"]
        } == flags
        result = runner.invoke(
            app, ["portfolio", name, "--portfolio-config", str(config)]
        )
        assert result.exit_code == 2, result.output
        assert config.name in result.stderr
        assert result.stdout == ""


def test_portfolio_rejects_invalid_paths_and_unrepresentable_windows(
    tmp_path: Path,
) -> None:
    config = tmp_path / "portfolio.toml"
    for entries in (
        r'["\u0000"]',
        json.dumps(["x" * 5000]),
        "[" * 1100 + "]" * 1100,
    ):
        config.write_text(f"repos = {entries}", encoding="utf-8")
        result = runner.invoke(
            app, ["portfolio", "inbox", "--portfolio-config", str(config)]
        )
        assert result.exit_code == 2
        assert result.stdout == ""
        assert config.name in result.stderr

    result = runner.invoke(
        app, ["portfolio", "scorecard", "--repo", str(tmp_path), "--days", "999999999"]
    )
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "--days" in result.stderr


def test_portfolio_reads_two_ledgers_by_config_or_repeated_repo(tmp_path: Path) -> None:
    for name in ("alpha", "beta"):
        root = tmp_path / name
        root.mkdir()
        (root / "kew.toml").write_text(
            f'[project]\nrepo = "team/{name}"\n[logging]\ndir = "logs"\n',
            encoding="utf-8",
        )
        with open_managed_store(
            project_root=root,
            db_path=root / "logs" / "dispatch.db",
            anchors_path=root / DEFAULT_ANCHORS_PATH,
        ) as store:
            store.hold_epic_node("launch", "7", "Awaiting approval")
            store.save(
                RunRecord(
                    run_id=name,
                    issue_num=8,
                    branch="agent/issue-8",
                    status="success",
                    exit_code=0,
                    started_at=datetime.now(UTC),
                    model="example-model",
                )
            )

    config = tmp_path / "portfolio.toml"
    config.write_text('repos = ["alpha", "beta"]\n', encoding="utf-8")
    inbox = runner.invoke(
        app, ["portfolio", "inbox", "--portfolio-config", str(config), "--json"]
    )
    assert inbox.exit_code == 0, inbox.output
    items = json.loads(inbox.stdout)["items"]
    assert {(row["repo"], row["item_id"]) for row in items} == {
        ("team/alpha", "7"),
        ("team/beta", "7"),
    }

    result = runner.invoke(
        app,
        [
            "portfolio",
            "scorecard",
            "-r",
            str(tmp_path / "alpha"),
            "--repo",
            str(tmp_path / "beta"),
            "--days",
            "7",
            "--min-prs",
            "1",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    scorecard = json.loads(result.stdout)
    assert scorecard["days"] == 7
    assert scorecard["repos"] == ["team/alpha", "team/beta"]
    assert scorecard["rows"][0]["runs"] == 2
