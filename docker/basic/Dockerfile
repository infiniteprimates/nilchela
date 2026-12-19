# syntax=docker/dockerfile:1.7-labs

# =============================================================================
# nilchela — "the empty claw, equipped"
#
# A thin, opinionated dev image for [ZeroClaw](https://github.com/zeroclaw-labs/zeroclaw)
# agents. It layers OS-level tooling + the `mise` version manager on top of the
# official ZeroClaw Debian base, then installs dev toolchains at *runtime* (not
# build time).
#
# This image carries three things:
#   1. OS-level tooling (apt) layered on the base's bash/curl/git.
#   2. The `mise` CLI — the version manager that installs dev toolchains.
#   3. An ENTRYPOINT that runs the base daemon under `mise exec`, so the process
#      inherits the toolchain env + [env] vars (see the ENTRYPOINT note below).
#
# Dev toolchains (go/node/python/rust/uv/gh) are installed at container start by
# an initContainer running `mise install` directly, reading pins from a
# ConfigMap-mounted mise.toml. Version bumps = edit mise.toml + roll; the image
# does NOT rebuild.
#
# Design principles:
#   * THIN IMAGE — no toolchains baked in (~300 MB vs ~3 GB). Fast pull.
#   * NON-ROOT — returns to USER 65534 (the base's posture) after install.
#   * DECOUPLED — toolchain env vars live in mise.toml's [env], NOT here (see
#     the `# MISE SELF-CONFIG` note below).
# =============================================================================

# Abstract the base image version away from this image's own version.
ARG ZEROCLAW_VERSION=0.9.1
FROM ghcr.io/zeroclaw-labs/zeroclaw:v${ZEROCLAW_VERSION}-debian

# Re-declared inside the stage on purpose: an ARG set before FROM is not visible
# to instructions after it, so the label below would expand to an empty string.
ARG ZEROCLAW_VERSION

# ---- Provenance labels ------------------------------------------------------
# base.name is the OCI annotation for the base image reference, derived from the
# ARG above so it cannot drift from the FROM line. base.digest is deliberately
# absent: it can only be read from the registry at publish time, and a digest
# nobody observed is worse than no digest at all.
LABEL org.opencontainers.image.title="nilchela" \
      org.opencontainers.image.description="Thin, opinionated ZeroClaw dev image; installs mise-managed toolchains at runtime." \
      org.opencontainers.image.source="https://github.com/infiniteprimates/nilchela" \
      org.opencontainers.image.licenses="MIT OR Apache-2.0" \
      org.opencontainers.image.base.name="ghcr.io/zeroclaw-labs/zeroclaw:v${ZEROCLAW_VERSION}-debian"

# mise CLI version — pin to the current release (bump deliberately).
ARG MISE_VERSION=v2026.9.3

USER root

# ---- License obligations travel with the artefact --------------------------
# This image redistributes the ZeroClaw base image, so Apache-2.0 §4 conditions
# attach: recipients must receive the license text and the retained NOTICE. Copied
# into the image rather than left in the repo, so the obligation survives being
# pulled by someone who never sees this repository. .dockerignore deliberately
# does not exclude these paths — a `LICENSE*` rule there would fail this COPY.
COPY LICENSE-MIT LICENSE-APACHE NOTICE /usr/share/doc/nilchela/

# ---- OS-level tooling (bash/curl/git already in base) ----------------------
# build-essential + pkg-config = native-compile baseline. Deliberately NOT
# installing libssl-dev (OpenSSL headers) — portability-lean default.
# unzip + xz-utils = needed by mise to extract toolchain archives at install.
# jq + git-lfs + openssh-client = general dev/ops conveniences.
#
# `apt-get upgrade` before the install is not optional: the Trivy gate fails
# every fixable HIGH/CRITICAL finding, and packages already present in the
# base image never move because `apt-get install` only upgrades what it names.
# v0.1.7's tag run failed the gate on 16 such fixes from the base (util-linux,
# libpam, zstd, shadow-utils, zlib) — the same fix the enhanced image took for
# v0.1.4.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        build-essential \
        pkg-config \
        jq \
        git-lfs \
        openssh-client \
        unzip \
        xz-utils \
    && git lfs install --system \
    && rm -rf /var/lib/apt/lists/*

# ---- mise CLI only (toolchains are installed at runtime, not here) --------
RUN curl -fsSL https://mise.run -o /tmp/install-mise.sh \
    && MISE_INSTALL_PATH=/usr/local/bin/mise MISE_VERSION="${MISE_VERSION}" sh /tmp/install-mise.sh \
    && rm /tmp/install-mise.sh

# ---- MISE SELF-CONFIG ------------------------------------------------------
# ONLY mise's own bootstrap env goes here. These are read by mise at process
# start (before it can read mise.toml), so they CANNOT live in [env].
#
#   MISE_DATA_DIR           -> /tools   (toolchain install root = tools volume)
#   MISE_GLOBAL_CONFIG_FILE -> /config/mise.toml (ConfigMap-mounted pins)
#   MISE_TRUSTED_CONFIG_PATHS-> /config (trust that config non-interactively)
#   MISE_RUSTUP_HOME        -> /tools/rustup  (rust toolchains live OUTSIDE
#                               mise's installs dir; rustup manages them)
#   MISE_CACHE_DIR          -> /cache/mise (mise's own download cache)
#
# Toolchain RUNTIME env (CARGO_HOME, GOMODCACHE, GOCACHE, NPM_CONFIG_CACHE,
# UV_CACHE_DIR, ...) deliberately does NOT live here. It belongs in mise.toml's
# [env] section and is surfaced via `mise env` — which the entrypoint sources,
# and shims apply to child processes. That keeps this Dockerfile decoupled from
# the specific toolchain set — add a tool in mise.toml, no image change needed.
#
# PATH is also omitted here on purpose: the entrypoint builds it via `mise env`
# (shims + active tool dirs), a single source of truth instead of a hand-
# maintained list that would drift as tools change.
ENV MISE_DATA_DIR=/tools \
    MISE_GLOBAL_CONFIG_FILE=/config/mise.toml \
    MISE_TRUSTED_CONFIG_PATHS=/config \
    MISE_RUSTUP_HOME=/tools/rustup \
    MISE_CACHE_DIR=/cache/mise

# ---- Entrypoint: run the base daemon under mise exec ----------------------
# The base image runs ENTRYPOINT ["zeroclaw"] + CMD ["daemon"]. We override
# ENTRYPOINT to `mise exec`, which applies the full mise environment (PATH via
# shims + the mise.toml [env] vars) to the child process and runs it. CMD
# ["daemon"] is inherited from the base and appended after `--`, yielding:
#   mise exec -- /usr/local/bin/zeroclaw daemon
# No wrapper script is needed — `mise exec` is the native primitive for this.
ENTRYPOINT ["mise", "exec", "--", "/usr/local/bin/zeroclaw"]
CMD ["daemon"]

# ---- Back to the image's non-root posture ----------------------------------
USER 65534:65534
WORKDIR /zeroclaw-data
