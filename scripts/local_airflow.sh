#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
export KUBECONFIG="$root/.local/kube/config"
cluster=pd-scoring-lab
ns=scoring-training
test "$(kubectl config current-context)" = "kind-$cluster"
test -s .local/model.id
test -s .local/store/channels/latest-data
kubectl -n scoring-local apply -f deploy/local/postgres.yaml
kind load docker-image pdplatform-trainer:dev pdplatform-airflow:dev --name "$cluster"
for node in $(kind get nodes --name "$cluster"); do
  docker cp .local/store/. "$node:/var/local/scoring/store/"
  docker cp .local/dvc/. "$node:/var/local/scoring/dvc/"
  docker exec "$node" mkdir -p /var/local/scoring/mlflow /var/local/scoring/training
  docker exec "$node" chown -R 10001:10001 /var/local/scoring
done
kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n "$ns" create secret generic scoring-tracking \
  --from-literal=MLFLOW_BACKEND_STORE_URI=sqlite:////objects/mlflow/registry.db \
  --dry-run=client -o yaml | kubectl apply -f -
for secret in scoring-training scoring-dispatch; do
  kubectl -n "$ns" create secret generic "$secret" \
    --from-literal=DATABASE_URL=sqlite:////objects/training/ledger.db \
    --from-literal=MLFLOW_TRACKING_URI=http://scoring-mlflow:5000 \
    --from-literal=DVC_REMOTE=/objects/dvc --from-literal=RELEASE_STORE=/objects/store \
    --from-literal=MODEL_RELEASE="$(cat .local/model.id)" --from-literal=DISPATCH_MODE=local \
    --dry-run=client -o yaml | kubectl apply -f -
done
kubectl -n scoring-local get secret scoring-runtime -o json |
  python3 -c 'import base64,json,sys; old=json.load(sys.stdin)["data"]["DATABASE_URL"]; url=base64.b64decode(old).decode().replace("@scoring-db/","@scoring-db.scoring-local/"); print(json.dumps({"apiVersion":"v1","kind":"Secret","metadata":{"name":"scoring-monitor","namespace":"scoring-training"},"stringData":{"DATABASE_URL":url,"DVC_REMOTE":"/objects/dvc","RELEASE_STORE":"/objects/store","AIRFLOW_NOTIFY_MODE":"outbox"}}))' |
  kubectl apply -f -
kubectl -n "$ns" create configmap scoring-local-template --from-file=orchestration/local-pod.yaml \
    --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install training orchestration/chart -n "$ns" --set image=pdplatform-trainer:dev \
    --set artifactRoot=/objects/mlflow/artifacts --set hostPath=/var/local/scoring \
    --set modelRelease="$(cat .local/model.id)" --wait --timeout 5m
kubectl -n "$ns" create serviceaccount scoring-local-airflow --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f orchestration/training-rbac.yaml
kubectl -n "$ns" create rolebinding scoring-local-airflow --role=scoring-worker-pods \
    --serviceaccount="$ns:scoring-local-airflow" --dry-run=client -o yaml | kubectl apply -f -
job="scoring-dag-$(date +%s)"
kubectl -n "$ns" create -f - <<YAML
apiVersion: batch/v1
kind: Job
metadata: {name: $job}
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 7200
  template:
    spec:
      restartPolicy: Never
      serviceAccountName: scoring-local-airflow
      containers:
        - name: airflow
          image: pdplatform-airflow:dev
          imagePullPolicy: IfNotPresent
          command: [bash, -ec]
          args:
            - |
              airflow db migrate
              airflow dags test scoring_retrain 2025-12-01T03:00:00Z
              airflow dags test -c '{"reason":"data"}' scoring_retrain 2025-12-02T03:00:00Z
              airflow dags test -c '{"reason":"drift"}' scoring_retrain 2025-12-03T03:00:00Z
          env:
            - {name: AIRFLOW_HOME, value: /tmp/airflow}
            - {name: AIRFLOW__CORE__DAGS_FOLDER, value: /opt/airflow/dags}
            - {name: AIRFLOW__CORE__LOAD_EXAMPLES, value: 'False'}
            - {name: SCORING_TRAINER_IMAGE, value: pdplatform-trainer:dev}
            - {name: SCORING_POD_TEMPLATE, value: /config/local-pod.yaml}
          volumeMounts: [{name: template, mountPath: /config}]
      volumes: [{name: template, configMap: {name: scoring-local-template}}]
YAML
kubectl -n "$ns" wait --for=condition=complete --timeout=15m "job/$job" || {
  kubectl -n "$ns" logs "job/$job" --tail=80
  exit 1
}
kubectl -n "$ns" logs "job/$job" | grep -E 'DagRun Finished|Marking run|DAG Run' | tail -12
