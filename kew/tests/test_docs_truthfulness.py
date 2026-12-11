"""High-signal documentation contracts (install front door, nav targets, constants)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from kew.runners.registry import KNOWN_RUNNER_NAMES
from kew.sandbox import (
    EXTRACT_ENTRYPOINT,
    EXTRACT_MOUNT_PATH,
    PROMPT_FILENAME,
    PROMPT_MOUNT_PATH,
)

KEW_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = KEW_DIR.parent
DOCS_DIR = REPO_ROOT / "docs"
MKDOCS_YML = REPO_ROOT / "mkdocs.yml"
PYPI_INSTALL_CMD = 'uv tool install "kew-cli[serve]"'
CREATE_KEW_CMD = "npx create-kew"


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _nav_markdown_paths(node: object) -> list[str]:
    paths: list[str] = []
    if isinstance(node, str) and node.endswith(".md"):
        paths.append(node)
    elif isinstance(node, list):
        for item in node:
            paths.extend(_nav_markdown_paths(item))
    elif isinstance(node, dict):
        for value in node.values():
            paths.extend(_nav_markdown_paths(value))
    return paths


@pytest.mark.policy
def test_front_door_pages_name_pypi_with_serve_extra_and_create_kew() -> None:
    for rel in ("README.md", "docs/getting-started.md", "www/src/lib/data/install.js"):
        text = _read(rel)
        assert PYPI_INSTALL_CMD in text, f"{rel} missing {PYPI_INSTALL_CMD!r}"
        assert CREATE_KEW_CMD in text, f"{rel} missing {CREATE_KEW_CMD!r}"


@pytest.mark.policy
def test_every_mkdocs_nav_page_exists() -> None:
    raw = MKDOCS_YML.read_text(encoding="utf-8")
    # Strip custom YAML tags (e.g. !!python/name) before safe_load.
    cleaned = re.sub(r"!!python/\S+", '""', raw)
    config = yaml.safe_load(cleaned)
    nav_paths = _nav_markdown_paths(config.get("nav", []))
    assert nav_paths, "mkdocs.yml nav is empty"
    missing = [rel for rel in nav_paths if not (DOCS_DIR / rel).is_file()]
    assert not missing, f"mkdocs.yml nav points to missing files: {missing}"


@pytest.mark.policy
def test_runner_index_represents_every_registered_runner() -> None:
    text = _read("docs/runners/index.md")
    for runner in sorted(KNOWN_RUNNER_NAMES):
        assert f"`{runner}`" in text, f"docs/runners/index.md missing runner {runner!r}"


@pytest.mark.policy
def test_sandbox_entrypoint_contract_quotes_live_constants() -> None:
    text = _read("docs/sandbox-entrypoint-contract.md")
    for const in (
        PROMPT_FILENAME,
        PROMPT_MOUNT_PATH,
        EXTRACT_ENTRYPOINT,
        EXTRACT_MOUNT_PATH,
    ):
        assert const in text, f"sandbox-entrypoint-contract.md missing {const!r}"
    assert not (REPO_ROOT / "docker/agent-codex-entrypoint.sh").exists()
