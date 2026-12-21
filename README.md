<p align="center">
  <img src="docs/assets/nilchela-logo.svg" width="360" alt="A mechanical crab claw gripping a screwdriver, flanked by two angle brackets.">
</p>

<h1 align="center">nilchela</h1>

<p align="center"><strong>"the empty claw, equipped."</strong></p>

---

[![Artifact Hub](https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/nilchela)](https://artifacthub.io/packages/search?repo=nilchela)
[![Artifact Hub](https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/nilchela-enhanced)](https://artifacthub.io/packages/search?repo=nilchela-enhanced)
[![Artifact Hub](https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/nilchela-charts)](https://artifacthub.io/packages/search?repo=nilchela-charts)

A thin, development-enabled image for [ZeroClaw](https://github.com/zeroclaw-labs/zeroclaw) agents — the official base plus a clean pattern for provisioning language toolchains *at runtime* instead of baking them in, built on `build-essential` and the [`mise`](https://mise.jdx.dev) version manager. It ships in two variants: **basic** (the official ZeroClaw base, untouched) and **enhanced** (ZeroClaw built from source on Debian trixie, with extra features) — see [Two variants](#two-variants-basic-and-enhanced).

Built with ❤️ by [rawlink](https://github.com/rawlink) on [ZeroClaw](https://github.com/zeroclaw-labs/zeroclaw) (MIT OR Apache-2.0). nilchela is an independent community project and is not affiliated with or endorsed by ZeroClaw Labs.

---

## Why this exists

The official ZeroClaw image (`ghcr.io/zeroclaw-labs/zeroclaw`) is deliberately minimal — a lean agent host with `bash`, `git`, `curl`, and nothing else. That's the right call for its job (small attack surface).

But an agent that needs to *build* things — run `cargo`, `go`, `node`, `python` — has no toolchain. Baking those in creates a ~3 GB image that rebuilds on every version bump and pulls slowly.

**nilchela decouples the two.** It layers `mise` + OS build tools on the base, then installs pinned toolchains into a mounted volume at container start. The result:

| | Baked-in toolchains | nilchela |
|---|---|---|
| Image size | ~3 GB | ~700 MB |
| Version bump | full rebuild + re-pull | edit `mise.toml` + roll |
| Non-root posture | often broken | preserved (`USER 65534`) |
| Toolchain set | fixed at build | configurable per-deploy |

Because the toolchains live in a volume rather than the image, rebuilding the image leaves them untouched — and wiping the volume to reclaim space does not require a rebuild.

---

## How it works

1. **Build a thin image** — OS tooling + the `mise` CLI. No toolchains.
2. **Pin tools in `mise.toml`** — exact versions for `go`, `node`, `python`, `rust`, `uv`, `gh`, and runtime env (build-cache locations). See [`mise.toml.example`](mise.toml.example).
3. **Install at start** — an initContainer runs `mise install` into a mounted `/tools` volume (root-owned). `mise` is address-and-skip: a warm volume starts near-instantly, offline-quiet.
4. **Run non-root** — the agent container mounts `/tools` read-only and invokes tools via shims on `PATH`.
5. **Enter through `mise exec`** — the image overrides the base `ENTRYPOINT`, so the daemon starts as `mise exec -- /usr/local/bin/zeroclaw daemon` and inherits the full mise environment: `PATH` assembled from the shims and the active tool directories, plus every `[env]` variable from `mise.toml`. There is deliberately **no baked `PATH`** and no wrapper script — `mise exec` is the primitive. If you replace the entrypoint, you own this: source `mise env` yourself, or the child process sees no toolchain.

---

## What's included

**OS-level (apt):** `build-essential`, `pkg-config`, `ca-certificates`, `curl`, `jq`, `git-lfs`, `openssh-client`, `unzip`, `xz-utils` — layered on the base's `bash`/`git`/`curl`.

**Runtime toolchains (via `mise`, configurable):** nothing is baked in. You pin the set you want in your `mise.toml` (Go, Node, Python, Rust with `rustfmt` + `clippy`, `uv`, the GitHub CLI, …) — add/remove tools there without touching the image.

---

## Two variants: basic and enhanced

Both variants ship the same nilchela runtime layer (`mise` + the apt tool set, `USER 65534`, `/zeroclaw-data`, the `mise exec` entrypoint). They differ in which ZeroClaw they run:

| | `nilchela` (basic) | `nilchela-enhanced` |
|---|---|---|
| Registry | `ghcr.io/infiniteprimates/nilchela` | `ghcr.io/infiniteprimates/nilchela-enhanced` |
| ZeroClaw from | the official `ghcr.io/zeroclaw-labs/zeroclaw` `-debian` base image (version: `ZEROCLAW_VERSION` in [`docker/basic/Dockerfile`](docker/basic/Dockerfile)) | **source**, built in this repo at the upstream commit pinned in [`docker/enhanced/pin.json`](docker/enhanced/pin.json) |
| Feature set | upstream's official `dist` set | `dist` **+ 3**: `sandbox-landlock`, `observability-otel`, `webauthn` |
| Runtime OS | Debian bookworm (upstream's base) | Debian **trixie** |
| Build | one `docker build` | two steps: upstream's tree + [`enhanced.patch`](docker/enhanced/enhanced.patch) → binaries, then [`docker/enhanced/Dockerfile`](docker/enhanced/Dockerfile) |

**Choose `enhanced`** when you want what the official image does not carry:

- **`sandbox-landlock`** — the primary driver: the only sandbox usable in-container. The official image does not carry the feature at all.
- **`observability-otel`** — metrics and traces export to an OpenTelemetry collector.
- **`webauthn`** — hardware-token second factor for dashboard sign-in.
- Debian trixie as the runtime userland — and the smaller CVE delta that comes with it (measurements in the S0 memo, see [`PROVENANCE.md`](docker/enhanced/PROVENANCE.md)).

**Choose `basic`** when you want to follow the official published image exactly: the same binary upstream publishes, no from-source compile, and the base is bumped with a single `ARG ZEROCLAW_VERSION`.

**Drop-in at the contract level — not identical.** Both variants present the same runtime contract: entrypoint `mise exec -- /usr/local/bin/zeroclaw` with CMD `daemon`, port `42617`, `/zeroclaw-data`, uid/gid `65534:65534`, and the same `zeroclaw status --format=exit-code` healthcheck. What differs is the userland (trixie vs bookworm) and the compiled feature set (a strict superset of `dist`).

**Version pairing.** One repo `v*` tag publishes both images at that tag — `nilchela:<tag>` and `nilchela-enhanced:<tag>` — so the variants share a version and cannot drift apart. The upstream ZeroClaw version is a separate number: `zeroclaw --version` inside the image reports it along with the commit it was built from; the basic image's `org.opencontainers.image.base.name` label carries its `-debian` base tag, and the enhanced pin lives in [`docker/enhanced/pin.json`](docker/enhanced/pin.json). The Helm chart's `appVersion` is the image tag its preset variants deploy.

Build instructions, the pin/rebase flow, and publishing for the enhanced variant: [`docs/docker.md` → The enhanced image](docs/docker.md#the-enhanced-image-nilchela-enhanced).

---

## Install

### Kubernetes (Helm)

This repo ships a reference chart at [`charts/nilchela`](charts/nilchela) — a nilchela-native values surface rendered by the [bjw-s `common`](https://bjw-s-labs.github.io/helm-charts/) library chart. It renders the StatefulSet, the three volumes, the `mise.toml` ConfigMap, and the ownership model described above. You never write `app-template` values: the keys are nilchela's own (`image.tag`, `mise.tools.<name>`, `storage.tools.size`), and a key the chart does not recognise fails the render rather than being silently ignored.

```bash
git clone https://github.com/infiniteprimates/nilchela.git
cd nilchela

helm dependency build charts/nilchela
helm install nilchela charts/nilchela --namespace nilchela --create-namespace
```

The chart installs **no toolchains** — nothing is pinned until you say so. Pin them, then roll:

```bash
helm upgrade nilchela charts/nilchela \
  --set mise.tools.go=1.27.1 --set mise.tools.node=22.11.0
```

Use the release name `nilchela` and you get StatefulSet `nilchela` with PVCs `nilchela-tools`, `nilchela-cache`, and `nilchela-data`. Requires Kubernetes `>= 1.31` and Helm 3.x.

Full values reference, naming rules, and the reasoning behind the no-`fsGroup` ownership model: [`charts/nilchela/README.md`](charts/nilchela/README.md). Your cluster's specifics — namespace, storage classes, resources — stay in your own values file or infra repo; the chart only wants values.

> The chart is published to GHCR as an OCI artifact, so a clone is not needed to consume it: `helm install nilchela oci://ghcr.io/infiniteprimates/charts/nilchela --version <version>`. The clone above is the path for working on the chart itself — pin to a commit or tag if you're wiring that into a GitOps repo.

### Docker

Build it:

```bash
docker build -f docker/basic/Dockerfile -t nilchela:dev .
```

Emulate the pod locally before you put it in a cluster — the pod's ownership model is the part that fails quietly:

```bash
docker volume create zc-tools
docker volume create zc-cache
# ...see docs/docker.md for the full three-volume emulation
```

Full detail — build args, the local pod emulation, the storage model, and how `mise.toml` splits across the image and the ConfigMap: **[docs/docker.md](docs/docker.md)**.

---

## Configuration

`mise.toml` is the single source of truth: `[tools]` pins exact versions, `[env]` carries toolchain runtime variables. Both live in the ConfigMap the chart mounts at `/config/mise.toml`, which keeps the image decoupled from the toolchain set — add a tool there and no image change is needed.

Start from [`mise.toml.example`](mise.toml.example), and read [`docs/docker.md` → Configuration](docs/docker.md#configuration) for why `mise`'s own bootstrap variables live in the Dockerfile instead.

> Bump a tool by editing `mise.toml` and rolling the pod. The image does not rebuild, and only the delta downloads on next start.

---

## Publishing

Two images and a chart ship from this repo, and they release on different triggers.

**The basic image** goes to **GitHub Container Registry** (`ghcr.io/infiniteprimates/nilchela`) **on `v*` git tags only**, multi-arch, as `<semver>` / `<major>.<minor>` / `sha-<commit>` / `latest`. `latest` is a moving pointer to the newest release — fine for a test instance or a "what's the latest?" lookup, never for a deployment that should not change under it (pin `<semver>` or a digest). Pull requests build but never push. Push a `v*` tag to publish; pushing to `main` publishes no image.

**Both images** carry the same publish guarantees: a fixable-only Trivy gate (CRITICAL/HIGH, unfixed findings do not block) runs on the pushed digest before any tag is applied; the image carries an SBOM and SLSA provenance attestation; and the published index digest is signed keyless with cosign. Verify the basic image:

```bash
cosign verify ghcr.io/infiniteprimates/nilchela:<version> \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/infiniteprimates/nilchela/\.github/workflows/nilchela-container-build-publish\.yaml@refs/tags/'
```

**The enhanced image** (`ghcr.io/infiniteprimates/nilchela-enhanced`) releases on the same `v*` git-tag flow and the same tag set — one `v*` tag publishes both images together, so a tag always names both variants. The upstream ZeroClaw version is not in the tag: `zeroclaw --version` inside the image names it (with the pinned commit). See [`docs/docker.md` → Publish the enhanced image](docs/docker.md#publish-the-enhanced-image).

**The chart** goes to the same registry as an OCI artifact (`ghcr.io/infiniteprimates/charts/nilchela`) **on every push to `main`**, by [`.github/workflows/nilchela-chart-publish.yaml`](.github/workflows/nilchela-chart-publish.yaml). The event is not the trigger — the version is: the workflow reads `version:` from `charts/nilchela/Chart.yaml`, probes the registry, and publishes only if that version is absent. So a chart release is a version bump, a merge that does not bump it is a no-op, and a published version is immutable. Each publish creates the annotated tag `chart-v<version>` on the merge commit it came from, and signs the published OCI manifest digest keyless with cosign — the same Fulcio/Rekor flow the images use, verified in the same run:

```bash
cosign verify ghcr.io/infiniteprimates/charts/nilchela:<version> \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/infiniteprimates/nilchela/\.github/workflows/nilchela-chart-publish\.yaml@refs/heads/main$'
```

Helm itself does not verify that signature; `cosign verify` (or an OCI client
that checks cosign signatures, such as Flux's `OCIRepository` `verify`) does.

GHCR creates either package on first push and defaults it to **private** — set its visibility to public in the package settings, or nobody outside the org can pull it.

Registry details and how to point the image workflow at a different registry: [`docs/docker.md` → Publishing](docs/docker.md#publishing).

---

## Testing

QA is done against a locally built image before any deploy: build with `docker build -f docker/basic/Dockerfile -t nilchela:dev .`, then run the local-emulation `docker run` sequence above (config staging, cache ownership, init/tool install, main container). Verify the end-state, not the steps: the running container must land on the unprivileged `65534` uid and resolve its installed tools through the `mise` shims.

---

## License

nilchela is dual-licensed under **MIT OR Apache-2.0** — use either, at your option:

- [`LICENSE-MIT`](LICENSE-MIT)
- [`LICENSE-APACHE`](LICENSE-APACHE)

This project layers on the [ZeroClaw](https://github.com/zeroclaw-labs/zeroclaw) base image (MIT OR Apache-2.0) — and builds ZeroClaw from source for the enhanced variant — plus [mise](https://github.com/jdx/mise) (MIT). Published images **redistribute** ZeroClaw, so [`NOTICE`](NOTICE) reproduces the upstream notice in full and lists every third-party component. The logo file (`docs/assets/nilchela-logo.svg`) carries that same license; the nilchela name and logo **as brand identifiers** are governed separately — see [`TRADEMARK.md`](TRADEMARK.md).

One file is not under that license: [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) is adapted from the Contributor Covenant and remains under CC BY-SA 4.0.

Everything here is provided **as is**, without warranty or condition of any kind; the licenses carry the operative terms, including the warranty disclaimer and the liability limitation.

---

## Contributing

PRs welcome. Keep the two design invariants intact:

1. **Thin image** — no toolchains baked in; they install at runtime via `mise`.
2. **Non-root** — always return to `USER 65534` after any root-only install steps.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full guide. The code of conduct is in [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and the security policy in [SECURITY.md](SECURITY.md).

The key design decisions (the `[tools]` vs `[env]` split, storage tiers, the no-`fsGroup` ownership model) are explained inline in [`docker/basic/Dockerfile`](docker/basic/Dockerfile), [`docs/docker.md`](docs/docker.md), and the chart's own README.
