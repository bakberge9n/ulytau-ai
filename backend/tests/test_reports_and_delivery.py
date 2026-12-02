from io import BytesIO
import json
import time

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image
import pytest

from backend.app import auth, config, db
from backend.app.main import app
from backend.app.notify import channels, outbox
from backend.tests.test_api import login, violation_row, parking_row


def enable_channel(app_state):
    settings = app_state.settings
    settings["notifications"]["telegram_enabled"] = True
    app_state.config_path.write_text(json.dumps(settings), encoding="utf-8")
    config.load(force=True)


def test_xlsx_uses_period_camera_status_and_literal_cells():
    with TestClient(app) as client:
        vid = violation_row(plate="=HYPERLINK(\"https://invalid\")", zone="Жёлтая линия", detected_t=100)
        violation_row(detected_t=200)
        violation_row(camera_id="CAM-02")
        violation_row(status="review")
        url = "/api/reports/violations.xlsx?from_t=100&to_t=200&camera_id=CAM-01&status=fixed"
        assert client.get(url).status_code == 401
        result = client.get(url, headers=login(client))
    assert result.status_code == 200
    book = load_workbook(BytesIO(result.content), data_only=False)
    page = book["События"]
    assert page.max_row == 2 and page.cell(2, 1).value == vid
    assert page.cell(2, 2).value.startswith("=HYPERLINK")
    assert page.cell(2, 2).data_type == "s"
    assert page.cell(2, 5).value == "Жёлтая линия"
    assert book["Параметры"].cell(4, 2).value == "1970-01-01 00:03:20"
    assert ("Общее", "Зафиксировано", 1) in list(book["Сводка"].values)
    assert ("Камеры", "CAM-01", 1) in list(book["Сводка"].values)
    assert result.headers["cache-control"] == "private, no-store"


def test_pdf_is_real_document_with_cyrillic_and_empty_period():
    with TestClient(app) as client:
        violation_row(zone="Жёлтая линия", review_reason="Кадры отсутствовали")
        headers = login(client)
        result = client.get("/api/reports/violations.pdf", headers=headers)
        assert result.status_code == 200
        assert result.content.startswith(b"%PDF-")
        assert b"/FontFile2" in result.content  # Embedded Unicode TrueType font.
        empty = client.get("/api/reports/violations.pdf?from_t=999", headers=headers)
        assert empty.status_code == 200 and empty.content.startswith(b"%PDF-")


@pytest.mark.parametrize(("plate", "valid", "verified", "expected"), [
    ("743BMT1", 0, None, "ГРНЗ по OCR: 743BMT1 (требует проверки)"),
    ("743 BMT 10", 1, None, "ГРНЗ по OCR: 743 BMT 10"),
    ("743BMT1", 0, "743 BMT 10", "ГРНЗ, проверенный сотрудником: 743 BMT 10"),
    ("", 0, None, "ГРНЗ по OCR: Не распознан"),
])
def test_violation_pdf_displays_one_plate_with_its_verification_state(monkeypatch, plate, valid, verified, expected):
    from reportlab import platypus
    from backend.app import reports

    plate_lines = []
    paragraph = platypus.Paragraph

    def capture(text, *args, **kwargs):
        if text.startswith("ГРНЗ") or text.startswith("Кандидат OCR"):
            plate_lines.append(text)
        return paragraph(text, *args, **kwargs)

    monkeypatch.setattr(platypus, "Paragraph", capture)
    pdf = reports.violation_card_pdf({"id": 2, "status": "fixed", "plate": plate, "plate_valid": valid},
                                     {}, confirmed_plate=verified)
    assert pdf.startswith(b"%PDF-")
    assert plate_lines == [expected]


def test_violation_card_pdf_is_private_and_embeds_both_valid_frames(app_state):
    detected = app_state.frames / "detected.jpg"
    fixed = app_state.frames / "fixed.jpg"
    Image.new("RGB", (320, 180), "red").save(detected)
    Image.new("RGB", (320, 180), "green").save(fixed)
    vid = violation_row(shot_detect=str(detected), shot_fix=str(fixed), first_in_zone_t=0, departed_t=170)
    url = f"/api/violations/{vid}/card.pdf"
    with TestClient(app) as client:
        assert client.get(url).status_code == 401
        headers = login(client)
        result = client.get(url, headers=headers)
        assert result.status_code == 200
        assert result.headers["cache-control"] == "private, no-store"
        assert result.headers["content-disposition"] == f'attachment; filename="violation-{vid}.pdf"'
        assert result.content.startswith(b"%PDF-") and result.content.count(b"/Subtype /Image") == 2
        fixed.write_bytes(b"invalid photo")
        assert client.get(url, headers=headers).content.count(b"/Subtype /Image") == 1
        assert client.get("/api/violations/9999/card.pdf", headers=headers).status_code == 404


def test_recent_alerts_only_include_fixed_violations_in_fix_order():
    recent = violation_row(fixed_t=500, plate="", plate_valid=0)
    first = violation_row(fixed_t=300)
    violation_row(status="cured", fixed_t=None)
    violation_row(status="detected", fixed_t=None)
    violation_row(status="review", fixed_t=None)
    with TestClient(app) as client:
        assert client.get("/api/system").status_code == 401
        alerts = client.get("/api/system", headers=login(client)).json()["violation_alerts"]
    assert [row["id"] for row in alerts] == [recent, first]
    assert alerts[0]["plate_valid"] == 0


def test_confirmed_pdf_cannot_export_replaced_evidence(app_state):
    from backend.app import cases

    detected = app_state.frames / "detected.jpg"
    fixed = app_state.frames / "fixed.jpg"
    Image.new("RGB", (320, 180), "red").save(detected)
    Image.new("RGB", (320, 180), "green").save(fixed)
    vid = violation_row(shot_detect=str(detected), shot_fix=str(fixed))
    cases.review(vid, action="confirm", actor="inspector", plate="123 ABC 20", note="Checked both frames",
                 expected_version=0)
    url = f"/api/violations/{vid}/card.pdf"
    with TestClient(app) as client:
        headers = login(client)
        assert client.get(url, headers=headers).status_code == 200
        Image.new("RGB", (320, 180), "blue").save(fixed)
        assert client.get(url, headers=headers).status_code == 409

def test_review_parking_is_not_revenue():
    parking_row(amount=100, status="completed")
    parking_row(amount=999, status="review")
    with TestClient(app) as client:
        result = client.get("/api/analytics", headers=login(client)).json()
    assert result["parking_count"] == 1
    assert result["parking_revenue"] == 100


def test_unverified_parking_report_explains_absent_charge():
    parking_row(plate="6O9BAK2O", plate_valid=0, status="review", amount=None,
                duration_sec=None, paid_min=None, exit_t=None, review_reason="plate_unverified")
    with TestClient(app) as client:
        result = client.get("/api/reports/parkings.xlsx", headers=login(client))
    assert result.status_code == 200
    page = load_workbook(BytesIO(result.content))["События"]
    assert page.cell(2, 2).value == "6O9BAK2O"
    assert page.cell(2, 3).value == "Нет"
    assert page.cell(2, 10).value is None
    assert "Номер автомобиля не подтверждён" in page.cell(2, 11).value
    assert "начисление не выполнено" in page.cell(2, 11).value


def test_notification_is_enqueued_once_and_only_acknowledgement_marks_sent(app_state, monkeypatch):
    enable_channel(app_state)
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://parking.example")
    pid = parking_row()
    outbox.enqueue("parkings", pid)
    outbox.enqueue("parkings", pid)
    jobs = db.query("SELECT * FROM notification_jobs")
    assert len(jobs) == 1 and jobs[0]["status"] == "pending"
    assert "1970-01-01T00:16:40+00:00" in jobs[0]["text"]
    assert f"https://parking.example/#/parkings/{pid}" in jobs[0]["text"]
    assert db.query("SELECT sent FROM parkings")[0]["sent"] == 0
    sent = []
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: sent.append(args) or channels.DeliveryResult("delivered"))
    assert outbox.process_due(now=time.time()+1) == 1
    assert outbox.process_due(now=time.time()+2) == 0
    assert len(sent) == 1
    assert outbox.summaries("parkings", pid)[0]["status"] == "delivered"
    assert db.query("SELECT sent FROM parkings")[0]["sent"] == 1


def test_retry_and_ambiguous_delivery_are_distinct(app_state, monkeypatch):
    enable_channel(app_state)
    vid = violation_row()
    outbox.enqueue("violations", vid)
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: channels.DeliveryResult("retry", "provider_rate_limit"))
    now = time.time() + 1
    assert outbox.process_due(now=now) == 1
    assert outbox.process_due(now=now + 1) == 0
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: channels.DeliveryResult("uncertain", "delivery_outcome_unknown"))
    assert outbox.process_due(now=now + 31) == 1
    assert outbox.process_due(now=now + 10000) == 0
    job = outbox.summaries("violations", vid)[0]
    assert job["status"] == "uncertain" and job["attempts"] == 2 and job["delivered_t"] is None


def test_interrupted_delivery_does_not_silently_resend(app_state):
    enable_channel(app_state)
    vid = violation_row()
    outbox.enqueue("violations", vid)
    job = db.query("SELECT * FROM notification_jobs")[0]
    db.update("notification_jobs", job["id"], {"status": "sending", "updated_t": 100})
    outbox.recover_interrupted(now=300)
    assert outbox.summaries("violations", vid)[0]["status"] == "uncertain"


def test_dismissal_is_explicit_audited_and_cannot_fabricate_fixation():
    vid = violation_row(status="review", fixed_t=None, review_reason="observation_gap")
    db.insert("episode_guards", {"camera_id": "CAM-01", "zone_id": "z", "plate": "", "box": "[0,0,1,1]", "violation_id": vid, "updated_t": 100})
    with TestClient(app) as client:
        headers = login(client)
        result = client.post(f"/api/violations/{vid}/dismiss", json={"note": "Проверено: нет достаточных кадров"}, headers=headers)
        assert result.status_code == 200
        assert result.json()["status"] == "dismissed" and result.json()["fixed_t"] is None
        assert client.post(f"/api/violations/{vid}/dismiss", json={"note": "Повторная проверка"}, headers=headers).status_code == 409
    assert db.query("SELECT * FROM episode_guards") == []
    assert db.query("SELECT actor,action FROM audit_log") == [{"actor": "operator", "action": "dismiss"}]


def test_export_limit_is_explicit_not_silent_truncation(monkeypatch):
    from backend.app import reports
    monkeypatch.setattr(reports, "MAX_ROWS", 1)
    violation_row()
    violation_row()
    with TestClient(app) as client:
        assert client.get("/api/reports/violations.xlsx", headers=login(client)).status_code == 413


def test_report_handles_legacy_xml_control_characters():
    violation_row(zone="Zone\x0bname", plate="AA\x00BB")
    with TestClient(app) as client:
        response = client.get("/api/reports/violations.xlsx", headers=login(client))
    assert response.status_code == 200
    book = load_workbook(BytesIO(response.content))
    assert book["События"].cell(2, 5).value == "Zone�name"


def test_invalid_public_url_does_not_crash_event_recording(app_state, monkeypatch):
    enable_channel(app_state)
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://[")
    outbox.enqueue("violations", violation_row())
    assert "не настроен" in db.query("SELECT text FROM notification_jobs")[0]["text"]


def test_stale_settings_write_is_rejected_without_overwriting(app_state):
    with TestClient(app) as client:
        headers = login(client, "admin")
        original = client.get("/api/settings", headers=headers)
        a = client.put("/api/settings", headers=dict(headers, **{"If-Match": original.headers["etag"]}),
                       json={"yellow_line": {"threshold_n_sec": 125}})
        assert a.status_code == 200 and a.headers["etag"] != original.headers["etag"]
        before = app_state.config_path.read_bytes()
        b = client.put("/api/settings", headers=dict(headers, **{"If-Match": original.headers["etag"]}),
                       json={"yellow_line": {"threshold_n_sec": 126}})
        assert b.status_code == 412
        assert app_state.config_path.read_bytes() == before


def test_admin_guard_release_preserves_fixed_event():
    vid = violation_row()
    db.insert("episode_guards", {"camera_id": "CAM-01", "zone_id": "z", "plate": "", "box": "[0,0,1,1]", "violation_id": vid, "updated_t": 100})
    with TestClient(app) as client:
        url = f"/api/violations/{vid}/release-guard"
        assert client.post(url, json={"note": "Место осмотрено"}, headers=login(client)).status_code == 403
        response = client.post(url, json={"note": "Место осмотрено и свободно"}, headers=login(client, "admin"))
        assert response.status_code == 200
        assert response.json()["status"] == "fixed" and response.json()["fixed_t"] == 160
        assert response.json()["active_guard"] is False
    assert db.query("SELECT action FROM audit_log")[0]["action"] == "guard_release"
