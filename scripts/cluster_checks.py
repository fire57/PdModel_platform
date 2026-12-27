import argparse
import concurrent.futures
import json
import os
import subprocess
import time
from pathlib import Path

import httpx

from pd_model.config import read_json, write_json
from pd_model.operations.artifacts import Store

NS = "scoring-local"


def run(*args, timeout=300, check=True):
    return subprocess.run(
        args, text=True, capture_output=True, timeout=timeout, check=check
    )


def kube(*args, namespace=NS):
    return run("kubectl", "-n", namespace, *args).stdout


def helm_flags(*args):
    return [
        "helm",
        "upgrade",
        "scoring",
        "deploy/chart",
        "-n",
        NS,
        "--reuse-values",
        "--wait",
        *args,
    ]


def until(predicate, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(3)
    raise TimeoutError(predicate.__name__)


def probe(base, payload, done):
    samples = []
    with httpx.Client(base_url=base, timeout=5) as client:
        while not done.is_set():
            start = time.monotonic()
            try:
                response = client.post("/predict", json=payload)
                status = response.status_code
            except httpx.HTTPError:
                status = 0
            samples.append([status, round((time.monotonic() - start) * 1000, 3)])
            done.wait(0.15)
    return samples


def availability(base, data, fault):
    import threading
    import numpy as np

    ready = httpx.get(base + "/ready").json()
    done = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        traffic = pool.submit(probe, base, data, done)
        try:
            time.sleep(2)
            if fault == "pod":
                names = kube("get", "pods", "-l", "app=scoring-api", "-o", "name")
                kube("delete", names.splitlines()[0], "--wait=false")
            else:
                kube("rollout", "restart", "deployment/api")
            time.sleep(2)
            kube("rollout", "status", "deployment/api", "--timeout=240s")
            time.sleep(3)
        finally:
            done.set()
        samples = traffic.result()
    assert httpx.get(base + "/ready").json()["release"] == ready["release"]
    errors = sum(status != 200 for status, _ in samples)
    return {
        "samples": samples,
        "errors": errors,
        "requests": len(samples),
        "p95_ms": float(np.percentile([ms for _, ms in samples], 95)),
    }


def receipts():
    lines = kube(
        "logs", "deployment/scoring-receiver", namespace="monitoring"
    ).splitlines()
    return [json.loads(line) for line in lines if line.startswith('{"alert"')]


def alert_drill(base, body):
    cluster = "pd-scoring-lab"
    release = httpx.get(base + "/ready").json()["release"]
    state = Store()
    broken = dict(state.get("models", release), bundle_sha256="0" * 64)
    bad = state.put("models", broken)
    for node in run("kind", "get", "nodes", "--name", cluster).stdout.split():
        run(
            "docker",
            "cp",
            str(Path(state.uri) / "models" / (bad + ".json")),
            node + ":/var/local/scoring/store/models/",
        )
        run(
            "docker",
            "exec",
            node,
            "chmod",
            "a+r",
            "/var/local/scoring/store/models/" + bad + ".json",
        )
    start = len(receipts())

    def observed(name, status):
        return any(
            x["alert"] == name and x["status"] == status for x in receipts()[start:]
        )

    try:
        kube("scale", "statefulset/scoring-db", "--replicas=0")
        until(
            lambda: not kube(
                "get", "pods", "-l", "app=scoring-db", "-o", "name"
            ).strip(),
            90,
        )
        end = time.monotonic() + 110
        with httpx.Client(base_url=base, timeout=12) as client:
            while time.monotonic() < end:
                for _ in range(4):
                    client.post("/predict", json=body)
                if observed("ScoringHttpErrors", "firing"):
                    break
                time.sleep(3)
        if not observed("ScoringHttpErrors", "firing"):
            raise RuntimeError("Не получено уведомление ScoringHttpErrors")
    finally:
        kube("scale", "statefulset/scoring-db", "--replicas=1")
        kube("rollout", "status", "statefulset/scoring-db", "--timeout=180s")
    assert httpx.post(base + "/predict", json=body).status_code == 200
    fault = run(
        *helm_flags(
            "--set-string", "modelRelease=" + bad, "--atomic", "--timeout", "130s"
        ),
        timeout=310,
        check=False,
    )
    if fault.returncode == 0 or httpx.get(base + "/ready").json()["release"] != release:
        raise RuntimeError("Некорректный комплект не был откачен")
    until(lambda: observed("ScoringModelLoadFailed", "firing"))
    until(
        lambda: all(
            observed(n, "resolved")
            for n in ("ScoringModelLoadFailed", "ScoringHttpErrors")
        ),
        240,
    )
    return {"restored_release": release, "alerts": receipts()[start:]}


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("check", choices=["pod", "rolling", "alerts"])
    cli.add_argument("--url", required=True)
    args = cli.parse_args()
    root = Path(".local/kube/config").resolve()
    os.environ["KUBECONFIG"] = str(root)
    if (
        run("kubectl", "config", "current-context").stdout.strip()
        != "kind-pd-scoring-lab"
    ):
        raise ValueError("Проверка разрешена только в локальном kind-pd-scoring-lab")
    body = read_json("examples/sample_request.json")
    result = (
        alert_drill(args.url, body)
        if args.check == "alerts"
        else availability(args.url, body, args.check)
    )
    write_json(Path("reports/benchmarks") / ("cluster-" + args.check + ".json"), result)
    print(
        args.check, result.get("requests"), result.get("errors"), result.get("p95_ms")
    )


if __name__ == "__main__":
    main()
