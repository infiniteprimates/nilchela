#!/usr/bin/env python3
"""Contract test for the nilchela chart — asserts the invariants the chart
exists to encode, against a live `helm template` render.

Why this exists: the chart delegates all rendering to the bjw-s `common`
library, so what is *ours* is the translation (`templates/_translate.tpl`) and
the pod model it emits — root installer, non-root agent, read-only /tools, split
ownership, no fsGroup — plus the gateway's exposure posture (ClusterIP Service
on the gateway port, bound off loopback, readiness and liveness probes on the
daemon's health route). Asserting the translation
against *real output* rather than against our own values.yaml is the point: a
faithful translation is a claim about what the library renders, and the only
place that claim can be checked is here. This runs on every PR and on every
`common` bump.

Deliberately dependency-light (PyYAML plus the standard library): it renders
nothing, it inspects what Helm produced. It shells out once -- to `helm package`,
into a temporary directory, to inspect the artifact a recipient would actually
receive. That needs the chart's dependencies resolved, which producing the render
it inspects already required. Everything else is read-only.

It also carries two *metadata* tripwires, because it is the only read-only check
that already runs on every PR and already reads `Chart.yaml`: the chart's
declared `kubeVersion` floor must not sit below the floor declared by the
vendored render library (our floor is a claim of ours, set deliberately; the
dependency's is a *tripwire input, never a source*, and this check copies no
number anywhere — see `check_kube_floor`); and the `artifacthub.io/images`
annotation must name both variant images at `appVersion` — Artifact Hub's image
dry run is pinned to Kubernetes 1.29 and cannot render this chart — see
`check_artifacthub_images`.

Usage:
    helm template nilchela charts/nilchela > /tmp/rendered.yaml
    python3 charts/nilchela/tests/chart_contract.py /tmp/rendered.yaml \
        --chart-dir charts/nilchela --release-name nilchela

The licence checks run unconditionally, before the render checks: against the
two trees first, so they hold even if the render is wrong, and then against the
archive `helm package` would hand a recipient. The other checks only read the
renders.

Add --toolenv-render to also assert the `mise.env` -> `[env]` mapping against a
second render made with toolchain env set (see check_toolenv), and
--probes-render for a third with a probe enabled and the Service disabled
(see check_probes).
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib

import yaml

AGENT_UID = 65534
TOOLS_PATH = "/tools"
CONFIG_PATH = "/config"
CACHE_PATH = "/cache"
DATA_PATH = "/zeroclaw-data"
GATEWAY_PORT = 42617

# The repositories the two preset variants resolve to (templates/_translate.tpl,
# values.schema.json). Stated here as the *expected* values — the contract is an
# independent assertion, not a copy of the template's dict.
BASIC_REPO = "ghcr.io/infiniteprimates/nilchela"
ENHANCED_REPO = "ghcr.io/infiniteprimates/nilchela-enhanced"

# The three files Apache-2.0 §4 obliges us to hand to anyone who receives the
# packaged chart. They exist twice on purpose: once at the repo root (where a
# reader looks for them) and once inside charts/nilchela (because `helm package`
# walks only the chart directory -- there is no include-from-outside, and a
# published tarball is a redistribution). The duplication is load-bearing, so it
# is asserted rather than trusted.
#
# The assertion is relational, not pinned: the chart copies are compared against
# the root originals, and the packaged members against the root originals too.
# No hash of the licence text is written down here. Editing a licence is a
# deliberate act, and rewriting both copies to match is what a deliberate edit
# looks like -- not a failure for a test to invent. What this does catch is one
# copy moving without the other, a symlink standing in for a copy, and an
# artifact that does not carry what the tree carries.
LICENSE_FILES = ("LICENSE-MIT", "LICENSE-APACHE", "NOTICE")


class Checker:
    """Collects results so one failure does not hide the rest."""

    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passes: list[str] = []

    def check(self, label: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passes.append(label)
        else:
            self.failures.append(f"{label}{': ' + detail if detail else ''}")

    def report(self) -> int:
        for label in self.passes:
            print(f"  ok   {label}")
        for label in self.failures:
            print(f"  FAIL {label}")
        print(f"\n{len(self.passes)} passed, {len(self.failures)} failed")
        return 1 if self.failures else 0


def load_manifests(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if doc]


def by_kind(manifests: list[dict], kind: str) -> list[dict]:
    return [doc for doc in manifests if doc.get("kind") == kind]


def container(pod_spec: dict, name: str, init: bool = False) -> dict | None:
    key = "initContainers" if init else "containers"
    for item in pod_spec.get(key) or []:
        if item.get("name") == name:
            return item
    return None


def mount_for(container_spec: dict, path: str) -> dict | None:
    for item in container_spec.get("volumeMounts") or []:
        if item.get("mountPath") == path:
            return item
    return None


def volume_for(pod_spec: dict, volume_name: str) -> dict | None:
    for item in pod_spec.get("volumes") or []:
        if item.get("name") == volume_name:
            return item
    return None


def spec_of(manifest: dict) -> dict:
    return manifest.get("spec") or {}


def read_default_tag(chart_dir: str) -> tuple[str | None, str | None]:
    """Return (Chart.yaml appVersion, values.yaml default image tag)."""
    with open(f"{chart_dir}/Chart.yaml", encoding="utf-8") as handle:
        app_version = (yaml.safe_load(handle) or {}).get("appVersion")
    with open(f"{chart_dir}/values.yaml", encoding="utf-8") as handle:
        values = yaml.safe_load(handle) or {}
    tag = (values.get("image") or {}).get("tag")
    return (
        str(app_version) if app_version is not None else None,
        str(tag) if tag is not None else None,
    )


def sha256_of(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def check_licenses(repo_root: str, chart_dir: str, checker: Checker) -> None:
    """The chart-local licence copies are real files, byte-identical to the root
    originals.

    Two distinct failure modes, and identity alone does not catch both:

    * a *symlink* instead of a copy -- correct on Linux and macOS, because
      `helm package` dereferences it, but a checkout with `core.symlinks=false`
      (Windows without Developer Mode, or a GitHub source ZIP) materialises it as
      a text file containing the target path, and the packaged chart then ships
      a ~20-byte stub as the licence text, silently. The bytes look right in the
      repo and wrong in the artifact, so identity alone does not catch it: the
      type has to be asserted too.
    * *drift* -- one copy edited, the other not.

    A rewrite of *both* copies is not a failure: it is what a deliberate licence
    change looks like, and the diff is where that gets reviewed.
    """
    for name in LICENSE_FILES:
        root = os.path.join(repo_root, name)
        local = os.path.join(chart_dir, name)
        actual = os.path.normpath(root)

        if not os.path.isfile(root) or os.path.islink(root):
            checker.check(f"{name} is a regular file at the repo root", False, actual)
            continue
        chart_ok = os.path.isfile(local) and not os.path.islink(local)
        checker.check(
            f"{name} is a regular file inside the chart (not a symlink)",
            chart_ok,
            "missing" if not os.path.exists(local) else "a symlink",
        )
        if not chart_ok:
            continue

        digest = sha256_of(root)
        local_digest = sha256_of(local)
        checker.check(
            f"{name}: the chart copy is byte-identical to the root copy",
            local_digest == digest,
            f"root={digest[:16]} chart={local_digest[:16]}",
        )


def check_packaged_licenses(repo_root: str, chart_dir: str, checker: Checker) -> None:
    """The *packaged artifact* carries the three files, with the bytes the repo
    carries.

    This is the only layer that sees what a recipient actually receives. It is
    what catches `.helmignore` growing a `LICENSE*` pattern, a dependency that
    was never built, or -- when the copies are materialised by a build step
    rather than committed -- the build step silently not running. The packaged
    bytes are compared against the repo root's, which is the copy the tree layer
    already ties the chart copies to; no hash is pinned here, so rewriting the
    licence everywhere stays a deliberate act rather than a test failure.

    Requires `helm` on PATH and the chart dependencies resolved in charts/:
    `helm package` refuses to package a chart whose declared dependencies are
    absent, so this runs after `helm dependency build`. Packaging is offline once
    the dependency is vendored, and writes to a temporary directory.
    """
    with tempfile.TemporaryDirectory() as destination:
        result = subprocess.run(
            ["helm", "package", chart_dir, "--destination", destination],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            checker.check("helm package succeeds", False, result.stderr.strip())
            return
        archives = [name for name in os.listdir(destination) if name.endswith(".tgz")]
        checker.check(
            "helm package produces exactly one archive", len(archives) == 1, str(archives)
        )
        if len(archives) != 1:
            return

        chart_name = os.path.basename(os.path.normpath(chart_dir))
        with tarfile.open(os.path.join(destination, archives[0])) as package:
            members = {member.name: member for member in package.getmembers()}
            for name in LICENSE_FILES:
                member = members.get(f"{chart_name}/{name}")
                checker.check(f"the packaged chart carries {name}", member is not None)
                if member is None:
                    continue
                checker.check(f"{name} is a regular file in the packaged chart", member.isfile())
                if not member.isfile():
                    continue
                payload = package.extractfile(member)
                digest = hashlib.sha256(payload.read() if payload else b"").hexdigest()
                root_path = os.path.join(repo_root, name)
                if not os.path.isfile(root_path):
                    checker.check(
                        f"{name}: a root copy exists to compare the packaged bytes against",
                        False,
                        root_path,
                    )
                    continue
                root_digest = sha256_of(root_path)
                checker.check(
                    f"{name}: the packaged bytes match the repo root",
                    digest == root_digest,
                    f"root={root_digest[:16]} packaged={digest[:16]}",
                )


def run_checks(manifests: list[dict], chart_dir: str, checker: Checker) -> None:
    statefulsets = by_kind(manifests, "StatefulSet")
    checker.check(
        "exactly one StatefulSet is rendered",
        len(statefulsets) == 1,
        f"found {len(statefulsets)}",
    )
    if len(statefulsets) != 1:
        return

    pod_spec = spec_of(statefulsets[0]).get("template", {}).get("spec") or {}

    # -- the StatefulSet has a serviceName. app-template defaults it to the
    # chart fullname; a StatefulSet without it is rejected by the API server,
    # so this is populated whether or not any Service is rendered.
    checker.check(
        "StatefulSet sets spec.serviceName",
        bool(spec_of(statefulsets[0]).get("serviceName")),
    )

    # -- exactly one Service, ClusterIP, on the gateway port.
    #
    # `zeroclaw daemon` supervises an HTTP gateway, so there IS an inbound
    # surface — the chart fronts it. What is asserted is that it is exposed
    # inside the cluster only, and on the gateway's port. The type is a
    # security invariant, not a preference: anything but ClusterIP publishes an
    # unauthenticated /health (pairing state + runtime snapshot) beyond the
    # cluster boundary.
    services = by_kind(manifests, "Service")
    checker.check(
        "exactly one Service is rendered",
        len(services) == 1,
        f"found {len(services)}",
    )
    if len(services) == 1:
        service_spec = spec_of(services[0])
        checker.check(
            "the Service is ClusterIP (the gateway is not published off-cluster)",
            service_spec.get("type") in (None, "ClusterIP"),
            f"type={service_spec.get('type')!r}",
        )
        service_ports = service_spec.get("ports") or []
        checker.check(
            f"the Service exposes the gateway port {GATEWAY_PORT}",
            any(str(port.get("port")) == str(GATEWAY_PORT) for port in service_ports),
            f"ports={[port.get('port') for port in service_ports]}",
        )

    # -- no fsGroup anywhere on the pod (see values.yaml for why).
    pod_security = pod_spec.get("securityContext") or {}
    checker.check(
        "pod does not set fsGroup (split ownership is per-volume)",
        "fsGroup" not in pod_security,
    )

    main = container(pod_spec, "main")
    checker.check("main container exists", main is not None)
    if main:
        # -- the agent runs as the image's non-root user, read-only on /tools.
        security = main.get("securityContext") or {}
        checker.check(
            f"main container runs as uid {AGENT_UID}",
            security.get("runAsUser") == AGENT_UID,
            f"runAsUser={security.get('runAsUser')!r}",
        )
        checker.check("main container sets runAsNonRoot", security.get("runAsNonRoot") is True)

        tools_mount = mount_for(main, TOOLS_PATH)
        checker.check(
            f"main container mounts {TOOLS_PATH} read-only",
            tools_mount is not None and tools_mount.get("readOnly") is True,
        )

        # -- no command/args: the image's `mise exec -- ...` entrypoint must
        # survive, or the toolchain environment never reaches the daemon.
        checker.check(
            "main container does not override the image entrypoint/CMD",
            not main.get("command") and not main.get("args"),
        )

        # -- the gateway must listen on an interface the Service can dial.
        # The PVC at /zeroclaw-data shadows the image's baked config.toml, which
        # drops the gateway to its schema default (host 127.0.0.1); without
        # these overrides the Service above fronts a port nothing outside the
        # pod can reach. The two checks move together by design.
        env_map = {
            item.get("name"): item.get("value")
            for item in (main.get("env") or [])
            if isinstance(item, dict)
        }
        bind_host = env_map.get("ZEROCLAW_gateway__host")
        checker.check(
            "main container binds the gateway off loopback",
            bind_host not in (None, "", "127.0.0.1", "localhost"),
            f"ZEROCLAW_gateway__host={bind_host!r}",
        )
        allow_public = env_map.get("ZEROCLAW_gateway__allow_public_bind")
        checker.check(
            "main container opts into a non-loopback bind explicitly",
            str(allow_public).lower() == "true",
            f"ZEROCLAW_gateway__allow_public_bind={allow_public!r}",
        )

        # -- the default probe set. Readiness and liveness ship on, because a
        # daemon that cannot serve /health is the one failure a restart fixes;
        # both target the health route, and neither is a startup probe (the slow
        # part of a cold install is an init container). The budget is asserted in
        # values_surface_test.yaml; what matters here is the shape.
        readiness_probe = main.get("readinessProbe") or {}
        liveness_probe = main.get("livenessProbe") or {}
        checker.check(
            "main container carries readiness and liveness probes by default",
            bool(readiness_probe) and bool(liveness_probe),
            f"readiness={readiness_probe!r} liveness={liveness_probe!r}",
        )
        checker.check(
            "both default probes target the gateway's /health",
            (readiness_probe.get("httpGet") or {}).get("path") == "/health"
            and (liveness_probe.get("httpGet") or {}).get("path") == "/health",
            f"{readiness_probe.get('httpGet')!r} / {liveness_probe.get('httpGet')!r}",
        )
        checker.check(
            "no startup probe by default (the cold install is an init container)",
            not main.get("startupProbe"),
        )
        checker.check(
            "liveness is given a budget loose enough for a busy build host",
            int((liveness_probe.get("failureThreshold") or 0))
            * int((liveness_probe.get("periodSeconds") or 0))
            >= 120,
            f"failureThreshold={liveness_probe.get('failureThreshold')!r} "
            f"periodSeconds={liveness_probe.get('periodSeconds')!r}",
        )

    # -- the installer: root, on the RW side of /tools, actually running mise.
    installer = container(pod_spec, "install-tools", init=True)
    checker.check("install-tools initContainer exists", installer is not None)
    if installer:
        checker.check(
            "install-tools runs as root (it writes the root-owned /tools)",
            (installer.get("securityContext") or {}).get("runAsUser") == 0,
        )
        script = "".join(installer.get("args") or [])
        checker.check(
            "install-tools runs `mise install` from a fail-fast script",
            (installer.get("command") or [])[:2] == ["sh", "-c"]
            and script.splitlines()[:1] == ["set -eu"]
            and "mise install" in script,
            f"command={installer.get('command')!r} args={installer.get('args')!r}",
        )
        # The volume is declarative, and it is this container that makes it so:
        # the chart never writes a guard, so a prune that cannot converge fails
        # the rollout instead of leaving versions to accumulate. This renders on
        # the default (no tools pinned) path too, which is why the contract layer
        # can check it at all.
        checker.check(
            "install-tools prunes the tools volume afterwards, unguarded",
            script.splitlines()[-1:] == ["mise --yes prune --tools"]
            and "||" not in script,
            f"script={script!r}",
        )
        # This is the load-bearing translation assumption: the library resolves
        # `advancedMounts.main.<initContainer-key>`, so an initContainer can be
        # given a different mount mode on the same volume as the main container.
        # If that ever stops being true, /tools ends up root-writable by the
        # agent (or empty for the installer) and the product silently has no
        # toolchains.
        tools_mount = mount_for(installer, TOOLS_PATH)
        checker.check(
            f"install-tools gets a writable {TOOLS_PATH} mount (advancedMounts "
            "resolves initContainer keys)",
            tools_mount is not None and not tools_mount.get("readOnly"),
            "no mount at all" if tools_mount is None else "mounted read-only",
        )

    # -- and the two must address the SAME volume. If they drift apart — a
    # mis-keyed advancedMounts entry, or the persistence item split in two —
    # the installer writes into a volume the agent never reads. The pod renders
    # perfectly and the product has no toolchains. Presence checks cannot catch
    # that; identity can.
    if main is not None and installer is not None:
        main_tools = mount_for(main, TOOLS_PATH)
        installer_tools = mount_for(installer, TOOLS_PATH)
        main_name = (main_tools or {}).get("name")
        installer_name = (installer_tools or {}).get("name")
        checker.check(
            f"main and install-tools mount the same volume at {TOOLS_PATH}",
            main_name is not None and main_name == installer_name,
            f"main={main_name!r} install-tools={installer_name!r}",
        )

    # -- and in that order. app-template orders initContainers by dependency;
    # if the `dependsOn` edge is lost, the installer can write the root-owned
    # tree before `fix-ownership` settles ownership on the volumes.
    init_names = [item.get("name") for item in pod_spec.get("initContainers") or []]
    checker.check(
        "fix-ownership runs before install-tools",
        "fix-ownership" in init_names
        and "install-tools" in init_names
        and init_names.index("fix-ownership") < init_names.index("install-tools"),
        f"order={init_names}",
    )

    ownership = container(pod_spec, "fix-ownership", init=True)
    checker.check("fix-ownership initContainer exists", ownership is not None)
    if ownership:
        checker.check(
            "fix-ownership runs as root",
            (ownership.get("securityContext") or {}).get("runAsUser") == 0,
        )
        checker.check(
            "fix-ownership chowns /cache and /zeroclaw-data to the agent uid",
            (ownership.get("command") or [None])[0] == "chown"
            and f"{AGENT_UID}:{AGENT_UID}" in (ownership.get("args") or [])
            and CACHE_PATH in (ownership.get("args") or [])
            and DATA_PATH in (ownership.get("args") or []),
        )

    # -- the config-schema migration. `dependsOn` is the library's ordering input
    # and is not rendered, so the list order is the only observable -- and it is
    # the whole contract: migrate must run after ownership is settled (it writes
    # as the agent) and before the toolchain install (which is what the daemon's
    # own config load depends on, not this, but a chain is easier to reason about
    # than two independent siblings).
    migrate = container(pod_spec, "config-migrate", init=True)
    checker.check("config-migrate initContainer exists", migrate is not None)
    if migrate:
        checker.check(
            "config-migrate runs after fix-ownership and before install-tools",
            init_names.index("fix-ownership")
            < init_names.index("config-migrate")
            < init_names.index("install-tools"),
            f"order={init_names}",
        )
        checker.check(
            "config-migrate runs as the agent, not as root",
            (migrate.get("securityContext") or {}).get("runAsUser") == AGENT_UID,
            f"securityContext={migrate.get('securityContext')}",
        )
        # The image ENTRYPOINT is `mise exec -- zeroclaw`. `command` replaces it,
        # so the migration neither needs nor waits on the toolchain install.
        checker.check(
            "config-migrate invokes the binary directly, not the mise entrypoint",
            (migrate.get("command") or [None])[0] == "/usr/local/bin/zeroclaw"
            and (migrate.get("args") or [])[:2] == ["config", "migrate"],
            f"command={migrate.get('command')!r} args={migrate.get('args')!r}",
        )
        # Without the data mount the container would rewrite a path nobody reads
        # and exit 0 -- a no-op that reports success, which is the failure mode
        # this check exists to rule out.
        checker.check(
            "config-migrate can reach the config it rewrites",
            any(
                mount.get("name") == "data" and mount.get("readOnly") is not True
                for mount in migrate.get("volumeMounts") or []
            ),
            f"volumeMounts={migrate.get('volumeMounts')}",
        )

    # -- /config is a ConfigMap holding the mise.toml key, mounted read-only.
    config_mount = None
    for candidate in (main or {}).get("volumeMounts") or []:
        if candidate.get("mountPath") == CONFIG_PATH:
            config_mount = candidate
    checker.check(
        f"{CONFIG_PATH} is mounted read-only",
        config_mount is not None and config_mount.get("readOnly") is True,
    )
    if config_mount:
        volume = volume_for(pod_spec, config_mount.get("name", ""))
        checker.check(
            f"{CONFIG_PATH} is backed by a ConfigMap volume",
            bool((volume or {}).get("configMap")),
        )
        configmaps = by_kind(manifests, "ConfigMap")
        checker.check(
            "a ConfigMap provides the mise.toml key",
            any("mise.toml" in (doc.get("data") or {}) for doc in configmaps),
        )
        mise_toml = mise_toml_from(configmaps)
        # The chart pins no toolchain and no toolchain env — what is installed, and
        # the variables that toolchain needs, are deployment policy. Both tables
        # exist only when the deployment supplies them. Parsed, not string-matched:
        # a malformed table must fail here rather than at pod start.
        parsed = tomllib.loads(mise_toml)
        checker.check(
            "the rendered mise.toml parses and pins no toolchain or toolchain env",
            "tools" in parsed and parsed.get("env") is None,
            f"mise.toml={mise_toml!r}",
        )

    # -- the three claims exist and survive `helm uninstall`.
    pvcs = by_kind(manifests, "PersistentVolumeClaim")
    for suffix, size in (("-tools", "10Gi"), ("-cache", "5Gi"), ("-data", "10Gi")):
        match = [doc for doc in pvcs if doc["metadata"]["name"].endswith(suffix)]
        checker.check(f"PVC {suffix} is rendered", len(match) == 1)
        if len(match) == 1:
            annotations = match[0]["metadata"].get("annotations") or {}
            checker.check(
                f"PVC {suffix} is retained across `helm uninstall`",
                annotations.get("helm.sh/resource-policy") == "keep",
            )
            requests = (match[0]["spec"].get("resources") or {}).get("requests") or {}
            checker.check(
                f"PVC {suffix} requests {size}",
                requests.get("storage") == size,
                f"got {requests.get('storage')!r}",
            )

    # -- drift guard: appVersion is the image this chart deploys by default. An
    # empty values `image.tag` means "inherit it", so what must not drift is the
    # *rendered* tag, not the raw values entry — comparing the two directly would
    # fail on the documented default. A values-pinned tag is the user's choice
    # and is asserted to render through unmodified.
    app_version, default_tag = read_default_tag(chart_dir)
    rendered_image = (main or {}).get("image") or ""
    last_path_element = rendered_image.rsplit("/", 1)[-1]
    rendered_tag = last_path_element.rsplit(":", 1)[-1] if ":" in last_path_element else ""
    checker.check(
        "the rendered main image tag tracks Chart.yaml appVersion",
        rendered_tag == (app_version if default_tag == "" else default_tag),
        f"appVersion={app_version!r} values image.tag={default_tag!r} rendered={rendered_image!r}",
    )

    # -- the chart's own README states the chart version, and the package ships
    # that README. Published versions are immutable, so a bump that leaves the
    # README behind cannot be corrected after the fact — it takes another
    # release. This pairing has slipped twice; assert it rather than remember it.
    with open(f"{chart_dir}/Chart.yaml", encoding="utf-8") as handle:
        chart_version = str((yaml.safe_load(handle) or {}).get("version"))
    readme_version = None
    with open(f"{chart_dir}/README.md", encoding="utf-8") as handle:
        for line in handle.read().splitlines():
            if line.startswith("- Chart version:"):
                fields = line.split("`")
                if len(fields) > 2:
                    readme_version = fields[1]
                break
    checker.check(
        "the chart README states the Chart.yaml version",
        readme_version == chart_version,
        f"Chart.yaml version={chart_version!r} README states {readme_version!r}",
    )


def mise_toml_from(configmaps: list[dict]) -> str:
    return next(
        (
            doc["data"]["mise.toml"]
            for doc in configmaps
            if "mise.toml" in (doc.get("data") or {})
        ),
        "",
    )


def check_toolenv(manifests: list[dict], checker: Checker) -> None:
    """The `mise.env` -> `mise.toml` `[env]` mapping, against a render made with
    toolchain env set:

        helm template nilchela charts/nilchela \
            --set mise.env.CARGO_HOME=/cache/cargo \
            --set mise.env.GOCACHE=/cache/go-build \
            > /tmp/toolenv.yaml
    """
    mise_toml = mise_toml_from(by_kind(manifests, "ConfigMap"))
    try:
        parsed = tomllib.loads(mise_toml)
    except tomllib.TOMLDecodeError as error:
        checker.check("mise.env renders a parseable mise.toml", False, str(error))
        return
    checker.check("mise.env renders a parseable mise.toml", True)
    checker.check(
        "mise.env renders as a mise.toml [env] table",
        isinstance(parsed.get("env"), dict),
        f"mise.toml={mise_toml!r}",
    )
    for name, value in (("CARGO_HOME", "/cache/cargo"), ("GOCACHE", "/cache/go-build")):
        checker.check(
            f"mise.env {name} renders into [env] as a string",
            (parsed.get("env") or {}).get(name) == value,
        )


def check_tool_shapes(chart_dir: str, release_name: str, checker: Checker) -> None:
    """The `mise.tools` -> `mise.toml` [tools] mapping, for every entry shape.

    The chart does not own mise's file format, so it renders whatever shape the
    deployment wrote, recursively (templates/_toml.tpl): a version string, a list
    of versions, a table of tool options, or a list of those — one per version,
    each with its own options, which is how mise reads an array element.

    This render is made here rather than taken as another argument for the same
    reason a check with a default of "do not check" fails the lesson it repeats:
    an extra required render means editing `.github/workflows/`, which agents
    cannot push, so the check would only ever run where someone remembered to
    pass it. `helm` is already a hard dependency of this script (`helm package`
    below), so rendering one more values file costs nothing.

    Asserted on the parsed document, not the text: a render that produces
    something mise cannot read must fail the build, not the pod.
    """
    values = """\
mise:
  tools:
    gh: "2.100.0"
    python: ["3.14.7", "3.13.5"]
    rust:
      - version: "1.100.1"
        profile: default
        components: "rustfmt,clippy"
      - version: "1.89.0"
        profile: minimal
    mixed: ["1.0", {version: "2.0", components: miri}]
    "http:my-tool":
      version: "1.0.0"
      lazy: true
      platforms:
        linux-x64:
          url: "https://example.com/my-tool.tar.gz"
"""
    with tempfile.TemporaryDirectory() as destination:
        values_path = os.path.join(destination, "tool-shapes-values.yaml")
        with open(values_path, "w", encoding="utf-8") as handle:
            handle.write(values)
        result = subprocess.run(
            ["helm", "template", release_name, chart_dir, "-f", values_path],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            checker.check(
                "mise.tools renders for every entry shape", False, result.stderr.strip()
            )
            return
        manifests = [doc for doc in yaml.safe_load_all(result.stdout) if doc]

    mise_toml = mise_toml_from(by_kind(manifests, "ConfigMap"))
    try:
        tools = (tomllib.loads(mise_toml).get("tools") or {})
    except tomllib.TOMLDecodeError as error:
        checker.check("every mise.tools shape renders parseable TOML", False, str(error))
        return
    checker.check("every mise.tools shape renders parseable TOML", True)

    checker.check(
        "a single version renders as a string",
        tools.get("gh") == "2.100.0",
        repr(tools.get("gh")),
    )
    checker.check(
        "a list of versions renders as a TOML array, in order",
        tools.get("python") == ["3.14.7", "3.13.5"],
        repr(tools.get("python")),
    )
    checker.check(
        "one options table per version renders as an array of tables",
        tools.get("rust")
        == [
            {"version": "1.100.1", "profile": "default", "components": "rustfmt,clippy"},
            {"version": "1.89.0", "profile": "minimal"},
        ],
        repr(tools.get("rust")),
    )
    checker.check(
        "a list mixing a version string and an options table keeps each element",
        tools.get("mixed") == ["1.0", {"version": "2.0", "components": "miri"}],
        repr(tools.get("mixed")),
    )
    checker.check(
        "nested option tables, lists and booleans render as TOML, with the key quoted",
        tools.get("http:my-tool")
        == {
            "version": "1.0.0",
            "lazy": True,
            "platforms": {"linux-x64": {"url": "https://example.com/my-tool.tar.gz"}},
        },
        repr(tools.get("http:my-tool")),
    )


def check_probes(manifests: list[dict], checker: Checker) -> None:
    """Probes, against a render with the Service **disabled**:

        helm template nilchela charts/nilchela \
            --set gateway.service.enabled=false \
            > /tmp/probes.yaml

    That combination is the interesting one, and the reason it is a contract
    rather than a comment: a kubelet probe comes from outside the container and
    targets the pod's own address, so a loopback-bound daemon fails its own
    probe — and a failing *liveness* probe then restarts a pod that was working
    perfectly. The probes must therefore fix the bind the same way the Service
    does, and they must do it on their own, with no Service in the render.
    Asserted here end to end: no Service, both probes rendered, bind off
    loopback.
    """
    checker.check(
        "no Service is rendered when gateway.service.enabled=false",
        not by_kind(manifests, "Service"),
    )
    statefulset = by_kind(manifests, "StatefulSet")
    if not statefulset:
        checker.check("a StatefulSet is rendered", False)
        return
    pod_spec = statefulset[0]["spec"]["template"]["spec"]
    main = container(pod_spec, "main")
    if not main:
        checker.check("main container exists", False)
        return

    readiness = main.get("readinessProbe") or {}
    http_get = readiness.get("httpGet") or {}
    checker.check(
        "the default readiness probe renders with the Service off",
        bool(readiness),
        f"probe={readiness!r}",
    )
    checker.check(
        "the readiness probe targets the gateway's /health",
        http_get.get("path") == "/health" and str(http_get.get("port")) == str(GATEWAY_PORT),
        f"httpGet={http_get!r}",
    )
    checker.check(
        "the default liveness probe renders with the Service off",
        bool(main.get("livenessProbe")),
    )

    env_map = {
        item.get("name"): item.get("value")
        for item in (main.get("env") or [])
        if isinstance(item, dict)
    }
    checker.check(
        "an enabled probe fixes the bind off loopback on its own",
        env_map.get("ZEROCLAW_gateway__host") not in (None, "", "127.0.0.1", "localhost"),
        f"ZEROCLAW_gateway__host={env_map.get('ZEROCLAW_gateway__host')!r}",
    )


def reduce_floor(constraint: str) -> tuple[int, int, int] | None:
    """Reduce a `kubeVersion` constraint to the floor it names, or None.

    Only a lower bound is meaningful here, and only two spellings of one are
    read: `>=X.Y.Z…` and a bare or range-start `X.Y.Z` (a hyphen range like
    `1.31.0 - 1.33.0` names its floor first). Everything else — an upper bound
    (`<1.33.0-0`), an exclusive floor (`>1.31.0`) — returns None on purpose, and
    the caller reports it. A constraint this check cannot read must fail, not be
    guessed at: guessing is how the chart came to claim 1.28 while the library
    that renders it declared 1.31.
    """
    stripped = constraint.strip()
    match = re.match(r"^>=\s*v?(\d+)\.(\d+)\.(\d+)", stripped)
    if not match:
        match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)(?:\s*-\s*[^-]+)?$", stripped)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def parse_kube_floor(declared: object, source: str, checker: Checker) -> tuple[int, int, int] | None:
    if not declared:
        checker.check(f"{source} declares a kubeVersion", False, "none declared")
        return None
    floor = reduce_floor(str(declared))
    checker.check(
        f"{source} kubeVersion declares a floor this check can read",
        floor is not None,
        f"{declared!r} has no lower bound to read — extend reduce_floor rather "
        "than let the floor go unchecked",
    )
    return floor


def read_kube_floor(path: str, source: str, checker: Checker) -> tuple[int, int, int] | None:
    with open(path, encoding="utf-8") as handle:
        return parse_kube_floor((yaml.safe_load(handle) or {}).get("kubeVersion"), source, checker)


def dependency_floors(
    chart_dir: str, checker: Checker
) -> list[tuple[str, tuple[int, int, int]]]:
    """The vendored dependencies' declared floors, read from the archives
    `helm dependency build` leaves at `charts/<name>-<version>.tgz`.

    Read from the *archive*, not a working copy: that is what the render uses,
    and `Chart.lock` pins it to an exact version and digest, so the input is
    fixed for as long as the lock is.
    """
    with open(f"{chart_dir}/Chart.yaml", encoding="utf-8") as handle:
        dependencies = (yaml.safe_load(handle) or {}).get("dependencies") or []
    floors: list[tuple[str, tuple[int, int, int]]] = []
    for dependency in dependencies:
        name = str((dependency or {}).get("name"))
        archives = sorted(glob.glob(f"{chart_dir}/charts/{name}-*.tgz"))
        checker.check(
            f"the vendored {name} dependency is present",
            bool(archives),
            f"no {name}-*.tgz — run `helm dependency build {chart_dir}` first",
        )
        if not archives:
            continue
        with tarfile.open(archives[-1]) as tarball:
            member = next(
                (
                    candidate
                    for candidate in tarball.getmembers()
                    if candidate.name in (f"{name}/Chart.yaml", "Chart.yaml")
                ),
                None,
            )
            payload = tarball.extractfile(member).read() if member else b""
        floor = parse_kube_floor(
            (yaml.safe_load(payload.decode("utf-8")) or {}).get("kubeVersion")
            if member
            else None,
            f"the vendored {name}",
            checker,
        )
        if floor is not None:
            floors.append((name, floor))
    return floors


def check_kube_floor(chart_dir: str, checker: Checker) -> None:
    """Our declared Kubernetes floor must not sit below the library's.

    This says nothing about whether our number is *right* — the layer above it
    (kubeconform, validating the render at this same floor) is what tests the
    claim. This is a tripwire with one job: a dependency bump that raises the
    library's own floor otherwise leaves our claim silently too low, and this is
    the only place that reads both numbers. It fires on a deliberate lock bump,
    never spontaneously, and it copies nothing — the dependency's number is an
    input to a decision, never the source of ours.
    """
    ours = read_kube_floor(f"{chart_dir}/Chart.yaml", "the chart", checker)
    if ours is None:
        return
    for name, theirs in dependency_floors(chart_dir, checker):
        checker.check(
            f"our kubeVersion floor ({'.'.join(map(str, ours))}) is not below "
            f"{name}'s ({'.'.join(map(str, theirs))})",
            ours >= theirs,
            "decide: raise our floor in Chart.yaml (and KUBERNETES_VERSION in the "
            "workflow), pin or drop the dependency, or record why we knowingly "
            "diverge — do not simply copy theirs",
        )


def check_artifacthub_images(chart_dir: str, checker: Checker) -> None:
    """The Artifact Hub image list must name the images this chart deploys.

    Artifact Hub normally discovers a chart's images by a Helm dry-run install
    of the default values — and that dry run is pinned to Kubernetes 1.29
    (artifacthub/hub, internal/tracker/source/helm/helm.go). This chart requires
    >= 1.31 (`common`'s floor), so the dry run fails before it renders anything
    and Artifact Hub sees zero images: the listing stays at "Not scanned yet".
    The `artifacthub.io/images` annotation is the documented alternative and
    replaces the detection.

    That makes the annotation a third copy of appVersion (next to appVersion
    itself and the rendered tag the contract test above checks). Assert it
    rather than trusting it: both variants' image refs, tagged at appVersion.
    """
    with open(f"{chart_dir}/Chart.yaml", encoding="utf-8") as handle:
        meta = yaml.safe_load(handle) or {}
    app_version = str(meta.get("appVersion"))
    expected = {
        f"{BASIC_REPO}:{app_version}",
        f"{ENHANCED_REPO}:{app_version}",
    }
    raw = (meta.get("annotations") or {}).get("artifacthub.io/images")
    checker.check("Chart.yaml declares artifacthub.io/images", bool(raw))
    declared: object = []
    if raw:
        try:
            declared = yaml.safe_load(raw)
        except yaml.YAMLError as error:
            checker.check("artifacthub.io/images parses as YAML", False, str(error))
            declared = None
    if declared is not None:
        checker.check(
            "artifacthub.io/images parses as a list",
            isinstance(declared, list),
            f"got {type(declared).__name__}",
        )
        if isinstance(declared, list):
            images = {
                str(entry.get("image"))
                for entry in declared
                if isinstance(entry, dict) and entry.get("image")
            }
            checker.check(
                "artifacthub.io/images names both variants at appVersion",
                images == expected,
                f"declared={sorted(images)} expected={sorted(expected)}",
            )


def check_variants(chart_dir: str, release_name: str, checker: Checker) -> None:
    """The `variant` enum: the preset variants resolve the tested image, custom
    honours the deployer's repository and tag, and every misuse is refused.

    Rendered here with `helm template` rather than taken as another argument --
    the same reason `check_tool_shapes` renders its own: an extra required render
    means editing `.github/workflows/`, which agents cannot push. The refusal
    checks are Helm's own values-schema layer: helm-unittest validates the schema
    before a template runs, so "this render must fail" cannot be asserted there.
    The template repeats the rules for `--skip-schema-validation`; the schema is
    the layer a deployer hits first.
    """
    with open(f"{chart_dir}/Chart.yaml", encoding="utf-8") as handle:
        app_version = str((yaml.safe_load(handle) or {}).get("appVersion"))
    with open(f"{chart_dir}/values.yaml", encoding="utf-8") as handle:
        defaults = yaml.safe_load(handle) or {}
    with open(f"{chart_dir}/values.schema.json", encoding="utf-8") as handle:
        schema = json.load(handle) or {}

    checker.check(
        "values.yaml defaults variant to basic",
        defaults.get("variant") == "basic",
        f"variant={defaults.get('variant')!r}",
    )
    image_defaults = defaults.get("image") or {}
    checker.check(
        "the default image.repository and image.tag are empty "
        "(the preset variants own image identity)",
        image_defaults.get("repository") == "" and image_defaults.get("tag") == "",
        f"repository={image_defaults.get('repository')!r} "
        f"tag={image_defaults.get('tag')!r}",
    )
    enum = ((schema.get("properties") or {}).get("variant") or {}).get("enum")
    checker.check(
        "values.schema.json declares the variant enum basic | enhanced | custom",
        enum == ["basic", "enhanced", "custom"],
        f"enum={enum!r}",
    )

    def render(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["helm", "template", release_name, chart_dir, *args],
            capture_output=True,
            text=True,
        )

    def main_container(result: subprocess.CompletedProcess[str]) -> dict | None:
        if result.returncode != 0:
            return None
        manifests = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
        statefulsets = by_kind(manifests, "StatefulSet")
        if len(statefulsets) != 1:
            return None
        pod_spec = spec_of(statefulsets[0]).get("template", {}).get("spec") or {}
        return container(pod_spec, "main")

    # -- the three roads, rendered.
    default = main_container(render())
    checker.check(
        "default render: the basic variant resolves the basic repository at appVersion",
        (default or {}).get("image") == f"{BASIC_REPO}:{app_version}",
        f"got {(default or {}).get('image')!r}",
    )
    enhanced = main_container(render("--set", "variant=enhanced"))
    checker.check(
        "variant: enhanced resolves the enhanced repository at appVersion",
        (enhanced or {}).get("image") == f"{ENHANCED_REPO}:{app_version}",
        f"got {(enhanced or {}).get('image')!r}",
    )
    custom = main_container(
        render(
            "--set", "variant=custom",
            "--set", "image.repository=registry.example.com/own/nilchela",
            "--set", "image.tag=1.2.3",
            "--set", "image.pullPolicy=Always",
        )
    )
    checker.check(
        "variant: custom honours image.repository and image.tag",
        (custom or {}).get("image") == "registry.example.com/own/nilchela:1.2.3",
        f"got {(custom or {}).get('image')!r}",
    )
    checker.check(
        "variant: custom leaves image.pullPolicy free",
        (custom or {}).get("imagePullPolicy") == "Always",
        f"got {(custom or {}).get('imagePullPolicy')!r}",
    )
    custom_default_tag = main_container(
        render(
            "--set", "variant=custom",
            "--set", "image.repository=registry.example.com/own/nilchela",
        )
    )
    checker.check(
        "variant: custom with an empty image.tag defaults to appVersion",
        (custom_default_tag or {}).get("image")
        == f"registry.example.com/own/nilchela:{app_version}",
        f"got {(custom_default_tag or {}).get('image')!r}",
    )

    # -- every misuse must fail at render, before anything is applied.
    refusals = (
        ("an unknown variant", ("--set", "variant=enterprise")),
        (
            "a repository override under basic",
            ("--set", "image.repository=registry.example.com/own/nilchela"),
        ),
        ("a tag override under basic", ("--set", "image.tag=1.2.3")),
        (
            "a repository override under enhanced",
            ("--set", "variant=enhanced", "--set", f"image.repository={BASIC_REPO}"),
        ),
        (
            "a tag override under enhanced",
            ("--set", "variant=enhanced", "--set", "image.tag=1.2.3"),
        ),
        ("custom without a repository", ("--set", "variant=custom")),
    )
    for label, args in refusals:
        result = render(*args)
        checker.check(
            f"render refuses {label}",
            result.returncode != 0,
            "the render succeeded (expected a refusal)",
        )


def init_container_names(manifests: list[dict]) -> list[str]:
    return [
        container.get("name")
        for statefulset in by_kind(manifests, "StatefulSet")
        for container in (
            ((statefulset.get("spec") or {}).get("template") or {}).get("spec") or {}
        ).get("initContainers")
        or []
    ]


def check_fresh_install(
    manifests: list[dict], primary: list[dict], checker: Checker
) -> None:
    """The nested-mount layer, on the one render that declares a nested extra.

    A mount path nested *inside* a chart volume is the shape the chart cannot
    leave to the kubelet. The kubelet creates a missing mount point as root:root,
    and creates it per container — so the directories under an extra mount appear
    only after every init container has exited, by which time the non-recursive
    chown is already past. The chart therefore creates that chain itself, in
    `prepare-mounts`, and this layer holds it to two things: it must name every
    ancestor of every nested path, and it must not mount a nested path — mounting
    one would shadow the directory it is preparing.

    It runs against a dedicated render because the primary render declares no
    extra mount: there `prepare-mounts` is absent, so every assertion below would
    pass for the wrong reason. The fixture behind this render is shared with the
    kind job, which is what makes one definition exercise both layers.

    Assumes a chart volume is a single path segment (`/tools`, `/cache`,
    `/zeroclaw-data`, `/config`): the first segment is the volume root, which the
    chart owns, and the last is the mount point itself, which the kubelet
    creates. Everything between them is the chart's to make.
    """

    def ancestors_of(path: str) -> list[str]:
        parts = [part for part in path.split("/") if part]
        return ["/" + "/".join(parts[:depth]) for depth in range(2, len(parts))]

    statefulsets = by_kind(manifests, "StatefulSet")
    checker.check(
        "the fresh-install render has exactly one StatefulSet",
        len(statefulsets) == 1,
        f"found {len(statefulsets)}",
    )
    if len(statefulsets) != 1:
        return
    spec = (
        (statefulsets[0].get("spec") or {}).get("template") or {}
    ).get("spec") or {}
    main = next(
        (c for c in spec.get("containers") or [] if c.get("name") == "main"), None
    )
    if main is None:
        checker.check("the fresh-install render has a main container", False)
        return

    chart_paths = (TOOLS_PATH, CONFIG_PATH, CACHE_PATH, DATA_PATH)
    nested = sorted(
        mount.get("mountPath")
        for mount in main.get("volumeMounts") or []
        if isinstance(mount.get("mountPath"), str)
        and any(
            str(mount["mountPath"]).startswith(f"{path}/") for path in chart_paths
        )
    )
    checker.check(
        "the fixture declares a mount nested inside a chart volume",
        bool(nested),
        "tests/fresh-install-values.yaml must declare one — without it this layer "
        "passes for the wrong reason",
    )
    if not nested:
        return

    prepare = next(
        (
            c
            for c in spec.get("initContainers") or []
            if c.get("name") == "prepare-mounts"
        ),
        None,
    )
    checker.check("a prepare-mounts init container is rendered", prepare is not None)
    checker.check(
        "the primary render, which declares no extra mount, renders no "
        "prepare-mounts",
        "prepare-mounts" not in init_container_names(primary),
    )
    if prepare is None:
        return

    script = " ".join(str(token) for token in prepare.get("command") or [])
    script = f"{script} {' '.join(str(token) for token in prepare.get('args') or [])}"
    for ancestor in sorted({a for path in nested for a in ancestors_of(path)}):
        checker.check(
            f"prepare-mounts creates {ancestor}",
            ancestor in script,
            f"the script does not name {ancestor}",
        )
    mounted = {mount.get("mountPath") for mount in prepare.get("volumeMounts") or []}
    for path in nested:
        checker.check(
            f"prepare-mounts does not mount the nested path {path}",
            path not in mounted,
            "mounting a nested path here would shadow the directory being prepared",
        )
    checker.check(
        "prepare-mounts runs as root, which the chown requires",
        (prepare.get("securityContext") or {}).get("runAsUser") == 0,
        f"securityContext={prepare.get('securityContext')!r}",
    )

    # -- the deployer's extras are routed to the agent container alone, and the
    # migration container is in the same pod. Nothing else asserts that it stays
    # out: a refactor of `volumes.extra` from `advancedMounts.main.main` to
    # `globalMounts` would hand a deployer's credential to every init container
    # and the rest of this suite would stay green. Checked here rather than in the
    # primary render because this is the only render that declares an extra — in
    # the primary it would pass for want of anything to find.
    migrate_init = container(spec, "config-migrate", init=True)
    if migrate_init is not None:
        extra_names = {
            volume.get("name")
            for volume in spec.get("volumes") or []
            if volume.get("name") not in ("tools", "cache", "data", "config")
        }
        checker.check(
            "the fixture declares an extra volume for that check to keep out",
            bool(extra_names),
            "an empty set would make the assertion below vacuous",
        )
        carried = {
            mount.get("name") for mount in migrate_init.get("volumeMounts") or []
        }
        checker.check(
            "config-migrate carries none of the deployer's extra volumes",
            not (carried & extra_names),
            f"extras to keep out: {sorted(extra_names)}; config-migrate carries "
            f"{sorted(carried)}",
        )
    emptydirs = sorted(
        volume.get("name") for volume in spec.get("volumes") or [] if "emptyDir" in volume
    )
    checker.check(
        "the fixture backs its volumes with emptyDir, so the kind job needs no "
        "storage provisioner",
        bool(emptydirs),
        f"emptyDir volumes: {emptydirs}",
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rendered", help="output of `helm template`")
    # All three variant renders are required. A layer whose input is optional is a
    # layer that silently stops running — which is what this file's own header
    # records happening to the first two, and what would happen to the third if a
    # workflow edit dropped its render step.
    parser.add_argument(
        "--toolenv-render",
        required=True,
        help="a second render made with `mise.env` set, for the [env] mapping",
    )
    parser.add_argument(
        "--probes-render",
        required=True,
        help="a third render made with a probe enabled and the Service disabled",
    )
    parser.add_argument(
        "--fresh-install-render",
        required=True,
        help=(
            "a fourth render of tests/fresh-install-values.yaml — the only input "
            "that declares a mount nested inside a chart volume"
        ),
    )
    parser.add_argument("--chart-dir", default="charts/nilchela")
    parser.add_argument("--release-name", default="nilchela")
    parser.add_argument(
        "--repo-root",
        default=None,
        help=(
            "where the root LICENSE-MIT / LICENSE-APACHE / NOTICE live "
            "(default: derived from --chart-dir)"
        ),
    )
    args = parser.parse_args(argv)
    repo_root = args.repo_root or os.path.dirname(
        os.path.dirname(os.path.abspath(args.chart_dir))
    )

    print(f"chart contract: {args.chart_dir} -> {args.rendered}\n")
    checker = Checker()
    print(f"licence integrity: {args.chart_dir} <-> {repo_root}")
    check_licenses(repo_root, args.chart_dir, checker)
    print("licence integrity: packaged artifact")
    check_packaged_licenses(repo_root, args.chart_dir, checker)
    print()
    primary = load_manifests(args.rendered)
    run_checks(primary, args.chart_dir, checker)
    print("mise.tools entry shapes: rendered here\n")
    check_tool_shapes(args.chart_dir, args.release_name, checker)
    print(f"mise.env mapping: {args.toolenv_render}\n")
    check_toolenv(load_manifests(args.toolenv_render), checker)
    print(f"probes: {args.probes_render}\n")
    check_probes(load_manifests(args.probes_render), checker)
    print(f"fresh install: {args.fresh_install_render}\n")
    check_fresh_install(load_manifests(args.fresh_install_render), primary, checker)
    print(f"kubernetes floor: {args.chart_dir}\n")
    check_kube_floor(args.chart_dir, checker)
    print(f"artifact hub images: {args.chart_dir}\n")
    check_artifacthub_images(args.chart_dir, checker)
    print(f"variant: {args.chart_dir}\n")
    check_variants(args.chart_dir, args.release_name, checker)
    return checker.report()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
