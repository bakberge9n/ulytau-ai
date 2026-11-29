"""Local roles for a supervised installation; validate production on startup."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import threading
import time
from collections import deque
from collections.abc import Mapping

DEFAULT_SECRET = "change-me-in-production"
DEFAULT_PASSWORDS = {"operator": "ulytau2026", "admin": "admin2026", "inspector": "inspector2026"}
ROLES = {"operator": "operator", "admin": "admin", "inspector": "inspector"}
SESSION_SECONDS = 8 * 3600
_SECRET = os.environ.get("ULYTAU_SECRET", DEFAULT_SECRET).encode("utf-8")
USERS = {name: os.environ.get(f"ULYTAU_{name.upper()}_PW", password)
         for name, password in DEFAULT_PASSWORDS.items()}


def validate_configuration(environ: Mapping[str, str] | None = None) -> None:
    """Validate the startup mode and install explicit production credentials.

    Errors contain variable names, never values. Development leaves in-process
    overrides intact for isolated tests. The optional mapping supports preflight.
    """
    global _SECRET, USERS
    env = os.environ if environ is None else environ
    mode = env.get("ULYTAU_ENV", "development").strip().lower()
    if mode not in {"development", "production"}:
        raise ValueError("ULYTAU_ENV must be development or production")
    if mode == "development":
        return
    secret = env.get("ULYTAU_SECRET", "")
    if (not isinstance(secret, str) or len(secret) < 32 or len(secret) > 1024
            or len(set(secret)) < 8 or secret == DEFAULT_SECRET
            or any(c in secret for c in "\r\n\0")):
        raise ValueError("ULYTAU_SECRET must be an explicit strong secret (32+ characters)")
    configured = {}
    for username in ROLES:
        field = f"ULYTAU_{username.upper()}_PW"
        password = env.get(field, "")
        if (not isinstance(password, str) or len(password) < 16 or len(password) > 1024
                or len(set(password)) < 6 or password in DEFAULT_PASSWORDS.values()
                or password == secret or any(c in password for c in "\r\n\0")):
            raise ValueError(f"{field} must be an explicit strong password (16+ characters)")
        configured[username] = password
    if len(set(configured.values())) != len(configured):
        raise ValueError("Production role passwords must be distinct")
    _SECRET = secret.encode("utf-8")
    USERS = configured


validate_startup = validate_configuration


def _sign(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    sig = hmac.new(_SECRET, body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _credential_version(username: str) -> str:
    message = (username + "\0" + USERS.get(username, "")).encode("utf-8")
    return hmac.new(_SECRET, message, hashlib.sha256).hexdigest()


def issue_token(username: str) -> str:
    if username not in ROLES or not USERS.get(username):
        raise ValueError("Unknown or disabled user")
    now = int(time.time())
    return _sign({"sub": username, "role": ROLES[username], "iat": now,
                  "exp": now + SESSION_SECONDS, "ver": _credential_version(username)})


def verify(username: str, password: str) -> bool:
    if not isinstance(username, str) or not isinstance(password, str):
        return False
    if len(username) > 64 or len(password) > 1024:
        return False
    expected = USERS.get(username)
    # Fixed-size comparison also for unknown names. This is comparison, not
    # password storage: deployment secrets remain in protected configuration.
    left = hashlib.sha256((expected or "unknown-disabled-account").encode("utf-8")).digest()
    right = hashlib.sha256(password.encode("utf-8")).digest()
    matched = hmac.compare_digest(left, right)
    return bool(expected) and username in ROLES and matched


def decode(token: str) -> dict | None:
    try:
        if not isinstance(token, str) or len(token) > 4096:
            return None
        body, sig = token.split(".")
        good = hmac.new(_SECRET, body.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig):
            return None
        payload = json.loads(base64.b64decode(body, altchars=b"-_", validate=True))
        if not isinstance(payload, dict):
            return None
        username = payload.get("sub")
        if not isinstance(username, str) or username not in ROLES or not USERS.get(username):
            return None
        if payload.get("role") != ROLES[username]:
            return None
        issued, expires = payload.get("iat"), payload.get("exp")
        # bool, NaN, infinity, strings and arbitrary-length lifetimes are invalid.
        if type(issued) is not int or type(expires) is not int:
            return None
        now = time.time()
        if issued > now + 30 or expires <= now or not 0 < expires - issued <= SESSION_SECONDS:
            return None
        version = payload.get("ver")
        if not isinstance(version, str) or not hmac.compare_digest(version, _credential_version(username)):
            return None
        return payload
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        return None


class LoginRateLimited(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, retry_after)
        super().__init__("Too many login attempts")


class LoginLimiter:
    """Bounded process-local limits per account and source, counting failures.

    Verification and accounting share a lock. A successful login clears account
    failures but never the source's spraying history. A full store rejects new
    keys until expiration instead of evicting live limits.
    """

    def __init__(self, *, account_limit: int = 8, source_limit: int = 20,
                 window_seconds: float = 300, max_keys: int = 4096, clock=None):
        if account_limit < 1 or source_limit < 1 or max_keys < 2 or window_seconds <= 0:
            raise ValueError("Invalid login limiter settings")
        self.account_limit = account_limit
        self.source_limit = source_limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.clock = time.monotonic if clock is None else clock
        self._lock = threading.Lock()
        self._buckets: dict[bytes, deque[float]] = {}

    @staticmethod
    def _key(kind: str, value: str) -> bytes:
        return hashlib.sha256((kind + "\0" + value).encode("utf-8")).digest()

    def authenticate(self, source: str, username: str, password: str) -> bool:
        source_key = self._key("source", str(source)[:256])
        account_key = self._key("account", str(username)[:64])
        with self._lock:
            now = self.clock()
            for key in list(self._buckets):
                bucket = self._buckets[key]
                while bucket and now - bucket[0] >= self.window_seconds:
                    bucket.popleft()
                if not bucket:
                    self._buckets.pop(key)
            for key, limit in ((source_key, self.source_limit), (account_key, self.account_limit)):
                bucket = self._buckets.get(key)
                if bucket and len(bucket) >= limit:
                    raise LoginRateLimited(math.ceil(self.window_seconds - (now - bucket[0])))
            missing = sum(key not in self._buckets for key in (source_key, account_key))
            if len(self._buckets) + missing > self.max_keys:
                earliest = min(bucket[0] for bucket in self._buckets.values())
                raise LoginRateLimited(math.ceil(self.window_seconds - (now - earliest)))
            if verify(username, password):
                self._buckets.pop(account_key, None)
                return True
            self._buckets.setdefault(source_key, deque()).append(now)
            self._buckets.setdefault(account_key, deque()).append(now)
            return False


login_limiter = LoginLimiter()


def authenticate(username: str, password: str, source: str = "unknown") -> bool:
    """API entry point; caller maps LoginRateLimited to HTTP 429 + Retry-After."""
    return login_limiter.authenticate(source, username, password)
