#!/usr/bin/env python3
"""Export a locked validation-selected Keras checkpoint with real ONNX parity.

This can recover an interrupted export without retraining or opening test data.
The explicit Torch module wrapper fixes Keras' variadic input-structure mismatch
in the Dynamo exporter, while retaining a genuinely dynamic batch dimension.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import json
from datetime import datetime, timezone

os.environ["KERAS_BACKEND"] = "torch"
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

from evaluate_ocr import digest, read_split, save_json, load_onnx


def export_candidate(run_directory, split_directory, threads=2):
    run_directory, split_directory = Path(run_directory), Path(split_directory)
    protocol = json.loads((run_directory / "protocol.json").read_text(encoding="utf-8"))
    if protocol.get("status") not in {"exporting", "export_failed", "complete"}:
        raise ValueError("Training must have finished before selecting an exported candidate")
    if (run_directory / "final-test.lock.json").exists() or any(run_directory.glob("*.test-started.json")):
        raise ValueError("Final test was opened; preserve the locked candidate instead of replacing it")
    progress = json.loads((run_directory / "progress.json").read_text(encoding="utf-8"))
    history = json.loads((run_directory / "history.json").read_text(encoding="utf-8"))
    checkpoint = run_directory / "best.keras"
    if digest(checkpoint) != progress["best_checkpoint_sha256"]:
        raise ValueError("Best checkpoint differs from completed validation selection")
    if digest(split_directory / "manifest.json") != protocol["dataset_manifest_sha256"]:
        raise ValueError("Dataset manifest differs from training protocol")
    if protocol["test_split_opened_for_training_or_selection"] is not False:
        raise ValueError("This export requires selection without test data")
    selected_epoch = progress["best_epoch"]
    selected = next(row for row in history if row["epoch"] == selected_epoch)

    import numpy as np
    import torch
    torch.set_num_threads(threads)
    import keras
    import fast_plate_ocr.train.model.layers  # register official custom layers
    from fast_plate_ocr.core.process import read_and_resize_plate_image
    from fast_plate_ocr.inference.config import PlateConfig
    model = keras.models.load_model(checkpoint, compile=False)
    config_path = run_directory / "plate_config.yaml"
    config = PlateConfig.from_yaml(config_path)
    rows, _ = read_split(split_directory, "val")
    sample = np.stack([read_and_resize_plate_image(
        row["image_path"], config.img_height, config.img_width, image_color_mode=config.image_color_mode,
        keep_aspect_ratio=config.keep_aspect_ratio, interpolation_method=config.interpolation,
        padding_color=config.padding_color) for row in rows[:32]])

    class ExplicitInput(torch.nn.Module):
        def __init__(self, inner):
            super().__init__()
            self.inner = inner

        def forward(self, x):
            return self.inner(x, training=False)

    wrapped = ExplicitInput(model)
    wrapped.eval()
    target = run_directory / "kz_cct_xs.onnx"
    temporary = run_directory / "candidate-export.tmp.onnx"
    torch.onnx.export(wrapped, (torch.from_numpy(sample[:2]),), str(temporary),
                      dynamo=True, opset_version=18, input_names=["input"], output_names=["plate"],
                      dynamic_shapes={"x": {0: torch.export.Dim("batch", min=1, max=256)}},
                      external_data=False, verbose=False)
    exported = load_onnx(temporary, config_path, threads)
    max_difference = 0.0
    for count in (1, 16, 32):
        expected = model.predict(sample[:count], verbose=0)
        actual = exported.model.run(["plate"], {"input": sample[:count]})[0]
        max_difference = max(max_difference, float(np.max(np.abs(expected - actual))))
        if not np.allclose(expected, actual, atol=1e-4, rtol=1e-4):
            raise RuntimeError("Exported ONNX failed numerical parity; do not promote")
        if not np.array_equal(expected.argmax(-1), actual.argmax(-1)):
            raise RuntimeError("Exported ONNX changed validation sample characters; do not promote")
    temporary.replace(target)
    selection = {
        "selected_epoch": selected_epoch, "selection_split": "val", "test_read": False,
        "selection_rule": protocol["selection"],
        "candidate_keras_sha256": digest(checkpoint), "candidate_onnx_sha256": digest(target),
        "candidate_config_sha256": digest(config_path),
        "export_method": "PyTorch Dynamo with explicit single-input wrapper, ONNX opset18",
        "onnx_input_dtype": "uint8", "onnx_input_shape": ["batch", config.img_height, config.img_width, 3],
        "export_validation_max_absolute_difference": max_difference,
        "export_validation_batch_sizes": [1, 16, 32],
        "dataset_manifest_sha256": protocol["dataset_manifest_sha256"],
        "selected_validation": selected["validation"], "candidate_is_customer_approved": False,
    }
    save_json(run_directory / "selection.json", selection)
    protocol.update(status="complete", finished_at=datetime.now(timezone.utc).isoformat(),
                    best_epoch=selected_epoch, export_method=selection["export_method"])
    save_json(run_directory / "protocol.json", protocol)
    print(json.dumps(selection, indent=2), flush=True)
    return selection


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--split-dir", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args(argv)
    export_candidate(args.run_dir, args.split_dir, args.threads)


if __name__ == "__main__":
    main()
