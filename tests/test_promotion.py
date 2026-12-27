from pathlib import Path

import joblib
import numpy as np
import pytest
import torch
from sklearn.compose import ColumnTransformer

from pd_model.config import FEATURES, SCHEMA_VERSION, TARGET, file_sha256, write_json
from pd_model.neural import train
from pd_model.neural.network import export_fp32, make_network
from pd_model.operations import retrain


@pytest.mark.parametrize(
    "incumbent, auc, brier, failures",
    [
        (None, 0.780, 0.138, []),
        (None, 0.766, 0.138, ["roc_auc"]),
        (0.780, 0.766, 0.138, []),
        (0.800, 0.780, 0.138, ["roc_auc"]),
        (0.780, 0.790, 0.146, ["brier"]),
        (0.780, 0.780 - 0.015, 0.135 + 0.01, []),
        (0.800, 0.750, 0.150, ["roc_auc", "brier"]),
    ],
)
def test_promotion_reference_and_limits(incumbent, auc, brier, failures):
    limits = {"max_auc_loss": 0.015, "max_brier_increase": 0.01}
    e5 = {"model_version": "E5", "mlflow_run_id": "first"}
    validation = {
        "int8": {"roc_auc": auc, "brier": brier},
        "e5": {"roc_auc": 0.783, "brier": 0.140},
    }
    active = None
    if incumbent is not None:
        active = {"model_version": "MLP", "run_id": "current"}
        validation["incumbent"] = {"roc_auc": incumbent, "brier": 0.135}
    decision = train.promotion_decision(validation, "int8", limits, e5, active)
    assert decision["reference"] == ("incumbent" if active else "e5")
    assert decision["reference_version"] == ("MLP" if active else "E5")
    assert decision["reference_run"] == ("current" if active else "first")
    assert decision["failed_checks"] == failures


def test_incumbent_uses_its_own_preprocessing_and_threshold(tmp_path, raw_sample):
    valid = raw_sample.iloc[:20]
    prep = ColumnTransformer([("pay", "passthrough", ["PAY_0"])]).fit(valid[FEATURES])
    joblib.dump(prep, tmp_path / "preprocess.joblib")
    net = make_network(1, []).eval()
    with torch.no_grad():
        net[0].weight.fill_(1)
        net[0].bias.zero_()
    export_fp32(net, 1, tmp_path / "fp32.onnx")
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "features": FEATURES,
        "model_version": "MLP",
        "serving_file": "fp32.onnx",
        "threshold": 0.7,
        "files": {p.name: file_sha256(p) for p in tmp_path.iterdir()},
    }
    write_json(tmp_path / "bundle.json", manifest)
    info, measured = train.incumbent_scores(tmp_path, valid)
    probs = 1 / (1 + np.exp(-valid["PAY_0"].to_numpy()))
    assert info == manifest
    assert measured == pytest.approx(train.scores(valid[TARGET], probs, 0.7), abs=1e-6)
    (tmp_path / "fp32.onnx").write_bytes(b"broken")
    with pytest.raises(ValueError, match="сумма"):
        train.incumbent_scores(tmp_path, valid)


def test_incomplete_incumbent_cannot_fall_back_to_e5(tmp_path, raw_sample):
    write_json(
        tmp_path / "bundle.json",
        {
            "schema_version": SCHEMA_VERSION,
            "features": FEATURES,
            "serving_file": "int8.onnx",
            "files": {},
        },
    )
    with pytest.raises(ValueError, match="Неполный комплект"):
        train.incumbent_scores(tmp_path, raw_sample)


def test_retraining_passes_pinned_bundle_to_training(tmp_path, monkeypatch):
    monkeypatch.setenv("RELEASE_STORE", str(tmp_path / "store"))
    controller = retrain.Retraining("sqlite:///:memory:")
    source = tmp_path / "sample.csv"
    source.write_text("sample")
    data = {"pointer": {}, "sha256": file_sha256(source)}
    base = "a" * 64

    def pull(pointer, target):
        target.mkdir()
        (target / "train.csv").write_bytes(source.read_bytes())

    def fetch(key, target, part, store):
        assert key == base and part == "bundle"
        (target / "e5").mkdir(parents=True)
        (target / "bundle.json").write_text(key)

    def fit(path, output, config, baseline, *, incumbent):
        assert (incumbent / "bundle.json").read_text() == base
        assert baseline == incumbent / "e5"
        return {"promotion_accepted": False}

    monkeypatch.setattr(retrain, "pull_tree", pull)
    monkeypatch.setattr(retrain, "fetch", fetch)
    monkeypatch.setattr(train, "train", fit)
    monkeypatch.setattr(retrain, "publish", lambda *args: "b" * 64)
    assert controller.run("job", data, base, Path("config/platform.yaml")) == "rejected"
