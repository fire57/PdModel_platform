import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from pd_model.config import FEATURES, SCHEMA_VERSION, write_json
from pd_model.operations.artifacts import Store, digest, fetch, publish
from scripts import local_release


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    root = tmp_path_factory.mktemp("published")
    bundle = root / "candidate/bundle"
    analysis = root / "candidate/analysis"
    bundle.mkdir(parents=True)
    analysis.mkdir()
    files = {"int8.onnx": b"\x00\xff", "preprocess.joblib": b"pre", "e5/model": b"e5"}
    for name, data in files.items():
        (bundle / name).parent.mkdir(exist_ok=True)
        (bundle / name).write_bytes(data)
    (analysis / "reference.csv").write_bytes(b"ref")
    (analysis / "labeled_reference.csv").write_bytes(b"labels")
    (analysis / "native.pt").write_bytes(b"weights")
    write_json(analysis / "evaluation.json", {"promotion_accepted": True})
    write_json(
        bundle / "bundle.json",
        {
            "accepted": True,
            "model_version": "MLP-test",
            "baseline_version": "E5-test",
            "schema_version": SCHEMA_VERSION,
            "features": FEATURES,
            "run_id": "run",
            "train_sha256": digest(b"train"),
            "config_sha256": digest(b"config"),
            "code_sha256": digest(b"code"),
            "reference_sha256": digest(b"ref"),
            "labeled_reference_sha256": digest(b"labels"),
            "serving_file": "int8.onnx",
            "files": {name: digest(data) for name, data in files.items()},
        },
    )
    with pytest.MonkeyPatch.context() as env:
        env.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
        env.setenv("DVC_REMOTE", str(root / "dvc"))
        model = publish(root / "candidate", Store(str(root / "store")))
    return root, model


@pytest.fixture
def cluster(tmp_path, published, monkeypatch):
    root, model = published
    node = tmp_path / "node"
    for name in ("store", "dvc"):
        shutil.copytree(root / name, node / name, copy_function=shutil.copyfile)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    monkeypatch.delenv("DVC_REMOTE", raising=False)
    monkeypatch.delenv("RELEASE_STORE", raising=False)
    monkeypatch.setenv("KUBECONFIG", "")
    commands = {
        ("kubectl", "config", "current-context"): "kind-pd-scoring-lab",
        ("kind", "get", "nodes", "--name", "pd-scoring-lab"): "control-plane",
    }
    reads = []

    def read_kind(container, name):
        assert container == "control-plane"
        reads.append(name)
        return (node / name).read_bytes()

    monkeypatch.setattr(local_release, "output", lambda *args: commands[args])
    monkeypatch.setattr(local_release, "read_kind", read_kind)
    return node, model, reads


def test_sync_only_restores_both_trees_and_retries_without_writes(
    cluster, monkeypatch, capsys
):
    node, model, reads = cluster
    store = Store()
    store.write("channels/staging-model", model.encode())
    Path(".local/model.id").write_text("a" * 64)
    files = [p.relative_to(node) for p in node.glob("dvc/files/md5/*/*")]
    shared = next(p for p in files if not p.suffix)
    host = Path(".local")
    (host / shared).parent.mkdir(parents=True)
    shutil.copyfile(node / shared, host / shared)
    monkeypatch.setattr(sys, "argv", ["local_release.py", "--sync-only"])
    local_release.main()
    assert f"added={len(files) - 1} " in capsys.readouterr().out
    assert str(shared) not in reads
    assert all((host / p).read_bytes() == (node / p).read_bytes() for p in files)
    for part in ("bundle", "analysis"):
        fetch(model, Path(part), part, store)
    assert Path("bundle/int8.onnx").read_bytes() == b"\x00\xff"
    assert Path("analysis/native.pt").read_bytes() == b"weights"
    before = {p: p.stat().st_mtime_ns for p in host.rglob("*") if p.is_file()}
    reads.clear()
    local_release.main()
    assert "added=0 bytes=0" in capsys.readouterr().out
    assert reads == [f"store/models/{model}.json"]
    assert before == {p: p.stat().st_mtime_ns for p in host.rglob("*") if p.is_file()}
    assert store.read("channels/staging-model") == model.encode()
    assert (host / "model.id").read_text() == "a" * 64


def test_release_syncs_requested_candidate_before_deploy(cluster, monkeypatch):
    node, model, _ = cluster
    Store().write("channels/staging-model", b"a" * 64)
    deployed = []

    def deploy_local(store, nodes, candidate, url, prom):
        assert store.read("channels/staging-model") == b"a" * 64
        assert store.get("models", candidate)["version"] == "MLP-test"
        for obj in node.glob("dvc/files/md5/*/*"):
            assert (
                Path(".local") / obj.relative_to(node)
            ).read_bytes() == obj.read_bytes()
        deployed.append(candidate)

    monkeypatch.setattr(local_release, "deploy_local", deploy_local)
    local_release.trial(model, "", "")
    assert deployed == [model]


@pytest.mark.parametrize("fault", ["missing", "node", "host", "manifest"])
def test_incomplete_candidate_stops_before_deployment(cluster, fault, monkeypatch):
    node, model, reads = cluster
    monkeypatch.setattr(local_release, "deploy_local", lambda *args: pytest.fail())
    store = Store()
    store.write("channels/staging-model", b"a" * 64)
    source = next(p for p in node.glob("dvc/files/md5/*/*") if p.read_bytes() == b"ref")
    local = Path(".local") / source.relative_to(node)
    if fault == "missing":
        source.unlink()
    elif fault == "node":
        source.write_bytes(b"damaged")
    elif fault == "host":
        local.parent.mkdir(parents=True)
        local.write_bytes(b"damaged")
    else:
        (node / f"store/models/{model}.json").write_bytes(b"{}")
    with pytest.raises((FileNotFoundError, ValueError)):
        local_release.trial(model, "", "")
    assert reads[0] == f"store/models/{model}.json"
    assert store.read("channels/staging-model") == b"a" * 64
    assert store.optional(f"models/{model}.json") is None
    if fault == "host":
        assert local.read_bytes() == b"damaged"
    else:
        assert not Path(".local/dvc").exists()


@pytest.mark.parametrize(
    "fault, message",
    [
        ("rejected", "отклонён"),
        ("size", "Состав каталога"),
        ("path", "Недопустимый путь"),
        ("bundle", "сумма манифеста"),
    ],
)
def test_invalid_release_does_not_publish_objects(cluster, fault, message):
    node, model, _ = cluster
    source = Store(str(node / "store"))
    manifest = source.get("models", model)
    if fault == "rejected":
        manifest["accepted"] = False
    elif fault == "size":
        manifest["analysis"]["size"] += 1
    elif fault == "path":
        raw = json.dumps([{"md5": "a" * 32, "relpath": "../escape"}]).encode()
        key = hashlib.md5(raw, usedforsecurity=False).hexdigest() + ".dir"
        path = node / "dvc/files/md5" / key[:2] / key[2:]
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(raw)
        manifest["analysis"]["md5"] = key
    else:
        manifest["bundle_sha256"] = "0" * 64
    candidate = source.put("models", manifest)
    with pytest.raises(ValueError, match=message):
        local_release.trial(candidate, "", "")
    assert not Path(".local").exists()


def test_concurrent_install_preserves_existing_object(tmp_path, monkeypatch):
    path = tmp_path / "object"

    def concurrent_write(src, dest):
        dest.write_bytes(b"existing")
        raise FileExistsError

    monkeypatch.setattr(os, "link", concurrent_write)
    with pytest.raises(ValueError, match="Конфликт"):
        local_release.add_object(path, b"new")
    assert path.read_bytes() == b"existing"
    assert list(tmp_path.iterdir()) == [path]


def test_deploy_requires_explicit_model(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["local_release.py"])
    with pytest.raises(SystemExit) as exc:
        local_release.main()
    assert exc.value.code == 2
