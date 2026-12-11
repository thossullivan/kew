"""``kew verify`` — the merge verification, as a kew command.

The gcp host is driven entirely through the fake ``gcloud`` on PATH that the
host-provider tests use: no test here touches a real cloud, and no test runs
``scripts/verify.sh`` — what the job *is* is asserted on the composed script,
and the plumbing around it (bundle, ship, run, exit code, audit row) is
asserted end to end with the gate itself stubbed out.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from support.held_out_log import opened
from typer.testing import CliRunner

from kew.cli import app
from kew.config import DispatchConfig, VerifyConfig
from kew.host_takeovers import (
    LEASE_LAPSED_EVENT,
    LEASE_TAKEOVER_UNCONFIRMED_EVENT,
    record_lapsed_leases,
)
from kew.hosts import (
    HostNotProvisioned,
    LocalProvider,
)
from kew.hosts.provider import TakeoverLedger
from kew.merge_verify import (
    HELD_OUT_PARALLEL,
    HELD_OUT_SERIAL,
    MEMORY_GUARD_ENV,
    PHASE_GATES,
    PHASE_HELD_OUT,
    PHASE_MARK,
    PREFLIGHT_COMMAND,
    SWITCHYARD_IMAGE_ENV,
    UI_CHECK_COMMAND,
    VERIFY_EVENT,
    VerifyCandidate,
    VerifyRefused,
    VerifyResult,
    commit_parents,
    environment_probe_lines,
    environment_record_lines,
    held_out_lines,
    job_environment,
    job_script,
    killing_signal,
    main_python_lines,
    pinned_images,
    probed_suite_lines,
    record_verify_event,
    resolve_candidate,
    run_verify,
    suite_job_script,
    write_bundle,
)
from kew.run_store import SqliteRunStore
from kew.verify_ledger import (
    FLAKY_EVENT,
    GH_TIMEOUT,
    LEDGER_FAILED_EVENT,
    RESOLVED_EVENT,
    SETUP,
    phase_line,
)

runner = CliRunner()

#: What a host's log carries when the held-out phase ran both its runs clean.
#: A stubbed gate that reported no held-out phase is a verification
#: that never reported it, which fails. The phase's lines sit in its own
#: section of the log, behind its opening line (``held_out_section``).
_HELD_OUT_PASSED = opened("kew-held-out: exit 0 seconds 1\n" * 2)

_GIT = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t"]

_SWITCHYARD_INPUTS = (
    "docker/switchyard.Dockerfile",
    "kew/src/kew/_docker/docker/switchyard.Dockerfile",
    "kew/src/kew/switchyard.py",
    "kew/src/kew/switchyard_client.py",
    "kew/tests/test_agent_image_scan_gate.py",
    "kew/tests/test_switchyard_sidecar.py",
    "scripts/scan-agent-image.sh",
)

#: The line that builds the digest-tagged proxy the marked tests resolve.
_SWITCHYARD_BUILD = (
    'KEW_SWITCHYARD_IMAGE=1 KEW_SCAN_TAG="${kew_switchyard_tag}" '
    "bash ../scripts/scan-agent-image.sh --build-switchyard-only"
)


def _run(args: list[str], cwd: Path) -> str:
    completed = subprocess.run(
        args, cwd=cwd, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _run([*_GIT, "add", "--all"], repo)
    _run([*_GIT, "commit", "--quiet", "-m", message], repo)
    return _run([*_GIT, "rev-parse", "HEAD"], repo)


def _project(tmp_path: Path, *, frontend: bool = False) -> Path:
    """A project repo whose HEAD is one candidate commit ahead of ``main``."""
    repo = tmp_path
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "kew").mkdir(exist_ok=True)
    _run([*_GIT, "init", "--quiet", "-b", "main", "."], repo)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _commit(repo, "base")
    _run([*_GIT, "checkout", "--quiet", "-b", "candidate"], repo)
    if frontend:
        (repo / "frontend").mkdir()
        (repo / "frontend" / "app.ts").write_text("export const a = 1\n", "utf-8")
    else:
        (repo / "kew" / "module.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, "candidate")
    return repo


def _candidate(**overrides: Any) -> VerifyCandidate:
    fields: dict[str, Any] = {
        "ref": "HEAD",
        "ref_sha": "a" * 40,
        "base_ref": "origin/main",
        "base_sha": "b" * 40,
        "frontend_changed": False,
    }
    fields.update(overrides)
    return VerifyCandidate(**fields)


def _config(tmp_path: Path, **verify: Any) -> DispatchConfig:
    config = DispatchConfig()
    config.project.repo = "o/r"
    config.logging.dir = str(tmp_path / "logs")
    config.verify = VerifyConfig(**verify)
    return config


@pytest.fixture(autouse=True)
def _tools_registered() -> None:
    """The bundle is built with git and the local host runs sh."""
    from kew import subprocess_utils

    for tool in ("git", "sh"):
        subprocess_utils._register_optional_tool(tool)


def _enter(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in *project* as the operator would.

    ``tests/conftest.py`` already points ``kew.cli.project_root`` at
    ``tmp_path``, which is why every CLI test here builds its repository
    there: the command bundles the project root, not cwd.
    """
    monkeypatch.setenv("KEW_PROJECT", str(project))
    monkeypatch.chdir(project)


def _payload(event: Any) -> dict[str, Any]:
    """The event's payload, however the store hands it back."""
    payload = event.payload
    return payload if isinstance(payload, dict) else json.loads(payload)


def _events(log_dir: Path) -> list[Any]:
    from kew.run_store import SqliteRunStore

    with SqliteRunStore(str(log_dir / "dispatch.db")) as store:
        return store.list_audit_events(event=VERIFY_EVENT)


def _merge_main_into(repo: Path) -> tuple[str, str]:
    """Make HEAD what the drive verifies: main merged ``--no-ff`` ON the PR head.

    Main moves first, so the merge is a real two-parent commit. Returns the PR
    head and main, the merge's first and second parents.
    """
    head = _run([*_GIT, "rev-parse", "HEAD"], repo)
    _run([*_GIT, "checkout", "--quiet", "main"], repo)
    (repo / "MAIN.md").write_text("main moved\n", encoding="utf-8")
    main = _commit(repo, "main moved")
    _run([*_GIT, "checkout", "--quiet", "candidate"], repo)
    _run([*_GIT, "merge", "--quiet", "--no-ff", "--no-edit", "main"], repo)
    return head, main


class TestVerifiedCommitParents:
    """The event names the parents of the commit it verified.

    A drive verify is of a merge commit, not of the PR head; the head is that
    commit's first parent, and the work page joins the event to its item by it.
    """

    def test_a_merge_candidate_lists_the_pr_head_first_then_main(
        self, tmp_path: Path
    ) -> None:
        repo = _project(tmp_path)
        head, main = _merge_main_into(repo)
        candidate = resolve_candidate(repo)
        assert candidate.ref_parents == (head, main)

    def test_parents_git_cannot_read_are_recorded_as_none(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        assert commit_parents(repo, "f" * 40) == ()

    def test_the_recorded_event_carries_the_parents(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        head, main = _merge_main_into(repo)
        result = VerifyResult(host="local", exit_code=0, seconds=1.0, log="")
        with SqliteRunStore(str(tmp_path / "audit.db")) as store:
            record_verify_event(
                store, resolve_candidate(repo), result, config=_config(tmp_path)
            )
            [event] = store.list_audit_events(event=VERIFY_EVENT)
        payload = _payload(event)
        assert payload["ref_sha"] == _run([*_GIT, "rev-parse", "HEAD"], repo)
        assert payload["ref_parents"] == [head, main]

    def test_kew_verify_records_the_parents_of_what_it_verified(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The command an operator's ad hoc merge runs, end to end on the local
        host with its own kew.toml: nothing below the CLI is stubbed but the
        gate, which is a stand-in script in the candidate."""
        repo = _project(tmp_path)
        (repo / "kew" / "scripts").mkdir(parents=True)
        (repo / "kew" / "scripts" / "verify.sh").write_text(
            "#!/bin/sh\necho GATE RAN\n", encoding="utf-8"
        )
        (repo / "scripts").mkdir()
        (repo / "scripts" / "scan-agent-image.sh").write_text(
            "#!/bin/sh\necho PREFLIGHT RAN\n", encoding="utf-8"
        )
        _commit(repo, "a gate to run")
        head, main = _merge_main_into(repo)
        (repo / "kew.toml").write_text(
            '[project]\nrepo = "o/r"\n'
            f"[logging]\ndir = {str(repo / 'logs')!r}\n"
            '[verify]\nhost = "local"\n',
            encoding="utf-8",
        )
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        _enter(repo, monkeypatch)

        result = runner.invoke(app, ["verify", "--host", "local"])

        assert "GATE RAN" in result.output, result.output
        [event] = _events(repo / "logs")
        payload = _payload(event)
        assert payload["ref_sha"] == _run([*_GIT, "rev-parse", "HEAD"], repo)
        assert payload["ref_parents"] == [head, main]

    def test_kew_verify_records_phase_seconds_that_add_up_to_its_wall_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real local verify whose stand-in gate marks its phases, each of
        which sleeps, in the gate job and the suite job: every phase kew
        records, setup included, adds up to the wall time it measured around
        the jobs, and each marked phase took what it slept."""
        repo = _project(tmp_path)
        (repo / "kew" / "scripts").mkdir(parents=True)
        (repo / "kew" / "scripts" / "verify.sh").write_text(
            "#!/bin/sh\n"
            'if [ "$KEW_VERIFY_STAGE" = suite ]; then\n'
            '  echo "kew-phase: xdist start $(date +%s)"\n'
            "  sleep 1\n"
            '  echo "kew-phase: xdist end $(date +%s)"\n'
            "  exit 0\n"
            "fi\n"
            'echo "kew-phase: static start $(date +%s)"\n'
            "sleep 1\n"
            'echo "kew-phase: static end $(date +%s)"\n'
            'echo "kew-phase: containment start $(date +%s)"\n'
            "sleep 2\n"
            'echo "kew-phase: containment end $(date +%s)"\n',
            encoding="utf-8",
        )
        (repo / "scripts").mkdir()
        (repo / "scripts" / "scan-agent-image.sh").write_text(
            "#!/bin/sh\necho PREFLIGHT RAN\n", encoding="utf-8"
        )
        _commit(repo, "a gate that marks its phases")
        (repo / "kew.toml").write_text(
            '[project]\nrepo = "o/r"\n'
            f"[logging]\ndir = {str(repo / 'logs')!r}\n"
            '[verify]\nhost = "local"\n',
            encoding="utf-8",
        )
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        _enter(repo, monkeypatch)

        result = runner.invoke(app, ["verify", "--host", "local"])

        [event] = _events(repo / "logs")
        payload = _payload(event)
        phases = payload["phases"]
        assert {"setup", "static", "containment", "held_out"} <= set(phases), (
            result.output
        )
        total = sum(phase["seconds"] for phase in phases.values())
        assert total == pytest.approx(payload["seconds"], rel=0.05)
        assert 0 <= phases["static"]["seconds"] <= 2
        assert 1 <= phases["containment"]["seconds"] <= 3
        assert phases["static"]["outcome"] == "passed"


class TestCandidate:
    """What is verified, against what, and whether the console moved."""

    def test_the_default_ref_is_head_and_the_base_is_the_merge_base(
        self, tmp_path: Path
    ) -> None:
        repo = _project(tmp_path)
        candidate = resolve_candidate(repo)
        assert candidate.ref == "HEAD"
        assert candidate.ref_sha == _run([*_GIT, "rev-parse", "HEAD"], repo)
        assert candidate.base_sha == _run([*_GIT, "rev-parse", "main"], repo)
        assert candidate.base_ref == "main"

    def test_a_named_ref_is_resolved_to_its_commit(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        candidate = resolve_candidate(repo, ref="HEAD~1")
        assert candidate.ref_sha == _run([*_GIT, "rev-parse", "HEAD~1"], repo)

    def test_a_frontend_change_is_detected_against_the_base(
        self, tmp_path: Path
    ) -> None:
        """The candidate that touches frontend/ is the one that says so."""
        assert resolve_candidate(
            _project(tmp_path / "a", frontend=True)
        ).frontend_changed
        assert not resolve_candidate(_project(tmp_path / "b")).frontend_changed

    def test_an_unknown_ref_is_refused_before_any_host_is_touched(
        self, tmp_path: Path
    ) -> None:
        repo = _project(tmp_path)
        with pytest.raises(VerifyRefused, match="rev-parse"):
            resolve_candidate(repo, ref="no-such-ref")

    def test_an_explicit_base_sha_is_the_base_not_the_checkout_main(
        self, tmp_path: Path
    ) -> None:
        """A caller that fetched main itself names it; the checkout's own main,
        which may lag, is not consulted."""
        repo = _project(tmp_path)
        fetched = _run([*_GIT, "rev-parse", "HEAD"], repo)
        (repo / "kew" / "later.py").write_text("y = 2\n", encoding="utf-8")
        _commit(repo, "on top of the fetched main")
        candidate = resolve_candidate(repo, base_sha=fetched)
        assert candidate.base_sha == candidate.base_ref == fetched
        assert resolve_candidate(repo).base_sha != fetched

    def test_a_checkout_without_a_base_is_refused_by_name(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        with pytest.raises(VerifyRefused, match="no base"):
            resolve_candidate(repo, base="release")


class TestJob:
    """The job is kew's own gate, plus exactly what the gate needs present."""

    def test_the_script_is_umask_then_the_preflight_then_the_gate(self) -> None:
        script = job_script(_candidate(), images=[])
        gate = [
            "set -eu",
            "umask 022",
            phase_line(SETUP, "start"),
            "cd kew",
            PREFLIGHT_COMMAND,
            *environment_probe_lines(),
            *environment_record_lines(),
            *main_python_lines(),
            f'echo "{PHASE_MARK} {PHASE_GATES}"',
            *probed_suite_lines("KEW_VERIFY_STAGE=gates bash scripts/verify.sh"),
            f'echo "{PHASE_MARK} {PHASE_HELD_OUT}"',
            phase_line("held_out", "start"),
        ]
        assert script.splitlines()[: len(gate)] == gate
        # Then the held-out phase, before any pytest phase, and
        # nothing else but its closing ledger marker: the mutation
        # report runs after the merge, as its own job.
        assert script.splitlines()[len(gate) :] == [
            *held_out_lines(
                _candidate(), (HELD_OUT_PARALLEL, HELD_OUT_SERIAL), main_python=True
            ),
            phase_line("held_out", "end"),
        ]
        assert "mutmut-sampler" not in script

    def test_the_pinned_tool_preflight_runs_before_the_suite(self) -> None:
        """The scanner check, in the same script, in a mode that builds nothing,
        runs first.
        """
        script = job_script(_candidate(), images=[("codex", "kew-agent-codex:pin")])
        assert "--check-tools" in PREFLIGHT_COMMAND
        assert script.index(PREFLIGHT_COMMAND) < script.index("docker image inspect")
        assert script.index(PREFLIGHT_COMMAND) < script.index("bash scripts/verify.sh")

    def test_ui_check_runs_only_when_the_frontend_moved(self) -> None:
        """One candidate runs ui-check; the other does not."""
        moved = suite_job_script(_candidate(frontend_changed=True))
        still = suite_job_script(_candidate(frontend_changed=False))
        lines = moved.splitlines()
        start = lines.index("cd ../frontend")
        assert lines[start : start + 3] == [
            "cd ../frontend",
            UI_CHECK_COMMAND,
            "cd ../kew",
        ]
        # In the suite job, after its pytest phases; the held-out phase ran in
        # the gate job before them.
        assert moved.index("KEW_VERIFY_STAGE=suite") < moved.index(UI_CHECK_COMMAND)
        assert "kew-held-out: begin" not in moved
        assert "ui-check" not in still
        assert "ui-check" not in job_script(
            _candidate(frontend_changed=True), images=[]
        )

    def test_a_pinned_image_is_built_only_when_it_is_missing(self) -> None:
        script = job_script(_candidate(), images=[("codex", "kew-agent-codex:pin")])
        assert (
            "docker image inspect kew-agent-codex:pin >/dev/null 2>&1 || "
            "uv run kew sandbox build --runner codex" in script
        )
        # A host without docker builds nothing rather than failing the gate.
        assert "if command -v docker >/dev/null 2>&1; then" in script

    def test_only_buildable_pinned_runners_are_named(self) -> None:
        config = DispatchConfig()
        config.sandbox.images = {
            "claude-code": "kew-agent:pin",
            "codex": "kew-agent-codex:pin",
        }
        assert pinned_images(config) == [
            ("claude-code", "kew-agent:pin"),
            ("codex", "kew-agent-codex:pin"),
        ]

    def test_the_guard_base_is_the_resolved_base_sha(self, tmp_path: Path) -> None:
        environment = job_environment(
            _candidate(),
            config=_config(tmp_path),
            builds_private_images=True,
            ambient={},
        )
        assert environment[MEMORY_GUARD_ENV] == "b" * 40

    def test_an_unset_opt_in_is_not_invented_for_the_local_host(
        self, tmp_path: Path
    ) -> None:
        environment = job_environment(
            _candidate(),
            config=_config(tmp_path),
            builds_private_images=True,
            ambient={},
        )
        assert SWITCHYARD_IMAGE_ENV not in environment

    def test_configured_deselects_reach_the_job_as_pytest_addopts(
        self, tmp_path: Path
    ) -> None:
        environment = job_environment(
            _candidate(),
            config=_config(tmp_path, deselect=["tests/test_a.py::test_x"]),
            builds_private_images=False,
            ambient={},
        )
        assert environment["PYTEST_ADDOPTS"] == "--deselect tests/test_a.py::test_x"

    def test_no_declared_variable_is_credential_shaped(self, tmp_path: Path) -> None:
        from kew.hosts import refuse_credentials

        environment = job_environment(
            _candidate(),
            config=_config(tmp_path, deselect=["tests/test_a.py::test_x"]),
            builds_private_images=True,
            ambient={SWITCHYARD_IMAGE_ENV: "1"},
        )
        assert refuse_credentials(environment) == environment


class TestBundle:
    """The candidate goes in as a bundle, and the repo is only ever read."""

    def test_the_bundle_clones_to_the_candidate_commit(self, tmp_path: Path) -> None:
        repo = _project(tmp_path / "repo")
        candidate = resolve_candidate(repo, ref="HEAD~1")
        workspace = tmp_path / "work"
        workspace.mkdir()
        bundle = write_bundle(repo, candidate, workspace)
        checkout = tmp_path / "checkout"
        _run([*_GIT, "clone", "--quiet", str(bundle), str(checkout)], tmp_path)
        assert _run([*_GIT, "rev-parse", "HEAD"], checkout) == candidate.ref_sha
        # A bundle without a HEAD clones into an empty tree; this one does not.
        assert (checkout / "README.md").is_file()

    def test_the_bundle_is_written_from_a_linked_worktree(self, tmp_path: Path) -> None:
        """A linked worktree's ``.git`` is a file, so git names the objects."""
        repo = _project(tmp_path / "repo")
        linked = tmp_path / "linked"
        _run([*_GIT, "worktree", "add", "--quiet", "--detach", str(linked)], repo)
        assert (linked / ".git").is_file()
        candidate = resolve_candidate(linked)
        workspace = tmp_path / "work"
        workspace.mkdir()

        bundle = write_bundle(linked, candidate, workspace)

        checkout = tmp_path / "checkout"
        _run([*_GIT, "clone", "--quiet", str(bundle), str(checkout)], tmp_path)
        assert _run([*_GIT, "rev-parse", "HEAD"], checkout) == candidate.ref_sha
        assert (checkout / "README.md").is_file()

    def test_bundling_writes_no_ref_into_the_operators_repository(
        self, tmp_path: Path
    ) -> None:
        repo = _project(tmp_path / "repo")
        before = _run([*_GIT, "for-each-ref", "--format=%(refname)"], repo)
        workspace = tmp_path / "work"
        workspace.mkdir()
        write_bundle(repo, resolve_candidate(repo), workspace)
        assert _run([*_GIT, "for-each-ref", "--format=%(refname)"], repo) == before


class TestLocalHost:
    """A local verification exits 0 and records exactly one event."""

    def test_a_passing_merge_gate_refuses_without_a_durable_audit_receipt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kew.run_store import SqliteRunStore

        repo = _project(tmp_path)
        config = _config(repo, host="local")
        monkeypatch.setattr(
            LocalProvider,
            "_execute",
            lambda *_args, **_kwargs: (0, "gate passed\n" + _HELD_OUT_PASSED),
        )
        (repo / "logs").mkdir()
        with SqliteRunStore(str(repo / "logs" / "dispatch.db")) as store:
            store._conn.execute(
                "CREATE TRIGGER reject_verify_receipt BEFORE INSERT ON audit_events "
                "WHEN NEW.event = 'verify_completed' BEGIN "
                "SELECT RAISE(FAIL, 'audit unavailable'); END"
            )

            with pytest.raises(VerifyRefused, match="durable receipt"):
                run_verify(
                    config,
                    store=store,
                    repo_root=repo,
                    require_receipt=True,
                )

            assert store.list_audit_events(event=VERIFY_EVENT) == []


#: The test the stand-in gate fails while it is red.
_FLAKY_TEST = "tests/test_widget.py::test_spins"


class _FlakyGate:
    """A stand-in gate, committed on the candidate: it fails one test while
    the toggle file outside the checkout exists, and passes once it is gone.
    The verify runs for real on the local host, so both verifies test one
    head on one base."""

    def __init__(self, repo: Path, toggle: Path) -> None:
        self.toggle = toggle
        toggle.write_text("red\n", encoding="utf-8")
        (repo / "kew" / "scripts").mkdir(parents=True)
        rule = "=" * 20
        (repo / "kew" / "scripts" / "verify.sh").write_text(
            f'#!/bin/sh\nif [ -f "{toggle}" ]; then\n'
            f'  echo "{rule} short test summary info {rule}"\n'
            f'  echo "FAILED {_FLAKY_TEST} - AssertionError"\n'
            f'  echo "{rule} 1 failed in 1.00s {rule}"\n'
            "  exit 1\nfi\n",
            encoding="utf-8",
        )
        # The failing test's file, which a flaky issue may only name when it
        # exists at the head.
        (repo / "kew" / "tests").mkdir(exist_ok=True)
        (repo / "kew" / "tests" / "test_widget.py").write_text(
            "def test_spins():\n    pass\n", encoding="utf-8"
        )
        (repo / "scripts").mkdir()
        (repo / "scripts" / "scan-agent-image.sh").write_text(
            "#!/bin/sh\necho PREFLIGHT RAN\n", encoding="utf-8"
        )
        _commit(repo, "a gate that fails one test, then passes")

    def turn_green(self) -> None:
        self.toggle.unlink()


def _flaky_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FlakyGate:
    repo = _project(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return _FlakyGate(repo, home / "red")


def _ledger_rows(log_dir: Path, event: str) -> list[dict[str, Any]]:
    with SqliteRunStore(str(log_dir / "dispatch.db")) as store:
        return [_payload(row) for row in store.list_audit_events(event=event)]


class _TimedOutGh:
    """A forge every call of which times out; records each call's timeout."""

    def __init__(self) -> None:
        self.timeouts: list[float | None] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0)


class _RefusesTheProbe(SqliteRunStore):
    """A ledger that answers a takeover's write probe with a refusal, so the
    gcp host is refused before any work, and that refusal is recorded."""

    def probe_audit_write(self) -> None:
        raise OSError("disk full")


class TestTheLedgerAfterAVerify:
    """What resolving the PR's previous verify may do after this one."""

    def test_a_filing_that_times_out_leaves_the_verify_result_alone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The drive's red, then green, of one PR head: the flake's filing
        times out on every ``gh`` call, each bounded at 30 seconds. The green
        verify still returns its own result, and the failure is logged and
        recorded."""
        gate = _flaky_project(tmp_path, monkeypatch)
        repo = tmp_path
        config = _config(repo, host="local")
        gh = _TimedOutGh()
        (repo / "logs").mkdir()
        with SqliteRunStore(str(repo / "logs" / "dispatch.db")) as store:
            _, red = run_verify(config, store=store, repo_root=repo, pr=7, gh=gh)
            gate.turn_green()
            with caplog.at_level("WARNING", logger="kew.verify_ledger"):
                _, green = run_verify(config, store=store, repo_root=repo, pr=7, gh=gh)

        assert (red.outcome, red.exit_code) == ("failed", 1)
        assert (green.outcome, green.exit_code) == ("passed", 0)
        assert green.receipt is not None
        [resolved] = _ledger_rows(repo / "logs", RESOLVED_EVENT)
        assert resolved["class"] == "flake"
        assert gh.timeouts and set(gh.timeouts) == {GH_TIMEOUT}
        failed = _ledger_rows(repo / "logs", LEDGER_FAILED_EVENT)
        assert {row["step"] for row in failed} == {"label", "file"}
        assert all("timed out" in row["error"] for row in failed)
        assert _ledger_rows(repo / "logs", FLAKY_EVENT) == []
        assert "not filed" in caplog.text

    def test_a_bare_hand_run_verify_never_reaches_github(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``kew verify`` twice on one head, red then green, bound to no PR:
        the red is classed a flake, and no ``gh`` ever runs."""
        from kew import subprocess_utils

        gate = _flaky_project(tmp_path, monkeypatch)
        repo = tmp_path
        (repo / "kew.toml").write_text(
            '[project]\nrepo = "o/r"\n'
            f"[logging]\ndir = {str(repo / 'logs')!r}\n"
            '[verify]\nhost = "local"\n',
            encoding="utf-8",
        )
        _enter(repo, monkeypatch)
        # A `gh` that notes each call, first on PATH and in the allowlist, so a
        # command that registers its tools again still finds this one.
        ran = tmp_path / "home" / "gh-ran"
        tools = tmp_path / "home" / "bin"
        tools.mkdir()
        stub = tools / "gh"
        stub.write_text(f'#!/bin/sh\necho "$@" >> "{ran}"\n', encoding="utf-8")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "gh", str(stub))

        first = runner.invoke(app, ["verify", "--host", "local"])
        gate.turn_green()
        second = runner.invoke(app, ["verify", "--host", "local"])

        assert (first.exit_code, second.exit_code) == (1, 0), second.output
        [resolved] = _ledger_rows(repo / "logs", RESOLVED_EVENT)
        assert resolved["class"] == "flake"
        assert not ran.exists(), ran.read_text()
        assert _ledger_rows(repo / "logs", FLAKY_EVENT) == []


class TestTheGcpLeaseOutlivesNoOperator:
    """A dead verify does not leave the instance leased for hours."""

    @staticmethod
    def _configure(repo: Path) -> None:
        """A kew.toml in the project, so the command loads its own config."""
        (repo / "kew.toml").write_text(
            "[project]\n"
            'repo = "o/r"\n'
            "[logging]\n"
            f"dir = {str(repo / 'logs')!r}\n"
            "[verify]\n"
            'host = "gcp"\n'
            "[hosts.gcp]\n"
            'project = "proj"\n'
            'zone = "us-central1-a"\n'
            'instance = "verify-1"\n',
            encoding="utf-8",
        )

    def test_a_takeover_on_a_shard_thread_is_recorded(self, tmp_path: Path) -> None:
        """A sharded verify takes over on its worker threads, and a
        SQLite handle refuses every thread but its own — the write must not."""
        from kew.run_store import SqliteRunStore

        class _TakesOver(LocalProvider):
            ledgers: list[TakeoverLedger] = []

            def record_takeovers_in(self, ledger: TakeoverLedger) -> None:
                self.ledgers.append(ledger)

        provider = _TakesOver(lock_dir=tmp_path / "locks")
        failures: list[BaseException] = []

        def take_over() -> None:
            try:
                ledger = provider.ledgers[0]
                ledger.pending("gone-1-a", "t" * 32)
                ledger.settled("gone-1-a", "t" * 32, taken_by="me", confirmed=True)
            except BaseException as exc:
                failures.append(exc)

        with SqliteRunStore(str(tmp_path / "dispatch.db")) as store:
            record_lapsed_leases(store, [provider], config=_config(tmp_path))
            shard = threading.Thread(target=take_over)
            shard.start()
            shard.join()
            events = store.list_audit_events(event=LEASE_LAPSED_EVENT)

        assert failures == []
        assert [_payload(event)["holder"] for event in events] == ["gone-1-a"]


#: A child that takes a lapsed lease over and is SIGKILLed by its own store
#: the moment it would settle the takeover, i.e. right after the SSH returned.
_KILLED_AT_SETTLE = """
import os, signal, sys
from kew import subprocess_utils
from kew.config import DispatchConfig, GcpHostConfig
from kew.hosts import host_lock_dir
from kew.hosts.gcp import GcpProvider
from kew.host_takeovers import LEASE_LAPSED_EVENT, record_lapsed_leases
from kew.run_store import SqliteRunStore

class KilledAtSettle(SqliteRunStore):
    def append_audit_event_once(self, *args, **kwargs):
        if kwargs.get("event") == LEASE_LAPSED_EVENT:
            os.kill(os.getpid(), signal.SIGKILL)
        return super().append_audit_event_once(*args, **kwargs)

subprocess_utils.TOOL_PATHS.pop("gcloud", None)
provider = GcpProvider(
    GcpHostConfig(project="proj", zone="us-central1-a", instance="verify-1"),
    lock_dir=host_lock_dir(),
    sleep=lambda _: None,
)
with KilledAtSettle(sys.argv[1]) as store:
    record_lapsed_leases(store, [provider], config=DispatchConfig())
    with provider.claim():
        provider.ensure_up()
"""


#: A child that puts a takeover pending and is SIGKILLed by its own store the
#: moment that row is written, i.e. before the instance is asked for it.
_KILLED_AFTER_PENDING = _KILLED_AT_SETTLE.replace(
    """    def append_audit_event_once(self, *args, **kwargs):
        if kwargs.get("event") == LEASE_LAPSED_EVENT:
            os.kill(os.getpid(), signal.SIGKILL)
        return super().append_audit_event_once(*args, **kwargs)
""",
    """    def append_audit_event(self, *args, **kwargs):
        written = super().append_audit_event(*args, **kwargs)
        if kwargs.get("event") == "host_lease_takeover_pending":
            os.kill(os.getpid(), signal.SIGKILL)
        return written
""",
)


#: A child whose takeover's settle fails, so it leaves the row pending, and
#: which then stays alive with no claim on the host.
_ALIVE_AFTER_A_FAILED_SETTLE = _KILLED_AT_SETTLE.replace(
    "            os.kill(os.getpid(), signal.SIGKILL)",
    "            raise OSError('disk full')",
).replace(
    """    with provider.claim():
        provider.ensure_up()
""",
    """    try:
        with provider.claim():
            provider.ensure_up()
    except Exception:
        pass
    print("settle failed", flush=True)
    import time
    time.sleep(120)
""",
)


def _wait_for_file(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


class _ReleasesTheLateTakeover(SqliteRunStore):
    """Lets the delayed takeover session run once a takeover is settled
    unconfirmed, and waits for it to answer before going on."""

    def __init__(self, path: str, *, late: Path) -> None:
        super().__init__(path)
        self._late = late

    def append_audit_event_once(self, *args: Any, **kwargs: Any) -> Any:
        written = super().append_audit_event_once(*args, **kwargs)
        if kwargs.get("event") == LEASE_TAKEOVER_UNCONFIRMED_EVENT:
            (self._late / "go").touch()
            _wait_for_file(self._late / "done")
        return written


class _RefusesSettles(SqliteRunStore):
    """A ledger whose first *failures* takeover settles fail (all by default)."""

    def __init__(self, path: str, *, failures: int | None = None) -> None:
        super().__init__(path)
        self._failures = failures

    def append_audit_event_once(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("event") == LEASE_LAPSED_EVENT and self._failures != 0:
            if self._failures is not None:
                self._failures -= 1
            raise OSError("disk full")
        return super().append_audit_event_once(*args, **kwargs)


class TestHostSelection:
    """``--host`` beats ``[verify] host``; both are refused when unknown."""

    def test_an_unknown_host_is_refused_by_name(self, tmp_path: Path) -> None:
        repo = _project(tmp_path)
        with pytest.raises(VerifyRefused, match="unknown host"):
            run_verify(_config(repo), store=None, host="aws", repo_root=repo)

    def test_an_unknown_configured_host_fails_at_load(self) -> None:
        with pytest.raises(ValueError, match='must be "local"'):
            VerifyConfig(host="aws")

    def test_a_whitespace_deselect_entry_fails_at_load(self) -> None:
        with pytest.raises(ValueError, match="single-word pytest node ids"):
            VerifyConfig(deselect=["tests/a.py::t -x"])

    def test_a_negative_ceiling_fails_at_load(self) -> None:
        with pytest.raises(ValueError, match="must be 0"):
            VerifyConfig(timeout_seconds=-1)

    def test_a_zero_ceiling_leaves_the_job_unbounded(self, tmp_path: Path) -> None:
        from kew.merge_verify import build_job

        config = _config(tmp_path, timeout_seconds=0)
        provider = LocalProvider(lock_dir=tmp_path / "locks")
        assert (
            build_job(_candidate(), config=config, provider=provider).timeout_seconds
            is None
        )
        config.verify = VerifyConfig(timeout_seconds=60)
        assert (
            build_job(_candidate(), config=config, provider=provider).timeout_seconds
            == 60.0
        )

    def test_resolving_an_unknown_host_names_the_supported_host(self) -> None:
        from kew.hosts import resolve_provider

        with pytest.raises(HostNotProvisioned, match='"local"'):
            resolve_provider(DispatchConfig(), provider="aws")


class TestResultShape:
    """The outcome is read off the exit code, never inferred later."""

    @pytest.mark.parametrize(
        ("exit_code", "outcome"),
        [(0, "passed"), (1, "failed"), (None, "incomplete")],
    )
    def test_outcome_names_what_happened(
        self, exit_code: int | None, outcome: str
    ) -> None:
        result = VerifyResult(
            host="local", exit_code=exit_code, seconds=1.0, log="", error=None
        )
        assert result.outcome == outcome

    @pytest.mark.parametrize(
        ("status", "signal"),
        [
            (-9, 9),
            (-15, 15),
            (128 + 9, 9),
            (128 + 1, 1),
            (128 + 64, 64),
            (0, None),
            (1, None),
            (3, None),
            (128, None),
            (128 + 65, None),
            (255, None),
        ],
    )
    def test_a_kill_is_read_from_either_shape_and_from_nothing_else(
        self, status: int, signal: int | None
    ) -> None:
        """Both shapes a kill reaches kew in, and no status outside them.

        ``128 + N`` is a shell saying a command it ran was killed; past the
        signal range a status is the gate's own, and reading one as a kill
        would discard a real verdict.
        """
        assert killing_signal(status) == signal
