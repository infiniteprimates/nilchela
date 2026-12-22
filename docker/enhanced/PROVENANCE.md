# PROVENANCE — nilchela-enhanced

The enhanced image is built from upstream `zeroclaw-labs/zeroclaw`'s own
`Dockerfile.debian` at a pinned commit, plus `enhanced.patch`. The pin's
values — repository, version tag, commit sha — live in one machine-readable
place, [`pin.json`](pin.json), which the build workflow reads. Do not repeat
them here.

## Why the commit sha is the pin

A git tag is a movable label. A commit sha is the content address of the whole
source tree the build compiles — `Dockerfile.debian` included: change any byte
of that file and the commit sha changes with it. So no copy of the Dockerfile
is committed here and no separate checksum is kept; the build context is the
upstream source tree at the pinned commit (`COPY . .` needs the whole repo),
and the file arrives with the tree.

The tag travels alongside the commit because it is the release name a human
reads; a bump moves both.

The pin lives in a repo file, never in a workflow: workflow files are
human-only changes, and a bump must be able to update the pin through a PR.

## How it is enforced

The implementation is the enhanced-image build workflow, the `Enhanced Pin` PR
check, and `rebase.py`; this outline exists so the intent is readable without
reading them:

1. Read `pin.json`.
2. Resolve the version tag to a commit; assert it equals the pinned commit — a
   moved tag fails loudly.
3. Check out the upstream source tree at the pinned commit, depth 1 — the tree
   at the pin, not history.
4. Assert the checked-out commit equals the pin.
5. Apply `enhanced.patch` to `Dockerfile.debian`, then build.

The daily upstream watcher (`nilchela-upstream-watch.yaml`) runs the same
assertion's bump mode — `rebase.py <new-tag>` — when upstream publishes a
release newer than the pin, and opens an issue for that release (one per tag;
only an issue the watcher itself filed, open or closed, suppresses a repeat).
The issue carries the pinned vs new commit, whether
`enhanced.patch` applies cleanly or the rejected hunk on conflict, and the
upstream `Dockerfile.debian` diff. It never pushes a branch or opens a PR; the
bump PR is made from the issue under normal review. A conflict is reported
with the rejected hunk shown — never silently skipped.

## The runtime stage is ours

`enhanced.patch` appends a `binaries` stage to upstream's Dockerfile: it
stages the build outputs — `zeroclaw`, `zerocode`, `web/dist`, `zeroclaw-data`
— under `/out`, without recompiling. Upstream's `runtime` stage is not built.

The build is two steps:

1. upstream's tree at the pin, patch applied, target `binaries`, per
   architecture: `docker build --target binaries -t zc-bin:<arch> .`
2. this repo's `docker/enhanced/Dockerfile`, with the `binaries` stage image
   passed in: `docker build --build-arg BIN=zc-bin:<arch> -f
   docker/enhanced/Dockerfile .` — it starts from `ZEROCLAW_BASE_RUNTIME`
   (Debian trixie slim, the floating tag by default) and adds the nilchela
   layer: apt tooling, mise, the `mise exec` entrypoint.

A runtime-only change (apt package, mise version) re-runs only step 2 — no
Rust is rebuilt.

## The runtime base

The runtime base is `debian:trixie-slim` and is not digest-pinned here. The
build-publish workflow resolves the current OCI index digest once per run
(`docker buildx imagetools inspect debian:trixie-slim`) and passes
`ZEROCLAW_BASE_RUNTIME=debian:trixie-slim@sha256:…` to both architecture legs,
so one run builds both on the same base even if Debian publishes mid-run. The
digest actually used is recorded on the image: `org.opencontainers.image.base.name`
carries the digest-pinned reference, and `org.opencontainers.image.base.digest`
the digest. A local build uses the Dockerfile default (the tag) and takes
whichever trixie-slim is current then.

## Cargo features

Over upstream's official feature set the image adds three:

| added feature | why |
|---|---|
| `sandbox-landlock` | primary driver — the only sandbox usable in-container |
| `observability-otel` | metrics/traces export; nilchela runs a collector |
| `webauthn` | hardware-token second factor for dashboard sign-in |

`provider-github` and `provider-gitea` are not listed: `channel-git` already
enables both, so the official image compiles them today. The exact
`ZEROCLAW_CARGO_FLAGS` string is the patched ARG default in `enhanced.patch` —
not repeated here.
