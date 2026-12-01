"""Exercise pinned-path and tensor contracts without a GPU or network."""
from hashlib import sha256
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from backend.app.pipeline import openvino_plate as plate


def test_gpu_mode_rejects_missing_vehicle_weights_before_ultralytics_import(tmp_path, monkeypatch):
    from backend.app.pipeline.detector import VehicleDetector

    monkeypatch.setenv("ULYTAU_PLATE_DETECTOR", plate.OPENVINO_PLATE_BACKEND)
    monkeypatch.setenv("ULYTAU_VEHICLE_WEIGHTS", str(tmp_path / "unprepared.pt"))
    monkeypatch.setitem(sys.modules, "ultralytics", None)

    with pytest.raises(RuntimeError, match="Local vehicle weights are missing"):
        VehicleDetector()


def test_missing_or_altered_gpu_weights_are_rejected_before_loading(tmp_path, monkeypatch):
    valid = b"known artifact"
    monkeypatch.setattr(plate, "RTDETR_SIZE", len(valid))
    monkeypatch.setattr(plate, "RTDETR_SHA256", sha256(valid).hexdigest())
    path = tmp_path / plate.RTDETR_FILE
    path.parent.mkdir()
    with pytest.raises(RuntimeError, match="weights missing or incorrect"):
        plate.OpenVINOPlateDetector(tmp_path)

    path.write_bytes(valid)
    assert plate.verified_weights(tmp_path) == path.resolve()
    path.write_bytes(b"X" + valid[1:])
    with pytest.raises(RuntimeError, match="weights missing or incorrect") as error:
        plate.verified_weights(tmp_path)
    assert str(tmp_path) not in str(error.value)


def test_gpu_initialization_failure_is_sanitized_and_never_tries_cpu(tmp_path, monkeypatch):
    monkeypatch.setattr(plate, "verified_weights", lambda root: root / "verified.onnx")
    compile_model = Mock(side_effect=RuntimeError("GPU absent, private driver diagnostic"))
    monkeypatch.setitem(sys.modules, "openvino", SimpleNamespace(
        Core=lambda: SimpleNamespace(compile_model=compile_model)))

    with pytest.raises(RuntimeError, match="OpenVINO GPU") as error:
        plate.OpenVINOPlateDetector(tmp_path)
    assert "private" not in str(error.value)
    compile_model.assert_called_once()
    assert compile_model.call_args.args[1] == "GPU"


@pytest.mark.parametrize("logit, expected", [(0.0, (0, 5, 31, 15)), (-4.0, None)])
def test_rtdetr_selects_top_box_applies_threshold_and_clips(logit, expected, monkeypatch):
    result_type = SimpleNamespace(from_detection_data=lambda box, confidence, label: (box, label))
    monkeypatch.setitem(sys.modules, "open_image_models.detection.core.base",
                        SimpleNamespace(DetectionResult=result_type))
    detector = plate.OpenVINOPlateDetector.__new__(plate.OpenVINOPlateDetector)
    frame = np.full((20, 100, 3), (10, 20, 30), dtype=np.uint8)

    def infer(blob):
        assert blob.shape == (1, 3, 640, 640) and blob.dtype == np.float32
        np.testing.assert_allclose(blob[0, :, 0, 0], np.array([30, 20, 10]) / 255)
        logits = np.full((1, 300, 1), -5, dtype=np.float32)
        boxes = np.zeros((1, 300, 4), dtype=np.float32)
        logits[0, 7, 0] = logit
        boxes[0, 7] = (0.0625, 0.5, 0.5, 0.5)
        return logits, boxes

    detector._infer = infer
    assert detector.predict(frame) == ([] if expected is None else [(expected, "plate")])
