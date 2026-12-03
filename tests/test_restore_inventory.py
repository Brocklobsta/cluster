"""Behavior tests for the read-only migration inventory."""
import importlib.util
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/migration/restore-inventory.py"


def load_inventory():
    spec = importlib.util.spec_from_file_location("restore_inventory", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RestoreInventoryTests(unittest.TestCase):
    def test_projects_pvc_and_pv_with_target_namespace_without_host_details(self):
        pvc = {
            "metadata": {"namespace": "jellyfin", "name": "jellyfin-config", "annotations": {"note": "DO_NOT_PRINT"}},
            "spec": {"volumeName": "pv-opaque", "storageClassName": "longhorn", "resources": {"requests": {"storage": "5Gi"}}},
            "status": {"phase": "Bound"},
        }
        pv = {
            "metadata": {"name": "pv-opaque"},
            "spec": {"persistentVolumeReclaimPolicy": "Delete", "csi": {"driver": "driver.longhorn.io", "volumeHandle": "DO_NOT_PRINT"}},
        }
        inventory = load_inventory().build({"pvcs": [pvc], "pvs": [pv]})
        self.assertEqual(inventory["claims"], [{
            "namespace": "jellyfin", "target_namespace": "media", "name": "jellyfin-config", "kind": "application_or_unclassified",
            "storage_class": "longhorn", "requested": "5Gi", "phase": "Bound", "driver": "driver.longhorn.io", "reclaim_policy": "Delete",
            "volsync_sources": [],
        }])
        self.assertNotIn("DO_NOT_PRINT", str(inventory))
        self.assertNotIn("pv-opaque", str(inventory))

    def test_only_sources_link_to_claims_and_destinations_are_not_backups(self):
        def obj(name, namespace="home-assistant", **fields):
            return {"metadata": {"name": name, "namespace": namespace}, **fields}
        source = obj("config-src", spec={"sourcePVC": "config", "restic": {"repository": "repo", "copyMethod": "Snapshot"}}, status={"lastSyncTime": "2026-12-02T00:00:00Z", "message": "DO_NOT_PRINT"})
        destination = obj("config-dst", spec={"restic": {"repository": "repo", "destinationPVC": "config"}}, status={"lastSyncTime": "2026-08-02T00:00:00Z"})
        cache = obj("cache")
        cache["metadata"]["ownerReferences"] = [{"kind": "ReplicationDestination"}]
        report = load_inventory().build({"pvcs": [obj("config"), cache, obj("config", "other")], "sources": [source], "destinations": [destination]})
        claims = {(x["namespace"], x["name"]): x for x in report["claims"]}
        self.assertEqual(claims["home-assistant", "config"]["volsync_sources"], ["config-src"])
        self.assertEqual(claims["other", "config"]["volsync_sources"], [])
        self.assertEqual(claims["home-assistant", "cache"]["kind"], "volsync_helper")
        self.assertEqual(report["volsync_sources"][0]["last_sync"], "2026-12-02T00:00:00Z")
        self.assertEqual(report["volsync_sources"][0]["repository_secret_ref"], "repo")
        self.assertEqual(report["volsync_destinations"][0]["last_sync"], "2026-08-02T00:00:00Z")
        self.assertNotIn("DO_NOT_PRINT", str(report))

    def test_cnpg_uses_namespace_and_cluster_ref_to_link_completed_backup_and_store(self):
        def obj(name, namespace="immich", **fields):
            return {"metadata": {"name": name, "namespace": namespace}, **fields}
        plugin = "barman-cloud.cloudnative-pg.io"
        db = obj("db", spec={"imageName": "registry.internal/example/image:18@sha256:" + "a" * 64, "plugins": [{"name": plugin, "parameters": {"barmanObjectName": "store", "serverName": "original-pg18"}}]}, status={"conditions": [{"type": "Ready", "status": "False", "message": "DO_NOT_PRINT"}]})
        db["metadata"]["annotations"] = {"cnpg.io/hibernation": "on"}
        store = obj("store", spec={"configuration": {"destinationPath": "s3://bucket/immich/cnpg", "endpointURL": "https://DO_NOT_PRINT", "s3Credentials": {"sessionToken": "DO_NOT_PRINT"}}})
        def backup(name, phase, when, namespace="immich", cluster="db"):
            return obj(name, namespace, spec={"cluster": {"name": cluster}, "method": "plugin", "pluginConfiguration": {"name": plugin}}, status={"phase": phase, "startedAt": when, "stoppedAt": when, "majorVersion": 18, "backupId": "20260101T000000"})
        old = "2026-01-01T00:00:00Z"
        new = "2026-01-02T00:00:00Z"
        report = load_inventory().build({"clusters": [db], "object_stores": [store], "backups": [backup("older", "completed", old), backup("newer", "failed", new), backup("different-ns", "completed", new, "other"), backup("different-db", "completed", new, cluster="db2")]})
        observed = report["cnpg_clusters"][0]
        self.assertEqual(observed["target_namespace"], "media")
        self.assertTrue(observed["hibernated_annotation"])
        self.assertEqual(observed["latest_completed_backup"]["name"], "older")
        self.assertEqual(observed["latest_completed_backup"]["major_version"], 18)
        self.assertEqual(observed["latest_backup"]["name"], "newer")
        self.assertEqual(observed["barman"]["destination_path"], "s3://bucket/immich/cnpg")
        self.assertEqual(observed["barman"]["server_name"], "original-pg18")
        self.assertEqual(observed["image"], "example/image:18@sha256:" + "a" * 64)
        self.assertNotIn("registry.internal", str(report))
        self.assertNotIn("DO_NOT_PRINT", str(report))

    def fixture_invocation(self, kubectl_behavior="ok"):
        with tempfile.TemporaryDirectory() as work:
            kubectl = Path(work) / "kubectl"
            calls = Path(work) / "calls.jsonl"
            kubectl.write_text(f"#!{sys.executable}\n" + '''
import json, os, sys
args = sys.argv[1:]
with open(os.environ["KUBECTL_CALLS"], "a") as output:
    print(json.dumps(args), file=output)
if args[-1] == "/api/v1/persistentvolumes":
    if os.environ["FAKE_BEHAVIOR"] == "denied":
        print("DO_NOT_PRINT: denied at some.internal", file=sys.stderr)
        sys.exit(1)
    if os.environ["FAKE_BEHAVIOR"] == "continued":
        print(json.dumps({"items": [], "metadata": {"continue": "DO_NOT_PRINT"}}))
        sys.exit(0)
data = []
if args[-1] == "/api/v1/pods":
    data = [{"metadata": {"namespace": "immich", "name": "immich-abc"},
             "spec": {"nodeName": "DO_NOT_PRINT", "volumes": [{"name": "library", "nfs": {"server": "DO_NOT_PRINT", "path": "/DO_NOT_PRINT"}}]}}]
print(json.dumps({"kind": "List", "items": data}))
''', encoding="utf-8")
            kubectl.chmod(0o700)
            env = dict(os.environ, PATH=work + os.pathsep + os.environ["PATH"], KUBECTL_CALLS=str(calls), FAKE_BEHAVIOR=kubectl_behavior)
            run = subprocess.run([sys.executable, str(SCRIPT), "--context", "source-fixture"], env=env, capture_output=True, text=True, timeout=20)
            return run, [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def test_cli_only_issues_allowlisted_gets_and_omits_mount_hosts(self):
        run, calls = self.fixture_invocation()
        self.assertEqual(run.returncode, 0, run.stderr)
        expected = {
            "/api/v1/persistentvolumeclaims", "/api/v1/persistentvolumes", "/api/v1/pods",
            "/apis/volsync.backube/v1alpha1/replicationsources", "/apis/volsync.backube/v1alpha1/replicationdestinations",
            "/apis/postgresql.cnpg.io/v1/clusters", "/apis/postgresql.cnpg.io/v1/backups", "/apis/postgresql.cnpg.io/v1/scheduledbackups",
            "/apis/barmancloud.cnpg.io/v1/objectstores", "/apis/longhorn.io/v1beta2/backups", "/apis/longhorn.io/v1beta2/backupvolumes", "/apis/longhorn.io/v1beta2/backuptargets",
        }
        self.assertEqual(len(calls), len(expected))
        self.assertEqual({args[-1] for args in calls}, expected)
        for args in calls:
            self.assertEqual(args[:-1], ["--context=source-fixture", "--request-timeout=20s", "get", "--raw"])
        report = json.loads(run.stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["external_mounts"], [{"namespace": "immich", "target_namespace": "media", "name": "library", "type": "nfs"}])
        self.assertEqual(report["longhorn_backups"]["backup_count"], 0)
        self.assertNotIn("DO_NOT_PRINT", run.stdout + run.stderr)
        self.assertNotIn("source-fixture", run.stdout)

    def test_cli_fails_closed_on_denied_or_paginated_list(self):
        for behavior in ("denied", "continued"):
            with self.subTest(behavior=behavior):
                run, _ = self.fixture_invocation(behavior)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, "")
                self.assertIn("pvs", run.stderr)
                self.assertNotIn("DO_NOT_PRINT", run.stderr)
                self.assertNotIn("some.internal", run.stderr)


if __name__ == "__main__":
    unittest.main()
