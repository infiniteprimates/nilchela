# PROVENANCE — nilchela-enhanced

The enhanced image is built from upstream `zeroclaw-labs/zeroclaw`'s own
`Dockerfile.debian` at a pinned commit, plus `enhanced.patch`. This file
records that pin.

## Upstream pin

| field | value |
|---|---|
| repository | `zeroclaw-labs/zeroclaw` (public; MIT / Apache-2.0) |
| version tag | `v0.9.1` |
| commit sha | `3dfe4a2932fcca1ba14b29137ecfdab5639ba048` |

**The commit sha is the pin.** A tag is a movable label; a git commit is the
content address of the source tree the build compiles, `Dockerfile.debian`
included. Change any byte of that file and the commit sha changes with it — so
no separate checksum of the Dockerfile is recorded, and no copy of it is
committed here: the build context is the upstream source tree at the pinned
commit (`COPY . .` needs the whole repo), so the file arrives with the tree.

The pin lives in this repo file, not in a workflow: workflow files are
human-only changes, and a version bump must be able to update the pin in a PR.

## Fetch procedure

Fetch the upstream source at the pinned commit; that tree is the build context.
Depth 1 is enough — the build needs the tree at the pin, not upstream's history.

```sh
# 1. the tag must still resolve to the pinned commit
test "$(git ls-remote https://github.com/zeroclaw-labs/zeroclaw \
    refs/tags/v0.9.1 | cut -f1)" = \
  "3dfe4a2932fcca1ba14b29137ecfdab5639ba048"

# 2. fetch a depth-1 tree at the pinned commit
git init src
git -C src fetch --depth 1 https://github.com/zeroclaw-labs/zeroclaw \
  3dfe4a2932fcca1ba14b29137ecfdab5639ba048
git -C src checkout --detach FETCH_HEAD

# 3. the checked-out tree must be the pinned commit
test "$(git -C src rev-parse HEAD)" = \
  "3dfe4a2932fcca1ba14b29137ecfdab5639ba048"
```

A tag that resolves to a different commit fails at step 1; a fetch that does
not yield the pinned commit fails at step 3. `enhanced.patch` is then applied
to `src/Dockerfile.debian` before the build (see `docker/enhanced/`).
