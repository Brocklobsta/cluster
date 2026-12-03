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


class KustomizeLoader(yaml.SafeLoader):
    pass


# Go YAML emits Prometheus matchType '=' as a plain scalar. PyYAML resolves it
# to its legacy YAML 1.1 value tag; treat it as the string Kubernetes sees.
KustomizeLoader.add_constructor("tag:yaml.org,2002:value", KustomizeLoader.construct_scalar)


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
        return [doc for doc in yaml.load_all(proc.stdout, Loader=KustomizeLoader) if doc]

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
        self.assertTrue({
            "cilium", "kubelet-csr-approver", "snapshot-controller", "longhorn", "flux-operator", "flux-instance",
            "metallb", "cert-manager", "clusterissuer", "envoy-gateway",
            "cloudnative-pg", "plugin-barman-cloud", "volsync", "kube-prometheus-stack",
        } <= self.releases.keys())
        sources = {(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]) for d in self.sources}
        for name, rel in self.releases.items():
            spec = rel["spec"]
            ref = spec["chartRef"] if "chartRef" in spec else spec["chart"]["spec"]["sourceRef"]
            self.assertIn((ref["kind"], ref.get("namespace", rel["metadata"]["namespace"]), ref["name"]), sources, name)

    def test_domain_release_namespaces(self):
        by_ns = {}
        for name, rel in self.releases.items():
            namespace = rel["metadata"]["namespace"]
            by_ns.setdefault(namespace, set()).add(name)
            for field in ("targetNamespace", "storageNamespace"):
                self.assertEqual(rel["spec"].get(field, namespace), namespace, (name, field))
        self.assertEqual(by_ns.get("media"), set("emby flaresolverr immich jellyfin lidarr nzbget ombi prowlarr qbittorrent radarr recyclarr sonarr".split()))
        self.assertEqual(by_ns.get("observability"), set("alloy gatus grafana headlamp kromgo kube-prometheus-stack loki truenas-exporter unpoller".split()))
        self.assertEqual(by_ns.get("smarthome"), {"home-assistant"})

    def test_restore_stack_can_reconcile_but_application_writers_are_fenced(self):
        apps = {d["metadata"]["name"]: d["spec"] for d in self.apps if d["kind"] == "Kustomization"}
        self.assertEqual({name for name, spec in apps.items() if not spec.get("suspend", False)}, {
            "cert-manager", "cilium", "cloudnative-pg", "clusterissuer", "envoy-gateway", "envoy-gateway-listeners",
            "flux-instance", "flux-operator", "kube-prometheus-stack", "kubelet-csr-approver", "longhorn", "metallb",
            "metallb-config", "plugin-barman-cloud", "snapshot-controller", "volsync",
        })
        for name in ("authentik", "nextcloud", "immich", "gitea", "home-assistant", "cloudflareddns", "tuppr", "tuppr-plans"):
            self.assertTrue(apps.get(name, {}).get("suspend", False), name)

    def test_route_review_outputs_are_not_reconciled(self):
        self.assertEqual({obj["metadata"]["name"] for leaf in self.leaves.values() for obj in leaf
                          if obj["kind"] in ("HTTPRoute", "TLSRoute", "ListenerSet", "SecurityPolicy")},
                         {"https-redirect"})
        for obj in self.config + self.apps + [obj for leaf in self.leaves.values() for obj in leaf]:
            if obj["kind"] == "Namespace":
                self.assertNotIn("gateway-access/external", obj["metadata"].get("labels", {}))

    def test_github_integrations_are_ported_and_suspended(self):
        apps = {d["metadata"]["name"]: d["spec"] for d in self.apps if d["kind"] == "Kustomization"}
        for name, expected in (("flux-notifications", {"Provider", "Alert", "Secret"}),
                               ("flux-webhook", {"Receiver", "Secret"})):
            self.assertTrue(apps.get(name, {}).get("suspend", False), name)
            self.assertEqual({r["kind"] for r in self.leaves[name]}, expected)

    def test_gatus_restores_existing_pg18_catalog_instead_of_creating_empty_database(self):
        op = self.releases["gatus"]["spec"]["values"]["dependencies"]["postgresql"]["operator"]
        self.assertEqual(op["mode"], "recovery")
        self.assertEqual(op["recovery"]["serverName"], "gatus-cnpg-main-pg18")
        self.assertEqual(op["recovery"]["destinationPath"], "s3://${S3_BUCKET}/gatus/cnpg")
        self.assertFalse(op["backups"]["enabled"])

    def test_nzbget_uses_read_only_restore_for_its_existing_restic_claim(self):
        v = self.releases["nzbget"]["spec"]["values"]["persistence"]["config"]["volsync"][0]
        self.assertTrue(v["dest"]["enabled"])
        self.assertFalse(v["src"]["enabled"])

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

    def test_restore_sources_are_available_without_legacy_infrastructure(self):
        sources = {d["metadata"]["name"] for d in self.sources}
        self.assertTrue({"cloudnative-pg", "prometheus-community", "grafana", "tuppr"} <= sources)
        self.assertFalse({"flux-manifests", "ingress-nginx", "whereabouts"} & sources)

    def test_envoy_is_the_only_day_one_ingress_controller(self):
        apps = {d["metadata"]["name"]: d["spec"] for d in self.apps if d["kind"] == "Kustomization"}
        self.assertIn("envoy-gateway", apps)
        for manifests in self.leaves.values():
            self.assertNotIn("Ingress", {obj["kind"] for obj in manifests})
        self.assertEqual({item["name"] for item in apps["envoy-gateway-listeners"]["dependsOn"]},
                         {"envoy-gateway", "metallb-config", "clusterissuer"})
        self.assertTrue(apps["envoy-gateway"]["wait"])
        self.assertTrue(apps["metallb"]["wait"])
        self.assertTrue(apps["cert-manager"]["wait"])
        self.assertEqual(apps["metallb-config"]["dependsOn"], [{"name": "metallb"}])
        self.assertEqual(apps["clusterissuer"]["dependsOn"], [{"name": "cert-manager"}])

    def test_envoy_listeners_use_distinct_reserved_ips_and_local_tls(self):
        manifests = self.leaves.get("envoy-gateway-listeners", [])
        gateways = {d["metadata"]["name"]: d for d in manifests if d["kind"] == "Gateway"}
        certs = [d for d in manifests if d["kind"] == "Certificate"]
        self.assertEqual(len(certs), 1)
        self.assertEqual(set(gateways), {"envoy-external", "envoy-internal"})
        for scope in ("external", "internal"):
            gw = gateways[f"envoy-{scope}"]
            spec = gw["spec"]
            self.assertEqual(spec["infrastructure"]["annotations"]["metallb.io/loadBalancerIPs"],
                             f"${{ENVOY_{scope.upper()}_IP}}")
            listeners = {l["name"]: l for l in spec["listeners"]}
            self.assertEqual(listeners["http"]["allowedRoutes"]["namespaces"]["from"], "Same")
            self.assertEqual(listeners["https"]["tls"]["certificateRefs"][0]["name"], certs[0]["spec"]["secretName"])
            self.assertEqual(gw["metadata"]["namespace"], certs[0]["metadata"]["namespace"])
            if scope == "external":
                self.assertEqual(listeners["https"]["allowedRoutes"]["namespaces"], {
                    "from": "Selector", "selector": {"matchLabels": {"gateway-access/external": "true"}},
                })
        redirect, = [d for d in manifests if d["kind"] == "HTTPRoute"]
        self.assertEqual({p["name"] for p in redirect["spec"]["parentRefs"]}, set(gateways))
        self.assertEqual(redirect["spec"]["rules"][0]["filters"][0]["requestRedirect"]["scheme"], "https")

    def test_metallb_pool_cannot_auto_assign_the_reserved_ips(self):
        manifests = self.leaves["metallb-config"]
        pool, = [d for d in manifests if d["kind"] == "IPAddressPool"]
        advertisement, = [d for d in manifests if d["kind"] == "L2Advertisement"]
        self.assertIs(pool["spec"]["autoAssign"], False)
        self.assertEqual(pool["spec"]["addresses"], ["${METALLB_RANGE}"])
        self.assertEqual(advertisement["spec"]["ipAddressPools"], [pool["metadata"]["name"]])
        self.assertEqual(pool["metadata"]["namespace"], "metallb")


if __name__ == "__main__":
    unittest.main(verbosity=2)
