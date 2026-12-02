import sqlite3

import pytest

from backend.app import db


def test_newer_database_is_refused_without_schema_changes(app_state):
    with sqlite3.connect(app_state.db_path) as connection:
        connection.execute('PRAGMA user_version=999')
        connection.execute('CREATE TABLE future_marker(value TEXT)')
    with pytest.raises(RuntimeError, match='newer'):
        db.conn()
    with sqlite3.connect(app_state.db_path) as connection:
        assert connection.execute('PRAGMA user_version').fetchone()[0] == 999
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('future_marker',)]


def test_version_seven_upgrade_keeps_existing_incident_receipts(app_state):
    connection = db.conn()
    with connection:
        connection.execute('DROP TABLE violation_alert_reads')
        connection.execute('PRAGMA user_version=7')
        connection.execute("INSERT INTO camera_incidents(id,camera_id,started_t,detected_t,reason) "
                           "VALUES(1,'CAM-01',1,2,'stream_interrupted')")
        connection.execute("INSERT INTO camera_incident_reads VALUES(1,'account',3)")
    connection.close()
    db._local.c = None

    upgraded = db.conn()
    assert upgraded.execute('PRAGMA user_version').fetchone()[0] == db.SCHEMA_VERSION
    assert upgraded.execute('SELECT count(*) FROM violation_alert_reads').fetchone()[0] == 0
    assert tuple(upgraded.execute('SELECT * FROM camera_incident_reads').fetchone()) == (1, 'account', 3)
