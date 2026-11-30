"""Team preferences through the real API and watchdog, with no external sends."""
import copy
import json
import time

from fastapi.testclient import TestClient
import pytest

from backend.app import auth, config, db, monitoring, runtime
from backend.app.main import app
from backend.app.notify import channels, outbox, telegram_binding


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(auth.USERS, 'inspector', 'inspector-test')
    for key in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID', 'GMAIL_USERNAME',
                'GMAIL_APP_PASSWORD', 'WHATSAPP_ACCESS_TOKEN', 'WHATSAPP_PHONE_NUMBER_ID',
                'WHATSAPP_API_VERSION'):
        monkeypatch.delenv(key, raising=False)
    with TestClient(app) as value:
        yield value


def login(client, role='admin'):
    response = client.post('/api/login', json={'username': role, 'password': role + '-test'})
    assert response.status_code == 200
    return {'Authorization': 'Bearer ' + response.json()['token']}


def member(**changes):
    payload = {'name': 'Сотрудник испытательной команды', 'role': 'technician',
               'contacts': {'gmail': 'synthetic.team@example.com',
                            'whatsapp': '8 (700) 000-00-01',
                            'telegram_username': '@synthetic_team'},
               'platforms': ['gmail', 'whatsapp', 'telegram']}
    payload.update(changes)
    return payload


def revision(client, headers):
    response = client.get('/api/admin/team', headers=headers)
    assert response.status_code == 200
    return dict(headers, **{'If-Match': response.headers['etag']})


def create(client, headers, payload=None):
    response = client.post('/api/admin/team', json=payload or member(),
                           headers=revision(client, headers))
    assert response.status_code == 201, response.text
    return response


ROUTES = [
    ('GET', '/api/admin/team', None),
    ('POST', '/api/admin/team', member()),
    ('PUT', '/api/admin/team/tm_unknown', member()),
    ('DELETE', '/api/admin/team/tm_unknown', None),
    ('POST', '/api/admin/team/tm_unknown/telegram/start', None),
    ('POST', '/api/admin/team/tm_unknown/telegram/check', None),
    ('DELETE', '/api/admin/team/tm_unknown/telegram', None),
    ('PUT', '/api/admin/notification-platforms', {}),
]


@pytest.mark.parametrize('method,path,payload', ROUTES)
@pytest.mark.parametrize('role,status', [(None, 401), ('operator', 403), ('inspector', 403)])
def test_team_routes_require_admin_before_any_outbound_call(client, monkeypatch, method, path, payload, role, status):
    def forbidden(*args, **kwargs):
        pytest.fail('Unauthorized request reached Telegram provider integration')
    monkeypatch.setattr(telegram_binding, 'start', forbidden)
    monkeypatch.setattr(telegram_binding, 'confirm', forbidden)
    headers = login(client, role) if role else {}
    response = client.request(method, path, json=payload, headers=headers)
    assert response.status_code == status
    assert not db.query('SELECT * FROM notification_jobs')


@pytest.mark.parametrize('method,path,payload', ROUTES[1:])
def test_every_write_requires_a_revision_before_binding_or_mutation(client, monkeypatch, method, path, payload):
    def forbidden(*args, **kwargs):
        pytest.fail('Missing revision reached Telegram integration')
    monkeypatch.setattr(telegram_binding, 'start', forbidden)
    monkeypatch.setattr(telegram_binding, 'confirm', forbidden)
    before = config.raw_settings_snapshot()
    assert client.request(method, path, json=payload, headers=login(client)).status_code == 428
    assert config.raw_settings_snapshot() == before


def test_crud_normalizes_contacts_preserves_worker_and_never_creates_login(client, app_state):
    admin = login(client)
    accounts = dict(auth.USERS)
    worker_revision = runtime.camera_config_revision('CAM-01')
    initial = revision(client, admin)
    response = create(client, admin, member(role='admin'))
    item = response.json()['member']
    ident = item['id']
    assert item['contacts']['whatsapp'] == '+77000000001'
    assert item['topics'] == ['camera_offline']
    assert item['telegram']['status'] == 'needs_binding'
    assert item['delivery']['telegram']['status'] == 'binding_required'
    assert item['delivery']['gmail']['status'] == 'platform_disabled'
    assert client.post('/api/admin/team', json=member(name='Конфликт'), headers=initial).status_code == 412
    body = member(name='Обновлённый сотрудник', enabled=False, platforms=['gmail'], role='admin')
    edited = client.put('/api/admin/team/' + ident, json=body,
                        headers=dict(admin, **{'If-Match': response.headers['etag']}))
    assert edited.status_code == 200, edited.text
    assert edited.json()['member']['id'] == ident
    assert edited.json()['member']['delivery']['gmail']['status'] == 'disabled'
    persisted = json.loads(app_state.config_path.read_text(encoding='utf-8'))['notifications']['team']['members']
    assert len(persisted) == 1 and persisted[0]['name'] == body['name']
    assert auth.USERS == accounts
    assert runtime.camera_config_revision('CAM-01') == worker_revision
    assert not db.query('SELECT * FROM notification_jobs')
    removed = client.delete('/api/admin/team/' + ident, headers=revision(client, admin))
    assert removed.status_code == 200 and removed.json() == {'ok': True, 'id': ident}
    assert client.get('/api/admin/team', headers=admin).json()['members'] == []
    assert client.delete('/api/admin/team/' + ident, headers=revision(client, admin)).status_code == 404


def test_contacts_and_binding_internals_do_not_leak_into_public_settings(client):
    admin = login(client)
    response = create(client, admin)
    ident = response.json()['member']['id']
    # Simulate internal pending metadata. The public projection must whitelist,
    # not return an arbitrary stored object even when it is stale/invalid.
    raw = config.raw_settings()
    raw['notifications']['team']['members'][0]['telegram_pending'] = {'nonce_hash': 'private-pending-hash'}
    raw['notifications']['team']['members'][0]['telegram_binding'] = {'credential_fingerprint': 'private-bot-fingerprint'}
    config.save(raw)
    for path in ('/api/settings', '/api/system'):
        public = client.get(path, headers=login(client, 'operator'))
        assert public.status_code == 200
        for private in (ident, 'synthetic.team@example.com', '+77000000001', '@synthetic_team',
                        'private-pending-hash', 'private-bot-fingerprint'):
            assert private not in public.text
    projection = client.get('/api/admin/team', headers=admin)
    assert projection.status_code == 200
    assert 'private-pending-hash' not in projection.text
    assert 'private-bot-fingerprint' not in projection.text


def test_platform_settings_keep_roster_raw_secrets_and_allow_no_selected_people(client, app_state, monkeypatch):
    admin = login(client)
    for key in ('TELEGRAM_BOT_TOKEN', 'GMAIL_APP_PASSWORD', 'WHATSAPP_ACCESS_TOKEN'):
        monkeypatch.setenv(key, 'synthetic-secret-' + key)
    create(client, admin, member(platforms=[]))
    before = copy.deepcopy(config.raw_settings()['notifications'])
    payload = {'gmail_enabled': True, 'telegram_enabled': True, 'whatsapp_enabled': True,
               'whatsapp': {'template_name': 'synthetic_camera_alert', 'language': 'ru'}}
    headers = revision(client, admin)
    response = client.put('/api/admin/notification-platforms', json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {'ok': True, 'worker_restart_required': False, 'delivery_verified': False}
    assert client.put('/api/admin/notification-platforms', json=payload, headers=headers).status_code == 412
    saved = config.raw_settings()['notifications']
    for key in ('team', 'recipients', 'telegram_bot_token', 'smtp'):
        assert saved[key] == before[key]
    assert 'synthetic-secret-' not in app_state.config_path.read_text(encoding='utf-8')
    assert not db.query('SELECT * FROM notification_jobs')
    data = client.get('/api/admin/notifications', headers=admin).json()
    assert data['team_managed'] is True and data['readiness']['gmail']['configuration_complete'] is False
    assert 'recipients' in data['readiness']['gmail']['missing']
    assert client.put('/api/admin/notification-platforms', headers=revision(client, admin),
                      json=dict(payload, telegram_bot_token='must-not-be-accepted')).status_code == 422


def test_legacy_endpoint_cannot_overwrite_managed_contacts(client):
    admin = login(client)
    create(client, admin)
    response = client.get('/api/admin/notifications', headers=admin)
    payload = {key: value for key, value in response.json().items()
               if key not in ('readiness', 'legacy_email_enabled', 'team_managed')}
    payload['recipients'] = {'telegram': [], 'gmail': [], 'whatsapp': []}
    before = config.raw_settings_snapshot()
    denied = client.put('/api/admin/notifications', json=payload,
                        headers=dict(admin, **{'If-Match': response.headers['etag']}))
    assert denied.status_code == 409 and denied.json()['code'] == 'team_managed_recipients'
    assert config.raw_settings_snapshot() == before


def test_http_preferences_drive_exact_watchdog_recipients_without_duplicate_incidents(client, monkeypatch):
    admin = login(client)
    first = create(client, admin, member(platforms=['gmail', 'whatsapp'])).json()['member']
    create(client, admin, member(name='Сотрудник по материалам', role='inspector',
        contacts={'gmail': 'synthetic.review@example.com'}, platforms=['gmail'], topics=['violations']))
    response = client.put('/api/admin/notification-platforms', headers=revision(client, admin),
        json={'gmail_enabled': True, 'whatsapp_enabled': True,
              'whatsapp': {'template_name': 'synthetic_camera_alert', 'language': 'ru'}})
    assert response.status_code == 200
    raw = config.raw_settings()
    raw['cameras'][0]['monitoring_enabled'] = True
    config.save(raw)
    for stamp, state in ((100, 'running'), (101, 'error'), (116, 'error'), (150, 'error')):
        monitoring.scan(now=stamp, statuses={'CAM-01': {'state': state, 'updated_at': stamp,
            'source_kind': 'live', 'error_code': 'stream_interrupted', 'camera_revision': runtime.camera_config_revision('CAM-01'), 'detector_ready': True, 'ocr_ready': True}})
    assert len(db.query('SELECT * FROM camera_incidents')) == 1
    jobs = db.query('SELECT * FROM notification_jobs ORDER BY channel')
    assert [(job['channel'], job['recipient_target']) for job in jobs] == [
        ('gmail', 'synthetic.team@example.com'), ('whatsapp', '77000000001')]
    assert all(job['topic'] == 'camera_offline' and job['recipient_key'].startswith(first['id']) for job in jobs)
    assert all(raw['cameras'][0]['address'] in job['text'] and 'CAM-01' in job['text'] for job in jobs)
    sent = []
    def gmail(subject, text, image, target):
        sent.append(('gmail', target))
        return channels.DeliveryResult('delivered')
    def whatsapp(text, image, target, payload):
        sent.append(('whatsapp', target))
        return channels.DeliveryResult('delivered')
    monkeypatch.setattr(channels, 'send_gmail', gmail)
    monkeypatch.setattr(channels, 'send_whatsapp', whatsapp)
    assert outbox.process_due(now=time.time() + 1) == 2
    assert outbox.process_due(now=time.time() + 2) == 0
    assert sent == [('gmail', 'synthetic.team@example.com'), ('whatsapp', '77000000001')]
    # These are adapter test results, not proof of real provider delivery.
    assert {job['status'] for job in db.query('SELECT * FROM notification_jobs')} == {'delivered'}


def test_telegram_binding_errors_remain_actionable_and_do_not_claim_delivery(client, monkeypatch):
    admin = login(client)
    ident = create(client, admin).json()['member']['id']
    response = client.post(f'/api/admin/team/{ident}/telegram/start', headers=revision(client, admin))
    assert response.status_code == 503 and response.json()['code'] == 'missing_credentials'
    def rate_limited(*args, **kwargs):
        raise telegram_binding.BindingError('rate_limited', retry_after=17)
    monkeypatch.setattr(telegram_binding, 'confirm', rate_limited)
    response = client.post(f'/api/admin/team/{ident}/telegram/check', headers=revision(client, admin))
    assert response.status_code == 429 and response.headers['retry-after'] == '17'
    assert response.json()['code'] == 'rate_limited'
    assert not db.query('SELECT * FROM notification_jobs')
