#!/usr/bin/env bash
set -euo pipefail

DEPLOY_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$DEPLOY_DIR/../../.." && pwd)"
# shellcheck source=../../../config/experiment/environment/versions.env
source "$REPO_ROOT/config/experiment/environment/versions.env"
# shellcheck source=../environment/common.sh
source "$REPO_ROOT/scripts/experiment/environment/common.sh"

require_tools
require_cluster
require_exclusive_kind_runtime

backend="${EXPERIMENT_BACKEND:-kind}"
image_prefix="${EXPERIMENT_IMAGE_PREFIX_OVERRIDE:-$EXPERIMENT_IMAGE_PREFIX}"
registry_name="${DO_REGISTRY_NAME:-}"
if [[ "$backend" == "doks" ]]; then
  [[ -n "$registry_name" ]] || fail "DO_REGISTRY_NAME é obrigatório no backend DOKS"
  doctl_bin="${DOCTL_BIN:-doctl}"
  "$doctl_bin" registries login "$registry_name" --expiry-seconds 3600
fi

revision="$(git -C "$REPO_ROOT" rev-parse HEAD)"
"$DEPLOY_DIR/build-images.sh"

services=(
  adservice
  cartservice
  checkoutservice
  currencyservice
  emailservice
  frontend
  paymentservice
  productcatalogservice
  recommendationservice
  shippingservice
)
images=()
for service in "${services[@]}"; do
  image="$image_prefix/$service:$revision"
  actual_revision="$(docker image inspect "$image" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')"
  [[ "$actual_revision" == "$revision" ]] || {
    printf 'ERROR: revision OCI incorreta em %s: %s\n' "$image" "$actual_revision" >&2
    exit 1
  }
  images+=("$image")
done

if [[ "$backend" == "kind" ]]; then
  "$KIND_BIN" load docker-image --name "$KIND_CLUSTER_NAME" "${images[@]}"
  node_names="$(docker ps --filter "label=io.x-k8s.kind.cluster=$KIND_CLUSTER_NAME" --format '{{.Names}}')"
  [[ "$(printf '%s\n' "$node_names" | sed '/^[[:space:]]*$/d' | wc -l)" -eq 1 ]] || \
    fail "esperado exatamente um node Kind em execução: $node_names"
  node_name="$(printf '%s\n' "$node_names" | sed '/^[[:space:]]*$/d')"
  for image in "${images[@]}"; do
    image_identity="$(docker image save "$image" | python3 "$DEPLOY_DIR/image_config_digest.py")"
    local_config_digest="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["config_digest"])' <<<"$image_identity")"
    local_image_manifest_digest="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["index_manifest_digest"])' <<<"$image_identity")"
    [[ "$local_image_manifest_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || \
      fail "Docker image manifest digest inválido para $image"
    docker exec "$node_name" crictl inspecti "$image" | python3 -c '
import json, sys
expected_config, revision, reference = sys.argv[1:]
data = json.load(sys.stdin)
status = data.get("status", {})
labels = data.get("info", {}).get("imageSpec", {}).get("config", {}).get("Labels", {}) or {}
repo_tags = status.get("repoTags", [])
if status.get("id") != expected_config or labels.get("org.opencontainers.image.revision") != revision or "docker.io/" + reference not in repo_tags:
    raise SystemExit("Kind image verification failed for " + reference)
' "$local_config_digest" "$revision" "$image"
    [[ -n "$local_image_manifest_digest" ]] || fail "Docker image manifest não identificado para $image"
  done
elif [[ "$backend" == "doks" ]]; then
  for image in "${images[@]}"; do
    docker push "$image"
    local_digest="$(docker image inspect "$image" --format '{{range .RepoDigests}}{{println .}}{{end}}' \
      | awk -v prefix="$image_prefix/" 'index($0, prefix) == 1 {print; exit}')"
    python3 -c 'import re,sys; sys.exit(0 if re.fullmatch(re.escape(sys.argv[1])+r"/[^@]+@sha256:[0-9a-f]{64}",sys.argv[2]) else 1)' \
      "$image_prefix" "$local_digest" || \
      fail "registry digest não encontrado após push para $image"
  done
else
  fail "backend experimental desconhecido: $backend"
fi

"$KUBECTL_BIN" --context "$KIND_CONTEXT" create namespace "$SUT_NAMESPACE" --dry-run=client -o yaml \
  | "$KUBECTL_BIN" --context "$KIND_CONTEXT" apply -f -
if [[ "$backend" == "doks" ]]; then
  registry_secret="$("${DOCTL_BIN:-doctl}" registries kubernetes-manifest "$registry_name" \
    --namespace "$SUT_NAMESPACE" --name "registry-${registry_name}")"
  "$KUBECTL_BIN" --context "$KIND_CONTEXT" apply -f - <<<"$registry_secret"
  "$KUBECTL_BIN" --context "$KIND_CONTEXT" -n "$SUT_NAMESPACE" patch serviceaccount default \
    --type merge -p "{\"imagePullSecrets\":[{\"name\":\"registry-${registry_name}\"}]}"
fi
app_kustomize_root="${EXPERIMENT_APP_KUSTOMIZE_ROOT:-$REPO_ROOT/kustomize/experiment-v2}"
manifest="$("$KUBECTL_BIN" kustomize --load-restrictor=LoadRestrictionsNone "$app_kustomize_root")"
manifest="$(printf '%s\n' "$manifest" | sed "s/:EXPERIMENT_REVISION/:$revision/g")"
if [[ "$backend" == "doks" ]]; then
  manifest="$(printf '%s\n' "$manifest" | python3 "$DEPLOY_DIR/rewrite_image_prefix.py" \
    "$image_prefix" --pull-secret-name "registry-${registry_name}")"
fi
if grep -Eq 'EXPERIMENT_REVISION|EXPERIMENT_REGISTRY_PULL_SECRET' <<<"$manifest"; then
  fail "manifesto ainda contém placeholder experimental não resolvido"
fi
"$KUBECTL_BIN" --context "$KIND_CONTEXT" apply -f - <<<"$manifest"

if [[ "$backend" == "doks" ]]; then
  pull_secret="registry-${registry_name}"
  for service in "${services[@]}"; do
    actual_secret="$("$KUBECTL_BIN" --context "$KIND_CONTEXT" --namespace "$SUT_NAMESPACE" \
      get serviceaccount "$service" \
      -o 'jsonpath={.imagePullSecrets[0].name}')"
    [[ "$actual_secret" == "$pull_secret" ]] || \
      fail "ServiceAccount $service não está associada ao secret de pull $pull_secret"
  done
  printf '[Deploy] Registry pull secret associado às %s ServiceAccounts da aplicação.\n' "${#services[@]}"
fi

for service in "${services[@]}"; do
  "$KUBECTL_BIN" --context "$KIND_CONTEXT" --namespace "$SUT_NAMESPACE" \
    rollout status "deployment/$service" --timeout=5m
done
python3 "$DEPLOY_DIR/verify_provenance.py" \
  --output "${TCC_PROVENANCE_OUTPUT:-${TMPDIR:-/tmp}/tcc-experiment-v2-deployment-provenance.json}"
