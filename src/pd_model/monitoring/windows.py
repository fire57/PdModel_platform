import argparse
import json
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import sqlalchemy as sa
import yaml
from evidently import DataDefinition, Dataset, Report
from evidently.presets import DataDriftPreset

from pd_model.config import CATEGORICAL, FEATURES, TARGET, file_sha256, read_json
from pd_model.config import write_json
from pd_model.operations.events import Events, next_month
from pd_model.neural.train import scores


def quality(current, reference, cfg, threshold):
    labeled = current.dropna(subset=["outcome"]).copy()
    coverage = len(labeled) / len(current) if len(current) else 0
    base = {"labels": len(labeled), "coverage": coverage, "rows": len(current)}
    if (
        len(labeled) < cfg["min_labels"]
        or coverage < cfg["min_coverage"]
        or labeled.outcome.nunique() < 2
    ):
        return {**base, "status": "awaiting_labels"}
    a = scores(reference.outcome, reference.probability, threshold)
    b = scores(labeled.outcome, labeled.probability, threshold)
    mid = reference.LIMIT_BAL.median()

    def strata(frame):
        bands = pd.cut(frame.probability, [-0.001, 0.1, 0.25, 0.5, 1.001], labels=False)
        return frame.groupby([bands, frame.LIMIT_BAL > mid])

    prior = strata(reference)
    segments = []
    for key, part in strata(labeled):
        if key not in prior.groups:
            continue
        other = prior.get_group(key)
        if min(len(part), len(other)) < cfg["min_segment"]:
            continue
        delta = float(
            (part.outcome - part.probability).mean()
            - (other.outcome - other.probability).mean()
        )
        se = np.sqrt(part.outcome.var() / len(part) + other.outcome.var() / len(other))
        segments.append(
            {
                "risk_band": int(key[0]),
                "above_median_limit": bool(key[1]),
                "rows": len(part),
                "reference_rows": len(other),
                "calibration_change": delta,
                "flag": bool(
                    abs(delta) >= max(cfg["max_calibration_change"], 1.96 * se)
                ),
            }
        )
    decay = (
        b["roc_auc"] < a["roc_auc"] - cfg["max_auc_loss"]
        or b["f1"] < a["f1"] - cfg["max_f1_loss"]
        or b["brier"] > a["brier"] + cfg["max_brier_increase"]
    )
    return {
        **base,
        "status": "available",
        "current": b,
        "reference": a,
        "performance_decay": bool(decay),
        "conditional_shift_signal": any(s["flag"] for s in segments),
        "segments": segments,
    }


def assess(
    events, analysis, info, variant, start, end, as_of, cfg, threshold, release=None
):
    version = info["model_version"] if variant == "B" else info["baseline_version"]
    records = events.window(version, start, end, as_of, release=release)
    result = {
        "version": version,
        "variant": variant,
        "start": start,
        "end": end,
        "as_of": as_of,
        "rows": len(records),
        "reference_sha256": info["reference_sha256"],
    }
    if not records:
        return {**result, "status": "no_events"}
    if len(records) < cfg["min_window_rows"]:
        return {**result, "status": "insufficient_sample"}
    if (
        file_sha256(analysis / "reference.csv") != info["reference_sha256"]
        or file_sha256(analysis / "labeled_reference.csv")
        != info["labeled_reference_sha256"]
    ):
        raise ValueError("Эталон мониторинга принадлежит другой версии")
    current = pd.DataFrame(
        [
            {**r["features"], "probability": r["probability"], "outcome": r["outcome"]}
            for r in records
        ]
    )
    score_col = "probability_" + variant
    reference = pd.read_csv(analysis / "reference.csv").rename(
        columns={score_col: "probability"}
    )
    labels = pd.read_csv(analysis / "labeled_reference.csv").rename(
        columns={score_col: "probability"}
    )
    definition = DataDefinition(
        numerical_columns=[c for c in FEATURES if c not in CATEGORICAL]
        + ["probability"],
        categorical_columns=CATEGORICAL,
    )

    def dataset(frame):
        values = frame[FEATURES + ["probability"]].copy()
        values[CATEGORICAL] = values[CATEGORICAL].astype(str)
        return Dataset.from_pandas(values, definition)

    snapshot = Report(
        [DataDriftPreset(drift_share=0.3, method="psi", threshold=0.2)]
    ).run(current_data=dataset(current), reference_data=dataset(reference))
    metrics = snapshot.dict()["metrics"]
    columns = {
        m["config"]["column"]: float(m["value"])
        for m in metrics
        if "column" in m["config"]
    }
    drift = (
        columns["LIMIT_BAL"] >= 0.2
        or columns["probability"] >= 0.2
        or sum(v >= 0.2 for v in columns.values()) / len(columns) >= 0.3
    )
    labeled = quality(current, labels, cfg, threshold)
    return {
        **result,
        "status": "evaluated",
        "psi": columns,
        "data_drift": bool(drift),
        "quality": labeled,
        "drift_signal": bool(
            drift
            or labeled.get("performance_decay")
            or labeled.get("conditional_shift_signal")
        ),
    }


def replay(candidate, data, output):
    from pd_model.api.app import assigned
    from pd_model.models.predict import load_bundle
    from pd_model.serving.runtime import NeuralScorer, checked_bundle, infer

    cfg = yaml.safe_load(Path("config/platform.yaml").read_text())["monitoring"]
    bundle, analysis = candidate / "bundle", candidate / "analysis"
    info = checked_bundle(bundle)
    e5, meta = load_bundle(bundle / "e5/pipeline.joblib")
    b = NeuralScorer(bundle, info)
    source = pd.read_csv(data).sample(1200, random_state=42)
    start = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
    output.mkdir(parents=True, exist_ok=True)
    for scenario in ("normal", "shifted", "conditional", "delayed"):
        rows = source.copy()
        if scenario == "shifted":
            rows["LIMIT_BAL"] = (rows["LIMIT_BAL"] * 0.05).clip(lower=1)
        pb = infer(
            b.engine,
            np.ascontiguousarray(
                b.preprocess.transform(rows[FEATURES]), dtype=np.float32
            ),
        )
        pa = e5.predict_proba(rows[FEATURES])[:, 1]
        with tempfile.TemporaryDirectory() as tmp:
            events = Events("sqlite:///" + str(Path(tmp) / "events.db"))
            for i, record in enumerate(rows.to_dict("records")):
                variant = assigned(str(record["ID"]), 50, "A", True, "credit-ab-v1")
                v = variant == "B"
                eid = str(uuid.uuid5(uuid.NAMESPACE_OID, scenario + str(i)))
                reply = {
                    "default_probability": float(pb[i] if v else pa[i]),
                    "threshold": info["threshold"] if v else meta["threshold"],
                    "model_version": (
                        info["model_version"] if v else meta["model_version"]
                    ),
                }
                events.record(
                    eid, start + i, {c: record[c] for c in FEATURES}, reply, variant
                )
                outcome = int(record[TARGET])
                if scenario == "conditional" and 0.15 < pb[i] < 0.5 and i % 2 == 0:
                    outcome = 1 - outcome
                events.label(eid, next_month(start + i), outcome)
            as_of = (
                start + 86400 if scenario == "delayed" else next_month(start + 86400)
            )
            reports = [
                assess(
                    events,
                    analysis,
                    info,
                    v,
                    start,
                    start + 86400,
                    as_of,
                    cfg,
                    info["threshold"] if v == "B" else meta["threshold"],
                )
                for v in ("A", "B")
            ]
            events.engine.dispose()
        write_json(
            output / (scenario + ".json"),
            {"source": "UCI replay", "scenario": scenario, "variants": reports},
        )


def sustained(db, version, start, end, flag, n):
    metadata = sa.MetaData()
    table = sa.Table(
        "drift_windows",
        metadata,
        sa.Column("version", sa.String, primary_key=True),
        sa.Column("start_at", sa.Float, primary_key=True),
        sa.Column("end_at", sa.Float, nullable=False),
        sa.Column("flag", sa.Boolean, nullable=False),
    )
    metadata.create_all(db)
    with db.begin() as conn:
        existing = (
            conn.execute(
                sa.select(table).where(
                    table.c.version == version, table.c.start_at == start
                )
            )
            .mappings()
            .first()
        )
        if existing is None:
            conn.execute(
                table.insert().values(
                    version=version, start_at=start, end_at=end, flag=flag
                )
            )
        elif existing["end_at"] != end:
            raise ValueError("Несовместимые границы окна")
        else:
            conn.execute(
                table.update()
                .where(table.c.version == version, table.c.start_at == start)
                .values(flag=flag)
            )
        recent = (
            conn.execute(
                sa.select(table)
                .where(table.c.version == version, table.c.end_at <= end)
                .order_by(table.c.end_at.desc())
                .limit(n)
            )
            .mappings()
            .all()
        )
    return (
        len(recent) == n
        and all(r["flag"] for r in recent)
        and all(
            left["start_at"] == right["end_at"]
            for left, right in zip(recent, recent[1:])
        )
    )


def main():
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("replay")
    p.add_argument("candidate", type=Path)
    p.add_argument("--data", type=Path, default=Path("data/processed/test.csv"))
    p.add_argument("--output", type=Path, default=Path("reports/drift"))
    p = sub.add_parser("labels")
    p.add_argument("csv", type=Path)
    p = sub.add_parser("window")
    p.add_argument("candidate", type=Path)
    p.add_argument("--variant", choices=["A", "B"], required=True)
    for arg in ("start", "end", "as-of"):
        p.add_argument("--" + arg, type=float, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--trigger", action="store_true")
    args = cli.parse_args()
    if args.mode == "replay":
        replay(args.candidate, args.data, args.output)
        return
    events = Events()
    if args.mode == "labels":
        for row in pd.read_csv(args.csv).itertuples():
            events.label(row.prediction_id, float(row.observed_at), row.outcome)
        return
    cfg = yaml.safe_load(Path("config/platform.yaml").read_text())["monitoring"]
    bundle = args.candidate / "bundle"
    info = read_json(bundle / "bundle.json")
    threshold = (
        info if args.variant == "B" else read_json(bundle / "e5/metadata.json")
    )["threshold"]
    result = assess(
        events,
        args.candidate / "analysis",
        info,
        args.variant,
        args.start,
        args.end,
        args.as_of,
        cfg,
        threshold,
    )
    write_json(args.output, result)
    if (
        args.trigger
        and result["status"] == "evaluated"
        and sustained(
            events.engine,
            result["version"],
            args.start,
            args.end,
            result["drift_signal"],
            cfg["drift_windows"],
        )
    ):
        from pd_model.operations.retrain import notify_airflow

        notify_airflow(
            "drift", {"model_version": result["version"], "window_end": args.end}
        )
    print(json.dumps({"rows": result["rows"], "status": result["status"]}))


if __name__ == "__main__":
    main()
