import argparse
import asyncio
import csv
import json
import os
import platform
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import joblib
import numpy as np
import pandas as pd
import psutil
import torch
import yaml

from pd_model.config import FEATURES, INTEGER_COLUMNS, read_json, write_json
from pd_model.neural.network import encode, load_network
from pd_model.serving.runtime import infer, session


def summary(values):
    p50, p95, p99 = np.percentile(values, [50, 95, 99])
    return {"p50_ms": float(p50), "p95_ms": float(p95), "p99_ms": float(p99)}


def micro(candidate, data, device, repeats, directory):
    bundle = candidate / "bundle"
    matrix = encode(
        joblib.load(bundle / "preprocess.joblib"), pd.read_csv(data)[FEATURES]
    )
    torch.set_num_threads(1)
    model = load_network(candidate / "analysis/native.pt", device)
    engines = {"onnx_fp32": session(bundle / "fp32.onnx", device)}
    if device == "cpu":
        engines["onnx_int8"] = session(bundle / "int8.onnx")
    else:
        with tempfile.TemporaryDirectory() as profile_dir:
            original = os.getcwd()
            try:
                os.chdir(profile_dir)
                profiled = session(
                    (Path(original) / bundle / "fp32.onnx").resolve(), device, True
                )
                infer(profiled, matrix[:32])
                events = json.loads(Path(profiled.end_profiling()).read_text())
                if not any(
                    e.get("args", {}).get("provider") == "CUDAExecutionProvider"
                    for e in events
                ):
                    raise RuntimeError("Профиль не подтверждает выполнение на GPU")
            finally:
                os.chdir(original)
    rows, overview = [], []
    with torch.inference_mode():
        for batch in (1, 32, 128):
            x = matrix[:batch]
            for name in ["torch_fp32", *engines]:
                elapsed = []
                for rep in range(-10, repeats):
                    start = time.perf_counter_ns()
                    if name == "torch_fp32":
                        model(torch.from_numpy(x).to(device)).cpu().numpy()
                    else:
                        infer(engines[name], x)
                    ms = (time.perf_counter_ns() - start) / 1e6
                    if rep >= 0:
                        elapsed.append(ms)
                        rows.append((name, batch, rep, ms))
                overview.append(
                    {
                        "engine": name,
                        "batch": batch,
                        **summary(elapsed),
                        "rows_per_second": 1000 * batch / np.mean(elapsed),
                    }
                )
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"engines-{device}.csv").open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["engine", "batch", "repeat", "ms"])
        writer.writerows(rows)
    machine = {
        "os": platform.system(),
        "machine": platform.machine(),
        "logical_cpu": os.cpu_count(),
        "ram_bytes": psutil.virtual_memory().total,
        "torch_threads": torch.get_num_threads(),
        "ort_threads": int(os.getenv("ORT_THREADS", "1")),
        "versions": {"torch": str(torch.__version__)},
    }
    if device == "cuda":
        machine["gpu"] = torch.cuda.get_device_name()
        machine["vram_used_mib"] = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            text=True,
        ).strip()
    write_json(
        directory / f"engines-{device}.json",
        {
            "hardware": machine,
            "device": device,
            "rss_bytes": psutil.Process().memory_info().rss,
            "results": overview,
            "model": read_json(bundle / "bundle.json")["model_version"],
        },
    )
    return overview


def resources(url, namespace, since, until):
    selector = "namespace=" + json.dumps(namespace) + ',container="api"'
    queries = {
        "working_set_bytes": "sum(container_memory_working_set_bytes{"
        + selector
        + "})",
        "cpu_cores": "sum(rate(container_cpu_usage_seconds_total{"
        + selector
        + "}[1m]))",
        "gpu_memory_mib": "sum(DCGM_FI_DEV_FB_USED{namespace="
        + json.dumps(namespace)
        + "})",
    }
    samples = {}
    with httpx.Client(base_url=url, timeout=15) as client:
        for name, query in queries.items():
            response = client.get(
                "/api/v1/query_range",
                params={"query": query, "start": since, "end": until, "step": 5},
            )
            response.raise_for_status()
            series = response.json()["data"]["result"]
            samples[name] = series[0]["values"] if series else []
    return samples


async def http_load(args):
    cfg = yaml.safe_load(Path("config/platform.yaml").read_text())["benchmark"]
    rows = pd.read_csv(args.data)[FEATURES].head(500)
    payloads = [
        {c: (int(v) if c in INTEGER_COLUMNS else float(v)) for c, v in row.items()}
        for row in rows.to_dict("records")
    ]
    results = []
    limits = httpx.Limits(
        max_connections=args.concurrency, max_keepalive_connections=args.concurrency
    )
    async with httpx.AsyncClient(
        base_url=args.url, timeout=15, limits=limits
    ) as client:
        ready = await client.get("/ready")
        ready.raise_for_status()
        for body in payloads[:10]:
            warm = await client.post("/predict", json=body)
            warm.raise_for_status()
        for rate in args.rates:
            semaphore = asyncio.Semaphore(args.concurrency)
            started_at = time.time()
            start = time.perf_counter()

            async def issue(i):
                due = start + i / rate
                await asyncio.sleep(max(0, due - time.perf_counter()))
                code = 0
                async with semaphore:
                    try:
                        response = await client.post(
                            "/predict", json=payloads[i % len(payloads)]
                        )
                        code = response.status_code
                    except httpx.HTTPError:
                        pass
                return code, (time.perf_counter() - due) * 1000

            timings = await asyncio.gather(
                *(issue(i) for i in range(int(rate * args.seconds)))
            )
            elapsed = time.perf_counter() - start
            values = [t for _, t in timings]
            errors = sum(code != 200 for code, _ in timings) / len(timings)
            achieved = len(timings) / elapsed
            item = {
                "target_rps": rate,
                "rps": achieved,
                "error_rate": errors,
                "requests": len(timings),
                **summary(values),
            }
            item["passes"] = (
                errors <= cfg["max_error_rate"]
                and item["p95_ms"] <= cfg["max_p95_ms"]
                and achieved >= 0.95 * rate
            )
            if args.prometheus_url:
                item["resources"] = resources(
                    args.prometheus_url, args.namespace, started_at, time.time()
                )
            results.append(item)
            args.output.mkdir(parents=True, exist_ok=True)
            with (args.output / f"http-{args.label}-{rate}.csv").open(
                "w", newline=""
            ) as out:
                writer = csv.writer(out)
                writer.writerow(["status", "latency_ms"])
                writer.writerows(timings)
    sustainable = max((r["rps"] for r in results if r["passes"]), default=0)
    result = {
        "results": results,
        "max_observed_sustainable_rps": sustainable,
        "ready": ready.json(),
        "workers": args.concurrency,
        "replicas": args.replicas,
        "target_rps": cfg["target_rps"],
        "slo": cfg,
        "instance": args.label,
    }
    if sustainable and args.hourly_cost is not None:
        result["cost_per_1000"] = 1000 * args.hourly_cost / (3600 * sustainable)
    write_json(args.output / f"http-{args.label}.json", result)
    return result


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("engines")
    p.add_argument("candidate", type=Path)
    p.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    p.add_argument("--repeats", type=int, default=100)
    h = sub.add_parser("http")
    h.add_argument("--url", required=True)
    h.add_argument("--rates", type=int, nargs="+", default=[5, 10, 25, 50])
    h.add_argument("--seconds", type=int, default=10)
    h.add_argument("--concurrency", type=int, default=16)
    h.add_argument("--replicas", type=int, default=1)
    h.add_argument("--prometheus-url")
    h.add_argument("--namespace", default="scoring-local")
    h.add_argument("--hourly-cost", type=float)
    h.add_argument("--label", required=True)
    for child in (p, h):
        child.add_argument("--data", type=Path, default=Path("data/processed/test.csv"))
        child.add_argument("--output", type=Path, default=Path("reports/benchmarks"))
    args = parser.parse_args()
    if args.mode == "engines":
        print(micro(args.candidate, args.data, args.device, args.repeats, args.output))
    else:
        print(asyncio.run(http_load(args)))


if __name__ == "__main__":
    main()
