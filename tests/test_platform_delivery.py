import json
from datetime import datetime, timezone

import pytest

from pd_model.operations import release
from pd_model.operations.artifacts import Store
from pd_model.operations.events import Events
from pd_model.operations.retrain import notify_airflow


def test_pack_preserves_staging_model_on_code_push(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RELEASE_STORE", str(tmp_path))
    store = Store()
    sha = "a" * 40
    images = {
        name: f"ghcr.io/example/{name}@sha256:" + "b" * 64
        for name in release.COMPONENTS
    }
    release.record_images(store, sha, images)
    initial, active, candidate = [
        store.put("models", {"version": version, "accepted": True})
        for version in ("v1", "v2", "v3")
    ]
    monkeypatch.setenv("INITIAL_MODEL_RELEASE", initial)

    def pack(*args):
        monkeypatch.setattr("sys.argv", ["release", "pack", sha, *args])
        release.main()
        manifest = store.get("releases", capsys.readouterr().out.strip())
        assert manifest["commit"] == sha and manifest["images"] == images
        return manifest["model"]

    assert pack("--from-staging") == initial
    store.write("channels/staging-model", active.encode())
    assert pack("--from-staging") == active
    monkeypatch.delenv("INITIAL_MODEL_RELEASE")
    assert pack("--from-staging") == active
    assert pack("--", candidate) == candidate
    assert store.read("channels/staging-model") == active.encode()


@pytest.mark.parametrize("pointer", [b"", b"broken"])
def test_invalid_staging_pointer_blocks_release(tmp_path, monkeypatch, pointer):
    store = Store(str(tmp_path))
    monkeypatch.setenv("INITIAL_MODEL_RELEASE", "a" * 64)
    store.write("channels/staging-model", pointer)
    with pytest.raises(ValueError, match="SHA-256"):
        release.staging_model(store)


def test_first_staging_release_requires_initial_model(tmp_path, monkeypatch):
    monkeypatch.delenv("INITIAL_MODEL_RELEASE", raising=False)
    with pytest.raises(ValueError, match="INITIAL_MODEL_RELEASE"):
        release.staging_model(Store(str(tmp_path)))


def test_post_deploy_failure_restores_previous_model_and_revision(
    monkeypatch, tmp_path
):
    store = Store(str(tmp_path))
    sha = "b" * 40
    names = {
        n: "ghcr.io/example/" + n + "@sha256:" + "c" * 64 for n in release.COMPONENTS
    }
    release.record_images(store, sha, names)
    model = store.put("models", {"accepted": True})
    proposed = release.assemble(store, sha, model)
    calls = []

    def helm(*args, **kwargs):
        calls.append(args)
        if args[0] == "list":
            return [{"revision": 2, "status": "deployed"}]
        if args[0] == "get":
            return {"modelRelease": "d" * 64}

    checks = []

    def smoke(url, desired, attempts=1):
        checks.append(desired)

    def reject(*args):
        raise ValueError("SLO")

    monkeypatch.setattr(release, "helm", helm)
    monkeypatch.setattr(release, "smoke", smoke)
    monkeypatch.setattr(release, "observe", reject)
    monkeypatch.setattr(release.time, "sleep", lambda delay: None)
    for k, v in {
        "SCORING_NAMESPACE": "staging",
        "SCORING_URL": "http://scoring",
        "SCORING_VALUES": "{}",
        "PROMETHEUS_URL": "http://prometheus",
    }.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError, match="SLO"):
        release.deploy(store, proposed, "staging", sha)
    assert any(c[:3] == ("rollback", "scoring", "2") for c in calls)
    assert checks[-1] == "d" * 64
    assert store.optional("staging/" + proposed) is None


def test_events_keep_releases_with_same_version(tmp_path):
    db = Events("sqlite:///" + str(tmp_path / "events"))
    t = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
    for i in range(2):
        db.record(
            str(i),
            t,
            {},
            {"model_version": "e5", "default_probability": 0.2, "threshold": 0.5},
            "A",
            str(i) * 64,
        )
    assert set(db.versions(t, t + 1)) == {"0" * 64, "1" * 64}
    rows = db.window("e5", t, t + 1, t + 2, release="1" * 64)
    assert [r["prediction_id"] for r in rows] == ["1"]


def test_notifications_share_event_id_on_redelivery(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRFLOW_NOTIFY_MODE", "outbox")
    monkeypatch.setenv("RELEASE_STORE", str(tmp_path))
    conf = {"dataset_id": "c" * 64, "window": "2026-01-01"}
    ident = notify_airflow("drift", conf)
    assert notify_airflow("drift", conf) == ident
    records = list((tmp_path / "airflow-events").glob("*.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text()) == {"reason": "drift", **conf}
