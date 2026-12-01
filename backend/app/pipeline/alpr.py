from __future__ import annotations
from dataclasses import dataclass, field
import hashlib
import math
import os
from pathlib import Path
from statistics import mean
from .kz_plate import parse_plate, KZ_ALLOWED_LETTERS
from .model_cache import (
    CCT_CONFIG, CCT_MODEL, DEFAULT_OCR_MODEL, STOCK_PLATE_MODEL, YOLOV9,
    local_model_file, model_directory, production_mode,
)
from .openvino_plate import (
    OPENVINO_PLATE_BACKEND, RTDETR_SHA256, OpenVINOPlateDetector, configured_plate_backend,
)

@dataclass
class PlateReading:
    text: str | None
    raw_text: str | None
    conf: float
    char_confs: list = field(default_factory=list)
    valid_kz: bool = False
    box: tuple | None = None
    requires_review: bool = True
    parse_status: str = "unsupported_format"
    corrections: int = 0
    normalized_candidate: str | None = None

class PlateRecognizer:
    def __init__(self,
                 detector_model: str = STOCK_PLATE_MODEL,
                 ocr_model: str = DEFAULT_OCR_MODEL):
        self._alpr = None
        self._available = False
        paths = explicit_ocr_paths()
        use_openvino_gpu = configured_plate_backend() == OPENVINO_PLATE_BACKEND
        plate_detector = None
        stock_plate_path = None
        if use_openvino_gpu:
            root = model_directory().resolve()
            plate_detector = OpenVINOPlateDetector(root)
            if paths is None:
                if ocr_model != DEFAULT_OCR_MODEL:
                    raise ValueError("OpenVINO GPU mode requires local OCR files for a custom OCR model")
                paths = _readable_ocr_paths(root / CCT_MODEL.relative, root / CCT_CONFIG.relative)
        elif production_mode():
            stock_plate_path, paths = local_plate_files(detector_model, ocr_model, paths)
        self._identity = {
            "source": "explicit_local" if paths else "model_hub",
            "ocr_model": paths[0].name if paths else ocr_model,
            "plate_detector": OPENVINO_PLATE_BACKEND if use_openvino_gpu else detector_model,
        }
        if use_openvino_gpu:
            self._identity.update(plate_detector_sha256=RTDETR_SHA256, plate_detector_device="GPU")
        if stock_plate_path:
            self._identity["plate_detector_sha256"] = YOLOV9.digest
        if paths:
            self._identity.update(ocr_model_sha256=_sha256(paths[0]),
                                  ocr_config_sha256=_sha256(paths[1]))
        try:
            import onnxruntime as ort
            ort.disable_telemetry_events()
            from fast_alpr import ALPR
            if not stock_plate_path and not use_openvino_gpu:
                configure_model_cache()
            sessions = ort.SessionOptions()
            # Each camera has its own worker and two ONNX models. Avoid a
            # host-wide thread pool for every model when workers share a CPU.
            sessions.intra_op_num_threads = 2
            sessions.inter_op_num_threads = 1
            sessions.add_session_config_entry("session.intra_op.allow_spinning", "0")
            options = {"detector_model": detector_model, "ocr_model": ocr_model,
                       "detector_sess_options": sessions, "ocr_sess_options": sessions}
            if stock_plate_path:
                from open_image_models import create_detector

                # Same threshold and label as the previously selected FastALPR default.
                plate_detector = create_detector(stock_plate_path, backend="yolo_v9",
                                                 class_labels=("License Plate",), conf_thresh=0.4,
                                                 providers=["CPUExecutionProvider"],
                                                 sess_options=sessions)
            if plate_detector is not None:
                options["detector"] = plate_detector
            if stock_plate_path or use_openvino_gpu:
                options["ocr_providers"] = ["CPUExecutionProvider"]
            if paths:
                # FastALPR 0.4.0 forwards these to LicensePlateRecognizer.
                # None explicitly disables the model-hub selection.
                options.update(ocr_model=None, ocr_model_path=str(paths[0]),
                               ocr_config_path=str(paths[1]))
            self._alpr = ALPR(**options)
            self._available = True
            self._engine = "fast-alpr"
        except Exception:
            if use_openvino_gpu:
                raise RuntimeError("RT-DETR OpenVINO GPU mode could not load the local OCR model") from None
            if stock_plate_path:
                raise RuntimeError("Could not initialize the local plate detector or OCR model") from None
            if paths:
                # A deployment explicitly selected this artifact. Falling back
                # would silently run different, unevaluated weights.
                raise RuntimeError("Explicit OCR model could not be loaded") from None
            try:
                import easyocr
                self._reader = easyocr.Reader(["en"], gpu=False,
                    model_storage_directory=str(Path(os.environ.get("ULYTAU_MODELS", "models")) / "easyocr"))
                self._available = True
                self._engine = "easyocr"
            except Exception as e:
                self._engine = "none"
                self._err = str(e)

    @property
    def available(self) -> bool:
        return self._available

    @property
    def model_identity(self) -> dict:
        """Safe provenance for local reports: filenames and hashes, no paths."""
        identity = {**self._identity, "engine": self._engine}
        if self._engine != "fast-alpr":
            identity.update(source="fallback" if self._engine == "easyocr" else "unavailable",
                            ocr_model="easyocr-en" if self._engine == "easyocr" else None)
        return identity

    def read(self, vehicle_crop) -> PlateReading:
        if not self._available or vehicle_crop is None or getattr(vehicle_crop, "size", 0) == 0:
            return PlateReading(None, None, 0.0)
        if self._engine == "fast-alpr":
            results = self._alpr.predict(vehicle_crop)
            if not results:
                return PlateReading(None, None, 0.0)
            readings = []
            for r in results:
                ocr = getattr(r, "ocr", None)
                raw = getattr(ocr, "text", None)
                conf, char_confs = _confidence(getattr(ocr, "confidence", 0.0))
                parsed = parse_plate(raw) if raw else None
                box = getattr(getattr(r, "detection", None), "bounding_box", None)
                if box is not None:
                    if all(hasattr(box, key) for key in ("x1", "y1", "x2", "y2")):
                        box = (box.x1, box.y1, box.x2, box.y2)
                    elif isinstance(box, (tuple, list)) and len(box) == 4:
                        box = tuple(box)
                    else:
                        box = None
                readings.append(PlateReading(
                    # The temporal voter must never turn an OCR substitution
                    # into an apparently exact vehicle identity. Preserve raw
                    # review candidates; expose the suggestion separately.
                    text=parsed.normalized if parsed and parsed.is_exact else raw, raw_text=raw,
                    conf=conf, char_confs=char_confs,
                    valid_kz=bool(parsed and parsed.is_exact), box=box,
                    requires_review=not bool(parsed and parsed.is_exact),
                    parse_status=parsed.parse_status if parsed else "unsupported_format",
                    corrections=parsed.corrections if parsed else 0,
                    normalized_candidate=parsed.normalized if parsed else None,
                ))
            return max(readings, key=lambda item: (item.valid_kz, item.conf))
        res = self._reader.readtext(vehicle_crop, allowlist=KZ_ALLOWED_LETTERS + "0123456789")
        if not res:
            return PlateReading(None, None, 0.0)
        res.sort(key=lambda x: x[2], reverse=True)
        raw = res[0][1]
        conf, _ = _confidence(res[0][2])
        parsed = parse_plate(raw)
        return PlateReading(parsed.normalized if parsed.is_exact else raw, raw, conf,
                            valid_kz=parsed.is_exact, requires_review=parsed.requires_review,
                            parse_status=parsed.parse_status, corrections=parsed.corrections,
                            normalized_candidate=parsed.normalized)


def _confidence(value) -> tuple[float, list[float]]:
    """FastALPR permits scalar or per-character confidence; invalid values fail low."""
    try:
        sequence = isinstance(value, (tuple, list)) or hasattr(value, "tolist")
        values = [float(item) for item in value] if sequence else [float(value)]
        if not values or any(not math.isfinite(item) or not 0 <= item <= 1 for item in values):
            return 0.0, []
        return mean(values), values if sequence else []
    except (TypeError, ValueError, OverflowError):
        return 0.0, []


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def explicit_ocr_paths() -> tuple[Path, Path] | None:
    """Validate paired local artifact selection before initializing any model."""
    model = os.environ.get("ULYTAU_OCR_MODEL_PATH", "").strip()
    config = os.environ.get("ULYTAU_OCR_CONFIG_PATH", "").strip()
    if not model and not config:
        return None
    if not model or not config:
        raise ValueError("Set both ULYTAU_OCR_MODEL_PATH and ULYTAU_OCR_CONFIG_PATH")
    return _readable_ocr_paths(Path(model).expanduser().resolve(), Path(config).expanduser().resolve())


def local_plate_files(detector_model: str, ocr_model: str,
                      ocr_paths: tuple[Path, Path] | None) -> tuple[Path, tuple[Path, Path]]:
    if detector_model != STOCK_PLATE_MODEL:
        raise ValueError("Production requires the pinned YOLOv9 plate detector")
    root = model_directory()
    detector = local_model_file(root, YOLOV9)
    if ocr_paths is None:
        if ocr_model != DEFAULT_OCR_MODEL:
            raise ValueError("Production requires explicit local files for a custom OCR model")
        ocr_paths = (local_model_file(root, CCT_MODEL), local_model_file(root, CCT_CONFIG))
    return detector, ocr_paths


def _readable_ocr_paths(model: Path, config: Path) -> tuple[Path, Path]:
    paths = (model, config)
    try:
        for path in paths:
            if not path.is_file() or path.stat().st_size == 0:
                raise OSError("not a nonempty file")
            with path.open("rb") as stream:
                stream.read(1)
    except (OSError, ValueError):
        raise ValueError("Explicit OCR model and config must be readable nonempty local files") from None
    return paths


def configure_model_cache() -> Path:
    """Pin all FastALPR weight caches to the configured persistent model volume.

    Verified against fast-plate-ocr 1.1.0 and open-image-models 0.6.0: their
    download functions resolve these module constants at call time. Keep the
    dependency pins and real-model smoke when updating either library.
    """
    from fast_plate_ocr.inference import hub as ocr_hub
    from open_image_models.detection.core import hub as detection_hub
    root = model_directory().resolve()
    for module, directory in ((ocr_hub, "fast-plate-ocr"), (detection_hub, "open-image-models")):
        target = root / directory
        target.mkdir(parents=True, exist_ok=True)
        module.MODEL_CACHE_DIR = target
    return root
