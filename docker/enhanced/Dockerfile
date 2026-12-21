# syntax=docker/dockerfile:1.7-labs

# =============================================================================
# nilchela-enhanced — the full ZeroClaw dev image
#
# Built in two steps:
#
#   1. upstream's pinned Dockerfile.debian (+ enhanced.patch — see PROVENANCE.md)
#      is built to its `binaries` stage, per architecture:
#          docker build --target binaries -t zc-bin:<arch> -f Dockerfile.debian .
#   2. this file assembles the runtime from those artifacts on Debian trixie and
#      appends the same nilchela layer as docker/basic/Dockerfile:
#          docker build --build-arg BIN=zc-bin:<arch> -f docker/enhanced/Dockerfile .
#
# CI (the enhanced-build leg of nilchela-container-build-publish.yaml) runs the
# same two builds per architecture on a native runner, but carries the binaries
# stage between them
# as a named build context — `--build-context bin=oci-layout://<dir>` with
# `--build-arg BIN=bin` — so the stage needs neither a registry push nor a
# local image tag.
#
# Nothing here compiles: the binaries come from the BIN stage image, so a
# runtime-only change (apt package, mise version) rebuilds no Rust.
# =============================================================================

# The upstream `binaries` stage image — built first, passed in per architecture.
# Local builds pass an image tag; CI passes a buildx named context name (see
# the header).
ARG BIN=zc-bin:local

# Runtime base: debian:trixie-slim — the floating tag (S3.1), not a digest
# pin. CI resolves the current OCI index digest once per run (imagetools
# inspect) and passes the pinned ref through this ARG to both architecture
# legs, so one run builds on one base; the image labels record the digest
# actually used. Declared before the first FROM: only pre-FROM ARGs are
# visible to a FROM.
ARG ZEROCLAW_BASE_RUNTIME=debian:trixie-slim

FROM ${BIN} AS binaries

FROM ${ZEROCLAW_BASE_RUNTIME} AS runtime

# Re-declared inside the stage on purpose: an ARG set before FROM is not visible
# to instructions after it, so the label below would expand to an empty string.
ARG ZEROCLAW_BASE_RUNTIME

# ---- Provenance labels ------------------------------------------------------
# base.name is the runtime base reference — CI passes it digest-pinned (the
# run's resolved digest), so it names the exact base the image was built on.
# The build workflow also sets org.opencontainers.image.base.digest from the
# same resolve step.
LABEL org.opencontainers.image.title="nilchela-enhanced" \
      org.opencontainers.image.description="Full ZeroClaw dev image: Debian trixie runtime with sandbox-landlock, mise-managed toolchains installed at runtime." \
      org.opencontainers.image.source="https://github.com/infiniteprimates/nilchela" \
      org.opencontainers.image.licenses="MIT OR Apache-2.0" \
      org.opencontainers.image.base.name="${ZEROCLAW_BASE_RUNTIME}"

# mise CLI version — pin to the current release (bump deliberately).
ARG MISE_VERSION=v2026.9.3

USER root

# ---- License obligations travel with the artefact --------------------------
# The image redistributes ZeroClaw binaries, so Apache-2.0 §4 conditions attach:
# recipients must receive the license text and the retained NOTICE. Copied into
# the image rather than left in the repo, so the obligation survives being
# pulled by someone who never sees this repository.
COPY LICENSE-MIT LICENSE-APACHE NOTICE /usr/share/doc/nilchela/

# ---- Runtime packages ------------------------------------------------------
# Upstream's runtime set (bash, ca-certificates, curl, git) plus the nilchela
# dev toolset from docker/basic/Dockerfile.
# Deliberately NOT installed:
#   * vim-tiny — upstream's Dockerfile lists it, but the published -debian
#     image does not carry it either, so omitting it is parity;
#   * libssl-dev — portability-lean default (same call as the basic image);
#   * dev toolchains — mise installs those at runtime.
# The ca-certificates assertion is upstream's: fail the build if the runtime's
# ca-certificates is older than the fix level.
#
# `apt-get upgrade` before the install is not optional: the base image's
# packages are only as new as its build (a digest is a snapshot; the floating
# tag is whatever Debian last pushed), and the Trivy gate fails every fixable
# HIGH/CRITICAL finding (S3.2). v0.1.4's first tag run failed the gate on
# three such fixes — libzstd1 (CVE-2026-124851) and passwd/login.defs
# (CVE-2026-150246), fixed in +deb13u1 — which `apt-get install` never pulled
# because the packages are already present in the base image.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        git \
        build-essential \
        pkg-config \
        jq \
        git-lfs \
        openssh-client \
        unzip \
        xz-utils \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' ca-certificates)" ge '20250419~deb12u2' \
    && git lfs install --system \
    && rm -rf /var/lib/apt/lists/*

# ---- Artifacts from the upstream build -------------------------------------
COPY --from=binaries /out/zeroclaw /usr/local/bin/zeroclaw
COPY --from=binaries /out/zerocode /usr/local/bin/zerocode
# The dashboard is installed outside /zeroclaw-data (upstream layout, #6400) so
# a bind mount on /zeroclaw-data cannot shadow it.
COPY --from=binaries /out/web /usr/share/zeroclawlabs/web/dist
# /out/zeroclaw-data carries the builder's default config and 65534 ownership
# (cp -a in the binaries stage) — no chown needed here.
COPY --from=binaries /out/zeroclaw-data /zeroclaw-data

# ---- mise CLI only (toolchains are installed at runtime, not here) --------
RUN curl -fsSL https://mise.run -o /tmp/install-mise.sh \
    && MISE_INSTALL_PATH=/usr/local/bin/mise MISE_VERSION="${MISE_VERSION}" sh /tmp/install-mise.sh \
    && rm /tmp/install-mise.sh

# ---- Environment -----------------------------------------------------------
# Upstream's runtime environment, unchanged.
ENV LANG=C.UTF-8 \
    ZEROCLAW_DATA_DIR=/zeroclaw-data/data \
    HOME=/zeroclaw-data \
    ZEROCLAW_GATEWAY_PORT=42617

# ---- MISE SELF-CONFIG ------------------------------------------------------
# Same values as docker/basic/Dockerfile: ONLY mise's own bootstrap env goes
# here — toolchain runtime env lives in mise.toml's [env], surfaced at runtime.
ENV MISE_DATA_DIR=/tools \
    MISE_GLOBAL_CONFIG_FILE=/config/mise.toml \
    MISE_TRUSTED_CONFIG_PATHS=/config \
    MISE_RUSTUP_HOME=/tools/rustup \
    MISE_CACHE_DIR=/cache/mise

WORKDIR /zeroclaw-data
EXPOSE 42617
HEALTHCHECK --interval=60s --timeout=10s --retries=3 --start-period=10s \
    CMD ["zeroclaw", "status", "--format=exit-code"]

# Same contract as the basic image: run the daemon under mise exec so it
# inherits the toolchain env + mise.toml [env] vars:
#   mise exec -- /usr/local/bin/zeroclaw daemon
ENTRYPOINT ["mise", "exec", "--", "/usr/local/bin/zeroclaw"]
CMD ["daemon"]

# ---- Back to the image's non-root posture ----------------------------------
USER 65534:65534
