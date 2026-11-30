"""Private, persistent login accounts; separate from notification contacts.

The configuration is the durable store. Every write rechecks both the actor and
the target under the configuration compare-and-replace lock. Public projections
are explicit allowlists: credential material never enters responses or audit.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import time
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt, field_validator

from . import config

Role = Literal["operator", "inspector", "admin"]
ROLES = ("operator", "inspector", "admin")
MAX_USERS = 500
MAX_AUDIT = 500
MAX_TOMBSTONES = 10000
PASSWORD_ITERATIONS = 600_000
_USERNAME = re.compile(r"[a-z][a-z0-9_.-]{2,63}\Z")
_IDENTIFIER = re.compile(r"usr_[0-9a-f]{32}\Z")
_HASH = re.compile(r"pbkdf2_sha256\$600000\$([0-9a-f]{32})\$([0-9a-f]{64})\Z")
_PUBLIC_FIELDS = ("id", "username", "display_name", "role", "enabled", "version", "created_at", "updated_at")
_DISPLAY_NAMES = {"operator": "Оператор", "inspector": "Сотрудник по нарушениям", "admin": "Администратор"}


class AccountError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422):
        self.code, self.message = code, message
        self.status_code = self.status = status_code
        super().__init__(message)


def _invalid() -> AccountError:
    return AccountError("accounts_configuration_invalid", "Хранилище учётных записей содержит некорректные данные", 503)


def normalize_username(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите логин")
    value = value.strip().lower()
    if not _USERNAME.fullmatch(value):
        raise ValueError("Логин: 3–64 символа, первая латинская буква, затем буквы, цифры, _, . или -")
    return value


def _display_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Укажите имя пользователя")
    value = value.strip()
    if (not 1 <= len(value) <= 100 or value.startswith("ENV:")
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError("Имя: 1–100 символов без управляющих знаков")
    return value


def _password(value: SecretStr) -> SecretStr:
    secret = value.get_secret_value()
    if (not 10 <= len(secret) <= 1024 or any(char in secret for char in "\r\n\0")
            or any(0xD800 <= ord(char) <= 0xDFFF for char in secret)):
        raise ValueError("Пароль: 10–1024 символа без перевода строки и нулевого символа")
    from . import auth
    if secret in auth.DEFAULT_PASSWORDS.values():
        raise ValueError("Выберите пароль, отличный от заводского пароля разработки")
    return value


class AccountFields(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    display_name: str = Field(min_length=1, max_length=100)
    role: Role
    enabled: StrictBool = True

    @field_validator("display_name")
    @classmethod
    def valid_name(cls, value):
        return _display_name(value)


class CreateIn(AccountFields):
    username: str = Field(min_length=3, max_length=64)
    password: SecretStr = Field(repr=False)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value):
        return normalize_username(value)

    @field_validator("password")
    @classmethod
    def valid_password(cls, value):
        return _password(value)


class UpdateIn(AccountFields):
    version: StrictInt = Field(ge=1, le=2_147_483_647)


class PasswordResetIn(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    password: SecretStr = Field(repr=False)
    version: StrictInt = Field(ge=1, le=2_147_483_647)

    @field_validator("password")
    @classmethod
    def valid_password(cls, value):
        return _password(value)


class PasswordChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    current_password: SecretStr = Field(repr=False)
    new_password: SecretStr = Field(repr=False)
    version: StrictInt = Field(ge=1, le=2_147_483_647)

    @field_validator("current_password")
    @classmethod
    def current_password_bounded(cls, value):
        # Legacy development passwords may be shorter than the new-user policy.
        password = value.get_secret_value()
        if not 1 <= len(password) <= 1024 or any(0xD800 <= ord(char) <= 0xDFFF for char in password):
            raise ValueError("Укажите текущий пароль")
        return value

    @field_validator("new_password")
    @classmethod
    def valid_password(cls, value):
        return _password(value)


def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256, 600k rounds and a unique 128-bit random salt.

    Length policy belongs to input models; migration deliberately preserves
    existing credentials until the administrator resets them.
    """
    if not isinstance(password, str) or not 1 <= len(password) <= 1024:
        raise ValueError("Invalid password")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    if not isinstance(password, str) or not 1 <= len(password) <= 1024:
        return False
    match = _HASH.fullmatch(encoded) if isinstance(encoded, str) else None
    if match is None:
        return False
    try:
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(match[1]), PASSWORD_ITERATIONS)
        return hmac.compare_digest(actual, bytes.fromhex(match[2]))
    except (UnicodeError, ValueError):
        return False


def dummy_password_check(password: str) -> None:
    """Spend the same KDF work on unknown/disabled managed accounts."""
    verify_password(password, "pbkdf2_sha256$600000$" + "0" * 32 + "$" + "0" * 64)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _valid_timestamp(value) -> bool:
    if not isinstance(value, str) or len(value) > 32 or not value.endswith("Z"):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def public_user(user: dict) -> dict:
    return {field: copy.deepcopy(user[field]) for field in _PUBLIC_FIELDS}


def _legacy_users() -> list[dict]:
    # Delayed import avoids the auth -> accounts -> auth initialization cycle.
    from . import auth
    return [{"id": "legacy_" + username, "username": username,
             "display_name": _DISPLAY_NAMES[role], "role": role, "enabled": True,
             "version": 1, "created_at": None, "updated_at": None,
             "session_version": auth._legacy_credential_version(username), "legacy": True}
            for username, role in auth.ROLES.items() if role in ROLES and auth.USERS.get(username)]


def _stored_user(item: dict) -> dict:
    try:
        if not isinstance(item, dict):
            raise ValueError()
        fields = UpdateIn.model_validate({key: item[key] for key in ("display_name", "role", "enabled", "version")})
        if fields.display_name != item["display_name"] or normalize_username(item["username"]) != item["username"]:
            raise ValueError()
        if not isinstance(item["id"], str) or not _IDENTIFIER.fullmatch(item["id"]):
            raise ValueError()
        if not isinstance(item["session_version"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["session_version"]):
            raise ValueError()
        if not isinstance(item["password_hash"], str) or not _HASH.fullmatch(item["password_hash"]):
            raise ValueError()
        if not all(_valid_timestamp(item[key]) for key in ("created_at", "updated_at")):
            raise ValueError()
        expected = set(_PUBLIC_FIELDS) | {"session_version", "password_hash", "legacy_session", "legacy_id", "legacy_password_needs_reset"}
        if set(item) - expected:
            raise ValueError()
        legacy_id = item.get("legacy_id")
        if legacy_id is not None and legacy_id != "legacy_" + item["username"]:
            raise ValueError()
        if "legacy_password_needs_reset" in item and (type(item["legacy_password_needs_reset"]) is not bool or not legacy_id):
            raise ValueError()
        bridge = item.get("legacy_session")
        if bridge is not None:
            if (not isinstance(bridge, dict) or set(bridge) != {"id", "version", "until"}
                    or legacy_id is None
                    or bridge["id"] != legacy_id or not isinstance(bridge["version"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", bridge["version"])
                    or type(bridge["until"]) is not int or bridge["until"] < 1):
                raise ValueError()
        return copy.deepcopy(item)
    except (ValueError, TypeError, KeyError):
        raise _invalid() from None


def _store(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        raise _invalid()
    if "accounts" not in raw:
        return None
    store = raw["accounts"]
    if (not isinstance(store, dict) or set(store) != {"version", "users", "deleted_usernames", "audit"}
            or type(store.get("version")) is not int or store["version"] != 1
            or not isinstance(store.get("users"), list) or not 1 <= len(store["users"]) <= MAX_USERS
            or not isinstance(store.get("deleted_usernames"), list) or len(store["deleted_usernames"]) > MAX_TOMBSTONES
            or not isinstance(store.get("audit"), list) or len(store["audit"]) > MAX_AUDIT):
        raise _invalid()
    users = [_stored_user(item) for item in store["users"]]
    ids, names = [user["id"] for user in users], [user["username"] for user in users]
    deleted = store["deleted_usernames"]
    try:
        if (len(set(ids)) != len(ids) or len(set(names)) != len(names)
                or any(normalize_username(name) != name for name in deleted)
                or len(set(deleted)) != len(deleted) or set(names) & set(deleted)
                or not any(user["enabled"] and user["role"] == "admin" for user in users)):
            raise ValueError()
        for event in store["audit"]:
            if (not isinstance(event, dict) or set(event) != {"at", "action", "actor_id", "actor", "target_id", "target"}
                    or not _valid_timestamp(event["at"])
                    or event["action"] not in {"create", "update", "password_reset", "password_change", "delete"}
                    or not all(isinstance(event[key], str) and 1 <= len(event[key]) <= 100
                               for key in ("actor_id", "actor", "target_id", "target"))):
                raise ValueError()
    except (TypeError, ValueError):
        raise _invalid() from None
    return {"version": 1, "users": users, "deleted_usernames": list(deleted), "audit": copy.deepcopy(store["audit"])}


def configuration_managed(raw: dict) -> bool:
    """Validate the store (including an active admin), returning its presence."""
    return _store(raw) is not None


def validate_store_path(path: str | Path) -> bool:
    """Preflight the exact supplied instance path, never the module cache."""
    try:
        raw = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        raise _invalid() from None
    managed = configuration_managed(raw)
    if managed and any(user["enabled"] and user.get("legacy_password_needs_reset") for user in raw["accounts"]["users"]):
        raise AccountError("accounts_default_password", "Перед production-запуском замените перенесённые заводские пароли разработки", 503)
    return managed


def users_from_raw(raw: dict) -> list[dict]:
    store = _store(raw)
    return store["users"] if store is not None else _legacy_users()


def lookup(username: str, *, raw: dict | None = None) -> dict | None:
    try:
        normalized = normalize_username(username)
    except (ValueError, TypeError):
        return None
    users = users_from_raw(config.raw_settings() if raw is None else raw)
    return next((user for user in users if user["username"] == normalized), None)


def snapshot() -> tuple[dict, str]:
    raw, revision = config.raw_settings_snapshot()
    users = users_from_raw(raw)
    return {"users": [public_user(user) for user in users], "managed": "accounts" in raw,
            "roles": list(ROLES), "max_users": MAX_USERS}, revision


def _new_user(payload: CreateIn, encoded: str | None = None) -> dict:
    stamp = _now()
    return {"id": "usr_" + uuid.uuid4().hex, "username": payload.username,
            "display_name": payload.display_name, "role": payload.role, "enabled": payload.enabled,
            "version": 1, "created_at": stamp, "updated_at": stamp,
            "session_version": secrets.token_hex(32),
            "password_hash": encoded or hash_password(payload.password.get_secret_value())}


def build_initial_store(users: list[CreateIn]) -> dict:
    """Trusted offline bootstrap only. Returns private data; never writes it."""
    if not isinstance(users, list) or not 1 <= len(users) <= MAX_USERS:
        raise AccountError("accounts_capacity", "Укажите от 1 до 500 пользователей")
    parsed = [CreateIn.model_validate(user) for user in users]
    if len({user.username for user in parsed}) != len(parsed):
        raise AccountError("username_exists", "Логин уже занят", 409)
    if not any(user.role == "admin" and user.enabled for user in parsed):
        raise AccountError("last_admin", "Нужен хотя бы один активный администратор", 409)
    result = {"version": 1, "users": [_new_user(user) for user in parsed], "deleted_usernames": [], "audit": []}
    _store({"accounts": result})
    return result


def _materialize(raw: dict) -> dict:
    existing = _store(raw)
    if existing is not None:
        return existing
    from . import auth
    users = []
    for old in _legacy_users():
        stamp = _now()
        users.append({**public_user(old), "id": "usr_" + uuid.uuid4().hex,
                      "created_at": stamp, "updated_at": stamp,
                      "password_hash": hash_password(auth.USERS[old["username"]]),
                      "session_version": secrets.token_hex(32), "legacy_id": old["id"],
                      "legacy_password_needs_reset": auth.USERS[old["username"]] in auth.DEFAULT_PASSWORDS.values(),
                      "legacy_session": {"id": old["id"], "version": old["session_version"],
                                         "until": int(time.time()) + auth.SESSION_SECONDS + 30}})
    result = {"version": 1, "users": users, "deleted_usernames": [], "audit": []}
    _store({"accounts": result})
    return result


def _actor(raw: dict, actor: dict, *, administrator: bool = True) -> dict:
    from . import auth
    if not isinstance(actor, dict):
        raise AccountError("session_invalid", "Войдите в систему заново", 401)
    user = lookup(actor.get("sub"), raw=raw)
    if user is None or not auth.claims_current(actor, user):
        raise AccountError("session_invalid", "Войдите в систему заново", 401)
    if administrator and user["role"] != "admin":
        raise AccountError("admin_required", "Доступно только администратору", 403)
    return user


def _target(store: dict, identifier: str, version: int) -> dict:
    user = next((item for item in store["users"] if item["id"] == identifier or item.get("legacy_id") == identifier), None)
    if user is None:
        raise AccountError("user_not_found", "Пользователь не найден", 404)
    if type(version) is not int or user["version"] != version:
        raise AccountError("user_changed", "Пользователь уже изменён. Обновите данные", 409)
    return user


def _same_person(left: dict, right: dict) -> bool:
    # Usernames are immutable and never reused. This also spans migration.
    return left["username"] == right["username"]


def _change_version(user: dict, *, revoke: bool = False) -> None:
    user["version"] += 1
    user["updated_at"] = _now()
    if revoke:
        user["session_version"] = secrets.token_hex(32)
        user.pop("legacy_session", None)


def revoke_restored_sessions(raw: dict) -> int:
    """Trusted offline restore: keep account identities/hashes, retire sessions.

    No disk access and no authentication bypass endpoint. The restore tool calls
    this only after verifying the backup configuration checksum.
    """
    store = _store(raw)
    if store is None:
        return 0
    for user in store["users"]:
        _change_version(user, revoke=True)
    _persist(raw, store)
    return len(store["users"])


def _audit(store: dict, action: str, actor: dict, target: dict) -> None:
    # Resolve a migrated actor's stable ID; only allowlisted identity metadata.
    actor = next((user for user in store["users"] if user["username"] == actor["username"]), actor)
    event = {"at": _now(), "action": action, "actor_id": actor["id"], "actor": actor["username"],
             "target_id": target["id"], "target": target["username"]}
    store["audit"] = (store["audit"] + [event])[-MAX_AUDIT:]


def _persist(raw: dict, store: dict) -> None:
    _store({"accounts": store})
    raw["accounts"] = store


def create(payload: CreateIn, expected_revision: str, actor: dict) -> tuple[dict, str]:
    payload = CreateIn.model_validate(payload)
    encoded = hash_password(payload.password.get_secret_value())

    def change(raw):
        current = _actor(raw, actor)
        store = _materialize(raw)
        if len(store["users"]) >= MAX_USERS:
            raise AccountError("accounts_capacity", "Допускается до 500 пользователей", 409)
        if payload.username in store["deleted_usernames"]:
            raise AccountError("username_reserved", "Этот логин сохранён за удалённой учётной записью. Выберите новый", 409)
        if any(user["username"] == payload.username for user in store["users"]):
            raise AccountError("username_exists", "Логин уже занят", 409)
        user = _new_user(payload, encoded)
        store["users"].append(user)
        _audit(store, "create", current, user)
        _persist(raw, store)
        return {"user": public_user(user), "session_revoked": False}

    return config.mutate_raw_settings(change, expected_revision)


def _protect_administrator(store: dict, current: dict, target: dict, *, role: str, enabled: bool, deleting=False) -> None:
    removes_admin = target["role"] == "admin" and target["enabled"] and (deleting or role != "admin" or not enabled)
    if removes_admin and sum(user["role"] == "admin" and user["enabled"] for user in store["users"]) <= 1:
        raise AccountError("last_admin", "Нельзя удалить, отключить или понизить последнего активного администратора", 409)
    if _same_person(current, target) and (deleting or role != target["role"] or not enabled):
        raise AccountError("self_lockout", "Другой администратор должен изменить вашу роль или отключить вашу учётную запись", 409)


def update(identifier: str, payload: UpdateIn, expected_revision: str, actor: dict) -> tuple[dict, str]:
    payload = UpdateIn.model_validate(payload)

    def change(raw):
        current = _actor(raw, actor)
        store = _materialize(raw)
        user = _target(store, identifier, payload.version)
        _protect_administrator(store, current, user, role=payload.role, enabled=payload.enabled)
        if payload.enabled and not user["enabled"] and user.get("legacy_password_needs_reset"):
            raise AccountError("password_reset_required", "Перед включением замените заводской пароль этой учётной записи", 409)
        revoke = user["role"] != payload.role or user["enabled"] != payload.enabled
        user.update(display_name=payload.display_name, role=payload.role, enabled=payload.enabled)
        _change_version(user, revoke=revoke)
        _audit(store, "update", current, user)
        _persist(raw, store)
        return {"user": public_user(user), "session_revoked": revoke and _same_person(current, user)}

    return config.mutate_raw_settings(change, expected_revision)


def reset_password(identifier: str, payload: PasswordResetIn, expected_revision: str, actor: dict) -> tuple[dict, str]:
    payload = PasswordResetIn.model_validate(payload)
    encoded = hash_password(payload.password.get_secret_value())

    def change(raw):
        current = _actor(raw, actor)
        store = _materialize(raw)
        user = _target(store, identifier, payload.version)
        user["password_hash"] = encoded
        user.pop("legacy_password_needs_reset", None)
        _change_version(user, revoke=True)
        _audit(store, "password_reset", current, user)
        _persist(raw, store)
        return {"user": public_user(user), "session_revoked": _same_person(current, user)}

    return config.mutate_raw_settings(change, expected_revision)


def delete(identifier: str, version: int, expected_revision: str, actor: dict) -> tuple[dict, str]:
    def change(raw):
        current = _actor(raw, actor)
        store = _materialize(raw)
        user = _target(store, identifier, version)
        _protect_administrator(store, current, user, role=user["role"], enabled=False, deleting=True)
        if len(store["deleted_usernames"]) >= MAX_TOMBSTONES:
            raise AccountError("accounts_history_capacity", "Достигнут предел истории удалённых учётных записей", 409)
        store["users"] = [item for item in store["users"] if item["id"] != user["id"]]
        store["deleted_usernames"].append(user["username"])
        _audit(store, "delete", current, user)
        _persist(raw, store)
        return {"deleted": user["id"]}

    return config.mutate_raw_settings(change, expected_revision)


def change_password(payload: PasswordChangeIn, expected_revision: str, actor: dict) -> tuple[dict, str]:
    payload = PasswordChangeIn.model_validate(payload)
    encoded = hash_password(payload.new_password.get_secret_value())

    def change(raw):
        current = _actor(raw, actor, administrator=False)
        if current["version"] != payload.version:
            raise AccountError("user_changed", "Учётная запись уже изменена. Обновите данные", 409)
        if current.get("legacy"):
            from . import auth
            expected = auth.USERS.get(current["username"], "")
            valid = hmac.compare_digest(hashlib.sha256(expected.encode()).digest(),
                                        hashlib.sha256(payload.current_password.get_secret_value().encode()).digest())
        else:
            valid = verify_password(payload.current_password.get_secret_value(), current["password_hash"])
        if not valid:
            raise AccountError("current_password_invalid", "Текущий пароль неверен", 403)
        store = _materialize(raw)
        user = next(item for item in store["users"] if item["username"] == current["username"])
        user["password_hash"] = encoded
        user.pop("legacy_password_needs_reset", None)
        _change_version(user, revoke=True)
        _audit(store, "password_change", current, user)
        _persist(raw, store)
        return {"user": public_user(user), "session_revoked": True}

    return config.mutate_raw_settings(change, expected_revision)
