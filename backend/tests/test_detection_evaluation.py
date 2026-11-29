"""Hand-calculated metric contracts; these tests never load models or data."""
import pytest

from scripts.evaluate_video_detectors import aggregate, eligible_vehicle_diagnostic, iou, match


def test_overlap_uses_union_and_disjoint_boxes_have_zero_overlap():
    assert iou([0, 0, 10, 10], [2, 0, 12, 10]) == pytest.approx(2/3)
    assert iou([0, 0, 10, 10], [10, 0, 20, 10]) == 0


def test_duplicate_predictions_and_wrong_classes_do_not_inflate_true_positives():
    truth = [{"class": "car", "box": [0, 0, 10, 10]},
             {"class": "car", "box": [30, 0, 40, 10]}]
    predictions = [{"class": "car", "box": [0, 0, 10, 10], "confidence": 0.9},
                   {"class": "car", "box": [0, 0, 10, 10], "confidence": 0.8},
                   {"class": "truck", "box": [30, 0, 40, 10], "confidence": 0.7}]
    result = match(predictions, truth)
    assert result["matched"] == 1
    assert result["missed"] == 1
    assert result["unmatched_predictions"] == 2
    assert result["matches"][0]["prediction"] == 0
    summary = aggregate([result], complete_annotations=True)
    assert summary["precision_at_iou_0_5"] == pytest.approx(1/3)
    assert summary["recall_at_iou_0_5"] == 0.5
    diagnostic = eligible_vehicle_diagnostic([{"clip": "TrafficLights",
                                              "ground_truth": truth,
                                              "vehicle_predictions": predictions}])
    assert diagnostic["matched"] == 2
    assert diagnostic["unmatched_predictions"] == 1


def test_incomplete_annotations_cannot_support_a_false_positive_precision_claim():
    result = {"ground_truth": 2, "predictions": 4, "matched": 1,
              "missed": 1, "unmatched_predictions": 3}
    summary = aggregate([result], complete_annotations=False)
    assert summary["precision_at_iou_0_5"] is None
    assert summary["recall_at_iou_0_5"] == 0.5
    assert "precision_omitted_reason" in summary
