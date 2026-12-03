"""Deterministic watchdog transitions; no camera, provider or wall-clock sleeps."""
import copy

import pytest

from backend.app import config, db, monitoring, runtime
from backend.app.notify import outbox


@pytest.fixture
def watch(app_state):
    raw = copy.deepcopy(app_state.settings)
    raw['cameras'] = [dict(raw['cameras'][0], monitoring_enabled=True)]
    raw['monitoring'] = dict(monitoring.DEFAULTS, startup_grace_sec=20,
                             failure_after_sec=10, recovery_after_sec=5)
    config.save(raw)
    return raw


def worker(now, state='running', **extra):
    data = {'state': state, 'updated_at': now, 'source_kind': 'live',
            'detector_ready': True, 'ocr_ready': True, 'error_code': 'stream_interrupted',
            'camera_revision': runtime.camera_config_revision('CAM-01'),
            'last_frame_received_at': now, 'stream_observed_since': 0,
            'capture_state': 'running', 'frame_age_seconds': 0, 'max_frame_age_seconds': 2}
    return dict(data, **extra)


def scan(now, state='running', **extra):
    return monitoring.scan(now=now, statuses={'CAM-01': worker(now, state, **extra)})


def health():
    return db.query("SELECT * FROM camera_health WHERE camera_id='CAM-01'")[0]


def test_failure_debounce_single_incident_and_debounced_recovery(watch, monkeypatch):
    queued = []
    monkeypatch.setattr(outbox, 'enqueue_camera_incident',
                        lambda ident, **kw: queued.append((ident, kw)))
    scan(100)
    assert scan(101, 'error', error_code='stream_interrupted')['opened'] == []
    assert health()['state'] == 'suspect'
    assert scan(110, 'error')['opened'] == []
    assert scan(111, 'error')['opened'] == [1]
    for now in (120, 130, 200):
        assert scan(now, 'error')['opened'] == []
    assert len(db.query('SELECT * FROM camera_incidents')) == 1
    assert scan(201)['recovered'] == []
    assert health()['state'] == 'recovering'
    scan(203, 'error')  # A single good frame is not a recovery.
    scan(204)
    assert scan(208)['recovered'] == []
    assert scan(209)['recovered'] == [1]
    row = db.query('SELECT * FROM camera_incidents')[0]
    assert row['started_t'] == 101 and row['detected_t'] == 111
    assert row['last_healthy_t'] == 100 and row['recovered_t'] == 204 and row['closed_t'] == 209
    assert row['address'] == watch['cameras'][0]['address']
    assert queued == [(1, {'commit': False}), (1, {'recovered': True, 'commit': False})]
    assert scan(220, 'error')['opened'] == []
    assert scan(230, 'error')['opened'] == [2]  # A later real incident is distinct.


def test_watchdog_restart_keeps_incident_and_debounce(watch):
    scan(100)
    scan(101, 'error')
    db._local.c.close()
    del db._local.c
    assert scan(111, 'error')['opened'] == [1]
    db._local.c.close()
    del db._local.c
    assert scan(120, 'error')['opened'] == []
    assert len(db.query('SELECT * FROM camera_incidents')) == 1


def test_disabled_located_phone_queues_one_telegram_alert(watch):
    camera = watch['cameras'][0]
    camera.update(phone=True, phone_location_shared=True)
    watch['notifications'] = {
        'telegram_enabled': True, 'gmail_enabled': True,
        'recipients': {'telegram': [{'id': 'tg', 'target': '12345', 'label': 'Telegram', 'topics': ['camera_offline']}],
                       'gmail': [{'id': 'mail', 'target': 'test@example.org', 'label': 'Mail', 'topics': ['camera_offline']}]}}
    config.save(watch)
    scan(100)
    assert health()['state'] == 'healthy'
    camera['enabled'] = False
    config.save(watch)
    assert scan(101)['opened'] == [1]
    assert scan(110)['opened'] == []
    assert health()['state'] == 'disabled'
    jobs = db.query('SELECT channel,topic,text FROM notification_jobs')
    assert [(job['channel'], job['topic']) for job in jobs] == [('telegram', 'camera_offline')]
    assert 'Камера отключена администратором' in jobs[0]['text']


def test_heartbeat_disappearance_is_unknown_without_stream_incident(watch):
    runtime.write_status('CAM-01', 'running', now=100, detector_ready=True,
                         ocr_ready=True, source_kind='live',
                         camera_revision=runtime.camera_config_revision('CAM-01'))
    monitoring.scan(now=100)
    assert monitoring.scan(now=129)['opened'] == []
    assert monitoring.scan(now=131)['opened'] == []
    assert monitoring.scan(now=141)['opened'] == []
    assert health()['state'] == 'unknown' and health()['reason'] == 'worker_stale'
    assert not db.query('SELECT * FROM camera_incidents')


@pytest.mark.parametrize('state', ['not_started', 'initializing'])
def test_startup_grace_is_bounded(watch, state):
    scan(100, state)
    assert health()['state'] == 'starting'
    scan(119, state)
    scan(120, state)
    assert health()['state'] == 'unknown'
    assert scan(130, state)['opened'] == []
    assert not db.query('SELECT * FROM camera_incidents')


def test_changed_configuration_has_grace_then_new_running_state(watch):
    scan(100)
    scan(200, 'config_changed')
    assert health()['state'] == 'starting'
    scan(215, 'config_changed')
    assert not db.query('SELECT * FROM camera_incidents')
    scan(216)
    assert health()['state'] == 'healthy'


def test_restart_initializing_does_not_lose_the_configuration_grace(watch):
    scan(100)
    scan(200, 'config_changed')
    scan(205, 'initializing')
    assert scan(215, 'initializing')['opened'] == []
    assert health()['state'] == 'starting'
    assert health()['last_healthy_t'] == 100
    scan(220, 'initializing')
    assert health()['state'] == 'unknown'
    assert scan(230, 'initializing')['opened'] == []
    assert not db.query('SELECT * FROM camera_incidents')


def test_observed_new_initialization_alone_has_bounded_restart_grace(watch):
    scan(100)
    scan(200, 'initializing')
    assert scan(215, 'initializing')['opened'] == []
    scan(220, 'initializing')
    assert scan(230, 'initializing')['opened'] == []
    assert health()['state'] == 'unknown'


@pytest.mark.parametrize('flag,value,expected', [
    ('maintenance', True, 'maintenance'), ('enabled', False, 'disabled'),
    ('monitoring_enabled', False, 'unmonitored'),
])
def test_planned_exclusion_closes_without_false_recovery(watch, flag, value, expected):
    scan(100)
    scan(101, 'error')
    scan(111, 'error')
    watch['cameras'][0][flag] = value
    config.save(watch)
    result = scan(112, 'error')
    assert result == {'opened': [], 'recovered': [], 'closed_without_recovery': [1]}
    assert health()['state'] == expected
    row = db.query('SELECT * FROM camera_incidents')[0]
    assert row['recovered_t'] is None
    assert row['close_reason'] == expected


def test_removed_camera_closes_existing_incident_without_recovery(watch):
    scan(100)
    scan(101, 'error')
    scan(111, 'error')
    watch['cameras'] = []
    config.save(watch)
    assert scan(112)['closed_without_recovery'] == [1]
    assert health()['state'] == 'removed'
    assert db.query('SELECT * FROM camera_incidents')[0]['recovered_t'] is None


def test_file_eof_is_not_a_camera_outage(watch):
    watch['cameras'][0]['stream_url'] = '/synthetic-test/recorded-video.mp4'
    config.save(watch)
    scan(100, 'completed', source_kind='file')
    scan(1000, 'completed', source_kind='file')
    assert health()['state'] == 'unmonitored'
    assert health()['reason'] == 'file_source'
    assert not db.query('SELECT * FROM camera_incidents')


def test_old_replay_does_not_disable_monitoring_of_configured_live_camera(watch):
    scan(100)
    scan(101, 'completed', source_kind='file')
    assert scan(111, 'completed', source_kind='file')['opened'] == []
    assert health()['state'] == 'unknown'
    assert health()['reason'] == 'source_mode_mismatch'
    assert scan(1000, 'completed', source_kind='file')['closed_without_recovery'] == []


def test_out_of_phase_heartbeats_do_not_make_fresh_frames_stale(watch):
    for beat, observed in ((100, 100), (100, 103), (105, 108), (110, 113), (115, 118)):
        runtime.write_status('CAM-01', 'running', now=beat, detector_ready=True, ocr_ready=True,
                             source_kind='live', frame_age_seconds=.1, max_frame_age_seconds=2,
                             capture_state='running', last_frame_received_at=beat, stream_observed_since=90,
                             camera_revision=runtime.camera_config_revision('CAM-01'))
        status = runtime.read_statuses(now=observed)['CAM-01']
        assert status['reported_frame_age_seconds'] == .1
        assert status['frame_age_seconds'] == pytest.approx(.1 + observed - beat)
        assert monitoring.scan(now=observed)['opened'] == []
        assert health()['state'] == 'healthy'
        assert health()['last_healthy_t'] == beat
    assert not db.query('SELECT * FROM camera_incidents')


def test_one_frozen_healthy_heartbeat_cannot_confirm_recovery(watch):
    scan(100)
    scan(101, 'error')
    scan(111, 'error')
    scan(120, last_frame_received_at=120, stream_observed_since=120)
    for now in (121, 122, 125, 132):
        assert scan(now, last_frame_received_at=120, stream_observed_since=120)['recovered'] == []
    assert db.query('SELECT closed_t FROM camera_incidents')[0]['closed_t'] is None
    assert health()['state'] == 'unknown'
    assert scan(133, stream_observed_since=133)['recovered'] == []
    assert scan(137, stream_observed_since=133)['recovered'] == []
    assert scan(138, stream_observed_since=133)['recovered'] == [1]


def test_restart_of_video_worker_resets_recovery_without_duplicate_incident(watch):
    scan(100)
    scan(101, 'error')
    assert scan(111, 'error')['opened'] == [1]
    assert scan(120, stream_observed_since=119)['recovered'] == []
    db._local.c.close()
    del db._local.c
    # The video worker restarted between scans. Fresh frames have a new span.
    assert scan(125, stream_observed_since=123)['recovered'] == []
    assert health()['state'] == 'recovering' and health()['incident_id'] == 1
    assert scan(128, stream_observed_since=123)['recovered'] == [1]
    assert scan(129, 'error')['opened'] == []
    assert scan(139, 'error')['opened'] == [2]


def test_old_source_status_cannot_confirm_recovery_or_start_new_alert(watch):
    scan(100)
    scan(101, 'error')
    assert scan(111, 'error')['opened'] == [1]
    old_revision = runtime.camera_config_revision('CAM-01')
    scan(120, stream_observed_since=120)
    watch['cameras'][0]['stream_url'] = 'rtsp://127.0.0.1:1/synthetic-replacement'
    config.save(watch)
    assert scan(125, stream_observed_since=120, camera_revision=old_revision)['recovered'] == []
    assert health()['state'] == 'unknown' and health()['incident_id'] == 1
    assert scan(131, stream_observed_since=126)['recovered'] == []
    assert scan(136, stream_observed_since=126)['recovered'] == [1]
    assert scan(137, 'error', camera_revision=old_revision)['opened'] == []
    assert scan(148, 'error', camera_revision=old_revision)['opened'] == []
    assert len(db.query('SELECT id FROM camera_incidents')) == 1


def test_first_good_frame_after_unknown_keeps_status_yellow_until_stable(watch):
    scan(100, stream_observed_since=100)
    assert health()['state'] == 'starting'
    scan(104, stream_observed_since=100)
    assert health()['state'] == 'starting'
    scan(105, stream_observed_since=100)
    assert health()['state'] == 'healthy'
    scan(106, 'stale')
    assert health()['state'] == 'unknown'
    scan(107, stream_observed_since=107)
    assert health()['state'] == 'starting'
    scan(112, stream_observed_since=107)
    assert health()['state'] == 'healthy'
    assert not db.query('SELECT * FROM camera_incidents')


@pytest.mark.parametrize('code', ['processing_failed', 'missing_cv', 'invalid_clock', 'processing_stale_frame'])
def test_worker_failure_does_not_generate_camera_down_alert(watch, code):
    scan(100)
    scan(101, 'error', error_code=code)
    assert scan(112, 'error', error_code=code)['opened'] == []
    assert health()['state'] == 'unknown'
    assert not db.query('SELECT * FROM camera_incidents')
    assert not db.query('SELECT * FROM notification_jobs')



def test_outbox_failure_rolls_back_entire_incident_transition(watch, monkeypatch):
    scan(100)
    scan(101, 'error')
    def fail(*args, **kwargs):
        raise RuntimeError('injected queue failure')
    monkeypatch.setattr(outbox, 'enqueue_camera_incident', fail)
    with pytest.raises(RuntimeError):
        scan(111, 'error')
    assert not db.query('SELECT * FROM camera_incidents')
    assert health()['state'] == 'suspect' and health()['incident_id'] is None
    assert not db.conn().in_transaction


def test_live_frame_age_and_missing_model_are_reported(watch):
    scan(100)
    scan(101, frame_age_seconds=10, max_frame_age_seconds=2)
    scan(111, frame_age_seconds=10, max_frame_age_seconds=2)
    assert db.query('SELECT * FROM camera_incidents')[0]['reason'] == 'stale_frame'


def test_unavailable_monitor_never_leaves_a_green_camera(watch):
    scan(100)
    camera = watch['cameras'][0]
    result = monitoring.camera_health(camera, worker(100), now=100, monitor_state='running')
    assert result['state'] == 'healthy'
    result = monitoring.camera_health(camera, worker(100), now=131, monitor_state='stale')
    assert result['state'] == 'unknown' and result['reason'] == 'monitor_unavailable'
    assert monitoring.service_statuses(now=131)['monitor']['state'] == 'stale'


def test_backwards_wall_clock_cannot_finish_debounce_early(watch):
    scan(100)
    scan(101, 'error')
    assert scan(50, 'error')['opened'] == []
    assert scan(59, 'error')['opened'] == []
    assert scan(60, 'error')['opened'] == [1]


def test_private_source_and_environment_values_never_enter_incident(watch, monkeypatch):
    monkeypatch.setenv('PRIVATE_MONITOR_SECRET', 'do-not-emit-this')
    watch['cameras'][0]['address'] = 'ENV:PRIVATE_MONITOR_SECRET'
    config.save(watch)
    scan(100)
    scan(101, 'error', error_code='rtsp://user:password@host')
    scan(111, 'error', error_code='rtsp://user:password@host')
    assert health()['state'] == 'unknown' and health()['reason'] == 'processing_failed'
    assert not db.query('SELECT * FROM camera_incidents')
    scan(112, 'error', error_code='stream_interrupted')
    scan(122, 'error', error_code='stream_interrupted')
    row = db.query('SELECT * FROM camera_incidents')[0]
    assert row['address'] == '' and row['reason'] == 'stream_interrupted'
    assert 'do-not-emit-this' not in str(row) and 'password' not in str(row)
