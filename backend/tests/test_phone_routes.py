from base64 import b64decode
import os
import sqlite3
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from backend.app import auth, config, db, phone_media, phone_pairing, runtime
from backend.app.main import app
from backend.tests.test_api import parking_row, violation_row


@pytest.fixture
def phone_api(monkeypatch):
    monkeypatch.setenv("ULYTAU_PHONE_ENABLED", "1")
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://guard.invalid")
    calls = []

    def exchange(cfg, method, path, body=None):
        calls.append((method, path))
        if method == "OPTIONS":
            return 204, None, '<stun:relay.invalid>; rel="ice-server"', b""
        if method == "POST":
            return 201, f"{path}/{uuid4()}", None, b"v=0\r\n"
        return 200, None, None, b""

    monkeypatch.setattr(phone_media, "_exchange", exchange)
    client = TestClient(app)

    def login(username):
        response = client.post("/api/login", json={"username": username, "password": username + "-test"})
        return {"Authorization": "Bearer " + response.json()["token"]}

    return client, login("operator"), login("admin"), calls


def enroll(client, operator, name):
    response = client.post("/api/phone-cameras/invitations", headers=operator, json={"name": name})
    assert response.status_code == 201, response.text
    body = response.json()
    url, invite = body["url"].split("#")
    assert url == "https://guard.invalid/app/phone.html?v=3"
    assert b64decode(body["qr"].split(",")[1]).startswith(b"\x89PNG")
    claimed = client.post("/api/phone-cameras/claim", json={"token": invite})
    assert claimed.status_code == 200
    assert client.post("/api/phone-cameras/claim", json={"token": invite}).status_code == 404
    return body["camera_id"], {"Authorization": "Bearer " + claimed.json()["token"]}


def test_phone_starts_monitored_and_location_updates_only_its_camera(phone_api):
    client, operator, admin, _ = phone_api
    first, own = enroll(client, operator, "Mobile location")
    second, other = enroll(client, operator, "Other phone")
    route = f"/api/phone-cameras/{first}/location"
    coordinates = {"latitude": 47.8053, "longitude": 67.7032}
    old = runtime.camera_config_revision(first)
    assert next(x for x in client.get("/api/map/cameras", headers=operator).json()["items"] if x["id"] == first)["monitoring_enabled"] is True
    assert client.get(route, headers=own).status_code == 204
    assert client.get(route, headers=other).status_code == 401
    assert client.put(route, headers=other, json=coordinates).status_code == 401
    assert client.put(route, headers=operator, json=coordinates).status_code == 401
    assert client.put(route, headers=own, json={**coordinates, "latitude": 91}).status_code == 422
    assert client.put(route, headers=own, json=coordinates).json() == {"ok": True, "monitoring_enabled": True}
    assert runtime.camera_config_revision(first) == old
    mapped = {item["id"]: item for item in client.get("/api/map/cameras", headers=operator).json()["items"]}
    assert {name: mapped[first][name] for name in coordinates} == coordinates
    assert mapped[second].get("latitude") is None
    assert client.delete(f"/api/phone-cameras/{first}/connection", headers=admin).status_code == 204
    assert client.put(route, headers=own, json=coordinates).status_code == 401


def test_phone_first_location_respects_disabled_monitoring(phone_api):
    client, operator, admin, _ = phone_api
    camera, own = enroll(client, operator, "Location with monitoring disabled")
    settings = client.get("/api/settings", headers=admin)
    cameras = settings.json()["cameras"]
    next(item for item in cameras if item["id"] == camera)["monitoring_enabled"] = False
    changed = client.put("/api/settings", headers=admin | {"If-Match": settings.headers["etag"]},
                         json={"cameras": cameras})
    assert changed.status_code == 200
    result = client.put(f"/api/phone-cameras/{camera}/location", headers=own,
                        json={"latitude": 47.8, "longitude": 67.7})
    assert result.status_code == 200
    assert result.json() == {"ok": True, "monitoring_enabled": False}


def test_phone_offers_are_scoped_and_removal_revokes_and_closes(phone_api):
    client, operator, admin, calls = phone_api
    first, one = enroll(client, operator, "Первая")
    second, two = enroll(client, operator, "Вторая")
    assert first != second
    public = client.get("/api/map/cameras", headers=operator).json()
    assert {(cam["id"], cam["phone"]) for cam in public["items"] if cam.get("phone")} == {(first, True), (second, True)}
    assert "127.0.0.1" not in str(public)
    assert client.get("/api/phone-cameras").status_code == 401
    sdp = {"Content-Type": "application/sdp"}
    assert client.post(f"/api/phone-cameras/{first}/whep", headers=sdp, content=b"v=0").status_code == 401
    assert client.post(f"/api/phone-cameras/{first}/whip", headers=sdp | two, content=b"v=0").status_code == 401
    assert client.post(f"/api/phone-cameras/{first}/whip", headers=sdp | one, content=b"v=0\r\nm=audio 9").status_code == 422
    session_first = client.post(f"/api/phone-cameras/{first}/whip", headers=sdp | one, content=b"v=0")
    session_second = client.post(f"/api/phone-cameras/{second}/whip", headers=sdp | two, content=b"v=0")
    watch = client.post(f"/api/phone-cameras/{first}/whep", headers=sdp | operator, content=b"v=0")
    assert [session_first.status_code, session_second.status_code, watch.status_code] == [201, 201, 201]
    assert client.post(f"/api/phone-cameras/{first}/whip", headers=sdp | one, content=b"v=0").status_code == 409
    assert watch.headers["location"].startswith(f"/api/phone-cameras/{first}/whep/")
    assert client.delete(watch.headers["location"], headers=admin).status_code == 404
    assert client.put(watch.headers["location"], headers=operator).status_code == 204
    etag = client.get("/api/settings", headers=admin).headers["etag"]
    sources = client.get("/api/admin/camera-sources", headers=admin).json()["items"]
    assert next(item for item in sources if item["id"] == first)["kind"] == "phone"
    source = client.put(f"/api/admin/camera-sources/{first}", headers=admin | {"If-Match": etag},
                        json={"source_env": "CAM01_SOURCE"})
    assert source.status_code == 422
    assert "/api/" not in source.json()["detail"]
    removed = client.delete(f"/api/admin/cameras/{first}", headers=admin | {"If-Match": etag})
    assert removed.status_code == 200, removed.text
    assert client.options(f"/api/phone-cameras/{first}/whip", headers=one).status_code == 401
    assert client.put(session_second.headers["location"], headers=two).status_code == 204
    assert [path.split("/")[1] for method, path in calls if method == "DELETE"] == [first, first]


def test_expired_media_session_is_closed(phone_api):
    client, operator, _, calls = phone_api
    camera, device = enroll(client, operator, "Телефон")
    response = client.post(f"/api/phone-cameras/{camera}/whip",
                           headers=device | {"Content-Type": "application/sdp"}, content=b"v=0")
    assert response.status_code == 201
    with db.conn() as connection:
        connection.execute("UPDATE phone_media_sessions SET started_t=0")
    assert client.put(response.headers["location"], headers=device).status_code == 404
    phone_media.reap()
    assert calls[-1][0] == "DELETE"
    assert not db.query("SELECT id FROM phone_media_sessions")


def test_conflicting_phone_deletion_does_not_revoke_existing_session(phone_api, monkeypatch):
    client, operator, admin, calls = phone_api
    camera, device = enroll(client, operator, 'Телефон')
    session = client.post(f'/api/phone-cameras/{camera}/whip',
                          headers=device | {'Content-Type': 'application/sdp'}, content=b'v=0')
    assert session.status_code == 201

    def conflicting_write(*args):
        raise config.SettingsConflict('Другой администратор сохранил настройки')

    monkeypatch.setattr(config, 'delete_camera', conflicting_write)
    etag = client.get('/api/settings', headers=admin).headers['etag']
    removed = client.delete(f'/api/admin/cameras/{camera}', headers=admin | {'If-Match': etag})
    assert removed.status_code == 412
    assert client.put(session.headers['location'], headers=device).status_code == 204
    assert all(method != 'DELETE' for method, _ in calls)


@pytest.mark.parametrize('failure', ['broker', 'database'])
def test_phone_deletion_reports_committed_change_when_cleanup_is_pending(phone_api, monkeypatch, failure):
    client, operator, admin, _ = phone_api
    camera, device = enroll(client, operator, 'Телефон')
    session = client.post(f'/api/phone-cameras/{camera}/whip',
                          headers=device | {'Content-Type': 'application/sdp'}, content=b'v=0')
    assert session.status_code == 201
    exchange = phone_media._exchange

    def broker(cfg, method, path, body=None):
        return (503, None, None, b'') if method == 'DELETE' else exchange(cfg, method, path, body)

    def locked_database(camera_id):
        raise sqlite3.OperationalError('database is locked')

    etag = client.get('/api/settings', headers=admin).headers['etag']
    with monkeypatch.context() as fault:
        if failure == 'broker':
            fault.setattr(phone_media, '_exchange', broker)
        else:
            fault.setattr(phone_pairing, 'revoke', locked_database)
        response = client.delete(f'/api/admin/cameras/{camera}', headers=admin | {'If-Match': etag})
        assert response.status_code == 200 and response.json()['media_cleanup_pending'] is True
    assert all(item['id'] != camera for item in client.get('/api/phone-cameras', headers=admin).json()['items'])
    assert client.put(session.headers['location'], headers=device).status_code == (401 if failure == 'broker' else 404)
    with db.conn() as connection:
        connection.execute('UPDATE phone_media_sessions SET started_t=0')
    phone_media.reap()
    assert not db.query('SELECT id FROM phone_media_sessions')
    assert client.put(session.headers['location'], headers=device).status_code == 401


def test_violation_detail_only_offers_current_phone_camera(phone_api):
    client, operator, _, _ = phone_api
    camera, _device = enroll(client, operator, "Телефон")
    phone_event = violation_row(camera_id=camera)
    parking_event = parking_row(camera_id=camera)
    standard_event = violation_row()
    phone_url = f"/api/violations/{phone_event}"

    assert client.get(phone_url).status_code == 401
    assert client.get(phone_url, headers=operator).json()["phone_camera_available"] is True
    parking_url = f"/api/parkings/{parking_event}"
    assert client.get(parking_url, headers=operator).json()["phone_camera_available"] is True
    assert "phone_camera_available" not in client.get(f"/api/violations/{standard_event}", headers=operator).json()

    assert client.delete(f"/api/phone-cameras/{camera}/connection", headers=operator).status_code == 204
    historical = client.get(phone_url, headers=operator)
    assert historical.status_code == 200 and historical.json()["camera_id"] == camera
    assert "phone_camera_available" not in historical.json()
    assert "phone_camera_available" not in client.get(parking_url, headers=operator).json()


@pytest.mark.parametrize("origin", ["https://localhost", "https://10.0.0.8", "https://192.168.3.1",
                                    "https://[::1]", "https://guard.local", "https://2130706433",
                                    "https://127.1", "https://127.0.0.0x1"])
def test_remote_phone_qr_rejects_non_public_origin(phone_api, monkeypatch, origin):
    client, operator, _, _ = phone_api
    monkeypatch.setenv("ULYTAU_PHONE_REMOTE", "1")
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", origin)
    assert client.post("/api/phone-cameras/invitations", headers=operator, json={"name": "Test"}).status_code == 503


def test_remote_phone_diagnostics_are_authorized_and_allowlisted(phone_api, monkeypatch, tmp_path):
    client, operator, _, _ = phone_api
    monkeypatch.setenv("ULYTAU_PHONE_REMOTE", "1")
    monkeypatch.setenv("ULYTAU_PUBLIC_URL", "https://guard.example.org")
    monkeypatch.setenv("ULYTAU_RUNTIME", str(tmp_path))
    invitation = client.post("/api/phone-cameras/invitations", headers=operator, json={"name": "Test"})
    assert invitation.status_code == 201
    cid = invitation.json()["camera_id"]
    diagnostics = {"received_frames": 18, "submitted_frames": 4, "analyzed_frames": 3,
                   "analysis_errors": 1, "input_fps": 15.0, "last_analyzed_at": 10,
                   "private_field": "must not propagate"}
    runtime.write_status(cid, "running", diagnostics=diagnostics)
    path = f"/api/phone-cameras/{cid}/diagnostics"
    assert client.get(path).status_code == 401
    data = client.get(path, headers=operator).json()
    assert data["camera_id"] == cid and data["received_frames"] == 18 and data["analysis_errors"] == 1
    assert data["analyzed_frames"] == 3 and data["input_fps"] == 15.0 and "private_field" not in data
    assert data["sampled_at"] >= data["updated_at"]


def test_phone_roles_share_the_camera_but_only_its_issuer_and_admin_manage_it(phone_api, monkeypatch):
    client, operator, admin, _ = phone_api
    monkeypatch.setitem(auth.USERS, "inspector", "inspector-test")
    login = client.post("/api/login", json={"username": "inspector", "password": "inspector-test"})
    inspector = {"Authorization": "Bearer " + login.json()["token"]}
    own, _ = enroll(client, operator, "Камера оператора")
    other, _ = enroll(client, admin, "Камера администратора")
    sdp = {"Content-Type": "application/sdp"}

    for headers, manageable in ((operator, {own}), (inspector, set()), (admin, {own, other})):
        phones = client.get("/api/phone-cameras", headers=headers).json()["items"]
        assert {item["id"] for item in phones if item["can_view"]} == {own, other}
        assert {item["id"] for item in phones if item["can_disconnect"]} == manageable
        assert all("issued_by" not in item for item in phones)
        assert client.get(f"/api/phone-cameras/{own}/diagnostics", headers=headers).status_code == 200
        data = client.get("/api/map/cameras", headers=headers).json()
        assert {item["id"] for item in data["items"] if item["phone"]} == {own, other}
        watch = client.post(f"/api/phone-cameras/{own}/whep", headers=headers | sdp, content=b"v=0")
        assert watch.status_code == 201
        assert client.delete(watch.headers["location"], headers=headers).status_code == 204

    assert client.post("/api/phone-cameras/invitations", headers=inspector, json={"name": "Запрещено"}).status_code == 403
    assert client.delete(f"/api/phone-cameras/{own}/connection", headers=inspector).status_code == 403
    assert client.delete(f"/api/phone-cameras/{other}/connection", headers=operator).status_code == 404
    assert client.get("/api/admin/camera-sources", headers=operator).status_code == 403
    assert client.get("/api/admin/camera-sources", headers=inspector).status_code == 403
    assert client.get("/api/admin/camera-sources", headers=admin).status_code == 200


def test_phone_diagnostics_and_analysis_frame_require_fresh_current_worker(phone_api):
    from PIL import Image

    client, operator, _, _ = phone_api
    camera, _ = enroll(client, operator, "Камера")
    path = f"/api/phone-cameras/{camera}"
    now = time.time() - 1

    def worker(state="running", **fields):
        values = dict(now=now, source_kind="live", capture_state="running", detector_ready=True,
                      last_frame_received_at=now, frame_age_seconds=0.1, max_frame_age_seconds=3.0,
                      stream_observed_since=now - 1, camera_revision=runtime.camera_config_revision(camera),
                      diagnostics={"last_analyzed_at": now, "analyzed_frames": 1})
        runtime.write_status(camera, state, **(values | fields))

    worker("preview", detector_ready=False, diagnostics={})
    preview = client.get(path + "/diagnostics", headers=operator).json()
    assert preview["video_online"] is True and preview["analysis_state"] == "disabled"
    assert client.get(path + "/analysis-frame", headers=operator).status_code == 404

    _, token = config.raw_settings_snapshot()
    config.mutate_raw_settings(lambda raw: raw["zones"].append({
        "id": "phone-zone", "name": "Phone zone", "kind": "forbidden", "camera_id": camera,
        "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]],
    }), token)
    pending = client.get(path + "/diagnostics", headers=operator).json()
    assert pending["video_online"] is False and pending["analysis_state"] == "waiting"

    worker()
    active = client.get(path + "/diagnostics", headers=operator).json()
    assert active["video_online"] is True and active["analysis_state"] == "active"
    assert "camera_revision" not in active
    map_camera = next(item for item in client.get("/api/map/cameras", headers=operator).json()["items"]
                      if item["id"] == camera)
    assert map_camera["phone_status"] == {"video_online": True, "analysis_state": "active"}
    frame = runtime.snapshot_path(camera, annotated=True)
    frame.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), "blue").save(frame)
    assert client.get(path + "/analysis-frame").status_code == 401
    response = client.get(path + "/analysis-frame", headers=operator)
    assert response.status_code == 200 and response.content == frame.read_bytes()
    assert response.headers["cache-control"] == "private, no-store"
    os.utime(frame, (now - 2, now - 2))
    assert client.get(path + "/analysis-frame", headers=operator).status_code == 404

    worker(last_frame_received_at=now - 15)
    inactive = client.get(path + "/diagnostics", headers=operator).json()
    assert inactive["video_online"] is False and inactive["analysis_state"] == "error"
    worker("error", capture_state="interrupted", error_code="processing_failed")
    failed = client.get(path + "/diagnostics", headers=operator).json()
    assert failed["video_online"] is False and failed["error_code"] == "processing_failed"
