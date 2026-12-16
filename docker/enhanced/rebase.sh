#!/usr/bin/env bash
# rebase.sh — bump the upstream pin and prove enhanced.patch still applies.
#
#   docker/enhanced/rebase.sh <new-tag>
#
# Resolves <new-tag> in the upstream repo to its commit sha, fetches
# Dockerfile.debian at that commit (one file, addressed by sha — not a tree
# clone), prints the upstream diff (old pin -> new), and test-applies
# enhanced.patch:
#
#   clean apply  -> pin.json is updated (tag + commit), exit 0
#   conflict     -> the rejected hunk(s) are printed, pin.json is untouched,
#                   exit 1
#
# Re-running with the pinned tag is a no-op — unless upstream moved the tag
# to a different commit, which fails loudly. The patch is never regenerated
# and no hunk is ever dropped.
#
# Requires git, diff and python3 (stdlib only).
set -euo pipefail

say() { printf 'rebase.sh: %s\n' "$*"; }
die() { printf 'rebase.sh: error: %s\n' "$*" >&2; exit 1; }

if [ "$#" -ne 1 ]; then
  die "usage: docker/enhanced/rebase.sh <new-tag>"
fi
new_tag="$1"
[ -n "$new_tag" ] || die "empty tag"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
pin_file="$here/pin.json"
patch_file="$here/enhanced.patch"
upstream_file="Dockerfile.debian"

[ -f "$pin_file" ] || die "missing $pin_file"
[ -f "$patch_file" ] || die "missing $patch_file"

pin_field() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$pin_file" "$1"
}

repo="$(pin_field repo)"
old_tag="$(pin_field tag)"
old_commit="$(pin_field commit)"

# Test hooks: point the lookups at a local fixture instead of GitHub.
git_url="${NILCHELA_REBASE_GIT_URL:-https://github.com/$repo.git}"
raw_base="${NILCHELA_REBASE_RAW_BASE:-https://raw.githubusercontent.com/$repo}"

# Resolve the tag. An annotated tag peels to refs/tags/<tag>^{}; a lightweight
# tag has only refs/tags/<tag>. Prefer the peeled sha when present.
tags="$(git ls-remote --tags "$git_url")" || die "cannot list tags from $git_url"

tag_commit=""
while read -r sha ref; do
  case "$ref" in
    "refs/tags/${new_tag}^{}") tag_commit="$sha" ;;
    "refs/tags/${new_tag}") [ -n "$tag_commit" ] || tag_commit="$sha" ;;
  esac
done <<< "$tags"
[ -n "$tag_commit" ] || die "tag $new_tag not found in $repo"

if [ "$new_tag" = "$old_tag" ] && [ "$tag_commit" != "$old_commit" ]; then
  die "upstream moved tag $new_tag: resolves to $tag_commit, pin.json records $old_commit"
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/old" "$tmp/new" "$tmp/apply"

fetch() { # fetch <commit> <dest>
  python3 - "$raw_base" "$1" "$upstream_file" "$2" <<'PY'
import sys
import urllib.request

base, commit, name, dest = sys.argv[1:5]
url = f"{base}/{commit}/{name}"
try:
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = resp.read()
except Exception as exc:
    sys.exit(f"fetch {url}: {exc}")
with open(dest, "wb") as fh:
    fh.write(data)
PY
}

fetch "$old_commit" "$tmp/old/$upstream_file" || die "failed to fetch $upstream_file at $old_commit ($old_tag)"
fetch "$tag_commit" "$tmp/new/$upstream_file" || die "failed to fetch $upstream_file at $tag_commit ($new_tag)"

if cmp -s "$tmp/old/$upstream_file" "$tmp/new/$upstream_file"; then
  say "upstream $upstream_file unchanged: $old_tag ($old_commit) -> $new_tag ($tag_commit)"
else
  printf '\n=== upstream %s diff: %s (%s) -> %s (%s) ===\n' \
    "$upstream_file" "$old_tag" "$old_commit" "$new_tag" "$tag_commit"
  if diff -u --label "a/$upstream_file" --label "b/$upstream_file" \
      "$tmp/old/$upstream_file" "$tmp/new/$upstream_file"; then
    :
  else
    rc=$?
    [ "$rc" -eq 1 ] || die "diff failed with exit $rc"
  fi
  printf '=== end of upstream %s diff ===\n\n' "$upstream_file"
fi

cp "$tmp/new/$upstream_file" "$tmp/apply/$upstream_file"
cp "$patch_file" "$tmp/apply/enhanced.patch"

apply_log="$tmp/apply.log"
if ( cd "$tmp/apply" && git apply --reject enhanced.patch ) >"$apply_log" 2>&1; then
  say "enhanced.patch applies cleanly to $upstream_file at $new_tag ($tag_commit)"
else
  cat "$apply_log" >&2
  found=0
  for rej in "$tmp/apply"/*.rej; do
    [ -e "$rej" ] || continue
    found=1
    printf '\n=== rejected hunk(s) from enhanced.patch: %s ===\n' "$(basename "$rej")" >&2
    cat "$rej" >&2
  done
  [ "$found" -eq 1 ] || printf '\n(no .rej written: git apply failed before rejecting hunks)\n' >&2
  die "enhanced.patch does not apply cleanly to $upstream_file at $new_tag ($tag_commit); pin.json unchanged"
fi

if [ "$new_tag" = "$old_tag" ] && [ "$tag_commit" = "$old_commit" ]; then
  say "already pinned at $old_tag ($old_commit) — pin.json unchanged"
  exit 0
fi

python3 - "$pin_file" "$new_tag" "$tag_commit" <<'PY'
import json
import sys

path, tag, commit = sys.argv[1:4]
with open(path) as fh:
    pin = json.load(fh)
pin["tag"] = tag
pin["commit"] = commit
with open(path, "w") as fh:
    json.dump(pin, fh, indent=2)
    fh.write("\n")
PY

say "pin.json updated: $old_tag ($old_commit) -> $new_tag ($tag_commit)"
say "next: review the upstream diff above and open the bump PR with it in the body"
