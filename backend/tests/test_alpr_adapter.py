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


def test_unsupported_fastalpr_text_remains_visible_but_invalid():
    instance = recognizer(0.9)
    instance._alpr = SimpleNamespace(predict=lambda crop: [SimpleNamespace(
        ocr=SimpleNamespace(text="UNKNOWN12", confidence=0.9), detection=None)])
    reading = instance.read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert reading.text == reading.raw_text == "UNKNOWN12"
    assert reading.valid_kz is False


def test_unsupported_easyocr_text_remains_visible_but_invalid():
    instance = object.__new__(PlateRecognizer)
    instance._available, instance._engine = True, "easyocr"
    instance._reader = SimpleNamespace(readtext=lambda *a, **kw: [(None, "UNKNOWN12", 0.9)])
    reading = instance.read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert reading.text == reading.raw_text == "UNKNOWN12"
    assert reading.valid_kz is False


@pytest.mark.parametrize("engine", ["fast-alpr", "easyocr"])
def test_repaired_text_preserves_identity_and_review_provenance(engine):
    instance = object.__new__(PlateRecognizer)
    instance._available, instance._engine = True, engine
    raw = "O23ABC01"
    if engine == "fast-alpr":
        instance._alpr = SimpleNamespace(predict=lambda crop: [SimpleNamespace(
            ocr=SimpleNamespace(text=raw, confidence=0.99), detection=None)])
    else:
        instance._reader = SimpleNamespace(readtext=lambda *a, **kw: [(None, raw, 0.99)])
    reading = instance.read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert reading.text == reading.raw_text == raw
    assert reading.requires_review is True
    assert reading.valid_kz is False
    assert reading.parse_status == "ocr_repaired"
    assert reading.corrections == 1
    assert reading.normalized_candidate == "023 ABC 01"


def test_exact_reading_records_exact_provenance():
    reading = recognizer(0.98).read(np.zeros((40, 60, 3), dtype=np.uint8))
    assert reading.requires_review is False
    assert reading.parse_status == "exact"
    assert reading.corrections == 0
    assert reading.valid_kz is True
