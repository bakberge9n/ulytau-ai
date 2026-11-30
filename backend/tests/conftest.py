"""All tests use disposable storage and cannot send external notifications."""
import json
import http.client
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app import auth, config, db
from backend.app.notify import channels


@pytest.fixture(autouse=True)
def app_state(tmp_path, monkeypatch):
    def blocked_external_https(*args, **kwargs):
        raise AssertionError("External HTTPS is forbidden in application tests")

    # Binding tests replace the wire with an explicit synthetic transport.
    # An accidental authenticated provider call must never leave the suite.
    monkeypatch.setattr(http.client, "HTTPSConnection", blocked_external_https)
    frames = tmp_path / "frames"
    frames.mkdir()
    cfg_path = tmp_path / "settings.json"
    source = Path(__file__).resolve().parents[2] / "config" / "settings.json"
    settings = json.loads(source.read_text(encoding="utf-8"))
    # Test geometry is explicit synthetic data, never shipped as an active
    # production zone in a fresh customer installation.
    settings["zones"] = json.loads((Path(__file__).parent / "fixtures/zones.json").read_text(encoding="utf-8"))
    settings["notifications"]["telegram_enabled"] = False
    settings["notifications"]["email_enabled"] = False
    cfg_path.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setenv("ULYTAU_FRAMES", str(frames))
    monkeypatch.setenv("ULYTAU_DB", str(tmp_path / "test.sqlite3"))
    monkeypatch.setenv("ULYTAU_CONFIG", str(cfg_path))
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "test.sqlite3")
    monkeypatch.setattr(db, "_local", threading.local())
    monkeypatch.setattr(config, "_CONFIG_PATH", cfg_path)
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(auth, "_SECRET", b"isolated-tests-not-a-production-secret")
    monkeypatch.setattr(auth, "USERS", {"operator": "operator-test", "admin": "admin-test"})
    monkeypatch.setattr(channels, "send_telegram", lambda *args, **kwargs: False)
    monkeypatch.setattr(channels, "send_email", lambda *args, **kwargs: False)
    monkeypatch.setattr(channels, "send_gmail", lambda *args, **kwargs: False, raising=False)
    monkeypatch.setattr(channels, "send_whatsapp", lambda *args, **kwargs: False, raising=False)
    yield SimpleNamespace(frames=frames, config_path=cfg_path, db_path=db._DB_PATH,
                          settings=settings)
    connection = getattr(db._local, "c", None)
    if connection is not None:
        connection.close()
