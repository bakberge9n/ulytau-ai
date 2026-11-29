from __future__ import annotations
import json, os, threading
from pathlib import Path

_CONFIG_PATH = Path(os.environ.get(
    "ULYTAU_CONFIG",
    Path(__file__).resolve().parents[2] / "config" / "settings.json",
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
    global _cache
    with _lock:
        with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        _cache = _resolve_env(cfg)

def get(path: str, default=None):
    node = load()
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default
    return node
