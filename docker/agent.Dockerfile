# =============================================================================
# kew-agent
# Lean, Node-free, non-root, credential-free image for dispatched Claude Code
# coding-agent workers.
#
# The Anthropic API key is injected at `docker run` time via:
#   -e ANTHROPIC_API_KEY=<key>
# Never bake credentials into this image.
# =============================================================================

# Pinned by digest for reproducibility and supply-chain integrity.
# debian:trixie-slim, manifest verified 2026-09-10.
# Same base as agent-codex.Dockerfile and agent-fx.Dockerfile; advance together.
FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS base

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# --- System packages ---
# procps provides `ps` for fleet/process checks; nftables installs the
# worker-only Switchyard filter; iptables provides legacy firewall readback.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    iptables \
    nftables \
    procps \
    && rm -rf /var/lib/apt/lists/*

# --- Claude Code CLI (native binary, pinned 2.1.295, Node-free) ---
# Installed directly from Anthropic's pinned platform tarball and checked
# against its SHA-256 before extraction so the containment image carries no
# Node.js or npm toolchain.
RUN arch="$(dpkg --print-architecture)" && \
    case "$arch" in \
        amd64) target=x64; \
            sha=d45a2fa14a7ea0b8ab4f56e502de5893c2b816078c71c4d8ab2e4142148f3d95 ;; \
        arm64) target=arm64; \
            sha=931e64de4906046d2fc4d5a3c2daa9a27dc6397525c25f136cb8348749abcb51 ;; \
        *) echo "no Claude Code build is pinned for $arch" >&2; exit 1 ;; \
    esac && \
    curl -fsSL -o /tmp/claude.tgz \
        "https://registry.npmjs.org/@anthropic-ai/claude-code-linux-$target/-/claude-code-linux-$target-2.1.295.tgz" && \
    if ! printf '%s  %s\n' "$sha" /tmp/claude.tgz | sha256sum --check --status; then \
        echo 'the Claude Code archive does not match its pinned SHA-256' >&2; exit 1; \
    fi && \
    tar -xzf /tmp/claude.tgz -C /usr/local/bin --strip-components=1 --no-same-owner \
        package/claude && \
    chmod 0755 /usr/local/bin/claude && \
    rm -f /tmp/claude.tgz && \
    test -x /usr/local/bin/claude

# --- uv (Python package manager) ---
# Installed from the release archive and checked against its SHA-256 matching
# kew/src/kew/hosts/provision/trivy.pin (UV_VERSION, UV_SHA256_*).
RUN arch="$(dpkg --print-architecture)" && \
    case "$arch" in \
        amd64) target=x86_64-unknown-linux-gnu; \
            sha=f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f ;; \
        arm64) target=aarch64-unknown-linux-gnu; \
            sha=4bb69cf95ed13f23713bb7bc09f241896ea0c75b7c557e615a20604b82f9c403 ;; \
        *) echo "no uv build is pinned for $arch" >&2; exit 1 ;; \
    esac && \
    curl -fsSL -o /tmp/uv.tar.gz \
        "https://github.com/astral-sh/uv/releases/download/0.13.5/uv-$target.tar.gz" && \
    if ! printf '%s  %s\n' "$sha" /tmp/uv.tar.gz | sha256sum --check --status; then \
        echo 'the uv archive does not match its pinned SHA-256' >&2; exit 1; \
    fi && \
    tar -xzf /tmp/uv.tar.gz -C /usr/local/bin --strip-components=1 --no-same-owner \
        "uv-$target/uv" "uv-$target/uvx" && \
    chmod 0755 /usr/local/bin/uv /usr/local/bin/uvx && \
    rm -f /tmp/uv.tar.gz && \
    /usr/local/bin/uv --version

# --- kew-boundary (static musl Rust verifier, pinned v2.2.0) ---
# Handles security-guard.sh hook evaluation and workspace artifact extraction
# natively so the agent image needs neither jq nor Node.js.
RUN arch="$(dpkg --print-architecture)" && \
    case "$arch" in \
        amd64) target=linux-x86_64; \
            sha=830fd265bbf7aa0ce38f4563abe74faf9f87fa0c88e940ee02d283d1c727c81b ;; \
        arm64) target=linux-aarch64; \
            sha=18b4688dbba9e4cee314ea125bb3116b87ad8a9aff5f8323df862b3f0f05ba58 ;; \
        *) echo "no kew-boundary build is pinned for $arch" >&2; exit 1 ;; \
    esac && \
    curl -fsSL -o /tmp/kew-boundary.tar.gz \
        "https://github.com/thossullivan/kew/releases/download/v2.2.0/kew-boundary-$target.tar.gz" && \
    if ! printf '%s  %s\n' "$sha" /tmp/kew-boundary.tar.gz | sha256sum --check --status; then \
        echo 'the kew-boundary archive does not match its pinned SHA-256' >&2; exit 1; \
    fi && \
    tar -xzf /tmp/kew-boundary.tar.gz -C /usr/local/bin --no-same-owner kew-boundary && \
    chmod 0755 /usr/local/bin/kew-boundary && \
    rm -f /tmp/kew-boundary.tar.gz && \
    /usr/local/bin/kew-boundary --version

# --- Non-root user + agent-owned workdir ---
RUN useradd -m -s /bin/bash -u 1001 agent \
    && mkdir -p /work \
    && chown agent:agent /work

COPY --chown=agent:agent --chmod=0755 docker/agent-entrypoint.sh /usr/local/bin/kew-agent-entrypoint
COPY --chown=agent:agent --chmod=0755 docker/extract-artifact.sh /usr/local/bin/kew-extract-artifact

USER agent
WORKDIR /work

# Build-time startup guard as the final non-root user.
RUN claude --version

ENTRYPOINT ["/usr/local/bin/kew-agent-entrypoint"]
