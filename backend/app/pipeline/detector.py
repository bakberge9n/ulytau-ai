from __future__ import annotations
from dataclasses import dataclass
import os
from pathlib import Path

from .model_cache import VEHICLE, local_model_file, model_directory, production_mode
from .openvino_plate import OPENVINO_PLATE_BACKEND, configured_plate_backend

VEHICLE_CLASSES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}


def vehicle_weights_path(weights: str | None = None, *, require_local: bool = False) -> Path:
    override = weights or os.environ.get("ULYTAU_VEHICLE_WEIGHTS")
    if production_mode() and not override:
        return local_model_file(model_directory(), VEHICLE)
    path = Path(override) if override else model_directory() / VEHICLE.relative
    if require_local and (not path.is_file() or path.stat().st_size == 0):
        raise RuntimeError("Local vehicle weights are missing. Run scripts/prepare_cv_models.py before starting CV.")
    return path


@dataclass
class Detection:
    cls: str
    conf: float
    xyxy: tuple

class VehicleDetector:
    def __init__(self, weights: str | None = None, conf: float = 0.35, device: str = "cpu",
                 imgsz: int | None = None):
        self.conf = conf
        requested_size = imgsz if imgsz is not None else os.environ.get("ULYTAU_VEHICLE_IMGSZ", "640")
        if isinstance(requested_size, bool) or str(requested_size) not in {"640", "960", "1280"}:
            raise ValueError("Vehicle input size must be 640, 960 or 1280")
        self.imgsz = int(requested_size)
        self._model = None
        self._available = False
        backend = configured_plate_backend()
        production = production_mode()
        model_path = vehicle_weights_path(weights, require_local=production or backend == OPENVINO_PLATE_BACKEND)
        if production:
            os.environ["YOLO_OFFLINE"] = "true"
            os.environ["YOLO_AUTOINSTALL"] = "false"
        try:
            from ultralytics import YOLO, settings
            settings.update({"sync": False})
            model_path.parent.mkdir(parents=True, exist_ok=True)
            self._model = YOLO(str(model_path))
            self._model.to(device)
            self._available = True
        except Exception as e:
            self._err = str(e)

    @property
    def available(self) -> bool:
        return self._available

    def warmup(self) -> None:
        import numpy as np

        self.detect(np.zeros((self.imgsz, self.imgsz, 3), dtype=np.uint8))

    def detect(self, frame) -> list[Detection]:
        if not self._available:
            return []
        res = self._model.predict(frame, conf=self.conf, imgsz=self.imgsz,
                                  verbose=False, classes=list(VEHICLE_CLASSES))
        out: list[Detection] = []
        for r in res:
            for b in r.boxes:
                c = int(b.cls[0])
                if c in VEHICLE_CLASSES:
                    x1, y1, x2, y2 = (float(v) for v in b.xyxy[0])
                    out.append(Detection(VEHICLE_CLASSES[c], float(b.conf[0]), (x1, y1, x2, y2)))
        return out
