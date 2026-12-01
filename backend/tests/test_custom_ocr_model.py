"""Explicit model selection is a deployment contract; never silently substitute it."""
import hashlib
import sys
from types import SimpleNamespace

import pytest

from backend.app.pipeline import alpr, model_cache


@pytest.fixture
def model_calls(monkeypatch):
    calls = []
    monkeypatch.delenv("ULYTAU_OCR_MODEL_PATH", raising=False)
    monkeypatch.delenv("ULYTAU_OCR_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ULYTAU_PLATE_DETECTOR", raising=False)
    monkeypatch.setenv("ULYTAU_ENV", "development")
    def session_options():
        entries = {}
        return SimpleNamespace(entries=entries, add_session_config_entry=entries.__setitem__)

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        disable_telemetry_events=lambda: None, SessionOptions=session_options))
    monkeypatch.setitem(sys.modules, "fast_alpr", SimpleNamespace(ALPR=lambda **kw: calls.append(kw) or object()))
    monkeypatch.setitem(sys.modules, "easyocr", SimpleNamespace(Reader=lambda *a, **kw: calls.append("fallback")))
    monkeypatch.setattr(alpr, "configure_model_cache", lambda: None)
    return calls


def local_models(tmp_path, monkeypatch):
    model, config = tmp_path / "chosen.onnx", tmp_path / "chosen.yaml"
    model.write_bytes(b"model artifact")
    config.write_text("alphabet: '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_'\n")
    monkeypatch.setenv("ULYTAU_OCR_MODEL_PATH", str(model))
    monkeypatch.setenv("ULYTAU_OCR_CONFIG_PATH", str(config))
    return model, config


@pytest.mark.parametrize("name", ["ULYTAU_OCR_MODEL_PATH", "ULYTAU_OCR_CONFIG_PATH"])
def test_partial_explicit_model_configuration_stops_before_model_loading(name, monkeypatch, model_calls):
    monkeypatch.setenv(name, "/missing/partial")
    with pytest.raises(ValueError, match="both"):
        alpr.PlateRecognizer()
    assert model_calls == []


def test_missing_explicit_model_does_not_fallback(tmp_path, monkeypatch, model_calls):
    model, _ = local_models(tmp_path, monkeypatch)
    model.unlink()
    with pytest.raises(ValueError, match="readable"):
        alpr.PlateRecognizer()
    assert model_calls == []


def test_explicit_model_passes_verified_fastalpr_parameters(tmp_path, monkeypatch, model_calls):
    model, config = local_models(tmp_path, monkeypatch)
    instance = alpr.PlateRecognizer()
    assert instance.available
    assert model_calls[0]["ocr_model"] is None
    assert model_calls[0]["ocr_model_path"] == str(model)
    assert model_calls[0]["ocr_config_path"] == str(config)
    identity = instance.model_identity
    assert identity["engine"] == "fast-alpr"
    assert identity["source"] == "explicit_local"
    assert identity["ocr_model_sha256"] == hashlib.sha256(model.read_bytes()).hexdigest()
    assert identity["ocr_config_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()
    assert str(tmp_path) not in str(identity)


def test_invalid_explicit_model_stops_without_leaking_path_or_fallback(tmp_path, monkeypatch, model_calls):
    local_models(tmp_path, monkeypatch)
    def fail(**kwargs):
        raise RuntimeError(f"Invalid graph /private/secret={tmp_path}")
    monkeypatch.setitem(sys.modules, "fast_alpr", SimpleNamespace(ALPR=fail))
    with pytest.raises(RuntimeError, match="Explicit OCR model") as error:
        alpr.PlateRecognizer()
    assert "private" not in str(error.value)
    assert model_calls == []


def test_default_model_identity_is_explicit(model_calls):
    instance = alpr.PlateRecognizer()
    assert instance.model_identity["source"] == "model_hub"
    assert instance.model_identity["ocr_model"] == "cct-xs-v2-global-model"
    assert model_calls[0]["ocr_model"] == "cct-xs-v2-global-model"


def test_cpu_plate_models_use_bounded_session_threads(model_calls):
    instance = alpr.PlateRecognizer()
    assert instance.available
    for option in ("detector_sess_options", "ocr_sess_options"):
        session = model_calls[0][option]
        assert session.intra_op_num_threads == 2
        assert session.inter_op_num_threads == 1
        assert session.entries["session.intra_op.allow_spinning"] == "0"


def test_gpu_plate_detector_is_passed_to_fastalpr_with_local_ocr(tmp_path, monkeypatch, model_calls):
    monkeypatch.setenv("ULYTAU_PLATE_DETECTOR", "rtdetr-openvino-gpu")
    monkeypatch.setenv("ULYTAU_MODELS", str(tmp_path))
    cache = tmp_path / "fast-plate-ocr/cct-xs-v2-global-model"
    cache.mkdir(parents=True)
    for file in ("cct_xs_v2_global.onnx", "cct_xs_v2_global_plate_config.yaml"):
        (cache / file).write_bytes(b"fixture")
    gpu = object()
    monkeypatch.setattr(alpr, "OpenVINOPlateDetector", lambda root: gpu if root == tmp_path.resolve() else None)

    instance = alpr.PlateRecognizer()
    assert instance.model_identity["plate_detector"] == "rtdetr-openvino-gpu"
    assert instance.model_identity["plate_detector_device"] == "GPU"
    assert model_calls[0]["detector"] is gpu
    assert model_calls[0]["ocr_providers"] == ["CPUExecutionProvider"]
    assert model_calls[0]["ocr_model"] is None
    assert model_calls[0]["ocr_model_path"] == str(cache / "cct_xs_v2_global.onnx")
    assert model_calls[0]["ocr_config_path"] == str(cache / "cct_xs_v2_global_plate_config.yaml")


def test_explicit_gpu_mode_fails_without_local_ocr_and_never_calls_fallback(tmp_path, monkeypatch, model_calls):
    monkeypatch.setenv("ULYTAU_PLATE_DETECTOR", "rtdetr-openvino-gpu")
    monkeypatch.setenv("ULYTAU_MODELS", str(tmp_path))
    monkeypatch.setattr(alpr, "OpenVINOPlateDetector", lambda root: object())
    with pytest.raises(ValueError, match="readable nonempty local files"):
        alpr.PlateRecognizer()
    assert model_calls == []


def test_unknown_plate_detector_rejected_before_loading(monkeypatch, model_calls):
    monkeypatch.setenv("ULYTAU_PLATE_DETECTOR", "/private/device")
    with pytest.raises(ValueError, match="ULYTAU_PLATE_DETECTOR") as error:
        alpr.PlateRecognizer()
    assert "/private/" not in str(error.value)
    assert model_calls == []


@pytest.fixture
def production_models(tmp_path, monkeypatch, model_calls):
    monkeypatch.setenv("ULYTAU_ENV", "production")
    monkeypatch.setenv("ULYTAU_MODELS", str(tmp_path))
    payload = b"approved fixture"
    for name in ("YOLOV9", "CCT_MODEL", "CCT_CONFIG"):
        original = getattr(alpr, name)
        asset = model_cache.Asset(original.relative, "", None, len(payload), hashlib.sha256(payload).hexdigest())
        monkeypatch.setattr(alpr, name, asset)
        path = tmp_path / asset.relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return tmp_path


@pytest.mark.parametrize("asset_name", ["YOLOV9", "CCT_MODEL", "CCT_CONFIG"])
def test_production_rejects_corrupt_models_before_vendor_initialization(asset_name, production_models, model_calls):
    asset = getattr(alpr, asset_name)
    (production_models / asset.relative).write_bytes(b"Xpproved fixture")
    with pytest.raises(ValueError, match="Missing or invalid local model") as error:
        alpr.PlateRecognizer()
    assert asset.relative in str(error.value) and str(production_models) not in str(error.value)
    assert model_calls == []


def test_production_initializes_only_local_plate_and_explicit_ocr_files(production_models, monkeypatch, model_calls):
    model, config = local_models(production_models, monkeypatch)
    (production_models / alpr.CCT_MODEL.relative).unlink()
    (production_models / alpr.CCT_CONFIG.relative).unlink()
    detector = object()
    calls = []
    monkeypatch.setitem(sys.modules, "open_image_models", SimpleNamespace(
        create_detector=lambda path, **kwargs: calls.append((path, kwargs)) or detector))
    monkeypatch.setattr(alpr, "configure_model_cache", lambda: pytest.fail("vendor model hub must stay unused"))

    result = alpr.PlateRecognizer()

    assert result.available and result.model_identity["plate_detector_sha256"] == alpr.YOLOV9.digest
    assert len(calls) == 1 and calls[0][0] == production_models / alpr.YOLOV9.relative
    assert calls[0][1]["conf_thresh"] == 0.4 and calls[0][1]["class_labels"] == ("License Plate",)
    assert calls[0][1]["providers"] == ["CPUExecutionProvider"]
    assert model_calls[0]["detector"] is detector
    assert model_calls[0]["ocr_providers"] == ["CPUExecutionProvider"]
    assert model_calls[0]["ocr_model"] is None
    assert model_calls[0]["ocr_model_path"] == str(model) and model_calls[0]["ocr_config_path"] == str(config)
