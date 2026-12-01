"""Configuration contract only; no actual models or network in unit tests."""
import os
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
    monkeypatch.setenv('ULYTAU_ENV', 'development')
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


def test_production_refuses_missing_stock_vehicle_weights_without_using_vendor(tmp_path, monkeypatch):
    monkeypatch.setenv("ULYTAU_ENV", "production")
    monkeypatch.setenv("ULYTAU_MODELS", str(tmp_path))
    monkeypatch.delenv("ULYTAU_VEHICLE_WEIGHTS", raising=False)
    monkeypatch.setitem(sys.modules, "ultralytics", None)
    with pytest.raises(ValueError, match="Missing or invalid local model yolo11n.pt"):
        VehicleDetector()


def test_production_loads_existing_explicit_vehicle_model_with_offline_vendor_settings(tmp_path, monkeypatch):
    path = tmp_path / "approved.pt"
    path.write_bytes(b"fixture")
    monkeypatch.setenv("ULYTAU_ENV", "production")
    monkeypatch.setenv("YOLO_OFFLINE", "false")
    monkeypatch.setenv("YOLO_AUTOINSTALL", "true")
    calls = []

    def load(model_path):
        calls.append((model_path, os.environ["YOLO_OFFLINE"], os.environ["YOLO_AUTOINSTALL"]))
        return SimpleNamespace(to=lambda device: None)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(
        YOLO=load, settings=SimpleNamespace(update=lambda value: None)))
    assert VehicleDetector(weights=str(path)).available
    assert calls == [(str(path), "true", "false")]
