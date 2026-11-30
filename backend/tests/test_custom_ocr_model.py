"""Explicit model selection is a deployment contract; never silently substitute it."""
import hashlib
import sys
from types import SimpleNamespace

import pytest

from backend.app.pipeline import alpr


@pytest.fixture
def model_calls(monkeypatch):
    calls = []
    monkeypatch.delenv("ULYTAU_OCR_MODEL_PATH", raising=False)
    monkeypatch.delenv("ULYTAU_OCR_CONFIG_PATH", raising=False)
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
