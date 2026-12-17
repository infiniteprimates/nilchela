#!/usr/bin/env bash
# build-local.sh — build the enhanced image on this machine. Never pushes.
#
# Mirrors the steps of .github/workflows/nilchela-enhanced-build-publish.yaml:
#   1. assert the pin and that enhanced.patch applies  (rebase.py --check)
#   2. fetch upstream at the pinned tag, verify the commit, apply the patch
#   3. build upstream's `binaries` stage                -> BIN_TAG
#   4. build the nilchela runtime image                 -> TAG
#   5. assert `zeroclaw --version` names the pinned commit
#
# The workflow publishes to ghcr; this only tags the local Docker daemon.
#
# Usage:
#   docker/enhanced/build-local.sh                  full build (Rust compile, slow)
#   docker/enhanced/build-local.sh --runtime-only   reuse BIN_TAG, rebuild runtime only
#   docker/enhanced/build-local.sh --tag REF        final image ref (default nilchela-enhanced:dev)
#   docker/enhanced/build-local.sh --bin-tag REF    binaries-stage image ref (default zc-bin:local)
#   docker/enhanced/build-local.sh --platform P     e.g. linux/arm64 (default: host)
#
# Requires: bash, git, docker (BuildKit), python3.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HERE="$ROOT/docker/enhanced"

TAG="nilchela-enhanced:dev"
BIN_TAG="zc-bin:local"
RUNTIME_ONLY=0
PLATFORM=""

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --runtime-only) RUNTIME_ONLY=1 ;;
    --tag) TAG="${2:?--tag needs a value}"; shift ;;
    --bin-tag) BIN_TAG="${2:?--bin-tag needs a value}"; shift ;;
    --platform) PLATFORM="${2:?--platform needs a value}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "build-local.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

pin_field() {
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$HERE/pin.json" "$1"
}
PIN_REPO="$(pin_field repo)"
PIN_TAG="$(pin_field tag)"
PIN_SHA="$(pin_field commit)"

d_build() {
  if [ -n "$PLATFORM" ]; then
    docker build --platform "$PLATFORM" "$@"
  else
    docker build "$@"
  fi
}

echo "==> Checking the pin and the patch"
python3 "$HERE/rebase.py" --check

if [ "$RUNTIME_ONLY" -eq 1 ]; then
  if ! docker image inspect "$BIN_TAG" >/dev/null 2>&1; then
    echo "build-local.sh: --runtime-only: $BIN_TAG does not exist yet — run without --runtime-only first" >&2
    exit 1
  fi
  echo "==> Reusing $BIN_TAG (--runtime-only)"
else
  SRC="$(mktemp -d "${TMPDIR:-/tmp}/nilchela-enhanced-src.XXXXXX")"
  trap 'rm -rf "$SRC"' EXIT

  echo "==> Fetching $PIN_REPO $PIN_TAG"
  git -C "$SRC" init -q
  git -C "$SRC" fetch -q --depth 1 "https://github.com/$PIN_REPO.git" "refs/tags/$PIN_TAG"
  git -C "$SRC" checkout -q FETCH_HEAD

  GOT_SHA="$(git -C "$SRC" rev-parse HEAD)"
  if [ "$GOT_SHA" != "$PIN_SHA" ]; then
    echo "build-local.sh: tag $PIN_TAG resolved to $GOT_SHA, pin.json says $PIN_SHA" >&2
    exit 1
  fi

  echo "==> Applying enhanced.patch"
  git -C "$SRC" apply "$HERE/enhanced.patch"

  echo "==> Building the binaries stage -> $BIN_TAG (compiles Rust; tens of minutes)"
  d_build \
    --target binaries \
    --build-arg ZEROCLAW_BUILD_ID="$PIN_SHA" \
    -t "$BIN_TAG" \
    -f "$SRC/Dockerfile.debian" \
    "$SRC"
fi

echo "==> Building the runtime image -> $TAG"
d_build \
  --build-arg BIN="$BIN_TAG" \
  -f "$HERE/Dockerfile" \
  -t "$TAG" \
  "$ROOT"

echo "==> Asserting zeroclaw --version names the pinned commit"
VERSION="$(docker run --rm --entrypoint /usr/local/bin/zeroclaw "$TAG" --version)"
echo "zeroclaw --version: $VERSION"
case "$VERSION" in
  *"(unknown)"*)
    echo "build-local.sh: zeroclaw --version reports an unknown build id" >&2
    exit 1 ;;
  *"$PIN_SHA"*) ;;
  *)
    echo "build-local.sh: zeroclaw --version does not name the pinned commit $PIN_SHA" >&2
    exit 1 ;;
esac

echo
echo "Built $TAG (local only; nothing was pushed)."
printf '  image: %s\n' "$(docker image inspect --format '{{.Id}}' "$TAG")"
printf '  size:  %s bytes\n' "$(docker image inspect --format '{{.Size}}' "$TAG")"
printf '  pin:   %s %s\n' "$PIN_TAG" "$PIN_SHA"
