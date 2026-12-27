FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONPATH=/app/src HOME=/tmp
WORKDIR /app

FROM base AS api-build
ARG SCORING_DEVICE=cpu
COPY requirements/serving.txt /tmp/serving.txt
RUN if [ "$SCORING_DEVICE" = cuda ]; then sed -i 's/^onnxruntime==/onnxruntime-gpu[cuda,cudnn]==/' /tmp/serving.txt; fi && pip wheel --wheel-dir /wheels -r /tmp/serving.txt

FROM base AS loader-build
COPY requirements/loader.txt /tmp/loader.txt
RUN pip wheel --wheel-dir /wheels -r /tmp/loader.txt

FROM base AS runtime
RUN groupadd -g 10001 scoring && useradd -u 10001 -g scoring -M scoring && mkdir -p /app/.local && chown scoring:scoring /app/.local

FROM runtime AS api
RUN --mount=type=bind,from=api-build,source=/wheels,target=/wheels pip install --no-index /wheels/*.whl
COPY src ./src
COPY params.yaml .
USER 10001:10001
EXPOSE 8000
CMD ["python","-m","uvicorn","pd_model.api.app:app","--host","0.0.0.0","--port","8000","--no-access-log"]

FROM runtime AS loader
RUN --mount=type=bind,from=loader-build,source=/wheels,target=/wheels pip install --no-index /wheels/*.whl
COPY src ./src
COPY params.yaml .
ENV DVC_NO_ANALYTICS=true
USER 10001:10001
ENTRYPOINT ["python","-m","pd_model.operations.artifacts"]

FROM runtime AS trainer
COPY requirements.txt /tmp/base.txt
COPY requirements/platform.txt requirements/loader.txt /tmp/
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu 'torch==2.8.0' && pip install --no-cache-dir -r /tmp/base.txt -r /tmp/platform.txt -r /tmp/loader.txt
COPY src ./src
COPY params.yaml .
COPY config ./config
COPY data/expectations ./data/expectations
ENV MLFLOW_DISABLE_AGENT_HINT=1 MLFLOW_DISABLE_TELEMETRY=true DVC_NO_ANALYTICS=true
USER 10001:10001
ENTRYPOINT ["python","-m","pd_model.operations.retrain"]
