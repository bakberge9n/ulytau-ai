"""Exercise real channel construction with local bytes and a blocked transport."""
from io import BytesIO
import json

from PIL import Image
import pytest

from backend.app import config, db
from backend.app.notify import channels, outbox
from backend.app.notify.channels import send_telegram as real_telegram, send_email as real_email
from backend.tests.test_api import violation_row


def configured(app_state):
    app_state.settings['notifications'].update(
        telegram_enabled=True, email_enabled=True,
        telegram_bot_token='synthetic-token', telegram_chat_id='synthetic-chat',
        smtp={'host': 'mail.invalid', 'port': 587, 'user': 'sender@invalid',
              'password': 'synthetic-password', 'to': 'recipient@invalid'})
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding='utf-8')
    config.load(force=True)


def jpeg():
    data = BytesIO()
    Image.new('RGB', (32, 24), 'yellow').save(data, format='JPEG')
    return data.getvalue()


@pytest.mark.parametrize('channel', ['telegram', 'email'])
@pytest.mark.parametrize('invalid', ['outside', 'truncated', 'missing'])
def test_bad_attachment_fails_before_any_transport(app_state, monkeypatch, channel, invalid):
    configured(app_state)
    if invalid == 'outside':
        path = app_state.frames.parent / 'private.jpg'
        path.write_bytes(jpeg())
    else:
        path = app_state.frames / 'frame.jpg'
        if invalid == 'truncated':
            path.write_bytes(b'\xff\xd8\xff')
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError('No network is allowed')
    monkeypatch.setattr(channels.urllib.request, 'urlopen', forbidden)
    monkeypatch.setattr(channels.smtplib, 'SMTP', forbidden)
    result = real_telegram('test', str(path)) if channel == 'telegram' else real_email('test', 'test', str(path))
    assert result == channels.DeliveryResult('failed', 'invalid_evidence')
    assert calls == []


def test_telegram_sends_only_validated_attachment_bytes(app_state, monkeypatch):
    configured(app_state)
    path = app_state.frames / 'frame.jpg'
    content = jpeg()
    path.write_bytes(content)
    requests = []
    class Reply(BytesIO):
        pass
    def transport(request, **kwargs):
        requests.append(request)
        return Reply(b'{"ok": true}')
    monkeypatch.setattr(channels.urllib.request, 'urlopen', transport)
    assert real_telegram('synthetic test', str(path)).status == 'delivered'
    assert len(requests) == 1 and content in requests[0].data
    assert requests[0].full_url.endswith('/sendPhoto')


def test_candidate_is_not_presented_as_verified_plate(app_state):
    configured(app_state)
    identifier = violation_row(plate='6B9BAK2O', plate_valid=0)
    outbox.enqueue('violations', identifier)
    jobs = outbox.summaries('violations', identifier)
    assert len(jobs) == 2
    text = db.query('SELECT text FROM notification_jobs')[0]['text']
    assert 'Кандидат OCR (требует проверки): 6B9BAK2O' in text
    assert '\nГРНЗ: 6B9BAK2O' not in text
