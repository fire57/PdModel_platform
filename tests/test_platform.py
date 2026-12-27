import concurrent.futures
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import onnx
import pytest
import torch

from pd_model.api.app import assigned
from pd_model.neural.network import export_fp32, make_network
from pd_model.neural.validate import verify
from pd_model.operations.artifacts import Store
from pd_model.operations.events import Events, next_month
from pd_model.operations.release import assemble, deploy, record_images
from pd_model.operations.retrain import Retraining
from pd_model.monitoring.windows import sustained


def test_onnx_wrong_weights(tmp_path):
    torch.manual_seed(42)
    model = make_network(3, [4]).eval()
    xs = np.random.default_rng(42).normal(size=(20, 3)).astype("float32")
    path = tmp_path / "network.onnx"
    export_fp32(model, 3, path)
    assert verify(model, path, xs, 0.5, 1e-5)["class_changes"] == 0
    altered = make_network(3, [4]).eval()
    altered.load_state_dict(model.state_dict())
    with torch.no_grad():
        altered[-2].bias.add_(12)
    export_fp32(altered, 3, path)
    onnx.checker.check_model(str(path), full_check=True)
    with pytest.raises(ValueError, match="max_abs_error"):
        verify(model, path, xs, 0.5, 1e-5)


def test_ab_assignment():
    assert assigned(None, 50, "A", True, "experiment") == "A"
    first = [assigned(str(i), 50, "A", True, "experiment") for i in range(1000)]
    assert 440 < first.count("B") < 560
    assert first == [assigned(str(i), 50, "A", True, "experiment") for i in range(1000)]
    assert assigned("stable", 100, "A", False, "experiment") == "A"


def test_delayed_label_and_drift_windows(tmp_path):
    db = Events("sqlite:///" + str(tmp_path / "events"))
    start = datetime(2024, 1, 31, tzinfo=timezone.utc).timestamp()
    maturity = next_month(start)
    reply = {"model_version": "v", "default_probability": 0.4, "threshold": 0.5}
    db.record("p", start, {}, reply, "A")
    db.label("p", maturity, 1)
    db.label("p", maturity, 1)
    assert db.window("v", start, start + 1, maturity - 1)[0]["outcome"] is None
    assert db.window("v", start, start + 1, maturity)[0]["outcome"] == 1
    with pytest.raises(ValueError):
        db.label("p", maturity, 0)
    assert not sustained(db.engine, "v", 1, 2, True, 2)
    assert not sustained(db.engine, "v", 3, 4, True, 2)
    assert sustained(db.engine, "v", 4, 5, True, 2)


def test_single_claim_and_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("RELEASE_STORE", str(tmp_path / "store"))
    jobs = Retraining("sqlite:///" + str(tmp_path / "jobs"))
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda who: jobs.claim("job", who), ("one", "two")))
    assert sum(claims) == 1
    jobs.finish("job", ("one", "two")[claims.index(True)], "failed")
    assert jobs.claim("job", "retry")
    jobs.finish("job", "retry", "pending", "e" * 64)
    jobs.dispatch("job")
    jobs.dispatch("job")
    assert len(list((tmp_path / "store/outbox").iterdir())) == 1
    assert not jobs.claim("job", "third")
    assert jobs.status("job")["state"] == "dispatched"


def test_immutable_release_and_acceptance(tmp_path):
    store = Store(str(tmp_path))
    sha = "a" * 40
    refs = {
        name: "ghcr.io/test/" + name + "@sha256:" + "e" * 64
        for name in ("web", "api", "trainer", "loader")
    }
    record_images(store, sha, refs)
    record_images(store, sha, refs)
    with pytest.raises(ValueError):
        record_images(store, sha, dict(refs, api="ghcr.io/test/api:latest"))
    with pytest.raises(ValueError):
        assemble(store, sha, store.put("models", {"accepted": False}))
    model = store.put("models", {"accepted": True})
    release = assemble(store, sha, model)
    assert release == assemble(store, sha, model)
    with pytest.raises(ValueError, match="staging"):
        deploy(store, release, "production", sha)
    Path(tmp_path / "models" / (model + ".json")).write_text("{}")
    with pytest.raises(ValueError, match="сумма"):
        store.get("models", model)
