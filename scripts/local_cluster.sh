#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
export KUBECONFIG="$root/.local/kube/config"
cluster=pd-scoring-lab
ns=scoring-local
release="$(cat .local/model.id)"
mkdir -p .local/kube
if ! kind get clusters | grep -Fxq "$cluster"; then
  kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 180s
fi
if [[ ! -f "$KUBECONFIG" ]]; then
  kind get kubeconfig --name "$cluster" > "$KUBECONFIG"
fi
test "$(kubectl config current-context)" = "kind-$cluster"
kind load docker-image pdplatform-api:dev pdplatform-web:dev pdplatform-loader:dev --name "$cluster"
for node in $(kind get nodes --name "$cluster"); do
  docker exec "$node" mkdir -p /var/local/scoring/store /var/local/scoring/dvc
  docker cp .local/store/. "$node:/var/local/scoring/store/"
  docker cp .local/dvc/. "$node:/var/local/scoring/dvc/"
  docker exec "$node" chmod -R a+rX /var/local/scoring
done
if ! kubectl -n kube-system get deployment metrics-server >/dev/null 2>&1; then
  kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.7.2/components.yaml
  kubectl -n kube-system patch deployment metrics-server --type=json \
    -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
fi
kubectl -n kube-system rollout status deployment/metrics-server --timeout=180s
kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f -
if ! kubectl -n "$ns" get secret scoring-db >/dev/null 2>&1; then
  python3 -c 'import secrets,sys;sys.stdout.write(secrets.token_hex(32))' |
    kubectl -n "$ns" create secret generic scoring-db --from-file=password=/dev/stdin
fi
if ! kubectl -n "$ns" get secret scoring-runtime >/dev/null 2>&1; then
  kubectl -n "$ns" get secret scoring-db -o json |
    python3 -c 'import base64,json,sys; p=base64.b64decode(json.load(sys.stdin)["data"]["password"]).decode();sys.stdout.write("postgresql+psycopg://scoring:"+p+"@scoring-db/scoring")' |
    kubectl -n "$ns" create secret generic scoring-runtime --from-file=DATABASE_URL=/dev/stdin
fi
kubectl -n "$ns" apply -f deploy/local/postgres.yaml
kubectl -n "$ns" rollout status statefulset/scoring-db --timeout=180s
helm upgrade --install scoring deploy/chart -n "$ns" --wait --timeout 5m \
  --set-string modelRelease="$release" --set hostPath=/var/local/scoring \
  --set releaseStore=/objects/store --set dvcRemote=/objects/dvc \
  --set autoscaling.enabled=false --set primaryVariant=B
kubectl -n "$ns" get deployment,pod,service
