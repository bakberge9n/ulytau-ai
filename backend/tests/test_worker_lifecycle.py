"""Lifecycle checks with in-memory frames; no models, streams or notifications."""
import json
import sys
from types import SimpleNamespace

import pytest

from backend import worker
from backend.app import config


class FakeEngine:
    def __init__(self, *args):
        self.detector = SimpleNamespace(available=True, warmup=lambda: None)
        self.recognizer = SimpleNamespace(available=False)
        self.stats = SimpleNamespace(frames=0, vehicles_seen=0, plates_read=0)
        self.invalidations = []

    def process(self, frame, t, *, observation_guard=None):
        if observation_guard is not None:
            observation_guard()
        self.stats.frames += 1
        return []

    def invalidate(self, reason, t=None):
        self.invalidations.append(reason)
        return []


@pytest.fixture
def fake_run(monkeypatch, app_state):
    cfg = app_state.settings
    cfg['cameras'][0]['stream_url'] = 'rtsp://private-user:private-password@camera.invalid/stream'
    config.save(cfg)
    engine = FakeEngine()
    opened = []

    class Capture:
        index = 0
        released = False

        def isOpened(self):
            return True

        def get(self, prop):
            return 5 if prop == 1 else self.index * 200

        def read(self):
            self.index += 1
            return (True, object()) if self.index <= 2 else (False, None)

        def release(self):
            self.released = True

    cap = Capture()

    def open_capture(source, *args):
        opened.append(source)
        return cap

    monkeypatch.setitem(sys.modules, 'cv2', SimpleNamespace(
        VideoCapture=open_capture, CAP_PROP_FPS=1, CAP_PROP_POS_MSEC=2))
    monkeypatch.setattr(worker, 'VisionEngine', lambda *args: engine)
    return SimpleNamespace(engine=engine, cap=cap, opened=opened)


def test_live_interruption_fails_for_supervisor_and_invalidates(fake_run):
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', 'rtsp://camera.invalid/stream', 'yellow_line')
    assert exc.value.code == 5
    assert fake_run.cap.released
    assert 'stream_interrupted' in fake_run.engine.invalidations
    from backend.app import runtime
    status = runtime.read_statuses()['CAM-01']
    assert 0 <= status['submitted_frames'] == status['analyzed_frames'] <= status['received_frames']
    assert status['analysis_errors'] == 0


@pytest.mark.parametrize('supports_decoder_threads', [False, True])
def test_live_ffmpeg_open_options(fake_run, monkeypatch, supports_decoder_threads):
    cv2 = sys.modules['cv2']
    cv2.CAP_FFMPEG, cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, cv2.CAP_PROP_READ_TIMEOUT_MSEC = 100, 101, 102
    if supports_decoder_threads:
        cv2.CAP_PROP_N_THREADS = 103
    calls = []

    def open_capture(source, backend, options):
        calls.append((backend, options))
        return fake_run.cap

    monkeypatch.setattr(cv2, 'VideoCapture', open_capture)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01')
    assert exc.value.code == 5
    timeout = worker.LIVE_CAPTURE_IO_TIMEOUT_SEC * 1000
    expected = [101, timeout, 102, timeout]
    if supports_decoder_threads:
        expected.extend((103, 2))
    assert calls == [(100, expected)]


def test_worker_can_read_source_and_role_from_camera_config(fake_run, caplog):
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01')
    assert exc.value.code == 5
    assert fake_run.opened == ['rtsp://private-user:private-password@camera.invalid/stream']
    assert 'private-password' not in caplog.text
    assert 'private-user' not in caplog.text


def test_live_worker_warms_detector_before_opening_video_and_without_processing_observations(fake_run):
    called = []

    def warmup():
        assert not fake_run.opened
        assert fake_run.engine.stats.frames == 0
        called.append('warmed')

    fake_run.engine.detector.warmup = warmup
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01')
    assert exc.value.code == 5  # The synthetic capture ends after two frames.
    assert called == ['warmed'] and len(fake_run.opened) == 1


def test_live_worker_waits_for_first_frame_without_extending_steady_freshness(fake_run, monkeypatch):
    requests = []

    def next_frame(**options):
        requests.append(options)
        if len(requests) == 1:
            return SimpleNamespace(sequence=1, received_monotonic=worker.time.monotonic(), frame=object())
        raise worker.LiveCaptureError('stale_frame')

    reader = SimpleNamespace(next_frame=next_frame, metrics=lambda: {'capture_state': 'running'},
                             assert_fresh=lambda *args, **kwargs: None, close=lambda: True)
    monkeypatch.setattr(worker, 'LatestFrameCapture', lambda capture: SimpleNamespace(start=lambda: reader))
    monkeypatch.setattr(worker.runtime, 'write_preview', lambda *args: True)

    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01')
    assert exc.value.code == 5
    assert [(item['after_sequence'], item['max_age'], item['timeout']) for item in requests] == [
        (0, 2, 10), (1, 2, 2),
    ]
    assert fake_run.engine.stats.frames == 1


def test_continuous_preview_does_not_save_a_frame_after_the_source_changes(fake_run, monkeypatch):
    saved = []

    def next_frame(**options):
        changed = config.raw_settings()
        changed['cameras'][0]['stream_url'] = 'rtsp://replacement.invalid/stream'
        config.save(changed)
        return SimpleNamespace(sequence=1, received_monotonic=worker.time.monotonic(), frame=object())

    reader = SimpleNamespace(next_frame=next_frame, metrics=lambda: {'capture_state': 'running'}, close=lambda: True)
    monkeypatch.setattr(worker, 'LatestFrameCapture', lambda capture: SimpleNamespace(start=lambda: reader))
    monkeypatch.setattr(worker.runtime, 'write_preview', lambda *args: saved.append(args) or True)

    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', preview_only=True)
    assert exc.value.code == 6
    assert saved == []


def test_change_between_source_resolution_and_start_cannot_certify_old_source(fake_run, monkeypatch):
    from backend.app import runtime
    original = worker.resolve_camera
    def resolve_then_change(*args, **kwargs):
        resolved = original(*args, **kwargs)
        changed = config.raw_settings()
        changed['cameras'][0]['stream_url'] = 'rtsp://new-camera.invalid/stream'
        config.save(changed)
        return resolved
    monkeypatch.setattr(worker, 'resolve_camera', resolve_then_change)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01')
    assert exc.value.code == 6
    assert fake_run.opened == []
    assert fake_run.engine.stats.frames == 0
    assert runtime.read_statuses()['CAM-01']['state'] == 'config_changed'


def test_unknown_camera_fails_before_models_or_source(monkeypatch):
    called = []
    monkeypatch.setattr(worker, 'VisionEngine', lambda *args: called.append('model'))
    with pytest.raises(ValueError, match='camera|камер'):
        worker.run('missing', 'local.mp4', 'yellow_line')
    assert called == []


def test_live_only_worker_rejects_file_before_models_or_source(fake_run):
    with pytest.raises(ValueError, match='live|поток'):
        worker.run('CAM-01', 'recording.mp4', 'yellow_line', require_live=True)
    assert fake_run.opened == []


def test_file_end_is_success_and_does_not_imply_departure(fake_run):
    worker.run('CAM-01', 'recording.mp4', 'yellow_line')
    assert fake_run.cap.released
    assert 'file_completed' in fake_run.engine.invalidations


def test_production_requires_loaded_ocr_before_camera_open(fake_run, monkeypatch):
    monkeypatch.setenv('ULYTAU_ENV', 'production')
    monkeypatch.setattr(worker.auth, 'validate_configuration', lambda: None)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01')
    assert exc.value.code == 3
    assert fake_run.opened == []


def test_production_rejects_demo_billing_acceleration(fake_run, monkeypatch):
    cfg = config.load()
    cfg['parking']['accelerated_time_factor'] = 60
    config.save(cfg)
    monkeypatch.setenv('ULYTAU_ENV', 'production')
    with pytest.raises(ValueError, match='Ускорение'):
        worker.resolve_camera('CAM-01')
    assert fake_run.opened == []


def test_status_marks_expired_worker_stale(app_state, monkeypatch):
    from backend.app import runtime
    runtime.write_status('CAM-01', 'running', frames=12, detector_ready=True, ocr_ready=False, now=100)
    rows = runtime.read_statuses(now=131, stale_after=30)
    item = rows['CAM-01']
    assert item['state'] == 'stale'
    assert item['last_state'] == 'running'
    assert item['frames'] == 12
    assert item['detector_ready'] is True
    assert item['ocr_ready'] is False


def test_duplicate_camera_worker_is_refused(app_state):
    from backend.app import runtime
    with runtime.camera_lock('CAM-01'):
        with pytest.raises(RuntimeError, match='already|уже'):
            with runtime.camera_lock('CAM-01'):
                pass


def test_configuration_change_stops_without_mixing_old_and_new_zones(fake_run, monkeypatch):
    original_process = fake_run.engine.process

    def process_and_edit(frame, t):
        result = original_process(frame, t)
        changed = config.load()
        changed['yellow_line']['threshold_n_sec'] = 130
        config.save(changed)
        return result

    monkeypatch.setattr(fake_run.engine, 'process', process_and_edit)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', 'recording.mp4', 'yellow_line')
    assert exc.value.code == 6
    assert fake_run.engine.stats.frames == 1
    assert 'config_changed' in fake_run.engine.invalidations
    from backend.app import runtime
    assert runtime.read_statuses()['CAM-01']['state'] == 'config_changed'


def test_preview_is_actual_decodable_frame_and_failed_write_keeps_previous(app_state):
    import cv2
    import numpy as np
    from backend.app import runtime
    frame = np.full((40, 80, 3), 190, dtype=np.uint8)
    assert runtime.write_preview('CAM-01', frame)
    path = runtime.snapshot_path('CAM-01')
    decoded = cv2.imread(str(path))
    assert decoded.shape == frame.shape
    assert abs(float(decoded.mean()) - 190) <= 1
    previous = path.read_bytes()
    assert not runtime.write_preview('CAM-01', None)
    assert path.read_bytes() == previous
    assert path.parent == app_state.frames / 'previews'


def test_wrong_camera_role_is_rejected_before_models(fake_run):
    with pytest.raises(ValueError, match='Роль'):
        worker.run('CAM-01', 'recording.mp4', 'parking')
    assert fake_run.opened == []


def test_empty_recording_is_not_reported_as_success(fake_run, monkeypatch):
    monkeypatch.setattr(fake_run.cap, 'read', lambda: (False, None))
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', 'recording.mp4', 'yellow_line')
    assert exc.value.code == 2
    from backend.app import runtime
    assert runtime.read_statuses()['CAM-01']['state'] == 'error'


def test_preview_configures_empty_zones_without_constructing_models_or_events(fake_run, monkeypatch):
    from backend.app import runtime
    cfg = config.load()
    cfg['zones'] = []
    config.save(cfg)
    with pytest.raises(ValueError, match='зоны'):
        worker.run('CAM-01', 'recording.mp4')
    assert fake_run.opened == []

    def forbidden_engine(*args, **kwargs):
        pytest.fail('Preview mode must not construct the event engine or models')

    monkeypatch.setattr(worker, 'VisionEngine', forbidden_engine)
    saved = []
    monkeypatch.setattr(runtime, 'write_preview', lambda camera, frame: saved.append((camera, frame)) or True)
    statuses = []
    original_write = runtime.write_status

    def record_status(camera, state, **kwargs):
        statuses.append((state, kwargs))
        return original_write(camera, state, **kwargs)

    monkeypatch.setattr(runtime, 'write_status', record_status)
    worker.run('CAM-01', 'recording.mp4', preview_only=True)
    assert saved and all(camera == 'CAM-01' for camera, _ in saved)
    assert fake_run.engine.stats.frames == 0
    assert fake_run.engine.invalidations == []
    assert fake_run.cap.released
    active = [value for state, value in statuses if state == 'preview']
    assert active and all(not item['detector_ready'] and not item['ocr_ready'] for item in active)
    assert not any(state == 'running' for state, _ in statuses)
    final = runtime.read_statuses()['CAM-01']
    assert final['state'] == 'completed'
    assert final['frames'] == 2
    assert final['detector_ready'] is False and final['ocr_ready'] is False


def test_preview_once_closes_source_after_one_frame_without_models(fake_run, monkeypatch):
    from backend.app import runtime

    written = []
    monkeypatch.setattr(runtime, 'write_preview', lambda camera, frame: written.append(camera) or True)
    monkeypatch.setattr(worker, 'VisionEngine', lambda *a, **kw: pytest.fail('Preview started event engine'))
    worker.run('CAM-01', 'recording.mp4', preview_once=True)
    assert written == ['CAM-01'] and fake_run.cap.released
    status = runtime.read_statuses()['CAM-01']
    assert status['state'] == 'completed' and status['frames'] == 1
    assert status['error_code'] == 'preview_completed'


def test_preview_write_failure_never_reports_a_ready_preview(fake_run, monkeypatch):
    from backend.app import runtime
    monkeypatch.setattr(runtime, 'write_preview', lambda *args: False)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', 'recording.mp4', preview_only=True)
    assert exc.value.code == 7
    assert fake_run.engine.stats.frames == 0
    status = runtime.read_statuses()['CAM-01']
    assert status['state'] == 'error'
    assert status['detector_ready'] is False and status['ocr_ready'] is False


def test_preview_live_interruption_is_failure_and_source_secrets_are_not_logged(fake_run, monkeypatch, caplog):
    from backend.app import runtime
    monkeypatch.setattr(runtime, 'write_preview', lambda *args: True)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', preview_only=True, require_live=True)
    assert exc.value.code == 5
    assert fake_run.engine.stats.frames == 0
    assert fake_run.engine.invalidations == []
    assert 'private-password' not in caplog.text
    assert 'private-user' not in caplog.text


def test_preview_is_exclusive_and_becomes_stale_when_heartbeat_stops(fake_run, monkeypatch):
    from backend.app import runtime
    with runtime.camera_lock('CAM-01'):
        with pytest.raises(RuntimeError, match='already'):
            worker.run('CAM-01', preview_only=True)
    assert fake_run.opened == []
    runtime.write_status('CAM-01', 'preview', frames=4, now=100)
    status = runtime.read_statuses(now=131)['CAM-01']
    assert status['state'] == 'stale'
    assert status['last_state'] == 'preview'
    assert status['detector_ready'] is False


def test_saving_initial_zones_stops_preview_before_normal_worker_can_start(fake_run, monkeypatch):
    from backend.app import runtime
    cfg = config.load()
    initial_zones = cfg['zones']
    cfg['zones'] = []
    config.save(cfg)

    def save_zone_on_preview(*args):
        changed = config.load()
        changed['zones'] = initial_zones
        config.save(changed)
        return True

    monkeypatch.setattr(runtime, 'write_preview', save_zone_on_preview)
    with pytest.raises(SystemExit) as exc:
        worker.run('CAM-01', 'recording.mp4', preview_only=True)
    assert exc.value.code == 6
    assert fake_run.engine.stats.frames == 0
    assert runtime.read_statuses()['CAM-01']['state'] == 'config_changed'
    # The exclusive lock is released even though configuration ended the mode.
    with runtime.camera_lock('CAM-01'):
        pass
