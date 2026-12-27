# PdModel Platform

Сервис оценивает вероятность дефолта по 23 признакам кредитной заявки. Вариант A использует градиентный бустинг E5 из PdModel 1.0.0. Вариант B использует нейросеть с двумя скрытыми слоями и ONNX Runtime. Ответ содержит класс, вероятность, порог и версию модели.

```mermaid
flowchart LR
  UI[Браузер] --> Ingress --> Web[Nginx] --> API[FastAPI]
  API --> A[E5]
  API --> B[ONNX]
  API --> Events[(PostgreSQL)]
  Outcome[Исход за следующий месяц] --> Events
  Events --> Drift[Evidently]
```

```mermaid
flowchart LR
  Data[Размеченные данные] --> DAG[Airflow]
  Drift[Устойчивый дрейф] --> DAG
  DAG --> Train[Обучение и валидация]
  Train --> Registry[MLflow]
  Train --> Store[DVC и Object Storage]
  Store --> CI[GitHub Actions]
  CI --> Stage[Staging]
  Stage --> Prod[Production]
```

## Запуск из корня проекта

Потребуются Python 3.12 и архив DVC с контрольной суммой из `artifacts/dvc-remote-manifest.json`. Исходная таблица содержит 30 000 заявок. Копия подготовлена для воспроизводимого разбиения по группам клиентских профилей. Автор датасета - I-Cheng Yeh, лицензия CC BY 4.0. [Данные и лицензия](https://doi.org/10.24432/C55S3H) · [Архив исходного релиза](https://github.com/fire57/PdModel/releases/tag/1.0.0)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements/platform.txt
python -m pip install --no-deps .
python scripts/bootstrap_dvc_remote.py --url https://github.com/fire57/PdModel/releases/download/1.0.0/dvc-remote.tar.gz
python -m uvicorn pd_model.api.app:app --host 127.0.0.1 --port 8000
```

Для локального архива предусмотрены `python scripts/bootstrap_dvc_remote.py --archive /path/to/dvc-remote.tar.gz` и та же проверка SHA-256. Интерактивное описание методов доступно на `/docs`. Рабочий JSON запроса хранится в [sample_request.json](examples/sample_request.json).

```bash
curl -fsS http://127.0.0.1:8000/ready
curl -fsS -H 'Content-Type: application/json' --data-binary @examples/sample_request.json http://127.0.0.1:8000/predict
```

```json
{"default_prediction":0,"default_probability":0.1940442438017148,"threshold":0.5,"model_version":"E5_gb_features-041eb95c974a","schema_version":"credit-v1"}
```

## Новая модель

```bash
python -m pd_model.neural.train --test data/processed/test.csv --output .local/candidates/initial
python -m pd_model.neural.validate .local/candidates/initial/bundle data/processed/test.csv
python -m pd_model.operations.artifacts publish .local/candidates/initial > .local/model.id
python -m pd_model.operations.artifacts fetch "$(cat .local/model.id)" .local/restored/bundle
PD_BUNDLE_DIR=.local/restored/bundle MODEL_RELEASE="$(cat .local/model.id)" python -m uvicorn pd_model.api.app:app --port 8010
```

Без заголовка `X-Experiment-Key` сервис использует основной вариант. Одинаковый обезличенный ключ закрепляет клиента за одной веткой эксперимента. `X-Request-ID` в ответе связывает прогноз с исходом. Ответный заголовок `X-Model-Release` содержит ID комплекта, когда сервис запущен с `MODEL_RELEASE`. Эталон, порог, SHA-256 данных и связь с запуском обучения входят в версию комплекта. MLflow открывается командой `mlflow ui --backend-store-uri sqlite:///mlflow.db`. Параметры обучения, сравнения и мониторинга собраны в [platform.yaml](config/platform.yaml).

## Локальный Kubernetes

Понадобятся Docker, kind, kubectl и Helm 3. Загрузка модели выполняется в initContainer. Хранилище модели, секреты и метаданные отделены от публичного образа API.

```bash
bash scripts/build_images.sh pdplatform dev
bash scripts/local_cluster.sh
export KUBECONFIG="$PWD/.local/kube/config"
SCORING_NAMESPACE=scoring-local bash scripts/observability.sh
kubectl -n scoring-local port-forward service/web 8080:80
```

Форма доступна по адресу `http://127.0.0.1:8080`. Для сверки релиза используется `GET /ready`. Prometheus доступен через `kubectl -n monitoring port-forward service/scoring-observability-prometheus 9090:9090`, Grafana через `kubectl -n monitoring port-forward service/observability-grafana 3000:80`. Дашборд `Кредитный скоринг` объединяет задержку, ошибки и ресурсы кластера. Для HPA нужен Metrics Server. На локальном kind с тестовым сертификатом kubelet допустим аргумент `--kubelet-insecure-tls`.

## Качество и переобучение

По умолчанию pytest проверяет исходники из `src`. API и команды переобучения используют установленный пакет. После изменений в `src` обновите его командой `python -m pip install --no-deps .` в активном окружении. Для проверки установленной версии выполните `python -m pytest -o pythonpath=` без переменной `PYTHONPATH`.

```bash
python -m pytest
python -m black --check src tests scripts orchestration/dags
python -m flake8 src tests scripts orchestration/dags
python -m pd_model.monitoring.windows replay .local/candidates/initial
python -m pd_model.operations.retrain register data/processed/train.csv --heldout data/processed/test.csv
```

Датасет, опубликованный загрузчиком, получает неизменяемый ID. Флаг `--notify` отправляет событие в Airflow. Для поступивших исходов формат CSV - `prediction_id,observed_at,outcome`, время Unix UTC, исход 0 или 1. Загрузка выполняется командой `python -m pd_model.monitoring.windows labels outcomes.csv`. При недостаточном покрытии отображается `awaiting_labels`. Отчёты по сценариям обычного потока, сдвига признаков, изменения исходов и запаздывания меток находятся в [reports/drift](reports/drift).

В суточном окне локального API один релиз обработал 1 911 заявок. PSI распределения вероятностей составил 0,433 для E5 и 0,070 для нейросети при пороге 0,2. На дату расчёта исходы по этим заявкам ещё не поступили. [Отчёт Evidently по событиям PostgreSQL](reports/drift/api-window.json)

DAG `scoring_retrain` запускается по понедельникам в 03:00 UTC и через Airflow API по событиям загрузки и дрифта. PostgreSQL хранит версии данных и базовой модели для каждого запуска. При повторе того же запуска эти версии сохраняются. После принятия кандидата публикуется событие `scoring-candidate` с ID манифеста.

Задача `gate` находит в истории данных обучающую выборку базовой модели по SHA-256 файла `train.csv`. Для порога `monitoring.min_labels` она считает уникальные метки текущей выборки, которых не было в обучающей. Так учитываются поступления за несколько загрузок. Поле `new_labels` в манифесте показывает прирост за одну загрузку. Если обучающая выборка отсутствует в истории, проверка завершается ошибкой.

При первом обучении кандидата сравнивают с E5. При переобучении решение зависит от действующей MLP, закреплённой за запуском. Обе сети обрабатывают одни и те же строки валидации, каждая со своей предобработкой и порогом. По умолчанию допустимо снижение ROC-AUC на 0,015 и увеличение Brier score на 0,01. Версия модели для сравнения и причины отказа записываются в `analysis/evaluation.json` и MLflow. E5 остаётся вариантом A в A/B-тесте.

## Доставка и эксплуатация

Для PR выполняются тесты, линтинг, Great Expectations, проверка Helm и Terraform и сканирование образов Trivy. При изменении `main` workflow публикует проверенные образы в GHCR. Для автоматического развёртывания нужны отдельные GitHub environments `staging` и `production` и Linux runner с Helm и доступом к приватному API Kubernetes. Защита production настраивается в GitHub для тегов `release-*` с подтверждением ревьюера. Staging и production используют одинаковые OCI digest и ID модели. Порядок настройки, проверки и отката описан в [runbook](docs/runbook.md).

[Измерения качества и производительности](reports/benchmarks/README.md) · [Terraform](infrastructure) · [Helm chart](deploy/chart) · [Airflow DAG](orchestration/dags/scoring_retrain.py)
