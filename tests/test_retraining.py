import json

import pytest

from pd_model.operations import retrain
from pd_model.operations.artifacts import Store, digest, encoded


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'jobs.db'}")
    monkeypatch.setenv("RELEASE_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("RELEASE_CHANNEL", "staging")
    return Store()


def snapshot(store, rows, parent=None):
    keys = sorted(digest(encoded(i)) for i in rows)
    prior = store.get("datasets", parent)["labeled_keys"] if parent else []
    data = {
        "sha256": digest(encoded(keys)),
        "labeled_keys": keys,
        "new_labels": len(set(keys).difference(prior)),
        "parent": parent,
    }
    data_id = store.put("datasets", data)
    store.write("channels/latest-data", data_id.encode())
    return data_id


def activate(store, data_id):
    data = store.get("datasets", data_id)
    model = store.put("models", {"data": data["sha256"], "accepted": True})
    store.write("channels/staging-model", model.encode())


@pytest.fixture
def gate(tmp_path, monkeypatch):
    config = tmp_path / "platform.yaml"
    config.write_text("monitoring:\n  min_labels: 100\n")

    def run(run_id, conf=None):
        args = ["retrain", "gate", "--run", run_id, "--config", str(config)]
        if conf is not None:
            args.extend(["--conf", json.dumps(conf)])
        monkeypatch.setattr("sys.argv", args)
        try:
            retrain.main()
        except SystemExit as exc:
            assert exc.code == 99
            return False
        return True

    return run


@pytest.mark.parametrize("reason", ["schedule", "data", "drift"])
def test_split_labels_match_single_batch(store, gate, reason):
    base = snapshot(store, range(20))
    activate(store, base)
    first = snapshot(store, range(80), base)
    assert not gate("first")
    second = snapshot(store, range(140), first)
    conf = None if reason == "schedule" else {"reason": reason, "dataset_id": second}
    assert gate("split", conf)
    direct = snapshot(store, range(140), base)
    assert (
        store.get("datasets", second)["sha256"]
        == store.get("datasets", direct)["sha256"]
    )
    assert gate("direct")


def test_gate_resets_after_promotion_and_preserves_retry_inputs(store, gate):
    base = snapshot(store, range(20))
    activate(store, base)
    almost = snapshot(store, range(119), base)
    assert not gate("below")
    current = snapshot(store, range(120), almost)
    assert gate("threshold")
    activate(store, current)
    assert not gate("after-promotion")
    snapshot(store, range(180), current)
    assert not gate("next-batch")
    assert gate("threshold")


def test_removed_and_restored_labels_are_not_counted_twice(store, gate):
    base = snapshot(store, range(120))
    activate(store, base)
    partial = snapshot(store, range(60), base)
    snapshot(store, range(180), partial)
    assert not gate("restored")


def test_gate_rejects_unrelated_data_history(store, gate):
    activate(store, snapshot(store, range(20)))
    snapshot(store, range(200))
    with pytest.raises(ValueError, match="истории"):
        gate("unrelated")
