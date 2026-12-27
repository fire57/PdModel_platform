from datetime import datetime, timedelta, timezone
import os

from airflow.sdk import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from kubernetes.client import models as k8s


def worker(step):
    secret = "scoring-dispatch" if step == "dispatch" else "scoring-training"
    return KubernetesPodOperator(
        task_id=step,
        name="scoring-" + step,
        namespace=os.environ.get("TRAINING_NAMESPACE", "scoring-training"),
        image=os.environ["SCORING_TRAINER_IMAGE"],
        arguments=[
            step,
            "--run",
            "{{ run_id }}",
            "--conf",
            "{{ dag_run.conf | tojson }}",
        ],
        env_from=[k8s.V1EnvFromSource(secret_ref=k8s.V1SecretEnvSource(name=secret))],
        in_cluster=True,
        pod_template_file=os.getenv("SCORING_POD_TEMPLATE"),
        image_pull_policy="IfNotPresent",
        service_account_name="scoring-task",
        get_logs=True,
        on_finish_action="delete_pod",
        skip_on_exit_code=99,
        execution_timeout=timedelta(minutes=90 if step == "train" else 10),
        container_resources=k8s.V1ResourceRequirements(
            requests={
                "cpu": "1" if step == "train" else "100m",
                "memory": "2Gi" if step == "train" else "512Mi",
            },
            limits={
                "cpu": "2" if step == "train" else "1",
                "memory": "4Gi" if step == "train" else "1Gi",
            },
        ),
    )


with DAG(
    dag_id="scoring_retrain",
    schedule="0 3 * * 1",
    start_date=datetime(2025, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=2,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=3)},
    tags=["scoring"],
) as dag:
    worker("gate") >> worker("train") >> worker("dispatch")
