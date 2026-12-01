"""Pinned RT-DETRv2 plate detector for the explicitly selected OpenVINO GPU mode."""
from __future__ import annotations

from hashlib import file_digest
import os
from pathlib import Path


STOCK_PLATE_BACKEND = "yolov9"
OPENVINO_PLATE_BACKEND = "rtdetr-openvino-gpu"
PLATE_BACKENDS = (STOCK_PLATE_BACKEND, OPENVINO_PLATE_BACKEND)
RTDETR_FILE = "rtdetr/plate_rtdetr.onnx"
RTDETR_SIZE = 80_671_879
RTDETR_SHA256 = "50f9bf9d7eaa97ade59063ba608107203d0575a84c0fb27e0ebf3bab6f594366"


def configured_plate_backend() -> str:
    choice = os.environ.get("ULYTAU_PLATE_DETECTOR", STOCK_PLATE_BACKEND).strip()
    if choice not in PLATE_BACKENDS:
        raise ValueError("ULYTAU_PLATE_DETECTOR must be yolov9 or rtdetr-openvino-gpu")
    return choice


def verified_weights(root: Path) -> Path:
    message = "RT-DETR weights missing or incorrect. Prepare the rtdetr-openvino-gpu model cache."
    try:
        root = root.resolve()
        path = root / RTDETR_FILE
        if (path.parent.resolve().is_relative_to(root) and not path.is_symlink()
                and path.is_file() and path.stat().st_size == RTDETR_SIZE):
            with path.open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() == RTDETR_SHA256:
                    return path
    except (OSError, RuntimeError):
        raise RuntimeError(message) from None
    raise RuntimeError(message)


class OpenVINOPlateDetector:
    def __init__(self, model_root: Path):
        weights = verified_weights(model_root)
        try:
            import numpy as np
            from openvino import Core
        except ImportError:
            raise RuntimeError("OpenVINO GPU mode requires requirements-openvino.txt") from None
        try:
            self._compiled = Core().compile_model(weights, "GPU", {
                "PERFORMANCE_HINT": "LATENCY", "NUM_STREAMS": "1", "INFERENCE_PRECISION_HINT": "f16",
            })
            self._logits = self._compiled.output("logits")
            self._boxes = self._compiled.output("pred_boxes")
            logits, boxes = self._infer(np.zeros((1, 3, 640, 640), dtype=np.float32))
            if (logits.shape != (1, 300, 1) or boxes.shape != (1, 300, 4)
                    or not np.isfinite(logits).all() or not np.isfinite(boxes).all()):
                raise ValueError("Unexpected model outputs")
        except (RuntimeError, ValueError, TypeError, KeyError):
            raise RuntimeError("RT-DETR did not initialize on the OpenVINO GPU. Check the GPU and its driver.") from None

    def _infer(self, blob):
        out = self._compiled({"pixel_values": blob})
        return out[self._logits], out[self._boxes]

    def predict(self, frame):
        import cv2
        import numpy as np
        from PIL import Image
        from open_image_models.detection.core.base import DetectionResult

        height, width = frame.shape[:2]
        rgb = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        pixels = np.asarray(rgb.resize((640, 640), Image.Resampling.BICUBIC), dtype=np.float32) / 255
        blob = np.ascontiguousarray(pixels.transpose(2, 0, 1)[None])
        logits, boxes = self._infer(blob)
        scores = 1 / (1 + np.exp(-np.clip(logits[0, :, 0], -60, 60)))
        best = int(scores.argmax())
        confidence = float(scores[best])
        box = boxes[0, best]
        if not np.isfinite(confidence) or confidence < 0.05 or not np.isfinite(box).all():
            return []
        cx, cy, w, h = box
        x1, y1 = max(0, int((cx - w / 2) * width)), max(0, int((cy - h / 2) * height))
        x2, y2 = min(width, int((cx + w / 2) * width)), min(height, int((cy + h / 2) * height))
        if x1 >= x2 or y1 >= y2:
            return []
        return [DetectionResult.from_detection_data((x1, y1, x2, y2), confidence, "plate")]
