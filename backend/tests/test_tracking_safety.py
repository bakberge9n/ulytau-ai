"""Continuous synthetic observations, never real cameras or notifications."""
import json
from io import BytesIO

import numpy as np
import pytest

from backend.app import db
from backend.app.notify import channels, outbox
from backend.app.notify.channels import send_telegram as real_send_telegram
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


def test_zone_threshold_round_trip_and_worker_use_inherited_grace(scene):
    from fastapi.testclient import TestClient
    from backend.app import runtime
    from backend.app.main import app
    from backend.tests.test_api import login
    from backend.worker import build_zoneset

    _, detector, reader, frame, source_zones = scene
    zone = {"id": "stop-line", "name": "Test", "kind": "forbidden",
            "camera_id": "CAM-01", "polygon": source_zones.zones[0].polygon}
    with TestClient(app) as client:
        admin, operator = login(client, "admin"), login(client)
        response = client.get("/api/settings", headers=admin)
        other_revision = runtime.camera_config_revision("CAM-02")
        all_zones = [z for z in response.json()["zones"] if z["camera_id"] != "CAM-01"] + [zone]
        headers = {**admin, "If-Match": response.headers["ETag"]}
        timed_zone = {**zone, "threshold_n_sec": 3}
        assert client.put("/api/settings", headers=operator, json={"zones": [timed_zone]}).status_code == 403
        for invalid in (0, True, 2.5, 86401):
            payload = {"zones": [{**zone, "threshold_n_sec": invalid}]}
            assert client.put("/api/settings", headers=headers, json=payload).status_code == 422
        assert client.put("/api/settings", headers=headers, json={"zones": [{**timed_zone, "kind": "paid"}]}).status_code == 422
        updated = client.put("/api/settings", headers=headers, json={"zones": all_zones[:-1] + [timed_zone]})
        assert updated.status_code == 200 and updated.json()["affected_cameras"] == ["CAM-01"]
        assert runtime.camera_config_revision("CAM-02") == other_revision
        persisted = client.get("/api/settings", headers=operator).json()["zones"][-1]
        assert persisted == timed_zone
        zones = build_zoneset()
        engine = VisionEngine("CAM-01", "yellow_line", zones, detector=detector, recognizer=reader)
        camera_scene = (engine, detector, reader, frame, zones)
        assert [e["type"] for e in observe(camera_scene, 0, 63)] == ["detected", "fixed"]
        assert db.query("SELECT detected_t,fixed_t FROM violations") == [{"detected_t": 3., "fixed_t": 63.}]
        cleared = client.put("/api/settings", headers={**admin, "If-Match": updated.headers["ETag"]},
                             json={"zones": all_zones})
        assert cleared.status_code == 200
        assert build_zoneset().zones[-1].threshold_n_sec is None
        assert client.get("/api/admin/cameras/CAM-01/zone-history", headers=admin).json()["items"][0]["zones"][-1] == timed_zone


def test_camera_policy_is_authorized_versioned_and_changes_only_its_detection(scene):
    from fastapi.testclient import TestClient
    from backend.app import runtime
    from backend.app.main import app
    from backend.tests.test_api import login

    _, detector, reader, frame, source_zones = scene
    zones = ZoneSet([Zone("cam-01-zone", "Test", "forbidden", source_zones.zones[0].polygon, "CAM-01")])
    endpoint = "/api/admin/cameras/CAM-01/yellow-policy"
    with TestClient(app) as client:
        admin, operator = login(client, "admin"), login(client)
        old_revision = runtime.camera_config_revision("CAM-01")
        other_revision = runtime.camera_config_revision("CAM-02")
        original = client.get(endpoint, headers=admin)
        headers = {**admin, "If-Match": original.headers["ETag"]}
        assert original.json()["effective"]["threshold_n_sec"] == 120
        assert client.put(endpoint, headers=operator, json={"threshold_n_sec": 3}).status_code == 403
        assert client.put(endpoint, headers=headers, json={"threshold_n_sec": 0}).status_code == 422
        response = client.put(endpoint, headers=headers, json={"threshold_n_sec": 3, "cure_sec": 5})
        assert response.status_code == 200 and response.json()["affected_cameras"] == ["CAM-01"]
        assert runtime.camera_config_revision("CAM-01") != old_revision
        assert runtime.camera_config_revision("CAM-02") == other_revision
        assert client.put(endpoint, headers=headers, json={}).status_code == 412
        assert client.get(endpoint, headers=admin).json()["history"][0]["after"] == {"threshold_n_sec": 3, "cure_sec": 5}
        engine = VisionEngine("CAM-01", "yellow_line", zones, detector=detector, recognizer=reader)
        camera_scene = (engine, detector, reader, frame, zones)
        assert [event["type"] for event in observe(camera_scene, 0, 7)] == ["detected"]
        assert [event["type"] for event in observe(camera_scene, 8, 9)] == ["fixed"]
        assert db.query("SELECT detected_t, fixed_t FROM violations") == [{"detected_t": 3.0, "fixed_t": 8.0}]
        cleared = client.put(endpoint, headers={**admin, "If-Match": response.headers["ETag"]}, json={})
        assert cleared.json()["effective"]["cure_sec"] == 60
        assert runtime.camera_config_revision("CAM-01") == old_revision


def test_shortened_timing_queues_one_telegram_photo_only_at_fixation(scene, app_state, monkeypatch):
    app_state.settings["yellow_line"].update(threshold_n_sec=10, cure_sec=5)
    app_state.settings["notifications"] = {
        "telegram_enabled": True,
        "telegram_bot_token": "123456789:" + "A" * 35,
        "recipients": {"telegram": [
            {"id": "fixture-route", "target": "421001", "topics": ["violations"], "enabled": True}
        ]},
    }
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://guard.example.org")
    requests = []

    def accept(request, timeout):
        requests.append(request)
        return BytesIO(b'{"ok":true,"result":{"message_id":1}}')

    monkeypatch.setattr(channels.urllib.request, "urlopen", accept)
    monkeypatch.setattr(channels, "send_telegram", real_send_telegram)

    assert [event["type"] for event in observe(scene, 0, 14)] == ["detected"]
    assert db.query("SELECT * FROM notification_jobs") == []
    assert [event["type"] for event in observe(scene, 15, 18)] == ["fixed"]
    assert db.query("SELECT detected_t, fixed_t FROM violations") == [{"detected_t": 10.0, "fixed_t": 15.0}]
    assert db.query("SELECT status FROM notification_jobs") == [{"status": "pending"}]
    assert outbox.process_due() == 1
    assert outbox.process_due() == 0
    assert db.query("SELECT status FROM notification_jobs") == [{"status": "delivered"}]
    request, = requests
    assert request.full_url.endswith("/sendPhoto")
    assert "Материалы жёлтой линии".encode("utf-8") in request.data
    assert b"https://guard.example.org/#/violations/1" in request.data
    assert b"\xff\xd8" in request.data


def test_driving_out_during_grace_records_cure_and_observed_departure(scene):
    engine, detector, _, frame, _ = scene
    observe(scene, 0, 140)
    events = []
    for t, shift in enumerate(range(20, 141, 20), 141):
        detector.box = (max(0, 100 - shift), 300, 200 - shift, 400)
        events += engine.process(frame, t=t)
    events += observe(scene, 148, 181)
    assert [event["type"] for event in events] == ["cured"]
    row = db.query("SELECT status,first_in_zone_t,cleared_t,departed_t,fixed_t FROM violations")[0]
    assert row == {"status": "cured", "first_in_zone_t": 0, "cleared_t": 148,
                   "departed_t": 147, "fixed_t": None}
    assert db.query("SELECT * FROM notification_jobs") == []
    assert db.query("SELECT state,violation_id,first_seen_t,departed_t,exit_frame_t FROM zone_visits") == [
        {'state': 'departed', 'violation_id': 1, 'first_seen_t': 0, 'departed_t': 147, 'exit_frame_t': 148}]


def test_passage_without_violation_archives_protected_frames_and_duration(scene):
    from backend.app import evidence

    engine, detector, reader, frame, _ = scene
    reader.plate = None
    observe(scene, 0, 10)
    for t, shift in enumerate(range(20, 141, 20), 11):
        detector.box = (max(0, 100 - shift), 300, 200 - shift, 400)
        engine.process(frame, t=t)
    observe(scene, 18, 21)
    visit, = db.query('SELECT * FROM zone_visits')
    assert (visit['first_seen_t'], visit['departed_t'], visit['exit_frame_t']) == (0, 17, 18)
    assert (visit['state'], visit['violation_id'], visit['plate_valid']) == ('departed', None, 0)
    assert visit['shot_in'] != visit['shot_out']
    assert all(evidence.read_jpeg(visit[key]).startswith(b'\xff\xd8') for key in ('shot_in', 'shot_out'))
    assert db.query('SELECT * FROM violations') == []
    assert db.query('SELECT * FROM notification_jobs') == []


def test_archive_records_lost_track_without_manufacturing_an_exit(scene):
    _, detector, _, _, _ = scene
    observe(scene, 0, 5)
    detector.box = None
    observe(scene, 6, 7)
    assert db.query('SELECT state,departed_t,shot_out,interruption_reason FROM zone_visits') == [
        {'state': 'interrupted', 'departed_t': None, 'shot_out': None, 'interruption_reason': 'track_lost'}]


def test_archive_reuses_one_frame_per_observation_and_preserves_a_late_plate(scene, monkeypatch):
    from types import SimpleNamespace

    engine, detector, reader, _, _ = scene
    other = (500, 300, 600, 400)
    monkeypatch.setattr(detector, 'detect', lambda frame: [
        SimpleNamespace(xyxy=box) for box in (detector.box, other)])
    reader.plate = None
    observe(scene, 0, 0)
    shots = db.query('SELECT shot_in FROM zone_visits ORDER BY id')
    assert len(shots) == 2 and shots[0]['shot_in'] == shots[1]['shot_in']
    reader.plate = '689 BAK 20'
    observe(scene, 1, 4)
    assert db.query('SELECT plate,plate_valid FROM zone_visits ORDER BY id') == [
        {'plate': '689 BAK 20', 'plate_valid': 1}, {'plate': '689 BAK 20', 'plate_valid': 1}]


def test_unrelated_vehicles_outside_the_zone_do_not_use_ocr_budget(scene, monkeypatch):
    engine, detector, reader, frame, _ = scene
    engine.zoneset = ZoneSet([Zone('z', 'Test zone', 'forbidden',
                              [[.11, .1], [.8, .1], [.8, .9], [.11, .9]], 'TEST')])
    distractor = (1050, 300, 1240, 400)
    monkeypatch.setattr(detector, 'detect', lambda frame: [
        Detection('car', .99, box) for box in (distractor, detector.box) if box is not None])
    reads = []
    read = reader.read

    def account_for_read(crop):
        reads.append(crop.shape[1])
        return read(crop)

    monkeypatch.setattr(reader, 'read', account_for_read)
    detector.box = None
    engine.process(frame, t=0)
    assert reads == []
    detector.box = (100, 300, 200, 400)
    observe(scene, 1, 3)
    detector.box = (80, 300, 180, 400)
    observe(scene, 4, 6)
    assert reads == [100] * 5
    assert db.query('SELECT state,plate,first_seen_t,departed_t FROM zone_visits') == [
        {'state': 'departed', 'plate': '689 BAK 20', 'first_seen_t': 1, 'departed_t': 4}]
    reader.plate = None
    detector.box = (100, 300, 200, 400)
    observe(scene, 7, 8)
    assert db.query('SELECT plate,plate_valid,state FROM zone_visits ORDER BY id') == [
        {'plate': '689 BAK 20', 'plate_valid': 1, 'state': 'departed'},
        {'plate': '', 'plate_valid': 0, 'state': 'observing'}]


@pytest.mark.parametrize('owner_lost', [False, True])
def test_an_outside_neighbor_does_not_prove_the_guarded_vehicle_departed(scene, monkeypatch, owner_lost):
    engine, detector, reader, _, _ = scene
    engine.zoneset = ZoneSet([Zone('z', 'Test zone', 'forbidden',
                              [[.11, .1], [.8, .1], [.8, .9], [.11, .9]], 'TEST')])
    owner_box = (100, 300, 220, 400)
    monkeypatch.setattr(detector, 'detect', lambda frame: [
        Detection('car', .99, box) for box in ((5, 300, 265, 400), owner_box) if box is not None])

    def different_plates(crop):
        plate = '689 BAK 20' if crop.shape[1] == 120 else '123 XYZ 20'
        return PlateReading(plate, plate, .95)

    monkeypatch.setattr(reader, 'read', different_plates)
    events = observe(scene, 0, 120)
    if owner_lost:
        owner_box = None
    events += observe(scene, 121, 180)
    expected = 'review' if owner_lost else 'fixed'
    assert [(event['type'], event['id']) for event in events] == [('detected', 1), (expected, 1)]
    assert db.query('SELECT violation_id,released_t FROM episode_guards') == [
        {'violation_id': 1, 'released_t': None}]


@pytest.mark.parametrize("outside_t, expected", [(179.75, "cured"), (180.25, "review")])
def test_departure_uses_first_confirmed_outside_time(scene, outside_t, expected):
    engine, detector, _, frame, _ = scene
    engine.zoneset = ZoneSet([Zone("z", "Test zone", "forbidden",
                              [[.11, .1], [.8, .1], [.8, .9], [.11, .9]], "TEST")])
    observe(scene, 0, 179)
    detector.box = (80, 300, 180, 400)
    assert engine.process(frame, t=outside_t) == []
    assert [event["type"] for event in engine.process(frame, t=outside_t + 1)] == [expected]
    row = db.query("SELECT status,departed_t,cleared_t,fixed_t,review_reason FROM violations")[0]
    assert row == {"status": expected, "departed_t": outside_t, "fixed_t": None,
                   "cleared_t": outside_t + 1 if expected == "cured" else None,
                   "review_reason": "" if expected == "cured" else "departure_after_unobserved_deadline"}
    assert db.query("SELECT * FROM episode_guards WHERE released_t IS NULL") == []
    assert db.query("SELECT * FROM notification_jobs") == []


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
    assert len(db.query("SELECT id FROM violations")) == 1
    visits = db.query("SELECT state, violation_id, departed_t, shot_out FROM zone_visits ORDER BY id")
    assert len(visits) == 2
    assert visits[0] == {"state": "interrupted", "violation_id": 1, "departed_t": None, "shot_out": None}
    assert visits[1]["state"] == "departed"
    assert visits[1]["violation_id"] is None
    assert visits[1]["departed_t"] is not None and visits[1]["shot_out"]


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
