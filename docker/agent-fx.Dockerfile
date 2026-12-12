# =============================================================================
# kew-agent-fx
# Lean, Node-free, non-root, credential-free image for dispatched fx workers.
#
# Never bake credentials into this image. Credentials are forwarded at runtime
# by env var name only (KEW_FX_API_KEY) and FX_HOME is created fresh per run
# inside the ephemeral tmpfs HOME.
# =============================================================================

# Pinned by digest for reproducibility and supply-chain integrity.
# Same base as agent.Dockerfile and agent-codex.Dockerfile; advance together.
FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS base

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# --- System packages ---
RUN apt-get update && apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    iptables \
    jq \
    nftables \
    procps \
    && rm -rf /var/lib/apt/lists/*

# --- fx (Vercel Labs native Zig coding agent, pinned v0.0.20) ---
RUN arch="$(dpkg --print-architecture)" && \
    case "$arch" in \
        amd64) target=linux-x86_64; \
            sha=20bd61ac3d0558344d540f114d05088fc9f9f4cfeacfed394e785c9ac5af684a ;; \
        arm64) target=linux-aarch64; \
            sha=cbe0e41a57e031d841f333a83ca18acc3dd0a33943ecbe91a428420a6adb72c8 ;; \
        *) echo "no fx build is pinned for $arch" >&2; exit 1 ;; \
    esac && \
    curl -fsSL -o /tmp/fx.tar.gz \
        "https://github.com/vercel-labs/fx/releases/download/v0.0.20/fx-$target.tar.gz" && \
    if ! printf '%s  %s\n' "$sha" /tmp/fx.tar.gz | sha256sum --check --status; then \
        echo 'the fx archive does not match its pinned SHA-256' >&2; exit 1; \
    fi && \
    tar -xzf /tmp/fx.tar.gz -C /usr/local/bin --no-same-owner fx && \
    chmod 0755 /usr/local/bin/fx && \
    rm -f /tmp/fx.tar.gz && \
    /usr/local/bin/fx --version

# --- uv (Python package manager, pinned to match agent.Dockerfile) ---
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

# --- Non-root user + agent-owned workdir ---
RUN useradd -m -s /bin/bash -u 1001 agent \
    && mkdir -p /work \
    && chown agent:agent /work

COPY --chown=agent:agent --chmod=0755 docker/agent-fx-entrypoint.sh /usr/local/bin/kew-fx-entrypoint
COPY --chown=agent:agent --chmod=0755 docker/extract-artifact.sh /usr/local/bin/kew-extract-artifact

USER agent
WORKDIR /work

RUN fx --version

ENTRYPOINT ["/usr/local/bin/kew-fx-entrypoint"]
