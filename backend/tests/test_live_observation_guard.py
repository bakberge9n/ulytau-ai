"""A stream that fails during inference must not finalize an event or a fee."""
from types import SimpleNamespace
import sys

import numpy as np
import pytest

from backend import worker
from backend.app import config, db, runtime
from backend.app.live_capture import CapturedFrame, LiveCaptureError
from backend.app.pipeline.alpr import PlateReading
from backend.app.pipeline.detector import Detection
from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.zones import Zone, ZoneSet


class Detector:
    available = True
    box = (30, 30, 70, 70)

    def detect(self, frame):
        return [Detection('car', .98, self.box)]


class Recognizer:
    available = True

    def read(self, crop):
        return PlateReading('123 ABC 20', '123 ABC 20', .99, valid_kz=True)


def make_engine(role):
    camera_id = 'CAM-01' if role == 'yellow_line' else 'CAM-02'
    zone = Zone('lab', 'Test zone', 'forbidden' if role == 'yellow_line' else 'paid',
                [[.2, .2], [.8, .2], [.8, .8], [.2, .8]], camera_id)
    return VisionEngine(camera_id, role, ZoneSet([zone]), detector=Detector(), recognizer=Recognizer())


@pytest.mark.parametrize('fails_during', ['detector', 'ocr', 'evidence'])
def test_stale_inflight_frame_cannot_finalize_yellow_line(fails_during, monkeypatch):
    cfg = config.load()
    cfg['yellow_line'].update(threshold_n_sec=2, cure_sec=2)
    config.save(cfg)
    engine = make_engine('yellow_line')
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    for timestamp in range(4):
        engine.process(frame, t=timestamp)
    assert db.query('SELECT status FROM violations') == [{'status': 'detected'}]
    unavailable = []

    def guard():
        if unavailable:
            raise LiveCaptureError('stale_frame')

    obj, name = ((engine.detector, 'detect') if fails_during == 'detector'
                 else (engine.recognizer, 'read') if fails_during == 'ocr'
                 else (engine, '_save_frame'))
    original = getattr(obj, name)

    def finish_after_expiry(*args, **kwargs):
        result = original(*args, **kwargs)
        unavailable.append(True)
        return result

    monkeypatch.setattr(obj, name, finish_after_expiry)
    with pytest.raises(LiveCaptureError, match='stale_frame'):
        engine.process(frame, t=4, observation_guard=guard)
    # The worker's finally block performs this invalidation on the same thread.
    engine.invalidate('stale_frame')
    assert db.query('SELECT status,fixed_t,review_reason FROM violations') == [
        {'status': 'review', 'fixed_t': None, 'review_reason': 'stale_frame'}]
    assert db.query('SELECT COUNT(*) n FROM notification_jobs')[0]['n'] == 0


@pytest.mark.parametrize('fails_during', ['ocr', 'evidence'])
def test_disconnect_during_parking_exit_does_not_create_fee(fails_during, monkeypatch):
    engine = make_engine('parking')
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    engine.detector.box = (30, 50, 70, 90)
    engine.process(frame, t=0)  # Observed outside.
    engine.detector.box = (30, 30, 70, 70)
    for timestamp in range(1, 5):
        engine.process(frame, t=timestamp)
    assert db.query('SELECT status FROM parkings') == [{'status': 'open'}]
    engine.detector.box = (30, 50, 70, 90)
    engine.process(frame, t=5)  # First outside observation; not yet confirmed exit.
    unavailable = []

    def guard():
        if unavailable:
            raise LiveCaptureError('stream_interrupted')

    obj, name = (engine.recognizer, 'read') if fails_during == 'ocr' else (engine, '_save_frame')
    original = getattr(obj, name)

    def finish_after_disconnect(*args, **kwargs):
        result = original(*args, **kwargs)
        unavailable.append(True)
        return result

    monkeypatch.setattr(obj, name, finish_after_disconnect)
    with pytest.raises(LiveCaptureError, match='stream_interrupted'):
        engine.process(frame, t=6, observation_guard=guard)
    engine.invalidate('stream_interrupted')
    assert db.query('SELECT status,amount,exit_t,review_reason FROM parkings') == [
        {'status': 'review', 'amount': None, 'exit_t': None, 'review_reason': 'stream_interrupted'}]
    assert db.query('SELECT COUNT(*) n FROM notification_jobs')[0]['n'] == 0


def test_fresh_observations_still_complete_legitimate_flow():
    cfg = config.load()
    cfg['yellow_line'].update(threshold_n_sec=2, cure_sec=2)
    config.save(cfg)
    engine = make_engine('yellow_line')
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    for timestamp in range(5):
        engine.process(frame, t=timestamp, observation_guard=lambda: None)
    assert db.query('SELECT status,fixed_t,gate FROM violations') == [
        {'status': 'fixed', 'fixed_t': 4, 'gate': 'auto'}]


def test_worker_uses_capture_time_instead_of_later_processing_wall_time(monkeypatch):
    seen = []
    invalidations = []
    packet = CapturedFrame(7, object(), 500.25)

    class Reader:
        used = False

        def __init__(self, cap):
            self.cap = cap

        def start(self):
            return self

        def next_frame(self, **kwargs):
            if self.used:
                raise LiveCaptureError('stream_interrupted')
            self.used = True
            return packet

        def assert_fresh(self, current, **kwargs):
            assert current is packet

        def metrics(self):
            return {'capture_state': 'running', 'dropped_frames': 6}

        def close(self):
            return True

    def process(frame, t, *, observation_guard):
        observation_guard()
        seen.append(t)
        return []

    engine = SimpleNamespace(detector=SimpleNamespace(available=True, warmup=lambda: None),
        recognizer=SimpleNamespace(available=False), process=process,
        invalidate=lambda reason: invalidations.append(reason))
    cap = SimpleNamespace(isOpened=lambda: True, get=lambda prop: 30)
    monkeypatch.setitem(sys.modules, 'cv2', SimpleNamespace(
        VideoCapture=lambda source: cap, CAP_PROP_FPS=1, CAP_PROP_POS_MSEC=2))
    ticks = iter([500] + [501] * 20)
    monkeypatch.setattr(worker, 'time', SimpleNamespace(time=lambda: 1_800_000_000,
                                                       monotonic=lambda: next(ticks)))
    monkeypatch.setattr(worker, 'LatestFrameCapture', Reader)
    monkeypatch.setattr(worker, 'VisionEngine', lambda *args: engine)
    monkeypatch.setattr(runtime, 'write_preview', lambda *args: True)
    with pytest.raises(SystemExit) as caught:
        worker.run('CAM-01', 'rtsp://camera.invalid/live')
    assert caught.value.code == 5
    assert seen == [1_800_000_000.25]
    assert invalidations == ['stream_interrupted']
    status = runtime.read_statuses()['CAM-01']
    assert status['dropped_frames'] == 6
    assert status['source_kind'] == 'live'
