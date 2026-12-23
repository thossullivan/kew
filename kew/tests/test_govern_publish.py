"""``kew govern publish`` against real repositories, remotes and workspaces.

Every test drives the command itself. The remote is a bare repository on disk,
the host repository is its operator checkout, and the workspace is a plain
directory an untrusted agent is taken to have written.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from kew.cli import app
from kew.govern_publish import WITHHELD

runner = CliRunner()

_KEY_SHAPE = "sk-ant-" + "api03-" + "Zx9" * 14
_HELD_SECRET = "held-provider-credential-7Qm2Lw9RtX4v"
_TEST_SOURCE = (
    "from app import double\n\n\n"
    "def test_double():\n"
    "    assert double(2) == 4\n"
    "    assert double(0) == 0\n"
)
_WEAKENED_SOURCE = _TEST_SOURCE.replace("    assert double(0) == 0\n", "")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@dataclass(frozen=True)
class Stage:
    """One operator checkout, its bare origin, and an untrusted workspace."""

    repo: Path
    remote: Path
    workspace: Path
    base_sha: str

    def publish(self, *options: str) -> Result:
        return runner.invoke(
            app,
            [
                *("govern", "publish", str(self.workspace)),
                *("--repo-dir", str(self.repo)),
                *options,
            ],
        )

    def report(self, *options: str, exit_code: int) -> dict[str, Any]:
        result = self.publish("--json", *options)
        assert result.exit_code == exit_code, result.output
        document = json.loads(result.stdout)
        assert isinstance(document, dict)
        return document

    def remote_refs(self) -> dict[str, str]:
        rows = _git(self.remote, "for-each-ref", "--format=%(refname) %(objectname)")
        return dict(line.split(" ", 1) for line in rows.splitlines())

    def untouched(self) -> bool:
        return self.remote_refs() == {"refs/heads/main": self.base_sha}


@pytest.fixture
def stage(tmp_path: Path) -> Stage:
    repo = tmp_path / "host"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("def double(x):\n    return x * 2\n")
    (repo / "tests" / "test_app.py").write_text(_TEST_SOURCE)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "host@example.com")
    _git(repo, "config", "user.name", "Host")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    remote = tmp_path / "origin.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    workspace = tmp_path / "workspace"
    shutil.copytree(repo, workspace, ignore=shutil.ignore_patterns(".git"))
    return Stage(repo, remote, workspace, _git(repo, "rev-parse", "HEAD"))


def _edit(stage: Stage) -> None:
    (stage.workspace / "app.py").write_text("def double(x):\n    return x + x\n")


def _add(stage: Stage, path: str, content: str) -> None:
    target = stage.workspace / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)


def test_a_dry_run_certifies_a_clean_change_and_pushes_nothing(stage: Stage) -> None:
    _edit(stage)

    document = stage.report(exit_code=0)

    commit_sha, tree_sha = document.pop("commit_sha"), document.pop("tree_sha")
    assert len(commit_sha) == len(tree_sha) == 40
    assert document == {
        "schema": 1,
        "status": "certified",
        "pushed": False,
        "base": "main",
        "base_sha": stage.base_sha,
        "branch": None,
        "remote": str(stage.repo),
        "changed_paths": ["app.py"],
        "scan_clean": True,
        "tier": "routine",
        "merge_mode": "standing_rule",
        "integrity_flags": [],
        "escalation_reasons": document["escalation_reasons"],
        "required_proofs": [
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ],
        "missing_proofs": [
            "static",
            "held_out_base",
            "invariants",
            "adversarial_review",
        ],
        "reasons": [],
        "item_id": None,
        "recorded": False,
    }
    assert stage.untouched()


def test_satisfied_proofs_leave_the_missing_list(stage: Stage) -> None:
    _edit(stage)

    document = stage.report("--satisfied", "static, invariants", exit_code=0)

    assert document["missing_proofs"] == ["held_out_base", "adversarial_review"]


@pytest.mark.parametrize("push", [(), ("--push", "--branch", "agent/same")])
def test_a_workspace_equal_to_its_base_is_no_change(
    stage: Stage, push: tuple[str, ...]
) -> None:
    document = stage.report(*push, exit_code=0)

    assert document["status"] == "no_change"
    assert document["pushed"] is False
    assert document["commit_sha"] is None
    assert document["changed_paths"] == []
    assert stage.untouched()


def test_a_push_publishes_the_host_commit_and_ignores_forged_git_metadata(
    stage: Stage, tmp_path: Path
) -> None:
    _edit(stage)
    marker = tmp_path / "workspace-hook-ran"
    _git(stage.workspace, "init", "-b", "main")
    _git(stage.workspace, "config", "user.email", "forged@example.com")
    _git(stage.workspace, "config", "user.name", "Forged Author")
    _git(stage.workspace, "config", "remote.origin.url", str(tmp_path / "forged.git"))
    _git(stage.workspace, "add", ".")
    _git(stage.workspace, "commit", "-m", "forged history")
    forged = _git(stage.workspace, "rev-parse", "HEAD")
    _git(stage.workspace, "config", "core.fsmonitor", f"touch {marker}")

    document = stage.report(
        *("--push", "--branch", "agent/one"),
        *("--message", "Double by addition", "--item", "ENG-7"),
        exit_code=0,
    )

    assert document["status"] == "published"
    assert document["pushed"] is True
    assert document["branch"] == "agent/one"
    assert document["remote"] == str(stage.remote)
    assert document["item_id"] == "ENG-7"
    head = stage.remote_refs()["refs/heads/agent/one"]
    assert head == document["commit_sha"] != forged
    facts = _git(stage.remote, "log", "-1", "--format=%P|%T|%an|%B", head)
    assert facts == (f"{stage.base_sha}|{document['tree_sha']}|kew|Double by addition")
    assert _git(stage.remote, "show", f"{head}:app.py").endswith("return x + x")
    assert _git(stage.remote, "ls-tree", "-r", "--name-only", head).split() == [
        "app.py",
        "tests/test_app.py",
    ]
    assert not marker.exists()
    _git(stage.workspace, "status")
    assert marker.exists()


def test_a_push_reaches_an_explicit_remote_rather_than_origin(
    stage: Stage, tmp_path: Path
) -> None:
    _edit(stage)
    other = tmp_path / "other.git"
    _git(tmp_path, "clone", "--bare", str(stage.repo), str(other))

    document = stage.report(
        "--push", "--branch", "agent/one", "--remote", str(other), exit_code=0
    )

    assert document["remote"] == str(other)
    assert _git(other, "rev-parse", "agent/one") == document["commit_sha"]
    assert stage.untouched()


def test_a_push_never_overwrites_a_branch_that_moved_elsewhere(stage: Stage) -> None:
    _edit(stage)
    options = ("--push", "--branch", "agent/one")
    first = stage.report(*options, exit_code=0)
    _add(stage, "extra.py", "y = 1\n")

    result = stage.publish("--json", *options)

    assert result.exit_code == 2
    assert result.stdout == ""
    assert stage.remote_refs()["refs/heads/agent/one"] == first["commit_sha"]


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", ".claude/hooks/hook.sh"])
@pytest.mark.parametrize("push", [(), ("--push", "--branch", "agent/held")])
def test_a_protected_path_is_held_and_never_pushed(
    stage: Stage, path: str, push: tuple[str, ...]
) -> None:
    _add(stage, path, "echo changed\n")

    document = stage.report(*push, exit_code=1)

    assert document["status"] == "held"
    assert document["pushed"] is False
    assert document["scan_clean"] is False
    assert any(path in reason for reason in document["reasons"])
    assert stage.untouched()


def test_a_conflict_block_in_a_changed_file_is_held(stage: Stage) -> None:
    _add(stage, "app.py", "<<<<<<< ours\nx = 1\n=======\nx = 2\n>>>>>>> theirs\n")

    document = stage.report("--push", "--branch", "agent/conflict", exit_code=1)

    assert document["status"] == "held"
    assert document["changed_paths"] == ["app.py"]
    assert document["reasons"] == ["app.py: conflict-markers"]
    assert stage.untouched()


def _leak_shape(stage: Stage) -> str:
    _add(stage, "settings.py", f'KEY = "{_KEY_SHAPE}"\n')
    return _KEY_SHAPE


def _leak_held(stage: Stage) -> str:
    _add(stage, "settings.py", f'KEY = "{_HELD_SECRET}"\n')
    return _HELD_SECRET


def _leak_held_in_a_file_name(stage: Stage) -> str:
    _add(stage, f"notes/{_HELD_SECRET}.txt", "nothing here\n")
    return _HELD_SECRET


def _leak_held_across_directories(stage: Stage) -> str:
    _add(stage, "a/slash/separated/credential/value", "nothing here\n")
    return "slash/separated/credential"


@pytest.mark.parametrize(
    "leak",
    [
        _leak_shape,
        _leak_held,
        _leak_held_in_a_file_name,
        _leak_held_across_directories,
    ],
)
@pytest.mark.parametrize("json_output", [True, False])
def test_a_leaked_credential_is_refused_and_never_printed(
    stage: Stage,
    monkeypatch: pytest.MonkeyPatch,
    leak: Any,
    json_output: bool,
) -> None:
    secret = leak(stage)
    held = secret if secret != _KEY_SHAPE else _HELD_SECRET
    monkeypatch.setenv("ANTHROPIC_API_KEY", held)

    result = stage.publish(
        *("--push", "--branch", "agent/leak"), *(["--json"] if json_output else [])
    )

    assert result.exit_code == 1, result.output
    assert secret not in result.stdout + result.stderr
    assert stage.untouched()
    if json_output:
        document = json.loads(result.stdout)
        assert document["status"] == "refused"
        assert document["scan_clean"] is False
        assert document["changed_paths"] == []
        assert document["commit_sha"] is None
        assert document["reasons"]


def test_a_credential_in_a_held_path_or_an_option_is_withheld(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _HELD_SECRET)
    _add(stage, f".claude/hooks/{_HELD_SECRET}.sh", "echo hi\n")

    result = stage.publish("--json", "--item", f"ENG {_HELD_SECRET}")

    assert result.exit_code == 1
    assert _HELD_SECRET not in result.stdout + result.stderr
    document = json.loads(result.stdout)
    assert document["status"] == "held"
    assert document["reasons"] == [WITHHELD]
    assert document["item_id"] == WITHHELD


def test_a_credential_in_the_commit_message_is_refused(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _HELD_SECRET)
    _edit(stage)

    result = stage.publish("--json", "--message", f"use {_HELD_SECRET}")

    assert result.exit_code == 1
    assert json.loads(result.stdout)["status"] == "refused"
    assert _HELD_SECRET not in result.stdout + result.stderr


def _symlink_escape(stage: Stage) -> None:
    (stage.workspace / "passwd").symlink_to("/etc/passwd")


def _named_pipe(stage: Stage) -> None:
    os.mkfifo(stage.workspace / "pipe")


def _symlinked_workspace(stage: Stage) -> None:
    moved = stage.workspace.with_name("elsewhere")
    stage.workspace.rename(moved)
    stage.workspace.symlink_to(moved)


@pytest.mark.parametrize("escape", [_symlink_escape, _named_pipe, _symlinked_workspace])
def test_a_tree_of_anything_but_regular_files_is_refused(
    stage: Stage, escape: Any
) -> None:
    _edit(stage)
    escape(stage)

    document = stage.report("--push", "--branch", "agent/escape", exit_code=1)

    assert document["status"] == "refused"
    assert document["pushed"] is False
    assert document["reasons"]
    assert "root:" not in json.dumps(document)
    assert stage.untouched()


@pytest.mark.parametrize(
    ("source", "flag"),
    [
        (_WEAKENED_SOURCE, "asserts_removed"),
        (
            _TEST_SOURCE.replace("def test", "@pytest.mark.skip\ndef test").replace(
                "from app", "import pytest\nfrom app"
            ),
            "skip_added",
        ),
        ("x = 1\x0cy = 2\n" + _WEAKENED_SOURCE, "asserts_removed"),
        ("\0" + _WEAKENED_SOURCE, "asserts_removed"),
    ],
    ids=["deleted-assert", "added-skip", "behind-a-form-feed", "behind-a-nul"],
)
def test_weakened_tests_classify_critical_with_their_flags(
    stage: Stage, source: str, flag: str
) -> None:
    _add(stage, "tests/test_app.py", source)

    document = stage.report(exit_code=0)

    assert document["status"] == "certified"
    assert document["tier"] == "critical"
    assert document["merge_mode"] == "human_required"
    assert flag in document["integrity_flags"]
    assert document["escalation_reasons"]


def test_workspace_attributes_cannot_hide_a_deleted_test_from_the_diff(
    stage: Stage,
) -> None:
    _add(stage, "tests/.gitattributes", "* -diff\n")
    (stage.workspace / "tests" / "test_app.py").rename(stage.workspace / "moved.txt")

    document = stage.report(exit_code=0)

    assert document["tier"] == "critical"
    assert "tests_removed" in document["integrity_flags"]


def _record_events(stage: Stage) -> list[tuple[str, str, str | None, dict[str, Any]]]:
    with sqlite3.connect(stage.repo / "ledger" / "dispatch.db") as db:
        rows = db.execute(
            "SELECT event, actor_type, item_id, payload FROM audit_events"
            " WHERE event = 'govern_publish' ORDER BY id"
        ).fetchall()
    return [(event, actor, item, json.loads(raw)) for event, actor, item, raw in rows]


def test_recorded_verdicts_join_the_chain_audit_verify_accepts(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    (stage.repo / "kew.toml").write_text(
        '[project]\nname = "demo"\n[logging]\ndir = "./ledger"\n'
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", _HELD_SECRET)
    _edit(stage)
    published = stage.report(
        *("--push", "--branch", "agent/one", "--item", "ENG-7", "--record"),
        exit_code=0,
    )
    _leak_held(stage)
    refused = stage.report("--record", exit_code=1)

    assert published["recorded"] is refused["recorded"] is True
    first, second = _record_events(stage)
    assert first[:3] == ("govern_publish", "operator", "ENG-7")
    assert first[3]["status"] == "published"
    assert first[3]["commit_sha"] == published["commit_sha"]
    assert second[:3] == ("govern_publish", "operator", None)
    assert second[3]["status"] == "refused"
    assert _HELD_SECRET not in json.dumps(second)
    monkeypatch.chdir(stage.repo)
    verified = runner.invoke(app, ["audit", "verify", "--json"])
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.stdout)["ok"] is True


def test_a_ledger_that_cannot_record_stops_the_push(stage: Stage) -> None:
    (stage.repo / "ledger").write_text("not a directory\n")
    (stage.repo / "kew.toml").write_text(
        '[project]\nname = "demo"\n[logging]\ndir = "./ledger"\n'
    )
    _edit(stage)

    result = stage.publish("--json", "--push", "--branch", "agent/one", "--record")

    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert stage.untouched()


@pytest.mark.parametrize(
    "options",
    [
        ("--push",),
        ("--push", "--branch", ""),
        ("--push", "--branch", "bad..name"),
        ("--branch", "-x"),
        ("--base", "no-such-ref"),
        ("--base", "--output=/tmp/x"),
        ("--base", "HEAD:app.py"),
        ("--push", "--branch", "ok", "--remote", "/no/such/remote.git"),
    ],
)
def test_an_invocation_that_cannot_run_exits_two_without_a_document(
    stage: Stage, options: tuple[str, ...]
) -> None:
    _edit(stage)

    result = stage.publish("--json", *options)

    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "kew govern publish:" in result.stderr
    assert stage.untouched()


def test_a_missing_workspace_or_repository_exits_two(
    stage: Stage, tmp_path: Path
) -> None:
    missing = runner.invoke(
        app,
        ["govern", "publish", str(tmp_path / "gone"), "--repo-dir", str(stage.repo)],
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    not_a_repo = runner.invoke(
        app, ["govern", "publish", str(stage.workspace), "--repo-dir", str(plain)]
    )
    invalid = stage.repo / "kew.toml"
    invalid.write_text("[policy]\nnot_a_field = 1\n")
    bad_config = stage.publish()

    assert [missing.exit_code, not_a_repo.exit_code, bad_config.exit_code] == [2, 2, 2]


def test_a_repository_the_workspace_controls_is_never_trusted(stage: Stage) -> None:
    _edit(stage)
    _git(stage.workspace, "init", "-b", "main")
    nested = stage.workspace / "nested.git"
    _git(stage.workspace, "clone", "--bare", str(stage.remote), str(nested))

    own = runner.invoke(
        app,
        [
            *("govern", "publish", str(stage.workspace)),
            *("--repo-dir", str(stage.workspace)),
        ],
    )
    remotes = [
        stage.publish("--push", "--branch", "agent/one", "--remote", remote)
        for remote in (str(nested), nested.as_uri())
    ]

    assert [own.exit_code, *(result.exit_code for result in remotes)] == [2, 2, 2]
    assert "refs/heads/agent/one" not in _git(nested, "for-each-ref")
