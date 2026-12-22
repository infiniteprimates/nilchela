#!/usr/bin/env python3
"""Open an update issue when upstream zeroclaw publishes a new release (S3.3).

The daily `Nilchela Upstream Watch` workflow runs this script. It:

  1. reads the pinned upstream release from `docker/enhanced/pin.json`,
  2. picks the newest published, non-prerelease upstream tag newer than the pin
     (or uses `--tag` for a manual/test run; a `--tag` older than the pin is
     rendered as a probe — "not an update" — not an update offer),
  3. stops if an issue the watcher itself filed exists for that release (open
     or closed; a stranger's issue with the same title does not count),
  4. runs `docker/enhanced/rebase.py <new-tag>` to test whether
     `docker/enhanced/enhanced.patch` still applies — clean, or the rejected
     hunk on conflict — and collects the upstream `Dockerfile.debian` diff,
  5. opens a GitHub issue for that release carrying the pinned vs new commit,
     the patch status (with the rejected hunk on conflict) and the upstream
     `Dockerfile.debian` diff.

This job never commits, pushes a branch, or opens a pull request: the issue is
the proposal, and a human (or a normal agent session) makes the bump PR from
it under the usual review. The workflow's GITHUB_TOKEN needs only
`contents: read` and `issues: write`, so no credential with push access is
stored or used.

Idempotent per release: a watcher-filed issue whose title names the tag — open
OR closed — makes the run a no-op, so each upstream release is reported at
most once; only an issue authored by the workflow's own token counts. The
workflow runs under a concurrency group, so two runs cannot race.

Requires Python 3 (stdlib only), git, and `gh` (GH_TOKEN with `issues: write`
and read access to the upstream releases API).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
TITLE_PREFIX = "Upstream ZeroClaw"
ISSUE_MARKER = "<!-- nilchela-upstream-watch: {tag} -->"

# The author of an issue the workflow's own GITHUB_TOKEN created — `gh` renders
# that bot's login as `app/github-actions`. Only such an issue counts as
# "already reported": nilchela is public, so anyone could otherwise pre-file an
# issue titled for a future tag and silence the watcher for that release.
# If the workflow's credential ever changes, this constant must follow.
WATCHER_AUTHOR = "app/github-actions"

# GitHub's issue body limit is 65536 characters; leave room for the surrounding
# text and truncate the two embedded blocks independently (the full text is in
# the workflow run log).
CONFLICT_LIMIT = 24000
DIFF_LIMIT = 28000


class WatchError(Exception):
    pass


def say(msg: str) -> None:
    print(f"upstream_watch: {msg}")


def summary_line(text: str) -> None:
    """Append one line to the workflow step summary when running in Actions."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"- {text}\n")


def run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def gh(*args: str) -> str:
    proc = run(["gh", *args])
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise WatchError(f"gh {' '.join(args[:2])} failed ({proc.returncode})")
    return proc.stdout


def semver_key(tag: str) -> tuple[int, int, int]:
    match = TAG_RE.match(tag)
    if not match:
        raise WatchError(f"not a vX.Y.Z tag: {tag}")
    return tuple(int(part) for part in match.groups())


def load_rebase(repo_root: Path):
    """Load the repo's own docker/enhanced/rebase.py (single source of truth)."""
    path = repo_root / "docker" / "enhanced" / "rebase.py"
    if not path.is_file():
        raise WatchError(f"missing {path}")
    spec = importlib.util.spec_from_file_location("nilchela_rebase", path)
    if spec is None or spec.loader is None:
        raise WatchError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def release_tags(repo: str) -> list[str]:
    """Published, non-prerelease vX.Y.Z tags from the upstream releases API."""
    out = gh(
        "api", f"repos/{repo}/releases", "--paginate",
        "--jq", '.[] | select(.draft|not) | select(.prerelease|not) | .tag_name',
    )
    return [line.strip() for line in out.splitlines() if TAG_RE.match(line.strip())]


def pick_target(pin_tag: str, repo: str, override: str) -> str | None:
    if override:
        if not TAG_RE.match(override):
            raise WatchError(
                f"--tag must look like vX.Y.Z (got {override!r})"
            )
        return override
    tags = release_tags(repo)
    newer = [tag for tag in tags if semver_key(tag) > semver_key(pin_tag)]
    if not newer:
        return None
    return max(newer, key=semver_key)


def issue_title(tag: str, conflict: bool, older: bool = False) -> str:
    # A manual `--tag` override may name a tag older than the pin (e.g. to
    # exercise the conflict path). That is a probe, not an update offer: the
    # title must not say "update available" when the tag is a downgrade.
    if older:
        title = f"{TITLE_PREFIX} {tag} manual probe (older than pin)"
    else:
        title = f"{TITLE_PREFIX} {tag} update available"
    if conflict:
        title += " — enhanced.patch conflict"
    return title


def tag_title_prefix(tag: str) -> str:
    # Trailing space so v0.9.2 never matches a v0.9.20 issue title.
    return f"{TITLE_PREFIX} {tag} "


def existing_issue(repo: str, tag: str) -> dict | None:
    """An issue (open OR closed) the watcher itself filed for this release.

    Narrowed server-side with the issues search (`author:` + `in:title`
    phrase) so the call does not list the whole tracker; the exact title and
    author checks below are what decide — the search index tokenises the
    title (`v0.9.2` is the tokens `v0 9 2`, so it does not match `v0.9.20`)
    and can lag a just-created issue by a few seconds. The author gate is
    what stops a stranger pre-filing an issue for a future tag.
    """
    out = gh(
        "issue", "list", "--repo", repo, "--state", "all", "--limit", "100",
        "--search",
        f'author:{WATCHER_AUTHOR} in:title "{TITLE_PREFIX} {tag}"',
        "--json", "number,title,state,url,author",
    )
    prefix = tag_title_prefix(tag)
    for issue in json.loads(out or "[]"):
        if (issue.get("title", "").startswith(prefix)
                and (issue.get("author") or {}).get("login") == WATCHER_AUTHOR):
            return issue
    return None


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (truncated — full text is in the workflow run log)"


def render_body(*, old_tag: str, old_commit: str, new_tag: str, new_commit: str,
                upstream_diff: str, conflict_text: str, run_url: str,
                older: bool = False) -> str:
    if older:
        # Manual `--tag` override naming a tag older than the pin: a diagnostic
        # probe. Calling it an "update available" would be false, and the bump
        # steps below would be a downgrade recipe.
        head = [
            ISSUE_MARKER.format(tag=new_tag),
            f"Manual `workflow_dispatch` probe: upstream `zeroclaw-labs/zeroclaw` "
            f"**`{new_tag}`** (`{new_commit}`) is **older** than the pinned "
            f"**`{old_tag}`** (`{old_commit}`). This is **not an update** — no bump "
            "is proposed; the run was dispatched with an explicit `tag` input to "
            "exercise the watcher against that release.",
            "",
            "The S3.3 upstream watcher filed this issue to record the probe.",
            "",
            "| what | pinned | probed |",
        ]
        target_word = "probed"
    else:
        head = [
            ISSUE_MARKER.format(tag=new_tag),
            f"Upstream `zeroclaw-labs/zeroclaw` published **`{new_tag}`** "
            f"(`{new_commit}`), newer than the pinned **`{old_tag}`** "
            f"(`{old_commit}`).",
            "",
            "The S3.3 upstream watcher filed this issue instead of pushing a branch: "
            "the bump is made from here as a normal reviewed PR.",
            "",
            "| what | pinned | upstream |",
        ]
        target_word = "new"

    lines = head + [
        "|---|---|---|",
        f"| `docker/enhanced/pin.json` tag | `{old_tag}` | `{new_tag}` |",
        f"| pinned commit | `{old_commit}` | `{new_commit}` |",
        f"| `docker/basic/Dockerfile` `ZEROCLAW_VERSION` | `{old_tag[1:]}` "
        f"| `{new_tag[1:]}` |",
        f"| `NOTICE` + `charts/nilchela/NOTICE` | `{old_tag}` | `{new_tag}` |",
        "",
        "## `enhanced.patch` status",
        "",
    ]

    if conflict_text:
        conflict_line = (
            "**Conflict — `docker/enhanced/enhanced.patch` does not apply cleanly "
            f"to the {target_word} upstream `Dockerfile.debian`.** `rebase.py` left "
            "`pin.json` untouched."
        )
        if not older:
            conflict_line += (
                " Rebase the patch onto the new Dockerfile (never drop hunks), "
                "then apply the version bumps."
            )
        lines += [
            conflict_line,
            "",
            "```",
            clip(conflict_text, CONFLICT_LIMIT),
            "```",
            "",
        ]
    else:
        lines += [
            f"Clean — `docker/enhanced/enhanced.patch` applies cleanly to the "
            f"{target_word} upstream `Dockerfile.debian`.",
            "",
        ]

    diff_heading = "## Upstream `Dockerfile.debian` diff"
    if older:
        diff_heading += " (pinned → probed)"
    lines += [diff_heading, ""]
    if upstream_diff.strip():
        diff = clip(upstream_diff.rstrip("\n"), DIFF_LIMIT)
        lines += ["```diff", diff, "```"]
    else:
        lines += ["`Dockerfile.debian` is unchanged between the two pins."]

    if older:
        next_lines = [
            "## Next steps",
            "",
            f"None — `{new_tag}` is older than the pinned `{old_tag}`; this issue "
            "records the probe only and can be closed.",
        ]
    else:
        next_lines = [
            "## Next steps",
            "",
            f"- [ ] Run `python3 docker/enhanced/rebase.py {new_tag}` — a clean apply "
            "moves `docker/enhanced/pin.json`; on conflict, fix `enhanced.patch` "
            "first.",
            f"- [ ] Update `docker/basic/Dockerfile` `ARG ZEROCLAW_VERSION` to "
            f"`{new_tag[1:]}` and the `NOTICE` version references (`NOTICE` and the "
            "byte-identical `charts/nilchela/NOTICE`).",
            "- [ ] Open the bump PR — the `Enhanced Pin` check verifies pin and patch.",
        ]

    lines += [
        "",
        *next_lines,
        "",
        "---",
        "Reported by the `Nilchela Upstream Watch` workflow"
        + (f" ([run]({run_url}))" if run_url else "")
        + ". One issue per upstream release; an existing issue for this tag "
        "(open or closed) suppresses further reports.",
    ]
    return "\n".join(lines) + "\n"


def create_issue(repo: str, title: str, body: str, dry_run: bool) -> str:
    if dry_run:
        say("[dry-run] would create the issue:")
        print(f"--- title ---\n{title}\n--- body ---\n{body}--- end ---")
        return ""
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8",
                                     delete=False) as handle:
        handle.write(body)
        body_path = handle.name
    try:
        url = gh(
            "issue", "create", "--repo", repo, "--title", title,
            "--body-file", body_path,
        ).strip()
    finally:
        os.unlink(body_path)
    say(f"opened {url}")
    return url


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[2]),
                        help="repository checkout (default: this script's repo)")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""),
                        help="GitHub repo to open the issue in (default: GITHUB_REPOSITORY)")
    parser.add_argument("--tag", default="",
                        help="report this upstream tag instead of the latest release")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the issue instead of opening it (still checks "
                             "existing issues when --repo is set)")
    args = parser.parse_args()

    if not args.repo and not args.dry_run:
        raise WatchError("--repo (or GITHUB_REPOSITORY) is required unless --dry-run")

    repo_root = Path(args.repo_root).resolve()
    pin_path = repo_root / "docker" / "enhanced" / "pin.json"
    pin = json.loads(pin_path.read_text(encoding="utf-8"))
    old_tag, old_commit = pin["tag"], pin["commit"]

    target = pick_target(old_tag, pin["repo"], args.tag)
    if target is None:
        say(f"no upstream release newer than the pin ({old_tag}) — nothing to do")
        summary_line(f"Upstream watch: no release newer than {old_tag}")
        return 0
    if target == old_tag:
        say(f"already pinned at {old_tag} — nothing to do")
        summary_line(f"Upstream watch: already pinned at {old_tag}")
        return 0
    # `--tag` bypasses pick_target's "newer than the pin" filter, so a manual
    # dispatch can name an older tag (to exercise the conflict path). Record
    # that so the issue says "probe", not "update available".
    older = semver_key(target) < semver_key(old_tag)

    if args.repo:
        existing = existing_issue(args.repo, target)
        if existing:
            say(f"issue #{existing['number']} already exists for {target} "
                f"({existing['state']}) — nothing to do")
            summary_line(
                f"Upstream {target}: already reported in #{existing['number']} "
                f"({existing['state']}) — {existing['url']}"
            )
            return 0

    rebase = load_rebase(repo_root)
    git_url, raw_base = rebase.sources(pin)
    new_commit = rebase.resolve_tag(git_url, target)
    if new_commit is None:
        raise WatchError(f"tag {target} not found in {pin['repo']}")

    old_dockerfile = rebase.fetch_upstream(raw_base, old_commit)
    new_dockerfile = rebase.fetch_upstream(raw_base, new_commit)
    upstream_diff = (
        rebase.unified_diff(old_dockerfile, new_dockerfile)
        if old_dockerfile != new_dockerfile else ""
    )

    # rebase.py writes pin.json on a clean apply; this job only probes whether
    # the patch applies, so restore the file afterwards and leave the checkout
    # as found.
    pin_bytes = pin_path.read_bytes()
    try:
        rebase_proc = run(
            [sys.executable, str(repo_root / "docker" / "enhanced" / "rebase.py"),
             target],
            cwd=repo_root,
        )
    finally:
        pin_path.write_bytes(pin_bytes)

    conflict_text = ""
    if rebase_proc.returncode == 0:
        if rebase_proc.stdout.strip():
            print(rebase_proc.stdout.rstrip())
        say(f"rebase.py: enhanced.patch applies cleanly at {target} ({new_commit})")
    elif "does not apply cleanly" in rebase_proc.stderr:
        # rebase.py prints the rejected hunk(s) to stderr; stdout only repeats
        # the upstream diff and progress lines already carried by the issue.
        conflict_text = rebase_proc.stderr.strip()
        say(f"rebase.py: enhanced.patch CONFLICTS at {target} ({new_commit}) — "
            "reporting the conflict in the issue")
    else:
        if rebase_proc.stdout.strip():
            sys.stderr.write(rebase_proc.stdout)
        sys.stderr.write(rebase_proc.stderr)
        raise WatchError(
            f"rebase.py {target} failed unexpectedly (rc={rebase_proc.returncode})"
        )

    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    run_url = (f"{server}/{args.repo}/actions/runs/{run_id}"
               if args.repo and run_id else "")

    body = render_body(
        old_tag=old_tag, old_commit=old_commit, new_tag=target,
        new_commit=new_commit, upstream_diff=upstream_diff,
        conflict_text=conflict_text, run_url=run_url, older=older,
    )
    title = issue_title(target, bool(conflict_text), older=older)
    url = create_issue(args.repo, title, body, args.dry_run)

    state = "patch conflict" if conflict_text else "patch applies cleanly"
    if older:
        state = f"manual probe of older tag {target} — {state}"
    summary_line(f"Upstream {target}: {state}" + (f" — {url}" if url else ""))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except WatchError as exc:
        raise SystemExit(f"upstream_watch: error: {exc}")
