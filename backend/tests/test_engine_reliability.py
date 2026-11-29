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
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    # Continuous observations are required; 120-second blind jumps must not
    # stand in for an observed stationary interval.
    events = []
    for t in range(121):
        events += engine.process(frame, t=t)
    first = events[0]
    assert first["type"] == "detected"
    engine.detector.box = (30, 42, 70, 82)
    assert engine.process(frame, t=121) == []  # Confirm the boundary crossing.
    assert engine.process(frame, t=122)[0]["type"] == "cured"
    engine.detector.box = (30, 30, 70, 70)
    events = []
    for t in range(123, 306):
        events += engine.process(frame, t=t)
    second = events[0]
    assert second["type"] == "detected"
    assert second["id"] != first["id"]
    assert events[-1]["type"] == "fixed"
    rows = db.query("SELECT status, detected_t, cleared_t, fixed_t FROM violations ORDER BY id")
    assert rows == [
        {"status": "cured", "detected_t": 120, "cleared_t": 122, "fixed_t": None},
        {"status": "fixed", "detected_t": 245, "cleared_t": None, "fixed_t": 305},
    ]


@pytest.mark.parametrize("plate", ["689 BAK 99", None])
def test_invalid_or_unknown_plate_does_not_become_valid_or_auto(make_engine, monkeypatch, plate):
    engine = make_engine(plate)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    for t in range(181):
        engine.process(frame, t=t)
    row = db.query("SELECT * FROM violations")[0]
    assert row["status"] == "fixed"  # An unreadable number must not discard the event.
    assert row["plate_valid"] == 0
    assert row["gate"] != "auto"


def test_fixed_card_uses_the_final_plate_reading(make_engine, monkeypatch):
    engine = make_engine(None)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    for t in range(121):
        engine.process(frame, t=t)
    engine.recognizer.text = "689 BAK 20"
    for t in range(121, 181):
        engine.process(frame, t=t)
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
