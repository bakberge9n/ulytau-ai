from __future__ import annotations

import time
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import auth, config, db, evidence, reports
from .learning import active_learning
from .notify import outbox
from .geometry import validate_polygon


@asynccontextmanager
async def lifespan(app):
    auth.validate_configuration()
    db.conn()
    yield


app = FastAPI(title="Ulytau AI Hub API", version="1.2.0-rc1", lifespan=lifespan)
FRONTEND = config.PROJECT_ROOT / "frontend"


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
    user = auth.decode(authorization[7:].strip())
    if not user:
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


class ZoneSettings(StrictSettings):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["forbidden", "paid"]
    camera_id: str = Field(min_length=1, max_length=64)
    polygon: list[tuple[float, float]] = Field(min_length=3, max_length=100)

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

    @field_validator("cameras", "zones")
    @classmethod
    def unique_ids(cls, entries):
        if entries is not None and len({entry.id for entry in entries}) != len(entries):
            raise ValueError("Идентификаторы должны быть уникальными")
        return entries


@dataclass(frozen=True)
class ReportFilters:
    from_t: float | None
    to_t: float | None
    camera_id: str

    def where(self, time_column: str) -> tuple[str, list]:
        # time_column is selected by server code, never supplied by a client.
        clauses, params = ["1=1"], []
        if self.from_t is not None:
            clauses.append(f"{time_column} >= ?")
            params.append(self.from_t)
        if self.to_t is not None:
            clauses.append(f"{time_column} < ?")
            params.append(self.to_t)
        if self.camera_id:
            clauses.append("camera_id = ?")
            params.append(self.camera_id)
        return " AND ".join(clauses), params


def report_filters(
    from_t: float | None = Query(default=None, ge=0, le=253402300799, allow_inf_nan=False),
    to_t: float | None = Query(default=None, ge=0, le=253402300799, allow_inf_nan=False),
    camera_id: str = Query(default="", max_length=64),
) -> ReportFilters:
    """Half-open interval [from_t, to_t), in Unix seconds."""
    if from_t is not None and to_t is not None and from_t >= to_t:
        raise HTTPException(422, "Начало периода должно быть раньше конца")
    return ReportFilters(from_t, to_t, camera_id)


def public_record(row: dict, table: str) -> dict:
    result = dict(row)
    fields = ({"shot_detect": "detected", "shot_fix": "fixed"} if table == "violations"
              else {"shot_in": "enter", "shot_out": "exit"})
    for field, kind in fields.items():
        result[field] = f"/api/{table}/{row['id']}/evidence/{kind}" if row.get(field) else None
    result["notifications"] = outbox.summaries(table, row["id"])
    if table == "violations":
        result["active_guard"] = bool(db.query("SELECT id FROM episode_guards WHERE violation_id=? AND released_t IS NULL", (row["id"],)))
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
    return {"token": auth.issue_token(data.username), "role": auth.ROLES.get(data.username)}


@app.get("/api/violations")
def violations(q: str = Query(default="", max_length=100), status: str = "",
               filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    where, params = filters.where("detected_t")
    if q:
        where += " AND plate LIKE ?"
        params.append(f"%{q}%")
    if status:
        if status not in ("detected", "cured", "fixed", "review", "dismissed"):
            raise HTTPException(422, "Неизвестный статус")
        where += " AND status=?"
        params.append(status)
    rows = db.query(f"SELECT * FROM violations WHERE {where} ORDER BY id DESC LIMIT 500", params)
    return [public_record(row, "violations") for row in rows]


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


@app.get("/api/violations/{vid}")
def violation(vid: int, user=Depends(require_user)):
    return public_record(get_record("violations", vid), "violations")


@app.get("/api/violations/{vid}/evidence/{kind}")
def violation_evidence(vid: int, kind: str, user=Depends(require_user)):
    return evidence_response("violations", vid, kind)


@app.get("/api/parkings")
def parkings(q: str = Query(default="", max_length=100), status: str = "",
             filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    where, params = filters.where("enter_t")
    if q:
        where += " AND plate LIKE ?"
        params.append(f"%{q}%")
    if status:
        if status not in ("open", "completed", "review"):
            raise HTTPException(422, "Неизвестный статус")
        where += " AND status=?"
        params.append(status)
    rows = db.query(f"SELECT * FROM parkings WHERE {where} ORDER BY id DESC LIMIT 500", params)
    return [public_record(row, "parkings") for row in rows]


@app.get("/api/parkings/{pid}")
def parking(pid: int, user=Depends(require_user)):
    return public_record(get_record("parkings", pid), "parkings")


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


@app.get("/api/reports/{table}.{format}")
def export_report(table: Literal["violations", "parkings"], format: Literal["xlsx", "pdf"],
                  q: str = Query(default="", max_length=100), status: str = "",
                  filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    where, params = filters.where("detected_t" if table == "violations" else "enter_t")
    if q:
        where += " AND plate LIKE ?"
        params.append(f"%{q}%")
    if status:
        permitted = {"detected", "fixed", "cured", "review", "dismissed"} if table == "violations" else {"open", "completed", "review"}
        if status not in permitted:
            raise HTTPException(422, "Неизвестный статус")
        where += " AND status=?"
        params.append(status)
    rows = db.query(f"SELECT * FROM {table} WHERE {where} ORDER BY id DESC LIMIT ?", [*params, reports.MAX_ROWS + 1])
    if len(rows) > reports.MAX_ROWS:
        raise HTTPException(413, "Отчёт содержит более 10000 записей. Уменьшите период или выберите камеру")
    meta = {"from_t": filters.from_t, "to_t": filters.to_t, "camera_id": filters.camera_id, "q": q, "status": status}
    try:
        data = reports.xlsx(table, rows, meta) if format == "xlsx" else reports.pdf(table, rows, meta)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None
    media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if format == "xlsx" else "application/pdf"
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{table}.{format}"'})


@app.get("/api/system")
def system_status(user=Depends(require_user)):
    from . import runtime
    counts = db.query("SELECT status,COUNT(*) count FROM notification_jobs GROUP BY status")
    return {"api": "ok", "workers": runtime.read_statuses(),
            "notifications": {row["status"]: row["count"] for row in counts},
            "notification_channels": {key: bool(config.get("notifications", {}).get(key + "_enabled"))
                                      for key in ("telegram", "email")}}


@app.get("/api/cameras/{camera_id}/frame")
def camera_frame(camera_id: str, user=Depends(require_user)):
    from . import runtime
    if camera_id not in {cam["id"] for cam in config.get("cameras", [])}:
        raise HTTPException(404, "Камера не найдена")
    try:
        data = evidence.read_jpeg(str(runtime.snapshot_path(camera_id)))
    except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning):
        raise HTTPException(404, "Реальный кадр камеры ещё не получен") from None
    return Response(data, media_type="image/jpeg", headers={
        "X-Frame-Timestamp": str(runtime.snapshot_path(camera_id).stat().st_mtime),
    })


@app.post("/api/notifications/{job_id}/retry")
def retry_notification(job_id: int, data: ReviewIn, user=Depends(require_admin)):
    c = db.conn()
    with c:
        changed = c.execute("UPDATE notification_jobs SET status='pending',attempts=0,next_attempt_t=?,updated_t=?,last_error='' "
                            "WHERE id=? AND status IN ('failed','uncertain')", (time.time(), time.time(), job_id)).rowcount
        if not changed:
            raise HTTPException(409, "Задание отсутствует или не требует повторной отправки")
        c.execute("INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) VALUES(?,?,?,?,?,?)",
                  (user["sub"], "notification_retry", "notification_jobs", job_id, data.note, time.time()))
    return {"ok": True, "status": "pending"}


@app.get("/api/settings")
def get_settings(response: Response, user=Depends(require_user)):
    settings, revision = config.public_settings_snapshot()
    response.headers["ETag"] = f'"{revision}"'
    return settings


@app.put("/api/settings")
def put_settings(payload: SettingsPatch, response: Response, if_match: str | None = Header(default=None), user=Depends(require_admin)):
    if os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production" and not if_match:
        raise HTTPException(428, "Сначала получите актуальные настройки и передайте If-Match")
    try:
        revision = config.save_public_settings(payload.model_dump(exclude_none=True, exclude_unset=True),
                                               expected_revision=if_match.strip('"') if if_match else None)
    except config.SettingsConflict as exc:
        raise HTTPException(412, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    response.headers["ETag"] = f'"{revision}"'
    return {"ok": True, "worker_restart_required": True}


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
    return {"status": "ok", "component": "api", "vision_status": "not_reported", "time": time.time()}


@app.get("/")
def index():
    idx = FRONTEND / "index.html"
    return FileResponse(idx) if idx.exists() else JSONResponse({"msg": "frontend not built"})


if FRONTEND.exists():
    app.mount("/app", StaticFiles(directory=str(FRONTEND), html=True), name="app")
