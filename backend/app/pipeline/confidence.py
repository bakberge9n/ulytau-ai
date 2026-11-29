from __future__ import annotations
from dataclasses import dataclass
from enum import Enum

class Gate(str, Enum):
    AUTO = "auto"
    REVIEW = "review"
    REJECT = "reject"

@dataclass
class GateDecision:
    gate: Gate
    reason: str
    needs_training_sample: bool

def route(conf: float, plate_valid: bool, auto_thr: float = 0.85,
          low_thr: float = 0.55) -> GateDecision:
    if conf >= auto_thr and plate_valid:
        return GateDecision(Gate.AUTO, "высокая уверенность + валидный формат РК", False)
    if conf < low_thr or not plate_valid:
        near_low = abs(conf - low_thr) < 0.1
        return GateDecision(Gate.REJECT if conf < low_thr else Gate.REVIEW,
                            "низкая уверенность / номер не распознан",
                            needs_training_sample=near_low or not plate_valid)
    return GateDecision(Gate.REVIEW, "средняя уверенность — ручная проверка", True)
