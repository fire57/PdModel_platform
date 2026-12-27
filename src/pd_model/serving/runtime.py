import os
from pathlib import Path

import joblib
import numpy as np
import onnxruntime as ort

from pd_model.config import FEATURES, SCHEMA_VERSION, file_sha256, read_json


def session(path, device="cpu", profile=False):
    options = ort.SessionOptions()
    options.intra_op_num_threads = int(os.getenv("ORT_THREADS", "1"))
    options.inter_op_num_threads = 1
    options.enable_profiling = profile
    providers = ["CPUExecutionProvider"]
    if device == "cuda":
        if "CUDAExecutionProvider" not in ort.get_available_providers():
            raise RuntimeError("CUDAExecutionProvider недоступен")
        ort.preload_dlls(directory="")
        providers.insert(0, "CUDAExecutionProvider")
    elif device != "cpu":
        raise ValueError("Устройство должно быть cpu или cuda")
    engine = ort.InferenceSession(str(path), options, providers=providers)
    if engine.get_providers()[0] != providers[0]:
        raise RuntimeError("Запрошенный execution provider не инициализирован")
    return engine


def infer(engine, matrix):
    value = engine.run(["probability"], {"features": matrix})[0]
    if value.shape != (len(matrix), 1) or not np.isfinite(value).all():
        raise ValueError("Некорректная форма или значение вероятности")
    if np.any((value < 0) | (value > 1)):
        raise ValueError("Вероятность вне диапазона")
    return value[:, 0]


def checked_bundle(directory, expected=None):
    directory = Path(directory)
    manifest = directory / "bundle.json"
    if expected and file_sha256(manifest) != expected:
        raise ValueError("Контрольная сумма манифеста не совпадает")
    info = read_json(manifest)
    if info["features"] != FEATURES or info["schema_version"] != SCHEMA_VERSION:
        raise ValueError("Несовместимая схема комплекта")
    for name, digest in info["files"].items():
        path = (directory / name).resolve()
        if not path.is_relative_to(directory.resolve()) or file_sha256(path) != digest:
            raise ValueError(f"Контрольная сумма файла {name} не совпадает")
    return info


class NeuralScorer:
    def __init__(self, directory, info, device="cpu"):
        self.preprocess = joblib.load(directory / "preprocess.joblib")
        filename = "fp32.onnx" if device == "cuda" else info["serving_file"]
        self.engine = session(directory / filename, device)
        self.metadata = info

    def probabilities(self, frame):
        matrix = np.ascontiguousarray(
            self.preprocess.transform(frame), dtype=np.float32
        )
        return infer(self.engine, matrix)

    def predict(self, frame):
        p = float(self.probabilities(frame)[0])
        return {
            "default_probability": p,
            "default_prediction": int(p >= self.metadata["threshold"]),
            "threshold": self.metadata["threshold"],
            "model_version": self.metadata["model_version"],
            "schema_version": self.metadata["schema_version"],
        }
