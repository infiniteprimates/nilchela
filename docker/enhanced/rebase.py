#!/usr/bin/env python3
"""rebase.py — bump the upstream Dockerfile.debian pin, or verify it.

    docker/enhanced/rebase.py <new-tag>   bump pin.json to <new-tag>
    docker/enhanced/rebase.py --check     verify pin.json and enhanced.patch

Bump mode resolves <new-tag> in the upstream repo to its commit sha, fetches
Dockerfile.debian at that commit (one file, addressed by sha — not a tree
clone), prints the upstream diff (old pin -> new), and test-applies
enhanced.patch:

  clean apply  -> pin.json is updated (tag + commit), exit 0
  conflict     -> the rejected hunk(s) are printed, pin.json is untouched, exit 1

Check mode is the same assertion without the write — it is what the "Enhanced
Pin" PR workflow runs: pin.json's tag must resolve to pin.json's commit, and
enhanced.patch must apply cleanly to Dockerfile.debian at that commit.

Re-running with the pinned tag is a no-op — unless upstream moved the tag to a
different commit, which fails loudly. The patch is never regenerated and no hunk
is ever dropped.

Requires git and Python 3 (stdlib only).
"""
import difflib
import json
import os
import socket
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIN_FILE = HERE / "pin.json"
PATCH_FILE = HERE / "enhanced.patch"
UPSTREAM_FILE = "Dockerfile.debian"


class RebaseError(Exception):
    pass


def say(msg):
    print(f"rebase.py: {msg}")


def sources(pin):
    """URLs to read from; the env hooks point the lookups at a local fixture."""
    git_url = os.environ.get("NILCHELA_REBASE_GIT_URL") or \
        f"https://github.com/{pin['repo']}.git"
    raw_base = os.environ.get("NILCHELA_REBASE_RAW_BASE") or \
        f"https://raw.githubusercontent.com/{pin['repo']}"
    return git_url, raw_base


def load_pin():
    try:
        pin = json.loads(PIN_FILE.read_text())
    except FileNotFoundError:
        raise RebaseError(f"missing {PIN_FILE}")
    except json.JSONDecodeError as exc:
        raise RebaseError(f"{PIN_FILE} is not valid JSON: {exc}")
    missing = [key for key in ("repo", "tag", "commit") if not pin.get(key)]
    if missing:
        raise RebaseError(f"{PIN_FILE} lacks {', '.join(missing)}")
    return pin


def resolve_tag(git_url, tag):
    """Return the commit sha <tag> points at; an annotated tag is peeled."""
    proc = subprocess.run(["git", "ls-remote", "--tags", git_url],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RebaseError(f"cannot list tags from {git_url}: {proc.stderr.strip()}")
    peeled = plain = None
    for line in proc.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == f"refs/tags/{tag}^{{}}":
            peeled = sha
        elif ref == f"refs/tags/{tag}":
            plain = sha
    return peeled or plain


def fetch_upstream(raw_base, commit):
    """Dockerfile.debian at <commit> — one file addressed by sha."""
    url = f"{raw_base}/{commit}/{UPSTREAM_FILE}"
    # urllib has no Happy Eyeballs: it connects to addrinfo results in order,
    # so a host that publishes AAAA records but has no working IPv6 route
    # stalls the first connect until the timeout (curl, which git uses, falls
    # back to IPv4 in ~200ms). Sort IPv4 first so the fetch succeeds there.
    original_getaddrinfo = socket.getaddrinfo

    def ipv4_first(*args, **kwargs):
        return sorted(original_getaddrinfo(*args, **kwargs),
                      key=lambda info: info[0] == socket.AF_INET6)

    socket.getaddrinfo = ipv4_first
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            return resp.read()
    except Exception as exc:  # urllib raises several unrelated types
        raise RebaseError(f"failed to fetch {url}: {exc}")
    finally:
        socket.getaddrinfo = original_getaddrinfo


def unified_diff(old, new):
    return "".join(difflib.unified_diff(
        old.decode("utf-8").splitlines(keepends=True),
        new.decode("utf-8").splitlines(keepends=True),
        fromfile=f"a/{UPSTREAM_FILE}",
        tofile=f"b/{UPSTREAM_FILE}",
    ))


def test_apply(dockerfile):
    """git apply --reject enhanced.patch against dockerfile in a temp dir.

    Returns (ok, git_output, rejected_hunks). Nothing outside the temp dir is
    touched.
    """
    try:
        patch = PATCH_FILE.read_bytes()
    except FileNotFoundError:
        raise RebaseError(f"missing {PATCH_FILE}")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / UPSTREAM_FILE).write_bytes(dockerfile)
        (tmp / "enhanced.patch").write_bytes(patch)
        proc = subprocess.run(
            ["git", "apply", "--reject", "enhanced.patch"],
            cwd=tmp, capture_output=True, text=True,
        )
        rejected = "".join(
            f"\n=== rejected hunk(s) from enhanced.patch: {rej.name} ===\n"
            f"{rej.read_text()}"
            for rej in sorted(tmp.glob("*.rej"))
        )
        output = (proc.stdout + proc.stderr).strip()
        return proc.returncode == 0, output, rejected


def check():
    """The PR gate: the pin and the patch are consistent with upstream."""
    pin = load_pin()
    git_url, raw_base = sources(pin)
    tag, commit = pin["tag"], pin["commit"]

    say(f"pin.json: {pin['repo']} {tag} ({commit})")
    resolved = resolve_tag(git_url, tag)
    if resolved is None:
        raise RebaseError(f"tag {tag} not found in {pin['repo']}")
    if resolved != commit:
        raise RebaseError(
            f"upstream moved tag {tag}: resolves to {resolved}, "
            f"pin.json records {commit}"
        )
    say(f"tag {tag} resolves to {resolved} — matches pin.json")

    dockerfile = fetch_upstream(raw_base, commit)
    say(f"fetched {UPSTREAM_FILE} at {commit} ({len(dockerfile)} bytes)")

    ok, output, rejected = test_apply(dockerfile)
    if not ok:
        if output:
            print(output, file=sys.stderr)
        if rejected:
            print(rejected, file=sys.stderr)
        else:
            print("\n(no .rej written: git apply failed before rejecting hunks)",
                  file=sys.stderr)
        raise RebaseError(
            f"enhanced.patch does not apply cleanly to {UPSTREAM_FILE} "
            f"at {tag} ({commit})"
        )
    say(f"enhanced.patch applies cleanly to {UPSTREAM_FILE} at {tag} ({commit})")
    return 0


def bump(new_tag):
    """Move the pin to <new-tag>, if the patch still applies."""
    pin = load_pin()
    git_url, raw_base = sources(pin)
    old_tag, old_commit = pin["tag"], pin["commit"]

    tag_commit = resolve_tag(git_url, new_tag)
    if tag_commit is None:
        raise RebaseError(f"tag {new_tag} not found in {pin['repo']}")
    if new_tag == old_tag and tag_commit != old_commit:
        raise RebaseError(
            f"upstream moved tag {new_tag}: resolves to {tag_commit}, "
            f"pin.json records {old_commit}"
        )

    old = fetch_upstream(raw_base, old_commit)
    new = fetch_upstream(raw_base, tag_commit)

    if old == new:
        say(f"upstream {UPSTREAM_FILE} unchanged: "
            f"{old_tag} ({old_commit}) -> {new_tag} ({tag_commit})")
    else:
        print(f"\n=== upstream {UPSTREAM_FILE} diff: "
              f"{old_tag} ({old_commit}) -> {new_tag} ({tag_commit}) ===")
        print(unified_diff(old, new), end="")
        print(f"=== end of upstream {UPSTREAM_FILE} diff ===\n")

    ok, output, rejected = test_apply(new)
    if not ok:
        if output:
            print(output, file=sys.stderr)
        if rejected:
            print(rejected, file=sys.stderr)
        else:
            print("\n(no .rej written: git apply failed before rejecting hunks)",
                  file=sys.stderr)
        raise RebaseError(
            f"enhanced.patch does not apply cleanly to {UPSTREAM_FILE} "
            f"at {new_tag} ({tag_commit}); pin.json unchanged"
        )
    say(f"enhanced.patch applies cleanly to {UPSTREAM_FILE} "
        f"at {new_tag} ({tag_commit})")

    if new_tag == old_tag and tag_commit == old_commit:
        say(f"already pinned at {old_tag} ({old_commit}) — pin.json unchanged")
        return 0

    pin["tag"] = new_tag
    pin["commit"] = tag_commit
    PIN_FILE.write_text(json.dumps(pin, indent=2) + "\n")
    say(f"pin.json updated: {old_tag} ({old_commit}) -> {new_tag} ({tag_commit})")
    say("next: review the upstream diff above and open the bump PR with it in the body")
    return 0


def main(argv):
    if len(argv) == 1 and argv[0] == "--check":
        return check()
    if len(argv) == 1 and argv[0] and not argv[0].startswith("-"):
        return bump(argv[0])
    raise RebaseError("usage: docker/enhanced/rebase.py <new-tag> | --check")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RebaseError as exc:
        sys.exit(f"rebase.py: error: {exc}")
