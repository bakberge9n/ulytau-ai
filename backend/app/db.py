from __future__ import annotations
import sqlite3, os, json, threading
from pathlib import Path

_DB_PATH = Path(os.environ.get("ULYTAU_DB",
               Path(__file__).resolve().parents[2] / "data" / "ulytau.db"))
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS violations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plate TEXT, plate_valid INTEGER, conf REAL, gate TEXT,
  status TEXT, camera_id TEXT, zone TEXT, address TEXT,
  detected_t REAL, fixed_t REAL, cleared_t REAL,
  shot_detect TEXT, shot_fix TEXT, hour INTEGER, created_at REAL
);
CREATE TABLE IF NOT EXISTS parkings(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plate TEXT, plate_valid INTEGER, conf REAL, camera_id TEXT, zone TEXT,
  enter_t REAL, exit_t REAL, duration_sec REAL, paid_min REAL, amount INTEGER,
  shot_in TEXT, shot_out TEXT, sent INTEGER, hour INTEGER, created_at REAL
);
CREATE TABLE IF NOT EXISTS corrections(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_table TEXT, source_id INTEGER,
  predicted TEXT, corrected TEXT, conf REAL,
  crop_path TEXT, used_for_training INTEGER DEFAULT 0, created_at REAL
);
"""

def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(_DB_PATH, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.executescript(SCHEMA)
        _local.c = c
    return c

def insert(table: str, data: dict) -> int:
    keys = ",".join(data)
    qs = ",".join("?" * len(data))
    cur = conn().execute(f"INSERT INTO {table}({keys}) VALUES({qs})", list(data.values()))
    conn().commit()
    return cur.lastrowid

def update(table: str, row_id: int, data: dict) -> None:
    sets = ",".join(f"{k}=?" for k in data)
    conn().execute(f"UPDATE {table} SET {sets} WHERE id=?", [*data.values(), row_id])
    conn().commit()

def query(sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn().execute(sql, params).fetchall()]
