"""Tests for the packaged kew-govern skill, installer, manifest, and CLI."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import cast

import pytest
import yaml
from typer.testing import CliRunner

from kew.cli import app
from kew.govern_skill import (
    GOVERN_SKILL_NAME,
    SkillInstallError,
    SkillInstallRefused,
    SkillTarget,
    build_govern_manifest,
    install_govern_skill,
    load_govern_skill_markdown,
)

runner = CliRunner()


def _parse_frontmatter(markdown: str) -> dict[str, object]:
    assert markdown.startswith("---\n"), "SKILL.md must start with YAML frontmatter"
    _, rest = markdown.split("---\n", 1)
    raw_frontmatter, _ = rest.split("\n---\n", 1)
    parsed = yaml.safe_load(raw_frontmatter)
    assert isinstance(parsed, dict)
    return parsed


def test_packaged_skill_template_has_valid_frontmatter_and_commands() -> None:
    markdown = load_govern_skill_markdown()
    frontmatter = _parse_frontmatter(markdown)

    assert frontmatter["name"] == GOVERN_SKILL_NAME
    description = frontmatter["description"]
    assert isinstance(description, str) and len(description.strip()) > 20

    for snippet in (
        "kew govern classify",
        "kew govern review",
        "--shadow",
        "--no-shadow",
        "kew govern publish",
        "kew govern emit-receipt",
        "kew govern verify",
        "kew govern verify-receipt",
        "--artifacts-dir",
        "kew boundary status --json",
        "kew boundary install",
        "kew shadow report --kind policy --json",
        "kew shadow settle",
    ):
        assert snippet in markdown, f"missing required guidance snippet: {snippet}"


def test_manifest_is_deterministic_versioned_and_derived_from_live_cli() -> None:
    first = build_govern_manifest()
    second = build_govern_manifest()

    assert first == second
    assert json.loads(json.dumps(first)) == first
    assert first["schema"] == 1
    assert first["skill"] == GOVERN_SKILL_NAME
    expected_sha = hashlib.sha256(
        load_govern_skill_markdown().encode("utf-8")
    ).hexdigest()
    assert first["skill_sha256"] == expected_sha
    assert first["groups"] == ["govern", "boundary", "shadow"]
    assert set(first["exit_codes"]) == {"0", "1", "2"}

    by_command = {entry["command"]: entry for entry in first["commands"]}
    required_commands = {
        "kew govern classify",
        "kew govern review",
        "kew govern publish",
        "kew govern emit-receipt",
        "kew govern verify",
        "kew govern shadow-policy",
        "kew govern skill install",
        "kew govern skill print",
        "kew boundary status",
        "kew boundary install",
        "kew shadow status",
        "kew shadow report",
        "kew shadow settle",
    }
    assert required_commands <= set(by_command)
    assert "kew dispatch" not in by_command
    assert "kew init" not in by_command
    assert "kew govern verify-receipt" not in by_command

    for entry in first["commands"]:
        assert entry["group"] in {"govern", "boundary", "shadow"}
        assert entry["path"][0] == entry["group"]
        assert entry["help"]
        assert isinstance(entry["json"], bool)
        all_flags = {flag for opt in entry["options"] for flag in opt["flags"]}
        assert entry["json"] == ("--json" in all_flags)
        assert entry["exit_codes"]["codes"] == [0, 1, 2]
        assert entry["exit_codes"]["family"] == entry["group"]


@pytest.mark.parametrize(
    ("target", "expected_rel"),
    [
        ("agents", Path(".agents/skills/kew-govern/SKILL.md")),
        ("claude", Path(".claude/skills/kew-govern/SKILL.md")),
    ],
)
def test_install_targets_write_packaged_skill_with_mode_0644(
    tmp_path: Path, target: SkillTarget, expected_rel: Path
) -> None:
    expected_bytes = load_govern_skill_markdown().encode("utf-8")
    expected_sha = hashlib.sha256(expected_bytes).hexdigest()

    result = install_govern_skill(target=target, root=tmp_path)

    expected_path = tmp_path.resolve() / expected_rel
    assert result.path == expected_path
    assert result.sha256 == expected_sha
    assert result.bytes_written == len(expected_bytes)
    assert result.overwrote is False
    assert expected_path.read_bytes() == expected_bytes
    assert stat.S_IMODE(expected_path.stat().st_mode) == 0o644


def test_install_custom_target_and_overwrite_semantics(tmp_path: Path) -> None:
    custom_dest = tmp_path / "custom" / "nested" / "SKILL.md"
    first = install_govern_skill(target="custom", dest=custom_dest)
    assert first.path == custom_dest
    assert first.overwrote is False

    custom_dest.write_text("local edit\n", encoding="utf-8")
    with pytest.raises(SkillInstallRefused, match="already exists") as refused:
        install_govern_skill(target="custom", dest=custom_dest, force=False)
    assert refused.value.exit_code == 1
    assert custom_dest.read_text(encoding="utf-8") == "local edit\n"

    second = install_govern_skill(target="custom", dest=custom_dest, force=True)
    assert second.overwrote is True
    assert custom_dest.read_text(encoding="utf-8") == load_govern_skill_markdown()
    assert stat.S_IMODE(custom_dest.stat().st_mode) == 0o644


def test_install_refuses_symlinks_along_destination_path(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "SKILL.md"
    victim.write_text("do not touch\n", encoding="utf-8")

    case_dir = tmp_path / "case-intermediate"
    case_dir.mkdir()
    (case_dir / ".agents").symlink_to(outside, target_is_directory=True)
    with pytest.raises(SkillInstallRefused, match="symlink"):
        install_govern_skill(target="agents", root=case_dir, force=True)
    assert not (outside / "skills").exists()

    case_leaf = tmp_path / "case-leaf"
    leaf_parent = case_leaf / ".claude" / "skills" / "kew-govern"
    leaf_parent.mkdir(parents=True)
    (leaf_parent / "SKILL.md").symlink_to(victim)
    with pytest.raises(SkillInstallRefused, match="symlink"):
        install_govern_skill(target="claude", root=case_leaf, force=True)
    assert victim.read_text(encoding="utf-8") == "do not touch\n"

    linked_custom = tmp_path / "linked-custom"
    linked_custom.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SkillInstallRefused, match="symlink"):
        install_govern_skill(
            target="custom", dest=linked_custom / "SKILL.md", force=True
        )
    assert victim.read_text(encoding="utf-8") == "do not touch\n"

    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SkillInstallRefused, match="symlink"):
        install_govern_skill(target="agents", root=linked_root, force=True)
    assert not (outside / ".agents").exists()


def test_install_validation_errors_report_exit_code_2(tmp_path: Path) -> None:
    with pytest.raises(SkillInstallError, match="--dest is required") as missing_dest:
        install_govern_skill(target="custom", root=tmp_path)
    assert missing_dest.value.exit_code == 2

    with pytest.raises(SkillInstallError, match="only valid") as extra_dest:
        install_govern_skill(target="agents", root=tmp_path, dest=tmp_path / "SKILL.md")
    assert extra_dest.value.exit_code == 2

    directory = tmp_path / "already-dir"
    directory.mkdir()
    with pytest.raises(SkillInstallError, match="directory") as is_dir:
        install_govern_skill(target="custom", dest=directory, force=True)
    assert is_dir.value.exit_code == 2

    bad_target = cast(SkillTarget, "unknown")
    with pytest.raises(SkillInstallError, match="unsupported target") as invalid:
        install_govern_skill(target=bad_target, root=tmp_path)
    assert invalid.value.exit_code == 2


def test_cli_govern_skill_print_markdown_and_manifest() -> None:
    md_result = runner.invoke(app, ["govern", "skill", "print"])
    assert md_result.exit_code == 0, md_result.output
    assert md_result.stdout == load_govern_skill_markdown()

    manifest_result = runner.invoke(app, ["govern", "skill", "print", "--manifest"])
    assert manifest_result.exit_code == 0, manifest_result.output
    parsed = json.loads(manifest_result.stdout)
    assert parsed == build_govern_manifest()


def test_cli_govern_skill_install_json_and_refusals(tmp_path: Path) -> None:
    installed = runner.invoke(
        app,
        [
            "govern",
            "skill",
            "install",
            "--target",
            "agents",
            "--root",
            str(tmp_path),
            "--json",
        ],
    )
    assert installed.exit_code == 0, installed.output
    payload = json.loads(installed.stdout)
    assert payload["schema"] == 1
    assert payload["ok"] is True
    assert payload["skill"] == GOVERN_SKILL_NAME
    assert payload["target"] == "agents"
    assert payload["overwrote"] is False
    dest = Path(payload["path"])
    assert dest.is_file()
    assert payload["bytes_written"] == len(dest.read_bytes())

    refused = runner.invoke(
        app,
        [
            "govern",
            "skill",
            "install",
            "--target",
            "agents",
            "--root",
            str(tmp_path),
            "--json",
        ],
    )
    assert refused.exit_code == 1, refused.output
    refused_payload = json.loads(refused.stdout)
    assert refused_payload["ok"] is False
    assert "already exists" in refused_payload["error"]

    forced = runner.invoke(
        app,
        [
            "govern",
            "skill",
            "install",
            "--target",
            "agents",
            "--root",
            str(tmp_path),
            "--force",
            "--json",
        ],
    )
    assert forced.exit_code == 0, forced.output
    assert json.loads(forced.stdout)["overwrote"] is True

    prose = runner.invoke(
        app,
        [
            "govern",
            "skill",
            "install",
            "--target",
            "claude",
            "--root",
            str(tmp_path),
        ],
    )
    assert prose.exit_code == 0, prose.output
    assert "kew-govern" in prose.stdout
    assert "sha256" in prose.stdout

    missing_dest = runner.invoke(
        app,
        ["govern", "skill", "install", "--target", "custom"],
    )
    assert missing_dest.exit_code == 2

    outside = tmp_path / "outside-cli"
    outside.mkdir()
    symlink_root = tmp_path / "sym-cli"
    symlink_root.mkdir()
    (symlink_root / ".agents").symlink_to(outside, target_is_directory=True)
    sym_refused = runner.invoke(
        app,
        [
            "govern",
            "skill",
            "install",
            "--target",
            "agents",
            "--root",
            str(symlink_root),
            "--force",
            "--json",
        ],
    )
    assert sym_refused.exit_code == 1, sym_refused.output
    sym_payload = json.loads(sym_refused.stdout)
    assert sym_payload["ok"] is False
    assert "symlink" in sym_payload["error"]
    assert not (outside / "skills").exists()
