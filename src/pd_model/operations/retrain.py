import argparse
import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pandas as pd
import sqlalchemy as sa
import yaml
from sqlalchemy.exc import IntegrityError

from pd_model.config import TARGET, file_sha256
from pd_model.operations.artifacts import Store, digest, encoded, fetch, identifier
from pd_model.operations.artifacts import publish, pull_tree, push_tree
from pd_model.operations.events import engine

tables = sa.MetaData()
bindings = sa.Table(
    "retrain_inputs",
    tables,
    sa.Column("run", sa.String(240), primary_key=True),
    sa.Column("data_id", sa.String(64), nullable=False),
    sa.Column("base_id", sa.String(64), nullable=False),
)
jobs = sa.Table(
    "retrain_jobs",
    tables,
    sa.Column("key", sa.String(64), primary_key=True),
    sa.Column("state", sa.String(24), nullable=False),
    sa.Column("owner", sa.String(36)),
    sa.Column("lease", sa.Float, nullable=False),
    sa.Column("model_id", sa.String(64)),
)


def notify_airflow(reason, conf):
    event = {"reason": reason, **conf}
    run_id = "event-" + digest(encoded(event))
    if os.getenv("AIRFLOW_NOTIFY_MODE") == "outbox":
        Store().write("airflow-events/" + run_id + ".json", encoded(event))
        return run_id
    url = (
        os.environ["AIRFLOW_API_URL"].rstrip("/")
        + "/api/v2/dags/scoring_retrain/dagRuns"
    )
    response = httpx.post(
        url,
        headers={"Authorization": "Bearer " + os.environ["AIRFLOW_API_TOKEN"]},
        json={"dag_run_id": run_id, "logical_date": None, "conf": event},
        timeout=20,
    )
    if response.status_code != 409:
        response.raise_for_status()
    return run_id


def register_data(path, store, previous=None, test_path=None):
    from pd_model.data.validation import require_valid

    frame = pd.read_csv(path)
    require_valid(frame, "processed")
    if frame.ID.duplicated().any():
        raise ValueError("Повторяющиеся идентификаторы заявок")
    if test_path:
        held = pd.read_csv(test_path, usecols=["ID", "feature_group"])
        if set(held.ID) & set(frame.ID) or set(held.feature_group) & set(
            frame.feature_group
        ):
            raise ValueError("Пересечение с отложенной выборкой")
    tokens = {
        digest(encoded([int(i), str(g), int(y)]))
        for i, g, y in frame[["ID", "feature_group", TARGET]].itertuples(
            index=False, name=None
        )
    }
    latest = store.optional("channels/latest-data")
    if previous is None and latest:
        previous = latest.decode()
    source_hash = file_sha256(path)
    if (
        previous
        and store.get("datasets", identifier(previous))["sha256"] == source_hash
    ):
        return previous
    prior = set()
    if previous:
        prior = set(store.get("datasets", identifier(previous))["labeled_keys"])
    with tempfile.TemporaryDirectory() as name:
        source = Path(name)
        shutil.copy2(path, source / "train.csv")
        descriptor = {
            "sha256": file_sha256(path),
            "rows": len(frame),
            "new_labels": len(tokens - prior),
            "parent": previous,
            "labeled_keys": sorted(tokens),
            "pointer": push_tree(source),
        }
    data_id = store.put("datasets", descriptor)
    store.write("channels/latest-data", data_id.encode())
    return data_id


def count_new_labels(store, dataset, trained_sha256):
    training = dataset
    while training["sha256"] != trained_sha256:
        parent = training.get("parent")
        if parent is None:
            raise ValueError("В истории данных нет обучающей выборки базовой модели")
        training = store.get("datasets", parent)
    return len(set(dataset["labeled_keys"]).difference(training["labeled_keys"]))


class Retraining:
    def __init__(self, url=None):
        self.db = engine(url)
        with self.db.begin() as con:
            if self.db.dialect.name == "postgresql":
                con.execute(sa.text("SELECT pg_advisory_xact_lock(381712)"))
            tables.create_all(con)
        self.store = Store()

    def inputs(self, run, conf, config):
        from pd_model.neural.train import code_version

        if conf.get("reason", "schedule") not in {"schedule", "data", "drift"}:
            raise ValueError("Неизвестная причина запуска")
        with self.db.begin() as con:
            row = (
                con.execute(sa.select(bindings).where(bindings.c.run == run))
                .mappings()
                .first()
            )
            if not row:
                data = (
                    conf.get("dataset_id")
                    or self.store.read("channels/latest-data").decode()
                )
                channel = os.getenv("RELEASE_CHANNEL", "staging")
                deployed = self.store.optional("channels/" + channel + "-model")
                base = conf.get("base_id") or (
                    deployed.decode() if deployed else os.environ["MODEL_RELEASE"]
                )
                try:
                    with con.begin_nested():
                        con.execute(
                            bindings.insert().values(
                                run=run,
                                data_id=identifier(data),
                                base_id=identifier(base),
                            )
                        )
                except IntegrityError:
                    pass
                row = (
                    con.execute(sa.select(bindings).where(bindings.c.run == run))
                    .mappings()
                    .one()
                )
        dataset = self.store.get("datasets", row["data_id"])
        key = digest(
            encoded(
                [dataset["sha256"], code_version(), file_sha256(config), row["base_id"]]
            )
        )
        return key, dataset, row["base_id"]

    def status(self, key):
        with self.db.connect() as con:
            return (
                con.execute(sa.select(jobs).where(jobs.c.key == key)).mappings().first()
            )

    def claim(self, key, owner, seconds=7200):
        now = time.time()
        with self.db.begin() as con:
            try:
                with con.begin_nested():
                    con.execute(
                        jobs.insert().values(
                            key=key, state="running", owner=owner, lease=now + seconds
                        )
                    )
                return True
            except IntegrityError:
                q = jobs.update().where(
                    jobs.c.key == key,
                    jobs.c.state.in_(["running", "failed"]),
                    jobs.c.lease <= now,
                )
                return (
                    con.execute(
                        q.values(state="running", owner=owner, lease=now + seconds)
                    ).rowcount
                    == 1
                )

    def finish(self, key, owner, state, release=None):
        with self.db.begin() as con:
            changed = con.execute(
                jobs.update()
                .where(
                    jobs.c.key == key, jobs.c.owner == owner, jobs.c.state == "running"
                )
                .values(state=state, lease=0, model_id=release)
            ).rowcount
            if changed != 1:
                raise RuntimeError("Задача потеряла право публикации")

    def run(self, key, data, base, config):
        from pd_model.neural.train import train

        owner = str(uuid.uuid4())
        if not self.claim(key, owner):
            return self.status(key)["state"]
        try:
            with tempfile.TemporaryDirectory() as name:
                work = Path(name)
                pull_tree(data["pointer"], work / "data")
                if file_sha256(work / "data/train.csv") != data["sha256"]:
                    raise ValueError("Повреждена версия обучающих данных")
                incumbent = work / "incumbent"
                fetch(base, incumbent, "bundle", self.store)
                result = train(
                    work / "data/train.csv",
                    work / "candidate",
                    config,
                    incumbent / "e5",
                    incumbent=incumbent,
                )
                release = publish(work / "candidate", self.store)
                state = "pending" if result["promotion_accepted"] else "rejected"
                self.finish(key, owner, state, release)
                return state
        except Exception:
            self.finish(key, owner, "failed")
            raise

    def dispatch(self, key):
        row = self.status(key)
        if not row or row["state"] != "pending":
            return
        release = row["model_id"]
        if os.environ.get("DISPATCH_MODE", "local") == "local":
            self.store.write(
                "outbox/" + release + ".json", encoded({"model_id": release})
            )
        else:
            response = httpx.post(
                "https://api.github.com/repos/"
                + os.environ["GITHUB_REPOSITORY"]
                + "/dispatches",
                headers={"Authorization": "Bearer " + os.environ["DISPATCH_TOKEN"]},
                json={
                    "event_type": "scoring-candidate",
                    "client_payload": {"model_id": release},
                },
                timeout=20,
            )
            response.raise_for_status()
        with self.db.begin() as con:
            con.execute(
                jobs.update()
                .where(jobs.c.key == key, jobs.c.state == "pending")
                .values(state="dispatched")
            )


def main():
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="action", required=True)
    p = sub.add_parser("register")
    p.add_argument("data", type=Path)
    p.add_argument("--previous")
    p.add_argument("--heldout", type=Path)
    p.add_argument("--notify", action="store_true")
    for step in ("gate", "train", "dispatch"):
        p = sub.add_parser(step)
        p.add_argument("--run", required=True)
        p.add_argument("--conf", default="{}")
        p.add_argument("--config", type=Path, default=Path("config/platform.yaml"))
    args = cli.parse_args()
    if args.action == "register":
        data = register_data(args.data, Store(), args.previous, args.heldout)
        if args.notify:
            notify_airflow("data", {"dataset_id": data})
        print(data)
        return
    control = Retraining()
    key, data, base = control.inputs(args.run, json.loads(args.conf), args.config)
    min_labels = yaml.safe_load(args.config.read_text())["monitoring"]["min_labels"]
    from pd_model.neural.train import code_version

    active = control.store.get("models", base)
    already_trained = (
        active.get("data") == data["sha256"]
        and active.get("code") == code_version()
        and active.get("config") == file_sha256(args.config)
    )
    if (
        already_trained
        or count_new_labels(control.store, data, active["data"]) < min_labels
    ):
        raise SystemExit(99)
    if args.action == "gate":
        row = control.status(key)
        if row and row["state"] in {"dispatched", "rejected"}:
            raise SystemExit(99)
    elif args.action == "train":
        print(control.run(key, data, base, args.config))
    else:
        control.dispatch(key)


if __name__ == "__main__":
    main()
