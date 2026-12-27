import numpy as np
import onnx
import torch
from torch import nn


def make_network(width, hidden):
    layers = []
    for units in hidden:
        layers.extend([nn.Linear(width, units), nn.ReLU()])
        width = units
    return nn.Sequential(*layers, nn.Linear(width, 1), nn.Sigmoid())


def load_network(path, device="cpu"):
    state = torch.load(path, map_location=device, weights_only=True)
    model = make_network(state["width"], state["hidden"])
    model.load_state_dict(state["weights"])
    return model.to(device).eval()


def export_fp32(model, width, path):
    torch.onnx.export(
        model.cpu().eval(),
        torch.zeros(1, width),
        str(path),
        input_names=["features"],
        output_names=["probability"],
        dynamic_axes={"features": {0: "batch"}, "probability": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    onnx.checker.check_model(str(path), full_check=True)


def encode(preprocessor, frame):
    return np.ascontiguousarray(preprocessor.transform(frame), dtype=np.float32)
