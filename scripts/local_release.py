import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from pd_model.config import file_sha256, write_json
from pd_model.operations.artifacts import Store, digest, identifier, pull_tree
from pd_model.operations.release import COMPONENTS, assemble, deploy, record_images
from pd_model.serving.runtime import checked_bundle


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def read_kind(node, name):
    return subprocess.check_output(
        ["docker", "exec", node, "cat", f"/var/local/scoring/{name}"], timeout=30
    )


def stage_tree(node, pointer, remote, staging):
    def stage(key, directory=False):
        pattern = r"[0-9a-f]{32}\.dir" if directory else r"[0-9a-f]{32}"
        if not re.fullmatch(pattern, key):
            raise ValueError("Неверный ключ объекта DVC")
        name = Path("files/md5") / key[:2] / key[2:]
        target = staging / name
        if not target.exists():
            local = remote / name
            data = (
                local.read_bytes() if local.exists() else read_kind(node, f"dvc/{name}")
            )
            if hashlib.md5(data, usedforsecurity=False).hexdigest() != key[:32]:
                raise ValueError(f"Не совпадает MD5 объекта DVC {key}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return target

    index = stage(pointer["md5"], directory=True)
    entries = json.loads(index.read_bytes())
    names = set()
    size = 0
    for entry in entries:
        path = Path(entry["relpath"])
        if path.is_absolute() or ".." in path.parts or not path.parts or path in names:
            raise ValueError("Недопустимый путь в каталоге DVC")
        names.add(path)
        size += stage(entry["md5"]).stat().st_size
    if len(names) != pointer["nfiles"] or size != pointer["size"]:
        raise ValueError("Состав каталога DVC не совпадает с описанием модели")


def add_object(path, data):
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
            tmp.write(data)
            tmp.flush()
            try:
                os.link(tmp.name, path)
                return True
            except FileExistsError:
                pass
    if path.read_bytes() != data:
        raise ValueError(f"Конфликт содержимого {path}")
    return False


def verify_model(work, manifest):
    for part in ("bundle", "analysis"):
        pull_tree(manifest[part], work / part, str(work / "dvc"))
    info = checked_bundle(work / "bundle", manifest["bundle_sha256"])
    if (
        info["accepted"] is not True
        or info["model_version"] != manifest["version"]
        or info["run_id"] != manifest["run"]
        or info["train_sha256"] != manifest["data"]
        or info["serving_file"] not in info["files"]
    ):
        raise ValueError("Комплект не соответствует версии модели")
    for ref in ("reference", "labeled_reference"):
        path = work / "analysis" / f"{ref}.csv"
        if file_sha256(path) != info[f"{ref}_sha256"]:
            raise ValueError(f"Не совпадает SHA-256 файла {path.name}")


def sync_model(node, model, store, remote):
    key = f"models/{identifier(model)}.json"
    raw = read_kind(node, f"store/{key}")
    if digest(raw) != model or store.optional(key) not in (None, raw):
        raise ValueError("Не совпадает SHA-256 описания модели")
    manifest = json.loads(raw)
    if manifest["accepted"] is not True:
        raise ValueError("Кандидат отклонён на валидации")

    with tempfile.TemporaryDirectory() as name:
        work = Path(name)
        staging = work / "dvc"
        for part in ("bundle", "analysis"):
            stage_tree(node, manifest[part], remote, staging)
        verify_model(work, manifest)

        # Сначала файлы, затем индексы DVC и только после них описание модели.
        added = size = 0
        objects = staging.glob("files/md5/*/*")
        for src in sorted(objects, key=lambda p: p.suffix == ".dir"):
            dest = remote / src.relative_to(staging)
            if add_object(dest, src.read_bytes()):
                added += 1
                size += src.stat().st_size
        add_object(Path(store.uri) / key, raw)
    print(f"DVC_SYNC_OK model={model} added={added} bytes={size}")


def trial(model, url, prom, sync_only=False):
    if output("kubectl", "config", "current-context") != "kind-pd-scoring-lab":
        raise ValueError("Проверка предназначена для kind-pd-scoring-lab")
    nodes = output("kind", "get", "nodes", "--name", "pd-scoring-lab").split()
    if not nodes:
        raise ValueError("У кластера pd-scoring-lab нет узлов")
    uri = os.getenv("RELEASE_STORE", ".local/store")
    remote = os.getenv("DVC_REMOTE", ".local/dvc")
    if not uri or not remote or "://" in uri or "://" in remote:
        raise ValueError("Для kind нужны локальные каталоги RELEASE_STORE и DVC_REMOTE")
    store = Store(uri)
    if model is None and sync_only:
        model = store.read("channels/staging-model").decode().strip()
    sync_model(nodes[0], model, store, Path(remote))
    if not sync_only:
        deploy_local(store, nodes, model, url, prom)


def deploy_local(store, nodes, model, url, prom):
    images = {}
    for node in nodes:

        def ctr(*args):
            return output(
                "docker", "exec", node, "ctr", "-n", "k8s.io", "images", *args
            )

        rows = [line.split() for line in ctr("list").splitlines()[1:]]
        for name in COMPONENTS:
            repository = "docker.io/library/pdplatform-" + name
            image = next(row for row in rows if row[0] == repository + ":dev")
            immutable = repository + "@" + image[2]
            if not any(row[0] == immutable for row in rows):
                ctr("tag", image[0], immutable)
            if name in images and images[name] != immutable:
                raise ValueError("Разные образы на узлах кластера")
            images[name] = immutable
    identity = hashlib.sha1(
        json.dumps(images, sort_keys=True).encode(), usedforsecurity=False
    ).hexdigest()
    ns = "scoring-local"
    os.environ.update(
        SCORING_NAMESPACE=ns,
        SCORING_URL=url,
        PROMETHEUS_URL=prom,
        SSL_CERT_FILE=str(Path(".local/kube/tls/cert.pem").resolve()),
    )
    values = json.loads(
        output("helm", "get", "values", "scoring", "-n", ns, "-o", "json")
    )
    os.environ["SCORING_VALUES"] = json.dumps(values)
    record_images(store, identity, images)
    release = assemble(store, identity, model)
    deploy(store, release, "staging", identity)

    def revision():
        rows = json.loads(output("helm", "history", "scoring", "-n", ns, "-o", "json"))
        return int(rows[-1]["revision"])

    before = revision()
    deploy(store, release, "staging", identity)
    after = revision()
    for node in nodes:
        output(
            "docker",
            "cp",
            str(Path(store.uri) / "channels/staging-model"),
            node + ":/var/local/scoring/store/channels/staging-model",
        )
        output(
            "docker",
            "exec",
            node,
            "chmod",
            "a+r",
            "/var/local/scoring/store/channels/staging-model",
        )
    if before != after:
        raise ValueError("Повтор события изменил ревизию")
    write_json(
        "reports/benchmarks/staging-local.json",
        {
            "model": model,
            "release": release,
            "revision_after_deploy": before,
            "revision_after_retry": after,
            "observed_slo": True,
            "images": images,
        },
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("model", nargs="?")
    parser.add_argument(
        "--sync-only",
        action="store_true",
        help="Восстановить модель из kind без деплоя. По умолчанию берётся staging.",
    )
    parser.add_argument("--url", default="https://localhost:18611")
    parser.add_argument("--prometheus", default="http://127.0.0.1:18609")
    args = parser.parse_args()
    if not args.sync_only and args.model is None:
        parser.error("Для выпуска укажите ID модели")
    os.environ["KUBECONFIG"] = str(Path(".local/kube/config").resolve())
    trial(args.model, args.url, args.prometheus, args.sync_only)


if __name__ == "__main__":
    main()
