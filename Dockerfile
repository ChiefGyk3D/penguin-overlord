# Penguin Overlord Discord Bot - Dockerfile
# Multi-stage build for optimized production image
# Python 3.14-slim with security updates

# Build stage
# The base image is fully qualified for Podman short-name-mode="enforcing" and
# pinned by digest so a rebuild is reproducible and a retagged upstream image
# cannot slip in; Dependabot moves the digest.
FROM docker.io/library/python:3.14-slim@sha256:caaf356f40667c496d405780745b9ac25771c189a51dfcc42430d531ea09f8a2 AS builder

# Set working directory
WORKDIR /build

# Install build dependencies. Versions are not pinned (hadolint DL3008): the
# base is pinned by digest, and a `pkg=version` pin breaks the build the day
# Debian's security archive drops that version. Dependabot moves the digest.
# hadolint ignore=DL3008
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    make \
    git \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better layer caching
COPY requirements.txt .

# Create virtual environment and install dependencies, then drop pip from
# the venv: nothing at runtime installs packages, and pip vendors its own
# copies of msgpack (1.1.2, GHSA-6v7p-g79w-8964) and pkg_resources
# (setuptools 70.3.0, CVE-2025-47273 / CVE-2026-59890) that Trivy flags and
# that no `pip install --upgrade` can move. setuptools and wheel stay
# current from the upgrade above.
RUN python -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --upgrade pip setuptools wheel && \
    /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt && \
    /opt/venv/bin/pip uninstall -y pip

# Production stage
FROM docker.io/library/python:3.14-slim@sha256:caaf356f40667c496d405780745b9ac25771c189a51dfcc42430d531ea09f8a2

# Metadata
LABEL maintainer="ChiefGyk3D <https://github.com/ChiefGyk3D>"
LABEL description="Penguin Overlord - A feature-rich Discord bot for tech communities"
LABEL org.opencontainers.image.source="https://github.com/ChiefGyk3D/penguin-overlord"
LABEL org.opencontainers.image.licenses="MPL-2.0"

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    DEBIAN_FRONTEND=noninteractive

# Create non-root user for security with explicit UID/GID 999:999 so rootless
# Podman (UserNS=keep-id:uid=999,gid=999) and host bind mounts remain
# deterministic across base image rebuilds.
RUN groupadd -r -g 999 penguin && \
    useradd -r -u 999 -g penguin -d /app -s /bin/bash penguin

# CRITICAL: Upgrade ALL system packages for security remediation
# This ensures all CVEs and security issues are patched. Unpinned on purpose
# (hadolint DL3008): this step exists to take whatever is newest.
# hadolint ignore=DL3008
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get dist-upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && apt-get autoremove -y && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# The base image's own pip carries the same vendored msgpack/pkg_resources
# copies as above and the runtime never uses it. ensurepip's bundled wheel
# stays, so `python -m ensurepip` can bring it back for debugging.
RUN python -m pip uninstall -y pip

# Set working directory
WORKDIR /app

# Copy virtual environment from builder
COPY --from=builder /opt/venv /opt/venv

# Copy application code
COPY --chown=penguin:penguin penguin-overlord/ ./penguin-overlord/
COPY --chown=penguin:penguin events/ ./events/
COPY --chown=penguin:penguin .env.example ./.env.example
COPY --chown=penguin:penguin scripts/healthcheck.py ./scripts/healthcheck.py
COPY --chown=penguin:penguin scripts/import-events-csv.py ./scripts/import-events-csv.py
COPY --chown=penguin:penguin scripts/check-config.py ./scripts/check-config.py

# Copy entrypoint script
COPY scripts/docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Create data directory for cog state persistence with proper permissions
RUN mkdir -p /app/data && chown -R penguin:penguin /app/data

# Declare volume for state persistence
VOLUME ["/app/data"]

# Switch to non-root user
USER penguin

# Environment Variables Documentation:
# 
# The bot supports multiple secret management methods (checked in order):
#
# 1. DOPPLER (Recommended for production):
#    - Set DOPPLER_TOKEN environment variable
#    - Optional: DOPPLER_PROJECT (default: penguin-overlord)
#    - Optional: DOPPLER_CONFIG (default: prd)
#    - Bot will fetch DISCORD_BOT_TOKEN from Doppler automatically
#
# 2. AWS Secrets Manager:
#    - Set AWS credentials (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY)
#    - Set SECRETS_MANAGER=aws
#    - Configure secret name with AWS_SECRET_NAME
#
# 3. HashiCorp Vault:
#    - Set SECRETS_MANAGER=vault
#    - Set SECRETS_VAULT_URL and SECRETS_VAULT_TOKEN
#
# 4. Environment Variables (Simple, for development):
#    - Set DISCORD_BOT_TOKEN directly as environment variable
#    - Can be passed via docker run -e or in .env file mounted to container
#
# 5. .env File (Fallback):
#    - Mount .env file: -v /path/to/.env:/app/.env:ro
#    - File should contain: DISCORD_BOT_TOKEN=your_token_here
#
# Example Docker runs:
#
# With Doppler:
#   docker run -e DOPPLER_TOKEN=dp.st.xxx ghcr.io/chiefgyk3d/penguin-overlord
#
# With .env file:
#   docker run --env-file .env ghcr.io/chiefgyk3d/penguin-overlord
#
# With direct env var:
#   docker run -e DISCORD_BOT_TOKEN=your_token ghcr.io/chiefgyk3d/penguin-overlord

# Health check: with METRICS_ENABLED=true this verifies the Discord gateway
# is actually connected via the bot's own /metrics endpoint; otherwise it is
# a liveness no-op.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "scripts/healthcheck.py"]

# Set entrypoint
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# Default command (can be overridden)
# Note: Bot will load .env automatically via python-dotenv if present in /app/
CMD []
