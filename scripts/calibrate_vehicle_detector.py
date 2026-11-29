#!/usr/bin/env python3
"""Bounded vehicle-detector calibration, followed by a separate fixed holdout run.

No training or OCR is performed. TrafficLights is explicitly calibration data.
WinterDrive and HighwayDrive may only be evaluated after selection.json exists.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.evaluate_video_detectors import aggregate, match, sha256

GRID = [(size, confidence) for size in (640, 960, 1280) for confidence in (0.25, 0.35)]
EXTENDED_GRID = GRID + [(size, confidence) for size in (960, 1280) for confidence in (0.45, 0.55)]
STRIDE = 30


def setup(models: Path, threads=2):
    os.environ["ULYTAU_MODELS"] = str(models)
    os.environ["YOLO_CONFIG_DIR"] = str(models / "ultralytics-settings")
    os.environ["YOLO_AUTOINSTALL"] = "false"
    os.environ["OMP_NUM_THREADS"] = str(threads)
    import cv2
    import torch
    from backend.app.pipeline.detector import VehicleDetector
    torch.set_num_threads(threads)
    cv2.setNumThreads(1)
    detector = VehicleDetector(weights=str(models / "yolo11n.pt"), device="cpu")
    if not detector.available:
        raise RuntimeError("Local vehicle model failed initialization")
    return detector


def load_frames(dataset: Path, clip: str):
    import cv2
    metadata = json.loads((dataset / "manifest.json").read_text())
    for item in metadata["files"]:
        if item["path"].startswith(clip + "/"):
            file = (dataset / item["path"]).resolve()
            if not file.is_relative_to(dataset.resolve()) or sha256(file) != item["sha256"]:
                raise ValueError("Source file hash mismatch")
    annotation = json.loads((dataset / clip / (clip + "_annotations.json")).read_text())
    capture = cv2.VideoCapture(str(dataset / clip / (clip + ".mp4")))
    if not capture.isOpened() or int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) != 600:
        raise ValueError("Expected a 600-frame video")
    if abs(capture.get(cv2.CAP_PROP_FPS) - 60) > 0.01:
        raise ValueError("Expected 60fps video")
    result = []
    index = 0
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        index += 1
        if (index-1) % STRIDE:
            continue
        height, width = frame.shape[:2]
        if (width, height) != (3840, 2160):
            raise ValueError("Expected original 4K frame dimensions")
        truth = [{"class": "vehicle", "original_class": item["class_name"],
                  "track_id": item["track_id"],
                  "box": [item["x_min"]*width, item["y_min"]*height,
                          item["x_max"]*width, item["y_max"]*height]}
                 for item in annotation[str(index)]
                 if item["class_name"] in {"car", "truck", "bus", "motorcycle"}]
        result.append((index, frame, truth))
    capture.release()
    if index != 600:
        raise ValueError("Premature video decode termination")
    return result


def evaluate(detector, frames, size, confidence):
    from backend.app.pipeline.detector import VEHICLE_CLASSES
    def predict(frame):
        results = detector._model.predict(frame, conf=confidence, imgsz=size,
                                          verbose=False, classes=list(VEHICLE_CLASSES))
        predictions = []
        for result in results:
            for box in result.boxes:
                predictions.append({"class": "vehicle", "original_class": VEHICLE_CLASSES[int(box.cls[0])],
                                    "confidence": float(box.conf[0]),
                                    "box": [float(value) for value in box.xyxy[0]]})
        return predictions
    predict(frames[0][1])  # One warmup per setting; excluded from latency summary.
    rows, durations = [], []
    for index, frame, truth in frames:
        start = time.perf_counter()
        predictions = predict(frame)
        durations.append(time.perf_counter() - start)
        rows.append({"frame": index, "ground_truth": truth, "predictions": predictions,
                     "result": match(predictions, truth)})
    scores = aggregate([row["result"] for row in rows], complete_annotations=True)
    return {"imgsz": size, "confidence": confidence, "frames": len(rows), "scores": scores,
            "inference_seconds": {"median": statistics.median(durations),
                                  "p95_nearest_rank": sorted(durations)[max(0, int(len(durations)*0.95+0.999)-1)],
                                  "under_concurrent_cpu_load": True,
                                  "scope": "model preprocessing+inference+postprocessing only; excludes video decode and ALPR"}}, rows


def calibrate(dataset, models, output, *, extended=False):
    if output.exists():
        raise ValueError("Choose a new experiment output directory")
    output.mkdir(parents=True)
    grid = EXTENDED_GRID if extended else GRID
    protocol = {"purpose": "calibration_not_heldout_evaluation", "clip": "TrafficLights",
                "grid": grid, "frame_stride": STRIDE, "threads": 2,
                "extension_note": "Higher-confidence extension motivated by calibration-only results; no holdout predictions inspected." if extended else None,
                "selection_rule": "precision>=0.90 and median_model_time<=0.5s; maximize recall; ties smallerimgsz then higherconfidence; ifnone retain640/0.35",
                "median_time_caveat": "Provisional2fps model-only budget under concurrent CPU training. Not an end-to-end throughput guarantee.",
                "metric": "class-agnostic eligible vehicles, confidence-greedy one-to-one matching atIoU>=0.5",
                "dataset_manifest_sha256": sha256(dataset / "manifest.json"),
                "weight_sha256": sha256(models / "yolo11n.pt"),
                "started_at": datetime.now(timezone.utc).isoformat(),
                "no_training": True, "holdout_not_used_for_selection": True}
    (output / "protocol.json").write_text(json.dumps(protocol, indent=2))
    detector = setup(models)
    frames = load_frames(dataset, "TrafficLights")
    reports = []
    for size, confidence in grid:
        report, rows = evaluate(detector, frames, size, confidence)
        reports.append(report)
        (output / f"predictions_{size}_{confidence}.json").write_text(json.dumps(rows))
        print(json.dumps(report), flush=True)
    eligible = [row for row in reports if row["scores"]["precision_at_iou_0_5"] >= 0.9
                and row["inference_seconds"]["median"] <= 0.5]
    chosen = max(eligible, key=lambda row: (row["scores"]["recall_at_iou_0_5"], -row["imgsz"], row["confidence"])) if eligible else None
    selection = {"selected_at": datetime.now(timezone.utc).isoformat(),
                 "selected": {"imgsz": chosen["imgsz"], "confidence": chosen["confidence"]} if chosen else {"imgsz": 640, "confidence": 0.35},
                 "qualifying_candidate_found": chosen is not None, "protocol": protocol, "calibration_results": reports}
    (output / "selection.json").write_text(json.dumps(selection, indent=2))
    print(json.dumps({"selection": selection["selected"], "qualifying": bool(chosen)}), flush=True)


def holdout(dataset, models, selection_file, output):
    selection = json.loads(selection_file.read_text())
    selected = selection["selected"]
    if (selected["imgsz"], selected["confidence"]) not in EXTENDED_GRID:
        raise ValueError("Selection is outside the predeclared grid")
    if sha256(models / "yolo11n.pt") != selection["protocol"]["weight_sha256"]:
        raise ValueError("Model weights changed after calibration")
    if output.exists():
        raise ValueError("Choose a new experiment output directory")
    output.mkdir(parents=True)
    protocol = {"purpose": "independent_scene_holdout_after_fixed_calibration",
                "selection_sha256": sha256(selection_file), "clips": ["WinterDrive", "HighwayDrive"],
                "selected": selected, "baseline": {"imgsz": 640, "confidence": 0.35},
                "frame_stride": STRIDE, "threads": 2, "no_training_or_parameter_selection": True,
                "dataset_manifest_sha256": sha256(dataset / "manifest.json"),
                "started_at": datetime.now(timezone.utc).isoformat(),
                "caveat": "Two short correlated foreign sequences. Original pretrained-data overlap unknown. CPU timings under concurrent load."}
    (output / "protocol.json").write_text(json.dumps(protocol, indent=2))
    detector = setup(models)
    report = {"protocol": protocol, "clips": {}}
    for clip in protocol["clips"]:
        frames = load_frames(dataset, clip)
        results = {}
        for mode, parameters in [("baseline", protocol["baseline"]), ("selected", selected)]:
            metrics, rows = evaluate(detector, frames, parameters["imgsz"], parameters["confidence"])
            results[mode] = metrics
            (output / f"{clip}_{mode}_predictions.json").write_text(json.dumps(rows))
            print(json.dumps({"clip": clip, "mode": mode, "result": metrics}), flush=True)
        report["clips"][clip] = results
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    (output / "report.json").write_text(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["calibrate", "holdout"])
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--extended", action="store_true", help="Calibration only: also compare960/1280 atconfidence0.45/0.55 before opening holdout")
    args = parser.parse_args()
    if args.mode == "calibrate":
        calibrate(args.dataset.resolve(), args.models.resolve(), args.output.resolve(), extended=args.extended)
    else:
        if args.selection is None:
            parser.error("holdout requires the previously locked --selection JSON")
        holdout(args.dataset.resolve(), args.models.resolve(), args.selection.resolve(), args.output.resolve())


if __name__ == "__main__":
    main()
