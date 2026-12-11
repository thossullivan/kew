"""Tests for the CLI interface."""

import json as _json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from kew.canary import RunnerOutcome
from kew.cli import DispatchCommandResult, _dispatch_one, _preflight_runner, app
from kew.config import DispatchConfig
from kew.dispatch_core import check_pr_exists
from kew.health import CheckResult
from kew.labels import ClaimResult
from kew.overlap import DispatchOutcome

runner = CliRunner()


@pytest.fixture
def dispatch_boundary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Exercise real preflight and dispatch boundaries with local tool responses."""
    import subprocess

    config = DispatchConfig()
    config.project.repo = "owner/repo"
    config.logging.dir = str(tmp_path / "logs")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("kew.cli.load_config", lambda **_: config)
    monkeypatch.setattr("kew.cli.preflight_tools", lambda: None)
    monkeypatch.setattr(
        "kew.cli.run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
    )
    monkeypatch.setattr(
        "kew.cli.select_next_issue",
        lambda **_: {"number": 42, "title": "Test issue", "body": "", "labels": []},
    )
    monkeypatch.setattr("kew.cli.remote_branch_exists", lambda _: False)
    return config


@pytest.mark.parametrize("command", [["run"], ["dispatch", "42"]])
@pytest.mark.parametrize("raw_code", [2, 3, 4, 127])
def test_dispatch_normalizes_runner_codes(
    command, raw_code, dispatch_boundary, tmp_path
):
    """Runner codes remain raw until the public boundary."""
    (tmp_path / ".git").mkdir(exist_ok=True)
    from datetime import UTC, datetime

    from kew.run_store import RunRecord, SqliteRunStore

    outcome = DispatchOutcome(exit_code=raw_code, run_id="raw-run")

    def execute_with_record(**kwargs):
        kwargs["store"].save(
            RunRecord(
                run_id="raw-run",
                issue_num=42,
                branch="agent/issue-42",
                status="failure",
                exit_code=raw_code,
                started_at=datetime.now(UTC),
            )
        )
        return outcome

    with (
        patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED),
        patch("kew.cli.execute_dispatch", side_effect=execute_with_record),
        patch("kew.cli.sync_outcomes") as sync,
    ):
        result = runner.invoke(app, command)
    assert result.exit_code == 1, result.output
    assert f"agent exited with code {raw_code}" in result.output
    assert outcome.exit_code == raw_code
    assert sync.call_args.kwargs["run_id"] == "raw-run"
    with SqliteRunStore(Path(dispatch_boundary.logging.dir) / "dispatch.db") as store:
        record = store.get("raw-run")
        assert record is not None
        assert record.exit_code == raw_code


@pytest.mark.parametrize("command", [["run"], ["dispatch", "42"]])
@pytest.mark.parametrize(
    ("category", "raw_code"),
    [
        ("github_unreachable", 3),
        ("github_auth", 3),
        ("fleet_stopped", 1),
        ("requeued_over_cap", 1),
        ("exception", 1),
        ("malformed_issue", 1),
        ("credential_publication_refused", 1),
    ],
)
def test_dispatch_pre_launch_failures_exit_two(
    command, category, raw_code, dispatch_boundary, tmp_path
):
    """An outcome decided before any agent started is could-not-run (2)."""
    (tmp_path / ".git").mkdir(exist_ok=True)
    outcome = DispatchOutcome(
        exit_code=raw_code,
        category=category,
        reason="decided before launch",
        launched=False,
    )
    with (
        patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED),
        patch("kew.cli.execute_dispatch", return_value=outcome),
        patch("kew.cli.sync_outcomes"),
    ):
        result = runner.invoke(app, command)
    assert result.exit_code == 2, result.output
    assert f"dispatch did not launch — {category}: decided before launch" in (
        result.output
    )
    assert "agent exited" not in result.output


@pytest.mark.parametrize("command", [["run"], ["dispatch", "42"]])
def test_dispatch_pre_launch_holds_keep_zero(command, dispatch_boundary, tmp_path):
    """An approval hold or a declined estimate ran nothing and is not a failure."""
    (tmp_path / ".git").mkdir(exist_ok=True)
    for category in ("approval_hold", "approval_declined"):
        outcome = DispatchOutcome(
            exit_code=0, category=category, reason="held", launched=False
        )
        with (
            patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED),
            patch("kew.cli.execute_dispatch", return_value=outcome),
            patch("kew.cli.sync_outcomes"),
        ):
            result = runner.invoke(app, command)
        assert result.exit_code == 0, result.output


@pytest.mark.parametrize("command", [["run"], ["dispatch", "42"]])
def test_dispatch_preserves_every_claim_result(command, dispatch_boundary, tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    # Refusing the one issue named on the command line is could-not-run (2);
    # the same refusal on a queue-selected issue is an empty cycle.
    refused = 2 if command[0] == "dispatch" else 0
    cases = [
        (ClaimResult.FETCH_FAILED, 2, "fetch_failed"),
        (ClaimResult.RACE_DETECTED, 2, "race_detected"),
        (ClaimResult.ALREADY_CLAIMED, refused, "another dispatch already claimed"),
        (ClaimResult.NOT_READY, refused, "is not labeled"),
        (ClaimResult.CLAIMED, 0, ""),
    ]
    observed = []
    with (
        patch("kew.cli.try_claim_issue") as claim,
        patch(
            "kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0)
        ) as execute,
    ):
        for value, _expected, message in cases:
            claim.return_value = value
            execute.reset_mock()
            result = runner.invoke(app, command)
            observed.append(result.exit_code)
            assert message in result.output
            assert execute.call_count == int(value is ClaimResult.CLAIMED)
    assert observed == [expected for _, expected, _ in cases]


@pytest.mark.parametrize("failure", ["auth", "repo", "runner", "tools"])
def test_dispatch_prerequisite_failure_exits_two(
    failure, dispatch_boundary, monkeypatch, tmp_path
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    import subprocess

    from kew.subprocess_utils import preflight_tools

    config = dispatch_boundary
    if failure == "auth":
        monkeypatch.setattr(
            "kew.cli.run",
            lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "expired"),
        )
        message = "not authenticated"
    elif failure == "repo":
        config.project.repo = ""
        message = "Could not detect repo"
    elif failure == "runner":
        monkeypatch.setattr("kew.subprocess_utils.shutil.which", lambda _: None)
        message = "was not found"
    else:
        monkeypatch.setattr("kew.cli.preflight_tools", preflight_tools)
        monkeypatch.setattr("kew.subprocess_utils.shutil.which", lambda _: None)
        message = "not found. Install"
    with patch("kew.cli.execute_dispatch") as execute:
        result = runner.invoke(app, ["run"])
    assert result.exit_code == 2, result.output
    assert message in result.output
    execute.assert_not_called()


def test_nonexistent_project_exits_two(tmp_path):
    result = runner.invoke(app, ["--project", str(tmp_path / "missing"), "run"])
    assert result.exit_code == 2, result.output
    assert "is not a directory" in result.output


@pytest.mark.parametrize("command", ["skills", "restore"])
def test_missing_command_prerequisite_exits_two(command: str, tmp_path: Path) -> None:
    args = (
        ["skills", "install"]
        if command == "skills"
        else ["restore", str(tmp_path / "missing.tar.gz")]
    )
    result = runner.invoke(app, args)
    assert result.exit_code == 2, result.output


@pytest.mark.parametrize("command", ["status", "doctor"])
def test_root_config_boundary_covers_direct_import_commands(
    command: str, tmp_path: Path
) -> None:
    config_path = tmp_path / "kew.toml"
    config_path.write_text("[agent]\ntimeout_minuttes = 60\n")

    result = runner.invoke(app, ["--project", str(tmp_path), command])

    assert result.exit_code == 2
    assert len(result.output.splitlines()) == 3
    assert str(config_path) in result.output
    assert "[agent].timeout_minuttes" in result.output
    assert "expected" in result.output
    assert "fix:" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    ("case", "key", "expectation"),
    [
        ("unreadable", "-", "readable TOML file"),
        ("not_a_file", "-", "regular TOML file"),
        ("encoding", "-", "UTF-8 encoded TOML"),
        ("provenance", "[model_eol].snapshot_models", "snapshot provenance"),
    ],
)
def test_status_translates_non_pydantic_config_failures(
    case: str,
    key: str,
    expectation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "kew.toml"
    _prepare_config_failure(case, config_path, monkeypatch)
    result = runner.invoke(app, ["--project", str(tmp_path), "status"])

    assert result.exit_code == 2
    assert len(result.output.splitlines()) <= 3
    assert str(config_path) in result.output
    assert f"key {key}:" in result.output
    assert expectation in result.output
    assert "fix:" in result.output
    assert "Traceback" not in result.output


def _prepare_config_failure(case, config_path, monkeypatch):
    import kew.config as config_module

    if case == "not_a_file":
        config_path.mkdir()
    elif case == "encoding":
        config_path.write_bytes(b"\xff")
    elif case == "provenance":
        config_path.write_text('[model_eol]\nsnapshot_models = ["manual"]\n')
    else:
        config_path.write_text("")
    if case == "unreadable":
        real_open = open

        def denied_open(path, *args, **kwargs):
            if Path(path) == config_path:
                raise PermissionError(path)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(config_module, "open", denied_open, raising=False)


def test_run_dry_run_config_error_does_not_use_queue_empty_exit(
    tmp_path: Path,
) -> None:
    (tmp_path / "kew.toml").write_text("[agent]\ntimeout_minuttes = 60\n")

    result = runner.invoke(app, ["--project", str(tmp_path), "run", "--dry-run"])

    assert result.exit_code == 2
    assert result.exit_code != 0
    assert "Traceback" not in result.output


def test_status_env_override_without_config_names_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEW_TIMEOUT", "abc")

    result = runner.invoke(app, ["--project", str(tmp_path), "status"])

    assert result.exit_code == 2
    assert result.output.splitlines()[0] == "KEW_TIMEOUT"
    assert "key KEW_TIMEOUT: expected an integer" in result.output
    assert "fix:" in result.output
    assert "'abc'" in result.output
    assert "kew.toml" not in result.output
    assert "Traceback" not in result.output


def test_status_translates_invalid_model_eol_snapshot(tmp_path: Path) -> None:
    (tmp_path / "kew.toml").write_text('[model_eol]\nsnapshot_path = "eol.json"\n')
    (tmp_path / "eol.json").write_text("not JSON")

    result = runner.invoke(app, ["--project", str(tmp_path), "status"])

    assert result.exit_code == 2
    assert "model_eol.snapshot_path" in result.output
    assert "a JSON snapshot written by kew model-eol" in result.output
    assert "fix:" in result.output
    assert "Traceback" not in result.output


@pytest.fixture(autouse=True)
def _round9_local_cli_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep project and ledger discovery inside this test's directory."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _no_detect_repo(monkeypatch):
    """Prevent _detect_repo from shelling out to gh in unit tests.

    Tests that need to assert on _detect_repo calls can override this fixture
    by decorating with @patch("kew.cli._detect_repo") — the decorator takes
    precedence over the monkeypatch for the duration of that test.
    """
    monkeypatch.setattr("kew.cli._detect_repo", lambda *a, **k: None)


class TestPreflightRunner:
    """The configured runner's CLI + credentials are checked before dispatch."""

    @patch("kew.subprocess_utils.shutil.which", return_value=None)
    def test_missing_runner_binary_is_actionable_error(self, _which: MagicMock):
        config = DispatchConfig()
        config.agent.runner = "claude-code"
        with pytest.raises(typer.Exit) as exc:
            _preflight_runner(config)
        assert exc.value.exit_code == 2

    @patch.dict("os.environ", {}, clear=True)
    @patch("kew.subprocess_utils.shutil.which", return_value="/usr/bin/claude")
    def test_claude_without_credentials_warns_but_does_not_exit(
        self, _which: MagicMock, capsys: pytest.CaptureFixture[str]
    ):
        config = DispatchConfig()
        config.agent.runner = "claude-code"
        # No raise — a missing key is a warning, not a hard gate (Bedrock/Vertex
        # and token auth are valid and not detectable as ANTHROPIC_API_KEY).
        _preflight_runner(config)
        assert "No API-key env var found" in capsys.readouterr().err

    @patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"})
    @patch("kew.subprocess_utils.shutil.which", return_value="/usr/bin/claude")
    def test_claude_with_binary_and_key_passes_quietly(
        self, _which: MagicMock, capsys: pytest.CaptureFixture[str]
    ):
        config = DispatchConfig()
        config.agent.runner = "claude-code"
        _preflight_runner(config)
        assert capsys.readouterr().err == ""

    @patch.dict("os.environ", {}, clear=True)
    @patch("kew.subprocess_utils.shutil.which", return_value="/usr/bin/my-agent")
    def test_non_claude_runner_skips_credential_warning(
        self, _which: MagicMock, capsys: pytest.CaptureFixture[str]
    ):
        # Custom runners manage their own credentials — kew must not warn about keys.
        config = DispatchConfig()
        config.agent.runner = "custom"
        config.agent.custom.command = ["my-agent", "{prompt}"]
        _preflight_runner(config)
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(
        ("version", "supported", "login", "expected"),
        [
            (None, False, True, "0.145.0"),
            ("0.144.9", False, True, "0.145.0"),
            ("0.145.0", True, False, "codex login"),
        ],
    )
    def test_codex_health_is_a_hard_preflight_gate(
        self, version, supported, login, expected
    ):
        from kew.subprocess_utils import RunnerReachability

        reach = RunnerReachability(
            "codex",
            "codex",
            True,
            login,
            version=version,
            version_supported=supported,
        )
        with (
            patch("kew.runner_preflight.inspect_runner", return_value=reach),
            patch("kew.cli._error") as error,
            pytest.raises(typer.Exit) as exc,
        ):
            _preflight_runner(DispatchConfig())
        assert exc.value.exit_code == 2
        assert expected in error.call_args.args[0]

    def test_healthy_codex_passes_quietly(self, capsys: pytest.CaptureFixture[str]):
        from kew.subprocess_utils import RunnerReachability

        reach = RunnerReachability(
            "codex",
            "codex",
            True,
            True,
            version="0.145.0",
            version_supported=True,
        )
        with patch("kew.runner_preflight.inspect_runner", return_value=reach):
            _preflight_runner(DispatchConfig())
        assert capsys.readouterr().err == ""

    def test_explicit_runner_name_reaches_runner_inspection(self):
        from kew.subprocess_utils import RunnerReachability

        config = DispatchConfig()
        reach = RunnerReachability(
            "codex",
            "codex",
            True,
            False,
            version="0.145.0",
            version_supported=True,
        )
        with (
            patch("kew.runner_preflight.inspect_runner", return_value=reach) as inspect,
            pytest.raises(typer.Exit),
        ):
            _preflight_runner(config, runner_name="codex")

        inspect.assert_called_once_with(config, runner_name="codex")


class TestStatusRunWorkView:
    """`kew status --run` renders the canonical work projection."""

    @staticmethod
    def _config(tmp_path: Path) -> DispatchConfig:
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        config.project.repo = "acme/widgets"
        return config

    @staticmethod
    def _admit(
        config: DispatchConfig,
        *,
        run_id: str = "r1",
        item_id: str = "42",
        tracker: str = "github",
        issue_num: int = 42,
        status: str = "success",
        **overrides,
    ) -> None:
        """Seed one run through the identity-bearing admission path."""
        from datetime import UTC, datetime

        from kew.run_store import AdmissionIdentity, RunRecord, SqliteRunStore

        db = Path(config.logging.dir) / "dispatch.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        fields = {
            "run_id": run_id,
            "issue_num": issue_num,
            "item_id": item_id,
            "branch": f"agent/issue-{item_id.lower()}",
            "status": status,
            "exit_code": 0,
            "started_at": datetime(2026, 8, 18, 10, 0, tzinfo=UTC),
            "finished_at": datetime(2026, 8, 18, 10, 30, tzinfo=UTC),
            "runner_name": "claude-code",
            "model": "claude-opus-5",
            "attempt_number": 1,
        }
        fields.update(overrides)
        with SqliteRunStore(str(db)) as store:
            store.admit_run_with_identity(
                RunRecord(**fields),
                AdmissionIdentity(
                    run_id=run_id,
                    attempt_number=int(fields["attempt_number"]),
                    source_tracker=tracker,
                    item_id=item_id,
                    delivery_repo="acme/widgets",
                ),
            )

    def _invoke(self, config: DispatchConfig, *args: str):
        with (
            patch("kew.cli.load_config", return_value=config),
            patch("kew.cli._preflight"),
        ):
            return runner.invoke(app, ["status", *args])

    def _json(self, config: DispatchConfig, run_id: str = "r1") -> dict:
        result = self._invoke(config, "--run", run_id, "--json")
        assert result.exit_code == 0, result.output
        return _json.loads(result.output)

    # -- human render ------------------------------------------------------

    def test_run_without_posture_record_says_not_recorded(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config)

        result = self._invoke(config, "--run", "r1")

        assert result.exit_code == 0
        assert "Posture:  not recorded" in result.output

    def test_run_prints_the_recorded_posture_line(self, tmp_path: Path) -> None:
        (tmp_path / ".git").mkdir(exist_ok=True)
        from kew.run_store import SqliteRunStore

        config = self._config(tmp_path)
        self._admit(config)
        db = Path(config.logging.dir) / "dispatch.db"
        with SqliteRunStore(str(db)) as store:
            store.append_audit_event(
                timestamp="2026-09-13T12:00:00Z",
                event="sandbox_resolved",
                run_id="r1",
                payload={
                    "posture": "native",
                    "filesystem_boundary": "runner-native-workspace-write",
                    "network_boundary": "not-applicable",
                    "credential_names": [],
                    "command_guard": "not-applicable",
                    "admission": "policy",
                    "reason": None,
                },
            )

        result = self._invoke(config, "--run", "r1")

        posture_lines = [
            line for line in result.output.splitlines() if line.startswith("Posture:")
        ]
        assert posture_lines == [
            "Posture:  native; filesystem_boundary=runner-native-workspace-write; "
            "network_boundary=not-applicable; egress_verification_basis=not recorded; "
            "credential_names=none; "
            "command_guard=not-applicable; admission=policy; reason=none"
        ]

    def test_active_run_shows_execution_state_and_recommends_waiting(
        self, tmp_path: Path
    ):
        """An in-flight GitHub item is in_flight and must not be re-dispatched."""
        from datetime import UTC, datetime, timedelta

        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        # Started minutes ago, against the wall clock `kew status` reads: a
        # pending row is a run in flight only while it is YOUNG, and the fixture's
        # August default is read — rightly — as a row a dead host left behind.
        self._admit(
            config,
            status="pending",
            started_at=datetime.now(UTC) - timedelta(minutes=5),
            finished_at=None,
        )

        result = self._invoke(config, "--run", "r1")

        assert result.exit_code == 0
        assert "#42" in result.output
        assert "in_flight" in result.output
        lines = result.output.splitlines()
        (nxt,) = [line for line in lines if line.startswith("Next:")]
        assert "observation: wait" in nxt
        assert not [line for line in lines if line.startswith("Actions:")]

    def test_opaque_linear_id_is_rendered_bare_and_never_as_issue_zero(
        self, tmp_path: Path
    ):
        """SFD-12 keeps its own id — the numeric shim ``#0`` is a lie."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, item_id="SFD-12", tracker="linear", issue_num=0)

        result = self._invoke(config, "--run", "r1")

        assert result.exit_code == 0
        assert "SFD-12" in result.output
        assert "#0" not in result.output

    def test_preserved_work_is_offered_finalization_and_never_a_retry(
        self, tmp_path: Path
    ):
        """awaiting_publication: publish the SAME artifact, never run it again."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(
            config,
            item_id="SFD-12",
            tracker="linear",
            issue_num=0,
            status="awaiting_publication",
        )

        result = self._invoke(config, "--run", "r1")

        assert result.exit_code == 0
        assert "awaiting_publication" in result.output
        assert "finalize_publication" in result.output
        assert "publication-finalization" in result.output
        assert "dispatch" not in result.output
        assert "retry" not in result.output

    def test_route_claim_is_reported_as_declared_not_enforced(self, tmp_path: Path):
        """The lane is a claim: nothing came back to check means unverified."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, status="awaiting_publication")

        result = self._invoke(config, "--run", "r1")

        assert "claude-opus-5" in result.output
        assert "unverified" in result.output

    def test_substituted_route_claim_is_named_in_the_human_render(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(
            config,
            status="awaiting_publication",
            reported_model="claude-sonnet-5",
        )

        result = self._invoke(config, "--run", "r1")

        assert "substituted" in result.output

    def test_terminal_failure_with_no_artifact_asks_for_admission(self, tmp_path: Path):
        """Nothing was preserved, so admitting the item again is the safe move."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, status="failure")

        result = self._invoke(config, "--run", "r1")

        assert "terminal" in result.output
        assert "observe_remote" in result.output or "dispatch" in result.output

    def test_unknown_run_still_exits_2_with_a_stderr_message(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config)

        result = self._invoke(config, "--run", "nope")

        assert result.exit_code == 2
        assert "not found" in result.output

    def test_unknown_run_exits_2_in_machine_mode_too(self, tmp_path: Path):
        """Scriptable error semantics survive --json."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config)

        result = self._invoke(config, "--run", "nope", "--json")

        assert result.exit_code == 2
        assert "not found" in result.output

    # -- machine render ----------------------------------------------------

    def test_machine_output_pins_the_view_revision(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, status="awaiting_publication")

        data = self._json(config)

        assert data["view_revision"].startswith("wv1:")
        assert data["work"]["view_revision"] == data["view_revision"]
        # Same facts, same revision — a caller may compare two reads directly.
        assert self._json(config)["view_revision"] == data["view_revision"]

    def test_machine_output_pins_the_route_claim(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(
            config, status="awaiting_publication", reported_model="claude-sonnet-5"
        )

        data = self._json(config)

        assert data["route"]["claim"] == "substituted"
        assert data["route"]["model"] == "claude-opus-5"
        assert data["route"]["reported_model"] == "claude-sonnet-5"
        assert data["route"]["provenance"] == "declared"

    def test_machine_output_pins_the_safest_action_and_its_stage(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, status="awaiting_publication")

        data = self._json(config)

        assert data["safest_action"]["action"] == "finalize_publication"
        assert data["safest_action"]["stage"] == "publication-finalization"
        assert data["safest_action"]["blocked_by"] is None
        assert [a["action"] for a in data["actions"]] == ["finalize_publication"]
        assert data["actions"][0]["stage"] == "publication-finalization"
        assert data["actions"][0]["target_kind"] == "run"
        assert data["actions"][0]["target_ref"] == "r1"

    def test_machine_output_ages_every_observation_it_rests_on(self, tmp_path: Path):
        """Evidence age is explicit: a reading with no timestamp says so."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(
            config,
            status="success",
            pr_url="https://example.invalid/pr/7",
            pr_state="OPEN",
        )

        data = self._json(config)

        evidence = {e["dimension"]: e for e in data["evidence"]}
        assert set(evidence) == {
            "pull_request",
            "tracker_item",
            "route_boundary",
            "review_capacity",
        }
        cached = evidence["pull_request"]
        assert cached["availability"] == "stale"
        assert cached["provenance"] == "cached"
        assert cached["age_seconds"] > 0
        assert evidence["tracker_item"]["availability"] == "unavailable"
        assert evidence["tracker_item"]["age_seconds"] is None

    def test_machine_output_carries_the_opaque_item_identity(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, item_id="SFD-12", tracker="linear", issue_num=0)

        data = self._json(config)

        assert data["item_id"] == "SFD-12"
        assert data["item_ref"] == "SFD-12"
        assert data["work"]["identity"]["source_tracker"] == "linear"
        assert data["run"]["run_id"] == "r1"

    def test_unreadable_forge_is_unavailable_and_non_healthy(self, tmp_path: Path):
        """A GitHub read that never happened is not a successful empty."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, status="success")

        data = self._json(config)

        assert data["healthy"] is False
        assert all(
            e["availability"] in ("stale", "unavailable") for e in data["evidence"]
        )

    def test_merged_artifact_with_an_unreadable_tracker_blocks_the_sync_claim(
        self, tmp_path: Path
    ):
        """Sync failure mode: never claim delivered off a reading nobody made."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(
            config,
            status="success",
            pr_url="https://example.invalid/pr/7",
            pr_state="MERGED",
        )

        data = self._json(config)

        assert data["healthy"] is False
        assert data["work"]["source"]["synchronization"] == "unknown"
        assert data["safest_action"]["action"] == "observe_remote"
        assert data["safest_action"]["blocked_by"] == "tracker_item"
        assert data["actions"] == []

    def test_preserved_work_never_offers_a_redispatch_in_machine_output(
        self, tmp_path: Path
    ):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config, status="awaiting_publication")

        data = self._json(config)

        assert data["healthy"] is False
        assert "dispatch" not in [a["action"] for a in data["actions"]]
        assert data["work"]["artifact"]["state"] == "preserved"
        assert data["work"]["artifact"]["publication"] == "pending"

    def test_machine_output_is_valid_json_only(self, tmp_path: Path):
        """No banner, no log line — stdout stays parseable."""
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config)

        result = self._invoke(config, "--run", "r1", "--json")

        assert result.exit_code == 0
        _json.loads(result.output)

    def test_machine_output_keeps_a_stable_top_level_shape(self, tmp_path: Path):
        (tmp_path / ".git").mkdir(exist_ok=True)
        config = self._config(tmp_path)
        self._admit(config)

        data = self._json(config)

        assert set(data) == {
            "run",
            "item_id",
            "item_ref",
            "view_revision",
            "composed_at",
            "healthy",
            "route",
            "safest_action",
            "actions",
            "evidence",
            "sandbox",
            "work",
        }


class TestWorkActionStages:
    """The CLI keeps five kinds of next step visibly apart."""

    @pytest.mark.parametrize(
        ("action", "stage"),
        [
            ("dispatch", "admission"),
            ("fix_checks", "independent-review"),
            ("resolve_conflict", "independent-review"),
            ("await_human_decision", "human-release"),
            ("confirm_publication_risk", "human-release"),
            ("confirm_no_change", "human-release"),
            ("finalize_publication", "publication-finalization"),
            ("address_review_feedback", "address-feedback"),
        ],
    )
    def test_each_canonical_action_declares_its_stage(self, action: str, stage: str):
        from kew.cli import _action_stage

        assert _action_stage(action) == stage

    def test_the_five_named_stages_are_distinct(self):
        from kew.cli import _action_stage

        stages = {
            _action_stage(a)
            for a in (
                "dispatch",
                "fix_checks",
                "await_human_decision",
                "finalize_publication",
                "address_review_feedback",
            )
        }
        assert len(stages) == 5

    def test_an_unmapped_action_is_named_rather_than_guessed(self):
        from kew.cli import _action_stage

        assert _action_stage("some_future_action") == "other"


class TestStatusRunDocsParity:
    """`docs/cli/status.md` must describe the command that actually ships."""

    @staticmethod
    def _docs() -> str:
        root = Path(__file__).resolve().parents[2]
        return (root / "docs" / "cli" / "status.md").read_text()

    def test_docs_describe_the_machine_contract_keys(self):
        docs = self._docs()
        assert "kew status --run <run-id> --json" in docs
        for key in (
            "run",
            "item_id",
            "view_revision",
            "composed_at",
            "healthy",
            "route",
            "safest_action",
            "actions",
            "evidence",
            "work",
        ):
            assert f"`{key}`" in docs, key

    def test_docs_name_every_stage_the_cli_renders(self):
        docs = self._docs()
        for stage in (
            "admission",
            "independent-review",
            "human-release",
            "publication-finalization",
            "address-feedback",
        ):
            assert stage in docs, stage

    def test_docs_state_the_outage_and_exit_contract(self):
        docs = self._docs().lower()
        assert "stderr and exit code 2" in docs
        assert "stderr and exit code 1" not in docs
        assert "observe_remote" in docs
        assert "never a fresh dispatch" in docs


class TestRunStoreIntegration:
    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_passes_store_to_execute_dispatch(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        """_dispatch_one passes the store to execute_dispatch."""
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 42,
            "title": "Test issue",
            "body": "body",
            "labels": [],
        }

        from kew.run_store import SqliteRunStore

        db_path = tmp_path / "dispatch.db"
        with SqliteRunStore(str(db_path)) as store:
            rc = _dispatch_one(config, force_issue=42, dry_run=False, store=store)
            assert rc == DispatchCommandResult("executed", 0)

        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["store"] is store

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_returns_failure_code(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 10,
            "title": "Failing issue",
            "body": "body",
            "labels": [],
        }

        from kew.run_store import SqliteRunStore

        db_path = tmp_path / "dispatch.db"
        with SqliteRunStore(str(db_path)) as store:
            rc = _dispatch_one(config, force_issue=10, dry_run=False, store=store)
            assert rc == DispatchCommandResult("executed", 1)

    @patch("kew.cli.select_next_issue")
    def test_dispatch_without_store_still_works(
        self,
        mock_select: MagicMock,
    ):
        """Backward compatibility: no store param means no tracking."""
        config = DispatchConfig()
        mock_select.return_value = None
        rc = _dispatch_one(config, force_issue=None, dry_run=False)
        assert rc == DispatchCommandResult("empty", 0)  # empty queue


class TestCheckPrExists:
    """check_pr_exists queries gh for a PR on the branch."""

    @patch("kew.dispatch_core.run")
    def test_returns_pr_number_when_found(self, mock_run: MagicMock):
        mock_run.return_value = MagicMock(returncode=0, stdout="123\n")
        config = DispatchConfig()
        config.project.repo = "owner/repo"
        assert check_pr_exists("agent/issue-42", config) == 123
        assert mock_run.call_args.args[0] == [
            "gh",
            "api",
            "--method",
            "GET",
            "repos/owner/repo/pulls",
            "-f",
            "head=owner:agent/issue-42",
            "-f",
            "state=all",
            "-f",
            "per_page=1",
            "--jq",
            ".[0].number // empty",
        ]

    @patch("kew.dispatch_core.run")
    def test_returns_none_when_no_pr(self, mock_run: MagicMock):
        mock_run.return_value = MagicMock(returncode=0, stdout="null\n")
        config = DispatchConfig()
        config.project.repo = "owner/repo"
        assert check_pr_exists("agent/issue-42", config) is None

    @patch("kew.dispatch_core.run")
    def test_raises_on_gh_failure(self, mock_run: MagicMock):
        import pytest

        mock_run.return_value = MagicMock(
            returncode=1, stdout="", stderr="gh: not found"
        )
        config = DispatchConfig()
        config.project.repo = "owner/repo"
        with pytest.raises(RuntimeError, match="GitHub REST PR lookup failed"):
            check_pr_exists("agent/issue-42", config)

    @patch("kew.dispatch_core.run")
    def test_rejects_missing_repo_before_building_rest_path(self, mock_run: MagicMock):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="no origin")
        with pytest.raises(RuntimeError, match="repository slug unavailable"):
            check_pr_exists("agent/issue-42", DispatchConfig())
        mock_run.assert_called_once()
        assert mock_run.call_args.args[0] == [
            "git",
            "remote",
            "get-url",
            "origin",
        ]


class TestNoChangesCompletion:
    """When agent exits 0 but no PR exists, use mark_completed_no_changes."""

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_no_pr_calls_mark_completed_no_changes(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 30,
            "title": "Verify Docker runner",
            "body": "",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=30, dry_run=False)
        assert rc == DispatchCommandResult("executed", 0)
        mock_execute_dispatch.assert_called_once()

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_pr_exists_calls_mark_completed(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 42,
            "title": "Add feature",
            "body": "",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=42, dry_run=False)
        assert rc == DispatchCommandResult("executed", 0)
        mock_execute_dispatch.assert_called_once()


class TestDuplicateDispatchGuard:
    """Guard against duplicate dispatch when triggered by both manual and CI."""

    @patch("kew.cli.execute_dispatch")
    @patch("kew.cli.remote_branch_exists", return_value=True)
    @patch("kew.cli.select_next_issue")
    def test_skips_when_remote_branch_exists(
        self,
        mock_select: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
    ):
        config = DispatchConfig()
        mock_select.return_value = {
            "number": 42,
            "title": "Test",
            "body": "",
            "labels": [],
        }
        rc = _dispatch_one(config, force_issue=42, dry_run=False)
        # Named on the command line and not dispatched: nothing ran.
        assert rc == DispatchCommandResult("refused", 0)
        mock_execute_dispatch.assert_not_called()

    @patch("kew.cli.execute_dispatch")
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.ALREADY_CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_skips_when_claim_fails(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        capsys,
    ):
        config = DispatchConfig()
        mock_select.return_value = {
            "number": 42,
            "title": "Test",
            "body": "body",
            "labels": [],
        }
        rc = _dispatch_one(config, force_issue=42, dry_run=False)
        assert rc == DispatchCommandResult("refused", 0)
        mock_execute_dispatch.assert_not_called()
        captured = capsys.readouterr()
        assert "another dispatch already claimed it" in captured.err

    @patch("kew.cli.execute_dispatch")
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.NOT_READY)
    @patch("kew.cli.select_next_issue")
    def test_not_ready_shows_label_hint(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        capsys,
    ):
        config = DispatchConfig()
        mock_select.return_value = {
            "number": 42,
            "title": "Test",
            "body": "body",
            "labels": [{"name": "enhancement"}, {"name": "content-ops"}],
        }
        rc = _dispatch_one(config, force_issue=42, dry_run=False)
        assert rc == DispatchCommandResult("refused", 0)
        mock_execute_dispatch.assert_not_called()
        captured = capsys.readouterr()
        assert "not labeled 'ready'" in captured.err
        assert "content-ops, enhancement" in captured.err
        assert "--force" not in captured.err


class TestBudgetExceeded:
    """Budget exhaustion is handled by execute_dispatch in dispatch_core."""

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_budget_exceeded_with_uncommitted_work_preserves_worktree(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 99,
            "title": "Budget test",
            "body": "",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=99, dry_run=False)
        assert rc == DispatchCommandResult("executed", 1)
        mock_execute_dispatch.assert_called_once()

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_budget_exceeded_clean_worktree_marks_completed(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        """Budget exceeded but no uncommitted work — agent may have finished."""
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 100,
            "title": "Budget clean test",
            "body": "",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=100, dry_run=False)
        assert rc == DispatchCommandResult("executed", 0)
        mock_execute_dispatch.assert_called_once()

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_budget_exceeded_does_not_mark_completed(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 42,
            "title": "Test issue",
            "body": "body",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=42, dry_run=False)
        assert rc == DispatchCommandResult("executed", 1)
        mock_execute_dispatch.assert_called_once()

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_budget_exceeded_preserves_worktree(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 7,
            "title": "Budget test",
            "body": "",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=7, dry_run=False)
        assert rc == DispatchCommandResult("executed", 1)
        mock_execute_dispatch.assert_called_once()

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_budget_exceeded_adds_budget_label(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        """Budget label handling is verified in test_dispatch_core.py.
        Here we verify _dispatch_one passes config (which has budget_exceeded label)
        through to execute_dispatch.
        """
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 42,
            "title": "Budget test",
            "body": "",
            "labels": [],
        }

        _dispatch_one(config, force_issue=42, dry_run=False)
        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["config"] is config

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_budget_exceeded_records_failure_in_store(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        """Verify _dispatch_one passes the store through."""
        config = DispatchConfig()
        config.logging.dir = str(tmp_path / "logs")
        mock_select.return_value = {
            "number": 42,
            "title": "Budget test",
            "body": "",
            "labels": [],
        }

        from kew.run_store import SqliteRunStore

        db_path = tmp_path / "dispatch.db"
        with SqliteRunStore(str(db_path)) as store:
            _dispatch_one(config, force_issue=42, dry_run=False, store=store)

        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["store"] is store


class TestNotifierIntegration:
    """Notifier is wired into _dispatch_one and run_cmd."""

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_sends_success_notification(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.alerting.notify_on_success = True
        mock_select.return_value = {
            "number": 42,
            "title": "Test issue",
            "body": "body",
            "labels": [],
        }

        notifier = MagicMock()
        rc = _dispatch_one(config, force_issue=42, dry_run=False, notifier=notifier)
        assert rc == DispatchCommandResult("executed", 0)
        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["notifier"] is notifier

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_no_success_notification_when_disabled(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.alerting.notify_on_success = False
        mock_select.return_value = {
            "number": 42,
            "title": "Test issue",
            "body": "body",
            "labels": [],
        }

        notifier = MagicMock()
        rc = _dispatch_one(config, force_issue=42, dry_run=False, notifier=notifier)
        assert rc == DispatchCommandResult("executed", 0)
        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["notifier"] is notifier

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_sends_failure_notification(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.alerting.notify_on_failure = True
        mock_select.return_value = {
            "number": 10,
            "title": "Failing issue",
            "body": "body",
            "labels": [],
        }

        notifier = MagicMock()
        rc = _dispatch_one(config, force_issue=10, dry_run=False, notifier=notifier)
        assert rc == DispatchCommandResult("executed", 1)
        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["notifier"] is notifier

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=1))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_no_failure_notification_when_disabled(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        config = DispatchConfig()
        config.alerting.notify_on_failure = False
        mock_select.return_value = {
            "number": 10,
            "title": "Failing issue",
            "body": "body",
            "labels": [],
        }

        notifier = MagicMock()
        rc = _dispatch_one(config, force_issue=10, dry_run=False, notifier=notifier)
        assert rc == DispatchCommandResult("executed", 1)
        call_kwargs = mock_execute_dispatch.call_args.kwargs
        assert call_kwargs["notifier"] is notifier

    @patch("kew.cli.execute_dispatch", return_value=DispatchOutcome(exit_code=0))
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.select_next_issue")
    def test_dispatch_no_notifier_still_works(
        self,
        mock_select: MagicMock,
        mock_claim: MagicMock,
        mock_branch_exists: MagicMock,
        mock_execute_dispatch: MagicMock,
        tmp_path: Path,
    ):
        """Backward compatibility: no notifier param means no notifications."""
        config = DispatchConfig()
        config.alerting.notify_on_success = True
        mock_select.return_value = {
            "number": 42,
            "title": "Test issue",
            "body": "body",
            "labels": [],
        }

        rc = _dispatch_one(config, force_issue=42, dry_run=False)
        assert rc == DispatchCommandResult("executed", 0)


class TestAttachCommand:
    def test_attach_command_exists(self):
        from typer.testing import CliRunner

        from kew.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["attach", "--help"])
        assert result.exit_code == 0


class TestResolveCommand:
    """kew resolve CLI command."""

    def test_resolve_help_shows_usage(self):
        result = runner.invoke(app, ["resolve", "--help"])
        assert result.exit_code == 0
        assert "PR number" in result.output or "PR_NUMBER" in result.output


class TestApproveReleasePath:
    """_dispatch_one restores 'ready' on a held issue before claiming.

    ``release_approval_hold`` runs for real; the forge boundary is the
    ``gh issue edit`` it shells, so each test reads the label edits off that.
    """

    def _held_issue(self):
        return {
            "number": 42,
            "title": "Held issue",
            "body": "",
            "labels": [{"name": "needs-approval"}, {"name": "medium"}],
        }

    @staticmethod
    def _label_edits(gh: MagicMock) -> list[list[str]]:
        return [
            c.args[0] for c in gh.call_args_list if c.args[0][1:3] == ["issue", "edit"]
        ]

    @patch("kew.labels.run", return_value=subprocess.CompletedProcess([], 0, "", ""))
    @patch("kew.cli.execute_dispatch")
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.select_next_issue")
    def test_approve_releases_held_issue_then_claims(
        self,
        mock_select: MagicMock,
        mock_remote: MagicMock,
        mock_claim: MagicMock,
        mock_execute: MagicMock,
        gh: MagicMock,
    ):
        config = DispatchConfig()
        config.project.repo = "owner/repo"
        mock_select.return_value = self._held_issue()
        mock_execute.return_value = DispatchOutcome(exit_code=0)

        rc = _dispatch_one(config, force_issue=42, dry_run=False, approve=True)

        assert rc == DispatchCommandResult("executed", 0)
        assert self._label_edits(gh) == [
            [
                "gh",
                "issue",
                "edit",
                "42",
                "--repo",
                "owner/repo",
                "--add-label",
                config.labels.ready,
                "--remove-label",
                config.approval.label,
            ]
        ]
        mock_claim.assert_called_once_with(42, config)
        kwargs = mock_execute.call_args[1]
        assert kwargs["approved"] is True
        assert kwargs["interactive"] is True

    @patch("kew.labels.run", return_value=subprocess.CompletedProcess([], 0, "", ""))
    @patch("kew.cli.execute_dispatch")
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.select_next_issue")
    def test_no_release_without_approve(
        self,
        mock_select: MagicMock,
        mock_remote: MagicMock,
        mock_claim: MagicMock,
        mock_execute: MagicMock,
        gh: MagicMock,
    ):
        config = DispatchConfig()
        mock_select.return_value = self._held_issue()
        mock_execute.return_value = DispatchOutcome(exit_code=0)

        rc = _dispatch_one(config, force_issue=42, dry_run=False)

        assert rc == DispatchCommandResult("executed", 0)
        assert self._label_edits(gh) == []
        assert mock_execute.call_args[1]["approved"] is False

    @patch("kew.labels.run", return_value=subprocess.CompletedProcess([], 0, "", ""))
    @patch("kew.cli.execute_dispatch")
    @patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED)
    @patch("kew.cli.remote_branch_exists", return_value=False)
    @patch("kew.cli.select_next_issue")
    def test_approve_on_unheld_issue_skips_release(
        self,
        mock_select: MagicMock,
        mock_remote: MagicMock,
        mock_claim: MagicMock,
        mock_execute: MagicMock,
        gh: MagicMock,
    ):
        """--approve on an issue that isn't held: no label churn, still pre-approved."""
        config = DispatchConfig()
        mock_select.return_value = {
            "number": 42,
            "title": "Ready issue",
            "body": "",
            "labels": [{"name": "ready"}],
        }
        mock_execute.return_value = DispatchOutcome(exit_code=0)

        rc = _dispatch_one(config, force_issue=42, dry_run=False, approve=True)

        assert rc == DispatchCommandResult("executed", 0)
        assert self._label_edits(gh) == []
        assert mock_execute.call_args[1]["approved"] is True


class TestVersionOption:
    """`kew --version` — eager option, importlib.metadata with fallback."""

    def test_version_exits_zero(self):
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0

    def test_version_prints_installed_distribution_version(self):
        import importlib.metadata

        expected = importlib.metadata.version("kew-cli")
        result = runner.invoke(app, ["--version"])
        assert result.output.strip() == f"kew {expected}"

    def test_version_falls_back_to_source_checkout(self, monkeypatch):
        import importlib.metadata

        import kew
        import kew.cli as cli_module

        def raise_not_found(name: str) -> str:
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(cli_module.importlib.metadata, "version", raise_not_found)
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert result.output.strip() == f"kew {kew.__version__}"

    def test_version_is_eager_and_short_circuits_commands(self):
        # Must exit before `run` executes (no mocks installed — `run`
        # would fail or produce dispatch output if it actually ran).
        result = runner.invoke(app, ["--version", "run"])
        assert result.exit_code == 0
        assert result.output.startswith("kew ")


class TestPreflightAuditContext:
    """_preflight seeds the process-wide audit repo default."""

    @patch("kew.cli.run")
    @patch("kew.cli.preflight_tools")
    def test_preflight_sets_audit_context(
        self, mock_tools, mock_run, tmp_path, monkeypatch
    ):
        import kew.audit as audit
        from kew.cli import _preflight
        from kew.config import DispatchConfig

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(audit, "_audit_repo", None)
        monkeypatch.setattr(audit, "_audit_policy_hash", None)
        monkeypatch.setattr(audit, "_audit_policy_snapshot", None)
        mock_run.return_value = MagicMock(returncode=0, stdout="")
        config = DispatchConfig()
        config.project.repo = "octo/widgets"
        config.logging.dir = str(tmp_path / "logs")
        config.branches.worktree_base = str(tmp_path / "wt")

        _preflight(config)

        assert audit._audit_repo == "octo/widgets"


def test_preflight_runner_raises_when_binary_missing(monkeypatch):
    """The dispatch preflight still hard-fails when the runner CLI is absent."""
    import typer

    from kew.cli import _preflight_runner
    from kew.config import DispatchConfig
    from kew.subprocess_utils import RunnerReachability

    monkeypatch.setattr(
        "kew.runner_preflight.inspect_runner",
        lambda config: RunnerReachability(
            runner_name="claude-code",
            binary="claude",
            binary_present=False,
            credential_detected=True,
        ),
    )
    with pytest.raises(typer.Exit):
        _preflight_runner(DispatchConfig())


def test_health_command_exit_0_when_healthy(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    import json as _json

    from kew.run_store import SqliteRunStore
    from kew.subprocess_utils import RunnerReachability

    (tmp_path / "logs").mkdir()
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n[logging]\ndir = "./logs"\n'
    )
    with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")):
        pass
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "kew.health.inspect_runners",
        lambda c: [RunnerReachability("claude-code", "claude", True, True)],
    )
    result = runner.invoke(app, ["health", "--json"])
    assert result.exit_code == 0
    payload = _json.loads(result.stdout)
    assert payload["healthy"] is True
    assert {c["name"] for c in payload["checks"]} >= {"meter_running", "audit_parses"}


def test_switchyard_health_json_reports_external_endpoint_probe(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    from kew.run_store import SqliteRunStore
    from kew.subprocess_utils import RunnerReachability
    from kew.switchyard import SwitchyardProbeResult

    (tmp_path / "logs").mkdir()
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n'
        '[logging]\ndir = "./logs"\n'
        '[inference_transport]\nmode = "switchyard"\n'
        "[inference_transport.switchyard]\n"
        'endpoint = "https://switchyard.example"\n'
        'route = "switchyard/passthrough"\n'
        'expected_version = "0.1.0"\n'
    )
    with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")):
        pass
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "kew.health.inspect_runners",
        lambda c: [RunnerReachability("claude-code", "claude", True, True)],
    )
    monkeypatch.setattr(
        "kew.cli.probe_switchyard_endpoint",
        lambda **kwargs: SwitchyardProbeResult(
            admitted=True,
            reason="ready",
            endpoint="https://switchyard.example",
            route="switchyard/passthrough",
            observed_version="0.1.0",
        ),
    )

    result = runner.invoke(app, ["health", "--json"])

    assert result.exit_code == 0
    payload = _json.loads(result.stdout)
    assert set(payload) == {"healthy", "exit_code", "window_days", "checks"}
    check = next(item for item in payload["checks"] if item["name"] == "switchyard")
    assert check["status"] == "pass"


def test_switchyard_health_json_sanitizes_diagnostic_failures(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    from kew.run_store import SqliteRunStore
    from kew.subprocess_utils import RunnerReachability
    from kew.switchyard import SwitchyardProbeResult

    (tmp_path / "logs").mkdir()
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n'
        '[logging]\ndir = "./logs"\n'
        '[inference_transport]\nmode = "switchyard"\n'
        "[inference_transport.switchyard]\n"
        'endpoint = "https://switchyard.example"\n'
        'route = "switchyard/passthrough"\n'
        'expected_version = "0.1.0"\n'
    )
    with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")):
        pass
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "kew.health.inspect_runners",
        lambda c: [RunnerReachability("claude-code", "claude", True, True)],
    )
    monkeypatch.setattr(
        "kew.cli.probe_switchyard_endpoint",
        lambda **kwargs: SwitchyardProbeResult(
            admitted=False,
            reason="unreachable",
            endpoint="https://switchyard.example",
            route="switchyard/passthrough",
        ),
    )

    result = runner.invoke(app, ["health", "--json"])

    assert result.exit_code == 1
    payload = _json.loads(result.stdout)
    check = next(item for item in payload["checks"] if item["name"] == "switchyard")
    assert check["summary"] == "refused: unreachable"
    assert "Traceback" not in result.stdout


def test_health_command_uses_db_budget_overrides(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    from datetime import UTC, datetime

    from kew.run_store import RunRecord, SqliteRunStore
    from kew.subprocess_utils import RunnerReachability

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n'
        "[budget]\ndaily_usd = 0.01\nweekly_usd = 0.01\n"
        '[logging]\ndir = "./logs"\n'
    )
    with SqliteRunStore(str(log_dir / "dispatch.db")) as store:
        store.save(
            RunRecord(
                run_id="health-override",
                issue_num=1,
                branch="b",
                status="success",
                exit_code=0,
                started_at=datetime.now(UTC),
                model="claude-sonnet-4-6",
                estimated_cost_usd=5.0,
                total_tokens=1000,
            )
        )
        for field in ("budget.daily_usd", "budget.weekly_usd"):
            store.set_config_override(
                field=field,
                value_json="10.0",
                file_value_json="0.01",
                set_at=datetime.now(UTC).isoformat(),
                set_by="test",
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "kew.health.inspect_runners",
        lambda c: [RunnerReachability("claude-code", "claude", True, True)],
    )
    result = runner.invoke(app, ["health", "--json"])

    assert result.exit_code == 0
    payload = _json.loads(result.stdout)
    spend = next(c for c in payload["checks"] if c["name"] == "spend_within_limits")
    assert spend["status"] == "pass"
    assert spend["detail"]["daily_limit"] == 10.0
    assert spend["detail"]["weekly_limit"] == 10.0


def test_health_command_exit_2_when_db_missing(tmp_path, monkeypatch):
    # logging.dir points at a dir with no dispatch.db — the gate must alarm,
    # not silently auto-create an empty db and report green.
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n[logging]\ndir = "./no-such-dir"\n'
    )
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["health"])
    assert result.exit_code == 2


def test_health_command_exit_2_when_window_invalid(tmp_path, monkeypatch):
    # --window < 1 has no well-defined retrospective semantics — fail fast.
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n[logging]\ndir = "./logs"\n'
    )
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["health", "--window", "0"])
    assert result.exit_code == 2


# kew canary tests


class _FakeProc:
    """Minimal popen stand-in: communicate() returns canned stdout + an exit code."""

    def __init__(self, lines: list[str], code: int = 0):
        self._stdout = "".join(lines)
        self.returncode = code
        self.pid = 1234

    def communicate(self, timeout: float | None = None) -> tuple[str, None]:
        return self._stdout, None


_CLAUDE_OK = [
    '{"type":"system","subtype":"init","model":"claude-sonnet-4-6"}\n',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"OK"}],'
    '"usage":{"input_tokens":12,"output_tokens":3,"cache_creation_input_tokens":0,'
    '"cache_read_input_tokens":0}}}\n',
    '{"type":"result","subtype":"success","session_id":"sess_ok","stop_reason":"end_turn"}\n',
]
_CLAUDE_DRIFT = [  # usage present but output_tokens dropped to 0 (vendor broke a key)
    '{"type":"system","subtype":"init","model":"claude-sonnet-4-6"}\n',
    '{"type":"assistant","message":{"content":[{"type":"text","text":"OK"}],'
    '"usage":{"input_tokens":12,"output_tokens":0,"cache_creation_input_tokens":0,'
    '"cache_read_input_tokens":0}}}\n',
    '{"type":"result","subtype":"success","session_id":"sess_ok","stop_reason":"end_turn"}\n',
]


def test_canary_exit_0_when_healthy(monkeypatch, tmp_path):
    (tmp_path / "kew.toml").write_text('[project]\nrepo = "o/r"\n')
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.popen", return_value=_FakeProc(_CLAUDE_OK)),
    ):
        result = runner.invoke(app, ["canary", "--runner", "claude-code", "--json"])
    assert result.exit_code == 0
    payload = _json.loads(result.stdout)
    assert payload["exit_code"] == 0
    assert payload["runners"][0]["runner"] == "claude-code"
    assert payload["runners"][0]["status"] == "pass"


def test_canary_exit_1_on_drift(monkeypatch, tmp_path):
    (tmp_path / "kew.toml").write_text('[project]\nrepo = "o/r"\n')
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.popen", return_value=_FakeProc(_CLAUDE_DRIFT)),
    ):
        result = runner.invoke(app, ["canary", "--runner", "claude-code", "--json"])
    assert result.exit_code == 1
    payload = _json.loads(result.stdout)
    assert payload["runners"][0]["status"] == "fail"


def test_canary_exit_2_when_binary_absent(monkeypatch, tmp_path):
    (tmp_path / "kew.toml").write_text('[project]\nrepo = "o/r"\n')
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("time.sleep"),
        patch("kew.cli.popen", side_effect=ValueError("Unknown executable 'claude'")),
    ):
        result = runner.invoke(app, ["canary", "--runner", "claude-code", "--json"])
    assert result.exit_code == 2
    payload = _json.loads(result.stdout)
    assert payload["runners"][0]["status"] == "skip"


def test_canary_exit_2_on_timeout(monkeypatch, tmp_path):
    """A hung runner is killed on the deadline → couldn't-run skip, not a hang."""
    import subprocess

    (tmp_path / "kew.toml").write_text('[project]\nrepo = "o/r"\n')
    monkeypatch.chdir(tmp_path)

    class _HangProc:
        pid = 4321
        returncode = -9

        def communicate(self, timeout: float | None = None) -> tuple[str, None]:
            raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)

        def wait(self) -> int:
            return -9

    with (
        patch("kew.cli.preflight_tools"),
        patch("time.sleep"),
        patch("os.getpgid", return_value=4321),
        patch("os.killpg"),
        patch("kew.cli.popen", return_value=_HangProc()),
    ):
        result = runner.invoke(app, ["canary", "--runner", "claude-code", "--json"])
    assert result.exit_code == 2
    payload = _json.loads(result.stdout)
    assert payload["runners"][0]["status"] == "skip"
    assert "timed out" in payload["runners"][0]["reason"]


def test_canary_codex_model_override_is_single_runner_only():
    result = runner.invoke(
        app,
        [
            "canary",
            "--runner",
            "claude-code",
            "--runner",
            "codex",
            "--model",
            "gpt-5.6-sol",
        ],
    )
    assert result.exit_code == 2
    assert "exactly one runner" in result.output


def test_canary_exercise_resume_requires_one_resumable_runner():
    result = runner.invoke(
        app,
        ["canary", "--runner", "claude-code", "--exercise-resume"],
    )
    assert result.exit_code == 2
    assert "resume" in result.output.lower()


def test_canary_codex_unhealthy_never_launches(monkeypatch, tmp_path):
    from kew.subprocess_utils import RunnerReachability

    (tmp_path / "kew.toml").write_text('[project]\nrepo = "o/r"\n')
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch(
            "kew.cli.inspect_runner",
            return_value=RunnerReachability(
                "codex",
                "codex",
                True,
                False,
                version="0.145.0",
                version_supported=True,
            ),
        ),
        patch("kew.cli.popen") as launch,
    ):
        result = runner.invoke(
            app,
            [
                "canary",
                "--runner",
                "codex",
                "--model",
                "gpt-5.6-sol",
                "--json",
            ],
        )
    assert result.exit_code == 2
    assert "codex login unavailable" in result.output
    launch.assert_not_called()


def test_canary_model_claude_unchanged():
    """claude-code canary leg still uses agent.model or its own default."""
    from kew.cli import _CANARY_DEFAULT_MODELS, _canary_model

    config = DispatchConfig(agent={"model": "claude-opus-5"})
    assert _canary_model("claude-code", config) == "claude-opus-5"

    config_no_model = DispatchConfig(agent={"model": ""})
    assert (
        _canary_model("claude-code", config_no_model)
        == _CANARY_DEFAULT_MODELS["claude-code"]
    )


def _write_switchyard_canary_config(tmp_path, *, route="switchyard/passthrough"):
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n'
        '[inference_transport]\nmode = "switchyard"\n'
        "[inference_transport.switchyard]\n"
        'endpoint = "http://127.0.0.1:4000"\n'
        f'route = "{route}"\n'
        'expected_version = "6ff491acd7eb1ec239525a1baa015730c3d3564a"\n'
    )


def test_switchyard_canary_requires_private_record_directory_before_launch(
    monkeypatch, tmp_path
):
    _write_switchyard_canary_config(tmp_path)
    monkeypatch.chdir(tmp_path)

    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.popen") as launch,
    ):
        result = runner.invoke(app, ["canary", "--runner", "claude-code", "--json"])

    assert result.exit_code == 2
    assert "--record" in result.output
    launch.assert_not_called()


def test_switchyard_canary_dispatches_explicit_passthrough_harness(
    monkeypatch, tmp_path
):
    _write_switchyard_canary_config(tmp_path)
    record_dir = tmp_path / "records"
    record_dir.mkdir(mode=0o700)
    monkeypatch.chdir(tmp_path)
    outcome = RunnerOutcome(
        "claude-code",
        True,
        [CheckResult("proxy_healthy", "pass", "proxy healthy", {})],
    )

    with (
        patch("kew.cli.preflight_tools"),
        patch(
            "kew.canary_live.run_switchyard_passthrough_canary",
            return_value=outcome,
        ) as live,
        patch("kew.cli.popen") as standard_launch,
    ):
        result = runner.invoke(
            app,
            [
                "canary",
                "--runner",
                "claude-code",
                "--record",
                str(record_dir),
                "--json",
            ],
        )

    assert result.exit_code == 0
    live.assert_called_once()
    assert live.call_args.args[0].name == "claude-code"
    assert live.call_args.args[2] == "switchyard/passthrough"
    assert live.call_args.kwargs["record_dir"] == str(record_dir)
    standard_launch.assert_not_called()


def test_switchyard_canary_rejects_explicit_resume_flag(monkeypatch, tmp_path):
    _write_switchyard_canary_config(tmp_path)
    record_dir = tmp_path / "records"
    record_dir.mkdir(mode=0o700)
    monkeypatch.chdir(tmp_path)

    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.canary_live.popen") as launch,
    ):
        result = runner.invoke(
            app,
            [
                "canary",
                "--runner",
                "codex",
                "--record",
                str(record_dir),
                "--exercise-resume",
            ],
        )

    assert result.exit_code == 2
    assert "always exercises resume" in result.output
    launch.assert_not_called()


def test_switchyard_canary_refuses_non_passthrough_route_before_launch(
    monkeypatch, tmp_path
):
    _write_switchyard_canary_config(tmp_path, route="switchyard/random")
    record_dir = tmp_path / "records"
    record_dir.mkdir(mode=0o700)
    monkeypatch.chdir(tmp_path)

    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.cli.popen") as launch,
    ):
        result = runner.invoke(
            app,
            [
                "canary",
                "--runner",
                "claude-code",
                "--record",
                str(record_dir),
                "--json",
            ],
        )

    assert result.exit_code == 2
    assert "passthrough" in result.output.lower()
    launch.assert_not_called()


# kew approve / kew deny / kew report --notify


def _approval_repo(tmp_path):
    # a real dispatch.db (with schema) so the missing-store guard passes
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n[logging]\ndir = "./logs"\n'
    )
    (tmp_path / "logs").mkdir()
    from kew.run_store import SqliteRunStore

    with SqliteRunStore(str(tmp_path / "logs" / "dispatch.db")):
        pass


@pytest.mark.parametrize("command", ["approve", "deny"])
def test_remote_decision_query_failure_exits_two(command, monkeypatch, tmp_path):
    _approval_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.approval.apply_approval_decision", return_value="gh_error"),
    ):
        result = runner.invoke(app, [command, "42"])
    assert result.exit_code == 2, result.output
    assert "couldn't reach GitHub" in result.output


def test_approve_command_released(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    _approval_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.approval.remote_approve", return_value="released") as ra,
    ):
        result = runner.invoke(app, ["approve", "42", "--reason", "ok"])
    assert result.exit_code == 0
    assert ra.call_args.kwargs["issue_num"] == 42


def test_approve_command_not_held_exits_0(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    _approval_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.approval.remote_approve", return_value="not_held"),
    ):
        result = runner.invoke(app, ["approve", "42"])
    assert result.exit_code == 0  # idempotent no-op


def test_deny_command_denied(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    _approval_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.approval.remote_deny", return_value="denied") as rd,
    ):
        result = runner.invoke(app, ["deny", "42", "--reason", "too costly"])
    assert result.exit_code == 0
    assert rd.call_args.kwargs["issue_num"] == 42
    assert rd.call_args.kwargs["reason"] == "too costly"


def test_approve_command_unauthorized_exits_2(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    _approval_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    with (
        patch("kew.cli.preflight_tools"),
        patch("kew.approval.remote_approve", return_value="unauthorized"),
    ):
        result = runner.invoke(app, ["approve", "42"])
    assert result.exit_code == 2


def test_approve_command_missing_store_exits_2(monkeypatch, tmp_path):
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n[logging]\ndir = "./nope"\n'
    )
    monkeypatch.chdir(tmp_path)
    with patch("kew.cli.preflight_tools"):
        result = runner.invoke(app, ["approve", "42"])
    assert result.exit_code == 2  # no audit store -> fail loud, no silent no-op


def test_cli_backup_then_restore_roundtrip(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir(exist_ok=True)
    from datetime import UTC, datetime

    from kew.run_store import RunRecord, SqliteRunStore

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setenv("KEW_LOG_DIR", str(log_dir))
    with SqliteRunStore(str(log_dir / "dispatch.db")) as store:
        store.save(
            RunRecord(
                run_id="r1",
                issue_num=1,
                branch="b",
                status="success",
                exit_code=0,
                started_at=datetime.now(UTC),
            )
        )

    out = tmp_path / "backups"
    res = runner.invoke(
        app, ["--project", str(tmp_path), "backup", "--output", str(out)]
    )
    assert res.exit_code == 0, res.output
    archive = next(out.glob("*.tar.gz"))

    (log_dir / "dispatch.db").unlink()
    res2 = runner.invoke(app, ["--project", str(tmp_path), "restore", str(archive)])
    assert res2.exit_code == 0, res2.output
    with SqliteRunStore(str(log_dir / "dispatch.db")) as store:
        assert store.get("r1") is not None


@pytest.mark.parametrize("failure", ["existing_db", "unreadable"])
def test_restore_prerequisite_errors_exit_two(tmp_path, monkeypatch, failure):
    (tmp_path / ".git").mkdir(exist_ok=True)
    from kew.backup import create_backup
    from kew.run_store import SqliteRunStore

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setenv("KEW_LOG_DIR", str(log_dir))
    with SqliteRunStore(log_dir / "dispatch.db"):
        pass
    archive = tmp_path / "backup.tar.gz"
    create_backup(log_dir / "dispatch.db", None, archive)
    message = "pass --force"
    if failure == "unreadable":
        monkeypatch.setattr(
            "kew.backup.tarfile.open", MagicMock(side_effect=PermissionError("denied"))
        )
        message = "not a readable kew backup archive"

    result = runner.invoke(app, ["--project", str(tmp_path), "restore", str(archive)])

    assert result.exit_code == 2, result.output
    assert message in result.output
    assert (log_dir / "dispatch.db").is_file()


def test_cli_backup_no_db_exits_nonzero(tmp_path, monkeypatch):
    monkeypatch.setenv("KEW_LOG_DIR", str(tmp_path / "empty"))
    res = runner.invoke(app, ["backup"])
    assert res.exit_code == 2


class TestFormatRouteLine:
    """The dispatch-banner Route line surfaces route + provenance."""

    def _config(self, tmp_path, body: str):
        from kew.config import load_config

        toml = tmp_path / "kew.toml"
        toml.write_text(body)
        return load_config(config_path=toml)

    def test_file_provenance_for_routing(self, tmp_path):
        from kew.cli import _format_route_line

        cfg = self._config(
            tmp_path,
            "[routing]\n"
            'default = { runner = "claude-code", model = "claude-sonnet-4" }\n'
            'medium = { runner = "claude-code", model = "claude-opus-4-8" }\n',
        )
        line = _format_route_line(cfg, "medium")
        assert line == ("Route: claude-code / claude-opus-4-8 (routing.medium, file)")

    def test_agent_model_file_provenance(self, tmp_path):
        from kew.cli import _format_route_line

        cfg = self._config(tmp_path, '[agent]\nmodel = "claude-opus-4-8"\n')
        line = _format_route_line(cfg, "medium")
        assert line == ("Route: claude-code / claude-opus-4-8 (agent.model, file)")

    def test_override_provenance_names_actor_and_reason(self, tmp_path):
        from kew.cli import _format_route_line
        from kew.config import load_config
        from kew.run_store import SqliteRunStore

        toml = tmp_path / "kew.toml"
        toml.write_text('[agent]\nmodel = "claude-sonnet-4"\n')
        with SqliteRunStore(str(tmp_path / "d.db")) as store:
            store.set_config_override(
                field="agent.model",
                value_json='"claude-opus-4-8"',
                file_value_json='"claude-sonnet-4"',
                set_at="2026-07-16T00:00:00+00:00",
                set_by="tom",
                reason="opus race",
            )
            cfg = load_config(config_path=toml, store=store)
            line = _format_route_line(cfg, "medium", store=store)
        assert line == (
            "Route: claude-code / claude-opus-4-8 "
            "(agent.model, override by tom: opus race)"
        )


@pytest.mark.parametrize("command", ["review", "resolve"])
@pytest.mark.parametrize("raw_code", [0, 1, 2, 3, 127])
def test_remediation_cli_normalizes_executed_codes(
    command, raw_code, dispatch_boundary, tmp_path
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    target = (
        "kew.cli.dispatch_review"
        if command == "review"
        else "kew.resolve.dispatch_resolve"
    )
    with patch(
        target, return_value=SimpleNamespace(kind="executed", exit_code=raw_code)
    ):
        result = runner.invoke(app, [command, "42"])
    assert result.exit_code == int(raw_code != 0), result.output
    # Click must receive an integer, never the tagged result or raw runner code.
    assert result.exception is None or result.exception.code == 1


@pytest.mark.parametrize("command", ["review", "resolve"])
@pytest.mark.parametrize("metadata", [None, {"headRefName": ""}])
def test_remediation_metadata_failure_could_not_run(
    command, metadata, dispatch_boundary, tmp_path
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    with (
        patch(f"kew.{command}._get_pr_metadata", return_value=metadata),
        patch(f"kew.{command}.run_tracked_agent") as launch,
    ):
        result = runner.invoke(app, [command, "42"])
    assert result.exit_code == 2, result.output
    launch.assert_not_called()


@pytest.mark.parametrize("command", ["review", "resolve"])
@pytest.mark.parametrize("raw_code", [1, 2, 3, 127])
def test_remediation_cli_refusal_could_not_run(
    command, raw_code, dispatch_boundary, tmp_path
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    target = (
        "kew.cli.dispatch_review"
        if command == "review"
        else "kew.resolve.dispatch_resolve"
    )
    with patch(
        target, return_value=SimpleNamespace(kind="not_run", exit_code=raw_code)
    ):
        result = runner.invoke(app, [command, "42"])
    assert result.exit_code == 2, result.output


@pytest.mark.parametrize("command", [["run"], ["dispatch", "42"]])
@pytest.mark.parametrize(
    "category",
    [
        "budget_exceeded",
        "containment_refused",
        "publication_configuration_refused",
        "runner_preflight_refused",
        "credential_publication_refused",
        "transport_admission_refused",
        "github_auth",
        "github_unreachable",
        "fleet_stopped",
        "requeued_over_cap",
        "exception",
        "malformed_issue",
    ],
)
def test_dispatch_additional_pre_launch_categories(
    command, category, dispatch_boundary, tmp_path
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    outcome = DispatchOutcome(
        exit_code=1, category=category, reason="refused before launch"
    )
    outcome.launched = False
    with (
        patch("kew.cli.try_claim_issue", return_value=ClaimResult.CLAIMED),
        patch("kew.cli.execute_dispatch", return_value=outcome) as launch,
        patch("kew.cli.sync_outcomes"),
    ):
        result = runner.invoke(app, command)
    assert result.exit_code == 2, result.output
    assert (
        f"dispatch did not launch — {category}: refused before launch" in result.output
    )
    assert "agent exited" not in result.output
    launch.assert_called_once()


@pytest.mark.parametrize(
    "dispatch_code,launched,resolve_kind,resolve_code,query_error,expected",
    [
        (137, True, "executed", 0, False, 1),
        (1, False, "executed", 0, False, 2),
        (0, True, "not_run", 1, False, 2),
        (0, True, "executed", 127, False, 1),
        (0, True, "executed", 0, True, 2),
        (137, True, "not_run", 1, True, 2),
    ],
)
def test_round_four_fleet_retains_worker_failures(
    dispatch_boundary,
    dispatch_code,
    launched,
    resolve_kind,
    resolve_code,
    query_error,
    expected,
    tmp_path,
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    import subprocess
    from concurrent.futures import Future

    from kew.command_outcome import CommandOutcome
    from kew.overlap import DispatchOutcome
    from kew.scheduler import DispatchScheduler

    config = dispatch_boundary
    config.overlap.strategy = "off"
    config.resolve.auto = True
    scheduler = DispatchScheduler(config)
    dispatch = Future()
    dispatch.set_result(DispatchOutcome(dispatch_code, launched=launched))
    resolve = Future()
    resolve.set_result(CommandOutcome(resolve_kind, resolve_code))

    def slots(pool, futures, resolve_futures, **kwargs):
        futures[dispatch] = 42
        resolve_futures[resolve] = 87
        if query_error:
            scheduler._poll_conflicting_prs()
        return None

    with (
        patch("kew.cli.DispatchScheduler", return_value=scheduler),
        patch.object(scheduler, "_slots_for_pass", side_effect=slots),
        patch("kew.scheduler.ProcessPoolExecutor"),
        patch(
            "kew.scheduler.subprocess_run",
            side_effect=subprocess.CalledProcessError(1, "gh"),
        ),
    ):
        result = runner.invoke(app, ["run", "--drain"])
    assert result.exit_code == expected, result.output
    if dispatch_code:
        assert "Drain issue #42:" in result.output
    if resolve_code:
        assert "Drain resolve PR #87:" in result.output
    if query_error:
        assert "Drain Conflict PR query: could not run" in result.output


# ── Removed CLI spellings fail with Click's usage error ──────


def _plain(output: str) -> str:
    """Rich renders usage errors with ANSI styling; compare the plain text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


def _assert_no_such_option(result, option: str) -> None:
    assert result.exit_code == 2, result.output
    assert f"No such option '{option}'" in _plain(result.output)


def test_w43_report_export_out_is_removed(tmp_path):
    """``--out`` is gone; ``--output``/``-o`` is the spelling."""
    target = tmp_path / "pack.json"
    _assert_no_such_option(
        runner.invoke(app, ["report", "export", "--out", str(target)]), "--out"
    )
    assert not target.exists()


@pytest.mark.parametrize("flag", ["--force", "--no-force", "--no-force-probe"])
def test_w43_route_live_confirm_old_force_flags_are_removed(flag):
    """Only ``--force-probe`` exists, with no negative form."""
    with patch("kew.cli.doctor.confirm_route_live") as spend:
        result = runner.invoke(app, ["doctor", "route-live-confirm", flag])
    _assert_no_such_option(result, flag)
    spend.assert_not_called()


def test_w43_route_live_confirm_force_probe_spends_despite_fresh_evidence(
    tmp_path, monkeypatch
):
    from kew.readiness import ProbeCost
    from kew.readiness_probe import LiveConfirmation, LiveStatus

    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n'
        "[sandbox]\nenabled = false\ndangerously_skip_containment = true\n"
        f'[logging]\ndir = "{logs}"\n'
    )
    (logs / "dispatch.db").touch()
    monkeypatch.chdir(tmp_path)
    confirmed = LiveConfirmation(
        status=LiveStatus.CONFIRMED,
        fingerprint="f" * 64,
        runner="claude-code",
        requested_model="claude-opus-5",
        detail="detail",
        cost=ProbeCost.observed(0.004, "claude-code"),
        spent=True,
        probe_id="p-1",
    )
    with (
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live", return_value=confirmed) as spend,
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.CONFIRMED, None),
        ),
    ):
        result = runner.invoke(
            app, ["doctor", "route-live-confirm", "--force-probe", "--yes"]
        )
    assert result.exit_code == 0, result.output
    assert "not spending" not in result.output
    assert spend.call_args.kwargs["force"] is True


# ── One spelling per operation; removed spellings fail ────────


def _assert_no_such_command(result, command: str) -> None:
    assert result.exit_code == 2, result.output
    assert f"No such command '{command}'" in _plain(result.output)


def test_w44_run_finalize_is_removed():
    """The repair verb is top-level ``kew finalize``; ``run`` takes no ACTION."""
    with patch("kew.cli.service_verbs.finalize_publication_run") as verb:
        result = runner.invoke(app, ["run", "finalize", "run-1"])
    assert result.exit_code == 2, result.output
    assert "unexpected extra argument" in _plain(result.output)
    verb.assert_not_called()


def test_w44_finalize_requires_the_run_id():
    with patch("kew.cli.service_verbs.finalize_publication_run") as verb:
        result = runner.invoke(app, ["finalize"])
    assert result.exit_code == 2, result.output
    assert "Missing argument 'RUN_ID'" in _plain(result.output)
    verb.assert_not_called()


def test_w44_run_help_names_the_configured_runner():
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0, result.output
    text = " ".join(_plain(result.output).split())
    assert "configured runner" in text
    assert "Claude Code" not in text
    assert "--drain" in text
    for removed in ("--issue", "--approve", "--loop", "ACTION", "TARGET_RUN_ID"):
        assert removed not in text, removed


def test_w44_epic_resume_is_removed():
    """``epic continue`` adopts an orphaned worktree; ``epic resume`` is gone."""
    with patch("kew.cli.epic._prepare_resume_record") as prepare:
        result = runner.invoke(app, ["epic", "resume", "epic:x", "42"])
    _assert_no_such_command(result, "resume")
    prepare.assert_not_called()
    help_text = _plain(runner.invoke(app, ["epic", "--help"]).output)
    assert "continue" in help_text


def test_w44_top_level_sync_is_removed():
    """Outcome backfill is ``kew report sync``."""
    with patch("kew.cli.sync_outcomes") as sync:
        result = runner.invoke(app, ["sync"])
    _assert_no_such_command(result, "sync")
    sync.assert_not_called()


@pytest.mark.parametrize("flag", ["--help", "--version"])
def test_python_dash_m_kew_runs_the_cli(flag: str, tmp_path: Path) -> None:
    """``python -m kew`` runs the same Typer app as the kew script."""
    import os
    import subprocess
    import sys

    source = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "PYTHONPATH": str(source), "NO_COLOR": "1", "TERM": "dumb"}
    result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        [sys.executable, "-m", "kew", flag],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    if flag == "--help":
        assert "Usage: kew " in result.stdout
    else:
        assert result.stdout.startswith("kew ")
