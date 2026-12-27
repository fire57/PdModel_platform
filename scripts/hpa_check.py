import argparse
import asyncio
import json
import os
from pathlib import Path

import httpx

from pd_model.config import read_json, write_json
from cluster_checks import NS, helm_flags, kube, run


async def exercise(url):
    if (
        run("kubectl", "config", "current-context").stdout.strip()
        != "kind-pd-scoring-lab"
    ):
        raise ValueError("Проверка предназначена для kind-pd-scoring-lab")
    run(
        *helm_flags(
            "--set",
            "autoscaling.enabled=true",
            "--set",
            "autoscaling.min=2",
            "--set",
            "autoscaling.max=4",
            "--set",
            "autoscaling.cpu=60",
        )
    )
    payload = read_json("examples/sample_request.json")
    errors = 0
    replies = 0
    samples = []
    running = True
    loop = asyncio.get_running_loop()
    start = loop.time()

    async def record(phase):
        obj = json.loads(
            await asyncio.to_thread(kube, "get", "hpa", "api", "-o", "json")
        )
        stat = obj["status"]
        samples.append(
            {
                "seconds": round(loop.time() - start),
                "phase": phase,
                "current": stat.get("currentReplicas", 0),
                "desired": stat.get("desiredReplicas", 0),
                "metrics": stat.get("currentMetrics"),
            }
        )
        return samples[-1]

    async with httpx.AsyncClient(base_url=url, timeout=10) as client:

        async def worker():
            nonlocal errors, replies
            while running:
                try:
                    response = await client.post("/predict", json=payload)
                    errors += int(response.status_code != 200)
                except httpx.HTTPError:
                    errors += 1
                replies += 1
                await asyncio.sleep(0.06)

        tasks = [asyncio.create_task(worker()) for _ in range(8)]
        try:
            for _ in range(24):
                sample = await record("load")
                if sample["current"] >= 4:
                    break
                await asyncio.sleep(10)
        finally:
            running = False
            await asyncio.gather(*tasks)
    for _ in range(30):
        await asyncio.sleep(10)
        sample = await record("idle")
        if sample["current"] == sample["desired"] == 2:
            break
    verified = (
        max(r["current"] for r in samples) >= 4
        and samples[-1]["current"] == samples[-1]["desired"] == 2
    )
    write_json(
        "reports/benchmarks/cluster-hpa.json",
        {
            "namespace": NS,
            "samples": samples,
            "requests": replies,
            "errors": errors,
            "scaled_up_and_down": verified,
        },
    )
    if not verified:
        raise RuntimeError("Не наблюдался полный цикл HPA")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--url", required=True)
    os.environ["KUBECONFIG"] = str(Path(".local/kube/config").resolve())
    asyncio.run(exercise(cli.parse_args().url))
