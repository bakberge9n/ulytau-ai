from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import datetime
import os
from contextlib import asynccontextmanager, suppress
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from . import accounts, assistant, assistant_quality, auth, cases, config, db, evidence, monitoring, reports, runtime, team
from .learning import active_learning
from .notify import outbox
from .notify import telegram_binding, telegram_cards
from .notify import settings as notification_routes
from .notify.settings import NotificationSettings, WhatsAppSettings, export_admin_settings
from .geometry import validate_polygon
from . import phone_media, phone_pairing
from .phone_routes import build_router as build_phone_router


@asynccontextmanager
async def lifespan(app):
    auth.validate_configuration()
    db.conn()
    async def media_cleanup():
        while True:
            await asyncio.sleep(10)
            try:
                await run_in_threadpool(phone_media.reap)
            except (phone_media.MediaError, OSError, sqlite3.Error):
                logging.warning("Phone media cleanup is temporarily unavailable")

    cleanup = asyncio.create_task(media_cleanup()) if os.environ.get("ULYTAU_PHONE_ENABLED") == "1" else None
    try:
        yield
    finally:
        if cleanup:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup


app = FastAPI(title="Ulytau AI Hub API", version="1.4.0-rc1", lifespan=lifespan)
FRONTEND = config.PROJECT_ROOT / "frontend"


@app.exception_handler(RequestValidationError)
async def safe_validation_error(request: Request, exc: RequestValidationError):
    # Pydantic's default errors include the rejected input, including passwords
    # and camera credentials. Return field guidance without input/body/context.
    return JSONResponse({'detail': [{'loc': item['loc'], 'msg': item['msg'], 'type': item['type']}
                                    for item in exc.errors()]}, status_code=422)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


def require_user(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Требуется авторизация")
    token = authorization[7:].strip()
    user = auth.decode(token)
    if not user or auth.session_revoked(token):
        raise HTTPException(401, "Требуется авторизация")
    return user


def require_admin(user=Depends(require_user)):
    if user.get("role") != "admin":
        raise HTTPException(403, "Только для администратора")
    return user


def require_operator(user=Depends(require_user)):
    if user.get("role") not in ("operator", "admin"):
        raise HTTPException(403, "Требуется роль оператора или администратора")
    return user


def require_inspector(user=Depends(require_user)):
    if user.get("role") not in ("inspector", "admin"):
        raise HTTPException(403, "Требуется роль проверяющего сотрудника или администратора")
    return user


app.include_router(build_phone_router(require_user, require_operator))


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class CorrectionIn(BaseModel):
    corrected_plate: str = Field(min_length=1, max_length=32)


class ReviewIn(BaseModel):
    note: str = Field(min_length=5, max_length=1000)


class StrictSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CameraSettings(StrictSettings):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    address: str = Field(max_length=500)
    role: Literal["yellow_line", "parking"]
    fps_process: float = Field(default=5, gt=0, le=120)
    enabled: StrictBool = True
    monitoring_enabled: StrictBool = False
    maintenance: StrictBool = False
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def coordinate_pair(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Широта и долгота задаются или очищаются вместе")
        if ("latitude" in self.model_fields_set) != ("longitude" in self.model_fields_set):
            raise ValueError("Передайте оба поля координат")
        return self


class MonitoringSettings(StrictSettings):
    enabled: StrictBool = True
    stale_after_sec: float = Field(default=30, ge=1, le=86400)
    failure_after_sec: float = Field(default=15, ge=1, le=86400)
    startup_grace_sec: float = Field(default=180, ge=1, le=86400)
    recovery_after_sec: float = Field(default=10, ge=1, le=86400)


class CameraSourceIn(StrictSettings):
    source_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,119}_SOURCE$")
    source_url: SecretStr | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode='after')
    def one_source(self):
        if (self.source_env is None) == (self.source_url is None):
            raise ValueError('Передайте один источник: адрес потока или имя переменной')
        if self.source_url is not None:
            config.validate_private_source(self.source_url.get_secret_value())
        return self


class CaseReviewIn(StrictSettings):
    action: Literal["confirm", "reject", "resolve"]
    plate: str | None = Field(default=None, max_length=32)
    note: str = Field(min_length=5, max_length=1000)
    expected_version: int = Field(ge=0, strict=True)


class ZoneSettings(StrictSettings):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["forbidden", "paid"]
    camera_id: str = Field(min_length=1, max_length=64)
    polygon: list[tuple[float, float]] = Field(min_length=3, max_length=100)
    threshold_n_sec: int | None = Field(default=None, strict=True, gt=0, le=86400)

    @model_validator(mode="after")
    def stop_threshold_requires_forbidden_zone(self):
        if self.threshold_n_sec is not None and self.kind != "forbidden":
            raise ValueError("Порог остановки доступен для зон запрета")
        return self

    @field_validator("polygon")
    @classmethod
    def normalized_polygon(cls, points):
        return validate_polygon(points)


class YellowSettings(StrictSettings):
    threshold_n_sec: int | None = Field(default=None, gt=0, le=86400)
    cure_sec: int | None = Field(default=None, gt=0, le=86400)
    motion_px_threshold: float | None = Field(default=None, gt=0)


class ParkingSettings(StrictSettings):
    free_minutes: int | None = Field(default=None, ge=0)
    tariff_per_hour: int | None = Field(default=None, ge=0)
    accelerated_time_factor: float | None = Field(default=None, gt=0)


class SettingsPatch(StrictSettings):
    cameras: list[CameraSettings] | None = None
    zones: list[ZoneSettings] | None = None
    yellow_line: YellowSettings | None = None
    parking: ParkingSettings | None = None
    monitoring: MonitoringSettings | None = None

    @field_validator("cameras", "zones")
    @classmethod
    def unique_ids(cls, entries):
        if entries is not None and len({entry.id for entry in entries}) != len(entries):
            raise ValueError("Идентификаторы должны быть уникальными")
        return entries


class NotificationPlatformsIn(StrictSettings):
    telegram_enabled: StrictBool = False
    gmail_enabled: StrictBool = False
    whatsapp_enabled: StrictBool = False
    whatsapp: WhatsAppSettings = Field(default_factory=WhatsAppSettings)

    @model_validator(mode='after')
    def template_for_enabled_whatsapp(self):
        if self.whatsapp_enabled and not self.whatsapp.template_name:
            raise ValueError('Для WhatsApp укажите имя одобренного шаблона')
        return self


@dataclass(frozen=True)
class ReportFilters:
    from_t: float | None
    to_t: float | None
    camera_id: str
    camera_ids: tuple[str, ...] = ()
    operator_scope: bool = False

    @property
    def has_cameras(self):
        return bool(self.camera_id or self.camera_ids)

    def where(self, time_column: str) -> tuple[str, list]:
        # time_column is selected by server code, never supplied by a client.
        clauses, params = ["1=1"], []
        if self.from_t is not None:
            clauses.append(f"{time_column} >= ?")
            params.append(self.from_t)
        if self.to_t is not None:
            clauses.append(f"{time_column} < ?")
            params.append(self.to_t)
        if self.camera_ids:
            clauses.append("camera_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(self.camera_ids))
        elif self.camera_id:
            clauses.append("camera_id = ?")
            params.append(self.camera_id)
        elif self.operator_scope:
            clauses.append("0=1")
        return " AND ".join(clauses), params


def report_filters(
    from_t: float | None = Query(default=None, ge=0, le=253402300799, allow_inf_nan=False),
    to_t: float | None = Query(default=None, ge=0, le=253402300799, allow_inf_nan=False),
    camera_id: str = Query(default="", max_length=64),
    camera_ids: list[str] | None = Query(default=None, max_length=assistant.MAX_CAMERA_SELECTION),
    operator_scope: bool = False,
) -> ReportFilters:
    """Half-open interval [from_t, to_t), in Unix seconds."""
    if from_t is not None and to_t is not None and from_t >= to_t:
        raise HTTPException(422, "Начало периода должно быть раньше конца")
    if camera_ids and (camera_id or any(not item.strip() or len(item) > 64 for item in camera_ids)):
        raise HTTPException(422, "Передайте один ID или список ID камер")
    if operator_scope:
        available = report_camera_catalog()
        requested = tuple(dict.fromkeys(camera_ids or ([camera_id] if camera_id else available)))
        if any(item not in available for item in requested):
            raise HTTPException(409, "Список доступных камер изменился. Подготовьте отчёт заново.")
        return ReportFilters(from_t, to_t, "", requested, operator_scope=True)
    return ReportFilters(from_t, to_t, camera_id, tuple(dict.fromkeys(camera_ids or ())))


def report_camera_catalog():
    # The existing camera inventory exposes these configured cameras to every
    # authenticated role. Journal-only historical IDs are outside this scope.
    return {camera["id"]: camera.get("address") or camera["id"]
            for camera in config.public_settings().get("cameras", [])}


def report_manifest(filters, rows, kind):
    catalog = report_camera_catalog()
    counts = Counter(row["camera_id"] for row in rows)
    camera_ids = filters.camera_ids or ((filters.camera_id,) if filters.camera_id else tuple(catalog))
    return {"title": reports.title(kind), "from_t": filters.from_t, "to_t": filters.to_t,
            "event_count": len(rows), "camera_count": len(camera_ids),
            "cameras": [{"id": item, "name": catalog.get(item, item), "event_count": counts[item]}
                        for item in camera_ids]}


def public_record(row: dict, table: str) -> dict:
    result = dict(row)
    fields = ({"shot_detect": "detected", "shot_fix": "fixed"} if table == "violations"
              else {"shot_in": "enter", "shot_out": "exit"})
    for field, kind in fields.items():
        result[field] = f"/api/{table}/{row['id']}/evidence/{kind}" if row.get(field) else None
    result["notifications"] = outbox.summaries(table, row["id"])
    if table == "violations":
        result["active_guard"] = bool(db.query("SELECT id FROM episode_guards WHERE violation_id=? AND released_t IS NULL", (row["id"],)))
        result["review"] = cases.review_summary(row["id"], check_integrity=True)
    return result


def get_record(table: str, record_id: int) -> dict:
    rows = db.query(f"SELECT * FROM {table} WHERE id=?", (record_id,))
    if not rows:
        raise HTTPException(404, "Не найдено")
    return rows[0]


def evidence_response(table: str, record_id: int, kind: str) -> Response:
    fields = ({"detected": "shot_detect", "fixed": "shot_fix"} if table == "violations"
              else {"enter": "shot_in", "exit": "shot_out"})
    if kind not in fields:
        raise HTTPException(404, "Неизвестный тип кадра")
    stored_path = get_record(table, record_id).get(fields[kind])
    if not stored_path:
        raise HTTPException(404, "Кадр отсутствует")
    try:
        content = evidence.read_jpeg(stored_path)
    except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning):
        raise HTTPException(404, "Кадр недоступен") from None
    return Response(content, media_type="image/jpeg", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@app.post("/api/login")
def login(data: LoginIn, request: Request):
    try:
        valid = auth.authenticate(data.username, data.password, request.client.host if request.client else "unknown")
    except auth.LoginRateLimited as exc:
        raise HTTPException(429, "Слишком много попыток входа. Повторите позже.",
                            headers={"Retry-After": str(exc.retry_after)}) from None
    if not valid:
        raise HTTPException(401, "Неверный логин или пароль")
    try:
        token = auth.issue_token(data.username, password=data.password)
    except ValueError:
        raise HTTPException(401, 'Неверный логин или пароль') from None
    identity = auth.identity(data.username)
    claims = auth.decode(token)
    if not identity or not claims or claims['role'] != identity['role']:
        raise HTTPException(401, 'Учётная запись изменилась. Войдите снова')
    return {"token": token, "role": identity['role'], "user": identity}


@app.post("/api/logout", status_code=204)
def end_session(authorization: str = Header(default=""), user=Depends(require_user)):
    auth.revoke_session(authorization[7:].strip(), user["exp"])
    return Response(status_code=204)


def plate_search(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


HUMAN_CONFIRMED_SQL = ("EXISTS (SELECT 1 FROM violation_reviews r WHERE r.violation_id=violations.id "
                       "AND r.state IN ('confirmed','resolved'))")


def journal_page(table: Literal['violations', 'parkings'], time_column: str, filters: ReportFilters,
                 q: str, status: str, page_size: int | None, before: int | None, *, confirmed_only=False):
    where, params = filters.where(time_column)
    if q:
        where += " AND plate LIKE ? ESCAPE '\\'"
        params.append(plate_search(q))
    if status:
        where += " AND status=?"
        params.append(status)
    if table == "violations" and confirmed_only:
        where += " AND " + HUMAN_CONFIRMED_SQL
    if before is not None:
        if page_size is None:
            raise HTTPException(422, 'Курсор требует размера страницы')
        where += ' AND id < ?'
        params.append(before)
    rows = db.query(f'SELECT * FROM {table} WHERE {where} ORDER BY id DESC LIMIT ?',
                    [*params, 500 if page_size is None else page_size + 1])
    if page_size is None:
        return [public_record(row, table) for row in rows]
    items = [public_record(row, table) for row in rows[:page_size]]
    return {'items': items, 'next_before': items[-1]['id'] if len(rows) > page_size else None}


@app.get("/api/violations")
def violations(q: str = Query(default="", max_length=100), status: str = "",
               page_size: int | None = Query(default=None, ge=1, le=100),
               before: int | None = Query(default=None, gt=0),
               filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    if status and status not in ("detected", "cured", "fixed", "review", "dismissed"):
        raise HTTPException(422, "Неизвестный статус")
    return journal_page('violations', 'detected_t', filters, q, status, page_size, before)


@app.get("/api/zone-visits")
def zone_visits(q: str = Query(default="", max_length=100), before: int | None = Query(default=None, gt=0),
                limit: int = Query(default=30, ge=1, le=100),
                filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    where, params = filters.where("first_seen_t")
    if q:
        where += " AND plate LIKE ? ESCAPE '\\'"
        params.append(plate_search(q))
    if before is not None:
        where += " AND id < ?"
        params.append(before)
    rows = db.query(f"SELECT visits.*, "
                    "(SELECT status FROM violations WHERE id=visits.violation_id) AS violation_status "
                    f"FROM zone_visits visits WHERE {where} ORDER BY id DESC LIMIT ?", [*params, limit + 1])
    items = rows[:limit]
    for row in items:
        row['duration_sec'] = (max(0, row['departed_t'] - row['first_seen_t'])
                               if row['departed_t'] is not None else None)
        for field, kind in (('shot_in', 'enter'), ('shot_out', 'exit')):
            row[field] = f"/api/zone-visits/{row['id']}/evidence/{kind}" if row[field] else None
    return {'items': items, 'next_before': items[-1]['id'] if len(rows) > limit else None}


@app.get("/api/zone-visits/{visit_id}/evidence/{kind}")
def zone_visit_evidence(visit_id: int, kind: str, user=Depends(require_user)):
    return evidence_response("zone_visits", visit_id, kind)


@app.post("/api/violations/{vid}/dismiss")
def dismiss_violation(vid: int, data: ReviewIn, user=Depends(require_operator)):
    row = get_record("violations", vid)
    if row["status"] != "review":
        raise HTTPException(409, "Отклонять можно только карточки, требующие проверки")
    c = db.conn()
    with c:
        changed = c.execute("UPDATE violations SET status='dismissed' WHERE id=? AND status='review'", (vid,)).rowcount
        if not changed:
            raise HTTPException(409, "Статус карточки изменился. Обновите данные")
        c.execute("DELETE FROM episode_guards WHERE violation_id=?", (vid,))
        c.execute("INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) VALUES(?,?,?,?,?,?)",
                  (user["sub"], "dismiss", "violations", vid, data.note, time.time()))
    return public_record(get_record("violations", vid), "violations")


@app.post("/api/violations/{vid}/release-guard")
def release_guard(vid: int, data: ReviewIn, user=Depends(require_admin)):
    row = get_record("violations", vid)
    if row["status"] not in ("review", "fixed"):
        raise HTTPException(409, "Сначала дождитесь фиксации или перевода карточки на проверку")
    c = db.conn()
    with c:
        changed = c.execute("UPDATE episode_guards SET released_t=?,updated_t=? WHERE violation_id=? AND released_t IS NULL",
                            (time.time(), time.time(), vid)).rowcount
        if not changed:
            raise HTTPException(409, "Защита от повторной карточки уже снята")
        c.execute("INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) VALUES(?,?,?,?,?,?)",
                  (user["sub"], "guard_release", "violations", vid, data.note, time.time()))
    return public_record(row, "violations")


def with_phone_camera_link(record: dict) -> dict:
    if os.environ.get("ULYTAU_PHONE_ENABLED") == "1" and phone_media.CAMERA_ID.fullmatch(record["camera_id"] or ""):
        try:
            if phone_media.settings() is not None and phone_media.camera_available(record["camera_id"]):
                record["phone_camera_available"] = True
        except (OSError, ValueError, TypeError, KeyError, AttributeError, phone_media.MediaError):
            # A camera configuration problem must not hide historical evidence.
            pass
    return record


@app.get("/api/violations/{vid}")
def violation(vid: int, user=Depends(require_user)):
    return with_phone_camera_link(public_record(get_record("violations", vid), "violations"))


@app.get("/api/violations/{vid}/evidence/{kind}")
def violation_evidence(vid: int, kind: str, user=Depends(require_user)):
    return evidence_response("violations", vid, kind)


@app.get("/api/violations/{vid}/card.pdf")
def export_violation_card(vid: int, user=Depends(require_user)):
    return Response(build_violation_card(vid), media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="violation-{vid}.pdf"',
    })


def build_violation_card(vid):
    row = get_record("violations", vid)
    frames = {}
    for kind, field in (("detected", "shot_detect"), ("fixed", "shot_fix")):
        if row.get(field):
            try:
                frames[kind] = evidence.read_jpeg(row[field])
            except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning):
                pass  # The document marks the specific frame as unavailable.
    try:
        confirmed_plate = cases.verified_export_plate(row, frames)
    except cases.CaseConflict as exc:
        raise HTTPException(409, str(exc)) from None
    try:
        return reports.violation_card_pdf(row, frames, confirmed_plate=confirmed_plate)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None


class TelegramCardIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient_id: str = Field(min_length=1, max_length=100)


def telegram_card_actor(user):
    return user.get("uid") or user["sub"]


@app.get("/api/assistant/telegram-card/recipients")
def telegram_card_recipients(user=Depends(require_operator)):
    return {"recipients": telegram_cards.recipients()}


@app.post("/api/assistant/telegram-card/violations/{vid}", status_code=201)
def prepare_telegram_card(vid: int, payload: TelegramCardIn, user=Depends(require_operator)):
    return telegram_cards.prepare(telegram_card_actor(user), vid, payload.recipient_id, build_violation_card(vid))


@app.get("/api/assistant/telegram-card/drafts/{reference}/document.pdf")
def preview_telegram_card(reference: str, user=Depends(require_operator)):
    filename, content = telegram_cards.preview(telegram_card_actor(user), reference)
    return Response(content, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{filename}"'})


@app.get("/api/assistant/telegram-card/drafts/{reference}")
def telegram_card_status(reference: str, user=Depends(require_operator)):
    return telegram_cards.status(telegram_card_actor(user), reference)


@app.delete("/api/assistant/telegram-card/drafts/{reference}", status_code=204)
def discard_telegram_card(reference: str, user=Depends(require_operator)):
    telegram_cards.discard(telegram_card_actor(user), reference)
    return Response(status_code=204)


@app.post("/api/assistant/telegram-card/drafts/{reference}/confirm")
def confirm_telegram_card(reference: str, user=Depends(require_operator)):
    return telegram_cards.confirm(telegram_card_actor(user), user["sub"], reference)


@app.get("/api/parkings")
def parkings(q: str = Query(default="", max_length=100), status: str = "",
             page_size: int | None = Query(default=None, ge=1, le=100),
             before: int | None = Query(default=None, gt=0),
             filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    if status and status not in ("open", "completed", "review"):
        raise HTTPException(422, "Неизвестный статус")
    return journal_page('parkings', 'enter_t', filters, q, status, page_size, before)


@app.get("/api/parkings/{pid}")
def parking(pid: int, user=Depends(require_user)):
    return with_phone_camera_link(public_record(get_record("parkings", pid), "parkings"))


@app.get("/api/parkings/{pid}/evidence/{kind}")
def parking_evidence(pid: int, kind: str, user=Depends(require_user)):
    return evidence_response("parkings", pid, kind)


@app.get("/api/analytics")
def analytics(filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    v_where, v_params = filters.where("detected_t")
    p_where, p_params = filters.where("enter_t")
    counts = db.query(f"SELECT status, COUNT(*) c FROM violations WHERE {v_where} GROUP BY status",
                      v_params)
    status_counts = {row["status"]: row["c"] for row in counts}
    detected = sum(status_counts.values())
    cured = status_counts.get("cured", 0)
    fixed_where = f"{v_where} AND status='fixed'"
    repeats = db.query(
        f"SELECT plate FROM violations WHERE {fixed_where} AND plate_valid=1 AND plate!='' "
        "GROUP BY plate HAVING COUNT(*)>1", v_params)
    by_hour = db.query(f"SELECT hour, COUNT(*) c FROM violations WHERE {fixed_where} GROUP BY hour",
                       v_params)
    by_camera = db.query(
        f"SELECT camera_id, COUNT(*) c FROM violations WHERE {fixed_where} GROUP BY camera_id",
        v_params)
    parking_totals = db.query(
        f"SELECT COUNT(*) c, COALESCE(SUM(amount),0) amount FROM parkings WHERE {p_where} AND status='completed'",
        p_params)[0]
    return {
        "violations_fixed": status_counts.get("fixed", 0),
        "violations_detected": detected,
        "violations_cured": cured,
        "violations_review": status_counts.get("review", 0),
        "cured_pct": round(cured / detected * 100, 1) if detected else 0,
        "repeat_offenders": len(repeats),
        "by_hour": {row["hour"]: row["c"] for row in by_hour},
        "by_camera": {row["camera_id"]: row["c"] for row in by_camera},
        "parking_revenue": parking_totals["amount"],
        "parking_count": parking_totals["c"],
    }


@app.get("/api/reports/camera-incidents.pdf")
def export_camera_incidents(filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    return Response(build_incident_report(filters), media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="camera-incidents.pdf"'})


def build_incident_report(filters, *, include_manifest=False):
    if not filters.has_cameras and filters.from_t is None and filters.to_t is None:
        raise HTTPException(422, "Укажите период или камеру для отчёта о сбоях")
    now = time.time()
    end = min(filters.to_t, now) if filters.to_t is not None else now
    where, params = replace(filters, from_t=None, to_t=end).where("started_t")
    if filters.from_t is not None:
        where += " AND COALESCE(recovered_t,closed_t,?) > ?"
        params.extend((now, filters.from_t))
    rows = db.query(f"SELECT id,camera_id,address,started_t,recovered_t,closed_t,reason FROM camera_incidents "
                    f"WHERE {where} ORDER BY started_t DESC,id DESC LIMIT ?", [*params, reports.MAX_ROWS + 1])
    if len(rows) > reports.MAX_ROWS:
        raise HTTPException(413, "Слишком много сбоев. Уменьшите период или выберите камеру.")
    intervals = {}
    for row in rows:
        row["reason_text"] = monitoring.reason_text(row["reason"])
        row["incident_status"] = ("Восстановлена" if row["recovered_t"] is not None else
                                  "Закрыт без подтверждения восстановления" if row["closed_t"] is not None else
                                  "Сбой продолжается")
        start = max(row["started_t"], filters.from_t) if filters.from_t is not None else row["started_t"]
        stop = next((row[key] for key in ("recovered_t", "closed_t") if row[key] is not None), now)
        stop = min(stop, end)
        row["downtime_sec"] = round(max(0, stop - start), 2)
        if stop > start:
            intervals.setdefault(row["camera_id"], []).append((start, stop))
    downtime = sum(reports.interval_union_seconds(values) for values in intervals.values())
    try:
        return render_report_pdf("camera_incidents", rows, {**vars(filters), "downtime_sec": round(downtime, 2)},
                                 filters, include_manifest)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None


@app.get("/api/reports/{table}.{format}")
def export_report(table: Literal["violations", "parkings"], format: Literal["xlsx", "pdf"],
                  q: str = Query(default="", max_length=100), status: str = "",
                  confirmed_only: bool = False,
                  filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    data = build_journal_report(table, format, filters, q=q, status=status, confirmed_only=confirmed_only)
    media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if format == "xlsx" else "application/pdf"
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{table}.{format}"'})


def build_journal_report(table, format, filters, *, q="", status="", confirmed_only=False, include_manifest=False):
    where, params = filters.where("detected_t" if table == "violations" else "enter_t")
    if q:
        where += " AND plate LIKE ? ESCAPE '\\'"
        params.append(plate_search(q))
    if status:
        permitted = {"detected", "fixed", "cured", "review", "dismissed"} if table == "violations" else {"open", "completed", "review"}
        if status not in permitted:
            raise HTTPException(422, "Неизвестный статус")
        where += " AND status=?"
        params.append(status)
    if confirmed_only:
        if table != "violations":
            raise HTTPException(422, "Фильтр проверки доступен только для нарушений")
        where += " AND " + HUMAN_CONFIRMED_SQL
    rows = db.query(f"SELECT * FROM {table} WHERE {where} ORDER BY id DESC LIMIT ?", [*params, reports.MAX_ROWS + 1])
    if len(rows) > reports.MAX_ROWS:
        raise HTTPException(413, "Отчёт содержит более 10000 записей. Уменьшите период или выберите камеру")
    meta = {"from_t": filters.from_t, "to_t": filters.to_t, "camera_id": filters.camera_id,
            "camera_ids": filters.camera_ids, "q": q, "status": status,
            "confirmed_only": confirmed_only}
    try:
        if format == "xlsx":
            return reports.xlsx(table, rows, meta)
        return render_report_pdf(table, rows, meta, filters, include_manifest)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None


def render_report_pdf(table, rows, metadata, filters, include_manifest):
    manifest = report_manifest(filters, rows, table) if filters.operator_scope else None
    document = reports.pdf(table, rows, {**metadata, "manifest": manifest})
    return (document, manifest) if include_manifest else document


class TelegramReportIn(TelegramCardIn):
    kind: Literal["incidents", "violations"]
    from_t: float | None = Field(default=None, ge=0, le=253402300799, allow_inf_nan=False)
    to_t: float | None = Field(default=None, ge=0, le=253402300799, allow_inf_nan=False)
    camera_id: str = Field(default="", max_length=64)
    camera_ids: list[str] = Field(default_factory=list, max_length=assistant.MAX_CAMERA_SELECTION)
    status: Literal["", "fixed", "detected", "review", "cured", "dismissed"] = ""
    confirmed_only: StrictBool = False
    operator_scope: StrictBool = True


@app.post("/api/assistant/telegram-card/reports", status_code=201)
def prepare_telegram_report(payload: TelegramReportIn, user=Depends(require_operator)):
    filters = report_filters(payload.from_t, payload.to_t, payload.camera_id, payload.camera_ids, operator_scope=True)
    if not filters.has_cameras and filters.from_t is None and filters.to_t is None:
        raise HTTPException(422, "Укажите период или камеру для отчёта")
    if payload.kind == "incidents":
        if payload.status or payload.confirmed_only:
            raise HTTPException(422, "Фильтры нарушения недоступны в отчёте по сбоям")
        document, manifest = build_incident_report(filters, include_manifest=True)
    else:
        document, manifest = build_journal_report("violations", "pdf", filters, status=payload.status,
                                                  confirmed_only=payload.confirmed_only, include_manifest=True)
    return telegram_cards.prepare(telegram_card_actor(user), 0, payload.recipient_id, document,
                                  report_kind=payload.kind, manifest=manifest)


@app.get("/api/assistant")
def assistant_status(user=Depends(require_user)):
    cloud = assistant.provider_config() is not None
    try:
        if assistant.local_model_config():
            return {"model_available": True, "local_model": True, "cloud_opt_in_available": cloud}
    except assistant.ProviderUnavailable:
        pass
    return {"model_available": cloud}


@app.get("/api/operator-overview")
def operator_overview(user=Depends(require_user)):
    items = build_camera_inventory(limit=None)["items"]
    now = time.time()
    connected = offline = disabled = analyzing = 0
    for camera in items:
        phone = camera.get("phone_status") or {}
        healthy = camera["health"]["state"]
        video_online = phone.get("video_online", healthy == "healthy")
        connected += bool(video_online)
        offline += not video_online and healthy == "offline"
        disabled += healthy == "disabled"
        last_analysis = camera["worker"].get("last_analyzed_at")
        analysis_is_fresh = last_analysis is not None and 0 <= now - last_analysis <= 3 * runtime.WORKER_STATUS_INTERVAL_SEC
        analyzing += (phone.get("analysis_state") == "active" if camera.get("phone") else
                      video_online and camera["worker"]["state"] == "running" and analysis_is_fresh)
    events = db.query("SELECT COALESCE(SUM(r.state='confirmed'),0) confirmed,"
                      "COALESCE(SUM(v.status IN ('fixed','review') AND r.violation_id IS NULL),0) pending "
                      "FROM violations v LEFT JOIN violation_reviews r ON r.violation_id=v.id")[0]
    latest = db.query("SELECT id,camera_id,status,detected_t,fixed_t FROM violations "
                      "ORDER BY detected_t DESC,id DESC LIMIT 5")
    return {"cameras": len(items), "online": connected, "offline": offline, "disabled": disabled,
            "analyzing": analyzing, **events, "latest": latest}


@app.post("/api/assistant")
def assistant_ask(payload: assistant.Ask, user=Depends(require_user)):
    actor = telegram_card_actor(user)
    try:
        with assistant.dialogue_turn(actor, payload.dialogue) as (dialogue, context):
            return assistant_answer(payload, user, actor, dialogue, context)
    except assistant.DialogueBusy:
        raise HTTPException(409, "Предыдущий запрос этого диалога ещё выполняется.") from None


def assistant_answer(payload, user, actor, dialogue, context):
    started = time.monotonic()
    plans = assistant.local_steps(payload.question)
    mode = "local"
    notice = None
    sensitive = any(
        plan.action in {"share_report", "share_card", "stop_sharing"} or plan.section in {"delete_camera", "camera_settings"}
        for plan in plans
    ) or bool(re.search(r"секрет|парол|токен|api key|private key", payload.question, re.I))
    try:
        if payload.use_model and assistant.provider_config() and not sensitive:
            try:
                plans = assistant.provider_plan(payload.question, actor, context, user["role"])
                mode = "openai"
            except (assistant.ProviderUnavailable, assistant.ProviderLimit):
                if not plans:
                    raise
                notice = "Расширенный режим временно недоступен. Использована встроенная команда."
        elif not plans and not sensitive and assistant.local_model_config():
            plans = assistant.local_model_plan(payload.question, context, user["role"])
            mode = "local_model"
    except assistant.ProviderUnavailable:
        raise HTTPException(503, "Помощник временно недоступен. Быстрые команды доступны.") from None
    except assistant.ProviderLimit:
        raise HTTPException(429, "Лимит запросов исчерпан. Быстрые команды доступны.") from None
    if not plans:
        return {"dialogue": dialogue, "mode": mode,
                "feedback_receipt": assistant_quality.offer(actor, mode, [], "clarification", time.monotonic() - started,
                                                            instructions_version=assistant.INSTRUCTIONS_VERSION),
                "message": "Уточните, что нужно найти. Например, можно спросить о состоянии камер, событиях или отчёте за период."}
    results = []
    outcome = "routed"
    for plan in plans:
        try:
            step = assistant_execute(plan, user, context)
        except HTTPException as problem:
            if len(plans) == 1 or problem.status_code not in (403, 404, 422):
                raise
            step = {"message": problem.detail}
            outcome = f"partial_{problem.status_code}"
        results.append(step)
        context = assistant.remember(actor, dialogue, context, step, searched=plan.action == "violations" or plan.section == "vehicle_search")
    receipt = assistant_quality.offer(actor, mode, [plan.action for plan in plans], outcome, time.monotonic() - started,
                                      model_id=assistant.model_label(mode, payload.question),
                                      instructions_version=assistant.INSTRUCTIONS_VERSION)
    return {"dialogue": dialogue, "mode": mode, "feedback_receipt": receipt,
            **({"notice": notice} if notice else {}),
            **(results[0] if len(results) == 1 else {"steps": results})}


@app.post("/api/assistant/feedback", status_code=204)
def rate_assistant_response(payload: assistant_quality.Feedback, user=Depends(require_user)):
    if not assistant_quality.submit(telegram_card_actor(user), payload):
        raise HTTPException(404, "Ответ для оценки недоступен")
    return Response(status_code=204)


@app.get("/api/admin/assistant-quality")
def assistant_quality_summary(user=Depends(require_admin)):
    return {"instructions_version": assistant.INSTRUCTIONS_VERSION,
            "items": db.query("SELECT mode, actions, outcome, rating, model_id, instructions_version, COUNT(*) AS count, "
                              "ROUND(AVG(latency_ms),1) AS mean_latency_ms FROM assistant_feedback "
                              "WHERE created_t >= ? GROUP BY mode,actions,outcome,rating,model_id,instructions_version ORDER BY count DESC",
                              (time.time() - assistant_quality.RETENTION_SECONDS,))}


@app.delete("/api/assistant/dialogue/{key}", status_code=204)
def reset_assistant_dialogue(key: str, user=Depends(require_user)):
    assistant.forget(telegram_card_actor(user), key)
    return Response(status_code=204)


def assistant_execute(plan, user, context):
    if plan.action == "help":
        return {"message": "Уточните цель запроса. Помощник читает данные и готовит документы. Отправка карточки доступна после отдельного подтверждения."}
    if plan.action == "stop_sharing":
        return {"message": "Эта команда не ставит документы в очередь. Открытый черновик можно закрыть кнопкой «Отмена»."}
    if plan.reference == "reperiod_search":
        previous = context.search
        if plan.action != "violations" or not previous or previous.get("kind") == "plate_search":
            return {"message": "Сначала найдите нарушения, у которых хотите изменить период."}
        camera_id = previous.get("camera_id")
        camera_ids = previous.get("camera_ids") or []
        plan = plan.model_copy(update={"reference": None, "camera_query": camera_id or None,
                                      "camera_queries": camera_ids, "all_cameras": not (camera_id or camera_ids),
                                      "event_status": previous["status"], "confirmed_only": previous["confirmed_only"]})
    if plan.action in ("share_report", "share_card"):
        require_operator(user)
    share_card = plan.action == "share_card"
    if share_card:
        plan = plan.model_copy(update={"action": "card", "reference": "event"})
    indexed_share = plan.action == "share_report" and plan.reference == "document" and plan.ordinal is not None
    if plan.action == "inspect_report" or indexed_share:
        scope = context.report
        if plan.ordinal is not None:
            scope = context.reports[plan.ordinal - 1] if plan.ordinal <= len(context.reports) else None
        if not scope:
            return {"message": "В этом диалоге такого отчёта пока нет."}
        if plan.action == "share_report":
            if scope["kind"] == "parkings":
                return {"message": "Отчёт по парковкам доступен для скачивания из системы."}
            return {"message": "Откройте предпросмотр этого отчёта и выберите получателя.", "pdf": scope, "share_only": True}
        filters = report_filters(scope["from_t"], scope["to_t"], scope["camera_id"], scope.get("camera_ids"),
                                 operator_scope=True)
        if scope["kind"] == "incidents":
            _, manifest = build_incident_report(filters, include_manifest=True)
        else:
            _, manifest = build_journal_report(scope["kind"], "pdf", filters, status=scope["status"],
                                               confirmed_only=scope["confirmed_only"], include_manifest=True)
        return {"message": "Состав отчёта по текущим данным.", "pdf": scope, "report_manifest": manifest}
    if plan.reference == "rescope_report":
        previous = context.report or context.search
        if not previous or plan.action != "report" or previous.get("kind") == "plate_search":
            return {"message": "Сначала укажите период и тип отчёта."}
        camera = ""
        if not plan.all_cameras:
            for candidate in (previous, *reversed(context.reports)):
                ids = candidate.get("camera_ids") or ([candidate["camera_id"]] if candidate["camera_id"]
                                                       else tuple(report_camera_catalog()))
                if plan.ordinal and plan.ordinal <= len(ids):
                    camera = ids[plan.ordinal - 1]
                    break
            if not camera:
                return {"message": "Уточните камеру из предыдущего отчёта."}
            report_filters(previous["from_t"], previous["to_t"], camera, operator_scope=True, camera_ids=None)
        scope = {**previous, "camera_id": camera, "camera_ids": [], "operator_scope": True}
        return {"message": "Период сохранён. Камеры в новом отчёте обновлены.", "pdf": scope,
                "report_scope": scope, **({"all_cameras": True} if plan.all_cameras else {"camera_id": camera})}
    if plan.reference in ("report", "search", "document"):
        if plan.action not in ("report", "share_report"):
            return {"message": "Уточните действие с отчётом."}
        if plan.reference == "document":
            if plan.action != "share_report":
                return {"message": "Уточните действие с документом."}
            if context.document is None:
                return {"message": "Сначала подготовьте документ, который хотите отправить."}
            if context.document.get("kind") == "parkings":
                return {"message": "Отчёт по парковкам доступен для скачивания из системы."}
            return {"message": "Проверьте последний подготовленный PDF и выберите получателя.",
                    "pdf": context.document, "share_only": True}
        scope = context.search if plan.reference == "search" else context.report or context.search
        if scope and scope.get("kind") == "plate_search":
            return {"message": "Можно скачать PDF отдельного события из результатов поиска по номеру."}
        if scope and scope["kind"] == "parkings" and plan.action == "share_report":
            return {"message": "Отчёт по парковкам доступен для скачивания из системы."}
        if not scope or (not scope["camera_id"] and not scope.get("camera_ids") and scope["from_t"] is None):
            return {"message": "Сначала укажите, за какой период или по какой камере нужен отчёт."}
        message = ("Откройте подготовку отправки, чтобы выбрать контакт и посмотреть PDF."
                   if plan.action == "share_report" else "Отчёт использует фильтры предыдущего поиска.")
        return {"message": message, "pdf": scope, "report_scope": scope, "share_only": plan.action == "share_report"}
    if plan.reference == "event":
        if context.event is None or plan.action != "card":
            return {"message": "Уточните номер карточки события."}
        plan = plan.model_copy(update={"event_id": context.event})
    if plan.reference == "camera" and not (plan.camera_query or plan.camera_queries or plan.all_cameras):
        camera = context.camera_at(plan.ordinal)
        if camera is None:
            return {"message": "Уточните, о какой камере речь. Можно указать ID или адрес."}
        plan = plan.model_copy(update={"camera_query": camera})
    result = {"all_cameras": True} if plan.all_cameras else {}
    if plan.action == "navigate":
        if plan.section == "delete_camera" and plan.all_cameras:
            if user.get("role") != "admin":
                raise HTTPException(403, "Удалять камеры может только администратор.")
            if plan.camera_state not in ("offline", "disabled") or plan.camera_query or plan.camera_queries:
                return {"message": "Укажите, какие камеры нужно проверить перед удалением."}
            rows = inactive_camera_candidates(disabled_only=plan.camera_state == "disabled")
            return {"message": (f"Камер для проверки: {len(rows)}. Выберите камеру и подтвердите удаление."
                                if rows else "Камер для удаления по этим условиям нет."),
                    "choice_section": "delete_camera", "inactive_only": plan.camera_state,
                    "cameras": [assistant_camera(row) for row in rows]}
        if plan.section in ("timing", "add_camera", "zones", "delete_camera", "camera_settings"):
            require_admin(user)
        if plan.section == "phone_pairing":
            require_operator(user)
        if not plan.section:
            raise HTTPException(422, "Укажите раздел")
        if plan.section in ("streams", "phone_pairing"):
            try:
                if phone_media.settings() is None:
                    return {"message": "Телефонные камеры на этом стенде выключены."}
            except phone_media.MediaError as error:
                raise HTTPException(error.status, str(error)) from None
        if plan.section == "vehicle_search" and plan.plate_query:
            page = journal_page("violations", "detected_t", report_filters(None, None, "", None, operator_scope=True),
                                plan.plate_query, "", 8, None)
            return {"message": "Открываю журнал с поиском по номеру.", "section": "vehicle_search", "auto_open": True,
                    "plate_query": plan.plate_query, "search_scope": {"kind": "plate_search"},
                    "events": [assistant_event(row) for row in page["items"]], "more": page["next_before"] is not None}
        if plan.section == "streams" and not (plan.camera_query or plan.camera_queries):
            publishing = phone_media.publishing_camera_ids()
            choices = [item["id"] for item in phone_media.inventory(user) if item["can_view"] and item["id"] in publishing]
            if not choices:
                return {"message": "Сейчас нет доступных телефонных трансляций."}
            if plan.all_cameras:
                return {"message": f"Открываю сетку доступных потоков: {len(choices)}.", "section": "streams",
                        "stream_ids": choices, "camera_ids": choices, "auto_open": True}
            if len(choices) == 1:
                plan = plan.model_copy(update={"camera_query": choices[0]})
            else:
                rows = build_camera_inventory(limit=None, camera_ids=choices)["items"]
                return {"message": "Выберите трансляцию.", "choice_section": "streams",
                        "cameras": [assistant_camera(row) for row in rows]}
        if plan.section in ("zones", "delete_camera", "camera_settings") and not (plan.camera_query or plan.camera_queries):
            choices = context.cameras or tuple(report_camera_catalog())
            if plan.ordinal:
                selected = choices[plan.ordinal - 1] if plan.ordinal <= len(choices) else None
                if not selected:
                    return {"message": "В списке нет этой позиции. Укажите ID камеры."}
                plan = plan.model_copy(update={"camera_query": selected})
            elif len(choices) == 1:
                plan = plan.model_copy(update={"camera_query": choices[0]})
            else:
                rows = build_camera_inventory(limit=8)["items"]
                return {"message": "Выберите камеру.", "choice_section": plan.section,
                        "cameras": [assistant_camera(row) for row in rows]}
        if plan.section not in ("map", "streams", "zones", "delete_camera", "camera_settings") or not (plan.camera_query or plan.camera_queries):
            messages = {"phone_pairing": "Открываю форму выдачи QR. Введите название камеры.",
                        "vehicle_search": "Открываю поиск по номеру в журнале нарушений.",
                        "timing": "Открываю настройки времени стоянки.", "add_camera": "Открываю форму добавления камеры."}
            return {"message": messages.get(plan.section, "Открываю выбранный раздел."), "section": plan.section,
                    "auto_open": True, **({"all_cameras": True} if plan.all_cameras else {})}

    camera_id = ""
    camera_ids = []
    queries = plan.camera_queries or ([plan.camera_query] if plan.camera_query else [])
    if plan.camera_ordinals:
        if queries or plan.all_cameras:
            return {"message": "Укажите камеры одним способом: по порядку или по ID."}
        camera_order = context.cameras or tuple(report_camera_catalog())
        if any(position < 1 or position > len(camera_order) for position in plan.camera_ordinals):
            return {"message": "В списке нет одной из указанных позиций. Уточните ID камер."}
        queries = [camera_order[position - 1] for position in plan.camera_ordinals]
    if (plan.all_cameras and queries) or (plan.camera_query and plan.camera_queries):
        return {"message": "Уточните выбор: все камеры или конкретный список."}
    if queries:
        cameras = config.public_settings().get("cameras", [])
        matched = {}
        for query in queries:
            matches = assistant_camera_matches(cameras, query)
            if not matches:
                return {"message": f"Камера «{query[:64]}» не найдена. Проверьте ID или адрес."}
            if len(matches) > 1 and (len(queries) > 1 or plan.action != "cameras"):
                return {"message": f"По запросу «{query[:64]}» найдено несколько камер. Укажите точный ID."}
            matched.update((camera["id"], camera) for camera in matches)
        if len(matched) == 1:
            camera_id = next(iter(matched))
            result["camera_id"] = camera_id
        elif len(queries) > 1:
            camera_ids = list(matched)
            result["camera_ids"] = camera_ids
    if plan.action == "navigate":
        if plan.section == "streams":
            if camera_id and camera_id not in phone_media.phone_cameras():
                return {**result, "message": "Для этой камеры доступен просмотр кадра в списке камер.", "section": "cameras"}
            publishing = phone_media.publishing_camera_ids()
            visible = {item["id"] for item in phone_media.inventory(user) if item["can_view"]}
            available = [identifier for identifier in matched if identifier in visible and identifier in publishing]
            if not available:
                return {"message": "У выбранных камер сейчас нет доступной трансляции."}
            if len(available) > 1:
                return {"message": f"Открываю доступные трансляции: {len(available)}.", "section": "streams",
                        "stream_ids": available, "camera_ids": available, "auto_open": True}
            return {"message": "Открываю трансляцию камеры.", "section": "streams",
                    "camera_id": available[0], "auto_open": True}
        if plan.section in ("zones", "delete_camera", "camera_settings"):
            if not camera_id:
                return {"message": "Укажите одну камеру, чтобы открыть её действия."}
            messages = {"zones": "Открываю редактор линий и зон.",
                        "camera_settings": "Открываю настройки камеры. Изменения применятся после сохранения.",
                        "delete_camera": "Открываю настройки выбранной камеры. Для удаления потребуется отдельное подтверждение."}
            return {**result, "message": messages[plan.section], "section": plan.section, "auto_open": True}
        if camera_ids:
            rows = build_camera_inventory(limit=None, camera_ids=camera_ids)["items"]
            choices = [assistant_camera(row) for row in rows]
            message = ("Выберите камеру, которую хотите открыть на карте." if any(item["on_map"] for item in choices)
                       else "У выбранных камер нет координат на карте.")
            return {**result, "message": message, "cameras": choices}
        camera = matched[camera_id]
        if not camera_id or camera.get("latitude") is None or camera.get("longitude") is None:
            return {**result, "message": "Для этой камеры нет координат на карте.", "section": "cameras"}
        return {**result, "message": f"Открываю камеру {camera_id} на карте.", "section": "map", "auto_open": True}
    if plan.action == "fleet":
        items = build_camera_inventory(limit=None, camera_ids=camera_ids or ([camera_id] if camera_id else ()))["items"]
        if plan.phones_only:
            items = [row for row in items if row.get("phone")]
        if plan.camera_detail == "outage_rank":
            start, end = assistant.period_bounds("week" if plan.period == "all" else plan.period)
            counts = db.query("SELECT camera_id,COUNT(*) AS outages FROM camera_incidents "
                              "WHERE detected_t>=? AND detected_t<? AND reason!='disabled' GROUP BY camera_id "
                              "ORDER BY outages DESC,camera_id", (start, end))
            cameras = {row["id"]: row for row in items}
            ranked = [{**assistant_camera(cameras[row["camera_id"]]), "outages": row["outages"]}
                      for row in counts if row["camera_id"] in cameras]
            interval = f"{datetime.fromtimestamp(start, assistant.LOCAL_ZONE):%d.%m.%Y} — {datetime.fromtimestamp(end - 1, assistant.LOCAL_ZONE):%d.%m.%Y}"
            return {"message": f"Сбои по зарегистрированным инцидентам за {interval}." if ranked else
                               f"За {interval} подтверждённых сбоев в выбранных камерах нет.",
                    "cameras": ranked[:8], "more": len(ranked) > 8}
        visible = [assistant_camera(row) for row in items]
        online = sum(row["state"] == "healthy" for row in visible)
        offline = sum(row["state"] == "offline" for row in visible)
        disabled = sum(row["state"] == "disabled" for row in visible)
        unknown = len(visible) - online - offline - disabled
        attention = [row for row in visible if row["state"] in ("offline", "disabled")]
        choices = attention if plan.camera_state == "offline" or (attention and not plan.all_cameras) else visible
        message = (f"Работают {online} из {len(visible)}. Сбой связи: {offline}. Отключены в настройках: {disabled}."
                   if visible else "По этому запросу камер нет.")
        if unknown:
            message += f" Для {unknown} состояние уточняется или мониторинг выключен."
        return {**result, "message": message, "section": "cameras", "cameras": choices[:8],
                "all_cameras": plan.all_cameras, "more": len(choices) > 8}
    if plan.action == "cameras":
        inventory = build_camera_inventory(limit=len(camera_ids) or 8, state=plan.camera_state,
                                           q="" if camera_ids else camera_id or plan.camera_query or "",
                                           camera_ids=camera_ids)
        items = [assistant_camera(row)
                 for row in inventory["items"] if not camera_id or row["id"] == camera_id]
        message = "Камеры по запросу." if items else "Камер по запросу нет."
        if plan.camera_detail == "last_online" and len(items) == 1:
            last_online = items[0]["last_online_t"]
            if last_online is None:
                message = f"Для камеры {camera_id or items[0]['id']} нет подтверждённого времени последней связи."
            else:
                moment = datetime.fromtimestamp(last_online, assistant.LOCAL_ZONE).strftime("%d.%m.%Y в %H:%M:%S")
                message = f"Камера {camera_id or items[0]['id']} последний раз была в сети {moment} (UTC+5)."
        return {**result, "message": message,
                "section": "cameras", "cameras": items,
                "show_last_online": plan.camera_detail == "last_online" and len(items) > 1,
                "more": not camera_id and inventory["total"] > len(items)}

    start, end = assistant.period_bounds(plan.period)
    scoped = plan.action in ("violations", "report", "incident_report", "parking_report", "share_report")
    filters = report_filters(start, end, camera_id, camera_ids, operator_scope=scoped)
    camera_scope = {"camera_id": camera_id, "operator_scope": scoped,
                    **({"camera_ids": camera_ids} if camera_ids else {})}
    if plan.action == "card":
        vid = plan.event_id
        if vid is None:
            rows = db.query("SELECT id FROM violations WHERE status='fixed' ORDER BY fixed_t DESC,id DESC LIMIT 1")
            if not rows:
                return {**result, "message": "Зафиксированных событий пока нет."}
            vid = rows[0]["id"]
        row = get_record("violations", vid)
        message = f"Карточка события №{vid}. {reports.STATUS_NAMES.get(row['status'], 'Статус неизвестен')}."
        entered, departed, fixed = row.get("first_in_zone_t"), row.get("departed_t"), row.get("fixed_t")
        if entered is not None and departed is not None and departed >= entered:
            message += f" Наблюдаемое время в зоне — {int(departed - entered)} с."
        elif entered is not None and fixed is not None and fixed >= entered:
            message += f" От первого наблюдения до фиксации — {int(fixed - entered)} с. Время выезда отсутствует."
        elif plan.reference == "event":
            message += " Для расчёта длительности в карточке недостаточно наблюдений."
        return {**result, "message": message,
                "events": [assistant_event(row)], "pdf": {"event_id": vid}, **({"share_only": True} if share_card else {})}
    if plan.action in ("report", "incident_report", "parking_report", "share_report"):
        if start is None and not filters.has_cameras:
            raise HTTPException(422, "Укажите период или камеру для отчёта")
        incidents = plan.action == "incident_report"
        parking = plan.action == "parking_report"
        scope = {"kind": "incidents" if incidents else "parkings" if parking else "violations", "period": plan.period,
                 "from_t": start, "to_t": end, **camera_scope, "status": "" if incidents or parking else plan.event_status,
                 "confirmed_only": not (incidents or parking) and plan.confirmed_only}
        message = ("Проверьте период. Затем выберите сохранённого получателя и откройте PDF для подтверждения отправки."
                   if plan.action == "share_report" else "PDF будет сформирован по выбранным фильтрам при скачивании.")
        return {**result, "message": message,
                "pdf": scope, "report_scope": scope}

    page = journal_page("violations", "detected_t", filters, "", plan.event_status, 8, None,
                        confirmed_only=plan.confirmed_only)
    where, params = filters.where("detected_t")
    if plan.event_status:
        where += " AND status=?"
        params.append(plan.event_status)
    if plan.confirmed_only:
        where += " AND " + HUMAN_CONFIRMED_SQL
    total = db.query(f"SELECT COUNT(*) AS count FROM violations WHERE {where}", params)[0]["count"]
    return {**result, "message": f"Событий по этим условиям: {total}.",
            "search_scope": {"kind": "violations", "period": plan.period, "from_t": start, "to_t": end,
                             **camera_scope, "status": plan.event_status, "confirmed_only": plan.confirmed_only},
            "events": [assistant_event(row) for row in page["items"]], "more": page["next_before"] is not None}


def assistant_event(row):
    return {key: row.get(key) for key in ("id", "camera_id", "status", "detected_t", "fixed_t", "plate", "plate_valid")}


def assistant_camera_matches(cameras, query):
    query = query.strip().casefold()
    if not query or len(query) > 64:
        return []
    exact = [camera for camera in cameras if camera["id"].casefold() == query]
    if exact:
        return exact
    number = re.fullmatch(r"(?:cam-)?([0-9]+)", query)
    if number:
        normalized = number[1].lstrip("0")
        return [camera for camera in cameras if camera["id"].lower().startswith("cam-")
                and camera["id"][4:].lstrip("0") == normalized]
    if query.startswith(("cam-", "phone-")):
        return []
    return [camera for camera in cameras if query in (camera["id"] + " " + camera.get("address", "")).casefold()]


def assistant_camera(row):
    health = row["health"]
    phone = row.get("phone_status") or {}
    worker = row["worker"]
    online = phone.get("video_online")
    state = "healthy" if online else health["state"]
    if online is False and state == "healthy":
        state = "unknown"
    return {"id": row["id"], "address": row["address"], "state": state,
            "reason": health["reason_text"] if state != "healthy" else "",
            "last_frame_t": worker.get("last_frame_received_at"),
            "last_online_t": health.get("last_healthy_t"),
            "outage_t": health["unhealthy_since"] if state == "offline" else None,
            "analysis": phone.get("analysis_state"), "last_analysis_t": worker.get("last_analyzed_at"),
            "on_map": row.get("latitude") is not None and row.get("longitude") is not None}


def inactive_camera_candidates(camera_ids=(), *, disabled_only=False):
    publishing = phone_media.publishing_camera_ids()
    states = {"disabled"} if disabled_only else {"disabled", "offline"}
    cutoff = time.time() - 15
    return [row for row in build_camera_inventory(limit=None, camera_ids=camera_ids)["items"]
            if row["health"]["state"] in states and row["id"] not in publishing
            and not (row.get("phone_status") or {}).get("video_online")
            and (row["worker"].get("last_frame_received_at") or 0) < cutoff]


@app.get("/api/system")
def system_status(user=Depends(require_user)):
    config.load(force=True)
    counts = db.query("SELECT status,COUNT(*) count FROM notification_jobs GROUP BY status")
    alerts = db.query("SELECT v.id,v.plate,v.plate_valid,v.camera_id,v.address,v.zone,v.fixed_t,r.acknowledged_t "
                      "FROM violations AS v LEFT JOIN violation_alert_reads AS r ON v.id=r.violation_id AND r.account_id=? "
                      "WHERE v.status='fixed' AND v.fixed_t IS NOT NULL ORDER BY v.fixed_t DESC,v.id DESC LIMIT 10",
                      [account_reader_id(user)])
    return {"api": "ok", "workers": runtime.read_statuses(),
            "services": monitoring.service_statuses(),
            "violation_alerts": alerts,
            "violation_alert_unread": sum(row['acknowledged_t'] is None for row in alerts),
            "notifications": {row["status"]: row["count"] for row in counts},
            "notification_channels": {key: bool(config.get("notifications", {}).get(key + "_enabled"))
                                      for key in ("telegram", "email", "gmail", "whatsapp")}}


@app.exception_handler(cases.CaseNotFound)
@app.exception_handler(cases.CaseConflict)
@app.exception_handler(cases.CaseValidationError)
async def case_error(request: Request, exc):
    status = 404 if isinstance(exc, cases.CaseNotFound) else 409 if isinstance(exc, cases.CaseConflict) else 422
    return JSONResponse({"detail": str(exc)}, status_code=status)


@app.get("/api/cases")
def all_camera_cases(q: str = Query(default="", max_length=100),
                     limit: int = Query(default=20, ge=1, le=100),
                     after: str | None = Query(default=None, max_length=16),
                     scope: Literal["current", "history"] = "current",
                     filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    return cases.list_cards(q=q, camera_id=filters.camera_id, from_t=filters.from_t, to_t=filters.to_t,
                            limit=limit, after=after, scope=scope)


@app.get("/api/cases/{plate_key}")
def case_detail(plate_key: str, q: str = Query(default="", max_length=100),
                limit: int = Query(default=50, ge=1, le=100),
                offset: int = Query(default=0, ge=0, le=10_000_000),
                scope: Literal["current", "history"] = "current",
                filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    return cases.card_detail(plate_key, q=q, camera_id=filters.camera_id,
                             from_t=filters.from_t, to_t=filters.to_t, limit=limit, offset=offset, scope=scope)


@app.get("/api/violation-reviews")
def review_queue(state: Literal["pending", "confirmed", "rejected", "resolved", "all"] = "pending",
                 camera_id: str = Query(default="", max_length=64), q: str = Query(default="", max_length=100),
                 limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0, le=10_000_000),
                 user=Depends(require_user)):
    return cases.list_review_queue(state=state, camera_id=camera_id, q=q, limit=limit, offset=offset)


@app.post("/api/violations/{vid}/review")
def review_case(vid: int, data: CaseReviewIn, user=Depends(require_inspector)):
    return cases.review(vid, actor=user["sub"], **data.model_dump())


@app.get("/api/violations/{vid}/review-history")
def case_review_history(vid: int, limit: int = Query(default=50, ge=1, le=100),
                         offset: int = Query(default=0, ge=0, le=10_000_000), user=Depends(require_user)):
    return cases.review_history(vid, limit=limit, offset=offset)


@app.get("/api/cameras")
def camera_inventory(limit: int = Query(default=50, ge=1, le=200),
                     offset: int = Query(default=0, ge=0, le=10_000_000),
                     state: Literal["all", "healthy", "offline", "suspect", "starting", "recovering", "maintenance", "disabled", "unmonitored", "unknown"] = "all",
                     q: str = Query(default="", max_length=100), user=Depends(require_user)):
    return build_camera_inventory(limit=limit, offset=offset, state=state, q=q)


def build_camera_inventory(*, limit: int | None, offset: int = 0,
                           state: str = 'all', q: str = '', camera_ids=()) -> dict:
    _, raw = config.load_snapshot()
    now = time.time()
    policy = monitoring.settings(raw)
    kinds = monitoring.configured_source_kinds(raw)
    services = monitoring.service_statuses(now=now)
    monitor = services["monitor"]
    phone_ids = {camera["id"] for camera in raw.get("cameras", []) if camera.get("phone") is True}
    cameras = sorted([dict(camera, configured_source_kind=kinds[camera["id"]],
                           **({"phone": True} if camera["id"] in phone_ids else {}))
                      for camera in config.public_settings(raw=raw).get("cameras", [])
                      if (not camera_ids or camera["id"] in camera_ids)
                      and (not q or q.casefold() in (camera["id"] + " " + camera.get("address", "")).casefold())],
                     key=lambda camera: camera["id"])
    total = len(cameras)
    if state == "all" and limit is not None:
        # Ordinary polling reads only this page's runtime files/history.
        cameras = cameras[offset:offset + limit]
    workers = runtime.read_statuses(now=now, stale_after=policy["stale_after_sec"],
                                     camera_ids=[camera["id"] for camera in cameras], include_revision=True)
    paired_phones = (phone_pairing.paired_camera_ids()
                     if phone_ids and os.environ.get("ULYTAU_PHONE_ENABLED") == "1" else set())
    if state == "all" and limit is not None:
        health = db.query("SELECT * FROM camera_health WHERE camera_id IN (" +
                          ','.join('?' for _ in cameras) + ")", [cam['id'] for cam in cameras]) if cameras else []
    else:
        health = db.query("SELECT * FROM camera_health")
    health_rows = {row["camera_id"]: row for row in health}
    items = []
    for camera in cameras:
        worker = workers[camera["id"]]
        health = monitoring.camera_health(camera, worker, now=now, monitor_state=monitor["state"],
                                           policy=policy, health_rows=health_rows)
        if state != "all" and health["state"] != state:
            continue
        item = {"enabled": True, "monitoring_enabled": False, "maintenance": False,
                "latitude": None, "longitude": None, **camera}
        if camera.get('phone'):
            item['phone_status'] = (runtime.phone_status(camera, raw, worker, now)
                                    if camera['id'] in paired_phones else
                                    {'video_online': False, 'analysis_state': 'disabled'})
        worker.pop('camera_revision', None)
        item.update(worker=worker, health=health)
        items.append(item)
    if state != "all" and limit is not None:
        total, items = len(items), items[offset:offset + limit]
    # The map deliberately requests the complete configured fleet. Aggregate
    # without an IN placeholder per camera so a large fleet cannot exceed the
    # SQLite bind-variable limit; the public response still contains only
    # currently configured camera IDs.
    count_filter = (" WHERE v.camera_id IN (" + ','.join('?' for _ in items) + ")"
                    if limit is not None else '')
    counts = {row["camera_id"]: row for row in db.query(
        "SELECT v.camera_id,SUM(v.status='fixed') fixed,"
        "SUM(CASE WHEN r.state='confirmed' THEN 1 ELSE 0 END) confirmed_open,"
        "SUM(CASE WHEN v.status IN ('fixed','review') AND r.violation_id IS NULL THEN 1 ELSE 0 END) review_pending "
        "FROM violations v LEFT JOIN violation_reviews r ON r.violation_id=v.id" + count_filter +
        " GROUP BY v.camera_id", [item['id'] for item in items] if limit is not None else [])} if items else {}
    for item in items:
        item['event_counts'] = {key: counts.get(item['id'], {}).get(key, 0) or 0
                                for key in ("fixed", "confirmed_open", "review_pending")}
    return {"items": items, "total": total, "limit": limit, "offset": offset,
            "monitor": monitor, "services": services}


@app.get('/api/map/cameras')
def map_cameras(user=Depends(require_user)):
    fleet = build_camera_inventory(limit=None)
    fields = ('id', 'address', 'role', 'latitude', 'longitude', 'enabled',
              'monitoring_enabled', 'maintenance', 'health', 'event_counts', 'phone', 'phone_status')
    items = [{key: camera.get(key) for key in fields} for camera in fleet['items']]
    return {'items': items, 'total': len(items),
            'located_count': sum(camera['latitude'] is not None and camera['longitude'] is not None
                                 for camera in items),
            'monitor': fleet['monitor'], 'generated_at': time.time()}


def public_incident(row: dict) -> dict:
    return dict(row, reason_text=monitoring.reason_text(row["reason"]),
                notifications=outbox.summaries("camera_incidents", row["id"]))


def account_reader_id(user) -> str:
    account = accounts.lookup(user["sub"])
    if account is None or not auth.claims_current(user, account):
        raise HTTPException(401, "Требуется авторизация")
    return account.get("legacy_id") or account["id"]


@app.put('/api/violation-alerts/{violation_id}/read')
def acknowledge_violation_alert(violation_id: int, user=Depends(require_user)):
    reader = account_reader_id(user)
    with db.conn() as connection:
        connection.execute('INSERT OR IGNORE INTO violation_alert_reads '
                           '(violation_id,account_id,acknowledged_t) '
                           "SELECT id,?,? FROM violations WHERE id=? AND status='fixed' AND fixed_t IS NOT NULL",
                           (reader, time.time(), violation_id))
        read = connection.execute('SELECT acknowledged_t FROM violation_alert_reads '
                                  'WHERE violation_id=? AND account_id=?', (violation_id, reader)).fetchone()
    if read is None:
        raise HTTPException(404, 'Оповещение не найдено')
    return {'acknowledged_t': read[0]}


@app.get("/api/camera-incidents")
def camera_incidents(camera_id: str = Query(default="", max_length=64),
                     status: Literal["all", "open", "closed"] = "all",
                     unread_only: bool = False,
                     limit: int = Query(default=50, ge=1, le=100),
                     offset: int = Query(default=0, ge=0, le=10_000_000), user=Depends(require_user)):
    clauses, params = ["1=1"], []
    if camera_id:
        clauses.append("camera_id=?")
        params.append(camera_id)
    if status != "all":
        clauses.append("closed_t IS " + ("NULL" if status == "open" else "NOT NULL"))
    where = " AND ".join(clauses)
    reader = account_reader_id(user)
    joined = ("FROM camera_incidents AS i LEFT JOIN camera_incident_reads AS r "
              "ON r.incident_id=i.id AND r.account_id=?")
    counts = db.query(f"SELECT COUNT(*) total, COUNT(*) - COUNT(r.incident_id) unread {joined} WHERE {where}",
                      [reader, *params])[0]
    if unread_only:
        where += " AND r.incident_id IS NULL"
    rows = db.query(f"SELECT i.*, r.acknowledged_t {joined} WHERE {where} "
                    "ORDER BY started_t DESC,i.id DESC LIMIT ? OFFSET ?",
                    [reader, *params, limit, offset])
    return {"items": [public_incident(row) for row in rows], "unread_total": counts["unread"],
            "total": counts["unread"] if unread_only else counts["total"], "limit": limit, "offset": offset}


@app.get('/api/admin/audit')
def admin_audit(limit: int = Query(default=30, ge=1, le=100),
                before: int | None = Query(default=None, gt=0), user=Depends(require_admin)):
    where, params = ('', []) if before is None else ('WHERE id < ?', [before])
    rows = db.query(f'SELECT id,actor,action,source_table,source_id,note,created_t FROM audit_log '
                    f'{where} ORDER BY id DESC LIMIT ?', [*params, limit + 1])
    return {'items': rows[:limit], 'next_before': rows[limit - 1]['id'] if len(rows) > limit else None}


@app.get("/api/camera-incidents/{incident_id}")
def camera_incident(incident_id: int, user=Depends(require_user)):
    row = get_record("camera_incidents", incident_id)
    reads = db.query("SELECT acknowledged_t FROM camera_incident_reads WHERE incident_id=? AND account_id=?",
                     (incident_id, account_reader_id(user)))
    return with_phone_camera_link(public_incident(dict(row, acknowledged_t=reads[0]["acknowledged_t"] if reads else None)))


@app.put("/api/camera-incidents/{incident_id}/read")
def acknowledge_camera_incident(incident_id: int, user=Depends(require_user)):
    reader = account_reader_id(user)
    get_record("camera_incidents", incident_id)
    with db.conn() as connection:
        connection.execute("INSERT OR IGNORE INTO camera_incident_reads VALUES(?,?,?)",
                           (incident_id, reader, time.time()))
        acknowledged = connection.execute(
            "SELECT acknowledged_t FROM camera_incident_reads WHERE incident_id=? AND account_id=?",
            (incident_id, reader)).fetchone()[0]
    return {"acknowledged_t": acknowledged}


@app.get("/api/cameras/{camera_id}/frame")
def camera_frame(camera_id: str, user=Depends(require_user)):
    from . import runtime
    if camera_id not in {cam["id"] for cam in config.get("cameras", [])}:
        raise HTTPException(404, "Камера не найдена")
    try:
        data, captured_mtime = evidence.read_jpeg_snapshot(str(runtime.snapshot_path(camera_id)))
    except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning):
        raise HTTPException(404, "Реальный кадр камеры ещё не получен") from None
    return Response(data, media_type="image/jpeg", headers={
        "X-Frame-Timestamp": str(captured_mtime),
    })


@app.post("/api/notifications/{job_id}/retry")
def retry_notification(job_id: int, data: ReviewIn, user=Depends(require_admin)):
    c = db.conn()
    with c:
        changed = c.execute("UPDATE notification_jobs SET status='pending',attempts=0,next_attempt_t=?,updated_t=?,last_error='' "
                            "WHERE id=? AND source_table<>? AND status IN ('failed','uncertain')",
                            (time.time(), time.time(), job_id, outbox.TEST_SOURCE)).rowcount
        if not changed:
            raise HTTPException(409, "Задание отсутствует или не требует повторной отправки")
        c.execute("INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) VALUES(?,?,?,?,?,?)",
                  (user["sub"], "notification_retry", "notification_jobs", job_id, data.note, time.time()))
    return {"ok": True, "status": "pending"}


@app.get("/api/settings")
def get_settings(response: Response, user=Depends(require_user)):
    settings, revision = config.public_settings_snapshot()
    response.headers["X-Zone-Stop-Threshold"] = "1"
    response.headers["ETag"] = f'"{revision}"'
    return settings


@app.get("/api/admin/cameras/{camera_id}/zone-history")
def get_zone_history(camera_id: str, user=Depends(require_admin)):
    raw = config.raw_settings()
    if camera_id not in {camera["id"] for camera in raw.get("cameras", [])}:
        raise HTTPException(404, "Камера не найдена")
    items = raw.get("zone_history", {}).get(camera_id, [])
    keys = config.PUBLIC_FIELDS["zones"]
    return {"items": [{"saved_t": item["saved_t"], "actor": item["actor"],
                       "zones": [{key: zone[key] for key in keys if key in zone} for zone in item["zones"]]}
                      for item in reversed(items)]}


@app.put("/api/settings")
def put_settings(payload: SettingsPatch, response: Response, if_match: str | None = Header(default=None), user=Depends(require_admin)):
    if os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production" and not if_match:
        raise HTTPException(428, "Сначала получите актуальные настройки и передайте If-Match")
    try:
        before = config.raw_settings()
        patch = {key: value for key, value in payload.model_dump(exclude_unset=True).items() if value is not None}
        if "cameras" in patch:
            submitted = {camera["id"] for camera in patch["cameras"]}
            if any(camera.get("phone") is True and camera["id"] not in submitted for camera in before.get("cameras", [])):
                raise HTTPException(422, "Удалите телефон отдельной командой удаления камеры")
        for section in ("yellow_line", "parking"):
            if section in patch:
                patch[section] = {key: value for key, value in patch[section].items() if value is not None}
        revision = config.save_public_settings(patch,
                                               expected_revision=if_match.strip('"') if if_match else None,
                                               actor=user['sub'])
        after = config.raw_settings()
        identifiers = {item['id'] for item in before.get('cameras', [])} | {item['id'] for item in after.get('cameras', [])}
        affected = sorted(identifier for identifier in identifiers
                          if runtime.camera_config_revision(identifier, raw=before)
                          != runtime.camera_config_revision(identifier, raw=after))
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    response.headers["ETag"] = f'"{revision}"'
    return {"ok": True, "worker_restart_required": bool(affected), "affected_cameras": affected}


def required_revision(if_match: str | None) -> str:
    if not if_match:
        raise HTTPException(428, "Сначала получите актуальные настройки и передайте If-Match")
    return if_match.strip('"')


@app.exception_handler(team.TeamError)
async def team_error(request: Request, exc):
    return JSONResponse({'detail': exc.message, 'code': exc.code}, status_code=exc.status_code)


@app.exception_handler(accounts.AccountError)
async def account_error(request: Request, exc):
    return JSONResponse({'detail': exc.message, 'code': exc.code}, status_code=exc.status_code)


@app.get('/api/me')
def my_account(response: Response, user=Depends(require_user)):
    raw, revision = config.raw_settings_snapshot()
    current = accounts.lookup(user['sub'], raw=raw)
    if not current or not auth.claims_current(user, current):
        raise HTTPException(401, 'Требуется авторизация')
    response.headers['ETag'] = f'"{revision}"'
    return accounts.public_user(current)


@app.get('/api/admin/users')
def user_directory(response: Response, user=Depends(require_admin)):
    result, revision = accounts.snapshot()
    response.headers['ETag'] = f'"{revision}"'
    return result


@app.post('/api/admin/users', status_code=201)
def add_user(payload: accounts.CreateIn, response: Response,
             if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: accounts.create(payload, expected_revision=revision, actor=user), response)


@app.put('/api/admin/users/{account_id}')
def update_user(account_id: str, payload: accounts.UpdateIn, response: Response,
                if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: accounts.update(account_id, payload, expected_revision=revision, actor=user), response)


@app.post('/api/admin/users/{account_id}/password')
def reset_user_password(account_id: str, payload: accounts.PasswordResetIn, response: Response,
                        if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: accounts.reset_password(account_id, payload, expected_revision=revision, actor=user), response)


@app.delete('/api/admin/users/{account_id}')
def delete_user(account_id: str, response: Response, version: int = Query(ge=1),
                if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: accounts.delete(account_id, version=version, expected_revision=revision, actor=user), response)


@app.post('/api/me/password')
def change_my_password(payload: accounts.PasswordChangeIn, response: Response,
                       if_match: str | None = Header(default=None), user=Depends(require_user)):
    revision = required_revision(if_match)
    return team_write_result(lambda: accounts.change_password(payload, expected_revision=revision, actor=user), response)


@app.exception_handler(telegram_binding.BindingError)
async def telegram_binding_error(request: Request, exc):
    headers = {'Retry-After': str(exc.retry_after)} if getattr(exc, 'retry_after', None) else None
    return JSONResponse({'detail': str(exc), 'code': exc.code}, status_code=exc.status, headers=headers)


@app.get('/api/admin/team')
def team_directory(response: Response, user=Depends(require_admin)):
    result, revision = team.snapshot()
    response.headers['ETag'] = f'"{revision}"'
    return result


def team_write_result(operation, response: Response):
    try:
        result, revision = operation()
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    response.headers['ETag'] = f'"{revision}"'
    return result


@app.post('/api/admin/team', status_code=201)
def add_team_member(payload: team.MemberIn, response: Response,
                    if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: team.create(payload, expected_revision=revision), response)


@app.put('/api/admin/team/{member_id}')
def update_team_member(member_id: str, payload: team.MemberIn, response: Response,
                       if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: team.update(member_id, payload, expected_revision=revision), response)


@app.delete('/api/admin/team/{member_id}')
def delete_team_member(member_id: str, response: Response,
                       if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: team.delete(member_id, expected_revision=revision), response)


@app.post('/api/admin/team/{member_id}/telegram/start')
def start_team_telegram(member_id: str, response: Response,
                        if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: telegram_binding.start(member_id, expected_revision=revision), response)


@app.post('/api/admin/team/{member_id}/telegram/check')
def check_team_telegram(member_id: str, response: Response,
                        if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: telegram_binding.confirm(member_id, expected_revision=revision), response)


@app.delete('/api/admin/team/{member_id}/telegram')
def reset_team_telegram(member_id: str, response: Response,
                        if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    return team_write_result(lambda: team.reset_binding(member_id, expected_revision=revision), response)


@app.get("/api/admin/notifications")
def notification_settings(response: Response, user=Depends(require_admin)):
    raw, revision = config.raw_settings_snapshot()
    response.headers["ETag"] = f'"{revision}"'
    return export_admin_settings(raw.get("notifications", {}))


class NotificationTestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient_id: str = Field(min_length=1, max_length=64)
    expected_target: str = Field(min_length=1, max_length=254)
    confirmed: StrictBool


@app.get("/api/admin/notification-tests")
def notification_tests(response: Response, user=Depends(require_admin)):
    raw, revision = config.raw_settings_snapshot()
    response.headers["ETag"] = f'"{revision}"'
    cfg = raw.get("notifications", {})
    routes = {channel: [{"id": item["key"], "label": item["label"], "target": item["target"]}
                        for item in notification_routes.test_routes(cfg, channel).values()]
              for channel in notification_routes.CHANNELS}
    return {"recipients": routes, "latest": outbox.latest_tests(),
            "incident_link_configured": bool(outbox.public_base_url(remote=True))}


@app.post("/api/admin/notification-tests/{channel}", status_code=202)
def send_notification_test(channel: Literal["telegram", "gmail", "whatsapp"], payload: NotificationTestIn,
                           if_match: str | None = Header(default=None), user=Depends(require_admin)):
    if not payload.confirmed:
        raise HTTPException(422, "Подтвердите отправку одному выбранному получателю")
    expected = required_revision(if_match)
    raw, revision = config.raw_settings_snapshot()
    if expected != revision:
        raise HTTPException(412, "Настройки изменены. Обновите список получателей перед отправкой")
    cfg = raw.get("notifications", {})
    recipient = notification_routes.test_routes(cfg, channel).get(payload.recipient_id)
    if recipient is None or recipient["target"] != payload.expected_target:
        raise HTTPException(409, "Получатель изменился или отключён. Обновите настройки и выберите адресата")
    complete, _ = notification_routes.configured_credentials(channel, cfg)
    if not complete:
        raise HTTPException(409, "Заполните данные отправителя в окружении служб API и notifier")
    if channel == "whatsapp" and not WhatsAppSettings.model_validate(cfg.get("whatsapp", {})).template_name:
        raise HTTPException(409, "Сохраните настройки одобренного шаблона WhatsApp")
    job_id = outbox.enqueue_test(cfg, channel, recipient, user["sub"])
    if job_id is None:
        raise HTTPException(429, "Для этого канала уже запрошен тест. Проверьте его результат перед повтором")
    return {"id": job_id, "status": "pending"}


@app.put("/api/admin/notifications")
def set_notification_settings(payload: NotificationSettings, response: Response,
                              if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    try:
        revision = config.save_notification_settings(payload.model_dump(), revision)
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    response.headers["ETag"] = f'"{revision}"'
    return {"ok": True, "worker_restart_required": False, "delivery_verified": False}


@app.put("/api/admin/notification-platforms")
def set_notification_platforms(payload: NotificationPlatformsIn, response: Response,
                               if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    try:
        revision = config.save_notification_platforms(payload.model_dump(), revision)
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    response.headers['ETag'] = f'"{revision}"'
    return {'ok': True, 'worker_restart_required': False, 'delivery_verified': False}


@app.get("/api/admin/camera-sources")
def camera_sources(response: Response, user=Depends(require_admin)):
    data, revision = config.admin_source_snapshot()
    response.headers["ETag"] = f'"{revision}"'
    return data


@app.get("/api/admin/cameras/{camera_id}/yellow-policy")
def read_camera_yellow_policy(camera_id: str, response: Response, user=Depends(require_admin)):
    raw, revision = config.raw_settings_snapshot()
    camera = next((item for item in raw.get("cameras", []) if item["id"] == camera_id), None)
    if camera is None:
        raise HTTPException(404, "Камера не найдена")
    if camera.get("role") != "yellow_line":
        raise HTTPException(422, "Индивидуальные пороги доступны для камер жёлтой линии")
    response.headers["ETag"] = f'"{revision}"'
    return {"overrides": camera.get("yellow_policy", {}), "effective": config.effective_yellow_policy(raw, camera),
            "defaults": config.effective_yellow_policy(raw, {}),
            "history": list(reversed(raw.get("yellow_policy_history", {}).get(camera_id, [])))}


@app.put("/api/admin/cameras/{camera_id}/yellow-policy")
def update_camera_yellow_policy(camera_id: str, payload: YellowSettings, response: Response,
                                if_match: str | None = Header(default=None), user=Depends(require_admin)):
    expected = required_revision(if_match)
    try:
        result, revision = config.save_camera_yellow_policy(camera_id, payload.model_dump(exclude_none=True),
                                                            expected, user["sub"])
    except KeyError:
        raise HTTPException(404, "Камера не найдена") from None
    except config.SettingsConflict as error:
        raise HTTPException(412, str(error)) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    response.headers["ETag"] = f'"{revision}"'
    result["affected_cameras"] = [camera_id] if result["worker_restart_required"] else []
    return result


@app.put("/api/admin/camera-sources/{camera_id}")
def set_camera_source(camera_id: str, payload: CameraSourceIn, response: Response,
                      if_match: str | None = Header(default=None), user=Depends(require_admin)):
    revision = required_revision(if_match)
    if camera_id in phone_media.phone_cameras():
        raise HTTPException(422, "Источник смартфона привязан к его QR-подключению")
    try:
        if payload.source_url is not None:
            revision = config.save_private_source(camera_id, payload.source_url.get_secret_value(), revision, user['sub'])
        else:
            revision = config.save_source(camera_id, payload.source_env, revision)
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    except KeyError:
        raise HTTPException(404, "Камера не найдена") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    response.headers["ETag"] = f'"{revision}"'
    return {"ok": True, "worker_restart_required": True}


@app.delete('/api/admin/cameras/{camera_id}')
def remove_camera(camera_id: str, response: Response,
                  if_match: str | None = Header(default=None), user=Depends(require_admin),
                  inactive_only: Literal["offline", "disabled"] | None = None):
    revision = required_revision(if_match)
    if inactive_only and not inactive_camera_candidates([camera_id], disabled_only=inactive_only == "disabled"):
        raise HTTPException(409, "Камера работает или её неактивность больше не подтверждена. Обновите список.")
    try:
        is_phone = camera_id in phone_media.phone_cameras()
        result, revision = config.delete_camera(camera_id, revision, user['sub'])
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    except KeyError:
        raise HTTPException(404, 'Камера не найдена') from None
    if is_phone:
        try:
            phone_media.disconnect(camera_id)
        except (phone_media.MediaError, sqlite3.Error):
            # The committed configuration blocks new sessions and heartbeat renewal.
            # The media reaper retries closing upstream sessions after lease expiry.
            logging.warning('Phone media cleanup after camera deletion is pending')
            result['media_cleanup_pending'] = True
    response.headers['ETag'] = f'"{revision}"'
    return result


@app.post("/api/corrections/{cid}")
def correct(cid: int, data: CorrectionIn, user=Depends(require_operator)):
    from .pipeline.kz_plate import parse_plate
    parsed = parse_plate(data.corrected_plate)
    if not parsed.valid:
        raise HTTPException(422, "Укажите допустимый номер РК")
    if not db.query("SELECT id FROM corrections WHERE id=?", (cid,)):
        raise HTTPException(404, "Правка не найдена")
    active_learning.apply_operator_correction(cid, parsed.normalized)
    return {"ok": True}


@app.get("/api/learning/stats")
def learning_stats(user=Depends(require_user)):
    return active_learning.stats()


@app.get("/api/health")
def health():
    return {"status": "ok", "component": "api", "time": time.time()}


@app.get("/api/ready", responses={503: {"description": "Journal unavailable"}})
def readiness():
    if not db.journal_readable():
        return JSONResponse({"component": "api", "status": "unavailable"}, status_code=503)
    return {"component": "api", "status": "ok"}


@app.get("/")
def index():
    idx = FRONTEND / "index.html"
    return FileResponse(idx) if idx.exists() else JSONResponse({"msg": "frontend not built"})


if FRONTEND.exists():
    app.mount("/app", StaticFiles(directory=str(FRONTEND), html=True), name="app")
