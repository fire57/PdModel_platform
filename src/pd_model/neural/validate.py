import argparse
from pathlib import Path

import joblib
import numpy as np
import onnx
import pandas as pd
import torch

from pd_model.config import FEATURES, read_json
from pd_model.neural.network import encode, load_network
from pd_model.serving.runtime import infer, session


def verify(model, path, matrix, threshold, atol):
    onnx.checker.check_model(str(path), full_check=True)
    engine = session(path)
    with torch.inference_mode():
        native = model(torch.from_numpy(matrix)).numpy()[:, 0]
    if not np.isfinite(native).all():
        raise ValueError("Исходная модель вернула неконечное значение")
    nearest = np.argsort(np.abs(native - threshold))[:16]
    indices = [np.array([nearest[0]]), nearest, np.arange(len(matrix))]
    worst, changed = 0.0, 0
    for idx in indices:
        actual = infer(engine, matrix[idx])
        worst = max(worst, float(np.abs(native[idx] - actual).max()))
        changed += int(np.sum((native[idx] >= threshold) != (actual >= threshold)))
    if worst > atol or changed:
        raise ValueError(f"Конвертация: max_abs_error={worst}, class_changes={changed}")
    return {"max_abs_error": worst, "class_changes": changed, "rows": len(matrix)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("data")
    parser.add_argument("--onnx", type=Path)
    args = parser.parse_args()
    meta = read_json(args.bundle / "bundle.json")
    matrix = encode(
        joblib.load(args.bundle / "preprocess.joblib"), pd.read_csv(args.data)[FEATURES]
    )
    print(
        verify(
            load_network(args.bundle.parent / "analysis/native.pt"),
            args.onnx or args.bundle / "fp32.onnx",
            matrix,
            meta["threshold"],
            meta["atol"],
        )
    )


if __name__ == "__main__":
    main()
