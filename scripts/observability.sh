#!/usr/bin/env bash
set -euo pipefail
ns="${SCORING_NAMESPACE:?set SCORING_NAMESPACE}"
obs=monitoring
kubectl create namespace "$obs" --dry-run=client -o yaml | kubectl apply -f -
for pair in scoring-loki:loki.yaml scoring-log-rules:log-alerts.yaml scoring-alloy:alloy.alloy scoring-receiver:receiver.py; do
  kubectl -n "$obs" create configmap "${pair%:*}" --from-file="observability/${pair#*:}" --dry-run=client -o yaml | kubectl apply -f -
done
kubectl -n "$obs" create configmap scoring-target --from-literal=namespace="$ns" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n "$obs" create configmap scoring-dashboard --from-file=observability/dashboard.json --dry-run=client -o yaml |
  kubectl label --local -f - grafana_dashboard=1 -o yaml | kubectl apply -f -
helm upgrade --install observability kube-prometheus-stack --repo https://prometheus-community.github.io/helm-charts \
  -n "$obs" --version 69.8.2 -f observability/prometheus-values.yaml --wait --timeout 10m
kubectl -n "$obs" apply -f observability/stack.yaml -f observability/rules.yaml
kubectl -n "$obs" rollout status deploy/loki --timeout=240s
helm upgrade scoring deploy/chart -n "$ns" --reuse-values --set metrics.serviceMonitor=true --wait --timeout 5m
