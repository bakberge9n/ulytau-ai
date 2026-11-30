"""Routing/transport regressions. All provider boundaries are local fakes."""
from io import BytesIO
import json
import smtplib
import ssl
import time
from urllib.error import HTTPError, URLError

from PIL import Image
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend.app import config, db
from backend.app.main import app
from backend.app.notify import channels, outbox, settings
from backend.app.notify.channels import send_gmail as real_gmail
from backend.app.notify.channels import send_telegram as real_telegram
from backend.app.notify.channels import send_whatsapp as real_whatsapp
from backend.tests.test_api import violation_row, parking_row


@pytest.fixture(autouse=True)
def no_external_transport(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Tests must install a local fake before transport")
    monkeypatch.setattr(channels.urllib.request, "urlopen", blocked)
    monkeypatch.setattr(channels.smtplib, "SMTP", blocked)
    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", blocked)
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_TO", "GMAIL_USERNAME",
                 "GMAIL_APP_PASSWORD", "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
                 "WHATSAPP_API_VERSION"):
        monkeypatch.delenv(name, raising=False)


def recipient(identifier="team", target="-1001234567890", *, topics=None, enabled=True):
    return {"id": identifier, "label": "Команда " + identifier, "target": target,
            "topics": list(settings.TOPICS if topics is None else topics), "enabled": enabled}


def routes(app_state, **changes):
    raw = {"telegram_enabled": False, "gmail_enabled": False, "whatsapp_enabled": False,
           "email_enabled": False, "telegram_bot_token": "synthetic-token",
           "recipients": {"telegram": [], "gmail": [], "whatsapp": []},
           "whatsapp": {"template_name": "camera_status", "language": "ru"}}
    raw.update(changes)
    app_state.settings["notifications"] = raw
    persist(app_state)
    return raw


def persist(app_state):
    # Deliberately do not reload config: the service must observe file changes.
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")


def provider_env(monkeypatch):
    monkeypatch.setenv("GMAIL_USERNAME", "camera.sender@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "synthetic-access-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123456789012345")
    monkeypatch.setenv("WHATSAPP_API_VERSION", "v27.0")


def template():
    return {"template_name": "camera_status", "language": "ru", "parameters": [
        "Сбой камеры", "CAM-01", "Улица 1", "2026-11-30T10:00:00+00:00",
        "Нет свежих кадров", "https://guard.example/#/camera-incidents/1"]}


def image_file(app_state):
    data = BytesIO()
    Image.new("RGB", (32, 24), "yellow").save(data, format="JPEG")
    path = app_state.frames / "notification.jpg"
    path.write_bytes(data.getvalue())
    return path, data.getvalue()


def incident(**changes):
    row = {"camera_id": "CAM-07", "address": "Алматы, улица 1", "started_t": 100,
           "detected_t": 130, "last_healthy_t": 98, "reason": "stream_interrupted"}
    row.update(changes)
    return db.insert("camera_incidents", row)


def test_settings_normalize_destinations_and_keep_credentials_out_of_public_schema(monkeypatch):
    provider_env(monkeypatch)
    raw = {"telegram_enabled": True, "gmail_enabled": True, "whatsapp_enabled": True,
           "recipients": {"telegram": [recipient(target="@Camera_Team")],
                          "gmail": [recipient(target="Ops@EXAMPLE.ORG")],
                          "whatsapp": [recipient(target="+77012345678")]},
           "whatsapp": {"template_name": "camera_status", "language": "ru"}}
    validated = settings.NotificationSettings.model_validate(raw).model_dump()
    assert validated["recipients"]["telegram"][0]["target"] == "@camera_team"
    assert validated["recipients"]["gmail"][0]["target"] == "Ops@example.org"
    assert validated["recipients"]["whatsapp"][0]["target"] == "77012345678"
    raw.update(telegram_bot_token="never-expose-me", smtp={"password": "private"})
    exported = settings.export_admin_settings(raw)
    assert all(value["configuration_complete"] for value in exported["readiness"].values())
    assert all(value["delivery_verified"] is False for value in exported["readiness"].values())
    encoded = json.dumps(exported)
    assert "never-expose-me" not in encoded and "private" not in encoded
    assert "synthetic-access-token" not in encoded and "abcd efgh" not in encoded


@pytest.mark.parametrize("channel,target", [
    ("telegram", "ENV:PRIVATE_TOKEN"), ("gmail", "ENV:PRIVATE_TOKEN"),
    ("whatsapp", "ENV:PRIVATE_TOKEN"), ("gmail", "a@x.com,b@y.com"),
    ("gmail", "a@x.com\r\nBcc: b@y.com"), ("telegram", "team name"),
    ("whatsapp", "0012345678"), ("gmail", "a@-invalid.example"),
])
def test_invalid_or_secret_reference_targets_rejected(channel, target):
    with pytest.raises(ValidationError):
        settings.Recipients.model_validate({channel: [recipient(target=target)]})


@pytest.mark.parametrize("duplicate", ["id", "target"])
def test_duplicate_recipients_cannot_multiply_notifications(duplicate):
    first = recipient("one", "Ops@example.org")
    second = recipient("one" if duplicate == "id" else "two",
                       "different@example.org" if duplicate == "id" else "ops@EXAMPLE.ORG")
    with pytest.raises(ValidationError):
        settings.Recipients.model_validate({"gmail": [first, second]})


@pytest.mark.parametrize("value", ["8 701 234 56 78", "+7 (701) 234-56-78", "77012345678"])
def test_kazakhstan_phone_has_one_country_code(value):
    assert settings.normalize_target("whatsapp", value) == "77012345678"


@pytest.mark.parametrize("value", ["+7 8 701 234 56 78", "7012345678", "8701234567", "+7 701 234 56 7"])
def test_ambiguous_kazakhstan_phone_is_rejected(value):
    with pytest.raises(ValueError, match="WhatsApp|казахстанского"):
        settings.normalize_target("whatsapp", value)


def test_enabled_channel_requires_active_recipient_and_whatsapp_template():
    with pytest.raises(ValidationError):
        settings.NotificationSettings.model_validate({"telegram_enabled": True})
    with pytest.raises(ValidationError):
        settings.NotificationSettings.model_validate({"telegram_enabled": True,
            "recipients": {"telegram": [recipient(enabled=False)]}})
    with pytest.raises(ValidationError):
        settings.NotificationSettings.model_validate({"whatsapp_enabled": True,
            "recipients": {"whatsapp": [recipient(target="77012345678")]}})
    with pytest.raises(ValidationError):
        settings.NotificationSettings.model_validate({"gmail_password": "must-not-be-accepted"})


def test_topic_routing_creates_one_durable_job_per_recipient(app_state):
    routes(app_state, telegram_enabled=True, gmail_enabled=True, recipients={
        "telegram": [recipient("violation-team", topics=["violations"]),
                     recipient("maintenance", "-1009999999999", topics=["camera_offline"])],
        "gmail": [recipient("operator", "ops@example.org", topics=["violations"]),
                  recipient("backup", "backup@example.org", topics=["violations"])],
        "whatsapp": []})
    vid = violation_row()
    outbox.enqueue("violations", vid)
    outbox.enqueue("violations", vid)
    jobs = db.query("SELECT channel,recipient_key,topic,snapshot_version FROM notification_jobs ORDER BY id")
    assert [(j["channel"], j["recipient_key"], j["topic"]) for j in jobs] == [
        ("telegram", "violation-team", "violations"), ("gmail", "operator", "violations"),
        ("gmail", "backup", "violations")]
    assert all(j["snapshot_version"] == 1 for j in jobs)
    outbox.enqueue("parkings", parking_row())
    assert len(db.query("SELECT id FROM notification_jobs")) == 3


def test_repeat_enqueue_never_backfills_old_event_to_new_recipient(app_state):
    raw = routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    vid = violation_row()
    outbox.enqueue("violations", vid)
    first = db.query("SELECT * FROM notification_jobs")
    raw["recipients"]["telegram"].append(recipient("new", "-1009999999999"))
    persist(app_state)
    outbox.enqueue("violations", vid)
    assert db.query("SELECT * FROM notification_jobs") == first
    outbox.enqueue("violations", violation_row())
    assert len(db.query("SELECT id FROM notification_jobs")) == 3


@pytest.mark.parametrize("initially_empty", ["channels_off", "unsubscribed_topic", "recipient_disabled"])
def test_empty_original_recipient_set_is_preserved_after_routes_change(app_state, initially_empty):
    raw = routes(app_state, telegram_enabled=initially_empty != "channels_off",
        recipients={"telegram": [recipient(topics=["camera_offline"] if initially_empty == "unsubscribed_topic"
                                          else ["violations"], enabled=initially_empty != "recipient_disabled")]})
    vid = violation_row()
    outbox.enqueue("violations", vid)
    assert db.query("SELECT id FROM notification_jobs") == []
    raw["telegram_enabled"] = True
    raw["recipients"]["telegram"][0].update(topics=["violations"], enabled=True)
    persist(app_state)
    outbox.enqueue("violations", vid)
    assert db.query("SELECT id FROM notification_jobs") == []
    outbox.enqueue("violations", violation_row())
    assert len(db.query("SELECT id FROM notification_jobs")) == 1


def test_pruned_delivery_rows_do_not_reopen_an_event_for_historical_send(app_state):
    raw = routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    vid = violation_row()
    outbox.enqueue("violations", vid)
    with db.conn() as connection:
        connection.execute("DELETE FROM notification_jobs")
    raw["recipients"]["telegram"].append(recipient("new", "-1009999999999"))
    persist(app_state)
    outbox.enqueue("violations", vid)
    assert db.query("SELECT id FROM notification_jobs") == []


def test_empty_batch_rolls_back_with_its_source_event(app_state):
    routes(app_state)
    connection = db.conn()
    with pytest.raises(RuntimeError, match="rollback"):
        with connection:
            vid = connection.execute("INSERT INTO violations(camera_id,status,fixed_t) VALUES('CAM-01','fixed',160)").lastrowid
            outbox.enqueue("violations", vid, commit=False)
            assert db.query("SELECT COUNT(*) n FROM notification_batches") == [{"n": 1}]
            assert db.query("SELECT id FROM notification_jobs") == []
            raise RuntimeError("rollback")
    assert db.query("SELECT id FROM violations") == []
    assert db.query("SELECT COUNT(*) n FROM notification_batches") == [{"n": 0}]


def test_legacy_smtp_list_is_split_into_separate_idempotent_deliveries(app_state, monkeypatch):
    raw = routes(app_state, email_enabled=True, smtp={"host": "smtp.example.org", "user": "sender@example.org",
        "password": "synthetic", "to": "Ops <ops@example.org>, backup@example.org, OPS@EXAMPLE.ORG"})
    outbox.enqueue("violations", violation_row())
    jobs = db.query("SELECT recipient_key,recipient_target FROM notification_jobs ORDER BY id")
    assert [j["recipient_target"] for j in jobs] == ["ops@example.org", "backup@example.org"]
    assert len({j["recipient_key"] for j in jobs}) == 2
    raw["smtp"]["to"] = "backup@example.org"
    persist(app_state)
    sent = []
    monkeypatch.setattr(channels, "send_email", lambda *args: sent.append(args) or True)
    assert outbox.process_due(now=time.time() + 1) == 2
    assert len(sent) == 1 and sent[0][3] == "backup@example.org"


@pytest.mark.parametrize("change", ["target", "removed", "disabled", "topic"])
def test_saved_jobs_never_send_to_revoked_or_retargeted_recipient(app_state, monkeypatch, change):
    raw = routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    outbox.enqueue("violations", violation_row())
    original = db.query("SELECT * FROM notification_jobs")[0]
    item = raw["recipients"]["telegram"][0]
    if change == "target":
        item["target"] = "-1009999999999"
    elif change == "removed":
        raw["recipients"]["telegram"] = []
    elif change == "disabled":
        item["enabled"] = False
    else:
        item["topics"] = ["camera_offline"]
    persist(app_state)
    sent = []
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: sent.append(args) or True)
    assert outbox.process_due(now=time.time() + 1) == 1
    job = db.query("SELECT * FROM notification_jobs")[0]
    assert job["status"] == "failed" and job["last_error"] == "recipient_revoked"
    assert job["recipient_target"] == original["recipient_target"] and sent == []


def test_whatsapp_template_and_address_remain_enqueue_time_snapshots(app_state, monkeypatch):
    raw = routes(app_state, whatsapp_enabled=True, recipients={
        "whatsapp": [recipient(target="77012345678")]})
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://guard.example")
    vid = violation_row(address="Адрес на момент события")
    outbox.enqueue("violations", vid)
    raw["whatsapp"]["template_name"] = "new_template"
    persist(app_state)
    db.update("violations", vid, {"address": "Новый адрес"})
    sent = []
    monkeypatch.setattr(channels, "send_whatsapp", lambda *args: sent.append(args) or True)
    assert outbox.process_due(now=time.time() + 1) == 1
    assert len(sent) == 1 and sent[0][2] == "77012345678"
    assert sent[0][3]["template_name"] == "camera_status"
    assert sent[0][3]["parameters"][2] == "Адрес на момент события"
    assert sent[0][3]["parameters"][5] == f"https://guard.example/#/violations/{vid}"


def test_legacy_unsnapshotted_job_fails_without_guessing_recipient(app_state, monkeypatch):
    routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    vid = violation_row()
    db.insert("notification_jobs", {"source_table": "violations", "source_id": vid,
        "channel": "telegram", "text": "old", "next_attempt_t": 100, "created_t": 100, "updated_t": 100})
    calls = []
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: calls.append(args) or True)
    assert outbox.process_due(now=time.time()) == 1
    assert db.query("SELECT status,last_error FROM notification_jobs") == [
        {"status": "failed", "last_error": "recipient_snapshot_missing"}]
    assert calls == []


def test_disabled_channel_backlog_does_not_starve_enabled_channel(app_state, monkeypatch):
    raw = routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    for _ in range(25):
        outbox.enqueue("violations", violation_row())
    raw["telegram_enabled"] = False
    raw["gmail_enabled"] = True
    raw["recipients"]["gmail"] = [recipient(target="ops@example.org")]
    persist(app_state)
    outbox.enqueue("violations", violation_row())
    sent = []
    monkeypatch.setattr(channels, "send_gmail", lambda *args: sent.append(args) or True)
    assert outbox.process_due(now=time.time() + 1, limit=20) == 1
    assert len(sent) == 1 and sent[0][3] == "ops@example.org"
    assert len(db.query("SELECT id FROM notification_jobs WHERE status='pending'")) == 25


def test_incident_outage_and_confirmed_recovery_are_separate_idempotent_topics(app_state, monkeypatch):
    routes(app_state, telegram_enabled=True, whatsapp_enabled=True, recipients={
        "telegram": [recipient(topics=["camera_offline", "camera_recovered"])],
        "whatsapp": [recipient(target="15555550123", topics=["camera_offline", "camera_recovered"])]})
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://guard.example")
    identifier = incident()
    outbox.enqueue_camera_incident(identifier)
    outbox.enqueue_camera_incident(identifier)
    with pytest.raises(ValueError, match="Recovery was not observed"):
        outbox.enqueue_camera_incident(identifier, recovered=True)
    db.update("camera_incidents", identifier, {"recovered_t": 200, "closed_t": 215,
                                               "close_reason": "recovered"})
    outbox.enqueue_camera_incident(identifier, recovered=True)
    outbox.enqueue_camera_incident(identifier, recovered=True)
    jobs = db.query("SELECT * FROM notification_jobs WHERE channel='telegram' ORDER BY id")
    assert [j["topic"] for j in jobs] == ["camera_offline", "camera_recovered"]
    assert all(j["source_table"] == "camera_incidents" and j["source_id"] == identifier for j in jobs)
    assert "CAM-07" in jobs[0]["text"] and "Алматы, улица 1" in jobs[0]["text"]
    assert jobs[0]["text"].startswith("🔴")
    assert "Первый сбой замечен: 01.01.1970 в 05:01:40 (UTC+5)" in jobs[0]["text"]
    assert "Зарегистрирован: 01.01.1970 в 05:02:10 (UTC+5)" in jobs[0]["text"]
    assert "Наблюдался к регистрации: 30 с" in jobs[0]["text"]
    assert f"/#/camera-incidents/{identifier}" in jobs[0]["text"]
    assert jobs[1]["text"].startswith("🟢")
    assert "Восстановление подтверждено: 01.01.1970 в 05:03:35 (UTC+5)" in jobs[1]["text"]
    assert "Первые признаки восстановления: 01.01.1970 в 05:03:20 (UTC+5)" in jobs[1]["text"]
    assert "Продолжительность сбоя: 1 мин 40 с" in jobs[1]["text"]
    assert all(j["image_path"] == "" for j in jobs)
    templates = [json.loads(row["payload_json"])["parameters"] for row in
                 db.query("SELECT payload_json FROM notification_jobs WHERE channel='whatsapp' ORDER BY id")]
    assert [len(params) for params in templates] == [6, 6]
    assert templates[0][0].startswith("🔴") and templates[1][0].startswith("🟢")
    assert "Продолжительность сбоя: 1 мин 40 с" in templates[1][4]
    assert templates[1][5] == f"https://guard.example/#/camera-incidents/{identifier}"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "https://localhost.", "http://[::1]:80",
    "http://[::ffff:127.0.0.1]", "http://127.1", "http://0x7f000001", "http://0.0.0.0:8000",
    "https://user:secret@guard.example", "https://guard.example/?token=secret", "https://guard.example/#fragment"])
def test_incident_link_rejects_local_or_credential_bearing_urls(monkeypatch, url):
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", url)
    assert outbox.public_url("camera_incidents", 42) == ""


def test_incident_link_preserves_configured_installation_prefix(monkeypatch):
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://guard.example/guard/")
    assert outbox.public_url("camera_incidents", 42) == "https://guard.example/guard/#/camera-incidents/42"


@pytest.fixture
def saved_test_routes(app_state, monkeypatch):
    provider_env(monkeypatch)
    return routes(app_state, recipients={
        "telegram": [recipient("selected"), recipient("other", "1234567"), recipient("disabled", "1234568", enabled=False)],
        "gmail": [recipient("selected", "test@example.invalid")],
        "whatsapp": [recipient("selected", "15555550123")],
    })


@pytest.mark.parametrize("channel,target", [("telegram", "-1001234567890"), ("gmail", "test@example.invalid"),
                                             ("whatsapp", "15555550123")])
def test_admin_test_sends_one_saved_destination_while_automatic_channel_is_disabled(
        monkeypatch, saved_test_routes, channel, target):
    calls = []
    monkeypatch.setattr(channels, "send_" + channel, lambda *args, **kwargs: calls.append((args, kwargs)) or True)
    with TestClient(app) as client:
        def bearer(name):
            token = client.post("/api/login", json={"username": name, "password": name + "-test"}).json()["token"]
            return {"Authorization": "Bearer " + token}

        admin, operator = bearer("admin"), bearer("operator")
        path = "/api/admin/notification-tests"
        request = {"recipient_id": "selected", "expected_target": target, "confirmed": True}
        assert client.get(path, headers=operator).status_code == 403
        assert client.post(path + "/" + channel, json=request, headers=operator).status_code == 403
        state = client.get(path, headers=admin)
        assert "synthetic-token" not in state.text and "abcd efgh" not in state.text
        assert state.json()["recipients"][channel][0]["target"] == target
        assert "disabled" not in {item["id"] for item in state.json()["recipients"][channel]}
        matched = {**admin, "If-Match": state.headers["etag"]}
        url = path + "/" + channel
        assert client.post(url, json=request, headers=admin).status_code == 428
        assert client.post(url, json=request, headers={**admin, "If-Match": '"stale"'}).status_code == 412
        assert client.post(url, json={**request, "target": "someone-else"}, headers=matched).status_code == 422
        assert client.post(url, json={**request, "expected_target": "different-saved-target"}, headers=matched).status_code == 409
        assert client.post(url, json={**request, "confirmed": False}, headers=matched).status_code == 422
        assert client.post(url, json=request, headers=matched).status_code == 202
        assert client.post(url, json=request, headers=matched).status_code == 429
        assert not calls
        assert outbox.process_due() == 1
        assert outbox.process_due() == 0
        outcome = client.get(path, headers=admin).json()["latest"][channel]
        assert outcome["status"] == "delivered" and "recipient_target" not in outcome
    assert len(calls) == 1
    args, _ = calls[0]
    assert args[3 if channel == "gmail" else 2] == target
    assert "ТЕСТ" in args[0]
    if channel == "whatsapp":
        assert args[3]["parameters"][0].startswith("ТЕСТ") and len(args[3]["parameters"]) == 6
    assert saved_test_routes[channel + "_enabled"] is False


@pytest.mark.parametrize("scenario,reason", [("expired", "test_expired"), ("revoked", "recipient_revoked"),
                                            ("rate_limited", "provider_rate_limit")])
def test_test_delivery_never_repeats_or_sends_expired_or_revoked_routes(
        app_state, monkeypatch, saved_test_routes, scenario, reason):
    selected = settings.test_routes(saved_test_routes, "telegram")["selected"]
    assert outbox.enqueue_test(saved_test_routes, "telegram", selected, "admin")
    sent = []
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs:
                        sent.append(args) or channels.DeliveryResult("retry", "provider_rate_limit"))
    if scenario == "expired":
        db.conn().execute("UPDATE notification_jobs SET created_t=?", (time.time() - outbox.TEST_EXPIRY - 1,))
        db.conn().commit()
    elif scenario == "revoked":
        saved_test_routes["recipients"]["telegram"][0]["target"] = "56789012"
        persist(app_state)
    assert outbox.process_due() == 1
    job = outbox.latest_tests()["telegram"]
    assert (job["status"], job["last_error"]) == ("failed", reason)
    assert len(sent) == int(scenario == "rate_limited")
    assert not outbox.process_due(now=time.time() + 5000)
    with TestClient(app) as client:
        token = client.post("/api/login", json={"username": "admin", "password": "admin-test"}).json()["token"]
        response = client.post(f"/api/notifications/{job['id']}/retry", json={"note": "synthetic blocked retry"},
                               headers={"Authorization": "Bearer " + token})
        assert response.status_code == 409


def test_legacy_telegram_env_change_cannot_retarget_a_test_request(app_state, monkeypatch):
    routes(app_state, recipients={}, telegram_chat_id="ENV:TELEGRAM_CHAT_ID")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    with TestClient(app) as client:
        token = client.post("/api/login", json={"username": "admin", "password": "admin-test"}).json()["token"]
        headers = {"Authorization": "Bearer " + token}
        path = "/api/admin/notification-tests"
        before = client.get(path, headers=headers)
        selection = before.json()["recipients"]["telegram"][0]
        assert selection["target"] == "123456"
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "789012")
        after = client.get(path, headers=headers)
        assert after.headers["etag"] == before.headers["etag"]
        assert after.json()["recipients"]["telegram"][0]["target"] == "789012"
        rejected = client.post(path + "/telegram", headers={**headers, "If-Match": before.headers["etag"]},
                               json={"recipient_id": selection["id"], "expected_target": selection["target"],
                                     "confirmed": True})
        assert rejected.status_code == 409
        assert not outbox.latest_tests()


def test_whatsapp_test_skips_transport_when_approved_template_changes(app_state, monkeypatch, saved_test_routes):
    selected = settings.test_routes(saved_test_routes, "whatsapp")["selected"]
    assert outbox.enqueue_test(saved_test_routes, "whatsapp", selected, "admin")
    calls = []
    monkeypatch.setattr(channels, "send_whatsapp", lambda *args, **kwargs: calls.append(args))
    saved_test_routes["whatsapp"]["template_name"] = "new_approved_template"
    persist(app_state)
    assert outbox.process_due() == 1
    assert outbox.latest_tests()["whatsapp"]["last_error"] == "test_template_changed"
    assert not calls


def test_camera_incident_and_outbox_share_rollback_boundary(app_state):
    routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    c = db.conn()
    with pytest.raises(RuntimeError, match="rollback"):
        with c:
            identifier = c.execute("INSERT INTO camera_incidents(camera_id,address,started_t,detected_t,reason) "
                "VALUES('CAM-08','Адрес',100,130,'stream_interrupted')").lastrowid
            outbox.enqueue_camera_incident(identifier, commit=False)
            assert db.query("SELECT COUNT(*) AS n FROM notification_jobs") == [{"n": 1}]
            assert db.query("SELECT COUNT(*) AS n FROM notification_batches") == [{"n": 1}]
            raise RuntimeError("rollback")
    assert db.query("SELECT id FROM camera_incidents") == []
    assert db.query("SELECT id FROM notification_jobs") == []
    assert db.query("SELECT COUNT(*) AS n FROM notification_batches") == [{"n": 0}]


def test_raw_public_environment_references_never_become_notification_text(app_state, monkeypatch):
    raw = routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    monkeypatch.setenv("PRIVATE_TOKEN", "do-not-disclose")
    outbox.enqueue_camera_incident(incident(address="ENV:PRIVATE_TOKEN", reason="rtsp://user:secret@camera"))
    text = db.query("SELECT text FROM notification_jobs")[0]["text"]
    assert "do-not-disclose" not in text and "ENV:" not in text and "rtsp://" not in text and "secret" not in text
    raw["recipients"]["telegram"][0]["target"] = "ENV:PRIVATE_TOKEN"
    persist(app_state)
    with pytest.raises(ValidationError):
        outbox.enqueue("violations", violation_row())
    assert len(db.query("SELECT id FROM notification_jobs")) == 1


def test_429_delay_and_attempt_limit_are_respected(app_state, monkeypatch):
    routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    outbox.enqueue("violations", violation_row())
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: channels.DeliveryResult(
        "retry", "provider_rate_limit", 1800))
    now = time.time() + 1
    for attempt in range(1, outbox.MAX_ATTEMPTS + 1):
        assert outbox.process_due(now=now) == 1
        row = db.query("SELECT * FROM notification_jobs")[0]
        assert row["attempts"] == attempt and row["next_attempt_t"] >= now + 1800
        assert outbox.process_due(now=now + 1799) == 0
        now = row["next_attempt_t"]
    assert row["status"] == "failed"
    assert outbox.process_due(now=now + 100000) == 0


class FakeSMTP:
    def __init__(self, *, auth_error=None, send_error=None, refused=None, quit_error=None):
        self.auth_error, self.send_error = auth_error, send_error
        self.refused, self.quit_error = refused, quit_error
        self.login_args, self.messages = None, []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.quit_error:
            raise self.quit_error

    def login(self, *args):
        self.login_args = args
        if self.auth_error:
            raise self.auth_error

    def send_message(self, message):
        self.messages.append(message)
        if self.send_error:
            raise self.send_error
        return self.refused or {}


def test_gmail_uses_its_official_tls_endpoint_and_one_snapshotted_mailbox(app_state, monkeypatch):
    routes(app_state, gmail_enabled=True)
    provider_env(monkeypatch)
    path, content = image_file(app_state)
    connections, smtp = [], FakeSMTP()
    def connect(*args, **kwargs):
        connections.append((args, kwargs))
        return smtp
    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", connect)
    result = real_gmail("Сбой камеры", "Проверенные сведения", str(path), "ops@example.org")
    assert result.status == "delivered"
    assert connections[0][0] == ("smtp.gmail.com", 465)
    assert isinstance(connections[0][1]["context"], ssl.SSLContext)
    assert connections[0][1]["context"].verify_mode == ssl.CERT_REQUIRED
    assert smtp.login_args == ("camera.sender@gmail.com", "abcdefghijklmnop")
    message = smtp.messages[0]
    assert message["From"] == "camera.sender@gmail.com" and message["To"] == "ops@example.org"
    attachments = list(message.iter_attachments())
    assert len(attachments) == 1 and attachments[0].get_payload(decode=True) == content


@pytest.mark.parametrize("options,status,code", [
    ({"auth_error": smtplib.SMTPAuthenticationError(535, b"rejected")}, "failed", "smtp_auth_failed"),
    ({"send_error": smtplib.SMTPDataError(451, b"retry")}, "retry", "smtp_rejected"),
    ({"send_error": smtplib.SMTPDataError(550, b"rejected")}, "failed", "smtp_rejected"),
    ({"send_error": smtplib.SMTPServerDisconnected("lost after DATA")}, "uncertain", "delivery_outcome_unknown"),
    ({"quit_error": smtplib.SMTPServerDisconnected("lost after acceptance")}, "delivered", ""),
    ({"refused": {"ops@example.org": (550, b"rejected")},
      "quit_error": smtplib.SMTPServerDisconnected("lost on QUIT")}, "failed", "smtp_recipient_rejected"),
])
def test_gmail_distinguishes_rejection_unknown_outcome_and_accepted_data(app_state, monkeypatch, options, status, code):
    routes(app_state, gmail_enabled=True)
    provider_env(monkeypatch)
    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", lambda *args, **kwargs: FakeSMTP(**options))
    assert real_gmail("test", "test", target="ops@example.org") == channels.DeliveryResult(status, code)


def test_gmail_missing_credentials_never_starts_transport(app_state, monkeypatch):
    routes(app_state, gmail_enabled=True)
    calls = []
    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", lambda *args, **kwargs: calls.append(True))
    assert real_gmail("test", "test", target="ops@example.org").code == "missing_credentials"
    assert calls == []


@pytest.mark.parametrize("channel", ["gmail", "whatsapp"])
@pytest.mark.parametrize("invalid", ["outside", "truncated", "missing"])
def test_new_channels_reject_invalid_evidence_before_transport(app_state, monkeypatch, channel, invalid):
    routes(app_state, gmail_enabled=True, whatsapp_enabled=True)
    provider_env(monkeypatch)
    path, content = image_file(app_state)
    if invalid == "outside":
        path = app_state.frames.parent / "private.jpg"
        path.write_bytes(content)
    elif invalid == "truncated":
        path.write_bytes(b"\xff\xd8\xff")
    else:
        path.unlink()
    calls = []
    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", lambda *args, **kwargs: calls.append(True))
    monkeypatch.setattr(channels.urllib.request, "urlopen", lambda *args, **kwargs: calls.append(True))
    result = (real_gmail("test", "test", str(path), "ops@example.org") if channel == "gmail"
              else real_whatsapp("test", str(path), "77012345678", template()))
    assert result == channels.DeliveryResult("failed", "invalid_evidence") and calls == []


def test_whatsapp_sends_official_template_with_six_parameters_and_no_image_upload(app_state, monkeypatch):
    routes(app_state, whatsapp_enabled=True)
    provider_env(monkeypatch)
    path, content = image_file(app_state)
    requests = []
    def send(request, **kwargs):
        requests.append(request)
        return BytesIO(b'{"messages":[{"id":"wamid.synthetic"}]}')
    monkeypatch.setattr(channels.urllib.request, "urlopen", send)
    assert real_whatsapp("text", str(path), "+77012345678", template()).status == "delivered"
    assert len(requests) == 1
    request = requests[0]
    assert request.full_url == "https://graph.facebook.com/v27.0/123456789012345/messages"
    assert request.get_method() == "POST" and request.get_header("Authorization") == "Bearer synthetic-access-token"
    body = json.loads(request.data)
    assert body["type"] == "template" and body["to"] == "77012345678"
    assert body["template"]["name"] == "camera_status" and body["template"]["language"] == {"code": "ru"}
    assert body["template"]["components"] == [{"type": "body", "parameters": [
        {"type": "text", "text": value} for value in template()["parameters"]]}]
    assert content not in request.data and "image" not in body


@pytest.mark.parametrize("code,status", [(400, "failed"), (401, "failed"), (429, "retry"), (500, "uncertain")])
def test_whatsapp_provider_errors_do_not_become_false_delivery(app_state, monkeypatch, code, status):
    routes(app_state, whatsapp_enabled=True)
    provider_env(monkeypatch)
    def reject(request, **kwargs):
        raise HTTPError(request.full_url, code, "synthetic error", {"Retry-After": "600"}, BytesIO(b"{}"))
    monkeypatch.setattr(channels.urllib.request, "urlopen", reject)
    result = real_whatsapp("test", target="77012345678", payload=template())
    assert result.status == status
    if code == 429:
        assert result.retry_after == 600


@pytest.mark.parametrize("reply", [b"{}", b'{"messages":[]}', b'{"messages":[{"id":""}]}'])
def test_whatsapp_requires_a_provider_acknowledgement(app_state, monkeypatch, reply):
    routes(app_state, whatsapp_enabled=True)
    provider_env(monkeypatch)
    monkeypatch.setattr(channels.urllib.request, "urlopen", lambda *args, **kwargs: BytesIO(reply))
    assert real_whatsapp("test", target="77012345678", payload=template()) == channels.DeliveryResult(
        "uncertain", "provider_ack_missing")


def test_whatsapp_timeout_stays_uncertain_instead_of_retry(app_state, monkeypatch):
    routes(app_state, whatsapp_enabled=True)
    provider_env(monkeypatch)
    def timeout(*args, **kwargs):
        raise URLError("Synthetic connection lost")
    monkeypatch.setattr(channels.urllib.request, "urlopen", timeout)
    assert real_whatsapp("test", target="77012345678", payload=template()).status == "uncertain"


@pytest.mark.parametrize("missing", ["WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_API_VERSION"])
def test_whatsapp_missing_credentials_never_attempts_network(app_state, monkeypatch, missing):
    routes(app_state, whatsapp_enabled=True)
    provider_env(monkeypatch)
    monkeypatch.delenv(missing)
    calls = []
    monkeypatch.setattr(channels.urllib.request, "urlopen", lambda *args, **kwargs: calls.append(True))
    assert real_whatsapp("test", target="77012345678", payload=template()).code == "missing_credentials"
    assert calls == []


def test_whatsapp_rejects_wrong_template_shape_before_transport(app_state, monkeypatch):
    routes(app_state, whatsapp_enabled=True)
    provider_env(monkeypatch)
    data = template()
    data["parameters"].pop()
    calls = []
    monkeypatch.setattr(channels.urllib.request, "urlopen", lambda *args, **kwargs: calls.append(True))
    assert real_whatsapp("test", target="77012345678", payload=data).code == "invalid_template_snapshot"
    assert calls == []


def test_telegram_reads_provider_retry_after(app_state, monkeypatch):
    routes(app_state, telegram_enabled=True)
    def limited(request, **kwargs):
        raise HTTPError(request.full_url, 429, "limit", {},
                        BytesIO(b'{"ok":false,"parameters":{"retry_after":1200}}'))
    monkeypatch.setattr(channels.urllib.request, "urlopen", limited)
    assert real_telegram("test", target="-1001234567890") == channels.DeliveryResult(
        "retry", "provider_rate_limit", 1200)


def test_notifier_once_reports_heartbeat_during_delivery_and_stops_cleanly(app_state, monkeypatch):
    from backend import notifier
    routes(app_state, telegram_enabled=True, recipients={"telegram": [recipient()]})
    outbox.enqueue("violations", violation_row())
    observed = []
    def accepted(*args, **kwargs):
        observed.extend(db.query("SELECT state,detail FROM service_heartbeats WHERE name='notifier'"))
        return True
    monkeypatch.setattr(channels, "send_telegram", accepted)
    notifier.main(["--once"])
    assert observed == [{"state": "running", "detail": ""}]
    assert db.query("SELECT state FROM service_heartbeats WHERE name='notifier'") == [{"state": "stopped"}]
    assert db.query("SELECT status FROM notification_jobs") == [{"status": "delivered"}]


def test_notifier_configuration_failure_is_visible_without_secret_exception_text(app_state, caplog):
    from backend import notifier
    app_state.config_path.write_text('{"secret": "must-not-be-logged", BROKEN}', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        notifier.main(["--once"])
    assert exc.value.code == 2
    assert db.query("SELECT state,detail FROM service_heartbeats WHERE name='notifier'") == [
        {"state": "error", "detail": "configuration_error"}]
    assert "must-not-be-logged" not in caplog.text and "configuration_error" in caplog.text
