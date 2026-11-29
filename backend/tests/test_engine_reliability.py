"""Regression checks with fake perception, isolated DB and no notifications."""
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from backend.app import db
from backend.app.pipeline.alpr import PlateReading
from backend.app.pipeline.detector import Detection
from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.kz_plate import is_valid_kz, parse_plate
from backend.app.pipeline.zones import Zone, ZoneSet


class FakeDetector:
    available = True

    def __init__(self):
        self.box = (30, 30, 70, 70)

    def detect(self, frame):
        return [Detection("car", 0.95, self.box)]


class FakeRecognizer:
    available = True

    def __init__(self, text="689 BAK 20"):
        self.text = text

    def read(self, crop):
        return PlateReading(self.text, self.text, 0.95, valid_kz=is_valid_kz(self.text or ""))


@pytest.fixture
def make_engine(app_state):
    def make(text="689 BAK 20"):
        zone = Zone("z", "Test zone", "forbidden",
                    [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]], "TEST")
        return VisionEngine("TEST", "yellow_line", ZoneSet([zone]),
                            detector=FakeDetector(), recognizer=FakeRecognizer(text))
    return make


def test_cured_track_creates_a_new_episode_after_another_stop(make_engine, monkeypatch):
    engine = make_engine()
    monkeypatch.setattr(engine, "_save_frame", lambda frame, tag: "")
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    assert engine.process(frame, t=0) == []
    first = engine.process(frame, t=120)
    assert first[0]["type"] == "detected"
    engine.detector.box = (30, 42, 70, 82)
    assert engine.process(frame, t=130)[0]["type"] == "cured"
    engine.detector.box = (30, 30, 70, 70)
    assert engine.process(frame, t=140) == []  # The return itself is movement.
    assert engine.process(frame, t=141) == []  # A new stationary interval begins.
    second = engine.process(frame, t=261)
    assert second[0]["type"] == "detected"
    assert second[0]["id"] != first[0]["id"]
    assert engine.process(frame, t=321)[0]["type"] == "fixed"
    rows = db.query("SELECT status, detected_t, cleared_t, fixed_t FROM violations ORDER BY id")
    assert rows == [
        {"status": "cured", "detected_t": 120, "cleared_t": 130, "fixed_t": None},
        {"status": "fixed", "detected_t": 261, "cleared_t": None, "fixed_t": 321},
    ]


@pytest.mark.parametrize("plate", ["689 BAK 99", None])
def test_invalid_or_unknown_plate_does_not_become_valid_or_auto(make_engine, monkeypatch, plate):
    engine = make_engine(plate)
    monkeypatch.setattr(engine, "_save_frame", lambda frame, tag: "")
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    engine.process(frame, t=0)
    engine.process(frame, t=120)
    engine.process(frame, t=180)
    row = db.query("SELECT * FROM violations")[0]
    assert row["status"] == "fixed"  # An unreadable number must not discard the event.
    assert row["plate_valid"] == 0
    assert row["gate"] != "auto"


def test_fixed_card_uses_the_final_plate_reading(make_engine, monkeypatch):
    engine = make_engine(None)
    monkeypatch.setattr(engine, "_save_frame", lambda frame, tag: "")
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    engine.process(frame, t=0)
    engine.process(frame, t=120)
    engine.recognizer.text = "689 BAK 20"
    engine.process(frame, t=150)
    engine.process(frame, t=180)
    row = db.query("SELECT plate, plate_valid, gate FROM violations")[0]
    assert row == {"plate": "689 BAK 20", "plate_valid": 1, "gate": "auto"}


def test_ocr_digits_in_letter_positions_are_corrected():
    result = parse_plate("689 B0K 20")
    assert result.valid
    assert result.normalized == "689 BOK 20"
    assert result.corrections == 1


@pytest.mark.parametrize("failure", ["false", "exception", "empty", "missing"])
def test_failed_frame_write_returns_no_evidence_path(make_engine, monkeypatch, app_state, caplog, failure):
    engine = make_engine()

    def imwrite(path, frame):
        if failure != "missing":
            Path(path).write_bytes(b"" if failure == "empty" else b"incomplete")
        if failure == "exception":
            raise OSError("encoder failed")
        return failure != "false"

    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(imwrite=imwrite))
    assert engine._save_frame(object(), "detect") == ""
    assert list(app_state.frames.iterdir()) == []
    assert "Could not save evidence frame" in caplog.text


def test_saved_frames_use_unique_names_in_the_configured_directory(make_engine, monkeypatch, app_state):
    engine = make_engine()

    def imwrite(path, frame):
        Path(path).write_bytes(b"encoded-frame")
        return True

    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(imwrite=imwrite))
    first = Path(engine._save_frame(object(), "same-tag"))
    second = Path(engine._save_frame(object(), "same-tag"))
    assert first != second
    assert first.parent == second.parent == app_state.frames
    assert first.read_bytes() == second.read_bytes() == b"encoded-frame"
