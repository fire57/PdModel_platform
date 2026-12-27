#!/usr/bin/env bash
set -euo pipefail
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cat > "$work/api.Dockerfile" <<'DOCKER'
FROM python:3.12-slim
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd -g 10001 scoring && useradd -u 10001 -g scoring -M scoring && mkdir -p /app/.local && chown scoring:scoring /app/.local
COPY requirements/serving.txt /tmp/serving.txt
RUN pip install --no-cache-dir -r /tmp/serving.txt
COPY src ./src
COPY params.yaml .
USER 10001:10001
EXPOSE 8000
CMD ["python","-m","uvicorn","pd_model.api.app:app","--host","0.0.0.0","--port","8000","--no-access-log"]
DOCKER
cat > "$work/web.Dockerfile" <<'DOCKER'
FROM alpine:3.24
RUN apk add --no-cache 'nginx>=1.30.7-r0'
COPY frontend/nginx-main.conf /etc/nginx/nginx.conf
COPY frontend/nginx.conf /etc/nginx/scoring.conf
COPY frontend/index.html frontend/style.css frontend/app.js /usr/share/nginx/html/
COPY examples/sample_request.json /usr/share/nginx/html/example.json
USER 101:101
EXPOSE 8080
STOPSIGNAL SIGQUIT
CMD ["nginx","-e","stderr","-g","daemon off;"]
DOCKER
for c in api web; do
  docker build -f "$work/$c.Dockerfile" -t "pdplatform-$c:single" .
done
mkdir -p reports/benchmarks
docker image inspect pdplatform-api:single pdplatform-api:dev pdplatform-web:single pdplatform-web:dev pdplatform-loader:dev pdplatform-trainer:dev \
  --format '{{index .RepoTags 0}},{{.Os}}/{{.Architecture}},{{.Size}}' > "$work/data"
{ echo 'image,platform,size_bytes'; cat "$work/data"; } > reports/benchmarks/images.csv
