"""Security regressions: local identities, invalid claims, setup and throttling."""
import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app import auth


def altered_claims(**overrides):
    body = auth.issue_token("operator").split(".")[0]
    payload = json.loads(base64.urlsafe_b64decode(body))
    payload.update(overrides)
    return auth._sign(payload)


def test_signed_token_cannot_claim_a_different_role():
    token = altered_claims(role="admin")
    assert auth.decode(token) is None


def test_signed_token_for_unknown_user_is_rejected():
    token = altered_claims(sub="deleted-user")
    assert auth.decode(token) is None


@pytest.mark.parametrize("expires", [True, "2000000000", float("nan"), float("inf"), None])
def test_invalid_expiry_claims_are_rejected(expires):
    token = altered_claims(exp=expires)
    assert auth.decode(token) is None


def test_expiry_is_exclusive(monkeypatch):
    monkeypatch.setattr(auth.time, "time", lambda: 100)
    token = altered_claims(exp=100)
    assert auth.decode(token) is None


def test_valid_session_round_trip_and_password_rotation(monkeypatch):
    token = auth.issue_token("operator")
    assert auth.decode(token)["role"] == "operator"
    monkeypatch.setitem(auth.USERS, "operator", "rotated-test-password")
    assert auth.decode(token) is None


def test_unknown_user_cannot_receive_a_token():
    with pytest.raises(ValueError):
        auth.issue_token("deleted-user")


def test_signed_future_issued_or_overlong_session_is_rejected(monkeypatch):
    monkeypatch.setattr(auth.time, "time", lambda: 100)
    assert auth.decode(altered_claims(iat=131)) is None
    assert auth.decode(altered_claims(exp=100 + auth.SESSION_SECONDS + 1)) is None


def test_tampered_or_malformed_session_is_rejected():
    token = auth.issue_token("operator")
    assert auth.decode(token + "0") is None
    assert auth.decode("x" * 4097) is None
    assert auth.decode("...") is None


def production_env():
    return {
        "ULYTAU_ENV": "production",
        "ULYTAU_SECRET": "test-only-signing-secret-with-more-than-32-characters",
        "ULYTAU_OPERATOR_PW": "operator-long-test-password",
        "ULYTAU_ADMIN_PW": "admin-long-test-password",
        "ULYTAU_INSPECTOR_PW": "inspector-long-test-password",
    }


def test_production_requires_explicit_secrets():
    with pytest.raises(ValueError, match="ULYTAU_SECRET"):
        auth.validate_configuration({"ULYTAU_ENV": "production"})


@pytest.mark.parametrize("field,bad_value", [
    ("ULYTAU_SECRET", "change-me-in-production"),
    ("ULYTAU_OPERATOR_PW", "ulytau2026"),
    ("ULYTAU_ADMIN_PW", "admin2026"),
    ("ULYTAU_INSPECTOR_PW", ""),
    ("ULYTAU_OPERATOR_PW", "x" * 16),
])
def test_weak_production_credentials_are_rejected(field, bad_value):
    env = production_env()
    env[field] = bad_value
    with pytest.raises(ValueError, match=field):
        auth.validate_configuration(env)


def test_production_passwords_are_distinct():
    env = production_env()
    env["ULYTAU_INSPECTOR_PW"] = env["ULYTAU_OPERATOR_PW"]
    with pytest.raises(ValueError, match="distinct"):
        auth.validate_configuration(env)


def test_production_validation_loads_exact_credentials(monkeypatch):
    env = production_env()
    auth.validate_configuration(env)
    assert auth.verify("operator", env["ULYTAU_OPERATOR_PW"])
    assert not auth.verify("operator", "ulytau2026")
    assert auth._SECRET == env["ULYTAU_SECRET"].encode()


@pytest.mark.parametrize("mode", ["", "prod", "test", "staging"])
def test_unknown_environment_mode_is_rejected(mode):
    with pytest.raises(ValueError, match="ULYTAU_ENV"):
        auth.validate_configuration({"ULYTAU_ENV": mode})


def test_login_limiter_blocks_repeated_failures_and_expires():
    now = [0.0]
    limiter = auth.LoginLimiter(account_limit=3, source_limit=5,
                                window_seconds=60, clock=lambda: now[0])
    for _ in range(3):
        assert not limiter.authenticate("source-A", "operator", "wrong")
    with pytest.raises(auth.LoginRateLimited) as limited:
        limiter.authenticate("source-B", "operator", "operator-test")
    assert limited.value.retry_after == 60
    now[0] = 60
    assert limiter.authenticate("source-B", "operator", "operator-test")


def test_login_limiter_blocks_username_spraying_per_source():
    limiter = auth.LoginLimiter(account_limit=3, source_limit=4, window_seconds=60)
    for i in range(4):
        assert not limiter.authenticate("source", f"unknown-{i}", "wrong")
    with pytest.raises(auth.LoginRateLimited):
        limiter.authenticate("source", "operator", "operator-test")


def test_login_limiter_success_does_not_erase_source_failures():
    limiter = auth.LoginLimiter(account_limit=5, source_limit=3, window_seconds=60)
    assert not limiter.authenticate("source", "operator", "wrong")
    assert limiter.authenticate("source", "operator", "operator-test")
    assert not limiter.authenticate("source", "unknown-1", "wrong")
    assert not limiter.authenticate("source", "unknown-2", "wrong")
    with pytest.raises(auth.LoginRateLimited):
        limiter.authenticate("source", "operator", "operator-test")


def test_limiter_has_bounded_storage_and_does_not_evict_active_limits():
    limiter = auth.LoginLimiter(account_limit=10, source_limit=10,
                                window_seconds=60, max_keys=4)
    assert not limiter.authenticate("a", "u1", "wrong")
    assert not limiter.authenticate("b", "u2", "wrong")
    with pytest.raises(auth.LoginRateLimited):
        limiter.authenticate("c", "u3", "wrong")
    assert len(limiter._buckets) <= 4
    assert "u1" not in repr(limiter._buckets)


def test_bootstrap_creates_private_unique_credentials_without_printing_them(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "init_instance.py"
    args = [sys.executable, str(script), "--directory", str(tmp_path)]
    result = subprocess.run(args, capture_output=True, text=True, check=True)
    path = tmp_path / ".env"
    data = dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#"))
    auth.validate_configuration(data)
    for key in ("ULYTAU_SECRET", "ULYTAU_OPERATOR_PW", "ULYTAU_ADMIN_PW", "ULYTAU_INSPECTOR_PW"):
        assert data[key] not in result.stdout + result.stderr
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (tmp_path / "data" / "frames").is_dir()
    assert (tmp_path / "data" / "runtime").is_dir()
    assert json.loads((tmp_path / "config" / "settings.json").read_text(encoding="utf-8"))["notifications"]["telegram_enabled"] is False
    before = path.read_bytes()
    repeated = subprocess.run(args, capture_output=True, text=True)
    assert repeated.returncode != 0
    assert path.read_bytes() == before


@pytest.mark.parametrize("url", ["https://user:secret@example.test", "javascript:alert(1)",
                                "http://example.test/?token=secret", "https://example.test/#fragment"])
def test_bootstrap_rejects_unsafe_public_url_before_writing(tmp_path, url):
    script = Path(__file__).resolve().parents[2] / "scripts" / "init_instance.py"
    result = subprocess.run([sys.executable, str(script), "--directory", str(tmp_path),
                             "--public-url", url], capture_output=True, text=True)
    assert result.returncode != 0
    assert not (tmp_path / ".env").exists()


def test_bootstrap_preserves_existing_configuration(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "init_instance.py"
    config_path = tmp_path / "config" / "settings.json"
    config_path.parent.mkdir()
    original = '{"existing": "локальная конфигурация", "zones": [{"id": "measured-local-zone"}]}\n'
    config_path.write_text(original, encoding="utf-8")
    subprocess.run([sys.executable, str(script), "--directory", str(tmp_path)],
                   capture_output=True, text=True, check=True)
    assert config_path.read_text(encoding="utf-8") == original


def test_bootstrap_new_copy_does_not_inherit_template_polygons(tmp_path, monkeypatch):
    from scripts import init_instance
    template = tmp_path / "template"
    (template / "config").mkdir(parents=True)
    original = {"zones": [{"id": "unmeasured-demo-zone"}],
                "notifications": {"telegram_enabled": True, "email_enabled": True,
                                  "gmail_enabled": True, "whatsapp_enabled": True}}
    (template / "config/settings.json").write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(init_instance, "PROJECT_ROOT", template)
    instance = tmp_path / "instance"
    init_instance.initialize(instance, "http://127.0.0.1:8000")
    created = json.loads((instance / "config/settings.json").read_text(encoding="utf-8"))
    assert created["zones"] == []
    assert created["notifications"] == {"telegram_enabled": False, "email_enabled": False,
                                        "gmail_enabled": False, "whatsapp_enabled": False}
    assert json.loads((template / "config/settings.json").read_text(encoding="utf-8")) == original


def test_bootstrap_refuses_env_symlink(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "init_instance.py"
    target = tmp_path / "outside-secret"
    target.write_text("existing secret file")
    (tmp_path / ".env").symlink_to(target)
    result = subprocess.run([sys.executable, str(script), "--directory", str(tmp_path)],
                             capture_output=True, text=True)
    assert result.returncode != 0
    assert target.read_text() == "existing secret file"
