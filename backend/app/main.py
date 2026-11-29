from __future__ import annotations
import time
from pathlib import Path
from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, config, auth
from .learning import active_learning

app = FastAPI(title="Ulytau AI Hub API", version="1.0")
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"

def require_user(authorization: str = Header(default="")):
    token = authorization.replace("Bearer ", "").strip()
    user = auth.decode(token)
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

@app.post("/api/login")
def login(data: LoginIn):
    if not auth.verify(data.username, data.password):
        raise HTTPException(401, "Неверный логин или пароль")
    return {"token": auth.issue_token(data.username), "role": auth.ROLES.get(data.username)}

@app.get("/api/violations")
def violations(q: str = "", status: str = "", user=Depends(require_user)):
    sql = "SELECT * FROM violations WHERE 1=1"
    p = []
    if q:
        sql += " AND plate LIKE ?"; p.append(f"%{q}%")
    if status:
        sql += " AND status=?"; p.append(status)
    sql += " ORDER BY id DESC LIMIT 500"
    return db.query(sql, p)

@app.get("/api/violations/{vid}")
def violation(vid: int, user=Depends(require_user)):
    rows = db.query("SELECT * FROM violations WHERE id=?", (vid,))
    if not rows:
        raise HTTPException(404, "Не найдено")
    return rows[0]

@app.get("/api/parkings")
def parkings(q: str = "", user=Depends(require_user)):
    sql = "SELECT * FROM parkings WHERE 1=1"
    p = []
    if q:
        sql += " AND plate LIKE ?"; p.append(f"%{q}%")
    sql += " ORDER BY id DESC LIMIT 500"
    return db.query(sql, p)

@app.get("/api/analytics")
def analytics(user=Depends(require_user)):
    fixed = db.query("SELECT COUNT(*) c FROM violations WHERE status='fixed'")[0]["c"]
    detected = db.query("SELECT COUNT(*) c FROM violations")[0]["c"]
    cured = db.query("SELECT COUNT(*) c FROM violations WHERE status='cured'")[0]["c"]
    repeats = db.query(
        "SELECT plate, COUNT(*) n FROM violations WHERE status='fixed' AND plate!='' "
        "GROUP BY plate HAVING n>1")
    by_hour = db.query("SELECT hour, COUNT(*) c FROM violations WHERE status='fixed' "
                       "GROUP BY hour")
    revenue = db.query("SELECT COALESCE(SUM(amount),0) s FROM parkings")[0]["s"]
    return {
        "violations_fixed": fixed, "violations_detected": detected,
        "cured_pct": round(cured / detected * 100, 1) if detected else 0,
        "repeat_offenders": len(repeats),
        "by_hour": {r["hour"]: r["c"] for r in by_hour},
        "parking_revenue": revenue,
        "parking_count": db.query("SELECT COUNT(*) c FROM parkings")[0]["c"],
    }

@app.get("/api/settings")
def get_settings(user=Depends(require_user)):
    return config.load()

@app.put("/api/settings")
def put_settings(payload: dict, user=Depends(require_admin)):
    config.save(payload)
    return {"ok": True}

@app.post("/api/corrections/{cid}")
def correct(cid: int, data: CorrectionIn, user=Depends(require_user)):
    active_learning.apply_operator_correction(cid, data.corrected_plate)
    return {"ok": True}

@app.get("/api/learning/stats")
def learning_stats(user=Depends(require_user)):
    return active_learning.stats()

@app.get("/api/health")
def health():
    return {"status": "ok", "time": time.time()}

@app.get("/")
def index():
    idx = FRONTEND / "index.html"
    return FileResponse(idx) if idx.exists() else JSONResponse({"msg": "frontend not built"})

if (FRONTEND).exists():
    app.mount("/app", StaticFiles(directory=str(FRONTEND), html=True), name="app")
