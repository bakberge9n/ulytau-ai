import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import assistant, auth, db, phone_media, reports
from backend.app.main import app
from backend.tests.test_api import login, parking_row, violation_row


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


def test_period_followup_preserves_camera_and_plate_search_cannot_broaden_pdf():
    with TestClient(app) as client:
        actor = login(client)
        today, _ = assistant.period_bounds("today")
        yesterday, _ = assistant.period_bounds("yesterday")
        violation_row(camera_id="CAM-01", detected_t=today + 30)
        matching = violation_row(camera_id="CAM-01", detected_t=yesterday + 30, plate="743BMT1")
        violation_row(camera_id="CAM-02", detected_t=yesterday + 30, plate="999ABC20")
        initial = ask(client, actor, "Покажи нарушения по камере 1 за сегодня").json()
        previous = ask(client, actor, "А теперь за вчера", dialogue=initial["dialogue"]).json()
        assert [row["id"] for row in previous["events"]] == [matching]
        plate = ask(client, actor, "Найди автомобиль по номеру 743BMT1", dialogue=previous["dialogue"]).json()
        assert (plate["section"], plate["plate_query"]) == ("vehicle_search", "743BMT1")
        assert [row["id"] for row in plate["events"]] == [matching]
        assert "pdf" not in ask(client, actor, "Сделай по ним PDF", dialogue=plate["dialogue"]).json()


def test_open_turn_excludes_concurrent_updates_and_cannot_revive_cleared_context():
    with assistant.dialogue_turn("fixture-actor", None) as (key, context):
        assistant.remember("fixture-actor", key, context, {"camera_id": "CAM-01"})
    with assistant.dialogue_turn("fixture-actor", key) as (_, context):
        assert context.camera == "CAM-01"
        with pytest.raises(assistant.DialogueBusy):
            with assistant.dialogue_turn("fixture-actor", key):
                pass
        assistant.forget("fixture-actor", key)
        assistant.remember("fixture-actor", key, context, {"camera_id": "CAM-02"})
    with assistant.dialogue_turn("fixture-actor", key) as (next_key, context):
        assert next_key != key and context.camera is None


def test_parking_report_uses_parking_data_and_does_not_substitute_another_report():
    with TestClient(app) as client:
        actor = login(client)
        today, _ = assistant.period_bounds("today")
        parking_row(enter_t=today + 30)
        answer = ask(client, actor, "Сделай статистику стоянок").json()
        pdf = answer["pdf"]
        assert pdf["kind"] == "parkings" and pdf["period"] == "today"
        filters = {key: value for key, value in pdf.items() if key in ("from_t", "to_t", "operator_scope")}
        exported = client.get("/api/reports/parkings.pdf", params=filters, headers=actor)
        assert exported.content.startswith(b"%PDF-")
        assert "pdf" not in ask(client, actor, "Скинь его в телегу", dialogue=answer["dialogue"]).json()


def test_assistant_ranks_confirmed_outages_without_counting_admin_disables():
    with TestClient(app) as client:
        actor = login(client)
        now = time.time()
        events = [("CAM-01", "stale_frame"), ("CAM-01", "stream_interrupted"),
                  ("CAM-02", "stale_frame"), ("CAM-02", "disabled")]
        for index, (camera, reason) in enumerate(events, start=1):
            stamp = now - index * 120
            db.insert("camera_incidents", {"camera_id": camera, "started_t": stamp, "detected_t": stamp + 15,
                                          "closed_t": stamp + 45, "reason": reason})
        answer = ask(client, actor, "Какая камера чаще всего не работает?").json()
        assert [(item["id"], item["outages"]) for item in answer["cameras"]] == [("CAM-01", 2), ("CAM-02", 1)]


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


def test_opted_in_cloud_takes_open_question_when_local_model_is_present(monkeypatch):
    seen = []
    monkeypatch.setattr(assistant, "provider_config", lambda: ("fixture", "model"))
    monkeypatch.setattr(assistant, "local_model_config", lambda: ("local", "http://127.0.0.1", ""))

    def cloud(question, actor, context, role):
        assert role == "operator"
        seen.append(question)
        if len(seen) == 2:
            raise assistant.ProviderUnavailable
        return [assistant.Plan(action="navigate", section="map")]

    monkeypatch.setattr(assistant, "provider_plan", cloud)
    with TestClient(app) as client:
        operator = login(client)
        assert client.get("/api/assistant", headers=operator).json()["cloud_opt_in_available"]
        question = "Мне бы взглянуть, где стоят точки наблюдения."
        assert ask(client, operator, question).json()["mode"] == "local"
        answer = ask(client, operator, question, use_model=True).json()
        assert (answer["mode"], answer["section"], answer["auto_open"]) == ("openai", "map", True)
        fallback = ask(client, operator, question, use_model=True).json()
        assert fallback["mode"] == "local" and "notice" in fallback
        assert seen == [question, question]


def test_stream_actions_use_real_permitted_publishers_and_only_auto_open_an_unambiguous_camera(monkeypatch):
    monkeypatch.setenv("ULYTAU_PHONE_ENABLED", "1")
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://camera.example.test")
    with TestClient(app) as client:
        operator = login(client)
        url = "/api/phone-cameras/invitations"
        claimed_invite = client.post(url, headers=operator, json={"name": "Publishing phone"}).json()
        unused_invite = client.post(url, headers=operator, json={"name": "Unused phone"}).json()
        visible, unavailable = claimed_invite["camera_id"], unused_invite["camera_id"]
        invite_token = claimed_invite["url"].split("#", 1)[1]
        assert client.post("/api/phone-cameras/claim", json={"token": invite_token}).status_code == 200
        monkeypatch.setattr(phone_media, "publishing_camera_ids", lambda: {visible, unavailable})
        grid = ask(client, operator, "Покажи все потоки открытых камер").json()
        assert (grid["section"], grid["stream_ids"], grid["auto_open"]) == ("streams", [visible], True)
        one = ask(client, operator, "Открой подключённую камеру").json()
        assert (one["section"], one["camera_id"], one["auto_open"]) == ("streams", visible, True)
        assert ask(client, operator, "Удали вторую камеру").status_code == 403


def test_camera_tool_choices_use_server_rbac_and_never_mutate_settings(monkeypatch):
    monkeypatch.setenv("ULYTAU_PHONE_ENABLED", "1")
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://camera.example.test")
    monkeypatch.setitem(auth.USERS, "inspector", "inspector-test")
    with TestClient(app) as client:
        operator = login(client)
        admin = login(client, "admin")
        inspector = login(client, "inspector")
        before = client.get("/api/settings", headers=admin).headers["etag"]
        assert ask(client, operator, "Открой все потоки").json()["message"] == "Сейчас нет доступных телефонных трансляций."
        assert ask(client, operator, "Дай QR для новой камеры").json()["section"] == "phone_pairing"
        assert ask(client, inspector, "Дай QR для новой камеры").status_code == 403
        assert ask(client, operator, "Удали камеру CAM-01").status_code == 403
        assert ask(client, inspector, "Где поменять жёлтую линию?").status_code == 403
        assert client.delete("/api/admin/cameras/CAM-01", headers=operator).status_code == 403
        prepared = ask(client, admin, "Удали камеру CAM-01").json()
        assert (prepared["section"], prepared["camera_id"]) == ("delete_camera", "CAM-01")
        assert ask(client, admin, "Где поменять жёлтую линию?").json()["choice_section"] == "zones"
        assert client.get("/api/settings", headers=admin).headers["etag"] == before
        event = violation_row()
        opened = ask(client, operator, f"Карточка №{event}").json()
        preview = ask(client, operator, "Отправь карточку в Telegram", dialogue=opened["dialogue"]).json()
        assert preview["share_only"] is True and preview["pdf"] == {"event_id": event}
        assert ask(client, inspector, "Отправь карточку в Telegram").status_code == 403
        assert db.query("SELECT id FROM notification_jobs") == []


def test_inactive_camera_cleanup_prepares_only_confirmed_candidates_and_rechecks(app_state, monkeypatch):
    cameras = app_state.settings["cameras"]
    cameras[0].update(enabled=False)
    cameras[1].update(monitoring_enabled=True, stream_url="rtsp://127.0.0.1:1/offline-fixture")
    cameras.append({**cameras[1], "id": "CAM-03"})
    cameras.append({**cameras[1], "id": "CAM-04"})
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    now = time.time()
    with TestClient(app) as client:
        admin, operator = login(client, "admin"), login(client)
        db.insert("service_heartbeats", {"name": "monitor", "updated_t": now, "state": "running"})
        for camera in ("CAM-02", "CAM-04"):
            db.insert("camera_health", {"camera_id": camera, "state": "offline", "reason": "stale_frame",
                                        "first_seen_t": now-120, "updated_t": now})
        monkeypatch.setattr(phone_media, "publishing_camera_ids", lambda: {"CAM-04"})
        question = "удали все неактивные камеры"
        denied = ask(client, operator, question)
        assert denied.status_code == 403 and "администратор" in denied.json()["detail"]
        initial = client.get("/api/settings", headers=admin)
        review = ask(client, admin, question).json()
        assert review["choice_section"] == "delete_camera" and review["inactive_only"] == "offline"
        assert {row["id"] for row in review["cameras"]} == {"CAM-01", "CAM-02"}
        disabled = ask(client, admin, "УдалИ все отключённые камеры").json()
        assert [row["id"] for row in disabled["cameras"]] == ["CAM-01"]
        assert client.get("/api/settings", headers=admin).headers["etag"] == initial.headers["etag"]
        monkeypatch.setattr(phone_media, "publishing_camera_ids", lambda: {"CAM-02", "CAM-04"})
        headers = admin | {"If-Match": initial.headers["etag"]}
        assert client.delete("/api/admin/cameras/CAM-02?inactive_only=offline", headers=headers).status_code == 409
        assert client.delete("/api/admin/cameras/CAM-01?inactive_only=disabled", headers=headers).json()["history_preserved"]


def test_monthly_pdf_bounds_are_fixed_in_local_calendar():
    now = datetime(2026, 1, 5, 10, tzinfo=assistant.LOCAL_ZONE)
    for question, expected_period, expected in [
        ("Сделай PDF за месяц", "month", ((2025, 12, 7), (2026, 1, 6))),
        ("Сделай отчёт за прошлый месяц", "previous_month", ((2025, 12, 1), (2026, 1, 1))),
        ("Сделай PDF за текущий месяц", "calendar_month", ((2026, 1, 1), (2026, 2, 1))),
    ]:
        plan = assistant.local_plan(question)
        assert plan.action == "report" and plan.period == expected_period
        assert assistant.period_bounds(plan.period, now) == tuple(
            datetime(*date, tzinfo=assistant.LOCAL_ZONE).timestamp() for date in expected
        )


def test_incident_pdf_counts_overlaps_once_per_camera_and_clips_period(monkeypatch):
    captured = {}
    render = reports.pdf

    def capture(table, rows, filters):
        captured.update(rows=rows, seconds=filters["downtime_sec"])
        return render(table, rows, filters)

    monkeypatch.setattr(reports, "pdf", capture)
    for camera, start, recovered, closed in (
        ("CAM-01", 80, 125, 125), ("CAM-01", 115, None, 145), ("CAM-02", 130, None, None),
        ("CAM-01", 60, 100, 100), ("CAM-01", 150, 170, 170),
    ):
        db.insert("camera_incidents", {"camera_id": camera, "started_t": start, "detected_t": start,
                  "recovered_t": recovered, "closed_t": closed, "reason": "stream_interrupted"})
    with TestClient(app) as client:
        result = client.get("/api/reports/camera-incidents.pdf", params={"from_t": 100, "to_t": 150},
                            headers=login(client))
        assert result.status_code == 200 and result.content.startswith(b"%PDF-")
    assert [(r["started_t"], r["downtime_sec"]) for r in captured["rows"]] == [(130, 20), (115, 30), (80, 25)]
    assert captured["seconds"] == 65


def test_logout_revokes_one_session_for_api_ai_and_reports():
    with TestClient(app) as client:
        first, second = login(client), login(client)
        assert first != second
        assert client.post("/api/logout", headers=first).status_code == 204
        assert client.post("/api/logout", headers=first).status_code == 401
        assert client.get("/api/me", headers=first).status_code == 401
        assert client.get("/api/reports/violations.pdf", headers=first).status_code == 401
        assert ask(client, first, "Открой карту").status_code == 401
        assert client.get("/api/me", headers=second).status_code == 200


def test_feedback_is_scoped_to_its_user_and_does_not_store_message_text():
    with TestClient(app) as client:
        operator, admin = login(client), login(client, "admin")
        reply = ask(client, operator, "Открой карту").json()
        payload = {"receipt": reply["feedback_receipt"], "rating": "incorrect_data"}
        assert client.post("/api/assistant/feedback", headers=admin, json=payload).status_code == 404
        assert client.post("/api/assistant/feedback", json=payload).status_code == 401
        assert client.post("/api/assistant/feedback", headers=operator, json=payload).status_code == 204
        assert client.post("/api/assistant/feedback", headers=operator,
                           json={**payload, "rating": "helpful"}).status_code == 204
        assert client.get("/api/admin/assistant-quality", headers=operator).status_code == 403
        response = client.get("/api/admin/assistant-quality", headers=admin)
        item, = response.json()["items"]
        assert (item["rating"], item["count"], item["actions"]) == ("incorrect_data", 1, "navigate")
        assert (item["model_id"], item["instructions_version"]) == ("builtin", assistant.INSTRUCTIONS_VERSION)
        assert "Открой карту" not in str(db.query("SELECT * FROM assistant_feedback"))


def test_feedback_review_prioritizes_negative_actions_without_prompt_text():
    from scripts.eval_assistant import feedback_candidates

    issues = feedback_candidates({"items": [
        {"actions": "navigate,report", "rating": "incorrect_data", "count": 2},
        {"actions": "report", "rating": "action_missing", "count": 3},
        {"actions": "fleet", "rating": "helpful", "count": 100},
    ]})
    assert [(item["action"], item["observed_negative_ratings"]) for item in issues] == [("report", 5), ("navigate", 2)]


def test_provider_only_returns_validated_read_only_plans(monkeypatch):
    monkeypatch.setenv("ULYTAU_ASSISTANT_OPENAI_ENABLED", "1")
    monkeypatch.setenv("ULYTAU_ASSISTANT_OPENAI_MODEL", "synthetic")
    monkeypatch.setenv("ULYTAU_ASSISTANT_OPENAI_COMPLEX_MODEL", "synthetic-complex")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-server-key")
    monkeypatch.setattr(assistant, "_calls", assistant.deque())
    map_plan = assistant.Plan(action="navigate", section="map").model_dump()
    plans = iter([[assistant.Plan(action="navigate", section="timing").model_dump()],
                  [{"action": "send_telegram"}], [map_plan], [map_plan, assistant.Plan(action="fleet").model_dump()]])

    class Provider:
        def open(self, request, timeout):
            assert request.full_url == "https://api.openai.com/v1/responses"
            assert timeout == 8
            data = json.loads(request.data)
            assert data["input"].startswith("Неизвестная формулировка")
            assert data["model"] == ("synthetic-complex" if " и " in data["input"] else "synthetic")
            assert data["store"] is False
            assert "synthetic-server-key" not in str(data)
            assert data["tools"][0]["strict"] and data["tool_choice"]["name"] == "plan_actions"
            return BytesIO(json.dumps({"status": "completed", "output": [{"type": "function_call",
                "name": "plan_actions", "arguments": json.dumps({"steps": next(plans)})}]}).encode())

    monkeypatch.setattr(assistant, "build_opener", lambda *_: Provider())
    with TestClient(app) as client:
        operator = login(client)
        status = client.get("/api/assistant", headers=operator)
        assert status.json() == {"model_available": True}
        question = "Неизвестная формулировка"
        assert ask(client, operator, question, use_model=True).status_code == 403
        assert ask(client, operator, question, use_model=True).status_code == 503
        assert ask(client, operator, question, use_model=True).json()["mode"] == "openai"
        complex_result = ask(client, operator, question + " и ещё мысль", use_model=True).json()
        assert complex_result["steps"][0]["section"] == "map" and "cameras" in complex_result["steps"][1]
        assert ask(client, operator, question, use_model=True).status_code == 429


def test_conversation_resolves_camera_into_two_steps_and_keeps_accounts_separate(app_state, monkeypatch):
    now = time.time()
    cameras = app_state.settings["cameras"]
    for camera, camera_id in zip(cameras, ("CAM-03", "CAM-07")):
        camera.update(id=camera_id, monitoring_enabled=True, latitude=47.9, longitude=67.5)
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")

    actual_pdf = reports.pdf
    exported = []

    def record_pdf(table, rows, filters):
        exported.append((table, [row["camera_id"] for row in rows]))
        return actual_pdf(table, rows, filters)

    monkeypatch.setattr(reports, "pdf", record_pdf)
    with TestClient(app) as client:
        headers = login(client)
        admin = login(client, "admin")
        db.insert("service_heartbeats", {"name": "monitor", "updated_t": now, "state": "running"})
        for camera in cameras:
            camera_id = camera["id"]
            db.insert("camera_health", {"camera_id": camera_id, "state": "offline", "first_seen_t": now - 180,
                       "unhealthy_since": now - 60, "reason": "stream_interrupted", "updated_t": now})
            db.insert("camera_incidents", {"camera_id": camera_id, "address": camera["address"], "started_t": now - 60,
                       "detected_t": now - 45, "reason": "stream_interrupted"})
        overview = ask(client, headers, "Что там с камерами, всё нормально?").json()
        assert [camera["id"] for camera in overview["cameras"]] == ["CAM-03", "CAM-07"]
        assert "Сбой связи: 2" in overview["message"]
        key = overview["dialogue"]
        question = "Покажи третью. И сделай отчёт по её отключениям за неделю."
        results = ask(client, headers, question, dialogue=key).json()["steps"]
        assert results[0]["cameras"][0]["id"] == "CAM-03"
        filters = results[1]["pdf"]
        assert filters["camera_id"] == "CAM-03" and filters["kind"] == "incidents"
        assert client.get("/api/reports/camera-incidents.pdf", params=filters).status_code == 401
        report = client.get("/api/reports/camera-incidents.pdf", params=filters, headers=headers)
        assert report.content.startswith(b"%PDF-") and exported == [("camera_incidents", ["CAM-03"])]
        assert ask(client, headers, "Покажи её на карте", dialogue=key).json()["camera_id"] == "CAM-03"
        assert "steps" in ask(client, admin, question, dialogue=key).json()
        assert ask(client, admin, "Покажи её на карте", dialogue=key).json().get("camera_id") is None
        assert client.delete(f"/api/assistant/dialogue/{key}", headers=headers).status_code == 204
        assert ask(client, headers, "Покажи её на карте", dialogue=key).json().get("camera_id") is None


def test_event_follow_up_and_partial_success_keep_real_result():
    with TestClient(app) as client:
        headers = login(client)
        vid = violation_row(first_in_zone_t=20, departed_t=180)
        card = ask(client, headers, f"Карточка №{vid}").json()
        result = ask(client, headers, "Сколько она стояла?", dialogue=card["dialogue"]).json()
        assert "160 с" in result["message"]
        assert result["events"][0]["id"] == vid
        combined = ask(client, headers, "Покажи нарушения за сегодня. И покажи настройки времени стоянки.").json()
        assert combined["steps"][0]["events"] == []
        assert combined["steps"][1] == {"message": "Только для администратора"}


def test_local_model_handles_an_unrecognized_phrase_without_cloud(monkeypatch, tmp_path):
    key_file = tmp_path / "model.key"
    key_file.write_text("synthetic-local-key-abcdefghijkl", encoding="ascii")
    monkeypatch.setenv("ULYTAU_ASSISTANT_LOCAL_MODEL", "fixture-model")
    monkeypatch.setenv("ULYTAU_ASSISTANT_LOCAL_PORT", "18089")
    monkeypatch.setenv("ULYTAU_ASSISTANT_LOCAL_KEY_FILE", str(key_file))
    question = "Перенеси меня к схеме улиц."
    assert not assistant.local_steps(question)
    calls = []

    def no_cloud(*args):
        raise AssertionError("The local assistant must never fall back to the cloud")

    class LocalProvider:
        def open(self, request, timeout):
            assert request.full_url == "http://127.0.0.1:18089/v1/chat/completions"
            assert request.get_header("Authorization") == "Bearer synthetic-local-key-abcdefghijkl"
            body = json.loads(request.data)
            assert body["messages"][-1]["content"] == question
            assert body["response_format"]["type"] == "json_schema"
            calls.append(request)
            if len(calls) > 1:
                raise OSError("local server unavailable")
            content = json.dumps({"steps": [{"action": "navigate", "section": "map"}]})
            return BytesIO(json.dumps({"choices": [{"finish_reason": "stop",
                                                   "message": {"content": content}}]}).encode())

    monkeypatch.setattr(assistant, "provider_plan", no_cloud)
    monkeypatch.setattr(assistant, "build_opener", lambda *_: LocalProvider())
    with TestClient(app) as client:
        operator = login(client)
        assert client.get("/api/assistant", headers=operator).json()["local_model"]
        assert ask(client, {}, question).status_code == 401
        camera_locations = ask(client, operator, "Мне бы взглянуть, где стоят точки наблюдения.").json()
        assert camera_locations["mode"] == "local" and camera_locations["section"] == "map"
        result = ask(client, operator, question).json()
        assert result["mode"] == "local_model" and result["section"] == "map"
        assert ask(client, operator, question, use_model=True).status_code == 503


def test_five_turns_keep_second_displayed_camera_and_export_same_search(app_state, monkeypatch):
    now = time.time()
    cameras = app_state.settings["cameras"]
    for camera, camera_id in zip(cameras, ("CAM-02", "CAM-07")):
        camera.update(id=camera_id, monitoring_enabled=True, latitude=47.9, longitude=67.5)
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    start, end = assistant.period_bounds("yesterday")
    rendered = []
    actual_pdf = reports.pdf

    def capture(table, rows, filters):
        rendered.extend(row["id"] for row in rows)
        return actual_pdf(table, rows, filters)

    monkeypatch.setattr(reports, "pdf", capture)
    with TestClient(app) as client:
        operator = login(client)
        db.insert("service_heartbeats", {"name": "monitor", "updated_t": now, "state": "running"})
        for camera in cameras:
            db.insert("camera_health", {"camera_id": camera["id"], "state": "offline", "first_seen_t": now - 180,
                       "last_healthy_t": now - 75, "unhealthy_since": now - 60,
                       "reason": "stream_interrupted", "updated_t": now})
        other = violation_row(camera_id="CAM-02", detected_t=start + 1)
        event = violation_row(camera_id="CAM-07", detected_t=start + 1)
        violation_row(camera_id="CAM-07", detected_t=end)

        fleet = ask(client, operator, "Какие камеры у нас сейчас не работают?").json()
        assert [camera["id"] for camera in fleet["cameras"]] == ["CAM-02", "CAM-07"]
        key = fleet["dialogue"]
        older_pdf = ask(client, operator, "PDF по камере CAM-02", dialogue=key).json()["pdf"]
        assert older_pdf["camera_id"] == "CAM-02"
        fleet = ask(client, operator, "Какие камеры у нас сейчас не работают?", dialogue=key).json()
        camera = ask(client, operator, "А когда вторая последний раз была в сети?", dialogue=key).json()
        selected, = camera.get("cameras", [])
        assert selected["id"] == "CAM-07" and selected["last_online_t"] == now - 75
        mapped = ask(client, operator, "Покажи её на карте.", dialogue=key).json()
        assert (mapped["section"], mapped["camera_id"]) == ("map", "CAM-07")
        search = ask(client, operator, "Были по ней нарушения вчера?", dialogue=key).json()
        assert [row["id"] for row in search["events"]] == [event]
        pdf = ask(client, operator, "Сделай по ним PDF.", dialogue=key).json()["pdf"]
        assert (pdf["camera_id"], pdf["from_t"], pdf["to_t"]) == ("CAM-07", start, end)
        sharing = ask(client, operator, "Отправь его в Telegram", dialogue=key).json()
        assert sharing["share_only"] and sharing["pdf"] == pdf
        exported = client.get("/api/reports/violations.pdf", params=pdf, headers=operator)
        assert exported.status_code == 200 and exported.content.startswith(b"%PDF-")
        assert rendered == [event] and other not in rendered
        assert db.query("SELECT id FROM notification_jobs") == []


def test_periods_use_kazakhstan_midnight():
    now = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
    start, end = assistant.period_bounds("today", now)
    assert datetime.fromtimestamp(start, timezone.utc) == datetime(2026, 12, 1, 19, tzinfo=timezone.utc)
    assert end - start == timedelta(days=1).total_seconds()
