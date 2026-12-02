import json
from datetime import datetime, timedelta, timezone
from io import BytesIO

from fastapi.testclient import TestClient

from backend.app import assistant
from backend.app.main import app
from backend.tests.test_api import login, violation_row


def ask(client, headers, question, **extra):
    return client.post("/api/assistant", headers=headers, json={"question": question, **extra})


def test_operator_searches_real_records_and_downloads_protected_pdfs():
    with TestClient(app) as client:
        assert ask(client, {}, "Открой карту").status_code == 401
        headers = login(client)
        overview = client.get("/api/operator-overview", headers=headers).json()
        assert overview["cameras"] == 2 and overview["latest"] == []
        now = datetime.now(timezone.utc).timestamp()
        event = violation_row(detected_t=now, plate="743BMT1", plate_valid=0)
        violation_row(detected_t=now - 2 * 86400)
        events = ask(client, headers, "Покажи нарушения за сегодня").json()["events"]
        assert [item["id"] for item in events] == [event]
        assert events[0]["plate"] == "743BMT1" and events[0]["plate_valid"] == 0
        assert ask(client, headers, "Покажи подтверждённые нарушения").json()["events"] == []
        assert ask(client, headers, "Открой карту").json()["section"] == "map"
        assert ask(client, headers, "Покажи камеру 1").json()["cameras"][0]["id"] == "CAM-01"
        card = ask(client, headers, f"Карточка №{event}").json()
        assert card["pdf"]["event_id"] == event
        assert client.get(f"/api/violations/{event}/card.pdf").status_code == 401
        assert client.get(f"/api/violations/{event}/card.pdf", headers=headers).content.startswith(b"%PDF-")
        params = ask(client, headers, "Сделай PDF за сегодня").json()["pdf"]
        assert params["from_t"] <= now < params["to_t"]
        assert client.get("/api/reports/violations.pdf", params=params, headers=headers).content.startswith(b"%PDF-")
        assert "pdf" not in ask(client, headers, "Сделай PDF по номеру 123").json()
        assert "pdf" not in ask(client, headers, "Сделай PDF камеры 1 за 12 ноября").json()


def test_roles_and_no_implicit_provider_call(monkeypatch):
    def blocked(*args):
        raise AssertionError("Provider called without consent")

    monkeypatch.setattr(assistant, "provider_plan", blocked)
    with TestClient(app) as client:
        operator = login(client)
        admin = login(client, "admin")
        assert ask(client, operator, "Покажи настройки времени стоянки").status_code == 403
        assert ask(client, admin, "Покажи настройки времени стоянки").json()["section"] == "timing"
        assert ask(client, operator, "Где добавить новую камеру?").status_code == 403
        assert ask(client, admin, "Где добавить новую камеру?").json()["section"] == "add_camera"
        event = violation_row()
        preview = ask(client, admin, f"Отправь карточку №{event} в Telegram", use_model=True).json()
        assert preview["mode"] == "local" and preview["pdf"]["event_id"] == event
        assert ask(client, operator, "Что тут доступно?").json()["mode"] == "local"


def test_provider_only_returns_validated_read_only_plans(monkeypatch):
    monkeypatch.setenv("ULYTAU_ASSISTANT_OPENAI_ENABLED", "1")
    monkeypatch.setenv("ULYTAU_ASSISTANT_OPENAI_MODEL", "synthetic")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-server-key")
    monkeypatch.setattr(assistant, "_calls", assistant.deque())
    plans = iter([assistant.Plan(action="navigate", section="timing").model_dump(),
                  {"action": "send_telegram"}, assistant.Plan(action="navigate", section="map").model_dump()])

    class Provider:
        def open(self, request, timeout):
            assert request.full_url == "https://api.openai.com/v1/responses"
            assert timeout == 8
            data = json.loads(request.data)
            assert data["input"] == "Неизвестная формулировка"
            assert data["store"] is False
            assert "synthetic-server-key" not in str(data)
            return BytesIO(json.dumps({"status": "completed", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(next(plans))}]}]}).encode())

    monkeypatch.setattr(assistant, "build_opener", lambda *_: Provider())
    with TestClient(app) as client:
        operator = login(client)
        status = client.get("/api/assistant", headers=operator)
        assert status.json() == {"model_available": True}
        question = "Неизвестная формулировка"
        assert ask(client, operator, question, use_model=True).status_code == 403
        assert ask(client, operator, question, use_model=True).status_code == 503
        assert ask(client, operator, question, use_model=True).json()["mode"] == "openai"
        assistant.reserve_call("operator")
        assert ask(client, operator, question, use_model=True).status_code == 429


def test_periods_use_kazakhstan_midnight():
    now = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
    start, end = assistant.period_bounds("today", now)
    assert datetime.fromtimestamp(start, timezone.utc) == datetime(2026, 12, 1, 19, tzinfo=timezone.utc)
    assert end - start == timedelta(days=1).total_seconds()
