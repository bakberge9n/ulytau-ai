import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import numpy as np
from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.detector import Detection
from backend.app.pipeline.alpr import PlateReading
from backend.app.pipeline.zones import ZoneSet, Zone

class FakeDetector:
    available = True
    def __init__(self, box): self.box = box
    def detect(self, frame): return [Detection("car", 0.9, self.box)]

class FakeRecognizer:
    available = True
    def __init__(self, text, conf): self.text, self.conf = text, conf
    def read(self, crop): return PlateReading(self.text, self.text, self.conf, valid_kz=True)

def _frame():
    return np.zeros((100, 100, 3), dtype=np.uint8)

def test_yellow_line_fixed_flow():
    zone = Zone("z1", "Жёлтая линия", "forbidden",
                [[0.3, 0.3], [0.7, 0.3], [0.7, 0.9], [0.3, 0.9]], "CAM-01")
    eng = VisionEngine("CAM-01", "yellow_line", ZoneSet([zone]),
                       detector=FakeDetector((30, 40, 70, 80)),
                       recognizer=FakeRecognizer("689 BAK 20", 0.92))
    seen = []
    for t in range(0, 200):
        seen += eng.process(_frame(), t=float(t))
    types = [e["type"] for e in seen]
    assert "detected" in types, types
    assert "fixed" in types, types

def test_parking_fee_flow():
    zone = Zone("z2", "Платная зона A", "paid",
                [[0.2, 0.3], [0.8, 0.3], [0.8, 0.9], [0.2, 0.9]], "CAM-02")
    eng = VisionEngine("CAM-02", "parking", ZoneSet([zone]),
                       detector=FakeDetector((30, 40, 70, 80)),
                       recognizer=FakeRecognizer("123 ABC 20", 0.9))
    seen = []
    # Continuous observations, followed by an observed trajectory outside the
    # paid zone. Disappearance alone does not establish an exit or a fee.
    eng.detector.box = (30, 50, 70, 95)
    seen += eng.process(_frame(), t=-1)
    eng.detector.box = (30, 40, 70, 80)
    for t in range(3599):
        seen += eng.process(_frame(), t=float(t))
    for t, box in enumerate([(20,40,60,80), (10,40,50,80), (0,40,40,80),
                             (0,40,30,80), (0,40,30,80)], 3599):
        eng.detector.box = box
        seen += eng.process(_frame(), t=float(t))
    exits = [e for e in seen if e["type"] == "exit"]
    assert exits, seen
    assert exits[-1]["amount"] == 100, exits

if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
