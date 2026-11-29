"""Test smoke-runner failure/report contracts, not any model or accuracy."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import check_cv_runtime as smoke


def test_required_model_import_failure_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("ULYTAU_MODELS", str(tmp_path / "models"))
    monkeypatch.setitem(sys.modules, "torch", None)
    report = smoke.run_check()
    assert report["status"] == "failed"
    assert report["error"]["type"] == "ModuleNotFoundError"
    assert report["accuracy_measured"] is False
    assert report["customer_deployment_verified"] is False
    assert report["input"]["kind"] == "synthetic_blank"


def test_remote_image_is_rejected_before_model_initialization():
    with pytest.raises(ValueError, match="local file"):
        smoke._input_frame("rtsp://user:password@camera/private-stream")


def test_actual_local_weight_hash_is_reported_without_full_path(tmp_path):
    path = tmp_path / "private-directory" / "model.onnx"
    path.parent.mkdir()
    path.write_bytes(b"synthetic test artifact; not a model")
    model = SimpleNamespace(detector=SimpleNamespace(model=SimpleNamespace(_model_path=str(path))))
    files = smoke._model_files(model)
    assert files == [{"file_name": "model.onnx", "size_bytes": path.stat().st_size,
                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]
    assert "private-directory" not in json.dumps(files)


def test_timeout_cannot_reuse_prior_success(tmp_path, monkeypatch):
    report = tmp_path / "check.json"
    report.write_text('{"status":"passed"}', encoding="utf-8")
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 10)
    monkeypatch.setattr(subprocess, "run", timeout)
    assert smoke.main(["--report", str(report), "--timeout-seconds", "10"]) == 1
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["error"]["type"] == "TimeoutExpired"
    assert result["accuracy_measured"] is False


def test_crashed_child_without_report_is_a_failure(tmp_path, monkeypatch):
    report = tmp_path / "check.json"
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    assert smoke.main(["--report", str(report)]) == 1
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["error"]["type"] == "ChildProcessFailed"
