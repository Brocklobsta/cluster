# v5 single-node recovery and cutover runbook

**NO GO for a wipe. Restore, backup reads, and target bootstrap have not been exercised.** The approved design is a new single Talos control-plane VM on the designated Proxmox host, restored from off-node data, with reused service addresses and Envoy Gateway on day one. Approval of that design is not a completed destruction gate. The inventory is read-only; this branch did not change production, fetch backup contents, create backups or mirrors, or test registry pulls.

**Downtime-only mode:** no spare capacity exists for a parallel rehearsal VM, so this cutover runs once, in a single downtime window, with no failback. The pre-fence backup/readability checks in this runbook and the offline validation suite are the only safety net. Keep the old VM disks un-deleted until the new cluster passes acceptance.

## Read-only inventory

From the repository root, use a known source kubeconfig context and an identity limited to reading the resources in the script. The example unsets an inherited kubeconfig override; omit that step if the intended context is in your explicit kubeconfig.

```sh
umask 077
env -u KUBECONFIG python3 scripts/migration/restore-inventory.py \
  --context "$SOURCE_CONTEXT" > "$PRIVATE_EVIDENCE_DIR/restore-inventory.json"
python3 -m unittest discover -s tests -p test_restore_inventory.py -v
```

The script issues only allowlisted Kubernetes GETs and does not query Secrets. It reports PVC/PV and namespace mappings, VolSync source and destination status, CNPG backup objects and Barman catalog references, NFS/host-device volume names, and Longhorn backup counts. It omits API endpoint, credential values, NFS/host paths, registry authorities, and raw kubectl errors. An inaccessible, malformed, or paginated list makes it exit nonzero with no JSON; do not treat a failed report (or an empty redirected file) as evidence. The lists are sequential, not an atomic capture. Review the report before sharing it and keep it out of Git. The dated baseline below also used narrow GET projections (including a separate in-memory projection of only the Restic repository locator, with only the whitelisted object path emitted). No other Secret fields were needed.

## Observed baseline — 2026-12-03 00:12 UTC

Source Flux tracked `main@sha1:9940417462719a069692f4f4318c206f644aecf9`; repo baseline for this work was `1e3b3667`. These are Kubernetes observations, **not evidence that an object is still readable or that a restore works**.

- **157** Bound PVC/PV pairs; all `driver.longhorn.io`, reclaim policy `Delete`. Of these, **76** were VolSync temporary/cache/restore PVCs, **36** CNPG data/WAL PVCs (nine two-instance databases), **26** app claims with a matching VolSync source, and **19** other application/unclassified claims. Do not copy helper claims, old PV handles, or raw CNPG data/WAL claims into v5. The only Longhorn BackupTarget had no URL and was unavailable; zero Longhorn Backup/BackupVolume records and no volume reported a last Longhorn backup. The 25 CSI `VolumeSnapshot` objects are not off-node evidence. Source Longhorn reported about **444 GiB** summed `actualSize` across its volumes, including helpers and both database instances' PVCs; this is neither target sizing nor protected bytes.
- **26** VolSync Restic sources with `lastSyncTime` from `2026-12-02T00:46:34Z` to `2026-12-03T00:01:47Z`, and **25** destinations with last syncs from August 10–11, 2026 UTC. NZBGet had a source but no existing destination. A source sync timestamp is a candidate backup, not a snapshot ID or an application-consistent recovery point. An old destination result is not a current restore test.
- The 26 projected Restic locators and live Barman `ObjectStore`s point to the **same TrueNAS S3 endpoint host and bucket**; endpoint details are omitted. They are configured off the Kubernetes node. There is no evidence here of an independent off-site copy, object lock/retention on the storage side, or NAS data replication. If policy requires an independent copy, prove it or stop; don't treat two tools using the same bucket as two copies.

### Namespace and Restic source mapping

`media`: `emby`, `flaresolverr`, `immich`, `jellyfin`, `lidarr`, `nzbget`, `ombi`, `prowlarr`, `qbittorrent`, `radarr`, `recyclarr`, `sonarr`. `observability`: `alloy`, `gatus`, `grafana`, `headlamp`, `kromgo`, `kube-prometheus-stack`, `loki`, `truenas-exporter`, `unpoller`. `home-assistant`, including its Matter container and claim, goes to `smarthome`. Other app namespaces stay unchanged. For each target, confirm actual rendered Helm release, storage, and workload namespaces and all name changes before provisioning. Keep old names in **source** paths even when target namespaces change.

Each mapped source repository follows **`s3:<vault-managed-endpoint>/<source-bucket>/<old-namespace>/volsync/<leaf>`** using the existing Restic repository password. The source Secret **reference name** is `<old-namespace>-<leaf>` for the rows below; the repository path is not the Secret name. Entries in a row are paired in order. Use the same read repository across namespace changes; it must not silently resolve to an empty `media`, `observability`, or `smarthome` prefix.

| Old namespace | Target namespace | Source PVC(s) | Repository leaf/leaves |
| --- | --- | --- | --- |
| authentik | authentik | `authentik-blueprints`, `authentik-certs`, `authentik-media`, `authentik-templates` | `blueprints-volsync-blueprints`, `certs-volsync-certs`, `media-volsync-media`, `templates-volsync-templates` |
| emby | media | `emby-config` | `config-volsync-config` |
| gitea | gitea | `gitea-data` | `data-volsync-data` |
| grafana | observability | `grafana-data` | `data-volsync-data` |
| home-assistant | smarthome | `home-assistant-config`, `home-assistant-matter` | `config-volsync-config`, `matter-volsync-matter` |
| homepage | homepage | `homepage-config` | `config-volsync-storage` |
| jellyfin | media | `jellyfin-config`, `jellyfin-data` | `config-volsync-config`, `data-volsync-data` |
| lidarr | media | `lidarr-config` | `config-volsync-config` |
| nextcloud | nextcloud | `nextcloud-config`, `nextcloud-html` | `config-volsync-config`, `html-volsync-html` |
| nzbget | media | `nzbget-config` | `config-volsync-config` |
| ollama | ollama | `ollama-data` | `data-volsync-data` |
| ombi | media | `ombi-config` | `config-volsync-config` |
| protonmail-bridge | protonmail-bridge | `protonmail-bridge-config` | `config-volsync-config` |
| prowlarr | media | `prowlarr-config` | `config-volsync-config` |
| qbittorrent | media | `qbittorrent-config` | `config-volsync-config` |
| radarr | media | `radarr-config` | `config-volsync-config` |
| recyclarr | media | `recyclarr-config` | `config-volsync-config` |
| sonarr | media | `sonarr-config` | `config-volsync-config` |
| static | static | `static-data` | `data-volsync-storage` |
| vaultwarden | vaultwarden | `vaultwarden-data` | `data-volsync-config` |

### CNPG Barman source mapping

CloudNativePG `1.30.2` and Barman Cloud plugin `v0.16.0` were live. For each row, the plugin `barmanObjectName` for the live writer is `<app>-cnpg-main-backup`; the source reads **`s3://<source-bucket>/<old namespace>/cnpg`**, and the actual Barman **`serverName` is `<app>-cnpg-main-pg18`**. Recover from that existing PG18 catalog using a target-namespace recovery ObjectStore; do not derive the source using the new namespace, put `serverName` into `destinationPath`, or select an older PG16/17 catalog. Eight live clusters had a separate recovery ObjectStore; Gatus did not, so the v5 chart values define its read side using the observed source path. All nine clusters have a recovery configuration in the branch, not an approved snapshot or WAL position. Keep exact artifact IDs and WAL locations in the private evidence worksheet. Use `Backup` objects plus the actual catalog/WAL to select recovery points; the cluster-level summary can be stale.

| Old namespace / cluster prefix | Target | Latest completed backup date (UTC) |
| --- | --- | --- |
| authentik | authentik | 2026-12-03 |
| gatus | observability | 2026-12-03 |
| gitea | gitea | 2026-11-26 |
| grafana | observability | 2026-12-03 |
| home-assistant | smarthome | 2026-12-03 |
| immich | media | 2026-12-03 |
| nextcloud | nextcloud | 2026-12-03 |
| teslamate | teslamate | 2026-12-03 |
| vaultwarden | vaultwarden | 2026-12-03 |

**Gitea:** The application deployment had zero replicas and CNPG was hibernated (`on`, `Ready=False`, plugin reconciliation error). The newest completed object was a one-off November 26 PG18 migration backup, not a continuing nightly backup. Hibernation became true later that day; identify the latest recoverable WAL and compare with the actual application write-stop point. Pair the DB point with a compatible `gitea-data` snapshot (Dec 2's last sync alone is not proof). Accept the measured gap explicitly. Keep the public app disabled unless separately approved. To prove this path in rehearsal, let the isolated target database start recovery before applying any hibernation settings; check repositories, refs, LFS and DB metadata against the same recovery point.

**Immich:** The exact live PostgreSQL image (spec and both pod image IDs agreed) is `<source-registry>/clawdaddy/immich-postgresql:18.7-1.1.1@sha256:5daa1616b1dcdd91054491fa2641c1ddc3293fe39e8d66c4be82f2821fd88135`, declared in `clusters/main/kubernetes/media/immich/app/helm-release.yaml` and introduced by `23c04878`. The authority is in the existing manifest, not repeated here. It is a VectorChord build served by the local Gitea registry; do **not** bootstrap Immich by assuming that registry, a cached layer, stock PostgreSQL 18, or an upstream tag is sufficient. No independently reachable, digest-matching image was verified. Before shutdown require the exact OCI manifest and blobs (including target architecture) pullable from a cold isolated node without the old registry, or a tested independent OCI archive/import with identical digest. Confirm PostgreSQL 18.7 starts with the required VectorChord/pgvector extensions and can recover/query the Immich backup. No registry mirror or artifact was made by this work.

### Data not covered by observed backup mechanisms

These are **19** PVCs without a ReplicationSource or separate Longhorn backup evidence. Do not assume they're disposable; require an owner-approved restore source, rebuild procedure, or explicit loss acceptance for each. A claim absent from a pod at collection time can still be referenced by a stopped or scheduled workload.

| Domain | Missing PVC coverage / separate storage | Required disposition |
| --- | --- | --- |
| Immich | `immich-uploads`, `immich-profile`, `immich-backups`, `immich-thumbs`, `immich-video`, `immich-redis-data`, `immich-valkey-data` | **Block** on recoverability of original uploads and profile data; confirm what the local backups claim contains. Separately prove the NAS `immich` library export and match it with the DB/PVC recovery point. Validate how thumbnails/video are regenerated and whether caches or queues can be discarded. A DB backup does not include media. |
| Nextcloud | `nextcloud-logs`, `nextcloud-redis-data`, `nextcloud-valkey-data`; NAS `nextcloud` data export | **Block** on a proven compatible file+CNPG+config/HTML point; decide on logs/cache explicitly. Correct permissions and file metadata are part of recovery. |
| Observability | `gatus-configmain`, `storage-loki-0`, `alertmanager-kube-prometheus-stack-db-alertmanager-kube-prometheus-stack-0`, `prometheus-kube-prometheus-stack-db-prometheus-kube-prometheus-stack-0` | Prove whether Git/other stores reconstruct Gatus config, and decide retention/loss of local Loki, Prometheus, and Alertmanager data and silences. CNPG Gatus/Grafana and Restic Grafana do not cover these claims. |
| Remaining PVCs | `blocky-redis-data`, `blocky-valkey-data`, `cloudflareddns-config`, `flaresolverr-config`, `ollama-config` | Verify config rebuild and cache disposability. Blocky's old Redis, Immich's old Redis and Nextcloud's old Redis had no running Pod spec referencing those claims at collection; verify desired/suspended workloads before dropping. Ollama's **data** claim is covered, not its config. |
| Shared media NFS (not a PVC) | NAS `media/{downloads,movies,music,series}` mounted directly by media apps | Verify independent recovery or accepted retention of each export, ACLs and UID/GID, including hardlinks/shared content where relied upon. Prove access from the target storage path; a namespace change cannot recover missing NAS files. |

## Entry gates — before touching the source

1. **Private operator worksheet signed off:** exact VM ID and Proxmox storage, CPU architecture/model/features and resource budgets, RAM, firmware/boot mode, Talos installer image/schematic digest and guest extensions, OS install disk stable identity, dedicated Longhorn disk/mount and restore headroom, VM console/recovery access, options for GPU and Zigbee passthrough. Measure selected backup restores and size for data+WAL, restore staging/snapshots, growth and free-space/no-scheduling thresholds; do not size from nominal PVC requests or the source aggregate. Confirm one Longhorn replica and one CNPG instance per cluster; neither provides HA. The Git scaffold and Kubernetes GETs cannot prove hypervisor topology, physical devices or target capacity.
2. **Private network handoff validated:** actual bridge, VLAN/tag/trunk, NIC selector/MAC, MTU, IPv4/IPv6 addressing, DHCP reservations/gateway/DNS/NTP, firewall, exact Talos/API VIP and MetalLB/Envoy addresses and IP advertisement ownership, DNS/TLS zones and TTLs, NAS ACLs/routes and registry/backup reachability. Verify reused IPs are conflict-free and test LAN/mDNS/IPv6/Matter with Home Assistant's `hostNetwork` + `ClusterFirstWithHostNet`, and a stable Zigbee device mapping rather than assuming `/dev/ttyUSB0` in the new VM. Account for any direct Service (e.g. DNS or SSH) separately from Gateway listeners. No host values belong in this runbook.
3. **Credentials available independently:** private deployment credentials, age/SOPS keys, fresh Talos identity, Git source, application encryption/signing keys, repository passwords, S3 endpoint/CA/credentials, NAS access and issuer credentials must be recoverable without the old API or Gitea. Validate decryption/pull/access without dumping values. Keep raw resources, credentials, kubeconfigs, and decrypted files out of Git, stdout, and evidence bundles.
4. **Data plan and rehearsal signed off:** per app record final intended PVC/mount name, target storage size/class/UID/GID, source path and exact chosen snapshot or backup ID/time/timeline, WAL continuity, data/DB consistency point, RPO/RTO, independent availability and owner-approved loss exceptions. Verify actual catalogs from outside the old cluster with approved read-only credentials, including Restic snapshot listings and readable data, and Barman base backup and WAL chain through the target time. Preserve the required data through the whole cutover/rollback window; the displayed Barman writers had `30d` retention. For Gitea in particular, check catalog presence rather than assuming stale Kubernetes records imply retention. Verify NAS content and the exact Immich OCI artifact independently. Rehearse the restores below on spare isolated storage, addresses and DNS; record checks and measured elapsed time. Do not use backup prune, repository initialization, forced unlock or archive writes against the source as a read check.

## Rehearsal and target restore order

These steps describe future approved execution against the **isolated target**, not actions taken by this branch. Keep production Flux on `main`; point target Flux at the reviewed migration ref and v5 root only. Prepare a recovery overlay that withholds apps, schedules and external effects; don't rely on scaling a Git-managed app while Flux still wants it running. Keep target DNS publication, dynamic DNS, external integrations, jobs, alerts, clients and backup writers disabled while testing.

1. **Platform first:** bootstrap Talos and Kubernetes on the verified new disk in the isolated VM. Validate one Ready, schedulable node, Cilium and DNS without Multus, storage device mount, Longhorn and CSI snapshot controller and snapshot class. Install/wait for VolSync, CNPG and Barman plugin CRDs/controllers and their supporting issuers/secrets; stage CR-dependent resources separately. Render namespace/security/RBAC and reference changes before using the reviewed path. Install Envoy, cert-manager and MetalLB from day one but test listener IPs on isolation addresses; don't publish reused addresses yet.
2. **Restore files without consumers:** for each approved Restic snapshot, use a local target-namespace repo Secret that still reads the legacy prefix. Use a one-shot `ReplicationDestination` against a fresh target claim or a target-namespace snapshot (`status.latestImage` must resolve to the intended ready `VolumeSnapshot` when using snapshot copy). Confirm the pinned chart binds its application PVC to that snapshot/claim instead of creating an unrelated empty PVC or re-running automatic restore. Match `restoreAsOf` to the approved snapshot and verify which ID it selects (the controller chooses the newest at/before it); if ambiguous, restore the exact ID with approved tooling into isolated fresh storage. Wait for mover completion and bound claims; verify selected files, size, modes, filesystem integrity and SQLite/application consistency before opening workloads. Recheck the scheduled sources are still disabled.
3. **Restore databases independently:** in each target namespace, point `externalClusters` with the Barman plugin at the verified legacy read-side ObjectStore and exact `serverName`; set `bootstrap.recovery.source` to the matching external-cluster alias. Use `bootstrap.recovery.recoveryTarget.backupID` (for PITR, also a verified recovery target) and prove the installed plugin honors the pin in rehearsal. Never fall back to `initdb` when recovery fails. Use the pinned PG18 builds and one instance with data/WAL sizing. Do not archive test WAL or run backup schedules against the source catalog; use a distinct target-write catalog when publishing backups is separately approved. Check restore completion, DB major and expected extensions, SQL checks, roles/grants, read/write Service endpoints, and application credentials before releasing traffic.
4. **Reattach NAS and bring up dependencies before apps:** use isolated/read-only NAS access or approved isolated test datasets during rehearsal; don't let staging mutate live exports. Validate paths/permissions. Then start authenticated services in dependency order (DNS/identity before protected routes; databases and caches before consumers). Confirm HA/Matter continuity, Gitea gating, and Immich asset samples across original uploads and external library, plus thumbnail/video display. Verify Nextcloud sample read plus metadata, Authentik login and app access, Vaultwarden login and item read, Grafana dashboards/Gatus config, and media app config/library/queue restoration. Compare selected app records or checksums with the recorded recovery point, not just Pod readiness.

## Destructive cutover and rollback gates

- **Before the irreversible step:** require the entry-gate evidence, named signoffs and an approved maintenance window. Freeze source writes/clients/jobs by separate approved change, record the freeze time, and re-inventory all agreed data and WAL/snapshot IDs; verify the final points satisfy the signed RPO. If any data, dependency, digest, or rollback input is still unproven, leave source intact and abort. This workflow authorizes no new backups; arrange any missing data preservation as a separately approved operation before a wipe.
- **Fence before reuse:** power off and fence all source VMs/interfaces from the network, storage and backup-writer identities before the target can announce any old addresses. Confirm no conflicting DHCP lease/ARP/ND/MetalLB advertisement or old route; check from an independent client. For the destructive step, re-confirm VM IDs, install/data disks and which storage must not be touched with a second operator. Never wipe NAS exports, repositories, registry artifacts or other recovery inputs. Only after fence verification may the new node claim reused IPs; restore and validate with client write access still closed.
- **Open traffic only after validation:** check Envoy Gateway `Accepted`/`Programmed`, Route `Accepted`/`ResolvedRefs`, correct services/endpoints, certificates, DNS, redirect/TLS and Authentik behavior (protected route rejects anonymous access; authenticated traffic and backend TLS work). Test internal/external paths, direct services, blocked bypass paths, and each app/data check above from representative networks. Confirm an approved target backup writer and retention plan without reusing the legacy write identity; confirm a new target backup is readable under that separately authorized process before calling recovery complete. Unfreeze writes and production integrations only after signoff. Record data and routing baselines for subsequent checks.
- **Rollback:** before deletion, disconnect/fence the target and only then reopen the unchanged source under separate approval. After deletion there is no instant failback: block client writes and advertisements, preserve diagnostic and changed target data as approved, then rebuild from the previously proven inputs on a clean isolated target. Reconcile any accepted post-cutover writes before switching traffic again; never start two clusters with the same addresses, active NAS writers, or archive identity. If no proven recovery point remains, escalate rather than attempting an empty bootstrap.
