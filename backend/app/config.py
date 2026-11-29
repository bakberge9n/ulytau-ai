from __future__ import annotations
import copy
import hashlib
import json, os, threading, tempfile
from pathlib import Path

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

def save(cfg: dict) -> None:
    with _lock:
        _write_locked(cfg)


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
    "cameras": ("id", "address", "role", "fps_process"),
    "zones": ("id", "name", "kind", "camera_id", "polygon"),
    "yellow_line": ("threshold_n_sec", "cure_sec", "motion_px_threshold"),
    "parking": ("free_minutes", "tariff_per_hour", "accelerated_time_factor"),
}


def public_settings() -> dict:
    return public_settings_snapshot()[0]


def public_settings_snapshot() -> tuple[dict, str]:
    """Only operator-facing fields; never return resolved secrets or RTSP URLs."""
    # Read raw values: even a misplaced ENV: reference in a public field must
    # never turn this endpoint into an environment-variable disclosure API.
    with _lock:
        raw = _CONFIG_PATH.read_bytes()
        cfg = json.loads(raw)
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
    return result, hashlib.sha256(raw).hexdigest()


class SettingsConflict(ValueError):
    pass


def save_public_settings(patch: dict, expected_revision: str | None = None) -> str:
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
    with _lock:
        original = _CONFIG_PATH.read_bytes()
        if expected_revision is not None and hashlib.sha256(original).hexdigest() != expected_revision:
            raise SettingsConflict("Настройки изменились в другой сессии. Обновите данные перед сохранением")
        raw = json.loads(original)
        for section, value in patch.items():
            if section not in PUBLIC_FIELDS:
                raise ValueError("Unsupported settings section")
            if section == "cameras":
                existing = {cam["id"]: cam for cam in raw.get("cameras", [])}
                raw[section] = [dict(existing.get(cam["id"], {}), **cam) for cam in value]
            elif section == "zones":
                raw[section] = value
            else:
                raw.setdefault(section, {}).update(value)
        camera_ids = {cam["id"] for cam in raw.get("cameras", [])}
        if any(zone["camera_id"] not in camera_ids for zone in raw.get("zones", [])):
            raise ValueError("Зона ссылается на неизвестную камеру")
        if (os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production"
                and raw.get("parking", {}).get("accelerated_time_factor", 1) != 1):
            raise ValueError("Ускорение парковочного времени запрещено в рабочем режиме")
        _write_locked(raw)
        return hashlib.sha256(_CONFIG_PATH.read_bytes()).hexdigest()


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
