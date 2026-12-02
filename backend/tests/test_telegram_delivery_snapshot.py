"""Freeze sender identity between outbox authorization and transport; local HTTP only."""
from io import BytesIO
import json
import time

import pytest

from backend.app import config, db, team
from backend.app.notify import channels, outbox, settings, telegram_binding
from backend.app.notify.channels import send_telegram as real_telegram


FIRST_TOKEN = "123456789:" + "A" * 35
NEXT_TOKEN = "987654321:" + "B" * 35


@pytest.fixture(autouse=True)
def isolated_sender(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    def blocked(*args, **kwargs):
        raise AssertionError("This test requires a local HTTP fake")
    monkeypatch.setattr(channels.urllib.request, "urlopen", blocked)


def notification_job(app_state, raw):
    app_state.settings["notifications"] = raw
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    incident = db.insert("camera_incidents", {"camera_id": "SYNTHETIC-CAM", "address": "Test location",
        "started_t": 100, "detected_t": 130, "last_healthy_t": 99, "reason": "stream_interrupted"})
    outbox.enqueue_camera_incident(incident)
    return db.query("SELECT * FROM notification_jobs")[0]


def verified_member():
    member = team._new_member(team.MemberIn.model_validate({"name": "Synthetic recipient",
        "contacts": {"telegram_username": "@demo_worker"}, "platforms": ["telegram"],
        "topics": ["camera_offline"]}).model_dump())
    # The binding proof is tested separately. Here a valid saved binding makes
    # the delivery authorization guard depend on one exact sender credential.
    member["telegram_binding"] = {"chat_id": "421001", "bot_id": "123456789",
        "username": "@demo_worker", "bot_username": "DemoGuardBot", "verified_t": int(time.time()),
        "credential_fingerprint": telegram_binding._fingerprint(FIRST_TOKEN)}
    return member


def record_http(monkeypatch):
    urls = []
    def accepted(request, timeout):
        urls.append(request.full_url)
        return BytesIO(b'{"ok":true,"result":{"message_id":1}}')
    monkeypatch.setattr(channels, "send_telegram", real_telegram)
    monkeypatch.setattr(channels.urllib.request, "urlopen", accepted)
    return urls


def test_telegram_photo_keeps_russian_caption_and_card_link(app_state, monkeypatch):
    from PIL import Image

    frame = app_state.frames / "fixation.jpg"
    Image.new("RGB", (16, 16), "blue").save(frame)
    caption = "Зафиксировано · карточка №2\nhttps://guard.example.org/#/violations/2"
    calls = []

    def accepted(request, timeout):
        calls.append(request)
        return BytesIO(b'{"ok":true,"result":{"message_id":1}}')

    monkeypatch.setattr(channels.urllib.request, "urlopen", accepted)
    result = real_telegram(caption, str(frame), "421001",
                           credential_snapshot=channels.TelegramCredentialSnapshot(FIRST_TOKEN))
    assert result.status == "delivered" and len(calls) == 1
    assert calls[0].full_url.endswith("/sendPhoto")
    assert caption.encode("utf-8") in calls[0].data
    assert frame.read_bytes() in calls[0].data


@pytest.mark.parametrize("source", ["raw", "environment"])
def test_sender_cannot_switch_bots_after_bound_recipient_authorization(app_state, monkeypatch, source):
    assert FIRST_TOKEN not in repr(channels.TelegramCredentialSnapshot(token=FIRST_TOKEN))
    if source == "environment":
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FIRST_TOKEN)
    raw = {"telegram_enabled": True,
           "telegram_bot_token": FIRST_TOKEN if source == "raw" else "ENV:TELEGRAM_BOT_TOKEN",
           "team": {"version": 1, "members": [verified_member()]}}
    original_job = notification_job(app_state, raw)
    urls = record_http(monkeypatch)
    authorize = outbox._authorized

    def rotate_after_authorization(cfg, job):
        permitted = authorize(cfg, job)
        assert permitted == ""
        if source == "environment":
            monkeypatch.setenv("TELEGRAM_BOT_TOKEN", NEXT_TOKEN)
        else:
            current = json.loads(app_state.config_path.read_text(encoding="utf-8"))
            current["notifications"]["telegram_bot_token"] = NEXT_TOKEN
            app_state.config_path.write_text(json.dumps(current), encoding="utf-8")
        assert settings.recipients_for(config.raw_settings()["notifications"], "telegram", "camera_offline") == []
        return permitted

    monkeypatch.setattr(outbox, "_authorized", rotate_after_authorization)
    assert outbox.process_due(now=time.time() + 1) == 1
    assert len(urls) == 1
    assert "/bot" + FIRST_TOKEN + "/" in urls[0]
    assert NEXT_TOKEN not in urls[0]
    job = db.query("SELECT * FROM notification_jobs")[0]
    assert job["status"] == "delivered"  # The already-authorized sender may finish.
    assert job["recipient_target"] == original_job["recipient_target"] == "421001"
    assert FIRST_TOKEN not in json.dumps(job) and NEXT_TOKEN not in json.dumps(job)
    if source == "environment":
        persisted = app_state.config_path.read_text(encoding="utf-8")
        assert FIRST_TOKEN not in persisted and NEXT_TOKEN not in persisted


def test_captured_missing_token_does_not_fall_back_to_a_later_environment_value(app_state, monkeypatch):
    raw = {"telegram_enabled": True, "telegram_bot_token": "", "recipients": {
        "telegram": [{"id": "legacy-route", "target": "421001", "topics": ["camera_offline"], "enabled": True}]}}
    notification_job(app_state, raw)
    urls = record_http(monkeypatch)
    authorize = outbox._authorized

    def configure_after_authorization(cfg, job):
        permitted = authorize(cfg, job)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", NEXT_TOKEN)
        return permitted

    monkeypatch.setattr(outbox, "_authorized", configure_after_authorization)
    assert outbox.process_due(now=time.time() + 1) == 1
    assert urls == []
    assert db.query("SELECT status,last_error FROM notification_jobs") == [
        {"status": "failed", "last_error": "missing_credentials"}]
    assert NEXT_TOKEN not in app_state.config_path.read_text(encoding="utf-8")
