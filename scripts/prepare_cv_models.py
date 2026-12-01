"""Prepare or verify the Yellow Line Guard model cache."""
from __future__ import annotations

import argparse
from hashlib import sha256
from http.client import IncompleteRead
import os
from pathlib import Path
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.app.pipeline.model_cache import Asset, CCT_CONFIG, CCT_MODEL, VEHICLE, YOLOV9, verify
from backend.app.pipeline.openvino_plate import (
    OPENVINO_PLATE_BACKEND, PLATE_BACKENDS, RTDETR_FILE, RTDETR_SHA256, RTDETR_SIZE, STOCK_PLATE_BACKEND,
)


YOLOV9_FILE = YOLOV9.relative
RTDETR = Asset(
    RTDETR_FILE,
    "https://huggingface.co/Topurrra/rtdetr-license-plate-detection-onnx/resolve/"
    "aecb24a78e31cea03f59b83156d55dde84f20d94/plate_rtdetr.onnx",
    None, RTDETR_SIZE, RTDETR_SHA256,
)
ASSETS = (VEHICLE, YOLOV9, CCT_MODEL, CCT_CONFIG)
TEMPORARY_HTTP = {408, 500, 502, 503, 504}


def download_from_api(asset: Asset) -> bytes:
    # The public release's REST endpoint can return a fresh download redirect.
    # curl uses the platform trust store on Windows and is installed in CI.
    with TemporaryDirectory(prefix="ylg-release-") as staging:
        output = Path(staging) / "download"
        try:
            subprocess.run(["curl", "--disable", "--fail", "--silent", "--location", "--proto", "=https",
                            "--proto-redir", "=https",
                            "--max-time", "40", "--max-filesize", str(asset.size),
                            "--header", "Accept: application/octet-stream", "--header", "Cache-Control: no-cache",
                            "--output", str(output), asset.api_url], check=True, timeout=45, capture_output=True)
            with output.open("rb") as stream:
                return stream.read(asset.size + 1)
        except (OSError, subprocess.SubprocessError):
            raise ValueError(f"{asset.relative}: GitHub release and its public API could not serve the file (requires curl)") from None


def download(asset: Asset) -> bytes:
    for attempt in range(3):
        try:
            request = Request(asset.url, headers={"Cache-Control": "no-cache"})
            with urlopen(request, timeout=40) as response:
                return response.read(asset.size + 1)
        except HTTPError as error:
            status = error.code
            retry_allowed = not error.headers.get("Retry-After") and attempt < 2
            error.close()
            if status == 618 and retry_allowed and asset.api_url:
                return download_from_api(asset)
            if status not in TEMPORARY_HTTP or not retry_allowed:
                raise ValueError(f"{asset.relative}: model source returned HTTP {status}") from None
        except (URLError, TimeoutError, IncompleteRead) as error:
            if isinstance(getattr(error, "reason", None), ssl.SSLError) or attempt == 2:
                raise ValueError(f"{asset.relative}: could not download the release asset") from None
        sleep(2 ** attempt)
    raise AssertionError("download attempts exhausted")


def assets_for(plate_detector: str) -> tuple[Asset, ...]:
    if plate_detector == STOCK_PLATE_BACKEND:
        return ASSETS
    if plate_detector == OPENVINO_PLATE_BACKEND:
        return tuple(RTDETR if asset.relative == YOLOV9_FILE else asset for asset in ASSETS)
    raise ValueError("Unknown plate detector")


def prepare(directory: Path, source: Path | None, check_only: bool, *,
            plate_detector: str = STOCK_PLATE_BACKEND) -> None:
    directory = directory.resolve()
    for asset in assets_for(plate_detector):
        path = directory / asset.relative
        if not path.parent.resolve().is_relative_to(directory):
            raise ValueError(f"{asset.relative}: model cache path goes outside the target directory")
        if path.exists() or path.is_symlink() or check_only:
            verify(path, asset)
            continue
        if source is None:
            data = download(asset)
        else:
            with (source / asset.relative).open("rb") as stream:
                data = stream.read(asset.size + 1)
        if len(data) != asset.size or sha256(data).hexdigest() != asset.digest:
            raise ValueError(f"{asset.relative}: source file differs from the pinned release")
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent, prefix=".ylg-model-") as staging:
            pending = Path(staging) / path.name
            pending.write_bytes(data)
            # Publish atomically without replacing a file created by another process.
            try:
                os.link(pending, path)
            except FileExistsError:
                verify(path, asset)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(os.environ.get("ULYTAU_MODELS", "models")),
                        help="target model directory (default: ULYTAU_MODELS or ./models)")
    parser.add_argument("--plate-detector", choices=PLATE_BACKENDS, default=STOCK_PLATE_BACKEND,
                        help="plate model to provision (default: yolov9)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--from-directory", type=Path, help="copy verified assets from a local model directory")
    mode.add_argument("--check-only", action="store_true", help="verify the installed files without downloading")
    args = parser.parse_args(argv)
    try:
        prepare(args.directory, args.from_directory, args.check_only, plate_detector=args.plate_detector)
    except ValueError as error:
        parser.exit(1, f"Model cache check failed: {error}\n")
    except OSError as error:
        parser.exit(1, f"Model cache I/O failed ({type(error).__name__}). Check the model directories and filesystem.\n")
    print(f"Verified {len(assets_for(args.plate_detector))} model files for {args.plate_detector} (SHA-256).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
