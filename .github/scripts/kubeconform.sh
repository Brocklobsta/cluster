#!/usr/bin/env bash
set -o errexit
set -o pipefail

KUBERNETES_DIR=$1

[[ -z "${KUBERNETES_DIR}" ]] && echo "Kubernetes location not specified" && exit 1

# kubeconform only falls through to the next -schema-location on a clean
# HTTP 404 (or a non-JSON response). A retryable error (429, 5xx, transport
# failure) from the first registry is fatal, even when a later registry
# holds the schema. CRD schemas are absent from yannh/kubernetes-json-schema,
# so previously every CRD depended on a clean 404 from that registry; under
# retryable upstream errors the run failed before reaching the CRD catalog.
# Route built-in groups to the yannh registry first (preserving native
# schema precedence) and every other group to the home-operations CRD
# catalog first, keeping the home-operations catalog and the yannh registry
# as fallbacks so no previously reachable schema becomes unreachable.
# NOTE: the template must start with "https" and end with ".json" —
# kubeconform selects the HTTP registry (and appends a default path
# otherwise) from the raw template string, so the {{if}} must live
# inside it.
schema_location='https{{if or (eq .Group "v1") (eq .Group "apps") (eq .Group "batch") (eq .Group "networking.k8s.io") (eq .Group "admissionregistration.k8s.io") (eq .Group "storage.k8s.io") (eq .Group "rbac.authorization.k8s.io") (eq .Group "policy") (eq .Group "coordination.k8s.io") (eq .Group "discovery.k8s.io") (eq .Group "events.k8s.io") (eq .Group "flowcontrol.apiserver.k8s.io") (eq .Group "node.k8s.io") (eq .Group "scheduling.k8s.io") (eq .Group "authentication.k8s.io") (eq .Group "authorization.k8s.io") (eq .Group "certificates.k8s.io") (eq .Group "resource.k8s.io") (eq .Group "autoscaling") (eq .Group "apiextensions.k8s.io") (eq .Group "apiregistration.k8s.io")}}://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/{{ .NormalizedKubernetesVersion }}-standalone{{ .StrictSuffix }}/{{ .ResourceKind }}{{ .KindSuffix }}{{else}}://k8s-schemas.home-operations.com/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}{{end}}.json'

# Share one on-disk schema cache across every kubeconform invocation in
# this run so each distinct schema is downloaded once per job instead of
# once per kustomization build.
schema_cache="$(mktemp -d)"
trap 'rm -rf "${schema_cache}"' EXIT

kustomize_args=("--load-restrictor=LoadRestrictionsNone")
kustomize_config="kustomization.yaml"
kubeconform_args=(
    "-strict"
    "-ignore-missing-schemas"
    "-skip"
    "Secret,ConfigMap"
    "-cache"
    "${schema_cache}"
    "-schema-location"
    "${schema_location}"
    "-schema-location"
    "https://k8s-schemas.home-operations.com/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
    "-schema-location"
    "default"
    "-verbose"
)

echo "=== Validating standalone manifests in ${KUBERNETES_DIR} ==="
find "${KUBERNETES_DIR}" -maxdepth 1 -type f -name '*.yaml' -print0 | while IFS= read -r -d $'\0' file;
do
    kubeconform "${kubeconform_args[@]}" "$file"
    if [[ ${PIPESTATUS[0]} != 0 ]]; then
        exit 1
    fi
done

echo "=== Validating kustomizations in ${KUBERNETES_DIR}/ ==="
find "${KUBERNETES_DIR}" -type f -name "${kustomize_config}" -print0 | while IFS= read -r -d $'\0' file;
do
    echo "=== Validating kustomizations in ${file/%$kustomize_config} ==="
    kustomize build "${file/%$kustomize_config}" "${kustomize_args[@]}" \
        | kubeconform "${kubeconform_args[@]}"
    if [[ ${PIPESTATUS[0]} != 0 ]]; then
        exit 1
    fi
done
