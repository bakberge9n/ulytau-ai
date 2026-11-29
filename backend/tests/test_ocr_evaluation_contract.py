"""Scoring must retain errors rather than normalize/truncate them away."""
import csv
import importlib.util
import json
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "scripts" / "evaluate_ocr.py"
SPEC = importlib.util.spec_from_file_location("evaluate_ocr_contract", SOURCE)
evaluate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluate)


def test_character_error_rate_counts_insertion_deletion_and_replacement():
    assert evaluate.edit_distance("123ABC01", "123ABC01XX") == 2
    assert evaluate.edit_distance("123ABC01", "123ABC") == 2
    assert evaluate.edit_distance("123ABC01", "128ABC01") == 1


def test_normalization_never_strips_prefix_or_truncates_extra_predictions():
    assert evaluate.normalized_text("123 АВС 01") == "123ABC01"
    assert evaluate.normalized_text("KZ 123 ABC 01") == "KZ123ABC01"
    assert evaluate.normalized_text("123ABC01_") == "123ABC01_"
    assert evaluate.normalized_text("123ABC01?") == "123ABC01?"


def test_aggregate_denominator_includes_unreadable_and_unsupported_targets():
    rows = [{"plate_text": text, "group_id": str(i)} for i, text in enumerate(["123ABC01", "A123BCD", "ABC123"])]
    metrics, _ = evaluate.summarize(rows, ["123ABC01", "", "ABC123XX"], [0.9, 0, 0.99])
    assert metrics["samples"] == 3
    assert metrics["raw_exact_accuracy"] == 1 / 3
    assert metrics["normalized_exact_accuracy"] == 1 / 3
    assert metrics["character_edit_errors"] == 9
    assert metrics["empty_predictions"] == 1
    threshold = metrics["confidence_thresholds"][0]
    assert threshold["threshold"] == 0.85
    assert threshold["returned"] == 2
    assert threshold["raw_exact_errors"] == 1
    assert threshold["error_rate_among_returned"] == 0.5
    assert sum(item["samples"] for item in metrics["confidence_bins"]) == 3


def test_manifest_change_fails_before_model_scoring(tmp_path):
    path = tmp_path / "val.csv"
    path.write_text("image_path,plate_text,group_id,sha256\na.png,123ABC01,g,hash\n")
    (tmp_path / "manifest.json").write_text(json.dumps({"files_sha256": {"val.csv": "wrong"}, "split_counts": {"val": 1}}))
    with pytest.raises(ValueError, match="immutable"):
        evaluate.read_split(tmp_path, "val")


def test_unsupported_ground_truth_is_rejected_without_lossy_cleanup(tmp_path):
    path = tmp_path / "val.csv"
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["image_path", "plate_text", "group_id", "sha256"])
        writer.writeheader()
        writer.writerow({"image_path": "a.png", "plate_text": "123ABC01???", "group_id": "g", "sha256": "hash"})
    (tmp_path / "manifest.json").write_text(json.dumps({"files_sha256": {"val.csv": evaluate.digest(path)}, "split_counts": {"val": 1}}))
    with pytest.raises(ValueError, match="unsupported"):
        evaluate.read_split(tmp_path, "val", verify_images=False)


@pytest.mark.parametrize("field", ["candidate_onnx_sha256", "candidate_config_sha256", "dataset_manifest_sha256"])
def test_final_test_binds_candidate_config_and_split_manifest(tmp_path, field):
    model, config, manifest = tmp_path / "m.onnx", tmp_path / "c.yaml", tmp_path / "manifest.json"
    for item in (model, config, manifest):
        item.write_bytes(item.name.encode())
    selection = {"candidate_onnx_sha256": evaluate.digest(model),
                 "candidate_config_sha256": evaluate.digest(config),
                 "dataset_manifest_sha256": evaluate.digest(manifest),
                 "selection_split": "val", "test_read": False}
    selection[field] = "changed"
    with pytest.raises(ValueError, match="locked"):
        evaluate.validate_selection(selection, model, config, tmp_path)


def export_module(monkeypatch):
    monkeypatch.syspath_prepend(str(SOURCE.parent))
    spec = importlib.util.spec_from_file_location("export_ocr_contract", SOURCE.parent / "export_ocr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_export_cannot_select_weights_while_training_is_running(tmp_path, monkeypatch):
    (tmp_path / "protocol.json").write_text(json.dumps({"status": "training"}))
    with pytest.raises(ValueError, match="finished"):
        export_module(monkeypatch).export_candidate(tmp_path, tmp_path)


def test_export_cannot_replace_candidate_after_test_was_opened(tmp_path, monkeypatch):
    (tmp_path / "protocol.json").write_text(json.dumps({"status": "complete"}))
    (tmp_path / "final-test.lock.json").write_text("{}")
    with pytest.raises(ValueError, match="test"):
        export_module(monkeypatch).export_candidate(tmp_path, tmp_path)


def test_changing_report_destination_cannot_repeat_final_test(tmp_path):
    run = tmp_path / "candidate"
    data = tmp_path / "dataset"
    run.mkdir()
    data.mkdir()
    model, config, baseline, baseline_config = [run / name for name in ["m.onnx", "c.yaml", "b.onnx", "bc.yaml"]]
    for item in (model, config, baseline, baseline_config, data / "manifest.json", data / "test.csv"):
        item.write_bytes(item.name.encode())
    selection = run / "selection.json"
    selection.write_text(json.dumps({"candidate_onnx_sha256": evaluate.digest(model),
                                    "candidate_config_sha256": evaluate.digest(config),
                                    "dataset_manifest_sha256": evaluate.digest(data / "manifest.json"),
                                    "selection_split": "val", "test_read": False}))
    marker = evaluate.reserve_final_test(selection, model, config, baseline, baseline_config, data,
                                         tmp_path / "arbitrary-report.json")
    assert marker == run / "final-test.lock.json"
    with pytest.raises(FileExistsError):
        evaluate.reserve_final_test(selection, model, config, baseline, baseline_config, data,
                                    tmp_path / "another-report.json")
    record = json.loads(marker.read_text())
    assert record["baseline_model_sha256"] == evaluate.digest(baseline)
    assert record["candidate_config_sha256"] == evaluate.digest(config)
