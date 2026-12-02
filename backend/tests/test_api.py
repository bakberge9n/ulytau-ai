import json
import sqlite3
from contextlib import closing

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import auth, config, db
from backend.app.main import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def login(client, username="operator"):
    response = client.post("/api/login", json={"username": username, "password": username + "-test"})
    assert response.status_code == 200
    return {"Authorization": "Bearer " + response.json()["token"]}


def violation_row(**changes):
    row = dict(plate="689 BAK 20", plate_valid=1, conf=0.9, gate="auto", status="fixed",
               camera_id="CAM-01", zone="Test zone", address="Test address", detected_t=100,
               fixed_t=160, cleared_t=None, shot_detect=None, shot_fix=None, hour=0, created_at=100)
    row.update(changes)
    return db.insert("violations", row)


def parking_row(**changes):
    row = dict(plate="123 ABC 20", plate_valid=1, conf=0.9, camera_id="CAM-02", zone="Parking",
               enter_t=100, exit_t=1000, duration_sec=900, paid_min=0, amount=0,
               shot_in=None, shot_out=None, sent=0, hour=0, created_at=1000)
    row.update(changes)
    return db.insert("parkings", row)


@pytest.mark.parametrize(('table', 'insert'), [('violations', violation_row), ('parkings', parking_row)])
def test_journal_pages_reach_older_rows_and_treat_plate_search_as_literal(client, table, insert):
    headers = login(client)
    url = f'/api/{table}'
    oldest = insert(plate='TEST%_PLATE', camera_id='CAM-01')
    for _ in range(504):
        insert(plate='TESTXPLATE', camera_id='CAM-01')
    insert(camera_id='CAM-02')
    filters = {'camera_id': 'CAM-01', 'from_t': 100, 'to_t': 101}
    legacy = client.get(url, params=filters, headers=headers).json()
    assert len(legacy) == 500 and all(row['id'] != oldest for row in legacy)
    seen = []
    cursor = None
    for _ in range(6):
        params = dict(filters, page_size=100)
        if cursor is not None:
            params['before'] = cursor
        page = client.get(url, params=params, headers=headers).json()
        seen.extend(item['id'] for item in page['items'])
        cursor = page['next_before']
        if len(seen) == 100:
            insert(plate='NEW', camera_id='CAM-01')
    assert len(seen) == len(set(seen)) == 505 and seen[-1] == oldest and cursor is None
    literal = client.get(url, params={**filters, 'q': '%_', 'page_size': 100}, headers=headers).json()
    assert [item['id'] for item in literal['items']] == [oldest]
    assert client.get(url, params={'before': oldest}, headers=headers).status_code == 422


def test_admin_audit_is_protected_paged_and_returns_actual_actions(client, monkeypatch):
    monkeypatch.setitem(auth.USERS, 'inspector', 'inspector-test')
    admin, operator, inspector = (login(client, role) for role in ('admin', 'operator', 'inspector'))
    url = '/api/admin/audit'
    assert client.get(url).status_code == 401
    for headers in (operator, inspector):
        assert client.get(url, headers=headers).status_code == 403
    ids = [db.insert('audit_log', {'actor': 'operator', 'action': 'dismissed', 'source_table': 'violations',
                                  'source_id': index, 'note': 'Осмотрено', 'created_t': 1.0})
           for index in (10, 11)]
    first = client.get(url, params={'limit': 1}, headers=admin).json()
    assert first['next_before'] == ids[1] and first['items'][0]['source_id'] == 11
    second = client.get(url, params={'limit': 1, 'before': first['next_before']}, headers=admin).json()
    assert second['next_before'] is None and second['items'][0]['id'] == ids[0]


def test_unread_incidents_follow_account_and_applied_filters(client, monkeypatch):
    monkeypatch.setitem(auth.USERS, 'inspector', 'inspector-test')
    operator, inspector = (login(client, role) for role in ('operator', 'inspector'))
    incident = [db.insert('camera_incidents', {'camera_id': camera, 'started_t': float(i),
                'detected_t': float(i), 'reason': 'stream_interrupted', 'closed_t': None if i != 2 else 3.0})
                for i, camera in enumerate(('CAM-01', 'CAM-02', 'CAM-01'))]
    url = '/api/camera-incidents'
    filters = {'camera_id': 'CAM-01', 'status': 'open', 'unread_only': 'true'}
    assert client.get(url, params=filters, headers=operator).json()['unread_total'] == 1
    first = client.put(f'{url}/{incident[0]}/read', headers=operator).json()
    assert client.put(f'{url}/{incident[0]}/read', headers=operator).json() == first
    operator_data = client.get(url, params=filters, headers=operator).json()
    assert operator_data['items'] == [] and operator_data['total'] == operator_data['unread_total'] == 0
    inspector_data = client.get(url, params=filters, headers=inspector).json()
    assert inspector_data['total'] == inspector_data['unread_total'] == 1
    assert inspector_data['items'][0]['id'] == incident[0]
    all_items = client.get(url, headers=operator).json()
    assert all_items['total'] == 3 and all_items['unread_total'] == 2


def test_violation_alert_read_receipt_is_private_idempotent_and_requires_a_fixation(client):
    operator, admin = (login(client, role) for role in ('operator', 'admin'))
    fixed = violation_row()
    detected = violation_row(status='detected', fixed_t=None)
    url = f'/api/violation-alerts/{fixed}/read'
    assert client.put(url).status_code == 401
    assert client.put(f'/api/violation-alerts/{detected}/read', headers=operator).status_code == 404
    assert client.get('/api/system', headers=operator).json()['violation_alert_unread'] == 1
    receipt = client.put(url, headers=operator).json()
    assert receipt['acknowledged_t'] > 0
    assert client.put(url, headers=operator).json() == receipt
    operator_data = client.get('/api/system', headers=operator).json()
    assert operator_data['violation_alert_unread'] == 0
    assert operator_data['violation_alerts'][0]['acknowledged_t'] == receipt['acknowledged_t']
    assert client.get('/api/system', headers=admin).json()['violation_alert_unread'] == 1


@pytest.mark.parametrize("url", [
    "/api/violations", "/api/violations/1", "/api/violations/1/evidence/detected",
    "/api/parkings", "/api/parkings/1", "/api/parkings/1/evidence/enter",
    "/api/analytics", "/api/settings", "/api/learning/stats",
])
def test_private_routes_require_valid_token(client, url):
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": "Bearer invalid"}).status_code == 401


def test_login_and_empty_database_do_not_generate_events(client):
    assert client.post("/api/login", json={"username": "operator", "password": "wrong"}).status_code == 401
    headers = login(client)
    assert client.get("/api/violations", headers=headers).json() == []
    assert client.get("/api/parkings", headers=headers).json() == []
    totals = client.get("/api/analytics", headers=headers).json()
    assert totals["violations_detected"] == 0
    assert totals["violations_fixed"] == 0
    assert totals["parking_revenue"] == 0
    health = client.get("/api/health").json()
    assert health["status"] == "ok" and health["component"] == "api"
    assert "vision_status" not in health
    assert client.get("/api/system").status_code == 401


@pytest.mark.parametrize("failure", ["missing", "corrupt", "old_schema", "missing_archive"])
def test_readiness_reports_unavailable_journal_and_recovers(client, app_state, tmp_path, monkeypatch, failure):
    ready = client.get("/api/ready")
    assert ready.status_code == 200
    assert ready.json() == {"component": "api", "status": "ok"}
    assert ready.headers["Cache-Control"] == "private, no-store"

    test_db = tmp_path / "journal.sqlite3"
    if failure == "corrupt":
        test_db.write_bytes(b"not a SQLite database")
    elif failure in ("old_schema", "missing_archive"):
        with closing(sqlite3.connect(test_db)) as connection:
            connection.execute("CREATE TABLE violations(id INTEGER PRIMARY KEY)")
            if failure == "old_schema":
                connection.execute("CREATE TABLE zone_visits(id INTEGER PRIMARY KEY)")
                connection.execute(f"PRAGMA user_version={db.SCHEMA_VERSION - 1}")
            else:
                connection.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
            connection.commit()

    original = test_db.read_bytes() if test_db.exists() else None
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    ready = client.get("/api/ready")
    assert ready.status_code == 503
    assert ready.json() == {"component": "api", "status": "unavailable"}
    assert ready.headers["Cache-Control"] == "private, no-store"
    assert client.get("/api/health").status_code == 200
    assert (test_db.read_bytes() if test_db.exists() else None) == original

    monkeypatch.setattr(db, "_DB_PATH", app_state.db_path)
    assert client.get("/api/ready").status_code == 200


def test_visit_archive_filters_pages_and_checks_frame_authorization(client, app_state):
    frame = app_state.frames / 'visit.jpg'
    assert cv2.imwrite(str(frame), np.zeros((16, 16, 3), dtype=np.uint8))
    row = dict(camera_id='CAM-01', address='Test', zone_id='z', zone='Zone', first_seen_t=100,
               departed_t=102, exit_frame_t=103, state='departed', plate='689 BAK 20', plate_valid=1,
               shot_in=str(frame))
    first = db.insert('zone_visits', row)
    second = db.insert('zone_visits', dict(row, first_seen_t=200, departed_t=207, exit_frame_t=208))
    db.insert('zone_visits', dict(row, camera_id='CAM-02'))
    assert client.get('/api/zone-visits').status_code == 401
    headers = login(client)
    params = {'camera_id': 'CAM-01', 'limit': 1, 'q': '689', 'from_t': 100, 'to_t': 300}
    result = client.get('/api/zone-visits', headers=headers, params=params).json()
    item, = result['items']
    assert item['id'] == second and item['duration_sec'] == 7 and result['next_before'] == second
    assert str(frame) not in str(result)
    assert client.get(item['shot_in']).status_code == 401
    assert client.get(item['shot_in'], headers=headers).content == frame.read_bytes()
    result = client.get('/api/zone-visits', headers=headers, params=dict(params, before=second)).json()
    assert result['items'][0]['id'] == first and result['next_before'] is None
    assert client.get('/api/zone-visits', headers=headers, params=dict(params, q='%')).json()['items'] == []


def test_unicode_passwords_are_verified_without_server_errors(client, monkeypatch):
    assert client.post("/api/login", json={"username": "operator", "password": "неверный пароль"}).status_code == 401
    monkeypatch.setitem(auth.USERS, "operator", "пароль-только-для-теста")
    assert client.post("/api/login", json={"username": "operator", "password": "пароль-только-для-теста"}).status_code == 200


def test_period_camera_filters_share_analytics_boundaries(client):
    first = violation_row(detected_t=100)
    cured = violation_row(detected_t=150, status="cured", fixed_t=None, cleared_t=180)
    second = violation_row(detected_t=199)
    violation_row(detected_t=99)
    violation_row(detected_t=200)
    violation_row(detected_t=110, camera_id="CAM-02")
    params = {"from_t": 100, "to_t": 200, "camera_id": "CAM-01"}
    headers = login(client)
    rows = client.get("/api/violations", params=params, headers=headers).json()
    assert {row["id"] for row in rows} == {first, cured, second}
    totals = client.get("/api/analytics", params=params, headers=headers).json()
    assert totals["violations_detected"] == 3
    assert totals["violations_fixed"] == 2
    assert totals["violations_cured"] == 1
    assert totals["cured_pct"] == 33.3
    assert totals["repeat_offenders"] == 1
    assert totals["by_camera"] == {"CAM-01": 2}
    assert totals["by_hour"] == {"0": 2}
    filtered = client.get("/api/violations", params=dict(params, q="BAK", status="cured"), headers=headers).json()
    assert [row["id"] for row in filtered] == [cured]


def test_invalid_and_unknown_plates_do_not_count_as_repeat_offenders(client):
    for _ in range(2):
        violation_row(plate="689 BAK 99", plate_valid=0)
        violation_row(plate="", plate_valid=0)
    assert client.get("/api/analytics", headers=login(client)).json()["repeat_offenders"] == 0


def test_parking_period_uses_entry_time_and_camera(client):
    included = parking_row(enter_t=100, exit_t=5000, amount=100)
    parking_row(enter_t=200, amount=200)
    parking_row(enter_t=150, camera_id="CAM-01", amount=300)
    headers = login(client)
    params = {"from_t": 100, "to_t": 200, "camera_id": "CAM-02"}
    rows = client.get("/api/parkings", params=params, headers=headers).json()
    assert [row["id"] for row in rows] == [included]
    assert client.get(f"/api/parkings/{included}", headers=headers).json()["amount"] == 100
    totals = client.get("/api/analytics", params=params, headers=headers).json()
    assert totals["parking_count"] == 1
    assert totals["parking_revenue"] == 100


@pytest.mark.parametrize("params", [
    {"from_t": 200, "to_t": 100}, {"from_t": 100, "to_t": 100},
    {"from_t": "nan"}, {"to_t": "inf"}, {"from_t": -1},
])
def test_invalid_period_is_rejected(client, params):
    assert client.get("/api/analytics", params=params, headers=login(client)).status_code == 422


def test_settings_never_disclose_secrets_and_roundtrip_preserves_references(client, app_state, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic-telegram-secret")
    monkeypatch.setenv("SMTP_PASSWORD", "synthetic-smtp-secret")
    raw = json.loads(app_state.config_path.read_text(encoding="utf-8"))
    raw["cameras"][0]["stream_url"] = "rtsp://synthetic-user:synthetic-pass@camera.example/stream"
    app_state.config_path.write_text(json.dumps(raw), encoding="utf-8")
    config.load(force=True)
    public = client.get("/api/settings", headers=login(client)).json()
    encoded = json.dumps(public)
    for forbidden in ("synthetic-", "stream_url", "telegram_bot_token", "smtp", "notifications"):
        assert forbidden not in encoded
    public["yellow_line"]["threshold_n_sec"] = 125
    assert client.put("/api/settings", headers=login(client), json=public).status_code == 403
    response = client.put("/api/settings", headers=login(client, "admin"), json=public)
    assert response.status_code == 200
    assert response.json()["worker_restart_required"] is True
    saved = json.loads(app_state.config_path.read_text(encoding="utf-8"))
    assert saved["notifications"] == raw["notifications"]
    assert saved["cameras"][0]["stream_url"] == raw["cameras"][0]["stream_url"]
    assert saved["yellow_line"]["threshold_n_sec"] == 125
    assert saved["recognition"] == raw["recognition"]
    assert "synthetic-telegram-secret" not in app_state.config_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("payload", [
    {"notifications": {"telegram_bot_token": "do-not-store"}},
    {"yellow_line": {"threshold_n_sec": -1}},
    {"yellow_line": {"unexpected": 12}},
    {"zones": [{"id": "z", "name": "z", "kind": "forbidden", "camera_id": "missing",
                 "polygon": [[0, 0], [1, 0], [1, 1]]}]},
    {"zones": [{"id": "z", "name": "z", "kind": "forbidden", "camera_id": "CAM-01",
                 "polygon": [[0, 0], [1, 0], [2, 1]]}]},
    {"zones": [{"id": "z", "name": "z", "kind": "forbidden", "camera_id": "CAM-01",
                 "polygon": [[0, 0], [0.5, 0.5], [1, 1]]}]},
])
def test_invalid_settings_cannot_replace_configuration(client, app_state, payload):
    before = app_state.config_path.read_bytes()
    assert client.put("/api/settings", headers=login(client, "admin"), json=payload).status_code == 422
    assert app_state.config_path.read_bytes() == before


def test_public_settings_cannot_resolve_arbitrary_environment_variables(client, app_state, monkeypatch):
    monkeypatch.setenv("ULYTAU_REVIEW_SECRET", "synthetic-do-not-disclose")
    raw = json.loads(app_state.config_path.read_text(encoding="utf-8"))
    raw["zones"][0]["name"] = "ENV:ULYTAU_REVIEW_SECRET"
    app_state.config_path.write_text(json.dumps(raw), encoding="utf-8")
    public = client.get("/api/settings", headers=login(client)).json()
    assert "synthetic-do-not-disclose" not in json.dumps(public)
    assert public["zones"][0]["name"] == "ENV:ULYTAU_REVIEW_SECRET"
    before = app_state.config_path.read_bytes()
    assert client.put("/api/settings", headers=login(client, "admin"), json=public).status_code == 422
    assert app_state.config_path.read_bytes() == before


def test_evidence_requires_login_and_returns_the_actual_frame(client, app_state):
    frame = np.full((12, 18, 3), 80, dtype=np.uint8)
    path = app_state.frames / "detected.jpg"
    assert cv2.imwrite(str(path), frame)
    vid = violation_row(shot_detect=str(path))
    pid = parking_row(shot_in=str(path))
    headers = login(client)
    record = client.get(f"/api/violations/{vid}", headers=headers).json()
    url = f"/api/violations/{vid}/evidence/detected"
    assert record["shot_detect"] == url
    assert str(app_state.frames) not in json.dumps(record)
    assert client.get(url).status_code == 401
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.content == path.read_bytes()
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"
    assert client.get(f"/api/violations/{vid}/evidence/fixed", headers=headers).status_code == 404
    assert client.get(f"/api/parkings/{pid}/evidence/enter", headers=headers).content == path.read_bytes()


@pytest.mark.parametrize("kind", ["missing", "empty", "not-jpeg", "outside", "symlink"])
def test_evidence_never_serves_invalid_or_outside_files(client, app_state, tmp_path, kind):
    path = app_state.frames / "candidate.jpg"
    if kind == "empty":
        path.touch()
    elif kind == "not-jpeg":
        path.write_text("not an image")
    elif kind in ("outside", "symlink"):
        outside = tmp_path / "private.jpg"
        assert cv2.imwrite(str(outside), np.zeros((4, 4, 3), dtype=np.uint8))
        if kind == "symlink":
            path.symlink_to(outside)
        else:
            path = outside
    vid = violation_row(shot_detect=str(path))
    response = client.get(f"/api/violations/{vid}/evidence/detected", headers=login(client))
    assert response.status_code == 404


def test_unknown_record_and_evidence_kind_return_404(client):
    headers = login(client)
    assert client.get("/api/violations/123", headers=headers).status_code == 404
    assert client.get("/api/parkings/123", headers=headers).status_code == 404
    assert client.get("/api/violations/123/evidence/config", headers=headers).status_code == 404


def test_text_search_is_parameterized(client):
    violation_row()
    rows = client.get("/api/violations", params={"q": "' OR 1=1 --"}, headers=login(client)).json()
    assert rows == []
