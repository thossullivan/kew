"""Static contract tests for the Node-free Codex agent image."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _REPO_ROOT / "docker" / "agent-codex.Dockerfile"
_PACKAGED_DOCKERFILE = (
    _REPO_ROOT / "kew/src/kew/_docker/docker" / "agent-codex.Dockerfile"
)


def _dockerfile() -> str:
    return _DOCKERFILE.read_text(encoding="utf-8")


def _joined() -> str:
    """Return the Dockerfile with line continuations folded into single lines."""
    return re.sub(r"\\\n\s*", " ", _dockerfile())


def test_the_codex_cli_is_pinned_to_an_exact_release_tag() -> None:
    urls = re.findall(
        r"https://github\.com/openai/codex/releases/download/([^/\s]+)/codex-",
        _joined(),
    )

    assert urls, "the Codex image downloads no pinned openai/codex release archive"
    for tag in urls:
        assert re.fullmatch(r"rust-v\d+\.\d+\.\d+", tag), (
            f"Codex release tag must be pinned to an exact version, got {tag!r}"
        )


def test_the_codex_image_installs_no_node_or_npm() -> None:
    text = _dockerfile()
    assert "deb.nodesource.com" not in text
    assert "npm install" not in text
    assert "verify-npm-overlay" not in text


def test_the_image_ships_the_publication_producer() -> None:
    """Every agent image must ship the artifact extraction script."""
    assert (
        "COPY --chown=agent:agent --chmod=0755 docker/extract-artifact.sh "
        "/usr/local/bin/kew-extract-artifact"
    ) in _dockerfile()


@pytest.mark.parametrize("arch", ["arm64", "amd64"])
def test_the_arch_case_covers_both_debian_architectures(arch: str) -> None:
    """Verify both Debian dpkg architecture spellings pin a target and SHA-256."""
    assert re.search(
        rf"^\s*{arch}\) target=(?:aarch64|x86_64)-unknown-linux-musl;",
        _dockerfile(),
        re.MULTILINE,
    )


def test_the_packaged_dockerfile_matches_the_repository_copy() -> None:
    assert _PACKAGED_DOCKERFILE.read_bytes() == _DOCKERFILE.read_bytes()
    assert not _DOCKERFILE.stat().st_mode & 0o111
    assert not _PACKAGED_DOCKERFILE.stat().st_mode & 0o111


def test_the_image_is_a_packaged_build_input_kew_can_build() -> None:
    from kew.sandbox import (
        _AGENT_IMAGE_BUILD_INPUTS,
        _PACKAGED_IMAGE_DOCKERFILES,
        AGENT_IMAGE_PIN_TAG_RE,
    )

    assert _PACKAGED_IMAGE_DOCKERFILES["codex"] == "agent-codex.Dockerfile"
    assert "docker/agent-codex.Dockerfile" in _AGENT_IMAGE_BUILD_INPUTS
    assert AGENT_IMAGE_PIN_TAG_RE.fullmatch("kew-agent-codex:docker-0123456789ab")
