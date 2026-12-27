import argparse
import time
from collections import defaultdict

import httpx
import numpy as np
import pandas as pd
from sklearn.metrics import brier_score_loss

from pd_model.config import FEATURES, INTEGER_COLUMNS, TARGET, write_json


def measure(url, rows):
    observations = defaultdict(list)
    errors = 0
    with httpx.Client(base_url=url, timeout=12) as client:
        ready = client.get("/ready").raise_for_status().json()
        variants = {version: name for name, version in ready["variants"].items()}
        for row in rows.to_dict("records"):
            key = str(row["ID"])
            body = {
                c: int(row[c]) if c in INTEGER_COLUMNS else float(row[c])
                for c in FEATURES
            }
            previous = None
            for repeat in range(2):
                start = time.monotonic()
                response = client.post(
                    "/predict", json=body, headers={"X-Experiment-Key": key}
                )
                elapsed = (time.monotonic() - start) * 1000
                if response.status_code != 200:
                    errors += 1
                    continue
                reply = response.json()
                version = reply["model_version"]
                if previous is not None and version != previous:
                    raise AssertionError("Повторный запрос сменил вариант")
                previous = version
                if repeat == 0:
                    observations[variants[version]].append(
                        (elapsed, reply["default_probability"], row[TARGET])
                    )
    result = {}
    for name, samples in observations.items():
        times, probabilities, labels = zip(*samples)
        result[name] = {
            "labeled": len(labels),
            "share": len(labels) / len(rows),
            "p95_ms": float(np.percentile(times, 95)),
            "brier": float(brier_score_loss(labels, probabilities)),
        }
    report = {
        "input": "UCI labeled holdout replay",
        "participants": len(rows),
        "requests": 2 * len(rows),
        "errors": errors,
        "variants": result,
    }
    write_json("reports/benchmarks/ab-http.json", report)
    if errors or set(result) != {"A", "B"}:
        raise RuntimeError("Проверка доступности вариантов не прошла")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--url", required=True)
    cli.add_argument("--data", default="data/processed/test.csv")
    args = cli.parse_args()
    measure(args.url, pd.read_csv(args.data).sample(200, random_state=42))
