"""Persistent identities, authorization races and credential revocation.

Only synthetic account credentials and temporary configuration are used here.
"""
import copy
import json
import threading

import pytest
from pydantic import ValidationError

from backend.app import accounts, auth, config

TEST_PASSWORD = "Only-test_password#42"
NEW_PASSWORD = "Another-test_password#86"


@pytest.fixture(scope="module")
def initial_store():
    return accounts.build_initial_store([
        accounts.CreateIn(username=username, display_name=name, role=role, password=TEST_PASSWORD)
        for username, name, role in [
            ("manager_a", "Администратор А", "admin"),
            ("manager_b", "Администратор Б", "admin"),
            ("watcher_one", "Оператор 1", "operator"),
            ("reviewer_one", "Сотрудник 1", "inspector"),
        ]
    ])


@pytest.fixture
def managed(app_state, initial_store):
    raw = json.loads(app_state.config_path.read_bytes())
    raw["accounts"] = copy.deepcopy(initial_store)
    app_state.config_path.write_text(json.dumps(raw), encoding="utf-8")
    return app_state


def actor(username="manager_a"):
    return auth.decode(auth.issue_token(username))


def revision():
    return accounts.snapshot()[1]


def user(username):
    return auth.identity(username)


def update_payload(record, **changes):
    return accounts.UpdateIn(**{**{key: record[key] for key in ("display_name", "role", "enabled", "version")}, **changes})


def create_payload(username="watcher_two", **changes):
    return accounts.CreateIn(**dict(username=username, display_name="Другой оператор", role="operator",
                                   password=TEST_PASSWORD, **changes))


def test_directory_read_does_not_migrate_or_write(app_state):
    before = app_state.config_path.read_bytes()
    result, tag = accounts.snapshot()
    assert result["managed"] is False
    assert {item["username"] for item in result["users"]} == {"admin", "operator"}
    assert all(item["id"].startswith("legacy_") for item in result["users"])
    assert app_state.config_path.read_bytes() == before
    assert tag == config.raw_settings_snapshot()[1]


def test_first_write_hashes_legacy_credentials_and_preserves_sessions(app_state):
    old_admin, old_operator = auth.issue_token("admin"), auth.issue_token("operator")
    old_admin_identity = auth.identity("admin")
    result, _ = accounts.update(old_admin_identity["id"], update_payload(old_admin_identity, display_name="Первый администратор"),
                                revision(), auth.decode(old_admin))
    assert result["user"]["id"].startswith("usr_")
    assert result["user"]["id"] != old_admin_identity["id"]
    assert result["session_revoked"] is False
    assert accounts.snapshot()[0]["managed"] is True
    assert auth.decode(old_admin) is not None
    assert auth.decode(old_operator) is not None
    assert auth.verify("admin", "admin-test")
    assert auth.verify("operator", "operator-test")
    saved = app_state.config_path.read_text(encoding="utf-8")
    assert "admin-test" not in saved and "operator-test" not in saved
    assert len({item["id"] for item in config.raw_settings()["accounts"]["users"]}) == 2


def test_legacy_bridge_expires_and_reset_revokes_it(app_state, monkeypatch):
    token = auth.issue_token("admin")
    result, _ = accounts.create(create_payload(), revision(), auth.decode(token))
    assert auth.decode(token) is not None
    store = config.raw_settings()["accounts"]
    old = next(item for item in store["users"] if item["username"] == "admin")
    with monkeypatch.context() as clock:
        clock.setattr(auth.time, "time", lambda: old["legacy_session"]["until"] + 1)
        assert auth.decode(token) is None
    target = user("admin")
    accounts.reset_password(target["id"], accounts.PasswordResetIn(password=NEW_PASSWORD, version=target["version"]),
                            revision(), auth.decode(token))
    assert auth.decode(token) is None


def test_managed_auth_uses_arbitrary_login_roles_and_has_no_env_fallback(managed, monkeypatch):
    assert auth.verify(" WATCHER_ONE ", TEST_PASSWORD)
    assert auth.identity("watcher_one")["role"] == "operator"
    assert auth.decode(auth.issue_token("reviewer_one"))["role"] == "inspector"
    monkeypatch.setitem(auth.USERS, "admin", TEST_PASSWORD)
    assert not auth.verify("admin", TEST_PASSWORD)
    with pytest.raises(ValueError):
        auth.issue_token("admin")


def test_public_projection_never_contains_hashes_session_generations_or_audit(managed):
    public, _ = accounts.snapshot()
    expected = {"id", "username", "display_name", "role", "enabled", "version", "created_at", "updated_at"}
    assert all(set(item) == expected for item in public["users"])
    assert set(auth.identity("manager_a")) == expected
    serialized = json.dumps(public) + json.dumps(config.public_settings())
    for hidden in ("password", "session_version", "password_hash", "legacy_session", "audit", TEST_PASSWORD):
        assert hidden not in serialized


def test_hashes_use_strong_round_count_and_distinct_salts(initial_store):
    hashes = [item["password_hash"] for item in initial_store["users"]]
    assert len(set(hashes)) == len(hashes)
    assert all(value.startswith("pbkdf2_sha256$600000$") for value in hashes)
    assert accounts.verify_password(TEST_PASSWORD, hashes[0])
    assert not accounts.verify_password("wrong-test-password", hashes[0])
    assert not accounts.verify_password(TEST_PASSWORD, hashes[0].replace("600000", "1"))
    assert not accounts.verify_password(TEST_PASSWORD, hashes[0].replace("600000", "999999999999"))


@pytest.mark.parametrize("role", ["operator", "inspector", "admin"])
def test_multiple_users_per_role_are_independent(managed, role):
    payload = accounts.CreateIn(username="another_" + role, display_name="Ещё один сотрудник", role=role, password=TEST_PASSWORD)
    result, _ = accounts.create(payload, revision(), actor())
    assert result["user"]["role"] == role
    assert auth.verify(payload.username, TEST_PASSWORD)
    assert auth.decode(auth.issue_token(payload.username))["uid"] == result["user"]["id"]
    assert len([entry for entry in accounts.snapshot()[0]["users"] if entry["role"] == role]) >= 2


@pytest.mark.parametrize("username", ["watcher_one", "reviewer_one"])
def test_non_admin_cannot_mutate_directory(managed, username):
    token = actor(username)
    target = user("manager_b")
    original = managed.config_path.read_bytes()
    operations = [
        lambda: accounts.create(create_payload(), revision(), token),
        lambda: accounts.update(target["id"], update_payload(target, display_name="Переименование"), revision(), token),
        lambda: accounts.reset_password(target["id"], accounts.PasswordResetIn(password=NEW_PASSWORD, version=1), revision(), token),
        lambda: accounts.delete(target["id"], target["version"], revision(), token),
    ]
    for operation in operations:
        with pytest.raises(accounts.AccountError) as denied:
            operation()
        assert denied.value.status_code == 403
        assert managed.config_path.read_bytes() == original


@pytest.mark.parametrize("change", [{"role": "operator"}, {"enabled": False}])
def test_self_lockout_is_rejected_even_with_another_admin(managed, change):
    current = user("manager_a")
    with pytest.raises(accounts.AccountError, match="Другой администратор"):
        accounts.update(current["id"], update_payload(current, **change), revision(), actor())
    with pytest.raises(accounts.AccountError, match="Другой администратор"):
        accounts.delete(current["id"], current["version"], revision(), actor())


@pytest.mark.parametrize("operation", ["disable", "demote", "delete"])
def test_last_active_administrator_cannot_be_lost(managed, operation):
    second = user("manager_b")
    accounts.delete(second["id"], second["version"], revision(), actor())
    current = user("manager_a")
    with pytest.raises(accounts.AccountError) as denied:
        if operation == "delete":
            accounts.delete(current["id"], current["version"], revision(), actor())
        else:
            patch = {"enabled": False} if operation == "disable" else {"role": "inspector"}
            accounts.update(current["id"], update_payload(current, **patch), revision(), actor())
    assert denied.value.code == "last_admin"
    assert auth.verify("manager_a", TEST_PASSWORD)


@pytest.mark.parametrize("change", [{"role": "inspector"}, {"enabled": False}])
def test_permission_changes_revoke_target_sessions_immediately(managed, change):
    target = user("watcher_one")
    token = auth.issue_token("watcher_one")
    result, _ = accounts.update(target["id"], update_payload(target, **change), revision(), actor())
    assert auth.decode(token) is None
    assert result["user"]["version"] == target["version"] + 1
    assert result["session_revoked"] is False
    if change.get("enabled") is False:
        assert not auth.verify("watcher_one", TEST_PASSWORD)
        with pytest.raises(ValueError):
            auth.issue_token("watcher_one")
    else:
        assert auth.decode(auth.issue_token("watcher_one"))["role"] == "inspector"


def test_display_name_change_keeps_session_and_immutable_id(managed):
    target = user("watcher_one")
    token = auth.issue_token("watcher_one")
    result, _ = accounts.update(target["id"], update_payload(target, display_name="Новое имя"), revision(), actor())
    assert result["user"]["id"] == target["id"]
    assert result["user"]["username"] == target["username"]
    assert auth.decode(token) is not None


def test_reset_revokes_all_sessions_and_old_password_without_echo(managed):
    target = user("watcher_one")
    old_tokens = [auth.issue_token("watcher_one") for _ in range(2)]
    result, _ = accounts.reset_password(target["id"], accounts.PasswordResetIn(password=NEW_PASSWORD, version=1), revision(), actor())
    assert all(auth.decode(token) is None for token in old_tokens)
    assert not auth.verify("watcher_one", TEST_PASSWORD)
    assert auth.verify("watcher_one", NEW_PASSWORD)
    audit = config.raw_settings()["accounts"]["audit"][-1]
    assert audit["action"] == "password_reset"
    assert audit["actor"] == "manager_a" and audit["target"] == "watcher_one"
    assert "password_hash" not in json.dumps(audit)
    assert TEST_PASSWORD not in json.dumps(audit) and NEW_PASSWORD not in json.dumps(result)


def test_reset_during_login_cannot_issue_new_generation_with_old_password(managed):
    assert auth.verify("watcher_one", TEST_PASSWORD)
    target = user("watcher_one")
    accounts.reset_password(target["id"], accounts.PasswordResetIn(password=NEW_PASSWORD, version=1), revision(), actor())
    with pytest.raises(ValueError, match="Credentials changed"):
        auth.issue_token("watcher_one", password=TEST_PASSWORD)
    assert auth.decode(auth.issue_token("watcher_one", password=NEW_PASSWORD)) is not None


def test_self_password_change_requires_current_password_and_revokes_session(managed):
    claims = actor("watcher_one")
    before = managed.config_path.read_bytes()
    with pytest.raises(accounts.AccountError) as denied:
        accounts.change_password(accounts.PasswordChangeIn(current_password="wrong-password", new_password=NEW_PASSWORD, version=1),
                                 revision(), claims)
    assert denied.value.code == "current_password_invalid"
    assert managed.config_path.read_bytes() == before
    token = auth.issue_token("watcher_one")
    result, _ = accounts.change_password(accounts.PasswordChangeIn(current_password=TEST_PASSWORD, new_password=NEW_PASSWORD, version=1),
                                        revision(), claims)
    assert result["session_revoked"] is True
    assert auth.decode(token) is None
    assert auth.verify("watcher_one", NEW_PASSWORD)


def test_delete_rejects_old_session_and_permanently_reserves_login(managed):
    target = user("watcher_one")
    token = auth.issue_token("watcher_one")
    result, _ = accounts.delete(target["id"], 1, revision(), actor())
    assert result == {"deleted": target["id"]}
    assert auth.decode(token) is None
    assert auth.identity("watcher_one") is None
    with pytest.raises(accounts.AccountError) as conflict:
        accounts.create(create_payload(username="WATCHER_ONE"), revision(), actor())
    assert conflict.value.code == "username_reserved"
    raw = config.raw_settings()["accounts"]
    assert raw["deleted_usernames"] == ["watcher_one"]
    assert raw["audit"][-1]["target_id"] == target["id"]


def test_signed_claims_cannot_switch_id_role_or_generation(managed):
    claims = actor("watcher_one")
    for changes in ({"uid": user("manager_a")["id"]}, {"role": "admin"}, {"ver": "0" * 64}, {"uid": None}):
        assert auth.decode(auth._sign({**claims, **changes})) is None


def test_actor_demoted_after_route_authorization_cannot_write(managed):
    formerly_admin = actor("manager_b")
    target = user("manager_b")
    accounts.update(target["id"], update_payload(target, role="operator"), revision(), actor())
    before = managed.config_path.read_bytes()
    with pytest.raises(accounts.AccountError) as denied:
        accounts.create(create_payload(), revision(), formerly_admin)
    assert denied.value.status_code == 401
    assert managed.config_path.read_bytes() == before


def test_global_etag_and_per_user_version_each_prevent_lost_update(managed):
    target = user("watcher_one")
    old_revision = revision()
    accounts.update(target["id"], update_payload(target, display_name="Сохранённое имя"), old_revision, actor())
    before = managed.config_path.read_bytes()
    with pytest.raises(config.SettingsConflict):
        accounts.update(target["id"], update_payload(target, display_name="Устаревшее имя"), old_revision, actor())
    with pytest.raises(accounts.AccountError) as conflict:
        accounts.update(target["id"], update_payload(target, display_name="Устаревшее имя"), revision(), actor())
    assert conflict.value.code == "user_changed"
    assert managed.config_path.read_bytes() == before


def test_simultaneous_edits_have_exactly_one_winner(managed):
    target, tag, claims = user("watcher_one"), revision(), actor()
    barrier = threading.Barrier(2)
    results = []

    def edit(name):
        barrier.wait()
        try:
            accounts.update(target["id"], update_payload(target, display_name=name), tag, claims)
            results.append("saved")
        except config.SettingsConflict:
            results.append("conflict")

    threads = [threading.Thread(target=edit, args=(name,)) for name in ("Имя А", "Имя Б")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert sorted(results) == ["conflict", "saved"]
    assert user("watcher_one")["version"] == 2


@pytest.mark.parametrize("damage", ["empty", "null", "hash", "missing_admin", "duplicate_id", "duplicate_login", "missing_field"])
def test_corrupt_store_fails_closed_and_never_enables_legacy(managed, damage):
    raw = config.raw_settings()
    if damage == "empty":
        raw["accounts"]["users"] = []
    elif damage == "null":
        raw["accounts"] = None
    elif damage == "hash":
        raw["accounts"]["users"][0]["password_hash"] = "plaintext-must-not-be-accepted"
    elif damage == "missing_admin":
        for entry in raw["accounts"]["users"]:
            entry["role"] = "operator"
    elif damage == "duplicate_id":
        raw["accounts"]["users"][1]["id"] = raw["accounts"]["users"][0]["id"]
    elif damage == "duplicate_login":
        raw["accounts"]["users"][1]["username"] = raw["accounts"]["users"][0]["username"]
    else:
        del raw["accounts"]["deleted_usernames"]
    managed.config_path.write_text(json.dumps(raw), encoding="utf-8")
    assert not auth.verify("admin", "admin-test")
    assert not auth.verify("watcher_one", TEST_PASSWORD)
    with pytest.raises(accounts.AccountError):
        accounts.snapshot()


def test_production_managed_store_needs_secret_but_no_legacy_passwords(managed):
    env = {"ULYTAU_ENV": "production", "ULYTAU_SECRET": "strong-test-instance-key-for-production-12345",
           "ULYTAU_CONFIG": str(managed.config_path)}
    auth.validate_configuration(env)
    assert auth.verify("manager_a", TEST_PASSWORD)
    assert auth.decode(auth.issue_token("manager_a"))["role"] == "admin"
    with pytest.raises(ValueError, match="ULYTAU_SECRET"):
        auth.validate_configuration({**env, "ULYTAU_SECRET": "weak"})


def test_preflight_validates_explicit_config_path_not_imported_cache(app_state, initial_store, tmp_path):
    other = tmp_path / "another-instance.json"
    other.write_text(json.dumps({"accounts": initial_store}), encoding="utf-8")
    env = {"ULYTAU_ENV": "production", "ULYTAU_SECRET": "strong-test-instance-key-for-production-12345", "ULYTAU_CONFIG": str(other)}
    auth.validate_configuration(env)
    other.write_text(json.dumps({"accounts": None}), encoding="utf-8")
    with pytest.raises(accounts.AccountError):
        auth.validate_configuration(env)


def test_migrating_factory_defaults_does_not_bypass_production_guard(app_state, monkeypatch):
    monkeypatch.setitem(auth.USERS, "operator", auth.DEFAULT_PASSWORDS["operator"])
    accounts.create(create_payload(), revision(), actor("admin"))
    env = {"ULYTAU_ENV": "production", "ULYTAU_SECRET": "strong-test-instance-key-for-production-12345",
           "ULYTAU_CONFIG": str(app_state.config_path)}
    with pytest.raises(accounts.AccountError) as denied:
        auth.validate_configuration(env)
    assert denied.value.code == "accounts_default_password"
    target = user("operator")
    accounts.reset_password(target["id"], accounts.PasswordResetIn(password=NEW_PASSWORD, version=1), revision(), actor("admin"))
    auth.validate_configuration(env)


@pytest.mark.parametrize("changes", [{"username": "aa"}, {"username": "../admin"}, {"username": "1admin"},
                                    {"display_name": "ENV:SECRET"}, {"display_name": "x\ny"}, {"role": "superadmin"},
                                    {"enabled": "true"}, {"password": "short"}])
def test_account_input_rejects_invalid_fields_without_echo(changes):
    payload = dict(username="valid_user", display_name="Пользователь", role="operator", password=TEST_PASSWORD)
    payload.update(changes)
    with pytest.raises(ValidationError) as error:
        accounts.CreateIn(**payload)
    assert TEST_PASSWORD not in str(error.value)


def test_ten_character_password_is_accepted_and_model_repr_redacts():
    payload = accounts.CreateIn(username="valid_user", display_name="Пользователь", role="operator", password="Abcd!23456")
    assert payload.password.get_secret_value() == "Abcd!23456"
    assert "Abcd!23456" not in repr(payload)


def test_case_variants_share_login_throttle_bucket(managed):
    limiter = auth.LoginLimiter(account_limit=2, source_limit=20)
    assert not limiter.authenticate("source1", "WATCHER_ONE", "wrong-password")
    assert not limiter.authenticate("source2", " watcher_one ", "wrong-password")
    with pytest.raises(auth.LoginRateLimited):
        limiter.authenticate("source3", "Watcher_One", TEST_PASSWORD)
