from __future__ import annotations
from dataclasses import dataclass, field
from .kz_plate import parse_plate

@dataclass
class PlateReading:
    text: str | None
    raw_text: str | None
    conf: float
    char_confs: list = field(default_factory=list)
    valid_kz: bool = False
    box: tuple | None = None

class PlateRecognizer:
    def __init__(self,
                 detector_model: str = "yolo-v9-t-384-license-plate-end2end",
                 ocr_model: str = "cct-xs-v2-global-model"):
        self._alpr = None
        self._available = False
        try:
            from fast_alpr import ALPR
            self._alpr = ALPR(detector_model=detector_model, ocr_model=ocr_model)
            self._available = True
            self._engine = "fast-alpr"
        except Exception:
            try:
                import easyocr
                self._reader = easyocr.Reader(["en"], gpu=False)
                self._available = True
                self._engine = "easyocr"
            except Exception as e:
                self._engine = "none"
                self._err = str(e)

    @property
    def available(self) -> bool:
        return self._available

    def read(self, vehicle_crop) -> PlateReading:
        if not self._available:
            return PlateReading(None, None, 0.0)
        if self._engine == "fast-alpr":
            results = self._alpr.predict(vehicle_crop)
            if not results:
                return PlateReading(None, None, 0.0)
            r = results[0]
            raw = getattr(r.ocr, "text", None) if getattr(r, "ocr", None) else None
            conf = float(getattr(r.ocr, "confidence", 0.0)) if getattr(r, "ocr", None) else 0.0
            parsed = parse_plate(raw) if raw else None
            return PlateReading(
                text=parsed.normalized if parsed else None,
                raw_text=raw, conf=conf,
                valid_kz=bool(parsed and parsed.valid),
                box=tuple(getattr(r.detection, "bounding_box", None) or ()) or None,
            )
        res = self._reader.readtext(vehicle_crop, allowlist="ABCEHKMOPTXY0123456789")
        if not res:
            return PlateReading(None, None, 0.0)
        res.sort(key=lambda x: x[2], reverse=True)
        raw, conf = res[0][1], float(res[0][2])
        parsed = parse_plate(raw)
        return PlateReading(parsed.normalized, raw, conf, valid_kz=parsed.valid)
