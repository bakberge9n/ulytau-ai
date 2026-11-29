"""Compatibility with the documented FastALPR result objects, no model downloads."""
from types import SimpleNamespace

import numpy as np
import pytest

from backend.app.pipeline.alpr import PlateRecognizer


def recognizer(confidence, box=None):
    result = SimpleNamespace(
        ocr=SimpleNamespace(text="689BAK20", confidence=confidence),
        detection=SimpleNamespace(bounding_box=box or SimpleNamespace(x1=1, y1=2, x2=30, y2=15)))
    instance = object.__new__(PlateRecognizer)
    instance._available = True
    instance._engine = "fast-alpr"
    instance._alpr = SimpleNamespace(predict=lambda crop: [result])
    return instance


def test_fast_alpr_character_confidences_and_object_box():
    result = recognizer([0.9, 0.8, 1.0]).read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert result.text == "689 BAK 20"
    assert result.valid_kz is True
    assert result.conf == pytest.approx(0.9)
    assert result.char_confs == [0.9, 0.8, 1.0]
    assert result.box == (1, 2, 30, 15)


def test_fast_alpr_scalar_confidence_and_object_box():
    result = recognizer(0.96).read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert result.conf == 0.96 and result.box == (1, 2, 30, 15)


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), -1, 2, [], [0.9, float("nan")]])
def test_invalid_confidence_cannot_become_auto_read(confidence):
    result = recognizer(confidence, (1, 2, 30, 15)).read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert result.conf == 0


def test_empty_crop_never_calls_real_model():
    instance = recognizer(0.9)
    instance._alpr.predict = lambda crop: (_ for _ in ()).throw(AssertionError("Model must not receive empty crop"))
    assert instance.read(np.zeros((0, 0, 3), dtype=np.uint8)).text is None
