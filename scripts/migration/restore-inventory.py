#!/usr/bin/env python3
"""Project Kubernetes storage and backup metadata into a sanitized inventory."""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import re
import subprocess
import sys

LIST_PATHS = {
    "pvcs": "/api/v1/persistentvolumeclaims",
    "pvs": "/api/v1/persistentvolumes",
    "pods": "/api/v1/pods",
    "sources": "/apis/volsync.backube/v1alpha1/replicationsources",
    "destinations": "/apis/volsync.backube/v1alpha1/replicationdestinations",
    "clusters": "/apis/postgresql.cnpg.io/v1/clusters",
    "backups": "/apis/postgresql.cnpg.io/v1/backups",
    "scheduled_backups": "/apis/postgresql.cnpg.io/v1/scheduledbackups",
    "object_stores": "/apis/barmancloud.cnpg.io/v1/objectstores",
    "longhorn_backups": "/apis/longhorn.io/v1beta2/backups",
    "longhorn_backup_volumes": "/apis/longhorn.io/v1beta2/backupvolumes",
    "longhorn_backup_targets": "/apis/longhorn.io/v1beta2/backuptargets",
}

MEDIA = frozenset("emby flaresolverr immich jellyfin lidarr nzbget ombi prowlarr qbittorrent radarr recyclarr sonarr".split())
OBSERVABILITY = frozenset("alloy gatus grafana headlamp kromgo kube-prometheus-stack loki truenas-exporter unpoller".split())
BARMAN = "barman-cloud.cloudnative-pg.io"


def target_namespace(namespace):
    if namespace in MEDIA:
        return "media"
    if namespace in OBSERVABILITY:
        return "observability"
    if namespace == "home-assistant":
        return "smarthome"
    return namespace


def match(pattern, value):
    return value if isinstance(value, str) and re.fullmatch(pattern, value, flags=re.ASCII) else None


def name_ref(value):
    return match(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", value)


def date_time(value):
    return match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", value)


def image_without_registry(value):
    if not isinstance(value, str):
        return None
    first, _, rest = value.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost" or first.startswith("[")):
        value = rest
    return match(r"(?:[a-z0-9._-]+/)*[a-z0-9._-]+(?::[A-Za-z0-9_.-]{1,128})?(?:@sha256:[0-9a-f]{64})?", value)


def meta(obj):
    return obj.get("metadata", {})


def spec(obj):
    return obj.get("spec", {})


def status(obj):
    return obj.get("status", {})


def identity(obj):
    namespace, name = meta(obj)["namespace"], meta(obj)["name"]
    return {"namespace": namespace, "target_namespace": target_namespace(namespace), "name": name}


def rows(items):
    return sorted(items, key=lambda row: (row["namespace"], row["name"]))


def volsync(obj, claim_key):
    restic = spec(obj).get("restic", {})
    return {
        **identity(obj), "claim": name_ref(spec(obj).get("sourcePVC") if claim_key == "source" else restic.get("destinationPVC")),
        "repository_secret_ref": name_ref(restic.get("repository")),
        "copy_method": restic.get("copyMethod") if restic.get("copyMethod") in ("Direct", "Clone", "Snapshot") else None,
        "last_sync": date_time(status(obj).get("lastSyncTime")),
    }


def catalog_ref(plugin, namespace, stores):
    parameters = plugin.get("parameters", {})
    store_ref = name_ref(parameters.get("barmanObjectName"))
    configuration = spec(stores.get((namespace, store_ref), {})).get("configuration", {})
    destination = match(r"s3://[a-z0-9][a-z0-9.-]{1,61}/" + re.escape(namespace) + r"/cnpg", configuration.get("destinationPath"))
    return {"object_store_ref": store_ref, "server_name": name_ref(parameters.get("serverName")), "destination_path": destination}


def backup_record(obj):
    observed = status(obj)
    return {
        "name": meta(obj)["name"], "backup_id": match(r"[0-9]{8}T[0-9]{6}", observed.get("backupId")),
        "phase": match(r"completed|failed|running|pending|started|finalizing|walArchivingFailing", observed.get("phase")),
        "started_at": date_time(observed.get("startedAt")), "stopped_at": date_time(observed.get("stoppedAt")),
        "created_at": date_time(meta(obj).get("creationTimestamp")),
        "major_version": observed.get("majorVersion") if type(observed.get("majorVersion")) is int else None,
        "method": match(r"plugin|barmanObjectStore|volumeSnapshot", spec(obj).get("method")),
        "barman_plugin": spec(obj).get("pluginConfiguration", {}).get("name") == BARMAN,
    }


def cnpg(resources):
    stores = {(meta(x)["namespace"], meta(x)["name"]): x for x in resources.get("object_stores", [])}
    backups = defaultdict(list)
    for backup in resources.get("backups", []):
        backups[meta(backup)["namespace"], spec(backup).get("cluster", {}).get("name")].append(backup_record(backup))
    schedules = defaultdict(list)
    for schedule in resources.get("scheduled_backups", []):
        schedules[meta(schedule)["namespace"], spec(schedule).get("cluster", {}).get("name")].append({
            "name": meta(schedule)["name"], "suspended": spec(schedule).get("suspend") is True,
        })
    clusters = []
    for obj in resources.get("clusters", []):
        namespace, name = meta(obj)["namespace"], meta(obj)["name"]
        observed = status(obj)
        plugin = next((x for x in spec(obj).get("plugins", []) if x.get("name") == BARMAN), None)
        recovery_source = spec(obj).get("bootstrap", {}).get("recovery", {}).get("source")
        external = next((x["plugin"] for x in spec(obj).get("externalClusters", [])
                         if x.get("name") == recovery_source and x.get("plugin", {}).get("name") == BARMAN), None)
        records = backups[namespace, name]
        conditions = {x.get("type"): x.get("status") for x in observed.get("conditions", [])}
        clusters.append({
            **identity(obj), "image": image_without_registry(spec(obj).get("imageName")),
            "reported_image": image_without_registry(observed.get("image")),
            "hibernated_annotation": meta(obj).get("annotations", {}).get("cnpg.io/hibernation") == "on",
            "ready": match(r"True|False|Unknown", conditions.get("Ready")),
            "continuous_archiving": match(r"True|False|Unknown", conditions.get("ContinuousArchiving")),
            "last_backup_succeeded_condition": match(r"True|False|Unknown", conditions.get("LastBackupSucceeded")),
            "plugin_reconciliation_error": observed.get("phase") == "Cluster cannot proceed to reconciliation due to an error while interacting with plugins",
            "cluster_reported_last_success": date_time(observed.get("lastSuccessfulBackup")),
            "cluster_reported_first_recoverability": date_time(observed.get("firstRecoverabilityPoint")),
            "barman": catalog_ref(plugin, namespace, stores) if plugin is not None else None,
            "configured_recovery": catalog_ref(external, namespace, stores) if external is not None else None,
            "scheduled_backups": sorted(schedules[namespace, name], key=lambda x: x["name"]),
            "backup_resource_count": len(records),
            "latest_backup": max(records, key=lambda x: (x["created_at"] or x["started_at"] or "", x["name"]), default=None),
            "latest_completed_backup": max((x for x in records if x["phase"] == "completed" and x["stopped_at"]),
                                           key=lambda x: (x["stopped_at"], x["name"]), default=None),
        })
    return rows(clusters)


def build(resources):
    """Take API lists in memory; return only explicitly projected metadata."""
    pvs = {meta(pv)["name"]: spec(pv) for pv in resources.get("pvs", [])}
    sources = rows(volsync(obj, "source") for obj in resources.get("sources", []))
    sources_by_claim = defaultdict(list)
    for row in sources:
        sources_by_claim[row["namespace"], row["claim"]].append(row["name"])
    claims = []
    for claim in resources.get("pvcs", []):
        namespace, name = meta(claim)["namespace"], meta(claim)["name"]
        pvc = spec(claim)
        pv = pvs.get(pvc.get("volumeName"), {})
        owners = {owner.get("kind") for owner in meta(claim).get("ownerReferences", [])}
        if owners & {"ReplicationSource", "ReplicationDestination"}:
            kind = "volsync_helper"
        elif "Cluster" in owners:
            kind = "cnpg_managed"
        else:
            kind = "application_or_unclassified"
        driver = name_ref(pv.get("csi", {}).get("driver")) or next((kind for kind in ("nfs", "local", "hostPath") if kind in pv), None)
        claims.append({
            **identity(claim), "kind": kind, "storage_class": name_ref(pvc.get("storageClassName")),
            "requested": match(r"[0-9]+(?:\.[0-9]+)?(?:[EPTGMKkmun]|[EPTGMK]i|[eE][+-]?[0-9]+)?", pvc.get("resources", {}).get("requests", {}).get("storage")),
            "phase": match(r"Bound|Pending|Lost", status(claim).get("phase")), "driver": driver,
            "reclaim_policy": match(r"Delete|Retain|Recycle", pv.get("persistentVolumeReclaimPolicy")),
            "volsync_sources": sources_by_claim[namespace, name],
        })
    return {
        "claims": rows(claims), "volsync_sources": sources,
        "volsync_destinations": rows(volsync(obj, "destination") for obj in resources.get("destinations", [])),
        "cnpg_clusters": cnpg(resources),
        "external_mounts": external_mounts(resources.get("pods", [])),
        "longhorn_backups": {
            "backup_count": len(resources.get("longhorn_backups", [])),
            "backup_volume_count": len(resources.get("longhorn_backup_volumes", [])),
            "targets": rows({**identity(obj), "configured": bool(spec(obj).get("backupTargetURL")),
                             "available": status(obj).get("available") is True}
                            for obj in resources.get("longhorn_backup_targets", [])),
        },
    }


def external_mounts(pods):
    mounts = set()
    for pod in pods:
        namespace = meta(pod)["namespace"]
        for vol in spec(pod).get("volumes", []):
            name = name_ref(vol.get("name"))
            if name and vol.get("nfs"):
                mounts.add((namespace, name, "nfs"))
            if name and vol.get("hostPath", {}).get("path", "").startswith("/dev/"):
                mounts.add((namespace, name, "host_device"))
    return [{"namespace": ns, "target_namespace": target_namespace(ns), "name": name, "type": kind}
            for ns, name, kind in sorted(mounts)]


def get_items(context, path):
    proc = subprocess.run(
        ["kubectl", f"--context={context}", "--request-timeout=20s", "get", "--raw", path],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25, check=True,
    )
    result = json.loads(proc.stdout)
    if not isinstance(result, dict) or result.get("metadata", {}).get("continue"):
        raise ValueError("unexpected or partial list")
    items = result.get("items")
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("missing item list")
    return items


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="Source cluster kubeconfig context (not emitted)")
    args = parser.parse_args()
    resources = {}
    for label, path in LIST_PATHS.items():
        try:
            resources[label] = get_items(args.context, path)
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
            print(f"Inventory incomplete: {label} GET failed or returned an invalid/partial list. No report emitted.", file=sys.stderr)
            return 1
    try:
        report = build(resources)
    except (AttributeError, KeyError, TypeError, ValueError):
        print("Inventory incomplete: unexpected resource structure. No report emitted.", file=sys.stderr)
        return 1
    report["schema_version"] = 1
    report["collected_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
