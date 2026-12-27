import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yaml

from pd_model.config import file_sha256, read_json


def digest(value):
    return hashlib.sha256(value).hexdigest()


def encoded(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def identifier(value):
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Неверный SHA-256")
    return value


class Store:
    def __init__(self, uri=None):
        self.uri = uri or os.getenv("RELEASE_STORE", ".local/store")
        self.parsed = urlparse(self.uri)
        self.s3 = None
        if self.parsed.scheme == "s3":
            import boto3

            self.s3 = boto3.client("s3", endpoint_url=os.getenv("S3_ENDPOINT_URL"))
        elif self.parsed.scheme:
            raise ValueError("Ожидается локальный каталог или s3://")

    def key(self, name):
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError("Неверный ключ объекта")
        return "/".join(filter(None, [self.parsed.path.strip("/"), name]))

    def write(self, name, content):
        if self.s3:
            self.s3.put_object(
                Bucket=self.parsed.netloc, Key=self.key(name), Body=content
            )
        else:
            self.key(name)
            path = Path(self.uri) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                tmp.write(content)
            os.replace(tmp.name, path)

    def read(self, name):
        if self.s3:
            return self.s3.get_object(Bucket=self.parsed.netloc, Key=self.key(name))[
                "Body"
            ].read()
        self.key(name)
        return (Path(self.uri) / name).read_bytes()

    def optional(self, name):
        try:
            return self.read(name)
        except FileNotFoundError:
            return None
        except Exception as exc:
            response = getattr(exc, "response", {})
            if response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                return None
            raise

    def put(self, kind, value):
        data = encoded(value)
        key = digest(data)
        self.write(f"{kind}/{key}.json", data)
        return key

    def get(self, kind, key):
        data = self.read(f"{kind}/{identifier(key)}.json")
        if digest(data) != key:
            raise ValueError("Контрольная сумма описания версии не совпадает")
        return json.loads(data)


def setup_dvc(work, remote):
    remote = remote or os.getenv("DVC_REMOTE", ".local/dvc")
    if "://" not in remote:
        local = Path(remote).resolve()
        local.mkdir(parents=True, exist_ok=True)
        (work / "objects").symlink_to(local, target_is_directory=True)
        remote = "objects"

    def run(*args):
        subprocess.run(
            ["dvc", *args],
            cwd=work,
            check=True,
            stdout=subprocess.DEVNULL,
            env={
                **os.environ,
                "DVC_SITE_CACHE_DIR": str(work.resolve() / ".site-cache"),
                "DVC_NO_ANALYTICS": "true",
            },
        )

    run("init", "--no-scm", "--quiet")
    run("remote", "add", "-d", "storage", remote)
    if remote.startswith("s3://") and os.getenv("S3_ENDPOINT_URL"):
        run("remote", "modify", "storage", "endpointurl", os.environ["S3_ENDPOINT_URL"])
    return run


def push_tree(source, remote=None):
    with tempfile.TemporaryDirectory() as name:
        work = Path(name)
        run = setup_dvc(work, remote)
        shutil.copytree(source, work / "payload")
        run("add", "payload")
        pointer = yaml.safe_load((work / "payload.dvc").read_text())["outs"][0]
        run("push", "payload.dvc")
        return {k: pointer[k] for k in ("md5", "size", "nfiles")}


def pull_tree(pointer, destination, remote=None):
    if not re.fullmatch(r"[0-9a-f]{32}\.dir", pointer["md5"]):
        raise ValueError("Неверная ссылка на каталог DVC")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as name:
        work = Path(name)
        run = setup_dvc(work, remote)
        out = {k: pointer[k] for k in ("md5", "size", "nfiles")}
        (work / "payload.dvc").write_text(
            yaml.safe_dump({"outs": [{**out, "hash": "md5", "path": "payload"}]})
        )
        run("pull", "payload.dvc")
        os.rename(work / "payload", destination)


def publish(candidate, store):
    from pd_model.serving.runtime import checked_bundle

    info = checked_bundle(candidate / "bundle")
    descriptor = {
        "version": info["model_version"],
        "baseline": info["baseline_version"],
        "accepted": info["accepted"],
        "schema": info["schema_version"],
        "bundle_sha256": file_sha256(candidate / "bundle/bundle.json"),
        "run": info["run_id"],
        "data": info["train_sha256"],
        "code": info["code_sha256"],
        "config": info["config_sha256"],
        "bundle": push_tree(candidate / "bundle"),
        "analysis": push_tree(candidate / "analysis"),
    }
    return store.put("models", descriptor)


def fetch(key, destination, part, store):
    manifest = store.get("models", key)
    if destination.exists() and part == "bundle":
        if file_sha256(destination / "bundle.json") != manifest["bundle_sha256"]:
            raise ValueError("В томе находится другая версия модели")
    else:
        pull_tree(manifest[part], destination)
    if part == "bundle":
        info = read_json(destination / "bundle.json")
        if file_sha256(destination / "bundle.json") != manifest["bundle_sha256"]:
            raise ValueError("Контрольная сумма комплекта не совпадает")
        for filename, expected in info["files"].items():
            path = (destination / filename).resolve()
            if (
                not path.is_relative_to(destination.resolve())
                or file_sha256(path) != expected
            ):
                raise ValueError("Контрольная сумма файла модели не совпадает")
    return manifest


def main():
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="action", required=True)
    p = sub.add_parser("publish")
    p.add_argument("candidate", type=Path)
    p = sub.add_parser("fetch")
    p.add_argument("release")
    p.add_argument("destination", type=Path)
    p.add_argument("--part", choices=["bundle", "analysis"], default="bundle")
    args = cli.parse_args()
    if args.action == "publish":
        print(publish(args.candidate, Store()))
    else:
        try:
            fetch(args.release, args.destination, args.part, Store())
        except Exception as exc:
            print(
                json.dumps(
                    {"event": "model_load_failed", "reason": type(exc).__name__}
                ),
                flush=True,
            )
            raise
        print(json.dumps({"event": "model_loaded", "release": args.release}))


if __name__ == "__main__":
    main()
