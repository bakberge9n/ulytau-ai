"""Directory persistence, migration and delivery revocation; no real contacts/network."""
from copy import deepcopy
import json
import time
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError
import pytest

from backend.app import config, db, team
from backend.app.notify import channels, outbox, settings, telegram_binding


TOKEN = "123456789:" + "A" * 32


@pytest.fixture(autouse=True)
def isolated_providers(monkeypatch):
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GMAIL_USERNAME", "GMAIL_APP_PASSWORD",
                 "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_API_VERSION", "SMTP_TO"):
        monkeypatch.delenv(name, raising=False)
    def forbidden(*args, **kwargs):
        raise AssertionError("No external Telegram request is permitted")
    monkeypatch.setattr(telegram_binding, "_api", forbidden)
    monkeypatch.setattr(telegram_binding, "_limits", telegram_binding._ActionLimiter())


def configure(app_state, **changes):
    raw = {"telegram_enabled": False, "gmail_enabled": False, "whatsapp_enabled": False,
           "email_enabled": False, "telegram_bot_token": "ENV:TELEGRAM_BOT_TOKEN",
           "telegram_chat_id": "ENV:TELEGRAM_CHAT_ID",
           "whatsapp": {"template_name": "", "language": "ru"}}
    raw.update(changes)
    app_state.settings["notifications"] = raw
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    return raw


def person(name="Дежурный тест", **changes):
    value = {"name": name, "role": "technician", "enabled": True,
             "contacts": {"gmail": "duty@example.org", "whatsapp": "", "telegram_username": ""},
             "platforms": ["gmail"], "topics": ["camera_offline"]}
    value.update(changes)
    return value


def add(data=None):
    _, revision = team.snapshot()
    return team.create(person() if data is None else data, expected_revision=revision)


def edit_payload(member):
    return {key: deepcopy(member[key]) for key in ("name", "role", "enabled", "contacts", "platforms", "topics")}


def incident():
    number = db.query("SELECT COUNT(*) n FROM camera_incidents")[0]["n"] + 1
    return db.insert("camera_incidents", {"camera_id": "TEST-CAM-" + str(number),
        "address": "Synthetic test address", "started_t": 100, "detected_t": 130,
        "last_healthy_t": 99, "reason": "stream_interrupted"})


def test_name_only_draft_is_safe_and_defaults_to_camera_failure_topic(app_state):
    configure(app_state)
    result, revision = add({"name": "Новый сотрудник"})
    member = result["member"]
    assert result["team_managed"] is True and member["id"].startswith("tm_")
    assert member["topics"] == ["camera_offline"] and member["platforms"] == []
    assert member["contacts"] == {"gmail": "", "whatsapp": "", "telegram_username": ""}
    assert member["telegram"]["status"] == "missing"
    assert all(item["status"] == "not_selected" for item in member["delivery"].values())
    raw = config.raw_settings()["notifications"]
    assert raw["recipients"] == {"telegram": [], "gmail": [], "whatsapp": []}
    assert team.snapshot()[1] == revision


def test_formatted_contacts_are_normalized_without_fabricating_telegram_binding(app_state):
    configure(app_state, gmail_enabled=True)
    result, _ = add(person(contacts={"gmail": "Duty@EXAMPLE.ORG", "whatsapp": "8 (700) 000-00-01",
                                    "telegram_username": "Duty_Test"}, platforms=["gmail", "telegram", "whatsapp"]))
    member = result["member"]
    assert member["contacts"] == {"gmail": "Duty@example.org", "whatsapp": "+77000000001",
                                   "telegram_username": "@duty_test"}
    assert member["telegram"]["status"] == "needs_binding" and member["telegram"]["chat_id"] is None
    assert member["delivery"]["telegram"]["status"] == "binding_required"
    assert member["delivery"]["gmail"]["status"] == "credentials_missing"
    assert member["delivery"]["whatsapp"]["status"] == "platform_disabled"
    raw = config.raw_settings()["notifications"]
    assert raw["recipients"]["telegram"] == []
    assert raw["recipients"]["whatsapp"][0]["target"] == "77000000001"


@pytest.mark.parametrize("changes", [
    {"name": "ENV:PRIVATE_TOKEN"}, {"name": "   "}, {"name": "Team\nSecret"},
    {"role": "superuser"}, {"enabled": "false"}, {"platforms": ["gmail", "gmail"]},
    {"topics": ["camera_offline", "camera_offline"]}, {"contacts": {"gmail": "a@example.org,b@example.org"}},
    {"contacts": {"whatsapp": "7000000001 ext 1"}}, {"contacts": {"telegram_username": "1234567"}},
    {"contacts": {"telegram_username": "ENV:PRIVATE_TOKEN"}}, {"contacts": {"gmail": "ENV:PRIVATE_TOKEN"}},
    {"telegram_binding": {"chat_id": "999"}}, {"route_ids": {"gmail": "other-person"}},
])
def test_public_member_schema_rejects_malformed_or_server_managed_values(changes):
    with pytest.raises(ValidationError):
        team.MemberIn.model_validate(person(**changes))


def test_whatsapp_international_format_does_not_treat_plus_eight_as_domestic_trunk():
    assert team.normalize_phone("+1 (202) 555-0123") == "+12025550123"
    assert team.normalize_phone("8 700 000 00 01") == "+77000000001"
    assert team.normalize_phone("+81 70 0000 0001") == "+817000000001"


@pytest.mark.parametrize("field,first,second", [
    ("gmail", "Duty@EXAMPLE.ORG", "duty@example.org"),
    ("whatsapp", "8 (700) 000-00-01", "+77000000001"),
    ("telegram_username", "Duty_Test", "@DUTY_TEST"),
])
def test_duplicate_contact_across_people_is_rejected_even_for_disabled_person(app_state, field, first, second):
    configure(app_state)
    add(person(contacts={field: first}, platforms=[]))
    before = app_state.config_path.read_bytes()
    with pytest.raises(team.TeamError) as exc:
        add(person("Другая карточка", enabled=False, contacts={field: second}, platforms=[]))
    assert exc.value.code == "duplicate_contact" and exc.value.status_code == 409
    assert app_state.config_path.read_bytes() == before
    assert len(team.snapshot()[0]["members"]) == 1


def test_duplicate_edit_is_atomic_and_does_not_overwrite_the_existing_person(app_state):
    configure(app_state)
    first, _ = add()
    second, revision = add(person("Другой", contacts={"gmail": "other@example.org"}))
    before = app_state.config_path.read_bytes()
    data = edit_payload(second["member"])
    data["contacts"]["gmail"] = first["member"]["contacts"]["gmail"]
    with pytest.raises(team.TeamError, match="у другого участника"):
        team.update(second["member"]["id"], data, expected_revision=revision)
    assert app_state.config_path.read_bytes() == before


def test_read_only_legacy_projection_then_materialization_preserves_pending_delivery_ids(app_state, monkeypatch):
    configure(app_state, telegram_enabled=True, gmail_enabled=True, recipients={
        "telegram": [{"id": "previous-telegram", "label": "Одно и то же имя", "target": "900000001",
                      "topics": ["camera_offline"], "enabled": True}],
        "gmail": [{"id": "previous-gmail", "label": "Одно и то же имя", "target": "duty@example.org",
                   "topics": ["camera_offline"], "enabled": True}]})
    outbox.enqueue_camera_incident(incident())
    jobs = db.query("SELECT id,recipient_key,recipient_target,status FROM notification_jobs ORDER BY id")
    before = app_state.config_path.read_bytes()
    first, revision = team.snapshot()
    assert app_state.config_path.read_bytes() == before and first["team_managed"] is False
    assert len(first["members"]) == 2  # Identical labels do not prove one person.
    assert len({member["id"] for member in first["members"]}) == 2
    assert all(member["role"] == "other" and member["source"] == "legacy" for member in first["members"])
    assert first["members"][0]["telegram"]["status"] == "legacy"
    created, _ = team.create({"name": "Новый участник"}, expected_revision=revision)
    after, _ = team.snapshot()
    assert after["team_managed"] is True and len(after["members"]) == 3
    assert [member["id"] for member in after["members"][:2]] == [member["id"] for member in first["members"]]
    assert db.query("SELECT id,recipient_key,recipient_target,status FROM notification_jobs ORDER BY id") == jobs
    sent = []
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: sent.append(("telegram", args[-1])) or True)
    monkeypatch.setattr(channels, "send_gmail", lambda *args: sent.append(("gmail", args[-1])) or True)
    assert outbox.process_due(now=time.time() + 1) == 2
    assert sent == [("telegram", "900000001"), ("gmail", "duty@example.org")]


def test_legacy_single_telegram_target_has_stable_key_and_no_fallback_after_delete(app_state):
    configure(app_state, telegram_enabled=True, telegram_chat_id="900000001")
    first, revision = team.snapshot()
    assert len(first["members"]) == 1 and first["members"][0]["telegram"]["legacy_target"] == "900000001"
    team.delete(first["members"][0]["id"], expected_revision=revision)
    raw = config.raw_settings()["notifications"]
    assert raw["telegram_chat_id"] == "900000001" and raw["telegram_enabled"] is True
    assert raw["team"]["members"] == [] and raw["recipients"]["telegram"] == []
    assert settings.recipients_for(raw, "telegram", "camera_offline") == []


def test_legacy_smtp_is_visible_separate_and_not_guessed_to_be_a_gmail_member(app_state):
    configure(app_state, email_enabled=True, smtp={"to": "same@example.org", "host": "smtp.example.org",
                                                "user": "sender@example.org", "password": "ENV:SMTP_PASSWORD"})
    original = config.raw_settings()["notifications"]["smtp"]
    result, _ = team.snapshot()
    assert result["legacy_email_enabled"] is True and result["members"] == []
    add(person(contacts={"gmail": "same@example.org"}))
    raw = config.raw_settings()["notifications"]
    assert raw["email_enabled"] is True and raw["smtp"] == original
    assert len(team.snapshot()[0]["members"]) == 1


@pytest.mark.parametrize("operation", ["disable", "delete", "retarget", "deselect", "unsubscribe"])
def test_member_changes_revoke_queued_delivery_without_retargeting(app_state, monkeypatch, operation):
    configure(app_state, gmail_enabled=True)
    result, revision = add()
    member = result["member"]
    outbox.enqueue_camera_incident(incident())
    original = db.query("SELECT * FROM notification_jobs")[0]
    if operation == "delete":
        team.delete(member["id"], expected_revision=revision)
    else:
        data = edit_payload(member)
        if operation == "disable":
            data["enabled"] = False
        elif operation == "retarget":
            data["contacts"]["gmail"] = "changed@example.org"
        elif operation == "deselect":
            data["platforms"] = []
        else:
            data["topics"] = ["camera_recovered"]
        team.update(member["id"], data, expected_revision=revision)
    sent = []
    monkeypatch.setattr(channels, "send_gmail", lambda *args: sent.append(args) or True)
    assert outbox.process_due(now=time.time() + 1) == 1
    job = db.query("SELECT * FROM notification_jobs")[0]
    assert job["status"] == "failed" and job["last_error"] == "recipient_revoked"
    assert job["recipient_target"] == original["recipient_target"] and job["recipient_key"] == original["recipient_key"]
    assert sent == []


def test_name_and_duty_role_edits_preserve_stable_routes_and_delivery(app_state, monkeypatch):
    configure(app_state, gmail_enabled=True)
    result, revision = add()
    member = result["member"]
    before_ids = config.raw_settings()["notifications"]["team"]["members"][0]["route_ids"]
    outbox.enqueue_camera_incident(incident())
    payload = edit_payload(member)
    payload.update(name="Новое имя", role="admin")
    changed, _ = team.update(member["id"], payload, expected_revision=revision)
    assert changed["member"]["id"] == member["id"]
    assert config.raw_settings()["notifications"]["team"]["members"][0]["route_ids"] == before_ids
    monkeypatch.setattr(channels, "send_gmail", lambda *args: True)
    outbox.process_due(now=time.time() + 1)
    job = db.query("SELECT * FROM notification_jobs")[0]
    assert job["status"] == "delivered" and job["recipient_label"] == member["name"]


def test_stale_edit_cannot_erase_another_administrators_addition(app_state):
    configure(app_state)
    first, stale = add()
    second, current = add(person("Второй", contacts={"gmail": "second@example.org"}))
    before = app_state.config_path.read_bytes()
    data = edit_payload(first["member"])
    data["enabled"] = False
    with pytest.raises(config.SettingsConflict):
        team.update(first["member"]["id"], data, expected_revision=stale)
    assert app_state.config_path.read_bytes() == before
    result, revision = team.snapshot()
    assert revision == current and len(result["members"]) == 2
    assert all(member["enabled"] for member in result["members"])


def test_native_roster_is_authoritative_over_stale_flat_recipients(app_state):
    configure(app_state, gmail_enabled=True)
    result, _ = add()
    raw = config.raw_settings()["notifications"]
    expected = team.generated_recipients(raw)
    raw["recipients"]["gmail"][0]["target"] = "wrong@example.org"
    assert settings.recipients_for(raw, "gmail", "camera_offline")[0]["target"] == "duty@example.org"
    assert settings.export_admin_settings(raw)["recipients"] == expected
    with pytest.raises(team.TeamError) as exc:
        team.guard_recipient_patch(raw, raw["recipients"])
    assert exc.value.code == "team_managed_recipients"
    team.guard_recipient_patch(raw, expected)


def test_no_historical_backfill_when_first_person_is_added(app_state):
    configure(app_state, gmail_enabled=True)
    old = incident()
    outbox.enqueue_camera_incident(old)
    assert db.query("SELECT id FROM notification_jobs") == []
    add()
    outbox.enqueue_camera_incident(old)
    assert db.query("SELECT id FROM notification_jobs") == []
    outbox.enqueue_camera_incident(incident())
    assert len(db.query("SELECT id FROM notification_jobs")) == 1


def test_delete_last_person_keeps_global_switch_and_reports_missing_recipient(app_state):
    configure(app_state, gmail_enabled=True)
    result, revision = add()
    team.delete(result["member"]["id"], expected_revision=revision)
    raw = config.raw_settings()["notifications"]
    assert raw["gmail_enabled"] is True and raw["team"]["members"] == []
    assert "recipients" in settings.export_admin_settings(raw)["readiness"]["gmail"]["missing"]
    assert settings.recipients_for(raw, "gmail", "camera_offline") == []


def test_cas_callback_uses_supplied_raw_snapshot_without_reentrant_config_reads(app_state, monkeypatch):
    configure(app_state)
    _, revision = team.snapshot()
    def forbidden(*args, **kwargs):
        raise AssertionError("Reentrant config read while the writer lock is held")
    monkeypatch.setattr(config, "load", forbidden)
    monkeypatch.setattr(config, "raw_settings", forbidden)
    monkeypatch.setattr(config, "raw_settings_snapshot", forbidden)
    result, _ = team.create(person(), expected_revision=revision)
    assert result["member"]["name"] == "Дежурный тест"


def telegram_person(app_state, monkeypatch):
    configure(app_state, telegram_enabled=True)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    return add(person(contacts={"telegram_username": "@test_recipient"}, platforms=["telegram"]))


def bot_reply(method, token, params=None):
    assert token == TOKEN
    if method == "getMe":
        return {"id": 123456789, "is_bot": True, "username": "NotificationTestBot"}
    if method == "getWebhookInfo":
        return {"url": ""}
    raise AssertionError("Unexpected method: " + method)


def start_link(app_state, monkeypatch):
    member, revision = telegram_person(app_state, monkeypatch)
    monkeypatch.setattr(telegram_binding, "_api", bot_reply)
    result, revision = telegram_binding.start(member["member"]["id"], expected_revision=revision)
    return member["member"]["id"], result, revision


def verify_link(identifier, link, revision, monkeypatch, chat_id=900000002):
    nonce = parse_qs(urlsplit(link["url"]).query)["start"][0]
    def api(method, token, params=None):
        if method != "getUpdates":
            return bot_reply(method, token, params)
        return [{"update_id": 1, "message": {"date": int(time.time()), "text": "/start " + nonce,
            "chat": {"id": chat_id, "type": "private", "username": "test_recipient"},
            "from": {"id": chat_id, "is_bot": False, "username": "test_recipient"}}}]
    monkeypatch.setattr(telegram_binding, "_api", api)
    return telegram_binding.confirm(identifier, expected_revision=revision)


def test_pending_private_username_never_routes_and_binding_exports_no_proof_secrets(app_state, monkeypatch):
    identifier, link, revision = start_link(app_state, monkeypatch)
    raw = config.raw_settings()["notifications"]
    nonce = parse_qs(urlsplit(link["url"]).query)["start"][0]
    persisted = app_state.config_path.read_text(encoding="utf-8")
    assert nonce not in persisted and TOKEN not in persisted
    public = team.snapshot()[0]
    assert public["members"][0]["telegram"]["status"] == "link_pending"
    assert "nonce_hash" not in json.dumps(public) and "credential_fingerprint" not in json.dumps(public)
    assert settings.recipients_for(raw, "telegram", "camera_offline") == []
    old = incident()
    outbox.enqueue_camera_incident(old)
    assert db.query("SELECT id FROM notification_jobs") == []
    result, _ = verify_link(identifier, link, revision, monkeypatch)
    assert result["member"]["telegram"]["status"] == "verified"
    assert result["member"]["telegram"]["chat_id"] == "900000002"
    current = settings.recipients_for(config.raw_settings()["notifications"], "telegram", "camera_offline")
    assert len(current) == 1 and current[0]["target"] == "900000002"
    outbox.enqueue_camera_incident(old)
    assert db.query("SELECT id FROM notification_jobs") == []
    outbox.enqueue_camera_incident(incident())
    assert db.query("SELECT recipient_target FROM notification_jobs") == [{"recipient_target": "900000002"}]


@pytest.mark.parametrize("change", ["name", "disable", "username", "platform"])
def test_editing_member_invalidates_pending_proof_generation(app_state, monkeypatch, change):
    identifier, link, revision = start_link(app_state, monkeypatch)
    context, _ = team.telegram_context(identifier)
    pending = deepcopy(context["pending"])
    payload = edit_payload(link["member"])
    if change == "name":
        payload["name"] = "Другая подпись"
    elif change == "disable":
        payload["enabled"] = False
    elif change == "username":
        payload["contacts"]["telegram_username"] = "@another_person"
    else:
        payload["platforms"] = []
    _, revision = team.update(identifier, payload, expected_revision=revision)
    current, _ = team.telegram_context(identifier)
    assert current["pending"] is None and current["generation"] > context["generation"]
    before = app_state.config_path.read_bytes()
    with pytest.raises(team.TeamError) as exc:
        team.save_pending(identifier, pending, expected_revision=revision, generation=context["generation"])
    assert exc.value.code == "telegram_binding_conflict" and app_state.config_path.read_bytes() == before


def test_rotating_bot_token_revokes_saved_numeric_route_without_config_rewrite(app_state, monkeypatch):
    identifier, link, revision = start_link(app_state, monkeypatch)
    result, revision = verify_link(identifier, link, revision, monkeypatch)
    outbox.enqueue_camera_incident(incident())
    before = app_state.config_path.read_bytes()
    # Same bot ID, different token still invalidates verification ownership.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:" + "B" * 32)
    raw = config.raw_settings()["notifications"]
    assert raw["recipients"]["telegram"][0]["target"] == "900000002"
    assert settings.recipients_for(raw, "telegram", "camera_offline") == []
    assert settings.export_admin_settings(raw)["recipients"]["telegram"] == []
    assert team.snapshot()[0]["members"][0]["telegram"]["status"] == "needs_binding"
    assert app_state.config_path.read_bytes() == before
    outbox.process_due(now=time.time() + 1)
    assert db.query("SELECT status,last_error FROM notification_jobs") == [
        {"status": "failed", "last_error": "recipient_revoked"}]


def test_verified_binding_survives_name_edit_but_reset_removes_only_that_recipient_route(app_state, monkeypatch):
    identifier, link, revision = start_link(app_state, monkeypatch)
    verified, revision = verify_link(identifier, link, revision, monkeypatch)
    data = edit_payload(verified["member"])
    data["name"] = "Новое имя сотрудника"
    changed, revision = team.update(identifier, data, expected_revision=revision)
    assert changed["member"]["telegram"]["status"] == "verified"
    outbox.enqueue_camera_incident(incident())
    reset, _ = team.reset_binding(identifier, expected_revision=revision)
    assert reset["member"]["telegram"]["status"] == "needs_binding"
    assert reset["member"]["contacts"]["telegram_username"] == "@test_recipient"
    assert settings.recipients_for(config.raw_settings()["notifications"], "telegram", "camera_offline") == []
    outbox.process_due(now=time.time() + 1)
    assert db.query("SELECT status,last_error FROM notification_jobs") == [
        {"status": "failed", "last_error": "recipient_revoked"}]


def test_binding_commit_rejects_expiry_between_remote_check_and_local_commit(app_state, monkeypatch):
    identifier, link, revision = start_link(app_state, monkeypatch)
    context, _ = team.telegram_context(identifier)
    pending = context["pending"]
    candidate = {"chat_id": "900000002", "bot_id": pending["bot_id"], "username": pending["username"],
                 "bot_username": pending["bot_username"], "verified_t": pending["created_t"],
                 "credential_fingerprint": pending["credential_fingerprint"]}
    before = app_state.config_path.read_bytes()
    monkeypatch.setattr(telegram_binding.time, "time", lambda: pending["expires_t"] + 1)
    with pytest.raises(team.TeamError) as exc:
        team.bind(identifier, candidate, expected_revision=revision, generation=context["generation"],
                  expected_nonce_hash=pending["nonce_hash"])
    assert exc.value.code == "telegram_binding_conflict" and app_state.config_path.read_bytes() == before
