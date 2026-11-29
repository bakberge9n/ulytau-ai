"""Parking records survive worker lifetime; only an observed exit is billable."""
from pathlib import Path

import numpy as np
import pytest

from backend.app import db
from backend.app.pipeline.alpr import PlateReading
from backend.app.pipeline.detector import Detection
from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.zones import Zone, ZoneSet


class Detector:
    available = True
    box = (30,40,70,80)

    def detect(self, frame):
        return [] if self.box is None else [Detection("car", .95, self.box)]


class Reader:
    available = True

    def read(self, frame):
        return PlateReading("123 ABC 20", "123 ABC 20", .95)


@pytest.fixture
def parking():
    detector, reader = Detector(), Reader()
    zones = ZoneSet([Zone("p", "Paid", "paid", [[.2,.3],[.8,.3],[.8,.9],[.2,.9]], "TEST")])
    engine = VisionEngine("TEST", "parking", zones, detector=detector, recognizer=reader)
    frame = np.zeros((100,100,3), dtype=np.uint8)
    return engine, detector, reader, zones, frame


def enter_and_exit(parking):
    engine, detector, _, _, frame = parking
    for t in range(1, 11):
        engine.process(frame, t=t)
    events = []
    for t, box in enumerate([(40,40,80,80), (50,40,90,80), (60,40,100,80), (60,40,100,80)], 11):
        detector.box = box
        events.extend(engine.process(frame, t=t))
    return events


def observe_entry(parking):
    engine, detector, _, _, frame = parking
    detector.box = (30, 50, 70, 95)  # Footpoint outside the paid zone.
    assert engine.process(frame, t=-1) == []
    detector.box = (30, 40, 70, 80)
    return engine.process(frame, t=0)


def test_first_seen_inside_is_review_even_after_observed_exit(parking, monkeypatch):
    engine, _, _, _, frame = parking
    notifications = []
    monkeypatch.setattr(engine, "_notify_parking", lambda *args: notifications.append(args))
    engine.process(frame, t=0)
    row = db.query("SELECT * FROM parkings")[0]
    assert row["status"] == "review"
    assert row["review_reason"] == "entry_not_observed"
    enter_and_exit(parking)
    row = db.query("SELECT * FROM parkings")[0]
    assert row["status"] == "review"
    assert row["amount"] is row["paid_min"] is row["duration_sec"] is None
    assert notifications == []


@pytest.mark.parametrize("interruption", ["missing", "gap", "restart"])
def test_outside_observation_cannot_survive_an_interruption(parking, interruption):
    engine, detector, reader, zones, frame = parking
    detector.box = (30, 50, 70, 95)
    engine.process(frame, t=0)
    if interruption == "missing":
        detector.box = None
        engine.process(frame, t=1)
    elif interruption == "restart":
        engine = VisionEngine("TEST", "parking", zones, detector=detector, recognizer=reader)
    detector.box = (30, 40, 70, 80)
    engine.process(frame, t=30 if interruption == "gap" else 2)
    row = db.query("SELECT * FROM parkings")[0]
    assert row["status"] == "review"
    assert row["review_reason"] == "entry_not_observed"
    assert row["amount"] is None


def test_an_observed_departure_rearms_a_later_real_entry(parking):
    engine, detector, _, _, frame = parking
    engine.process(frame, t=0)  # Unknown entry: cannot be billed.
    enter_and_exit(parking)
    for t, box in enumerate([(50, 40, 90, 80), (40, 40, 80, 80), (30, 40, 70, 80)], 15):
        detector.box = box
        engine.process(frame, t=t)
    rows = db.query("SELECT status,review_reason,enter_t,amount FROM parkings ORDER BY id")
    assert rows == [
        {"status": "review", "review_reason": "entry_not_observed", "enter_t": 0, "amount": None},
        {"status": "open", "review_reason": "", "enter_t": 15, "amount": None},
    ]


def test_entry_is_persisted_before_any_exit(parking):
    engine, _, _, _, frame = parking
    observe_entry(parking)
    rows = db.query("SELECT * FROM parkings")
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "open"
    assert row["enter_t"] == 0
    assert row["exit_t"] is row["amount"] is row["duration_sec"] is None
    assert Path(row["shot_in"]).is_file()
    assert row["sent"] == 0


def test_observed_exit_completes_the_same_record(parking):
    engine, _, _, _, frame = parking
    observe_entry(parking)
    start_id = db.query("SELECT id FROM parkings")[0]["id"]
    events = enter_and_exit(parking)
    rows = db.query("SELECT * FROM parkings")
    assert len(rows) == 1
    assert rows[0]["id"] == start_id
    assert rows[0]["status"] == "completed"
    assert rows[0]["exit_t"] == 14
    assert rows[0]["duration_sec"] == 14
    assert rows[0]["amount"] == 0
    assert rows[0]["shot_in"] != rows[0]["shot_out"]
    assert events[-1]["id"] == start_id


def test_ungraceful_restart_preserves_entry_as_review(parking):
    engine, detector, reader, zones, frame = parking
    observe_entry(parking)
    # Construct replacement without calling invalidate on the old process.
    replacement = VisionEngine("TEST", "parking", zones, detector=detector, recognizer=reader)
    rows = db.query("SELECT * FROM parkings")
    assert len(rows) == 1
    assert rows[0]["status"] == "review"
    assert rows[0]["review_reason"] == "worker_restarted"
    assert rows[0]["exit_t"] is rows[0]["duration_sec"] is rows[0]["amount"] is None
    assert rows[0]["shot_out"] is None


def test_lost_track_updates_same_entry_without_fabricated_bill(parking):
    engine, detector, _, _, frame = parking
    observe_entry(parking)
    entry_id = db.query("SELECT id FROM parkings")[0]["id"]
    detector.box = None
    engine.process(frame, t=1)
    rows = db.query("SELECT * FROM parkings")
    assert len(rows) == 1 and rows[0]["id"] == entry_id
    assert rows[0]["status"] == "review"
    assert rows[0]["exit_t"] is rows[0]["amount"] is None
    assert rows[0]["shot_out"] is None


@pytest.mark.parametrize("damage", ["entry", "exit"])
def test_invalid_evidence_prevents_parking_completion(parking, monkeypatch, damage):
    engine, _, _, _, frame = parking
    notifications = []
    monkeypatch.setattr(engine, "_notify_parking", lambda *args: notifications.append(args))
    observe_entry(parking)
    if damage == "entry":
        path = db.query("SELECT shot_in FROM parkings")[0]["shot_in"]
        Path(path).write_bytes(b"\xff\xd8\xff")
    else:
        monkeypatch.setattr(engine, "_save_frame", lambda *args: "")
    enter_and_exit(parking)
    row = db.query("SELECT * FROM parkings")[0]
    assert row["status"] == "review"
    assert row["review_reason"] == "evidence_missing"
    assert row["amount"] is None
    assert notifications == []
