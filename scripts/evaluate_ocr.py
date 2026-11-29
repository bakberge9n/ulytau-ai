#!/usr/bin/env python3
"""Evaluate real local OCR weights on an immutable licensed crop split.

Images and plate strings stay local. Reports contain aggregate metrics, hashes
and paired error counts. This is OCR-crop evaluation, not vehicle detection,
camera tracking or event accuracy. Run validation before training; compare the
locked candidate with the baseline on test only after checkpoint selection.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import version

ROOT = Path(__file__).resolve().parents[1]
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
os.environ["NO_ALBUMENTATIONS_UPDATE"] = "1"


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_split(directory, split, *, verify_images=True):
    directory = Path(directory).resolve()
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    path = directory / f"{split}.csv"
    expected = manifest["files_sha256"][path.name]
    if digest(path) != expected:
        raise ValueError("Split CSV differs from the immutable manifest")
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != manifest["split_counts"][split]:
        raise ValueError("Split count differs from manifest")
    for row in rows:
        # Do not repair, truncate or guess the author-provided target.
        if not re.fullmatch(r"[A-Z0-9]{1,10}", row["plate_text"]):
            raise ValueError("Ground truth contains unsupported text")
        image = Path(row["image_path"])
        if not image.is_absolute():
            image = directory / image
        row["image_path"] = str(image.resolve())
        if verify_images and digest(image) != row["sha256"]:
            raise ValueError("Image differs from its recorded SHA256")
    return rows, manifest


def normalized_text(text):
    """Case/visual-Cyrillic/spacing normalization; no character deletions/guesses."""
    visual = str.maketrans("АВЕКМНОРСТХУ", "ABEKMHOPCTXY")
    return re.sub(r"[\s-]", "", (text or "").upper().translate(visual))


def edit_distance(expected, actual):
    previous = list(range(len(actual) + 1))
    for index, target in enumerate(expected, 1):
        current = [index]
        for column, predicted in enumerate(actual, 1):
            current.append(min(previous[column] + 1, current[-1] + 1,
                               previous[column - 1] + (target != predicted)))
        previous = current
    return previous[-1]


def summarize(rows, predictions, confidences):
    if not (len(rows) == len(predictions) == len(confidences)) or not rows:
        raise ValueError("Predictions must match a nonempty complete split")
    sys.path.insert(0, str(ROOT))
    from backend.app.pipeline.kz_plate import parse_plate
    exact, normalized, errors, characters = [], [], 0, 0
    lengths, formats = {}, {}
    gate = Counter()
    groups = {}
    for row, prediction, confidence in zip(rows, predictions, confidences, strict=True):
        target = row["plate_text"]
        is_exact = prediction == target
        is_normalized = normalized_text(prediction) == normalized_text(target)
        exact.append(is_exact)
        normalized.append(is_normalized)
        errors += edit_distance(normalized_text(target), normalized_text(prediction))
        characters += len(normalized_text(target))
        length = lengths.setdefault(str(len(target)), {"count": 0, "exact": 0})
        length["count"] += 1
        length["exact"] += int(is_exact)
        target_gate = parse_plate(target, allow_ocr_correction=False)
        subgroup = target_gate.plate_type if target_gate.valid else "unsupported_by_current_gate"
        fmt = formats.setdefault(subgroup, {"count": 0, "exact": 0})
        fmt["count"] += 1
        fmt["exact"] += int(is_exact)
        gate["ground_truth_supported"] += int(target_gate.valid)
        parsed = parse_plate(prediction)
        gate["prediction_requires_review"] += int(parsed.requires_review)
        if parsed.valid:
            gate["prediction_valid"] += 1
            if confidence >= 0.85:
                gate["single_crop_confidence_ge_0.85_and_valid"] += 1
                gate["single_crop_confidence_ge_0.85_and_valid_wrong"] += int(
                    normalized_text(parsed.normalized) != normalized_text(target))
                if parsed.is_exact:
                    gate["single_crop_confidence_ge_0.85_and_exact_format"] += 1
                    gate["single_crop_confidence_ge_0.85_and_exact_format_wrong"] += int(
                        normalized_text(parsed.normalized) != normalized_text(target))
        groups.setdefault(row["group_id"], []).append(is_exact)
    count = len(rows)
    confidence_thresholds, confidence_bins = [], []
    for threshold in (0.85, 0.90, 0.95, 0.99):
        indexes = [i for i, score in enumerate(confidences)
                   if math.isfinite(score) and threshold <= score <= 1]
        correct = sum(exact[i] for i in indexes)
        confidence_thresholds.append({
            "threshold": threshold, "returned": len(indexes), "coverage": len(indexes) / count,
            "raw_exact_correct": correct, "raw_exact_errors": len(indexes) - correct,
            "raw_exact_accuracy_among_returned": correct / len(indexes) if indexes else None,
            "error_rate_among_returned": (len(indexes) - correct) / len(indexes) if indexes else None})
    edges = (0.0, 0.85, 0.90, 0.95, 0.99, 1.0)
    for index, (lower, upper) in enumerate(zip(edges, edges[1:])):
        indexes = [i for i, score in enumerate(confidences)
                   if math.isfinite(score) and lower <= score and (score < upper or index == 4 and score <= upper)]
        correct = sum(exact[i] for i in indexes)
        confidence_bins.append({
            "lower_inclusive": lower, "upper": upper, "upper_inclusive": index == 4,
            "samples": len(indexes), "raw_exact_correct": correct,
            "raw_exact_errors": len(indexes) - correct,
            "raw_exact_accuracy": correct / len(indexes) if indexes else None})
    report = {
        "samples": count, "groups": len(groups), "raw_exact_correct": sum(exact),
        "raw_exact_accuracy": sum(exact) / count,
        "normalized_exact_correct": sum(normalized), "normalized_exact_accuracy": sum(normalized) / count,
        "character_edit_errors": errors, "ground_truth_characters": characters,
        "character_error_rate": errors / characters,
        "empty_predictions": sum(not item for item in predictions),
        "macro_group_raw_exact_accuracy": sum(sum(v) / len(v) for v in groups.values()) / len(groups),
        "by_ground_truth_length": lengths, "by_current_format_gate": formats,
        "current_format_gate": dict(gate),
        "format_gate_note": "Diagnostic at fixed 0.85 confidence on one crop, not temporal voting/event accuracy.",
        "confidence_thresholds": confidence_thresholds, "confidence_bins": confidence_bins,
        "invalid_confidence_samples": sum(not math.isfinite(score) or not 0 <= score <= 1 for score in confidences),
        "confidence_note": "Uncalibrated mean of per-position maximum probabilities, including padding slots. Scores are not accuracy probabilities. These fixed secondary thresholds were declared before test and are not used to select checkpoints or tune on test. No format filtering in this OCR-only table.",
    }
    return report, {"exact": exact, "normalized": normalized}


def load_onnx(model, config, threads):
    import onnxruntime as ort
    from fast_plate_ocr import LicensePlateRecognizer
    ort.disable_telemetry_events()
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    return LicensePlateRecognizer(onnx_model_path=str(model), plate_config_path=str(config),
                                  providers=["CPUExecutionProvider"], sess_options=options)


def evaluate(rows, model, config, threads=2, batch_size=32):
    import numpy as np
    started = time.perf_counter()
    recognizer = load_onnx(model, config, threads)
    load_seconds = time.perf_counter() - started
    # Untimed warmup on one already permitted split sample.
    recognizer.run_one(rows[0]["image_path"])
    predictions, confidences, batch_times = [], [], []
    started = time.perf_counter()
    for index in range(0, len(rows), batch_size):
        sample = rows[index:index + batch_size]
        tick = time.perf_counter()
        output = recognizer.run([r["image_path"] for r in sample], return_confidence=True)
        batch_times.append(time.perf_counter() - tick)
        predictions.extend(item.plate for item in output)
        confidences.extend(float(np.mean(item.char_probs)) if item.char_probs is not None else 0 for item in output)
    elapsed = time.perf_counter() - started
    metrics, paired = summarize(rows, predictions, confidences)
    # Separate batch=1 warmed latency, including disk read/resize/postprocessing.
    latencies = []
    for row in rows[:min(150, len(rows))]:
        tick = time.perf_counter()
        recognizer.run_one(row["image_path"])
        latencies.append((time.perf_counter() - tick) * 1000)
    metrics.update({
        "model_sha256": digest(model), "config_sha256": digest(config),
        "model_bytes": Path(model).stat().st_size,
        "load_seconds": load_seconds, "evaluation_seconds": elapsed,
        "batch_size": batch_size, "batch_crop_throughput_per_second": len(rows) / elapsed,
        "batch_one_latency_ms": {"samples": len(latencies), "median": float(np.median(latencies)),
                                  "p95": float(np.percentile(latencies, 95))},
        "timing_scope": "CPU OCR crop only, warm model; disk read/resize/decode included; no detection/video/events.",
    })
    return metrics, paired


def validate_selection(selection, model, config, directory):
    expected = {"candidate_onnx_sha256": digest(model),
                "candidate_config_sha256": digest(config),
                "dataset_manifest_sha256": digest(Path(directory) / "manifest.json")}
    if (any(selection.get(key) != value for key, value in expected.items())
            or selection.get("selection_split") != "val" or selection.get("test_read") is not False):
        raise ValueError("Candidate, config or dataset differs from the locked validation selection")


def reserve_final_test(selection_path, model, config, baseline, baseline_config, directory, report):
    selection_path = Path(selection_path).resolve()
    run = selection_path.parent
    if Path(model).resolve().parent != run or Path(config).resolve().parent != run:
        raise ValueError("Candidate model, config and selection must reside in the same run directory")
    selection = json.loads(selection_path.read_text(encoding="utf-8"))
    validate_selection(selection, model, config, directory)
    marker = run / "final-test.lock.json"
    record = {"started_at": datetime.now(timezone.utc).isoformat(),
              "report_file": Path(report).name,
              "selection_record_sha256": digest(selection_path),
              "baseline_model_sha256": digest(baseline), "baseline_config_sha256": digest(baseline_config),
              "candidate_model_sha256": digest(model), "candidate_config_sha256": digest(config),
              "dataset_manifest_sha256": digest(Path(directory) / "manifest.json"),
              "test_csv_sha256": digest(Path(directory) / "test.csv"),
              "evaluator_sha256": digest(Path(__file__))}
    # A fixed marker beside the selected model binds the run, regardless of
    # the chosen report filename or output directory. Never overwrite it.
    with marker.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
    return marker


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split-dir", type=Path, required=True)
    parser.add_argument("--split", choices=["val", "test"], default="val")
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--candidate-model", type=Path)
    parser.add_argument("--candidate-config", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--selection-record", type=Path,
                        help="Required for final test; locked validation checkpoint selection JSON")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=32)
    args = parser.parse_args(argv)
    if bool(args.candidate_model) != bool(args.candidate_config):
        parser.error("Candidate model and config must be supplied together")
    if args.threads < 1 or args.batch_size < 1:
        parser.error("Threads and batch size must be positive")
    if args.split == "test":
        if not args.candidate_model or not args.selection_record:
            parser.error("Final test requires a fixed candidate and validation selection record")
        try:
            reserve_final_test(args.selection_record, args.candidate_model, args.candidate_config,
                               args.model, args.config, args.split_dir, args.report)
        except ValueError as error:
            parser.error(str(error))
        except FileExistsError:
            parser.error("This selected run has already opened final test; preserve its fixed lock and report")
    report = {"schema": 1, "status": "running", "task": "OCR_crop_benchmark",
              "split": args.split, "started_at": datetime.now(timezone.utc).isoformat(),
              "camera_deployment_validated": False, "raw_plate_text_logged": False,
              "threads": args.threads, "python": platform.python_version(),
              "logical_cpus_reported": os.cpu_count(), "execution_provider": "CPUExecutionProvider",
              "evaluator_sha256": digest(Path(__file__)),
              "versions": {n: version(n) for n in ["fast-plate-ocr", "onnxruntime", "numpy", "opencv-python-headless"]},
              "format_gate_source_sha256": digest(ROOT / "backend/app/pipeline/kz_plate.py"),
              "normalization": "Uppercase, visual Cyrillic-to-Latin mapping, remove spaces/hyphens only; no truncation, guessed digits, prefix or suffix stripping."}
    if args.selection_record:
        report["selection_record_sha256"] = digest(args.selection_record)
    save_json(args.report, report)
    try:
        rows, manifest = read_split(args.split_dir, args.split)
        report.update(dataset_manifest_sha256=digest(args.split_dir / "manifest.json"),
                      split_csv_sha256=digest(args.split_dir / f"{args.split}.csv"),
                      dataset=manifest["dataset"], license=manifest["license"],
                      limitations=manifest["limitations"])
        baseline, old = evaluate(rows, args.model, args.config, args.threads, args.batch_size)
        report["baseline"] = baseline
        save_json(args.report, report)
        if args.candidate_model:
            candidate, new = evaluate(rows, args.candidate_model, args.candidate_config, args.threads, args.batch_size)
            report["candidate"] = candidate
            improved = sum(not a and b for a, b in zip(old["normalized"], new["normalized"], strict=True))
            regressed = sum(a and not b for a, b in zip(old["normalized"], new["normalized"], strict=True))
            report["paired_comparison"] = {
                "baseline_wrong_candidate_correct": improved,
                "baseline_correct_candidate_wrong": regressed,
                "accuracy_delta_percentage_points": 100 * (candidate["normalized_exact_accuracy"] - baseline["normalized_exact_accuracy"]),
                "cer_delta": candidate["character_error_rate"] - baseline["character_error_rate"],
                "improves_exact_and_no_worse_cer": improved > regressed and candidate["character_error_rate"] <= baseline["character_error_rate"],
                "automatic_customer_promotion": False,
                "promotion_note": "Crop benchmark is one gate. Review subgroup regressions, speed, confidence errors, licensing, real camera/domain/event acceptance before enabling."}
        report["status"] = "passed"
    except Exception as error:
        report["status"] = "failed"
        report["error_type"] = type(error).__name__
        save_json(args.report, report)
        raise
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_json(args.report, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
