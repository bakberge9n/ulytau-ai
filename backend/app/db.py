from __future__ import annotations
import sqlite3, os, json, threading
from contextlib import closing
from pathlib import Path

_DB_PATH = Path(os.environ.get("ULYTAU_DB",
               Path(__file__).resolve().parents[2] / "data" / "ulytau.db"))
_local = threading.local()
SCHEMA_VERSION = 12

NOTIFICATION_TABLE = """
CREATE TABLE IF NOT EXISTS notification_jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_table TEXT NOT NULL, source_id INTEGER NOT NULL, channel TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  text TEXT NOT NULL, image_path TEXT NOT NULL DEFAULT '',
  next_attempt_t REAL NOT NULL, created_t REAL NOT NULL, updated_t REAL NOT NULL,
  last_error TEXT NOT NULL DEFAULT '', delivered_t REAL,
  topic TEXT NOT NULL DEFAULT '', recipient_key TEXT NOT NULL DEFAULT 'legacy',
  recipient_target TEXT NOT NULL DEFAULT '', recipient_label TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}', snapshot_version INTEGER NOT NULL DEFAULT 0,
  UNIQUE(source_table, source_id, topic, channel, recipient_key)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_feedback (
  receipt TEXT PRIMARY KEY,
  mode TEXT NOT NULL,
  actions TEXT NOT NULL,
  outcome TEXT NOT NULL,
  latency_ms INTEGER NOT NULL,
  rating TEXT NOT NULL,
  created_t REAL NOT NULL,
  model_id TEXT NOT NULL DEFAULT '',
  instructions_version TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS revoked_web_sessions (
  token_digest TEXT PRIMARY KEY,
  expires_t INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revoked_web_sessions_expiry ON revoked_web_sessions(expires_t);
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
CREATE TABLE IF NOT EXISTS zone_visits(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  camera_id TEXT NOT NULL, address TEXT NOT NULL DEFAULT '',
  zone_id TEXT NOT NULL, zone TEXT NOT NULL,
  first_seen_t REAL NOT NULL, departed_t REAL, exit_frame_t REAL,
  state TEXT NOT NULL CHECK(state IN ('observing', 'departed', 'interrupted')),
  interruption_reason TEXT NOT NULL DEFAULT '',
  plate TEXT NOT NULL DEFAULT '', plate_valid INTEGER NOT NULL DEFAULT 0,
  shot_in TEXT, shot_out TEXT, violation_id INTEGER UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_zone_visits_period ON zone_visits(camera_id,first_seen_t);
CREATE INDEX IF NOT EXISTS idx_zone_visits_active ON zone_visits(camera_id) WHERE state='observing';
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
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT NOT NULL, action TEXT NOT NULL, source_table TEXT NOT NULL,
  source_id INTEGER NOT NULL, note TEXT NOT NULL, created_t REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_violations_period ON violations(camera_id,detected_t);
CREATE INDEX IF NOT EXISTS idx_parkings_period ON parkings(camera_id,enter_t);
CREATE INDEX IF NOT EXISTS idx_violations_recent_fixed ON violations(fixed_t DESC,id DESC) WHERE status='fixed';
CREATE TABLE IF NOT EXISTS camera_health(
  camera_id TEXT PRIMARY KEY,
  first_seen_t REAL NOT NULL, state TEXT NOT NULL DEFAULT 'starting',
  last_healthy_t REAL, unhealthy_since REAL, recovery_since REAL,
  incident_id INTEGER, reason TEXT NOT NULL DEFAULT '', updated_t REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS camera_incidents(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  camera_id TEXT NOT NULL, address TEXT NOT NULL DEFAULT '',
  started_t REAL NOT NULL, detected_t REAL NOT NULL, last_healthy_t REAL,
  reason TEXT NOT NULL, recovered_t REAL, closed_t REAL,
  close_reason TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_camera_incident_open ON camera_incidents(camera_id) WHERE closed_t IS NULL;
CREATE INDEX IF NOT EXISTS idx_camera_incident_time ON camera_incidents(camera_id,started_t DESC,id DESC);
CREATE TABLE IF NOT EXISTS camera_incident_reads(
  incident_id INTEGER NOT NULL REFERENCES camera_incidents(id),
  account_id TEXT NOT NULL, acknowledged_t REAL NOT NULL,
  PRIMARY KEY(incident_id, account_id)
);
CREATE TABLE IF NOT EXISTS violation_alert_reads(
  violation_id INTEGER NOT NULL REFERENCES violations(id),
  account_id TEXT NOT NULL, acknowledged_t REAL NOT NULL,
  PRIMARY KEY(violation_id, account_id)
);
CREATE TABLE IF NOT EXISTS service_heartbeats(
  name TEXT PRIMARY KEY, updated_t REAL NOT NULL, state TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS notification_batches(
  source_table TEXT NOT NULL, source_id INTEGER NOT NULL,
  topic TEXT NOT NULL, created_t REAL NOT NULL,
  PRIMARY KEY(source_table,source_id,topic)
);
CREATE TABLE IF NOT EXISTS telegram_card_drafts(
  id INTEGER PRIMARY KEY, reference TEXT NOT NULL UNIQUE, actor TEXT NOT NULL,
  violation_id INTEGER NOT NULL, recipient_key TEXT NOT NULL, recipient_target TEXT NOT NULL,
  recipient_label TEXT NOT NULL, bot_fingerprint TEXT NOT NULL, pdf BLOB NOT NULL,
  expires_t REAL NOT NULL, viewed_t REAL, job_id INTEGER UNIQUE,
  report_kind TEXT NOT NULL DEFAULT '', manifest_json TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_telegram_card_drafts_expiry ON telegram_card_drafts(expires_t) WHERE job_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_telegram_card_drafts_violation ON telegram_card_drafts(violation_id,job_id) WHERE job_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS phone_pairings(
  camera_id TEXT PRIMARY KEY,
  issued_by TEXT NOT NULL,
  created_t REAL NOT NULL,
  expires_t REAL NOT NULL,
  invite_digest TEXT UNIQUE,
  claimed_t REAL,
  device_digest TEXT UNIQUE,
  revoked_t REAL
);
CREATE INDEX IF NOT EXISTS idx_phone_pairings_issued ON phone_pairings(issued_by, created_t);
CREATE TABLE IF NOT EXISTS phone_media_sessions(
  id TEXT PRIMARY KEY,
  camera_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('whip','whep')),
  owner TEXT NOT NULL,
  started_t REAL NOT NULL,
  upstream TEXT
);
CREATE INDEX IF NOT EXISTS idx_phone_media_camera ON phone_media_sessions(camera_id, kind);
""" + NOTIFICATION_TABLE

_TABLES = {"violations", "parkings", "zone_visits", "corrections", "episode_guards", "notification_jobs", "audit_log",
           "camera_incidents", "camera_health", "service_heartbeats"}


def _migrate_notifications(c: sqlite3.Connection) -> None:
    columns = {row[1] for row in c.execute('PRAGMA table_info(notification_jobs)')}
    if 'snapshot_version' not in columns:
        # The v2 UNIQUE key cannot represent several recipients on a platform.
        # Rebuild in this transaction, preserving row IDs, history and sequence.
        sequence = c.execute("SELECT seq FROM sqlite_sequence WHERE name='notification_jobs'").fetchone()
        sequence = sequence[0] if sequence else 0
        c.execute('ALTER TABLE notification_jobs RENAME TO notification_jobs_v2')
        c.execute(NOTIFICATION_TABLE)
        old = ('id,source_table,source_id,channel,status,attempts,text,image_path,'
               'next_attempt_t,created_t,updated_t,last_error,delivered_t')
        c.execute(f'INSERT INTO notification_jobs({old}) SELECT {old} FROM notification_jobs_v2')
        c.execute('DROP TABLE notification_jobs_v2')
        c.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='notification_jobs'", (sequence,))
    c.execute('CREATE INDEX IF NOT EXISTS idx_notification_due ON notification_jobs(status,next_attempt_t)')


def _migrate(c: sqlite3.Connection) -> None:
    # Additive migration: existing events/evidence are preserved, never dropped.
    # Serialize first startup by API and workers to prevent duplicate ALTERs.
    c.execute("BEGIN IMMEDIATE")
    try:
        _migrate_notifications(c)
        for table, additions in {
            "violations": {"review_reason": "TEXT NOT NULL DEFAULT ''", "first_in_zone_t": "REAL",
                           "departed_t": "REAL"},
            "parkings": {"status": "TEXT NOT NULL DEFAULT 'completed'", "review_reason": "TEXT NOT NULL DEFAULT ''"},
            "episode_guards": {"released_t": "REAL"},
            "assistant_feedback": {"model_id": "TEXT NOT NULL DEFAULT ''",
                                   "instructions_version": "TEXT NOT NULL DEFAULT ''"},
            "telegram_card_drafts": {"report_kind": "TEXT NOT NULL DEFAULT ''",
                                     "manifest_json": "TEXT NOT NULL DEFAULT ''"},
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
            from .cases import SCHEMA_SQL
            c.executescript(SCHEMA_SQL)
            _migrate(c)
        except Exception:
            c.close()
            raise
        _local.c = c
    return c

def journal_readable() -> bool:
    """Check the current journal without creating or migrating a database."""
    try:
        source = _DB_PATH.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(source, uri=True, timeout=0.25)) as connection:
            version, = connection.execute("PRAGMA user_version").fetchone()
            if version != SCHEMA_VERSION:
                return False
            connection.execute(
                "SELECT (SELECT id FROM violations LIMIT 1), (SELECT id FROM zone_visits LIMIT 1)"
            ).fetchone()
    except (OSError, sqlite3.Error):
        return False
    return True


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
