# Envoy Gateway ingress review generator

**Offline review only.** This directory is outside the reconciled paths and must not enable namespace labels, DNS, public routing, or Authentik. Output is deliberately restricted to a new directory outside the GitOps checkout. Do not apply replay fixtures; they contain synthetic certificates, Service IPs and a deliberately open test listener.

## Results

Pinned Git inputs: day-one `1e3b3667b5e42e9139d13082fade27f5f3d8af02` for worktree-independent reads. Legacy observation: read-only `admin@main`, whose Flux artifact was `main@sha1:9940417462719a069692f4f4318c206f644aecf9`. All 18 scoped Ingresses matched the pinned class, host, path/backend, TLS host/issuer, and expected Authentik checks against actual live Ingress and Service objects. The scoped inventory is 12 media, 9 observability and 1 Home Assistant workload; 5 have no Ingress (Flaresolverr, Alloy, Loki, TrueNAS Exporter, and Unpoller). Another 14 live Ingresses are inventoried as unchanged, not generated. Values of ignored annotations (including Homepage widget keys) and actual domain/IP values are never copied.

| Offline candidate | Legacy access | Same-namespace target Service port |
| --- | --- | --- |
| Immich | external | `media/immich:10323` |
| Jellyfin | internal | `media/jellyfin:8096` |
| Grafana | external | `observability/grafana:3000` |
| Kromgo | external | `observability/kromgo:80` |

These are route-shape candidates, **not** ready-to-enable. The generator preserves one HTTPS parent (`envoy-internal` or `envoy-external`), literal `${DOMAIN_0}` placeholders, explicit host/path matches, and numeric Kubernetes Service ports. Backends use the Route namespace; no cross-namespace grant, wildcard app host, namespace label or public DNS change is generated. Before approval validate **actual** target endpoint health, certificate readiness, DNS, LAN/WAN reachability, client IP/header sanitization, media streaming and large uploads, Grafana's native OAuth callback, and Kromgo's Prometheus access. Both legacy NGINX classes used force-SSL redirects, forwarded headers, snippets, unlimited proxy body size and tuned buffers; these are controller-wide settings, not copied annotations. Day-one's public HTTP listener may redirect a private hostname to HTTPS, but this does not create a public backend route.

### Fences (14 Ingresses, no backend route generated)

- **11 Authentik-protected**: Lidarr, NZBGet, Ombi, Prowlarr, qBittorrent, Radarr, Recyclarr, Sonarr, Headlamp, Alertmanager and Prometheus. Ombi is the sole public Authentik-protected Ingress in scope. Headlamp also renders `ImplementationSpecific` despite a separate `pathType: Prefix` field in values. Don't silently translate it. Recyclarr is the chart's `codeserver` addon Service port (`recyclarr:12321`), not a generic app port. The distinct Prometheus and Alertmanager Service refs are `kube-prometheus-stack-prometheus:9090` and `kube-prometheus-stack-alertmanager:9093`; don't target `*-operated` Services. All three bespoke references still need target Helm Service renders before activation.
- **Emby** (`media.${DOMAIN_0}`, `emby.${DOMAIN_0}`): both public aliases target the same pre-existing LoadBalancer `emby:8096`; separate autodiscovery uses its own Service. The alternate direct access path and Homepage discovery need review, not an automatic Service-type change.
- **Gatus**: public route uses `gatus:8080`, but the legacy sidecar discovers annotated Ingresses. Verify the pinned target sidecar's HTTPRoute discovery, RBAC, actual annotations and health checks before replacing its route.
- **Home Assistant**: public `home-assistant:8123`; requires a tightly scoped trust configuration for actual Envoy peers, spoofable-header rejection, WebSocket/proxy and native-auth rehearsal, and a Homepage-discovery replacement. Do not import another site's CIDRs.

Legacy `gethomepage.dev/*` ingestion is not migrated: do not move those annotation values to HTTPRoutes. The controller passed per-Ingress auth header behavior via annotations; arbitrary annotation-based behavior, custom path types, named/wrong backend port, host/class/issuer drift and same-class shared host/default backend all fail closed. Out-of-scope items with special behavior are recorded by class and annotation key only: Authentik's HTTPS upstream, Nextcloud/Static snippets, Ollama streaming settings, Proxmox/TrueNAS external appliance Services with HTTPS, stopped Gitea, and the Flux webhook/monitor annotation. None were generated.

### Authentik migration gate

1. Legacy checks use `GET http://authentik-http.authentik.svc.cluster.local:10230/outpost.goauthentik.io/auth/nginx`, forwarding `X-Forwarded-Host $http_host`. Redirect target is `https://auth.${DOMAIN_0}/outpost.goauthentik.io/start?rd=$scheme://$http_host$escaped_request_uri` except Ombi uses `request.${DOMAIN_0}`. All 11 observed checks include `Set-Cookie` and the same six `X-authentik-*` identity headers, even when the TrueCharts source lists an empty `responseHeaders` (chart default). The observation is the effective Ingress spec, not a probe of live sessions.
2. The separate legacy Authentik ingress handles `auth.${DOMAIN_0}/` and the callback prefix `request.${DOMAIN_0}/outpost.goauthentik.io` for Ombi, to `authentik/authentik:10229`; `authentik/authentik-http:10230` is the separate internal HTTP check Service. Neither Service nor public identity/callback route is provided by day-one. The legacy Authentik ingress has `backend-protocol: HTTPS` and `ssl-passthrough: true`, but neither deployed NGINX controller had the required `--enable-ssl-passthrough` argument. Do not assume actual passthrough; confirm HTTPS upstream TLS/SNI/cert trust separately. A dedicated callback route, if approved, must be path- and host-limited to the outpost and must never forward to Ombi or bypass Ombi's protected root. Do not change provider mode, native authentication or authorization binding as part of this route conversion.
3. [Envoy Gateway v1.10 extAuth API](https://github.com/envoyproxy/gateway/blob/v1.10.0/api/v1alpha1/ext_auth_types.go): HTTP `path` **prefixes** the original path; `pathOverride` fixes it but does not implement NGINX's GET/return-URL logic. `headersToBackend` mutates the upstream application request, not downstream `Set-Cookie` on allow. [Authentik's Envoy example](https://docs.goauthentik.io/add-secure-apps/providers/proxy/server_envoy/) is **Istio**, uses `/auth/envoy` and has allow-response header settings not exposed the same way in Envoy Gateway's HTTP policy. Evaluate that endpoint with a version-matched outpost or a narrowly scoped adapter; prove parity, do not publish a partial `SecurityPolicy`. Use `failOpen: false`, no route-cache recomputation, one named target per protected route, same-namespace policy, least-privilege `ReferenceGrant` in the auth backend namespace if cross-namespace, and no fallback route. Keep the routes absent until policy programming and behavior are both proven; a `SecurityPolicy` object in Git alone is not protection.
4. Rehearse with isolated DNS/cookies and no production ingress changes: anonymous GET/POST, original host/scheme/path/query and a locally constrained return URL, login/callback and refresh/logout cookies, authenticated allow and group denial, case/path normalization around the outpost prefix, competing routes, client-spoofed identity/forwarded headers, and Authentik missing/unreachable/invalid policy. Verify requests cannot reach the protected Service in failure or unauthenticated cases, and verify private names on the public listener. Only then ask for explicit approval to enable routes and review the entire grouped namespace before applying a namespace-wide external opt-in.

### Reference repo comparison

Reviewed [`alfi0812/talos` at `e7469445`](https://gitlab.goeppel.dev/alfi0812/talos/-/tree/e746944553213067f2b9bc5b0154085de44d54e8). Useful patterns: named external/internal Gateways with a shared HTTP-to-HTTPS redirect, Kubernetes `GatewayNamespace` deployment and `externalTrafficPolicy: Local`; per-app chart `route.main` explicitly names its parent/namespace; hand-authored monitoring routes use explicit Service targets; Gatus uses `enableHttproute`/`autoHttproute`. Reference HTTPS is delegated to app-specific `ListenerSet` objects, with `allowedListeners` from all namespaces on the Gateways, and has separate policies, trust settings, compression and a patch extension. Day-one instead terminates TLS centrally with one wildcard cert per two named listeners and selects **only opt-in namespaces** for public HTTPS; do not import its delegation or trust policy. Its Alertmanager/Prometheus policies use Authelia with fail-closed ext-auth and different URL/headers, and some apps use native OIDC: useful policy attachment pattern, not Authentik semantics. Its Flux webhook uses a dedicated HTTPS `ListenerSet` (`Same` scope), owns its cert, and matches `/hook/` to local `webhook-receiver:80`. Our unchanged legacy webhook matches `/` on the external class and also targets `flux-system/webhook-receiver:80`. If migrated separately, verify the Receiver's actual `.status.webhookPath` without printing any token or full path, route only `/hook/` if verified, and test the monitoring expectation (reference expects `/` to be 404). No ListenerSet, cert, webhook, trust config or reference values were copied.

## Run and verify

Python 3.10+ and `PyYAML==6.0.2`; optional `jsonschema==4.25.1`, `openssl`, `jq`, Envoy Gateway `egctl` v1.10.0 and the Gateway API v1.6.1 HTTPRoute CRD for replay. Generation itself is offline and never calls kubectl. `--target-services` takes local **Service-only** target YAML with explicit namespaces and fails before creating output if a candidate's same-namespace `spec.ports[].port` does not exist. The real target app Service manifests were not available for this review. Do not mistake synthetic fixtures for real target Services.

```sh
repo=/home/hermes/workspaces/cluster-v5-migration
out="$TMPDIR/app-routes-review-$(date +%s)"
python -m unittest discover -v
python migrate.py --repo "$repo" "$out"
python migrate.py --repo "$repo" "$out-repeat"
diff -r "$out" "$out-repeat"
# Optional offline schema/xDS replay: use fresh output and only synthetic resources.
python prepare_replay.py "$repo" "$out/candidate-httproutes.yaml" /path/to/gateway-api-httproute-crd.yaml "$out-replay"
for mode in no-public-opt-in test-listener-open; do
  egctl x translate -n envoy-gateway --to gateway-api,xds -t route -f "$out-replay/$mode.yaml" -o json > "$out-replay/$mode-result.json"
done
python verify_replay.py "$out/candidate-httproutes.yaml" "$out-replay/no-public-opt-in-result.json" "$out-replay/test-listener-open-result.json"
```

The unmodified day-one selector admitted **zero public** and one private HTTPS candidate in `egctl` replay. The positive control admitted three public/one private, with correct hosts/parents and only redirect rules on HTTP. It deliberately changes only the synthetic external listener to `All`, because [the egctl v1.10 file-resource loader](https://github.com/envoyproxy/gateway/blob/v1.10.0/internal/gatewayapi/resource/load.go#L288-L299) drops Namespace labels; this does not prove the positive namespace-label real-controller path. The actual rule/selector must remain unchanged. The branch integration also rendered the pinned app charts and fed projected Services to `--target-services`; all four candidate Service names/ports matched. No target endpoints, TLS connection or auth flow was exercised.

To refresh sanitized evidence if separately desired, use the explicit context and pipe directly; do not save or print raw API output. Review the new evidence before replacing the checked snapshot.

```sh
set -o pipefail
env -u KUBECONFIG kubectl --context admin@main --request-timeout=15s get ingress,services -A -o json |
  jq -c '{items:[.items[]|{kind,metadata:{namespace:.metadata.namespace,name:.metadata.name,annotations:(if .kind=="Ingress" then ((.metadata.annotations // {}) | del(."kubectl.kubernetes.io/last-applied-configuration")) else {} end)},spec}]}' |
  python migrate.py --repo "$repo" --capture > "$TMPDIR/legacy-observed-review.json"
```
