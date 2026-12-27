import argparse
import copy
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

import joblib
import mlflow
import mlflow.onnx
import numpy as np
import onnx
import pandas as pd
import torch
import yaml
from onnxruntime.quantization import QuantType, quantize_dynamic
from sklearn.base import clone
from sklearn.metrics import brier_score_loss, f1_score, precision_score
from sklearn.metrics import recall_score, roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold

from pd_model.config import FEATURES, SCHEMA_VERSION, TARGET, file_sha256, write_json
from pd_model.data.validation import require_valid
from pd_model.models.pipeline import create_pipeline
from pd_model.models.predict import load_bundle
from pd_model.neural.network import encode, export_fp32, make_network
from pd_model.neural.validate import verify
from pd_model.serving.runtime import NeuralScorer, checked_bundle, infer, session


def scores(y, p, threshold):
    classes = p >= threshold
    return {
        "roc_auc": float(roc_auc_score(y, p)),
        "brier": float(brier_score_loss(y, p)),
        "precision": float(precision_score(y, classes, zero_division=0)),
        "recall": float(recall_score(y, classes, zero_division=0)),
        "f1": float(f1_score(y, classes, zero_division=0)),
    }


def incumbent_scores(directory, valid):
    info = checked_bundle(directory)
    filename = info["serving_file"]
    required = {filename, "preprocess.joblib"}
    if filename not in ("int8.onnx", "fp32.onnx") or not required.issubset(
        info["files"]
    ):
        raise ValueError("Неполный комплект действующей модели")
    model = NeuralScorer(directory, info)
    probabilities = model.probabilities(valid[FEATURES])
    return info, scores(valid[TARGET], probabilities, info["threshold"])


def promotion_decision(validation, variant, limits, e5, incumbent):
    if incumbent is None:
        name, version, run = "e5", e5["model_version"], e5["mlflow_run_id"]
    else:
        name = "incumbent"
        version, run = incumbent["model_version"], incumbent["run_id"]
    candidate, reference = validation[variant], validation[name]
    checks = {
        "roc_auc": candidate["roc_auc"]
        >= reference["roc_auc"] - limits["max_auc_loss"],
        "brier": candidate["brier"]
        <= reference["brier"] + limits["max_brier_increase"],
    }
    return {
        "reference": name,
        "reference_version": version,
        "reference_run": run,
        "limits": limits,
        "failed_checks": [metric for metric, passed in checks.items() if not passed],
    }


def code_version():
    digest = hashlib.sha256()
    package = Path(__file__).resolve().parents[1]
    roots = [
        "neural",
        "features",
        "models/pipeline.py",
        "models/predict.py",
        "serving/runtime.py",
        "data/validation.py",
        "config.py",
    ]
    files = []
    for name in roots:
        source = package / name
        files.extend(source.glob("*.py") if source.is_dir() else [source])
    for path in sorted(files):
        digest.update(str(path.relative_to(package)).encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def fit_network(x, y, valid_x, valid_y, cfg):
    torch.set_num_threads(1)
    torch.manual_seed(cfg["seed"])
    model = make_network(x.shape[1], cfg["hidden"])
    optimizer = torch.optim.Adam(model.parameters(), lr=cfg["learning_rate"])
    batches = torch.utils.data.DataLoader(
        torch.utils.data.TensorDataset(
            torch.from_numpy(x), torch.tensor(y, dtype=torch.float32)[:, None]
        ),
        batch_size=cfg["batch_size"],
        shuffle=True,
    )
    best, state, best_epoch = -1, None, 0
    for epoch in range(1, cfg["epochs"] + 1):
        model.train()
        for inputs, labels in batches:
            optimizer.zero_grad()
            loss = torch.nn.functional.binary_cross_entropy(model(inputs), labels)
            loss.backward()
            optimizer.step()
        model.eval()
        with torch.inference_mode():
            p = model(torch.from_numpy(valid_x)).numpy()[:, 0]
        auc = roc_auc_score(valid_y, p)
        if auc > best:
            best, state, best_epoch = auc, copy.deepcopy(model.state_dict()), epoch
        elif epoch - best_epoch >= cfg["patience"]:
            break
    model.load_state_dict(state)
    return model.eval(), best_epoch


def train(train_path, output, config, baseline, test_path=None, *, incumbent=None):
    cfg = yaml.safe_load(config.read_text())
    opt = cfg["training"]
    train_df = pd.read_csv(train_path)
    require_valid(train_df, "processed")
    split = StratifiedGroupKFold(
        n_splits=opt["validation_folds"], shuffle=True, random_state=opt["seed"]
    )
    fit_ids, val_ids = next(
        split.split(train_df, train_df[TARGET], train_df["feature_group"])
    )
    fit, valid = train_df.iloc[fit_ids], train_df.iloc[val_ids]
    comparison = {}
    incumbent_info = None
    if incumbent is not None:
        incumbent_info, comparison["incumbent"] = incumbent_scores(incumbent, valid)
    pre = create_pipeline()[:-1].fit(fit[FEATURES], fit[TARGET])
    x, vx = encode(pre, fit[FEATURES]), encode(pre, valid[FEATURES])
    y = valid[TARGET].to_numpy()
    champion, cm = load_bundle(baseline / "pipeline.joblib")
    refit = clone(champion).fit(fit[FEATURES], fit[TARGET])
    baseline_valid = refit.predict_proba(valid[FEATURES])[:, 1]
    comparison["e5"] = scores(y, baseline_valid, cm["threshold"])
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(output)
    mlflow.set_tracking_uri(os.getenv("MLFLOW_TRACKING_URI", "sqlite:///mlflow.db"))
    mlflow.set_experiment("Credit_Default_Platform")
    with (
        tempfile.TemporaryDirectory(dir=output.parent) as temp,
        mlflow.start_run() as run,
    ):
        candidate = Path(temp) / "candidate"
        bundle, analysis = candidate / "bundle", candidate / "analysis"
        bundle.mkdir(parents=True)
        analysis.mkdir()
        model, epoch = fit_network(x, fit[TARGET].to_numpy(), vx, y, opt)
        weights = {
            "width": x.shape[1],
            "hidden": opt["hidden"],
            "weights": model.state_dict(),
        }
        torch.save(weights, analysis / "native.pt")
        joblib.dump(pre, bundle / "preprocess.joblib")
        export_fp32(model, x.shape[1], bundle / "fp32.onnx")
        fp = infer(session(bundle / "fp32.onnx"), vx)
        threshold = float(
            max(np.linspace(0.15, 0.65, 101), key=lambda t: f1_score(y, fp >= t))
        )
        parity = verify(
            model, bundle / "fp32.onnx", vx, threshold, cfg["conversion"]["atol"]
        )
        quantize_dynamic(
            str(bundle / "fp32.onnx"),
            str(bundle / "int8.onnx"),
            weight_type=QuantType.QUInt8,
        )
        qp = infer(session(bundle / "int8.onnx"), vx)
        comparison["fp32"] = scores(y, fp, threshold)
        comparison["int8"] = scores(y, qp, threshold)
        sizes = {n: (bundle / (n + ".onnx")).stat().st_size for n in ("int8", "fp32")}
        limits = cfg["conversion"]
        quant_ok = sizes["int8"] < sizes["fp32"] and all(
            comparison["int8"][m] >= comparison["fp32"][m] - limits[loss]
            for m, loss in (("roc_auc", "max_auc_loss"), ("f1", "max_f1_loss"))
        )
        variant = "int8" if quant_ok else "fp32"
        chosen = comparison[variant]
        decision = promotion_decision(
            comparison, variant, cfg["promotion"], cm, incumbent_info
        )
        accept = not decision["failed_checks"]
        reference = fit.sample(min(2000, len(fit)), random_state=opt["seed"])[
            FEATURES
        ].copy()
        reference["probability_A"] = champion.predict_proba(reference[FEATURES])[:, 1]
        reference["probability_B"] = infer(
            session(bundle / (variant + ".onnx")), encode(pre, reference[FEATURES])
        )
        reference.to_csv(analysis / "reference.csv", index=False)
        calibration = pd.DataFrame(
            {
                "LIMIT_BAL": valid["LIMIT_BAL"].to_numpy(),
                "probability_A": baseline_valid,
                "probability_B": qp if quant_ok else fp,
                "outcome": y,
            }
        )
        calibration.to_csv(analysis / "labeled_reference.csv", index=False)
        shutil.copytree(baseline, bundle / "e5")
        version = "MLP-" + file_sha256(bundle / (variant + ".onnx"))[:12]
        files = {
            p.relative_to(bundle).as_posix(): file_sha256(p)
            for p in sorted(bundle.rglob("*"))
            if p.is_file()
        }
        info = {
            "schema_version": SCHEMA_VERSION,
            "features": FEATURES,
            "threshold": threshold,
            "model_version": version,
            "baseline_version": cm["model_version"],
            "baseline_run": cm["mlflow_run_id"],
            "run_id": run.info.run_id,
            "train_sha256": file_sha256(train_path),
            "config_sha256": file_sha256(config),
            "code_sha256": code_version(),
            "reference_sha256": file_sha256(analysis / "reference.csv"),
            "labeled_reference_sha256": file_sha256(analysis / "labeled_reference.csv"),
            "serving_file": variant + ".onnx",
            "atol": limits["atol"],
            "files": files,
            "accepted": bool(accept),
        }
        result = {
            "validation": comparison,
            "sizes": sizes,
            "parity": parity,
            "int8_accepted": bool(quant_ok),
            "promotion": decision,
            "promotion_accepted": bool(accept),
            "epoch": epoch,
            "threshold": threshold,
            "train_rows": len(fit),
            "validation_rows": len(valid),
        }
        if test_path:
            test = pd.read_csv(test_path)
            if set(test.feature_group) & set(train_df.feature_group):
                raise ValueError("Пересечение групп с отложенной выборкой")
            tx = encode(pre, test[FEATURES])
            result["test"] = {
                n: scores(
                    test[TARGET], infer(session(bundle / (n + ".onnx")), tx), threshold
                )
                for n in ("fp32", "int8")
            }
            result["test"]["e5"] = scores(
                test[TARGET],
                champion.predict_proba(test[FEATURES])[:, 1],
                cm["threshold"],
            )
            result["test_rows"] = len(test)
        write_json(bundle / "bundle.json", info)
        write_json(analysis / "evaluation.json", result)
        mlflow.log_params(
            {
                **opt,
                "epoch_selected": epoch,
                "width": x.shape[1],
                "threshold": threshold,
            }
        )
        mlflow.log_metrics({f"val_{m}": v for m, v in chosen.items()})
        mlflow.set_tags(
            {
                "model_version": version,
                "train_sha256": info["train_sha256"],
                "code_sha256": info["code_sha256"],
                "decision": "accepted" if accept else "rejected",
                "promotion_reference": decision["reference"],
                "reference_version": decision["reference_version"],
                "reference_run": decision["reference_run"],
                "failed_checks": ",".join(decision["failed_checks"]),
            }
        )
        mlflow.log_artifact(str(analysis / "evaluation.json"))
        registered = mlflow.onnx.log_model(
            onnx.load(bundle / (variant + ".onnx")),
            name="network",
            registered_model_name="CreditScoringMLP",
            pip_requirements=["onnx==1.18.0", "onnxruntime==1.22.1"],
        )
        mlflow.set_tag("network_uri", registered.model_uri)
        mlflow.log_artifact(str(bundle / "bundle.json"))
        os.rename(candidate, output)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--train", type=Path, default=Path("data/processed/train.csv"))
    parser.add_argument("--test", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config/platform.yaml"))
    parser.add_argument("--baseline", type=Path, default=Path("models/champion"))
    args = parser.parse_args()
    print(train(args.train, args.output, args.config, args.baseline, args.test))


if __name__ == "__main__":
    main()
