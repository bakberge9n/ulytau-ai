"""Small cross-process status and locks; contains no stream URLs or credentials."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import re
import os
from pathlib import Path
import tempfile
import threading
import time

from . import config

WORKER_STATUS_INTERVAL_SEC = 5.0
WINDOWS_REPLACE_DELAYS_SEC = (0.01, 0.025, 0.05, 0.1)

STATES = {'initializing', 'preview', 'running', 'completed', 'stopped', 'error', 'config_changed'}
ERRORS = {None, 'missing_cv', 'detector_unavailable', 'ocr_unavailable', 'source_unavailable',
          'stream_interrupted', 'invalid_clock', 'processing_failed', 'config_changed',
          'shutdown', 'file_completed', 'preview_completed', 'stale_frame', 'processing_stale_frame'}

COUNTER_FIELDS = ('received_frames', 'submitted_frames', 'analyzed_frames', 'analysis_errors')
MEASUREMENT_FIELDS = ('input_fps', 'analysis_fps', 'last_analyzed_at', 'analysis_seconds')


def _diagnostics(fields):
    values = {}
    for key in COUNTER_FIELDS + MEASUREMENT_FIELDS:
        value = fields.get(key)
        if value is not None:
            if type(value) not in (int, float) or not 0 <= value <= 2**53 - 1:
                raise ValueError('Invalid worker diagnostic')
            if key in COUNTER_FIELDS and type(value) is not int:
                raise ValueError('Invalid worker counter')
        values[key] = value
    return values


def _capture_fields(source_kind, last_frame_received_at, frame_age_seconds,
                    dropped_frames, capture_state, max_frame_age_seconds, stream_observed_since=None):
    if source_kind not in {None, 'live', 'file'}:
        raise ValueError('Unknown source kind')
    if capture_state not in {None, 'starting', 'running', 'interrupted', 'stopped'}:
        raise ValueError('Unknown capture state')
    for number in (last_frame_received_at, frame_age_seconds, max_frame_age_seconds, stream_observed_since):
        if number is not None and (isinstance(number, bool) or not isinstance(number, (int, float))
                                   or not math.isfinite(number) or number < 0):
            raise ValueError('Invalid capture timestamp')
    if (dropped_frames is not None and (isinstance(dropped_frames, bool)
            or not isinstance(dropped_frames, int) or dropped_frames < 0)):
        raise ValueError('Invalid dropped frame count')
    return {'source_kind': source_kind, 'last_frame_received_at': last_frame_received_at,
            'frame_age_seconds': frame_age_seconds, 'dropped_frames': dropped_frames,
            'capture_state': capture_state, 'max_frame_age_seconds': max_frame_age_seconds,
            'stream_observed_since': stream_observed_since}


def runtime_path() -> Path:
    data = Path(os.environ.get('ULYTAU_DB', config.PROJECT_ROOT / 'data' / 'ulytau.db')).parent
    return Path(os.environ.get('ULYTAU_RUNTIME', data / 'runtime')).resolve()


def _name(camera_id: str) -> str:
    return hashlib.sha256(camera_id.encode('utf-8')).hexdigest()


def _replace_runtime_file(temporary: str, destination: Path) -> None:
    # A Windows reader can temporarily prevent replacement of the destination.
    # Keep publishing complete files and retry only these sharing errors.
    for delay in WINDOWS_REPLACE_DELAYS_SEC:
        try:
            os.replace(temporary, destination)
            return
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in {5, 32}:
                raise
        time.sleep(delay)
    os.replace(temporary, destination)


def config_revision() -> str:
    # Hash raw bytes, without resolving or exposing secrets. Atomic config saves
    # make a byte change a reliable reason to restart instead of mixing policies.
    return hashlib.sha256(config._CONFIG_PATH.read_bytes()).hexdigest()


def camera_config_revision(camera_id: str, *, raw: dict | None = None) -> str:
    """Only changes affecting this camera's evidence reset its observation.

    Notification recipients, coordinates and unrelated cameras are hot-editable.
    Hash raw references; credentials and private stream URLs never leave here.
    """
    raw = config.raw_settings() if raw is None else raw
    camera = next((item for item in raw.get('cameras', []) if item['id'] == camera_id), None)
    if camera is None:
        return 'removed'
    processing_camera = {'enabled': True, 'maintenance': False, 'fps_process': 5,
                         **{key: value for key, value in camera.items()
                            if key not in {'latitude', 'longitude', 'monitoring_enabled', 'yellow_policy', 'phone_location_shared'}}}
    data = {'camera': processing_camera,
            'zones': [zone for zone in raw.get('zones', []) if zone.get('camera_id') == camera_id],
            'recognition': raw.get('recognition', {}),
            'policy': (config.effective_yellow_policy(raw, camera) if camera.get('role') == 'yellow_line'
                       else raw.get(camera.get('role', ''), {}))}
    def canonical(value):
        # Pydantic may serialize 5 as 5.0. Equal numeric policy values must not
        # interrupt a camera merely because a metadata form was round-tripped.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        if isinstance(value, list):
            return [canonical(item) for item in value]
        return value
    return hashlib.sha256(json.dumps(canonical(data), sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def camera_has_analysis_zone(camera: dict, raw: dict) -> bool:
    kind = 'forbidden' if camera.get('role') == 'yellow_line' else 'paid'
    return any(zone.get('camera_id') == camera['id'] and zone.get('kind') == kind
               for zone in raw.get('zones', []))


def phone_status(camera: dict, raw: dict, worker: dict, now: float) -> dict:
    enabled = camera.get('enabled', True) and not camera.get('maintenance', False)
    current = worker.get('camera_revision') == camera_config_revision(camera['id'], raw=raw)
    age, limit = worker['reported_frame_age_seconds'], worker['max_frame_age_seconds']
    received, reported = worker['last_frame_received_at'], worker['updated_at']
    video = (enabled and worker['state'] in {'running', 'preview'} and current and worker['source_kind'] == 'live'
             and worker['capture_state'] == 'running' and age is not None and limit is not None
             and age <= limit and received is not None and 0 <= now - received <= limit + WORKER_STATUS_INTERVAL_SEC
             and received <= reported + 1)
    last_analysis = worker['last_analyzed_at']
    if not enabled or not camera_has_analysis_zone(camera, raw):
        analysis = 'disabled'
    elif (video and worker['state'] == 'running' and worker['detector_ready'] and last_analysis is not None
          and 0 <= now - last_analysis <= 3 * WORKER_STATUS_INTERVAL_SEC):
        analysis = 'active'
    elif worker['state'] in {'not_started', 'initializing', 'config_changed', 'preview'} or (
            worker['state'] == 'running' and not current):
        analysis = 'waiting'
    else:
        analysis = 'error'
    return {'video_online': bool(video), 'analysis_state': analysis}


def write_status(camera_id: str, state: str, *, frames: int = 0,
                 detector_ready: bool = False, ocr_ready: bool = False,
                 error_code: str | None = None, now: float | None = None,
                 source_kind: str | None = None, last_frame_received_at: float | None = None,
                 frame_age_seconds: float | None = None, dropped_frames: int | None = None,
                 capture_state: str | None = None, max_frame_age_seconds: float | None = None,
                 stream_observed_since: float | None = None, camera_revision: str | None = None,
                 diagnostics: dict | None = None) -> None:
    if camera_revision is not None and not re.fullmatch(r'[0-9a-f]{64}|removed', camera_revision):
        raise ValueError('Invalid runtime camera revision')
    if state not in STATES or error_code not in ERRORS:
        raise ValueError('Unknown runtime status')
    timestamp = time.time() if now is None else now
    if not math.isfinite(timestamp):
        raise ValueError('Invalid runtime timestamp')
    directory = runtime_path()
    directory.mkdir(parents=True, exist_ok=True)
    record = {'camera_id': camera_id, 'state': state, 'updated_at': timestamp,
              'frames': max(0, int(frames)), 'detector_ready': bool(detector_ready),
              'ocr_ready': bool(ocr_ready), 'error_code': error_code, 'camera_revision': camera_revision}
    record.update(_capture_fields(source_kind, last_frame_received_at, frame_age_seconds,
                                  dropped_frames, capture_state, max_frame_age_seconds, stream_observed_since))
    record.update(_diagnostics(diagnostics or {}))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                         prefix='.status-', delete=False) as handle:
            temporary = handle.name
            json.dump(record, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_runtime_file(temporary, directory / (_name(camera_id) + '.json'))
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def read_statuses(*, now: float | None = None, stale_after: float = 30.0,
                  camera_ids: list[str] | None = None, include_revision: bool = False) -> dict:
    timestamp = time.time() if now is None else now
    result = {}
    ids = [camera['id'] for camera in config.get('cameras', [])] if camera_ids is None else camera_ids
    for camera_id in ids:
        empty = {'camera_id': camera_id, 'state': 'not_started', 'last_state': None,
                 'updated_at': None, 'frames': 0, 'detector_ready': False,
                 'ocr_ready': False, 'error_code': None}
        empty.update(_capture_fields(None, None, None, None, None, None))
        empty.update(_diagnostics({}))
        empty['reported_frame_age_seconds'] = None
        try:
            path = runtime_path() / (_name(camera_id) + '.json')
            if path.stat().st_size > 8192:
                raise ValueError('Oversized status')
            saved = json.loads(path.read_text(encoding='utf-8'))
            if (saved.get('camera_id') != camera_id or saved.get('state') not in STATES
                    or saved.get('error_code') not in ERRORS
                    or not isinstance(saved.get('updated_at'), (int, float))
                    or not math.isfinite(saved['updated_at'])):
                raise ValueError('Invalid status')
            # Explicit fields only: never forward arbitrary file content to API.
            item = {key: saved.get(key, default) for key, default in empty.items()}
            _diagnostics(item)
            _capture_fields(*(item[key] for key in ('source_kind', 'last_frame_received_at',
                'frame_age_seconds', 'dropped_frames', 'capture_state', 'max_frame_age_seconds',
                'stream_observed_since')))
            revision = saved.get('camera_revision')
            if revision is not None and not re.fullmatch(r'[0-9a-f]{64}|removed', revision):
                raise ValueError('Invalid runtime camera revision')
            if include_revision:
                item['camera_revision'] = revision
            item['reported_frame_age_seconds'] = item['frame_age_seconds']
            # This is age since application reception of the consumed frame,
            # not a claim about the camera's exposure timestamp or server buffer.
            if item['source_kind'] == 'live' and item['frame_age_seconds'] is not None:
                item['frame_age_seconds'] += max(0.0, timestamp - item['updated_at'])
            item['last_state'] = item['state']
            if (item['state'] in {'initializing', 'preview', 'running'} and
                    (timestamp - item['updated_at'] > stale_after or item['updated_at'] > timestamp + 5)):
                item['state'] = 'stale'
            result[camera_id] = item
        except FileNotFoundError:
            result[camera_id] = empty
        except (OSError, ValueError, TypeError, KeyError):
            result[camera_id] = dict(empty, state='unknown')
    return result


@contextmanager
def camera_lock(camera_id: str):
    """Only one worker per camera and shared data directory, including on Windows."""
    directory = runtime_path()
    directory.mkdir(parents=True, exist_ok=True)
    handle = open(directory / (_name(camera_id) + '.lock'), 'a+b')
    locked = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise RuntimeError('A worker for this camera is already running') from exc
        yield
    finally:
        if locked:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def snapshot_path(camera_id: str, *, annotated: bool = False) -> Path:
    return config.frames_path() / ('analysis-previews' if annotated else 'previews') / (_name(camera_id) + '.jpg')


def write_preview(camera_id: str, frame, *, annotated: bool = False) -> bool:
    """Save an actual last frame atomically; a failure never creates fake evidence."""
    temporary = None
    try:
        import cv2
        ok, encoded = cv2.imencode('.jpg', frame)
        if not ok or encoded is None:
            return False
        payload = encoded.tobytes()
        if not payload.startswith(b'\xff\xd8\xff') or not payload.endswith(b'\xff\xd9'):
            return False
        destination = snapshot_path(camera_id, annotated=annotated)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.preview-', delete=False) as handle:
            temporary = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_runtime_file(temporary, destination)
        return True
    except Exception:
        return False
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def initializing_heartbeat(camera_id: str):
    """Model loading may be slow; report activity without marking models ready."""
    stop = threading.Event()

    def pulse():
        while not stop.wait(5.0):
            try:
                write_status(camera_id, 'initializing')
            except OSError:
                return

    thread = threading.Thread(target=pulse, daemon=True, name='worker-initializing')
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)
