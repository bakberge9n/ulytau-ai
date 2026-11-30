"""Real CPU inference smoke; never a recognition-accuracy benchmark.

Model downloads are permitted, but no image is uploaded. The default input is
synthetic blank data; --image accepts an explicitly chosen local image only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("ultralytics-opencv-headless", "ultralytics", "torch", "torchvision",
            "fast-alpr", "fast-plate-ocr", "open-image-models", "onnxruntime",
            "opencv-python-headless", "opencv-python", "numpy", "Pillow")
PLATE_MODEL = "yolo-v9-t-384-license-plate-end2end"
OCR_MODEL = "cct-xs-v2-global-model"


def digest(path):
    sha = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            sha.update(chunk)
    return sha.hexdigest()


def package_versions():
    versions = {}
    for name in PACKAGES:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def _write_report(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as file:
        json.dump(report, file, ensure_ascii=False, indent=2, allow_nan=False)
        temporary = Path(file.name)
    os.replace(temporary, path)


def _model_files(model, *, fallback=None):
    """Inspect only known model/session attributes; never scan unrelated files."""
    files, seen = set(), set()
    names = ("model_path", "onnx_model_path", "_model_path", "ckpt_path", "session",
             "_session", "model", "_model", "ocr_model", "detector")
    def visit(value, depth):
        if depth > 5 or id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, (str, os.PathLike)):
            path = Path(value)
            if path.suffix.lower() in {".pt", ".onnx"} and path.is_file():
                files.add(path.resolve())
            return
        for name in names:
            child = getattr(value, name, None)
            if child is not None:
                visit(child, depth + 1)
    visit(model, 0)
    if fallback is not None and Path(fallback).is_file():
        files.add(Path(fallback).resolve())
    return [{"file_name": path.name, "size_bytes": path.stat().st_size, "sha256": digest(path)}
            for path in sorted(files)]


def _input_frame(image_path):
    import numpy as np
    if image_path is None:
        return np.zeros((640, 640, 3), dtype=np.uint8), {"kind": "synthetic_blank", "size": [640, 640]}
    # Deliberately reject URL sources: third-party streams/images are not fetched.
    if "://" in str(image_path):
        raise ValueError("--image requires a local file")
    path = Path(image_path).resolve(strict=True)
    if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("Image must be a regular file no larger than 20 MiB")
    from PIL import Image
    with Image.open(path) as image:
        if image.width * image.height > 24_000_000:
            raise ValueError("Image is larger than 24 megapixels")
        original = [image.width, image.height]
        image = image.convert("RGB")
        image.thumbnail((1920, 1920))
        frame = np.asarray(image)[:, :, ::-1].copy()
    return frame, {"kind": "user_selected_local_image", "input_sha256": digest(path),
                   "original_size": original, "inference_size": [frame.shape[1], frame.shape[0]],
                   "image_uploaded": False, "plate_text_logged": False}


def run_check(image_path=None, weights=None):
    sys.path.insert(0, str(ROOT))
    model_dir = Path(os.environ.get("ULYTAU_MODELS", ROOT / "models")).resolve()
    model_dir.mkdir(parents=True, exist_ok=True)
    weights = Path(weights).resolve() if weights else model_dir / "yolo11n.pt"
    os.environ.setdefault("YOLO_CONFIG_DIR", str(model_dir / "ultralytics-settings"))
    # Official ORT process-lifetime opt-out: API-only suppression is too late
    # to prevent the native runtime initialization event in recent builds.
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    os.environ["YOLO_AUTOINSTALL"] = "false"
    os.environ["YOLO_VERBOSE"] = "false"
    report = {
        "schema": 1, "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed", "purpose": "real_model_compatibility_smoke",
        "accuracy_measured": False, "customer_deployment_verified": False,
        "python": platform.python_version(), "platform": platform.platform(),
        "versions": package_versions(), "models": {"vehicle": weights.name,
            "plate_detector": PLATE_MODEL, "ocr": OCR_MODEL},
        "stages": {}, "limitations": [
            "Blank-frame inference proves model execution and adapter compatibility only.",
            "No detection/OCR accuracy, RTSP, training, throughput SLA or notifications are validated.",
            "A selected local image has no ground-truth score in this script."]}
    started = time.perf_counter()
    try:
        frame, info = _input_frame(image_path)
        report["input"] = info
        import torch
        import onnxruntime as ort
        ort.disable_telemetry_events()
        from ultralytics import settings
        settings.update({"sync": False})
        torch.set_num_threads(2)
        report["runtime"] = {"torch_cuda_build": torch.version.cuda,
                             "onnx_available_providers": ort.get_available_providers(),
                             "execution_device": "cpu"}
        from backend.app.pipeline.detector import VehicleDetector
        from backend.app.pipeline.alpr import PlateRecognizer, _confidence, configure_model_cache, explicit_ocr_paths
        from fast_alpr import ALPR
        import numpy as np

        current = time.perf_counter()
        vehicle = VehicleDetector(weights=str(weights), device="cpu")
        if not vehicle.available:
            raise RuntimeError("Vehicle detector failed initialization")
        report["stages"]["vehicle_load"] = {"seconds": round(time.perf_counter() - current, 4), "ok": True}
        current = time.perf_counter()
        detections = vehicle.detect(frame)
        report["stages"]["vehicle_inference"] = {"seconds": round(time.perf_counter() - current, 4),
                                                    "ok": True, "detections": len(detections)}
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        configure_model_cache()
        custom_paths = explicit_ocr_paths()
        ocr_options = {"ocr_model": OCR_MODEL}
        if custom_paths:
            ocr_options.update(ocr_model=None, ocr_model_path=str(custom_paths[0]),
                               ocr_config_path=str(custom_paths[1]))
            report["models"]["ocr"] = custom_paths[0].name
            report["models"]["ocr_source"] = "explicit_local"
            report["models"]["ocr_config_sha256"] = hashlib.sha256(custom_paths[1].read_bytes()).hexdigest()
        current = time.perf_counter()
        alpr = ALPR(detector_model=PLATE_MODEL, **ocr_options, ocr_device="cpu",
                    detector_providers=["CPUExecutionProvider"], ocr_providers=["CPUExecutionProvider"],
                    detector_sess_options=options, ocr_sess_options=options)
        report["stages"]["alpr_load"] = {"seconds": round(time.perf_counter() - current, 4), "ok": True}
        current = time.perf_counter()
        results = alpr.predict(frame)
        if not isinstance(results, list):
            raise TypeError("Unexpected ALPR result contract")
        report["stages"]["alpr_inference"] = {"seconds": round(time.perf_counter() - current, 4),
                                                 "ok": True, "plates_detected": len(results)}
        # No detected plates on blank input means ALPR.predict has not executed
        # OCR. Invoke the REAL OCR network directly on a synthetic plate crop.
        current = time.perf_counter()
        ocr = alpr.ocr.predict(np.full((64, 256, 3), 127, dtype=np.uint8))
        if ocr is None or not isinstance(ocr.text, str):
            raise TypeError("OCR did not return its documented result type")
        score, chars = _confidence(ocr.confidence)
        report["stages"]["direct_ocr_inference"] = {
            "seconds": round(time.perf_counter() - current, 4), "ok": True,
            "input": "synthetic_blank_crop", "returned_characters": len(ocr.text),
            "confidence": score, "confidence_values": len(chars), "text_logged": False}
        # Exercise this project's adapter using the actual already-loaded
        # FastALPR instance; no fake model and no EasyOCR fallback can pass.
        adapter = PlateRecognizer.__new__(PlateRecognizer)
        adapter._alpr, adapter._available, adapter._engine = alpr, True, "fast-alpr"
        current = time.perf_counter()
        reading = adapter.read(frame)
        report["stages"]["project_adapter"] = {"seconds": round(time.perf_counter() - current, 4),
                                                  "ok": True, "has_text": bool(reading.text),
                                                  "valid_kz": reading.valid_kz}
        report["weights"] = {
            "vehicle": _model_files(vehicle._model, fallback=weights),
            "plate_detector": _model_files(alpr.detector),
            "ocr": _model_files(alpr.ocr)}
        if any(not values for values in report["weights"].values()):
            raise RuntimeError("Could not record a local weight hash for every required model")
        report["status"] = "passed"
    except Exception as exc:
        # Paths, RTSP credentials and recognized text must not leak via arbitrary
        # library exception messages. Stage progression identifies the failure.
        report["error"] = {"type": type(exc).__name__, "message": "Required real-model stage did not complete"}
    report["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", help="Optional approved local image; never a URL or video stream")
    parser.add_argument("--weights", help="Local YOLO11 weight destination/path")
    parser.add_argument("--report", type=Path, default=ROOT / "data" / "cv-runtime-check.json")
    parser.add_argument("--timeout-seconds", type=int, default=600)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 10 <= args.timeout_seconds <= 1800:
        parser.error("--timeout-seconds must be between 10 and 1800")
    if args.child:
        report = run_check(args.image, args.weights)
        _write_report(args.report, report)
        return 0 if report["status"] == "passed" else 1
    args.report = args.report.resolve()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    # Avoid reading a successful report left by an earlier failed attempt.
    _write_report(args.report, {"status": "running", "accuracy_measured": False})
    command = [sys.executable, str(Path(__file__).resolve()), "--child", "--report", str(args.report)]
    if args.image:
        command += ["--image", args.image]
    if args.weights:
        command += ["--weights", args.weights]
    log_path = args.report.with_suffix(".log")
    try:
        with log_path.open("w", encoding="utf-8") as log:
            completed = subprocess.run(command, cwd=ROOT, stdout=log, stderr=log,
                                       timeout=args.timeout_seconds, check=False)
        report = json.loads(args.report.read_text(encoding="utf-8"))
        if report.get("status") == "running":
            report.update(status="failed", error={"type": "ChildProcessFailed"})
            _write_report(args.report, report)
        status = report.get("status", "failed")
        result = 0 if completed.returncode == 0 and status == "passed" else 1
    except subprocess.TimeoutExpired:
        _write_report(args.report, {"status": "failed", "error": {"type": "TimeoutExpired"},
                                   "accuracy_measured": False, "customer_deployment_verified": False})
        status, result = "failed", 1
    print(f"CV runtime compatibility: {status}. Accuracy was NOT measured.")
    if result:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        print("Completed stages:", ", ".join(report.get("stages", {})) or "none")
        print("Failure category:", report.get("error", {}).get("type", "unknown"))
    print(f"Report: {args.report}")
    print(f"Local model initialization log: {log_path}")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
