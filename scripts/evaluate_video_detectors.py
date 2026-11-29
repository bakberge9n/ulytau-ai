#!/usr/bin/env python3
"""Evaluate real local detector weights on approved UVG-VCM video annotations.

Evaluation only: no training, remote streams, notification channels, or uploads.
The sample protocol is fixed before inference. It does not measure parking-event
accuracy or an installation's real-time capacity.
"""
from __future__ import annotations

import argparse
import collections
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import sys

ROOT = Path(__file__).resolve().parents[1]
CLIPS = {"TrafficLights": 600, "CarPark": 600, "ParkingGarage": 1140}
VEHICLE_CLASSES = {"car", "truck", "bus", "motorcycle"}
PLATE_MODEL = "yolo-v9-t-384-license-plate-end2end"


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def iou(first, second) -> float:
    x1, y1 = max(first[0], second[0]), max(first[1], second[1])
    x2, y2 = min(first[2], second[2]), min(first[3], second[3])
    intersection = max(0.0, x2-x1) * max(0.0, y2-y1)
    first_area = max(0.0, first[2]-first[0]) * max(0.0, first[3]-first[1])
    second_area = max(0.0, second[2]-second[0]) * max(0.0, second[3]-second[1])
    union = first_area + second_area - intersection
    return intersection / union if union else 0.0


def match(predictions, ground_truth, threshold=0.5):
    """Confidence-ordered one-to-one matching, same class, IoU >= threshold."""
    used = set()
    matches = []
    for index in sorted(range(len(predictions)), key=lambda i: predictions[i]["confidence"], reverse=True):
        prediction = predictions[index]
        candidates = [(iou(prediction["box"], truth["box"]), target)
                      for target, truth in enumerate(ground_truth)
                      if target not in used and truth["class"] == prediction["class"]]
        score, target = max(candidates, default=(0.0, -1))
        if target >= 0 and score >= threshold:
            used.add(target)
            matches.append({"prediction": index, "ground_truth": target, "iou": score})
    return {"ground_truth": len(ground_truth), "predictions": len(predictions),
            "matched": len(matches), "missed": len(ground_truth)-len(matches),
            "unmatched_predictions": len(predictions)-len(matches), "matches": matches}


def aggregate(rows, *, complete_annotations):
    counts = {key: sum(row[key] for row in rows) for key in
              ("ground_truth", "predictions", "matched", "missed", "unmatched_predictions")}
    counts["recall_at_iou_0_5"] = counts["matched"] / counts["ground_truth"] if counts["ground_truth"] else None
    counts["precision_at_iou_0_5"] = (
        counts["matched"] / counts["predictions"] if counts["predictions"] else 0.0
    ) if complete_annotations else None
    if not complete_annotations:
        counts["precision_omitted_reason"] = "LPR clips annotate selected vehicles; unmatched background detections are not automatically false positives."
    return counts


def eligible_vehicle_diagnostic(rows):
    """Additional diagnostic because the parking engine accepts all vehicle types.

    Retain the class-aware score as well; this does not silently redefine the
    original benchmark or change detector outputs.
    """
    values = []
    for row in rows:
        if row["clip"] != "TrafficLights":
            continue
        predictions = [{**item, "class": "eligible_vehicle"} for item in row["vehicle_predictions"]]
        truth = [{**item, "class": "eligible_vehicle"} for item in row["ground_truth"]]
        values.append(match(predictions, truth))
    return aggregate(values, complete_annotations=True)


def plate_predictions(detector, frame, origin=(0, 0)):
    values = []
    for result in detector.predict(frame):
        box = result.bounding_box
        values.append({"class": "plate", "confidence": float(result.confidence),
                       "box": [float(box.x1 + origin[0]), float(box.y1 + origin[1]),
                               float(box.x2 + origin[0]), float(box.y2 + origin[1])]})
    return values


def run(dataset: Path, models: Path, output: Path, stride: int = 30, threads: int = 2):
    dataset, models, output = dataset.resolve(), models.resolve(), output.resolve()
    if output.exists():
        raise ValueError("Choose a new output directory; completed experiments are immutable")
    files = {"vehicle": models / "yolo11n.pt",
             "plate": models / "open-image-models" / PLATE_MODEL / "yolo-v9-t-384-license-plates-end2end.onnx"}
    if any(not path.is_file() for path in files.values()):
        raise ValueError("Download and verify the local model weights before evaluation")
    manifest = json.loads((dataset / "manifest.json").read_text())
    for entry in manifest["files"]:
        path = (dataset / entry["path"]).resolve()
        if not path.is_relative_to(dataset) or sha256(path) != entry["sha256"]:
            raise ValueError("Dataset file SHA256 mismatch")
    output.mkdir(parents=True)
    os.environ["ULYTAU_MODELS"] = str(models)
    os.environ["YOLO_CONFIG_DIR"] = str(models / "ultralytics-settings")
    os.environ["YOLO_AUTOINSTALL"] = "false"
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    os.environ["OMP_NUM_THREADS"] = str(threads)
    sys.path.insert(0, str(ROOT))
    import cv2
    import torch
    import onnxruntime as ort
    from backend.app.pipeline.alpr import configure_model_cache
    from backend.app.pipeline.detector import VehicleDetector
    from fast_alpr.default_detector import DefaultDetector
    torch.set_num_threads(threads)
    cv2.setNumThreads(1)
    ort.disable_telemetry_events()
    configure_model_cache()
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    vehicle = VehicleDetector(weights=str(files["vehicle"]), conf=0.35, device="cpu")
    if not vehicle.available:
        raise RuntimeError("Vehicle model initialization failed")
    plate = DefaultDetector(model_name=PLATE_MODEL, conf_thresh=0.4,
                            providers=["CPUExecutionProvider"], sess_options=options)
    protocol = {
        "purpose": "foreign_video_detection_evaluation", "dataset": "UVG-VCM author compressed MP4 previews",
        "dataset_manifest_sha256": sha256(dataset / "manifest.json"),
        "started_at": datetime.now(timezone.utc).isoformat(), "device": "cpu", "threads": threads,
        "frame_selection": f"1, 1+{stride}, ... in each complete clip, original 60fps; no resampling or loops",
        "frame_stride": stride, "vehicle_confidence": 0.35, "plate_confidence": 0.4,
        "matching": "confidence ordered, one-to-one, same semantic class, IoU>=0.5",
        "input_size": "original3840x2160; each model uses its default internal resize (vehicle640, plate384)",
        "plate_modes": ["full_frame", "detected_vehicle_crops"],
        "cascade": "project VehicleDetector then integer/clamped vehicle crop then actual FastALPR plate detector; no OCR/gating/tracking/business events",
        "python": platform.python_version(),
        "packages": {name: importlib.metadata.version(name) for name in ["torch", "fast-alpr", "open-image-models", "onnxruntime", "opencv-python-headless"]},
        "weights": {key: {"name": path.name, "sha256": sha256(path)} for key, path in files.items()},
        "limitations": [
            "Three short correlated foreign sequences; frames are not independent population samples.",
            "LPR videos share four vehicle identities; all used only for evaluation.",
            "Annotation completeness for background plates is unknown; plate precision omitted.",
            "No OCR accuracy, Kazakhstan-format accuracy, parking-event accuracy, RTSP, or notification delivery metric.",
            "Concurrent CPU work can affect duration; no throughput or latency SLA is measured.",
            "No proof that public clips were absent from pretrained weights' training corpus.",
        ],
    }
    (output / "protocol.json").write_text(json.dumps(protocol, indent=2))
    summary, all_rows = {}, []
    for clip, expected_count in CLIPS.items():
        annotation_name = clip + ("_annotations.json" if clip == "TrafficLights" else "_lpr_annotations.json")
        annotation = json.loads((dataset / clip / annotation_name).read_text())
        capture = cv2.VideoCapture(str(dataset / clip / (clip + ".mp4")))
        if not capture.isOpened() or int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) != expected_count:
            raise ValueError("Unexpected video frame count")
        fps = capture.get(cv2.CAP_PROP_FPS)
        if abs(fps - 60.0) > 0.01:
            raise ValueError("Unexpected video frame rate")
        rows, frame_index = [], 0
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            frame_index += 1
            if (frame_index-1) % stride:
                continue
            height, width = frame.shape[:2]
            if (width, height) != (3840, 2160):
                raise ValueError("Unexpected decoded frame resolution")
            truth = []
            for item in annotation[str(frame_index)]:
                category = item.get("class_name", "plate")
                if clip == "TrafficLights" and category not in VEHICLE_CLASSES:
                    continue
                truth.append({"class": category, "track_id": item["track_id"],
                              "box": [item["x_min"]*width, item["y_min"]*height,
                                      item["x_max"]*width, item["y_max"]*height],
                              "visible_characters": len(item["plate"]) if "plate" in item else None})
            vehicles = [{"class": result.cls, "confidence": result.conf,
                         "box": list(result.xyxy)} for result in vehicle.detect(frame)]
            row = {"clip": clip, "frame": frame_index, "time_seconds": (frame_index-1)/fps,
                   "ground_truth": truth}
            if clip == "TrafficLights":
                row["vehicle_predictions"] = vehicles
                row["vehicle"] = match(vehicles, truth)
            else:
                full = plate_predictions(plate, frame)
                cascade = []
                for candidate in vehicles:
                    x1, y1, x2, y2 = map(int, candidate["box"])
                    x1, y1, x2, y2 = max(0, x1), max(0, y1), min(width, x2), min(height, y2)
                    crop = frame[y1:y2, x1:x2]
                    if crop.size:
                        cascade.extend(plate_predictions(plate, crop, (x1, y1)))
                row["full_frame_predictions"], row["cascade_predictions"] = full, cascade
                row["full_frame"], row["cascade"] = match(full, truth), match(cascade, truth)
                row["full_plate_gt"] = sum(item["visible_characters"] == 6 for item in truth)
                row["full_plate_matched_cascade"] = sum(truth[m["ground_truth"]]["visible_characters"] == 6 for m in row["cascade"]["matches"])
            rows.append(row)
            if len(rows) % 10 == 0:
                print(json.dumps({"clip": clip, "frames_evaluated": len(rows)}), flush=True)
        capture.release()
        if frame_index != expected_count:
            raise ValueError("Video decoding ended before its expected final frame")
        clip_summary = {"frames_decoded": frame_index, "frames_evaluated": len(rows), "annotation_version": annotation.get("version")}
        if clip == "TrafficLights":
            clip_summary["vehicle"] = aggregate([row["vehicle"] for row in rows], complete_annotations=True)
            by_class = {}
            for category in sorted({item["class"] for row in rows for item in row["ground_truth"]}):
                values = [match([p for p in row["vehicle_predictions"] if p["class"] == category],
                                [t for t in row["ground_truth"] if t["class"] == category]) for row in rows]
                by_class[category] = aggregate(values, complete_annotations=True)
            clip_summary["by_class"] = by_class
        else:
            for mode in ("full_frame", "cascade"):
                clip_summary[mode] = aggregate([row[mode] for row in rows], complete_annotations=False)
            clip_summary["complete_plate_ground_truth"] = sum(row["full_plate_gt"] for row in rows)
            clip_summary["complete_plate_matched_cascade"] = sum(row["full_plate_matched_cascade"] for row in rows)
        summary[clip] = clip_summary
        all_rows.extend(rows)
        (output / "summary.partial.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps({"clip_complete": clip, "result": clip_summary}), flush=True)
    (output / "predictions.jsonl").write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in all_rows))
    report = {"status": "completed", "protocol": protocol, "clips": summary,
              "finished_at": datetime.now(timezone.utc).isoformat(),
              "predictions_sha256": sha256(output / "predictions.jsonl")}
    (output / "report.json").write_text(json.dumps(report, indent=2))
    (output / "eligible_vehicle_diagnostic.json").write_text(json.dumps({
        "reason": "The application treats car/truck/bus/motorcycle as eligible vehicles; class-aware results retained in report.json.",
        "metric": eligible_vehicle_diagnostic(all_rows),
        "source_predictions_sha256": sha256(output / "predictions.jsonl"),
    }, indent=2))
    (output / "summary.partial.json").unlink()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--frame-stride", type=int, default=30)
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()
    if args.frame_stride < 1 or not 1 <= args.threads <= 4:
        parser.error("frame stride must be positive and threads1–4")
    run(args.dataset, args.models, args.output, args.frame_stride, args.threads)


if __name__ == "__main__":
    main()
