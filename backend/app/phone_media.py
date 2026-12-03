"""Bounded, authenticated signaling to a private MediaMTX instance."""
from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address
import os
import re
from secrets import token_urlsafe
import time
from urllib.parse import urlsplit

from . import config, db, phone_pairing


MAX_SDP = 65536
MAX_SESSIONS = 48
MAX_READERS = 4
SESSION_TTL = 55
CAMERA_ID = re.compile(r"PHONE-[A-Za-z0-9_-]{16}")
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{24}")
BROKER_ID = r"[0-9a-fA-F-]{36}"


class MediaError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class PhoneSettings:
    public_url: str
    web_port: int
    rtsp_port: int

    def rtsp_source(self, camera_id: str) -> str:
        return f"rtsp://127.0.0.1:{self.rtsp_port}/{camera_id}"


def _public_host(hostname: str) -> bool:
    try:
        address = ip_address(hostname)
    except ValueError:
        host = hostname.rstrip('.').lower()
        suffix = host.rsplit('.', 1)[-1]
        return ('.' in host and suffix[0].isalpha()
                and suffix not in {'localhost', 'local', 'lan', 'internal', 'test', 'invalid'})
    return address.is_global and not address.is_multicast


def settings() -> PhoneSettings | None:
    if os.environ.get("ULYTAU_PHONE_ENABLED") != "1":
        return None
    public_url = os.environ.get("ULYTAU_PUBLIC_URL", "").rstrip("/")
    try:
        origin = urlsplit(public_url)
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.path or origin.query or origin.fragment or origin.port == 0
                or any(c.isspace() or c in "\\?#" or ord(c) < 32 for c in public_url)):
            raise ValueError
        if os.environ.get("ULYTAU_PHONE_REMOTE") == "1" and not _public_host(origin.hostname):
            raise MediaError(503, "Для удалённых камер нужен публичный HTTPS-адрес")
        web = int(os.environ.get("ULYTAU_PHONE_WEBRTC_PORT", "8889"))
        rtsp = int(os.environ.get("ULYTAU_PHONE_RTSP_PORT", "8554"))
        if not (1024 <= web <= 65535 and 1024 <= rtsp <= 65535) or web == rtsp:
            raise ValueError
    except ValueError:
        raise MediaError(503, "Настройте HTTPS-адрес и локальные медиапорты") from None
    return PhoneSettings(public_url, web, rtsp)


def require_settings() -> PhoneSettings:
    result = settings()
    if result is None:
        raise MediaError(404, "Подключение смартфонов выключено")
    return result


def create_invite(actor: str, name: str) -> phone_pairing.Invitation:
    cfg = require_settings()
    if not name or name.startswith("ENV:"):
        raise MediaError(422, "Укажите название камеры")
    try:
        invitation = phone_pairing.issue(actor)
    except phone_pairing.PairingLimit:
        raise MediaError(429, "Достигнут лимит приглашений или камер") from None
    camera_id = invitation.camera_id

    def add_camera(raw):
        raw.setdefault("cameras", []).append({
            "id": camera_id, "address": name, "role": "yellow_line", "fps_process": 2,
            "enabled": True, "monitoring_enabled": True, "phone": True, "phone_location_shared": False,
            "stream_url": cfg.rtsp_source(camera_id),
        })

    try:
        for _ in range(3):
            _, revision = config.raw_settings_snapshot()
            try:
                config.mutate_raw_settings(add_camera, revision)
            except config.SettingsConflict:
                continue
            return invitation
        raise MediaError(409, "Настройки изменились. Повторите добавление камеры")
    except BaseException:
        phone_pairing.revoke(camera_id)
        raise


def phone_cameras() -> dict:
    return {camera["id"]: camera for camera in config.raw_settings().get("cameras", [])
            if camera.get("phone") is True and CAMERA_ID.fullmatch(camera["id"])}


def publishing_camera_ids() -> set[str]:
    return {row["camera_id"] for row in db.query(
        "SELECT DISTINCT camera_id FROM phone_media_sessions "
        "WHERE kind='whip' AND upstream IS NOT NULL AND started_t>?",
        (time.time() - SESSION_TTL,))}


def camera_available(camera_id: str) -> bool:
    if not CAMERA_ID.fullmatch(camera_id):
        return False
    camera = phone_cameras().get(camera_id)
    if camera is None or not camera.get("enabled", True) or camera.get("maintenance", False):
        return False
    return db.conn().execute("SELECT 1 FROM phone_pairings WHERE camera_id=? AND revoked_t IS NULL",
                             (camera_id,)).fetchone() is not None


def inventory(user: dict) -> list[dict]:
    paired = {row["camera_id"]: row for row in db.query(
        "SELECT camera_id,expires_t,claimed_t,issued_by FROM phone_pairings WHERE revoked_t IS NULL")}
    now = time.time()
    return [{"id": key, "name": camera.get("address", key), "role": camera.get("role", "yellow_line"),
             "paired": paired[key]["claimed_t"] is not None,
             "can_view": bool(camera.get("enabled", True) and not camera.get("maintenance", False)
                              and paired[key]["claimed_t"] is not None),
             "can_disconnect": user["role"] == "admin" or (
                 user["role"] == "operator" and paired[key]["issued_by"] == user["sub"])}
            for key, camera in phone_cameras().items()
            if key in paired and (paired[key]["claimed_t"] is not None or paired[key]["expires_t"] > now)]


def _exchange(cfg: PhoneSettings, verb: str, path: str, body: bytes | None = None):
    connection = HTTPConnection("127.0.0.1", cfg.web_port, timeout=5)
    try:
        headers = {"Content-Type": "application/sdp"} if body is not None else {}
        connection.request(verb, path, body, headers)
        with connection.getresponse() as response:
            data = response.read(MAX_SDP + 1)
            if len(data) > MAX_SDP:
                raise MediaError(502, "Медиасервер вернул слишком большой ответ")
            return response.status, response.getheader("Location"), response.getheader("Link"), data
    except (OSError, HTTPException):
        raise MediaError(503, "Медиасервер недоступен") from None
    finally:
        connection.close()


def options(camera_id: str, kind: str) -> str | None:
    status, _, links, _ = _exchange(require_settings(), "OPTIONS", f"/{camera_id}/{kind}")
    if status not in (200, 204):
        raise MediaError(503, "Настройки ICE недоступны")
    return links


def begin(camera_id: str, kind: str, owner: str, body: bytes) -> tuple[str, bytes]:
    cfg = require_settings()
    session = token_urlsafe(18)
    with db.conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        connection.execute("DELETE FROM phone_media_sessions WHERE upstream IS NULL AND started_t < ?", (now - 60,))
        if not camera_available(camera_id):
            raise MediaError(404, "Камера недоступна")
        total, = connection.execute("SELECT COUNT(*) FROM phone_media_sessions").fetchone()
        count, = connection.execute(
            "SELECT COUNT(*) FROM phone_media_sessions WHERE camera_id=? AND kind=?", (camera_id, kind)).fetchone()
        if total >= MAX_SESSIONS or count >= (1 if kind == "whip" else MAX_READERS):
            raise MediaError(409, "Достигнут лимит видеосессий")
        connection.execute(
            "INSERT INTO phone_media_sessions(id,camera_id,kind,owner,started_t) VALUES(?,?,?,?,?)",
            (session, camera_id, kind, owner, now))
    local_path = f"/{camera_id}/{kind}"
    upstream = None
    try:
        status, location, _, data = _exchange(cfg, "POST", local_path, body)
        if status != 201:
            raise MediaError(409 if status in (400, 404, 409) else 502,
                             "Поток пока недоступен или формат видео не поддерживается")
        if not location or not re.fullmatch(re.escape(local_path) + "/" + BROKER_ID, location):
            raise MediaError(502, "Медиасервер вернул неверный адрес сессии")
        upstream = location
        with db.conn() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not camera_available(camera_id) or connection.execute(
                    "UPDATE phone_media_sessions SET upstream=? WHERE id=?", (upstream, session)).rowcount != 1:
                raise MediaError(409, "Камера отключена")
        return session, data
    except BaseException:
        with db.conn() as connection:
            connection.execute("DELETE FROM phone_media_sessions WHERE id=?", (session,))
        if upstream:
            try:
                _exchange(cfg, "DELETE", upstream)
            except MediaError:
                pass
        raise


def end(camera_id: str, session: str, owner: str, kind: str) -> bool:
    if not CAMERA_ID.fullmatch(camera_id) or not SESSION_ID.fullmatch(session):
        return False
    row = db.conn().execute("""
        SELECT upstream FROM phone_media_sessions WHERE id=? AND camera_id=? AND owner=? AND kind=?
        """, (session, camera_id, owner, kind)).fetchone()
    if row is None:
        return False
    _close_rows([{"id": session, "upstream": row["upstream"]}])
    return True


def touch(camera_id: str, session: str, owner: str, kind: str) -> bool:
    if not camera_available(camera_id) or not SESSION_ID.fullmatch(session):
        return False
    now = time.time()
    with db.conn() as connection:
        return connection.execute("""
            UPDATE phone_media_sessions SET started_t=?
            WHERE id=? AND camera_id=? AND kind=? AND owner=? AND upstream IS NOT NULL AND started_t>?
            """, (now, session, camera_id, kind, owner, now - SESSION_TTL)).rowcount == 1


def reap() -> None:
    retired = config.raw_settings().get('camera_registry', {}).get('retired', {})
    if retired:
        for row in db.query('SELECT camera_id FROM phone_pairings WHERE revoked_t IS NULL'):
            if row['camera_id'] in retired:
                phone_pairing.revoke(row['camera_id'])
    _close_rows(db.query("SELECT id,upstream FROM phone_media_sessions WHERE started_t <= ?",
                         (time.time() - SESSION_TTL,)))


def _close_rows(rows: list[dict]) -> None:
    if not rows:
        return
    cfg = require_settings()
    for row in rows:
        if row["upstream"] is not None:
            status, *_ = _exchange(cfg, "DELETE", row["upstream"])
            if status not in (200, 204, 404, 410):
                raise MediaError(503, "Не удалось завершить видеосессию")
        with db.conn() as connection:
            connection.execute("DELETE FROM phone_media_sessions WHERE id=?", (row["id"],))


def disconnect(camera_id: str) -> None:
    if not CAMERA_ID.fullmatch(camera_id):
        raise MediaError(404, "Камера не найдена")
    phone_pairing.revoke(camera_id)
    _close_rows(db.query("SELECT id,upstream FROM phone_media_sessions WHERE camera_id=?", (camera_id,)))
