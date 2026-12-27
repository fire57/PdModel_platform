#!/usr/bin/env bash
set -euo pipefail
export KUBECONFIG="$PWD/.local/kube/config"
test "$(kubectl config current-context)" = "kind-pd-scoring-lab"
ns=scoring-local
helm upgrade --install scoring-ingress traefik --repo https://traefik.github.io/charts \
  --version 34.4.1 -n scoring-ingress --create-namespace --set service.type=ClusterIP \
  --wait --timeout 5m
dir=.local/kube/tls
mkdir -p "$dir"
if [[ ! -s "$dir/cert.pem" || ! -s "$dir/key.pem" ]] ||
   ! openssl x509 -in "$dir/cert.pem" -noout -checkend 0 >/dev/null 2>&1; then  (umask 077
   openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost \
     -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
     -keyout "$dir/key.pem" -out "$dir/cert.pem")
fi
kubectl -n "$ns" create secret tls scoring-tls --cert="$dir/cert.pem" --key="$dir/key.pem" \
  --dry-run=client -o yaml | kubectl apply -f -
helm upgrade scoring deploy/chart -n "$ns" --reuse-values --set ingress.enabled=true \
  --set ingress.class=scoring-ingress-traefik --set ingress.host=localhost --set network.ingressNamespace=scoring-ingress \
  --wait --timeout 5m
kubectl -n scoring-ingress get service
