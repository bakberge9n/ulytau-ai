from __future__ import annotations
import copy
from contextlib import contextmanager
import hashlib
import json, os, threading, tempfile, time
import re
from pathlib import Path
from typing import Callable, TypeVar
from urllib.parse import urlsplit

_MutationResult = TypeVar('_MutationResult')

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_PATH = Path(os.environ.get(
    "ULYTAU_CONFIG",
    PROJECT_ROOT / "config" / "settings.json",
))
_lock = threading.Lock()
_cache: dict | None = None

def _resolve_env(obj):
    if isinstance(obj, dict):
        return {k: _resolve_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env(v) for v in obj]
    if isinstance(obj, str) and obj.startswith("ENV:"):
        return os.environ.get(obj[4:], "")
    return obj

def load(force: bool = False) -> dict:
    global _cache
    with _lock:
        if _cache is None or force:
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                _cache = _resolve_env(json.load(f))
    return _cache


def load_snapshot() -> tuple[dict, dict]:
    """Return resolved values and the exact raw snapshot which produced them."""
    global _cache
    with _lock:
        raw = json.loads(_CONFIG_PATH.read_bytes())
        _cache = _resolve_env(copy.deepcopy(raw))
        return _cache, raw

def save(cfg: dict) -> None:
    with _lock, _writer_guard():
        _write_locked(cfg)


@contextmanager
def _writer_guard():
    """Serialize compare-and-replace across API processes, including Windows."""
    path = _CONFIG_PATH.parent / '.settings.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'0')
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            raise SettingsConflict('Настройки изменяются другой сессией. Обновите данные и повторите') from None
        yield
    finally:
        if locked:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def raw_settings() -> dict:
    """Snapshot without ENV expansion; safe for public metadata/routing validation."""
    return raw_settings_snapshot()[0]


def raw_settings_snapshot() -> tuple[dict, str]:
    with _lock:
        raw = _CONFIG_PATH.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _write_locked(cfg: dict) -> None:
    """Replace a complete configuration atomically, while holding _lock."""
    global _cache
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=_CONFIG_PATH.parent,
                                         prefix=".settings-", delete=False) as f:
            temporary = f.name
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, _CONFIG_PATH)
        _cache = _resolve_env(copy.deepcopy(cfg))
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


PUBLIC_FIELDS = {
    "cameras": ("id", "address", "role", "fps_process", "enabled", "monitoring_enabled",
                "maintenance", "latitude", "longitude"),
    "zones": ("id", "name", "kind", "camera_id", "polygon", "threshold_n_sec"),
    "yellow_line": ("threshold_n_sec", "cure_sec", "motion_px_threshold"),
    "parking": ("free_minutes", "tariff_per_hour", "accelerated_time_factor"),
    "monitoring": ("enabled", "stale_after_sec", "failure_after_sec", "startup_grace_sec", "recovery_after_sec"),
}

YELLOW_POLICY_DEFAULTS = {"threshold_n_sec": 120, "cure_sec": 60, "motion_px_threshold": 6}


def effective_yellow_policy(raw: dict, camera: dict) -> dict:
    global_policy = raw.get("yellow_line", {})
    local_policy = camera.get("yellow_policy", {}) if camera.get("role") == "yellow_line" else {}
    return {key: local_policy.get(key, global_policy.get(key, default))
            for key, default in YELLOW_POLICY_DEFAULTS.items()}


def save_camera_yellow_policy(camera_id: str, override: dict, expected_revision: str, actor: str):
    def change(raw):
        camera = next((item for item in raw.get("cameras", []) if item["id"] == camera_id), None)
        if camera is None:
            raise KeyError(camera_id)
        if camera.get("role") != "yellow_line":
            raise ValueError("Индивидуальные пороги доступны для камер жёлтой линии")
        previous = camera.get("yellow_policy", {})
        before = effective_yellow_policy(raw, camera)
        if override != previous:
            history = raw.setdefault("yellow_policy_history", {}).setdefault(camera_id, [])
            history.append({"before": previous, "after": override, "actor": actor, "saved_t": time.time()})
            del history[:-20]
            if override:
                camera["yellow_policy"] = override
            else:
                camera.pop("yellow_policy", None)
        effective = effective_yellow_policy(raw, camera)
        return {"overrides": override, "effective": effective, "worker_restart_required": before != effective}

    return mutate_raw_settings(change, expected_revision)


def public_settings(*, raw: dict | None = None) -> dict:
    return public_settings_snapshot()[0] if raw is None else _public_settings(raw)


def public_settings_snapshot() -> tuple[dict, str]:
    """Only operator-facing fields; never return resolved secrets or RTSP URLs."""
    # Read raw values: even a misplaced ENV: reference in a public field must
    # never turn this endpoint into an environment-variable disclosure API.
    with _lock:
        raw = _CONFIG_PATH.read_bytes()
        cfg = json.loads(raw)
    return _public_settings(cfg), hashlib.sha256(raw).hexdigest()


def _public_settings(cfg: dict) -> dict:
    result = {}
    for section, fields in PUBLIC_FIELDS.items():
        if section in ("cameras", "zones"):
            result[section] = [
                {key: copy.deepcopy(row[key]) for key in fields if key in row}
                for row in cfg.get(section, [])
            ]
        else:
            result[section] = {
                key: copy.deepcopy(cfg.get(section, {})[key])
                for key in fields if key in cfg.get(section, {})
            }
    return result


class SettingsConflict(ValueError):
    pass


def mutate_raw_settings(change: Callable[[dict], _MutationResult],
                        expected_revision: str) -> tuple[_MutationResult, str]:
    """Compare, mutate and replace one raw snapshot under the writer lock.

    The internal callback must use the supplied snapshot rather than reading
    configuration again. A rejected mutation leaves the original file intact.
    No environment values are expanded into persisted recipient metadata.
    """
    with _lock, _writer_guard():
        original = _CONFIG_PATH.read_bytes()
        if hashlib.sha256(original).hexdigest() != expected_revision:
            raise SettingsConflict('Настройки изменились. Обновите данные перед сохранением')
        raw = json.loads(original)
        result = change(raw)
        _write_locked(raw)
        return result, hashlib.sha256(_CONFIG_PATH.read_bytes()).hexdigest()


def save_public_settings(patch: dict, expected_revision: str | None = None,
                         actor: str = 'configuration') -> str:
    """Merge validated public fields into RAW config, preserving ENV references."""
    def reject_env_references(value):
        if isinstance(value, str) and value.startswith("ENV:"):
            raise ValueError("Ссылки ENV: недопустимы в публичных настройках")
        if isinstance(value, dict):
            for item in value.values():
                reject_env_references(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                reject_env_references(item)
    reject_env_references(patch)
    with _lock, _writer_guard():
        original = _CONFIG_PATH.read_bytes()
        if expected_revision is not None and hashlib.sha256(original).hexdigest() != expected_revision:
            raise SettingsConflict("Настройки изменились в другой сессии. Обновите данные перед сохранением")
        raw = json.loads(original)
        original_ids = {cam['id'] for cam in raw.get('cameras', [])}
        previous_zones = raw.get("zones", [])
        for section, value in patch.items():
            if section not in PUBLIC_FIELDS:
                raise ValueError("Unsupported settings section")
            if section == "cameras":
                existing = {cam["id"]: cam for cam in raw.get("cameras", [])}
                raw[section] = [dict(existing.get(cam["id"], {}), **cam) for cam in value]
            elif section == "zones":
                raw[section] = []
                for zone in value:
                    row = {**zone, "polygon": [list(point) for point in zone["polygon"]]}
                    if row.get("threshold_n_sec") is None:
                        row.pop("threshold_n_sec", None)
                    raw[section].append(row)
            else:
                raw.setdefault(section, {}).update(value)
        camera_ids = {cam["id"] for cam in raw.get("cameras", [])}
        retired = raw.get('camera_registry', {}).get('retired', {})
        if camera_ids.intersection(retired):
            raise ValueError('ID удалённой камеры нельзя использовать повторно. Задайте новый ID, чтобы сохранить отдельную историю')
        if any(zone["camera_id"] not in camera_ids for zone in raw.get("zones", [])):
            raise ValueError("Зона ссылается на неизвестную камеру")
        if "zones" in patch:
            history = raw.setdefault("zone_history", {})
            current_zones = raw["zones"]
            for camera_id in sorted(camera_ids):
                before = [zone for zone in previous_zones if zone["camera_id"] == camera_id]
                after = [zone for zone in current_zones if zone["camera_id"] == camera_id]
                if before != after:
                    entries = history.setdefault(camera_id, [])
                    entries.append({"saved_t": time.time(), "actor": actor, "zones": before})
                    del entries[:-10]
        if (os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production"
                and raw.get("parking", {}).get("accelerated_time_factor", 1) != 1):
            raise ValueError("Ускорение парковочного времени запрещено в рабочем режиме")
        _retire_cameras(raw, original_ids - camera_ids, actor)
        _write_locked(raw)
        return hashlib.sha256(_CONFIG_PATH.read_bytes()).hexdigest()


def save_notification_settings(editable: dict, expected_revision: str) -> str:
    """Merge already-validated administrative fields; preserve local credentials."""
    with _lock, _writer_guard():
        original = _CONFIG_PATH.read_bytes()
        if hashlib.sha256(original).hexdigest() != expected_revision:
            raise SettingsConflict('Настройки изменились. Обновите данные перед сохранением')
        raw = json.loads(original)
        from . import team
        team.guard_recipient_patch(raw.get('notifications', {}), editable.get('recipients', {}))
        raw.setdefault('notifications', {}).update(copy.deepcopy(editable))
        _write_locked(raw)
        return hashlib.sha256(_CONFIG_PATH.read_bytes()).hexdigest()


def save_notification_platforms(editable: dict, expected_revision: str) -> str:
    """Update global send switches/template without replacing team contacts."""
    allowed = {'telegram_enabled', 'gmail_enabled', 'whatsapp_enabled', 'whatsapp'}
    if set(editable) - allowed:
        raise ValueError('Unsupported platform settings')

    def change(raw):
        raw.setdefault('notifications', {}).update(copy.deepcopy(editable))

    _, revision = mutate_raw_settings(change, expected_revision)
    return revision


def admin_source_snapshot() -> tuple[dict, str]:
    with _lock:
        data = _CONFIG_PATH.read_bytes()
    raw = json.loads(data)
    items = []
    for camera in raw.get('cameras', []):
        source = camera.get('stream_url', '')
        source = source if isinstance(source, str) else ''
        variable = source[4:] if source.startswith('ENV:') else None
        configured = bool(os.environ.get(variable)) if variable else bool(source and '@HOST' not in source)
        kind = ('phone' if camera.get('phone') is True else 'environment' if variable
                else 'private' if configured else 'missing')
        items.append({'id': camera['id'], 'source_env': variable, 'configured': configured, 'kind': kind})
    return {'items': items}, hashlib.sha256(data).hexdigest()


def save_source(camera_id: str, variable: str, expected_revision: str) -> str:
    if not re.fullmatch(r'[A-Z][A-Z0-9_]{0,119}_SOURCE', variable):
        raise ValueError('Укажите имя переменной окружения, заканчивающееся на _SOURCE')
    with _lock, _writer_guard():
        original = _CONFIG_PATH.read_bytes()
        if hashlib.sha256(original).hexdigest() != expected_revision:
            raise SettingsConflict('Настройки изменились. Обновите данные перед сохранением')
        raw = json.loads(original)
        camera = next((cam for cam in raw.get('cameras', []) if cam['id'] == camera_id), None)
        if camera is None:
            raise KeyError(camera_id)
        camera['stream_url'] = 'ENV:' + variable
        _write_locked(raw)
        return hashlib.sha256(_CONFIG_PATH.read_bytes()).hexdigest()


def validate_private_source(value: str) -> str:
    """Accept an administrator's stream URL without reflecting any credential."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or any(character.isspace() or ord(character) < 32 or ord(character) == 127
                   for character in value)):
        raise ValueError('Введите корректный RTSP-адрес без пробелов и управляющих символов')
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.lower() not in {'rtsp', 'rtsps'} or not parsed.hostname
                or parsed.fragment or parsed.port == 0):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError('Допустим адрес rtsp:// или rtsps:// с именем либо IP-адресом камеры') from None
    return value


def save_private_source(camera_id: str, source_url: str, expected_revision: str,
                        actor: str) -> str:
    source_url = validate_private_source(source_url)

    def change(raw):
        camera = next((cam for cam in raw.get('cameras', []) if cam['id'] == camera_id), None)
        if camera is None:
            raise KeyError(camera_id)
        camera['stream_url'] = source_url
        _camera_audit(raw, 'source_changed', camera_id, actor)

    _, revision = mutate_raw_settings(change, expected_revision)
    return revision


def _camera_audit(raw: dict, action: str, camera_id: str, actor: str) -> None:
    registry = raw.setdefault('camera_registry', {})
    audit = registry.setdefault('audit', [])
    audit.append({'action': action, 'camera_id': camera_id, 'actor': actor, 'time': time.time()})
    del audit[:-2000]


def _retire_cameras(raw: dict, identifiers: set[str], actor: str) -> None:
    if not identifiers:
        return
    registry = raw.setdefault('camera_registry', {})
    retired = registry.setdefault('retired', {})
    for identifier in sorted(identifiers):
        retired[identifier] = {'deleted_at': time.time(), 'actor': actor}
        _camera_audit(raw, 'deleted', identifier, actor)


def delete_camera(camera_id: str, expected_revision: str, actor: str) -> tuple[dict, str]:
    """Retire the camera atomically; stored incidents, events and evidence remain."""
    def change(raw):
        cameras = raw.get('cameras', [])
        if not any(camera['id'] == camera_id for camera in cameras):
            raise KeyError(camera_id)
        raw['cameras'] = [camera for camera in cameras if camera['id'] != camera_id]
        zones = raw.get('zones', [])
        raw['zones'] = [zone for zone in zones if zone['camera_id'] != camera_id]
        _retire_cameras(raw, {camera_id}, actor)
        return {'ok': True, 'deleted': camera_id, 'removed_zones': len(zones) - len(raw['zones']),
                'history_preserved': True, 'worker_restart_required': True,
                'affected_cameras': [camera_id]}

    return mutate_raw_settings(change, expected_revision)


def frames_path() -> Path:
    return Path(os.environ.get("ULYTAU_FRAMES", PROJECT_ROOT / "data" / "frames")).resolve()

def get(path: str, default=None):
    node = load()
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default
    return node
