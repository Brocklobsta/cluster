# /// script
# requires-python = ">=3.10"
# dependencies = ["PyYAML==6.0.4"]
# ///
"""Render the v5 foundation offline; run with uv run tests/validate-clustertool-v5.py."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
BRANCH = "refs/heads/feat/clustertool-v5-single-node"


class Foundation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (ROOT / "talos/clustertool.yaml").is_file():
            raise AssertionError("Missing the native v5 Talos inventory")
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.work = Path(scratch.name)
        shutil.copytree(ROOT / "kubernetes", cls.work / "kubernetes")
        config = cls.work / "kubernetes/config"
        shutil.copyfile(config / "cluster-secrets.sops.yaml.example", config / "cluster-secrets.sops.yaml")
        cls.entry = cls.render("kubernetes/flux-entry")
        cls.config = cls.render("kubernetes/config")
        cls.sources = cls.render("kubernetes/repositories")
        cls.apps = cls.render("kubernetes/apps")
        cls.leaves = {
            obj["metadata"]["name"]: cls.render(obj["spec"]["path"])
            for obj in cls.apps if obj["kind"] == "Kustomization"
        }
        cls.releases = {
            obj["metadata"]["name"]: obj
            for manifests in cls.leaves.values() for obj in manifests if obj["kind"] == "HelmRelease"
        }
        cls.inventory = yaml.safe_load((ROOT / "talos/clustertool.yaml").read_text())

    @classmethod
    def render(cls, relative_path):
        proc = subprocess.run(
            ["kubectl", "kustomize", str(cls.work / relative_path)],
            env={**os.environ, "KUBECONFIG": str(cls.work / "no-kubeconfig")},
            check=True, capture_output=True, text=True,
        )
        return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]

    def test_only_the_migration_branch_is_synced(self):
        sync = self.releases["flux-instance"]["spec"]["values"]["instance"]["sync"]
        self.assertEqual(sync["ref"], BRANCH)
        self.assertEqual(sync["path"], "kubernetes/flux-entry")
        self.assertEqual(sync["url"], "${GIT_REPOSITORY}")
        self.assertEqual(sync["name"], "cluster")

    def test_real_config_and_namespaces_precede_apps(self):
        entries = {doc["metadata"]["name"]: doc["spec"] for doc in self.entry}
        self.assertEqual(set(entries), {"flux-entry-config", "flux-entry-repos", "flux-entry-apps"})
        self.assertEqual(entries["flux-entry-apps"]["dependsOn"], [
            {"name": "flux-entry-config"}, {"name": "flux-entry-repos"},
        ])
        self.assertEqual(entries["flux-entry-config"]["decryption"]["secretRef"]["name"], "sops-age")
        self.assertEqual(entries["flux-entry-apps"]["postBuild"]["substituteFrom"], [
            {"kind": "Secret", "name": "cluster-secrets"},
        ])
        self.assertEqual({i["metadata"]["name"] for i in self.config if i["kind"] == "Namespace"},
                         {"media", "observability", "smarthome"})

    def test_bootstrap_and_sources_resolve(self):
        self.assertEqual([node["role"] for node in self.inventory["nodes"]], ["control-plane"])
        self.assertEqual(self.inventory["bootstrap"]["steps"], [
            {"manifest": "kubernetes/config/cluster-secrets.sops.yaml"},
            {"manifest": "kubernetes/apps/flux-system/sops-age.sops.yaml"},
            {"manifest": "kubernetes/apps/flux-system/flux-instance/app/deploy-key.sops.yaml"},
            {"chart": "snapshot-controller"}, {"chart": "longhorn"},
            {"manifest": "kubernetes/apps/system/longhorn/app/volumeSnapshotClass.yaml"},
            {"chart": "flux-operator"}, {"chart": "flux-instance", "wait": False},
        ])
        self.assertEqual(set(self.releases), {
            "cilium", "kubelet-csr-approver", "snapshot-controller", "longhorn", "flux-operator", "flux-instance",
        })
        sources = {(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]) for d in self.sources}
        for name, rel in self.releases.items():
            spec = rel["spec"]
            ref = spec["chartRef"] if "chartRef" in spec else spec["chart"]["spec"]["sourceRef"]
            self.assertIn((ref["kind"], ref["namespace"], ref["name"]), sources, name)

    def test_primary_cni_and_one_replica_longhorn(self):
        for manifests in self.leaves.values():
            self.assertFalse(any(obj["kind"] == "NetworkAttachmentDefinition" for obj in manifests))
        cilium = self.releases["cilium"]["spec"]["values"]
        self.assertIs(cilium["cni"]["exclusive"], True)
        self.assertEqual(cilium["operator"]["replicas"], 1)
        longhorn = self.releases["longhorn"]["spec"]["values"]
        self.assertNotIn("storageNetwork", longhorn["defaultSettings"])
        self.assertEqual(str(longhorn["defaultSettings"]["defaultReplicaCount"]), "1")
        self.assertEqual(str(longhorn["persistence"]["defaultClassReplicaCount"]), "1")
        self.assertEqual(longhorn["defaultSettings"]["defaultDataPath"], "/var/mnt/longhorn")


if __name__ == "__main__":
    unittest.main(verbosity=2)
