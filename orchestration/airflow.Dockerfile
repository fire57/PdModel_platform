FROM apache/airflow:3.1.3
COPY --chown=airflow:root orchestration/dags /opt/airflow/dags
