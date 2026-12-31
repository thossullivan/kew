"""CLI tests for `kew doctor` — the command must be reachable as `kew doctor`.

A single-command Typer group would
expose the check only as `kew doctor doctor` and make bare `kew doctor` error
with "Missing command".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

import kew.cli.doctor as doctor_module
from kew import subprocess_utils
from kew.cli import app
from kew.config import DispatchConfig, SandboxConfig
from kew.model_eol_snapshot import LifecycleEntry
from kew.pseudo_epics import REVIEW_EPIC_REF
from kew.review_audit import emit_review_verdict
from kew.run_store import ADVERSARIAL_REVIEW_RUN_KIND, RunRecord, SqliteRunStore
from kew.runner_liveness import RunnerLivenessResult
from kew.sandbox import _PACKAGED_IMAGE_TAGS, ImageStalenessResult

runner = CliRunner()
_REAL_TEMPORARY_STORAGE_CHECK = getattr(doctor_module, "_check_temporary_storage", None)
_REAL_RETAINED_AGENT_TAG_CHECK = getattr(
    doctor_module, "_check_retained_agent_tags", None
)

_IMAGE_LIST_FORMAT = "{{json .Repository}}\t{{json .Tag}}\t{{json .ID}}\t{{json .Size}}"
_DOCKER_CONTAINER_IMAGE_FORMAT = "{{json .Image}}"
_PODMAN_CONTAINER_IMAGE_FORMAT = "{{json .ImageID}}"
_IMAGE_ID_FORMAT = "{{json .Id}}"
_CLAUDE_PIN = "kew-agent:docker-111111111111"
_CODEX_PIN = "kew-agent-codex:docker-333333333333"
_IMAGE_A = f"sha256:{'a' * 64}"
_IMAGE_B = f"sha256:{'b' * 64}"
_IMAGE_C = f"sha256:{'c' * 64}"
_IMAGE_D = f"sha256:{'d' * 64}"


@pytest.fixture(autouse=True)
def _isolated_ledger_project(tmp_path):
    """Keep registry discovery inside the temporary test project."""
    (tmp_path / ".git").mkdir()


_REAL_GH_AUTH_STATUS = doctor_module._gh_auth_status


@pytest.fixture(autouse=True)
def _gh_is_logged_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unrelated doctor tests off the host's real ``gh`` login."""
    monkeypatch.setattr(
        doctor_module,
        "_gh_auth_status",
        lambda: _completed(["gh", "auth", "status"], stdout="Logged in"),
    )


@pytest.fixture(autouse=True)
def _editable_install_is_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unrelated doctor tests independent of the checkout running them."""
    monkeypatch.setattr("kew.cli.doctor.check_editable_staleness", lambda: None)
    monkeypatch.setattr(
        "kew.cli.doctor.check_runner_liveness",
        lambda repo: RunnerLivenessResult(configured=False),
    )
    monkeypatch.setattr(
        "kew.cli.doctor._check_temporary_storage", lambda: None, raising=False
    )
    monkeypatch.setattr(
        "kew.cli.doctor._check_retained_agent_tags",
        lambda config, container_route: None,
        raising=False,
    )


@pytest.fixture(autouse=True)
def _native_boundary_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give unrelated doctor tests a real ``kew-boundary`` executable to find."""
    shim = tmp_path / "boundary-bin" / "kew-boundary"
    shim.parent.mkdir()
    shim.write_text('#!/bin/sh\necho "kew-boundary 0.1.0"\n', encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "kew-boundary", str(shim))


def _image_row(repository: str, tag: str, identity: str, size: str) -> str:
    return "\t".join(json.dumps(value) for value in (repository, tag, identity, size))


def _container_row(reference: str) -> str:
    return json.dumps(reference)


def _runtime_repository(runtime: str, repository: str) -> str:
    if runtime == "podman":
        return f"localhost/{repository}"
    return repository


def _retained_inventory(
    images: dict[str, list[str]],
    *,
    containers: tuple[str, ...] = (),
    container_image_ids: tuple[str, ...] | None = None,
    container_returncode: int = 0,
    resolutions: dict[str, str] | None = None,
    commands: list[list[str]] | None = None,
):
    """Build a synthetic runtime inventory through the subprocess seam."""
    resolved = resolutions or {}
    observed = commands if commands is not None else []

    def run(cmd, *, check, timeout):
        observed.append(cmd)
        assert check is False
        assert timeout == 5
        if cmd[1:4] == ["image", "ls", "--all"]:
            assert cmd[4:] == [
                "--no-trunc",
                "--filter",
                f"reference={cmd[6].partition('=')[2]}",
                "--format",
                _IMAGE_LIST_FORMAT,
            ]
            repository = cmd[6].partition("=")[2]
            return _completed(cmd, stdout="\n".join(images.get(repository, ())))
        if cmd[1:4] == ["container", "ls", "--all"]:
            assert cmd[4:-1] == ["--no-trunc", "--format"]
            requested_format = cmd[-1]
            if requested_format == _DOCKER_CONTAINER_IMAGE_FORMAT:
                values = containers
            elif requested_format == _PODMAN_CONTAINER_IMAGE_FORMAT:
                values = container_image_ids or ()
            else:
                raise AssertionError(
                    f"unexpected container image format: {requested_format!r}"
                )
            return _completed(
                cmd,
                returncode=container_returncode,
                stdout="\n".join(_container_row(value) for value in values),
            )
        if cmd[1:3] == ["image", "inspect"]:
            assert cmd[3:] == ["--format", _IMAGE_ID_FORMAT, "--", cmd[-1]]
            identity = resolved.get(cmd[-1])
            if identity is None:
                return _completed(cmd, returncode=1, stderr="not found")
            return _completed(cmd, stdout=json.dumps(identity))
        raise AssertionError(f"unexpected runtime command: {cmd!r}")

    return run


def _run_retained_agent_tag_check(
    monkeypatch: pytest.MonkeyPatch,
    config: SandboxConfig,
    runtime_run,
    *,
    container_route: bool = True,
) -> tuple[str | None, list[str]]:
    messages: list[str] = []
    monkeypatch.setattr(
        doctor_module, "_check_retained_agent_tags", _REAL_RETAINED_AGENT_TAG_CHECK
    )
    monkeypatch.setattr(
        doctor_module,
        "_current_packaged_agent_pins",
        lambda: (_CLAUDE_PIN, _CODEX_PIN),
    )
    monkeypatch.setattr(
        doctor_module, "detect_runtime", lambda config: f"/bin/{config.runtime}"
    )
    monkeypatch.setattr(subprocess_utils, "run", runtime_run)
    monkeypatch.setattr(doctor_module, "_warn", messages.append)
    monkeypatch.setattr(doctor_module, "_success", messages.append)
    monkeypatch.setattr(doctor_module, "_dim", messages.append)
    issue = doctor_module._check_retained_agent_tags(config, container_route)
    return issue, messages


def _assert_only_read_only_agent_inventory(commands: list[list[str]]) -> None:
    allowed = {
        ("image", "ls"),
        ("image", "inspect"),
        ("container", "ls"),
    }
    assert commands
    assert all(tuple(command[1:3]) in allowed for command in commands)
    forbidden = {"build", "pull", "prune", "remove", "rm", "stop", "tag"}
    assert not any(forbidden.intersection(command[1:]) for command in commands)


def _write_config(tmp_path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n[agent]\nrunner = "codex"\n'
        f'[logging]\ndir = "{logs}"\n'
    )


def _write_contained_config(tmp_path, *, image: str = "kew-agent:latest") -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n[agent]\nrunner = "claude-code"\n'
        f'[sandbox.images]\nclaude-code = "{image}"\n'
        f'[logging]\ndir = "{logs}"\n'
    )


def _completed(
    cmd: list[str], returncode: int = 0, *, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def _closed_network_runtime(
    cmd: list[str], **_kwargs: object
) -> subprocess.CompletedProcess[str]:
    """A runtime that answers every call, and shows its network internal."""
    if cmd[1:3] == ["network", "inspect"]:
        internal = [{"Driver": "bridge", "Internal": True}]
        return _completed(cmd, stdout=json.dumps(internal))
    return _completed(cmd)


def _seed_review_reservation(tmp_path, *, finished_ago_seconds: int) -> None:
    """Reserve a ``review`` pseudo-epic slot + write its terminal run row,
    finished ``finished_ago_seconds`` ago, so `kew doctor` sees a review
    reservation whose run has ended (pinned iff past the terminal grace)."""
    db_path = tmp_path / "logs" / "dispatch.db"
    now = datetime.now(UTC)
    with SqliteRunStore(str(db_path)) as store:
        assert (
            store.reserve_epic_node_item_under_cap(REVIEW_EPIC_REF, "42", "rev-1", 0)
            == "reserved"
        )
        store.save(
            RunRecord(
                run_id="rev-1",
                issue_num=42,
                item_id="42",
                branch="agent/issue-42",
                status="success",
                exit_code=0,
                started_at=now - timedelta(seconds=finished_ago_seconds + 30),
                finished_at=now - timedelta(seconds=finished_ago_seconds),
                run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
            )
        )


def test_doctor_warns_for_stale_tags_in_every_exact_agent_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    inventory = {
        "kew-agent": [
            _image_row("kew-agent", "old-claude", _IMAGE_A, "1.2GB"),
            _image_row("kew-agent-proxy", "old", _IMAGE_C, "900MB"),
            _image_row("ghcr.io/example/kew-agent", "old", _IMAGE_D, "800MB"),
        ],
        "kew-agent-codex": [
            _image_row("kew-agent-codex", "old-codex", _IMAGE_B, "1.3GB"),
            _image_row("switchyard-kew-agent", "old", _IMAGE_C, "700MB"),
        ],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(),
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "2 stale retained agent tags across 2 image identities"
    assert (
        "retained-agent-tags: WARN (2 stale tags across 2 image identities)" in output
    )
    assert "kew-agent:old-claude" in output
    assert "kew-agent-codex:old-codex" in output
    assert "kew-agent-proxy" not in output
    assert "ghcr.io" not in output
    assert "switchyard" not in output
    assert commands == [
        *(
            [
                "docker",
                "image",
                "ls",
                "--all",
                "--no-trunc",
                "--filter",
                f"reference={repository}",
                "--format",
                _IMAGE_LIST_FORMAT,
            ]
            for repository in doctor_module._RETAINED_AGENT_REPOSITORIES
        ),
        [
            "docker",
            "container",
            "ls",
            "--all",
            "--no-trunc",
            "--format",
            _DOCKER_CONTAINER_IMAGE_FORMAT,
        ],
    ]
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_reports_only_exact_and_podman_localhost_agent_repositories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    inventory = {
        "kew-agent": [
            _image_row("localhost/kew-agent", "old-claude", _IMAGE_A, "1.2GB"),
            _image_row("kew-agent", "legacy-claude", _IMAGE_B, "1.1GB"),
            _image_row("localhost/kew-agent-proxy", "old", _IMAGE_C, "900MB"),
            _image_row("registry.example/kew-agent", "old", _IMAGE_D, "800MB"),
        ],
        "kew-agent-codex": [
            _image_row("localhost/kew-agent-codex", "old-codex", _IMAGE_C, "1.3GB"),
            _image_row("kew-agent-codex", "legacy-codex", _IMAGE_D, "1.2GB"),
            _image_row("localhost/team/kew-agent-codex", "old", _IMAGE_A, "700MB"),
        ],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(runtime="podman"),
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "4 stale retained agent tags across 4 image identities"
    assert "localhost/kew-agent:old-claude" in output
    assert "kew-agent:legacy-claude" in output
    assert "localhost/kew-agent-codex:old-codex" in output
    assert "kew-agent-codex:legacy-codex" in output
    assert "kew-agent-proxy" not in output
    assert "registry.example" not in output
    assert "localhost/team" not in output
    assert all(command[0] == "podman" for command in commands)
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_excludes_podman_localhost_repositories_from_docker_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    inventory = {
        "kew-agent": [
            _image_row("localhost/kew-agent", "podman-only", _IMAGE_A, "1.2GB"),
            _image_row("kew-agent", "docker-only", _IMAGE_B, "1.1GB"),
        ],
        "kew-agent-codex": [
            _image_row("localhost/kew-agent-codex", "podman-only", _IMAGE_C, "1.3GB")
        ],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(runtime="docker"),
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "1 stale retained agent tag across 1 image identity"
    assert "retained-agent-tags: kew-agent:docker-only ->" in output
    assert "retained-agent-tags: localhost/" not in output
    assert all(command[0] == "docker" for command in commands)
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_inspects_retained_tags_on_native_route_when_runtime_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    inventory = {
        "kew-agent": [_image_row("kew-agent", "old", _IMAGE_A, "1.2GB")],
        "kew-agent-codex": [],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(),
        _retained_inventory(inventory, commands=commands),
        container_route=False,
    )

    assert issue == "1 stale retained agent tag across 1 image identity"
    assert any("retained-agent-tags: WARN" in message for message in messages)
    _assert_only_read_only_agent_inventory(commands)


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_doctor_protects_both_packaged_pins_and_latest_tags(
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
) -> None:
    commands: list[list[str]] = []
    claude_repository = _runtime_repository(runtime, "kew-agent")
    codex_repository = _runtime_repository(runtime, "kew-agent-codex")
    inventory = {
        "kew-agent": [
            _image_row(claude_repository, "docker-111111111111", _IMAGE_A, "1.0GB"),
            _image_row(claude_repository, "latest", _IMAGE_B, "1.1GB"),
            _image_row(claude_repository, "old", _IMAGE_C, "1.2GB"),
        ],
        "kew-agent-codex": [
            _image_row(codex_repository, "docker-333333333333", _IMAGE_A, "1.0GB"),
            _image_row(codex_repository, "latest", _IMAGE_B, "1.1GB"),
            _image_row(codex_repository, "old", _IMAGE_D, "1.3GB"),
        ],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(runtime=runtime),
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "2 stale retained agent tags across 2 image identities"
    assert f"{claude_repository}:old" in output
    assert f"{codex_repository}:old" in output
    assert f"{claude_repository}:docker-111111111111" not in output
    assert f"{codex_repository}:docker-333333333333" not in output
    assert f"{claude_repository}:latest" not in output
    assert f"{codex_repository}:latest" not in output
    _assert_only_read_only_agent_inventory(commands)


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_doctor_protects_configured_tags_and_arbitrary_configured_aliases(
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
) -> None:
    commands: list[list[str]] = []
    arbitrary_alias = "registry.example/team/agent:configured"
    claude_repository = _runtime_repository(runtime, "kew-agent")
    codex_repository = _runtime_repository(runtime, "kew-agent-codex")
    inventory = {
        "kew-agent": [
            _image_row(claude_repository, "configured-old", _IMAGE_A, "1.0GB"),
            _image_row(claude_repository, "aliased", _IMAGE_C, "1.4GB"),
            _image_row(claude_repository, "unused", _IMAGE_D, "1.5GB"),
        ],
        "kew-agent-codex": [
            _image_row(codex_repository, "configured-old", _IMAGE_B, "1.2GB"),
            _image_row(codex_repository, "unused", _IMAGE_D, "1.5GB"),
        ],
    }
    config = SandboxConfig(
        runtime=runtime,
        image="kew-agent:configured-old",
        images={
            "codex": "kew-agent-codex:configured-old",
            "custom": arbitrary_alias,
        },
    )

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        config,
        _retained_inventory(
            inventory,
            resolutions={arbitrary_alias: _IMAGE_C},
            commands=commands,
        ),
    )

    output = "\n".join(messages)
    assert issue == "2 stale retained agent tags across 1 image identity"
    assert f"{claude_repository}:unused" in output
    assert f"{codex_repository}:unused" in output
    assert f"{claude_repository}:configured-old" not in output
    assert f"{codex_repository}:configured-old" not in output
    assert f"{claude_repository}:aliased" not in output
    assert [
        runtime,
        "image",
        "inspect",
        "--format",
        _IMAGE_ID_FORMAT,
        "--",
        arbitrary_alias,
    ] in commands
    _assert_only_read_only_agent_inventory(commands)


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_doctor_protects_running_and_stopped_container_images_by_alias_and_id(
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
) -> None:
    commands: list[list[str]] = []
    running_alias = "registry.example/team/active:run"
    claude_repository = _runtime_repository(runtime, "kew-agent")
    codex_repository = _runtime_repository(runtime, "kew-agent-codex")
    inventory = {
        "kew-agent": [
            _image_row(claude_repository, "running", _IMAGE_A, "1.0GB"),
            _image_row(claude_repository, "by-id", _IMAGE_C, "1.2GB"),
            _image_row(claude_repository, "unused", _IMAGE_D, "1.3GB"),
        ],
        "kew-agent-codex": [_image_row(codex_repository, "stopped", _IMAGE_B, "1.1GB")],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(runtime=runtime),
        _retained_inventory(
            inventory,
            containers=(
                running_alias,
                f"{codex_repository}:stopped",
                _IMAGE_C,
            ),
            container_image_ids=(_IMAGE_A, _IMAGE_B, _IMAGE_C),
            resolutions={running_alias: _IMAGE_A},
            commands=commands,
        ),
    )

    output = "\n".join(messages)
    assert issue == "1 stale retained agent tag across 1 image identity"
    assert f"{claude_repository}:unused" in output
    assert f"{claude_repository}:running" not in output
    assert f"{claude_repository}:by-id" not in output
    assert f"{codex_repository}:stopped" not in output
    assert any(
        command[1:4] == ["container", "ls", "--all"] and "--all" in command
        for command in commands
    )
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_uses_podman_container_image_ids_after_creation_alias_retag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    moved_creation_alias = "registry.example/team/base:creation"
    inventory = {
        "kew-agent": [
            _image_row("localhost/kew-agent", "running", _IMAGE_A, "1.0GB"),
            _image_row("localhost/kew-agent", "stopped", _IMAGE_B, "1.1GB"),
            _image_row("localhost/kew-agent", "unused", _IMAGE_D, "1.3GB"),
        ],
        "kew-agent-codex": [],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(runtime="podman"),
        _retained_inventory(
            inventory,
            containers=(moved_creation_alias, _IMAGE_B),
            container_image_ids=(_IMAGE_A, _IMAGE_B),
            resolutions={moved_creation_alias: _IMAGE_C},
            commands=commands,
        ),
    )

    output = "\n".join(messages)
    assert issue == "1 stale retained agent tag across 1 image identity"
    assert "localhost/kew-agent:unused" in output
    assert "localhost/kew-agent:running" not in output
    assert "localhost/kew-agent:stopped" not in output
    assert [
        "podman",
        "container",
        "ls",
        "--all",
        "--no-trunc",
        "--format",
        _PODMAN_CONTAINER_IMAGE_FORMAT,
    ] in commands
    assert not any(
        command[1:3] == ["image", "inspect"] and command[-1] == moved_creation_alias
        for command in commands
    )
    _assert_only_read_only_agent_inventory(commands)


@pytest.mark.parametrize(
    ("container_image_ids", "container_returncode"),
    [
        pytest.param(("sha256:abc",), 0, id="malformed"),
        pytest.param((_IMAGE_A,), 1, id="unavailable"),
    ],
)
def test_doctor_reports_unknown_for_untrusted_podman_container_image_inventory(
    monkeypatch: pytest.MonkeyPatch,
    container_image_ids: tuple[str, ...],
    container_returncode: int,
) -> None:
    commands: list[list[str]] = []
    inventory = {
        "kew-agent": [
            _image_row("localhost/kew-agent", "active", _IMAGE_A, "1.0GB"),
            _image_row("localhost/kew-agent", "apparently-unused", _IMAGE_D, "1.3GB"),
        ],
        "kew-agent-codex": [],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(runtime="podman"),
        _retained_inventory(
            inventory,
            containers=(_IMAGE_A,),
            container_image_ids=container_image_ids,
            container_returncode=container_returncode,
            commands=commands,
        ),
    )

    output = "\n".join(messages)
    assert issue == "retained agent tag inventory unknown"
    assert "inventory unknown" in output
    assert "localhost/kew-agent:apparently-unused" not in output
    assert "stale tags across" not in output
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_deduplicates_tag_aliases_and_logical_image_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    inventory = {
        "kew-agent": [
            _image_row("kew-agent", "old-a", _IMAGE_A, "1.25GB"),
            _image_row("kew-agent", "old-b", _IMAGE_A, "1.25GB"),
            _image_row("kew-agent", "old-b", _IMAGE_A, "1.25GB"),
        ],
        "kew-agent-codex": [],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(),
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "2 stale retained agent tags across 1 image identity"
    assert "kew-agent:old-a, kew-agent:old-b" in output
    assert output.count("logical size 1.25GB") == 1
    assert "physical" in output
    assert "reclaimed" not in output.lower()
    assert "reclaimable bytes" not in output.lower()
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_distinguishes_complete_empty_retained_tag_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(),
        _retained_inventory(
            {"kew-agent": [], "kew-agent-codex": []}, commands=commands
        ),
    )

    assert issue is None
    assert any("retained-agent-tags: PASS (no stale tags found)" in m for m in messages)
    assert not any("unknown" in m.lower() for m in messages)
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_sweeps_every_packaged_agent_image_repository() -> None:
    """Doctor's retained-tag inventory must cover every packaged agent image.

    A packaged runner whose repository is missing here falls past
    ``_exact_agent_tag`` into a live ``image inspect`` that exits 1 for an
    image this host has not built, degrading the check to "inventory unknown"
    and failing `kew doctor`.
    """
    packaged = {tag.partition(":")[0] for tag in _PACKAGED_IMAGE_TAGS.values()}

    assert packaged <= set(doctor_module._RETAINED_AGENT_REPOSITORIES)
    assert {
        f"localhost/{repository}": repository
        for repository in doctor_module._RETAINED_AGENT_REPOSITORIES
    } == doctor_module._PODMAN_AGENT_REPOSITORIES


def test_doctor_protects_configured_codex_pin_without_live_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A per-runner pin naming a packaged repository resolves from the read-only
    inventory, never through an ``image inspect`` that exits 1 for an image this
    host has not built yet."""
    commands: list[list[str]] = []
    config = SandboxConfig(images={"codex": "kew-agent-codex:docker-af2b9d079ba7"})

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        config,
        _retained_inventory({}, commands=commands),
    )

    assert issue is None
    output = "\n".join(messages)
    assert "retained-agent-tags: PASS (no stale tags found)" in output
    assert "inventory unknown" not in output
    assert not any(command[1:3] == ["image", "inspect"] for command in commands)
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_protects_the_codex_pin_and_latest_tag_it_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The codex repository is swept for stale tags, with this install's pin and
    the stock ``latest`` tag protected exactly like the other packaged images."""
    commands: list[list[str]] = []
    inventory = {
        "kew-agent-codex": [
            _image_row("kew-agent-codex", "docker-333333333333", _IMAGE_A, "1.0GB"),
            _image_row("kew-agent-codex", "latest", _IMAGE_B, "1.1GB"),
            _image_row("kew-agent-codex", "old-codex", _IMAGE_C, "1.2GB"),
        ],
    }

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        SandboxConfig(),
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "1 stale retained agent tag across 1 image identity"
    assert "kew-agent-codex:old-codex" in output
    assert "kew-agent-codex:docker-333333333333" not in output
    assert "kew-agent-codex:latest" not in output
    _assert_only_read_only_agent_inventory(commands)


def test_doctor_does_not_report_candidates_when_protected_alias_resolution_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    protected_alias = "registry.example/team/agent:active"
    inventory = {
        "kew-agent": [_image_row("kew-agent", "apparently-old", _IMAGE_A, "1GB")],
        "kew-agent-codex": [],
    }
    config = SandboxConfig(images={"custom": protected_alias})

    issue, messages = _run_retained_agent_tag_check(
        monkeypatch,
        config,
        _retained_inventory(inventory, commands=commands),
    )

    output = "\n".join(messages)
    assert issue == "retained agent tag inventory unknown"
    assert "inventory unknown" in output
    assert "kew-agent:apparently-old" not in output
    assert "stale tags across" not in output
    _assert_only_read_only_agent_inventory(commands)


def _doctor_page() -> str:
    return (
        Path(__file__).resolve().parents[2] / "docs" / "cli" / "doctor.md"
    ).read_text(encoding="utf-8")


def test_retained_agent_tag_docs_reject_storage_recovery_claims() -> None:
    lowered = _doctor_page().lower()
    assert "reclaimed bytes" not in lowered
    assert "reclaimable bytes" not in lowered


def test_retained_agent_tag_docs_name_every_repository_doctor_sweeps() -> None:
    """The page describes the inventory an operator is told to trust.

    `_RETAINED_AGENT_REPOSITORIES` is derived from the packaged image map, so
    adding a packaged runner silently widens the sweep and the page keeps
    describing the narrower one. Derived from the code rather than
    restated, so the next packaged runner fails this instead of drifting.
    """
    page = _doctor_page()
    row = next(
        line
        for line in page.splitlines()
        if line.startswith("| `retained-agent-tags` |")
    )
    section = page.split("### Retained agent tags", 1)[1]

    for repository in doctor_module._RETAINED_AGENT_REPOSITORIES:
        assert f"`{repository}`" in row, repository
        assert f"`{repository}`" in section, repository

    assert "both" not in section.lower()
    assert "both" not in row.lower()


def test_retained_agent_tag_docs_name_every_rebuild_command() -> None:
    """The page's recovery step must cover every pin the check protects.

    A protected pin whose rebuild command is absent leaves the operator who
    removed it with no documented way back.
    """
    section = _doctor_page().split("### Retained agent tags", 1)[1]

    for runner_name in _PACKAGED_IMAGE_TAGS:
        assert f"kew sandbox build --runner {runner_name}" in section, runner_name


def _run_storage_check(**kwargs) -> tuple[str | None, list[str]]:
    assert callable(_REAL_TEMPORARY_STORAGE_CHECK), (
        "the temporary-storage reporting guard was removed"
    )
    messages: list[str] = []
    with (
        patch.object(doctor_module, "_log", side_effect=messages.append),
        patch.object(doctor_module, "_warn", side_effect=messages.append),
        patch.object(doctor_module, "_success", side_effect=messages.append),
        patch.object(doctor_module, "_dim", side_effect=messages.append),
    ):
        issue = _REAL_TEMPORARY_STORAGE_CHECK(**kwargs)
    return issue, messages


def test_doctor_reports_exact_temporary_and_uv_cache_sizes(tmp_path) -> None:
    temp_root = tmp_path / "temp"
    pytest_root = temp_root / "pytest-of-owner"
    task_root = temp_root / "kew-task-123"
    uv_cache = task_root / "uv-cache"
    environment = task_root / ".venv"
    ignored = task_root / "checkout"
    explicit_cache = tmp_path / "explicit-uv"
    default_cache = tmp_path / "default-uv"
    for directory in (
        pytest_root,
        uv_cache,
        environment,
        ignored,
        explicit_cache,
        default_cache,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    pytest_file = pytest_root / "data.bin"
    pytest_file.write_bytes(b"p" * 11)
    os.link(pytest_file, pytest_root / "same-inode.bin")
    uv_cache.joinpath("cache.bin").write_bytes(b"u" * 13)
    environment.joinpath("python.bin").write_bytes(b"v" * 7)
    ignored.joinpath("source.bin").write_bytes(b"x" * 19)
    explicit_cache.joinpath("archive.bin").write_bytes(b"e" * 23)
    default_cache.joinpath("archive.bin").write_bytes(b"d" * 29)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.joinpath("private-name.bin").write_bytes(b"s" * 31)
    pytest_root.joinpath("linked-private").symlink_to(outside, target_is_directory=True)
    alias = tmp_path / "temp-alias"
    alias.symlink_to(temp_root, target_is_directory=True)

    issue, messages = _run_storage_check(
        temp_roots=(temp_root, alias),
        explicit_uv_cache=explicit_cache,
        default_uv_cache=default_cache,
    )
    output = "\n".join(messages)

    assert issue is None
    assert "pytest: 1 directory, 11 apparent bytes" in output
    assert "task caches/environments: 2 directories, 20 apparent bytes" in output
    assert f"explicit UV_CACHE_DIR ({explicit_cache}): 23 apparent bytes" in output
    assert f"uv default ({default_cache}): 29 apparent bytes" in output
    assert "private-name.bin" not in output


def test_doctor_reports_missing_storage_as_zero(tmp_path) -> None:
    issue, messages = _run_storage_check(
        temp_roots=(tmp_path / "missing-temp",),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )
    output = "\n".join(messages)

    assert issue is None
    assert "pytest: 0 directories, 0 apparent bytes" in output
    assert "task caches/environments: 0 directories, 0 apparent bytes" in output
    assert "explicit UV_CACHE_DIR: not set" in output
    assert "uv default" in output and "0 apparent bytes" in output


def test_doctor_counts_the_work_root_toward_temporary_storage(
    tmp_path, monkeypatch
) -> None:
    """The trees kew keeps under ``[paths] work_root`` are in the inventory."""
    work_root = tmp_path / "work-root"
    tree = work_root / "ledger-id" / "kew-sandbox-1-abc"
    tree.mkdir(parents=True)
    tree.joinpath("file.bin").write_bytes(b"w" * 17)
    monkeypatch.setattr(doctor_module, "_TEMP_STORAGE_WARNING_BYTES", 16)
    issue, messages = _run_storage_check(
        temp_roots=(tmp_path / "missing-temp",),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
        work_root=work_root,
    )
    output = "\n".join(messages)

    assert f"work root ({work_root}): 17 apparent bytes" in output
    assert issue == "temporary storage exceeds 2 GiB"


def test_doctors_own_inventory_measures_the_configured_work_root(
    tmp_path, monkeypatch
) -> None:
    """With no roots named, doctor measures the machine's: the work root too.

    A caller that names its own roots measures only those.
    """
    work_root = tmp_path / "configured-root"
    monkeypatch.setenv("KEW_WORK_ROOT", str(work_root))
    named = (tmp_path / "temp",)
    assert doctor_module._measured_work_root(None, None) == work_root
    assert doctor_module._measured_work_root(None, named) is None
    assert not work_root.exists(), "measuring the work root never creates it"


def test_doctor_uses_uv_supported_default_cache(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(doctor_module.Path, "home", lambda: tmp_path)
    supported_cache = getattr(doctor_module, "_supported_uv_cache_dir", None)

    assert callable(supported_cache), "the supported uv cache guard was removed"
    assert supported_cache() == tmp_path / ".cache" / "uv"


def test_doctor_reports_private_uv_cache_separately_without_losing_its_size(
    tmp_path,
) -> None:
    uv_cache = tmp_path / "kew-task" / "uv-cache"
    uv_cache.mkdir(parents=True)
    uv_cache.joinpath("archive.bin").write_bytes(b"cache")

    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=uv_cache,
        default_uv_cache=tmp_path / "missing-default",
    )
    output = "\n".join(messages)

    assert issue is None
    assert "task caches/environments: 1 directory, 5 apparent bytes" in output
    assert f"explicit UV_CACHE_DIR ({uv_cache}): 5 apparent bytes" in output


@pytest.mark.parametrize("cache_view", ["default", "explicit", "same_path"])
@pytest.mark.parametrize("cache_location", ["separate", "task"])
def test_doctor_counts_task_hardlinks_in_each_cache_view(
    tmp_path, cache_view, cache_location
) -> None:
    temp_root = tmp_path / "temp"
    environment = temp_root / "kew-task" / ".venv"
    environment.mkdir(parents=True)
    cache_parent = environment.parent if cache_location == "task" else tmp_path
    cache = cache_parent / "uv-cache"
    cache.mkdir()
    payload = cache / "payload.bin"
    payload.write_bytes(b"cache")
    linked = environment / "payload.bin"
    os.link(payload, linked)
    assert payload.stat().st_ino == linked.stat().st_ino
    assert payload.stat().st_nlink == 2
    if cache_location == "task":
        pytest_root = temp_root / "pytest-of-owner"
        pytest_root.mkdir()
        os.link(payload, pytest_root / "payload.bin")
    explicit = cache if cache_view in {"explicit", "same_path"} else None
    default = cache if cache_view in {"default", "same_path"} else tmp_path / "missing"

    issue, messages = _run_storage_check(
        temp_roots=(temp_root,), explicit_uv_cache=explicit, default_uv_cache=default
    )
    output = "\n".join(messages)

    assert issue is None
    count = "2 directories" if cache_location == "task" else "1 directory"
    task_bytes = 0 if cache_location == "task" else 5
    assert f"task caches/environments: {count}, {task_bytes} apparent bytes" in output
    if explicit is not None:
        assert f"explicit UV_CACHE_DIR ({cache}): 5 apparent bytes" in output
    if default == cache:
        assert f"uv default ({cache}): 5 apparent bytes" in output


@pytest.mark.parametrize("aliased_view", ["explicit", "default"])
def test_doctor_cache_alias_stays_unfollowed_without_hiding_real_cache(
    tmp_path, aliased_view
) -> None:
    temp_root = tmp_path / "temp"
    environment = temp_root / "kew-task" / ".venv"
    environment.mkdir(parents=True)
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    payload = cache / "payload.bin"
    payload.write_bytes(b"cache")
    os.link(payload, environment / "payload.bin")
    alias = tmp_path / "cache-alias"
    alias.symlink_to(cache, target_is_directory=True)
    explicit, default = (alias, cache) if aliased_view == "explicit" else (cache, alias)

    issue, messages = _run_storage_check(
        temp_roots=(temp_root,), explicit_uv_cache=explicit, default_uv_cache=default
    )
    output = "\n".join(messages)

    assert issue is None
    assert "incomplete lower bound" in output
    assert "PASS" not in output
    real_label = "uv default" if aliased_view == "explicit" else "explicit UV_CACHE_DIR"
    alias_label = (
        "explicit UV_CACHE_DIR" if aliased_view == "explicit" else "uv default"
    )
    assert f"{real_label} ({cache}): 5 apparent bytes" in output
    assert f"{alias_label} ({alias}): 0 apparent bytes" in output


def test_doctor_keeps_inode_dedup_shared_within_temporary_total(
    tmp_path, monkeypatch
) -> None:
    pytest_root = tmp_path / "pytest-of-owner"
    environment = tmp_path / "kew-task" / ".venv"
    pytest_root.mkdir()
    environment.mkdir(parents=True)
    payload = pytest_root / "payload.bin"
    payload.write_bytes(b"cache")
    os.link(payload, environment / "payload.bin")
    monkeypatch.setattr(doctor_module, "_TEMP_STORAGE_WARNING_BYTES", 5)

    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing",
    )
    output = "\n".join(messages)

    assert issue is None
    assert "pytest: 1 directory, 5 apparent bytes" in output
    assert "task caches/environments: 1 directory, 0 apparent bytes" in output


def test_doctor_warns_when_temporary_storage_exceeds_threshold(
    tmp_path, monkeypatch
) -> None:
    import kew.cli.doctor as doctor_module

    pytest_root = tmp_path / "pytest-of-owner"
    pytest_root.mkdir()
    pytest_root.joinpath("large.bin").write_bytes(b"large")
    monkeypatch.setattr(doctor_module, "_TEMP_STORAGE_WARNING_BYTES", 4)

    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )

    assert issue == "temporary storage exceeds 2 GiB"
    assert any("WARN" in message and "lower" not in message for message in messages)


@pytest.mark.parametrize(
    ("limit_name", "limit_value"),
    [("_STORAGE_ENTRY_LIMIT", 1), ("_STORAGE_SCAN_SECONDS", -1.0)],
)
def test_doctor_reports_bounded_inventory_as_incomplete(
    tmp_path, monkeypatch, limit_name, limit_value
) -> None:
    import kew.cli.doctor as doctor_module

    pytest_root = tmp_path / "pytest-of-owner"
    pytest_root.mkdir()
    pytest_root.joinpath("one.bin").write_bytes(b"1")
    pytest_root.joinpath("two.bin").write_bytes(b"22")
    monkeypatch.setattr(doctor_module, limit_name, limit_value)

    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )

    assert issue is None
    assert any("incomplete lower bound" in message for message in messages)


def test_doctor_reports_permission_failure_as_incomplete(tmp_path, monkeypatch) -> None:
    import kew.cli.doctor as doctor_module

    pytest_root = tmp_path / "pytest-of-owner"
    pytest_root.mkdir()
    real_scandir = doctor_module.os.scandir

    def deny_pytest_root(path):
        if _scanning_directory(path, pytest_root):
            raise PermissionError("synthetic denial")
        return real_scandir(path)

    monkeypatch.setattr(doctor_module.os, "scandir", deny_pytest_root)
    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )

    assert issue is None
    assert any("incomplete lower bound" in message for message in messages)


def test_doctor_reports_a_disappearing_entry_as_incomplete(
    tmp_path, monkeypatch
) -> None:
    pytest_root = tmp_path / "pytest-of-owner"
    pytest_root.mkdir()
    vanishing = pytest_root / "vanishing.bin"
    vanishing.write_bytes(b"gone")
    real_scandir = doctor_module.os.scandir

    class VanishingEntries:
        def __init__(self, entries):
            self.entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            vanishing.unlink()
            return iter(self.entries)

    def remove_before_metadata(path):
        iterator = real_scandir(path)
        if _scanning_directory(path, pytest_root):
            with iterator:
                return VanishingEntries(list(iterator))
        return iterator

    monkeypatch.setattr(doctor_module.os, "scandir", remove_before_metadata)
    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )

    assert issue is None
    assert any("incomplete lower bound" in message for message in messages)


def test_doctor_does_not_follow_a_replaced_directory(tmp_path, monkeypatch) -> None:
    pytest_root = tmp_path / "pytest-of-owner"
    victim = pytest_root / "nested"
    victim.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.joinpath("marker.bin").write_bytes(b"x" * 123)
    children = doctor_module._StorageInventory.children
    replaced = False

    def replace_before_descent(inventory, path):
        nonlocal replaced
        if path == victim and not replaced:
            victim.rename(pytest_root / "parked")
            victim.symlink_to(outside, target_is_directory=True)
            replaced = True
        return children(inventory, path)

    monkeypatch.setattr(
        doctor_module._StorageInventory, "children", replace_before_descent
    )
    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )
    output = "\n".join(messages)

    assert replaced
    assert "pytest: 1 directory, 0 apparent bytes" in output, output
    assert issue is None
    assert "incomplete lower bound" in output
    assert "PASS" not in output


@pytest.mark.parametrize("phase", ["tree_bytes", "children"])
def test_doctor_reports_discovered_directory_loss_as_incomplete(
    tmp_path, monkeypatch, phase
) -> None:
    pytest_root = tmp_path / "pytest-of-owner"
    pytest_root.mkdir()
    original = getattr(doctor_module._StorageInventory, phase)
    removed = False

    def remove_before_descent(inventory, path):
        nonlocal removed
        if path == pytest_root and not removed:
            pytest_root.rmdir()
            removed = True
        return original(inventory, path)

    monkeypatch.setattr(doctor_module._StorageInventory, phase, remove_before_descent)
    issue, messages = _run_storage_check(
        temp_roots=(tmp_path,),
        explicit_uv_cache=None,
        default_uv_cache=tmp_path / "missing-default",
    )

    assert removed
    assert issue is None, messages
    assert any("incomplete lower bound" in message for message in messages)
    assert not any("PASS" in message for message in messages)


def _scanning_directory(path, directory: Path) -> bool:
    if isinstance(path, int):
        opened = os.fstat(path)
        expected = directory.stat()
        return (opened.st_dev, opened.st_ino) == (expected.st_dev, expected.st_ino)
    return Path(path) == directory


def test_doctor_reports_directory_iteration_errors_as_incomplete(
    tmp_path, monkeypatch
) -> None:
    pytest_root = tmp_path / "pytest-of-owner"
    pytest_root.mkdir()
    scandir = os.scandir

    class BrokenIterator:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            return self

        def __next__(self):
            raise OSError("synthetic directory iteration failure")

    def fail_iteration(path):
        return (
            BrokenIterator()
            if _scanning_directory(path, pytest_root)
            else scandir(path)
        )

    monkeypatch.setattr(doctor_module.os, "scandir", fail_iteration)
    failure = None
    try:
        issue, messages = _run_storage_check(
            temp_roots=(tmp_path,),
            explicit_uv_cache=None,
            default_uv_cache=tmp_path / "missing-default",
        )
    except OSError as exc:
        failure = exc

    assert failure is None, f"Storage check escaped with {failure!r}"
    assert issue is None, messages
    assert any("incomplete lower bound" in message for message in messages)
    assert not any("PASS" in message for message in messages)


def test_doctor_fails_when_container_runtime_is_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_contained_config(tmp_path)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    assert "container-runtime: FAIL" in result.output
    assert "configured runtime 'docker' is not on PATH" in result.output
    assert "install 'docker'" in result.output
    assert "change [sandbox] runtime" in result.output
    assert "dangerously_skip_containment = true" in result.output


def test_doctor_reports_containment_before_required_tool_failure(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)

    with patch(
        "kew.cli.doctor.register_tools", return_value={"gh": "https://cli.github.com"}
    ):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    for check in ("container-runtime", "route-image", "allowlist-network"):
        assert f"{check}: PASS (not needed on this route" in result.output


def test_doctor_fails_plain_bridge_hidden_by_a_native_default_route(
    tmp_path, monkeypatch
) -> None:
    """A native default cannot hide another route's container network."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "credential-value-never-reported")
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        '[project]\nrepo = "o/r"\n'
        '[routing]\ndefault = { runner = "codex" }\n'
        'complex = { runner = "claude-code" }\n'
        '[sandbox.images]\nclaude-code = "kew-agent:latest"\n'
        f'[logging]\ndir = "{logs}"\n'
    )

    def inspect(cmd, **_kwargs):
        if cmd[1:] == ["network", "inspect", "kew-allowlist"]:
            network = [{"Driver": "bridge", "Internal": False}]
            return _completed(cmd, stdout=json.dumps(network))
        return _completed(cmd)

    with (
        patch.object(shutil, "which", return_value="/usr/bin/docker"),
        patch.object(subprocess, "run", side_effect=inspect),
    ):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    assert "allowlist-network: FAIL" in result.output
    assert "kew-allowlist" in result.output
    assert "acknowledge_open_egress = true" in result.output
    assert "needed by route 'claude-code' (complex)" in result.output


def _doctor_on_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    network: object = None,
    *,
    docker: bool = True,
) -> Any:
    """Run ``kew doctor`` with *toml* and *network* as the inspect document."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "credential-value-never-reported")
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n{toml}[logging]\ndir = "{logs}"\n'
    )

    def inspect(cmd, **_kwargs):
        if cmd[1:3] == ["network", "inspect"]:
            return _completed(cmd, stdout=json.dumps(network))
        return _completed(cmd)

    def which(name, *_args, **_kwargs):
        if name in ("docker", "podman", "openshell") and not docker:
            return None
        return f"/usr/bin/{name}"

    with (
        patch.object(shutil, "which", side_effect=which),
        patch.object(subprocess, "run", side_effect=inspect),
    ):
        return runner.invoke(app, ["doctor"])


_CODEX_DEFAULT = (
    '[routing]\ndefault = { runner = "codex" }\n'
    '[sandbox.images]\nclaude-code = "kew-agent:latest"\n'
)
_PLAIN_BRIDGE = [{"Driver": "bridge", "Internal": False}]


def test_doctor_checks_the_reviewers_network_behind_a_native_routing_table(
    tmp_path, monkeypatch
) -> None:
    """The adversarial reviewer launches a container whatever routing says."""
    result = _doctor_on_network(
        tmp_path,
        monkeypatch,
        "[review]\nadversarial = true\n" + _CODEX_DEFAULT,
        _PLAIN_BRIDGE,
    )

    assert result.exit_code == 1, result.output
    assert "allowlist-network: FAIL" in result.output
    assert "needed by the reviewer 'claude-code'" in result.output


def test_doctor_asks_nothing_of_a_network_no_configured_route_uses(
    tmp_path, monkeypatch
) -> None:
    """The control: no reviewer stage and native routing launch no container."""
    result = _doctor_on_network(tmp_path, monkeypatch, _CODEX_DEFAULT, _PLAIN_BRIDGE)

    assert "allowlist-network: FAIL" not in result.output
    assert "allowlist-network: PASS (not needed on this route" in result.output


def test_doctor_skips_container_checks_for_a_route_admitted_to_the_host(
    tmp_path, monkeypatch
) -> None:
    """A route that resolves to the host under the skip flag needs no container."""
    result = _doctor_on_network(
        tmp_path,
        monkeypatch,
        '[routing]\ndefault = { runner = "codex" }\n'
        'complex = { runner = "claude-code" }\n'
        '[sandbox]\nenabled = "auto"\ndangerously_skip_containment = true\n'
        '[sandbox.images]\nclaude-code = "kew-agent:latest"\n',
        _PLAIN_BRIDGE,
        docker=False,
    )

    for check in ("container-runtime", "route-image", "allowlist-network"):
        assert f"{check}: FAIL" not in result.output, result.output


def test_doctor_admits_acknowledged_open_network_with_its_warning(
    tmp_path, monkeypatch
) -> None:
    result = _doctor_on_network(
        tmp_path,
        monkeypatch,
        '[sandbox]\nnetwork = "open"\nacknowledge_open_egress = true\n'
        '[sandbox.images]\nclaude-code = "kew-agent:latest"\n',
    )

    assert "allowlist-network: PASS (network 'open' is set)" in result.output
    assert "allowlist-network: WARN (network='open'" in result.output


@pytest.mark.parametrize(
    ("network", "closed"),
    [
        pytest.param([{"Driver": "bridge", "Internal": True}], True, id="internal"),
        pytest.param([{"Driver": "null", "Internal": False}], True, id="null"),
        pytest.param([{"Driver": "host", "Internal": False}], False, id="host"),
        pytest.param([{"Driver": "macvlan", "Internal": False}], False, id="macvlan"),
        pytest.param({}, False, id="unreadable"),
    ],
)
def test_doctor_passes_only_a_network_shown_closed(
    tmp_path, monkeypatch, network, closed
) -> None:
    result = _doctor_on_network(
        tmp_path,
        monkeypatch,
        '[sandbox.images]\nclaude-code = "kew-agent:latest"\n',
        network,
    )

    assert ("allowlist-network: FAIL" not in result.output) is closed, result.output


def test_doctor_reports_offline_runner(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    monkeypatch.setattr(
        "kew.cli.doctor.check_runner_liveness",
        lambda repo: RunnerLivenessResult(
            configured=True, offline_runners=("Operator-Mac-1",)
        ),
    )
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "runner-liveness" in result.output
    assert "Operator-Mac-1" in result.output


def test_doctor_reports_stale_editable_install(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch(
            "kew.cli.doctor.check_editable_staleness",
            return_value=(
                "editable install is 3 commits behind origin/main — "
                "run git merge --ff-only origin/main"
            ),
        ),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "editable-install" in result.output
    assert "3 commits" in result.output


def test_doctor_warns_on_retired_route_without_refusing(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    config = DispatchConfig()
    config.agent.runner = "codex"
    config.agent.model = "retired-model"
    config.model_eol.snapshot_models = {
        "retired-model": LifecycleEntry(status="retired", shutdown="2026-07-01")
    }
    with (
        patch("kew.cli.doctor.load_config", return_value=config),
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "model-eol" in result.output
    assert "retired" in result.output


def test_doctor_unreadable_dispatch_db_is_skipped_not_crashed(
    tmp_path, monkeypatch
) -> None:
    """An older-schema (pre-v25), empty/foreign, or corrupt dispatch.db reaches
    the reservation query as a raw sqlite3 error — not SchemaTooNewError, which
    only rejects NEWER schemas. `kew doctor` must skip the check with the DB
    error rather than crash."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    (tmp_path / "logs" / "dispatch.db").write_text("not a sqlite database at all")
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "reservations: skipped" in result.output
    assert "unreadable" in result.output


def test_doctor_flags_pinned_review_reservation(tmp_path, monkeypatch) -> None:
    """A stranded ``review`` reservation whose run ended past the
    terminal grace must be swept by `kew doctor` (not just delegation) — it
    reports the ``review:<item>`` leak and exits non-zero."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    _seed_review_reservation(tmp_path, finished_ago_seconds=600)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "reservations: WARN (1 pinned" in result.output
    assert f"{REVIEW_EPIC_REF}:42" in result.output


def test_doctor_does_not_flag_review_reservation_within_grace(
    tmp_path, monkeypatch
) -> None:
    """A review reservation whose run finished within the terminal grace is the
    healthy just-finished window — `kew doctor` must NOT flag it (exit 0)."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    _seed_review_reservation(tmp_path, finished_ago_seconds=1)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "reservations: PASS (no pinned reservations)" in result.output


@pytest.mark.parametrize("crash_verdict", ["DEGRADED", "UNPARSEABLE"])
def test_doctor_surfaces_consecutive_degraded_review_lane(
    tmp_path, monkeypatch, crash_verdict
) -> None:
    """A dark reviewer route is visible without waiting for shadow scoring.

    Both crash verdicts count: advisory review attests DEGRADED, blocking review
    attests UNPARSEABLE — the same dark lane under two policies, so
    neither policy hides it from the operator."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    db_path = tmp_path / "logs" / "dispatch.db"
    config = DispatchConfig()
    config.review.adversarial = True
    config.review.model = "openrouter/moonshotai/kimi-k2.7-code"
    config.logging.dir = str(tmp_path / "logs")
    with SqliteRunStore(str(db_path)) as store:
        now = datetime.now(UTC)
        for index in range(3):
            store.save(
                RunRecord(
                    run_id=f"degraded-{index}",
                    issue_num=index + 1,
                    item_id=str(index + 1),
                    branch=f"agent/issue-{index + 1}",
                    status="failure",
                    exit_code=-1,
                    started_at=now,
                    finished_at=now,
                    error_category="launch_failed",
                    run_kind=ADVERSARIAL_REVIEW_RUN_KIND,
                    runner_name="opencode",
                    model=config.review.model,
                )
            )
            emit_review_verdict(
                store,
                config.review,
                pr_number=index + 1,
                item_id=str(index + 1),
                head_sha=f"head-{index}",
                review_round=1,
                verdict=crash_verdict,
                reviewer_model=config.review.model,
                run_id=f"degraded-{index}",
            )

    with (
        patch("kew.cli.doctor.load_config", return_value=config),
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    assert "degraded-review" in result.output
    assert "opencode/openrouter/moonshotai/kimi-k2.7-code" in result.output


def test_doctor_prints_canonical_db_path(tmp_path, monkeypatch) -> None:
    """kew doctor always prints the canonical dispatch.db path so operators
    know where to run raw queries."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "dispatch.db" in result.output
    assert str(tmp_path / "logs") in result.output


def test_doctor_warns_on_shadow_dispatch_db(tmp_path, monkeypatch) -> None:
    """kew doctor exits non-zero and warns when a shadow dispatch.db exists at
    CWD while the canonical store is at a different configured path."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    (tmp_path / "dispatch.db").write_bytes(b"")
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "shadow-db: WARN (found" in result.output
    canonical = str(tmp_path / "logs" / "dispatch.db")
    assert canonical in result.output


def test_doctor_no_shadow_warning_when_cwd_is_canonical(tmp_path, monkeypatch) -> None:
    """When the CWD dispatch.db IS the canonical store, no shadow warning is
    emitted."""
    monkeypatch.chdir(tmp_path)
    logs = tmp_path
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n[logging]\ndir = "{logs}"\n'
    )
    (tmp_path / "dispatch.db").write_bytes(b"")
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert "shadow dispatch.db" not in result.output


def _write_uncontained_config(tmp_path) -> None:
    """A config whose complex route resolves without a container runtime."""
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n'
        f"[sandbox]\nenabled = false\ndangerously_skip_containment = true\n"
        f'[logging]\ndir = "{logs}"\n'
    )
    (logs / "dispatch.db").touch()


def _confirmation(status, **overrides):
    from kew.readiness import ProbeCost
    from kew.readiness_probe import LiveConfirmation

    return LiveConfirmation(
        status=status,
        fingerprint="f" * 64,
        runner="claude-code",
        requested_model="claude-opus-5",
        detail=overrides.pop("detail", "detail"),
        cost=overrides.pop("cost", ProbeCost.observed(0.004, "claude-code")),
        **overrides,
    )


def test_bare_doctor_never_reaches_a_provider(tmp_path, monkeypatch) -> None:
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live") as spend,
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.UNVERIFIED, None),
        ),
    ):
        result = runner.invoke(app, ["doctor"])

    spend.assert_not_called()
    assert result.exit_code == 1, result.output
    for check in ("container-runtime", "route-image", "allowlist-network"):
        assert f"{check}: WARN (host path admitted" in result.output
    assert "live-unverified" in result.output


def test_route_live_confirm_will_not_spend_without_being_told_to(
    tmp_path, monkeypatch
) -> None:
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    with (
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live") as spend,
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.UNVERIFIED, None),
        ),
    ):
        result = runner.invoke(app, ["doctor", "route-live-confirm"], input="n\n")

    assert result.exit_code == 2, result.output
    spend.assert_not_called()


def test_route_live_confirm_reports_a_confirmed_boundary(tmp_path, monkeypatch) -> None:
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    confirmed = _confirmation(LiveStatus.CONFIRMED, spent=True, probe_id="p-1")
    with (
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live", return_value=confirmed) as spend,
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.UNVERIFIED, None),
        ),
    ):
        result = runner.invoke(app, ["doctor", "route-live-confirm", "--yes"])

    assert result.exit_code == 0, result.output
    assert spend.call_args.kwargs["complexity"] == "complex"
    assert "confirmed" in result.output
    assert "0.0040" in result.output


def test_route_live_confirm_exits_nonzero_when_the_boundary_is_not_live(
    tmp_path, monkeypatch
) -> None:
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    refuted = _confirmation(
        LiveStatus.REFUTED, spent=True, detail="expected exactly 'OK'"
    )
    with (
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live", return_value=refuted),
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.UNVERIFIED, None),
        ),
    ):
        result = runner.invoke(app, ["doctor", "route-live-confirm", "--yes"])

    assert result.exit_code == 1, result.output
    assert "NOT live" in result.output


def test_route_live_confirm_exits_two_when_the_probe_is_refused(
    tmp_path, monkeypatch
) -> None:
    """A refusal never crossed the boundary: could not run (2), not a finding."""
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    refused = _confirmation(
        LiveStatus.REFUSED, spent=False, detail="GitHub authentication failed"
    )
    with (
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live", return_value=refused),
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.UNVERIFIED, None),
        ),
    ):
        result = runner.invoke(app, ["doctor", "route-live-confirm", "--yes"])

    assert result.exit_code == 2, result.output
    assert "refused without spending" in result.output


def test_route_live_confirm_does_not_prompt_when_evidence_answers(
    tmp_path, monkeypatch
) -> None:
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    reused = _confirmation(LiveStatus.CONFIRMED, from_evidence=True, probe_id="p-1")
    with (
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.cli.doctor.confirm_route_live", return_value=reused),
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.CONFIRMED, None),
        ),
    ):
        result = runner.invoke(app, ["doctor", "route-live-confirm"])

    assert result.exit_code == 0, result.output
    assert "not spending" in result.output


def test_doctor_flags_a_route_whose_last_live_probe_failed(tmp_path, monkeypatch):
    from kew.readiness_probe import LiveStatus

    monkeypatch.chdir(tmp_path)
    _write_uncontained_config(tmp_path)
    failed = SimpleNamespace(detail="expected exactly 'OK', got 'no'")
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch(
            "kew.cli.doctor.route_live_status",
            return_value=(LiveStatus.REFUTED, failed),
        ),
    ):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    assert "route-live: FAIL (" in result.output
    assert "FAILED its last live probe" in result.output


def _write_anchor(tmp_path, *, days_old: float, timestamp: str | None = None) -> None:
    """Put one v2 anchor of the given age at the project root."""
    from kew.audit_chain import Anchor, format_anchor

    stamp = (
        timestamp
        if timestamp is not None
        else (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
    )
    (tmp_path / "audit-anchors.jsonl").write_text(
        format_anchor(
            Anchor(
                id=7,
                entry_hash="a" * 64,
                count=7,
                timestamp=stamp,
                version=2,
                ledger_id="1453f4bd-e62a-457f-8759-ad236b05cc0e",
            )
        )
        + "\n",
        encoding="utf-8",
    )


def _run_doctor():
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        return runner.invoke(app, ["doctor"])


def test_doctor_warns_when_the_newest_anchor_is_stale(tmp_path, monkeypatch) -> None:
    """The anchor workflow can die silently; an unwitnessed chain still verifies
    clean. doctor is the alarm that the witness stopped."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    _write_anchor(tmp_path, days_old=30)

    result = _run_doctor()

    assert result.exit_code == 1, result.output
    assert "anchor-age" in result.output
    assert "30.0 day(s) old" in result.output
    assert "(threshold 7)" in result.output


def test_doctor_passes_on_a_fresh_anchor(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    _write_anchor(tmp_path, days_old=1)

    result = _run_doctor()

    assert result.exit_code == 0, result.output
    assert "anchor-age" in result.output


def test_doctor_honours_a_configured_anchor_age_threshold(
    tmp_path, monkeypatch
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n[agent]\nrunner = "codex"\n'
        f'[logging]\ndir = "{logs}"\n'
        "[audit]\nanchor_max_age_days = 60\n"
    )
    monkeypatch.chdir(tmp_path)
    _write_anchor(tmp_path, days_old=30)

    result = _run_doctor()

    assert result.exit_code == 0, result.output


def test_doctor_anchor_age_threshold_of_zero_disables_the_alarm(
    tmp_path, monkeypatch
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "kew.toml").write_text(
        f'[project]\nrepo = "o/r"\n[agent]\nrunner = "codex"\n'
        f'[logging]\ndir = "{logs}"\n'
        "[audit]\nanchor_max_age_days = 0\n"
    )
    monkeypatch.chdir(tmp_path)
    _write_anchor(tmp_path, days_old=400)

    result = _run_doctor()

    assert result.exit_code == 0, result.output
    assert "anchor-age: skipped" in result.output


def test_doctor_skips_anchor_age_without_an_anchors_file(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)

    result = _run_doctor()

    assert result.exit_code == 0, result.output
    assert "anchor-age: skipped" in result.output


def test_doctor_never_reports_an_unreadable_anchor_stamp_as_fresh(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    _write_anchor(tmp_path, days_old=0, timestamp="not-a-timestamp")

    result = _run_doctor()

    assert result.exit_code == 0, result.output
    assert "anchor-age: skipped" in result.output


def test_doctor_skips_an_unparseable_anchors_file(tmp_path, monkeypatch) -> None:
    """A corrupt anchors file is a diagnostic gap, not a doctor crash."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    (tmp_path / "audit-anchors.jsonl").write_text("{not json\n", encoding="utf-8")

    result = _run_doctor()

    assert result.exit_code == 0, result.output
    assert "anchor-age: skipped" in result.output


def test_doctor_never_passes_a_future_dated_anchor(tmp_path, monkeypatch) -> None:
    """Clock skew (or a forged stamp) is not evidence that anchoring is alive."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    _write_anchor(tmp_path, days_old=-5)

    result = _run_doctor()

    assert result.exit_code == 0, result.output
    assert "anchor-age: skipped" in result.output
    assert "future" in result.output


def test_doctor_reports_the_local_host_provider(tmp_path, monkeypatch) -> None:
    """`local` is the default host and needs no cloud account, so it is named."""
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value=None),
        patch("kew.cli.doctor.register_tools", return_value={}),
    ):
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "host-local: PASS (available; no cloud account needed)" in result.output


_CHECK_ID_PATTERN = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_RESULT_FIELDS = {"id", "status", "summary", "hint", "fix", "details", "warnings"}
_HUMAN_SUMMARY_PREFIX = "kew doctor: "


def _missing_allowlist_network(cmd, **_kwargs):
    if cmd[1:] == ["network", "inspect", "kew-allowlist"]:
        return _completed(cmd, 1, stderr="network not found")
    return _completed(cmd)


def _invoke_doctor_without_network(tmp_path, monkeypatch, *args: str):
    monkeypatch.chdir(tmp_path)
    if not (tmp_path / "kew.toml").exists():
        _write_contained_config(tmp_path)
    with (
        patch("kew.cli.doctor.detect_runtime", return_value="/usr/bin/docker"),
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.subprocess_utils.run", side_effect=_missing_allowlist_network),
        patch(
            "kew.cli.doctor.evaluate_agent_image_staleness",
            return_value=ImageStalenessResult("unknown", detail="not relevant"),
        ),
    ):
        return runner.invoke(app, ["doctor", *args])


def _json_issue_ids(stdout: str) -> list[str]:
    report = json.loads(stdout)
    return [c["id"] for c in report["checks"] if c["status"] in ("warn", "fail")]


def _human_issue_ids(output: str) -> list[str]:
    """The ids the prose summary line names, read back off the rendered text."""
    summary = [line for line in output.splitlines() if _HUMAN_SUMMARY_PREFIX in line]
    assert len(summary) == 2, output
    verdict = summary[-1].split(_HUMAN_SUMMARY_PREFIX, 1)[1]
    if verdict == "all checks passed":
        return []
    return verdict.split("issue(s) found: ", 1)[1].split(", ")


def test_standalone_run_checks_never_probes_dispatch_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kew.config import load_config

    monkeypatch.chdir(tmp_path)
    _write_contained_config(tmp_path)
    _write_anchor(tmp_path, days_old=1)
    (tmp_path / "logs" / "dispatch.db").touch()
    config = load_config()

    def unexpected_probe(*args, **kwargs):
        pytest.fail("standalone doctor probed a dispatch resource")

    monkeypatch.setattr(doctor_module, "register_tools", lambda: {})
    monkeypatch.setattr(doctor_module, "_injected_credentials", unexpected_probe)
    monkeypatch.setattr(doctor_module, "detect_runtime", unexpected_probe)
    monkeypatch.setattr(doctor_module, "check_runner_liveness", unexpected_probe)
    monkeypatch.setattr(doctor_module, "check_hosts", unexpected_probe)
    monkeypatch.setattr("sqlite3.connect", unexpected_probe)

    results = doctor_module.run_checks(config, standalone=True)

    assert tuple(result.id for result in results) == doctor_module.STANDALONE_CHECK_IDS
    assert all(result.status == "ok" for result in results)


def test_standalone_doctor_reports_only_governance_checks(
    tmp_path, monkeypatch
) -> None:
    machine = _invoke_doctor_without_network(
        tmp_path, monkeypatch, "--standalone", "--json"
    )
    human = _invoke_doctor_without_network(tmp_path, monkeypatch, "--standalone")

    assert machine.exit_code == 0, machine.output
    report = json.loads(machine.stdout)
    assert report["ok"] is True
    expected = doctor_module.STANDALONE_CHECK_IDS
    assert tuple(check["id"] for check in report["checks"]) == expected
    assert human.exit_code == 0, human.output
    assert "dispatch.db:" not in human.output
    ids = re.findall(
        rf"({_CHECK_ID_PATTERN}): (?:PASS|WARN|FAIL|skipped) \(", human.output
    )
    assert tuple(ids) == expected


def test_doctor_json_prints_one_entry_per_check_with_every_field(
    tmp_path, monkeypatch
) -> None:
    result = _invoke_doctor_without_network(tmp_path, monkeypatch, "--json")

    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert report["schema"] == 1
    assert report["ok"] is False
    checks = report["checks"]
    ids = [check["id"] for check in checks]
    assert tuple(ids) == doctor_module.CHECK_IDS
    for check in checks:
        assert set(check) == _RESULT_FIELDS, check
        assert check["status"] in {"ok", "warn", "fail", "skip"}, check
        assert isinstance(check["summary"], str) and check["summary"], check
        assert check["hint"] is None or isinstance(check["hint"], str), check
        assert check["fix"] is None or isinstance(check["fix"], str), check
    for expected in (
        "required-tools",
        "container-runtime",
        "route-image",
        "allowlist-network",
        "agent-image",
        "host-local",
        "shadow-db",
        "route-live",
    ):
        assert expected in ids, (expected, ids)


def test_doctor_json_keeps_prose_off_stdout(tmp_path, monkeypatch) -> None:
    result = _invoke_doctor_without_network(tmp_path, monkeypatch, "--json")

    assert "[dispatch]" not in result.stdout
    assert "issue(s) found" not in result.stdout
    json.loads(result.stdout)


def test_doctor_check_ids_are_unique_and_well_formed() -> None:
    ids = doctor_module.CHECK_IDS
    assert len(ids) == len(set(ids)) > 0
    for check_id in ids:
        assert re.fullmatch(_CHECK_ID_PATTERN, check_id), check_id


def test_standalone_checks_form_an_ordered_subset_of_doctor_checks() -> None:
    standalone = doctor_module.STANDALONE_CHECK_IDS
    selected = set(standalone)
    assert 0 < len(standalone) < len(doctor_module.CHECK_IDS)
    assert (
        tuple(cid for cid in doctor_module.CHECK_IDS if cid in selected) == standalone
    )
    assert {"project-config", "gh-auth", "boundary-verifier"} <= selected


def test_doctor_registers_every_host_check_id(tmp_path, monkeypatch) -> None:
    from kew.hosts.diagnostics import check_hosts

    config = DispatchConfig()
    monkeypatch.setenv("PATH", str(tmp_path))

    names = {f"host-{check.name}" for check in check_hosts(config)}
    assert "host-local" in names
    assert names <= set(doctor_module.CHECK_IDS)


def test_doctor_json_missing_allowlist_network_fails_with_a_fix(
    tmp_path, monkeypatch
) -> None:
    result = _invoke_doctor_without_network(tmp_path, monkeypatch, "--json")

    checks = {check["id"]: check for check in json.loads(result.stdout)["checks"]}
    network = checks["allowlist-network"]
    assert network["status"] == "fail"
    assert network["fix"] == "kew sandbox network"
    assert "no firewall rules" in network["hint"]


def test_doctor_json_and_human_agree_on_a_real_run(tmp_path, monkeypatch) -> None:
    """Unstubbed checks: the prose and JSON name the same issues and exit alike."""
    human = _invoke_doctor_without_network(tmp_path, monkeypatch)
    machine = _invoke_doctor_without_network(tmp_path, monkeypatch, "--json")

    assert human.exit_code == machine.exit_code == 1
    assert "allowlist-network" in _json_issue_ids(machine.stdout)
    assert _human_issue_ids(human.output) == _json_issue_ids(machine.stdout)


def test_doctor_json_docs_document_the_flag_and_every_check_id() -> None:
    page = _doctor_page()
    assert "kew doctor --json" in page
    table = page.split("| Check |", 1)[1].split("\n\n", 1)[0]
    ids = re.findall(r"^\| `([^`]+)` \|", table, flags=re.MULTILINE)
    assert sorted(ids) == sorted(doctor_module.CHECK_IDS)
    standalone = page.split("## Standalone governance", 1)[1].split("\n## ", 1)[0]
    standalone_ids = re.findall(rf"`({_CHECK_ID_PATTERN})`", standalone)
    assert tuple(standalone_ids) == doctor_module.STANDALONE_CHECK_IDS


def test_doctor_json_redacts_a_credential_a_check_echoes(tmp_path, monkeypatch) -> None:
    """The machine rendering is redacted like the prose one."""
    secret = "ghp_EXAMPLEtokenVALUE1234567890abcdef"
    monkeypatch.setenv("GH_TOKEN", secret)
    echoed = RunnerLivenessResult(
        configured=True, error=f"gh api failed: bad credentials {secret}"
    )
    with patch.object(doctor_module, "check_runner_liveness", return_value=echoed):
        result = _invoke_doctor_without_network(tmp_path, monkeypatch, "--json")

    assert secret not in result.stdout
    checks = {check["id"]: check for check in json.loads(result.stdout)["checks"]}
    assert "bad credentials" in checks["runner-liveness"]["summary"]


def test_check_result_redacts_every_text_field(monkeypatch) -> None:
    from kew.readiness import CheckResult, CheckStatus

    secret = "ghp_EXAMPLEtokenVALUE1234567890abcdef"
    monkeypatch.setenv("GH_TOKEN", secret)
    result = CheckResult(
        "test-check",
        CheckStatus.FAIL,
        f"summary {secret}",
        hint=f"hint {secret}",
        fix=f"fix {secret}",
        details=(f"detail {secret}",),
        warnings=(f"warning {secret}",),
    )
    assert secret not in json.dumps(result.to_dict())


@pytest.mark.parametrize("standalone", [False, True])
def test_run_checks_skips_every_check_left_when_the_deadline_has_passed(
    tmp_path, monkeypatch, standalone
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    from kew.config import load_config

    config = load_config()
    monkeypatch.setattr(doctor_module, "_RUN_CHECKS_DEADLINE_SECONDS", -1.0)
    results = doctor_module.run_checks(config, standalone=standalone)

    expected = (
        doctor_module.STANDALONE_CHECK_IDS if standalone else doctor_module.CHECK_IDS
    )
    assert tuple(result.id for result in results) == expected
    assert {result.status for result in results} == {"skip"}
    assert {result.summary for result in results} == {doctor_module._DEADLINE_REASON}


def test_route_live_check_does_not_create_the_readiness_key(
    tmp_path, monkeypatch
) -> None:
    """A passive check reads the readiness key, never writes it."""
    key_path = tmp_path / "config" / "kew" / "readiness-hmac.key"
    monkeypatch.setenv("KEW_READINESS_HMAC_KEY_PATH", str(key_path))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    logs = tmp_path / "logs"
    logs.mkdir()
    SqliteRunStore(str(logs / "dispatch.db")).close()
    config = DispatchConfig(
        logging={"dir": str(logs)},
        sandbox=SandboxConfig(proxy_environment="inherit"),
    )

    doctor_module._check_route_live(logs / "dispatch.db", config)

    assert not key_path.exists()
    assert not key_path.parent.exists()


def test_advisory_warnings_render_through_the_warning_emitter() -> None:
    """A passing check's warning is not printed as a success."""
    from kew.readiness import CheckResult, CheckStatus

    success: list[str] = []
    warned: list[str] = []
    result = CheckResult(
        "allowlist-network",
        CheckStatus.OK,
        "'kew-allowlist' is present",
        warnings=("kew-allowlist is a plain bridge",),
    )
    with (
        patch.object(doctor_module, "_success", side_effect=success.append),
        patch.object(doctor_module, "_warn", side_effect=warned.append),
    ):
        doctor_module._render_check(result)

    assert success == ["  allowlist-network: PASS ('kew-allowlist' is present)"]
    assert warned == ["  allowlist-network: WARN (kew-allowlist is a plain bridge)"]


def test_doctor_names_the_database_just_before_the_store_checks(
    tmp_path, monkeypatch
) -> None:
    result = _invoke_doctor_without_network(tmp_path, monkeypatch)

    lines = result.output.splitlines()
    db_line = next(i for i, line in enumerate(lines) if "dispatch.db: " in line)
    assert "retained-agent-tags:" in "".join(lines[:db_line])
    assert "degraded-review:" in lines[db_line + 1]


_FIXTURE_OAUTH_TOKEN = "sk-ant-oat01-" + "Q" * 40
_FIXTURE_GH_TOKEN = "gh" + "p_" + "Z" * 36


def _run_checks_by_id(tmp_path, monkeypatch, toml: str | None = None):
    monkeypatch.chdir(tmp_path)
    if toml is None:
        _write_contained_config(tmp_path)
    else:
        (tmp_path / "logs").mkdir()
        (tmp_path / "kew.toml").write_text(
            f'{toml}\n[logging]\ndir = "{tmp_path / "logs"}"\n'
        )
    from kew.config import load_config

    config = load_config()
    with (
        patch("kew.cli.doctor.detect_runtime", return_value="/usr/bin/docker"),
        patch("kew.cli.doctor.register_tools", return_value={}),
        patch("kew.subprocess_utils.run", side_effect=_missing_allowlist_network),
        patch(
            "kew.cli.doctor.evaluate_agent_image_staleness",
            return_value=ImageStalenessResult("unknown", detail="not relevant"),
        ),
    ):
        return {result.id: result for result in doctor_module.run_checks(config)}


def test_runner_credential_fails_naming_both_claude_variables(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    check = _run_checks_by_id(tmp_path, monkeypatch)["runner-credential"]

    assert check.status == "fail"
    assert "claude-code" in check.summary
    assert check.hint is not None
    assert "ANTHROPIC_API_KEY" in check.hint
    assert "CLAUDE_CODE_OAUTH_TOKEN" in check.hint
    assert "claude setup-token" in check.hint
    assert check.fix == "export ANTHROPIC_API_KEY=<key>"


def test_runner_credential_passes_with_a_credential_and_names_only_the_variable(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _FIXTURE_OAUTH_TOKEN)

    check = _run_checks_by_id(tmp_path, monkeypatch)["runner-credential"]

    assert check.status == "ok"
    assert "claude-code (CLAUDE_CODE_OAUTH_TOKEN)" in check.summary
    assert _FIXTURE_OAUTH_TOKEN not in json.dumps(check.to_dict())


def test_runner_credential_skips_codex_for_its_native_posture(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path)
    from kew.config import load_config

    by_id = {r.id: r for r in doctor_module.run_checks(load_config())}
    check = by_id["runner-credential"]

    assert check.status == "skip"
    assert "codex" in check.summary
    assert "native posture" in check.summary
    assert check.hint is None


def test_runner_credential_checks_every_configured_route(tmp_path, monkeypatch) -> None:
    """A codex default route does not hide a claude-code complex route."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    toml = (
        '[project]\nrepo = "o/r"\n'
        '[routing]\ndefault = { runner = "codex" }\n'
        'complex = { runner = "claude-code" }\n'
        '[sandbox.images]\nclaude-code = "kew-agent:latest"'
    )

    check = _run_checks_by_id(tmp_path, monkeypatch, toml)["runner-credential"]

    assert check.status == "fail"
    assert "claude-code" in check.summary
    assert "codex" not in check.summary
    assert any("codex: native posture" in line for line in check.details)


def test_runner_credential_warns_rather_than_fails_under_skip_containment(
    tmp_path, monkeypatch
) -> None:
    """The skip flag turns a missing credential into a host run, not a refusal."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    toml = (
        '[project]\nrepo = "o/r"\n'
        '[routing]\ndefault = { runner = "claude-code" }\n'
        "[sandbox]\ndangerously_skip_containment = true\n"
        '[sandbox.images]\nclaude-code = "kew-agent:latest"'
    )

    check = _run_checks_by_id(tmp_path, monkeypatch, toml)["runner-credential"]

    assert check.status == "warn"
    assert "claude-code" in check.summary
    assert "uncontained" in check.summary
    assert "refused" not in check.summary
    assert check.hint is not None and "CLAUDE_CODE_OAUTH_TOKEN" in check.hint


@pytest.mark.parametrize(
    ("sandbox", "reason"),
    [
        ({"enabled": False}, "containment is disabled"),
    ],
)
def test_runner_credential_exempts_routes_not_credentialed_from_the_environment(
    sandbox: dict[str, object], reason: str
) -> None:
    exemption = doctor_module._runner_credential_exemption(
        SandboxConfig(**sandbox), "claude-code"
    )

    assert exemption is not None and reason in exemption


def _gh_auth_check(monkeypatch, status) -> object:
    monkeypatch.setattr(doctor_module, "_gh_auth_status", status)
    recorder = doctor_module._Recorder()
    token = doctor_module._RECORDER.set(recorder)
    try:
        doctor_module._check_gh_auth()
    finally:
        doctor_module._RECORDER.reset(token)
    return recorder.results["gh-auth"]


def _gh_answer(returncode: int, stderr: str = "", stdout: str = ""):
    return lambda: _completed(
        ["gh", "auth", "status"], returncode, stdout=stdout, stderr=stderr
    )


def test_gh_auth_passes_when_logged_in(monkeypatch) -> None:
    check = _gh_auth_check(monkeypatch, _gh_answer(0, stdout="Logged in to github.com"))

    assert check.status == "ok"
    assert check.fix is None


@pytest.mark.parametrize(
    "stderr",
    [
        "You are not logged into any GitHub hosts. To log in, run: gh auth login",
        "github.com\n  X Failed to log in to github.com account octo (keyring)\n"
        "  - The token in keyring is invalid.",
    ],
)
def test_gh_auth_logged_out_fails_with_gh_auth_login(monkeypatch, stderr) -> None:
    check = _gh_auth_check(monkeypatch, _gh_answer(1, stderr))

    assert check.status == "fail"
    assert check.fix == "gh auth login"
    assert check.summary == "gh is not logged in to GitHub"


@pytest.mark.parametrize(
    "stderr",
    [
        "error connecting to api.github.com\ncheck your internet connection",
        "X Timeout trying to log in to github.com account octo (keyring)",
        "dial tcp: lookup api.github.com: no such host",
    ],
)
def test_gh_auth_unreachable_host_has_a_different_summary(monkeypatch, stderr) -> None:
    check = _gh_auth_check(monkeypatch, _gh_answer(1, stderr))

    assert check.status == "fail"
    assert check.summary != "gh is not logged in to GitHub"
    assert "unreachable" in check.summary
    assert check.fix is None


def test_gh_auth_timeout_reads_as_unreachable(monkeypatch) -> None:
    def hang():
        raise subprocess.TimeoutExpired(["gh", "auth", "status"], 15)

    check = _gh_auth_check(monkeypatch, hang)

    assert check.status == "fail"
    assert "unreachable" in check.summary
    assert check.fix is None


def test_gh_auth_skips_when_gh_cannot_run(monkeypatch) -> None:
    def absent():
        raise ValueError("Unknown executable 'gh'")

    check = _gh_auth_check(monkeypatch, absent)

    assert check.status == "skip"
    assert "required-tools" in check.summary


def _project_config_result(tmp_path, monkeypatch):
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    recorder = doctor_module._Recorder()
    token = doctor_module._RECORDER.set(recorder)
    try:
        doctor_module._check_project_config()
    finally:
        doctor_module._RECORDER.reset(token)
    return recorder.results["project-config"]


def test_project_config_fails_with_kew_init_when_no_config_is_in_force(
    tmp_path, monkeypatch
) -> None:
    result = _project_config_result(tmp_path, monkeypatch)

    assert result.status is doctor_module.CheckStatus.FAIL
    assert result.fix == "kew init"
    assert result.hint


def test_project_config_names_the_kew_toml_in_force(tmp_path, monkeypatch) -> None:
    _write_config(tmp_path)

    result = _project_config_result(tmp_path, monkeypatch)

    assert result.status is doctor_module.CheckStatus.OK
    assert str(tmp_path / "kew.toml") in result.summary
    assert result.fix is None


def test_doctor_json_reports_project_config_from_the_selected_project(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("KEW_PROJECT", str(tmp_path))
    result = _invoke_doctor_without_network(tmp_path, monkeypatch, "--json")

    checks = {check["id"]: check for check in json.loads(result.stdout)["checks"]}
    assert checks["project-config"]["status"] == "ok"
    assert str(tmp_path / "kew.toml") in checks["project-config"]["summary"]
