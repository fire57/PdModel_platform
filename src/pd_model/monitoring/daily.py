import argparse
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from pd_model.config import read_json
from pd_model.monitoring.windows import assess, sustained
from pd_model.operations.artifacts import Store, encoded, fetch
from pd_model.operations.events import Events
from pd_model.operations.retrain import notify_airflow


def run(now):
    store = Store()
    channel = os.getenv("RELEASE_CHANNEL", "staging")
    active = store.optional("channels/" + channel + "-model")
    fallback = active.decode() if active else os.environ["MODEL_RELEASE"]
    if now.tzinfo is None:
        raise ValueError("Время расчёта должно включать часовой пояс")
    now = now.astimezone(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cfg = yaml.safe_load(Path("config/platform.yaml").read_text())["monitoring"]
    events = Events()
    with tempfile.TemporaryDirectory() as name:
        for days in (33, 1):
            start = (midnight - timedelta(days=days)).timestamp()
            end = start + 86400
            observed = events.versions(start, end)
            for model in observed or [fallback]:
                root = Path(name) / model
                if not root.exists():
                    root.mkdir()
                    fetch(model, root / "bundle", "bundle", store)
                    fetch(model, root / "analysis", "analysis", store)
                info = read_json(root / "bundle/bundle.json")
                for variant in ("A", "B"):
                    metadata = (
                        info
                        if variant == "B"
                        else read_json(root / "bundle/e5/metadata.json")
                    )
                    report = assess(
                        events,
                        root / "analysis",
                        info,
                        variant,
                        start,
                        end,
                        now.timestamp(),
                        cfg,
                        metadata["threshold"],
                        release=model if observed else None,
                    )
                    prefix = f"windows/{model}/{variant}/{int(start)}"
                    key = f"{prefix}/{int(midnight.timestamp())}.json"
                    store.write(key, encoded(report))
                    triggered = report["status"] == "evaluated" and sustained(
                        events.engine,
                        model + "/" + variant,
                        start,
                        end,
                        report["drift_signal"],
                        cfg["drift_windows"],
                    )
                    if triggered:
                        data = store.optional("channels/latest-data")
                        if data:
                            notify_airflow(
                                "drift",
                                {
                                    "dataset_id": data.decode(),
                                    "base_id": fallback,
                                    "window": key,
                                    "model_version": report["version"],
                                },
                            )


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument(
        "--as-of", type=datetime.fromisoformat, default=datetime.now(timezone.utc)
    )
    run(cli.parse_args().as_of)
