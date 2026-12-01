"""Public integration boundaries: roles, immutable source history and secrets."""
import copy
import json

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from backend.app import auth, config, db, monitoring, runtime
from backend.app.main import app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(auth.USERS, 'inspector', 'inspector-test')
    with TestClient(app) as value:
        yield value


def token(client, role='operator'):
    response = client.post('/api/login', json={'username': role, 'password': role + '-test'})
    assert response.status_code == 200
    return {'Authorization': 'Bearer ' + response.json()['token']}


def event(app_state, camera='CAM-01'):
    index = db.query('SELECT COUNT(*) n FROM violations')[0]['n'] + 1
    paths = []
    for stage in ('first', 'second'):
        path = app_state.frames / f'{index}-{stage}.jpg'
        Image.new('RGB', (32, 20), (index, 20, 30)).save(path)
        paths.append(str(path))
    return db.insert('violations', dict(plate='689 BAK 20', plate_valid=1, conf=.93,
        gate='auto', status='fixed', camera_id=camera, zone='Synthetic test zone',
        address='Synthetic test address', detected_t=100, fixed_t=160,
        shot_detect=paths[0], shot_fix=paths[1], hour=0, created_at=100))


@pytest.mark.parametrize('route', ['/api/cameras', '/api/camera-incidents', '/api/camera-incidents/1',
    '/api/cases', '/api/cases/689BAK20', '/api/violation-reviews', '/api/violations/1/review-history',
    '/api/admin/notifications', '/api/admin/camera-sources'])
def test_new_routes_are_private(client, route):
    assert client.get(route).status_code == 401


def test_review_is_inspector_action_with_conflict_protection(client, app_state):
    first, second = event(app_state), event(app_state, 'CAM-02')
    original = db.query('SELECT * FROM violations ORDER BY id')
    payload = {'action': 'confirm', 'plate': '689 BAK 20', 'note': 'Оба кадра проверены', 'expected_version': 0}
    operator, inspector = token(client), token(client, 'inspector')
    assert client.get('/api/cases', headers=operator).json()['items'] == []
    assert client.post(f'/api/violations/{first}/review', json=payload, headers=operator).status_code == 403
    for ident in (first, second):
        response = client.post(f'/api/violations/{ident}/review', json=payload, headers=inspector)
        assert response.status_code == 200, response.text
        assert response.json()['complete'] is True
    assert client.post(f'/api/violations/{first}/review', json=payload, headers=inspector).status_code == 409
    card = client.get('/api/cases', headers=operator).json()['items'][0]
    assert card['event_count'] == card['camera_count'] == 2
    assert db.query('SELECT * FROM violations ORDER BY id') == original
    detail = client.get('/api/cases/689BAK20', headers=operator).json()
    assert len(detail['events']) == 2 and detail['integrity_check'] == 'strict_jpeg_and_hash'
    assert str(app_state.frames) not in json.dumps(detail)
    response = client.get(f'/api/violations/{first}/review-history', headers=operator)
    assert response.json()['items'][0]['actor'] == 'inspector'
    assert 'details' not in response.text
    assert client.get('/api/violation-reviews', headers=operator).json()['total'] == 0
    counts = {row['id']: row['event_counts'] for row in client.get('/api/cameras', headers=operator).json()['items']}
    assert counts['CAM-01'] == {'fixed': 1, 'confirmed_open': 1, 'review_pending': 0}


def test_notification_admin_settings_are_revision_guarded_and_secret_free(client, app_state, monkeypatch):
    for name in ('TELEGRAM_BOT_TOKEN', 'GMAIL_APP_PASSWORD', 'WHATSAPP_ACCESS_TOKEN', 'SMTP_PASSWORD'):
        monkeypatch.setenv(name, 'secret-' + name)
    operator, admin = token(client), token(client, 'admin')
    assert client.get('/api/admin/notifications', headers=operator).status_code == 403
    before = client.get('/api/admin/notifications', headers=admin)
    assert before.status_code == 200 and 'secret-' not in before.text
    raw = config.raw_settings()['notifications']
    payload = {key: value for key, value in before.json().items()
               if key not in ('readiness', 'legacy_email_enabled', 'team_managed')}
    payload.update(telegram_enabled=True, recipients={'telegram': [{
        'id': 'team', 'label': 'Команда', 'target': '-100123456789',
        'topics': ['camera_offline', 'camera_recovered'], 'enabled': True}], 'gmail': [], 'whatsapp': []})
    assert client.put('/api/admin/notifications', headers=admin, json=payload).status_code == 428
    headers = dict(admin, **{'If-Match': before.headers['etag']})
    response = client.put('/api/admin/notifications', headers=headers, json=payload)
    assert response.status_code == 200 and response.json()['worker_restart_required'] is False
    assert response.json()['delivery_verified'] is False
    assert client.put('/api/admin/notifications', headers=headers, json=payload).status_code == 412
    saved = config.raw_settings()['notifications']
    assert saved['telegram_bot_token'] == raw['telegram_bot_token']
    assert saved['smtp'] == raw['smtp']
    assert 'secret-' not in app_state.config_path.read_text(encoding='utf-8')
    assert not db.query('SELECT * FROM notification_jobs')  # Config save sends nothing.
    assert 'recipients' not in client.get('/api/settings', headers=operator).text


def test_source_endpoint_only_sets_reference_and_never_exposes_credentials(client, app_state, monkeypatch):
    monkeypatch.setenv('TEST_CAMERA_SOURCE', 'rtsp://private:password@camera.example/path')
    admin = token(client, 'admin')
    before = client.get('/api/admin/camera-sources', headers=admin)
    response = client.put('/api/admin/camera-sources/CAM-01', headers=dict(admin, **{'If-Match': before.headers['etag']}),
                          json={'source_env': 'TEST_CAMERA_SOURCE'})
    assert response.status_code == 200
    saved = client.get('/api/admin/camera-sources', headers=admin)
    assert saved.json()['items'][0] == {'id': 'CAM-01', 'source_env': 'TEST_CAMERA_SOURCE',
                                       'configured': True, 'kind': 'environment'}
    assert 'password' not in saved.text
    assert config.raw_settings()['cameras'][0]['stream_url'] == 'ENV:TEST_CAMERA_SOURCE'
    for invalid in ('ULYTAU_SECRET', 'rtsp://secret@host', 'lowercase_SOURCE', 'ENV:TEST_CAMERA_SOURCE'):
        assert client.put('/api/admin/camera-sources/CAM-01', headers=dict(admin, **{'If-Match': saved.headers['etag']}),
                          json={'source_env': invalid}).status_code == 422
    assert client.get('/api/admin/camera-sources', headers=token(client, 'inspector')).status_code == 403


def test_coordinates_clear_as_pair_and_cannot_be_invented(client):
    headers = token(client, 'admin')
    settings = client.get('/api/settings', headers=headers).json()
    settings['cameras'][0].update(latitude=43.25, longitude=76.9)
    saved = client.put('/api/settings', headers=headers, json=settings)
    assert saved.status_code == 200
    assert saved.json()['worker_restart_required'] is False
    settings['cameras'][0].update(latitude=None, longitude=None)
    assert client.put('/api/settings', headers=headers, json=settings).status_code == 200
    actual = client.get('/api/settings', headers=headers).json()['cameras'][0]
    assert actual['latitude'] is actual['longitude'] is None
    for lat, lon in ((91, 76), (43, 181), (43, None)):
        settings['cameras'][0].update(latitude=lat, longitude=lon)
        assert client.put('/api/settings', headers=headers, json=settings).status_code == 422


def test_camera_inventory_paginates_and_get_never_creates_incidents(client, app_state, monkeypatch):
    raw = copy.deepcopy(app_state.settings)
    raw['cameras'] = [dict(raw['cameras'][0], id=f'CAM-{i:04}', monitoring_enabled=True,
                           address=f'Synthetic address {i}') for i in range(640)]
    config.save(raw)
    headers = token(client)
    observed_ids = []
    read = runtime.read_statuses
    def observed_read(**kwargs):
        observed_ids.append(kwargs.get('camera_ids'))
        return read(**kwargs)
    monkeypatch.setattr(runtime, 'read_statuses', observed_read)
    data = client.get('/api/cameras?offset=600&limit=40', headers=headers).json()
    assert data['total'] == 640 and len(data['items']) == 40
    assert data['items'][0]['id'] == 'CAM-0600'
    assert data['items'][0]['health']['state'] == 'unknown'
    assert observed_ids == [[f'CAM-{i:04}' for i in range(600, 640)]]
    assert len(client.get('/api/cameras?q=CAM-0639', headers=headers).json()['items']) == 1
    assert not db.query('SELECT * FROM camera_health')
    assert not db.query('SELECT * FROM camera_incidents')
    assert not db.query('SELECT * FROM notification_jobs')


def test_incident_api_keeps_observed_time_address_and_delivery_status(client, app_state):
    raw = copy.deepcopy(app_state.settings)
    raw['cameras'][0]['monitoring_enabled'] = True
    config.save(raw)
    def state(t, status):
        return {'CAM-01': {'state': status, 'updated_at': t, 'source_kind': 'live',
                           'error_code': 'stream_interrupted', 'camera_revision': runtime.camera_config_revision('CAM-01'),
                           'detector_ready': True, 'ocr_ready': True}}
    monitoring.scan(now=100, statuses=state(100, 'running'))
    monitoring.scan(now=101, statuses=state(101, 'error'))
    monitoring.scan(now=116, statuses=state(116, 'error'))
    headers = token(client)
    response = client.get('/api/camera-incidents?status=open&camera_id=CAM-01', headers=headers)
    item = response.json()['items'][0]
    assert item['started_t'] == 101 and item['detected_t'] == 116
    assert item['address'] == raw['cameras'][0]['address']
    assert item['notifications'] == []
    assert client.get('/api/camera-incidents/1', headers=headers).json() == item
    assert client.get('/api/camera-incidents/999', headers=headers).status_code == 404
    assert client.put('/api/camera-incidents/1/read').status_code == 401
    marked = client.put('/api/camera-incidents/1/read', headers=headers).json()
    assert marked['acknowledged_t'] > 0
    assert client.put('/api/camera-incidents/1/read', headers=headers).json() == marked
    other_user = token(client, 'admin')
    assert client.get('/api/camera-incidents/1', headers=other_user).json()['acknowledged_t'] is None
    refreshed = client.get('/api/camera-incidents?status=open', headers=headers).json()['items'][0]
    assert refreshed['acknowledged_t'] == marked['acknowledged_t']
    assert refreshed['closed_t'] is None and refreshed['recovered_t'] is None
    assert db.query('SELECT COUNT(*) n FROM camera_incident_reads')[0]['n'] == 1
    assert not db.query('SELECT * FROM notification_jobs')



def test_camera_revision_ignores_recipient_and_other_camera_changes(app_state):
    raw = copy.deepcopy(app_state.settings)
    before = runtime.camera_config_revision('CAM-01')
    raw['notifications']['gmail_enabled'] = True
    raw['cameras'][1]['fps_process'] = 7
    raw['cameras'][0].update(latitude=43, longitude=76, monitoring_enabled=True)
    raw['cameras'][0]['fps_process'] = 5.0
    config.save(raw)
    assert runtime.camera_config_revision('CAM-01') == before
    raw['yellow_line']['cure_sec'] = 90
    config.save(raw)
    assert runtime.camera_config_revision('CAM-01') != before


@pytest.mark.parametrize('flag,value', [('enabled', False), ('maintenance', True)])
def test_disabled_camera_cannot_be_started_manually(app_state, flag, value):
    from backend.worker import resolve_camera
    raw = copy.deepcopy(app_state.settings)
    raw['cameras'][0][flag] = value
    config.save(raw)
    with pytest.raises(ValueError, match='отключена'):
        resolve_camera('CAM-01', source='rtsp://camera.example/stream')
