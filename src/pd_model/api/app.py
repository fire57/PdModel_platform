import hashlib
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, Header, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from pd_model.api.schemas import ClientData, PredictionResponse
from pd_model.config import FEATURES, project_root
from pd_model.models.predict import load_bundle, predict_records
from pd_model.operations.events import Events
from pd_model.serving.metrics import instrument


def assigned(key, share, primary, has_candidate, salt):
    if not has_candidate or not key:
        return primary
    number = int.from_bytes(
        hashlib.sha256((salt + ":" + key).encode()).digest()[:8], "big"
    )
    return "B" if number % 10000 < round(share * 100) else "A"


def create_app(model_path=None, *, bundle_dir=None, database_url=None):
    @asynccontextmanager
    async def lifespan(application):
        state = application.state
        directory = bundle_dir or (
            os.getenv("PD_BUNDLE_DIR") if model_path is None else None
        )
        state.neural = None
        state.events = None
        state.share = float(os.getenv("AB_PERCENT_B", "50"))
        state.primary = os.getenv("PRIMARY_VARIANT", "A")
        state.salt = os.getenv("EXPERIMENT_SALT", "credit-ab-v1")
        if not 0 <= state.share <= 100 or state.primary not in ("A", "B"):
            raise ValueError("Неверная конфигурация A/B")
        if directory:
            from pd_model.serving.runtime import NeuralScorer, checked_bundle

            directory = Path(directory)
            info = checked_bundle(directory, os.getenv("BUNDLE_SHA256"))
            state.neural = NeuralScorer(
                directory, info, os.getenv("SCORING_DEVICE", "cpu")
            )
            path = directory / "e5/pipeline.joblib"
            state.events = Events(database_url)
            model_metric.labels("B", info["model_version"]).set(1)
        else:
            path = model_path or os.environ.get(
                "MODEL_PATH", str(project_root() / "models/champion/pipeline.joblib")
            )
            state.primary = "A"
        state.pipeline, state.metadata = load_bundle(path)
        model_metric.labels("A", state.metadata["model_version"]).set(1)
        try:
            yield
        finally:
            state.pipeline = None
            if state.events:
                state.events.engine.dispose()

    application = FastAPI(
        title="Credit Default Prediction API", version="0.2.0", lifespan=lifespan
    )
    model_metric = instrument(application)

    @application.get("/health")
    def health():
        return {"status": "ok"}

    @application.get("/ready")
    def ready():
        s = application.state
        if s.pipeline is None:
            raise HTTPException(status_code=503, detail="Model is not ready")
        info = s.neural.metadata if s.primary == "B" else s.metadata
        return {
            "status": "ready",
            "model_version": info["model_version"],
            "schema_version": info["schema_version"],
            "profile": s.metadata.get("profile", "full"),
            "release": os.getenv("MODEL_RELEASE", "local"),
            "variants": {
                "A": s.metadata["model_version"],
                **({"B": s.neural.metadata["model_version"]} if s.neural else {}),
            },
        }

    @application.post("/predict", response_model=PredictionResponse)
    def predict(
        data: ClientData,
        request: Request,
        experiment_key: str | None = Header(
            None, alias="X-Experiment-Key", max_length=256
        ),
    ):
        state = application.state
        payload = data.model_dump()
        frame = pd.DataFrame([payload], columns=FEATURES)
        variant = assigned(
            experiment_key,
            state.share,
            state.primary,
            state.neural is not None,
            state.salt,
        )
        reply = (
            state.neural.predict(frame)
            if variant == "B"
            else predict_records(state.pipeline, state.metadata, frame)[0]
        )
        request.state.version = reply["model_version"]
        request.state.release = os.getenv("MODEL_RELEASE")
        if state.events:
            try:
                state.events.record(
                    request.state.prediction_id,
                    time.time(),
                    payload,
                    reply,
                    variant,
                    os.getenv("MODEL_RELEASE"),
                )
            except SQLAlchemyError:
                raise HTTPException(503, "Prediction store unavailable") from None
        return reply

    return application


app = create_app()
