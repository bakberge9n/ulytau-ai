"""Persistent camera supervision, separate from model processes and delivery.

An incident records when the application first OBSERVED failure. It does not
claim the physical camera's power-off time. GET requests never create incidents.
"""
from __future__ import annotations

import math
import os
import time

from . import config, db, runtime
from .notify import outbox

DEFAULTS = {'enabled': True, 'stale_after_sec': 30, 'failure_after_sec': 15,
            'startup_grace_sec': 180, 'recovery_after_sec': 10}
SCAN_INTERVAL_SEC = 5
STREAM_FAILURES = {'stream_interrupted', 'source_unavailable', 'stale_frame'}
REASONS = {
    'worker_stale': 'Обработчик перестал сообщать о работе',
    'worker_not_started': 'Обработчик не запущен',
    'initialization_timeout': 'Обработчик не завершил запуск вовремя',
    'stream_interrupted': 'Прерван видеопоток',
    'source_unavailable': 'Источник видео недоступен',
    'stale_frame': 'Не поступают свежие кадры',
    'no_frame_telemetry': 'Нет подтверждения поступления новых кадров',
    'qualifying_frames': 'Проверяется устойчивое поступление свежих кадров',
    'invalid_clock': 'Недостоверное время кадров',
    'processing_stale_frame': 'Кадр устарел во время обработки',
    'missing_cv': 'Не установлены зависимости распознавания',
    'detector_unavailable': 'Детектор не загрузился',
    'ocr_unavailable': 'Распознавание номера недоступно',
    'processing_failed': 'Ошибка обработки видео',
    'shutdown': 'Обработчик остановлен',
    'worker_stopped': 'Обработчик остановлен',
    'unknown_status': 'Состояние обработчика неизвестно',
    'config_changed': 'Обработчик перечитывает настройки',
    'preview_only': 'Работает только предпросмотр',
    'file_source': 'Обрабатывается файл, а не живая камера',
    'source_mode_mismatch': 'Для живой камеры сохранён статус обработки видеофайла',
    'maintenance': 'Плановое обслуживание',
    'disabled': 'Камера отключена в настройках',
    'unmonitored': 'Оповещения о состоянии камеры не включены',
    'monitor_disabled': 'Мониторинг отключён',
    'monitor_unavailable': 'Служба мониторинга не сообщает о работе',
    'removed': 'Камера удалена из конфигурации',
}


def reason_text(reason: str) -> str:
    return REASONS.get(reason, 'Неизвестная причина') if reason else ''


def configured_source_kinds(raw: dict) -> dict[str, str]:
    """Classify intended sources without returning URLs or resolved credentials."""
    result = {}
    for camera in raw.get('cameras', []):
        source = camera.get('stream_url', '')
        source = source if isinstance(source, str) else ''
        if source.startswith('ENV:'):
            source = os.environ.get(source[4:], '')
        if not source.strip():
            kind = 'missing'
        elif source.lower().startswith(('rtsp://', 'rtsps://', 'http://', 'https://', 'rtmp://', 'udp://', 'tcp://')):
            kind = 'live'
        elif '://' not in source:
            kind = 'file'
        else:
            kind = 'unsupported'
        result[camera['id']] = kind
    return result


def settings(raw=None) -> dict:
    raw = config.raw_settings() if raw is None else raw
    result = dict(DEFAULTS, **raw.get('monitoring', {}))
    if not isinstance(result['enabled'], bool):
        raise ValueError('Invalid monitoring switch')
    for key in ('stale_after_sec', 'failure_after_sec', 'startup_grace_sec', 'recovery_after_sec'):
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 1 <= value <= 86400:
            raise ValueError('Invalid monitoring interval')
    return result


def service_heartbeat(name: str, *, state='running', detail='', now=None, commit=True) -> None:
    if name not in {'monitor', 'notifier', 'fleet'} or state not in {'running', 'stopped', 'error'}:
        raise ValueError('Unknown service status')
    if detail not in {'', 'configuration_error', 'capacity_exceeded', 'storage_error'}:
        raise ValueError('Unknown service reason')
    timestamp = time.time() if now is None else float(now)
    if not math.isfinite(timestamp):
        raise ValueError('Invalid heartbeat time')
    c = db.conn()
    c.execute('INSERT INTO service_heartbeats(name,updated_t,state,detail) VALUES(?,?,?,?) '
              'ON CONFLICT(name) DO UPDATE SET updated_t=excluded.updated_t,state=excluded.state,detail=excluded.detail',
              (name, timestamp, state, detail))
    if commit:
        c.commit()


def service_statuses(*, now=None) -> dict:
    now = time.time() if now is None else now
    result = {name: {'state': 'not_started', 'updated_at': None, 'detail': ''}
              for name in ('monitor', 'notifier', 'fleet')}
    for row in db.query('SELECT * FROM service_heartbeats'):
        if row['name'] not in result:
            continue
        state = row['state']
        if state == 'running' and (row['updated_t'] > now + 5 or now - row['updated_t'] > 30):
            state = 'stale'
        result[row['name']] = {'state': state, 'updated_at': row['updated_t'], 'detail': row['detail']}
    return result


def _excluded(camera, worker, policy):
    if not camera.get('enabled', True):
        return 'disabled', 'disabled'
    if camera.get('maintenance', False):
        return 'maintenance', 'maintenance'
    if not camera.get('monitoring_enabled', False):
        return 'unmonitored', 'unmonitored'
    if not policy['enabled']:
        return 'unmonitored', 'monitor_disabled'
    if camera.get('configured_source_kind') == 'file':
        return 'unmonitored', 'file_source'
    return None


def _observation(worker, now, policy):
    state = worker.get('state', 'not_started')
    stamp = worker.get('updated_at')
    finite = isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp)
    fresh = finite and now - policy['stale_after_sec'] <= stamp <= now + 5
    if state in {'running', 'preview'} and fresh:
        age = worker.get('reported_frame_age_seconds', worker.get('frame_age_seconds'))
        maximum = worker.get('max_frame_age_seconds')
        received = worker.get('last_frame_received_at')
        since = worker.get('stream_observed_since')
        if worker.get('capture_state') == 'interrupted':
            return 'failed', 'stream_interrupted'
        if age is not None and maximum is not None and age > maximum:
            return 'failed', 'stale_frame'
        if state == 'running' and not worker.get('detector_ready', False):
            return 'unknown', 'detector_unavailable'
        if state == 'running' and not worker.get('ocr_ready', False):
            return 'unknown', 'ocr_unavailable'
        if (worker.get('capture_state') != 'running' or age is None or not maximum
                or received is None or since is None or not 0 <= since <= received <= stamp + 1
                or stamp - received > maximum + 1
                or now - received > maximum + runtime.WORKER_STATUS_INTERVAL_SEC + SCAN_INTERVAL_SEC):
            return 'unknown', 'no_frame_telemetry'
        return 'healthy', 'preview_only' if state == 'preview' else ''
    if state == 'not_started':
        return 'starting', 'worker_not_started'
    if state in {'initializing', 'config_changed'} and fresh:
        return 'starting', 'config_changed' if state == 'config_changed' else 'initialization_timeout'
    if state == 'error' and fresh:
        reason = worker.get('error_code')
        return ('failed' if reason in STREAM_FAILURES else 'unknown',
                reason if reason in REASONS else 'processing_failed')
    if state in {'stopped', 'completed'}:
        return 'unknown', 'worker_stopped'
    if state in {'stale', 'running', 'preview', 'initializing', 'config_changed', 'error'}:
        return 'unknown', 'worker_stale'
    return 'unknown', 'unknown_status'


def scan(*, now=None, statuses=None) -> dict:
    """One debounced scan. A DB transaction serializes competing monitors."""
    now = time.time() if now is None else float(now)
    if not math.isfinite(now) or now < 0:
        raise ValueError('Invalid monitoring time')
    _, raw = config.load_snapshot()
    policy = settings(raw)
    kinds = configured_source_kinds(raw)
    location_sharing = {camera['id'] for camera in raw.get('cameras', []) if camera.get('phone') and camera.get('phone_location_shared')}
    cameras = [dict(camera, configured_source_kind=kinds[camera['id']], phone_location_shared=camera['id'] in location_sharing)
               for camera in config.public_settings(raw=raw).get('cameras', [])]
    if statuses is None:
        statuses = runtime.read_statuses(now=now, stale_after=policy['stale_after_sec'], include_revision=True)
    opened, recovered, closed = [], [], []
    c = db.conn()
    c.execute('BEGIN IMMEDIATE')
    try:
        for camera in cameras:
            camera_id = camera['id']
            worker = statuses.get(camera_id, {})
            row = c.execute('SELECT * FROM camera_health WHERE camera_id=?', (camera_id,)).fetchone()
            h = dict(row) if row else {'camera_id': camera_id, 'first_seen_t': now, 'state': 'starting',
                'last_healthy_t': None, 'unhealthy_since': None, 'recovery_since': None,
                'incident_id': None, 'reason': '', 'updated_t': now}
            # A backwards wall-clock adjustment must not complete debounce early.
            if h['updated_t'] > now:
                h.update(first_seen_t=now, unhealthy_since=now if h['unhealthy_since'] is not None else None,
                         recovery_since=None)
            excluded = _excluded(camera, worker, policy)
            if excluded:
                if h['incident_id'] is not None:
                    c.execute('UPDATE camera_incidents SET closed_t=?,close_reason=? WHERE id=? AND closed_t IS NULL',
                              (now, excluded[1], h['incident_id']))
                    closed.append(h['incident_id'])
                elif (excluded[0] == 'disabled' and h['state'] != 'disabled' and h['last_healthy_t'] is not None
                      and camera.get('phone_location_shared') and camera.get('monitoring_enabled') and policy['enabled']):
                    address = camera.get('address', '')
                    address = address if isinstance(address, str) and not address.startswith('ENV:') else ''
                    incident_id = c.execute(
                        "INSERT INTO camera_incidents(camera_id,address,started_t,detected_t,last_healthy_t,reason,closed_t,close_reason) "
                        "VALUES(?,?,?,?,?,'disabled',?,'disabled')",
                        (camera_id, address, now, now, h['last_healthy_t'], now)).lastrowid
                    outbox.enqueue_camera_incident(incident_id, commit=False)
                    opened.append(incident_id)
                h.update(state=excluded[0], reason=excluded[1], incident_id=None,
                         unhealthy_since=None, recovery_since=None, first_seen_t=now)
            else:
                if h['state'] in {'disabled', 'maintenance', 'unmonitored', 'removed'}:
                    h.update(first_seen_t=now, last_healthy_t=None, unhealthy_since=None, recovery_since=None)
                observation, reason = _observation(worker, now, policy)
                if camera['configured_source_kind'] == 'live' and worker.get('source_kind') == 'file':
                    observation, reason = 'unknown', 'source_mode_mismatch'
                elif (worker.get('updated_at') is not None
                        and worker.get('camera_revision') != runtime.camera_config_revision(camera_id, raw=raw)):
                    observation, reason = 'unknown', 'config_changed'
                if observation == 'healthy':
                    received = worker['last_frame_received_at']
                    h['last_healthy_t'] = received
                    if h['incident_id'] is not None:
                        # Confirmation begins with an observed good frame. A
                        # worker restart or capture gap moves its start forward.
                        threshold_start = h['recovery_since'] if h['recovery_since'] is not None else received
                        h['recovery_since'] = max(threshold_start, worker['stream_observed_since'],
                                                  h['unhealthy_since'] or 0)
                        h.update(state='recovering', reason=reason)
                        if received - h['recovery_since'] >= policy['recovery_after_sec']:
                            incident_id = h['incident_id']
                            c.execute("UPDATE camera_incidents SET recovered_t=?,closed_t=?,close_reason='recovered' "
                                      'WHERE id=? AND closed_t IS NULL', (h['recovery_since'], now, incident_id))
                            outbox.enqueue_camera_incident(incident_id, recovered=True, commit=False)
                            recovered.append(incident_id)
                            h.update(state='healthy', reason=reason, unhealthy_since=None, recovery_since=None, incident_id=None)
                    elif received - worker['stream_observed_since'] >= policy['recovery_after_sec']:
                        h.update(state='healthy', reason=reason, unhealthy_since=None, recovery_since=None)
                    else:
                        h.update(state='starting', reason='qualifying_frames',
                                 unhealthy_since=None, recovery_since=None)
                else:
                    h['recovery_since'] = None
                    if observation == 'starting' and h['state'] == 'healthy' and reason in {'config_changed', 'initialization_timeout'}:
                        h['first_seen_t'] = now
                    grace = (observation == 'starting' and h['incident_id'] is None
                             and now - h['first_seen_t'] < policy['startup_grace_sec']
                             and (h['last_healthy_t'] is None or reason == 'config_changed'
                                  or h['first_seen_t'] > h['last_healthy_t']))
                    if grace:
                        h.update(state='starting', reason=reason, unhealthy_since=None)
                    elif observation != 'failed':
                        # Keep a confirmed incident open until there is proof of
                        # recovery, even while the worker cannot observe video.
                        h.update(state='unknown', reason=reason, unhealthy_since=None)
                    else:
                        if h['unhealthy_since'] is None:
                            h['unhealthy_since'] = now
                        h.update(state='offline' if h['incident_id'] is not None else 'suspect', reason=reason)
                        if h['incident_id'] is None and now - h['unhealthy_since'] >= policy['failure_after_sec']:
                            address = camera.get('address', '')
                            address = '' if not isinstance(address, str) or address.startswith('ENV:') else address
                            incident_id = c.execute('INSERT INTO camera_incidents(camera_id,address,started_t,detected_t,last_healthy_t,reason) '
                                'VALUES(?,?,?,?,?,?)', (camera_id, address, h['unhealthy_since'], now, h['last_healthy_t'], reason)).lastrowid
                            h.update(incident_id=incident_id, state='offline')
                            outbox.enqueue_camera_incident(incident_id, commit=False)
                            opened.append(incident_id)
            h['updated_t'] = now
            c.execute('INSERT INTO camera_health(camera_id,first_seen_t,state,last_healthy_t,unhealthy_since,recovery_since,incident_id,reason,updated_t) '
                      'VALUES(:camera_id,:first_seen_t,:state,:last_healthy_t,:unhealthy_since,:recovery_since,:incident_id,:reason,:updated_t) '
                      'ON CONFLICT(camera_id) DO UPDATE SET first_seen_t=excluded.first_seen_t,state=excluded.state,'
                      'last_healthy_t=excluded.last_healthy_t,unhealthy_since=excluded.unhealthy_since,recovery_since=excluded.recovery_since,'
                      'incident_id=excluded.incident_id,reason=excluded.reason,updated_t=excluded.updated_t', h)
        ids = {cam['id'] for cam in cameras}
        for row in c.execute("SELECT camera_id,incident_id FROM camera_health WHERE state!='removed'").fetchall():
            if row['camera_id'] in ids:
                continue
            if row['incident_id'] is not None:
                c.execute("UPDATE camera_incidents SET closed_t=?,close_reason='removed' WHERE id=? AND closed_t IS NULL",
                          (now, row['incident_id']))
                closed.append(row['incident_id'])
            c.execute("UPDATE camera_health SET state='removed',reason='removed',incident_id=NULL,unhealthy_since=NULL,recovery_since=NULL,updated_t=? WHERE camera_id=?",
                      (now, row['camera_id']))
        service_heartbeat('monitor', now=now, commit=False)
        c.commit()
    except Exception:
        c.rollback()
        raise
    return {'opened': opened, 'recovered': recovered, 'closed_without_recovery': closed}


def camera_health(camera, worker, *, now=None, monitor_state=None, policy=None, health_rows=None) -> dict:
    now = time.time() if now is None else now
    rows = ([health_rows[camera['id']]] if camera['id'] in health_rows else []) if health_rows is not None else db.query('SELECT * FROM camera_health WHERE camera_id=?', (camera['id'],))
    item = rows[0] if rows else {'state': 'starting', 'reason': '', 'last_healthy_t': None,
                               'unhealthy_since': None, 'incident_id': None, 'updated_t': None}
    item = {key: item.get(key) for key in ('state', 'reason', 'last_healthy_t', 'unhealthy_since', 'incident_id', 'updated_t')}
    excluded = _excluded(camera, worker, settings() if policy is None else policy)
    if excluded:
        item.update(state=excluded[0], reason=excluded[1])
    elif (monitor_state != 'running' or item['updated_t'] is None
          or now - item['updated_t'] > 30 or item['updated_t'] > now + 5):
        item.update(state='unknown', reason='monitor_unavailable')
    item['reason_text'] = reason_text(item['reason'])
    return item
