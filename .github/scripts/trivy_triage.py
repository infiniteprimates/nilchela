#!/usr/bin/env python3
"""Maintain the Trivy triage record issue (S3.2).

The publish workflow runs a fixable-only Trivy gate on every build leg
(.github/actions/trivy-gate: --ignore-unfixed --severity CRITICAL,HIGH). The
gate answers "did a fixable finding appear?". This script answers the other
half of the S3.2 policy: what unfixable CRITICAL/HIGH findings did the scan
see — recorded, not silently dropped, and never a blocker.

It reads the per-leg Trivy JSON reports the build legs upload
(trivy-<image>-<arch>.json) and creates or replaces ONE standing issue, the
triage record, on every build run. It never gates: the gate has already
decided the run.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

TITLE = "Trivy triage record — unfixable CRITICAL/HIGH findings"
LABEL = "area:security"

MARKER = "<!-- nilchela-trivy-triage-record -->"
TREND_START = "<!-- trend:start -->"
TREND_END = "<!-- trend:end -->"

GATE_SEVERITIES = ("CRITICAL", "HIGH")
TOTAL_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")

IMAGE_LABELS = {"basic": "nilchela (basic)", "enhanced": "nilchela-enhanced"}
REPORT_RE = re.compile(r"^trivy-(basic|enhanced)-(amd64|arm64)\.json$")

# Caps keep the issue body well inside GitHub's 65536-character limit when a
# base image carries hundreds of unfixable findings (linux-libc-dev did).
DETAIL_LIMIT = 60
TITLE_CHARS = 120
TREND_LIMIT = 12

TREND_HEADER = (
    "| when (UTC) | ref | basic un | basic fix | enhanced un | enhanced fix | run |"
)


def cell(text: str, limit: int = 0) -> str:
    """Make a value safe for a Markdown table cell."""
    text = " ".join(str(text or "").split()).replace("|", "\\|")
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def iter_vulns(doc: dict):
    for result in doc.get("Results") or []:
        for vuln in result.get("Vulnerabilities") or []:
            yield vuln


def load_reports(reports_dir: Path) -> dict:
    """Return {(image, arch): parsed report} for the reports found."""
    reports = {}
    for path in sorted(reports_dir.glob("*.json")):
        match = REPORT_RE.match(path.name)
        if not match:
            print(f"ignoring unexpected report name: {path.name}", file=sys.stderr)
            continue
        image, arch = match.groups()
        reports[(image, arch)] = json.loads(path.read_text(encoding="utf-8"))
    return reports


def aggregate(reports: dict) -> dict:
    """Fold the per-arch reports into one structure per image."""
    images = {}
    for (image, arch), doc in sorted(reports.items()):
        entry = images.setdefault(image, {"legs": {}, "archs": [], "findings": {}})
        entry["archs"].append(arch)

        totals = {sev: 0 for sev in TOTAL_SEVERITIES}
        unfixable = fixable = 0
        for vuln in iter_vulns(doc):
            sev = vuln.get("Severity") or "UNKNOWN"
            totals[sev] = totals.get(sev, 0) + 1
            if sev not in GATE_SEVERITIES:
                continue
            if vuln.get("FixedVersion"):
                fixable += 1
                fixed = vuln["FixedVersion"]
            else:
                unfixable += 1
                fixed = ""
            key = (vuln.get("VulnerabilityID", ""), vuln.get("PkgName", ""),
                   vuln.get("InstalledVersion", ""))
            finding = entry["findings"].get(key)
            if finding is None:
                finding = {
                    "id": key[0],
                    "pkg": key[1],
                    "installed": key[2],
                    "severity": sev,
                    "fixed": fixed,
                    "status": vuln.get("Status") or "",
                    "title": " ".join((vuln.get("Title") or "").split()),
                    "arches": set(),
                }
                entry["findings"][key] = finding
            finding["arches"].add(arch)

        entry["legs"][arch] = {
            "totals": totals,
            "unfixable": unfixable,
            "fixable": fixable,
        }
    return images


def by_severity_key(finding: dict):
    order = {sev: i for i, sev in enumerate(GATE_SEVERITIES)}
    return (order.get(finding["severity"], len(order)), finding["pkg"],
            finding["id"], finding["installed"])


def image_counts(entry: dict) -> tuple[int, int]:
    """Distinct CRITICAL/HIGH findings for the image: (unfixable, fixable)."""
    unfixable = sum(1 for f in entry["findings"].values() if not f["fixed"])
    fixable = sum(1 for f in entry["findings"].values() if f["fixed"])
    return unfixable, fixable


def finding_lines(findings: list, limit: int) -> list[str]:
    findings = sorted(findings, key=by_severity_key)
    lines = []
    for f in findings[:limit]:
        note = f"→ {f['fixed']}" if f["fixed"] else (f["status"] or "unknown")
        line = (f"- **{f['severity']}** `{f['id']}` {f['pkg']} {f['installed']}"
                f" ({note})")
        if f["title"]:
            line += f" — {cell(f['title'], TITLE_CHARS)}"
        lines.append(line)
    if len(findings) > limit:
        lines.append(f"- … and {len(findings) - limit} more (full JSON in the "
                     "run's `trivy-*` artifacts).")
    return lines


def package_table(findings: list) -> list[str]:
    """Group findings by package: one row per package with counts."""
    groups = {}
    for f in findings:
        group = groups.setdefault(
            (f["pkg"], f["installed"]),
            {"critical": 0, "high": 0, "statuses": set(), "arches": set()},
        )
        if f["severity"] == "CRITICAL":
            group["critical"] += 1
        else:
            group["high"] += 1
        if f["status"]:
            group["statuses"].add(f["status"])
        group["arches"].update(f["arches"])

    rows = sorted(groups.items(), key=lambda kv: (-kv[1]["critical"], -kv[1]["high"],
                                                  kv[0][0], kv[0][1]))
    lines = [
        "| package | installed | CRITICAL | HIGH | status | arches |",
        "|---|---|---:|---:|---|---|",
    ]
    for (pkg, installed), group in rows:
        statuses = ", ".join(sorted(group["statuses"]))
        arches = ", ".join(sorted(group["arches"]))
        lines.append(f"| {pkg} | {installed} | {group['critical']} | {group['high']}"
                     f" | {statuses} | {arches} |")
    return lines


def parse_trend(previous_body: str) -> list[str]:
    """Extract the trend table rows from the previous issue body."""
    if not previous_body:
        return []
    match = re.search(re.escape(TREND_START) + r"(.*?)" + re.escape(TREND_END),
                      previous_body, re.S)
    if not match:
        return []
    rows = []
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        if line.startswith("| when") or set(line) <= set("|:- "):
            continue
        rows.append(line)
    return rows


def trend_row(when: str, ref: str, images: dict, run_url: str, run_id: str) -> str:
    cells = []
    for image in ("basic", "enhanced"):
        entry = images.get(image)
        if entry is None:
            cells += ["?", "?"]
        else:
            unfixable, fixable = image_counts(entry)
            cells += [str(unfixable), str(fixable)]
    run = f"[{run_id}]({run_url})" if run_url else run_id
    return f"| {when} | {ref} | {cells[0]} | {cells[1]} | {cells[2]} | {cells[3]} | {run} |"


def render(images: dict, meta: dict, previous_body: str) -> str:
    lines = [MARKER, ""]
    lines += [
        "_Auto-maintained by the `triage` job of "
        "`.github/workflows/nilchela-container-build-publish.yaml`: the body is "
        "replaced on every build run. Do not edit it by hand._",
        "",
        "**Policy (S3.2).** The Trivy gate fails only on **fixable** CRITICAL/HIGH "
        "findings (`--ignore-unfixed --severity CRITICAL,HIGH`). An unfixable "
        "finding is recorded here, never a blocker — every red build has a next "
        "step.",
        "",
    ]

    run_line = f"**Last run:** `{meta['ref']}`"
    if meta.get("run_url"):
        run_line += f" — [run {meta['run_id']}]({meta['run_url']})"
    run_line += f", commit `{meta['sha']}`, {meta['when']} UTC"
    lines += [run_line, ""]

    # --- per-leg totals -----------------------------------------------------
    lines += [
        "## Totals (this run, per leg)",
        "",
        "| image | arch | CRITICAL | HIGH | MEDIUM | LOW | UNKNOWN | unfixable C/H | fixable C/H |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for image in ("basic", "enhanced"):
        entry = images.get(image)
        if entry is None:
            continue
        for arch in sorted(entry["legs"]):
            leg = entry["legs"][arch]
            totals = leg["totals"]
            cells = " | ".join(str(totals.get(s, 0)) for s in TOTAL_SEVERITIES)
            lines.append(f"| {IMAGE_LABELS[image]} | {arch} | {cells} | "
                         f"{leg['unfixable']} | {leg['fixable']} |")
    expected = {(im, ar) for im in ("basic", "enhanced") for ar in ("amd64", "arm64")}
    present = {(im, ar) for im, entry in images.items() for ar in entry["legs"]}
    missing = sorted(expected - present)
    if missing:
        lines += ["", "Missing reports this run: " +
                  ", ".join(f"{IMAGE_LABELS[i]} {a}" for i, a in missing) + "."]
    lines.append("")

    # --- unfixable findings -------------------------------------------------
    lines += ["## Unfixable CRITICAL/HIGH findings", ""]
    any_unfixable = False
    for image in ("basic", "enhanced"):
        entry = images.get(image)
        if entry is None:
            continue
        findings = [f for f in entry["findings"].values() if not f["fixed"]]
        if not findings:
            continue
        any_unfixable = True
        critical = sum(1 for f in findings if f["severity"] == "CRITICAL")
        high = sum(1 for f in findings if f["severity"] == "HIGH")
        lines += [
            f"### {IMAGE_LABELS[image]} — {len(findings)} "
            f"(CRITICAL {critical}, HIGH {high})",
            "",
            "Distinct across the architectures scanned this run.",
            "",
        ]
        lines += package_table(findings)
        lines += ["", "<details>", f"<summary>All {len(findings)} findings</summary>", ""]
        lines += finding_lines(findings, DETAIL_LIMIT)
        lines += ["", "</details>", ""]
    if not any_unfixable:
        lines += ["No unfixable CRITICAL/HIGH findings in this run.", ""]

    # --- fixable findings (the gate's failures) -----------------------------
    fixable_images = []
    for image in ("basic", "enhanced"):
        entry = images.get(image)
        if entry is None:
            continue
        findings = [f for f in entry["findings"].values() if f["fixed"]]
        if findings:
            fixable_images.append((image, findings))
    if fixable_images:
        lines += [
            "## Fixable CRITICAL/HIGH findings (the gate fails on these)",
            "",
        ]
        for image, findings in fixable_images:
            lines += [f"### {IMAGE_LABELS[image]} — {len(findings)}", ""]
            lines += finding_lines(findings, DETAIL_LIMIT)
            lines.append("")

    # --- trend --------------------------------------------------------------
    rows = parse_trend(previous_body)
    new_row = trend_row(meta["when"][:10], meta["ref"], images,
                        meta.get("run_url", ""), meta.get("run_id", ""))
    run_token = meta.get("run_url") or meta.get("run_id") or ""
    if run_token and rows and run_token in rows[-1]:
        rows[-1] = new_row
    else:
        rows.append(new_row)
    rows = rows[-TREND_LIMIT:]

    lines += [
        "## Totals trend",
        "",
        "`un` = unfixable, `fix` = fixable: distinct CRITICAL/HIGH findings per "
        "image across the architectures scanned (the per-leg table above counts "
        "each architecture separately, so a finding present on both architectures "
        "appears in both rows there).",
        "",
        TREND_START,
        TREND_HEADER,
        "|---|---|---:|---:|---:|---:|---|",
        *rows,
        TREND_END,
        "",
    ]
    return "\n".join(lines)


def gh(*args: str) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"gh {' '.join(args[:2])} failed ({proc.returncode})")
    return proc.stdout


def find_issue(repo: str):
    """Find the standing triage record issue by exact title, open or closed."""
    out = gh("issue", "list", "--repo", repo, "--state", "all", "--limit", "200",
             "--json", "number,title,state,body")
    matches = [i for i in json.loads(out or "[]") if i["title"] == TITLE]
    if not matches:
        return None
    open_ones = [i for i in matches if i["state"] == "OPEN"]
    return (open_ones or matches)[0]


def upsert(repo: str, body: str, existing) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8",
                                     delete=False) as handle:
        handle.write(body)
        body_path = handle.name
    try:
        if existing:
            if existing.get("body") == body:
                print(f"issue #{existing['number']} unchanged")
                return str(existing["number"])
            gh("issue", "edit", str(existing["number"]), "--repo", repo,
               "--body-file", body_path)
            if existing["state"] != "OPEN":
                gh("issue", "reopen", str(existing["number"]), "--repo", repo)
            print(f"updated issue #{existing['number']}")
            return str(existing["number"])
        url = gh("issue", "create", "--repo", repo, "--title", TITLE,
                 "--body-file", body_path, "--label", LABEL).strip()
        print(f"created issue {url}")
        return url
    finally:
        os.unlink(body_path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reports-dir", default="trivy-reports",
                        help="directory holding trivy-<image>-<arch>.json")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF_NAME", ""))
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--run-url", default="")
    parser.add_argument("--when", default="")
    parser.add_argument("--previous-body", default="",
                        help="read the previous issue body from this file (offline)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the rendered body and skip every gh call")
    args = parser.parse_args()

    reports = load_reports(Path(args.reports_dir))
    if not reports:
        print(f"no Trivy reports in {args.reports_dir}; triage record not updated",
              file=sys.stderr)
        return 0

    images = aggregate(reports)

    when = args.when or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
    run_url = args.run_url
    if not run_url and args.repo and args.run_id:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        run_url = f"{server}/{args.repo}/actions/runs/{args.run_id}"

    previous_body = ""
    existing = None
    if args.previous_body:
        previous_body = Path(args.previous_body).read_text(encoding="utf-8")
    elif not args.dry_run and args.repo:
        existing = find_issue(args.repo)
        if existing:
            previous_body = existing.get("body") or ""

    meta = {
        "repo": args.repo,
        "ref": args.ref or "unknown",
        "sha": args.sha[:7] if args.sha else "unknown",
        "run_id": args.run_id or "0",
        "run_url": run_url,
        "when": when,
    }
    body = render(images, meta, previous_body)
    if args.dry_run:
        print(body)
        print(f"[dry-run] would {'edit #' + str(existing['number']) if existing else 'create'} "
              "the triage issue", file=sys.stderr)
        issue = ""
    else:
        issue = upsert(args.repo, body, existing)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(f"- Trivy triage record: issue {issue}\n" if issue
                         else "- Trivy triage record (dry run)\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
