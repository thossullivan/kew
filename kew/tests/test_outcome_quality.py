"""Post-merge quality from GitHub through the ledger to both scorecard formats."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from kew import outcomes, run_store, scorecard
from kew.cli import app
from kew.config import DispatchConfig
from kew.report import build_model_scorecard_result
from kew.run_store import RunRecord, SqliteRunStore

_NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
_REPO = "o/r"


def _url(number: int) -> str:
    return f"https://github.com/{_REPO}/pull/{number}"


def _at(days: int) -> str:
    return (_NOW - timedelta(days=days)).isoformat()


def _run(number: int, days: int = 4) -> RunRecord:
    return RunRecord(
        run_id=f"run-{number}",
        issue_num=number,
        branch=f"agent/issue-{number}",
        status="success",
        exit_code=0,
        model="model",
        repo=_REPO,
        complexity="medium",
        estimated_cost_usd=2,
        started_at=_NOW - timedelta(days=days, hours=1),
        pr_url=_url(number),
        pr_state="MERGED",
        pr_merged_at=_at(days),
    )


def _quality(number: int) -> run_store.PrOutcomeQuality:
    return run_store.PrOutcomeQuality(
        pr_url=_url(number), repo=_REPO, merged_at=_at(4), checked_at=_at(0)
    )


def test_quality_migrates_with_runs_and_round_trips_per_repo_and_merge_time(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "dispatch.db")
    with SqliteRunStore(path) as store:
        store.save(_run(1))
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA table_info(pr_outcome_quality)").fetchall()
        db.execute("DROP TABLE pr_outcome_quality")
        db.execute("UPDATE schema_version SET version = 77")
    with SqliteRunStore(path, read_only=True) as store:
        plan = store.plan_repo_rename(_REPO, "o/new", host="github.com", now=_NOW)
        assert plan.counts["runs.pr_url"] == 1
    with SqliteRunStore(path) as store:
        assert store.schema_version() == run_store.CURRENT_SCHEMA_VERSION
        assert store.get("run-1").pr_url == _url(1)
        store.upsert_pr_outcome_quality(_quality(1))
        updated = replace(
            _quality(1),
            merge_commit_sha="a" * 40,
            reverted_at=_at(1),
            revert_pr_url=_url(5),
            revert_within_days=3,
            followup_fix_prs=1,
            integrity_flags=("asserts_removed", "skip_added"),
            policy_holds_count=2,
            risk_tier="high",
        )
        store.upsert_pr_outcome_quality(updated)
        store.upsert_pr_outcome_quality(replace(_quality(2), merged_at=_at(5)))
        store.upsert_pr_outcome_quality(replace(_quality(3), repo="other/repo"))
    with SqliteRunStore(path) as store:
        assert store.list_pr_outcome_quality(
            repo=_REPO, since=_NOW - timedelta(days=4)
        ) == [updated]
        assert len(store.list_pr_outcome_quality(repo=_REPO)) == 2
        store.rename_repo(_REPO, "o/new", host="github.com", actor_id="test", now=_NOW)
        moved = store.list_pr_outcome_quality(repo="o/new")[0]
        assert moved.pr_url == "https://github.com/o/new/pull/1"
        assert moved.revert_pr_url == "https://github.com/o/new/pull/5"
        store.upsert_pr_outcome_quality(_quality(1))
        plan = store.plan_repo_rename("o/new", _REPO, host="github.com", now=_NOW)
        assert any("share a URL" in reason for reason in plan.refusals)


def _pr(number: int, days: int, title: str, body: str = "") -> dict[str, object]:
    return {
        "url": _url(number),
        "title": title,
        "body": body,
        "mergedAt": _at(days),
        "mergeCommit": {"oid": f"{number:040x}"},
    }


def test_sync_rechecks_final_merges_and_keeps_evidence_on_lookup_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def query(repo: str, since: datetime) -> str:
        assert repo == _REPO and since == _NOW - timedelta(days=14)
        return json.dumps(
            [
                _pr(7, 0, 'Revert "one"'),
                _pr(6, 1, "rollback", f"Details\nThis reverts commit {2:040x}."),
                _pr(5, 2, 'Revert "one"'),
                _pr(1, 4, "one"),
                _pr(2, 4, "two"),
                _pr(3, 4, "three"),
                _pr(8, 5, 'Revert "three"'),
                _pr(9, 1, "partial", f"This reverts commit {3:040x}f"),
                _pr(4, 15, "outside"),
            ]
        )

    def unavailable(repo: str, since: datetime) -> str:
        raise TimeoutError("untrusted remote text")

    with SqliteRunStore(":memory:") as store:
        for number in (1, 2, 3, 4):
            store.save(_run(number, days=15 if number == 4 else 4))
        store.upsert_pr_outcome_quality(
            replace(_quality(1), integrity_flags=("skip_added",))
        )
        outcomes.sync_pr_outcome_quality(store, _REPO, now=_NOW, query=query)
        rows = {q.pr_url: q for q in store.list_pr_outcome_quality(repo=_REPO)}
        assert set(rows) == {_url(1), _url(2), _url(3)}
        assert rows[_url(1)].reverted_at == _at(2)
        assert rows[_url(1)].revert_pr_url == _url(5)
        assert rows[_url(1)].revert_within_days == 2
        assert rows[_url(1)].integrity_flags == ("skip_added",)
        assert rows[_url(2)].merge_commit_sha == f"{2:040x}"
        assert rows[_url(2)].revert_pr_url == _url(6)
        assert rows[_url(2)].revert_within_days == 3
        assert rows[_url(3)].reverted_at is None
        outcomes.sync_pr_outcome_quality(
            store,
            _REPO,
            now=_NOW,
            query=lambda repo, since: json.dumps([_pr(1, 4, "one")]),
        )
        assert store.list_pr_outcome_quality(repo=_REPO)[0] == rows[_url(1)]
        store.record_revert_checks([replace(rows[_url(3)], checked_at=_at(1))])
        assert store.list_pr_outcome_quality(repo=_REPO)[2].checked_at == _at(0)
        outcomes.sync_pr_outcome_quality(store, _REPO, now=_NOW, query=unavailable)
        assert {q.pr_url: q for q in store.list_pr_outcome_quality(repo=_REPO)} == rows
        assert "revert" in caplog.text.lower()
        assert "untrusted remote text" not in caplog.text


def test_report_sync_revisits_merged_prs_in_the_selected_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "{_REPO}"\n[logging]\ndir = "{tmp_path}"\n'
    )
    now = datetime.now(UTC)
    merged = (now - timedelta(days=4)).isoformat()
    prs = [
        dict(_pr(1, 4, "feature"), mergedAt=merged),
        dict(
            _pr(2, 1, 'Revert "feature"'),
            mergedAt=(now - timedelta(days=1)).isoformat(),
        ),
    ]
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        f"  *'--state merged'*) printf '%s\\n' '{json.dumps(prs)}';;\n"
        "  *'--state open'*) echo '[]';;\n"
        "  *) exit 1;;\nesac\n"
    )
    gh.chmod(0o700)
    path = str(tmp_path / "dispatch.db")
    with SqliteRunStore(path) as store:
        store.save(
            replace(_run(1), started_at=now - timedelta(days=5), pr_merged_at=merged)
        )
    runner = CliRunner()
    result = runner.invoke(app, ["report", "sync", "--lookback-days", "3"])
    assert result.exit_code == 0, result.output
    with SqliteRunStore(path) as store:
        assert store.list_pr_outcome_quality(repo=_REPO) == []
    result = runner.invoke(app, ["report", "sync"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, ["report", "--models", "--json"])
    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)["rows"][0]
    assert row["reverted"] == 1 and row["cost_per_clean_merge"] is None


def test_model_report_combines_stored_quality_with_per_run_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    config = DispatchConfig()
    config.project.repo = _REPO
    config.logging.dir = str(tmp_path)
    config.run_reports.enabled = True
    config.run_reports.sink_path = str(tmp_path / "reports")
    corpus = Path(config.run_reports.sink_path) / "repo"
    corpus.mkdir(parents=True)
    (corpus / "run-2.md").write_text(
        '---\nrun_id: "run-2"\nintegrity_flags: ["skip_added"]\n---\n'
    )
    with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
        for number in (1, 2, 3):
            store.save(_run(number))
        store.upsert_pr_outcome_quality(replace(_quality(1), reverted_at=_at(1)))
        store.upsert_pr_outcome_quality(_quality(2))
    md = build_model_scorecard_result(config=config, days=7, now=_NOW).content
    lines = [line for line in md.splitlines() if line.startswith("|")]
    assert "Revert rate" in md and "HOLD" in md and "$6.00" in md
    assert len({line.count("|") for line in lines}) == 1
    result = build_model_scorecard_result(config=config, days=7, now=_NOW, as_json=True)
    payload = json.loads(result.content)
    assert payload["outcome_sync"] == {"query_failures": 0, "stale": False}
    model = payload["rows"][0]
    for row in (model, model["by_complexity"][0]):
        assert row["merged"] == 3 and row["reverted"] == 1
        assert row["integrity_flagged"] == 1 and row["clean_merged"] == 1
        assert row["revert_rate"] == pytest.approx(1 / 3)
        assert row["cost_per_clean_merge"] == 6
        assert row["review_recommendation"] == "HOLD"


def test_recommendations_use_runs_clean_rate_reverts_and_relative_cost() -> None:
    runs = [_run(i) for i in range(10)]
    quality = {_url(i): _quality(i) for i in range(10)}

    def grade(records: list[RunRecord], baseline: float = 2) -> str:
        card = scorecard.build_scorecard(
            records, quality_by_pr=quality, baseline_cost_per_clean=baseline
        )
        row = card.rows[0]
        assert (
            row.by_complexity["medium"].review_recommendation
            == row.review_recommendation
        )
        return row.review_recommendation

    assert grade(runs[:9]) == "HOLD"
    assert grade([*runs[:9], replace(runs[0], run_id="retry")]) == "PROMOTE_CANDIDATE"
    assert grade(runs, 1) == "PROMOTE_CANDIDATE"
    assert grade(runs, 0.99) == "DEMOTE_CANDIDATE"
    quality[_url(0)] = replace(_quality(0), reverted_at=_at(1))
    assert grade(runs) == "DEMOTE_CANDIDATE"
    assert grade([_run(i) for i in range(20)]) == "HOLD"
    assert grade(runs[:9]) == "HOLD"
    quality[_url(0)] = _quality(0)
    for i in range(3):
        runs[i] = replace(runs[i], pr_state="OPEN", pr_merged_at=None)
    assert grade(runs) == "HOLD"
    assert grade([_run(0), *runs[1:]]) == "PROMOTE_CANDIDATE"


@given(
    st.lists(
        st.tuples(st.booleans(), st.booleans(), st.booleans()), min_size=1, max_size=30
    )
)
def test_clean_merge_cost_and_rate_bounds(
    entries: list[tuple[bool, bool, bool]],
) -> None:
    runs = []
    quality = {}
    for i, (merged, reverted, flagged) in enumerate(entries):
        run = _run(i)
        runs.append(run if merged else replace(run, pr_state="OPEN", pr_merged_at=None))
        quality[_url(i)] = replace(
            _quality(i),
            reverted_at=_at(1) if reverted else None,
            integrity_flags=("flag",) if flagged else (),
        )
    model = scorecard.build_scorecard(runs, quality_by_pr=quality).rows[0]
    for row in (model, model.by_complexity["medium"]):
        assert 0 <= row.clean_merged <= row.merged
        assert row.clean_merged == sum(
            merged and not reverted and not flagged
            for merged, reverted, flagged in entries
        )
        if row.merged:
            assert 0.0 <= row.revert_rate <= 1.0
        else:
            assert row.revert_rate is None
        if row.clean_merged:
            assert row.cost_per_clean_merge >= row.spend / row.merged
        else:
            assert row.cost_per_clean_merge is None
