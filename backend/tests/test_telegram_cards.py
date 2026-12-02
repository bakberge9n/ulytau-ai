from email import policy
from email.parser import BytesParser
from io import BytesIO
import json

from fastapi.testclient import TestClient

from backend.app import db
from backend.app.main import app
from backend.app.notify import channels, outbox
from backend.app.notify.channels import send_telegram
from backend.tests.test_api import login, violation_row


BASE = "/api/assistant/telegram-card"


def setup_route(app_state, target="123456"):
    app_state.settings["notifications"] = {"telegram_enabled": True, "telegram_bot_token": "123456:" + "A" * 35,
        "recipients": {"telegram": [{"id": "saved", "label": "Test contact", "target": target,
                                     "topics": ["camera_offline"], "enabled": True}]}}
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")


def test_confirmation_sends_exact_reviewed_pdf_only_once(app_state, monkeypatch):
    setup_route(app_state)
    calls = []

    def accept(request, timeout):
        calls.append(request)
        return BytesIO(b'{"ok":true,"result":{"message_id":1}}')

    monkeypatch.setattr(channels, "send_telegram", send_telegram)
    monkeypatch.setattr(channels.urllib.request, "urlopen", accept)
    with TestClient(app) as client:
        headers = login(client)
        other = login(client, "admin")
        event = violation_row(id=2)
        assert client.get(BASE + "/recipients").status_code == 401
        assert client.get(BASE + "/recipients", headers=headers).json() == {
            "recipients": [{"id": "saved", "label": "Test contact"}]}
        prepared = client.post(BASE + f"/violations/{event}", headers=headers, json={"recipient_id": "saved"})
        assert prepared.status_code == 201
        draft = BASE + "/drafts/" + prepared.json()["reference"]
        assert client.post(draft + "/confirm", headers=headers).status_code == 409
        pdf = client.get(draft + "/document.pdf", headers=headers).content
        assert pdf.startswith(b"%PDF-")
        assert client.get(draft + "/document.pdf", headers=other).status_code == 404
        assert client.post(draft + "/confirm", headers=other).status_code == 404
        assert outbox.process_due() == 0
        assert client.post(draft + "/confirm", headers=headers).json() == {"status": "pending"}
        assert client.post(draft + "/confirm", headers=headers).json() == {"status": "pending"}
        assert outbox.process_due() == 1
        assert outbox.process_due() == 0
        assert client.get(draft, headers=headers).json() == {"status": "delivered"}
        assert client.get("/api/violations/2", headers=headers).json()["notifications"][0]["status"] == "delivered"

    request, = calls
    assert request.full_url.endswith("/sendDocument")
    mime = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['Content-type']}\r\n\r\n".encode() + request.data)
    parts = {part.get_param("name", header="Content-Disposition"): part for part in mime.iter_parts()}
    assert parts["chat_id"].get_payload(decode=True) == b"123456"
    assert parts["document"].get_filename() == "violation-2.pdf"
    assert parts["document"].get_payload(decode=True) == pdf
    assert db.query("SELECT action FROM audit_log") == [{"action": "telegram_pdf_confirmed"}]


def test_target_change_and_cancel_invalidate_drafts(app_state):
    setup_route(app_state)
    with TestClient(app) as client:
        headers = login(client)
        path = BASE + f"/violations/{violation_row()}"
        first = client.post(path, headers=headers, json={"recipient_id": "saved"}).json()
        draft = BASE + "/drafts/" + first["reference"]
        assert client.get(draft + "/document.pdf", headers=headers).status_code == 200
        setup_route(app_state, target="999999")
        assert client.post(draft + "/confirm", headers=headers).status_code == 409
        assert client.delete(draft, headers=headers).status_code == 204
        assert client.post(draft + "/confirm", headers=headers).status_code == 404
        assert db.query("SELECT id FROM notification_jobs") == []

        second = client.post(path, headers=headers, json={"recipient_id": "saved"}).json()
        draft = BASE + "/drafts/" + second["reference"]
        assert client.get(draft + "/document.pdf", headers=headers).status_code == 200
        assert client.post(draft + "/confirm", headers=headers).status_code == 200
        setup_route(app_state, target="888888")
        assert outbox.process_due() == 1
        assert client.get(draft, headers=headers).json() == {"status": "failed"}
        assert db.query("SELECT last_error FROM notification_jobs") == [{"last_error": "recipient_revoked"}]


def test_compound_violations_report_uses_search_scope_and_explicit_confirmation(app_state, monkeypatch):
    import time

    setup_route(app_state)
    monkeypatch.setattr(channels, "send_telegram", send_telegram)
    calls = []

    def accept(request, timeout):
        calls.append(request)
        return BytesIO(b'{"ok":true}')

    monkeypatch.setattr(channels.urllib.request, "urlopen", accept)
    with TestClient(app) as client:
        headers = login(client)
        event = violation_row(camera_id="CAM-02", detected_t=time.time())
        violation_row(camera_id="CAM-01", detected_t=time.time())
        question = "Найди нарушения за сегодня по камере 2, сделай PDF и подготовь отправку в Telegram"
        turn = client.post("/api/assistant", headers=headers, json={"question": question}).json()
        search, report, sharing = turn["steps"]
        assert [row["id"] for row in search["events"]] == [event]
        assert sharing["share_only"] and sharing["pdf"] == report["pdf"]
        payload = {key: value for key, value in report["pdf"].items() if key != "period"}
        result = client.post(BASE + "/reports", headers=headers, json={**payload, "recipient_id": "saved"})
        assert result.status_code == 201 and result.json()["filename"] == "violations.pdf"
        draft = BASE + "/drafts/" + result.json()["reference"]
        assert outbox.process_due() == 0 and not calls
        assert client.post(draft + "/confirm", headers=headers).status_code == 409
        pdf = client.get(draft + "/document.pdf", headers=headers).content
        assert pdf.startswith(b"%PDF-")
        assert client.post(draft + "/confirm", headers=headers).json() == {"status": "pending"}
        assert outbox.process_due() == 1 and len(calls) == 1
        assert b'filename="violations.pdf"' in calls[0].data and pdf in calls[0].data


def test_weekly_telegram_request_prepares_this_calendar_week_without_enqueuing(app_state, monkeypatch):
    from datetime import datetime, timedelta
    from backend.app import assistant, reports

    setup_route(app_state)
    now = datetime(2026, 12, 3, 8, tzinfo=assistant.LOCAL_ZONE)
    monday = datetime(2026, 11, 30, tzinfo=assistant.LOCAL_ZONE)
    period_bounds = assistant.period_bounds
    monkeypatch.setattr(assistant, "period_bounds", lambda period: period_bounds(period, now))
    rendered = []
    render_pdf = reports.pdf

    def capture(table, rows, filters):
        rendered.extend(row["id"] for row in rows)
        return render_pdf(table, rows, filters)

    monkeypatch.setattr(reports, "pdf", capture)
    with TestClient(app) as client:
        operator = login(client)
        before = (monday - timedelta(seconds=1)).timestamp()
        violation_row(detected_t=before)
        event = violation_row(detected_t=monday.timestamp())
        violation_row(detected_t=(monday + timedelta(days=7)).timestamp())
        ask = "/api/assistant"
        question = "скинь в телеграм все нарушения за эту неделю"
        result = client.post(ask, headers=operator, json={"question": question}).json()
        assert result["pdf"]["period"] == "calendar_week"
        assert result["pdf"]["from_t"] == monday.timestamp()
        assert result["pdf"]["to_t"] == (monday + timedelta(days=7)).timestamp()
        payload = {key: value for key, value in result["pdf"].items() if key != "period"}
        prepared = client.post(BASE + "/reports", headers=operator, json={**payload, "recipient_id": "saved"})
        assert prepared.status_code == 201
        path = BASE + "/drafts/" + prepared.json()["reference"]
        assert client.get(path + "/document.pdf", headers=operator).content.startswith(b"%PDF-")
        assert rendered == [event]
        assert db.query("SELECT id FROM notification_jobs") == []
        unsupported = client.post(ask, headers=operator, json={
            "question": "скинь в телеграм нарушения за 12 ноября", "use_model": True})
        assert unsupported.status_code == 200 and "pdf" not in unsupported.json()


def test_camera_list_limits_search_download_and_telegram_pdf_to_exact_ids(app_state, monkeypatch):
    import time
    from backend.app import reports

    setup_route(app_state)
    sample = app_state.settings["cameras"][0]
    app_state.settings["cameras"].append({**sample, "id": "CAM-07", "address": "Third camera"})
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    rendered = []
    render_pdf = reports.pdf

    def capture(table, rows, filters):
        rendered.append({row["camera_id"] for row in rows})
        return render_pdf(table, rows, filters)

    monkeypatch.setattr(reports, "pdf", capture)
    with TestClient(app) as client:
        headers = login(client)
        camera_ids = ["CAM-01", "CAM-02", "CAM-07"]
        for camera_id in camera_ids:
            violation_row(camera_id=camera_id, detected_t=time.time())

        def ask(question, dialogue=None):
            result = client.post("/api/assistant", headers=headers, json={"question": question, "dialogue": dialogue})
            assert result.status_code == 200
            return result.json()

        state = ask("Покажи камеры 2 и 7")
        expected = ["CAM-02", "CAM-07"]
        assert state["camera_ids"] == expected
        assert [camera["id"] for camera in state["cameras"]] == expected
        search = ask("Нарушения за сегодня по CAM-02 и CAM-07")
        assert {event["camera_id"] for event in search["events"]} == set(expected)
        export = ask("Сделай по ним PDF", search["dialogue"])["pdf"]
        assert export["camera_ids"] == expected
        pdf = client.get("/api/reports/violations.pdf", params=export, headers=headers)
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        share = ask("Скинь в Telegram нарушения за сегодня по камерам 2, 7")["pdf"]
        payload = {key: value for key, value in share.items() if key != "period"}
        assert client.post(BASE + "/reports", headers=headers, json={**payload, "recipient_id": "saved"}).status_code == 201
        assert rendered == [set(expected), set(expected)]
        assert db.query("SELECT id FROM notification_jobs") == []

        all_result = ask("Нарушения за сегодня по всем камерам", search["dialogue"])
        assert {event["camera_id"] for event in all_result["events"]} == set(camera_ids)
        unknown = ask("Нарушения за сегодня по камерам 2 и 999", search["dialogue"])
        assert "999" in unknown["message"] and "events" not in unknown and "search_scope" not in unknown
        assert "pdf" not in ask("Сделай по ним PDF", search["dialogue"])
        excluded = ask("Скинь в Telegram нарушения за сегодня по всем камерам кроме CAM-02")
        assert "pdf" not in excluded


def test_operator_rescopes_report_and_confirms_only_the_reviewed_pdf(app_state, monkeypatch):
    import hashlib
    import time

    setup_route(app_state)
    calls = []

    def accept(request, timeout):
        calls.append(request)
        return BytesIO(b'{"ok":true,"result":{"message_id":1}}')

    monkeypatch.setattr(channels, "send_telegram", send_telegram)
    monkeypatch.setattr(channels.urllib.request, "urlopen", accept)
    sample = app_state.settings["cameras"][0]
    app_state.settings["cameras"].append({**sample, "id": "CAM-07", "address": "Third camera"})
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    with TestClient(app) as client:
        operator = login(client)
        for camera in ("CAM-01", "CAM-02", "CAM-07", "ARCHIVED"):
            violation_row(camera_id=camera, detected_t=time.time())

        def ask(question, dialogue=None):
            response = client.post("/api/assistant", headers=operator,
                                   json={"question": question, "dialogue": dialogue})
            assert response.status_code == 200
            return response.json()

        def prepare(scope):
            payload = {key: value for key, value in scope.items() if key != "period"}
            response = client.post(BASE + "/reports", headers=operator, json={**payload, "recipient_id": "saved"})
            assert response.status_code == 201, response.json()
            return response.json()

        first = ask("Сделай PDF за сегодня по камерам 1 и 2")
        original = prepare(first["pdf"])
        all_cameras = ask("Теперь сделай по всем камерам", first["dialogue"])
        broadened = prepare(all_cameras["pdf"])
        only_first = ask("А теперь снова только по первой камере", all_cameras["dialogue"])
        assert only_first["pdf"]["camera_id"] == "CAM-01"
        assert first["pdf"]["from_t"] == all_cameras["pdf"]["from_t"] == only_first["pdf"]["from_t"]
        assert ask("Нет, только по второй", only_first["dialogue"])["pdf"]["camera_id"] == "CAM-02"
        selected = ask("Сделай отчёт по первой и третьей")
        assert selected["pdf"]["camera_ids"] == ["CAM-01", "CAM-07"]
        contents = ask("Кого ты включил в PDF?", selected["dialogue"])["report_manifest"]
        assert [camera["id"] for camera in contents["cameras"]] == ["CAM-01", "CAM-07"]
        assert ask("Открой первый отчёт", only_first["dialogue"])["pdf"] == first["pdf"]
        share = ask("Отправь второй", only_first["dialogue"])
        assert share["pdf"] == all_cameras["pdf"] and share["share_only"] is True
        assert "pdf" not in ask("Стоп, не отправляй", only_first["dialogue"])
        previews = {}
        for draft, ids in [(original, ["CAM-01", "CAM-02"]), (broadened, ["CAM-01", "CAM-02", "CAM-07"])]:
            path = BASE + "/drafts/" + draft["reference"]
            manifest = draft["manifest"]
            assert manifest["camera_count"] == manifest["event_count"] == len(ids)
            assert [item["id"] for item in manifest["cameras"]] == ids
            assert [item["event_count"] for item in manifest["cameras"]] == [1] * len(ids)
            assert client.post(path + "/confirm", headers=operator).status_code == 409
            content = client.get(path + "/document.pdf", headers=operator).content
            assert content.startswith(b"%PDF-") and hashlib.sha256(content).hexdigest() == manifest["sha256"]
            previews[draft["reference"]] = content
        assert original["reference"] != broadened["reference"]
        assert db.query("SELECT id FROM notification_jobs") == []
        assert previews[original["reference"]] != previews[broadened["reference"]]
        original_path = BASE + "/drafts/" + original["reference"]
        broadened_path = BASE + "/drafts/" + broadened["reference"]
        assert client.post(original_path + "/confirm", headers=operator).json() == {"status": "pending"}
        assert outbox.process_due() == 1
        assert outbox.process_due() == 0
        assert client.get(broadened_path, headers=operator).json() == {"status": "draft"}

        request, = calls
        mime = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {request.headers['Content-type']}\r\n\r\n".encode() + request.data)
        document = next(part for part in mime.iter_parts() if part.get_filename())
        assert document.get_payload(decode=True) == previews[original["reference"]]

        app_state.settings["cameras"] = [camera for camera in app_state.settings["cameras"] if camera["id"] != "CAM-02"]
        app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
        assert client.post(broadened_path + "/confirm", headers=operator).status_code == 409
