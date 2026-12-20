#!/usr/bin/env python3
"""build_local.py — build the enhanced image on this machine. Never pushes.

Mirrors the steps of
.github/workflows/nilchela-container-build-publish.yaml (the enhanced-build
leg):
  1. assert the pin and that enhanced.patch applies  (rebase.py --check)
  2. fetch upstream at the pinned tag, verify the commit, apply the patch
  3. build upstream's `binaries` stage into a local OCI layout
  4. build the nilchela runtime image from that layout as a named build
     context (`--build-context bin=oci-layout://...`, `--build-arg BIN=bin`)
  5. assert `zeroclaw --version` names the pinned commit

The binaries stage crosses the two buildx invocations the way CI carries it —
a local OCI layout named context, not a tagged image — so a local run
exercises the workflow's handoff rather than a lookalike.

The workflow publishes to ghcr; this only loads the final image into the
local Docker daemon.

Usage:
  python3 docker/enhanced/build_local.py                  full build (Rust compile, slow)
  python3 docker/enhanced/build_local.py --runtime-only   reuse the OCI layout, rebuild runtime only
  python3 docker/enhanced/build_local.py --tag REF        final image ref (default nilchela-enhanced:dev)
  python3 docker/enhanced/build_local.py --oci-dir DIR    binaries OCI layout (default .cache/zc-bin-oci)
  python3 docker/enhanced/build_local.py --platform P     e.g. linux/arm64 (default: host)

Requires: python3 (stdlib only), git, docker with buildx, and a buildx
builder that is not the `docker` driver — the docker driver cannot export
OCI layouts or take an `oci-layout://` named build context. A
docker-container builder (what CI's docker/setup-buildx-action creates):
  docker buildx create --name nilchela --driver docker-container --use --bootstrap
"""
import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from rebase import RebaseError, load_pin, sources

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PATCH_FILE = HERE / "enhanced.patch"
DEFAULT_TAG = "nilchela-enhanced:dev"
DEFAULT_OCI_DIR = ROOT / ".cache" / "zc-bin-oci"


class BuildError(Exception):
    pass


def run(cmd, cwd=None):
    """Echo and run a command; exit with its status if it fails."""
    print("+ " + " ".join(shlex.quote(str(part)) for part in cmd), flush=True)
    proc = subprocess.run([str(part) for part in cmd], cwd=cwd)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def capture(cmd, cwd=None):
    """Run a command and return its stdout; raise BuildError on failure."""
    proc = subprocess.run([str(part) for part in cmd], cwd=cwd,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise BuildError(f"{' '.join(str(part) for part in cmd)}: "
                         f"{proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def is_oci_layout(path):
    return (path / "oci-layout").is_file() and (path / "index.json").is_file()


def check_builder_driver():
    """Fail early on a builder the OCI handoff cannot work on.

    The `docker` driver (the Docker CE default when no builder has been
    created) rejects `--output type=oci` and cannot host an
    `oci-layout://` named build context. CI gets a docker-container
    builder from docker/setup-buildx-action.
    """
    try:
        info = capture(["docker", "buildx", "inspect"])
    except BuildError as exc:
        raise BuildError(
            f"docker buildx is not usable ({exc}) — requires Docker with "
            "buildx and a docker-container builder"
        ) from None
    for line in info.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "Driver" and value.strip() == "docker":
            raise BuildError(
                "the active buildx builder uses the docker driver, which "
                "cannot export an OCI layout or take an oci-layout:// named "
                "build context.\n"
                "Create a container builder once:\n"
                "  docker buildx create --name nilchela --driver "
                "docker-container --use --bootstrap\n"
                "(or select one for this run: "
                "BUILDX_BUILDER=<name> python3 docker/enhanced/build_local.py)"
            )


def fetch_and_patch(pin, src):
    git_url, _ = sources(pin)
    tag, commit = pin["tag"], pin["commit"]

    print(f"==> Fetching {pin['repo']} {tag}", flush=True)
    run(["git", "init", "-q"], cwd=src)
    run(["git", "fetch", "-q", "--depth", "1", git_url, f"refs/tags/{tag}"], cwd=src)
    run(["git", "checkout", "-q", "FETCH_HEAD"], cwd=src)

    got = capture(["git", "rev-parse", "HEAD"], cwd=src).strip()
    if got != commit:
        raise BuildError(f"tag {tag} resolved to {got}, pin.json says {commit}")

    print("==> Applying enhanced.patch", flush=True)
    run(["git", "apply", str(PATCH_FILE)], cwd=src)


def build_binaries(pin, src, oci_dir, platform):
    if "," in str(oci_dir):
        raise BuildError("--oci-dir must not contain a comma "
                         "(buildx --output is comma-separated)")
    if oci_dir.exists() and not is_oci_layout(oci_dir):
        raise BuildError(f"{oci_dir} exists and is not an OCI layout — "
                         "refusing to overwrite it")
    oci_dir.parent.mkdir(parents=True, exist_ok=True)

    # Build into a sibling temp dir and swap only on success, so a failed
    # compile never leaves a half-written layout for --runtime-only to reuse.
    tmp = oci_dir.parent / f".{oci_dir.name}.tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)

    print(f"==> Building the binaries stage -> {oci_dir} "
          "(compiles Rust; tens of minutes)", flush=True)
    cmd = ["docker", "buildx", "build"]
    if platform:
        cmd += ["--platform", platform]
    cmd += [
        "--target", "binaries",
        "--build-arg", f"ZEROCLAW_BUILD_ID={pin['commit']}",
        "--output", f"type=oci,dest={tmp},tar=false",
        "-f", str(src / "Dockerfile.debian"),
        str(src),
    ]
    try:
        run(cmd)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    if oci_dir.exists():
        shutil.rmtree(oci_dir)
    tmp.rename(oci_dir)


def build_runtime(tag, oci_dir, platform):
    print(f"==> Building the runtime image -> {tag}", flush=True)
    cmd = ["docker", "buildx", "build"]
    if platform:
        cmd += ["--platform", platform]
    cmd += [
        "--build-context", f"bin=oci-layout://{oci_dir}",
        "--build-arg", "BIN=bin",
        "--load",
        "-t", tag,
        "-f", str(HERE / "Dockerfile"),
        str(ROOT),
    ]
    run(cmd)


def check_version(output, commit):
    """None if zeroclaw --version names <commit>, else the error message."""
    if "(unknown)" in output:
        return "zeroclaw --version reports an unknown build id"
    if commit not in output:
        return f"zeroclaw --version does not name the pinned commit {commit}"
    return None


def assert_version(tag, commit):
    print("==> Asserting zeroclaw --version names the pinned commit", flush=True)
    proc = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "/usr/local/bin/zeroclaw",
         tag, "--version"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        print(proc.stdout + proc.stderr, file=sys.stderr, end="")
        raise BuildError("could not run `zeroclaw --version` in the built image")
    version = proc.stdout.strip()
    print(f"zeroclaw --version: {version}")
    error = check_version(version, commit)
    if error:
        raise BuildError(error)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Build the nilchela-enhanced image locally. Never pushes.")
    parser.add_argument("--runtime-only", action="store_true",
                        help="reuse the existing binaries OCI layout; "
                             "rebuild the runtime layer only")
    parser.add_argument("--tag", default=DEFAULT_TAG,
                        help=f"final image ref (default: {DEFAULT_TAG})")
    parser.add_argument("--oci-dir", default=str(DEFAULT_OCI_DIR),
                        help="binaries-stage OCI layout directory "
                             f"(default: {DEFAULT_OCI_DIR})")
    parser.add_argument("--platform", default="",
                        help="build platform, e.g. linux/arm64 (default: host)")
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    check_builder_driver()
    pin = load_pin()

    print("==> Checking the pin and the patch", flush=True)
    check = subprocess.run([sys.executable, str(HERE / "rebase.py"), "--check"])
    if check.returncode != 0:
        return check.returncode

    oci_dir = Path(args.oci_dir).expanduser().resolve()

    if args.runtime_only:
        if not is_oci_layout(oci_dir):
            raise BuildError(
                f"--runtime-only: no binaries OCI layout at {oci_dir} — "
                "run without --runtime-only first"
            )
        print(f"==> Reusing the binaries layout at {oci_dir} (--runtime-only)",
              flush=True)
    else:
        with tempfile.TemporaryDirectory(prefix="nilchela-enhanced-src.") as src:
            fetch_and_patch(pin, Path(src))
            build_binaries(pin, Path(src), oci_dir, args.platform)

    build_runtime(args.tag, oci_dir, args.platform)
    assert_version(args.tag, pin["commit"])

    image_id = capture(["docker", "image", "inspect", "--format", "{{.Id}}",
                        args.tag]).strip()
    size = capture(["docker", "image", "inspect", "--format", "{{.Size}}",
                    args.tag]).strip()

    print()
    print(f"Built {args.tag} (local only; nothing was pushed).")
    print(f"  image: {image_id}")
    print(f"  size:  {size} bytes")
    print(f"  pin:   {pin['tag']} {pin['commit']}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (BuildError, RebaseError) as exc:
        sys.exit(f"build_local.py: error: {exc}")
