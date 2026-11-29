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
