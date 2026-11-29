from __future__ import annotations
import sqlite3, os, json, threading
from pathlib import Path

_DB_PATH = Path(os.environ.get("ULYTAU_DB",
               Path(__file__).resolve().parents[2] / "data" / "ulytau.db"))
_local = threading.local()
SCHEMA_VERSION = 2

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
CREATE TABLE IF NOT EXISTS episode_guards(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  camera_id TEXT NOT NULL, zone_id TEXT NOT NULL,
  plate TEXT NOT NULL DEFAULT '', box TEXT NOT NULL,
  violation_id INTEGER NOT NULL UNIQUE, updated_t REAL NOT NULL, released_t REAL
);
CREATE INDEX IF NOT EXISTS idx_episode_guards_camera ON episode_guards(camera_id);
CREATE TABLE IF NOT EXISTS notification_jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_table TEXT NOT NULL, source_id INTEGER NOT NULL, channel TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  text TEXT NOT NULL, image_path TEXT NOT NULL DEFAULT '',
  next_attempt_t REAL NOT NULL, created_t REAL NOT NULL, updated_t REAL NOT NULL,
  last_error TEXT NOT NULL DEFAULT '', delivered_t REAL,
  UNIQUE(source_table, source_id, channel)
);
CREATE INDEX IF NOT EXISTS idx_notification_due ON notification_jobs(status,next_attempt_t);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT NOT NULL, action TEXT NOT NULL, source_table TEXT NOT NULL,
  source_id INTEGER NOT NULL, note TEXT NOT NULL, created_t REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_violations_period ON violations(camera_id,detected_t);
CREATE INDEX IF NOT EXISTS idx_parkings_period ON parkings(camera_id,enter_t);
"""

_TABLES = {"violations", "parkings", "corrections", "episode_guards", "notification_jobs", "audit_log"}


def _migrate(c: sqlite3.Connection) -> None:
    # Additive migration: existing events/evidence are preserved, never dropped.
    # Serialize first startup by API and workers to prevent duplicate ALTERs.
    c.execute("BEGIN IMMEDIATE")
    try:
        for table, additions in {
            "violations": {"review_reason": "TEXT NOT NULL DEFAULT ''"},
            "parkings": {"status": "TEXT NOT NULL DEFAULT 'completed'", "review_reason": "TEXT NOT NULL DEFAULT ''"},
            "episode_guards": {"released_t": "REAL"},
        }.items():
            columns = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
            for name, definition in additions.items():
                if name not in columns:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        c.commit()
    except Exception:
        c.rollback()
        raise

def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(_DB_PATH, check_same_thread=False, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            if c.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
                raise RuntimeError("Database schema is newer than this application; use the matching release")
            c.execute("PRAGMA busy_timeout=15000")
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            _migrate(c)
        except Exception:
            c.close()
            raise
        _local.c = c
    return c

def insert(table: str, data: dict) -> int:
    _validate_write(table, data)
    keys = ",".join(data)
    qs = ",".join("?" * len(data))
    cur = conn().execute(f"INSERT INTO {table}({keys}) VALUES({qs})", list(data.values()))
    conn().commit()
    return cur.lastrowid

def update(table: str, row_id: int, data: dict) -> None:
    _validate_write(table, data)
    sets = ",".join(f"{k}=?" for k in data)
    conn().execute(f"UPDATE {table} SET {sets} WHERE id=?", [*data.values(), row_id])
    conn().commit()

def query(sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn().execute(sql, params).fetchall()]


def _validate_write(table: str, data: dict) -> None:
    if table not in _TABLES or not data:
        raise ValueError("Unsupported table or empty write")
    columns = {row[1] for row in conn().execute(f"PRAGMA table_info({table})")}
    if not set(data).issubset(columns):
        raise ValueError("Unsupported columns")
