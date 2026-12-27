# Эксплуатация скоринга

## Выпуск

В GitHub environments задаются `SCORING_NAMESPACE`, `SCORING_URL`, `PROMETHEUS_URL`, `RELEASE_STORE` и `SCORING_VALUES`. Последняя переменная содержит JSON со значениями Helm для данного окружения. В неё входят URI закрытого хранилища релизов, DVC remote, домен Ingress, имя секрета TLS, разрешённые CIDR объектов и базы событий. `SCORING_KUBECONFIG`, `DEPLOY_ACCESS_KEY` и `DEPLOY_SECRET_KEY` хранятся в secrets окружения. Runner в приватной сети должен иметь права Helm в namespace приложения. Доступ к production ограничивает правило защиты окружения.

При пуше в `main` новые образы объединяются с моделью из `channels/staging-model` в `RELEASE_STORE`. Если указатель отсутствует, используется ID принятого комплекта из `INITIAL_MODEL_RELEASE` в окружении `staging`. После первого успешного выпуска эту переменную можно удалить. Тогда при потере указателя сборка манифеста остановится.

Событие `scoring-candidate` требует явного `client_payload.model_id`. Указатель обновляется после успешной проверки релиза. Если он пуст или повреждён, перед повторным пушем сверяют `modelRelease` в Helm и `release` в ответе `/ready` и восстанавливают ID проверенного комплекта в хранилище.

Оба окружения должны видеть одни и те же проверенные объекты `models/`, `builds/`, `releases/` и `staging/`. Для автора сборки доступна запись OCI digest, для production достаточно чтения пакета и записи указателя своего окружения. Каждый initContainer использует read-only ключ `scoring-loader`. API использует отдельный секрет `scoring-runtime` с `DATABASE_URL`.

Зелёный staging записывает подтверждение на SHA-256 полного манифеста образов и модели. Для продвижения используют тег `release-<ID манифеста>` на той же ревизии кода. После обновления проверяются реальный прогноз, идентификатор релиза, p95 и доля ошибок из Prometheus. При неудачном обновлении Helm восстанавливает прошлую ревизию. При нарушении SLO после выкладки откат выполняет клиент доставки. После первого неудачного выпуска подтверждение staging отсутствует.

```bash
helm -n "$SCORING_NAMESPACE" history scoring
helm -n "$SCORING_NAMESPACE" get values scoring -o json
kubectl -n "$SCORING_NAMESPACE" rollout status deployment/api
curl -fsS "$SCORING_URL/ready"
curl -fsS -H 'Content-Type: application/json' --data-binary @examples/sample_request.json "$SCORING_URL/predict"
```

Для ручного отката выбирают прошлую успешную ревизию `helm history` и выполняют `helm rollback scoring "$REVISION" -n "$SCORING_NAMESPACE" --wait`. Сверяют `modelRelease`, digest образов и `/ready`. Если активный указатель канала был изменён, возвращают его к ID восстановленного комплекта до следующего запуска переобучения.

## Восстановление модели из kind

При локальном выпуске `python scripts/local_release.py "$MODEL_ID"` читает описание принятой модели с узла кластера `pd-scoring-lab`. Скрипт загружает недостающие объекты из kind и восстанавливает `bundle` и `analysis` через DVC во временном каталоге. Если контрольные суммы или версия расходятся, выпуск останавливается до обращения к Helm.

Режим `--sync-only` восстанавливает модель, указанную в `.local/store/channels/staging-model`, без развёртывания. Выполните команды из корня проекта при работающем kind.

```bash
source .venv/bin/activate
export PATH="$PWD/.local/bin:$PATH"
python scripts/local_release.py --sync-only
```

По умолчанию объекты сохраняются в `.local/dvc`, а описание модели в `.local/store/models`. Для другой версии передайте её ID после `--sync-only`. Существующие объекты и указатели версий сохраняются. При повторном запуске для той же версии ожидается `DVC_SYNC_OK` с `added=0 bytes=0`.

## Ошибки и уведомления

| Симптом | Где проверить | Действие и признак восстановления |
| --- | --- | --- |
| Растут 5xx | `sum by (namespace) (increase(scoring_http_requests_total{route="/predict",status=~"5.."}[1m]))`. В Loki запрос `{container="api"} \|= "request_id"`. | Проверить доступность PostgreSQL и секрет подключения. Восстановить доступ или откатить релиз. Готовый API должен вернуть 200 на контрольную заявку, алерт `ScoringHttpErrors` перейдёт в `resolved`. |
| InitContainer отверг модель | `{container="model-loader"} \|= "model_load_failed"`. Команда `kubectl logs POD -c model-loader`. | Сравнить SHA-256 манифеста, DVC pointer, права объекта и namespace секрета. Развернуть последний проверенный манифест. Дождаться успешной загрузки на всех репликах и закрытия `ScoringModelLoadFailed`. |
| У API нет готовых реплик | `kube_deployment_status_replicas_available{deployment="api"}` и события `kubectl describe deployment/api`. | Проверить лимиты, состояние узлов, образы, PVC и probes. Восстановить ёмкость или выполнить rollback. Проверить минимум две Ready-реплики и доступ через веб-сервис. |
| Задержка выше порога | `histogram_quantile(0.95,sum by (le)(rate(scoring_http_duration_seconds_bucket{route="/predict"}[2m])))`. | Сопоставить RPS, CPU, ожидание записи в БД и HPA. Повторить HTTP-замер с той же интенсивностью. |
| Мало размеченных исходов | В JSON окна сравнить число наблюдений, количество меток и покрытие. | Проверить `prediction_id` и время появления факта. Пересчитать созревшее окно после загрузки меток. |
| Пустое окно Evidently | Сопоставить границы `start` и `end` в UTC, версию модели и ID релиза с таблицами `predictions` и `prediction_releases`. | Для повторного расчёта в окружении задания выполнить `python -m pd_model.monitoring.daily --as-of "$AS_OF"`. Указать время расчёта следующего дня в ISO 8601 с часовым поясом. Сверить поля `as_of` и `rows` в сохранённом отчёте. |
| Сигнал дрифта | В отчёте окна сравнить PSI, Brier score и сдвиг частоты дефолтов внутри диапазонов риска. | Проверить версию входного преобразования и сдвиг состава заявок. После двух последовательных окон с сигналом и достаточных новых меток запускается оценка кандидата. |

Локальный получатель уведомлений доступен через `kubectl -n monitoring logs deploy/scoring-receiver`. В промышленном окружении URL webhook в `observability/prometheus-values.yaml` заменяется адресом службы дежурства. Данные заявок и таблица исходов доступны сервисным ролям в PostgreSQL. В Grafana и логах остаются технические поля. [Правила Prometheus](../observability/rules.yaml) · [Правило Loki](../observability/log-alerts.yaml)

## Yandex Cloud

По умолчанию Terraform и Helm используют CPU. В этом режиме группа GPU отсутствует, параметры `gpu_*` можно пропустить. При возврате с CUDA сначала перевести API на CPU, затем проверить план удаления GPU-узлов.

Для CUDA в Terraform задать `scoring_device = "cuda"`, `gpu_zone`, `gpu_platform`, `gpu_cores` и `gpu_memory`. При сборке API указать `SCORING_DEVICE=cuda`, а в значениях Helm для окружения задать `"device": "cuda"`. Каждая реплика API запрашивает один GPU. HPA поддерживает от 2 до 6 реплик. Группа стартует с двух узлов по одному GPU и может вырасти до семи, чтобы при обновлении шести реплик разместить ещё одну (`maxSurge: 1`, `maxUnavailable: 0`).

Для каждого окружения с CUDA проверить квоту на семь GPU в выбранной зоне. [Автомасштабируемая группа Yandex Cloud](https://yandex.cloud/ru/docs/managed-kubernetes/concepts/autoscale) размещается в одной зоне. При замене группы с фиксированным размером проверить в плане пересоздание узлов и порядок перевода нагрузки.

Локальная проверка из корня проекта после `terraform init -backend=false` в обоих окружениях выполняется командой `python -m pytest -v infrastructure/tests`. Нужны Terraform и Helm в `PATH`. Тест сопоставляет манифесты Helm с планами тестового провайдера без доступа к облаку.

1. Для staging и production выделить каталоги, непересекающиеся подсети и роли. Проверить бюджет Managed Kubernetes, узлов, внешнего адреса, дисков и балансировщика.
2. В `infrastructure/bootstrap` задать `TF_VAR_bucket`, `TF_VAR_folder_id`, `TF_VAR_cloud_id` и учётные данные провайдера. Выполнить `terraform init`, `terraform plan` и после просмотра плана `terraform apply`. Начальное состояние хранить в защищённом хранилище. В закрытом бакете включено версионирование, в YDB создаётся таблица блокировок через `python infrastructure/bootstrap/lock.py "$LOCK_ENDPOINT"`. Endpoint возвращает `terraform -chdir=infrastructure/bootstrap output -raw lock_endpoint`.
3. Файл `backend.hcl` вне репозитория содержит `bucket`, `dynamodb_table = "scoring-locks"` и `endpoints = { s3 = "https://storage.yandexcloud.net", dynamodb = "<document API endpoint>" }`. Доступ к ключам состояния разделяют по префиксам staging и production. Для Object Storage и YDB используются переменные окружения AWS. Параметры Managed Kubernetes, GPU и списки CIDR задаются через `TF_VAR_*` или закрытый `.tfvars` согласно `variables.tf`. Выбор версии кластера и GPU зависит от доступности в каталоге.
4. Для каждого окружения выполнить `terraform init -backend-config=/path/to/backend.hcl`, `terraform validate`, `terraform plan -out=release.tfplan`. После согласования применить сохранённый план. Повторный `terraform plan -detailed-exitcode` должен завершиться с кодом 0. Параллельный `plan -lock-timeout=0s` при занятом state должен дождаться освобождения или завершиться ошибкой блокировки.
5. В приватной сети настроить доступ runner, Ingress-контроллер, DNS и TLS, Metrics Server. Для CUDA установить драйверы и device plugin NVIDIA. Создать namespace и секреты приложения, мониторинга, Airflow и MLflow. Для PostgreSQL выделить отдельные базы и роли приложения, переобучения, Airflow и MLflow. Для Kubernetes со включённым NetworkPolicy проверить запрос разрешённого frontend и отказ из постороннего namespace.
6. Установить мониторинг `SCORING_NAMESPACE=... bash scripts/observability.sh` после первого `helm upgrade --install scoring deploy/chart`. Выставить время хранения и ёмкость PVC для ожидаемой нагрузки. Для GPU добавить сбор DCGM Exporter в Prometheus. Сопоставить доступность обеих групп узлов, распределение реплик и результаты CPU/GPU-замеров из [методики](../reports/benchmarks/README.md).

Для удаления платного стенда сначала остановить DAG и CronJob, удалить релизы приложений, балансировщики и служебные PVC после резервного копирования. В Terraform удалить ресурсы кластера и сети по проверенному плану разрушения. Бакеты версий и состояние имеют `prevent_destroy`. Объекты моделей, исходы и историю сохранённых версий удаляют только в соответствии со сроками хранения. Проверить в каталоге оставшиеся диски, внешние IP и группы GPU.

## Airflow и MLflow

Helm chart `orchestration/chart` устанавливает внутренний MLflow и ежедневный расчёт окон Evidently. Для MLflow задаются `MLFLOW_BACKEND_STORE_URI`, `MLFLOW_S3_ENDPOINT_URL` и учётные данные отдельного префикса артефактов. Их читает только секрет `scoring-tracking`. `scoring-training` содержит `DATABASE_URL`, `DVC_REMOTE`, `RELEASE_STORE`, `S3_ENDPOINT_URL`, `MLFLOW_TRACKING_URI`, `MODEL_RELEASE`, `AIRFLOW_API_URL` и `AIRFLOW_API_TOKEN`. Отдельный секрет `scoring-monitor` даёт CronJob доступ к базе событий, эталонам и API Airflow. Для отправки события GitHub секрет `scoring-dispatch` дополнительно передаёт `DISPATCH_MODE=github`, `GITHUB_REPOSITORY` и `DISPATCH_TOKEN`. Токен имеет право dispatch в репозиторий. Развернуть оба компонента в приватной сети.

```bash
helm upgrade --install training orchestration/chart -n scoring-training --create-namespace --set-string image="$TRAINER_IMAGE" --set-string artifactRoot="$MLFLOW_ARTIFACT_ROOT" --set-string modelRelease="$MODEL_RELEASE"
kubectl apply -f orchestration/training-rbac.yaml
helm upgrade --install airflow airflow --repo https://airflow.apache.org --version 1.18.0 -n airflow --create-namespace -f orchestration/airflow-values.yaml --set-string defaultAirflowRepository="$AIRFLOW_REPOSITORY" --set-string defaultAirflowTag="$AIRFLOW_TAG" --set-string 'env[0].name=SCORING_TRAINER_IMAGE' --set-string "env[0].value=$TRAINER_IMAGE"
```

До установки создать в namespace Airflow секрет `airflow-metadata` с ключом `connection` для PostgreSQL, `airflow-jwt` с `jwt-secret` и `airflow-fernet` с `fernet-key`. Образ Airflow собирается из `orchestration/airflow.Dockerfile`. Образы и схемы мигрируют согласованно с версией выбранного Helm chart. [Эксплуатация официального chart](https://airflow.apache.org/docs/helm-chart/stable/production-guide.html)
