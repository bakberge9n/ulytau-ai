from __future__ import annotations
from dataclasses import dataclass

VEHICLE_CLASSES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}

@dataclass
class Detection:
    cls: str
    conf: float
    xyxy: tuple

class VehicleDetector:
    def __init__(self, weights: str = "yolo11n.pt", conf: float = 0.35, device: str = "cpu"):
        self.conf = conf
        self._model = None
        self._available = False
        try:
            from ultralytics import YOLO
            self._model = YOLO(weights)
            self._model.to(device)
            self._available = True
        except Exception as e:
            self._err = str(e)

    @property
    def available(self) -> bool:
        return self._available

    def detect(self, frame) -> list[Detection]:
        if not self._available:
            return []
        res = self._model.predict(frame, conf=self.conf, verbose=False, classes=list(VEHICLE_CLASSES))
        out: list[Detection] = []
        for r in res:
            for b in r.boxes:
                c = int(b.cls[0])
                if c in VEHICLE_CLASSES:
                    x1, y1, x2, y2 = (float(v) for v in b.xyxy[0])
                    out.append(Detection(VEHICLE_CLASSES[c], float(b.conf[0]), (x1, y1, x2, y2)))
        return out
