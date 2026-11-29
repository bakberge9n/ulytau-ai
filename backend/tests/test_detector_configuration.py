"""Configuration contract only; no actual models or network in unit tests."""
import sys
from types import SimpleNamespace

import pytest

from backend.app.pipeline.detector import VehicleDetector


@pytest.fixture
def model_calls(monkeypatch, tmp_path):
    calls = []
    model = SimpleNamespace(to=lambda device: None,
                            predict=lambda frame, **kwargs: calls.append(kwargs) or [])
    monkeypatch.setitem(sys.modules, 'ultralytics', SimpleNamespace(
        YOLO=lambda path: model, settings=SimpleNamespace(update=lambda value: None)))
    monkeypatch.setenv('ULYTAU_MODELS', str(tmp_path / 'models'))
    monkeypatch.delenv('ULYTAU_VEHICLE_IMGSZ', raising=False)
    return calls


def test_default_resolution_and_confidence_remain_unchanged(model_calls):
    detector = VehicleDetector()
    detector.detect(object())
    assert model_calls[0]['imgsz'] == 640
    assert model_calls[0]['conf'] == 0.35


def test_per_worker_resolution_is_explicit_and_constructor_has_priority(model_calls, monkeypatch):
    monkeypatch.setenv('ULYTAU_VEHICLE_IMGSZ', '960')
    VehicleDetector().detect(object())
    VehicleDetector(imgsz=1280).detect(object())
    assert [call['imgsz'] for call in model_calls] == [960, 1280]


@pytest.mark.parametrize('value', ['0', '-640', 'NaN', '1024', '640.0', True])
def test_unvalidated_resolution_fails_before_loading_weights(value, model_calls):
    with pytest.raises(ValueError, match='input size'):
        VehicleDetector(imgsz=value)
    assert model_calls == []
