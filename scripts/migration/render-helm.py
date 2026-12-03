# /// script
# requires-python = ">=3.10"
# dependencies = ["PyYAML==6.0.4"]
# ///
"""Render pinned target HelmReleases offline with synthetic substitutions and secrets.

No kubeconfig, live lookups or real valuesFrom Secrets are used. Network access
is only for retrieving pinned chart packages. Output is restricted to counts
and, optionally, Service identities and exposed port numbers for route checks.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[2]
VAR = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?::-[^}]*)?\}")


class HelmLoader(yaml.SafeLoader):
    pass


HelmLoader.add_constructor("tag:yaml.org,2002:value", HelmLoader.construct_scalar)


def documents(text):
    return [doc for doc in yaml.load_all(text, Loader=HelmLoader) if isinstance(doc, dict)]


def helm_args(spec, namespace, sources):
    if "chartRef" in spec:
        ref = spec["chartRef"]
        source = sources[ref.get("namespace", namespace), ref["name"]]
        return [source["url"], "--version", source["ref"]["tag"]]
    chart = spec["chart"]["spec"]
    ref = chart["sourceRef"]
    url = sources[ref.get("namespace", namespace), ref["name"]]["url"]
    location = [url.rstrip("/") + "/" + chart["chart"]] if url.startswith("oci://") else [chart["chart"], "--repo", url]
    return location + ["--version", chart["version"]]


def fixture_values(value, settings):
    if isinstance(value, str):
        return VAR.sub(lambda m: settings.get(m[1], f"fixture-{m[1].lower().replace('_', '-')}.example.invalid"), value)
    if isinstance(value, list):
        return [fixture_values(item, settings) for item in value]
    if isinstance(value, dict):
        return {fixture_values(key, settings): fixture_values(item, settings) for key, item in value.items()}
    return value


def nested_set(values, key, value):
    *parents, last = key.split(".")
    for parent in parents:
        values = values.setdefault(parent, {})
    values[last] = value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helm", default="helm")
    parser.add_argument("--services-out", type=Path, help="new output file outside the GitOps tree")
    args = parser.parse_args()
    if args.services_out and (args.services_out.exists() or args.services_out.resolve().is_relative_to(ROOT)):
        parser.error("--services-out must be a new file outside the GitOps tree")
    kube = ROOT / "kubernetes"
    settings = documents((kube / "config/cluster-secrets.sops.yaml.example").read_text())[0]["stringData"]
    settings.update(S3_ENDPOINT="https://s3.example.invalid", S3_BUCKET="offline-validation")
    for label in ("DOWNLOADS", "MOVIES", "MUSIC", "SERIES"):
        settings[label + "_MOUNT_PATH"] = "/fixture/" + label.lower()
        settings[label + "_PATH"] = "/fixture/nas/" + label.lower()
    settings["IMMICH_LIBRARY_PATH"] = "/fixture/nas/immich"
    sources = {}
    for path in (kube / "repositories").rglob("*.yaml"):
        if path.name == "kustomization.yaml":
            continue
        for doc in documents(path.read_text()):
            m = doc["metadata"]
            sources[m["namespace"], m["name"]] = doc["spec"]
    inventory = documents((ROOT / "talos/clustertool.yaml").read_text())[0]
    releases = [doc for path in (kube / "apps").rglob("helm-release.yaml") for doc in documents(path.read_text())]

    def render(rel):
        name, namespace = rel["metadata"]["name"], rel["metadata"]["namespace"]
        spec = rel["spec"]
        ns = spec.get("targetNamespace", namespace)
        values = fixture_values(spec.get("values", {}), settings)
        for ref in spec.get("valuesFrom", []):
            if "targetPath" not in ref:
                raise ValueError(f"{name}: no fixture for whole-file valuesFrom {ref['name']}")
            nested_set(values, ref["targetPath"], "synthetic-offline-template-only")
        identity = f"{ns}/{name}"
        command = [args.helm, "template", spec.get("releaseName", name)] + helm_args(spec, namespace, sources)
        command += ["--namespace", ns, "--kube-version", inventory["kubernetesVersion"].lstrip("v"),
                    "--include-crds", "--api-versions", "monitoring.coreos.com/v1",
                    "--api-versions", "barmancloud.cnpg.io/v1/ObjectStore", "-f", "-"]
        env = {k: os.environ[k] for k in ("HOME", "PATH", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE") if k in os.environ}
        with tempfile.TemporaryDirectory() as temp:
            env["KUBECONFIG"] = temp + "/no-kubeconfig"
            env["HELM_REPOSITORY_CACHE"] = temp + "/repositories"
            proc = subprocess.run(command, env=env, input=yaml.safe_dump(values), capture_output=True, text=True, timeout=90)
            if proc.returncode:
                return identity, [], proc.stderr.strip()
            manifest = proc.stdout
            for renderer in spec.get("postRenderers", []):
                config = {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                          **renderer["kustomize"], "resources": ["release.yaml"]}
                path = Path(temp)
                (path / "kustomization.yaml").write_text(yaml.safe_dump(config))
                (path / "release.yaml").write_text(manifest)
                proc = subprocess.run(["kubectl", "kustomize", temp], env=env,
                                      capture_output=True, text=True, timeout=20)
                if proc.returncode:
                    return identity, [], proc.stderr.strip()
                manifest = proc.stdout
        return identity, documents(manifest), None

    summary = Counter()
    services = []
    clusters = []
    failures = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, docs, error in sorted(pool.map(render, releases)):
            if error is not None:
                failures.append((name, error))
                continue
            summary["releases"] += 1
            summary["resources"] += len(docs)
            ns = name.split("/", 1)[0]
            for doc in docs:
                kind = doc.get("kind")
                if kind == "Cluster" and doc.get("apiVersion", "").startswith("postgresql.cnpg.io/"):
                    clusters.append((name, doc))
                if kind in {"ReplicationSource", "ScheduledBackup", "Backup", "NetworkAttachmentDefinition",
                            "Ingress", "HTTPRoute", "TLSRoute", "ListenerSet"}:
                    failures.append((name, f"unexpected {kind}"))
                if kind == "ReplicationDestination":
                    summary["restore_destinations"] += 1
                if kind == "Service":
                    m = doc["metadata"]
                    service_spec = doc["spec"]
                    services.append({
                        "apiVersion": "v1", "kind": "Service",
                        "metadata": {"name": m["name"], "namespace": m.get("namespace", ns)},
                        "spec": {"type": service_spec.get("type", "ClusterIP"),
                                 "selector": service_spec.get("selector", {}),
                                 "ports": [{key: port[key] for key in ("port", "protocol", "appProtocol")
                                            if key in port} for port in service_spec.get("ports", [])]},
                    })
    for name, db in clusters:
        spec = db["spec"]
        if spec.get("instances") != 1:
            failures.append((name, "CNPG must use one instance"))
        if "recovery" not in spec.get("bootstrap", {}):
            failures.append((name, "CNPG must use recovery rather than an empty database"))
        if spec.get("backup") or any(p.get("isWALArchiver") for p in spec.get("plugins", [])):
            failures.append((name, "unexpected CNPG backup or WAL writer"))
    if len(clusters) != 9:
        failures.append(("CNPG", f"expected nine clusters, rendered {len(clusters)}"))
    if summary["restore_destinations"] != 26:
        failures.append(("VolSync", f"expected 26 destinations, rendered {summary['restore_destinations']}"))
    print(f"Rendered {summary['releases']}/{len(releases)} chart pins; {summary['resources']} resources, {len(clusters)} CNPG clusters, {summary['restore_destinations']} VolSync destinations")
    for name, error in failures:
        print(f"{name}: {error}")
    if failures:
        return 1
    if args.services_out:
        with args.services_out.open("x") as out:
            yaml.safe_dump_all(services, out, sort_keys=False)
        print(f"Wrote {len(services)} projected Service identities to {args.services_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
