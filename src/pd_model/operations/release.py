import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from pd_model.operations.artifacts import Store, encoded, identifier

COMPONENTS = ("api", "web", "loader", "trainer")


def commit_id(value):
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Некорректная ревизия Git")
    return value


def image_set(images):
    if set(images) != set(COMPONENTS) or not all(
        re.fullmatch(r"[a-z0-9./:_-]+@sha256:[0-9a-f]{64}", ref)
        for ref in images.values()
    ):
        raise ValueError("Для каждого компонента нужен OCI digest")
    return images


def record_images(store, commit, images):
    key = "builds/" + commit_id(commit)
    raw = encoded(image_set(images))
    existing = store.optional(key)
    if existing is not None and existing != raw:
        raise ValueError("Для этой ревизии уже опубликована другая сборка")
    store.write(key, raw)


def staging_model(store):
    current = store.optional("channels/staging-model")
    if current is not None:
        return identifier(current.decode().strip())
    initial = os.getenv("INITIAL_MODEL_RELEASE", "").strip()
    if not initial:
        raise ValueError("Для первого выпуска в staging нужен INITIAL_MODEL_RELEASE")
    return identifier(initial)


def assemble(store, commit, model_id):
    model = store.get("models", model_id)
    if model["accepted"] is not True:
        raise ValueError("Кандидат отклонён на валидации")
    images = image_set(json.loads(store.read("builds/" + commit_id(commit))))
    return store.put(
        "releases", {"model": model_id, "commit": commit, "images": images}
    )


def helm(*args, json_result=False):
    result = subprocess.run(
        ["helm", *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE if json_result else None,
    )
    return json.loads(result.stdout) if json_result else None


def smoke(url, expected, attempts=1):
    body = json.loads(Path("examples/sample_request.json").read_text())
    with httpx.Client(base_url=url, timeout=10) as client:
        for _ in range(attempts):
            response = client.get("/ready")
            response.raise_for_status()
            ready = response.json()
            if ready["release"] != expected or ready["status"] != "ready":
                raise ValueError("API сообщает другую версию комплекта")
            prediction = client.post("/predict", json=body)
            prediction.raise_for_status()
            data = prediction.json()
            if (
                data["model_version"] != ready["model_version"]
                or not 0 <= data["default_probability"] <= 1
                or data["default_prediction"]
                != int(data["default_probability"] >= data["threshold"])
            ):
                raise ValueError("Проверка прогноза не прошла")
            if attempts > 1:
                time.sleep(0.4)


def observe(url, namespace):
    if not re.fullmatch(r"[a-z0-9-]+", namespace):
        raise ValueError("Некорректный namespace")
    base = 'namespace="' + namespace + '",route="/predict"'
    total = "sum(increase(scoring_http_requests_total{" + base + "}[2m]))"
    bad = "sum(increase(scoring_http_requests_total{" + base + ',status=~"5.."}[2m]))'
    p95 = (
        "histogram_quantile(.95,sum by(le)(rate(scoring_http_duration_seconds_bucket{"
        + base
        + "}[2m])))"
    )

    def scalar(query):
        response = httpx.get(
            url.rstrip("/") + "/api/v1/query", params={"query": query}, timeout=12
        )
        response.raise_for_status()
        values = response.json()["data"]["result"]
        return float(values[0]["value"][1]) if values else float("nan")

    if not (
        scalar(total) >= 5
        and scalar("(" + bad + " or vector(0))/" + total) <= 0.01
        and scalar(p95) <= 0.15
    ):
        raise RuntimeError("Метрики релиза выходят за SLO или отсутствуют")


def deploy(store, release_id, environment, commit):
    descriptor = store.get("releases", release_id)
    if descriptor["commit"] != commit_id(commit):
        raise ValueError("Версия кода манифеста отличается от текущей")
    images = image_set(descriptor["images"])
    model = identifier(descriptor["model"])
    if store.get("models", model)["accepted"] is not True:
        raise ValueError("Модель не прошла проверку качества")
    approval_key = "staging/" + release_id
    if environment == "production" and store.optional(approval_key) != encoded(
        descriptor
    ):
        raise ValueError("Релиз не прошёл staging")
    ns, url = os.environ["SCORING_NAMESPACE"], os.environ["SCORING_URL"]
    prom = os.environ["PROMETHEUS_URL"]
    listing = helm(
        "list", "-n", ns, "-a", "--filter", "^scoring$", "-o", "json", json_result=True
    )
    previous = None
    if listing:
        values = helm(
            "get", "values", "scoring", "-n", ns, "-o", "json", json_result=True
        )
        if listing[0]["status"] == "deployed":
            previous = (listing[0]["revision"], values["modelRelease"])
            if values.get("deploymentId") == release_id:
                smoke(url, model)
                if environment == "staging" and store.optional(approval_key) is None:
                    for _ in range(4):
                        smoke(url, model, attempts=12)
                        time.sleep(15)
                    observe(prom, ns)
                    store.write(approval_key, encoded(descriptor))
                store.write("channels/" + environment + "-model", model.encode())
                return
    config = json.loads(os.environ["SCORING_VALUES"])
    config.update({"images": images, "modelRelease": model, "deploymentId": release_id})
    upgraded = False
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as spec:
            json.dump(config, spec)
            spec.flush()
            helm(
                "upgrade",
                "--install",
                "scoring",
                "deploy/chart",
                "-n",
                ns,
                "-f",
                spec.name,
                "--atomic",
                "--wait",
                "--timeout",
                os.getenv("SCORING_ROLLOUT_TIMEOUT", "5m"),
            )
        upgraded = True
        for _ in range(4):
            smoke(url, model, attempts=12)
            time.sleep(15)
        observe(prom, ns)
        if environment == "staging":
            store.write(approval_key, encoded(descriptor))
        store.write("channels/" + environment + "-model", model.encode())
    except Exception:
        if previous:
            if upgraded:
                helm(
                    "rollback",
                    "scoring",
                    str(previous[0]),
                    "-n",
                    ns,
                    "--wait",
                    "--timeout",
                    "5m",
                )
            smoke(url, previous[1])
        elif upgraded:
            helm("uninstall", "scoring", "-n", ns, "--wait")
        raise


def main():
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="action", required=True)
    p = sub.add_parser("images")
    p.add_argument("commit")
    p.add_argument("json", type=Path)
    p = sub.add_parser("pack")
    p.add_argument("commit")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("model_id", nargs="?")
    source.add_argument("--from-staging", action="store_true")
    p = sub.add_parser("deploy")
    p.add_argument("environment", choices=["staging", "production"])
    p.add_argument("commit")
    p.add_argument("release")
    args = cli.parse_args()
    store = Store()
    if args.action == "images":
        record_images(store, args.commit, json.loads(args.json.read_text()))
    elif args.action == "pack":
        model_id = staging_model(store) if args.from_staging else args.model_id
        print(assemble(store, args.commit, model_id))
    else:
        deploy(store, args.release, args.environment, args.commit)


if __name__ == "__main__":
    main()
