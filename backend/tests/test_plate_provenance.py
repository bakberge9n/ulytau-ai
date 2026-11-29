"""A repaired OCR candidate must not silently acquire a verified identity."""
from types import SimpleNamespace

import numpy as np
import pytest

from backend.app import db
from backend.app.pipeline.alpr import PlateReading, PlateRecognizer
from backend.app.pipeline.detector import Detection
from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.zones import Zone, ZoneSet


class Detector:
    available = True
    box = (30, 40, 70, 80)

    def detect(self, frame):
        return [Detection("car", .99, self.box)]


def make_engine(role="yellow_line", raw="6O9BAK2O"):
    source = SimpleNamespace(raw=raw, confidence=.99)
    recognizer = object.__new__(PlateRecognizer)
    recognizer._available, recognizer._engine = True, "fast-alpr"
    recognizer._alpr = SimpleNamespace(predict=lambda crop: [SimpleNamespace(
        ocr=SimpleNamespace(text=source.raw, confidence=source.confidence), detection=None)])
    detector = Detector()
    kind = "forbidden" if role == "yellow_line" else "paid"
    zones = ZoneSet([Zone("test-zone", "Synthetic zone", kind,
                         [[.2, .3], [.8, .3], [.8, .9], [.2, .9]], "TEST")])
    engine = VisionEngine("TEST", role, zones, detector=detector, recognizer=recognizer)
    return engine, detector, source, np.zeros((100, 100, 3), dtype=np.uint8)


def test_repaired_only_yellow_identity_is_preserved_and_never_auto():
    engine, _, _, frame = make_engine()
    for timestamp in range(190):
        engine.process(frame, t=timestamp)
    row = db.query("SELECT plate,plate_valid,gate,status FROM violations")[0]
    assert row == {"plate": "6O9BAK2O", "plate_valid": 0, "gate": "review", "status": "fixed"}
    assert db.query("SELECT plate FROM episode_guards")[0]["plate"] == ""


def test_engine_uses_raw_provenance_even_if_adapter_supplies_a_canonical_guess():
    engine, _, _, frame = make_engine()
    engine.recognizer = SimpleNamespace(available=True, read=lambda crop: PlateReading(
        "609 BAK 20", "6O9BAK2O", .99, valid_kz=False,
        requires_review=True, parse_status="ocr_repaired", corrections=2,
        normalized_candidate="609 BAK 20"))
    for timestamp in range(190):
        engine.process(frame, t=timestamp)
    row = db.query("SELECT plate,plate_valid,gate FROM violations")[0]
    assert row == {"plate": "6O9BAK2O", "plate_valid": 0, "gate": "review"}


def test_repeated_exact_observations_can_confirm_a_previously_repaired_candidate():
    engine, _, source, frame = make_engine()
    for timestamp in range(130):
        engine.process(frame, t=timestamp)
    initial = db.query("SELECT plate,plate_valid,gate FROM violations")[0]
    assert initial == {"plate": "6O9BAK2O", "plate_valid": 0, "gate": "review"}
    source.raw = "609BAK20"
    for timestamp in range(130, 195):
        engine.process(frame, t=timestamp)
    final = db.query("SELECT plate,plate_valid,gate,status FROM violations")[0]
    assert final == {"plate": "609 BAK 20", "plate_valid": 1, "gate": "auto", "status": "fixed"}


@pytest.mark.parametrize("stored", ["6O9BAK2O", "609BAK20"])
def test_reloaded_guard_does_not_treat_repaired_or_unformatted_identity_as_another_car(stored):
    engine, detector, _, frame = make_engine()
    for timestamp in range(190):
        engine.process(frame, t=timestamp)
    guard = db.query("SELECT id FROM episode_guards")[0]
    # Simulate a guard written by an older version. There was no observed exit.
    db.update("episode_guards", guard["id"], {"plate": stored})
    replacement, _, _, _ = make_engine(raw="609BAK20")
    for timestamp in range(200, 395):
        replacement.process(frame, t=timestamp)
    assert len(db.query("SELECT id FROM violations")) == 1


def parking_entry(engine, detector, frame):
    detector.box = (30, 50, 70, 95)
    engine.process(frame, t=0)
    detector.box = (30, 40, 70, 80)
    engine.process(frame, t=1)


def parking_exit(engine, detector, frame, timestamp):
    detector.box = (30, 50, 70, 95)
    engine.process(frame, t=timestamp)
    engine.process(frame, t=timestamp + 1)


@pytest.mark.parametrize("raw", ["6O9BAK2O", "UNKNOWN12", "123ABC99", None])
def test_unverified_identity_never_produces_a_completed_parking_bill(raw, monkeypatch):
    engine, detector, _, frame = make_engine("parking", raw)
    notifications = []
    monkeypatch.setattr(engine, "_notify_parking", lambda *args: notifications.append(args))
    parking_entry(engine, detector, frame)
    for timestamp in range(2, 20):
        engine.process(frame, t=timestamp)
    parking_exit(engine, detector, frame, 20)
    row = db.query("SELECT * FROM parkings")[0]
    assert row["status"] == "review" and row["review_reason"] == "plate_unverified"
    assert row["plate_valid"] == 0
    assert row["amount"] is row["paid_min"] is row["duration_sec"] is None
    assert notifications == []


def test_exact_later_identity_allows_a_real_observed_parking_completion():
    engine, detector, source, frame = make_engine("parking")
    parking_entry(engine, detector, frame)
    for timestamp in range(2, 20):
        engine.process(frame, t=timestamp)
    source.raw = "609BAK20"
    for timestamp in range(20, 90):
        engine.process(frame, t=timestamp)
    parking_exit(engine, detector, frame, 90)
    row = db.query("SELECT * FROM parkings")[0]
    assert row["status"] == "completed" and row["review_reason"] == ""
    assert row["plate"] == "609 BAK 20" and row["plate_valid"] == 1
    assert row["duration_sec"] == 90 and row["amount"] == 0


def test_low_confidence_exact_shape_is_not_enough_for_a_parking_bill():
    engine, detector, source, frame = make_engine("parking", "609BAK20")
    source.confidence = .3
    parking_entry(engine, detector, frame)
    for timestamp in range(2, 10):
        engine.process(frame, t=timestamp)
    parking_exit(engine, detector, frame, 10)
    row = db.query("SELECT status,review_reason,amount FROM parkings")[0]
    assert row == {"status": "review", "review_reason": "plate_unverified", "amount": None}
