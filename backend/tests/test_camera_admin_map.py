"""Map inventory, private stream form and retiring cameras without history loss."""
import json
import time

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from backend.app import auth, config, db, monitoring, runtime
from backend.app.main import app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(auth.USERS, 'inspector', 'inspector-test')
    monkeypatch.setattr(auth, 'login_limiter', auth.LoginLimiter())
    with TestClient(app) as value:
        yield value


def token(client, role='admin'):
    result = client.post('/api/login', json={'username': role, 'password': role + '-test'})
    assert result.status_code == 200
    return {'Authorization': 'Bearer ' + result.json()['token']}


def versioned(client, actor):
    return dict(actor, **{'If-Match': client.get('/api/settings', headers=actor).headers['etag']})


def test_map_contains_whole_fleet_for_every_role_independent_of_list_page(client, app_state):
    raw = config.raw_settings()
    raw['cameras'] = [dict(raw['cameras'][0], id=f'CAM-{i:04d}', monitoring_enabled=True,
                           latitude=47.0 + i / 10000, longitude=67.0,
                           stream_url='rtsp://private:never-reflect-this@camera.invalid/live') for i in range(640)]
    raw['zones'] = []
    config.save(raw)
    assert client.get('/api/map/cameras').status_code == 401
    for role in ('operator', 'inspector', 'admin'):
        headers = token(client, role)
        page = client.get('/api/cameras?limit=20&offset=600', headers=headers).json()
        assert len(page['items']) == 20 and page['total'] == 640
        response = client.get('/api/map/cameras', headers=headers)
        data = response.json()
        assert data['total'] == data['located_count'] == len(data['items']) == 640
        assert data['items'][-1]['id'] == 'CAM-0639'
        assert {item['health']['state'] for item in data['items']} == {'unknown'}
        assert 'never-reflect-this' not in response.text
        assert 'stream_url' not in response.text and 'source_env' not in response.text
        assert response.headers['cache-control'] == 'private, no-store'
    assert not db.query('SELECT * FROM camera_incidents')
    assert not db.query('SELECT * FROM notification_jobs')


def test_map_reports_confirmed_outage_then_unknown_if_monitor_is_stale(client, monkeypatch):
    raw = config.raw_settings()
    raw['cameras'] = [dict(raw['cameras'][0], monitoring_enabled=True, latitude=47.8, longitude=67.7)]
    raw['zones'] = []
    raw['monitoring'] = dict(monitoring.DEFAULTS, failure_after_sec=10)
    config.save(raw)
    def states(now, status):
        return {'CAM-01': {'state': status, 'updated_at': now, 'source_kind': 'live',
                           'error_code': 'stream_interrupted', 'camera_revision': runtime.camera_config_revision('CAM-01'),
                           'detector_ready': True, 'ocr_ready': True}}
    monitoring.scan(now=100, statuses=states(100, 'running'))
    monitoring.scan(now=101, statuses=states(101, 'error'))
    monitoring.scan(now=111, statuses=states(111, 'error'))
    monkeypatch.setattr(time, 'time', lambda: 111.)
    monkeypatch.setattr(runtime, 'read_statuses', lambda **kwargs: states(111, 'error'))
    headers = token(client, 'operator')
    health = client.get('/api/map/cameras', headers=headers).json()['items'][0]['health']
    assert health['state'] == 'offline' and health['unhealthy_since'] == 101
    monkeypatch.setattr(time, 'time', lambda: 1000.)
    assert client.get('/api/map/cameras', headers=headers).json()['items'][0]['health']['state'] == 'unknown'
    assert len(db.query('SELECT * FROM camera_incidents')) == 1


def test_direct_source_is_write_only_revision_guarded_and_changes_worker_revision(client, app_state, caplog):
    actor = token(client)
    headers = versioned(client, actor)
    before = runtime.camera_config_revision('CAM-01')
    private = 'rtsps://synthetic:do-not-reflect-source@192.0.2.7:322/live'
    payload = {'source_url': private}
    route = '/api/admin/camera-sources/CAM-01'
    assert client.put(route, headers=actor, json=payload).status_code == 428
    for role in ('operator', 'inspector'):
        assert client.put(route, headers=versioned(client, token(client, role)), json=payload).status_code == 403
    response = client.put(route, headers=headers, json=payload)
    assert response.status_code == 200 and response.json()['worker_restart_required']
    assert client.put(route, headers=headers, json=payload).status_code == 412
    assert config.raw_settings()['cameras'][0]['stream_url'] == private
    assert runtime.camera_config_revision('CAM-01') != before
    for endpoint in ('/api/admin/camera-sources', '/api/settings', '/api/cameras', '/api/map/cameras'):
        result = client.get(endpoint, headers=actor)
        assert 'do-not-reflect-source' not in result.text
    assert private not in caplog.text
    audit = config.raw_settings()['camera_registry']['audit']
    assert audit[-1]['action'] == 'source_changed' and audit[-1]['actor'] == 'admin'
    assert 'do-not-reflect-source' not in json.dumps(audit)
    assert not db.query('SELECT * FROM notification_jobs')


@pytest.mark.parametrize('value', [
    'file:///do-not-reflect/local.jpg', 'https://do-not-reflect.invalid/video',
    'rtsp://private:do-not-reflect@host:bad/live', 'rtsp://private:do-not-reflect@host:70000/live',
    'rtsp://private:do-not-reflect@host/live\n', 'rtsp://private:do-not-reflect@host/live#fragment',
    'ENV:do-not-reflect_SOURCE', {'nested': 'do-not-reflect'}, '',
])
def test_invalid_source_cannot_disclose_credentials_or_change_configuration(client, app_state, value):
    actor = token(client)
    before = app_state.config_path.read_bytes()
    response = client.put('/api/admin/camera-sources/CAM-01', headers=versioned(client, actor), json={'source_url': value})
    assert response.status_code == 422
    assert 'do-not-reflect' not in response.text
    assert app_state.config_path.read_bytes() == before


def test_source_modes_are_exclusive(client):
    actor = token(client)
    for payload in ({}, {'source_env': 'CAM01_SOURCE', 'source_url': 'rtsp://camera.invalid/live'}):
        assert client.put('/api/admin/camera-sources/CAM-01', headers=versioned(client, actor), json=payload).status_code == 422


def test_camera_delete_is_admin_only_atomic_and_preserves_history_and_evidence(client, app_state):
    actor = token(client)
    before = config.raw_settings()
    frame = app_state.frames / 'retained-evidence.jpg'
    Image.new('RGB', (32, 24), (12, 34, 56)).save(frame)
    vid = db.insert('violations', {'plate': '689 BAK 20', 'status': 'fixed', 'camera_id': 'CAM-01',
                                 'detected_t': 100., 'fixed_t': 220., 'shot_detect': str(frame), 'shot_fix': str(frame)})
    incident = db.insert('camera_incidents', {'camera_id': 'CAM-01', 'address': 'Synthetic',
                                            'started_t': 100., 'detected_t': 115., 'reason': 'worker_stale'})
    for role in ('operator', 'inspector'):
        assert client.delete('/api/admin/cameras/CAM-01', headers=versioned(client, token(client, role))).status_code == 403
    assert client.delete('/api/admin/cameras/CAM-01', headers=actor).status_code == 428
    headers = versioned(client, actor)
    result = client.delete('/api/admin/cameras/CAM-01', headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()['history_preserved'] is True
    assert result.json()['removed_zones'] == sum(zone['camera_id'] == 'CAM-01' for zone in before['zones'])
    saved = config.raw_settings()
    assert all(camera['id'] != 'CAM-01' for camera in saved['cameras'])
    assert all(zone['camera_id'] != 'CAM-01' for zone in saved['zones'])
    assert 'CAM-01' in saved['camera_registry']['retired']
    assert runtime.camera_config_revision('CAM-01') == 'removed'
    assert client.get(f'/api/violations/{vid}/evidence/detected', headers=actor).status_code == 200
    assert client.get(f'/api/camera-incidents/{incident}', headers=actor).status_code == 200
    assert client.get('/api/cameras/CAM-01/frame', headers=actor).status_code == 404
    assert client.delete('/api/admin/cameras/CAM-01', headers=headers).status_code == 412
    assert client.delete('/api/admin/cameras/CAM-01', headers=versioned(client, actor)).status_code == 404
    # The legacy bulk-settings route cannot resurrect an old camera ID and mix
    # its historical evidence with a physically different camera.
    public_old = config.public_settings(raw=before)['cameras']
    unchanged = app_state.config_path.read_bytes()
    assert client.put('/api/settings', headers=versioned(client, actor), json={'cameras': public_old}).status_code == 422
    assert app_state.config_path.read_bytes() == unchanged


def test_bulk_camera_removal_also_retires_id(client):
    actor = token(client)
    before = config.public_settings()
    remaining = [camera for camera in before['cameras'] if camera['id'] != 'CAM-01']
    result = client.put('/api/settings', headers=versioned(client, actor), json={'cameras': remaining, 'zones': []})
    assert result.status_code == 200
    assert 'CAM-01' in config.raw_settings()['camera_registry']['retired']
    assert client.put('/api/settings', headers=versioned(client, actor), json={'cameras': before['cameras']}).status_code == 422
