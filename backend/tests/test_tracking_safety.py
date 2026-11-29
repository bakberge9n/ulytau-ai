"""Continuous synthetic observations, never real cameras or notifications."""
import json
import numpy as np
import pytest

from backend.app import db
from backend.app.pipeline.alpr import PlateReading
from backend.app.pipeline.detector import Detection
from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.temporal import TemporalVoter
from backend.app.pipeline.zones import Zone, ZoneSet


class Detector:
    available = True
    box = (100, 300, 200, 400)

    def detect(self, frame):
        return [] if self.box is None else [Detection("car", 0.99, self.box)]


class Reader:
    available = True
    plate = "689 BAK 20"

    def read(self, crop):
        return PlateReading(self.plate, self.plate, 0.95)


@pytest.fixture
def scene(monkeypatch):
    detector, reader = Detector(), Reader()
    zones = ZoneSet([Zone("z", "Test zone", "forbidden",
                         [[0.03, 0.1], [0.8, 0.1], [0.8, 0.9], [0.03, 0.9]], "TEST")])
    engine = VisionEngine("TEST", "yellow_line", zones,
                          detector=detector, recognizer=reader)
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    return engine, detector, reader, frame, zones


def observe(scene, start, stop):
    engine, _, _, frame, _ = scene
    events = []
    for second in range(start, stop + 1):
        events.extend(engine.process(frame, t=second))
    return events


def test_stationary_observations_keep_separate_120_and_60_seconds(scene):
    events = observe(scene, 0, 180)
    assert [(e["type"], e.get("id")) for e in events] == [("detected", 1), ("fixed", 1)]
    row = db.query("SELECT detected_t, fixed_t FROM violations")[0]
    assert row == {"detected_t": 120.0, "fixed_t": 180.0}


def test_event_finalization_and_notification_queue_are_atomic(scene, monkeypatch):
    from backend.app.notify import outbox
    observe(scene, 0, 179)
    def reject_queue(*args, **kwargs):
        raise RuntimeError("synthetic queue failure")
    monkeypatch.setattr(outbox, "enqueue", reject_queue)
    with pytest.raises(RuntimeError, match="synthetic queue failure"):
        scene[0].process(scene[3], t=180)
    assert db.query("SELECT status,fixed_t FROM violations") == [{"status": "detected", "fixed_t": None}]
    assert db.query("SELECT * FROM notification_jobs") == []


def test_slow_moving_car_never_accumulates_a_stationary_dwell(scene):
    engine, detector, _, frame, _ = scene
    events = []
    for k in range(1501):
        detector.box = (100 + k * .5, 300, 200 + k * .5, 400)
        events.extend(engine.process(frame, t=k / 5))
    assert events == []
    assert db.query("SELECT * FROM violations") == []


def test_a_long_unobserved_gap_cannot_count_towards_dwell(scene):
    engine, _, _, frame, _ = scene
    observe(scene, 0, 20)
    assert engine.process(frame, t=121) == []
    assert db.query("SELECT * FROM violations") == []


def test_one_missing_detection_does_not_transfer_plate_or_timer(scene):
    engine, detector, reader, frame, _ = scene
    observe(scene, 0, 119)
    detector.box = None
    engine.process(frame, t=120)
    detector.box = (100, 300, 200, 400)
    reader.plate = None
    assert engine.process(frame, t=121) == []
    assert db.query("SELECT * FROM violations") == []
    assert all(engine.voter.result(tid)[0] is None for tid in engine._last_seen)
    observe(scene, 122, 301)
    row = db.query("SELECT plate, detected_t, fixed_t FROM violations")[0]
    assert row == {"plate": "", "detected_t": 241.0, "fixed_t": 301.0}


def test_interruption_after_detection_requires_review_not_fix_or_cure(scene):
    engine, detector, _, frame, _ = scene
    observe(scene, 0, 120)
    detector.box = None
    events = engine.process(frame, t=121)
    assert not any(e["type"] in {"fixed", "cured"} for e in events)
    row = db.query("SELECT status, fixed_t, cleared_t FROM violations")[0]
    assert row == {"status": "review", "fixed_t": None, "cleared_t": None}
    detector.box = (100, 300, 200, 400)
    observe(scene, 122, 400)
    assert len(db.query("SELECT * FROM violations")) == 1
    assert db.query("SELECT status FROM violations")[0]["status"] == "review"


def test_single_frame_jitter_does_not_cure_or_duplicate(scene):
    _, detector, _, _, _ = scene
    observe(scene, 0, 120)
    detector.box = (107, 300, 207, 400)
    events = observe(scene, 121, 121)
    detector.box = (100, 300, 200, 400)
    events += observe(scene, 122, 400)
    assert [e["type"] for e in events] == ["fixed"]
    assert len(db.query("SELECT * FROM violations")) == 1


def test_missing_frames_after_fixed_do_not_create_duplicate_card(scene):
    _, detector, _, _, _ = scene
    observe(scene, 0, 180)
    detector.box = None
    observe(scene, 181, 200)
    detector.box = (100, 300, 200, 400)
    observe(scene, 201, 500)
    assert len(db.query("SELECT * FROM violations")) == 1
    assert db.query("SELECT status FROM violations")[0]["status"] == "fixed"


def test_worker_restart_does_not_create_second_card_for_ambiguous_same_vehicle(scene, monkeypatch):
    engine, detector, reader, frame, zones = scene
    observe(scene, 0, 180)
    replacement = VisionEngine("TEST", "yellow_line", zones, detector=detector, recognizer=reader)
    for second in range(181, 500):
        replacement.process(frame, t=second)
    assert len(db.query("SELECT * FROM violations")) == 1


def test_temporal_votes_are_bounded_and_recent_plate_can_replace_stale_votes():
    voter = TemporalVoter()
    for _ in range(2000):
        voter.observe(1, "689 BAK 20", .95)
    assert len(voter._records[1].votes) <= 60
    for _ in range(60):
        voter.observe(1, "123 ABC 20", .95)
    assert voter.result(1)[0] == "123 ABC 20"


def test_different_visible_plate_cannot_inherit_existing_stop_timer(scene):
    _, _, reader, _, _ = scene
    observe(scene, 0, 119)
    reader.plate = "123 ABC 20"
    observe(scene, 120, 130)
    assert db.query("SELECT * FROM violations") == []
    observe(scene, 131, 310)
    rows = db.query("SELECT plate, detected_t, fixed_t FROM violations")
    assert len(rows) == 1
    assert rows[0]["plate"] == "123 ABC 20"
    assert rows[0]["detected_t"] >= 240
    assert rows[0]["fixed_t"] - rows[0]["detected_t"] == 60


def test_admin_dismissal_is_not_overwritten_by_active_track(scene):
    _, _, _, _, _ = scene
    observe(scene, 0, 120)
    db.update("violations", 1, {"status": "dismissed", "review_reason": "operator_decision"})
    db.conn().execute("DELETE FROM episode_guards WHERE violation_id=1")
    db.conn().commit()
    observe(scene, 121, 180)
    assert db.query("SELECT status, fixed_t FROM violations WHERE id=1")[0] == {
        "status": "dismissed", "fixed_t": None}


@pytest.mark.parametrize("readable", [True, False])
def test_legacy_unresolved_card_without_guard_is_not_recreated(scene, monkeypatch, readable):
    engine, detector, reader, frame, zones = scene
    observe(scene, 0, 180)
    db.conn().execute("DELETE FROM episode_guards")
    db.conn().commit()
    if not readable:
        reader.plate = None
    replacement = VisionEngine("TEST", "yellow_line", zones, detector=detector, recognizer=reader)
    for second in range(181, 500):
        replacement.process(frame, t=second)
    assert len(db.query("SELECT * FROM violations")) == 1


def test_observed_exit_releases_a_guard_for_a_later_stop(scene):
    engine, detector, reader, frame, zones = scene
    observe(scene, 0, 180)
    detector.box = None
    observe(scene, 181, 181)
    detector.box = (100, 300, 200, 400)
    observe(scene, 182, 190)
    # A visible overlapping trajectory out of the zone, not disappearance.
    for t, shift in enumerate(range(20, 141, 20), 191):
        detector.box = (100 - shift, 300, 200 - shift, 400)
        # Keep boxes valid while the centroid crosses the zone's left boundary.
        detector.box = (max(0, detector.box[0]), 300, max(1, detector.box[2]), 400)
        engine.process(frame, t=t)
    observe(scene, 198, 200)
    assert db.query("SELECT * FROM episode_guards WHERE released_t IS NULL") == []


def test_lost_parking_is_review_without_a_fee_or_fabricated_exit(monkeypatch):
    detector, reader = Detector(), Reader()
    zones = ZoneSet([Zone("p", "Paid", "paid", [[0,0],[1,0],[1,1],[0,1]], "TEST")])
    engine = VisionEngine("TEST", "parking", zones, detector=detector, recognizer=reader)
    monkeypatch.setattr(engine, "_save_frame", lambda *args: "entry.jpg")
    frame = np.zeros((720,1280,3), dtype=np.uint8)
    engine.process(frame, t=0)
    detector.box = None
    engine.process(frame, t=1)
    row = db.query("SELECT status, exit_t, amount, shot_in, shot_out, sent FROM parkings")[0]
    assert row == {"status": "review", "exit_t": None, "amount": None,
                   "shot_in": "entry.jpg", "shot_out": None, "sent": 0}


def test_long_lived_tracker_state_is_pruned_after_departure(scene):
    engine, detector, _, frame, _ = scene
    for t in range(100):
        detector.box = None if t % 2 else (100,300,200,400)
        engine.process(frame, t=t)
    assert engine._last_seen == {}
    assert engine._vstates == {}
    assert engine.voter._records == {}


def test_invalid_or_non_monotonic_times_fail_before_creating_cards(scene):
    engine, _, _, frame, _ = scene
    engine.process(frame, t=10)
    for timestamp in (10, 9, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            engine.process(frame, t=timestamp)
    assert db.query("SELECT * FROM violations") == []


def test_long_observation_gap_after_detection_never_fixes_a_card(scene):
    engine, _, _, frame, _ = scene
    observe(scene, 0, 120)
    events = engine.process(frame, t=200)
    assert [event["type"] for event in events] == ["review"]
    row = db.query("SELECT status, review_reason, fixed_t FROM violations")[0]
    assert row == {"status": "review", "review_reason": "observation_gap", "fixed_t": None}


def test_sustained_motion_inside_zone_during_grace_goes_to_review(scene):
    _, detector, _, _, _ = scene
    observe(scene, 0, 120)
    detector.box = (120, 300, 220, 400)
    events = observe(scene, 121, 190)
    assert not any(event["type"] in {"cured", "fixed"} for event in events)
    row = db.query("SELECT status, review_reason FROM violations")[0]
    assert row == {"status": "review", "review_reason": "movement_during_cure_interval"}


def test_detection_and_guard_are_created_atomically(scene):
    import sqlite3
    engine, _, _, frame, _ = scene
    observe(scene, 0, 119)
    db.conn().execute("CREATE TRIGGER reject_guard BEFORE INSERT ON episode_guards "
                      "BEGIN SELECT RAISE(ABORT, 'synthetic guard failure'); END")
    db.conn().commit()
    with pytest.raises(sqlite3.IntegrityError):
        engine.process(frame, t=120)
    assert db.query("SELECT * FROM violations") == []


def test_restart_after_observed_departure_does_not_reconstruct_old_guard(scene, monkeypatch):
    engine, detector, reader, frame, zones = scene
    observe(scene, 0, 180)
    for t, shift in enumerate(range(20, 141, 20), 181):
        detector.box = (max(0, 100-shift), 300, 200-shift, 400)
        engine.process(frame, t=t)
    observe(scene, 188, 190)
    assert db.query("SELECT * FROM episode_guards WHERE released_t IS NULL") == []
    detector.box = (100,300,200,400)
    replacement = VisionEngine("TEST", "yellow_line", zones, detector=detector, recognizer=reader)
    for second in range(191, 372):
        replacement.process(frame, t=second)
    assert len(db.query("SELECT * FROM violations")) == 2


@pytest.mark.parametrize("damage", ["missing_detect", "missing_fix", "corrupt_detect", "corrupt_fix"])
def test_invalid_evidence_pair_requires_review_without_notification(scene, monkeypatch, damage):
    from pathlib import Path
    engine, _, _, _, _ = scene
    notified = []
    monkeypatch.setattr(engine, "_notify_violation", lambda *args: notified.append(args))
    observe(scene, 0, 120)
    row = db.query("SELECT * FROM violations")[0]
    if damage == "missing_detect":
        Path(row["shot_detect"]).unlink()
    elif damage == "corrupt_detect":
        Path(row["shot_detect"]).write_bytes(b"\xff\xd8\xff")
    elif damage == "missing_fix":
        monkeypatch.setattr(engine, "_save_frame", lambda *args: "")
    else:
        def corrupt(frame, tag):
            path = Path(engine.frames_dir) / "bad-fix.jpg"
            path.write_bytes(b"\xff\xd8\xff")
            return str(path)
        monkeypatch.setattr(engine, "_save_frame", corrupt)
    observe(scene, 121, 180)
    row = db.query("SELECT status, review_reason, fixed_t FROM violations")[0]
    assert row == {"status": "review", "review_reason": "evidence_missing", "fixed_t": None}
    assert notified == []
    assert len(db.query("SELECT * FROM episode_guards WHERE released_t IS NULL")) == 1
