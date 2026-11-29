from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import auth, config, db
from .learning import active_learning

app = FastAPI(title="Ulytau AI Hub API", version="1.1")
FRONTEND = config.PROJECT_ROOT / "frontend"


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


class LoginIn(BaseModel):
    username: str
    password: str


class CorrectionIn(BaseModel):
    corrected_plate: str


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
        if any(not (0 <= x <= 1 and 0 <= y <= 1) for x, y in points):
            raise ValueError("Координаты зоны должны быть в диапазоне 0..1")
        if len(set(points)) < 3:
            raise ValueError("Зона должна содержать минимум три разные точки")
        area = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2)
                   in zip(points, points[1:] + points[:1]))
        if abs(area) < 1e-12:
            raise ValueError("Зона должна иметь ненулевую площадь")
        return points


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
    from_t: float | None = Query(default=None, ge=0, allow_inf_nan=False),
    to_t: float | None = Query(default=None, ge=0, allow_inf_nan=False),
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
    return result


def get_record(table: str, record_id: int) -> dict:
    rows = db.query(f"SELECT * FROM {table} WHERE id=?", (record_id,))
    if not rows:
        raise HTTPException(404, "Не найдено")
    return rows[0]


def evidence_response(table: str, record_id: int, kind: str) -> FileResponse:
    fields = ({"detected": "shot_detect", "fixed": "shot_fix"} if table == "violations"
              else {"enter": "shot_in", "exit": "shot_out"})
    if kind not in fields:
        raise HTTPException(404, "Неизвестный тип кадра")
    stored_path = get_record(table, record_id).get(fields[kind])
    if not stored_path:
        raise HTTPException(404, "Кадр отсутствует")
    try:
        candidate = Path(stored_path)
        if not candidate.is_absolute():
            candidate = config.PROJECT_ROOT / candidate
        candidate = candidate.resolve(strict=True)
        if not candidate.is_relative_to(config.frames_path()) or not candidate.is_file():
            raise ValueError("Outside evidence directory")
        with candidate.open("rb") as frame:
            if frame.read(3) != b"\xff\xd8\xff":
                raise ValueError("Missing or invalid JPEG")
    except (OSError, ValueError, RuntimeError, TypeError):
        raise HTTPException(404, "Кадр недоступен") from None
    return FileResponse(candidate, media_type="image/jpeg", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@app.post("/api/login")
def login(data: LoginIn):
    if not auth.verify(data.username, data.password):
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
        if status not in ("detected", "cured", "fixed"):
            raise HTTPException(422, "Неизвестный статус")
        where += " AND status=?"
        params.append(status)
    rows = db.query(f"SELECT * FROM violations WHERE {where} ORDER BY id DESC LIMIT 500", params)
    return [public_record(row, "violations") for row in rows]


@app.get("/api/violations/{vid}")
def violation(vid: int, user=Depends(require_user)):
    return public_record(get_record("violations", vid), "violations")


@app.get("/api/violations/{vid}/evidence/{kind}")
def violation_evidence(vid: int, kind: str, user=Depends(require_user)):
    return evidence_response("violations", vid, kind)


@app.get("/api/parkings")
def parkings(q: str = Query(default="", max_length=100),
             filters: ReportFilters = Depends(report_filters), user=Depends(require_user)):
    where, params = filters.where("enter_t")
    if q:
        where += " AND plate LIKE ?"
        params.append(f"%{q}%")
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
        f"SELECT COUNT(*) c, COALESCE(SUM(amount),0) amount FROM parkings WHERE {p_where}",
        p_params)[0]
    return {
        "violations_fixed": status_counts.get("fixed", 0),
        "violations_detected": detected,
        "violations_cured": cured,
        "cured_pct": round(cured / detected * 100, 1) if detected else 0,
        "repeat_offenders": len(repeats),
        "by_hour": {row["hour"]: row["c"] for row in by_hour},
        "by_camera": {row["camera_id"]: row["c"] for row in by_camera},
        "parking_revenue": parking_totals["amount"],
        "parking_count": parking_totals["c"],
    }


@app.get("/api/settings")
def get_settings(user=Depends(require_user)):
    return config.public_settings()


@app.put("/api/settings")
def put_settings(payload: SettingsPatch, user=Depends(require_admin)):
    try:
        config.save_public_settings(payload.model_dump(exclude_none=True, exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"ok": True, "worker_restart_required": True}


@app.post("/api/corrections/{cid}")
def correct(cid: int, data: CorrectionIn, user=Depends(require_user)):
    active_learning.apply_operator_correction(cid, data.corrected_plate)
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
