"""Version-2 history survives the recipient-aware queue migration."""
import sqlite3
import threading
from backend.app import db


def test_legacy_queue_migration_preserves_history_ids_and_autoincrement(app_state, monkeypatch):
    with sqlite3.connect(app_state.db_path) as c:
        c.executescript("""
            CREATE TABLE notification_jobs(
              id INTEGER PRIMARY KEY AUTOINCREMENT, source_table TEXT NOT NULL,
              source_id INTEGER NOT NULL, channel TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
              text TEXT NOT NULL, image_path TEXT NOT NULL DEFAULT '',
              next_attempt_t REAL NOT NULL, created_t REAL NOT NULL, updated_t REAL NOT NULL,
              last_error TEXT NOT NULL DEFAULT '', delivered_t REAL,
              UNIQUE(source_table,source_id,channel));
            INSERT INTO notification_jobs(id,source_table,source_id,channel,status,attempts,text,
              next_attempt_t,created_t,updated_t,delivered_t)
              VALUES(7,'violations',41,'telegram','delivered',2,'old event',10,11,12,12);
            INSERT INTO notification_jobs(id,source_table,source_id,channel,status,text,
              next_attempt_t,created_t,updated_t)
              VALUES(50,'violations',42,'telegram','pending','pending event',10,11,12);
            INSERT INTO notification_jobs(id,source_table,source_id,channel,text,
              next_attempt_t,created_t,updated_t)
              VALUES(100,'violations',99,'telegram','deleted event',10,11,12);
            DELETE FROM notification_jobs WHERE id=100;
            PRAGMA user_version=2;
        """)
    monkeypatch.setattr(db, '_local', threading.local())
    c=db.conn()
    rows=[dict(r) for r in c.execute('SELECT * FROM notification_jobs ORDER BY id')]
    assert [r['id'] for r in rows]==[7,50]
    assert rows[0]['status']=='delivered' and rows[0]['attempts']==2 and rows[0]['delivered_t']==12
    assert rows[1]['text']=='pending event'
    assert rows[1]['snapshot_version']==0 and rows[1]['recipient_target']==''
    assert c.execute('PRAGMA user_version').fetchone()[0]>=3
    with c:
        ids=[]
        for recipient in ['team-a','team-b']:
            ids.append(c.execute("INSERT INTO notification_jobs(source_table,source_id,channel,topic,recipient_key,"
                "text,next_attempt_t,created_t,updated_t) VALUES('violations',42,'telegram','violations',?,? ,10,11,12)",
                (recipient,'new event')).lastrowid)
    assert ids[0]>100 and ids[1]>ids[0]
    assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
