# The Docker image

Everything about building, locally testing, and publishing the nilchela images
(basic and enhanced). The
[main README](../README.md) covers what nilchela is and how to run it; this is
the image-side detail.

---

## Build the basic image

```bash
docker build \
  -f docker/basic/Dockerfile \
  -t nilchela:dev \
  .
```

Override the base or `mise` version via build args — the defaults are the `ARG`
lines in [`docker/basic/Dockerfile`](../docker/basic/Dockerfile):

```bash
docker build \
  -f docker/basic/Dockerfile \
  --build-arg ZEROCLAW_VERSION=<zeroclaw-version> \
  --build-arg MISE_VERSION=<mise-release> \
  -t nilchela:dev \
  .
```

Prerequisites: Docker with BuildKit (default in Docker 23+ and recent Docker
Desktop), and network access to `ghcr.io` to pull the ZeroClaw base.

The enhanced variant is not built this way — see
[The enhanced image](#the-enhanced-image-nilchela-enhanced).

---

## The enhanced image (`nilchela-enhanced`)

The second variant: ZeroClaw **built from source** at a pinned upstream commit,
on **Debian trixie**, with three extra Cargo features — `sandbox-landlock`
(the primary driver), `observability-otel` and `webauthn`. The README's
[Two variants](../README.md#two-variants-basic-and-enhanced) table covers which
variant to pick; this is how the enhanced one is built.

It is **not** `FROM` the official ZeroClaw image. It builds upstream's own
`Dockerfile.debian` from the upstream source tree at the pin, with
[`enhanced.patch`](../docker/enhanced/enhanced.patch) applied, then assembles
the nilchela runtime on trixie in
[`docker/enhanced/Dockerfile`](../docker/enhanced/Dockerfile) — the same
`mise` + apt layer as the basic image. The why is in
[`PROVENANCE.md`](../docker/enhanced/PROVENANCE.md); the values live only in
[`pin.json`](../docker/enhanced/pin.json).

### The pin

`pin.json` is the one machine-readable place for the upstream repo, version tag
and commit sha. No copy of `Dockerfile.debian` lives in this repo — the build
checks out the upstream source tree at the pinned commit and the file arrives
with it. The commit sha is the pin: a moved tag, or a patch that no longer
applies, fails the check loudly.

```bash
# verify: the tag resolves to the pinned commit, and enhanced.patch applies
python3 docker/enhanced/rebase.py --check

# bump: move the pin to a new upstream tag (prints the upstream diff;
# leaves pin.json untouched if the patch conflicts)
python3 docker/enhanced/rebase.py v0.10.0
```

`--check` is also what the `Enhanced Pin` PR check runs.

An upstream release does not need a hand-run check: the daily
[`nilchela-upstream-watch.yaml`](../.github/workflows/nilchela-upstream-watch.yaml)
watcher runs `rebase.py <new-tag>` when `zeroclaw-labs/zeroclaw` publishes a
release newer than the pin and opens an issue for that release (once — an
issue the watcher itself filed for the tag, open or closed, suppresses
further reports; a stranger's issue with the same title does not). The issue
carries the pinned vs new commit, whether `enhanced.patch` applies
cleanly (or the rejected hunk on conflict), and the upstream
`Dockerfile.debian` diff. The watcher does not push a branch or open a PR —
the bump PR is made from the issue under normal review.

### Build the enhanced image

[`docker/enhanced/build_local.py`](../docker/enhanced/build_local.py) runs the
whole recipe below and asserts the result: `zeroclaw --version` must name the
pinned commit. It never pushes — the resulting image is a local dev tag.
Requires Docker with Buildx, git and Python 3 (stdlib only), and a Buildx
builder that is not the `docker` driver — that driver cannot export OCI
layouts or take an `oci-layout://` named build context. The default local
builder is the `docker` driver; create a container builder once:

```bash
docker buildx create --name nilchela --driver docker-container --use --bootstrap
```

(or select one for a single run with `BUILDX_BUILDER=<name>`).

```bash
python3 docker/enhanced/build_local.py                 # full build (compiles Rust, slow)
python3 docker/enhanced/build_local.py --runtime-only  # reuse .cache/zc-bin-oci; runtime layer only
```

`--tag`, `--oci-dir` and `--platform` override the image ref, the binaries
layout directory and the build platform.

The two steps it runs — upstream's source tree plus the patch, built to its
`binaries` stage into a local OCI layout; then the nilchela runtime from that
layout. Passing the stage as an OCI layout named build context is the same
handoff the build workflow uses (`--build-context bin=oci-layout://…`,
`--build-arg BIN=bin`):

```bash
# 1. upstream tree at the pin, patched, built to the `binaries` stage
git init zc && cd zc
git remote add origin https://github.com/zeroclaw-labs/zeroclaw
git fetch --depth 1 origin <pin commit>    # the commit in docker/enhanced/pin.json
git checkout FETCH_HEAD
git apply ../docker/enhanced/enhanced.patch
docker buildx build --target binaries \
  --build-arg ZEROCLAW_BUILD_ID="$(git rev-parse HEAD)" \
  --output type=oci,dest=../zc-bin-oci,tar=false \
  -f Dockerfile.debian .
cd ..

# 2. the nilchela runtime, from the binaries OCI layout
docker buildx build \
  --build-context bin=oci-layout://zc-bin-oci \
  --build-arg BIN=bin \
  --load \
  -f docker/enhanced/Dockerfile \
  -t nilchela-enhanced:dev \
  .
```

`ZEROCLAW_BUILD_ID` is what makes `zeroclaw --version` name the pinned commit
instead of `(unknown)`; the build workflow passes the same value and asserts
it. Step 1 is the Rust compile (tens of minutes). Step 2 is the apt + `mise`
layer (about a minute) and compiles nothing — a runtime-only change reruns
step 2 alone.

> If `apt-get` in step 2 fails with `Temporary failure resolving …`, the build
> container has no working DNS or egress on your host (not a Dockerfile
> problem) — retry step 2 with `--network=host` to use the host network
> directly.

### Publish the enhanced image

`ghcr.io/infiniteprimates/nilchela-enhanced` releases on the same repo `v*`
git-tag flow, the same workflow, and the same tag set as the basic image —
`<semver>`, `<major>.<minor>`, `sha-<commit>`, `latest`, multi-arch — and in
the same run: one `v*` tag builds both images and the merge job publishes both
indexes together, so either both land or neither does. The upstream ZeroClaw
version is not in the tag: `zeroclaw --version` inside the image reports it and
the pinned commit, and the pin is in
[`docker/enhanced/pin.json`](../docker/enhanced/pin.json) at that tag.

The workflow is
[`.github/workflows/nilchela-container-build-publish.yaml`](../.github/workflows/nilchela-container-build-publish.yaml)
(see [Publishing](#publishing) for the job graph shared with the basic image).
The enhanced leg:

- **Native per-architecture builds** — `linux/amd64` on `ubuntu-26.04` and
  `linux/arm64` on `ubuntu-26.04-arm`; never one buildx invocation for both
  (it runs the arm64 `rustc` under QEMU, which OOMs at 16 GiB). Each leg
  verifies the pin (`rebase.py --check`), checks out the pinned upstream tree,
  applies `enhanced.patch`, and pushes its image **by digest only** — nothing
  is tagged if a leg fails.
- **Trivy gate** — a leg fails on any *fixable* CRITICAL or HIGH
  (`--ignore-unfixed`): an unfixable base CVE must not block every build.
  Unfixable CRITICAL/HIGH findings are recorded in the standing **Trivy triage
  record** issue and are never blockers (see [Publishing](#publishing)).
- **Merge** — `docker buildx imagetools create` combines the two per-arch
  digests into one index and applies the tag set above. The index carries the
  OCI annotations Artifact Hub reads — the `org.opencontainers.image.*` set
  (`created`, `description`, …) plus the readme-url and logo-url — because on
  a multi-arch index those take precedence over the per-arch labels. The
  merge job's metadata step sets `DOCKER_METADATA_ANNOTATIONS_LEVELS: index`
  (the action's default level is `manifest`) and the merge step passes the
  level-prefixed lines to `imagetools create` unchanged.
- **Resolved base digest** — the runtime base is the floating
  `debian:trixie-slim` tag (no digest pin in the Dockerfile). A `resolve` job
  resolves its current index digest once per run and both architecture legs
  build with `ZEROCLAW_BASE_RUNTIME=debian:trixie-slim@sha256:<digest>`. The
  image labels record what was used: `org.opencontainers.image.base.name`
  (the digest-pinned reference) and `org.opencontainers.image.base.digest`.
- **SBOM + provenance** — BuildKit attaches an SBOM and SLSA provenance
  attestation to each per-arch image (`sbom: true`, `provenance: mode=max`).
- **Signing** — the merge job signs the merged index keyless with cosign
  (Sigstore Fulcio/Rekor) and then verifies its own signature.

Verify the signature:

```bash
cosign verify ghcr.io/infiniteprimates/nilchela-enhanced:<version> \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/infiniteprimates/nilchela/\.github/workflows/nilchela-container-build-publish\.yaml@refs/tags/'
```

---

## Emulate the pod locally

The pod model has three volumes (`/tools`, `/cache`, `/config`) and a non-root
user. Emulating it locally catches the permission model before it reaches a
cluster — which is worth doing, because the ownership split is the part that
fails quietly.

The commands below use `nilchela:dev`; substitute `nilchela-enhanced:dev` for
the enhanced variant — the pod model is identical.

Start from the pinned example and fill in real versions:

```bash
cp mise.toml.example mise.toml   # then replace every <version>
```

Then:

```bash
# Volumes
docker volume create zc-tools
docker volume create zc-cache

# Emulate pod ownership — chown the cache so the non-root agent can write it
docker run --rm -v zc-cache:/cache busybox chown -R 65534:65534 /cache

# Stage mise.toml (substitute for the ConfigMap)
mkdir -p /tmp/zc-pod/config && cp mise.toml /tmp/zc-pod/config/

# "initContainer" — install pinned toolchains into /tools
docker run --rm \
  -e MISE_DATA_DIR=/tools \
  -e MISE_GLOBAL_CONFIG_FILE=/config/mise.toml \
  -e MISE_TRUSTED_CONFIG_PATHS=/config \
  -e MISE_CACHE_DIR=/cache/mise \
  --entrypoint mise \
  -v zc-tools:/tools -v zc-cache:/cache -v /tmp/zc-pod/config:/config \
  nilchela:dev install

# "main container" — verify tools resolve through shims (read-only /tools)
docker run --rm \
  -e MISE_DATA_DIR=/tools \
  -e MISE_GLOBAL_CONFIG_FILE=/config/mise.toml \
  -e MISE_TRUSTED_CONFIG_PATHS=/config \
  -e PATH="/tools/shims:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
  --entrypoint /bin/bash \
  -v zc-tools:/tools:ro -v zc-cache:/cache -v /tmp/zc-pod/config:/config:ro \
  nilchela:dev -lc 'which go cargo node python uv gh && go version && cargo --version'
```

---

## Deployment shape

This is the pod model the image is built for, and what the
[Helm chart](../charts/nilchela/README.md) encodes in values:

1. **An initContainer** runs `mise install` as **root** to populate a `/tools`
   volume from your pinned `mise.toml`.
2. **A second initContainer** `chown`s the volumes to `65534:65534` — the
   ownership the non-root agent needs, and only that. It is not recursive, on
   purpose: a `chown -R` over a warm cache tree is minutes of pod start-up.
3. **The agent container** runs non-root (`65534`), mounts `/tools`
   **read-only**, and gets its toolchain env from shims plus `mise.toml`'s
   `[env]`.

4. **The HTTP gateway** — `zeroclaw daemon` supervises one, on port `42617`:
   the dashboard, the REST API and `/health`. The base image bakes a
   `[gateway]` config (`host = "[::]"`, `allow_public_bind = true`) at
   `/zeroclaw-data/.zeroclaw/config.toml`, so a bare `docker run` **does** bind
   all interfaces. The Helm chart mounts a PVC over `/zeroclaw-data`, which
   **shadows** that baked file — the daemon then falls back to its schema
   default (`host = 127.0.0.1`), which is loopback-only. The chart compensates
   with two schema-mirror env vars (`ZEROCLAW_gateway__host`,
   `ZEROCLAW_gateway__allow_public_bind`) so its ClusterIP Service has
   something to front. Anything reproducing this pod model by hand must do the
   same, or the gateway will be dialable only from inside the pod.

   > **`/health` is unauthenticated.** It returns pairing state (`paired`,
   > `require_pairing`) and a runtime health snapshot. It is a fine probe
   > target and a poor published URL — terminate auth in front of anything you
   > expose beyond the cluster.

**The deployment deliberately uses no `fsGroup`** — split ownership
(`/tools` → root, `/cache` and `/zeroclaw-data` → `65534`) is done per-volume.
An fsGroup would also grant the agent's group write access to `/tools`, and the
next `mise install` runs as root: that would let the agent overwrite the
toolchains it is about to execute.

> **Requirement:** provision a `zeroclaw-tools` (≈10 GB) and a bounded
> `zeroclaw-cache` PVC, plus storage for `/zeroclaw-data`, and render your
> `mise.toml` into a ConfigMap mounted at `/config`.

---

## Configuration

### `mise.toml` — the single source of truth

All tool versions and runtime env live in a `mise.toml` (rendered into a
ConfigMap at deploy time; use [`mise.toml.example`](../mise.toml.example) as
your starting point). Key sections:

- **`[tools]`** — exact-pinned tool versions. Bump one, and only the delta
  downloads on next start.
- **`[env]`** — toolchain runtime vars (build-cache locations). Kept here —
  **not** in the Dockerfile — so the image stays decoupled from the toolchain
  set.

> **Why this split?** `mise` reads its own bootstrap env (`MISE_DATA_DIR`,
> `MISE_GLOBAL_CONFIG_FILE`, etc.) at process start, before it can read
> `mise.toml` — so those live in the Dockerfile as `ENV`. Toolchain runtime env
> (`CARGO_HOME`, `GOMODCACHE`, …) is surfaced via `mise env`/shims and lives in
> `[env]`. The cache-redirect entries are deliberate policy (keep caches off
> `/zeroclaw-data`), not boilerplate — `mise` can't infer them.

### Generating the environment dynamically

Rather than hand-enumerating env vars, `mise` can emit the full environment it
knows (PATH + `[env]` + tool/plugin-set vars) in one shot:

```bash
eval "$(mise env -s bash)"       # sourceable shell form
mise env --dotenv > .env         # dotenv form
mise env --json                  # json form
```

In the nilchela container this is not required — shims already surface `[env]`
to child processes, and the entrypoint sets `PATH` via `mise env` — but it is
the lever if you want to source everything dynamically instead of relying on
the entrypoint-provided `PATH` and configured `[env]`.

### Three defaults that changed in ZeroClaw 0.9.1

Each of these fails quietly rather than loudly, which is why they are worth
checking when you bump the base image.

- **Built-in skills are off unless a profile asks for them.**
  `runtime_profiles.<profile>.builtin_skills` now defaults to false, so no agent
  gets the built-in `zeroclaw` documentation skill unless its profile sets it
  true. Nothing warns — the agent simply never reaches for the docs. To keep it,
  set `builtin_skills = true` in the relevant `[runtime_profiles.<profile>]`.
- **A disabled channel no longer sends.** Cron and one-off output addressed to a
  channel instance with `enabled = false` is dropped while the run still reports
  success. Set `enabled = true` on every instance that should keep sending.
- **More credential and history files are refused by default.** The default Unix
  policy now denies `~/.netrc`, package-manager credentials, Docker and
  Kubernetes config, and shell history, plus the macOS user-state directories.
  `glob_search` also applies the allowed-root check to `~/…` patterns, so a
  search rooted there is refused unless the pattern sits under an allowed root.
  Audit any workflow that reads those locations, and keep the exceptions narrow.

### Storage model

| Path | Purpose | Ownership | Lifecycle |
|---|---|---|---|
| `/tools` | installed toolchains | root (RO to agent) | durable, shared |
| `/cache` | build caches (cargo/go/npm/uv) | 65534 | disposable |
| `/config` | `mise.toml` (ConfigMap) | — | GitOps-tracked |
| `/zeroclaw-data` | repos/workspaces/notes | 65534 | durable |

Build caches are redirected off the durable data volume precisely so it doesn't
balloon with disposable registries.

---

## Publishing

The **basic** image is published to **GitHub Container Registry**
(`ghcr.io/infiniteprimates/nilchela`) by
[`.github/workflows/nilchela-container-build-publish.yaml`](../.github/workflows/nilchela-container-build-publish.yaml),
which runs on `v*` git tags — a tag push, or a dispatch at a tag ref (the
weekly scheduler's route, below). The same run builds the **enhanced**
image (`ghcr.io/infiniteprimates/nilchela-enhanced`) with the same tag set and
the same gates; every leg of both images must pass before the merge job runs,
so either both images publish or neither does:

- **Tags** — `<semver>` (for example `0.0.3` from git tag `v0.0.3`),
  `<major>.<minor>` (for example `0.0`), `sha-<commit>`, and `latest`.
  `latest` is a moving pointer to the newest release — convenient for a test
  instance or a "what's the latest?" lookup, but deployments pin `<semver>`,
  `sha-<commit>`, or a digest so a redeploy never silently changes the image.
- **Multi-arch** — one native runner per architecture (`linux/amd64` on
  `ubuntu-26.04`, `linux/arm64` on `ubuntu-26.04-arm`), each pushing its image
  by digest only; never one buildx invocation for both platforms.
- **Gated before tagged** — the build pushes by digest only; a fixable-only
  Trivy gate (CRITICAL/HIGH, `--ignore-unfixed`) scans each architecture and
  fails the run before any tag is applied. Severity totals are recorded in the
  run summary on every build.
- **Triage record** — unfixable CRITICAL/HIGH findings never block a build.
  The `triage` job folds the four per-leg Trivy reports into one standing
  issue, *Trivy triage record — unfixable CRITICAL/HIGH findings*: the
  unfixable findings by package plus a trend of severity totals across runs.
  It updates even on runs the gate failed, so the record shows what stopped
  the build.
- **SBOM + provenance** — BuildKit attaches an SBOM and SLSA provenance
  attestation to each per-arch image (`sbom: true`, `provenance: mode=max`).
- **Signing** — the merge job signs each merged index keyless with cosign
  (Sigstore Fulcio/Rekor) and then verifies the signature. `latest` points at
  the same signed index as the release tags.
- **Release notes** — the `release` job records both index digests in the
  GitHub release for the tag.
- **Weekly rebuild** —
  [`nilchela-weekly-rebuild.yaml`](../.github/workflows/nilchela-weekly-rebuild.yaml)
  runs every Monday 06:00 UTC: it cuts the next patch-level `v*` tag at main
  HEAD and dispatches the build-publish workflow at that tag ref (a
  `GITHUB_TOKEN`-pushed tag starts no workflow run, so the scheduler
  dispatches). Both Dockerfiles `apt-get upgrade` their base at build time and
  the enhanced image resolves the current `debian:trixie-slim` digest once per
  run, so the weekly tag keeps both images current. Manual dispatch stays
  available for urgent bumps.
- **Auto-created** — GHCR creates the package on first push, and defaults it to
  **private**. Set its visibility to "public" in the GHCR package settings, or
  nobody outside the org can pull it.
- **No registry secret needed** — the workflow's `permissions: packages: write`
  grants what `GITHUB_TOKEN` requires; `id-token: write` supplies the OIDC
  token cosign signs with.
- **Pull requests build but do not push**
  ([`nilchela-container-pr.yaml`](../.github/workflows/nilchela-container-pr.yaml)),
  which is the check to mark required in branch protection.

To publish: push a `v*` tag, or dispatch the build-publish workflow at a tag
ref. Pushing to `main` does not publish an image.

Verify the signature:

```bash
cosign verify ghcr.io/infiniteprimates/nilchela:<version> \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/infiniteprimates/nilchela/\.github/workflows/nilchela-container-build-publish\.yaml@refs/tags/'
```

The **enhanced** image (`ghcr.io/infiniteprimates/nilchela-enhanced`) follows
the same tag flow — see [Publish the enhanced image](#publish-the-enhanced-image).

> For a *different* registry (self-hosted Harbor, Docker Hub, etc.), swap the
> `registry`/`username`/`password` in the login step and add its credentials as
> a secret.
