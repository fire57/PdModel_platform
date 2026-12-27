#!/usr/bin/env bash
set -euo pipefail
registry="${1:?registry/image prefix}"
revision="${2:?Git revision or local tag}"
for name in api loader trainer web; do
  if [[ "$name" == web ]]; then
    docker build -f deploy/frontend.Dockerfile -t "$registry-$name:$revision" .
  else
    docker build --target "$name" -f deploy/backend.Dockerfile -t "$registry-$name:$revision" .
  fi
done
