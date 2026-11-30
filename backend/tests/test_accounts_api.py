"""HTTP boundaries for individual accounts; no real recipients or credentials."""
from fastapi.testclient import TestClient
import pytest

from backend.app import accounts, auth, config, runtime
from backend.app.main import app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(auth.USERS, 'inspector', 'inspector-test')
    monkeypatch.setattr(auth, 'login_limiter', auth.LoginLimiter())
    with TestClient(app) as value:
        yield value


def login(client, username='admin', password='admin-test'):
    result = client.post('/api/login', json={'username': username, 'password': password})
    assert result.status_code == 200, result.text
    return {'Authorization': 'Bearer ' + result.json()['token']}, result.json()


def write_headers(client, actor, route='/api/admin/users'):
    response = client.get(route, headers=actor)
    assert response.status_code == 200
    return dict(actor, **{'If-Match': response.headers['etag']})


def create(client, actor, username, role):
    response = client.post('/api/admin/users', headers=write_headers(client, actor), json={
        'username': username, 'display_name': 'Синтетический сотрудник', 'role': role,
        'enabled': True, 'password': 'synthetic-' + username + '-password'})
    assert response.status_code == 201, response.text
    return response.json()['user']


def test_two_individual_accounts_of_every_role_have_role_permissions(client):
    administrator, _ = login(client)
    before = runtime.camera_config_revision('CAM-01')
    users = [create(client, administrator, f'{role}_{index}', role)
             for role in ('operator', 'inspector', 'admin') for index in (1, 2)]
    assert len({item['id'] for item in users}) == 6
    for user in users:
        headers, result = login(client, user['username'], 'synthetic-' + user['username'] + '-password')
        assert result['role'] == user['role']
        assert result['user']['username'] == user['username']
        assert result['user']['id'] == user['id']
        for endpoint in ('/api/me', '/api/cameras', '/api/map/cameras', '/api/cases', '/api/analytics'):
            assert client.get(endpoint, headers=headers).status_code == 200
        expected = 200 if user['role'] == 'admin' else 403
        assert client.get('/api/admin/users', headers=headers).status_code == expected
        assert client.get('/api/admin/camera-sources', headers=headers).status_code == expected
        if user['role'] != 'admin':
            assert client.delete('/api/admin/cameras/CAM-01', headers=headers).status_code == 403
            assert client.put('/api/settings', json={'cameras': []}, headers=headers).status_code == 403
        public = client.get('/api/settings', headers=headers).text
        assert 'password_hash' not in public and 'accounts' not in public
    # Account/contact changes must not restart video processing.
    assert runtime.camera_config_revision('CAM-01') == before


def test_directory_requires_admin_and_revision_on_every_mutation(client):
    assert client.get('/api/admin/users').status_code == 401
    assert client.get('/api/me').status_code == 401
    actor, _ = login(client)
    operator, _ = login(client, 'operator', 'operator-test')
    payload = {'username': 'new_person', 'display_name': 'Сотрудник', 'role': 'operator', 'password': 'synthetic-person-password'}
    assert client.post('/api/admin/users', headers=operator, json=payload).status_code == 403
    assert client.post('/api/admin/users', headers=actor, json=payload).status_code == 428
    stale = write_headers(client, actor)
    first = client.post('/api/admin/users', headers=stale, json=payload)
    assert first.status_code == 201
    assert client.post('/api/admin/users', headers=stale, json={**payload, 'username': 'another_person'}).status_code == 412
    target = first.json()['user']
    path = '/api/admin/users/' + target['id']
    changed = client.put(path, headers=write_headers(client, actor), json={
        'display_name': 'Новое имя', 'role': 'operator', 'enabled': True, 'version': target['version']})
    assert changed.status_code == 200
    assert client.delete(path + '?version=1', headers=write_headers(client, actor)).status_code == 409


def test_password_reset_disable_and_delete_revoke_existing_http_sessions(client):
    actor, _ = login(client)
    target = create(client, actor, 'individual_operator', 'operator')
    old, _ = login(client, target['username'], 'synthetic-individual_operator-password')
    path = '/api/admin/users/' + target['id']
    reset = client.post(path + '/password', headers=write_headers(client, actor),
                        json={'password': 'synthetic-new-password', 'version': target['version']})
    assert reset.status_code == 200
    assert client.get('/api/cameras', headers=old).status_code == 401
    current, _ = login(client, target['username'], 'synthetic-new-password')
    disabled = client.put(path, headers=write_headers(client, actor), json={
        'display_name': target['display_name'], 'role': 'operator', 'enabled': False,
        'version': reset.json()['user']['version']})
    assert disabled.status_code == 200
    assert client.get('/api/map/cameras', headers=current).status_code == 401
    assert client.post('/api/login', json={'username': target['username'], 'password': 'synthetic-new-password'}).status_code == 401
    removed = client.delete(path + '?version=' + str(disabled.json()['user']['version']), headers=write_headers(client, actor))
    assert removed.status_code == 200
    reused = client.post('/api/admin/users', headers=write_headers(client, actor), json={
        'username': target['username'], 'display_name': 'Другой человек', 'role': 'operator', 'password': 'synthetic-another-password'})
    assert reused.status_code == 409


def test_self_service_password_change_never_requires_admin(client):
    actor, _ = login(client)
    target = create(client, actor, 'self_inspector', 'inspector')
    headers, _ = login(client, target['username'], 'synthetic-self_inspector-password')
    me = client.get('/api/me', headers=headers)
    result = client.post('/api/me/password', headers=dict(headers, **{'If-Match': me.headers['etag']}), json={
        'current_password': 'synthetic-self_inspector-password', 'new_password': 'synthetic-self-new-password',
        'version': me.json()['version']})
    assert result.status_code == 200, result.text
    assert result.json()['session_revoked'] is True
    assert client.get('/api/me', headers=headers).status_code == 401
    login(client, target['username'], 'synthetic-self-new-password')


def test_password_and_hash_never_enter_success_or_validation_responses(client, app_state):
    actor, _ = login(client)
    target = create(client, actor, 'private_person', 'operator')
    directory = client.get('/api/admin/users', headers=actor)
    assert 'synthetic-private_person-password' not in directory.text
    assert 'password_hash' not in directory.text and 'session_version' not in directory.text
    stored = app_state.config_path.read_text(encoding='utf-8')
    assert 'synthetic-private_person-password' not in stored and 'pbkdf2_sha256$' in stored
    sentinel = 'do-not-reflect-this-password'
    for route, body in (
        ('/api/admin/users', {'username': 'bad', 'display_name': 'Invalid', 'role': 'superuser', 'password': sentinel}),
        ('/api/admin/users/' + target['id'] + '/password', {'password': {'nested': sentinel}, 'version': 1}),
        ('/api/me/password', {'current_password': sentinel, 'new_password': 'short', 'version': True}),
        ('/api/login', {'username': [], 'password': sentinel}),
    ):
        result = client.post(route, json=body, headers=write_headers(client, actor))
        assert result.status_code == 422, result.text
        assert sentinel not in result.text
        assert all('input' not in item and 'ctx' not in item for item in result.json()['detail'])


def test_personal_account_bootstrap_has_no_fixed_role_backdoor(client):
    raw = config.raw_settings()
    raw['accounts'] = accounts.build_initial_store([
        accounts.CreateIn(username='first_admin', display_name='Администратор', role='admin', password='synthetic-bootstrap-password'),
        accounts.CreateIn(username='first_employee', display_name='Сотрудник', role='inspector', password='synthetic-employee-password'),
    ])
    config.save(raw)
    for role in ('operator', 'inspector', 'admin'):
        assert client.post('/api/login', json={'username': role, 'password': role + '-test'}).status_code == 401
    headers, _ = login(client, 'first_employee', 'synthetic-employee-password')
    assert client.get('/api/map/cameras', headers=headers).status_code == 200
