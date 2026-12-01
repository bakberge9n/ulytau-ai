"""Pinned model assets shared by provisioning and offline production CV."""
from dataclasses import dataclass
from hashlib import file_digest
import os
from pathlib import Path


@dataclass(frozen=True)
class Asset:
    relative: str
    url: str
    api_url: str | None
    size: int
    digest: str


STOCK_PLATE_MODEL = "yolo-v9-t-384-license-plate-end2end"
DEFAULT_OCR_MODEL = "cct-xs-v2-global-model"

VEHICLE = Asset("yolo11n.pt", "https://github.com/ultralytics/assets/releases/download/v8.4.0/yolo11n.pt",
                "https://api.github.com/repos/ultralytics/assets/releases/assets/340060970",
                5613764, "0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1")
YOLOV9 = Asset(f"open-image-models/{STOCK_PLATE_MODEL}/yolo-v9-t-384-license-plates-end2end.onnx",
               "https://github.com/ankandrew/open-image-models/releases/download/assets/yolo-v9-t-384-license-plates-end2end.onnx",
               "https://api.github.com/repos/ankandrew/open-image-models/releases/assets/195700452",
               7771218, "888397b96d761c89db40bc9c305838e8652660f5e282c2cadebbe8d2951a77a8")
CCT_MODEL = Asset(f"fast-plate-ocr/{DEFAULT_OCR_MODEL}/cct_xs_v2_global.onnx",
                  "https://github.com/ankandrew/fast-plate-ocr/releases/download/arg-plates/cct_xs_v2_global.onnx",
                  "https://api.github.com/repos/ankandrew/fast-plate-ocr/releases/assets/373528935",
                  3344292, "8031afb5fdc6b4d80462c9d542f1284ebd2cfddf5dbacd62609848d7e2855f44")
CCT_CONFIG = Asset(f"fast-plate-ocr/{DEFAULT_OCR_MODEL}/cct_xs_v2_global_plate_config.yaml",
                   "https://github.com/ankandrew/fast-plate-ocr/releases/download/arg-plates/cct_xs_v2_global_plate_config.yaml",
                   "https://api.github.com/repos/ankandrew/fast-plate-ocr/releases/assets/373528911",
                   1725, "0335c74a305173bb6f393efed0fde03cadeaa0b649ed8e19f431016d8232d0a6")


def production_mode() -> bool:
    return os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production"


def model_directory() -> Path:
    return Path(os.environ.get("ULYTAU_MODELS", "models"))


def verify(path: Path, asset: Asset) -> None:
    if path.is_file() and not path.is_symlink() and path.stat().st_size == asset.size:
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() == asset.digest:
                return
    raise ValueError(f"{asset.relative}: expected SHA-256 {asset.digest}; choose a clean model directory")


def local_model_file(root: Path, asset: Asset) -> Path:
    message = f"Missing or invalid local model {asset.relative}. Run scripts/prepare_cv_models.py before starting CV."
    try:
        root = root.resolve()
        path = root / asset.relative
        if not path.parent.resolve().is_relative_to(root):
            raise ValueError(message)
        verify(path, asset)
    except (ValueError, OSError, RuntimeError):
        raise ValueError(message) from None
    return path
